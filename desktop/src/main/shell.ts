// The one window (platforms.md 4.2, 4.4): a BaseWindow holding a WebContentsView per company, all kept alive with
// only the active one shown, plus one local view for the Add company and Cannot reach pages.
import { randomBytes } from 'node:crypto';
import * as fs from 'node:fs';
import * as path from 'node:path';
import { pathToFileURL } from 'node:url';
import { app, BaseWindow, dialog, nativeImage, nativeTheme, net, powerMonitor, screen, session, WebContentsView, type NativeImage, type Session, type WebContents } from 'electron';
import type { CallWindowState, CompanyRef, UpdateState } from '../bridge';
import { appUrl, checkAddress, hostOf, localSignInUrl } from './address';
import { anyCallLive, badgeFor, dotBitmap } from './badge';
import { CallWindow } from './callWindow';
import * as C from './companies';
import { guardNavigation, hardenSession, pageWebPreferences } from './contents';
import { parseDeepLink } from './deeplink';
import { FindBar } from './findBar';
import { checkServer, type Health } from './health';
import { log } from './log';
import { loadAtStart, MAX_LIVE, viewsToUnload } from './memory';
import { issuerCookie, type Picks } from './portal';
import { onOwnOrigin } from './validate';
import { loadWindowState, MIN_HEIGHT, MIN_WIDTH, restoreFrame, saveWindowState } from './windowState';

/** Where macOS puts the window buttons: in line with the trail's row over the sheets (8 to 40 from the top). */
const TRAFFIC_LIGHTS = { x: 22, y: 18 };
/** What the page keeps clear of the buttons, from the window's top left corner (handed to the page as CSS vars). */
export const BUTTONS_INSET = { left: 92, top: 40 };

/** Base retry interval for unreachable companies (exponentially backed off up to MAX_RETRY_MS when still failing). */
const RETRY_MS = 30_000;
const MAX_RETRY_MS = 5 * 60_000;
/** Destroy the hidden local helper view after this long unused so it does not keep a renderer alive permanently. */
const LOCAL_IDLE_DISPOSE_MS = 60_000;
/** Cap automatic crash reloads per company within a rolling window so a broken page stops instead of spinning. */
const MAX_CRASH_RELOADS = 3;
const CRASH_WINDOW_MS = 60_000;
/** The other companies load once the one on screen has; this long at most when its first load never reports an end. */
const WARM_AFTER_MS = 15_000;

const LOCAL_DIR = path.join(__dirname, '..', 'local');
const LOCAL_PRELOAD = path.join(__dirname, '..', 'localPreload.js');

type Entry = {
  company: C.Company;
  /** Made when its page first loads: a company never opened since launch holds no native view or page. */
  view: WebContentsView | null;
  needs: number;
  signedOut: boolean;
  /** The page has reported a signed-in state since creation or last sign-out; drives one post-sign-in update recheck. */
  signedInReported: boolean;
  filesOrigin: string | null;
  failed: boolean;
  /** Crash-reload cap reached: retryFailed() leaves it alone until the person retries or switches back. */
  crashed: boolean;
  /** The page reported it is in a call; it ends with the page (another document, a crash, sign-out). */
  callLive: boolean;
  /** Its page is loaded (memory.ts: past six companies the one shown longest ago is unloaded until it is shown). */
  loaded: boolean;
  shownAt: number;
  /** Timestamps of recent automatic crash reloads for this company. */
  crashes: number[];
};

export type LocalState = { page: 'add'; prefill?: string } | { page: 'unreachable'; companyId: string };

export type Caller = { company: C.Company; kind: 'main' | 'call' };

export type ShellOptions = {
  dataDir: string;
  version: string;
  userAgent: string;
  file: C.CompaniesFile;
  portalSignIn(): void;
  changed(): void;
  onSignedIn?(): void;
};

/** The colour behind a page not drawn yet: the company's own as its page last had it (its theme may not be the
 * computer's), else the computer's. */
const background = (company?: C.Company) => company?.ground ?? (nativeTheme.shouldUseDarkColors ? '#0B0B0B' : '#E9E9E9');

let overlay: NativeImage | null = null;
const overlayIcon = () => (overlay ??= nativeImage.createFromBitmap(dotBitmap(16), { width: 16, height: 16 }));

export class Shell {
  readonly win: BaseWindow;
  readonly call: CallWindow;
  readonly find: FindBar;
  private file: C.CompaniesFile;
  private readonly entries = new Map<string, Entry>();
  /** Adds still preparing their session, by origin (`addOrigin`). */
  private readonly adding = new Map<string, Promise<C.Company>>();
  /** The local view; `state` is null while it is hidden (and unloaded, so its page can do nothing). */
  private local: { view: WebContentsView; state: LocalState | null } | null = null;
  private localIdleTimer: NodeJS.Timeout | null = null;
  private retryTimer: NodeJS.Timeout | null = null;
  private retryDelayMs = RETRY_MS;
  /**
   * Bumped whenever the local page is shown, hidden or left, and at quit: a server check started under an older value
   * (`addServer`) is aborted and never adds its server.
   */
  private localGen = 0;
  private localAbort: AbortController | null = null;
  private quitting = false;
  private lastBadge = '';

