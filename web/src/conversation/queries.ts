// The conversation's reads and writes: its timeline (paged backwards), sending, read marks, and the live reply.
// Messages themselves reach the timeline through live/patch.ts (the built-in `messages` patcher); this file adds
// what only a conversation knows: a pending send giving way to its echo, and a reply being written (`runs`).
import { hashKey, infiniteQueryOptions, queryOptions, type InfiniteData, type QueryKey } from '@tanstack/react-query';
import { useSyncExternalStore } from 'react';
import { api, ApiError, operation } from '@/api/client';
import type { AssistantInfo, SlackMessage, SlackThread } from '@/api/schema';
import { keys, onConnectionStatus, queryClient, quietRoot, rangeText, sessionEpoch, transient, write } from '@/data';
import { onPatchReset, onTopic, refetchSoon, type MessageEvent as ThreadMessage, type TimelineView } from '@/live';
import { newId } from '@/lib/ids';
import { chatAddress } from '@/lib/chat';
import { safeFrame } from '@/lib/safeFrame';
import type { FromPage } from '@/shell/pageOwner';
import { keepUnsentWords } from './drafts';
import type { BotWait, LeftRunning, ChatMessage, LiveRun, ReplyQuote, RuleBreak, TimelinePage, Variant } from './types';

const PAGE = 50;
const enc = encodeURIComponent;

/** A thread's timeline, or one view of a task's thread (`view`): each view is its own cache entry, which the stream
    patches by that view's rule (live/patch.ts inView). */
export const timelineKey = (id: string, view?: TimelineView | null) => (view ? (['thread', id, 'timeline', view] as const) : (['thread', id, 'timeline'] as const));
export const liveKey = (id: string) => ['thread', id, 'live'] as const;
export const waitsKey = (id: string) => ['thread', id, 'waits'] as const;
export const proposalKey = (aid: string) => ['assistant', 'action', aid] as const;

export type TicoInfo = Pick<AssistantInfo, 'available' | 'bot' | 'can_turn_on' | 'state'> & {
  room_id: string | null;
  live_voice?: boolean;
  personal_tainted?: boolean;
  visibility_label?: string | null;
};

/**
 * GET /api/v2/assistant/info: whether Tico is on and its room, without the chat's recent messages, run and cards
 * (GET /api/v2/assistant's, which the chat reads from its timeline instead). The app's stream waits on it, so it
 * stays this small. Tico's power and its room share one read: asked for together (the first load, a `bots`
 * change), they cost one.
 */
export const ticoInfoQuery = queryOptions({
  queryKey: ['assistant', 'info'] as const,
  staleTime: 0,
  queryFn: async ({ signal }): Promise<TicoInfo> => {
    const a = await operation('GET /api/v2/assistant/info', {}, { signal });
    return {
      available: a.available,
      ...(a.live_voice && { live_voice: true }),
      bot: a.bot,
      can_turn_on: a.can_turn_on,
      state: a.state,
      room_id: a.room_id ?? null,
      ...(a.personal_tainted !== undefined && { personal_tainted: a.personal_tainted }),
      ...(a.visibility_label !== undefined && { visibility_label: a.visibility_label }),
    };
  },
});

/** Reads Tico's info, sharing a read already on its way (a read that ended is not reused: each ask is fresh). */
export const readTicoInfo = () => queryClient.fetchQuery(ticoInfoQuery);

/** Tico's chat with the signed-in person: the conversation id Tico's sheet shows. */
export const ticoRoomQuery = queryOptions({
  queryKey: ['assistant', 'room'] as const,
  queryFn: async () => (await readTicoInfo()).room_id,
});

export type Timeline = InfiniteData<TimelinePage, unknown>;

/** A view's words on the timeline's address: `comments=true`, or `session=<agent>`. */
const viewParam = (view: TimelineView | null | undefined) => (!view ? '' : 'session' in view ? `&session=${enc(view.session)}` : '&comments=true');

/**
 * The flat timeline, or one view of a task's thread (`view`). pages[0] is the newest page and each next page is
 * older, so a refetch (a `reset`) reads the newest first and walks back as far as the person had scrolled.
 */
export const timelineQuery = (id: string, view?: TimelineView | null) =>
  infiniteQueryOptions({
    queryKey: timelineKey(id, view) as readonly unknown[],
    queryFn: async ({ pageParam, signal }) => {
      const page = await api.get<TimelinePage>(
        `/api/v2/threads/${enc(id)}/timeline?flat=1&limit=${PAGE}${viewParam(view)}${pageParam == null ? '' : `&cursor=${enc(String(pageParam))}`}`,
        { signal },
      );
      // the first page says which bots the thread waits on: the same read, so a chat opened mid-run shows it. They are
      // the root's (a sub-thread's included), kept under the root as the stream's `bot_status` names it
      const root = page.thread?.root_id || id;
      setRoot(id, root);
      if (page.bot_status) setWaits(root, page.bot_status, page.bot_status_version, page.left_running);
      return page;
    },
    initialPageParam: null as string | number | null,
    getNextPageParam: (last) => last.next_cursor ?? undefined,
  });

/** Where a message stands in its chat (its seq), for a jump to it: null when it is gone or not the reader's. A read that
    failed any other way does not know, and says the oldest place: the pages themselves decide. */
export async function placeOf(message: string): Promise<number | null> {
  try {
    return (await api.get<ChatMessage>(`/api/v2/messages/${enc(message)}`)).seq ?? 0;
  } catch (e) {
    return e instanceof ApiError && (e.status === 404 || e.status === 403) ? null : 0;
  }
}

/** Oldest first, as the list draws it. */
export function rowsOf(data: Timeline | undefined): ChatMessage[] {
  if (!data) return [];
  const out: ChatMessage[] = [];
  for (let p = data.pages.length - 1; p >= 0; p--) out.push(...(data.pages[p]?.messages ?? []));
  return out;
}

/** Whether the signed-in person may post in a thread (GET /api/v2/threads/{id} `me.can_post`): a sub-thread a task's
    Comments shows, which takes a reply only where they may write. */
export const postableQuery = (thread: string) =>
  queryOptions({
    queryKey: ['thread', thread, 'postable'] as const,
    queryFn: async ({ signal }) => {
      const t = await operation('GET /api/v2/threads/{thread_id}', { path: { thread_id: thread } }, { signal });
      return (t.me as { can_post?: boolean } | undefined)?.can_post === true;
    },
    staleTime: 5 * 60_000,
  });

/** The live replies of a conversation, kept in the cache so every view of it shows the same rows. */
export const liveQuery = (id: string) =>
  queryOptions({
    queryKey: liveKey(id),
    queryFn: () => queryClient.getQueryData<LiveRun[]>(liveKey(id)) ?? [],
    initialData: [] as LiveRun[],
  });

/** Each opened thread's root, from its timeline's first page: a root's bot status is one for all its sub-threads, and
    the stream's `bot_status` names the root (docs/dev/threads-contract.md 4.10). */
const roots = new Map<string, string>();
const rootListeners = new Set<() => void>();

function setRoot(id: string, root: string): void {
  if (roots.get(id) === root) return;
  roots.set(id, root);
  for (const fn of [...rootListeners]) fn();
}

const onRoot = (fn: () => void) => {
  rootListeners.add(fn);
  return () => void rootListeners.delete(fn);
};

/** The root whose bot status `id` shows: itself until its timeline has said. */
export const rootOf = (id: string): string => roots.get(id) ?? id;

/** rootOf, kept current where it is drawn: the chat follows its root once the timeline names it. */
export function useRootOf(id: string): string {
  return useSyncExternalStore(
    onRoot,
    () => rootOf(id),
    () => id,
  );
}

/** How long the bots a thread waits on go without the stream before they are read again: a backstop only. */
const WAITS_BACKSTOP_MS = 5 * 60_000;

/** The thread's bot status rows as the server last said (replying.ts draws them), with the version of that read. */
export interface Waits {
  bots: BotWait[];
  version?: number;
  /** Finished runs that left a command running on their computer; none from an older server. */
  left?: LeftRunning[];
}

