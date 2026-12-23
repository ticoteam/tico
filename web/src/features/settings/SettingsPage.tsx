import { useQueries, useQuery, type UseQueryOptions } from '@tanstack/react-query';
import { Link, useNavigate } from '@tanstack/react-router';
import { Suspense, useEffect, useRef, useState, type KeyboardEvent, type ReactNode } from 'react';
import { configQuery, meQuery, selfHosted } from '@/data';
import { ModulesSettings } from '@/features/modules/exports';
import { IssueSyncSettings } from '@/features/sync/exports';
import { AddAgentButton } from '@/features/team/exports';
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
import { HeldPlace, NO_ACCESS, isForbidden, useAdmin } from './parts';
import { accessQuery, gatewayQuery, settingsCatalogQuery, type MonitorSearch, type SettingHit } from './queries';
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

// The catalog still names the old app's tabs: each one's place here, or none (Inboxes and Releases live elsewhere).
const TAB: Record<string, string> = {
  general: '/settings/general',
  people: '/settings/people',
  bots: '/settings/agents',
  devices: '/settings/computers',
  computers: '/settings/computers',
  models: '/settings/providers',
  providers: '/settings/providers',
  social: '/settings/social',
  subscriptions: '/settings/providers',
  security: '/settings/security',
  billing: '/settings/billing',
  history: '/settings/status?view=history',
  monitor: '/settings/status?view=monitor',
  health: '/settings/status',
  status: '/settings/status',
};

/* Old cards ('#/settings/<tab>/<card>') that have a place here: the section, and the part a hit lands on. */
const CARD: Record<string, [SectionId, string]> = {
  'set-screening-card': ['security', 'setting:screening'],
  'settings-sleep': ['computers', 'setting:sleep'],
  'settings-tokens': ['account', 'setting:tokens'],
  'settings-subs': ['providers', 'setting:subscriptions'],
  'settings-gateway-card': ['providers', 'setting:gateway'],
  'wh-gateway': ['providers', 'setting:gateway'],
  'settings-defaults': ['agents', 'setting:defaults'],
  'settings-company': ['general', 'setting:company'],
  'settings-team': ['general', 'setting:reports'],
  'settings-privacy': ['general', 'setting:privacy'],
  'set-repos': ['general', 'setting:repositories'],
  'tico-version': ['general', 'setting:version'],
};

const hashOf = (card = '') => card.slice(Math.max(0, card.indexOf('#')));
const cardOf = (card = '') => /^#\/settings\/[a-z-]+\/([a-z0-9-]+)/.exec(hashOf(card))?.[1] ?? '';

