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

function findViewItem(label: string): MenuItemConstructorOptions {
  const viewMenu = mocks.getAppMenuTemplate().find((item) => item.label === 'View');
  const submenu = (viewMenu?.submenu ?? []) as MenuItemConstructorOptions[];
  const item = submenu.find((i) => i.label === label);
  if (!item) throw new Error(`View menu item not found: ${label}`);
  return item;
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
});
