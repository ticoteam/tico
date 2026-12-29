// New task, the Add sheet: busy until the server has the task, the draft kept when it refuses, one task per Add, the
// description sent with the title, the chips' defaults, and "Added to" only when the list will not show it. Made-up rows only.
import '@/actions';
import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { keys, queryClient } from '@/data';
import { Toasts } from '@/kit/Toast';
import type { Actor } from '@/data';
import { landsIn, NewTask } from './NewTask';
import { listParams, pipelinesQuery, type Pipeline, type TaskItem, type TaskPage } from './queries';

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
const GEN: Pipeline = {
  ...ENG,
  id: 'gen',
  name: 'General',
  stages: [
    { id: 'todo', name: 'To do' },
    { id: 'doing', name: 'Doing' },
  ],
  preset: null,
};
const GM: Actor = { id: 'bot:gm', kind: 'agent', name: 'GM', slug: 'gm' };
const made = (stage = 'build', pipeline = 'eng'): TaskItem => ({
  id: 'n1',
  number: 9,
  title: 'Check the copy',
  status: 'open',
  pipeline_id: pipeline,
  stage_id: stage,
  owner_id: null,
  labels: [],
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
  return router;
}

type More = { stage?: string; initialTitle?: string; tag?: { id: string; key: string }; owner?: string | null; shows?: (t: TaskItem) => boolean };
let shown: ReturnType<typeof show>;
const openNew = (more: More = {}) => {
  const onOpenChange = vi.fn();
  shown = show(<NewTask open onOpenChange={onOpenChange} pipelines={[ENG, GEN]} pipeline="eng" owner={null} {...more} />);
  return onOpenChange;
};

/** Pick `option` from the chip read aloud as `chip`. */
async function choose(chip: string, option: string) {
  fireEvent.click(screen.getByRole('combobox', { name: chip }));
  const o = await screen.findByRole('option', { name: option });
  fireEvent.pointerDown(o, { pointerType: 'mouse' });
  fireEvent.click(o);
  await waitFor(() => expect(screen.getByRole('combobox', { name: chip }).textContent).toBe(option));
}

const added = () => [...document.querySelectorAll('.toasts .toast')].find((t) => t.textContent?.startsWith('Added to'));

beforeAll(() => {
  queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false } });
});
beforeEach(() => {
  queryClient.clear();
  queryClient.setQueryData(['me'], { id: 'human:me', email: '', role: 'person', slug: null });
  queryClient.setQueryData(['directory'], { actors: [GM], byId: { [GM.id]: GM } });
  queryClient.setQueryData(pipelinesQuery.queryKey, [ENG, GEN]);
});
afterEach(() => vi.unstubAllGlobals());

