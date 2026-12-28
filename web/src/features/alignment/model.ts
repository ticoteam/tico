import { bySavedPlace, type Actor, type Directory } from '@/data';
import type { TreeGoal } from '@/features/company/exports';
import type { Update } from '@/features/threads/exports';

/* Alignment's shape, apart from drawing: the org chart (as the server places each one, `org_parent`) as rows, each teammate's live goals and newest
   update, and the filters (My team or All, Yellow & red, Search). */

export type Colour = 'green' | 'yellow' | 'red';
export const COLOURS: readonly Colour[] = ['green', 'yellow', 'red'];
export const COLOUR_NAME: Record<Colour, string> = { green: 'Green', yellow: 'Yellow', red: 'Red' };
/** A tap on the dot: green, yellow, red, and around; an uncoloured goal starts at green. */
export const nextColour = (c: string | null | undefined): Colour => (c === 'green' ? 'yellow' : c === 'yellow' ? 'red' : 'green');
export const isColour = (c: string | null | undefined): c is Colour => c === 'green' || c === 'yellow' || c === 'red';

/** The cadences the tag offers, in hours: a bot's update is due once that long has passed since its last one; 0 is off. */
export const CADENCES = [1, 4, 6, 12, 24, 72, 168, 336, 720, 0] as const;
export const cadenceLabel = (hours: number) => (hours === 0 ? 'Off' : hours % 24 ? `${hours}-hour` : `${hours / 24}-day`);
/** The same, as a sentence's words: "every 4 hours", "every 7 days", "off". */
export const cadenceWords = (hours: number) =>
  hours === 0 ? 'off' : hours % 24 ? (hours === 1 ? 'every hour' : `every ${hours} hours`) : hours === 24 ? 'every day' : `every ${hours / 24} days`;

export const COMPANY = 'company';
const ENDED = new Set(['done', 'dropped']);
export const isLive = (g: TreeGoal) => !ENDED.has(g.status ?? '');
const byRank = (a: TreeGoal, b: TreeGoal) => (a.rank ?? 1e9) - (b.rank ?? 1e9) || a.created_at.localeCompare(b.created_at);

/** The company's own live goals, in rank order: the strip over the chart. */
export const companyGoals = (goals: readonly TreeGoal[]) => goals.filter((g) => g.owner_id === COMPANY && isLive(g)).sort(byRank);

/** Each teammate's live goals in rank order, keyed by the directory's id for the owner (a goal may name an agent by
    slug or by id). */
export function goalsByOwner(goals: readonly TreeGoal[], dir: Pick<Directory, 'byId'> | undefined): Map<string, TreeGoal[]> {
  const out = new Map<string, TreeGoal[]>();
  for (const g of goals) {
    if (g.owner_id === COMPANY || !isLive(g)) continue;
    const owner = dir?.byId[g.owner_id]?.id ?? g.owner_id;
    out.set(owner, [...(out.get(owner) ?? []), g]);
  }
  for (const list of out.values()) list.sort(byRank);
  return out;
}

/** An update's author as an actor id: an agent's update names it bare. */
export const authorOf = (u: Pick<Update, 'bot'>) => (u.bot.includes(':') ? u.bot : `bot:${u.bot}`);
/** The key the feed gives an author's cadence under: a bot's bare id. */
export const bareId = (actor: string) => (actor.startsWith('bot:') ? actor.slice(4) : actor);

/** Each author's newest update, keyed by the directory's id for the author. The feed is newest first. */
export function latestByAuthor(updates: readonly Update[], dir: Pick<Directory, 'byId'> | undefined): Map<string, Update> {
  const out = new Map<string, Update>();
  for (const u of updates) {
    if (u.archived) continue;
    const a = authorOf(u);
    const id = dir?.byId[a]?.id ?? a;
    if (!out.has(id)) out.set(id, u);
  }
  return out;
}

