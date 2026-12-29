import { queryOptions, useQuery, useQueryClient, type QueryClient } from '@tanstack/react-query';
import { useEffect } from 'react';
import { api } from '@/api/client';
import type { GetConfigResponse } from '@/api/schema';
import { readPref, writePref } from '@/prefs';
import { quietRoot } from './optimistic';

export interface ReleaseOffer {
  current: string;
  latest: string;
  checking?: boolean;
  available: boolean;
  managed: boolean;
  scheduled?: string;
}

type Config = GetConfigResponse & { update?: ReleaseOffer };

quietRoot('config');

const CONFIG = '/api/v2/config';

/** The company's settings and release offer (GET /api/v2/config). */
export const configQuery = queryOptions({
  queryKey: ['config'] as const,
  queryFn: ({ signal }) => api.get<Config>(CONFIG, { signal }),
  staleTime: Infinity,
});

const NAME = 'company-name.v1';

/** The company's name as the title bar, the menu and the trail say it. Until the config is read, the name this device
    read here last, so they open at their full width and nothing beside them moves a moment later. */
export function useCompanyName(): string {
  const { data: name } = useQuery({ ...configQuery, select: (c) => c.company_name || c.app_name || '' });
  useEffect(() => {
    if (name && name !== readPref(NAME, '')) writePref(NAME, name);
  }, [name]);
  return name ?? readPref(NAME, '');
}

const MODULES = ['finance'];

/** The optional modules this company runs off: GET /api/v2/config sends `features.<module>: false` only then
    (backend/onboarding.py client_features), outside the generated schema. Their pages leave the menu and search. */
export function modulesOff(config: unknown): ReadonlySet<string> {
  const features = (config as { features?: Record<string, unknown> } | undefined)?.features ?? {};
  return new Set(MODULES.filter((m) => features[m] === false));
}

/** Whether the company runs this server itself: `hosted` is set on one Tico runs for it (TICO_HOSTED), and a demo or a
    rehearsal copy is nobody's own server. False until the config is read. */
export function selfHosted(config: unknown): boolean {
  const c = config as { hosted?: string; demo?: boolean; rehearsal?: boolean } | undefined;
  return !!c && !c.hosted && !c.demo && !c.rehearsal;
}

/** Whether this server lets messages to Tico support out: GET /api/v2/config says `support_on: false` with
    TICO_SUPPORT=off, in a demo and in a rehearsal. On until it says so. */
export const supportOn = (config: unknown): boolean => (config as { support_on?: boolean } | undefined)?.support_on !== false;

const SUPPORT = 'support-on.v1';

/** Whether the menu shows Help. Until the config is read, as this device read it here last, else not (it is the menu's
    last row, so it comes without moving another), unless the read failed. */
export function useSupportOn(): boolean {
  const { data: on, isError } = useQuery({ ...configQuery, select: supportOn });
  useEffect(() => {
    if (on !== undefined && on !== readPref(SUPPORT, false)) writePref(SUPPORT, on);
  }, [on]);
  return on ?? readPref(SUPPORT, isError);
}

/** Whether the menu, search and Recent views show a page ('company/finance', or one under it): every page, except a
    module's that is off. */
export const pageShown = (off: ReadonlySet<string>) => (page: string) =>
  !(off.has('finance') && (page === 'company/finance' || page.startsWith('company/finance/')));

/** Whether a view (`page:<path>`, data/recentViews.ts viewKey) is a page of a module this company runs off, by the
    config read at start. */
export function offView(key: string, config: unknown): boolean {
  return key.startsWith('page:/') && !pageShown(modulesOff(config))(key.slice('page:/'.length));
}

export async function readConfigOnce(client: QueryClient, signal: AbortSignal) {
  const key = configQuery.queryKey;
  const before = client.getQueryState(key)?.dataUpdateCount;
  const config = await api.get<Config>(CONFIG, { signal, once: true });
  // A concurrent config refresh may already have supplied a newer answer.
  if (!signal.aborted && client.getQueryState(key)?.dataUpdateCount === before) client.setQueryData(key, config);
  return client.getQueryData(key);
}

export function useInitialReleaseRefresh(enabled: boolean) {
  const client = useQueryClient();
  const { data: ready } = useQuery({ ...configQuery, enabled, select: () => true });
  useEffect(() => {
    if (!enabled || !ready) return;
    const waiting = () => {
      const update = client.getQueryData(configQuery.queryKey)?.update;
      return update && (!update.latest || update.checking);
    };
    if (!waiting()) return;
    const controller = new AbortController();
    const refresh = () => {
      if (waiting()) void readConfigOnce(client, controller.signal).catch(() => {});
    };
    const timers = [30_000, 120_000].map((delay) => setTimeout(refresh, delay));
    return () => {
      for (const timer of timers) clearTimeout(timer);
      controller.abort();
    };
  }, [client, enabled, ready]);
}
