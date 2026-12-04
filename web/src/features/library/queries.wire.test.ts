import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import {
  acceptQuote,
  addMailboxAccess,
  addressGrantsQuery,
  addTicoAddress,
  addWebhook,
  allMessagesQuery,
  archiveDoc,
  archiveToolGuide,
  cancelLetter,
  cancelNumberRequest,
  changePage,
  changePagePin,
  contactThreadsQuery,
  createDoc,
  deleteWebsite,
  docQuery,
  docsListQuery,
  docsSearchQuery,
  docVersionQuery,
  externalDocAtQuery,
  fileQuery,
  fileSearchQuery,
  filesQuery,
  fileVersionsQuery,
  inboxesQuery,
  inboxMessagesQuery,
  letterGrantsQuery,
  lettersQuery,
  mailboxSendsQuery,
  pagesListQuery,
  pagesSearchQuery,
  readCode,
  readMessage,
  removeAccount,
  removeMailboxAccess,
  rotateWebhookSecret,
  saveDoc,
  saveSignature,
  saveToolGuide,
  setAccountAccess,
  setAddressGrant,
  setLetterGrant,
  setMailboxLevel,
  setWebhookOn,
  shareMailbox,
  sourceDocsQuery,
  stopMailbox,
  tagFile,
  toolGuidesQuery,
  toolsQuery,
  uploadFile,
  webhookSendsQuery,
} from './queries';

/* What the typed Library calls (operation, src/api/client.ts) put on the wire: the same method, URL, body and
   Idempotency-Key the hand-built `api` calls sent before them, path parts encoded once. A query is now written by
   URLSearchParams, so a space is `+` and a comma `%2C` where encodeURIComponent wrote `%20` and `,`; an empty filter or
   cursor is still left out. One change is on purpose: a letter's cancel, a mailbox's share and a phone request's cancel
   send no body (their spec takes none and their handlers read none), where `{}` went before. */

const ok = (body: unknown) => new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });

let sent: { method: string; url: string; body: unknown; key: string | null; type: string | null }[];
let answer: (url: string, method: string) => unknown;

beforeEach(() => {
  sent = [];
  answer = () => ({});
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET';
    const body = typeof init?.body === 'string' ? JSON.parse(init.body) : (init?.body ?? null);
    sent.push({ method, url, body, key: new Headers(init?.headers).get('Idempotency-Key'), type: new Headers(init?.headers).get('Content-Type') });
    return ok(answer(url, method));
  });
});
afterEach(() => {
  queryClient.clear();
  vi.unstubAllGlobals();
});

const urls = () => sent.map((s) => `${s.method} ${s.url}`);
const writes = () => sent.filter((s) => s.method !== 'GET').map(({ key: _key, type: _type, ...s }) => s);
const keyed = () => sent.filter((s) => s.method !== 'GET').every((s) => !!s.key);

describe('docs by operation', () => {
  it('reads the list (no cursor on the first page), a doc, a version, a source and an outside doc at a revision', async () => {
    answer = () => ({ docs: [], results: [], next_cursor: null, doc: {}, version: {} });
    await queryClient.fetchInfiniteQuery(docsListQuery);
    await queryClient.fetchQuery(docQuery('d/1'));
    await queryClient.fetchQuery(docVersionQuery('d/1', 3));
    await queryClient.fetchInfiniteQuery(sourceDocsQuery('s 1'));
    await queryClient.fetchQuery(externalDocAtQuery('x/1', 'r 2'));
    await queryClient.fetchQuery(docsSearchQuery('price list'));
    expect(urls()).toEqual([
      'GET /api/v2/docs?limit=200',
      'GET /api/v2/docs/d%2F1',
      'GET /api/v2/docs/d%2F1/versions/3',
      'GET /api/v2/doc-sources/s%201/documents?limit=200',
      'GET /api/v2/docs/external/x%2F1?revision=r+2',
      'GET /api/v2/docs/search?q=price+list&limit=30',
    ]);
  });

  it('creates, saves and archives a doc with their bodies and keys', async () => {
    answer = () => ({ doc: { id: 'd1', version: 2 } });
    await createDoc({ title: 'Plan', body: 'Text' });
    await saveDoc('d/1', { version: 1, title: 'Plan 2' });
    await archiveDoc('d/1', 2, true);
    expect(writes()).toEqual([
      { method: 'POST', url: '/api/v2/docs', body: { title: 'Plan', body: 'Text', path: null } },
      { method: 'PATCH', url: '/api/v2/docs/d%2F1', body: { version: 1, title: 'Plan 2' } },
      { method: 'PATCH', url: '/api/v2/docs/d%2F1', body: { version: 2, archived: true } },
    ]);
    expect(keyed()).toBe(true);
  });
});

