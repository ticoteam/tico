import { infiniteQueryOptions, queryOptions } from '@tanstack/react-query';
import { ApiError, api, operation, type OperationAnswer } from '@/api/client';
import { reasonIn } from '@/actions';
import { refused } from '@/actions/run';
import type {
  BotTaskChoice,
  CloudSupportView,
  DirectoryCredentials,
  DirectoryPlan,
  DirectorySyncResult,
  DirectoryUpdate,
  DirectoryView,
  HealthCheck,
  HealthComputer,
  HealthFix,
  HealthSessionWorktrees,
  HealthStuck,
  ModelSubscriptionList,
  PlanExit,
  PoolChange,
  PoolDetail,
  ScreeningModes,
  ScreeningView,
  TaskModelSetting,
  Usage,
  UsageFigures,
  UsageLimits,
  UsagePool,
  UsageRow,
  UsageValueRow,
} from '@/api/schema';
import { configQuery, keys, pageOwnersQuery, queryClient, quietRoot, write, type PageOwnerRow, type PageOwners } from '@/data';
import type { TaskCaps } from '@/api/schema';
import type { BotAccessView, ListedModelSubscription, ProductRepositoryPreview, Repository, RepositoryList } from '@/api/schema';
import type { Restored } from './leaving';
import type { LimitPeriod } from './routing';

/* Settings and Usage have no live topic: both are read again after the person's own writes, on reconnect, and when a
   section opens with data older than a minute. Model sign-ins and provider holds also refresh while they wait.
   A call whose route is in the v2 contract goes through `operation` (src/api/client.ts), typed by it. Outside the
   contract, so on `api` and typed here: the privacy choices; people and access (kept internal on purpose, test_openapi_v2) with everyone's
   tokens, the roster's notice switches, Tico updates, page owners, billing, the settings history, a hand-written
   product update, plan sign-ins and their codes, a plan's usage refresh and try-now, the computers list, revoke,
   Gateway fallback and enrollment, the providers and the Gateway connection, an agent's restore, co-owners, mail
   switch and stopped runs, hosted servers, the cloud machines' pool and its Bases, settings search, contact types, Tico support access, the team icon (a file),
   the ask rules and the setup record. */
quietRoot('settings');
quietRoot('usage');

const enc = encodeURIComponent;

// ---------------------------------------------------------------- people and access (GET /api/v2/access)

export interface AccessPerson {
  id: string;
  name: string;
  email: string;
  title?: string;
  team?: string;
  left: boolean;
  owner: boolean;
  role: string;
  sign_in: boolean;
  can_sign_in?: boolean;
  removable?: boolean;
}

export interface RetiredRuleOverride {
  key: string;
  value: boolean;
  label: string;
  restriction: string;
  removable: boolean;
}

export interface AccessView {
  /** `revision` is the owner record's, which a transfer or a new sign-in email is sent against. */
  owner: { email: string; person: string; revision?: number };
  people: AccessPerson[];
  allowed: string[];
  allowed_domains: string[];
  revision: number;
  rules: Record<string, unknown>;
  company_rules?: Record<string, boolean>;
  retired_overrides?: RetiredRuleOverride[];
  you: string;
  invites: Record<string, string>;
  invite_email: boolean;
}

export const accessQuery = queryOptions({
  queryKey: ['settings', 'access'],
  queryFn: ({ signal }) => api.get<AccessView>('/api/v2/access', { signal }),
});

const UPDATE = '/api/v2/system/update';

interface UpdateStatus {
  configured: boolean;
  state: string;
  to?: string;
  running?: string;
  message?: string;
  command?: string;
}

const UPDATE_PROGRESS: Readonly<Record<string, string | undefined>> = {
  pulling: 'Downloading the update…',
  snapshotting: 'Backing up your data…',
  restarting: 'Restarting Tico…',
  uncertain: 'Checking the update…',
};

export const updateProgress = (status?: UpdateStatus) => status && UPDATE_PROGRESS[status.state];

export const updateStatusQuery = queryOptions({
  queryKey: ['settings', 'update'],
  queryFn: ({ signal }) => api.get<UpdateStatus>(UPDATE, { signal, once: true }),
  refetchOnMount: 'always',
  retry: false,
  refetchIntervalInBackground: true,
});

export const startUpdate = (version: string) => api.post<UpdateStatus>(UPDATE, { version });
export const checkForUpdate = () => api.post<{ checking: boolean; available: boolean }>(`${UPDATE}/check`);

const patchPerson = (pid: string, change: Partial<AccessPerson>) => (v: AccessView | undefined) =>
  v && { ...v, people: v.people.map((p) => (p.id === pid ? { ...p, ...change } : p)) };

export const setRole = (pid: string, role: 'admin' | 'member') =>
  write({
    key: accessQuery.queryKey,
    optimistic: patchPerson(pid, { role }),
    send: (idempotencyKey) => api.post(`/api/v2/access/humans/${enc(pid)}`, { role }, { idempotencyKey }),
  });

export const renamePerson = (pid: string, name: string) =>
  write({
    key: accessQuery.queryKey,
    optimistic: patchPerson(pid, { name }),
    send: (idempotencyKey) => api.post(`/api/v2/access/humans/${enc(pid)}`, { name }, { idempotencyKey }),
  });

export const removePerson = (pid: string) =>
  write({
    key: accessQuery.queryKey,
    optimistic: patchPerson(pid, { left: true }),
    // The access route refuses `left: true` (422); the owner marks someone as left on their profile.
    send: (idempotencyKey) => operation('POST /api/v2/humans/{pid}', { path: { pid }, body: { left: true } }, { idempotencyKey }),
  });

/** The person is on the roster. A failed invite may include the server's reason. */
export interface Added {
  person: string;
  invite: 'sent' | 'failed' | 'skipped';
  why?: string;
}

/** Add a person and send an invite when email delivery is enabled. */
export async function addPerson(email: string, name: string, inviteEmail: boolean): Promise<Added> {
  const added = await api.post<{ person: string }>('/api/v2/access/humans', { email, name });
  if (!inviteEmail) return { person: added.person, invite: 'skipped' };
  try {
    await sendInvite(added.person);
    return { person: added.person, invite: 'sent' };
  } catch (e) {
    const why = reasonIn(refused(e));
    return { person: added.person, invite: 'failed', ...(why && { why }) };
  }
}

export const sendInvite = (pid: string) => api.post(`/api/v2/access/humans/${enc(pid)}/invite`, {});

const ownerRevision = () => queryClient.getQueryData<AccessView>(accessQuery.queryKey)?.owner.revision ?? 0;

/** Hand the company to another person, against the owner record on screen (POST /api/v2/access/owner). */
export const transferOwner = (pid: string, keepAdmin: boolean) =>
  api.post<{ owner: string; revision: number }>('/api/v2/access/owner', {
    person: pid,
    previous_owner_bot_admin: keepAdmin,
    expected_revision: ownerRevision(),
    confirm: true,
  });

/** The owner's own sign-in address, typed twice; the old one stops signing in at once. */
export const changeOwnerEmail = (email: string, again: string) =>
  api.post<{ owner: string; revision: number }>('/api/v2/access/owner/email', {
    email,
    confirm_email: again,
    expected_revision: ownerRevision(),
    confirm: true,
  });

export const setRules = (rules: Record<string, boolean>) =>
  write({
    key: accessQuery.queryKey,
    optimistic: (v: AccessView | undefined) => v && { ...v, rules: { ...v.rules, ...rules } },
    send: (idempotencyKey) => api.put('/api/v2/access/rules', rules, { idempotencyKey }),
  });

export const clearRetiredOverride = (key: string) =>
  write({
    key: accessQuery.queryKey,
    optimistic: (v: AccessView | undefined) =>
      v && {
        ...v,
        retired_overrides: (v.retired_overrides ?? []).filter((r) => r.key !== key),
        rules: { ...v.rules, [key]: true },
      },
    send: (idempotencyKey) => api.delete(`/api/v2/access/rules/retired/${enc(key)}`, { idempotencyKey }),
  });

// ---------------------------------------------------------------- directory sync (owner; /api/v2/directory)

/** A saved key is never read back: `credentials` says only whether there is one and its last few characters. `last`
    is the last sync's record (backend/directory.py): held, applied, failed or a SCIM push. */
export type { DirectoryCredentials, DirectoryView };

export type DirectorySource = DirectoryView['source'];

/** POST /api/v2/directory/preview: what a sync would do, each kind of row with its own fields. Nothing changes until
    it is applied. */
export type DirectoryPreview = DirectoryPlan;
/** POST /api/v2/directory/sync: the plan again, and whether it was applied (`stale`: the directory changed since). */
export type DirectorySynced = DirectorySyncResult;

export const directorySyncQuery = queryOptions({
  queryKey: ['settings', 'directory-sync'],
  queryFn: ({ signal }) => operation('GET /api/v2/directory', {}, { signal }),
});

/** `credentials` only when the person typed new ones; they are never read back. */
export type DirectorySave = Omit<DirectoryUpdate, 'expected_revision'>;

export const saveDirectory = async (body: DirectorySave) => {
  const expected_revision = queryClient.getQueryData(directorySyncQuery.queryKey)?.revision ?? 0;
  const r = await operation('PUT /api/v2/directory', { body: { ...body, expected_revision } });
  await queryClient.invalidateQueries({ queryKey: directorySyncQuery.queryKey });
  return r;
};

/** A new SCIM token. It goes back to the press that asked for it and nowhere else: not the cache, not a toast. */
export const newScimToken = async () => {
  const r = await operation('POST /api/v2/directory/scim-token', { body: {} });
  await queryClient.invalidateQueries({ queryKey: directorySyncQuery.queryKey });
  return r.token;
};

export const previewDirectory = () => operation('POST /api/v2/directory/preview', { body: {} });

export const syncDirectory = async (planHash: string, confirm: boolean) => {
  const r = await operation('POST /api/v2/directory/sync', { body: { confirm, plan_hash: planHash } });
  await queryClient.invalidateQueries({ queryKey: directorySyncQuery.queryKey });
  await queryClient.invalidateQueries({ queryKey: accessQuery.queryKey });
  return r;
};

// ---------------------------------------------------------------- page owners

export { pageOwnersQuery, type PageOwnerRow };

/** `choice`: 'default', 'none' or an agent's actor id ('bot:<id>'), as the server's `choice` reads. */
export const setPageOwner = (page: string, choice: string) =>
  write({
    key: pageOwnersQuery.queryKey,
    optimistic: (v: PageOwners | undefined) => v && { ...v, pages: { ...v.pages, [page]: { ...v.pages[page], choice } } },
    send: (idempotencyKey) =>
      api.put(
        `/api/v2/page-owners/${enc(page)}`,
        { bot: choice === 'none' ? null : choice.replace(/^bot:/, '') },
        { idempotencyKey },
      ),
  });

