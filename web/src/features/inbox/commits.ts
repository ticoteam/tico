import { useEffect, useState } from 'react';
import { closeToast, toast } from '@/kit/Toast';

/** How long a triage stays undoable before it is sent. */
export const UNDO_MS = 5000;

interface Waiting {
  timer: ReturnType<typeof setTimeout>;
  run: () => Promise<unknown>;
  toastId: string;
}

/**
 * Triage the Inbox sends late: the card leaves at once, and the write (read, archive, Done) goes only after UNDO_MS,
 * so Undo needs no server undo; it cancels a write that was never sent. Leaving the page, or the tab, sends what is
 * waiting at once (`flush`): a triage the person saw happen is never lost.
 */
export class Commits {
  private waiting = new Map<string, Waiting>();

  constructor(private readonly failed: (text: string) => void = (text) => void toast({ text, kind: 'failed' })) {}

  /** Wait to send `run` for the item `key`; Undo cancels it and calls `undo` (the card comes back). */
  schedule(key: string, text: string, run: () => Promise<unknown>, undo: () => void, ms = UNDO_MS) {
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
    this.waiting.set(key, { timer, run, toastId });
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

  /** Send what waits for `key` now. */
  send(key: string) {
    const w = this.waiting.get(key);
    if (!w) return;
    clearTimeout(w.timer);
    this.waiting.delete(key);
    w.run().catch(() => this.failed("Couldn't save that triage"));
  }

  /** Send everything that waits, now. */
  flush() {
    for (const key of [...this.waiting.keys()]) this.send(key);
  }

  get size() {
    return this.waiting.size;
  }
}

/** One page's waiting triage, sent when the page unmounts, the tab hides for good or the window closes. */
export function useCommits(): Commits {
  const [commits] = useState(() => new Commits());
  useEffect(() => {
    const flush = () => commits.flush();
    window.addEventListener('pagehide', flush);
    window.addEventListener('beforeunload', flush);
    return () => {
      window.removeEventListener('pagehide', flush);
      window.removeEventListener('beforeunload', flush);
      commits.flush();
    };
  }, [commits]);
  return commits;
}
