import { keepPreviousData, queryOptions, type QueryKey } from '@tanstack/react-query';
import { answered, ApiError, api, operation, toError, type OperationAnswer, type OperationInput } from '@/api/client';
import type { PagePublished, PageShown, TaskDetail, TaskDetailChild, TaskDetailEvent, TaskLinkView, TaskRequirement, TaskResult } from '@/api/schema';
import { asksGone, keys, meQuery, queryClient, quietRoot, readLanded, readStarts, write } from '@/data';
import { newId } from '@/lib/ids';
import { timelineQuery } from '@/conversation';
import { flowQuery, flowSnoozedAsksQuery, leaveNeedsYou, pipelinesQuery, settleNeedsYou } from '@/features/tasks/routing';
import type { TaskFileResult, TaskFileView } from '@/api/schema';

/* One open task: its detail (GET /api/v2/tasks/{tid}, kept current by the stream under keys.tasks.detail), the files
   and pages it shows (under the detail key, re-read when the stream says its files changed), the stages it can move
   to. Every change is a write shown first. */

// Flow's root is registered by features/tasks (its reads never read again just for a page opening): registering it
// here too, after that module, would put its minute back.
quietRoot('pipelines');

const enc = encodeURIComponent;
const taskPath = (id: string) => `/api/v2/tasks/${enc(id)}` as const;
/* Outside the v2 contract, so on `api`: a session's execution, a file's meta and a page version's text, a task's links
   and readers, a mail message, and the access, key and Tools-chat grants (no api_v2 mark on their routes; access
   requests are kept internal on purpose, test_openapi_v2). A file upload is a form the contract does not describe. */

/** The task as this view holds it: the task row (with its chat and links) and what its detail adds, flat, so a live
    patch of the row lands. */
export type TaskData = TaskDetail['task'] & {
  runs: NonNullable<TaskDetail['runs']>;
  parent: TaskDetail['parent'];
  children: TaskChild[];
  can_comment: boolean;
  /** Whether the person may message an agent's session on it (POST .../comments `to`). */
  can_direct: boolean;
  /** One row per agent on the task, the holder first: each opens its session view (`session=` on the timeline). */
  sessions: TaskSession[];
  mover: boolean;
  /** Whether the reader may close it now, as the server's close decides (task_calls.can_work). */
  can_close: boolean;
  /** The agent Tico stopped that this task is the notice for, when the person may release it; else null. */
  stopped_agent: NonNullable<TaskDetail['stopped_agent']> | null;
  /** The task's note (a legal matter's case in brief): the task read carries it, the schema does not name it yet. */
  note?: string | null;
  /** Its history as the task read gives it (Comments draws its lines among the messages). */
  events?: TaskDetailEvent[];
  /** Whether its chat is its own thread (else its owner's main chat): the chat opens on it without reading the
      thread first. Undefined on a copy made before the read said. */
  own_thread?: boolean;
  /** The conversation `own_thread` was said of: the read's own. A copy whose conversation moved since holds no word. */
  own_thread_of?: string | null;
};

/** An agent on the task with its session view; `last_seq`, the newest message that view shows (null before one). */
export type TaskSession = NonNullable<TaskDetail['sessions']>[number];

/** A sub-task the reader may open (GET /api/v2/tasks/{tid} `children`); a check's `role` says a second review. */
export type TaskChild = TaskDetailChild;

function flat(d: TaskDetail): TaskData {
  return {
    ...d.task,
    runs: d.runs ?? [],
    parent: d.parent ?? null,
    children: d.children ?? [],
    can_comment: d.can_comment ?? false,
    can_direct: d.can_direct ?? false,
    sessions: d.sessions ?? [],
    mover: d.mover ?? false,
    can_close: d.can_close ?? false,
    stopped_agent: d.stopped_agent ?? null,
    events: d.events ?? [],
    own_thread: d.own_thread,
    own_thread_of: d.task.conversation_id ?? null,
  };
}

/** The task read's word on whether its conversation is its own thread, while it still names the conversation that
    word was said of; undefined otherwise (a copy made before the read said, or a task moved to another room since).
    A hint until the thread's own read lands, which then says. */
export const ownThreadHint = (t: Pick<TaskData, 'conversation_id' | 'own_thread' | 'own_thread_of'> | undefined): boolean | undefined =>
  t?.conversation_id && typeof t.own_thread === 'boolean' && t.own_thread_of === t.conversation_id ? t.own_thread : undefined;

/** What a person types in the address: a task's number (412) or its id. The server reads `#412` as a number. */
export const refOf = (param: string): string => (/^\d+$/.test(param) ? `#${param}` : param);

/** `view: 'detail'`: the task alone. Its chat reads the thread's timeline and its run /execution, so the comments,
    messages and runs the full read adds would be read only to be dropped here. */
async function readTask(ref: string, signal?: AbortSignal): Promise<TaskData> {
  const n = readStarts();
  const t = flat(await operation('GET /api/v2/tasks/{tid}', { path: { tid: ref }, query: { view: 'detail' } }, { signal }));
  readLanded(t.id, n, ref);
  return t;
}

/** The address's task to its id. Reading it fills the detail too, so the page draws from one read. */
export const taskRefQuery = (param: string) =>
  queryOptions({
    queryKey: taskRefKey(param),
    queryFn: async ({ client, signal }) => {
      const t = await readTask(refOf(param), signal);
      client.setQueryData(keys.tasks.detail(t.id), t);
      // The canonical route uses the number. Old links may first resolve by id or include a leading #.
      const canonical = String(t.number ?? t.id);
      if (canonical !== param) client.setQueryData(taskRefKey(canonical), t.id);
      if (t.id !== param && t.id !== canonical) client.setQueryData(taskRefKey(t.id), t.id);
      return t.id;
    },
    retry: (n, e) => !(e instanceof ApiError && (e.status === 403 || e.status === 404)) && n < 1,
  });

const taskRefKey = (param: string) => ['tasks', 'ref', param] as const;

export const taskDetailQuery = (id: string | undefined) =>
  queryOptions({
    queryKey: keys.tasks.detail(id ?? ''),
    queryFn: ({ signal }) => readTask(id ?? '', signal),
    enabled: !!id,
  });

/** One agent's run on the task as its session view shows it (GET /api/v2/tasks/{tid}/execution?agent=): its state and
    its words for it ("Saved — queued", "Stopped"), or null when it has none. */
export interface SessionRun {
  state: string;
  label: string;
  bot_id: string;
  /** Its run, while one is under way, and the reply it has written so far: all of it, and its pieces in order (a
      tool call's label, or text; the last text piece may still be being written) (backend/turns.py reply_parts). */
  attempt_id?: string | null;
  text?: string;
  parts?: { kind: string; text: string }[];
  /** When its run started, while one is under way: its working line counts the minutes from it. */
  started_at?: string | null;
}
export const sessionRunQuery = (task: string, agent: string) =>
  queryOptions({
    queryKey: [...keys.tasks.detail(task), 'execution', agent] as const,
    queryFn: async ({ signal }) =>
      (await api.get<{ execution: SessionRun | null }>(`${taskPath(task)}/execution?agent=${enc(agent)}`, { signal })).execution,
  });

