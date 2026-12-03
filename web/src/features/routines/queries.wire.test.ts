import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import {
  allRunsQuery,
  createHook,
  createRoutine,
  decideOrgRule,
  decideStageRule,
  deliveriesQuery,
  discardVersion,
  docSearchQuery,
  dueQuery,
  fillTemplate,
  heartbeatQuery,
  holdsQuery,
  maintenanceRunsQuery,
  orgRulesQuery,
  removeHook,
  restoreVersion,
  rotateHook,
  routinesQuery,
  ruleHistoryMore,
  ruleSourcesQuery,
  runJob,
  runRoutine,
  runsQuery,
  satisfyDue,
  setJob,
  setMaintenance,
  setRoutineOn,
  signHook,
  signHookOff,
  stageRulesQuery,
  teamsQuery,
  watchesQuery,
} from './queries';

/* What the typed Routines, Rules and Listening calls (operation, src/api/client.ts) put on the wire: the same method,
   URL, body and Idempotency-Key the hand-built `api` calls sent before them, path parts encoded once. */

const ok = (body: unknown) => new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });

let sent: { method: string; url: string; body: unknown; key: string | null }[];
let answer: (url: string) => unknown;

beforeEach(() => {
  sent = [];
  answer = () => ({});
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const body = typeof init?.body === 'string' ? JSON.parse(init.body) : (init?.body ?? null);
    sent.push({ method: init?.method ?? 'GET', url, body, key: new Headers(init?.headers).get('Idempotency-Key') });
    return ok(answer(url));
  });
});
afterEach(() => {
  queryClient.clear();
  vi.unstubAllGlobals();
});

const urls = () => sent.map((s) => `${s.method} ${s.url}`);
const noKeys = () => sent.map(({ key: _key, ...s }) => s);

describe('routine reads by operation', () => {
  it('reads routines and watches with their queries, and keeps Tico\'s own jobs and watches off Routines', async () => {
    const auto = (id: string, extra: Record<string, unknown>) => ({ id, name: id, owner_id: 'bot:a', enabled: true, trigger: { type: 'cron' }, ...extra });
    answer = () => ({ automations: [auto('r1', {}), auto('sys', { kind: 'system' }), auto('w1', { trigger: { type: 'listening' } })] });
    const shown = await queryClient.fetchQuery(routinesQuery);
    await queryClient.fetchQuery(watchesQuery);
    expect(shown.map((r) => r.id)).toEqual(['r1']);
    expect(urls()).toEqual(['GET /api/v2/automations?limit=500', 'GET /api/v2/automations?trigger=listening&limit=500']);
  });

  it('reads runs, all runs a page at a time, a filled template, Maintenance runs and Heartbeat', async () => {
    answer = (url) => (url.includes('/automations/runs') ? { runs: [], next: 'b2' } : { runs: [], steps: [] });
    await queryClient.fetchQuery(runsQuery('r 1'));
    await queryClient.fetchInfiniteQuery({ ...allRunsQuery('24h', 'failed'), pages: 2 });
    await queryClient.fetchInfiniteQuery(allRunsQuery('5m'));
    await fillTemplate('t/1', 'bot:a', 'ops@acme.example');
    await queryClient.fetchQuery(maintenanceRunsQuery);
    await queryClient.fetchQuery(heartbeatQuery);
    expect(urls()).toEqual([
      'GET /api/v2/automations/r%201/runs?limit=20',
      'GET /api/v2/automations/runs?range=24h&limit=50&status=failed',
      'GET /api/v2/automations/runs?range=24h&limit=50&status=failed&before=b2',
      'GET /api/v2/automations/runs?range=5m&limit=50',
      'GET /api/v2/automations/templates/t%2F1?owner=bot%3Aa&inbox=ops%40acme.example',
      'GET /api/v2/maintenance/runs?limit=10',
      'GET /api/v2/heartbeat?limit=10',
    ]);
    expect(sent.every((s) => s.key === null)).toBe(true);
  });
});

describe('routine writes by operation', () => {
  it('makes, switches, runs, restores and discards with their bodies and a fresh key', async () => {
    answer = (url) => (url.endsWith('/run') ? { run: null, dropped: true } : { id: 'r1', name: 'Daily', trigger: { type: 'cron' } });
    await createRoutine({ name: 'Daily', agent: 'bot:a', trigger: { type: 'cron', cron: '0 9 * * *' }, instruction: 'Post it' });
    await setRoutineOn('r1', false);
    await runRoutine('r1');
    await runRoutine('r1', { x: 1 });
    await restoreVersion('r1', 2);
    await discardVersion('r1', 3);
    expect(noKeys()).toEqual([
      {
        method: 'POST',
        url: '/api/v2/automations',
        body: { name: 'Daily', owner: 'bot:a', trigger: { type: 'cron', cron: '0 9 * * *' }, steps: [{ id: 'brief', type: 'bot_turn', bot: 'bot:a', prompt: 'Post it' }], enabled: true },
      },
      { method: 'PATCH', url: '/api/v2/automations/r1', body: { enabled: false } },
      { method: 'POST', url: '/api/v2/automations/r1/run', body: {} },
      { method: 'POST', url: '/api/v2/automations/r1/run', body: { input: { x: 1 } } },
      { method: 'POST', url: '/api/v2/automations/r1/versions/2/restore', body: {} },
      { method: 'DELETE', url: '/api/v2/automations/r1/versions/3', body: null },
    ]);
    expect(sent.every((s) => !!s.key)).toBe(true);
  });

  it('saves Maintenance and a system job, and runs a job once', async () => {
    answer = () => ({ settings: {}, steps: [] });
    await setMaintenance({ schedule: '6h', step: { key: 'dream', enabled: false } });
    await setJob('sweep/x', true);
    await runJob('sweep');
    expect(noKeys()).toEqual([
      { method: 'PATCH', url: '/api/v2/maintenance', body: { schedule: '6h', steps: [{ key: 'dream', enabled: false }] } },
      { method: 'PUT', url: '/api/v2/system-routines/sweep%2Fx', body: { on: true } },
      { method: 'POST', url: '/api/v2/system-routines/sweep/run', body: {} },
    ]);
    expect(sent.every((s) => !!s.key)).toBe(true);
  });
});

