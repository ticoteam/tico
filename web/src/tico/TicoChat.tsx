import { useQuery } from '@tanstack/react-query';
import { Composer, Conversation, sendMessage, type ConversationProps } from '@/conversation';
import { Icon } from '@/kit/Icon';
import { Link } from '@/kit/Link';
import { Dot } from '@/tico/dot';
import { meQuery } from '@/data';
import { ChatApprovals, usePinnedBy } from '@/features/task/exports';
import { toast } from '@/kit/Toast';
import { TicoChips } from './Chips';
import { okCard, okCardBeside } from './OkCard';
import { ticoPowerQuery } from './queries';
import { startThread, useBusy, useStarting } from './threads';

/* Tico's chat as its sheet draws it once opened: the chat with its Markdown, the asks over its box and the card under a
   message that links an OK. Its own chunk, loaded the first time the sheet opens (TicoSheet). `room` is the thread
   shown: Main (the person's assistant room, `main`) or another of their threads with Tico. The asks over the box are
   Main's alone (they post to Main); a thread being archived takes no message. */

export { AskStrip } from './AskStrip';

function Welcome() {
  return (
    <div className="fleet-welcome">
      <Dot size={48} />
      <h2>What should we work on?</h2>
      <Link href="/fleet">
        Open Home <Icon name="arrow" />
      </Link>
    </div>
  );
}

export type TicoChatProps = Pick<ConversationProps, 'from' | 'extra' | 'feed'> & { room: string; main: boolean; shown: boolean };

export function TicoChat({ room, main, shown, from, extra, feed }: TicoChatProps) {
  const archiving = useBusy(room);
  // An email Tico queued for the person waits on their own OK, which names Tico as `via` (backend/task_calls.py): its
  // send card is pinned over the box in every Tico thread, and Review & send shows the frozen email and sends it there.
  // A thread being archived offers it no more than its box takes a message; a message linking its task keeps the link
  // and no second card.
  const bot = useQuery({ ...ticoPowerQuery, enabled: false }).data?.bot;
  const agent = bot ? `bot:${bot}` : '';
  const pinned = usePinnedBy(agent);
  const sends = agent ? <ChatApprovals agent={agent} canPost={!archiving} /> : null;
  const foot = main ? (
    <>
      {sends}
      <TicoChips room={room} />
    </>
  ) : (
    sends
  );
  const welcome = main && shown ? <Welcome /> : undefined;
  return <Conversation welcome={welcome} id={room} variant="tico" from={from} foot={foot ?? undefined} below={agent ? okCardBeside(pinned) : okCard} extra={extra} feed={feed} canSend={!archiving} />;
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
    const ok = await startThread(DRAFT, text, (id) => void sendMessage({ id, variant: 'tico', text, files, me, box: id, from: from ?? null }));
    if (!ok) toast({ text: "Couldn't start a thread", kind: 'failed' });
    return ok;
  };
  return (
    <>
      <div className="chat-body" />
      <footer className="chat-foot" data-dock>
        {me && <Composer id={DRAFT} me={me} to="Tico" mentions={false} canSend={!starting} onSend={send} />}
      </footer>
    </>
  );
}
