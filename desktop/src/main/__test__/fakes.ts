/**
 * The Electron fakes the main-process tests share. A test file mocks the module with them:
 *
 *   vi.mock('electron', async () => (await import('./__test__/fakes')).electron);
 *
 * and imports the same instances to drive and inspect them. Each test file gets its own copy of this module, so the
 * registries below (sessions, views, windows) start empty in every file; `reset()` empties them between tests.
 */
import { vi } from 'vitest';

type Listener = (...args: unknown[]) => void;

export type Deferred<T = void> = { promise: Promise<T>; resolve: (v: T) => void; reject: (e: unknown) => void };

/** A promise the test settles by hand. */
export function deferred<T = void>(): Deferred<T> {
  let resolve!: (v: T) => void;
  let reject!: (e: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

export class EventEmitter {
  private readonly handlers = new Map<string, Listener[]>();
  on(event: string, fn: Listener): this {
    this.handlers.set(event, [...(this.handlers.get(event) ?? []), fn]);
    return this;
  }
  once(event: string, fn: Listener): this {
    const wrapped = (...args: unknown[]) => {
      this.off(event, wrapped);
      fn(...args);
    };
    return this.on(event, wrapped);
  }
  off(event: string, fn: Listener): this {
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

let nextWcId = 1;
let clearStorageGate: (() => Promise<void>) | null = null;
export const sessions = new Map<string, FakeSession>();
export const views: FakeWebContentsView[] = [];
export const windows: FakeBrowserWindow[] = [];

export function reset(): void {
  nextWcId = 1;
  clearStorageGate = null;
  sessions.clear();
  views.length = 0;
  windows.length = 0;
}

/** Holds each clearStorageData until `fn` settles: a sign-out that is still clearing. */
export function setClearStorageGate(fn: (() => Promise<void>) | null): void {
  clearStorageGate = fn;
}

/** The one session of a partition, as session.fromPartition gives it. */
export function sessionFor(partition: string): FakeSession {
  let ses = sessions.get(partition);
  if (!ses) {
    ses = new FakeSession(partition);
    sessions.set(partition, ses);
  }
  return ses;
}

export class FakeSession {
  /** The partitions whose storage was cleared, in order. */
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

export class FakeWebContents extends EventEmitter {
  readonly id = nextWcId++;
  readonly session: FakeSession;
  readonly loadedUrls: string[] = [];
  readonly sent: Array<[string, unknown]> = [];
  /** The page's address: what getURL answers. */
  url = '';
  loadedFile: string | null = null;
  zoomLevel = 0;
  private destroyed = false;
  private loading = false;
  private nextFindId = 1;

  constructor(partition = 'default') {
    super();
    this.session = sessionFor(partition);
  }

  getURL = () => this.url;
  setURL(url: string): void {
    this.url = url;
  }
  isDestroyed = () => this.destroyed;
  isLoading(): boolean {
    return this.loading;
  }
  close(): void {
    this.destroy();
  }
  destroy(): void {
    this.destroyed = true;
    this.emit('destroyed');
  }
  focus = vi.fn();
  reload = vi.fn();
  toggleDevTools = vi.fn();
  getZoomLevel = vi.fn(() => this.zoomLevel);
  setZoomLevel = vi.fn((level: number) => {
    this.zoomLevel = level;
  });
  setWindowOpenHandler = vi.fn();
  findInPage = vi.fn(() => this.nextFindId++);
  stopFindInPage = vi.fn();
  send(channel: string, value: unknown): void {
    if (this.destroyed) throw new Error('Object has been destroyed');
    this.sent.push([channel, value]);
  }
  async loadURL(url: string): Promise<void> {
    this.url = url;
    this.loadedUrls.push(url);
  }
  loadFile = vi.fn(async (file: string) => {
    this.loadedFile = file;
    this.url = `file://${file}`;
  });
}

type ViewOptions = { webPreferences?: { partition?: string } };

export class FakeWebContentsView {
  readonly webContents: FakeWebContents;
  private visible = true;
  constructor(readonly opts?: ViewOptions) {
    this.webContents = new FakeWebContents(opts?.webPreferences?.partition);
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

export class FakeBaseWindow extends EventEmitter {
  readonly children = new Set<FakeWebContentsView>();
  /** The child views, bottom to top. */
  readonly childOrder: FakeWebContentsView[] = [];
  contentBounds = { x: 0, y: 0, width: 1200, height: 800 };
  destroyed = false;
  private fullScreen = false;
  readonly contentView = {
    addChildView: vi.fn((v: FakeWebContentsView) => {
      this.children.add(v);
      const idx = this.childOrder.indexOf(v);
      if (idx >= 0) this.childOrder.splice(idx, 1);
      this.childOrder.push(v);
    }),
    removeChildView: vi.fn((v: FakeWebContentsView) => {
      this.children.delete(v);
      const idx = this.childOrder.indexOf(v);
      if (idx >= 0) this.childOrder.splice(idx, 1);
    }),
  };
  isDestroyed = () => this.destroyed;
  isFullScreen = vi.fn(() => this.fullScreen);
  setFullScreen = vi.fn((flag: boolean) => {
    this.fullScreen = flag;
  });
  isMinimized = () => false;
  isMaximized = () => false;
  getNormalBounds = () => ({ x: 0, y: 0, width: 1200, height: 800 });
  getContentBounds = () => this.contentBounds;
  maximize = vi.fn();
  unmaximize = vi.fn();
  minimize = vi.fn();
  restore = vi.fn();
  show = vi.fn();
  hide = vi.fn();
  focus = vi.fn();
  setBackgroundColor = vi.fn();
  setOverlayIcon = vi.fn();
  static getFocusedWindow = () => null;
}

/** A window with its own page (the small call window, the sign-in window), ended by close() or destroy(). */
export class FakeBrowserWindow extends FakeBaseWindow {
  readonly webContents: FakeWebContents;
  /** Its page has a beforeunload that asks to stay (held.ts with writes waiting). */
  holdsUnload = false;
  constructor(opts?: ViewOptions) {
    super();
    this.webContents = new FakeWebContents(opts?.webPreferences?.partition);
    windows.push(this);
  }
  setAlwaysOnTop = vi.fn();
  loadURL = vi.fn(async (url: string) => this.webContents.setURL(url));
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

/** The electron module, as far as the main process uses it; a test spreads its own changes over it. */
export const electron = {
  app: {
    getName: () => 'Tico',
    quit: vi.fn(),
    dock: { setBadge: vi.fn() },
    setBadgeCount: vi.fn(),
  },
  BaseWindow: FakeBaseWindow,
  BrowserWindow: FakeBrowserWindow,
  WebContentsView: FakeWebContentsView,
  dialog: { showMessageBox: vi.fn(async () => ({ response: 0 })) },
  nativeImage: { createFromBitmap: vi.fn(() => ({})) },
  nativeTheme: Object.assign(new EventEmitter(), { shouldUseDarkColors: false }),
  net: { isOnline: () => true },
  powerMonitor: new EventEmitter(),
  screen: {
    getAllDisplays: () => [{ workArea: { x: 0, y: 0, width: 1920, height: 1080 } }],
    getPrimaryDisplay: () => ({ workArea: { x: 0, y: 0, width: 1920, height: 1080 } }),
  },
  session: { fromPartition: sessionFor },
  shell: { openExternal: vi.fn(async () => undefined) },
  clipboard: { writeText: vi.fn() },
  desktopCapturer: { getSources: vi.fn(async () => []) },
  Menu: { buildFromTemplate: vi.fn(() => ({ popup: vi.fn() })) },
  systemPreferences: { askForMediaAccess: vi.fn(async () => true) },
};
