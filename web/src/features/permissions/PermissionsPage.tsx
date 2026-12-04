import { useQuery, useQueryClient } from '@tanstack/react-query';
import { Link, useNavigate, type LinkProps } from '@tanstack/react-router';
import { useMemo, useState } from 'react';
import { ApiError } from '@/api/client';
import { useDirectoryShape } from '@/data';
import { Ago } from '@/kit/Ago';
import { Avatar } from '@/kit/Avatar';
import { Button } from '@/kit/Button';
import { Empty } from '@/kit/Empty';
import { Field, SettledSearch } from '@/kit/Field';
import { Pill } from '@/kit/Pill';
import { Segmented } from '@/kit/Segmented';
import { Select } from '@/kit/Select';
import { Switch } from '@/kit/Switch';
import { toast } from '@/kit/Toast';
import { List, Section, SidePanel, type PageTab } from '@/pagekinds';
import {
  decidePermissionRequest,
  permissionsAuditQuery,
  permissionsExplainQuery,
  permissionsKeys,
  permissionsMeQuery,
  permissionsRequestsQuery,
  permissionsResourceQuery,
  permissionsRulesQuery,
  permissionsSubjectQuery,
  savePermissionRule,
  type PermissionAction,
  type PermissionResourceKind,
  type PermissionsSubjectView,
} from './queries';
import type { PermissionsSearch, PermissionsTab } from './routing';
import './permissions.css';

const RESOURCE_KINDS: readonly { value: PermissionResourceKind; label: string }[] = [
  { value: 'bot', label: 'Agent' },
  { value: 'task', label: 'Task' },
  { value: 'thread', label: 'Thread' },
  { value: 'page', label: 'Page' },
  { value: 'credential', label: 'Credential' },
  { value: 'repo', label: 'Repository' },
  { value: 'tool', label: 'Tool' },
  { value: 'group', label: 'Group' },
  { value: 'meeting', label: 'Meeting' },
];

const ACTIONS: readonly { value: PermissionAction; label: string }[] = [
  { value: 'see', label: 'See' },
  { value: 'read', label: 'Read' },
  { value: 'write', label: 'Write' },
  { value: 'manage', label: 'Manage' },
];

const RULE_LABELS: readonly { key: string; label: string; detail: string }[] = [
  { key: 'agent_ops_manages_bots', label: 'Agent Ops manages agents', detail: 'Allow Agent Ops runs to manage non-built-in agents' },
  { key: 'managers_manage_reports', label: 'Managers manage reports', detail: 'Allow manager agents to update their direct reports' },
  { key: 'admin_credentials', label: 'Admins manage credentials', detail: 'Allow admins to store and grant company credentials' },
  { key: 'members_store_credentials', label: 'Members add keys for managed agents', detail: 'Allow members to store credentials for agents they manage' },
  { key: 'member_tokens', label: 'Personal API tokens', detail: 'Allow members to create personal API tokens' },
  { key: 'support_access', label: 'Tico support access', detail: 'Allow owners or admins to grant time-limited support sessions' },
  { key: 'assistant_direct', label: 'Direct Tico writes', detail: 'Allow direct task and message actions without confirmation cards' },
  { key: 'agent_ops_direct', label: 'Direct Agent Ops changes', detail: 'Allow Agent Ops provider and limit updates without cards' },
  { key: 'org_rule_checks', label: 'Org rule checks', detail: 'Check outputs against company rules' },
  { key: 'topic_fresh', label: 'Fresh topic chats', detail: 'Start direct chats fresh when the topic changes' },
];

const PERMISSION_AUDIT_RE = /(:access$|^access\.|^rule|^group:|^bot:|^human:|^tool:|^credential:|^repo:|^page:)/;

const toPath = (p: string) => p as LinkProps['to'];

function isNotFound(err: unknown): boolean {
  return err instanceof ApiError && err.status === 404;
}

function errorText(err: unknown, fallback: string): string {
  if (err instanceof ApiError && err.message) return err.message;
  return fallback;
}

