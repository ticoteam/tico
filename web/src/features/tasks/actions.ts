import type { AnyRouter } from '@tanstack/react-router';
import * as z from 'zod/mini';
import { defineAction, refusalFor, toldOf } from '@/actions';
import { toast } from '@/kit/Toast';
import { changeBoardSearch, listShown, openOf } from '@/lib';
import { writePref } from '@/prefs';
import {
  addRequester,
  assignMany,
  createPipeline,
  createTask,
  listsOf,
  moveMany,
  moveTask,
  pipelinesQuery,
  removeRequester,
  renameStage as renameStageOn,
  savePipeline,
  snoozeMany,
  updateRequester,
  type Pipeline,
  type Skipped,
} from './queries';
import { firstPipeline } from './home';
import { NEW_TITLE, VIEW_PREF } from './search';
import { createTag, createTaggedTask, moreTagTasks, saveTag, tagKeyOf } from './queries';

const pipeline = z.string().check(z.minLength(1), z.maxLength(100), z.describe('a pipeline id'));
const task = z.string().check(z.minLength(1), z.maxLength(100), z.describe('a task id'));
const tasks = z.array(task).check(z.maxLength(500));
const actor = z.string().check(z.minLength(1), z.maxLength(120), z.describe('an actor id: human:<id> or bot:<slug>'));
/** A create's Idempotency-Key: the same one again files it once (a resend after an answer that never came). */
const once = z.optional(z.string().check(z.minLength(1), z.maxLength(200), z.describe('a request key: sent again with the same task, it is filed once')));
const where = (p: string) => `/tasks/${encodeURIComponent(p)}`;

/** A pipeline's page (`/tasks/<pipeline>`) or the Roadmap is on screen, not a task or another page. */
const onPipeline = (pathname: string) => /\/tasks\/[^/]+\/?$/.test(pathname) || /\/roadmap\/?$/.test(pathname);
/** A task is open over the page (its `?task=`): the list tools act on the list beside it, never the page under it. */
const taskOpen = (router: AnyRouter) => !!openOf(router.state.location.search as Record<string, unknown>);
/** The pipeline whose list shows beside the open task (lib listShown: a pipeline's, not Needs you's, a teammate's or
    search hits), while a task is open. */
const listOf = (router: AnyRouter): string | null => (taskOpen(router) ? listShown() : null);

/** A change to the search of what is on screen: a pipeline's address (replaced, not pushed), or, with a task open
    under its pipeline, the list beside it (lib changeBoardSearch). Null, '' or false clears one. */
async function changeSearch(router: AnyRouter, change: Record<string, unknown>) {
  const beside = listOf(router);
  if (beside) return changeBoardSearch(beside, change);
  if (taskOpen(router)) return;
  await router.navigate({
    to: '.',
    replace: true,
    search: (prev: Record<string, unknown>) => {
      const next: Record<string, unknown> = { ...prev };
      for (const [k, v] of Object.entries(change)) {
        if (v === undefined) continue;
        if (v === null || v === '' || v === false) delete next[k];
        else next[k] = v;
      }
      return next;
    },
  });
}

export const openTasks = defineAction({
  id: 'tasks.open',
  title: 'Open Tasks',
  kind: 'view',
  input: z.strictObject({ pipeline }),
  run: ({ router }, { pipeline }) => router.navigate({ to: where(pipeline) }),
  show: ({ router }, { pipeline }) => router.navigate({ to: where(pipeline) }),
  did: ({ pipeline }) => `Opened Tasks, ${pipeline}`,
  target: ({ pipeline }) => ({ kind: 'page', id: where(pipeline) }),
  offer: ({ queryClient }) =>
    (queryClient.getQueryData<Pipeline[]>(pipelinesQuery.queryKey) ?? []).map((p) => ({
      input: { pipeline: p.id },
      title: `Open ${p.name}`,
    })),
});

/** "New task" from search (or Tico): the pipeline opened last, with the New task box up, its title what was searched
    for when given. The title rides in the step's state, not the address: words typed into search stay out of links. */
