import { queryOptions } from '@tanstack/react-query';
import { ApiError, api, operation } from '@/api/client';
import type {
  CompanyFloor,
  FactoryCreated,
  FactoryMap,
  Goal,
  GoalCheckinView,
  GoalCreate,
  GoalProposalView,
  GoalResult,
  GoalTree,
  GoalUpdate,
  Group,
  Kpi,
  KpiCreate,
  KpiDetail,
  KpiReadingResult,
  KpiReadingView,
  KpiTarget,
  KpiUpdate,
  LibrarianMarketSetup,
  MatterList,
  MatterRow,
  Product,
  ProductList,
  ProductResult,
  ProductUpdate,
  RiskDetail,
  RiskList,
  RiskResult,
  RiskUpdate,
  StrategyBet,
  StrategyPublished,
  StrategyVersionRow,
  StrategyView,
  TaskBrief,
} from '@/api/schema';
import { keys, needsYouItems, queryClient, quietRoot, write } from '@/data';
import type {
  GetGoalsNeedsYouResponse,
  Matter,
  MatterDate,
  MatterDateResult,
  MatterDateWrite,
  MatterResult,
  MatterWrite,
  RiskObligation,
  TaskFileResult,
  TaskFileView,
  TaskResult,
} from '@/api/schema';

/* Company, Strategy, Products and Risk. None of these has a live topic: each root is read again after the person's
   own writes, on reconnect and on open when older than 60 s. Two figures on Company read other areas' endpoints
   under those areas' roots (finance, usage) and Market reads Listening's stats under `listening`. */

for (const root of ['company', 'goals', 'kpis', 'strategy', 'brand', 'market', 'products', 'risks', 'groups', 'finance', 'usage', 'needs', 'listening']) quietRoot(root);

const enc = encodeURIComponent;
/* Typed by operation (src/api/client.ts) wherever the route is in the v2 contract. Outside it, so on `api`: Market's
   reads and writes (spend, briefings, value chain, entities and sizes), Listening's stats, Access, the brand and its
   drafts, Growth's placed KPIs and the contact search (no api_v2 mark on their routes). */
const tmpId = () => `tmp:${Math.random().toString(36).slice(2, 10)}`;

// ---------------------------------------------------------------- Company: the Floor and its figures

export type Pipeline = CompanyFloor['factories'][number]['pipelines'][number];
export type Stage = Pipeline['stages'][number];

export const floorQuery = queryOptions({
  queryKey: ['company', 'floor'],
  queryFn: ({ signal }) => operation('GET /api/v2/company/floor', {}, { signal }),
});

/** One page of open tasks in a stage. A task-list key, so the stream keeps it current. */
export const stageParams = (pipeline: string, stage: string) => ({ brief: true, pipeline, stage, status: 'open', snoozed: 'all', limit: 20 });
type StageTasks = { tasks: TaskBrief[]; cursor?: string; next_after?: string | null };
function readStageTasks(params: ReturnType<typeof stageParams> & { after?: string }, signal?: AbortSignal) {
  return operation('GET /api/v2/tasks', { query: params }, { signal }).then((r) => r as StageTasks);
}

export const stageTasksQuery = (pipeline: string, stage: string) => {
  const params = stageParams(pipeline, stage);
  return queryOptions({
    queryKey: keys.tasks.list(params),
    queryFn: ({ signal }) => readStageTasks(params, signal),
  });
};

export async function loadMoreStageTasks(pipeline: string, stage: string, after: string) {
  const params = stageParams(pipeline, stage);
  const page = await readStageTasks({ ...params, after });
  queryClient.setQueryData<StageTasks>(keys.tasks.list(params), (current) => {
    if (current?.next_after !== after) return current;
    const seen = new Set(current.tasks.map((t) => t.id));
    return { ...current, tasks: [...current.tasks, ...page.tasks.filter((t) => !seen.has(t.id))], next_after: page.next_after };
  });
}

const isExpectedMissing = (err: unknown) => err instanceof ApiError && (err.status === 403 || err.status === 404);

/** Revenue over the last seven days, in dollars; null when the person may not read finance. */
export const revenueQuery = queryOptions({
  queryKey: ['finance', 'metric', 'revenue', { days: 7 }],
  queryFn: async ({ signal }) => {
    try {
      return await operation('GET /api/v2/finance/metrics/{name}', { path: { name: 'revenue' }, query: { days: 7 } }, { signal });
    } catch (err) {
      if (isExpectedMissing(err)) return null;
      throw err;
    }
  },
});

const day = (d: Date) => d.toISOString().slice(0, 10);
/** Agent spend over the last 30 days, by day. */
export const spendQuery = queryOptions({
  queryKey: ['usage', 'company', { days: 30 }],
  queryFn: async ({ signal }) => {
    const to = new Date();
    const from = new Date(to.getTime() - 29 * 86_400_000);
    try {
      return await operation('GET /api/v2/usage', { query: { group: 'day', from: day(from), to: day(to) } }, { signal });
    } catch (err) {
      if (isExpectedMissing(err)) return null;
      throw err;
    }
  },
});

// ---------------------------------------------------------------- Strategy

/** A bet, a published version and the Strategy page (GET /api/v2/strategy, backend/strategy.py view). */
export type Bet = StrategyBet;
export type StrategyVersion = StrategyPublished;
export type Strategy = StrategyView;

export const strategyQuery = queryOptions({
  queryKey: ['strategy'],
  queryFn: ({ signal }) => operation('GET /api/v2/strategy', {}, { signal }),
});

/** One row of the history: every save that changed something is a version (GET /api/v2/strategy/versions). */
export type VersionRow = StrategyVersionRow;
export const strategyVersionsQuery = queryOptions({
  queryKey: ['strategy', 'versions'],
  queryFn: ({ signal }) => operation('GET /api/v2/strategy/versions', { query: { limit: 50 } }, { signal }),
});
/** One version whole, with its bets as they were. A published version never changes. */
export type StrategySnapshot = StrategyPublished;
export const strategyVersionQuery = (n: number) =>
  queryOptions({
    queryKey: ['strategy', 'version', n],
    queryFn: ({ signal }) => operation('GET /api/v2/strategy/versions/{n}', { path: { n } }, { signal }),
    staleTime: Infinity,
  });
