// A thread's icon, with no model: the first rule in words.json with a word in its text (the thread's first message,
// which names it), else a plain shape and hue from a hash of its id. The same thread always gets the same icon.
import { GLYPHS, HUES, SHAPES, type Glyph } from './glyphs';
import WORDS from './words.json';

export interface ThreadIcon {
  glyph: Glyph;
  hue: number;
}

interface Rule {
  icon: string;
  hue: number;
  words: string[];
}

const RULES = (WORDS as Rule[]).filter((r): r is Rule & { icon: Glyph } => r.icon in GLYPHS);

/** FNV-1a over the id's characters: small, steady across browsers. */
export function hashId(id: string): number {
  let h = 2166136261;
  for (const c of id) {
    h ^= c.charCodeAt(0);
    h = Math.imul(h, 16777619);
  }
  return h >>> 0;
}

/** The words of a text, lower case, each also without a plural "s" ("invoices" matches "invoice"). */
function wordsOf(text: string): Set<string> {
  const out = new Set<string>();
  for (const w of text.toLowerCase().match(/[a-z0-9]+/g) ?? []) {
    out.add(w);
    if (w.length > 3 && w.endsWith('s')) out.add(w.slice(0, -1));
  }
  return out;
}

export function iconFor(text: string, id: string): ThreadIcon {
  const words = wordsOf(text);
  for (const r of RULES) if (r.words.some((w) => words.has(w))) return { glyph: r.icon, hue: r.hue };
  const h = hashId(id);
  return { glyph: SHAPES[h % SHAPES.length]!, hue: HUES[(h >>> 8) % HUES.length]! };
}
