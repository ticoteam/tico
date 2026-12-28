import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { WebContents } from 'electron';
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
    clearCache = vi.fn(async () => undefined);
    clearCodeCaches = vi.fn(async () => undefined);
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
    private nextFindId = 1;
    findInPage = vi.fn(() => this.nextFindId++);
    stopFindInPage = vi.fn();
    send(channel: string, value: unknown): void {
      if (this.destroyed) throw new Error('Object has been destroyed');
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
    setBorderRadius = vi.fn();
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
    readonly childOrder: FakeWebContentsView[] = [];
    readonly contentView = {
      addChildView: (v: FakeWebContentsView) => {
        this.children.add(v);
        const idx = this.childOrder.indexOf(v);
        if (idx >= 0) this.childOrder.splice(idx, 1);
        this.childOrder.push(v);
      },
      removeChildView: (v: FakeWebContentsView) => {
        this.children.delete(v);
        const idx = this.childOrder.indexOf(v);
        if (idx >= 0) this.childOrder.splice(idx, 1);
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

  /** The small call window: a BrowserWindow with its own page, ended by close() or destroy(). */
  class FakeBrowserWindow extends FakeBaseWindow {
    readonly webContents: FakeWebContents;
    private ended = false;
    constructor(opts?: { webPreferences?: { partition?: string } }) {
      super();
      this.webContents = new FakeWebContents(opts?.webPreferences?.partition ?? 'default');
    }
    override isDestroyed = () => this.ended;
    setAlwaysOnTop = vi.fn();
    loadURL = vi.fn(async (url: string) => this.webContents.setURL(url));
    destroy(): void {
      if (this.ended) return;
      this.ended = true;
      this.emit('closed');
    }
    close(): void {
      let prevented = false;
      this.emit('close', { preventDefault: () => (prevented = true) });
      if (!prevented) this.destroy();
    }
  }

  return {
    FakeBrowserWindow,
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
  BrowserWindow: mocks.FakeBrowserWindow,
  WebContentsView: mocks.FakeWebContentsView,
  dialog: {
    showMessageBox: vi.fn(async () => ({ response: mocks.getDialogResponse() })),
  },
  nativeImage: {
    createFromBitmap: vi.fn(() => ({})),
  },
  nativeTheme: Object.assign(new mocks.EventEmitter(), { shouldUseDarkColors: false }),
  net: { isOnline: () => true },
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

import { nativeTheme, session } from 'electron';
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

type FakeWc = InstanceType<typeof mocks.FakeWebContents>;
const unloadEvent = () => ({ preventDefault: vi.fn() });

describe('Shell lifecycle: local pages, removal, quitting', () => {
  let dataDir: string;

  beforeEach(() => {
    mocks.reset();
    dataDir = fs.mkdtempSync(path.join(os.tmpdir(), 'tico-shell-test-'));
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    fs.rmSync(dataDir, { recursive: true, force: true });
  });

  const makeShell = (file: C.CompaniesFile) =>
    new Shell({ dataDir, version: '0.1.0', userAgent: 'TicoDesktop/3', file, portalSignIn: vi.fn(), changed: vi.fn() });
  const two = () => C.addCompany(C.addCompany(C.emptyFile(), 'https://acme.example', 'cacme').file, 'https://beta.example', 'cbeta').file;
  const wcOf = (shell: Shell, id: string) => shell.contentsOf(id) as unknown as FakeWc;
  /** The company on screen finished its first load: the others kept live start loading. */
  const started = (shell: Shell) => {
    wcOf(shell, shell.activeId!).emit('did-stop-loading');
    return shell;
  };
  const localView = () => mocks.views.find((v) => v.webContents.session.partition === 'tico-local')!;

  it('a hidden Cannot reach page is unloaded and can no longer reload the company', () => {
    const shell = makeShell(C.addCompany(C.emptyFile(), 'https://acme.example', 'cacme').file);
    const wc = wcOf(shell, 'cacme');
    wc.emit('did-fail-load', {}, -106, 'ERR_INTERNET_DISCONNECTED', 'https://acme.example/next/', true);
    expect(shell.localState).toEqual({ page: 'unreachable', companyId: 'cacme' });
    const local = localView().webContents;
    const page = local.getURL();
    expect(shell.isLocalPage(local as unknown as WebContents, page, true)).toBe(true);

    // the company answers again (a quiet retry): Cannot reach goes
    wc.emit('did-start-loading');
    wc.emit('did-finish-load');
    expect(shell.localState).toBeNull();
    expect(local.getURL()).toBe('about:blank');
    expect(shell.isLocalPage(local as unknown as WebContents, page, true)).toBe(false);

    // the old page's 'online' handler, had it run: nothing reloads
    wc.loadedUrls.length = 0;
    shell.retryLocal();
    expect(wc.loadedUrls).toEqual([]);
  });

  it('Try again on a shown Cannot reach page leaves a company that came back meanwhile alone', () => {
    const shell = makeShell(C.addCompany(C.emptyFile(), 'https://acme.example', 'cacme').file);
    const wc = wcOf(shell, 'cacme');
    wc.emit('did-fail-load', {}, -106, 'ERR_INTERNET_DISCONNECTED', 'https://acme.example/next/', true);
    // a quiet retry commits its page; Cannot reach stays until that load finishes
    wc.emit('did-start-loading');
    wc.emit('did-navigate', {}, 'https://acme.example/next/tasks', 200, 'OK');
    expect(shell.localState).toEqual({ page: 'unreachable', companyId: 'cacme' });
    wc.loadedUrls.length = 0;
    shell.retryLocal();
    expect(wc.loadedUrls).toEqual([]);
  });

  it('Try again on a shown Cannot reach page never loads a company that was unloaded', () => {
    const shell = makeShell(C.addCompany(C.emptyFile(), 'https://acme.example', 'cacme').file);
    const wc = wcOf(shell, 'cacme');
    wc.emit('did-fail-load', {}, -106, 'ERR_INTERNET_DISCONNECTED', 'https://acme.example/next/', true);
    expect(shell.localState).toEqual({ page: 'unreachable', companyId: 'cacme' });
    // unloadExtra() never unloads the company on screen; this pins the guard should that ever change
    (shell as unknown as { entries: Map<string, { loaded: boolean }> }).entries.get('cacme')!.loaded = false;
    wc.loadedUrls.length = 0;
    shell.retryLocal();
    expect(wc.loadedUrls).toEqual([]);
  });

  it('Try again on a shown Cannot reach page reloads a company still failing', () => {
    const shell = makeShell(C.addCompany(C.emptyFile(), 'https://acme.example', 'cacme').file);
    const wc = wcOf(shell, 'cacme');
    wc.emit('did-fail-load', {}, -106, 'ERR_INTERNET_DISCONNECTED', 'https://acme.example/next/', true);
    wc.loadedUrls.length = 0;
    shell.retryLocal();
    expect(wc.loadedUrls).toEqual(['https://acme.example/']); // its first page (no place saved yet)
    expect(shell.localState).toBeNull();
  });

  it('removing or signing out a company destroys its call window before its session is cleared', async () => {
    const shell = makeShell(two());
    const close = vi.spyOn(shell.call, 'close');
    const told = () => wcOf(shell, 'cbeta').sent.filter(([ch]) => ch === 'call:state').map(([, v]) => v);
    wcOf(shell, 'cbeta').setURL('https://beta.example/next/');

    shell.openCall('cbeta', 'call-1');
    expect(shell.call.live).toBe(true);
    shell.signingOut('cbeta');
    expect(shell.call.live).toBe(false);
    expect(shell.call.belongsTo('cbeta')).toBe(false);
    expect(told()).toEqual(['open', 'closed']);

    shell.openCall('cbeta', 'call-2');
    let endedFirst: boolean | null = null;
    mocks.setClearStorageGate(async () => {
      endedFirst = !shell.call.live && !shell.call.belongsTo('cbeta');
    });
    await shell.remove('cbeta');
    expect(endedFirst).toBe(true);
    expect(close).not.toHaveBeenCalled();
  });

  it("a company's beforeunload cannot hold the app's quit or its unloading", () => {
    let file = C.emptyFile();
    for (let i = 1; i <= 7; i++) file = C.addCompany(file, `https://c${i}.example`, `c${i}`).file;
    const shell = started(makeShell(file)); // c7 active and six loaded
    const before = [1, 2, 3, 4, 5, 7].map((i) => ({ id: `c${i}`, wc: wcOf(shell, `c${i}`) }));
    shell.switchTo('c6'); // the seventh: the one shown longest ago unloads and closes its renderer
    const evicted = before.find((b) => b.wc.isDestroyed());
    expect(evicted).toBeDefined();
    expect(shell.contentsOf(evicted!.id)).toBeNull();
    const held = unloadEvent();
    evicted!.wc.emit('will-prevent-unload', held);
    expect(held.preventDefault).toHaveBeenCalled();

    const active = wcOf(shell, 'c6');
    const asked = unloadEvent();
    active.emit('will-prevent-unload', asked);
    expect(asked.preventDefault).not.toHaveBeenCalled();
    shell.setQuitting();
    const quitting = unloadEvent();
    active.emit('will-prevent-unload', quitting);
    expect(quitting.preventDefault).toHaveBeenCalled();
  });

  it("a call window's 'return' for a company that is gone does nothing", () => {
    const shell = makeShell(two());
    const notify = (shell as unknown as { notifyCall(id: string, s: string): void }).notifyCall.bind(shell);
    expect(() => notify('cgone', 'return')).not.toThrow();
    expect(shell.activeId).toBe('cbeta');
  });

  it('a server check the person left behind is aborted and never adds the server', async () => {
    const answer = deferred<Response>();
    const signals: AbortSignal[] = [];
    vi.stubGlobal(
      'fetch',
      vi.fn((_url: string, init: RequestInit) => {
        signals.push(init.signal!);
        return answer.promise;
      }),
    );
    const shell = makeShell(C.addCompany(C.emptyFile(), 'https://acme.example', 'cacme').file);
    shell.showLocal({ page: 'add' });
    const adding = shell.addServer('https://beta.example');
    shell.cancelLocal(); // back to Acme while the check runs
    expect(signals[0]!.aborted).toBe(true);
    answer.resolve(new Response(JSON.stringify({ service: 'tico' }), { status: 200 }));
    expect((await adding).ok).toBe(false);
    expect(shell.companies.map((c) => c.url)).toEqual(['https://acme.example']);
    expect(shell.activeId).toBe('cacme');
  });

  it('a server check that ends after quit began never adds the server', async () => {
    const answer = deferred<Response>();
    vi.stubGlobal('fetch', vi.fn(() => answer.promise));
    const shell = makeShell(C.emptyFile());
    const adding = shell.addServer('https://beta.example');
    shell.setQuitting();
    answer.resolve(new Response(JSON.stringify({ service: 'tico' }), { status: 200 }));
    expect((await adding).ok).toBe(false);
    expect(shell.companies).toEqual([]);
  });

  it('a server check still current adds the server', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ service: 'tico' }), { status: 200 })));
    const shell = makeShell(C.emptyFile());
    expect(await shell.addServer('https://beta.example')).toEqual({ ok: true });
    expect(shell.companies.map((c) => c.url)).toEqual(['https://beta.example']);
  });

  it('quitting saves the last place at once', () => {
    const shell = makeShell(C.addCompany(C.emptyFile(), 'https://acme.example', 'cacme').file);
    const at = 'https://acme.example/next/tasks/9';
    wcOf(shell, 'cacme').emit('did-navigate-in-page', {}, at, true);
    shell.setQuitting();
    const saved = JSON.parse(fs.readFileSync(path.join(dataDir, 'companies.json'), 'utf8')) as C.CompaniesFile;
    expect(saved.companies[0]!.lastUrl).toBe(at);
  });

  it("shows a company's own page colour behind it, now and at the next start", () => {
    const shell = started(makeShell(two()));
    const win = shell.win as unknown as InstanceType<typeof mocks.FakeBaseWindow>;
    const wc = wcOf(shell, 'cbeta');
    win.setBackgroundColor.mockClear();
    wc.emit('did-change-theme-color', {}, '#0B0B0B');
    expect(win.setBackgroundColor).toHaveBeenLastCalledWith('#0B0B0B');
    // a page with no colour of its own, one that is no colour, and a sign-in provider's change nothing
    wc.emit('did-change-theme-color', {}, null);
    wc.emit('did-change-theme-color', {}, 'red');
    wc.setURL('https://accounts.example/sign-in');
    wc.emit('did-change-theme-color', {}, '#FFFFFF');
    expect(shell.company('cbeta')?.ground).toBe('#0B0B0B');
    // the other company has none: the computer's
    shell.switchTo('cacme');
    expect(win.setBackgroundColor).toHaveBeenLastCalledWith('#E9E9E9');
    shell.setQuitting();
    const saved = C.parseCompanies(JSON.parse(fs.readFileSync(path.join(dataDir, 'companies.json'), 'utf8')));
    expect(saved.companies.map((c) => c.ground)).toEqual([undefined, '#0B0B0B']);
  });

  it('skips a destroyed page or window on full screen, dom-ready and a theme change', () => {
    const shell = started(makeShell(two()));
    const gone = wcOf(shell, 'cacme');
    gone.close();
    expect(() => shell.win.emit('enter-full-screen')).not.toThrow();
    expect(() => gone.emit('dom-ready')).not.toThrow();
    const win = shell.win as unknown as InstanceType<typeof mocks.FakeBaseWindow>;
    win.isDestroyed = () => true;
    win.setBackgroundColor.mockClear();
    nativeTheme.emit('updated');
    expect(win.setBackgroundColor).not.toHaveBeenCalled();
  });

  it('caps crash auto-reloads to 3 within 60s, ignores unloaded views, and shows unreachable once exceeded', () => {
    vi.useFakeTimers();
    try {
      vi.setSystemTime(new Date('2026-01-01T00:00:00Z'));
      const shell = started(makeShell(two()));
      const activeWc = wcOf(shell, 'cbeta');
      const unloadedWc = wcOf(shell, 'cacme');

      // An unloaded view must never auto-reload on render-process-gone.
      (shell as unknown as { entries: Map<string, { loaded: boolean }> }).entries.get('cacme')!.loaded = false;
      unloadedWc.emit('render-process-gone', {}, { reason: 'crashed' });
      expect(unloadedWc.reload).not.toHaveBeenCalled();

      // Clean exits never auto-reload.
      activeWc.emit('render-process-gone', {}, { reason: 'clean-exit' });
      expect(activeWc.reload).not.toHaveBeenCalled();

      // Up to 3 crashes within 60s auto-reload; the 4th stops reloading and shows unreachable.
      activeWc.emit('render-process-gone', {}, { reason: 'crashed' });
      activeWc.emit('render-process-gone', {}, { reason: 'crashed' });
      activeWc.emit('render-process-gone', {}, { reason: 'crashed' });
      expect(activeWc.reload).toHaveBeenCalledTimes(3);
      expect(shell.localState).toBeNull();

      activeWc.emit('render-process-gone', {}, { reason: 'crashed' });
      expect(activeWc.reload).toHaveBeenCalledTimes(3);
      expect(shell.localState).toEqual({ page: 'unreachable', companyId: 'cbeta' });

      // After the 60s window passes, auto-reload is permitted again.
      vi.advanceTimersByTime(61_000);
      activeWc.emit('render-process-gone', {}, { reason: 'crashed' });
      expect(activeWc.reload).toHaveBeenCalledTimes(4);
    } finally {
      vi.useRealTimers();
    }
  });

  it('resizes only the currently visible view and sets bounds before showing a view', () => {
    const shell = started(makeShell(two()));
    const win = shell.win as unknown as InstanceType<typeof mocks.FakeBaseWindow>;
    const acmeView = mocks.views.find((v) => v.webContents.id === wcOf(shell, 'cacme').id)!;
    const betaView = mocks.views.find((v) => v.webContents.id === wcOf(shell, 'cbeta').id)!;

    // Resize while beta is active and no local page is shown: only betaView gets setBounds.
    acmeView.setBounds.mockClear();
    betaView.setBounds.mockClear();
    win.getContentBounds = () => ({ x: 0, y: 0, width: 900, height: 700 });
    win.emit('resize');
    expect(betaView.setBounds).toHaveBeenCalledWith({ x: 0, y: 0, width: 900, height: 700 });
    expect(acmeView.setBounds).not.toHaveBeenCalled();

    // Switching to acme sets bounds right before setVisible(true).
    acmeView.setBounds.mockClear();
    const acmeVisibleSpy = vi.spyOn(acmeView, 'setVisible');
    shell.switchTo('cacme');
    expect(acmeView.setBounds).toHaveBeenCalledWith({ x: 0, y: 0, width: 900, height: 700 });
    expect(acmeView.setBounds.mock.invocationCallOrder[0]!).toBeLessThan(acmeVisibleSpy.mock.invocationCallOrder[0]!);

    // Showing local page sets local bounds before setVisible(true); resizing while local is visible only resizes local.
    shell.showLocal({ page: 'add' });
    const lv = localView();
    acmeView.setBounds.mockClear();
    betaView.setBounds.mockClear();
    lv.setBounds.mockClear();
    win.getContentBounds = () => ({ x: 0, y: 0, width: 800, height: 600 });
    win.emit('resize');
    expect(lv.setBounds).toHaveBeenCalledWith({ x: 0, y: 0, width: 800, height: 600 });
    expect(acmeView.setBounds).not.toHaveBeenCalled();
    expect(betaView.setBounds).not.toHaveBeenCalled();

    // Re-showing local sets bounds before setVisible(true).
    shell.hideLocal();
    lv.setBounds.mockClear();
    const localVisibleSpy = vi.spyOn(lv, 'setVisible');
    win.getContentBounds = () => ({ x: 0, y: 0, width: 1024, height: 768 });
    shell.showLocal({ page: 'add' });
    expect(lv.setBounds).toHaveBeenCalledWith({ x: 0, y: 0, width: 1024, height: 768 });
    expect(lv.setBounds.mock.invocationCallOrder[0]!).toBeLessThan(localVisibleSpy.mock.invocationCallOrder[0]!);
  });

  it('clears stale unread count and notifies when unloading an extra company view', () => {
    let file = C.emptyFile();
    for (let i = 1; i <= 7; i++) file = C.addCompany(file, `https://c${i}.example`, `c${i}`).file;
    const changed = vi.fn();
    const shell = started(new Shell({ dataDir, version: '0.1.0', userAgent: 'TicoDesktop/3', file, portalSignIn: vi.fn(), changed }));

    // c7 is active; c1..c5 and c7 are loaded (c1 has shownAt === 0 and is evicted first).
    shell.setNeeds('c1', 5);
    expect(shell.list(null).find((c) => c.id === 'c1')?.needs).toBe(5);

    changed.mockClear();
    const c1Wc = wcOf(shell, 'c1');
    shell.switchTo('c6'); // loads 7th company, evicting and closing c1
    expect(c1Wc.isDestroyed()).toBe(true);
    expect(shell.contentsOf('c1')).toBeNull();
    expect(shell.list(null).find((c) => c.id === 'c1')?.needs).toBe(0);
    expect(changed).toHaveBeenCalled();
  });

  it('does not overwrite Add Company when a background retry fails for the active company', () => {
    const shell = makeShell(C.addCompany(C.emptyFile(), 'https://acme.example', 'cacme').file);
    const wc = wcOf(shell, 'cacme');

    wc.emit('did-fail-load', {}, -106, 'ERR_INTERNET_DISCONNECTED', 'https://acme.example/', true);
    expect(shell.localState).toEqual({ page: 'unreachable', companyId: 'cacme' });

    shell.showLocal({ page: 'add', prefill: 'https://new.example' });
    expect(shell.localState).toEqual({ page: 'add', prefill: 'https://new.example' });

    // Background retry for cacme fails again while the user is on Add Company.
    wc.emit('did-fail-load', {}, -106, 'ERR_INTERNET_DISCONNECTED', 'https://acme.example/', true);
    expect(shell.localState).toEqual({ page: 'add', prefill: 'https://new.example' });
  });

  it('exposes the currently visible webContents, including the local page when shown', () => {
    const shell = makeShell(two());
    expect(shell.visibleContents()).toBe(wcOf(shell, 'cbeta'));
    shell.showLocal({ page: 'add' });
    expect(shell.visibleContents()).toBe(localView().webContents);
    shell.hideLocal();
    expect(shell.visibleContents()).toBe(wcOf(shell, 'cbeta'));
  });

  it('notifies onSignedIn once per sign-in and again after signing out', () => {
    const onSignedIn = vi.fn();
    const shell = new Shell({
      dataDir,
      version: '0.1.0',
      userAgent: 'TicoDesktop/3',
      file: C.addCompany(C.emptyFile(), 'https://acme.example', 'cacme').file,
      portalSignIn: vi.fn(),
      changed: vi.fn(),
      onSignedIn,
    });
    shell.reportSelf('cacme', { name: 'Acme', email: 'a@acme.example', signedOut: false });
    shell.reportSelf('cacme', { name: 'Acme', email: 'a@acme.example', signedOut: false });
    expect(onSignedIn).toHaveBeenCalledTimes(1);
    shell.signingOut('cacme');
    shell.reportSelf('cacme', { name: 'Acme', email: 'a@acme.example', signedOut: true });
    expect(onSignedIn).toHaveBeenCalledTimes(1);
    shell.reportSelf('cacme', { name: 'Acme', email: 'a@acme.example', signedOut: false });
    expect(onSignedIn).toHaveBeenCalledTimes(2);
  });
});

