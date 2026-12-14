import { useQuery } from '@tanstack/react-query';
import { useState } from 'react';
import { refusalFor } from '@/actions';
import { Composer, readDraft, sendFailure, sendMessage, writeDraft } from '@/conversation';
import { meQuery } from '@/data';
import { useActorIdentity } from '@/data/directory';
import { answerAsk, askKey, taskDetailQuery, type AnswerKey } from '@/features/task/exports';
import { replyMail, senderName } from '@/features/threads/routing';
import { Button } from '@/kit/Button';
import { toast } from '@/kit/Toast';
import { commentOnTask, type InboxItem } from './queries';
import { settleReply, startReply, useReply } from './replies';
import { inlineOf, type ReadMark } from './triage';

/** What became of a reply: sent (a thread's, with the message it became), held by a company rule (nothing sent yet,
    why), or failed (kept for Retry). */
type Outcome = 'sent' | { failed: string } | { held: string } | { read: ReadMark };

/** The key an ask's reply was first sent under, by its request identity: a Retry gives the version the person saw then,
    not one read since. */
const askKeys = new Map<string, AnswerKey | undefined>();

export interface ReplyTarget {
  to: string;
  label: string;
  hint?: string;
  ready?: boolean;
  internal?: boolean;
  draftKeySuffix?: string;
  send: (text: string, id: string) => Promise<Outcome>;
}

/** How the box under the deck answers a card: to whom, an explicit destination verb (`label`) and quiet cue (`hint`),
    and the lane's own route for free words, each sent under the request identity `id` (the same again for a Retry).
    When `segment === 'team'` on an item with a linked Team side chat, it targets ONLY that internal thread with
    separate draft/retry keys and `@mentions` enabled — never calling Gmail, task asks, or source triage. */
export function useReplyTo(item: InboxItem | undefined, segment: 'source' | 'team' = 'source'): ReplyTarget | null {
  const me = useQuery(meQuery).data?.id;
  const who = useActorIdentity(item?.lane === 'mail' ? null : item?.sender);
  const asked = item && segment === 'source' && inlineOf(item) === 'ask' ? item.requirement_id : undefined;
  // an ask is answered on the version of its page the person was shown: its task, read before the box may send
  const detail = useQuery({ ...taskDetailQuery(item?.task_id), enabled: !!asked && !!item?.task_id }).data;
  if (!item || !me) return null;
  if (segment === 'team' && item.side?.thread_id) {
    const sideThread = item.side.thread_id;
    return {
      to: 'team',
      label: 'Message team',
      hint: "Internal team chat · external sender won't see this",
      internal: true,
      draftKeySuffix: `:team:${sideThread}`,
      send: async (text, id) => {
        const tmp = `tmp:${id}`;
        const m = await sendMessage({ id: sideThread, variant: 'side', text, me, retry: tmp });
        if (m) return 'sent';
        const why = sendFailure(sideThread, tmp);
        return why ? { failed: why } : { held: 'Held for review' };
      },
    };
  }
  if (item.lane === 'mail') {
    const box = item.mailbox;
    const thread = item.mail_thread_id;
    if (!box || !thread) return null;
    const sender = senderName({ from_header: item.sender }) || 'sender';
    return {
      to: sender,
      label: `Email ${sender}`,
      hint: `Email from ${box}`,
      send: async (text, id) => {
        await replyMail(box, thread, text, id);
        return 'sent';
      },
    };
  }
  const to = who?.name ?? (item.sender === 'keeper' || item.sender === 'bot:keeper' ? 'Tico' : 'them');
  if (item.lane === 'threads') {
    const thread = item.thread_id;
    if (!thread) return null;
    return {
      to,
      label: `Reply to ${to}`,
      hint: item.title ? `Post to ${item.title}` : undefined,
      // sendMessage resolves null both when it failed (its row kept for Retry, under `retry`) and when a rule held it
      send: async (text, id) => {
        const tmp = `tmp:${id}`;
        const m = await sendMessage({ id: thread, variant: 'side', text, me, retry: tmp });
        if (m) return typeof m.seq === 'number' ? { read: { thread_id: m.conversation_id ?? thread, seq: m.seq } } : 'sent';
        const why = sendFailure(thread, tmp);
        return why ? { failed: why } : { held: 'Held for review' };
      },
    };
  }
  const task = item.task_id;
  if (!task) return null;
  if (asked)
    return {
      to,
      label: `Request changes from ${to}`,
      hint: detail ? 'Sends as Request changes' : 'Loading the ask…',
      ready: !!detail,
      send: async (text, id) => {
        if (!askKeys.has(id)) askKeys.set(id, detail ? askKey(detail, asked) : undefined);
        await answerAsk(task, asked, 'no', text, null, askKeys.get(id));
        askKeys.delete(id);
        return 'sent';
      },
    };
  return {
    to,
    label: 'Comment on task',
    hint: 'Comment on task · leaves task open',
    send: async (text, id) => {
      // a company rule may hold the comment (HTTP 200, `held`): nothing was written yet
      const res = await commentOnTask(task, text, id);
      const held = 'held' in res ? res.held : undefined;
      return held ? { held: (typeof held === 'string' ? held : held.reason) || 'Held for review' } : 'sent';
    },
  };
}

