import { createContext, useContext } from 'react';
import type { ChatMessage } from './types';

/* Whom a task's Comments box writes to (paradigms v3.2, composer token): a chip in the box, removable with ×. "↩ QA:
   Which DSN should…" answers that ❓ by name, or replies to a message; "@RO" names someone; "↩ RO: changes to Release
   report" sends the note of Request changes. None: a plain comment, which answers no ❓. */

export interface Aim {
  /** Which target this is: the same key is the same chip. */
  key: string;
  /** Whom the chip names. */
  who: string;
  /** After the name, a few of the words it is about ("Which DSN should…"): a ↩ chip. None: an @ token. */
  words?: string;
  /** An @ token's words, put first in what is sent: whom it names, as `mentions` in backend/threads.py reads them. */
  at?: string;
  /** The ❓ a send answers by name (`ask`). */
  ask?: string;
  /** The message a send replies to (`in_reply_to`), quoted in one line on the sent row. */
  replyTo?: ChatMessage;
  /** Its own send in place of a comment (Request changes' note): resolves with whether it was taken. */
  send?: (text: string) => Promise<boolean>;
  /** The box's words while it is aimed here ("What should change?"). */
  label?: string;
}

/** A ↩ chip's few words: the first three of the line, "…" when there are more. */
export function aimWords(line: string | null | undefined): string {
  const words = (line ?? '').trim().split(/\s+/).filter(Boolean);
  return words.length > 3 ? `${words.slice(0, 3).join(' ')}…` : words.join(' ');
}

/** Inside a task's Comments: aims its box at a target (Request changes on an approval's row). Null anywhere else, where
    a card keeps its own field. */
export const AimContext = createContext<((aim: Aim) => void) | null>(null);

export const useAimBox = () => useContext(AimContext);