// ---------------------------------------------------------------- your API tokens (the secret is shown once)

export type PersonalToken = OperationAnswer<'GET /api/v2/me/tokens'>['tokens'][number];

export const tokensQuery = queryOptions({
  queryKey: ['settings', 'tokens'],
  queryFn: ({ signal }) => operation('GET /api/v2/me/tokens', {}, { signal }),
});

export const createToken = (label: string, days = 90) =>
  operation('POST /api/v2/me/tokens', { body: { label, expires_in_days: days } });

export const revokeToken = (id: string) =>
  write({
    key: tokensQuery.queryKey,
    optimistic: (v: { tokens: PersonalToken[] } | undefined) =>
      v && { ...v, tokens: v.tokens.map((t) => (t.id === id ? { ...t, revoked_at: new Date().toISOString() } : t)) },
    send: (idempotencyKey) => operation('POST /api/v2/me/tokens/{token_id}/revoke', { path: { token_id: id }, body: {} }, { idempotencyKey }),
  });

// ---------------------------------------------------------------- notifications (POST /api/v2/humans/{id})

export interface NoticePerson {
  id: string;
  notify_browser?: boolean;
  email_digest?: boolean;
}

export const humansQuery = queryOptions({
  queryKey: ['settings', 'humans'],
  // The list has no v2 address: GET /api/humans (backend/views.py people), each row people.profile with its switches.
  queryFn: async ({ signal }) => (await api.get<{ people?: NoticePerson[] }>('/api/humans', { signal })).people ?? [],
});

export const setMyNotice = (pid: string, field: 'notify_browser' | 'email_digest', on: boolean) =>
  write({
    key: humansQuery.queryKey,
    optimistic: (v: NoticePerson[] | undefined) => v?.map((p) => (p.id === pid ? { ...p, [field]: on } : p)),
    send: (idempotencyKey) => operation('POST /api/v2/humans/{pid}', { path: { pid }, body: { [field]: on } }, { idempotencyKey }),
  });

export type MyAssistantSettings = OperationAnswer<'GET /api/v2/me/assistant'>;

export const myAssistantQuery = queryOptions({
  queryKey: ['settings', 'me', 'assistant'],
  queryFn: ({ signal }) => operation('GET /api/v2/me/assistant', {}, { signal }),
});

export const saveMyAssistant = (change: { ask_first: boolean } | { inbox_tidy: boolean }) =>
  write({
    key: myAssistantQuery.queryKey,
    wait: true,
    optimistic: (v: MyAssistantSettings | undefined) => v && { ...v, ...change },
    settle: (_cur: MyAssistantSettings | undefined, answer: MyAssistantSettings) => answer,
    send: (idempotencyKey) => operation('PUT /api/v2/me/assistant', { body: change }, { idempotencyKey }),
  });

// ---------------------------------------------------------------- security

/** GET /api/v2/screening (backend/screening.py view): each door's mode, the two detector switches and what it caught
    lately. */
export type { ScreeningView };
export type ScreenMode = ScreeningView['modes']['mail'];
export type ScreenDoor = keyof ScreeningView['modes'];

export const screeningQuery = queryOptions({
  queryKey: ['settings', 'screening'],
  queryFn: ({ signal }) => operation('GET /api/v2/screening', {}, { signal }),
});

export const setScreening = (change: ScreeningModes) =>
  write({
    key: screeningQuery.queryKey,
    optimistic: (v: ScreeningView | undefined) => {
      if (!v) return v;
      const { patterns, model, ...doors } = change;
      return {
        ...v,
        modes: { ...v.modes, ...doors },
        layers: { patterns: patterns ?? v.layers.patterns, model: model ?? v.layers.model },
      };
    },
    send: (idempotencyKey) => operation('PUT /api/v2/screening', { body: change }, { idempotencyKey }),
  });

export const supportQuery = queryOptions({
  queryKey: ['settings', 'support'],
  queryFn: ({ signal }) => operation('GET /api/v2/cloud-machines/support', {}, { signal }),
});

export const setSupport = (on: boolean) =>
  write({
    key: supportQuery.queryKey,
    optimistic: (v: CloudSupportView | undefined) => v && { ...v, on },
    send: (idempotencyKey) => operation('PUT /api/v2/cloud-machines/support', { body: { on } }, { idempotencyKey }),
  });

// ---------------------------------------------------------------- billing (owners and admins; money in micro-dollars)

export const BILLING_LIVE_STATES = ['active', 'low', 'paused', 'grace'] as const;
export type BillingState = (typeof BILLING_LIVE_STATES)[number] | 'no_gateway' | 'unreachable' | 'no_account' | 'refused';

export interface BillingView {
  state: BillingState;
  month: string;
  balance_micros: number;
  min_balance_micros: number;
  cloud?: { access?: string; plan?: string; billing_url?: string | null; price_micros?: number | null; period_end?: string | null } | null;
  credits: { label: string; amount_micros: number; left_micros: number; expires?: string | null; current: boolean }[];
  usage: { period: string; total_micros: number }[];
  statement: { opening_micros: number; closing_micros: number; debits_by_product: Record<string, number> };
  months: string[];
}

export const billingQuery = queryOptions({
  queryKey: ['settings', 'billing'],
  queryFn: ({ signal }) => api.get<BillingView>('/api/v2/billing', { signal }),
});

// ---------------------------------------------------------------- history, health, changelog

export interface HistoryItem {
  id: string;
  at: string;
  actor: string;
  kind: string;
  subject?: string;
  result: string;
}

type HistoryPage = { items: HistoryItem[]; names: Record<string, string>; next?: string | null };

/** One page of the log, newest first. `before`: the page before's `next` cursor; the first page is the section's read. */
export const historyPage = (before = '') =>
  queryOptions({
    queryKey: ['settings', 'history', before],
    queryFn: ({ signal }) => api.get<HistoryPage>(`/api/v2/history${before ? `?before=${enc(before)}` : ''}`, { signal }),
  });

export const historyQuery = historyPage();

export type MonitorTab = 'activity' | 'people' | 'refusals';
export type MonitorRange = '24h' | '7d' | '30d';
export type MonitorFilter = 'all' | 'issues' | 'refusals';

export interface MonitorSearch {
  tab?: MonitorTab;
  range?: MonitorRange;
  filter?: MonitorFilter;
  person?: string;
  bot?: string;
  q?: string;
  open?: string;
}

export const monitorActivityQuery = (params: {
  range?: MonitorRange;
  filter?: MonitorFilter;
  person?: string;
  bot?: string;
  q?: string;
  before?: string;
} = {}) =>
  queryOptions({
    queryKey: [
      'settings',
      'monitor',
      'activity',
      params.range ?? '24h',
      params.filter ?? 'all',
      params.person ?? '',
      params.bot ?? '',
      params.q ?? '',
      params.before ?? '',
    ] as const,
    queryFn: ({ signal }) =>
      operation(
        'GET /api/v2/debug/activity',
        {
          query: {
            range: params.range ?? '24h',
            filter: params.filter ?? 'all',
            ...(params.person ? { person: params.person } : {}),
            ...(params.bot ? { bot: params.bot } : {}),
            ...(params.q ? { q: params.q } : {}),
            ...(params.before ? { before: params.before } : {}),
          },
        },
        { signal },
      ),
  });

export const monitorQuery = monitorActivityQuery();

export const monitorDetailQuery = (itemId: string) =>
  queryOptions({
    queryKey: ['settings', 'monitor', 'detail', itemId] as const,
    queryFn: ({ signal }) => operation('GET /api/v2/debug/activity/{item_id}', { path: { item_id: itemId } }, { signal }),
  });

export const monitorPeopleQuery = (range: MonitorRange = '24h') =>
  queryOptions({
    queryKey: ['settings', 'monitor', 'people', range] as const,
    queryFn: ({ signal }) => operation('GET /api/v2/debug/people', { query: { range } }, { signal }),
  });

export const monitorRefusalsQuery = (range: MonitorRange = '24h') =>
  queryOptions({
    queryKey: ['settings', 'monitor', 'refusals', range] as const,
    queryFn: ({ signal }) => operation('GET /api/v2/debug/refusals', { query: { range } }, { signal }),
  });

/** A check, and what to do about it (`fixes`): the old app's address (`#/settings` + `tab`), an outside page, or only a
    label; an unused one is ''. */
export type { HealthCheck, HealthFix };

export const healthQuery = queryOptions({
  queryKey: ['settings', 'health'],
  queryFn: async ({ signal }) => {
    const h = await operation('GET /api/v2/health', {}, { signal });
    return { checked: h.checked, attention: h.attention, checks: h.checks, stuck: h.stuck, sessions: sessionWorktreesOf(h) };
  },
});

export const changelogQuery = queryOptions({
  queryKey: ['settings', 'changelog'],
  queryFn: ({ signal }) => operation('GET /api/v2/changelog', { query: { kind: 'product', limit: 60 } }, { signal }),
});

/** A product update by hand (owner): a title and its bullets. */
export const addProductUpdate = async (title: string, bullets: string[]) => {
  await api.post('/api/changelog', { title, bullets });
  await queryClient.invalidateQueries({ queryKey: changelogQuery.queryKey });
};

// ---------------------------------------------------------------- model subscriptions (Settings, Providers)

/** A plan or key as the list draws it, with what only the list says (`agents` on it, its place in the rotation,
    whether this person may assign or remove it). */
export type Subscription = ListedModelSubscription;
export type SubscriptionAgent = Subscription['agents'][number];

/** When the plans are read again for a hold, a capacity limit or a reset to end: the soonest one after the last good
    read (`readAt`), so each deadline is read past once, and one a read already came after (still named by a server
    whose clock runs ahead, say) neither reads the whole list again and again nor hides a later one. False with none
    left. A read that failed after its deadline is tried again no faster than every 5 s. */
export function subscriptionsRefresh(subscriptions: readonly Pick<Subscription, 'usage'>[] | undefined, readAt: number, now = Date.now()): number | false {
  let earliest = Infinity;
  for (const { usage } of subscriptions ?? []) {
    for (const end of [usage?.quota_hold_until, usage?.capacity_until, usage?.resets_at]) {
      const at = Date.parse(end ?? '');
      if (at > readAt && at < earliest) earliest = at;
    }
  }
  if (earliest === Infinity) return false;
  const wait = earliest - now;
  return wait > 0 ? Math.min(2_147_483_647, wait) : 5_000;
}

// Timestamp recorded before each model-subscriptions request starts (WeakMap by response object so a deadline passing
// while the server built and returned the response is still > readAt and schedules one follow-up read, without looping).
const subscriptionsStarted = new WeakMap<object, number>();

