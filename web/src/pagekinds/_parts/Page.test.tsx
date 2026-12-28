import { useState } from 'react';
import { act, fireEvent, render, screen, within } from '@testing-library/react';
import { createMemoryHistory, createRootRoute, createRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { CardsContext } from '@/kit/Popover';
import { StripSlotContext, TrailContext } from '@/shell';
import { Page } from './Page';
import { PageHead } from './PageHead';
import { showPage } from './test-page';

afterEach(() => {
  vi.restoreAllMocks();
});

describe('PageHead rename and back link safety', () => {
  it('cancels renaming when path changes so the previous title never overwrites the next page', async () => {
    const renameB = vi.fn();
    function Harness() {
      const [id, setId] = useState<'a' | 'b'>('a');
      return (
        <main>
          <button type="button" onClick={() => setId('b')}>
            Next page
          </button>
          <PageHead title={id === 'a' ? 'Doc A' : 'Doc B'} path={`/library/${id}`} onRename={id === 'a' ? vi.fn() : renameB} />
        </main>
      );
    }
    const main = await showPage(<Harness />, '/library/a');
    fireEvent.click(within(main).getByRole('heading', { level: 1, name: 'Doc A' }));
    const input = within(main).getByRole('textbox', { name: 'Title' });
    fireEvent.change(input, { target: { value: 'Doc A edited' } });
    fireEvent.click(within(main).getByRole('button', { name: 'Next page' }));
    expect(within(main).queryByRole('textbox', { name: 'Title' })).toBeNull();
    expect(within(main).getByRole('heading', { level: 1, name: 'Doc B' })).toBeTruthy();
    expect(renameB).not.toHaveBeenCalled();
  });

  it('ignores modifier clicks and non-primary clicks on the back link instead of calling history.back', async () => {
    const trail = [{ label: 'Acme', to: '/' }, { label: 'Tasks', to: '/tasks' }, { label: 'Detail' }];
    const root = createRootRoute({
      component: () => (
        <TrailContext value={trail}>
          <PageHead title="Detail" path="/tasks/1" />
        </TrailContext>
      ),
    });
    const history = createMemoryHistory({ initialEntries: ['/tasks', '/tasks/1'], initialIndex: 1 });
    const router = createRouter({ routeTree: root, history });
    const backSpy = vi.spyOn(router.history, 'back');
    render(<RouterProvider router={router} />);
    await act(async () => {
      await router.navigate({ to: '/tasks' as never });
      await router.navigate({ to: '/tasks/1' as never });
    });
    const link = await screen.findByRole('link', { name: 'Back to Tasks' });
    fireEvent.click(link, { metaKey: true, button: 0 });
    fireEvent.click(link, { ctrlKey: true, button: 0 });
    fireEvent.click(link, { shiftKey: true, button: 0 });
    fireEvent.click(link, { button: 1 });
    expect(backSpy).not.toHaveBeenCalled();
  });

  it('collapses the desktop h1 row into a matching SectionStrip slot while keeping h1 accessible', async () => {
    function Harness() {
      const [host, setHost] = useState<HTMLElement | null>(null);
      const [keepHead, setKeepHead] = useState(false);
      return (
        <CardsContext value={false}>
          <StripSlotContext value={{ host, openLabel: 'Routines', setHost }}>
            <nav aria-label="Automations pages">
              <div data-testid="strip-end" ref={setHost} />
            </nav>
            <main>
              <button type="button" onClick={() => setKeepHead(true)}>
                Keep head
              </button>
              <PageHead
                title="Routines"
                path="/company/routines"
                keepHead={keepHead}
                scopeClass="rr"
                actions={<button type="button">Add routine</button>}
              />
            </main>
          </StripSlotContext>
        </CardsContext>
      );
    }

    const root = createRootRoute({ component: Harness });
    const router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: ['/company/routines'] }) });
    render(<RouterProvider router={router} />);
    const h1 = await screen.findByRole('heading', { level: 1, name: 'Routines' });

    expect(h1.className).toContain('sr-only');
    expect(document.querySelector('header.pk-head')).toBeNull();
    const end = screen.getByTestId('strip-end');
    expect(within(end).getByRole('button', { name: 'Add routine' })).toBeTruthy();
    expect(end.querySelector('.desk-kids-acts.rr')).toBeTruthy();

    // keepHead preserves the full header inside main
    fireEvent.click(screen.getByRole('button', { name: 'Keep head' }));
    expect(document.querySelector('header.pk-head')).toBeTruthy();
    expect(within(document.querySelector<HTMLElement>('header.pk-head')!).getByRole('button', { name: 'Add routine' })).toBeTruthy();
  });
});

it('shows a waiting page’s bars at once, the router having waited already, and a page’s own wait after a moment', async () => {
  const waits = () => <Page kind="list" title="Tasks" path="/tasks" state="loading" skeleton={<p>bars</p>}>{null}</Page>;
  const show = (route: object) => {
    const root = createRootRoute();
    const tasks = createRoute({ getParentRoute: () => root, path: '/tasks', ...route });
    const router = createRouter({ routeTree: root.addChildren([tasks]), history: createMemoryHistory({ initialEntries: ['/tasks'] }), defaultPendingMs: 0 });
    return render(<RouterProvider router={router} />);
  };
  const waiting = show({ loader: () => new Promise<void>(() => {}), pendingComponent: waits });
  await screen.findByRole('main', { name: 'Tasks' });
  expect(screen.getByText('bars')).toBeTruthy();
  waiting.unmount();
  show({ component: waits });
  await screen.findByRole('main', { name: 'Tasks' });
  expect(screen.queryByText('bars')).toBeNull();
});
