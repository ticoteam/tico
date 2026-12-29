import { infiniteQueryOptions, queryOptions } from '@tanstack/react-query';
import { api, ApiError, operation, saved, type OperationInput } from '@/api/client';
import type {
  AgentSubscriptionList,
  BotDetail,
  BotFallbackSetting,
  BotToolGuideList,
  BotToolGuideRow,
  BotDreamView,
  BotSidebar,
  Group as ApiGroup,
  RuleView,
  BotRepositories,
  BotFileList,
  BrowserInput,
  CloudAgent,
  CloudAgentAdd,
  CloudAgentAdded,
  CloudAgentRequest,
  ComputerTurnLimit,
  Problem,
  ScreenSession,
  Seat as ChartSeat,
  SeatAgent,
  SeatCanceled,
  SetBotSubscriptionsBody,
  Task,
  TeammateAccessView,
  ToolGuideRow,
} from '@/api/schema';
import { keys, queryClient, quietRoot, write } from '@/data';
import { placeMonitorsQuery, saveMonitor } from '@/features/routines/exports';

// Teammates, teams and computers have no live topic of their own (status lines come through the directory): read
// again after the person's own writes, on reconnect, and when a page opens on a read older than a minute.
quietRoot('team');

const q = (params: Record<string, string | number>) =>
  new URLSearchParams(Object.entries(params).map(([k, v]) => [k, String(v)])).toString();
const at = (s: string) => encodeURIComponent(s);
/* Typed by operation (src/api/client.ts) wherever the route is in the v2 contract. Outside it, so on `api`: the roster
   (/api/employees, /api/humans, /api/runs), an agent's memory, settings history, status line, own tool guides, task
   tab lists, branches and copies, its definition, transitions, compact-at, fallback, control, archive, owners and credential;
   the add-agent and access-humans writes, the computers list, performance, restarts and logins; templates, Access and
   a person's Slack threads (no api_v2 mark on their routes). A browser frame is an image, read by fetch. */

/* ---------------------------------------------------------------- agents */

export interface Machine {
  runner_id?: string | null;
  label?: string | null;
  generation?: number | null;
}

/** An agent as GET /api/employees lists it: the roster row with its model, computer and revision. */
export interface AgentRow {
  id: string;
  slug: string;
  display_name?: string;
  description?: string;
  /** The team's group id. */
  team?: string;
  reports_to?: string;
  state?: string;
  status?: string;
  harness?: string;
  model?: string;
  reasoning_effort?: string;
  resolved_model?: string;
  resolved_runtime?: string;
  resolved_model_label?: string;
  resolved_effort?: string;
  /** 'bot' when the agent picked its own model; otherwise it follows the company's default for its plan. */
  model_source?: string;
  revision?: number;
  machine?: Machine | null;
  cloud_machine?: { mode?: string; placement?: string; shared?: boolean; size?: string; state?: string } | null;
  can_manage?: boolean;
  my_access?: { read?: boolean };
  online?: boolean;
  /** The person who runs it (a bare person id). */
  owner_id?: string | null;
  /** Who it works for (its owner ids), as people. */
  users?: { id: string; name?: string }[];
  /** An agent that runs elsewhere (a Hermes or OpenClaw profile) on a standing credential instead of a computer. */
  agent?: { harness?: string; profile?: string; credential?: unknown } | null;
}

export const agentsQuery = queryOptions({
  queryKey: keys.team.agents(),
  queryFn: ({ signal }) => api.get<AgentRow[]>('/api/employees', { signal }),
});

export const paidByQuery = (bot: string, lastTurn = false) =>
  queryOptions<AgentSubscriptionList>({
    queryKey: [...keys.team.paidBy(), bot, lastTurn] as const,
    queryFn: ({ signal }) => operation('GET /api/v2/bots/{bot}/subscriptions', { path: { bot }, query: { last_turn: lastTurn || undefined } }, { signal }),
    ...(lastTurn && {
      staleTime: 0,
      refetchInterval: ({ state }) => {
        const read = Math.max(state.dataUpdatedAt, state.errorUpdatedAt);
        const resets = (state.data?.last_turn?.waits ?? []).map((wait) => Date.parse(wait.until ?? ''));
        const next = Math.min(...resets.filter((at) => at > read));
        return Number.isFinite(next) ? Math.min(2_147_483_647, Math.max(1, next - Date.now())) : false;
      },
      refetchIntervalInBackground: true,
    }),
  });

export type PayerPick = SetBotSubscriptionsBody['subscriptions'][string];

export const setPaidBy = (bot: string, runtime: string, pick: PayerPick) =>
  write<AgentSubscriptionList>({
    key: [paidByQuery(bot).queryKey, paidByQuery(bot, true).queryKey],
    wait: true,
    optimistic: (current: AgentSubscriptionList | undefined) => current,
    settle: (current: AgentSubscriptionList | undefined, saved) => {
      if (!current) return current;
      const subscriptions = { ...current.subscriptions };
      const updated = saved.subscriptions[runtime];
      if (updated) subscriptions[runtime] = updated;
      else delete subscriptions[runtime];
      return { ...current, subscriptions };
    },
    send: (idempotencyKey) => operation('PUT /api/v2/bots/{bot}/subscriptions', { path: { bot }, body: { subscriptions: { [runtime]: pick } } }, { idempotencyKey }),
  }).then(() => {
    void queryClient.invalidateQueries({ queryKey: ['settings', 'subscriptions'] });
    void queryClient.invalidateQueries({ queryKey: paidByQuery(bot, true).queryKey }, { cancelRefetch: false });
  });

/** One agent (GET /api/v2/bots/{slug}): what it is on, why it cannot run, who it reports to. */
export interface AgentDetail {
  id: string;
  slug: string;
  display_name: string;
  description?: string;
  team?: string;
  reports_to?: string;
  reports_to_name?: string;
  state?: string;
  revision?: number;
  status?: { state?: string; focus?: string; task_id?: string | null } | null;
  cant_run?: { cause?: string; fix?: string } | null;
  /** Where its conversation compacts, in tokens; null follows its model's default. */
  compact_at?: number | null;
}

export const agentQuery = (slug: string) =>
  queryOptions({
    queryKey: ['team', 'agent', slug] as const,
    queryFn: ({ signal }) => operation('GET /api/v2/bots/{bot}', { path: { bot: slug } }, { signal }),
  });

export interface PauseState {
  state: string;
  revision: number;
  can_control: boolean;
}

export const pauseQuery = (slug: string) =>
  queryOptions({
    queryKey: ['team', 'pause', slug] as const,
    queryFn: ({ signal }) => operation('GET /api/v2/bots/{bot}/pause-state', { path: { bot: slug } }, { signal }),
  });

export interface Instructions {
  content: string;
  source?: string;
  updated_at?: string;
}

export const instructionsQuery = (slug: string) =>
  queryOptions({
    queryKey: ['team', 'instructions', slug] as const,
    queryFn: ({ signal }) => operation('GET /api/v2/bots/{bot}/instructions', { path: { bot: slug } }, { signal }),
  });

/** A company or outside rule as the agent's rules list it: `source` is who an outside rule is from, null on its own. */
export type Rule = RuleView;
export interface RuleLine {
  key: string;
  text: string;
  how: 'set' | 'own' | 'outside';
  from?: string;
  due?: string;
  off?: boolean;
}

/** Its rules as one flat list: its settings' rules, then the company's, then the outside ones (GET .../rules). */
export const rulesQuery = (slug: string) =>
  queryOptions({
    queryKey: ['team', 'rules', slug] as const,
    queryFn: async ({ signal }): Promise<RuleLine[]> => {
      const r = await operation('GET /api/v2/bots/{bot}/rules', { path: { bot: slug } }, { signal });
      const line = (x: Rule, how: RuleLine['how']): RuleLine => ({
        key: x.id,
        text: x.text,
        how,
        from: x.source?.name || undefined,
        due: x.due?.[0]?.due_on,
        off: x.status !== undefined && x.status !== 'active',
      });
      return [
        ...(r.settings ?? []).map((x, i): RuleLine => ({ key: `set:${i}`, text: x.text, how: 'set' })),
        ...(r.internal?.rules ?? []).map((x) => line(x, 'own')),
        ...(r.external?.rules ?? []).map((x) => line(x, 'outside')),
      ];
    },
  });

/** One plain wake rule for an agent, read from GET /api/v2/monitors?on=bot:<slug>. */
export interface WakeRuleItem {
  id: string;
  event: string;
  outcome: string;
  ask: string;
  enabled: boolean;
  revision: number;
  canEdit: boolean;
  last?: string | null;
}

