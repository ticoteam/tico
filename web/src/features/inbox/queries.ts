import { infiniteQueryOptions, queryOptions, skipToken, type InfiniteData, type QueryClient } from '@tanstack/react-query';
import { ApiError, operation } from '@/api/client';
import type {
  Inbox,
  InboxCount,
  InboxItem,
  InboxMark,
  InboxPassBody,
  InboxPassedFrom,
  InboxPassResult,
  InboxReturnBody,
  InboxReturnResult,
  InboxRewrite as InboxItemRewrite,
  InboxRewriteChoice,
  InboxRewriteConfig as ApiInboxRewriteConfig,
  InboxRules,
  InboxRulesBody,
  InboxRulesSaved,
  InboxSideChat,
  InboxSource,
  InboxSources,
  InboxSourcesBody,
  InboxTidied,
  InboxTidiedItem,
} from '@/api/schema';
import { queryClient, quietRoot } from '@/data';
import { newId } from '@/lib/ids';

export type {
  Inbox,
  InboxCount,
  InboxItem,
  InboxItemRewrite,
  InboxPassBody,
  InboxPassedFrom,
  InboxPassResult,
  InboxReturnBody,
  InboxReturnResult,
  InboxRewriteChoice,
  InboxSideChat,
  InboxSource,
  InboxSources,
  InboxSourcesBody,
  InboxTidied,
  InboxTidiedItem,
};
export type InboxSourceMode = InboxSource['mode'];
/** A page of the Inbox with `read_seq`: its read's number in the order this browser started reads. The rules it carries
    are the server's as of some moment after that start, so a read numbered past a save's `after_read` saw the save,
    and one at or below it may not have (a Refresh sent before the save can land after it). */
export type InboxRead = Inbox & { read_seq?: number };
let readsStarted = 0;
async function numbered(read: Promise<Inbox>, seq: number): Promise<InboxRead> {
  return { ...(await read), read_seq: seq };
}
export type Lane = 'all' | 'tasks' | 'threads' | 'mail';
export type Section = 'main' | 'hidden' | 'snoozed' | 'passed';

/* The Inbox is derived on the server from tasks, threads and mail each time it is read: no topic carries it, so it is
   read again after the person's own writes, on reconnect and when the page opens stale. Nothing polls. */
quietRoot('inbox');

/** A rewrite model choice with optional compatible pool ids (absent means any pool) and optional plan runtime. */
export type InboxRewriteModelChoice = InboxRewriteChoice & {
  pools?: string[];
  runtime?: string;
};

/** The person's summary setting. While enabled, `summarize_all` true summarizes every eligible item, and absent or false
    only the unclear ones. Not enabled is off, whatever `summarize_all` says. */
export type InboxRewriteConfig = ApiInboxRewriteConfig & { summarize_all?: boolean };

export type InboxRulesRead = Omit<InboxRules, 'rewrite' | 'rewrite_models'> & {
  rewrite: InboxRewriteConfig;
  /** True only until the person first saves a summary setting. */
  rewrite_unset?: boolean;
  rewrite_models: InboxRewriteModelChoice[];
  read_seq?: number;
};

export type InboxRulesSavedData = Omit<InboxRulesSaved, 'rewrite' | 'rewrite_models'> & {
  rewrite: InboxRewriteConfig;
  /** True only until the person first saves a summary setting. */
  rewrite_unset?: boolean;
  rewrite_models: InboxRewriteModelChoice[];
};

export interface SaveRulesOptions {
  reread?: boolean;
  rewrite?: InboxRewriteConfig;
  expected_rewrite?: InboxRewriteConfig;
  /** Sent with a first summary setting, so it is refused when another tab already saved one. */
  expected_rewrite_unset?: true;
}

