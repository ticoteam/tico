import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { useState } from 'react';
import { describe, expect, it, vi } from 'vitest';
import { MenuItem } from '@/kit/Menu';
import { Menu, type MenuNode, type MenuProps } from './Menu';
import { PhoneCards } from './phone';
import { SheetContext, type SheetControls } from './Sheet';

const mate = (id: string, name: string, kind: 'person' | 'agent' = 'agent') => ({ id, name, short: name.slice(0, 2), hue: 200, kind, to: `/team/${id}` });
const row = (id: string, name: string, kids: MenuNode[] = [], more: Partial<Extract<MenuNode, { kind: 'mate' }>> = {}): MenuNode => ({
  kind: 'mate',
  key: `bot:${id}`,
  mate: mate(id, name),
  kids,
  size: kids.reduce((n, k) => n + 1 + k.size, 0),
  ...more,
});
const ENG = { id: 'engineering', name: 'Engineering' };
/* You: the Engineering Manager reports to you, with QA Owner (and E2E Runner under it) and Release Owner under it; Ops
   reports to you with no team; Platform has no head, so it is a row of its own holding Iris. */
const ORG: MenuNode[] = [
  row('em', 'Engineering Manager', [row('qa', 'QA Owner', [row('e2e', 'E2E Runner')]), row('rel', 'Release Owner')], { team: ENG }),
  row('ops', 'Ops'),
  { kind: 'team', key: 'team:platform', team: { id: 'platform', name: 'Platform' }, kids: [row('iris', 'Iris')], size: 1 },
];
const PROPS: MenuProps = {
  company: { mark: 'F', name: 'Fernhill' },
  me: mate('me', 'Maya', 'person'),
  org: ORG,
  counts: { flow: 8 },
};
// the pick's menu: this company, and you (Sign out stands for your rows)
const PICK: Partial<MenuProps> = {
  companyMenu: <MenuItem label="Fernhill" onSelect={() => undefined} />,
  accountMenu: <MenuItem label="Sign out" onSelect={() => undefined} />,
};

async function show(props: Partial<MenuProps> = {}, at = '/tasks') {
  const root = createRootRoute({ component: () => <Menu {...PROPS} {...props} /> });
  const router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: [at] }) });
  render(<RouterProvider router={router} />);
  return screen.findByRole('navigation', { name: 'Main' });
}

