// What Tico's chat draws beside its own messages (GET /api/v2/assistant/feed, backend/tico_feed.py), as lines among
// them: a day's first three finished tasks the person asked for, one line each (T3); the rest of the day's in one
// counted group, and its notices in another, each opening in place (T4); a hold the person can lift now, with Fix (T2).
// Housekeeping never comes (T5). The server counts and caps each group; this only words and places them.
import { queryOptions, useQuery } from '@tanstack/react-query';
import { useEffect } from 'react';
import { operation, type OperationAnswer } from '@/api/client';
import { dayLabel, type ChatMessage, type FeedGroup, type FeedLine } from '@/conversation';
import { queryClient } from '@/data';
import { onRefetch } from '@/live';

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

/* A task finishing or opening again moves a day's lines. A notice coming or going, and a hold starting or clearing (a
   cap changed), come as the person's own `needs` row (backend/hubdb_messages.py notice_moved, backend/usage.py). Each
   reads the feed again (refetchSoon gathers a burst into one read). */
onRefetch<{ task?: { status?: string } | null; kind?: string }>('tasks', (e) => (e.kind === 'delete' || e.task?.status ? [ticoFeedQuery.queryKey] : []));
onRefetch('needs', () => [ticoFeedQuery.queryKey]);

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
  for (const t of d.mine) out.extra.push({ id: `done:${t.id}`, created_at: t.done_at, body: '', refs: { did: `${t.title} — done`, done: true, task: t.id } });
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
    const timer = setTimeout(
      () =>
        void queryClient.invalidateQueries({
          queryKey: ticoFeedQuery.queryKey,
        }),
      Math.max(0, until - Date.now()) + 1000,
    );
    return () => clearTimeout(timer);
  }, [until]);
  return on ? feedLines(feed.data) : NONE;
}
