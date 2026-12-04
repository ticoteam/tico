import { infiniteQueryOptions, queryOptions, useQueries, useQuery, type InfiniteData, type QueryKey } from '@tanstack/react-query';
import { useEffect, useState, useSyncExternalStore } from 'react';
import { ApiError, operation, type OperationInput } from '@/api/client';
import type { NeedsYouItem, TagCreate, TagResult, TagUpdate } from '@/api/schema';
import type {
  PipelineSettings,
  PipelineSettingsResult,
  RequesterInput,
  TaskRequester,
  TaskRequesterAdded,
  TaskRequesterList,
  Task,
  TaskList,
  Tag,
  TagDetail,
} from '@/api/schema';
import { invalidateOnScreen, keys, needsRowKey, needsYouRead, queryClient, quietRoot, write } from '@/data';
import { refuseCachedRead } from '@/data/query-client';
import { faultHides } from '@/data/readFault';
import { toast } from '@/kit/Toast';
import { newId } from '@/lib';

// Pipelines and tags have no live topic of their own: read again after the person's writes, on reconnect, and when a
// page opens on a read older than a minute. Task lists are patched by the stream. Flow's reads are read again after the
// person's writes and on reconnect too, but never just for a page opening: the `needs` topic marks them stale whenever
// the list may have moved (live/patch.ts), and useFlowCountRefresh at a snooze's end and on the backstop.
quietRoot('pipelines');
quietRoot('flow', Infinity);
quietRoot('flow-snoozed', Infinity);
quietRoot('tags');

/* ---------------------------------------------------------------- pipelines */

export interface Stage {
  id: string;
  name: string;
  /** A side stage: a task goes there by hand and comes back to the stage it left. */
  side?: boolean;
  /** The teammate who holds it (`bot:<id>` or `human:<id>`); none when it is held by a role. */
  owner?: string | null;
}

/** A stage's holder when it is a teammate, not a role such as "assignee". */
const holder = (owner: string | null | undefined) => (owner && /^(bot|human):./.test(owner) ? owner : null);

export interface Pipeline {
  id: string;
  name: string;
  /** Work stages in order: the board's columns, the list's sections. */
  stages: Stage[];
  /** Who owns the pipeline: an actor id, for the head's face. */
  owner: string | null;
  done: Stage | null;
  closed: Stage | null;
  /** The reader may edit its stages. */
  mayChange: boolean;
  /** The preset it was made from ('features', 'engineering'...): the Roadmap reads the Product one. */
  preset?: string | null;
  /** Who manages it: an actor id. */
  manager?: string | null;
  /** Who owns it, as set on its Edit page (only the company's owner and Admins set it): an actor id. */
  boardOwner?: string | null;
}

type PipelineRecord = PipelineSettings & {
  owner_id?: string | null;
  manager_id?: string | null;
  retired_at?: string | null;
  may_change?: boolean;
  preset?: string | null;
};

function adaptPipeline(p: PipelineRecord): Pipeline {
  return {
    id: p.id,
    name: p.name,
    stages: p.stages.map((s) => ({ id: s.id, name: s.name, side: s.side, owner: holder(s.owner) })),
    owner: p.owner_id ?? p.manager_id ?? null,
    done: p.done ? { id: p.done.id, name: p.done.name } : null,
    closed: p.closed ? { id: p.closed.id, name: p.closed.name } : null,
    mayChange: p.may_change !== false,
    preset: p.preset ?? null,
    manager: p.manager_id ?? null,
    boardOwner: p.owner_id ?? null,
  };
}

/** Every pipeline still in use, in the order they were made (GET /api/v2/pipelines). The menu lists these. */
export const pipelinesQuery = queryOptions({
  queryKey: ['pipelines'] as const,
  // Route loaders share this request with the shell, even while its observers unmount.
  queryFn: async () => {
    const r = await operation('GET /api/v2/pipelines');
    return (r.pipelines as PipelineRecord[]).filter((p) => !p.retired_at).map(adaptPipeline);
  },
});

/* ---------------------------------------------------------------- one pipeline's open tasks */

/** The fields a board card or a list row reads. The stream patches whole tasks in; these are the ones used. */
export type TaskItem = Pick<
  Task,
  'id' | 'number' | 'title' | 'status' | 'pipeline_id' | 'stage_id' | 'owner_id' | 'labels' | 'late' | 'turn' | 'updated_at' | 'version'
> &
  Partial<Pick<Task, 'stuck' | 'stage_since' | 'snoozed' | 'created_at' | 'due_at' | 'visibility' | 'blocks' | 'email_send' | 'status_line' | 'reconcile' | 'entity_id'>>;

/** The cache's shape for a list: the server's page, kept as is so the stream's patches apply (live/patch.ts). */
export interface TaskPage {
  tasks: TaskItem[];
  cursor: string;
  next_after?: string | null;
  /** Open tasks per stage under the read's filters (`counts=stage`), past what was read too. */
  counts?: NonNullable<TaskList['counts']>;
  /** Kept here, not sent: the rows per stage when `counts` was read, so a move since (shown first or live) shows in it. */
  counted?: Record<string, number>;
  /** Kept here, not sent: per-stage `next_after` cursor after loading more rows for a stage. */
  stageAfter?: Record<string, string | null>;
}

const perStage = (tasks: readonly TaskItem[], into: Record<string, number> = {}) => {
  for (const t of tasks) if (t.stage_id) into[t.stage_id] = (into[t.stage_id] ?? 0) + 1;
  return into;
};

/**
 * A stage's open tasks: the server's count as read, moved by every row that has come or gone since (a move shown
 * first, a live one, a new task); the next read of the list sets it again. None when the read had no counts.
 */
export function stageCount(page: TaskPage, stage: string, loaded: number): number | undefined {
  if (!page.counts) return undefined;
  return Math.max(0, (page.counts.stage[stage] ?? 0) + loaded - (page.counted?.[stage] ?? 0));
}

export interface Filters {
  /** An actor id: human:<id> or bot:<slug>. */
  owner?: string;
  /** A tag's key. */
  tag?: string;
  late?: boolean;
  /** Words in the title, or #N. */
  q?: string;
  /** Whose turn it is: an actor id. */
  waiting?: string;
  /** Who asked for it: an actor id. */
  asked?: string;
  due?: Due;
  /** The order drawn, only in the list beside an open task (search sortOf); none is the board's order. Not a filter: it
      narrows nothing. */
  sort?: Sort;
}

/** Overdue, due within a week (overdue too), or has a date (backend/task_match.py DUE). */
export type Due = 'overdue' | 'week' | 'any';

/** A list's order: the board's (the default, the stage's shared queue order), Priority (Tico's order for the person),
    or by when each task was made. */
export type Sort = 'board' | 'priority' | 'newest' | 'oldest';

/** Each sort as the server's `sort` names it (backend/hubdb.py TASK_ORDERS). The board's order and Priority send none
    here: a pipeline's read is in the server's queue order, as the board draws it, and under Priority the stage the list
    beside an open task shows is read on its own by priority (`stagePriorityQuery`). */
const SERVER_SORT: Partial<Record<Sort, string>> = { newest: 'newest', oldest: 'oldest' };

/** The server's most, one page at a time (backend/task_list_routes.py). */
const PAGE = 500;
/** Initial rows per stage on a pipeline board read, so busy stages never starve quieter stages. */
const STAGE_PAGE = 50;

/**
 * The list key's params, in the server's words. `pipeline`, `status` and `owner` are what the stream's matcher reads,
 * so a move or a new task lands in place; a search, a tag or Late make it read the list again instead.
 */
/** A task list's query (GET /api/v2/tasks), checked against the spec; the same object is the list's query key. */
export type TaskListParams = NonNullable<OperationInput<'GET /api/v2/tasks'>['query']>;

export function listParams(pipeline: string, f: Filters): TaskListParams {
  const p: TaskListParams = { pipeline, status: 'open', per_stage_limit: STAGE_PAGE, counts: 'stage', brief: true };
  if (f.owner) p.owner = f.owner;
  if (f.tag) p.label = f.tag;
  if (f.late) p.late = true;
  if (f.q) p.search = f.q;
  if (f.waiting) p.turn = f.waiting;
  if (f.asked) p.requester = f.asked;
  if (f.due) p.due = f.due;
  const sort = f.sort && SERVER_SORT[f.sort];
  if (sort) p.sort = sort;
  return p;
}

/** Whether a list read with `p` holds a task just filed, as the server would read it: the owner it narrows to, its
    words in the title. A new task has no tag, no date, nobody's turn yet, and the server may match an asker or a
    search's #N it cannot see here, so any other narrowing says no: such a list is read again, never guessed into. */
export function holdsNew(p: Partial<TaskListParams>, t: Pick<TaskItem, 'title' | 'owner_id'>): boolean {
  if (p.owner && p.owner !== t.owner_id) return false;
  if (p.search && !t.title.toLowerCase().includes(p.search.toLowerCase())) return false;
  return !(p.label || p.late || p.turn || p.requester || p.due);
}

/** The rows in the order `sort` draws them: as read for the board's order and Priority (the server's), else by when each was made, as the
    server pages them (a missing date first in Oldest), so a row the stream adds lands in its place, not at the end. */
export function inOrder<T extends Pick<TaskItem, 'id' | 'created_at'>>(rows: readonly T[], sort: Sort | undefined): readonly T[] {
  if (sort !== 'newest' && sort !== 'oldest') return rows;
  const key = (t: T) => t.created_at ?? '';
  const up = [...rows].sort((a, b) => (key(a) < key(b) ? -1 : key(a) > key(b) ? 1 : a.id < b.id ? -1 : a.id > b.id ? 1 : 0));
  return sort === 'newest' ? up.reverse() : up;
}

/** Any filter narrows the list: its rows are not the stage's whole count. */
export const isFiltered = (f: Filters) => !!(f.owner || f.tag || f.late || f.q || f.waiting || f.asked || f.due);

/** The stream sends each card's status line as it changes; a board on screen also reads its loaded rows again this
    often (`refreshLoaded`), so a change the stream missed heals (push first, a slow read only as the backstop). */
export const STATUS_BACKSTOP_MS = 5 * 60_000;
const BY_IDS = 100;

/** Every row a list holds read again by id, and its status (line, turn, Stopped) put back in place: its pages stay as
    loaded, and a row the stream changed while the read was out keeps what the stream said. */
