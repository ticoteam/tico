import { useQuery } from '@tanstack/react-query';
import { Composer, sendMessage } from '@/conversation';
import { meQuery } from '@/data';
import { useActorIdentity } from '@/data/directory';
import { answerQuestion } from '@/features/task/exports';
import { replyMail, senderName } from '@/features/threads/routing';
import { toast } from '@/kit/Toast';
import { useAsk } from './ask';
import { rereadInbox, type InboxItem } from './queries';

/** How the box under the deck answers a card: to whom, and the lane's own route for free words. A Tasks card answers
    its ❓ on the task (POST /tasks/{id}/comments with `ask`); a Threads card writes in the thread; a Mail card replies
    by Gmail. An approval or a held write has no words to send: no box. */
export function useReplyTo(item: InboxItem | undefined): { to: string; send: (text: string) => Promise<void> } | null {
  const me = useQuery(meQuery).data?.id;
  const ask = useAsk(item);
  const who = useActorIdentity(item?.lane === 'mail' ? null : (ask?.question.by ?? item?.sender));
  if (!item || !me) return null;
  if (item.lane === 'mail') {
    const box = item.mailbox;
    const thread = item.mail_thread_id;
    if (!box || !thread) return null;
    return { to: senderName({ from_header: item.sender }) || 'sender', send: async (text) => void (await replyMail(box, thread, text)) };
  }
  const to = who?.name ?? 'them';
  if (item.lane === 'threads') {
    const thread = item.thread_id;
    if (!thread) return null;
    return { to, send: async (text) => void (await sendMessage({ id: thread, variant: 'side', text, me })) };
  }
  if (!ask) return null;
  return {
    to,
    send: async (text) => {
      const held = await answerQuestion(ask.task, ask.question.id, text);
      if (held) toast({ text: `Held · ${held.reason}` });
      void rereadInbox();
    },
  };
}

/** The box under the deck (tico-chat-first-t1.html, Inbox mode): "Reply to <asker>", one per card. On a phone it is
    the bar's box (shell/phone: `.bar-box`). Busy until the server answers; a failed send keeps the words. */
export function ReplyBar({ item }: { item: InboxItem | undefined }) {
  const me = useQuery(meQuery).data?.id;
  const reply = useReplyTo(item);
  if (!item || !me || !reply) return <footer className="chat-foot ibx-foot bar-box is-none" />;
  const send = async (text: string) => {
    try {
      await reply.send(text);
      return true;
    } catch {
      toast({ text: 'Not sent. Try again.', kind: 'failed' });
      return false;
    }
  };
  return (
    <footer className="chat-foot ibx-foot bar-box" data-dock>
      <Composer key={item.item_ref} id={`inbox:${item.item_ref}`} me={me} to={reply.to} label={`Reply to ${reply.to}`} attach={false} needsText mentions={false} onSend={(text) => send(text)} />
    </footer>
  );
}
