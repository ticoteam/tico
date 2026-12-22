import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useNavigate } from '@tanstack/react-router';
import { useMemo, useState, type ReactNode } from 'react';
import { useDirectory, useDirectoryShape, type Actor, type Directory } from '@/data';
import { Ago } from '@/kit/Ago';
import { Avatar } from '@/kit/Avatar';
import { Button } from '@/kit/Button';
import { Dialog } from '@/kit/Dialog';
import { FileLink } from '@/conversation/FileLink';
import { pointerOf } from '@/conversation/links';
import { Empty } from '@/kit/Empty';
import { Link } from '@/kit/Link';
import { SettledSearch } from '@/kit/Field';
import { Pill } from '@/kit/Pill';
import { Segmented } from '@/kit/Segmented';
import { SkeletonRows } from '@/kit/Skeleton';
import { toast } from '@/kit/Toast';
import { LimitsBody, type LimitsSearch } from '@/features/limits/exports';
import { List, Section } from '@/pagekinds';
import {
  decidePermissionRequest,
  permissionsAuditQuery,
  permissionsKeys,
  permissionsMeQuery,
  permissionsRequestsQuery,
  permissionsResourceQuery,
  permissionsSubjectQuery,
  type PermissionResourceKind,
  type PermissionsSubjectView,
} from './queries';
import { errorText, isNotFound } from './errors';
import { viewOf, type PermissionsSearch, type PermissionsTab } from './routing';
import { askedWords, changeWords, kindWords, levelWords, roleWords, sourceWords, stateWords } from './words';
import './permissions.css';

const PERMISSION_AUDIT_RE = /(:access$|^access\.|^rule|^group:|^bot:|^human:|^tool:|^credential:|^repo:|^page:)/;

/** A resource's own page: a file or page opens over this one, anything else (`/library/tools?tool=…`) by its whole
    address, search included. */
function DeepLink({ href, ...rest }: { href: string; className?: string; children: ReactNode }) {
  const p = pointerOf(href, location.origin);
  return p?.kind === 'file' ? <FileLink {...rest} file={p.file} version={p.version} /> : <Link {...rest} href={href} />;
}

const VIEW_LEDE: Record<PermissionsTab, string> = {
  access: 'Who can see, use and manage each teammate, agent and tool.',
  caps: 'How much and how often: spending, pace, the safety net and what is stopped right now.',
  requests: 'Access people and agents asked for, and what changed.',
};

const wholeDirectory = (d: Directory) => d;

/** A person's or agent's name, or a team's, by the id the server gives ("human:ana", "bot:scout", "group:legal"). */
function useNameOf(): (ref: string) => string | undefined {
  const dir = useDirectory(wholeDirectory);
  return (ref: string) => {
    if (!dir) return undefined;
    if (ref.startsWith('group:')) return dir.teams?.find((t) => t.id === ref.slice('group:'.length))?.name;
    return dir.byId[ref]?.name;
  };
}

/** Who did something, by name: "a person" or "an agent" when the directory does not hold them, never their id. */
function whoWords(ref: string, nameOf: (ref: string) => string | undefined): string {
  const known = nameOf(ref);
  if (known) return known;
  if (ref.startsWith('human:')) return 'a person';
  if (ref.startsWith('bot:')) return 'an agent';
  return /^(tico|system|auto)/i.test(ref) ? 'Tico' : ref.replace(/[_-]/g, ' ');
}

/** The words under a name: their title and team, else what they are. Never an internal id. */
const aboutWords = (a: Pick<Actor, 'kind' | 'title' | 'team'>) =>
  [...new Set([a.title, a.team])].filter(Boolean).join(', ') || (a.kind === 'agent' ? 'Agent' : 'Person');

