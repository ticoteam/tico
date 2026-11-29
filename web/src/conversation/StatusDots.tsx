import { keepPreviousData, useQueries, useQuery, useQueryClient } from '@tanstack/react-query';
import { useEffect, useLayoutEffect, useRef, useState, type RefObject } from 'react';
import { configQuery, useActor } from '@/data';
import { flowQuery, needsYouIds } from '@/features/tasks/routing';
import { Fault } from '@/kit/Fault';
import { Link } from '@/kit/Link';
import { passing, useFollow, useReadFault } from '@/live';
import { motionLevel } from '@/motion';
import { doneTasksQuery, dotRoles, latestQuery, openTasksQuery, type DotTask } from './queries';
import { ageOf, doneLines, dotOf, fit, nextStale, openOf, ordered, STALE_HOURS, type DotKind } from './taskDots';
import type { ChatMessage } from './types';
import './statusDots.css';

/* An agent's tasks as dots in its chat's head, right after its name (Tico's: the tasks the person asked for that
   someone else holds). A dot per open task: amber while it waits on the viewer, pulsing while the agent runs on it,
   a hollow ring once nothing has moved on it for the team's stale hours, blue otherwise. Tapping them drops the list
   over the chat, each row with its newest comment. One stream filter keeps it live: party=<who>. */

/** The Assistant is a shared bot: its own tasks are everyone's, so it shows none. */
const isAssistant = (who: string, template: string | undefined) => who === 'bot:assistant' || template === 'assistant';

const LABEL: Record<DotKind, string> = { ask: 'Needs you', run: 'Running', stale: 'Stale', open: 'Open' };

/** The open tasks `who` has, one row per task; null until every role's list is read. */
function useOpenTasks(who: string | null) {
  const reads = useQueries({ queries: (who ? dotRoles(who) : []).map((r) => openTasksQuery(r, who!)) });
  const rows = who && reads.every((r) => r.data) ? openOf(reads.map((r) => r.data!.tasks), who) : null;
  return { rows, reads };
}

/**
 * The ✓ lines for the tasks `who` finished most recently, to merge into a chat's `extra` (none for no one or the
 * Assistant). When an open task turns done or one finished opens again, the finished lists are read again, so the
 * chat matches before and after a reload.
 */
export function useDoneLines(who: string | undefined): ChatMessage[] {
  const template = useActor(who)?.template;
  const on = who && !isAssistant(who, template) ? who : null;
  const roles = on ? dotRoles(on) : [];
  const done = useQueries({ queries: roles.map((r) => doneTasksQuery(r, on!)) });
  const { rows } = useOpenTasks(on);
  const client = useQueryClient();
  const lines = on && done.every((r) => r.data) ? doneLines(done.map((r) => r.data!.tasks), on) : [];
  const openIds = rows ? rows.map((t) => t.id).sort().join(',') : null;
  const doneIds = lines.map((m) => String(m.refs?.task)).join(',');
  const was = useRef<{ who: string | null; ids: string | null; done: string }>({ who: null, ids: null, done: '' });
  useEffect(() => {
    if (!on || openIds === null) return;
    const held = was.current.who === on ? was.current : null;
    was.current = { who: on, ids: openIds, done: doneIds };
    if (!held || held.ids === null || held.ids === openIds) return;
    const now = new Set(openIds.split(','));
    // finished before this change too: the stream may already have taken a reopened task out of the finished list
    const finished = new Set([...held.done.split(','), ...doneIds.split(',')]);
    const left = held.ids.split(',').some((id) => id && !now.has(id));
    const reopened = [...now].some((id) => id && finished.has(id));
    if (left || reopened) for (const r of dotRoles(on)) void client.invalidateQueries({ queryKey: doneTasksQuery(r, on).queryKey, exact: true });
  }, [on, openIds, doneIds, client]);
  return lines;
}

export function StatusDots({ who }: { who: string }) {
  const template = useActor(who)?.template;
  if (isAssistant(who, template)) return null;
  // a fresh count per agent: switching agents in the same head neither keeps the list open nor flies old tasks up
  return <Dots key={who} who={who} />;
}

