import { useQuery } from '@tanstack/react-query';
import { Composer, Conversation, sendMessage, type ConversationProps } from '@/conversation';
import { meQuery } from '@/data';
import { toast } from '@/kit/Toast';
import { TicoChips } from './Chips';
import { okCard } from './OkCard';
import { createThread, titleFrom } from './threads';

/* Tico's chat as its sheet draws it once opened: the chat with its Markdown, the asks over its box and the card under a
   message that links an OK. Its own chunk, loaded the first time the sheet opens (TicoSheet). `room` is the thread
   shown: Main (the person's assistant room) or another of their threads with Tico. */

export { AskStrip } from './AskStrip';

export type TicoChatProps = Pick<ConversationProps, 'from' | 'extra' | 'feed'> & { room: string };

export function TicoChat({ room, from, extra, feed }: TicoChatProps) {
  return <Conversation id={room} variant="tico" from={from} foot={<TicoChips room={room} />} below={okCard} extra={extra} feed={feed} />;
}

/** A new thread before its first message: an empty chat and the box. Sending starts the thread, named after the
    message, and opens it with the message on its way; the box stays busy until the thread exists. */
export function NewThread({ from, onStarted }: Pick<ConversationProps, 'from'> & { onStarted: (id: string) => void }) {
  const me = useQuery(meQuery).data?.id;
  const send = async (text: string, files: File[]) => {
    if (!me) return false;
    let id: string;
    try {
      id = (await createThread(titleFrom(text))).id;
    } catch {
      toast({ text: "Couldn't start a thread", kind: 'failed' });
      return false;
    }
    onStarted(id);
    void sendMessage({ id, variant: 'tico', text, files, me, from: from ?? null });
    return true;
  };
  return (
    <>
      <div className="chat-body" />
      <footer className="chat-foot" data-dock>
        {me && <Composer id="tico:new" me={me} to="Tico" needsText mentions={false} onSend={send} />}
      </footer>
    </>
  );
}