export interface AgentTriggerItem {
  name: string;
  where?: string;
  last?: string | null;
}

/** An agent's wake rules from BOTH `rules` and `auto_wakes_*` (`GET /api/v2/monitors?on=bot:<slug>`). */
export const agentWakeRulesQuery = (slug: string) =>
  queryOptions({
    ...placeMonitorsQuery(`bot:${slug}`),
    select: (res): WakeRuleItem[] =>
      res.groups.flatMap((g) =>
        g.monitors.map((m) => ({
          id: m.id,
          event: m.event ?? 'comment',
          outcome: m.outcome ?? m.do ?? 'wake',
          ask: m.ask ?? '',
          enabled: m.enabled !== false,
          revision: m.revision,
          canEdit: m.can_edit,
          last: m.last ?? null,
        })),
      ),
  });

export type WakeOutcome = 'wake' | 'note' | 'ignore' | 'ask';

/** Add or update one wake rule for an agent via the server-owned `POST /api/v2/monitors/bot:<slug>` route. */
export function saveAgentWakeRule(
  slug: string,
  fields: { id?: string; revision?: number; ask: string; event?: string; outcome?: WakeOutcome },
) {
  return saveMonitor(`bot:${slug}`, {
    ...(fields.id
      ? { monitor_id: fields.id, revision: fields.revision }
      : { event: fields.event ?? 'comment', outcome: fields.outcome ?? 'wake' }),
    ask: fields.ask.trim(),
  });
}

/** Remove one wake rule for an agent via `POST /api/v2/monitors/bot:<slug>` with optimistic revision check. */
export function removeAgentWakeRule(slug: string, id: string, revision: number) {
  return saveMonitor(`bot:${slug}`, {
    monitor_id: id,
    revision,
    remove: true,
  });
}

/** A run: GET /api/runs?bot= answers the agent's newest 200. */
export interface Run {
  id: string;
  issue?: string | null;
  state?: string;
  outcome?: string;
  failure_reason?: string;
  finished_at?: string | null;
  last_event_at?: string | null;
  duration_s?: number | null;
  cost_usd?: number | null;
}

export const runsQuery = (slug: string) =>
  queryOptions({
    queryKey: ['team', 'runs', slug] as const,
    queryFn: ({ signal }) => api.get<Run[]>(`/api/runs?${q({ bot: slug })}`, { signal }),
  });

/** A dream (backend/dream.py): a cleanup task the agent runs over its own memory, with at most one round of questions. */
export type Dream = NonNullable<BotDreamView['dream']>;
export const dreamOpen = (d: Dream | null | undefined): boolean => !!d && d.state !== 'done' && d.state !== 'stopped';

// The server keeps showing a finished dream for a day; Wake up puts it away for the rest of this visit.
const woken = new Set<string>();

/** Its open dream, or one that finished in the last day and was not woken from. */
export const dreamQuery = (slug: string) =>
  queryOptions({
    queryKey: ['team', 'dream', slug] as const,
    queryFn: async ({ signal }): Promise<Dream | null> => {
      const d = (await operation('GET /api/v2/bots/{bot}/dream', { path: { bot: slug } }, { signal })).dream ?? null;
      return d && woken.has(d.task) ? null : d;
    },
  });

/** Read the dream again: its task moved on the stream. */
export const dreamAgain = (slug: string) => void queryClient.invalidateQueries({ queryKey: dreamQuery(slug).queryKey });

/** Start one: "Falling asleep" at once; its open dream comes back instead of a second. */
export function startDream(slug: string) {
  const now = new Date().toISOString();
  return write<Partial<BotDreamView>>({
    key: dreamQuery(slug).queryKey,
    optimistic: (cur: Dream | null | undefined): Dream =>
      cur && dreamOpen(cur)
        ? cur
        : { auto: false, closed_at: null, doing: null, questions: null, reason: null, started_at: now, state: 'starting', status: 'open', summary: null, task: '' },
    send: (idempotencyKey) => operation('POST /api/v2/bots/{bot}/dream', { path: { bot: slug }, body: {} }, { idempotencyKey }),
  });
}

/** The answers, as one reply on the dream's task to its question (`reply_to`, the comment that @mentions the person):
    it wakes the agent, which dreams on. */
export function answerDream(slug: string, task: string, text: string, replyTo?: string) {
  return write({
    key: dreamQuery(slug).queryKey,
    optimistic: (cur: Dream | null | undefined) => (cur ? { ...cur, state: 'dreaming', questions: null } : cur),
    send: (idempotencyKey) => operation('POST /api/v2/tasks/{tid}/comments', { path: { tid: task }, body: { text, ...(replyTo && { in_reply_to: replyTo }) } }, { idempotencyKey }),
  });
}

/** Stop: the dream's task is closed. */
export function stopDream(slug: string, task: string) {
  return write({
    key: dreamQuery(slug).queryKey,
    optimistic: (cur: Dream | null | undefined) => (cur ? { ...cur, state: 'stopped' } : cur),
    send: (idempotencyKey) => operation('POST /api/v2/tasks/{tid}/move', { path: { tid: task }, body: { to: 'closed' } }, { idempotencyKey }),
  });
}

/** Wake up: the finished dream is put away. */
export function wakeUp(slug: string, task: string) {
  woken.add(task);
  queryClient.setQueryData(dreamQuery(slug).queryKey, null);
}

/** Changes to its settings (GET /api/v2/settings/history?bot=). */
export interface Change {
  id: string;
  field: string;
  created_at: string;
}

export const changesQuery = (slug: string) =>
  queryOptions({
    queryKey: ['team', 'changes', slug] as const,
    queryFn: async ({ signal }) =>
      (await api.get<{ changes?: Change[] }>(`/api/v2/settings/history?${q({ bot: slug })}`, { signal })).changes ?? [],
  });

/** Its latest update (GET /api/v2/updates?bot=&limit=1), as the old page's rail showed it. */
export interface Update {
  id: string;
  body: string;
  created_at: string;
  updated_at?: string | null;
}

export const latestUpdateQuery = (slug: string) =>
  queryOptions({
    queryKey: ['team', 'update', slug] as const,
    queryFn: async ({ signal }) =>
      (await operation('GET /api/v2/updates', { query: { bot: slug, limit: 1 } }, { signal })).updates?.[0] ?? null,
  });

/* ---------------------------------------------------------------- models */

export interface Model {
  id: string;
  label: string;
  provider?: string;
  harnesses?: string[];
  efforts?: string[];
  default_effort?: string;
  deprecated?: boolean;
  /** A provider the company turned on runs it, which need not be its maker: OpenRouter runs every pi model. */
  served?: boolean;
  /** A Codex model's oldest Codex (backend/providers.py MODEL_CATALOG): an older one cannot run it. */
  codex_min_version?: string;
}
export interface Harness {
  id: string;
  name: string;
  /** False: not offered for new picks; an agent already on it keeps it. */
  offered?: boolean;
  /** An agent synced in from outside; Tico runs no turns for it. */
  external?: boolean;
  /** What its CLI can do from here: a sign-in in the browser, a sign-out. */
  capabilities?: { browser_sign_in?: boolean; sign_out?: boolean };
}
export interface Models {
  models: Model[];
  harnesses: Harness[];
  enabled_providers?: string[];
  /** The company's default model id: what an agent with no model of its own runs. */
  default?: { runtime?: string; model?: string };
}

export const modelsQuery = queryOptions({
  queryKey: ['team', 'models'] as const,
  queryFn: ({ signal }) => operation('GET /api/v2/models', {}, { signal }),
});

/* ---------------------------------------------------------------- people, teams, access */

export interface PersonRow {
  id: string;
  name: string;
  email?: string;
  title?: string;
  /** The team's group id. */
  team?: string;
  reports_to?: string;
  slack?: string;
  github?: string;
}

/** An open seat on the chart (GET /api/humans `seats`): a title nobody fills yet, under a team's group id. */
export interface Seat {
  id: string;
  title: string;
  team?: string;
}

interface PeopleRoster {
  people: PersonRow[];
  seats: Seat[];
}

export const peopleRosterQuery = queryOptions({
  queryKey: ['team', 'people'] as const,
  queryFn: async ({ signal }): Promise<PeopleRoster> => {
    const { people, seats } = await api.get<Partial<PeopleRoster>>('/api/humans', { signal });
    return { people: people ?? [], seats: seats ?? [] };
  },
});

export const peopleQuery = queryOptions({
  ...peopleRosterQuery,
  select: (roster) => roster.people,
});

