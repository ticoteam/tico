// The client's safety rules, on the copy the starter ships: node --test clients/js/tico-client.test.mjs
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { saved, TicoApiError, TicoClient } from '../../examples/custom-frontend/tico-client.js';

const URL_ = 'https://tico.example.com';
const QUICK = { firstMs: 1, maxMs: 4 };

const json = (body, status = 200, headers = {}) =>
  new Response(status === 304 ? null : JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json', ...headers } });
const refusal = (status, code, more = {}, headers = {}) => json({ error: { code, detail: code, retryable: false, ...more } }, status, headers);

function deferred() {
  let resolve, reject;
  const promise = new Promise((yes, no) => ([resolve, reject] = [yes, no]));
  return { promise, resolve, reject };
}

async function until(done, what) {
  for (const end = Date.now() + 2000; !done(); ) {
    if (Date.now() > end) assert.fail(`never happened: ${what ?? done}`);
    await new Promise((r) => setTimeout(r, 1));
  }
}
const settle = () => new Promise((r) => setTimeout(r, 25));

function client(answer, options = {}) {
  const calls = [];
  const fetch = async (url, init) => {
    const call = { url: new URL(url), ...init };
    calls.push(call);
    return answer(call, calls.length);
  };
  const made = new TicoClient({ url: URL_, personalToken: 'tico_pt_test', fetch, requestBackoff: QUICK, streamBackoff: QUICK, ...options });
  return { tico: made, calls };
}

/** A server's stream, one connection for each time the client opens it. */
function live(options = {}) {
  const connections = [];
  const seen = { events: [], states: [], errors: [], stopped: null, snapshots: [] };
  const { tico, calls } = client((call) => {
    if (call.url.pathname !== '/api/v2/events') return options.other?.(call) ?? refusal(404, 'not_found');
    const refused = options.refuse?.(connections.length);
    if (refused) {
      connections.push(null);
      return refused;
    }
    let controller;
    const body = new ReadableStream({ start: (c) => void (controller = c) });
    call.signal.addEventListener('abort', () => {
      try {
        controller.error(call.signal.reason);
      } catch {
        // the test closed it first
      }
    });
    const raw = (text) => controller.enqueue(new TextEncoder().encode(text));
    connections.push({
      after: call.url.searchParams.get('after'),
      url: call.url,
      raw,
      ready: (seq) => raw(`event: ready\ndata: {"seq":${seq}}\n\n`),
      send: (name, seq, data = {}) => raw(`id: ${seq}\nevent: ${name}\ndata: ${JSON.stringify({ seq, ...data })}\n\n`),
      expire: () => raw('event: expired\ndata: {}\n\n'),
      drop: () => controller.close(),
    });
    return new Response(body, { status: 200 });
  }, options.client);
  const start = (more = {}) =>
    tico.subscribe({
      topics: ['tasks'],
      onSnapshot: (request) => void seen.snapshots.push(request),
      onEvent: (event) => void seen.events.push(event.seq),
      onError: (error) => void seen.errors.push(error),
      onStateChange: (state, stopped) => {
        seen.states.push(state);
        seen.stopped = stopped;
      },
      ...more,
    });
  const connection = async (n) => {
    await until(() => connections[n], `connection ${n}`);
    return connections[n];
  };
  return { tico, calls, connections, connection, seen, start };
}

// ---- sessions and the cache

test('an unchanged answer is read from the cache by its tag', async () => {
  const { tico, calls } = client((call) => (call.headers['If-None-Match'] === '"a"' ? json(null, 304) : json({ n: 1 }, 200, { ETag: '"a"' })));
  const first = await tico.get('/api/v2/org');
  first.n = 99; // each caller has its own object
  assert.deepEqual(await tico.get('/api/v2/org'), { n: 1 });
  assert.equal(calls[1].headers['If-None-Match'], '"a"');
});

test('the cache is bounded by count and by bytes', async () => {
  const answer = (call) => json({ body: 'x'.repeat(100) }, 200, { ETag: `"${call.url.pathname}"` });
  for (const cache of [{ maxEntries: 2 }, { maxBytes: 1000 }]) {
    const { tico, calls } = client(answer, { cache });
    for (const path of ['/a', '/b', '/c', '/d', '/e']) await tico.get(path);
    await tico.get('/e');
    assert.equal(calls.at(-1).headers['If-None-Match'], '"/e"');
    await tico.get('/a');
    assert.equal(calls.at(-1).headers['If-None-Match'], undefined);
  }
});

for (const [what, late] of [
  ['200', () => json({ who: 'ana' }, 200, { ETag: '"ana-2"' })],
  ['304', () => json(null, 304, { ETag: '"ana-2"' })],
]) {
  test(`a late ${what} from an ended session is dropped and never cached`, async () => {
    const slow = deferred();
    const { tico, calls } = client((_call, n) => (n === 2 ? slow.promise : json({ who: n === 1 ? 'ana' : 'bo' }, 200, { ETag: '"x"' })), {
      url: 'http://localhost:8765',
      personalToken: undefined,
    });
    tico.useLocalToken('ana');
    await tico.get('/api/v2/me');
    const inFlight = tico.get('/api/v2/me');
    tico.useLocalToken('bo');
    slow.resolve(late());
    await assert.rejects(inFlight, { code: 'session_changed' });
    assert.deepEqual(await tico.get('/api/v2/me'), { who: 'bo' });
    assert.equal(calls[2].headers['If-None-Match'], undefined);
    assert.equal(calls[2].headers.Authorization, 'Bearer bo');
  });
}

test('a late 401 does not end the session that replaced its own', async () => {
  const slow = deferred();
  const ended = [];
  const { tico } = client((_call, n) => (n === 1 ? slow.promise : refusal(401, 'identity')), {
    url: 'http://localhost:8765',
    personalToken: undefined,
    onSessionEnd: (reason) => ended.push(reason),
  });
  tico.useLocalToken('ana');
  const inFlight = tico.get('/api/v2/me');
  tico.useLocalToken('bo');
  slow.resolve(refusal(401, 'identity'));
  await assert.rejects(inFlight, { code: 'session_changed' });
  assert.equal(tico.signedIn, true);
  await assert.rejects(tico.get('/api/v2/me'), { status: 401 });
  assert.equal(tico.signedIn, false);
  assert.deepEqual(ended, ['unauthorized']);
});

test('a write waiting to be sent again is not sent under the next session', async () => {
  const { tico, calls } = client(() => refusal(503, 'busy', { retryable: true }, { 'Retry-After': '0.05' }), {
    url: 'http://localhost:8765',
    personalToken: undefined,
  });
  tico.useLocalToken('ana');
  const write = tico.post('/api/v2/tasks', { title: 'x' });
  await until(() => calls.length === 1);
  tico.useLocalToken('bo');
  await assert.rejects(write, { code: 'session_changed' });
  assert.equal(calls.length, 1);
});

test('the session never leaves for another host', async () => {
  const { tico, calls } = client(() => json({}));
  await assert.rejects(tico.get('@evil.example/api'), TypeError);
  await assert.rejects(tico.get('https://evil.example/'), TypeError);
  await tico.get('//evil.example/api');
  assert.deepEqual(calls.map((c) => c.url.host), ['tico.example.com']);
});

// ---- writes

test('a write keeps one Idempotency-Key through its retries and honors Retry-After', async () => {
  const at = [];
  const { tico, calls } = client((_call, n) => {
    at.push(Date.now());
    if (n === 1) throw new TypeError('dropped');
    return n === 2 ? refusal(503, 'busy', { retryable: true }, { 'Retry-After': '0.06' }) : json({ ok: true });
  });
  assert.deepEqual(await tico.post('/api/v2/tasks', { title: 'x' }), { ok: true });
  const keys = calls.map((c) => c.headers['Idempotency-Key']);
  assert.equal(keys.length, 3);
  assert.ok(keys[0]);
  assert.equal(new Set(keys).size, 1);
  assert.ok(at[2] - at[1] >= 55, `waited ${at[2] - at[1]} ms`);
  await tico.post('/api/v2/tasks', { title: 'x' });
  assert.notEqual(calls[3].headers['Idempotency-Key'], keys[0]);
});

test('a 429 waits as its body says when the browser hides Retry-After', async () => {
  const { tico, calls } = client((_c, n) => (n === 1 ? refusal(429, 'rate_limited', { retryable: true, retry_after: 0.02 }) : json({})));
  await tico.get('/api/v2/org');
  assert.equal(calls.length, 2);
});

test('a refusal is not sent again, and a failed write hands back its key', async () => {
  const refused = client(() => refusal(409, 'task_changed'));
  await assert.rejects(refused.tico.patch('/api/v2/tasks/t1', {}), { code: 'task_changed', status: 409 });
  assert.equal(refused.calls.length, 1);

  const down = client(() => Promise.reject(new TypeError('down')), { retryForMs: 10 });
  const error = await down.tico.post('/api/v2/tasks', {}).catch((e) => e);
  assert.ok(error instanceof TicoApiError && error.code === 'network');
  assert.equal(error.idempotencyKey, down.calls[0].headers['Idempotency-Key']);
});

test('a retryable 409 is sent again under the same key, unless the server kept it as the answer', async () => {
  const moved = client((_call, n) => (n === 1 ? refusal(409, 'moved', { retryable: true }) : json({ id: 'm1' })));
  assert.deepEqual(await moved.tico.post('/api/v2/messages', { text: 'hi' }), { id: 'm1' });
  assert.equal(moved.calls.length, 2);
  assert.equal(moved.calls[0].headers['Idempotency-Key'], moved.calls[1].headers['Idempotency-Key']);

  const kept = client(() => refusal(409, 'task_busy', { retryable: true, idempotency_refused: true }));
  await assert.rejects(kept.tico.post('/api/v2/tasks', {}), { code: 'task_busy' });
  assert.equal(kept.calls.length, 1);
});

test('saved() throws what a company rule held', () => {
  assert.deepEqual(saved({ id: 't1' }), { id: 't1' });
  assert.throws(() => saved({ held: { reason: 'Needs approval' } }), (e) => e instanceof TicoApiError && e.code === 'held' && e.message === 'Needs approval');
});

// ---- the live stream

test('topics must be named', () => {
  const { tico, calls } = live();
  const rest = { onSnapshot() {}, onEvent() {} };
  for (const topics of [undefined, null, [], [''], [' '], ['tasks', ''], 'tasks', [undefined], Array(1), ['tasks', , 'runs']]) {
    assert.throws(() => tico.subscribe({ ...rest, topics }), TypeError);
  }
  assert.equal(calls.length, 0);
});

test('a filter cannot replace the topics or the resume point, or be empty', () => {
  const { tico, calls } = live();
  const rest = { topics: ['tasks'], onSnapshot() {}, onEvent() {} };
  for (const filters of [{ topics: [] }, { topics: ['screen'] }, { after: '9' }, { conversation: '' }, { bot: [] }, { bot: Array(1) }]) {
    assert.throws(() => tico.subscribe({ ...rest, filters }), TypeError);
  }
  assert.equal(calls.length, 0);
});

test('changes wait for the first snapshot, which is retried until it loads', async () => {
  const s = live();
  let attempts = 0;
  const second = deferred();
  const sub = s.start({
    onSnapshot: () => {
      attempts += 1;
      if (attempts === 1) throw new Error('snapshot failed');
      return second.promise;
    },
  });
  const c = await s.connection(0);
  assert.equal(c.after, null);
  assert.equal(c.url.searchParams.get('topics'), 'tasks');
  c.ready(10);
  c.send('tasks', 11);
  c.send('tasks', 12);
  c.send('tasks', 13);
  await until(() => attempts === 2);
  assert.deepEqual([sub.state, sub.lastApplied, s.seen.events], ['seeding', null, []]);
  assert.equal(s.seen.errors[0].message, 'snapshot failed');
  second.resolve({ snapshotSeq: 12 });
  await until(() => sub.state === 'live');
  assert.deepEqual(s.seen.events, [13]);
  assert.equal(sub.lastApplied, 13);
  assert.deepEqual(s.seen.states, ['seeding', 'live']);
  sub.close();
});

test('cursor moves the resume point, and a reconnect keeps it over ready.seq', async () => {
  const s = live();
  const sub = s.start();
  const first = await s.connection(0);
  first.ready(10);
  first.send('tasks', 11);
  first.send('cursor', 9000);
  await until(() => sub.lastApplied === 9000);
  first.drop();
  const next = await s.connection(1);
  assert.equal(next.after, '9000');
  next.ready(9500);
  await until(() => sub.state === 'live');
  assert.equal(sub.lastApplied, 9000);
  next.send('tasks', 9200);
  await until(() => sub.lastApplied === 9200);
  assert.deepEqual(s.seen.events, [11, 9200]);
  assert.equal(s.seen.snapshots.length, 1);
  assert.deepEqual(s.seen.states, ['seeding', 'live', 'backoff', 'resuming', 'live']);
  sub.close();
});

test('a failed reset snapshot is retried on a quiet stream before it is live again', async () => {
  const s = live();
  const reasons = [];
  const sub = s.start({
    onSnapshot: ({ reason, seq }) => {
      reasons.push(`${reason} ${seq}`);
      if (reasons.length === 2 || reasons.length === 3) throw new Error('down');
    },
  });
  const c = await s.connection(0);
  c.ready(10);
  await until(() => sub.state === 'live');
  c.send('reset', 7000);
  await until(() => sub.state === 'live' && reasons.length === 4);
  assert.deepEqual(reasons, ['initial 10', 'reset 7000', 'reset 7000', 'reset 7000']);
  assert.equal(sub.lastApplied, 7000);
  assert.deepEqual(s.seen.states, ['seeding', 'live', 'resync', 'live']);
  assert.equal(s.connections.length, 1);
  sub.close();
});

test('a connection that drops while the snapshot loads loses no change', async () => {
  const s = live();
  const loading = deferred();
  const sub = s.start({ onSnapshot: () => loading.promise });
  const first = await s.connection(0);
  first.ready(10);
  first.send('tasks', 11);
  first.drop();
  const next = await s.connection(1);
  assert.equal(next.after, '10');
  next.ready(20);
  next.send('tasks', 11);
  next.send('tasks', 12);
  await settle();
  assert.equal(sub.state, 'seeding');
  loading.resolve();
  await until(() => sub.state === 'live');
  assert.deepEqual(s.seen.events, [11, 12]);
  sub.close();
});

test('a reset that comes while a snapshot loads replaces it', async () => {
  const s = live();
  const loads = [];
  const sub = s.start({
    onSnapshot: (request) => {
      const done = deferred();
      loads.push({ ...request, done });
      return done.promise;
    },
  });
  const c = await s.connection(0);
  c.ready(10);
  await until(() => loads.length === 1);
  c.send('tasks', 11);
  c.send('reset', 50);
  c.send('tasks', 51);
  await until(() => loads.length === 2);
  assert.equal(loads[0].signal.aborted, true);
  loads[0].done.resolve();
  await settle();
  assert.equal(sub.state, 'resync');
  loads[1].done.resolve();
  await until(() => sub.state === 'live');
  assert.deepEqual([s.seen.events, sub.lastApplied], [[51], 51]);
  sub.close();
});

test('a change the page fails to apply loads the page again instead of being lost', async () => {
  const s = live();
  let failed = false;
  const sub = s.start({
    onEvent: ({ seq }) => {
      if (seq === 11 && !failed) {
        failed = true;
        throw new Error('bug');
      }
      s.seen.events.push(seq);
    },
  });
  const c = await s.connection(0);
  c.ready(10);
  c.send('tasks', 11);
  c.send('tasks', 12);
  await until(() => sub.lastApplied === 12);
  assert.equal(s.seen.snapshots.at(-1).reason, 'reset');
  assert.ok(s.seen.snapshots.at(-1).seq >= 11);
  sub.close();
});

test('frames are read whole whatever pieces they arrive in', async () => {
  const s = live();
  const sub = s.start({ onEvent: (event) => void s.seen.events.push(event) });
  const c = await s.connection(0);
  c.ready(10);
  for (const piece of [': keepalive\r', '\n\r\n', 'id: 1', '1\r\nevent: ta', 'sks\r\ndata: {"id":', '"t1"}\r', '\n\r', '\n']) c.raw(piece);
  await until(() => s.seen.events.length === 1);
  assert.deepEqual(s.seen.events, [{ topic: 'tasks', seq: 11, data: { id: 't1' } }]);
  sub.close();
});

test('a connection that goes silent is opened again', async () => {
  const s = live({ client: { streamIdleMs: 20 } });
  const sub = s.start();
  (await s.connection(0)).ready(10);
  assert.equal((await s.connection(1)).after, '10');
  sub.close();
});

test('a 403 stops the stream for good; a retryable one does not', async () => {
  const stopped = live({ refuse: () => refusal(403, 'forbidden') });
  const sub = stopped.start();
  await until(() => sub.state === 'stopped');
  await settle();
  assert.equal(stopped.calls.length, 1);
  assert.deepEqual([stopped.seen.stopped, stopped.seen.errors[0].code, stopped.tico.signedIn], ['forbidden', 'forbidden', true]);

  const passing = live({ refuse: (n) => (n < 2 ? refusal(403, 'forbidden', { retryable: true }) : null) });
  const again = passing.start();
  (await passing.connection(2)).ready(10);
  await until(() => again.state === 'live');
  again.close();
});

test('a 401 and `expired` stop the stream and end the session', async () => {
  for (const how of ['unauthorized', 'expired']) {
    const ended = [];
    const s = live({
      refuse: () => (how === 'unauthorized' ? refusal(401, 'identity') : null),
      client: { onSessionEnd: (reason) => ended.push(reason) },
    });
    const sub = s.start();
    if (how === 'expired') {
      const c = await s.connection(0);
      c.ready(10);
      c.expire();
    }
    await until(() => sub.state === 'stopped');
    await settle();
    assert.deepEqual([s.calls.length, s.tico.signedIn, s.seen.stopped, ended], [1, false, 'signed-out', [how]]);
    assert.throws(() => s.start(), { code: 'signed_out' });
  }
});

test('`expired` empties the cache', async () => {
  const s = live({ other: () => json({}, 200, { ETag: '"a"' }), client: { url: 'http://localhost:8765', personalToken: undefined } });
  s.tico.useLocalToken('ana');
  await s.tico.get('/api/v2/org');
  const sub = s.start();
  const c = await s.connection(0);
  c.ready(1);
  c.expire();
  await until(() => sub.state === 'stopped');
  s.tico.useLocalToken('ana');
  await s.tico.get('/api/v2/org');
  assert.equal(s.calls.at(-1).headers['If-None-Match'], undefined);
});

test('nothing is called after close', async () => {
  const s = live();
  const sub = s.start();
  const c = await s.connection(0);
  c.ready(10);
  await until(() => sub.state === 'live');
  c.send('tasks', 11);
  sub.close();
  await settle();
  assert.deepEqual([s.seen.events, s.seen.errors, s.seen.states.at(-1), s.connections.length], [[], [], 'stopped', 1]);
});

// ---- what a server can do

test('has() reads the spec once, on the first call, and rejects an operation that only refuses', async () => {
  const spec = {
    paths: {
      '/api/v2/tasks/{task}': { parameters: [], get: { responses: { 200: {}, 404: {} } } },
      '/api/v2/computer-subscriptions': { get: { responses: { 200: {} } }, put: { responses: { 410: {}, 422: {} } } },
    },
  };
  const { tico, calls } = client((_call, n) => (n === 1 ? refusal(500, 'broken') : json(spec)));
  assert.equal(calls.length, 0);
  await assert.rejects(tico.has('GET /api/v2/tasks/{task}'), { code: 'broken' });
  const [task, renamed, read, retired, missing] = await Promise.all([
    tico.has('GET /api/v2/tasks/{task}'),
    tico.has('GET /api/v2/tasks/{tid}'),
    tico.has('GET /api/v2/computer-subscriptions'),
    tico.has('PUT /api/v2/computer-subscriptions'),
    tico.has('POST /api/v2/tasks/{task}'),
  ]);
  assert.deepEqual([task, renamed, read, retired, missing], [true, true, true, false, false]);
  assert.equal(calls.length, 2);
  await assert.rejects(tico.has('/api/v2/tasks'), TypeError);
});

// ---- browser sign-in

function browser(t, hash = '') {
  const kept = new Map();
  const page = { hash, went: [], kept };
  const globals = {
    window: {},
    document: {},
    sessionStorage: { getItem: (k) => kept.get(k) ?? null, setItem: (k, v) => void kept.set(k, v), removeItem: (k) => void kept.delete(k) },
    location: {
      origin: 'http://localhost:5173',
      pathname: '/',
      search: '',
      get hash() {
        return page.hash;
      },
      assign: (url) => void page.went.push(new URL(url)),
    },
    history: { state: null, replaceState: () => void (page.hash = '') },
  };
  for (const [name, value] of Object.entries(globals)) Object.defineProperty(globalThis, name, { value, configurable: true, writable: true });
  t.after(() => {
    for (const name of Object.keys(globals)) delete globalThis[name];
  });
  return page;
}

test('sign-in with PKCE, then sign-out', async (t) => {
  const page = browser(t);
  let verifier = '';
  const { tico, calls } = client(
    (call) => {
      if (call.url.pathname !== '/auth/token') return json({});
      verifier = JSON.parse(call.body).code_verifier;
      return json({ access_token: 'tico_st_1' });
    },
    { personalToken: undefined },
  );
  await tico.login();
  const challenge = page.went[0].searchParams.get('code_challenge');
  assert.equal(page.went[0].searchParams.get('next'), 'http://localhost:5173/');
  page.hash = '#tico_code=abc';
  assert.deepEqual(await Promise.all([tico.handleCallback(), tico.handleCallback()]), ['signed-in', 'signed-in']);
  assert.equal(calls.length, 1);
  assert.equal(page.hash, '');
  const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(verifier));
  assert.equal(Buffer.from(digest).toString('base64url'), challenge);

  assert.equal(new TicoClient({ url: URL_ }).signedIn, true); // a reload keeps it
  assert.equal(await tico.signOut(), true);
  assert.equal(calls[1].headers.Authorization, 'Bearer tico_st_1');
  assert.equal(new TicoClient({ url: URL_ }).signedIn, false);
  assert.equal(page.kept.size, 0);
});

