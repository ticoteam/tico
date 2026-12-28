import type { QueryClient } from '@tanstack/react-query';
import { limitsCatalogQuery, type LimitsSearch } from '@/features/limits/routing';
import {
  permissionsMeQuery,
  permissionsRequestsQuery,
  permissionsResourceQuery,
  type PermissionResourceKind,
} from './queries';

/** Access & Budgets' three views: who may do what, how much and how often, and what was asked and changed. `rules` is an
    old address only: the route sends it to Rules › Company defaults. */
export type PermissionsTab = 'access' | 'caps' | 'requests';

/* Old views by their old names: People & agents and Resources are both Access now, and Requests & log kept its place. */
const TABS: Readonly<Record<string, PermissionsTab | 'rules'>> = {
  access: 'access',
  people: 'access',
  resources: 'access',
  caps: 'caps',
  limits: 'caps',
  requests: 'requests',
  log: 'requests',
  rules: 'rules',
};
const KINDS = new Set<PermissionResourceKind>(['bot', 'task', 'thread', 'page', 'credential', 'repo', 'tool', 'group', 'meeting']);

export interface PermissionsSearch extends LimitsSearch {
  tab?: PermissionsTab | 'rules';
  actor?: string;
  kind?: PermissionResourceKind;
  id?: string;
  q?: string;
}

const text = (v: unknown, max = 200) => (typeof v === 'string' && v.trim() ? v.trim().slice(0, max) : undefined);

export function permissionsSearch(s: Record<string, unknown>): PermissionsSearch {
  const out: PermissionsSearch = {};
  const tab = typeof s.tab === 'string' ? TABS[s.tab] : undefined;
  if (tab) out.tab = tab;
  const actor = text(s.actor);
  if (actor) out.actor = actor;
  if (typeof s.kind === 'string' && KINDS.has(s.kind as PermissionResourceKind)) out.kind = s.kind as PermissionResourceKind;
  const id = text(s.id);
  if (id) out.id = id;
  const q = text(s.q, 120);
  if (q) out.q = q;
  for (const key of ['scope', 'action', 'period', 'edit'] as const) {
    const v = text(s[key]);
    if (v) out[key] = v;
  }
  return out;
}

/** The view an address shows: Access unless it names another. */
export const viewOf = (search: PermissionsSearch): PermissionsTab => (search.tab === 'caps' || search.tab === 'requests' ? search.tab : 'access');

/** Where an old `/limits` address lands: Budgets, its scope, period and editor kept. */
export function capsSearch(limits: LimitsSearch): PermissionsSearch {
  return {
    tab: 'caps',
    ...(limits.scope ? { scope: limits.scope } : {}),
    ...(limits.action ? { action: limits.action } : {}),
    ...(limits.period ? { period: limits.period } : {}),
    ...(limits.edit ? { edit: limits.edit } : {}),
  };
}

/** Prefetch only what the open view needs so the others never block on `/permissions/me`. The open requests are counted
    in every view's switch. */
export function loadPermissions(qc: QueryClient, search?: PermissionsSearch) {
  const view = viewOf(search ?? {});
  const requests = qc.prefetchQuery(permissionsRequestsQuery);
  if (view === 'requests') return requests;
  if (view === 'caps') return qc.prefetchQuery(limitsCatalogQuery(search?.scope));
  const me = qc.prefetchQuery(permissionsMeQuery);
  if (search?.kind && search?.id) return Promise.all([me, qc.prefetchQuery(permissionsResourceQuery(search.kind, search.id))]);
  return me;
}