/** A team (GET /api/v2/groups): its members, the team it sits in, and its lead when one is set. */
/** A team (GET /api/v2/groups). `lead` is `bot:<bot id>` or `person:<id>`, "" when none is set; `bots` are bot ids (a
    uuid for newer agents) and `bot_slugs` their slugs. */
export type Group = ApiGroup;

export const groupsQuery = queryOptions({
  queryKey: keys.team.groups(),
  // A teammate's page loader shares this request with a team's thread and Add teammate, even while they unmount: no signal.
  queryFn: () => operation('GET /api/v2/groups'),
});

export interface AccessPerson {
  id: string;
  role: 'owner' | 'admin' | 'member';
  removable?: boolean;
  left?: boolean;
  create_bots?: boolean;
  add_people?: boolean;
  add_people_default?: boolean;
}
export interface Access {
  you: 'owner' | 'admin' | 'member';
  /** Whether this server makes Tico accounts, so a password can be made for a person. */
  account_password?: boolean;
  rules?: { members_add_bots_and_keys?: boolean };
  people: AccessPerson[];
}

/** Roles (GET /api/v2/access). A member is refused it: they then see no admin controls. */
export const accessQuery = queryOptions({
  queryKey: ['team', 'access'] as const,
  queryFn: async ({ signal }): Promise<Access | null> => {
    try {
      return await api.get<Access>('/api/v2/access', { signal });
    } catch (e) {
      if (e instanceof ApiError && (e.status === 403 || e.status === 401)) return null;
      throw e;
    }
  },
});

/* ---------------------------------------------------------------- computers */

/** Older shared runners keep their original label until someone renames them. */
export function machineLabel(label: string) {
  return label.replace(/^Shared cloud machine(?= ?[0-9]*$)/i, 'Tico machine');
}

export interface Computer {
  id: string;
  label: string;
  online: boolean;
  last_seen_at?: string | null;
  revoked_at?: string | null;
  /** The person whose computer it is (a bare person id). */
  owner_id?: string;
  version?: string;
  platform?: string;
  /** Bot ids. */
  bots?: string[];
  /** Whether this computer is an auto-managed overflow pool runner. */
  overflow?: boolean;
  restarting?: unknown;
  turns_at_once?: number | null;
  turn_limit?: number;
  screen_available?: boolean;
  /** Who may open its screen from the app: 'off', 'view' or 'control' (backend/screen.py listing). */
  screen?: string;
  /** Active per-turn isolated virtual displays reported by the runner (backend/screen.py displays). */
  screen_displays?: Array<{ display: string; bot: string }>;
  performance?: string;
  may_manage?: boolean;
  gateway_fallback?: boolean;
  cloud_machine?: { size?: string; placement?: string; shared?: boolean } | null;
  /** How its runner starts (backend/runner_versions.py STARTS): absent from a server from before it, so not reported.
   * `through` is the transitional release it updates to first (TRANSITIONAL_RUNNER_RELEASE), and `label` then says so. */
  update?: { starts?: Starts; starts_label?: string; label?: string; through?: string } | null;
  readiness?: {
    disk?: { free_bytes?: number; total_bytes?: number };
    /** Each AI tool on it, as it last reported: installed, signed in ('ready'), and this week's use. */
    runtimes?: Record<string, Runtime | undefined>;
    harnesses?: Record<string, { runtime?: string; name?: string } | undefined>;
  } | null;
}

export type Starts = 'old_package' | 'runner_support' | 'not_reported';

/** How a computer's runner starts; anything the server did not say is not reported, never clear. */
export function computerStarts(c: Pick<Computer, 'update'>): Starts {
  const s = c.update?.starts;
  return s === 'old_package' || s === 'runner_support' ? s : 'not_reported';
}

export interface Runtime {
  installed?: boolean;
  /** 'ready' signed in, 'rejected' its login expired, 'missing' signed out. */
  authenticated?: string;
  account?: { email?: string } | null;
  /** Its CLI's version line, as `--version` printed it ("codex-cli 0.172.0"). */
  version?: string;
  weekly?: { used_percent?: number; resets_at?: string } | null;
}

/** Every computer still in use (GET /api/v2/operations). */
export const computersQuery = queryOptions({
  queryKey: ['team', 'computers'] as const,
  queryFn: async ({ signal }) =>
    ((await api.get<{ computers?: Computer[] }>('/api/v2/operations', { signal })).computers ?? []).filter((c) => !c.revoked_at),
});

export function setComputerTurnLimit(rid: string, limit: number | null) {
  return write<ComputerTurnLimit>({
    key: computersQuery.queryKey,
    wait: true,
    optimistic: (rows: Computer[] | undefined) => rows,
    settle: (rows: Computer[] | undefined, updated) => rows?.map((row) => row.id === rid ? { ...row, ...updated } : row),
    send: (idempotencyKey) => operation('POST /api/v2/computers/{rid}/turns-at-once', {
      path: { rid }, body: { turns_at_once: limit },
    }, { idempotencyKey }),
  });
}

/** [t, cpu, cpuPeak, mem, memPeak, load, swap, diskFree, activeTurns] every 30 s while performance is on. */
export type PerfPoint = [number, number, number, number, number, number, number, number, number];
export interface Performance {
  points: PerfPoint[];
  summary?: string;
  performance?: string;
}

export const performanceQuery = (id: string) =>
  queryOptions({
    queryKey: ['team', 'performance', id] as const,
    queryFn: ({ signal }) => api.get<Performance>(`/api/v2/computers/${at(id)}/performance?hours=24`, { signal }),
  });

/* ---------------------------------------------------------------- chats and tasks */

/** The chat with a teammate: their direct thread (GET /api/v2/threads/dm, which makes it the first time). */
export const dmQuery = (actor: string) =>
  queryOptions({
    queryKey: ['team', 'dm', actor] as const,
    queryFn: async ({ signal }) => (await operation('GET /api/v2/threads/dm', { query: { with: actor } }, { signal })).id,
    staleTime: Infinity,
  });

/** The fields a teammate's task rows read. */
export type OwnTask = Pick<Task, 'id' | 'number' | 'title' | 'status' | 'pipeline_id' | 'stage_id' | 'owner_id' | 'turn' | 'updated_at'>;
export interface OwnTasks {
  tasks: OwnTask[];
  cursor?: string;
  next_after?: string | null;
}

/** How many pages a list reads before it leaves the rest. */
const PAGES = 50;

type TaskQuery = NonNullable<OperationInput<'GET /api/v2/tasks'>['query']>;
/** One page of a teammate's tasks: `brief` rows, which carry the fields OwnTask reads. */
const readTasks = (query: TaskQuery, signal: AbortSignal) => operation('GET /api/v2/tasks', { query: { ...query, links: false } }, { signal }).then((r) => r as OwnTasks);

/**
 * Every page of a task list (GET /api/v2/tasks: a page names the next with `next_after`, passed back as `after`), in one
 * cache entry, so the counts and folds see all of it and the stream patches it as it does one page. The first page's
 * `cursor` stays: the stream's changes after it apply again, which is harmless.
 */
async function allPages(params: TaskQuery, signal: AbortSignal): Promise<OwnTasks> {
  const first = await readTasks(params, signal);
  // One list and one set of ids for every page: each page adds its own rows, never copying the ones before.
  const tasks: OwnTasks['tasks'] = [];
  const seen = new Set<string>();
  const append = (rows: OwnTasks['tasks']) => {
    for (const t of rows) {
      if (seen.has(t.id)) continue;
      seen.add(t.id);
      tasks.push(t);
    }
  };
  append(first.tasks);
  let after = first.next_after;
  for (let read = 1; after && read < PAGES; read++) {
    const page = await readTasks({ ...params, after }, signal);
    append(page.tasks);
    after = page.next_after;
  }
  return { ...first, tasks, next_after: null };
}

/** A teammate's open tasks, under the tasks root so the stream patches them (`owner` is an actor id). */
export const openTasksQuery = (actor: string) => {
  const params = { owner: actor, status: 'open', brief: true, limit: 200 };
  return queryOptions({
    queryKey: keys.tasks.list(params),
    queryFn: ({ signal }) => allPages(params, signal),
  });
};

/** A teammate's open tasks as the list beside a task opened from their page reads them: one page, its owner exact (one
    not on the roster is refused, never read as no filter at all). */
export const ownerListQuery = (actor: string) => {
  const params = { owner: actor, status: 'open', brief: true, exact: true, limit: 200 };
  return queryOptions({
    queryKey: keys.tasks.list(params),
    queryFn: ({ signal }) => readTasks(params, signal),
  });
};