// Market: the latest briefing, the market's spend and players, its value chain, and Listening's posts a day. None of
// the market reads is in the schema; these are their shapes as backend/modules/market/market_spend.py, market.py and
// market_briefing.py send them (the fields the pages read).
export interface MarketItem {
  text: string;
  kind?: string;
  entity_ids?: string[];
}
export interface MarketFigure {
  metric?: string;
  value?: number | string | null;
  text?: string | null;
  kind?: string | null;
  as_of?: string | null;
  source_url?: string | null;
}
export interface MarketPlayer {
  entity_id?: string;
  name: string;
  figures?: MarketFigure[] | null;
}
interface MarketRange {
  spend_usd?: number | null;
  low_usd?: number | null;
  high_usd?: number | null;
}
/** A shared parameter of an estimate: a bare value, or the value with whether it is a judgement and its source. */
export type MarketParam = number | string | null | { value?: unknown; judgement?: boolean; source?: string | null };
export interface MarketEstimate extends MarketRange {
  id: string;
  method: string;
  status?: string | null;
  error?: string | null;
  arithmetic?: string | null;
  formula?: string | null;
  params?: Record<string, MarketParam> | null;
  evidence?: { source_url?: string | null; source_kind?: string | null; quote?: string | null }[] | null;
  overlaps?: string | null;
  spread?: string | null;
}
export interface MarketSegment {
  id: string;
  name: string;
  parent?: string | null;
  depth?: number;
  summary?: string | null;
  size?: (MarketRange & { id?: string; growth_pct?: number | null; confidence?: 'high' | 'medium' | 'low' | null; accepted?: boolean; error?: string | null; overlaps?: string | null; spread?: string | null }) | null;
  rolled_usd?: { spend_usd?: number | null } | null;
  estimates?: MarketEstimate[] | null;
  disagree?: boolean;
  players?: MarketPlayer[] | null;
  self?: boolean;
}
export interface MarketDefinition {
  description?: string | null;
  year?: string | number | null;
  geography?: string | null;
  currency?: string | null;
  includes?: string[] | null;
  excludes?: string[] | null;
  counting_rules?: string[] | null;
  params?: Record<string, MarketParam> | null;
}
/** The open "Size the market" task: whose turn it is, and the reader's question when it waits on them. */
export interface MarketSizing {
  id: string;
  turn?: string | null;
  ask?: { line?: string | null } | null;
}
export interface MarketSpend {
  name?: string | null;
  definition?: MarketDefinition | null;
  year?: string | number | null;
  total?: MarketRange | null;
  segments?: MarketSegment[] | null;
  sizing?: MarketSizing | null;
}
export interface MarketBriefing {
  briefing?: { week?: string; title: string; body?: string; created_at?: string; items?: MarketItem[]; touched?: { id: string; n?: number; statement: string }[] } | null;
}
/** GET /api/v2/market/value-chain: who supplies, sells and buys around the company, layer by layer. */
export interface ValueChain {
  layers?: { key: string; title: string; nodes?: { id: string; name: string; type?: string; self?: boolean }[] | null }[] | null;
}
/** GET /api/v2/market/entities/{id}?names=true: one organization's note, its relations named. */
export interface MarketNote {
  entity: { id: string; name: string; type?: string | null; tier?: string | null; summary?: string | null; aliases?: string[] | null };
  edges?: Record<string, { out?: { src: string; dst: string }[]; in?: { src: string; dst: string }[] }>;
  evidence?: { our_read?: string | null; quote?: string | null }[];
  neighbors?: { id: string; name: string }[];
}
/** GET /api/v2/listening/stats (backend/listening.py stats; the schema leaves it untyped): posts sent on each day by
    site, and the newest posts sent on, each one's text clipped. */
export interface ListeningStats {
  daily?: { day: string; sources?: Record<string, number> }[];
  recent?: { item_id: string; source: string; text: string; url?: string | null; at?: string | null }[];
}

export const marketSpendQuery = queryOptions({
  queryKey: ['market', 'spend'],
  queryFn: ({ signal }) => api.get<MarketSpend>('/api/v2/market/spend?dimension=offering', { signal }),
});
export const marketBriefingQuery = queryOptions({
  queryKey: ['market', 'briefing'],
  queryFn: ({ signal }) => api.get<MarketBriefing>('/api/v2/market/briefings/latest', { signal }),
});
export const valueChainQuery = queryOptions({
  queryKey: ['market', 'chain'],
  queryFn: ({ signal }) => api.get<ValueChain>('/api/v2/market/value-chain', { signal }),
});
/** How many organizations the market holds: none means it was never set up. */
export const marketCountQuery = queryOptions({
  queryKey: ['market', 'count'],
  queryFn: async ({ signal }) => (await api.get<{ total?: number | null; entities?: unknown[] }>('/api/v2/market/entities?status=active&limit=1', { signal })).total ?? 0,
});
export const marketNoteQuery = (id: string) =>
  queryOptions({
    queryKey: ['market', 'note', id],
    queryFn: ({ signal }) => api.get<MarketNote>(`/api/v2/market/entities/${enc(id)}?names=true`, { signal }),
  });
/** The owner's answers to Market's four set-up questions so far, and the research task they filed. */
export const marketSetupQuery = queryOptions({
  queryKey: ['market', 'setup'],
  queryFn: async ({ signal }) => (await operation('GET /api/v2/librarian/setup', {}, { signal })).market,
});
export type MarketSetupState = LibrarianMarketSetup;
export type MarketAnswer = keyof LibrarianMarketSetup['answers'];

/** Keep the answers (`save`, `skip`), or `finish`: file the research to the Librarian. Owner only. */
export function setUpMarket(answers: LibrarianMarketSetup['answers'], step: number, action: 'save' | 'skip' | 'finish') {
  return write<LibrarianMarketSetup>({
    key: marketSetupQuery.queryKey,
    optimistic: (m: LibrarianMarketSetup | undefined) => m && { ...m, answers, step, skipped: action === 'skip' },
    send: (idempotencyKey) => operation('POST /api/v2/librarian/setup/market', { body: { answers, step, action } }, { idempotencyKey }),
    settle: (_m: LibrarianMarketSetup | undefined, r) => r,
  });
}

/** The owner asks the Librarian to define and size the market from a sentence. */
export function sizeMarket(description: string) {
  return write<{ task_id?: string; sizing?: MarketSizing | null }>({
    key: marketSpendQuery.queryKey,
    optimistic: (m: MarketSpend | undefined) => m && { ...m, definition: { ...m.definition, description } },
    send: (idempotencyKey) => api.post<{ task_id?: string; sizing?: MarketSizing | null }>('/api/v2/market/spend/research', { description }, { idempotencyKey }),
    settle: (m: MarketSpend | undefined, r) => m && { ...m, sizing: r.sizing ?? m.sizing },
  });
}

const mapEstimates = (m: MarketSpend | undefined, f: (e: MarketEstimate, s: MarketSegment) => MarketEstimate) =>
  m && { ...m, segments: m.segments?.map((s) => ({ ...s, estimates: s.estimates?.map((e) => f(e, s)) })) };

/** An estimate becomes its segment's size. */
export function acceptSize(size: string) {
  return write<unknown>({
    key: marketSpendQuery.queryKey,
    optimistic: (m: MarketSpend | undefined) => mapEstimates(m, (e) => (e.id === size ? { ...e, status: 'accepted' } : e)),
    send: (idempotencyKey) => api.post<unknown>(`/api/v2/market/sizes/${enc(size)}/accept`, {}, { idempotencyKey }),
  });
}