export async function refreshLoaded(params: TaskListParams): Promise<void> {
  const key = keys.tasks.list(params);
  const before = new Map((queryClient.getQueryData<TaskPage>(key)?.tasks ?? []).filter((t) => !t.id.startsWith('tmp:')).map((t) => [t.id, t]));
  const ids = [...before.keys()];
  const fresh = new Map<string, TaskItem>();
  for (let i = 0; i < ids.length; i += BY_IDS) {
    const part = ids.slice(i, i + BY_IDS);
    // brief: only the status line, turn and Stopped are taken from it, and brief keeps all three
    const page = await operation('GET /api/v2/tasks', { query: { ids: part.join(','), status: 'all', limit: part.length, brief: true } });
    for (const t of page.tasks) fresh.set(t.id, t);
  }
  const state = queryClient.getQueryState(key);
  // A read by ID can update statuses, but only a successful list read can restore access to the list.
  if (!fresh.size || (state && faultHides({ isError: state.status === 'error', error: state.error, data: state.data }))) return;
  const status = (t: TaskItem, f: TaskItem): TaskItem => ({ ...t, status_line: f.status_line ?? null, turn: f.turn, stuck: f.stuck });
  queryClient.setQueryData<TaskPage>(key, (cur) => {
    if (!cur) return cur;
    const tasks = cur.tasks.map((t) => {
      const f = fresh.get(t.id);
      return f && before.get(t.id) === t ? status(t, f) : t;
    });
    return { ...cur, tasks };
  });
}

/** One stage's open tasks under the filters (`GET /api/v2/tasks?stage=<id>`), its pill's list: paged on its own
    (`loadMore` of its params), its count the server's for that same read (`counts`, stageCount). */
export const stageTasksParams = (pipeline: string, stage: string, f: Filters): TaskListParams => ({ ...listParams(pipeline, f), stage });

/** The server's most rows per stage in a board read (backend/task_list_routes.py `per_stage_limit`). */
const STAGE_MOST = 200;

/**
 * A list read as deep as it was loaded: a change elsewhere (the stream's, the person's own) reads the list again, and
 * the rows its More pages added stay. A board read takes as many rows a stage as its fullest stage held, up to the
 * server's most; any other list reads its pages on until it holds as many rows as before.
 */
async function readLoaded(params: TaskListParams, signal: AbortSignal): Promise<TaskPage> {
  const held = (queryClient.getQueryData<TaskPage>(keys.tasks.list(params))?.tasks ?? []).filter((t) => !t.id.startsWith('tmp:'));
  if (params.per_stage_limit) {
    const fullest = Math.max(0, ...Object.values(perStage(held)));
    const per_stage_limit = Math.min(STAGE_MOST, Math.max(params.per_stage_limit, fullest));
    return operation('GET /api/v2/tasks', { query: { ...params, per_stage_limit } }, { signal });
  }
  let page: TaskPage = await operation('GET /api/v2/tasks', { query: params }, { signal });
  while (page.tasks.length < held.length && page.next_after) {
    const more: TaskPage = await operation('GET /api/v2/tasks', { query: { ...params, after: page.next_after } }, { signal });
    const seen = new Set(page.tasks.map((t) => t.id));
    page = { ...page, tasks: [...page.tasks, ...more.tasks.filter((t) => !seen.has(t.id))], next_after: more.next_after ?? null };
  }
  return page;
}

const listQuery = (params: TaskListParams) =>
  queryOptions({
    queryKey: keys.tasks.list(params),
    queryFn: async ({ signal }): Promise<TaskPage> => {
      const page = await readLoaded(params, signal);
      return page.counts ? { ...page, counted: perStage(page.tasks) } : page;
    },
  });

export const stageTasksQuery = (pipeline: string, stage: string, f: Filters) => listQuery(stageTasksParams(pipeline, stage, f));

export const pipelineTasksQuery = (pipeline: string, f: Filters) => listQuery(listParams(pipeline, f));

/** A task's id as a board shows it, with its pipeline's letters ("G35001", "E-12"): the number in it. */
const BOARD_ID = /^#?[a-z]{1,2}-?(\d{2,})$/i;
export const numberIn = (words: string): string | undefined => BOARD_ID.exec(words)?.[1];

/** Whether the server ranks a palette search (`rank=search`): one from before that answers 422 `filter`, and is not
    asked again in this load. */
let ranks = true;

/** One page of search hits in the server's search ranking (open first, then an exact number, an exact title, a title's
    start, a word), or in the list's own order from a server without it, or for words it cannot rank (422 `rank`). */
async function rankedHits(query: TaskListParams, signal: AbortSignal) {
  if (ranks)
    try {
      // `rank` joins the spec with the server's ranking; until then the generated type does not name it
      return await operation('GET /api/v2/tasks', { query: { ...query, rank: 'search' } as TaskListParams }, { signal });
    } catch (e) {
      if (!(e instanceof ApiError && e.status === 422 && (e.code === 'filter' || e.code === 'rank'))) throw e;
      if (e.code === 'filter') ranks = false;
    }
  return operation('GET /api/v2/tasks', { query }, { signal });
}

/** Search's task hits (Cmd+K, and the list of a task opened from it, so the task picked is in it): any pipeline's, by
    title words or #N (the server's `search`, ranked), and by the id a board shows, that one first: the server knows a
    task by its number, not its pipeline's letters, so it is read by its exact number, snoozed, done or closed alike.
    Under the list root, so the stream's changes reach it. */
export const taskHitsQuery = (words: string, limit: number) => {
  const params = { search: words, limit, brief: true as const };
  return queryOptions({
    queryKey: keys.tasks.list({ ...params, hits: 'true' }),
    queryFn: async ({ signal }) => {
      const id = numberIn(params.search);
      const [found, byId] = await Promise.all([
        rankedHits(params, signal),
        id ? operation('GET /api/v2/tasks', { query: { number: Number(id), limit: 1, brief: true } }, { signal }).catch(() => null) : null,
      ]);
      const exact = byId?.tasks.filter((t) => String(t.number) === id) ?? [];
      return { ...found, tasks: [...exact, ...found.tasks.filter((t) => !exact.some((e) => e.id === t.id))].slice(0, params.limit) };
    },
  });
};

const loading = new Set<string>();

/** The next page of a pipeline's open list, added to the same cache entry (so the stream keeps patching it). */
export const loadMore = (pipeline: string, f: Filters) => loadMoreOf(listParams(pipeline, f));

/** Load remaining rows for one stage into the pipeline's open list cache entry. */
export const loadStageMore = (pipeline: string, stage: string, f: Filters) => appendTaskPage(listParams(pipeline, f), stage);

/** The next page of any list read with these params. */
export const loadMoreOf = (params: TaskListParams) => appendTaskPage(params);

async function appendTaskPage(params: TaskListParams, stage?: string): Promise<void> {
  const key = keys.tasks.list(params);
  const id = JSON.stringify([key, stage]);
  const cache = queryClient.getQueryCache();
  const list = cache.find<TaskPage>({ queryKey: key, exact: true });
  const have = list?.state.data;
  if (!list || !have || loading.has(id)) return;
  const started = list.state;
  if (faultHides({ isError: started.status === 'error', error: started.error, data: have })) return;
  const after = stage === undefined ? have.next_after : have.stageAfter?.[stage];
  if (after === null || (stage === undefined && !after)) return;
  const { per_stage_limit: _psl, counts: _c, ...base } = params;
  const query = stage === undefined ? { ...params, after } : { ...base, stage, limit: PAGE, ...(after ? { after } : {}) };
  loading.add(id);
  let reread = false;
  const unsubscribe = cache.subscribe((event) => {
    if (event.query === list && event.type === 'updated' && event.action.type === 'success' && !event.action.manual) reread = true;
  });
  try {
    const page = await operation('GET /api/v2/tasks', { query });
    if (cache.find({ queryKey: key, exact: true }) !== list) return;
    const state = list.state;
    if (faultHides({ isError: state.status === 'error', error: state.error, data: state.data })) return;
    queryClient.setQueryData<TaskPage>(key, (cur) => {
      if (!cur) return cur;
      // A newer read can restart a list while this page is in flight.
      if (stage === undefined ? cur.next_after !== after : cur.cursor !== have.cursor || cur.stageAfter?.[stage] !== after) return cur;
      const seen = new Set(cur.tasks.map((t) => t.id));
      const fresh = page.tasks.filter((t) => !seen.has(t.id));
      const counted = cur.counted && perStage(fresh, { ...cur.counted });
      const next = page.next_after ?? null;
      return {
        ...cur,
        tasks: [...cur.tasks, ...fresh],
        ...(stage === undefined ? { next_after: next } : { stageAfter: { ...cur.stageAfter, [stage]: next } }),
        ...(counted && { counted }),
      };
    });
  } catch (error) {
    if (error instanceof Error && faultHides({ isError: true, error, data: have })) {
      // Only a successful list fetch supersedes a refusal. A live or optimistic write is not a read.
      if (cache.find({ queryKey: key, exact: true }) !== list) return;
      if (!reread) refuseCachedRead(list, error);
      else void queryClient.invalidateQueries({ queryKey: key, exact: true }, { cancelRefetch: false });
    } else {
      toast({ text: "Couldn't read more", kind: 'failed' });
    }
  } finally {
    unsubscribe();
    loading.delete(id);
  }
}

/* ---------------------------------------------------------------- changes */

const listsHolding = (id: string): QueryKey[] =>
  queryClient
    .getQueriesData<TaskPage>({ queryKey: ['tasks', 'list'] })
    .filter(([, d]) => d?.tasks?.some((t) => t.id === id))
    .map(([k]) => k);

const patchRow = (cur: TaskPage | undefined, id: string, change: (t: TaskItem) => TaskItem | null): TaskPage | undefined =>
  cur && {
    ...cur,
    tasks: cur.tasks.flatMap((t) => {
      if (t.id !== id) return [t];
      const next = change(t);
      return next ? [next] : [];
    }),
  };

function findTask(id: string): TaskItem | undefined {
  for (const [, d] of queryClient.getQueriesData<TaskPage>({ queryKey: ['tasks', 'list'] })) {
    const t = d?.tasks?.find((x) => x.id === id);
    if (t) return t;
  }
  return undefined;
}

/** The stage `to` names in the task's pipeline (an id or a name), or null for done, closed or next. */
function stageIn(pipelineId: string | null, to: string): Stage | null {
  const p = queryClient.getQueryData<Pipeline[]>(pipelinesQuery.queryKey)?.find((x) => x.id === pipelineId);
  return p?.stages.find((s) => s.id === to || s.name.toLowerCase() === to.toLowerCase()) ?? null;
}

/**
 * Move a task to a stage: it shows there at once and is taken back if the server refuses (a requirement not met, a
 * newer version). The refusal's words are the error's message.
 */