/** What they finished since `since` (an ISO day): the figures and the Done fold. */
export const doneTasksQuery = (actor: string, since: string) => {
  const params = { owner: actor, status: 'done', brief: true, updated_since: since, limit: 500 };
  return queryOptions({
    queryKey: keys.tasks.list(params),
    queryFn: ({ signal }) => allPages(params, signal),
  });
};

/** One page of what the bot asked others to do (GET /api/v2/bots/{bot}/task-tabs/tasks?tab=others): open tasks it
    asked someone other than itself and the viewer, with the exact count and the next page's cursor (`before`). */
export interface OthersPage {
  tasks: OwnTask[];
  count: number;
  next: string | null;
}

export async function othersPage(slug: string, before = '', signal?: AbortSignal): Promise<OthersPage> {
  const out = await api.get<{ tabs?: { key: string; count: number; ids: string[]; next?: string | null }[]; tasks?: OwnTask[] }>(
    `/api/v2/bots/${at(slug)}/task-tabs/tasks?${q({ tab: 'others', ...(before ? { before } : {}) })}`,
    { signal },
  );
  const tab = out.tabs?.find((t) => t.key === 'others');
  const byId = new Map((out.tasks ?? []).map((t) => [t.id, t]));
  return { tasks: (tab?.ids ?? []).flatMap((id) => byId.get(id) ?? []), count: tab?.count ?? 0, next: tab?.next ?? null };
}

/** Its Assigned to others: the newest 200 and the count. Under the tasks root so the stream patches its rows; the
    filter is the server's, so a task event reads it again. */
export const othersQuery = (slug: string) =>
  queryOptions({
    queryKey: keys.tasks.list({ bot_tab: slug, tab: 'others' }),
    queryFn: ({ signal }) => othersPage(slug, '', signal),
  });

/* ---------------------------------------------------------------- its sidebar */

/** One thing on its sidebar, in its order: a built-in (`updates`, `tasks`, `files`, `tools`) or `page:<file id>`. */
export type SidebarWidget = BotSidebar['widgets'][number];

/** Its sidebar: its widgets in order and its fixed task tabs (GET /api/v2/bots/{bot}/task-tabs). */
export const taskTabsQuery = (slug: string) =>
  queryOptions({
    queryKey: ['team', 'tabs', slug] as const,
    queryFn: ({ signal }) => operation('GET /api/v2/bots/{bot}/task-tabs', { path: { bot: slug } }, { signal }),
  });

/** The pages pinned to its sidebar that the viewer may read (GET /api/v2/places/bot:<slug>), each pin by its `item`. */
export const sidebarPinsQuery = (slug: string) =>
  queryOptions({
    queryKey: ['team', 'pins', slug] as const,
    queryFn: ({ signal }) => operation('GET /api/v2/places/{place}', { path: { place: `bot:${slug}` } }, { signal }),
  });

/** A read refused (signed out, no Read, gone): what it showed before is shown no more. */
const REFUSED = new Set([401, 403, 404]);

/** A read's data as this reader may see it now: none once a read of it is refused (the last answer is kept by the cache
    after a failed read), else the last read's. */
export const readable = <T>(read: { data?: T; error: unknown }): T | undefined => (refused(read.error) ? undefined : read.data);

/** Whether a read failed because the reader may not have it (not because it could not be made). */
export const refused = (error: unknown) => error instanceof ApiError && REFUSED.has(error.status);

/** A pinned page, not a built-in. */
export const isPinned = (id: string) => id.startsWith('page:');

/** Whether its sidebar shows any pinned page (its pins are read only then). */
export const showsPins = (widgets: SidebarWidget[] | undefined) => !!widgets?.some((w) => !w.hidden && isPinned(w.id));

/* ---------------------------------------------------------------- its files */

export type AgentFile = BotFileList['files'][number];
const FILE_PAGE = 20;

/** The files it made or keeps, newest first (GET /api/v2/bots/{bot}/files), 20 a page; `find` is the server's q (every
    word, in the name, text or path). */
export const agentFilesQuery = (slug: string, find = '') =>
  infiniteQueryOptions({
    queryKey: find ? (['team', 'files', slug, { q: find }] as const) : (['team', 'files', slug] as const),
    queryFn: ({ signal, pageParam }) =>
      operation('GET /api/v2/bots/{bot}/files', { path: { bot: slug }, query: { limit: FILE_PAGE, cursor: pageParam || undefined, include_total: pageParam ? false : undefined, q: find || undefined } }, { signal }),
    initialPageParam: '',
    getNextPageParam: (last) => (last.has_more && last.next_cursor) || undefined,
  });

/* ---------------------------------------------------------------- its tools */

/** A tool on its Tools section (GET /api/v2/bots/{bot}/tool-guides): one it lists, a vendor it may use, or one it used
    in the last 30 days. `access`: how a run gets it (the proxy adds the key, the key goes to the run, or none). A page
    at a time, by the server's cursor. */
export type AgentTool = BotToolGuideRow;
export const agentToolsQuery = (slug: string) =>
  infiniteQueryOptions({
    queryKey: ['team', 'tools', slug] as const,
    queryFn: ({ signal, pageParam }) =>
      operation('GET /api/v2/bots/{bot}/tool-guides', { path: { bot: slug }, query: { cursor: pageParam || undefined } }, { signal }),
    initialPageParam: '',
    getNextPageParam: (last) => last.next || undefined,
  });
/** Every row of the pages read so far. */
export const toolRows = (data: { pages: Partial<BotToolGuideList>[] } | undefined): AgentTool[] => data?.pages.flatMap((p) => p.tool_guides ?? []) ?? [];

/** The company's tools matching the words (GET /api/v2/tool-guides?q=), for Add tool: 20 at a time. */
export type FoundTool = ToolGuideRow;
export const findToolsQuery = (words: string) =>
  infiniteQueryOptions({
    queryKey: ['team', 'tool-find', words] as const,
    queryFn: ({ signal, pageParam }) =>
      operation('GET /api/v2/tool-guides', { query: { q: words, limit: 20, cursor: pageParam || undefined } }, { signal }),
    initialPageParam: '',
    getNextPageParam: (last) => last.next || undefined,
  });

/** After a listing changes: the tool's page (its Used by) and the registry's counts, every alias of it too (the
    library's toolGuidesQuery and toolGuideQuery keys). */
const registryChanged = () =>
  Promise.all([queryClient.invalidateQueries({ queryKey: ['tools', 'guides'] }), queryClient.invalidateQueries({ queryKey: ['tools', 'guide'] })]);

/** List a tool on it, with what it uses it for; the row shows once the server has it. */
export const listTool = (slug: string, tool: string, note: string) =>
  write({
    key: agentToolsQuery(slug).queryKey,
    wait: true,
    optimistic: (cur: unknown) => cur,
    send: (idempotencyKey) => operation('PUT /api/v2/bots/{bot}/tool-guides/{slug}', { path: { bot: slug, slug: tool }, body: note ? { note } : {} }, { idempotencyKey }),
  }).then(async (r) => {
    await registryChanged();
    return r;
  });

/** Take a tool off its list; the row stays, busy, until the server agrees (a tool it is granted or used stays listed). */
export const unlistTool = (slug: string, tool: string) =>
  write({
    key: agentToolsQuery(slug).queryKey,
    wait: true,
    optimistic: (cur: unknown) => cur,
    send: (idempotencyKey) => operation('DELETE /api/v2/bots/{bot}/tool-guides/{slug}', { path: { bot: slug, slug: tool } }, { idempotencyKey }),
  }).then(async (r) => {
    await registryChanged();
    return r;
  });

/** How many pictures and videos Made recently shows. */
export const MADE = 6;

/** Its newest stored pictures and videos on tasks (`media=true`), Made recently on its page: the same checks as its files,
    so a reader sees only those of tasks they may read, read newest first until there are enough (uncounted). Under its
    files' key, so whatever refreshes them refreshes these; a task's file changing refreshes these alone (live/patch). */
export const agentMediaQuery = (slug: string) =>
  queryOptions({
    queryKey: ['team', 'files', slug, { media: true }] as const,
    queryFn: ({ signal }) => operation('GET /api/v2/bots/{bot}/files', { path: { bot: slug }, query: { media: true, limit: MADE } }, { signal }),
  });

/* ---------------------------------------------------------------- its last run */

