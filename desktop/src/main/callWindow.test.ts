import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { CallWindowState } from '../bridge';
import type { Company } from './companies';

const mocks = vi.hoisted(() => {
  class EventEmitter {
    private readonly handlers = new Map<string, Array<(...args: unknown[]) => void>>();
    on(event: string, fn: (...args: unknown[]) => void): this {
      this.handlers.set(event, [...(this.handlers.get(event) ?? []), fn]);
      return this;
    }
    once(event: string, fn: (...args: unknown[]) => void): this {
      const wrapped = (...args: unknown[]) => {
        this.handlers.set(event, (this.handlers.get(event) ?? []).filter((h) => h !== wrapped));
        fn(...args);
      };
      return this.on(event, wrapped);
    }
    emit(event: string, ...args: unknown[]): boolean {
      for (const fn of [...(this.handlers.get(event) ?? [])]) fn(...args);
      return true;
    }
  }
  let nextId = 1;
  class FakeSession {
    setUserAgent = vi.fn();
    setPermissionRequestHandler = vi.fn();
    setPermissionCheckHandler = vi.fn();
    setDevicePermissionHandler = vi.fn();
    setDisplayMediaRequestHandler = vi.fn();
  }
  class FakeWebContents extends EventEmitter {
    readonly id = nextId++;
    readonly session = new FakeSession();
    url = '';
    getURL = () => this.url;
    setWindowOpenHandler = vi.fn();
  }
  const windows: FakeBrowserWindow[] = [];
  class FakeBrowserWindow extends EventEmitter {
    readonly webContents = new FakeWebContents();
    /** Its page has a beforeunload that asks to stay (held.ts with writes waiting). */
    holdsUnload = false;
    private destroyed = false;
    constructor() {
      super();
      windows.push(this);
    }
    isDestroyed = () => this.destroyed;
    setAlwaysOnTop = vi.fn();
    show = vi.fn();
    focus = vi.fn();
    loadURL = vi.fn(async (url: string) => {
      this.webContents.url = url;
    });
    destroy(): void {
      if (this.destroyed) return;
      this.destroyed = true;
      this.emit('closed');
    }
    close(): void {
      if (this.destroyed) return;
      // Electron runs the page's beforeunload first: one that asks to stay cancels the close unless
      // 'will-prevent-unload' is prevented.
      if (this.holdsUnload) {
        let overridden = false;
        this.webContents.emit('will-prevent-unload', { preventDefault: () => (overridden = true) });
        if (!overridden) return;
      }
      let prevented = false;
      this.emit('close', { preventDefault: () => (prevented = true) });
      if (!prevented) this.destroy();
    }
  }
  return { FakeBrowserWindow, windows, openExternal: vi.fn(async () => undefined) };
});

vi.mock('electron', () => ({
  BrowserWindow: mocks.FakeBrowserWindow,
  BaseWindow: { getFocusedWindow: () => null },
  dialog: { showMessageBox: vi.fn(async () => ({ response: 2 })) },
  nativeTheme: { shouldUseDarkColors: false },
  shell: { openExternal: mocks.openExternal },
  clipboard: { writeText: vi.fn() },
  desktopCapturer: { getSources: vi.fn(async () => []) },
  Menu: { buildFromTemplate: vi.fn(() => ({ popup: vi.fn() })) },
  systemPreferences: { askForMediaAccess: vi.fn(async () => true) },
}));

import { CallWindow, type CallHooks } from './callWindow';

const company = (id: string, url: string): Company => ({ id, url, partition: `persist:${id}`, name: '', email: '' }) as Company;
const ACME = company('cacme', 'https://acme.example');
const BETA = company('cbeta', 'https://beta.example');

function setup(over: Partial<CallHooks> = {}) {
  const told: Array<[string, CallWindowState]> = [];
  let quitting = false;
  const hooks: CallHooks = {
    preloadArgs: () => [],
    userAgent: 'TicoDesktop/3',
    others: () => [],
    switchTo: vi.fn(),
    notify: (id, state) => told.push([id, state]),
    quitting: () => quitting,
    filesOrigin: () => null,
    ...over,
  };
  return { call: new CallWindow(hooks), told, quit: () => (quitting = true) };
}


beforeEach(() => {
  mocks.windows.length = 0;
  mocks.openExternal.mockClear();
});

describe('replacing the small call window', () => {
  it('a newer call in the same company never tells its page the call window closed', () => {
    const { call, told } = setup();
    call.open(ACME, 'call-1');
    call.open(ACME, 'call-2');
    expect(told).toEqual([
      ['cacme', 'open'],
      ['cacme', 'open'],
    ]);
    expect(call.currentId).toBe('call-2');
  });

  it("a call in another company tells the old company's page its window closed", () => {
    const { call, told } = setup();
    call.open(ACME, 'call-1');
    call.open(BETA, 'call-2');
    expect(told).toEqual([
      ['cacme', 'open'],
      ['cacme', 'closed'],
      ['cbeta', 'open'],
    ]);
  });
});

describe('destroying the small call window', () => {
  it('destroy() ends the window at once, clears its owner and tells its page once', () => {
    const { call, told } = setup();
    call.open(ACME, 'call-1');
    const win = mocks.windows[0]!;
    call.destroy();
    expect(win.isDestroyed()).toBe(true);
    expect(call.live).toBe(false);
    expect(call.belongsTo('cacme')).toBe(false);
    expect(call.currentId).toBeNull();
    expect(told).toEqual([
      ['cacme', 'open'],
      ['cacme', 'closed'],
    ]);
    call.destroy(); // nothing open: nothing happens
    expect(told).toHaveLength(2);
  });

  it("a page's beforeunload cannot hold a window the app ends or a quitting app", () => {
    const { call, told } = setup();
    call.open(ACME, 'call-1');
    const win = mocks.windows[0]!;
    win.holdsUnload = true;

    // the person's own close (the red button): the page may still ask, and the window stays
    win.close();
    expect(win.isDestroyed()).toBe(false);

    // Leave the call: the app ends it, so the page cannot hold it
    call.close('closed');
    expect(win.isDestroyed()).toBe(true);
    expect(told.at(-1)).toEqual(['cacme', 'closed']);

    const second = setup();
    second.call.open(BETA, 'call-2');
    const other = mocks.windows[1]!;
    other.holdsUnload = true;
    second.quit();
    other.close();
    expect(other.isDestroyed()).toBe(true);
  });
});

describe("the small call window's navigation guard", () => {
  it("uses the company's files origin, so a user-made page never loads top level or goes to the browser", () => {
    const { call } = setup({ filesOrigin: (id) => (id === 'cacme' ? 'https://files.acme.example' : null) });
    call.open(ACME, 'call-1');
    const wc = mocks.windows[0]!.webContents;
    const e = { url: 'https://files.acme.example/page/1', isMainFrame: true, preventDefault: vi.fn() };
    wc.emit('will-navigate', e);
    expect(e.preventDefault).toHaveBeenCalled();
    expect(mocks.openExternal).not.toHaveBeenCalled();
  });

  it('tears down and clears live call state if the call renderer crashes', () => {
    const { call, told } = setup();
    call.open(ACME, 'call-crash');
    const win = mocks.windows[0]!;
    expect(call.live).toBe(true);
    win.webContents.emit('render-process-gone', {}, { reason: 'crashed' });
    expect(win.isDestroyed()).toBe(true);
    expect(call.live).toBe(false);
    expect(call.currentId).toBeNull();
    expect(told).toEqual([
      ['cacme', 'open'],
      ['cacme', 'closed'],
    ]);
  });
});
