import { beforeAll, describe, expect, it } from 'vitest';
import { loadAllActions, registry } from '@/actions';
import { settingsSearch } from './search';
import { hitHref } from './SettingsPage';

// every area's actions, as Search loads them on its first open
beforeAll(async () => {
  await loadAllActions();
});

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

  it('opens each hit in its section here, or leaves it out', () => {
    expect(hitHref('#/settings/social')).toBe('/settings/social');
    expect(hitHref('#/settings/bots/settings-bots')).toBe('/settings/agents');
    expect(hitHref('#/settings/models/settings-subs')).toBe('/settings/providers');
    expect(hitHref('#/settings/models/settings-defaults')).toBe('/settings/agents');
    expect(hitHref('https://tico.example.test/#/settings/devices/x')).toBe('/settings/computers');
    expect(hitHref('#/usage')).toBe('/company/usage');
    expect(hitHref('#/bot/sam/settings')).toBe('/team/sam?tab=settings');
    expect(hitHref('#/settings/inboxes/x')).toBeNull();
  });
});