test('a spent code starts sign-in again once, then says so', async (t) => {
  const page = browser(t);
  const { tico } = client(() => refusal(400, 'invalid_grant'), { personalToken: undefined });
  await tico.login();
  page.hash = '#tico_code=spent';
  assert.equal(await tico.handleCallback(), 'restarting');
  assert.equal(page.went.length, 2);
  page.hash = '#tico_code=spent-too';
  await assert.rejects(tico.handleCallback(), { code: 'invalid_grant' });
  assert.equal(page.went.length, 2);
  assert.equal(await tico.handleCallback(), 'none');
  await tico.login(); // and the person can try again
  assert.equal(page.went.length, 3);
});

for (const [what, answer] of [
  ['a refusal', () => refusal(400, 'invalid_grant')],
  ['a session', () => json({ access_token: 'tico_st_late' })],
  ['no answer', () => Promise.reject(new TypeError('down'))],
]) {
  test(`${what} for a code that comes after sign-out changes nothing`, async (t) => {
    const page = browser(t);
    const slow = deferred();
    const { tico } = client(() => slow.promise, { personalToken: undefined });
    await tico.login();
    page.hash = '#tico_code=abc';
    const callback = tico.handleCallback();
    await tico.signOut();
    slow.resolve(answer());
    await assert.rejects(callback, { code: 'session_changed' });
    assert.deepEqual([page.went.length, page.kept.size, tico.signedIn], [1, 0, false]);
  });
}

