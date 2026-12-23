import { useSyncExternalStore } from 'react';
import { fmtAge, fmtStamp, onMinute } from '@/lib';

export type AgoProps = {
  at: Date | string;
  /** `row-age` in a row; the bare `time` style elsewhere. */
  className?: string;
};

/** How long ago ("4m", "2h", "3d"), kept current while the page is open, with the exact time on hover. */
export function Ago({ at, className }: AgoProps) {
  const d = typeof at === 'string' ? new Date(at) : at;
  const text = useSyncExternalStore(onMinute, () => fmtAge(d));
  return (
    <time className={className} dateTime={d.toISOString()} title={fmtStamp(d)} data-year={/, \d{4}$/.test(text) || undefined}>
      {text}
    </time>
  );
}