export interface OrgRow {
  actor: Actor;
  depth: number;
  /** The managers above it, nearest last. */
  above: string[];
  /** How many report to it directly. */
  reports: number;
}

/** Who is on the chart: people and agents, not the Assistant, not an archived agent. */
const onChart = (a: Actor) => !a.assistant && a.lifecycle !== 'archived';
const order = (a: Actor, b: Actor) => (a.kind === b.kind ? a.name.localeCompare(b.name) : a.kind === 'person' ? -1 : 1);

/** Whom a teammate hangs under: the server's placing (`orgParent`: an archived manager skipped, an agent with no
    manager of its own under its team's lead or the founder), else, from a directory that does not say, `reportsTo`. */
const upOf = (a: Actor) => (a.orgParent !== undefined ? a.orgParent : a.reportsTo);

/** The chart top down: each teammate under the one they hang under on the server's chart, in the order someone saved
    for that manager's reports, else people before agents, then by name. Someone whose manager is not on the chart starts a branch of their own. */
export function orgRows(actors: readonly Actor[]): OrgRow[] {
  const shown = actors.filter(onChart);
  const ids = new Set(shown.map((a) => a.id));
  const kids = new Map<string, Actor[]>();
  for (const a of shown) {
    const raw = upOf(a);
    const up = raw && ids.has(raw) && raw !== a.id ? raw : '';
    kids.set(up, [...(kids.get(up) ?? []), a]);
  }
  const out: OrgRow[] = [];
  const seen = new Set<string>();
  const walk = (up: string, depth: number, above: string[]) => {
    const placed = bySavedPlace(up);
    for (const a of [...(kids.get(up) ?? [])].sort((x, y) => placed(x, y) || order(x, y))) {
      if (seen.has(a.id)) continue; // a loop in reports_to draws each teammate once
      seen.add(a.id);
      out.push({ actor: a, depth, above, reports: kids.get(a.id)?.length ?? 0 });
      walk(a.id, depth + 1, [...above, a.id]);
    }
  };
  walk('', 0, []);
  // a loop in the chart leaves its teammates unreached: the first of them starts a branch at the top
  for (const a of shown.filter((x) => !seen.has(x.id)).sort(order)) {
    if (seen.has(a.id)) continue;
    seen.add(a.id);
    out.push({ actor: a, depth: 0, above: [], reports: kids.get(a.id)?.length ?? 0 });
    walk(a.id, 1, [a.id]);
  }
  return out;
}

/** My team: the viewer and everyone under them. With no one under them, the viewer and the teammates who share their
    manager, so the page is never blank; a viewer not on the chart (a company owner with no seat) sees everyone. */
export function myTeam(rows: readonly OrgRow[], me: string | undefined): Set<string> {
  const mine = rows.find((r) => r.actor.id === me);
  if (!mine) return new Set(rows.map((r) => r.actor.id));
  const under = rows.filter((r) => r.above.includes(mine.actor.id));
  if (under.length) return new Set([mine.actor.id, ...under.map((r) => r.actor.id)]);
  const up = mine.above.at(-1);
  return new Set(rows.filter((r) => r.above.at(-1) === up).map((r) => r.actor.id));
}

/** A goal is at risk when its colour is yellow or red, or, uncoloured, its latest check-in says so. */
export const atRisk = (g: TreeGoal) => g.status === 'yellow' || g.status === 'red' || (!isColour(g.status) && (g.checkin?.signal === 'at_risk' || g.checkin?.signal === 'off_track'));

export interface Shown {
  row: OrgRow;
  /** Drawn only as the way to a teammate who matches: muted, its goals hidden. */
  context: boolean;
}

export interface Filters {
  scope: 'team' | 'all';
  risk: boolean;
  words: string;
  folded: ReadonlySet<string>;
}

/** The rows to draw. Filtering (Yellow & red, Search) keeps the teammates that match and the managers above them as
    context, and opens every branch; otherwise a folded manager hides everyone under it. */
