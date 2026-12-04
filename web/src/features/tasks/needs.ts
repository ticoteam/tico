import { useQuery, type QueryKey } from '@tanstack/react-query';
import { useEffect, useMemo, useState, useSyncExternalStore } from 'react';
import { queryClient } from '@/data';
import { hearPlaces, heldRow, holdRow, keepTop, keptOrder, type ListRow } from '@/lib';
import { flowCountQuery, flowCountStatusQuery, flowQuery, snoozableOf, useFlowListLive, type Flow, type FlowEntry, type FlowItem, type FlowRequest } from './queries';

/* One dot, one meaning: a task waits on the person when Needs you names it (GET /api/v2/needs-you), never by its turn
   alone. Every place that marks a task with the Dot reads this one set: a board's cards and column counts, a pipeline's
   list, the list beside an open task, Roadmap, Tags, a task's own status line, a teammate's tasks, the Company floor's
   stage and the status dots in a chat's head. The menu's count is For you's own rows, one per item (useForYouCount). */

/** Every task Needs you names: each row's task, and each task a grouped row names (a paused agent's `task_ids`). An
    array, so a read that names the same tasks keeps the same one (the query's structural sharing) and nothing redraws. */
export const needsYouIds = (flow: Pick<Flow, 'items' | 'task_ids'>): string[] => flow.task_ids ?? flow.items.map((i) => i.id);

/** The same, as a set. */
export const needsYouTasks = (flow: Pick<Flow, 'items' | 'task_ids'>): ReadonlySet<string> => new Set(needsYouIds(flow));

const asSet = (ids: readonly string[] | undefined) => (ids ? new Set(ids) : undefined);

/** Each change to Needs you's list in the cache (an invalidation too, which no observer's result says). */
const hearFlowList = (on: () => void) =>
  queryClient.getQueryCache().subscribe((e) => {
    if (e.query.queryKey.length === 1 && e.query.queryKey[0] === flowQuery.queryKey[0]) on();
  });
const flowListInvalidated = () => !!queryClient.getQueryState(flowQuery.queryKey)?.isInvalidated;

const countedIds = (d: { taskIds?: string[] }) => d.taskIds;

/** Needs you's tasks: from the list while something on screen keeps it read, or while it is current (read no earlier
    than the count and not marked for a read again), as useForYouCount takes its count; else from the count's own read
    (`task_ids`), which `read` reads when nothing keeps the list read. The whole list is read only where its rows are
    drawn, never for a Dot. */
function useNeedsYouIds(read: boolean): readonly string[] | undefined {
  const live = useFlowListLive();
  const counted = useQuery({ ...flowCountStatusQuery, enabled: read && !live, select: countedIds });
  const listed = useQuery({ ...flowQuery, enabled: false, select: needsYouIds });
  const invalidated = useSyncExternalStore(hearFlowList, flowListInvalidated);
  const current =
    listed.data !== undefined && (live || counted.data === undefined || (!invalidated && listed.dataUpdatedAt >= counted.dataUpdatedAt));
  return current ? listed.data : counted.data;
}

/** The tasks waiting on the signed-in person; undefined until Needs you or its count is read (no Dot until then).
    Reads the count when nothing keeps the list read. */
export function useNeedsYou(): ReadonlySet<string> | undefined {
  const ids = useNeedsYouIds(true);
  return useMemo(() => asSet(ids), [ids]);
}

/** The same, from what is already read only (never a read of its own, so a task's page costs nothing more); undefined
    until the app has read Needs you or its count (the menu reads the count on every page), and so no Dot rather than
    the turn's. */
export function useNeedsYouRead(): ReadonlySet<string> | undefined {
  const ids = useNeedsYouIds(false);
  return useMemo(() => asSet(ids), [ids]);
}

/** Whether a task waits on the person: Needs you names it. */
export const waitsOnMe = (t: { id: string }, needs: ReadonlySet<string> | undefined): boolean => !!needs?.has(t.id);