test('a sign-out while sign-in is being prepared stays on the page', async (t) => {
  const page = browser(t);
  const { tico } = client(() => refusal(400, 'invalid_grant'), { personalToken: undefined });
  const real = crypto.subtle.digest.bind(crypto.subtle);
  const releaseDigest = deferred();
  const restartStarted = deferred();
  let digests = 0;
  t.mock.method(crypto.subtle, 'digest', async (...args) => {
    digests += 1;
    if (digests === 3) restartStarted.resolve();
    if (digests !== 2) await releaseDigest.promise; // the second sign-in supplies the code verifier for the callback
    return real(...args);
  });
  const login = tico.login();
  await tico.signOut();
  await tico.login();
  page.hash = '#tico_code=spent';
  const restart = tico.handleCallback();
  await restartStarted.promise;
  await tico.signOut();
  // Either operation can finish first once the shared gate opens.
  const rejected = Promise.all([
    assert.rejects(login, { code: 'session_changed' }),
    assert.rejects(restart, { code: 'session_changed' }),
  ]);
  releaseDigest.resolve();
  await rejected;
  assert.equal(page.went.length, 1);
  assert.equal([...page.kept.keys()].some((key) => key.includes('verifier')), false);
});

test('a code this tab did not ask for is never exchanged', async (t) => {
  const page = browser(t, '#tico_code=planted');
  const { tico, calls } = client(() => json({ access_token: 'tico_st_attacker' }), { personalToken: undefined });
  assert.equal(await tico.handleCallback(), 'none');
  assert.deepEqual([calls.length, page.hash, tico.signedIn], [0, '', false]);
});

test('a personal token is refused in a browser, and a pasted one is never stored', (t) => {
  const page = browser(t);
  assert.throws(() => new TicoClient({ url: URL_, personalToken: 'tico_pt_x' }), /never be in a browser/);
  assert.throws(() => new TicoClient({ url: URL_ }).useLocalToken('owner'), TypeError);
  const local = new TicoClient({ url: 'http://localhost:8765' });
  assert.throws(() => local.useLocalToken('tico_pt_x'), TypeError);
  local.useLocalToken('owner');
  assert.deepEqual([local.signedIn, page.kept.size], [true, 0]);
});