export const composeTask = defineAction({
  id: 'tasks.compose',
  title: 'New task',
  kind: 'view',
  input: z.strictObject({
    pipeline: z.optional(pipeline),
    // not capped here: the words searched for open the box whole, and the box says when a title is too long to file
    title: z.optional(z.string().check(z.describe('the title the New task box opens with'))),
  }),
  run: async ({ router, queryClient }, { pipeline: chosen, title }) => {
    const to = chosen ?? firstPipeline(await queryClient.ensureQueryData(pipelinesQuery));
    const state = title?.trim() ? { [NEW_TITLE]: title.trim() } : undefined;
    await router.navigate(to ? { to: where(to), search: { new: 1 } as never, ...(state && { state: state as never }) } : { to: '/tasks' });
  },
  did: () => 'Opened New task',
  target: () => ({ kind: 'tasks', id: 'new' }),
  offer: () => [{ input: {} as { pipeline?: string; title?: string } }],
});

/** Board or list is remembered per pipeline; Archived is a place to look, so going back finds the view it left. */
export const setView = defineAction({
  id: 'tasks.setView',
  title: 'Show tasks as a board, a list, or the archived ones',
  kind: 'view',
  input: z.strictObject({ pipeline, view: z.enum(['board', 'list', 'archived'] as const) }),
  run: async ({ router }, { pipeline, view }) => {
    if (view !== 'archived') writePref(`${VIEW_PREF}:${pipeline}`, view);
    // a view is All's: a pill open goes back to All
    await router.navigate({ to: where(pipeline), search: (prev: Record<string, unknown>) => ({ ...prev, view, pill: undefined, stage: undefined }) });
  },
  did: ({ view }) => (view === 'archived' ? 'Opened Archived' : view === 'board' ? 'Switched Tasks to a board' : 'Switched Tasks to a list'),
  target: ({ view }) => ({ kind: 'tasks', id: view === 'archived' ? 'archived' : 'view' }),
});

const clearable = <T extends z.core.SomeType>(sch: T) => z.optional(z.nullable(sch));
/** A new task's first message, what it is about (the API's `message`). */
const message = clearable(z.string().check(z.minLength(1), z.maxLength(200_000), z.describe('what the task is about: its first message')));

/** Sets or clears filters on the pipeline on screen, or on the list beside a task open under it; null clears one.
    Filters replace the address, they do not push. */
export const filterTasks = defineAction({
  id: 'tasks.filter',
  title: 'Filter tasks',
  kind: 'view',
  input: z.strictObject({
    owner: clearable(actor),
    waiting: clearable(actor),
    asked: clearable(actor),
    tag: clearable(z.string().check(z.maxLength(120), z.describe('a tag key'))),
    due: clearable(z.enum(['overdue', 'week', 'any'] as const)),
    q: clearable(z.string().check(z.maxLength(200))),
  }),
  can: ({ router }) => (taskOpen(router) ? !!listOf(router) : onPipeline(router.state.location.pathname)),
  run: ({ router }, change) => changeSearch(router, change),
  did: () => 'Filtered Tasks',
  target: () => ({ kind: 'tasks', id: 'filter' }),
});

/** Orders the list beside a task open under its pipeline: the board's order (the default), Priority, Newest or Oldest.
    Only there: a board keeps its own order. */
export const sortTasks = defineAction({
  id: 'tasks.sort',
  title: 'Sort tasks',
  kind: 'view',
  input: z.strictObject({ sort: z.enum(['board', 'priority', 'newest', 'oldest'] as const) }),
  can: ({ router }) => !!listOf(router),
  run: ({ router }, { sort }) => {
    const beside = listOf(router);
    if (beside) changeBoardSearch(beside, { sort: sort === 'board' ? null : sort });
  },
  did: ({ sort }) => `Sorted Tasks by ${sort}`,
  target: () => ({ kind: 'tasks', id: 'sort' }),
});

