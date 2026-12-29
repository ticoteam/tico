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
    cache?: {
        maxEntries?: number;
        maxBytes?: number;
    } | undefined;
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
export declare class TicoApiError extends Error {
    readonly status: number;
    readonly code: string;
    readonly retryable: boolean;
    /** How long the server asked to wait. */
    readonly retryAfterMs: number | null;
    /** On a write that failed: pass it back as `idempotencyKey` to send the same write again without doing it twice. */
    readonly idempotencyKey: string | null;
    /** What the Problem carried beside its code and detail. */
    readonly extra: Record<string, unknown>;
    constructor(status: number, code: string, detail: string, more?: {
        retryable?: boolean;
        retryAfterMs?: number | null;
        idempotencyKey?: string | null;
        extra?: Record<string, unknown>;
    });
}
/** A write's answer, or a throw when a company rule held it: the server answers 200 but saved nothing. */
export declare function saved<T>(answer: T): T;
export declare class TicoClient {
    #private;
    /** The server's origin. */
    readonly url: string;
    constructor(options: TicoClientOptions);
    get signedIn(): boolean;
    /** Leave for Tico's sign-in. The person comes back to `next`, where `handleCallback` finishes it. */
    login(options?: LoginOptions): Promise<void>;
    /** Call once when the page loads, before `signedIn` is read. */
    handleCallback(): Promise<CallbackResult>;
    /** End the session here at once, then on the server. False when the server did not confirm: the session then lasts
        until it lapses or is ended on Tico's own page. */
    signOut(): Promise<boolean>;
    /** The owner token of a Tico on this computer that has no sign-in provider (TICO_AUTH_PROXY=none). Kept in memory
        only, and refused for any other server. */
    useLocalToken(token: string): void;
    get<T = unknown>(path: string, options?: RequestOptions): Promise<T>;
    post<T = unknown>(path: string, body?: unknown, options?: RequestOptions): Promise<T>;
    put<T = unknown>(path: string, body?: unknown, options?: RequestOptions): Promise<T>;
    patch<T = unknown>(path: string, body?: unknown, options?: RequestOptions): Promise<T>;
    delete<T = unknown>(path: string, options?: RequestOptions, body?: unknown): Promise<T>;
    /** A file's bytes. A plain link cannot fetch them: it carries no session. */
    download(path: string, options?: RequestOptions): Promise<Blob>;
    /** Whether this server has an operation, such as `has('GET /api/v2/tasks')`, so a page can hide what an older server
        lacks. Reads the server's API spec at the first call of a session. An operation that only refuses (a retired route
        that answers 410) counts as missing. */
    has(operation: string): Promise<boolean>;
    /** Follow changes. It reconnects by itself and misses nothing; it stops for good when the session ends or the server
        refuses it. Keep one open per page. */
    subscribe(options: SubscribeOptions): Subscription;
}
