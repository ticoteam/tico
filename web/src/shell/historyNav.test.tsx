import { createMemoryHistory, createRootRoute, createRouter, RouterProvider, type RouterHistory } from '@tanstack/react-router';
import { act, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import { historyNav, installHistoryKeys, stepOfKey, watchHistory } from './historyNav';
import { TitleBar } from './TitleBar';

/* Back and Forward inside the app (historyNav.ts): Back stops at the first page this tab opened here, Forward offers
   only what was stepped back over, and a new step drops it. */

const nav = () => ({ ...historyNav() });
const at = (h: RouterHistory) => h.location.pathname;

describe('where Back and Forward can go', () => {
  it('starts with neither, offers Back after a step, Forward after going back, and drops Forward on a new step', () => {
    const h = createMemoryHistory({ initialEntries: ['/tasks'] });
    watchHistory(h);
    expect(nav()).toEqual({ canBack: false, canForward: false });
    h.push('/inbox');
    h.push('/library');
    expect(nav()).toEqual({ canBack: true, canForward: false });
    h.back();
    expect(at(h)).toBe('/inbox');
    expect(nav()).toEqual({ canBack: true, canForward: true });
    h.back();
    expect(nav()).toEqual({ canBack: false, canForward: true });
    h.forward();
    h.forward();
    expect(at(h)).toBe('/library');
    expect(nav()).toEqual({ canBack: true, canForward: false });
    // two steps back and a new one: what lay ahead is gone, though the new step sits below where it was
    h.back();
    h.back();
    h.push('/rules');
    expect(nav()).toEqual({ canBack: true, canForward: false });
  });

  it('keeps Forward through a replace (a filter) and counts a jump of several steps', () => {
    const h = createMemoryHistory({ initialEntries: ['/a'] });
    watchHistory(h);
    h.push('/b');
    h.push('/c');
    h.go(-2);
    expect(nav()).toEqual({ canBack: false, canForward: true });
    h.replace('/a?view=board');
    expect(nav()).toEqual({ canBack: false, canForward: true });
  });

  it('after a reload with steps behind it, Back is there at once; Forward waits for a step back', () => {
    // a reload keeps each step's index in history.state: this tab was two steps into the app
    const h = createMemoryHistory({ initialEntries: ['/a', '/b', '/c'], initialIndex: 1 });
    watchHistory(h);
    expect(nav()).toEqual({ canBack: true, canForward: false });
  });
});

describe('the keys', () => {
  const key = (key: string, mods: Partial<Record<'metaKey' | 'ctrlKey' | 'altKey' | 'shiftKey', boolean>> = {}) => ({
    key,
    metaKey: false,
    ctrlKey: false,
    altKey: false,
    shiftKey: false,
    ...mods,
  });

  it('are ⌘[ and ⌘] on a Mac, Alt+← and Alt+→ elsewhere, and nothing with another modifier', () => {
    expect(stepOfKey(key('[', { metaKey: true }), true)).toBe('back');
    expect(stepOfKey(key(']', { metaKey: true }), true)).toBe('forward');
    expect(stepOfKey(key('ArrowLeft', { altKey: true }), false)).toBe('back');
    expect(stepOfKey(key('ArrowRight', { altKey: true }), false)).toBe('forward');
    // ⌘⇧[ switches tabs, Ctrl+[ is Escape in a terminal, bare [ folds the menu, ⌥← moves a word on a Mac
    expect(stepOfKey(key('[', { metaKey: true, shiftKey: true }), true)).toBeNull();
    expect(stepOfKey(key('[', { ctrlKey: true }), false)).toBeNull();
    expect(stepOfKey(key('['), true)).toBeNull();
    expect(stepOfKey(key('ArrowLeft', { altKey: true }), true)).toBeNull();
    expect(stepOfKey(key('[', { metaKey: true }), false)).toBeNull();
  });

  let off = () => {};
  afterEach(() => {
    off();
    document.body.innerHTML = '';
  });
  const press = (target: EventTarget, init: KeyboardEventInit) => {
    const e = new KeyboardEvent('keydown', { bubbles: true, cancelable: true, ...init });
    target.dispatchEvent(e);
    return e;
  };

  it('step back and forward on the window, and let the browser have the key when there is no step that way', () => {
    const h = createMemoryHistory({ initialEntries: ['/tasks'] });
    off = installHistoryKeys(h, true);
    expect(press(window, { key: '[', metaKey: true }).defaultPrevented).toBe(false);
    h.push('/inbox');
    expect(press(window, { key: '[', metaKey: true }).defaultPrevented).toBe(true);
    expect(at(h)).toBe('/tasks');
    expect(press(window, { key: ']', metaKey: true }).defaultPrevented).toBe(true);
    expect(at(h)).toBe('/inbox');
    expect(press(window, { key: ']', metaKey: true }).defaultPrevented).toBe(false);
  });

  it('leave a field, an editor, a dialog and a key already taken alone', () => {
    const h = createMemoryHistory({ initialEntries: ['/tasks'] });
    off = installHistoryKeys(h, false);
    h.push('/inbox');
    document.body.innerHTML = `
      <input id="field" />
      <div contenteditable="true"><p id="editor">text</p></div>
      <div role="dialog" aria-modal="true"><button id="in-dialog" type="button">ok</button></div>`;
    for (const id of ['field', 'editor', 'in-dialog']) press(document.getElementById(id)!, { key: 'ArrowLeft', altKey: true });
    expect(at(h)).toBe('/inbox');
    document.body.innerHTML = '';
    const taken = new KeyboardEvent('keydown', { key: 'ArrowLeft', altKey: true, bubbles: true, cancelable: true });
    taken.preventDefault();
    window.dispatchEvent(taken);
    expect(at(h)).toBe('/inbox');
    press(document.body, { key: 'ArrowLeft', altKey: true });
    expect(at(h)).toBe('/tasks');
  });
});

describe('the title bar arrows', () => {
  it('are unpressable until there is a step that way, and step through the router history', async () => {
    const root = createRootRoute({
      component: () => (
        <TitleBar company="Acme" companies={null} onSearch={() => {}} onSwitch={() => {}} me={{ name: 'Ana', kind: 'person', hue: 0, short: 'A' }} />
      ),
    });
    const router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: ['/tasks'] }) });
    render(<RouterProvider router={router} />);
    const back = await screen.findByRole('button', { name: 'Back (Alt+←)' });
    const forward = screen.getByRole('button', { name: 'Forward (Alt+→)' });
    expect(back.getAttribute('aria-keyshortcuts')).toBe('Alt+ArrowLeft');
    expect([(back as HTMLButtonElement).disabled, (forward as HTMLButtonElement).disabled]).toEqual([true, true]);

    await act(() => router.navigate({ to: '/inbox' }));
    expect((back as HTMLButtonElement).disabled).toBe(false);
    expect((forward as HTMLButtonElement).disabled).toBe(true);

    fireEvent.click(back);
    expect(router.history.location.pathname).toBe('/tasks');
    expect((back as HTMLButtonElement).disabled).toBe(true);
    expect((forward as HTMLButtonElement).disabled).toBe(false);

    fireEvent.click(forward);
    expect(router.history.location.pathname).toBe('/inbox');
    expect((back as HTMLButtonElement).disabled).toBe(false);
    expect((forward as HTMLButtonElement).disabled).toBe(true);
  });
});
