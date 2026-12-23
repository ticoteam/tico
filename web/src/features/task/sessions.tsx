import { useInfiniteQuery, useQuery, useQueryClient } from '@tanstack/react-query';
import { useEffect, useRef, useSyncExternalStore } from 'react';
import { activityQuery, agentWords, ChatFault, watchThread, dropRun, liveQuery, markRead, rowsOf, seedRun, timelineQuery, useReplying, type LiveRun, type ThreadMessage } from '@/conversation';
import { keys, useActorIdentity, useNaming } from '@/data';
import { useCards } from '@/kit/Popover';
import { Row } from '@/kit/Row';
import type { FailedRead } from '@/pagekinds';
import { threadQuery } from '@/features/threads/exports';
import { CHAT, tabAddress } from './model';
import { Face } from './parts';
import { useTaskWords } from './routing';
import { ownThreadHint, sessionRunQuery, type SessionRun as RunSnapshot, type TaskData, type TaskSession } from './queries';

/* Each agent on a task has its own session view on the task's one thread (its stamped messages and those that
   @mention it). Comments is the whole thread: the comments and every agent's session, one conversation, each message
   through the server's own check for its reader. One read mark per task: the page keeps the mark it had when it
   opened, then marks the task read, and the Sessions list marks each session with newer messages than the kept mark. */

/** Whether the task's conversation is its own thread (`task_id` is the task), or undefined until that is read. A task
    filed in its owner's main chat has no comments or sessions of its own: its chat is that chat. */
export function useOwnThread(t: Pick<TaskData, 'id' | 'conversation_id' | 'own_thread' | 'own_thread_of'> | undefined): boolean | undefined {
  return useThreadRead(t).own;
}

/** `useOwnThread`, and whether the thread's read failed (with nothing held), with a way to read it again. */
export function useThreadRead(t: Pick<TaskData, 'id' | 'conversation_id' | 'own_thread' | 'own_thread_of'> | undefined) {
  const room = useQuery({ ...threadQuery(t?.conversation_id ?? ''), enabled: !!t?.conversation_id });
  // The thread's read says whose it is. Until it lands, the task read's word for that same conversation stands in, so
  // the chat opens its timeline beside the thread's read, not after it; a copy without that word waits for the thread.
  const own = room.data ? room.data.task_id === t?.id : ownThreadHint(t);
  return { own, failed: room.isError && !room.data, room };
}

/** In place of a task's chat whose thread did not read: says why. */
export function ChatNotRead({ read }: { read: FailedRead }) {
  return <ChatFault read={read} />;
}

/* ---------------------------------------------------------------- one read mark per task */

// The task's read mark as its page found it on entry, per thread, while the page is open.
const opened = new Map<string, number>();
const watchers = new Set<() => void>();
const told = () => watchers.forEach((w) => w());
const watch = (w: () => void) => {
  watchers.add(w);
  return () => void watchers.delete(w);
};

/** The task's read mark as it was when its page opened; null until the page has read it. */
export function useOpenedMark(thread: string | null | undefined): number | null {
  return useSyncExternalStore(watch, () => (thread ? (opened.get(thread) ?? null) : null));
}

/** The task's page, once, on entry: keeps the read mark Comments' first read brings (before anything marks it), then
    marks the task read up to its newest message (a comment's, or any session's `last_seq`). A view of the thread never
    marks it by itself. */
export function useTaskReadMark(t: Pick<TaskData, 'conversation_id' | 'sessions'>, own: boolean | undefined) {
  const thread = own ? t.conversation_id : null;
  const { data } = useInfiniteQuery({ ...timelineQuery(thread ?? ''), enabled: !!thread });
  const marks = data?.pages[0]?.read_marks;
  useEffect(() => {
    if (!thread || !marks || opened.has(thread)) return;
    opened.set(thread, marks[thread] ?? 0);
    told();
  }, [thread, marks]);
  useEffect(
    () => () => {
      if (thread && opened.delete(thread)) told();
    },
    [thread],
  );
  const old = useOpenedMark(thread);
  const newest = Math.max(0, ...rowsOf(data).map((m) => m.seq ?? 0), ...t.sessions.map((s) => s.last_seq ?? 0));
  // only while the page is seen: a task opened in a tab behind is marked read once that tab comes forward
  useEffect(() => {
    if (!thread || old === null || newest <= old) return;
    const mark = () => {
      if (document.visibilityState === 'visible') markRead(thread, newest);
    };
    mark();
    document.addEventListener('visibilitychange', mark);
    return () => document.removeEventListener('visibilitychange', mark);
  }, [thread, old, newest]);
}

/* ---------------------------------------------------------------- the Sessions list */

