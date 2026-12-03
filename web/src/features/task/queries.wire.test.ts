import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { OperationAnswer, OperationInput } from '@/api/client';
import { queryClient } from '@/data';
import {
  addSubtask,
  answerAsk,
  answerInChat,
  answerQuestion,
  archivePage,
  archiveTaskFile,
  askSomeone,
  decisionShownQuery,
  deletePage,
  deleteTask,
  emailSendQuery,
  giveTask,
  linkTaskPage,
  markDone,
  moveTask,
  moveTaskTo,
  newTaskPage,
  pagePickQuery,
  pageShownQuery,
  reconcileShots,
  relateTask,
  releaseAgent,
  renameTask,
  retiredStagesQuery,
  setTaskDue,
  setTaskParent,
  setTaskSize,
  snoozeAsk,
  snoozeTask,
  tagTask,
  taskDetailQuery,
  taskFilesQuery,
  taskFileVersionsQuery,
  taskGoalQuery,
  taskMeetingsQuery,
  undoAnswer,
} from './queries';

/* What the typed task calls (operation, src/api/client.ts) put on the wire: the same method, URL, body and
   Idempotency-Key the hand-built `api` calls sent before them, path parts encoded once. A query is now written by
   URLSearchParams, so `all=1` on a task's files is `all=true` (the server reads both as true). A ❓ answer a company
   rule holds answers `held` with no comment or message: that is what the contract now declares, and the card shows it. */

const ok = (body: unknown) => new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });

let sent: { method: string; url: string; body: unknown; key: string | null }[];
let answer: (url: string, method: string) => unknown;
const task = { task: { id: 't1', title: 'Ship', version: 4 } };

beforeEach(() => {
  sent = [];
  answer = () => task;
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET';
    const body = typeof init?.body === 'string' ? JSON.parse(init.body) : (init?.body ?? null);
    sent.push({ method, url, body, key: new Headers(init?.headers).get('Idempotency-Key') });
    return ok(answer(url, method));
  });
});
afterEach(() => {
  queryClient.clear();
  vi.unstubAllGlobals();
});

const urls = () => sent.map((s) => `${s.method} ${s.url}`);
const writes = () => sent.filter((s) => s.method !== 'GET');
const noKeys = () => writes().map(({ key: _key, ...s }) => s);

describe('task reads by operation', () => {
  it('reads a task by its number, its files, meetings, goal, retired stages and a page', async () => {
    answer = (url) =>
      url.includes('/files')
        ? { files: [] }
        : url.includes('/meetings')
          ? { meetings: [] }
          : url.includes('/goals/')
            ? { goal: { title: 'Grow' } }
            : url.includes('/pipelines/')
              ? { pipeline: { stages: [] } }
              : url.includes('/pages/')
                ? { page: { id: 'p1' } }
                : task;
    await queryClient.fetchQuery(taskDetailQuery('#412'));
    await queryClient.fetchQuery(taskFilesQuery('t 1'));
    await queryClient.fetchQuery(taskFileVersionsQuery('t1', 'f 9'));
    await queryClient.fetchQuery(taskMeetingsQuery('t1'));
    await queryClient.fetchQuery(taskGoalQuery('g/1'));
    await queryClient.fetchQuery(retiredStagesQuery('old pipe'));
    await queryClient.fetchQuery(pageShownQuery('t1', 'p 1'));
    expect(urls()).toEqual([
      'GET /api/v2/tasks/%23412?view=detail',
      'GET /api/v2/tasks/t%201/files?all=true&versions=latest',
      'GET /api/v2/tasks/t1/files?all=true&file=f+9',
      'GET /api/v2/tasks/t1/meetings?limit=20',
      'GET /api/v2/goals/g%2F1',
      'GET /api/v2/pipelines/old%20pipe',
      'GET /api/v2/pages/p%201',
    ]);
  });

  it('picks pages: the newest until words are typed, then a search', async () => {
    answer = (url) => (url.includes('search') ? { results: [{ id: 'p1', title: 'Plan' }] } : { files: [{ id: 'p2', title: 'Notes', may_write: false }] });
    await expect(queryClient.fetchQuery(pagePickQuery(''))).resolves.toEqual([]);
    await expect(queryClient.fetchQuery(pagePickQuery(' plan b '))).resolves.toEqual([{ id: 'p1', title: 'Plan' }]);
    expect(urls()).toEqual(['GET /api/v2/files?kind=page&limit=8', 'GET /api/v2/files/search?q=plan+b&kind=page&limit=20']);
  });

  it("reads an OK's preview, and an email send's", async () => {
    answer = (url) => (url.includes('/oks/') ? { subject: 'task:t1', shown_hash: 'h1', content: null } : { send: { attachments: [] }, preview_complete: true });
    await expect(queryClient.fetchQuery(decisionShownQuery('t1', 'r/1', 4))).resolves.toEqual({ hash: 'h1', complete: true });
    await queryClient.fetchQuery(emailSendQuery('t1', 's 1'));
    expect(urls()).toEqual(['GET /api/v2/oks/r%2F1', 'GET /api/v2/email/sends/s%201']);
  });
});

