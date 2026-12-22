import { createFileRoute } from '@tanstack/react-router';
import { TeammatePending, TeamWho } from '@/features/team/exports';
import { pageSearch } from '@/lib';
import { loadWho, validateTeamSearch } from '@/features/team/routing';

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
