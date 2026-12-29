/* Text cut short with "…" shows in full on hover, wherever it is: one listener for the whole app, so no row has to
   say its own words again in a `title`. A title the page wrote itself wins. */

const LONGEST = 300;
/** How far up from what the pointer is over the cut box may be: a name's own bold or icon is over it, a page is not. */
const UP = 3;

function isCut(el: HTMLElement): boolean {
  const wide = el.scrollWidth > el.clientWidth;
  const tall = el.scrollHeight > el.clientHeight;
  if (!el.clientWidth || !(wide || tall)) return false;
  const s = getComputedStyle(el);
  return (wide && s.textOverflow === 'ellipsis') || (tall && Number(s.webkitLineClamp) > 0);
}

export function showCutText(): void {
  let shown: HTMLElement | null = null;
  document.addEventListener('pointerover', (e) => {
    const over = e.target;
    if (e.pointerType !== 'mouse' || !(over instanceof Element) || shown?.contains(over)) return;
    // taken off again on the way out: the words may be others the next time
    shown?.removeAttribute('title');
    shown = null;
    if (over.closest('[title]')) return;
    let el: Element | null = over;
    for (let up = 0; el && up <= UP; up++, el = el.parentElement) {
      if (!(el instanceof HTMLElement) || !isCut(el)) continue;
      const words = (el.innerText ?? el.textContent).trim();
      if (!words) return;
      el.title = words.length > LONGEST ? `${words.slice(0, LONGEST)}…` : words;
      shown = el;
      return;
    }
  });
}
