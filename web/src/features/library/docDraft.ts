/* Doc text not on the server yet, kept in this browser per person and doc until a save of it is answered: a reload, a
   closed tab or a page left before the save cannot lose it. As a chat's drafts (conversation/drafts.ts), it is stored
   once typing pauses, and at once when the page hides or leaves. */
import { readPref, removePref, writePref } from '@/prefs';

/** What was typed, and the version it was typed on (0: a doc not made yet). */
export interface DocDraft {
  text: string;
  version: number;
}

export const docDraftKey = (who: string, doc: string) => `doc-draft.v2:${who}:${doc}`;

const SETTLE_MS = 300;
const typed = new Map<string, DocDraft>();
let settle: ReturnType<typeof setTimeout> | undefined;

export const readDocDraft = (key: string): DocDraft | null => typed.get(key) ?? readPref<DocDraft | null>(key, null);

/** Keep what is typed, stored once typing pauses. */
export function typeDocDraft(key: string, draft: DocDraft): void {
  typed.set(key, draft);
  clearTimeout(settle);
  settle = setTimeout(storeDocDrafts, SETTLE_MS);
}

/** Store what is still waiting, now. */
export function storeDocDrafts(): void {
  clearTimeout(settle);
  settle = undefined;
  const waiting = [...typed];
  typed.clear();
  for (const [key, draft] of waiting) writePref(key, draft);
}

export function dropDocDraft(key: string): void {
  typed.delete(key);
  removePref(key);
}

/** `text` is saved as `version`: forget it, or, when more was typed meanwhile, keep that as typed on `version`. */
export function savedDocDraft(key: string, text: string, version: number): void {
  const left = readDocDraft(key);
  if (!left) return;
  if (left.text === text) dropDocDraft(key);
  else if (left.version < version) typeDocDraft(key, { ...left, version });
}

if (typeof window !== 'undefined') {
  window.addEventListener('pagehide', storeDocDrafts);
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'hidden') storeDocDrafts();
  });
}
