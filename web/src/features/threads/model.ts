import type { InfiniteData } from '@tanstack/react-query';
import type { ThreadView } from '@/api/schema';

/* Plain shapes and rules for threads, mail, texts and updates: no server calls, no React (queries.ts and the pages
   share them, and the tests read them directly). */

export interface Member {
  actor: string;
  role?: string;
}

/** The viewer's own side of a thread (backend threads.py `_me`). */
export type Mine = {
  member?: boolean;
  following?: boolean;
  notify?: 'live' | 'mentions' | 'digest' | 'muted' | string;
  last_read_seq?: number;
  unread?: number;
  activity?: boolean;
  can_post?: boolean;
  can_manage?: boolean;
  pinned?: boolean;
};

/** A thread as the list and the head read it: the view plus what the server adds (`name`, `dm_with`). */
export type Thread = Omit<ThreadView, 'me' | 'members'> & {
  name?: string;
  dm_with?: { actor: string; name?: string }[];
  dm_with_count?: number;
  me?: Mine;
  members?: { members?: Member[]; next_cursor?: string | null };
  /** An agent's Home with messages from before it had its own room, still closed to its readers. */
  earlier?: { count: number } | null;
  deletable?: boolean;
  /** It holds an open @ of the viewer (the sidebar's `attention`, backend threads.py `_attention_roots`). */
  mentioned?: boolean;
};

export interface ListPage {
  rows: Thread[];
  next: string | null;
}
export type ThreadList = InfiniteData<ListPage, unknown>;

const time = (t: Thread) => (t.last_message_at ? Date.parse(t.last_message_at) : 0);
const newestFirst = (a: Thread, b: Thread) => time(b) - time(a);

/** One page of GET /api/v2/threads: its threads and its DMs, one list, newest first. A row the page's `attention`
    marks `mentioned` keeps the mark. */
export function toPage(body: { attention?: Thread[]; threads?: Thread[]; dms?: Record<string, unknown>[]; next_cursor?: string | null }): ListPage {
  const mentioned = new Set((body.attention ?? []).filter((t) => t.mentioned).map((t) => t.id));
  const rows = [...(body.threads ?? []), ...((body.dms ?? []) as Thread[])]
    .filter((t) => !t.archived_at && !t.parent_id)
    .map((t) => (mentioned.has(t.id) ? { ...t, mentioned: true } : t));
  return { rows: rows.sort(newestFirst), next: body.next_cursor ?? null };
}

/** Every loaded row once, newest first (a row bumped by a live event may sit in a later page). */
export function rowsOf(data: ThreadList | undefined): Thread[] {
  if (!data) return [];
  const seen = new Set<string>();
  const out: Thread[] = [];
  for (const p of data.pages)
    for (const t of p.rows)
      if (!seen.has(t.id)) {
        seen.add(t.id);
        out.push(t);
      }
  return out.sort(newestFirst);
}

/** A task's thread: by its task, or (a row a live `activity` brief added, which has no `task_id`) by its audience or kind. */
export const isTaskThread = (t: Pick<Thread, 'task_id' | 'audience' | 'kind'>) => !!t.task_id || t.audience === 'task' || t.kind === 'task';

export const isDm = (t: Pick<Thread, 'audience'> | undefined) => t?.audience === 'personal' || t?.audience === 'participants';

/** Who else is in it: `dm_with`, else the members read with the view. The viewer is left out. */
export function othersOf(t: Thread, me: string | undefined): string[] {
  const list = t.dm_with ?? t.members?.members ?? [];
  return list.map((m) => m.actor).filter((a) => a && a !== me);
}

/** The one name a thread shows, as the old app picks it (ui/app/threads.ts threadTitle). */
export function titleOf(t: Thread, me: string | undefined, nameOf: (actor: string) => string | undefined): string {
  const others = othersOf(t, me);
  const total = Number(t.dm_with_count) || others.length;
  const name = (a: string) => t.dm_with?.find((m) => m.actor === a)?.name || nameOf(a) || a.slice(a.indexOf(':') + 1);
  const people = others.length ? others.slice(0, 3).map(name).join(', ') + (total > 3 ? ` +${total - 3}` : '') : '';
  const own = (t.title ?? '').trim();
  if (isDm(t) && !t.parent_id && people && !(total >= 2 && own && !/^(chat with|private\b)/i.test(own))) return people;
  if (own) return own;
  const home = typeof t.home?.actor === 'string' ? t.home.actor : '';
  if ((t.audience === 'home' || t.audience === 'shared') && home) return name(home);
  if (t.name && !isDm(t)) return t.name;
  return people || t.name || 'Thread';
}

export const unreadOf = (t: Thread | undefined) => Number(t?.me?.unread) || 0;
export const isMuted = (t: Thread | undefined) => t?.me?.notify === 'muted';

/* ---------------------------------------------------------------- what asks you */

/** What asks the viewer something: the Dot on its row, and only there (plan/threads-team.html "What needs you"). No
    number, no Dot on a tab or a folded team. */
export interface Asks {
  /** Thread ids. */
  threads: ReadonlySet<string>;
  /** Teammates (actor ids) whose DM with the viewer asks them. */
  mates: ReadonlySet<string>;
}