/** The task's files, pages first, each at its current version alone (GET /api/v2/tasks/{tid}/files?versions=latest):
    what a task's tabs, Details and cards read. A file's earlier versions are `taskFileVersionsQuery`'s. */
export const taskFilesQuery = (id: string) =>
  queryOptions({
    queryKey: [...keys.tasks.detail(id), 'files'] as const,
    queryFn: async ({ signal }) => (await operation('GET /api/v2/tasks/{tid}/files', { path: { tid: id }, query: { all: true, versions: 'latest' } }, { signal })).files,
  });

/** One of the task's files with its versions (GET /api/v2/tasks/{tid}/files?file=): an open file's version list. Under
    the files key, so whatever re-reads the task's files re-reads this too. Undefined when the task no longer holds it. */
export const taskFileVersionsQuery = (id: string, file: string) =>
  queryOptions({
    queryKey: [...keys.tasks.detail(id), 'files', 'versions', file] as const,
    queryFn: async ({ signal }) =>
      (await operation('GET /api/v2/tasks/{tid}/files', { path: { tid: id }, query: { all: true, file } }, { signal })).files.find((f) => f.id === file) ?? null,
  });

/** One version of a file's name, size and type, without its bytes (GET /api/v2/files/{fid}/meta?v=<n>): a version
    a task's listing no longer reaches. A version never changes once written. */
export const fileMetaQuery = (file: string, n: number) =>
  queryOptions({
    queryKey: ['files', 'meta', file, n] as const,
    queryFn: ({ signal }) => api.get<{ name: string; content_type: string; size?: number | null }>(`/api/v2/files/${enc(file)}/meta?v=${n}`, { signal }),
    staleTime: Infinity,
  });

/** One version of a page as its text (GET /api/v2/files/{fid}?v=<n>). A version never changes once written. */
export const pageVersionQuery = (file: string, n: number) =>
  queryOptions({
    queryKey: ['page-versions', file, n] as const,
    queryFn: async ({ signal }) => String(await api.get<unknown>(`/api/v2/files/${enc(file)}?v=${n}`, { signal })),
    staleTime: Infinity,
  });

/** Ended tasks can stay in retired pipelines, which the shared pipeline list filters out. */
export const retiredStagesQuery = (id: string) =>
  queryOptions({
    queryKey: [...pipelinesQuery.queryKey, 'stages', id] as const,
    queryFn: async ({ signal }) => (await operation('GET /api/v2/pipelines/{pipeline_id}', { path: { pipeline_id: id } }, { signal })).pipeline.stages,
  });

/* ---------------------------------------------------------------- writes */

type Fields = Partial<TaskData>;

/** Every query this task shows in: its detail and each list holding it. */
function shownIn(id: string): QueryKey[] {
  const lists = queryClient
    .getQueriesData<{ tasks?: { id: string }[] }>({ queryKey: ['tasks', 'list'] })
    .filter(([, d]) => d?.tasks?.some((t) => t.id === id))
    .map(([k]) => k);
  return [keys.tasks.detail(id), ...lists];
}

/** Changes the task wherever a key holds it: the detail itself, or a row of a list. */
const patch =
  (id: string, fields: Fields | ((t: TaskData) => Fields)) =>
  (cur: unknown): unknown => {
    const put = <T extends { id: string }>(t: T): T => (t.id === id ? { ...t, ...(typeof fields === 'function' ? fields(t as unknown as TaskData) : fields) } : t);
    if (!cur || typeof cur !== 'object') return cur;
    const list = cur as { tasks?: { id: string }[] };
    if (Array.isArray(list.tasks)) return { ...list, tasks: list.tasks.map(put) };
    return put(cur as { id: string });
  };

/** The server's answer in place of what was shown: the task as it is now. */
const settled = (id: string) => (cur: unknown, answer: TaskResult) => patch(id, answer.task as Fields)(cur);

function change(id: string, fields: Fields | ((t: TaskData) => Fields), send: (idem: string) => Promise<TaskResult>): Promise<TaskResult> {
  return write<TaskResult>({ key: shownIn(id), optimistic: patch(id, fields), send, settle: settled(id) });
}

/** A field edit (POST /api/v2/tasks/{tid}) under the write's key. */
type TaskUpdate = OperationInput<'POST /api/v2/tasks/{tid}'>['body'];
const update = (id: string, body: TaskUpdate, idem: string) => operation('POST /api/v2/tasks/{tid}', { path: { tid: id }, body }, { idempotencyKey: idem });

export const renameTask = (id: string, title: string) => change(id, { title }, (idem) => update(id, { title }, idem));

/** `due` is a day (YYYY-MM-DD) or null to clear it. The old app sets 5 PM local on that day. */
export function setTaskDue(id: string, due: string | null) {
  const at = due ? new Date(`${due}T17:00:00`).toISOString() : null;
  return change(id, { due_at: at }, (idem) => update(id, { due: at ?? '' }, idem));
}

export const tagTask = (id: string, labels: string[]) => change(id, { labels }, (idem) => update(id, { labels }, idem));

/** `to`: a stage's id, or next, done, closed or reopen. `why` moves it past what is missing. `undo` with reopen: a
 *  Close's own Undo, which gets the closed visit back (backend task_engine.move). */
export function moveTask(id: string, to: string, why?: string, undo?: boolean) {
  const pipelines = queryClient.getQueryData(pipelinesQuery.queryKey);
  const shown = (t: TaskData): Fields => {
    const stages = pipelines?.find((p) => p.id === t.pipeline_id)?.stages ?? queryClient.getQueryData(retiredStagesQuery(t.pipeline_id ?? '').queryKey);
    const stage = stages?.find((s) => s.id === to);
    if (stage && t.stage) return { stage_id: stage.id, stage: { ...t.stage, id: stage.id, name: stage.name, side: !!stage.side } };
    if (to === 'closed') return { status: 'closed' };
    if (to === 'done') return { status: 'done' };
    if (to === 'reopen') return { status: 'open' };
    return {};
  };
  return change(id, shown, (idem) =>
    operation('POST /api/v2/tasks/{tid}/move', { path: { tid: id }, body: { to, ...(why && { why }), ...(undo && { undo }) } }, { idempotencyKey: idem }),
  );
}

/** Snooze one ask for the person alone until `until` (POST /api/v2/needs-you/snooze, backend/inbox_marks.py): it leaves
    their Needs you and its count at once, and comes back then; the task, its stage and its bot do not change. The ask's
    id in Needs you is its task's visit and the requirement (waiting_on.ask_id). */
