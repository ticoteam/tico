import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { OperationInput } from '@/api/client';
import { queryClient } from '@/data';
import {
  agentUsageQuery,
  agentUsageWhereQuery,
  addSubscription,
  assistantOksQuery,
  botAccessQuery,
  botsQuery,
  changelogPage,
  changelogQuery,
  createRepo,
  createToken,
  directorySyncQuery,
  editSubscription,
  forgetPerson,
  healthQuery,
  labelComputer,
  labelsQuery,
  limitsQuery,
  markChangelogRead,
  modelsQuery,
  newScimToken,
  planExitQuery,
  previewDirectory,
  previewRepo,
  purgeQueue,
  refreshRepos,
  removePerson,
  removeSubscription,
  replaceSubscriptionSecret,
  repositoriesQuery,
  revokeAnyToken,
  revokeToken,
  saveDirectory,
  screeningQuery,
  setAssistantOks,
  setBotAccess,
  setCountPlanRuns,
  setDefaultLimit,
  setLimit,
  setMyNotice,
  setNewAgentRepos,
  setPlanExit,
  setPoolLimit,
  setRepo,
  setScreening,
  setSleep,
  setSupport,
  setTaskCap,
  setTaskModel,
  sleepQuery,
  subscriptionsQuery,
  subscriptionsRefresh,
  supportQuery,
  syncDirectory,
  taskCapsQuery,
  tokensQuery,
  usageQuery,
  usageWhereQuery,
} from './queries';

/* What the typed Settings and Usage calls (operation, src/api/client.ts) put on the wire: the same method, URL, body and
   Idempotency-Key the hand-built `api` calls sent before them, path parts encoded once. A query is now written by
   URLSearchParams, so a space is `+` where encodeURIComponent wrote `%20`, and a boolean is `true` where the old URLs
   wrote `1` (the plan removal's `confirm`; FastAPI reads both). One change is on purpose: the repositories' refresh
   sends no body, as its route takes none, where `{}` went before. */

const ok = (body: unknown) => new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });

let sent: { method: string; url: string; body: unknown; key: string | null }[];
let answer: (url: string, method: string) => unknown;

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['Date'] });
  vi.setSystemTime(new Date('2026-11-29T12:00:00Z'));
  sent = [];
  answer = () => ({});
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET';
    const body = typeof init?.body === 'string' ? JSON.parse(init.body) : (init?.body ?? null);
    sent.push({ method, url, body, key: new Headers(init?.headers).get('Idempotency-Key') });
    return ok(answer(url, method));
  });
});
afterEach(() => {
  queryClient.clear();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

const urls = () => sent.map((s) => `${s.method} ${s.url}`);
const writes = () => sent.filter((s) => s.method !== 'GET').map(({ key: _key, ...s }) => s);
const keyed = () => sent.filter((s) => s.method !== 'GET').every((s) => !!s.key);

describe('directory sync by operation', () => {
  it('reads the settings, saves them against the revision on screen, makes a token, previews and syncs', async () => {
    answer = () => ({ revision: 4, token: 'scim-1', plan: { hash: 'h1' } });
    await queryClient.fetchQuery(directorySyncQuery);
    await saveDirectory({ source: 'google', interval_minutes: 60 } as Parameters<typeof saveDirectory>[0]);
    await expect(newScimToken()).resolves.toBe('scim-1');
    await previewDirectory();
    await syncDirectory('h1', true);
    expect(urls()).toEqual([
      'GET /api/v2/directory',
      'PUT /api/v2/directory',
      'POST /api/v2/directory/scim-token',
      'POST /api/v2/directory/preview',
      'POST /api/v2/directory/sync',
    ]);
    expect(writes()).toEqual([
      { method: 'PUT', url: '/api/v2/directory', body: { source: 'google', interval_minutes: 60, expected_revision: 4 } },
      { method: 'POST', url: '/api/v2/directory/scim-token', body: {} },
      { method: 'POST', url: '/api/v2/directory/preview', body: {} },
      { method: 'POST', url: '/api/v2/directory/sync', body: { confirm: true, plan_hash: 'h1' } },
    ]);
    expect(keyed()).toBe(true);
  });
});

describe('tokens and people by operation', () => {
  it('lists, makes and revokes tokens, a path part encoded once', async () => {
    answer = () => ({ tokens: [], can_create: true, id: 't1', token: 'secret', label: 'CI', expires_at: null });
    await queryClient.fetchQuery(tokensQuery);
    await createToken('CI', 30);
    await revokeToken('t/1');
    await revokeAnyToken('t 2');
    expect(urls()).toEqual(['GET /api/v2/me/tokens', 'POST /api/v2/me/tokens', 'POST /api/v2/me/tokens/t%2F1/revoke', 'POST /api/v2/me/tokens/t%202/revoke']);
    expect(writes().map((w) => w.body)).toEqual([{ label: 'CI', expires_in_days: 30 }, {}, {}]);
    expect(keyed()).toBe(true);
  });

  it('marks a person left, switches a notice and forgets a person on their profile route', async () => {
    answer = () => ({ person: 'p1' });
    await removePerson('p/1');
    await setMyNotice('p/1', 'email_digest', false);
    await forgetPerson('p 2');
    expect(writes()).toEqual([
      { method: 'POST', url: '/api/v2/humans/p%2F1', body: { left: true } },
      { method: 'POST', url: '/api/v2/humans/p%2F1', body: { email_digest: false } },
      { method: 'DELETE', url: '/api/v2/humans/p%202', body: null },
    ]);
    expect(keyed()).toBe(true);
  });
});

describe('security switches by operation', () => {
  it('reads and saves screening, Tico support and the Assistant OKs, each with its key', async () => {
    answer = () => ({ modes: {}, layers: { patterns: true, model: false }, sources: [], on: true, gives_oks: true });
    await queryClient.fetchQuery(screeningQuery);
    await queryClient.fetchQuery(supportQuery);
    await queryClient.fetchQuery(assistantOksQuery);
    await setScreening({ mail: 'hold', model: true });
    await setSupport(false);
    await setAssistantOks(true);
    expect(urls().slice(0, 3)).toEqual(['GET /api/v2/screening', 'GET /api/v2/cloud-machines/support', 'GET /api/v2/assistant/settings']);
    expect(writes()).toEqual([
      { method: 'PUT', url: '/api/v2/screening', body: { mail: 'hold', model: true } },
      { method: 'PUT', url: '/api/v2/cloud-machines/support', body: { on: false } },
      { method: 'POST', url: '/api/v2/assistant/settings', body: { gives_oks: true } },
    ]);
    expect(keyed()).toBe(true);
  });
});

describe('health and the changelog by operation', () => {
  it('reads health, a changelog page and its next page, and marks entries read', async () => {
    answer = () => ({ checked: '2026-11-29T12:00:00Z', attention: 0, checks: [], entries: [], unread_count: 0 });
    await queryClient.fetchQuery(healthQuery);
    await queryClient.fetchQuery(changelogQuery);
    // A later page is its own read with its own key; the cast only joins the two query types fetchQuery takes one of.
    await queryClient.fetchQuery(changelogPage(60) as typeof changelogQuery);
    await markChangelogRead(['c1', 'c2']);
    expect(urls()).toEqual([
      'GET /api/v2/health',
      'GET /api/v2/changelog?kind=product&limit=60',
      'GET /api/v2/changelog?kind=product&limit=60&offset=60',
      'POST /api/v2/changelog/read',
    ]);
    expect(writes()[0]?.body).toEqual({ ids: ['c1', 'c2'] });
    expect(keyed()).toBe(true);
  });
});

describe('model subscriptions by operation', () => {
  it('lists plans and a person’s plan exit a page at a time', async () => {
    answer = (url) => (url.includes('plan-exits') ? { exits: [], next_after: url.includes('after') ? null : 'r 2' } : { subscriptions: [] });
    await queryClient.fetchQuery(subscriptionsQuery);
    const exits = planExitQuery('human:ana');
    await queryClient.fetchInfiniteQuery({ ...exits, pages: 2 });
    expect(urls()).toEqual([
      'GET /api/v2/model-subscriptions',
      'GET /api/v2/model-subscriptions/plan-exits/human%3Aana',
      'GET /api/v2/model-subscriptions/plan-exits/human%3Aana?after=r+2',
    ]);
  });

  it('adds, edits, replaces the secret of, routes and removes a plan', async () => {
    answer = () => ({ id: 's1', subscriptions: [], person_id: 'human:ana' });
    await addSubscription('claude_token', 'sk-1', 'Main', 'human:ana');
    await editSubscription('s/1', { name: 'Team' });
    await replaceSubscriptionSecret('s/1', 'sk-2', true);
    await setPlanExit('human:ana', 'r1');
    await removeSubscription('s 1');
    expect(writes()).toEqual([
      { method: 'POST', url: '/api/v2/model-subscriptions', body: { kind: 'claude_token', secret: 'sk-1', name: 'Main', owner_id: 'human:ana' } },
      { method: 'POST', url: '/api/v2/model-subscriptions/s%2F1', body: { name: 'Team' } },
      { method: 'POST', url: '/api/v2/model-subscriptions/s%2F1', body: { secret: 'sk-2', confirm: true } },
      { method: 'PUT', url: '/api/v2/model-subscriptions/plan-exits/human%3Aana', body: { runner_id: 'r1' } },
      { method: 'DELETE', url: '/api/v2/model-subscriptions/s%201?confirm=true', body: null },
    ]);
    expect(sent.filter((s) => s.method !== 'GET' && s.method !== 'POST').every((s) => !!s.key)).toBe(true);
  });
});

describe('a plan deadline read again', () => {
  const usage = (ends: Record<string, string>) => ({ usage: ends }) as never;
  const at = (iso: string) => Date.parse(iso);

  it('reads past a deadline once, and one a good read already came after never polls or hides a later one', () => {
    const plans = [usage({ quota_hold_until: '2026-12-02T10:00:00Z' }), usage({ resets_at: '2026-12-02T12:00:00Z' })];
    // read before the hold ended: wake at its end
    expect(subscriptionsRefresh(plans, at('2026-12-02T09:00:00Z'), at('2026-12-02T09:00:00Z'))).toBe(3_600_000);
    // read after it ended and it is still named: only the reset is waited for
    expect(subscriptionsRefresh(plans, at('2026-12-02T10:00:01Z'), at('2026-12-02T10:00:01Z'))).toBe(7_199_000);
    // every deadline already read past: no timer at all
    expect(subscriptionsRefresh(plans, at('2026-12-02T12:00:01Z'), at('2026-12-02T12:30:00Z'))).toBe(false);
  });

  it('tries a read that failed after its deadline again no faster than every 5 s', () => {
    const plans = [usage({ capacity_until: '2026-12-02T10:00:00Z' })];
    expect(subscriptionsRefresh(plans, at('2026-12-02T09:00:00Z'), at('2026-12-02T10:00:03Z'))).toBe(5_000);
  });
});

describe('computers, models and agents by operation', () => {
  it('renames a computer and reads the model catalogue', async () => {
    answer = () => ({ models: [] });
    await labelComputer('r/1', 'Desk');
    await queryClient.fetchQuery(modelsQuery);
    expect(urls()).toEqual(['POST /api/v2/computers/r%2F1/label', 'GET /api/v2/models']);
    expect(writes()[0]?.body).toEqual({ label: 'Desk' });
    expect(keyed()).toBe(true);
  });

  it('lists agents with the retired ones, and reads and saves an agent’s access against its revision', async () => {
    answer = () => ({ bot: 'b1', revision: 3, see: {}, read: {}, write: {}, bots: [] });
    await queryClient.fetchQuery(botsQuery);
    await queryClient.fetchQuery(botAccessQuery('b/1'));
    const all = { everyone: true, people: [], teams: [], bots: [] };
    await setBotAccess('b/1', { see: all, read: all, write: all });
    await setTaskModel('b/1', null, 7);
    expect(urls()).toEqual([
      'GET /api/v2/bots?include_archived=1&fields=id%2Cslug%2Cdisplay_name%2Cstate%2Cowner_id%2Cbot_owners',
      'GET /api/v2/bots/b%2F1/access',
      'PUT /api/v2/bots/b%2F1/access',
      'POST /api/v2/bots/b%2F1/task-model',
    ]);
    expect(writes().map((w) => w.body)).toEqual([
      { see: all, read: all, write: all, revision: 3 },
      { task_model: null, expected_revision: 7 },
    ]);
  });

  it('reads and saves sleep when idle', async () => {
    answer = () => ({ sleep: { hosted: true, managed: true, hours: 2, runners: false } });
    await expect(queryClient.fetchQuery(sleepQuery)).resolves.toMatchObject({ hours: 2 });
    await setSleep({ hours: 4 });
    expect(writes()).toEqual([{ method: 'POST', url: '/api/v2/sleep', body: { hours: 4 } }]);
    expect(keyed()).toBe(true);
  });
});

describe('usage by operation', () => {
  it('reads a range by agent, day or model, one agent, and a range narrowed by team and model', async () => {
    answer = () => ({ from: '2026-11-23', to: '2026-11-29', totals: {}, rows: [], tasks: [], models: [] });
    await queryClient.fetchQuery(usageQuery('7d', 'day'));
    await queryClient.fetchQuery(agentUsageQuery('today', 'b 1'));
    await queryClient.fetchQuery(usageWhereQuery({ range: 'month', filter: { department: 'Sales team', model: '' } }, 'bot'));
    await queryClient.fetchQuery(agentUsageWhereQuery({ range: '30d', filter: { model: 'claude-opus-5-5' } }, 'b1'));
    expect(urls()).toEqual([
      'GET /api/v2/usage?from=2026-11-23&to=2026-11-29&group=day',
      'GET /api/v2/usage?from=2026-11-29&to=2026-11-29&group=bot&bot=b+1',
      'GET /api/v2/usage?from=2026-11-01&to=2026-11-29&department=Sales+team&group=bot',
      'GET /api/v2/usage?from=2026-10-31&to=2026-11-29&model=claude-opus-5-5&bot=b1',
    ]);
  });

  it('reads the limits and saves an agent’s, the default, plan runs, a pool’s and a team pool’s, and purges a queue', async () => {
    answer = () => ({ bots: {}, default: { monthly_usd: 10 }, pools: null, cancelled: 0, kept_people: 0, still_running: 0 });
    await queryClient.fetchQuery(limitsQuery);
    await setLimit('b/1', 25);
    await setDefaultLimit(null);
    await setCountPlanRuns(true);
    await setPoolLimit('company', 100);
    await setPoolLimit('g/1', null);
    await purgeQueue('all');
    expect(writes()).toEqual([
      { method: 'PUT', url: '/api/v2/usage/limits/b%2F1', body: { monthly_usd: 25 } },
      { method: 'PUT', url: '/api/v2/usage/limits', body: { monthly_usd: null } },
      { method: 'PUT', url: '/api/v2/usage/limits', body: { count_subscription: true } },
      { method: 'PUT', url: '/api/v2/usage/pools/company', body: { monthly_usd: 100 } },
      { method: 'PUT', url: '/api/v2/usage/pools/groups/g%2F1', body: { monthly_usd: null } },
      { method: 'POST', url: '/api/v2/usage/queues/purge', body: { scope: 'all' } },
    ]);
    expect(sent.filter((s) => s.method === 'PUT').every((s) => !!s.key)).toBe(true);
  });

  it('reads the task caps, sets one and removes one by its pair in the query', async () => {
    answer = () => ({ caps: [] });
    await queryClient.fetchQuery(taskCapsQuery);
    await setTaskCap('bot:a b', 'person:p1', 5);
    await setTaskCap('bot:a b', 'person:p1', null);
    expect(writes()).toEqual([
      { method: 'PUT', url: '/api/v2/task-caps', body: { sender: 'bot:a b', receiver: 'person:p1', per_day: 5 } },
      { method: 'DELETE', url: '/api/v2/task-caps?sender=bot%3Aa+b&receiver=person%3Ap1', body: null },
    ]);
    expect(keyed()).toBe(true);
  });

  it('reads the labels that are not templates', async () => {
    answer = () => ({ tags: [{ id: 't1', key: 'k', label: 'K', is_template: false }] });
    await queryClient.fetchQuery(labelsQuery);
    expect(urls()).toEqual(['GET /api/v2/tags?is_template=false']);
  });
});

describe('repositories by operation', () => {
  it('lists, sets the new agent default, refreshes, previews and makes a product repository', async () => {
    answer = () => ({ repositories: [], org: 'acme', name: 'web app', visibility: 'private', auto_init: false });
    await queryClient.fetchQuery(repositoriesQuery);
    await setNewAgentRepos('read');
    await refreshRepos();
    const preview = await previewRepo('web app');
    await createRepo(preview);
    await setRepo('acme/web app', { enabled: false });
    expect(urls()).toEqual([
      'GET /api/v2/repositories',
      'PUT /api/v2/repositories/settings',
      'POST /api/v2/repositories/refresh',
      'GET /api/v2/github/product-repos/preview?name=web+app',
      'POST /api/v2/github/product-repos',
      'PUT /api/v2/repositories/acme/web%20app',
    ]);
    expect(writes().map((w) => w.body)).toEqual([
      { new_bot_default: 'read' },
      null,
      { org: 'acme', name: 'web app', visibility: 'private', auto_init: false, confirmed: true },
      { enabled: false },
    ]);
    expect(keyed()).toBe(true);
  });
});

describe('the settings answers', () => {
  it('are checked against the spec by tsc', () => {
    // Typed only, never called: each reads a field the contract now declares, where the old answer was untyped or open.
    const reads = {
      token: (t: Awaited<ReturnType<typeof createToken>>) => t.token.length,
      tokens: () => queryClient.getQueryData(tokensQuery.queryKey)?.tokens.map((t) => t.revoked_at),
      caught: () => queryClient.getQueryData(screeningQuery.queryKey)?.recent.map((r) => r.action),
      plans: () => queryClient.getQueryData(subscriptionsQuery.queryKey)?.subscriptions.map((p) => p.can_remove && p.place),
      pools: () => queryClient.getQueryData(limitsQuery.queryKey)?.pools?.company?.spent.month,
      repos: () => queryClient.getQueryData(repositoriesQuery.queryKey)?.repositories.map((r) => r.archived),
    };
    // @ts-expect-error: the usage read has no `modle` filter
    const misspelt: OperationInput<'GET /api/v2/usage'>['query'] = { modle: 'opus' };
    // @ts-expect-error: a product repository is always made without an initial commit
    const initialised: OperationInput<'POST /api/v2/github/product-repos'>['body'] = { org: 'a', name: 'b', visibility: 'private', auto_init: true, confirmed: true };
    expect([Object.keys(reads), misspelt, initialised]).toHaveLength(3);
  });
});