/** A board's shown order for one stage: what waits on the person leads it, each part in the stage's own order. The
    board's columns and the list beside a task opened from it (in Board order) both draw it, so they match. */
export const yoursFirst = <T extends { id: string }>(list: readonly T[], needs: ReadonlySet<string> | undefined): T[] => [
  ...list.filter((t) => waitsOnMe(t, needs)),
  ...list.filter((t) => !waitsOnMe(t, needs)),
];

/** One row of For you: a request's card, or a task with every item that waits on the person there (`entries`, in
    order; `entry` the first, which places the row). `key` is that first item's own id; `id` is the row's place in
    Tico's order (the request's id, the task's). */
export type ForYouRow =
  | { key: string; id: string; request: FlowRequest; task?: undefined; entry?: undefined; entries?: undefined }
  | { key: string; id: string; task: FlowItem; entry: FlowEntry; entries: FlowEntry[]; request?: undefined };

/** A row's React key: a request's own, a task's row by its task (`task:<id>`), so answering or snoozing the item that
    leads it never draws the row anew (an answer typed in its ❓ card stays). Each item keeps its own id for its
    actions (`entry.id`). */
export const rowKeyOf = (row: ForYouRow): string => (row.task ? `task:${row.task.id}` : row.key);

/** A task row read before its entries were kept stands for one item: the one its line names. */
const entriesOf = (t: FlowItem): FlowEntry[] => t.entries ?? [{ id: t.id, wait: t.id, line: t.reason ?? '', ...(t.about && { about: t.about }), ...(t.questions?.[0] && { question: t.questions[0] }) }];

/** Needs you's rows in Tico's order (the server's `order`; requests first, then tasks, from a read that has none). */
const latestOf = (flow: Pick<Flow, 'items' | 'requests' | 'order'>): string[] =>
  flow.order ?? [...(flow.requests ?? []), ...flow.items].map((it) => it.id);

type ForYouRead = Pick<Flow, 'items' | 'requests' | 'order' | 'itemOrder'>;

/** Every For you row by its key: each request, and each item on each task. */
function rowsByKey(flow: ForYouRead): Map<string, ForYouRow> {
  const rows = new Map<string, ForYouRow>();
  for (const request of flow.requests ?? []) rows.set(request.id, { key: request.id, id: request.id, request });
  for (const task of flow.items) for (const entry of entriesOf(task)) rows.set(entry.id, { key: entry.id, id: task.id, task, entry, entries: [entry] });
  return rows;
}

/** For you's keys in the server's order, item by item (`itemOrder`: a task's second ask in its own place, after
    whatever came between); a row the read does not place (a read kept without it) after them, in Tico's task order. */
export function forYouKeys(flow: ForYouRead): string[] {
  const rows = rowsByKey(flow);
  const listed = (flow.itemOrder ?? []).filter((key) => rows.has(key));
  const seen = new Set(listed);
  const byPlace = new Map<string, string[]>();
  for (const row of rows.values()) if (!seen.has(row.key)) byPlace.set(row.id, [...(byPlace.get(row.id) ?? []), row.key]);
  return [...listed, ...latestOf(flow).flatMap((id) => byPlace.get(id) ?? [])];
}

/** The person may snooze this For you row for themselves (an ask or ❓, or a row the server says may be). A task's
    row is snoozed item by item (`entry`: the one its swipe or button is on). */
export const snoozableRow = (row: ForYouRow): boolean => (row.request ? snoozableOf(row.request) : row.entry.snoozable === true);

/** For you's rows in `keys` (forYouKeys, or the order drawn, useForYouDrawn): a request is one row, a task one row,
    at its first item's place, with each item that waits on the person there in `entries`, each answered and snoozed
    on its own (as the server lists one row per task, backend/views_needs.py group_tasks). `pipeline` keeps the tasks
    on that one. Every For you count is this list's length, so a count never disagrees with the rows it stands for. */