  constructor(private readonly opts: ShellOptions) {
    this.file = opts.file;
    this.win = this.createWindow();
    this.call = new CallWindow({
      preloadArgs: () => this.preloadArgs(),
      userAgent: opts.userAgent,
      others: (id) => this.others(id),
      switchTo: (id, url) => void this.switchTo(id, url),
      notify: (id, state) => this.notifyCall(id, state),
      quitting: () => this.quitting,
      filesOrigin: (id) => this.entries.get(id)?.filesOrigin ?? null,
    });
    this.find = new FindBar({
      win: this.win,
      preloadArgs: () => this.preloadArgs(),
      targetContents: () => this.visibleContents(),
    });
    const active = this.file.active;
    const first = loadAtStart(
      this.file.companies.map((c) => c.id),
      active,
    );
    for (const company of this.file.companies) this.createEntry(company, false);
    // The company on screen loads alone; the others it keeps live start once its page has loaded (or failed to).
    const rest = [...first].filter((id) => id !== active);
    if (active) {
      this.switchTo(active);
      this.afterFirstLoad(active, () => this.warm(rest));
    } else {
      this.showLocal({ page: 'add' });
      this.warm(rest);
    }
    powerMonitor.on('resume', () => {
      this.retryDelayMs = RETRY_MS;
      this.retryFailed();
      for (const e of this.entries.values()) if (e.loaded && !e.failed) this.sendToPage(e, 'app:wake', true);
    });
  }

  // ------------------------------------------------------------------------------------------------ the window

  private createWindow(): BaseWindow {
    const stateFile = path.join(this.opts.dataDir, 'window-state.json');
    const areas = screen.getAllDisplays().map((d) => d.workArea);
    const frame = restoreFrame(loadWindowState(stateFile, fs.readFileSync), areas, screen.getPrimaryDisplay().workArea);
    const mac = process.platform === 'darwin';
    const win = new BaseWindow({
      x: frame.x,
      y: frame.y,
      width: frame.width,
      height: frame.height,
      minWidth: MIN_WIDTH,
      minHeight: MIN_HEIGHT,
      title: app.getName(),
      backgroundColor: background(this.activeCompany),
      ...(mac ? { titleBarStyle: 'hidden' as const, trafficLightPosition: TRAFFIC_LIGHTS } : {}),
    });
    if (frame.maximized) win.maximize();

    let timer: NodeJS.Timeout | null = null;
    const save = () => {
      if (win.isDestroyed() || win.isFullScreen() || win.isMinimized()) return;
      try {
        saveWindowState(stateFile, { ...win.getNormalBounds(), maximized: win.isMaximized() }, fs);
      } catch {
        log('warn', 'could not save the window frame');
      }
    };
    const later = () => {
      if (timer) clearTimeout(timer);
      timer = setTimeout(() => {
        save();
        this.layoutHidden();
      }, 400);
    };
    win.on('resize', () => {
      this.layout();
      later();
    });
    win.on('move', later);
    win.on('maximize', later);
    win.on('unmaximize', later);
    win.on('enter-full-screen', () => this.sendFrame(true));
    win.on('leave-full-screen', () => this.sendFrame(false));
    win.on('hide', () => this.find.close('clearSelection', false));
    win.on('close', (e) => {
      this.find.close('clearSelection', false);
      save();
      // macOS keeps the app and every company's page alive with the window closed, so rings and the badge go on.
      if (process.platform === 'darwin' && !this.quitting) {
        e.preventDefault();
        win.hide();
        return;
      }
      // Windows and Linux have no app without its window: closing it quits (the small call window goes too).
      if (process.platform !== 'darwin' && !this.quitting) app.quit();
    });
    nativeTheme.on('updated', () => {
      if (!win.isDestroyed()) win.setBackgroundColor(background(this.activeCompany));
    });
    return win;
  }

  setQuitting(): void {
    this.quitting = true;
    this.find.close('clearSelection', false);
    this.bumpLocal();
    // The last place a page committed is saved now, not by a timer the quit would cut short.
    if (this.persistTimer) {
      clearTimeout(this.persistTimer);
      this.persistTimer = null;
      this.persist();
    }
  }

  showWindow(): void {
    if (this.win.isMinimized()) this.win.restore();
    this.win.show();
    this.win.focus();
  }

  private contentBounds(): { x: number; y: number; width: number; height: number } {
    const { width, height } = this.win.getContentBounds();
    return { x: 0, y: 0, width, height };
  }

  private layout(): void {
    const bounds = this.contentBounds();
    if (this.localState !== null) {
      this.local?.view.setBounds(bounds);
    } else {
      const active = this.file.active ? this.entries.get(this.file.active) : undefined;
      active?.view?.setBounds(bounds);
    }
    this.find.layout();
  }

