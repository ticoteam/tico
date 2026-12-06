// The person's threads with Tico as the dock and the phone's sheet show them: plain rules, no server, no React.
import { iconFor, type ThreadIcon } from './rules';

/** One of the caller's Assistant threads (GET /api/v2/assistant/threads): the thread view, `main` on Main. */
export interface AsstThread {
  id: string;
  title: string;
  main?: boolean;
  created_at?: string;
  last_message_at?: string | null;
  archived_at?: string | null;
  me?: { unread?: number };
}

/** Which thread Tico shows: null is Main, `NEW` a new thread whose first message is not sent yet. */
export type Open = string | null;
export const NEW = 'new';

/** Icons the person picked by hand (Change icon), by thread id. */
export type IconPicks = Record<string, ThreadIcon>;

export const iconOf = (t: Pick<AsstThread, 'id' | 'title'>, picks: IconPicks): ThreadIcon => picks[t.id] ?? iconFor(t.title, t.id);

const time = (s: string | null | undefined) => (s ? Date.parse(s) || 0 : 0);
const lastAt = (t: AsstThread) => Math.max(time(t.last_message_at), time(t.created_at));

/**
 * The dock's threads under Main: open ones only. Those the person placed by dragging keep that order (`order`); any
 * other comes first, newest started first, so a new thread lands on top and nothing moves as messages arrive.
 */
export function dockRows(list: readonly AsstThread[], order: readonly string[]): AsstThread[] {
  const open = list.filter((t) => !t.main && !t.archived_at);
  const at = new Map(order.map((id, i) => [id, i]));
  const placed = open.filter((t) => at.has(t.id)).sort((a, b) => at.get(a.id)! - at.get(b.id)!);
  const rest = open.filter((t) => !at.has(t.id)).sort((a, b) => time(b.created_at) - time(a.created_at));
  return [...rest, ...placed];
}

/** The dock's ids after `id` is dropped before `before` (null: at the end). */
export function moveId(ids: readonly string[], id: string, before: string | null): string[] {
  const out = ids.filter((x) => x !== id);
  const i = before == null ? -1 : out.indexOf(before);
  out.splice(i < 0 ? out.length : i, 0, id);
  return out;
}

/**
 * The phone sheet's threads: every open one but Main and the one on screen, the newest at the bottom (beside the thumb,
 * over the Main and Inbox rows), only those whose title has every word typed in its search.
 */
export function sheetRows(list: readonly AsstThread[], open: Open, query = ''): AsstThread[] {
  const words = query.toLowerCase().split(/\s+/).filter(Boolean);
  return list
    .filter((t) => !t.main && !t.archived_at && t.id !== open)
    .filter((t) => words.every((w) => t.title.toLowerCase().includes(w)))
    .sort((a, b) => lastAt(a) - lastAt(b));
}

/** The thread to show: the one picked while it is still open, the new thread being started, else Main (null). */
export function shownThread(list: readonly AsstThread[] | undefined, open: Open): Open {
  if (open === NEW) return NEW;
  if (!open || !list) return list ? null : open;
  return list.some((t) => t.id === open && !t.main && !t.archived_at) ? open : null;
}

/** A new thread's name: its first message's first line, cut at a word to about 60 characters. */
export function titleFrom(text: string): string {
  const line = text.trim().split('\n')[0]!.trim().replace(/\s+/g, ' ');
  if (line.length <= 60) return line;
  const cut = line.slice(0, 60);
  const space = cut.lastIndexOf(' ');
  return `${(space > 30 ? cut.slice(0, space) : cut).replace(/[\s,.;:–-]+$/, '')}…`;
}
