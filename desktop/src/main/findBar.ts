// Floating Find-in-Page overlay for the main window: pairs Chromium's native webContents.findInPage() highlighting
// and match counting with a sandboxed WebContentsView pinned top-right below the title bar band.
import * as path from 'node:path';
import { pathToFileURL } from 'node:url';
import { WebContentsView, type BaseWindow, type Event, type Rectangle, type Result, type WebContents } from 'electron';

const LOCAL_DIR = path.join(__dirname, '..', 'local');
const FIND_HTML = path.join(LOCAL_DIR, 'find.html');
const FIND_HTML_URL = pathToFileURL(FIND_HTML).href;
const FIND_PRELOAD = path.join(__dirname, '..', 'findPreload.js');

export const FIND_BAR_WIDTH = 352;
export const FIND_BAR_HEIGHT = 44;
export const FIND_BAR_TOP = 44;
export const FIND_BAR_MARGIN_X = 16;
export const FIND_BAR_MIN_X = 12;
/** Dispose the hidden Find Bar renderer after this long closed so it does not hold ~30 MB RAM permanently. */
const IDLE_DISPOSE_MS = 60_000;

export type FindResult = {
  active: number;
  total: number;
  query: string;
};

export type StopFindAction = 'clearSelection' | 'keepSelection' | 'activateSelection';

export type FindBarHooks = {
  win: BaseWindow;
  preloadArgs(): string[];
  targetContents(): WebContents | null;
};

/** Top-right floating position below the 40px macOS title bar band, clamped cleanly on narrow windows. */
export function findBarBounds(content: { width: number; height: number }): Rectangle {
  const width = Math.max(0, Math.min(FIND_BAR_WIDTH, content.width - FIND_BAR_MIN_X * 2));
  const x = Math.max(FIND_BAR_MIN_X, content.width - width - FIND_BAR_MARGIN_X);
  const y = Math.min(FIND_BAR_TOP, Math.max(0, content.height - FIND_BAR_HEIGHT));
  const height = Math.min(FIND_BAR_HEIGHT, Math.max(0, content.height - y));
  return { x, y, width, height };
}

export class FindBar {
  private view: WebContentsView | null = null;
  private idleTimer: NodeJS.Timeout | null = null;
  private ready = false;
  private openState = false;
  private target: WebContents | null = null;
  private lastTargetId: number | null = null;
  private query = '';
  private lastSearchedQuery = '';
  private hasActiveSearch = false;
  private activeRequestId: number | null = null;
  private lastResult: FindResult = { active: 0, total: 0, query: '' };

  constructor(private readonly hooks: FindBarHooks) {}

  get isOpen(): boolean {
    return this.openState;
  }

  /** Whether `wc` is the Find Bar's own WebContents (never targeted by View -> Reload / Zoom / DevTools). */
  isFindBarContents(wc: WebContents): boolean {
    return this.view !== null && !this.view.webContents.isDestroyed() && this.view.webContents.id === wc.id;
  }