export async function moveTask(id: string, to: string): Promise<TaskItem> {
  const before = findTask(id);
  const stage = before ? stageIn(before.pipeline_id, to) : null;
  const shown = listsHolding(id);
  const now = new Date().toISOString();
  const { task } = await write<{ task: TaskItem }>({
    key: shown.length ? shown : keys.tasks.detail(id),
    optimistic: (cur: TaskPage | undefined) =>
      stage && cur?.tasks ? patchRow(cur, id, (t) => ({ ...t, stage_id: stage.id, stage_since: now })) : cur,
    send: (idempotencyKey) =>
      operation('POST /api/v2/tasks/{tid}/move', { path: { tid: id }, body: { to: stage?.id ?? to, version: before?.version } }, { idempotencyKey }),
    settle: (cur: TaskPage | undefined, answer) =>
      cur?.tasks ? patchRow(cur, id, (t) => (answer.task.status === t.status ? { ...t, ...answer.task } : null)) : cur,
    revert: (cur: TaskPage | undefined) =>
      before && cur?.tasks ? patchRow(cur, id, (t) => ({ ...t, stage_id: before.stage_id, stage_since: before.stage_since })) : cur,
  });
  return task;
}

/* ---------------------------------------------------------------- a swipe: one stage on or back, and its Undo */

/** A swiped move's answer: saved, with the task's new `version` (the receipt its Undo names); nothing moved; or held by
    a company rule (`held`, its words), which saved nothing and so has nothing to undo. */
export type Stepped = { moved: true; version: number } | { moved: false } | { held: string };

/** What a refused move says: its code, its reason, and what the stage still needs, one line each. */
export interface StepRefusal {
  code: string;
  reason: string;
  missing: string[];
}

export function stepRefusalOf(e: unknown): StepRefusal {
  if (!(e instanceof ApiError)) return { code: '', reason: '', missing: [] };
  const missing = Array.isArray(e.extra['missing']) ? e.extra['missing'].map(String) : [];
  return { code: e.code, reason: e.message, missing };
}

/** Every list and shelf count of `pipeline` (open, snoozed, done), and any other list holding the task, read again
    after a swipe's change: what the server holds now lands through the reads and the stream's version-aware patches,
    never a receipt written over them. A read already on its way is let finish (`cancelRefetch: false`), never cut. */
function readAgain(id: string, pipeline: string | null): Promise<unknown> {
  const ofPipeline = (key: QueryKey) =>
    key[0] === 'tasks' && (key[1] === 'list' || key[1] === 'shelf-count') && (key[2] as { pipeline?: unknown } | undefined)?.pipeline === pipeline;
  const held = new Set(listsHolding(id).map((key) => JSON.stringify(key)));
  return queryClient.invalidateQueries({ predicate: (q) => held.has(JSON.stringify(q.queryKey)) || (!!pipeline && ofPipeline(q.queryKey)) }, { cancelRefetch: false });
}

/** One swipe's move: the task as the row showed it (`version`, never a newer one read since) to `to`. The row stays,
    waiting, until the answer and the reads after it (the swipe's muted row). Saved, it answers its receipt; held by a
    company rule, why (nothing saved); refused (what is missing, a newer version), the refusal. */
export async function stepTask(id: string, pipeline: string | null, to: string, version: number, why?: string): Promise<Stepped> {
  try {
    const a = await operation('POST /api/v2/tasks/{tid}/move', { path: { tid: id }, body: { to, version, ...(why && { why }) } }, { idempotencyKey: newId() });
    if ('held' in a) return { held: a.held.text };
    return a.moved ? { moved: true, version: a.version } : { moved: false };
  } finally {
    await readAgain(id, pipeline);
  }
}

/** Take back a swiped move, at the version its receipt names: a Done is reopened as its own Undo (the visit it ended
    comes back, nobody is woken, no reason asked); a stage move goes back to the stage it left. Refused when the task
    changed since, or when the stage it goes back to refuses it. */
export async function unstepTask(id: string, pipeline: string | null, receipt: { version: number; done: boolean; from: string }): Promise<void> {
  const body = receipt.done ? { to: 'reopen', undo: true, version: receipt.version } : { to: receipt.from, version: receipt.version };
  try {
    await operation('POST /api/v2/tasks/{tid}/move', { path: { tid: id }, body }, { idempotencyKey: newId() });
  } finally {
    void readAgain(id, pipeline);
  }
}

/** When the snooze a task's row showed would have ended, for its Unsnooze's Undo: only a plain timed one, as the open
    task last read it at the row's own `version` (none read, or read at another version: none). On ice (no end) and a
    snooze that waits on a reply are never put back as a timed one, so they have none. */
export function timedSnoozeShown(id: string, version: number, now = Date.now()): string | null {
  const read = queryClient.getQueryData<{ version?: number; snooze?: { until?: string | null; waiting_for_reply?: boolean } | null }>(keys.tasks.detail(id));
  const snooze = read?.version === version ? read.snooze : null;
  return snooze?.until && !snooze.waiting_for_reply && Date.parse(snooze.until) > now ? snooze.until : null;
}

/** Unsnooze a whole task from a pipeline's Snoozed pill (POST /api/v2/tasks/{tid}/unsnooze): the version it answers,
    which its Undo names. */
export async function unsnoozeTaskNow(id: string, pipeline: string | null): Promise<number> {
  try {
    const done = await operation('POST /api/v2/tasks/{tid}/unsnooze', { path: { tid: id }, body: {} }, { idempotencyKey: newId() });
    return done.task.version;
  } finally {
    await readAgain(id, pipeline);
  }
}

/** Snooze a whole task again until `until` (the Undo of its Unsnooze), at the version that Unsnooze answered. */
export async function resnoozeTask(id: string, pipeline: string | null, until: string, version: number): Promise<void> {
  try {
    await operation('POST /api/v2/tasks/{tid}/snooze', { path: { tid: id }, body: { until, version } }, { idempotencyKey: newId() });
  } finally {
    void readAgain(id, pipeline);
  }
}

/** Snooze one For you row for the person alone until `until` (POST /api/v2/needs-you/snooze): an ask or a ❓ on a
    task, or a row with none the server lets them snooze (`snoozable`). Snoozed reads again; For you is the caller's. */
export async function snoozeForYou(id: string, until: string): Promise<void> {
  await operation('POST /api/v2/needs-you/snooze', { body: { id, until } }, { idempotencyKey: newId() });
  void queryClient.invalidateQueries({ queryKey: flowSnoozedAsksQuery.queryKey });
}

/** Bring a snoozed For you row back now (unsnoozeFlowAsk), Snoozed read again before it settles. */
export async function unsnoozeForYou(id: string): Promise<void> {
  await unsnoozeFlowAsk(id);
  await queryClient.invalidateQueries({ queryKey: flowSnoozedAsksQuery.queryKey });
}

export interface NewTask {
  title: string;
  pipeline: string;
  owner?: string | null;
  /** A stage other than the first ("+" in a stage's head): the task is filed, then moved there. */
  stage?: string | null;
  /** What it is about: its first message, posted as yours (a task has no description of its own). */
  message?: string | null;
}

export interface Created {
  task: TaskItem;
  /** Filed, but the move to the stage asked for was refused: why. */
  notMoved?: unknown;
}

/** A create's answer with its task, else a company rule held it (`held`, no task) and nothing was filed: thrown, so the
    pending row goes and the hold's reason is said as the refusal (`held: <reason>`). */
function filed<T extends { task?: unknown }>(made: T): T {
  if (made.task) return made;
  const reason = (made as { held?: { reason?: string } }).held?.reason || 'Held for review';
  throw Object.assign(new Error(reason), { code: `held: ${reason}` });
}

/** File a task: a pending row shows in its stage at once in the lists it fits, and becomes the real one when it lands;
    the pipeline's other lists (a tag's, Late) are read again then. `key`: the Idempotency-Key, the same for a resend
    of the same task. */
export async function createTask(input: NewTask, lists: QueryKey[], key?: string): Promise<Created> {
  const tmp = `tmp:${newId()}`;
  const first = queryClient.getQueryData<Pipeline[]>(pipelinesQuery.queryKey)?.find((p) => p.id === input.pipeline)?.stages[0];
  const into = input.stage ?? first?.id ?? null;
  const now = new Date().toISOString();
  let notMoved: unknown;
  const row: TaskItem = {
    id: tmp,
    number: null,
    title: input.title,
    status: 'open',
    pipeline_id: input.pipeline,
    stage_id: into,
    owner_id: input.owner ?? null,
    labels: [],
    late: null,
    turn: null,
    updated_at: now,
    stage_since: now,
    version: 0,
  };
  const fits = lists.filter((k) => holdsNew((k[2] ?? {}) as Partial<TaskListParams>, row));
  const { task } = await write<{ task: TaskItem }>({
    key: fits.length ? fits : keys.tasks.list(listParams(input.pipeline, {})),
    idempotencyKey: key,
    optimistic: (cur: TaskPage | undefined) => cur?.tasks && { ...cur, tasks: [row, ...cur.tasks] },
    send: async (idempotencyKey) => {
      const made = filed(
        await operation(
          'POST /api/v2/tasks',
          { body: { title: input.title, pipeline: input.pipeline, ...(input.owner ? { owner: input.owner } : {}), ...(input.message ? { message: input.message } : {}) } },
          { idempotencyKey },
        ),
      );
      if (!into || made.task.stage_id === into) return made;
      // A new task has no stage of its own choosing: it is filed into the first, then moved. A refused move keeps it.
      try {
        return await operation('POST /api/v2/tasks/{tid}/move', { path: { tid: made.task.id }, body: { to: into, version: made.task.version } });
      } catch (e) {
        notMoved = e;
        return made;
      }
    },
    // The stream's echo may already be in: replace by id so the row never shows twice. A read that landed while it was
    // sent dropped the pending row (the task was not made yet): the made one goes first, as the pending row did.
    settle: (cur: TaskPage | undefined, answer) =>
      cur?.tasks && {
        ...cur,
        tasks: cur.tasks.some((t) => t.id === answer.task.id)
          ? cur.tasks.filter((t) => t.id !== tmp)
          : cur.tasks.some((t) => t.id === tmp)
            ? cur.tasks.map((t) => (t.id === tmp ? answer.task : t))
            : [answer.task, ...cur.tasks],
      },
    revert: (cur: TaskPage | undefined) => cur?.tasks && { ...cur, tasks: cur.tasks.filter((t) => t.id !== tmp) },
  });
  for (const queryKey of lists) if (!fits.includes(queryKey)) void queryClient.invalidateQueries({ queryKey, exact: true });
  return { task, notMoved };
}

/** The open list keys of one pipeline (not its snoozed list), for a new task to show in. */
export const listsOf = (pipeline: string): QueryKey[] =>
  queryClient
    .getQueriesData<TaskPage>({ queryKey: ['tasks', 'list'] })
    .filter(([k, d]) => {
      const p = k[2] as Record<string, unknown> | undefined;
      // not a stage by priority: the stream's row reads it again, in Tico's order
      return !!d && p?.pipeline === pipeline && p.status === 'open' && !p.snoozed && p.sort !== 'priority';
    })
    .map(([k]) => k);