export function PermissionsPage({ search }: { search: PermissionsSearch }) {
  const navigate = useNavigate();
  const view = viewOf(search);
  const requests = useQuery(permissionsRequestsQuery);
  const open = requests.isError ? 0 : (requests.data?.open_count ?? 0);
  const q = search.q ? { q: search.q } : {};

  const filter = (next: string) =>
    void navigate({
      to: '/permissions',
      search: {
        tab: 'access' as const,
        ...(search.actor ? { actor: search.actor } : {}),
        ...(search.kind ? { kind: search.kind } : {}),
        ...(search.id ? { id: search.id } : {}),
        ...(next ? { q: next } : {}),
      },
      replace: true,
    });
  // Opening a pop-up is its own history step, so Back closes it; closing replaces that step.
  const openAccess = (next: { actor?: string; kind?: PermissionResourceKind; id?: string }) =>
    void navigate({ to: '/permissions', search: { tab: 'access' as const, ...q, ...next } });
  const closeAccess = () => void navigate({ to: '/permissions', search: { tab: 'access' as const, ...q }, replace: true });
  const show = (next: PermissionsTab) => void navigate({ to: '/permissions', search: { tab: next } });
  const caps = (next: LimitsSearch) => void navigate({ to: '/permissions', search: { tab: 'caps' as const, ...next } });

  const views = [
    { value: 'access' as const, label: 'Access' },
    { value: 'caps' as const, label: 'Budgets' },
    { value: 'requests' as const, label: open ? `Requests (${open})` : 'Requests' },
  ];

  const dialogOpen = view === 'access' && Boolean(search.actor || (search.kind && search.id));

  return (
    <List
      className="perm"
      title="Access & Budgets"
      path="/permissions"
      after={<Segmented label="View" className="perm-views" options={views} value={view} onValueChange={show} />}
      search={
        view === 'access' ? (
          <SettledSearch label="Search people and agents" placeholder="Search" value={search.q ?? ''} onSettle={filter} />
        ) : undefined
      }
      actions={
        view === 'access' ? (
          <Button data-phone onClick={() => openAccess({ actor: 'me' })}>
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
              <PeopleCard query={search.q ?? ''} onSelect={(actor) => openAccess({ actor })} />
            </div>
          ) : view === 'caps' ? (
            <LimitsBody search={{ scope: search.scope, action: search.action, period: search.period, edit: search.edit }} onSearch={caps} />
          ) : (
            <div className="perm-stack">
              <RequestsView />
            </div>
          )}
          {dialogOpen && (
            <AccessDialog
              actor={search.actor}
              kind={search.kind}
              id={search.id}
              onOpenActor={(actor) => openAccess({ actor })}
              onOpenResource={(kind, id) => openAccess({ ...(search.actor ? { actor: search.actor } : {}), kind, id })}
              onBack={search.actor ? () => openAccess({ actor: search.actor }) : undefined}
              onClose={closeAccess}
            />
          )}
        </>
      }
    />
  );
}

function PeopleCard({ query, onSelect }: { query: string; onSelect: (actor: string) => void }) {
  const me = useQuery(permissionsMeQuery);
  const shape = useDirectoryShape();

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

  const canInspect = (actorId: string) => inspectable === null || inspectable === 'all' || inspectable.has(actorId);

  const actors = useMemo(() => {
    const list = shape?.actors ?? [];
    const q = query.trim().toLowerCase();
    if (!q) return list;
    return list.filter((a) => [a.name, a.team, a.title].some((v) => (v ?? '').toLowerCase().includes(q)));
  }, [shape, query]);

  const people = actors.filter((a) => a.kind === 'person');
  const agents = actors.filter((a) => a.kind === 'agent');

  const row = (a: Actor) => {
    const inner = (
      <>
        <Avatar decorative kind={a.kind === 'agent' ? 'agent' : 'person'} name={a.name} hue={a.hue} size={28} />
        <span className="perm-row-main">
          <span className="perm-row-name">{a.name}</span>
          <span className="perm-row-sub">{aboutWords(a)}</span>
        </span>
      </>
    );
    return canInspect(a.id) ? (
      <button key={a.id} type="button" className="perm-row" onClick={() => onSelect(a.id)}>
        {inner}
        <span className="perm-row-go" aria-hidden="true">
          ›
        </span>
      </button>
    ) : (
      <div key={a.id} className="perm-row is-static">
        {inner}
      </div>
    );
  };

  const group = (name: string, list: Actor[], none: string) => (
    <div className="perm-group" role="group" aria-label={name}>
      <h3 className="perm-group-head">
        {name} <span className="perm-group-count">{list.length}</span>
      </h3>
      {list.length ? list.map(row) : <p className="perm-card-none">{none}</p>}
    </div>
  );

  return (
    <Section name="People & agents" count={shape && actors.length}>
      <div className="perm-card">
        {me.isError && !isNotFound(me.error) && (
          <div role="alert" className="perm-card-top perm-alert">
            <p className="perm-note">{errorText(me.error, "Couldn't load your access summary")}</p>
            <Button variant="quiet" onClick={() => void me.refetch()}>
              Retry
            </Button>
          </div>
        )}
        {shape ? (
          <>
            {group('People', people, 'No matching people')}
            {group('Agents', agents, 'No matching agents')}
          </>
        ) : (
          <SkeletonRows label="Loading people and agents" />
        )}
      </div>
    </Section>
  );
}

