// The person's threads with Tico as the dock and the phone's sheet show them: plain rules, no server, no React.
import { iconFor, type ThreadIcon } from './rules';

/** One of the caller's Assistant threads (GET /api/v2/assistant/threads): the thread view, `main` on Main. `title` is
    the name shown: its title, else `name`, the server's name for it (an untitled one's first message; queries.ts
    `named`). */
export interface AsstThread {
  id: string;
  title: string;
  name?: string;
  main?: boolean;
  assistant?: boolean;
  visibility_label?: string | null;
  personal_tainted?: boolean;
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

/** The dock's rows while `drag` moves one: none moves once its row is gone (archived elsewhere meanwhile). */
export function dragRows(rows: readonly AsstThread[], drag: { id: string; before: string | null } | null): AsstThread[] {
  if (!drag || !rows.some((t) => t.id === drag.id)) return [...rows];
  const by = new Map(rows.map((t) => [t.id, t]));
  return moveId([...by.keys()], drag.id, drag.before).map((id) => by.get(id)!);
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
  return found(list, query)
    .filter((t) => !t.main && !t.archived_at && t.id !== open)
    .sort((a, b) => lastAt(a) - lastAt(b));
}

/** The phone sheet's archived threads, as they read (newest first), turned so the newest is at the bottom too. */
export const archivedRows = (list: readonly AsstThread[], query = ''): AsstThread[] => found(list, query).reverse();

function found(list: readonly AsstThread[], query: string): AsstThread[] {
  const words = query.toLowerCase().split(/\s+/).filter(Boolean);
  return list.filter((t) => words.every((w) => t.title.toLowerCase().includes(w)));
}

/** The thread to show: the one picked while it is still open, the new thread being started, else Main (null). `list` is
    every open thread (queries.ts reads every page), so a thread is checked by its id, wherever it falls. */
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

/** A teammate as the phone sheet lists them: their id, name, kind and hue for the face, and the view they open. */
export interface SheetMate {
  id: string;
  name: string;
  kind: 'person' | 'agent';
  hue?: number;
  to: string;
}

/** A row of the phone sheet: an Assistant thread or a teammate, with when it was last touched (0: never). */
export type SheetRow = { kind: 'thread'; t: AsstThread; at: number } | { kind: 'mate'; m: SheetMate; at: number };

const MATES_KEPT = 20;

/**
 * The phone sheet's one list: the threads `sheetRows` keeps and the teammates last written with (`dms`, by actor id) or
 * opened (`seen`, by `key` of their view), the newest at the bottom whichever they are. Without a search, teammates
 * never touched are left out and only the latest `MATES_KEPT` stay; a search finds any teammate whose name has every
 * word.
 */
export function unifiedSheetRows(
  list: readonly AsstThread[],
  open: Open,
  mates: readonly SheetMate[],
  dms: ReadonlyMap<string, number>,
  seen: Readonly<Record<string, number>>,
  key: (to: string) => string,
  query = '',
): SheetRow[] {
  const words = query.toLowerCase().split(/\s+/).filter(Boolean);
  const threads: SheetRow[] = sheetRows(list, open, query).map((t) => ({ kind: 'thread', t, at: lastAt(t) }));
  let people: SheetRow[] = mates
    .filter((m) => words.every((w) => m.name.toLowerCase().includes(w)))
    .map((m) => ({ kind: 'mate', m, at: Math.max(dms.get(m.id) ?? 0, seen[key(m.to)] ?? 0) }));
  if (!words.length)
    people = people
      .filter((r) => r.at > 0)
      .sort((a, b) => b.at - a.at)
      .slice(0, MATES_KEPT);
  const name = (r: SheetRow) => (r.kind === 'thread' ? r.t.title : r.m.name);
  return [...threads, ...people].sort((a, b) => a.at - b.at || name(a).localeCompare(name(b)));
}
