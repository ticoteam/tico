import { Conversation, type ConversationProps } from '@/conversation';
import { TicoChips } from './Chips';
import { okCard } from './OkCard';

/* Tico's chat as its sheet draws it once opened: the chat with its Markdown, the asks over its box and the card under a
   message that links an OK. Its own chunk, loaded the first time the sheet opens (TicoSheet). */

export { AskStrip } from './AskStrip';

export type TicoChatProps = Pick<ConversationProps, 'from' | 'extra' | 'feed'> & { room: string };

export function TicoChat({ room, from, extra, feed }: TicoChatProps) {
  return <Conversation id={room} variant="tico" from={from} foot={<TicoChips room={room} />} below={okCard} extra={extra} feed={feed} />;
}
