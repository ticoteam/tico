import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Link as RouterLink, Outlet, RouterProvider } from '@tanstack/react-router';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { useEffect, useState } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { AimContext, Message, type ChatMessage } from '@/conversation';
import { queryClient } from '@/data';
import { setLinkComponent, type LinkProps } from '@/kit/Link';
import { flowQuery, type Flow, type FlowItem } from '@/features/tasks/routing';
import { plainTaskUrl } from '@/test/taskReads';
import { linkedOk, okCard } from './OkCard';

vi.mock('@/live/follow', () => ({ useFollow: vi.fn() }));
vi.mock('@/tico/dot', () => ({
  Dot: () => <span className="dot" />,
  dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null },
}));

/* Tico's approval card: a Tico message that links one task whose OK waits on the person shows that OK's own decision
   in the chat, its preview and Approve; only the person's press gives it, bound to exactly what was shown (the OK's
   shown_hash, or the page version it asks on). Made-up rows; every answer is stubbed. */

const ME = 'human:ana';
const OK = {
  kind: 'ask',
  id: 't1:r1',
  task_id: 't1',
  line: "Start Builder 3's cloud machine",
  since: '2026-11-20T09:00:00Z',
  task: {
    id: 't1',
    number: 12,
    title: 'Add Builder 3',
    pipeline_id: 'ops',
    stage_id: 'todo',
    owner_id: 'bot:ops',
  },
  ask: {
    requirement_id: 'r1',
    kind: 'ok',
    line: "Start Builder 3's cloud machine",
    met: false,
    asked_by: 'bot:botops',
    shows: ['outbound:o1'],
    may: ['ok', 'no'],
  },
};
const ASK = {
  requirement_id: 'r1',
  kind: 'ok',
  line: "Start Builder 3's cloud machine",
  met: false,
  may: ['ok', 'no'],
  shows: ['outbound:o1'],
  asked_by: 'bot:botops',
  answer: null,
  standing: 'waiting',
  who: ME,
};
const ACTION = {
  channel: 'cloud',
  operation: 'start_machine',
  destination: 'builder-3',
  payload: { size: 'small' },
};
const taskOf = (ask: Record<string, unknown> = ASK, more: Record<string, unknown> = {}) => ({
  id: 't1',
  number: 12,
  version: 4,
  title: 'Add Builder 3',
  status: 'open',
  pipeline_id: 'ops',
  stage_id: 'todo',
  owner_id: 'bot:ops',
  labels: [],
  documents: [],
  links: [],
  to_leave: [ask],
  ...more,
});
type Reply = { status?: number; body: unknown };
let rows: unknown[] = [OK];
let task: Record<string, unknown> = taskOf();
let ok: Reply = {
  body: {
    requirement_id: 'r1',
    subject: 'outbound:o1',
    content: ACTION,
    shown_hash: 'h-shown',
    standing: 'waiting',
  },
};
let taskStatus = 200;
/** What a write answers, when not the OK taken. */
let refuse: Reply | null = null;
/** Held until the test lets it go: a write's answer arrives after the card has drawn what it does at once. */
let hold: Promise<void> | null = null;
let gets: string[] = [];
const sent: { url: string; body: unknown }[] = [];

const flowOf = (): Promise<Flow> => queryClient.fetchQuery({ ...flowQuery, staleTime: 0 });

beforeEach(() => {
  gets = [];
  sent.length = 0;
  taskStatus = 200;
  refuse = null;
  hold = null;
  rows = [OK];
  task = taskOf();
  ok = {
    body: {
      requirement_id: 'r1',
      subject: 'outbound:o1',
      content: ACTION,
      shown_hash: 'h-shown',
      standing: 'waiting',
    },
  };
  vi.stubGlobal('fetch', async (raw: string, init?: RequestInit) => {
    const url = plainTaskUrl(String(raw));
    const method = init?.method ?? 'GET';
    if (method === 'GET') gets.push(url);
    else
      sent.push({
        url,
        body: typeof init?.body === 'string' ? JSON.parse(init.body) : null,
      });
    if (method !== 'GET' && hold) await hold;
    const r: Reply = url.startsWith('/api/v2/needs-you')
      ? { body: { actor: ME, items: rows, next: null } }
      : url.endsWith('/api/v2/tasks/t1') && method === 'GET'
        ? {
            status: taskStatus,
            body: { task, runs: [], children: [], can_comment: true },
          }
        : url.endsWith('/api/v2/oks/r1')
          ? ok
          : url.endsWith('/api/v2/files/pg1/info')
            ? {
                body: {
                  file: {
                    id: 'pg1',
                    name: 'release.html',
                    title: 'Release v0.5.0',
                    mime: 'text/html',
                    version: 4,
                  },
                },
              }
            : method === 'GET'
              ? { body: {} }
              : (refuse ?? { body: { task: taskOf({ ...ASK, met: true, may: [] }) } });
    return new Response(JSON.stringify(r.body), {
      status: r.status ?? 200,
      headers: { 'Content-Type': 'application/json' },
    });
  });
  queryClient.setQueryData(['me'], {
    id: ME,
    email: '',
    role: 'person',
    slug: null,
  });
  setLinkComponent(({ href, ...rest }: LinkProps) => <RouterLink {...rest} to={href as never} />);
});
afterEach(() => {
  queryClient.clear();
  vi.unstubAllGlobals();
  setLinkComponent((p: LinkProps) => <a {...p} />);
});

