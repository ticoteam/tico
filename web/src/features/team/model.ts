// Pure rules for the teammate pages: which teammate an address names, who manages a team, the model line, the figures.
import type { Actor, Directory } from '@/data';
import type { AgentFile, AgentRow, Change, Group, Learned, Model, PersonRow, Run, Runtime, SlackThread } from './queries';

/** A team address key uses the directory's team name and a prefix reserved for teams. */
export const teamSlug = (name: string) => `team:${name}`;

/** A seat's address part: `seat:<id>`. Only a seat with a cloud agent request has a page (its Connecting page). */
export const SEAT_PREFIX = 'seat:';
export const seatHref = (seat: string) => `/team/${encodeURIComponent(SEAT_PREFIX + seat)}`;

/** Who a seat reports to, as a directory id: a person (`human:<id>`) or an agent (its bare bot id). A seat over it
    (`seat:<id>`) has no face. */
export const seatBoss = (reportsTo: string | undefined) =>
  !reportsTo || reportsTo.startsWith(SEAT_PREFIX) ? null : reportsTo.startsWith('human:') ? reportsTo : `bot:${reportsTo}`;

/** The Connecting steps a request has reached: being filed or filed is the first, then building, then ready. */
export function connectStep(steps: readonly string[], state: string | undefined): number {
  const at = steps.indexOf(state === 'filing' ? 'requested' : (state ?? ''));
  return Math.max(0, at);
}

const legacyTeamSlug = (name: string) =>
  name
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-|-$/g, '');

export type Who =
  | { kind: 'agent'; actor: Actor }
  | { kind: 'person'; actor: Actor }
  | { kind: 'team'; group: Group };

/** `/team/<who>`: an agent's slug, a person's id, or a team name key, with old team links still accepted. */
export function resolveWho(who: string, dir: Directory | undefined, groups: readonly Group[] | undefined): Who | null {
  if (who.startsWith('team:')) {
    const group = groups?.find((g) => teamSlug(g.name) === who);
    return group ? { kind: 'team', group } : null;
  }
  const actor = dir?.byId[who] ?? dir?.byId[`human:${who}`] ?? dir?.byId[`bot:${who}`];
  if (actor) return actor.kind === 'agent' ? { kind: 'agent', actor } : { kind: 'person', actor };
  const group = groups?.find((g) => g.id === who || legacyTeamSlug(g.name) === who);
  return group ? { kind: 'team', group } : null;
}

/** The address of a teammate's page. */
export const whoHref = (a: Pick<Actor, 'id' | 'kind' | 'slug'>) =>
  `/team/${encodeURIComponent(a.kind === 'agent' && a.slug ? a.slug : a.id.slice(a.id.indexOf(':') + 1))}`;

/** The id inside an actor id: an agent's bot id (a uuid for newer agents, not its slug) or a person's id. */
export const bareId = (actor: string) => actor.slice(actor.indexOf(':') + 1);

/** A team's members as actor ids (`human:<id>`, `bot:<bot id>`): groups list agents by bot id, not slug. */
export const memberIds = (g: Pick<Group, 'people' | 'bots'>) => [...g.people.map((p) => `human:${p}`), ...g.bots.map((b) => `bot:${b}`)];

/**
 * A team's manager: its lead when one is set; otherwise the teammate most of its members report to, when that one is in
 * the team (ui/app team pages took the same vote). An actor id, or null.
 */
export function managerOf(group: Group, agents: readonly AgentRow[], people: readonly PersonRow[]): string | null {
  if (group.lead) return group.lead.replace(/^person:/, 'human:');
  // reports_to holds a bare bot id or person id.
  const actorOf = (id: string) => (agents.some((a) => a.id === id) ? `bot:${id}` : `human:${id}`);
  const members = new Set(memberIds(group));
  const votes = new Map<string, number>();
  for (const a of agents) if (group.bots.includes(a.id) && a.reports_to) votes.set(actorOf(a.reports_to), (votes.get(actorOf(a.reports_to)) ?? 0) + 1);
  for (const p of people) if (group.people.includes(p.id) && p.reports_to) votes.set(actorOf(p.reports_to), (votes.get(actorOf(p.reports_to)) ?? 0) + 1);
  let best: string | null = null;
  let most = 0;
  for (const [k, n] of votes) if (members.has(k) && n > most) [best, most] = [k, n];
  return best;
}

