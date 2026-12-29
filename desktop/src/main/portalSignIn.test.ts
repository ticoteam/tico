import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => {
  class EventEmitter {
    private readonly handlers = new Map<string, Array<(...args: unknown[]) => void>>();
    on(event: string, fn: (...args: unknown[]) => void): this {
      this.handlers.set(event, [...(this.handlers.get(event) ?? []), fn]);
      return this;
    }
    emit(event: string, ...args: unknown[]): void {
      for (const fn of [...(this.handlers.get(event) ?? [])]) fn(...args);
    }
  }
  class FakeSession {
    clearStorageData = vi.fn(async () => undefined);
    setUserAgent = vi.fn();
    setPermissionRequestHandler = vi.fn();
    setPermissionCheckHandler = vi.fn();
  }
  class FakeWebContents extends EventEmitter {
    readonly session = new FakeSession();
    url = '';
    getURL = () => this.url;
    setWindowOpenHandler = vi.fn();
  }
  const windows: FakeBrowserWindow[] = [];
  class FakeBrowserWindow extends EventEmitter {
    readonly webContents = new FakeWebContents();
    private destroyed = false;
    constructor() {
      super();
      windows.push(this);
    }
    isDestroyed = () => this.destroyed;
    focus = vi.fn();
    loadURL = vi.fn(async (url: string) => {
      this.webContents.url = url;
    });
    close(): void {
      if (this.destroyed) return;
      this.destroyed = true;
      this.emit('closed');
    }
  }
  return { FakeBrowserWindow, windows, log: vi.fn() };
});

vi.mock('./log', () => ({ log: mocks.log }));

vi.mock('electron', () => ({
  BrowserWindow: mocks.FakeBrowserWindow,
  BaseWindow: { getFocusedWindow: () => null },
  nativeTheme: { shouldUseDarkColors: false },
  dialog: { showMessageBox: vi.fn() },
  shell: { openExternal: vi.fn(async () => undefined) },
  clipboard: { writeText: vi.fn() },
  desktopCapturer: { getSources: vi.fn(async () => []) },
  Menu: { buildFromTemplate: vi.fn() },
  systemPreferences: { askForMediaAccess: vi.fn() },
}));

import type { BaseWindow, Session } from 'electron';
import { openPortalSignIn } from './portalSignIn';

const PORTAL = 'https://portal.example';
const DONE = `${PORTAL}/desktop/orgs/done?issuer=${encodeURIComponent('https://acme.example/')}&org=${encodeURIComponent('https://acme.example')}`;
const flush = () => new Promise((r) => setImmediate(r));

type Deferred = { promise: Promise<void>; resolve: () => void; reject: (e: unknown) => void };
const deferred = (): Deferred => {
  let resolve!: () => void;
  let reject!: (e: unknown) => void;
  const promise = new Promise<void>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
};

/** The portal's own page asks for the done page: the sign-in is handed to `done`. */
function pick(win: InstanceType<typeof mocks.FakeBrowserWindow>) {
  win.webContents.url = `${PORTAL}/desktop/orgs`;
  win.webContents.emit('will-navigate', {
    url: DONE,
    isMainFrame: true,
    initiator: { isDestroyed: () => false, origin: PORTAL },
    preventDefault: vi.fn(),
  });
}

let finishing: Deferred | null = null;
beforeEach(() => {
  mocks.windows.length = 0;
});
afterEach(async () => {
  // let a test's sign-in settle so the next test starts with no window open
  finishing?.resolve();
  for (const w of mocks.windows) w.close();
  await flush();
  finishing = null;
});

describe('the Sign in to Tico window', () => {
  it('keeps its session and stays the one sign-in until the companies it picked are added', async () => {
    finishing = deferred();
    const seen: Session[] = [];
    const done = vi.fn(async (_picks: unknown, from: Session) => {
      seen.push(from);
      await finishing!.promise;
    });
    openPortalSignIn({} as BaseWindow, PORTAL, 'TicoDesktop/3', done);
    const win = mocks.windows[0]!;
    const ses = win.webContents.session;
    pick(win);
    expect(done).toHaveBeenCalledTimes(1);

    // the person closes the window while the cookies are still being copied
    win.close();
    await flush();
    expect(ses.clearStorageData).not.toHaveBeenCalled();
    // a second "Sign in to Tico" waits for this one rather than racing it
    openPortalSignIn({} as BaseWindow, PORTAL, 'TicoDesktop/3', done);
    expect(mocks.windows).toHaveLength(1);

    finishing.resolve();
    await flush();
    expect(ses.clearStorageData).toHaveBeenCalledTimes(1);
    openPortalSignIn({} as BaseWindow, PORTAL, 'TicoDesktop/3', done);
    expect(mocks.windows).toHaveLength(2);
  });

  it('logs a failed add and still closes and clears, with no unhandled rejection', async () => {
    const warn = mocks.log;
    warn.mockClear();
    const unhandled = vi.fn();
    process.on('unhandledRejection', unhandled);
    try {
      const done = vi.fn(async () => {
        throw new Error('cookie store gone');
      });
      openPortalSignIn({} as BaseWindow, PORTAL, 'TicoDesktop/3', done);
      const win = mocks.windows[0]!;
      pick(win);
      await flush();
      await flush();
      expect(win.isDestroyed()).toBe(true);
      expect(win.webContents.session.clearStorageData).toHaveBeenCalledTimes(1);
      expect(warn).toHaveBeenCalledWith('warn', expect.stringContaining('sign-in'));
      expect(unhandled).not.toHaveBeenCalled();
    } finally {
      process.off('unhandledRejection', unhandled);
    }
  });
});