describe('files by operation', () => {
  it('leaves an empty kind, tag and cursor out, as the old query builder did', async () => {
    answer = () => ({ files: [], results: [], versions: [], has_more: false, file: { id: 'f1' } });
    await queryClient.fetchInfiniteQuery(filesQuery('', ''));
    await queryClient.fetchInfiniteQuery(filesQuery('image', 'q3 plan'));
    await queryClient.fetchQuery(fileSearchQuery('board deck'));
    await queryClient.fetchQuery(fileQuery('f/1'));
    await queryClient.fetchQuery(fileVersionsQuery('f/1'));
    expect(urls()).toEqual([
      'GET /api/v2/files?limit=100',
      'GET /api/v2/files?limit=100&kind=image&tag=q3+plan',
      'GET /api/v2/files/search?q=board+deck&limit=50',
      'GET /api/v2/files/f%2F1/info',
      'GET /api/v2/files/f%2F1/versions',
    ]);
  });

  it('tags a file and saves a signature, each with its key', async () => {
    answer = () => ({ file: 'f1', tags: [], signature: { image: 'data:', updated_at: '2026-11-29T10:00:00Z' } });
    await tagFile('f/1', 'legal', true);
    await tagFile('f/1', 'legal', false);
    await saveSignature('data:image/png;base64,AA');
    expect(writes()).toEqual([
      { method: 'POST', url: '/api/v2/files/f%2F1/tags', body: { add: ['legal'] } },
      { method: 'POST', url: '/api/v2/files/f%2F1/tags', body: { remove: ['legal'] } },
      { method: 'PUT', url: '/api/v2/me/signature', body: { image: 'data:image/png;base64,AA' } },
    ]);
    expect(keyed()).toBe(true);
  });
});

describe('a task upload by operation', () => {
  it('sends the file as a form, with no JSON type, and a key', async () => {
    answer = () => ({ file: { id: 'f1' } });
    const file = new File(['# Plan'], 'plan.md', { type: 'text/markdown' });
    await uploadFile('t/1', file);
    const [only] = sent;
    expect(only?.method).toBe('POST');
    expect(only?.url).toBe('/api/v2/tasks/t%2F1/files');
    expect(only?.body).toBeInstanceOf(FormData);
    expect(only?.body instanceof FormData && (only.body.get('file') as File | null)?.name).toBe('plan.md');
    expect(only?.key).toBeTruthy();
    expect(only?.type).toBeNull();
  });
});

describe('pages by operation', () => {
  it('lists and searches with the filters in the same order, unset ones left out', async () => {
    answer = () => ({ pages: [], results: [], next_cursor: null });
    await queryClient.fetchInfiniteQuery(pagesListQuery({}));
    await queryClient.fetchInfiniteQuery(pagesListQuery({ writer: 'bot:scout', kind: 'live', stale: true, tag: 'q3', archived: true }));
    await queryClient.fetchQuery(pagesSearchQuery({ q: 'launch plan', linked: 'task:1' }));
    expect(urls()).toEqual([
      'GET /api/v2/pages',
      'GET /api/v2/pages?writer=bot%3Ascout&page_kind=live&stale=true&tag=q3&archived=true',
      'GET /api/v2/files/search?linked=task%3A1&q=launch+plan&kind=page&limit=50',
    ]);
  });

  it('archives a page, pins it and takes the pin off', async () => {
    answer = () => ({});
    await changePage('p/1', { archived: true });
    await changePagePin('p/1', 'bot:scout');
    await changePagePin('p/1', 'bot:scout', 'pin 1');
    expect(writes()).toEqual([
      { method: 'PATCH', url: '/api/v2/pages/p%2F1', body: { archived: true } },
      { method: 'POST', url: '/api/v2/pins', body: { place: 'bot:scout', item: 'page:p/1', size: 'small' } },
      { method: 'DELETE', url: '/api/v2/pins/pin%201', body: null },
    ]);
    expect(keyed()).toBe(true);
  });
});