/** The team a teammate is in: its group. `id` is a bot id or a person id. */
export const teamOf = (groups: readonly Group[], kind: 'agent' | 'person', id: string) =>
  groups.find((g) => (kind === 'agent' ? g.bots : g.people).includes(id));

export interface OwnedStage {
  pipelineId: string;
  pipelineName: string;
  stageId: string;
  stageName: string;
}

export interface ManagedPipeline {
  id: string;
  name: string;
}

type OwnershipPipeline = {
  id: string;
  name: string;
  manager?: string | null;
  stages: readonly { id: string; name: string; owner?: string | null }[];
};

const matchesAgent = (who: string | null | undefined, actorId: string, slug: string): boolean => {
  if (!who) return false;
  const bare = bareId(actorId);
  return who === actorId || who === bare || who === slug || who === `bot:${slug}`;
};

/** Pipelines this agent manages (derived from each pipeline's manager). */
export function managedPipelines(pipelines: readonly OwnershipPipeline[], actorId: string, slug: string): ManagedPipeline[] {
  return pipelines.filter((p) => matchesAgent(p.manager, actorId, slug)).map((p) => ({ id: p.id, name: p.name }));
}

/** Stages this agent owns (derived from each stage's owner). */
export function ownedStages(pipelines: readonly OwnershipPipeline[], actorId: string, slug: string): OwnedStage[] {
  const out: OwnedStage[] = [];
  for (const p of pipelines) {
    for (const s of p.stages) {
      if (matchesAgent(s.owner, actorId, slug)) {
        out.push({ pipelineId: p.id, pipelineName: p.name, stageId: s.id, stageName: s.name });
      }
    }
  }
  return out;
}

/** A pipeline's hue (0-360) in the avatar palette, from its id: the same id always gets the same colour, so a stage
    wears its pipeline's. */
export const pipelineHue = (id: string) => {
  let h = 0;
  for (let i = 0; i < id.length; i++) h = (h * 31 + id.charCodeAt(i)) % 360;
  return h;
};

/** One thing an agent owns, as its icon on the agent's card: a pipeline it manages, or a stage it owns. */
export interface OwnedThing {
  kind: 'pipeline' | 'stage';
  key: string;
  /** "Docs" for a pipeline, "Bot QA in Release" for a stage: its tooltip, accessible name and pill words. */
  label: string;
  /** The letter on its icon: the first of the pipeline's or the stage's name. */
  glyph: string;
  /** Its pipeline's hue. */
  hue: number;
  href: string;
}

const glyphOf = (name: string) => (name.trim()[0] ?? '?').toUpperCase();

/** What an agent owns, as one list: the pipelines it manages first, then the stages it owns, each in pipeline order. A
    pipeline it only owns stages in is not a pipeline of its own here. */
export function ownedThings(pipelines: readonly OwnershipPipeline[], actorId: string, slug: string): OwnedThing[] {
  const things: OwnedThing[] = managedPipelines(pipelines, actorId, slug).map((p) => ({
    kind: 'pipeline',
    key: `p:${p.id}`,
    label: p.name,
    glyph: glyphOf(p.name),
    hue: pipelineHue(p.id),
    href: `/tasks/${encodeURIComponent(p.id)}?panel=pipeline`,
  }));
  for (const s of ownedStages(pipelines, actorId, slug))
    things.push({
      kind: 'stage',
      key: `s:${s.pipelineId}:${s.stageId}`,
      label: `${s.stageName} in ${s.pipelineName}`,
      glyph: glyphOf(s.stageName),
      hue: pipelineHue(s.pipelineId),
      href: `/tasks/${encodeURIComponent(s.pipelineId)}?panel=${encodeURIComponent(`stage:${s.stageId}`)}`,
    });
  return things;
}

const cap = (s: string) => s.charAt(0).toUpperCase() + s.slice(1);
const CLAUDE = new Set(['opus', 'sonnet', 'haiku', 'fable']);
/** The server names models in lower case ("opus 5.5", "gpt 6.2 sol"); on screen they read "Claude Opus 5.5" and
    "GPT 6.2 Sol" (rules.md). A name already in capitals is left as it is. */
