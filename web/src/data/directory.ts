import { hashKey, queryOptions, replaceEqualDeep, useQuery, useQueryClient, type QueryClient } from '@tanstack/react-query';
import { useCallback, useSyncExternalStore } from 'react';
import { api } from '@/api/client';
import type { GetOrgResponse } from '@/api/schema';
import { keys } from '@/data/keys';
import { quietRoot } from '@/data/optimistic';
import { idWords } from '@/lib/actors';

/** A person or an agent, as every name and face in the app reads it. */
export interface Actor {
  /** 'human:<id>' | 'bot:<id>'. An agent's id is its slug for older agents and a uuid for newer ones. */
  id: string;
  kind: 'person' | 'agent';
  name: string;
  /** An agent's slug. */
  slug?: string;
  /** A photo URL; null while the server gives none (Avatar draws initials on `hue`). */
  avatar?: string | null;
  title?: string;
  /** The team's name. */
  team?: string;
  /** The team's id (its group). */
  teamId?: string;
  /** Who they report to, by actor id ('human:<id>' or 'bot:<id>'), when that one is in the directory. */
  reportsTo?: string;
  /** Their place among the reports of `reportsTo`, lowest first, when someone put those in order
      (backend/report_order.py). It means nothing under anyone else: compare with `bySavedPlace`. */
  reportPosition?: number;
  /** Who they hang under on the org chart as the server places them (`org_parent`, a department stepped through to the
      person it reports to, an archived manager skipped, an agent with no manager of its own under its team's lead or
      the founder): an actor id, or "" at the top. Left out when the server did not say. */
  orgParent?: string;
  /** The Assistant (Tico itself), which is no teammate on the chart. */
  assistant?: boolean;
  /** An agent's template (templates/catalog/<template>), when it has one. */
  template?: string;
  /** An agent's status line (what it is on now). */
  status?: string;
  /** For `Avatar`'s `hue`: the old app's colour per person (from the name) and per agent (from the slug). */
  hue?: number;
  /** An agent running a turn now: `Avatar`'s `live`. */
  working?: boolean;
  /** An agent's lifecycle state on the org (`active`, `planned`, `paused`...). */
  lifecycle?: string;
}

/**
 * `byId` answers every form an id comes in: 'human:<id>' and 'bot:<id>' (tasks, messages, /me), a bare agent id
 * (status events, groups, reports_to), an agent's slug bare or as 'bot:<slug>' (routes), and a bare person id where
 * no agent answers to it.
 */
export interface Directory {
  actors: Actor[];
  byId: Record<string, Actor>;
  /** The teams, nested by `parent`, in the org's own order. */
  teams?: Team[];
}

/** A team (a group on the org chart). */
export interface Team {
  id: string;
  name: string;
  /** The team it sits in; "" at the top. */
  parent: string;
  order: number;
  /** Its lead's actor id while the lead is one of its teammates; "" when none is set. */
  lead: string;
}

/** A row of GET /api/v2/status, as the `bots` live topic also carries it (backend/events.py status_line). */
export interface StatusLine {
  bot: string;
  state?: string | null;
  focus?: string | null;
}

interface OrgGroup {
  id: string;
  name?: string;
  parent?: string;
  order?: number;
  /** `bot:<id>` or `person:<id>`. */
  lead?: string;
  /** The person (bare id) the department reports to. */
  reports_to?: string;
}

// The old app's hues (ui/app/avatars.ts personHue and avHue), so a face keeps its colour across both apps.
function personHue(name: string): number {
  let h = 2166136261;
  for (let i = 0; i < name.length; i++) h = Math.imul(h ^ name.charCodeAt(i), 16777619);
  return ((h >>> 0) % 10) * 36;
}
function agentHue(slug: string): number {
  let h = 7;
  for (let i = 0; i < slug.length; i++) h = (h * 31 + slug.charCodeAt(i)) % 360;
  return h;
}