/** A refusal's toast: the short words, then the server's reason when it gave a safe one. */
const reason = (e: unknown, fallback: string) => refusalFor(e, fallback, fallback);

async function said<T>(run: () => Promise<T>, fallback: string): Promise<T> {
  try {
    return await run();
  } catch (e) {
    toast(reason(e, fallback));
    throw toldOf(e);
  }
}

export const move = defineAction({
  id: 'tasks.move',
  title: 'Move a task to a stage',
  kind: 'change',
  input: z.strictObject({ task, to: z.string().check(z.minLength(1), z.maxLength(100), z.describe('a stage id or name, or next, done or closed')) }),
  run: async (_ctx, { task, to }) => {
    const out = await said(() => moveTask(task, to), "Couldn't move the task");
    if (out.held) toast({ text: 'Held', name: out.held, kind: 'failed' });
    return out;
  },
  did: (_input, out) => (out?.held ? `Held #${out.number ?? out.id}` : out ? `Moved #${out.number ?? out.id}` : 'Moved the task'),
  target: ({ task }, out) => ({ kind: 'task', id: out?.number ?? task }),
});

export const create = defineAction({
  id: 'tasks.create',
  title: 'New task',
  kind: 'change',
  input: z.strictObject({
    title: z.string().check(z.minLength(1), z.maxLength(300)),
    pipeline,
    owner: clearable(actor),
    stage: clearable(z.string().check(z.minLength(1), z.maxLength(100), z.describe('a stage id'))),
    message,
    once,
  }),
  run: async (_ctx, { once, ...input }) => {
    const { task, notMoved } = await said(() => createTask(input, listsOf(input.pipeline), once), "Couldn't create the task");
    if (notMoved) toast(reason(notMoved, 'Filed in the first stage'));
    return task;
  },
  did: (_input, out) => (out?.number ? `Filed #${out.number}` : 'Filed a task'),
  target: (_input, out) => (out ? { kind: 'task', id: out.number ?? out.id } : null),
});

/* ---------------------------------------------------------------- many at once */

const plural = (n: number) => `${n} task${n === 1 ? '' : 's'}`;

/** Anything the server left as it was: how many, and why (the first reason). */
function tell(left: Skipped, total: number) {
  if (left.n) toast({ text: left.n === total ? left.why || 'Nothing changed' : `${plural(left.n)} not changed: ${left.why}`, kind: 'failed' });
  return left;
}

export const moveAll = defineAction({
  id: 'tasks.moveMany',
  title: 'Move tasks to a stage',
  kind: 'change',
  input: z.strictObject({ tasks, to: z.string().check(z.minLength(1), z.maxLength(100), z.describe('a stage id, or done, closed or reopen')) }),
  run: async (_ctx, { tasks, to }) => {
    const { moved, movedUnseen, skipped } = await said(() => moveMany(tasks, to), "Couldn't move the tasks");
    const left = tell(skipped, tasks.length);
    // Closing is the one a slip makes: it says so and takes it back.
    const closed = moved.length + movedUnseen;
    if (to === 'closed' && closed > 0)
      toast({
        text: `Closed ${plural(closed)}`,
        action: moved.length ? { label: 'Undo', run: () => void moveMany(moved, 'reopen') } : undefined,
      });
    return left;
  },
  did: ({ tasks, to }) => (to === 'closed' ? `Closed ${plural(tasks.length)}` : `Moved ${plural(tasks.length)}`),
  target: ({ to }) => (to === 'done' || to === 'closed' || to === 'reopen' ? null : { kind: 'stage', id: to }),
});

export const assignAll = defineAction({
  id: 'tasks.assignMany',
  title: 'Give tasks to an owner',
  kind: 'change',
  input: z.strictObject({ tasks, owner: actor }),
  run: async (_ctx, { tasks, owner }) => tell(await said(() => assignMany(tasks, owner), "Couldn't change the owner"), tasks.length),
  did: ({ tasks }) => `Assigned ${plural(tasks.length)}`,
});

