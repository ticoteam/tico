import { Avatar } from '@/kit/Avatar';
import { Link } from '@/kit/Link';
import { Popover } from '@/kit/Popover';
import type { OwnedThing } from './model';

/** Icons the row shows before the rest go under "+N". */
export const OWNS_SHOWN = 9;

/** A pipeline is a filled rounded square, a stage an outlined circle, both in the pipeline's hue with its first letter. */
function OwnedIcon({ thing }: { thing: OwnedThing }) {
  return (
    <Avatar
      kind={thing.kind === 'pipeline' ? 'agent' : 'person'}
      name={thing.label}
      initials={thing.glyph}
      hue={thing.hue}
      size={22}
      decorative
      className={thing.kind === 'stage' ? 'own-stage' : undefined}
    />
  );
}

/**
 * What an agent owns, one row under its name and model line: an icon for each pipeline it manages, then each stage it
 * owns, at most nine, then "+N" that lists the rest. One thing is a pill with its name; nothing, no row.
 */
export function OwnsRow({ things }: { things: readonly OwnedThing[] }) {
  if (!things.length) return null;
  const only = things.length === 1 ? things[0]! : null;
  const shown = things.slice(0, OWNS_SHOWN);
  const rest = things.slice(OWNS_SHOWN);
  return (
    <div className="col-owns" role="group" aria-label="Owns">
      <span className="col-owns-label" aria-hidden>
        Owns
      </span>
      {only ? (
        <Link className="own-pill" href={only.href} title={only.label}>
          <OwnedIcon thing={only} />
          <span>{only.label}</span>
        </Link>
      ) : (
        shown.map((t) => (
          <Link key={t.key} className={`own is-${t.kind}`} href={t.href} title={t.label} aria-label={t.label}>
            <OwnedIcon thing={t} />
          </Link>
        ))
      )}
      {rest.length > 0 && (
        <Popover
          trigger={
            <button type="button" className="pill own-more" aria-label={`${rest.length} more`}>
              +{rest.length}
            </button>
          }
          className="menu own-pop"
          label="Owns"
        >
          {rest.map((t) => (
            <Link key={t.key} href={t.href} title={t.label}>
              <OwnedIcon thing={t} />
              <span>{t.label}</span>
            </Link>
          ))}
        </Popover>
      )}
    </div>
  );
}
