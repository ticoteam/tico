import { useEffect, useState } from 'react';
import { closeToast, toast } from '@/kit/Toast';

/** How long a triage stays undoable before it is sent. */
export const UNDO_MS = 5000;

/** How a waiting write is sent: `keepalive` when the page is going (fetch's keepalive outlives it). */
export type Send = (opts: { keepalive: boolean }) => Promise<unknown>;

interface Waiting {
  timer: ReturnType<typeof setTimeout>;
  run: Send;
  undo: () => void;
  toastId: string;
}

/**
 * Triage the Inbox sends late: the card leaves at once, and the write (read, archive, Done) goes only after UNDO_MS,
 * so Undo needs no server undo; it cancels a write that was never sent. Each write is one request, so a page that goes
 * mid-way never leaves half of it. Leaving the page sends what is waiting at once (`flush`); the tab hiding or closing
 * sends it with keepalive, so the browser finishes it after the page is gone.
 */
export class Commits {
  private waiting = new Map<string, Waiting>();

  /** Wait to send `run` for the item `key`; Undo cancels it and calls `undo` (the card comes back). */
  schedule(key: string, text: string, run: Send, undo: () => void, ms = UNDO_MS) {
    this.send(key);
    const toastId = toast({
      text,
      timeout: ms,
      action: {
        label: 'Undo',
        run: () => {
          if (this.cancel(key)) undo();
        },
      },
    });
    const timer = setTimeout(() => this.send(key), ms);
    this.waiting.set(key, { timer, run, undo, toastId });
  }

  /** Undo the most recently scheduled pending triage (e.g. keyboard Z): whether anything was undone. */
  undoLast(): boolean {
    let lastKey: string | undefined;
    for (const k of this.waiting.keys()) lastKey = k;
    if (lastKey === undefined) return false;
    const w = this.waiting.get(lastKey);
    if (!w || !this.cancel(lastKey)) return false;
    w.undo();
    return true;
  }

  /** Cancel what waits for `key`: whether anything did. */
  cancel(key: string): boolean {
    const w = this.waiting.get(key);
    if (!w) return false;
    clearTimeout(w.timer);
    closeToast(w.toastId);
    this.waiting.delete(key);
    return true;
  }

  /** Send what waits for `key` now. Its own `run` says what went wrong: nothing is thrown here. */
  send(key: string, keepalive = false) {
    const w = this.waiting.get(key);
    if (!w) return;
    clearTimeout(w.timer);
    this.waiting.delete(key);
    void w.run({ keepalive }).catch(() => undefined);
  }

  /** Send everything that waits, now (`keepalive` as the page goes). */
  flush(keepalive = false) {
    for (const key of [...this.waiting.keys()]) this.send(key, keepalive);
  }

  get size() {
    return this.waiting.size;
  }
}

/** One page's waiting triage, sent when the page unmounts, and with keepalive when the tab hides for good or closes. */
export function useCommits(): Commits {
  const [commits] = useState(() => new Commits());
  useEffect(() => {
    const going = () => commits.flush(true);
    window.addEventListener('pagehide', going);
    window.addEventListener('beforeunload', going);
    return () => {
      window.removeEventListener('pagehide', going);
      window.removeEventListener('beforeunload', going);
      commits.flush();
    };
  }, [commits]);
  return commits;
}