export const snoozeAll = defineAction({
  id: 'tasks.snoozeMany',
  title: 'Snooze tasks',
  kind: 'change',
  input: z.strictObject({ tasks, until: z.string().check(z.minLength(10), z.maxLength(40), z.describe('an ISO date and time')) }),
  run: async (_ctx, { tasks, until }) => tell(await said(() => snoozeMany(tasks, until), "Couldn't snooze the tasks"), tasks.length),
  did: ({ tasks }) => `Snoozed ${plural(tasks.length)}`,
});

/* ---------------------------------------------------------------- Edit pipeline */

export const editPipeline = defineAction({
  id: 'tasks.editPipeline',
  title: 'Edit pipeline',
  kind: 'view',
  input: z.strictObject({
    pipeline,
    stage: z.optional(z.string().check(z.minLength(1), z.maxLength(100), z.describe('a stage id to open inline'))),
    open: z.optional(z.boolean()),
  }),
  // Opens the inline SidePanel right over `/tasks/<pipeline>` (`?panel=pipeline` or `?panel=stage:<id>`).
  run: ({ router }, { pipeline, stage, open = true }) => {
    const dest = where(pipeline);
    const same = router.state.location.pathname === dest || router.state.location.pathname === `${dest}/`;
    const panel = open ? (stage ? `stage:${stage}` : 'pipeline') : undefined;
    return router.navigate({
      to: dest,
      search: same
        ? (((prev: Record<string, unknown>) => {
            const next = { ...prev };
            if (panel) next.panel = panel;
            else delete next.panel;
            return next;
          }) as never)
        : ((panel ? { panel } : {}) as never),
    });
  },
  did: ({ stage, open = true }) => (open ? (stage ? 'Opened Edit stage' : 'Opened Edit pipeline') : 'Closed Edit pipeline'),
  target: ({ pipeline, stage }) => (stage ? { kind: 'stage', id: stage } : { kind: 'page', id: where(pipeline) }),
});

const stageDraft = z.strictObject({
  id: z.optional(z.string().check(z.minLength(1), z.maxLength(100), z.describe('a saved stage id; leave out for a new stage'))),
  name: z.string().check(z.minLength(1), z.maxLength(80)),
  side: z.boolean(),
  purpose: z.optional(z.string().check(z.maxLength(4000))),
  owner: clearable(
    z.string().check(z.minLength(1), z.maxLength(120), z.describe("Worked by: an actor id, assignee (the task's), or pick (a group); null is Manager assigns")),
  ),
  // A group's settings as the record holds them; `bots` are the agents it picks from. Left out, the stage keeps its own.
  pick: z.optional(z.record(z.string(), z.unknown())),
  requirements: z.optional(z.array(z.record(z.string(), z.unknown())).check(z.maxLength(40))),
  on_enter: z.optional(z.record(z.string(), z.unknown())),
  // Skip this stage when, saved with the record: null retires it; rule_id and revision are the rule as it was read.
  skip_rule: z.optional(
    z.nullable(
      z.strictObject({
        question: z.string().check(z.maxLength(1000), z.describe("the question; '' retires the stage's rule")),
        rule_id: z.optional(z.nullable(z.string().check(z.minLength(1), z.maxLength(100)))),
        revision: z.optional(z.nullable(z.int().check(z.minimum(1)))),
      }),
    ),
  ),
});

const pipelineFacts = {
  goal: z.optional(z.string().check(z.maxLength(300))),
  // The pipeline's Manager, a person or an agent: the server lets only the company's owner and Admins change it.
  manager_id: clearable(actor),
  prefix: clearable(z.string().check(z.regex(/^[A-Za-z]{1,2}$/), z.describe('one or two letters'))),
};

