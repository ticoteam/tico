import { useQuery, useQueryClient } from '@tanstack/react-query';
import { Link, useNavigate, type LinkProps } from '@tanstack/react-router';
import { useMemo, useState } from 'react';
import { useDirectoryShape } from '@/data';
import { Ago } from '@/kit/Ago';
import { Avatar } from '@/kit/Avatar';
import { Button } from '@/kit/Button';
import { Empty } from '@/kit/Empty';
import { Field, SettledSearch } from '@/kit/Field';
import { Pill } from '@/kit/Pill';
import { Segmented } from '@/kit/Segmented';
import { Select } from '@/kit/Select';
import { toast } from '@/kit/Toast';
import { LimitsBody, type LimitsSearch } from '@/features/limits/exports';
import { List, Section, SidePanel } from '@/pagekinds';
import {
  decidePermissionRequest,
  permissionsAuditQuery,
  permissionsExplainQuery,
  permissionsKeys,
  permissionsMeQuery,
  permissionsRequestsQuery,
  permissionsResourceQuery,
  permissionsSubjectQuery,
  type PermissionAction,
  type PermissionResourceKind,
  type PermissionsSubjectView,
} from './queries';
import { errorText, isNotFound } from './errors';
import { viewOf, type PermissionsSearch, type PermissionsTab } from './routing';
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

const PERMISSION_AUDIT_RE = /(:access$|^access\.|^rule|^group:|^bot:|^human:|^tool:|^credential:|^repo:|^page:)/;

const toPath = (p: string) => p as LinkProps['to'];

function levelsText(entry: { see: boolean; read: boolean; write: boolean; manage: boolean }): string {
  const names = (['see', 'read', 'write', 'manage'] as const).filter((k) => entry[k]);
  return names.length ? names.join(', ') : 'none';
}

const VIEW_LEDE: Record<PermissionsTab, string> = {
  access: 'Who can see, read, write and manage each teammate and resource.',
  caps: 'How much and how often: spend caps, pace limits, the runaway guard and the holds on now.',
  requests: 'Access people and agents asked for, and each change to who may do what.',
};

export function PermissionsPage({ search }: { search: PermissionsSearch }) {
  const navigate = useNavigate();
  const view = viewOf(search);
  const requests = useQuery(permissionsRequestsQuery);
  const open = requests.isError ? 0 : (requests.data?.open_count ?? 0);

  const go = (next: Partial<PermissionsSearch>) => {
    const keep = (key: 'actor' | 'kind' | 'id' | 'q') =>
      next[key] !== undefined ? (next[key] ? { [key]: next[key] } : {}) : search[key] ? { [key]: search[key] } : {};
    void navigate({
      to: '/permissions',
      search: { tab: 'access' as const, ...keep('actor'), ...keep('kind'), ...keep('id'), ...keep('q') },
      replace: true,
    });
  };
  const show = (next: PermissionsTab) => void navigate({ to: '/permissions', search: { tab: next } });
  const caps = (next: LimitsSearch) => void navigate({ to: '/permissions', search: { tab: 'caps' as const, ...next } });

  const views = [
    { value: 'access' as const, label: 'Access' },
    { value: 'caps' as const, label: 'Caps & Budgets' },
    { value: 'requests' as const, label: open ? `Requests & Log (${open})` : 'Requests & Log' },
  ];

  const openActor = view === 'access' ? search.actor : undefined;

  return (
    <List
      className="perm"
      title="Access & Limits"
      path="/permissions"
      after={<Segmented label="View" className="perm-views" options={views} value={view} onValueChange={show} />}
      search={
        view === 'access' ? (
          <SettledSearch label="Search people and agents" placeholder="Filter people and agents" value={search.q ?? ''} onSettle={(q) => go({ q })} />
        ) : undefined
      }
      actions={
        view === 'access' ? (
          <Button variant={search.actor === 'me' ? 'primary' : undefined} data-phone onClick={() => go({ actor: 'me' })}>
            My access
          </Button>
        ) : undefined
      }
      sections={
        <>
          <p className="perm-lede" data-target={`permissions-view:${view}`}>
            {VIEW_LEDE[view]}
          </p>
          {view === 'access' ? (
            <div className="perm-stack is-wide">
              <div className="perm-grid">
                <PeopleCard query={search.q ?? ''} selected={search.actor} onSelect={(actor) => go({ actor })} />
                <ResourceCards
                  key={`${search.kind ?? 'bot'}:${search.id ?? ''}`}
                  kind={search.kind ?? 'bot'}
                  id={search.id ?? ''}
                  onInspect={(kind, id) => go({ kind, id })}
                />
              </div>
            </div>
          ) : view === 'caps' ? (
            <LimitsBody search={{ scope: search.scope, action: search.action, period: search.period, edit: search.edit }} onSearch={caps} />
          ) : (
            <div className="perm-stack">
              <RequestsView />
            </div>
          )}
        </>
      }
      panel={
        openActor ? (
          <SubjectDrawer
            key={openActor}
            actor={openActor}
            onClose={() => go({ actor: '' })}
            onOpenResource={(kind, id) => go({ kind, id, actor: '' })}
          />
        ) : null
      }
    />
  );
}

