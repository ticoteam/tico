import { infiniteQueryOptions, queryOptions } from '@tanstack/react-query';
import { useEffect } from 'react';
import { api, operation, saved } from '@/api/client';
import type {
  Automation,
  AutomationHeld,
  AutomationOverviewRuns,
  AutomationTemplate,
  MaintenanceRunStarted,
  MaintenanceStepChange,
  MaintenanceUpdate,
  RuleDueSaved,
  StagePreviewAnswer,
  StageRuleFields as StageRuleBody,
} from '@/api/schema';
import type { RuleBreak } from '@/conversation';
import type { RuleActionFilter, RuleScope } from './addresses';
import type { Dest } from './board';
import { agentWords } from './words';
import { pageOwnersQuery, QUIET_STALE_MS, queryClient, quietRoot, write } from '@/data';
import type {
  DocFile,
  DocRead,
  DueDate,
  DueDetail,
  Heartbeat,
  Hook,
  JobPreset,
  Maintenance,
  MaintenanceRun,
  Match,
  OrgRule,
  Reach,
  ReachValues,
  Routine,
  RuleGroups,
  RuleHistory,
  Repeats,
  RuleHold,
  RuleSource,
  Run,
  Scope,
  ShownOnce,
  StageRule,
  Step,
  SystemJob,
  Trigger,
  Version,
  WatchSource,
} from './types';

/* Routines, Rules and Listening. No live topic carries automations, rules, triggers or listening (backend/events.py
   TOPICS), so each root is read again after the person's own writes, on reconnect and on open when older than 60 s.
   Company also reads Listening's stats under `listening`; this feature keeps to its own sub-keys there. */

for (const root of ['routines', 'rules', 'listening']) quietRoot(root);

/** Reads routines and watches again just after `r`'s end time, so a page left open stops showing it On. */
export function useEndRefresh(r: Pick<Routine, 'ends_at' | 'ended'> | undefined) {
  const at = r?.ends_at && !r.ended ? r.ends_at : null;
  useEffect(() => {
    const wait = at ? Date.parse(at) - Date.now() + 1000 : NaN;
    if (!(wait > 0 && wait < 2 ** 31)) return; // setTimeout fires at once past 2^31 ms
    const timer = setTimeout(() => {
      for (const root of ['routines', 'listening']) void queryClient.invalidateQueries({ queryKey: [root] });
    }, wait);
    return () => clearTimeout(timer);
  }, [at]);
}

const enc = encodeURIComponent;
const quiet = { staleTime: QUIET_STALE_MS } as const;
const tmpId = () => `tmp:${Math.random().toString(36).slice(2, 10)}`;
const now = () => new Date().toISOString();
/* The contract declares an automation's trigger and steps as open objects (backend/api_schemas); this page reads them
   as its own Trigger and Step, so an answer is read as a Routine at this one boundary. */
const routine = (a: Automation | AutomationHeld): Routine => {
  const r = a as Routine;
  return r.builtin && r.name ? { ...r, name: agentWords(r.name) } : r;
};

// ---------------------------------------------------------------- routines

/** Every routine a person sees on Routines: not Tico's own jobs (kind 'system') and not listening watches. */
export const routinesQuery = queryOptions({
  queryKey: ['routines', 'list'],
  queryFn: async ({ signal }) => {
    const { automations } = await operation('GET /api/v2/automations', { query: { limit: 500 } }, { signal });
    return automations.map(routine).filter((a) => a.kind !== 'system' && a.trigger?.type !== 'listening');
  },
});

export const routineQuery = (id: string) =>
  queryOptions({
    queryKey: ['routines', 'one', id],
    queryFn: async ({ signal }): Promise<Routine> => routine(await operation('GET /api/v2/automations/{aid}', { path: { aid: id } }, { signal })),
  });

export const runsQuery = (id: string) =>
  queryOptions({
    queryKey: ['routines', 'runs', id],
    queryFn: async ({ signal }) => (await operation('GET /api/v2/automations/{aid}/runs', { path: { aid: id }, query: { limit: 20 } }, { signal })).runs as Run[],
  });

/** What a new routine or an edit sends: the old app's one-step routine, an agent taking a turn on the instruction. */
export interface RoutineFields {
  name: string;
  /** `bot:<id>`: the agent that runs it. */
  agent: string;
  trigger: Trigger;
  instruction: string;
}

const brief = (f: RoutineFields): Step[] => [{ id: 'brief', type: 'bot_turn', bot: f.agent, prompt: f.instruction }];

const mapList = (list: Routine[] | undefined, id: string, f: (r: Routine) => Routine | null) =>
  list?.flatMap((r) => {
    if (r.id !== id) return [r];
    const next = f(r);
    return next ? [next] : [];
  });

export function createRoutine(f: RoutineFields) {
  const id = tmpId();
  const shown: Routine = {
    id,
    name: f.name,
    owner_id: f.agent,
    enabled: true,
    can_edit: true,
    trigger: f.trigger,
    steps: brief(f),
    last_run: null,
    updated_at: now(),
  };
  return write<Routine>({
    key: routinesQuery.queryKey,
    optimistic: (list: Routine[] | undefined) => list && [...list, shown],
    send: (idempotencyKey) =>
      operation('POST /api/v2/automations', { body: { name: f.name, owner: f.agent, trigger: f.trigger, steps: brief(f), enabled: true } }, { idempotencyKey }).then(routine),
    settle: (list: Routine[] | undefined, made) => mapList(list, id, () => made),
    revert: (list: Routine[] | undefined) => mapList(list, id, () => null),
  });
}

/** Its steps with the agent's turn changed in place: every other step (a filter, an action, a second turn) is kept as
   it is. A routine with no agent turn gets one only when an instruction was written. */
export function stepsWith(was: Step[] | undefined, f: RoutineFields): Step[] {
  const list = was ?? [];
  const at = list.findIndex((x) => x.type === 'bot_turn');
  if (at < 0) return !list.length || f.instruction ? [...list, ...brief(f)] : list;
  return list.map((x, i) => (i === at ? { ...x, bot: f.agent, prompt: f.instruction } : x));
}

/** Name, agent, trigger and instruction; `was` is its steps as loaded, so the steps the editor does not draw stay. */
export function updateRoutine(id: string, f: RoutineFields, was?: Step[]) {
  const steps = stepsWith(was, f);
  const patch = { name: f.name, owner: f.agent, trigger: f.trigger, steps };
  const change = (r: Routine): Routine => ({ ...r, name: f.name, owner_id: f.agent, trigger: f.trigger, steps });
  return write<Routine>({
    key: [routinesQuery.queryKey, routineQuery(id).queryKey],
    optimistic: (cur: Routine[] | Routine | undefined) => (Array.isArray(cur) ? mapList(cur, id, change) : cur && change(cur)),
    send: (idempotencyKey) => operation('PATCH /api/v2/automations/{aid}', { path: { aid: id }, body: patch }, { idempotencyKey }).then(routine),
  });
}

/** On or off. Off is the person's pause; `paused` stays the server's own (the guard turned it off). */
export function setRoutineOn(id: string, on: boolean, key: readonly unknown[] = routinesQuery.queryKey, one: readonly unknown[] = routineQuery(id).queryKey) {
  const change = (r: Routine): Routine => ({ ...r, enabled: on, ...(on ? { paused: false } : {}) });
  return write<Routine>({
    key: [key as unknown[], one as unknown[]],
    optimistic: (cur: Routine[] | Routine | undefined) => (Array.isArray(cur) ? mapList(cur, id, change) : cur && change(cur)),
    send: (idempotencyKey) => operation('PATCH /api/v2/automations/{aid}', { path: { aid: id }, body: { enabled: on } }, { idempotencyKey }).then(routine),
  });
}