/** Why its last run ended without finishing (backend/execution.py last_stop). Not in the generated schema. */
export interface LastStop {
  kind?: string;
  tone: 'alert' | 'soft';
  needs_person: boolean;
  action?: 'review' | null;
  at?: string | null;
  reason?: string | null;
  text: string;
}

/** Its status line (GET /api/v2/status?bot=): only why the last run stopped is read from it. */
export const lastStopQuery = (slug: string) =>
  queryOptions({
    queryKey: ['team', 'status', slug] as const,
    queryFn: async ({ signal }): Promise<LastStop | null> => {
      const out = await api.get<{ status?: { state?: string; last_stop?: LastStop | null } | null }>(`/api/v2/status?${q({ bot: slug })}`, { signal });
      const s = out.status;
      return s && (s.state === 'crashed' || s.state === 'idle') ? (s.last_stop ?? null) : null;
    },
  });

/** Read it again: its status moved on the stream. */
export const lastStopAgain = (slug: string) => void queryClient.invalidateQueries({ queryKey: lastStopQuery(slug).queryKey });

/* ---------------------------------------------------------------- repositories */

/** Which repositories an agent reaches: its mode and what that gives it now (`effective`). */
export const agentReposQuery = (slug: string) =>
  queryOptions({
    queryKey: ['team', 'repos', slug] as const,
    queryFn: ({ signal }) => operation('GET /api/v2/bots/{bot}/repositories', { path: { bot: slug } }, { signal }),
  });

/** The team's repositories, of which the ticked ones are what an agent may be given. */
export const teamReposQuery = queryOptions({
  queryKey: ['team', 'repositories'] as const,
  queryFn: ({ signal }) => operation('GET /api/v2/repositories', {}, { signal }),
});

export interface ReposChange {
  mode: BotRepositories['mode'];
  all_access?: BotRepositories['all_access'];
  chosen?: Array<{ full_name: string; access: 'read' | 'write' }>;
}

/** Set the agent's mode. Workflow and repository-making settings are left out, so each keeps what it holds; taking a
    repository away here is for this agent only, never the team's tick. */
export const setAgentRepos = (slug: string, change: ReposChange) =>
  write({
    key: agentReposQuery(slug).queryKey,
    wait: true,
    optimistic: (cur: BotRepositories | undefined) => cur && { ...cur, ...change, chosen: change.chosen ?? cur.chosen },
    send: (idempotencyKey) => operation('PUT /api/v2/bots/{bot}/repositories', { path: { bot: slug }, body: change }, { idempotencyKey }),
  });

/* ---------------------------------------------------------------- changes */

type AgentPatch = Partial<Pick<AgentRow, 'display_name' | 'description' | 'reports_to'>>;

const patchRows = (slug: string, patch: Partial<AgentRow>) => (rows: AgentRow[] | undefined) =>
  rows?.map((r) => (r.slug === slug ? { ...r, ...patch } : r));
const patchDetail = (patch: Partial<AgentDetail>) => (d: AgentDetail | undefined) => (d ? { ...d, ...patch } : d);
const revisionOf = (slug: string) =>
  queryClient.getQueryData(agentsQuery.queryKey)?.find((r) => r.slug === slug)?.revision ??
  queryClient.getQueryData(agentQuery(slug).queryKey)?.revision ??
  1;
const directoryAgain = () => void queryClient.invalidateQueries({ queryKey: keys.directory() });

/** Name, role or manager: one definition change, sent against the revision on screen (409 when someone else changed it). */
export async function changeAgent(slug: string, patch: AgentPatch) {
  const out = await write({
    key: [agentsQuery.queryKey, agentQuery(slug).queryKey],
    optimistic: (cur: AgentRow[] | AgentDetail | undefined) =>
      Array.isArray(cur) ? patchRows(slug, patch)(cur) : patchDetail(patch as Partial<AgentDetail>)(cur),
    send: (idempotencyKey) =>
      api.post<{ revision?: number }>(`/api/v2/bots/${at(slug)}/definition`, { ...patch, expected_revision: revisionOf(slug) }, { idempotencyKey }),
  });
  directoryAgain();
  return out;
}

export interface ModelPick {
  model: string;
  effort?: string;
  harness?: string;
}

/** A new model: a transition, applied at once, against the agent's computer generation and revision. */
export async function setAgentModel(slug: string, pick: ModelPick) {
  const row = queryClient.getQueryData(agentsQuery.queryKey)?.find((r) => r.slug === slug);
  const effort = pick.effort ?? '';
  const patch: Partial<AgentRow> = {
    model: pick.model, resolved_model: pick.model, reasoning_effort: effort, model_source: 'bot',
    ...(pick.harness ? { harness: pick.harness } : {}),
  };
  const detail = agentQuery(slug).queryKey;
  const result = await write({
    key: [agentsQuery.queryKey, detail],
    optimistic: (cur: AgentRow[] | AgentDetail | undefined) => Array.isArray(cur) ? patchRows(slug, patch)(cur) : cur,
    send: (idempotencyKey) =>
      api.post<{ id: string }>(
        `/api/v2/bots/${at(slug)}/transitions`,
        {
          kind: 'model',
          model: pick.model,
          effort,
          harness: pick.harness ?? row?.harness,
          expected_generation: row?.machine?.generation ?? 0,
          expected_revision: revisionOf(slug),
        },
        { idempotencyKey },
      ),
  });
  // The next setting can use the revision from this read as soon as the model picker closes.
  await queryClient.refetchQueries({ queryKey: detail, exact: true, type: 'active' }, { cancelRefetch: false });
  return result;
}

type FallbackSaved = { fallback: BotFallbackSetting | null; revision: number };

export type FallbackPick = Pick<BotFallbackSetting, 'harness' | 'model' | 'compact_at'> & { effort?: string };

export function setAgentFallback(slug: string, fallback: FallbackPick | null, revision: number) {
  return write<FallbackSaved>({
    key: [agentQuery(slug).queryKey, agentsQuery.queryKey],
    wait: true,
    optimistic: (current: BotDetail | AgentRow[] | undefined) => current,
    settle: (current: BotDetail | AgentRow[] | undefined, updated) => {
      if (Array.isArray(current)) {
        return current.map((row) => row.slug === slug && (row.revision ?? 0) < updated.revision
          ? { ...row, revision: updated.revision } : row);
      }
      return current && (current.revision ?? 0) <= updated.revision ? { ...current, ...updated } : current;
    },
    send: (idempotencyKey) => api.post<FallbackSaved>(
      `/api/v2/bots/${at(slug)}/fallback`, { fallback, expected_revision: revision }, { idempotencyKey },
    ),
  });
}

/** Where its conversation compacts, in tokens (POST /api/v2/bots/{bot}/compact-at); null is its model's default. */
export const COMPACT_AT = [100000, 150000, 200000, 250000, 300000, 400000, 500000, 600000, 700000, 800000, 900000, 1000000] as const;

export async function setCompactAt(slug: string, compactAt: number | null) {
  const expected = revisionOf(slug);
  const result = await write({
    key: agentQuery(slug).queryKey,
    optimistic: (d: AgentDetail | undefined) => d && { ...d, compact_at: compactAt },
    send: (idempotencyKey) =>
      api.post<{ revision: number }>(`/api/v2/bots/${at(slug)}/compact-at`, { compact_at: compactAt, expected_revision: expected }, { idempotencyKey }),
    settle: (d: AgentDetail | undefined, { revision }) => d && { ...d, revision: Math.max(d.revision ?? 0, revision) },
  });
  queryClient.setQueryData(agentsQuery.queryKey, (rows) =>
    rows?.map((row) => row.slug === slug && (row.revision ?? 0) < result.revision ? { ...row, revision: result.revision } : row),
  );
  return result;
}

/** Pause or resume, on the roster (the agent's page) and the pause state a paused card reads. */
export function controlAgent(slug: string, action: 'pause' | 'resume') {
  const pause = pauseQuery(slug).queryKey;
  const state = action === 'pause' ? 'paused' : 'active';
  const revision = queryClient.getQueryData(pause)?.revision ?? revisionOf(slug);
  return write({
    key: [agentsQuery.queryKey, pause],
    optimistic: (cur: AgentRow[] | PauseState | undefined) => (Array.isArray(cur) ? patchRows(slug, { state })(cur) : cur && { ...cur, state }),
    send: (idempotencyKey) => api.post(`/api/v2/bots/${at(slug)}/control`, { action, expected_revision: revision }, { idempotencyKey }),
  });
}

/**
 * Archive: its open tasks go to `successor` (another agent's id), else to the person who runs it. The revision is read
 * before the row leaves the roster, and from the server when nothing on screen has it (Tico, search).
 */
