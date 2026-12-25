/* The on-screen keyboard, from visualViewport (platforms.md 2.3). iOS does not shrink the layout viewport for the
   keyboard; it shrinks the visual one and may pan it. `kb` is the height hidden under the keys and `top` is the pan,
   so a fixed layer shifted down by `top` and ending `kb` above its bottom fills exactly what can be seen. */

export type Keys = { kb: number; top: number; up: boolean };

const UP = 120; // ignores the iPad's shortcut bar

/** `panned`: the keys kept their height since the last call and only the pan moved, as it does under a finger that
    scrolls while they are up. */
export function watchKeyboard(onChange: (keys: Keys, panned: boolean) => void): () => void {
  const vv = window.visualViewport;
  if (!vv) return () => {};
  let raf = 0;
  let blur = 0;
  let last: Keys | null = null;
  const apply = () => {
    cancelAnimationFrame(raf);
    raf = requestAnimationFrame(() => {
      // times scale so a pinch zoom does not read as a keyboard
      const kb = Math.max(0, Math.round(window.innerHeight - vv.height * vv.scale));
      const up = kb > UP;
      // Ignore visualViewport pan jitter (rubber-band scroll) when the keyboard is down.
      const top = up ? Math.max(0, Math.round(vv.offsetTop)) : 0;
      const panned = last?.kb === kb;
      if (panned && last?.top === top) return;
      last = { kb, top, up };
      onChange(last, panned);
    });
  };
  const later = () => {
    clearTimeout(blur);
    blur = window.setTimeout(apply, 50);
  };
  vv.addEventListener('resize', apply);
  vv.addEventListener('scroll', apply);
  window.addEventListener('focusin', apply);
  window.addEventListener('focusout', later);
  apply();
  return () => {
    cancelAnimationFrame(raf);
    clearTimeout(blur);
    vv.removeEventListener('resize', apply);
    vv.removeEventListener('scroll', apply);
    window.removeEventListener('focusin', apply);
    window.removeEventListener('focusout', later);
  };
}

const AT_BOTTOM = 48;
const SCROLLERS = '[data-scroll], .chat-body';
/** Room kept over and under the field being typed in: a dialog's title and its buttons stay put over what scrolls. */
const CLEAR = 64;

/** The field being typed in, brought to the middle of its scroller where the keys left it out of sight. */
export function showField(scroller: HTMLElement): void {
  const field = document.activeElement;
  if (!field || field === scroller || !scroller.contains(field) || !field.matches('input, textarea, [contenteditable]')) return;
  const box = scroller.getBoundingClientRect();
  const at = field.getBoundingClientRect();
  // one taller than the room (a page's text) keeps its place: only it knows where its cursor is
  if (at.height > box.height - 2 * CLEAR || (at.top >= box.top + CLEAR && at.bottom <= box.bottom - CLEAR)) return;
  scroller.scrollTop += at.top + at.height / 2 - (box.top + box.height / 2);
}

/** Called before the keys change the height of `el`: the answer, called once it is laid out again, puts each scroller
    that sat at its end back there, and the one typed in at its field (a short page sits at its end too, and going there
    would take a field at its top away). `panned`: the one typed in is left where the person scrolls it. */
export function keepPlace(el: Element | null, panned: boolean): () => void {
  if (!el) return () => {};
  const field = document.activeElement;
  const typed = field?.matches('input, textarea, [contenteditable]') && el.contains(field) ? field.closest<HTMLElement>(SCROLLERS) : null;
  const ends = [...el.querySelectorAll<HTMLElement>(SCROLLERS)].filter((s) => s !== typed && s.scrollHeight - s.scrollTop - s.clientHeight < AT_BOTTOM);
  return () => {
    ends.forEach((s) => (s.scrollTop = s.scrollHeight));
    if (typed && !panned) showField(typed);
  };
}

/** A page opened at a dialog puts focus in it before anyone has touched the page, and the browser rings that as if a key
    had. The rings wait (tokens.css) for the first key or press. */
export function ringOnceUsed(): void {
  const page = document.documentElement;
  page.dataset.untouched = '';
  const used = () => {
    delete page.dataset.untouched;
    window.removeEventListener('keydown', used, true);
    window.removeEventListener('pointerdown', used, true);
  };
  window.addEventListener('keydown', used, true);
  window.addEventListener('pointerdown', used, true);
}

let closing = false;

/** True while the iPhone app closes the keyboard (closeKeyboard): a field that saves when it loses focus checks this
    and keeps its draft, unsaved, instead. Everything else a blur does (the phone bar, the composer's offline notice)
    runs as for any blur. */
export function closingKeyboard(): boolean {
  return closing;
}

/** The iPhone app has no Done bar over the keyboard (ios/TicoCore KeyboardBar): a drag down the page calls this to close
    the keyboard. The field loses focus as usual, but a field that saves on blur does not save (closingKeyboard); its
    own Enter or Save still saves. */
export function closeKeyboard(): void {
  const field = document.activeElement;
  if (!(field instanceof HTMLElement) || field === document.body) return;
  closing = true;
  try {
    field.blur();
  } finally {
    closing = false;
  }
}

/** An open modal dialog (excluding phone/sheet `.ly` layers, non-modal `.kit-toast` notifications, `.ring` call cards, and
    a dialog already closed that is still fading out). */
export const OPEN_DIALOG_SELECTOR =
  'dialog[open], :is([role="dialog"], [role="alertdialog"]):not(.ly, .kit-toast, .ring, [data-ending-style])';
/** An open modal overlay: a full-screen `<Viewer>` or any open modal dialog. */
export const OPEN_MODAL_SELECTOR = `.vw:not([data-ending-style]), ${OPEN_DIALOG_SELECTOR}`;

/** Whether a modal matching `selector` is open (or contains `target`). */
export function hasOpenModal(target?: EventTarget | null, selector = OPEN_MODAL_SELECTOR): boolean {
  return (
    (target instanceof Element && !!target.closest(selector)) ||
    (typeof document !== 'undefined' && !!document.querySelector(selector))
  );
}

/** Whether a keyboard event is confirming an IME composition (including Safari's post-compositionend `keyCode === 229`). */
export function isComposing(e: { isComposing?: boolean; nativeEvent?: { isComposing?: boolean; keyCode?: number }; keyCode?: number }): boolean {
  return !!(e.isComposing || e.nativeEvent?.isComposing || e.keyCode === 229 || e.nativeEvent?.keyCode === 229);
}