/** A read's version as a number: 0 (or "") is a read made before the thread's first status change, the oldest there is;
    none at all is a read that says no version. */
const versionOf = (v: number | string | null | undefined) => (v === undefined || v === null ? undefined : Number(v) || 0);

/** Whether a read of version `now` is older than the one held (`was`): it landed late, and is dropped. A read with no
    version is taken. */
const older = (was: number | undefined, now: number | string | null | undefined) => {
  const at = versionOf(now);
  return was !== undefined && at !== undefined && at < was;
};

/** The bots the thread waits on (replying.ts), as the server last said: the timeline's first page and the `threads`
    topic's `bot_status` set them, or have them read again where the stream does not carry them (a chat that follows
    its conversation, not its thread); while any are listed they are read again every few minutes, in case the stream
    missed their end. */
export const waitsQuery = (id: string) =>
  queryOptions({
    queryKey: waitsKey(id),
    queryFn: async ({ signal }): Promise<Waits> => {
      const read = await api.get<Partial<Waits> & { left_running?: LeftRunning[] }>(`/api/v2/threads/${enc(id)}/bot-status`, { signal });
      const was = queryClient.getQueryData<Waits>(waitsKey(id));
      return was && older(was.version, read.version) ? was : { bots: read.bots ?? [], version: versionOf(read.version), left: read.left_running };
    },
    initialData: { bots: [] } as Waits,
    staleTime: Infinity,
    // a `replied` row ends nothing the stream could miss (its reply is in the chat), and a `stopped` one stays until a
    // Retry, a newer message or its task's end, each of which sends its own `bot_status` change
    refetchInterval: (q) =>
      q.state.data?.left?.length || q.state.data?.bots.some((b) => b.state !== 'replied' && b.state !== 'stopped') ? WAITS_BACKSTOP_MS : false,
    enabled: !!id,
  });

export interface ProposalResult {
  status_code?: number;
  error?: string | null;
  outcome_unknown?: boolean;
  completed_steps?: number[];
  failed_steps?: number[];
  unknown_steps?: number[];
}

export interface Proposal {
  id: string;
  summary: string;
  description?: string;
  method?: string;
  path?: string;
  body?: Record<string, unknown>;
  status: 'pending' | 'running' | 'done' | 'failed' | 'canceled' | 'expired' | 'outcome_unknown' | 'invalidated' | 'withdrawn';
  by_name?: string;
  /** The other button's words when turning it down has a name ("Keep open" for a close). */
  decline?: string;
  /** What the card lists for its owner alone: the sub-tasks a comment's close closes too, or the file by name. */
  listed?: string[];
  result?: ProposalResult | null;
}

/** An assistant action proposal: the confirm card a message points to with `refs.action`. */
export const proposalQuery = (aid: string) =>
  queryOptions({
    queryKey: proposalKey(aid),
    queryFn: async ({ signal }) => (await api.get<{ action: Proposal }>(`/api/v2/assistant/actions/${enc(aid)}`, { signal })).action,
  });

/* This client's card shows each line of an Inbox Rules card (`proposalSteps` in Message.tsx), and a value a tap answers
   with once (`shown_once`, a new API token); the server refuses a confirm of either from a client that does not say so. */
const SHOWN = { shown: ['inbox_rules', 'shown_once'] };

/** A value a card's tap answers with once (a new API token: backend/assistant.py SHOWN_ONCE). The server keeps it
 * nowhere, so neither does this tab: not in the query cache or the action's result, only here until the card that was
 * tapped takes it (`takeShownOnce`) to show it once. */
export interface ShownOnce {
  token?: string;
  label?: string;
  expires_at?: string;
}
const shownOnce = new Map<string, ShownOnce>();

export function takeShownOnce(aid: string): ShownOnce | null {
  const once = shownOnce.get(aid) ?? null;
  shownOnce.delete(aid);
  return once;
}

export async function decideProposal(aid: string, yes: boolean): Promise<Proposal> {
  const { action, shown_once } = await api.post<{ action: Proposal; shown_once?: ShownOnce }>(
    `/api/v2/assistant/actions/${enc(aid)}/${yes ? 'confirm' : 'cancel'}`,
    yes ? SHOWN : {},
  );
  if (shown_once?.token) shownOnce.set(aid, shown_once);
  queryClient.setQueryData(proposalKey(aid), action);
  return action;
}

export async function reconcileProposal(
  aid: string,
  resolution: 'check' | 'acknowledge_done' | 'acknowledge_failed' = 'check',
): Promise<Proposal> {
  const { action } = await api.post<{ action: Proposal }>(`/api/v2/assistant/actions/${enc(aid)}/reconcile`, { resolution });
  queryClient.setQueryData(proposalKey(aid), action);
  return action;
}

/* ---------------------------------------------------------------- sending */

export interface Send {
  /** The conversation (a thread id; for Tico, the person's assistant room). */
  id: string;
  variant: Variant;
  text: string;
  files?: File[];
  /** The page it was written on (`from_page`, backend/page_owners.py check_from). */
  from?: FromPage | null;
  /** The Agent bar's: sent to the sender's DM with exactly this agent, which the server finds (or makes) as it writes
      (`/threads/dm/messages`, `to_dm`), never to a thread named by the id the page holds. */
  toDm?: string;
  /** With `toDm`: the server wrote to another thread than the one shown (the DM is new, or another one now); the
      chat shows that one from here on. */
  onMoved?: (thread: string) => void;
  /** With `toDm`: the send failed (any refusal or fault, the DM changed under it included); nothing of it stays in the
      timeline. */
  onFailed?: (e: unknown) => void;
  me: string;
  /** The message box it was written in (its draft's id): its words go back there if the page loads again before it is sent. */
  box?: string;
  /** Retry: the failed row to send again in its place. */
  retry?: string;
  /** A reply: the message it answers (`in_reply_to`), and its quote shown on the pending row. Threads only: Tico's own
      chat takes no reply. */
  replyTo?: string;
  quote?: ReplyQuote | null;
  /** A task's chat: the person's words are a task comment (POST /api/v2/tasks/{task}/comments), which reaches only whom
      it addresses; with `to`, the agent whose session it is written to, which wakes it. A reply goes to its author
      instead, as a Reply does. Files go as a thread message (a comment, which wakes nobody): with `to` it takes none. */
  task?: TaskSend;
  /** The view of the task's thread the chat shows: the pending row goes there. */
  view?: TimelineView | null;
  /** A reply to a message of a sub-thread under the chat's thread (an older task's): posted in that thread, by the
      thread route, never as a task comment; its pending row still shows in the chat. */
  under?: string;
}


/** What Retry sends again of a pending row (ChatMessage.resend): its request, less what tells the page about it. Its
    Idempotency-Key is kept by the row's id (`sendKeys`). */
export interface Resend {
  request: Omit<Send, 'onMoved' | 'onFailed' | 'retry'>;
}

/** Where a task's chat sends: the task, and the agent whose session it is (`to`). */
export interface TaskSend {
  id: string;
  to?: string;
}

type Sent = ChatMessage | { message?: ChatMessage } | { comment?: ChatMessage } | { hold?: unknown } | { held: unknown };

/** `/threads/dm/messages`: the sender's DM with `to_dm`, found or made by the server as it writes (thread_api DM_ADDRESS). */
const DM_ADDRESS = 'dm';

/** A thread message as every sender here writes it: its words, the page it was written on, and, sent to an agent's DM
    by owner (`toDm`), that agent. */
const messageBody = (text: string, from: FromPage | null | undefined, toDm?: string) => ({
  text,
  refs: from ? { from_page: from } : {},
  ...(toDm && { to_dm: toDm }),
});

/** The server looked up the DM a `to_dm` message meant, and it was not the same one by the time it wrote (409). */
const dmChanged = (e: unknown) => e instanceof ApiError && e.code === 'dm_changed';
export const isDmChanged = dmChanged;

