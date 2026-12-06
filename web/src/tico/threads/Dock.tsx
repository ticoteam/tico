import { useQuery } from '@tanstack/react-query';
import { useNavigate } from '@tanstack/react-router';
import { useEffect, useEffectEvent, useRef, useState, type DragEvent, type ReactNode, type RefObject } from 'react';
import { countText, inboxCountQuery } from '@/features/inbox/routing';
import { Icon } from '@/kit/Icon';
import { Menu, MenuItem } from '@/kit/Menu';
import { openSearch } from '@/search';
import { Dot } from '@/tico/dot';
import { archive, restore, useBusy } from './act';
import { dockRows, iconOf, moveId, NEW, type AsstThread, type Open } from './model';
import { asstThreadsQuery } from './queries';
import { useDockOrder, useIconPicks } from './state';
import { ThreadMenu } from './ThreadMenu';
import { ThreadTile } from './ThreadTile';
import './threads.css';

/* The desktop's dock of threads at Tico's left edge (tico-chat-first-t1.html): Inbox with what waits on you, Main,
   Search, then the person's threads as small tiles with the start of their names, New thread, and Archived at the foot.
   The pointer near it swells the tiles under it and opens their names (`useSwell`). Drag a tile to move it; × or ⌘⇧S
   archives (the open one, for the keys), a toast's Undo brings it back. */