/** Sorts whoever hangs under `manager` by their saved place there, ahead of anyone with none. 0 where neither has one,
    so a list's own order decides. */
export function bySavedPlace(manager: string | undefined): (a: Actor | undefined, b: Actor | undefined) => number {
  const at = (x: Actor | undefined) => (manager && x?.reportsTo === manager ? (x.reportPosition ?? Infinity) : Infinity);
  return (a, b) => {
    const [x, y] = [at(a), at(b)];
    return x === y ? 0 : x < y ? -1 : 1;
  };
}

/** An agent someone paused: every list of teammates says so until it is resumed. */
export const isPaused = (a: Pick<Actor, 'lifecycle'>): boolean => a.lifecycle === 'paused';

const text = (v: unknown): string | undefined => (typeof v === 'string' && v.trim() ? v : undefined);
const placeOf = (v: number | null | undefined) => (typeof v === 'number' ? { reportPosition: v } : {});
const statusOf = (line: StatusLine | null | undefined) => ({
  status: text(line?.focus),
  working: line?.state === 'running',
});

function index(actors: Actor[]): Directory {
  const byId: Record<string, Actor> = {};
  for (const a of actors) {
    byId[a.id] = a;
    if (a.kind === 'agent') byId[a.id.slice(4)] = a;
  }
  for (const a of actors) {
    if (!a.slug) continue;
    byId[a.slug] ??= a;
    byId[`bot:${a.slug}`] ??= a;
  }
  for (const a of actors) {
    if (a.kind === 'person') byId[a.id.slice(a.id.indexOf(':') + 1)] ??= a;
  }
  return { actors, byId };
}

/** The directory from GET /api/v2/org and GET /api/v2/status. */
export function buildDirectory(org: GetOrgResponse, lines: StatusLine[]): Directory {
  const groups = org.org_groups as OrgGroup[];
  const teams = new Map(groups.map((g) => [g.id, text(g.name) ?? g.id]));
  const teamName = (id: unknown) => (text(id) ? teams.get(id as string) : undefined);
  const teamId = (id: unknown) => (text(id) && teams.has(id as string) ? (id as string) : undefined);
  const statuses = new Map(lines.map((l) => [l.bot, l]));
  // Who each one reports to, as written (a bare person id, a bot's id or slug, or 'human:<id>'): read once all are known.
  const boss = new Map<Actor, string>();
  // Where the server hangs each one (`p:<id>`, `b:<id>`, `g:<group>` or ""): read once all are known.
  const placed = new Map<Actor, string>();
  const people: Actor[] = org.people.map((p) => {
    const name = text(p.name) ?? p.id;
    const a: Actor = {
      id: `human:${p.id}`,
      kind: 'person',
      name,
      avatar: null,
      title: text(p.title),
      team: teamName(p.team),
      teamId: teamId(p.team),
      hue: personHue(name),
      ...placeOf(p.report_position),
    };
    if (text(p.reports_to)) boss.set(a, p.reports_to!);
    if (typeof p.org_parent === 'string') placed.set(a, p.org_parent);
    return a;
  });
  const agents: Actor[] = org.bots.map((b) => {
    const row = b as typeof b & { slug?: string; department?: string; template?: string };
    const slug = text(row.slug) ?? b.id;
    const a: Actor = {
      id: `bot:${b.id}`,
      kind: 'agent',
      name: text(b.display_name) ?? slug,
      slug,
      avatar: null,
      team: teamName(b.team) ?? text(row.department),
      teamId: teamId(b.team),
      hue: agentHue(slug),
      ...(row.template === 'assistant' ? { assistant: true } : {}),
      ...(text(row.template) ? { template: row.template } : {}),
      ...(text(b.status) ? { lifecycle: b.status } : {}),
      ...placeOf(b.report_position),
      ...statusOf(statuses.get(b.id)),
    };
    if (text(b.reports_to)) boss.set(a, b.reports_to!);
    if (typeof b.org_parent === 'string') placed.set(a, b.org_parent);
    return a;
  });
  const dir = index([...people, ...agents]);
  // A bare id names a person or an agent: a person's manager is read as a person first, an agent's as an agent first.
  const actorOf = (ref: string, first: 'person' | 'agent') => {
    if (/^(human|person):/.test(ref)) return dir.byId[`human:${ref.slice(ref.indexOf(':') + 1)}`];
    if (ref.startsWith('bot:')) return dir.byId[ref];
    const [one, two] = first === 'person' ? [`human:${ref}`, `bot:${ref}`] : [`bot:${ref}`, `human:${ref}`];
    return dir.byId[one] ?? dir.byId[two];
  };
  for (const [a, ref] of boss) {
    const up = actorOf(ref, a.kind);
    if (up && up !== a) a.reportsTo = up.id;
  }
  // A department is stepped through to the person it reports to, as the server walks the chart (backend/goals.py above).
  const deptBoss = new Map(groups.map((g) => [g.id, text(g.reports_to) ?? '']));
  for (const [a, key] of placed) {
    let at = key;
    for (const seen = new Set<string>(); at.startsWith('g:') && !seen.has(at); ) {
      seen.add(at);
      const up = deptBoss.get(at.slice(2));
      at = up ? `p:${up}` : '';
    }
    const up = at.startsWith('p:') ? dir.byId[`human:${at.slice(2)}`] : at.startsWith('b:') ? dir.byId[`bot:${at.slice(2)}`] : undefined;
    a.orgParent = up && up !== a ? up.id : '';
  }
  const lead = (ref: string | undefined) => (ref && actorOf(ref, 'agent')?.id) || '';
  dir.teams = groups.map((g, i) => ({ id: g.id, name: teams.get(g.id) ?? g.id, parent: g.parent ?? '', order: g.order ?? i, lead: lead(g.lead) }));
  return dir;
}