/** Where a hit opens in this app, from its old address ('#/settings/<tab>/<card>', '#/usage', '#/bot/<slug>/settings'). */
export function hitHref(card = ''): string | null {
  const hash = hashOf(card);
  const known = CARD[cardOf(card)];
  if (known) return `/settings/${known[0]}`;
  if (cardOf(card) === 'settings-limits' || hash === '#/limits' || hash.startsWith('#/limits?')) return '/limits';
  const tab = /^#\/settings\/([a-z-]+)/.exec(hash)?.[1];
  if (tab) return TAB[tab] ?? null;
  if (/^#\/usage\b/.test(hash)) return '/company/usage';
  const bot = /^#\/bot\/([^/]+)/.exec(hash)?.[1];
  return bot ? `/team/${bot}?tab=settings` : null;
}

/** The part of the section a hit lands on: scrolled to, and its first control focused. */
export const hitTarget = (card = ''): string | undefined => CARD[cardOf(card)]?.[1];

// The part to land on once the picked section has drawn it (a section reads its own data, so it may come later).
let landing: string | null = null;

/** Land on the picked part when it is drawn; give up after a few seconds (it may not be shown to this reader). */
function useLanding(section: SectionId, ready: boolean, open?: string) {
  const navigate = useNavigate();
  useEffect(() => {
    const card = open ? CARD[open] : undefined;
    if (card?.[0] === section) landing = card[1];
  }, [section, open]);
  useEffect(() => {
    const land = () => {
      if (!landing) return true;
      const el = document.querySelector<HTMLElement>(`[data-target="${landing}"]`);
      if (!el) return false;
      landing = null;
      el.scrollIntoView?.({ block: 'start' });
      const control = el.querySelector<HTMLElement>('input, select, textarea, button, [role="switch"], a[href]');
      (control ?? el).focus({ preventScroll: true });
      if (open === 'tico-version' && el.dataset.target === 'setting:version') {
        void navigate({ to: '.', search: (prev) => ({ ...prev, open: undefined }), replace: true, resetScroll: false });
      }
      return true;
    };
    if (!ready || land()) return;
    const watch = new MutationObserver(() => land() && watch.disconnect());
    watch.observe(document.body, { childList: true, subtree: true });
    const stop = setTimeout(() => {
      watch.disconnect();
      landing = null;
    }, 4000);
    return () => {
      watch.disconnect();
      clearTimeout(stop);
    };
  }, [section, ready, open, navigate]);
}

type Hit = SettingHit & { href: string };

function useHits(q: string): { hits: Hit[]; loaded: boolean } {
  const me = useQuery(meQuery);
  const owner = me.data?.role === 'owner';
  const access = useQuery({ ...accessQuery, retry: false, enabled: !!q && !owner });
  const found = useQuery({ ...settingsCatalogQuery(q), enabled: !!q });
  const admin = owner || access.data?.you === 'owner' || access.data?.you === 'admin';
  // A setting the reader may not change is not offered.
  const may = (h: SettingHit) => (h.who === 'owner' ? owner : h.who === 'admin' ? admin : true);
  const hits = (found.data ?? []).filter(may).flatMap((h) => {
    const href = hitHref(h.card);
    return href ? [{ ...h, href }] : [];
  });
  return { hits, loaded: !!found.data && (owner || !access.isPending) };
}

function Results({ hits, at, onPick }: { hits: Hit[]; at: number; onPick: (h: Hit) => void }) {
  if (hits.length === 0) return <Empty icon="search" title="No settings found" />;
  return (
    <Section name="Results" count={hits.length}>
      {hits.map((h, i) => (
        <To
          key={h.key}
          href={h.href}
          className={i === at ? 'row set-link is-selected' : 'row set-link'}
          aria-current={i === at ? 'true' : undefined}
          title={h.where}
          data-hit={i}
          onClick={() => onPick(h)}
        >
          <span className="row-title">{h.name}</span>
        </To>
      ))}
    </Section>
  );
}

/** A filter on the settings themselves: what is typed is asked for after a short pause. */
function useSettled(value: string, ms = 200): string {
  const [settled, setSettled] = useState(value);
  useEffect(() => {
    const t = setTimeout(() => setSettled(value), ms);
    return () => clearTimeout(t);
  }, [value, ms]);
  return settled;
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
  const headAction = section === 'status' ? (statusView === 'health' ? <CheckNow /> : undefined) : HEAD[section];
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
  const [q, setQ] = useState('');
  const [at, setAt] = useState(-1);
  const [previousOpen, setPreviousOpen] = useState(open);
  if (previousOpen !== open) {
    setPreviousOpen(open);
    if (open === 'tico-version') {
      setQ('');
      setAt(-1);
    }
  }
  const term = q.trim();
  const asked = useSettled(term);
  const searching = !!term;
  const { hits, loaded } = useHits(asked === term ? asked : '');
  // The result the arrow keys are on; Enter opens it (the first when none is).
  const results = useRef<HTMLDivElement>(null);
  const pick = (h: Hit) => {
    landing = hitTarget(h.card) ?? null;
    setQ('');
    setAt(-1);
  };
  const keys = (e: KeyboardEvent) => {
    if (!searching || hits.length === 0 || isComposing(e)) return;
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      e.preventDefault();
      const step = e.key === 'ArrowDown' ? 1 : -1;
      setAt((i) => (i < 0 ? (step > 0 ? 0 : hits.length - 1) : (i + step + hits.length) % hits.length));
    } else if (e.key === 'Enter') {
      e.preventDefault();
      results.current?.querySelector<HTMLElement>(`[data-hit="${Math.max(0, Math.min(at, hits.length - 1))}"]`)?.click();
    }
  };
  useLanding(section, !searching && !loading, open);
  return (
    <Settings
      title="Settings"
      path={`/settings/${section}`}
      className="set-page"
      open={!list || searching}
      nav={<Nav current={section} />}
      actions={
        !searching && !forbidden && !failed && headAction && (
          // while the section is read its button keeps its place, unseen, so the search beside it stays put
          <span className={loading ? 'set-act is-waiting' : 'set-act'} inert={loading}>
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
              setAt(-1);
            }}
          />
        </div>
      }
      body={
        searching ? (
          asked === term && loaded ? (
            <div ref={results}>
              <Results hits={hits} at={at} onPick={pick} />
            </div>
          ) : null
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
                <Body open={open} who={who} monitor={monitor} statusView={statusView} />
              </Suspense>
            )}
          </>
        )
      }
    />
  );
}
