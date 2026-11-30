// New task: busy until the server has the task, the draft kept when it refuses, one task per Create. Made-up rows only.
import '@/actions';
import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import { Toasts } from '@/kit/Toast';
import { NewTask } from './NewTask';
import { pipelinesQuery, type Pipeline, type TaskItem } from './queries';

vi.mock('@/tico/dot', () => ({ Dot: () => <span className="dot" />, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));
vi.mock('@/live/follow', () => ({ useFollow: vi.fn() }));

/** `raw`: the body as sent, not as JSON (an answer that broke off on the way). */
type Reply = { status: number; body: unknown; raw?: string };
let posts: { url: string; body: unknown; key: string | null }[] = [];
function serve(reply: (url: string) => Reply | Promise<Reply> | undefined) {
  posts = [];
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET';
    if (method === 'POST')
      posts.push({ url: String(url), body: typeof init?.body === 'string' ? JSON.parse(init.body) : undefined, key: new Headers(init?.headers).get('Idempotency-Key') });
    const r = (method === 'POST' ? await reply(String(url)) : undefined) ?? { status: 200, body: {} };
    return new Response(r.raw ?? JSON.stringify(r.body), { status: r.status, headers: { 'Content-Type': 'application/json' } });
  });
}

const ENG: Pipeline = {
  id: 'eng',
  name: 'Engineering',
  stages: [
    { id: 'build', name: 'Build' },
    { id: 'qa', name: 'QA' },
  ],
  owner: null,
  done: { id: 'done', name: 'Done' },
  closed: { id: 'closed', name: 'Closed' },
  mayChange: true,
  preset: 'engineering',
};
const made = (stage = 'build'): TaskItem => ({
  id: 'n1',
  number: 9,
  title: 'Check the copy',
  status: 'open',
  pipeline_id: 'eng',
  stage_id: stage,
  owner_id: null,
  labels: [],
  late: null,
  turn: null,
  updated_at: '2030-01-01T00:00:00Z',
  version: 1,
});

function show(node: ReactNode) {
  const router = createRouter({ routeTree: createRootRoute({ component: () => node }), history: createMemoryHistory({ initialEntries: ['/tasks/eng'] }) });
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
      <Toasts />
    </QueryClientProvider>,
  );
}

const openNew = (more: { stage?: string; initialTitle?: string; tag?: { id: string; key: string } } = {}) => {
  const onOpenChange = vi.fn();
  show(<NewTask open onOpenChange={onOpenChange} pipelines={[ENG]} pipeline="eng" owner={null} {...more} />);
  return onOpenChange;
};

beforeAll(() => {
  queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false } });
});
beforeEach(() => {
  queryClient.clear();
  queryClient.setQueryData(['me'], { id: 'human:me', email: '', role: 'person', slug: null });
  queryClient.setQueryData(['directory'], { actors: [], byId: {} });
  queryClient.setQueryData(pipelinesQuery.queryKey, [ENG]);
});
afterEach(() => vi.unstubAllGlobals());