/** Its spend limit: dollars each 30 minutes, or null for the agent's own limit (PATCH spend_cap). */
export function setRoutineLimit(id: string, per30m: number | null) {
  const cap = per30m === null ? null : { per_30m: Math.round(per30m * 100) / 100 };
  const change = (r: Routine): Routine => ({ ...r, spend_cap: cap });
  return write<Routine>({
    key: [routinesQuery.queryKey, routineQuery(id).queryKey],
    optimistic: (cur: Routine[] | Routine | undefined) => (Array.isArray(cur) ? mapList(cur, id, change) : cur && change(cur)),
    send: (idempotencyKey) => operation('PATCH /api/v2/automations/{aid}', { path: { aid: id }, body: { spend_cap: cap } }, { idempotencyKey }).then(routine),
  });
}

/** When it stops starting new runs: an ISO time, or null for never (PATCH ends_at). A later one restarts an ended one. */
export function setRoutineEnd(id: string, endsAt: string | null) {
  const change = (r: Routine): Routine => ({ ...r, ends_at: endsAt ?? undefined, ended: false });
  return write<Routine>({
    key: [routinesQuery.queryKey, routineQuery(id).queryKey],
    optimistic: (cur: Routine[] | Routine | undefined) => (Array.isArray(cur) ? mapList(cur, id, change) : cur && change(cur)),
    send: (idempotencyKey) => operation('PATCH /api/v2/automations/{aid}', { path: { aid: id }, body: { ends_at: endsAt } }, { idempotencyKey }).then(routine),
  });
}

/** End the run guard's hold: `release` queues its held runs, oldest first; `drop` skips them. */
export function endHold(id: string, action: 'release' | 'drop') {
  const change = (r: Routine): Routine => ({ ...r, hold: undefined });
  return write<Routine>({
    key: [routinesQuery.queryKey, routineQuery(id).queryKey],
    optimistic: (cur: Routine[] | Routine | undefined) => (Array.isArray(cur) ? mapList(cur, id, change) : cur && change(cur)),
    send: (idempotencyKey) => operation('POST /api/v2/automations/{aid}/held', { path: { aid: id }, body: { action } }, { idempotencyKey }).then(routine),
  });
}

/** Run it now; `input` stands in for the trigger's output (a test run). A sample its filters drop makes no run. */
export function runRoutine(id: string, input?: Record<string, unknown>) {
  const shown: Run = { id: tmpId(), automation_id: id, status: 'queued', started_at: now(), steps: null, version: 0 };
  return write<{ run: Run | null; dropped?: boolean }>({
    key: runsQuery(id).queryKey,
    optimistic: (runs: Run[] | undefined) => [shown, ...(runs ?? [])],
    send: (idempotencyKey) =>
      operation('POST /api/v2/automations/{aid}/run', { path: { aid: id }, body: input ? { input } : {} }, { idempotencyKey }),
    settle: (runs: Run[] | undefined, r) => runs?.flatMap((x) => (x.id !== shown.id ? [x] : r.run ? [r.run] : [])),
    revert: (runs: Run[] | undefined) => runs?.filter((x) => x.id !== shown.id),
  });
}

/** Its versions, newest first; an agent's proposal is a `pending` one. */
export const versionsQuery = (id: string) =>
  queryOptions({
    queryKey: ['routines', 'versions', id],
    queryFn: async ({ signal }) => {
      const r = await operation('GET /api/v2/automations/{aid}/versions', { path: { aid: id } }, { signal });
      return [...(r.versions ?? [])].sort((a, b) => b.n - a.n);
    },
  });

/** Restore a version as a new one, or turn a proposal on (it keeps its number). */
export function restoreVersion(id: string, n: number) {
  return write<Routine>({
    key: [versionsQuery(id).queryKey, routinesQuery.queryKey, routineQuery(id).queryKey],
    optimistic: (cur: unknown) => cur,
    send: (idempotencyKey) => operation('POST /api/v2/automations/{aid}/versions/{n}/restore', { path: { aid: id, n }, body: {} }, { idempotencyKey }).then(routine),
    // a version has no id, so only the routine's own row takes the answer
    settle: (cur: (Version | Routine)[] | Routine | undefined, made) =>
      Array.isArray(cur) ? cur.map((x) => ('id' in x && x.id === id ? made : x)) : cur && made,
  });
}

/** Set an agent's proposal aside. */
export function discardVersion(id: string, n: number) {
  return write<unknown>({
    key: versionsQuery(id).queryKey,
    wait: true,
    optimistic: (list: Version[] | undefined) => list?.filter((v) => v.n !== n),
    send: (idempotencyKey) => operation('DELETE /api/v2/automations/{aid}/versions/{n}', { path: { aid: id, n } }, { idempotencyKey }),
  });
}

export function removeRoutine(id: string, key: readonly unknown[] = routinesQuery.queryKey) {
  return write<unknown>({
    key: key as unknown[],
    optimistic: (list: Routine[] | undefined) => mapList(list, id, () => null),
    send: (idempotencyKey) => operation('DELETE /api/v2/automations/{aid}', { path: { aid: id } }, { idempotencyKey }),
  });
}

/** Its steps and destinations as one new version (the board, a template applied). */
export function setFlow(id: string, flow: { steps: Step[]; destinations: Dest[] }, summary?: string) {
  const change = (r: Routine): Routine => ({ ...r, steps: flow.steps, destinations: flow.destinations });
  return write<Routine>({
    key: [routinesQuery.queryKey, routineQuery(id).queryKey],
    optimistic: (cur: Routine[] | Routine | undefined) => (Array.isArray(cur) ? mapList(cur, id, change) : cur && change(cur)),
    send: (idempotencyKey) => operation('PATCH /api/v2/automations/{aid}', { path: { aid: id }, body: { ...flow, ...(summary ? { summary } : {}) } }, { idempotencyKey }).then(routine),
    settle: (cur: Routine[] | Routine | undefined, made) => (Array.isArray(cur) ? mapList(cur, id, () => made) : cur && made),
  });
}

// ---------------------------------------------------------------- every run, across routines

export const RUN_RANGES = ['5m', '1h', '24h', '7d'] as const;
export type RunRange = (typeof RUN_RANGES)[number];
export const RUN_STATUSES = ['failed', 'waiting', 'running', 'done'] as const;
export type RunStatus = (typeof RUN_STATUSES)[number];
export type AnyRun = AutomationOverviewRuns['runs'][number];

/** The team's repositories, for an Only if's pull request picker. */
export const reposQuery = queryOptions({
  queryKey: ['routines', 'repos'] as const,
  queryFn: ({ signal }) => operation('GET /api/v2/repositories', {}, { signal }),
});

/** Runs across every routine the person may see, newest first, fifty a page; `next` is the next page's `before`. */
export const allRunsQuery = (range: RunRange, status?: RunStatus) =>
  infiniteQueryOptions({
    queryKey: ['routines', 'all-runs', range, status ?? ''],
    queryFn: ({ signal, pageParam }) => {
      const query = { range, limit: 50, ...(status ? { status } : {}), ...(pageParam ? { before: pageParam } : {}) };
      return operation('GET /api/v2/automations/runs', { query }, { signal });
    },
    initialPageParam: '',
    getNextPageParam: (last) => last.next || undefined,
  });

// ---------------------------------------------------------------- inbox templates

export const templatesQuery = queryOptions({
  queryKey: ['routines', 'templates'],
  queryFn: async ({ signal }) => (await operation('GET /api/v2/automations/templates', {}, { signal })).templates,
});

