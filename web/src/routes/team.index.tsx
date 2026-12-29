import { createFileRoute } from '@tanstack/react-router';

/* `/team`: the org chart across the stage, a team the address names (`?team=`, where old team links land) brought into
   view. The root draws it in the page's place (AppTeam), on a phone too: this route only gives the address a page. */
export const Route = createFileRoute('/team/')({
  component: () => null,
});