export function modelName(label: string | null | undefined): string {
  if (!label) return '';
  if (/[A-Z]/.test(label)) return label;
  const words = label.split(' ').map((w) => (w === 'gpt' ? 'GPT' : cap(w)));
  return CLAUDE.has(label.split(' ')[0] ?? '') ? `Claude ${words.join(' ')}` : words.join(' ');
}
const EFFORT: Record<string, string> = { xhigh: 'XHigh' };
export const effortLabel = (e: string | null | undefined) => (e ? (EFFORT[e] ?? cap(e)) : 'Default');

type PickModel = { id: string; provider?: string; harnesses?: readonly string[]; deprecated?: boolean };
type PickHarness = { id: string; offered?: boolean; external?: boolean };

/**
 * What a model picker offers from GET /api/v2/models: models not deprecated whose provider is on (or names none) and
 * that a listed harness runs, and the harnesses that run at least one of them. A harness the team no longer offers
 * (`offered: false`) is listed only as `keep.harness`, the one the agents being changed are already on; `keep.model`
 * stays listed too. `managed` leaves out external harnesses, for picks that move agents Tico runs.
 */
export function pickable<M extends PickModel, H extends PickHarness>(
  data: { models?: readonly M[]; harnesses?: readonly H[]; enabled_providers?: readonly string[] } | undefined,
  keep: { harness?: string; model?: string; managed?: boolean } = {},
): { models: M[]; harnesses: H[] } {
  const on = data?.enabled_providers;
  const listed = (data?.harnesses ?? []).filter((h) => (h.offered !== false || h.id === keep.harness) && !(keep.managed && h.external));
  const runs = (m: M) => !m.harnesses || m.harnesses.some((h) => listed.some((x) => x.id === h));
  const models = (data?.models ?? []).filter(
    (m) => m.id === keep.model || (!m.deprecated && (!on || !m.provider || on.includes(m.provider)) && runs(m)),
  );
  const harnesses = listed.filter((h) => models.some((m) => !m.harnesses || m.harnesses.includes(h.id)));
  return { models, harnesses };
}

const SEMVER = /(\d+)\.(\d+)\.(\d+)(?:-[0-9A-Za-z.-]+)?/;

/**
 * A Codex model the computer's Codex is too old for (T3 Code codexModelCatalog.ts): its `codex_min_version` is above
 * the installed Codex. Undefined when it runs there or when there is nothing to compare. Unlike T3, whose list comes
 * from the installed Codex itself, the runner's Codex model list (readiness `models`) is read from models_cache.json,
 * which names neither the Codex version nor the login that wrote it, so it never clears the mark.
 */
export function needsNewerCodex(model: Pick<Model, 'id' | 'codex_min_version'>, codex: Runtime | undefined): { min: string; installed: string } | undefined {
  const min = SEMVER.exec(model.codex_min_version ?? '');
  const have = SEMVER.exec(codex?.version ?? '');
  if (!min || !have) return undefined;
  const step = [1, 2, 3].map((i) => Number(have[i]) - Number(min[i])).find((d) => d !== 0) ?? 0;
  // The same x.y.z: a prerelease comes before its release, as semver orders them.
  const older = step < 0 || (step === 0 && have[0].includes('-') && !min[0].includes('-'));
  return older ? { min: min[0], installed: have[0] } : undefined;
}

/**
 * The effort a model pick starts at: the agent's saved effort when it picks its saved model back, else the model's
 * default from GET /api/v2/models (a Codex plan's own default there), else Default.
 */
export function startEffort(
  m: { id: string; efforts?: readonly string[]; default_effort?: string } | undefined,
  saved: { model?: string; effort?: string | null } = {},
): string {
  const takes = m?.efforts ?? [];
  if (m && m.id === saved.model && saved.effort && takes.includes(saved.effort)) return saved.effort;
  return m?.default_effort && takes.includes(m.default_effort) ? m.default_effort : '';
}

/**
 * The harness a model pick sends for an agent on `own` (its harness; older rows: its runtime): none when the model
 * runs there (the agent stays put), else the model's first harness still offered, else its first.
 */
