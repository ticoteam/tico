import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import * as C from './companies';

type Deferred<T = void> = { promise: Promise<T>; resolve: (v: T) => void; reject: (e: unknown) => void };
const deferred = <T = void>(): Deferred<T> => {
  let resolve!: (v: T) => void;
  let reject!: (e: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
};

const mocks = vi.hoisted(() => {
  class EventEmitter {
    private readonly handlers = new Map<string, Array<(...args: unknown[]) => void>>();
    on(event: string, fn: (...args: unknown[]) => void): this {
      const list = this.handlers.get(event) ?? [];
      list.push(fn);
      this.handlers.set(event, list);
      return this;
    }
    once(event: string, fn: (...args: unknown[]) => void): this {
      const wrapped = (...args: unknown[]) => {
        this.off(event, wrapped);
        fn(...args);
      };
      return this.on(event, wrapped);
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
  }
  let nextWcId = 1;
  const sessions = new Map<string, FakeSession>();
  const views: FakeWebContentsView[] = [];
  let dialogResponse = 0;
  let clearStorageGate: (() => Promise<void>) | null = null;

  class FakeSession {
    readonly cleared: string[] = [];
    readonly cookies = {
      get: vi.fn(async () => []),
      set: vi.fn(async () => undefined),
    };
    constructor(readonly partition: string) {}
    setUserAgent = vi.fn();
    setPermissionRequestHandler = vi.fn();
    setPermissionCheckHandler = vi.fn();
    setDevicePermissionHandler = vi.fn();
    setDisplayMediaRequestHandler = vi.fn();
    addWordToSpellCheckerDictionary = vi.fn();
    clearStorageData = vi.fn(async () => {
      if (clearStorageGate) await clearStorageGate();
      this.cleared.push(this.partition);
    });
  }

  class FakeWebContents extends EventEmitter {
    readonly id = nextWcId++;
    readonly session: FakeSession;
    readonly loadedUrls: string[] = [];
    readonly sent: Array<[string, unknown]> = [];
    private currentUrl = '';
    private destroyed = false;
    private loading = false;

    constructor(partition: string) {
      super();
      let ses = sessions.get(partition);
      if (!ses) {
        ses = new FakeSession(partition);
        sessions.set(partition, ses);
      }
      this.session = ses;
    }

    getURL(): string {
      return this.currentUrl;
    }
    setURL(url: string): void {
      this.currentUrl = url;
    }
    isDestroyed(): boolean {
      return this.destroyed;
    }
    isLoading(): boolean {
      return this.loading;
    }
    close(): void {
      this.destroyed = true;
    }
    focus = vi.fn();
    reload = vi.fn();
    setWindowOpenHandler = vi.fn();
    send(channel: string, value: unknown): void {
      this.sent.push([channel, value]);
    }
    async loadURL(url: string): Promise<void> {
      this.currentUrl = url;
      this.loadedUrls.push(url);
    }
    async loadFile(file: string): Promise<void> {
      this.currentUrl = `file://${file}`;
    }
  }

  class FakeWebContentsView {
    readonly webContents: FakeWebContents;
    private visible = true;
    constructor(opts?: { webPreferences?: { partition?: string } }) {
      this.webContents = new FakeWebContents(opts?.webPreferences?.partition ?? 'default');
      views.push(this);
    }
    setBackgroundColor = vi.fn();
    setBounds = vi.fn();
    setVisible(v: boolean): void {
      this.visible = v;
    }
    getVisible(): boolean {
      return this.visible;
    }
  }

  class FakeBaseWindow extends EventEmitter {
    readonly children = new Set<FakeWebContentsView>();
    readonly contentView = {
      addChildView: (v: FakeWebContentsView) => {
        this.children.add(v);
      },
      removeChildView: (v: FakeWebContentsView) => {
        this.children.delete(v);
      },
    };
    isDestroyed = () => false;
    isFullScreen = () => false;
    isMinimized = () => false;
    isMaximized = () => false;
    getNormalBounds = () => ({ x: 0, y: 0, width: 1200, height: 800 });
    getContentBounds = () => ({ x: 0, y: 0, width: 1200, height: 800 });
    maximize = vi.fn();
    restore = vi.fn();
    show = vi.fn();
    hide = vi.fn();
    focus = vi.fn();
    setBackgroundColor = vi.fn();
    setOverlayIcon = vi.fn();
    static getFocusedWindow = () => null;
  }

  return {
    EventEmitter,
    FakeSession,
    FakeWebContents,
    FakeWebContentsView,
    FakeBaseWindow,
    sessions,
    views,
    reset() {
      nextWcId = 1;
      sessions.clear();
      views.length = 0;
      dialogResponse = 0;
      clearStorageGate = null;
    },
    setDialogResponse(r: number) {
      dialogResponse = r;
    },
    getDialogResponse: () => dialogResponse,
    setClearStorageGate(fn: (() => Promise<void>) | null) {
      clearStorageGate = fn;
    },
  };
});

vi.mock('electron', () => ({
  app: {
    getName: () => 'Tico',
    quit: vi.fn(),
    dock: { setBadge: vi.fn() },
    setBadgeCount: vi.fn(),
  },
  BaseWindow: mocks.FakeBaseWindow,
  BrowserWindow: mocks.FakeBaseWindow,
  WebContentsView: mocks.FakeWebContentsView,
  dialog: {
    showMessageBox: vi.fn(async () => ({ response: mocks.getDialogResponse() })),
  },
  nativeImage: {
    createFromBitmap: vi.fn(() => ({})),
  },
  nativeTheme: Object.assign(new mocks.EventEmitter(), { shouldUseDarkColors: false }),
  powerMonitor: new mocks.EventEmitter(),
  screen: {
    getAllDisplays: () => [{ workArea: { x: 0, y: 0, width: 1920, height: 1080 } }],
    getPrimaryDisplay: () => ({ workArea: { x: 0, y: 0, width: 1920, height: 1080 } }),
  },
  session: {
    fromPartition: (partition: string) => {
      let ses = mocks.sessions.get(partition);
      if (!ses) {
        ses = new mocks.FakeSession(partition);
        mocks.sessions.set(partition, ses);
      }
      return ses;
    },
  },
  shell: { openExternal: vi.fn(async () => undefined) },
  clipboard: { writeText: vi.fn() },
  desktopCapturer: { getSources: vi.fn(async () => []) },
  Menu: { buildFromTemplate: vi.fn(() => ({ popup: vi.fn() })) },
  systemPreferences: { askForMediaAccess: vi.fn(async () => true) },
}));

import { session } from 'electron';
import { Shell } from './shell';

describe('Shell state synchronization and lastUrl tracking', () => {
  let dataDir: string;

  beforeEach(() => {
    mocks.reset();
    dataDir = fs.mkdtempSync(path.join(os.tmpdir(), 'tico-shell-test-'));
  });

  afterEach(() => {
    fs.rmSync(dataDir, { recursive: true, force: true });
  });

  const makeShell = (file: C.CompaniesFile = C.emptyFile()) =>
    new Shell({
      dataDir,
      version: '0.1.0',
      userAgent: 'TicoDesktop/3',
      file,
      portalSignIn: vi.fn(),
      changed: vi.fn(),
    });

  it('keeps file and entries synchronized across await beforeLoad in addOrigin', async () => {
    const initial = C.addCompany(C.emptyFile(), 'https://acme.example', 'cacme').file;
    const shell = makeShell(initial);
    const gate = deferred();

    const adding = shell.addOrigin('https://beta.example', async () => {
      await gate.promise;
    });

    // While beforeLoad is suspended, beta is NOT yet in companies or activeId, so no caller sees a half-added company.
    expect(shell.companies.map((c) => c.url)).toEqual(['https://acme.example']);
    expect(shell.activeId).toBe('cacme');
    expect(shell.list(null).map((c) => c.id)).toEqual(['cacme']);
    expect(() => shell.openDeepLink(`tico://open?u=${encodeURIComponent('https://beta.example/next/tasks')}`)).not.toThrow();

    gate.resolve();
    const added = await adding;
    expect(shell.companies.map((c) => c.id)).toEqual(['cacme', added.id]);
    expect(shell.company(added.id)?.url).toBe('https://beta.example');
    expect(shell.activeId).toBe(added.id);

    // A failing beforeLoad leaves file, entries, and companies.json untouched.
    await expect(
      shell.addOrigin('https://gamma.example', async () => {
        throw new Error('cookie copy failed');
      }),
    ).rejects.toThrow('cookie copy failed');
    expect(shell.companies.map((c) => c.url)).toEqual(['https://acme.example', 'https://beta.example']);
  });

  it('does not duplicate or clobber state when two addOrigin calls race on the same origin', async () => {
    const shell = makeShell();
    const gate1 = deferred();
    const gate2 = deferred();

    const first = shell.addOrigin('https://acme.example', async () => gate1.promise);
    const second = shell.addOrigin('https://acme.example', async () => gate2.promise);

    gate1.resolve();
    const winner = await first;
    gate2.resolve();
    const loser = await second;

    expect(loser.id).toBe(winner.id);
    expect(shell.companies).toHaveLength(1);
    expect(shell.company(winner.id)?.url).toBe('https://acme.example');
  });

  it('a manual add that races a Cloud sign-in shows the company whose session got the sign-in cookies', async () => {
    const shell = makeShell();
    const cookiesReady = deferred();
    // The Cloud flow copies its sign-in cookies into the new company's session before its first page.
    const cloud = shell.addOrigin(
      'https://acme.example',
      async (c) => {
        await cookiesReady.promise;
        await session.fromPartition(c.partition).cookies.set({ url: 'https://acme.example/', name: 'sid', value: 'v' });
      },
      false,
    );
    // Meanwhile the person types the same address on the Add company page.
    const manual = shell.addOrigin('https://acme.example');
    cookiesReady.resolve();
    const [fromCloud, fromManual] = await Promise.all([cloud, manual]);

    expect(fromManual.id).toBe(fromCloud.id);
    expect(shell.companies).toHaveLength(1);
    expect(shell.activeId).toBe(fromCloud.id);
    const shown = shell.contentsOf(fromCloud.id) as unknown as InstanceType<typeof mocks.FakeWebContents>;
    expect(shown.session.partition).toBe(fromCloud.partition);
    expect(shown.session.cookies.set).toHaveBeenCalledWith(expect.objectContaining({ name: 'sid' }));
    expect(shown.session.clearStorageData).not.toHaveBeenCalled();
    expect(mocks.views.filter((v) => v.webContents.session.partition === fromCloud.partition)).toHaveLength(1);
  });

  it('keeps file and entries synchronized across await clearStorageData in remove', async () => {
    let { file } = C.addCompany(C.emptyFile(), 'https://acme.example', 'cacme');
    ({ file } = C.addCompany(file, 'https://beta.example', 'cbeta'));
    const shell = makeShell(file);
    expect(shell.activeId).toBe('cbeta');

    const storageGate = deferred();
    mocks.setClearStorageGate(() => storageGate.promise);

    const removing = shell.remove('cbeta');
    // Let showMessageBox resolve and reach clearStorageData.
    await Promise.resolve();
    await Promise.resolve();

    // During clearStorageData(), file and entries are BOTH already updated — no split state or throws.
    expect(shell.company('cbeta')).toBeUndefined();
    expect(shell.companies.map((c) => c.id)).toEqual(['cacme']);
    expect(shell.activeId).toBe('cacme');
    expect(shell.list(null).map((c) => c.id)).toEqual(['cacme']);
    expect(() => shell.cancelLocal()).not.toThrow();
    expect(() => shell.openDeepLink(`tico://open?u=${encodeURIComponent('https://beta.example/next/tasks')}`)).not.toThrow();

    storageGate.resolve();
    await removing;
    expect(shell.companies.map((c) => c.id)).toEqual(['cacme']);
    expect(shell.activeId).toBe('cacme');
  });

  it('refreshes entry.company.lastUrl on committed navigations so reloads and retries use the latest URL', () => {
    const initial = C.addCompany(C.emptyFile(), 'https://acme.example', 'cacme').file;
    const shell = makeShell(initial);

    const wc = shell.contentsOf('cacme') as unknown as InstanceType<typeof mocks.FakeWebContents>;
    expect(wc).not.toBeNull();
    const navigated = 'https://acme.example/next/tasks/412';
    wc.emit('did-navigate-in-page', {}, navigated, true);

    // entry.company must reflect the committed URL immediately, not stay at the startup company object.
    expect(shell.company('cacme')?.lastUrl).toBe(navigated);

    // Simulate a load failure and retry via the unreachable local page: retryLocal must load the latest URL.
    wc.emit('did-fail-load', {}, -106, 'ERR_INTERNET_DISCONNECTED', navigated, true);
    expect(shell.localState).toEqual({ page: 'unreachable', companyId: 'cacme' });
    wc.loadedUrls.length = 0;
    shell.retryLocal();
    expect(wc.loadedUrls).toEqual([navigated]);
  });
});
