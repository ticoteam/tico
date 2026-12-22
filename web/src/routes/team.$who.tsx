import { createFileRoute, useLocation } from '@tanstack/react-router';
import { useActorIdentity } from '@/data';
import { TeamWho } from '@/features/team/exports';
import { loadWho, validateTeamSearch } from '@/features/team/routing';
import { Avatar } from '@/kit/Avatar';
import { decodePart, pageSearch } from '@/lib';
import { Record as RecordPage } from '@/pagekinds';

/* `/team/<who>`: an agent (slug) or a person (id); tabs are `?tab=`. A team's old address (its name, slugified) goes home
   with the team shown in the menu (`?team=`), Add teammate (`?add=`) kept. */
export const Route = createFileRoute('/team/$who')({
  validateSearch: validateTeamSearch,
  loaderDeps: ({ search }) => ({ tab: search.tab, add: search.add }),
  loader: ({ params: { who }, deps: { tab, add }, context: { queryClient } }) => loadWho(queryClient, who, tab, add),
  pendingComponent: TeammatePending,
  component: TeamWhoRoute,
});

function TeamWhoRoute() {
  const { who } = Route.useParams();
  // the page's own words: a task opened over it draws nothing here
  const search = Route.useSearch({ select: (s) => pageSearch(s), structuralSharing: true });
  return <TeamWho who={who} {...search} />;
}

/** While a teammate's page, or a tab of it, is read: its own head over bars. Their name is known before their page is.
    Here because it is in the first load: through the feature's exports.ts the whole feature would come with it. */
function TeammatePending() {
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
