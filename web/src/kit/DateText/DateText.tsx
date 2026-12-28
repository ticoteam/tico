import { useSyncExternalStore } from 'react';
import { fmtDate, onMinute } from '@/lib';

export type DateTextProps = {
  at: Date | string;
  className?: string;
};

/** A date as words ("Nov 19"), kept current while the page is open, with the exact moment in `dateTime`. */
export function DateText({ at, className }: DateTextProps) {
  const d = typeof at === 'string' ? new Date(at) : at;
  const text = useSyncExternalStore(onMinute, () => fmtDate(d));
  return (
    <time className={className} dateTime={d.toISOString()}>
      {text}
    </time>
  );
}
