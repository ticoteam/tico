import { createContext, memo, use, useCallback, useInsertionEffect, useLayoutEffect, useRef, type KeyboardEvent, type ReactElement, type ReactNode } from 'react';
import { Dialog as BaseDialog } from '@base-ui/react/dialog';
import { FillContext } from '@/kit/Button';
import { sheetRef } from '@/kit/Popover';
import { isComposing } from '@/lib/keyboard';
import './Dialog.css';

export type DialogProps = {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** Over the title: where you are in a few steps, a way back, the Dot. */
  lead?: ReactNode;
  /** A question or a name, in sentence case. */
  title: string;
  /** One line under the title. */
  description?: ReactNode;
  /** Fields, when the dialog asks for something. */
  children?: ReactNode;
  /** The buttons at the foot, plain then filled. The filled one names the act ("Delete task"). Left out when the
      children end in their own foot (a form whose submit button is in it). */
  actions?: ReactNode;
  /** A confirm: it must be answered, so a click outside does not close it. */
  alert?: boolean;
  /** A button that opens it; without one, focus goes back to whatever had it. */
  trigger?: ReactElement;
  /** A dialog with its own look beside `modal` (the first run's `wl`). */
  className?: string;
};

/** The words typed into the dialog itself: not its search, nor a layer opened from it (its events bubble here too). */
const isText = (e: { currentTarget: Element; target: EventTarget }) =>
  e.target instanceof HTMLElement &&
  e.currentTarget.contains(e.target) &&
  e.target.matches('textarea, input:not([type="checkbox"], [type="radio"], [type="file"], [type="range"], [role="combobox"])') &&
  !e.target.closest('.search');

/** Enter in a one-line field presses the filled button, as in a form. A `<form>` does its own. */
function pressOnEnter(e: KeyboardEvent<HTMLElement>) {
  if (e.key !== 'Enter' || e.repeat || e.defaultPrevented || e.shiftKey || e.metaKey || e.ctrlKey || e.altKey || isComposing(e)) return;
  if (!isText(e) || !(e.target instanceof HTMLInputElement) || e.target.form) return;
  const fill = e.currentTarget.querySelector<HTMLButtonElement>('.modal-row .btn-fill');
  if (!fill) return;
  e.preventDefault();
  fill.click();
}

/** The dialog this one was opened from is on its way out, and takes it along. */
const Leaving = createContext(false);

/** What the dialog says. On its way out it keeps what it said last: its page has often let go of the record by then, and
    a dialog that empties shrinks while it fades. */
const Said = memo(
  ({ children }: { open: boolean; children: ReactNode }) => <FillContext value>{children}</FillContext>,
  (_, next) => !next.open,
);

/** What fades of a dialog: its dim and its window. */
const FADES = '.kit-scrim, .kit-modal';

/** A page that stops drawing its open dialog (`{asking && <Dialog open …>}`) takes it away in one frame. A picture of it,
    which nothing can reach, leaves in its place the way a dialog that closes itself does. */
