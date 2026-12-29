// The one way the app talks to the server: same-origin cookie, JSON in and out, an Idempotency-Key on every write,
// retries through a restart, and refusals as typed errors. Only src/api, src/data, src/live and features' queries.ts may call it (lint).
import type { ApiOperations, Problem } from '@/api/schema';
import { newId } from '@/lib/ids';

/** A refusal or failure. `code` is the server's Problem code, `network` when nothing answered, `http_<status>` otherwise. */
export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly retryable: boolean;
  /** On a 401 with built-in sign-in: the login path. */
  readonly signIn: string | null;
  readonly extra: Record<string, unknown>;

  constructor(status: number, code: string, detail: string, retryable = false, signIn: string | null = null, extra: Record<string, unknown> = {}) {
    super(detail);
    this.name = 'ApiError';
    this.status = status;
    this.code = code;
    this.retryable = retryable;
    this.signIn = signIn;
    this.extra = extra;
  }
}

/** A write's answer, or a refusal with the hold's reason when a company rule held it: such a write saved nothing,
    though the server answers 200. */
export function saved<T>(answer: T): T {
  const held = (answer as { held?: { reason?: string; text?: string } | null } | null)?.held;
  if (held) throw new ApiError(409, 'held', held.reason || held.text || 'Held for review');
  return answer;
}

export type ApiPath = `/api/${string}`;
type Method = 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE';
export interface RequestOptions {
  signal?: AbortSignal;
  /** Pass the same key to resend a write that may have landed; a new one is made otherwise. A write given its key is
      also sent again through a restart or a dropped connection (RETRY_FOR_MS); one without is sent once. */
  idempotencyKey?: string;
  /** Send it once, retries or not: the caller has its own (the live stream's probe). */
  once?: boolean;
  /** Let the send outlive the page (fetch's keepalive): a beacon sent as the tab hides or closes. */
  keepalive?: boolean;
}

// The server tags a few reads every open page repeats (backend/json_response.py TAGGED) by their bytes. Their last
// answer is kept here by URL; asked again with its tag and unchanged, the server answers 304 with no body and the kept
// text is parsed again, so each caller still gets its own object. A 304 may carry a newer tag for the same answer (a
// task list's first part moves with any change elsewhere, backend/task_list_routes.py): that tag is kept, so the next
// read is the server's cheap 304. Bounded by count and bytes, oldest dropped first; one answer as big as a full task
// board is kept. Forgotten on a sign-out or any 401 (forgetTagged), so one person's answers never answer another's: an
// answer that lands after that is not kept.
const TAGGED_MAX = 64;
const TAGGED_MAX_BYTES = 12_000_000;
const TAGGED_ONE_MAX_BYTES = 3_000_000;
const tagged = new Map<string, { etag: string; text: string }>();
let taggedBytes = 0;
let taggedGeneration = 0;

function untag(url: string): void {
  const held = tagged.get(url);
  if (!held) return;
  taggedBytes -= held.text.length;
  tagged.delete(url);
}

function keepTagged(url: string, etag: string, text: string): void {
  untag(url);
  if (text.length > TAGGED_ONE_MAX_BYTES) return;
  tagged.set(url, { etag, text });
  taggedBytes += text.length;
  for (const [oldest] of tagged) {
    if (tagged.size <= TAGGED_MAX && taggedBytes <= TAGGED_MAX_BYTES) break;
    untag(oldest);
  }
}

/** Drop every kept tagged answer: a sign-out, or the session gone (data/held.ts). */
export function forgetTagged(): void {
  tagged.clear();
  taggedBytes = 0;
  taggedGeneration += 1;
}