/** One parameter of an estimate, changed by the owner: the server works the estimate out again. */
export function setSizeParam(size: string, name: string, value: number) {
  const put = (p: MarketParam | undefined): MarketParam => (p && typeof p === 'object' ? { ...p, value } : value);
  return write<unknown>({
    key: marketSpendQuery.queryKey,
    optimistic: (m: MarketSpend | undefined) => mapEstimates(m, (e) => (e.id === size ? { ...e, params: { ...e.params, [name]: put(e.params?.[name]) } } : e)),
    send: (idempotencyKey) => api.post<unknown>(`/api/v2/market/sizes/${enc(size)}/params`, { params: { [name]: value } }, { idempotencyKey }),
  });
}

export const listeningStatsQuery = queryOptions({
  queryKey: ['listening', 'stats', { days: 14 }],
  queryFn: async ({ signal }) => {
    try {
      const since = new Date(Date.now() - 14 * 86_400_000).toISOString();
      return await api.get<ListeningStats>(`/api/v2/listening/stats?since=${enc(since)}`, { signal });
    } catch (err) {
      if (isExpectedMissing(err)) return null;
      throw err;
    }
  },
});

// ---------------------------------------------------------------- Org: the factories and who may make one

/** The live factories and the live pipelines with the factory each sits in; null when the read fails (the section is
    then left out, as the old Org page did). */
export const factoriesQuery = queryOptions({
  queryKey: ['company', 'factories'],
  queryFn: async ({ signal }) => {
    try {
      return await operation('GET /api/v2/factories', { query: { period: '7d' } }, { signal });
    } catch (err) {
      if (isExpectedMissing(err)) return null;
      throw err;
    }
  },
});

/** The reader's company role ('owner', 'admin') and the company owner's person id, as Access gives them; nulls for a
    member, whom Access refuses. */
export const accessQuery = queryOptions({
  queryKey: ['company', 'access'],
  queryFn: async ({ signal }) => {
    try {
      const r = await api.get<{ you?: string; owner?: { person?: string | null } }>('/api/v2/access', { signal });
      return { you: r.you ?? null, owner: r.owner?.person ?? null };
    } catch (err) {
      if (isExpectedMissing(err)) return { you: null, owner: null };
      throw err;
    }
  },
});

/** A new factory, shown at once at the end of the list. Only the company's owner and Admins (403 for anyone else; 409
    when a live factory has the name). */
export function createFactory(name: string, goal: string) {
  const id = tmpId();
  return write<FactoryCreated>({
    key: factoriesQuery.queryKey,
    optimistic: (m: FactoryMap | null | undefined) => m && { ...m, factories: [...m.factories, { id, name, goal, manager_id: null, done: 0 }] },
    send: (idempotencyKey) => operation('POST /api/v2/factories', { body: goal ? { name, goal } : { name } }, { idempotencyKey }),
    settle: (m: FactoryMap | null | undefined, r) => m && { ...m, factories: m.factories.map((f) => (f.id === id ? { ...f, id: r.factory.id } : f)) },
    revert: (m: FactoryMap | null | undefined) => m && { ...m, factories: m.factories.filter((f) => f.id !== id) },
  });
}

/** A group on the chart; its `lead` comes only to a caller who may read leads. */
export type Team = Group;
export const groupsQuery = queryOptions({
  queryKey: keys.groups(),
  queryFn: ({ signal }) => operation('GET /api/v2/groups', {}, { signal }),
});

/** A teammate into another group (it leaves the one it was in), or out of its group when `to` is empty. */
export function moveTeammate(who: string, from: string, to: string) {
  const agent = who.startsWith('bot:');
  const bare = who.slice(who.indexOf(':') + 1);
  const source = agent ? queryClient.getQueryData<Team[]>(groupsQuery.queryKey)?.find((g) => g.id === from) : undefined;
  const index = source?.bots.findIndex((id, i) => id === bare || source.bot_slugs[i] === bare) ?? -1;
  const id = source?.bots[index] ?? bare;
  const slug = source?.bot_slugs[index] ?? bare;
  const strip = (g: Team): Team =>
    agent ? { ...g, bots: g.bots.filter((b) => b !== id), bot_slugs: g.bot_slugs.filter((_, i) => g.bots[i] !== id) } : { ...g, people: g.people.filter((p) => p !== id && p !== who) };
  const add = (g: Team): Team => (agent ? { ...g, bots: [...g.bots, id], bot_slugs: [...g.bot_slugs, slug] } : { ...g, people: [...g.people, id] });
  return write<Team>({
    key: groupsQuery.queryKey,
    optimistic: (gs: Team[] | undefined) => gs?.map((g) => (g.id === to ? add(strip(g)) : strip(g))),
    send: (idempotencyKey) => {
      const members = agent ? { bots: [id] } : { people: [id] };
      return operation('PATCH /api/v2/groups/{gid}', { path: { gid: to || from }, body: to ? { add: members } : { remove: members } }, { idempotencyKey });
    },
  });
}

/** A teammate becomes its group's one lead (the old one stops), or the group has none when `who` is empty. The server
    names a person `person:<id>` and an agent `bot:<id>`; the chart shows it at once and keeps the server's answer. */
export function setTeamLead(gid: string, who: string) {
  const group = queryClient.getQueryData<Team[]>(groupsQuery.queryKey)?.find((g) => g.id === gid);
  let lead = '';
  if (who.startsWith('bot:')) {
    const bare = who.slice(4);
    const index = group?.bots.findIndex((id, i) => id === bare || group.bot_slugs[i] === bare) ?? -1;
    lead = `bot:${group?.bots[index] ?? bare}`;
  } else if (who) lead = `person:${who.slice(who.indexOf(':') + 1)}`;
  return write<Team>({
    key: groupsQuery.queryKey,
    optimistic: (gs: Team[] | undefined) => gs?.map((g) => (g.id === gid ? { ...g, lead } : g)),
    send: (idempotencyKey) => operation('PATCH /api/v2/groups/{gid}', { path: { gid }, body: { lead } }, { idempotencyKey }),
    settle: (gs: Team[] | undefined, saved: Team) => (saved?.id ? gs?.map((g) => (g.id === saved.id ? { ...g, ...saved } : g)) : gs),
  });
}