/** A template filled in for an owner (`person:`, `bot:` or `group:<id>`) and an inbox: the flow the server would save.
   Nothing is saved; the server refuses an owner the person may not make a routine for, or one that can't hear it. */
export const fillTemplate = (tid: string, owner: string, inbox: string, signal?: AbortSignal) =>
  operation('GET /api/v2/automations/templates/{tid}', { path: { tid }, query: { owner, inbox } }, { signal });

export const filledQuery = (tid: string, owner: string, inbox: string) =>
  queryOptions({
    queryKey: ['routines', 'template', tid, owner, inbox],
    queryFn: ({ signal }) => fillTemplate(tid, owner, inbox, signal),
    staleTime: 0,
    gcTime: 0,
  });

/** A new inbox routine from a filled template, on or off. */
export function createInbox(f: AutomationTemplate, on: boolean) {
  return write<Routine>({
    key: routinesQuery.queryKey,
    optimistic: (list: Routine[] | undefined) => list,
    send: (idempotencyKey) =>
      operation(
        'POST /api/v2/automations',
        {
          body: {
            name: f.name,
            owner: f.owner,
            enabled: on,
            builtin: false,
            trigger: f.trigger,
            steps: f.steps,
            destinations: f.destinations,
            ...(f.sweep ? { sweep: f.sweep } : {}),
          },
        },
        { idempotencyKey },
      ).then(routine),
    settle: (list: Routine[] | undefined, made) => list && [...list.filter((r) => r.id !== made.id), made],
  });
}

// ---------------------------------------------------------------- built in: Maintenance, Heartbeat, System jobs

export const maintenanceQuery = queryOptions({
  queryKey: ['routines', 'maintenance'],
  queryFn: ({ signal }): Promise<Maintenance> => operation('GET /api/v2/maintenance', {}, { signal }),
});
export const maintenanceRunsQuery = queryOptions({
  queryKey: ['routines', 'maintenance', 'runs'],
  queryFn: async ({ signal }) => (await operation('GET /api/v2/maintenance/runs', { query: { limit: 10 } }, { signal })).runs as MaintenanceRun[],
});
export const heartbeatQuery = queryOptions({
  queryKey: ['routines', 'heartbeat'],
  queryFn: ({ signal }): Promise<Heartbeat> => operation('GET /api/v2/heartbeat', { query: { limit: 10 } }, { signal }),
});
export const systemJobsQuery = queryOptions({
  queryKey: ['routines', 'system'],
  queryFn: async ({ signal }) => (await operation('GET /api/v2/system-routines', {}, { signal })).jobs as SystemJob[],
});

export type MaintenanceChange = { schedule?: NonNullable<MaintenanceUpdate['schedule']>; paused?: boolean; step?: { key: string; enabled: boolean } };

export function setMaintenance(c: MaintenanceChange) {
  // the server refuses a step key it does not know (422), as before
  const body = { schedule: c.schedule, paused: c.paused, steps: c.step ? [c.step as MaintenanceStepChange] : undefined };
  return write<Maintenance>({
    key: maintenanceQuery.queryKey,
    optimistic: (m: Maintenance | undefined) =>
      m && {
        ...m,
        settings: { ...m.settings, ...(c.schedule ? { schedule: c.schedule } : {}), ...(c.paused !== undefined ? { paused: c.paused } : {}) },
        steps: c.step ? m.steps.map((s) => (s.key === c.step?.key ? { ...s, enabled: c.step.enabled } : s)) : m.steps,
      },
    send: (idempotencyKey) => operation('PATCH /api/v2/maintenance', { body }, { idempotencyKey }),
  });
}

export function runMaintenance() {
  return write<MaintenanceRunStarted>({
    key: maintenanceRunsQuery.queryKey,
    optimistic: (runs: MaintenanceRun[] | undefined) => [{ id: tmpId(), started_at: now(), finished_at: null, ok: null }, ...(runs ?? [])],
    send: (idempotencyKey) => operation('POST /api/v2/maintenance/run', { body: {} }, { idempotencyKey }),
  });
}

export function setHeartbeat(interval_s: number) {
  return write<Heartbeat>({
    key: heartbeatQuery.queryKey,
    optimistic: (h: Heartbeat | undefined) => h && { ...h, interval_s },
    send: (idempotencyKey) => operation('PUT /api/v2/heartbeat', { body: { interval_s } }, { idempotencyKey }),
  });
}

/** A system job's switch; a Heartbeat step with its own switch saves through the same call. */
export function setJob(key: string, on: boolean) {
  return write<unknown>({
    key: [systemJobsQuery.queryKey, heartbeatQuery.queryKey],
    optimistic: (cur: SystemJob[] | Heartbeat | undefined) =>
      Array.isArray(cur) ? cur.map((j) => (j.key === key ? { ...j, on } : j)) : cur && { ...cur, steps: cur.steps.map((s) => (s.key === key ? { ...s, on } : s)) },
    send: (idempotencyKey) => operation('PUT /api/v2/system-routines/{key}', { path: { key }, body: { on } }, { idempotencyKey }),
  });
}

/** Pick a job's schedule preset or its daily time (PUT /system-routines/{key} {preset, at}); the answer is its row. */
export function setJobSchedule(key: string, c: { preset?: JobPreset; at?: string }) {
  return write<{ job: Partial<SystemJob> & { key: string } }>({
    key: systemJobsQuery.queryKey,
    optimistic: (cur: SystemJob[] | undefined) => cur?.map((j) => (j.key === key ? { ...j, ...c } : j)),
    send: (idempotencyKey) => operation('PUT /api/v2/system-routines/{key}', { path: { key }, body: c }, { idempotencyKey }),
    settle: (cur: SystemJob[] | undefined, r) => cur?.map((j) => (j.key === key && r?.job?.key === key ? { ...j, ...r.job } : j)),
  });
}

/** Run one of Tico's own jobs once, now; its row is read again for the result. */
export async function runJob(key: string): Promise<void> {
  await operation('POST /api/v2/system-routines/{key}/run', { path: { key }, body: {} });
  void queryClient.invalidateQueries({ queryKey: systemJobsQuery.queryKey });
}

// ---------------------------------------------------------------- incoming webhooks

export const hooksQuery = queryOptions({
  queryKey: ['routines', 'hooks'],
  queryFn: async ({ signal }) => (await operation('GET /api/v2/triggers', {}, { signal })).triggers as Hook[],
});

export const deliveriesQuery = (id: string) =>
  queryOptions({
    queryKey: ['routines', 'hooks', id, 'deliveries'],
    queryFn: async ({ signal }) => {
      return (await operation('GET /api/v2/triggers/{trigger_id}/deliveries', { path: { trigger_id: id } }, { signal })).deliveries;
    },
  });

/** One kept call's headers and body. Read when opened, and not kept after. */
export const payloadQuery = (hook: string, delivery: string) =>
  queryOptions({
    queryKey: ['routines', 'hooks', hook, 'payload', delivery],
    queryFn: async ({ signal }) => (await operation('GET /api/v2/triggers/{trigger_id}/deliveries/{delivery}', { path: { trigger_id: hook, delivery } }, { signal })).delivery,
    staleTime: 0,
    gcTime: 0,
  });

/* The full address of a webhook, secret included, is given once: at creation and on a new secret. It goes back to
   the caller only (the panel's state): never the cache, a toast, a log or the address bar. */
