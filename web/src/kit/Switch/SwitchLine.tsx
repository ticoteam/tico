import type { ReactNode } from 'react';
import { Switch } from './Switch';

/** A label and a switch at the line's right edge; the whole line presses it. */
export function SwitchLine({
  label,
  detail,
  checked,
  onChange,
  target,
  disabled,
}: {
  label: string;
  detail?: ReactNode;
  checked: boolean;
  onChange: (on: boolean) => void;
  target?: string;
  disabled?: boolean;
}) {
  return (
    <div className="fact set-sw" data-target={target}>
      <Switch label={<span>{label}</span>} checked={checked} onCheckedChange={onChange} disabled={disabled} />
      {detail && <span className="set-sw-detail">{detail}</span>}
    </div>
  );
}