describe('webhooks by operation', () => {
  it('makes, rotates, signs, signs off and removes, handing the secret back to the caller only', async () => {
    answer = (url) =>
      url.endsWith('/signing')
        ? { trigger: { id: 'shop', replayed: false, signing_secret: 's3cr3t-fixture' } }
        : { trigger: { id: 'shop', replayed: false, url: 'https://tico.example/hooks/shop/abc' } };
    await expect(createHook('Shop')).resolves.toEqual({ id: 'shop', url: 'https://tico.example/hooks/shop/abc' });
    await expect(rotateHook('shop')).resolves.toBe('https://tico.example/hooks/shop/abc');
    await expect(signHook('shop', 'hmac')).resolves.toEqual({ secret: 's3cr3t-fixture', replayed: false });
    await signHookOff('shop');
    await removeHook('shop');
    expect(noKeys()).toEqual([
      { method: 'POST', url: '/api/v2/triggers', body: { name: 'Shop' } },
      { method: 'POST', url: '/api/v2/triggers/shop/rotate', body: {} },
      { method: 'POST', url: '/api/v2/triggers/shop/signing', body: { preset: 'hmac' } },
      { method: 'POST', url: '/api/v2/triggers/shop/signing', body: { off: true } },
      { method: 'POST', url: '/api/v2/triggers/shop/delete', body: {} },
    ]);
    expect(sent.every((s) => !!s.key)).toBe(true);
  });

  it('reads deliveries from their one declared shape', async () => {
    answer = () => ({ deliveries: [{ delivery: 'd1', received_at: '2026-11-20T09:00:00Z', outcome: 'ok' }] });
    await expect(queryClient.fetchQuery(deliveriesQuery('shop'))).resolves.toEqual([{ delivery: 'd1', received_at: '2026-11-20T09:00:00Z', outcome: 'ok' }]);
    expect(urls()).toEqual(['GET /api/v2/triggers/shop/deliveries']);
  });
});

describe('rules by operation', () => {
  it('reads rules, a history page by its cursor, stage rules, due dates, sources, holds, teams and a file search', async () => {
    answer = (url) =>
      url.startsWith('/api/v2/groups') ? [] : { rules: [], versions: [], holds: [], items: [], due: [], sources: [], results: [] };
    await queryClient.fetchQuery(orgRulesQuery('suggested'));
    await ruleHistoryMore('r 1', 'holds', 'c/2');
    await queryClient.fetchQuery(stageRulesQuery('active'));
    await queryClient.fetchQuery(stageRulesQuery('suggested'));
    await queryClient.fetchQuery(dueQuery);
    await queryClient.fetchQuery(ruleSourcesQuery);
    await queryClient.fetchQuery(holdsQuery);
    await queryClient.fetchQuery(teamsQuery);
    await queryClient.fetchQuery(docSearchQuery('bank policy'));
    expect(urls()).toEqual([
      'GET /api/v2/rules?status=suggested&limit=100',
      'GET /api/v2/rules/r%201/history?holds_cursor=c%2F2',
      'GET /api/v2/stage-rules',
      'GET /api/v2/stage-rules?status=suggested',
      'GET /api/v2/rules/due?next=3660d',
      'GET /api/v2/rule-sources?limit=200',
      'GET /api/v2/rule-holds',
      'GET /api/v2/groups',
      'GET /api/v2/files/search?q=bank+policy&limit=6',
    ]);
  });

  it('retires, accepts and skips by their own paths, and marks a due date satisfied', async () => {
    await decideOrgRule({ id: 'r1', version: 3, status: 'active' }, 'retire');
    await decideOrgRule({ id: 'r2', version: 1, status: 'suggested' }, 'accept', ['bot:ops']);
    await decideOrgRule({ id: 'r3', version: 1, status: 'suggested' }, 'skip');
    await decideStageRule({ id: 's1', revision: 2, status: 'active' }, 'retire');
    await satisfyDue('d1', '2026-12-01');
    await satisfyDue('d1');
    expect(noKeys()).toEqual([
      { method: 'POST', url: '/api/v2/rules/r1/retire', body: { version: 3 } },
      { method: 'POST', url: '/api/v2/rules/r2/accept', body: { version: 1, who: { bots: ['ops'] } } },
      { method: 'POST', url: '/api/v2/rules/r3/skip', body: { version: 1 } },
      { method: 'POST', url: '/api/v2/stage-rules/s1/retire', body: { revision: 2 } },
      { method: 'POST', url: '/api/v2/rule-due/d1/satisfied', body: { due_on: '2026-12-01' } },
      { method: 'POST', url: '/api/v2/rule-due/d1/satisfied', body: {} },
    ]);
    expect(sent.every((s) => !!s.key)).toBe(true);
  });
});