function Dots({ who }: { who: string }) {
  useFollow({ party: who });
  const { rows, reads } = useOpenTasks(who);
  // what waits on the viewer is what Needs you names: the board's Dot and the menu's count read the same list
  const flow = useQuery({ ...flowQuery, select: needsYouIds });
  const staleHours = useQuery({ ...configQuery, select: (c) => (c as { task_stale_hours?: number }).task_stale_hours }).data ?? STALE_HOURS;
  const staleMs = staleHours * 3_600_000;
  // Nothing draws until the lists and Needs you are read: a blue dot that turns amber a moment later says the wrong thing.
  const needs = flow.data ? new Set(flow.data) : null;
  const ready = !!rows && !!needs;
  const failed = [...reads, flow].filter((r) => r.isError && r.data === undefined);
  const fault = useReadFault('Tasks', ready ? [] : failed, ready);

  // The time ages and staleness count from: now when drawn, then again when the next dot goes stale (one timer, not a
  // poll), when the page shows again (a hidden tab's timers sleep), and when the list opens.
  const [now, setNow] = useState(() => Date.now());
  const next = rows ? nextStale(rows, now, staleMs) : null;
  useEffect(() => {
    if (next == null) return;
    const timer = setTimeout(() => setNow(Date.now()), Math.max(0, next - Date.now()));
    return () => clearTimeout(timer);
  }, [next]);
  useEffect(() => {
    const seen = () => {
      if (document.visibilityState === 'visible') setNow(Date.now());
    };
    document.addEventListener('visibilitychange', seen);
    return () => document.removeEventListener('visibilitychange', seen);
  }, []);

  // The head's free width: one line of dots, then two; null until measured.
  const box = useRef<HTMLSpanElement>(null);
  const button = useRef<HTMLButtonElement>(null);
  const [width, setWidth] = useState<number | null>(null);
  useLayoutEffect(() => {
    const el = box.current;
    if (!el || typeof ResizeObserver === 'undefined') return;
    const ro = new ResizeObserver(() => setWidth(el.clientWidth));
    ro.observe(el);
    setWidth(el.clientWidth);
    return () => ro.disconnect();
  }, [ready]);

  const list = rows && needs ? ordered(rows, needs) : [];
  const [picked, setOpen] = useState(false);
  // the list is open only while it has rows: emptied while open, it shuts and stays shut when a task comes
  const open = picked && list.length > 0;
  if (picked && !list.length) setOpen(false);
  useEffect(() => {
    if (!open) return;
    // tapping the chat (anywhere off the dots and the list) closes it, and so does Escape, which goes no further (a
    // phone's card would tuck on it) and leaves focus on the dots
    const off = (e: PointerEvent) => {
      if (!(e.target instanceof Node) || !box.current?.contains(e.target)) setOpen(false);
    };
    const esc = (e: KeyboardEvent) => {
      if (e.key !== 'Escape') return;
      e.preventDefault();
      e.stopPropagation();
      setOpen(false);
      button.current?.focus();
    };
    document.addEventListener('pointerdown', off, true);
    document.addEventListener('keydown', esc, true);
    return () => {
      document.removeEventListener('pointerdown', off, true);
      document.removeEventListener('keydown', esc, true);
    };
  }, [open]);

  const layout = fit(list.length, width);
  const shown = list.slice(0, layout.shown);
  useFlyUp(box, ready, shown.map((t) => t.id).join(','));

  if (fault)
    return (
      <span className="sd-box" ref={box}>
        <button
          type="button"
          className="sd is-fault"
          aria-label={fault}
          title={fault}
          disabled={failed.every((r) => passing(r.error))}
          onClick={() => failed.forEach((r) => void r.refetch())}
        >
          <Fault label={fault} size={14} />
        </button>
      </span>
    );
  if (!needs || !list.length) return <span className="sd-box" ref={box} />;
  const asks = list.filter((t) => needs.has(t.id)).length;
  return (
    <span className="sd-box" ref={box}>
      <button
        ref={button}
        type="button"
        className="sd"
        aria-expanded={open}
        aria-label={`${list.length} open ${list.length === 1 ? 'task' : 'tasks'}${asks ? `, ${asks} ${asks === 1 ? 'needs' : 'need'} you` : ''}`}
        onClick={() => {
          if (!open) setNow(Date.now());
          setOpen(!open);
        }}
      >
        <span className="sd-g" style={{ gridTemplateRows: `repeat(${layout.lines}, var(--sd-dot))` }}>
          {shown.map((t) => (
            <i key={t.id} data-id={t.id} data-made={t.created_at} className={`sd-dot is-${dotOf(t, needs, now, staleMs)}`} />
          ))}
        </span>
        {layout.more > 0 && <span className="sd-more">+{layout.more}</span>}
      </button>
      {open && <DotList rows={list} who={who} needs={needs} now={now} staleMs={staleMs} onOpen={() => setOpen(false)} />}
    </span>
  );
}

