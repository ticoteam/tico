import { afterEach, describe, expect, it, vi } from 'vitest';
import * as mocks from './__test__/fakes';

vi.mock('electron', async () => (await import('./__test__/fakes.js')).electron);

import type { Session, WebContents } from 'electron';
import { guardNavigation, hardenSession } from './contents';

const ORIGIN = 'https://acme.example';

function guarded() {
  const wc = new mocks.FakeWebContents();
  wc.url = `${ORIGIN}/next/tasks`;
  const guard = guardNavigation(wc as unknown as WebContents, { context: () => ({ origin: ORIGIN, others: [] }), switchTo: vi.fn() });
  const navigate = (url: string) => {
    const e = { url, isMainFrame: true, preventDefault: vi.fn() };
    wc.emit('will-navigate', e);
    return e;
  };
  return { wc, guard, navigate };
}

describe('a sign-in chain that never committed', () => {
  it('ends when the sign-in page fails to load, so a later provider link is not kept in the app', () => {
    const { wc, guard, navigate } = guarded();
    navigate(`${ORIGIN}/auth/login`);
    expect(guard.signingIn()).toBe(true);
    wc.emit('did-fail-load', {}, -3, 'ERR_ABORTED', `${ORIGIN}/auth/login`, true); // replaced by another: still on
    expect(guard.signingIn()).toBe(true);
    wc.emit('did-fail-load', {}, -105, 'ERR_NAME_NOT_RESOLVED', 'https://login.provider.example/', false); // a frame
    expect(guard.signingIn()).toBe(true);
    wc.emit('did-fail-load', {}, -105, 'ERR_NAME_NOT_RESOLVED', `${ORIGIN}/auth/login`, true);
    expect(guard.signingIn()).toBe(false);
    expect(navigate('https://evil.example/phish').preventDefault).toHaveBeenCalled();
  });

  it("ends when the company's own page goes somewhere that is not a sign-in", () => {
    const { guard, navigate } = guarded();
    navigate(`${ORIGIN}/auth/login`);
    expect(guard.signingIn()).toBe(true);
    // the /auth/login navigation was cancelled (the page never left /next/tasks); the person clicks on
    navigate(`${ORIGIN}/next/docs`);
    expect(guard.signingIn()).toBe(false);
  });

  it('stays on through the provider pages the sign-in reaches', () => {
    const { wc, guard, navigate } = guarded();
    navigate(`${ORIGIN}/auth/login`);
    wc.url = 'https://login.provider.example/authorize';
    expect(navigate('https://login.provider.example/mfa').preventDefault).not.toHaveBeenCalled();
    expect(guard.signingIn()).toBe(true);
  });
});

describe('the macOS camera and microphone prompt', () => {
  const platform = process.platform;
  afterEach(() => Object.defineProperty(process, 'platform', { value: platform }));

  it('refuses the permission when the system prompt throws, instead of never answering', async () => {
    Object.defineProperty(process, 'platform', { value: 'darwin' });
    mocks.electron.systemPreferences.askForMediaAccess.mockRejectedValueOnce(new Error('TCC unavailable'));
    const ses = new mocks.FakeSession('persist:acme');
    hardenSession(ses as unknown as Session, ORIGIN, 'TicoDesktop/3');
    const handler = ses.setPermissionRequestHandler.mock.calls[0]![0] as (...a: unknown[]) => void;
    const answered = new Promise<boolean>((resolve) =>
      handler({}, 'media', resolve, { mediaTypes: ['audio'], requestingUrl: `${ORIGIN}/next/call/1`, isMainFrame: true }),
    );
    await expect(answered).resolves.toBe(false);
  });
});

describe('permission check handler', () => {
  it('falls back to requestingOrigin when Electron passes an empty requestingUrl', () => {
    const ses = new mocks.FakeSession('persist:acme');
    hardenSession(ses as unknown as Session, ORIGIN, 'TicoDesktop/3');
    const handler = ses.setPermissionCheckHandler.mock.calls[0]![0] as (
      wc: unknown,
      permission: string,
      requestingOrigin: string,
      details: { requestingUrl?: string; isMainFrame?: boolean; mediaType?: string },
    ) => boolean;

    expect(handler({}, 'notifications', ORIGIN, { requestingUrl: '', isMainFrame: true })).toBe(true);
    expect(handler({}, 'notifications', 'https://evil.example', { requestingUrl: '', isMainFrame: true })).toBe(false);
    expect(handler({}, 'notifications', ORIGIN, { requestingUrl: 'https://evil.example/page', isMainFrame: true })).toBe(false);
  });
});