export const subscriptionsQuery = queryOptions({
  queryKey: ['settings', 'subscriptions'],
  queryFn: async ({ signal }) => {
    const startedAt = Date.now();
    const res = await operation('GET /api/v2/model-subscriptions', {}, { signal });
    subscriptionsStarted.set(res, startedAt);
    return res;
  },
  refetchInterval: ({ state }) => {
    const readAt = state.data ? (subscriptionsStarted.get(state.data) ?? state.dataUpdatedAt) : state.dataUpdatedAt;
    return subscriptionsRefresh(state.data?.subscriptions, readAt);
  },
  refetchIntervalInBackground: true,
});

export const planExitQuery = (person: string) => infiniteQueryOptions({
  queryKey: ['settings', 'plan-exit', person],
  initialPageParam: '',
  queryFn: ({ signal, pageParam }) =>
    operation('GET /api/v2/model-subscriptions/plan-exits/{person}', { path: { person }, query: { after: pageParam || undefined } }, { signal }),
  getNextPageParam: (page) => page.next_after ?? undefined,
});

export const setPlanExit = (person: string, computer: string) => write({
  key: subscriptionsQuery.queryKey,
  wait: true,
  optimistic: (value: ModelSubscriptionList | undefined) => value,
  settle: (value: ModelSubscriptionList | undefined, exit: PlanExit) =>
    value && { ...value, plan_exits: value.plan_exits?.map((current) => current.person_id === person ? exit : current) },
  send: (idempotencyKey) =>
    operation('PUT /api/v2/model-subscriptions/plan-exits/{person}', { path: { person }, body: { runner_id: computer } }, { idempotencyKey }),
}).then((result) => {
  void queryClient.invalidateQueries({ queryKey: planExitQuery(person).queryKey });
  return result;
});

export const removeSubscription = (id: string) =>
  write({
    key: subscriptionsQuery.queryKey,
    wait: true,
    optimistic: (v: ModelSubscriptionList | undefined) => v && { ...v, subscriptions: v.subscriptions.filter((x) => x.id !== id) },
    // The person has said yes already, so runs on it stop and start fresh without a second question.
    send: (idempotencyKey) => operation('DELETE /api/v2/model-subscriptions/{sid}', { path: { sid: id }, query: { confirm: true } }, { idempotencyKey }),
  }).then((result) => {
    void queryClient.invalidateQueries({ queryKey: keys.team.paidBy() });
    void queryClient.invalidateQueries({ queryKey: providersQuery.queryKey }); // Decide may have used it
    return result;
  });

export const refreshSubscription = (id: string) => api.post(`/api/v2/model-subscriptions/${enc(id)}/usage-refresh`, {});

// Ends a held plan's usage-limit hold now: one probe turn decides (backend model_subscriptions.try_now).
export const tryPlanNow = (id: string) =>
  api.post(`/api/v2/model-subscriptions/${enc(id)}/try-now`, {}).then((result) => {
    void queryClient.invalidateQueries({ queryKey: subscriptionsQuery.queryKey });
    return result;
  });

export const editSubscription = (id: string, change: { name?: string; owner_id?: string; max_live_turns?: number }) =>
  write({
    key: subscriptionsQuery.queryKey,
    optimistic: (v: ModelSubscriptionList | undefined) =>
      v && { ...v, subscriptions: v.subscriptions.map((x) => (x.id === id ? { ...x, ...change } : x)) },
    send: (idempotencyKey) =>
      operation('POST /api/v2/model-subscriptions/{sid}', { path: { sid: id }, body: change }, { idempotencyKey }),
  });

/** A key or a token: the secret goes to the server once and is never read back. An empty `owner` is the company. */
export const addSubscription = (kind: string, secret: string, name?: string, owner?: string) =>
  operation('POST /api/v2/model-subscriptions', { body: { kind, secret, ...(name && { name }), ...(owner !== undefined && { owner_id: owner }) } });

/** Tico's own OpenRouter key, new or in the old one's place (backend/openrouter_key.py). Turns OpenRouter's models on. */
export async function saveOpenRouter(secret: string): Promise<void> {
  await api.post('/api/v2/providers/openrouter', { secret });
  await openRouterChanged();
}

export async function removeOpenRouter(): Promise<void> {
  await api.delete('/api/v2/providers/openrouter');
  await openRouterChanged();
}

const openRouterChanged = () =>
  Promise.all([providersQuery.queryKey, modelsQuery.queryKey, ['tools']].map((queryKey) => queryClient.invalidateQueries({ queryKey })));

export const replaceSubscriptionSecret = (id: string, secret: string, confirm?: boolean) =>
  operation('POST /api/v2/model-subscriptions/{sid}', { path: { sid: id }, body: { secret, confirm } });

/** A sign-in on a computer (backend/model_login.py). No `id` and `waking`: its computer is starting; ask again. */
export interface SignIn {
  id?: string;
  kind: string;
  runner_id?: string;
  state?: 'requested' | 'starting' | 'waiting' | 'finishing' | 'done' | 'failed' | 'expired' | 'canceled';
  url?: string | null;
  code?: string | null;
  accepts_code?: boolean;
  code_sent?: boolean;
  message?: string | null;
  computer?: string | null;
  not_yours?: boolean;
  name?: string | null;
  waking?: boolean;
}

export const LIVE_SIGN_IN = ['requested', 'starting', 'waiting', 'finishing'];

/** What the computer says while a sign-in is still going (Antigravity slow to start), or null: never a verdict. */
export const liveNote = (s: Partial<SignIn>): string | null =>
  LIVE_SIGN_IN.includes(s.state ?? 'requested') && s.message ? s.message : null;

export const SIGN_IN_KINDS = ['claude_token', 'claude_login', 'codex_login', 'antigravity_login'] as const;
export type SignInKind = (typeof SIGN_IN_KINDS)[number];

export const startSignIn = (input: { kind: SignInKind; owner_id?: string } | { subscription: string; confirm?: boolean }) =>
  api.post<SignIn | null>('/api/v2/model-subscriptions/connect', input);

/** One read of a sign-in under way. Not a query: its answer holds the provider's one-time code and page, which stay
    in the dialog's state (polled with `poll` from @/lib), never the query cache. */
export async function readSignIn(runner: string, id: string, signal?: AbortSignal): Promise<Partial<SignIn>> {
  try {
    return await api.get<SignIn>(`/api/v2/computers/${enc(runner)}/logins/${enc(id)}`, { signal });
  } catch (error) {
    if (error instanceof ApiError && error.status === 404) return { state: 'failed' };
    throw error;
  }
}

export const sendSignInCode = (runner: string, id: string, code: string) =>
  api.post<SignIn>(`/api/v2/computers/${enc(runner)}/logins/${enc(id)}/code`, { code });

export const cancelSignIn = (runner: string, id: string) => api.post<SignIn>(`/api/v2/computers/${enc(runner)}/logins/${enc(id)}/cancel`, {});

/** One shared Base in the cloud pool's summary (backend/cloud_machines_views.py pool_view). */
export interface CloudPoolBase {
  key: string;
  label: string;
  /** HQ's word for its machine, `none` before it is made, `removing` while a lower count empties it. */
  state: string;
  runner_id: string | null;
  provider?: string;
  runtime?: string;
  bots: number;
  disk_free_pct: number | null;
  disk_free_gb: number | null;
  low_disk: boolean;
  problem: string;
}

/** The company's shared cloud compute as one summary: null until it has a shared Base. */
export interface CloudPool {
  mode: 'auto' | 'fixed';
  min: number;
  max: number;
  count: number;
  always_on?: boolean;
  pause_minutes?: number | null;
  bases: CloudPoolBase[];
  overflow_running: number;
  overflow: { key: string; label: string; runner_id?: string | null; provider?: string; runtime?: string; guests: number }[];
  working_bots: number;
  health: 'healthy' | 'attention';
  problem: string;
  last_change: { at: number; from: number; to: number; reason: string; by: string; summary: string } | null;
}

export const CLOUD_PROVIDERS = ['boat', 'agent37', 'aws'] as const;
export type CloudProviderId = (typeof CLOUD_PROVIDERS)[number];

/** One compute provider (backend/cloud_machines_cluster.py view): `available` is HQ's offer, `enabled` the company's choice. */
export interface CloudProvider {
  id: CloudProviderId;
  label: string;
  enabled: boolean;
  available: boolean;
  runtime: string;
  runtimes: string[];
  size: string;
  sizes: string[];
  machines: number;
}

/** Where new cloud machines are made, and the one-agent sandboxes counted awake and asleep. */
export interface CloudCluster {
  default_provider: CloudProviderId;
  providers: CloudProvider[];
  routing: { docker_or_heavy_provider: CloudProviderId; default_sandbox_provider: CloudProviderId };
  sandboxes?: { provider: CloudProviderId; runtime: string; awake: number; asleep: number; total: number };
}

/** Whether this server can add Tico Cloud machines to its own (backend/hybrid_cloud.py status): `reason` is why they
    wait, '' when nothing does. */
export interface HybridCloud {
  mode: 'hosted' | 'hybrid' | 'standalone';
  reason: string;
  billing_url: string | null;
  linked: boolean;
}

/** GET /api/v2/cloud-machines: `shared` and `cluster` are null where Tico Cloud offers no machines. */
export interface CloudMachines {
  offered: boolean;
  shared: { pool?: CloudPool | null } | null;
  cluster?: CloudCluster | null;
  hybrid?: HybridCloud;
}

export const cloudMachinesQuery = queryOptions({
  queryKey: ['settings', 'cloud-machines'],
  queryFn: ({ signal }) => api.get<CloudMachines>('/api/v2/cloud-machines', { signal }),
});

/** Whether overflow machines may start at all: the company settings a Pool's Burst overflow needs (admins). */
export const burstAutoscaleQuery = queryOptions({
  queryKey: ['settings', 'burst-autoscale'],
  queryFn: ({ signal }) => operation('GET /api/v2/settings/burst-autoscale', {}, { signal }),
});

export const poolQuery = (pool: string) => queryOptions({
  queryKey: ['settings', 'pools', pool],
  queryFn: ({ signal }) => operation('GET /api/v2/pools/{pool}', { path: { pool } }, { signal }),
});

// Resolve a complete page before offering standalone computers. A missing membership could let
// someone pick a machine already in a different Pool.
export const poolsQuery = queryOptions({
  queryKey: ['settings', 'pools'],
  queryFn: async ({ client, signal }) => {
    const pools: PoolDetail[] = [];
    let offset: number | null = 0;
    while (offset !== null) {
      const page: OperationAnswer<'GET /api/v2/pools'> = await operation('GET /api/v2/pools', { query: { offset } }, { signal });
      pools.push(...await Promise.all(page.pools.map(({ id }) => client.fetchQuery({ ...poolQuery(id), staleTime: 0 }))));
      offset = page.next_offset;
    }
    return pools;
  },
});

