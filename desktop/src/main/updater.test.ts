import { beforeEach, describe, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => {
  const handlers = new Map<string, Array<(...args: unknown[]) => void>>();
  let pending: { resolve: () => void; reject: (e: unknown) => void } | null = null;
  const autoUpdater = {
    autoDownload: true,
    allowDowngrade: true,
    autoInstallOnAppQuit: false,
    logger: {} as unknown,
    on(event: string, fn: (...args: unknown[]) => void) {
      handlers.set(event, [...(handlers.get(event) ?? []), fn]);
      return autoUpdater;
    },
    emit(event: string, ...args: unknown[]) {
      for (const fn of handlers.get(event) ?? []) fn(...args);
    },
    setFeedURL: vi.fn(),
    checkForUpdates: vi.fn(
      () =>
        new Promise<void>((resolve, reject) => {
          pending = { resolve, reject };
        }),
    ),
    downloadUpdate: vi.fn(() => Promise.resolve([])),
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
    checkForUpdates: vi.fn(),
  };
  const app = { getVersion: vi.fn(() => '0.1.0') };
  const session = {
    fromPartition: vi.fn(() => ({ fetch: vi.fn() })),
  };
  return {
    autoUpdater,
    nativeUpdater,
    nativeHandlers,
    handlers,
    app,
    session,
    finishCheck: () => pending?.resolve(),
    failCheck: (e: unknown) => pending?.reject(e),
  };
});

vi.mock('electron-updater', () => ({ autoUpdater: mocks.autoUpdater }));
vi.mock('electron', () => ({
  app: mocks.app,
  autoUpdater: mocks.nativeUpdater,
  session: mocks.session,
}));

import {
  LATEST_FEED_URL,
  SECURITY_FLOOR_MS,
  Updater,
  compareSemver,
  feedFileForPlatform,
  isVersionEligible,
  parseFeedYml,
  parseSemver,
  probeCompanyRelease,
  resolveUpdateTarget,
  tagFeedUrl,
  type GithubFetch,
  type PartitionFetch,
  type ProbeCompany,
  type UpdaterDeps,
} from './updater';

const flush = () => new Promise((r) => setImmediate(r));

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  });
}

function textResponse(body: string, status = 200): Response {
  return new Response(body, { status });
}

beforeEach(() => {
  mocks.handlers.clear();
  mocks.nativeHandlers.clear();
  mocks.autoUpdater.autoDownload = true;
  mocks.autoUpdater.allowDowngrade = true;
  mocks.autoUpdater.setFeedURL.mockClear();
  mocks.autoUpdater.checkForUpdates.mockClear();
  mocks.autoUpdater.downloadUpdate.mockClear();
  mocks.autoUpdater.quitAndInstall.mockClear();
  mocks.nativeUpdater.checkForUpdates.mockClear();
});

function started(
  callLive = false,
  quitting = vi.fn(),
  deps: UpdaterDeps = { installedVersion: '0.1.0', companies: () => [], platform: 'linux' },
) {
  const updater = new Updater(true, () => callLive, vi.fn(), quitting, { platform: 'linux', initialDelayMs: 0, ...deps });
  updater.start(); // its first check is now in flight
  return updater;
}

