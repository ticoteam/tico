import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider, useLocation, useRouter } from '@tanstack/react-router';
import { act, fireEvent, render, screen, within } from '@testing-library/react';
import { useLayoutEffect, type ReactNode } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import { Dock } from '@/kit/Dock';
import { useCards } from '@/kit/Popover';
import { forgetPlaces } from '@/lib';
import { closeKeyboard } from '@/lib/keyboard';
import { arrangementFor } from '@/shell/arrangement';
import { Frame, foldSheet } from '@/shell/Frame';
import { Sheet } from '@/shell/Sheet';
import { PhoneCards, usePhoneCards, type PhoneCardsProps } from './PhoneCards';

vi.mock('@/tico/dot', () => ({ Dot: () => null, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));
vi.mock('@/tico/power', () => ({ useTicoPower: () => undefined }));
vi.mock('@/motion', () => ({ motionLevel: () => 'off' }));

const width = (w: number) =>
  act(() => {
    Object.defineProperty(window, 'innerWidth', { value: w, configurable: true });
    window.dispatchEvent(new Event('resize'));
  });
afterEach(() => {
  queryClient.clear();
  width(1440);
  window.history.replaceState(null, '', '/');
  forgetPlaces();
});

/** The frame as the root draws it, on a phone, at an address. */
function onPhone(node: () => ReactNode, at: string) {
  width(390);
  const root = createRootRoute({ component: node });
  const router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: [at] }) });
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return router;
}