export function forYouRows(flow: ForYouRead, keys: readonly string[] = forYouKeys(flow), pipeline?: string): ForYouRow[] {
  const rows = rowsByKey(flow);
  const out: ForYouRow[] = [];
  const byTask = new Map<string, number>();
  for (const key of keys) {
    const row = rows.get(key);
    if (!row || (pipeline !== undefined && row.task?.pipeline_id !== pipeline)) continue;
    if (!row.task) {
      out.push(row);
      continue;
    }
    const at = byTask.get(row.task.id);
    const first = at === undefined ? undefined : out[at];
    if (first?.task) {
      out[at!] = { ...first, entries: [...first.entries, row.entry] };
      continue;
    }
    byTask.set(row.task.id, out.length);
    out.push(row);
  }
  return out;
}

/** Each item For you's rows stand for, one by one: a request, and each item on a task as a row of its own (`entry`).
    The Agent bar lists each. */
export const forYouItems = (rows: readonly ForYouRow[]): ForYouRow[] =>
  rows.flatMap<ForYouRow>((row) => (row.task ? row.entries.map((entry) => ({ ...row, key: entry.id, entry, entries: [entry] })) : [row]));

/** How many rows For you draws, on one pipeline when `pipeline` is named. */
export const forYouCount = (flow: ForYouRead, pipeline?: string): number => forYouRows(flow, undefined, pipeline).length;

/** What waits on the person, counted as For you draws it (one row per item): from the list while something on screen
    keeps it read (useFlowListLive: Tico's ask strip does on every page), with no count read of its own; else from the
    list while it is current (read no earlier than the count and not marked for a read again, as where it is drawn), so
    the two never differ; else the server's count of its items (`count=true`, read again at a snooze's end). A list
    kept from a page left behind goes stale without being read again, and never stands over a newer count. The menu's
    Tasks row, the company mark's Dot and the desktop's badge read it. */
export function useForYouCount(enabled = true): number | undefined {
  const live = useFlowListLive();
  const server = useQuery({ ...flowCountQuery, enabled: enabled && !live });
  const listed = useQuery({ ...flowQuery, enabled: false, select: (flow) => forYouCount(flow) });
  const invalidated = useSyncExternalStore(hearFlowList, flowListInvalidated);
  // a live list marked for a read again is being read: its rows stand until the answer, as where it is drawn
  const current = listed.data !== undefined && (live || (!invalidated && listed.dataUpdatedAt >= server.dataUpdatedAt));
  return current ? listed.data : server.data;
}

/** For you's keys in the order drawn: the server's, item by item (forYouKeys), with the rows down to the one the
    person is on kept where they were, as Needs you's task order keeps them (useNeedsYouDrawn). The person is on a
    place, a request or a task, and so on its last row drawn. */
export function useForYouDrawn(flow: ForYouRead): string[] {
  const held = useSyncExternalStore(hearPlaces, heldRow);
  const [drawn, setDrawn] = useState<{ from: ForYouRead | null; held: string | null; order: string[]; latest: string[] }>({ from: null, held: null, order: [], latest: [] });
  if (drawn.from === flow && drawn.held === held) return drawn.order;
  const rows = rowsByKey(flow);
  const heldKey = held ? (drawn.order.findLast((key) => rows.get(key)?.id === held) ?? null) : null;
  const latest = drawn.from === flow ? drawn.latest : forYouKeys(flow);
  const order = heldKey ? keepTop(drawn.order, latest, heldKey) : latest;
  setDrawn({ from: flow, held, order, latest });
  return order;
}

/** Needs you's rows (requests and tasks, by id) in the order drawn: Tico's, with the rows down to the one the person is
    on kept where they were (a sort that lands meanwhile moves only the rows below it). The same order wherever it is
    drawn (Tasks, beside a task) or read for the row below an answer (the shell's NeedsYouOrder). */
export function useNeedsYouDrawn(flow: Pick<Flow, 'items' | 'requests' | 'order'> | undefined): string[] {
  const held = useSyncExternalStore(hearPlaces, heldRow);
  const order = flow ? keptOrder(flow, () => latestOf(flow), held) : NONE;
  // the row the person was on left the list: on none now
  const gone = !!flow && !!held && !order.includes(held);
  useEffect(() => {
    if (gone) holdRow(null);
  }, [gone]);
  return order;
}
const NONE: string[] = [];

