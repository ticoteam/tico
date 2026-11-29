import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import {
  approveProposal,
  declineProposal,
  installSkill,
  installTargetsQuery,
  proposalQuery,
  proposalsQuery,
  proposeSkill,
  removeInstall,
  rescreenProposal,
  skillDetailUsageQuery,
  skillQuery,
  skillsQuery,
  skillTextQuery,
  skillUsageQuery,
  withdrawProposal,
} from './queries';

/* What the typed Skills calls (operation, src/api/client.ts) put on the wire: the same method, URL, body and
   Idempotency-Key the hand-built `api` calls sent before them, a skill's name encoded once in the path. A query is
   now written by URLSearchParams, so a space in the install targets' `skill` is `+` where encodeURIComponent wrote
   `%20`: the server reads the same name. */

const ok = (body: unknown) => new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });

let sent: { method: string; url: string; body: unknown; key: string | null }[];
let answer: (url: string, method: string) => unknown;

beforeEach(() => {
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
});

const urls = () => sent.map((s) => `${s.method} ${s.url}`);
const writes = () => sent.filter((s) => s.method !== 'GET').map(({ key: _key, ...s }) => s);
const keyed = () => sent.filter((s) => s.method !== 'GET').every((s) => !!s.key);

const proposal = {
  id: 'skp/1',
  name: 'triage',
  status: 'pending',
  screen_status: 'screened',
  screen_reason: null,
  screen_action: null,
  screen_failures: 0,
  judge_call_id: null,
  sha256: 'abc',
  description: 'Sorts the inbox',
  note: '',
  source: { kind: 'person' },
  base_version: null,
  version: null,
  proposed_by: { type: 'Human', id: 'ana' },
  task_id: null,
  decided_by_id: null,
  decided_at: null,
  decline_reason: null,
  created_at: '2026-11-18T09:00:00Z',
  updated_at: '2026-11-18T09:00:00Z',
};

describe('skills reads by operation', () => {
  it('reads the list, the pending proposals and the week of use', async () => {
    answer = (url) => (url.includes('proposals') ? { proposals: [proposal] } : { skills: [], functions: [] });
    await expect(queryClient.fetchQuery(skillsQuery)).resolves.toEqual([]);
    await expect(queryClient.fetchQuery(proposalsQuery)).resolves.toEqual([proposal]);
    await queryClient.fetchQuery(skillUsageQuery);
    expect(urls()).toEqual(['GET /api/v2/skills', 'GET /api/v2/skills/proposals?status=pending', 'GET /api/v2/skills/usage?days=7']);
  });

  it('reads a skill, its version, its use and a proposal, each name and id encoded once', async () => {
    answer = (url) =>
      url.includes('/versions/')
        ? { skill: 'triage notes', version: { number: 2, sha256: 'abc', description: '', approved_at: '2026-11-18T09:00:00Z', approved_by_id: null, files: [] } }
        : url.includes('/usage')
          ? { skill: 'triage notes', days: 30, admin: true, totals: {}, actors: [], recent: [], installs: [] }
          : { proposal, files: [], diff: '', stale: false, screening: null };
    await queryClient.fetchQuery(skillQuery('triage notes'));
    await expect(queryClient.fetchQuery(skillTextQuery('triage notes', 2))).resolves.toMatchObject({ number: 2, files: [] });
    await expect(queryClient.fetchQuery(skillDetailUsageQuery('triage notes'))).resolves.toEqual({ recent: [], installs: [] });
    await queryClient.fetchQuery(proposalQuery('skp/1'));
    expect(urls()).toEqual([
      'GET /api/v2/skills/triage%20notes',
      'GET /api/v2/skills/triage%20notes/versions/2',
      'GET /api/v2/skills/triage%20notes/usage?days=30',
      'GET /api/v2/skills/proposals/skp%2F1',
    ]);
  });

  it('reads who a skill may go to, its name as a query value', async () => {
    answer = () => ({ admin: false, me: { type: 'Human', id: 'ana' }, bots: [], people: [], teams: [] });
    await queryClient.fetchQuery(installTargetsQuery('triage & sort'));
    expect(urls()).toEqual(['GET /api/v2/skills/install-targets?skill=triage+%26+sort']);
  });
});

describe('skills writes by operation', () => {
  it('proposes a skill with its folder, note and base, and answers the proposal', async () => {
    answer = () => ({ proposal });
    const files = [{ path: 'SKILL.md', content: 'Sort it.' }];
    await expect(proposeSkill({ name: 'triage', text: 'Sort it.', note: 'Shorter', task: 't1', base: 2 })).resolves.toEqual(proposal);
    expect(writes()).toEqual([{ method: 'POST', url: '/api/v2/skills/proposals', body: { name: 'triage', files, note: 'Shorter', task_id: 't1', base_version: 2 } }]);
    expect(keyed()).toBe(true);
  });

  it('approves (acknowledged or not), declines, withdraws and rescreens a proposal, each with its key', async () => {
    answer = () => ({ proposal });
    await approveProposal('skp/1');
    await approveProposal('skp/1', true);
    await declineProposal('skp/1', 'Not yet');
    await withdrawProposal('skp/1');
    await rescreenProposal('skp/1');
    expect(writes()).toEqual([
      { method: 'POST', url: '/api/v2/skills/proposals/skp%2F1/approve', body: {} },
      { method: 'POST', url: '/api/v2/skills/proposals/skp%2F1/approve', body: { acknowledged: true } },
      { method: 'POST', url: '/api/v2/skills/proposals/skp%2F1/decline', body: { reason: 'Not yet' } },
      { method: 'POST', url: '/api/v2/skills/proposals/skp%2F1/withdraw', body: {} },
      { method: 'POST', url: '/api/v2/skills/proposals/skp%2F1/rescreen', body: {} },
    ]);
    expect(keyed()).toBe(true);
  });

  it('installs for one teammate (latest or pinned) or a team at once, and takes an install off', async () => {
    answer = () => ({ id: 'ins/1', deleted: true });
    await installSkill('triage notes', [{ target_type: 'Human', target_id: 'cara' }]);
    await installSkill('triage notes', [{ target_type: 'Bot', target_id: 'ops' }], 2);
    await installSkill('triage notes', [
      { target_type: 'Bot', target_id: 'ops' },
      { target_type: 'Human', target_id: 'cara' },
    ]);
    await removeInstall('triage notes', 'ins/1');
    expect(writes()).toEqual([
      { method: 'POST', url: '/api/v2/skills/triage%20notes/installs', body: { target_type: 'Human', target_id: 'cara', version_policy: 'latest' } },
      { method: 'POST', url: '/api/v2/skills/triage%20notes/installs', body: { target_type: 'Bot', target_id: 'ops', version_policy: 'pinned', pinned_version: 2 } },
      {
        method: 'POST',
        url: '/api/v2/skills/triage%20notes/installs/bulk',
        body: {
          targets: [
            { target_type: 'Bot', target_id: 'ops' },
            { target_type: 'Human', target_id: 'cara' },
          ],
          version_policy: 'latest',
        },
      },
      { method: 'DELETE', url: '/api/v2/skills/installs/ins%2F1', body: null },
    ]);
    expect(keyed()).toBe(true);
  });
});
