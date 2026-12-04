import { api } from '@/api/client';
import type { NeedsYou, NeedsYouItem } from '@/api/schema';
import { queryClient } from './query-client';

/** The most a page holds (backend/views.py NEEDS_PAGE_MAX), and how many pages are read before the rest is left. */
const PAGE = 200;
const PAGES = 50;

/** Each wait a Needs-you row stands for: a task's row lists every wait on it in `children` (backend/views_needs.py
    group_tasks), each without the task, which is the row's; any other row is its one wait. Every id, OK binding and
    ❓ in them is the server's own, so each wait is answered, snoozed and gone by its own id. */
export const needsWaits = (it: NeedsYouItem): NeedsYouItem[] =>
  it.children?.length ? it.children.map((w) => (w.task === undefined && it.task !== undefined ? { ...w, task: it.task } : w)) : [it];

/** The kinds a task's row holds every wait of (backend/views_needs.py GROUPED_KINDS). */
const GROUPED = new Set<NeedsYouItem['kind']>(['ask', 'question', 'task']);

/** An item's place in Tico's saved order (backend/needs_order.py row_key): every wait on one task is that task's row,
    `task:<id>`, so answering the wait that leads it keeps the row's place; any other item is its own id. */
export const needsRowKey = (it: Pick<NeedsYouItem, 'id' | 'kind' | 'task_id'>): string =>
  it.task_id && GROUPED.has(it.kind) ? `task:${it.task_id}` : it.id;

/**
 * Every item of the Needs you list (GET /api/v2/needs-you), page after page, each task's waits one by one (needsWaits): a page names the next with `next`. A
 * cursor from a list that moved meanwhile starts again from the top (`restart`), so what was read before it is dropped.
 */
export async function needsYouItems(signal?: AbortSignal): Promise<NeedsYouItem[]> {
  return (await needsYouRead(signal)).items;
}

/** needsYouItems, in Tico's order, with whether Tico is sorting the list in the background (`sorting`, until
    `sortingUntil`): a `needs` event follows with the new order. `nextWake` is when a snooze, Confirm card or notice in
    it next ends, on this page's clock (`performance.now()`), counted from the server's `snooze_refresh_in_ms` so the
    browser's own clock never moves it; null when nothing ends. `version` is the server's version of the list read
    (backend/views_needs.py needs_marks: every item and its place), which a live `needs` event names too. */
export async function needsYouRead(
  signal?: AbortSignal,
): Promise<{ items: NeedsYouItem[]; sorting: boolean; sortingUntil: string | null; nextWake: number | null; version: string | null }> {
  // owned here and appended to page by page: a restart empties it in place (never a copy of every row per page)
  const items: NeedsYouItem[] = [];
  let sorting = false;
  let sortingUntil: string | null = null;
  let wakeAt: number | null = null;
  let version: string | null = null;
  let cursor: string | null | undefined = null;
  for (let read = 0; read < PAGES; read++) {
    const r: NeedsYou = await api.get<NeedsYou>(`/api/v2/needs-you?limit=${PAGE}${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ''}`, { signal });
    if (!('items' in r)) {
      version = null;
      break;
    }
    if (r.restart) items.length = 0;
    for (const it of r.items) for (const w of needsWaits(it)) items.push(w);
    if (!cursor || r.restart) {
      sorting = !!r.sorting;
      sortingUntil = r.sorting_until ?? null;
      wakeAt = r.snooze_refresh_in_ms == null ? null : performance.now() + r.snooze_refresh_in_ms;
      // every page after this one is cut from the same version, or restarts from the top with its own
      const v = (r as { version?: unknown }).version;
      version = typeof v === 'string' ? v : null;
    }
    cursor = r.next;
    if (!cursor) break;
  }
  return { items, sorting, sortingUntil, nextWake: wakeAt, version: cursor ? null : version };
}

/** Needs-you items gone (`ids`): a reply sent in a chat, or the live `needs` event's `removed` (answered in another tab,
    taken back by its agent). Their asks leave the Agent bar now (Flow's list, under ['flow']), before it is read again.
    Only a list holding one is written: any write, the same object too, clears a mark to read it again, and the list
    (read only on such marks, never for age) would then keep its old rows and snooze timer when next shown. */
export function asksGone(ids: readonly string[]): void {
  if (!ids.length) return;
  const f = queryClient.getQueryData<{ asks?: { id: string }[] }>(['flow']);
  if (!f?.asks?.some((a) => ids.includes(a.id))) return;
  queryClient.setQueryData(['flow'], { ...f, asks: f.asks.filter((a) => !ids.includes(a.id)) });
}
