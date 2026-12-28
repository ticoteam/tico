import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { MenuItemConstructorOptions } from 'electron';

const mocks = vi.hoisted(() => {
  let focusedWindow: unknown = null;
  let appMenuTemplate: MenuItemConstructorOptions[] = [];
  const showMessageBox = vi.fn<(win: unknown, opts: Record<string, unknown>) => Promise<{ response: number }>>(async () => ({
    response: 1,
  }));
  return {
    showMessageBox,
    setFocusedWindow(w: unknown) {
      focusedWindow = w;
    },
    getFocusedWindow: () => focusedWindow,
    setAppMenuTemplate(t: MenuItemConstructorOptions[]) {
      appMenuTemplate = t;
    },
    getAppMenuTemplate: () => appMenuTemplate,
  };
});

vi.mock('electron', () => ({
  app: {
    getName: () => 'Tico',
    isPackaged: false,
    dock: { setMenu: vi.fn() },
  },
  BrowserWindow: {
    getFocusedWindow: () => mocks.getFocusedWindow(),
  },
  dialog: {
    showMessageBox: mocks.showMessageBox,
  },
  Menu: {
    buildFromTemplate: vi.fn((template: MenuItemConstructorOptions[]) => ({ template })),
    setApplicationMenu: vi.fn((menu: { template: MenuItemConstructorOptions[] }) => {
      mocks.setAppMenuTemplate(menu.template);
    }),
  },
  shell: { showItemInFolder: vi.fn() },
}));

import { buildMenus } from './menu';
import type { Shell } from './shell';
import type { Updater } from './updater';

function makeWc(zoom = 0) {
  let level = zoom;
  return {
    reload: vi.fn(),
    getZoomLevel: vi.fn(() => level),
    setZoomLevel: vi.fn((n: number) => {
      level = n;
    }),
    toggleDevTools: vi.fn(),
    isDestroyed: () => false,
  };
}

function makeWin(wc?: ReturnType<typeof makeWc>) {
  let fullScreen = false;
  return {
    webContents: wc,
    isDestroyed: () => false,
    isFullScreen: vi.fn(() => fullScreen),
    setFullScreen: vi.fn((flag: boolean) => {
      fullScreen = flag;
    }),
    isMaximized: () => false,
    maximize: vi.fn(),
    unmaximize: vi.fn(),
    minimize: vi.fn(),
    close: vi.fn(),
  };
}

function findMenuItem(menuLabel: string, itemLabel: string): MenuItemConstructorOptions {
  const menu = mocks.getAppMenuTemplate().find((item) => item.label === menuLabel);
  const submenu = (menu?.submenu ?? []) as MenuItemConstructorOptions[];
  const item = submenu.find((i) => i.label === itemLabel);
  if (!item) throw new Error(`${menuLabel} menu item not found: ${itemLabel}`);
  return item;
}

function findViewItem(label: string): MenuItemConstructorOptions {
  return findMenuItem('View', label);
}