const msg = (body: string): ChatMessage => ({
  id: 'm1',
  seq: 1,
  sender_id: 'bot:assistant',
  sender_name: 'Tico',
  body,
  created_at: '2026-11-20T09:01:00Z',
});

/** A message the test may change in place (`edit`), as a streamed or edited message is. */
const editor: { set?: (m: ChatMessage) => void } = {};
const edit = (m: ChatMessage) => act(() => editor.set?.(m));
function Editable({ m }: { m: ChatMessage }) {
  const [now, setNow] = useState(m);
  useEffect(() => {
    editor.set = setNow;
  }, []);
  return <Message m={now} variant="tico" me={ME} below={okCard} />;
}

async function show(m: ChatMessage, read = true, aim: ((a: unknown) => void) | null = null) {
  // The status dots in Tico's head read Needs you; the card only observes it.
  if (read) queryClient.setQueryData(flowQuery.queryKey, await flowOf());
  gets = [];
  const root = createRootRoute({ component: Outlet });
  const chat = createRoute({
    getParentRoute: () => root,
    path: '/',
    component: () => (
      // Tico's chat aims its own message box (Conversation's AimContext) wherever a card asks it to
      <AimContext value={aim}>
        <Editable m={m} />
      </AimContext>
    ),
  });
  const page = createRoute({
    getParentRoute: () => root,
    path: '/tasks/$pipeline/$task',
    component: () => <p>The task</p>,
  });
  const router = createRouter({
    routeTree: root.addChildren([chat, page]),
    history: createMemoryHistory({ initialEntries: ['/'] }),
  });
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return router;
}

const approve = async () => {
  const button = await screen.findByRole('button', { name: 'Approve' });
  await waitFor(() => expect(button.hasAttribute('disabled')).toBe(false));
  return button;
};

