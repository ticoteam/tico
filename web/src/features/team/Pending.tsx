import { useLocation } from '@tanstack/react-router';
import { useActorIdentity } from '@/data';
import { Avatar } from '@/kit/Avatar';
import { decodePart } from '@/lib';
import { Record as RecordPage } from '@/pagekinds';

/** While a teammate's page, or a tab of it, is read: its own head over bars. Their name is known before their page is. */
export function TeammatePending() {
  const path = useLocation({ select: (l) => l.pathname });
  const who = decodePart(path.split('/')[2] ?? '');
  const agent = useActorIdentity(who);
  const person = useActorIdentity(`human:${who}`);
  const actor = agent ?? person;
  return (
    <RecordPage
      title={actor?.name ?? 'Team'}
      path={path}
      className="rec is-col"
      size="large"
      lead={actor && <Avatar kind={actor.kind} name={actor.name} hue={actor.hue} size={36} />}
      state="loading"
    />
  );
}
