import { queryOptions } from '@tanstack/react-query';
import { ApiError, api } from '@/api/client';
import { meQuery, queryClient, quietRoot, write } from '@/data';
import { browserFailures } from './failures';

/* Tico support (backend/modules/support/support.py): the person's tickets, drawn as one conversation. A message goes to the newest
   ticket still open, or starts a new one; the person never sees a ticket. Replies come from Tico support's own server,
   which only a refresh asks, so nothing on the stream carries them: the chat asks while it is open (refreshQuery). */
quietRoot('support');
// These routes are outside the v2 contract (no api_v2 mark in backend/modules/support/support.py or backend/account_routes.py): they stay on `api`.

const enc = encodeURIComponent;

/* Images on a message (backend/modules/support/support.py clean_images): the four types, each at most 5 MiB, 4 to a
   message. Anything else is refused before it is sent, with IMAGES_NOTE near the box. */
export const IMAGE_TYPES = ['image/png', 'image/jpeg', 'image/webp', 'image/gif'] as const;
export type ImageType = (typeof IMAGE_TYPES)[number];
export const MAX_IMAGE_BYTES = 5 * 1024 * 1024;
export const MAX_IMAGES = 4;
export const IMAGES_NOTE = 'Images only: PNG, JPEG, WebP or GIF, up to 4 of 5 MB each';
/** A new conversation's words when it was only images: Tico support files a ticket in words, its images after. */
export const IMAGE_ONLY = 'Image attached';
/** The longest name an image is sent with (support.py MAX_IMAGE_NAME). */
const MAX_IMAGE_NAME = 200;

/** An image as Tico support keeps it: its id names it on the image route (imageSrc). */
export interface SupportImage {
  id: string;
  name: string;
  type: string;
  size: number;
}

/** An image as it is sent: base64 in `data`. */
export interface ImageUpload {
  name: string;
  type: ImageType;
  data: string;
}

const isImage = (f: File) => (IMAGE_TYPES as readonly string[]).includes(f.type) && f.size > 0 && f.size <= MAX_IMAGE_BYTES;

/** `adding` after `current`: only images within the limits join; `refused` says whether anything was left out. */
export function takeImages(current: readonly File[], adding: readonly File[]): { files: File[]; refused: boolean } {
  const files = [...current];
  let refused = false;
  for (const f of adding) {
    if (isImage(f) && files.length < MAX_IMAGES) files.push(f);
    else refused = true;
  }
  return { files, refused };
}

/** The files as they are sent: each read as base64. */
export function readImages(files: readonly File[]): Promise<ImageUpload[]> {
  return Promise.all(
    files.map(
      (f) =>
        new Promise<ImageUpload>((resolve, reject) => {
          const reader = new FileReader();
          reader.onload = () => resolve({ name: (f.name || 'image').slice(0, MAX_IMAGE_NAME), type: f.type as ImageType, data: String(reader.result).slice(String(reader.result).indexOf(',') + 1) });
          reader.onerror = () => reject(reader.error ?? new Error('Could not read the image'));
          reader.readAsDataURL(f);
        }),
    ),
  );
}

/** Where a kept image is read: the server fetches it from Tico support for the ticket's owner only. */
export const imageSrc = (ticket: string, image: string) => `/api/v2/support/tickets/${enc(ticket)}/images/${enc(image)}` as const;

export interface SupportMessage {
  id: number | string;
  from: 'person' | 'staff';
  /** A staff reply's writer as Tico support marks it; none when it didn't (an older reply). */
  by?: 'ai' | 'human';
  body: string;
  created_at: string;
  has_diagnostics?: boolean;
  images?: SupportImage[];
  /** Local only: a send not answered yet, or refused. */
  pending?: 'sending' | 'failed';
  /** Local only: what a Retry sends again with. */
  retry?: Retry;
}

export interface SupportTicket {
  id: string;
  /** open, answered, closed, gone (deleted at Tico support). */
  status: string;
  /** The ticket's first message, the person's. */
  message: string;
  created_at: string;
  unread?: number;
  sent?: { diagnostics?: unknown };
  /** The opening message's images. */
  images?: SupportImage[];
  messages?: SupportMessage[];
  pending?: 'sending' | 'failed';
  retry?: Retry;
}

export interface SupportList {
  /** false: this server lets no messages out (demo, rehearsal, support turned off). */
  enabled: boolean;
  tickets: SupportTicket[];
  unread: number;
  refresh_failed?: boolean;
}

