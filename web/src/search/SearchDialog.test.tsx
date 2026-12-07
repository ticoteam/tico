import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRouter } from '@tanstack/react-router';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { bind } from '@/actions/bind';
import { forgetRecentViews, noteView, queryClient, setRecentHere } from '@/data';
import { holdToasts } from '@/kit/Toast';
import { loadProviders } from './providers';
import * as results from './results';
import type { Group } from './results';
import { SearchDialog } from './SearchDialog';
import { closeSearch, openSearch } from './state';

vi.mock('@/tico/dot', () => ({ Dot: () => <span className="dot" />, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));
vi.mock('./results', async (importOriginal) => {
  const original = await importOriginal<typeof results>();
  return { ...original, gather: vi.fn(original.gather) };
});

const QA = { id: 'bot:qa', kind: 'agent', name: 'QA Owner', slug: 'qa', team: 'Engineering' };

// The features' providers load on the first open. Landing mid-test they search again and redraw the list, so a row the
// test already holds is gone. Load them first: every open then starts with all of them.
beforeAll(() => loadProviders());
beforeEach(() => {
  queryClient.setQueryData(['directory'], { actors: [QA], byId: { [QA.id]: QA } });
  // The server's own search fails (a 500: not a restart or a drop, which the client would send again for a minute).
  vi.stubGlobal('fetch', async () => new Response(null, { status: 500 }));
});
afterEach(() => {
  act(() => closeSearch());
  bind({ router: null });
  queryClient.clear();
  vi.unstubAllGlobals();
});

describe('Search @s1209', () => {
  it('anchors to the menu inside the desktop frame', async () => {
    render(
      <>
        <div className="shell-frame">
          <div className="shell-place" data-sheet="menu">
            <nav className="nav" />
          </div>
        </div>
        <SearchDialog />
      </>,
    );
    vi.spyOn(screen.getByRole('navigation'), 'getBoundingClientRect').mockReturnValue(new DOMRect(320, 12, 240, 800));
    act(() => openSearch());
    const popup = await screen.findByRole('dialog', { name: 'Search' });
    expect(popup.style.left).toBe('320px');
    expect(popup.style.top).toBe('12px');
  });

  describe('under the title bar (J1c)', () => {
    const ME = 'Tico Team\u0000human:chris';
    const titleBar = () => {
      render(
        <>
          <header className="shell-title">
            <button type="button" className="shell-search">
              Search Fernhill
            </button>
          </header>
          <SearchDialog />
        </>,
      );
      vi.spyOn(screen.getByRole('button', { name: 'Search Fernhill' }), 'getBoundingClientRect').mockReturnValue(new DOMRect(500, 8, 360, 32));
    };
    beforeEach(() => {
      setRecentHere(ME, '');
      noteView({ key: 'page:/company/strategy', to: '/company/strategy', trail: ['Company', 'Strategy'] });
      noteView({ key: 'page:/company/strategy/strategy', to: '/company/strategy/strategy', trail: ['Company', 'Strategy'] });
    });
    afterEach(() => {
      forgetRecentViews();
      setRecentHere('', '');
      delete document.documentElement.dataset.layout;
    });

    it('drops centred just under the search box; it grows from it only when pressed, never from the keyboard', async () => {
      titleBar();
      act(() => openSearch());
      const popup = await screen.findByRole('dialog', { name: 'Search' });
      expect(popup.style.top).toBe('46px');
      expect(popup.style.getPropertyValue('--pal-cx')).toBe('680px');
      expect(popup.style.left).toBe('');
      expect(popup.classList.contains('is-under')).toBe(true);
      expect(popup.classList.contains('is-grow')).toBe(false);
      act(() => closeSearch());
      await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Search' })).toBeNull());
      act(() => openSearch('', { grow: true }));
      expect((await screen.findByRole('dialog', { name: 'Search' })).classList.contains('is-grow')).toBe(true);
    });

    it('with nothing typed shows Recent (each view once), Go to and Team side by side; typing gives way to what is found', async () => {
      titleBar();
      act(() => openSearch());
      const popup = await screen.findByRole('dialog', { name: 'Search' });
      expect(popup.classList.contains('is-cols')).toBe(true);
      const list = screen.getByRole('listbox', { name: 'Search' });
      expect(within(list).getAllByRole('group').map((g) => g.getAttribute('aria-label'))).toEqual(['Recent', 'Go to', 'Team']);
      expect(within(screen.getByRole('group', { name: 'Recent' })).getAllByRole('option').map((o) => o.textContent)).toEqual(['Company › Strategy']);
      const go = within(screen.getByRole('group', { name: 'Go to' })).getAllByRole('option');
      expect(go.slice(0, 3).map((o) => o.textContent)).toEqual(['Tasks', 'Calendar', 'Inbox']);
      // a section's page by its own name, set in under it
      const strategy = go.find((o) => o.textContent === 'Strategy')!;
      expect(strategy.classList.contains('is-sub')).toBe(true);
      expect(strategy.previousElementSibling?.textContent).toBe('Company');
      expect(within(screen.getByRole('group', { name: 'Team' })).getByRole('option', { name: /QA Owner/ })).toBeTruthy();

      fireEvent.change(screen.getByRole('combobox', { name: 'Search' }), { target: { value: 'QA' } });
      await screen.findByRole('option', { name: /QA Owner/ });
      expect(screen.getByRole('button', { name: 'All' }).getAttribute('aria-pressed')).toBe('true');
      expect(screen.queryByRole('group', { name: 'Go to' })).toBeNull();
    });

    it('moves up and down within a column and left and right across them', async () => {
      titleBar();
      act(() => openSearch());
      const field = await screen.findByRole('combobox', { name: 'Search' });
      const lit = () => document.getElementById(field.getAttribute('aria-activedescendant') ?? '')?.textContent;
      fireEvent.keyDown(field, { key: 'ArrowDown' });
      expect(lit()).toBe('Company › Strategy');
      fireEvent.keyDown(field, { key: 'ArrowRight' });
      expect(lit()).toBe('Tasks');
      fireEvent.keyDown(field, { key: 'ArrowDown' });
      expect(lit()).toBe('Calendar');
      // a shorter column: its last row
      fireEvent.keyDown(field, { key: 'ArrowRight' });
      expect(lit()).toMatch(/QA Owner/);
      fireEvent.keyDown(field, { key: 'ArrowRight' });
      expect(lit()).toBe('Company › Strategy');
      fireEvent.keyDown(field, { key: 'ArrowLeft' });
      expect(lit()).toMatch(/QA Owner/);
      fireEvent.keyDown(field, { key: 'ArrowLeft' });
      fireEvent.keyDown(field, { key: 'ArrowUp' });
      // up from the top of a column: its last row
      expect(lit()).toBe('Settings');
    });

    it('with words typed shows All as columns: People first, two kinds beside it, the rest stacked in the third; a pill narrows, pressed again All', async () => {
      const go = (to: string) => ({ id: 'shell.goTo', input: { to } });
      const found: Group[] = [
        { name: 'Tasks', hits: [{ key: 'task:1', title: 'QA checklist', run: go('/t/1') }, { key: 'task:2', title: 'Fix the QA flake', run: go('/t/2') }] },
        {
          name: 'People',
          hits: [
            { key: 'bot:qa', title: 'QA Owner', run: go('/team/qa') },
            { key: 'human:quinn', title: 'Quinn QA', run: go('/team/quinn') },
          ],
        },
        { name: 'Threads', hits: [{ key: 'thread:a', title: 'qa notes', run: go('/threads/a') }] },
        { name: 'Settings', hits: [{ key: 'settings:qa', title: 'Settings, QA', run: go('/settings/qa') }] },
        { name: 'Files', hits: [{ key: 'file:a', title: 'QA plan.pdf', run: go('/library/a') }] },
      ];
      const router = createRouter({ routeTree: createRootRoute(), history: createMemoryHistory({ initialEntries: ['/tasks'] }) });
      bind({ router });
      await vi.mocked(results.gather).withImplementation(
        async () => found,
        async () => {
          titleBar();
          act(() => openSearch('qa'));
          const popup = await screen.findByRole('dialog', { name: 'Search' });
          const field = screen.getByRole('combobox', { name: 'Search' });
          await screen.findByRole('option', { name: /QA Owner/ });
          expect(screen.getByRole('button', { name: 'All' }).getAttribute('aria-pressed')).toBe('true');
          expect(popup.classList.contains('is-cols')).toBe(true);
          expect(popup.style.getPropertyValue('--cols')).toBe('3');
          const list = screen.getByRole('listbox', { name: 'All' });
          expect([...list.children].map((c) => within(c as HTMLElement).getAllByRole('group').map((g) => g.getAttribute('aria-label')))).toEqual([
            ['People'],
            ['Tasks'],
            ['Comments', 'Settings', 'Files'],
          ]);

          const lit = () => document.getElementById(field.getAttribute('aria-activedescendant') ?? '')?.textContent;
          fireEvent.keyDown(field, { key: 'ArrowDown' });
          expect(lit()).toBe('QA Owner');
          fireEvent.keyDown(field, { key: 'ArrowRight' });
          expect(lit()).toBe('QA checklist');
          fireEvent.keyDown(field, { key: 'ArrowRight' });
          fireEvent.keyDown(field, { key: 'ArrowDown' });
          expect(lit()).toBe('Settings, QA');

          fireEvent.click(screen.getByRole('button', { name: 'Tasks 2' }));
          expect(popup.classList.contains('is-cols')).toBe(false);
          expect(within(screen.getByRole('listbox', { name: 'Tasks' })).getAllByRole('option').map((o) => o.textContent)).toEqual(['QA checklist', 'Fix the QA flake']);
          fireEvent.click(screen.getByRole('button', { name: 'Tasks 2' }));
          expect(popup.classList.contains('is-cols')).toBe(true);

          // the words name the agent: lit in its column, and Enter opens it
          fireEvent.change(field, { target: { value: 'QA Owner' } });
          await waitFor(() => expect(lit()).toBe('QA Owner'));
          expect(screen.getByText('↵ Open')).toBeTruthy();
          fireEvent.keyDown(field, { key: 'Enter' });
          await waitFor(() => expect(router.state.location.pathname).toBe('/team/qa'));
        },
      );
    });

    it('lights the Team row the arrows reach, though Recent holds the same teammate', async () => {
      // QA Owner was opened from Search before: in Search's own Recent by the same key Team lists them by
      localStorage.setItem(
        'tico-next:search-recent.v2',
        JSON.stringify({ who: ME, hits: [{ key: 'bot:qa', title: 'QA Owner', run: { id: 'shell.goTo', input: { to: '/team/qa' } } }] }),
      );
      titleBar();
      act(() => openSearch());
      const field = await screen.findByRole('combobox', { name: 'Search' });
      expect(within(screen.getByRole('group', { name: 'Recent' })).getByRole('option', { name: /QA Owner/ })).toBeTruthy();
      fireEvent.keyDown(field, { key: 'ArrowLeft' });
      fireEvent.keyDown(field, { key: 'ArrowLeft' });
      const lit = document.getElementById(field.getAttribute('aria-activedescendant') ?? '')!;
      expect(screen.getByRole('group', { name: 'Team' }).contains(lit)).toBe(true);
      expect(lit.getAttribute('aria-selected')).toBe('true');
    });

    it('gives the one list back when the window narrows to the phone while open, keeping the field', async () => {
      titleBar();
      act(() => openSearch());
      const popup = await screen.findByRole('dialog', { name: 'Search' });
      const field = screen.getByRole('combobox', { name: 'Search' });
      expect(popup.classList.contains('is-cols')).toBe(true);
      act(() => {
        document.documentElement.dataset.layout = 'cards';
      });
      await waitFor(() => expect(popup.classList.contains('is-cols')).toBe(false));
      expect(popup.classList.contains('is-under')).toBe(false);
      expect(popup.style.top).toBe('');
      expect(await screen.findByRole('group', { name: 'Recent views' })).toBeTruthy();
      expect(document.activeElement).toBe(field);
    });

    it('measures again on a resize, and widened from the phone while open gets the columns', async () => {
      titleBar();
      act(() => openSearch());
      const popup = await screen.findByRole('dialog', { name: 'Search' });
      vi.spyOn(screen.getByRole('button', { name: 'Search Fernhill', hidden: true }), 'getBoundingClientRect').mockReturnValue(new DOMRect(200, 8, 360, 32));
      act(() => {
        window.dispatchEvent(new Event('resize'));
      });
      await waitFor(() => expect(popup.style.getPropertyValue('--pal-cx')).toBe('380px'));
      act(() => closeSearch());
      await waitFor(() => expect(screen.queryByRole('dialog', { name: 'Search' })).toBeNull());

      // opened on the phone's cards, then the window widens to the sheets
      document.documentElement.dataset.layout = 'cards';
      act(() => openSearch());
      const narrow = await screen.findByRole('dialog', { name: 'Search' });
      expect(narrow.classList.contains('is-cols')).toBe(false);
      act(() => {
        delete document.documentElement.dataset.layout;
      });
      await waitFor(() => expect(narrow.classList.contains('is-cols')).toBe(true));
      expect(narrow.classList.contains('is-under')).toBe(true);
      expect(narrow.style.getPropertyValue('--pal-cx')).toBe('380px');
    });

    it('on a phone keeps the one list from the top, whatever is drawn', async () => {
      document.documentElement.dataset.layout = 'cards';
      titleBar();
      act(() => openSearch());
      const popup = await screen.findByRole('dialog', { name: 'Search' });
      expect(popup.classList.contains('is-under')).toBe(false);
      expect(popup.classList.contains('is-cols')).toBe(false);
      expect(await screen.findByRole('group', { name: 'Recent views' })).toBeTruthy();
      expect(screen.queryByRole('group', { name: 'Go to' })).toBeNull();
    });
  });

  it('opened over a layer (a task open over the page), shows in that layer, not under its hiding of the rest', async () => {
    const layer = document.body.appendChild(document.createElement('div'));
    const letGo = holdToasts(layer);
    render(<SearchDialog />);
    act(() => openSearch());
    const popup = await screen.findByRole('dialog', { name: 'Search' });
    expect(layer.contains(popup)).toBe(true);
    act(() => closeSearch());
    letGo();
    layer.remove();
  });

  it('keeps what was typed when the layer under it closes (Back closes the task) and it moves out of it', async () => {
    const layer = document.body.appendChild(document.createElement('div'));
    const letGo = holdToasts(layer);
    render(<SearchDialog />);
    act(() => openSearch());
    fireEvent.change(await screen.findByRole('combobox', { name: 'Search' }), { target: { value: 'invoice' } });
    act(() => letGo());
    layer.remove();
    await waitFor(() => expect(layer.contains(document.querySelector('.pal-off'))).toBe(false));
    expect((screen.getByRole('combobox', { name: 'Search' }) as HTMLInputElement).value).toBe('invoice');
  });

  it('closes on a click off the palette, even with the shell drawn over it', async () => {
    render(
      <>
        <div className="shell-frame" style={{ position: 'relative', zIndex: 1 }} />
        <SearchDialog />
      </>,
    );
    act(() => openSearch());
    await screen.findByRole('combobox', { name: 'Search' });
    const off = document.querySelector('.pal-off');
    expect(off).toBeTruthy();
    fireEvent.pointerDown(off!, { button: 0 });
    fireEvent.mouseDown(off!, { button: 0 });
    fireEvent.pointerUp(off!, { button: 0 });
    fireEvent.mouseUp(off!, { button: 0 });
    fireEvent.click(off!, { button: 0 });
    await waitFor(() => expect(screen.queryByRole('combobox', { name: 'Search' })).toBeNull());
  });

  it('finds a teammate by name and opens their page; a button in the foot hands the words to Tico', async () => {
    // a choice runs through the action layer (shell.goTo), which moves this router
    const router = createRouter({ routeTree: createRootRoute(), history: createMemoryHistory({ initialEntries: ['/tasks'] }) });
    bind({ router });
    render(
      <QueryClientProvider client={queryClient}>
        <SearchDialog />
      </QueryClientProvider>,
    );
    act(() => openSearch());
    const field = await screen.findByRole('combobox', { name: 'Search' });
    fireEvent.change(field, { target: { value: 'QA' } });
    // All, the teammate on top (no task is found: the server's search fails here)
    const people = await screen.findByRole('listbox', { name: 'All' });
    await within(people).findByRole('option', { name: /QA Owner/ });
    expect(screen.getByRole('button', { name: 'All' }).getAttribute('aria-pressed')).toBe('true');
    expect(within(people).getAllByRole('option')[0]!.textContent).toContain('QA Owner');
    expect(within(people).getByRole('option', { name: /QA Owner/ })).toBeTruthy();
    expect(screen.getAllByRole('option').some((o) => o.textContent?.includes('Ask Tico'))).toBe(false);
    expect(await screen.findByRole('button', { name: 'Ask Tico about QA' })).toBeTruthy();
    fireEvent.click(within(people).getByRole('option', { name: /QA Owner/ }));
    await waitFor(() => expect(router.state.location.pathname).toBe('/team/qa'));
    expect(screen.queryByRole('combobox', { name: 'Search' })).toBeNull();
  });

  it('with nothing typed lists Recent views; a row opens that view and closes, and typing gives way to results', async () => {
    const router = createRouter({ routeTree: createRootRoute(), history: createMemoryHistory({ initialEntries: ['/library/docs/d1'] }) });
    bind({ router });
    const me = 'Tico Team\u0000human:chris';
    setRecentHere(me, '');
    noteView({ key: 'page:/tasks/product', to: '/tasks/product?who=me', trail: ['Tasks', 'Product'] });
    noteView({ key: 'task:12', to: '/tasks/product?task=12', trail: ['Tasks', 'Product', 'Fix the login bug'] });
    noteView({ key: 'page:/library/docs/d1', to: '/library/docs/d1', trail: ['Library', 'Docs', 'Release notes'] });
    setRecentHere(me, 'page:/library/docs/d1');
    render(
      <QueryClientProvider client={queryClient}>
        <SearchDialog />
      </QueryClientProvider>,
    );
    act(() => openSearch());
    const views = await screen.findByRole('group', { name: 'Recent views' });
    expect(within(views).getAllByRole('option').map((o) => o.textContent)).toEqual(['Tasks › Product › Fix the login bug', 'Tasks › Product']);

    const field = screen.getByRole('combobox', { name: 'Search' });
    fireEvent.change(field, { target: { value: 'QA' } });
    await screen.findByRole('listbox', { name: 'All' });
    expect(screen.queryByRole('group', { name: 'Recent views' })).toBeNull();
    fireEvent.change(field, { target: { value: '' } });
    const again = await screen.findByRole('group', { name: 'Recent views' });

    fireEvent.click(within(again).getByRole('option', { name: /Tasks › Product$/ }));
    await waitFor(() => expect(router.state.location.href).toBe('/tasks/product?who=me'));
    expect(screen.queryByRole('combobox', { name: 'Search' })).toBeNull();
    // Search's own Recent keeps only what was opened from its results
    expect(results.readRecent()).toEqual([]);
    forgetRecentViews();
    setRecentHere('', '');
  });

  it('has the cursor in a field from the moment it opens, and keeps what was typed while it drew', async () => {
    render(<SearchDialog />);
    act(() => {
      openSearch();
      // the press that opened it is not over yet: a field already holds the cursor (iOS raises the keyboard only now)
      const holder = document.activeElement as HTMLInputElement;
      expect(holder.tagName).toBe('INPUT');
      holder.value = 'Q';
    });
    const field = (await screen.findByRole('combobox', { name: 'Search' })) as HTMLInputElement;
    expect(document.activeElement).toBe(field);
    expect(field.value).toBe('Q');
    expect(field.selectionStart).toBe(1);
  });

  it('does not open a result from before the query was cleared', async () => {
    render(<SearchDialog />);
    act(() => openSearch('QA'));
    const field = await screen.findByRole('combobox', { name: 'Search' });
    expect(await screen.findByRole('option', { name: /QA Owner/ })).toBeTruthy();
    fireEvent.change(field, { target: { value: '' } });
    fireEvent.keyDown(field, { key: 'Enter' });
    expect(screen.getByRole('combobox', { name: 'Search' })).toBeTruthy();
    expect(screen.queryByRole('option', { name: /QA Owner/ })).toBeNull();
  });

  it('keeps the selected person when a higher-ranked result arrives', async () => {
    const people: Group = {
      name: 'People',
      hits: [
        { key: 'bot:qa', title: 'QA Owner', run: { id: 'shell.goTo', input: { to: '/team/qa' } } },
        { key: 'bot:qa-reviewer', title: 'QA Reviewer', run: { id: 'shell.goTo', input: { to: '/team/qa-reviewer' } } },
      ],
    };
    const tasks: Group = { name: 'Tasks', hits: [{ key: 'task:1', title: 'QA task', run: { id: 'shell.goTo', input: { to: '/task/1' } } }] };
    let respond!: (groups: Group[]) => void;
    const answer = new Promise<Group[]>((resolve) => (respond = resolve));
    const router = createRouter({ routeTree: createRootRoute(), history: createMemoryHistory({ initialEntries: ['/tasks'] }) });
    bind({ router });
    await vi.mocked(results.gather).withImplementation(
      (_q, _from, _actions, _ctx, _signal, early) => {
        early?.([people]);
        return answer;
      },
      async () => {
        render(<SearchDialog />);
        act(() => openSearch('QA'));
        const field = await screen.findByRole('combobox', { name: 'Search' });
        // All shows the teammates while the rest are on their way; People alone is a press away
        await screen.findByRole('status', { name: 'Searching' });
        fireEvent.click(screen.getByRole('button', { name: 'People 2' }));
        const reviewer = await screen.findByRole('option', { name: /QA Reviewer/ });
        const scroll = vi.fn();
        Object.defineProperty(reviewer, 'scrollIntoView', { value: scroll });
        fireEvent.keyDown(field, { key: 'ArrowDown' });
        fireEvent.keyDown(field, { key: 'ArrowDown' });
        expect(reviewer.getAttribute('aria-selected')).toBe('true');
        expect(scroll).toHaveBeenCalledWith({ block: 'nearest' });
        await act(async () => respond([tasks, people]));
        expect(await screen.findByRole('button', { name: 'Tasks 1' })).toBeTruthy();
        // the pill picked stays, and so does the row on it
        expect(screen.queryByRole('option', { name: /QA task/ })).toBeNull();
        expect(reviewer.getAttribute('aria-selected')).toBe('true');
        fireEvent.keyDown(field, { key: 'Enter' });
        await waitFor(() => expect(router.state.location.pathname).toBe('/team/qa-reviewer'));
      },
    );
  });

  it('draws a person as a circle and an agent as a rounded square, beside a name that already says who', async () => {
    const people: Group = {
      name: 'People',
      hits: [
        { key: 'human:ann', title: 'Ann Lee', lead: { face: { initials: 'AL', hue: 40, name: 'Ann Lee' } }, run: { id: 'shell.goTo', input: { to: '/team/ann' } } },
        { key: 'bot:qa', title: 'QA Owner', lead: { face: { initials: 'QO', hue: 200, bot: true, name: 'QA Owner' } }, run: { id: 'shell.goTo', input: { to: '/team/qa' } } },
      ],
    };
    await vi.mocked(results.gather).withImplementation(
      async () => [people],
      async () => {
        render(<SearchDialog />);
        act(() => openSearch('a'));
        fireEvent.click(await screen.findByRole('button', { name: 'People 2' }));
        const face = (name: RegExp) => screen.getByRole('option', { name }).querySelector('.av')!;
        await screen.findByRole('option', { name: /Ann Lee/ });
        expect(face(/Ann Lee/).className).toBe('av av-22 is-person');
        expect(face(/QA Owner/).className).toBe('av av-22 is-agent');
        expect(face(/QA Owner/).getAttribute('aria-hidden')).toBe('true');
      },
    );
  });

  it('restores focus to the real pre-catcher opener element on close instead of dropping to body or catcher', async () => {
    render(
      <>
        <button type="button">Open search trigger</button>
        <SearchDialog />
      </>,
    );
    const opener = screen.getByRole('button', { name: 'Open search trigger' });
    opener.focus();
    expect(document.activeElement).toBe(opener);
    act(() => openSearch());
    const field = await screen.findByRole('combobox', { name: 'Search' });
    expect(document.activeElement).toBe(field);
    fireEvent.keyDown(field, { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('combobox', { name: 'Search' })).toBeNull());
    expect(document.activeElement).toBe(opener);
  });
});
