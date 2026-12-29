import * as path from 'node:path';
import { pathToFileURL } from 'node:url';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { BaseWindow, WebContents } from 'electron';

const mocks = vi.hoisted(() => {
  class EventEmitter {
    private readonly handlers = new Map<string, Array<(...args: unknown[]) => void>>();
    on(event: string, fn: (...args: unknown[]) => void): this {
      const list = this.handlers.get(event) ?? [];
      list.push(fn);
      this.handlers.set(event, list);
      return this;
    }
    off(event: string, fn: (...args: unknown[]) => void): this {
      const list = this.handlers.get(event);
      if (list) this.handlers.set(event, list.filter((h) => h !== fn));
      return this;
    }
    emit(event: string, ...args: unknown[]): boolean {
      const list = this.handlers.get(event);
      if (!list?.length) return false;
      for (const fn of [...list]) fn(...args);
      return true;
    }
    listenerCount(event: string): number {
      return this.handlers.get(event)?.length ?? 0;
    }
  }

  let nextId = 100;
  const views: FakeWebContentsView[] = [];

  class FakeSession {
    setPermissionRequestHandler = vi.fn();
    setPermissionCheckHandler = vi.fn();
    setDevicePermissionHandler = vi.fn();
  }

  class FakeWebContents extends EventEmitter {
    readonly id = nextId++;
    readonly session = new FakeSession();
    readonly sent: Array<[string, unknown]> = [];
    private destroyed = false;
    private nextRequestId = 1;
    loadedFile: string | null = null;
    focus = vi.fn();
    setWindowOpenHandler = vi.fn();
    findInPage = vi.fn(() => this.nextRequestId++);
    stopFindInPage = vi.fn();
    isDestroyed = () => this.destroyed;
    close(): void {
      this.destroy();
    }
    destroy(): void {
      this.destroyed = true;
      this.emit('destroyed');
    }
    send(channel: string, value: unknown): void {
      if (this.destroyed) throw new Error('Object has been destroyed');
      this.sent.push([channel, value]);
    }
    loadFile = vi.fn(async (file: string) => {
      this.loadedFile = file;
    });
  }

  class FakeWebContentsView {
    readonly webContents = new FakeWebContents();
    readonly opts: unknown;
    private visible = true;
    setBackgroundColor = vi.fn();
    setBorderRadius = vi.fn();
    setBounds = vi.fn();
    constructor(opts?: unknown) {
      this.opts = opts;
      views.push(this);
    }
    setVisible(v: boolean): void {
      this.visible = v;
    }
    getVisible(): boolean {
      return this.visible;
    }
  }

  class FakeBaseWindow {
    readonly childOrder: FakeWebContentsView[] = [];
    contentBounds = { x: 0, y: 0, width: 1200, height: 800 };
    destroyed = false;
    readonly contentView = {
      addChildView: vi.fn((v: FakeWebContentsView) => {
        const idx = this.childOrder.indexOf(v);
        if (idx >= 0) this.childOrder.splice(idx, 1);
        this.childOrder.push(v);
      }),
      removeChildView: vi.fn((v: FakeWebContentsView) => {
        const idx = this.childOrder.indexOf(v);
        if (idx >= 0) this.childOrder.splice(idx, 1);
      }),
    };
    isDestroyed = () => this.destroyed;
    getContentBounds = () => this.contentBounds;
  }

  return {
    EventEmitter,
    FakeWebContents,
    FakeWebContentsView,
    FakeBaseWindow,
    views,
    reset() {
      nextId = 100;
      views.length = 0;
    },
  };
});

vi.mock('electron', () => ({
  WebContentsView: mocks.FakeWebContentsView,
}));

import { FIND_BAR_HEIGHT, FIND_BAR_TOP, FIND_BAR_WIDTH, FindBar, findBarBounds } from './findBar';

const FIND_HTML_URL = pathToFileURL(path.join(__dirname, '..', 'local', 'find.html')).href;
const ADD_HTML_URL = pathToFileURL(path.join(__dirname, '..', 'local', 'add.html')).href;

