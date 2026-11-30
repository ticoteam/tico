import { beforeEach, describe, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => {
  const handlers = new Map<string, Array<(...args: unknown[]) => void>>();
  let pending: { resolve: () => void; reject: (e: unknown) => void } | null = null;
  const autoUpdater = {
    autoDownload: false,
    autoInstallOnAppQuit: false,
    logger: {} as unknown,
    on(event: string, fn: (...args: unknown[]) => void) {
      handlers.set(event, [...(handlers.get(event) ?? []), fn]);
      return autoUpdater;
    },
    emit(event: string, ...args: unknown[]) {
      for (const fn of handlers.get(event) ?? []) fn(...args);
    },
    checkForUpdates: vi.fn(
      () =>
        new Promise<void>((resolve, reject) => {
          pending = { resolve, reject };
        }),
    ),
    quitAndInstall: vi.fn(),
  };
  // Electron's own autoUpdater: electron-updater emits 'before-quit-for-update' on it only when the install goes ahead
  // (BaseUpdater.quitAndInstall after a started installer; Squirrel.Mac's native quitAndInstall).
  const nativeHandlers = new Map<string, Array<() => void>>();
  const nativeUpdater = {
    on(event: string, fn: () => void) {
      nativeHandlers.set(event, [...(nativeHandlers.get(event) ?? []), fn]);
      return nativeUpdater;
    },
    emit(event: string) {
      for (const fn of nativeHandlers.get(event) ?? []) fn();
    },
  };
  return {
    autoUpdater,
    nativeUpdater,
    nativeHandlers,
    handlers,
    finishCheck: () => pending?.resolve(),
    failCheck: (e: unknown) => pending?.reject(e),
  };
});

vi.mock('electron-updater', () => ({ autoUpdater: mocks.autoUpdater }));
vi.mock('electron', () => ({ autoUpdater: mocks.nativeUpdater }));

import { Updater } from './updater';

const flush = () => new Promise((r) => setImmediate(r));

beforeEach(() => {
  mocks.handlers.clear();
  mocks.nativeHandlers.clear();
  mocks.autoUpdater.checkForUpdates.mockClear();
  mocks.autoUpdater.quitAndInstall.mockClear();
});

function started(callLive = false, quitting = vi.fn()) {
  const updater = new Updater(true, () => callLive, vi.fn(), quitting);
  updater.start(); // its first check is now in flight
  return updater;
}

describe('the updater', () => {
  it("goes back to 'none' when a later check finds no update after an error", async () => {
    const updater = started();
    mocks.autoUpdater.emit('error', new Error('net::ERR_INTERNET_DISCONNECTED'));
    mocks.failCheck(new Error('net::ERR_INTERNET_DISCONNECTED'));
    await flush();
    expect(updater.state).toEqual({ state: 'error' });

    const next = updater.check();
    mocks.autoUpdater.emit('update-not-available', { version: '0.1.0' });
    mocks.finishCheck();
    await next;
    expect(updater.state).toEqual({ state: 'none' });
  });

  it('never starts a second check while one is in flight', async () => {
    const updater = started();
    expect(mocks.autoUpdater.checkForUpdates).toHaveBeenCalledTimes(1);
    await updater.check();
    expect(mocks.autoUpdater.checkForUpdates).toHaveBeenCalledTimes(1);
    mocks.finishCheck();
    await flush();
    const again = updater.check();
    expect(mocks.autoUpdater.checkForUpdates).toHaveBeenCalledTimes(2);
    mocks.finishCheck();
    await again;
  });

  it('never checks while an update downloads or waits to install', async () => {
    const updater = started();
    mocks.autoUpdater.emit('update-available', { version: '0.2.0' });
    mocks.finishCheck();
    await flush();
    await updater.check();
    expect(mocks.autoUpdater.checkForUpdates).toHaveBeenCalledTimes(1);
    mocks.autoUpdater.emit('update-not-available', { version: '0.2.0' });
    expect(updater.state).toEqual({ state: 'downloading', version: '0.2.0' });
    mocks.autoUpdater.emit('update-downloaded', { version: '0.2.0' });
    mocks.autoUpdater.emit('update-not-available', { version: '0.2.0' });
    expect(updater.state).toEqual({ state: 'ready', version: '0.2.0' });
    await updater.check();
    expect(mocks.autoUpdater.checkForUpdates).toHaveBeenCalledTimes(1);
  });

  it('marks the app quitting only when the install goes ahead, so no page can hold that quit', () => {
    const quitting = vi.fn();
    const updater = started(false, quitting);
    mocks.autoUpdater.emit('update-downloaded', { version: '0.2.0' });
    updater.restart();
    expect(mocks.autoUpdater.quitAndInstall).toHaveBeenCalledTimes(1);
    expect(quitting).not.toHaveBeenCalled();
    mocks.nativeUpdater.emit('before-quit-for-update');
    expect(quitting).toHaveBeenCalledTimes(1);
  });

  it('leaves the app usable when the installer never starts', () => {
    const quitting = vi.fn();
    const updater = started(false, quitting);
    mocks.autoUpdater.emit('update-downloaded', { version: '0.2.0' });
    // electron-updater's install() failed: it resets itself and never quits, so nothing says the app is quitting
    mocks.autoUpdater.quitAndInstall.mockImplementationOnce(() => undefined);
    updater.restart();
    expect(quitting).not.toHaveBeenCalled();
    expect(updater.state).toEqual({ state: 'ready', version: '0.2.0' });
  });
});
