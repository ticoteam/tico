import { useInfiniteQuery, useQuery } from '@tanstack/react-query';
import { useNavigate } from '@tanstack/react-router';
import { useEffect, useEffectEvent, useRef, useState, type DragEvent, type ReactNode, type RefObject } from 'react';
import { countText, inboxCountQuery } from '@/features/inbox/routing';
import { Icon } from '@/kit/Icon';
import { Menu, MenuItem } from '@/kit/Menu';
import { fmtWhen } from '@/lib';
import { motionLevel } from '@/motion';
import { openSearch } from '@/search';
import { Dot } from '@/tico/dot';
import { archive, restore, unsnooze, useBusy } from './act';
import { dockRows, dragRows, iconOf, moveId, NEW, type AsstThread, type IconPicks, type Open } from './model';
import { asstArchivedQuery, asstSnoozedQuery } from './queries';
import { useDockOrder, useIconPicks } from './state';
import { ThreadMenu } from './ThreadMenu';
import { ThreadTile } from './ThreadTile';
import './threads.css';

/* The desktop's dock of threads, the desk's first column (tico-chat-first-t1.html): Inbox with what waits on you, Main,
   Search, then the person's threads as small tiles with the start of their names, New thread, and Snoozed (while any
   is) and Archived at the foot.
   The pointer near it swells the tiles under it and shows their names (`useSwell`); the keys' focus shows a row's name
   too. Drag a tile to move it; × or ⌘⇧S archives (the open one, for the keys), a toast's Undo brings it back.
   While a page or a teammate's chat stands in Tico's place (`parked`), the thread shown there keeps a grey ring;
   picking it brings Tico back. While the Inbox is the mode (`inbox`) its row is lit and no thread's is; Inbox again,
   Main or a thread leaves it. */