function levelsText(entry: { see: boolean; read: boolean; write: boolean; manage: boolean }): string {
  const names = (['see', 'read', 'write', 'manage'] as const).filter((k) => entry[k]);
  return names.length ? names.join(', ') : 'none';
}

export function PermissionsPage({ search }: { search: PermissionsSearch }) {
  const navigate = useNavigate();
  const tab: PermissionsTab = search.tab ?? 'people';
  const requests = useQuery(permissionsRequestsQuery);

  const go = (next: Partial<PermissionsSearch>) => {
    void navigate({
      to: '/permissions',
      search: {
        ...(next.tab ?? tab ? { tab: next.tab ?? tab } : {}),
        ...(next.actor !== undefined ? (next.actor ? { actor: next.actor } : {}) : search.actor ? { actor: search.actor } : {}),
        ...(next.kind !== undefined ? (next.kind ? { kind: next.kind } : {}) : search.kind ? { kind: search.kind } : {}),
        ...(next.id !== undefined ? (next.id ? { id: next.id } : {}) : search.id ? { id: search.id } : {}),
        ...(next.q !== undefined ? (next.q ? { q: next.q } : {}) : search.q ? { q: search.q } : {}),
      },
      replace: true,
    });
  };

  const tabs: PageTab[] = [
    { label: 'People & agents', to: '/permissions', search: { tab: 'people' }, on: tab === 'people' },
    { label: 'Resources', to: '/permissions', search: { tab: 'resources' }, on: tab === 'resources' },
    { label: 'Rules & defaults', to: '/permissions', search: { tab: 'rules' }, on: tab === 'rules' },
    {
      label: 'Requests & log',
      to: '/permissions',
      search: { tab: 'requests' },
      count: requests.data?.open_count || undefined,
      on: tab === 'requests',
    },
  ];

  const openActor = tab === 'people' ? search.actor : undefined;

  return (
    <List
      className="perm"
      title="Permissions"
      path="/permissions"
      tabs={tabs}
      search={
        tab === 'people' ? (
          <SettledSearch label="Search people and agents" placeholder="Filter people and agents" value={search.q ?? ''} onSettle={(q) => go({ q })} />
        ) : undefined
      }
      actions={
        tab === 'people' ? (
          <Button
            variant={search.actor === 'me' ? 'primary' : undefined}
            data-phone
            onClick={() => go({ tab: 'people', actor: 'me' })}
          >
            My access
          </Button>
        ) : undefined
      }
      sections={
        tab === 'people' ? (
          <PeopleTab query={search.q ?? ''} selected={search.actor} onSelect={(actor) => go({ tab: 'people', actor })} />
        ) : tab === 'resources' ? (
          <ResourcesTab
            key={`${search.kind ?? 'bot'}:${search.id ?? ''}`}
            kind={search.kind ?? 'bot'}
            id={search.id ?? ''}
            onInspect={(kind, id) => go({ tab: 'resources', kind, id })}
          />
        ) : tab === 'rules' ? (
          <RulesTab />
        ) : (
          <RequestsTab />
        )
      }
      panel={
        openActor ? (
          <SubjectDrawer
            key={openActor}
            actor={openActor}
            onClose={() => go({ actor: '' })}
            onOpenResource={(kind, id) => go({ tab: 'resources', kind, id, actor: '' })}
          />
        ) : null
      }
    />
  );
}