describe('View menu target resolution', () => {
  beforeEach(() => {
    mocks.setFocusedWindow(null);
    mocks.setAppMenuTemplate([]);
    mocks.showMessageBox.mockClear();
    mocks.showMessageBox.mockResolvedValue({ response: 1 });
  });

  it('targets a focused BrowserWindow (such as CallWindow) instead of the background company view', () => {
    const companyWc = makeWc(0);
    const callWc = makeWc(1);
    const shellWin = makeWin();
    const callWin = makeWin(callWc);
    mocks.setFocusedWindow(callWin);

    const shell = {
      win: shellWin,
      activeId: 'cacme',
      companies: [{ id: 'cacme', url: 'https://acme.example', name: 'Acme', email: '', partition: 'persist:company-cacme' }],
      contentsOf: vi.fn(() => companyWc),
      visibleContents: vi.fn(() => companyWc),
    } as unknown as Shell;
    const updater = { enabled: false, check: vi.fn() } as unknown as Updater;

    buildMenus(shell, updater);

    const click = (label: string) =>
      (findViewItem(label).click as (i?: unknown, w?: unknown, e?: unknown) => void)?.({}, undefined, {});

    click('Reload');
    expect(callWc.reload).toHaveBeenCalledTimes(1);
    expect(companyWc.reload).not.toHaveBeenCalled();

    click('Zoom in');
    expect(callWc.setZoomLevel).toHaveBeenCalledWith(1.5);
    expect(companyWc.setZoomLevel).not.toHaveBeenCalled();

    click('Zoom out');
    expect(callWc.setZoomLevel).toHaveBeenCalledWith(1);

    click('Actual size');
    expect(callWc.setZoomLevel).toHaveBeenCalledWith(0);

    click('Developer tools');
    expect(callWc.toggleDevTools).toHaveBeenCalledTimes(1);
    expect(companyWc.toggleDevTools).not.toHaveBeenCalled();

    click('Full screen');
    expect(callWin.setFullScreen).toHaveBeenCalledWith(true);
    expect(shellWin.setFullScreen).not.toHaveBeenCalled();
  });

  it('falls back to visible contents (including the local view) and shell.win when no BrowserWindow is focused', () => {
    const companyWc = makeWc(0);
    const localWc = makeWc(0);
    const shellWin = makeWin();
    mocks.setFocusedWindow(null);

    const shell = {
      win: shellWin,
      activeId: 'cacme',
      companies: [{ id: 'cacme', url: 'https://acme.example', name: 'Acme', email: '', partition: 'persist:company-cacme' }],
      contentsOf: vi.fn(() => companyWc),
      visibleContents: vi.fn(() => localWc),
    } as unknown as Shell;
    const updater = { enabled: false, check: vi.fn() } as unknown as Updater;

    buildMenus(shell, updater);

    const click = (label: string) =>
      (findViewItem(label).click as (i?: unknown, w?: unknown, e?: unknown) => void)?.({}, undefined, {});

    click('Reload');
    expect(localWc.reload).toHaveBeenCalledTimes(1);
    expect(companyWc.reload).not.toHaveBeenCalled();

    click('Zoom in');
    expect(localWc.setZoomLevel).toHaveBeenCalledWith(0.5);
    expect(companyWc.setZoomLevel).not.toHaveBeenCalled();

    click('Developer tools');
    expect(localWc.toggleDevTools).toHaveBeenCalledTimes(1);
    expect(companyWc.toggleDevTools).not.toHaveBeenCalled();

    click('Full screen');
    expect(shellWin.setFullScreen).toHaveBeenCalledWith(true);
  });

  it('builds an explicit Edit menu with standard edit roles and Find actions, and never targets the Find Bar for View actions', () => {
    const companyWc = makeWc(0);
    const findWc = makeWc(0);
    const shellWin = makeWin();
    const find = {
      open: vi.fn(),
      step: vi.fn(),
      isFindBarContents: vi.fn((wc: unknown) => wc === findWc),
    };
    const shell = {
      win: shellWin,
      find,
      activeId: 'cacme',
      companies: [{ id: 'cacme', url: 'https://acme.example', name: 'Acme', email: '', partition: 'persist:company-cacme' }],
      contentsOf: vi.fn(() => companyWc),
      visibleContents: vi.fn(() => companyWc),
    } as unknown as Shell;
    const updater = { enabled: false, check: vi.fn() } as unknown as Updater;

    buildMenus(shell, updater);

    const editMenu = mocks.getAppMenuTemplate().find((item) => item.label === 'Edit');
    expect(editMenu).toBeDefined();
    const roles = ((editMenu?.submenu ?? []) as MenuItemConstructorOptions[]).map((i) => i.role).filter(Boolean);
    expect(roles).toEqual(expect.arrayContaining(['undo', 'redo', 'cut', 'copy', 'paste', 'pasteAndMatchStyle', 'delete', 'selectAll']));

    const findItem = findMenuItem('Edit', 'Find…');
    const nextItem = findMenuItem('Edit', 'Find Next');
    const prevItem = findMenuItem('Edit', 'Find Previous');
    expect(findItem.accelerator).toBe('CmdOrCtrl+F');
    expect(nextItem.accelerator).toBe('CmdOrCtrl+G');
    expect(prevItem.accelerator).toBe('Shift+CmdOrCtrl+G');

    const invoke = (item: MenuItemConstructorOptions) =>
      (item.click as (i?: unknown, w?: unknown, e?: unknown) => void)?.({}, undefined, {});

    // Main window focused (no BrowserWindow focused): Find actions route to shell.find.
    mocks.setFocusedWindow(null);
    invoke(findItem);
    invoke(nextItem);
    invoke(prevItem);
    expect(find.open).toHaveBeenCalledTimes(1);
    expect(find.step).toHaveBeenNthCalledWith(1, true);
    expect(find.step).toHaveBeenNthCalledWith(2, false);

    // Separate BrowserWindow focused (e.g., CallWindow): Find actions do not open in background main window.
    const callWin = makeWin(makeWc(0));
    mocks.setFocusedWindow(callWin);
    find.open.mockClear();
    find.step.mockClear();
    invoke(findItem);
    invoke(nextItem);
    expect(find.open).not.toHaveBeenCalled();
    expect(find.step).not.toHaveBeenCalled();

    // Even if a focused window ever reported the Find Bar webContents, Reload/Zoom/DevTools act on the active page.
    mocks.setFocusedWindow(makeWin(findWc));
    invoke(findViewItem('Reload'));
    invoke(findViewItem('Zoom in'));
    invoke(findViewItem('Developer tools'));
    expect(companyWc.reload).toHaveBeenCalledTimes(1);
    expect(companyWc.setZoomLevel).toHaveBeenCalledWith(0.5);
    expect(companyWc.toggleDevTools).toHaveBeenCalledTimes(1);
    expect(findWc.reload).not.toHaveBeenCalled();
    expect(findWc.setZoomLevel).not.toHaveBeenCalled();
    expect(findWc.toggleDevTools).not.toHaveBeenCalled();
  });

  it('shows a Restart to update menu item when an update is ready', () => {
    const companyWc = makeWc(0);
    const shell = {
      win: makeWin(),
      activeId: 'cacme',
      companies: [{ id: 'cacme', url: 'https://acme.example', name: 'Acme', email: '', partition: 'persist:company-cacme' }],
      contentsOf: vi.fn(() => companyWc),
      visibleContents: vi.fn(() => companyWc),
    } as unknown as Shell;
    const restart = vi.fn();
    const updater = { enabled: true, state: { state: 'ready', version: '0.6.468' }, check: vi.fn(), restart } as unknown as Updater;

    buildMenus(shell, updater);

    const rootLabel = process.platform === 'darwin' ? 'Tico' : 'File';
    const restartItem = findMenuItem(rootLabel, 'Restart to update to v0.6.468…');
    (restartItem.click as () => void)();
    expect(restart).toHaveBeenCalledTimes(1);
    expect(findMenuItem(rootLabel, 'Check for updates…')).toBeDefined();
  });
});