/** A root Catch up's count names as mentioning you: `with` is the other member of a 1:1 DM, never a name. */
export type Mention = Pick<Thread, 'id' | 'audience'> & Partial<Pick<Thread, 'kind' | 'task_id'>> & { with?: string };

/** A DM Catch up's count names (`dms`) as one from a person with something you have not read: `with` is its first other
    member, a person, never a name. */
export interface DmAsk {
  id: string;
  with: string;
}

/**
 * A conversation asks you when Catch up's count names it among `mentions` (an @mention, an ask, an assignment, or a
 * person's reply to you, past your read mark), or among `dms`: a DM you follow (muted too) whose first other member is a
 * person, with something you have not read. An agent's DM counts only through the mention: its unread status lines ask
 * nothing. Both come from Catch up's count alone, so the menu never reads the ranked thread list for its Dots. A task's
 * thread is the task's, not a conversation's.
 */
export function asksOf(catchUp: { mentions?: readonly Mention[]; dms?: readonly DmAsk[] } | undefined): Asks {
  const threads = new Set<string>();
  const mates = new Set<string>();
  const add = (id: string, other: string | undefined) => {
    threads.add(id);
    if (other) mates.add(other);
  };
  for (const m of catchUp?.mentions ?? []) if (!isTaskThread(m)) add(m.id, m.audience === 'personal' ? m.with : undefined);
  for (const d of catchUp?.dms ?? []) if (d.with.startsWith('human:')) add(d.id, d.with);
  return { threads, mates };
}

/** The team whose own thread this is (its Home, `group:<id>`): the group's id. */
export const teamOf = (t: Pick<Thread, 'audience' | 'home'>) => {
  const owner = (t.audience === 'home' || t.audience === 'shared') && typeof t.home?.actor === 'string' ? t.home.actor : '';
  return owner.startsWith('group:') ? owner.slice('group:'.length) : undefined;
};

/** The agent a thread is with: the other one in your DM with one agent, or the agent whose Home it is. */
export function agentOf(t: Thread | undefined, me: string | undefined): string | undefined {
  if (!t) return undefined;
  const home = (t.audience === 'home' || t.audience === 'shared') && typeof t.home?.actor === 'string' ? t.home.actor : '';
  if (home) return home.startsWith('bot:') ? home : undefined;
  const others = isDm(t) ? othersOf(t, me) : [];
  return others.length === 1 && others[0]!.startsWith('bot:') ? others[0] : undefined;
}

/** The agent whose own chat this is (your DM with it, its Home): a root thread, never a reply branch or a task's chat.
    Its tasks are the head's dots and its finished ones the chat's ✓ lines. */
export const tasksAgentOf = (t: Thread | undefined, me: string | undefined) => (t && !t.parent_id && !isTaskThread(t) ? agentOf(t, me) : undefined);

/** The agent of the viewer's 1:1 chat with one (a DM of the two of them, no task's), where its ❓s are cards. */
export const dmAgentOf = (t: Thread | undefined, me: string | undefined): string | undefined => (isDm(t) && !t?.task_id ? agentOf(t, me) : undefined);

/** Why the viewer may read `t` but not write in it, as the line in the box's place says it (P17): an archived thread,
    an agent's room only its manager may direct (`agent`, its name), or plainly read only. Null when they may post, or
    before it is read. */
export function readOnlyOf(t: Thread | undefined, agent?: string): string | null {
  if (!t || t.me?.can_post !== false) return null;
  if (t.archived_at) return 'Archived · read only';
  const home = (t.audience === 'home' || t.audience === 'shared') && typeof t.home?.actor === 'string' ? t.home.actor : '';
  if (home.startsWith('bot:')) return `Only its manager can direct ${agent || 'this agent'}`;
  return 'Read only';
}

/** What the Team tab holds, not Threads: your DM with one teammate, and an agent's own Home (its room is the agent's,
    as your DM is). */
export const isOneToOne = (t: Thread, me: string | undefined) =>
  (t.audience === 'personal' && (Number(t.dm_with_count) || othersOf(t, me).length) <= 1) ||
  ((t.audience === 'home' || t.audience === 'shared') && !teamOf(t));

/** The menu's Threads list: every conversation but your 1:1 DMs (those are in Team), newest first. A task's thread
    belongs to its task, unless it holds an open @ of you: Needs you lists no @, so it shows here. Nothing shows in both
    tabs. */
export const conversationsOf = (rows: readonly Thread[], me: string | undefined) =>
  rows.filter((t) => (!isTaskThread(t) || t.mentioned) && !isOneToOne(t, me));

/** A thread from outside (a Slack channel or DM not linked to a team): one of its members is a `slack:` destination.
    Its box talks only to the agent that handles it: the one agent in it. */
export function outsideOf(t: Thread | undefined): { handler?: string } | undefined {
  const members = (t?.members?.members ?? []).map((m) => m.actor);
  if (!t || teamOf(t) || !members.some((a) => a.startsWith('slack:'))) return undefined;
  const agents = members.filter((a) => a.startsWith('bot:'));
  return { handler: agents.length === 1 ? agents[0] : undefined };
}