export const inboxKeys = {
  root: ['inbox'] as const,
  list: (lane: Lane, section: Section) => ['inbox', 'list', lane, section] as const,
  count: ['inbox', 'count'] as const,
  /** A list's quick read (drawQuick), apart from the list itself: rereads of the Inbox never touch it. */
  quick: (lane: Lane, section: Section) => ['inbox-quick', lane, section] as const,
  rules: ['inbox', 'rules'] as const,
  sources: ['inbox', 'sources'] as const,
  tidied: ['inbox', 'tidied'] as const,
};

/** One page size: the deck draws one card at a time, the list a screenful. */
const PAGE = 30;

export const inboxQuery = (lane: Lane, section: Section) =>
  infiniteQueryOptions({
    queryKey: inboxKeys.list(lane, section),
    queryFn: ({ pageParam, signal, client }): Promise<InboxRead> => {
      const first = pageParam == null && client.getQueryData(inboxKeys.list(lane, section)) === undefined;
      if (first) client.removeQueries({ queryKey: inboxKeys.quick(lane, section), exact: true });
      const full = numbered(
        operation(
          'GET /api/v2/inbox',
          { query: { lane: lane === 'all' ? undefined : lane, section, cursor: pageParam ?? undefined, limit: PAGE } },
          { signal },
        ),
        ++readsStarted,
      );
      if (first) void drawQuick(client, lane, section, full, signal);
      return full;
    },
    initialPageParam: null as string | null,
    getNextPageParam: (last) => last.next_cursor ?? undefined,
  });

/** The first read of a list: a quick read (`quick=true`: tasks and the mail read lately, nothing asked of Decide) runs
    beside the full one and is kept under its own key, which the page draws only while the list has no page and its
    read is still out (InboxPage). The list itself stays the full read's: its retry, error and next pages. A quick read
    that lands after the full one, finds nothing, or fails is dropped. */
async function drawQuick(client: QueryClient, lane: Lane, section: Section, full: Promise<InboxRead>, signal: AbortSignal) {
  let landed = false;
  full.then(
    () => (landed = true),
    () => (landed = true),
  );
  try {
    const quick = await operation(
      'GET /api/v2/inbox',
      { query: { lane: lane === 'all' ? undefined : lane, section, limit: PAGE, quick: true } },
      { signal },
    );
    if (landed || signal.aborted || !quick.items.length || client.getQueryData(inboxKeys.list(lane, section)) !== undefined) return;
    client.setQueryData<InboxRead>(inboxKeys.quick(lane, section), { ...quick, read_seq: 0 });
  } catch {
    // The full read still answers.
  }
}

/** A list's quick read as drawQuick kept it (never read from here: a read of the list draws it). */
export const inboxQuickQuery = (lane: Lane, section: Section) =>
  queryOptions<InboxRead>({ queryKey: inboxKeys.quick(lane, section), queryFn: skipToken });

/** The badge's count (main, hidden and snoozed, each at most 99): no sender or subject in it. */
export const inboxCountQuery = queryOptions({
  queryKey: inboxKeys.count,
  queryFn: ({ signal }): Promise<InboxCount> => operation('GET /api/v2/inbox/count', {}, { signal }),
});

/** What the daily Inbox tidy last cleared and still holds (backend/inbox_daily_tidy.py), each with its reason. */
export const inboxTidiedQuery = queryOptions({
  queryKey: inboxKeys.tidied,
  queryFn: ({ signal }): Promise<InboxTidied> => operation('GET /api/v2/inbox/tidied', {}, { signal }),
});

/** External feeds and channels that can feed this person's Inbox. */
export const inboxSourcesQuery = queryOptions({
  queryKey: inboxKeys.sources,
  queryFn: ({ signal }): Promise<InboxSources> => operation('GET /api/v2/inbox/sources', {}, { signal }),
});

/** Update which external feeds and channels feed this person's Inbox, then re-read the feed. */
export async function saveInboxSources(body: InboxSourcesBody, client = queryClient): Promise<InboxSources> {
  const saved = await operation('PUT /api/v2/inbox/sources', { body }, { idempotencyKey: newId() });
  client.setQueryData(inboxKeys.sources, saved);
  await client.invalidateQueries({ queryKey: inboxKeys.root });
  return saved;
}

