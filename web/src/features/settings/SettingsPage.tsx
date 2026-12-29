import { useQueries, useQuery, type UseQueryOptions } from '@tanstack/react-query';
import { Link, useNavigate } from '@tanstack/react-router';
import { Suspense, useEffect, useRef, useState, type KeyboardEvent, type ReactNode } from 'react';
import { configQuery, meQuery, selfHosted } from '@/data';
import { ModulesSettings } from '@/features/modules/exports';
import { IssueSyncSettings } from '@/features/sync/exports';
import { AddAgentButton } from '@/features/team/exports';
import { agentsQuery, computersQuery, machineLabel } from '@/features/team/routing';
import { Empty } from '@/kit/Empty';
import { Search } from '@/kit/Field';
import { Link as To } from '@/kit/Link';
import { Segmented } from '@/kit/Segmented';
import { isComposing } from '@/lib/keyboard';
import { Section, Settings, SkRows, StateBody } from '@/pagekinds';
import { readPref, writePref } from '@/prefs';
import { Billing, Changelog, CheckNow, Health } from './Records';
import { History, type HistoryWho } from './HistoryViews';
import { Account, General, People, Security } from './Basics';
import { AddPersonButton } from './People';
import { AddComputer, Agents, BILLING, Computers, Monitor, Providers, SocialSettings, firstTry, mainQuery, topReads } from './main';
import { findPlaces, type Place } from './find';
import { HeldPlace, NO_ACCESS, isForbidden, useAdmin, useAdminAccess } from './parts';
import { accessQuery, gatewayQuery, type MonitorSearch } from './queries';
import { companyLinkQuery } from './serverLink';
import { NAV, sectionName, type SectionId, type StatusView } from './sections';
import './settings.css';

/* Settings (kind: Settings). The section list on the left, the open section on the right; every control saves as it
   changes. The address holds the section, an opened row (?open=), Status's sub-view (?view=), and History/Monitor filters. */

const STATUS_VIEWS = [
  { value: 'health', label: 'Health' },
  { value: 'monitor', label: 'Monitor' },
  { value: 'history', label: 'History' },
] as const;

const BODY: Record<SectionId, (p: { open?: string; who?: HistoryWho; monitor?: MonitorSearch; statusView: StatusView }) => ReactNode> = {
  general: () => <General />,
  people: ({ open }) => <People open={open} />,
  agents: ({ open }) => <Agents open={open} />,
  computers: ({ open }) => <Computers open={open} />,
  providers: ({ open }) => <Providers open={open} />,
  'issue-sync': ({ open }) => <IssueSyncSettings open={open} />,
  modules: () => <ModulesSettings />,
  social: () => <SocialSettings />,
  account: () => <Account />,
  security: () => <Security />,
  billing: () => <Billing />,
  status: ({ statusView, who, monitor }) =>
    statusView === 'monitor' ? <Monitor search={monitor ?? {}} /> : statusView === 'history' ? <History who={who} /> : <Health />,
  changelog: () => <Changelog />,
};

/** A section's one head button. */
const HEAD: Partial<Record<SectionId, ReactNode>> = {
  people: <AddPersonButton />,
  agents: <AddAgentButton />,
  computers: (
    <Suspense fallback={<HeldPlace>Add computer</HeldPlace>}>
      <AddComputer />
    </Suspense>
  ),
};

/** A company's own server lists Billing once it is linked to its Tico company or connected to Tico Gateway. Until that is
    known, as this device knew it last, so the rows under it do not move down. Only an owner or admin may read the link. */
function useBilling(): boolean {
  const { data: config } = useQuery(configQuery);
  const me = useQuery(meQuery);
  const own = selfHosted(config);
  const admin = useAdmin();
  const access = useQuery({ ...accessQuery, retry: false, enabled: own && !!me.data && me.data.role !== 'owner' });
  const link = useQuery({ ...companyLinkQuery, enabled: own && admin });
  const gateway = useQuery({ ...gatewayQuery, retry: false, enabled: own });
  const listed = !!config && (!own || !!link.data?.company || !!gateway.data?.connected);
  const answered = (r: { isSuccess: boolean; error: unknown }) => r.isSuccess || isForbidden(r.error);
  const known = listed || (own && answered(gateway) && (admin ? answered(link) : answered(access)));
  useEffect(() => {
    if (known && listed !== readPref<boolean | null>(BILLING, null)) writePref(BILLING, listed);
  }, [known, listed]);
  return known ? listed : readPref(BILLING, false);
}

function Nav({ current }: { current: SectionId }) {
  const billing = useBilling();
  return (
    <>
      {NAV.filter((n) => billing || n?.[0] !== 'billing').map((n, i) =>
        n ? (
          <Link
            key={n[0]}
            to="/settings/$section"
            params={{ section: n[0] }}
            className="row set-link"
            aria-current={n[0] === current ? 'page' : undefined}
          >
            <span className="row-title">{n[1]}</span>
          </Link>
        ) : (
          <div key={`gap-${i}`} className="set-gap" role="separator" />
        ),
      )}
      {/* The style guide (/settings/style-guide) stays as a page reached by its address; it has no row here. */}
    </>
  );
}