export async function snoozeAsk(id: string, rid: string, visit: string, until: string): Promise<void> {
  const undo = leaveNeedsYou(id, rid);
  try {
    await operation('POST /api/v2/needs-you/snooze', { body: { id: `${visit}:${rid}`, until } }, { idempotencyKey: newId() });
  } catch (e) {
    undo(); // refused: back as it was, then read again
    settleNeedsYou();
    throw e;
  }
  settleNeedsYou({ task: id, wait: rid });
  void queryClient.invalidateQueries({ queryKey: flowSnoozedAsksQuery.queryKey });
}

export const giveTask = (id: string, owner: string, setAnyway?: boolean) =>
  change(id, { owner_id: owner }, (idem) =>
    operation('POST /api/v2/tasks/{tid}/owner', { path: { tid: id }, body: { owner, ...(setAnyway && { set_anyway: true }) } }, { idempotencyKey: idem }),
  );

/** Release the agent Tico stopped that this task is the notice for (POST /api/v2/bots/{bot}/release): its queued work
    starts again, and the server closes this task. The card stays, busy, until the answer; the task is read again after. */
export async function releaseAgent(id: string, bot: string): Promise<unknown> {
  const done = await operation('POST /api/v2/bots/{bot}/release', { path: { bot }, body: {} }, { idempotencyKey: crypto.randomUUID() });
  // the server closes the notice: it leaves Needs you, its Dot with it, and Needs you is read again
  settleNeedsYou({ task: id, wait: null });
  void queryClient.invalidateQueries({ queryKey: keys.tasks.detail(id) });
  return done;
}

export const markDone = (id: string) =>
  change(id, { status: 'done' }, (idem) => operation('POST /api/v2/tasks/{tid}/done', { path: { tid: id }, body: {} }, { idempotencyKey: idem }));

/** `until`: an ISO time the task wakes at; null wakes it now (ui/app/task-props.ts snoozeMenu, Unsnooze). */
export const snoozeTask = (id: string, until: string | null) =>
  until
    ? change(id, { snoozed: true }, (idem) => operation('POST /api/v2/tasks/{tid}/snooze', { path: { tid: id }, body: { until } }, { idempotencyKey: idem }))
    : change(id, { snoozed: false, snooze: null }, (idem) => operation('POST /api/v2/tasks/{tid}/unsnooze', { path: { tid: id }, body: {} }, { idempotencyKey: idem }));

/** Approve or ask changes on one requirement. The row leaves Needs you at once and comes back if the server refuses.
    `shown` is the hash of what the person was shown (decisionShownQuery): an OK bound to it is given with it; null
    answers a stage's own OK, which has no grant, with the page version it was asked on (ui/app/decide.ts). */
/** The id an answer shows under while it is sent: the server's own takes its place (answeringOf). */
export const PENDING_ANSWER = 'pending';

export function answerAsk(id: string, rid: string, value: 'ok' | 'no', note?: string, shown?: string | null, key?: AnswerKey): Promise<TaskResult> {
  const me = queryClient.getQueryData(meQuery.queryKey)?.id ?? '';
  const answered = (t: TaskData): Fields => ({
    to_leave: (t.to_leave ?? []).map((r) =>
      r.requirement_id === rid ? { ...r, met: value === 'ok', may: [], answer: { id: PENDING_ANSWER, value, note: note ?? null, by: me, at: new Date().toISOString() } } : r,
    ),
    turn: t.turn?.requirement_id === rid ? null : t.turn,
  });
  // Needs you takes this ask out at once: the task, its Dot and the counts too once it was the task's last there; once
  // answered, it is read again (settleNeedsYou)
  const undo = leaveNeedsYou(id, rid);
  const answer = write<TaskResult>({
    key: shownIn(id),
    optimistic: patch(id, answered),
    send: (idem) =>
      value === 'ok' && shown
        ? operation('POST /api/v2/tasks/{tid}/asks/{requirement_id}/ok', { path: { tid: id, requirement_id: rid }, body: { shown_hash: shown } }, { idempotencyKey: idem })
        : sendAnswer(id, rid, value, note, idem, key),
    settle: settled(id),
  });
  void answer.then(
    () => settleNeedsYou({ task: id, wait: rid }),
    () => {
      undo(); // never sent, or refused: back as it was, then read again
      settleNeedsYou();
    },
  );
  return answer;
}

/** The version an answer on a page is given on, as the person sees it: `page_version` (`<file id>@<version>`, the whole
    submission's key for several pages) and the visit it is asked on (a document approval's, else the task's `visit`).
    Undefined for a requirement with no page. */
export type AnswerKey = { page_version: string; visit_id?: string };
export function answerKey(req: TaskRequirement | undefined, visit?: string | null): AnswerKey | undefined {
  const one = req?.approval?.file_id ?? req?.page?.file_id;
  const page = req?.approval?.page_version ?? req?.page?.page_version ?? (one ? `${one}@${req?.approval?.version ?? req?.page?.version}` : undefined);
  const on = req?.approval?.visit_id ?? visit;
  return page ? { page_version: page, ...(on && { visit_id: on }) } : undefined;
}

/* A plain answer: a stage's own OK (no grant) with the page version it was asked on, or changes asked with a note. A page
 * several people approve settles on its first answer, so a send back names the version the person saw (`key`, kept
 * when its form opened). */
function sendAnswer(id: string, rid: string, value: 'ok' | 'no', note: string | undefined, idem: string, key?: AnswerKey): Promise<TaskResult> {
  const held = queryClient.getQueryData<TaskData>(keys.tasks.detail(id));
  const on = key ?? answerKey(held?.to_leave?.find((r) => r.requirement_id === rid), held?.visit_id);
  return operation(
    'POST /api/v2/tasks/{tid}/asks/{requirement_id}/answer',
    { path: { tid: id, requirement_id: rid }, body: { value, ...(note && { note }), ...on } },
    { idempotencyKey: idem },
  );
}

type Named = { id: string; name?: string };
/** A rule's OK as it was asked (backend/org_rules.py ask_ok): the rule and every field that enforces it. */
export interface BoundRule {
  rule: string;
  version: number;
  text: string;
  who: { everyone?: boolean; all_bots?: boolean; groups?: Named[]; bots?: Named[]; people?: Named[] };
  with: { groups?: Named[]; bots?: Named[]; people?: Named[] };
  where: string[];
  if_broken: 'block' | 'escalate' | 'warn';
  reviewer: Named | null;
  exact_check: { kind: 'allow_list'; action: string; field: string; values: string[] } | { kind: 'max_usd'; action: string; field: string; max_usd: number } | null;
}

/** An outbound action's OK as it was asked (backend/outbound_actions.py `content`): the frozen action, exactly. */
export interface BoundAction {
  channel: string;
  operation: string;
  destination: string;
  payload: Record<string, unknown>;
}