export function ThreadDock({ list, shown, onOpen }: { list: AsstThread[]; shown: Open; onOpen: (o: Open) => void }) {
  const navigate = useNavigate();
  const ref = useRef<HTMLElement>(null);
  const [order, setOrder] = useDockOrder();
  const [picks] = useIconPicks();
  const [drag, setDrag] = useState<{ id: string; before: string | null } | null>(null);
  const inbox = useQuery({ ...inboxCountQuery, select: (d) => (d.main ? countText(d.main, d.capped) : undefined) }).data;
  const archived = useQuery(asstThreadsQuery(true)).data ?? [];
  const base = dockRows(list, order);
  const ids = base.map((t) => t.id);
  const rows = drag ? moveId(ids, drag.id, drag.before).map((id) => base.find((t) => t.id === id)!) : base;
  useSwell(ref);

  // ⌘⇧S archives the open thread, wherever the focus is
  const onKey = useEffectEvent((e: KeyboardEvent) => {
    if (!(e.metaKey || e.ctrlKey) || !e.shiftKey || e.key.toLowerCase() !== 's') return;
    const t = list.find((x) => x.id === shown);
    if (!t || t.main) return;
    e.preventDefault();
    void archive(t, shown, onOpen);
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
    if (drag) setOrder(moveId(ids, drag.id, drag.before));
    setDrag(null);
  };

  return (
    <nav ref={ref} className="th-dock" aria-label="Threads">
      <Row cls="is-inbox" label="Inbox" icon={<Icon name="inbox" />} count={inbox} onClick={() => void navigate({ to: '/inbox' })} />
      <Row cls="is-main" label="Main" on={shown === null} icon={<Dot size={22} still />} onClick={() => onOpen(null)} />
      <Row cls="is-search" label="Search" icon={<Icon name="search" />} onClick={() => openSearch()} />
      <hr className="th-div" />
      {rows.map((t) => (
        <ThreadRow
          key={t.id}
          t={t}
          tile={<ThreadTile icon={iconOf(t, picks)} />}
          on={t.id === shown}
          dragging={drag?.id === t.id}
          onOpen={() => onOpen(t.id)}
          onArchive={() => void archive(t, shown, onOpen)}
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
      <Row cls="is-add" label="New thread" on={shown === NEW} icon={<Icon name="plus" />} onClick={() => onOpen(NEW)} />
      <span className="grow" />
      <div className="th-row is-archived">
        <Menu
          side="right"
          align="end"
          trigger={
            <button type="button" className="th-go" aria-label="Archived">
              <span className="th-ic">
                <Icon name="archive" />
                {archived.length > 0 && <span className="th-n is-quiet">{archived.length > 99 ? '99+' : archived.length}</span>}
              </span>
              <span className="th-lb">
                <span>Archived</span>
              </span>
            </button>
          }
        >
          {archived.length ? (
            archived.map((t) => <MenuItem key={t.id} label={t.title} lead={<ThreadTile icon={iconOf(t, picks)} size={18} />} onSelect={() => void restore(t, onOpen)} />)
          ) : (
            <MenuItem label="Nothing archived" disabled onSelect={() => {}} />
          )}
        </Menu>
      </div>
    </nav>
  );
}

function Row({ cls, label, icon, on = false, count, onClick }: { cls: string; label: string; icon: ReactNode; on?: boolean; count?: string; onClick: () => void }) {
  return (
    <div className={`th-row ${cls}${on ? ' is-on' : ''}`}>
      <button type="button" className="th-go" aria-label={count ? `${label}, ${count}` : label} aria-current={on || undefined} onClick={onClick}>
        <span className="th-ic">
          {icon}
          {count && <span className="th-n">{count}</span>}
        </span>
        <span className="th-lb">
          <span>{label}</span>
        </span>
      </button>
    </div>
  );
}

interface ThreadRowProps {
  t: AsstThread;
  tile: ReactNode;
  on: boolean;
  dragging: boolean;
  onOpen: () => void;
  onArchive: () => void;
  onDragStart: (e: DragEvent) => void;
  onDragOver: (e: DragEvent) => void;
  onDrop: () => void;
  onDragEnd: () => void;
}

function ThreadRow({ t, tile, on, dragging, onOpen, onArchive, ...dnd }: ThreadRowProps) {
  const busy = useBusy(t.id);
  const unseen = !on && (t.me?.unread ?? 0) > 0;
  return (
    <ThreadMenu t={t}>
      <div className={`th-row${on ? ' is-on' : ''}${unseen ? ' is-unseen' : ''}${dragging ? ' is-dragging' : ''}`} aria-busy={busy || undefined} draggable={!busy} {...dnd}>
        <button type="button" className="th-go" aria-label={t.title} aria-current={on || undefined} onClick={onOpen}>
          <span className="th-ic">{tile}</span>
          <span className="th-lb">
            <span>{t.title}</span>
          </span>
        </button>
        <button type="button" className="th-x" aria-label={`Archive ${t.title}`} title="Archive (⌘⇧S)" disabled={busy} onClick={onArchive}>
          <Icon name="close" />
        </button>
      </div>
    </ThreadMenu>
  );
}

/* The swell (the mock's `mag`): rows near the pointer grow and open their names, more the nearer they are, and the
   effect fades out within REACH px right of the dock, so the pointer can come at it from the chat. Styles are written
   straight onto the rows, once a frame, never through React. A mouse only; with reduced motion only the nearest row
   opens, with no growth. */
const REACH = 110;
const NEAR = 78;
const CLOSED = 34;
const VARS = ['--s', '--w', '--ls', '--bga', '--fade'];

function useSwell(ref: RefObject<HTMLElement | null>) {
  useEffect(() => {
    const dock = ref.current;
    const area = dock?.closest<HTMLElement>('.pane') ?? dock?.parentElement;
    if (!dock || !area || typeof window.matchMedia !== 'function' || !window.matchMedia('(hover: hover) and (pointer: fine)').matches) return;
    const reduce = window.matchMedia('(prefers-reduced-motion: reduce)');
    let frame = 0;
    const rows = () => [...dock.querySelectorAll<HTMLElement>('.th-row')];
    const reset = () => {
      cancelAnimationFrame(frame);
      for (const r of rows()) for (const v of VARS) r.style.removeProperty(v);
    };
    const swell = (x: number, y: number) => {
      const out = x - dock.getBoundingClientRect().right;
      const near = out <= 0 ? 1 : Math.max(0, 1 - out / REACH);
      const all = rows().map((r) => {
        const b = r.getBoundingClientRect();
        return { r, d: Math.abs(b.top + b.height / 2 - y), full: (r.querySelector<HTMLElement>('.th-lb')?.scrollWidth ?? CLOSED) + 6 };
      });
      const best = all.reduce((a, b) => (b.d < a.d ? b : a), all[0]!);
      for (const { r, d, full } of all) {
        let f = Math.max(0, 1 - d / NEAR) * near;
        if (reduce.matches) f = r === best.r && near > 0 ? 1 : 0;
        const e = f * f * (3 - 2 * f); // smoothstep
        const open = Math.min(1, e * 1.25);
        r.style.setProperty('--s', reduce.matches ? '1' : (1 + 0.42 * e).toFixed(3));
        r.style.setProperty('--ls', reduce.matches ? '1' : (1 + 0.2 * e).toFixed(3));
        r.style.setProperty('--w', `${(CLOSED + (full - CLOSED) * open).toFixed(1)}px`);
        r.style.setProperty('--bga', Math.min(1, e * 2.2).toFixed(2));
        r.style.setProperty('--fade', `${e > 0.8 ? 0 : (14 * (1 - e)).toFixed(1)}px`);
      }
    };
    const move = (e: PointerEvent) => {
      if (e.pointerType !== 'mouse' || document.body.classList.contains('is-dragging')) return;
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(() => swell(e.clientX, e.clientY));
    };
    area.addEventListener('pointermove', move);
    area.addEventListener('pointerleave', reset);
    return () => {
      reset();
      area.removeEventListener('pointermove', move);
      area.removeEventListener('pointerleave', reset);
    };
  }, [ref]);
}
