import type { QueryKey } from '@tanstack/react-query';
import type { TaskEvent as ApiTaskEvent } from '@/api/schema';
import { queryClient } from '@/data/query-client';
import { keys } from '@/data/keys';
import { invalidateOnScreen, tabHidden, takeOwed, under } from '@/data/onScreen';
import { asksGone } from '@/data/needs';
import { faultHides } from '@/data/readFault';
import { taskMoved } from '@/data/taskReads';
import { withStatuses, type Directory, type StatusLine } from '@/data/directory';
import type { Topic, LiveEvent } from './stream';

// How the stream's rows reach the cache. A feature registers, once, what a topic's events do to its query keys:
// - a topic that carries rows (tasks, messages, letters, threads, bots, needs): `onTopic`, patching rows in place
//   by id and version (the tasks and messages patchers below are the ones to copy);
// - a topic that only says "read again" (calendar, setup, meeting_items, presence): `onRefetch`, which marks the
//   keys stale and refetches only what is on screen, at most once a second per key;
// - an area with no topic (goals, KPIs, budgets, finance, records): `quietRoot` in data/optimistic.ts.

/** A handler's channel: a topic, or `reset` (the stream could not replay: everything was marked stale). */
export type Channel = Topic | 'reset';
type Handler = (batch: never[]) => void;

const handlers = new Map<Channel, Set<Handler>>();

/** `handler(batch)` once per frame with that frame's events of `channel`, oldest first. Returns the unsubscribe. */
export function onTopic<E = LiveEvent>(channel: Channel, handler: (batch: E[]) => void): () => void {
  let set = handlers.get(channel);
  if (!set) handlers.set(channel, (set = new Set()));
  const h = handler as Handler;
  set.add(h);
  return () => void handlers.get(channel)?.delete(h);
}

export function dispatch(channel: string, batch: unknown[]): void {
  for (const h of [...(handlers.get(channel as Channel) ?? [])]) {
    try {
      h(batch as never[]);
    } catch (err) {
      console.error(err);
    }
  }
}

// ---------------------------------------------------------------- refetch-only topics

const REFETCH_GAP_MS = 1000;
/** Reads that take the server seconds (Needs you and its count, the snoozed asks, Catch up's count, Tico's feed): one
    asked for waits until the read out settles and this long after it, so a burst of changes never reads them back to
    back. The person's own writes read them at once (they invalidate directly, not through here). */
export const HEAVY_GAP_MS = 4000;
const HEAVY: readonly QueryKey[] = [['flow'], ['flow-snoozed'], ['needs'], ['tico', 'feed'], ['threads', 'catch-up']];
const isHeavy = (key: QueryKey) => HEAVY.some((root) => under(key, root));
const refetchedAt = new Map<string, number>();
const trailing = new Map<string, ReturnType<typeof setTimeout>>();
/** Heavy keys waiting on a read out before their gap starts. */
const awaiting = new Set<string>();
/** The keys a waiting read was asked to make after the read in flight (`afterRead`), by key. */
const trailingAfterRead = new Set<string>();
let pendingRefetch = new WeakSet<Promise<unknown>>();
/** Bumped by resetPatchState: a read that settles after it schedules nothing. */
let epoch = 0;

// ---------------------------------------------------------------- a hidden tab

/** The tab shows: each query marked stale while it was hidden and on screen now reads once, after any read out. */
export function flushHidden(): void {
  const cache = queryClient.getQueryCache();
  for (const hash of takeOwed()) {
    const q = cache.get(hash);
    if (!q?.isActive()) continue;
    // a change arriving now (the stream's replay after a reconnect) joins this read's gap, not a second read at once
    refetchedAt.set(JSON.stringify(q.queryKey), Date.now());
    refetchAfterRead(q.queryKey, true);
  }
}

if (typeof document !== 'undefined')
  document.addEventListener('visibilitychange', () => {
    if (!tabHidden()) flushHidden();
  });

// ---------------------------------------------------------------- reading again

function refetchAfterRead(key: QueryKey, exact = false): void {
  const cache = queryClient.getQueryCache();
  for (const q of cache.findAll({ queryKey: key, exact })) {
    const filters = { queryKey: q.queryKey, exact: true };
    const pending = q.state.fetchStatus !== 'idle' && q.promise;
    if (!pending) {
      invalidateOnScreen(filters);
      continue;
    }
    // Invalidation alone can be cleared by the first reply. Let that read settle, then invalidate again.
    void queryClient.invalidateQueries({ ...filters, refetchType: 'none' });
    if (pendingRefetch.has(pending)) continue;
    const waiting = pendingRefetch;
    waiting.add(pending);
    const settled = () => {
      if (waiting === pendingRefetch && cache.get(q.queryHash) === q) refetchAfterRead(q.queryKey, true);
    };
    void pending.then(settled, settled);
  }
}

/** The reads out under `key`, settled together; null when none is out. */
function readsOut(key: QueryKey): Promise<unknown> | null {
  const out = queryClient
    .getQueryCache()
    .findAll({ queryKey: key })
    .flatMap((q) => (q.state.fetchStatus !== 'idle' && q.promise ? [q.promise] : []));
  return out.length ? Promise.allSettled(out) : null;
}

function refetchSoon(key: QueryKey, afterRead = false): void {
  const id = JSON.stringify(key);
  // a read already waiting takes this one's ask too: after the read in flight, if either asked so
  if (afterRead) trailingAfterRead.add(id);
  if (trailing.has(id) || awaiting.has(id)) return;
  const heavy = isHeavy(key);
  const gap = heavy ? HEAVY_GAP_MS : REFETCH_GAP_MS;
  // Stale now, so a page opened meanwhile reads it; what is on screen reads once the gap has passed.
  const later = (wait: number) => {
    void queryClient.invalidateQueries({ queryKey: key, refetchType: 'none' });
    trailing.set(id, setTimeout(go, wait));
  };
  const go = () => {
    trailing.delete(id);
    const out = heavy ? readsOut(key) : null;
    if (out) {
      // a heavy read still out: its gap starts when it settles, and then this one reads (it may predate the change)
      void queryClient.invalidateQueries({ queryKey: key, refetchType: 'none' });
      awaiting.add(id);
      const at = epoch;
      void out.then(() => {
        if (at !== epoch || !awaiting.delete(id)) return;
        refetchedAt.set(id, Date.now());
        later(gap);
      });
      return;
    }
    refetchedAt.set(id, Date.now());
    if (trailingAfterRead.delete(id)) refetchAfterRead(key);
    else invalidateOnScreen({ queryKey: key, refetchType: 'active' }, { cancelRefetch: false });
    const started = heavy ? readsOut(key) : null;
    const at = epoch;
    // the next one's gap counts from when this read settles, not from when it started
    if (started) void started.then(() => at === epoch && refetchedAt.set(id, Date.now()));
  };
  const wait = (refetchedAt.get(id) ?? -Infinity) + gap - Date.now();
  if (wait <= 0) return go();
  later(wait);
}