// A restart (an update, a deploy) answers 503 "Tico is starting" from the proxy for about 30 s, and a dropped
// connection answers nothing. A read, and a write whose caller passed its Idempotency-Key (the server keeps the first
// answer under it, so a resend lands once), are sent again until RETRY_FOR_MS has passed; a write without one is not,
// since it may have landed. Reads also retry gateway errors (502 and 504). Waits grow from RETRY_FIRST_MS to RETRY_MAX_MS,
// or follow the answer's Retry-After.
// Too many requests at once or this minute (429, backend/fair_share.py) is sent again the same way, but only when the
// answer says how long to wait and that ends inside RETRY_FOR_MS, and never sooner than it says: a limit with no
// Retry-After (an hour's, a day's, "answer them first") would only refuse again.
export const RETRY_FOR_MS = 60_000;
const RETRY_FIRST_MS = 500;
const RETRY_MAX_MS = 5_000;
const retryJitter = (ms: number, floor = 0.75) => Math.round(ms * (floor + Math.random() * (1.25 - floor)));
const STARTING = /^Tico is starting/;
const STOPPED = /^This Tico company is stopped/;

async function request<T>(method: Method, path: ApiPath, body?: unknown, opts: RequestOptions = {}): Promise<T> {
  const headers = new Headers({ Accept: 'application/json' });
  let payload: BodyInit | undefined;
  if (body instanceof FormData || body instanceof Blob) payload = body;
  else if (body !== undefined) {
    headers.set('Content-Type', 'application/json');
    payload = JSON.stringify(body);
  }
  if (method !== 'GET') headers.set('Idempotency-Key', opts.idempotencyKey ?? newId());
  const resend = !opts.once && (method === 'GET' || opts.idempotencyKey !== undefined);
  const until = Date.now() + RETRY_FOR_MS;
  const kept = method === 'GET' ? tagged.get(path) : undefined;
  if (kept) headers.set('If-None-Match', kept.etag);
  const generation = taggedGeneration;

  for (let wait = RETRY_FIRST_MS; ; wait = Math.min(wait * 2, RETRY_MAX_MS)) {
    // Null when nothing answered (a drop, the server down with no proxy holding it).
    let res: Response | null;
    try {
      // no-store: the browser keeps no copy of its own, so a 304 for the tag sent above reaches this code as one
      res = await fetch(path, {
        method,
        headers,
        body: payload ?? null,
        credentials: 'same-origin',
        signal: opts.signal ?? null,
        cache: 'no-store',
        ...(opts.keepalive && { keepalive: true }),
      });
    } catch (err) {
      if (err instanceof DOMException && err.name === 'AbortError') throw err;
      res = null;
    }
    if (res !== null && (res.ok || res.status === 304)) noteReachable();
    if (res?.status === 304 && kept) {
      // kept again as the newest, so a read every page repeats is the last to be dropped
      if (generation === taggedGeneration) keepTagged(path, res.headers.get('ETag') ?? kept.etag, kept.text);
      return JSON.parse(kept.text) as T;
    }
    if (res?.ok) {
      if (res.status === 204) return undefined as T;
      const type = res.headers.get('Content-Type') ?? '';
      if (!type.includes('json')) return (await res.text()) as T;
      const etag = method === 'GET' ? res.headers.get('ETag') : null;
      if (!etag) return (await res.json()) as T;
      const text = await res.text();
      const value = JSON.parse(text) as T;
      if (generation === taggedGeneration) keepTagged(path, etag, text);
      return value;
    }
    if (res?.status === 401) forgetTagged();
    const failed = res === null ? new ApiError(0, 'network', 'The server did not answer', true) : await toError(res);
    // Offline by the browser's word: the write's own holding (data/held.ts) takes over at once.
    // A missing file needs storage to be restored. Let the viewer show the failure while other reads keep retrying through a restart.
    const storageRead = method === 'GET' && failed.code === 'blob_storage';
    const gatewayRead = method === 'GET' && (failed.status === 502 || failed.status === 504);
    const hint = res && retryAfter(res);
    const limited = failed.status === 429 && hint !== null;
    const again = failed.status === 0 ? navigator.onLine !== false : (failed.status === 503 || gatewayRead || limited) && failed.retryable && !storageRead;
    const base = Math.min(hint ?? wait, RETRY_MAX_MS * 2);
    // Spread concurrent retries across a ±25% window (1.0..1.25x for explicit server Retry-After so we never
    // undercut the server's minimum wait) to avoid lockstep herds during restarts.
    const pause = limited ? Math.max(hint, Math.min(retryJitter(hint, 1), until - Date.now())) : Math.min(retryJitter(base, hint ? 1 : 0.75), RETRY_MAX_MS * 2);
    if (!resend || !again || Date.now() + pause > until) throw gaveUp(failed, resend && again);
    await sleep(pause, opts.signal);
  }
}