/* ---------------------------------------------------------------- many at once: Select, a stage's "⋯" */

const listsHoldingAny = (ids: ReadonlySet<string>): QueryKey[] =>
  queryClient
    .getQueriesData<TaskPage>({ queryKey: ['tasks', 'list'] })
    .filter(([, d]) => d?.tasks?.some((t) => ids.has(t.id)))
    .map(([k]) => k);

/** What did not change, and why: one line, for a toast. Empty when everything changed. */
export interface Skipped {
  n: number;
  why: string;
}

const skippedOf = (skipped: readonly { reason: string }[]): Skipped => ({ n: skipped.length, why: skipped[0]?.reason ?? '' });

/** Every key that shows one of `ids`: each changes at once; a skipped task comes back when its list is read again. */
async function many<T extends { skipped: readonly { reason: string }[] }>(
  ids: readonly string[],
  change: (t: TaskItem) => TaskItem | null,
  send: (k: string) => Promise<T>,
) {
  const set = new Set(ids);
  const shown = listsHoldingAny(set);
  const out = await write<T>({
    key: shown.length ? shown : [['tasks', 'list']],
    optimistic: (cur: TaskPage | undefined) =>
      cur?.tasks && { ...cur, tasks: cur.tasks.flatMap((t) => (set.has(t.id) ? [change(t)].filter((x) => x !== null) : [t])) },
    send,
  });
  if (out.skipped.length) for (const k of shown) void queryClient.invalidateQueries({ queryKey: k });
  return out;
}

/** Move tasks to a stage of their pipeline, or to `done`, `closed` or `reopen`, in one write. */
export async function moveMany(ids: readonly string[], to: string) {
  const now = new Date().toISOString();
  const leaves = to === 'done' || to === 'closed';
  const { moved, moved_unseen, skipped } = await many(
    ids,
    (t) => (leaves ? null : to === 'reopen' ? t : { ...t, stage_id: to, stage_since: now }),
    (idempotencyKey) => operation('POST /api/v2/tasks/move', { body: { ids: [...ids], to } }, { idempotencyKey }),
  );
  return { moved, movedUnseen: moved_unseen, skipped: skippedOf(skipped) };
}

/** Give tasks to one owner, in one write. */
export async function assignMany(ids: readonly string[], owner: string): Promise<Skipped> {
  const { skipped } = await many(
    ids,
    (t) => ({ ...t, owner_id: owner }),
    (idempotencyKey) => operation('POST /api/v2/tasks/owner', { body: { ids: [...ids], owner } }, { idempotencyKey }),
  );
  return skippedOf(skipped);
}

/** Snooze tasks until a time: they leave the board (Archived holds them under Snoozed). */
export async function snoozeMany(ids: readonly string[], until: string): Promise<Skipped> {
  const { skipped } = await many(
    ids,
    () => null,
    (idempotencyKey) => operation('POST /api/v2/tasks/snooze', { body: { ids: [...ids], until } }, { idempotencyKey }),
  );
  return skippedOf(skipped);
}

/* ---------------------------------------------------------------- Archived: snoozed, done, closed */

export type Shelf = 'snoozed' | 'done' | 'closed';
const SHELF_PAGE = 200;

/** One shelf of a pipeline's archive: snoozed open tasks in queue order; done and closed, the latest first. */
export function shelfParams(pipeline: string, shelf: Shelf, f: Filters): TaskListParams {
  // `counts` stays: a shelf past one page still says how many it holds (its `total`). Never the board's
  // `per_stage_limit`: the server takes it over `limit`, so a one-row count would read fifty rows a stage.
  const { per_stage_limit: _psl, ...board } = listParams(pipeline, f);
  const base: TaskListParams = { ...board, limit: SHELF_PAGE };
  if (shelf === 'snoozed') return { ...base, snoozed: 'only' };
  return { ...base, status: shelf, sort: 'finished' };
}

/** How many a shelf holds: its rows, or past one page the server's total; none when the server gave no total. */
export const shelfTotal = (page: TaskPage | undefined): number | undefined =>
  page && (page.next_after ? page.counts?.total : page.tasks.length);

/** How many tasks a shelf holds, for its pill while the pill is not open: one row read, with the server's total. Its
    own key, never a list's: a row patched out of it would leave the total as it was, so a change on its pipeline reads
    it again instead (live/patch.ts). */
export const shelfCountQuery = (pipeline: string, shelf: Shelf, f: Filters) => {
  const params: TaskListParams = { ...shelfParams(pipeline, shelf, f), limit: 1 };
  return queryOptions({
    queryKey: keys.tasks.shelfCount(params),
    queryFn: ({ signal }): Promise<TaskPage> => operation('GET /api/v2/tasks', { query: params }, { signal }),
    select: (page) => page.counts?.total ?? page.tasks.length,
  });
};

export const shelfQuery = (pipeline: string, shelf: Shelf, f: Filters) => {
  const params = shelfParams(pipeline, shelf, f);
  return queryOptions({
    queryKey: keys.tasks.list(params),
    queryFn: ({ signal }): Promise<TaskPage> => readLoaded(params, signal),
  });
};

/* ---------------------------------------------------------------- Edit pipeline: its stages */

/** A pipeline's whole settings record, as its save takes it back (GET /api/v2/pipelines/{id}). */
export type PipelineSettingsRecord = PipelineSettingsResult['pipeline'] & Record<string, unknown>;

export const pipelineSettingsQuery = (pipeline: string) =>
  queryOptions({
    queryKey: ['pipelines', pipeline, 'settings'] as const,
    queryFn: async ({ signal }) =>
      (await operation('GET /api/v2/pipelines/{pipeline_id}', { path: { pipeline_id: pipeline } }, { signal })).pipeline as PipelineSettingsRecord,
  });

/** A stage as the editor holds it: one already saved keeps its id; a new one has none until the save. A field left out
    keeps what the record has. `owner` is a teammate (`bot:<id>`, `human:<id>`), `assignee` (the task's), `pick` (one of
    several, set where it was) or null (none: the manager picks). */
export interface StageDraft {
  id?: string;
  name: string;
  side: boolean;
  /** The stage's goal, stored as `purpose`. */
  purpose?: string;
  owner?: string | null;
  /** At most this many tasks at once; not on the first stage or a side stage. */
  task_limit?: number | null;
  /** What it takes to leave the stage, as the record holds them (a decision model check is `kind: 'check'`); left out,
      the record's stay. */
  requirements?: readonly Record<string, unknown>[];
  /** What the stage does as a task enters: `{ act: 'github.queue' }`, `{ file_into: <pipeline> }` or nothing. */
  on_enter?: Record<string, unknown>;
  /** Skip this stage when, saved in the same save: null retires it, a question ('' retires) is checked against the rule
      as it was read (`rule_id`, `revision`); left out, the stage's rule stays. */
  skip_rule?: { question: string; rule_id?: string | null; revision?: number | null } | null;
}

/** The pipeline's own facts, as the editor holds them. A field left out keeps what the record has. */
export interface PipelineFacts {
  name?: string;
  goal?: string;
  manager_id?: string | null;
  /** Who owns it: only the company's owner and Admins may change it. */
  owner_id?: string | null;
  factory_id?: string | null;
  /** One or two letters its tasks are numbered with (E-12); null for none. */
  prefix?: string | null;
  /** How many times a bot may snooze a task in one stage; null for the server's default. */
  max_snoozes?: number | null;
  /** How many hours one snooze may last at most; null for no limit. */
  max_snooze_hours?: number | null;
}

const defined = <T extends object>(o: T): Partial<T> => Object.fromEntries(Object.entries(o).filter(([, v]) => v !== undefined)) as Partial<T>;

/** A drafted stage over the record's (or a new one): what the editor does not show is sent back as it was read. */
function stageOut(d: StageDraft, was: Record<string, unknown> | undefined): Record<string, unknown> {
  const base = was ?? { purpose: '', owner: null, task_limit: null, requirements: [] };
  const out: Record<string, unknown> = { ...base, ...defined(d) };
  if (!d.id) delete out.id;
  // One of several keeps its list; any other owner has none (a side stage never picks). The next-pick line is the server's.
  if (out.owner !== 'pick') delete out.pick;
  delete out.pick_next;
  if (out.side) out.task_limit = null;
  return out;
}

/** What a save sends, as the editor sets it. `version` is the settings_version the person read; left out, the record's. */
export interface PipelineSave {
  stages: readonly StageDraft[];
  facts?: PipelineFacts;
  version?: number;
  moveTo?: { pipeline: string; stage: string };
}

/**
 * Save a pipeline: its facts (Goal, Manager, Factory, Prefix) and its stages (names, order, side, goal, owner, limit,
 * added and removed). The record goes back whole, with the version the person read it at: someone else's save in
 * between is refused (409 task_changed) and nothing is lost. The board shows the new stages at once. A removed stage that
 * holds tasks is refused (409 stage_has_tasks) until `moveTo` says where its tasks go.
 */
export async function savePipeline(pipeline: string, { stages, facts = {}, version, moveTo }: PipelineSave): Promise<Pipeline> {
  const rec = await queryClient.ensureQueryData(pipelineSettingsQuery(pipeline));
  const held = new Map(rec.stages.map((s) => [s.id, s as unknown as Record<string, unknown>]));
  const next = stages.map((d) => stageOut(d, d.id ? held.get(d.id) : undefined));
  const { bot_families: _families, may_change: _may, may_choose_owner: _choose, ...kept } = rec;
  const shown = (list: Pipeline[] | undefined) =>
    list?.map((p) =>
      p.id === pipeline
        ? {
            ...p,
            ...(facts.name ? { name: facts.name } : {}),
            ...(facts.manager_id !== undefined ? { manager: facts.manager_id } : {}),
            ...(facts.owner_id !== undefined ? { boardOwner: facts.owner_id } : {}),
            stages: stages.map((d, i) => ({
              id: d.id ?? `tmp:${i}`,
              name: d.name,
              side: d.side,
              owner: d.owner !== undefined ? holder(d.owner) : (p.stages.find((st) => st.id === d.id)?.owner ?? null),
            })),
          }
        : p,
    );
  const out = await write<PipelineSettingsResult>({
    key: pipelinesQuery.queryKey,
    optimistic: shown,
    send: (idempotencyKey) =>
      operation(
        'POST /api/v2/pipelines/{pipeline_id}',
        {
          path: { pipeline_id: pipeline },
          body: { ...kept, ...defined(facts), stages: next, settings_version: version ?? rec.settings_version, ...(moveTo ? { move_tasks_to: moveTo } : {}) },
        },
        { idempotencyKey },
      ),
    settle: (list: Pipeline[] | undefined, answer) => list?.map((p) => (p.id === pipeline ? adaptPipeline(answer.pipeline as PipelineRecord) : p)),
  });
  queryClient.setQueryData(pipelineSettingsQuery(pipeline).queryKey, out.pipeline as PipelineSettingsRecord);
  // A stage's Skip this stage when is a stage rule: the rules read again (routines/queries.ts stageRulesQuery).
  if (stages.some((d) => d.skip_rule !== undefined)) void queryClient.invalidateQueries({ queryKey: ['rules', 'stage'] });
  return adaptPipeline(out.pipeline as PipelineRecord);
}

