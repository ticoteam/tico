import type { CSSProperties } from 'react';

export type FlowMarkProps = {
  /** Size in px (`--d`), for the dot. */
  size?: number;
  className?: string;
  /** What the dot says to a screen reader: "Waits on you", or "Asks you" on a conversation that asks you. */
  label?: string;
};

/** The mark that something waits on you: an amber disc (styles/dot.css), the only dot a list draws. Features use this
    one, and only in a list that mixes what waits on you with what does not. */
export function FlowMark({ size = 12, className, label = 'Waits on you' }: FlowMarkProps) {
  return (
    <span className={className ? `dot flow ${className}` : 'dot flow'} style={{ '--d': `${size}px` } as CSSProperties} role="img" aria-label={label}>
      <i />
    </span>
  );
}