/** For a topic that only signals: the keys each event makes stale. Returns the unsubscribe. */
export function onRefetch<E = LiveEvent>(topic: Topic, keysFor: (event: E) => QueryKey[], afterRead = false): () => void {
  return onTopic<E>(topic, (batch) => {
    const seen = new Map<string, QueryKey>();
    for (const e of batch) for (const k of keysFor(e)) seen.set(JSON.stringify(k), k);
    for (const k of seen.values()) refetchSoon(k, afterRead);
  });
}

const patchResetListeners = new Set<() => void>();

/** Subscribe to resetPatchState() (called by stopLive() on sign-out and teardown). */
export function onPatchReset(fn: () => void): () => void {
  patchResetListeners.add(fn);
  return () => void patchResetListeners.delete(fn);
}

export function resetPatchState(): void {
  for (const t of trailing.values()) clearTimeout(t);
  trailing.clear();
  awaiting.clear();
  trailingAfterRead.clear();
  refetchedAt.clear();
  takeOwed();
  epoch++;
  pendingRefetch = new WeakSet();
  for (const fn of [...patchResetListeners]) fn();
}

// ---------------------------------------------------------------- tasks

/** The fields of a task row the patcher reads (GET /api/v2/tasks rows carry many more). */
export interface TaskRow {
  id: string;
  version?: number;
  status?: string;
  pipeline_id?: string | null;
  stage_id?: string | null;
  owner_id?: string | null;
  requester_id?: string | null;
  /** Who the task is for, kept across stage moves (owner_id is who has it now). */
  assignee_id?: string | null;
  /** The task above it, where the reader may read that one (backend task_views). */
  parent_id?: string | null;
  lane?: string;
  snoozed?: boolean;
}
/** GET /api/v2/tasks: `cursor` starts with the change number (backend/task_reads.py). */
export interface TaskList<T extends TaskRow = TaskRow> {
  tasks: T[];
  cursor?: string;
  /** More rows past this page (a keyset start). */
  next_after?: string | null;
}
/** backend/api_schemas/live_events.py TaskEvent; a followed task's access loss is `{task_id, gone}` with no seq. */
export type TaskEvent<T extends TaskRow = TaskRow> = Omit<ApiTaskEvent, 'task'> & { task?: T };

/** The change number a task list was read at; -1 when it does not say. */
export function listSeq(list: { cursor?: unknown } | undefined): number {
  const n = parseInt(String(list?.cursor ?? ''), 10);
  return Number.isFinite(n) ? n : -1;
}

// `exact` changes only whether an unknown name is refused, never which rows a list holds.
const PAGING = new Set(['limit', 'per_stage_limit', 'sort', 'brief', 'offset', 'after', 'snoozed', 'exact', 'counts']);
/** A task sent again only for its status line (backend task_reads: a run, or what lets its agent run, moved): it
    changes no filter's answer a list read, so a row held is replaced in place and nothing is read again. */
const STATUS_KINDS = new Set(['run', 'status']);
export const statusOnly = (e: { kind?: string; kinds?: string[] }) => (e.kinds?.length ? e.kinds : [e.kind ?? '']).every((k) => STATUS_KINDS.has(k));
/** Whether a task event may change how many tasks a shelf on `pipeline` holds: any change but its status line to a task
    on it, as a shelf's count takes the list's filters (a search on its title, its labels, Waiting on through its
    relations and asks, Late through a visit) and a task shared with the reader arrives without `was`. One whose status,
    owner, pipeline or readers moved (`was`) counts on the pipeline it left too (`was.pipeline`); from a server that does
    not say which, on every pipeline. A task on neither moves nothing here. */
export const shelfMoved = (e: TaskEvent, pipeline: unknown): boolean =>
  !statusOnly(e) &&
  (!!e.gone || !e.task || e.task.pipeline_id === pipeline || (!!e.was && (!('pipeline' in e.was) || e.was.pipeline === pipeline)));
/** Change kinds that may bring a task into a list whose filter only the server answers by who may take it up
    (`claimable`, backend task_list_routes claimable_match: its owner, privacy, pipeline, assignee and status, which move
    with `was`): a new task, a snooze put or lifted, a delete. An edit of a task not held changes nothing there. */
const JOINS = new Set(['insert', 'snooze', 'delete']);
const mayJoin = (e: TaskEvent) => !!e.was || (e.kinds?.length ? e.kinds : [e.kind ?? '']).some((k) => JOINS.has(k));
const isActor = (v: unknown) => typeof v === 'string' && /^(human|bot):/.test(v);

/**
 * Whether a task belongs in a list read with these GET /api/v2/tasks params: true, false, or null when a filter is
 * one only the server can answer (search, labels, Late, Waiting on...). Rules from backend task_filters.
 */
export function taskMatches(t: TaskRow, params: Record<string, unknown> | undefined): boolean | null {
  const p = params ?? {};
  let unsure = false;
  for (const [k, v] of Object.entries(p)) {
    if (v == null || v === '' || PAGING.has(k)) continue;
    const s = String(v);
    if (k === 'status') {
      if (s !== 'all' && !s.split(',').includes(String(t.status))) return false;
    } else if (k === 'pipeline') {
      if (t.pipeline_id !== s) return false;
    } else if (k === 'stage') {
      if (t.stage_id !== s) return false;
    } else if (k === 'lane') {
      if (t.lane !== s) return false;
    } else if (k === 'owner' || k === 'requester' || k === 'assignee') {
      if (!isActor(v)) unsure = true;
      else if ((k === 'owner' ? t.owner_id : k === 'requester' ? t.requester_id : t.assignee_id) !== s) return false;
    } else if (k === 'owners') {
      // any of them (backend/task_match.py), as a team's list reads its members' tasks
      const ids = s.split(',');
      if (!ids.every(isActor)) unsure = true;
      else if (!ids.includes(String(t.owner_id))) return false;
    } else unsure = true;
  }
  const snoozed = p.snoozed ?? (p.status === 'all' ? 'all' : 'hide');
  if (snoozed === 'hide' && t.snoozed) return false;
  if (snoozed === 'only' && !t.snoozed) return false;
  return unsure ? null : true;
}

function same(a: unknown, b: unknown): boolean {
  if (a === b) return true;
  if (!a || !b || typeof a !== 'object' || typeof b !== 'object' || Array.isArray(a) !== Array.isArray(b)) return false;
  const ka = Object.keys(a);
  if (ka.length !== Object.keys(b).length) return false;
  const ra = a as Record<string, unknown>;
  const rb = b as Record<string, unknown>;
  return ka.every((k) => Object.hasOwn(rb, k) && same(ra[k], rb[k]));
}

