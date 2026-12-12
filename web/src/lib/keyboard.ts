/* The on-screen keyboard, from visualViewport (platforms.md 2.3). iOS does not shrink the layout viewport for the
   keyboard; it shrinks the visual one and may pan it. `kb` is the height hidden under the keys and `top` is the pan,
   so a fixed layer shifted down by `top` and ending `kb` above its bottom fills exactly what can be seen. */

export type Keys = { kb: number; top: number; up: boolean };

const UP = 120; // ignores the iPad's shortcut bar

export function watchKeyboard(onChange: (keys: Keys) => void): () => void {
  const vv = window.visualViewport;
  if (!vv) return () => {};
  let raf = 0;
  let blur = 0;
  let last = '';
  const apply = () => {
    cancelAnimationFrame(raf);
    raf = requestAnimationFrame(() => {
      // times scale so a pinch zoom does not read as a keyboard
      const kb = Math.max(0, Math.round(window.innerHeight - vv.height * vv.scale));
      const up = kb > UP;
      // Ignore visualViewport pan jitter (rubber-band scroll) when the keyboard is down.
      const top = up ? Math.max(0, Math.round(vv.offsetTop)) : 0;
      const keys = { kb, top, up };
      const key = `${kb}:${top}`;
      if (key !== last) {
        last = key;
        onChange(keys);
      }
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

/** Scrollers in `el` that sit at their end now, so they can be put back there after the layout changes. */
export function stuckToBottom(el: Element | null): HTMLElement[] {
  if (!el) return [];
  return [...el.querySelectorAll<HTMLElement>('[data-scroll], .chat-body')].filter(
    (s) => s.scrollHeight - s.scrollTop - s.clientHeight < AT_BOTTOM,
  );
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

/** An open modal dialog (excluding phone/sheet `.ly` layers, non-modal `.kit-toast` notifications, and `.ring` call cards). */
export const OPEN_DIALOG_SELECTOR = 'dialog[open], [role="dialog"]:not(.ly):not(.kit-toast), [role="alertdialog"]:not(.kit-toast):not(.ring)';
/** An open modal overlay: a full-screen `<Viewer>` or any open modal dialog. */
export const OPEN_MODAL_SELECTOR = `.vw, ${OPEN_DIALOG_SELECTOR}`;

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