function PeopleTab({
  query,
  selected,
  onSelect,
}: {
  query: string;
  selected?: string;
  onSelect: (actor: string) => void;
}) {
  const me = useQuery(permissionsMeQuery);
  const shape = useDirectoryShape();
  const [scope, setScope] = useState<'all' | 'people' | 'agents'>('all');

  const inspectable = useMemo(() => {
    const view = me.isError ? undefined : me.data;
    if (!view) return null;
    const role = view.subject.role;
    if (role === 'owner' || role === 'admin') return 'all' as const;
    const allowed = new Set<string>([view.subject.actor]);
    if (view.caller_direct_human) {
      for (const m of view.manages) allowed.add(m.actor);
    }
    return allowed;
  }, [me.data, me.isError]);

  const canInspect = (actorId: string) => {
    if (inspectable === null || inspectable === 'all') return true;
    return inspectable.has(actorId);
  };

  const actors = useMemo(() => {
    const list = shape?.actors ?? [];
    const q = query.trim().toLowerCase();
    return list.filter((a) => {
      if (scope === 'people' && a.kind !== 'person') return false;
      if (scope === 'agents' && a.kind !== 'agent') return false;
      if (!q) return true;
      return a.name.toLowerCase().includes(q) || a.id.toLowerCase().includes(q) || (a.team ?? '').toLowerCase().includes(q);
    });
  }, [shape, query, scope]);

  const people = actors.filter((a) => a.kind === 'person');
  const agents = actors.filter((a) => a.kind === 'agent');

  return (
    <>
      <div className="perm-bar">
        <Segmented
          label="Show"
          options={[
            { value: 'all', label: 'All' },
            { value: 'people', label: 'People' },
            { value: 'agents', label: 'Agents' },
          ]}
          value={scope}
          onValueChange={(v) => setScope(v as 'all' | 'people' | 'agents')}
        />
        {!me.isError && me.data && (
          <button
            type="button"
            className="perm-chip"
            onClick={() => onSelect('me')}
          >
            {`Signed in as ${me.data.subject.name} (${me.data.subject.role})`}
          </button>
        )}
      </div>

      {me.isError && !isNotFound(me.error) && (
        <div role="alert" className="perm-result">
          <p className="perm-note">{errorText(me.error, "Couldn't load your access summary")}</p>
          <Button variant="quiet" onClick={() => void me.refetch()}>
            Retry
          </Button>
        </div>
      )}

      {scope !== 'agents' && (
        <Section name="People" count={people.length}>
          {people.length ? (
            <div className="perm-list">
              {people.map((a) => {
                const ok = canInspect(a.id);
                return ok ? (
                  <button
                    key={a.id}
                    type="button"
                    className={selected === a.id ? 'perm-row is-selected' : 'perm-row'}
                    onClick={() => onSelect(a.id)}
                  >
                    <Avatar decorative kind="person" name={a.name} hue={a.hue} size={22} />
                    <span className="perm-row-main">
                      <span className="perm-row-name">{a.name}</span>
                      <span className="perm-row-sub">{a.team || a.id}</span>
                    </span>
                    <Pill>Inspect</Pill>
                  </button>
                ) : (
                  <div key={a.id} className="perm-row">
                    <Avatar decorative kind="person" name={a.name} hue={a.hue} size={22} />
                    <span className="perm-row-main">
                      <span className="perm-row-name">{a.name}</span>
                      <span className="perm-row-sub">{a.team || a.id}</span>
                    </span>
                  </div>
                );
              })}
            </div>
          ) : (
            <Empty title="No matching people" />
          )}
        </Section>
      )}

      {scope !== 'people' && (
        <Section name="Agents" count={agents.length}>
          {agents.length ? (
            <div className="perm-list">
              {agents.map((a) => {
                const ok = canInspect(a.id);
                return ok ? (
                  <button
                    key={a.id}
                    type="button"
                    className={selected === a.id ? 'perm-row is-selected' : 'perm-row'}
                    onClick={() => onSelect(a.id)}
                  >
                    <Avatar decorative kind="agent" name={a.name} hue={a.hue} size={22} />
                    <span className="perm-row-main">
                      <span className="perm-row-name">{a.name}</span>
                      <span className="perm-row-sub">{a.team || a.slug || a.id}</span>
                    </span>
                    <Pill>Inspect</Pill>
                  </button>
                ) : (
                  <div key={a.id} className="perm-row">
                    <Avatar decorative kind="agent" name={a.name} hue={a.hue} size={22} />
                    <span className="perm-row-main">
                      <span className="perm-row-name">{a.name}</span>
                      <span className="perm-row-sub">{a.team || a.slug || a.id}</span>
                    </span>
                  </div>
                );
              })}
            </div>
          ) : (
            <Empty title="No matching agents" />
          )}
        </Section>
      )}
    </>
  );
}