/** What a frame of the stream's messages does to a task's sessions as held: an agent's own message on the task's thread
    moves its `last_seq` in place. `unknown` when only the server can say the rest: an agent it does not list yet, an
    @mention, a comment's reply (it may wake an agent, threads.session_sql), a message taken back. A listed agent's own
    reply (each finished run's answer is one) answers someone already on the thread: it adds no session. */
export function sessionsAfter(sessions: TaskSession[], thread: string, batch: readonly ThreadMessage[]): { sessions: TaskSession[]; unknown: boolean } {
  let rows = sessions;
  let unknown = false;
  for (const e of batch) {
    const m = e.message;
    if (![e.conversation_id, e.thread_id, m?.thread_id, m?.conversation_id].includes(thread)) continue;
    if (e.deleted || m?.deleted) {
      unknown = true;
      continue;
    }
    if (!m) continue; // a chat goal's change
    const agent = m.session_agent_id;
    if ((m.body ?? '').includes('@') || (!agent && m.in_reply_to)) unknown = true;
    if (!agent) continue;
    const i = rows.findIndex((s) => s.agent === agent);
    if (i < 0) {
      unknown = true;
      continue;
    }
    const seq = m.seq ?? e.message_seq;
    if (typeof seq === 'number' && seq > (rows[i]?.last_seq ?? 0)) rows = rows.with(i, { ...(rows[i] as TaskSession), last_seq: seq });
  }
  return { sessions: rows, unknown };
}

/** The task page, while it is open on a task with its own thread: its sessions kept current from the stream (an agent's
    newest message in place; the task read again, at most once a second, only for what only it says: an agent an
    @mention woke, an agent at work it does not list yet, a waiting job taken back); and an agent's run read again on
    each of its job changes, open in its session or not (a closed one is dropped, so opening it again reads it, never
    an ended run kept from before). Each message on a busy thread used to read the whole task again. */
export function useTaskLive(t: Pick<TaskData, 'id' | 'conversation_id'>, own: boolean | undefined) {
  const thread = own ? t.conversation_id : null;
  const task = t.id;
  const { data } = useQuery({ ...activityQuery(thread ?? ''), enabled: !!thread });
  const client = useQueryClient();
  const seen = useRef<Record<string, number>>({});
  // Per-agent run counts start again whenever the open task changes (TaskModal).
  useEffect(() => {
    seen.current = {};
  }, [task]);
  useEffect(() => {
    if (!thread) return;
    const detail = keys.tasks.detail(task);
    const held = () => client.getQueryData<TaskData>(detail);
    // a read again goes after a read already out (it may predate the change), with the task's own changes' reads
    return watchThread(thread, {
      messages: (batch, readAgain) => {
        const t = held();
        if (!t) return;
        const next = sessionsAfter(t.sessions, thread, batch);
        // a read out may answer from before this frame and put it back: it reads again after that one
        const racing = next.sessions !== t.sessions && client.getQueryState(detail)?.fetchStatus === 'fetching';
        if (next.sessions !== t.sessions) client.setQueryData<TaskData>(detail, { ...t, sessions: next.sessions });
        if (next.unknown || racing) readAgain(detail);
      },
      runs: (changes, readAgain) => {
        const listed = new Map((held()?.sessions ?? []).map((s) => [s.agent, s] as const));
        // an agent at work it does not list; or a job taken back from one it lists with no message to show, whose session
        // that waiting job may have been all of (SESSIONS_SQL)
        const moved = changes.some(({ bot, state }) => {
          const s = listed.get(bot);
          return !s || (state === 'canceled' && s.last_seq == null);
        });
        if (moved) readAgain(detail);
      },
    });
  }, [thread, task, client]);
  const runs = data?.runs;
  useEffect(() => {
    if (!runs) return;
    for (const [agent, n] of Object.entries(runs)) {
      if (seen.current[agent] === n) continue;
      seen.current[agent] = n;
      const queryKey = sessionRunQuery(task, agent).queryKey;
      client.removeQueries({ queryKey, exact: true, type: 'inactive' });
      void client.invalidateQueries({ queryKey, exact: true, type: 'active' });
    }
  }, [runs, client, task]);
}

/** The agents with a session on the task: the task read's rows, and an agent at work on its thread that the read does
    not have yet (an @mention just woke it). */
function sessionsOf(t: TaskData, runs: { bot: string; ended: boolean }[]): TaskSession[] {
  const rows = [...t.sessions];
  for (const r of runs) if (!r.ended && !rows.some((s) => s.agent === r.bot)) rows.push({ agent: r.bot, last_seq: null });
  return rows;
}