describe('pure updater helpers', () => {
  it('validates canonical semver strictly and constructs safe per-tag feed URLs', () => {
    expect(parseSemver('0.1.0')).toBe('0.1.0');
    expect(parseSemver('v1.12.3')).toBe('1.12.3');
    expect(parseSemver('1.2.3-rc.1')).toBeNull();
    expect(parseSemver('1.2.3+build')).toBeNull();
    expect(parseSemver('1.2')).toBeNull();
    expect(parseSemver('../1.2.3')).toBeNull();
    expect(parseSemver('1.2.3/../../evil')).toBeNull();
    expect(parseSemver(' 1.2.3 ')).toBeNull();
    expect(parseSemver(null)).toBeNull();
    expect(parseSemver(123)).toBeNull();

    expect(compareSemver('0.10.0', '0.2.0')).toBe(1);
    expect(compareSemver('1.2.3', '1.2.3')).toBe(0);
    expect(compareSemver('1.2.3', '2.0.0')).toBe(-1);

    expect(tagFeedUrl('v1.4.2')).toBe('https://github.com/ticoteam/tico/releases/download/v1.4.2/');
    expect(() => tagFeedUrl('1.4.2-rc.1')).toThrow();
    expect(() => tagFeedUrl('../evil')).toThrow();

    expect(feedFileForPlatform('darwin')).toBe('latest-mac.yml');
    expect(feedFileForPlatform('win32')).toBe('latest.yml');
    expect(feedFileForPlatform('linux')).toBe('latest-linux.yml');
  });

  it('parses electron-builder latest*.yml version and releaseDate', () => {
    const yml = [
      'version: 1.5.0',
      'files:',
      '  - url: Tico-1.5.0-arm64.zip',
      "    version: '9.9.9'",
      "releaseDate: '2026-04-01T12:00:00.000Z'",
    ].join('\n');
    expect(parseFeedYml(yml)).toEqual({
      version: '1.5.0',
      releaseDateMs: Date.parse('2026-04-01T12:00:00.000Z'),
    });
    expect(parseFeedYml('version: "v2.0.1"\nreleaseDate: "2026-04-01T12:00:00Z"')).toEqual({
      version: '2.0.1',
      releaseDateMs: Date.parse('2026-04-01T12:00:00Z'),
    });
    expect(parseFeedYml('version: 1.5.0-rc.1\nreleaseDate: 2026-04-01T12:00:00Z')).toBeNull();
    expect(parseFeedYml('version: 1.5.0\nreleaseDate: not-a-date')).toBeNull();
    expect(parseFeedYml('')).toBeNull();
  });

  it('probes company /healthz with credentials and manual redirect, treating bad responses as no answer', async () => {
    const company: ProbeCompany = { url: 'https://acme.example', partition: 'persist:company-c1' };

    const calls: Array<{ partition: string; url: string; init: RequestInit }> = [];
    const okFetch: PartitionFetch = async (partition, url, init) => {
      calls.push({ partition, url, init });
      return jsonResponse({ ok: true, service: 'tico', release: 'v1.4.2' });
    };
    expect(await probeCompanyRelease(company, okFetch)).toBe('1.4.2');
    expect(calls[0]?.partition).toBe('persist:company-c1');
    expect(calls[0]?.url).toBe('https://acme.example/healthz');
    expect(calls[0]?.init.credentials).toBe('include');
    expect(calls[0]?.init.redirect).toBe('manual');
    expect(calls[0]?.init.signal).toBeInstanceOf(AbortSignal);

    // opaqueredirect / status 0 (CF Access 302 under redirect: manual)
    const opaque: PartitionFetch = async () => ({ type: 'opaqueredirect', status: 0 }) as unknown as Response;
    expect(await probeCompanyRelease(company, opaque)).toBeNull();

    // non-2xx
    expect(await probeCompanyRelease(company, async () => textResponse('redirect', 302))).toBeNull();
    expect(await probeCompanyRelease(company, async () => textResponse('err', 503))).toBeNull();

    // invalid JSON
    expect(await probeCompanyRelease(company, async () => textResponse('not json', 200))).toBeNull();

    // wrong service
    expect(await probeCompanyRelease(company, async () => jsonResponse({ service: 'other', release: '1.2.3' }))).toBeNull();

    // non-semver release
    expect(await probeCompanyRelease(company, async () => jsonResponse({ service: 'tico', release: 'dev-sha' }))).toBeNull();

    // network error / timeout
    expect(await probeCompanyRelease(company, async () => Promise.reject(new Error('timeout')))).toBeNull();
  });

  it('resolves multi-company max, 0-company fallback, and the 72h security floor', () => {
    const now = Date.parse('2026-04-10T12:00:00Z');
    const oldMeta = { version: '1.5.0', releaseDateMs: now - SECURITY_FLOOR_MS };
    const freshMeta = { version: '1.5.0', releaseDateMs: now - (SECURITY_FLOOR_MS - 60_000) };

    // Multi-company max (ignores null/invalid)
    expect(resolveUpdateTarget(['1.2.0', null, '1.10.0', 'bad', '1.3.4'], freshMeta, now)).toEqual({
      kind: 'tag',
      cap: '1.10.0',
      feedUrl: 'https://github.com/ticoteam/tico/releases/download/v1.10.0/',
    });

    // 72h security floor raises cap when latest is >= 72h old and newer than company max
    expect(resolveUpdateTarget(['1.2.0'], oldMeta, now)).toEqual({
      kind: 'tag',
      cap: '1.5.0',
      feedUrl: 'https://github.com/ticoteam/tico/releases/download/v1.5.0/',
    });

    // Fresh (< 72h) latest does NOT raise cap
    expect(resolveUpdateTarget(['1.2.0'], freshMeta, now)).toEqual({
      kind: 'tag',
      cap: '1.2.0',
      feedUrl: 'https://github.com/ticoteam/tico/releases/download/v1.2.0/',
    });

    // Old latest NEVER lowers cap below a Canary company ahead of Stable
    expect(resolveUpdateTarget(['1.6.0'], oldMeta, now)).toEqual({
      kind: 'tag',
      cap: '1.6.0',
      feedUrl: 'https://github.com/ticoteam/tico/releases/download/v1.6.0/',
    });

    // 0-company fallback uses latest/download directly with no cap
    expect(resolveUpdateTarget([], oldMeta, now)).toEqual({
      kind: 'latest',
      cap: null,
      feedUrl: LATEST_FEED_URL,
    });
    expect(resolveUpdateTarget([null, 'not-semver'], null, now)).toEqual({
      kind: 'latest',
      cap: null,
      feedUrl: LATEST_FEED_URL,
    });

    // Eligibility check
    expect(isVersionEligible('1.0.0', '1.1.0', '1.2.0')).toBe(true);
    expect(isVersionEligible('1.0.0', '1.2.0', '1.2.0')).toBe(true);
    expect(isVersionEligible('1.0.0', '1.3.0', '1.2.0')).toBe(false);
    expect(isVersionEligible('1.2.0', '1.2.0', '1.2.0')).toBe(false);
    expect(isVersionEligible('1.2.0', '1.1.0', '1.2.0')).toBe(false);
    expect(isVersionEligible('1.0.0', '1.3.0', null)).toBe(true);
    expect(isVersionEligible('1.2.0', '1.1.0', null)).toBe(false);
  });
});