function SubjectDrawer({
  actor,
  onClose,
  onOpenResource,
}: {
  actor: string;
  onClose: () => void;
  onOpenResource: (kind: PermissionResourceKind, id: string) => void;
}) {
  const q = useQuery(permissionsSubjectQuery(actor));
  const [checkKind, setCheckKind] = useState<PermissionResourceKind>('bot');
  const [checkId, setCheckId] = useState('');
  const [checkAction, setCheckAction] = useState<PermissionAction>('read');
  const [submitted, setSubmitted] = useState<{ kind: PermissionResourceKind; id: string; action: PermissionAction } | null>(null);

  const explain = useQuery({
    ...permissionsExplainQuery(actor, submitted?.kind ?? 'bot', submitted?.id ?? '', submitted?.action ?? 'read'),
    enabled: Boolean(submitted && submitted.id.trim()),
  });

  // Never render stale cached data when a refetch failed or returned 404 (revoked access).
  const data: PermissionsSubjectView | undefined = q.isError ? undefined : q.data;
  const explainData = explain.isError ? undefined : explain.data;

  return (
    <SidePanel
      title={data ? data.subject.name : actor === 'me' ? 'My access' : 'Subject access'}
      onClose={onClose}
    >
      <div className="perm-panel">
        {q.isPending && <p className="perm-note">Loading access summary...</p>}
        {q.isError && (
          isNotFound(q.error) ? (
            <Empty title="Access details unavailable" />
          ) : (
            <div role="alert" className="perm-result">
              <p className="perm-note">{errorText(q.error, "Couldn't load access details")}</p>
              <Button variant="quiet" onClick={() => void q.refetch()}>
                Retry
              </Button>
            </div>
          )
        )}
        {data && (
          <>
            <div className="perm-pills">
              <Pill>{data.subject.role}</Pill>
              {data.subject.group && <Pill>{data.subject.group}</Pill>}
              {data.chain_browser_only && <Pill flag>Org chart (browser only)</Pill>}
            </div>

            <div className="perm-block">
              <h3 className="perm-block-head">Access check</h3>
              <div className="perm-form">
                <Select
                  label="Resource kind"
                  options={RESOURCE_KINDS}
                  value={checkKind}
                  onValueChange={(v) => setCheckKind(v as PermissionResourceKind)}
                />
                <div className="perm-field">
                  <Field
                    label="Resource id"
                    value={checkId}
                    onValueChange={setCheckId}
                    placeholder="slug, task id, or owner/repo"
                    autoComplete="off"
                  />
                </div>
                <Select
                  label="Action"
                  options={ACTIONS}
                  value={checkAction}
                  onValueChange={(v) => setCheckAction(v as PermissionAction)}
                />
                <Button
                  variant="primary"
                  disabled={!checkId.trim()}
                  onClick={() => setSubmitted({ kind: checkKind, id: checkId.trim(), action: checkAction })}
                >
                  Check
                </Button>
              </div>
              {explainData && (
                <div className="perm-result" role="status" aria-live="polite">
                  <div className="perm-pills">
                    <Pill flag={!explainData.allowed}>{explainData.allowed ? 'Allowed' : 'Denied'}</Pill>
                    <Pill flag={explainData.chain_browser_only}>
                      {explainData.chain_browser_only ? 'Org chart (browser only)' : explainData.source}
                    </Pill>
                  </div>
                  <p className="perm-note">{explainData.reason}</p>
                </div>
              )}
              {explain.isError && (
                <div role={isNotFound(explain.error) ? 'status' : 'alert'} aria-live="polite" className="perm-result">
                  <p className="perm-note">
                    {isNotFound(explain.error)
                      ? 'Resource not found or outside your visibility scope.'
                      : errorText(explain.error, "Couldn't check access")}
                  </p>
                </div>
              )}
            </div>

            {data.manages.length > 0 && (
              <div className="perm-block">
                <h3 className="perm-block-head">{`Manages (${data.manages.length})`}</h3>
                {data.manages.map((m) => (
                  <div key={m.actor} className="perm-kv">
                    <span>{m.name}</span>
                    <Pill>{m.role}</Pill>
                  </div>
                ))}
              </div>
            )}

            {data.groups.length > 0 && (
              <div className="perm-block">
                <h3 className="perm-block-head">{`Groups (${data.groups.length})`}</h3>
                {data.groups.map((g) => (
                  <div key={g.id} className="perm-kv">
                    <button
                      type="button"
                      className="perm-chip"
                      onClick={() => onOpenResource('group', g.id)}
                    >
                      {g.name}
                    </button>
                    <span className="perm-pills">
                      {g.member && <Pill>member</Pill>}
                      <Pill>{levelsText(g)}</Pill>
                    </span>
                  </div>
                ))}
              </div>
            )}

            <div className="perm-block">
              <h3 className="perm-block-head">{`Agents (${data.bots.length})`}</h3>
              {data.bots.length ? (
                data.bots.map((b) => (
                  <div key={b.bot} className="perm-kv">
                    <button
                      type="button"
                      className="perm-chip"
                      onClick={() => onOpenResource('bot', b.bot)}
                    >
                      {b.name}
                    </button>
                    <span className="perm-pills">
                      <Pill>{levelsText(b)}</Pill>
                      {b.chain_browser_only && <Pill flag>Org chart (browser only)</Pill>}
                    </span>
                  </div>
                ))
              ) : (
                <p className="perm-note">None</p>
              )}
            </div>

            <div className="perm-block">
              <h3 className="perm-block-head">{`Credentials (${data.credentials.length})`}</h3>
              {data.credentials.length ? (
                data.credentials.map((c) => (
                  <div key={c.id} className="perm-kv">
                    <button type="button" className="perm-chip" onClick={() => onOpenResource('credential', c.id)}>
                      {c.name}
                    </button>
                    <span className="perm-pills">
                      <Pill>{c.level}</Pill>
                      <Pill>{c.source}</Pill>
                    </span>
                  </div>
                ))
              ) : (
                <p className="perm-note">None</p>
              )}
            </div>

            <div className="perm-block">
              <h3 className="perm-block-head">{`Tools (${data.tools.length})`}</h3>
              {data.tools.length ? (
                data.tools.map((t) => (
                  <div key={t.id} className="perm-kv">
                    <button type="button" className="perm-chip" onClick={() => onOpenResource('tool', t.id)}>
                      {t.name}
                    </button>
                    <span className="perm-pills">
                      <Pill>{t.level}</Pill>
                      <Pill>{t.source}</Pill>
                    </span>
                  </div>
                ))
              ) : (
                <p className="perm-note">None</p>
              )}
            </div>

            <div className="perm-block">
              <h3 className="perm-block-head">{`Repositories (${data.repos.length})`}</h3>
              {data.repos.length ? (
                data.repos.map((r) => (
                  <div key={r.full_name} className="perm-kv">
                    <button type="button" className="perm-chip" onClick={() => onOpenResource('repo', r.full_name)}>
                      {r.full_name}
                    </button>
                    <Pill>{r.access}</Pill>
                  </div>
                ))
              ) : (
                <p className="perm-note">None</p>
              )}
            </div>

            {data.pages.length > 0 && (
              <div className="perm-block">
                <h3 className="perm-block-head">{`Pages (${data.pages.length})`}</h3>
                {data.pages.map((p) => (
                  <div key={p.id} className="perm-kv">
                    <button type="button" className="perm-chip" onClick={() => onOpenResource('page', p.id)}>
                      {p.title}
                    </button>
                    <Pill>{p.source}</Pill>
                  </div>
                ))}
              </div>
            )}

            {data.mailboxes.length > 0 && (
              <div className="perm-block">
                <h3 className="perm-block-head">{`Mailboxes (${data.mailboxes.length})`}</h3>
                {data.mailboxes.map((m) => (
                  <div key={m.id} className="perm-kv">
                    <span>{m.address}</span>
                    <span className="perm-pills">
                      <Pill>{m.kind}</Pill>
                      <Pill>{m.level}</Pill>
                    </span>
                  </div>
                ))}
              </div>
            )}

            {data.calendars.length > 0 && (
              <div className="perm-block">
                <h3 className="perm-block-head">{`Calendars (${data.calendars.length})`}</h3>
                {data.calendars.map((c) => (
                  <div key={c.id} className="perm-kv">
                    <span>{c.name}</span>
                    <Pill>{c.level}</Pill>
                  </div>
                ))}
              </div>
            )}
          </>
        )}
      </div>
    </SidePanel>
  );
}