/** GET /api/v2/support/compose: the reply email a new ticket carries, and this install's version. */
export interface SupportCompose {
  email: string;
  version: string;
  install_id: string;
}

/** A diagnostics preview: kept by the server under `id` for a few minutes; `text` is exactly what goes. */
export interface DiagnosticsBundle {
  id: string;
  text: string;
  bytes: number;
}

/** Where a message goes: a ticket, the newest open one, or a new one. */
export type To = string | 'latest' | 'new';

export interface Retry {
  to: To;
  key: string;
  diagnostics?: string;
  edited?: string;
  /** Sent again as they were; shown from here while the message is not delivered. */
  images?: ImageUpload[];
}

// ---------------------------------------------------------------- reads

const TICKETS = ['support', 'tickets'] as const;
const readTickets = async ({ signal }: { signal: AbortSignal }) => {
  const next = await api.get<SupportList>('/api/v2/support/tickets', { signal });
  return keepPending(next, queryClient.getQueryData<SupportList>(TICKETS));
};

export const ticketsQuery = queryOptions({ queryKey: TICKETS, queryFn: readTickets });

/** The replies from Tico support the person has not read: the menu's "?" can carry a mark. */
export const supportUnreadQuery = queryOptions({
  queryKey: TICKETS,
  queryFn: readTickets,
  select: (d: SupportList) => (d.enabled ? d.unread : 0),
});

/** Filed, and neither closed nor gone: a message to it is a follow-up. */
export const isOpen = (t: SupportTicket) => !t.pending && t.status !== 'closed' && t.status !== 'gone';
const lastAt = (t: SupportTicket) => Date.parse(t.messages?.at(-1)?.created_at ?? t.created_at) || 0;

/** The ticket written on most recently that is still open (none: the next message starts one). */
export function latestOpen(list: SupportList | undefined): SupportTicket | undefined {
  return [...(list?.tickets ?? [])].filter(isOpen).sort((a, b) => lastAt(b) - lastAt(a))[0];
}

/* A read that lands while a send is on its way must not wipe the row it shows. */
function keepPending(next: SupportList, held: SupportList | undefined): SupportList {
  if (!held) return next;
  const tmpTickets = held.tickets.filter((t) => t.pending);
  const tickets = next.tickets.map((t) => withPending(t, held.tickets.find((h) => h.id === t.id)));
  return { ...next, tickets: [...tmpTickets, ...tickets] };
}

function withPending(ticket: SupportTicket, previous: SupportTicket | undefined): SupportTicket {
  const pending = previous?.messages?.filter((m) => m.pending) ?? [];
  return pending.length ? { ...ticket, messages: [...(ticket.messages ?? []), ...pending] } : ticket;
}

/** How often the open chat asks for replies: sooner while the person's newest message waits for one. HQ answers a ticket
    in view at most every 30 seconds (backend/modules/support/support.py FRESH_S). */
export const refreshEvery = (waiting: boolean) => (waiting ? 15_000 : 60_000);

/** While the chat is open: ask Tico support for replies (the ticket in view first) and keep the answer as the list. */
export const refreshQuery = queryOptions({
  queryKey: ['support', 'refresh'] as const,
  queryFn: async () => {
    const shown = latestOpen(queryClient.getQueryData(ticketsQuery.queryKey))?.id;
    const next = await api.post<SupportList>('/api/v2/support/tickets/refresh', shown ? { ticket: shown } : undefined);
    queryClient.setQueryData(ticketsQuery.queryKey, (held: SupportList | undefined) => keepPending(next, held));
    return { failed: next.refresh_failed === true };
  },
  refetchInterval: refreshEvery(false),
  refetchIntervalInBackground: false,
  retry: false,
});

export const composeQuery = queryOptions({
  queryKey: ['support', 'compose'] as const,
  queryFn: ({ signal }) => api.get<SupportCompose>('/api/v2/support/compose', { signal }),
  staleTime: Infinity,
});

/** `hours` of each computer's performance go with it (0: none). Built fresh each time it is opened. */
export const diagnosticsQuery = (hours: number) =>
  queryOptions({
    queryKey: ['support', 'diagnostics', hours] as const,
    // What failed in this browser goes with it when anything did (POST capture); otherwise the plain read.
    queryFn: ({ signal }) => {
      const browser = browserFailures();
      return browser.length
        ? api.post<DiagnosticsBundle>('/api/v2/support/diagnostics/capture', { browser, performance_hours: hours }, { signal })
        : api.get<DiagnosticsBundle>(`/api/v2/support/diagnostics?performance_hours=${hours}`, { signal });
    },
    staleTime: Infinity,
    gcTime: 0,
    retry: false,
  });