export function pooledIds(pools: PoolDetail[], cloud?: CloudPool | null) {
  return new Set([
    ...pools.flatMap((p) => p.members.map((m) => m.runner_id)),
    ...(cloud?.overflow ?? []).map((o) => o.runner_id),
  ]);
}

async function changePool<T>(request: Promise<T>) {
  const answer = await request;
  await Promise.all([poolsQuery.queryKey, cloudMachinesQuery.queryKey, burstAutoscaleQuery.queryKey, ['team', 'computers']].map(
    (queryKey) => queryClient.invalidateQueries({ queryKey }),
  ));
  return answer;
}

export const createPool = (name: string) =>
  changePool(operation('POST /api/v2/pools', { body: { name } }));
export const updatePool = (pool: string, body: PoolChange) =>
  changePool(operation('PATCH /api/v2/pools/{pool}', { path: { pool }, body }));
export const deletePool = (pool: string) =>
  changePool(operation('DELETE /api/v2/pools/{pool}', { path: { pool } }));
export const addPoolMember = (pool: string, runner_id: string) =>
  changePool(operation('POST /api/v2/pools/{pool}/members', { path: { pool }, body: { runner_id } }));
export const removePoolMember = (pool: string, runner_id: string) =>
  changePool(operation('DELETE /api/v2/pools/{pool}/members/{runner_id}', { path: { pool, runner_id } }));

/** What changes in the cluster; what is left out stays. Boat is always enabled: overflow runs there. */
export type CloudClusterChange = {
  default_provider?: CloudProviderId;
  providers?: Partial<Record<Exclude<CloudProviderId, 'boat'>, { enabled: boolean }>>;
};

export const setCloudCluster = (change: CloudClusterChange) =>
  write({
    key: cloudMachinesQuery.queryKey,
    optimistic: (v: CloudMachines | undefined) => {
      if (!v?.cluster) return v;
      const asked: Partial<Record<CloudProviderId, { enabled: boolean }>> = change.providers ?? {};
      return {
        ...v,
        cluster: {
          ...v.cluster,
          default_provider: change.default_provider ?? v.cluster.default_provider,
          providers: v.cluster.providers.map((p) => ({ ...p, ...asked[p.id] })),
        },
      };
    },
    send: (idempotencyKey) => api.post<{ cluster: CloudCluster }>('/api/v2/cloud-machines/cluster', change, { idempotencyKey }),
    settle: (v: CloudMachines | undefined, answer) => v && { ...v, cluster: answer.cluster },
  });

/** One computer as GET /api/v2/operations draws it (ui/app/settings.ts SettingsMachine). */
export interface Computer {
  id: string;
  label?: string;
  owner_id?: string;
  revoked_at?: string | null;
  gateway_fallback?: boolean;
  online?: boolean;
  cloud_machine?: { shared?: boolean; bot?: string; mode?: string } | null;
  readiness?: { bots?: Record<string, { ready?: boolean }> } | null;
}

export const computersQuery = queryOptions({
  queryKey: ['settings', 'computers'],
  queryFn: async ({ signal }) => (await api.get<{ machines?: Computer[] }>('/api/v2/operations', { signal })).machines ?? [],
});

const patchComputer = (rid: string, change: Partial<Computer>) => <C extends { id: string }>(v: C[] | undefined) =>
  v?.map((c) => (c.id === rid ? { ...c, ...change } : c));
/** Settings and the teammate pages read the computers apart: a change shows in both at once. The team key is written out:
    importing the team's queries here would load the action registry before this file is done. */
const computerKeys = [computersQuery.queryKey, ['team', 'computers']];

export const labelComputer = (rid: string, label: string) =>
  write({
    key: computerKeys,
    optimistic: patchComputer(rid, { label }),
    send: (idempotencyKey) => operation('POST /api/v2/computers/{rid}/label', { path: { rid }, body: { label } }, { idempotencyKey }),
  });

export const removeComputer = (rid: string) =>
  write({
    key: computerKeys,
    optimistic: patchComputer(rid, { revoked_at: new Date().toISOString() }),
    send: (idempotencyKey) => api.post(`/api/v2/computers/${enc(rid)}/revoke`, {}, { idempotencyKey }),
  });

export const setGatewayFallback = (rid: string, on: boolean) =>
  write({
    key: computerKeys,
    optimistic: patchComputer(rid, { gateway_fallback: on }),
    send: (idempotencyKey) => api.post(`/api/v2/computers/${enc(rid)}/gateway-fallback`, { on }, { idempotencyKey }),
  });

/** A one-time code a new computer enrolls with: shown once. */
export const enrollComputer = (operator: string) => api.post<{ code: string }>('/api/v2/enrollments', { operator });

/** GET /api/v2/models: the catalogue (backend/providers.py MODEL_CATALOG) and the providers turned on. A model's
    `harnesses`: the ones that run it; none listed means any. */
export type CatalogModel = OperationAnswer<'GET /api/v2/models'>['models'][number];

export const modelsQuery = queryOptions({
  queryKey: ['settings', 'models'],
  queryFn: ({ signal }) =>
    operation('GET /api/v2/models', {}, { signal }),
});

/** GET /api/v2/providers: the model a new agent uses and the one meetings reply on ('' for each agent's own). */
export interface ProvidersView {
  enabled: string[];
  default: { runtime?: string; model?: string };
  revision: number;
  meeting_model?: string;
  /** Which provider answers Decide now, in the server's words; an older server sends none. */
  decide?: { mode: 'gateway' | 'typesafe' | 'byo_env' | 'byo_key' | 'off'; label: string };
  /** Whether Tico holds an OpenRouter key; an older server sends none. */
  openrouter_connected?: boolean;
}

export const providersQuery = queryOptions({
  queryKey: ['settings', 'providers'],
  queryFn: ({ signal }) => api.get<ProvidersView>('/api/v2/providers', { signal }),
});

/** The owner's defaults, against the revision on screen; the providers turned on are sent back unchanged. */
export const setDefaults = async (change: { model?: string; meeting?: string }) => {
  const before = queryClient.getQueryData<ProvidersView>(providersQuery.queryKey);
  await write({
    key: providersQuery.queryKey,
    optimistic: (v: ProvidersView | undefined) =>
      v && {
        ...v,
        default: change.model === undefined ? v.default : { ...v.default, model: change.model },
        meeting_model: change.meeting ?? v.meeting_model,
      },
    send: (idempotencyKey) =>
      api.put<ProvidersView>(
        '/api/v2/providers',
        {
          enabled: before?.enabled ?? [],
          model: change.model ?? before?.default.model ?? '',
          expected_revision: before?.revision ?? 0,
          ...(change.meeting === undefined ? {} : { meeting_model: change.meeting }),
        },
        { idempotencyKey },
      ),
  });
  // The catalog's own `default` follows the saved one.
  void queryClient.invalidateQueries({ queryKey: modelsQuery.queryKey });
};

// ---------------------------------------------------------------- agents: retired ones, owners, access, mail, stopped runs

/** An agent as GET /api/v2/bots?include_archived=1 lists it: who may bring a retired one back. `id` is left off an
    agent the caller may only see. */
export type BotListed = OperationAnswer<'GET /api/v2/bots'>[number];

/** All the agent list, its pickers and its retired rows read of each agent: the server works out nothing else
    (GET /api/v2/bots `fields`). */
export const BOT_LIST_FIELDS = 'id,slug,display_name,state,owner_id,bot_owners';

export const botsQuery = queryOptions({
  queryKey: ['settings', 'bots'],
  queryFn: ({ signal }) => operation('GET /api/v2/bots', { query: { include_archived: '1', fields: BOT_LIST_FIELDS } }, { signal }),
});

export const restoreAgent = (bot: string) =>
  write({
    key: botsQuery.queryKey,
    optimistic: (v: BotListed[] | undefined) => v?.map((b) => ((b.id ?? b.slug) === bot ? { ...b, state: 'active' } : b)),
    send: (idempotencyKey) => api.post(`/api/v2/bots/${enc(bot)}/restore`, {}, { idempotencyKey }),
  });

/** Add and take away co-owners (person ids); the agent's creator always stays. */
export const setCoOwners = (bot: string, add: string[], remove: string[]) =>
  write({
    key: botsQuery.queryKey,
    optimistic: (v: BotListed[] | undefined) =>
      v?.map((b) => {
        if ((b.id ?? b.slug) !== bot) return b;
        const kept = (b.bot_owners ?? []).filter((o) => !remove.includes(o.id));
        return { ...b, bot_owners: [...kept, ...add.filter((id) => !kept.some((o) => o.id === id)).map((id) => ({ id }))] };
      }),
    send: (idempotencyKey) => api.post(`/api/v2/bots/${enc(bot)}/co-owners`, { add, remove }, { idempotencyKey }),
  });

/** Who sees, reads and writes to an agent: everyone, or the people, teams and agents named. */
export type Audience = BotAccessView['see'];
export type BotAccess = BotAccessView;

export const botAccessQuery = (bot: string) =>
  queryOptions({
    queryKey: ['settings', 'bot-access', bot],
    queryFn: ({ signal }) => operation('GET /api/v2/bots/{bot}/access', { path: { bot } }, { signal }),
  });

export const setBotAccess = (bot: string, change: Pick<BotAccess, 'see' | 'read' | 'write'>) => {
  const key = botAccessQuery(bot).queryKey;
  const revision = queryClient.getQueryData<BotAccess>(key)?.revision ?? 0;
  return write({
    key,
    optimistic: (v: BotAccess | undefined) => v && { ...v, ...change },
    send: (idempotencyKey) => operation('PUT /api/v2/bots/{bot}/access', { path: { bot }, body: { ...change, revision } }, { idempotencyKey }),
  });
};

export interface BotMail {
  set?: boolean;
  outbound_send: boolean;
  sending_policy?: string;
  company_send?: boolean;
}

export const botMailQuery = (bot: string) =>
  queryOptions({
    queryKey: ['settings', 'bot-mail', bot],
    queryFn: ({ signal }) => api.get<BotMail>(`/api/v2/bots/${enc(bot)}/mail-settings`, { signal }),
  });

export const setBotMail = (bot: string, on: boolean) =>
  write({
    key: botMailQuery(bot).queryKey,
    optimistic: (v: BotMail | undefined) => v && { ...v, outbound_send: on },
    send: (idempotencyKey) => api.post(`/api/v2/bots/${enc(bot)}/mail-settings`, { outbound_send: on }, { idempotencyKey }),
  });