/** The box under the deck (tico-chat-first-t1.html, Inbox mode): "Reply to <asker>", one per card. On a phone it is
    the bar's box (shell/phone: `.bar-box`). Busy until the server answers, on whichever card the person is by then; a
    failed send keeps the words and a Retry that sends the same request. A reply that went is told to `onSent` with its
    card (the Inbox marks it read and moves on; Undo brings the card back, never the reply). */
export function ReplyBar({
  item,
  segment = 'source',
  onSent,
}: {
  item: InboxItem | undefined;
  segment?: 'source' | 'team';
  onSent?: (item: InboxItem, read?: ReadMark) => void;
}) {
  const me = useQuery(meQuery).data?.id;
  const reply = useReplyTo(item, segment);
  const card = item?.item_ref ?? '';
  const replyKey = `${card}${reply?.draftKeySuffix ?? ''}`;
  const going = useReply(replyKey);
  const draft = `inbox:${replyKey}`;
  // Keep Composer mounted across sends and card switches so the phone keyboard stays open; sync its text via `fill`
  // only when the current card/destination's own send settles (e.g. Retry or returning to a card whose send landed).
  const [settled, setSettled] = useState<{ key: string; n: number; fill: { text: string; focus: false } | null }>({
    key: replyKey,
    n: going.n,
    fill: null,
  });
  if (settled.key !== replyKey) {
    setSettled({ key: replyKey, n: going.n, fill: null });
  } else if (settled.n !== going.n) {
    setSettled({ key: replyKey, n: going.n, fill: { text: me ? readDraft(me, draft) : '', focus: false } });
  }
  if (!item || !me || !reply) return <footer className="chat-foot ibx-foot bar-box is-none" />;
  const send = async (text: string) => {
    const r = startReply(replyKey, text);
    if (!r) return false;
    let out: Outcome;
    try {
      out = await reply.send(text, r.id);
    } catch (e) {
      settleReply(replyKey, true);
      toast(refusalFor(e, 'Not sent. Try again.'));
      return false;
    }
    if (typeof out === 'object' && 'failed' in out) {
      settleReply(replyKey, true);
      toast({ text: out.failed, kind: 'failed' });
      return false;
    }
    // sent or held: the words leave the draft first, so the box drawn again as it settles comes up empty
    if (readDraft(me, draft) === text) writeDraft(me, draft, '');
    settleReply(replyKey, false);
    if (reply.internal) {
      if (typeof out === 'object' && 'held' in out) toast({ text: `Held · ${out.held}` });
      return true;
    }
    if (out === 'sent') onSent?.(item);
    else if ('read' in out) onSent?.(item, out.read);
    else toast({ text: `Held · ${out.held}` });
    return true;
  };
  return (
    <footer className={reply.internal ? 'chat-foot ibx-foot bar-box is-team' : 'chat-foot ibx-foot bar-box'} data-dock>
      {going.state === 'failed' && (
        <p className="ibx-unsent" role="status">
          Not sent
          <Button variant="quiet" onClick={() => void send(going.text)}>
            Retry
          </Button>
        </p>
      )}
      {reply.hint && <p className={reply.internal ? 'ibx-reply-hint is-team' : 'ibx-reply-hint'}>{reply.hint}</p>}
      <Composer
        id={draft}
        me={me}
        to={reply.to}
        label={reply.label}
        fill={settled.fill}
        attach={false}
        needsText
        mentions={!!reply.internal}
        canSend={going.state !== 'sending' && reply.ready !== false}
        onSend={(text) => send(text)}
      />
    </footer>
  );
}