export function routeTo(runs: readonly string[] | undefined, own: string, harnesses: readonly PickHarness[] = []): string | undefined {
  if (!runs?.length || runs.includes(own)) return undefined;
  return runs.find((h) => harnesses.some((c) => c.id === h && c.offered !== false)) ?? runs[0];
}

/** "Opus 5.5, High": the model it runs and its effort, as the server resolved them. */
export function modelLine(row: Pick<AgentRow, 'model' | 'resolved_model' | 'resolved_model_label' | 'reasoning_effort' | 'resolved_effort'>, models?: readonly Model[]) {
  const id = row.resolved_model || row.model;
  const label = models?.find((m) => m.id === id)?.label ?? row.resolved_model_label ?? id;
  if (!label) return '';
  return `${modelName(label)}, ${effortLabel(row.reasoning_effort || null)}`;
}

/* ---------------------------------------------------------------- figures */

export const startOfDay = (now: Date) => new Date(now.getFullYear(), now.getMonth(), now.getDate());
/** Monday. */
export const startOfWeek = (now: Date) => {
  const d = startOfDay(now);
  d.setDate(d.getDate() - ((d.getDay() + 6) % 7));
  return d;
};
export const startOfMonth = (now: Date) => new Date(now.getFullYear(), now.getMonth(), 1);

const runAt = (r: Run) => r.finished_at ?? r.last_event_at ?? null;

/** Turns since midnight and spend since the first of the month, from its newest runs. */
export function runFigures(runs: readonly Run[], now: Date) {
  const day = startOfDay(now).getTime();
  const month = startOfMonth(now).getTime();
  let turns = 0;
  let spend = 0;
  for (const r of runs) {
    const at = runAt(r);
    const t = at ? new Date(at).getTime() : NaN;
    if (t >= day) turns++;
    if (t >= month) spend += r.cost_usd ?? 0;
  }
  return { turns, spend };
}

/* ---------------------------------------------------------------- history */

export interface HistLine {
  key: string;
  kind: 'run' | 'set' | 'learn';
  title: string;
  at: string;
  /** A stopped run: its pill. */
  bad?: string;
  live?: boolean;
  dur?: string;
  cost?: number;
  /** A run's task, or the task something was learned on. */
  task?: string;
  /** Where it was learned: that task's title. */
  from?: string;
}

/** "8m", "1h 12m". */
export function fmtDuration(s: number | null | undefined): string {
  if (!s || s < 0) return '';
  const m = Math.round(s / 60);
  if (m < 1) return `${Math.round(s)}s`;
  if (m < 60) return `${m}m`;
  return m % 60 ? `${Math.floor(m / 60)}h ${m % 60}m` : `${Math.floor(m / 60)}h`;
}

const FIELD: Record<string, string> = {
  model: 'Model changed',
  definition: 'Profile changed',
  instructions: 'Instructions changed',
  rules: 'Rules changed',
  machine: 'Computer changed',
  tools: 'Tools changed',
};

const GOOD = new Set(['success', 'succeeded', 'done', 'ok', 'completed', '']);

/** What it did, what changed in its settings and what it learned, as one list, newest first. */
export function historyOf(runs: readonly Run[], learned: readonly Learned[], changes: readonly Change[]): HistLine[] {
  const out: HistLine[] = [];
  for (const r of runs) {
    const at = runAt(r);
    if (!at && r.state !== 'running') continue;
    const live = r.state === 'running';
    out.push({
      key: `run:${r.id}`,
      kind: 'run',
      title: r.issue ? `Task ${r.issue}` : 'Chat turn',
      at: at ?? new Date().toISOString(),
      live,
      bad: !live && r.outcome && !GOOD.has(r.outcome) ? 'Stopped' : undefined,
      dur: fmtDuration(r.duration_s),
      cost: r.cost_usd ?? undefined,
      task: r.issue ?? undefined,
    });
  }
  for (const c of changes) out.push({ key: `set:${c.id}`, kind: 'set', title: FIELD[c.field] ?? 'Settings changed', at: c.created_at });
  for (const l of learned)
    out.push({ key: `learn:${l.sha}`, kind: 'learn', title: l.subject, at: l.when, task: l.source?.task, from: l.source?.title });
  return out.sort((a, b) => Date.parse(b.at) - Date.parse(a.at));
}