  /** Strict IPC sender check: only the visible Find Bar's top frame loaded from dist/local/find.html. */
  isFindBar(wc: WebContents, frameUrl: string | null, isTopFrame: boolean): boolean {
    if (!this.openState || !this.view || !this.view.getVisible()) return false;
    if (this.view.webContents.isDestroyed() || wc.id !== this.view.webContents.id) return false;
    if (!isTopFrame || !frameUrl) return false;
    return frameUrl.split(/[?#]/)[0] === FIND_HTML_URL;
  }

  /** Opens or focuses the Find Bar against the currently visible page in the main window. */
  open(): void {
    this.clearIdleTimer();
    if (this.hooks.win.isDestroyed()) return;
    const target = this.hooks.targetContents();
    if (!target || target.isDestroyed()) return;

    if (this.openState && this.target === target) {
      const view = this.ensureView();
      this.raiseAndLayout();
      view.webContents.focus();
      this.sendFocus();
      return;
    }

    if (this.target && this.target !== target) {
      this.detachTarget('clearSelection');
    }

    // Never carry a search term across different company pages (strict multi-company isolation).
    if (this.lastTargetId !== null && this.lastTargetId !== target.id) {
      this.query = '';
    }
    this.lastTargetId = target.id;
    this.lastSearchedQuery = '';
    this.hasActiveSearch = false;
    this.activeRequestId = null;
    this.lastResult = { active: 0, total: 0, query: this.query };

    this.attachTarget(target);
    const view = this.ensureView();
    this.openState = true;
    this.raiseAndLayout();
    view.setVisible(true);
    view.webContents.focus();
    this.sendFocus();

    if (this.query.length > 0) {
      this.runFind(this.query, true, true);
    } else {
      this.sendResult({ active: 0, total: 0, query: '' });
    }
  }

  /** Searches the active target page for `query`. Empty query clears highlights without calling findInPage(""). */
  search(query: string): void {
    if (!this.openState || !this.target || this.target.isDestroyed()) return;
    this.query = query;
    if (query.length === 0) {
      this.activeRequestId = null;
      this.hasActiveSearch = false;
      this.lastSearchedQuery = '';
      this.target.stopFindInPage('clearSelection');
      this.sendResult({ active: 0, total: 0, query: '' });
      return;
    }
    if (this.hasActiveSearch && query === this.lastSearchedQuery) return;
    this.runFind(query, true, true);
  }

  /** Moves to the next (`forward: true`) or previous (`forward: false`) match. Opens the bar if closed. */
  step(forward: boolean): void {
    if (!this.openState) {
      this.open();
      return;
    }
    if (!this.target || this.target.isDestroyed() || this.query.length === 0) return;
    const isNewSession = !this.hasActiveSearch || this.query !== this.lastSearchedQuery;
    this.runFind(this.query, forward, isNewSession);
  }

  /** Closes the Find Bar, clears highlights, detaches target listeners, and optionally returns focus to the page. */
  close(stopAction: StopFindAction = 'keepSelection', restoreFocus = true): void {
    if (!this.openState) return;
    const target = this.target;
    this.openState = false;
    this.lastSearchedQuery = '';
    this.hasActiveSearch = false;
    this.activeRequestId = null;
    this.lastResult = { active: 0, total: 0, query: '' };
    this.detachTarget(stopAction);
    if (this.view && !this.view.webContents.isDestroyed()) {
      this.view.setVisible(false);
      this.scheduleIdleDispose();
    }
    if (restoreFocus && target && !target.isDestroyed()) {
      target.focus();
    }
  }

  private clearIdleTimer(): void {
    if (!this.idleTimer) return;
    clearTimeout(this.idleTimer);
    this.idleTimer = null;
  }

  private scheduleIdleDispose(): void {
    this.clearIdleTimer();
    this.idleTimer = setTimeout(() => {
      this.idleTimer = null;
      if (this.openState || !this.view) return;
      const view = this.view;
      this.view = null;
      this.ready = false;
      if (!this.hooks.win.isDestroyed()) this.hooks.win.contentView.removeChildView(view);
      if (!view.webContents.isDestroyed()) view.webContents.close();
    }, IDLE_DISPOSE_MS);
    this.idleTimer.unref?.();
  }

  /** Repositions the Find Bar when the main window resizes. */
  layout(): void {
    if (!this.openState || !this.view || this.hooks.win.isDestroyed()) return;
    this.view.setBounds(findBarBounds(this.hooks.win.getContentBounds()));
  }

  /** Re-adds the Find Bar view so it stays above newly added company views. */
  raise(): void {
    if (!this.openState || !this.view || this.hooks.win.isDestroyed()) return;
    this.hooks.win.contentView.addChildView(this.view);
  }

  private raiseAndLayout(): void {
    if (!this.view || this.hooks.win.isDestroyed()) return;
    this.hooks.win.contentView.addChildView(this.view);
    this.view.setBounds(findBarBounds(this.hooks.win.getContentBounds()));
  }

  /**
   * Starts or advances a find request.
   *
   * Note on Electron's `findNext` option (see `electron.d.ts` `FindInPageOptions.findNext`):
   * in modern Chromium/Electron, `findNext` maps to `blink::mojom::FindOptions::new_session`:
   * - `findNext: true` begins a new text finding session (initial / changed query);
   * - `findNext: false` steps to the next/previous match in the active session (0ms, wraps cleanly).
   */
  private runFind(query: string, forward: boolean, newSession: boolean): void {
    if (!this.target || this.target.isDestroyed()) return;
    this.lastSearchedQuery = query;
    this.hasActiveSearch = true;
    this.activeRequestId = this.target.findInPage(query, { forward, findNext: newSession });
  }

  private ensureView(): WebContentsView {
    if (this.view && !this.view.webContents.isDestroyed()) return this.view;
    this.ready = false;
    const view = new WebContentsView({
      webPreferences: {
        partition: 'tico-find',
        preload: FIND_PRELOAD,
        contextIsolation: true,
        sandbox: true,
        nodeIntegration: false,
        nodeIntegrationInSubFrames: false,
        nodeIntegrationInWorker: false,
        webSecurity: true,
        allowRunningInsecureContent: false,
        webviewTag: false,
        navigateOnDragDrop: false,
        additionalArguments: this.hooks.preloadArgs(),
      },
    });
    view.setBackgroundColor('#00000000');
    view.setBorderRadius?.(10);
    const wc = view.webContents;
    wc.setWindowOpenHandler(() => ({ action: 'deny' }));
    wc.on('will-navigate', (e) => e.preventDefault());
    wc.on('will-redirect', (e) => e.preventDefault());
    wc.on('will-attach-webview', (e) => e.preventDefault());
    wc.session.setPermissionRequestHandler((_wc, _p, cb) => cb(false));
    wc.session.setPermissionCheckHandler(() => false);
    wc.session.setDevicePermissionHandler(() => false);
    wc.on('did-finish-load', () => {
      if (this.view !== view) return;
      this.ready = true;
      if (this.openState) {
        if (!wc.isDestroyed()) wc.focus();
        this.sendFocus();
        this.sendResult(this.lastResult);
      }
    });
    wc.on('render-process-gone', () => {
      if (this.view !== view) return;
      if (!this.hooks.win.isDestroyed()) this.hooks.win.contentView.removeChildView(view);
      this.view = null;
      this.ready = false;
      this.close('clearSelection', false);
    });
    this.hooks.win.contentView.addChildView(view);
    view.setVisible(false);
    this.view = view;
    void wc.loadFile(FIND_HTML).catch(() => undefined);
    return view;
  }

  private sendFocus(): void {
    if (!this.ready || !this.view || this.view.webContents.isDestroyed()) return;
    this.view.webContents.send('find:focus', { query: this.query });
  }

  private sendResult(result: FindResult): void {
    this.lastResult = result;
    if (!this.ready || !this.view || this.view.webContents.isDestroyed()) return;
    this.view.webContents.send('find:result', result);
  }

  private attachTarget(wc: WebContents): void {
    this.target = wc;
    wc.on('found-in-page', this.onFoundInPage);
    wc.on('did-navigate', this.onTargetNavigate);
    wc.on('render-process-gone', this.onTargetGone);
    wc.on('destroyed', this.onTargetDestroyed);
  }

  private detachTarget(stopAction: StopFindAction): void {
    const wc = this.target;
    this.target = null;
    if (!wc) return;
    wc.off('found-in-page', this.onFoundInPage);
    wc.off('did-navigate', this.onTargetNavigate);
    wc.off('render-process-gone', this.onTargetGone);
    wc.off('destroyed', this.onTargetDestroyed);
    if (!wc.isDestroyed()) {
      wc.stopFindInPage(stopAction);
    }
  }

  private readonly onFoundInPage = (_event: Event, result: Result): void => {
    if (!this.openState || this.activeRequestId === null) return;
    if (result.requestId !== this.activeRequestId) return;
    if (!result.finalUpdate && result.matches === 0) return;
    this.sendResult({
      active: result.activeMatchOrdinal,
      total: result.matches,
      query: this.query,
    });
  };

  private readonly onTargetNavigate = (): void => {
    this.close('clearSelection', false);
  };

  private readonly onTargetGone = (): void => {
    this.close('clearSelection', false);
  };

  private readonly onTargetDestroyed = (): void => {
    this.close('clearSelection', false);
  };
}
