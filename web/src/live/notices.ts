import { hashKey } from '@tanstack/react-query';
import { api } from '@/api/client';
import type { CallRinging, NeedsYou, NeedsYouItem } from '@/api/schema';
import { onConnectionStatus } from '@/data/held';
import { needsWaits } from '@/data/needs';
import { keys } from '@/data/keys';
import { canPush, clearPushed, pushed, takePush } from '@/data/push';
import { queryClient } from '@/data/query-client';
import type { Directory } from '@/data/directory';
import { mayNotify, notify } from '@/desktop/notify';
import { onPatchReset, onTopic } from './patch';

/* System notifications for what the old app notified (ui/app/needs-you.ts, ui/app/call-ring.ts): a new ask of the
   person (an OK, never an @: docs/dev/pipelines-v3.md) when they turned notifications on, and a call
   ringing them. Only while the page is out of sight, never for the person's own doing, at most one per item. */

/** The Needs-you kinds that ask the person something. */
const ASKS = new Set<NeedsYouItem['kind']>(['ask']);
/** Item ids remembered per person, shared with the old app's tabs (same key), so a reload or a second tab is quiet. */
const MEMORY = 200;
const memoryKey = (who: string) => 'tico.notified.' + who.slice(who.indexOf(':') + 1);

function recall(who: string): string[] {
  try {
    const v: unknown = JSON.parse(localStorage.getItem(memoryKey(who)) || '[]');
    return Array.isArray(v) ? v.map(String) : [];
  } catch {
    return [];
  }
}
function remember(who: string, ids: readonly string[]): void {
  const held = recall(who);
  const next = [...new Set([...held, ...ids])].slice(-MEMORY);
  if (next.length === held.length && next.every((id, i) => id === held[i])) return;
  try {
    localStorage.setItem(memoryKey(who), JSON.stringify(next));
  } catch {
    /* a private window: notify without memory */
  }
}

const myId = () => (queryClient.getQueryData(keys.me()) as { id: string } | undefined)?.id;
const nameOf = (actor: string) => (queryClient.getQueryData(keys.directory()) as Directory | undefined)?.byId[actor]?.name;

/** The person's own switch (POST /api/v2/humans/{id} notify_browser), read from the list Settings reads and writes,
    so turning it there counts here at once. */
const humans = {
  queryKey: ['settings', 'humans'],
  queryFn: async ({ signal }: { signal: AbortSignal }) =>
    (await api.get<{ people?: { id: string; notify_browser?: boolean }[] }>('/api/humans', { signal })).people ?? [],
};
const turnedOn = async (who: string) =>
  (await queryClient.ensureQueryData(humans)).find((p) => p.id === who.slice(who.indexOf(':') + 1))?.notify_browser === true;

/** Where a click on an ask goes: its task, else its thread, else Tasks (Needs you on top). */
function askAddress(it: NeedsYouItem): string {
  if (it.task) return `/task/${it.task.number ?? encodeURIComponent(it.task.id)}`;
  const room = it.conversation_id;
  return room ? `/threads/${encodeURIComponent(room)}` : '/tasks';
}
const ownAsk = (it: NeedsYouItem, who: string) => it.ask?.asked_by === who || it.from_id === who;

// ---------------------------------------------------------------- asks (the `needs` topic, `needs=changes`)

let seeded = false;
let queue = Promise.resolve();
let noticeGen = 0;
let resetAt = 0;

/** How long a seed another tab of this browser made still counts while it goes on remembering: past it, a tab seeds
    again (what waited while no tab was open is then remembered too). */
const SEED_FRESH_MS = 30 * 60_000;
const seedKey = (who: string) => 'tico.notified.seed.' + who.slice(who.indexOf(':') + 1);
const versionKey = (who: string) => 'tico.notified.ver.' + who.slice(who.indexOf(':') + 1);

function seenVersion(who: string): string | null {
  try {
    return localStorage.getItem(versionKey(who));
  } catch {
    return null;
  }
}
function markVersion(who: string, version: string): void {
  try {
    localStorage.setItem(versionKey(who), version);
  } catch {
    /* a private window: each tab checks for itself */
  }
}