export async function archiveAgent(slug: string, successor?: string) {
  const known =
    queryClient.getQueryData(agentsQuery.queryKey)?.find((r) => r.slug === slug)?.revision ??
    queryClient.getQueryData(agentQuery(slug).queryKey)?.revision;
  const revision = known ?? (await queryClient.fetchQuery(agentQuery(slug))).revision ?? 1;
  const out = await write({
    key: agentsQuery.queryKey,
    wait: true,
    optimistic: (rows: AgentRow[] | undefined) => rows?.filter((r) => r.slug !== slug),
    send: (idempotencyKey) =>
      api.post(`/api/v2/bots/${at(slug)}/archive`, { successor: successor || null, expected_revision: revision }, { idempotencyKey }),
  });
  directoryAgain();
  return out;
}

/** Into a team: a teammate added to a group leaves the one it was in (PATCH /api/v2/groups/{id}). */
export async function moveToTeam(kind: 'agent' | 'person', id: string, team: string) {
  const field = kind === 'agent' ? 'bots' : 'people';
  const out = await write({
    key: groupsQuery.queryKey,
    optimistic: (groups: Group[] | undefined) =>
      groups?.map((g) => {
        const rest = g[field].filter((x) => x !== id);
        return { ...g, [field]: g.id === team ? [...rest, id] : rest };
      }),
    send: (idempotencyKey) => operation('PATCH /api/v2/groups/{gid}', { path: { gid: team }, body: { add: { [field]: [id] } } }, { idempotencyKey }),
  });
  directoryAgain();
  void queryClient.invalidateQueries({ queryKey: agentsQuery.queryKey });
  void queryClient.invalidateQueries({ queryKey: peopleQuery.queryKey });
  return out;
}

export interface NewAgent {
  name: string;
  role?: string;
  team?: string;
  template?: string;
  computer?: string;
}

/** A new agent. Its model is left to the server, so it follows the connected plan's default. */
export async function addAgent(a: NewAgent): Promise<{ slug: string }> {
  const made = await api.post<{ slug: string }>('/api/v2/bots', {
    display_name: a.name,
    description: a.role ?? '',
    status: 'active',
    ...(a.template ? { template: a.template } : {}),
    ...(a.computer ? { runner_id: a.computer } : {}),
  });
  if (a.team && made.slug) await operation('PATCH /api/v2/groups/{gid}', { path: { gid: a.team }, body: { add: { bots: [made.slug] } } });
  directoryAgain();
  void queryClient.invalidateQueries({ queryKey: ['team'] });
  return made;
}

export interface Invite {
  email: string;
  name?: string;
  team?: string;
  role?: 'member' | 'admin';
}

/** Add them, then send the invite; an admin role is set after. */
export async function invitePerson(p: Invite): Promise<{ person: string }> {
  const added = await api.post<{ person: string }>('/api/v2/access/humans', { email: p.email, name: p.name ?? '', team: p.team ?? '' });
  await api.post(`/api/v2/access/humans/${at(added.person)}/invite`, {});
  if (p.role === 'admin') await api.post(`/api/v2/access/humans/${at(added.person)}`, { role: 'admin' });
  directoryAgain();
  void queryClient.invalidateQueries({ queryKey: ['team'] });
  return added;
}

export function setPersonRole(person: string, role: 'member' | 'admin') {
  return write({
    key: accessQuery.queryKey,
    optimistic: (a: Access | null | undefined) => (a ? { ...a, people: a.people.map((p) => (p.id === person ? { ...p, role } : p)) } : a),
    send: (idempotencyKey) => api.post(`/api/v2/access/humans/${at(person)}`, { role }, { idempotencyKey }),
  });
}

export async function setMemberPermission(person: string, field: 'create_bots' | 'add_people', enabled: boolean) {
  await write({
    key: accessQuery.queryKey,
    wait: true,
    optimistic: (a: Access | null | undefined) => a && {
      ...a,
      people: a.people.map((p) => p.id === person ? {
        ...p, [field]: enabled, ...(field === 'add_people' && { add_people_default: false }),
      } : p),
    },
    send: (idempotencyKey) => api.post(`/api/v2/access/humans/${at(person)}`, { [field]: enabled }, { idempotencyKey }),
  });
  void queryClient.invalidateQueries({ queryKey: ['settings', 'access'] });
}

export async function setPersonTitle(person: string, title: string) {
  const out = await write({
    key: peopleQuery.queryKey,
    optimistic: (roster: PeopleRoster | undefined) =>
      roster && { ...roster, people: roster.people.map((p) => (p.id === person ? { ...p, title } : p)) },
    send: (idempotencyKey) => operation('POST /api/v2/humans/{pid}', { path: { pid: person }, body: { title } }, { idempotencyKey }),
  });
  directoryAgain();
  return out;
}

/** Who a person reports to (a person's id) or their GitHub login: whoever manages them (POST /api/v2/humans/{id}). */
export async function setPersonFields(person: string, fields: Pick<PersonRow, 'reports_to' | 'github'>) {
  const out = await write({
    key: peopleQuery.queryKey,
    optimistic: (roster: PeopleRoster | undefined) =>
      roster && { ...roster, people: roster.people.map((p) => (p.id === person ? { ...p, ...fields } : p)) },
    send: (idempotencyKey) => operation('POST /api/v2/humans/{pid}', { path: { pid: person }, body: fields }, { idempotencyKey }),
  });
  directoryAgain();
  return out;
}

/** A person's name: an owner's or admin's edit (POST /api/v2/access/humans/{id}). */
export async function renamePerson(person: string, name: string) {
  const out = await write({
    key: peopleQuery.queryKey,
    optimistic: (roster: PeopleRoster | undefined) =>
      roster && { ...roster, people: roster.people.map((p) => (p.id === person ? { ...p, name } : p)) },
    send: (idempotencyKey) => api.post(`/api/v2/access/humans/${at(person)}`, { name }, { idempotencyKey }),
  });
  directoryAgain();
  return out;
}

/** Remove them: their sign-in and tokens end; their history stays. */
export async function removePerson(person: string) {
  const out = await write({
    key: peopleQuery.queryKey,
    wait: true,
    optimistic: (roster: PeopleRoster | undefined) => roster && { ...roster, people: roster.people.filter((p) => p.id !== person) },
    send: (idempotencyKey) => operation('POST /api/v2/humans/{pid}', { path: { pid: person }, body: { left: true } }, { idempotencyKey }),
  });
  directoryAgain();
  return out;
}

export function restartComputer(id: string) {
  return write({
    key: computersQuery.queryKey,
    optimistic: (rows: Computer[] | undefined) => rows?.map((c) => (c.id === id ? { ...c, restarting: true } : c)),
    send: (idempotencyKey) => api.post<{ requested?: boolean; running?: number }>(`/api/v2/computers/${at(id)}/restart`, { interrupt: true }, { idempotencyKey }),
  });
}

export async function placeAgent(bot: string, body: { pool: string } | { computer: string }) {
  const result = await operation('POST /api/v2/bots/{bot}/place', { path: { bot }, body });
  await Promise.all([agentsQuery.queryKey, agentQuery(bot).queryKey, computersQuery.queryKey, ['settings', 'pools'], ['settings', 'cloud-machines']].map(
    (queryKey) => queryClient.invalidateQueries({ queryKey }),
  ));
  return !!(result && typeof result === 'object' && 'waiting' in result && result.waiting);
}

/** Onto another computer: a transition, against the agent's computer generation and revision. */
export function moveAgent(slug: string, runner: string) {
  const row = queryClient.getQueryData(agentsQuery.queryKey)?.find((r) => r.slug === slug);
  const label = queryClient.getQueryData(computersQuery.queryKey)?.find((c) => c.id === runner)?.label ?? null;
  return write({
    key: agentsQuery.queryKey,
    optimistic: patchRows(slug, { machine: { ...row?.machine, runner_id: runner, label } }),
    send: (idempotencyKey) =>
      api.post<{ id: string }>(
        `/api/v2/bots/${at(slug)}/transitions`,
        { kind: 'machine', runner_id: runner, expected_generation: row?.machine?.generation ?? 0, expected_revision: revisionOf(slug) },
        { idempotencyKey },
      ),
  });
}