function post(s: Send, idempotencyKey: string): Promise<Sent> {
  const files = s.files ?? [];
  const opts = { idempotencyKey };
  if (s.variant === 'tico') {
    // one of the person's other threads with Tico names itself; Main, the room, goes as before (the server's default)
    const thread = s.id !== queryClient.getQueryData(ticoRoomQuery.queryKey) ? s.id : undefined;
    if (!files.length) return api.post<Sent>('/api/v2/assistant/messages', { text: s.text, ...(s.from && { from_page: s.from }), ...(thread && { thread }) }, opts);
    const f = new FormData();
    f.set('text', s.text);
    if (s.from) f.set('from_page', JSON.stringify(s.from));
    if (thread) f.set('thread', thread);
    for (const file of files) f.append('files', file);
    return api.post<Sent>('/api/v2/uploads/assistant/messages', f, opts);
  }
  const reply = s.replyTo ? { in_reply_to: s.replyTo } : {};
  // a session message goes to its agent; a reply goes to whom it answers, never both (the server refuses both)
  const to = s.task?.to && !s.replyTo ? s.task.to : undefined;
  if (s.task && !s.under && to && files.length) {
    const form = new FormData();
    form.set('to', to);
    form.set('text', s.text);
    for (const file of files) form.append('files', file);
    return operation('POST /api/v2/uploads/tasks/{tid}/comments', { path: { tid: s.task.id }, body: form }, opts);
  }
  if (s.task && !s.under && !files.length) {
    const body = { text: s.text, ...(to && { to }), ...reply };
    return api.post<Sent>(`/api/v2/tasks/${enc(s.task.id)}/comments`, body, opts);
  }
  const where = s.toDm ? DM_ADDRESS : enc(s.under ?? s.id);
  if (!files.length) {
    const body = { ...messageBody(s.text, s.from, s.toDm), ...reply };
    return api.post<Sent>(`/api/v2/threads/${where}/messages`, body, opts);
  }
  const f = new FormData();
  f.set('text', s.text);
  if (s.replyTo) f.set('in_reply_to', s.replyTo);
  if (s.from) f.set('from_page', JSON.stringify(s.from));
  if (s.toDm) f.set('to_dm', s.toDm);
  for (const file of files) f.append('files', file);
  return api.post<Sent>(`/api/v2/uploads/threads/${where}/messages`, f, opts);
}

/** The posted message, or null when the server held it (a hold has no id). */
const answerOf = (r: Sent): ChatMessage | null => {
  const m = 'message' in r && r.message ? r.message : 'comment' in r && r.comment ? r.comment : (r as ChatMessage);
  return m && typeof m.id === 'string' ? m : null;
};

/**
 * A message to an agent from a page that is not its chat (Mail's box, an outside thread's box): to
 * the sender's DM with exactly that agent, which the server finds (or makes with this message) as it writes
 * (`/threads/dm/messages`, `to_dm`, the Agent bar's path and checks). `from` says the page, and what is open there as
 * a pointer {kind, id}. Resolves with the message, whose thread is where it went, or null when it was held.
 */
export async function sendToDm(agent: string, text: string, from: FromPage): Promise<ChatMessage | null> {
  const send = () => api.post<Sent>(`/api/v2/threads/${DM_ADDRESS}/messages`, messageBody(text, from, agent), { idempotencyKey: newId() });
  // the DM changed between the server's lookup and its write (`dm_changed`): sent again, it is looked up again
  const sent = answerOf(await send().catch((e: unknown) => (dmChanged(e) ? send() : Promise.reject(e))));
  // the chat that shows it reads again: the agent's DM as its address names it (made now, maybe), and its timeline
  const thread = sent?.conversation_id || sent?.thread_id;
  void queryClient.invalidateQueries({ queryKey: keys.threads.chat(chatAddress(agent, 'agent')) });
  if (thread) void queryClient.invalidateQueries({ queryKey: timelineKey(thread) });
  return sent;
}

/** A rule's break as the server keeps it now, put in every chat read that shows its message (its task's chat, the
    chat itself, any view of them), so the message reads the same wherever it is drawn again. */
async function keepBreak(b: RuleBreak): Promise<void> {
  // a read begun before the answer would land after it with the break as it was: it is dropped, never shown
  // only the chats whose read holds this break: another chat's read, still loading, is left to finish
  const holds = (d: unknown) => !!(d as Timeline | undefined)?.pages?.some((p) => p.messages?.some((m) => m.rule_breaks?.some((x) => x.id === b.id)));
  const timelines = {
    predicate: (q: { queryKey: readonly unknown[]; state: { data: unknown } }) => q.queryKey[0] === 'thread' && q.queryKey[2] === 'timeline' && holds(q.state.data),
  };
  await queryClient.cancelQueries(timelines);
  const swap = (m: ChatMessage) => (m.rule_breaks?.some((x) => x.id === b.id) ? { ...m, rule_breaks: m.rule_breaks.map((x) => (x.id === b.id ? b : x)) } : m);
  queryClient.setQueriesData<Timeline>(timelines, (d) =>
    d?.pages ? { ...d, pages: d.pages.map((p) => (p.messages ? { ...p, messages: p.messages.map(swap) } : p)) } : d,
  );
  // the rule's tally and list on the Rules page, and, for a block, the ask it took off Needs you and its task
  void queryClient.invalidateQueries({ queryKey: ['rules', 'breaks', b.rule_id] });
  void queryClient.invalidateQueries({ queryKey: ['flow'] });
  if (b.task_id) void queryClient.invalidateQueries({ queryKey: keys.tasks.detail(b.task_id) });
}

/** "Yes, block" (`block`) or "Don't block" (`pass`) a Warn rule's break, with an optional note (POST
    /api/v2/rule-breaks/{id}/answer). Resolves with the break as it is now; a refusal (not yours, already answered,
    switched off) rejects with the server's words. */
export async function answerRuleBreak(id: string, answer: 'block' | 'pass', note?: string): Promise<RuleBreak> {
  const text = note?.trim();
  const r = await api.post<{ break: RuleBreak }>(`/api/v2/rule-breaks/${enc(id)}/answer`, { answer, ...(text ? { note: text } : {}) }, { idempotencyKey: newId() });
  await keepBreak(r.break);
  return r.break;
}

/** Take back your answer to a break, within 24 hours (POST /api/v2/rule-breaks/{id}/undo): the question shows again. */
export async function undoRuleBreak(id: string): Promise<RuleBreak> {
  const r = await api.post<{ break: RuleBreak }>(`/api/v2/rule-breaks/${enc(id)}/undo`, {}, { idempotencyKey: newId() });
  await keepBreak(r.break);
  return r.break;
}

/** Take back what your reply to a Human approval counted as (POST /api/v2/approvals/{message_id}/undo): the OK waits
    on you again. Every open chat shows "Taken back" from the server's message update (live/patch.ts), as it shows the
    verdict. A task that already left that stage rejects with the server's words, and nothing moves back. */
export async function undoApproval(messageId: string): Promise<void> {
  const r = await operation('POST /api/v2/approvals/{message_id}/undo', { path: { message_id: messageId }, body: {} }, { idempotencyKey: newId() });
  void queryClient.invalidateQueries({ queryKey: ['flow'] });
  if (r.task?.id) void queryClient.invalidateQueries({ queryKey: keys.tasks.detail(r.task.id) });
}

/** Take back the @s of a message of yours, once answered elsewhere (backend/thread_edits.py withdraw_mentions): it
    stays, marked withdrawn, and leaves every Inbox it was in. Every view of its thread shows it at once; the stream
    tells everyone else. */
export async function withdrawMentions(m: Pick<ChatMessage, 'id'>): Promise<void> {
  const r = await operation('POST /api/v2/messages/{message_id}/withdraw', { path: { message_id: m.id } }, { idempotencyKey: newId() });
  const at = r.withdrawn_at ?? new Date().toISOString();
  // A sub-thread's message shows in its root's timeline too: every timeline holding the row gets the mark.
  for (const [key, d] of queryClient.getQueriesData<Timeline>({ queryKey: ['thread'] })) {
    if (key[2] !== 'timeline' || !d?.pages.some((page) => page.messages.some((x) => x.id === m.id))) continue;
    const pages = d.pages.map((page) => (page.messages.some((x) => x.id === m.id) ? { ...page, messages: page.messages.map((x) => (x.id === m.id ? { ...x, withdrawn_at: at } : x)) } : page));
    queryClient.setQueryData<Timeline>(key, { ...d, pages });
  }
}

