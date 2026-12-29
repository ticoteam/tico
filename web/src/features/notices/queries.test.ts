import { afterEach, describe, expect, it, vi } from 'vitest';
import { RELEASES_URL, downloadHref, signedIn, systemOf } from './queries';

const DMG = 'https://github.com/ticoteam/tico/releases/download/v0.6.150/Tico-0.6.150-arm64.dmg';

describe('The desktop app’s download, for this computer', () => {
  it('goes to the server’s installer, or to the release page without one', () => {
    expect(downloadHref({ available: true, app_kind: 'generic', url: DMG })).toBe(DMG);
    expect(downloadHref(undefined)).toBe(RELEASES_URL);
    expect(downloadHref({ available: false })).toBe(RELEASES_URL);
    expect(downloadHref({ available: true, url: DMG })).toBe(RELEASES_URL);
    expect(downloadHref({ available: true, app_kind: 'generic', url: 'javascript:alert(1)' })).toBe(RELEASES_URL);
  });

  it('picks the system from the platform, and from the user agent only without one', () => {
    const ua = 'Mozilla/5.0';
    expect(systemOf({ platform: 'MacIntel', userAgent: ua })).toBe('mac');
    expect(systemOf({ platform: 'Win32', userAgent: ua })).toBe('windows');
    expect(systemOf({ platform: 'Linux x86_64', userAgent: ua })).toBe('linux');
    expect(systemOf({ platform: '', userAgent: ua, userAgentData: { platform: 'Windows' } })).toBe('windows');
    expect(systemOf({ platform: '', userAgent: 'Mozilla/5.0 (X11; Linux x86_64)' })).toBe('linux');
    expect(systemOf({ platform: '', userAgent: ua })).toBeNull();
  });
});

describe('the sign-in check', () => {
  afterEach(() => vi.unstubAllGlobals());

  it('reads /api/v2/me once: true on an answer, false on 401, null on anything else', async () => {
    const sent: string[] = [];
    let status = 200;
    vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
      sent.push(`${init?.method ?? 'GET'} ${url}`);
      if (status === 0) throw new TypeError('Failed to fetch');
      const body = status === 200 ? { id: 'human:ana' } : { title: 'Sign in', status };
      return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
    });
    await expect(signedIn()).resolves.toBe(true);
    status = 401;
    await expect(signedIn()).resolves.toBe(false);
    status = 503;
    await expect(signedIn()).resolves.toBe(null);
    status = 0;
    await expect(signedIn()).resolves.toBe(null);
    expect(sent).toEqual(Array.from({ length: 4 }, () => 'GET /api/v2/me'));
  });
});
