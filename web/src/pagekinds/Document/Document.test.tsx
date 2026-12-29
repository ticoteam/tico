import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import { expectHeadAndTabs, showPage, stateTests, TABS } from '@/pagekinds/_parts/test-page';
import { TrailContext } from '@/shell';
import { Document } from './Document';

/* the trail the frame would draw over the case: its pipeline's board is the step up */
const TRAIL = [{ label: 'Fernhill', to: '/' }, { label: 'Tasks', to: '/tasks' }, { label: 'Support', to: '/tasks/p1' }, { label: 'Case' }];
const Case = () => (
  <TrailContext value={TRAIL}>
    <Document title="Case" path="/tasks/p1/12" body={null} />
  </TrailContext>
);

describe('Document', () => {
  it('reads the body as an article, with the outline beside it and the decision under it', async () => {
    const main = await showPage(
      <Document
        title="Spec"
        path="/tasks/t1/spec"
        tabs={TABS}
        body={<p>Reading text</p>}
        side={<a href="#goals">Goals</a>}
        foot={<button type="button">Approve</button>}
      />,
    );
    expectHeadAndTabs(main, 'Spec', '/tasks/t1/spec');
    expect(within(within(main).getByRole('article')).getByText('Reading text')).toBeTruthy();
    expect(within(within(main).getByRole('complementary', { name: 'Outline' })).getByRole('link', { name: 'Goals' })).toBeTruthy();
    expect(within(main).getByRole('button', { name: 'Approve' })).toBeTruthy();
  });

  describe('opened from a thread', () => {
    afterEach(() => {
      delete document.documentElement.dataset.layout;
    });
    const CASE = '/tasks/p1/12/email?chat=agent%3Agm&via=thread';
    const open = async (entries: string[]) => {
      const root = createRootRoute({ component: Case });
      const router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: entries, initialIndex: entries.length - 1 }) });
      render(<RouterProvider router={router} />);
      return { router, main: await screen.findByRole('main') };
    };

    it('with nothing in the app before it, closes up to its parent and keeps the thread beside', async () => {
      const { router, main } = await open([CASE]);
      fireEvent.click(within(main).getByRole('button', { name: 'Close' }));
      await waitForPath(router, '/tasks/p1');
      expect(router.state.location.search).toEqual({ chat: 'agent:gm' });
    });

    it("on a phone, the head's back arrow goes back to the thread too", async () => {
      document.documentElement.dataset.layout = 'cards';
      const { router, main } = await open(['/team/gm', CASE]);
      fireEvent.click(within(main).getByRole('button', { name: 'Back' }));
      await waitForPath(router, '/team/gm');
    });

    it('opened any other way, has no ✕ and its back arrow goes up the trail', async () => {
      const main = await showPage(<Case />, '/tasks/p1/12');
      expect(within(main).queryByRole('button', { name: 'Close' })).toBeNull();
      expect(within(main).getByRole('link', { name: 'Back to Support' }).getAttribute('href')).toBe('/tasks/p1');
    });
  });

  stateTests('Spec', (s) => <Document title="Spec" path="/tasks/t1/spec" body={null} {...s} />);
});

async function waitForPath(router: { state: { location: { pathname: string } } }, path: string) {
  await waitFor(() => expect(router.state.location.pathname).toBe(path));
}
