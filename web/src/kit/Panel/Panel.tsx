import { useEffect, useInsertionEffect, useRef, type ReactNode } from 'react';
import { IconButton } from '@/kit/IconButton';
import './Panel.css';

export type PanelProps = {
  /** Names the panel for a screen reader. */
  label: string;
  /** The thing open in it, when its label is not enough to tell it from another: `routine:<id>`. */
  place?: string;
  /** What starts the head: usually `<b>` and the name. */
  head: ReactNode;
  /** Quiet buttons at the head's right, before the close button. */
  actions?: ReactNode;
  /** `.rail-sec` sections. */
  children: ReactNode;
  /** Buttons for the whole panel. */
  foot?: ReactNode;
  onClose: () => void;
  /** False leaves the x out: the head has its own way back (a phone's back arrow). Escape still closes. */
  x?: boolean;
  /** Added to the sheet's classes, for a panel of one kind (a record, a form). */
  className?: string;
};

/**
 * The side panel: its own sheet, with a head, sections and a foot. Where it sits (beside the page or over it) is the
 * shell's call. Focus goes to its `autoFocus` field, or the panel. It closes with its x or Escape, and focus goes back to
 * whatever opened it, usually a row.
 */
export function Panel({ label, place = label, head, actions, children, foot, onClose, x = true, className }: PanelProps) {
  const sheet = useRef<HTMLElement>(null);
  const close = useRef(onClose);
  useEffect(() => {
    close.current = onClose;
  });
  const from = useRef<Element | null>(null);
  // before a field's autoFocus, which runs with layout effects
  useInsertionEffect(() => {
    from.current = document.activeElement;
  }, []);
  useEffect(() => {
    const opener = from.current instanceof HTMLElement ? from.current : null;
    const el = sheet.current;
    if (!el?.contains(document.activeElement)) el?.focus({ preventScroll: true });
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== 'Escape' || e.defaultPrevented) return;
      // taken here: a wider way out does not also run
      e.preventDefault();
      close.current();
    };
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('keydown', onKey);
      const focus = document.activeElement;
      const lost = !focus || focus === document.body || el?.contains(focus);
      if (lost && opener?.isConnected) opener.focus({ preventScroll: true });
    };
  }, []);
  return (
    <aside ref={sheet} className={className ? `pane side pnl ${className}` : 'pane side pnl'} aria-label={label} tabIndex={-1}>
      <header className="side-head">
        {head}
        <span className="grow" />
        {actions}
        {x && <IconButton icon="close" label="Close" quiet onClick={() => onClose()} />}
      </header>
      {/* the router keeps scroll places by page: named by the thing open, the next one starts at its own top */}
      <div className="rail-body" data-scroll-restoration-id={`panel:${place}`}>{children}</div>
      {foot && <footer className="pnl-foot">{foot}</footer>}
    </aside>
  );
}