const withRows = (d: Timeline | undefined, fn: (rows: ChatMessage[]) => ChatMessage[]): Timeline | undefined => {
  if (!d?.pages.length) return d;
  const first = d.pages[0] as TimelinePage;
  const messages = fn(first.messages);
  return messages === first.messages ? d : { ...d, pages: d.pages.with(0, { ...first, messages }) };
};

const markRow = (tmp: string, state: Pick<ChatMessage, 'pending' | 'sendError'>) => (rows: ChatMessage[]) =>
  rows.some((m) => m.id === tmp) ? rows.map((m) => (m.id === tmp ? { ...m, ...state } : m)) : rows;

const failedSend = (error: unknown) => ({
  pending: 'failed' as const,
  sendError: error instanceof ApiError && error.status >= 400 ? error.message : undefined,
});

/**
 * Show the message at once, send it, and swap in the server's row. The stream's echo may land first: the pending row
 * gives way to it (installConversationLive) and the answer then adds nothing, so it never shows twice. A failure keeps
 * the row, marked "Not sent", for Retry; a held message is marked "Held". Resolves with the real message, or null.
 */
/** What a message says of its page: what is open there (a doc, a mail) goes only to Tico, which acts with the person's
    own rights; any other chat's members may not read it, so they are told the page alone. Every send passes here. */
const pageFor = (s: Send): FromPage | null => (!s.from ? null : s.variant === 'tico' ? s.from : { page: s.from.page, label: s.from.label });

/** The thread a `toDm` send was written to, when it is not the one the chat shows. */
const movedTo = (s: Send, real: ChatMessage) => !!s.toDm && !!(real.conversation_id || real.thread_id) && (real.conversation_id || real.thread_id) !== s.id;

/**
 * The Idempotency-Key of each send not yet taken, by its pending row: Retry of a "Not sent" message sends it under the
 * key it was first sent with, so a send whose answer never came (a dropped connection, a gateway's 5xx after the write)
 * lands once, never twice. A refusal (4xx) is saved under its key and wrote nothing: that key is dropped, and the next
 * Retry has a fresh one, or it would only replay the refusal.
 */
const sendKeys = new Map<string, string>();

/**
 * The sends whose outcome under their key is unknown: an attempt failed with no answer (a 5xx, or the connection). It may
 * have landed; a later 4xx (the thread archived meanwhile, whose replay checks access again) says nothing of that, so
 * such a key is never dropped: Retry once the thread is open again lands once.
 */
const ambiguous = new Set<string>();

/** Whether the server answered `e` with a refusal: it wrote nothing, and saved that answer under the key. */
const refusedOutright = (e: unknown) => e instanceof ApiError && e.status >= 400 && e.status < 500;

/* Sends the server has not taken, by their timeline (its key's hash) and pending row: a failed one is drawn from here
   too, so a read of the timeline again (a 409's) never takes its words, its files or its Retry away. One leaves when the
   server takes it, or when the person signs out. */
const unsent = new Map<string, Map<string, ChatMessage>>();
const failedRows = new Map<string, ChatMessage[]>();
const unsentListeners = new Set<() => void>();
const NONE: ChatMessage[] = [];

/* The sends whose words are kept in this browser too (drafts.ts keepUnsentWords): one that failed, until it is sent,
   and one with no answer after STUCK_MS. */
const STUCK_MS = 15_000;
const stuck = new Set<string>();

function keepWords(timeline: string, sent: Send | undefined): void {
  if (!sent?.box) return;
  const rows = [...(unsent.get(timeline)?.values() ?? [])].filter((m) => stuck.has(m.id) && m.resend?.request.box === sent.box);
  keepUnsentWords(sent.me, sent.box, rows.flatMap((m) => m.body || []).join('\n\n'));
}

function keepUnsent(timeline: string, tmp: string, row: ChatMessage | null): void {
  const rows = unsent.get(timeline) ?? new Map<string, ChatMessage>();
  const sent = (row ?? rows.get(tmp))?.resend?.request;
  if (row) rows.set(tmp, row);
  else rows.delete(tmp);
  if (rows.size) unsent.set(timeline, rows);
  else unsent.delete(timeline);
  const failed = [...rows.values()].filter((m) => m.pending === 'failed');
  if (failed.length) failedRows.set(timeline, failed);
  else failedRows.delete(timeline);
  if (row?.pending === 'failed') stuck.add(tmp);
  else if (!row) stuck.delete(tmp);
  keepWords(timeline, sent);
  for (const fn of [...unsentListeners]) fn();
}

function clearUnsent(): void {
  unsent.clear();
  failedRows.clear();
  sendKeys.clear();
  ambiguous.clear();
  stuck.clear();
  for (const fn of [...unsentListeners]) fn();
}

const onUnsent = (fn: () => void) => {
  unsentListeners.add(fn);
  return () => void unsentListeners.delete(fn);
};

/** The sends to a timeline (`id`, its `view`) that failed and wait for Retry: the chat draws each one, whether or not a
    read of the timeline still holds it. */
export function useUnsent(id: string, view?: TimelineView | null): ChatMessage[] {
  const timeline = hashKey(timelineKey(id, view));
  return useSyncExternalStore(
    onUnsent,
    () => failedRows.get(timeline) ?? NONE,
    () => NONE,
  );
}

/** `rows` (oldest first) with each failed send not among them put in by its time. */
export function withUnsent(rows: ChatMessage[], failed: ChatMessage[]): ChatMessage[] {
  const missing = failed.filter((f) => !rows.some((m) => m.id === f.id));
  if (!missing.length) return rows;
  const out = [...rows];
  for (const f of missing) {
    const at = out.findIndex((m) => (m.created_at ?? '') > (f.created_at ?? ''));
    out.splice(at < 0 ? out.length : at, 0, f);
  }
  return out;
}

/** The pending row `id` of the timeline `key`: one the server has not taken, kept here though a read of the timeline
    again dropped it, else as the timeline holds it. */
const pendingRow = (key: readonly unknown[], id: string): ChatMessage | undefined =>
  unsent.get(hashKey(key))?.get(id) ?? queryClient.getQueryData<Timeline>(key)?.pages.flatMap((p) => p.messages).find((m) => m.id === id);

/** Why a send waits for Retry, if it failed. sendMessage also resolves null for a send a company rule held. */
export function sendFailure(id: string, tmp: string, view?: TimelineView | null): string | undefined {
  const row = unsent.get(hashKey(timelineKey(id, view)))?.get(tmp);
  return row?.pending === 'failed' ? row.sendError || 'Not sent. Try again.' : undefined;
}