  /** Syncs hidden warm company views once window resizing settles so switching back never jumps/reflows. */
  private layoutHidden(): void {
    if (this.win.isDestroyed()) return;
    const bounds = this.contentBounds();
    for (const e of this.entries.values()) {
      if (e.company.id === this.file.active && this.localState === null) continue;
      e.view?.setBounds(bounds);
    }
  }

  preloadArgs(): string[] {
    const platform = process.platform === 'darwin' ? 'mac' : process.platform === 'win32' ? 'windows' : 'linux';
    const inset = process.platform === 'darwin' ? `${BUTTONS_INSET.left},${BUTTONS_INSET.top}` : '0,0';
    return [`--tico-shell-version=${this.opts.version}`, `--tico-platform=${platform}`, `--tico-inset=${inset}`];
  }

  private sendFrame(fullscreen: boolean): void {
    for (const e of this.entries.values()) {
      const wc = e.view?.webContents;
      if (wc && !wc.isDestroyed()) wc.send('frame:fullscreen', fullscreen);
    }
  }

  // ------------------------------------------------------------------------------------------------ companies

  private persist(): void {
    const file = path.join(this.opts.dataDir, 'companies.json');
    try {
      fs.writeFileSync(`${file}.tmp`, JSON.stringify(this.file, null, 2));
      fs.renameSync(`${file}.tmp`, file);
    } catch {
      log('error', 'could not save companies.json');
    }
  }

  private others(id: string): Array<{ id: string; origin: string }> {
    return this.file.companies.filter((c) => c.id !== id).map((c) => ({ id: c.id, origin: c.url }));
  }

  company(id: string): C.Company | undefined {
    return this.entries.get(id)?.company;
  }

  contentsOf(id: string): WebContents | null {
    const wc = this.entries.get(id)?.view?.webContents;
    return wc && !wc.isDestroyed() ? wc : null;
  }

  /** The webContents currently visible in the main window: the local page when shown, else the active company's. */
  visibleContents(): WebContents | null {
    if (this.localState !== null) {
      const wc = this.local?.view.webContents;
      return wc && !wc.isDestroyed() ? wc : null;
    }
    return this.file.active ? this.contentsOf(this.file.active) : null;
  }

  private createEntry(company: C.Company, load: boolean): Entry {
    const entry: Entry = { company, view: null, needs: 0, signedOut: false, signedInReported: false, filesOrigin: null, failed: false, crashed: false, callLive: false, loaded: false, shownAt: 0, crashes: [] };
    this.entries.set(company.id, entry);
    if (load) this.loadEntry(entry, company.lastUrl ?? appUrl(company.url));
    return entry;
  }

  /** Loads a company's page (making its view first when it has none) and counts it as loaded. */
  private loadEntry(entry: Entry, url: string): void {
    entry.loaded = true;
    void this.viewOf(entry)
      .webContents.loadURL(url)
      .catch(() => undefined);
  }

  /** How many companies hold a loaded page. */
  private loadedCount(): number {
    let n = 0;
    for (const e of this.entries.values()) if (e.loaded) n++;
    return n;
  }

  /** Loads these companies where they were, in order, while fewer than MAX_LIVE are loaded. */
  private warm(ids: readonly string[]): void {
    for (const id of ids) {
      const entry = this.entries.get(id);
      if (!entry || entry.loaded) continue;
      if (this.loadedCount() >= MAX_LIVE) return;
      this.loadEntry(entry, entry.company.lastUrl ?? appUrl(entry.company.url));
    }
  }

  /** Runs `then` once, when the company's first load ends however it ends, or after WARM_AFTER_MS. */
  private afterFirstLoad(id: string, then: () => void): void {
    const wc = this.contentsOf(id);
    let done = false;
    const onFail = (_ev: unknown, code?: number, _desc?: string, _url?: string, isMainFrame?: boolean) => {
      if (isMainFrame === false || code === -3) return;
      once();
    };
    const once = () => {
      if (done) return;
      done = true;
      clearTimeout(timer);
      if (wc) {
        wc.removeListener?.('did-stop-loading', once);
        wc.removeListener?.('did-fail-load', onFail);
        wc.removeListener?.('render-process-gone', once);
        wc.removeListener?.('destroyed', once);
      }
      if (!this.quitting) then();
    };
    const timer = setTimeout(once, WARM_AFTER_MS);
    timer.unref?.();
    if (!wc) {
      once();
      return;
    }
    wc.once('did-stop-loading', once);
    wc.on('did-fail-load', onFail);
    wc.once('render-process-gone', once);
    wc.once('destroyed', once);
  }