/** Who it works for: the people it serves (POST .../owners), at least one. */
export function setWorksFor(slug: string, people: string[]) {
  const names = new Map((queryClient.getQueryData(peopleQuery.queryKey)?.people ?? []).map((p) => [p.id, p.name]));
  return write({
    key: agentsQuery.queryKey,
    optimistic: patchRows(slug, { users: people.map((id) => ({ id, name: names.get(id) })) }),
    send: (idempotencyKey) =>
      api.post<{ revision?: number }>(`/api/v2/bots/${at(slug)}/owners`, { owners: people, expected_revision: revisionOf(slug) }, { idempotencyKey }),
  });
}

/** A new standing credential for an agent that runs elsewhere: shown once; the one before stops at once. */
export interface Credential {
  token: string;
  harness?: string;
  setup?: { url?: string };
}

export const newCredential = (slug: string) => api.post<Credential>(`/api/v2/bots/${at(slug)}/agent-credential`, {});

/** A task for a person: theirs at once on their page, taken back if the server refuses. */
export async function giveTask(actor: string, title: string, message?: string) {
  const now = new Date().toISOString();
  const row: OwnTask = { id: `tmp:${now}`, number: null, title, status: 'open', pipeline_id: null, stage_id: null, owner_id: actor, turn: null, updated_at: now } as OwnTask;
  return write<{ task?: OwnTask }>({
    key: openTasksQuery(actor).queryKey,
    optimistic: (cur: OwnTasks | undefined) => (cur ? { ...cur, tasks: [row, ...cur.tasks] } : cur),
    send: async (idempotencyKey) => saved(await operation('POST /api/v2/tasks', { body: { title, owner: actor, ...(message ? { message } : {}) } }, { idempotencyKey })),
  });
}

/** Who may see, read and write to a person or a team. Refused (null) to anyone who does not manage them. */
export type AccessView = Pick<TeammateAccessView, 'see' | 'read' | 'write' | 'revision' | 'you'>;
export type Levels = Pick<AccessView, 'see' | 'read' | 'write'>;

export const teammateAccessQuery = (kind: 'person' | 'team', id: string) =>
  queryOptions({
    queryKey: ['team', 'access', kind, id] as const,
    queryFn: async ({ signal }): Promise<AccessView | null> => {
      try {
        return kind === 'person'
          ? await operation('GET /api/v2/humans/{pid}/access', { path: { pid: id } }, { signal })
          : await operation('GET /api/v2/groups/{gid}/access', { path: { gid: id } }, { signal });
      } catch (e) {
        if (e instanceof ApiError && (e.status === 403 || e.status === 401 || e.status === 404)) return null;
        throw e;
      }
    },
  });

/** One line for the Access fact: open to everyone, or narrowed. */
export const reachLine = (a: Levels) => (a.see.everyone && a.read.everyone && a.write.everyone ? 'Everyone' : 'Limited');

export function setTeammateAccess(kind: 'person' | 'team', id: string, levels: Levels) {
  const key = teammateAccessQuery(kind, id).queryKey;
  const revision = queryClient.getQueryData(key)?.revision ?? 0;
  return write({
    key,
    optimistic: (cur: AccessView | null | undefined) => (cur ? { ...cur, ...levels } : cur),
    send: (idempotencyKey) =>
      kind === 'person'
        ? operation('PUT /api/v2/humans/{pid}/access', { path: { pid: id }, body: { ...levels, revision } }, { idempotencyKey })
        : operation('PUT /api/v2/groups/{gid}/access', { path: { gid: id }, body: { ...levels, revision } }, { idempotencyKey }),
  });
}

/** A Tico account for someone on the roster, with a made-up password answered once and kept nowhere. */
export const makePassword = (person: string) =>
  api.post<{ person: string; email?: string; password: string }>(`/api/v2/access/humans/${at(person)}/password`, {});

/* ---------------------------------------------------------------- sign-ins on a computer */

/** A sign-in or sign-out the computer runs, read back until it ends. */
export interface Login {
  id: string;
  runner_id?: string;
  state: string;
  url?: string | null;
  code?: string | null;
  accepts_code?: boolean;
  code_sent?: boolean;
  message?: string | null;
}

export const LIVE_LOGIN = ['requested', 'starting', 'waiting', 'finishing'];
const logins = (rid: string) => `/api/v2/computers/${at(rid)}` as const;

export const startLogin = (rid: string, runtime: string) => api.post<Login>(`${logins(rid)}/logins`, { runtime });
export const startLogout = (rid: string, runtime: string) => api.post<Login>(`${logins(rid)}/logouts`, { runtime });
export const sendLoginCode = (rid: string, lid: string, code: string) => api.post<Login>(`${logins(rid)}/logins/${at(lid)}/code`, { code });
export const cancelLogin = (rid: string, lid: string) => api.post<Login>(`${logins(rid)}/logins/${at(lid)}/cancel`, {});

/** One read of a sign-in or sign-out under way. Not a query: a sign-in's answer holds the provider's one-time code
    and page, which stay in its dialog's state (polled with `poll` from @/lib), never the query cache. */
export const readLogin = (rid: string, lid: string, signal?: AbortSignal) => api.get<Login>(`${logins(rid)}/logins/${at(lid)}`, { signal });

/** The agents a sign-out would stop, for the question before it. */
export const signOutStopsQuery = (rid: string, runtime: string) =>
  queryOptions({
    queryKey: ['team', 'logout-bots', rid, runtime] as const,
    queryFn: async ({ signal }) =>
      (await api.get<{ bots?: { bot: string; name?: string }[] }>(`${logins(rid)}/logouts/bots?${q({ runtime })}`, { signal })).bots ?? [],
    staleTime: 0,
  });

/* ---------------------------------------------------------------- copies of an agent */

/** A person's own copy of an agent that allows them (a roster row that follows the original: `shared_from`). */
export interface Branch {
  id: string;
  slug: string;
  display_name?: string;
  owner_id?: string | null;
  status?: string;
  revision?: number;
  shared_from?: string | null;
  profile?: { name?: string; label?: string; summary?: string } | null;
}
export interface Branches {
  /** The original's bot id. */
  original: string;
  /** Whether the original allows copies. */
  shared?: boolean;
  branches?: Branch[];
}

/** The original and its copies, from either one's page. Null to anyone who may not read them. */
export const branchesQuery = (slug: string) =>
  queryOptions({
    queryKey: ['team', 'branches', slug] as const,
    queryFn: async ({ signal }): Promise<Branches | null> => {
      try {
        return await api.get<Branches>(`/api/v2/bots/${at(slug)}/branches`, { signal });
      } catch (e) {
        if (e instanceof ApiError && (e.status === 403 || e.status === 401 || e.status === 404)) return null;
        throw e;
      }
    },
  });

const copiesAgain = () => {
  void queryClient.invalidateQueries({ queryKey: ['team', 'branches'] });
  void queryClient.invalidateQueries({ queryKey: agentsQuery.queryKey });
  directoryAgain();
};

/** My copy of `source`, on my computer, or planned until I add one (no computer). */
export async function makeCopy(source: string, runner?: string) {
  const made = await api.post<Branch & { created?: boolean }>(`/api/v2/bots/${at(source)}/copies`, runner ? { runner_id: runner } : {});
  copiesAgain();
  return made;
}

/** A copy's own status: Setting up (planned), Active or Paused. */
export async function setAgentStatus(slug: string, status: 'planned' | 'active' | 'paused') {
  const out = await write({
    key: agentsQuery.queryKey,
    optimistic: patchRows(slug, { status }),
    send: (idempotencyKey) => api.post<{ revision?: number }>(`/api/v2/bots/${at(slug)}/definition`, { status, expected_revision: revisionOf(slug) }, { idempotencyKey }),
  });
  copiesAgain();
  return out;
}

export interface Profile {
  name: string;
  label: string;
  description: string;
}

export const profilesQuery = queryOptions({
  queryKey: ['team', 'profiles'] as const,
  queryFn: async ({ signal }) => (await operation('GET /api/v2/profiles', {}, { signal })).profiles ?? [],
});

/** How it takes work. Leaving Custom deletes the wake rules it copied: refused (409 conflict) unless `dropRules`. */
type ProfileName = NonNullable<OperationInput<'POST /api/v2/bots/{bot}/profile'>['body']>['profile'];

export async function setProfile(slug: string, profile: ProfileName, dropRules?: boolean) {
  const out = await operation('POST /api/v2/bots/{bot}/profile', {
    path: { bot: slug },
    body: { profile, expected_revision: revisionOf(slug), ...(dropRules ? { confirm_drop_rules: true } : {}) },
  });
  copiesAgain();
  return out;
}

/* ---------------------------------------------------------------- a computer's screen */