/** `?open=setting:…`: one setting of the section, by its line's `target`. */
const PART = /^setting:[\w-]+$/;

/** Land on the setting the address names once it is drawn (a section reads its own data, so it may come later): scrolled
    to, lit for a moment, its first control focused. The address then lets go of it. After a few seconds it gives up:
    this reader may not be shown it. */
function useLanding(part: string | undefined, ready: boolean) {
  const navigate = useNavigate();
  useEffect(() => {
    if (!part || !ready) return;
    const done = () => {
      watch.disconnect();
      clearTimeout(stop);
      void navigate({ to: '.', search: (prev) => ({ ...prev, open: undefined }), replace: true, resetScroll: false });
    };
    const land = () => {
      const el = document.querySelector<HTMLElement>(`[data-target="${part}"]`);
      if (!el) return;
      el.scrollIntoView?.({ block: 'start' });
      const control = el.querySelector<HTMLElement>('input, select, textarea, button, [role="switch"], a[href]');
      (control ?? el).focus({ preventScroll: true });
      el.classList.add('is-lit');
      setTimeout(() => el.classList.remove('is-lit'), 2400);
      done();
    };
    const watch = new MutationObserver(land);
    watch.observe(document.body, { childList: true, subtree: true });
    const stop = setTimeout(done, 4000);
    land();
    return () => {
      watch.disconnect();
      clearTimeout(stop);
    };
  }, [part, ready, navigate]);
}

function useSettingPlaces(q: string, admin: boolean, billing: boolean) {
  const matches = findPlaces(q, admin, billing);
  const wants = (kind: Place['forEach']) => matches.some((h) => h.forEach === kind);
  const people = useQuery({ ...accessQuery, enabled: wants('person') });
  const agents = useQuery({ ...agentsQuery, enabled: wants('agent') });
  const computers = useQuery({ ...computersQuery, enabled: wants('computer') });
  const reads = { person: people, agent: agents, computer: computers };
  const names = { person: 'people', agent: 'agents', computer: 'computers' };
  const needed = (['person', 'agent', 'computer'] as const).filter(wants);
  const failures = needed.filter((kind) => reads[kind].isError).map((kind) => names[kind]);
  const loading = needed.some((kind) => reads[kind].isPending);
  const targets = {
    person: (people.data?.people ?? []).filter((p) => p.role === 'member' && !p.left).map((p) => ({ id: p.id, name: p.name })),
    agent: (agents.data ?? []).filter((a) => a.my_access?.read !== false && !a.agent).map((a) => ({ id: a.slug, name: a.display_name ?? a.slug })),
    computer: (computers.data ?? []).map((c) => ({ id: c.id, name: machineLabel(c.label || c.id) })),
  };
  const hits = matches.flatMap((hit) => {
    const kind = hit.forEach;
    if (!kind) return [hit];
    if (!reads[kind].isSuccess) return [];
    return targets[kind].map(({ id, name }) => ({
      name: `${hit.name} · ${name}`,
      to: kind === 'computer' ? `${hit.to}?open=computer:${encodeURIComponent(id)}` : `/team/${encodeURIComponent(id)}?tab=settings`,
    }));
  });
  return { hits, failures, loading };
}

const resultKey = (hit: Place) => `${hit.to}:${hit.name}`;

function Results({ hits, at, onPick }: { hits: Place[]; at: number; onPick: () => void }) {
  return (
    <Section name="Results" count={hits.length}>
      {hits.map((h, i) => (
        <To
          key={resultKey(h)}
          href={h.to}
          className={i === at ? 'row set-link is-selected' : 'row set-link'}
          aria-current={i === at ? 'true' : undefined}
          data-hit={i}
          onClick={onPick}
        >
          <span className="row-title">{h.name}</span>
        </To>
      ))}
    </Section>
  );
}