  /** The company's view, made (hidden, its session hardened, its page guarded) the first time it is needed. */
  private viewOf(entry: Entry): WebContentsView {
    if (entry.view) return entry.view;
    const company = entry.company;
    const view = new WebContentsView({ webPreferences: pageWebPreferences(company.partition, company.url, this.preloadArgs()) });
    entry.view = view;
    view.setBackgroundColor(background(company));
    const wc = view.webContents;
    hardenSession(wc.session, company.url, this.opts.userAgent);
    guardNavigation(wc, {
      context: () => ({ origin: company.url, others: this.others(company.id), filesOrigin: entry.filesOrigin }),
      switchTo: (id, url) => void this.switchTo(id, url),
      committed: (url) => {
        if (this.entries.get(company.id) !== entry) return;
        entry.failed = false;
        entry.crashed = false;
        this.syncRetryTimer();
        if (entry.company.lastUrl === url) return;
        this.file = C.setLastUrl(this.file, company.id, url);
        entry.company = this.file.companies.find((x) => x.id === company.id) ?? entry.company;
        this.persistSoon();
      },
    });
    // The page's theme: kept for the next start, and shown behind it now (a resize uncovers the window first).
    wc.on('did-change-theme-color', (_e, color) => {
      if (!color || color === entry.company.ground || !this.ownPage(entry)) return;
      this.file = C.setGround(this.file, company.id, color);
      entry.company = this.file.companies.find((x) => x.id === company.id) ?? entry.company;
      view.setBackgroundColor(background(entry.company));
      if (this.file.active === company.id && !this.win.isDestroyed()) this.win.setBackgroundColor(background(entry.company));
      this.persistSoon();
    });
    // A failed load finishes too (its error page): only a load that did not fail counts as loaded.
    let loadFailed = false;
    wc.on('did-start-loading', () => (loadFailed = false));
    wc.on('did-fail-load', (_e, code, _description, _url, isMainFrame) => {
      if (!isMainFrame || code === -3) return; // -3: a navigation replaced by another
      loadFailed = true;
      entry.failed = true;
      this.syncRetryTimer();
      log('warn', `could not load ${company.url} (error ${code})`);
      // a quiet retry that failed again leaves the page as it is (and never wipes Add company)
      if (this.file.active === company.id && !this.showingUnreachable(company.id) && this.localState?.page !== 'add') {
        this.showLocal({ page: 'unreachable', companyId: company.id }, false);
      }
    });
    // Loaded (a retry, Reload, the network back): Cannot reach goes.
    wc.on('did-finish-load', () => {
      if (loadFailed) return;
      entry.failed = false;
      entry.crashed = false;
      this.syncRetryTimer();
      if (this.showingUnreachable(company.id)) this.hideLocal();
    });
    wc.on('dom-ready', () => {
      if (!wc.isDestroyed() && !this.win.isDestroyed()) wc.send('frame:fullscreen', this.win.isFullScreen());
    });
    // A page's beforeunload (the held changes queue) never holds the app's quit or an unload to save memory: Electron
    // would cancel either silently. A navigation the person started may still ask.
    wc.on('will-prevent-unload', (e) => {
      if (this.quitting || !entry.loaded) e.preventDefault();
    });
    // A new document has no room: whatever call the old one reported is over.
    wc.on('did-navigate', () => (entry.callLive = false));
    wc.on('render-process-gone', (_e, details) => {
      entry.callLive = false;
      log('error', `page of ${company.url} stopped: ${details.reason}`);
      if (details.reason === 'clean-exit' || wc.isDestroyed() || !entry.loaded) return;
      const now = Date.now();
      entry.crashes = entry.crashes.filter((t) => now - t < CRASH_WINDOW_MS);
      if (entry.crashes.length < MAX_CRASH_RELOADS) {
        entry.crashes.push(now);
        if (wc.getURL()) wc.reload();
        else void wc.loadURL(entry.company.lastUrl ?? appUrl(company.url)).catch(() => undefined);
        return;
      }
      entry.failed = true;
      entry.crashed = true;
      if (this.file.active === company.id && !this.showingUnreachable(company.id) && this.localState?.page !== 'add') {
        this.showLocal({ page: 'unreachable', companyId: company.id }, false);
      }
    });
    this.win.contentView.addChildView(view);
    view.setVisible(false);
    this.find.raise();
    return view;
  }

  private persistTimer: NodeJS.Timeout | null = null;
  private persistSoon(): void {
    if (this.persistTimer) return;
    this.persistTimer = setTimeout(() => {
      this.persistTimer = null;
      this.persist();
    }, 1000);
  }

  list(forId: string | null): CompanyRef[] {
    return C.companyRefs(this.file, forId, (id) => {
      const e = this.entries.get(id);
      return { signedOut: e?.signedOut ?? false, needs: e?.needs ?? 0 };
    });
  }

  get companies(): readonly C.Company[] {
    return this.file.companies;
  }

  get activeId(): string | null {
    return this.file.active;
  }

  private get activeCompany(): C.Company | undefined {
    return this.file.companies.find((c) => c.id === this.file.active);
  }

