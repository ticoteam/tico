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
import { fakeBack } from '@/test/fakeBack';
import { setThreadSheet } from '@/tico/threads/state';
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
  setThreadSheet(false);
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
  <PhoneCards
    page={
      <>
        <h1>Finance</h1>
        <RaiseChat />
      </>
    } tico={<p>Tico's chat</p>} menu={<a href="/next/tasks">Tasks</a>} labels={{ chat: 'Finance Owner' }} {...more} />
);
/** The page's own chat (its owner's): the key the frame gives only to it, which puts it at the top of ≡. */
const OWNER = '/company/finance';
const SPLIT = { name: 'Legal Owner', settings: false, onDetails: () => {}, onSettings: () => {} };
const bar = () => screen.getByRole('navigation', { name: 'Bar' });
const icons = () => within(bar()).getAllByRole('button').map((b) => b.getAttribute('aria-label'));
const icon = (name: string) => within(bar()).getByRole('button', { name });
const current = () => within(bar()).getAllByRole('button').filter((b) => b.getAttribute('aria-current')).map((b) => b.getAttribute('aria-label'));
const up = () => document.querySelector('.phone')?.getAttribute('data-card');
const phone = () => document.querySelector('.phone') as HTMLElement;
const menuCard = () => screen.getByRole('dialog', { name: 'Menu' });
/** The page owner's chat, from its row at the top of ≡. */
/** What raises the page owner's chat on a phone now that ≡ has no row for it (the page's own Agent bar). */
function RaiseChat() {
  const phone = usePhoneCards();
  return (
    <button type="button" onClick={() => phone?.raise('chat')}>
      Open chat
    </button>
  );
}
const openOwner = () => fireEvent.click(screen.getByRole('button', { name: 'Open chat' }));
const BAR = ['Tico', 'Message Tico', 'Menu'];

