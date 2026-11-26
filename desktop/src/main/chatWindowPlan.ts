// What opening an agent's chat window does (platforms.md 4.6 for the call window it copies). Pure: chatWindows.ts
// applies it. Each window holds its own live stream, and a browser shares a handful of connections per site, so a
// company gets a few windows, never an unbounded number.

/** At most this many chat windows per company. */
export const CHAT_WINDOW_CAP = 6;

/** failed: its page did not load (offline, the server down), so the window shows nothing until it loads again. */
export type OpenChat = { companyId: string; agent: string; failed?: boolean };

/** 'focus': that agent's window is open already; 'reload': it is, but its page failed to load, so it loads again and
    comes forward; 'open': a new one; 'full': the company holds the cap already. */
export function chatWindowStep(open: readonly OpenChat[], companyId: string, agent: string): 'focus' | 'reload' | 'open' | 'full' {
  const mine = open.filter((w) => w.companyId === companyId);
  const same = mine.find((w) => w.agent === agent);
  if (same) return same.failed ? 'reload' : 'focus';
  return mine.length >= CHAT_WINDOW_CAP ? 'full' : 'open';
}