describe('App menu update item and manual check feedback', () => {
  beforeEach(() => {
    mocks.setFocusedWindow(null);
    mocks.setAppMenuTemplate([]);
    mocks.showMessageBox.mockClear();
    mocks.showMessageBox.mockResolvedValue({ response: 1 });
  });

  function makeShell() {
    return {
      win: makeWin(),
      showWindow: vi.fn(),
      activeId: 'cacme',
      companies: [{ id: 'cacme', url: 'https://acme.example', name: 'Acme', email: '', partition: 'persist:company-cacme' }],
      contentsOf: vi.fn(() => makeWc()),
      visibleContents: vi.fn(() => makeWc()),
    } as unknown as Shell;
  }

  const appMenuLabel = () => (process.platform === 'darwin' ? 'Tico' : 'File');

  it('prompts to restart on Check for updates when an update is already staged and restarts if confirmed', async () => {
    mocks.showMessageBox.mockResolvedValueOnce({ response: 0 });
    const updater = {
      enabled: true,
      state: { state: 'ready', version: '0.6.467' },
      currentVersion: '0.6.460',
      lastError: null,
      cap: '0.6.467',
      isCallLive: false,
      waitForCheck: vi.fn(async () => {}),
      restart: vi.fn(),
    } as unknown as Updater;

    buildMenus(makeShell(), updater);
    const item = findMenuItem(appMenuLabel(), 'Check for updates…');
    (item.click as () => void)();
    await vi.waitFor(() => expect(mocks.showMessageBox).toHaveBeenCalledTimes(1));
    expect(updater.waitForCheck).toHaveBeenCalledTimes(1);
    expect(mocks.showMessageBox.mock.calls[0]?.[1]).toMatchObject({
      message: 'Tico v0.6.467 is ready to install',
      buttons: ['Restart now', 'Later'],
    });
    expect(updater.restart).toHaveBeenCalledTimes(1);
  });

  it('runs a check and reports up-to-date or error dialogs on manual Check for updates', async () => {
    const updater = {
      enabled: true,
      state: { state: 'none' } as Updater['state'],
      currentVersion: '0.6.467',
      lastError: null as string | null,
      cap: '0.6.467',
      isCallLive: false,
      waitForCheck: vi.fn(async () => {}),
      restart: vi.fn(),
    } as unknown as Updater;

    buildMenus(makeShell(), updater);
    const item = findMenuItem(appMenuLabel(), 'Check for updates…');
    (item.click as () => void)();
    await vi.waitFor(() => expect(mocks.showMessageBox).toHaveBeenCalledTimes(1));
    expect(updater.waitForCheck).toHaveBeenCalledTimes(1);
    expect(mocks.showMessageBox.mock.calls[0]?.[1]).toMatchObject({
      message: "You're up to date",
    });

    // When a check ends in error, the dialog surfaces the error detail.
    mocks.showMessageBox.mockClear();
    (updater as { state: Updater['state']; lastError: string | null }).state = { state: 'error' };
    (updater as { lastError: string | null }).lastError = 'net::ERR_INTERNET_DISCONNECTED';
    (item.click as () => void)();
    await vi.waitFor(() => expect(mocks.showMessageBox).toHaveBeenCalledTimes(1));
    expect(mocks.showMessageBox.mock.calls[0]?.[1]).toMatchObject({
      type: 'warning',
      message: "Couldn't check for updates",
      detail: expect.stringContaining('net::ERR_INTERNET_DISCONNECTED'),
    });
  });

  it('catches restart errors if a live call starts while the Restart now dialog is open and shows the window before prompting', async () => {
    mocks.showMessageBox.mockResolvedValueOnce({ response: 0 }).mockResolvedValueOnce({ response: 0 });
    const shell = makeShell();
    const updater = {
      enabled: true,
      state: { state: 'ready', version: '0.6.467' } as Updater['state'],
      currentVersion: '0.6.460',
      lastError: null,
      cap: '0.6.467',
      isCallLive: false,
      waitForCheck: vi.fn(async () => {}),
      restart: vi.fn(() => {
        (updater as { isCallLive: boolean }).isCallLive = true;
        throw new Error('A call is live. Restart after it ends.');
      }),
    } as unknown as Updater;

    buildMenus(shell, updater);
    const item = findMenuItem(appMenuLabel(), 'Check for updates…');
    (item.click as () => void)();
    await vi.waitFor(() => expect(mocks.showMessageBox).toHaveBeenCalledTimes(2));
    expect((shell as unknown as { showWindow: ReturnType<typeof vi.fn> }).showWindow).toHaveBeenCalled();
    expect(mocks.showMessageBox.mock.calls[1]?.[1]).toMatchObject({
      message: 'Tico v0.6.467 is ready to install',
      buttons: ['OK'],
    });
  });
});