describe('the phone’s bar', () => {
  it('the mark brings Tico up with its sheet of threads; again, the sheet goes and Tico stays', () => {
    render(cards());
    fireEvent.click(icon('Tico'));
    expect(up()).toBe('tico');
    expect(current()).toEqual(['Tico']);
    fireEvent.click(icon('Tico'));
    expect(up()).toBe('tico');
    expect(current()).toEqual([]);
  });

  it('in the Inbox the mark is its tray, and still opens the sheet of threads', () => {
    render(cards({ inbox: true, faces: { count: '2' } }));
    expect(icons()).toEqual(['Inbox', 'Message Tico', 'Menu']);
    expect(phone().hasAttribute('data-tray')).toBe(true);
    expect(within(icon('Inbox')).getByText('2')).toBeTruthy();
    fireEvent.click(icon('Inbox'));
    expect(up()).toBe('tico');
    expect(icons()).toEqual(BAR);
    expect(current()).toEqual(['Tico']);
  });

  it('≡ is a sheet over what is up: ≡ again puts it back to what was under it', () => {
    render(cards());
    fireEvent.click(icon('Menu'));
    expect(menuCard()).toBeTruthy();
    expect(current()).toEqual(['Menu']);
    expect(phone().hasAttribute('data-sheet')).toBe(true);
    fireEvent.click(icon('Menu'));
    expect(up()).toBe('none');
    fireEvent.click(icon('Message Tico'));
    fireEvent.click(icon('Menu'));
    expect(up()).toBe('menu');
    expect(phone().getAttribute('data-under')).toBe('tico');
    fireEvent.click(icon('Menu'));
    expect(up()).toBe('tico');
    expect(phone().hasAttribute('data-under')).toBe(false);
  });

  it('on a teammate’s split view, ≡ opens the menu and ≡ again puts it back down', () => {
    render(cards({ split: SPLIT }));
    fireEvent.click(icon('Menu'));
    expect(up()).toBe('menu');
    fireEvent.click(icon('Menu'));
    expect(up()).not.toBe('menu');
  });

  it('an address naming Tico support leaves the page’s own chat tucked (its popover floats over the cards)', () => {
    window.history.replaceState(null, '', '/company?chat=support');
    render(cards({ chat: <p>Owner's chat</p>, chatKey: OWNER, tucked: true }));
    expect(up()).toBe('none');
  });

  it('≡ over a card has a Page row: the page comes back as it was, with no navigation; over the page, none', () => {
    window.history.replaceState(null, '', '/tasks/eng?view=list');
    const before = window.history.length;
    render(cards({ chat: <p>Owner's chat</p>, chatKey: OWNER, tucked: true }));
    fireEvent.click(icon('Menu'));
    expect(within(menuCard()).queryByRole('button', { name: 'Back to page' })).toBeNull();
    // the page owner's chat has no row of its own among ≡'s top rows
    expect(within(menuCard()).queryByRole('button', { name: 'Finance Owner' })).toBeNull();
    fireEvent.click(icon('Menu'));
    fireEvent.click(icon('Message Tico'));
    expect(up()).toBe('tico');
    fireEvent.click(icon('Menu'));
    fireEvent.click(within(menuCard()).getByRole('button', { name: 'Back to page' }));
    expect(up()).toBe('none');
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(screen.getByRole('heading', { name: 'Finance' })).toBeTruthy();
    expect(window.location.pathname + window.location.search).toBe('/tasks/eng?view=list');
    expect(window.history.length).toBe(before);
  });

  /** A face under Tico's thread title, as tico/ThreadFaces draws it: its chat as a sheet over Tico, by the address. */
  function Face({ who }: { who: string }) {
    const phone = usePhoneCards();
    const r = useRouter();
    return (
      <button
        type="button"
        onClick={() => {
          phone?.overTico();
          void r.navigate({ to: '/tasks/eng' as never, search: { chat: who } as never });
        }}
      >
        {who}
      </button>
    );
  }
  /** Tico's card with two faces; the page owner's chat behind its row in ≡, or the chat the address names. */
  function faceShell(close?: () => void) {
    window.history.replaceState(null, '', '/tasks/eng');
    function Shell() {
      const chat = useLocation({ select: (l) => (l.search as Record<string, unknown>).chat as string | undefined });
      const tico = (
        <>
          <Face who="agent:builder" />
          <Face who="agent:qa" />
        </>
      );
      return chat
        ? cards({ tico, chat: <p>{chat}</p>, labels: { chat }, ...(close && { onCloseChat: close }) })
        : cards({ tico, chat: <p>Owner's chat</p>, chatKey: OWNER, tucked: true });
    }
    const router = createRouter({ routeTree: createRootRoute({ component: Shell }) });
    render(<RouterProvider router={router} />);
    return router;
  }
  const isSheetOverTico = (name: string) => {
    expect(screen.getByRole('dialog', { name }).classList.contains('is-sheet')).toBe(true);
    expect(phone().getAttribute('data-under')).toBe('tico');
  };

  it('a face’s chat lies on Tico as a sheet, though the page owner’s chat or another named one was there', async () => {
    faceShell(() => undefined);
    await screen.findByRole('navigation', { name: 'Bar' });
    // over the page owner's chat
    fireEvent.click(icon('Message Tico'));
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'agent:builder' })));
    isSheetOverTico('agent:builder');
    // over another chat the address named: Tico in front, then another face
    fireEvent.click(icon('Menu'));
    fireEvent.click(within(menuCard()).getByRole('button', { name: 'Back to page' }));
    fireEvent.click(icon('Message Tico'));
    expect(up()).toBe('tico');
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'agent:qa' })));
    isSheetOverTico('agent:qa');
  });

  it('the same face again, its chat still in the address, opens its sheet again', async () => {
    faceShell();
    await screen.findByRole('navigation', { name: 'Bar' });
    fireEvent.click(icon('Message Tico'));
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'agent:builder' })));
    isSheetOverTico('agent:builder');
    // put away with no close of its own: back to Tico, the address still naming the chat
    fireEvent.keyDown(screen.getByRole('dialog', { name: 'agent:builder' }), { key: 'Escape' });
    expect(up()).toBe('tico');
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'agent:builder' })));
    isSheetOverTico('agent:builder');
  });

  it('a chat the address names with no face’s ask comes up as before, the whole card', async () => {
    window.history.replaceState(null, '', '/tasks/eng');
    function Shell() {
      const chat = useLocation({ select: (l) => (l.search as Record<string, unknown>).chat as string | undefined });
      return chat ? cards({ chat: <p>{chat}</p>, labels: { chat } }) : cards({ chat: <p>Owner's chat</p>, chatKey: OWNER, tucked: true });
    }
    const router = createRouter({ routeTree: createRootRoute({ component: Shell }) });
    render(<RouterProvider router={router} />);
    await screen.findByRole('navigation', { name: 'Bar' });
    await act(() => router.navigate({ to: '/tasks/eng' as never, search: { chat: 'agent:builder' } as never }));
    expect(screen.getByRole('dialog', { name: 'agent:builder' }).classList.contains('is-sheet')).toBe(false);
  });

  it('a card put down without the focus in it forgets what raised it: a later card goes back to the bar, not to that', () => {
    const { rerender } = render(cards());
    act(() => icon('Menu').focus());
    fireEvent.click(icon('Menu'));
    // the focus left for the page; the scrim puts ≡ away
    act(() => (document.activeElement as HTMLElement).blur());
    fireEvent.click(document.querySelector('.phone > .ph-scrim')!);
    expect(up()).toBe('none');
    // a chat the address names comes up by itself, and is put away from inside it
    rerender(cards({ chat: <textarea aria-label="Message Finance Owner" /> }));
    expect(up()).toBe('chat');
    const box = screen.getByRole('textbox', { name: 'Message Finance Owner' });
    act(() => box.focus());
    fireEvent.keyDown(box, { key: 'Escape' });
    expect(up()).toBe('none');
    expect(document.activeElement).toBe(icon('Tico'));
  });

  it('Escape gives the focus back to the control that raised the card (≡)', () => {
    render(cards());
    act(() => icon('Menu').focus());
    fireEvent.click(icon('Menu'));
    fireEvent.keyDown(menuCard(), { key: 'Escape' });
    expect(up()).toBe('none');
    expect(document.activeElement).toBe(icon('Menu'));
  });

  it('a chat opened on its own on an unowned page (support from Help) comes up, with no row in ≡', () => {
    render(cards({ chat: <p>Tico support</p>, labels: { chat: 'Tico support' } }));
    expect(screen.getByRole('dialog', { name: 'Tico support' })).toBeTruthy();
    expect(icons()).toEqual(BAR);
    fireEvent.click(icon('Menu'));
    expect(within(menuCard()).queryByRole('button', { name: 'Tico support' })).toBeNull();
  });

  it('a chat opened over Tico’s card (a face under its title) lies on it as a sheet; × and the scrim close it', () => {
    const close = vi.fn();
    const { rerender } = render(cards());
    fireEvent.click(icon('Message Tico'));
    rerender(cards({ chat: <p>Builder's chat</p>, labels: { chat: 'Birch Builder' }, onCloseChat: close }));
    const sheet = screen.getByRole('dialog', { name: 'Birch Builder' });
    expect(sheet.classList.contains('is-sheet')).toBe(true);
    expect(phone().getAttribute('data-under')).toBe('tico');
    fireEvent.click(within(sheet).getByRole('button', { name: 'Close' }));
    expect(close).toHaveBeenCalledTimes(1);
    fireEvent.click(document.querySelector('.phone > .ph-scrim')!);
    expect(close).toHaveBeenCalledTimes(2);
    // the address drops the chat: Tico's card is what is left
    rerender(cards({ onCloseChat: close }));
    expect(up()).toBe('tico');
    expect(phone().hasAttribute('data-sheet')).toBe(false);
  });

  it('a tap on an icon adds nothing to the history: Back is navigation only', () => {
    window.history.replaceState(null, '', '/tasks/eng');
    const before = window.history.length;
    render(cards({ chat: <p>Owner's chat</p>, chatKey: OWNER, tucked: true }));
    for (const name of ['Message Tico', 'Menu', 'Menu', 'Tico', 'Tico', 'Menu']) fireEvent.click(icon(name));
    openOwner();
    expect(window.history.length).toBe(before);
    expect(window.history.state).toBeNull();
  });

  it('what the page docks (a task’s decision) stands above the bar, outside the page: in reach with the chat up', () => {
    render(
      cards({
        page: (
          <>
            <h1>Fix the export</h1>
            <RaiseChat />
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
    openOwner();
    expect(screen.getByRole('dialog', { name: 'Agent' })).toBeTruthy();
    const approve = screen.getByRole('button', { name: 'Approve' });
    expect(approve.closest('.phone > .ph-dock')).toBeTruthy();
    expect(approve.closest('[inert]')).toBeNull();
    expect(document.querySelector('.phone > .pg')?.hasAttribute('inert')).toBe(true);
  });

  it('Search sits at the top of ≡: the sheet goes and search opens', () => {
    const search = vi.fn();
    render(cards({ onSearch: search }));
    fireEvent.click(icon('Menu'));
    fireEvent.click(within(menuCard()).getByRole('button', { name: 'Search' }));
    expect(search).toHaveBeenCalledOnce();
    expect(up()).toBe('none');
  });

  it('Search from ≡ over Tico’s card puts both away, so search does not stack over them', () => {
    const search = vi.fn();
    render(cards({ onSearch: search }));
    fireEvent.click(icon('Message Tico'));
    expect(up()).toBe('tico');
    fireEvent.click(icon('Menu'));
    fireEvent.click(within(menuCard()).getByRole('button', { name: 'Search' }));
    expect(search).toHaveBeenCalledOnce();
    expect(up()).toBe('none');
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('Tico’s box on the bar brings Tico up at its latest message with the cursor already in its box (iOS raises the keyboard only then)', () => {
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
    fireEvent.click(icon('Message Tico'));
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
    fireEvent.click(icon('Message Tico'));
    const box = screen.getByRole('textbox', { name: 'Message Tico' });
    expect(document.activeElement).toBe(box);
    expect(document.querySelector('.phone')?.getAttribute('data-typing')).toBe('tico');
    fireEvent.keyDown(box, { key: 'Escape' });
    expect(up()).toBe('none');
    expect(document.activeElement).toBe(icon('Tico'));
    expect(document.querySelector('.phone')?.hasAttribute('data-typing')).toBe(false);
  });

  it('Escape from ≡ gives the focus to the button that raised it, though the menu lost it as it went inert', () => {
    function Pages() {
      const phone = usePhoneCards();
      const down = phone?.card !== 'menu';
      useLayoutEffect(() => {
        if (down) (document.activeElement as HTMLElement | null)?.blur();
      }, [down]);
      return <button type="button">Tasks</button>;
    }
    render(cards({ menu: <Pages /> }));
    act(() => icon('Menu').focus());
    fireEvent.click(icon('Menu'));
    const row = screen.getByRole('button', { name: 'Tasks' });
    act(() => row.focus());
    fireEvent.keyDown(row, { key: 'Escape' });
    expect(up()).toBe('none');
    expect(document.activeElement).toBe(icon('Menu'));
  });

  it('Escape puts a card away and the focus goes back to the bar', () => {
    render(cards());
    fireEvent.click(icon('Menu'));
    const menu = screen.getByRole('dialog', { name: 'Menu' });
    expect(menu.contains(document.activeElement)).toBe(true);
    fireEvent.keyDown(menu, { key: 'Escape' });
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(document.activeElement).toBe(icon('Tico'));
  });
});

describe('the phone’s chat card', () => {
  it('a chat that opens comes up; one that ends goes, the bar as it was', () => {
    const { rerender } = render(cards());
    rerender(cards({ chat: <p>Owner's chat</p>, chatKey: OWNER }));
    expect(screen.getByRole('dialog', { name: 'Finance Owner' })).toBeTruthy();
    rerender(cards());
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(icons()).toEqual(BAR);
  });

  it('is set again when its key (the page owner’s address) changes; a raise holds until then', () => {
    const at = (key: string) => cards({ chat: <p>Owner's chat</p>, tucked: true, chatKey: key });
    const { rerender } = render(at('/company'));
    expect(up()).toBe('none');
    openOwner();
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
    openOwner();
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
    fireEvent.click(icon('Message Tico'));
    expect(document.activeElement).toBe(screen.getByRole('textbox', { name: 'Message Tico' }));
    expect(typing()).toBe('tico');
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

  it('a button pressed while typing stays where it is until the press is over', () => {
    vi.useFakeTimers();
    try {
      render(cards({ page: <><input aria-label="Name" /><button type="button">Save</button></> }));
      act(() => screen.getByRole('textbox', { name: 'Name' }).focus());
      expect(typing()).toBe('page');
      const save = screen.getByRole('button', { name: 'Save' });
      fireEvent.pointerDown(save);
      act(() => save.focus());
      act(() => {
        vi.advanceTimersByTime(1000); // a slow press
      });
      expect(typing()).toBe('page');
      fireEvent.pointerUp(save);
      expect(typing()).toBe('page'); // the click comes right after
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
      fireEvent.click(icon('Message Tico'));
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
    onPhone(PhoneShell, '/tags?chat=agent:builder');
    expect(await screen.findByRole('dialog', { name: 'Agent' })).toBeTruthy();
  });

  it('a call is the page: no card of its own and no trail', async () => {
    onPhone(PhoneShell, '/call/abc');
    const head = await screen.findByRole('heading', { name: 'Pricing review' });
    expect(head.closest('.phone > .pg')).toBeTruthy();
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(icons()).toEqual(BAR);
    expect(current()).toEqual([]);
    expect(screen.queryByRole('navigation', { name: 'Breadcrumb' })).toBeNull();
  });

  it('an agent’s own page opens on the page, with no row for its chat among ≡’s top rows', async () => {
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
    expect(icons()).toEqual(BAR);
    fireEvent.click(icon('Menu'));
    expect(within(menuCard()).queryByRole('button', { name: 'Agent' })).toBeNull();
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

  it('focuses Tico composer textarea when it lazy-mounts on first tap of Message Tico', async () => {
    function LazyTico() {
      const p = usePhoneCards();
      return p?.card === 'tico' ? (
        <div className="composer">
          <textarea aria-label="Message Tico" />
        </div>
      ) : null;
    }
    render(cards({ tico: <LazyTico /> }));
    expect(document.querySelector('.ly-tico textarea')).toBeNull();
    fireEvent.click(icon('Message Tico'));
    const box = await screen.findByRole('textbox', { name: 'Message Tico' });
    expect(document.activeElement).toBe(box);
  });

  it('puts away what the bar raised on Back, one at a time, and leaves a chat to the address', async () => {
    const back = fakeBack();
    onPhone(() => cards(), '/company/finance');
    fireEvent.click(await screen.findByRole('button', { name: 'Message Tico' }));
    fireEvent.click(icon('Menu'));
    expect(up()).toBe('menu');
    expect(back()).toBe(true);
    expect(up()).toBe('tico');
    expect(back()).toBe(true);
    expect(up()).toBe('none');
    expect(back()).toBe(false);
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });
});
