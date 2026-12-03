import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { signedIn } from './queries';

/* What the typed sign-in check (operation, src/api/client.ts) puts on the wire: the same one read of /api/v2/me the
   hand-built `api` call sent, never resent, and the same three answers from it. The download stays on `api`: its
   route is outside the v2 contract. */

let sent: { method: string; url: string }[];
let status: number;

beforeEach(() => {
  sent = [];
  status = 200;
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    sent.push({ method: init?.method ?? 'GET', url });
    if (status === 0) throw new TypeError('Failed to fetch');
    const body = status === 200 ? { id: 'human:ana' } : { title: 'Sign in', status };
    return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
  });
});
afterEach(() => vi.unstubAllGlobals());

describe('the sign-in check by operation', () => {
  it('reads /api/v2/me once: true on an answer, false on 401, null on anything else', async () => {
    await expect(signedIn()).resolves.toBe(true);
    status = 401;
    await expect(signedIn()).resolves.toBe(false);
    status = 503;
    await expect(signedIn()).resolves.toBe(null);
    status = 0;
    await expect(signedIn()).resolves.toBe(null);
    expect(sent).toEqual(Array.from({ length: 4 }, () => ({ method: 'GET', url: '/api/v2/me' })));
  });
});
