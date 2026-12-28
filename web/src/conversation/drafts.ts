// Words typed but not sent, kept in this browser. No component here: the first page load reads this file (queries.ts), and a
// component would bring its styles along.
import { readPref, removePref, writePref } from '@/prefs';

const DRAFT_KEEP_MS = 30 * 86_400_000;

interface Draft {
  text: string;
  at: number;
}

/** A draft per person and conversation (architecture.md 4, drafts): `tico-next:draft.v1:<person>:<conversation>`. */
export const draftKey = (who: string, id: string) => `draft.v1:${who}:${id}`;

// Typed words wait here a moment before they are stored: each store is a synchronous localStorage write and wakes
// every preference's readers, once per key press. A read sees them at once; they are stored when typing pauses, and at
// once on a send or a clear, when the box goes, and when the page hides or leaves.
const DRAFT_SETTLE_MS = 300;
const typed = new Map<string, string>();
let settle: ReturnType<typeof setTimeout> | undefined;

const storeDraft = (key: string, text: string) => writePref<Draft | null>(key, text ? { text, at: Date.now() } : null);

/* The words of messages that were not sent (queries.ts), by the box they were written in: a page loaded again puts them
   back in that box, before what was typed there since. Never their files. */
const unsentKey = (who: string) => `unsent.v1:${who}`;
const readUnsent = (who: string) => readPref<Record<string, Draft>>(unsentKey(who), {});
const broughtBack = new Set<string>();

function bringBack(who: string): void {
  if (broughtBack.has(who)) return;
  broughtBack.add(who);
  const left = Object.entries(readUnsent(who));
  if (!left.length) return;
  removePref(unsentKey(who));
  for (const [box, d] of left)
    if (Date.now() - d.at < DRAFT_KEEP_MS) writeDraft(who, box, [d.text, readDraft(who, box)].filter((t) => t.trim()).join('\n\n'));
}

/** What the messages of a box not sent say, kept until they are sent (''). */
export function keepUnsentWords(who: string, box: string, text: string): void {
  bringBack(who);
  const { [box]: was, ...rest } = readUnsent(who);
  if (text) writePref(unsentKey(who), { ...rest, [box]: { text, at: Date.now() } });
  else if (was && Object.keys(rest).length) writePref(unsentKey(who), rest);
  else if (was) removePref(unsentKey(who));
}

export function readDraft(who: string, id: string): string {
  bringBack(who);
  const waiting = typed.get(draftKey(who, id));
  if (waiting !== undefined) return waiting;
  const d = readPref<Draft | null>(draftKey(who, id), null);
  return d && typeof d.text === 'string' && Date.now() - d.at < DRAFT_KEEP_MS ? d.text : '';
}

/** Store a draft now (a clear, a failed send's words put back). */
export function writeDraft(who: string, id: string, text: string): void {
  const key = draftKey(who, id);
  typed.delete(key);
  storeDraft(key, text);
}

/** Store a draft once typing pauses; readDraft answers it meanwhile. */
export function typeDraft(who: string, id: string, text: string): void {
  typed.set(draftKey(who, id), text);
  clearTimeout(settle);
  settle = setTimeout(flushDrafts, DRAFT_SETTLE_MS);
}

/** Store every draft still waiting. */
export function flushDrafts(): void {
  clearTimeout(settle);
  settle = undefined;
  const waiting = [...typed];
  typed.clear();
  for (const [key, text] of waiting) storeDraft(key, text);
}

if (typeof window !== 'undefined') {
  window.addEventListener('pagehide', flushDrafts);
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'hidden') flushDrafts();
  });
}
