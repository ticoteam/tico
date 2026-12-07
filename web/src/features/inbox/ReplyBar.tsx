import { useQuery } from '@tanstack/react-query';
import { Composer, readDraft, sendFailed, sendMessage, writeDraft } from '@/conversation';
import { meQuery } from '@/data';
import { useActorIdentity } from '@/data/directory';
import { answerAsk } from '@/features/task/exports';
import { replyMail, senderName } from '@/features/threads/routing';
import { Button } from '@/kit/Button';
import { toast } from '@/kit/Toast';
import { commentOnTask, type InboxItem } from './queries';
import { settleReply, startReply, useReply } from './replies';
import { inlineOf } from './triage';

/** What became of a reply: sent, held by a company rule (nothing sent yet, why), or failed (kept for Retry). */
type Outcome = 'sent' | 'failed' | { held: string };

/** How the box under the deck answers a card: to whom, and the lane's own route for free words, each sent under the
    request identity `id` (the same again for a Retry). A Threads card writes in the thread; a Mail card replies by
    Gmail; a Tasks card on an ask asks for changes in the person's words, and on any other task comments on it. A Tasks
    card with no task (a request alone) has no box. */
export function useReplyTo(item: InboxItem | undefined): { to: string; send: (text: string, id: string) => Promise<Outcome> } | null {
  const me = useQuery(meQuery).data?.id;
  const who = useActorIdentity(item?.lane === 'mail' ? null : item?.sender);
  if (!item || !me) return null;
  if (item.lane === 'mail') {
    const box = item.mailbox;
    const thread = item.mail_thread_id;
    if (!box || !thread) return null;
    return {
      to: senderName({ from_header: item.sender }) || 'sender',
      send: async (text, id) => {
        await replyMail(box, thread, text, id);
        return 'sent';
      },
    };
  }
  const to = who?.name ?? 'them';
  if (item.lane === 'threads') {
    const thread = item.thread_id;
    if (!thread) return null;
    return {
      to,
      // sendMessage resolves null both when it failed (its row kept for Retry, under `retry`) and when a rule held it
      send: async (text, id) => {
        const tmp = `tmp:${id}`;
        if (await sendMessage({ id: thread, variant: 'side', text, me, retry: tmp })) return 'sent';
        return sendFailed(thread, tmp) ? 'failed' : { held: 'Held for review' };
      },
    };
  }
  const task = item.task_id;
  const asked = inlineOf(item) === 'ask' ? item.requirement_id : undefined;
  if (!task) return null;
  return {
    to,
    send: async (text, id) => {
      await (asked ? answerAsk(task, asked, 'no', text) : commentOnTask(task, text, id));
      return 'sent';
    },
  };
}

/** The box under the deck (tico-chat-first-t1.html, Inbox mode): "Reply to <asker>", one per card. On a phone it is
    the bar's box (shell/phone: `.bar-box`). Busy until the server answers, on whichever card the person is by then; a
    failed send keeps the words and a Retry that sends the same request. A reply that went is told to `onSent` with its
    card (the Inbox marks it read and moves on; Undo brings the card back, never the reply). */
export function ReplyBar({ item, onSent }: { item: InboxItem | undefined; onSent?: (item: InboxItem) => void }) {
  const me = useQuery(meQuery).data?.id;
  const reply = useReplyTo(item);
  const card = item?.item_ref ?? '';
  const going = useReply(card);
  if (!item || !me || !reply) return <footer className="chat-foot ibx-foot bar-box is-none" />;
  const draft = `inbox:${card}`;
  const send = async (text: string) => {
    const r = startReply(card, text);
    if (!r) return false;
    let out: Outcome;
    try {
      out = await reply.send(text, r.id);
    } catch {
      out = 'failed';
    }
    if (out === 'failed') {
      settleReply(card, true);
      toast({ text: 'Not sent. Try again.', kind: 'failed' });
      return false;
    }
    // sent or held: the words leave the draft first, so the box drawn again as it settles comes up empty
    if (readDraft(me, draft) === text) writeDraft(me, draft, '');
    settleReply(card, false);
    if (out !== 'sent') toast({ text: `Held · ${out.held}` });
    else onSent?.(item);
    return true;
  };
  return (
    <footer className="chat-foot ibx-foot bar-box" data-dock>
      {going.state === 'failed' && (
        <p className="ibx-unsent" role="status">
          Not sent
          <Button variant="quiet" onClick={() => void send(going.text)}>
            Retry
          </Button>
        </p>
      )}
      <Composer
        key={`${card}:${going.n}`}
        id={draft}
        me={me}
        to={reply.to}
        label={`Reply to ${reply.to}`}
        attach={false}
        needsText
        mentions={false}
        canSend={going.state !== 'sending'}
        onSend={(text) => send(text)}
      />
    </footer>
  );
}