// ---------------------------------------------------------------- writes

const sum = (tickets: SupportTicket[]) => tickets.reduce((n, t) => n + (t.unread ?? 0), 0);

/** Without the local row a send left (a retry puts it back fresh). */
function dropRow(v: SupportList, rowId: string): SupportList {
  return {
    ...v,
    tickets: v.tickets
      .filter((t) => t.id !== rowId)
      .map((t) => (t.messages?.some((m) => m.id === rowId) ? { ...t, messages: t.messages.filter((m) => m.id !== rowId) } : t)),
  };
}

function markRow(v: SupportList, rowId: string, pending: 'failed'): SupportList {
  return {
    ...v,
    tickets: v.tickets.map((t) =>
      t.id === rowId ? { ...t, pending } : { ...t, messages: t.messages?.map((m) => (m.id === rowId ? { ...m, pending } : m)) },
    ),
  };
}

/* Tico support refuses a follow-up to a ticket that is full, closed or gone: the same message starts a new one, once. */
const refused = (e: unknown) =>
  e instanceof ApiError && (e.status === 404 || (e.status === 409 && (e.code === 'support_closed' || e.code === 'http_409')));

export interface Send {
  message: string;
  to: To;
  /** The send's own key: a retry after a lost answer repeats it, so nothing lands twice. */
  key: string;
  /** A reviewed diagnostics preview's id. */
  diagnostics?: string;
  /** The preview's text as the person edited it: checked and redacted again by the server before it goes. */
  edited?: string;
  /** The images the person attached, as base64. */
  images?: ImageUpload[];
}

interface Sent {
  ticket: SupportTicket;
  /** The ticket a refused follow-up was meant for: closed now. */
  closed?: string;
  /** A new ticket was filed: its images, if any, go after it. */
  made?: boolean;
}

/* What the person reads under the box: a refusal goes on as the server's own error (the action layer reads its words,
   filtered), a failed server as "could not reach". */
function said(e: unknown): unknown {
  if (e instanceof ApiError && e.status >= 400 && e.status < 500) return e;
  if (e instanceof ApiError) return Object.assign(new Error('Could not reach Tico support'), { code: 'unreachable: Could not reach Tico support' });
  return e;
}

/** A message to Tico support: shown at once, sent after; refused, it stays in the list as not sent, with Retry.
    Tico support files a new ticket in words only (docs/support.md): its images follow at once as a message of their
    own, under the send's key and `-images`. When only they fail, the ticket stands and they wait as not sent, with a
    Retry that sends them alone; the error's code starts `images_unsent`. */
export function sendToSupport(o: Send): Promise<Sent> {
  return sendOnce(o).then(
    async (sent) => {
      if (!sent.made || !o.images?.length) return sent;
      try {
        return await sendOnce({ message: '', to: sent.ticket.id, key: `${o.key}-images`.slice(0, 200), images: o.images });
      } catch (e) {
        const why = said(e);
        const reason = (why instanceof Error && why.message) || 'Try again';
        throw Object.assign(new Error('Images not sent'), { code: `images_unsent: ${reason}` });
      }
    },
    (e: unknown) => Promise.reject(said(e)),
  );
}

