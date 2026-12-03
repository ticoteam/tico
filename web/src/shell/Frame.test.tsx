import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { Frame } from './Frame';
import { Menu } from './Menu';
import { Sheet, useSheet } from './Sheet';

// the frame alone: no motion, a plain Dot, no phone cards
vi.mock('@/motion', () => ({ motionLevel: () => 'off' }));
vi.mock('@/tico/dot', () => ({ Dot: () => <span className="dot" /> }));
vi.mock('@/tico/power', () => ({ useTicoPower: () => undefined }));
vi.mock('@/shell/phone', () => ({ PhoneCards: () => <div>cards</div>, usePhoneCards: () => null }));

const KEY = 'tico-next:sheets.v1';
const resize = (w: number) =>
  act(() => {
    Object.defineProperty(window, 'innerWidth', { value: w, configurable: true });
    window.dispatchEvent(new Event('resize'));
  });
/* the menu as Menu.tsx draws it: folded, its rail, with the way back open at its foot */
function FakeMenu() {
  const sheet = useSheet();
  return (
    <nav className={sheet.folded ? 'pane nav is-rail' : 'pane nav'} aria-label="Main">
      {sheet.folded ? (
        <button type="button" onClick={sheet.toggleFold}>
          Open the menu
        </button>
      ) : null}
    </nav>
  );
}
const slots = {
  tico: <Sheet kind="tico" label="Tico" />,
  menu: <FakeMenu />,
  page: <Sheet kind="page" label="Tasks" />,
};
const bars = () => [...document.querySelectorAll<HTMLElement>('.shell-bar')].map(b => b.dataset.bar);
const handle = (name: string) => screen.getByRole('separator', { name: `Resize ${name}` });