const older = (incoming: { version?: number }, held: { version?: number }) =>
  incoming.version != null && held.version != null && incoming.version < held.version;

/**
 * Fold a frame's task events into one list. Returns the same list when nothing changed, and keeps every row
 * that did not change, so only changed rows redraw. `unsure`: an event touched the list in a way only the server
 * can settle (its filters), so the caller reads the list again.
 */
export function patchTaskList<T extends TaskRow>(
  list: TaskList<T>,
  events: TaskEvent<T>[],
  params?: Record<string, unknown>,
): { list: TaskList<T>; unsure: boolean; reset?: boolean } {
  const at = listSeq(list);
  let tasks = list.tasks;
  let unsure = false;
  // in made order (the list beside an open task's Newest, Oldest) with rows past this page, a new task may sort past
  // the rows read, and moves the page's end: the list starts again from its first page (`reset`), its pages read so far
  // and a More on its way dropped
  const paged = !!list.next_after && (params?.sort === 'newest' || params?.sort === 'oldest');
  // a stage by priority (Tico's order for the reader): a task new to it is read again in its place, never added at the end
  const ranked = params?.sort === 'priority';
  const queued = inQueue(params);
  const edit = () => {
    if (tasks === list.tasks) tasks = [...tasks];
    return tasks;
  };
  for (const e of events) {
    if (e.seq != null && at >= e.seq) continue; // the list was read after this change
    const id = e.id ?? e.task_id;
    if (!id) continue;
    const i = tasks.findIndex((t) => t.id === id);
    if (e.gone || !e.task) {
      if (e.gone && i >= 0) edit().splice(i, 1);
      continue;
    }
    if (statusOnly(e)) {
      const held = i >= 0 ? (tasks[i] as T) : undefined;
      if (held && !older(e.task, held) && !same(held, e.task)) edit()[i] = e.task;
      continue;
    }
    const fits = taskMatches(e.task, params);
    if (i < 0) {
      if (fits && paged) return { list, unsure: false, reset: true };
      if (fits && ranked) unsure = true;
      else if (fits) {
        // shown at once; in a queue order its place may be elsewhere, so the list is read again for it
        edit().push(e.task);
        if (queued) unsure = true;
      }
      else if (fits === null) unsure = true;
      continue;
    }
    const held = tasks[i] as T;
    if (fits === false) edit().splice(i, 1);
    else if (!older(e.task, held) && !same(held, e.task)) {
      if (queued && moves(held, e.task)) unsure = true;
      edit()[i] = e.task;
    }
    if (fits === null) unsure = true;
  }
  return { list: tasks === list.tasks ? list : { ...list, tasks }, unsure };
}

/** A Flow shelf's loaded pages with each status-only change (a run, the status line) to a row they hold put in place,
    when newer than its page's read and not older than the row: it moves no row, page boundary or claimability. The
    same object when nothing changed, and every page and row that did not change kept. */
export function patchFlowStatus<D extends { pages: TaskList[] }>(data: D, batch: readonly TaskEvent[]): D {
  let pages = data.pages;
  for (const e of batch) {
    if (e.gone || !e.task || !statusOnly(e)) continue;
    const id = e.id ?? e.task_id;
    for (let p = 0; p < pages.length; p++) {
      const page = pages[p];
      if (!page || (e.seq != null && e.seq <= listSeq(page))) continue;
      const i = page.tasks.findIndex((t) => t.id === id);
      const held = page.tasks[i];
      if (!held || older(e.task, held) || same(held, e.task)) continue;
      if (pages === data.pages) pages = [...pages];
      const tasks = [...page.tasks];
      tasks[i] = e.task;
      pages[p] = { ...page, tasks };
    }
  }
  return pages === data.pages ? data : { ...data, pages };
}

/** A pipeline in the server's queue order (a board, and the list beside a task in Board order): a task new to it, or a
    row whose rank or stage changes, may belong elsewhere in it, so the list is read again for its place. */
const inQueue = (params: Record<string, unknown> | undefined): boolean => !!params?.pipeline && !params.sort;

/** Whether a change may move a task in a pipeline's queue order (rank, then no rank, then oldest, then id, within its
    stage). An event that leaves rank out says nothing about it. */
const moves = (held: { rank?: unknown; stage_id?: unknown }, next: { rank?: unknown; stage_id?: unknown }): boolean =>
  ('rank' in next && next.rank !== held.rank) || ('stage_id' in next && next.stage_id !== held.stage_id);