describe('Menu', () => {
  it('draws its rows as links, with no Meetings row; the head is the company and you, with no foot under the list @s1188', async () => {
    const nav = await show();
    for (const name of ['Tasks', 'Alignment', 'Permissions', 'Limits', 'Calendar', 'Company', 'Library']) expect(within(nav).getByRole('link', { name: new RegExp(`^${name}`) })).toBeTruthy();
    expect(within(nav).queryByRole('link', { name: /Meetings/ })).toBeNull();
    // Threads and Updates are no rows: conversations are the area's tabs, updates cards in a team's thread
    expect(within(nav).queryByRole('link', { name: /^(Threads|Updates)/ })).toBeNull();
    expect(within(nav).getByRole('link', { name: /^Tasks/ }).getAttribute('aria-current')).toBe('page');
    // concept D (Nov 23): the foot moved into the head; Settings is in the pick's menu
    expect(within(nav).queryByRole('link', { name: 'Settings' })).toBeNull();
    expect(nav.querySelector('.nav-foot')).toBeNull();
    const pick = within(nav).getByRole('button', { name: /^Fernhill/ });
    expect(pick.querySelector('.co-name')?.textContent).toBe('Fernhill');
    expect(pick.querySelector('.co-you')?.textContent).toBe('Maya');
    expect(pick.querySelector('.co-mark .co-badge')).toBeTruthy();
    expect(within(nav).getByRole('link', { name: 'Engineering Manager' })).toBeTruthy();
  });

  it('counts what waits on you on Tasks, where Needs you is on top: no Needs you row of its own', async () => {
    const nav = await show({ pipelines: [{ id: 'eng', name: 'Engineering', to: '/tasks/eng' }] });
    expect(within(nav).queryByRole('link', { name: /^Needs you/ })).toBeNull();
    const tasks = within(nav).getByRole('link', { name: /^Tasks/ });
    expect(tasks.getAttribute('href')).toBe('/tasks');
    // the count beside the pipelines' chevron
    expect(tasks.querySelector('.nav-flow')?.textContent).toBe('8');
    expect(tasks.querySelector('.nav-chev')).toBeTruthy();
    const rows = [...nav.querySelectorAll('.nav-items > .nav-item .nav-label')].map((x) => x.textContent);
    expect(rows).toEqual(['Inbox', 'Tasks', 'Alignment', 'Improve', 'Permissions', 'Limits', 'Rules', 'Calendar', 'Company', 'Library']);
  });

  it('on a view of Needs you (All, Snoozed, Done) marks Tasks, where Needs you is, as the page', async () => {
    for (const folded of [false, true]) {
      const nav = await show({ folded, pipelines: [{ id: 'eng', name: 'Engineering', to: '/tasks/eng' }] }, '/needs-you?view=snoozed');
      // folded, Tasks (with pipelines under it) is the button that opens the menu on it
      expect(within(nav).getByRole(folded ? 'button' : 'link', { name: /^Tasks/ }).getAttribute('aria-current')).toBe('page');
      expect(within(nav).getByRole('link', { name: /^Calendar/ }).getAttribute('aria-current')).toBeNull();
      cleanup();
    }
  });

  it('leaves out pages the person cannot open, the company’s settings too', async () => {
    const nav = await show({ can: page => page !== 'company' && page !== 'settings', ...PICK });
    expect(within(nav).queryByRole('link', { name: /^Company/ })).toBeNull();
    expect(within(nav).getByRole('link', { name: /^Library/ })).toBeTruthy();
    fireEvent.click(within(nav).getByRole('button', { name: /^Fernhill/ }));
    const menu = await screen.findByRole('menu');
    expect(within(menu).queryByRole('menuitem', { name: 'Fernhill settings' })).toBeNull();
    expect(within(menu).getByRole('menuitem', { name: 'Sign out' })).toBeTruthy();
  });

  it('folded, keeps every row as an icon with its name, the company (its one menu) and the "?"; Settings is in the menu', async () => {
    const nav = await show({ folded: true, ...PICK }, '/team/qa');
    // the faces are the rows showing: your direct reports, each folded
    for (const name of ['Tasks', 'Calendar', 'Engineering Manager', 'Ops']) expect(within(nav).getByRole('link', { name })).toBeTruthy();
    // a section with pages under it opens the menu on them
    for (const name of ['Company', 'Library']) expect(within(nav).getByRole('button', { name }).getAttribute('title')).toBe(name);
    expect(within(nav).queryByRole('link', { name: 'Needs you' })).toBeNull();
    expect(within(nav).queryByRole('link', { name: 'QA Owner' })).toBeNull();
    expect(within(nav).queryByRole('link', { name: 'Settings' })).toBeNull();
    expect(within(nav).queryByRole('button', { name: 'Maya' })).toBeNull();
    expect(within(nav).getByRole('button', { name: 'Tico support' })).toBeTruthy();
    expect(within(nav).getByRole('link', { name: 'Tasks' }).textContent).toBe(''); // the folded Dot holds no count
    fireEvent.click(within(nav).getByRole('button', { name: 'Fernhill' }));
    const menu = await screen.findByRole('menu');
    expect(within(menu).getByRole('menuitem', { name: 'Fernhill settings' })).toBeTruthy();
    expect(within(menu).getByRole('menuitem', { name: 'Sign out' })).toBeTruthy();
  });

  it('the pick opens one menu: Companies, the company’s settings, a rule, then you; no My page', async () => {
    const pick = vi.fn();
    const root = createRootRoute({ component: () => <Menu {...PROPS} {...PICK} companyMenu={<MenuItem label="Okafor Garden Tours" onSelect={pick} />} /> });
    const router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: ['/tasks'] }) });
    render(<RouterProvider router={router} />);
    const nav = await screen.findByRole('navigation', { name: 'Main' });
    fireEvent.click(within(nav).getByRole('button', { name: /^Fernhill/ }));
    const menu = await screen.findByRole('menu');
    const rows = [...menu.querySelectorAll('.menu-group-label, [role="menuitem"], [role="separator"]')].map((e) => (e.getAttribute('role') === 'separator' ? '—' : e.textContent));
    expect(rows).toEqual(['Companies', 'Okafor Garden Tours', 'Fernhill settings', '—', 'Sign out']);
    expect(within(menu).queryByText('My page')).toBeNull();
    fireEvent.click(within(menu).getByRole('menuitem', { name: 'Okafor Garden Tours' }));
    expect(pick).toHaveBeenCalledOnce();
    // the company's settings are Settings
    fireEvent.click(within(nav).getByRole('button', { name: /^Fernhill/ }));
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Fernhill settings' }));
    await waitFor(() => expect(router.state.location.pathname).toBe('/settings'));
  });

  it('marks the "?" in the head with Tico support\'s unread count, open and folded, and presses onHelp', async () => {
    const help = vi.fn();
    let nav = await show({ counts: { support: 2 }, onHelp: help });
    const q = within(nav).getByRole('button', { name: 'Tico support, 2 unread' });
    expect(q.closest('.nav-head')).toBeTruthy();
    expect(q.parentElement?.querySelector('.slot-n')?.textContent).toBe('2');
    fireEvent.click(q);
    expect(help).toHaveBeenCalledOnce();
    document.body.innerHTML = '';
    nav = await show({ counts: { support: 3 }, folded: true });
    expect(within(nav).getByRole('button', { name: 'Tico support, 3 unread' }).parentElement?.querySelector('.slot-n')?.textContent).toBe('3');
    document.body.innerHTML = '';
    nav = await show();
    expect(within(nav).getByRole('button', { name: 'Tico support' }).parentElement?.querySelector('.slot-n')).toBeNull();
  });

  it("has no search of its own, open or folded: search is the title bar's (each page keeps its own head) @s1190", async () => {
    let nav = await show();
    expect(within(nav).queryByRole('button', { name: 'Search' })).toBeNull();
    document.body.innerHTML = '';
    nav = await show({ folded: true });
    expect(within(nav).queryByRole('button', { name: 'Search' })).toBeNull();
  });

  it('opens the Company fold on a company page, with its pages, and keeps the Library shut @s1198', async () => {
    const nav = await show({}, '/company/finance');
    for (const name of ['Strategy', 'Finance', 'Products', 'Risk', 'Routines', 'Market', 'Usage'])
      expect(within(nav).getByRole('link', { name }).getAttribute('href')).toBe(`/company/${name.toLowerCase()}`);
    expect(within(nav).getByRole('link', { name: 'Rules' }).getAttribute('href')).toBe('/rules');
    expect(within(nav).getByRole('link', { name: 'Finance' }).getAttribute('aria-current')).toBe('page');
    expect(within(nav).queryByRole('link', { name: 'Docs' })).toBeNull();
  });

  it('opens the Library fold on a library page, leaving out what the person cannot open @s1199', async () => {
    const nav = await show({ can: page => page !== 'library/tools' }, '/library/files');
    for (const name of ['Files', 'Skills', 'Contacts']) expect(within(nav).getByRole('link', { name }).getAttribute('href')).toBe(`/library/${name.toLowerCase()}`);
    expect(within(nav).queryByRole('link', { name: 'Tools' })).toBeNull();
    expect(within(nav).queryByRole('link', { name: 'Docs' })).toBeNull();
    expect(within(nav).queryByRole('link', { name: 'Pages' })).toBeNull();
    expect(within(nav).getByRole('link', { name: 'Files' }).getAttribute('aria-current')).toBe('page');
    expect(within(nav).queryByRole('link', { name: 'Finance' })).toBeNull();
  });

  it.each([
    ['Company', '/company/finance', 'Finance'],
    ['Library', '/library/files', 'Files'],
  ])('folds and reopens %s without losing the current page', async (name, path, child) => {
    const nav = within(await show({}, path));
    const section = nav.getByRole('button', { name, expanded: true });
    fireEvent.click(section);
    expect(nav.getByRole('button', { name, expanded: false })).toBe(section);
    expect(nav.queryByRole('link', { name: child })).toBeNull();
    fireEvent.click(section);
    expect(nav.getByRole('link', { name: child }).getAttribute('aria-current')).toBe('page');
  });

  /* Going deeper never changes the menu (plan/layers.html): what is open is the person's, never the address's. */
  describe('going deeper', () => {
    async function at(path: string) {
      const root = createRootRoute({ component: () => <Menu {...PROPS} /> });
      const router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: [path] }) });
      const view = render(<RouterProvider router={router} />);
      const go = (to: string) => act(() => router.navigate({ to } as never));
      const nav = () => within(screen.getByRole('navigation', { name: 'Main' }));
      // what the person sees: every row, which are open, which is marked, and each team's fold
      const shape = () =>
        [...document.querySelectorAll('.nav-items > *, .tree-line > :is(a, button)')].map(
          (e) => `${e.className}|${e.getAttribute('aria-expanded')}|${e.getAttribute('aria-current')}|${e.textContent}`,
        );
      await screen.findByRole('navigation', { name: 'Main' });
      return { router, view, go, nav, shape };
    }

    it('opening a routine, a doc or a strategy page changes nothing in the menu', async () => {
      const m = await at('/company/routines');
      const before = m.shape();
      await m.go('/company/routines?panel=builtin%3Amaintenance');
      expect(m.shape()).toEqual(before);
      await m.go('/company/routines/r1');
      expect(m.shape().filter((r) => !r.includes('Routines'))).toEqual(before.filter((r) => !r.includes('Routines')));
      expect(m.nav().getByRole('button', { name: 'Company', expanded: true })).toBeTruthy();
    });

    it('a section the person shut stays shut on a deeper page, which only marks it', async () => {
      const m = await at('/company/strategy');
      fireEvent.click(await m.nav().findByRole('button', { name: 'Company', expanded: true }));
      const before = m.shape();
      expect(m.nav().queryByRole('link', { name: 'Strategy' })).toBeNull();
      await m.go('/company/market');
      expect(m.nav().getByRole('button', { name: 'Company', expanded: false }).getAttribute('aria-current')).toBe('page');
      expect(m.nav().queryByRole('link', { name: 'Strategy' })).toBeNull();
      expect(m.shape()).toEqual(before);
    });

    it('a page reached by a link opens no other section and no team; choosing a section in the menu does', async () => {
      const m = await at('/company/finance');
      await m.nav().findByRole('link', { name: 'Finance' });
      await m.go('/library/doc-1');
      expect(m.nav().queryByRole('link', { name: 'Files' })).toBeNull();
      expect(m.nav().getByRole('link', { name: 'Finance' })).toBeTruthy();
      await m.go('/team/qa');
      expect(m.nav().getByRole('button', { name: '3 under Engineering Manager', expanded: false })).toBeTruthy();
      expect(m.nav().queryByRole('link', { name: 'QA Owner' })).toBeNull();
      fireEvent.click(m.nav().getByRole('link', { name: /^Library/ }));
      expect(await m.nav().findByRole('link', { name: 'Files' })).toBeTruthy();
      expect(m.nav().queryByRole('link', { name: 'Finance' })).toBeNull();
    });

    it("keeps the person's choice when the menu is drawn again on another page", async () => {
      const m = await at('/library/files');
      fireEvent.click(await m.nav().findByRole('button', { name: 'Library', expanded: true }));
      m.view.unmount();
      const n = await at('/library/doc-1');
      expect(n.nav().getByRole('button', { name: 'Library', expanded: false }).getAttribute('aria-current')).toBe('page');
      expect(n.nav().queryByRole('link', { name: 'Files' })).toBeNull();
    });
  });

  it('the Team tab: your direct reports, each folded with how many are under it; a name opens your DM @s1200', async () => {
    localStorage.clear();
    const nav = within(await show({}, '/calendar'));
    expect(nav.getByRole('tab', { name: 'Team' }).getAttribute('aria-selected')).toBe('true');
    const em = nav.getByRole('link', { name: 'Engineering Manager' });
    expect(em.getAttribute('href')).toBe('/team/em');
    // folded: a person mark and the count of everyone underneath, on the chevron that opens it
    const fold = nav.getByRole('button', { name: '3 under Engineering Manager', expanded: false });
    expect(fold.textContent).toBe('3');
    expect(fold.querySelector('.tree-n svg')).toBeTruthy();
    expect(nav.queryByRole('link', { name: 'QA Owner' })).toBeNull();
    // a row with nobody under it has no chevron; a team with no head is a row of its own
    expect(nav.getByRole('link', { name: 'Ops' }).parentElement?.querySelector('.tree-fold')).toBeNull();
    expect(nav.getByRole('button', { name: /Platform/, expanded: false })).toBeTruthy();
    // the chevron opens the reports, each folded in turn, and folds them again
    fireEvent.click(fold);
    expect(nav.getByRole('link', { name: 'QA Owner' }).getAttribute('href')).toBe('/team/qa');
    expect(nav.getByRole('link', { name: 'Release Owner' })).toBeTruthy();
    expect(nav.queryByRole('link', { name: 'E2E Runner' })).toBeNull();
    fireEvent.click(nav.getByRole('button', { name: '1 under QA Owner' }));
    expect(nav.getByRole('link', { name: 'E2E Runner' })).toBeTruthy();
    fireEvent.click(nav.getByRole('button', { name: "Fold Engineering Manager's reports", expanded: true }));
    expect(nav.queryByRole('link', { name: 'QA Owner' })).toBeNull();
    localStorage.clear();
  });

  it('a team row opens and folds wherever it is pressed, and never leaves the page', async () => {
    localStorage.clear();
    const root = createRootRoute({ component: () => <Menu {...PROPS} /> });
    const router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: ['/calendar'] }) });
    render(<RouterProvider router={router} />);
    const nav = within(await screen.findByRole('navigation', { name: 'Main' }));
    const platform = nav.getByRole('button', { name: /Platform/ });
    fireEvent.click(platform.querySelector('.tree-name')!);
    expect(platform.getAttribute('aria-expanded')).toBe('true');
    expect(nav.getByRole('link', { name: 'Iris' })).toBeTruthy();
    fireEvent.click(platform);
    expect(platform.getAttribute('aria-expanded')).toBe('false');
    expect(router.state.location.pathname).toBe('/calendar');
    localStorage.clear();
  });

  it("keeps the person's folds when the menu is drawn again", async () => {
    localStorage.clear();
    let nav = within(await show({}, '/calendar'));
    fireEvent.click(nav.getByRole('button', { name: '3 under Engineering Manager' }));
    document.body.innerHTML = '';
    nav = within(await show({}, '/tasks'));
    expect(nav.getByRole('link', { name: 'QA Owner' })).toBeTruthy();
    localStorage.clear();
  });

  it("a row that heads a team carries the team's rows on its ⋯ and its right click, named; a team row its own", async () => {
    localStorage.clear();
    const teamMenu = vi.fn((t: { name: string }) => <MenuItem label={`Add to ${t.name}`} onSelect={() => undefined} />);
    const nav = within(await show({ teamMenu }, '/calendar'));
    // Ops heads no team: nothing to offer
    expect(nav.queryByRole('button', { name: 'More for Ops' })).toBeNull();
    fireEvent.click(nav.getByRole('button', { name: 'More for Engineering' }));
    const menu = await screen.findByRole('menu');
    expect(within(menu).getByText('Engineering')).toBeTruthy();
    expect(within(menu).getByRole('menuitem', { name: 'Add to Engineering' })).toBeTruthy();
    fireEvent.keyDown(menu, { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('menu')).toBeNull());
    fireEvent.contextMenu(nav.getByRole('button', { name: /^Platform/ }));
    expect(await screen.findByRole('menuitem', { name: 'Add to Platform' })).toBeTruthy();
    localStorage.clear();
  });

  it('a team the address names (an old team link) opens down to the rows that head it, on the Team tab', async () => {
    localStorage.clear();
    localStorage.setItem('tico-next:menu.talk.v1', JSON.stringify('threads'));
    const deep: MenuNode[] = [row('gm', 'Growth Manager', [row('sm', 'Sales Manager', [row('rep', 'Sales Rep')], { team: { id: 'sales', name: 'Sales' } })]), ...ORG];
    const nav = within(await show({ org: deep, reveal: 'sales', threads: <p>threads</p> }, '/calendar'));
    await waitFor(() => expect(nav.getByRole('tab', { name: 'Team' }).getAttribute('aria-selected')).toBe('true'));
    expect(await nav.findByRole('link', { name: 'Sales Rep' })).toBeTruthy();
    expect(nav.getByRole('link', { name: 'Sales Manager' }).closest('.tree-line')?.className).toContain('is-hl');
    // the rest stays as the person left it
    expect(nav.queryByRole('link', { name: 'QA Owner' })).toBeNull();
    localStorage.clear();
  });

  it('Team | Threads: no counts; the last tab stays; the Dot only on a row, never a tab or a folded team; Message and Call', async () => {
    localStorage.clear();
    const message = vi.fn();
    const call = vi.fn();
    const automations = vi.fn();
    const asking: MenuNode[] = [row('em', 'Engineering Manager', [row('qa', 'QA Owner', [], { mate: { ...mate('qa', 'QA Owner'), needs: true } })], { team: ENG })];
    let nav = within(
      await show({ org: asking, threads: <a href="/threads/t1">Refund policy</a>, onMessage: message, onCall: call, onAutomations: automations }),
    );
    // folded, the row above shows no Dot; neither tab does; the tabs have no ⋯
    expect(nav.getByRole('link', { name: 'Engineering Manager' }).closest('.tree-line')?.querySelector('.dot')).toBeNull();
    expect(document.querySelector('.cat .dot')).toBeNull();
    expect(nav.queryByRole('button', { name: 'More' })).toBeNull();
    // open, the teammate who asks carries it on their row
    fireEvent.click(nav.getByRole('button', { name: '1 under Engineering Manager' }));
    expect(nav.getByRole('link', { name: /QA Owner/ }).querySelector('.dot')).toBeTruthy();
    fireEvent.click(nav.getByRole('tab', { name: /Threads/ }));
    expect(nav.getByRole('link', { name: 'Refund policy' })).toBeTruthy();
    expect(document.querySelector('.cat .dot')).toBeNull();
    fireEvent.click(nav.getByRole('button', { name: 'Message' }));
    fireEvent.click(nav.getByRole('button', { name: 'Call' }));
    expect(message).toHaveBeenCalledOnce();
    expect(call).toHaveBeenCalledOnce();
    // Threads' ⋯ has one item, Automations
    fireEvent.click(nav.getByRole('button', { name: 'More' }));
    const items = await screen.findAllByRole('menuitem');
    expect(items.map((i) => i.textContent)).toEqual(['Automations']);
    fireEvent.click(items[0]!);
    expect(automations).toHaveBeenCalledOnce();
    expect(document.querySelector('.ca .count, .ca .slot-n')).toBeNull();
    document.body.innerHTML = '';
    nav = within(await show({ threads: <a href="/threads/t1">Refund policy</a> }));
    expect(nav.getByRole('tab', { name: 'Threads' }).getAttribute('aria-selected')).toBe('true');
    localStorage.clear();
  });

  it('switches conversation tabs with arrow keys and leaves one tab in the keyboard order', async () => {
    localStorage.clear();
    const nav = within(await show({ threads: <a href="/threads/t1">Refund policy</a> }));
    const team = nav.getByRole('tab', { name: 'Team' });
    const threads = nav.getByRole('tab', { name: 'Threads' });
    expect(team.tabIndex).toBe(0);
    expect(threads.tabIndex).toBe(-1);
    act(() => team.focus());
    fireEvent.keyDown(team, { key: 'ArrowRight' });
    await waitFor(() => expect(document.activeElement).toBe(threads));
    expect(threads.getAttribute('aria-selected')).toBe('true');
    expect(nav.getByRole('tabpanel', { name: 'Threads' }).contains(nav.getByRole('link', { name: 'Refund policy' }))).toBe(true);
    expect(team.tabIndex).toBe(-1);
    localStorage.clear();
  });

  /* Dec 5 (tico-chat-first-t1.html): on a phone the menu is ≡'s sheet: every page, Team and Threads opening in place,
     Help, then the pick at its foot. Search and the page owner's chat sit over it (PhoneCards). */
  it('on a phone, ≡ is a sheet of every page (the Inbox first), then Team, Threads and Help, the pick at its foot', async () => {
    const help = vi.fn();
    const root = createRootRoute({
      component: () => <PhoneCards page={<h1>Finance</h1>} tico={<p>Tico's chat</p>} menu={<Menu {...PROPS} onHelp={help} threads={<a href="/threads/t1">Refund policy</a>} />} onSearch={() => undefined} />,
    });
    render(<RouterProvider router={createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: ['/tasks'] }) })} />);
    fireEvent.click(within(await screen.findByRole('navigation', { name: 'Bar' })).getByRole('button', { name: 'Menu' }));
    const card = screen.getByRole('dialog', { name: 'Menu' });
    const nav = within(card).getByRole('navigation', { name: 'Main' });
    const pages = ['Inbox', 'Tasks', 'Calendar', 'Company', 'Library', 'Alignment', 'Improve', 'Rules', 'Automations', 'Permissions', 'Limits'];
    const shown = [...nav.querySelectorAll('.nav-label')].map((el) => el.textContent?.trim());
    expect(shown).toEqual([...pages, 'Team', 'Threads', 'Help']);
    expect(within(card).getByRole('button', { name: 'Search' })).toBeTruthy();
    // Threads opens in place
    expect(within(nav).queryByRole('link', { name: 'Refund policy' })).toBeNull();
    fireEvent.click(within(nav).getByRole('button', { name: 'Threads' }));
    expect(within(nav).getByRole('link', { name: 'Refund policy' })).toBeTruthy();
    // Team opens in place, with Message and Call
    fireEvent.click(within(nav).getByRole('button', { name: 'Team' }));
    for (const name of ['Message', 'Call']) expect(within(nav).getByRole('button', { name })).toBeTruthy();
    fireEvent.click(within(nav).getByRole('button', { name: 'Help' }));
    expect(help).toHaveBeenCalledOnce();
    const foot = card.querySelector<HTMLElement>('.m-foot')!;
    expect(within(foot).getByRole('button', { name: /^Fernhill/ })).toBeTruthy();
    localStorage.clear();
  });

  /* J1c (Dec 2): on a desktop the company and you live in the title bar (TitleBar.tsx). */
  it('with the title bar: the open head keeps only the "?", the folded rail has no head; its rows, faces and foot stay', async () => {
    let nav = await show({ titleBar: true, ...PICK });
    expect(within(nav).queryByRole('button', { name: /^Fernhill/ })).toBeNull();
    expect(nav.querySelector('.co-pick, .co-mark')).toBeNull();
    expect(within(nav).getByRole('button', { name: 'Tico support' }).closest('.nav-head')).toBeTruthy();
    document.body.innerHTML = '';
    nav = await show({ titleBar: true, folded: true, ...PICK }, '/team/qa');
    expect(nav.querySelector('.nav-head')).toBeNull();
    expect(within(nav).queryByRole('button', { name: 'Fernhill' })).toBeNull();
    for (const name of ['Tasks', 'Calendar', 'Engineering Manager', 'Ops']) expect(within(nav).getByRole('link', { name })).toBeTruthy();
    // a section with pages under it opens the menu on them
    for (const name of ['Company', 'Library']) expect(within(nav).getByRole('button', { name }).getAttribute('title')).toBe(name);
    expect(within(nav).getByRole('button', { name: 'Tico support' }).closest('.nav-foot')).toBeTruthy();
    expect(within(nav).getByRole('button', { name: 'Open the menu' }).closest('.nav-foot')).toBeTruthy();
  });

  it('on a phone, a team the address names raises ≡ with Team open down to it', async () => {
    localStorage.clear();
    const deep: MenuNode[] = [row('gm', 'Growth Manager', [row('sm', 'Sales Manager', [row('rep', 'Sales Rep')], { team: { id: 'sales', name: 'Sales' } })]), ...ORG];
    const root = createRootRoute({ component: () => <PhoneCards page={<h1>Finance</h1>} tico={<p>Tico's chat</p>} menu={<Menu {...PROPS} org={deep} reveal="sales" />} /> });
    render(<RouterProvider router={createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: ['/calendar'] }) })} />);
    const card = await screen.findByRole('dialog', { name: 'Menu' });
    expect(within(card).getByRole('button', { name: 'Team' }).getAttribute('aria-expanded')).toBe('true');
    expect(await within(card).findByRole('link', { name: 'Sales Rep' })).toBeTruthy();
    localStorage.clear();
  });

  it('with the title bar, a phone’s ≡ still has the pick at its foot', async () => {
    const root = createRootRoute({ component: () => <PhoneCards page={<h1>Finance</h1>} tico={<p>Tico's chat</p>} menu={<Menu {...PROPS} titleBar />} /> });
    render(<RouterProvider router={createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: ['/tasks'] }) })} />);
    fireEvent.click(within(await screen.findByRole('navigation', { name: 'Bar' })).getByRole('button', { name: 'Menu' }));
    const foot = screen.getByRole('dialog', { name: 'Menu' }).querySelector<HTMLElement>('.m-foot')!;
    expect(within(foot).getByRole('button', { name: /^Fernhill/ })).toBeTruthy();
  });

  /* Dec 3: folded, a section's icon opens the menu on that section (what is under it is what the person is after); the
     page stays. A section with nothing under it (Calendar) is its page, and the menu stays folded. */
  describe('the folded rail', () => {
    async function rail(props: Partial<MenuProps> = {}, at = '/tasks', canFold = true) {
      const toggle = vi.fn();
      function Folding() {
        const [folded, setFolded] = useState(true);
        const sheet: SheetControls = {
          id: 'menu',
          state: folded ? 'fold' : 'open',
          peek: false,
          folded,
          canFold,
          toggleFold: (e) => {
            toggle(e);
            setFolded(!folded);
          },
          tucked: [],
        };
        return (
          <SheetContext value={sheet}>
            <Menu {...PROPS} titleBar {...props} />
          </SheetContext>
        );
      }
      const root = createRootRoute({ component: Folding });
      const router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: [at] }) });
      render(<RouterProvider router={router} />);
      const nav = await screen.findByRole('navigation', { name: 'Main' });
      return { nav, toggle, router };
    }

    it('a section with pages under it opens the menu on that section, its row focused, without leaving the page', async () => {
      const { nav, toggle, router } = await rail();
      expect(nav.classList.contains('is-rail')).toBe(true);
      const company = within(nav).getByRole('button', { name: 'Company' });
      expect(company.getAttribute('title')).toBe('Company');
      fireEvent.click(company, { detail: 1 });
      // the fold's own path, with the press (a click moves, Enter or Space snaps)
      expect(toggle).toHaveBeenCalledOnce();
      expect(toggle.mock.calls[0]![0]).toMatchObject({ detail: 1 });
      const open = await screen.findByRole('navigation', { name: 'Main' });
      await waitFor(() => expect(open.classList.contains('is-rail')).toBe(false));
      // Company is open, the others shut; its row has the focus
      expect(within(open).getByRole('link', { name: 'Finance' })).toBeTruthy();
      expect(within(open).queryByRole('link', { name: 'Files' })).toBeNull();
      await waitFor(() => expect(document.activeElement?.getAttribute('data-section')).toBe('company'));
      expect(router.state.location.pathname).toBe('/tasks');
    });

    it('only opens: a rail the frame cannot unfold leaves the menu and its open sections as they are', async () => {
      const { nav, toggle } = await rail({}, '/tasks', false);
      const company = within(nav).getByRole('button', { name: 'Company' });
      expect(company.hasAttribute('aria-expanded')).toBe(false); // it opens the menu, not a disclosure
      fireEvent.click(company, { detail: 1 });
      expect(toggle).not.toHaveBeenCalled();
      const sections = Object.keys(localStorage).filter((k) => k.endsWith('menu.sections.v1')).map((k) => localStorage.getItem(k));
      expect(sections.join()).not.toContain('company');
      expect(nav.classList.contains('is-rail')).toBe(true);
    });

    it('Tasks counts as one while it has pipelines; Calendar, with nothing under it, is its page and the menu stays folded', async () => {
      let { nav, toggle, router } = await rail();
      // no pipelines: Tasks is its page, as Calendar is
      expect(within(nav).getByRole('link', { name: 'Tasks' })).toBeTruthy();
      fireEvent.click(within(nav).getByRole('link', { name: 'Calendar' }));
      await waitFor(() => expect(router.state.location.pathname).toBe('/calendar'));
      expect(toggle).not.toHaveBeenCalled();
      expect(screen.getByRole('navigation', { name: 'Main' }).classList.contains('is-rail')).toBe(true);
      cleanup();
      localStorage.clear();
      ({ nav, toggle, router } = await rail({ pipelines: [{ id: 'eng', name: 'Engineering', to: '/tasks/eng' }] }, '/library/docs'));
      fireEvent.click(within(nav).getByRole('button', { name: 'Tasks' }));
      expect(toggle).toHaveBeenCalledOnce();
      const open = await screen.findByRole('navigation', { name: 'Main' });
      await waitFor(() => expect(within(open).getByRole('link', { name: 'Engineering' })).toBeTruthy());
      expect(router.state.location.pathname).toBe('/library/docs');
    });
  });
});