/** A board's Log (GET /api/v2/pipelines/<id>/log), newest first: each save names its first change and carries every
    change in `changes`, with the version it made. Read each time it opens: no live topic tells of a save. */
export const pipelineLogQuery = (pipeline: string) =>
  queryOptions({
    queryKey: ['pipelines', pipeline, 'log'] as const,
    queryFn: async ({ signal }) => (await operation('GET /api/v2/pipelines/{pipeline_id}/log', { path: { pipeline_id: pipeline } }, { signal })).log,
    staleTime: 0,
  });

/** The record as it is on the server now, past the cache (someone saved first): the editor compares it with what it read. */
export const pipelineSettingsNow = (pipeline: string) => queryClient.fetchQuery({ ...pipelineSettingsQuery(pipeline), staleTime: 0 });

/** Rename one stage from the board: the record is read fresh and goes back whole at the version read, with only that
    stage's name changed. The stage keeps its id, so every task in it stays put. `from` is the name the person saw when
    they began typing: when someone renamed or removed the stage since, nothing is saved and the refusal says so, so a
    stale box never overwrites a newer name. */
export async function renameStage(pipeline: string, stage: string, from: string, name: string): Promise<Pipeline> {
  const rec = await pipelineSettingsNow(pipeline);
  const now = rec.stages.find((s) => s.id === stage);
  // Refused: the board reads its stages again, so the column shows what the record says now.
  if (!now || now.name !== from) void queryClient.invalidateQueries({ queryKey: pipelinesQuery.queryKey });
  if (!now) throw new ApiError(404, 'stage_gone', `${from} is no longer on this board`);
  if (now.name !== from) throw new ApiError(409, 'stage_renamed', `Someone renamed ${from} to ${now.name} first`);
  const stages = rec.stages.map((s) => ({ id: s.id, name: s.id === stage ? name : s.name, side: s.side }));
  return savePipeline(pipeline, { stages, version: rec.settings_version });
}

/** What changed between two reads of a record, as a person names it: a fact, or a stage by its name (the old editor's
    peChanged). */
export function pipelineChanged(a: PipelineSettingsRecord, b: PipelineSettingsRecord): string[] {
  const out: string[] = [];
  const facts: [string, string][] = [['name', 'Name'], ['goal', 'Goal'], ['manager_id', 'Manager'], ['factory_id', 'Factory'], ['prefix', 'Prefix'], ['private', 'Private'], ['owner_id', 'Owner'], ['max_snoozes', 'Max snoozes'], ['max_snooze_hours', 'Max snooze hours']];
  for (const [key, label] of facts) if (JSON.stringify(a[key] ?? null) !== JSON.stringify(b[key] ?? null)) out.push(label);
  const own = ({ pick_next: _next, ...s }: Record<string, unknown>) => JSON.stringify(s);
  const before = new Map(a.stages.map((s) => [s.id, s as unknown as Record<string, unknown>]));
  for (const s of b.stages) {
    const was = before.get(s.id);
    if (!was) out.push(`${s.name} (added)`);
    else if (own(was) !== own(s as unknown as Record<string, unknown>)) out.push(s.name);
  }
  const kept = new Set(b.stages.map((s) => s.id));
  for (const s of a.stages) if (!kept.has(s.id)) out.push(`${s.name} (removed)`);
  if (!out.length && a.stages.map((s) => s.id).join() !== b.stages.map((s) => s.id).join()) out.push('The order of the stages');
  return out;
}

/* ---------------------------------------------------------------- New pipeline */

/** The ids the server keeps for paths of its own (backend/task_pipelines_routes.py RESERVED). */
const RESERVED = new Set(['overview', 'setup', 'decisions', 'review', 'tasks', 'new', 'log', 'retire']);

/** A new pipeline's id from its name: lowercase words joined by dashes, never one in use (a retired one included), since
    a save to a taken id changes that pipeline. */
export function pipelineIdFor(name: string, taken: ReadonlySet<string>): string {
  const base = name.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 56) || 'pipeline';
  let id = base;
  for (let n = 2; taken.has(id) || RESERVED.has(id); n += 1) id = `${base}-${n}`;
  return id;
}

/** Make a pipeline (POST /api/v2/pipelines/{new id}: the save that makes one). Only the company's owner and Admins may;
    the server says so otherwise. It shows in the pipeline menu at once. */
export async function createPipeline(facts: PipelineFacts & { name: string }, stages: readonly StageDraft[]): Promise<Pipeline> {
  const all = await operation('GET /api/v2/pipelines');
  const id = pipelineIdFor(facts.name, new Set(all.pipelines.map((p) => p.id)));
  const record = { ...defined(facts), stages: stages.map((d) => stageOut({ ...d, id: undefined }, undefined)) };
  const made: Pipeline = { id, name: facts.name, stages: [], owner: facts.manager_id ?? null, done: null, closed: null, mayChange: true, manager: facts.manager_id ?? null };
  const out = await write<PipelineSettingsResult>({
    key: pipelinesQuery.queryKey,
    optimistic: (list: Pipeline[] | undefined) => (list ? [...list, made] : list),
    send: (idempotencyKey) => operation('POST /api/v2/pipelines/{pipeline_id}', { path: { pipeline_id: id }, body: record }, { idempotencyKey }),
    settle: (list: Pipeline[] | undefined, answer) => list?.map((p) => (p.id === id ? adaptPipeline(answer.pipeline as PipelineRecord) : p)),
  });
  queryClient.setQueryData(pipelineSettingsQuery(id).queryKey, out.pipeline as PipelineSettingsRecord);
  return adaptPipeline(out.pipeline as PipelineRecord);
}

/** The live factories a pipeline can sit in (GET /api/v2/factories); null when the read fails (the field is left out). */
export const factoryChoicesQuery = queryOptions({
  queryKey: ['pipelines', 'factories'] as const,
  queryFn: async ({ signal }) => {
    try {
      return (await operation('GET /api/v2/factories', { query: { period: '7d' } }, { signal })).factories.map((f) => ({ id: f.id, name: f.name }));
    } catch {
      return null;
    }
  },
});

/* ---------------------------------------------------------------- Flow: what waits on you */

export interface FlowItem {
  /** The task's id. */
  id: string;
  number: number | null;
  title: string;
  pipeline_id: string | null;
  stage_id: string | null;
  owner_id: string | null;
  late: boolean;
  stuck: boolean;
  since: string;
  /** The open tasks it holds up. */
  blocks?: { number: number | null }[];
  /** What it asks of the person, when an ask holds it (`ask`): its kind ("ok", "page"), who asked and what it shows
      ("email:<send id>", "page:<file>@<v>"), and its line. */
  ask?: { kind: string; by: string | null; shows: string[]; line?: string; requirement?: string };
  /** What its ask is about, when the server lets this person read it (Needs you `about`): a page ask's page title, a
      Finance OK's payee and amount. The row shows it in place of the task's title. */
  about?: string;
  /** Each open ❓ an agent put to the person on the task, in Tico's order, whatever item the row stands for: its id as
      Needs you names it (`qmark:<id>`), its line, the lines after it (`detail`), up to three answers it offers and the
      agent that asks. The row's card answers the first. */
  questions?: FlowQuestion[];
  entity_id?: string;
  reason?: string;
  /** Each Needs-you item on the task, in Tico's order: For you draws one row for each (forYouRows). A row read
      before these were kept has none, and draws as one row. */
  entries?: FlowEntry[];
}

/** One Needs-you item on a task (FlowItem `entries`): its id, what it waits on there (as `waits` names it), its line,
    what it is about when the server says, and its ❓ when it is one. */
export interface FlowEntry {
  id: string;
  wait: string;
  line: string;
  about?: string;
  question?: FlowQuestion;
  /** The person may snooze it for themselves (snoozableOf). */
  snoozable?: boolean;
}

/** A ❓ on a task's row (FlowItem `questions`). */
export interface FlowQuestion {
  id: string;
  line: string;
  detail?: string;
  choices: string[];
  by: string | null;
}

/** An approval that waits on the person, always with the requirement it answers. */
export type ApprovalItem = FlowItem & { ask: NonNullable<FlowItem['ask']> & { requirement: string } };

const FLOW_PAGE = 100; // The Contacts names read accepts up to 100 IDs.

const NAMES_BACKSTOP_MS = 2 * 60 * 1000;

/** Each relationship's name, by its id, read in pages of FLOW_PAGE; a name the person may not read is missing. */
export function useContactNames(pages: readonly (readonly Pick<FlowItem, 'entity_id'>[])[]): Map<string, string> {
  const seen = new Set<string>();
  const batches: string[][] = [];
  for (const page of pages) {
    const ids = [];
    for (const { entity_id: id } of page) {
      if (!id || seen.has(id)) continue;
      seen.add(id);
      ids.push(id);
    }
    // Mine collects all Needs you pages before deduplicating tasks.
    ids.sort();
    for (let start = 0; start < ids.length; start += FLOW_PAGE) batches.push(ids.slice(start, start + FLOW_PAGE));
  }
  const reads = useQueries({ queries: batches.map((ids) => queryOptions({
    queryKey: ['contacts', 'names', ids] as const,
    queryFn: ({ signal }) => operation('POST /api/v2/entities/names', { body: { ids } }, { signal }),
    staleTime: 0,
    gcTime: NAMES_BACKSTOP_MS,
    // Names follow Contacts access live; a name lost while Flow stays open drops within two minutes.
    refetchInterval: NAMES_BACKSTOP_MS,
    refetchOnWindowFocus: true,
  })) });
  return new Map(reads.flatMap((read) => read.isSuccess ? Object.entries(read.data.names) : []));
}

export function flowTask(t: TaskItem): FlowItem {
  return {
    id: t.id,
    number: t.number ?? null,
    title: t.title,
    pipeline_id: t.pipeline_id,
    stage_id: t.stage_id,
    owner_id: t.owner_id,
    late: !!t.late,
    stuck: !!t.stuck,
    since: t.stage_since ?? t.updated_at,
    blocks: t.blocks,
    entity_id: t.entity_id,
    reason: t.turn?.line,
  };
}