/**
 * The directory with one agent's status line changed (a `bots` event). The same directory when nothing changed;
 * null when it does not hold that agent (read it again). Only that agent's object is new, so only its rows redraw.
 */
export const withStatus = (dir: Directory, bot: string, line: StatusLine | null | undefined): Directory | null => withStatuses(dir, [[bot, line]]);

/**
 * The directory with a frame's status lines changed, in order (a bot named twice ends on its last line): one copy of
 * the directory for all of them, never one each. The same directory when nothing changed; null when it does not hold
 * one of those agents (read it again). Only the changed agents' objects are new, so only their rows redraw.
 */
export function withStatuses(dir: Directory, lines: Iterable<readonly [string, StatusLine | null | undefined]>): Directory | null {
  const last = new Map<string, StatusLine | null | undefined>();
  for (const [bot, line] of lines) last.set(bot, line);
  const moved = new Map<Actor, Actor>();
  for (const [bot, line] of last) {
    const held = dir.byId[`bot:${bot}`];
    if (!held) return null;
    const next = statusOf(line);
    if (held.status !== next.status || held.working !== next.working) moved.set(held, { ...held, ...next });
  }
  if (!moved.size) return dir;
  const byId = { ...dir.byId };
  for (const k of Object.keys(byId)) {
    const actor = moved.get(byId[k]!);
    if (actor) byId[k] = actor;
  }
  const next = { ...dir, actors: dir.actors.map((a) => moved.get(a) ?? a), byId };
  // A status line moves no name, face or alias: the next directory answers the same identities.
  const held = identities.get(dir);
  if (held) identities.set(next, held);
  return next;
}

/** An actor without what changes on every agent's turn (`status`, `working`): who they are, as names and faces read it. */
export type ActorIdentity = Omit<Actor, 'status' | 'working'>;

/** The directory's people and agents as identities, in its order, and by every id form `byId` answers. */
export interface Identities {
  actors: readonly ActorIdentity[];
  byId: Readonly<Record<string, ActorIdentity>>;
}