export async function createHook(name: string): Promise<{ id: string; url: string }> {
  const id = tmpId();
  const shown: Hook = { id, name, url: '', received_24h: 0, automations: [] };
  const r = await write<{ trigger: ShownOnce }>({
    key: hooksQuery.queryKey,
    optimistic: (list: Hook[] | undefined) => list && [...list, shown],
    send: (idempotencyKey) => operation('POST /api/v2/triggers', { body: { name } }, { idempotencyKey }) as Promise<{ trigger: ShownOnce }>,
    settle: (list: Hook[] | undefined, made) => list?.map((h) => (h.id === id ? { ...h, id: made.trigger.id, url: stripSecret(made.trigger.url) } : h)),
    revert: (list: Hook[] | undefined) => list?.filter((h) => h.id !== id),
  });
  return { id: r.trigger.id, url: r.trigger.url };
}

export async function rotateHook(id: string): Promise<string> {
  return ((await operation('POST /api/v2/triggers/{trigger_id}/rotate', { path: { trigger_id: id }, body: {} })).trigger as ShownOnce).url;
}

export function removeHook(id: string) {
  return write<unknown>({
    key: hooksQuery.queryKey,
    wait: true,
    optimistic: (list: Hook[] | undefined) => list?.filter((h) => h.id !== id),
    send: (idempotencyKey) => operation('POST /api/v2/triggers/{trigger_id}/delete', { path: { trigger_id: id }, body: {} }, { idempotencyKey }),
  });
}

/** Check each call with a preset; with no secret given, the server makes one. The answer's secret goes back to the
   caller only: no cache, no log. `replayed` means it was lost on the way (a resend), so ask again for a new one. */
export async function signHook(id: string, preset: string, secret?: string): Promise<{ secret?: string; replayed?: boolean }> {
  const r = await write<{ trigger: { signing_secret?: string; replayed?: boolean } }>({
    key: hooksQuery.queryKey,
    optimistic: (list: Hook[] | undefined) => list?.map((h) => (h.id === id ? { ...h, signed: true, preset } : h)),
    send: (idempotencyKey) =>
      operation('POST /api/v2/triggers/{trigger_id}/signing', { path: { trigger_id: id }, body: { preset, ...(secret ? { secret } : {}) } }, { idempotencyKey }),
  });
  return { secret: secret ? undefined : r.trigger.signing_secret, replayed: r.trigger.replayed };
}

export function signHookOff(id: string) {
  return write<unknown>({
    key: hooksQuery.queryKey,
    optimistic: (list: Hook[] | undefined) => list?.map((h) => (h.id === id ? { ...h, signed: false, preset: 'none' } : h)),
    send: (idempotencyKey) => operation('POST /api/v2/triggers/{trigger_id}/signing', { path: { trigger_id: id }, body: { off: true } }, { idempotencyKey }),
  });
}

/** A webhook's name (POST /triggers/{id}): its other settings stay. */
export function updateHook(id: string, body: { name: string }) {
  return write<{ trigger: Hook }>({
    key: hooksQuery.queryKey,
    optimistic: (list: Hook[] | undefined) => list?.map((h) => (h.id === id ? { ...h, ...body } : h)),
    send: (idempotencyKey) => operation('POST /api/v2/triggers/{trigger_id}', { path: { trigger_id: id }, body }, { idempotencyKey }),
    settle: (list: Hook[] | undefined, r) => list?.map((h) => (h.id === id && r?.trigger ? { ...h, ...r.trigger } : h)),
  });
}

/** The address without its secret: what a row may copy. The secret is the last path part (backend/triggers.py). */
export function stripSecret(url: string): string {
  return url.replace(/\/[^/]+$/, '');
}

// ---------------------------------------------------------------- rules

export const orgRulesQuery = (status: 'active' | 'suggested') =>
  queryOptions({
    queryKey: ['rules', 'org', status],
    queryFn: async ({ signal }) => (await operation('GET /api/v2/rules', { query: { status, limit: 100 } }, { signal })).rules as OrgRule[],
  });

/** One organization rule by id (`GET /api/v2/rules/{rule_id}`), for rows past the first 100 or deep links. */
export const orgRuleQuery = (id: string) =>
  queryOptions({
    queryKey: ['rules', 'org', 'one', id] as const,
    queryFn: async ({ signal }) => (await operation('GET /api/v2/rules/{rule_id}', { path: { rule_id: id } }, { signal })) as unknown as OrgRule,
  });

/** One rule's versions and its holds from the last 30 days the reader may read: the first page of each. */
export const ruleHistoryQuery = (id: string) =>
  queryOptions({
    queryKey: ['rules', 'history', id],
    queryFn: async ({ signal }) => (await operation('GET /api/v2/rules/{rule_id}/history', { path: { rule_id: id } }, { signal })) as RuleHistory,
  });

/** A Warn ("Ask: block or not") rule's breaks of the last 30 days, newest first, with their tally (backend/rule_breaks.py
    of_rule). For an Admin or an editor of the rule only. */
export interface RuleBreaks {
  tally: { breaks: number; block: number; pass: number; open: number };
  breaks: RuleBreak[];
}
export const ruleBreaksQuery = (id: string) =>
  queryOptions({
    queryKey: ['rules', 'breaks', id],
    queryFn: async ({ signal }) => // each break is the conversation's RuleBreak (backend/rule_breaks.py view), an open object in the contract
      (await operation('GET /api/v2/rules/{rule_id}/breaks', { path: { rule_id: id } }, { signal })) as unknown as RuleBreaks,
  });

/** The next page of a rule's versions or holds, from its cursor. */
export const ruleHistoryMore = async (id: string, part: 'versions' | 'holds', cursor: string) =>
  (await operation('GET /api/v2/rules/{rule_id}/history', { path: { rule_id: id }, query: part === 'versions' ? { versions_cursor: cursor } : { holds_cursor: cursor } })) as RuleHistory;

/** The constitution at the root of Rules: the recorded doc (GET /rules/counts), never whatever sits at its path. */
export const constitutionQuery = queryOptions({
  queryKey: ['rules', 'constitution'],
  queryFn: async ({ signal }) => (await operation('GET /api/v2/rules/counts', {}, { signal })).constitution ?? null,
  ...quiet,
});

/** The constitution's text, read in place over Rules (the Library's own key, so either page's read serves the other). */
export const constitutionDocQuery = (id: string) =>
  queryOptions({
    queryKey: ['docs', 'detail', id],
    queryFn: ({ signal }) => operation('GET /api/v2/docs/{doc_id}', { path: { doc_id: id } }, { signal }).then((r) => r.doc),
  });

/** Save edits to the human-written constitution doc in place from Rules. */
export async function saveConstitutionDoc(id: string, body: string, version: number) {
  const { doc } = await operation('PATCH /api/v2/docs/{doc_id}', {
    path: { doc_id: id },
    body: { body, version },
  });
  queryClient.setQueryData(['docs', 'detail', id], doc);
  return doc;
}

/** What makes a task a clerk's (backend/org_rules.py MAKE_LABEL). */
export const MAKE_LABEL = 'make-rule';

/** "Make this a rule": a normal task (POST /api/v2/tasks, every check a filed task passes) for the Rules page's owner,
    labelled for its clerk skill, private to the one who asks and the owner, naming the constitution to read. `tico rules
    make` files the same (clients/commands/rules.py make_task). */
export async function makeRule(text: string): Promise<{ task_id: string }> {
  const owner = (await queryClient.ensureQueryData(pageOwnersQuery)).pages.rules?.bot;
  if (!owner) throw Object.assign(new Error('The Rules page has no owner to draft it'), { code: 'counsel_off: The Rules page has no owner to draft it' });
  const law = await queryClient.ensureQueryData(constitutionQuery);
  const read = law ? ` The constitution is doc ${law.id}: read it with \`tico doc read ${law.id}\`.` : '';
  const body = {
    title: `Make this a rule: ${text.split(/\s+/).join(' ').slice(0, 150)}`,
    body: `Make these words into one rule with the clerk-a-rule skill.${read}\n\nThe words:\n${text}`,
    owner,
    labels: [MAKE_LABEL],
    private: true,
  };
  const made = await write<{ task: { id: string } }>({
    key: [orgRulesQuery('suggested').queryKey],
    optimistic: (cur: unknown) => cur,
    send: async (idempotencyKey) => saved(await operation('POST /api/v2/tasks', { body }, { idempotencyKey })),
  });
  return { task_id: made.task.id };
}