/** A run that stopped part way (GET /api/v2/bots/{bot}/execution-review): try it again or let it go. */
export interface StoppedRun {
  id: string;
  run_id: string;
  stopped: 'read' | 'restarted' | 'timeout' | 'changed' | 'twice' | 'unknown' | string;
  reason?: string;
  request?: string;
  run?: { final_text?: string | null; started_at?: string | null; created_at?: string | null } | null;
  task?: { title?: string; status?: string; owner_name?: string } | null;
  pending_decision?: { decision?: string } | null;
  /** What the run streamed before it stopped, when it saved no final answer. */
  output?: { text?: string }[];
  /** The tools that may have changed something. */
  acted?: string[];
  tools?: { tool: string; summary?: string; status?: string; nested?: boolean }[];
}

export const stoppedRunsQuery = (bot: string) =>
  queryOptions({
    queryKey: ['settings', 'stopped-runs', bot],
    queryFn: async ({ signal }) => (await api.get<{ jobs?: StoppedRun[] }>(`/api/v2/bots/${enc(bot)}/execution-review`, { signal })).jobs ?? [],
  });

/** Retrying is safe only when the run stopped before it could have acted. */
export const SAFE_RETRY = ['read', 'restarted', 'timeout'];

const RECONCILE_NOTE = {
  resume: 'The human chose to retry this request. Check existing work and external effects before repeating any step.',
  dismiss: 'The human chose not to retry this delivery. Inspect the task separately.',
};

export const reconcileRun = (bot: string, job: string, run: string, decision: 'resume' | 'dismiss', detail = '') =>
  write({
    key: stoppedRunsQuery(bot).queryKey,
    wait: true,
    optimistic: (v: StoppedRun[] | undefined) => v?.filter((j) => j.id !== job),
    send: (idempotencyKey) =>
      api.post<{ deferred?: boolean }>(
        `/api/v2/jobs/${enc(job)}/reconcile`,
        {
          run_id: run,
          decision,
          note: `${RECONCILE_NOTE[decision]}${detail.trim() ? ` Details: ${detail.trim()}` : ''}`.slice(0, 4000),
          acknowledge_uncertain_effects: true,
        },
        { idempotencyKey },
      ),
  });

// ---------------------------------------------------------------- a destination that changes (409 destination_change)

/** The server's 409 when a saved address changes and credentials were saved for the old one. */
export interface DestinationChange {
  name: string;
  old: string;
  new: string;
  /** The saved credentials, by label. */
  credentials: string[];
}

export type DestinationChoice = 'keep' | 'clear';

const addressOf = (v: unknown) => (typeof v === 'object' && v ? String((v as { address?: unknown }).address ?? '') : String(v ?? ''));

/** The change the server asks about, or null when the error is anything else. */
export function destinationChange(e: unknown): DestinationChange | null {
  if (!(e instanceof ApiError) || e.code !== 'destination_change') return null;
  const x = e.extra;
  return {
    name: String(x.name || x.integration || 'it'),
    old: addressOf(x.old),
    new: addressOf(x.new),
    credentials: Array.isArray(x.credentials) ? x.credentials.map(String) : [],
  };
}

/** Send a change of address; when the server asks what to do with the old address's credentials, ask the person
    (`ask` resolves null for Cancel) and send again with their answer. Cancel saves nothing. */
export async function withDestination<T>(
  send: (credentials?: DestinationChoice) => Promise<T>,
  ask: (change: DestinationChange) => Promise<DestinationChoice | null>,
): Promise<T> {
  try {
    return await send();
  } catch (e) {
    const change = destinationChange(e);
    if (!change) throw e;
    const choice = await ask(change);
    if (!choice) throw new Error('Nothing was saved', { cause: e });
    return send(choice);
  }
}

// ---------------------------------------------------------------- Tico Gateway: its key and address (owner)

/** GET /api/v2/providers/gateway (backend gateway_connection.view): never the key, only its preview, to the owner. */
export interface GatewayView {
  connected: boolean;
  url: string;
  default_url: string;
  /** false: set by the server's environment, not here. */
  editable: boolean;
  source?: string;
  /** The key came with the install or the company link; nobody pasted it. */
  automatic?: boolean;
  preview?: string;
  revision?: number;
}

export const gatewayQuery = queryOptions({
  queryKey: ['settings', 'gateway'],
  queryFn: ({ signal }) => api.get<GatewayView>('/api/v2/providers/gateway', { signal }),
});

/** A new key (left out to keep the saved one) and the address ('' for Tico's), against the revision on screen. The
    route keeps no receipt (the key must not be stored), so no idempotency key. `credentials` answers a held move. */
export async function saveGateway(change: { url: string; key?: string; credentials?: DestinationChoice }): Promise<GatewayView> {
  const before = queryClient.getQueryData<GatewayView>(gatewayQuery.queryKey);
  const saved = await api.put<GatewayView>('/api/v2/providers/gateway', { ...change, expected_revision: before?.revision ?? 0 });
  gatewayChanged(saved);
  return saved;
}

/** Forgets a pasted key. The server refuses one its environment sets. */
export async function clearGateway(): Promise<GatewayView> {
  const left = await api.delete<GatewayView>('/api/v2/providers/gateway');
  gatewayChanged(left);
  return left;
}

/* Decide asks the Gateway first, its key lists the cloud machines on offer, and suggestions are shared over it. */
function gatewayChanged(view: GatewayView) {
  queryClient.setQueryData(gatewayQuery.queryKey, view);
  for (const { queryKey } of [providersQuery, cloudMachinesQuery, suggestionsQuery]) void queryClient.invalidateQueries({ queryKey });
}

/** What an agent's tasks run on, as the agent row carries it (`reasoning_effort`; the write takes `effort`). */
export type TaskModel = TaskModelSetting;

/** The model an agent's tasks run on; null runs them on the agent's own model. `warning`: a cheaper pick on an agent
    that sends, spends or publishes, in plain words; it still saves. */
export const setTaskModel = (bot: string, pick: BotTaskChoice | null, revision: number) =>
  operation('POST /api/v2/bots/{bot}/task-model', { path: { bot }, body: { task_model: pick, expected_revision: revision } });

// ---------------------------------------------------------------- privacy (owner; backend/census.py, backend/suggestions.py)

export interface UsageCountView {
  enabled: boolean;
  /** Why nothing is sent: "setting" when it was turned off here, else what outside this page keeps it off. */
  off_by: string;
  install_id: string;
  /** '' until the owner has seen what is counted: a self-run server sends nothing before that. */
  notice: '' | 'shown' | 'dismissed';
}

const COUNT = '/api/v2/system/usage-count';

export const usageCountQuery = queryOptions({
  queryKey: ['settings', 'usage-count'],
  queryFn: ({ signal }) => api.get<UsageCountView>(COUNT, { signal }),
});

export const setUsageCount = (enabled: boolean) =>
  write({
    key: usageCountQuery.queryKey,
    optimistic: (v: UsageCountView | undefined) => v && { ...v, enabled, off_by: enabled ? '' : 'setting', notice: v.notice || 'dismissed' },
    send: (idempotencyKey) => api.put(COUNT, { enabled }, { idempotencyKey }),
  });

export const dismissUsageNotice = () =>
  write({
    key: usageCountQuery.queryKey,
    optimistic: (v: UsageCountView | undefined) => v && { ...v, notice: 'dismissed' as const },
    send: (idempotencyKey) => api.post(`${COUNT}/notice`, { state: 'dismissed' }, { idempotencyKey }),
  });

/** The new ID is the server's to make, so it shows once the server has answered. */
export const resetInstallId = async () => {
  queryClient.setQueryData(usageCountQuery.queryKey, await api.post<UsageCountView>(`${COUNT}/reset`, {}));
};

export interface SuggestionPrivacy {
  share_stats_for_suggestions: boolean;
  report_suggestion_outcomes: boolean;
  /** Sharing goes over Tico Gateway: false on a server without it. */
  available: boolean;
}

export const suggestionsQuery = queryOptions({
  queryKey: ['settings', 'suggestions'],
  queryFn: ({ signal }) => api.get<SuggestionPrivacy>('/api/v2/system/suggestions', { signal }),
});

export const setSuggestionPrivacy = (field: 'share_stats_for_suggestions' | 'report_suggestion_outcomes', on: boolean) =>
  write({
    key: suggestionsQuery.queryKey,
    optimistic: (v: SuggestionPrivacy | undefined) => v && { ...v, [field]: on },
    send: (idempotencyKey) => api.put('/api/v2/system/suggestions', { [field]: on }, { idempotencyKey }),
  });

// ---------------------------------------------------------------- computers: sleep when idle, hosted servers

/** GET /api/v2/sleep: one setting for the company's hosted server (and, with `runners`, its agents' computers). */
export type SleepView = OperationAnswer<'GET /api/v2/sleep'>['sleep'];

export const sleepQuery = queryOptions({
  queryKey: ['settings', 'sleep'],
  queryFn: async ({ signal }) => (await operation('GET /api/v2/sleep', {}, { signal })).sleep,
});

export const setSleep = (change: { hours: number } | { runners: boolean }) =>
  write({
    key: sleepQuery.queryKey,
    optimistic: (v: SleepView | undefined) => v && { ...v, ...change },
    send: (idempotencyKey) => operation('POST /api/v2/sleep', { body: change }, { idempotencyKey }),
  });

export interface HostedServer {
  server_id: string;
  kind: string;
  power: 'on' | 'stopped' | string;
}

/** `ok` with the servers HQ hosts; `deactivated` once hosting ended; anything else draws nothing. */
export const hostedQuery = queryOptions({
  queryKey: ['settings', 'hosted'],
  queryFn: ({ signal }) => api.get<{ state: string; servers?: HostedServer[] }>('/api/v2/hosted-servers', { signal }),
});

export const startServer = (id: string) =>
  api.post<{ state: string; message?: string; credit_url?: string }>(`/api/v2/hosted-servers/${enc(id)}/start`, {});

// ---------------------------------------------------------------- settings search (GET /api/v2/settings/catalog)

export interface SettingHit {
  key: string;
  name: string;
  where?: string;
  who?: string;
  /** The old app's address, '#/settings/<tab>/<card>' or '#/usage'. */
  card?: string;
}

export const settingsCatalogQuery = (q: string) =>
  queryOptions({
    queryKey: ['settings', 'catalog', q],
    queryFn: async ({ signal }) =>
      (await api.get<{ settings?: SettingHit[] }>(`/api/v2/settings/catalog?limit=40&q=${enc(q.slice(0, 200))}`, { signal })).settings ?? [],
  });

// ---- usage (anchor: the Usage builder adds its calls below) ----

export type UsageRange = 'today' | '7d' | '30d' | 'month';

/** Days are UTC, as the server counts them. 7 days is today and six back. */
export function rangeDays(range: UsageRange, now = new Date()): { from: string; to: string } {
  const day = (d: Date) => d.toISOString().slice(0, 10);
  const to = day(now);
  const back = (n: number) => day(new Date(now.getTime() - n * 86_400_000));
  if (range === 'today') return { from: to, to };
  if (range === '7d') return { from: back(6), to };
  if (range === '30d') return { from: back(29), to };
  return { from: `${to.slice(0, 8)}01`, to };
}

