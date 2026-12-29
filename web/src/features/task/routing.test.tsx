import { createMemoryHistory, createRootRouteWithContext, createRoute, createRouter, Outlet } from '@tanstack/react-router';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { queryClient } from '@/data';
import { Route as flowTask } from '@/routes/flow.$task';
import { Route as flowIndex } from '@/routes/flow.index';
import { Route as tasksIndex } from '@/routes/tasks.index';
import { Route as threadsIndex } from '@/routes/threads.index';
import { removePref, writePref } from '@/prefs';
import { Route as taskById } from '@/routes/task.$task';
import { Route as taskTab } from '@/routes/tasks.$pipeline.$task.$tab';
import { Route as taskIndex } from '@/routes/tasks.$pipeline.$task.index';

/* A task's old addresses (a link in a message, a notice, a bookmark, a new tab) open the task over a page (plan: the
   task modal): over its board when the address names its pipeline, else over Tasks, with Needs you as its list. */

function at(href: string, tasks = false) {
  // as the app's root does: it reads only its own words, and a page's pass through
  const root = createRootRouteWithContext<{ queryClient: typeof queryClient }>()({
    component: Outlet,
    validateSearch: (q: Record<string, unknown>): { chat?: string } => (typeof q.chat === 'string' ? { chat: q.chat } : {}),
  });
  const page = (path: string) => createRoute({ getParentRoute: () => root, path, component: () => null });
  const routeTree = root.addChildren([
    flowIndex.update({ getParentRoute: () => root, id: '/flow/', path: '/flow/' } as never),
    flowTask.update({ getParentRoute: () => root, id: '/flow/$task', path: '/flow/$task' } as never),
    taskById.update({ getParentRoute: () => root, id: '/task/$task', path: '/task/$task' } as never),
    taskIndex.update({ getParentRoute: () => root, id: '/tasks/$pipeline/$task/', path: '/tasks/$pipeline/$task/' } as never),
    taskTab.update({ getParentRoute: () => root, id: '/tasks/$pipeline/$task/$tab', path: '/tasks/$pipeline/$task/$tab' } as never),
    page('/needs-you'),
    tasks ? tasksIndex.update({ getParentRoute: () => root, id: '/tasks/', path: '/tasks/' } as never) : page('/tasks/'),
    threadsIndex.update({ getParentRoute: () => root, id: '/threads/', path: '/threads/' } as never),
    page('/tasks/all'),
    page('/tasks/$pipeline/'),
    page('/inbox'),
  ]);
  return createRouter({ routeTree, context: { queryClient }, history: createMemoryHistory({ initialEntries: [href] }) });
}

describe('an old Flow link', () => {
  it('/flow and /flow?view=all open the Inbox, where what waits on the person is', async () => {
    const router = at('/flow');
    await router.load();
    expect(router.state.location.pathname).toBe('/inbox');
    const all = at('/flow?view=all');
    await all.load();
    expect(all.state.location.pathname).toBe('/inbox');
    expect(all.state.location.search).toEqual({});
  });
});

describe('Tasks’ own address', () => {
  const PIPES = [{ id: 'eng', name: 'Engineering', stages: [] }, { id: 'general', name: 'General', stages: [] }];
  beforeEach(() => queryClient.setQueryData(['pipelines'], PIPES));
  afterEach(() => removePref('tasks.pipeline.v1'));
  const land = async (href: string) => {
    const router = at(href, true);
    await router.load();
    return router.state.location;
  };

  it('/tasks opens the pipeline opened last, else General, else the first pipeline; All tasks only with none', async () => {
    expect((await land('/tasks')).pathname).toBe('/tasks/general');
    writePref('tasks.pipeline.v1', 'eng');
    expect((await land('/tasks')).pathname).toBe('/tasks/eng');
    // All tasks kept by an older visit is no pipeline: /tasks goes to one
    writePref('tasks.pipeline.v1', 'all');
    expect((await land('/tasks')).pathname).toBe('/tasks/general');
    writePref('tasks.pipeline.v1', 'gone');
    queryClient.setQueryData(['pipelines'], [PIPES[0]]);
    expect((await land('/tasks')).pathname).toBe('/tasks/eng');
    queryClient.setQueryData(['pipelines'], []);
    expect((await land('/tasks')).pathname).toBe('/tasks/all');
  });

  it('an old For you link opens the Inbox, Snoozed its Snoozed, This thread the list; /threads the Inbox’s Threads', async () => {
    expect((await land('/tasks?pill=for-you')).pathname).toBe('/inbox');
    const snoozed = await land('/tasks?pill=snoozed');
    expect([snoozed.pathname, snoozed.search]).toEqual(['/inbox', { section: 'snoozed' }]);
    expect((await land('/tasks?pill=thread')).pathname).toBe('/tasks/general');
    const threads = await land('/threads');
    expect([threads.pathname, threads.search]).toEqual(['/inbox', { lane: 'threads' }]);
  });
});

describe("a task's old address", () => {
  // the company's pipelines, as read: p1 is one; a retired one is not
  beforeEach(() => queryClient.setQueryData(['pipelines'], [{ id: 'p1', name: 'Ops', stages: [] }]));

  it.each([
    ['/task/12', '/tasks', { task: 12 }],
    ['/task/12?tab=details&ask=r1&v=2', '/tasks', { task: 12, 'task.tab': 'details', 'task.ask': 'r1', 'task.v': 2 }],
    ['/flow/12?tab=details&ask=r1&v=2&chat=thread%3Ax', '/tasks', { task: 12, 'task.tab': 'details', 'task.ask': 'r1', 'task.v': 2, chat: 'thread:x' }],
    ['/tasks/p1/12', '/tasks/p1', { task: 12, list: 'p1' }],
    ['/tasks/p1/12?tab=chat', '/tasks/p1', { task: 12, list: 'p1', 'task.tab': 'chat' }],
    ['/tasks/p1/12/details?file=f3&v=2&vs=1', '/tasks/p1', { task: 12, list: 'p1', 'task.tab': 'details', 'task.file': 'f3', 'task.fv': 2, 'task.fvs': 1 }],
    ['/tasks/p1/12/qa-report?v=3', '/tasks/p1', { task: 12, list: 'p1', 'task.tab': 'qa-report', 'task.v': 3 }],
    ['/tasks/gone/12', '/tasks', { task: 12 }],
    ['/tasks/all/12/chat?session=bot%3Aqa', '/tasks', { task: 12, 'task.tab': 'chat', 'task.session': 'bot:qa' }],
  ])('%s opens the task over its page, its words kept', async (href, path, search) => {
    const router = at(href);
    await router.load();
    expect(router.state.location.pathname).toBe(path);
    expect(router.state.location.search).toEqual(search);
  });

  it('replaces itself: Back from the task goes where the person was before the link', async () => {
    const router = at('/needs-you');
    await router.load();
    await router.navigate({ href: '/task/12' });
    expect(router.state.location.pathname).toBe('/tasks');
    router.history.back();
    await router.load();
    expect(router.state.location.pathname).toBe('/needs-you');
  });
});