describe('tools and guides by operation', () => {
  it('reads every page of the index and of the guides by their cursors', async () => {
    let n = 0;
    answer = (url) => {
      n += 1;
      if (url.startsWith('/api/v2/tool-index')) return { rows: [], next: n === 1 ? 'c 2' : null };
      return { tool_guides: [], next: url.includes('cursor') ? null : 'g/2' };
    };
    await queryClient.fetchQuery(toolsQuery);
    await queryClient.fetchQuery(toolGuidesQuery);
    expect(urls()).toEqual([
      'GET /api/v2/tool-index?limit=200',
      'GET /api/v2/tool-index?limit=200&cursor=c+2',
      'GET /api/v2/tool-guides',
      'GET /api/v2/tool-guides?cursor=g%2F2',
    ]);
  });

  it('saves and archives a guide, removes a website account, its access and the website', async () => {
    answer = () => ({ slug: 'gh' });
    await saveToolGuide('gh', { summary: 'GitHub' });
    await archiveToolGuide('gh');
    await removeAccount('w/1', 'a 1');
    await setAccountAccess('w/1', 'a 1', 'human:ana', true);
    await deleteWebsite('w/1');
    expect(writes()).toEqual([
      { method: 'PUT', url: '/api/v2/tool-guides/gh', body: { summary: 'GitHub' } },
      { method: 'DELETE', url: '/api/v2/tool-guides/gh', body: null },
      { method: 'DELETE', url: '/api/v2/website-tools/w%2F1/accounts/a%201', body: null },
      { method: 'PUT', url: '/api/v2/website-tools/w%2F1/accounts/a%201/access/human%3Aana', body: { on: true } },
      { method: 'DELETE', url: '/api/v2/website-tools/w%2F1', body: null },
    ]);
  });
});

describe('mailboxes by operation', () => {
  const detail = { mailbox: { id: 'm1', kind: 'personal' }, accesses: [], candidates: [] };

  it('grants, changes, takes away and shares, each answering the mailbox; a share sends no body', async () => {
    answer = () => detail;
    await addMailboxAccess('m/1', 'bot', 'bot:scout', 'read');
    await setMailboxLevel('m/1', 'x 1', 'read_write');
    await removeMailboxAccess('m/1', 'x 1');
    await shareMailbox('m/1');
    await stopMailbox('m/1');
    expect(writes()).toEqual([
      { method: 'POST', url: '/api/v2/mailboxes/m%2F1/accesses', body: { grantee_type: 'bot', grantee_id: 'bot:scout', level: 'read' } },
      { method: 'PATCH', url: '/api/v2/mailboxes/m%2F1/accesses/x%201', body: { level: 'read_write' } },
      { method: 'DELETE', url: '/api/v2/mailboxes/m%2F1/accesses/x%201', body: null },
      { method: 'POST', url: '/api/v2/mailboxes/m%2F1/share', body: null },
      { method: 'DELETE', url: '/api/v2/mailboxes/m%2F1', body: null },
    ]);
  });

  it('reads a mailbox’s sends a page at a time', async () => {
    answer = () => ({ items: [], next_cursor: null });
    await queryClient.fetchInfiniteQuery(mailboxSendsQuery('ana@example.test'));
    expect(urls()).toEqual(['GET /api/v2/email/sends?mailbox=ana%40example.test']);
  });
});

describe('Tico addresses and numbers by operation', () => {
  it('reads inboxes, an inbox’s messages, every message by filter, a message and its code', async () => {
    answer = (url) => (url.endsWith('/code') ? { code: '123456', untrusted: true } : { inboxes: [], messages: [], next: null, text: '' });
    await queryClient.fetchQuery(inboxesQuery);
    await queryClient.fetchQuery(inboxMessagesQuery('i 1'));
    await queryClient.fetchInfiniteQuery(allMessagesQuery({}));
    await queryClient.fetchInfiniteQuery(allMessagesQuery({ inboxes: ['i1', 'i2'], kind: 'sms', q: '  bank  ', has_code: true, spam: true }));
    await readMessage('m/1');
    await readMessage('m/1', 4096);
    await expect(readCode('m/1')).resolves.toBe('123456');
    expect(urls()).toEqual([
      'GET /api/v2/inbound/inboxes',
      'GET /api/v2/inbound/messages?inbox_ids=i+1&limit=20',
      'GET /api/v2/inbound/messages?limit=50',
      'GET /api/v2/inbound/messages?limit=50&inbox_ids=i1%2Ci2&kind=sms&q=bank&has_code=true&spam=true',
      'GET /api/v2/inbound/messages/m%2F1',
      'GET /api/v2/inbound/messages/m%2F1?offset=4096',
      'GET /api/v2/inbound/messages/m%2F1/code',
    ]);
  });

  it('adds an address (its id from the answer), accepts a quote and cancels a request with no body', async () => {
    answer = (_url, method) => (method === 'POST' ? { inbox_id: 'i9', name: 'Desk' } : { inboxes: [], phone_requests: [] });
    await expect(addTicoAddress('Desk')).resolves.toBe('i9');
    await acceptQuote('r/1', 1_500_000);
    await cancelNumberRequest('r/1');
    expect(writes()).toEqual([
      { method: 'POST', url: '/api/v2/inbound/inboxes', body: { kind: 'email', name: 'Desk' } },
      { method: 'POST', url: '/api/v2/inbound/phone-requests/r%2F1/accept', body: { price_micros: 1_500_000 } },
      { method: 'POST', url: '/api/v2/inbound/phone-requests/r%2F1/cancel', body: null },
    ]);
  });
});