/** `list`: the plain /settings address. A phone shows the section list there; a wide screen shows the first section. */
export function SettingsPage({
  section,
  open,
  who,
  monitor,
  statusView = 'health',
  list = false,
}: {
  section: SectionId;
  open?: string;
  who?: HistoryWho;
  monitor?: MonitorSearch;
  statusView?: StatusView;
  list?: boolean;
}) {
  const navigate = useNavigate();
  // Settings keeps its header, search and section list mounted across switches: only the open section's body waits
  // on its main read (or shows its no-access / fault state) when not already cached.
  const main = useQuery(mainQuery(section, statusView) as UseQueryOptions<unknown, Error, unknown, readonly unknown[]>);
  const forbidden = isForbidden(main.error);
  const failed = !forbidden && main.data === undefined && main.isError;
  const waiting = useQueries({
    queries: topReads(section, statusView) as UseQueryOptions<unknown, Error, unknown, readonly unknown[]>[],
    combine: (reads) => reads.some(firstTry),
  });
  const loading = !forbidden && !failed && ((main.data === undefined && main.isPending) || waiting);
  const Body = BODY[section];
  const addAction = HEAD[section];
  const headAction = addAction ?? (section === 'status' && statusView === 'health' ? <CheckNow /> : undefined);
  const switchStatus = (next: StatusView) =>
    void navigate({
      to: '/settings/$section',
      params: { section: 'status' },
      search: (prev: Record<string, unknown>) => ({
        ...prev,
        view: next === 'health' ? undefined : next,
        open: undefined,
      }),
      replace: true,
    });
  const statusBar = section === 'status' && (
    <div className="set-status-bar">
      <Segmented label="Status view" options={STATUS_VIEWS} value={statusView} onValueChange={switchStatus} />
    </div>
  );
  const bodyKey = section === 'status' ? `status:${statusView}` : section;
  const part = open && PART.test(open) ? open : undefined;
  const [q, setQ] = useState('');
  const [selected, setSelected] = useState<string>();
  const clear = () => {
    setQ('');
    setSelected(undefined);
  };
  const [landed, setLanded] = useState(part);
  if (landed !== part) {
    setLanded(part);
    if (part) clear();
  }
  const searching = !!q.trim();
  const admin = useAdminAccess();
  const billing = useBilling();
  const { hits, failures, loading: finding } = useSettingPlaces(q, admin === true, billing);
  const at = hits.findIndex((hit) => resultKey(hit) === selected);
  // The result the arrow keys are on; Enter opens it (the first when none is).
  const results = useRef<HTMLDivElement>(null);
  const keys = (e: KeyboardEvent) => {
    if (!searching || hits.length === 0 || isComposing(e)) return;
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      e.preventDefault();
      const step = e.key === 'ArrowDown' ? 1 : -1;
      const next = at < 0 ? (step > 0 ? 0 : hits.length - 1) : (at + step + hits.length) % hits.length;
      setSelected(resultKey(hits[next]!));
    } else if (e.key === 'Enter') {
      e.preventDefault();
      if (at >= 0 || !selected) results.current?.querySelector<HTMLElement>(`[data-hit="${Math.max(0, at)}"]`)?.click();
    }
  };
  useLanding(part, !searching && !loading);
  return (
    <Settings
      title="Settings"
      path={`/settings/${section}`}
      className="set-page"
      open={!list || searching}
      nav={<Nav current={section} />}
      actions={
        !searching && !forbidden && !failed && headAction && (
          // The phone layout looks at the wrapper. While loading, the hidden button still holds its space.
          <span className={loading ? 'set-act is-waiting' : 'set-act'} data-phone={addAction ? true : undefined} inert={loading}>
            <Suspense fallback={null}>{headAction}</Suspense>
          </span>
        )
      }
      search={
        <div onKeyDown={keys}>
          <Search
            label="Search settings"
            placeholder="Search settings"
            value={q}
            onValueChange={(v) => {
              setQ(v);
              setSelected(undefined);
            }}
          />
        </div>
      }
      body={
        searching ? (
          // until it is known whether this reader is an admin, nothing found may still be found
          <div ref={results}>
            {hits.length > 0 && <Results hits={hits} at={at} onPick={clear} />}
            {failures.length > 0 && <p role="status">Couldn’t load {failures.join(', ')} for Settings search.</p>}
            {finding && <p role="status">Finding matching settings…</p>}
            {hits.length === 0 && failures.length === 0 && !finding && admin !== undefined && (
              <Empty icon="search" title="No settings found" />
            )}
          </div>
        ) : (
          <>
            {statusBar}
            {forbidden ? (
              // The kind's own no-access body, inside the section: the section list stays beside it.
              <StateBody key={bodyKey} state="no-access" title={sectionName(section)} noAccess={NO_ACCESS} skeleton={null}>
                {null}
              </StateBody>
            ) : failed ? (
              <StateBody key={bodyKey} state="fault" title={sectionName(section)} reads={[main]} skeleton={null}>
                {null}
              </StateBody>
            ) : loading ? (
              <StateBody key={bodyKey} state="loading" title={sectionName(section)} skeleton={<SkRows rows={6} />}>
                {null}
              </StateBody>
            ) : (
              <Suspense
                fallback={
                  <StateBody key={bodyKey} state="loading" title={sectionName(section)} skeleton={<SkRows rows={6} />}>
                    {null}
                  </StateBody>
                }
              >
                <Body open={part ? undefined : open} who={who} monitor={monitor} statusView={statusView} />
              </Suspense>
            )}
          </>
        )
      }
    />
  );
}
