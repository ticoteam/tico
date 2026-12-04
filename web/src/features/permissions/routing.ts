import type { QueryClient } from '@tanstack/react-query';
import {
  permissionsMeQuery,
  permissionsRequestsQuery,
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

export function loadPermissions(qc: QueryClient, search?: PermissionsSearch) {
  void qc.prefetchQuery(permissionsMeQuery);
  if (search?.tab === 'rules') void qc.prefetchQuery(permissionsRulesQuery);
  if (search?.tab === 'requests') void qc.prefetchQuery(permissionsRequestsQuery);
  return qc.ensureQueryData(permissionsMeQuery).catch(() => undefined);
}