/** Saves a pipeline: its Name, Goal, Manager and Prefix, and its stages in order with each one's
    instructions, Worked by, requirements (hard gates and the decision model check), on-enter action and Skip this stage
    when, all in one save.
    `version` is the settings_version the person read: someone else's save in between is refused (task_changed). A
    removed stage that holds tasks needs `move_to`, where they go: that moves them and deletes the stage, which cannot be
    undone, so it is the person's own press, never Tico's. */
export const savePipelineStages = defineAction({
  id: 'tasks.savePipeline',
  title: 'Save a pipeline',
  kind: 'change',
  input: z.strictObject({
    pipeline,
    name: z.optional(z.string().check(z.minLength(1), z.maxLength(80))),
    ...pipelineFacts,
    stages: z.array(stageDraft).check(z.maxLength(40)),
    version: z.optional(z.int().check(z.minimum(0))),
    move_to: z.optional(z.strictObject({ pipeline, stage: z.string().check(z.minLength(1), z.maxLength(100)) })),
  }),
  // Removing a stage that holds tasks cannot be undone: Tico may save the rest, not that.
  can: ({ via }, { move_to }) => !(via === 'tico' && move_to),
  run: (_ctx, { pipeline, stages, version, move_to, ...facts }) => savePipeline(pipeline, { stages, facts, version, moveTo: move_to }),
  did: () => 'Saved the pipeline',
  target: ({ pipeline }) => ({ kind: 'page', id: where(pipeline) }),
});

/** Renames one stage of a pipeline, as its column's Rename does: only the name changes; the stage keeps its id, so its
    tasks, rules and moves stay as they were. */
export const renameStage = defineAction({
  id: 'tasks.renameStage',
  title: 'Rename a stage',
  kind: 'change',
  input: z.strictObject({
    pipeline,
    stage: z.string().check(z.minLength(1), z.maxLength(100)),
    from: z.string().check(z.minLength(1), z.maxLength(80)),
    name: z.string().check(z.minLength(1), z.maxLength(80)),
  }),
  run: (_ctx, { pipeline, stage, from, name }) => said(() => renameStageOn(pipeline, stage, from, name), 'Not renamed'),
  did: ({ name }) => `Renamed the stage to ${name}`,
  target: ({ pipeline }) => ({ kind: 'page', id: where(pipeline) }),
});

/** New pipeline: the inline editor SidePanel, empty (`/tasks/<pipeline>?panel=new-pipeline`). */
export const newPipeline = defineAction({
  id: 'tasks.newPipeline',
  title: 'New pipeline',
  kind: 'view',
  input: z.strictObject({ pipeline, open: z.optional(z.boolean()) }),
  run: ({ router }, { pipeline, open = true }) => {
    const dest = where(pipeline);
    const same = router.state.location.pathname === dest || router.state.location.pathname === `${dest}/`;
    return router.navigate({
      to: dest,
      search: same
        ? (((prev: Record<string, unknown>) => {
            const next = { ...prev };
            if (open) next.panel = 'new-pipeline';
            else delete next.panel;
            return next;
          }) as never)
        : ((open ? { panel: 'new-pipeline' } : {}) as never),
    });
  },
  did: ({ open = true }) => (open ? 'Opened New pipeline' : 'Closed New pipeline'),
  target: ({ pipeline }) => ({ kind: 'page', id: where(pipeline) }),
});

/** Makes a pipeline (the company's owner and Admins; the server says so to anyone else) and opens it. */
export const makePipeline = defineAction({
  id: 'tasks.createPipeline',
  title: 'Make a pipeline',
  kind: 'change',
  input: z.strictObject({
    name: z.string().check(z.minLength(1), z.maxLength(80)),
    ...pipelineFacts,
    stages: z.array(stageDraft).check(z.maxLength(40)),
  }),
  run: async ({ router }, { stages, ...facts }) => {
    const made = await createPipeline(facts, stages);
    await router.navigate({ to: where(made.id) });
    return made;
  },
  did: ({ name }) => `Made ${name}`,
  target: (_input, out) => (out ? { kind: 'page', id: where(out.id) } : null),
});

/* ---------------------------------------------------------------- Roadmap */