describe('findBarBounds', () => {
  it('positions top-right below the macOS title bar band on normal windows', () => {
    expect(findBarBounds({ width: 1200, height: 800 })).toEqual({
      x: 1200 - FIND_BAR_WIDTH - 16,
      y: FIND_BAR_TOP,
      width: FIND_BAR_WIDTH,
      height: FIND_BAR_HEIGHT,
    });
  });

  it('clamps width and x cleanly on narrow windows without overflowing', () => {
    expect(findBarBounds({ width: 320, height: 600 })).toEqual({
      x: 12,
      y: 44,
      width: 296,
      height: 44,
    });
    expect(findBarBounds({ width: 380, height: 600 })).toEqual({
      x: 12,
      y: 44,
      width: 352,
      height: 44,
    });
  });

  it('clamps y and height cleanly on very short or empty windows', () => {
    expect(findBarBounds({ width: 800, height: 40 })).toEqual({
      x: 432,
      y: 0,
      width: 352,
      height: 40,
    });
    expect(findBarBounds({ width: 0, height: 0 })).toEqual({
      x: 12,
      y: 0,
      width: 0,
      height: 0,
    });
  });
});

describe('FindBar', () => {
  let win: InstanceType<typeof mocks.FakeBaseWindow>;
  let pageA: InstanceType<typeof mocks.FakeWebContents>;
  let pageB: InstanceType<typeof mocks.FakeWebContents>;
  let activePage: InstanceType<typeof mocks.FakeWebContents> | null;
  let bar: FindBar;

  beforeEach(() => {
    mocks.reset();
    win = new mocks.FakeBaseWindow();
    pageA = new mocks.FakeWebContents();
    pageB = new mocks.FakeWebContents();
    activePage = pageA;
    bar = new FindBar({
      win: win as unknown as BaseWindow,
      preloadArgs: () => ['--tico-platform=mac'],
      targetContents: () => activePage as unknown as WebContents | null,
    });
  });

  const openReady = () => {
    bar.open();
    const view = mocks.views.at(-1)!;
    view.webContents.emit('did-finish-load');
    return view;
  };

  it('lazily creates a hardened, sandboxed view and focuses it when loaded', () => {
    expect(mocks.views).toHaveLength(0);
    bar.open();
    expect(mocks.views).toHaveLength(1);
    const view = mocks.views[0]!;
    const prefs = (view.opts as { webPreferences: Record<string, unknown> }).webPreferences;
    expect(prefs.partition).toBe('tico-find');
    expect(prefs.contextIsolation).toBe(true);
    expect(prefs.sandbox).toBe(true);
    expect(prefs.nodeIntegration).toBe(false);
    expect(prefs.webSecurity).toBe(true);
    expect(prefs.webviewTag).toBe(false);
    expect(prefs.navigateOnDragDrop).toBe(false);
    expect(view.getVisible()).toBe(true);
    expect(view.setBounds).toHaveBeenCalledWith(findBarBounds({ width: 1200, height: 800 }));
    expect(view.webContents.session.setPermissionRequestHandler).toHaveBeenCalledTimes(1);
    expect(view.webContents.setWindowOpenHandler).toHaveBeenCalledTimes(1);

    // Navigation and webview attachment are denied inside the Find Bar.
    const navEv = { preventDefault: vi.fn() };
    view.webContents.emit('will-navigate', navEv);
    expect(navEv.preventDefault).toHaveBeenCalledTimes(1);

    // Before did-finish-load, no IPC messages are dropped into an unloaded page; after load, focus + result flush.
    expect(view.webContents.sent).toEqual([]);
    view.webContents.emit('did-finish-load');
    expect(view.webContents.sent).toEqual([
      ['find:focus', { query: '' }],
      ['find:result', { active: 0, total: 0, query: '' }],
    ]);
  });

  it('never calls findInPage on empty query and clears selection instead', () => {
    const view = openReady();
    view.webContents.sent.length = 0;

    bar.search('invoice');
    expect(pageA.findInPage).toHaveBeenCalledWith('invoice', { forward: true, findNext: true });

    pageA.findInPage.mockClear();
    bar.search('');
    expect(pageA.findInPage).not.toHaveBeenCalled();
    expect(pageA.stopFindInPage).toHaveBeenCalledWith('clearSelection');
    expect(view.webContents.sent.at(-1)).toEqual(['find:result', { active: 0, total: 0, query: '' }]);
  });

  it('starts a new session on changed queries and steps forward/backward in the active session', () => {
    openReady();

    bar.search('alpha');
    expect(pageA.findInPage).toHaveBeenLastCalledWith('alpha', { forward: true, findNext: true });

    // Duplicate search with identical query is a no-op.
    pageA.findInPage.mockClear();
    bar.search('alpha');
    expect(pageA.findInPage).not.toHaveBeenCalled();

    // Stepping advances forward/backward with findNext: false (active session follow-up).
    bar.step(true);
    expect(pageA.findInPage).toHaveBeenLastCalledWith('alpha', { forward: true, findNext: false });

    bar.step(false);
    expect(pageA.findInPage).toHaveBeenLastCalledWith('alpha', { forward: false, findNext: false });

    // Changing query starts a fresh session.
    bar.search('beta');
    expect(pageA.findInPage).toHaveBeenLastCalledWith('beta', { forward: true, findNext: true });
  });

  it('filters stale found-in-page events by active requestId', () => {
    const view = openReady();
    view.webContents.sent.length = 0;

    bar.search('a'); // requestId 1
    bar.search('ap'); // requestId 2
    bar.search('app'); // requestId 3

    // Stale results from requestId 1 and 2 must be ignored.
    pageA.emit('found-in-page', {}, { requestId: 1, activeMatchOrdinal: 1, matches: 99, finalUpdate: true });
    pageA.emit('found-in-page', {}, { requestId: 2, activeMatchOrdinal: 1, matches: 10, finalUpdate: true });
    expect(view.webContents.sent).toEqual([]);

    // Matching requestId 3 is forwarded.
    pageA.emit('found-in-page', {}, { requestId: 3, activeMatchOrdinal: 2, matches: 5, finalUpdate: true });
    expect(view.webContents.sent).toEqual([['find:result', { active: 2, total: 5, query: 'app' }]]);
  });

  it('re-focuses and selects text on open() while already open without re-running findInPage', () => {
    const view = openReady();
    bar.search('report');
    pageA.findInPage.mockClear();
    view.webContents.sent.length = 0;
    view.webContents.focus.mockClear();

    bar.open();
    expect(pageA.findInPage).not.toHaveBeenCalled();
    expect(view.webContents.focus).toHaveBeenCalledTimes(1);
    expect(view.webContents.sent).toEqual([['find:focus', { query: 'report' }]]);
  });

  it('closes with keepSelection, detaches listeners, restores focus, and re-highlights last query on reopen', () => {
    const view = openReady();
    bar.search('budget');
    expect(pageA.listenerCount('found-in-page')).toBe(1);

    bar.close();
    expect(bar.isOpen).toBe(false);
    expect(view.getVisible()).toBe(false);
    expect(pageA.stopFindInPage).toHaveBeenCalledWith('keepSelection');
    expect(pageA.focus).toHaveBeenCalledTimes(1);
    expect(pageA.listenerCount('found-in-page')).toBe(0);
    expect(pageA.listenerCount('did-navigate')).toBe(0);

    // Re-opening on the same page pre-fills & re-highlights the last query.
    pageA.findInPage.mockClear();
    view.webContents.sent.length = 0;
    bar.open();
    expect(bar.isOpen).toBe(true);
    expect(view.getVisible()).toBe(true);
    expect(view.webContents.sent).toEqual([['find:focus', { query: 'budget' }]]);
    expect(pageA.findInPage).toHaveBeenCalledWith('budget', { forward: true, findNext: true });
  });

  it('does not leak the previous company query when opening on a different target WebContents', () => {
    const view = openReady();
    bar.search('secret-deal');
    bar.close('clearSelection', false);

    activePage = pageB;
    view.webContents.sent.length = 0;
    bar.open();
    expect(pageB.findInPage).not.toHaveBeenCalled();
    expect(view.webContents.sent).toEqual([
      ['find:focus', { query: '' }],
      ['find:result', { active: 0, total: 0, query: '' }],
    ]);
  });

  it('opens the Find Bar if step() is invoked while closed', () => {
    bar.step(true);
    expect(bar.isOpen).toBe(true);
    expect(mocks.views).toHaveLength(1);
  });

  it('automatically closes and cleans up on target did-navigate, render-process-gone, and destroyed', () => {
    openReady();
    bar.search('hello');
    pageA.emit('did-navigate');
    expect(bar.isOpen).toBe(false);
    expect(pageA.stopFindInPage).toHaveBeenCalledWith('clearSelection');
    expect(pageA.listenerCount('found-in-page')).toBe(0);

    bar.open();
    pageA.stopFindInPage.mockClear();
    pageA.emit('render-process-gone');
    expect(bar.isOpen).toBe(false);
    expect(pageA.stopFindInPage).toHaveBeenCalledWith('clearSelection');

    bar.open();
    pageA.stopFindInPage.mockClear();
    pageA.destroy();
    expect(bar.isOpen).toBe(false);
    expect(pageA.stopFindInPage).not.toHaveBeenCalled();
  });

  it('recovers cleanly if the Find Bar renderer itself crashes', () => {
    const view = openReady();
    bar.search('hello');
    view.webContents.emit('render-process-gone');
    expect(bar.isOpen).toBe(false);
    expect(win.contentView.removeChildView).toHaveBeenCalledWith(view);

    // Next open recreates a fresh WebContentsView.
    bar.open();
    expect(mocks.views).toHaveLength(2);
    expect(bar.isOpen).toBe(true);
  });

  it('repositions on layout() and stays on top on raise()', () => {
    const view = openReady();
    const otherView = new mocks.FakeWebContentsView();
    win.contentView.addChildView(otherView);
    expect(win.childOrder.at(-1)).toBe(otherView);

    bar.raise();
    expect(win.childOrder.at(-1)).toBe(view);

    view.setBounds.mockClear();
    win.contentBounds = { x: 0, y: 0, width: 340, height: 500 };
    bar.layout();
    expect(view.setBounds).toHaveBeenCalledWith({ x: 12, y: 44, width: 316, height: 44 });

    // No-op when closed.
    bar.close();
    view.setBounds.mockClear();
    bar.layout();
    expect(view.setBounds).not.toHaveBeenCalled();
  });

  it('validates Find Bar IPC sender strictly', () => {
    const view = openReady();
    const findWc = view.webContents as unknown as WebContents;
    const otherWc = pageA as unknown as WebContents;

    expect(bar.isFindBarContents(findWc)).toBe(true);
    expect(bar.isFindBarContents(otherWc)).toBe(false);

    expect(bar.isFindBar(findWc, FIND_HTML_URL, true)).toBe(true);
    expect(bar.isFindBar(findWc, `${FIND_HTML_URL}?x=1`, true)).toBe(true);
    expect(bar.isFindBar(findWc, FIND_HTML_URL, false)).toBe(false);
    expect(bar.isFindBar(findWc, ADD_HTML_URL, true)).toBe(false);
    expect(bar.isFindBar(findWc, 'https://acme.example/', true)).toBe(false);
    expect(bar.isFindBar(findWc, null, true)).toBe(false);
    expect(bar.isFindBar(otherWc, FIND_HTML_URL, true)).toBe(false);

    // Hidden / closed Find Bar is rejected.
    bar.close();
    expect(bar.isFindBar(findWc, FIND_HTML_URL, true)).toBe(false);
  });

  it('disposes the idle Find Bar renderer after 60s closed and recreates it on reopen', () => {
    vi.useFakeTimers();
    try {
      const view = openReady();
      bar.close();
      expect(view.webContents.isDestroyed()).toBe(false);

      vi.advanceTimersByTime(59_999);
      expect(view.webContents.isDestroyed()).toBe(false);

      vi.advanceTimersByTime(1);
      expect(view.webContents.isDestroyed()).toBe(true);
      expect(win.childOrder.includes(view)).toBe(false);

      const reopened = openReady();
      expect(reopened).not.toBe(view);
      expect(reopened.webContents.isDestroyed()).toBe(false);
    } finally {
      vi.useRealTimers();
    }
  });
});
