import { blockStarts } from '@/kit/Markdown';
import { unTitled } from './parts';

const NEWLINE = /\r\n|\r/g;
/** Where a link leads is not drawn, so its letters are never taken for the words around it. Same length. */
const noAddresses = (s: string) => s.replace(/\]\([^()\n]*\)/g, (m) => '\0'.repeat(m.length));

/** How far into `raw` (Markdown) the drawn words `before` reach: each drawn letter is found in turn, and the marks
    between them are passed over. */
function reach(raw: string, before: string): number {
  const from = noAddresses(raw);
  let at = 0;
  for (const c of before) {
    // a drawn space may be a line end in the text
    const next = /\s/.test(c) ? from.slice(at).search(/\s/) : from.indexOf(c, at) - at;
    if (next >= 0) at += next + c.length;
  }
  return at;
}

/** The place in a doc's text (as a textarea counts it) of the caret a press left in `box`, the doc drawn by
    `Markdown` without its title line. 0 when the press was on no block. */
export function pressedAt(box: Element, body: string, title: string): number {
  const text = body.replace(NEWLINE, '\n');
  const shown = unTitled(text, title);
  const top = text.length - shown.length;
  const caret = getSelection();
  const node = caret?.anchorNode;
  if (!caret || !node) return 0;
  // Markdown draws one element for each block, in order
  const i = [...box.children].findIndex((el) => el.contains(node));
  const starts = blockStarts(shown);
  const start = starts[i];
  if (start === undefined) return 0;
  const before = document.createRange();
  before.selectNodeContents(box.children[i]!);
  before.setEnd(node, caret.anchorOffset);
  return top + start + reach(shown.slice(start, starts[i + 1]).trimEnd(), before.toString());
}
