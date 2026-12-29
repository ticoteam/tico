import { useState } from 'react';

type InlineNumberProps = {
  label: string;
  value: number | undefined;
  min: number;
  max?: number;
  step: number | 'any';
  placeholder?: string;
  /** The number typed, held to `max`; undefined once the field is empty. */
  onChange: (value: number | undefined) => void;
};

/** A short number in a line of words. What is typed stays as typed while it is typed: "0" on the way to "0.5", or
    nothing at all; leaving the field shows the number that was kept. */
export function InlineNumber({ label, value, min, max = Infinity, step, placeholder, onChange }: InlineNumberProps) {
  const [typed, setTyped] = useState<string | null>(null);
  return (
    <input
      type="number"
      min={min}
      max={Number.isFinite(max) ? max : undefined}
      step={step}
      className="sp-inl-input sp-hrs"
      aria-label={label}
      placeholder={placeholder}
      value={typed ?? value ?? ''}
      onChange={(e) => {
        const text = e.target.value;
        const n = Number(text);
        setTyped(text);
        if (!text) onChange(undefined);
        else if (n > 0) onChange(Math.min(max, step === 1 ? Math.max(1, Math.round(n)) : n));
      }}
      onBlur={() => setTyped(null)}
    />
  );
}
