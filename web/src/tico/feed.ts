// What Tico's chat draws beside its own messages (GET /api/v2/assistant/feed, backend/tico_feed.py), as lines among
// them: a day's first three finished tasks the person asked for, one line each (T3); the rest of the day's in one
// counted group, and its notices in another, each opening in place (T4); a hold the person can lift now, with Fix (T2).
// Housekeeping never comes (T5). The server counts and caps each group; this only words and places them.
import { queryOptions, useQuery } from '@tanstack/react-query';
import { useEffect } from 'react';
import { operation, type OperationAnswer } from '@/api/client';
import { dayLabel, type ChatMessage, type FeedGroup, type FeedLine } from '@/conversation';
import { queryClient } from '@/data';
import { onRefetch, statusOnly, type TaskEvent } from '@/live';

export type TicoFeed = OperationAnswer<'GET /api/v2/assistant/feed'>;
type FeedDay = TicoFeed['days'][number];

/** The days read back from today, today included. */
const DAYS = 14;

/** The person's time zone, where each day starts (UTC where the browser does not say). */
const zone = (): string => {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
  } catch {
    return 'UTC';
  }
};

// Under Tico's quiet root (tico/queries.ts): read again after the person's own writes and when the stream is back.
export const ticoFeedQuery = queryOptions({
  queryKey: ['tico', 'feed'] as const,
  queryFn: ({ signal }) => operation('GET /api/v2/assistant/feed', { query: { days: DAYS, tz: zone() } }, { signal }),
});

/** The kinds of change to a finished task that may move its line: its row (title, requester, owner, readers, done
    time), its labels (a Dream tag keeps it out) or its routine. Never a link, relation, file, meeting, visit or ask:
    the feed draws none of them. */
const DONE_LINE_KINDS = new Set(['insert', 'update', 'tags', 'routine']);

/** A task change that may move a day's lines: one finishing or opening again from done (`was`), one changed while done
    in what its line draws (DONE_LINE_KINDS), and one gone or many changed at once (`bulk`). Never one only its status
    line moved (a run), nor one that stays open (a stage move, an edit, a comment): the feed draws finished tasks only. */
export function taskMovesFeed(e: TaskEvent): boolean {
  if (e.bulk || e.gone || e.kind === 'delete' || e.kinds?.includes('delete')) return true;
  if (!e.task || statusOnly(e)) return false;
  if (e.was && (e.was.status === 'done') !== (e.task.status === 'done')) return true;
  return e.task.status === 'done' && (e.kinds?.length ? e.kinds : [e.kind ?? '']).some((k) => DONE_LINE_KINDS.has(k));
}

/** A `threads` event as far as the feed reads it: an `activity` event carries the room (backend/thread_views.py brief). */
export interface RoomEvent {
  kind?: string;
  thread?: { kind?: string | null } | null;
}

/** A `threads` change that may move the day's notices: a notice coming or going in a notice room
    (backend/tico_feed.py reads those). */
export const noticeMovesFeed = (e: RoomEvent): boolean => e.kind === 'activity' && e.thread?.kind === 'notice';

/** The person's own `needs` event (backend/events.py _needs_list): whole-list counts by kind and the ids that moved, or
    the whole list. */
export interface NeedsEvent {
  by_kind?: Record<string, number> | null;
  changed?: string[] | null;
  removed?: string[] | null;
  items?: { id: string; kind?: string }[] | null;
}

/** A Needs-you change that may move the feed's holds (a cap changed, backend/usage.py): a hold is a Needs-you `notice`
    item, under the blocker's own id. Read again when the count of them is not the feed's, or one it draws moved; a
    feed not read yet is read when it is drawn. */
export function holdsMoved(e: NeedsEvent, feed: TicoFeed | undefined): boolean {
  if (!feed) return true;
  const held = new Set(feed.blockers.map((b) => b.id));
  if (e.items) {
    const now = e.items.filter((it) => it.kind === 'notice').map((it) => it.id);
    return now.length !== held.size || now.some((id) => !held.has(id));
  }
  if (!e.by_kind || (e.by_kind.notice ?? 0) !== held.size || e.changed == null || e.removed == null) return true;
  return [...e.changed, ...e.removed].some((id) => held.has(id));
}

// Each reads the feed again (refetchSoon gathers a burst into one read), after any read already out (`afterRead`): one
// begun before the change, the first one included, would else answer for it and the change never show.
onRefetch<TaskEvent>('tasks', (e) => (taskMovesFeed(e) ? [ticoFeedQuery.queryKey] : []), true);
onRefetch<RoomEvent>('threads', (e) => (noticeMovesFeed(e) ? [ticoFeedQuery.queryKey] : []), true);
onRefetch<NeedsEvent>('needs', (e) => (holdsMoved(e, queryClient.getQueryData<TicoFeed>(ticoFeedQuery.queryKey)) ? [ticoFeedQuery.queryKey] : []), true);

