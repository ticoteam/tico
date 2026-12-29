import { useInfiniteQuery, useQuery } from '@tanstack/react-query';
import { useNavigate } from '@tanstack/react-router';
import { useEffect, useEffectEvent, useState, type DragEvent, type ReactNode } from 'react';
import { isMac } from '@/actions';
import { countText, inboxCountQuery } from '@/features/inbox/routing';
import { Icon } from '@/kit/Icon';
import { Menu, MenuItem } from '@/kit/Menu';
import { hasOpenModal } from '@/lib';
import { Dot } from '@/tico/dot';
import { archive, restore, useBusy } from './act';
import { dockRows, dragRows, iconOf, moveId, NEW, type AsstThread, type IconPicks, type Open } from './model';
import { asstArchivedQuery } from './queries';
import { useDockOrder, useDockRows, useIconPicks } from './state';
import { ThreadMenu } from './ThreadMenu';
import { ThreadTile } from './ThreadTile';
import './threads.css';

const NONE: AsstThread[] = [];
/** Blank rows drawn at most: more than the threads' own scroll shows at once. */
const MOST = 20;

/* The rail's upper half on the desktop: Search, the Inbox with what waits on you, and the Assistant with the person's
   threads listed under it by name, its + starting a new one and its Archived bringing one back. Drag a row to move it;
   × or ⌘⇧S archives (the open one, for the keys), a toast's Undo brings it back. While the stage holds something other
   than the Assistant (`parked`), the thread it shows keeps a grey mark; picking it brings the Assistant back. While the
   Inbox is the stage's page (`inbox`) its row is lit and no thread's is. Until the threads are read (`list` undefined)
   as many blank rows as last time hold their place, so the menu under them does not move. */
export function ThreadDock({ list: read, shown, onOpen, parked = false, inbox: inInbox = false, onInbox }: { list: AsstThread[] | undefined; shown: Open; onOpen: (o: Open) => void; parked?: boolean; inbox?: boolean; onInbox?: () => void }) {
  const navigate = useNavigate();
  const [order, setOrder] = useDockOrder();
  const [picks] = useIconPicks();
  const [last, setLast] = useDockRows();
  const list = read ?? NONE;
  const [drag, setDrag] = useState<{ id: string; before: string | null } | null>(null);
  const [archivedUp, setArchivedUp] = useState(false);
  const inbox = useQuery({ ...inboxCountQuery, select: (d) => (d.main ? countText(d.main, d.capped) : undefined) }).data;
  const base = dockRows(list, order);
  const ids = base.map((t) => t.id);
  // a row archived elsewhere mid-drag ends the drag
  if (drag && !ids.includes(drag.id)) setDrag(null);
  const rows = dragRows(base, drag);
  const count = read && base.length;
  useEffect(() => {
    if (count !== undefined && count !== last) setLast(count);
  }, [count, last, setLast]);

  // ⌘⇧S archives the open thread, wherever the focus is; never one behind an open dialog
  const onKey = useEffectEvent((e: KeyboardEvent) => {
    if (!(e.metaKey || e.ctrlKey) || !e.shiftKey || e.key.toLowerCase() !== 's' || hasOpenModal()) return;
    const t = list.find((x) => x.id === shown);
    if (!t || t.main) return;
    e.preventDefault();
    void archive(t);
  });
  useEffect(() => {
    const on = (e: KeyboardEvent) => onKey(e);
    window.addEventListener('keydown', on);
    return () => window.removeEventListener('keydown', on);
  }, []);

  const over = (e: DragEvent, id: string) => {
    if (!drag) return;
    e.preventDefault();
    const box = e.currentTarget.getBoundingClientRect();
    const rest = ids.filter((x) => x !== drag.id);
    const before = e.clientY > box.top + box.height / 2 ? (rest[rest.indexOf(id) + 1] ?? null) : id;
    if (id !== drag.id && before !== drag.before) setDrag({ id: drag.id, before });
  };
  const drop = () => {
    if (drag && ids.includes(drag.id)) setOrder(moveId(ids, drag.id, drag.before));
    setDrag(null);
  };

  /* The Inbox and the Assistant's own row stay put: only the threads under it scroll. */
  return (
    <nav className="th-dock" aria-label="Threads">
      <Row cls="is-inbox" target="nav:inbox" label="Inbox" on={inInbox} icon={<Icon name="inbox" />} count={inbox} onClick={onInbox ?? (() => void navigate({ to: '/inbox' }))} />
      <div className="th-head">
        <Row cls="is-main" target="nav:assistant" label="Assistant" on={!inInbox && shown === null} parked={parked} icon={<Dot size={18} still />} onClick={() => onOpen(null)} />
        <Menu
          open={archivedUp}
          onOpenChange={setArchivedUp}
          side="right"
          align="start"
          trigger={
            <button type="button" className="th-act" aria-label="Archived" title="Archived">
              <Icon name="archive" />
            </button>
          }
        >
          <ArchivedItems picks={picks} onBack={() => setArchivedUp(false)} />
        </Menu>
        <button
          type="button"
          className={`th-act is-add${!inInbox && shown === NEW ? (parked ? ' is-parked' : ' is-on') : ''}`}
          aria-label="New thread"
          title="New thread"
          aria-current={(!inInbox && shown === NEW) || undefined}
          onClick={() => onOpen(NEW)}
        >
          <Icon name="plus" />
        </button>
      </div>
      <div className="th-scroll">
        {!read && Array.from({ length: Math.min(last, MOST) }, (_, i) => <div key={i} className="th-row" aria-hidden="true" />)}
        {rows.map((t) => (
          <ThreadRow
            key={t.id}
            t={t}
            tile={<ThreadTile icon={iconOf(t, picks)} size={18} />}
            on={!inInbox && t.id === shown}
            parked={parked}
            dragging={drag?.id === t.id}
            onOpen={() => onOpen(t.id)}
            onArchive={() => void archive(t)}
            onDragStart={(e) => {
              e.dataTransfer.effectAllowed = 'move';
              e.dataTransfer.setData('text/plain', t.id);
              setDrag({ id: t.id, before: ids[ids.indexOf(t.id) + 1] ?? null });
            }}
            onDragOver={(e) => over(e, t.id)}
            onDrop={drop}
            onDragEnd={drop}
          />
        ))}
      </div>
    </nav>
  );
}