type Actor = NonNullable<ReturnType<typeof useDirectoryShape>>['actors'][number];

function PeopleCard({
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

  const row = (a: Actor) => {
    const inner = (
      <>
        <Avatar decorative kind={a.kind === 'agent' ? 'agent' : 'person'} name={a.name} hue={a.hue} size={22} />
        <span className="perm-row-main">
          <span className="perm-row-name">{a.name}</span>
          <span className="perm-row-sub">{a.team || (a.kind === 'agent' ? a.slug : undefined) || a.id}</span>
        </span>
      </>
    );
    return canInspect(a.id) ? (
      <button key={a.id} type="button" className={selected === a.id ? 'perm-row is-selected' : 'perm-row'} onClick={() => onSelect(a.id)}>
        {inner}
        <Pill>Inspect</Pill>
      </button>
    ) : (
      <div key={a.id} className="perm-row is-static">
        {inner}
      </div>
    );
  };

  return (
    <Section
      name="People & agents"
      count={actors.length}
      actions={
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
      }
    >
      <div className="perm-card">
        {!me.isError && me.data && (
          <div className="perm-card-top">
            <button type="button" className="perm-chip" onClick={() => onSelect('me')}>
              {`Signed in as ${me.data.subject.name} (${me.data.subject.role})`}
            </button>
          </div>
        )}
        {me.isError && !isNotFound(me.error) && (
          <div role="alert" className="perm-card-top perm-alert">
            <p className="perm-note">{errorText(me.error, "Couldn't load your access summary")}</p>
            <Button variant="quiet" onClick={() => void me.refetch()}>
              Retry
            </Button>
          </div>
        )}
        {scope !== 'agents' && (
          <div className="perm-group" role="group" aria-label={`People (${people.length})`}>
            <h3 className="perm-group-head">{`People (${people.length})`}</h3>
            {people.length ? people.map(row) : <p className="perm-card-none">No matching people</p>}
          </div>
        )}
        {scope !== 'people' && (
          <div className="perm-group" role="group" aria-label={`Agents (${agents.length})`}>
            <h3 className="perm-group-head">{`Agents (${agents.length})`}</h3>
            {agents.length ? agents.map(row) : <p className="perm-card-none">No matching agents</p>}
          </div>
        )}
      </div>
    </Section>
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
              {data.chain_browser_only && <Pill flag>Org chart (direct access)</Pill>}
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
                      {explainData.chain_browser_only ? 'Org chart (direct access)' : explainData.source}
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
                      {b.chain_browser_only && <Pill flag>Org chart (direct access)</Pill>}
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

function ResourceCards({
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
  const pick = (k: PermissionResourceKind, v: string) => {
    setDraftKind(k);
    setDraftId(v);
    onInspect(k, v);
  };

  return (
    <div className="perm-col">
      <Section name="Inspect a resource">
        <div className="perm-card">
          <form
            className="perm-card-body perm-form"
            onSubmit={(e) => {
              e.preventDefault();
              if (draftId.trim()) onInspect(draftKind, draftId.trim());
            }}
          >
            <div className="perm-kind">
              <Select label="Kind" options={RESOURCE_KINDS} value={draftKind} onValueChange={(v) => setDraftKind(v as PermissionResourceKind)} />
            </div>
            <div className="perm-field">
              <Field
                label="Resource id"
                value={draftId}
                onValueChange={setDraftId}
                placeholder="agent slug, tool id, page id, group id, or owner/repo"
                autoComplete="off"
              />
            </div>
            <Button variant="primary" type="submit" disabled={!draftId.trim()}>
              Inspect
            </Button>
          </form>
          {(quickAgents.length > 0 || quickGroups.length > 0) && (
            <div className="perm-card-foot perm-chips" role="group" aria-label="Quick picks">
              {quickAgents.map((a) => (
                <button key={a.id} type="button" className="perm-chip" onClick={() => pick('bot', a.slug || a.id.replace(/^bot:/, ''))}>
                  {a.name}
                </button>
              ))}
              {quickGroups.map((g) => (
                <button key={g.id} type="button" className="perm-chip" onClick={() => pick('group', g.id)}>
                  {g.name}
                </button>
              ))}
            </div>
          )}
        </div>
      </Section>

      {id && (
        <Section name={data ? data.title : `${kind} ${id}`} count={data?.entries.length}>
          <div className="perm-card">
            {q.isPending && <p className="perm-card-none">Loading resource access...</p>}
            {q.isError &&
              (isNotFound(q.error) ? (
                <Empty title="Resource not found or not readable" />
              ) : (
                <div role="alert" className="perm-card-top perm-alert">
                  <p className="perm-note">{errorText(q.error, "Couldn't load resource access")}</p>
                  <Button variant="quiet" onClick={() => void q.refetch()}>
                    Retry
                  </Button>
                </div>
              ))}
            {data && (
              <>
                <div className="perm-card-top perm-pills">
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
                    <div key={e.actor} className="perm-line">
                      <span className="perm-row-name">{e.name}</span>
                      <span className="perm-pills">
                        <Pill>{levelsText(e)}</Pill>
                        <Pill flag={e.chain_browser_only}>{e.chain_browser_only ? 'Org chart (direct access)' : e.source}</Pill>
                      </span>
                    </div>
                  ))
                ) : (
                  <p className="perm-card-none">No visible actors have access</p>
                )}
              </>
            )}
          </div>
        </Section>
      )}
    </div>
  );
}

