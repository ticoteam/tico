import { Children, Fragment, isValidElement, useRef, useState, type ComponentProps, type ReactElement, type ReactNode } from 'react';
import { ContextMenu as BaseContextMenu } from '@base-ui/react/context-menu';
import { Menu as BaseMenu } from '@base-ui/react/menu';
import { Icon } from '@/kit/Icon';
import { sheetRef, sheetScrim, usePlacement } from '@/kit/Popover';
import './Menu.css';

type IconName = ComponentProps<typeof Icon>['name'];

export type MenuProps = {
  /** The button that opens it, usually `<IconButton icon="more" label="More" />`. */
  trigger: ReactElement;
  /** `MenuItem`s and `MenuRule`s. A destructive item comes last, under a rule, and names the thing. */
  children: ReactNode;
  side?: 'top' | 'bottom' | 'left' | 'right';
  align?: 'start' | 'center' | 'end';
  className?: string;
  /** Category menus can leave search to the choices in their submenus. */
  searchable?: boolean;
  open?: boolean;
  onOpenChange?: (open: boolean) => void;
  /** Where focus goes once it closes: by default back to its button. `false` leaves it where an item put it (Rename's
      box). */
  finalFocus?: () => boolean;
};

/** Count rows across fragments, ignoring conditional items that were left out. */
function menuRows(children: ReactNode): ReactNode[] {
  return Children.toArray(children).flatMap((c) => (isValidElement<{ children?: ReactNode }>(c) && c.type === Fragment ? menuRows(c.props.children) : [c]));
}

// Keep short action menus compact. Lists supplied by a component (such as ActorItems)
// can grow independently of the trigger, so give those a filter too.
function needsSearch(items: ReactNode[]): boolean {
  return (
    items.length > 6 ||
    items.some((child) => {
      if (!isValidElement<{ on?: boolean }>(child) || typeof child.type === 'string') return false;
      if (child.type === MenuItem) return child.props.on !== undefined;
      return child.type !== MenuRule && child.type !== MenuSub;
    })
  );
}

// Adding the filter provider remounts the menu. If choices arrive while it's open,
// keep the current layout so the row under the pointer stays mounted until selection.
function useMenuSearch(rows: ReactNode[], open?: boolean, search?: boolean) {
  const [held, setHeld] = useState<boolean | null>(null);
  const searchable = held ?? search ?? needsSearch(rows);
  if (open !== undefined && open !== (held !== null)) setHeld(open ? searchable : null);
  return { searchable, hold: (next: boolean) => setHeld(next ? searchable : null) };
}

function Searchable({ enabled, children }: { enabled: boolean; children: ReactNode }) {
  return enabled ? <BaseMenu.FilterProvider autoHighlight>{children}</BaseMenu.FilterProvider> : children;
}

// Observe the full list, including late arrivals and separators. By the first input
// event, :placeholder-shown has already changed and the separators have gone.
export function measureMenu(input: HTMLInputElement | null) {
  const popup = input?.closest<HTMLElement>('.menu');
  if (!input || !popup || typeof ResizeObserver === 'undefined') return;
  const observer = new ResizeObserver(() => {
    if (input.value) return;
    const { offsetHeight, offsetWidth } = popup;
    if (!offsetHeight) return;
    popup.style.setProperty('--menu-height', `${offsetHeight}px`);
    popup.style.setProperty('--menu-width', `${offsetWidth}px`);
  });
  observer.observe(popup, { box: 'border-box' });
  return () => observer.disconnect();
}

function Choices({ children, label }: { children: ReactNode; label: string }) {
  return (
    <>
      <label className="search menu-search">
        <Icon name="search" />
        <BaseMenu.Input ref={measureMenu} aria-label={label} placeholder="Search" />
      </label>
      <BaseMenu.Empty className="menu-empty">No matches</BaseMenu.Empty>
      <BaseMenu.List className="menu-options">{children}</BaseMenu.List>
    </>
  );
}

/** The "⋯" menu: a short list that opens from a button. On a phone it is a sheet from the bottom edge, over a scrim.
    With no items it draws nothing, not even its button. */
export function Menu({ trigger, children, side = 'bottom', align = 'end', className = '', searchable: search, open, onOpenChange, finalFocus }: MenuProps) {
  const at = usePlacement();
  const rows = menuRows(children);
  // Keep the button mounted when new choices add or remove the filter provider on close.
  const [handle] = useState(() => BaseMenu.createHandle());
  const { searchable, hold } = useMenuSearch(rows, open, search);
  if (!rows.length) return null;
  return (
    <>
      <BaseMenu.Trigger handle={handle} render={trigger} />
      <Searchable enabled={searchable}>
        <BaseMenu.Root
          handle={handle}
          open={open}
          onOpenChange={(next) => {
            if (open === undefined) hold(next);
            onOpenChange?.(next);
          }}
        >
          <BaseMenu.Portal>
            {at.sheet && <BaseMenu.Backdrop className={sheetScrim} />}
            <BaseMenu.Positioner className={at.layer} style={at.style} side={side} align={align} sideOffset={6}>
              <BaseMenu.Popup ref={sheetRef} className={`menu ${at.look}${searchable ? ' has-search' : ''} ${className}`} finalFocus={finalFocus}>
                {searchable ? <Choices label="Search menu">{children}</Choices> : children}
              </BaseMenu.Popup>
            </BaseMenu.Positioner>
          </BaseMenu.Portal>
        </BaseMenu.Root>
      </Searchable>
    </>
  );
}

export type ContextMenuProps = {
  /** What a right click or a long press opens the menu on. */
  children: ReactElement;
  /** `MenuItem`s and `MenuRule`s. */
  items: ReactNode;
};