/* ---------------------------------------------------------------- computers */

export const GB = 1024 ** 3;

/** "Online", "Offline since 10:41 AM" and the disk, as the status line's short facts. */
export function computerStatus(
  c: { online: boolean; last_seen_at?: string | null; readiness?: { disk?: { free_bytes?: number; total_bytes?: number } } | null },
  fmtTime: (d: Date) => string,
): string[] {
  const out = [c.online ? 'Online' : c.last_seen_at ? `Offline since ${fmtTime(new Date(c.last_seen_at))}` : 'Offline'];
  const disk = c.readiness?.disk;
  if (disk?.total_bytes) {
    const used = Math.round((disk.total_bytes - (disk.free_bytes ?? 0)) / GB);
    out.push(`Disk ${used} of ${Math.round(disk.total_bytes / GB)} GB`);
  }
  return out;
}

/* ---------------------------------------------------------------- what it learned: decisions and dreams */

export interface Decision {
  key: string;
  title: string;
  /** Its day, YYYY-MM-DD, or '' when it has none. */
  on: string;
  /** The whole entry, for the row's hover. */
  text: string;
}

const MONTHS = ['jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec'];

/**
 * The entries of `memory/decisions.md`, newest first (ui bot-learnings learnNewestFirst): each top-level `- ` item,
 * dated by its `added:`, a date at its start, or its `## ` heading's date. Agents append at the bottom; an undated
 * entry stays with the dated one above it, and undated ones before every dated one stay first.
 */
export function decisionsOf(text: string): Decision[] {
  const year = (text.match(/\b20\d\d(?=-\d\d-\d\d\b)/g) ?? []).sort().pop() ?? '';
  const when = (t: string): string => {
    const iso = /\b(20\d\d-\d\d-\d\d)\b/.exec(t);
    if (iso) return iso[1] ?? '';
    const md = year ? /\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.? (\d{1,2})\b/i.exec(t) : null;
    return md ? `${year}-${String(MONTHS.indexOf((md[1] ?? '').toLowerCase()) + 1).padStart(2, '0')}-${(md[2] ?? '').padStart(2, '0')}` : '';
  };
  const items: { lines: string[]; head: string }[] = [];
  let head = '';
  let fence = false;
  let cur: { lines: string[]; head: string } | null = null;
  for (const line of text.split('\n')) {
    if (/^\s*(```|~~~)/.test(line)) fence = !fence;
    if (!fence && /^## /.test(line)) {
      head = when(line);
      cur = null;
    } else if (!fence && /^[-*] /.test(line)) {
      cur = { lines: [line], head };
      items.push(cur);
    } else if (cur && (fence || /^\s+\S/.test(line))) cur.lines.push(line);
    else if (line.trim()) cur = null;
  }
  const rows = items.map((it, i): Decision => {
    const first = (it.lines[0] ?? '').replace(/^[-*]\s+/, '');
    const all = it.lines.join('\n');
    const on = /added:\s*(20\d\d-\d\d-\d\d)/.exec(all)?.[1] ?? (when(first.slice(0, 16)) || it.head);
    const title = first
      .replace(/^\W{0,3}(20\d\d-\d\d-\d\d|(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.? \d{1,2})\W{0,3}\s*[:—–-]?\s*/i, '')
      .replace(/\*\*|__|`/g, '')
      .trim();
    return { key: `d${i}`, title: title || first, on, text: all.replace(/^[-*]\s+/, '').trim() };
  });
  const groups: { on: string; rows: Decision[] }[] = [];
  for (const r of rows) {
    const last = groups[groups.length - 1];
    if (r.on || !last) groups.push({ on: r.on, rows: [r] });
    else last.rows.push(r);
  }
  const lead = groups[0] && !groups[0].on ? (groups.shift()?.rows ?? []) : [];
  groups.sort((a, b) => b.on.localeCompare(a.on));
  return [...lead, ...groups.flatMap((g) => g.rows)];
}