export interface StageRules {
  items: StageRule[];
  built_in: { name: string; what?: string }[];
  may_add: boolean;
}
export const stageRulesQuery = (status: 'active' | 'suggested') =>
  queryOptions({
    queryKey: ['rules', 'stage', status],
    queryFn: ({ signal }): Promise<StageRules> =>
      operation('GET /api/v2/stage-rules', { query: status === 'suggested' ? { status: 'suggested' } : {} }, { signal }),
  });

export interface StagePreviewWatchRuleDraft {
  id?: string;
  name?: string;
  ask?: string;
  do?: 'wake_owner' | 'tell_manager' | 'leave_alone';
  timer?: { kind: string; hours: number };
  cond?: Record<string, unknown>;
}

/** What a stage's unsaved rules would do (POST /api/v2/pipelines/{id}/stages/{sid}/preview): a draft Skip this stage when,
    a draft decision model check, and/or draft watch Rules asked of the stage's last few tasks the person may read, beside
    the saved ones, and how many open tasks a save could move at once. It changes nothing but the company's Decide spend
    (429 at its cap). */
export function previewStage(
  pipeline: string,
  stage: string,
  draft: { skip: string; check: string; watchRules?: readonly StagePreviewWatchRuleDraft[] },
  signal?: AbortSignal,
): Promise<StagePreviewAnswer> {
  const skip = draft.skip.trim();
  const check = draft.check.trim();
  const body: {
    skip_rule: { question: string } | null;
    check_rubric: string | null;
    watch_rules?: StagePreviewWatchRuleDraft[] | null;
    limit: number;
  } = {
    skip_rule: skip ? { question: skip } : null,
    check_rubric: check || null,
    limit: 5,
  };
  if (draft.watchRules !== undefined) {
    body.watch_rules = draft.watchRules.length ? [...draft.watchRules] : null;
  }
  return operation(
    'POST /api/v2/pipelines/{pipeline_id}/stages/{stage_id}/preview',
    { path: { pipeline_id: pipeline, stage_id: stage }, body },
    { signal },
  );
}

/** A plain sweep Rule as GET /api/v2/monitors?on=<kind>:<id> returns it (backend/monitors_api.py). */
export interface MonitorRule {
  id: string;
  name: string;
  status: string;
  revision: number;
  pipeline_id: string;
  stages: string[];
  target_id: string;
  timer: { kind: string; hours: number };
  cond: Record<string, unknown>;
  then: string;
  ask: string;
  do: 'wake_owner' | 'tell_manager' | 'leave_alone' | 'file';
  reason: string;
  builtin?: boolean;
  cost: string;
  not_acting?: string | null;
  on_kind: 'task' | 'stage' | 'pipeline' | 'company' | 'system';
  can_edit: boolean;
}

export interface MonitorListing {
  on: string;
  groups: { level: string; monitors: MonitorRule[] }[];
  truncated: boolean;
}

export interface MonitorSaveInput {
  monitor_id?: string | null;
  revision?: number | null;
  name?: string;
  ask: string;
  do: 'wake_owner' | 'tell_manager' | 'leave_alone' | 'file';
  timer: { kind: string; hours: number };
  cond?: Record<string, unknown>;
  reason?: string;
}

export const monitorsQuery = (on: string) =>
  queryOptions({
    queryKey: ['monitors', on] as const,
    queryFn: ({ signal }): Promise<MonitorListing> => api.get<MonitorListing>(`/api/v2/monitors?on=${encodeURIComponent(on)}`, { signal }),
  });

export async function saveMonitor(
  on: string,
  body: MonitorSaveInput,
  opts?: { idempotencyKey?: string },
): Promise<MonitorRule>;
export async function saveMonitor(
  on: string,
  body: MonitorSaveFields,
  opts?: { idempotencyKey?: string },
): Promise<PlaceMonitor>;
export async function saveMonitor(
  on: string,
  body: MonitorSaveInput | MonitorSaveFields,
  opts?: { idempotencyKey?: string },
): Promise<MonitorRule | PlaceMonitor> {
  const saved = await api.post<MonitorRule | PlaceMonitor>(`/api/v2/monitors/${encodeURIComponent(on)}`, body, opts);
  void queryClient.invalidateQueries({ queryKey: ['monitors'] });
  void queryClient.invalidateQueries({ queryKey: ['rules', 'monitors'] });
  void queryClient.invalidateQueries({ queryKey: ['rules', 'stage'] });
  return saved;
}

export async function retireMonitor(ruleId: string, revision?: number): Promise<void> {
  await api.post(`/api/v2/stage-rules/${encodeURIComponent(ruleId)}/retire`, { ...(revision ? { revision } : {}), why: 'Removed from editor' });
  void queryClient.invalidateQueries({ queryKey: ['monitors'] });
  void queryClient.invalidateQueries({ queryKey: ['rules', 'stage'] });
}

export const ruleGroupsQuery = queryOptions({
  queryKey: ['rules', 'groups'],
  queryFn: ({ signal }): Promise<RuleGroups> => operation('GET /api/v2/rule-groups', {}, { signal }),
});

export const dueQuery = queryOptions({
  queryKey: ['rules', 'due'],
  queryFn: async ({ signal }) => (await operation('GET /api/v2/rules/due', { query: { next: '3660d' } }, { signal })).due as DueDate[],
});

/** One due date in full: its history and what the viewer may do. */
export const dueOneQuery = (id: string) =>
  queryOptions({
    queryKey: ['rules', 'due', id],
    queryFn: async ({ signal }) => (await operation('GET /api/v2/rule-due/{due_id}', { path: { due_id: id } }, { signal })) as DueDetail,
  });

export interface DueFields {
  first_due?: string;
  repeats?: Repeats;
  /** `bot:<id>` or `human:<id>`. */
  owner?: string;
  /** Open a task this many days before each due day; null for none. */
  task_days?: number | null;
}

/** A due date on a rule. Its row shows when the list is read again. */
export function addDue(rule: string, f: Required<Pick<DueFields, 'first_due' | 'repeats' | 'owner'>> & Pick<DueFields, 'task_days'>) {
  return write<RuleDueSaved>({
    key: dueQuery.queryKey,
    optimistic: (list: DueDate[] | undefined) => list,
    send: (idempotencyKey) => operation('POST /api/v2/rules/{rule_id}/due', { path: { rule_id: rule }, body: f }, { idempotencyKey }),
  });
}

/** A new date or repeat starts a new row from it (the old one keeps its marks); the answer is the live row. */
export function updateDue(id: string, f: DueFields) {
  return write<RuleDueSaved>({
    key: [dueQuery.queryKey, dueOneQuery(id).queryKey],
    optimistic: (cur: DueDate[] | DueDetail | undefined) =>
      Array.isArray(cur) ? cur.map((d) => (d.id === id ? { ...d, ...(f.first_due ? { due_on: f.first_due } : {}), ...(f.owner ? { owner: f.owner } : {}) } : d)) : cur && { ...cur, ...f, due_on: f.first_due ?? cur.due_on },
    send: (idempotencyKey) => operation('POST /api/v2/rule-due/{due_id}', { path: { due_id: id }, body: f }, { idempotencyKey }),
  });
}