/** The last failure, said plainly when it was a restart or a drop that outlasted the retries. */
function gaveUp(err: ApiError, retried: boolean): ApiError {
  if (!retried) return err;
  if (err.code === 'starting') return new ApiError(503, 'starting', 'Tico is restarting and did not come back in time. Try again in a minute.', true);
  if (err.status === 0) return new ApiError(0, 'network', 'The server did not answer for a minute. Check the connection and try again.', true);
  return err;
}

function retryAfter(res: Response): number | null {
  const s = Number(res.headers.get('Retry-After'));
  return Number.isFinite(s) && s > 0 ? s * 1000 : null;
}

function sleep(ms: number, signal?: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) return reject(new DOMException('Aborted', 'AbortError'));
    const done = () => {
      signal?.removeEventListener('abort', stop);
      resolve();
    };
    const timer = setTimeout(done, ms);
    function stop() {
      clearTimeout(timer);
      reject(new DOMException('Aborted', 'AbortError'));
    }
    signal?.addEventListener('abort', stop, { once: true });
  });
}

/** A read made outside `api` (a file's own bytes) that got no answer: nothing answered, or the answer broke off on the
    way (fetch, or reading its body, threw). Failed as `api`'s own reads fail (status 0, read again by itself); a
    caller's abort stays an abort. */
export async function answered<T>(read: Promise<T>, signal?: AbortSignal | null): Promise<T> {
  try {
    return await read;
  } catch (err) {
    if (signal?.aborted || (err instanceof DOMException && err.name === 'AbortError')) throw err;
    throw new ApiError(0, 'network', 'The server did not answer', true);
  }
}

/** A failed answer as an ApiError: its Problem, or the proxies' own plain answers (a restart, a stopped company). */
export async function toError(res: Response): Promise<ApiError> {
  const text = await res.text().catch(() => '');
  let problem: Problem['error'] | undefined;
  try {
    const body = JSON.parse(text) as { error?: Problem['error'] | string } | null;
    if (typeof body?.error === 'string') {
      // The task engine's refusal is flat (backend/request_guard.py, a `task_*` code): the code is `error` itself, and
      // its detail and what it carries (approval, missing, version) sit beside it.
      const { error: code, ...beside } = body as Record<string, unknown> & { error: string };
      problem = { ...beside, code } as Problem['error'];
    } else problem = body?.error;
  } catch {
    // not JSON: a proxy or a crash page
  }
  if (!problem?.code) {
    // The proxies' own plain answers (backend/caddy_assets.py, setup/cell.py HOLD_BODY): a restart, or a stopped company.
    if (res.status === 503 && STARTING.test(text)) return new ApiError(503, 'starting', text.trim(), true);
    if (res.status === 503 && STOPPED.test(text)) return new ApiError(503, 'stopped', text.trim(), false);
    return new ApiError(res.status, `http_${res.status}`, res.statusText, res.status >= 500);
  }
  const { code, detail, retryable, sign_in, ...extra } = problem;
  return new ApiError(res.status, code, detail, retryable ?? false, sign_in ?? null, extra);
}

const reachableListeners = new Set<() => void>();

/** Subscribe to any real HTTP answer from the server (used by live/stream.ts to heal a stuck offline state). */
export function onApiReachable(fn: () => void): () => void {
  reachableListeners.add(fn);
  return () => void reachableListeners.delete(fn);
}

function noteReachable(): void {
  for (const fn of [...reachableListeners]) fn();
}

export const api = {
  get: <T>(path: ApiPath, opts?: RequestOptions) => request<T>('GET', path, undefined, opts),
  post: <T>(path: ApiPath, body?: unknown, opts?: RequestOptions) => request<T>('POST', path, body, opts),
  put: <T>(path: ApiPath, body?: unknown, opts?: RequestOptions) => request<T>('PUT', path, body, opts),
  patch: <T>(path: ApiPath, body?: unknown, opts?: RequestOptions) => request<T>('PATCH', path, body, opts),
  /** `body` only for the few routes that take one on DELETE (the server answers 422 without it). */
  delete: <T>(path: ApiPath, opts?: RequestOptions, body?: unknown) => request<T>('DELETE', path, body, opts),
};

