import type { RefObject } from 'react';
import { Combobox as BaseCombobox } from '@base-ui/react/combobox';
import { Icon } from '@/kit/Icon';
import { measureMenu, MenuItemBody } from '@/kit/Menu';
import { sheetRef, sheetScrim, usePlacement } from '@/kit/Popover';
// The quiet look is the value button's `.dd`: one rule set for both.
import '@/kit/ValueButton/ValueButton.css';

export type SelectOption<V extends string = string> = {
  value: V;
  label: string;
  /** A quiet note at the right of its row, such as a model's price. */
  meta?: string;
  disabled?: boolean;
};

export type SelectProps<V extends string = string> = {
  label: string;
  /** Read the label aloud only; a row or a page head already says what this is. */
  labelHidden?: boolean;
  options: readonly SelectOption<V>[];
  value: V | null;
  onValueChange: (value: V) => void;
  /** Shown while nothing is chosen. */
  placeholder?: string;
  /** `field` in a form; `quiet` is the one quiet button for a row or a page head. */
  look?: 'field' | 'quiet';
  disabled?: boolean;
  error?: boolean;
  /** A native modal dialog makes portals outside it inert. */
  container?: RefObject<HTMLElement | null>;
};

/** A button that shows the chosen value and opens the list; on a phone the list is a sheet from the bottom edge. */
export function Select<V extends string>({
  label,
  labelHidden = false,
  options,
  value,
  onValueChange,
  placeholder,
  look = 'field',
  disabled = false,
  error = false,
  container,
}: SelectProps<V>) {
  const at = usePlacement();
  const chosen = options.find((o) => o.value === value);
  const shown = chosen ? <span>{chosen.label}</span> : <span className="ph">{placeholder}</span>;
  const trigger =
    look === 'field' ? (
      <BaseCombobox.Trigger
        className={['field is-wide is-select', error && 'is-error', disabled && 'is-disabled'].filter(Boolean).join(' ')}
        aria-label={labelHidden ? label : undefined}
      >
        {shown}
        <Icon name="chevdown" />
      </BaseCombobox.Trigger>
    ) : (
      <BaseCombobox.Trigger className={chosen ? 'dd' : 'dd is-same'} aria-label={labelHidden ? label : undefined}>
        {shown}
        <Icon name="chevdown" />
      </BaseCombobox.Trigger>
    );
  return (
    <BaseCombobox.Root<SelectOption<V>>
      items={options}
      value={chosen ?? null}
      autoHighlight
      itemToStringLabel={(item: SelectOption<V>) => item.label}
      isItemEqualToValue={(a, b) => a.value === b.value}
      onValueChange={(next) => {
        if (next !== null) onValueChange(next.value);
      }}
      disabled={disabled}
      modal={at.sheet}
    >
      {labelHidden ? (
        trigger
      ) : (
        <div className="f">
          <BaseCombobox.Label className="f-label">{label}</BaseCombobox.Label>
          {trigger}
        </div>
      )}
      <BaseCombobox.Portal container={container}>
        {at.sheet && <BaseCombobox.Backdrop className={sheetScrim} />}
        <BaseCombobox.Positioner className={at.layer} style={at.style} align="start" sideOffset={6}>
          <BaseCombobox.Popup ref={sheetRef} className={`menu is-select has-search ${at.look}`} aria-label={label}>
            <label className="search menu-search">
              <Icon name="search" />
              <BaseCombobox.Input ref={measureMenu} aria-label={`Search ${label}`} placeholder="Search" />
            </label>
            <BaseCombobox.Empty className="menu-empty">No matches</BaseCombobox.Empty>
            <BaseCombobox.List className="menu-options">
              {(o: SelectOption<V>) => (
                <BaseCombobox.Item
                  key={o.value}
                  value={o}
                  disabled={o.disabled}
                  render={<a />}
                  className={(state) => [state.selected && 'is-on', o.disabled && 'is-disabled'].filter(Boolean).join(' ')}
                >
                  <MenuItemBody label={o.label} meta={o.meta} on={o.value === value} />
                </BaseCombobox.Item>
              )}
            </BaseCombobox.List>
          </BaseCombobox.Popup>
        </BaseCombobox.Positioner>
      </BaseCombobox.Portal>
    </BaseCombobox.Root>
  );
}