// One projection per directory, carried to the next by withStatuses, so a status line answers the very same object and
// no identity reader draws again or compares anything.
const identities = new WeakMap<Directory, Identities>();

export function identitiesOf(dir: Directory): Identities {
  const held = identities.get(dir);
  if (held) return held;
  const still = new Map<Actor, ActorIdentity>();
  const actors = dir.actors.map((a) => {
    const { working: _working, status: _status, ...identity } = a;
    still.set(a, identity);
    return identity;
  });
  const byId: Record<string, ActorIdentity> = {};
  for (const [k, a] of Object.entries(dir.byId)) {
    if (!still.has(a)) {
      const { working: _working, status: _status, ...identity } = a;
      still.set(a, identity);
    }
    byId[k] = still.get(a)!;
  }
  const made = { actors, byId };
  identities.set(dir, made);
  return made;
}

// Renames, titles and team moves come as the `org` area's event (live/patch.ts reads it again), after the person's own
// writes and on reconnect; status lines come on the `bots` topic. Nothing else changes it, so a page open reads it
// again only when it is this old.
const DIRECTORY_STALE_MS = 10 * 60_000;
quietRoot(keys.directory()[0], DIRECTORY_STALE_MS);

/** Every person and agent the caller may see, with each agent's status line. */
export const directoryQuery = queryOptions({
  queryKey: keys.directory(),
  // Route loaders (a teammate's page) share this request with the shell, even while its observers unmount: no signal.
  queryFn: async () => {
    const [org, status] = await Promise.all([
      api.get<GetOrgResponse>('/api/v2/org'),
      // Status lines are extra: the directory still opens without them.
      api.get<{ bots?: StatusLine[] }>('/api/v2/status').catch(() => ({ bots: [] })),
    ]);
    return buildDirectory(org, status.bots ?? []);
  },
  staleTime: DIRECTORY_STALE_MS,
  // Preserve the status-free identities projection across TanStack's structural sharing when a status frame
  // replaces the outer Directory object without changing any actor's identity.
  structuralSharing: (oldData, newData) => {
    const shared = replaceEqualDeep(oldData, newData);
    if (newData && typeof newData === 'object' && shared && typeof shared === 'object') {
      const held = identities.get(newData as Directory);
      if (held) identities.set(shared as Directory, held);
    }
    return shared;
  },
});

const NONE: Actor[] = [];

/** Just the part of the directory a component shows (`(d) => !!d.byId[id]`, a few names): it draws again only when
    that part changes, not on every agent's status line. Undefined until the directory is read. */
export function useDirectory<T>(select: (d: Directory) => T): T | undefined {
  return useQuery({ ...directoryQuery, select }).data;
}

/** One person or agent by any id form `byId` answers; redraws only when that actor changes. */
export function useActor(id: string | null | undefined): Actor | undefined {
  const { data } = useQuery({ ...directoryQuery, select: (d) => (id ? d.byId[id] : undefined) });
  return data;
}

/** Everyone's identity, people first, then agents, and by every id form: the same object while only status lines
    change, so a page built from names and faces does not draw again on an agent's turn. */
export function useIdentities(): Identities | undefined {
  return useQuery({ ...directoryQuery, select: identitiesOf }).data;
}

/** One person or agent without their status line, by any id form `byId` answers; redraws only when who they are
    changes (a rename, a team move), never on their turn. `useWorking` gives the face its live mark. */
export function useActorIdentity(id: string | null | undefined): ActorIdentity | undefined {
  return useQuery({ ...directoryQuery, select: (d) => (id ? identitiesOf(d).byId[id] : undefined) }).data;
}

/** Whether names are still being read for the first time: until then a name is blank, never an id or a stand-in that the
    name then replaces. False once the read answered or failed. */
export function useNaming(): boolean {
  return useQuery({ ...directoryQuery, select: () => true }).isPending;
}

