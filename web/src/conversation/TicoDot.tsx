import { useInfiniteQuery } from '@tanstack/react-query';
import { useEffect } from 'react';
import { useFollow } from '@/live';
import { dot, type DotState } from '@/tico/dot';
import { installConversationLive, rowsOf, timelineQuery, useUnsent, withUnsent } from './queries';
import { useReplying, type Answering } from './replying';
import type { ChatMessage } from './types';

/* The Dot's part of Tico's chat, apart from the chat itself: a folded sheet loads this and not the chat's code. */

/** What the Dot shows while Tico answers in its own chat. */
export function dotFor(rows: ChatMessage[], answering: Answering[]): DotState | null {
  const r = answering.find((x) => x.k === 'live' && !x.r.ended);
  if (r?.k === 'live') return r.r.doing === 'wait' ? 'think' : r.r.doing;
  return rows.some((m) => m.pending === 'sending') ? 'think' : null;
}

/** The Dot's state set as Tico's own chat sets it. */
export function useDot(doing: DotState | null): void {
  useEffect(() => {
    if (!doing) return;
    return dot.set(doing);
  }, [doing]);
}

/** Tico's Dot while its chat is not drawn (the sheet folded and not opened yet): what the chat would show of Tico's
    runs and of a send on its way, from the live runs and the timeline already held, never reading the timeline. */
export function TicoDot({ id }: { id: string }): null {
  useFollow({ conversation: id });
  const held = useInfiniteQuery({ ...timelineQuery(id), enabled: false });
  useDot(dotFor(withUnsent(rowsOf(held.data), useUnsent(id)), useReplying(id)));
  return null;
}

// The runs and waits a chat shows move with the stream from the start, whether or not a chat has drawn yet.
installConversationLive();