  switchTo(id: string, url?: string): void {
    const entry = this.entries.get(id);
    if (!entry) throw new Error('No such company.');
    const activeChanged = this.file.active !== id;
    this.find.close('clearSelection', false);
    if (activeChanged) this.file = C.setActive(this.file, id);
    this.win.setBackgroundColor(background(entry.company));
    const bounds = this.contentBounds();
    const shown = this.viewOf(entry);
    const wc = shown.webContents;
    const to = url && url !== wc.getURL() ? url : entry.loaded ? null : (entry.company.lastUrl ?? appUrl(entry.company.url));
    // Trigger the 100ms compositor fade-in right before revealing so the incoming view starts fading on frame 0.
    if (activeChanged && !to && !entry.failed) this.sendToPage(entry, 'app:shown', undefined);
    // Size, raise, and show the incoming view before hiding others so there is never a 1-frame blank flash.
    this.win.contentView.addChildView(shown);
    shown.setBounds(bounds);
    shown.setVisible(true);
    for (const e of this.entries.values()) if (e !== entry) e.view?.setVisible(false);
    this.find.raise();
    entry.shownAt = Date.now();
    if (to) {
      entry.failed = false;
      entry.crashed = false;
      entry.loaded = true;
      void wc.loadURL(to).catch(() => undefined);
    } else if (entry.failed) {
      // it may answer by now: Cannot reach shows until it does
      entry.crashed = false;
      this.retryDelayMs = RETRY_MS;
      this.retry(entry);
    } else {
      // Switching back to a warm company view: wake its SSE stream in case it dropped while hidden.
      this.sendToPage(entry, 'app:wake', false);
    }
    this.unloadExtra();
    if (entry.failed) {
      this.showLocal({ page: 'unreachable', companyId: id });
    } else {
      this.hideLocal();
      this.showWindow();
      wc.focus();
    }
    if (activeChanged) {
      this.persist();
      this.changed();
    }
  }

  /** Loads a company whose page failed again, where it was; nothing while a load is under way. */
  private retry(entry: Entry): void {
    const wc = entry.view?.webContents;
    if (!wc || wc.isDestroyed() || wc.isLoading()) return;
    void wc.loadURL(entry.company.lastUrl ?? appUrl(entry.company.url)).catch(() => undefined);
  }

  private hasRetryableFailure(): boolean {
    for (const e of this.entries.values()) if (e.failed && e.loaded && !e.crashed) return true;
    return false;
  }

  /** Arms the failure retry timer only while at least one company is failing (0 idle wakeups otherwise). */
  private syncRetryTimer(): void {
    if (!this.hasRetryableFailure()) {
      if (this.retryTimer) {
        clearTimeout(this.retryTimer);
        this.retryTimer = null;
      }
      this.retryDelayMs = RETRY_MS;
      return;
    }
    if (this.retryTimer) return;
    this.retryTimer = setTimeout(() => {
      this.retryTimer = null;
      if (this.quitting) return;
      this.retryFailed();
      if (this.hasRetryableFailure()) {
        this.retryDelayMs = Math.min(this.retryDelayMs * 2, MAX_RETRY_MS);
        this.syncRetryTimer();
      }
    }, this.retryDelayMs);
    this.retryTimer.unref?.();
  }

  private retryFailed(): void {
    if (typeof net?.isOnline === 'function' && !net.isOnline()) return;
    for (const e of this.entries.values()) if (e.failed && e.loaded && !e.crashed) this.retry(e);
  }

  /** Past six loaded companies, the one shown longest ago with no call unloads and closes its renderer to free RAM. */
  private unloadExtra(): void {
    const views = [...this.entries.values()].map((e) => ({
      id: e.company.id,
      loaded: e.loaded,
      shownAt: e.shownAt,
      inCall: e.callLive || this.call.belongsTo(e.company.id),
    }));
    let unloaded = false;
    for (const id of viewsToUnload(views, this.file.active)) {
      const e = this.entries.get(id);
      if (!e) continue;
      // Mark unloaded before closing so will-prevent-unload overrides beforeunload and reclaims the renderer process.
      e.loaded = false;
      e.failed = false;
      e.crashed = false;
      e.needs = 0;
      e.crashes = [];
      unloaded = true;
      log('info', `unloaded ${e.company.url} to save memory`);
      if (e.view) {
        const view = e.view;
        e.view = null;
        if (!this.win.isDestroyed()) this.win.contentView.removeChildView(view);
        if (!view.webContents.isDestroyed()) view.webContents.close();
      }
    }
    this.syncRetryTimer();
    if (unloaded) this.changed();
  }

  /**
   * Adds a server (or finds it), its page's session and view, and shows it. `beforeLoad` runs before its first page;
   * `at` is that first page (a local copy's sign-in link), shown in place of the app's.
   */
  async addOrigin(origin: string, beforeLoad?: (company: C.Company) => Promise<void>, show = true, at?: string): Promise<C.Company> {
    // One add per origin at a time: an add that arrives while another prepares its session (a Cloud sign-in copying
    // cookies) waits for it and shows that prepared company, instead of committing an unprepared one first.
    const pending = this.adding.get(origin);
    if (pending) {
      await pending.catch(() => undefined);
      return this.addOrigin(origin, beforeLoad, show, at);
    }
    const existing = C.findByOrigin(this.file, origin);
    if (existing) {
      if (show) this.switchTo(existing.id, at);
      return existing;
    }
    const adding = this.addNew(origin, beforeLoad, show, at).finally(() => this.adding.delete(origin));
    this.adding.set(origin, adding);
    return adding;
  }