/** A dream's question as cards to answer: numbered questions ("1. …", "2) …") one each, anything else one card. */
export function dreamCards(text: string): { n: string; text: string }[] {
  const lines = text.split('\n');
  const parts: { n: string; lines: string[] }[] = [];
  const lead: string[] = [];
  for (const line of lines) {
    const m = /^\s*(?:\*\*)?(\d{1,2})[.)](?:\*\*)?\s+(.*)$/.exec(line);
    if (m) parts.push({ n: m[1] ?? '', lines: [m[2] ?? ''] });
    else if (parts.length) parts[parts.length - 1]?.lines.push(line);
    else lead.push(line);
  }
  if (parts.length < 2) return [{ n: '', text: text.trim() }];
  const intro = lead.join('\n').trim();
  return parts.map((p, i) => ({ n: p.n, text: `${i === 0 && intro ? `${intro}\n\n` : ''}${p.lines.join('\n').trim()}` }));
}

/** The answers as one reply, numbered to match the questions. */
export const dreamReply = (cards: { n: string }[], answers: string[]) =>
  cards.length === 1 ? (answers[0] ?? '').trim() : cards.map((c, i) => `${c.n}. ${(answers[i] ?? '').trim() || 'No answer'}`).join('\n');

/* ---------------------------------------------------------------- its files */

/** A file's name as the old widget showed it: a stored file's own name when the title is "folder/name". */
export function fileName(f: Pick<AgentFile, 'title' | 'name' | 'locator'>): string {
  const title = f.title || f.name || '';
  if (f.locator === 'remote_link') return title;
  const name = f.name ?? '';
  return name && title.endsWith(`/${name}`) ? name : title;
}

const httpsOnly = (url: unknown): string => {
  try {
    return new URL(String(url)).protocol === 'https:' ? String(url) : '';
  } catch {
    return '';
  }
};

/**
 * Where a file opens: a stored file over the page (`view`), a Google file too, any other link at its provider over
 * https only; a file that never synced opens nowhere.
 */
export function fileOpen(f: Pick<AgentFile, 'locator' | 'open'>): { href: string; view: boolean } | null {
  const url = f.open?.url;
  if (typeof url !== 'string' || !url) return null;
  if (f.locator !== 'remote_link') return { href: url, view: true };
  const safe = httpsOnly(url);
  return safe ? { href: safe, view: /^https:\/\/(docs|drive)\.google\.com\//.test(safe) } : null;
}

/* ---------------------------------------------------------------- instructions, Slack */

const paras = (text: string) =>
  text
    .split(/\n\s*\n/)
    .map((p) => p.trim())
    .filter(Boolean);
const clip = (p: string) => {
  const line = p.split('\n')[0]!;
  return line.length > 80 ? `${line.slice(0, 79)}…` : line;
};

/**
 * What changed between two versions of an agent's instructions, as words Tico can act on: the one stretch of
 * paragraphs that differs (everything between the first and the last change), placed by the paragraph before it.
 * Null when nothing changed.
 */
export function instructionsChange(before: string, after: string): string | null {
  const a = paras(before);
  const b = paras(after);
  let s = 0;
  while (s < a.length && s < b.length && a[s] === b[s]) s++;
  let e = 0;
  while (e < a.length - s && e < b.length - s && a[a.length - 1 - e] === b[b.length - 1 - e]) e++;
  const was = a.slice(s, a.length - e).join('\n\n');
  const now = b.slice(s, b.length - e).join('\n\n');
  if (!was && !now) return null;
  if (!was) return `Add this ${s ? `after the paragraph that starts "${clip(a[s - 1]!)}"` : 'at the start'}:\n\n${now}`;
  if (!now) return `Remove this:\n\n${was}`;
  return `Replace this:\n\n${was}\n\nwith this:\n\n${now}`;
}

/** A Slack thread's line: its newest message's first line, else who it is with. */
export function slackTitle(t: Pick<SlackThread, 'messages' | 'display_name' | 'bot'>): string {
  const msgs = t.messages ?? [];
  for (let i = msgs.length - 1; i >= 0; i--) {
    const line = (msgs[i]?.body ?? '')
      .split('\n')
      .map((l) => l.replace(/^[#>*\-\s]+/, '').trim())
      .find(Boolean);
    if (line) return line;
  }
  return t.display_name || t.bot;
}