function ResourcesTab({
  kind,
  id,
  onInspect,
}: {
  kind: PermissionResourceKind;
  id: string;
  onInspect: (kind: PermissionResourceKind, id: string) => void;
}) {
  const [draftKind, setDraftKind] = useState<PermissionResourceKind>(kind);
  const [draftId, setDraftId] = useState(id);

  const shape = useDirectoryShape();
  const q = useQuery({
    ...permissionsResourceQuery(kind, id),
    enabled: Boolean(id.trim()),
  });

  // Never render stale cached resource data when a refetch errors or returns 404.
  const data = q.isError ? undefined : q.data;

  const quickAgents = useMemo(() => (shape?.actors ?? []).filter((a) => a.kind === 'agent').slice(0, 8), [shape]);
  const quickGroups = useMemo(() => (shape?.teams ?? []).slice(0, 8), [shape]);

  return (
    <>
      <Section name="Inspect a resource">
        <div className="perm-form">
          <Select
            label="Kind"
            options={RESOURCE_KINDS}
            value={draftKind}
            onValueChange={(v) => setDraftKind(v as PermissionResourceKind)}
          />
          <div className="perm-field">
            <Field
              label="Resource id"
              value={draftId}
              onValueChange={setDraftId}
              placeholder="agent slug, tool id, page id, group id, or owner/repo"
              autoComplete="off"
            />
          </div>
          <Button
            variant="primary"
            disabled={!draftId.trim()}
            onClick={() => onInspect(draftKind, draftId.trim())}
          >
            Inspect
          </Button>
        </div>

        {(quickAgents.length > 0 || quickGroups.length > 0) && (
          <div className="perm-chips">
            {quickAgents.map((a) => {
              const slug = a.slug || a.id.replace(/^bot:/, '');
              return (
                <button
                  key={a.id}
                  type="button"
                  className="perm-chip"
                  onClick={() => {
                    setDraftKind('bot');
                    setDraftId(slug);
                    onInspect('bot', slug);
                  }}
                >
                  {a.name}
                </button>
              );
            })}
            {quickGroups.map((g) => (
              <button
                key={g.id}
                type="button"
                className="perm-chip"
                onClick={() => {
                  setDraftKind('group');
                  setDraftId(g.id);
                  onInspect('group', g.id);
                }}
              >
                {g.name}
              </button>
            ))}
          </div>
        )}
      </Section>

      {id && (
        <Section name={data ? data.title : `${kind} ${id}`} count={data?.entries.length}>
          {q.isPending && <p className="perm-note">Loading resource access...</p>}
          {q.isError && (
            isNotFound(q.error) ? (
              <Empty title="Resource not found or not readable" />
            ) : (
              <div role="alert" className="perm-result">
                <p className="perm-note">{errorText(q.error, "Couldn't load resource access")}</p>
                <Button variant="quiet" onClick={() => void q.refetch()}>
                  Retry
                </Button>
              </div>
            )
          )}
          {data && (
            <div className="perm-block">
              <div className="perm-pills">
                <Pill>{data.audience_mode}</Pill>
                <span className="perm-note">{data.summary}</span>
                {data.truncated && <Pill flag>Showing first 200</Pill>}
                {data.deep_link && (
                  <Link className="perm-link" to={toPath(data.deep_link)}>
                    Open resource
                  </Link>
                )}
              </div>
              {data.entries.length ? (
                data.entries.map((e) => (
                  <div key={e.actor} className="perm-kv">
                    <span>{e.name}</span>
                    <span className="perm-pills">
                      <Pill>{levelsText(e)}</Pill>
                      <Pill flag={e.chain_browser_only}>
                        {e.chain_browser_only ? 'Org chart (browser only)' : e.source}
                      </Pill>
                    </span>
                  </div>
                ))
              ) : (
                <Empty title="No visible actors have access" />
              )}
            </div>
          )}
        </Section>
      )}
    </>
  );
}

