// Updates (platforms.md 4.8): GitHub Releases through electron-updater, following the newest release among the user's
// configured servers so the desktop shell tracks its servers instead of jumping ahead to Canary or unreleased builds.
// Checked at launch, after sign-in, and every 6 hours, downloaded quietly once within [installed, cap], installed on
// quit; "Restart to update" never restarts during a call. Off in development, when TICO_NO_UPDATES is set, and in a
// build with no feed (no app-update.yml: a local `--dir` build, or any build made without a `publish` setting); then
// nothing is ever fetched and the state stays 'none'. A release without latest-*.yml yet is no update, not an error
// (updateErrors.ts); when a per-tag feed 404s, the check falls back to latest/download still bounded by the cap.
// An unsigned macOS build cannot install updates; its state reads 'error'.
import { app, autoUpdater as nativeUpdater, session } from 'electron';
import { autoUpdater } from 'electron-updater';
import type { UpdateState } from '../bridge';
import type { Company } from './companies';
import { log } from './log';
import { feedMissing, stateAfterError } from './updateErrors';

const EVERY = 6 * 60 * 60 * 1000;
const INITIAL_CHECK_DELAY_MS = 15_000;
const PROBE_TIMEOUT_MS = 8000;

export const GITHUB_RELEASES_ROOT = 'https://github.com/ticoteam/tico/releases';
export const LATEST_FEED_URL = `${GITHUB_RELEASES_ROOT}/latest/download/`;
export const SECURITY_FLOOR_MS = 72 * 60 * 60 * 1000;

const SEMVER_RE = /^(\d+)\.(\d+)\.(\d+)$/;
const INSTALLED_SEMVER_RE = /^(\d+)\.(\d+)\.(\d+)(-[0-9A-Za-z.-]+)?$/;

export type ProbeCompany = Pick<Company, 'url' | 'partition'>;
export type LatestFeedMeta = { version: string; releaseDateMs: number };
export type UpdateTarget =
  | { kind: 'tag'; cap: string; feedUrl: string }
  | { kind: 'latest'; cap: null; feedUrl: string };

export type PartitionFetch = (partition: string, url: string, init: RequestInit) => Promise<Response>;
export type GithubFetch = (url: string, init: RequestInit) => Promise<Response>;

export type UpdaterDeps = {
  installedVersion?: string;
  companies?: () => readonly ProbeCompany[];
  fetchPartition?: PartitionFetch;
  fetchGithub?: GithubFetch;
  platform?: NodeJS.Platform;
  now?: () => number;
  /** Delay before the startup update check so cold launch avoids initializing dormant company partitions. */
  initialDelayMs?: number;
};

/** Parses strict canonical semver (`^\d+\.\d+\.\d+$`, optional leading `v`). Rejects prereleases and non-semver text. */
export function parseSemver(raw: unknown): string | null {
  if (typeof raw !== 'string') return null;
  const trimmed = raw.startsWith('v') ? raw.slice(1) : raw;
  return SEMVER_RE.test(trimmed) ? trimmed : null;
}

/** Numeric comparison for two canonical semver strings. Returns -1, 0, or 1. */
export function compareSemver(a: string, b: string): number {
  const ma = SEMVER_RE.exec(a);
  const mb = SEMVER_RE.exec(b);
  if (!ma || !mb) throw new Error(`Expected canonical semver: ${a}, ${b}`);
  for (let i = 1; i <= 3; i++) {
    const diff = Number(ma[i]) - Number(mb[i]);
    if (diff !== 0) return diff < 0 ? -1 : 1;
  }
  return 0;
}

/** Highest valid canonical semver in `versions`, or null if none are valid. */
export function maxSemver(versions: readonly (string | null | undefined)[]): string | null {
  let best: string | null = null;
  for (const raw of versions) {
    const ver = parseSemver(raw);
    if (ver && (!best || compareSemver(ver, best) > 0)) best = ver;
  }
  return best;
}

/** Per-tag GitHub release feed URL constructed strictly from the fixed HTTPS root and a validated semver. */
export function tagFeedUrl(version: string): string {
  const ver = parseSemver(version);
  if (!ver) throw new Error(`Invalid semver for release tag: ${version}`);
  return `${GITHUB_RELEASES_ROOT}/download/v${ver}/`;
}