/** The local date of `at`, YYYY-MM-DD, as the server names its days. */
const localDay = (at: Date): string => `${at.getFullYear()}-${String(at.getMonth() + 1).padStart(2, '0')}-${String(at.getDate()).padStart(2, '0')}`;

/** " today", " yesterday", else " · Mon 24 Nov": a day with only its groups has no divider of its own. */
function when(day: string, now: Date): string {
  if (day === localDay(now)) return ' today';
  const before = new Date(now);
  before.setDate(now.getDate() - 1);
  if (day === localDay(before)) return ' yesterday';
  const [y, m, d] = day.split('-').map(Number);
  return ` · ${dayLabel(new Date(y!, m! - 1, d!, 12).toISOString(), now)}`;
}

const taskHref = (t: { id: string; number: number | null }) => `/task/${t.number ?? encodeURIComponent(t.id)}`;

/** Where a spending hold is lifted: Usage › Limits, the bot's row open at the limit that holds it. */
export const limitHref = (bot: string, period: string | null | undefined) =>
  `/company/usage?view=limits&open=${encodeURIComponent(bot)}${period ? `&limit=${encodeURIComponent(period)}` : ''}`;

/** What the chat draws of the feed: each day's own ✓ lines (`extra`, among the messages as Tico's other ✓ lines are),
    and the typed `lines` (Conversation `lines`): each day's groups at their newest row, and each hold with Fix. */
export interface FeedDrawn {
  extra: ChatMessage[];
  lines: FeedLine[];
}

function dayLines(d: FeedDay, now: Date, out: FeedDrawn): void {
  for (const t of d.mine) out.extra.push({ id: `done:${t.id}`, created_at: t.done_at, body: '', refs: { did: `${t.title} — done`, done: true, task: t.id, ...(t.owner_id && { by: t.owner_id }) } });
  if (d.done) {
    const group: FeedGroup = {
      kind: 'done',
      label: `${d.done.count} done${when(d.day, now)}`,
      rows: d.done.tasks.map((t) => ({ key: t.id, text: t.title, href: taskHref(t) })),
      more: d.done.count - d.done.tasks.length,
    };
    out.lines.push({ key: `group:done:${d.day}`, at: d.done.at, kind: 'group', group });
  }
  if (d.notices) {
    const n = d.notices.count;
    const group: FeedGroup = {
      kind: 'notices',
      label: `${n} ${n === 1 ? 'notice' : 'notices'}${when(d.day, now)}`,
      rows: d.notices.items.map((it) => ({ key: it.id, text: it.line })),
      more: n - d.notices.items.length,
    };
    out.lines.push({ key: `group:notices:${d.day}`, at: d.notices.at, kind: 'group', group });
  }
}

/** The feed as the chat draws it; `now` names today and yesterday. */
export function feedLines(feed: TicoFeed | undefined, now = new Date()): FeedDrawn {
  const out: FeedDrawn = { extra: [], lines: [] };
  if (!feed) return out;
  for (const d of feed.days) dayLines(d, now, out);
  for (const b of feed.blockers) out.lines.push({ key: `blocker:${b.id}`, at: b.since, kind: 'blocker', blocker: { line: b.line, href: b.bot ? limitHref(b.bot, b.period) : null } });
  return out;
}

const NONE: FeedDrawn = { extra: [], lines: [] };
/** Maximum 32-bit signed delay accepted by setTimeout (~24.85 days); longer waits re-arm in hops. */
const MAX_TIMEOUT = 2_147_483_647;

/** Tico's feed as chat lines for `on` (the person's own chat, while it shows); read again when a hold clears by itself. */
export function useFeedLines(on: boolean): FeedDrawn {
  const feed = useQuery({ ...ticoFeedQuery, enabled: on });
  const until = on
    ? feed.data?.blockers
        .map((b) => Date.parse(b.until))
        .filter((t) => Number.isFinite(t))
        .sort((a, b) => a - b)[0]
    : undefined;
  useEffect(() => {
    if (until === undefined) return;
    const target = until + 1000;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const fire = () => {
      const left = target - Date.now();
      if (left > 0) {
        timer = setTimeout(fire, Math.min(left, MAX_TIMEOUT));
        return;
      }
      void queryClient.invalidateQueries({
        queryKey: ticoFeedQuery.queryKey,
      });
    };
    timer = setTimeout(fire, Math.min(Math.max(0, until - Date.now()) + 1000, MAX_TIMEOUT));
    return () => clearTimeout(timer);
  }, [until]);
  return on ? feedLines(feed.data) : NONE;
}
