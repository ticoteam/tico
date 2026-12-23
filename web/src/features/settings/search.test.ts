import { afterEach, beforeAll, describe, expect, it } from 'vitest';
import { loadAllActions, registry } from '@/actions';
import { configQuery, meQuery, queryClient } from '@/data';
import { hitScore } from '@/search/results';
import { findPlaces, SETTINGS } from './find';
import { accessQuery, gatewayQuery } from './queries';
import { settingsSearch } from './search';
import { companyLinkQuery } from './serverLink';

// Read with node's fs (web's browser tsconfig intentionally leaves @types/node out).
const fs = (await import(/* @vite-ignore */ 'node:' + 'fs')) as {
  readdirSync(dir: URL): string[];
  readFileSync(file: URL, encoding: 'utf8'): string;
};
const here = import.meta.url; // not inline: Vite would treat `new URL('...', import.meta.url)` as an asset import

// every area's actions, as Search loads them on its first open
beforeAll(async () => {
  await loadAllActions();
});

afterEach(() => queryClient.clear());

const sig = () => new AbortController().signal;

describe('settings search', () => {
  it('finds a section by its name and opens it', async () => {
    const hits = await settingsSearch.find('billing', sig());
    expect(hits.map((h) => [h.title, h.run])).toEqual([['Settings, Billing', { id: 'settings.open', input: { section: 'billing' } }]]);
    expect(registry.get('settings.open')?.input.safeParse(hits[0]!.run.input).success).toBe(true);
  });

  it('lists sections for the word settings, a few at most, and nothing for no words', async () => {
    expect(await settingsSearch.find('settings', sig())).toHaveLength(8);
    expect(await settingsSearch.find('', sig())).toEqual([]);
  });

  it('finds a setting by its name or by what else it is called, and opens it on its own line', async () => {
    const first = async (q: string) => {
      const [hit] = await settingsSearch.find(q, sig());
      expect(registry.get(hit!.run.id)?.input.safeParse(hit!.run.input).success, q).toBe(true);
      expect(hitScore(hit!, q), q).toBeGreaterThan(0);
      return [hit!.title, hit!.run.input];
    };
    expect(await first('notif')).toEqual(['Settings, Notifications', { to: '/settings/account?open=setting:notify_browser' }]);
    expect(await first('dark mode')).toEqual(['Settings, Appearance', { to: '/settings/account?open=setting:theme' }]);
    expect(await first('settings theme')).toEqual(['Settings, Appearance', { to: '/settings/account?open=setting:theme' }]);
    expect(await first('invite')).toEqual(['Settings, People', { section: 'people' }]);
    expect(await first('api key')).toEqual(['Settings, Providers', { section: 'providers' }]);
    expect(await first('spend limit')).toEqual(['Budgets', { to: '/permissions?tab=caps' }]);
  });

  it('ranks a name before what else a thing is called, and takes no word from the middle of another', async () => {
    const names = (q: string) => findPlaces(q, true, true).map((p) => p.name);
    expect(names('computers')[0]).toBe('Computers');
    expect(names('health')).toEqual(['Status']);
    expect(names('voice')).toEqual([]);
    expect(names('zzz')).toEqual([]);
  });

  it('leaves out what only an admin may change for a person known not to be one', async () => {
    const found = async () => (await settingsSearch.find('company icon', sig())).map((h) => h.name);
    expect(await found()).toEqual(['Company icon']);
    queryClient.setQueryData(accessQuery.queryKey, { you: 'member' } as never);
    expect(await found()).toEqual([]);
    queryClient.setQueryData(meQuery.queryKey, { id: 'human:ana', role: 'owner' } as never);
    expect(await found()).toEqual(['Company icon']);
  });

  it('leaves out Billing once it is known that the company has none', async () => {
    const found = async () => (await settingsSearch.find('billing', sig())).length;
    queryClient.setQueryData(configQuery.queryKey, { company_name: 'Acme' } as never);
    expect(await found()).toBe(1);
    queryClient.setQueryData(gatewayQuery.queryKey, { connected: false } as never);
    expect(await found()).toBe(0);
    queryClient.setQueryData(companyLinkQuery.queryKey, { company: { name: 'Acme' } } as never);
    expect(await found()).toBe(1);
  });

  it('names a line that Settings draws for each setting', () => {
    const dir = new URL('./', here);
    const files = fs.readdirSync(dir).filter((f) => f.endsWith('.tsx') && !f.includes('.test.'));
    const drawn = files.map((f) => fs.readFileSync(new URL(`./${f}`, dir), 'utf8')).join('\n');
    const parts = SETTINGS.flatMap((p) => /\?open=(.+)$/.exec(p.to)?.[1] ?? []);
    expect(parts.length).toBeGreaterThan(15);
    expect(parts.filter((part) => !drawn.includes(`target="${part}"`))).toEqual([]);
  });
});