/** One screen session (POST /api/v2/computers/{rid}/screen/sessions, backend/screen.py). `ws_path` carries a
    single-use ticket good for a minute: only the component that connects holds it, never the query cache, the address
    or a log. */
export type { ScreenSession };

/** The computer's operator or an admin, in person: the server refuses the Assistant and API tokens. */
export const openScreenSession = (rid: string, control: boolean, display?: string | null) =>
  operation('POST /api/v2/computers/{rid}/screen/sessions', {
    path: { rid },
    body: display ? { control, display } : { control },
  });

/** Who may open the screen: off, view or control. Off closes open sessions; view closes the ones in control. */
export function setScreenMode(rid: string, mode: 'off' | 'view' | 'control') {
  return write({
    key: computersQuery.queryKey,
    optimistic: (rows: Computer[] | undefined) => rows?.map((c) => (c.id === rid ? { ...c, screen: mode } : c)),
    send: (idempotencyKey) => operation('POST /api/v2/computers/{rid}/screen', { path: { rid }, body: { mode } }, { idempotencyKey }),
  });
}

/** The browser end of a session: the hub relays it to the computer's VNC server, view only or in control. */
export function screenSocket(path: string): WebSocket {
  if (!/^\/api\/v2\/runners\/[^/?]+\/screen\/ws\?/.test(path)) throw new ApiError(0, 'bad_session', 'Could not open the screen');
  const ws = new WebSocket(`${location.protocol === 'https:' ? 'wss:' : 'ws:'}//${location.host}${path}`, ['binary']);
  ws.binaryType = 'arraybuffer';
  return ws;
}

/* ---------------------------------------------------------------- an account's browser (Open browser) */

const browser = (tool: string, account: string) => `/api/v2/website-tools/${at(tool)}/accounts/${at(account)}/browser` as const;

/** Open, or wake, the website account's browser for a person's live view. */
export const openBrowser = (tool: string, account: string) =>
  operation('POST /api/v2/website-tools/{tool_id}/accounts/{account_id}/browser', { path: { tool_id: tool, account_id: account }, body: {} });

/** Take control (agents wait until it is given back, or 5 idle minutes), or give it back. */
export const setBrowserControl = (tool: string, account: string, take: boolean) =>
  operation('POST /api/v2/website-tools/{tool_id}/accounts/{account_id}/browser/control', { path: { tool_id: tool, account_id: account }, body: { take } });

/** A click (page pixels), typed text, a key or a scroll, from the person in control. */
export const sendBrowserInput = (tool: string, account: string, input: BrowserInput) =>
  operation('POST /api/v2/website-tools/{tool_id}/accounts/{account_id}/browser/input', { path: { tool_id: tool, account_id: account }, body: input });

export interface BrowserFrame {
  image: Blob;
  /** The page's address, scrubbed by the server. */
  url: string;
  width: number;
  height: number;
}

/** The newest picture of the page (JPEG), or null before the first. Never cached: the caller shows it and lets it go. */
export async function browserFrame(tool: string, account: string, signal?: AbortSignal): Promise<BrowserFrame | null> {
  let res: Response;
  try {
    res = await fetch(`${browser(tool, account)}/frame`, { credentials: 'same-origin', cache: 'no-store', signal: signal ?? null });
  } catch (e) {
    if (e instanceof DOMException && e.name === 'AbortError') throw e;
    throw new ApiError(0, 'network', 'The server did not answer', true);
  }
  if (res.status === 204) return null;
  if (!res.ok) {
    let problem: Problem['error'] | undefined;
    try {
      problem = ((await res.json()) as Partial<Problem>).error;
    } catch {
      // not JSON
    }
    throw new ApiError(res.status, problem?.code ?? `http_${res.status}`, problem?.detail ?? res.statusText, res.status >= 500);
  }
  return {
    image: await res.blob(),
    url: res.headers.get('X-Page-Url') ?? '',
    width: Number(res.headers.get('X-Page-Width')) || 0,
    height: Number(res.headers.get('X-Page-Height')) || 0,
  };
}

/* ---------------------------------------------------------------- a person's Slack, an agent's instructions */

/** One Slack DM between a person and an agent, through Tico's Slack app (its hub conversation). */
export interface SlackThread {
  /** The agent's bot id. */
  bot: string;
  display_name?: string;
  conversation_id: string;
  channel?: string;
  last_message_at?: string | null;
  messages?: { id?: string; body?: string | null; sender_id?: string; created_at?: string }[] | null;
}

/** Their Slack DMs with agents (GET /api/v2/humans/{id}/slack), newest first. Only the person and the owner may read
    them: anyone else gets a 403. */
export const slackQuery = (person: string) =>
  queryOptions({
    queryKey: ['team', 'slack', person] as const,
    queryFn: async ({ signal }) =>
      (await api.get<{ threads?: SlackThread[] | null }>(`/api/v2/humans/${at(person)}/slack`, { signal })).threads ?? [],
  });

/** The server keeps no route that writes an agent's instructions: its computer publishes AGENTS.md. A change is a
    message to Tico (POST /api/v2/assistant/messages, at most 8000 characters), which makes it there (ui bot-details.ts). */
export const TICO_TEXT_MAX = 8000;
export const tellTico = (text: string) => operation('POST /api/v2/assistant/messages', { body: { text } });

/* ---------------------------------------------------------------- cloud agents */

/** The cloud coding agents (GET /api/v2/cloud-agents): a fixed list; the supported ones are added, the rest requested. */
export const cloudAgentsQuery = queryOptions({
  queryKey: ['team', 'cloud-agents'] as const,
  queryFn: async ({ signal }): Promise<CloudAgent[]> => (await operation('GET /api/v2/cloud-agents', {}, { signal })).agents,
  staleTime: Infinity,
});

/** The open seats with their cloud agent request (GET /api/v2/seats): `agent` and `request_state` say what is asked. */
export const seatsQuery = queryOptions({
  queryKey: ['team', 'seats'] as const,
  queryFn: async ({ signal }): Promise<ChartSeat[]> => (await operation('GET /api/v2/seats', {}, { signal })).seats,
});

/** A requested seat's Connecting page (GET /api/v2/seats/{id}/request): the agent, where the request stands, and the
    first task waiting for it. A seat with no request, or one closed, is a 404. */
export const seatAgentQuery = (seat: string) =>
  queryOptions({
    queryKey: ['team', 'seat-agent', seat] as const,
    queryFn: ({ signal }): Promise<SeatAgent> => operation('GET /api/v2/seats/{seat_id}/request', { path: { seat_id: seat } }, { signal }),
    retry: (n, e) => !(e instanceof ApiError && e.status === 404) && n < 2,
  });

/** A request still with Tico support: filed, being filed, or being canceled. Building and ready are on their way too. */
export const isOpenRequest = (seat: Pick<ChartSeat, 'agent' | 'request_state'>) =>
  !!seat.agent && !!seat.request_state && seat.request_state !== 'canceled';

/** Add a supported agent as a Tico agent on its harness, under `reports_to` in `team` (POST /api/v2/cloud-agents/{id}/add). */
export async function addCloudAgent(agent: string, body: CloudAgentAdd): Promise<CloudAgentAdded & { slug: string }> {
  const made = await operation('POST /api/v2/cloud-agents/{agent_id}/add', { path: { agent_id: agent }, body });
  directoryAgain();
  void queryClient.invalidateQueries({ queryKey: ['team'] });
  return made;
}

/** Request an agent Tico does not connect yet: a Recruiting seat holds its place and Tico support hears of it. */
export async function requestCloudAgent(agent: string, body: CloudAgentRequest): Promise<ChartSeat> {
  const seat = await operation('POST /api/v2/cloud-agents/{agent_id}/request', { path: { agent_id: agent }, body });
  queryClient.setQueryData(seatsQuery.queryKey, (seats: ChartSeat[] | undefined) => seats && [...seats.filter((x) => x.id !== seat.id), seat]);
  void queryClient.invalidateQueries({ queryKey: ['team'] });
  return seat;
}

/** Withdraw a request: Tico support hears of it and the seat closes (POST /api/v2/seats/{id}/cancel-request). */
export async function cancelCloudRequest(seat: string): Promise<SeatCanceled> {
  const out = await write({
    key: seatsQuery.queryKey,
    wait: true,
    optimistic: (seats: ChartSeat[] | undefined) => seats?.filter((x) => x.id !== seat),
    send: (idempotencyKey) => operation('POST /api/v2/seats/{seat_id}/cancel-request', { path: { seat_id: seat } }, { idempotencyKey }),
  });
  void queryClient.invalidateQueries({ queryKey: ['team'] });
  return out;
}