/** Electron-updater feed filename for the current OS. */
export function feedFileForPlatform(platform: NodeJS.Platform = process.platform): string {
  if (platform === 'darwin') return 'latest-mac.yml';
  if (platform === 'win32') return 'latest.yml';
  return 'latest-linux.yml';
}

function unquoteYaml(raw: string): string {
  const trimmed = raw.trim();
  if (
    trimmed.length >= 2 &&
    ((trimmed.startsWith("'") && trimmed.endsWith("'")) || (trimmed.startsWith('"') && trimmed.endsWith('"')))
  ) {
    return trimmed.slice(1, -1).trim();
  }
  return trimmed;
}

/** Extracts top-level `version` and `releaseDate` from an electron-builder `latest*.yml` document. */
export function parseFeedYml(text: string): LatestFeedMeta | null {
  let version: string | null = null;
  let releaseDateMs: number | null = null;
  for (const line of text.split(/\r?\n/)) {
    const verMatch = /^version:\s*(.+)$/.exec(line);
    if (verMatch?.[1]) {
      version = parseSemver(unquoteYaml(verMatch[1]));
      continue;
    }
    const dateMatch = /^releaseDate:\s*(.+)$/.exec(line);
    if (dateMatch?.[1]) {
      const parsed = Date.parse(unquoteYaml(dateMatch[1]));
      if (Number.isFinite(parsed)) releaseDateMs = parsed;
    }
  }
  if (!version || releaseDateMs === null) return null;
  return { version, releaseDateMs };
}

/** Resolves the feed URL and upper version cap from probed company releases and the 72h Stable security floor. */
export function resolveUpdateTarget(
  companyReleases: readonly (string | null | undefined)[],
  latestFeed: LatestFeedMeta | null,
  nowMs: number,
): UpdateTarget {
  let cap = maxSemver(companyReleases);
  if (!cap) return { kind: 'latest', cap: null, feedUrl: LATEST_FEED_URL };
  if (latestFeed) {
    const latestVer = parseSemver(latestFeed.version);
    if (latestVer && Number.isFinite(latestFeed.releaseDateMs) && nowMs - latestFeed.releaseDateMs >= SECURITY_FLOOR_MS) {
      cap = maxSemver([cap, latestVer]) ?? cap;
    }
  }
  return { kind: 'tag', cap, feedUrl: tagFeedUrl(cap) };
}

/** True iff `advertised` is valid canonical semver strictly above `installed` (allowing prerelease installs like `0.4.0-rc.1` to update to `0.4.0`) and at or below `cap` (when capped). */
export function isVersionEligible(installedRaw: string, advertisedRaw: unknown, cap: string | null): boolean {
  const installedTrimmed = installedRaw.startsWith('v') ? installedRaw.slice(1) : installedRaw;
  const installedMatch = INSTALLED_SEMVER_RE.exec(installedTrimmed);
  const advertised = parseSemver(advertisedRaw);
  if (!installedMatch || !advertised) return false;
  const installedBase = `${installedMatch[1]}.${installedMatch[2]}.${installedMatch[3]}`;
  const installedIsPrerelease = Boolean(installedMatch[4]);
  const cmp = compareSemver(advertised, installedBase);
  if (cmp < 0 || (cmp === 0 && !installedIsPrerelease)) return false;
  if (cap !== null) {
    const parsedCap = parseSemver(cap);
    if (!parsedCap || compareSemver(advertised, parsedCap) > 0) return false;
  }
  return true;
}

const defaultFetchPartition: PartitionFetch = (partition, url, init) => session.fromPartition(partition).fetch(url, init);
const defaultFetchGithub: GithubFetch = (url, init) => fetch(url, init);

/** Probes one company's `/healthz` inside its session partition. Redirects, errors, and non-semver answers yield null. */
export async function probeCompanyRelease(
  company: ProbeCompany,
  fetchPartition: PartitionFetch = defaultFetchPartition,
): Promise<string | null> {
  let response: Response;
  try {
    response = await fetchPartition(company.partition, `${company.url}/healthz`, {
      credentials: 'include',
      redirect: 'manual',
      signal: AbortSignal.timeout(PROBE_TIMEOUT_MS),
    });
  } catch {
    return null;
  }
  if (response.type === 'opaqueredirect' || response.status === 0 || response.status < 200 || response.status >= 300) {
    return null;
  }
  const body: unknown = await response.json().catch(() => null);
  if (!body || typeof body !== 'object') return null;
  const record = body as { service?: unknown; release?: unknown };
  if (record.service !== 'tico') return null;
  return parseSemver(record.release);
}