function leaveBehind(popup: HTMLElement | null) {
  const layer = popup?.closest('.dialog-stack');
  const home = layer?.parentElement;
  if (!popup?.hasAttribute('data-open') || !popup.getAnimations || !layer || !home || layer.querySelector('iframe, video')) return;
  const picture = layer.cloneNode(true) as HTMLElement;
  const scrolled = [...layer.querySelectorAll('*')].map((el) => el.scrollTop);
  // one closed while it was still coming in leaves from where it had got to
  const looks = [...layer.querySelectorAll(FADES)].map((el) => {
    const { opacity, transform } = getComputedStyle(el);
    return { opacity, transform };
  });
  picture.inert = true;
  picture.setAttribute('aria-hidden', 'true');
  // no longer a dialog to what asks whether one is open (lib hasOpenModal), or Escape does nothing while it fades
  for (const el of picture.querySelectorAll('.kit-modal')) el.removeAttribute('role');
  // nor open, or it would fade in (Dialog.css) where it is to fade out
  for (const el of picture.querySelectorAll('[data-open]')) el.removeAttribute('data-open');
  queueMicrotask(() => {
    // only hidden for a moment, or gone with the dialog under it, whose picture has it
    if (popup.isConnected || !home.isConnected) return;
    home.append(picture);
    picture.querySelectorAll('*').forEach((el, i) => scrolled[i] && (el.scrollTop = scrolled[i]));
    const fading = [...picture.querySelectorAll<HTMLElement>(FADES)];
    fading.forEach((el, i) => Object.assign(el.style, looks[i]));
    void picture.offsetHeight; // drawn as it was first, so that it has somewhere to leave from
    for (const el of fading) {
      el.style.removeProperty('opacity');
      el.style.removeProperty('transform');
      el.setAttribute('data-ending-style', '');
    }
    // a busy button in it breathes without end: only what ends is waited for
    const ending = picture.getAnimations({ subtree: true }).filter((a) => a.effect?.getComputedTiming().endTime !== Infinity);
    void Promise.allSettled(ending.map((a) => a.finished)).then(() => picture.remove());
  });
}

/** A dialog over a dimmed app. Focus stays inside while it is open and goes back when it closes. Escape closes it, and so
    does a press outside until something is typed. */
export function Dialog({ open: asked, onOpenChange, lead, title, description, children, actions, alert = false, trigger, className }: DialogProps) {
  const open = !use(Leaving) && asked;
  const from = useRef<Element | null>(null);
  const typed = useRef(false);
  // before the popup's autoFocus, which runs with layout effects
  useInsertionEffect(() => {
    if (!open) return;
    typed.current = false;
    from.current = document.activeElement;
  }, [open]);
  const box = useRef<HTMLElement | null>(null);
  const popup = useCallback((el: HTMLElement | null) => {
    if (!el) return;
    box.current = el;
    return sheetRef(el);
  }, []);
  useLayoutEffect(() => () => leaveBehind(box.current), []); // this runs while what it drew still stands
  // Focus goes back to what opened it, unless closing sent it somewhere. Left to itself Base UI misses when a field
  // inside has `autoFocus`: the field had focus by the time it looked, so it picks the opener of some earlier layer.
  const goBack = useCallback(() => {
    const now = document.activeElement;
    if (now && now !== document.body && !box.current?.contains(now)) return false;
    return from.current instanceof HTMLElement && from.current.isConnected ? from.current : true;
  }, []);
  return (
    <BaseDialog.Root
      open={open}
      onOpenChange={(next, details) => {
        if (!next && typed.current && details.reason === 'outside-press') return details.cancel();
        onOpenChange(next);
      }}
      disablePointerDismissal={alert}
    >
      {trigger && <BaseDialog.Trigger render={trigger} />}
      <BaseDialog.Portal className="dialog-stack">
        <BaseDialog.Backdrop className="scrim kit-scrim" forceRender />
        <BaseDialog.Viewport className="scrim kit-viewport">
          <BaseDialog.Popup
            ref={popup}
            finalFocus={goBack}
            className={className ? `modal kit-modal ${className}` : 'modal kit-modal'}
            role={alert ? 'alertdialog' : 'dialog'}
            onKeyDown={pressOnEnter}
            onInput={(e) => {
              if (isText(e)) typed.current = true;
            }}
          >
            <Leaving value={!open}>
              <Said open={open}>
                {lead}
                <BaseDialog.Title>{title}</BaseDialog.Title>
                {description && <BaseDialog.Description>{description}</BaseDialog.Description>}
                {children}
                {actions !== undefined && <div className="modal-row">{actions}</div>}
              </Said>
            </Leaving>
          </BaseDialog.Popup>
        </BaseDialog.Viewport>
      </BaseDialog.Portal>
    </BaseDialog.Root>
  );
}
