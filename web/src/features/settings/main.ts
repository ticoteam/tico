import type { FetchQueryOptions, QueryClient } from '@tanstack/react-query';
import { lazyRouteComponent, type AsyncRouteComponent } from '@tanstack/react-router';
import { configQuery, meQuery } from '@/data';
import { agentsQuery, computersQuery } from '@/features/team/routing';
import { modulesQuery } from '@/features/modules/routing';
import { syncConnectionsQuery } from '@/features/sync/routing';
import {
  accessQuery,
  billingQuery,
  changelogQuery,
  healthQuery,
  historyQuery,
  monitorQuery,
  screeningQuery,
  subscriptionsQuery,
} from './queries';
import type { SectionId, StatusView } from './sections';

const loadFleet = () => import('./Agents');
export const Agents = lazyRouteComponent(loadFleet, 'Agents');
export const Computers = lazyRouteComponent(loadFleet, 'Computers');
export const AddComputer = lazyRouteComponent(loadFleet, 'AddComputer');
export const Providers = lazyRouteComponent(() => import('./Providers'), 'Providers');
export const Monitor = lazyRouteComponent(() => import('./Monitor'), 'Monitor');
export const SocialSettings = lazyRouteComponent(() => import('@/features/social/SocialSettings'), 'SocialSettings');

const fleetParts: Partial<Record<SectionId, readonly Pick<AsyncRouteComponent<object>, 'preload'>[]>> = {
  agents: [Agents],
  computers: [Computers, AddComputer],
  providers: [Providers],
  status: [Monitor],
  social: [SocialSettings],
};

/** The server said this read is for owners and admins. */
export const isForbidden = (e: unknown) => (e as { status?: number } | null)?.status === 403;

/** Warm the section's read and lazy code on hover or entry without blocking the route transition: Settings keeps its
    header, search and section list mounted while only the section body loads or shows a fault. */
export const loadSection = (qc: QueryClient, section: SectionId, statusView: StatusView = 'health'): void => {
  void qc.prefetchQuery(meQuery);
  void qc.prefetchQuery(mainQuery(section, statusView) as FetchQueryOptions<unknown, Error, unknown, readonly unknown[]>);
  for (const part of fleetParts[section] ?? []) void part.preload?.();
};

/** The one read a section cannot draw without: the route loads it first, and its state is the page's state. */
export function mainQuery(section: SectionId, statusView: StatusView = 'health') {
  switch (section) {
    case 'general':
      return configQuery;
    case 'people':
      return accessQuery;
    case 'agents':
      return agentsQuery;
    case 'computers':
      return computersQuery;
    case 'providers':
      return subscriptionsQuery;
    case 'issue-sync':
      return syncConnectionsQuery;
    case 'modules':
      return modulesQuery;
    case 'security':
      return screeningQuery;
    case 'billing':
      return billingQuery;
    case 'status':
      return statusView === 'monitor' ? monitorQuery : statusView === 'history' ? historyQuery : healthQuery;
    case 'changelog':
      return changelogQuery;
    case 'social':
    case 'account':
      return meQuery;
  }
}