/* Typed operations. `operation('PATCH /api/v2/groups/{gid}', { path: { gid }, body: { lead } }, { idempotencyKey })`
   is `api.patch` with the OpenAPI v2 spec's types checked by tsc: a path or method the API does not have, a missing or
   wrong path or query parameter, a body field it does not take, or a use of a field its answer does not have fails
   `npm run typecheck`. A path part is encoded, so pass it raw. One call names one operation (a union of names is
   refused). Only routes that carry JSON (or a form) are in ApiOperations: a stream, file bytes, an image, CSV or HTML
   keep their own reads.
   The types are ApiOperations in schema.d.ts (scripts/gen_ui_types.py, from backend/openapi_v2.py). The call goes
   through `request`, so the caller still owns its Idempotency-Key, its abort signal and `once`, and retries are the
   same; caching, optimistic writes and the live stream's invalidation stay with src/data (`write`, query keys).
   New calls use it, and a feature moves to it when it is next touched (the Team chart's groups were first:
   features/company/queries.ts). `api.get<T>` stays for a route outside the spec. */

export type OperationName = keyof ApiOperations;
type Empty = Record<never, never>;
type PathInput<O extends ApiOperations[OperationName]> = [O['path']] extends [never] ? { path?: never } : { path: O['path'] };
type QueryInput<O extends ApiOperations[OperationName]> = [O['query']] extends [never]
  ? { query?: never }
  : Empty extends O['query']
    ? { query?: O['query'] }
    : { query: O['query'] };
type BodyInput<O extends ApiOperations[OperationName]> = [O['body']] extends [never]
  ? { body?: never }
  : O['bodyRequired'] extends true
    ? { body: O['body'] }
    : { body?: O['body'] };
/** What one operation takes: its path parameters, its query and its body, each only where the spec has one. */
export type OperationInput<K extends OperationName> = PathInput<ApiOperations[K]> & QueryInput<ApiOperations[K]> & BodyInput<ApiOperations[K]>;
/** What one operation answers (`void` for an empty answer, `string` for a stream or file). */
export type OperationAnswer<K extends OperationName> = ApiOperations[K]['response'];
/** True for a union of names: its input types would mix, so one call could send one operation's input to another. */
type Several<K, All = K> = K extends unknown ? ([All] extends [K] ? false : true) : never;
type OperationArgs<K extends OperationName> = [Several<K>] extends [false]
  ? Empty extends OperationInput<K>
    ? [input?: OperationInput<K>, opts?: RequestOptions]
    : [input: OperationInput<K>, opts?: RequestOptions]
  : [one_operation_per_call: never];

/** The URL for one call: each `{name}` from `path`, encoded, then the query's set values in the order given (a list
    as the key repeated; undefined and null left out). */
function operationUrl(template: string, path: Record<string, string | number> = {}, query: Record<string, unknown> = {}): ApiPath {
  const filled = template.replace(/\{([^}]+)\}/g, (_, name: string) => {
    const value = path[name];
    if (value === undefined) throw new Error(`${template} needs ${name}`);
    return encodeURIComponent(String(value));
  });
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(query)) {
    for (const one of Array.isArray(value) ? value : [value]) if (one !== undefined && one !== null) search.append(key, String(one));
  }
  const text = search.toString();
  return (text ? `${filled}?${text}` : filled) as ApiPath;
}

/** One typed call by its "METHOD /path" in the OpenAPI v2 spec. */
export function operation<K extends OperationName>(name: K, ...[input, opts]: OperationArgs<K>): Promise<OperationAnswer<K>> {
  const space = name.indexOf(' ');
  const method = name.slice(0, space) as Method;
  const given = (input ?? {}) as { path?: Record<string, string | number>; query?: Record<string, unknown>; body?: unknown };
  return request<OperationAnswer<K>>(method, operationUrl(name.slice(space + 1), given.path, given.query), given.body, opts);
}