export function shownRows(rows: readonly OrgRow[], f: Filters, team: ReadonlySet<string>, goals: ReadonlyMap<string, TreeGoal[]>, latest: ReadonlyMap<string, Update>): Shown[] {
  const scoped = f.scope === 'all' ? rows : rows.filter((r) => team.has(r.actor.id));
  const words = f.words.trim().toLowerCase();
  if (!f.risk && !words) return scoped.filter((r) => !r.above.some((m) => f.folded.has(m))).map((row) => ({ row, context: false }));
  const has = (s: string | null | undefined) => !!s && s.toLowerCase().includes(words);
  const hit = (r: OrgRow) => {
    const mine = goals.get(r.actor.id) ?? [];
    if (f.risk && !mine.some(atRisk)) return false;
    if (!words) return true;
    const u = latest.get(r.actor.id);
    return has(r.actor.name) || mine.some((g) => has(g.title)) || has(u?.headline) || has(u?.body);
  };
  const keep = new Set<string>();
  const context = new Set<string>();
  for (const r of scoped)
    if (hit(r)) {
      keep.add(r.actor.id);
      for (const m of r.above) context.add(m);
    }
  return scoped.filter((r) => keep.has(r.actor.id) || context.has(r.actor.id)).map((row) => ({ row, context: !keep.has(row.actor.id) }));
}

/** A list a goal can be handed to (Move to): its owner, as the menu names it, and its goals top to bottom. */
export interface MoveTarget {
  owner: string;
  name: string;
  order: readonly string[];
}

/** The lists the viewer may put goals in, so may hand a goal to: the company's for its owner, and each teammate the
    viewer is or sits above (`mayArrange`), in chart order. A goal goes last, so no goal already there moves. */
export function moveTargets(rows: readonly OrgRow[], goals: ReadonlyMap<string, TreeGoal[]>, company: readonly TreeGoal[], mayArrange: (row: OrgRow | null) => boolean): MoveTarget[] {
  const ids = (list: readonly TreeGoal[] | undefined) => (list ?? []).map((g) => g.id);
  const out: MoveTarget[] = mayArrange(null) ? [{ owner: COMPANY, name: 'Company', order: ids(company) }] : [];
  for (const r of rows) if (mayArrange(r)) out.push({ owner: r.actor.id, name: r.actor.name, order: ids(goals.get(r.actor.id)) });
  return out;
}

/** A goal's place after a drop or Alt+Arrow: `list` with `gid` taken out and put before `before` (or last). */
export function placeGoal(list: readonly string[], gid: string, before: string | null): string[] {
  const rest = list.filter((id) => id !== gid);
  const at = before ? rest.indexOf(before) : -1;
  return at < 0 ? [...rest, gid] : [...rest.slice(0, at), gid, ...rest.slice(at)];
}

/** Alt+ArrowUp / Alt+ArrowDown: the goal one place up or down its list, or null at an end. */
export function stepGoal(list: readonly string[], gid: string, dir: -1 | 1): string[] | null {
  const i = list.indexOf(gid);
  const j = i + dir;
  if (i < 0 || j < 0 || j >= list.length) return null;
  const out = [...list];
  [out[i], out[j]] = [out[j]!, out[i]!];
  return out;
}

/** When an update was last written: its edit, else its post. */
export const updateAt = (u: Pick<Update, 'updated_at' | 'created_at'>) => u.updated_at ?? u.created_at;

/** An update is overdue once its cadence (on) has passed since it was written; off is never overdue, and no update
    yet is not overdue but missing. */
export function isOverdue(u: Pick<Update, 'updated_at' | 'created_at'> | undefined, everyHours: number | undefined, now = Date.now()): boolean {
  if (!u || !everyHours) return false;
  const at = Date.parse(updateAt(u));
  return Number.isFinite(at) && now - at > everyHours * 3_600_000;
}