function patchTasks(batch: TaskEvent[]): void {
  const bulk = batch.some((e) => e.bulk);
  if (bulk) {
    invalidateOnScreen({ queryKey: ['tasks'], predicate: (q) => q.queryKey[1] !== 'flow' }, { cancelRefetch: false });
    refetchSoon(['tasks', 'flow'], true);
    batch = batch.filter((e) => !e.bulk);
  }
  if (!batch.length) return;
  for (const [key, data] of queryClient.getQueriesData<TaskList>({ queryKey: ['tasks', 'list'] })) {
    // A stage by priority is in the server's order, which any change to its rows may move: whatever touches it reads
    // it again, after any read already out (that read may be from before this). The patch only shows the change meanwhile.
    const ranked = (key[2] as { sort?: unknown } | undefined)?.sort === 'priority';
    // either order is the server's: a read already out may be from before the change, so it reads again after it
    const ordered = ranked || inQueue(key[2] as Record<string, unknown> | undefined);
    if (!data || !Array.isArray(data.tasks)) {
      if (ranked) refetchSoon(key, true);
      continue;
    }
    const state = queryClient.getQueryState(key);
    // A task event cannot restore access to a list whose read was refused.
    if (state && faultHides({ isError: state.status === 'error', error: state.error, data })) continue;
    const { list, unsure, reset } = patchTaskList(data, batch, key[2] as Record<string, unknown> | undefined);
    if (reset) {
      void queryClient.invalidateQueries({ queryKey: key, exact: true });
      continue;
    }
    if (list !== data) queryClient.setQueryData(key, list);
    if (unsure || (ranked && list !== data)) refetchSoon(key, ordered);
  }
  // A shelf's count (its pill's, a one-row read) is the server's total: a row patched in or out would leave it as it
  // was, so a change that may move a task onto or off a shelf (shelfMoved) reads it again.
  for (const [key] of queryClient.getQueriesData({ queryKey: ['tasks', 'shelf-count'] })) {
    const pipeline = (key[2] as { pipeline?: unknown } | undefined)?.pipeline;
    if (batch.some((e) => shelfMoved(e, pipeline))) refetchSoon(key, true);
  }
  // Flow needs the server's claimability and page boundaries (relationship names come from their own query). A status
  // line moves none of them: a row a page holds takes it in place, and nothing is read again for it.
  for (const [key, data] of queryClient.getQueriesData<{ pages: TaskList[] }>({ queryKey: ['tasks', 'flow'] })) {
    const params = key[2] as Record<string, unknown>;
    if (bulk) continue;
    if (!data) {
      refetchSoon(key, true);
      continue;
    }
    const patched = patchFlowStatus(data, batch);
    if (patched !== data) {
      queryClient.setQueryData(key, patched);
      // If a read was already out before this event, its older answer can still overwrite the patch: reread after it.
      if (queryClient.getQueryState(key)?.fetchStatus === 'fetching') refetchSoon(key, true);
    }
    if (batch.some((e) => {
      if (!e.gone && e.task && statusOnly(e)) return false;
      const id = e.id ?? e.task_id;
      const held = data.pages.some((page) => (e.seq == null || e.seq > listSeq(page)) && page.tasks.some((task) => task.id === id));
      if (held) return true;
      if (!e.task || statusOnly(e) || taskMatches(e.task, params) === false) return false;
      // a claimable list's filter is the server's alone: only a change that may bring a task into it reads it again
      return !params.claimable || mayJoin(e);
    })) refetchSoon(key, true);
  }
  const last = new Map<string, TaskEvent>();
  // A relation (a sub-task filed or taken off) on any event of the batch, not only its last: a later update of the same
  // task in the frame never hides it.
  const related = new Set<string>();
  // A matter's key date changed or was marked done (an `obligations` change), or a ❓ was put or cleared (`question`: who
  // it waits on is in the task's waits, which the row leaves out), on any event of the batch, likewise.
  const dated = new Set<string>();
  // Its two-way issue sync was held, paused or settled (a `sync` change): the row leaves out the pair, read under its own key.
  const synced = new Set<string>();
  const files = new Set<string>();
  for (const e of batch) {
    const id = e.id ?? e.task_id;
    if (id) last.set(id, e);
    // A paid shot to reconcile came or went (backend/paid_renders.py): the row carries no waits, so the task reads them again.
    if (id && (e.kinds?.includes('relation') || e.kinds?.includes('shots'))) related.add(id);
    if (id && (e.kinds?.includes('obligations') || e.kinds?.includes('question'))) dated.add(id);
    if (id && e.kinds?.includes('sync')) synced.add(id);
    if (id && e.kinds?.includes('files')) files.add(id);
  }
  for (const [id, e] of last) {
    taskMoved(id);
    const detail = ['tasks', 'detail', id];
    if (e.gone) {
      queryClient.removeQueries({ queryKey: detail });
      // A sub-task gone from the reader: the task above that holds it reads its children again.
      for (const [key, held] of queryClient.getQueriesData<{ children?: { id: string }[] }>({ queryKey: ['tasks', 'detail'] }))
        if (key.length === 3 && held?.children?.some((c) => c.id === id)) invalidateOnScreen({ queryKey: key, exact: true }, { cancelRefetch: true });
      continue;
    }
    const held = queryClient.getQueryData<TaskRow & { waits?: { requirement_id: string | null }[] }>(detail);
    const task = e.task;
    // Writing the same data still counts as a write (and a redraw): only a real change is set. Set before any read is
    // asked for below: a write marks the detail fresh, so after one it would hide that the read is still owed.
    if (task && held && !older(task, held) && !same({ ...held, ...task }, held)) queryClient.setQueryData(detail, { ...held, ...task });
    // A sub-task filed under it or taken off (a relation): its children are read again (a second review's pill).
    // A read already in flight is from before the change: it starts again. A task with paid shots to reconcile reads its
    // waits again on any change: the row carries only their summary, and who they wait on may have moved.
    const shots = !!held?.waits?.some((w) => w.requirement_id?.startsWith('paid_render:'));
    if (held && (related.has(id) || shots)) invalidateOnScreen({ queryKey: detail, exact: true }, { cancelRefetch: true });
    // A matter's key date changed or was marked done (an `obligations` change on its task): the stream's row leaves out
    // the matter, so the task's read, with its dates, starts again.
    if (dated.has(id)) invalidateOnScreen({ queryKey: detail, exact: true }, { cancelRefetch: true });
    // A first read in flight may be from before the change (a pause): it reads again once that read lands.
    if (synced.has(id)) refetchAfterRead([...detail, 'sync']);
    // A file or a linked page changed: whatever the task view reads under its detail key (not the detail itself).
    if (files.has(id))
      invalidateOnScreen(
        { predicate: (q) => q.queryKey.length > 3 && same(q.queryKey.slice(0, 3), detail) },
        { cancelRefetch: false },
      );
  }
  // A sub-task's change shows on the task above it (the ask card's review pill), found by the row's parent_id: its status
  // lands in that task's children. One those children do not hold yet (just filed), or a read of them in flight from
  // before the change, reads them again.
  for (const [id, e] of last) {
    const above = e.task?.parent_id;
    const key = ['tasks', 'detail', above ?? ''];
    const held = above ? queryClient.getQueryData<{ children?: { id: string; status: string }[] }>(key) : undefined;
    if (!held) continue;
    const kids = held.children ?? [];
    const kid = kids.find((c) => c.id === id);
    const status = e.task?.status;
    if (kid && status && kid.status !== status) queryClient.setQueryData(key, { ...held, children: kids.map((c) => (c.id === id ? { ...c, status } : c)) });
    if (!kid || queryClient.getQueryState(key)?.fetchStatus === 'fetching') invalidateOnScreen({ queryKey: key, exact: true }, { cancelRefetch: true });
  }
}

/** A task row's email send (GET /api/v2/tasks `email_send`): the newest send that belongs to it or whose OK sits on it. */
interface RowSend {
  id: string;
  state: string;
  send_after: string;
  finished_at: string | null;
  detail: string;
  /** On its own case's row only: the day it is held for, or null once it is not. */
  not_before?: string | null;
}

/** A send moved (backend/modules/channels/mail/email_sending.py `moved` sends its tasks again): wherever the send itself is shown (the toast
    after Approve, the email's tab), its state is taken from the row, not read again. Only a send something holds. */
function patchSends(batch: TaskEvent<TaskRow & { email_send?: RowSend | null }>[]): void {
  for (const e of batch) {
    const s = e.task?.email_send;
    if (!s) continue;
    const key = keys.emailSend(s.id);
    if (!queryClient.getQueryCache().find({ queryKey: key, exact: true })) continue;
    const held = queryClient.getQueryData<Partial<RowSend>>(key);
    if (held && same({ ...held, ...s }, held)) continue;
    queryClient.setQueryData(key, { ...held, ...s });
  }
}

// ---------------------------------------------------------------- messages