/**
 * A dot flies up from the chat's bottom edge when its task is new: its id first shows after the first draw and the
 * task was made after that draw (a reassignment, an unsnooze or a reconnect stays quiet). Not with motion off.
 */
function useFlyUp(box: RefObject<HTMLSpanElement | null>, ready: boolean, ids: string) {
  const first = useRef<number | null>(null);
  const seen = useRef(new Set<string>());
  useLayoutEffect(() => {
    const root = box.current;
    if (!ready || !root) return;
    const drawn = first.current;
    if (drawn === null) first.current = Date.now();
    const sheet = root.closest('header')?.parentElement;
    for (const dot of root.querySelectorAll<HTMLElement>('.sd-g > [data-id]')) {
      const id = dot.dataset.id ?? '';
      if (seen.current.has(id)) continue;
      seen.current.add(id);
      const made = Date.parse(dot.dataset.made ?? '');
      if (drawn === null || !(made > drawn) || motionLevel() === 'off' || !sheet || typeof dot.animate !== 'function') continue;
      const rise = sheet.getBoundingClientRect().bottom - dot.getBoundingClientRect().top;
      dot.animate([{ transform: `translateY(${rise}px)`, opacity: 0.3 }, { transform: 'none', opacity: 1 }], { duration: 700, easing: 'cubic-bezier(.2,.8,.2,1)' });
    }
  }, [box, ready, ids]);
}

function OwnerName({ id }: { id: string }) {
  return <>{useActor(id)?.name ?? 'Someone'}</>;
}

/** The list over the chat: a row per task, its newest comment read only while the list is open. */
function DotList({ rows, who, needs, now, staleMs, onOpen }: { rows: DotTask[]; who: string; needs: ReadonlySet<string>; now: number; staleMs: number; onOpen: () => void }) {
  const byId = [...rows].sort((a, b) => (a.id < b.id ? -1 : a.id > b.id ? 1 : 0));
  // a shown row's change reads its line again
  const latest = useQuery({
    ...latestQuery(
      byId.map((t) => t.id),
      1,
      byId.map((t) => t.updated_at).join(','),
    ),
    placeholderData: keepPreviousData,
  });
  const [picked, setPicked] = useState<string | null>(null);
  return (
    <ul className="sd-drop">
      {rows.map((t) => {
        const kind = dotOf(t, needs, now, staleMs);
        const line = latest.data?.[t.id]?.[0]?.line;
        const isPicked = picked === t.id;
        return (
          <li key={t.id} className={`sd-row${kind === 'ask' ? ' is-ask' : ''}${isPicked ? ' is-picked' : ''}`}>
            <button type="button" className="sd-row-main" aria-expanded={isPicked} onClick={() => setPicked(isPicked ? null : t.id)}>
              <i className={`sd-dot is-${kind}`} role="img" aria-label={LABEL[kind]} />
              <span className="sd-t1">{t.title}</span>
              <span className="sd-age">{ageOf(t.updated_at, now)}</span>
              <span className="sd-t2">
                {t.owner_id !== who && (
                  <span className="sd-owner">
                    {t.owner_id ? <OwnerName id={t.owner_id} /> : 'No owner'}
                    {line ? ' · ' : ''}
                  </span>
                )}
                {line}
              </span>
            </button>
            {isPicked && <Picked t={t} now={now} onOpen={onOpen} />}
          </li>
        );
      })}
    </ul>
  );
}

/** A tapped row: its last 3 comments, each with its author and age, and the way to the task (its modal, over the chat). */
function Picked({ t, now, onOpen }: { t: DotTask; now: number; onOpen: () => void }) {
  const lines = useQuery(latestQuery([t.id], 3, t.updated_at)).data?.[t.id] ?? [];
  const n = t.number ?? null;
  return (
    <div className="sd-det">
      {lines.map((l, i) => (
        <p key={i} className="sd-h">
          {l.line}
          <span>
            {l.by ? <OwnerName id={l.by} /> : 'Someone'} · {ageOf(l.at, now)}
          </span>
        </p>
      ))}
      <Link className="btn" href={`/task/${n ?? encodeURIComponent(t.id)}`} onClick={onOpen}>
        {n != null ? `Open #${n}` : 'Open'}
      </Link>
    </div>
  );
}