describe('New task', () => {
  it('refused: stays open with the draft, Create there to press again', async () => {
    serve(() => ({ status: 422, body: { error: { code: 'bad_title', detail: 'That title is taken.' } } }));
    const onOpenChange = openNew();
    const dialog = await screen.findByRole('dialog');
    fireEvent.change(within(dialog).getByLabelText('Title'), { target: { value: 'Check the copy' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Create' }));
    await waitFor(() => expect(document.querySelector('.toasts')?.textContent).toContain("Couldn't create the task"));
    const create = within(dialog).getByRole('button', { name: 'Create' }) as HTMLButtonElement;
    await waitFor(() => expect(create.disabled).toBe(false));
    expect(onOpenChange).not.toHaveBeenCalledWith(false);
    expect((within(dialog).getByLabelText('Title') as HTMLInputElement).value).toBe('Check the copy');
    expect(posts.map((p) => p.url)).toEqual(['/api/v2/tasks']);
  });

  it('files one task while Create is pressed again and Enter sent, busy until it lands; opens with the title given', async () => {
    let land!: (r: Reply) => void;
    serve(() => new Promise<Reply>((done) => (land = done)));
    const onOpenChange = openNew({ initialTitle: 'Check the copy' });
    const dialog = await screen.findByRole('dialog');
    const create = within(dialog).getByRole('button', { name: 'Create' });
    fireEvent.click(create);
    fireEvent.submit(within(dialog).getByLabelText('Title').closest('form')!);
    fireEvent.click(create);
    await waitFor(() => expect(posts).toHaveLength(1));
    expect(posts[0]?.body).toEqual({ title: 'Check the copy', pipeline: 'eng' });
    expect(create.getAttribute('aria-busy')).toBe('true');
    // neither Cancel nor Escape takes it away while it is sent: its answer decides
    expect((within(dialog).getByRole('button', { name: 'Cancel' }) as HTMLButtonElement).disabled).toBe(true);
    fireEvent.keyDown(within(dialog).getByLabelText('Title'), { key: 'Escape' });
    expect(onOpenChange).not.toHaveBeenCalled();
    await act(async () => land({ status: 200, body: { task: made() } }));
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(posts).toHaveLength(1);
  });

  it('filed but not moved to its stage: closes, so Create never files it twice', async () => {
    serve((url) =>
      url === '/api/v2/tasks'
        ? { status: 200, body: { task: made() } }
        : { status: 422, body: { error: { code: 'requirement_unmet', detail: 'QA needs a report first.' } } },
    );
    const onOpenChange = openNew({ stage: 'qa' });
    const dialog = await screen.findByRole('dialog');
    fireEvent.change(within(dialog).getByLabelText('Title'), { target: { value: 'Check the copy' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Create' }));
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(posts.map((p) => p.url)).toEqual(['/api/v2/tasks', '/api/v2/tasks/n1/move']);
  });

  it('Create again after no sure answer resends it with the same key; a changed title or a refusal takes a new one', async () => {
    const answers: Reply[] = [
      { status: 502, body: 'Bad Gateway' },
      { status: 502, body: 'Bad Gateway' },
      { status: 422, body: { error: { code: 'bad_title', detail: 'That title is taken.' } } },
      { status: 200, body: { task: made() } },
    ];
    serve(() => answers.shift());
    const onOpenChange = openNew({ initialTitle: 'Check the copy' });
    const dialog = await screen.findByRole('dialog');
    const create = within(dialog).getByRole('button', { name: 'Create' }) as HTMLButtonElement;
    const press = async (n: number) => {
      fireEvent.click(create);
      await waitFor(() => expect(posts).toHaveLength(n));
      await waitFor(() => expect(create.disabled).toBe(false));
    };
    await press(1);
    await press(2);
    fireEvent.change(within(dialog).getByLabelText('Title'), { target: { value: 'Check the copy again' } });
    await press(3);
    fireEvent.click(create);
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    const [a, b, c, d] = posts.map((p) => p.key);
    expect(a).toBeTruthy();
    expect(b).toBe(a);
    expect(new Set([a, c, d]).size).toBe(3);
  });

  it('Create again after an answer that broke off on the way (filed, maybe) resends it with the same key', async () => {
    const answers: Reply[] = [
      { status: 200, body: null, raw: '{"task": {"id": "n1", "num' },
      { status: 200, body: { task: made() } },
    ];
    serve(() => answers.shift());
    const onOpenChange = openNew({ initialTitle: 'Check the copy' });
    const dialog = await screen.findByRole('dialog');
    const create = within(dialog).getByRole('button', { name: 'Create' }) as HTMLButtonElement;
    fireEvent.click(create);
    await waitFor(() => expect(posts).toHaveLength(1));
    await waitFor(() => expect(create.disabled).toBe(false));
    expect(onOpenChange).not.toHaveBeenCalledWith(false);
    fireEvent.click(create);
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(posts.map((p) => p.key)).toEqual([posts[0]!.key, posts[0]!.key]);
    expect(posts[0]!.key).toBeTruthy();
  });

  it.each([['a tag’s', { id: 'tg1', key: 'bug' }], ['a pipeline’s', undefined]] as const)(
    'held by a company rule from %s New task: nothing is filed, the reason is said and the draft stays',
    async (_from, tag) => {
      serve(() => ({ status: 200, body: { held: { id: 'h1', reason: 'Never name a customer to another customer.' } } }));
      const shown = { tag: { id: 'tg1', key: 'bug' }, editable: true, next_offset: null, tasks: [] };
      queryClient.setQueryData(['tags', 'tg1'], shown);
      const onOpenChange = openNew(tag ? { tag } : {});
      const dialog = await screen.findByRole('dialog');
      fireEvent.change(within(dialog).getByLabelText('Title'), { target: { value: 'Tell Acme about Globex' } });
      fireEvent.click(within(dialog).getByRole('button', { name: 'Create' }));
      await waitFor(() => expect(document.querySelector('.toasts')?.textContent).toContain('Never name a customer to another customer.'));
      await waitFor(() => expect((within(dialog).getByRole('button', { name: 'Create' }) as HTMLButtonElement).disabled).toBe(false));
      expect(onOpenChange).not.toHaveBeenCalledWith(false);
      expect((within(dialog).getByLabelText('Title') as HTMLInputElement).value).toBe('Tell Acme about Globex');
      // the pending row is taken back out of the tag's list
      expect((queryClient.getQueryData(['tags', 'tg1']) as typeof shown).tasks).toEqual([]);
    },
  );
});
