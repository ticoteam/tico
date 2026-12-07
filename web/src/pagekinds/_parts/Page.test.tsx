import { useState } from 'react';
import { act, fireEvent, render, screen, within } from '@testing-library/react';
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { TrailContext } from '@/shell';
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
});
