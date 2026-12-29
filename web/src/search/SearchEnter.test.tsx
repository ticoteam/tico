import { createMemoryHistory, createRootRoute, createRouter } from '@tanstack/react-router';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi, type MockInstance } from 'vitest';
import { loadAllActions, registry, type AnyAction } from '@/actions';
import { bind } from '@/actions/bind';
import * as providers from './providers';
import * as results from './results';
import type { Group } from './results';
import { SearchDialog } from './SearchDialog';
import { closeSearch, openSearch } from './state';

// every area's actions, as Search loads them on its first open
beforeAll(async () => {
  await loadAllActions();
});

// Enter in the field opens an exact match, or a row the arrows picked; any other words open the New task box with them
// as its title. Words reach Tico only through the foot's Ask Tico button.
vi.mock('@/tico/dot', () => ({ Dot: () => <span className="dot" />, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));
// the features' providers (Tasks among them) load on the first open: a test can hold them back
vi.mock('./providers', async (importOriginal) => {
  const original = await importOriginal<typeof providers>();
  return { ...original, loaded: false, loadProviders: vi.fn(original.loadProviders) };
});
vi.mock('./results', async (importOriginal) => {
  const original = await importOriginal<typeof results>();
  return { ...original, gather: vi.fn(), remember: vi.fn() };
});

const gather = vi.mocked(results.gather);
const people: Group = { name: 'People', hits: [{ key: 'bot:qa', title: 'QA Owner', run: { id: 'shell.goTo', input: { to: '/team/qa' } } }] };
const tasks: Group = {
  name: 'Tasks',
  hits: [
    { key: 'task:38415', title: '(B) Fix the task list fade', name: '#38415', number: 38415, run: { id: 'shell.goTo', input: { to: '/t/38415' } } },
    { key: 'task:7', title: 'Fix the login', name: '#7', number: 7, run: { id: 'shell.goTo', input: { to: '/t/7' } } },
  ],
};

async function open(q: string) {
  render(<SearchDialog />);
  act(() => openSearch(q));
  return screen.findByRole('combobox', { name: 'Search' });
}
const askButton = () => screen.findByRole('button', { name: /Ask Tico about/ });
const here = () => router.state.location.href;

// What reaches Tico is the tico.ask action's own run, and Add is tasks.compose's; a chosen result moves this router.
const newRouter = () => createRouter({ routeTree: createRootRoute(), history: createMemoryHistory({ initialEntries: ['/tasks'] }) });
let asked: MockInstance<AnyAction['run']>;
let added: MockInstance<AnyAction['run']>;
let router: ReturnType<typeof newRouter>;
beforeEach(() => {
  vi.stubGlobal('fetch', async () => new Response(null, { status: 500 }));
  asked = vi.spyOn(registry.get('tico.ask') as AnyAction, 'run').mockResolvedValue(undefined);
  added = vi.spyOn(registry.get('tasks.compose') as AnyAction, 'run').mockResolvedValue(undefined);
  router = newRouter();
  bind({ router });
});
afterEach(() => {
  act(() => closeSearch());
  bind({ router: null });
  gather.mockReset();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe('Search Enter opens an exact match, else adds a task, and never hands the words to Tico', () => {
  it('opens the top hit on Enter when the words are its whole title, without its leading tags', async () => {
    gather.mockResolvedValue([tasks]);
    const field = await open('fix the task list fade');
    await screen.findByRole('option', { name: /Fix the task list fade/ });
    expect(screen.getByText('↵ Open')).toBeTruthy();
    fireEvent.keyDown(field, { key: 'Enter' });
    await waitFor(() => expect(here()).toBe('/t/38415'));
    expect(added).not.toHaveBeenCalled();
    expect(asked).not.toHaveBeenCalled();
  });

  it('opens the top hit on Enter when the words are its number', async () => {
    gather.mockResolvedValue([tasks]);
    const field = await open('#38415');
    expect((await screen.findAllByRole('option'))[0]!.textContent).toContain('#38415');
    fireEvent.keyDown(field, { key: 'Enter' });
    await waitFor(() => expect(here()).toBe('/t/38415'));
    expect(added).not.toHaveBeenCalled();
  });

  it('opens the New task box with the words on Enter when the top hit is not an exact match', async () => {
    gather.mockResolvedValue([tasks]);
    const field = await open('  fix the  ');
    await screen.findByRole('option', { name: /Fix the login/ });
    expect(screen.getByText('↵ Add')).toBeTruthy();
    fireEvent.keyDown(field, { key: 'Enter' });
    await waitFor(() => expect(added).toHaveBeenCalledTimes(1));
    expect(added.mock.calls[0]?.[1]).toEqual({ title: 'fix the' });
    expect(here()).toBe('/tasks');
    expect(asked).not.toHaveBeenCalled();
    expect(screen.queryByRole('combobox', { name: 'Search' })).toBeNull();
  });

  it('opens the New task box with the words on Enter when nothing matched', async () => {
    gather.mockResolvedValue([]);
    const field = await open('zzz');
    await screen.findByText(/Nothing for/);
    fireEvent.keyDown(field, { key: 'Enter' });
    await waitFor(() => expect(added).toHaveBeenCalledTimes(1));
    expect(added.mock.calls[0]?.[1]).toEqual({ title: 'zzz' });
    expect(asked).not.toHaveBeenCalled();
  });

  it('hands the New task box words longer than a task takes, whole, for it to say so', async () => {
    gather.mockResolvedValue([]);
    const long = 'word '.repeat(70).trim();
    const field = await open(long);
    await screen.findByText(/Nothing for/);
    fireEvent.keyDown(field, { key: 'Enter' });
    await waitFor(() => expect(added).toHaveBeenCalledTimes(1));
    expect(added.mock.calls[0]?.[1]).toEqual({ title: long });
    expect((registry.get('tasks.compose') as AnyAction).input.safeParse({ title: long }).success).toBe(true);
  });

  it('on a cold open shows Tasks’ bars and holds an Enter until the features’ providers have searched too', async () => {
    let land!: () => void;
    vi.mocked(providers.loadProviders).mockReturnValueOnce(new Promise((done) => (land = () => done([]))));
    gather.mockResolvedValue([]);
    const field = await open('zzz');
    expect(await screen.findByRole('status', { name: 'Searching' })).toBeTruthy();
    expect(screen.queryByText(/Nothing for/)).toBeNull();
    fireEvent.keyDown(field, { key: 'Enter' });
    await act(async () => {});
    expect(added).not.toHaveBeenCalled();
    await act(async () => land());
    await waitFor(() => expect(added).toHaveBeenCalledTimes(1));
    expect(added.mock.calls[0]?.[1]).toEqual({ title: 'zzz' });
    expect(gather.mock.calls.length).toBeGreaterThan(1);
  });

  it('on a cold open waits for the features’ answer, not the first one, before an Enter held meanwhile acts', async () => {
    // people and pages answer at once; once the features' providers are in, Tasks finds the exact task
    const all: providers.SearchProvider[] = [];
    let land!: () => void;
    vi.mocked(providers.loadProviders).mockReturnValueOnce(new Promise((done) => (land = () => done(all))));
    let tasksAnswer!: (groups: Group[]) => void;
    const later = new Promise<Group[]>((resolve) => (tasksAnswer = resolve));
    gather.mockImplementation((_q, from) => (from === all ? later : Promise.resolve([people])));
    const field = await open('fix the login');
    await screen.findByRole('status', { name: 'Searching' });
    fireEvent.keyDown(field, { key: 'Enter' });
    await act(async () => land());
    // the answer from before the providers were in is not the whole answer: still on its way, nothing done yet
    expect(screen.getByRole('status', { name: 'Searching' })).toBeTruthy();
    expect(added).not.toHaveBeenCalled();
    await act(async () => tasksAnswer([{ name: 'Tasks', hits: [tasks.hits[1]!] }, people]));
    await waitFor(() => expect(here()).toBe('/t/7'));
    expect(added).not.toHaveBeenCalled();
  });

  it('opens a row the arrows picked, exact or not', async () => {
    gather.mockResolvedValue([tasks]);
    const field = await open('fix');
    await screen.findByRole('option', { name: /Fix the login/ });
    fireEvent.keyDown(field, { key: 'ArrowDown' });
    fireEvent.keyDown(field, { key: 'ArrowDown' });
    expect(screen.getByRole('option', { name: /Fix the login/ }).getAttribute('aria-selected')).toBe('true');
    expect(screen.getByText('↵ Open')).toBeTruthy();
    fireEvent.keyDown(field, { key: 'Enter' });
    await waitFor(() => expect(here()).toBe('/t/7'));
    expect(added).not.toHaveBeenCalled();
  });

  it('holds an Enter pressed while results are on their way, then does what the results say', async () => {
    let respond!: (groups: Group[]) => void;
    gather.mockReturnValue(new Promise<Group[]>((resolve) => (respond = resolve)));
    const field = await open('QA Owner');
    fireEvent.keyDown(field, { key: 'Enter' });
    expect(added).not.toHaveBeenCalled();
    expect(screen.getByRole('combobox', { name: 'Search' })).toBeTruthy();
    await act(async () => respond([people]));
    await waitFor(() => expect(here()).toBe('/team/qa'));
    expect(added).not.toHaveBeenCalled();
    expect(asked).not.toHaveBeenCalled();
  });

  it('adds, not opens, when the results for an Enter held while they came match only in part', async () => {
    let respond!: (groups: Group[]) => void;
    gather.mockReturnValue(new Promise<Group[]>((resolve) => (respond = resolve)));
    const field = await open('QA');
    fireEvent.keyDown(field, { key: 'Enter' });
    await act(async () => respond([people]));
    await waitFor(() => expect(added).toHaveBeenCalledTimes(1));
    expect(added.mock.calls[0]?.[1]).toEqual({ title: 'QA' });
    expect(here()).toBe('/tasks');
  });

  it('never presses the foot’s ＋ New or Ask Tico on Enter, even with the pointer over them', async () => {
    gather.mockResolvedValue([people]);
    const field = await open('QA Owner');
    // the foot's buttons show before the results arrive: wait for the row the arrows will pick
    await screen.findByRole('option', { name: /QA Owner/ });
    const ask = await askButton();
    await screen.findByRole('option', { name: /QA Owner/ });
    const add = screen.getByRole('button', { name: '＋ New' });
    for (const b of [ask, add]) {
      fireEvent.pointerMove(b);
      fireEvent.mouseEnter(b);
    }
    fireEvent.keyDown(field, { key: 'ArrowDown' });
    fireEvent.keyDown(field, { key: 'ArrowUp' });
    expect(screen.getByRole('option', { name: /QA Owner/ }).getAttribute('aria-selected')).toBe('true');
    fireEvent.keyDown(field, { key: 'Enter' });
    await waitFor(() => expect(here()).toBe('/team/qa'));
    expect(asked).not.toHaveBeenCalled();
    expect(added).not.toHaveBeenCalled();
  });

  it('leaves an Enter that commits an input method’s word to the input method', async () => {
    gather.mockResolvedValue([people]);
    const field = await open('QA');
    await screen.findByRole('option', { name: /QA Owner/ });
    fireEvent.keyDown(field, { key: 'Enter', isComposing: true });
    // Safari sends the committing Enter after compositionend, marked only by key code 229
    fireEvent.keyDown(field, { key: 'Enter', keyCode: 229 });
    expect(asked).not.toHaveBeenCalled();
    expect(added).not.toHaveBeenCalled();
    expect(here()).toBe('/tasks');
    expect(screen.getByRole('combobox', { name: 'Search' })).toBeTruthy();
  });

  it('hands the words to Tico when Ask Tico is clicked, and to the New task box when ＋ New is', async () => {
    gather.mockResolvedValue([people]);
    await open('  where is QA  ');
    const ask = await askButton();
    expect(ask.tagName).toBe('BUTTON');
    fireEvent.click(ask);
    await waitFor(() => expect(asked).toHaveBeenCalledTimes(1));
    expect(asked.mock.calls[0]?.[1]).toEqual({ text: 'where is QA' });
    expect(added).not.toHaveBeenCalled();
    expect(screen.queryByRole('combobox', { name: 'Search' })).toBeNull();

    act(() => openSearch('  where is QA  '));
    fireEvent.click(await screen.findByRole('button', { name: '＋ New' }));
    await waitFor(() => expect(added).toHaveBeenCalledTimes(1));
    expect(added.mock.calls[0]?.[1]).toEqual({ title: 'where is QA' });
    expect(asked).toHaveBeenCalledTimes(1);
    expect(here()).toBe('/tasks');
  });
});