export type { UsageRow };

export interface UsageView {
  from: string;
  to: string;
  totals: UsageFigures;
  rows: UsageRow[];
  choices: UsageChoices;
}

function usageView(u: Usage): UsageView {
  return {
    from: u.from,
    to: u.to,
    totals: u.totals,
    rows: u.rows ?? [],
    choices: {
      departments: u.departments ?? [],
      dimensions: u.dimensions ?? {},
      labels: u.dimension_labels ?? {},
    },
  };
}

export const usageQuery = (range: UsageRange, group: 'bot' | 'day' | 'model') =>
  queryOptions({
    queryKey: ['usage', range, group],
    queryFn: async ({ signal }) => {
      const { from, to } = rangeDays(range);
      const u = await operation('GET /api/v2/usage', { query: { from, to, group } }, { signal });
      return usageView(u);
    },
  });

export interface AgentUsage {
  totals: UsageFigures;
  tasks: UsageValueRow[];
  models: UsageValueRow[];
}

export const agentUsageQuery = (range: UsageRange, bot: string) =>
  queryOptions({
    queryKey: ['usage', range, 'agent', bot],
    queryFn: async ({ signal }) => {
      const { from, to } = rangeDays(range);
      const u = await operation('GET /api/v2/usage', { query: { from, to, group: 'bot', bot } }, { signal });
      return { totals: u.totals, tasks: u.tasks ?? [], models: u.models ?? [] } satisfies AgentUsage;
    },
  });

export const limitsQuery = queryOptions({
  queryKey: ['usage', 'limits'],
  queryFn: ({ signal }) => operation('GET /api/v2/usage/limits', {}, { signal }),
});

/** An agent's monthly limit in dollars; null takes it off (the company's default then holds). */
/** An agent's own limit for one period (a month's unless `period` says), null to follow the company default. Only
    that field is sent: the others keep theirs. */
export const setLimit = (bot: string, amount: number | null, period: LimitPeriod = 'monthly') =>
  write({
    key: limitsQuery.queryKey,
    optimistic: (v: UsageLimits | undefined) => {
      const cur = v?.bots[bot];
      if (!v || !cur) return v;
      if (period !== 'monthly') {
        const shown = amount ?? v.default[`${period}_usd`] ?? null;
        return { ...v, bots: { ...v.bots, [bot]: { ...cur, [`own_${period}_usd`]: amount, [`${period}_usd`]: shown } } };
      }
      const shown = amount ?? v.default.monthly_usd;
      const percent = shown ? Math.round((monthSpent(cur) / shown) * 100) : 0;
      return { ...v, bots: { ...v.bots, [bot]: { ...cur, own_monthly_usd: amount, monthly_usd: shown, percent } } };
    },
    send: (idempotencyKey) =>
      operation('PUT /api/v2/usage/limits/{bot}', { path: { bot }, body: { [`${period}_usd`]: amount } }, { idempotencyKey }),
  });

export const setDefaultLimit = (monthly: number | null) =>
  write({
    key: limitsQuery.queryKey,
    optimistic: (v: UsageLimits | undefined) => v && { ...v, default: { ...v.default, monthly_usd: monthly } },
    send: (idempotencyKey) => operation('PUT /api/v2/usage/limits', { body: { monthly_usd: monthly } }, { idempotencyKey }),
  });

/** Whether plan runs count against the limits (the company default's switch); the amounts keep their values. */
export const setCountPlanRuns = (on: boolean) =>
  write({
    key: limitsQuery.queryKey,
    optimistic: (v: UsageLimits | undefined) => v && { ...v, default: { ...v.default, count_subscription: on } },
    send: (idempotencyKey) => operation('PUT /api/v2/usage/limits', { body: { count_subscription: on } }, { idempotencyKey }),
  });

/** Cancel queued automatic wakes and waits; tasks, people's messages and running work stay. */
export const purgeQueue = (scope: string) =>
  operation('POST /api/v2/usage/queues/purge', { body: { scope } });

// ---------------------------------------------------------------- contacts: types and their fields (/api/v2/entities)

export interface ContactType {
  key: string;
  name: string;
  plural_name?: string | null;
  description?: string | null;
  built_in: boolean | number;
}

export interface ContactField {
  key: string;
  name: string;
  description?: string | null;
  value_type: string;
  /** 'tico', or 'connection:<id>' for a field a connection fills. */
  owner: string;
  required: boolean;
}

export const contactTypesQuery = queryOptions({
  queryKey: ['settings', 'contact-types'],
  queryFn: async ({ signal }) => {
    const [t, n] = await Promise.all([
      api.get<{ types: ContactType[] }>('/api/v2/entities/types', { signal }),
      api.get<{ counts: { type: string; count: number; approximate: boolean }[] }>('/api/v2/entities/counts', { signal }),
    ]);
    const count = new Map(n.counts.map((c) => [c.type, c]));
    return t.types.map((type) => ({ ...type, count: count.get(type.key)?.count ?? 0, approximate: !!count.get(type.key)?.approximate }));
  },
});

export const contactTypeQuery = (type: string) =>
  queryOptions({
    queryKey: ['settings', 'contact-types', type],
    queryFn: ({ signal }) => api.get<{ attributes: ContactField[] }>(`/api/v2/entities/types/${enc(type)}`, { signal }),
  });

/** The kinds a field can be without a list of options. */
export const FIELD_KINDS = ['text', 'number', 'currency', 'date', 'checkbox', 'email', 'phone', 'url', 'rating'] as const;
export type FieldKind = (typeof FIELD_KINDS)[number];

export const addContactField = (type: string, name: string, kind: FieldKind, description: string) =>
  api.post<{ key: string; type: string }>(
    `/api/v2/entities/types/${enc(type)}/attributes`,
    {
      key: name
        .toLowerCase()
        .replace(/[^a-z0-9]+/g, '_')
        .replace(/^_+|_+$/g, '')
        .slice(0, 60),
      name,
      value_type: kind,
      description,
    },
  );

// ---- company gaps (anchor: General, People, tokens, Security and Tico support add their calls below) ----

// People: who can join, the agents a person may have, and the people who left.

/** What GET /api/v2/access also says (backend/access.py view) that AccessView leaves out. */
export interface AccessJoin {
  /** The owner's own company domain, when it is not public mail. */
  home_domain?: string;
  /** "domain": anyone at home_domain may sign in; "admin": only people added here. */
  join?: 'domain' | 'admin';
  member_bot_limit?: number;
}
export type AccessFull = AccessView & AccessJoin;

/** Who may join by signing in (owner): the whole lists, against the revision on screen (PUT /api/v2/access/allow). */
export const setAllowed = (allowed: string[], domains: string[]) => {
  const revision = queryClient.getQueryData<AccessView>(accessQuery.queryKey)?.revision ?? 0;
  return write({
    key: accessQuery.queryKey,
    optimistic: (v: AccessFull | undefined) =>
      v && {
        ...v,
        allowed,
        allowed_domains: domains,
        join: v.home_domain && domains.includes(v.home_domain) ? ('domain' as const) : ('admin' as const),
      },
    send: (idempotencyKey) =>
      api.put('/api/v2/access/allow', { allowed, allowed_domains: domains, expected_revision: revision }, { idempotencyKey }),
  });
};

/** How many active agents one member may have (owners and admins). */
export const setAgentLimit = (limit: number) =>
  write({
    key: accessQuery.queryKey,
    optimistic: (v: AccessFull | undefined) => v && { ...v, member_bot_limit: limit },
    send: (idempotencyKey) => api.put('/api/v2/access/limits', { member_bot_limit: limit }, { idempotencyKey }),
  });

export const restorePerson = (pid: string) =>
  write({
    key: accessQuery.queryKey,
    optimistic: patchPerson(pid, { left: false }),
    // The answer says what came back and which plans the person must reconnect (backend/leaving.py restore).
    send: (idempotencyKey) => api.post<{ person: string; restored?: Restored }>(`/api/v2/access/humans/${enc(pid)}`, { left: false }, { idempotencyKey }),
  });

/** Remove a left person with no history, for good (owner; backend/people_remove.py). */
export const forgetPerson = (pid: string) =>
  write({
    key: accessQuery.queryKey,
    wait: true,
    optimistic: (v: AccessView | undefined) => v && { ...v, people: v.people.filter((p) => p.id !== pid) },
    send: (idempotencyKey) => operation('DELETE /api/v2/humans/{pid}', { path: { pid } }, { idempotencyKey }),
  });

/** Add a person and send no email: the old app's plain Add. */

// Tokens: everyone's, for owners and admins (GET /api/v2/access/tokens), revoked with the same call as your own.

export interface CompanyToken extends PersonalToken {
  human?: string;
  name?: string;
  email?: string;
}

export const allTokensQuery = queryOptions({
  queryKey: ['settings', 'all-tokens'],
  queryFn: ({ signal }) => api.get<{ tokens: CompanyToken[] }>('/api/v2/access/tokens', { signal }),
});

export const revokeAnyToken = (id: string) => {
  const gone = (v: { tokens: PersonalToken[] } | undefined) =>
    v && { ...v, tokens: v.tokens.map((t) => (t.id === id ? { ...t, revoked_at: new Date().toISOString() } : t)) };
  return write({
    key: [allTokensQuery.queryKey, tokensQuery.queryKey],
    optimistic: gone,
    send: (idempotencyKey) => operation('POST /api/v2/me/tokens/{token_id}/revoke', { path: { token_id: id }, body: {} }, { idempotencyKey }),
  });
};

// Screening: what it caught lately (on GET /api/v2/screening).

export type ScreeningCaught = ScreeningView['recent'][number];

// Tico support signs in for a while, from one of the person's own open requests (backend/modules/support/support_access.py).

export interface SupportSession {
  id: string;
  ticket_id: string;
  tier: 'app' | 'full';
  started_at: string;
  expires_at: string;
  seconds_left?: number;
  ended_at?: string | null;
  end_reason?: string | null;
}

export interface SupportAccessView {
  available: boolean;
  off_reason?: string;
  active: SupportSession | null;
  last: SupportSession | null;
  sessions: SupportSession[];
  can_start: boolean;
  can_full: boolean;
}

export const supportAccessQuery = queryOptions({
  queryKey: ['settings', 'support-access'],
  queryFn: ({ signal }) => api.get<SupportAccessView>('/api/v2/support/access', { signal }),
});