/** Needs you's task rows in `order` (useNeedsYouDrawn; Tico's own without it), each with its number as its address
    names it and its pipeline: the order an answer goes on down, wherever the list is drawn or not (a phone, a tucked
    list, a row past the cap). A request has no task to open: the row below a task is the next task drawn. */
export const needsYouRows = (flow: Pick<Flow, 'items' | 'requests' | 'order'>, order: readonly string[] = latestOf(flow)): ListRow[] => {
  const byId = new Map(flow.items.map((it) => [it.id, it] as const));
  return order.flatMap((id) => {
    const it = byId.get(id);
    return it ? [{ id: it.id, n: String(it.number ?? it.id) }] : [];
  });
};

/** What else Needs you, as read now, has the person do on `task` once `wait` is answered (null: all of it, as a
    review decided or an agent released): the other items it names the task by. Read as the person acts, so what the
    open task does after the answer (stay, or go on) never turns on a read that lands meanwhile (TaskPage). */
export const needsYouLeft = (task: string, wait: string | null, read: Pick<Flow, 'waits'> | undefined = queryClient.getQueryData(flowQuery.queryKey)): string[] =>
  wait === null ? [] : (read?.waits?.[task]?.filter((r) => r !== wait) ?? []);

/** Whether a read kept under ['flow'] is Needs you's own: its list (rows and a count), or the menu's count
    (`wakeAt`); not the snoozed asks or a row's origin. */
export const isNeedsYouRead = (cur: unknown): boolean => {
  if (!cur || typeof cur !== 'object') return false;
  const f = cur as { items?: unknown; count?: unknown };
  return 'wakeAt' in cur || (Array.isArray(f.items) && typeof f.count === 'number');
};

/** Needs you with `wait` on `task` answered (null: all of it), as a change to each Needs you read (isNeedsYouRead):
    one answered of several leaves the task's row, showing what still waits on it (the next approval, the next ❓); its
    last takes the row, its approvals, its Dot (`task_ids`), its place (`order`) and what it waits on. The menu's count
    is then the list's own count, when the list is read (so a count a live read already brought down never falls
    twice), else one less. The one change an answer, a hold decided and a release make, so the row and the Dot go
    everywhere at once. `read`: the list as read before the answer. */
export function needsYouWithout(task: string, wait: string | null, read: Flow | undefined = queryClient.getQueryData(flowQuery.queryKey)): (cur: unknown) => unknown {
  const left = needsYouLeft(task, wait, read);
  const leaves = !left.length;
  // a task only a grouped row names (a paused agent's) is no row of its own: no count falls
  const row = read?.items.some((w) => w.id === task) ?? true;
  const apply = (f: Flow): Flow => {
    const approvals = f.approvals?.filter((a) => !(a.id === task && (wait === null || a.ask.requirement === wait)));
    // the Agent bar's line to it goes with it
    const asks = f.asks?.filter((a) => !(a.task === task && (wait === null || a.wait === wait)));
    if (!leaves) {
      const next = approvals?.find((a) => a.id === task);
      const items = f.items.map((w) => {
        if (w.id !== task) return w;
        const asked = w.questions?.find((q) => q.id === wait);
        // the row stood for that approval: it shows the next one, else what else waits there
        const base = w.ask?.requirement === wait ? (next ?? { ...w, ask: undefined, about: undefined }) : w;
        // an answered ❓ goes from the row, so its card shows the next one, and its line no longer names the row; the
        // answered item's own For you row goes with it
        return {
          ...base,
          questions: w.questions?.filter((q) => q.id !== wait),
          ...(w.entries && { entries: w.entries.filter((e) => e.wait !== wait) }),
          ...(asked && base.reason === asked.line && { reason: undefined }),
        };
      });
      return { ...f, items, ...(approvals && { approvals }), ...(asks && { asks }), ...(f.waits && { waits: { ...f.waits, [task]: left } }) };
    }
    const items = f.items.filter((w) => w.id !== task);
    const waits = f.waits && Object.fromEntries(Object.entries(f.waits).filter(([t]) => t !== task));
    return {
      ...f,
      items,
      // Needs you's requests (access, key, key-drop) count too: they still wait
      count: items.length + (f.requests?.length ?? 0),
      ...(f.task_ids && { task_ids: f.task_ids.filter((t) => t !== task) }),
      ...(f.order && { order: f.order.filter((t) => t !== task) }),
      ...(waits && { waits }),
      ...(approvals && { approvals }),
      ...(asks && { asks }),
    };
  };
  return (cur) => {
    if (!isNeedsYouRead(cur)) return cur;
    if ('wakeAt' in (cur as object)) {
      // the menu's count is one per item (useForYouCount): the list's own once it is read, so a count a live read
      // already brought down never falls twice; else one less, for the item answered. Its Dot (`taskIds`) leaves the
      // task with its last item.
      const c = cur as { count?: unknown; taskIds?: string[] };
      const dot = leaves && c.taskIds?.includes(task) ? { taskIds: c.taskIds.filter((t) => t !== task) } : null;
      if (typeof c.count === 'number' && read) return { ...c, ...dot, count: forYouCount(apply(read)) };
      if (typeof c.count === 'number' && row) return { ...c, ...dot, count: Math.max(0, c.count - 1) };
      return dot ? { ...c, ...dot } : cur;
    }
    return apply(cur as Flow);
  };
}

