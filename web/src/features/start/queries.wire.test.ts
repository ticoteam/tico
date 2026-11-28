import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import { finishGithub, githubAuthorizeLink, githubQuery, replaceGithubKey } from './queries';

/* What the typed GitHub App calls (operation, src/api/client.ts) put on the wire: the same method, URL and body the
   hand-built `api` calls sent, but for the writes whose spec takes no body. */

const ok = (body: unknown) => new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });

let sent: { method: string; url: string; body: unknown; key: string | null }[];
let answer: () => unknown;

beforeEach(() => {
  sent = [];
  answer = () => ({});
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const body = typeof init?.body === 'string' ? JSON.parse(init.body) : (init?.body ?? null);
    sent.push({ method: init?.method ?? 'GET', url, body, key: new Headers(init?.headers).get('Idempotency-Key') });
    return ok(answer());
  });
});
afterEach(() => {
  queryClient.clear();
  vi.unstubAllGlobals();
});

describe('GitHub App calls by operation', () => {
  it('reads the App and its link, and sends finish with its state', async () => {
    answer = () => ({ connected: false });
    await queryClient.fetchQuery(githubQuery);
    await githubAuthorizeLink();
    await finishGithub('s1');
    expect(sent.map(({ key: _key, ...s }) => s)).toEqual([
      { method: 'GET', url: '/api/v2/github/app', body: null },
      { method: 'GET', url: '/api/v2/github/app/authorize-link', body: null },
      { method: 'POST', url: '/api/v2/github/app/finish', body: { state: 's1' } },
    ]);
  });

  it('sends a write the spec gives no body with none (the handler reads none)', async () => {
    answer = () => ({ replaced: true });
    await replaceGithubKey();
    expect(sent).toEqual([{ method: 'POST', url: '/api/v2/github/app/replace-lost-key', body: null, key: expect.any(String) }]);
  });
});