describe('New task', () => {
  it('keeps typed words on Escape until the person explicitly discards them', async () => {
    const close = openNew({ initialTitle: 'From search' });
    const dialog = await screen.findByRole('dialog');
    const about = within(dialog).getByLabelText('Description') as HTMLTextAreaElement;
    fireEvent.change(about, { target: { value: 'Still writing' } });
    fireEvent.keyDown(about, { key: 'Escape' });
    expect(close).not.toHaveBeenCalled();
    fireEvent.click(await screen.findByRole('button', { name: 'Keep editing' }));
    await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull());
    expect(about.value).toBe('Still writing');
    fireEvent.keyDown(about, { key: 'Escape' });
    fireEvent.click(await screen.findByRole('button', { name: 'Discard' }));
    expect(close).toHaveBeenCalledWith(false);
  });

  it('refused: stays open with the draft, Add there to press again', async () => {
    serve(() => ({ status: 422, body: { error: { code: 'bad_title', detail: 'That title is taken.' } } }));
    const onOpenChange = openNew();
    const dialog = await screen.findByRole('dialog');
    fireEvent.change(within(dialog).getByLabelText('Title'), { target: { value: 'Check the copy' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Add' }));
    await waitFor(() => expect(document.querySelector('.toasts')?.textContent).toContain("Couldn't create the task"));
    const add = within(dialog).getByRole('button', { name: 'Add' }) as HTMLButtonElement;
    await waitFor(() => expect(add.disabled).toBe(false));
    expect(onOpenChange).not.toHaveBeenCalledWith(false);
    expect((within(dialog).getByLabelText('Title') as HTMLInputElement).value).toBe('Check the copy');
    // busy took the title's focus; the refusal gives it back, to fix and send again
    await waitFor(() => expect(document.activeElement).toBe(within(dialog).getByLabelText('Title')));
    expect(posts.map((p) => p.url)).toEqual(['/api/v2/tasks']);
  });

  it('files one task while Add is pressed again and Enter sent, busy until it lands; opens with the title given', async () => {
    let land!: (r: Reply) => void;
    serve(() => new Promise<Reply>((done) => (land = done)));
    const onOpenChange = openNew({ initialTitle: 'Check the copy' });
    const dialog = await screen.findByRole('dialog');
    const add = within(dialog).getByRole('button', { name: 'Add' });
    fireEvent.click(add);
    fireEvent.submit(within(dialog).getByLabelText('Title').closest('form')!);
    fireEvent.click(add);
    await waitFor(() => expect(posts).toHaveLength(1));
    expect(posts[0]?.body).toEqual({ title: 'Check the copy', pipeline: 'eng' });
    expect(add.getAttribute('aria-busy')).toBe('true');
    // nothing in the draft changes while it is sent: what was typed then would be lost when it closes
    for (const field of ['Title', 'Description']) expect((within(dialog).getByLabelText(field) as HTMLInputElement).disabled).toBe(true);
    for (const chip of ['Pipeline', 'Stage', 'Owner']) fireEvent.click(within(dialog).getByRole('combobox', { name: chip }));
    expect(screen.queryByRole('listbox')).toBeNull();
    // neither Cancel nor Escape takes it away while it is sent: its answer decides
    const cancel = within(dialog).getByRole('button', { name: 'Cancel' }) as HTMLButtonElement;
    expect(cancel.disabled).toBe(true);
    fireEvent.click(cancel);
    fireEvent.keyDown(within(dialog).getByLabelText('Title'), { key: 'Escape' });
    expect(onOpenChange).not.toHaveBeenCalled();
    await act(async () => land({ status: 200, body: { task: made() } }));
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(posts).toHaveLength(1);
  });

  it('opens with words longer than a task takes, whole, and files nothing until they are cut', async () => {
    serve(() => ({ status: 200, body: { task: made() } }));
    const long = 'word '.repeat(70).trim();
    openNew({ initialTitle: long });
    const dialog = await screen.findByRole('dialog');
    const title = within(dialog).getByLabelText('Title') as HTMLInputElement;
    expect(title.value).toBe(long);
    expect(within(dialog).getByText('At most 300 characters')).toBeTruthy();
    const add = within(dialog).getByRole('button', { name: 'Add' }) as HTMLButtonElement;
    expect(add.disabled).toBe(true);
    fireEvent.submit(title.closest('form')!);
    expect(posts).toEqual([]);
    fireEvent.change(title, { target: { value: long.slice(0, 300) } });
    expect(add.disabled).toBe(false);
    expect(within(dialog).queryByText('At most 300 characters')).toBeNull();
  });

  it('filed but not moved to its stage: closes, so Add never files it twice', async () => {
    serve((url) =>
      url === '/api/v2/tasks'
        ? { status: 200, body: { task: made() } }
        : { status: 422, body: { error: { code: 'requirement_unmet', detail: 'QA needs a report first.' } } },
    );
    const onOpenChange = openNew({ stage: 'qa' });
    const dialog = await screen.findByRole('dialog');
    fireEvent.change(within(dialog).getByLabelText('Title'), { target: { value: 'Check the copy' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Add' }));
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(posts.map((p) => p.url)).toEqual(['/api/v2/tasks', '/api/v2/tasks/n1/move']);
  });

  it('Add again after no sure answer resends it with the same key, a new stage too; a changed title or a refusal takes a new one', async () => {
    const answers: Reply[] = [
      { status: 502, body: 'Bad Gateway' },
      { status: 502, body: 'Bad Gateway' },
      { status: 422, body: { error: { code: 'bad_title', detail: 'That title is taken.' } } },
      { status: 200, body: { task: made() } },
      { status: 200, body: { task: made('qa') } },
    ];
    serve(() => answers.shift());
    const onOpenChange = openNew({ initialTitle: 'Check the copy' });
    const dialog = await screen.findByRole('dialog');
    const add = within(dialog).getByRole('button', { name: 'Add' }) as HTMLButtonElement;
    const press = async (n: number) => {
      fireEvent.click(add);
      await waitFor(() => expect(posts).toHaveLength(n));
      await waitFor(() => expect(add.disabled).toBe(false));
    };
    await press(1);
    // the stage is a move after the create, not part of it: the create sent again is the same one
    await choose('Stage', 'QA');
    await press(2);
    fireEvent.change(within(dialog).getByLabelText('Title'), { target: { value: 'Check the copy again' } });
    await press(3);
    fireEvent.click(add);
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    const [a, b, c, d] = posts.map((p) => p.key);
    expect(a).toBeTruthy();
    expect(b).toBe(a);
    expect(new Set([a, c, d]).size).toBe(3);
  });

  it('Add again after an answer that broke off on the way (filed, maybe) resends it with the same key', async () => {
    const answers: Reply[] = [
      { status: 200, body: null, raw: '{"task": {"id": "n1", "num' },
      { status: 200, body: { task: made() } },
    ];
    serve(() => answers.shift());
    const onOpenChange = openNew({ initialTitle: 'Check the copy' });
    const dialog = await screen.findByRole('dialog');
    const add = within(dialog).getByRole('button', { name: 'Add' }) as HTMLButtonElement;
    fireEvent.click(add);
    await waitFor(() => expect(posts).toHaveLength(1));
    await waitFor(() => expect(add.disabled).toBe(false));
    expect(onOpenChange).not.toHaveBeenCalledWith(false);
    fireEvent.click(add);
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
      fireEvent.click(within(dialog).getByRole('button', { name: 'Add' }));
      await waitFor(() => expect(document.querySelector('.toasts')?.textContent).toContain('Never name a customer to another customer.'));
      await waitFor(() => expect((within(dialog).getByRole('button', { name: 'Add' }) as HTMLButtonElement).disabled).toBe(false));
      expect(onOpenChange).not.toHaveBeenCalledWith(false);
      expect((within(dialog).getByLabelText('Title') as HTMLInputElement).value).toBe('Tell Acme about Globex');
      // the pending row is taken back out of the tag's list
      expect((queryClient.getQueryData(['tags', 'tg1']) as typeof shown).tasks).toEqual([]);
    },
  );

  it('sends the description with the title, as the task\'s first message; Cmd+Enter in it adds the task', async () => {
    serve(() => ({ status: 200, body: { task: made() } }));
    const onOpenChange = openNew();
    const dialog = await screen.findByRole('dialog');
    expect(document.activeElement).toBe(within(dialog).getByLabelText('Title'));
    fireEvent.change(within(dialog).getByLabelText('Title'), { target: { value: 'Check the copy' } });
    const about = within(dialog).getByLabelText('Description');
    fireEvent.change(about, { target: { value: '  The pricing page says 3 seats.\nIt is 5.  ' } });
    fireEvent.keyDown(about, { key: 'Enter', metaKey: true });
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(posts.map((p) => p.body)).toEqual([{ title: 'Check the copy', pipeline: 'eng', message: 'The pricing page says 3 seats.\nIt is 5.' }]);
  });

  it("chips default to the page's pipeline, stage and owner; changed, the task is filed where they say", async () => {
    serve((url) => (url === '/api/v2/tasks' ? { status: 200, body: { task: made('todo', 'gen') } } : { status: 200, body: { task: made('doing', 'gen') } }));
    const onOpenChange = openNew({ stage: 'qa', owner: GM.id, shows: () => true });
    const dialog = await screen.findByRole('dialog');
    const chip = (name: string) => within(dialog).getByRole('combobox', { name }).textContent;
    expect([chip('Pipeline'), chip('Stage'), chip('Owner')]).toEqual(['Engineering', 'QA', 'GM']);
    // another pipeline starts at its first stage
    await choose('Pipeline', 'General');
    expect(chip('Stage')).toBe('To do');
    await choose('Stage', 'Doing');
    await choose('Owner', 'Nobody');
    fireEvent.change(within(dialog).getByLabelText('Title'), { target: { value: 'Check the copy' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Add' }));
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(posts.map((p) => [p.url, p.body])).toEqual([
      ['/api/v2/tasks', { title: 'Check the copy', pipeline: 'gen' }],
      ['/api/v2/tasks/n1/move', { to: 'doing', version: 1 }],
    ]);
  });

  it('lands in the list on screen: closes with no "Added to" bar', async () => {
    serve(() => ({ status: 200, body: { task: made() } }));
    const onOpenChange = openNew({ initialTitle: 'Check the copy' });
    const dialog = await screen.findByRole('dialog');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Add' }));
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(added()).toBeUndefined();
  });

  it('lands out of sight (another pipeline than the one open): "Added to General ›", and › opens the task', async () => {
    serve(() => ({ status: 200, body: { task: made('todo', 'gen') } }));
    const onOpenChange = openNew({ initialTitle: 'Check the copy' });
    const dialog = await screen.findByRole('dialog');
    await choose('Pipeline', 'General');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Add' }));
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    const bar = await waitFor(() => {
      const b = added();
      expect(b?.textContent).toContain('Added to General');
      return b as HTMLElement;
    });
    fireEvent.click(within(bar).getByRole('button', { name: 'Open the task' }));
    await waitFor(() => expect(shown.state.location.pathname).toBe('/tasks/gen/9'));
  });

  it('a refused add says why and shows no "Added to" bar', async () => {
    serve(() => ({ status: 422, body: { error: { code: 'bad_title', detail: 'That title is taken.' } } }));
    openNew({ initialTitle: 'Check the copy', shows: () => false });
    const dialog = await screen.findByRole('dialog');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Add' }));
    await waitFor(() => expect(document.querySelector('.toasts')?.textContent).toContain("Couldn't create the task"));
    expect(added()).toBeUndefined();
  });

  it('reads the task as saved: the list narrowed to GM, the stage giving it to nobody, says "Added to"', async () => {
    serve(() => ({ status: 200, body: { task: made() } }));
    const onOpenChange = openNew({ initialTitle: 'Check the copy', owner: GM.id, shows: (t) => landsIn('eng', { owner: GM.id }, t) });
    const dialog = await screen.findByRole('dialog');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Add' }));
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(posts[0]?.body).toEqual({ title: 'Check the copy', pipeline: 'eng', owner: GM.id });
    await waitFor(() => expect(added()?.textContent).toContain('Added to Engineering'));
  });

  it('Cancel closes it while nothing is sent', async () => {
    serve(() => undefined);
    const onOpenChange = openNew({ initialTitle: 'Check the copy' });
    const dialog = await screen.findByRole('dialog');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));
    expect(onOpenChange).toHaveBeenCalledWith(false);
    expect(posts).toEqual([]);
  });

  it('shows the pending row only in the lists it fits; a tag-filtered list is read again, never guessed into', async () => {
    let land!: (r: Reply) => void;
    serve(() => new Promise<Reply>((done) => (land = done)));
    const page = (): TaskPage => ({ tasks: [], next_after: null }) as unknown as TaskPage;
    const plain = keys.tasks.list(listParams('eng', {}));
    const tagged = keys.tasks.list(listParams('eng', { tag: 'bug' }));
    queryClient.setQueryData(plain, page());
    queryClient.setQueryData(tagged, page());
    const onOpenChange = openNew({ initialTitle: 'Check the copy' });
    const dialog = await screen.findByRole('dialog');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Add' }));
    await waitFor(() => expect(posts).toHaveLength(1));
    const titles = (k: readonly unknown[]) => queryClient.getQueryData<TaskPage>(k)?.tasks.map((x) => x.title);
    expect(titles(plain)).toEqual(['Check the copy']);
    expect(titles(tagged)).toEqual([]);
    await act(async () => land({ status: 200, body: { task: made() } }));
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
    expect(titles(tagged)).toEqual([]);
    expect(queryClient.getQueryState(tagged)?.isInvalidated).toBe(true);
  });
});

describe('landsIn: whether the list on screen shows the task as saved', () => {
  const saved: TaskItem = { ...made('todo', 'gen'), owner_id: 'bot:gm' };
  it.each([
    ['the same pipeline, unfiltered', 'gen', {}, [], true],
    ['narrowed to its owner, words in its title', 'gen', { owner: 'bot:gm', q: 'COPY' }, [], true],
    ['another stage drawn shut', 'gen', {}, ['doing'], true],
    ['its stage drawn shut', 'gen', {}, ['todo'], false],
    ['another pipeline', 'eng', {}, [], false],
    ['narrowed to another owner', 'gen', { owner: 'human:me' }, [], false],
    ['words not in its title', 'gen', { q: 'pricing' }, [], false],
    ['a filter a new task never meets (a tag)', 'gen', { tag: 'bug' }, [], false],
  ] as const)('%s', (_name, pipeline, filters, folded, out) => {
    expect(landsIn(pipeline, filters, saved, folded)).toBe(out);
  });
});
