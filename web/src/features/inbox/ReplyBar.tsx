import { useQuery } from '@tanstack/react-query';
import { Composer, readDraft, sendFailed, sendMessage, writeDraft } from '@/conversation';
import { meQuery } from '@/data';
import { useActorIdentity } from '@/data/directory';
import { answerQuestion } from '@/features/task/exports';
import { replyMail, senderName } from '@/features/threads/routing';
import { Button } from '@/kit/Button';
import { toast } from '@/kit/Toast';
import { useAsk } from './ask';
import { rereadInbox, type InboxItem } from './queries';
import { settleReply, startReply, useReply } from './replies';

/** What became of a reply: sent, held by a company rule (nothing sent yet, why), or failed (kept for Retry). */
type Outcome = 'sent' | 'failed' | { held: string };

/** How the box under the deck answers a card: to whom, and the lane's own route for free words, each sent under the
    request identity `id` (the same again for a Retry). A Tasks card answers its ❓ on the task (POST /tasks/{id}/comments
    with `ask`); a Threads card writes in the thread; a Mail card replies by Gmail. An approval or a held write has no
    words to send: no box. */
export function useReplyTo(item: InboxItem | undefined): { to: string; send: (text: string, id: string) => Promise<Outcome> } | null {
  const me = useQuery(meQuery).data?.id;
  const ask = useAsk(item);
  const who = useActorIdentity(item?.lane === 'mail' ? null : (ask?.question.by ?? item?.sender));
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
  if (!ask) return null;
  return {
    to,
    send: async (text, id) => {
      const held = await answerQuestion(ask.task, ask.question.id, text, id);
      void rereadInbox();
      return held ? { held: held.reason } : 'sent';
    },
  };
}

/** The box under the deck (tico-chat-first-t1.html, Inbox mode): "Reply to <asker>", one per card. On a phone it is
    the bar's box (shell/phone: `.bar-box`). Busy until the server answers, on whichever card the person is by then; a
    failed send keeps the words and a Retry that sends the same request. */
export function ReplyBar({ item }: { item: InboxItem | undefined }) {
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