describe('task writes by operation', () => {
  it('edits fields, moves, gives, finishes and snoozes, each under its own key', async () => {
    await renameTask('t1', 'Ship it');
    await setTaskDue('t1', null);
    await tagTask('t1', ['ops']);
    await setTaskSize('t1', 3);
    await moveTask('t1', 'review', 'ready');
    await moveTaskTo('t1', 'sales', undefined, 'wrong team');
    await giveTask('t1', 'human:ana', true);
    await markDone('t1');
    await snoozeTask('t1', '2026-12-01T09:00:00.000Z');
    await snoozeTask('t1', null);
    expect(noKeys()).toEqual([
      { method: 'POST', url: '/api/v2/tasks/t1', body: { title: 'Ship it' } },
      { method: 'POST', url: '/api/v2/tasks/t1', body: { due: '' } },
      { method: 'POST', url: '/api/v2/tasks/t1', body: { labels: ['ops'] } },
      { method: 'POST', url: '/api/v2/tasks/t1', body: { size: 3 } },
      { method: 'POST', url: '/api/v2/tasks/t1/move', body: { to: 'review', why: 'ready' } },
      { method: 'POST', url: '/api/v2/tasks/t1/move', body: { to_pipeline: 'sales', why: 'wrong team' } },
      { method: 'POST', url: '/api/v2/tasks/t1/owner', body: { owner: 'human:ana', set_anyway: true } },
      { method: 'POST', url: '/api/v2/tasks/t1/done', body: {} },
      { method: 'POST', url: '/api/v2/tasks/t1/snooze', body: { until: '2026-12-01T09:00:00.000Z' } },
      { method: 'POST', url: '/api/v2/tasks/t1/unsnooze', body: {} },
    ]);
    expect(new Set(writes().map((s) => s.key)).size).toBe(10);
  });

  it('answers an ask: an OK bound to what was shown, a plain answer with its page version, and an undo', async () => {
    await answerAsk('t1', 'r 1', 'ok', undefined, 'hash1');
    await answerAsk('t1', 'r 1', 'no', 'Fix the title', undefined, { page_version: 'f1@2', visit_id: 'v1' });
    await undoAnswer('t1', 'a/1');
    expect(noKeys()).toEqual([
      { method: 'POST', url: '/api/v2/tasks/t1/asks/r%201/ok', body: { shown_hash: 'hash1' } },
      { method: 'POST', url: '/api/v2/tasks/t1/asks/r%201/answer', body: { value: 'no', note: 'Fix the title', page_version: 'f1@2', visit_id: 'v1' } },
      { method: 'POST', url: '/api/v2/answers/a%2F1/undo', body: {} },
    ]);
  });

  it('snoozes an ask for the person, and releases a stopped agent', async () => {
    answer = (url) => (url.includes('snooze') ? { id: 'v1:r1', snoozed_until: '2026-12-01T09:00:00Z' } : { released: true });
    await snoozeAsk('t1', 'r1', 'v1', '2026-12-01T09:00:00Z');
    await releaseAgent('t1', 'scout bot');
    expect(noKeys()).toEqual([
      { method: 'POST', url: '/api/v2/needs-you/snooze', body: { id: 'v1:r1', until: '2026-12-01T09:00:00Z' } },
      { method: 'POST', url: '/api/v2/bots/scout%20bot/release', body: {} },
    ]);
    expect(writes().every((s) => !!s.key)).toBe(true);
  });

  it('answers a ❓ on the task and in a chat; a held answer gives its hold', async () => {
    answer = () => ({ comment: { id: 'c1' }, comments: [], woke: true });
    await expect(answerQuestion('t 1', 'qmark:1', 'Friday')).resolves.toBeNull();
    answer = () => ({ held: { id: 'h1', reason: 'Names a price', state: 'held', can_withdraw: true } });
    await expect(answerQuestion('t 1', 'qmark:1', 'Friday')).resolves.toEqual({ id: 'h1', reason: 'Names a price' });
    answer = () => ({ id: 'm1', seq: 1 });
    await expect(answerInChat('th 1', 'qmark:2', 'Yes')).resolves.toBeNull();
    answer = () => ({ held: { id: 'h2', reason: 'Too long', state: 'held', can_withdraw: true } });
    await expect(answerInChat('th 1', 'qmark:2', 'Yes')).resolves.toEqual({ id: 'h2', reason: 'Too long' });
    expect(noKeys()).toEqual([
      { method: 'POST', url: '/api/v2/tasks/t%201/comments', body: { text: 'Friday', ask: 'qmark:1' } },
      { method: 'POST', url: '/api/v2/tasks/t%201/comments', body: { text: 'Friday', ask: 'qmark:1' } },
      { method: 'POST', url: '/api/v2/threads/th%201/messages', body: { text: 'Yes', ask: 'qmark:2' } },
      { method: 'POST', url: '/api/v2/threads/th%201/messages', body: { text: 'Yes', ask: 'qmark:2' } },
    ]);
  });

  it('relates, parents, files a subtask, reconciles shots and asks for an OK', async () => {
    await setTaskParent('412', '#7');
    await relateTask('t1', '#9', 'blocks');
    await relateTask('t1', '9', 'related', true);
    await addSubtask('t1', 'Draft', 'human:ana');
    await reconcileShots('t1', ['k1']);
    await askSomeone('t1', 'human:ana', 'OK the plan?');
    expect(noKeys()).toEqual([
      { method: 'POST', url: '/api/v2/tasks/%23412/parent', body: { parent: '#7' } },
      { method: 'POST', url: '/api/v2/tasks/%239/relations', body: { task: 't1', kind: 'depends_on' } },
      { method: 'POST', url: '/api/v2/tasks/t1/relations', body: { task: '#9', kind: 'related', remove: true } },
      { method: 'POST', url: '/api/v2/tasks', body: { title: 'Draft', parent: 't1', owner: 'human:ana' } },
      { method: 'POST', url: '/api/v2/tasks/t1/shots/reconcile', body: { shots: ['k1'] } },
      { method: 'POST', url: '/api/v2/tasks/t1/asks', body: { to: 'human:ana', line: 'OK the plan?', kind: 'ok' } },
    ]);
  });

  it("adds, links, archives and deletes the task's pages and files, and deletes the task", async () => {
    answer = (url, method) => (method === 'DELETE' ? { deleted: true } : url.includes('/pages') ? { page: { id: 'p1', archived: true } } : { deleted: 't1' });
    await newTaskPage('t1', 'Launch Plan!', '<p>x</p>');
    await linkTaskPage('t1', 'p 1');
    await archivePage('t1', 'p 1', true);
    await archiveTaskFile('t1', 'f 1', true);
    await deletePage('t1', 'p 1');
    await deleteTask('t1');
    expect(noKeys()).toEqual([
      { method: 'POST', url: '/api/v2/pages', body: { title: 'Launch Plan!', text: '<p>x</p>', task: 't1', as: 'related', name: 'launch-plan.html' } },
      { method: 'POST', url: '/api/v2/pages/p%201/links', body: { target: 'task:t1', role: 'related' } },
      { method: 'PATCH', url: '/api/v2/pages/p%201', body: { archived: true } },
      { method: 'PATCH', url: '/api/v2/files/f%201', body: { archived: true } },
      { method: 'DELETE', url: '/api/v2/files/p%201', body: null },
      { method: 'POST', url: '/api/v2/tasks/t1/delete', body: {} },
    ]);
  });
});

describe('the contract the task calls are typed by', () => {
  it('refuses a misspelt or wrongly typed input, and declares a held comment as having no comment', () => {
    // @ts-expect-error: the spec has no `titel` field
    const misspelt: OperationInput<'POST /api/v2/tasks/{tid}'>['body'] = { titel: 'Ship' };
    // @ts-expect-error: `all` is a boolean
    const textAll: OperationInput<'GET /api/v2/tasks/{tid}/files'>['query'] = { all: '1' };
    // Typed only, never called: a held answer has no `comment` to read at run time either.
    const commentOf = (answer: OperationAnswer<'POST /api/v2/tasks/{tid}/comments'>): string =>
      // @ts-expect-error: a comment a rule holds answers `held` alone, so `comment` may be missing
      answer.comment.id;
    expect([misspelt, textAll, commentOf]).toHaveLength(3);
  });
});