/** One row of a person's access, or of who can use a thing: its name, the highest level and where it comes from. */
function AccessRow({ name, level, source, onOpen }: { name: string; level: string; source?: string; onOpen?: () => void }) {
  return (
    <div className="perm-acc">
      {onOpen ? (
        <button type="button" className="perm-acc-name is-link" onClick={onOpen}>
          {name}
        </button>
      ) : (
        <span className="perm-acc-name">{name}</span>
      )}
      <span className="perm-acc-level">{level}</span>
      {source ? <span className="perm-acc-src">{source}</span> : <span />}
    </div>
  );
}

function AccessBlock({ name, children }: { name: string; children: ReactNode[] }) {
  if (!children.length) return null;
  return (
    <div className="perm-block" role="group" aria-label={name}>
      <h3 className="perm-block-head">{name}</h3>
      <div className="perm-acc-list">{children}</div>
    </div>
  );
}

/**
 * The access pop-up: a person's or agent's access (`?actor=`), or who can use one thing (`?kind=&id=`). A thing named
 * in someone's access opens in the same pop-up, with Back to them.
 */
function AccessDialog({
  actor,
  kind,
  id,
  onOpenActor,
  onOpenResource,
  onBack,
  onClose,
}: {
  actor?: string;
  kind?: PermissionResourceKind;
  id?: string;
  onOpenActor: (actor: string) => void;
  onOpenResource: (kind: PermissionResourceKind, id: string) => void;
  onBack?: () => void;
  onClose: () => void;
}) {
  const resource = kind && id ? { kind, id } : null;
  const [picked, setPicked] = useState<{ key: string; name: string } | null>(null);
  const open = (k: PermissionResourceKind, rid: string, name: string) => {
    setPicked({ key: `${k}:${rid}`, name });
    onOpenResource(k, rid);
  };
  const subject = useQuery({ ...permissionsSubjectQuery(actor ?? 'me'), enabled: Boolean(actor) && !resource });
  const res = useQuery({ ...permissionsResourceQuery(kind ?? 'bot', id ?? ''), enabled: Boolean(resource) });
  // Never draw cached data when a refetch failed or answered 404 (access taken away).
  const data = subject.isError ? undefined : subject.data;
  const resData = res.isError ? undefined : res.data;
  const shape = useDirectoryShape();
  const face = data?.subject.actor ? shape?.actors.find((a) => a.id === data.subject.actor) : undefined;
  const nameOf = useNameOf();

  let title: string;
  let lead: ReactNode = null;
  let description: ReactNode = undefined;
  let body: ReactNode;

  if (resource) {
    const name = resData?.title ?? (picked?.key === `${resource.kind}:${resource.id}` ? picked.name : undefined);
    title = name ? `Who can use ${name}` : 'Who can use this';
    description = resData?.summary;
    body = res.isPending ? (
      <p className="perm-note">Loading who can use it...</p>
    ) : res.isError ? (
      isNotFound(res.error) ? (
        <Empty title="Not found, or not yours to see" />
      ) : (
        <div role="alert" className="perm-result">
          <p className="perm-note">{errorText(res.error, "Couldn't load who can use it")}</p>
          <Button variant="quiet" onClick={() => void res.refetch()}>
            Retry
          </Button>
        </div>
      )
    ) : resData ? (
      <div className="perm-panel">
        {resData.entries.length ? (
          <AccessBlock name="People and agents">
            {resData.entries.map((e) => (
              <AccessRow key={e.actor} name={e.name} level={levelWords(e)} source={sourceWords(e.source)} />
            ))}
          </AccessBlock>
        ) : (
          <p className="perm-note">Nobody you can see has access.</p>
        )}
        {resData.truncated && <p className="perm-note">Showing the first 200.</p>}
        {resData.deep_link && (
          <DeepLink className="perm-link" href={resData.deep_link}>
            {`Open ${resData.title}`}
          </DeepLink>
        )}
      </div>
    ) : null;
  } else {
    title = data ? `${data.subject.name}'s access` : 'Access';
    if (data) {
      const team = face?.team ?? (data.subject.group ? nameOf(`group:${data.subject.group}`) : undefined);
      description = [...new Set([roleWords(data.subject.kind === 'bot' ? 'agent' : data.subject.role), face?.title, team])].filter(Boolean).join(', ');
      lead = (
        <div className="perm-dialog-face">
          <Avatar decorative kind={data.subject.kind === 'bot' ? 'agent' : 'person'} name={data.subject.name} hue={face?.hue} size={36} />
        </div>
      );
    }
    body = subject.isPending ? (
      <p className="perm-note">Loading access...</p>
    ) : subject.isError ? (
      isNotFound(subject.error) ? (
        <Empty title="Access details unavailable" />
      ) : (
        <div role="alert" className="perm-result">
          <p className="perm-note">{errorText(subject.error, "Couldn't load access details")}</p>
          <Button variant="quiet" onClick={() => void subject.refetch()}>
            Retry
          </Button>
        </div>
      )
    ) : data ? (
      <SubjectAccess data={data} nameOf={nameOf} onOpen={open} onOpenActor={onOpenActor} />
    ) : null;
  }

  return (
    <Dialog
      open
      onOpenChange={(o) => !o && onClose()}
      className="perm-dialog"
      lead={lead}
      title={title}
      description={description || undefined}
      actions={
        <>
          {resource && onBack && (
            <Button variant="quiet" onClick={onBack}>
              ← Back
            </Button>
          )}
          <Button variant="primary" onClick={onClose}>
            Done
          </Button>
        </>
      }
    >
      {body}
    </Dialog>
  );
}