/** A timeline row (GET /api/v2/threads/{id}/timeline `messages`), and a message as a `messages` event carries it. */
export interface MessageRow {
  id: string;
  seq?: number | null;
  revision?: number;
  conversation_id?: string;
  thread_id?: string;
  depth?: number;
  deleted?: boolean;
  body?: string | null;
  in_reply_to?: string | null;
  /** On a task's thread: the agent whose session it is in; null for a comment. */
  session_agent_id?: string | null;
  recipient_id?: string | null;
  refs?: Record<string, unknown>;
  /** The message it answers, quoted (threads.reply_quotes). */
  reply_to?: { id: string; excerpt?: string } | null;
}

/** One view of a task's thread (GET .../timeline `comments=true` or `session=<agent>`), a timeline key's fourth part:
    the comments, or one agent's session (its stamped messages and those that @mention it). */
export type TimelineView = { comments: true } | { session: string };
export interface Timeline<M extends MessageRow = MessageRow> {
  messages: M[];
  next_cursor?: string | number | null;
}
/** One timeline read, or the pages of an infinite one (in either order: rows are placed by seq). */
export type TimelineData<M extends MessageRow = MessageRow> =
  | Timeline<M>
  | { pages: Timeline<M>[]; pageParams: unknown[] };
/** docs/dev/threads-contract.md section 9. A chat goal change is `goal_id` and `goal` instead. */
export interface MessageEvent<M extends MessageRow = MessageRow> {
  seq?: number;
  actor?: string | null;
  at?: string;
  id?: string;
  conversation_id?: string;
  thread_id?: string;
  root_id?: string;
  message_seq?: number | null;
  revision?: number;
  message?: M;
  deleted?: boolean;
  goal_id?: string;
}

const pagesOf = <M extends MessageRow>(d: TimelineData<M>): Timeline<M>[] => ('pages' in d ? d.pages : [d]);
const rebuild = <M extends MessageRow>(d: TimelineData<M>, pages: Timeline<M>[]): TimelineData<M> =>
  'pages' in d ? { ...d, pages } : (pages[0] as Timeline<M>);
const convOf = (m: MessageRow) => m.thread_id ?? m.conversation_id;
const seqOf = (m: MessageRow) => (typeof m.seq === 'number' ? m.seq : Infinity);

/**
 * Put one message into a timeline of `threadId`: replace it where it is (a revision older than the one held is
 * ignored, an equal one with the same content changes nothing), or place it after the last message of its own
 * thread with a lower seq, past that message's replies. A message of another thread the timeline holds nothing
 * of is left out. Returns the same data when nothing changed.
 */
export function upsertMessage<M extends MessageRow>(data: TimelineData<M>, threadId: string, msg: M): TimelineData<M> {
  const pages = pagesOf(data);
  for (let p = 0; p < pages.length; p++) {
    const rows = (pages[p] as Timeline<M>).messages;
    const i = rows.findIndex((m) => m.id === msg.id);
    if (i < 0) continue;
    const held = rows[i] as M;
    if (!msg.deleted && (msg.revision ?? 0) < (held.revision ?? 0)) return data;
    const next = { ...held, ...msg };
    if (same(next, held)) return data;
    const copy = [...pages];
    copy[p] = { ...(pages[p] as Timeline<M>), messages: rows.with(i, next) };
    return rebuild(data, copy);
  }
  const conv = convOf(msg);
  const seq = seqOf(msg);
  // The anchor: the last row of the message's own thread with a lower seq, in the page that holds it.
  let ap = -1;
  let ai = -1;
  let best = -Infinity;
  for (const [p, page] of pages.entries())
    for (const [i, m] of page.messages.entries()) {
      const s = seqOf(m);
      if (convOf(m) === conv && s < seq && s > best) [best, ap, ai] = [s, p, i];
    }
  const copy = [...pages];
  if (ap >= 0) {
    const [p, i] = [ap, ai];
    const rows = (pages[p] as Timeline<M>).messages;
    const depth = rows[i]?.depth ?? 0;
    let j = i + 1;
    while (j < rows.length && ((rows[j]?.depth ?? 0) > depth || seqOf(rows[j] as M) < seq)) j++;
    copy[p] = { ...(pages[p] as Timeline<M>), messages: rows.toSpliced(j, 0, { depth, ...msg }) };
    return rebuild(data, copy);
  }
  if (conv !== threadId) return data;
  // The thread's first message we hold, or older than all of them: into the page with the newest rows.
  if (!pages.length) return data;
  let p = 0;
  let newest = -Infinity;
  for (const [k, page] of pages.entries()) {
    const top = Math.max(-Infinity, ...page.messages.map(seqOf).filter(Number.isFinite));
    if (top > newest) [newest, p] = [top, k];
  }
  const rows = (pages[p] as Timeline<M>).messages;
  const j = rows.findIndex((m) => convOf(m) === conv && seqOf(m) > seq);
  copy[p] = { ...(pages[p] as Timeline<M>), messages: rows.toSpliced(j < 0 ? rows.length : j, 0, { depth: 0, ...msg }) };
  return rebuild(data, copy);
}

/** Take one row out (a pending row whose real message has landed). Returns the same data when it is not there. */
export function removeMessage<M extends MessageRow>(data: TimelineData<M>, id: string): TimelineData<M> {
  const pages = pagesOf(data);
  const p = pages.findIndex((page) => page.messages.some((m) => m.id === id));
  if (p < 0) return data;
  const copy = [...pages];
  const page = pages[p] as Timeline<M>;
  copy[p] = { ...page, messages: page.messages.filter((m) => m.id !== id) };
  return rebuild(data, copy);
}

const heldIn = <M extends MessageRow>(d: TimelineData<M>, id: string): M | undefined => {
  for (const page of pagesOf(d)) {
    const m = page.messages.find((x) => x.id === id);
    if (m) return m;
  }
  return undefined;
};

/**
 * Whether a message belongs in a view of a task's thread, as the server's filter (threads.session_sql) decides it:
 * true or false, or null when only the server can say (an @mention of the agent, which its deliveries record; an
 * answer to a comment that is not loaded). One the view holds stays (an edit).
 */
export function inView(view: TimelineView, m: MessageRow, held: TimelineData): boolean | null {
  if (heldIn(held, m.id)) return true;
  const agent = m.session_agent_id ?? null;
  const mentions = (m.body ?? '').includes('@');
  if ('session' in view) {
    if (agent === view.session) return true;
    // another agent's message is in it only when it @mentions this one; a comment, also when it is a person's Reply to
    // it (an @mention of its author): the server's deliveries say which
    if (agent) return mentions ? null : false;
    return mentions || !!m.in_reply_to ? null : false;
  }
  if (!agent) return true;
  if (!m.in_reply_to) return false;
  const replied = heldIn(held, m.in_reply_to);
  return replied ? !replied.session_agent_id : null;
}