/* ---------------------------------------------------------------- mail and texts */

export interface Letter {
  msg_id: string;
  thread_id: string;
  mailbox: string;
  epoch?: number;
  date?: string;
  from_addr?: string;
  from_header?: string;
  to?: string[];
  cc?: string[];
  subject?: string;
  snippet?: string;
  labels?: string[];
  has_attachment?: boolean;
  body?: string;
  /** With the body (an open mail): each file's name and bytes. */
  attachments?: { name: string; type?: string; size?: number }[];
}

/** A mail row: one per Gmail thread, its newest letter, and how many letters it holds in what is loaded. */
export interface LetterRow {
  letter: Letter;
  count: number;
  /** Every loaded letter's id (what Archive takes). */
  ids: string[];
}

export function letterRows(letters: Letter[]): LetterRow[] {
  const by = new Map<string, LetterRow>();
  for (const l of letters) {
    const row = by.get(l.thread_id);
    if (!row) by.set(l.thread_id, { letter: l, count: 1, ids: [l.msg_id] });
    else {
      row.count += 1;
      row.ids.push(l.msg_id);
      if ((l.epoch ?? 0) > (row.letter.epoch ?? 0)) row.letter = l;
    }
  }
  return [...by.values()];
}

/** "Maya Okafor <maya@…>" → "Maya Okafor"; a bare address stays. */
export function senderName(l: Pick<Letter, 'from_header' | 'from_addr'>): string {
  const h = (l.from_header ?? '').trim();
  const m = /^"?([^"<]+?)"?\s*</.exec(h);
  return m?.[1]?.trim() || l.from_addr || h || 'Unknown';
}

export const letterUnread = (l: Letter) => !!l.labels?.includes('UNREAD');
export function letterAt(l: Letter): Date | undefined {
  const at = l.epoch ? new Date(l.epoch * 1000) : new Date(l.date ?? '');
  return Number.isFinite(at.getTime()) ? at : undefined;
}

export interface Text {
  message_id: string;
  kind?: string;
  received_at: string;
  from?: string;
  subject?: string | null;
  preview?: string;
  body?: string;
  text?: string;
}

/** The newest text from each contact, newest first. */
export function contactsOf(texts: Text[]): Text[] {
  const by = new Map<string, Text>();
  for (const t of texts) if (!by.has(t.from ?? '')) by.set(t.from ?? '', t);
  return [...by.values()];
}

/* ---------------------------------------------------------------- updates */

export interface Update {
  id: string;
  /** An agent's slug. */
  bot: string;
  kind: 'daily' | 'weekly' | string;
  day?: string;
  /** Its one-line summary (the body's first line, as written). */
  headline?: string;
  body?: string;
  slides?: { goal?: string; done?: string; focus?: string; blockers?: string } | null;
  archived?: boolean;
  created_at: string;
  updated_at?: string;
}

const updateLines = (u: Update) => (u.body ?? '').split(/\r?\n/);
const titleText = (line: string) => line.replace(/^[#>*\-\s]+/, '').replace(/[*_`]/g, '').trim();

/** An update has no title: its first line, without markdown marks. */
export function updateTitle(u: Update): string {
  const line = updateLines(u).map(titleText).find(Boolean);
  return line || u.slides?.goal || (u.kind === 'weekly' ? 'Weekly update' : 'Daily update');
}

/** What an update says after its title line, as written (markdown). */
export function updateRest(u: Update): string {
  const lines = updateLines(u);
  const title = lines.findIndex(titleText);
  return title < 0 ? '' : lines.slice(title + 1).join('\n').trim();
}

const dayKey = (u: Update) => u.day || u.created_at.slice(0, 10);
/** The Monday of a day's week ("2026-01-05" for any day Jan 5 to 11). */
const weekOf = (day: string) => {
  const d = new Date(`${day}T12:00:00`);
  d.setDate(d.getDate() - ((d.getDay() + 6) % 7));
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
};

/** Newest day (or, `week`, newest week, named by its Monday) first, each group's updates newest first. */
export function byDay(list: Update[], week = false): { day: string; rows: Update[] }[] {
  const days = new Map<string, Update[]>();
  for (const u of list) {
    const k = week ? weekOf(dayKey(u)) : dayKey(u);
    days.set(k, [...(days.get(k) ?? []), u]);
  }
  return [...days.entries()]
    .sort(([a], [b]) => (a < b ? 1 : -1))
    .map(([day, rows]) => ({ day, rows: rows.sort((a, b) => (a.created_at < b.created_at ? 1 : -1)) }));
}

/** "Today", "Yesterday", else the weekday and date. */
export function dayLabel(day: string, now = new Date()): string {
  const d = new Date(`${day}T12:00:00`);
  const today = new Date(now);
  today.setHours(12, 0, 0, 0);
  const diff = Math.round((today.getTime() - d.getTime()) / 864e5);
  if (diff === 0) return 'Today';
  if (diff === 1) return 'Yesterday';
  return d.toLocaleDateString('en-US', { weekday: 'short', month: 'short', day: 'numeric' });
}