export async function sendMessage(given: Send): Promise<ChatMessage | null> {
  // Retry sends the row's own request (kept on the row, so it goes when the row does) under its kept key: one that
  // reached the server before its answer was lost is written once, whatever the box aims at by then
  const kept = given.retry ? pendingRow(timelineKey(given.id, given.view), given.retry)?.resend : undefined;
  const { onMoved, onFailed } = given;
  const request: Resend['request'] = kept ? kept.request : (({ onMoved: _m, onFailed: _f, retry: _r, ...rest }) => rest)({ ...given, from: pageFor(given) });
  const s: Send = { ...request, onMoved, onFailed, ...(given.retry && { retry: given.retry }) };
  const tmp = s.retry ?? `tmp:${newId()}`;
  const idempotencyKey = sendKeys.get(tmp) ?? newId();
  sendKeys.set(tmp, idempotencyKey);
  const timeline = hashKey(timelineKey(s.id, s.view));
  const epoch = sessionEpoch();
  const row: ChatMessage = {
    id: tmp,
    thread_id: s.under ?? s.id,
    conversation_id: s.under ?? s.id,
    sender_id: s.me,
    body: s.text,
    created_at: new Date().toISOString(),
    refs: {
      ...(s.from && { from_page: s.from }),
      ...(s.files?.length && { attachments: s.files.map((f, i) => ({ id: `${tmp}:${i}`, name: f.name, content_type: f.type })) }),
    },
    pending: 'sending',
    resend: { request },
    ...(s.files?.length && { files: s.files }),
    ...(s.replyTo && { in_reply_to: s.replyTo, reply_to: s.quote ?? { id: s.replyTo } }),
  };
  if (!s.toDm) keepUnsent(timeline, tmp, row);
  const waiting = setTimeout(() => {
    if (!unsent.get(timeline)?.has(tmp)) return;
    stuck.add(tmp);
    keepWords(timeline, request);
  }, STUCK_MS);
  try {
    const answer = await write<Sent>({
      key: timelineKey(s.id, s.view),
      optimistic: (d: Timeline | undefined) => withRows(d, (rows) => [...rows.filter((m) => m.id !== tmp), row]),
      send: (key) => post(s, key),
      settle: (d: Timeline | undefined, answer: Sent) => {
        const real = answerOf(answer);
        if (!real) return withRows(d, markRow(tmp, { pending: 'held' }));
        // written elsewhere (`toDm`): this timeline keeps nothing of it; the chat switches to that thread (below)
        if (movedTo(s, real)) return withRows(d, (rows) => rows.filter((m) => m.id !== tmp && m.id !== real.id));
        if (!d) return d;
        const has = d.pages.some((p) => p.messages.some((m) => m.id === real.id));
        const out = withRows(d, (rows) => rows.filter((m) => m.id !== tmp));
        return has ? out : withRows(out, (rows) => [...rows, real]);
      },
      // A failed send is not taken back: it stays, marked, so the words are not lost. The Agent bar's goes, its words
      // back in its box (`onFailed`).
      revert: (d: Timeline | undefined, error) => withRows(d, s.toDm ? (rows) => rows.filter((m) => m.id !== tmp) : markRow(tmp, failedSend(error))),
      offline: 'hold',
      idempotencyKey,
    });
    sendKeys.delete(tmp);
    ambiguous.delete(tmp);
    keepUnsent(timeline, tmp, null);
    const real = answerOf(answer);
    if (real && movedTo(s, real)) s.onMoved?.(real.conversation_id ?? real.thread_id ?? '');
    if (real) {
      const target = real.conversation_id ?? real.thread_id ?? s.under ?? s.id;
      void queryClient.invalidateQueries({ queryKey: waitsKey(rootOf(target)), exact: true });
    }
    return real;
  } catch (e) {
    const refused = refusedOutright(e);
    // The Agent bar keeps no failed row (`revert`): its words go back into its box (`onFailed`), for Send again
    if (s.toDm) {
      sendKeys.delete(tmp);
      ambiguous.delete(tmp);
      s.onFailed?.(e);
      return null;
    }
    // signed out meanwhile: nothing of it is kept for whoever signs in next, its words for its own sender alone
    if (sessionEpoch() !== epoch) {
      if (s.box) keepUnsentWords(s.me, s.box, s.text);
      return null;
    }
    if (!refused) ambiguous.add(tmp);
    else if (!ambiguous.has(tmp)) sendKeys.delete(tmp);
    keepUnsent(timeline, tmp, { ...(unsent.get(timeline)?.get(tmp) ?? row), ...failedSend(e) });
    return null;
  } finally {
    clearTimeout(waiting);
  }
}


/* ---------------------------------------------------------------- read marks */

const marked = new Map<string, number>();

/** Read up to `seq`. The highest mark wins on the server too, so only a higher one is sent. The timelines held for the
    thread take the new mark too, so a page opened again from them does not count what was read as new. A DM read
    leaves the menu's Dots (Catch up's `dms`) at once; the stream's `read` reads Catch up's count again after it. */
export function markRead(id: string, seq: number): void {
  if ((marked.get(id) ?? 0) >= seq) return;
  marked.set(id, seq);
  const caughtUp = keys.threads.catchUp();
  const caught = queryClient.getQueryData<{ dms?: { id: string }[] }>(caughtUp);
  const dms = caught?.dms;
  const dm = !!dms?.some((m) => m.id === id);
  if (dms && dm) {
    // a read of the count already out may be from before this one: it would land with the DM still in the Dots
    void queryClient.cancelQueries({ queryKey: caughtUp, exact: true });
    queryClient.setQueryData(caughtUp, { ...caught, dms: dms.filter((m) => m.id !== id) });
  }
  for (const [key, d] of queryClient.getQueriesData<Timeline>({ queryKey: timelineKey(id) })) {
    const first = d?.pages[0];
    if (!first || (first.read_marks?.[id] ?? 0) >= seq) continue;
    queryClient.setQueryData<Timeline>(key, { ...d, pages: d.pages.with(0, { ...first, read_marks: { ...first.read_marks, [id]: seq } }) });
  }
  api.post(`/api/v2/threads/${enc(id)}/read`, { seq }).catch(() => {
    if (marked.get(id) === seq) marked.delete(id);
    // not read after all: the Dots show it again from the server's count
    if (dm) void queryClient.invalidateQueries({ queryKey: caughtUp, exact: true });
  });
}

/* ---------------------------------------------------------------- live */

/** What happened on a thread since its page opened, as the stream says it: a count of its messages, and of each agent's
    job and run changes (queued, started, ended), by `bot:<id>`. A page that reads more than the timeline (a task's
    sessions, an agent's run) reads again when these move. Kept only while something reads it. */
export interface ThreadActivity {
  messages: number;
  runs: Record<string, number>;
}
export const activityKey = (id: string) => ['thread', id, 'activity'] as const;
export const activityQuery = (id: string) =>
  queryOptions({
    queryKey: activityKey(id),
    queryFn: () => queryClient.getQueryData<ThreadActivity>(activityKey(id)) ?? { messages: 0, runs: {} },
    initialData: { messages: 0, runs: {} } as ThreadActivity,
    staleTime: Infinity,
  });

/** A thread's messages and its agents' job and run changes (by `bot:<id>`, with the state each moved to) as the stream brings them, for a page that
    keeps more than the timeline current from them (a task's sessions); `readAgain` reads a key again at most once a
    second, after a read of it already out. Returns the unsubscribe. */
export function watchThread(
  thread: string,
  on: {
    messages: (batch: ThreadMessage[], readAgain: (key: QueryKey) => void) => void;
    runs: (changes: { bot: string; state?: string }[], readAgain: (key: QueryKey) => void) => void;
  },
): () => void {
  const readAgain = (key: QueryKey) => refetchSoon(key, true, true);
  const offMessages = onTopic<ThreadMessage>('messages', (batch) => on.messages(batch, readAgain));
  const offRuns = onTopic<RunEvent>('runs', (batch) => {
    const changes = batch.flatMap((d) => (d.conversation_id === thread && d.bot_id && !d.output ? [{ bot: `bot:${d.bot_id}`, state: d.state }] : []));
    if (changes.length) on.runs(changes, readAgain);
  });
  return () => {
    offMessages();
    offRuns();
  };
}

function stir(cid: string, fn: (a: ThreadActivity) => ThreadActivity): void {
  if (!queryClient.getQueryCache().find({ queryKey: activityKey(cid), exact: true })) return;
  queryClient.setQueryData<ThreadActivity>(activityKey(cid), (a) => fn(a ?? { messages: 0, runs: {} }));
}

interface RunEvent {
  run_id?: string;
  conversation_id?: string;
  bot_id?: string;
  state?: string;
  /** When the change happened (the stream's own field): a `running` state's is when its run started. */
  at?: string;
  started_at?: string;
  /** `held`: a reply step of a bot org rules apply to, without its words (backend/events.py _held_signal). */
  output?: { kind?: string; compact?: boolean; held?: boolean; label?: string; payload?: { text?: string; final?: boolean; delta_kind?: string } };
}
interface ThreadEvent {
  kind?: string;
  thread_id?: string;
  bots?: BotWait[];
  left_running?: LeftRunning[];
  version?: number;
}
interface MessageEvent {
  id?: string;
  conversation_id?: string;
  thread_id?: string;
  message?: ChatMessage;
}