describe('Frame', () => {
  it('tucks as the window narrows, saves none of it, and gives the layout back on widening', () => {
    resize(1440);
    render(<Frame {...slots} arrangement="page" />);
    expect(screen.getByRole('main', { name: 'Tasks' })).toBeTruthy();
    expect(handle('Tico').getAttribute('aria-valuenow')).toBe('450');
    expect(handle('the menu').getAttribute('aria-valuenow')).toBe('248');
    const place = (id: string) => document.querySelector<HTMLElement>(`[data-sheet="${id}"]`)!;
    expect([place('tico'), place('menu'), place('page')].map(el => el.style.zIndex)).toEqual(['3', '2', '1']); // the leftmost on top

    resize(1000); // the page the address opened stays; Tico collapses to its edge first
    expect(place('page').dataset.shut).toBeUndefined();
    expect(place('tico').dataset.shut).toBe('true');
    expect(place('tico').hasAttribute('inert')).toBe(true);
    expect(screen.getByRole('button', { name: 'Open Tico' })).toBeTruthy();
    expect(bars()).toEqual(['tico']); // Tico alone: its own bar, in its place
    // flat: no card steps back or casts a shadow on the one under it
    expect(place('tico').dataset.cast).toBeUndefined();
    expect(place('menu').style.getPropertyValue('--depth')).toBe('');
    resize(800); // then the menu: Tico and the menu share one bar, the menu's part under Tico's
    expect(screen.getByRole('button', { name: 'Open the menu' })).toBeTruthy();
    expect(bars()).toEqual(['tico menu']);
    const bar = document.querySelector<HTMLElement>('.shell-bar')!;
    expect(bar.querySelector('.shell-bar-tico + .shell-bar-rule + .shell-bar-menu')).toBeTruthy();
    expect(bar.style.left).toBe(place('tico').style.left);
    expect([place('tico'), place('menu'), place('page')].map(el => el.style.zIndex)).toEqual(['3', '2', '1']);

    resize(1440);
    expect(handle('Tico').getAttribute('aria-valuenow')).toBe('450');
    expect(handle('the menu').getAttribute('aria-valuenow')).toBe('248');
    expect(screen.queryByRole('button', { name: /^Open / })).toBeNull();
    expect(bars()).toEqual([]);
    expect(localStorage.getItem(KEY)).toBeNull();
  });

  it('draws the menu alone as its own bar beside an open Tico, and opens it from its rail', () => {
    resize(1440);
    render(<Frame {...slots} arrangement="page" />);
    fireEvent.keyDown(document.body, { key: '[' });
    expect(bars()).toEqual(['menu']);
    expect(screen.queryByRole('button', { name: 'Open Tico' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Open the menu' }));
    expect(bars()).toEqual([]);
    expect(handle('the menu').getAttribute('aria-valuenow')).toBe('248');
  });

  it("resizes Tico beside the menu's rail: the handle on Tico's own edge, clear of the rail's icons", () => {
    resize(1440);
    render(<Frame {...slots} arrangement="page" />);
    fireEvent.keyDown(document.body, { key: '[' });
    expect(bars()).toEqual(['menu']);
    const h = handle('Tico');
    expect(h.dataset.seam).toBe('true');
    const rail = document.querySelector<HTMLElement>('.shell-bar[data-bar="menu"]')!;
    const tico = document.querySelector<HTMLElement>('[data-sheet="tico"]')!;
    const edge = parseFloat(tico.style.left) + parseFloat(tico.style.width);
    expect(parseFloat(rail.style.left)).toBe(edge);
    // 16 to the pointer, 12 of it over Tico and 4 over the rail, whose 32px icons start 6 in
    expect(parseFloat(h.style.left)).toBe(edge - 12);
    fireEvent.keyDown(h, { key: 'ArrowRight' });
    expect(handle('Tico').getAttribute('aria-valuenow')).toBe('466');
    expect(JSON.parse(localStorage.getItem(KEY) ?? '{}').tico).toBe(466);
  });

  it('draws no menu handle beside a folded Agent bar: only Tico takes a handle on a seam', () => {
    resize(1440);
    const bar = { page: 'tasks', address: '/tasks', name: 'QA Owner', face: <span />, fold: true, ask: false, onFold: vi.fn() };
    render(<Frame {...slots} chat={<Sheet kind="chat" label="Chat with QA Owner" />} bar={bar} arrangement="chat" />);
    expect(document.querySelector<HTMLElement>('[data-sheet="chat"]')!.dataset.shut).toBe('true');
    expect(document.querySelector<HTMLElement>('[data-sheet="menu"]')!.dataset.shut).toBeUndefined();
    expect(screen.queryByRole('separator', { name: 'Resize the menu' })).toBeNull();
    expect(handle('Tico').dataset.seam).toBeUndefined();
  });

  /* Dec 3 (#5975): the rail's section icons open the menu through this same fold. At 1000 with the page's Agent bar
     open, the menu opened by its edge used to tip the frame into the phone's cards, the menu still inert behind the bar's
     card. Opened by its edge, it is the sheet that shows: the page below it tucks to its edge, as on any page. */
  it('opens the menu from its rail beside an open Agent bar at 1000: sheets, the menu open, the page at its edge', () => {
    resize(1000);
    const bar = { page: 'tasks', address: '/tasks', name: 'QA Owner', face: <span />, fold: false, ask: false, onFold: vi.fn() };
    render(<Frame {...slots} chat={<Sheet kind="chat" label="Chat with QA Owner" />} bar={bar} arrangement="chat" />);
    const place = (id: string) => document.querySelector<HTMLElement>(`[data-sheet="${id}"]`)!;
    expect(document.documentElement.dataset.layout).toBe('sheets');
    expect(bars()).toEqual(['tico menu']);
    expect(place('chat').dataset.shut).toBeUndefined();
    fireEvent.click(screen.getByRole('button', { name: 'Open the menu' }), { detail: 1 });
    expect(document.documentElement.dataset.layout).toBe('sheets');
    expect(screen.queryByText('cards')).toBeNull();
    expect(place('menu').dataset.shut).toBeUndefined();
    expect(place('menu').hasAttribute('inert')).toBe(false);
    expect(place('menu').querySelector('nav[aria-label="Main"]')!.classList.contains('is-rail')).toBe(false);
    expect(place('page').dataset.shut).toBe('true');
    expect(screen.getByRole('button', { name: 'Open the page' })).toBeTruthy();
    expect(bar.onFold).not.toHaveBeenCalled(); // the bar's fold is the person's, untouched
    // narrower, the menu opened by its edge still shows, the page at its edge
    resize(820);
    expect(document.documentElement.dataset.layout).toBe('sheets');
    expect(place('menu').dataset.shut).toBeUndefined();
    expect(place('page').dataset.shut).toBe('true');
    // let go (Escape), the page is open again under its floor beside the bar: the phone's cards, as before
    fireEvent.keyDown(document.body, { key: 'Escape' });
    expect(document.documentElement.dataset.layout).toBe('cards');
    expect(screen.getByText('cards')).toBeTruthy();
  });

  it("opens the real menu from a section's icon in its rail: that section open, its row focused, the page kept", async () => {
    resize(1440);
    const me = { id: 'me', name: 'Maya', short: 'Ma', hue: 200, kind: 'person' as const, to: '/team/me' };
    const menu = <Menu company={{ mark: 'F', name: 'Fernhill' }} me={me} org={[]} titleBar />;
    const root = createRootRoute({ component: () => <Frame {...slots} menu={menu} arrangement="page" /> });
    const router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: ['/tasks'] }) });
    render(<RouterProvider router={router} />);
    await screen.findByRole('navigation', { name: 'Main' });
    fireEvent.keyDown(document.body, { key: '[' });
    expect(bars()).toEqual(['menu']);
    fireEvent.click(screen.getByRole('button', { name: 'Company' }), { detail: 1 });
    expect(bars()).toEqual([]);
    const nav = document.querySelector<HTMLElement>('[data-sheet="menu"] nav[aria-label="Main"]')!;
    expect(nav.classList.contains('is-rail')).toBe(false);
    expect(screen.getByRole('link', { name: 'Finance' })).toBeTruthy();
    await waitFor(() => expect(document.activeElement?.getAttribute('data-section')).toBe('company'));
    expect(router.state.location.pathname).toBe('/tasks');
  });

  it("opens Tico from the merged bar's Dot, leaving the menu its own bar", () => {
    resize(800);
    render(<Frame {...slots} arrangement="page" turns={<span>turns</span>} />);
    expect(bars()).toEqual(['tico menu']);
    expect(screen.getByText('turns').closest('.shell-bar-tico')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Open Tico' }));
    const place = (id: string) => document.querySelector<HTMLElement>(`[data-sheet="${id}"]`)!;
    expect(place('tico').dataset.shut).toBeUndefined();
    expect(place('page').dataset.shut).toBe('true'); // opened by its edge for now: the page below follows the window
  });

  it('draws the menu once while it is tucked: the rail in its bar, only the bare card in its place', () => {
    resize(800); // both tucked: one bar
    render(<Frame {...slots} arrangement="page" />);
    expect(document.querySelectorAll('nav[aria-label="Main"]')).toHaveLength(1);
    expect(document.querySelector('nav[aria-label="Main"]')!.closest('.shell-bar-menu')).toBeTruthy();
    const card = document.querySelector<HTMLElement>('[data-sheet="menu"]')!;
    expect(card.children).toHaveLength(1);
    expect(card.firstElementChild!.className).toBe('pane nav');
    expect(card.firstElementChild!.childElementCount).toBe(0);
    resize(1440); // open: in its place alone, with no bar
    expect(document.querySelectorAll('nav[aria-label="Main"]')).toHaveLength(1);
    expect(document.querySelector('nav[aria-label="Main"]')!.closest('[data-sheet="menu"]')).toBe(document.querySelector('[data-sheet="menu"]'));
  });

  it('is flat in its styles: no tucked card or seam casts a shadow, and a short bar scrolls its faces, never its foot', async () => {
    // Read with node's fs (tests load no CSS), and web's types leave node out.
    const fs = (await import(/* @vite-ignore */ 'node:' + 'fs')) as { readFileSync(file: URL, encoding: 'utf8'): string };
    // the address in a variable: Vite rewrites `new URL('./x', import.meta.url)` written inline into an asset's URL
    const here = import.meta.url;
    const css = fs.readFileSync(new URL('./Frame.css', here), 'utf8');
    expect(css).toContain('.shell-place:is([data-shut],[data-under])>.pane,.shell-place:is([data-shut],[data-under])>.pk-panel-host>.pane{box-shadow:none}');
    // a one-line rule's body: what sits between `<sel>{` at a line's start and its closing brace
    const rule = (sel: string) => css.split('\n').find(l => l.startsWith(`${sel}{`))?.slice(sel.length + 1).replace(/\}$/, '') ?? '';
    expect(rule('.shell-bar-turns')).toMatch(/min-height:0;.*overflow-y:auto;scrollbar-width:none/);
    expect(rule('.shell-bar[data-bar="tico menu"]>.shell-bar-tico')).toBe('max-height:50%');
    expect(rule('.shell-bar-menu')).toContain('min-height:0');
  });

  it('wraps what waits on you in the part of the bar that scrolls', () => {
    resize(800);
    render(<Frame {...slots} arrangement="page" turns={<span>turns</span>} />);
    expect(screen.getByText('turns').parentElement?.className).toBe('shell-bar-turns');
    expect(screen.getByRole('button', { name: 'Open Tico' }).parentElement?.className).toBe('shell-bar-tico');
  });

  it('draws the title bar over the sheets: the trail first (root.test.tsx), then what the root puts beside it', () => {
    resize(1440);
    render(<Frame {...slots} arrangement="page" titleBar={<button type="button">Search Fernhill</button>} />);
    const title = document.querySelector('.shell-frame.has-trail > .shell-title')!;
    expect(title.children).toHaveLength(2);
    expect(title.lastElementChild?.textContent).toBe('Search Fernhill');
  });

  it('draws no title bar on a phone', () => {
    resize(390);
    render(<Frame {...slots} arrangement="page" titleBar={<button type="button">Search Fernhill</button>} />);
    expect(document.querySelector('.shell-title')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Search Fernhill' })).toBeNull();
  });

  it('a page with a second chat narrows from the right: the page goes under the thread first', () => {
    resize(1280);
    render(<Frame {...slots} arrangement="chat" chat={<Sheet kind="chat" label="Chat with Maya" />} />);
    const place = (id: string) => document.querySelector<HTMLElement>(`[data-sheet="${id}"]`)!;
    expect(place('page').dataset.shut).toBe('true');
    expect(screen.getByRole('button', { name: 'Open the page' })).toBeTruthy();
    expect(place('tico').dataset.shut).toBeUndefined();
  });

  it("opens a lower sheet by its edge: the sheets above it collapse to edges, Tico too, and Escape gives the layout back", () => {
    resize(1280);
    render(<Frame {...slots} arrangement="chat" chat={<Sheet kind="chat" label="Chat with Maya" />} />);
    const place = (id: string) => document.querySelector<HTMLElement>(`[data-sheet="${id}"]`)!;
    fireEvent.click(screen.getByRole('button', { name: 'Open the page' }));
    expect(place('page').dataset.shut).toBeUndefined();
    for (const id of ['tico', 'menu', 'chat']) expect(place(id).dataset.shut).toBe('true');
    expect(['tico', 'menu', 'chat', 'page'].map(id => place(id).style.zIndex)).toEqual(['4', '3', '2', '1']); // nothing raised
    expect(localStorage.getItem(KEY)).toBeNull();
    fireEvent.keyDown(document.body, { key: 'Escape' });
    expect(place('page').dataset.shut).toBe('true');
    expect(place('tico').dataset.shut).toBeUndefined();
  });

  it('sizes by keyboard and remembers it; double-click puts it back', () => {
    resize(1440);
    render(<Frame {...slots} arrangement="page" />);
    fireEvent.keyDown(handle('Tico'), { key: 'ArrowRight' });
    expect(handle('Tico').getAttribute('aria-valuenow')).toBe('466');
    expect(JSON.parse(localStorage.getItem(KEY) ?? '{}').tico).toBe(466);
    fireEvent.keyDown(handle('Tico'), { key: 'End' });
    expect(handle('Tico').getAttribute('aria-valuenow')).toBe('680');
    fireEvent.doubleClick(handle('Tico'));
    expect(handle('Tico').getAttribute('aria-valuenow')).toBe('450');
  });

  it('folds nothing for a key pressed in a layer over the sheets (a task open over the page)', () => {
    resize(1440);
    render(<Frame {...slots} arrangement="page" />);
    const layer = document.body.appendChild(document.createElement('div'));
    layer.className = 'vw';
    const inside = layer.appendChild(document.createElement('button'));
    fireEvent.keyDown(inside, { key: '[' });
    fireEvent.keyDown(inside, { key: 'j', metaKey: true });
    layer.remove();
    expect(screen.queryByRole('button', { name: 'Open the menu' })).toBeNull();
    expect(localStorage.getItem(KEY)).toBeNull();
  });

  it('folds the menu by hand with [, and it stays folded on a deeper page (a panel, a teammate)', () => {
    resize(1440);
    const { rerender } = render(<Frame {...slots} arrangement="page" />);
    fireEvent.keyDown(document.body, { key: '[' });
    expect(screen.getByRole('button', { name: 'Open the menu' })).toBeTruthy();
    expect(JSON.parse(localStorage.getItem(KEY) ?? '{}').fold.menu).toBe(true);
    rerender(<Frame {...slots} arrangement="page" panel={<Sheet kind="column" label="Panel" />} />);
    expect(screen.getByRole('button', { name: 'Open the menu' })).toBeTruthy();
    rerender(<Frame {...slots} arrangement="agent" widgets={<Sheet kind="column" label="Widgets" />} />);
    expect(screen.getByRole('button', { name: 'Open the menu' })).toBeTruthy();
    expect(screen.queryByRole('separator', { name: 'Resize the menu' })).toBeNull();
  });

  it("folds Tico dragged past its snap beside the menu's rail: the handle keeps the pointer, and the release saves it", () => {
    resize(1440);
    render(<Frame {...slots} arrangement="page" />);
    fireEvent.keyDown(document.body, { key: '[' });
    const h = handle('Tico');
    h.setPointerCapture = vi.fn();
    fireEvent.pointerDown(h, { button: 0, clientX: 458, pointerId: 1 });
    fireEvent.pointerMove(h, { clientX: 158, pointerId: 1 }); // 150 wide: past 260 less the 80 snap
    expect(screen.getByRole('button', { name: 'Open Tico' })).toBeTruthy();
    expect(h.isConnected).toBe(true);
    fireEvent.pointerUp(h, { pointerId: 1 });
    expect(document.body.classList.contains('is-dragging')).toBe(false);
    expect(JSON.parse(localStorage.getItem(KEY) ?? '{}').fold.tico).toBe(true);
    expect(screen.getByRole('button', { name: 'Open Tico' })).toBeTruthy();
    expect(screen.queryByRole('separator', { name: 'Resize Tico' })).toBeNull();
  });

  it('clears body.is-dragging when unmounting mid-drag', () => {
    resize(1440);
    const { unmount } = render(<Frame {...slots} arrangement="page" />);
    const h = handle('Tico');
    h.setPointerCapture = vi.fn();
    fireEvent.pointerDown(h, { button: 0, clientX: 300, pointerId: 1 });
    expect(document.body.classList.contains('is-dragging')).toBe(true);
    unmount();
    expect(document.body.classList.contains('is-dragging')).toBe(false);
  });

  it('clears body.is-dragging when switching to cards mid-drag', () => {
    resize(1440);
    render(<Frame {...slots} arrangement="page" />);
    const h = handle('Tico');
    h.setPointerCapture = vi.fn();
    fireEvent.pointerDown(h, { button: 0, clientX: 300, pointerId: 1 });
    expect(document.body.classList.contains('is-dragging')).toBe(true);
    resize(390);
    expect(document.body.classList.contains('is-dragging')).toBe(false);
  });

  it('ignores shortcuts while any dialog or alertdialog is open and skips defaultPrevented Escape', () => {
    resize(1280);
    render(<Frame {...slots} arrangement="chat" chat={<Sheet kind="chat" label="Chat with Maya" />} />);
    const place = (id: string) => document.querySelector<HTMLElement>(`[data-sheet="${id}"]`)!;
    // Open the tucked page so Escape would otherwise collapse it
    fireEvent.click(screen.getByRole('button', { name: 'Open the page' }));
    expect(place('page').dataset.shut).toBeUndefined();

    // A dialog open over the frame blocks Escape, [, and Cmd+J (inside dialog or on document.body)
    const dlg = document.body.appendChild(document.createElement('div'));
    dlg.setAttribute('role', 'dialog');
    const inside = dlg.appendChild(document.createElement('button'));
    fireEvent.keyDown(inside, { key: 'Escape' });
    expect(place('page').dataset.shut).toBeUndefined();
    fireEvent.keyDown(document.body, { key: 'Escape' });
    expect(place('page').dataset.shut).toBeUndefined();
    fireEvent.keyDown(inside, { key: '[' });
    expect(localStorage.getItem(KEY)).toBeNull();
    fireEvent.keyDown(inside, { key: 'j', metaKey: true });
    expect(place('tico').dataset.shut).toBe('true');
    dlg.remove();

    // An alertdialog also blocks shortcuts
    const alert = document.body.appendChild(document.createElement('div'));
    alert.setAttribute('role', 'alertdialog');
    fireEvent.keyDown(document.body, { key: 'Escape' });
    expect(place('page').dataset.shut).toBeUndefined();
    alert.remove();

    // A defaultPrevented Escape (already handled inside a sheet) does not collapse the peeked sheet
    const ev = new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true });
    ev.preventDefault();
    document.body.dispatchEvent(ev);
    expect(place('page').dataset.shut).toBeUndefined();
  });
});