/** Mine's history is the person's tasks. All uses the same scope on each shelf as on its open list. */
export const flowListParams = (owner: string | undefined, shelf: 'open' | 'snoozed' | 'done'): TaskListParams => ({
  ...(owner === undefined ? { claimable: true } : { owner, exact: true }),
  status: shelf === 'done' ? 'done' : 'open',
  ...(shelf === 'snoozed' && { snoozed: 'only' }),
  ...(shelf === 'done' && { sort: 'finished' }),
  limit: FLOW_PAGE,
  brief: true,
});

export const flowListQuery = (params: ReturnType<typeof flowListParams>) => infiniteQueryOptions({
  // The list patcher refetches Flow's loaded pages for relevant task events.
  queryKey: keys.tasks.flow(params),
  initialPageParam: null as string | null,
  queryFn: ({ pageParam, signal }): Promise<TaskPage> =>
    operation('GET /api/v2/tasks', { query: pageParam ? { ...params, after: pageParam } : params }, { signal }),
  getNextPageParam: (page) => page.next_after ?? undefined,
  staleTime: STATUS_BACKSTOP_MS,
  refetchInterval: STATUS_BACKSTOP_MS,
});

export const flowCountStatusQuery = queryOptions({
  queryKey: ['flow', 'count'] as const,
  queryFn: async ({ signal }) => {
    const read = await operation('GET /api/v2/needs-you', { query: { count: true } }, { signal });
    // count=true answers the counts alone, one of the two shapes NeedsYou declares
    if (!('flow_count' in read)) throw new Error('Needs you answered without its counts');
    // every item, as For you draws one row each (useForYouCount), never a task's items as one; and every task an item
    // names, the Dot where the whole list is not read (useNeedsYou)
    const counted: { count: number; wakeAt: number | null; taskIds?: string[] } = {
      count: read.count,
      wakeAt: read.snooze_refresh_in_ms == null ? null : performance.now() + read.snooze_refresh_in_ms,
    };
    if (read.task_ids) counted.taskIds = read.task_ids;
    return counted;
  },
});

export const flowCountQuery = queryOptions({
  ...flowCountStatusQuery,
  select: ({ count }) => count,
});

/** Whether something on screen keeps Needs you's list read (For you, Tico's ask strip, a board's Dots): the `needs`
    topic reads it again whenever it may have moved, so its count and its next snooze's end are current, and the count's
    own read (`count=true`) is not needed beside it. Not while its read fails: the count stands in then. */
const flowListLive = (): boolean => {
  const list = queryClient.getQueryCache().find({ queryKey: flowQuery.queryKey, exact: true });
  return !!list?.isActive() && list.state.status !== 'error';
};
const hearFlowObservers = (on: () => void) =>
  queryClient.getQueryCache().subscribe((e) => {
    if (e.query.queryKey.length === 1 && e.query.queryKey[0] === flowQuery.queryKey[0]) on();
  });
export const useFlowListLive = (): boolean => useSyncExternalStore(hearFlowObservers, flowListLive);

/** The soonest a snooze's end reads Needs you again: an end the server keeps saying is now never reads in a loop. */
const WAKE_MIN_MS = 1000;

/** One timer for the shared count and the corresponding Needs you lists, armed from the list while it is live (its
    answer says when its next snooze ends, as the count's does), else from the count, read only then. */
export function useFlowCountRefresh(enabled: boolean) {
  const listed = useFlowListLive();
  const count = useQuery({ ...flowCountStatusQuery, enabled: enabled && !listed });
  const list = useQuery({ ...flowQuery, enabled: false, select: (f) => f.nextWake ?? null });
  const wakeAt = listed ? list.data : count.data?.wakeAt;
  const dataUpdatedAt = listed ? list.dataUpdatedAt : count.dataUpdatedAt;
  useEffect(() => {
    if (!enabled) return;
    // Rearm after every read, even when it reports the same deadline.
    const delay = wakeAt == null ? STATUS_BACKSTOP_MS : Math.min(STATUS_BACKSTOP_MS, Math.max(WAKE_MIN_MS, wakeAt - performance.now()));
    let timer: ReturnType<typeof setTimeout>;
    const refresh = () => {
      timer = setTimeout(refresh, STATUS_BACKSTOP_MS);
      // a hidden tab only marks them stale, and reads what is on screen once it shows (live/patch.ts)
      for (const queryKey of [['flow'], ['flow-snoozed'], ['needs']]) invalidateOnScreen({ queryKey });
    };
    timer = setTimeout(refresh, delay);
    return () => clearTimeout(timer);
  }, [enabled, wakeAt, dataUpdatedAt]);
}

/** The asks the person snoozed (GET /api/v2/needs-you/snoozed, a slow read). Its own root, never under ['flow']: each
    `needs` event reads Needs you again, and this list moves only by a snooze (the person's own, which reads it again),
    its end (useFlowCountRefresh) or a reconnect after a gap (a quiet root). A `needs` event only marks it stale. */
export const flowSnoozedAsksQuery = queryOptions({
  queryKey: ['flow-snoozed'] as const,
  queryFn: ({ signal }) => operation('GET /api/v2/needs-you/snoozed', {}, { signal }),
});

export async function unsnoozeFlowAsk(id: string) {
  await write({
    key: flowQuery.queryKey,
    wait: true,
    optimistic: (current: Flow | undefined) => current,
    send: (idempotencyKey) => operation('POST /api/v2/needs-you/unsnooze', { body: { id } }, { idempotencyKey }),
  });
  void queryClient.invalidateQueries({ queryKey: ['needs'] });
}

export const flowOriginQuery = (id: string) => queryOptions({
  queryKey: ['flow', 'origin', id] as const,
  queryFn: ({ signal }) => operation('GET /api/v2/origins/{ref}', { path: { ref: id } }, { signal }),
});

/** What waits on the person with no one task to open (Needs you `access`, `key`, `key_drop`, `paused`): an access
    request, a key card, a key-drop proposal, or an agent that cannot run, however many tasks it holds up. For you draws
    each as one row that opens its ask sheet, where it is answered. */
export type FlowRequest = NeedsYouItem & { kind: 'access' | 'key' | 'key_drop' | 'paused' };
const REQUESTS = new Set<string>(['access', 'key', 'key_drop', 'paused']);
const isRequest = (it: NeedsYouItem): it is FlowRequest => REQUESTS.has(it.kind);
/** What waits on the person with no task and no request card: a ❓ an agent put to them in a chat (`question`) or a
    Confirm card of theirs (`tico_ok`), each answered at its message (`conversation_id`, `message_id`), or a bot of
    theirs held by its own spending limit (`notice`, lifted in Usage › Limits). Tico's dot strip lists them. */
export type FlowTaskless = NeedsYouItem & { kind: 'question' | 'tico_ok' | 'notice' };
const TASKLESS = new Set<string>(['question', 'tico_ok', 'notice']);
const isTaskless = (it: NeedsYouItem): it is FlowTaskless => TASKLESS.has(it.kind) && !it.task && !it.task_id;

/** A paused item's agents and the tasks it holds up (backend/views_needs.py), which the generated type leaves out;
    empty for any other kind. */
export const pausedOf = (it: NeedsYouItem): { bots: string[]; task_ids: string[] } => {
  const p = it as { bots?: unknown; task_ids?: unknown };
  const ids = (v: unknown) => (Array.isArray(v) ? v.filter((x): x is string => typeof x === 'string') : []);
  return { bots: ids(p.bots), task_ids: ids(p.task_ids) };
};

export interface Flow {
  /** The tasks and the requests. */
  count: number;
  items: FlowItem[];
  requests?: FlowRequest[];
  /** Every task the Needs you list names, a grouped item's (a paused agent's `task_ids`) each one too. */
  task_ids?: string[];
  /** What each of those tasks waits on: its items, each by its requirement (else its own id). An answer to one leaves
      the task waiting while another names it. */
  waits?: Record<string, string[]>;
  /** Each approval (an OK or a page) that waits on the person, from every row of the list, one per requirement: `items`
      keeps one row per task, the oldest, which may be another ask (the thread cards read this). */
  approvals?: ApprovalItem[];
  /** Each ❓ question or ask an agent put to the person that still waits, with the pipeline of its task when it is on
      one: the Agent bar opens for its page's owner on that page (a pipeline's on that pipeline's page). */
  asks?: { id: string; kind: 'question' | 'ask'; by: string; pipeline: string | null; href: string | null; task: string | null; wait: string }[];
  /** Every row's id (a task row's task, a request's own), in Tico's order (backend/needs_order.py). */
  order?: string[];
  /** Tico is sorting the list: its top rows stay live and the rest wait for the new order. */
  sorting?: boolean;
  /** The server's version of the list as read (needsYouRead): a live `needs` event naming this version changed
      nothing here, so the list is not read again for it (live/patch.ts). */
  version?: string | null;
  /** While `sorting`: when its claim runs out (`useNeedsYouSort` stops showing it and reads the list again then). */
  sortingUntil?: string | null;
  /** Every Needs-you item's id, a task's second ask and a question with no task included. */
  itemIds?: string[];
  /** Every row's place in Tico's saved order (needsRowKey: a task's row once, `task:<id>`), which the page's ask to
      sort names. */
  rowIds?: string[];
  /** The Confirm cards and spending holds that wait on the person (FlowTaskless), in Tico's order. */
  taskless?: FlowTaskless[];
  /** For you's rows in the server's order, item by item (a task's second ask in its own place, not beside its first):
      each request's id and each item on a task (FlowItem `entries`). */
  itemOrder?: string[];
  /** When a snooze, Confirm card or notice in it next ends, on this page's clock (needsYouRead); null when none does. Not
      `wakeAt`: that key marks the count's read for needsYouWithout. */
  nextWake?: number | null;
}

/** The Needs you page's own ask for Tico to sort the list when it is due (`POST /api/v2/needs-you/sort` with the ids it
    shows, backend/needs_order.py), once as the page opens and again when the set of what is on it changes. A sort it
    starts is claimed before it answers, so the list read again then says `sorting`. Its own key, never under ['flow'],
    so no other reader of the list and no refresh asks. */
const needsYouSortQuery = (set: string) => queryOptions({
  queryKey: ['needs-you-sort', set] as const,
  queryFn: async ({ signal }) => {
    const r = await operation('POST /api/v2/needs-you/sort', { body: { ids: set ? set.split(',') : [] } }, { signal });
    if (r.sorting) void queryClient.invalidateQueries({ queryKey: flowQuery.queryKey });
    return r;
  },
  staleTime: Infinity,
  gcTime: 0,
});