const END_WAIT_MS = 2000;
/** Runs first seen while their reply may be being typed: those words would start mid-sentence, so the row waits for the
    reply's next piece (a thought, a tool call, a whole message) before it draws words again. Its row shows what it
    does meanwhile. */
const late = new Set<string>();

const resetConversationSession = () => {
  marked.clear();
  late.clear();
};
onConnectionStatus((s) => {
  if (s === 'signed-out') {
    resetConversationSession();
    clearUnsent();
    roots.clear();
  }
});
onPatchReset(resetConversationSession);

function setRuns(cid: string, fn: (runs: LiveRun[]) => LiveRun[]): void {
  const was = queryClient.getQueryData<LiveRun[]>(liveKey(cid)) ?? [];
  const next = fn(was);
  if (next !== was) queryClient.setQueryData(liveKey(cid), next);
}

/** A run already under way when its view opened (its snapshot, GET .../execution): drawn as the stream would have drawn
    it, so the stream's next pieces carry on from there. When the stream already has it, only its start is added. */
export function seedRun(cid: string, r: LiveRun): void {
  const wasLate = late.delete(r.run);
  setRuns(cid, (runs) => {
    const i = runs.findIndex((x) => x.run === r.run);
    if (i < 0) return [...runs, r];
    const had = runs[i] as LiveRun;
    // A mid-sentence delta arrived before the session snapshot and left a text-free placeholder: fill it from the snapshot.
    if (wasLate && had.parts.length === 0 && !had.typing && (r.parts.length > 0 || r.typing))
      return runs.with(i, { ...had, parts: r.parts, typing: r.typing, doing: r.doing, label: r.label, since: had.since ?? r.since });
    // the stream's row stays; it takes the snapshot's start when it has none (its `running` change came before the
    // view opened)
    return r.since && !had.since ? runs.with(i, { ...had, since: r.since }) : runs;
  });
}

/** A run its view drew from a snapshot that has since ended without the stream saying so: its row goes. */
export function dropRun(cid: string, run: string): void {
  late.delete(run);
  setRuns(cid, (runs) => (runs.some((x) => x.run === run && !x.ended) ? runs.filter((x) => x.run !== run) : runs));
}

/** The step the live row names while the model thinks (the bot status's own word, backend/thread_bot_status.py). */
export const THINKING = 'Thinking';
/** The step the live row names while a reply under an org rule's check is written: its words show once delivered. */
export const CHECKING_REPLY = 'Checking reply';
/** The step a row first seen mid-reply names until the reply's next piece. */
export const WRITING = 'Writing a reply';

/** One run's state change or piece of output, as the server's live reply joins them (backend/turns.py reply_parts). A
    run whose start came before the view opened gets its row from its first output: a tool call or a thought says what
    it does, a whole message is never mid-sentence, and a reply already being typed waits for its next piece. */
export function stepRun(runs: LiveRun[], d: RunEvent): LiveRun[] {
  const run = d.run_id;
  if (!run) return runs;
  const i = runs.findIndex((r) => r.run === run);
  const r = runs[i];
  const out = d.output;
  if (!out) {
    if (d.state === 'leased' || d.state === 'running') {
      // when it started: the event's own word, else a `running` change's time; a run seeded from its snapshot keeps
      // the snapshot's start
      const since = d.started_at || (d.state === 'running' ? d.at : undefined);
      // its start is seen: whatever it types next is from the beginning
      late.delete(run);
      if (r) return since && !r.since && !r.ended ? runs.with(i, { ...r, since }) : runs;
      if (!d.bot_id) return runs;
      return [...runs, { run, bot: `bot:${d.bot_id}`, parts: [], typing: null, doing: 'think', ended: false, ...(since && { since }) }];
    }
    if (r && !r.ended && d.state && d.state !== 'input') {
      late.delete(run);
      return runs.with(i, { ...r, ended: true });
    }
    return runs;
  }
  // a compact delta is a thought: the reply's own words always come whole (backend/events.py _live_text)
  const thought = out.kind === 'delta' && (!!out.compact || out.payload?.delta_kind === 'thought');
  const words = out.kind === 'delta' && !thought;
  const piece = out.kind === 'tool' || (out.kind === 'message' && !out.compact);
  if (!r) {
    if (!d.bot_id || !(thought || words || piece || out.held)) return runs;
    const row: LiveRun = { run, bot: `bot:${d.bot_id}`, parts: [], typing: null, doing: 'work', ended: false };
    if (!words || out.held) return stepRun([...runs, row], d);
    late.add(run);
    return [...runs, { ...row, label: WRITING }];
  }
  if (out.held) return r.doing === 'work' && r.label === CHECKING_REPLY ? runs : runs.with(i, { ...r, doing: 'work', label: CHECKING_REPLY });
  // a thought, a tool call or a whole message ends a stretch of words: what is typed next starts afresh
  if (thought || piece) late.delete(run);
  if (thought) return r.doing === 'think' && r.label === THINKING ? runs : runs.with(i, { ...r, doing: 'think', label: THINKING });
  if (words && late.has(run)) return r.doing === 'work' && r.label === WRITING ? runs : runs.with(i, { ...r, doing: 'work', label: WRITING });
  const text = String(out.payload?.text ?? '');
  let next: LiveRun;
  if (words) {
    next = { ...r, typing: (r.typing ?? '') + text, doing: 'type' };
  } else if (out.kind === 'message' && !out.compact) {
    let parts = r.parts;
    const last = parts[parts.length - 1];
    if (out.payload?.final) {
      if (text.trim()) parts = [text];
    } else if (r.typing !== null) parts = [...parts, text.trim() ? text : r.typing];
    else if (text.trim() && last?.trim() !== text.trim()) parts = [...parts, text];
    next = { ...r, parts, typing: null, doing: 'type' };
  } else if (out.kind === 'tool') {
    // a call starting carries its label ("Filing a task"); one ending keeps the last
    next = { ...r, parts: r.typing !== null ? [...r.parts, r.typing] : r.parts, typing: null, doing: 'work', label: out.label || r.label };
  } else return runs;
  return runs.with(i, next);
}

/** The bots the thread waits on, as the server lists them now (what the chat draws, replying.ts), unless a newer read
    already landed. */
export function setWaits(cid: string, bots: BotWait[], version?: number, left?: LeftRunning[]): void {
  queryClient.setQueryData<Waits>(waitsKey(cid), (was) => (was && older(was.version, version) ? was : { bots, version: versionOf(version), left }));
}

/** What the live row says: its pieces and what is being typed, a blank line between. */
export const liveText = (r: LiveRun) =>
  [...r.parts, r.typing ?? ''].map((p) => p.trim()).filter(Boolean).join('\n\n');

/** One line of a run's activity as its live row's drawer lists it: a tool call by its label, or a stretch of thinking
    or of writing the reply (a run of such steps is one line). */
export interface RunLine {
  seq: number;
  what: string;
  at: string;
  /** A tool call's line: only such a line takes a failed status. */
  call?: boolean;
  failed?: boolean;
}

/** A run's activity so far (GET /api/v2/runs/{run_id}/steps): its newest lines, how many tool calls it made, and the
    step to read on from. */
export interface RunActivity {
  lines: RunLine[];
  calls: number;
  after: number;
  lastAt?: string;
}

/** How many of a run's newest lines its drawer keeps. */
const RUN_LINES = 30;
/** The most pages one read of a run's steps follows (200 steps each). */
const RUN_PAGES = 5;
const FAILED = new Set(['failed', 'error', 'cancelled', 'canceled', 'declined', 'interrupted']);

/** A page of compact steps folded onto the lines held: tool calls by label (a call's later updates carry none; a failed
    one marks its call), a thought or the reply's words as one line per stretch. Nothing of a step's contents is kept. */
