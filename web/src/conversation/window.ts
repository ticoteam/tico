import type { ChatMessage } from './types';

/** The time a chat's loaded messages cover, in ms: what a task's Comments draws its history inside. */
export interface StreamWindow {
  from: number;
  to: number;
}

/** A message the server stored and the reader may read, with a time: one that bounds the window. A pending send, a
    hidden row or one with no time says nothing of what was loaded. */
const bounds = (m: ChatMessage): number | null => {
  if (m.hidden || m.pending || m.id.startsWith('tmp:') || typeof m.seq !== 'number') return null;
  const at = Date.parse(m.created_at ?? '');
  return Number.isNaN(at) ? null : at;
};

/** From the oldest loaded message to the newest, or to when the newest page was last read when that is later (it is
    the live one: what happened since, a task closed with no word after, is inside it). Null with no such message. */
export function windowOf(rows: readonly ChatMessage[], readAt = 0): StreamWindow | null {
  const times = rows.map(bounds).filter((t): t is number => t !== null);
  if (!times.length) return null;
  const newest = Math.max(...times);
  return { from: Math.min(...times), to: Math.max(newest, readAt) };
}