/** What the decision binds Approve to (plan/approvals.html): the hash of exactly what was shown. An OK's own preview
    (GET /api/v2/oks/{rid}) gives it, or an email's (GET /api/v2/email/sends/{sid}, which the Email tab reads too).
    A stage's own OK has no grant (404): `hash` is null and Approve answers with the page version. `complete` is false
    when part of what it shows did not load, and Approve stays off. Read again at each new version of the task, so a
    change while it is open shows. `send` is the email the requirement shows: a stage's own OK that shows one is as
    complete as that email's preview, so Approve never sends an email the person could not read. `outbound`: the
    requirement shows an outbound action, whose OK always has a preview: without one (404) nothing is complete. */
export const decisionShownQuery = (task: string, rid: string, version: number, send?: string | null, outbound = false) =>
  queryOptions({
    queryKey: [...keys.tasks.detail(task), 'shown', rid, version, send ?? null, outbound] as const,
    queryFn: async ({ signal }): Promise<{ hash: string | null; complete: boolean; stage?: boolean; rule?: BoundRule; action?: BoundAction }> => {
      const shown = await operation('GET /api/v2/oks/{requirement_id}', { path: { requirement_id: rid } }, { signal }).catch((e: unknown) => {
        if (e instanceof ApiError && e.status === 404) return null;
        throw e;
      });
      if (!shown) {
        if (outbound) return { hash: null, complete: false };
        // no grant: a stage's own OK, about the task itself (a letter's, a webhook's, a rule's or any OK bound to one
        // thing has a grant and is read above)
        if (!send) return { hash: null, complete: true, stage: true };
        const mail = await queryClient.fetchQuery({ ...emailSendQuery(task, send), staleTime: 0 });
        return { hash: null, complete: mail.preview_complete };
      }
      // A rule's OK binds the rule and every field that enforces it: Approve waits until all of them are there to show.
      if (shown.subject.startsWith('rule:')) {
        const rule = shown.content as BoundRule | null;
        const whole = !!rule && typeof rule.text === 'string' && !!rule.who && !!rule.with && Array.isArray(rule.where) && !!rule.if_broken && 'reviewer' in rule && 'exact_check' in rule;
        return { hash: whole ? shown.shown_hash : null, complete: whole, ...(whole && { rule }) };
      }
      // An outbound action's OK binds the frozen action: Approve waits until its channel, operation, destination and
      // payload are all there to show.
      if (shown.subject.startsWith('outbound:')) {
        const action = shown.content as BoundAction | null;
        const whole =
          !!action &&
          typeof action.channel === 'string' &&
          typeof action.operation === 'string' &&
          typeof action.destination === 'string' &&
          !!action.payload &&
          typeof action.payload === 'object' &&
          !Array.isArray(action.payload);
        return { hash: whole ? shown.shown_hash : null, complete: whole, ...(whole && { action }) };
      }
      if (!shown.subject.startsWith('email_send:')) return { hash: shown.shown_hash, complete: true };
      const mail = await queryClient.fetchQuery({ ...emailSendQuery(task, shown.subject.slice(11)), staleTime: 0 });
      return { hash: mail.preview_complete ? (mail.shown_hash ?? null) : null, complete: mail.preview_complete && !!mail.shown_hash };
    },
    placeholderData: keepPreviousData,
  });

/** Request changes (plan/approvals.html): the request is answered `no` with the person's words, which marks it Changes
    asked and takes it out of Needs you until a new version. The server posts the words in the task's chat ("<Name> sent
    this back: <note>"), so the agent hears them once. */
export const requestChanges = (id: string, rid: string, note: string, key?: AnswerKey): Promise<TaskResult> => answerAsk(id, rid, 'no', note, undefined, key);

/** Take an answer back (POST /api/v2/answers/{aid}/undo): the task is read again, and Needs you with it. */
export async function undoAnswer(id: string, answer: string): Promise<TaskResult> {
  const r = await operation('POST /api/v2/answers/{answer_id}/undo', { path: { answer_id: answer }, body: {} });
  queryClient.setQueryData(keys.tasks.detail(id), settled(id)(queryClient.getQueryData(keys.tasks.detail(id)), r));
  void queryClient.invalidateQueries({ queryKey: ['flow'] });
  return r;
}

/* What the answer cannot patch in place (a relation named by number, a new subtask, a parent): sent, then the task is
   read again. */
const reread = (id: string) => queryClient.invalidateQueries({ queryKey: keys.tasks.detail(id) });

/** A person's answer to a ❓ from its card (POST /api/v2/tasks/{tid}/comments with `ask`): their reply on the task's
    chat to the agent that asked, which wakes it. The server sends it only while that ❓ is open (409 `answered` once
    it is not: one reply, however many taps), and it clears that ❓ alone. Resolves with the hold (its id and reason)
    when a company rule held the reply (nothing sent yet), else null. Sent, the ❓ leaves Needs you at once (its row,
    Dot and count, as an approval's answer does); refused, Needs you is read again. The task is read again either way.
    `key`: the request's identity, kept by a caller that sends the same answer again after a failure. */
export async function answerQuestion(task: string, question: string, text: string, key?: string): Promise<{ id: string; reason: string } | null> {
  let r: OperationAnswer<'POST /api/v2/tasks/{tid}/comments'>;
  try {
    r = await operation('POST /api/v2/tasks/{tid}/comments', { path: { tid: task }, body: { text, ask: question } }, { idempotencyKey: key ?? newId() });
  } catch (e) {
    settleNeedsYou();
    throw e;
  }
  void reread(task);
  // Sent: the comment. Held by a company rule: `held`, the hold, and no comment.
  if ('comment' in r && r.comment.id) {
    // the ❓ no longer waits on the task as read now either: what the page does next reads it before the new read lands
    queryClient.setQueryData<TaskData>(keys.tasks.detail(task), (t) => t && { ...t, waits: t.waits?.filter((w) => w.requirement_id !== question) });
    leaveNeedsYou(task, question);
    settleNeedsYou({ task, wait: question });
    return null;
  }
  void queryClient.invalidateQueries({ queryKey: ['flow'] });
  const held = 'comment' in r ? undefined : r.held;
  return { id: held?.id ?? '', reason: held?.reason ?? 'Held for review' };
}

/** The same answer to a ❓ in the person's 1:1 chat with the agent that asked (POST /api/v2/threads/{id}/messages with
    `ask`): their reply there, sent only while that ❓ is open (409 `answered` after), which clears it alone. Resolves
    with the hold when a company rule held it, else null; the chat and Needs you are read again, failed or not (a lost
    reply or a 409 `answered` must not leave the card standing). */
export async function answerInChat(thread: string, question: string, text: string): Promise<{ id: string; reason: string } | null> {
  try {
    const r = await operation('POST /api/v2/threads/{thread_id}/messages', { path: { thread_id: thread }, body: { text, ask: question } }, { idempotencyKey: newId() });
    // Held by a company rule: no message, its hold.
    const held = 'held' in r ? r.held : undefined;
    if (!('id' in r) || !r.id) return { id: held?.id ?? '', reason: held?.reason ?? 'Held for review' };
    // sent: the Agent bar's line to it goes now, and no read begun before brings it back
    void queryClient.cancelQueries({ queryKey: flowQuery.queryKey, exact: true });
    asksGone([question]);
    return null;
  } finally {
    void queryClient.invalidateQueries({ queryKey: timelineQuery(thread).queryKey });
    void queryClient.invalidateQueries({ queryKey: ['flow'] });
  }
}