function SessionRow({ agent, href, unread, selected }: { agent: string; href: string; unread: boolean; selected: boolean }) {
  const naming = useNaming();
  const name = useActorIdentity(agent)?.name ?? (naming ? '' : agentWords(agent));
  return (
    <Row className="who dt-sess" title={name} href={href} unread={unread} selected={selected} target={`task-session:${agent}`}>
      <Face id={agent} decorative />
      <span className="row-title">{name || '\u00a0'}</span>
    </Row>
  );
}

/** The address's words as text, `session` set to the agent (the rest kept: an ask, a version, a file). */
const withSession = (search: Record<string, unknown>, agent: string): string => {
  const out = new URLSearchParams();
  for (const [k, v] of Object.entries(search)) if (k !== 'session' && v != null) out.set(k, typeof v === 'string' ? v : JSON.stringify(v));
  out.set('session', agent);
  return out.toString();
};

/** Sessions: one per agent on the task, each opening its session view in the task's chat (a phone's chat card). New
    when it has messages past the mark the page opened with. A task filed in its owner's main chat has none. One
    property of Details' grid: the agents a wrapping line of pills. */
export function Sessions({ t }: { t: TaskData }) {
  const own = useOwnThread(t);
  const thread = own ? t.conversation_id : null;
  const old = useOpenedMark(thread);
  const { data: runs = [] } = useQuery({ ...liveQuery(thread ?? ''), enabled: !!thread });
  const cards = useCards();
  const { tab, list: _, ...search } = useTaskWords();
  const rows = thread ? sessionsOf(t, runs) : [];
  if (!rows.length) return null;
  const to = tabAddress(t, cards ? CHAT : tab);
  return (
    <section className="dt-kv is-wide dt-sessions" aria-label="Sessions" data-target={`task-sessions:${t.id}`}>
      <span className="dt-k">Sessions</span>
      <span className="dt-v">
        {rows.map((s) => (
    <SessionRow
      key={s.agent}
      agent={s.agent}
      href={`${to}?${withSession(search, s.agent)}`}
      unread={old !== null && (s.last_seq ?? 0) > old}
      selected={search.session === s.agent}
    />
        ))}
      </span>
    </section>
  );
}

/* ---------------------------------------------------------------- an agent's run in its session */

const UNDER_WAY = new Set(['leased', 'running']);

/** A run under way as its snapshot has it, drawn as the stream would have: its finished pieces, and its last text
    piece still being written (`typing`), so the stream's next words carry on from it and the message that ends it
    takes its place. After a tool call it is at work. */
export function snapshotRun(run: RunSnapshot, agent: string): LiveRun {
  const id = run.attempt_id ?? '';
  const pieces = run.parts ?? (run.text?.trim() ? [{ kind: 'reply', text: run.text }] : []);
  const texts = pieces.filter((p) => p.kind !== 'tool').map((p) => p.text);
  const last = pieces.at(-1);
  // its start, so its working line counts its minutes ("Working… 3 min")
  const since = run.started_at ? { since: run.started_at } : {};
  if (!last) return { run: id, bot: agent, parts: [], typing: null, doing: 'think', ended: false, ...since };
  if (last.kind === 'tool') return { run: id, bot: agent, parts: texts, typing: null, doing: 'work', label: last.text, ended: false, ...since };
  return { run: id, bot: agent, parts: texts.slice(0, -1), typing: last.text, doing: 'type', ended: false, ...since };
}

/** An agent's run on the task as its session shows it (GET .../execution?agent=), read on opening and again on each
    of that agent's job and run changes on the thread, queued ones too (useTaskLive). A run already under way when the
    view opened is drawn as its reply being written (its snapshot), and the stream carries on from there; one that
    waits or stopped is said over the box ("Saved — queued", "Stopped") while the chat itself says nothing of it (its
    row for the agent answering, replying.ts, says it got the message, is at work, or ended without a reply). Only a
    read made since the view opened draws anything: a kept one may be of a run that has ended. */
export function SessionRun({ t, agent }: { t: Pick<TaskData, 'id' | 'conversation_id'>; agent: string }) {
  const thread = t.conversation_id ?? '';
  const said = useReplying(thread, (bot) => bot === agent, agent).length > 0;
  const read = useQuery({ ...sessionRunQuery(t.id, agent), refetchOnMount: 'always' });
  const run = read.isFetchedAfterMount ? read.data : undefined;
  useEffect(() => {
    if (!thread || !run?.attempt_id) return;
    if (UNDER_WAY.has(run.state)) seedRun(thread, snapshotRun(run, agent));
    else dropRun(thread, run.attempt_id);
  }, [thread, agent, run]);
  if (said || !run || run.state === 'completed' || (UNDER_WAY.has(run.state) && run.attempt_id)) return null;
  return <span className="status-line">{run.label}</span>;
}