/** Whether Tico is sorting the list: only while the list's newest read says so and its claim has not run out
    (`sortingUntil`). One timer at that moment shows the list live again and reads it again: a sort whose server went
    away ends there, with no `needs` event to say so, whether or not that read comes back. */
export function useNeedsYouSort(flow: Flow | undefined): boolean {
  const set = flow ? [...(flow.rowIds ?? flow.itemIds ?? flow.order ?? [])].sort().join(',') : '';
  useQuery({ ...needsYouSortQuery(set), enabled: set.includes(',') }); // one item has one order: nothing to ask
  const [over, end] = useState<string | null>(null);
  const until = flow?.sorting ? flow.sortingUntil ?? null : null;
  useEffect(() => {
    if (!until) return;
    const timer = setTimeout(() => {
      end(until);
      void queryClient.invalidateQueries({ queryKey: flowQuery.queryKey });
    }, Math.max(0, Date.parse(until) - Date.now()));
    return () => clearTimeout(timer);
  }, [until]);
  return !!until && over !== until;
}

/** A stage's list read by priority (`GET /api/v2/tasks?stage=<id>&sort=priority`, backend/stage_order.py): its key's
    params hold `stage` and `sort: 'priority'`, which this prefix matches, so a sort that lands (a `setup` event, area
    `stage_order`, live/patch.ts) or starts reads it again. */
export const stagePriorityKey = (stage: string) => keys.tasks.list({ stage, sort: 'priority' });

/** The stage shown beside an open task, by priority, under the list's filters: whole in one answer (no next page, no
    More; `truncated` past 500), under `stagePriorityKey`. A live insert or move into it reads it again (live/patch.ts),
    never spliced into the order. */
export const stagePriorityQuery = (pipeline: string, stage: string, f: Filters) => {
  // the pipeline's read has the counts; `per_stage_limit` is a whole-board read the server refuses with a priority sort
  const { per_stage_limit: _psl, counts: _c, ...board } = listParams(pipeline, f);
  const params: TaskListParams = { ...board, stage, sort: 'priority' };
  return queryOptions({
    queryKey: keys.tasks.list(params),
    queryFn: ({ signal }): Promise<TaskPage & { sorting?: boolean; sorting_until?: string | null }> => operation('GET /api/v2/tasks', { query: params }, { signal }),
  });
};

/** The list's ask for Tico to sort the stage when it is due (`POST /api/v2/stages/{id}/sort` with the ids it shows),
    once as it opens and again when the set of what it shows changes. Its own key, so no other read asks. */
const stageSortQuery = (stage: string, set: string) => queryOptions({
  queryKey: ['stage-sort', stage, set] as const,
  queryFn: async ({ signal }) => {
    const r = await operation('POST /api/v2/stages/{stage_id}/sort', { path: { stage_id: stage }, body: { ids: set ? set.split(',') : [] } }, { signal });
    if (r.sorting) void queryClient.invalidateQueries({ queryKey: stagePriorityKey(stage) });
    return r;
  },
  staleTime: Infinity,
  gcTime: 0,
});

/** For a stage list shown by priority (`stage` null when it is not): asks for the sort, and whether Tico is sorting it
    now, from the list's newest read (`sorting`, `sorting_until`). One timer at `sorting_until` shows it live again and
    reads it again, so a sort whose server went away ends there. */
export function useStageSort(stage: string | null, page: { tasks: { id: string }[]; sorting?: boolean; sorting_until?: string | null } | undefined): boolean {
  const set = stage && page ? page.tasks.map((t) => t.id).filter((id) => !id.startsWith('tmp:')).sort().join(',') : '';
  useQuery({ ...stageSortQuery(stage ?? '', set), enabled: !!stage && set.includes(',') }); // one task has one order
  const [over, end] = useState<string | null>(null);
  const until = stage && page?.sorting ? page.sorting_until ?? null : null;
  useEffect(() => {
    if (!until || !stage) return;
    const timer = setTimeout(() => {
      end(until);
      void queryClient.invalidateQueries({ queryKey: stagePriorityKey(stage) });
    }, Math.max(0, Date.parse(until) - Date.now()));
    return () => clearTimeout(timer);
  }, [until, stage]);
  return !!until && over !== until;
}

/** Whether the person may snooze this For you row for themselves (POST /api/v2/needs-you/snooze): the server's
    `snoozable`, and from a server that does not say it, an ask or a ❓ (the kinds it snoozes). */
export const snoozableOf = (it: NeedsYouItem): boolean => (it as { snoozable?: boolean }).snoozable ?? (it.kind === 'ask' || it.kind === 'question');

/** A ❓ item as its task's row carries it. */
const questionOf = (it: NeedsYouItem): FlowQuestion => ({
  id: it.id,
  line: it.line,
  ...(it.detail && { detail: it.detail }),
  choices: it.choices ?? [],
  by: it.from_id ?? null,
});

/** One Needs-you item as its task's row keeps it (FlowItem `entries`). */
const entryOf = (it: NeedsYouItem, t: NonNullable<NeedsYouItem['task']>, wait: string): FlowEntry => {
  // Paid shots to reconcile (backend/paid_renders.py): no ask to show, so the row says so beside the task's title.
  const about = it.requirement_id?.startsWith('paid_render:') ? `${it.line} · ${t.title}` : it.about;
  return { id: it.id, wait, line: it.line, ...(about && { about }), ...(it.kind === 'question' && { question: questionOf(it) }), snoozable: snoozableOf(it) };
};

/** One Needs-you row on a task, as Flow lists it. */
const flowItemOf = (it: NeedsYouItem, t: NonNullable<NeedsYouItem['task']>, wait: string): FlowItem => ({
  id: t.id,
  number: t.number,
  title: t.title,
  pipeline_id: t.pipeline_id,
  stage_id: t.stage_id,
  owner_id: t.owner_id,
  late: !!t.late,
  stuck: !!t.stuck,
  since: it.since ?? t.stage_since ?? new Date().toISOString(),
  blocks: t.blocks,
  entity_id: t.entity_id,
  reason: it.line || t.turn?.line,
  ...(it.ask && { ask: { kind: it.ask.kind, by: it.ask.asked_by ?? null, shows: it.ask.shows ?? [], line: it.line, requirement: it.ask.requirement_id } }),
  ...(it.about && { about: it.about }),
  ...(it.kind === 'question' && { questions: [questionOf(it)] }),
  // Paid shots to reconcile (backend/paid_renders.py): no ask to show, so the row says so beside the task's title.
  ...(it.requirement_id?.startsWith('paid_render:') && { about: `${it.line} · ${t.title}` }),
  entries: [entryOf(it, t, wait)],
});

/** Every task that waits on the person, across pipelines (GET /api/v2/needs-you). Asks without a task stay in chats. */
export const flowQuery = queryOptions({
  queryKey: ['flow'] as const,
  // The Flow loader still needs this result if the shell unsubscribes.
  queryFn: async (): Promise<Flow> => {
    // One row a task, where its first item is in Tico's order; an ask that says what it is about (`about`) names the row.
    const seen = new Map<string, number>();
    const named = new Set<string>();
    const waits: Record<string, string[]> = {};
    const items: FlowItem[] = [];
    const approvals = new Map<string, ApprovalItem>();
    const requests: FlowRequest[] = [];
    const taskless: FlowTaskless[] = [];
    const asks: NonNullable<Flow['asks']> = [];
    const order: string[] = [];
    const itemOrder: string[] = [];
    const { items: needs, sorting, sortingUntil, nextWake, version } = await needsYouRead();
    for (const it of needs) {
      // whose it is, as the server's needs_actor reads it (backend/views.py): a ❓'s agent; an ask's asker, else, for an OK
      // the stage asks for, the task's owner, then who asked for the task, whichever is an agent
      const task = it.task as (typeof it.task & { requester_id?: string | null }) | undefined;
      const by = it.kind === 'question' ? it.from_id : it.kind === 'ask' ? [it.ask?.asked_by, task?.owner_id, task?.requester_id].find((a) => !!a?.startsWith('bot:')) : null;
      // where it waits (its chat, or its task), which the Agent bar links: a ❓ may wait in a Home or a task's chat
      const href = it.href ?? (it.conversation_id ? `/threads/${encodeURIComponent(it.conversation_id)}` : it.task?.id ? `/task/${encodeURIComponent(it.task.id)}` : null);
      // its task and what it waits on there (as `waits` names it): an answer takes it out of the bar (needsYouWithout)
      const on = it.task?.id ?? it.task_id ?? null;
      const wait = it.ask?.requirement_id ?? it.requirement_id ?? it.id;
      if (by?.startsWith('bot:')) asks.push({ id: it.id, kind: it.kind === 'question' ? 'question' : 'ask', by, pipeline: it.task?.pipeline_id ?? null, href, task: on, wait });
      // a paused item names its tasks in task_ids (backend/views.py), which the generated type leaves out
      for (const id of new Set([it.task_id, it.task?.id, ...pausedOf(it).task_ids])) {
        if (!id) continue;
        named.add(id);
        (waits[id] ??= []).push(wait);
      }
      if (isTaskless(it)) {
        taskless.push(it);
        continue;
      }
      // a request is a row of its own, answered in its sheet; a paused agent's tasks still carry its Dot (named above)
      if (isRequest(it)) {
        requests.push(it);
        order.push(it.id);
        itemOrder.push(it.id);
        continue;
      }
      const t = it.task;
      if (!t) continue;
      itemOrder.push(it.id);
      // One approval per requirement: two OKs on one task, emails or not, are two approvals. An entry names its own.
      const rid = it.ask?.requirement_id;
      if ((it.ask?.kind === 'ok' || it.ask?.kind === 'page') && rid && !approvals.has(`${t.id}:${rid}`)) {
        const item = flowItemOf(it, t, wait);
        if (item.ask) approvals.set(`${t.id}:${rid}`, { ...item, ask: { ...item.ask, requirement: rid } });
      }
      const at = seen.get(t.id);
      if (at !== undefined) {
        let row = items[at];
        if (!row) continue;
        row = { ...row, entries: [...(row.entries ?? []), entryOf(it, t, wait)] };
        // a ❓ shows on its task's row whatever item the row stands for (an email's OK ordered first, another ❓)
        if (it.kind === 'question') row = { ...row, questions: [...(row.questions ?? []), questionOf(it)] };
        if (it.requirement_id?.startsWith('paid_render:')) row = { ...row, about: `${it.line} · ${row.about || row.title}` };
        else if (!row.about && it.about) row = { ...row, about: it.about };
        items[at] = row;
        continue;
      }
      seen.set(t.id, items.length);
      items.push(flowItemOf(it, t, wait));
      order.push(t.id);
    }
    return { count: items.length + requests.length, items, requests, task_ids: [...named], waits, approvals: [...approvals.values()], asks, order, sorting, sortingUntil, version, itemIds: needs.map((it) => it.id), rowIds: [...new Set(needs.map(needsRowKey))], itemOrder, nextWake, ...(taskless.length ? { taskless } : {}) };
  },
});