/** The person's own requests to Tico support: a sign-in is let in against an open one. */
export const supportTicketsQuery = queryOptions({
  queryKey: ['settings', 'support-tickets'],
  queryFn: async ({ signal }) =>
    (await api.get<{ tickets?: { id: string; status: string; created_at: string; pending?: boolean }[] }>('/api/v2/support/tickets', { signal }))
      .tickets ?? [],
});

export interface SupportLogLine {
  created_at: string;
  by: string;
  method: string;
  path: string;
  status: number | string;
}

export const supportLogQuery = (sid: string) =>
  queryOptions({
    queryKey: ['settings', 'support-log', sid],
    queryFn: async ({ signal }) => (await api.get<{ log?: SupportLogLine[] }>(`/api/v2/support/access/${enc(sid)}/log`, { signal })).log ?? [],
  });

export const startSupportAccess = (ticket: string, tier: 'app' | 'full', hours: number) =>
  write({
    key: supportAccessQuery.queryKey,
    optimistic: (v: SupportAccessView | undefined) => v,
    send: (idempotencyKey) => api.post('/api/v2/support/access', { ticket_id: ticket, tier, hours }, { idempotencyKey }),
  });

export const stopSupportAccess = (sid: string) =>
  write({
    key: supportAccessQuery.queryKey,
    optimistic: (v: SupportAccessView | undefined) => v && { ...v, active: null },
    send: (idempotencyKey) => api.post(`/api/v2/support/access/${enc(sid)}/stop`, {}, { idempotencyKey }),
  });

// General: the team icon and repositories.

/** PNG, JPEG or WebP up to 1 MB, sent as the file itself (owner; backend/team_icon.py). */
export const setTeamIcon = (file: Blob) => api.post<{ url: string }>('/api/v2/team/icon', file);

export type Repo = Repository;
export type ProductRepoPreview = ProductRepositoryPreview;
export type RepoList = RepositoryList;

export const repositoriesQuery = queryOptions({
  queryKey: ['settings', 'repositories'],
  queryFn: ({ signal }) => operation('GET /api/v2/repositories', {}, { signal }),
});

/** `owner/repo` as the route's two path parts. */
const repoPath = (name: string) => {
  const [owner = '', ...rest] = name.split('/');
  return { owner, repo: rest.join('/') };
};

/** Put a repository in use or take it out, or change its setup command (blank hands it back to tico.json). */
export const setRepo = (name: string, change: { enabled?: boolean; setup_command?: string }) =>
  write({
    key: repositoriesQuery.queryKey,
    optimistic: (v: RepoList | undefined) =>
      v && { ...v, repositories: v.repositories.map((r) => (r.full_name === name ? { ...r, ...change } : r)) },
    send: (idempotencyKey) => operation('PUT /api/v2/repositories/{owner}/{repo}', { path: repoPath(name), body: change }, { idempotencyKey }),
  });

export const setNewAgentRepos = (value: 'own' | 'read' | 'all') =>
  write({
    key: repositoriesQuery.queryKey,
    optimistic: (v: RepoList | undefined) => v && { ...v, new_bot_default: value },
    send: (idempotencyKey) => operation('PUT /api/v2/repositories/settings', { body: { new_bot_default: value } }, { idempotencyKey }),
  });

export const refreshRepos = () =>
  write({
    key: repositoriesQuery.queryKey,
    optimistic: (v: RepoList | undefined) => v,
    send: (idempotencyKey) => operation('POST /api/v2/repositories/refresh', {}, { idempotencyKey }),
  });

/** What a new private repository would be, before it is made (owner; spends nothing). */
export const previewRepo = (name: string) =>
  operation('GET /api/v2/github/product-repos/preview', { query: { name } });

export const createRepo = (p: ProductRepositoryPreview) =>
  operation('POST /api/v2/github/product-repos', {
    body: { org: p.org, name: p.name, visibility: p.visibility, auto_init: p.auto_init, confirmed: true },
  });

// ---- gap wave: usage filters, pools and task caps; history pages; billing months; Gateway checks ----

/** Spend over a range, narrowed by team (`department`) or model. Not narrowed, it is the range's own read. */
export interface UsageWhere {
  range: UsageRange;
  filter?: Record<string, string>;
}

export const USAGE_FILTERS = ['department', 'model'] as const;

const narrowed = (w: UsageWhere) => Object.values(w.filter ?? {}).some(Boolean);

function whereParams(w: UsageWhere): URLSearchParams {
  const q = new URLSearchParams(rangeDays(w.range));
  for (const k of USAGE_FILTERS) if (w.filter?.[k]) q.set(k, w.filter[k]);
  return q;
}

/** The range and the filters set, in the order whereParams writes them (an empty one left out). */
const whereQuery = (w: UsageWhere) => ({
  ...rangeDays(w.range),
  department: w.filter?.department || undefined,
  model: w.filter?.model || undefined,
});

export const usageWhereQuery = (w: UsageWhere, group: 'bot' | 'day' | 'model') =>
  narrowed(w)
    ? queryOptions({
        queryKey: ['usage', 'where', whereParams(w).toString(), group],
        queryFn: async ({ signal }) => {
          const u = await operation('GET /api/v2/usage', { query: { ...whereQuery(w), group } }, { signal });
          return usageView(u);
        },
      })
    : usageQuery(w.range, group);

export const agentUsageWhereQuery = (w: UsageWhere, bot: string) =>
  narrowed(w)
    ? queryOptions({
        queryKey: ['usage', 'where', whereParams(w).toString(), 'agent', bot],
        queryFn: async ({ signal }) => {
          const u = await operation('GET /api/v2/usage', { query: { ...whereQuery(w), bot } }, { signal });
          return { totals: u.totals, tasks: u.tasks ?? [], models: u.models ?? [] } satisfies AgentUsage;
        },
      })
    : agentUsageQuery(w.range, bot);

/** What the filter can pick over the span: the teams and each dimension's values (`__unknown__`: not recorded). */
interface UsageChoices {
  departments: string[];
  dimensions: Record<string, string[]>;
  labels: Record<string, Record<string, string>>;
}

/** A combined limit: the whole company's, or a team's (its spend counts every agent under it). `spent`: what it has
    spent in each window, capped or not. */
export type { UsagePool };

/** An agent's or pool's spend this month, capped or not: `month_spent` is set only under a monthly limit. */
const monthSpent = (x: { spent?: Record<string, number> | null; month_spent: number | null }) => x.spent?.month ?? x.month_spent ?? 0;

export type UsagePools = NonNullable<UsageLimits['pools']>;

/** The limits read's `pools`: null for someone who leads nothing and is no administrator. */
export const poolsOf = (v: UsageLimits | undefined): UsagePools | null => v?.pools ?? null;

/** A pool's monthly limit in dollars; null takes it off. `scope`: 'company' or a team's group id. */
export const setPoolLimit = (scope: string, monthly: number | null) =>
  write({
    key: limitsQuery.queryKey,
    optimistic: (v: UsageLimits | undefined) => {
      const p = poolsOf(v);
      if (!v || !p) return v;
      const fix = (pool: UsagePool): UsagePool => ({ ...pool, monthly_usd: monthly, percent: monthly ? Math.round((monthSpent(pool) / monthly) * 100) : 0 });
      const group = p.groups[scope];
      const next: UsagePools =
        scope === 'company' ? { ...p, company: p.company && fix(p.company) } : group ? { ...p, groups: { ...p.groups, [scope]: fix(group) } } : p;
      return { ...v, pools: next };
    },
    send: (idempotencyKey) =>
      scope === 'company'
        ? operation('PUT /api/v2/usage/pools/company', { body: { monthly_usd: monthly } }, { idempotencyKey })
        : operation('PUT /api/v2/usage/pools/groups/{group}', { path: { group: scope }, body: { monthly_usd: monthly } }, { idempotencyKey }),
  });

/** Caps on the tasks one teammate sends another a day (`bot:<slug>` / `person:<id>`), with today's count. */
export const taskCapsQuery = queryOptions({
  queryKey: ['usage', 'task-caps'],
  queryFn: ({ signal }) => operation('GET /api/v2/task-caps', {}, { signal }),
});

/** null removes the cap; 0 blocks the pair. An agent's own change comes back as an approval a person decides. */
export const setTaskCap = (sender: string, receiver: string, perDay: number | null) =>
  write({
    key: taskCapsQuery.queryKey,
    optimistic: (v: TaskCaps | undefined) => {
      if (!v) return v;
      const same = (c: { sender: string; receiver: string }) => c.sender === sender && c.receiver === receiver;
      if (perDay == null) return { ...v, caps: v.caps.filter((c) => !same(c)) };
      return v.caps.some(same)
        ? { ...v, caps: v.caps.map((c) => (same(c) ? { ...c, per_day: perDay } : c)) }
        : { ...v, caps: [...v.caps, { sender, receiver, per_day: perDay, count: 0, closed: 0, updated_at: '', updated_by: '' }] };
    },
    send: (idempotencyKey) =>
      perDay == null
        ? operation('DELETE /api/v2/task-caps', { query: { sender, receiver } }, { idempotencyKey })
        : operation('PUT /api/v2/task-caps', { body: { sender, receiver, per_day: perDay } }, { idempotencyKey }),
  });

/** One day's charges. */
export interface BillingBucket {
  period: string;
  total_micros: number;
}

/** The billing read in full: a month's days, its statement, and where credit is added. */
export interface BillingMonth extends BillingView {
  grace_until?: string | null;
  booking_url?: string | null;
  record_only?: boolean;
  usage: BillingBucket[];
  statement: BillingView['statement'] & { credits_by_source?: Record<string, number>; expired_micros?: number | null };
}

/** The month picked on the page ('' is the server's current one). */
export const billingFor = (month = '') =>
  month
    ? queryOptions({
        queryKey: ['settings', 'billing', month],
        queryFn: ({ signal }) => api.get<BillingView>(`/api/v2/billing?month=${enc(month)}`, { signal }),
      })
    : billingQuery;

/** What the owner sees of the Gateway connection besides the key's preview: the last check's word. */
export interface GatewayStatus extends GatewayView {
  state?: string;
  working?: boolean;
  message?: string;
}

// ---- tier 2 gaps (Health, Changelog, Contacts, stopped runs, search): this builder's calls below ----

/** An agent with queued work that is not starting, or left in setup (backend/health.py `_stuck`). */
export type StuckAgent = HealthStuck;

/** One bot's session worktrees on one computer (backend/health.py `_session_worktrees`, on the computer's disk row). */
export type SessionWorktrees = HealthSessionWorktrees & { computer: string; label: string };

/** Every computer's session worktrees, each bot on it largest first, as Health reports them to an administrator. */
export const sessionWorktreesOf = (h: { computers?: HealthComputer[] } | undefined): SessionWorktrees[] =>
  (h?.computers ?? []).flatMap((c) => (c.disk?.session_worktrees ?? []).map((row) => ({ ...row, computer: c.id, label: c.label ?? c.id })));

