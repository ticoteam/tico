import { useQueries, useQuery, useQueryClient } from '@tanstack/react-query';
import { useEffect, useLayoutEffect, useRef, useState, type RefObject } from 'react';
import { useActorIdentity } from '@/data';
import { flowQuery, needsYouIds, type Flow } from '@/features/tasks/routing';
import { Fault } from '@/kit/Fault';
import { passing, useFollow, useReadFault } from '@/live';
import { motionLevel } from '@/motion';
import { HeadList, useStaleMs, type HeadRow } from './HeadList';
import { headOrder, marksFor, moreText } from './headMarks';
import { doneTasksQuery, dotRoles, openTasksQuery, type DotTask } from './queries';
import { doneLines, openOf, yourTurn } from './taskDots';
import type { ChatMessage } from './types';
import './statusDots.css';

/* An agent's tasks as marks in its chat's head, right after its name ("Tidy dots", headMarks.ts): an amber dot per
   open task that waits on the viewer, first, then a hollow ring per other open task it has in progress, at most
   HEAD_MARKS, then a quiet "+N" for the rest. Nothing open, no marks. Tapping them drops the list over the chat
   (HeadList.tsx), where a row opens its task. One stream filter keeps it live: party=<who>. */

/** The Assistant is a shared bot: its own tasks are everyone's, so it shows none. */
const isAssistant = (who: string, template: string | undefined) => who === 'bot:assistant' || template === 'assistant';

/** The open tasks `who` has, one row per task; null until every role's list is read. */
export function useOpenTasks(who: string | null) {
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
  const template = useActorIdentity(who)?.template;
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

/** Whether those lines are still being read: a chat that first loads waits a moment for them (useLanded). */
export function useDoneReading(who: string | undefined): boolean {
  const template = useActorIdentity(who)?.template;
  const on = who && !isAssistant(who, template) ? who : null;
  return useQueries({ queries: (on ? dotRoles(on) : []).map((r) => doneTasksQuery(r, on!)) }).some((r) => r.isLoading);
}

export function StatusDots({ who }: { who: string }) {
  const template = useActorIdentity(who)?.template;
  if (isAssistant(who, template)) return null;
  // a fresh count per agent: switching agents in the same head neither keeps the list open nor flies old tasks up
  return <Dots key={who} who={who} />;
}


const words = (wait: number, work: number) =>
  [wait && `${wait} ${wait === 1 ? 'task waits' : 'tasks wait'} on you`, work && `${work} in progress`].filter(Boolean).join(', ');

/** A task as a row of the list: the viewer's turn, or the agent's work. A task with one ask the viewer may snooze
    snoozes it (Needs you's own); every row has Done. */
function rowOf(t: DotTask, kind: HeadRow['kind'], flow: Flow | undefined): HeadRow {
  const entries = kind === 'wait' ? (flow?.items.find((i) => i.id === t.id)?.entries ?? []) : [];
  const ask = entries.length === 1 && entries[0]!.snoozable ? entries[0]! : null;
  return {
    key: t.id,
    kind,
    line: t.title,
    who: t.owner_id ?? null,
    at: t.updated_at,
    href: `/task/${t.number ?? encodeURIComponent(t.id)}`,
    task: t.id,
    ...(t.turn?.running && { running: true }),
    ...(ask && { snooze: { id: ask.id, ...(ask.version && { version: ask.version }), gone: { task: t.id, wait: ask.wait } } }),
  };
}

function Dots({ who }: { who: string }) {
  useFollow({ party: who });
  const { rows, reads } = useOpenTasks(who);
  // what waits on the viewer is what Needs you names: the board's Dot and the menu's count read the same list
  const flow = useQuery(flowQuery);
  // Nothing draws until the lists and Needs you are read: a mark that shows and goes a moment later says the wrong thing.
  const needs = flow.data ? new Set(needsYouIds(flow.data)) : null;
  const ready = !!rows && !!needs;
  const failed = [...reads, flow].filter((r) => r.isError && r.data === undefined);
  const fault = useReadFault('Tasks', ready ? [] : failed, ready);

  // The time the list's ages (and stale work) count from: now when drawn, then again when the page shows again (a
  // hidden tab's timers sleep) and when the list opens.
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const seen = () => {
      if (document.visibilityState === 'visible') setNow(Date.now());
    };
    document.addEventListener('visibilitychange', seen);
    return () => document.removeEventListener('visibilitychange', seen);
  }, []);

  // The head's free width, so the marks never run under its controls; null until measured.
  const box = useRef<HTMLSpanElement>(null);
  const button = useRef<HTMLButtonElement>(null);
  const [width, setWidth] = useState<number | null>(null);
  useLayoutEffect(() => {
    const el = box.current;
    if (!el || typeof ResizeObserver === 'undefined') return;
    const ro = new ResizeObserver(() => setWidth(el.clientWidth || null));
    ro.observe(el);
    setWidth(el.clientWidth || null);
    return () => ro.disconnect();
  }, [ready]);

  // the viewer's turn first, then the agent's other open work (a snoozed task is out until its snooze ends)
  const wait = rows && needs ? yourTurn(rows, needs) : [];
  const work = rows && needs ? rows.filter((t) => !needs.has(t.id) && !t.snoozed) : [];
  const stale = useStaleMs();
  const list = headOrder([...wait.map((t) => rowOf(t, 'wait', flow.data)), ...work.map((t) => rowOf(t, 'work', flow.data))], now, stale);
  const [picked, setOpen] = useState(false);
  // the list is open only while it has rows: emptied while open, it shuts and stays shut when a task comes
  const open = picked && list.length > 0;
  if (picked && !list.length) setOpen(false);
  useEffect(() => {
    if (!open) return;
    // tapping the chat (anywhere off the marks and the list) closes it, and so does Escape, which goes no further (a
    // phone's card would tuck on it) and leaves focus on the marks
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

  // the button's padding hangs outside the slot (statusDots.css: its negative margin), so none of it counts
  const marks = list.slice(0, marksFor(list.length, width, 0));
  const more = list.length - marks.length;
  useFlyUp(box, ready, marks.map((t) => t.key).join(','));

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
  const made = new Map((rows ?? []).map((t) => [t.id, t.created_at]));
  return (
    <span className="sd-box" ref={box} data-one={list.length === 1 || undefined}>
      <button
        ref={button}
        type="button"
        className="sd"
        aria-expanded={open}
        aria-label={words(wait.length, work.length)}
        onClick={() => {
          if (!open) setNow(Date.now());
          setOpen(!open);
        }}
      >
        <span className="sd-g">
          {marks.map((r) => (
            <i key={r.key} data-id={r.key} data-made={made.get(r.key)} className={r.kind === 'wait' ? 'sd-dot' : 'sd-ring'} />
          ))}
        </span>
        {more > 0 && <span className="sd-more">{moreText(more)}</span>}
      </button>
      {open && <HeadList rows={list} now={now} onGo={() => setOpen(false)} />}
    </span>
  );
}

/**
 * A mark flies up from the chat's bottom edge when its task is new: its id first shows after the first draw and the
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
      dot.animate([{ transform: `translateY(${rise}px)`, opacity: 0.3 }, { transform: 'none', opacity: 1 }], { duration: 280, easing: 'cubic-bezier(.23,1,.32,1)' });
    }
  }, [box, ready, ids]);
}
