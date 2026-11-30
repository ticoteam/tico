import { createMemoryHistory, createRootRoute, createRouter } from '@tanstack/react-router';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi, type MockInstance } from 'vitest';
import { registry, type AnyAction } from '@/actions';
import { bind } from '@/actions/bind';
import * as results from './results';
import type { Group } from './results';
import { SearchDialog } from './SearchDialog';
import { closeSearch, openSearch } from './state';

// Words typed into search reach Tico only through the Ask Tico button: Enter in the field opens a result or does nothing.
vi.mock('@/tico/dot', () => ({ Dot: () => <span className="dot" />, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));
vi.mock('./results', async (importOriginal) => {
  const original = await importOriginal<typeof results>();
  return { ...original, gather: vi.fn(), remember: vi.fn() };
});

const gather = vi.mocked(results.gather);
const people: Group = { name: 'People', hits: [{ key: 'bot:qa', title: 'QA Owner', run: { id: 'shell.goTo', input: { to: '/team/qa' } } }] };

async function open(q: string) {
  render(<SearchDialog />);
  act(() => openSearch(q));
  return screen.findByRole('combobox', { name: 'Search' });
}
const askButton = () => screen.findByRole('button', { name: /Ask Tico about/ });

// What reaches Tico is the tico.ask action's own run; a chosen result moves this router through shell.goTo.
const newRouter = () => createRouter({ routeTree: createRootRoute(), history: createMemoryHistory({ initialEntries: ['/tasks'] }) });
let asked: MockInstance<AnyAction['run']>;
let router: ReturnType<typeof newRouter>;
beforeEach(() => {
  vi.stubGlobal('fetch', async () => new Response(null, { status: 500 }));
  asked = vi.spyOn(registry.get('tico.ask') as AnyAction, 'run').mockResolvedValue(undefined);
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

describe('Search Enter never hands the words to Tico', () => {
  it('does nothing on Enter when nothing matched', async () => {
    gather.mockResolvedValue([]);
    const field = await open('zzz');
    await askButton();
    expect(screen.queryAllByRole('option')).toEqual([]);
    fireEvent.keyDown(field, { key: 'Enter' });
    fireEvent.keyDown(field, { key: 'ArrowDown' });
    fireEvent.keyDown(field, { key: 'Enter' });
    expect(asked).not.toHaveBeenCalled();
    expect(screen.getByRole('combobox', { name: 'Search' })).toBeTruthy();
  });

  it('does nothing on Enter while results are on their way, then opens the first one once it arrives', async () => {
    let respond!: (groups: Group[]) => void;
    gather.mockReturnValue(new Promise<Group[]>((resolve) => (respond = resolve)));
    const field = await open('QA');
    await askButton();
    fireEvent.keyDown(field, { key: 'Enter' });
    expect(screen.getByRole('combobox', { name: 'Search' })).toBeTruthy();
    await act(async () => respond([people]));
    await screen.findByRole('option', { name: /QA Owner/ });
    fireEvent.keyDown(field, { key: 'Enter' });
    await waitFor(() => expect(router.state.location.pathname).toBe('/team/qa'));
    expect(asked).not.toHaveBeenCalled();
  });

  it('opens the selected result on Enter with the pointer over Ask Tico, and the arrows never land on it', async () => {
    gather.mockResolvedValue([people]);
    const field = await open('QA');
    const ask = await askButton();
    fireEvent.pointerMove(ask);
    fireEvent.mouseEnter(ask);
    fireEvent.keyDown(field, { key: 'ArrowDown' });
    fireEvent.keyDown(field, { key: 'ArrowUp' });
    expect(screen.getByRole('option', { name: /QA Owner/ }).getAttribute('aria-selected')).toBe('true');
    fireEvent.keyDown(field, { key: 'Enter' });
    await waitFor(() => expect(router.state.location.pathname).toBe('/team/qa'));
    expect(asked).not.toHaveBeenCalled();
  });

  it('leaves an Enter that commits an input method’s word to the input method', async () => {
    gather.mockResolvedValue([people]);
    const field = await open('QA');
    await screen.findByRole('option', { name: /QA Owner/ });
    fireEvent.keyDown(field, { key: 'Enter', isComposing: true });
    // Safari sends the committing Enter after compositionend, marked only by key code 229
    fireEvent.keyDown(field, { key: 'Enter', keyCode: 229 });
    expect(asked).not.toHaveBeenCalled();
    expect(router.state.location.pathname).toBe('/tasks');
    expect(screen.getByRole('combobox', { name: 'Search' })).toBeTruthy();
  });

  it('hands the words to Tico when Ask Tico is clicked, and closes', async () => {
    gather.mockResolvedValue([people]);
    await open('  where is QA  ');
    const ask = await askButton();
    expect(ask.tagName).toBe('BUTTON');
    fireEvent.click(ask);
    await waitFor(() => expect(asked).toHaveBeenCalledTimes(1));
    expect(asked.mock.calls[0]?.[1]).toEqual({ text: 'where is QA' });
    expect(router.state.location.pathname).toBe('/tasks');
    expect(screen.queryByRole('combobox', { name: 'Search' })).toBeNull();
  });
});