/** "99+" past the badge's cap. */
export const countText = (n: number, capped: boolean) => (capped || n > 99 ? '99+' : String(n));

/** Read the Inbox again from Gmail and the server (re-prioritize after rule changes): the mail lane's kept read is dropped. */
export async function refreshInbox(lane: Lane, section: Section, client = queryClient) {
  const fresh = await numbered(operation('GET /api/v2/inbox', { query: { lane: lane === 'all' ? undefined : lane, section, refresh: true, limit: PAGE } }), ++readsStarted);
  client.setQueryData(inboxKeys.list(lane, section), { pages: [fresh], pageParams: [null] });
  await client.invalidateQueries({ queryKey: inboxKeys.root });
}

/** How a triage write goes: `keepalive` lets it outlive the page (sent as the tab hides or closes). */
export interface SendOptions {
  keepalive?: boolean;
}

/** Read the Inbox again; resolves once the fresh read is in, so a card held out of view is let go only then. */
export const rereadInbox = () => queryClient.invalidateQueries({ queryKey: inboxKeys.root });

/** A comment on a task, from the box under a Tasks card, sent under the reply's identity (the same again for a Retry). */
export function commentOnTask(task: string, text: string, id: string) {
  return operation('POST /api/v2/tasks/{tid}/comments', { path: { tid: task }, body: { text } }, { idempotencyKey: id });
}

/** Mark one of the person's own items: snooze, Done (a thread, with its read marks in the same write), clear, pin. */
export function markItem(body: InboxMark, opts: SendOptions = {}) {
  return operation('PUT /api/v2/inbox/marks', { body }, { idempotencyKey: newId(), ...opts });
}

/** Pass an Inbox item to one or more teammates or agents via its linked private Team side chat. */
export function passItem(body: InboxPassBody): Promise<InboxPassResult> {
  return operation('POST /api/v2/inbox/pass', { body }, { idempotencyKey: newId() });
}

/** Hand a delegated Inbox item back to its owner's Main Inbox (callable by a delegate or by the owner). */
export function returnPassedItem(body: InboxReturnBody): Promise<InboxReturnResult> {
  return operation('POST /api/v2/inbox/pass/return', { body }, { idempotencyKey: newId() });
}

/** Read the person's current Inbox Rules and rewrite settings directly, numbered in the same read sequence as Inbox
    list reads so stale responses cannot overwrite a newer save. */
export async function readRules(opts: { signal?: AbortSignal } = {}): Promise<InboxRulesRead> {
  const seq = ++readsStarted;
  const answer: InboxRulesRead = await operation('GET /api/v2/inbox/rules', {}, opts);
  return { ...answer, read_seq: seq };
}

/** The person's Inbox Rules and LLM rewrite settings, including current dynamic model and pool choices. */
export const inboxRulesQuery = queryOptions({
  queryKey: inboxKeys.rules,
  queryFn: ({ signal }): Promise<InboxRulesRead> => readRules({ signal }),
  staleTime: 0,
});

/** Save the person's Inbox Rules (and optional LLM rewrite settings). `after_read` is the number of the last Inbox read
    started when the save's answer came: reads numbered past it saw the save. Pass `reread: false` when the caller asks
    the person whether to re-prioritize (in which case cached pages and rules are patched in place with a bumped
    `read_seq` so RulesSheet always sees the save). Pass `undefined` for `rules` on settings-only saves to omit `rules`
    from the request body; omit `rewrite` to leave saved rewrite preferences untouched. */