/** Whether a seeded tab of this browser remembered what moved lately: its memory (shared, `recall`) already holds what
    waited, so this tab reads no list of its own. */
function seedFresh(who: string): boolean {
  try {
    const at = Number(localStorage.getItem(seedKey(who)));
    return Number.isFinite(at) && at > 0 && Date.now() - at < SEED_FRESH_MS;
  } catch {
    return false;
  }
}
function markSeed(who: string): void {
  try {
    localStorage.setItem(seedKey(who), String(Date.now()));
  } catch {
    /* a private window: each tab seeds for itself */
  }
}

/** The ids Flow's list holds when this tab read it (['flow'], itemIds), else undefined: read, even empty, it is the seed.
    Kept current by the stream since, and the first `needs` event is the first change since the stream began. */
function flowIds(): string[] | undefined {
  const state = queryClient.getQueryState<{ itemIds?: unknown }>(['flow']);
  if (!state || state.dataUpdatedAt < resetAt) return undefined;
  const f = state.data;
  return f && Array.isArray(f.itemIds) ? f.itemIds.map(String) : undefined;
}

/** `fn` once at a time across this browser's tabs (the same `needs` event reaches every tab at once), where the
    browser can; else at once. */
function oneTab(who: string, fn: () => Promise<NeedsYouItem[] | null>): Promise<NeedsYouItem[] | null> {
  const locks = typeof navigator === 'undefined' ? undefined : navigator.locks;
  return locks ? locks.request(seedKey(who), fn) : fn();
}

/**
 * This tab's first `needs` event: what already waited is remembered, so only what moved now can notify. From Flow's
 * list when this tab holds it, else nothing when another tab's seed is fresh, else the first page of Needs you, read
 * by one tab at a time so the others find its seed. Answers the changed items that page holds, when it was read.
 */
async function seed(who: string, changed: readonly string[], g: number): Promise<NeedsYouItem[] | null> {
  const held = flowIds();
  if (held) {
    remember(who, held.filter((id) => !changed.includes(id)));
    markSeed(who);
    return null;
  }
  return oneTab(who, async () => {
    if (seedFresh(who)) return null;
    const all = await api.get<NeedsYou>('/api/v2/needs-you?limit=200');
    if (g !== noticeGen) return null;
    const rows = 'items' in all ? all.items : [];
    // a task's row stands for each wait on it (needsWaits): a changed row's waits are what may be new
    const fresh = rows.filter((it) => changed.includes(it.id));
    const list = rows.filter((it) => !changed.includes(it.id)).flatMap(needsWaits);
    remember(who, list.map((it) => it.id));
    markSeed(who);
    return fresh.flatMap(needsWaits);
  });
}

/** `g` is the generation the batch came in under: a reset (sign-out) since then drops it, queued or running. */
async function onNeeds(batch: { changed?: string[] | null; version?: string | null }[], g: number): Promise<void> {
  if (g !== noticeGen) return;
  const who = myId();
  const changed = [...new Set(batch.flatMap((e) => e.changed ?? []))];
  const version = [...batch].reverse().find((e) => typeof e.version === 'string' && e.version)?.version ?? null;
  if (!who || !changed.length) return;
  // In front of the person, or not allowed: what moved is seen, never notified later.
  if (!mayNotify() || !(await turnedOn(who))) {
    if (g === noticeGen) remember(who, changed);
    return;
  }
  if (g !== noticeGen) return;
  let items: NeedsYouItem[] | null = null;
  if (!seeded) {
    items = await seed(who, changed, g);
    if (g !== noticeGen) return;
    seeded = true;
  } else markSeed(who);
  let fresh: NeedsYouItem[];
  if (!items) {
    // Serialize the /needs-you?ids= fetch across hidden tabs so only the first tab hits the server for a given event.
    fresh =
      (await oneTab(who, async () => {
        if (g !== noticeGen) return [];
        if (version && seenVersion(who) === version) return [];
        const known = new Set(recall(who));
        const want = version ? changed : changed.filter((id) => !known.has(id));
        if (!want.length) return [];
        const got = await api.get<NeedsYou>(`/api/v2/needs-you?ids=${want.map(encodeURIComponent).join(',')}`);
        if (g !== noticeGen) return [];
        const fetched = ('items' in got ? got.items : []).flatMap(needsWaits);
        remember(who, [...changed, ...fetched.map((it) => it.id)]);
        if (version) markVersion(who, version);
        return fetched.filter((it) => !known.has(it.id));
      })) ?? [];
  } else {
    const known = new Set(recall(who));
    remember(who, [...changed, ...items.map((it) => it.id)]);
    if (version) markVersion(who, version);
    fresh = items.filter((it) => !known.has(it.id));
  }
  for (const it of fresh) {
    if (g !== noticeGen) return;
    if (!ASKS.has(it.kind) || ownAsk(it, who)) continue;
    await notify({ title: 'Waiting on you', body: it.line, tag: `need-${it.id}`, url: askAddress(it) }, () => g === noticeGen);
  }
}

