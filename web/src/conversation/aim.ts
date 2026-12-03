import { createContext, useContext } from 'react';
import { readPref, writePref } from '@/prefs';
import type { ChatMessage } from './types';

/* Whom a task's Comments box writes to (paradigms v3.2, composer token): a chip in the box, removable with ×. "↩ QA:
   Which DSN should…" answers that ❓ by name, or replies to a message; "@RO" names someone; "↩ RO: changes to Release
   report" sends the note of Request changes, from a box of its own. None: a plain comment, which answers no ❓. */

/** Request changes on one approval, as it was shown when pressed: its requirement and the version and visit it was
    asked on (the request's `key`), so the note never settles a newer one. `pin` names that version in its draft. */
export interface AimChanges {
  requirement: string;
  on?: { page_version: string; visit_id?: string };
  pin: string;
}

export interface Aim {
  /** Which target this is: the same key is the same chip. */
  key: string;
  /** Whom the chip names; empty while who asked is not known yet ("↩ Which DSN should…"). */
  who: string;
  /** After the name, a few of the words it is about ("Which DSN should…"): a ↩ chip. None: an @ token. */
  words?: string;
  /** An @ token's words, put first in what is sent: whom it names, as `mentions` in backend/threads.py reads them. */
  at?: string;
  /** The ❓ a send answers by name (`ask`). */
  ask?: string;
  /** The message a send replies to (`in_reply_to`), quoted in one line on the sent row. */
  replyTo?: ChatMessage;
  /** Request changes' note, sent as that answer from a box of its own, never as a comment. */
  changes?: AimChanges;
  /** The box's words while it is aimed here ("What should change?"). */
  label?: string;
}

/** A ↩ chip's few words: the first three of the line, "…" when there are more. */
export function aimWords(line: string | null | undefined): string {
  const words = (line ?? '').trim().split(/\s+/).filter(Boolean);
  return words.length > 3 ? `${words.slice(0, 3).join(' ')}…` : words.join(' ');
}

/** The ❓ a message asks `me` (`refs.question`, backend/question_marks.py), as a wait names it (`qmark:<id>`): a Reply
    to it answers it by name. Whether it is still open the server says (409 `answered`: the send then answers nothing). */
export function questionAsk(m: ChatMessage, me: string | undefined): string | undefined {
  const q = m.refs?.question as { id?: unknown; to?: unknown } | undefined;
  return me && m.sender_id !== me && typeof q?.id === 'string' && q.id && q.to === me ? `qmark:${q.id}` : undefined;
}

/** Whom a box writes to, kept with its draft: one the person picked (↩), the default as it stood when they began typing
    (`typed`; left out while nothing is typed: the default now), a plain comment (× taken), and Request changes open
    over it (`changes`, its note a draft of its own). A reload or another view and back restores it before Send. */
export interface AimState {
  picked: Aim | null;
  typed?: Aim | null;
  plain: boolean;
  changes: Aim | null;
}

export const NO_AIM: AimState = { picked: null, plain: false, changes: null };

/** As long as a draft is kept (Composer). */
const AIM_KEEP_MS = 30 * 86_400_000;
const aimKey = (who: string, box: string) => `aim.v1:${who}:${box}`;

/** A message as a chip keeps it: what its Reply and its quote need, the words cut short. */
const kept = (m: ChatMessage): ChatMessage => ({
  id: m.id,
  ...(m.thread_id && { thread_id: m.thread_id }),
  ...(m.conversation_id && { conversation_id: m.conversation_id }),
  ...(m.sender_id && { sender_id: m.sender_id }),
  ...(m.sender_name && { sender_name: m.sender_name }),
  body: (m.body ?? '').slice(0, 300),
});
const keep = (a: Aim | null | undefined) => (a ? { ...a, ...(a.replyTo && { replyTo: kept(a.replyTo) }) } : a);

export function readAims(who: string | undefined, box: string): AimState {
  if (!who) return NO_AIM;
  const d = readPref<(AimState & { at: number }) | null>(aimKey(who, box), null);
  if (!d || typeof d.at !== 'number' || Date.now() - d.at >= AIM_KEEP_MS) return NO_AIM;
  return { picked: d.picked ?? null, ...('typed' in d && { typed: d.typed ?? null }), plain: !!d.plain, changes: d.changes ?? null };
}

export function writeAims(who: string, box: string, s: AimState): void {
  const empty = !s.picked && s.typed === undefined && !s.plain && !s.changes;
  writePref(aimKey(who, box), empty ? null : { picked: keep(s.picked), ...(s.typed !== undefined && { typed: keep(s.typed) }), plain: s.plain, changes: keep(s.changes), at: Date.now() });
}

/** Inside a task's Comments: aims its box at a target (Request changes on an approval's row), with what sends it
    there and then (its card's own send, which holds the card through it). Null anywhere else, where a card keeps its
    own field. */
export const AimContext = createContext<((aim: Aim, send?: (text: string) => Promise<boolean>) => void) | null>(null);

export const useAimBox = () => useContext(AimContext);
