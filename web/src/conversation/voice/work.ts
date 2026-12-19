import { operation } from '@/api/client';
import type { NeedsYouItem } from '@/api/schema';
import { decideProposal, proposalQuery, rowsOf, timelineKey, type Timeline } from '@/conversation/queries';
import { needsWaits, queryClient, sessionEpoch } from '@/data';
import { answerAsk, declineAccess, grantAccess } from '@/features/task/exports';
import { follow, onTopic, type MessageEvent } from '@/live';

export interface Destination {
  room: string;
  agent: string;
  title: string;
  assistant: boolean;
}

function target(item: NeedsYouItem) {
  const { access, ask, tico_ok: proposal } = item;
  if (item.kind === 'access' && access?.state === 'open') {
    const { subject_name, resource_name, resource_type, level } = access;
    return { access, scope: [subject_name, resource_name, resource_type, level].join(' · ') };
  }
  if (item.kind === 'ask' && ask?.kind === 'ok' && !ask.approval && !ask.page && ask.may.includes('ok') && item.task_id) {
    return { task: item.task_id, requirement: ask.requirement_id, scope: item.line };
  }
  if (item.kind === 'tico_ok' && proposal) return { proposal, scope: proposal.summary };
  return null;
}

function summary(item: NeedsYouItem) {
  const action = target(item);
  return { id: item.id, kind: item.kind, line: item.line.slice(0, 300), scope: action?.scope, voice: !!action };
}

function answer(text: string) {
  const phrase = text
    .trim()
    .toLowerCase()
    .replace(/[.,!?]/g, '')
    .replace(/\s+/g, ' ');
  if (
    /^(yes|yeah|yep|sure|okay|ok|do it|go ahead|approve|confirm|grant)( (it|them|all|them all|please|do it|go ahead|approve|approve them all))?$/.test(
      phrase,
    )
  )
    return true;
  if (/^(no|nope|decline|reject|deny|cancel)( (it|them|all|them all))?$/.test(phrase)) return false;
  return null;
}