/** Mark an occurrence satisfied: `due_on` names which when more than one is open. */
export function satisfyDue(id: string, dueOn?: string) {
  return write<unknown>({
    key: [dueQuery.queryKey, dueOneQuery(id).queryKey],
    optimistic: (cur: DueDate[] | DueDetail | undefined) => (Array.isArray(cur) || !cur ? cur : { ...cur, status: 'satisfied' }),
    send: (idempotencyKey) =>
      operation('POST /api/v2/rule-due/{due_id}/satisfied', { path: { due_id: id }, body: dueOn ? { due_on: dueOn } : {} }, { idempotencyKey }),
  });
}

export function removeDue(id: string) {
  return write<unknown>({
    key: dueQuery.queryKey,
    wait: true,
    optimistic: (list: DueDate[] | undefined) => list?.filter((d) => d.id !== id),
    send: (idempotencyKey) => operation('POST /api/v2/rule-due/{due_id}/remove', { path: { due_id: id }, body: {} }, { idempotencyKey }),
  });
}

/** Where outside rules come from (From). */
export const ruleSourcesQuery = queryOptions({
  queryKey: ['rules', 'sources'],
  queryFn: async ({ signal }) => (await operation('GET /api/v2/rule-sources', { query: { limit: 200 } }, { signal })).sources as RuleSource[],
});

/** Files kinds no text is read from. */
const UNREAD = new Set(['image', 'media']);
/** The recent files a document can be picked from: ones with text to read. */
export const docFilesQuery = queryOptions({
  queryKey: ['rules', 'files'],
  queryFn: async ({ signal }) => {
    const r = await operation('GET /api/v2/files', { query: { limit: 50 } }, { signal });
    return ((r.files ?? []) as DocFile[]).filter((f) => f.locator !== 'remote_link' && !f.url && !UNREAD.has(f.library_kind ?? '') && !f.archived);
  },
});

/** Files found by title and text, beyond the recent ones: those with text to read. */
export const docSearchQuery = (q: string) =>
  queryOptions({
    queryKey: ['rules', 'files', 'search', q],
    queryFn: async ({ signal }) => {
      const r = await operation('GET /api/v2/files/search', { query: { q, limit: 6 } }, { signal });
      return ((r.results ?? []) as DocFile[]).filter((f) => !f.url && !UNREAD.has(f.library_kind ?? '') && !f.archived);
    },
    enabled: q.trim().length > 1,
    staleTime: 30_000,
  });

/** A file or a link for an agent to read and suggest outside rules from. `source` is a From's id, or a new one's name
   with its kind. */
export function readDocument(b: { file_id?: string; url?: string; note: string; source_id: string; kind?: string }) {
  return write<DocRead>({
    key: [ruleSourcesQuery.queryKey],
    optimistic: (cur: unknown) => cur,
    send: (idempotencyKey) => operation('POST /api/v2/rules/read', { body: b }, { idempotencyKey }),
  });
}

export const holdsQuery = queryOptions({
  queryKey: ['rules', 'holds'],
  queryFn: async ({ signal }) => {
    return (await operation('GET /api/v2/rule-holds', {}, { signal })).holds as RuleHold[];
  },
});

export const reachQuery = queryOptions({
  queryKey: ['rules', 'reach'],
  queryFn: ({ signal }) => api.get<Reach>('/api/v2/reach', { signal }),
});

export const teamsQuery = queryOptions({
  queryKey: ['rules', 'teams'],
  queryFn: async ({ signal }) => {
    return operation('GET /api/v2/groups', {}, { signal });
  },
});

/** A company rule as the editor writes it. */
export interface OrgRuleFields {
  kind: 'internal' | 'external';
  text: string;
  if_broken: 'block' | 'escalate' | 'warn';
  /** A person's id; none is the manager above whoever broke it. */
  reviewer?: string | null;
  /** Who follows it: Everyone (`*`), or teams, agents and people (`group:<id>`, `bot:<id>`, `human:<id>`). */
  who: string[];
  /** Internal: where terms accepted by backend/org_rules.py (`kind:ask`, `kind:dm`, `has_outside_members`). */
  where?: string[];
  /** External: who it is from (a From's id). */
  source_id?: string;
}
type ScopeBody = { everyone?: boolean; groups?: string[]; bots?: string[]; people?: string[] };
const sid = (x: unknown) => (typeof x === 'string' ? x : ((x as { id?: string } | null)?.id ?? ''));
/** Everyone a rule applies to, as parties: `*`, `group:<id>`, `bot:<id>`, `human:<id>`. */
export function partiesOf(s: Scope | null | undefined): string[] {
  if (!s || s.everyone || s.all_bots) return ['*'];
  const out = [...(s.groups ?? []).map((g) => `group:${sid(g)}`), ...(s.bots ?? []).map((b) => `bot:${sid(b)}`), ...(s.people ?? []).map((p) => `human:${sid(p)}`)];
  return out.length ? out : ['*'];
}
/** Parties as the server's Who. */
export function scopeOf(parties: readonly string[]): ScopeBody {
  if (parties.includes('*')) return { everyone: true };
  const ids = (p: string) => parties.filter((x) => x.startsWith(p)).map((x) => x.slice(p.length));
  return { groups: ids('group:'), bots: ids('bot:'), people: parties.filter((x) => /^(human|person):/.test(x)).map((x) => x.replace(/^(human|person):/, '')) };
}
const someone = (b: ScopeBody) => Object.fromEntries(Object.entries(b).filter(([, v]) => v === true || (Array.isArray(v) && v.length))) as ScopeBody;

const orgBody = (f: OrgRuleFields) => ({
  kind: f.kind,
  text: f.text,
  if_broken: f.if_broken,
  reviewer: f.if_broken === 'escalate' ? (f.reviewer ?? null) : null,
  who: someone(scopeOf(f.who)),
  ...(f.where?.length ? { where: f.where } : {}),
  ...(f.kind === 'external' && f.source_id ? { source_id: f.source_id } : {}),
});

/** An edit sends every field the editor shows: the whole Who (every team, agent and person, not only the first) and the
   From. Under Ask first an empty reviewer is the manager (''). */
const orgEdit = (f: OrgRuleFields) => ({
  text: f.text,
  if_broken: f.if_broken,
  ...(f.if_broken === 'escalate' ? { reviewer: f.reviewer ?? '' } : {}),
  who: someone(scopeOf(f.who)),
  ...(f.where !== undefined ? { where: f.where } : {}),
  ...(f.kind === 'external' && f.source_id ? { source_id: f.source_id } : {}),
});

export function addOrgRule(f: OrgRuleFields) {
  const id = tmpId();
  const shown: OrgRule = { id, kind: f.kind, text: f.text, status: 'active', version: 1, can_edit: true, if_broken: f.if_broken, updated_at: now() };
  return write<OrgRule>({
    key: [orgRulesQuery('active').queryKey, ['rules', 'monitors']],
    optimistic: (list: OrgRule[] | undefined) => (Array.isArray(list) ? [...list, shown] : list),
    send: (idempotencyKey) => operation('POST /api/v2/rules', { body: orgBody(f) }, { idempotencyKey }) as Promise<OrgRule>,
    settle: (list: OrgRule[] | undefined, made) => (Array.isArray(list) ? list.map((r) => (r.id === id ? made : r)) : list),
    revert: (list: OrgRule[] | undefined) => (Array.isArray(list) ? list.filter((r) => r.id !== id) : list),
  });
}

