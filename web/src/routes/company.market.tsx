import { createFileRoute } from '@tanstack/react-router';
import { MarketPage } from '@/features/company/exports';
import { loadMarket, marketSearch } from '@/features/company/routing';
import { ListeningPage, WatchesSection, type ListeningSearch } from '@/features/routines/exports';
import { loadListening, validateListeningSearch, watchesQuery } from '@/features/routines/routing';
import { pageSearch } from '@/lib';

/* Market, with Listening's watches as its last section. `?panel=` opens a segment, an organization, the definition or
   the briefing; `?watch=<id>` opens one watch in the market's place (`&tab=sources` its sources, `&match=<id>` one
   match), and `?q=` searches the watches. Company and Routines meet only here: Routines imports Company, so Company
   takes the watches as a slot and never imports Routines. */
export const Route = createFileRoute('/company/market')({
  // The router lays what this returns over the address's own values, so a word it refuses is cleared by name: a
  // `?watch=true` or `?panel=42` the address parsed as JSON never reaches the page.
  validateSearch: (s: Record<string, unknown>): { panel?: string } & ListeningSearch => ({
    panel: undefined,
    watch: undefined,
    tab: undefined,
    match: undefined,
    q: undefined,
    ...marketSearch(s),
    ...validateListeningSearch(s),
  }),
  loaderDeps: ({ search: { watch, tab } }) => ({ watch, tab }),
  loader: ({ context: { queryClient }, deps }) => {
    if (deps.watch) return loadListening(queryClient, deps);
    void queryClient.prefetchQuery(watchesQuery);
    loadMarket(queryClient);
  },
  component: Page,
});

function Page() {
  const search = Route.useSearch({ select: (s) => pageSearch(s), structuralSharing: true });
  return search.watch ? <ListeningPage search={search} /> : <MarketPage search={search} watches={<WatchesSection q={search.q} />} />;
}
