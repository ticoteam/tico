// The Inbox's replies on their way, by card (`item_ref`), kept outside the box: ReplyBar draws a new box for each card,
// so a card left and come back to while its reply still goes would otherwise send it again. A reply that failed keeps
// its request identity: the same words sent again (Retry, or Send) are the same request, written once.
import { useSyncExternalStore } from 'react';
import { newId } from '@/lib';

export interface Reply {
  /** idle: nothing going; sending: on its way; failed: not sent, its words kept for Retry. */
  state: 'idle' | 'sending' | 'failed';
  /** The request's identity and words (none while idle). */
  id: string;
  text: string;
  /** How many replies on the card were sent (or held): the box is drawn again from the (emptied) draft after each. A
      failure keeps the box as it is, its words and focus with it. */
  n: number;
}

const IDLE: Reply = { state: 'idle', id: '', text: '', n: 0 };
const replies = new Map<string, Reply>();
const told = new Set<() => void>();
const tell = () => told.forEach((fn) => fn());

export function useReply(card: string): Reply {
  return useSyncExternalStore(
    (fn) => {
      told.add(fn);
      return () => told.delete(fn);
    },
    () => replies.get(card) ?? IDLE,
    () => IDLE,
  );
}

/** A reply on `card` starts: under its failed one's identity when the words are the same. Undefined while one goes. */
export function startReply(card: string, text: string): Reply | undefined {
  const was = replies.get(card) ?? IDLE;
  if (was.state === 'sending') return undefined;
  const next: Reply = { state: 'sending', id: was.state === 'failed' && was.text === text ? was.id : newId(), text, n: was.n };
  replies.set(card, next);
  tell();
  return next;
}

/** The reply on `card` is over: sent (or held), or failed and kept for Retry. */
export function settleReply(card: string, failed: boolean): void {
  const was = replies.get(card);
  if (!was) return;
  replies.set(card, failed ? { ...was, state: 'failed' } : { ...IDLE, n: was.n + 1 });
  tell();
}

/** Tests: every card idle. */
export function forgetReplies(): void {
  replies.clear();
  tell();
}