/** The held rows that quote message `id`, quoting nothing of it (it was deleted). */
function unquote(data: TimelineData, id: string): TimelineData {
  const pages = pagesOf(data);
  let changed = false;
  const copy = pages.map((pg) => {
    if (!pg.messages.some((m) => m.reply_to?.id === id && m.reply_to.excerpt)) return pg;
    changed = true;
    return { ...pg, messages: pg.messages.map((m) => (m.reply_to?.id === id ? { ...m, reply_to: { ...m.reply_to, excerpt: '' } } : m)) };
  });
  return changed ? rebuild(data, copy) : data;
}

const viewOf = (key: QueryKey): TimelineView | null => {
  const v = key[3] as Partial<{ comments: true; session: string }> | undefined;
  return v && typeof v === 'object' && (v.comments === true || typeof v.session === 'string') ? (v as TimelineView) : null;
};

function patchMessages(batch: MessageEvent[]): void {
  const timelines = queryClient
    .getQueriesData<TimelineData>({ queryKey: ['thread'] })
    .filter(([key, data]) => key[2] === 'timeline' && typeof key[1] === 'string' && data);
  if (!timelines.length) return;
  for (const [key, data] of timelines) {
    const threadId = key[1] as string;
    const view = viewOf(key);
    let next = data as TimelineData;
    let unsure = false;
    for (const e of batch) {
      if (!e.id || e.goal_id) continue;
      if (e.conversation_id !== threadId && e.thread_id !== threadId && e.root_id !== threadId) continue;
      // a deleted message as a timeline read gives it (threads._message_out): no words, files, recipient or quote, and
      // nothing it answers; a reply that quotes it quotes nothing (its body is '' on the server)
      const row: MessageRow = e.deleted
        ? { id: e.id, deleted: true, body: null, in_reply_to: null, recipient_id: null, refs: {}, reply_to: null, ...(e.revision != null && { revision: e.revision }) }
        : { ...(e.message as MessageRow), id: e.id };
      if (e.deleted) next = unquote(next, e.id);
      if (e.deleted && !pagesOf(next).some((pg) => pg.messages.some((m) => m.id === e.id))) continue;
      if (view && !e.deleted) {
        const fits = inView(view, row, next);
        if (fits === null) unsure = true;
        if (!fits) continue;
      }
      next = upsertMessage(next, threadId, row);
    }
    if (next !== data) queryClient.setQueryData(key, next);
    // the server's filter decides what this view cannot: it reads again
    if (unsure) refetchSoon(key);
  }
}

/** Whether Needs you's list as held (features/tasks flowQuery, under ['flow']) is the server's at `version`: the
    version covers every item and its place (backend/views_needs.py needs_marks), so its rows are the server's own. */
function heldNeedsVersion(version: string | null | undefined): boolean {
  const held = queryClient.getQueryData<{ version?: string | null; sorting?: boolean }>(['flow']);
  return !!version && held?.version === version && !held.sorting;
}

// ---------------------------------------------------------------- agents' status lines

/** backend/events.py `_bots`: an agent's status line; `status` is null before it has one. `sidebar`: its slug, when its
    sidebar's sections or pins changed. */
interface BotEvent {
  bot?: string;
  status?: StatusLine | null;
  sidebar?: string;
}

/** A held sidebar with a card that counts tasks (backend/cards.py `tasks_by_stage`). */
const countsTasks = (place: unknown) =>
  !!(place as { pins?: { card?: { template?: string } | null }[] } | undefined)?.pins?.some((p) => p.card?.template === 'tasks_by_stage');

/** A task sent again only for its run or what it waits on (backend task_reads `run_moved`, `status_moved`): it moves no
    tasks-by-stage count. Any other change may (a move, a snooze, a relation, access gained or lost...): a sidebar
    holding one reads again, at most once a second (`refetchSoon`). */
const RUN_KINDS = new Set(['run', 'status', 'shots']);
const runOnly = (e: TaskEvent) => !e.gone && !e.bulk && (e.kinds?.length ? e.kinds : [e.kind ?? '']).every((k) => RUN_KINDS.has(k));

function patchDirectory(batch: BotEvent[]): void {
  const held = queryClient.getQueryData<Directory>(keys.directory());
  if (!held) return;
  // the frame's lines in one copy of the directory, never one copy per agent
  const dir = withStatuses(held, batch.flatMap((e) => (e.bot ? [[e.bot, e.status] as const] : [])));
  if (!dir) refetchSoon(keys.directory()); // an agent it does not hold yet
  else if (dir !== held) queryClient.setQueryData(keys.directory(), dir);
}

// ---------------------------------------------------------------- threads

/** A row of the Threads list (GET /api/v2/threads `threads` and `dms`), as much of it as a patch reads. */
export interface ThreadListRow {
  id: string;
  last_message_at?: string | null;
  archived_at?: string | null;
  parent_id?: string | null;
  last_seq?: number;
  last_unread_seq?: number;
  pinned?: boolean;
  pinned_for_everyone?: boolean;
  me?: { unread?: number; activity?: boolean; pinned?: boolean };
  members?: unknown;
  task_id?: string | null;
  /** Holds an open @ of the viewer: only a fresh list read knows (the sidebar's `attention`). */
  mentioned?: boolean;
}

/** The Threads list as cached under `keys.threads.list()`: pages of rows, newest first. */
export interface ThreadListData<T extends ThreadListRow = ThreadListRow> {
  pages: { rows: T[]; next: string | null }[];
  pageParams: unknown[];
}

/** One frame of the `threads` topic (docs/dev/threads-contract.md 9). */
export interface ThreadEvent<T extends ThreadListRow = ThreadListRow> {
  thread_id?: string;
  root_id?: string;
  kind?: string;
  thread?: Partial<T> & { id?: string };
  gone?: boolean;
  counters?: { last_seq?: number; last_unread_seq?: number };
  pinned?: boolean;
  pinned_for_everyone?: boolean;
  last_read_seq?: number;
  last_seq?: number;
  last_unread_seq?: number;
  unread?: boolean;
  unread_count?: number;
  message_id?: string;
}

const FULL_THREAD = new Set(['created', 'renamed', 'unarchived', 'audience', 'members']);
const unreadIn = (t: ThreadListRow) => Number(t.me?.unread) || 0;

function mapThreads<T extends ThreadListRow>(data: ThreadListData<T>, fn: (t: T) => T | null): ThreadListData<T> {
  let changed = false;
  const pages = data.pages.map((p) => {
    const rows: T[] = [];
    for (const t of p.rows) {
      const next = fn(t);
      if (next !== t) changed = true;
      if (next) rows.push(next);
    }
    return changed ? { ...p, rows } : p;
  });
  return changed ? { ...data, pages } : data;
}