/** What `Avatar` draws of anyone, by any id form `byId` answers. Blank until the directory is read, so a face never opens
    with other letters or another colour; one the directory does not hold is `name`, else its id's words. */
export function useFace(id: string | null | undefined, name?: string | null): { kind: Actor['kind']; name: string; hue?: number; blank: boolean } {
  const who = useQuery({ ...directoryQuery, select: (d) => (id ? (identitiesOf(d).byId[id] ?? null) : null) }).data;
  return { kind: who?.kind ?? (id?.startsWith('bot:') ? 'agent' : 'person'), name: who?.name ?? (name || idWords(id ?? '')), hue: who?.hue, blank: who === undefined };
}

/** How many people and agents the directory holds. */
export function useActorCount(): number {
  return useQuery({ ...directoryQuery, select: actorCount }).data ?? 0;
}
const actorCount = (d: Directory) => d.actors.length;

/** Everyone: people first, then agents. */
export function useActors(): Actor[] {
  const { data } = useQuery({ ...directoryQuery, select: (d) => d.actors });
  return data ?? NONE;
}

/** The directory without what changes on every agent's turn (`working`, `status`): what the org chart is built from. */
export type DirectoryShape = Pick<Directory, 'actors' | 'teams'>;

// Module-level, so the query keeps its answer between draws, and structurally shared, so a status line's change
// (withStatus) answers the same object and nothing built from it is built again.
const shapeOf = (d: Directory): DirectoryShape => ({
  actors: d.actors.map(({ working: _working, status: _status, ...still }) => still),
  teams: d.teams,
});

/** Every person and agent, their names, teams and reporting lines; the same object while only status lines change. */
export function useDirectoryShape(): DirectoryShape | undefined {
  return useQuery({ ...directoryQuery, select: shapeOf }).data;
}

/** The directory's read once it failed with nothing to show: what a list built from it says instead of standing blank. */
export function useDirectoryFault() {
  const { isLoadingError, error, refetch } = useQuery(directoryQuery);
  return isLoadingError ? { error, refetch } : undefined;
}

/* Who runs a turn now, for the faces: one listener on the query cache for the whole page, not one query observer per
   face (two hundred on a big team, each running its select on every status line). A status line tells only the faces
   of the agent whose flag flipped. It reads the cache alone: the shell's own directory read fills it. */
interface WorkingStore {
  held: Directory | undefined;
  faces: Map<string, Set<() => void>>;
}
const workingStores = new WeakMap<QueryClient, WorkingStore>();
const DIRECTORY_HASH = hashKey(keys.directory());
const isWorking = (d: Directory | undefined, id: string) => d?.byId[id]?.working === true;

function workingStore(client: QueryClient): WorkingStore {
  const had = workingStores.get(client);
  if (had) return had;
  const store: WorkingStore = { held: client.getQueryData<Directory>(keys.directory()), faces: new Map() };
  workingStores.set(client, store);
  client.getQueryCache().subscribe((e) => {
    if (e.query.queryHash !== DIRECTORY_HASH) return;
    const next = e.type === 'removed' ? undefined : (e.query.state.data as Directory | undefined);
    const was = store.held;
    if (next === was) return;
    store.held = next;
    for (const [id, fns] of store.faces) if (isWorking(was, id) !== isWorking(next, id)) for (const fn of [...fns]) fn();
  });
  return store;
}

/** Whether one agent runs a turn now: redraws only when that agent's flag changes. */
export function useWorking(id: string): boolean {
  const store = workingStore(useQueryClient());
  const subscribe = useCallback(
    (fn: () => void) => {
      const fns = store.faces.get(id) ?? new Set<() => void>();
      store.faces.set(id, fns);
      fns.add(fn);
      return () => {
        fns.delete(fn);
        if (!fns.size && store.faces.get(id) === fns) store.faces.delete(id);
      };
    },
    [store, id],
  );
  return useSyncExternalStore(subscribe, () => isWorking(store.held, id), () => false);
}
