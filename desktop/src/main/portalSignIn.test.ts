import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import * as mocks from './__test__/fakes';
import { deferred, type Deferred } from './__test__/fakes';

const log = vi.hoisted(() => vi.fn());
vi.mock('./log', () => ({ log }));
vi.mock('electron', async () => (await import('./__test__/fakes.js')).electron);

import type { BaseWindow, Session } from 'electron';
import { openPortalSignIn } from './portalSignIn';

const PORTAL = 'https://portal.example';
const DONE = `${PORTAL}/desktop/orgs/done?issuer=${encodeURIComponent('https://acme.example/')}&org=${encodeURIComponent('https://acme.example')}`;
const flush = () => new Promise((r) => setImmediate(r));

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
    const warn = log;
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