const ROADMAP = '/roadmap';

export const openRoadmap = defineAction({
  id: 'tasks.openRoadmap',
  title: 'Open Roadmap',
  kind: 'view',
  input: z.strictObject({}),
  run: ({ router }) => router.navigate({ to: ROADMAP }),
  show: ({ router }) => router.navigate({ to: ROADMAP }),
  did: () => 'Opened Roadmap',
  target: () => ({ kind: 'page', id: ROADMAP }),
  offer: () => [{ input: {} }],
});

/** Who asked for a roadmap task: a dialog over the Roadmap, held in the address (`?requesters=<task id>`). */
export const openRequesters = defineAction({
  id: 'tasks.openRequesters',
  title: 'Show who asked for a feature',
  kind: 'view',
  input: z.strictObject({ task, open: z.optional(z.boolean()) }),
  run: async ({ router }, { task, open = true }) => {
    await router.navigate({
      to: ROADMAP,
      search: (prev: Record<string, unknown>) => {
        const next: Record<string, unknown> = { ...prev, requesters: task };
        if (!open) delete next.requesters;
        return next;
      },
    });
  },
  did: ({ open = true }) => (open ? 'Opened Requesters' : 'Closed Requesters'),
});

const text = (max: number) => z.optional(z.string().check(z.maxLength(max)));
const requesterFields = {
  name: text(200),
  email: text(320),
  phone: text(100),
  other: text(500),
  organization: text(200),
  note: text(4000),
  source: z.optional(z.enum(['manual', 'public_form', 'inbox', 'meeting'] as const)),
  important: z.optional(z.boolean()),
};

/** Record who asked for a task: a teammate (`actor`) or someone outside the team. */
export const addTaskRequester = defineAction({
  id: 'tasks.addRequester',
  title: 'Add who asked for a feature',
  kind: 'change',
  input: z.strictObject({ task, actor: z.optional(actor), ...requesterFields }),
  run: (_ctx, { task, ...input }) => said(() => addRequester(task, input), "Couldn't add the requester"),
  did: () => 'Added a requester',
});

export const updateTaskRequester = defineAction({
  id: 'tasks.updateRequester',
  title: 'Change a requester',
  kind: 'change',
  input: z.strictObject({ task, requester: z.string().check(z.minLength(1), z.maxLength(100), z.describe('a requester id')), ...requesterFields }),
  run: (_ctx, { task, requester, ...input }) => said(() => updateRequester(task, requester, input), "Couldn't save the requester"),
  did: () => 'Saved the requester',
  target: ({ requester }) => ({ kind: 'requester', id: requester }),
});

export const removeTaskRequester = defineAction({
  id: 'tasks.removeRequester',
  title: 'Remove a requester',
  kind: 'change',
  input: z.strictObject({ task, requester: z.string().check(z.minLength(1), z.maxLength(100), z.describe('a requester id')) }),
  run: (_ctx, { task, requester }) => said(() => removeRequester(task, requester), "Couldn't remove the requester"),
  did: () => 'Removed a requester',
});

/* ---------------------------------------------------------------- tags (ui/app/tags.ts) */

const tagId = z.string().check(z.minLength(1), z.maxLength(100), z.describe("a tag's id or key"));
const tagKey = z.string().check(z.minLength(1), z.maxLength(40), z.regex(/^[a-z0-9][a-z0-9-]*$/), z.describe('a tag key: lowercase words joined by hyphens'));
const metadata = z.optional(z.string().check(z.maxLength(4000), z.describe('a JSON object of fields, such as {"date": "2030-01-02"}')));
/** The metadata as written, as an object; anything else is refused before it is sent. */
function fieldsOf(json: string | undefined): Record<string, unknown> | undefined {
  if (json === undefined || !json.trim()) return undefined;
  let v: unknown;
  try {
    v = JSON.parse(json);
  } catch {
    v = null;
  }
  if (!v || typeof v !== 'object' || Array.isArray(v)) {
    toast({ text: 'Metadata must be a JSON object', kind: 'failed' });
    throw toldOf(new Error('metadata'));
  }
  return v as Record<string, unknown>;
}
const onTag = (id: string) => ({ kind: 'page', id: `/tags/${id}` });
/** Tags (`/tags`) or a tag's page (`/tags/<id>`) is on screen. */
const onTags = (pathname: string) => /^\/tags(\/[^/]+)?\/?$/.test(pathname);