/** The changelog a page at a time (60 entries), from `offset`. */
export const changelogPage = (offset: number) =>
  offset === 0
    ? changelogQuery
    : queryOptions({
        queryKey: ['settings', 'changelog', 'page', offset],
        queryFn: ({ signal }) => operation('GET /api/v2/changelog', { query: { kind: 'product', limit: 60, offset } }, { signal }),
      });

/** Acknowledge product entries for this person. The list is not read again: what was New stays marked for this visit. */
export const markChangelogRead = (ids: string[]) => operation('POST /api/v2/changelog/read', { body: { ids } });

// ---------------------------------------------------------------- company name (GET/PUT /api/v2/setup, owner)

/** What GET /api/v2/setup answers that PUT takes back (backend/onboarding.py view/save; the rest is read-only). */
interface SetupRecord {
  names: Record<string, string>;
  answers: Record<string, unknown>;
  selected: Record<string, unknown>;
}

/** Rename the company. The server has no narrower route: PUT /api/v2/setup rewrites the whole setup record (names,
    answers, chosen agents), so the record is read first and sent back with only the name changed. `owner_name` goes
    blank: on that PUT a name there renames the owner on the roster (blank leaves it), and the record's copy is from
    setup, older than any rename since. GET /api/v2/config then reads the new name. */
export const renameCompany = (name: string) =>
  write({
    key: configQuery.queryKey,
    optimistic: (v) => v && { ...v, company_name: name },
    send: async (idempotencyKey) => {
      const r = await api.get<SetupRecord>('/api/v2/setup');
      const names = { ...r.names, company_name: name, owner_name: '' };
      return api.put('/api/v2/setup', { names, answers: r.answers, selected: r.selected }, { idempotencyKey });
    },
  });

/* ---------------------------------------------------------------- a bot's owner-confirmed mail setup
   (backend/modules/channels/mail/mail_setup.py): one bot's access to one mailbox and its own sending policy values,
   prepared by Agent Ops for a person, applied only by the person's own Confirm, revoked as one step. */

/** One setting's before and after: `access` (none, read, read_write) or a bot-layer policy key, as it applies. */
export interface MailSetupLine {
  setting: string;
  before: unknown;
  after: unknown;
}

export interface MailSetupPart {
  part: 'access' | 'policy' | string;
  /** Who may confirm it, in words ("Ana", "an admin who manages Outreach"). */
  who_can: string;
  confirmed_by: string | null;
}

export interface MailSetupEvent {
  id: string;
  actor: string;
  created_at: string;
  via?: string | null;
  after?: { event?: string; why?: string; value?: string; restored?: string[]; kept_looser?: string[]; changed_since?: string[] } | null;
}

export interface MailSetup {
  id: string;
  state: 'proposed' | 'active' | 'declined' | 'voided' | 'failed' | 'revoked' | 'expired' | string;
  /** The bot's id. */
  bot: string;
  mailbox: string;
  mailbox_kind: 'personal' | 'shared' | string;
  content_sha256: string;
  /** Each line as it applies, after anything above the bot (a company or inbox Never, a lower cap). */
  lines: MailSetupLine[];
  /** The values it saves on the bot's own layer, before and after; a line whose saved value differs is kept by a
      setting above the bot. */
  policy?: Record<string, { before: unknown; after: unknown }>;
  loosens: string[];
  /** The setup sets the bot to send, but a Never above the bot (company or inbox) still wins. */
  never_stays: boolean;
  ends_at: string | null;
  prepared_by: string;
  requested_by: string;
  parts: MailSetupPart[];
  /** What it never touches: sends waiting on this mailbox, its blocked recipients, a Never above the bot (its scope). */
  kept: {
    /** Left out for a reader who may neither confirm nor revoke it. */
    waiting_sends?: number;
    blocked_recipients: number;
    never: string | null;
  };
  /** Which of Confirm and Decline are the reader's own; both false once it no longer waits. */
  may_confirm: boolean;
  may_decline: boolean;
  expires_at: string;
  applied_at: string | null;
  ended_at: string | null;
  ended_by: string | null;
  /** The owner's mandate Agent Ops applied it under, when nobody confirmed it. */
  mandate?: { id: string; signers: Record<string, string>; expires_at: string } | null;
  /** failed: {value, why}; voided: {why}; revoked or expired: {restored, kept_looser, changed_since}. */
  result: { value?: string; why?: string; restored?: string[]; kept_looser?: string[]; changed_since?: string[] } | null;
  created_at: string;
  /** Oldest first; only for the people who may confirm or revoke it. */
  history?: MailSetupEvent[];
}

export const mailSetupQuery = (id: string) =>
  queryOptions({
    queryKey: ['settings', 'mail-setup', id],
    queryFn: ({ signal }) => api.get<MailSetup>(`/api/v2/mail-setups/${enc(id)}`, { signal }),
  });

/** A bot's active and proposed setups, newest first. */
export const botMailSetupsQuery = (bot: string) =>
  queryOptions({
    queryKey: ['settings', 'mail-setups', bot],
    queryFn: ({ signal }) => api.get<{ setups: MailSetup[] }>(`/api/v2/bots/${enc(bot)}/mail-setups`, { signal }).then((r) => r.setups),
  });

/** A mailbox's active and proposed setups the reader may read, a setup that grants the bot no access included. */
export const mailboxMailSetupsQuery = (mailbox: string) =>
  queryOptions({
    queryKey: ['settings', 'mail-setups', 'mailbox', mailbox],
    queryFn: ({ signal }) => api.get<{ setups: MailSetup[] }>(`/api/v2/mailboxes/${enc(mailbox)}/mail-setups`, { signal }).then((r) => r.setups),
  });

/** Confirm, decline or revoke: the server's answer is the setup as it now stands, shown in place once it is taken. */
const decideMailSetup = (id: string, verb: 'confirm' | 'decline' | 'revoke', body: object) =>
  write({
    key: mailSetupQuery(id).queryKey,
    wait: true,
    optimistic: (v: MailSetup | undefined) => v,
    settle: (v: MailSetup | undefined, answer: MailSetup) => ({ ...v, ...answer }),
    send: (idempotencyKey) => api.post<MailSetup>(`/api/v2/mail-setups/${enc(id)}/${verb}`, body, { idempotencyKey }),
  }).then((answer) => {
    // Its history gained an event; the bot's and the mailbox's lists show its new state.
    void queryClient.invalidateQueries({ queryKey: mailSetupQuery(id).queryKey });
    void queryClient.invalidateQueries({ queryKey: ['settings', 'mail-setups'] });
    void queryClient.invalidateQueries({ queryKey: ['settings', 'mail-mandates'] }); // one it was made under ends with it
    if (answer.state === 'active' || verb === 'revoke') {
      // What it set, or put back: the bot's mail line and the mailbox's page read again.
      void queryClient.invalidateQueries({ queryKey: botMailQuery(answer.bot).queryKey });
      void queryClient.invalidateQueries({ queryKey: ['tools'] });
    }
    return answer;
  });

/** Bound to what the person was shown: the server refuses a setup that changed since. */
export const confirmMailSetup = (id: string, sha: string) => decideMailSetup(id, 'confirm', { content_sha256: sha });
export const declineMailSetup = (id: string) => decideMailSetup(id, 'decline', {});
export const revokeMailSetup = (id: string) => decideMailSetup(id, 'revoke', {});

/* ---------------------------------------------------------------- an owner's mandate for those setups
   (backend/modules/channels/mail/mail_mandate.py): signed once by the owner, by a click or a typed yes, it lets Agent Ops apply a
   setup of one bot on one mailbox inside its limits, until it ends. */

export interface MailMandate {
  id: string;
  state: 'draft' | 'active' | 'declined' | 'voided' | 'revoked' | 'expired' | string;
  /** The agent it names, and the bot it covers: ids. */
  agent: string;
  bot: string;
  mailbox: string;
  content_sha256: string;
  /** The loosest value allowed for each setting it covers. */
  limits: { setting: string; limit: unknown }[];
  expires_at: string;
  drafted_by: string;
  requested_by: string;
  parts: { part: string; who_can: string; signed_by: string | null; signed_at: string | null; how?: string | null }[];
  /** Which of the card's buttons are the reader's. */
  may_sign: boolean;
  may_decline: boolean;
  may_revoke: boolean;
  /** The setups made under it, newest first (the newest few), and how many there were. */
  uses: { setup: string; at: string; asked_by: string; state: string }[];
  uses_total: number;
  signed_at: string | null;
  ended_at: string | null;
  ended_by: string | null;
  result: { why?: string } | null;
  created_at: string;
}

const MANDATES = ['settings', 'mail-mandates'];

export const mailMandateQuery = (id: string) =>
  queryOptions({
    queryKey: [...MANDATES, 'one', id],
    queryFn: ({ signal }) => api.get<MailMandate>(`/api/v2/mail-mandates/${enc(id)}`, { signal }),
  });

/** A bot's, or a mailbox's, active and drafted mandates the reader may read. */
export const mailMandatesQuery = (of: 'bots' | 'mailboxes', id: string) =>
  queryOptions({
    queryKey: [...MANDATES, of, id],
    queryFn: ({ signal }) => api.get<{ mandates: MailMandate[] }>(`/api/v2/${of}/${enc(id)}/mail-mandates`, { signal }).then((r) => r.mandates),
  });

const decideMailMandate = (id: string, verb: 'sign' | 'decline' | 'revoke', body: object) =>
  write({
    key: mailMandateQuery(id).queryKey,
    wait: true,
    optimistic: (v: MailMandate | undefined) => v,
    settle: (v: MailMandate | undefined, answer: MailMandate) => ({ ...v, ...answer }),
    send: (idempotencyKey) => api.post<MailMandate>(`/api/v2/mail-mandates/${enc(id)}/${verb}`, body, { idempotencyKey }),
  }).then((answer) => {
    void queryClient.invalidateQueries({ queryKey: MANDATES });
    if (verb === 'revoke') {
      // Its setup ended with it: the setups, the bot's mail line and the mailbox's page read again.
      void queryClient.invalidateQueries({ queryKey: ['settings', 'mail-setups'] });
      void queryClient.invalidateQueries({ queryKey: ['settings', 'mail-setup'] });
      void queryClient.invalidateQueries({ queryKey: botMailQuery(answer.bot).queryKey });
      void queryClient.invalidateQueries({ queryKey: ['tools'] });
    }
    return answer;
  });

/** Bound to what the person was shown, as a setup's confirm is. */
export const signMailMandate = (id: string, sha: string) => decideMailMandate(id, 'sign', { content_sha256: sha });
export const declineMailMandate = (id: string) => decideMailMandate(id, 'decline', {});
export const revokeMailMandate = (id: string) => decideMailMandate(id, 'revoke', {});