describe('Shell start and memory: the company on screen first, at most MAX_LIVE pages', () => {
  let dataDir: string;

  beforeEach(() => {
    mocks.reset();
    dataDir = fs.mkdtempSync(path.join(os.tmpdir(), 'tico-shell-test-'));
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
    fs.rmSync(dataDir, { recursive: true, force: true });
  });

  type FakeWc = InstanceType<typeof mocks.FakeWebContents>;
  const many = (n: number, active?: string) => {
    let file = C.emptyFile();
    for (let i = 1; i <= n; i++) file = C.addCompany(file, `https://c${i}.example`, `c${i}`).file;
    return active ? C.setActive(file, active) : file;
  };
  const makeShell = (file: C.CompaniesFile, changed = vi.fn()) =>
    new Shell({ dataDir, version: '0.1.0', userAgent: 'TicoDesktop/3', file, portalSignIn: vi.fn(), changed });
  const wcOf = (shell: Shell, id: string) => shell.contentsOf(id) as unknown as FakeWc | null;
  const pages = () => mocks.views.filter((v) => v.webContents.session.partition !== 'tico-local');
  const live = () => pages().filter((v) => v.webContents.loadedUrls.length && !v.webContents.isDestroyed());

  it('loads the company on screen alone, then the others up to the cap, and makes no view for the rest', () => {
    const shell = makeShell(many(9, 'c5'));
    expect(pages()).toHaveLength(1);
    expect(wcOf(shell, 'c5')!.loadedUrls).toEqual(['https://c5.example/']);
    expect(wcOf(shell, 'c1')).toBeNull();

    wcOf(shell, 'c5')!.emit('did-stop-loading');
    // the active one, then the others in list order: six loaded, three never given a view
    expect(live().map((v) => v.webContents.getURL())).toEqual(['https://c5.example/', ...[1, 2, 3, 4, 6].map((i) => `https://c${i}.example/`)]);
    expect(pages()).toHaveLength(6);
    for (const id of ['c7', 'c8', 'c9']) expect(wcOf(shell, id)).toBeNull();

    // a company with no view yet gets one, loads where it was, and the one shown longest ago unloads
    shell.switchTo('c9');
    expect(wcOf(shell, 'c9')!.loadedUrls).toEqual(['https://c9.example/']);
    expect(live()).toHaveLength(6);
    expect(shell.visibleContents()).toBe(shell.contentsOf('c9'));
  });

  it('starts the others when the first load fails, and after a while when it never reports an end', () => {
    const failed = makeShell(many(3, 'c1'));
    wcOf(failed, 'c1')!.emit('did-fail-load', {}, -106, 'ERR_INTERNET_DISCONNECTED', 'https://c1.example/', true);
    expect(wcOf(failed, 'c2')!.loadedUrls).toEqual(['https://c2.example/']);

    mocks.reset();
    vi.useFakeTimers();
    const stuck = makeShell(many(3, 'c1'));
    expect(wcOf(stuck, 'c2')).toBeNull();
    vi.advanceTimersByTime(15_000);
    expect(wcOf(stuck, 'c2')!.loadedUrls).toEqual(['https://c2.example/']);
    expect(wcOf(stuck, 'c3')!.loadedUrls).toEqual(['https://c3.example/']);
    // a later end of the first load starts nothing twice
    wcOf(stuck, 'c1')!.emit('did-stop-loading');
    expect(wcOf(stuck, 'c2')!.loadedUrls).toHaveLength(1);
  });

  it('a Cloud sign-in that picks many servers loads no more than the cap, each signed in before its first page', async () => {
    const shell = makeShell(many(1, 'c1'));
    const loads = vi.spyOn(mocks.FakeWebContents.prototype, 'loadURL');
    const issuer = 'https://portal.acme.example';
    const from = new mocks.FakeSession('portal');
    from.cookies.get.mockResolvedValue([{ domain: 'portal.acme.example', hostOnly: true, name: 'sid', value: 'v', path: '/' }] as never);
    const servers = Array.from({ length: 9 }, (_, i) => `https://s${i + 1}.example`);

    await shell.addPicks({ issuer, servers }, from as never);

    const added = shell.companies.filter((c) => c.url.startsWith('https://s'));
    expect(added).toHaveLength(9);
    expect(shell.activeId).toBe(added[0]!.id);
    expect(live()).toHaveLength(6); // c1 and five picks; at no point more (each add checks the cap before loading)
    for (const c of added) {
      const cookie = mocks.sessions.get(c.partition)!.cookies.set;
      expect(cookie).toHaveBeenCalledWith(expect.objectContaining({ name: 'sid', url: `${issuer}/` }));
      const wc = wcOf(shell, c.id);
      if (!wc) continue; // past the cap: no view and no page until it is shown
      const first = loads.mock.contexts.findIndex((ctx) => ctx === wc);
      expect(cookie.mock.invocationCallOrder[0]!).toBeLessThan(loads.mock.invocationCallOrder[first]!);
    }
    expect(wcOf(shell, added[0]!.id)!.getURL()).toBe('https://s1.example/');
    expect(added.filter((c) => wcOf(shell, c.id) === null)).toHaveLength(4);

    // one waiting past the cap loads, signed in, when it is shown
    const waiting = added.find((c) => wcOf(shell, c.id) === null)!;
    shell.switchTo(waiting.id);
    expect(wcOf(shell, waiting.id)!.getURL()).toBe(`${waiting.url}/`);
    expect(live()).toHaveLength(6);
  });

  it('a new count reaches only loaded pages on their own origin and leaves the menus alone', () => {
    const changed = vi.fn();
    const shell = makeShell(many(9, 'c1'), changed);
    wcOf(shell, 'c1')!.emit('did-stop-loading');
    wcOf(shell, 'c2')!.setURL('https://provider.example/consent'); // a provider's page it reached: never told
    const list = vi.spyOn(shell, 'list');
    changed.mockClear();

    shell.setNeeds('c3', 4);

    // c1 and c3..c6 hear of it: one list each, none built for c2 or for the three never loaded
    expect(list.mock.calls.map((c) => c[0]).sort()).toEqual(['c1', 'c3', 'c4', 'c5', 'c6']);
    expect(changed).not.toHaveBeenCalled();
    const sent = wcOf(shell, 'c4')!.sent.filter(([ch]) => ch === 'companies:changed');
    expect((sent.at(-1)![1] as Array<{ id: string; needs: number }>).find((r) => r.id === 'c3')?.needs).toBe(4);

    shell.reportSelf('c1', { name: 'Acme', email: 'a@c1.example', signedOut: false });
    expect(changed).toHaveBeenCalledTimes(1); // a name can change what the menus show
  });

  it('integrates FindBar with resize, z-order on view creation, company switch, local page, and window hide', () => {
    const shell = makeShell(many(2, 'c1'));
    const win = shell.win as unknown as InstanceType<typeof mocks.FakeBaseWindow>;
    const c1Wc = wcOf(shell, 'c1')!;

    // Open Find Bar on c1 before c2 has been warmed.
    shell.find.open();
    const findView = mocks.views.find((v) => v.webContents.session.partition === 'tico-find')!;
    expect(findView).toBeDefined();
    expect(shell.find.isOpen).toBe(true);
    expect(shell.visibleContents()).toBe(c1Wc);
    expect(win.childOrder.at(-1)).toBe(findView);

    // Warming c2 creates a new company view; Find Bar stays on top of it.
    c1Wc.emit('did-stop-loading');
    expect(wcOf(shell, 'c2')).not.toBeNull();
    expect(win.childOrder.at(-1)).toBe(findView);

    // Resizing repositions the Find Bar.
    findView.setBounds.mockClear();
    win.getContentBounds = () => ({ x: 0, y: 0, width: 900, height: 700 });
    win.emit('resize');
    expect(findView.setBounds).toHaveBeenCalledWith({ x: 900 - 352 - 16, y: 44, width: 352, height: 44 });

    // Switching companies closes the Find Bar and clears highlights on the previous company.
    shell.find.search('needle');
    shell.switchTo('c2');
    expect(shell.find.isOpen).toBe(false);
    expect(c1Wc.stopFindInPage).toHaveBeenCalledWith('clearSelection');

    // Showing a local page closes the Find Bar.
    shell.find.open();
    expect(shell.find.isOpen).toBe(true);
    shell.showLocal({ page: 'add' });
    expect(shell.find.isOpen).toBe(false);

    // Window hide closes the Find Bar.
    shell.find.open();
    expect(shell.find.isOpen).toBe(true);
    win.emit('hide');
    expect(shell.find.isOpen).toBe(false);
  });

  it('adds three companies from three separate Cloud accounts with isolated issuer cookies and refreshes a signed-out company', async () => {
    const shell = makeShell(C.emptyFile());
    const issuer = 'https://accounts.tico.dev';
    const pick = async (origin: string, token: string) => {
      const from = new mocks.FakeSession(`signin-${token}`);
      from.cookies.get.mockResolvedValue([
        { domain: 'accounts.tico.dev', hostOnly: true, name: '__Host-tico_account', value: token, path: '/', secure: true, httpOnly: true, sameSite: 'lax' },
      ] as never);
      await shell.addPicks({ issuer, servers: [origin] }, from as never);
    };

    await pick('https://co-tico-team.tico.team', 'acct-tico');
    await pick('https://tidy.tico.team', 'acct-tidy');
    await pick('https://gamma.tico.team', 'acct-gamma');

    expect(shell.companies.map((c) => c.url)).toEqual([
      'https://co-tico-team.tico.team',
      'https://tidy.tico.team',
      'https://gamma.tico.team',
    ]);
    // Each company partition got only its own account's issuer cookie.
    for (const [url, token] of [
      ['https://co-tico-team.tico.team', 'acct-tico'],
      ['https://tidy.tico.team', 'acct-tidy'],
      ['https://gamma.tico.team', 'acct-gamma'],
    ] as const) {
      const company = shell.companies.find((c) => c.url === url)!;
      const cookieSet = mocks.sessions.get(company.partition)!.cookies.set;
      expect(cookieSet).toHaveBeenCalledTimes(1);
      expect(cookieSet).toHaveBeenNthCalledWith(
        1,
        expect.objectContaining({ url: `${issuer}/`, name: '__Host-tico_account', value: token, domain: undefined }),
      );
    }

    // Re-picking an already-added company while signed out copies the fresh issuer cookie and reloads its page.
    const tidy = shell.companies.find((c) => c.url === 'https://tidy.tico.team')!;
    shell.signingOut(tidy.id);
    const tidyWc = wcOf(shell, tidy.id)!;
    const beforeLoads = tidyWc.loadedUrls.length;
    await pick('https://tidy.tico.team', 'acct-tidy-2');
    const cookieSet = mocks.sessions.get(tidy.partition)!.cookies.set;
    expect(cookieSet).toHaveBeenCalledTimes(2);
    expect(cookieSet).toHaveBeenNthCalledWith(2, expect.objectContaining({ name: '__Host-tico_account', value: 'acct-tidy-2' }));
    expect(tidyWc.loadedUrls.length).toBeGreaterThan(beforeLoads);
    expect(shell.activeId).toBe(tidy.id);
  });

  it('wakes loaded company pages on powerMonitor resume and when switching back to a warm company', async () => {
    const { powerMonitor } = await import('electron');
    const shell = makeShell(many(2, 'c1'));
    const c1Wc = wcOf(shell, 'c1')!;
    c1Wc.emit('did-stop-loading');
    const c2Wc = wcOf(shell, 'c2')!;
    c1Wc.sent.length = 0;
    c2Wc.sent.length = 0;

    // Switching to an already-loaded warm company reveals it before hiding the old view, sends app:shown + app:wake.
    const c1View = mocks.views.find((v) => v.webContents === c1Wc)!;
    const c2View = mocks.views.find((v) => v.webContents === c2Wc)!;
    const hideOld = vi.spyOn(c1View, 'setVisible');
    const showNew = vi.spyOn(c2View, 'setVisible');
    shell.switchTo('c2');
    expect(showNew).toHaveBeenCalledWith(true);
    expect(hideOld).toHaveBeenCalledWith(false);
    expect(showNew.mock.invocationCallOrder[0]!).toBeLessThan(hideOld.mock.invocationCallOrder[0]!);
    expect(c2Wc.sent.some(([ch]) => ch === 'app:shown')).toBe(true);
    expect(c2Wc.sent.some(([ch, payload]) => ch === 'app:wake' && payload === false)).toBe(true);
    c1Wc.sent.length = 0;
    c2Wc.sent.length = 0;

    // Re-selecting the already-active company does not replay app:shown.
    shell.switchTo('c2');
    expect(c2Wc.sent.some(([ch]) => ch === 'app:shown')).toBe(false);
    c2Wc.sent.length = 0;

    // Resuming from OS sleep force-wakes every loaded company view.
    (powerMonitor as unknown as InstanceType<typeof mocks.EventEmitter>).emit('resume');
    expect(c1Wc.sent.some(([ch, payload]) => ch === 'app:wake' && payload === true)).toBe(true);
    expect(c2Wc.sent.some(([ch, payload]) => ch === 'app:wake' && payload === true)).toBe(true);
  });

  it('overrides beforeunload when removing a company so no zombie renderer leaks, and broadcasts update:state to loaded views', async () => {
    const shell = makeShell(many(2, 'c1'));
    const c1Wc = wcOf(shell, 'c1')!;
    c1Wc.emit('did-stop-loading');
    const c2Wc = wcOf(shell, 'c2')!;
    c1Wc.sent.length = 0;
    c2Wc.sent.length = 0;

    // broadcastUpdate pushes update:state to every loaded company page on its own origin.
    shell.broadcastUpdate({ state: 'ready', version: '0.6.468' });
    expect(c1Wc.sent).toContainEqual(['update:state', { state: 'ready', version: '0.6.468' }]);
    expect(c2Wc.sent).toContainEqual(['update:state', { state: 'ready', version: '0.6.468' }]);

    // Simulate a page with an active beforeunload handler: close() fires will-prevent-unload and aborts unless prevented.
    let prevented = false;
    c1Wc.close = function () {
      this.emit('will-prevent-unload', { preventDefault: () => (prevented = true) });
      if (prevented) mocks.FakeWebContents.prototype.close.call(this);
    };

    await shell.remove('c1');
    expect(prevented).toBe(true);
    expect(c1Wc.isDestroyed()).toBe(true);
    expect(shell.company('c1')).toBeUndefined();
  });
});