/** A task as a person names it: its number (412, #412) or its id. */
const named = (other: string) => refOf(other.trim().replace(/^#/, ''));

/** The task a person named (its number or id) read again, wherever this view holds it. */
const rereadNamed = (other: string) => {
  const ref = other.trim().replace(/^#/, '');
  return queryClient.invalidateQueries({
    queryKey: ['tasks', 'detail'],
    predicate: (q) => q.queryKey[2] === ref || String((q.state.data as TaskData | undefined)?.number ?? '') === ref,
  });
};

/** Put a task (as a person names it) under `parent` as its subtask: both are read again, the one for its parent, the
    other for its subtasks. */
export async function setTaskParent(id: string, parent: string) {
  const r = await operation('POST /api/v2/tasks/{tid}/parent', { path: { tid: named(id) }, body: { parent: named(parent) } });
  await Promise.all([reread(r.task.id), rereadNamed(parent)]);
  return r;
}

export type RelationKind = 'related' | 'depends_on' | 'blocks';

/** Relate another task: related, depends_on (it is blocked by the other), or blocks (the other is blocked by it). */
export async function relateTask(id: string, other: string, kind: RelationKind, remove = false) {
  const r =
    kind === 'blocks'
      ? await operation('POST /api/v2/tasks/{tid}/relations', { path: { tid: named(other) }, body: { task: id, kind: 'depends_on', ...(remove && { remove }) } })
      : await operation('POST /api/v2/tasks/{tid}/relations', { path: { tid: id }, body: { task: named(other), kind, ...(remove && { remove }) } });
  await reread(id);
  return r;
}

/** A new task filed under this one, given to this one's owner until someone gives it on. */
export async function addSubtask(id: string, title: string, owner?: string | null) {
  const r = await operation('POST /api/v2/tasks', { body: { title, parent: named(id), ...(owner && { owner }) } });
  await rereadNamed(id);
  return r;
}

/** The card's paid shots the person was shown (their keys) marked reconciled (backend/paid_renders.py): they leave its
    Reconcile wait. */
export async function reconcileShots(id: string, shots: string[]) {
  const r = await operation('POST /api/v2/tasks/{tid}/shots/reconcile', { path: { tid: id }, body: { shots } });
  await reread(id);
  return r;
}

/** Ask a person or an agent for an OK, as a requirement of the stage. */
export async function askSomeone(id: string, to: string, line: string) {
  const version = queryClient.getQueryData<TaskData>(keys.tasks.detail(id))?.version;
  const r = await operation('POST /api/v2/tasks/{tid}/asks', { path: { tid: id }, body: { to, line, kind: 'ok', ...(version != null && { version }) } });
  queryClient.setQueryData(keys.tasks.detail(id), settled(id)(queryClient.getQueryData(keys.tasks.detail(id)), r));
  return r;
}

/** A page's file name from its title, as the old app made it. */
const pageName = (title: string) =>
  `${
    title
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, '-')
      .replace(/^-+|-+$/g, '')
      .slice(0, 60) || 'page'
  }.html`;

/** A new page on the task, from a title and its text (POST /api/v2/pages, as the task's related page). */
export async function newTaskPage(id: string, title: string, text: string): Promise<PagePublished> {
  const r = await operation('POST /api/v2/pages', { body: { title, text, task: id, as: 'related', name: pageName(title) } });
  await reread(id);
  return r;
}

/** The links the server answers with after a change (POST /api/v2/tasks/{tid}/links; the answer is not in the schema). */
type LinksAnswer = { links: TaskLinkView[] };
const withLinks = (cur: TaskData | undefined, links: (was: TaskLinkView[]) => TaskLinkView[]) => cur && { ...cur, links: links(cur.links ?? []) };

/** Add a link: it shows on the task at once, and the server's list replaces it. */
export function linkTask(id: string, url: string, title?: string) {
  const shown: TaskLinkView = { id: `pending:${url}`, kind: 'url', url, title: title ?? null, task_id: id, created_at: new Date().toISOString() };
  return write<LinksAnswer>({
    key: keys.tasks.detail(id),
    optimistic: (cur: TaskData | undefined) => withLinks(cur, (was) => [...was, shown]),
    send: (idem) => api.post<LinksAnswer>(`${taskPath(id)}/links`, { url, ...(title && { title }) }, { idempotencyKey: idem }),
    settle: (cur: TaskData | undefined, answer) => withLinks(cur, () => answer.links),
  });
}

/** Remove a link: it leaves the task once the server has taken it, and the server's list replaces the task's. */
export function dropLink(id: string, link: string) {
  return write<LinksAnswer>({
    key: keys.tasks.detail(id),
    wait: true,
    optimistic: (cur: TaskData | undefined) => withLinks(cur, (was) => was.filter((l) => l.id !== link)),
    send: (idem) => api.post<LinksAnswer>(`${taskPath(id)}/links`, { remove: link }, { idempotencyKey: idem }),
    settle: (cur: TaskData | undefined, answer) => withLinks(cur, () => answer.links),
  });
}

/* ---------------------------------------------------------------- Details' facts and the head's ⋯ (s58) */

import type { TaskMeeting } from '@/api/schema';

/** The detail's task as Details reads its facts: its goal, which the schema's task leaves out. */
export type TaskFacts = TaskData & { goal_id?: string | null };

/** Who may see it: its team, its team with its public text cleared to go outside, or only its people. */
export type Visible = 'team' | 'public' | 'private';
export const visibleOf = (t: Pick<TaskData, 'private' | 'visibility'>): Visible => (t.private ? 'private' : t.visibility === 'public' ? 'public' : 'team');

/** The meetings the task was in, newest first (GET /api/v2/tasks/{tid}/meetings). One the person may not read is none. */
export const taskMeetingsQuery = (id: string) =>
  queryOptions({
    queryKey: [...keys.tasks.detail(id), 'meetings'] as const,
    queryFn: async ({ signal }): Promise<TaskMeeting[]> => {
      try {
        const r = await operation('GET /api/v2/tasks/{tid}/meetings', { path: { tid: id }, query: { limit: 20 } }, { signal });
        return [...(r.meetings ?? [])].sort((a, b) => Date.parse(b.started_at) - Date.parse(a.started_at));
      } catch (e) {
        if (e instanceof ApiError && (e.status === 403 || e.status === 404)) return [];
        throw e;
      }
    },
  });

quietRoot('task-goal');

/** A goal's title, for the Goal fact (GET /api/v2/goals/{gid}). */
export const taskGoalQuery = (goal: string) =>
  queryOptions({
    queryKey: ['task-goal', goal] as const,
    queryFn: async ({ signal }) => (await operation('GET /api/v2/goals/{gid}', { path: { gid: goal } }, { signal })).goal.title,
  });

/** A field edit (POST /api/v2/tasks/{tid}): shown at once, the server's task in its place. */
const edit = (id: string, fields: Fields | ((t: TaskData) => Fields), body: TaskUpdate) => change(id, fields, (idem) => update(id, body, idem));

export const setTaskSize = (id: string, size: number) => edit(id, { size }, { size });

/** The people in one role, replacing who was in it; none takes the role off. */
export function setTaskRoles(id: string, role: string, people: string[]) {
  const shown = (t: TaskData): Fields => {
    const roles = { ...(t.roles ?? {}), [role]: people };
    if (!people.length) delete roles[role];
    return { roles };
  };
  return edit(id, shown, { roles: { [role]: people } });
}

/** A task's public title or summary: its words for people outside the team. */
export const setTaskPublic = (id: string, field: 'public_title' | 'public_summary', text: string) => edit(id, { [field]: text }, { [field]: text });

/** Team, Public or Private (ui/app/task-props.ts, Visible to). Out of private, then public, is two saves. */
export async function setTaskVisible(id: string, to: Visible) {
  const held = queryClient.getQueryData<TaskData>(keys.tasks.detail(id));
  const now = held ? visibleOf(held) : 'team';
  if (to === 'private') return edit(id, { private: true }, { private: true });
  if (now === 'private') {
    const r = await edit(id, { private: false }, { private: false });
    if (to === 'team') return r;
  }
  const visibility = to === 'public' ? 'public' : 'private';
  return edit(id, { visibility }, { visibility });
}

/** Who else sees a private task (POST /api/v2/tasks/{tid}/readers). */
type ReadersAnswer = { private: boolean; readers: string[] };
/** `readers` and `shared_with` are one list by two names: the cache keeps them the same. */
const withReaders = (cur: TaskData, readers: string[]): TaskData => ({ ...cur, readers, shared_with: readers });
export function setTaskReaders(id: string, add: string[], remove: string[]) {
  return write<ReadersAnswer>({
    key: keys.tasks.detail(id),
    optimistic: (cur: TaskData | undefined) => cur && withReaders(cur, [...new Set([...(cur.readers ?? []), ...add])].filter((r) => !remove.includes(r))),
    send: (idem) => api.post<ReadersAnswer>(`${taskPath(id)}/readers`, { add, remove }, { idempotencyKey: idem }),
    settle: (cur: TaskData | undefined, answer) => cur && { ...withReaders(cur, answer.readers), private: answer.private },
  });
}

/** To another pipeline: its stage `stage`, its first when left out. The server's task replaces what was shown. */
export const moveTaskTo = (id: string, pipeline: string, stage?: string, why?: string) =>
  change(id, {}, (idem) =>
    operation('POST /api/v2/tasks/{tid}/move', { path: { tid: id }, body: { to_pipeline: pipeline, ...(stage && { to: stage }), ...(why && { why }) } }, { idempotencyKey: idem }),
  );

/** To the trash, from which it can be restored; the lists that held it are read again. */
export async function deleteTask(id: string) {
  await operation('POST /api/v2/tasks/{tid}/delete', { path: { tid: id }, body: {} });
  void queryClient.invalidateQueries({ queryKey: ['tasks', 'list'] });
}

/* ---------------------------------------------------------------- a task's files and pages: add, link, remove, who sees */

/** One of the task's pages with what the reader may do to it (GET /api/v2/pages/{fid}): `can_manage` (archive) and
    `can_delete`. Its frame draws from the same read. */
export const pageShownQuery = (task: string, file: string) =>
  queryOptions({
    queryKey: [...keys.tasks.detail(task), 'page', file, 'shown'] as const,
    queryFn: ({ signal }) => operation('GET /api/v2/pages/{fid}', { path: { fid: file } }, { signal }),
  });

export interface PagePick {
  id: string;
  title: string;
}

/** Pages to link to a task (ui/app/task-pages.ts): the newest until something is typed, then the best matches. Only
    pages the person may write are offered. */
export const pagePickQuery = (q: string) =>
  queryOptions({
    queryKey: ['tasks', 'page-pick', q.trim()] as const,
    queryFn: async ({ signal }): Promise<PagePick[]> => {
      const text = q.trim();
      const rows = text
        ? (await operation('GET /api/v2/files/search', { query: { q: text, kind: 'page', limit: 20 } }, { signal })).results
        : (await operation('GET /api/v2/files', { query: { kind: 'page', limit: 8 } }, { signal })).files;
      return rows.filter((r) => r.may_write !== false).map((r) => ({ id: r.id, title: r.title }));
    },
    staleTime: 30_000,
  });

/** A file from the person's disk onto the task (POST /api/v2/tasks/{tid}/files); a name the task has adds a version. */
export async function uploadTaskFile(id: string, file: File): Promise<TaskFileResult> {
  const fd = new FormData();
  fd.append('file', file, file.name);
  // A form with the file: the contract describes this route's JSON body only, so it stays on `api`.
  const r = await api.post<TaskFileResult>(`${taskPath(id)}/files`, fd);
  await reread(id);
  return r;
}

/** Remove a file from the task's list (PATCH /api/v2/files/{fid} archived), or bring it back. It leaves at once. */
export async function archiveTaskFile(id: string, file: string, archived: boolean) {
  const r = await write<unknown>({
    key: taskFilesQuery(id).queryKey,
    optimistic: (cur: TaskFileView[] | undefined) => cur?.map((f) => (f.id === file ? { ...f, archived } : f)),
    send: (idem) => operation('PATCH /api/v2/files/{fid}', { path: { fid: file }, body: { archived } }, { idempotencyKey: idem }),
  });
  await reread(id);
  return r;
}

/** Link a page to the task as related (POST /api/v2/pages/{fid}/links). */
export async function linkTaskPage(id: string, page: string) {
  const r = await operation('POST /api/v2/pages/{fid}/links', { path: { fid: page }, body: { target: `task:${id}`, role: 'related' } });
  await reread(id);
  return r;
}

const shownKey = (task: string, file: string) => pageShownQuery(task, file).queryKey;

/** Archive a page, or restore it (PATCH /api/v2/pages/{fid}). An archived page leaves the task's tabs. */
export async function archivePage(task: string, file: string, archived: boolean) {
  const r = await write<PageShown>({
    key: shownKey(task, file),
    optimistic: (cur: PageShown | undefined) => cur && { ...cur, page: { ...cur.page, archived } },
    send: (idem) => operation('PATCH /api/v2/pages/{fid}', { path: { fid: file }, body: { archived } }, { idempotencyKey: idem }),
    settle: (cur: PageShown | undefined, answer) => (cur ? { ...cur, page: answer.page } : answer),
  });
  await reread(task);
  return r;
}

/** Delete a page and every version for good (DELETE /api/v2/files/{fid}); the task is read again. */
export async function deletePage(task: string, file: string) {
  const r = await operation('DELETE /api/v2/files/{fid}', { path: { fid: file } });
  await reread(task);
  return r;
}

/* ---------------------------------------------------------------- an email the task asks about */

import type { EmailSendDetail } from '@/api/schema';

/** A frozen file of the email (backend/modules/channels/mail/email_content.py `attachments`): `part` names it in its download address. */
export interface EmailFile {
  part: number;
  name: string;
  size: number;
  type?: string;
  /** A version of an archived file of the send's task, and of no file still in use there. */
  archived?: boolean;
}

/** The send's state as a task row carries it: with the day it is held for (the preview's `not_before`). */
const withHeld = (r: { send: MailSend; not_before?: string | null }): MailSend => ({ ...r.send, not_before: r.not_before ?? null });

/** The send as its preview gives it, with the day it is held for (the preview's `not_before`, moved onto the send). */
export type MailSend = EmailSendDetail['send'] & { not_before?: string | null };

/** The preview's answer, as the contract declares it: the hash the OK sends back, and the frozen copy's To, Cc and Bcc
    apart (`send.recipients` is all of them in one list). */
type EmailPreview = EmailSendDetail;

/** The email as it will be sent, frozen (GET /api/v2/email/sends/{sid}). Reading it is what lets the person's OK count:
    the server records that it showed them the whole email. */
export const emailSendQuery = (task: string, send: string) =>
  queryOptions({
    queryKey: [...keys.tasks.detail(task), 'email', send] as const,
    queryFn: async ({ signal }) => {
      const r = (await operation('GET /api/v2/email/sends/{sid}', { path: { sid: send } }, { signal }));
      queryClient.setQueryData(sendStateQuery(send).queryKey, withHeld(r));
      return { ...r, files: r.send.attachments as unknown as EmailFile[] };
    },
  });

/** A send's states on its way out once its OK is given: in its undo window, being handed to the mail provider. */
const OUTGOING: readonly string[] = ['pending', 'dispatching'];

/** The backstop read of a send on its way: the stream carries each move, this only catches one it missed. */
export const SEND_BACKSTOP_MS = 5 * 60_000;

/** Where a send is (GET /api/v2/email/sends/{sid}): `pending` until `send_after` (the undo window), then `sent` at
    `finished_at`, or `failed`, `canceled`, `blocked` with `detail`. Read once; each move after that comes on the live
    stream, on its tasks' rows (`email_send`, live/patch.ts), with a slow backstop read while it is on its way (`approved`: its
    OK was just given here, so a send still waiting on it counts as on its way). The email's preview fills it too. */
export const sendStateQuery = (send: string, approved = false) =>
  queryOptions({
    queryKey: keys.emailSend(send),
    queryFn: async ({ signal }): Promise<MailSend> => withHeld((await operation('GET /api/v2/email/sends/{sid}', { path: { sid: send } }, { signal }))),
    refetchInterval: (q) => {
      const state = q.state.data?.state ?? '';
      return OUTGOING.includes(state) || (approved && state === 'waiting_approval') ? SEND_BACKSTOP_MS : false;
    },
    staleTime: SEND_BACKSTOP_MS,
    enabled: !!send,
  });

/** Who an email goes to, copies and blind copies apart once the preview says so; before, every address is under To. */
export function addressesOf(d: Pick<EmailPreview, 'send' | 'to' | 'cc' | 'bcc'>): { to: string[]; cc: string[]; bcc: string[] } {
  const split = [d.to, d.cc, d.bcc].some((x) => !!x?.length);
  return split ? { to: d.to ?? [], cc: d.cc ?? [], bcc: d.bcc ?? [] } : { to: d.send.recipients, cc: [], bcc: [] };
}

/** One received email (backend/modules/channels/mail/mail.py `message_public`, with its body). */
export interface Letter {
  msg_id: string;
  thread_id?: string;
  epoch?: number;
  date?: string;
  from_addr?: string;
  from_header?: string;
  subject?: string;
  snippet?: string;
  body?: string;
}

/** The email a send answers, read live from the mailbox (GET /api/v2/mail/messages/{id}?mailbox=). It needs the
    person's own read of that mailbox and a live mail connection: without either it is simply not shown. */
export const answeredQuery = (task: string, send: string, mailbox: string, id: string) =>
  queryOptions({
    queryKey: [...keys.tasks.detail(task), 'email', send, 'answers', mailbox, id] as const,
    queryFn: ({ signal }) => api.get<Letter>(`/api/v2/mail/messages/${enc(id)}?mailbox=${enc(mailbox)}`, { signal }),
    enabled: !!id && !!mailbox,
    retry: false,
    staleTime: Infinity,
  });

/** Where one of its frozen files downloads from (GET /api/v2/email/sends/{sid}/attachments/{part}). */
export const emailFileUrl = (send: string, part: number) => `/api/v2/email/sends/${enc(send)}/attachments/${part}`;

/** Cancel a queued email before dispatch (POST /api/v2/email/sends/{sid}/cancel): withdraws its approval and leaves Needs you. */
export async function cancelEmailSend(task: string, requirement: string, send: string) {
  const undo = leaveNeedsYou(task, requirement);
  try {
    const r = await operation('POST /api/v2/email/sends/{sid}/cancel', { path: { sid: send } }, { idempotencyKey: newId() });
    queryClient.setQueryData(sendStateQuery(send).queryKey, withHeld(r));
    settleNeedsYou({ task, wait: requirement });
    void queryClient.invalidateQueries({ queryKey: keys.tasks.detail(task) });
    return r;
  } catch (e) {
    undo();
    settleNeedsYou();
    throw e;
  }
}

/* ---------------------------------------------------------------- a Word file, read to draw it */

export interface WordRun {
  text: string;
  b?: boolean;
  i?: boolean;
}
export interface WordPara {
  kind: 'h' | 'li' | 'p';
  runs: WordRun[];
}

const wordOn = (el: Element | null) => !!el && !/^(0|false|none)$/i.test(el.getAttribute('w:val') ?? '');
const wordChild = (el: Element | null | undefined, name: string) => (el ? ([...el.children].find((c) => c.localName === name) ?? null) : null);

/** The paragraphs of a Word file's `word/document.xml`, in order (a table's cells read as their paragraphs). */
export function wordParagraphs(xml: string): WordPara[] {
  const doc = new DOMParser().parseFromString(xml, 'application/xml');
  return [...doc.getElementsByTagNameNS('*', 'p')].map((p) => {
    const props = wordChild(p, 'pPr');
    const style = wordChild(props, 'pStyle')?.getAttribute('w:val') ?? '';
    const kind = /^(heading|title)/i.test(style) ? 'h' : wordChild(props, 'numPr') ? 'li' : 'p';
    const runs = [...p.getElementsByTagNameNS('*', 'r')].map((r): WordRun => {
      const rp = wordChild(r, 'rPr');
      const text = [...r.children].map((c) => (c.localName === 't' ? (c.textContent ?? '') : c.localName === 'tab' ? '\t' : c.localName === 'br' ? '\n' : '')).join('');
      return { text, ...(wordOn(wordChild(rp, 'b')) && { b: true }), ...(wordOn(wordChild(rp, 'i')) && { i: true }) };
    });
    return { kind, runs: runs.filter((r) => r.text) };
  });
}

/** One file out of a zip (a .docx is one): its bytes, unpacked with the browser's own DecompressionStream. */
async function unzip(zip: ArrayBuffer, name: string): Promise<string | null> {
  const v = new DataView(zip);
  let end = zip.byteLength - 22;
  while (end >= 0 && v.getUint32(end, true) !== 0x06054b50) end--;
  if (end < 0) return null;
  let at = v.getUint32(end + 16, true);
  for (let n = v.getUint16(end + 10, true); n > 0 && v.getUint32(at, true) === 0x02014b50; n--) {
    const method = v.getUint16(at + 10, true);
    const size = v.getUint32(at + 20, true);
    const nameLen = v.getUint16(at + 28, true);
    const local = v.getUint32(at + 42, true);
    const here = new TextDecoder().decode(new Uint8Array(zip, at + 46, nameLen));
    at += 46 + nameLen + v.getUint16(at + 30, true) + v.getUint16(at + 32, true);
    if (here !== name) continue;
    const start = local + 30 + v.getUint16(local + 26, true) + v.getUint16(local + 28, true);
    const bytes = new Uint8Array(zip, start, size);
    if (method === 0) return new TextDecoder().decode(bytes);
    const out = new Response(bytes).body?.pipeThrough(new DecompressionStream('deflate-raw'));
    return out ? new Response(out).text() : null;
  }
  return null;
}

/** A Word file's paragraphs (word/document.xml), read once: an email's frozen file never changes. */
export const wordQuery = (url: string) =>
  queryOptions({
    queryKey: ['files', 'word', url] as const,
    queryFn: async ({ signal }): Promise<WordPara[]> => {
      // nothing answered, or the answer broke off, is the API's own "no answer" (read again once the stream is back); a
      // refusal is read as the API reads it (a stopped company); a file that is not Word is the app's to fix
      const res = await answered(fetch(url, { credentials: 'same-origin', signal }), signal);
      if (!res.ok) throw await toError(res);
      const xml = await unzip(await answered(res.arrayBuffer(), signal), 'word/document.xml');
      if (xml == null) throw new Error('Not a Word file: it has no word/document.xml');
      return wordParagraphs(xml);
    },
    staleTime: Infinity,
  });

/* ---------------------------------------------------------------- requests in Needs you */

/** Answer an access request, a key card or a key-drop proposal from Needs you, through its own route: the row stays,
    busy, until the server has taken it, then leaves Needs you; every other copy of it settles on the server. */
function answerRequest<T>(item: string, send: (idem: string) => Promise<T>, taken: (out: T) => boolean = () => true): Promise<T> {
  // Read Needs you again once answered, refused or not: one answer can settle other cards too (another copy, a Read request).
  // A grant or a key changes Tools as well: its list, a vendor's access lists and the tool's own page (all under
  // `tools`).
  const again = () => {
    void queryClient.invalidateQueries({ queryKey: flowQuery.queryKey });
    void queryClient.invalidateQueries({ queryKey: ['tools'] });
  };
  return write<T>({
    key: flowQuery.queryKey,
    wait: true,
    optimistic: (cur: unknown) => cur,
    // Only an answer that settled it takes the row out: a grant that is still open keeps its card.
    settle: (cur: { count: number; requests?: { id: string }[] } | undefined, out: T) => {
      if (!taken(out) || !cur?.requests?.some((r) => r.id === item)) return cur;
      return { ...cur, count: cur.count - 1, requests: cur.requests.filter((r) => r.id !== item) };
    },
    send,
  }).finally(again);
}

/** The company-wide pause (GET /api/v2/company/pause, people only): whether it is on, and whether the reader may resume
    it (the owner and admins). Not in the v2 spec, so read by hand. */
export interface CompanyPause {
  paused: boolean;
  can_control: boolean;
}
export const companyPauseQuery = queryOptions({
  queryKey: ['company-pause'] as const,
  queryFn: ({ signal }) => api.get<CompanyPause>('/api/v2/company/pause', { signal }),
});

/** Lift the company pause (POST /api/v2/company/resume): every agent paused by it runs again; one paused on its own
    stays paused. Shown once the server has taken it. */
export const resumeCompany = () =>
  write({
    key: companyPauseQuery.queryKey,
    wait: true,
    optimistic: (cur: CompanyPause | undefined) => cur,
    settle: (cur: CompanyPause | undefined) => cur && { ...cur, paused: false },
    send: (idem) => api.post<unknown>('/api/v2/company/resume', {}, { idempotencyKey: idem }),
  });

/** An access request as its route answers: where it stands now, whoever settled it, and the level it is for. */
export interface AccessAnswer {
  state: string;
  level: string;
}

/** Grant (`read` for Read only on a request for Read and write) or decline an access request. */
export const grantAccess = (item: string, rid: string, level?: 'read') =>
  answerRequest(
    item,
    (idem) => api.post<AccessAnswer>(`/api/v2/access-requests/${enc(rid)}/grant`, level ? { level } : {}, { idempotencyKey: idem }),
    (out) => out.state !== 'open',
  );
export const declineAccess = (item: string, rid: string) =>
  answerRequest(
    item,
    (idem) => api.post<AccessAnswer>(`/api/v2/access-requests/${enc(rid)}/decline`, {}, { idempotencyKey: idem }),
    (out) => out.state !== 'open',
  );
/** The key the person typed into a key card: it goes to the server alone, never into a message. */
export const saveKey = (item: string, rid: string, value: string) =>
  answerRequest(item, (idem) => api.post(`/api/v2/credential-requests/${enc(rid)}/save`, { value }, { idempotencyKey: idem }));
/** A key proposal as its Grant answers: where it stands, its rows, and each tool's check. */
export interface KeyDropAnswer {
  state: string;
  rows: { key: string; tool_name: string }[];
  results?: { key: string; ok: boolean; detail: string }[];
}

/** Grant the key-drop proposal's rows kept (their places on the card as proposed, `at`: `positions: 'original'`), with the loss preview the card showed (`seen`): the
    server refuses with a 409 when who keeps and loses access moved since. */
export const grantKeyDrop = (item: string, message: string, keep: number[], seen: string) =>
  answerRequest(
    item,
    (idem) => api.post<KeyDropAnswer>(`/api/v2/tools-chat/proposals/${enc(message)}/grant`, { keep, seen, positions: 'original' }, { idempotencyKey: idem }),
    (out) => out.state !== 'proposed',
  );
