import { createFileRoute, redirect } from '@tanstack/react-router';
import { SettingsPage } from '@/features/settings/exports';
import { firstMenu, isSection, isStatusView, loadSection, subscriptionsQuery, type StatusView } from '@/features/settings/routing';
import { pageSearch } from '@/lib';

// Older migrated subscriptions used UUIDs without hyphens.
const SUBSCRIPTION_ID = /^(?:[0-9a-f]{32}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})$/i;

/* `/settings/<section>`: one section of Settings. `?open=<id>` is the row opened in it (a person, a computer, a
   subscription, or a monitor trace); `?view=health|monitor|history` switches Status; `?who=people|agents` filters
   History; Monitor uses `tab/range/filter/person/bot/q`. */
type SettingsSearch = {
  open?: string;
  view?: StatusView;
  who?: 'people' | 'agents';
  tab?: 'activity' | 'people' | 'refusals';
  range?: '24h' | '7d' | '30d';
  filter?: 'all' | 'issues' | 'refusals';
  person?: string;
  bot?: string;
  q?: string;
};

export const Route = createFileRoute('/settings/$section')({
  validateSearch: (raw: Record<string, unknown>): SettingsSearch => ({
    ...(typeof raw.open === 'string' && raw.open ? { open: raw.open } : {}),
    ...(isStatusView(raw.view) && raw.view !== 'health' ? { view: raw.view } : {}),
    ...(raw.who === 'people' || raw.who === 'agents' ? { who: raw.who } : {}),
    ...(raw.tab === 'activity' || raw.tab === 'people' || raw.tab === 'refusals' ? { tab: raw.tab } : {}),
    ...(raw.range === '24h' || raw.range === '7d' || raw.range === '30d' ? { range: raw.range } : {}),
    ...(raw.filter === 'all' || raw.filter === 'issues' || raw.filter === 'refusals' ? { filter: raw.filter } : {}),
    ...(typeof raw.person === 'string' && raw.person ? { person: raw.person } : {}),
    ...(typeof raw.bot === 'string' && raw.bot ? { bot: raw.bot } : {}),
    ...(typeof raw.q === 'string' && raw.q ? { q: raw.q } : {}),
  }),
  beforeLoad: async ({ params, search, context: { queryClient } }) => {
    const { open } = search;
    if (params.section === 'contacts') {
      throw redirect({ to: '/library/contacts', replace: true });
    }
    if (params.section === 'health' || params.section === 'monitor' || params.section === 'history') {
      throw redirect({
        to: '/settings/$section',
        params: { section: 'status' },
        search: { ...search, view: params.section === 'health' ? undefined : params.section },
        replace: true,
      });
    }
    let subscription = params.section === 'agents' && !!open?.startsWith('subscription:');
    if (params.section === 'agents' && open && SUBSCRIPTION_ID.test(open)) {
      const matches = (s: { id: string }) => s.id === open;
      subscription = queryClient.getQueryData(subscriptionsQuery.queryKey)?.subscriptions.some(matches)
        || await queryClient.fetchQuery({ ...subscriptionsQuery, staleTime: 0 })
          .then((data) => data.subscriptions.some(matches), () => false);
    }
    if (params.section === 'models' || subscription) {
      throw redirect({ to: '/settings/$section', params: { section: 'providers' }, search, replace: true });
    }
    if (!isSection(params.section)) throw redirect({ to: '/settings' });
  },
  loaderDeps: ({ search }) => ({ view: search.view }),
  loader: ({ params, deps, context: { queryClient } }) => {
    if (isSection(params.section)) loadSection(queryClient, params.section, deps.view);
    return firstMenu(queryClient);
  },
  component: SettingsSectionRoute,
});

function SettingsSectionRoute() {
  const { section } = Route.useParams();
  const { open, view, who, tab, range, filter, person, bot, q } = Route.useSearch({
    select: (s) => pageSearch(s),
    structuralSharing: true,
  });
  return isSection(section) ? (
    <SettingsPage
      section={section}
      open={open}
      statusView={view ?? 'health'}
      who={who}
      monitor={{ tab, range, filter, person, bot, q, open }}
    />
  ) : null;
}