/** Narrows Tags or a tag's page in the address: words (`q`), and on a tag's page its owner. Null clears one. */
export const filterTags = defineAction({
  id: 'tags.filter',
  title: 'Search or filter tags, or a tag\'s tasks',
  kind: 'view',
  input: z.strictObject({ q: clearable(z.string().check(z.maxLength(200))), owner: clearable(actor) }),
  can: ({ router }) => onTags(router.state.location.pathname),
  run: async ({ router }, change) => {
    await router.navigate({
      to: '.',
      replace: true,
      search: (prev: Record<string, unknown>) => {
        const next: Record<string, unknown> = { ...prev };
        for (const [k, v] of Object.entries(change)) {
          if (v === undefined) continue;
          if (v === null || v === '') delete next[k];
          else next[k] = v;
        }
        return next;
      },
    });
  },
  did: () => 'Filtered',
  target: () => ({ kind: 'tags', id: 'filter' }),
});

export const newTag = defineAction({
  id: 'tags.create',
  title: 'New tag',
  kind: 'change',
  input: z.strictObject({
    name: z.string().check(z.minLength(1), z.maxLength(100)),
    key: z.optional(tagKey),
    notes: z.optional(z.string().check(z.maxLength(20000), z.describe('markdown'))),
  }),
  run: async ({ router }, { name, key, notes }) => {
    const made = await said(
      () => createTag({ key: key || tagKeyOf(name), label: name, markdown: notes ?? '', is_template: false }),
      "Couldn't make the tag",
    );
    await router.navigate({ to: '/tags/$tag', params: { tag: made.id } });
    return made;
  },
  did: ({ name }) => `Made ${name}`,
  target: (_input, out) => (out ? onTag(out.id) : null),
});

export const editTag = defineAction({
  id: 'tags.edit',
  title: "Change a tag's name, notes or metadata",
  kind: 'change',
  input: z.strictObject({ tag: tagId, name: z.optional(z.string().check(z.minLength(1), z.maxLength(100))), notes: z.optional(z.string().check(z.maxLength(20000))), metadata }),
  run: (_ctx, { tag, name, notes, metadata }) => {
    const fields = fieldsOf(metadata);
    return said(() => saveTag(tag, { label: name, markdown: notes, metadata: fields }), "Couldn't save the tag");
  },
  did: () => 'Saved the tag',
  target: ({ tag }) => onTag(tag),
});

export const tagMore = defineAction({
  id: 'tags.moreTasks',
  title: "Read the next 500 of a tag's tasks",
  kind: 'view',
  input: z.strictObject({ tag: tagId }),
  run: (_ctx, { tag }) => said(() => moreTagTasks(tag), "Couldn't read more"),
  did: () => 'Read more',
  target: ({ tag }) => onTag(tag),
});

export const newTaggedTask = defineAction({
  id: 'tags.newTask',
  title: 'New task with a tag on it',
  kind: 'change',
  input: z.strictObject({ tag: tagId, key: z.string().check(z.minLength(1), z.maxLength(120), z.describe("the tag's key")), title: z.string().check(z.minLength(1), z.maxLength(300)), pipeline, owner: clearable(actor), message, once }),
  run: (_ctx, { tag, key, once, ...input }) => said(() => createTaggedTask(tag, key, input, once), "Couldn't create the task"),
  did: (_input, out) => (out?.number ? `Filed #${out.number}` : 'Filed a task'),
  target: (_input, out) => (out ? { kind: 'task', id: out.number ?? out.id } : null),
});
