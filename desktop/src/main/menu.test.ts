import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { MenuItemConstructorOptions } from 'electron';

const mocks = vi.hoisted(() => {
  let focusedWindow: unknown = null;
  let appMenuTemplate: MenuItemConstructorOptions[] = [];
  return {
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