/** Fetches GitHub's `latest` feed metadata without sending cookies, for the 72h shell-version security floor. */
export async function fetchLatestFeedMeta(
  platform: NodeJS.Platform = process.platform,
  fetchGithub: GithubFetch = defaultFetchGithub,
): Promise<LatestFeedMeta | null> {
  const url = `${LATEST_FEED_URL}${feedFileForPlatform(platform)}`;
  let response: Response;
  try {
    response = await fetchGithub(url, {
      credentials: 'omit',
      signal: AbortSignal.timeout(PROBE_TIMEOUT_MS),
    });
  } catch {
    return null;
  }
  if (response.status < 200 || response.status >= 300) return null;
  const text = await response.text().catch(() => '');
  return parseFeedYml(text);
}

export class Updater {
  state: UpdateState = { state: 'none' };
  /** A check is in flight: direct clicks return; post-sign-in rechecks coalesce via `recheckQueued`. */
  private checking = false;
  private inFlight: Promise<void> | null = null;
  private recheckQueued = false;
  /** Upper bound enforced on `update-available`; null when 0 companies answered and `latest` is used directly. */
  private activeCap: string | null = null;
  private errorDetail: string | null = null;
  /** Last update fully staged and ready to install; restored if a newer download fails. */
  private readyVersion: string | null = null;
  /** macOS: zip downloaded by electron-updater, waiting for Squirrel.Mac's nativeUpdater to unzip & verify signature. */
  private awaitingSquirrelVersion: string | null = null;
  private initialTimer: ReturnType<typeof setTimeout> | null = null;

  constructor(
    readonly enabled: boolean,
    private readonly callLive: () => boolean,
    private readonly changed: () => void,
    /**
     * Marks the app quitting once the install really goes ahead, so no page's beforeunload can hold that quit. Never
     * earlier: an installer that fails to start leaves the app running, and it must stay usable.
     */
    private readonly quitting: () => void = () => undefined,
    private readonly deps: UpdaterDeps = {},
  ) {}

