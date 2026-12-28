/* Every live Dot shares its controller. A still avatar needs only the original jade mark. */
import { useEffect, useRef, useState, type CSSProperties } from 'react';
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
};

/** The droplets' start angles (DS.js L50). */
const ORBITS = [[40, 23], [200, 29], [130, 19], [290, 25], [245, 31]] as const;

const face = <span className="dot"><i /><b /></span>;
const forms = (
  <span className="morph">
    <i /><i /><i />
    <svg width="100%" height="100%" viewBox="0 0 100 100" stroke="currentColor" strokeWidth="18" strokeLinecap="round" strokeLinejoin="round" fill="none">
      <path d="M10 65 Q23 26 40 49 T69 52 T90 32" />
      <path d="M12 50 38 76 88 23" />
    </svg>
  </span>
);

export function Dot({ size = 30, still, ...props }: DotProps) {
  const style = { '--d': `${size}px` } as CSSProperties;
  if (still) return <span className="dw is-still" style={style} aria-hidden="true">{face}</span>;
  return <LiveDot {...props} style={style} />;
}

function LiveDot({ state, work, message, of, style }: DotProps & { style: CSSProperties }) {
  const [own] = useState(createDot);
  const local = state !== undefined || work !== undefined || message !== undefined;
  const ctl = of ?? (local ? own : dot);
  const ref = useRef<HTMLSpanElement>(null);

  useEffect(() => (ref.current ? ctl.attach(ref.current) : undefined), [ctl]);
  useEffect(() => {
    if (ctl === own && local) own.show(state ?? 'rest', work ?? 0, !!message);
  }, [ctl, own, local, state, work, message]);

  return (
    <span ref={ref} className="dw" style={style} aria-hidden="true">
      {face}
      {forms}
      <span className="motes">
        {ORBITS.map(([a, duration]) => (
          <em key={a} style={{ '--a0': `${a}deg`, '--orbit': `${duration}s` } as CSSProperties} />
        ))}
      </span>
      <span className="bud" />
    </span>
  );
}