function SubjectAccess({
  data,
  nameOf,
  onOpen,
  onOpenActor,
}: {
  data: PermissionsSubjectView;
  nameOf: (ref: string) => string | undefined;
  onOpen: (kind: PermissionResourceKind, id: string, name: string) => void;
  onOpenActor: (actor: string) => void;
}) {
  const blocks = [
    <AccessBlock key="manages" name="Manages">
      {data.manages.map((m) => (
        <AccessRow
          key={m.actor}
          name={m.name}
          level={roleWords(m.kind === 'bot' ? 'agent' : m.role)}
          source={m.group ? nameOf(`group:${m.group}`) : undefined}
          onOpen={() => onOpenActor(m.actor)}
        />
      ))}
    </AccessBlock>,
    <AccessBlock key="teams" name="Teams">
      {data.groups.map((g) => (
        <AccessRow key={g.id} name={g.name} level={levelWords(g)} source={g.member ? 'a member' : undefined} onOpen={() => onOpen('group', g.id, g.name)} />
      ))}
    </AccessBlock>,
    <AccessBlock key="agents" name="Agents">
      {data.bots.map((b) => (
        <AccessRow key={b.bot} name={b.name} level={levelWords(b)} source={sourceWords(b.source)} onOpen={() => onOpen('bot', b.bot, b.name)} />
      ))}
    </AccessBlock>,
    <AccessBlock key="tools" name="Tools">
      {data.tools.map((t) => (
        <AccessRow
          key={t.id}
          name={t.name}
          level={levelWords(t.can_manage ? 'manage' : t.level)}
          source={sourceWords(t.source)}
          onOpen={() => onOpen('tool', t.id, t.name)}
        />
      ))}
    </AccessBlock>,
    <AccessBlock key="keys" name="Keys & logins">
      {data.credentials.map((c) => (
        <AccessRow key={c.id} name={c.name} level={levelWords(c.level)} source={sourceWords(c.source)} onOpen={() => onOpen('credential', c.id, c.name)} />
      ))}
    </AccessBlock>,
    <AccessBlock key="repos" name="Repositories">
      {data.repos.map((r) => (
        <AccessRow
          key={r.full_name}
          name={r.full_name}
          level={levelWords(r.access)}
          source={sourceWords(r.source)}
          onOpen={() => onOpen('repo', r.full_name, r.full_name)}
        />
      ))}
    </AccessBlock>,
    <AccessBlock key="pages" name="Pages">
      {data.pages.map((p) => (
        <AccessRow
          key={p.id}
          name={p.title}
          level={levelWords({ read: p.can_read, write: p.can_write, manage: p.can_manage })}
          source={sourceWords(p.source)}
          onOpen={() => onOpen('page', p.id, p.title)}
        />
      ))}
    </AccessBlock>,
    <AccessBlock key="mailboxes" name="Mailboxes">
      {data.mailboxes.map((m) => (
        <AccessRow key={m.id} name={m.address} level={levelWords(m.level)} source={sourceWords(m.source)} />
      ))}
    </AccessBlock>,
    <AccessBlock key="calendars" name="Calendars">
      {data.calendars.map((c) => (
        <AccessRow key={c.id} name={c.name} level={levelWords(c.level)} source={sourceWords(c.source)} />
      ))}
    </AccessBlock>,
  ];
  const any =
    data.manages.length +
    data.groups.length +
    data.bots.length +
    data.tools.length +
    data.credentials.length +
    data.repos.length +
    data.pages.length +
    data.mailboxes.length +
    data.calendars.length;
  return <div className="perm-panel">{any ? blocks : <p className="perm-note">No access to anything yet.</p>}</div>;
}