export async function saveRules(
  rules: string | undefined,
  opts: SaveRulesOptions = {},
): Promise<InboxRulesSavedData & { after_read: number }> {
  let conflict = false;
  try {
    const body: InboxRulesBody = {
      ...(rules !== undefined ? { rules } : {}),
      ...(opts.rewrite ? { rewrite: opts.rewrite } : {}),
      ...(opts.expected_rewrite ? { expected_rewrite: opts.expected_rewrite } : {}),
      ...(opts.expected_rewrite_unset ? { expected_rewrite_unset: true } : {}),
    };
    const saved: InboxRulesSavedData = await operation('PUT /api/v2/inbox/rules', { body }, { idempotencyKey: newId() });
    const seq = opts.reread === false ? ++readsStarted : readsStarted;
    if (opts.reread === false) {
      queryClient.setQueriesData<InfiniteData<InboxRead>>({ queryKey: ['inbox', 'list'] }, (data) =>
        data
          ? {
              ...data,
              pages: data.pages.map((p) => ({
                ...p,
                read_seq: seq,
                rules: saved.rules,
                previous_rules: saved.previous_rules,
                can_revert: saved.can_revert,
              })),
            }
          : data,
      );
      queryClient.setQueryData<InboxRulesRead>(inboxKeys.rules, (prev) => {
        if (!prev) return prev;
        const nextRewrite = saved.rewrite ?? opts.rewrite ?? prev.rewrite;
        return {
          ...prev,
          read_seq: seq,
          rules: saved.rules,
          previous_rules: saved.previous_rules,
          can_revert: saved.can_revert,
          hiding: saved.hiding,
          hiding_off: saved.hiding_off,
          hiding_resumes_at: saved.hiding_resumes_at,
          rewrite: nextRewrite,
          rewrite_unset: saved.rewrite_unset,
          ...(saved.rewrite_models !== undefined ? { rewrite_models: saved.rewrite_models } : {}),
          ...(saved.rewrite_pools !== undefined ? { rewrite_pools: saved.rewrite_pools } : {}),
        };
      });
    } else if (opts.rewrite) {
      // A page opened before the reread lands never offers a setup that was just saved.
      queryClient.setQueryData<InboxRulesRead>(inboxKeys.rules, (prev) =>
        prev ? { ...prev, rewrite: saved.rewrite ?? opts.rewrite ?? prev.rewrite, rewrite_unset: saved.rewrite_unset } : prev,
      );
    }
    return { ...saved, after_read: seq };
  } catch (e) {
    conflict = isMoved(e);
    throw e;
  } finally {
    if (opts.reread !== false) void rereadInbox();
    else if (conflict) void queryClient.invalidateQueries({ queryKey: inboxKeys.rules });
  }
}

/** The mail lane's Gmail change, on the thread's unread letters shown (POST /api/v2/mail/messages/organize): one call,
    so read and archived never land one without the other. */
export function organizeMail(item: InboxItem, action: 'mark_read' | 'read_and_archive', opts: SendOptions = {}) {
  const ids = item.msg_ids ?? [];
  if (!item.mailbox || !ids.length) return Promise.resolve(null);
  return operation('POST /api/v2/mail/messages/organize', { body: { mailbox: item.mailbox, action, ids } }, { idempotencyKey: newId(), ...opts });
}

/** Bounded bulk mail organize across selected threads of one mailbox (capped at 500 `msg_ids`, one API call). */
export const BULK_MAIL_MSG_CAP = 500;
export function organizeMailBatch(
  mailbox: string,
  ids: readonly string[],
  action: 'mark_read' | 'read_and_archive',
  opts: SendOptions = {},
) {
  const unique = [...new Set(ids)].slice(0, BULK_MAIL_MSG_CAP);
  if (!mailbox || !unique.length) return Promise.resolve(null);
  return operation(
    'POST /api/v2/mail/messages/organize',
    { body: { mailbox, action, ids: unique } },
    { idempotencyKey: newId(), ...opts },
  );
}

/** The item changed since the person saw it (409 `version`): the Inbox is read again, and nothing was marked. */
export const isMoved = (e: unknown) => e instanceof ApiError && e.status === 409;