/** Needs you's two reads: the list, and the menu's count. */
const READS: readonly QueryKey[] = [flowQuery.queryKey, flowCountQuery.queryKey];

/** Stops what Needs you was reading (the revert is synchronous), so no read begun before lands over what follows. */
const stop = () => READS.forEach((queryKey) => void queryClient.cancelQueries({ queryKey, exact: true }));

/** An answer to `wait` on `task` given (null: all of it): it leaves Needs you's reads now (needsYouWithout). Returns
    the undo for an answer never taken: each read as it was, unless a newer read landed since. */
export function leaveNeedsYou(task: string, wait: string | null = null): () => void {
  stop();
  const change = needsYouWithout(task, wait);
  const was = READS.map((key) => queryClient.getQueryData(key));
  const now = READS.map((key) => queryClient.setQueryData(key, (cur: unknown) => (cur === undefined ? cur : change(cur))));
  return () => READS.forEach((key, i) => queryClient.getQueryData(key) === now[i] && queryClient.setQueryData(key, was[i]));
}

/** A row without a task (a request) gone from For you, the server having taken it (a snooze): out of the list now,
    then Needs you's reads are read again (settleNeedsYou). */
export function settleRequestGone(id: string): void {
  stop();
  queryClient.setQueryData(flowQuery.queryKey, (f: Flow | undefined) => {
    if (!f?.requests?.some((r) => r.id === id)) return f;
    const out = (ids: string[] | undefined) => ids?.filter((x) => x !== id);
    return { ...f, requests: f.requests.filter((r) => r.id !== id), count: Math.max(0, f.count - 1), order: out(f.order), itemOrder: out(f.itemOrder), itemIds: out(f.itemIds), rowIds: out(f.rowIds) };
  });
  settleNeedsYou();
}

/** The answer's reply heard: what was read meanwhile is stopped, what the server took (`gone`) stays out of the list
    (the count already fell once), and each read is read again once (after a refusal too, which brings back what it
    took out). The only reads of Needs you after an answer. */
export function settleNeedsYou(gone?: { task: string; wait: string | null }): void {
  stop();
  if (gone) queryClient.setQueryData(flowQuery.queryKey, (cur) => (cur === undefined ? cur : (needsYouWithout(gone.task, gone.wait)(cur) as Flow)));
  for (const queryKey of READS) void queryClient.invalidateQueries({ queryKey, exact: true, refetchType: gone ? 'active' : 'all' });
}
