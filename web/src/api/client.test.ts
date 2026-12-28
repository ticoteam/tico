import { afterEach, beforeEach, describe, expect, expectTypeOf, it, vi } from 'vitest';
import { api, ApiError, forgetTagged, operation, type OperationAnswer, RETRY_FOR_MS } from './client';
import type { Group, SkillProposalResult } from './schema';

// The proxies' answer while the server restarts (backend/caddy_assets.py HOLD_BODY).
const starting = () => new Response('Tico is starting. Try again in a few seconds.', { status: 503, headers: { 'Retry-After': '5' } });
const ok = (body: unknown) => new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });

let answers: (() => Response | Promise<Response>)[];
let keys: (string | null)[];
let tags: (string | null)[];
let sent: { url: string; method: string; body: unknown }[];

beforeEach(() => {
  vi.useFakeTimers();
  keys = [];
  tags = [];
  sent = [];
  forgetTagged();
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    keys.push(new Headers(init?.headers).get('Idempotency-Key'));
    tags.push(new Headers(init?.headers).get('If-None-Match'));
    sent.push({ url, method: init?.method ?? 'GET', body: typeof init?.body === 'string' ? JSON.parse(init.body) : init?.body });
    const next = answers.length > 1 ? answers.shift() : answers[0];
    return (next as () => Response)();
  });
});
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe('the client through a restart', () => {
  it('sends a read again after "Tico is starting" and answers with what came back', async () => {
    answers = [starting, starting, () => ok({ id: 't1' })];
    const read = api.get<{ id: string }>('/api/v2/tasks/t1');
    await vi.advanceTimersByTimeAsync(13_000);
    await expect(read).resolves.toEqual({ id: 't1' });
    expect(keys).toHaveLength(3);
  });

  it.each([502, 504])('sends a read again after a %i gateway error', async (status) => {
    answers = [() => new Response('Gateway error', { status }), () => ok({ id: 't1' })];
    const read = api.get<{ id: string }>('/api/v2/tasks/t1');
    await Promise.all([expect(read).resolves.toEqual({ id: 't1' }), vi.advanceTimersByTimeAsync(700)]);
    expect(keys).toHaveLength(2);
  });

  it('adds jitter to 502/503 retry waits so concurrent requests do not retry in lockstep', async () => {
    const rand = vi.spyOn(Math, 'random').mockReturnValue(1);
    try {
      answers = [() => new Response('Gateway error', { status: 502 }), () => ok({ id: 't1' })];
      const read = api.get<{ id: string }>('/api/v2/tasks/t1');
      // 500ms * 1.25 = 625ms: must not fire at 500ms
      await vi.advanceTimersByTimeAsync(500);
      expect(keys).toHaveLength(1);
      await vi.advanceTimersByTimeAsync(125);
      await expect(read).resolves.toEqual({ id: 't1' });
      expect(keys).toHaveLength(2);
    } finally {
      rand.mockRestore();
    }
  });

  it('reports a 502 gateway error after the first keyed write', async () => {
    answers = [() => new Response('Bad Gateway', { status: 502 }), () => ok({})];
    const sent = api.post('/api/v2/tasks', { title: 'New' }, { idempotencyKey: 'k1' });
    await Promise.all([expect(sent).rejects.toMatchObject({ status: 502 }), vi.advanceTimersByTimeAsync(500)]);
    expect(keys).toEqual(['k1']);
  });

  it('sends a keyed write again under the same Idempotency-Key, also after a dropped connection', async () => {
    answers = [
      () => {
        throw new TypeError('Failed to fetch');
      },
      starting,
      () => ok({ done: true }),
    ];
    const sent = api.post('/api/v2/tasks/t1/asks/r1/ok', { shown_hash: 'h' }, { idempotencyKey: 'k1' });
    await vi.advanceTimersByTimeAsync(10_000);
    await expect(sent).resolves.toEqual({ done: true });
    expect(keys).toEqual(['k1', 'k1', 'k1']);
  });

  it('gives up after about a minute of restarts, saying so plainly', async () => {
    answers = [starting];
    const read = api.get('/api/v2/tasks/t1');
    const failed = expect(read).rejects.toMatchObject({ status: 503, code: 'starting', retryable: true });
    await vi.advanceTimersByTimeAsync(RETRY_FOR_MS + 10_000);
    await failed;
    await expect(read).rejects.toThrow(/did not come back in time/);
    expect(keys.length).toBeGreaterThan(5);
    expect(keys.length).toBeLessThanOrEqual(RETRY_FOR_MS / 5_000 + 1);
  });

  // backend/fair_share.py's refusal: the wait in the header, and beside the code.
  const limited = (after: number | null) => () =>
    new Response(JSON.stringify({ error: { code: 'rate_limited', detail: 'Too many requests', retryable: true, ...(after && { retry_after: after }) } }), {
      status: 429,
      headers: { 'Content-Type': 'application/json', ...(after && { 'Retry-After': String(after) }) },
    });

  it('sends a read and a keyed write again after a 429, no sooner than its Retry-After', async () => {
    answers = [limited(20), () => ok({ id: 't1' })];
    const read = api.get<{ id: string }>('/api/v2/tasks/t1');
    await vi.advanceTimersByTimeAsync(19_999);
    expect(keys).toHaveLength(1);
    await vi.advanceTimersByTimeAsync(5_001); // the 25% spread
    await expect(read).resolves.toEqual({ id: 't1' });
    expect(keys).toHaveLength(2);
    answers = [limited(1), () => ok({ done: true })];
    keys = [];
    const write = api.post('/api/v2/tasks', { title: 'New' }, { idempotencyKey: 'k1' });
    await vi.advanceTimersByTimeAsync(1_250);
    await expect(write).resolves.toEqual({ done: true });
    expect(keys).toEqual(['k1', 'k1']);
  });

  it('waits out nearly the whole minute when the 429 says so, whatever the spread', async () => {
    const rand = vi.spyOn(Math, 'random').mockReturnValue(1);
    try {
      answers = [limited(59), () => ok({ id: 't1' })];
      const read = api.get<{ id: string }>('/api/v2/tasks/t1');
      await vi.advanceTimersByTimeAsync(RETRY_FOR_MS);
      await expect(read).resolves.toEqual({ id: 't1' });
    } finally {
      rand.mockRestore();
    }
  });

  it.each([
    ['says no wait', null],
    ['waits longer than the minute', 3_600],
  ])('reports a 429 at once when it %s', async (_name, after) => {
    answers = [limited(after), () => ok({})];
    await expect(api.get('/api/v2/tasks/t1')).rejects.toMatchObject({ status: 429, code: 'rate_limited', message: 'Too many requests' });
    expect(keys).toHaveLength(1);
  });

  it('gives a 429 up after a minute with the server’s own words, and sends an unkeyed write or a once read one time', async () => {
    answers = [limited(5)];
    const read = expect(api.get('/api/v2/tasks/t1')).rejects.toMatchObject({ status: 429, message: 'Too many requests' });
    await vi.advanceTimersByTimeAsync(RETRY_FOR_MS + 10_000);
    await read;
    expect(keys.length).toBeGreaterThan(5);
    keys = [];
    await expect(api.post('/api/v2/tasks', { title: 'New' })).rejects.toMatchObject({ status: 429 });
    await expect(api.get('/api/v2/me', { once: true })).rejects.toMatchObject({ status: 429 });
    expect(keys).toHaveLength(2);
  });

  it('sends a write without a key once: it may have landed', async () => {
    answers = [starting, () => ok({})];
    const sent = api.post('/api/v2/tasks', { title: 'New' });
    const failed = expect(sent).rejects.toBeInstanceOf(ApiError);
    await vi.advanceTimersByTimeAsync(10_000);
    await failed;
    expect(keys).toHaveLength(1);
  });

  it('does not wait on a stopped company or on a refusal', async () => {
    answers = [() => new Response('This Tico company is stopped.', { status: 503 })];
    await expect(api.get('/api/v2/me')).rejects.toMatchObject({ code: 'stopped', retryable: false });
    answers = [() => new Response(JSON.stringify({ error: { code: 'task_changed', detail: 'Changed' } }), { status: 409 })];
    await expect(api.post('/api/v2/tasks/t1/asks/r1/ok', {}, { idempotencyKey: 'k2' })).rejects.toMatchObject({ code: 'task_changed' });
    expect(keys).toHaveLength(2);
  });

  it("reads the task engine's flat refusal: its code, its words and what it carries", async () => {
    // backend/request_guard.py sends a `task_*` refusal flat, the code beside its detail, not in an `error` object.
    const approval = { document: true, visit_id: 'v4', file_id: 'f9', version: 2 };
    const body = { error: 'task_changed', detail: 'A newer version is submitted. Look again.', retryable: false, approval };
    answers = [() => new Response(JSON.stringify(body), { status: 409, statusText: 'Conflict' })];
    await expect(api.post('/api/v2/tasks/t1/asks/r1/answer', {}, { idempotencyKey: 'k3' })).rejects.toMatchObject({
      status: 409,
      code: 'task_changed',
      message: 'A newer version is submitted. Look again.',
      retryable: false,
      extra: { approval },
    });
  });

  it('reports an unavailable stored file after the first read', async () => {
    answers = [
      () => new Response(JSON.stringify({ error: { code: 'blob_storage', detail: 'Stored file is unavailable', retryable: true } }), { status: 503 }),
      () => ok({}),
    ];
    await expect(api.get('/api/v2/files/f1/versions/1')).rejects.toMatchObject({ status: 503, code: 'blob_storage' });
    expect(keys).toHaveLength(1);
    expect(vi.getTimerCount()).toBe(0);
  });

  it('stops waiting when the read is called off', async () => {
    answers = [starting];
    const stop = new AbortController();
    const read = api.get('/api/v2/tasks/t1', { signal: stop.signal });
    const called = expect(read).rejects.toMatchObject({ name: 'AbortError' });
    await vi.advanceTimersByTimeAsync(0);
    stop.abort();
    await called;
    await vi.advanceTimersByTimeAsync(RETRY_FOR_MS);
    expect(keys).toHaveLength(1);
  });
});

