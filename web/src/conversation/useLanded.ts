import { useEffect, useState } from 'react';

/** How long loaded messages wait for the cards that go among them. */
const WAIT = 1500;

/** Whether a chat may show its messages: once they are read (`ready`) and what is drawn among them (an approval's card, a
    task's Review › row) is no longer on its way (`more`), so a card landing late never pushes what is being read. It
    waits for that only as the chat first loads, and for `WAIT` at most; a chat already read here shows at once. */
export function useLanded(id: string, ready: boolean, more: boolean): boolean {
  const [seen, setSeen] = useState({ id, landed: ready });
  const now = seen.id === id ? seen : { id, landed: ready };
  const landed = now.landed || (ready && !more);
  if (seen.id !== id || landed !== now.landed) setSeen({ id, landed });
  const waiting = ready && !landed;
  useEffect(() => {
    if (!waiting) return;
    const t = setTimeout(() => setSeen({ id, landed: true }), WAIT);
    return () => clearTimeout(t);
  }, [id, waiting]);
  return landed;
}