/* ---------------------------------------------------------------- tags */

export const tagsQuery = queryOptions({
  queryKey: ['tags'] as const,
  queryFn: async ({ signal }): Promise<Tag[]> =>
    (await operation('GET /api/v2/tags', { query: { is_template: false } }, { signal })).tags.filter((t) => !t.is_template),
});

export const tagQuery = (tag: string) =>
  queryOptions({
    queryKey: ['tags', tag] as const,
    queryFn: ({ signal }) => operation('GET /api/v2/tags/{tag_id}', { path: { tag_id: tag } }, { signal }),
  });

/* ---------------------------------------------------------------- Roadmap: who asked for a task */

// Who asked for a task has no live topic: read again after the person's own writes and on reconnect.
quietRoot('requesters');

/** Who asked: a teammate (`actor`) or someone outside the team; `important` is 1 for an important requester. */
export type Requester = TaskRequester;
/** One page, oldest first; `next_offset` goes back as offset and is null on the last page. */
export type RequesterList = TaskRequesterList;

/* The answer also carries a removal token, for a person outside the team who asked on a public page. A teammate
   removes with Remove, so the token is never read here: it is not kept, shown or handed on. */
type RequesterAdded = Pick<TaskRequesterAdded, 'id'>;

/** The server's most per page (backend/roadmaps.py). */
export const REQUESTERS_PAGE = 100;

const requestersKey = (task: string) => ['requesters', task] as const;

/** GET /api/v2/tasks/{tid}/requesters: oldest first, a page at a time, following `next_offset` (backend/roadmaps.py). */
export const requestersQuery = (task: string) =>
  infiniteQueryOptions({
    queryKey: requestersKey(task),
    queryFn: ({ pageParam, signal }) =>
      operation('GET /api/v2/tasks/{tid}/requesters', { path: { tid: task }, query: { limit: REQUESTERS_PAGE, offset: pageParam || undefined } }, { signal }),
    initialPageParam: 0,
    getNextPageParam: (last) => last.next_offset ?? undefined,
  });

type RequesterPages = InfiniteData<RequesterList, number>;

const blank: Omit<Requester, 'id' | 'created_at'> = {
  kind: 'external',
  actor: null,
  name: '',
  email: '',
  phone: '',
  other: '',
  organization: '',
  note: '',
  source: 'manual',
  important: 0,
};

const asRow = (input: RequesterInput, base: Omit<Requester, 'id' | 'created_at'>) => ({
  ...base,
  ...Object.fromEntries(Object.entries(input).filter(([k, v]) => v !== undefined && k !== 'important' && k !== 'actor')),
  ...(input.actor !== undefined && { actor: input.actor ?? null, kind: input.actor ? ('teammate' as const) : ('external' as const) }),
  ...(input.important !== undefined && { important: input.important ? (1 as const) : (0 as const) }),
});

/** `change` each loaded page's rows; `page` is its place and `last` whether it is the last page read. */
const withRows = (cur: RequesterPages | undefined, change: (rows: Requester[], page: number, last: boolean) => Requester[]) =>
  cur && { ...cur, pages: cur.pages.map((p, i) => ({ ...p, requesters: change(p.requesters, i, i === cur.pages.length - 1) })) };

/** Add who asked for a task: the row shows at once, and is taken back if refused. */
export async function addRequester(task: string, input: RequesterInput): Promise<void> {
  const tmp = `tmp:${newId()}`;
  const row: Requester = { ...asRow(input, blank), id: tmp, created_at: new Date().toISOString() };
  await write<RequesterAdded>({
    key: requestersKey(task),
    // a new requester is the newest: it goes at the end of the last page read
    optimistic: (cur: RequesterPages | undefined) => withRows(cur, (rows, _page, last) => (last ? [...rows, row] : rows)),
    send: (idempotencyKey): Promise<RequesterAdded> => operation('POST /api/v2/tasks/{tid}/requesters', { path: { tid: task }, body: input }, { idempotencyKey }),
    settle: (cur: RequesterPages | undefined, answer) =>
      withRows(cur, (rows) => (answer.id ? rows.map((r) => (r.id === tmp ? { ...r, id: answer.id as string } : r)) : rows.filter((r) => r.id !== tmp))),
    revert: (cur: RequesterPages | undefined) => withRows(cur, (rows) => rows.filter((r) => r.id !== tmp)),
  });
}

/** Change a requester's details (not who they are): shown at once, taken back if refused. */
export async function updateRequester(task: string, id: string, input: Omit<RequesterInput, 'actor'>): Promise<void> {
  let before: Requester | undefined;
  await write<unknown>({
    key: requestersKey(task),
    optimistic: (cur: RequesterPages | undefined) =>
      withRows(cur, (rows) =>
        rows.map((r) => {
          if (r.id !== id) return r;
          before = r;
          return { ...asRow(input, r), id: r.id, created_at: r.created_at };
        }),
      ),
    send: (idempotencyKey) =>
      operation('POST /api/v2/tasks/{tid}/requesters/{rid}', { path: { tid: task, rid: id }, body: input }, { idempotencyKey }),
    revert: (cur: RequesterPages | undefined) => withRows(cur, (rows) => rows.map((r) => (r.id === id && before ? before : r))),
  });
}

/** Remove a requester: gone once the server has taken it. */
export async function removeRequester(task: string, id: string): Promise<void> {
  let from = -1;
  let at = -1;
  let gone: Requester | undefined;
  const there = (cur: RequesterPages | undefined) => !!cur?.pages.some((p) => p.requesters.some((r) => r.id === id));
  await write<unknown>({
    key: requestersKey(task),
    wait: true,
    optimistic: (cur: RequesterPages | undefined) =>
      withRows(cur, (rows, page) => {
        const i = rows.findIndex((r) => r.id === id);
        if (i < 0) return rows;
        [from, at, gone] = [page, i, rows[i]];
        return rows.toSpliced(i, 1);
      }),
    send: (idempotencyKey) =>
      operation('POST /api/v2/tasks/{tid}/requesters/{rid}/delete', { path: { tid: task, rid: id }, body: {} }, { idempotencyKey }),
    revert: (cur: RequesterPages | undefined) =>
      gone && !there(cur) ? withRows(cur, (rows, page) => (page === from && gone ? rows.toSpliced(at, 0, gone) : rows)) : cur,
  });
}

/* ---------------------------------------------------------------- tags: making and changing them (ui/app/tags.ts) */

const tagsAgain = () => void queryClient.invalidateQueries({ queryKey: ['tags'] });

/** A key as the old form made it from a name: lowercase words joined by hyphens, cut at 40 (hubdb cuts there). */
export const tagKeyOf = (name: string) =>
  name
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '')
    .slice(0, 40)
    .replace(/-+$/, '');

/** A new tag (POST /api/v2/tags). */
export async function createTag(body: TagCreate): Promise<Tag> {
  const { tag } = await operation('POST /api/v2/tags', { body });
  tagsAgain();
  return tag;
}

/** A tag's name, notes or metadata, against the version on screen (409 when someone changed it): shown at once. */
export async function saveTag(id: string, fields: Omit<TagUpdate, 'version' | 'owner' | 'bot_writers'>): Promise<Tag> {
  const cur = queryClient.getQueryData(tagQuery(id).queryKey);
  const version = cur?.tag.version ?? (await queryClient.fetchQuery(tagQuery(id))).tag.version;
  const patch = Object.fromEntries(Object.entries(fields).filter(([, v]) => v !== undefined && v !== null));
  const { tag } = await write<TagResult>({
    key: tagQuery(id).queryKey,
    optimistic: (d: TagDetail | undefined) => d && { ...d, tag: { ...d.tag, ...patch } },
    send: (idempotencyKey) => operation('POST /api/v2/tags/{tag_id}', { path: { tag_id: id }, body: { version, ...patch } }, { idempotencyKey }),
    settle: (d: TagDetail | undefined, answer) => d && { ...d, tag: answer.tag },
  });
  void queryClient.invalidateQueries({ queryKey: tagsQuery.queryKey, exact: true });
  return tag;
}

/** The next 500 of a tag's tasks (`offset`), added under the ones read. */
export async function moreTagTasks(id: string): Promise<void> {
  const cur = queryClient.getQueryData(tagQuery(id).queryKey);
  if (cur?.next_offset == null) return;
  const next = await operation('GET /api/v2/tags/{tag_id}', { path: { tag_id: id }, query: { offset: cur.next_offset } });
  queryClient.setQueryData(tagQuery(id).queryKey, (d: TagDetail | undefined) => {
    if (!d) return d;
    const seen = new Set(d.tasks.map((t) => t.id));
    return { ...d, tasks: [...d.tasks, ...next.tasks.filter((t) => !seen.has(t.id))], next_offset: next.next_offset };
  });
}

/** A task filed with this tag on it (POST /api/v2/tasks `labels`): it shows on the tag's page at once. */
export async function createTaggedTask(id: string, key: string, input: NewTask, idempotencyKey?: string): Promise<TaskItem> {
  const tmp = `tmp:${newId()}`;
  const first = queryClient.getQueryData<Pipeline[]>(pipelinesQuery.queryKey)?.find((p) => p.id === input.pipeline)?.stages[0];
  const now = new Date().toISOString();
  const row = {
    id: tmp,
    number: null,
    title: input.title,
    status: 'open',
    pipeline_id: input.pipeline,
    stage_id: first?.id ?? null,
    owner_id: input.owner ?? null,
    labels: [key],
    late: null,
    turn: null,
    updated_at: now,
    version: 0,
  } as unknown as Task;
  const { task } = await write<{ task: TaskItem }>({
    key: tagQuery(id).queryKey,
    idempotencyKey,
    optimistic: (d: TagDetail | undefined) => d && { ...d, tasks: [row, ...d.tasks] },
    send: async (sendKey) =>
      filed(
        await operation(
          'POST /api/v2/tasks',
          {
            body: {
              title: input.title,
              pipeline: input.pipeline,
              labels: [key],
              ...(input.owner ? { owner: input.owner } : {}),
              ...(input.message ? { message: input.message } : {}),
            },
          },
          { idempotencyKey: sendKey },
        ),
      ),
    settle: (d: TagDetail | undefined, answer) => d && { ...d, tasks: d.tasks.map((t) => (t.id === tmp ? (answer.task as unknown as Task) : t)) },
  });
  return task;
}