describe('typed operations (operation)', () => {
  const group: Group = { id: 'g 1', name: 'Sales', order: 1, parent: '', people: ['lee'], bots: [], bot_slugs: [] };

  it('fills the path, sends the body and keeps the caller\'s Idempotency-Key through a restart', async () => {
    answers = [starting, () => ok(group)];
    const saved = operation('PATCH /api/v2/groups/{gid}', { path: { gid: 'g 1' }, body: { lead: 'person:lee' } }, { idempotencyKey: 'k1' });
    await vi.advanceTimersByTimeAsync(10_000);
    await expect(saved).resolves.toEqual(group);
    expect(sent).toEqual([
      { url: '/api/v2/groups/g%201', method: 'PATCH', body: { lead: 'person:lee' } },
      { url: '/api/v2/groups/g%201', method: 'PATCH', body: { lead: 'person:lee' } },
    ]);
    expect(keys).toEqual(['k1', 'k1']);
  });

  it('reads with no input, and writes the query from what is set, in order', async () => {
    answers = [() => ok([group])];
    await expect(operation('GET /api/v2/groups')).resolves.toEqual([group]);
    answers = [() => ok({})];
    await operation('GET /api/v2/bots/{bot}/rules', { path: { bot: 'bot:a/b' }, query: { external_cursor: 'c 1', limit: 5, internal_cursor: null } });
    expect(sent.map((s) => s.url)).toEqual(['/api/v2/groups', '/api/v2/bots/bot%3Aa%2Fb/rules?external_cursor=c+1&limit=5']);
    expect(keys).toEqual([null, null]);
  });

  it('sends a route whose body is optional without one', async () => {
    answers = [() => ok({ deleted: true })];
    await operation('DELETE /api/v2/automations/{aid}', { path: { aid: 'a1' } }, { idempotencyKey: 'k3' });
    expect(sent).toEqual([{ url: '/api/v2/automations/a1', method: 'DELETE', body: null }]);
    expect(keys).toEqual(['k3']);
  });

  it('stops when its read is called off', async () => {
    answers = [starting];
    const stop = new AbortController();
    const read = operation('GET /api/v2/groups', {}, { signal: stop.signal });
    const called = expect(read).rejects.toMatchObject({ name: 'AbortError' });
    await vi.advanceTimersByTimeAsync(0);
    stop.abort();
    await called;
    expect(sent).toHaveLength(1);
  });

  it('refuses at build time a call the API does not have (tsc runs this file)', () => {
    // Each line below is a compile error under `npm run typecheck`; at run time none of them is sent.
    const never = () => {
      // @ts-expect-error: no such path
      void operation('GET /api/v2/groupz', {});
      // @ts-expect-error: the path is PATCH, not PUT
      void operation('PUT /api/v2/groups/{gid}', { path: { gid: 'g1' }, body: {} });
      // @ts-expect-error: the path needs its gid
      void operation('PATCH /api/v2/groups/{gid}', { body: { lead: 'person:lee' } });
      // @ts-expect-error: GroupUpdate has no `leader`
      void operation('PATCH /api/v2/groups/{gid}', { path: { gid: 'g1' }, body: { leader: 'person:lee' } });
      // @ts-expect-error: `limit` is a number
      void operation('GET /api/v2/bots/{bot}/rules', { path: { bot: 'a' }, query: { limit: 'five' } });
      // @ts-expect-error: a read takes no body
      void operation('GET /api/v2/groups', { body: { name: 'x' } });
      // @ts-expect-error: an event stream is read by src/live, not as one JSON answer
      void operation('GET /api/v2/events', {});
      // @ts-expect-error: file bytes are not JSON or text
      void operation('GET /api/v2/files/{fid}/versions/{number}', { path: { fid: 'f1', number: 1 } });
      const either = 'GET /api/v2/groups' as 'GET /api/v2/groups' | 'PATCH /api/v2/groups/{gid}';
      // @ts-expect-error: one call names one operation, or PATCH's input could go out as a GET
      void operation(either, { path: { gid: 'g1' }, body: { lead: '' } });
      void (async () => {
        const groups = await operation('GET /api/v2/groups');
        // @ts-expect-error: the answer is a list of Group, which has no `title`
        void groups[0]?.title;
      })();
    };
    expect(typeof never).toBe('function');
    // A 201 answer is the spec's (a proposal answers the proposal it made), not void.
    expectTypeOf<OperationAnswer<'POST /api/v2/skills/proposals'>>().toEqualTypeOf<SkillProposalResult>();
    // A team chart change answers the whole Group, its bots' labels and its lead included.
    expectTypeOf<OperationAnswer<'PATCH /api/v2/groups/{gid}'>>().toEqualTypeOf<Group>();
    expectTypeOf<Group['lead']>().toEqualTypeOf<string | undefined>();
  });
});

