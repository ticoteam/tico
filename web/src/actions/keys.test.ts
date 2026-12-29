import { afterEach, describe, expect, it, vi } from 'vitest';
import * as z from 'zod/mini';
import { keyHandler, shortcutsOf, type Shortcut } from './keys';
import { defineAction, type AnyAction, type Ctx } from './types';

// the real module, so feature actions that set up their queries on load still find what they use
vi.mock('@/data', async (real) => ({ ...(await real<object>()), queryClient: {} }));
vi.mock('@/search', async (real) => ({ ...(await real<object>()), openSearch: vi.fn() }));
vi.mock('@/motion', async (real) => ({ ...(await real<object>()), flight: vi.fn(), waitForTarget: vi.fn(), wash: vi.fn() }));

const act = (id: `${string}.${string}`, keys: Record<string, object>) =>
  defineAction<object>({ id, title: id, kind: 'view', input: z.strictObject({}), run: () => {}, keys }) as AnyAction;
const table = (...as: AnyAction[]) => shortcutsOf(new Map(as.map((a) => [a.id, a])));

const fired: Shortcut[] = [];
let off = () => {};
function listen(t: Shortcut[]) {
  const h = keyHandler(t, (sc) => fired.push(sc), true);
  const l = (e: KeyboardEvent) => void h(e);
  window.addEventListener('keydown', l);
  off = () => window.removeEventListener('keydown', l);
}
const press = (on: Element, key: string, o: KeyboardEventInit = {}) =>
  on.dispatchEvent(new KeyboardEvent('keydown', { key, bubbles: true, cancelable: true, ...o }));

afterEach(() => {
  off();
  fired.length = 0;
  document.body.innerHTML = '';
});

describe('shortcuts', () => {
  it('fires single keys outside fields and ignores them while typing', () => {
    listen(table(act('shell.fold', { '[': { sheet: 'menu' } })));
    const input = document.body.appendChild(document.createElement('input'));
    const box = document.body.appendChild(document.createElement('div'));
    box.setAttribute('contenteditable', 'true');
    const area = document.body.appendChild(document.createElement('textarea'));
    press(input, '[');
    press(area, '[');
    press(box, '[');
    expect(fired).toEqual([]);
    press(document.body, '[');
    expect(fired.map((f) => f.combo)).toEqual(['[']);
  });

  it('fires mod combos even in a field, and stops the browser default', () => {
    listen(table(act('search.open', { 'mod+k': {} })));
    const input = document.body.appendChild(document.createElement('input'));
    const e = new KeyboardEvent('keydown', { key: 'k', metaKey: true, bubbles: true, cancelable: true });
    input.dispatchEvent(e);
    expect(fired.map((f) => f.id)).toEqual(['search.open']);
    expect(e.defaultPrevented).toBe(true);
    press(document.body, 'k');
    expect(fired).toHaveLength(1);
  });

  it('follows a two-step sequence', () => {
    listen(table(act('shell.goTo', { 'g t': { to: '/tasks' } })));
    press(document.body, 'g');
    expect(fired).toEqual([]);
    press(document.body, 't');
    expect(fired.map((f) => f.input)).toEqual([{ to: '/tasks' }]);
  });

  it('refuses keys the browser keeps and the same key twice', () => {
    expect(() => table(act('a.b', { 'mod+w': {} }))).toThrow(/kept by the browser/);
    expect(() => table(act('a.b', { '[': {} }), act('c.d', { '[': {} }))).toThrow(/on both a.b and c.d/);
  });

  it('blocks non-search global shortcuts when a dialog, alertdialog, or viewer is open, while allowing search.open', () => {
    listen(
      table(
        act('shell.fold', { '[': { sheet: 'menu' }, 'mod+j': { sheet: 'tico' } }),
        act('shell.recentViews', { 'g r': {} }),
        act('search.open', { 'mod+k': {} }),
      ),
    );
    for (const setup of [
      () => {
        const el = document.body.appendChild(document.createElement('div'));
        el.setAttribute('role', 'dialog');
        return el;
      },
      () => {
        const el = document.body.appendChild(document.createElement('div'));
        el.setAttribute('role', 'alertdialog');
        return el;
      },
      () => {
        const el = document.body.appendChild(document.createElement('div'));
        el.className = 'vw';
        return el;
      },
    ]) {
      fired.length = 0;
      const modal = setup();
      const btn = modal.appendChild(document.createElement('button'));
      press(btn, '[');
      press(btn, 'j', { metaKey: true });
      press(btn, 'g');
      press(btn, 'r');
      press(document.body, '[');
      expect(fired).toEqual([]);
      press(btn, 'k', { metaKey: true });
      expect(fired.map((f) => f.id)).toEqual(['search.open']);
      modal.remove();
    }

    // A phone card (.ly[role="dialog"]) is not a modal blocker
    fired.length = 0;
    const card = document.body.appendChild(document.createElement('section'));
    card.className = 'ly ly-tico is-up';
    card.setAttribute('role', 'dialog');
    press(card, 'j', { metaKey: true });
    expect(fired.map((f) => f.id)).toEqual(['shell.fold']);
    card.remove();

    // A toast (.kit-toast[role="dialog"]) is not a modal blocker
    fired.length = 0;
    const toast = document.body.appendChild(document.createElement('div'));
    toast.className = 'toast kit-toast';
    toast.setAttribute('role', 'dialog');
    press(document.body, '[');
    press(document.body, 'j', { metaKey: true });
    expect(fired.map((f) => f.id)).toEqual(['shell.fold', 'shell.fold']);
    toast.remove();

    // A dialog already closed, still fading out, is not a modal blocker
    fired.length = 0;
    const leaving = document.body.appendChild(document.createElement('div'));
    leaving.setAttribute('role', 'dialog');
    press(document.body, '[');
    expect(fired).toEqual([]);
    leaving.setAttribute('data-ending-style', '');
    press(document.body, '[');
    expect(fired.map((f) => f.id)).toEqual(['shell.fold']);
    leaving.remove();

    // An incoming call card (.ring[role="alertdialog"]) is not a modal blocker
    fired.length = 0;
    const ring = document.body.appendChild(document.createElement('aside'));
    ring.className = 'ring';
    ring.setAttribute('role', 'alertdialog');
    press(document.body, '[');
    press(document.body, 'j', { metaKey: true });
    expect(fired.map((f) => f.id)).toEqual(['shell.fold', 'shell.fold']);
    ring.remove();
  });
});

describe('with a task open over the page', () => {
  it('[, ] and Cmd+J fold nothing behind it; with none open they fold the sheets', async () => {
    const { fold } = await import('./base');
    const at = (search: object) => ({ router: { state: { location: { search } } } }) as unknown as Ctx;
    const keys = fold.keys as Record<string, (ctx: Ctx) => unknown>;
    for (const k of ['[', ']', 'mod+j']) {
      expect(keys[k]!(at({ task: 12, list: 'eng' }))).toBeNull();
      expect(keys[k]!(at({ view: 'list' }))).toHaveProperty('sheet');
    }
  });

  it('folds no list sheet: the list is the task’s own, in its layer', async () => {
    const { fold } = await import('./base');
    expect(fold.input.safeParse({ sheet: 'list' }).success).toBe(false);
    expect(fold.input.safeParse({ sheet: 'menu' }).success).toBe(true);
  });
});