// Brand: the published book, its versions, and for an owner or admin the draft (backend/brand.py view).
export interface BrandBody {
  name?: string | null;
  positioning?: string | null;
  voice?: { trait: string; do?: string | null; dont?: string | null }[] | null;
  tone?: { situation: string; guide: string }[] | null;
  words?: { use?: { word: string; not?: string | null }[] | null; avoid?: { word: string; why?: string | null; level?: string }[] | null } | null;
  naming?: { name: string; rule?: string | null; wrong?: string[] }[] | null;
  visual?: { colors?: { name?: string | null; hex?: string | null }[] | null; fonts?: string[] | null; logo_files?: string[]; imagery?: string | null } | null;
  claims?: { allowed?: { claim: string; proof?: string | null; check?: string; status?: string }[] | null; never?: string[] | null } | null;
  examples?: { text: string; verdict: 'on' | 'off'; why?: string }[] | null;
}
export interface BrandVersion {
  n: number;
  body: BrandBody;
  note?: string | null;
  published_at?: string | null;
  published_by?: string | null;
}
export interface Brand {
  published: BrandVersion | null;
  draft?: { body: BrandBody; revision: number; changed: string[] } | null;
  versions?: VersionRow[];
  may_edit?: boolean;
}
export const brandQuery = queryOptions({
  queryKey: ['brand'],
  queryFn: ({ signal }) => api.get<Brand>('/api/v2/brand', { signal }),
});
export const brandVersionQuery = (n: number) =>
  queryOptions({
    queryKey: ['brand', 'version', n],
    queryFn: ({ signal }) => api.get<BrandVersion>(`/api/v2/brand/versions/${n}`, { signal }),
    staleTime: Infinity,
  });

/** Sections onto the brand draft (null takes one out). `revision` is the draft's as read; a draft changed meanwhile
    is refused (409) and read again. */
export function saveBrandDraft(sections: Partial<Record<keyof BrandBody, unknown>>, revision?: number) {
  return write<Brand>({
    key: brandQuery.queryKey,
    optimistic: (b: Brand | undefined) => b && { ...b, draft: { revision: revision ?? 0, changed: [], ...b.draft, body: { ...(b.draft?.body ?? b.published?.body), ...sections } as BrandBody } },
    send: (idempotencyKey) => api.put<Brand>('/api/v2/brand/draft', { sections, ...(revision != null && { revision }) }, { idempotencyKey }),
    settle: (_b: Brand | undefined, r) => r,
  });
}

/** The draft becomes the next version. */
export function publishBrand(note: string) {
  return write<Brand>({
    key: brandQuery.queryKey,
    optimistic: (b: Brand | undefined) => b,
    send: (idempotencyKey) => api.post<Brand>('/api/v2/brand/publish', { note }, { idempotencyKey }),
    settle: (_b: Brand | undefined, r) => r,
  });
}

// ---------------------------------------------------------------- Goals and KPIs

export type TreeGoal = GoalTree['goals'][number];

export const goalsTreeQuery = queryOptions({
  queryKey: ['goals', 'tree'],
  queryFn: ({ signal }) => operation('GET /api/v2/goals/tree', {}, { signal }),
});

export const goalQuery = (gid: string) =>
  queryOptions({
    queryKey: ['goals', 'detail', gid],
    queryFn: ({ signal }) => operation('GET /api/v2/goals/{gid}', { path: { gid } }, { signal }),
  });

export const kpiQuery = (kid: string) =>
  queryOptions({
    queryKey: ['kpis', 'detail', kid],
    queryFn: ({ signal }) => operation('GET /api/v2/kpis/{kid}', { path: { kid } }, { signal }),
  });

const treeKey = goalsTreeQuery.queryKey;

/** A proposal on a goal or a KPI, as the tree sends it: what its card says, and whether this reader decides it. */
export type Proposal = GoalProposalView;
export interface ProposalCard {
  target_label?: string;
  now_label?: string;
  measure?: { name: string };
  changes?: { label: string; now: string; proposed: string }[];
}

/** The owner's yes or no on a proposal: the card goes once the server has taken it. A yes changes the goal or
    its KPIs, so both are read again. */
export function decideProposal(id: string, decision: 'confirm' | 'reject') {
  return write<{ proposal: Proposal }>({
    key: treeKey,
    wait: true,
    optimistic: (t: GoalTree | undefined) => t && { ...t, proposals: t.proposals.filter((p) => p.id !== id) },
    send: async (idempotencyKey) => {
      const out = await operation('POST /api/v2/proposals/{pid}/decide', { path: { pid: id }, body: { decision } }, { idempotencyKey });
      void queryClient.invalidateQueries({ queryKey: ['kpis'] });
      void queryClient.invalidateQueries({ queryKey: ['goals', 'detail'] });
      return out;
    },
  });
}
const mapGoals = (tree: GoalTree | undefined, f: (g: TreeGoal) => TreeGoal | null): GoalTree | undefined =>
  tree && { ...tree, goals: tree.goals.map(f).filter((g): g is TreeGoal => g !== null) };
const mapKpis = (tree: GoalTree | undefined, f: (k: Kpi) => Kpi | null): GoalTree | undefined =>
  mapGoals(tree, (g) => ({ ...g, kpis: g.kpis.map(f).filter((k): k is Kpi => k !== null) }));

export function createGoal(input: GoalCreate) {
  const id = tmpId();
  const now = new Date().toISOString();
  const shown: TreeGoal = {
    id,
    title: input.title,
    body: input.body ?? '',
    owner_id: input.owner,
    parent_id: input.parent_id ?? null,
    rank: null,
    status: null,
    status_at: null,
    status_by_id: null,
    status_note: '',
    status_source: null,
    created_at: now,
    created_by_id: '',
    updated_at: now,
    kpis: [],
    open_tasks: 0,
  };
  return write<GoalResult>({
    key: treeKey,
    optimistic: (t: GoalTree | undefined) => t && { ...t, goals: [...t.goals, shown] },
    send: (idempotencyKey) => operation('POST /api/v2/goals', { body: input }, { idempotencyKey }),
    settle: (t: GoalTree | undefined, r) => mapGoals(t, (g) => (g.id === id ? { ...g, ...r.goal, kpis: r.goal.kpis } : g)),
    revert: (t: GoalTree | undefined) => mapGoals(t, (g) => (g.id === id ? null : g)),
  });
}

export function updateGoal(gid: string, patch: GoalUpdate) {
  const fields = Object.fromEntries(Object.entries(patch).filter(([, v]) => v != null)) as Partial<Goal>;
  return write<GoalResult>({
    key: [treeKey, goalQuery(gid).queryKey],
    optimistic: (cur: GoalTree | GoalResult | undefined) =>
      cur && ('goals' in cur ? mapGoals(cur, (g) => (g.id === gid ? { ...g, ...fields } : g)) : { goal: { ...cur.goal, ...fields } }),
    send: (idempotencyKey) => operation('POST /api/v2/goals/{gid}', { path: { gid }, body: patch }, { idempotencyKey }),
  });
}

/** Done, or dropped (Archive): either way it leaves the tree. */
export function closeGoal(gid: string, status: 'done' | 'dropped') {
  return write<GoalResult>({
    key: treeKey,
    optimistic: (t: GoalTree | undefined) => mapGoals(t, (g) => (g.id === gid ? null : g)),
    send: (idempotencyKey) => operation('POST /api/v2/goals/{gid}/status', { path: { gid }, body: { status, note: '' } }, { idempotencyKey }),
  });
}