function RulesTab() {
  const qc = useQueryClient();
  const q = useQuery(permissionsRulesQuery);
  const [busy, setBusy] = useState<string | null>(null);

  const toggle = async (key: string, next: boolean) => {
    setBusy(key);
    try {
      await savePermissionRule(key, next);
      await qc.invalidateQueries({ queryKey: permissionsKeys.rules() });
      toast({ text: 'Rule updated', kind: 'done' });
    } catch (err) {
      toast({ text: errorText(err, "Couldn't update rule") });
    } finally {
      setBusy(null);
    }
  };

  if (q.isPending) return <p className="perm-note">Loading company rules...</p>;
  if (q.isError) {
    return (
      <div role="alert" className="perm-result">
        <p className="perm-note">{errorText(q.error, "Couldn't load company rules")}</p>
        <Button variant="quiet" onClick={() => void q.refetch()}>
          Retry
        </Button>
      </div>
    );
  }
  if (!q.data) return <Empty title="Company rules unavailable" />;

  const adminSet = new Set(q.data.admin_rules);

  return (
    <>
      <Section name="Company defaults">
        <div className="perm-kv">
          <span>Your role</span>
          <Pill>{q.data.you}</Pill>
        </div>
        <div className="perm-kv">
          <span>Agent limit per member</span>
          <Pill>{String(q.data.member_bot_limit)}</Pill>
        </div>
        <div className="perm-kv">
          <span>Sign-in allowlist and roles</span>
          <Link className="perm-link" to="/settings/$section" params={{ section: 'people' }}>
            Open settings
          </Link>
        </div>
      </Section>

      <Section name="Company rules">
        {RULE_LABELS.filter((r) => typeof q.data.rules[r.key] === 'boolean').map((item) => {
          const canEdit = q.data.can_edit_all || (q.data.can_edit_admin_rules && adminSet.has(item.key));
          return (
            <div key={item.key} className="perm-kv">
              <div className="perm-row-main">
                <span className="perm-row-name">{item.label}</span>
                <span className="perm-row-sub">{item.detail}</span>
              </div>
              <Switch
                label={item.label}
                labelHidden
                checked={Boolean(q.data.rules[item.key])}
                disabled={!canEdit || busy === item.key}
                onCheckedChange={(next) => void toggle(item.key, next)}
              />
            </div>
          );
        })}
      </Section>
    </>
  );
}