export function foldSteps(held: RunActivity, steps: readonly { seq: number; kind: string; created_at: string; compact?: boolean; label?: string; status?: string }[]): RunActivity {
  let lines = held.lines;
  let calls = held.calls;
  let after = held.after;
  let lastAt = held.lastAt;
  for (const s of steps) {
    after = Math.max(after, s.seq);
    if (s.created_at) lastAt = s.created_at;
    const last = lines[lines.length - 1];
    let what: string | null = null;
    if (s.kind === 'tool') {
      if (s.label) {
        calls += 1;
        what = s.label;
      } else if (s.status && FAILED.has(s.status) && last?.call) {
        lines = lines.with(lines.length - 1, { ...last, failed: true });
        continue;
      }
    } else if (s.kind === 'delta') what = s.compact ? THINKING : WRITING;
    else if (s.kind === 'message') what = WRITING;
    else if (s.kind === 'error') what = 'Hit an error';
    if (what === null) continue;
    // a stretch of thinking or writing is one line, at its newest step
    if (last && last.what === what && (what === THINKING || what === WRITING)) lines = lines.with(lines.length - 1, { ...last, seq: s.seq, at: s.created_at });
    else lines = [...lines, { seq: s.seq, what, at: s.created_at, ...(s.kind === 'tool' && { call: true }) }];
  }
  return { lines: lines.slice(-RUN_LINES), calls, after, ...(lastAt && { lastAt }) };
}

export const runActivityKey = (run: string) => ['runs', run, 'activity'] as const;

/** A run's activity for its live row's drawer, read only while the drawer is open: each read goes on from the newest
    step held, so a running run's refresh reads only what is new. */
export const runActivityQuery = (run: string) =>
  queryOptions({
    queryKey: runActivityKey(run),
    queryFn: async ({ signal }): Promise<RunActivity> => {
      let held = queryClient.getQueryData<RunActivity>(runActivityKey(run)) ?? { lines: [], calls: 0, after: 0 };
      for (let n = 0; n < RUN_PAGES; n++) {
        const page = await operation('GET /api/v2/runs/{run_id}/steps', { path: { run_id: run }, query: { after: held.after, limit: 200 } }, { signal });
        held = foldSteps(held, page.steps);
        if (page.next_after == null) break;
      }
      return held;
    },
    retry: false,
  });

/** Ask an agent's running turn, or what a finished one left running, to stop (POST /api/v2/bots/{bot}/stop), naming the run the person saw so a newer one is
    not stopped by mistake. Rejects with the server's refusal (only a person who manages the agent may). */
export async function stopRun(bot: string, run: string): Promise<void> {
  await api.post(`/api/v2/bots/${enc(bot.replace(/^bot:/, ''))}/stop`, { run_id: run }, { idempotencyKey: newId() });
}

/**
 * Retry a wake whose run stopped before replying (POST /api/v2/wakes/{wake_id}/retry), with the stopped run its status
 * row named. The server claims it once per stopped run, so a second press, whatever its key, queues nothing. Each press
 * has its own Idempotency-Key: a refusal (a paused agent) is saved under its key, and a later press once that lifts must
 * not replay it. Whatever the answer, the thread's status is read again: a Retry moves the row to up next, a refusal
 * that says the wake moved on takes it away. Rejects with the server's refusal.
 */
export async function retryWake(thread: string, wake: string, run: string): Promise<void> {
  try {
    await operation('POST /api/v2/wakes/{wake_id}/retry', { path: { wake_id: wake }, body: { retry_id: run } }, { idempotencyKey: newId() });
  } finally {
    void queryClient.invalidateQueries({ queryKey: waitsKey(rootOf(thread)), exact: true });
  }
}

/** The signed-in person's actor id, from the cache. */
export const meId = () => queryClient.getQueryData<{ id?: string }>(keys.me())?.id;

let installed = false;

/** The conversation's own live patchers; once, from the first Conversation mounted. */
export function installConversationLive(): void {
  if (installed) return;
  installed = true;
  onTopic<RunEvent>('runs', (batch) => {
    for (const d of batch) {
      const cid = d.conversation_id;
      const run = d.run_id;
      if (cid && d.bot_id && !d.output) {
        const bot = `bot:${d.bot_id}`;
        stir(cid, (a) => ({ ...a, runs: { ...a.runs, [bot]: (a.runs[bot] ?? 0) + 1 } }));
      }
      if (!cid || !run) continue;
      const was = queryClient.getQueryData<LiveRun[]>(liveKey(cid))?.find((x) => x.run === run);
      setRuns(cid, (runs) => stepRun(runs, d));
      const now = queryClient.getQueryData<LiveRun[]>(liveKey(cid))?.find((x) => x.run === run);
      // Its reply, posted as the run ends, may come a moment later: the row waits for it, then goes.
      if (now?.ended && !was?.ended)
        setTimeout(() => setRuns(cid, (runs) => (runs.some((x) => x.run === run) ? runs.filter((x) => x.run !== run) : runs)), END_WAIT_MS);
    }
  });
  onTopic<ThreadEvent>('threads', (batch) => {
    for (const e of batch) {
      if (e.kind !== 'bot_status' || !e.thread_id) continue;
      // a stream that follows the conversation, not the thread, is told only that they moved: an open chat reads them
      if (e.bots) setWaits(e.thread_id, e.bots, e.version, e.left_running);
      else {
        const key = waitsKey(e.thread_id);
        if (queryClient.getQueryCache().find({ queryKey: key, exact: true })) refetchSoon(key, true, true);
      }
    }
  });
  onTopic<MessageEvent>('messages', (batch) => {
    const me = meId();
    for (const e of batch) {
      const m = e.message;
      const cid = e.conversation_id ?? e.thread_id;
      if (cid) stir(cid, (a) => ({ ...a, messages: a.messages + 1 }));
      if (!m || !cid) continue;
      // The posted reply takes its live row's place in the same frame: a run's reply, or a post it made with a tool
      // (its run in `by_run`, which wins over a `turn_id` its caller wrote, as the server reads them).
      const turn = m.refs?.by_run || m.refs?.turn_id;
      if (typeof turn === 'string' && turn) {
        late.delete(turn);
        for (const id of new Set([cid, m.thread_id, m.conversation_id])) if (id) setRuns(id, (runs) => (runs.some((r) => r.run === turn) ? runs.filter((r) => r.run !== turn) : runs));
      }
      // My own message echoed before its POST answered: the pending row gives way now, so it never shows twice.
      if (me && m.sender_id === me) {
        for (const id of new Set([cid, m.thread_id, m.conversation_id])) {
          if (!id) continue;
          // every view of the thread that holds the pending row (a task's comments, an agent's session)
          for (const [key] of queryClient.getQueriesData<Timeline>({ queryKey: timelineKey(id) }))
            queryClient.setQueryData<Timeline>(key, (d) => withRows(d, (rows) => {
              const i = rows.findIndex((x) => x.pending === 'sending' && (x.body ?? '') === (m.body ?? ''));
              return i < 0 ? rows : rows.toSpliced(i, 1);
            }));
        }
      }
    }
  });
  // The stream starts again from now: every live row goes (a run still working draws its bot status row until its next
  // piece starts its row again), and no run stays waiting for a piece it may never send.
  onTopic('reset', () => {
    late.clear();
    for (const [key, runs] of queryClient.getQueriesData<LiveRun[]>({ queryKey: ['thread'] }))
      if (key[2] === 'live' && runs?.length) queryClient.setQueryData(key, []);
  });
}

/* ---------------------------------------------------------------- outline */

export interface OutlinePrompt {
  id: string;
  created_at: string;
  text: string;
  task?: { id: string; title: string } | null;
}

/** The people's prompts in a chat, oldest first, past the loaded pages (up to 500). */
export const outlineQuery = (id: string) =>
  queryOptions({
    queryKey: ['thread', id, 'outline'] as const,
    queryFn: async ({ signal }) =>
      (await api.get<{ prompts?: OutlinePrompt[] }>(`/api/v2/conversations/${enc(id)}/outline`, { signal })).prompts ?? [],
    staleTime: 0,
  });

/* ---------------------------------------------------------------- a Slack thread a message came from */

/** Where in Slack a message was said, and an agent that reads that channel (the server reads it as that agent). */
export interface SlackPlace {
  bot: string;
  channel: string;
  thread: string;
}

/** Whether a message came in from Slack. Every writer stores the channel and the message's time there (`refs.slack`:
    backend/modules/channels/slack/slack_gateway.py refs_for adds a link, the agent it went to and more; backend/modules/channels/slack/slack_threads.py, a linked
    channel, stores only `channel`, `ts` and `team`). */
