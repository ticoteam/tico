import { pages as menuPages } from '@/actions/copy';
import { configQuery, directoryQuery, modulesOff, pageShown, queryClient, recentViewsNow, RECENT_VIEWS, type Actor } from '@/data';
import { pipelinesQuery, roadmapPipeline } from '@/features/tasks/routing';
import type { IconName } from '@/kit/Icon';
import * as copy from './copy';
import type { SearchHit } from './define';
import { faceOf } from './helpers';
import { empty, PEOPLE, readRecent, type Group, type Pill } from './results';

/* Search on a computer (under the title bar's search) shows columns to click through, not one list. With nothing
   typed: Recent (Recent views, then Search's own Recent, each view once), Go to (the menu's pages, a section's pages
   under it) and Team (people, then agents, by their faces). With words typed, under All: the kinds that found
   something side by side (resultColumns). A phone keeps the one list (results.ts empty and bestFirst). */

export const RECENT_COL = copy.recentCol;
export const GO_TO = copy.goTo;
export const TEAM = copy.team;

const ICONS: Record<string, IconName> = {
  tasks: 'tasks',
  calendar: 'calendar',
  threads: 'threads',
  updates: 'updates',
  company: 'company',
  library: 'library',
  settings: 'gear',
};

const goTo = (to: string, title: string, own?: string): SearchHit => {
  const icon = ICONS[to.split('/')[1] ?? ''];
  // "Company, Finance" is Finance by name: the column draws it so, under Company; a board says its own ("Design, Ops")
  const name = own ?? title.slice(title.lastIndexOf(', ') + 1).trim();
  return { key: `page:${to}`, title, name, ...(icon ? { lead: { icon } } : {}), run: { id: 'shell.goTo', input: { to } } };
};

/** A Go to row that is a page under a section ("Company, Finance"): the column shows its own name, set in. */
export const isSubPage = (h: SearchHit): boolean => !!h.name && h.name !== h.title;

export interface ColumnsInput {
  /** Recent views' rows (data/recentViews.ts) and Search's own Recent. */
  recent: Group[];
  /** The menu's pages: [path, name]. */
  pages: ReadonlyArray<readonly [string, string]>;
  /** The boards under Tasks, as the menu lists them (Roadmap at its own address). */
  pipelines: readonly { id: string; name: string; to?: string }[];
  /** Whether the menu shows a page ('company/finance'). */
  shown: (page: string) => boolean;
  actors: readonly Actor[];
}

/** The columns, each with something in it: Recent, Go to, Team. */
export function columnsOf(c: ColumnsInput): Group[] {
  // each place once already (empty() leaves out a Recent item that opens a view listed, Recent views a trail twice)
  const recent = c.recent.flatMap((g) => g.hits).slice(0, RECENT_VIEWS);

  const go: SearchHit[] = [];
  for (const [to, title] of c.pages) {
    if (!c.shown(to.slice(1))) continue;
    go.push(goTo(to, title));
    if (to === '/tasks') for (const p of c.pipelines) go.push(goTo(p.to ?? `/tasks/${encodeURIComponent(p.id)}`, `Tasks, ${p.name}`, p.name));
  }

  return [
    { name: RECENT_COL, hits: recent },
    { name: GO_TO, hits: go },
    { name: TEAM, hits: teamOf(c.actors) },
  ].filter((g) => g.hits.length);
}

/** A column: its rows top to bottom, in one or more parts, each under its own name. */
export interface Column {
  name: string;
  hits: SearchHit[];
  parts: Group[];
}

/** The most columns side by side. */
const MAX_COLS = 3;

/** With words typed, under All: People first when a teammate is found, then the other kinds by their best answer. Up
    to three kinds get a column each; past that, each remaining kind goes into the shortest column, each under its
    name, so every kind that found something stays near the top and in sight. */
export function resultColumns(pills: readonly Pill[], groups: readonly Group[]): Column[] {
  const by = new Map(pills.filter((p) => p.hits.length).map((p) => [p.group, p]));
  const order = [...(by.has(PEOPLE) ? [PEOPLE] : []), ...groups.map((g) => g.name).filter((n) => n !== PEOPLE && by.has(n))];
  const part = (n: string): Group => ({ name: by.get(n)!.label, hits: by.get(n)!.hits });
  const seed = order.slice(0, MAX_COLS);
  const cols: Column[] = seed.map((n) => {
    const p = part(n);
    return { name: p.name, hits: [...p.hits], parts: [p] };
  });
  for (const n of order.slice(MAX_COLS)) {
    const p = part(n);
    let best = cols[0]!;
    for (let i = 1; i < cols.length; i++) {
      const c = cols[i]!;
      if (c.hits.length + c.parts.length < best.hits.length + best.parts.length) best = c;
    }
    best.parts.push(p);
    best.hits.push(...p.hits);
    best.name = best.parts.map((r) => r.name).join(', ');
  }
  return cols;
}

const teams = new WeakMap<readonly Actor[], SearchHit[]>();

/** Team's rows, made once a directory read: the Assistant is Tico itself, no teammate; people first, then agents, each
    by name. */
export function teamOf(actors: readonly Actor[]): SearchHit[] {
  let rows = teams.get(actors);
  if (!rows) {
    rows = actors
      .filter((a) => !a.assistant)
      .toSorted((a, b) => Number(a.kind === 'agent') - Number(b.kind === 'agent') || a.name.localeCompare(b.name))
      .map((a) => ({
        key: a.id,
        title: a.name,
        lead: faceOf(a),
        run: { id: 'shell.goTo', input: { to: `/team/${encodeURIComponent(a.slug ?? a.id.slice(a.id.indexOf(':') + 1))}` } },
      }));
    teams.set(actors, rows);
  }
  return rows;
}

const NO_ACTORS: readonly Actor[] = [];

/** The columns from what the app holds now: no request is made (a list not read yet is left out until it is). */
export function columnsNow(): Group[] {
  const config = queryClient.getQueryData(configQuery.queryKey);
  const pipelines = queryClient.getQueryData(pipelinesQuery.queryKey) ?? [];
  const directory = queryClient.getQueryData(directoryQuery.queryKey);
  const boards = [
    ...pipelines.map((p) => ({ id: p.id, name: p.name })),
    ...(roadmapPipeline(pipelines) ? [{ id: 'roadmap', name: 'Roadmap', to: '/roadmap' }] : []),
  ];
  return columnsOf({
    recent: empty(recentViewsNow(), readRecent()),
    pages: menuPages,
    pipelines: boards,
    shown: pageShown(modulesOff(config)),
    actors: directory?.actors ?? NO_ACTORS,
  });
}

/** Where an arrow key goes over the columns: up and down within a column (round), left and right to the next column
    (round) at the same row, or its last where it is shorter. From nothing picked, the first column's first row (its
    last for up). `lengths` are the columns' row counts, none empty. */
export function moveIn(lengths: readonly number[], at: { col: number; row: number } | null, key: string): { col: number; row: number } | null {
  if (!lengths.length) return null;
  if (!at) return { col: 0, row: key === 'ArrowUp' ? lengths[0]! - 1 : 0 };
  const n = lengths[at.col]!;
  if (key === 'ArrowDown') return { col: at.col, row: (at.row + 1) % n };
  if (key === 'ArrowUp') return { col: at.col, row: (at.row + n - 1) % n };
  const step = key === 'ArrowRight' ? 1 : key === 'ArrowLeft' ? -1 : 0;
  if (!step) return at;
  const col = (at.col + step + lengths.length) % lengths.length;
  return { col, row: Math.min(at.row, lengths[col]! - 1) };
}