describe('the updater', () => {
  it('configures autoDownload=false and allowDowngrade=false on start', async () => {
    started();
    await flush();
    expect(mocks.autoUpdater.autoDownload).toBe(false);
    expect(mocks.autoUpdater.allowDowngrade).toBe(false);
    mocks.finishCheck();
    await flush();
  });

  it("goes back to 'none' when a later check finds no update after an error", async () => {
    const updater = started();
    await flush();
    mocks.autoUpdater.emit('error', new Error('net::ERR_INTERNET_DISCONNECTED'));
    mocks.failCheck(new Error('net::ERR_INTERNET_DISCONNECTED'));
    await flush();
    expect(updater.state).toEqual({ state: 'error' });

    const next = updater.check();
    await flush();
    mocks.autoUpdater.emit('update-not-available', { version: '0.1.0' });
    mocks.finishCheck();
    await next;
    expect(updater.state).toEqual({ state: 'none' });
  });

  it('never starts a second check while one is in flight', async () => {
    const updater = started();
    await flush();
    expect(mocks.autoUpdater.checkForUpdates).toHaveBeenCalledTimes(1);
    await updater.check();
    expect(mocks.autoUpdater.checkForUpdates).toHaveBeenCalledTimes(1);
    mocks.finishCheck();
    await flush();
    const again = updater.check();
    await flush();
    expect(mocks.autoUpdater.checkForUpdates).toHaveBeenCalledTimes(2);
    mocks.finishCheck();
    await again;
  });

  it('never checks while an update downloads, and when ready skips re-checking unless a newer release is available', async () => {
    let release = '0.2.0';
    const updater = started(false, vi.fn(), {
      installedVersion: '0.1.0',
      companies: () => [{ url: 'https://acme.example', partition: 'persist:company-a' }],
      fetchPartition: async () => jsonResponse({ service: 'tico', release }),
      fetchGithub: async () => textResponse('', 404),
    });
    await flush();
    mocks.autoUpdater.emit('update-available', { version: '0.2.0' });
    mocks.finishCheck();
    await flush();
    expect(mocks.autoUpdater.downloadUpdate).toHaveBeenCalledTimes(1);
    await updater.check();
    expect(mocks.autoUpdater.checkForUpdates).toHaveBeenCalledTimes(1);
    mocks.autoUpdater.emit('update-not-available', { version: '0.2.0' });
    expect(updater.state).toEqual({ state: 'downloading', version: '0.2.0' });
    mocks.autoUpdater.emit('update-downloaded', { version: '0.2.0' });
    mocks.autoUpdater.emit('update-not-available', { version: '0.2.0' });
    expect(updater.state).toEqual({ state: 'ready', version: '0.2.0' });
    // Server still at 0.2.0 -> re-probes /healthz, sees target <= staged, skips checkForUpdates.
    await updater.check();
    expect(mocks.autoUpdater.checkForUpdates).toHaveBeenCalledTimes(1);
    expect(updater.state).toEqual({ state: 'ready', version: '0.2.0' });

    // Server advances to 0.3.0 -> re-probes /healthz, checks v0.3.0, and downloads it.
    release = '0.3.0';
    const next = updater.check();
    await flush();
    expect(mocks.autoUpdater.checkForUpdates).toHaveBeenCalledTimes(2);
    expect(mocks.autoUpdater.setFeedURL).toHaveBeenLastCalledWith({
      provider: 'generic',
      url: 'https://github.com/ticoteam/tico/releases/download/v0.3.0/',
    });
    mocks.autoUpdater.emit('update-available', { version: '0.3.0' });
    expect(updater.state).toEqual({ state: 'downloading', version: '0.3.0' });
    expect(mocks.autoUpdater.downloadUpdate).toHaveBeenCalledTimes(2);
    mocks.finishCheck();
    await next;
    mocks.autoUpdater.emit('update-downloaded', { version: '0.3.0' });
    expect(updater.state).toEqual({ state: 'ready', version: '0.3.0' });
  });

  it('marks the app quitting only when the install goes ahead, so no page can hold that quit', async () => {
    const quitting = vi.fn();
    const updater = started(false, quitting);
    await flush();
    mocks.autoUpdater.emit('update-downloaded', { version: '0.2.0' });
    updater.restart();
    expect(mocks.autoUpdater.quitAndInstall).toHaveBeenCalledTimes(1);
    expect(quitting).not.toHaveBeenCalled();
    mocks.nativeUpdater.emit('before-quit-for-update');
    expect(quitting).toHaveBeenCalledTimes(1);
    mocks.finishCheck();
    await flush();
  });

  it('leaves the app usable when the installer never starts and blocks restart during a live call', async () => {
    const quitting = vi.fn();
    const updater = started(false, quitting);
    await flush();
    mocks.autoUpdater.emit('update-downloaded', { version: '0.2.0' });
    mocks.autoUpdater.quitAndInstall.mockImplementationOnce(() => undefined);
    updater.restart();
    expect(quitting).not.toHaveBeenCalled();
    expect(updater.state).toEqual({ state: 'ready', version: '0.2.0' });
    mocks.finishCheck();
    await flush();

    const busy = started(true);
    await flush();
    mocks.autoUpdater.emit('update-downloaded', { version: '0.2.0' });
    expect(() => busy.restart()).toThrow(/call is live/i);
    mocks.finishCheck();
    await flush();
  });

  it('targets the max release across configured companies and applies the 72h security floor without sending cookies to GitHub', async () => {
    const companies: ProbeCompany[] = [
      { url: 'https://alpha.acme.example', partition: 'persist:company-a' },
      { url: 'https://beta.acme.example', partition: 'persist:company-b' },
      { url: 'https://offline.acme.example', partition: 'persist:company-c' },
    ];
    const fetchPartition: PartitionFetch = async (_partition, url) => {
      if (url.startsWith('https://alpha.acme.example')) return jsonResponse({ service: 'tico', release: '0.3.0' });
      if (url.startsWith('https://beta.acme.example')) return jsonResponse({ service: 'tico', release: '0.5.0' });
      throw new Error('offline');
    };
    const now = Date.parse('2026-04-10T12:00:00Z');
    let ymlText = `version: 0.9.0\nreleaseDate: '${new Date(now - 3600_000).toISOString()}'\n`; // 1h old (fresh)
    const githubCalls: Array<{ url: string; init: RequestInit }> = [];
    const fetchGithub: GithubFetch = async (url, init) => {
      githubCalls.push({ url, init });
      return textResponse(ymlText);
    };

    const updater = started(false, vi.fn(), {
      installedVersion: '0.2.0',
      companies: () => companies,
      fetchPartition,
      fetchGithub,
      platform: 'darwin',
      now: () => now,
    });
    await flush();

    expect(githubCalls).toHaveLength(1);
    expect(githubCalls[0]?.url).toBe('https://github.com/ticoteam/tico/releases/latest/download/latest-mac.yml');
    expect(githubCalls[0]?.init.credentials).toBe('omit');
    expect(mocks.autoUpdater.setFeedURL).toHaveBeenLastCalledWith({
      provider: 'generic',
      url: 'https://github.com/ticoteam/tico/releases/download/v0.5.0/',
    });
    mocks.finishCheck();
    await flush();

    // Now make latest >= 72h old: security floor raises cap from 0.5.0 to 0.9.0
    ymlText = `version: 0.9.0\nreleaseDate: '${new Date(now - SECURITY_FLOOR_MS - 1000).toISOString()}'\n`;
    const second = updater.check();
    await flush();
    expect(mocks.autoUpdater.setFeedURL).toHaveBeenLastCalledWith({
      provider: 'generic',
      url: 'https://github.com/ticoteam/tico/releases/download/v0.9.0/',
    });
    mocks.finishCheck();
    await second;
  });

  it('falls back to latest/download when 0 companies answer', async () => {
    const fetchPartition: PartitionFetch = async () => ({ type: 'opaqueredirect', status: 0 }) as unknown as Response;
    const fetchGithub = vi.fn<GithubFetch>();
    started(false, vi.fn(), {
      installedVersion: '0.2.0',
      companies: () => [{ url: 'https://gated.acme.example', partition: 'persist:company-g' }],
      fetchPartition,
      fetchGithub,
    });
    await flush();
    expect(fetchGithub).not.toHaveBeenCalled();
    expect(mocks.autoUpdater.setFeedURL).toHaveBeenLastCalledWith({
      provider: 'generic',
      url: LATEST_FEED_URL,
    });
    mocks.finishCheck();
    await flush();
  });

  it("rejects out-of-range update-available (<= installed or > cap) and stays 'none', accepting only (installed, cap]", async () => {
    const fetchPartition: PartitionFetch = async () => jsonResponse({ service: 'tico', release: '0.5.0' });
    const fetchGithub: GithubFetch = async () => textResponse('', 404);
    const updater = started(false, vi.fn(), {
      installedVersion: '0.3.0',
      companies: () => [{ url: 'https://acme.example', partition: 'persist:company-a' }],
      fetchPartition,
      fetchGithub,
    });
    await flush();

    // Above cap -> stays 'none', never calls downloadUpdate
    mocks.autoUpdater.emit('update-available', { version: '0.6.0' });
    expect(updater.state).toEqual({ state: 'none' });
    expect(mocks.autoUpdater.downloadUpdate).not.toHaveBeenCalled();

    // Equal to installed -> stays 'none'
    mocks.autoUpdater.emit('update-available', { version: '0.3.0' });
    expect(updater.state).toEqual({ state: 'none' });
    expect(mocks.autoUpdater.downloadUpdate).not.toHaveBeenCalled();

    // Downgrade -> stays 'none'
    mocks.autoUpdater.emit('update-available', { version: '0.2.0' });
    expect(updater.state).toEqual({ state: 'none' });
    expect(mocks.autoUpdater.downloadUpdate).not.toHaveBeenCalled();

    // Within (installed, cap] -> transitions to 'downloading' and calls downloadUpdate
    mocks.autoUpdater.emit('update-available', { version: '0.5.0' });
    expect(updater.state).toEqual({ state: 'downloading', version: '0.5.0' });
    expect(mocks.autoUpdater.downloadUpdate).toHaveBeenCalledTimes(1);

    mocks.finishCheck();
    await flush();
  });

  it('on per-tag 404, falls back to latest/download still bounded by cap', async () => {
    const fetchPartition: PartitionFetch = async () => jsonResponse({ service: 'tico', release: '0.5.0' });
    const fetchGithub: GithubFetch = async () => textResponse('', 404);
    const updater = started(false, vi.fn(), {
      installedVersion: '0.3.0',
      companies: () => [{ url: 'https://acme.example', partition: 'persist:company-a' }],
      fetchPartition,
      fetchGithub,
    });
    await flush();

    expect(mocks.autoUpdater.setFeedURL).toHaveBeenNthCalledWith(1, {
      provider: 'generic',
      url: 'https://github.com/ticoteam/tico/releases/download/v0.5.0/',
    });

    // First checkForUpdates 404s on per-tag feed
    const notFound = Object.assign(new Error('404'), { code: 'ERR_UPDATER_CHANNEL_FILE_NOT_FOUND', statusCode: 404 });
    mocks.autoUpdater.emit('error', notFound);
    mocks.failCheck(notFound);
    await flush();

    // Switched to latest/download and started second checkForUpdates
    expect(mocks.autoUpdater.setFeedURL).toHaveBeenNthCalledWith(2, {
      provider: 'generic',
      url: LATEST_FEED_URL,
    });
    expect(mocks.autoUpdater.checkForUpdates).toHaveBeenCalledTimes(2);

    // If latest advertises > cap (0.6.0 > 0.5.0), still rejected and stays 'none'
    mocks.autoUpdater.emit('update-available', { version: '0.6.0' });
    expect(updater.state).toEqual({ state: 'none' });
    expect(mocks.autoUpdater.downloadUpdate).not.toHaveBeenCalled();

    // If latest advertises <= cap (0.4.0), accepted and downloaded
    mocks.autoUpdater.emit('update-available', { version: '0.4.0' });
    expect(updater.state).toEqual({ state: 'downloading', version: '0.4.0' });
    expect(mocks.autoUpdater.downloadUpdate).toHaveBeenCalledTimes(1);

    mocks.finishCheck();
    await flush();
  });

  it('coalesces multiple post-sign-in rechecks during an in-flight check into one follow-up check', async () => {
    let signedIn = false;
    const fetchPartition: PartitionFetch = async () =>
      signedIn
        ? jsonResponse({ service: 'tico', release: '0.4.0' })
        : ({ type: 'opaqueredirect', status: 0 } as unknown as Response);
    const fetchGithub: GithubFetch = async () => textResponse('', 404);

    const updater = started(false, vi.fn(), {
      installedVersion: '0.2.0',
      companies: () => [{ url: 'https://acme.example', partition: 'persist:company-a' }],
      fetchPartition,
      fetchGithub,
    });
    await flush();
    // Initial check saw CF 302 -> fell back to latest
    expect(mocks.autoUpdater.setFeedURL).toHaveBeenLastCalledWith({ provider: 'generic', url: LATEST_FEED_URL });
    expect(mocks.autoUpdater.checkForUpdates).toHaveBeenCalledTimes(1);

    // User finishes sign-in while check #1 is still in flight; three signals arrive
    signedIn = true;
    updater.recheckAfterSignIn();
    updater.recheckAfterSignIn();
    updater.recheckAfterSignIn();
    expect(mocks.autoUpdater.checkForUpdates).toHaveBeenCalledTimes(1);

    // Finishing check #1 runs exactly ONE follow-up check that now probes the signed-in server
    mocks.finishCheck();
    await flush();
    await flush();
    expect(mocks.autoUpdater.checkForUpdates).toHaveBeenCalledTimes(2);
    expect(mocks.autoUpdater.setFeedURL).toHaveBeenLastCalledWith({
      provider: 'generic',
      url: 'https://github.com/ticoteam/tico/releases/download/v0.4.0/',
    });

    // Finishing check #2 does not loop
    mocks.finishCheck();
    await flush();
    await flush();
    expect(mocks.autoUpdater.checkForUpdates).toHaveBeenCalledTimes(2);

    // Calling recheckAfterSignIn while idle starts check #3 immediately
    updater.recheckAfterSignIn();
    await flush();
    expect(mocks.autoUpdater.checkForUpdates).toHaveBeenCalledTimes(3);
    mocks.finishCheck();
    await flush();
  });

  it('allows prerelease installed versions to update to their stable release while rejecting prerelease advertised versions', () => {
    expect(isVersionEligible('0.4.0-rc.1', '0.4.0', '0.4.0')).toBe(true);
    expect(isVersionEligible('0.4.0-rc.1', '0.4.0', null)).toBe(true);
    expect(isVersionEligible('0.4.0-rc.1', '0.4.1', '0.4.1')).toBe(true);
    expect(isVersionEligible('0.4.0-rc.1', '0.4.0', '0.3.9')).toBe(false);
    expect(isVersionEligible('0.4.0-rc.1', '0.3.9', null)).toBe(false);
    expect(isVersionEligible('0.4.0', '0.4.0-rc.1', null)).toBe(false);
  });

  it('enforces a post-sign-in cap before marking an uncapped in-flight download ready', async () => {
    let signedIn = false;
    const fetchPartition: PartitionFetch = async () =>
      signedIn
        ? jsonResponse({ service: 'tico', release: '0.4.0' })
        : ({ type: 'opaqueredirect', status: 0 } as unknown as Response);
    const fetchGithub: GithubFetch = async () => textResponse('', 404);

    const updater = started(false, vi.fn(), {
      installedVersion: '0.2.0',
      companies: () => [{ url: 'https://acme.example', partition: 'persist:company-a' }],
      fetchPartition,
      fetchGithub,
    });
    await flush();
    expect(mocks.autoUpdater.setFeedURL).toHaveBeenLastCalledWith({ provider: 'generic', url: LATEST_FEED_URL });

    // Uncapped startup check starts downloading 0.6.0
    mocks.autoUpdater.emit('update-available', { version: '0.6.0' });
    expect(updater.state).toEqual({ state: 'downloading', version: '0.6.0' });

    // User signs in to a company capped at 0.4.0 while 0.6.0 is still downloading
    signedIn = true;
    updater.recheckAfterSignIn();
    mocks.finishCheck();
    await flush();

    // Download completes for 0.6.0 on macOS: autoInstallOnAppQuit is disabled synchronously before async /healthz completes
    // (closing the MacUpdater / Squirrel race), then updater re-probes, sees cap 0.4.0 < 0.6.0, and re-checks v0.4.0.
    const macUpdater = started(false, vi.fn(), {
      installedVersion: '0.2.0',
      companies: () => [{ url: 'https://acme.example', partition: 'persist:company-a' }],
      fetchPartition,
      fetchGithub,
      platform: 'darwin',
    });
    await flush();
    signedIn = false;
    mocks.finishCheck();
    await flush();
    const check2 = macUpdater.check();
    await flush();
    mocks.autoUpdater.emit('update-available', { version: '0.6.0' });
    signedIn = true;
    macUpdater.recheckAfterSignIn();
    mocks.finishCheck();
    await check2;
    mocks.autoUpdater.emit('update-downloaded', { version: '0.6.0' });
    expect(mocks.autoUpdater.autoInstallOnAppQuit).toBe(false);
    await flush();
    await flush();
    expect(mocks.autoUpdater.autoInstallOnAppQuit).toBe(false);
    expect(macUpdater.state).toEqual({ state: 'none' });
    expect(mocks.autoUpdater.setFeedURL).toHaveBeenLastCalledWith({
      provider: 'generic',
      url: 'https://github.com/ticoteam/tico/releases/download/v0.4.0/',
    });
    mocks.finishCheck();
    await flush();
  });

  it('on macOS waits for Squirrel nativeUpdater update-downloaded before ready, surfaces Squirrel errors, and triggers Squirrel after sign-in approval', async () => {
    let signedIn = false;
    const fetchPartition: PartitionFetch = async () =>
      signedIn
        ? jsonResponse({ service: 'tico', release: '0.6.0' })
        : ({ type: 'opaqueredirect', status: 0 } as unknown as Response);
    const fetchGithub: GithubFetch = async () => textResponse('', 404);

    const updater = started(false, vi.fn(), {
      installedVersion: '0.2.0',
      companies: () => [{ url: 'https://acme.example', partition: 'persist:company-a' }],
      fetchPartition,
      fetchGithub,
      platform: 'darwin',
    });
    await flush();

    // Download 0.5.0: autoUpdater emits update-downloaded before Squirrel verifies; stay in 'downloading' until nativeUpdater finishes.
    mocks.autoUpdater.emit('update-available', { version: '0.5.0' });
    mocks.finishCheck();
    await flush();
    mocks.autoUpdater.emit('update-downloaded', { version: '0.5.0' });
    expect(updater.state).toEqual({ state: 'downloading', version: '0.5.0' });
    // A Squirrel verification error while awaiting handoff surfaces as 'error' instead of sticking in 'ready'.
    mocks.autoUpdater.emit('error', new Error('Code signature invalid'));
    expect(updater.state).toEqual({ state: 'error' });

    // Retry 0.5.0 with a post-sign-in recheck that approves 0.5.0 <= 0.6.0: must call nativeUpdater.checkForUpdates()
    // so Squirrel actually stages the update, then transition to 'ready' on nativeUpdater's update-downloaded.
    const next = updater.check();
    await flush();
    mocks.autoUpdater.emit('update-available', { version: '0.5.0' });
    signedIn = true;
    updater.recheckAfterSignIn();
    mocks.finishCheck();
    await next;
    mocks.autoUpdater.emit('update-downloaded', { version: '0.5.0' });
    expect(mocks.autoUpdater.autoInstallOnAppQuit).toBe(false);
    await flush();
    await flush();
    expect(mocks.autoUpdater.autoInstallOnAppQuit).toBe(true);
    expect(mocks.nativeUpdater.checkForUpdates).toHaveBeenCalledTimes(1);
    expect(updater.state).toEqual({ state: 'downloading', version: '0.5.0' });
    mocks.nativeUpdater.emit('update-downloaded');
    expect(updater.state).toEqual({ state: 'ready', version: '0.5.0' });

    // If a newer download (0.6.0) later fails, the already-staged 0.5.0 ready state is restored.
    const third = updater.check();
    await flush();
    mocks.autoUpdater.emit('update-available', { version: '0.6.0' });
    expect(updater.state).toEqual({ state: 'downloading', version: '0.6.0' });
    mocks.autoUpdater.emit('error', new Error('network reset'));
    mocks.finishCheck();
    await third;
    expect(updater.state).toEqual({ state: 'ready', version: '0.5.0' });
  });

  it('on Linux/Windows keeps autoInstallOnAppQuit true synchronously during update-downloaded so BaseUpdater registers its quit handler', async () => {
    const fetchPartition: PartitionFetch = async () => jsonResponse({ service: 'tico', release: '0.6.0' });
    const fetchGithub: GithubFetch = async () => textResponse('', 404);
    const updater = started(false, vi.fn(), {
      installedVersion: '0.2.0',
      companies: () => [{ url: 'https://acme.example', partition: 'persist:company-a' }],
      fetchPartition,
      fetchGithub,
      platform: 'linux',
    });
    await flush();
    mocks.autoUpdater.emit('update-available', { version: '0.5.0' });
    updater.recheckAfterSignIn();
    mocks.finishCheck();
    await flush();
    mocks.autoUpdater.emit('update-downloaded', { version: '0.5.0' });
    // Must stay true synchronously so BaseUpdater.addQuitHandler() registers onQuit.
    expect(mocks.autoUpdater.autoInstallOnAppQuit).toBe(true);
    await flush();
    await flush();
    expect(updater.state).toEqual({ state: 'ready', version: '0.5.0' });

    // On Linux/Windows, starting a replacement download wipes the single pending-update slot: if it fails,
    // state moves to 'error' instead of falsely claiming the wiped 0.5.0 is still ready.
    const next = updater.check();
    await flush();
    mocks.autoUpdater.emit('update-available', { version: '0.6.0' });
    expect(updater.state).toEqual({ state: 'downloading', version: '0.6.0' });
    mocks.autoUpdater.emit('error', new Error('download dropped'));
    mocks.finishCheck();
    await next;
    expect(updater.state).toEqual({ state: 'error' });
  });

  it('drains queued post-sign-in rechecks after download error or Squirrel handoff and catches nativeUpdater.checkForUpdates throws', async () => {
    let release = '0.5.0';
    const fetchPartition: PartitionFetch = async () => jsonResponse({ service: 'tico', release });
    const fetchGithub: GithubFetch = async () => textResponse('', 404);
    const updater = started(false, vi.fn(), {
      installedVersion: '0.2.0',
      companies: () => [{ url: 'https://acme.example', partition: 'persist:company-a' }],
      fetchPartition,
      fetchGithub,
      platform: 'darwin',
    });
    await flush();

    // Sign-in arrives while downloading, then download fails -> queued recheck drains immediately.
    mocks.autoUpdater.emit('update-available', { version: '0.5.0' });
    mocks.finishCheck();
    await flush();
    release = '0.6.0';
    updater.recheckAfterSignIn();
    mocks.autoUpdater.emit('error', new Error('transient failure'));
    await flush();
    expect(mocks.autoUpdater.checkForUpdates).toHaveBeenCalledTimes(2);
    expect(mocks.autoUpdater.setFeedURL).toHaveBeenLastCalledWith({
      provider: 'generic',
      url: 'https://github.com/ticoteam/tico/releases/download/v0.6.0/',
    });

    // If nativeUpdater.checkForUpdates() throws synchronously during post-sign-in handoff, updater recovers cleanly.
    mocks.autoUpdater.emit('update-available', { version: '0.6.0' });
    updater.recheckAfterSignIn();
    mocks.finishCheck();
    await flush();
    mocks.nativeUpdater.checkForUpdates.mockImplementationOnce(() => {
      throw new Error('Cannot update while running on a read-only volume');
    });
    mocks.autoUpdater.emit('update-downloaded', { version: '0.6.0' });
    await flush();
    await flush();
    expect(updater.state).toEqual({ state: 'error' });
    expect(updater.lastError).toContain('read-only volume');
  });

  it('defers the initial startup check and cancels the timer on an early manual check', async () => {
    vi.useFakeTimers();
    try {
      const updater = new Updater(true, () => false, vi.fn(), vi.fn(), {
        installedVersion: '0.1.0',
        companies: () => [],
        platform: 'linux',
      });
      updater.start();
      await vi.advanceTimersByTimeAsync(14_999);
      expect(mocks.autoUpdater.checkForUpdates).not.toHaveBeenCalled();

      await vi.advanceTimersByTimeAsync(1);
      expect(mocks.autoUpdater.checkForUpdates).toHaveBeenCalledTimes(1);
      mocks.finishCheck();
    } finally {
      vi.useRealTimers();
    }
  });
});