function RequestsTab() {
  const qc = useQueryClient();
  const reqs = useQuery(permissionsRequestsQuery);
  const audit = useQuery(permissionsAuditQuery);
  const [busyId, setBusyId] = useState<string | null>(null);

  const act = async (id: string, decision: 'grant' | 'decline' | 'take-back', level?: 'read') => {
    setBusyId(id);
    try {
      await decidePermissionRequest(id, decision, level);
      await qc.invalidateQueries({ queryKey: permissionsKeys.all });
      const msg =
        decision === 'grant'
          ? level === 'read'
            ? 'Read access granted'
            : 'Access granted'
          : decision === 'take-back'
            ? 'Access taken back'
            : 'Request declined';
      toast({ text: msg, kind: 'done' });
    } catch (err) {
      toast({ text: errorText(err, "Couldn't update request") });
    } finally {
      setBusyId(null);
    }
  };

  const permAuditRows = useMemo(
    () => (audit.isError ? [] : (audit.data?.rows ?? []).filter((r) => PERMISSION_AUDIT_RE.test(r.object))),
    [audit.data, audit.isError],
  );

  return (
    <>
      <Section name="Access requests" count={reqs.isError ? undefined : reqs.data?.requests.length}>
        {reqs.isPending ? (
          <p className="perm-note">Loading access requests...</p>
        ) : reqs.isError ? (
          <div role="alert" className="perm-result">
            <p className="perm-note">{errorText(reqs.error, "Couldn't load access requests")}</p>
            <Button variant="quiet" onClick={() => void reqs.refetch()}>
              Retry
            </Button>
          </div>
        ) : reqs.data?.requests.length ? (
          reqs.data.requests.map((r) => (
            <div key={r.id} className="perm-req-row">
              <div className="perm-row-main">
                <span className="perm-row-name">{`${r.subject_name} requested ${r.level} on ${r.resource_name}`}</span>
                <span className="perm-row-sub">{r.reason || `${r.resource_type} request`}</span>
              </div>
              <div className="perm-req-actions">
                <Pill flag={r.state === 'open'}>{r.state}</Pill>
                {r.can_decide && (
                  <>
                    <Button
                      variant="primary"
                      aria-label={`Grant ${r.subject_name} access to ${r.resource_name}`}
                      disabled={busyId === r.id}
                      onClick={() => void act(r.id, 'grant')}
                    >
                      Grant
                    </Button>
                    {r.can_grant_read_only && (
                      <Button
                        variant="quiet"
                        aria-label={`Grant ${r.subject_name} read access to ${r.resource_name}`}
                        disabled={busyId === r.id}
                        onClick={() => void act(r.id, 'grant', 'read')}
                      >
                        Read only
                      </Button>
                    )}
                    <Button
                      variant="quiet"
                      aria-label={`Decline ${r.subject_name} request for ${r.resource_name}`}
                      disabled={busyId === r.id}
                      onClick={() => void act(r.id, 'decline')}
                    >
                      Decline
                    </Button>
                  </>
                )}
                {r.can_take_back && (
                  <Button
                    variant="quiet"
                    aria-label={`Take back ${r.subject_name} access to ${r.resource_name}`}
                    disabled={busyId === r.id}
                    onClick={() => void act(r.id, 'take-back')}
                  >
                    Take back
                  </Button>
                )}
              </div>
            </div>
          ))
        ) : (
          <Empty title="No access requests" />
        )}
      </Section>

      <Section name="Permission audit log" count={audit.isError ? undefined : permAuditRows.length}>
        {audit.isPending ? (
          <p className="perm-note">Loading audit log...</p>
        ) : audit.isError ? (
          <div role="alert" className="perm-result">
            <p className="perm-note">{errorText(audit.error, "Couldn't load audit log")}</p>
            <Button variant="quiet" onClick={() => void audit.refetch()}>
              Retry
            </Button>
          </div>
        ) : permAuditRows.length ? (
          permAuditRows.map((row) => (
            <div key={row.id} className="perm-kv">
              <div className="perm-row-main">
                <span className="perm-row-name">{row.object}</span>
                <span className="perm-row-sub">{row.via ? `${row.actor} via ${row.via}` : row.actor}</span>
              </div>
              <Ago at={row.created_at} className="row-age" />
            </div>
          ))
        ) : (
          <Empty title="No audit events yet" />
        )}
      </Section>
    </>
  );
}
