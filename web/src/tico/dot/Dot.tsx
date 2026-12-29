/* Every live Dot shares its controller. A still avatar needs only the original jade mark. */
import { useEffect, useId, useRef, useState, type CSSProperties } from 'react';
import { createDot, dot, type DotController, type DotShape } from './store';

export type DotProps = {
  /** Size in px (`--d`). */
  size?: number;
  /** Draw this shape rather than Tico's: for a Dot that only shows a state. */
  state?: DotShape;
  /** With `state`: how many things are in progress (droplets, five at most). */
  work?: number;
  /** With `state`: a message droplet on the edge. */
  message?: boolean;
  /** Drive it from this controller rather than Tico's. */
  of?: DotController;
  /** Drawn still, with no controller: Tico's face in an avatar. */
  still?: boolean;
  /** Always the Dot, never a shape: the logo. */
  plain?: boolean;
};

/** The droplets' start angles (DS.js L50). */
const ORBITS = [[40, 23], [200, 29], [130, 19], [290, 25], [245, 31]] as const;

const face = <span className="dot"><i /><b /></span>;
export function Dot({ size = 30, still, ...props }: DotProps) {
  const style = { '--d': `${size}px` } as CSSProperties;
  if (still) return <span className="dw is-still" style={style} aria-hidden="true">{face}</span>;
  return <LiveDot {...props} style={style} />;
}

function LiveDot({ state, work, message, of, plain, style }: DotProps & { style: CSSProperties }) {
  const [own] = useState(createDot);
  const local = state !== undefined || work !== undefined || message !== undefined;
  const ctl = of ?? (local ? own : dot);
  const ref = useRef<HTMLSpanElement>(null);
  const lit = useId();

  useEffect(() => (ref.current ? ctl.attach(ref.current) : undefined), [ctl]);
  useEffect(() => {
    if (ctl === own && local) own.show(state ?? 'rest', work ?? 0, !!message);
  }, [ctl, own, local, state, work, message]);

  return (
    <span ref={ref} className="dw" style={style} aria-hidden="true">
      {face}
      {/* the liquid (morph.ts), lit as the face is */}
      {plain ? null : <svg className="morph" viewBox="0 0 100 100">
        <radialGradient id={lit} gradientUnits="userSpaceOnUse" cx="30" cy="20" r="120">
          <stop stopColor="var(--dot-hi)" />
          <stop offset=".52" stopColor="var(--dot)" />
          <stop offset="1" stopColor="var(--dot-lo)" />
        </radialGradient>
        <g fill={`url(#${lit})`}>
          <path />
          <path className="flap" />
        </g>
      </svg>}
      <span className="motes">
        {ORBITS.map(([a, duration]) => (
          <em key={a} style={{ '--a0': `${a}deg`, '--orbit': `${duration}s` } as CSSProperties} />
        ))}
      </span>
      <span className="bud" />
    </span>
  );
}
