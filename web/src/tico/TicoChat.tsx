import { useQuery } from '@tanstack/react-query';
import { Composer, Conversation, sendMessage, type ConversationProps } from '@/conversation';
import { meQuery } from '@/data';
import { toast } from '@/kit/Toast';
import { TicoChips } from './Chips';
import { okCard } from './OkCard';
import { startThread, useBusy, useStarting } from './threads';

/* Tico's chat as its sheet draws it once opened: the chat with its Markdown, the asks over its box and the card under a
   message that links an OK. Its own chunk, loaded the first time the sheet opens (TicoSheet). `room` is the thread
   shown: Main (the person's assistant room, `main`) or another of their threads with Tico. The asks over the box are
   Main's alone (they post to Main); a thread being archived takes no message. */

export { AskStrip } from './AskStrip';

export type TicoChatProps = Pick<ConversationProps, 'from' | 'extra' | 'feed'> & { room: string; main: boolean };

export function TicoChat({ room, main, from, extra, feed }: TicoChatProps) {
  const archiving = useBusy(room);
  return <Conversation id={room} variant="tico" from={from} foot={main ? <TicoChips room={room} /> : undefined} below={okCard} extra={extra} feed={feed} canSend={!archiving} />;
}

const DRAFT = 'tico:new';

/** A new thread before its first message: an empty chat and the box. Sending starts the thread (threads/start.ts) and
    sends the message into it; it opens if New thread still shows by then. The box stays busy until the thread exists,
    drawn again or not. */
export function NewThread({ from }: Pick<ConversationProps, 'from'>) {
  const me = useQuery(meQuery).data?.id;
  const starting = useStarting(DRAFT);
  const send = async (text: string, files: File[]) => {
    if (!me) return false;
    const ok = await startThread(DRAFT, text, (id) => void sendMessage({ id, variant: 'tico', text, files, me, from: from ?? null }));
    if (!ok) toast({ text: "Couldn't start a thread", kind: 'failed' });
    return ok;
  };
  return (
    <>
      <div className="chat-body" />
      <footer className="chat-foot" data-dock>
        {me && <Composer id={DRAFT} me={me} to="Tico" needsText mentions={false} canSend={!starting} onSend={send} />}
      </footer>
    </>
  );
}