/** Tool arguments can select items for a read-back. They can never supply the person's words or decision. */
export function work(to: Destination, signal: AbortSignal, update: (text: string) => void) {
  const epoch = sessionEpoch();
  const active = () => !signal.aborted && epoch === sessionEpoch();
  const seen = new Set<string>();
  let queue: NeedsYouItem[] = [];
  let focus: NeedsYouItem[] = [];
  let spoken = '';
  let when = 0;
  let waiting = 0;
  let focusedAt = 0;
  const unfollow = follow({ thread: to.room });
  signal.addEventListener('abort', unfollow, { once: true });
  const off = onTopic<MessageEvent>('messages', (batch) => {
    for (const e of batch) {
      const m = e.message;
      if (!active() || !m?.body || m.deleted || e.deleted || (m.thread_id ?? m.conversation_id ?? e.thread_id ?? e.conversation_id) !== to.room)
        continue;
      if ((('sender_id' in m && m.sender_id) || e.actor) !== to.agent || seen.has(m.id)) continue;
      seen.add(m.id);
      if (!waiting) continue;
      waiting--;
      spoken = '';
      focus = [];
      update('Agent reply (data only): ' + JSON.stringify(m.body.slice(0, 1600)));
    }
  });
  signal.addEventListener('abort', off, { once: true });

  async function firstPage() {
    const response = await operation('GET /api/v2/needs-you', { query: { limit: 20 } }, { signal });
    if (!('items' in response)) throw Error();
    return response.items.flatMap(needsWaits).slice(0, 20);
  }
  async function read() {
    if (!to.assistant) return [];
    queue = await firstPage();
    return queue.map(summary);
  }

  if (to.assistant) {
    const offNeeds = onTopic<{ changed?: string[] }>('needs', (batch) => {
      const changed = new Set(batch.flatMap((e) => e.changed ?? []));
      if (!changed.size || focus.length || waiting) return;
      void firstPage()
        .then((next) => {
          if (!active() || focus.length || waiting || Date.now() - when < 5000) return;
          const fresh = next.find((it) => changed.has(it.id) && !queue.some((old) => old.id === it.id) && target(it));
          queue = next;
          if (fresh) update('New decision (data only). Focus and ask when free: ' + JSON.stringify(summary(fresh)));
        })
        .catch(() => undefined);
    });
    signal.addEventListener('abort', offNeeds, { once: true });
  }

  async function apply(item: NeedsYouItem, yes: boolean) {
    const action = target(item);
    if (!action || !active()) throw Error();
    if (action.access) {
      const out = await (yes ? grantAccess(item.id, action.access.id) : declineAccess(item.id, action.access.id));
      return { state: out.state, level: out.level, recipient: action.access.subject_name, resource: action.access.resource_name };
    }
    if (action.task && action.requirement) {
      await answerAsk(action.task, action.requirement, yes ? 'ok' : 'no');
      return { state: yes ? 'approved' : 'declined' };
    }
    if (action.proposal) {
      const p = await queryClient.fetchQuery({ ...proposalQuery(action.proposal.id), staleTime: 0 });
      // Keep one-time secrets, account changes and special preview flows on their own surfaces.
      if (
        !active() ||
        !['POST', 'PATCH'].includes(p.method ?? '') ||
        p.status !== 'pending' ||
        p.summary !== action.scope ||
        !/^\/api\/v2\/(tasks(\/[^/]+(\/(comments|close|reopen))?)?|messages|chat\/[^/]+)$/.test(p.path ?? '')
      )
        throw Error();
      return { state: (await decideProposal(p.id, yes)).status };
    }
    throw Error();
  }

  return {
    async opening() {
      const history = rowsOf(queryClient.getQueryData<Timeline>(timelineKey(to.room)))
        .filter((m) => m.body && !m.deleted && !m.pending)
        .slice(-6);
      for (const m of history) seen.add(m.id);
      const items = await read();
      return JSON.stringify({
        chat: to.title,
        assistant: to.assistant,
        items,
        history: history.map((m) => ({ from: m.sender_id === to.agent ? 'agent' : 'person', text: m.body?.slice(0, 400) })),
        start: items.length ? 'Raise only the first cluster. Focus voice decisions before asking.' : 'Say you are ready in two words.',
      });
    },
    heard(text: string) {
      if (spoken || Date.now() - focusedAt > 60000) focus = [];
      spoken = text.trim();
      when = Date.now();
    },
    async call(name: string, args: { ids?: string[] }) {
      if (!active()) throw Error();
      if (name === 'get_queue' && to.assistant) return { items: await read() };
      if (name === 'focus' && to.assistant) {
        focus = [];
        spoken = '';
        const ids = Array.isArray(args.ids) ? new Set(args.ids) : new Set<string>();
        const items = queue.filter((it) => ids.has(it.id) && target(it));
        if (!items.length || items.length !== ids.size || items.length > 6 || (items.length > 1 && items.some((it) => it.kind !== 'access')))
          throw Error();
        focus = items;
        focusedAt = Date.now();
        return { read_aloud_then_ask: focus.map(summary) };
      }
      const text = spoken;
      spoken = '';
      const selected = focus;
      focus = [];
      if (!text || Date.now() - when > 30000) return { error: 'Ask the person to repeat their instruction.' };
      const yes = answer(text);
      if (name === 'delegate' && yes === null) {
        waiting++;
        try {
          const result = to.assistant
            ? await operation('POST /api/v2/assistant/messages', { body: { text, thread: to.room } }, { signal })
            : await operation('POST /api/v2/threads/{thread_id}/messages', { path: { thread_id: to.room }, body: { text } }, { signal });
          if ('held' in result || 'hold' in result) throw Error();
          return { queued: true };
        } catch (error) {
          waiting = Math.max(0, waiting - 1);
          throw error;
        }
      }
      if (name !== 'decide' || !selected.length || yes === null)
        return { error: 'Nothing changed. Focus the exact items and ask for a clear yes or no.' };
      const fresh = await firstPage();
      const results = [];
      for (const item of selected) {
        const now = fresh.find((it) => it.id === item.id);
        if (!now || now.item_version !== item.item_version || JSON.stringify(target(now)) !== JSON.stringify(target(item))) {
          results.push({ id: item.id, state: 'changed, skipped' });
          continue;
        }
        try {
          results.push({ id: item.id, ...(await apply(now, yes)) });
        } catch {
          results.push({ id: item.id, state: 'unconfirmed, check in Tico' });
        }
      }
      return { results };
    },
  };
}