  private async addNew(origin: string, beforeLoad: ((company: C.Company) => Promise<void>) | undefined, show: boolean, at?: string): Promise<C.Company> {
    const candidate = C.addCompany(this.file, origin, C.companyId(randomBytes(8).toString('hex'))).company;
    if (beforeLoad) await beforeLoad(candidate);
    const added = C.addCompany(this.file, origin, candidate.id);
    if (!added.existed) {
      this.file = { ...added.file, active: show ? added.file.active : this.file.active };
      // One shown now loads (at its sign-in link when it has one, by switchTo); one added in the background loads only
      // while fewer than MAX_LIVE are, so a sign-in that picks many servers starts no more pages than a launch does.
      this.createEntry(added.company, show ? !at : this.loadedCount() < MAX_LIVE);
      this.persist();
      log('info', `added ${origin}`);
    } else if (beforeLoad) {
      void session.fromPartition(candidate.partition).clearStorageData().catch(() => undefined);
    }
    if (show) this.switchTo(added.company.id, at);
    return added.company;
  }

  /** "Use a server address" on the Add company page; a local copy's sign-in link adds that copy and signs in. */
  async addServer(text: string): Promise<Health> {
    const address = checkAddress(text);
    if (!address.ok) return address;
    const signIn = localSignInUrl(text) ?? undefined;
    const existing = C.findByOrigin(this.file, address.origin);
    if (existing) {
      this.switchTo(existing.id, signIn);
      return { ok: true };
    }
    this.localAbort?.abort();
    const cancel = new AbortController();
    this.localAbort = cancel;
    const gen = this.localGen;
    const health = await checkServer(address.origin, undefined, cancel.signal);
    // The person left the page (another company, Cannot reach, a newer add) or the app is quitting: add nothing.
    if (gen !== this.localGen || cancel.signal.aborted || this.quitting || this.win.isDestroyed()) {
      return { ok: false, error: 'The add was cancelled.' };
    }
    if (this.localAbort === cancel) this.localAbort = null;
    if (!health.ok) return health;
    await this.addOrigin(address.origin, undefined, true, signIn);
    return { ok: true };
  }

  /** The Cloud portal's picks: each new server gets the issuer's cookies before its first page, so it opens signed in. */
  async addPicks(picks: Picks, from: Session): Promise<void> {
    const host = new URL(picks.issuer).hostname;
    const cookies = (await from.cookies.get({})).filter((c) => issuerCookie(c.domain, host));
    const copyCookies = async (partition: string, origin: string): Promise<void> => {
      const target = session.fromPartition(partition);
      for (const k of cookies) {
        await target.cookies
          .set({
            url: `${picks.issuer}${k.path ?? '/'}`,
            name: k.name,
            value: k.value,
            domain: k.hostOnly ? undefined : k.domain,
            path: k.path,
            secure: k.secure,
            httpOnly: k.httpOnly,
            expirationDate: k.expirationDate,
            sameSite: k.sameSite,
          })
          .catch(() => log('warn', `could not copy a sign-in cookie for ${origin}`));
      }
    };
    let first: string | null = null;
    for (const origin of picks.servers) {
      const existing = C.findByOrigin(this.file, origin);
      if (existing) {
        const entry = this.entries.get(existing.id);
        if (entry?.signedOut) {
          await copyCookies(existing.partition, origin);
          if (entry.loaded) this.loadEntry(entry, appUrl(existing.url));
        }
        first ??= existing.id;
        continue;
      }
      const company = await this.addOrigin(origin, (c) => copyCookies(c.partition, origin), false);
      first ??= company.id;
    }
    if (first && this.entries.has(first)) this.switchTo(first);
    else if (picks.servers.length) this.changed();
  }

  async remove(id: string): Promise<void> {
    const entry = this.entries.get(id);
    if (!entry) throw new Error('No such company.');
    const name = entry.company.name || hostOf(entry.company.url);
    const { response } = await dialog.showMessageBox(this.win, {
      type: 'warning',
      message: `Remove ${name} from this app?`,
      detail: 'Its sign-in and what it stored on this computer are deleted. You can add it again later.',
      buttons: ['Remove', 'Cancel'],
      defaultId: 1,
      cancelId: 1,
    });
    if (response !== 0 || this.entries.get(id) !== entry) return;
    // Destroyed, not closed: a close can be held by its page and would outlive the session cleared below.
    if (this.call.belongsTo(id)) this.call.destroy();
    // Mark unloaded before closing so will-prevent-unload overrides beforeunload instead of leaking a zombie renderer.
    entry.loaded = false;
    if (entry.view) {
      this.find.close('clearSelection', false);
      this.win.contentView.removeChildView(entry.view);
      entry.view.webContents.close();
    }
    this.entries.delete(id);
    this.file = C.removeCompany(this.file, id);
    this.persist();
    log('info', `removed ${entry.company.url}`);
    if (this.file.active) this.switchTo(this.file.active);
    else this.showLocal({ page: 'add' });
    this.changed();
    const ses = session.fromPartition(entry.company.partition);
    await Promise.all([
      ses.clearStorageData(),
      ses.clearCache?.() ?? Promise.resolve(),
      ses.clearCodeCaches?.({}) ?? Promise.resolve(),
    ]).catch(() => log('warn', `could not clear the data of ${entry.company.url}`));
  }

