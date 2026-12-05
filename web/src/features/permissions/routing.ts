import type { QueryClient } from '@tanstack/react-query';
import {
  permissionsMeQuery,
  permissionsRequestsQuery,
  permissionsResourceQuery,
  permissionsRulesQuery,
  type PermissionResourceKind,
} from './queries';

export type PermissionsTab = 'people' | 'resources' | 'rules' | 'requests';

const TABS = new Set<PermissionsTab>(['people', 'resources', 'rules', 'requests']);
const KINDS = new Set<PermissionResourceKind>(['bot', 'task', 'thread', 'page', 'credential', 'repo', 'tool', 'group', 'meeting']);

export interface PermissionsSearch {
  tab?: PermissionsTab;
  actor?: string;
  kind?: PermissionResourceKind;
  id?: string;
  q?: string;
}

const text = (v: unknown, max = 200) => (typeof v === 'string' && v.trim() ? v.trim().slice(0, max) : undefined);

export function permissionsSearch(s: Record<string, unknown>): PermissionsSearch {
  const out: PermissionsSearch = {};
  if (typeof s.tab === 'string' && TABS.has(s.tab as PermissionsTab)) out.tab = s.tab as PermissionsTab;
  const actor = text(s.actor);
  if (actor) out.actor = actor;
  if (typeof s.kind === 'string' && KINDS.has(s.kind as PermissionResourceKind)) out.kind = s.kind as PermissionResourceKind;
  const id = text(s.id);
  if (id) out.id = id;
  const q = text(s.q, 120);
  if (q) out.q = q;
  return out;
}

/** Prefetch only what the active tab needs so unrelated tabs never block on `/permissions/me`. */
export function loadPermissions(qc: QueryClient, search?: PermissionsSearch) {
  const tab = search?.tab ?? 'people';
  if (tab === 'rules') return qc.prefetchQuery(permissionsRulesQuery);
  if (tab === 'requests') return qc.prefetchQuery(permissionsRequestsQuery);
  if (tab === 'resources') {
    if (search?.kind && search?.id) return qc.prefetchQuery(permissionsResourceQuery(search.kind, search.id));
    return Promise.resolve();
  }
  return qc.prefetchQuery(permissionsMeQuery);
}
