import type { CSSProperties } from 'react';
import { GLYPHS } from './glyphs';
import type { ThreadIcon } from './rules';

/** A thread's icon on its tile: an agent avatar's rounded square in the thread's hue (avatar.css), its glyph in ink. */
export function ThreadTile({ icon, size = 24, className }: { icon: ThreadIcon; size?: number; className?: string }) {
  return (
    <span className={`av is-agent th-tile${className ? ` ${className}` : ''}`} style={{ '--h': icon.hue, width: size, height: size } as CSSProperties} aria-hidden="true">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
        {GLYPHS[icon.glyph].map(([Tag, attrs], i) => (
          <Tag key={i} {...attrs} />
        ))}
      </svg>
    </span>
  );
}