export function updateOrgRule(rule: Pick<OrgRule, 'id' | 'version'>, f: OrgRuleFields) {
  return write<OrgRule>({
    key: [orgRulesQuery('active').queryKey, orgRuleQuery(rule.id).queryKey, ['rules', 'monitors']],
    optimistic: (list: OrgRule[] | undefined) => (Array.isArray(list) ? list.map((r) => (r.id === rule.id ? { ...r, text: f.text, if_broken: f.if_broken } : r)) : list),
    send: (idempotencyKey) =>
      operation('POST /api/v2/rules/{rule_id}', { path: { rule_id: rule.id }, body: { version: rule.version, ...orgEdit(f) } }, { idempotencyKey }) as Promise<OrgRule>,
    settle: (list: OrgRule[] | undefined, made) => (Array.isArray(list) ? list.map((r) => (r.id === rule.id ? made : r)) : list),
  });
}

/** Retire (in force), accept or skip (a suggestion): each takes the rule out of the list it was in. A suggestion with no
   Who is accepted with one (`who`, parties). */
export function decideOrgRule(rule: Pick<OrgRule, 'id' | 'version' | 'status'>, verb: 'retire' | 'accept' | 'skip', who?: string[]) {
  const from = orgRulesQuery(rule.status === 'suggested' ? 'suggested' : 'active').queryKey;
  return write<unknown>({
    key:
      verb === 'accept'
        ? [from, orgRulesQuery('active').queryKey, orgRuleQuery(rule.id).queryKey, ['rules', 'monitors']]
        : [from, orgRuleQuery(rule.id).queryKey, ['rules', 'monitors']],
    wait: true,
    optimistic: (list: OrgRule[] | undefined) => (Array.isArray(list) ? list.filter((r) => r.id !== rule.id) : list),
    send: (idempotencyKey) => {
      const input = { path: { rule_id: rule.id }, body: { version: rule.version, ...(who?.length ? { who: someone(scopeOf(who)) } : {}) } };
      if (verb === 'retire') return operation('POST /api/v2/rules/{rule_id}/retire', input, { idempotencyKey });
      if (verb === 'accept') return operation('POST /api/v2/rules/{rule_id}/accept', input, { idempotencyKey });
      return operation('POST /api/v2/rules/{rule_id}/skip', input, { idempotencyKey });
    },
  });
}

/** A new From (a vendor, customer, government or other); one that exists by name comes back as it is. */
export function addRuleSource(name: string, kind: 'vendor' | 'customer' | 'government' | 'other') {
  return write<{ source: RuleSource }>({
    key: ruleSourcesQuery.queryKey,
    optimistic: (list: RuleSource[] | undefined) => list,
    send: (idempotencyKey) => operation('POST /api/v2/rule-sources', { body: { name, kind } }, { idempotencyKey }),
    settle: (list: RuleSource[] | undefined, r) => list && [...list.filter((x) => x.id !== r.source.id), r.source],
  });
}

/** A stage rule as the editor writes it. */
export interface StageRuleFields {
  name: string;
  pipeline: string;
  stages: string[];
  event: string;
  timer: { kind: string; hours: number } | null;
  cond: Record<string, unknown>;
  jev: string;
  then: NonNullable<StageRuleBody['then']>;
  reason: string;
}

export function addStageRule(f: StageRuleFields) {
  const id = tmpId();
  const shown: StageRule = { id, ...f, pipeline_id: f.pipeline, scope: f.stages.length ? 'stage' : 'pipeline', status: 'active', revision: 1, can_edit: true };
  const key = stageRulesQuery('active').queryKey;
  return write<StageRule>({
    key: [key, ['rules', 'monitors']],
    optimistic: (cur: StageRules | undefined) => (cur && 'items' in cur ? { ...cur, items: [...cur.items, shown] } : cur),
    send: (idempotencyKey) => operation('POST /api/v2/stage-rules', { body: f }, { idempotencyKey }),
    settle: (cur: StageRules | undefined, made) => (cur && 'items' in cur ? { ...cur, items: cur.items.map((r) => (r.id === id ? made : r)) } : cur),
    revert: (cur: StageRules | undefined) => (cur && 'items' in cur ? { ...cur, items: cur.items.filter((r) => r.id !== id) } : cur),
  });
}

export function updateStageRule(rule: Pick<StageRule, 'id' | 'revision'>, f: StageRuleFields) {
  return write<StageRule>({
    key: [stageRulesQuery('active').queryKey, ['rules', 'monitors']],
    optimistic: (cur: StageRules | undefined) =>
      cur && 'items' in cur ? { ...cur, items: cur.items.map((r) => (r.id === rule.id ? { ...r, ...f, pipeline_id: f.pipeline } : r)) } : cur,
    send: (idempotencyKey) =>
      operation('POST /api/v2/stage-rules/{rule_id}', { path: { rule_id: rule.id }, body: { revision: rule.revision, ...f } }, { idempotencyKey }),
    settle: (cur: StageRules | undefined, made) => (cur && 'items' in cur ? { ...cur, items: cur.items.map((r) => (r.id === rule.id ? made : r)) } : cur),
  });
}

export function decideStageRule(rule: Pick<StageRule, 'id' | 'revision' | 'status'>, verb: 'retire' | 'accept' | 'skip') {
  const from = stageRulesQuery(rule.status === 'suggested' ? 'suggested' : 'active').queryKey;
  return write<unknown>({
    key: verb === 'accept' ? [from, stageRulesQuery('active').queryKey, ['rules', 'monitors']] : [from, ['rules', 'monitors']],
    wait: true,
    optimistic: (cur: StageRules | undefined) => (cur && 'items' in cur ? { ...cur, items: cur.items.filter((r) => r.id !== rule.id) } : cur),
    send: (idempotencyKey) => {
      const input = { path: { rule_id: rule.id }, body: { revision: rule.revision } };
      if (verb === 'retire') return operation('POST /api/v2/stage-rules/{rule_id}/retire', input, { idempotencyKey });
      if (verb === 'accept') return operation('POST /api/v2/stage-rules/{rule_id}/accept', input, { idempotencyKey });
      return operation('POST /api/v2/stage-rules/{rule_id}/skip', input, { idempotencyKey });
    },
  });
}

// ---------------------------------------------------------------- unified flat Rules inventory & scoped monitors

export type MonitorEditTarget =
  | { kind: 'org_rule'; id: string }
  | { kind: 'stage'; pipeline_id: string; stage_id: string }
  | { kind: 'stage_rule'; id: string }
  | { kind: 'task'; task_id: string }
  | { kind: 'agent'; bot: string }
  | { kind: 'system'; id: string }
  | { kind: 'wake_rule'; id: string };

export interface MonitorInventoryRow {
  id: string;
  name: string;
  where: string;
  when: string;
  only_if: string;
  do: string;
  action: string;
  cost: 'free' | 'decision_model' | string;
  last?: string | null;
  enabled: boolean;
  scope: Exclude<RuleScope, 'all'>;
  source_kind: 'org_rule' | 'stage_rule' | 'wake_rule';
  revision: number;
  can_edit: boolean;
  edit_target: MonitorEditTarget;
}

export interface MonitorInventory {
  scope: RuleScope;
  items: MonitorInventoryRow[];
  total: number;
  counts: Record<RuleScope, number>;
  offset: number;
  limit: number;
  has_more: boolean;
}

export interface MonitorsInventoryParams {
  scope?: RuleScope;
  action?: RuleActionFilter;
  q?: string;
  who?: string;
  limit?: number;
  offset?: number;
}

function fetchMonitorInventory(
  { scope = 'all', action = '', q = '', who = '', limit = 50, offset = 0 }: MonitorsInventoryParams,
  signal?: AbortSignal,
): Promise<MonitorInventory> {
  const qs = new URLSearchParams({ scope, limit: String(limit), offset: String(offset) });
  if (action) qs.set('action', action);
  if (q.trim()) qs.set('q', q.trim());
  if (who.trim()) qs.set('who', who.trim());
  return api.get<MonitorInventory>(`/api/v2/monitors?${qs.toString()}`, { signal });
}

