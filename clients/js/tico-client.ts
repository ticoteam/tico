// The Tico API for a frontend of your own: sign-in, reads, writes and the live stream, with no dependencies.
// Source: clients/js/tico-client.ts in ticoteam/tico. examples/custom-frontend/tico-client.js and tico-client.d.ts are
// generated from it (node scripts/check_tico_client.mjs --write). It runs as is in a browser under
// `Content-Security-Policy: default-src 'self'` and in Node 22 or later. Guide: docs/custom-frontend.md.

const RETRY_FOR_MS = 60_000;
const REQUEST_BACKOFF: Backoff = { firstMs: 500, maxMs: 5_000 };
const STREAM_BACKOFF: Backoff = { firstMs: 500, maxMs: 15_000 };
// The server sends a keepalive every 15 seconds: three missed means the connection is dead though nothing closed it.
const STREAM_IDLE_MS = 45_000;
// A stream that lasted this long was working, so its end starts the backoff again.
const STREAM_HEALTHY_MS = 5_000;
const BUFFER_MAX = 5_000;
const CACHE_MAX_ENTRIES = 64;
const CACHE_MAX_BYTES = 16_000_000;
// The proxies' own plain answers (backend/caddy_assets.py): a restart, or a stopped company.
const STARTING = /^Tico is starting/;
const STOPPED = /^This Tico company is stopped/;

export interface Backoff {
  firstMs: number;
  maxMs: number;
}

export type Method = 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE';
export type Query = Record<string, string | number | boolean | null | undefined | readonly (string | number)[]>;

export interface RequestOptions {
  /** Added to the address. A list repeats its key; null and undefined are left out. */
  query?: Query | undefined;
  signal?: AbortSignal | undefined;
  /** Only to send again a write that failed earlier: pass that error's `idempotencyKey`. One is made otherwise. */
  idempotencyKey?: string | undefined;
  /** False sends it once. */
  retry?: boolean | undefined;
}

export type SessionEnd = 'signed-out' | 'unauthorized' | 'expired';

export interface TicoClientOptions {
  /** Your Tico server's address, such as https://tico.example.com. */
  url: string;
  /** A personal API token, for Node and scripts only. In a browser this throws: anything a page holds, a person can read. */
  personalToken?: string | undefined;
  /** The session is over: show sign-in. Every kept answer is gone and every subscription has stopped. */
  onSessionEnd?: ((reason: SessionEnd) => void) | undefined;
  /** How long a request is sent again through a restart or a dropped connection (a minute by default). */
  retryForMs?: number | undefined;
  requestBackoff?: Backoff | undefined;
  streamBackoff?: Backoff | undefined;
  /** How long the stream may be silent before it is opened again (45 seconds by default). */
  streamIdleMs?: number | undefined;
  cache?: { maxEntries?: number; maxBytes?: number } | undefined;
  /** For tests. */
  fetch?: typeof globalThis.fetch | undefined;
}

export interface LoginOptions {
  /** The page to come back to, on an origin in TICO_CORS_ORIGINS and with no #fragment. This page by default. */
  next?: string | undefined;
  /** Make the provider show its account chooser. */
  fresh?: boolean | undefined;
}

/** `none`: the address held no usable code. `restarting`: the code was spent or expired and the browser is leaving for
    a new one, so draw nothing. */
export type CallbackResult = 'signed-in' | 'restarting' | 'none';

export interface StreamEvent {
  topic: string;
  /** The change number, or null for an event that has none (a followed task or meeting you can no longer see). */
  seq: number | null;
  data: Record<string, unknown>;
}

/** `connecting` before the first answer, `seeding` while the first snapshot loads, `live`, `backoff` while waiting to
    reconnect, `resuming` while reconnecting, `resync` while a new snapshot loads, `stopped` for good. */
export type StreamState = 'connecting' | 'seeding' | 'live' | 'backoff' | 'resuming' | 'resync' | 'stopped';
export type StopReason = 'closed' | 'signed-out' | 'forbidden' | 'refused';

export interface SnapshotRequest {
  /** `initial`, or `reset` when the changes since the last snapshot cannot be replayed. */
  reason: 'initial' | 'reset';
  /** Where the log stood before this read: what you load now holds every change up to it. */
  seq: number;
  /** Aborted when a newer snapshot replaces this one. Pass it to your reads and draw nothing once it is aborted. */
  signal: AbortSignal;
}