  reportSelf(id: string, info: { name: string; email: string; signedOut: boolean }): void {
    const entry = this.entries.get(id);
    if (!entry) return;
    const becameSignedIn = !info.signedOut && (entry.signedOut || !entry.signedInReported);
    const signedOutChanged = entry.signedOut !== info.signedOut;
    entry.signedOut = info.signedOut;
    entry.signedInReported = !info.signedOut;
    const c = entry.company;
    const metaChanged = c.name !== info.name || c.email !== info.email;
    if (metaChanged) {
      this.file = C.reportSelf(this.file, id, info);
      entry.company = this.file.companies.find((x) => x.id === id) ?? c;
      this.persist();
    }
    if (metaChanged || signedOutChanged) this.changed();
    if (becameSignedIn) this.opts.onSignedIn?.();
  }

  /** The page is signing out: its count goes, the small call window closes, and the company shows signed out. */
  signingOut(id: string): void {
    const entry = this.entries.get(id);
    if (!entry) return;
    if (this.call.belongsTo(id)) this.call.destroy();
    entry.needs = 0;
    entry.signedOut = true;
    entry.signedInReported = false;
    entry.callLive = false;
    log('info', `signing out of ${entry.company.url}`);
    this.changed();
  }

  setNeeds(id: string, needs: number): void {
    const entry = this.entries.get(id);
    if (!entry || entry.needs === needs) return;
    entry.needs = needs;
    // The menus show no counts: only the pages and the badge hear of a new one.
    this.changed(false);
  }

  setCallLive(id: string, live: boolean): void {
    const entry = this.entries.get(id);
    if (entry) entry.callLive = live;
  }

  /** A call is live in the small window or in any company's page: "Restart to update" waits for it. */
  get callLive(): boolean {
    return anyCallLive(this.call.live, [...this.entries.values()]);
  }

  setFilesOrigin(id: string, origin: string): void {
    const entry = this.entries.get(id);
    if (entry) entry.filesOrigin = origin;
  }

  /** Which company page is calling: one of the company views, or the call window. */
  callerOf(wc: WebContents): Caller | null {
    for (const e of this.entries.values()) if (e.view?.webContents.id === wc.id) return { company: e.company, kind: 'main' };
    const owner = this.call.ownerOf(wc.id);
    return owner ? { company: owner, kind: 'call' } : null;
  }

  openCall(companyId: string, callId: string): void {
    const company = this.company(companyId);
    if (!company) throw new Error('No such company.');
    this.call.open(company, callId);
  }

  /** A company's page while it shows the company's own origin: never a provider's page it reached, nor none. */
  private ownPage(e: Entry): WebContents | null {
    const wc = e.view?.webContents;
    return wc && !wc.isDestroyed() && onOwnOrigin(wc.getURL(), e.company.url) ? wc : null;
  }

  private sendToPage(e: Entry, channel: string, value: unknown): void {
    this.ownPage(e)?.send(channel, value);
  }

  private notifyCall(companyId: string, state: CallWindowState): void {
    const entry = this.entries.get(companyId);
    if (entry) this.sendToPage(entry, 'call:state', state);
    // a company removed while its call window closed has nothing to go back to
    if (state === 'return' && entry) this.switchTo(companyId);
  }

  /** Pushes the desktop updater's state to every loaded company page on its own origin. */
  broadcastUpdate(state: UpdateState): void {
    for (const e of this.entries.values()) this.sendToPage(e, 'update:state', state);
  }

  /**
   * Tells every page the list changed (each sees itself marked), and updates the badge and, unless `menus` is false,
   * the menus. A list is built only for a page that will receive it: at most the loaded ones.
   */
  changed(menus = true): void {
    for (const [id, e] of this.entries) this.ownPage(e)?.send('companies:changed', this.list(id));
    const badge = badgeFor([...this.entries.values()]);
    if (badge.text !== this.lastBadge && !this.win.isDestroyed()) {
      this.lastBadge = badge.text;
      if (process.platform === 'darwin') app.dock?.setBadge(badge.text);
      else if (process.platform === 'win32') this.win.setOverlayIcon(badge.count ? overlayIcon() : null, badge.count ? `${badge.count} waiting` : '');
      else app.setBadgeCount(badge.count);
    }
    if (menus) this.opts.changed();
  }

  // ------------------------------------------------------------------------------------------------ local pages

  get localState(): LocalState | null {
    return this.local?.view.getVisible() ? this.local.state : null;
  }