describe('webhooks by operation', () => {
  it('pauses and resumes by their own routes, and reads its sends', async () => {
    answer = () => ({ items: [], webhook: { id: 'h1' } });
    await setWebhookOn('h/1', false);
    await setWebhookOn('h/1', true);
    await queryClient.fetchQuery(webhookSendsQuery('h/1'));
    expect(urls()).toEqual(['POST /api/v2/webhooks/h%2F1/pause', 'POST /api/v2/webhooks/h%2F1/resume', 'GET /api/v2/webhooks/h%2F1/sends?limit=20']);
    expect(keyed()).toBe(true);
  });

  it('hands back the secret a create or a rotate answers once, and refuses a replay’s missing one', async () => {
    answer = (url) => (url.endsWith('/rotate') ? { webhook: { id: 'h1', replayed: true } } : { webhook: { id: 'h1', secret: 'whsec_1', replayed: false } });
    await expect(addWebhook({ name: 'Ops', url: 'https://example.test/hook', events: ['task.created'] })).resolves.toEqual({ id: 'h1', secret: 'whsec_1' });
    await expect(rotateWebhookSecret('h1')).rejects.toThrow('lost on the way');
    expect(writes()).toEqual([
      { method: 'POST', url: '/api/v2/webhooks', body: { name: 'Ops', url: 'https://example.test/hook', events: ['task.created'] } },
      { method: 'POST', url: '/api/v2/webhooks/h1/rotate', body: {} },
    ]);
  });
});

describe('letters and postal grants by operation', () => {
  it('reads letters out, the grants of one address and of all of them', async () => {
    answer = () => ({ items: [], grants: [] });
    await queryClient.fetchQuery(lettersQuery);
    await queryClient.fetchQuery(addressGrantsQuery('a/1'));
    await queryClient.fetchQuery(letterGrantsQuery);
    expect(urls()).toEqual(['GET /api/v2/letters?limit=20', 'GET /api/v2/postal/addresses/a%2F1/grants?limit=50', 'GET /api/v2/postal/addresses/all/grants?limit=50']);
  });

  it('grants and takes away a reader, and cancels a letter with no body', async () => {
    answer = () => ({ items: [], grants: [] });
    await setAddressGrant('a/1', 'person', 'human:ana', true);
    await setAddressGrant('a/1', 'person', 'human:ana', false);
    await setLetterGrant('bot', 'bot:legal', true);
    await cancelLetter('l/1');
    expect(writes()).toEqual([
      { method: 'PUT', url: '/api/v2/postal/addresses/a%2F1/grants/person/human%3Aana', body: { level: 'read' } },
      { method: 'DELETE', url: '/api/v2/postal/addresses/a%2F1/grants/person/human%3Aana', body: null },
      { method: 'PUT', url: '/api/v2/postal/addresses/all/grants/bot/bot%3Alegal', body: { level: 'read' } },
      { method: 'POST', url: '/api/v2/letters/l%2F1/cancel', body: null },
    ]);
  });
});

describe('contacts by operation', () => {
  it('finds the threads that name a contact', async () => {
    answer = () => ({ hits: [] });
    await queryClient.fetchQuery(contactThreadsQuery('dana@example.test'));
    expect(urls()[0]).toBe('GET /api/v2/threads/search?q=dana%40example.test&limit=20');
  });
});
