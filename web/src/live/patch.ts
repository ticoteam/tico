import type { QueryKey } from '@tanstack/react-query';
import type { TaskEvent as ApiTaskEvent } from '@/api/schema';
import { queryClient } from '@/data/query-client';
import { keys } from '@/data/keys';
import { invalidateOnScreen, tabHidden, takeOwed, under } from '@/data/onScreen';
import { faultHides } from '@/data/readFault';
import { forgetLostThreads, loseThread } from '@/data/lostThreads';
import { taskMoved } from '@/data/taskReads';
import { withStatuses, type Directory, type StatusLine } from '@/data/directory';
import type { Topic, LiveEvent } from './stream';

// How the stream's rows reach the cache. A feature registers, once, what a topic's events do to its query keys:
// - `onRefetch`, the default: the keys an event makes stale, read again when on screen, at most once a second per key
//   (HEAVY_GAP_MS for slow reads) and after any read already out. Which rows a list holds, their order and its counts
//   are the server's (filters, ranks, pages, unread, @ marks): a list reads again and is never spliced here;
// - `onTopic`, patching rows in place by id and version, only where waiting for a read would show: a chat's messages
//   as they are posted, edited and deleted (patchMessages), a task's status line and the edits that move it
//   in no list (patchTasks), an agent's status line (patchDirectory), an email send's state (patchSends), and a row the
//   reader lost, taken out at once;
// - an area with no topic (goals, budgets, finance, records): `quietRoot` in data/optimistic.ts.
// The person's own writes invalidate directly (data/optimistic.ts), so they never wait on a gap here.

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
/** Reads that take the server seconds (Needs you and its count, the snoozed asks, Catch up's count, the Inbox's count,
    Tico's feed): one
    asked for waits until the read out settles and this long after it, so a burst of changes never reads them back to
    back. The person's own writes read them at once (they invalidate directly, not through here). */
export const HEAVY_GAP_MS = 4000;
const HEAVY: readonly QueryKey[] = [['flow'], ['needs'], ['tico', 'feed'], ['threads', 'catch-up'], ['inbox'], ['tasks', 'list']];
const isHeavy = (key: QueryKey) => HEAVY.some((root) => under(key, root));
const refetchedAt = new Map<string, number>();
const trailing = new Map<string, ReturnType<typeof setTimeout>>();
/** Staggered timers draining owed hidden-tab reads when the tab becomes visible. */
const flushTimers = new Set<ReturnType<typeof setTimeout>>();
/** Gap between consecutive owed hidden-tab reads so returning to a tab never fires a simultaneous burst. */
const FLUSH_STAGGER_MS = 120;
const FLUSH_MAX_DELAY_MS = 2400;
/** Heavy keys waiting on a read out before their gap starts. */
const awaiting = new Set<string>();
/** The keys a waiting read was asked to make after the read in flight (`afterRead`), by key. */
const trailingAfterRead = new Set<string>();
let pendingRefetch = new WeakSet<Promise<unknown>>();
/** Bumped by resetPatchState: a read that settles after it schedules nothing. */
let epoch = 0;

// ---------------------------------------------------------------- a hidden tab

function clearFlushTimers(): void {
  for (const t of flushTimers) clearTimeout(t);
  flushTimers.clear();
}

/** The tab shows: each query marked stale while it was hidden and on screen now reads once, after any read out,
    staggered gently so a background tab returning to view does not blast every endpoint in the same millisecond. */
