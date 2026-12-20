import { useInfiniteQuery } from '@tanstack/react-query';
import { useEffect, useRef, useState } from 'react';
import { onTopic, useFollow, type MessageEvent } from '@/live';
import { dot, type DotShape } from '@/tico/dot';
import { installConversationLive, rowsOf, timelineQuery, useUnsent, withUnsent, WRITING } from './queries';
import { useReplying, type Answering } from './replying';
import type { ChatMessage, LiveRun } from './types';

/* The Dot's part of Tico's chat, apart from the chat itself: a folded sheet loads this and not the chat's code. */

/** Queueing waits on Tico, not the person. Only a confirmation should show Pause.
    Tool details are the short, server-provided activity labels (backend/turns.py). */
export function dotFor({ doing, label }: LiveRun): Exclude<DotShape, 'rest'> {
  if (doing === 'wait' || doing === 'think') return 'think';
  if (doing === 'type' || label === WRITING) return 'write';
  if (label?.startsWith('Reading ')) return 'read';
  if (label === 'Handing a task over') return 'handoff';
  return 'active';
}

function delivered(m?: ChatMessage): string | undefined {
  if (!m?.sender_id?.startsWith('bot:') || m.deleted || m.hidden || m.refs?.fault || m.refs?.action) return;
  return m.refs?.turn_id;
}

/** A check belongs only to the reply of a run seen live here. Its message and the
    disappearance of its status can arrive in either order. */
export function useDot(room: string | null, rows: ChatMessage[], answering: Answering[], foldedReply?: string): void {
  const row = room && answering.find((x) => x.k === 'live' && !x.r.ended);
  const live = row && row.k === 'live' ? row.r : null;
  const doing = live ? dotFor(live) : room && rows.some((m) => m.pending === 'sending') ? 'think' : null;
  const run = live?.run;
  const reply = room && !doing ? foldedReply ?? delivered(rows.at(-1)) : undefined;
  const seen = useRef<{ room: string; run: string } | null>(null);
  useEffect(() => {
    if (!room || seen.current?.room !== room) seen.current = null;
    if (room && run) seen.current = { room, run };
    if (doing) return dot.set(doing);
    if (reply && seen.current?.run === reply) {
      seen.current = null;
      return dot.set('done');
    }
  }, [room, run, doing, reply]);
}

/** Tico's Dot while its chat is not drawn (the sheet folded and not opened yet): what the chat would show of Tico's
    runs and of a send on its way, from the live runs and the timeline already held, never reading the timeline. */
export function TicoDot({ id }: { id: string }): null {
  useFollow({ thread: id });
  const held = useInfiniteQuery({ ...timelineQuery(id), enabled: false });
  // With no timeline yet, the cache patcher skips this thread. Use the same
  // message event directly and keep only the run id, never the reply text.
  const [reply, setReply] = useState<string>();
  useEffect(() => {
    if (held.data) return;
    return onTopic<MessageEvent<ChatMessage>>('messages', (events) => {
      for (const e of events) {
        if (e.deleted || (e.thread_id ?? e.conversation_id) !== id) continue;
        const turn = delivered(e.message);
        if (turn) setReply(turn);
      }
    });
  }, [held.data, id]);
  useDot(id, withUnsent(rowsOf(held.data), useUnsent(id)), useReplying(id), held.data ? undefined : reply);
  return null;
}

// The runs and waits a chat shows move with the stream from the start, whether or not a chat has drawn yet.
installConversationLive();