describe("Tico's approval card", () => {
  it("shows the OK's preview in the chat, and only the person's press gives it, bound to what was shown", async () => {
    await show(msg("This starts Builder 3's cloud machine: [Add Builder 3](/tasks/ops/12)."));
    const button = await approve();
    // the preview, read from the OK itself: exactly what Approve gives
    expect(gets).toContain('/api/v2/oks/r1');
    expect(screen.getByText('builder-3')).toBeTruthy();
    expect(screen.getByText(/start_machine/)).toBeTruthy();
    // shown, never answered: nothing is written until the person presses
    expect(sent).toEqual([]);
    fireEvent.click(button);
    await waitFor(() => expect(sent).toEqual([{ url: '/api/v2/tasks/t1/asks/r1/ok', body: { shown_hash: 'h-shown' } }]));
  });

  // A document's OK: what it covers is shown in the chat, and it is approved where the whole of it is read.
  const docOk = (ask: Record<string, unknown>, shows: string[]) => {
    rows = [{ ...OK, ask: { ...OK.ask, shows, line: 'Publish v0.5.0' } }];
    task = taskOf(
      { ...ASK, line: 'Publish v0.5.0', ...ask, shows },
      { visit_id: 'vis1', documents: [{ file_id: 'pg1', name: 'Release v0.5.0', kind: 'page', version: 3 }] },
    );
    ok = { status: 404, body: { error: 'not_found' } };
  };

  it('an OK on a page shows that page at the version asked, and opens it to approve: no Approve in the chat before it is read', async () => {
    docOk({ page: { file_id: 'pg1', version: 3 } }, ['page:pg1@3']);
    const router = await show(msg('Ready to publish: [Release v0.5.0](/tasks/ops/12).'));
    // the page itself, at the version the OK asks on (3), never the newer one (4) written since
    await waitFor(() => expect(gets).toContain('/api/v2/files/pg1/versions/3'));
    expect(await screen.findByRole('button', { name: 'Release v0.5.0' })).toBeTruthy();
    const open = await screen.findByRole('link', { name: /Review and approve/ });
    expect(open.getAttribute('href')).toMatch(/^\/tasks\/ops\/12\/[\w-]+\?ask=r1$/);
    expect(screen.queryByRole('button', { name: 'Approve' })).toBeNull();
    fireEvent.click(open);
    await waitFor(() => expect(router.state.location.pathname).toMatch(/^\/tasks\/ops\/12/));
    expect(sent).toEqual([]);
  });

  it('a submission of two pages shows both, and is never approved from the chat', async () => {
    docOk(
      {
        page: {
          file_id: 'pg1',
          version: 3,
          page_version: 'pg1@3,pg2@1',
          pages: [
            { file_id: 'pg1', version: 3 },
            { file_id: 'pg2', version: 1 },
          ],
        },
      },
      ['page:pg1@3', 'page:pg2@1'],
    );
    await show(msg('Ready to publish: [Release v0.5.0](/tasks/ops/12).'));
    await waitFor(() => expect(gets).toEqual(expect.arrayContaining(['/api/v2/files/pg1/info', '/api/v2/files/pg2/info'])));
    await waitFor(() => expect(screen.getByRole('link', { name: /Review and approve/ }).getAttribute('href')).toMatch(/\?ask=r1$/));
    expect(screen.queryByRole('button', { name: 'Approve' })).toBeNull();
  });

  it('an OK on a file the chat cannot draw (a PDF) opens the task to approve it', async () => {
    docOk({}, ['file:f9@1']);
    ok = { body: { requirement_id: 'r1', subject: 'file:f9@1', content: { file: 'f9', version: 1 }, shown_hash: 'h-pdf', standing: 'waiting' } };
    await show(msg('Sign this: [Add Builder 3](/tasks/ops/12).'));
    // the link that opens it with its ask, once the task is read (not the card drawn while it is read)
    await waitFor(() => expect(screen.getByRole('link', { name: /Review and approve/ }).getAttribute('href')).toMatch(/\?ask=r1$/));
    expect(screen.queryByRole('button', { name: 'Approve' })).toBeNull();
    expect(gets.filter((g) => g.includes('/oks/'))).toEqual([]);
    expect(sent).toEqual([]);
  });

  it("a refused Request changes keeps the card and the person's note", async () => {
    refuse = { status: 409, body: { error: 'task_changed', why: 'It moved on' } };
    let refused = () => {};
    hold = new Promise<void>((done) => (refused = done));
    await show(msg('[Add Builder 3](/tasks/ops/12)'));
    await approve();
    fireEvent.click(screen.getByRole('button', { name: 'Request changes' }));
    fireEvent.change(await screen.findByLabelText('What should change?'), { target: { value: 'Use the small machine' } });
    fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    await waitFor(() => expect(sent.map((x) => x.url)).toEqual(['/api/v2/tasks/t1/asks/r1/answer']));
    // while it is sent, Needs you has already let the OK go; the refusal comes after that is drawn
    await waitFor(() => expect(queryClient.getQueryData<Flow>(flowQuery.queryKey)?.approvals ?? []).toEqual([]));
    await waitFor(() => expect(screen.getByRole('button', { name: 'Send' }).hasAttribute('disabled')).toBe(true));
    act(() => refused());
    await waitFor(() => expect(screen.getByRole('button', { name: 'Send' }).hasAttribute('disabled')).toBe(false));
    expect((screen.getByLabelText('What should change?') as HTMLTextAreaElement).value).toBe('Use the small machine');
  });

  it('a message that comes to link two tasks drops the card it drew for one, even while the OK has left Needs you', async () => {
    await show(msg('[Add Builder 3](/tasks/ops/12)'));
    await approve();
    // the OK leaves Needs you (answered elsewhere), and the message now links a second task
    act(() => {
      queryClient.setQueryData<Flow>(flowQuery.queryKey, (f) => f && { ...f, approvals: [] });
    });
    edit(msg('[Add Builder 3](/tasks/ops/12) and [Remove Builder 2](/tasks/ops/13)'));
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Approve' })).toBeNull());
    expect(screen.queryByRole('link', { name: /Review and approve/ })).toBeNull();
  });

  it("Request changes keeps its own line in the card: Tico's message box is never aimed at the OK", async () => {
    const aimed: unknown[] = [];
    await show(msg('[Add Builder 3](/tasks/ops/12)'), true, (a) => aimed.push(a));
    await approve();
    fireEvent.click(screen.getByRole('button', { name: 'Request changes' }));
    expect(await screen.findByLabelText('What should change?')).toBeTruthy();
    expect(aimed).toEqual([]);
    expect(sent).toEqual([]);
  });

  it('starts no read of its own: it draws once the Needs-you list it observes is read', async () => {
    await show(msg('[Add Builder 3](/tasks/ops/12)'), false);
    expect(await screen.findByText(/Add Builder 3|Task/)).toBeTruthy();
    expect(gets.filter((g) => g.startsWith('/api/v2/needs-you') || g.includes('/oks/'))).toEqual([]);
    expect(screen.queryByRole('button', { name: 'Approve' })).toBeNull();
    const flow = await flowOf();
    act(() => {
      queryClient.setQueryData(flowQuery.queryKey, flow);
    });
    expect(await approve()).toBeTruthy();
  });

  it('shows for an OK behind an older ask on the same task', async () => {
    rows = [
      {
        ...OK,
        id: 't1:q',
        ask: {
          ...OK.ask,
          requirement_id: 'q',
          kind: 'question',
          line: 'Which region?',
        },
      },
      OK,
    ];
    const flow = await flowOf();
    expect(flow.items.map((i) => i.ask?.kind)).toEqual(['question']);
    await show(msg('[Add Builder 3](/tasks/ops/12)'));
    expect(await approve()).toBeTruthy();
    expect(screen.getByText('builder-3')).toBeTruthy();
  });

  it('keeps the link to the task while the task cannot be read', async () => {
    taskStatus = 403;
    const router = await show(msg('[Add Builder 3](/tasks/ops/12)'));
    const card = await screen.findByRole('link', {
      name: /Review and approve/,
    });
    expect(card.textContent).toContain("Start Builder 3's cloud machine");
    fireEvent.click(card);
    await waitFor(() => expect(router.state.location.pathname).toBe('/tasks/ops/12'));
    expect(sent).toEqual([]);
  });

  it('draws nothing for a message without a pending OK link', async () => {
    await show(msg('Done: [Add Builder 3](/tasks/ops/13).'));
    expect(await screen.findByText(/Done/)).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Approve' })).toBeNull();
    expect(screen.queryByRole('link', { name: /Review and approve/ })).toBeNull();
    expect(gets.filter((g) => g.includes('/tasks/t1') || g.includes('/oks/'))).toEqual([]);
  });
});