function RequestsView() {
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
        <div className="perm-card">
          {reqs.isPending ? (
            <p className="perm-card-none">Loading access requests...</p>
          ) : reqs.isError ? (
            <div role="alert" className="perm-card-top perm-alert">
              <p className="perm-note">{errorText(reqs.error, "Couldn't load access requests")}</p>
              <Button variant="quiet" onClick={() => void reqs.refetch()}>
                Retry
              </Button>
            </div>
          ) : reqs.data?.requests.length ? (
            reqs.data.requests.map((r) => (
              <div key={r.id} className="perm-line perm-req-row">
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
            <p className="perm-card-none">No access requests</p>
          )}
        </div>
      </Section>

      <Section name="Access log" count={audit.isError ? undefined : permAuditRows.length}>
        <div className="perm-card">
          {audit.isPending ? (
            <p className="perm-card-none">Loading the log...</p>
          ) : audit.isError ? (
            <div role="alert" className="perm-card-top perm-alert">
              <p className="perm-note">{errorText(audit.error, "Couldn't load the log")}</p>
              <Button variant="quiet" onClick={() => void audit.refetch()}>
                Retry
              </Button>
            </div>
          ) : permAuditRows.length ? (
            permAuditRows.map((row) => (
              <div key={row.id} className="perm-line">
                <div className="perm-row-main">
                  <span className="perm-row-name">{row.object}</span>
                  <span className="perm-row-sub">{row.via ? `${row.actor} via ${row.via}` : row.actor}</span>
                </div>
                <Ago at={row.created_at} className="row-age" />
              </div>
            ))
          ) : (
            <p className="perm-card-none">No access changes yet</p>
          )}
        </div>
      </Section>
    </>
  );
}