/** The archived threads, read as the menu opens, a page at a time. One brings its thread back: it stays, busy, till
    the server has, then the menu closes on the thread opened. */
function ArchivedItems({ picks, onBack }: { picks: IconPicks; onBack: () => void }) {
  const q = useInfiniteQuery(asstArchivedQuery);
  const all = q.data?.pages.flatMap((p) => p.threads) ?? [];
  if (q.isPending) return <MenuItem label="Loading" disabled onSelect={() => {}} />;
  if (q.isError && !all.length) return <MenuItem label="Couldn't load" disabled onSelect={() => {}} />;
  return (
    <>
      {all.length ? (
        all.map((t) => <ArchivedItem key={t.id} t={t} picks={picks} onBack={onBack} />)
      ) : (
        <MenuItem label="Nothing archived" disabled onSelect={() => {}} />
      )}
      {q.hasNextPage && <MenuItem label="More" icon="chevdown" keepOpen disabled={q.isFetchingNextPage} onSelect={() => void q.fetchNextPage()} />}
    </>
  );
}

function ArchivedItem({ t, picks, onBack }: { t: AsstThread; picks: IconPicks; onBack: () => void }) {
  const busy = useBusy(t.id);
  const back = async () => {
    if (await restore(t)) onBack();
  };
  return <MenuItem label={t.title} lead={<ThreadTile icon={iconOf(t, picks)} size={18} />} keepOpen disabled={busy} onSelect={() => void back()} />;
}

function Row({ cls, target, label, icon, on = false, parked = false, count, onClick }: { cls: string; target: string; label: string; icon: ReactNode; on?: boolean; parked?: boolean; count?: string; onClick: () => void }) {
  return (
    <div className={`th-row ${cls}${on ? (parked ? ' is-parked' : ' is-on') : ''}`} data-target={target}>
      <button type="button" className="th-go" aria-label={count ? `${label}, ${count}` : label} aria-current={on || undefined} onClick={onClick}>
        <span className="th-ic">{icon}</span>
        <span className="th-lb">{label}</span>
        {count ? <span className="nav-n">{count}</span> : null}
      </button>
    </div>
  );
}

interface ThreadRowProps {
  t: AsstThread;
  tile: ReactNode;
  on: boolean;
  parked: boolean;
  dragging: boolean;
  onOpen: () => void;
  onArchive: () => void;
  onDragStart: (e: DragEvent) => void;
  onDragOver: (e: DragEvent) => void;
  onDrop: () => void;
  onDragEnd: () => void;
}

function ThreadRow({ t, tile, on, parked, dragging, onOpen, onArchive, ...dnd }: ThreadRowProps) {
  const busy = useBusy(t.id);
  const unseen = !on && (t.me?.unread ?? 0) > 0;
  return (
    <ThreadMenu t={t}>
      <div className={`th-row${on ? (parked ? ' is-parked' : ' is-on') : ''}${unseen ? ' is-unseen' : ''}${dragging ? ' is-dragging' : ''}`} aria-busy={busy || undefined} draggable={!busy} {...dnd}>
        <button type="button" className="th-go" aria-label={t.title} aria-current={on || undefined} onClick={onOpen}>
          <span className="th-ic">{tile}</span>
          <span className="th-lb" title={t.title}>{t.title}</span>
        </button>
        {/* shown on hover, and on the keys' focus in the row: Tab reaches it after the row */}
        <button type="button" className="th-x" aria-label={`Archive ${t.title}`} title={`Archive (${isMac() ? '⌘⇧S' : 'Ctrl+Shift+S'})`} disabled={busy} onClick={onArchive}>
          <Icon name="close" />
        </button>
      </div>
    </ThreadMenu>
  );
}