export function addReading(kid: string, value: number, by: string | null) {
  const now = new Date().toISOString();
  const shown: KpiReadingView = { id: tmpId(), value, period_end: now, created_at: now, actor_id: by, definition_version: 0, quality: 'measured' };
  return write<KpiReadingResult>({
    key: [kpiQuery(kid).queryKey, treeKey],
    optimistic: (cur: KpiDetail | GoalTree | undefined) =>
      cur &&
      ('readings' in cur
        ? { ...cur, readings: [shown, ...cur.readings], kpi: { ...cur.kpi, latest: shown } }
        : mapKpis(cur, (k) => (k.id === kid ? { ...k, latest: shown, spark: [...k.spark, value] } : k))),
    send: (idempotencyKey) => operation('POST /api/v2/kpis/{kid}/readings', { path: { kid }, body: { value } }, { idempotencyKey }),
  });
}

export interface KpiFields {
  name: string;
  unit: string;
  direction: 'up' | 'down';
  target: number | null;
  deadline: string | null;
  owner: string | null;
}

export function createKpi(goal: string, f: KpiFields) {
  const id = tmpId();
  const body: KpiCreate = {
    goal_id: goal,
    name: f.name,
    unit: f.unit,
    direction: f.direction,
    kind: f.target == null ? 'none' : 'improve',
    target: f.target,
    deadline: f.deadline,
    owner: f.owner,
  };
  const shown: Kpi = {
    id,
    name: f.name,
    unit: f.unit,
    direction: f.direction,
    cadence: 'weekly',
    auto: false,
    definition_version: 1,
    freshness: 'missing',
    latest: null,
    owner_id: f.owner ?? '',
    readings: 0,
    reason: '',
    spark: [],
    status: 'none',
    link: { goal_id: goal, kind: body.kind ?? 'none', target: f.target, deadline: f.deadline },
  };
  return write<KpiDetail>({
    key: treeKey,
    optimistic: (t: GoalTree | undefined) => mapGoals(t, (g) => (g.id === goal ? { ...g, kpis: [...g.kpis, shown] } : g)),
    send: (idempotencyKey) => operation('POST /api/v2/kpis', { body }, { idempotencyKey }),
    settle: (t: GoalTree | undefined, r) => mapKpis(t, (k) => (k.id === id ? r.kpi : k)),
    revert: (t: GoalTree | undefined) => mapKpis(t, (k) => (k.id === id ? null : k)),
  });
}

export function updateKpi(kid: string, goal: string, f: KpiFields) {
  const update: KpiUpdate = { name: f.name, unit: f.unit, direction: f.direction, owner: f.owner };
  const target: KpiTarget = { kind: f.target == null ? 'none' : 'improve', target: f.target, deadline: f.deadline };
  const link = (k: Kpi): Kpi => ({ ...k, name: f.name, unit: f.unit, direction: f.direction, link: { goal_id: goal, ...k.link, kind: target.kind ?? 'none', target: f.target, deadline: f.deadline } });
  return write<unknown>({
    key: [treeKey, kpiQuery(kid).queryKey],
    optimistic: (cur: GoalTree | KpiDetail | undefined) => cur && ('goals' in cur ? mapKpis(cur, (k) => (k.id === kid ? link(k) : k)) : { ...cur, kpi: link(cur.kpi) }),
    send: async (idempotencyKey) => {
      await operation('POST /api/v2/kpis/{kid}', { path: { kid }, body: update }, { idempotencyKey });
      return operation('POST /api/v2/goals/{gid}/kpis/{kid}', { path: { gid: goal, kid }, body: target }, { idempotencyKey: `${idempotencyKey}:target` });
    },
  });
}

export function archiveKpi(kid: string) {
  return write<KpiDetail>({
    key: treeKey,
    optimistic: (t: GoalTree | undefined) => mapKpis(t, (k) => (k.id === kid ? null : k)),
    send: (idempotencyKey) => operation('POST /api/v2/kpis/{kid}/archive', { path: { kid }, body: {} }, { idempotencyKey }),
  });
}

/** A KPI's place in the KPI tree (GET /api/v2/growth/kpis; not in the schema): what it feeds and its role. */
export type GrowthRole = NonNullable<KpiUpdate['growth_role']>;
export interface PlacedKpi {
  id: string;
  name: string;
  parent_kpi_id: string | null;
  growth_role: GrowthRole | null;
  may_edit?: boolean;
}
export const placedKpisQuery = queryOptions({
  queryKey: ['kpis', 'placed'],
  queryFn: async ({ signal }) => (await api.get<{ kpis?: PlacedKpi[] }>('/api/v2/growth/kpis', { signal })).kpis ?? [],
});

/** What a KPI feeds and its role; one North Star at a time, so naming one moves the role from the old. */
export function placeKpi(kid: string, feeds: string | null, role: GrowthRole | null) {
  const body: KpiUpdate = { parent_kpi_id: feeds, growth_role: role };
  return write<unknown>({
    key: placedKpisQuery.queryKey,
    optimistic: (ks: PlacedKpi[] | undefined) =>
      ks?.map((k) => (k.id === kid ? { ...k, parent_kpi_id: feeds, growth_role: role } : role === 'north_star' && k.growth_role === 'north_star' ? { ...k, growth_role: null } : k)),
    send: (idempotencyKey) => operation('POST /api/v2/kpis/{kid}', { path: { kid }, body }, { idempotencyKey }),
  });
}

export type Checkin = GoalCheckinView;

// ---------------------------------------------------------------- Products

export const productsQuery = queryOptions({
  queryKey: ['products', 'list'],
  queryFn: ({ signal }) => operation('GET /api/v2/products', {}, { signal }),
});

const productsKey = productsQuery.queryKey;
const mapProducts = (l: ProductList | undefined, f: (p: Product) => Product | null): ProductList | undefined =>
  l && { ...l, products: l.products.map(f).filter((p): p is Product => p !== null) };

/** One fact of a product, saved at once ("" clears it). */
export function updateProduct(key: string, patch: ProductUpdate) {
  return write<ProductResult>({
    key: productsKey,
    optimistic: (l: ProductList | undefined) => mapProducts(l, (p) => (p.key === key ? ({ ...p, ...patch } as Product) : p)),
    send: (idempotencyKey) => operation('POST /api/v2/products/{key}', { path: { key }, body: patch }, { idempotencyKey }),
    settle: (l: ProductList | undefined, r) => mapProducts(l, (p) => (p.key === key ? r.product : p)),
  });
}