function sendOnce({ message, to, key, diagnostics, edited, images }: Send): Promise<Sent> {
  const held = queryClient.getQueryData(ticketsQuery.queryKey);
  const target = to === 'new' ? '' : to === 'latest' ? (latestOpen(held)?.id ?? '') : to;
  const row = `tmp:${key}`;
  const at = new Date().toISOString();
  const retry: Retry = { to: target || 'new', key, ...(diagnostics && { diagnostics }), ...(edited !== undefined && { edited }), ...(images?.length && { images }) };
  const withImages = images?.length ? { images } : {};
  // a new ticket is never only images: these words go first, the images after (sendToSupport)
  const opening = message || IMAGE_ONLY;
  return write<Sent>({
    key: ticketsQuery.queryKey,
    optimistic: (v: SupportList | undefined) => {
      const base = dropRow(v ?? { enabled: true, tickets: [], unread: 0 }, row);
      if (!target) {
        const t: SupportTicket = { id: row, status: 'open', message: opening, created_at: at, messages: [], pending: 'sending', retry, ...(diagnostics && { sent: { diagnostics: true } }) };
        return { ...base, tickets: [t, ...base.tickets] };
      }
      const m: SupportMessage = { id: row, from: 'person', body: message, created_at: at, pending: 'sending', retry, has_diagnostics: !!diagnostics };
      return { ...base, tickets: base.tickets.map((t) => (t.id === target ? { ...t, messages: [...(t.messages ?? []), m] } : t)) };
    },
    send: async () => {
      let attach = diagnostics ?? '';
      if (attach && edited !== undefined) attach = (await api.post<DiagnosticsBundle>('/api/v2/support/diagnostics', { id: attach, text: edited })).id;
      const fresh = (k: string) => {
        const email = queryClient.getQueryData(composeQuery.queryKey)?.email || queryClient.getQueryData(meQuery.queryKey)?.email || '';
        return api.post<SupportTicket>('/api/v2/support/tickets', { message: opening, email, include_ids: true, diagnostics: attach }, { idempotencyKey: k });
      };
      if (!target) return { ticket: await fresh(key), made: true };
      try {
        return { ticket: await api.post<SupportTicket>(`/api/v2/support/tickets/${enc(target)}/messages`, { message, diagnostics: attach, ...withImages }, { idempotencyKey: key }) };
      } catch (e) {
        if (!refused(e)) throw e;
        return { ticket: await fresh(`${key}-new`.slice(0, 200)), closed: target, made: true };
      }
    },
    settle: (v: SupportList | undefined, { ticket, closed }: Sent) => {
      if (!v) return v;
      const remaining = dropRow(v, row).tickets;
      const rest = remaining.filter((t) => t.id !== ticket.id).map((t) => (t.id === closed ? { ...t, status: 'closed' } : t));
      const tickets = [withPending(ticket, remaining.find((t) => t.id === ticket.id)), ...rest];
      return { ...v, tickets, unread: sum(tickets) };
    },
    revert: (v: SupportList | undefined) => v && markRow(v, row, 'failed'),
  });
}

/** A send that failed before it was ever sent again is dropped from the list: its words and images went back to the box. */
export function forgetUnsent(key: string) {
  queryClient.setQueryData<SupportList>(ticketsQuery.queryKey, (v) => v && dropRow(v, `tmp:${key}`));
}

/** Every reply on a ticket read: the chat shows them all. */
export function markTicketRead(ticket: string) {
  return write<SupportTicket>({
    key: ticketsQuery.queryKey,
    optimistic: (v: SupportList | undefined) => {
      if (!v) return v;
      const tickets = v.tickets.map((t) => (t.id === ticket ? { ...t, unread: 0 } : t));
      return { ...v, tickets, unread: sum(tickets) };
    },
    send: (idempotencyKey) => api.post<SupportTicket>(`/api/v2/support/tickets/${enc(ticket)}/read`, undefined, { idempotencyKey }),
    settle: (v: SupportList | undefined, answer: SupportTicket) => {
      if (!v) return v;
      const tickets = v.tickets.map((t) => (t.id === answer.id ? { ...answer, messages: [...(answer.messages ?? []), ...(t.messages?.filter((m) => m.pending) ?? [])] } : t));
      return { ...v, tickets, unread: sum(tickets) };
    },
  });
}

/** Delete every one of the person's tickets, here and at Tico support. The list holds at most 50: delete and list
    again until it comes back empty. */
export function deleteHistory() {
  return write<void>({
    key: ticketsQuery.queryKey,
    optimistic: (v: SupportList | undefined) => v && { ...v, tickets: [], unread: 0 },
    send: async () => {
      let left = (await api.get<SupportList>('/api/v2/support/tickets')).tickets;
      for (let round = 0; round < 20 && left.length; round++) {
        for (const t of left) {
          await api.delete(`/api/v2/support/tickets/${enc(t.id)}`).catch((e: unknown) => {
            if (!(e instanceof ApiError && e.status === 404)) throw e;
          });
        }
        left = (await api.get<SupportList>('/api/v2/support/tickets')).tickets;
      }
      if (left.length) throw new Error(`${left.length} ${left.length === 1 ? 'conversation' : 'conversations'} could not be deleted. Try again.`);
    },
  });
}

/** The install's error-reporting settings (backend/observability.py browser_config): empty when reporting is off, the
    caller is not a person, or the server did not answer through a restart (the client's own retries). */
export async function observabilityConfig(): Promise<Record<string, unknown>> {
  try {
    const config = await api.get<unknown>('/api/v2/observability');
    return config && typeof config === 'object' ? (config as Record<string, unknown>) : {};
  } catch {
    return {};
  }
}
