import { afterEach, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import { addWebhook, fileQuery, fileVersionsQuery, rotateWebhookSecret, signFile } from './queries';

/* FV-17 bug 7: a signing the server refuses because the file changed meanwhile (409) reads the file's own view again,
   not just its version list, so the page stops offering to sign what is no longer there. Made-up files only. */

afterEach(() => {
  queryClient.clear();
  vi.unstubAllGlobals();
});

it('reads the file and its versions again when the signing is refused as stale', async () => {
  vi.stubGlobal('fetch', async () =>
    new Response(JSON.stringify({ error: { code: 'stale_version', message: 'The file changed meanwhile' } }), { status: 409, headers: { 'Content-Type': 'application/json' } }),
  );
  queryClient.setQueryData(fileQuery('f1').queryKey, { id: 'f1', version: 2 } as never);
  queryClient.setQueryData(fileVersionsQuery('f1').queryKey, []);
  await expect(signFile('f1', 1, 'contract.pdf', new Uint8Array([37, 80, 68, 70]), [])).rejects.toBeTruthy();
  expect(queryClient.getQueryState(fileQuery('f1').queryKey)?.isInvalidated).toBe(true);
  expect(queryClient.getQueryState(fileVersionsQuery('f1').queryKey)?.isInvalidated).toBe(true);
});

it('hands back the secret a webhook create or rotate answers once, and refuses a replay’s missing one', async () => {
  const sent: string[] = [];
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    sent.push(`${init?.method} ${url}`);
    const webhook = url.endsWith('/rotate') ? { id: 'h1', replayed: true } : { id: 'h1', secret: 'whsec_1', replayed: false };
    return new Response(JSON.stringify({ webhook }), { status: 200, headers: { 'Content-Type': 'application/json' } });
  });
  await expect(addWebhook({ name: 'Ops', url: 'https://example.test/hook', events: ['task.created'] })).resolves.toEqual({ id: 'h1', secret: 'whsec_1' });
  await expect(rotateWebhookSecret('h1')).rejects.toThrow('lost on the way');
  expect(sent).toEqual(['POST /api/v2/webhooks', 'POST /api/v2/webhooks/h1/rotate']);
});