// ---------------------------------------------------------------- calls ringing (the ringing list the ring card reads)

const RINGING = hashKey(['calls', 'ringing']);
/** Calls heard ringing, with the notice shown for each (null: none, it rang while the page was in front). */
const rung = new Map<string, Notification | null>();

function onRinging(data: CallRinging | undefined): void {
  const who = myId();
  const now = new Set<string>();
  for (const c of data?.calls ?? []) {
    if (!c.ring || c.state !== 'live' || c.connector === who) continue;
    now.add(c.id);
    if (rung.has(c.id)) continue;
    rung.set(c.id, null);
    if (pushed()) continue; // the push shows it, closed or open
    const g = noticeGen;
    // Asked again after the desktop lookup: a sign-out or a ring that stopped meanwhile shows nothing.
    const wanted = () => g === noticeGen && rung.has(c.id);
    void notify({ title: nameOf(c.connector) || 'Call', body: c.title, tag: `call-${c.id}`, url: `/call/${encodeURIComponent(c.id)}` }, wanted).then(
      // A lookup from before a reset closes only its own notice, never takes over the newer ring's entry.
      (n) => (wanted() ? rung.set(c.id, n) : n?.close()),
    );
  }
  // A ring that stopped (answered, declined, ended) takes its notice away.
  for (const [id, n] of rung)
    if (!now.has(id)) {
      n?.close();
      void clearPushed(`call-${id}`).catch(() => undefined);
      rung.delete(id);
    }
}

// ---------------------------------------------------------------- install

let installed = false;
/** This browser goes on taking push while the person's switch is on: looked at once a page load, after the page is up. */
const PUSH_AFTER_MS = 5000;
async function keepPush(): Promise<void> {
  const who = myId();
  const g = noticeGen;
  if (who && (await turnedOn(who)) && g === noticeGen) await takePush();
}

/** Once, as the stream starts. */
export function installNotices(): void {
  if (installed) return;
  installed = true;
  onTopic<{ changed?: string[] | null; version?: string | null }>('needs', (batch) => {
    const g = noticeGen;
    queue = queue.then(() => onNeeds(batch, g)).catch(() => undefined);
  });
  if (canPush()) setTimeout(() => void keepPush().catch(() => undefined), PUSH_AFTER_MS);
  queryClient.getQueryCache().subscribe((e) => {
    if (e.type === 'updated' && e.action.type === 'success' && e.query.queryHash === RINGING) onRinging(e.query.state.data as CallRinging | undefined);
  });
}

/** Forget this tab's state and close any open call-ring notifications (sign-out, stopLive, tests). */
export function resetNotices(): void {
  noticeGen += 1;
  seeded = false;
  resetAt = Date.now();
  queue = Promise.resolve();
  for (const n of rung.values()) n?.close();
  rung.clear();
}

onConnectionStatus((s) => {
  if (s === 'signed-out') resetNotices();
});
onPatchReset(resetNotices);

/** For tests: wait for the asks being handled. */
export const noticesSettled = () => queue;