export interface SubscribeOptions {
  /** What to follow, such as ['messages', 'runs']. Required: the server's default is every topic, and following
      `screen` makes a person's Assistant wait for this page to act. */
  topics: readonly string[];
  /** Narrow it: conversation, bot, task, party, thread, meeting, place. */
  filters?: Record<string, string | readonly string[]> | undefined;
  /** Load the page in full. A rejection is tried again with backoff; the stream is not `live` until one succeeds.
      Return `{ snapshotSeq }` only when your read knows a newer change number than `seq`. */
  onSnapshot: (request: SnapshotRequest) => unknown;
  /** One change, in order. A promise is waited for. When it fails, the page is loaded in full again. */
  onEvent: (event: StreamEvent) => unknown;
  onError?: ((error: Error) => void) | undefined;
  onStateChange?: ((state: StreamState, stopped: StopReason | null) => void) | undefined;
}

export interface Subscription {
  readonly state: StreamState;
  /** The newest change the page holds, or null before the first snapshot. */
  readonly lastApplied: number | null;
  close(): void;
}

/** A refusal or failure. `code` is the server's Problem code, `network` when nothing answered, `http_<status>` for an
    answer that is not a Problem, `held` from `saved`, `signed_out` or `session_changed` from this client. */
export class TicoApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly retryable: boolean;
  /** How long the server asked to wait. */
  readonly retryAfterMs: number | null;
  /** On a write that failed: pass it back as `idempotencyKey` to send the same write again without doing it twice. */
  readonly idempotencyKey: string | null;
  /** What the Problem carried beside its code and detail. */
  readonly extra: Record<string, unknown>;

  constructor(
    status: number,
    code: string,
    detail: string,
    more: { retryable?: boolean; retryAfterMs?: number | null; idempotencyKey?: string | null; extra?: Record<string, unknown> } = {},
  ) {
    super(detail);
    this.name = 'TicoApiError';
    this.status = status;
    this.code = code;
    this.retryable = more.retryable ?? false;
    this.retryAfterMs = more.retryAfterMs ?? null;
    this.idempotencyKey = more.idempotencyKey ?? null;
    this.extra = more.extra ?? {};
  }
}

/** A write's answer, or a throw when a company rule held it: the server answers 200 but saved nothing. */
export function saved<T>(answer: T): T {
  const held = (answer as { held?: { reason?: string; text?: string } | null } | null | undefined)?.held;
  if (held) throw new TicoApiError(409, 'held', held.reason || held.text || 'Held for review', { extra: { held } });
  return answer;
}

export class TicoClient {
  /** The server's origin. */
  readonly url: string;
  readonly #options: TicoClientOptions;
  readonly #fetch: typeof globalThis.fetch;
  readonly #personal: boolean;
  #token: string | null = null;
  // One more on every sign-in, sign-out, 401 and `expired`. A request remembers the one it started under: an answer that
  // lands under another is thrown away, so one person's data never reaches the next.
  #generation = 0;
  readonly #cache = new Map<string, { etag: string; text: string; bytes: number }>();
  #cacheBytes = 0;
  #operations: Promise<ReadonlySet<string>> | null = null;
  readonly #streams = new Set<Stream>();
  #callback: Promise<CallbackResult> | null = null;

  constructor(options: TicoClientOptions) {
    const url = new URL(options.url);
    if (!/^https?:$/.test(url.protocol)) throw new TypeError('url must be an http or https address');
    this.url = url.origin;
    this.#options = options;
    this.#fetch = options.fetch ?? ((input, init) => globalThis.fetch(input, init));
    this.#personal = options.personalToken !== undefined;
    if (options.personalToken !== undefined) {
      if (inBrowser()) throw new TypeError('A personal token must never be in a browser. Use login().');
      if (!options.personalToken) throw new TypeError('personalToken is empty');
      this.#token = options.personalToken;
    } else {
      this.#token = stored(this.#key('session'));
    }
  }

  get signedIn(): boolean {
    return this.#token !== null;
  }

  // ---- sign-in

