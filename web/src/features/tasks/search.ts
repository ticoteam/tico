import { directoryQuery, queryClient } from '@/data';
import { defineSearch } from '@/search/define';
import { faceOf, fetchFor, HITS } from '@/search/helpers';
import { matches } from '@/search/results';
import { numberIn, pipelinesQuery, taskHitsQuery, type Due, type Filters, type Sort } from './queries';

/** Board and list are a pipeline's open tasks; Archived is its snoozed, done and closed ones. */
export type View = 'board' | 'list' | 'archived';

/** `tico-next:tasks.view.v1:<pipeline>`: the view each pipeline was last shown in (board or list, never Archived). */
export const VIEW_PREF = 'tasks.view.v1';
/** `tico-next:tasks.pipeline.v1`: the pipeline Tasks opened last, or All tasks' word. */
export const LAST_PREF = 'tasks.pipeline.v1';
/** What LAST_PREF holds when All tasks was the list opened last. */
export const ALL_TASKS = 'all';

/** An old pill's address (the tabs are gone): the board opens every stage's Snoozed, or Done or Closed, then drops it. */
export type PipelinePill = 'snoozed' | 'done' | 'closed';
const PILLS: readonly PipelinePill[] = ['snoozed', 'done', 'closed'];

/** The history state's key for the title search's Add opens the New task box with (`tasks.compose`). */
export const NEW_TITLE = 'newTitle';

/** What a pipeline's address holds: the view (when chosen), an old pill or stage to open, any inline editor panel, and the filters. */
export interface TasksSearch extends Filters {
  view?: View;
  pill?: PipelinePill;
  /** A stage to open (unfolded), then dropped from the address. */
  stage?: string;
  /** Inline editor SidePanel: `pipeline`, `new-pipeline`, or `stage:<stageId>`. */
  panel?: string;
  /** The New task box is up (search's "New task" opens it on the pipeline). */
  new?: 1;
}

const text = (v: unknown, max: number) => (typeof v === 'string' && v.trim() ? v.trim().slice(0, max) : undefined);
const actor = (v: unknown) => {
  const a = text(v, 120);
  return a && /^(human|bot):./.test(a) ? a : undefined;
};
const DUE: readonly Due[] = ['overdue', 'week', 'any'];

const panelOf = (v: unknown) => {
  const p = text(v, 130);
  if (!p) return undefined;
  if (p === 'pipeline' || p === 'new-pipeline') return p;
  if (p.startsWith('stage:') && p.length > 6) return p;
  return undefined;
};

/** `?view=board|list|archived&pill=snoozed|done|closed&stage=<id>&panel=pipeline|new-pipeline|stage:<id>&owner=bot:qa&waiting=human:1&asked=…&tag=ui&due=week&q=checkout&new=1`. */
export function validateTasksSearch(raw: Record<string, unknown>): TasksSearch {
  const out: TasksSearch = {};
  if (raw.view === 'board' || raw.view === 'list' || raw.view === 'archived') out.view = raw.view;
  if (PILLS.includes(raw.pill as PipelinePill)) out.pill = raw.pill as PipelinePill;
  else {
    const stage = text(raw.stage, 120);
    if (stage) out.stage = stage;
  }
  const panel = panelOf(raw.panel);
  if (panel) out.panel = panel;
  const owner = actor(raw.owner);
  if (owner) out.owner = owner;
  const waiting = actor(raw.waiting);
  if (waiting) out.waiting = waiting;
  const asked = actor(raw.asked);
  if (asked) out.asked = asked;
  const tag = text(raw.tag, 120);
  if (tag) out.tag = tag;
  if (DUE.includes(raw.due as Due)) out.due = raw.due as Due;
  const q = text(raw.q, 200);
  if (q) out.q = q;
  if (raw.new === 1 || raw.new === '1' || raw.new === true || raw.new === 'true') out.new = 1;
  return out;
}

/** What the Roadmap's address holds: the filters, and the task whose requesters are open. */
export interface RoadmapSearch extends Filters {
  /** A task's id: its Requesters dialog is open. */
  requesters?: string;
}

/** `?owner=…&requesters=<task id>`: the pipeline's filters, without its view or panel. */
export function validateRoadmapSearch(raw: Record<string, unknown>): RoadmapSearch {
  const { view: _view, new: _new, pill: _pill, stage: _stage, panel: _panel, ...filters } = validateTasksSearch(raw);
  const task = text(raw.requesters, 100);
  return task ? { ...filters, requesters: task } : filters;
}

/** The sort the list beside an open task keeps in its search (lib changeBoardSearch): Priority, Newest or Oldest; the
    board's order, the default, is none. A board's address never takes one. */
export const sortOf = (raw: Record<string, unknown>): Sort | undefined =>
  raw.sort === 'priority' || raw.sort === 'newest' || raw.sort === 'oldest' ? raw.sort : undefined;

export const filtersOf = ({ owner, waiting, asked, tag, due, q }: Filters): Filters => ({ owner, waiting, asked, tag, due, q });

/* ---------------------------------------------------------------- Cmd+K */

/** The pipelines by name, as the menu lists them under Tasks: each opens its board. */
export const pipelinesSearch = defineSearch({
  group: 'Pipelines',
  order: 15,
  find: async (q) => {
    if (!q.trim()) return [];
    const pipelines = await queryClient.ensureQueryData(pipelinesQuery);
    return pipelines
      .filter((p) => matches(p.name, q))
      .slice(0, HITS)
      .map((p) => ({ key: `pipeline:${p.id}`, title: p.name, lead: { icon: 'tasks' as const }, run: { id: 'tasks.open', input: { pipeline: p.id } } }));
  },
});

/** Tasks in any pipeline by title words, #N or the id a board shows (G35001), from the server's ranked search; each
    shows its stage and owner's face, and says whether it is finished and where it lives. */
export const tasksSearch = defineSearch({
  group: 'Tasks',
  order: 10,
  remote: true,
  find: async (q, signal) => {
    const words = q.trim().slice(0, 200);
    if (!words) return [];
    const id = numberIn(words);
    const [page, pipelines, directory] = await Promise.all([
      fetchFor(taskHitsQuery(words, HITS), signal),
      queryClient.ensureQueryData(pipelinesQuery).catch(() => []),
      queryClient.ensureQueryData(directoryQuery).catch(() => undefined),
    ]);
    const stages = new Map<string, string>();
    const names = new Map<string, string>();
    for (const p of pipelines) {
      names.set(p.id, p.name);
      for (const s of [...p.stages, p.done, p.closed]) if (s) stages.set(s.id, s.name);
    }
    return page.tasks.map((t) => {
      const owner = t.owner_id ? directory?.byId[t.owner_id] : undefined;
      const pipeline = (t.pipeline_id && names.get(t.pipeline_id)) || undefined;
      return {
        key: `task:${t.number}`,
        title: t.title,
        // "412" or "#412" finds it by its number, "G412" by the id its board shows
        name: id && String(t.number) === id ? words : `#${t.number}`,
        ...(t.number != null && { number: t.number }),
        meta: (t.stage_id && stages.get(t.stage_id)) || pipeline,
        ...(pipeline && { aside: pipeline }),
        ...((t.status === 'done' || t.status === 'closed') && { ended: t.status }),
        lead: owner ? faceOf(owner) : { icon: 'tasks' as const },
        // opened from here, its list is this search's hits
        run: { id: 'task.open', input: { task: t.number, list: `search:${words}` } },
      };
    });
  },
});
