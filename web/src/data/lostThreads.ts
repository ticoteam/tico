// Threads the reader lost in this load (a `gone` event, live/patch.ts), newest last: the Inbox lets go of a card it
// kept on screen past its loaded pages (InboxPage) when its thread is one. Sign-out forgets them.

const lost = new Set<string>();
const KEPT = 500;

export const threadLost = (id: string): boolean => lost.has(id);

export function loseThread(id: string): void {
  lost.delete(id);
  lost.add(id);
  if (lost.size > KEPT) lost.delete(lost.values().next().value as string);
}

export function forgetLostThreads(): void {
  lost.clear();
}