function RequestsView() {
  const qc = useQueryClient();
  const reqs = useQuery(permissionsRequestsQuery);
  const audit = useQuery(permissionsAuditQuery);
  const nameOf = useNameOf();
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
            <SkeletonRows rows={2} label="Loading access requests" />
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
                  <span className="perm-row-name is-wrap">{`${r.subject_name} asked for ${askedWords(r.level)} access to ${r.resource_name}`}</span>
                  <span className="perm-row-sub is-wrap">{r.reason || `Asked for ${kindWords(r.resource_type)}`}</span>
                </div>
                <div className="perm-req-actions">
                  <Pill flag={r.state === 'open'}>{stateWords(r.state)}</Pill>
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

      <Section name="What changed" count={audit.isError ? undefined : permAuditRows.length} defaultOpen={false}>
        <div className="perm-card">
          {audit.isPending ? (
            <p className="perm-card-none">Loading what changed...</p>
          ) : audit.isError ? (
            <div role="alert" className="perm-card-top perm-alert">
              <p className="perm-note">{errorText(audit.error, "Couldn't load what changed")}</p>
              <Button variant="quiet" onClick={() => void audit.refetch()}>
                Retry
              </Button>
            </div>
          ) : permAuditRows.length ? (
            permAuditRows.map((row) => {
              const by = whoWords(row.actor, nameOf);
              const via = row.via ? whoWords(row.via, nameOf) : '';
              return (
                <div key={row.id} className="perm-line">
                  <div className="perm-row-main">
                    <span className="perm-row-name">{changeWords(row.object, nameOf)}</span>
                    <span className="perm-row-sub">{via ? `by ${by}, through ${via}` : `by ${by}`}</span>
                  </div>
                  <Ago at={row.created_at} className="row-age" />
                </div>
              );
            })
          ) : (
            <p className="perm-card-none">No access changes yet</p>
          )}
        </div>
      </Section>
    </>
  );
}