const cards = (more: Partial<PhoneCardsProps> = {}) => (
  <PhoneCards page={<h1>Finance</h1>} tico={<p>Tico's chat</p>} menu={<a href="/next/tasks">Tasks</a>} labels={{ chat: 'Finance Owner' }} {...more} />
);
/** The page's own chat (its owner's): the key the frame gives only to it, which turns the Agent icon on. */
const OWNER = '/company/finance';
const bar = () => screen.getByRole('navigation', { name: 'Bar' });
const icons = () => within(bar()).getAllByRole('button').map((b) => b.getAttribute('aria-label'));
const icon = (name: string) => within(bar()).getByRole('button', { name });
const current = () => within(bar()).getAllByRole('button').filter((b) => b.getAttribute('aria-current')).map((b) => b.getAttribute('aria-label'));
const up = () => document.querySelector('.phone')?.getAttribute('data-card');

describe('the phone’s bar', () => {
  it('on a page: Search, Menu, Tico, Page and Agent, in that order, icons only, the page being Page', () => {
    render(cards());
    expect(icons()).toEqual(['Search', 'Menu', 'Tico', 'Page', 'Agent']);
    expect(bar().textContent).toBe('');
    expect(current()).toEqual(['Page']);
    expect(screen.getByRole('heading', { name: 'Finance' })).toBeTruthy();
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('with a teammate’s chat (a DM): the Agent icon shows its face, last, in the same five places', () => {
    render(cards({ chat: <p>Owner's chat</p>, chatKey: OWNER, tucked: true, faces: { chat: <i data-testid="face" /> } }));
    expect(icons()).toEqual(['Search', 'Menu', 'Tico', 'Page', 'Finance Owner']);
    expect(within(icon('Finance Owner')).getByTestId('face')).toBeTruthy();
    expect(icon('Finance Owner').hasAttribute('aria-disabled')).toBe(false);
    expect(current()).toEqual(['Page']);
  });

  it('Menu and Page each bring their own card forward, from any card', () => {
    render(cards({ chat: <p>Owner's chat</p>, chatKey: OWNER, tucked: true }));
    fireEvent.click(icon('Menu'));
    expect(screen.getByRole('dialog', { name: 'Menu' })).toBeTruthy();
    expect(current()).toEqual(['Menu']);
    // Menu again keeps the menu up: Page is the way back
    fireEvent.click(icon('Menu'));
    expect(up()).toBe('menu');
    fireEvent.click(icon('Page'));
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(current()).toEqual(['Page']);
    fireEvent.click(icon('Tico'));
    expect(screen.getByRole('dialog', { name: 'Tico' })).toBeTruthy();
    expect(current()).toEqual(['Tico']);
    fireEvent.click(icon('Menu'));
    expect(screen.getByRole('dialog', { name: 'Menu' })).toBeTruthy();
    fireEvent.click(icon('Finance Owner'));
    expect(screen.getByRole('dialog', { name: 'Finance Owner' })).toBeTruthy();
    expect(current()).toEqual(['Finance Owner']);
    fireEvent.click(icon('Page'));
    expect(up()).toBe('none');
    fireEvent.click(icon('Page'));
    expect(up()).toBe('none');
  });

  it('on a page with no owner the Agent icon keeps its place, dimmed: it does nothing', () => {
    render(cards());
    const agent = icon('Agent');
    expect(agent.getAttribute('aria-disabled')).toBe('true');
    expect(agent.hasAttribute('disabled')).toBe(false); // still a focus stop, read as unavailable
    fireEvent.click(agent);
    expect(up()).toBe('none');
    expect(screen.queryByRole('dialog')).toBeNull();
    fireEvent.click(icon('Menu'));
    fireEvent.click(icon('Agent'));
    expect(up()).toBe('menu');
  });

  it('a chat opened on its own on an unowned page (support from Help) comes up, but Agent stays dimmed', () => {
    render(cards({ chat: <p>Tico support</p>, labels: { chat: 'Tico support' } }));
    expect(screen.getByRole('dialog', { name: 'Tico support' })).toBeTruthy();
    expect(icons()).toEqual(['Search', 'Menu', 'Tico', 'Page', 'Agent']);
    expect(icon('Agent').getAttribute('aria-disabled')).toBe('true');
    fireEvent.click(icon('Page'));
    fireEvent.click(icon('Agent'));
    expect(up()).toBe('none');
  });

  it('a tap on an icon adds nothing to the history: Back is navigation only', () => {
    window.history.replaceState(null, '', '/tasks/eng');
    const before = window.history.length;
    render(cards({ chat: <p>Owner's chat</p>, chatKey: OWNER, tucked: true }));
    for (const name of ['Tico', 'Finance Owner', 'Page', 'Menu', 'Tico', 'Page']) fireEvent.click(icon(name));
    expect(window.history.length).toBe(before);
    expect(window.history.state).toBeNull();
  });

  it('what the page docks (a task’s decision) stands above the bar, outside the page: in reach with the chat up', () => {
    render(
      cards({
        page: (
          <>
            <h1>Fix the export</h1>
            <Dock>
              <button type="button">Approve</button>
            </Dock>
          </>
        ),
        chat: <p>Owner's chat</p>,
        chatKey: OWNER,
        tucked: true,
        labels: {},
      }),
    );
    fireEvent.click(icon('Agent'));
    expect(screen.getByRole('dialog', { name: 'Agent' })).toBeTruthy();
    const approve = screen.getByRole('button', { name: 'Approve' });
    expect(approve.closest('.phone > .ph-dock')).toBeTruthy();
    expect(approve.closest('[inert]')).toBeNull();
    expect(document.querySelector('.phone > .pg')?.hasAttribute('inert')).toBe(true);
  });

  it('Search opens search; the card stays as it was', () => {
    const search = vi.fn();
    render(cards({ onSearch: search }));
    fireEvent.click(icon('Search'));
    expect(search).toHaveBeenCalledOnce();
    expect(up()).toBe('none');
  });

  it('tucks an active card when opening Search from the bar so Search does not stack over it', () => {
    const search = vi.fn();
    render(cards({ onSearch: search }));
    fireEvent.click(icon('Tico'));
    expect(up()).toBe('tico');
    expect(screen.getByRole('dialog', { name: 'Tico' })).toBeTruthy();
    fireEvent.click(icon('Search'));
    expect(search).toHaveBeenCalledOnce();
    expect(up()).toBe('none');
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('Tico comes up at its latest message with the cursor already in its box (iOS raises the keyboard only then)', () => {
    const tico = (
      <>
        <div className="chat-body" data-testid="tico-chat" />
        <div className="composer">
          <textarea aria-label="Message Tico" />
        </div>
      </>
    );
    render(cards({ tico }));
    const chat = screen.getByTestId('tico-chat');
    Object.defineProperty(chat, 'scrollHeight', { value: 900, configurable: true });
    let during: Element | null = null;
    const look = () => (during = document.activeElement);
    window.addEventListener('click', look);
    let shown = false;
    const seen = () => (shown = !!document.activeElement?.closest('.ly-tico.is-up'));
    window.addEventListener('click', seen);
    fireEvent.click(icon('Tico'));
    window.removeEventListener('click', look);
    window.removeEventListener('click', seen);
    const field = screen.getByRole('textbox', { name: 'Message Tico' });
    expect(during).toBe(field);
    // the card is seen before the focus (a box in a hidden card takes none)
    expect(shown).toBe(true);
    expect(document.activeElement).toBe(field);
    expect(chat.scrollTop).toBe(900);
    expect(screen.getByRole('dialog', { name: 'Tico' })).toBeTruthy();
  });

  it('Escape from Tico’s box gives the focus to the bar, though the box lost it as its card went inert', () => {
    // a browser blurs a focused box in a subtree made inert (its focus fix-up) before effects run; jsdom does not, so
    // the card's content does it here, in a layout effect, as the card goes down
    function Box() {
      const phone = usePhoneCards();
      const down = phone?.card !== 'tico';
      useLayoutEffect(() => {
        if (down) (document.activeElement as HTMLElement | null)?.blur();
      }, [down]);
      return <textarea aria-label="Message Tico" />;
    }
    render(cards({ tico: <Box /> }));
    fireEvent.click(icon('Tico'));
    const box = screen.getByRole('textbox', { name: 'Message Tico' });
    expect(document.activeElement).toBe(box);
    expect(document.querySelector('.phone')?.getAttribute('data-typing')).toBe('tico');
    fireEvent.keyDown(box, { key: 'Escape' });
    expect(up()).toBe('none');
    expect(document.activeElement).toBe(icon('Page'));
    expect(document.querySelector('.phone')?.hasAttribute('data-typing')).toBe(false);
  });

  it('Escape puts a card away and the focus goes back to the bar', () => {
    render(cards());
    fireEvent.click(icon('Menu'));
    const menu = screen.getByRole('dialog', { name: 'Menu' });
    expect(menu.contains(document.activeElement)).toBe(true);
    fireEvent.keyDown(menu, { key: 'Escape' });
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(document.activeElement).toBe(icon('Page'));
  });
});

describe('the phone’s chat card', () => {
  it('a chat that opens comes up; one that ends goes, its icon dimmed in the same place', () => {
    const { rerender } = render(cards());
    const slot = icon('Agent');
    rerender(cards({ chat: <p>Owner's chat</p>, chatKey: OWNER }));
    expect(screen.getByRole('dialog', { name: 'Finance Owner' })).toBeTruthy();
    expect(icon('Finance Owner')).toBe(slot);
    rerender(cards());
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(icons()).toEqual(['Search', 'Menu', 'Tico', 'Page', 'Agent']);
    expect(icon('Agent').getAttribute('aria-disabled')).toBe('true');
  });

  it('is set again when its key (the page owner’s address) changes; a raise holds until then', () => {
    const at = (key: string) => cards({ chat: <p>Owner's chat</p>, tucked: true, chatKey: key });
    const { rerender } = render(at('/company'));
    expect(up()).toBe('none');
    fireEvent.click(icon('Finance Owner'));
    rerender(at('/company'));
    expect(up()).toBe('chat');
    rerender(at('/company/finance'));
    expect(up()).toBe('none');
  });

  it('a task opened from the chat (an approval card) opens over it, the card left up for its Close; a page puts it away', () => {
    const chat = (
      <>
        <a href="/next/tasks/p1/12?chat=agent%3Agm&via=thread" onClick={(e) => e.preventDefault()}>
          Approve
        </a>
        <a href="/next/people?task=12&list=p1" onClick={(e) => e.preventDefault()}>
          Over
        </a>
        <a href="/next/tasks/p1" data-stay onClick={(e) => e.preventDefault()}>
          Board
        </a>
        <a href="/next/people/ana" onClick={(e) => e.preventDefault()}>
          Ana
        </a>
      </>
    );
    render(cards({ chat }));
    for (const name of ['Approve', 'Over', 'Board']) {
      fireEvent.click(screen.getByRole('link', { name }));
      expect(screen.getByRole('dialog', { name: 'Finance Owner' })).toBeTruthy();
    }
    fireEvent.click(screen.getByRole('link', { name: 'Ana' }));
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('a place picked in the menu puts it away', () => {
    render(cards({ menu: <a href="/next/tasks" onClick={(e) => e.preventDefault()}>Tasks</a> }));
    fireEvent.click(icon('Menu'));
    fireEvent.click(screen.getByRole('link', { name: 'Tasks' }));
    expect(up()).toBe('none');
  });

  it('an address that names a chat opens on its card, with the conversation in the card-high sheet', () => {
    render(
      cards({
        chat: (
          <Sheet kind="chat" label="Chat with Finance Owner">
            <div className="chat-body" role="log" />
          </Sheet>
        ),
      }),
    );
    const card = screen.getByRole('dialog', { name: 'Finance Owner' });
    // phone.css draws this sheet again in the card at the card's height (`.ly-chat>.pane`), so .chat-body scrolls
    // inside it; jsdom has no layout, so the structure that rule needs is what is checked here
    expect(card.querySelector(':scope > .pane.side > .chat-body')).toBeTruthy();
  });

  it('a chat opened by a navigation in the same press keeps its address', async () => {
    window.history.replaceState(null, '', '/tasks/eng');
    function Shell() {
      const r = useRouter();
      const chat = useLocation({ select: (l) => (l.search as Record<string, unknown>).chat });
      return cards({
        page: (
          <button type="button" onClick={() => void r.navigate({ to: '/tasks/eng' as never, search: { chat: 'agent:builder' } as never })}>
            Ask
          </button>
        ),
        chat: chat ? <p>Builder's chat</p> : undefined,
        labels: { chat: 'Birch Builder' },
      });
    }
    const router = createRouter({ routeTree: createRootRoute({ component: Shell }) });
    render(<RouterProvider router={router} />);
    fireEvent.click(await screen.findByRole('button', { name: 'Ask' }));
    await act(() => new Promise((r) => setTimeout(r, 20)));
    expect(router.state.location.search).toEqual({ chat: 'agent:builder' });
    expect(location.search).toBe('?chat=agent%3Abuilder');
    expect(screen.getByRole('dialog', { name: 'Birch Builder' })).toBeTruthy();
  });

  it('a card out of view takes no focus: it is inert until it comes up', () => {
    render(cards({ chat: <p>Owner's chat</p>, chatKey: OWNER, tucked: true }));
    for (const s of ['tico', 'menu', 'chat']) expect(document.querySelector(`.phone > .ly-${s}`)?.hasAttribute('inert')).toBe(true);
    fireEvent.click(icon('Finance Owner'));
    expect(document.querySelector('.phone > .ly-chat')?.hasAttribute('inert')).toBe(false);
    expect(document.querySelector('.phone > .pg')?.hasAttribute('inert')).toBe(true);
  });

  it('clears the deferred keyboard update if the phone layout unmounts after blur', () => {
    vi.useFakeTimers();
    try {
      const { unmount } = render(<PhoneCards page={<input aria-label="Filter" />} tico={null} menu={null} />);
      const input = screen.getByRole('textbox', { name: 'Filter' });
      const before = vi.getTimerCount();
      fireEvent.focusOut(input);
      expect(vi.getTimerCount()).toBeGreaterThan(before);
      unmount();
      expect(vi.getTimerCount()).toBe(0);
    } finally {
      vi.useRealTimers();
    }
  });
});

/* Typing in a chat folds the bar away from the focus alone: jsdom has no visualViewport, as an iPhone whose keyboard
   was never measured (#3562). The bar's `display:none` is phone.css's, keyed on `data-typing`. */
describe('phone: the bar while typing', () => {
  const typing = () => document.querySelector('.phone')?.getAttribute('data-typing') ?? null;

  it("Tico's box: the bar goes with no keyboard measured", () => {
    render(cards({ tico: <textarea aria-label="Message Tico" /> }));
    fireEvent.click(icon('Tico'));
    expect(document.activeElement).toBe(screen.getByRole('textbox', { name: 'Message Tico' }));
    expect(typing()).toBe('tico');
  });

  it("a bot's chat box: the bar goes", () => {
    render(cards({ chat: <textarea aria-label="Message Finance Owner" />, chatKey: OWNER }));
    fireEvent.click(icon('Finance Owner'));
    act(() => screen.getByRole('textbox', { name: 'Message Finance Owner' }).focus());
    expect(typing()).toBe('chat');
  });

  it("a page's own chat box: the bar goes, and is back once the box loses focus", () => {
    vi.useFakeTimers();
    try {
      render(cards({ page: <div className="chat-page"><textarea aria-label="Message the page" /></div> }));
      const box = screen.getByRole('textbox', { name: 'Message the page' });
      act(() => box.focus());
      expect(typing()).toBe('page');
      act(() => box.blur());
      act(() => {
        vi.advanceTimersByTime(100);
      });
      expect(typing()).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it('the iPhone app closing the keyboard with a drag brings the bar back, though the page is not told of the blur', () => {
    vi.useFakeTimers();
    try {
      render(cards({ page: <div className="chat-page"><textarea aria-label="Message the page" /></div> }));
      act(() => screen.getByRole('textbox', { name: 'Message the page' }).focus());
      expect(typing()).toBe('page');
      act(() => closeKeyboard());
      act(() => {
        vi.advanceTimersByTime(100);
      });
      expect(typing()).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it('a keyboard that closes while the box keeps focus brings the bar back; it goes again when the keys come up', () => {
    vi.useFakeTimers();
    // a visualViewport the test drives: the keyboard is the height it hides under the keys
    const vv = Object.assign(new EventTarget(), { height: 800, scale: 1, offsetTop: 0 });
    Object.defineProperty(window, 'visualViewport', { value: vv, configurable: true });
    Object.defineProperty(window, 'innerHeight', { value: 800, configurable: true });
    const keyboard = (kb: number) =>
      act(() => {
        vv.height = 800 - kb;
        vv.dispatchEvent(new Event('resize'));
        vi.advanceTimersByTime(100);
      });
    try {
      render(cards({ tico: <textarea aria-label="Message Tico" /> }));
      fireEvent.click(icon('Tico'));
      keyboard(300);
      expect(typing()).toBe('tico');
      keyboard(0);
      expect(document.activeElement).toBe(screen.getByRole('textbox', { name: 'Message Tico' }));
      expect(typing()).toBeNull();
      keyboard(300);
      expect(typing()).toBe('tico');
      // the keys go down with the box kept, then the box is left and tapped again at once: a new focus, the bar goes
      keyboard(0);
      const box = screen.getByRole('textbox', { name: 'Message Tico' });
      act(() => {
        box.blur();
        box.focus();
      });
      expect(typing()).toBe('tico');
    } finally {
      delete (window as { visualViewport?: unknown }).visualViewport;
      vi.useRealTimers();
    }
  });

  it('an input with an empty or unknown type is a text box: the bar goes', () => {
    render(cards({ page: <input type="" aria-label="Reply" /> }));
    act(() => screen.getByRole('textbox', { name: 'Reply' }).focus());
    expect(typing()).toBe('page');
  });

  it('a checkbox or a select on the page keeps the bar', () => {
    render(
      cards({
        page: (
          <>
            <input type="checkbox" aria-label="Done" />
            <select aria-label="Stage">
              <option>Build</option>
            </select>
          </>
        ),
      }),
    );
    act(() => screen.getByRole('checkbox', { name: 'Done' }).focus());
    expect(typing()).toBeNull();
    act(() => screen.getByRole('combobox', { name: 'Stage' }).focus());
    expect(typing()).toBeNull();
  });
});

/* The shell as the root draws it on a phone: the arrangement from the address, a second chat when it names one. */
function PhoneShell() {
  const path = useLocation({ select: (l) => l.pathname });
  const search = useLocation({ select: (l) => l.search as Record<string, unknown> });
  const arr = arrangementFor(path, search);
  return (
    <Frame
      arrangement={arr}
      pageKey={arr === 'call' ? path : undefined}
      tico={<p>Tico</p>}
      menu={<nav aria-label="Main" />}
      page={
        <Sheet kind="page" label="Page">
          <h1>{arr === 'call' ? 'Pricing review' : 'Tasks'}</h1>
        </Sheet>
      }
      chat={arr === 'chat' ? <Sheet kind="chat" label="Chat" /> : undefined}
      trail={[{ label: 'Fernhill', to: '/' }, { label: 'Tasks' }]}
    />
  );
}

describe('phone: the frame', () => {
  // #4820: a page the frame draws knows it is on a phone from its first render, before the html attribute is written
  it("gives the page the window's mode from its first render", () => {
    width(390);
    delete document.documentElement.dataset.layout;
    const seen: boolean[] = [];
    const Page = () => {
      seen.push(useCards());
      return null;
    };
    render(<Frame tico={<p>Tico</p>} menu={<p>Menu</p>} page={<Page />} arrangement="page" />);
    expect(seen[0]).toBe(true);
  });

  it('a fold of Tico (the first run, `shell.fold`) brings its card up and puts it down', () => {
    width(390);
    render(<Frame tico={<p>Tico</p>} menu={<p>Menu</p>} page={<h1>Tasks</h1>} arrangement="page" />);
    expect(up()).not.toBe('tico');
    act(() => foldSheet('tico', false));
    expect(up()).toBe('tico');
    act(() => foldSheet('tico', true));
    expect(up()).not.toBe('tico');
    // grown past 760 but inside the hysteresis: still the cards, so the fold is still the card's
    width(780);
    expect(document.querySelector('.phone')).toBeTruthy();
    act(() => foldSheet('tico', false));
    expect(up()).toBe('tico');
  });

  // Dec 3: Call in Tico's card head opened the call's page under the card, its Leave out of sight and no call bar
  it("a call's page opened from Tico's card comes forward, so its Leave shows", async () => {
    const router = onPhone(PhoneShell, '/tasks');
    await screen.findByRole('heading', { name: 'Tasks' });
    act(() => foldSheet('tico', false));
    expect(up()).toBe('tico');
    await act(() => router.navigate({ to: '/call/abc' as never }));
    expect(await screen.findByRole('heading', { name: 'Pricing review' })).toBeTruthy();
    expect(up()).toBe('none');
    // raised again on the call, it stays up; another call comes forward again
    act(() => foldSheet('tico', false));
    expect(up()).toBe('tico');
    await act(() => router.navigate({ to: '/call/def' as never }));
    expect(up()).toBe('none');
  });

  it('a page with a second chat in its address still opens on the chat (A1)', async () => {
    onPhone(PhoneShell, '/roadmap?chat=agent:builder');
    expect(await screen.findByRole('dialog', { name: 'Agent' })).toBeTruthy();
  });

  it('a call is the page: no card of its own and no trail', async () => {
    onPhone(PhoneShell, '/call/abc');
    const head = await screen.findByRole('heading', { name: 'Pricing review' });
    expect(head.closest('.phone > .pg')).toBeTruthy();
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(icons()).toEqual(['Search', 'Menu', 'Tico', 'Page', 'Agent']);
    expect(current()).toEqual(['Page']);
    expect(screen.queryByRole('navigation', { name: 'Breadcrumb' })).toBeNull();
  });

  it('an agent’s own page opens on the page, its chat behind the Agent icon', async () => {
    onPhone(
      () => (
        <Frame
          arrangement="agent"
          pageKey="/team/builder"
          tico={<p>Tico</p>}
          menu={<nav aria-label="Main" />}
          page={<Sheet kind="chat" label="Chat with Birch Builder" />}
          widgets={
            <Sheet kind="page" label="Birch Builder">
              <h1>Birch Builder</h1>
            </Sheet>
          }
        />
      ),
      '/team/builder',
    );
    expect(await screen.findByRole('heading', { name: 'Birch Builder' })).toBeTruthy();
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(icons()).toEqual(['Search', 'Menu', 'Tico', 'Page', 'Agent']);
    expect(icon('Agent').hasAttribute('aria-disabled')).toBe(false);
  });

  it('an agent’s page opens on its chat', async () => {
    onPhone(
      () => (
        <Frame
          arrangement="agent"
          chatFirst
          pageKey="/team/builder"
          tico={<p>Tico</p>}
          menu={<nav aria-label="Main" />}
          page={<Sheet kind="chat" label="Chat with Birch Builder" />}
          widgets={
            <Sheet kind="page" label="Birch Builder">
              <h1>Birch Builder</h1>
            </Sheet>
          }
        />
      ),
      '/team/builder',
    );
    expect(await screen.findByRole('dialog', { name: 'Agent' })).toBeTruthy();
    expect(current()).toEqual(['Agent']);
  });

  it('another agent’s page opens on its own chat, though the last one’s was put down', async () => {
    function Down() {
      const phone = usePhoneCards();
      return (
        <button type="button" onClick={() => phone?.tuck()}>
          Put down
        </button>
      );
    }
    function AgentShell() {
      const r = useRouter();
      const path = useLocation({ select: (l) => l.pathname });
      return (
        <Frame
          arrangement="agent"
          chatFirst
          pageKey={path}
          tico={<p>Tico</p>}
          menu={<nav aria-label="Main" />}
          page={
            <Sheet kind="chat" label={`Chat on ${path}`}>
              <Down />
            </Sheet>
          }
          widgets={
            <Sheet kind="page" label="Agent page">
              <button type="button" onClick={() => void r.navigate({ to: '/team/qa' as never })}>
                To QA
              </button>
            </Sheet>
          }
        />
      );
    }
    onPhone(AgentShell, '/team/builder');
    expect(await screen.findByRole('dialog', { name: 'Agent' })).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Put down' }));
    expect(screen.queryByRole('dialog')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'To QA' }));
    expect(await screen.findByRole('dialog', { name: 'Agent' })).toBeTruthy();
  });

  it('the company’s mark is the Menu icon, as it is the menu’s tucked edge on a computer', async () => {
    onPhone(
      () => <Frame arrangement="page" tico={<p>Tico</p>} menu={<nav aria-label="Main" />} page={<h1>Finance</h1>} marks={{ menu: <span className="co-mark">F</span> }} />,
      '/company/finance',
    );
    await screen.findByRole('heading', { name: 'Finance' });
    expect(within(icon('Menu')).getByText('F')).toBeTruthy();
  });

  it('on a computer (760 and wider) there is no bar: the frame lays out its sheets as before', () => {
    width(1440);
    render(<Frame arrangement="page" tico={<p>Tico</p>} menu={<p>Menu</p>} page={<h1>Finance</h1>} marks={{ menu: <span className="co-mark">F</span> }} />);
    expect(document.querySelector('.phone')).toBeNull();
    expect(screen.queryByRole('navigation', { name: 'Bar' })).toBeNull();
    expect(document.querySelector('.tab-menu, .tab-page, .tab-agent')).toBeNull();
  });

  it('syncs useCards() with html[data-layout="cards"] during cramped narrow-desktop fallback', () => {
    width(820);
    delete document.documentElement.dataset.layout;
    const seen: boolean[] = [];
    const Page = () => {
      seen.push(useCards());
      return <h1>Tasks</h1>;
    };
    render(
      <Frame
        arrangement="chat"
        tico={<p>Tico</p>}
        menu={<p>Menu</p>}
        page={<Page />}
        chat={<p>Owner chat</p>}
        bar={{ page: 'tasks', address: '/tasks/eng', name: 'QA Owner', face: <i />, fold: false, ask: false, onFold: () => {} }}
      />,
    );
    expect(document.documentElement.dataset.layout).toBe('cards');
    expect(seen.at(-1)).toBe(true);
  });
});
