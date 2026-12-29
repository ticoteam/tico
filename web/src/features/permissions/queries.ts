import { queryOptions } from '@tanstack/react-query';
import { api } from '@/api/client';

export type PermissionResourceKind = 'bot' | 'task' | 'thread' | 'page' | 'credential' | 'repo' | 'tool' | 'group' | 'meeting';
export type PermissionAction = 'see' | 'read' | 'write' | 'manage';

export interface PermissionActorSummary {
  actor: string;
  kind: 'person' | 'bot';
  id: string;
  name: string;
  role: string;
  group: string | null;
  reports_to: string | null;
}

export interface PermissionBotAccess {
  bot: string;
  name: string;
  mode: string;
  see: boolean;
  read: boolean;
  write: boolean;
  manage: boolean;
  source: string;
  chain_browser_only: boolean;
}

export interface PermissionCredentialGrant {
  id: string;
  name: string;
  kind: string;
  tool_id: string | null;
  level: string;
  source: string;
}

export interface PermissionToolAccess {
  id: string;
  name: string;
  kind: string;
  level: string;
  source: string;
  can_manage: boolean;
}

export interface PermissionRepoAccess {
  full_name: string;
  access: string;
  source: string;
}

export interface PermissionPageAccess {
  id: string;
  title: string;
  bot: string;
  can_read: boolean;
  can_write: boolean;
  can_manage: boolean;
  source: string;
}

export interface PermissionMailboxAccess {
  id: string;
  address: string;
  kind: string;
  level: string;
  source: string;
}

export interface PermissionCalendarAccess {
  id: string;
  name: string;
  owner_type: string;
  level: string;
  source: string;
}

export interface PermissionGroupAccess {
  id: string;
  name: string;
  member: boolean;
  see: boolean;
  read: boolean;
  write: boolean;
  manage: boolean;
}

export interface PermissionsSubjectView {
  subject: PermissionActorSummary;
  inspected_via: string;
  chain_browser_only: boolean;
  caller_direct_human: boolean;
  manages: PermissionActorSummary[];
  groups: PermissionGroupAccess[];
  bots: PermissionBotAccess[];
  credentials: PermissionCredentialGrant[];
  tools: PermissionToolAccess[];
  repos: PermissionRepoAccess[];
  pages: PermissionPageAccess[];
  mailboxes: PermissionMailboxAccess[];
  calendars: PermissionCalendarAccess[];
}

export interface ResourceActorEntry {
  actor: string;
  kind: 'person' | 'bot';
  name: string;
  see: boolean;
  read: boolean;
  write: boolean;
  manage: boolean;
  source: string;
  chain_browser_only: boolean;
}

export interface PermissionsResourceView {
  kind: PermissionResourceKind;
  id: string;
  title: string;
  summary: string;
  audience_mode: string;
  entries: ResourceActorEntry[];
  truncated?: boolean;
  deep_link?: string;
}

export interface PermissionsExplainView {
  actor: string;
  kind: PermissionResourceKind;
  id: string;
  action: PermissionAction;
  allowed: boolean;
  reason: string;
  source: string;
  chain_browser_only: boolean;
}

export interface PermissionAccessRequestItem {
  id: string;
  subject: string;
  subject_name: string;
  resource_type: string;
  resource_id: string;
  resource_name: string;
  level: string;
  reason: string;
  requested_by: string;
  state: string;
  auto_approved: boolean;
  created_at: string;
  resolved_at: string | null;
  resolved_by: string | null;
  can_decide: boolean;
  can_grant_read_only?: boolean;
  can_take_back?: boolean;
}

export interface PermissionsRequestsView {
  requests: PermissionAccessRequestItem[];
  open_count: number;
}

export interface PermissionsRulesView {
  you: string;
  can_edit_all: boolean;
  can_edit_admin_rules: boolean;
  admin_rules: string[];
  rules: Record<string, boolean | number>;
  member_bot_limit: number;
}

export interface AuditRow {
  id: string;
  created_at: string;
  actor: string;
  object: string;
  via: string | null;
}

export interface AuditPage {
  rows: AuditRow[];
  next: string | null;
}

const enc = encodeURIComponent;
const encPath = (value: string) => value.split('/').map(enc).join('/');

export const permissionsKeys = {
  all: ['permissions'] as const,
  // Share one key for /me and subject('me') so both views stay in sync and never double-fetch.
  me: () => ['permissions', 'subject', 'me'] as const,
  subject: (actor: string) => ['permissions', 'subject', actor] as const,
  resource: (kind: PermissionResourceKind, id: string) => ['permissions', 'resource', kind, id] as const,
  explain: (actor: string, kind: PermissionResourceKind, id: string, action: PermissionAction) =>
    ['permissions', 'explain', actor, kind, id, action] as const,
  requests: () => ['permissions', 'requests'] as const,
  rules: () => ['permissions', 'rules'] as const,
  audit: () => ['permissions', 'audit'] as const,
};

/** Nothing on the live stream refreshes access, so opening it reads it again. Your own access and the requests are read
    by the page's loader too: fresh just long enough that the page shares that read. */
const JUST_READ = 10_000;

export const permissionsSubjectQuery = (actor: string) =>
  queryOptions({
    queryKey: permissionsKeys.subject(actor),
    queryFn: ({ signal }) =>
      actor === 'me'
        ? api.get<PermissionsSubjectView>('/api/v2/permissions/me', { signal })
        : api.get<PermissionsSubjectView>(`/api/v2/permissions/subject/${enc(actor)}`, { signal }),
    staleTime: actor === 'me' ? JUST_READ : 0,
    retry: false,
  });

export const permissionsMeQuery = permissionsSubjectQuery('me');

export const permissionsResourceQuery = (kind: PermissionResourceKind, id: string) =>
  queryOptions({
    queryKey: permissionsKeys.resource(kind, id),
    queryFn: ({ signal }) => api.get<PermissionsResourceView>(`/api/v2/permissions/resource/${enc(kind)}/${encPath(id)}`, { signal }),
    staleTime: 0,
    retry: false,
  });

export const permissionsExplainQuery = (actor: string, kind: PermissionResourceKind, id: string, action: PermissionAction) =>
  queryOptions({
    queryKey: permissionsKeys.explain(actor, kind, id, action),
    queryFn: ({ signal }) =>
      api.get<PermissionsExplainView>(
        `/api/v2/permissions/explain?${new URLSearchParams({ actor, kind, id, action }).toString()}`,
        { signal },
      ),
    staleTime: 0,
    retry: false,
  });

export const permissionsRequestsQuery = queryOptions({
  queryKey: permissionsKeys.requests(),
  queryFn: ({ signal }) => api.get<PermissionsRequestsView>('/api/v2/permissions/requests', { signal }),
  staleTime: JUST_READ,
});

export const permissionsRulesQuery = queryOptions({
  queryKey: permissionsKeys.rules(),
  queryFn: ({ signal }) => api.get<PermissionsRulesView>('/api/v2/permissions/rules', { signal }),
  staleTime: 0,
});

export const permissionsAuditQuery = queryOptions({
  queryKey: permissionsKeys.audit(),
  queryFn: ({ signal }) => api.get<AuditPage>('/api/v2/audit?limit=40', { signal }),
  staleTime: 0,
});

export const decidePermissionRequest = (id: string, decision: 'grant' | 'decline' | 'take-back', level?: 'read') =>
  api.post(`/api/v2/access-requests/${enc(id)}/${decision}`, level ? { level } : {});

export const savePermissionRule = (rule: string, value: boolean) =>
  api.put('/api/v2/access/rules', { [rule]: value });
