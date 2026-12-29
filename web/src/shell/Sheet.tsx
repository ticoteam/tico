import { createContext, use, type ReactNode } from 'react';
import { IconButton } from '@/kit/IconButton';
import type { SheetId, SheetState } from './layout';

/* What a sheet's content may ask of the frame it sits in. Outside a Frame (tests, pictures) every sheet is open. */
export interface SheetControls {
  id: SheetId | null;
  state: SheetState;
  /* open over its neighbours for now (layout.md 5.2) */
  peek: boolean;
  /* shown as its folded form: Tico's strip, the menu's icons */
  folded: boolean;
  canFold: boolean;
  /* a press's event, when there is one: Enter or Space (a click with no count) snaps the fold, as a shortcut does */
  toggleFold: (e?: { detail?: number }) => void;
  close?: () => void;
  /* sheets out of the row that wait behind a button in this sheet's head (only the stretching sheet has them) */
  tucked: { id: SheetId; label: string; open: () => void }[];
}

const NONE: SheetControls = { id: null, state: 'open', peek: false, folded: false, canFold: false, toggleFold: () => {}, tucked: [] };
export const SheetContext = createContext<SheetControls>(NONE);
export const useSheet = () => use(SheetContext);

/** Desktop SectionStrip slot: when a section page renders directly under its desktop strip, its head controls can
    portal onto the strip's right end so the strip serves as the page title bar without repeating an h1 row. */
export interface StripSlot {
  host: HTMLElement | null;
  openLabel: string | undefined;
  setHost: (el: HTMLElement | null) => void;
}
export const StripSlotContext = createContext<StripSlot | null>(null);
export const useStripSlot = () => use(StripSlotContext);

/* The sheets open in the row now, their ids space-separated (a string, so a reader draws again only when it changes).
   Outside a Frame, and on a phone's cards, none: nothing sits side by side there. */
export const OpenSheetsContext = createContext('');
/** Whether another sheet is open beside this one (a call's side asks whether Tico's chat already shows). */
export const useSheetOpen = (id: SheetId) => use(OpenSheetsContext).split(' ').includes(id);

const FOLD_LABEL: Partial<Record<SheetId, string>> = { tico: 'Fold Tico', menu: 'Fold the menu', chat: 'Fold the chat', widgets: 'Hide widgets', side: 'Hide the side' };
const CLOSE_LABEL: Partial<Record<SheetId, string>> = { chat: 'Close chat', panel: 'Close' };

/* The sheet itself, with the mock's element and classes for each kind. */
type Kind = 'tico' | 'page' | 'chat' | 'panel' | 'column';
const KIND: Record<Kind, { tag: 'aside' | 'main' | 'nav'; cls: string }> = {
  tico: { tag: 'aside', cls: 'pane tico' },
  page: { tag: 'main', cls: 'pane page' },
  chat: { tag: 'aside', cls: 'pane side chat chat-2' },
  panel: { tag: 'aside', cls: 'pane side' },
  column: { tag: 'aside', cls: 'pane page' },
};

export interface SheetProps {
  kind: Kind;
  label: string;
  className?: string;
  children?: ReactNode;
}

export function Sheet({ kind, label, className, children }: SheetProps) {
  const { tag: Tag, cls } = KIND[kind];
  return (
    <Tag className={className ? `${cls} ${className}` : cls} aria-label={label}>
      {children}
    </Tag>
  );
}

export interface SheetHeadProps {
  /* 'page' is a page's head with an h1; 'side' a chat's, panel's or list's; 'tico' Tico's own */
  kind: 'page' | 'side' | 'tico';
  title: ReactNode;
  /* a quiet line under a side head's title (which chat this is) */
  sub?: ReactNode;
  /* before the title: a face, the Dot, a back link */
  lead?: ReactNode;
  /* right after the title, in the head's free width: the status dots of the agent's tasks */
  status?: ReactNode;
  /* the head's controls, right of the title */
  children?: ReactNode;
  /* "⋯": a function draws the button and calls it; a node (a menu with its own trigger) is placed as is */
  more?: ReactNode | (() => void);
  className?: string;
}

/* A sheet's head: lead, title, controls, "⋯", then the fold or close control the frame gives this sheet,
   and a button for each sheet tucked behind this one. */
export function SheetHead({ kind, title, sub, lead, status, children, more, className }: SheetHeadProps) {
  const sheet = useSheet();
  const id = sheet.id;
  const cls = `${kind}-head${className ? ` ${className}` : ''}`;
  return (
    <header className={cls}>
      {lead}
      {kind === 'page' ? (
        <h1>{title}</h1>
      ) : sub ? (
        <span className="head-who">
          <b>{title}</b>
          {sub}
        </span>
      ) : (
        <b>{title}</b>
      )}
      {status && <span className="head-status">{status}</span>}
      <span className="grow" />
      {children}
      {typeof more === 'function' ? <IconButton icon="more" label="More" onClick={more} /> : more}
      {sheet.tucked.map(t => (
        <IconButton key={t.id} icon="panel" label={t.label} quiet onClick={t.open} />
      ))}
      {id && sheet.canFold && !sheet.folded ? <IconButton icon="panel" label={FOLD_LABEL[id] ?? 'Fold'} quiet onClick={sheet.toggleFold} /> : null}
      {id && sheet.close ? <IconButton icon="close" label={CLOSE_LABEL[id] ?? 'Close'} quiet onClick={sheet.close} /> : null}
    </header>
  );
}
