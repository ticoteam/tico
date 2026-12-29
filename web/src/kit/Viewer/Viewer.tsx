import { Dialog as BaseDialog } from '@base-ui/react/dialog';
import { createContext, useCallback, useContext, useEffect, useRef, useState, type KeyboardEvent as KeyEvent, type PointerEvent, type ReactNode } from 'react';
import { IconButton } from '@/kit/IconButton';
import { backCloses } from '@/kit/Popover';
import { holdToasts } from '@/kit/Toast';
import './Viewer.css';

export interface ViewerProps {
  /** Shown, or closed (null content is fine: nothing draws while closed). */
  open: boolean;
  /** `esc`: the Escape that asks it, to leave to whatever else it is for (a drawer of its own, another layer). */
  onClose: (esc?: KeyboardEvent) => void;
  /** Once it has gone (its fade done): what it drew can be let go. */
  onClosed?: () => void;
  /** What it is, by its name: a file's title, a page's, a picture's. Read aloud as the dialog's name. */
  title: string;
  /** Beside the title, quieter: the kind ("PDF"), or where you are in a set ("2 of 5"). */
  meta?: ReactNode;
  /** Icon buttons before Close: Open where it lives, Download, the arrows of a set. */
  actions?: ReactNode;
  /** `sheet`: the thing sits on a sheet of its own (a page, a PDF, a table, text). `bare`: on the dim itself, centred
      (a picture). */
  look?: 'sheet' | 'bare';
  onKeyDown?: (e: KeyEvent) => void;
  /** Its opening is a step in the address (a task over a page), so the browser's Back already closes it. */
  inAddress?: boolean;
  /** Its own size beside the look (a live page's dialog). */
  className?: string;
  children?: ReactNode;
}

/** True inside the layer: what it holds offers no full screen of its own (a PDF's Expand). */
export const InViewer = createContext(false);

/** How many layers this one is opened from: 1 over the page, 2 from a layer (a file from a task's), and so on. */
const Depth = createContext(0);

/** The layer this one opens over, told while this one is open: its bar (title, controls) stays under this one's,
    not drawn through the dim beside it. */
const Cover = createContext<((on: boolean) => void) | null>(null);

/** A pull this far down the bar on a phone lets it go; less springs it back. */
const LET_GO = 96;

/**
 * The full-screen layer above the sheets (Tico, the company, the thread, the artifact): a file, a page, a picture or a
 * table at full size, opened from where it shows small. Its name and controls sit on the dim above it; the thing
 * fills the rest. Escape, Close or a click on the dim closes it; on a phone it fills the screen and a pull down on its
 * bar closes it. Focus stays inside while it is open and goes back after.
 */
export function Viewer({ open, onClose, onClosed, title, meta, actions, look = 'sheet', onKeyDown, inAddress = false, className, children }: ViewerProps) {
  const [pull, setPull] = useState(0);
  const [pulling, setPulling] = useState(false);
  // the toasts' host, held once as it mounts and in its place among the layers, however often this draws
  const depth = useContext(Depth) + 1;
  const hold = useCallback((el: HTMLDivElement | null) => (el ? holdToasts(el, depth) : undefined), [depth]);
  const gesture = useRef<{ pointerId: number; startY: number; dy: number } | null>(null);
  const [covers, setCovers] = useState(0);
  const cover = useCallback((on: boolean) => setCovers((n) => n + (on ? 1 : -1)), []);
  const under = useContext(Cover);
  useEffect(() => {
    if (!open || !under) return;
    under(true);
    return () => under(false);
  }, [open, under]);
  const down = (e: PointerEvent<HTMLDivElement>) => {
    // a mouse drags nothing here; a finger or pen pulls the layer down from its bar
    if (gesture.current || e.pointerType === 'mouse' || (e.target as Element).closest('button, a')) return;
    gesture.current = { pointerId: e.pointerId, startY: e.clientY, dy: 0 };
    setPulling(true);
    e.currentTarget.setPointerCapture?.(e.pointerId);
  };
  const move = (e: PointerEvent<HTMLDivElement>) => {
    const g = gesture.current;
    if (!g || g.pointerId !== e.pointerId) return;
    const dy = Math.max(0, e.clientY - g.startY);
    g.dy = dy;
    setPull(dy);
  };
  const up = (e: PointerEvent<HTMLDivElement>) => {
    const g = gesture.current;
    if (!g || g.pointerId !== e.pointerId) return;
    gesture.current = null;
    setPulling(false);
    const dy = Math.max(0, e.clientY - g.startY);
    if (dy > LET_GO) {
      // keep the pulled offset while closing so it fades out from here instead of snapping upward
      setPull(dy);
      onClose();
    } else {
      setPull(0);
    }
  };
  const cancel = (e: PointerEvent<HTMLDivElement>) => {
    const g = gesture.current;
    if (!g || (e.pointerId !== undefined && g.pointerId !== e.pointerId)) return;
    gesture.current = null;
    setPulling(false);
    setPull(0);
  };
  return (
    <BaseDialog.Root
      open={open}
      onOpenChange={(next, d) => !next && onClose(d.reason === 'escape-key' ? (d.event as KeyboardEvent) : undefined)}
      onOpenChangeComplete={(now) => {
        if (!now) {
          gesture.current = null;
          setPulling(false);
          setPull(0);
          onClosed?.();
        }
      }}
    >
      <BaseDialog.Portal className="dialog-stack">
        <BaseDialog.Backdrop className="scrim kit-scrim vw-scrim" forceRender data-testid={`layer-dim:${depth}`} />
        <BaseDialog.Viewport className="scrim kit-viewport vw-viewport" onClick={(e) => e.target === e.currentTarget && onClose()}>
          <BaseDialog.Popup
            ref={inAddress ? undefined : backCloses}
            className={`vw is-${look}${className ? ` ${className}` : ''}`}
            aria-label={title}
            data-testid={`layer:${depth}`}
            onKeyDown={onKeyDown}
            data-pulled={(pulling && pull > 0) || undefined}
            data-covered={covers > 0 || undefined}
            style={pull ? { transform: `translateY(${pull}px)` } : undefined}
          >
            <div className="vw-bar" onPointerDown={down} onPointerMove={move} onPointerUp={up} onPointerCancel={cancel} onLostPointerCapture={cancel}>
              <span className="vw-grab" aria-hidden="true" />
              <BaseDialog.Title className="vw-title" data-testid={`layer-title:${depth}`}>
                {title}
              </BaseDialog.Title>
              {meta && <span className="vw-meta">{meta}</span>}
              <span className="grow" />
              {actions}
              <BaseDialog.Close render={<IconButton icon="close" label="Close" />} />
            </div>
            <div className="vw-body">
              <InViewer value>
                <Depth value={depth}>
                  <Cover value={cover}>{children}</Cover>
                </Depth>
              </InViewer>
            </div>
            {/* the toasts while it is open: an Undo stays in reach, inside its focus trap */}
            <div className="vw-toasts" ref={hold} />
          </BaseDialog.Popup>
        </BaseDialog.Viewport>
      </BaseDialog.Portal>
    </BaseDialog.Root>
  );
}