describe('linkedOk', () => {
  const item = (id: string, number: number, kind?: string): FlowItem => ({
    id,
    number,
    title: id,
    pipeline_id: 'ops',
    stage_id: 's',
    owner_id: 'bot:ops',
    stuck: false,
    since: '',
    ...(kind && { ask: { kind, by: 'bot:ops', shows: [] } }),
  });
  const items = [item('t1', 12, 'ok'), item('t2', 13, 'page')];
  const O = 'http://app.test';

  it('finds the one linked task an OK waits on, by any of its addresses', () => {
    expect(linkedOk('[a](/tasks/ops/12)', items, O)?.id).toBe('t1');
    expect(linkedOk('[a](/task/t2)', items, O)?.id).toBe('t2');
    expect(linkedOk('see http://app.test/flow/12.', items, O)?.id).toBe('t1');
    expect(linkedOk('[a](/tasks/ops/12) or [b](/task/t1) or [c](/#/task/t1)', items, O)?.id).toBe('t1');
    // a link written before the task moved pipelines still names it
    expect(linkedOk('[a](/tasks/eng/12)', items, O)?.id).toBe('t1');
    // the pipeline's editor is no task: the one task linked beside it still counts
    expect(linkedOk('[a](/tasks/ops/12), see [the stages](/tasks/ops/edit)', items, O)?.id).toBe('t1');
    // a link with a malformed escape names no task: it neither throws nor hides the card
    expect(linkedOk('[a](/tasks/ops/12) and [b](/task/%E0%A4%A)', items, O)?.id).toBe('t1');
  });

  it('leaves lists and tasks without an OK as linked text', () => {
    expect(linkedOk('[a](/tasks/ops/12) and [b](/tasks/ops/13)', items, O)).toBeNull();
    expect(linkedOk('[the stages](/tasks/ops/edit)', items, O)).toBeNull();
    expect(linkedOk('[a](/tasks/ops/14)', items, O)).toBeNull();
    expect(linkedOk('no link', items, O)).toBeNull();
    expect(linkedOk('`http://app.test/flow/12`', items, O)).toBeNull();
    expect(linkedOk('[a](/tasks/ops/12) and [c](/tasks/ops/99)', items, O)).toBeNull();
  });
});
