// Whether an agent got the person's message and is answering it, the same way in every chat: one row per agent, from
// the moment the message reaches it to its reply. The thread's bot status (the server's `bot_status`,
// backend/thread_bot_status.py) says what became of each message that woke an agent, and the chat draws exactly that:
// the `runs` topic only writes the reply into the row whose run the status names.
import { useQuery } from '@tanstack/react-query';
import { liveQuery, liveText, THINKING, useRootOf, waitsQuery } from './queries';
import type { BotWait, LeftRunning, LiveRun } from './types';

/** What the chat draws for one agent answering: its reply being written (or that it got the message, `doing: 'wait'`),
    a line that something stops it, a line that it will see the message on its next turn or digest, or a line that its
    run ended with no reply. */
export type Answering =
  | { k: 'live'; key: string; r: LiveRun; text: string; queued?: boolean }
  | { k: 'stuck'; key: string; bot: string; name: string; detail: string; fix: BotWait['fix']; code: BotWait['code']; until: BotWait['until'] }
  | { k: 'deferred'; key: string; bot: string; name: string; detail: string; until: BotWait['until'] }
  | { k: 'quiet'; key: string; bot: string; why: 'none' | 'failed'; wake?: string; retry?: WakeRetry };

/** What a Retry of a stopped wake names: its wake and the stopped run (the status row's `retry_id`). */
export interface WakeRetry {
  wake: string;
  run: string;
}

/** A stopped row's Retry, only while the server says this reader may retry it now. */
const retryOf = (w: BotWait): WakeRetry | undefined => (w.state === 'stopped' && w.retryable && w.retry_id && w.wake_id ? { wake: w.wake_id, run: w.retry_id } : undefined);

/** Which agents' answers a view of the thread draws: `bot`, and `message`, the person's message it answers. */
export type ShownIn = (bot: string, message: string) => boolean;

/** The server's word for a wait that has nothing to add: it is about to start. */
const STARTING = 'Starting';

/** The stream's row for a working run, with the status row's word for what it does while the stream has named no step
    (its row came from a bare start, or from before the chat opened): the stream's own step, once it has one, is newer. */
function withDetail(r: LiveRun, w: BotWait): LiveRun {
  if (r.label || r.doing === 'type' || !w.detail || w.detail === STARTING) return r;
  return { ...r, doing: w.detail === THINKING ? 'think' : 'work', label: w.detail };
}

/** A row drawn before its run's reply streams: the agent's face, with what it is doing as far as the server says. */
function waitRun(w: BotWait): LiveRun {
  const base = { run: w.run_id ?? `wait:${w.actor}`, bot: w.actor, parts: [], typing: null, ended: false };
  if (w.state === 'working') return { ...base, doing: w.detail === THINKING || !w.detail ? 'think' : 'work', label: w.detail };
  return { ...base, doing: 'wait', ...(w.detail && w.detail !== STARTING && { label: w.detail }) };
}

/**
 * The rows a chat draws for its agents answering: the server's rows (`waits`) as they are, the first this view shows per
 * agent. A `replied` row draws nothing (its reply is in the chat); a `working` one draws its run's reply as written so
 * far when the stream has that run. An agent that works on one message here while a newer one waits for its next turn
 * (an `up_next` row beside the `working` one) draws its run, marked `queued`, so the newer message is not lost from view.
 *
 * An agent's session (`session`, the agent it shows) also draws that agent's runs the stream has and no row names: the
 * server lists only the runs a person's message woke, and a session shows all its agent's work there (a task turn, a
 * pipeline stage, a handoff). The `runs` stream already sent them only to a reader of the run.
 */
export function replyingRows(live: readonly LiveRun[], waits: readonly BotWait[], shown: ShownIn = () => true, session?: string): Answering[] {
  const out: Answering[] = [];
  if (session) {
    const named = new Set(waits.map((w) => w.run_id).filter(Boolean));
    for (const r of live) if (r.bot === session && !named.has(r.run)) out.push({ k: 'live', key: `live:${r.run}`, r, text: liveText(r) });
  }
  const done = new Set<string>();
  const seen = waits.filter((w) => shown(w.actor, w.message_id));
  for (const first of seen) {
    if (done.has(first.actor)) continue;
    done.add(first.actor);
    const mine = seen.filter((x) => x.actor === first.actor);
    const w = (first.state === 'up_next' && mine.find((x) => x.state === 'working')) || first;
    const queued = w.state === 'working' && mine.some((x) => x.state === 'up_next');
    if (w.state === 'replied') continue;
    if (w.state === 'cant_reply') out.push({ k: 'stuck', key: `stuck:${w.actor}`, bot: w.actor, name: w.name, detail: w.detail, fix: w.fix ?? null, code: w.code ?? null, until: w.until ?? null });
    else if (w.state === 'deferred')
      out.push({ k: 'deferred', key: `deferred:${w.actor}:${w.message_id}`, bot: w.actor, name: w.name, detail: w.detail, until: w.until ?? null });
    else if (w.state === 'no_reply' || w.state === 'stopped')
      out.push({ k: 'quiet', key: `quiet:${w.actor}:${w.message_id}`, bot: w.actor, why: w.state === 'no_reply' ? 'none' : 'failed', wake: w.wake_id, retry: retryOf(w) });
    else {
      const streamed = w.state === 'working' && w.run_id ? live.find((x) => x.run === w.run_id) : undefined;
      const found = streamed ? withDetail(streamed, w) : waitRun(w);
      // counted from the run's own start where known, else from when the wait began
      const since = found.since ?? (w.state === 'working' ? w.since : undefined);
      const r = since && since !== found.since ? { ...found, since } : found;
      out.push({ k: 'live', key: `live:${r.run}`, r, text: liveText(r), ...(queued && { queued }) });
    }
  }
  return out;
}

/** A thread's agents answering, as `replyingRows` draws them, for every chat. */
export function useReplying(id: string, shown?: ShownIn, session?: string): Answering[] {
  const { data: live = [] } = useQuery(liveQuery(id));
  // the root's: one bot status for a thread and its sub-threads, as the stream sends it
  const { data: waits } = useQuery(waitsQuery(useRootOf(id)));
  return replyingRows(live, waits?.bots ?? [], shown, session);
}

/** What finished turns of the thread left running on their computer, which this reader may stop. */
export function useLeftRunning(id: string): LeftRunning[] {
  const { data } = useQuery(waitsQuery(useRootOf(id)));
  return data?.left ?? [];
}