  /** Leave for Tico's sign-in. The person comes back to `next`, where `handleCallback` finishes it. */
  async login(options: LoginOptions = {}): Promise<void> {
    store(this.#key('restarted'), null);
    await this.#leave(options);
  }

  /** Call once when the page loads, before `signedIn` is read. */
  handleCallback(): Promise<CallbackResult> {
    // Two calls at once (a framework that mounts twice) share one exchange: the code is good for one.
    this.#callback ??= this.#finish().finally(() => {
      this.#callback = null;
    });
    return this.#callback;
  }

  /** End the session here at once, then on the server. False when the server did not confirm: the session then lasts
      until it lapses or is ended on Tico's own page. */
  async signOut(): Promise<boolean> {
    const token = this.#token;
    this.#replaceSession(null, 'signed-out');
    if (token === null || this.#personal) return true;
    try {
      const headers = { Authorization: `Bearer ${token}`, 'Idempotency-Key': crypto.randomUUID() };
      const res = await this.#fetch(`${this.url}/auth/token/revoke`, { method: 'POST', headers, credentials: 'omit' });
      return res.ok || res.status === 401;
    } catch {
      return false;
    }
  }

  /** The owner token of a Tico on this computer that has no sign-in provider (TICO_AUTH_PROXY=none). Kept in memory
      only, and refused for any other server. */
  useLocalToken(token: string): void {
    if (!/^(localhost|127\.0\.0\.1|\[::1\])$/.test(new URL(this.url).hostname)) {
      throw new TypeError('Only a Tico on this computer takes a pasted token. Use login().');
    }
    const value = token.trim();
    if (!value || value.startsWith('tico_pt_')) throw new TypeError('Paste the owner token, not a personal token');
    this.#replaceSession(value, null, false);
  }

  async #leave(options: LoginOptions): Promise<void> {
    if (this.#personal || !inBrowser()) throw new TypeError('login() needs a browser. Use personalToken in Node.');
    const generation = this.#generation;
    const verifier = base64url(crypto.getRandomValues(new Uint8Array(48)));
    const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(verifier));
    // Signed out, or signed in another way, meanwhile: the person no longer asked to leave this page.
    if (generation !== this.#generation) throw sessionChanged(null);
    sessionStorage.setItem(this.#key('verifier'), verifier);
    const query = new URLSearchParams({
      next: options.next ?? location.origin + location.pathname + location.search,
      code_challenge: base64url(new Uint8Array(digest)),
    });
    if (options.fresh) query.set('fresh', '1');
    location.assign(`${this.url}/auth/login?${query}`);
  }

  async #finish(): Promise<CallbackResult> {
    if (!inBrowser()) return 'none';
    const code = new URLSearchParams(location.hash.slice(1)).get('tico_code');
    if (!code) return 'none';
    // The code is good once: out of the address before anything can fail, so a reload never sends it again.
    history.replaceState(history.state, '', location.pathname + location.search);
    const verifier = stored(this.#key('verifier'));
    store(this.#key('verifier'), null);
    // This tab started no sign-in: an old link, or a code someone else made. Never exchange it.
    if (!verifier) return 'none';
    const generation = this.#generation;
    let res: Response | null = null;
    let text = '';
    try {
      res = await this.#fetch(`${this.url}/auth/token`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ code, code_verifier: verifier }),
        credentials: 'omit',
        cache: 'no-store',
      });
      text = await res.text();
    } catch {
      res = null;
    }
    // Before the answer is used at all: a refusal can start a sign-in, and a late one must not undo a sign-out.
    if (generation !== this.#generation) throw sessionChanged(null);
    if (res === null) throw this.#unreachable(null);
    if (!res.ok) {
      const failed = problem(res, text, null);
      // Spent or expired (it lasts 60 seconds). Tico still knows the person, so a new code needs no click; once only,
      // or a server that refuses every code would send the browser round for ever.
      if (failed.code === 'invalid_grant' && !stored(this.#key('restarted')) && store(this.#key('restarted'), '1')) {
        await this.#leave({});
        return 'restarting';
      }
      store(this.#key('restarted'), null);
      throw failed;
    }
    store(this.#key('restarted'), null);
    const token = (parse(text) as { access_token?: unknown } | undefined)?.access_token;
    if (typeof token !== 'string' || !token) throw new TicoApiError(res.status, 'invalid_answer', 'Tico sent no session');
    this.#replaceSession(token, null);
    return 'signed-in';
  }

  // ---- reads and writes

  get<T = unknown>(path: string, options?: RequestOptions): Promise<T> {
    return this.#request('GET', path, undefined, options) as Promise<T>;
  }
  post<T = unknown>(path: string, body?: unknown, options?: RequestOptions): Promise<T> {
    return this.#request('POST', path, body, options) as Promise<T>;
  }
  put<T = unknown>(path: string, body?: unknown, options?: RequestOptions): Promise<T> {
    return this.#request('PUT', path, body, options) as Promise<T>;
  }
  patch<T = unknown>(path: string, body?: unknown, options?: RequestOptions): Promise<T> {
    return this.#request('PATCH', path, body, options) as Promise<T>;
  }
  delete<T = unknown>(path: string, options?: RequestOptions, body?: unknown): Promise<T> {
    return this.#request('DELETE', path, body, options) as Promise<T>;
  }
  /** A file's bytes. A plain link cannot fetch them: it carries no session. */
  download(path: string, options?: RequestOptions): Promise<Blob> {
    return this.#request('GET', path, undefined, options, true) as Promise<Blob>;
  }

  /** Whether this server has an operation, such as `has('GET /api/v2/tasks')`, so a page can hide what an older server
      lacks. Reads the server's API spec at the first call of a session. An operation that only refuses (a retired route
      that answers 410) counts as missing. */
  async has(operation: string): Promise<boolean> {
    if (!/^(GET|POST|PUT|PATCH|DELETE) \/\S+$/.test(operation)) throw new TypeError('Ask as has("GET /api/v2/tasks")');
    if (this.#operations === null) {
      const asked = this.get('/api/v2/openapi.json').then(working);
      this.#operations = asked;
      asked.catch(() => {
        if (this.#operations === asked) this.#operations = null;
      });
    }
    return (await this.#operations).has(unnamed(operation));
  }

  async #request(method: Method, path: string, body: unknown, options: RequestOptions = {}, blob = false): Promise<unknown> {
    const token = this.#token;
    if (token === null) throw signedOut();
    const generation = this.#generation;
    const url = address(this.url, path, options.query);
    const headers: Record<string, string> = { Authorization: `Bearer ${token}`, Accept: blob ? '*/*' : 'application/json' };
    let payload: BodyInit | null = null;
    if (body instanceof FormData || body instanceof Blob) payload = body;
    else if (body !== undefined) {
      headers['Content-Type'] = 'application/json';
      payload = JSON.stringify(body);
    }
    // One key for every send of this write: the server keeps its first answer under it, so a resend lands once.
    const idempotencyKey = method === 'GET' ? null : (options.idempotencyKey ?? crypto.randomUUID());
    if (idempotencyKey !== null) headers['Idempotency-Key'] = idempotencyKey;
    const cacheKey = `${this.url} ${generation} ${url}`;
    const kept = method === 'GET' && !blob ? this.#cache.get(cacheKey) : undefined;
    // The tag is readable only where the server exposes ETag to this origin, and then it takes If-None-Match too.
    if (kept) headers['If-None-Match'] = kept.etag;
    const until = Date.now() + (this.#options.retryForMs ?? RETRY_FOR_MS);

    for (let attempt = 0; ; attempt += 1) {
      let failed: TicoApiError;
      let res: Response | null = null;
      let bytes: Blob | null = null;
      let text = '';
      try {
        res = await this.#fetch(url, {
          method,
          headers,
          body: payload,
          signal: options.signal ?? null,
          credentials: 'omit',
          cache: 'no-store',
        });
        if (blob && res.ok) bytes = await res.blob();
        else text = await res.text();
      } catch (error) {
        if (options.signal?.aborted) throw error;
        res = null;
      }
      if (generation !== this.#generation) throw sessionChanged(idempotencyKey);
      if (res === null) failed = this.#unreachable(idempotencyKey);
      else if (res.status === 304 && kept) {
        this.#keep(cacheKey, res.headers.get('ETag') ?? kept.etag, kept.text);
        return JSON.parse(kept.text);
      } else if (res.ok) {
        if (bytes) return bytes;
        if (!text) return undefined;
        if (!(res.headers.get('Content-Type') ?? '').includes('json')) return text;
        const answer: unknown = JSON.parse(text);
        const etag = method === 'GET' ? res.headers.get('ETag') : null;
        if (etag) this.#keep(cacheKey, etag, text);
        return answer;
      } else failed = problem(res, text, idempotencyKey);

      if (failed.status === 401) {
        this.#endSession(generation, 'unauthorized');
        throw failed;
      }
      const passing =
        failed.status === 0 ||
        failed.status === 503 ||
        (failed.status === 429 && failed.retryAfterMs !== null) ||
        // What the write depends on moved while it was checked, and nothing was saved. A refusal the server kept under
        // this key is its answer to every resend.
        (method !== 'GET' && failed.status === 409 && failed.extra['idempotency_refused'] !== true) ||
        (method === 'GET' && (failed.status === 502 || failed.status === 504));
      const pause = Math.max(failed.retryAfterMs ?? 0, wait(this.#options.requestBackoff ?? REQUEST_BACKOFF, attempt));
      if (options.retry === false || !passing || !failed.retryable || Date.now() + pause > until) throw failed;
      await sleep(pause, options.signal);
      if (generation !== this.#generation) throw sessionChanged(idempotencyKey);
    }
  }

  // ---- the live stream

  /** Follow changes. It reconnects by itself and misses nothing; it stops for good when the session ends or the server
      refuses it. Keep one open per page. */
  subscribe(options: SubscribeOptions): Subscription {
    // An empty topic or filter widens the stream to everything, `screen` included, so none may reach the address.
    // Array.from turns a hole into undefined; every() would pass over it.
    const topics: unknown[] = Array.isArray(options.topics) ? Array.from(options.topics) : [];
    if (topics.length === 0 || !topics.every((t) => typeof t === 'string' && /^[a-z_]+$/.test(t))) {
      throw new TypeError("subscribe() needs topics: a list naming what this page shows, such as ['messages', 'runs']");
    }
    const token = this.#token;
    if (token === null) throw signedOut();
    const generation = this.#generation;
    const query: Query = { topics: topics.join(',') };
    for (const [name, value] of Object.entries(options.filters ?? {})) {
      if (name === 'topics' || name === 'after') throw new TypeError(`${name} is not a filter: the client sets it`);
      const values: unknown[] = Array.isArray(value) ? Array.from(value) : [value];
      if (values.length === 0 || !values.every((v) => typeof v === 'string' && v.trim() !== '')) {
        throw new TypeError(`The filter ${name} is empty. Leave it out to follow everything.`);
      }
      query[name] = values.join(',');
    }
    const stream = new Stream(options, {
      open: (after, signal) =>
        this.#fetch(address(this.url, '/api/v2/events', after === null ? query : { ...query, after }), {
          headers: { Authorization: `Bearer ${token}`, Accept: 'text/event-stream' },
          signal,
          credentials: 'omit',
          cache: 'no-store',
        }),
      sessionEnded: (reason) => this.#endSession(generation, reason),
      closed: () => this.#streams.delete(stream),
      backoff: this.#options.streamBackoff ?? STREAM_BACKOFF,
      idleMs: this.#options.streamIdleMs ?? STREAM_IDLE_MS,
    });
    this.#streams.add(stream);
    stream.start();
    return stream;
  }

  // ---- the session and what it keeps

  #key(name: 'session' | 'verifier' | 'restarted'): string {
    return `tico.${name}:${this.url}`;
  }

  /** A refusal ends only the session it was sent with: a late 401 from before a new sign-in is not about this one. */
  #endSession(generation: number, reason: SessionEnd): void {
    if (generation === this.#generation) this.#replaceSession(null, reason);
  }

  #replaceSession(token: string | null, ended: SessionEnd | null, keep = true): void {
    const had = this.#token !== null;
    this.#generation += 1;
    this.#token = token;
    this.#cache.clear();
    this.#cacheBytes = 0;
    this.#operations = null;
    if (!this.#personal) store(this.#key('session'), keep ? token : null);
    for (const stream of [...this.#streams]) stream.stop('signed-out');
    if (ended !== null && had) this.#options.onSessionEnd?.(ended);
  }

  #keep(key: string, etag: string, text: string): void {
    const maxBytes = this.#options.cache?.maxBytes ?? CACHE_MAX_BYTES;
    const maxEntries = this.#options.cache?.maxEntries ?? CACHE_MAX_ENTRIES;
    const bytes = text.length * 2;
    this.#drop(key);
    if (bytes > maxBytes / 4) return; // one huge answer would push out all the others
    this.#cache.set(key, { etag, text, bytes });
    this.#cacheBytes += bytes;
    for (const oldest of this.#cache.keys()) {
      if (this.#cache.size <= maxEntries && this.#cacheBytes <= maxBytes) break;
      this.#drop(oldest);
    }
  }

  #drop(key: string): void {
    this.#cacheBytes -= this.#cache.get(key)?.bytes ?? 0;
    this.#cache.delete(key);
  }

  #unreachable(idempotencyKey: string | null): TicoApiError {
    const hint = inBrowser() ? `. Check the connection, and that TICO_CORS_ORIGINS on the server lists ${location.origin}` : '';
    return new TicoApiError(0, 'network', `Could not reach ${this.url}${hint}`, { retryable: true, idempotencyKey });
  }
}

interface StreamHost {
  open(after: number | null, signal: AbortSignal): Promise<Response>;
  sessionEnded(reason: SessionEnd): void;
  closed(): void;
  backoff: Backoff;
  idleMs: number;
}

/** A change, or (no event) a `cursor`: a change number passed that this viewer is not shown. */
interface Item {
  seq: number | null;
  event: StreamEvent | null;
}

interface Loading {
  reason: 'initial' | 'reset';
  seq: number;
  /** The page holds it, and the changes that waited are being applied. */
  loaded: boolean;
  abort: AbortController;
}

interface Frame {
  name: string;
  id: number | null;
  data: string;
}

/** One subscription. The connection (`#run`) and the snapshot (`#load`) go on side by side: a snapshot outlives a
    dropped connection, and while one loads the changes that arrive wait in `#buffer`. */
class Stream implements Subscription {
  readonly #options: SubscribeOptions;
  readonly #host: StreamHost;
  readonly #closing = new AbortController();
  #stopped: StopReason | null = null;
  #state: StreamState = 'connecting';
  #link: 'connecting' | 'live' | 'backoff' | 'resuming' = 'connecting';
  #lastApplied: number | null = null;
  // The newest change number this connection has read, applied or still waiting.
  #received = -1;
  // Changes at or below it are on the page already.
  #floor = -1;
  #snapshot: Loading | null = null;
  #buffer: Item[] = [];
  #applying: Promise<void> = Promise.resolve();

  constructor(options: SubscribeOptions, host: StreamHost) {
    this.#options = options;
    this.#host = host;
  }

  get state(): StreamState {
    return this.#state;
  }
  get lastApplied(): number | null {
    return this.#lastApplied;
  }
  close(): void {
    this.stop('closed');
  }

  start(): void {
    void this.#run();
  }

  stop(reason: StopReason): void {
    if (this.#stopped !== null) return;
    this.#stopped = reason;
    this.#buffer = [];
    this.#snapshot?.abort.abort();
    this.#closing.abort();
    this.#host.closed();
    this.#publish();
  }

  async #run(): Promise<void> {
    let failures = 0;
    while (this.#stopped === null) {
      const opened = Date.now();
      let asked = 0;
      try {
        await this.#connection();
      } catch (error) {
        if (this.#ended(error)) return;
        this.#report(error);
        asked = (error instanceof TicoApiError && error.retryAfterMs) || 0;
      }
      if (this.#ended(null)) return;
      // What still waits is sent again after `after`; the change being applied finishes first, so it is counted.
      this.#buffer = [];
      this.#link = 'backoff';
      this.#publish();
      await this.#applying;
      if (Date.now() - opened >= STREAM_HEALTHY_MS) failures = 0;
      await sleep(Math.max(asked, wait(this.#host.backoff, failures)), this.#closing.signal).catch(() => undefined);
      failures += 1;
      if (this.#ended(null)) return;
      this.#link = this.#after() === null ? 'connecting' : 'resuming';
      this.#publish();
    }
  }

  /** The change to resume after: the newest applied one, or where the snapshot still loading began. */
  #after(): number | null {
    return this.#snapshot && !this.#snapshot.loaded ? this.#snapshot.seq : this.#lastApplied;
  }

  async #connection(): Promise<void> {
    const after = this.#after();
    this.#floor = this.#received = after ?? -1;
    const abort = new AbortController();
    const close = () => abort.abort();
    this.#closing.signal.addEventListener('abort', close, { once: true });
    const quiet = async <T>(work: Promise<T>): Promise<T> => {
      const timer = setTimeout(close, this.#host.idleMs);
      try {
        return await work;
      } catch {
        throw new TicoApiError(0, 'network', 'The live connection dropped', { retryable: true });
      } finally {
        clearTimeout(timer);
      }
    };
    try {
      const res = await quiet(this.#host.open(after, abort.signal));
      if (!res.ok) throw problem(res, await quiet(res.text()), null);
      if (!res.body) throw new TicoApiError(0, 'network', 'The live connection had no body', { retryable: true });
      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      const frames = frameReader();
      for (;;) {
        const { value, done } = await quiet(reader.read());
        if (done) return;
        for (const frame of frames(decoder.decode(value, { stream: true }))) {
          await this.#take(frame, after);
          if (this.#stopped !== null) return;
        }
      }
    } finally {
      this.#closing.signal.removeEventListener('abort', close);
      abort.abort();
    }
  }

  async #take(frame: Frame, after: number | null): Promise<void> {
    if (frame.name === 'expired') return this.#host.sessionEnded('expired');
    const data = parse(frame.data) as Record<string, unknown> | undefined;
    const seq = frame.id ?? (typeof data?.seq === 'number' ? data.seq : null);
    if (frame.name === 'ready') {
      this.#link = 'live';
      if (after !== null) return this.#publish(); // resumed: `seq` is the log's end, not what this page has applied
      if (seq === null) throw new TicoApiError(0, 'network', 'The live stream did not say where it starts', { retryable: true });
      this.#received = seq;
      return this.#resync('initial');
    }
    if (frame.name === 'reset') {
      if (seq !== null) this.#received = seq; // it may be lower: a server restored from a backup
      return this.#resync('reset');
    }
    if (frame.id !== null) this.#received = Math.max(this.#received, frame.id);
    // Unreadable data cannot be applied, and asking for the change again would send the same.
    if (frame.name !== 'cursor' && !data) return this.#resync('reset');
    const item: Item =
      frame.name === 'cursor' ? { seq, event: null } : { seq: frame.id, event: { topic: frame.name, seq: frame.id, data: data ?? {} } };
    if (!this.#snapshot) return this.#apply(item);
    this.#buffer.push(item);
    if (this.#buffer.length > BUFFER_MAX) this.#resync('reset');
  }

  /** Load the page in full. What has arrived so far is in what the server answers from now on, so it is let go. */
  #resync(reason: 'initial' | 'reset'): void {
    if (this.#stopped !== null) return;
    this.#snapshot?.abort.abort();
    this.#buffer = [];
    this.#snapshot = { reason, seq: this.#received, loaded: false, abort: new AbortController() };
    this.#publish();
    void this.#load(this.#snapshot);
  }

  async #load(mine: Loading): Promise<void> {
    const { reason, seq, abort } = mine;
    const current = () => this.#snapshot === mine && this.#stopped === null;
    await this.#applying;
    let loaded = seq;
    for (let attempt = 0; ; attempt += 1) {
      if (!current()) return;
      try {
        const answer = await this.#options.onSnapshot({ reason, seq, signal: abort.signal });
        const newer = (answer as { snapshotSeq?: unknown } | null | undefined)?.snapshotSeq;
        if (typeof newer === 'number') loaded = Math.max(seq, newer);
        break;
      } catch (error) {
        if (!current()) return;
        if (error instanceof TicoApiError && forbidden(error) && this.#ended(error)) return;
        this.#report(error);
        const asked = (error instanceof TicoApiError && error.retryAfterMs) || 0;
        await sleep(Math.max(asked, wait(this.#host.backoff, attempt)), abort.signal).catch(() => undefined);
      }
    }
    if (!current()) return;
    this.#lastApplied = this.#floor = loaded;
    mine.loaded = true;
    for (let item = this.#buffer.shift(); item; item = this.#buffer.shift()) {
      await this.#apply(item);
      if (!current()) return;
    }
    this.#snapshot = null;
    this.#publish();
  }

  #apply(item: Item): Promise<void> {
    return (this.#applying = this.#applyOne(item));
  }

  async #applyOne({ seq, event }: Item): Promise<void> {
    if (this.#stopped !== null || (seq !== null && seq <= this.#floor)) return;
    const snapshot = this.#snapshot;
    if (event) {
      try {
        await this.#options.onEvent(event);
      } catch (error) {
        this.#report(error);
        if (this.#snapshot === snapshot) this.#resync('reset');
        return;
      }
    }
    // A reset that came meanwhile starts its own count.
    if (seq !== null && this.#snapshot === snapshot) this.#lastApplied = Math.max(this.#lastApplied ?? -1, seq);
  }

  /** Whether the subscription is over, ending it when `error` is a refusal that asking again will not change. */
  #ended(error: unknown): boolean {
    if (this.#stopped !== null) return true;
    if (!(error instanceof TicoApiError)) return false;
    if (error.status === 401) this.#host.sessionEnded('unauthorized');
    else if (forbidden(error)) this.#refused(error, 'forbidden');
    else if (error.status >= 400 && error.status < 500 && !error.retryable && ![408, 425, 429].includes(error.status)) {
      this.#refused(error, 'refused');
    } else return false;
    this.stop('signed-out'); // only a 401 gets here still open, when a newer session has replaced this one
    return true;
  }

  #refused(error: TicoApiError, reason: StopReason): void {
    this.#report(error);
    this.stop(reason);
  }

  #report(error: unknown): void {
    if (this.#stopped !== null) return;
    guarded(() => this.#options.onError?.(error instanceof Error ? error : new Error(String(error))));
  }

  #publish(): void {
    const loading = this.#snapshot && (this.#snapshot.reason === 'initial' ? 'seeding' : 'resync');
    const state = this.#stopped !== null ? 'stopped' : (loading ?? this.#link);
    if (state === this.#state) return;
    this.#state = state;
    guarded(() => this.#options.onStateChange?.(state, this.#stopped));
  }
}

function forbidden(error: TicoApiError): boolean {
  return error.status === 403 && !error.retryable;
}

/** The page's own callback: what it throws is its bug and must not stop the stream. */
function guarded(callback: () => void): void {
  try {
    callback();
  } catch (error) {
    console.error(error);
  }
}

/** Splits server-sent events, whatever pieces they arrive in. */
function frameReader(): (chunk: string) => Frame[] {
  let rest = '';
  let name = '';
  let id: number | null = null;
  let data: string[] = [];
  return (chunk) => {
    const frames: Frame[] = [];
    rest += chunk;
    // A \r at the end may be half of a \r\n: it waits for the next piece.
    const lines = rest.split(/\r\n|\n|\r(?!$)/);
    rest = lines.pop() ?? '';
    for (const line of lines) {
      if (line === '') {
        if (name) frames.push({ name, id, data: data.join('\n') });
        name = '';
        id = null;
        data = [];
        continue;
      }
      const colon = line.indexOf(':');
      const field = colon < 0 ? line : line.slice(0, colon);
      const value = colon < 0 ? '' : line.slice(colon + 1).replace(/^ /, '');
      if (field === 'event') name = value;
      else if (field === 'data') data.push(value);
      else if (field === 'id' && /^\d+$/.test(value)) id = Number(value);
    }
    return frames;
  };
}

/** A failed answer: its Problem, or a proxy's own plain one. */
function problem(res: Response, text: string, idempotencyKey: string | null): TicoApiError {
  const body = parse(text) as { error?: unknown } | null | undefined;
  // The task engine's refusals are flat: the code is `error` itself, with its detail beside it.
  const flat = typeof body?.error === 'string' ? { ...body, code: body.error, error: undefined } : body?.error;
  const { code, detail, retryable, ...extra } = (flat ?? {}) as Record<string, unknown>;
  // A browser lets a page on another origin read Retry-After only if the server exposes it; a 429 repeats it in the body.
  const retryAfterMs = retryAfter(res.headers.get('Retry-After')) ?? retryAfter(extra['retry_after']);
  const more = { retryAfterMs, idempotencyKey, extra };
  if (typeof code === 'string') {
    return new TicoApiError(res.status, code, typeof detail === 'string' ? detail : code, { ...more, retryable: retryable === true });
  }
  if (res.status === 503 && STARTING.test(text)) return new TicoApiError(503, 'starting', text.trim(), { ...more, retryable: true });
  if (res.status === 503 && STOPPED.test(text)) return new TicoApiError(503, 'stopped', text.trim(), more);
  return new TicoApiError(res.status, `http_${res.status}`, res.statusText || `HTTP ${res.status}`, { ...more, retryable: res.status >= 500 });
}

function retryAfter(value: unknown): number | null {
  if (value === null || value === undefined || value === '') return null;
  const seconds = Number(value);
  const ms = Number.isFinite(seconds) ? seconds * 1000 : Date.parse(String(value)) - Date.now();
  return ms >= 0 ? ms : null;
}

function signedOut(): TicoApiError {
  return new TicoApiError(401, 'signed_out', 'Sign in first');
}

function sessionChanged(idempotencyKey: string | null): TicoApiError {
  return new TicoApiError(0, 'session_changed', 'The session ended before this answer came, so it was dropped', { idempotencyKey });
}

/** Every operation in an API spec that can succeed, its path parameters unnamed. */
function working(spec: unknown): ReadonlySet<string> {
  const found = new Set<string>();
  const paths = (spec as { paths?: Record<string, Record<string, { responses?: object } | null>> } | null)?.paths ?? {};
  for (const [path, operations] of Object.entries(paths)) {
    for (const [method, operation] of Object.entries(operations)) {
      if (Object.keys(operation?.responses ?? {}).some((status) => /^2(\d\d|XX)$/i.test(status))) {
        found.add(unnamed(`${method.toUpperCase()} ${path}`));
      }
    }
  }
  return found;
}

function unnamed(operation: string): string {
  return operation.replace(/\{[^}]*\}/g, '{}');
}

function address(origin: string, path: string, query: Query = {}): string {
  // The session goes with every request, so the path may never name another host.
  if (!path.startsWith('/')) throw new TypeError(`A path starts with /: ${path}`);
  const url = new URL(origin + path);
  for (const [key, value] of Object.entries(query)) {
    for (const one of Array.isArray(value) ? value : [value]) {
      if (one !== null && one !== undefined) url.searchParams.append(key, String(one));
    }
  }
  return url.href;
}

function wait({ firstMs, maxMs }: Backoff, attempt: number): number {
  // Spread out, so the pages a restart dropped do not all come back at the same moment.
  return Math.min(maxMs, firstMs * 2 ** Math.min(attempt, 20) * (1 + Math.random() / 4));
}

function sleep(ms: number, signal?: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    const stop = () => {
      clearTimeout(timer);
      reject(signal?.reason);
    };
    const timer = setTimeout(() => {
      signal?.removeEventListener('abort', stop);
      resolve();
    }, ms);
    if (signal?.aborted) stop();
    else signal?.addEventListener('abort', stop, { once: true });
  });
}

function parse(text: string): unknown {
  try {
    return JSON.parse(text);
  } catch {
    return undefined;
  }
}

function base64url(bytes: Uint8Array): string {
  return btoa(String.fromCharCode(...bytes)).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

function inBrowser(): boolean {
  return (typeof window !== 'undefined' && typeof document !== 'undefined') || 'WorkerGlobalScope' in globalThis;
}

// sessionStorage: one tab, gone when it closes. A browser that blocks it keeps the session in memory.
function stored(key: string): string | null {
  try {
    return inBrowser() ? sessionStorage.getItem(key) : null;
  } catch {
    return null;
  }
}

function store(key: string, value: string | null): boolean {
  try {
    if (!inBrowser()) return false;
    if (value === null) sessionStorage.removeItem(key);
    else sessionStorage.setItem(key, value);
    return true;
  } catch {
    return false;
  }
}