export function fromSlack(m: Pick<ChatMessage, 'refs'>): boolean {
  const s = m.refs?.slack;
  return typeof s?.channel === 'string' && !!s.channel && typeof s.ts === 'string' && !!s.ts;
}

/** A message that came in from Slack (`refs.slack`, backend/modules/channels/slack/slack_gateway.py refs_for): its thread, read as the agent
    it was routed to. Null when the message did not come from Slack or names no agent. */
export function slackPlaceOf(m: Pick<ChatMessage, 'refs'>): SlackPlace | null {
  const s = m.refs?.slack;
  const routing = m.refs?.routing as { recipients?: { bot?: unknown }[] } | undefined;
  const bot = routing?.recipients?.find((r) => typeof r.bot === 'string' && r.bot)?.bot as string | undefined;
  const thread = typeof s?.thread_ts === 'string' && s.thread_ts ? s.thread_ts : typeof s?.ts === 'string' ? s.ts : '';
  if (!bot || typeof s?.channel !== 'string' || !s.channel || !thread) return null;
  return { bot: bot.replace(/^bot:/, ''), channel: s.channel, thread };
}

/** One Slack message (backend/messaging.py _slack_message). */
export type SlackLine = SlackMessage;

quietRoot('slackThread');

/** The Slack thread, oldest first (up to 100). The server gives it to the owner only. Read when opened. */
export const slackThreadQuery = ({ bot, channel, thread }: SlackPlace) =>
  queryOptions({
    queryKey: ['slackThread', bot, channel, thread] as const,
    queryFn: async ({ signal }) =>
      (
        await api.get<SlackThread>(
          `/api/v2/messaging/bots/${enc(bot)}/slack-thread?${new URLSearchParams({ channel, thread_ts: thread }).toString()}`,
          { signal },
        )
      ).messages ?? [],
  });

/** A file's facts for its chip and preview: the same read and cache entry as Files' (`['files', 'info', id]`). */
export interface FileFacts {
  id: string;
  title: string;
  name: string | null;
  mime: string | null;
  library_kind?: string;
  size: number | null;
  version?: number;
  /** A page's signed address to show its current version live from (backend/files.py `info`). */
  visual_src?: string | null;
  /** Its current version is a page app (backend/page_apps.py): framed sealed, with its bridge. */
  visual_app?: boolean;
}
export const fileFactsQuery = (id: string) =>
  queryOptions({
    queryKey: ['files', 'info', id],
    queryFn: () => api.get<{ file: FileFacts }>(`/api/v2/files/${enc(id)}/info`).then((r) => r.file),
    staleTime: 60_000,
    retry: false,
  });

/** The most of a page read for its card; a longer page is its chip. */
const PAGE_MAX = 256 * 1024;

/** A page's HTML made safe for its small live preview in a message (lib/safeFrame), once per read; null when it is
    longer than a card reads or safeFrame refuses it. Read once; a page is not edited under it. */
export const pageTextQuery = (url: `/api/${string}`) =>
  queryOptions({
    queryKey: ['files', 'page-text', url, PAGE_MAX],
    queryFn: async ({ signal }) => {
      const read = await rangeText(url, PAGE_MAX, { signal });
      return read.truncated ? null : safeFrame(read.text);
    },
    staleTime: Infinity,
    retry: transient,
  });

/** How many times a Word or Excel preview that is not there yet is asked for again, and the first wait (it doubles). */
const PREVIEW_TRIES = 10;
const PREVIEW_WAIT = 2_000;
/** The server's answer while its worker is still making the preview (backend/media.py preview_html). */
const PENDING = 202;

/** A Word or Excel file's preview (backend/office_preview.py, at the file's `/preview`), made safe as a page's is; null
    when safeFrame refuses it. The server makes it a moment after the file arrives and answers 202 until then, so only
    that is asked again (from 2 s apart up to 30 s, about four minutes in all); a 404 (none, and none coming) settles at
    once. */
export const officePreviewQuery = (url: `/api/${string}`) =>
  queryOptions({
    queryKey: ['files', 'office-preview', url, PAGE_MAX],
    queryFn: async ({ signal }) => {
      const read = await rangeText(url, PAGE_MAX, { signal });
      return read.truncated ? null : safeFrame(read.text);
    },
    staleTime: Infinity,
    retry: (tries, e) => transient(tries, e) || (tries < PREVIEW_TRIES && e instanceof ApiError && e.status === PENDING),
    retryDelay: (tries, e) => Math.min((e instanceof ApiError && e.status === PENDING ? PREVIEW_WAIT : 1000) * 2 ** tries, 30_000),
  });

/* ---------------------------------------------------------------- an agent's tasks (StatusDots) */

/** A task row as the status dots read it: GET /api/v2/tasks brief rows (done_at once set; turn: whose turn it is,
    its state, and `running` on an agent's turn while it runs). */
export interface DotTask {
  id: string;
  number?: number | null;
  title: string;
  status: string;
  pipeline_id?: string | null;
  owner_id?: string | null;
  requester_id?: string | null;
  assignee_id?: string | null;
  created_at?: string;
  updated_at: string;
  done_at?: string | null;
  snoozed?: boolean;
  turn?: { state?: string; who?: string | null; running?: boolean } | null;
}
export interface DotTaskList {
  tasks: DotTask[];
  cursor?: string;
  next_after?: string | null;
}

/** The roles a set is read by: an agent's tasks are the ones it owns, is assigned or asked for; a person's (Tico's
    dots) the ones they asked for. */
export type DotRole = 'owner' | 'assignee' | 'requester';
export const dotRoles = (who: string): readonly DotRole[] => (who.startsWith('human:') ? ['requester'] : ['owner', 'assignee', 'requester']);

/** How many pages a list reads before it leaves the rest. */
const TASK_PAGES = 50;

/**
 * A task list page after page (each names the next with `next_after`, passed back as `after`) in one cache entry,
 * until there is no next page. The first page's `cursor` stays: the stream's changes after it apply again, which is
 * harmless.
 */
async function taskPages(params: Record<string, string | number>, signal: AbortSignal): Promise<DotTaskList> {
  const read = (after?: string) => {
    const q = new URLSearchParams(Object.entries({ ...params, links: false }).map(([k, v]) => [k, String(v)]));
    if (after) q.set('after', after);
    return api.get<DotTaskList>(`/api/v2/tasks?${q}`, { signal });
  };
  const first = await read();
  let tasks = first.tasks;
  let after = first.next_after;
  for (let n = 1; after && n < TASK_PAGES; n++) {
    const page = await read(after);
    const seen = new Set(tasks.map((t) => t.id));
    tasks = [...tasks, ...page.tasks.filter((t) => !seen.has(t.id))];
    after = page.next_after;
  }
  return { ...first, tasks, next_after: null };
}

/* Both reads sit under the tasks lists, so the stream's tasks events read them again (live/patch.ts). They name the
   actor by id, never `me`, and send exact: one the server does not know answers 422, never every task. The default
   snooze filter leaves snoozed tasks out, and a snooze starting or ending moves them out and back live. */

/** The open tasks `who` has in one role, every page. */
export const openTasksQuery = (role: DotRole, who: string) => {
  const params = { [role]: who, status: 'open', exact: 'true', brief: 'true', limit: 200 };
  return queryOptions({ queryKey: keys.tasks.list(params), queryFn: ({ signal }) => taskPages(params, signal) });
};

/** The 20 tasks `who` most recently finished in one role: the chat's ✓ lines. */
export const doneTasksQuery = (role: DotRole, who: string) => {
  const params = { [role]: who, status: 'done', sort: 'finished', exact: 'true', brief: 'true', limit: 20 };
  return queryOptions({
    queryKey: keys.tasks.list(params),
    queryFn: ({ signal }) => {
      const q = new URLSearchParams(Object.entries({ ...params, links: false }).map(([k, v]) => [k, String(v)]));
      return api.get<DotTaskList>(`/api/v2/tasks?${q}`, { signal });
    },
  });
};