export function createProduct(name: string) {
  const id = tmpId();
  const shown: Product = { id, key: id, name, kind: null, status: 'planned', tax_kind: null, owner_teammate: null, agreements: [], depends_on: [], repositories: [], risks: [], open_matters: 0 };
  return write<ProductResult>({
    key: productsKey,
    optimistic: (l: ProductList | undefined) => l && { ...l, products: [...l.products, shown] },
    send: (idempotencyKey) => operation('POST /api/v2/products', { body: { name, status: 'planned' } }, { idempotencyKey }),
    settle: (l: ProductList | undefined, r) => mapProducts(l, (p) => (p.id === id ? r.product : p)),
    revert: (l: ProductList | undefined) => mapProducts(l, (p) => (p.id === id ? null : p)),
  });
}

// ---------------------------------------------------------------- Risk

export const risksQuery = queryOptions({
  queryKey: ['risks', 'list'],
  queryFn: ({ signal }) => operation('GET /api/v2/risks', {}, { signal }),
});

/** The most a matters page holds (backend/risk.py LIMIT_MAX), and how many pages a list reads before it leaves the rest. */
const MATTERS = 200;
const MATTER_PAGES = 50;
/** Which matters a list reads: one risk's, the open ones, or every dispute. */
type MatterFilter = { risk: string } | { open: true } | { kind: 'dispute' };

/** A matter list's rows from `offset` on (GET /api/v2/matters, page after page by `next_offset`). */
async function mattersFrom(filter: MatterFilter, offset: number | null, signal: AbortSignal): Promise<MatterRow[]> {
  const rows: MatterRow[] = [];
  for (let read = 0; offset != null && read < MATTER_PAGES; read++) {
    const page = await operation('GET /api/v2/matters', { query: { ...filter, limit: MATTERS, offset } }, { signal });
    rows.push(...page.matters);
    offset = page.next_offset;
  }
  return rows;
}

/** A risk with every one of its matters: the detail's first page, then the rest from the matters list, in its order. */
export const riskQuery = (id: string) =>
  queryOptions({
    queryKey: ['risks', 'detail', id],
    queryFn: async ({ signal }): Promise<RiskDetail> => {
      const d = await operation('GET /api/v2/risks/{risk_id}', { path: { risk_id: id }, query: { limit: MATTERS } }, { signal });
      if (d.next_offset == null) return d;
      return { ...d, matters: [...d.matters, ...(await mattersFrom({ risk: d.risk.id }, d.next_offset, signal))], next_offset: null };
    },
  });

/** Open matters (under live risks), or every dispute (the Disputes tab): every page, so the Open total counts them all. */
export const mattersQuery = (which: 'open' | 'disputes') =>
  queryOptions({
    queryKey: ['risks', 'matters', which],
    queryFn: async ({ signal }): Promise<MatterList> => ({ matters: await mattersFrom(which === 'open' ? { open: true } : { kind: 'dispute' }, 0, signal), next_offset: null }),
  });

export type { MatterRow };

export function updateRisk(id: string, patch: Omit<RiskUpdate, 'version'>, version: number) {
  return write<RiskResult>({
    key: [risksQuery.queryKey, riskQuery(id).queryKey],
    optimistic: (cur: RiskList | RiskDetail | undefined) =>
      cur && ('risks' in cur ? { ...cur, risks: cur.risks.map((r) => (r.id === id ? { ...r, ...patch } : r)) } : { ...cur, risk: { ...cur.risk, ...patch } }),
    send: (idempotencyKey) => operation('POST /api/v2/risks/{risk_id}', { path: { risk_id: id }, body: { ...patch, version } }, { idempotencyKey }),
  });
}

export function createRisk(label: string) {
  return write<RiskResult>({
    key: risksQuery.queryKey,
    optimistic: (l: RiskList | undefined) => l,
    send: (idempotencyKey) => operation('POST /api/v2/risks', { body: { label } }, { idempotencyKey }),
    settle: (l: RiskList | undefined, r) => l && { ...l, risks: [...l.risks, r.risk] },
  });
}

// ---------------------------------------------------------------- tier 2 gaps: what waits on you in Goals, records' lists

/** One item of GET /api/v2/goals/needs-you (backend/goal_routes.py goals_needs_you, goal_asks.py for_person). */
export type GoalNeed = GetGoalsNeedsYouResponse['items'][number];
/** A recovery's option: what it would do, the Strategy Owner's pick marked. */
export interface RecoveryOption {
  label: string;
  pick?: boolean;
  actions?: { text: string; note?: string | null }[];
}

export const goalNeedsQuery = queryOptions({
  queryKey: ['goals', 'needs'],
  queryFn: async ({ signal }) => (await operation('GET /api/v2/goals/needs-you', {}, { signal })).items,
});

/** Yes or no on a suggestion that waits on you (a recovery's chosen `option`): it leaves the list once the server has
    taken it. A yes may change goals, KPIs, the strategy or the brand draft, so those are read again. */
export function decideNeed(proposal: string, decision: 'confirm' | 'reject', option?: number) {
  return write<{ proposal: Proposal }>({
    key: goalNeedsQuery.queryKey,
    wait: true,
    optimistic: (items: GoalNeed[] | undefined) => items?.filter((i) => (i.proposal as { id?: string } | undefined)?.id !== proposal),
    send: async (idempotencyKey) => {
      const out = await operation('POST /api/v2/proposals/{pid}/decide', { path: { pid: proposal }, body: { decision, ...(option != null && { option }) } }, { idempotencyKey });
      for (const root of ['strategy', 'brand', 'kpis']) void queryClient.invalidateQueries({ queryKey: [root] });
      void queryClient.invalidateQueries({ queryKey: treeKey });
      return out;
    },
  });
}

/** The tasks that wait on the person (GET /api/v2/needs-you): a matter among them gets the waits-on-you mark. */
export const waitingTasksQuery = queryOptions({
  queryKey: ['needs', 'tasks'],
  queryFn: async ({ signal }) => {
    try {
      const items = await needsYouItems(signal);
      return items.map((i) => i.task_id ?? i.task?.id).filter((x): x is string => !!x);
    } catch {
      return [];
    }
  },
});

/** A risk's name and page text (the old Edit dialog). */
export function editRisk(id: string, label: string, markdown: string, version: number) {
  return updateRisk(id, { label, markdown }, version);
}

/** A new matter under a risk: a task carrying the risk's tag, then its kind (backend/risk.py: a matter is a task tagged
    with a risk). The risk's page is read again when the server has both. */
export function addMatter(risk: { id: string; key: string }, title: string, kind: Matter['kind']) {
  return write<TaskResult>({
    key: riskQuery(risk.id).queryKey,
    optimistic: (d: RiskDetail | undefined) => d,
    send: async (idempotencyKey) => {
      const made = await operation('POST /api/v2/tasks', { body: { title, labels: [risk.key] } }, { idempotencyKey });
      await operation('POST /api/v2/tasks/{tid}/matter', { path: { tid: made.task.id }, body: { kind } }, { idempotencyKey: `${idempotencyKey}:matter` });
      return made;
    },
  });
}