  start(): void {
    if (!this.enabled) return;
    autoUpdater.autoDownload = false;
    autoUpdater.allowDowngrade = false;
    autoUpdater.autoInstallOnAppQuit = true;
    autoUpdater.logger = null;
    autoUpdater.on('update-available', (info) => {
      if (this.state.state === 'downloading') return;
      this.errorDetail = null;
      const baseline = this.readyVersion ?? this.installedVersion();
      if (!isVersionEligible(baseline, info.version, this.activeCap)) {
        log('info', `ignoring update ${info.version} (baseline ${baseline}, cap ${this.activeCap ?? 'latest'})`);
        if (this.state.state !== 'none' && this.state.state !== 'ready') {
          this.set(this.readyVersion ? { state: 'ready', version: this.readyVersion } : { state: 'none' });
        }
        return;
      }
      autoUpdater.autoInstallOnAppQuit = true;
      // On Windows/Linux, DownloadedUpdateHelper holds a single pending-update slot: starting a new download clears
      // or overwrites the previously cached installer, so never restore the old version if this download fails/rejects.
      if (!this.isMac()) this.readyVersion = null;
      this.set({ state: 'downloading', version: info.version });
      void autoUpdater.downloadUpdate().catch((error: unknown) => {
        if (!feedMissing(error)) log('warn', `update download failed: ${(error as Error).message}`);
      });
    });
    // electron-updater emits this on Electron's autoUpdater only when the install goes ahead: after the installer
    // started (Windows, Linux), or from Squirrel.Mac's own quitAndInstall, before any window closes.
    nativeUpdater.on('before-quit-for-update', () => this.quitting());
    if (this.isMac()) {
      // On macOS, electron-updater emits 'update-downloaded' before Squirrel.Mac unzips and verifies the signature.
      // Wait for Electron's nativeUpdater to finish verifying so unsigned/corrupt builds report 'error' instead of
      // sticking in 'ready', and so restart() never races Squirrel's handoff.
      nativeUpdater.on('update-downloaded', () => {
        const version = this.awaitingSquirrelVersion;
        if (!version) return;
        this.awaitingSquirrelVersion = null;
        this.readyVersion = version;
        this.set({ state: 'ready', version });
        this.drainQueuedRecheck();
      });
    }
    autoUpdater.on('update-downloaded', (info) => {
      if (!this.recheckQueued) {
        if (this.isMac()) {
          this.awaitingSquirrelVersion = info.version;
        } else {
          this.readyVersion = info.version;
          this.set({ state: 'ready', version: info.version });
        }
        return;
      }
      // On macOS, MacUpdater hands off to Squirrel synchronously after emitting update-downloaded; disable
      // autoInstallOnAppQuit synchronously until verifyDownloadedAfterSignIn confirms the version is within the
      // signed-in cap. On Windows/Linux, keep autoInstallOnAppQuit true here so BaseUpdater.addQuitHandler()
      // registers its quit listener (it checks autoInstallOnAppQuit again at quit time if we later reject).
      if (this.isMac()) autoUpdater.autoInstallOnAppQuit = false;
      this.recheckQueued = false;
      void this.verifyDownloadedAfterSignIn(info.version);
    });
    // No newer release: an earlier error is over. A download under way or a ready update is kept.
    autoUpdater.on('update-not-available', () => {
      this.errorDetail = null;
      if (this.state.state === 'error') this.set(this.readyVersion ? { state: 'ready', version: this.readyVersion } : { state: 'none' });
    });
    autoUpdater.on('error', (error) => {
      this.awaitingSquirrelVersion = null;
      if (feedMissing(error)) {
        log('info', 'no update feed on the target release yet');
      } else {
        this.errorDetail = error.message;
        log('warn', `update failed: ${error.message}`);
      }
      if (this.readyVersion && this.state.state === 'downloading') {
        this.set({ state: 'ready', version: this.readyVersion });
        this.drainQueuedRecheck();
        return;
      }
      const next = stateAfterError(this.state, error);
      if (next !== this.state) this.set(next);
      this.drainQueuedRecheck();
    });
    const delay = this.deps.initialDelayMs ?? INITIAL_CHECK_DELAY_MS;
    if (delay <= 0) {
      void this.check();
    } else {
      this.initialTimer = setTimeout(() => {
        this.initialTimer = null;
        void this.check();
      }, delay);
      this.initialTimer.unref?.();
    }
    setInterval(() => void this.check(), EVERY).unref();
  }

  /** Coalesces post-sign-in rechecks while a check or download is in flight into one follow-up probe. */
  recheckAfterSignIn(): void {
    if (!this.enabled) return;
    if (this.checking || this.state.state === 'downloading') {
      this.recheckQueued = true;
      return;
    }
    void this.check();
  }

  private async resolveTarget(): Promise<UpdateTarget> {
    const companies = this.deps.companies?.() ?? [];
    const fetchPartition = this.deps.fetchPartition ?? defaultFetchPartition;
    const probed = await Promise.all(companies.map((c) => probeCompanyRelease(c, fetchPartition)));
    const validReleases = probed.filter((v): v is string => v !== null);
    const latestFeed =
      validReleases.length > 0
        ? await fetchLatestFeedMeta(this.deps.platform ?? process.platform, this.deps.fetchGithub ?? defaultFetchGithub)
        : null;
    return resolveUpdateTarget(validReleases, latestFeed, (this.deps.now ?? Date.now)());
  }