function threadFirst<T extends ThreadListRow>(data: ThreadListData<T>, row: T): ThreadListData<T> {
  const rest = mapThreads(data, (t) => (t.id === row.id ? null : t));
  const [first, ...more] = rest.pages;
  if (!first) return data;
  return { ...rest, pages: [{ ...first, rows: [row, ...first.rows] }, ...more] };
}

/**
 * The Threads list after one event. The same object when nothing it holds changed; null when the event names a row
 * the list never read and cannot place by itself (the caller reads the first page again).
 */
export function patchThreadList<T extends ThreadListRow>(data: ThreadListData<T>, e: ThreadEvent<T>): ThreadListData<T> | null {
  const id = e.root_id ?? e.thread_id;
  if (!id) return data;
  const sub = !!e.thread_id && e.thread_id !== id;
  if (e.gone) return mapThreads(data, (t) => (t.id === id ? null : t));
  switch (e.kind) {
    case 'archived':
      return mapThreads(data, (t) => (t.id === id ? null : t));
    case 'read':
      return mapThreads(data, (t) => (t.id === id && unreadIn(t) ? { ...t, me: { ...t.me, unread: 0, activity: false } } : t));
    case 'counters': {
      if (sub) return data;
      const lastSeq = e.counters?.last_seq ?? e.last_seq;
      const lastUnreadSeq = e.counters?.last_unread_seq ?? e.last_unread_seq;
      return mapThreads(data, (t) =>
        t.id === id ? { ...t, last_seq: lastSeq ?? t.last_seq, last_unread_seq: lastUnreadSeq ?? t.last_unread_seq } : t,
      );
    }
    case 'pinned':
      if (sub) return data;
      return mapThreads(data, (t) =>
        t.id === id
          ? {
              ...t,
              ...(typeof e.pinned === 'boolean' ? { pinned: e.pinned, me: { ...t.me, pinned: e.pinned } } : {}),
              ...(typeof e.pinned_for_everyone === 'boolean' ? { pinned_for_everyone: e.pinned_for_everyone } : {}),
            }
          : t,
      );
    case 'ranked':
      return null;
    case 'activity': {
      const delta = typeof e.unread_count === 'number' ? e.unread_count : e.unread ? 1 : 0;
      const lastSeq = e.counters?.last_seq ?? e.last_seq;
      const lastUnreadSeq = e.counters?.last_unread_seq ?? e.last_unread_seq;
      const held = data.pages.flatMap((p) => p.rows).find((t) => t.id === id);
      if (!held) {
        if (!e.thread || sub || e.thread.id !== id) return null;
        const row = e.thread as T;
        return threadFirst(data, {
          ...row,
          ...(lastSeq !== undefined ? { last_seq: lastSeq } : {}),
          ...(lastUnreadSeq !== undefined ? { last_unread_seq: lastUnreadSeq } : {}),
          me: { ...row.me, unread: unreadIn(row) + delta },
        });
      }
      const unread = unreadIn(held) + delta;
      const at = e.thread?.last_message_at ?? new Date().toISOString();
      return threadFirst(data, {
        ...held,
        ...(sub ? {} : e.thread),
        id,
        last_message_at: at,
        ...(lastSeq !== undefined && !sub ? { last_seq: lastSeq } : {}),
        ...(lastUnreadSeq !== undefined && !sub ? { last_unread_seq: lastUnreadSeq } : {}),
        me: { ...held.me, unread },
      });
    }
    default: {
      if (!FULL_THREAD.has(e.kind ?? '') || sub || !e.thread?.id) return data;
      const row = e.thread as T;
      if (row.archived_at || row.parent_id) return mapThreads(data, (t) => (t.id === id ? null : t));
      if (!data.pages.some((p) => p.rows.some((t) => t.id === id))) return threadFirst(data, row);
      return mapThreads(data, (t) => (t.id === id ? { ...t, ...row } : t));
    }
  }
}

/**
 * Whether the list must be read again for `mentioned` (the sidebar's `attention`: a task's thread with an open @ of the
 * reader is listed, #4762), which only a list read gives: on every `attention` event (it is the reader's own: an @
 * came, was edited in, or was answered), and on new activity in a marked thread, which may be the reply that answers
 * it (from the CLI, say, where no `attention` reaches this browser first).
 */
export function mentionMayHaveMoved<T extends ThreadListRow>(data: ThreadListData<T>, e: ThreadEvent<T>): boolean {
  if (e.kind === 'attention') return true;
  const id = e.root_id ?? e.thread_id;
  return e.kind === 'activity' && !!id && !!data.pages.some((p) => p.rows.some((t) => t.id === id && t.mentioned));
}

/** The list, the open threads' views and Catch up's count, from one frame of the `threads` topic. */
export function applyThreadEvents(batch: ThreadEvent[]): void {
  let readFirstPage = false;
  for (const e of batch) {
    if (e.kind === 'ranked') readFirstPage = true;
    const list = queryClient.getQueryData<ThreadListData>(keys.threads.list());
    if (list) {
      const next = patchThreadList(list, e);
      if (next === null) readFirstPage = true;
      else if (next !== list) queryClient.setQueryData(keys.threads.list(), next);
      if (mentionMayHaveMoved(next ?? list, e)) readFirstPage = true;
    }
    const id = e.thread_id;
    if (id && e.gone) {
      queryClient.removeQueries({ queryKey: keys.threads.view(id) });
    } else {
      if (id && e.thread && queryClient.getQueryData(keys.threads.view(id)))
        queryClient.setQueryData<ThreadListRow>(keys.threads.view(id), (t) => t && { ...t, ...e.thread, members: t.members });
      if (e.kind === 'pinned' && id && queryClient.getQueryData(keys.threads.view(id)))
        queryClient.setQueryData<ThreadListRow>(
          keys.threads.view(id),
          (t) =>
            t && {
              ...t,
              ...(typeof e.pinned === 'boolean' ? { pinned: e.pinned, me: { ...t.me, pinned: e.pinned } } : {}),
              ...(typeof e.pinned_for_everyone === 'boolean' ? { pinned_for_everyone: e.pinned_for_everyone } : {}),
            },
        );
      if (e.kind === 'members' && id) invalidateOnScreen({ queryKey: keys.threads.view(id) });
    }
    // a DM read leaves the menu's Dots now (Catch up's `dms`), before the count is read again
    const root = e.root_id ?? e.thread_id;
    if (e.kind === 'read' && root)
      queryClient.setQueryData<{ dms?: { id: string }[] }>(keys.threads.catchUp(), (d) =>
        d?.dms?.some((m) => m.id === root) ? { ...d, dms: d.dms.filter((m) => m.id !== root) } : d,
      );
    if (e.kind === 'activity' || e.kind === 'read' || e.kind === 'archived' || e.gone) refetchSoon(keys.threads.catchUp());
  }
  if (readFirstPage) refetchSoon(keys.threads.list());
}