export type RiskDate = RiskObligation;
/** How a date is marked: met with proof (a link or a file), waived (with why) or missed. */
export type DateMark = { proof: { kind: 'link' | 'file'; ref: string } } | { outcome: 'waived' | 'missed'; note?: string };

/** One occurrence of a date marked (POST /api/v2/rule-due/{id}/satisfied), shown at once on the risk's page. */
export function markDate(risk: string, due: string, on: string, mark: DateMark) {
  const state = 'proof' in mark ? 'met' : mark.outcome;
  return write<unknown>({
    key: riskQuery(risk).queryKey,
    optimistic: (d: RiskDetail | undefined) =>
      d && { ...d, obligations: d.obligations.map((o) => (o.id === due && o.due_on === on ? { ...o, state, mark: o.mark ?? ({ outcome: state, proof: null, note: '', satisfied_at: new Date().toISOString(), satisfied_by: '' } as unknown as RiskDate['mark']) } : o)) },
    send: (idempotencyKey) => operation('POST /api/v2/rule-due/{due_id}/satisfied', { path: { due_id: due }, body: { due_on: on, ...mark } }, { idempotencyKey }),
  });
}

/** Files the person may read, by title: the proof for a date. */
export const fileSearchQuery = (text: string) =>
  queryOptions({
    queryKey: ['risks', 'file-search', text],
    queryFn: async ({ signal }) => (await operation('GET /api/v2/files/search', { query: { q: text, limit: 6 } }, { signal })).results.map((r) => ({ id: r.id, title: r.title })),
    enabled: !!text.trim(),
    staleTime: 30_000,
  });

/** One matter's dates: its risk's dates that belong to its task (GET /api/v2/risk/obligations). */
export const matterDatesQuery = (risk: string) =>
  queryOptions({
    queryKey: ['risks', 'dates', risk],
    queryFn: async ({ signal }) => (await operation('GET /api/v2/risk/obligations', { query: { risk } }, { signal })).obligations,
  });

/** The files on a matter's task. */
export const matterFilesQuery = (task: string) =>
  queryOptions({
    queryKey: ['risks', 'files', task],
    queryFn: async ({ signal }) => (await operation('GET /api/v2/tasks/{tid}/files', { path: { tid: task } }, { signal })).files.filter((f) => !f.archived),
  });

/** A file from the person's disk onto the matter's task (POST /api/v2/tasks/{tid}/files). */
export function addMatterFile(task: string, file: File) {
  const fd = new FormData();
  fd.append('file', file, file.name);
  return write<TaskFileResult>({
    key: matterFilesQuery(task).queryKey,
    optimistic: (fs: TaskFileView[] | undefined) => fs,
    send: (idempotencyKey) => operation('POST /api/v2/tasks/{tid}/files', { path: { tid: task }, body: fd }, { idempotencyKey }),
  });
}

/** The team's repositories, for a product's Code (null when they cannot be read: a name is typed instead). */
export const repositoriesQuery = queryOptions({
  queryKey: ['products', 'repositories'],
  queryFn: async ({ signal }) => {
    try {
      return (await operation('GET /api/v2/repositories', {}, { signal })).repositories.map((r) => r.full_name);
    } catch {
      return null;
    }
  },
});

export type ProductListField = 'agreements' | 'repositories' | 'depends_on';
/** The values a list holds as the server takes them: a repository's name, an agreement's or a vendor's id. */
export const listValues = (p: Product, field: ProductListField): string[] => (field === 'repositories' ? [...p.repositories] : p[field].map((x) => x.id));

/** A product's Agreement, Code or Depends on, the whole set sent (one added by name, made if new; one removed). */
export function setProductList(key: string, field: ProductListField, values: string[]) {
  const shown = (p: Product): Product => {
    if (field === 'repositories') return { ...p, repositories: values };
    const have = p[field];
    return { ...p, [field]: values.map((v) => have.find((x) => x.id === v) ?? { id: v, name: v, link_id: tmpId() }) };
  };
  return write<ProductResult>({
    key: productsKey,
    optimistic: (l: ProductList | undefined) => mapProducts(l, (p) => (p.key === key ? shown(p) : p)),
    send: (idempotencyKey) => operation('POST /api/v2/products/{key}', { path: { key }, body: { [field]: values } }, { idempotencyKey }),
    settle: (l: ProductList | undefined, r) => mapProducts(l, (p) => (p.key === key ? r.product : p)),
  });
}

// Brand: the suggested changes to the book that wait on an editor, and checking copy against the published book.
export interface BrandProposal {
  id: string;
  kind: string;
  reason?: string;
  proposed_by: string;
  proposed_at: string;
  may_decide?: boolean;
  payload?: { sections?: Record<string, unknown> };
  card?: { title?: string };
}
export const brandProposalsQuery = queryOptions({
  queryKey: ['brand', 'proposals'],
  queryFn: async ({ signal }) => (await operation('GET /api/v2/proposals', {}, { signal })).proposals?.filter((p) => p.kind === 'brand_draft' && p.may_decide !== false) ?? [],
});

/** Add a suggested change to the draft, or decline it; the draft is read again. */
export function decideBrandProposal(id: string, decision: 'confirm' | 'reject') {
  return write<unknown>({
    key: brandProposalsQuery.queryKey,
    wait: true,
    optimistic: (ps: BrandProposal[] | undefined) => ps?.filter((p) => p.id !== id),
    send: async (idempotencyKey) => {
      const out = await operation('POST /api/v2/proposals/{pid}/decide', { path: { pid: id }, body: { decision } }, { idempotencyKey });
      void queryClient.invalidateQueries({ queryKey: brandQuery.queryKey, exact: true });
      return out;
    },
  });
}

// ---------------------------------------------------------------- a matter's own facts, edited in place

/** The facts a change sets (null clears one), as POST /api/v2/tasks/{tid}/matter takes them. */
export type MatterFacts = Pick<MatterWrite, 'kind' | 'side' | 'party_entity_id' | 'amount' | 'currency' | 'claim' | 'forum' | 'product_id' | 'starts_at' | 'due_at' | 'dates_label'>;

/** Contacts a matter's party may be: people, then organizations, by name (GET /api/v2/entities/find/{type}). */
export const partySearchQuery = (text: string) =>
  queryOptions({
    queryKey: ['risks', 'party-search', text],
    queryFn: async ({ signal }) => {
      const one = (type: string) =>
        api
          .get<{ rows?: { id: string; name: string }[] }>(`/api/v2/entities/find/${type}?name=${enc(text)}&limit=5`, { signal })
          .then((r) => r.rows ?? [])
          .catch(() => []);
      return [...(await one('person')), ...(await one('organization'))];
    },
    enabled: !!text.trim(),
    staleTime: 30_000,
  });