  private async verifyDownloadedAfterSignIn(version: string): Promise<void> {
    // Re-probe if another company signed in while resolveTarget() was in flight.
    for (let attempt = 0; attempt < 4; attempt++) {
      this.recheckQueued = false;
      try {
        const target = await this.resolveTarget();
        this.activeCap = target.cap;
        const baseline = this.readyVersion ?? this.installedVersion();
        if (!isVersionEligible(baseline, version, target.cap)) {
          log('info', `holding downloaded update ${version} above signed-in cap ${target.cap ?? 'latest'}`);
          autoUpdater.autoInstallOnAppQuit = false;
          this.awaitingSquirrelVersion = null;
          this.set(this.readyVersion ? { state: 'ready', version: this.readyVersion } : { state: 'none' });
          void this.check();
          return;
        }
      } catch {
        // Fail open to the already-verified download on transient probe error.
      }
      if (!this.recheckQueued) break;
    }
    autoUpdater.autoInstallOnAppQuit = true;
    if (this.isMac()) {
      // Trigger Squirrel.Mac handoff explicitly because MacUpdater skipped nativeUpdater.checkForUpdates() while
      // autoInstallOnAppQuit was false; nativeUpdater's 'update-downloaded' will move state to 'ready'.
      this.awaitingSquirrelVersion = version;
      try {
        nativeUpdater.checkForUpdates();
      } catch (error) {
        this.awaitingSquirrelVersion = null;
        this.errorDetail = (error as Error).message;
        log('warn', `native updater handoff failed: ${(error as Error).message}`);
        if (this.readyVersion) {
          this.set({ state: 'ready', version: this.readyVersion });
        } else {
          const next = stateAfterError(this.state, error);
          if (next !== this.state) this.set(next);
        }
        this.drainQueuedRecheck();
      }
      return;
    }
    this.readyVersion = version;
    this.set({ state: 'ready', version });
    this.drainQueuedRecheck();
  }

  private drainQueuedRecheck(): void {
    if (this.recheckQueued && !this.checking && !this.isBusyState()) {
      this.recheckQueued = false;
      void this.check();
    }
  }

  async check(): Promise<void> {
    if (this.initialTimer) {
      clearTimeout(this.initialTimer);
      this.initialTimer = null;
    }
    if (!this.enabled || this.checking || this.state.state === 'downloading') return;
    this.checking = true;
    this.errorDetail = null;
    const run = this.runCheck();
    this.inFlight = run;
    try {
      await run;
    } finally {
      this.inFlight = null;
      this.checking = false;
      if (this.recheckQueued && !this.isBusyState()) {
        this.recheckQueued = false;
        void this.check();
      }
    }
  }

  /** Like `check()`, but waits for an already in-flight check to settle so manual menu clicks report its outcome. */
  async waitForCheck(): Promise<void> {
    if (!this.enabled || this.state.state === 'downloading') return;
    if (this.inFlight) {
      await this.inFlight;
      return;
    }
    await this.check();
  }

  get currentVersion(): string {
    return this.installedVersion();
  }

  get lastError(): string | null {
    return this.errorDetail;
  }

  get cap(): string | null {
    return this.activeCap;
  }

  get isCallLive(): boolean {
    return this.callLive();
  }

  private async runCheck(): Promise<void> {
    try {
      const target = await this.resolveTarget();
      this.activeCap = target.cap;
      // Already staged: skip querying GitHub if the probed server target is not newer than the staged version.
      if (this.state.state === 'ready') {
        const staged = parseSemver(this.state.version);
        if (target.kind === 'tag' && staged && compareSemver(target.cap, staged) <= 0) return;
      }
      autoUpdater.setFeedURL({ provider: 'generic', url: target.feedUrl });
      try {
        await autoUpdater.checkForUpdates();
      } catch (error) {
        if (target.kind === 'tag' && feedMissing(error)) {
          log('info', `no update feed on v${target.cap}; checking latest release bounded by ${target.cap}`);
          autoUpdater.setFeedURL({ provider: 'generic', url: LATEST_FEED_URL });
          await autoUpdater.checkForUpdates();
        } else {
          throw error;
        }
      }
    } catch (error) {
      // The 'error' event has already logged it and set the state.
      if (!feedMissing(error)) {
        this.errorDetail = (error as Error).message;
        log('warn', `update check failed: ${(error as Error).message}`);
      }
    }
  }

  private isBusyState(): boolean {
    return this.state.state === 'downloading';
  }

  restart(): void {
    if (this.state.state !== 'ready') throw new Error('No update is ready.');
    if (this.callLive()) throw new Error('A call is live. Restart after it ends.');
    autoUpdater.quitAndInstall();
  }

  private isMac(): boolean {
    return (this.deps.platform ?? process.platform) === 'darwin';
  }

  private installedVersion(): string {
    return this.deps.installedVersion ?? app.getVersion();
  }

  private set(state: UpdateState): void {
    this.state = state;
    this.changed();
  }
}