/* After a long press, lifting the finger is still the press that opened the menu: Chrome sends a mouseup and a click
   where the finger was, now outside the sheet, and Base UI takes them for a press outside. Until a moment after the lift
   only an item (or Escape) closes the menu, so the sheet stays up for the tap on Reply. */
const LIFT_MS = 400;
const KEEPS = new Set(['item-press', 'escape-key']);

/** The same menu, opened by a right click or a long press on a row. */
export function ContextMenu({ children, items }: ContextMenuProps) {
  const at = usePlacement();
  const pressing = useRef(false);
  const press = () => {
    pressing.current = true;
    const done = new AbortController();
    const lift = () => {
      done.abort();
      setTimeout(() => (pressing.current = false), LIFT_MS);
    };
    document.addEventListener('touchend', lift, { signal: done.signal });
    document.addEventListener('touchcancel', lift, { signal: done.signal });
  };
  const { searchable, hold } = useMenuSearch(menuRows(items));
  return (
    <Searchable enabled={searchable}>
      <BaseContextMenu.Root
        onOpenChange={(open, details) => {
          if (!open && pressing.current && !KEEPS.has(details.reason)) return details.cancel();
          hold(open);
        }}
      >
        <BaseContextMenu.Trigger render={children} data-long-press="" onTouchStart={press} />
        <BaseContextMenu.Portal>
          {at.sheet && <BaseContextMenu.Backdrop className={sheetScrim} />}
          <BaseContextMenu.Positioner className={at.layer} style={at.style}>
            <BaseContextMenu.Popup ref={sheetRef} className={`menu ${at.look}${searchable ? ' has-search' : ''}`}>
              {searchable ? <Choices label="Search menu">{items}</Choices> : items}
            </BaseContextMenu.Popup>
          </BaseContextMenu.Positioner>
        </BaseContextMenu.Portal>
      </BaseContextMenu.Root>
    </Searchable>
  );
}

export type MenuItemBodyProps = {
  label: string;
  icon?: IconName;
  /** In place of an icon: an avatar or a mark. */
  lead?: ReactNode;
  /** A quiet note at the right, such as a model's price. */
  meta?: string;
  /** A second, quiet line under the label, such as your email under your name. */
  sub?: string;
  /** The chosen one: a check at the right. */
  on?: boolean;
};

/** What a menu row shows. Select and Combobox rows use it too. */
export function MenuItemBody({ label, icon, lead, meta, sub, on = false }: MenuItemBodyProps) {
  return (
    <>
      {icon ? <Icon name={icon} /> : lead}
      {sub ? (
        <span className="menu-two">
          <b>{label}</b>
          <small>{sub}</small>
        </span>
      ) : (
        <span>{label}</span>
      )}
      {meta && <em>{meta}</em>}
      {on && <Icon name="check" />}
    </>
  );
}

export type MenuItemProps = MenuItemBodyProps & {
  onSelect: () => void;
  disabled?: boolean;
  /** The menu stays open after it (a "More" that reads the next page). */
  keepOpen?: boolean;
};

export function MenuItem({ label, icon, lead, meta, sub, on = false, onSelect, disabled = false, keepOpen = false }: MenuItemProps) {
  return (
    <BaseMenu.Item
      render={<a />}
      label={label}
      disabled={disabled}
      closeOnClick={!keepOpen}
      className={[on && 'is-on', sub && 'is-two', disabled && 'is-disabled'].filter(Boolean).join(' ') || undefined}
      onClick={() => onSelect()}
    >
      <MenuItemBody label={label} icon={icon} lead={lead} meta={meta} sub={sub} on={on} />
    </BaseMenu.Item>
  );
}

/** The rule above the last, destructive item. */
export function MenuRule() {
  return <BaseMenu.Separator render={<hr />} />;
}

export function MenuGroup({ label, children }: { label: string; children: ReactNode }) {
  return (
    <BaseMenu.Group>
      <BaseMenu.GroupLabel className="menu-group-label">{label}</BaseMenu.GroupLabel>
      {children}
    </BaseMenu.Group>
  );
}

export type MenuSubProps = {
  label: string;
  icon?: IconName;
  searchable?: boolean;
  /** `MenuItem`s: the second level. */
  children: ReactNode;
};

/** A row that opens a second level beside the menu, on the side with room (list.css `.menu a>.ico.is-next`). On a
    phone the second level is a sheet over the first, under the same scrim. */
export function MenuSub({ label, icon, children, searchable = true }: MenuSubProps) {
  const at = usePlacement();
  return (
    <Searchable enabled={searchable}>
      <BaseMenu.SubmenuRoot>
        {/* On a phone both levels are sheets in the same place: a second level opened by the mouse passing over its row
            would cover the first's other rows, so there it opens on a press. */}
        <BaseMenu.SubmenuTrigger render={<a />} openOnHover={!at.sheet}>
          {icon && <Icon name={icon} />}
          <span>{label}</span>
          <Icon name="chevron" className="is-next" />
        </BaseMenu.SubmenuTrigger>
        <BaseMenu.Portal>
          <BaseMenu.Positioner className={at.layer} style={at.style} side="left" align="start" sideOffset={6}>
            <BaseMenu.Popup ref={sheetRef} className={`menu is-select ${at.look}${searchable ? ' has-search' : ''}`}>
              {searchable ? <Choices label={`Search ${label}`}>{children}</Choices> : children}
            </BaseMenu.Popup>
          </BaseMenu.Positioner>
        </BaseMenu.Portal>
      </BaseMenu.SubmenuRoot>
    </Searchable>
  );
}