// ---------------------------------------------------------------- the built-in patchers

let installed = false;
/** Tasks and messages patch rows in place; calendar, setup, letters, meeting items and presence only mark keys stale. */
export function installPatchers(): void {
  if (installed) return;
  installed = true;
  onTopic<TaskEvent>('tasks', patchTasks);
  onTopic<TaskEvent>('tasks', patchSends);
  onTopic<MessageEvent>('messages', patchMessages);
  onRefetch('calendar', () => [['calendar']]);
  onRefetch<{ area?: string }>('setup', (e) => e.area === 'availability' || e.area === 'stage_order' ? [] : [['setup']]);
  // Tico saved a new order of a stage for this person (backend/stage_order.py): their lists of it by priority read again.
  onRefetch<{ area?: string; stage?: string }>('setup', (e) =>
    e.area === 'stage_order' && e.stage ? [keys.tasks.list({ stage: e.stage, sort: 'priority' })] : [], true);
  onRefetch<{ area?: string }>('setup', (e) =>
    e.area === 'availability' ? [keys.tasks.flow({ claimable: true })] : [], true);
  // A letter out changed: Tools' mailing address reads its list again.
  onRefetch('letters', () => [['letters']]);
  // An ask that left Needs you (`removed`) leaves the Agent bar now, before the read below: first, as a write after
  // the mark to read again would clear it.
  onTopic<{ removed?: string[] | null }>('needs', (batch) => asksGone(batch.flatMap((e) => e.removed ?? [])));
  // What waits on the person changed: Flow's list and the start page's read again. A company rule's hold decided (its
  // reviewer's call, its author's withdraw, its expiry) moves the Needs you of each person it names
  // (backend/events_triggers.py changes_org_rule_holds_update): the holds on screen read again, so a held reply's card
  // follows its decision without polling (features/task/QuestionCard.tsx).
  // An event naming the version of the list already held (and not mid-sort, whose end may keep the order) changed
  // none of its rows: the list is not read again, only the rest under ['flow'] (the count, a row's origin).
  onRefetch<{ version?: string | null }>('needs', (e) => [...(heldNeedsVersion(e.version) ? [['flow', 'count'], ['flow', 'origin']] : [['flow']]), ['needs'], ['rules', 'holds']], true);
  // The snoozed asks (a slow read, off ['flow']) move only by a snooze or its end, which read them again themselves: a
  // `needs` event marks them stale, for the next page that shows them (again once a read out settles: its answer
  // clears the mark and may predate the change).
  onTopic('needs', () => {
    const stale = () => void queryClient.invalidateQueries({ queryKey: ['flow-snoozed'], refetchType: 'none' });
    stale();
    void readsOut(['flow-snoozed'])?.then(stale);
  });
  onTopic<BotEvent>('bots', patchDirectory);
  // A task left the reader (who may read it changed, or it went): a page pinned to an agent's sidebar may have gone
  // with it, so the sidebars and their pins read again (backend/bot_task_tabs.py, cards.py place_view). A task's file
  // or page changed (a new version, a pin on it): a pinned one shows its new version. Any other change but a run's
  // (`runOnly`): the sidebars holding a tasks-by-stage card read again. A read already in flight answered from before
  // the change: another follows it.
  // An agent page's Made recently reads again with them, all of it: its pictures and videos (team/queries
  // agentMediaQuery, ['team', 'files', slug, { media: true }]) and its files under them (agentFilesQuery, the same
  // prefix), so its first picture shows the section and a removed one's row goes with it. The event does not say whose
  // file it was: each agent read here reads again.
  const madeRecently = () => [
    ...new Map(
      queryClient
        .getQueryCache()
        .findAll({ queryKey: ['team', 'files'] })
        .flatMap((q) => (typeof q.queryKey[2] === 'string' ? [[q.queryKey[2], ['team', 'files', q.queryKey[2]]] as const] : [])),
    ).values(),
  ];
  onRefetch<TaskEvent>(
    'tasks',
    (e) => {
      if (e.gone) return [['team', 'tabs'], ['team', 'pins'], ...madeRecently(), ['pages']];
      if (e.kinds?.includes('files')) return [['team', 'pins'], ...madeRecently(), ['pages'], ['files', 'versions']];
      if (runOnly(e)) return [];
      // a sidebar on its first read may hold one too: it reads again after that read
      const pins = queryClient.getQueryCache().findAll({ queryKey: ['team', 'pins'] });
      return pins.filter((q) => countsTasks(q.state.data) || (q.state.data === undefined && q.state.fetchStatus !== 'idle')).map((q) => q.queryKey);
    },
    true,
  );
  // Its sections or pins changed (backend/events.py `sidebar_moved`): an open page of it reads its sidebar again, after
  // any read in flight, which may predate the change.
  onRefetch<BotEvent>('bots', (e) => (e.sidebar ? [['team', 'tabs', e.sidebar], ['team', 'pins', e.sidebar]] : []), true);
  onRefetch<{ bot_id?: string; state?: string }>('runs', (e) => {
    if (!e.bot_id || !e.state) return [];
    const key = [...keys.team.paidBy(), e.bot_id, true];
    return queryClient.getQueryState(key) ? [key] : [];
  }, true);
  // `runs` reaches only open chats; an agent's status line changes on every turn, so Last turn reads it again there too.
  onRefetch<{ bot?: string }>('bots', (e) => {
    if (!e.bot) return [];
    const key = [...keys.team.paidBy(), e.bot, true];
    return queryClient.getQueryState(key) ? [key] : [];
  }, true);
  onTopic<ThreadEvent>('threads', applyThreadEvents);
  // An agent added, archived or brought back.
  onRefetch<{ area?: string }>('setup', (e) =>
    // the page owners too: an archived owner gives its pages to the next in line (backend/page_owners.py)
    e.area === 'org' ? [keys.directory(), keys.groups(), keys.team.groups(), keys.team.agents(), ['settings', 'page-owners']] : [],
  );
  onRefetch<{ meeting_id?: string }>('meeting_items', (e) => [e.meeting_id ? ['meetings', e.meeting_id] : ['meetings']]);
  onRefetch<{ place?: string }>('presence', (e) => [e.place ? ['presence', e.place] : ['presence']]);
  // A call changed (`call.*` with `call_id` on the threads topic, meet-calls-contract.md): it, its notes, and the live
  // and ringing lists read again.
  onRefetch<{ kind?: string; call_id?: string }>('threads', (e) =>
    e.call_id && e.kind?.startsWith('call.') ? [['calls', e.call_id], ['calls', 'live'], ['calls', 'ringing']] : [],
  );
}
