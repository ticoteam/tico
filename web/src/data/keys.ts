// Query keys, shared by data/ and live/ so a live patch can find every query that holds a row.
// A key is [root, ...parts]; features build keys only in their queries.ts, from these.
/** A list's params as its key holds them: a boolean as the URL writes it ('true'), so a typed `brief: true` and the
    `brief: 'true'` these keys always held name one cache entry. Entry order is kept. */
const asWritten = (params: unknown): unknown =>
  params && typeof params === 'object' && !Array.isArray(params)
    ? Object.fromEntries(Object.entries(params).map(([k, v]) => [k, typeof v === 'boolean' ? String(v) : v]))
    : params;

export const keys = {
  me: () => ['me'] as const,
  directory: () => ['directory'] as const,
  groups: () => ['groups'] as const,
  team: {
    groups: () => ['team', 'groups'] as const,
    agents: () => ['team', 'agents'] as const,
    paidBy: () => ['team', 'paid-by'] as const,
  },
  tasks: {
    list: (params: unknown) => ['tasks', 'list', asWritten(params)] as const,
    /** Flow's lists (Needs you's Mine and All shelves), keyed like `list`. */
    flow: (params: unknown) => ['tasks', 'flow', asWritten(params)] as const,
    /** A shelf's count for its pill (one row read, with the server's total), keyed like `list`; never patched in
        place, read again on any task change but a status line (live/patch.ts). */
    shelfCount: (params: unknown) => ['tasks', 'shelf-count', asWritten(params)] as const,
    detail: (id: string) => ['tasks', 'detail', id] as const,
  },
  /** Where one email send is (its state, `send_after`, `finished_at`, `detail`): its tasks' rows on the stream carry it. */
  emailSend: (id: string) => ['email-send-state', id] as const,
  thread: {
    timeline: (id: string) => ['thread', id, 'timeline'] as const,
  },
  /** The Threads page: the list (one cache for every tab that shows it), one thread's view, Catch up. */
  threads: {
    list: () => ['threads', 'list'] as const,
    view: (id: string) => ['threads', 'view', id] as const,
    catchUp: () => ['threads', 'catch-up'] as const,
    /** A chat as an address names it (`agent:<id>`): the DM it opens (its `private` lookup under it). */
    chat: (chat: string) => ['threads', 'chat', chat] as const,
  },
} as const;
