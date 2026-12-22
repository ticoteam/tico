import { useCallback, useInsertionEffect, useRef, type KeyboardEvent, type ReactElement, type ReactNode } from 'react';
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

/** A dialog over a dimmed app. Focus stays inside while it is open and goes back when it closes. Escape closes it, and so
    does a press outside until something is typed. */
export function Dialog({ open, onOpenChange, lead, title, description, children, actions, alert = false, trigger, className }: DialogProps) {
  const from = useRef<Element | null>(null);
  const typed = useRef(false);
  // before the popup's autoFocus, which runs with layout effects
  useInsertionEffect(() => {
    if (!open) return;
    typed.current = false;
    from.current = document.activeElement;
  }, [open]);
  // When the popup leaves and takes focus with it, focus goes back to what opened it. Base UI misses that when a field
  // inside has `autoFocus`: by the time it looks, the field has focus, not the opener.
  const popup = useCallback((el: HTMLElement | null) => {
    const stop = sheetRef(el);
    return () => {
      stop?.();
      queueMicrotask(() => {
        const opener = from.current;
        if (document.activeElement === document.body && opener instanceof HTMLElement && opener.isConnected) opener.focus({ preventScroll: true });
      });
    };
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
            className={className ? `modal kit-modal ${className}` : 'modal kit-modal'}
            role={alert ? 'alertdialog' : 'dialog'}
            onKeyDown={pressOnEnter}
            onInput={(e) => {
              if (isText(e)) typed.current = true;
            }}
          >
            <FillContext value>
              {lead}
              <BaseDialog.Title>{title}</BaseDialog.Title>
              {description && <BaseDialog.Description>{description}</BaseDialog.Description>}
              {children}
              {actions !== undefined && <div className="modal-row">{actions}</div>}
            </FillContext>
          </BaseDialog.Popup>
        </BaseDialog.Viewport>
      </BaseDialog.Portal>
    </BaseDialog.Root>
  );
}
