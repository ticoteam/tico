import { afterEach, describe, expect, it } from 'vitest';
import { pages } from '@/search/pages';
import { configQuery, modulesOff, pageShown } from './config';
import { queryClient } from './query-client';

/* A company that runs Finance off (GET /api/v2/config `features.finance: false`, backend/onboarding.py) has no Finance
   page in the menu or in search; a company that runs it On, whose config says nothing of Finance, shows every page. */

const find = (q: string) => pages.find(q, new AbortController().signal);

describe('a module the company runs off', () => {
  afterEach(() => queryClient.removeQueries({ queryKey: configQuery.queryKey }));

  it('is off only where the config says false', () => {
    expect([...modulesOff({ features: { finance: false } })]).toEqual(['finance']);
    expect([...modulesOff({ features: { tico_meet: true } })]).toEqual([]);
    expect([...modulesOff({ features: { finance: true } })]).toEqual([]);
    expect([...modulesOff(undefined)]).toEqual([]);
  });

  it('leaves the menu: Company › Finance only', () => {
    const off = pageShown(modulesOff({ features: { finance: false } }));
    expect(off('company/finance')).toBe(false);
    expect(off('company/growth') && off('company') && off('settings')).toBe(true);
    expect(pageShown(modulesOff({ features: {} }))('company/finance')).toBe(true);
  });

  it('leaves search where Finance is off, and stays where it is on', async () => {
    queryClient.setQueryData(configQuery.queryKey, { features: {} } as never);
    expect((await find('finance')).map((h) => h.title)).toContain('Company, Finance');
    queryClient.setQueryData(configQuery.queryKey, { features: { finance: false } } as never);
    expect((await find('finance')).map((h) => h.title)).not.toContain('Company, Finance');
  });
});
