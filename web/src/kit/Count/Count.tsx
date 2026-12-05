/** The one cap: 99 and under show as they are, anything more is "99+". */
export function capCount(n: number): string {
  return n > 99 ? '99+' : String(n);
}

export type CountProps = {
  n: number;
  /** What the number counts, read aloud ("3 unread"). */
  label?: string;
  className?: string;
};

/** The one count style everywhere: muted, small, tabular, no box (aaa-audit-a: `.count` wins, `.count-pill` is gone). */
export function Count({ n, label, className }: CountProps) {
  return (
    <span className={className ? `count ${className}` : 'count'} aria-label={label}>
      {capCount(n)}
    </span>
  );
}
