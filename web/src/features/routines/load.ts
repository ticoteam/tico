import type { QueryClient } from '@tanstack/react-query';
import { firstRead, inTime } from '@/data';
import { ROUTINE_STATES, RULE_ACTIONS, RULE_SCOPES, RULE_TABS, RUNS_RANGE, type RuleScope } from './addresses';
import type { ListeningSearch } from './ListeningPage';
import {
  allRunsQuery,
  dueQuery,
  hooksQuery,
  matchesQuery,
  monitorsInventoryInfiniteQuery,
  orgRulesQuery,
  routinesQuery,
  RUN_RANGES,
  RUN_STATUSES,
  sourcesQuery,
  stageRulesQuery,
  teamsQuery,
  watchesQuery,
  watchQuery,
} from './queries';
import type { RoutinesSearch } from './RoutinesPage';
import type { RulesSearch } from './RulesPage';

/* What the Routines, Rules and Listening addresses hold, and what each page reads before it draws. The router parses
   search values as JSON, so an id that looks like a number arrives as one: each is read back as text. */

const text = (v: unknown, max = 200): string | undefined => {
  const s = typeof v === 'string' ? v.trim() : typeof v === 'number' ? String(v) : '';
  return s ? s.slice(0, max) : undefined;
};
const PANEL = /^(routine|builtin|hook|org|stage|due|rule):\S+$/;
const PARTY = /^(group|bot|human):\S+$/;

export function validateRoutinesSearch(raw: Record<string, unknown>): RoutinesSearch {
  const out: RoutinesSearch = {};
  if (raw.tab === 'webhooks' || raw.tab === 'runs') out.tab = raw.tab;
  if (out.tab === 'runs') {
    const status = RUN_STATUSES.find((x) => x === raw.status);
    if (status) out.status = status;
    const range = RUN_RANGES.find((x) => x === raw.range);
    if (range) out.range = range;
  }
  const panel = text(raw.panel);
  if (panel && PANEL.test(panel)) out.panel = panel;
  if (out.tab !== 'runs') {
    const q = text(raw.q);
    if (q) out.q = q;
  }
  if (!out.tab) {
    const state = ROUTINE_STATES.find((x) => x === raw.state);
    if (state) out.state = state;
  }
  return out;
}

const LEGACY_TAB_SCOPE: Partial<Record<string, Exclude<RuleScope, 'all'>>> = {
  outside: 'external',
  stages: 'pipelines',
  wakes: 'agents',
  'built-in': 'system',
};

export function validateRulesSearch(raw: Record<string, unknown>): RulesSearch {
  const out: RulesSearch = {};
  const scope = RULE_SCOPES.find((s) => s !== 'all' && s === raw.scope) as Exclude<RuleScope, 'all'> | undefined;
  if (scope) out.scope = scope;
  const action = RULE_ACTIONS.find((a) => a && a === raw.action) as RulesSearch['action'];
  if (action) out.action = action;
  if (raw.suggested === true || raw.suggested === 'true' || raw.suggested === 1 || raw.suggested === '1') out.suggested = true;

  // Normalize legacy ?tab= bookmarks in place; ?tab=due and ?tab=on-tasks stay so company.rules.tsx redirects them to Routines.
  const tab = RULE_TABS.find((t) => t && t === raw.tab);
  if (tab === 'due' || tab === 'on-tasks') {
    out.tab = tab;
  } else if (tab === 'suggested') {
    out.suggested = true;
  } else if (tab && !out.scope) {
    const mapped = LEGACY_TAB_SCOPE[tab];
    if (mapped) out.scope = mapped;
  }

  const panel = text(raw.panel);
  // `defaults`: the company's access defaults, beside the rules (Access & Limits' old Rules & defaults view)
  if (panel && (PANEL.test(panel) || panel === 'defaults')) out.panel = panel;
  const who = text(raw.who);
  if (who && PARTY.test(who)) out.who = who;
  const q = text(raw.q);
  if (q) out.q = q;
  return out;
}

export function validateListeningSearch(raw: Record<string, unknown>): ListeningSearch {
  const out: ListeningSearch = {};
  const watch = text(raw.watch);
  if (watch) out.watch = watch;
  const q = text(raw.q);
  if (!watch && q) out.q = q;
  if (watch && raw.tab === 'sources') out.tab = 'sources';
  const match = text(raw.match);
  if (watch && match) out.match = match;
  return out;
}

/* Each page's first read is awaited: one that fails is the router's fault, with Try again. What only fills in a part
   of the page is started, not awaited. */
export function loadRoutines(qc: QueryClient, search: RoutinesSearch): Promise<unknown> {
  if (search.tab === 'runs') return qc.ensureInfiniteQueryData(allRunsQuery(search.range ?? RUNS_RANGE, search.status));
  if (search.tab === 'webhooks') return qc.ensureQueryData(hooksQuery);
  void qc.prefetchQuery(dueQuery);
  return qc.ensureQueryData(routinesQuery);
}

export function loadRules(qc: QueryClient, search: RulesSearch): Promise<unknown> {
  void qc.prefetchQuery(teamsQuery);
  void qc.prefetchQuery(orgRulesQuery('active'));
  void qc.prefetchQuery(stageRulesQuery('active'));
  const rules = qc.ensureInfiniteQueryData(
    monitorsInventoryInfiniteQuery({
      scope: search.scope ?? 'all',
      action: search.action ?? '',
      q: search.q ?? '',
      who: search.who ?? '',
    }),
  );
  // the bar of suggested rules stands over the table: read with it, so it never pushes the table down
  const suggested = Promise.all([firstRead(qc, orgRulesQuery('suggested')), firstRead(qc, stageRulesQuery('suggested'))]);
  return Promise.all([rules, inTime(suggested, 1500)]);
}

export function loadListening(qc: QueryClient, search: ListeningSearch): Promise<unknown> {
  if (!search.watch) return qc.ensureQueryData(watchesQuery);
  // One watch draws from the list while its own read comes, and its matches have their own states.
  const watch = qc.prefetchQuery(watchQuery(search.watch));
  if (search.tab === 'sources') {
    void qc.prefetchQuery(sourcesQuery(search.watch));
    return watch;
  }
  return Promise.all([watch, qc.prefetchInfiniteQuery(matchesQuery(search.watch))]);
}