  private showingUnreachable(companyId: string): boolean {
    const state = this.localState;
    return state?.page === 'unreachable' && state.companyId === companyId;
  }

  isLocalPage(wc: WebContents, frameUrl: string | null, isTopFrame: boolean): boolean {
    if (!this.local || !this.local.view.getVisible() || wc.id !== this.local.view.webContents.id || !isTopFrame || !frameUrl) return false;
    return frameUrl.split(/[?#]/)[0]!.startsWith(pathToFileURL(LOCAL_DIR).href + '/');
  }

  /** Ends whatever the local page started that has not finished (a server check). */
  private bumpLocal(): void {
    this.localGen++;
    this.localAbort?.abort();
    this.localAbort = null;
  }

  showLocal(state: LocalState, show = true): void {
    if (this.localIdleTimer) {
      clearTimeout(this.localIdleTimer);
      this.localIdleTimer = null;
    }
    this.find.close('clearSelection', false);
    this.bumpLocal();
    if (!this.local) {
      const view = new WebContentsView({
        webPreferences: {
          partition: 'tico-local',
          preload: LOCAL_PRELOAD,
          contextIsolation: true,
          sandbox: true,
          nodeIntegration: false,
          webSecurity: true,
          webviewTag: false,
          navigateOnDragDrop: false,
          additionalArguments: this.preloadArgs(),
        },
      });
      view.setBackgroundColor(background());
      view.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
      view.webContents.on('will-navigate', (e) => e.preventDefault());
      view.webContents.session.setPermissionRequestHandler((_wc, _p, cb) => cb(false));
      this.local = { view, state };
    }
    this.local.state = state;
    const file = state.page === 'add' ? 'add.html' : 'unreachable.html';
    // Adding a view it already holds puts it on top.
    this.win.contentView.addChildView(this.local.view);
    this.local.view.setBounds(this.contentBounds());
    this.local.view.setVisible(true);
    void this.local.view.webContents.loadFile(path.join(LOCAL_DIR, file)).catch(() => undefined);
    if (show) {
      this.showWindow();
      this.local.view.webContents.focus();
    } else if (!this.win.isDestroyed() && this.win.isVisible?.()) {
      this.local.view.webContents.focus();
    }
  }

  /** Hides the local page and unloads it: a hidden Cannot reach page must not reload a company when the network returns. */
  hideLocal(): void {
    this.find.close('clearSelection', false);
    this.bumpLocal();
    const local = this.local;
    if (!local?.state) return;
    local.view.setVisible(false);
    local.state = null;
    this.layout();
    void local.view.webContents.loadURL('about:blank').catch(() => undefined);
    if (this.localIdleTimer) clearTimeout(this.localIdleTimer);
    this.localIdleTimer = setTimeout(() => {
      this.localIdleTimer = null;
      if (!this.local || this.local.state) return;
      const view = this.local.view;
      this.local = null;
      if (!this.win.isDestroyed()) this.win.contentView.removeChildView(view);
      if (!view.webContents.isDestroyed()) view.webContents.close();
    }, LOCAL_IDLE_DISPOSE_MS);
    this.localIdleTimer.unref?.();
  }

  /** What the local page shows: the address to prefill, or which server cannot be reached. */
  localContext(): { page: string; prefill: string; host: string; canCancel: boolean } {
    const state = this.local?.state;
    if (state?.page === 'unreachable') {
      const company = this.company(state.companyId);
      return { page: 'unreachable', prefill: '', host: company ? company.name || hostOf(company.url) : '', canCancel: false };
    }
    const server = state?.page === 'add' ? state.prefill : undefined;
    const prefill = !server ? '' : server.startsWith('https://') ? hostOf(server) : server;
    return { page: 'add', prefill, host: '', canCancel: this.entries.size > 0 };
  }

  retryLocal(): void {
    const state = this.localState;
    if (state?.page !== 'unreachable') return;
    const entry = this.entries.get(state.companyId);
    // only a company still failing and still loaded: never one that came back or was unloaded meanwhile
    if (!entry?.failed || !entry.loaded) return;
    entry.failed = false;
    entry.crashed = false;
    this.hideLocal();
    this.loadEntry(entry, entry.company.lastUrl ?? appUrl(entry.company.url));
  }

  cancelLocal(): void {
    this.bumpLocal();
    if (this.file.active && this.entries.size) this.switchTo(this.file.active);
  }

  // ------------------------------------------------------------------------------------------------ deep links

  openDeepLink(raw: string): void {
    const link = parseDeepLink(
      raw,
      this.file.companies.map((c) => ({ id: c.id, origin: c.url })),
      this.file.active,
    );
    if (!link) return;
    log('info', `deep link: ${link.kind}`);
    if (link.kind === 'open') this.switchTo(link.companyId, link.url);
    else if (link.kind === 'add') this.showLocal({ page: 'add', prefill: link.server });
    else this.showWindow();
  }

  startPortalSignIn(): void {
    this.opts.portalSignIn();
  }
}