describe('tagged reads (If-None-Match)', () => {
  const tagged = (body: unknown, etag: string) => new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json', ETag: etag } });
  const unchanged = () => new Response(null, { status: 304 });

  it('sends the kept tag and answers a 304 with its own copy of the kept answer', async () => {
    answers = [() => tagged({ people: [{ id: 'ana' }] }, '"j1"'), unchanged, unchanged];
    const first = await api.get<{ people: { id: string }[] }>('/api/v2/org');
    first.people.push({ id: 'changed by a caller' });
    const second = await api.get<{ people: { id: string }[] }>('/api/v2/org');
    const third = await api.get<{ people: { id: string }[] }>('/api/v2/org');
    expect(second).toEqual({ people: [{ id: 'ana' }] });
    expect(third).not.toBe(second);
    expect(tags).toEqual([null, '"j1"', '"j1"']);
  });

  it('keeps a new answer under its new tag, and never tags a write or another URL', async () => {
    answers = [() => tagged({ n: 1 }, '"a"'), () => tagged({ n: 2 }, '"b"'), unchanged, () => ok({}), () => ok({})];
    await api.get('/api/v2/org');
    await expect(api.get('/api/v2/org')).resolves.toEqual({ n: 2 });
    await expect(api.get('/api/v2/org')).resolves.toEqual({ n: 2 });
    await api.post('/api/v2/org', {});
    await api.get('/api/v2/org?can=write');
    expect(tags).toEqual([null, '"a"', '"b"', null, null]);
  });

  it('forgets every kept answer on a sign-out and on a 401', async () => {
    answers = [() => tagged({ n: 1 }, '"a"'), () => tagged({ n: 1 }, '"a"'), () => new Response('{}', { status: 401 }), () => tagged({ n: 1 }, '"a"')];
    await api.get('/api/v2/org');
    forgetTagged();
    await api.get('/api/v2/org');
    await expect(api.get('/api/v2/org')).rejects.toMatchObject({ status: 401 });
    await api.get('/api/v2/org');
    expect(tags).toEqual([null, null, '"a"', null]);
  });

  it("keeps a 304's newer tag for the same answer, so the next read sends it", async () => {
    const moved = () => new Response(null, { status: 304, headers: { ETag: 'W/"f2.c1"' } });
    answers = [() => tagged({ tasks: [] }, 'W/"f1.c1"'), moved, unchanged, unchanged];
    await api.get('/api/v2/tasks');
    await expect(api.get('/api/v2/tasks')).resolves.toEqual({ tasks: [] });
    await expect(api.get('/api/v2/tasks')).resolves.toEqual({ tasks: [] });
    await api.get('/api/v2/tasks');
    expect(tags).toEqual([null, 'W/"f1.c1"', 'W/"f2.c1"', 'W/"f2.c1"']);
  });

  it('keeps an answer as big as a full task board', async () => {
    const board = { tasks: 'x'.repeat(2_500_000) };
    answers = [() => tagged(board, '"big"'), unchanged];
    await api.get('/api/v2/tasks');
    await expect(api.get('/api/v2/tasks')).resolves.toEqual(board);
    expect(tags).toEqual([null, '"big"']);
  });

  it('keeps no answer that lands after a sign-out', async () => {
    let land!: (res: Response) => void;
    answers = [() => tagged({ n: 1 }, '"a"'), () => new Promise<Response>((done) => (land = done)), () => tagged({ n: 2 }, '"b"')];
    await api.get('/api/v2/org');
    const late = api.get('/api/v2/org');
    await vi.advanceTimersByTimeAsync(0);
    forgetTagged();
    land(new Response(null, { status: 304, headers: { ETag: '"a"' } }));
    await expect(late).resolves.toEqual({ n: 1 });
    await api.get('/api/v2/org');
    expect(tags).toEqual([null, '"a"', null]);
  });
});
