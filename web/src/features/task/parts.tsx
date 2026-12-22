import { Link, type LinkProps } from '@tanstack/react-router';
import type { ReactNode } from 'react';
import { useActorIdentity, useWorking } from '@/data/directory';
import { Avatar, type AvatarSize } from '@/kit/Avatar';
import { Icon } from '@/kit/Icon';
import { idWords } from '@/lib/actors';

/* Small parts the task view repeats: a face by actor id, a link to an app address. */

/** Whether an id is a teammate's (a person or an agent), not a task's, a stage's or a source's such as `github`. */
export const isActor = (id: string | null | undefined): id is string => !!id && /^(human|bot):/.test(id);

/** A person's or an agent's face, by any id form the directory answers. */
export function Face({ id, size = 22, decorative }: { id: string | null | undefined; size?: AvatarSize; decorative?: boolean }) {
  const a = useActorIdentity(id);
  const working = useWorking(id ?? '');
  if (!id) return null;
  return <Avatar kind={a?.kind ?? (id.startsWith('bot:') ? 'agent' : 'person')} name={a?.name ?? idWords(id)} hue={a?.hue} size={size} live={working} decorative={decorative} />;
}

/** A name by actor id, for text beside a face. */
export function NameOf({ id }: { id: string | null | undefined }) {
  const a = useActorIdentity(id);
  return <>{a?.name ?? (id ? idWords(id) : '')}</>;
}

/** The met mark, or the hollow ring of not yet. */
export function Mark({ met }: { met: boolean }) {
  return met ? (
    <span className="dt-mark" title="Met">
      <Icon name="check" />
    </span>
  ) : (
    <span className="dt-mark" title="Not yet">
      <i className="hollow" />
    </span>
  );
}

/** An app link built from a resolved address (the router's own types want a route id). */
export function Go({
  to,
  search,
  state,
  className,
  children,
  ...rest
}: {
  to: string;
  search?: Record<string, string | number | undefined>;
  state?: Record<string, unknown>;
  className?: string;
  children: ReactNode;
  title?: string;
  'aria-label'?: string;
}) {
  return (
    <Link to={to as LinkProps['to']} search={(search ?? {}) as never} state={state as never} className={className} {...rest}>
      {children}
    </Link>
  );
}