/** One page of the flat Rules inventory (`GET /api/v2/monitors?scope=...`). */
export const monitorsInventoryQuery = ({ scope = 'all', action = '', q = '', who = '', limit = 50, offset = 0 }: MonitorsInventoryParams = {}) =>
  queryOptions({
    queryKey: ['rules', 'monitors', 'flat', scope, action, q, who, limit, offset] as const,
    queryFn: ({ signal }) => fetchMonitorInventory({ scope, action, q, who, limit, offset }, signal),
  });

/** Offset-paginated flat Rules inventory (`GET /api/v2/monitors?scope=...&offset=...`), supporting >200 rules cleanly. */
export const monitorsInventoryInfiniteQuery = ({ scope = 'all', action = '', q = '', who = '', limit = 50 }: Omit<MonitorsInventoryParams, 'offset'> = {}) =>
  infiniteQueryOptions({
    queryKey: ['rules', 'monitors', 'pages', scope, action, q, who, limit] as const,
    initialPageParam: 0,
    queryFn: ({ pageParam, signal }) => fetchMonitorInventory({ scope, action, q, who, limit, offset: pageParam }, signal),
    getNextPageParam: (last) => (last.has_more ? last.offset + last.items.length : undefined),
  });

export interface PlaceMonitor {
  id: string;
  name: string;
  status: string;
  revision: number;
  pipeline_id?: string | null;
  stages?: string[];
  target_id?: string | null;
  timer?: { kind?: string; hours?: number } | null;
  cond?: Record<string, unknown> | null;
  then?: string;
  ask?: string;
  do?: string;
  event?: string;
  outcome?: string;
  enabled?: boolean;
  last?: string | null;
  source_kind?: string;
  reason?: string;
  builtin?: boolean;
  cost?: string;
  not_acting?: string | null;
  on_kind: 'task' | 'stage' | 'pipeline' | 'company' | 'system' | 'bot' | 'floor';
  can_edit: boolean;
}

export interface PlaceMonitors {
  on: string;
  groups: { level: 'task' | 'stage' | 'pipeline' | 'company' | 'system' | 'bot' | 'floor'; monitors: PlaceMonitor[] }[];
  truncated: boolean;
}

/** Scoped Rules watching one place (`GET /api/v2/monitors?on=<kind>:<id>`), grouped narrowest-first. */
export const placeMonitorsQuery = (on: string) =>
  queryOptions({
    queryKey: ['rules', 'monitors', 'on', on] as const,
    queryFn: ({ signal }) => api.get<PlaceMonitors>(`/api/v2/monitors?on=${enc(on)}`, { signal }),
  });

export interface MonitorSaveFields {
  monitor_id?: string;
  revision?: number;
  remove?: boolean;
  name?: string;
  ask?: string;
  do?: 'wake_owner' | 'tell_manager' | 'leave_alone' | 'file';
  event?: string;
  outcome?: 'wake' | 'note' | 'ignore' | 'ask';
  enabled?: boolean;
  timer?: { kind: string; hours: number };
  cond?: Record<string, unknown>;
  reason?: string;
}

/** One party's limits: `*`, `group:<id>`, `bot:<id>`, `human:<id>`. A null value goes back to what it inherits. */
export function setReach(party: string, values: ReachValues) {
  return write<unknown>({
    key: reachQuery.queryKey,
    optimistic: (r: Reach | undefined) => {
      if (!r) return r;
      const had = r.settings.some((s) => s.party === party);
      const settings = had ? r.settings.map((s) => (s.party === party ? { ...s, ...values } : s)) : [...r.settings, { party, ...values }];
      const effective = { ...r.effective, [party]: { ...r.effective[party], ...values } };
      return { ...r, settings, effective };
    },
    send: (idempotencyKey) => api.put(`/api/v2/reach/settings/${enc(party)}`, values, { idempotencyKey }),
  });
}

// ---------------------------------------------------------------- listening

export const watchesQuery = queryOptions({
  queryKey: ['listening', 'watches'],
  queryFn: async ({ signal }) => (await operation('GET /api/v2/automations', { query: { trigger: 'listening', limit: 500 } }, { signal })).automations.map(routine),
});

export const watchQuery = (id: string) =>
  queryOptions({
    queryKey: ['listening', 'watch', id],
    queryFn: async ({ signal }): Promise<Routine> => routine(await operation('GET /api/v2/automations/{aid}', { path: { aid: id } }, { signal })),
  });

/** One page of a watch's matches: the true total and counts by status, and the cursor of the next page (null on the last). */
export interface MatchPage {
  items: Match[];
  total: number;
  counts: Record<string, number>;
  next_cursor: string | null;
}

export const MATCH_PAGE = 100;

export const matchesQuery = (id: string) =>
  infiniteQueryOptions({
    queryKey: ['listening', 'items', id],
    initialPageParam: null as string | null,
    queryFn: ({ pageParam, signal }) =>
      api.get<MatchPage>(`/api/v2/listening/items?automation=${enc(id)}&limit=${MATCH_PAGE}${pageParam ? `&cursor=${enc(pageParam)}` : ''}`, { signal }),
    getNextPageParam: (page) => page.next_cursor ?? undefined,
  });

export const sourcesQuery = (id: string) =>
  queryOptions({
    queryKey: ['listening', 'sources', id],
    queryFn: async ({ signal }) => (await api.get<{ sources: WatchSource[] }>(`/api/v2/listening/sources?automation=${enc(id)}`, { signal })).sources,
  });

/** A new watch, as the old app made one: off, no sources yet, ten a day, posting each kept match as an update. */
export async function createWatch(name: string, me: string) {
  const tz = (() => {
    try {
      return Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
    } catch {
      return 'UTC';
    }
  })();
  const body = {
    name,
    owner: me.replace(/^human:/, 'person:'),
    enabled: false,
    builtin: false,
    trigger: { type: 'listening', sources: [], rules: [], limits: [{ count: 10, per: 'day' }], at: '08:00', tz },
    steps: [{ id: 'post', type: 'action', enabled: true, do: 'post_update', args: { text: '{{listening.text}}' } }],
  };
  const made = await write<Routine>({
    key: watchesQuery.queryKey,
    optimistic: (list: Routine[] | undefined) => list,
    send: (idempotencyKey) => operation('POST /api/v2/automations', { body }, { idempotencyKey }).then(routine),
    settle: (list: Routine[] | undefined, r) => list && [...list.filter((w) => w.id !== r.id), r],
  });
  return made.id;
}

/** A watch's sources and keep or drop rules live in its trigger; a change sends the trigger whole (and a new name and
   end, if given). A new push source's address is in the answer once (`push_addresses`): it goes back to the caller only. */
export function setWatchTrigger(watch: Routine, trigger: Trigger, name?: string, endsAt?: string | null) {
  const end = endsAt === undefined ? {} : { ends_at: endsAt };
  const change = (w: Routine): Routine => ({ ...w, trigger, ...(name ? { name } : {}), ...(endsAt === undefined ? {} : { ends_at: endsAt ?? undefined, ended: false }) });
  return write<Routine & { push_addresses?: Record<string, string> | null }>({
    key: [watchQuery(watch.id).queryKey, watchesQuery.queryKey],
    optimistic: (cur: Routine | Routine[] | undefined) => (Array.isArray(cur) ? mapList(cur, watch.id, change) : cur && change(cur)),
    send: (idempotencyKey) =>
      operation('PATCH /api/v2/automations/{aid}', { path: { aid: watch.id }, body: { trigger, ...(name ? { name } : {}), ...end } }, { idempotencyKey }).then(routine),
  });
}