export function ThreadDock({ list, shown, onOpen, parked = false, inbox: inInbox = false, onInbox }: { list: AsstThread[]; shown: Open; onOpen: (o: Open) => void; parked?: boolean; inbox?: boolean; onInbox?: () => void }) {
  const navigate = useNavigate();
  const ref = useRef<HTMLElement>(null);
  const [order, setOrder] = useDockOrder();
  const [picks] = useIconPicks();
  const [drag, setDrag] = useState<{ id: string; before: string | null } | null>(null);
  const [archivedUp, setArchivedUp] = useState(false);
  const [snoozedUp, setSnoozedUp] = useState(false);
  const snoozed = useQuery(asstSnoozedQuery).data ?? [];
  const inbox = useQuery({ ...inboxCountQuery, select: (d) => (d.main ? countText(d.main, d.capped) : undefined) }).data;
  const base = dockRows(list, order);
  const ids = base.map((t) => t.id);
  // a row archived elsewhere mid-drag ends the drag
  if (drag && !ids.includes(drag.id)) setDrag(null);
  const rows = dragRows(base, drag);
  useSwell(ref);

  // ⌘⇧S archives the open thread, wherever the focus is
  const onKey = useEffectEvent((e: KeyboardEvent) => {
    if (!(e.metaKey || e.ctrlKey) || !e.shiftKey || e.key.toLowerCase() !== 's') return;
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

  /* Inbox, Main and Search stay at the top, and New thread, Snoozed and Archived at the foot: only the threads between
     scroll. */
  return (
    <nav ref={ref} className="th-dock" aria-label="Threads">
      <Row cls="is-inbox" label="Inbox" on={inInbox} icon={<Icon name="inbox" />} count={inbox} onClick={onInbox ?? (() => void navigate({ to: '/inbox' }))} />
      <Row cls="is-main" label="Main" on={!inInbox && shown === null} parked={parked} icon={<Dot size={22} still />} onClick={() => onOpen(null)} />
      <Row cls="is-search" label="Search" icon={<Icon name="search" />} onClick={() => openSearch()} />
      <hr className="th-div" />
      <div className="th-scroll">
        {rows.map((t) => (
          <ThreadRow
            key={t.id}
            t={t}
            tile={<ThreadTile icon={iconOf(t, picks)} />}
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
      <Row cls="is-add" label="New thread" on={!inInbox && shown === NEW} parked={parked} icon={<Icon name="plus" />} onClick={() => onOpen(NEW)} />
      <span className="grow" />
      {snoozed.length > 0 && (
        <div className="th-row is-snoozed">
          <Menu
            open={snoozedUp}
            onOpenChange={setSnoozedUp}
            side="right"
            align="end"
            trigger={
              <button type="button" className="th-go" aria-label="Snoozed">
                <span className="th-ic">
                  <Icon name="clock" />
                </span>
                <Label text="Snoozed" />
              </button>
            }
          >
            {snoozed.map((t) => (
              <SnoozedItem key={t.id} t={t} picks={picks} onBack={() => setSnoozedUp(false)} />
            ))}
          </Menu>
        </div>
      )}
      <div className="th-row is-archived">
        <Menu
          open={archivedUp}
          onOpenChange={setArchivedUp}
          side="right"
          align="end"
          trigger={
            <button type="button" className="th-go" aria-label="Archived">
              <span className="th-ic">
                <Icon name="archive" />
              </span>
              <Label text="Archived" />
            </button>
          }
        >
          <ArchivedItems picks={picks} onBack={() => setArchivedUp(false)} />
        </Menu>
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

/** A snoozed thread, with when it comes back. Picked, it is back now: it stays, busy, till the server has, then the
    menu closes on the thread opened. */
function SnoozedItem({ t, picks, onBack }: { t: AsstThread; picks: IconPicks; onBack: () => void }) {
  const busy = useBusy(t.id);
  const back = async () => {
    if (await unsnooze(t)) onBack();
  };
  return <MenuItem label={t.title} lead={<ThreadTile icon={iconOf(t, picks)} size={18} />} meta={t.snoozed_until ? fmtWhen(t.snoozed_until) : undefined} keepOpen disabled={busy} onSelect={() => void back()} />;
}

/** A row's name: its first letters, fading, and over them the whole name, shown as the pointer comes near (the swell)
    or the row has the keys' focus. */
function Label({ text }: { text: string }) {
  return (
    <>
      <span className="th-lb">{text}</span>
      <span className="th-fly" aria-hidden="true">
        {text}
      </span>
    </>
  );
}

function Row({ cls, label, icon, on = false, parked = false, count, onClick }: { cls: string; label: string; icon: ReactNode; on?: boolean; parked?: boolean; count?: string; onClick: () => void }) {
  return (
    <div className={`th-row ${cls}${on ? (parked ? ' is-parked' : ' is-on') : ''}`}>
      <button type="button" className="th-go" aria-label={count ? `${label}, ${count}` : label} aria-current={on || undefined} onClick={onClick}>
        <span className="th-ic">
          {icon}
          {count && <span className="th-n">{count}</span>}
        </span>
        <Label text={label} />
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
          <Label text={t.title} />
        </button>
        {/* shown on hover, and on the keys' focus in the row: Tab reaches it after the row */}
        <button type="button" className="th-x" aria-label={`Archive ${t.title}`} title="Archive (⌘⇧S)" disabled={busy} onClick={onArchive}>
          <Icon name="close" />
        </button>
      </div>
    </ThreadMenu>
  );
}

/* The swell (the mock's `mag`): rows near the pointer grow and show their whole names, more the nearer they are, and
   the effect fades out within REACH px right of the dock, so the pointer can come at it from the chat; further off,
   nothing is measured or written. Styles are written straight onto the rows (transform and opacity only), once a
   frame, never through React; a thread row scrolled out of view is left out, and a scroll puts every row back. A mouse
   only; with Motion Off only the nearest row shows its name, the pointer over the dock, with no growth. */
const REACH = 110;
const NEAR = 78;
const VARS = ['--s', '--ls', '--o'];

function useSwell(ref: RefObject<HTMLElement | null>) {
  useEffect(() => {
    const dock = ref.current;
    // the desk's row (the pointer may come at the dock from the chat), else the sheet it sits in
    const area = dock?.closest<HTMLElement>('.desk-row, .pane') ?? dock?.parentElement;
    if (!dock || !area || typeof window.matchMedia !== 'function' || !window.matchMedia('(hover: hover) and (pointer: fine)').matches) return;
    const scroller = dock.querySelector<HTMLElement>('.th-scroll');
    let frame = 0;
    let live = false;
    const rows = () => [...dock.querySelectorAll<HTMLElement>('.th-row')];
    const reset = () => {
      cancelAnimationFrame(frame);
      if (!live) return;
      live = false;
      for (const r of rows()) for (const v of VARS) r.style.removeProperty(v);
    };
    const swell = (x: number, y: number) => {
      const still = motionLevel() === 'off';
      const out = x - dock.getBoundingClientRect().right;
      const near = out <= 0 ? 1 : Math.max(0, 1 - out / REACH);
      const view = scroller?.getBoundingClientRect();
      const all = rows().map((r) => {
        const b = r.getBoundingClientRect();
        const hid = !!view && scroller!.contains(r) && (b.bottom <= view.top || b.top >= view.bottom);
        return { r, d: hid ? Infinity : Math.abs(b.top + b.height / 2 - y) };
      });
      const best = all.reduce((a, b) => (b.d < a.d ? b : a), all[0]!);
      live = true;
      for (const { r, d } of all) {
        const f = d === Infinity ? 0 : still ? (r === best.r && out <= 0 && d < NEAR / 2 ? 1 : 0) : Math.max(0, 1 - d / NEAR) * near;
        if (f === 0) {
          for (const v of VARS) r.style.removeProperty(v);
          continue;
        }
        const e = f * f * (3 - 2 * f); // smoothstep
        r.style.setProperty('--s', still ? '1' : (1 + 0.42 * e).toFixed(3));
        r.style.setProperty('--ls', still ? '1' : (1 + 0.2 * e).toFixed(3));
        r.style.setProperty('--o', Math.min(1, e * 2.2).toFixed(2));
      }
    };
    const move = (e: PointerEvent) => {
      if (e.pointerType !== 'mouse' || document.body.classList.contains('is-dragging')) return;
      // beyond the swell's reach: only once, put every row back
      if (e.clientX - dock.getBoundingClientRect().right > REACH) return reset();
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(() => swell(e.clientX, e.clientY));
    };
    area.addEventListener('pointermove', move);
    area.addEventListener('pointerleave', reset);
    scroller?.addEventListener('scroll', reset, { passive: true });
    return () => {
      reset();
      area.removeEventListener('pointermove', move);
      area.removeEventListener('pointerleave', reset);
      scroller?.removeEventListener('scroll', reset);
    };
  }, [ref]);
}