/** A change to one matter, in every list that shows it (the open list, Disputes, its risk's page, a product's matters). */
function eachMatter(task: string, cur: unknown, m: (x: Matter | null) => Matter | null): unknown {
  const row = (r: MatterRow): MatterRow => (r.task.id === task ? { ...r, matter: m(r.matter) } : r);
  if (Array.isArray(cur)) return (cur as MatterRow[]).map((r) => (r && typeof r === 'object' && 'task' in r ? row(r) : r));
  if (cur && typeof cur === 'object' && Array.isArray((cur as { matters?: unknown }).matters)) return { ...cur, matters: (cur as { matters: MatterRow[] }).matters.map(row) };
  return cur;
}

/** The risk keys a matter shows under. */
function matterKeys() {
  const found = queryClient
    .getQueryCache()
    .findAll({ queryKey: ['risks'] })
    .map((q) => q.queryKey)
    .filter((k) => k[1] === 'matters' || k[1] === 'detail');
  return found.length ? found : [['risks', 'matters', 'open']];
}

/** One matter's facts, shown at once wherever the matter is listed and taken back if refused. `names` carries the
    party's or product's name for the first paint. */
export function setMatter(task: string, facts: MatterFacts, version: number | undefined, names: { party?: string; product?: string } = {}) {
  const patch = (m: Matter | null): Matter | null => {
    if (!m) return m;
    const next = { ...m, ...facts } as Matter;
    if ('party_entity_id' in facts) next.party = facts.party_entity_id ? { id: facts.party_entity_id, name: names.party ?? m.party?.name ?? '' } : null;
    if ('product_id' in facts) next.product = facts.product_id ? { id: facts.product_id, name: names.product ?? m.product?.name ?? '' } : null;
    return next;
  };
  return write<MatterResult>({
    key: matterKeys(),
    optimistic: (cur: unknown) => eachMatter(task, cur, patch),
    send: (idempotencyKey) => operation('POST /api/v2/tasks/{tid}/matter', { path: { tid: task }, body: { ...facts, ...(version != null && { version }) } }, { idempotencyKey }),
    settle: (cur: unknown, r) => (r.matter ? eachMatter(task, cur, () => r.matter) : cur),
  });
}

// ---------------------------------------------------------------- a matter's key dates

/** What a key date write sets (null clears a date), as POST /api/v2/tasks/{tid}/matter/dates[/{id}] takes it. */
export type MatterDateFacts = Pick<MatterDateWrite, 'label' | 'starts_at' | 'due_at' | 'done'>;

/** When a date is due or may start, as an instant: a time as itself, a day from its start (or its end, for a due by). */
export function dateInstant(value: string, end = false): number {
  if (/^\d{4}-\d{2}-\d{2}$/.test(value)) {
    const [y, m, d] = value.split('-').map(Number) as [number, number, number];
    return end ? new Date(y, m - 1, d + 1).getTime() - 1 : new Date(y, m - 1, d).getTime();
  }
  return new Date(value).getTime();
}

/** By date, as the server orders them: due by, else not before. */
const byDate = (a: MatterDate, b: MatterDate) => dateInstant(a.due_at || a.starts_at || '') - dateInstant(b.due_at || b.starts_at || '');

const settleDate = (task: string) => (cur: unknown, r: MatterDateResult) => {
  // An email held for the matter's not before says its day: every open preview and state of a send of this case is
  // read again, by the send's own task, wherever it is open (a "Send:" task's page too).
  void queryClient.invalidateQueries({
    predicate: (q) => {
      const data = q.state.data as { task_id?: string | null; send?: { task_id?: string | null } } | undefined;
      return (data?.send?.task_id ?? data?.task_id) === task && (q.queryKey[0] === 'email-send-state' || q.queryKey[3] === 'email');
    },
  });
  return r.matter ? eachMatter(task, cur, () => r.matter) : cur;
};

/** A key date added to a matter, shown at once by date. */
export function addMatterDate(task: string, facts: MatterDateFacts) {
  const now = new Date().toISOString();
  const made: MatterDate = {
    id: tmpId(),
    label: facts.label?.trim() ?? '',
    starts_at: facts.starts_at ?? null,
    due_at: facts.due_at ?? null,
    done_at: facts.done ? now : null,
    primary: false,
    created_by_id: '',
    created_at: now,
    updated_by_id: '',
    updated_at: now,
  };
  return write<MatterDateResult>({
    key: matterKeys(),
    optimistic: (cur: unknown) => eachMatter(task, cur, (m) => (m ? { ...m, dates: [...(m.dates ?? []), { ...made, primary: !m.dates?.length }].sort(byDate) } : m)),
    send: (idempotencyKey) => operation('POST /api/v2/tasks/{tid}/matter/dates', { path: { tid: task }, body: facts }, { idempotencyKey }),
    settle: settleDate(task),
  });
}

/** A key date changed, or marked done (it leaves the calendar) or open again. */
export function changeMatterDate(task: string, date: string, facts: MatterDateFacts) {
  const { done, ...rest } = facts;
  const patch = (d: MatterDate): MatterDate => ({ ...d, ...rest, ...(done !== undefined && done !== null && { done_at: done ? (d.done_at ?? new Date().toISOString()) : null }) }) as MatterDate;
  return write<MatterDateResult>({
    key: matterKeys(),
    optimistic: (cur: unknown) => eachMatter(task, cur, (m) => (m ? { ...m, dates: (m.dates ?? []).map((d) => (d.id === date ? patch(d) : d)).sort(byDate) } : m)),
    send: (idempotencyKey) => operation('POST /api/v2/tasks/{tid}/matter/dates/{date_id}', { path: { tid: task, date_id: date }, body: facts }, { idempotencyKey }),
    settle: settleDate(task),
  });
}

/** A key date taken off its matter, once the server has. */
export function removeMatterDate(task: string, date: string) {
  return write<MatterDateResult>({
    key: matterKeys(),
    optimistic: (cur: unknown) => eachMatter(task, cur, (m) => (m ? { ...m, dates: (m.dates ?? []).filter((d) => d.id !== date) } : m)),
    send: (idempotencyKey) => operation('DELETE /api/v2/tasks/{tid}/matter/dates/{date_id}', { path: { tid: task, date_id: date } }, { idempotencyKey }),
    settle: settleDate(task),
    wait: true,
  });
}

/** Rules › Links: each way an agent's writes leave the company, its mode and its last 30 days of checked writes
    (GET /api/v2/rule-links, backend/rule_links.py; owner and Admins). A Not covered path is unmeasured. */
export interface RuleLink {
  id: string;
  name: string;
  mode: 'enforced' | 'informed' | 'not_covered';
  counts: { passed: number; refused: number; held: number; unchecked: number } | null;
}
export const ruleLinksQuery = queryOptions({
  queryKey: ['rules', 'links'],
  queryFn: async ({ signal }) => (await operation('GET /api/v2/rule-links', {}, { signal })).links,
});
