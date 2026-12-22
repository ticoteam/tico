import type { FetchQueryOptions, QueryClient } from '@tanstack/react-query';
import { lazyRouteComponent, type AsyncRouteComponent } from '@tanstack/react-router';
import { configQuery, directoryQuery, meQuery } from '@/data';
import { agentsQuery, computersQuery } from '@/features/team/routing';
import { modulesQuery } from '@/features/modules/routing';
import { placeMonitorsQuery } from '@/features/routines/routing';
import { syncConnectionsQuery } from '@/features/sync/routing';
import {
  accessQuery,
  billingQuery,
  changelogQuery,
  cloudMachinesQuery,
  healthQuery,
  historyQuery,
  monitorQuery,
  poolsQuery,
  providersQuery,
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
  for (const q of topReads(section, statusView)) void qc.prefetchQuery(q as FetchQueryOptions<unknown, Error, unknown, readonly unknown[]>);
  for (const part of fleetParts[section] ?? []) void part.preload?.();
};

/** The reads behind what a section draws above its other parts. They are asked for with its main read, and the body waits
    for their first answer, so no part is pushed down as it is read or pressed. A read that fails holds nothing back. */
export function topReads(section: SectionId, statusView: StatusView = 'health') {
  switch (section) {
    case 'agents':
      return [directoryQuery];
    case 'computers':
      return [poolsQuery, cloudMachinesQuery, meQuery];
    case 'providers':
      return [providersQuery];
    case 'status':
      return statusView === 'health' ? [placeMonitorsQuery('system:health')] : [];
    default:
      return [];
  }
}

/** A read on its way for the first time. One that failed, or is asked for again, holds nothing back: what waited on it is
    up by then, and must not go again. */
export const firstTry = (r: { isLoading: boolean; isFetched: boolean; failureCount: number }) => r.isLoading && !r.isFetched && r.failureCount === 0;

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