export function flushHidden(): void {
  const cache = queryClient.getQueryCache();
  const active = takeOwed()
    .map((hash) => cache.get(hash))
    .filter((q): q is NonNullable<typeof q> => !!q?.isActive());
  const at = epoch;
  const now = Date.now();
  active.forEach((q, idx) => {
    const exactId = `=${JSON.stringify(q.queryKey)}`;
    // a change arriving now (the stream's replay after a reconnect) joins this read's gap, not a second read at once
    refetchedAt.set(exactId, now);
    const run = () => {
      if (at !== epoch || cache.get(q.queryHash) !== q || !q.isActive()) return;
      refetchedAt.set(exactId, Date.now());
      refetchAfterRead(q.queryKey, true);
    };
    const delay = idx === 0 ? 0 : Math.min(idx * FLUSH_STAGGER_MS, FLUSH_MAX_DELAY_MS);
    if (delay === 0) {
      run();
      return;
    }
    const timer = setTimeout(() => {
      flushTimers.delete(timer);
      run();
    }, delay);
    flushTimers.add(timer);
  });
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
      if (isHeavy(q.queryKey)) {
        const started = readsOut(q.queryKey, true);
        const at = epoch;
        const exactId = `=${JSON.stringify(q.queryKey)}`;
        if (started) void started.then(() => at === epoch && refetchedAt.set(exactId, Date.now()));
      }
      continue;
    }
    // Heavy keys enforce their post-settle gap through refetchSoon/readsOut rather than chaining 0ms back-to-back reads.
    if (isHeavy(q.queryKey)) {
      refetchSoon(q.queryKey, true, true);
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
function readsOut(key: QueryKey, exact = false): Promise<unknown> | null {
  const out = queryClient
    .getQueryCache()
    .findAll({ queryKey: key, exact })
    .flatMap((q) => (q.state.fetchStatus !== 'idle' && q.promise ? [q.promise] : []));
  return out.length ? Promise.allSettled(out) : null;
}

/** Most recent refetch timestamp covering `key`: its own key, any broader non-exact prefix that refetched it,
    or (for a non-exact key whose active queries are all the exact key itself) its exact flush timestamp. */
function lastRefetched(key: QueryKey, exact: boolean): number {
  const exactId = `=${JSON.stringify(key)}`;
  let latest = refetchedAt.get(exact ? exactId : JSON.stringify(key)) ?? -Infinity;
  for (let n = key.length; n >= 1; n--) {
    const parent = refetchedAt.get(JSON.stringify(key.slice(0, n)));
    if (parent !== undefined && parent > latest) latest = parent;
  }
  if (!exact) {
    const exactAt = refetchedAt.get(exactId);
    if (exactAt !== undefined && exactAt > latest) {
      const target = JSON.stringify(key);
      const others = queryClient
        .getQueryCache()
        .findAll({ queryKey: key })
        .some((q) => q.isActive() && JSON.stringify(q.queryKey) !== target);
      if (!others) latest = exactAt;
    }
  }
  return latest;
}

/** Read `key` again once its gap has passed: every query under it, or with `exact` that one query alone. */
export function refetchSoon(key: QueryKey, afterRead = false, exact = false): void {
  const id = exact ? `=${JSON.stringify(key)}` : JSON.stringify(key);
  // a read already waiting takes this one's ask too: after the read in flight, if either asked so
  if (afterRead) trailingAfterRead.add(id);
  if (trailing.has(id) || awaiting.has(id)) return;
  const heavy = isHeavy(key);
  const gap = heavy ? HEAVY_GAP_MS : REFETCH_GAP_MS;
  // Stale now, so a page opened meanwhile reads it; what is on screen reads once the gap has passed.
  const later = (wait: number) => {
    void queryClient.invalidateQueries({ queryKey: key, exact, refetchType: 'none' });
    trailing.set(id, setTimeout(go, wait));
  };
  const go = () => {
    trailing.delete(id);
    const out = heavy ? readsOut(key, exact) : null;
    if (out) {
      // a heavy read still out: its gap starts when it settles, and then this one reads (it may predate the change)
      void queryClient.invalidateQueries({ queryKey: key, exact, refetchType: 'none' });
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
    if (trailingAfterRead.delete(id)) {
      if (heavy) {
        // Heavy keys already waited for readsOut() + HEAVY_GAP_MS; invalidate exact queries without 0ms refetchAfterRead loops.
        for (const q of queryClient.getQueryCache().findAll({ queryKey: key, exact }))
          invalidateOnScreen({ queryKey: q.queryKey, exact: true }, { cancelRefetch: false });
      } else {
        refetchAfterRead(key, exact);
      }
    } else invalidateOnScreen({ queryKey: key, exact, refetchType: 'active' }, { cancelRefetch: false });
    const started = heavy ? readsOut(key, exact) : null;
    const at = epoch;
    // the next one's gap counts from when this read settles, not from when it started
    if (started) void started.then(() => at === epoch && refetchedAt.set(id, Date.now()));
  };
  const wait = lastRefetched(key, exact) + gap - Date.now();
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
  clearFlushTimers();
  awaiting.clear();
  trailingAfterRead.clear();
  refetchedAt.clear();
  forgetLostThreads();
  takeOwed();
  epoch++;
  pendingRefetch = new WeakSet();
  for (const fn of [...patchResetListeners]) fn();
}

// ---------------------------------------------------------------- tasks

/** The fields of a task row its live readers read (GET /api/v2/tasks rows carry many more). */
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
  title?: string;
  /** Its place in its stage's shared queue; none sorts after every ranked task. */
  rank?: number | null;
  created_at?: string | null;
  done_at?: string | null;
  closed_at?: string | null;
}
/** GET /api/v2/tasks: `cursor` starts with the change number (backend/task_reads.py). */
export interface TaskList<T extends TaskRow = TaskRow> {
  tasks: T[];
  cursor?: string;
  /** More rows past this page (a keyset start). */
  next_after?: string | null;
  /** How many tasks the list's filters select in each stage, past the rows read too (`counts=stage`). */
  counts?: { stage?: Record<string, number> | null } | null;
}
/** backend/api_schemas/live_events.py TaskEvent; a followed task's access loss is `{task_id, gone}` with no seq.
    Newer servers also include `was.assignee` and `was.requester`; callers fail safe when absent. */
export type TaskEvent<T extends TaskRow = TaskRow> = Omit<ApiTaskEvent, 'task' | 'was'> & {
  task?: T;
  was?: ApiTaskEvent['was'] & { assignee?: string | null; requester?: string | null };
};

/** The change number a task list was read at; -1 when it does not say. */
export function listSeq(list: { cursor?: unknown } | undefined): number {
  const n = parseInt(String(list?.cursor ?? ''), 10);
  return Number.isFinite(n) ? n : -1;
}

/** A task sent again only for its status line (backend task_reads: a run, or what lets its agent run, moved): it
    changes no filter's answer, order or count, so a row held takes it in place and nothing is read again. */
const STATUS_KINDS = new Set(['run', 'status']);
export const statusOnly = (e: { kind?: string; kinds?: string[] }) => (e.kinds?.length ? e.kinds : [e.kind ?? '']).every((k) => STATUS_KINDS.has(k));
/** A task sent again for its links alone: a link's own record rewritten (a PR's checks read again, a computer's
    heartbeat). A link change the task's view shows (a PR's state, checks, head or mergeability) also writes the task
    (backend/github.py), so it comes with `update` and reads the task again. */
const ROW_KINDS = new Set([...STATUS_KINDS, 'link']);
/** A change its pushed row carries whole (its status line, its links) and nothing else: a row held takes it in place. */
const lineOnly = (e: TaskEvent) =>
  !e.gone && !e.bulk && !!e.task && (e.kinds?.length ? e.kinds : [e.kind ?? '']).every((k) => ROW_KINDS.has(k));

/** The columns a list row's links carry (backend/task_list_routes.py: not a link's record, `pr_sha` or its own write
    time, nor what the task's own read adds, its outside item and connection, which the sync switch needs). */
const ROW_LINK_KEYS = ['id', 'task_id', 'kind', 'url', 'title', 'state', 'added_by', 'created_at', 'pr_merged_at', 'repo', 'number', 'branch', 'computer_id', 'path', 'checks', 'mergeable', 'review_state', 'pending_comments'];
type LinkFields = Record<string, unknown>;
/** Whether a row's links say what a task's own read of them already shows: then only a link's write time moved (a
    computer's heartbeat) and the held links, which say more, stay. */
function linksShowSame(held: readonly LinkFields[], row: readonly LinkFields[]): boolean {
  if (held.length !== row.length) return false;
  return row.every((r) => {
    const h = held.find((l) => l.id === r.id);
    return !!h && ROW_LINK_KEYS.every((k) => same(r[k] ?? null, h[k] ?? null));
  });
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

/** One read with one change put in place: its task's row as sent, or its gone task taken out, by id and never by a
    filter. A change the read was made after (its cursor), or a row older than the one held, changes nothing. The same
    object when nothing changed, and every other row kept, so only the changed row redraws. A list row holds no links
    (the web's list reads leave them out), so a change to a link alone redraws no list. */
function placeRow<L extends TaskList>(list: L, e: TaskEvent): L {
  if (e.seq != null && e.seq <= listSeq(list)) return list;
  const id = e.id ?? e.task_id;
  const i = list.tasks.findIndex((t) => t.id === id);
  const held = list.tasks[i];
  if (!held) return list;
  if (e.gone) return { ...list, tasks: list.tasks.toSpliced(i, 1) };
  if (!e.task || older(e.task, held)) return list;
  const { links: _links, ...row } = e.task as TaskRow & { links?: unknown };
  return same(held, row) ? list : { ...list, tasks: list.tasks.with(i, row) };
}

/** A read's patched copy into the cache: never over a read that was refused (a task event cannot restore access), and a
    read out when the frame came may answer from before it, so it reads again after that one. */
function placeIn(key: QueryKey, data: unknown, next: unknown): void {
  if (next === data) return;
  const state = queryClient.getQueryState(key);
  if (state && faultHides({ isError: state.status === 'error', error: state.error, data })) return;
  queryClient.setQueryData(key, next);
  if (state?.fetchStatus === 'fetching') refetchSoon(key, true);
}

/** The task reads whose rows, order or count only the server answers (its filters, ranks, pages, claimability). */
const LISTS = new Set(['list', 'shelf-count']);
type TaskQueryParams = {
  pipeline?: unknown;
  status?: unknown;
  snoozed?: unknown;
  owner?: unknown;
  assignee?: unknown;
  requester?: unknown;
  sort?: unknown;
};

/** Resolve an actor filter param (`human:<id>` or `bot:<id|slug>`) to its canonical id when known; null for non-actor
    values such as `me` or fuzzy names, where callers fail safe. */
function canonicalActor(param: unknown): string | null {
  if (typeof param !== 'string' || !/^(bot|human):./.test(param)) return null;
  const dir = queryClient.getQueryData<Directory>(keys.directory());
  return dir?.byId[param]?.id ?? param;
}

/** Whether a task change may move a read filtered by one actor role (`owner`, `assignee`, or `requester`). Fails safe
    when the event is gone/incomplete, when the param is non-canonical, or when `was` fired without naming that role
    (an older server). When `was` is absent, none of those actor fields changed, so checking the current row is exact. */
function touchesActor(
  e: TaskEvent,
  param: unknown,
  current: string | null | undefined,
  wasKey: 'owner' | 'assignee' | 'requester',
): boolean {
  if (param == null) return true;
  if (e.gone || !e.task) return true;
  const want = canonicalActor(param);
  if (!want) return true;
  if (current === want) return true;
  if (e.was) {
    if (!(wasKey in e.was)) return true;
    return e.was[wasKey] === want;
  }
  return false;
}

/** Whether a change may move a read scoped to `pipeline` and/or actor filters (`owner`, `assignee`, `requester`). */
function touches(e: TaskEvent, params: TaskQueryParams | undefined): boolean {
  if (!params || e.gone || !e.task) return true;
  if (
    params.pipeline != null &&
    e.task.pipeline_id !== params.pipeline &&
    (!e.was || ('pipeline' in e.was && e.was.pipeline !== params.pipeline))
  )
    return false;
  if (!touchesActor(e, params.owner, e.task.owner_id, 'owner')) return false;
  if (!touchesActor(e, params.assignee, e.task.assignee_id, 'assignee')) return false;
  if (!touchesActor(e, params.requester, e.task.requester_id, 'requester')) return false;
  return true;
}

const SNOOZE_SHELF_KINDS = new Set(['snooze', 'relation']);

/** Whether a change may move a list or shelf count scoped by `status` or `snoozed`, once its pipeline and actors
    matched. An open task's routine edits never touch Done, Closed, or Snoozed reads; only a task in that status (or
    leaving it), a snooze/blocking-relation change for Snoozed, a coalesced event that may have bounced status, or a
    gone/incomplete event reads it again. Fail safe when status or `was.status` is absent. */
function touchesShelf(e: TaskEvent, params: TaskQueryParams | undefined): boolean {
  if (params?.snoozed !== 'only' && (typeof params?.status !== 'string' || params.status === 'all')) return true;
  if (e.gone || !e.task || !e.task.status) return true;
  if (e.was) {
    if (!('status' in e.was)) return true;
    const sameFields =
      (e.was.pipeline ?? null) === (e.task.pipeline_id ?? null) &&
      (e.was.owner ?? null) === (e.task.owner_id ?? null) &&
      (!('assignee' in e.was) || (e.was.assignee ?? null) === (e.task.assignee_id ?? null)) &&
      (!('requester' in e.was) || (e.was.requester ?? null) === (e.task.requester_id ?? null));
    // A coalesced batch (e.g. open -> done -> open) keeps only the first `was` snapshot and the final row; fail safe
    // when multiple kinds coalesced with a `was` snapshot or when `was` fired yet status, pipeline and actors match.
    if ((e.kinds?.length ?? 0) > 1 || (e.was.status === e.task.status && sameFields)) return true;
  }
  if (params?.snoozed === 'only') {
    if (e.task.snoozed) return true;
    if ((e.kind && SNOOZE_SHELF_KINDS.has(e.kind)) || e.kinds?.some((k) => SNOOZE_SHELF_KINDS.has(k))) return true;
    return (
      !!e.was &&
      e.was.status !== e.task.status &&
      (typeof params.status !== 'string' || params.status === 'all' || e.was.status === params.status || e.task.status === params.status)
    );
  }
  if (typeof params?.status === 'string' && params.status !== 'all') return e.task.status === params.status || e.was?.status === params.status;
  return true;
}

/** Whether a cached task list query currently holds the event's task row (so a change without `was`, such as a
    status change from an older or synthetic event, still removes or updates that row). */
function holdsTask(data: unknown, e: TaskEvent): boolean {
  const id = e.id ?? e.task_id;
  if (!id || !data || typeof data !== 'object') return false;
  const rows = (data as { tasks?: unknown }).tasks;
  return Array.isArray(rows) && rows.some((t) => (t as { id?: unknown } | null)?.id === id);
}

/** An edit of the task alone (its note, dates, tags, files, an answer): its pushed row says all of it. A new task, a
    relation (which also moves the task at its other end), a snooze or a role is not one. */
const EDIT_KINDS = new Set([...ROW_KINDS, 'update', 'files', 'visit', 'tags', 'answer']);
/** The params of a list whose rows and order the columns in `PLACES` alone decide: no words, tag, date or turn. */
const PLAIN = new Set(['pipeline', 'status', 'owner', 'assignee', 'requester', 'snoozed', 'exact', 'brief', 'limit', 'per_stage_limit', 'counts', 'sort']);
/** What decides whether a plain list holds a task, where, and in which count; and its title, which other rows name. */
const PLACES = ['status', 'pipeline_id', 'stage_id', 'owner_id', 'assignee_id', 'requester_id', 'snoozed', 'rank', 'created_at', 'done_at', 'closed_at', 'title'] as const;

/** Whether `row` sorts after `held` in a list's order (backend/hubdb_reads.py TASK_ORDERS); no for one not told here. */
function sortsAfter(row: TaskRow, held: TaskRow, sort: unknown): boolean {
  const made = (t: TaskRow) => [t.created_at ?? '', t.id];
  const queued = (t: TaskRow) => [t.rank == null ? 1 : 0, t.rank ?? 0, ...made(t)];
  const by = sort == null || sort === 'queue' ? queued : sort === 'newest' || sort === 'oldest' ? made : null;
  if (!by) return false;
  const a = by(row);
  const b = by(held);
  const i = a.findIndex((v, n) => v !== b[n]);
  return i >= 0 && (sort === 'newest' ? a[i]! < b[i]! : a[i]! > b[i]!);
}

/** Whether a change leaves a list as it is but for the row itself, so the server is not asked for the whole list again:
    one the list was read after; an edit of a row it holds that moves nothing (`PLACES`); or of one it does not hold
    that it leaves out: snoozed, or past the end of a list (or a stage) cut short. Anything else, or unsure, is no. */
function staysPut(list: TaskList, e: TaskEvent, params: TaskQueryParams | undefined): boolean {
  if (e.bulk || e.gone || !e.task) return false;
  if (e.seq != null && e.seq <= listSeq(list)) return true;
  const kinds = e.kinds?.length ? e.kinds : [e.kind ?? ''];
  if (e.was || !kinds.every((k) => EDIT_KINDS.has(k)) || !Object.keys(params ?? {}).every((k) => PLAIN.has(k))) return false;
  const row = e.task;
  const held = list.tasks.find((t) => t.id === row.id);
  if (held) return !older(row, held) && PLACES.every((k) => (row[k] ?? null) === (held[k] ?? null));
  // A visit may be a move out of a stage whose count the list holds.
  if (kinds.includes('visit')) return false;
  if (row.snoozed && params?.status === 'open' && params.snoozed == null) return true;
  const total = row.stage_id ? list.counts?.stage?.[row.stage_id] : undefined;
  const peers = list.tasks.filter((t) => !t.id.startsWith('tmp:') && (!list.counts || t.stage_id === row.stage_id));
  const cut = list.counts ? total != null && total > peers.length : !!list.next_after;
  return cut && peers.length > 0 && peers.every((t) => sortsAfter(row, t, params?.sort));
}

/** One frame's changes on every list, Flow shelf and shelf count. A status line, a gone task and an edit that moves
    nothing (`staysPut`) go in place on the rows held; any other change reads again each list it may move, after any
    read of it already out. A bulk change reads every task read again. */
function patchLists(batch: readonly TaskEvent[]): void {
  const bulk = batch.some((e) => e.bulk);
  for (const q of queryClient.getQueryCache().findAll({ queryKey: ['tasks'] })) {
    const [, kind, params] = q.queryKey as [unknown, unknown, TaskQueryParams | undefined];
    if (typeof kind !== 'string' || !LISTS.has(kind)) continue;
    const data = q.state.data as TaskList | undefined;
    const held = kind === 'list' && Array.isArray(data?.tasks) ? data : undefined;
    let next = held;
    let inRow = false;
    let moved = false;
    for (const e of batch) {
      const stays = lineOnly(e) || (!!next && staysPut(next, e, params));
      if (stays || e.gone) {
        inRow = true;
        next &&= placeRow(next, e);
      }
      if (!stays && !e.bulk && touches(e, params) && (touchesShelf(e, params) || (!e.was && holdsTask(next ?? data, e)))) moved = true;
    }
    if (held) placeIn(q.queryKey, held, next);
    // A first read still out holds nothing to put the change in, and may answer from before it: it reads again after.
    else if (kind === 'list' && inRow && q.state.fetchStatus === 'fetching') moved = true;
    if (moved && !bulk) refetchSoon(q.queryKey, true, true);
  }
  if (bulk) for (const kind of [...LISTS, 'detail']) refetchSoon(['tasks', kind], true);
}

/** One frame of the `tasks` topic: every list (`patchLists`), then the row on its open task. The open task, and the
    task above a sub-task, read again on any change but a status line: its relations, waits, dates and children are not
    in the row. */
function patchTasks(batch: TaskEvent[]): void {
  patchLists(batch);
  // Per task, its last event, and whether any event of the frame said more than its status line (a later update of the
  // same task in the frame never hides a relation or a file before it).
  const last = new Map<string, TaskEvent>();
  const moved = new Set<string>();
  const parents = new Set<string>();
  const synced = new Set<string>();
  const files = new Set<string>();
  for (const e of batch) {
    const id = e.id ?? e.task_id;
    if (!id || e.bulk) continue;
    last.set(id, e);
    if (!lineOnly(e)) moved.add(id);
    if (e.kinds?.includes('sync')) synced.add(id);
    if (e.kinds?.includes('files')) files.add(id);
  }
  for (const [id, e] of last) {
    taskMoved(id);
    const detail = keys.tasks.detail(id);
    if (e.gone) {
      // what the reader may no longer read leaves the cache; the task above it reads its children again
      queryClient.removeQueries({ queryKey: detail });
      // (each held task, as which one is above it is not said), the ones on screen after a read already out, never
      // cancelling it: a read that takes seconds would never land while tasks come and go
      const tasks = { queryKey: ['tasks', 'detail'], predicate: (q: { queryKey: QueryKey }) => q.queryKey.length === 3 };
      void queryClient.invalidateQueries({ ...tasks, refetchType: 'none' });
      for (const q of queryClient.getQueryCache().findAll({ ...tasks, type: 'active' })) refetchSoon(q.queryKey, true, true);
      continue;
    }
    const held = queryClient.getQueryData<TaskRow & { links?: LinkFields[] }>(detail);
    let row: (TaskRow & { links?: LinkFields[] }) | undefined = e.task;
    // A row's links lack what the task's own read of them says (a Jira issue's connection): the held ones stay, and a
    // change they show reads the task again.
    let relink = false;
    if (row && held && Array.isArray(held.links) && Array.isArray(row.links)) {
      relink = !linksShowSame(held.links, row.links);
      row = { ...row, links: held.links };
    }
    // Writing the same data still counts as a write (and a redraw): only a real change is set. Set before the read below
    // is asked for: a write marks the detail fresh, so after one it would hide that the read is still owed. A read out
    // may answer from before the change and put it back: it reads again after that one.
    let racing = false;
    if (row && held && !older(row, held) && !same({ ...held, ...row }, held)) {
      racing = queryClient.getQueryState(detail)?.fetchStatus === 'fetching';
      queryClient.setQueryData(detail, { ...held, ...row });
    }
    if (!moved.has(id)) {
      if (relink || racing) refetchSoon(detail, true, true);
      continue;
    }
    // Coalesce rapid detail changes through refetchSoon after any read in flight instead of aborting in-flight GETs.
    // A file or a linked page changed: whatever the task view reads under its key reads again too.
    refetchSoon(detail, true, !files.has(id));
    // A first read of the sync pair in flight may be from before the change (a pause): it reads again once that lands.
    if (synced.has(id)) refetchAfterRead([...detail, 'sync']);
    if (e.task?.parent_id) parents.add(e.task.parent_id);
  }
  // The task above a sub-task that changed reads its children again: once for the frame's sub-tasks, at most once a
  // second, after a read of it already out (which may predate the change). One read above already reads them.
  for (const above of parents) if (!moved.has(above)) refetchSoon(keys.tasks.detail(above), true, true);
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
  const held = queryClient.getQueryData<{ version?: string | null }>(['flow']);
  return !!version && held?.version === version;
}

// ---------------------------------------------------------------- agents' status lines

/** backend/events.py `_bots`: an agent's status line; `status` is null before it has one. `sidebar`: its slug, when its
    sidebar's sections or pins changed. */
interface BotEvent {
  bot?: string;
  status?: StatusLine | null;
  sidebar?: string;
}

function patchDirectory(batch: BotEvent[]): void {
  const held = queryClient.getQueryData<Directory>(keys.directory());
  if (!held) return;
  // the frame's lines in one copy of the directory, never one copy per agent
  const dir = withStatuses(held, batch.flatMap((e) => (e.bot ? [[e.bot, e.status] as const] : [])));
  if (!dir) refetchSoon(keys.directory()); // an agent it does not hold yet
  else if (dir !== held) queryClient.setQueryData(keys.directory(), dir);
}

// ---------------------------------------------------------------- threads

/** One frame of the `threads` topic (docs/dev/threads-contract.md 9), as much of it as says which reads it touches. */
interface ThreadEvent {
  thread_id?: string;
  kind?: string;
  gone?: boolean;
  dm?: boolean;
  attention?: boolean;
  thread?: { audience?: string; dm_with?: unknown[] };
}

/** Changes to a thread's own view: its title, audience, members, sub-threads, archive, pins and personal-taint state. */
const VIEW_KINDS = new Set(['created', 'renamed', 'archived', 'unarchived', 'audience', 'members', 'sub_thread', 'pinned', 'tainted']);
/** Changes to Catch up's count or its Dots: a message posted or deleted, a read, an archive, an @ of the reader (one
    edited in too). */
const CATCH_UP_KINDS = new Set(['activity', 'read', 'archived', 'attention']);
/** Thread events that move Inbox's count without generic company/task bot activity hammering GET /api/v2/inbox/count. */
const INBOX_COUNT_KINDS = new Set(['read', 'archived', 'attention']);
const isInboxRelevantActivity = (e: ThreadEvent): boolean =>
  e.kind === 'activity' &&
  (!!e.attention ||
    !!e.dm ||
    e.thread?.audience === 'personal' ||
    e.thread?.audience === 'participants' ||
    (Array.isArray(e.thread?.dm_with) && e.thread.dm_with.length > 0));
/** Changes no row of the list holds: a message's reactions or routing, the agents at work (conversation/queries.ts), a
    call (its own keys, in installPatchers). */
const listQuiet = (kind = '') => kind === 'bot_status' || kind === 'reactions' || kind === 'routed' || kind.startsWith('call.');

/** A thread the reader can no longer read (`gone`): its view, its row, its place in Catch up and its Inbox card leave
    the cache at once, before the lists and the counts are read again for what moved with it. A read that was refused is
    never written: only a read restores access. */
function threadGone(id: string): void {
  loseThread(id);
  queryClient.removeQueries({ queryKey: keys.threads.view(id) });
  const ref = 'thread:' + id;
  for (const [key, inbox] of queryClient.getQueriesData<{ pages: { items: { item_ref: string }[] }[] }>({ queryKey: ['inbox', 'list'] }))
    if (inbox?.pages.some((p) => p.items.some((i) => i.item_ref === ref)))
      queryClient.setQueryData(key, { ...inbox, pages: inbox.pages.map((p) => ({ ...p, items: p.items.filter((i) => i.item_ref !== ref) })) });
  const held = <T>(key: QueryKey) => (queryClient.getQueryState(key)?.status === 'success' ? queryClient.getQueryData<T>(key) : undefined);
  const list = held<{ pages: { rows: { id: string }[] }[] }>(keys.threads.list());
  if (list?.pages.some((p) => p.rows.some((t) => t.id === id)))
    queryClient.setQueryData(keys.threads.list(), { ...list, pages: list.pages.map((p) => ({ ...p, rows: p.rows.filter((t) => t.id !== id) })) });
  const caught = held<{ count: number; ids: string[]; mentions: { id: string }[]; dms?: { id: string }[] }>(keys.threads.catchUp());
  if (caught && (caught.ids.includes(id) || caught.mentions.some((m) => m.id === id) || caught.dms?.some((m) => m.id === id)))
    queryClient.setQueryData(keys.threads.catchUp(), {
      ...caught,
      count: Math.max(0, caught.count - (caught.ids.includes(id) ? 1 : 0)),
      ids: caught.ids.filter((x) => x !== id),
      mentions: caught.mentions.filter((m) => m.id !== id),
      ...(caught.dms && { dms: caught.dms.filter((m) => m.id !== id) }),
    });
}

/** The reads a `threads` event makes stale. The list's rows are the reader's own, ranked by the server (Needs attention,
    unread, recent) with counts and @ marks only it knows, so the list reads again rather than being placed here (the
    contract: "a client reads GET /api/v2/threads again, at most every few seconds"); so do Catch up and the thread's
    view. A thread the reader lost leaves the cache at once (threadGone). */
function threadReads(e: ThreadEvent): QueryKey[] {
  const out: QueryKey[] = [];
  if (!listQuiet(e.kind)) out.push(keys.threads.list());
  if (e.gone || CATCH_UP_KINDS.has(e.kind ?? '')) out.push(keys.threads.catchUp());
  // A mention, DM, read or archive moves the menu's Inbox count; generic company/task activity does not.
  if (e.gone) out.push(['inbox']);
  else if (INBOX_COUNT_KINDS.has(e.kind ?? '') || isInboxRelevantActivity(e)) out.push(['inbox', 'count']);
  if (e.thread_id && !e.gone && VIEW_KINDS.has(e.kind ?? '')) out.push(keys.threads.view(e.thread_id));
  return out;
}

// ---------------------------------------------------------------- the built-in patchers

let installed = false;
/** Messages, status lines and email sends patch rows in place; every other change marks its keys stale. */
export function installPatchers(): void {
  if (installed) return;
  installed = true;
  onTopic<TaskEvent>('tasks', patchTasks);
  onTopic<TaskEvent>('tasks', patchSends);
  onTopic<MessageEvent>('messages', patchMessages);
  onRefetch('calendar', () => [['calendar']]);
  onRefetch<{ area?: string }>('setup', (e) => e.area === 'availability' || e.area === 'stage_order' || e.area === 'inbox' ? [] : [['setup']]);
  // Answers about the person's Inbox landed (backend/inbox_cache.py): their open Inbox and its count read again.
  onRefetch<{ area?: string }>('setup', (e) => (e.area === 'inbox' ? [['inbox']] : []), true);
  // Tico saved a new order of a stage for this person (backend/stage_order.py): their lists of it by priority read again.
  onRefetch<{ area?: string; stage?: string }>('setup', (e) =>
    e.area === 'stage_order' && e.stage ? [keys.tasks.list({ stage: e.stage, sort: 'priority' })] : [], true);
  // A letter out changed: Tools' mailing address reads its list again.
  onRefetch('letters', () => [['letters']]);
  // What waits on the person changed: Flow's list and the start page's read again. A company rule's hold decided (its
  // reviewer's call, its author's withdraw, its expiry) moves the Needs you of each person it names
  // (backend/events_triggers.py changes_org_rule_holds_update): the holds on screen read again, so a held reply's card
  // follows its decision without polling (features/task/QuestionCard.tsx).
  // An event naming the version of the list already held (and not mid-sort, whose end may keep the order) changed
  // none of its rows: the list is not read again, only the rest under ['flow'] (the count, a row's origin).
  onRefetch<{ version?: string | null }>('needs', (e) => [...(heldNeedsVersion(e.version) ? [['flow', 'count'], ['flow', 'origin']] : [['flow']]), ['needs'], ['rules', 'holds']], true);
  onTopic<BotEvent>('bots', patchDirectory);
  // A task left the reader (who may read it changed, or it went): a page pinned to an agent's sidebar may have gone
  // with it, so the sidebars and their pins read again (backend/bot_task_tabs.py, pins.py place_view). A task's file
  // or page changed (a new version, a pin on it): a pinned one shows its new version. A read already in flight answered
  // from before the change: another follows it.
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
      return [];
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
  onTopic<ThreadEvent>('threads', (batch) => {
    for (const e of batch) if (e.gone && e.thread_id) threadGone(e.thread_id);
  });
  onRefetch<ThreadEvent>('threads', threadReads, true);
  // An agent added, archived, brought back, paused or resumed, or a manager's reports put in order: after any read in
  // flight, which may predate the change and would leave the chart as it was.
  onRefetch<{ area?: string }>(
    'setup',
    (e) =>
      // the page owners too: an archived owner gives its pages to the next in line (backend/page_owners.py)
      e.area === 'org' ? [keys.directory(), keys.groups(), keys.team.groups(), keys.team.agents(), ['settings', 'page-owners']] : [],
    true,
  );
  onRefetch<{ meeting_id?: string }>('meeting_items', (e) => [e.meeting_id ? ['meetings', e.meeting_id] : ['meetings']]);
  onRefetch<{ place?: string }>('presence', (e) => [e.place ? ['presence', e.place] : ['presence']]);
  // A call changed (`call.*` with `call_id` on the threads topic, meet-calls-contract.md): it, its notes, and the live
  // and ringing lists read again.
  onRefetch<{ kind?: string; call_id?: string }>('threads', (e) =>
    e.call_id && e.kind?.startsWith('call.') ? [['calls', e.call_id], ['calls', 'live'], ['calls', 'ringing']] : [],
  );
}
