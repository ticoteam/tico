import { QueryObserver } from '@tanstack/react-query';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { api, type ApiError } from '@/api/client';
import { clearHeld, heldCount, hold } from '@/data/held';
import { quietRoot } from '@/data/optimistic';
import { queryClient } from '@/data/query-client';
import { loseThread, threadLost } from '@/data/lostThreads';
import { behind, resetBuild } from '@/lib/build';
import { FakeEventSource, frame, opening, task, taskFrame } from './fake-stream';
import { flushFrame } from './frame';
import { follow, resetFollows } from './follow';
import { onTopic, type TaskEvent, type TaskList } from './patch';
import { liveStatus, restartLive, setStreamJitterForTest, startLive, stopLive } from './stream';

const offs: (() => void)[] = [];

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] });
  FakeEventSource.all = [];
  vi.stubGlobal('EventSource', FakeEventSource);
});

afterEach(() => {
  offs.splice(0).forEach((off) => off());
  stopLive();
  clearHeld();
  resetFollows();
  resetBuild();
  queryClient.clear();
  expect(vi.getTimerCount()).toBe(0);
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

function seen(): TaskEvent[][] {
  const batches: TaskEvent[][] = [];
  offs.push(onTopic<TaskEvent>('tasks', (b) => void batches.push(b)));
  return batches;
}

describe('the stream', () => {
  it('opens with compact output and changed-ids Needs you, and resumes from the last change number after a drop', () => {
    startLive();
    const first = FakeEventSource.last;
    expect(first.params.get('needs')).toBe('changes');
    expect(first.params.get('output')).toBe('compact');
    expect(first.params.has('after')).toBe(false);
    first.feed(opening(900) + taskFrame(901, task('t1')) + frame(905, 'cursor', { seq: 905 }) + ': keepalive\n\n');
    expect(liveStatus()).toBe('live');

    first.fail();
    expect(liveStatus()).toBe('connecting');
    vi.advanceTimersByTime(1_750);
    expect(FakeEventSource.all).toHaveLength(2);
    expect(FakeEventSource.last.params.get('after')).toBe('905');
  });

  it('adds jitter to the first reconnect delay so open tabs do not reconnect in lockstep', () => {
    const rand = vi.spyOn(Math, 'random').mockReturnValue(1);
    setStreamJitterForTest({ firstRetryMs: 1_500 });
    try {
      startLive();
      FakeEventSource.last.feed(opening(900));
      FakeEventSource.last.fail();
      vi.advanceTimersByTime(250);
      expect(FakeEventSource.all).toHaveLength(1);
      vi.advanceTimersByTime(1_499);
      expect(FakeEventSource.all).toHaveLength(1);
      vi.advanceTimersByTime(1);
      expect(FakeEventSource.all).toHaveLength(2);
    } finally {
      rand.mockRestore();
    }
  });

  it('hears from each ready which build the server serves', () => {
    const entry = Object.assign(document.createElement('script'), { type: 'module', src: '/next/assets/index-a1.js' });
    document.head.append(entry);
    startLive();
    FakeEventSource.last.feed('retry: 1000\n\n' + frame(null, 'ready', { seq: 900, after: 900, topics: [], build: '/next/assets/index-b2.js' }));
    expect(behind()).toBe(true);
    entry.src = '/next/assets/index-b2.js';
    expect(behind()).toBe(false);
    entry.remove();
  });

  it('drops a frame it has already applied, and keeps frames that carry no change number', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => Response.json({ actor: 'human:a', email: '', role: 'human' })));
    const batches = seen();
    startLive();
    FakeEventSource.last.feed(opening(900) + taskFrame(901, task('t1')) + taskFrame(902, task('t2')));
    FakeEventSource.last.fail();
    vi.advanceTimersByTime(1_750);
    // The server replays from `after`; a proxy or a second tab can still hand back one already seen.
    FakeEventSource.last.feed(
      opening(910, 902) +
        taskFrame(902, task('t2')) +
        taskFrame(903, task('t3')) +
        frame(null, 'tasks', { task_id: 't1', gone: true }),
    );
    await vi.waitFor(() => expect(liveStatus()).toBe('live'));
    flushFrame();
    expect(batches.map((b) => b.map((e) => e.id ?? e.task_id))).toEqual([['t1', 't2', 't3', 't1']]);
  });

  it('on reset, marks everything stale, jitters active refetches, and resumes from the number the server gave', () => {
    const rand = vi.spyOn(Math, 'random').mockReturnValue(0.5);
    setStreamJitterForTest({ resetMs: 3_000 });
    const key = ['tasks', 'list', { status: 'open' }];
    const read = vi.fn(async () => ({ tasks: [], cursor: '5000.a' }));
    try {
      queryClient.setQueryData(key, { tasks: [], cursor: '900.a' });
      offs.push(new QueryObserver(queryClient, { queryKey: key, queryFn: read, staleTime: Infinity }).subscribe(() => {}));
      startLive();
      FakeEventSource.last.feed(opening(900) + frame(5000, 'reset', { seq: 5000 }));
      // Marked stale immediately, but active refetch waits for the jittered delay.
      expect(queryClient.getQueryState(key)?.isInvalidated).toBe(true);
      expect(read).not.toHaveBeenCalled();
      vi.advanceTimersByTime(1_499);
      expect(read).not.toHaveBeenCalled();
      vi.advanceTimersByTime(1);
      expect(read).toHaveBeenCalledTimes(1);
      FakeEventSource.last.fail();
      vi.advanceTimersByTime(1_750);
      expect(FakeEventSource.last.params.get('after')).toBe('5000');
    } finally {
      rand.mockRestore();
    }
  });

  it('applies a burst of status lines as one cache write per frame', () => {
    const key = ['tasks', 'list', { status: 'open' }];
    queryClient.setQueryData<TaskList>(key, { tasks: [task('t1'), task('t2'), task('t3')], cursor: '900.a' });
    const batches = seen();
    let writes = 0;
    offs.push(
      queryClient.getQueryCache().subscribe((e) => {
        if (e.type === 'updated' && e.action.type === 'success' && e.query.queryHash === JSON.stringify(key)) writes++;
      }),
    );
    startLive();
    let text = opening(900);
    for (let n = 1; n <= 30; n++) text += taskFrame(900 + n, task(`t${(n % 3) + 1}`, { version: n + 1, status_line: `Line ${n}` }), 'run');
    FakeEventSource.last.feed(text);
    expect(writes).toBe(0);
    flushFrame();
    expect(batches).toHaveLength(1);
    expect(batches[0]).toHaveLength(30);
    expect(writes).toBe(1);
    expect(queryClient.getQueryData<TaskList>(key)?.tasks.map((t) => (t as { status_line?: string }).status_line)).toEqual([
      'Line 30',
      'Line 28',
      'Line 29',
    ]);
  });

  it('tells a sign-out apart from a dropped network', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        Response.json({ error: { code: 'unauthenticated', detail: 'Sign in again' } }, { status: 401 }),
      ),
    );
    startLive();
    FakeEventSource.last.feed(opening(900));
    FakeEventSource.last.fail();
    vi.advanceTimersByTime(1_750);
    FakeEventSource.last.fail(); // a second failure in a row asks who is signed in
    await vi.waitFor(() => expect(liveStatus()).toBe('signed-out'));
    vi.advanceTimersByTime(60_000);
    expect(FakeEventSource.all).toHaveLength(2); // nothing reconnects until the person signs in
  });

  it('says offline after ten seconds down, and reconnects at once when the network is back', () => {
    vi.stubGlobal('fetch', vi.fn(async () => Promise.reject(new TypeError('Failed to fetch'))));
    startLive();
    FakeEventSource.last.feed(opening(900));
    FakeEventSource.last.fail();
    vi.advanceTimersByTime(9_000);
    FakeEventSource.last.fail();
    expect(liveStatus()).toBe('connecting');
    vi.advanceTimersByTime(1_000);
    expect(liveStatus()).toBe('offline');
    const opened = FakeEventSource.all.length;
    window.dispatchEvent(new Event('online'));
    expect(FakeEventSource.all).toHaveLength(opened + 1);
    FakeEventSource.last.feed(opening(905, 900));
    return vi.waitFor(() => expect(liveStatus()).toBe('live'));
  });

  it('ends with expired: asks who is signed in and stops on a 401', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => Response.json({ error: { code: 'unauthenticated', detail: 'x' } }, { status: 401 })));
    startLive();
    FakeEventSource.last.feed(opening(900) + 'event: expired\ndata: {}\n\n');
    await vi.waitFor(() => expect(liveStatus()).toBe('signed-out'));
  });
});

describe('who is signed in', () => {
  const me = { id: 'human:a', email: '', role: 'person', slug: null };
  const answer = (actor: string) => vi.fn(async () => Response.json({ actor, email: '', role: 'human' }));

  it('on a 401, drops held changes and what was read, and the person read takes the 401 (the root signs out)', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => Response.json({ error: { code: 'unauthenticated', detail: 'x' } }, { status: 401 })));
    queryClient.setQueryData(['me'], me);
    queryClient.setQueryData(['tasks', 'detail', 't1'], { id: 't1' });
    startLive();
    FakeEventSource.last.feed(opening(900));
    FakeEventSource.last.fail();
    const send = vi.fn(async () => 'sent');
    const held = hold(send);
    vi.advanceTimersByTime(1_750);
    FakeEventSource.last.fail();
    await expect(held).rejects.toThrow();
    await vi.waitFor(() => expect(liveStatus()).toBe('signed-out'));
    expect(send).not.toHaveBeenCalled();
    expect(heldCount()).toBe(0);
    expect(queryClient.getQueryData(['tasks', 'detail', 't1'])).toBeUndefined();
    const person = queryClient.getQueryState(['me']);
    expect(person?.status).toBe('error');
    expect((person?.error as ApiError).status).toBe(401);
    expect(queryClient.getQueryData(['me'])).toBeUndefined();
  });

  it('back with someone else signed in: held changes never go out under them, and the app opens again', async () => {
    vi.stubGlobal('fetch', answer('human:b'));
    const reload = vi.fn();
    vi.stubGlobal('location', { reload });
    queryClient.setQueryData(['me'], me);
    startLive();
    FakeEventSource.last.feed(opening(900));
    FakeEventSource.last.fail();
    const send = vi.fn(async () => 'sent');
    const held = hold(send);
    vi.advanceTimersByTime(1_750);
    FakeEventSource.last.feed(opening(905, 900));
    await expect(held).rejects.toThrow();
    expect(reload).toHaveBeenCalledTimes(1);
    expect(send).not.toHaveBeenCalled();
    expect(liveStatus()).not.toBe('live');
  });

  it('on a 401, nothing queued flushes after, and nothing of the last stream carries into the next', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => Response.json({ error: { code: 'unauthenticated', detail: 'x' } }, { status: 401 })));
    queryClient.setQueryData(['me'], me);
    const batches = seen();
    startLive();
    FakeEventSource.last.feed(opening(900) + taskFrame(901, task('t1')));
    loseThread('th-secret');
    FakeEventSource.last.feed('event: expired\ndata: {}\n\n');
    await vi.waitFor(() => expect(liveStatus()).toBe('signed-out'));
    flushFrame();
    expect(batches).toEqual([]);
    expect(threadLost('th-secret')).toBe(false);
    startLive();
    expect(FakeEventSource.last.params.has('after')).toBe(false);
  });

  it('a resumed stream applies nothing until it knows who is signed in, and nothing at all for someone else', async () => {
    let answerMe: (r: Response) => void = () => {};
    vi.stubGlobal('fetch', vi.fn(() => new Promise<Response>((res) => (answerMe = res))));
    const reload = vi.fn();
    vi.stubGlobal('location', { reload });
    queryClient.setQueryData(['me'], me);
    const batches = seen();
    startLive();
    FakeEventSource.last.feed(opening(900));
    FakeEventSource.last.fail();
    vi.advanceTimersByTime(1_750);
    FakeEventSource.last.feed(opening(905, 900) + taskFrame(901, task('t-of-b')) + frame(902, 'cursor', { seq: 902 }));
    flushFrame();
    expect(batches).toEqual([]);
    answerMe(Response.json({ actor: 'human:b', email: '', role: 'human' }));
    await vi.waitFor(() => expect(reload).toHaveBeenCalledTimes(1));
    flushFrame();
    expect(batches).toEqual([]);
    expect(liveStatus()).not.toBe('live');
  });

  it('a resumed stream applies what it held, in order, once the same person is confirmed', async () => {
    let answerMe: (r: Response) => void = () => {};
    vi.stubGlobal('fetch', vi.fn(() => new Promise<Response>((res) => (answerMe = res))));
    queryClient.setQueryData(['me'], me);
    const batches = seen();
    startLive();
    FakeEventSource.last.feed(opening(900));
    FakeEventSource.last.fail();
    vi.advanceTimersByTime(1_750);
    FakeEventSource.last.feed(opening(905, 900) + taskFrame(901, task('t1')) + frame(902, 'cursor', { seq: 902 }) + taskFrame(903, task('t2')));
    flushFrame();
    expect(batches).toEqual([]);
    answerMe(Response.json({ actor: 'human:a', email: '', role: 'human' }));
    await vi.waitFor(() => expect(liveStatus()).toBe('live'));
    flushFrame();
    expect(batches.map((b) => b.map((e) => e.id))).toEqual([['t1', 't2']]);
    FakeEventSource.last.fail();
    vi.advanceTimersByTime(1_750);
    expect(FakeEventSource.last.params.get('after')).toBe('903');
  });

  it('back as the same person: goes live and sends what was held', async () => {
    vi.stubGlobal('fetch', answer('human:a'));
    queryClient.setQueryData(['me'], me);
    startLive();
    FakeEventSource.last.feed(opening(900));
    FakeEventSource.last.fail();
    const held = hold(async () => 'sent');
    vi.advanceTimersByTime(1_750);
    FakeEventSource.last.feed(opening(905, 900));
    await expect(held).resolves.toBe('sent');
    expect(liveStatus()).toBe('live');
  });
});

describe('the first connection', () => {
  it('reads nothing again; a reconnect replays from its number instead', () => {
    const key = ['tasks', 'list', { status: 'open' }];
    const read = vi.fn(async () => ({ tasks: [], cursor: '900.a' }));
    queryClient.setQueryData(key, { tasks: [], cursor: '900.a' });
    offs.push(new QueryObserver(queryClient, { queryKey: key, queryFn: read }).subscribe(() => {}));
    startLive();
    FakeEventSource.last.feed(opening(905));
    expect(liveStatus()).toBe('live');
    expect(queryClient.getQueryState(key)?.isInvalidated).toBe(false);
    FakeEventSource.last.fail();
    vi.advanceTimersByTime(1_750);
    expect(FakeEventSource.last.params.get('after')).toBe('905');
    FakeEventSource.last.feed(opening(910, 905));
    expect(read).not.toHaveBeenCalled();
  });

  it('reads the chart once more: a change after its read and before the stream starts is told to nobody', async () => {
    const key = ['directory'];
    const read = vi.fn(async () => ({ actors: [], byId: {} }));
    queryClient.setQueryData(key, { actors: [], byId: {} });
    offs.push(new QueryObserver(queryClient, { queryKey: key, queryFn: read, staleTime: Infinity }).subscribe(() => {}));
    startLive();
    expect(read).not.toHaveBeenCalled();
    FakeEventSource.last.feed(opening(905));
    await vi.advanceTimersByTimeAsync(0);
    expect(read).toHaveBeenCalledTimes(1);
    // a reconnect replays what it missed, so it reads nothing
    FakeEventSource.last.fail();
    await vi.advanceTimersByTimeAsync(1_750);
    FakeEventSource.last.feed(opening(910, 905));
    await vi.advanceTimersByTimeAsync(5_000);
    expect(read).toHaveBeenCalledTimes(1);
  });

  it('follows that change while it opens reconnect once it says where it starts, from that number', () => {
    startLive();
    const release = follow({ thread: 'th1' });
    vi.advanceTimersByTime(30);
    expect(FakeEventSource.all).toHaveLength(1); // not closed and opened again before it is ready
    FakeEventSource.last.feed(opening(900));
    vi.advanceTimersByTime(30);
    expect(FakeEventSource.all).toHaveLength(2);
    expect(FakeEventSource.last.params.get('thread')).toBe('th1');
    expect(FakeEventSource.last.params.get('after')).toBe('900');
    release();
    vi.advanceTimersByTime(30);
  });
});

describe('a tab shown again', () => {
  let visibility: DocumentVisibilityState = 'visible';
  const setVisible = (state: DocumentVisibilityState) => {
    visibility = state;
    document.dispatchEvent(new Event('visibilitychange'));
  };
  beforeEach(() => {
    visibility = 'visible';
    Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => visibility });
    Object.defineProperty(document, 'hidden', { configurable: true, get: () => visibility === 'hidden' });
  });
  afterEach(() => {
    setVisible('visible');
    Reflect.deleteProperty(document, 'visibilityState');
    Reflect.deleteProperty(document, 'hidden');
  });

  it('after a long absence reconnects from where it was without reading the quiet areas again; a real drop still does', async () => {
    quietRoot('stream-quiet-test', Infinity);
    const key = ['stream-quiet-test'];
    const read = vi.fn(async () => 'x');
    vi.stubGlobal('fetch', vi.fn(async () => Response.json({ actor: 'human:a', email: '', role: 'human' })));
    queryClient.setQueryData(['me'], { id: 'human:a', email: '', role: 'person', slug: null });
    queryClient.setQueryData(key, 'x');
    offs.push(new QueryObserver(queryClient, { queryKey: key, queryFn: read }).subscribe(() => {}));
    startLive();
    FakeEventSource.last.feed(opening(900));
    setVisible('hidden');
    vi.advanceTimersByTime(60_000);
    setVisible('visible');
    expect(FakeEventSource.all).toHaveLength(2);
    expect(FakeEventSource.last.params.get('after')).toBe('900');
    FakeEventSource.last.feed(opening(905, 900));
    await vi.advanceTimersByTimeAsync(0);
    expect(read).not.toHaveBeenCalled();

    window.dispatchEvent(new Event('offline'));
    window.dispatchEvent(new Event('online'));
    FakeEventSource.last.feed(opening(910, 905));
    await vi.advanceTimersByTimeAsync(0);
    expect(read).toHaveBeenCalledTimes(1);
  });

  describe('in the iPhone app', () => {
    beforeEach(() => {
      (window as { tico?: unknown }).tico = { platform: 'ios' };
      vi.stubGlobal('fetch', vi.fn(async () => Response.json({ actor: 'human:a', email: '', role: 'human' })));
      queryClient.setQueryData(['me'], { id: 'human:a', email: '', role: 'person', slug: null });
    });
    afterEach(() => {
      delete (window as { tico?: unknown }).tico;
    });

    it('reconnects from where it was as soon as it shows, however short the absence', () => {
      startLive();
      FakeEventSource.last.feed(opening(900));
      setVisible('hidden');
      vi.advanceTimersByTime(2000);
      setVisible('visible');
      expect(FakeEventSource.all).toHaveLength(2);
      expect(FakeEventSource.all[0]?.readyState).toBe(2);
      expect(FakeEventSource.last.params.get('after')).toBe('900');
    });

    it('closes a hidden page’s stream after a minute and opens it again from the newest change when shown', async () => {
      startLive();
      const first = FakeEventSource.last;
      first.feed(opening(900) + taskFrame(904, task('t1')));
      setVisible('hidden');
      vi.advanceTimersByTime(59_999);
      expect(first.readyState).not.toBe(2);
      vi.advanceTimersByTime(1);
      expect(first.readyState).toBe(2);
      expect(liveStatus()).toBe('live');
      // the follows changing while it is closed open nothing until it shows
      restartLive();
      vi.advanceTimersByTime(60_000);
      expect(FakeEventSource.all).toEqual([first]);

      setVisible('visible');
      expect(FakeEventSource.all).toHaveLength(2);
      expect(FakeEventSource.last.params.get('after')).toBe('904');
      FakeEventSource.last.feed(opening(910, 904));
      await vi.advanceTimersByTimeAsync(0);
      expect(liveStatus()).toBe('live');
    });

    it('leaves a stream that was not live to its own retries', () => {
      startLive();
      FakeEventSource.last.feed(opening(900));
      FakeEventSource.last.fail();
      setVisible('hidden');
      vi.advanceTimersByTime(1_750);
      expect(FakeEventSource.all).toHaveLength(2);
      vi.advanceTimersByTime(60_000);
      expect(FakeEventSource.last.readyState).not.toBe(2);
    });
  });

  it('in a browser, keeps a hidden tab’s stream open on a short absence, then suspends after 2.5 minutes and resumes on visibilitychange', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => Response.json({ actor: 'human:a', email: '', role: 'human' })));
    queryClient.setQueryData(['me'], { id: 'human:a', email: '', role: 'person', slug: null });
    startLive();
    const first = FakeEventSource.last;
    first.feed(opening(900) + taskFrame(904, task('t1')));
    setVisible('hidden');
    vi.advanceTimersByTime(20_000);
    setVisible('visible');
    expect(FakeEventSource.all).toEqual([first]);
    expect(first.readyState).not.toBe(2);

    // Left hidden for 2.5 minutes: browser tab suspends its EventSource and resumes from `after` when visible.
    setVisible('hidden');
    vi.advanceTimersByTime(149_999);
    expect(first.readyState).not.toBe(2);
    vi.advanceTimersByTime(1);
    expect(first.readyState).toBe(2);
    expect(liveStatus()).toBe('live');
    restartLive();
    vi.advanceTimersByTime(60_000);
    expect(FakeEventSource.all).toEqual([first]);

    setVisible('visible');
    expect(FakeEventSource.all).toHaveLength(2);
    expect(FakeEventSource.last.params.get('after')).toBe('904');
    FakeEventSource.last.feed(opening(910, 904));
    await vi.advanceTimersByTimeAsync(0);
    expect(liveStatus()).toBe('live');
  });
});

describe('follows', () => {
  it("drops a thread's live replies once no view follows it, so none stands stale for its run when it opens again", () => {
    const live = ['thread', 'th1', 'live'];
    queryClient.setQueryData(live, [{ run: 'r1', bot: 'bot:qa', parts: [], typing: null, doing: 'think', ended: false }]);
    const chat = follow({ thread: 'th1' });
    const bar = follow({ thread: 'th1' });
    chat();
    expect(queryClient.getQueryData(live)).toHaveLength(1);
    bar();
    expect(queryClient.getQueryData(live)).toEqual([]);
    vi.advanceTimersByTime(30);
  });

  it('keeps a task list live across a quick return and marks it stale when the follow expires', () => {
    const key = ['tasks', 'list', { status: 'open' }];
    const read = vi.fn(async () => ({ tasks: [], cursor: '900.a' }));
    queryClient.setQueryData<TaskList>(key, { tasks: [task('t1')], cursor: '900.a' });
    const leave = follow({ allTasks: true });
    startLive();
    const stream = FakeEventSource.last;
    stream.feed(opening(900));
    expect(stream.params.get('topics')?.split(',')).toContain('tasks');

    leave();
    vi.advanceTimersByTime(1200);
    stream.feed(taskFrame(901, task('t1', { status_line: 'working', version: 2 }), 'run'));
    flushFrame();
    const leaveAgain = follow({ allTasks: true });
    offs.push(new QueryObserver(queryClient, { queryKey: key, queryFn: read }).subscribe(() => {}));
    vi.advanceTimersByTime(5000);
    expect(FakeEventSource.all).toEqual([stream]);
    expect(queryClient.getQueryData<TaskList>(key)?.tasks[0]).toMatchObject({ status_line: 'working' });
    expect(queryClient.getQueryState(key)?.isInvalidated).toBe(false);
    expect(read).not.toHaveBeenCalled();

    leaveAgain();
    vi.advanceTimersByTime(5030);
    expect(FakeEventSource.last.params.get('topics')?.split(',')).not.toContain('tasks');
    expect(queryClient.getQueryState(key)?.isInvalidated).toBe(true);
    expect(read).not.toHaveBeenCalled();
  });

  it('opens no new stream for a follow the open one already covers', () => {
    const board = follow({ allTasks: true });
    startLive();
    FakeEventSource.last.feed(opening(900));
    // a task, or a person's tasks, opened over a board that follows every task: the stream already sends them
    const task = follow({ task: 't1' });
    const party = follow({ party: 'human:a' });
    vi.advanceTimersByTime(30);
    task();
    party();
    vi.advanceTimersByTime(30);
    expect(FakeEventSource.all).toHaveLength(1);
    // a thread is new to it: a new stream, and another once it is left
    const thread = follow({ thread: 'th1' });
    vi.advanceTimersByTime(30);
    expect(FakeEventSource.all).toHaveLength(2);
    thread();
    vi.advanceTimersByTime(30);
    expect(FakeEventSource.all).toHaveLength(3);
    expect(FakeEventSource.last.params.has('thread')).toBe(false);
    board();
    vi.advanceTimersByTime(5030);
  });

  it('keeps one held restart timer when two opening frames without a change number each release one', () => {
    // FV-9 (formal/LiveStream.tla, AtMostOneRetryTimer): a held restart armed while an earlier one waits replaces it,
    // so stopLive leaves no timer behind to reconnect after it.
    startLive();
    const stream = FakeEventSource.last;
    const bare = 'retry: 1000\n\n' + frame(null, 'ready', { topics: [] });
    restartLive(); // before the stream says where it starts: held
    stream.feed(bare);
    restartLive(); // still no change number: held again
    stream.feed(bare);
    expect(vi.getTimerCount()).toBe(1);
    vi.advanceTimersByTime(30);
    expect(FakeEventSource.all).toHaveLength(2); // one reconnect
  });

  it('leaves no held restart behind when stopped while two opening frames each released one', () => {
    startLive();
    const stream = FakeEventSource.last;
    const bare = 'retry: 1000\n\n' + frame(null, 'ready', { topics: [] });
    restartLive();
    stream.feed(bare);
    restartLive();
    stream.feed(bare);
    stopLive(); // with the restart still pending
    expect(vi.getTimerCount()).toBe(0);
    vi.advanceTimersByTime(1000);
    expect(FakeEventSource.all).toEqual([stream]);
  });

  it('narrow the stream to what is on screen, and mark what they fed stale without reading it', () => {
    startLive();
    FakeEventSource.last.feed(opening(900));
    expect(FakeEventSource.last.params.get('topics')).not.toContain('messages');

    const release = follow({ thread: 'th1' });
    const again = follow({ thread: 'th1' });
    vi.advanceTimersByTime(30);
    expect(FakeEventSource.all).toHaveLength(2);
    const narrowed = FakeEventSource.last.params;
    expect(narrowed.get('thread')).toBe('th1');
    expect(narrowed.get('topics')?.split(',')).toEqual(expect.arrayContaining(['messages', 'runs']));
    expect(narrowed.get('after')).toBe('900');

    const key = ['thread', 'th1', 'timeline'];
    const read = vi.fn(async () => ({ messages: [] }));
    queryClient.setQueryData(key, { messages: [] });
    offs.push(new QueryObserver(queryClient, { queryKey: key, queryFn: read }).subscribe(() => {}));
    again();
    expect(queryClient.getQueryState(key)?.isInvalidated).toBe(false); // still followed once
    release();
    vi.advanceTimersByTime(30);
    expect(FakeEventSource.last.params.has('thread')).toBe(false);
    expect(queryClient.getQueryState(key)?.isInvalidated).toBe(true);
    expect(read).not.toHaveBeenCalled();
  });
});

describe('formal verification regressions', () => {
  it('never orphans a retryTimer when expired probe(true) resolves after wake + onerror', async () => {
    let resolveProbe!: (r: Response) => void;
    vi.stubGlobal(
      'fetch',
      vi.fn(() => new Promise<Response>((resolve) => { resolveProbe = resolve; })),
    );
    startLive();
    FakeEventSource.last.feed(opening(900) + 'event: expired\ndata: {}\n\n');
    // Wake opens a new stream while probe(true) is still in flight; it fails and arms retryTimer #1.
    window.dispatchEvent(new Event('online'));
    FakeEventSource.last.fail();
    // probe(true) now resolves and sets retryTimer #2; timer #1 must be cleared before overwriting.
    resolveProbe(Response.json({ actor: 'human:a', email: '', role: 'human' }));
    for (let i = 0; i < 10; i++) await Promise.resolve();
    stopLive();
    expect(vi.getTimerCount()).toBe(0);
  });

  it('never schedules a reconnect timer from an in-flight probe(true) after sign-out', async () => {
    let call = 0;
    let resolveExpiredProbe!: (r: Response) => void;
    vi.stubGlobal(
      'fetch',
      vi.fn(() => {
        call++;
        if (call === 1) return new Promise<Response>((resolve) => { resolveExpiredProbe = resolve; });
        return Promise.resolve(Response.json({ error: { code: 'unauthenticated', detail: 'x' } }, { status: 401 }));
      }),
    );
    startLive();
    FakeEventSource.last.feed(opening(900) + 'event: expired\ndata: {}\n\n');
    // Wake opens a resumed stream whose ready probe returns 401 -> signed-out.
    window.dispatchEvent(new Event('online'));
    FakeEventSource.last.feed(opening(905, 900));
    await vi.waitFor(() => expect(liveStatus()).toBe('signed-out'));
    // Late probe(true) resolves 200; must not schedule any retry timer while signed-out.
    resolveExpiredProbe(Response.json({ actor: 'human:a', email: '', role: 'human' }));
    for (let i = 0; i < 10; i++) await Promise.resolve();
    expect(vi.getTimerCount()).toBe(0);
  });

  it('arms the offline timer when startLive re-enters after signed-out', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => Response.json({ error: { code: 'unauthenticated', detail: 'x' } }, { status: 401 })));
    startLive();
    FakeEventSource.last.feed(opening(900) + 'event: expired\ndata: {}\n\n');
    await vi.waitFor(() => expect(liveStatus()).toBe('signed-out'));
    startLive();
    expect(liveStatus()).toBe('connecting');
    vi.advanceTimersByTime(10_000);
    expect(liveStatus()).toBe('offline');
  });

  it('keeps the offline timer armed if wake interrupts a resumed ready before probe resolves', async () => {
    let resolveProbe!: (r: Response) => void;
    vi.stubGlobal(
      'fetch',
      vi.fn(() => new Promise<Response>((resolve) => { resolveProbe = resolve; })),
    );
    startLive();
    FakeEventSource.last.feed(opening(900));
    FakeEventSource.last.fail();
    vi.advanceTimersByTime(1_750);
    // Resumed stream sends ready -> starts probe(false) while still 'connecting'.
    FakeEventSource.last.feed(opening(905, 900));
    expect(liveStatus()).toBe('connecting');
    // Wake opens a third stream before probe resolves; stale probe resolves for the replaced stream.
    window.dispatchEvent(new Event('online'));
    resolveProbe(Response.json({ actor: 'human:a', email: '', role: 'human' }));
    await Promise.resolve();
    await Promise.resolve();
    expect(liveStatus()).toBe('connecting');
    // If this new stream stalls, offlineTimer must still flip status to 'offline'.
    vi.advanceTimersByTime(10_000);
    expect(liveStatus()).toBe('offline');
  });

  it('recovers from a silently hung EventSource via the connect timeout instead of staying stuck offline', () => {
    vi.stubGlobal('fetch', vi.fn(async () => Response.json({ actor: 'human:a', email: '', role: 'human' })));
    startLive();
    const hung = FakeEventSource.last;
    // Socket hangs without ready or onerror: offlineTimer marks offline at 10s, connect timeout tears it down at 15s.
    vi.advanceTimersByTime(10_000);
    expect(liveStatus()).toBe('offline');
    expect(hung.readyState).not.toBe(2);
    vi.advanceTimersByTime(5_000);
    expect(hung.readyState).toBe(2);
    // Retry timer fires after jittered first retry and opens a fresh EventSource that recovers to live.
    vi.advanceTimersByTime(1_750);
    expect(FakeEventSource.all).toHaveLength(2);
    FakeEventSource.last.feed(opening(900));
    expect(liveStatus()).toBe('live');
  });

  it('drops a pending reconnect when the browser goes offline, so no stream opens until the network is back', () => {
    startLive();
    FakeEventSource.last.feed(opening(900));
    FakeEventSource.last.fail(); // a retry is now waiting
    window.dispatchEvent(new Event('offline'));
    expect(liveStatus()).toBe('offline');
    vi.advanceTimersByTime(60_000);
    expect(FakeEventSource.all).toHaveLength(1);
    window.dispatchEvent(new Event('online'));
    expect(FakeEventSource.all).toHaveLength(2);
  });

  it('closes the stream on offline and heals via focus, tico:wake, or any successful HTTP response', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => Response.json({ actor: 'human:a', email: '', role: 'human' })));
    queryClient.setQueryData(['me'], { id: 'human:a', email: '', role: 'person', slug: null });
    startLive();
    const first = FakeEventSource.last;
    first.feed(opening(900));
    expect(liveStatus()).toBe('live');

    // Brief offline event whose matching online event was missed while frozen.
    window.dispatchEvent(new Event('offline'));
    expect(liveStatus()).toBe('offline');
    expect(first.readyState).toBe(2);

    // 1) A normal HTTP read succeeding immediately wakes the stream out of offline.
    await api.get('/api/v2/me', { once: true });
    expect(FakeEventSource.all).toHaveLength(2);
    FakeEventSource.last.feed(opening(905, 900));
    await vi.advanceTimersByTimeAsync(0);
    expect(liveStatus()).toBe('live');

    // 2) Window focus and native tico:wake recover when offline without waiting for online.
    window.dispatchEvent(new Event('offline'));
    expect(liveStatus()).toBe('offline');
    window.dispatchEvent(new Event('focus'));
    expect(FakeEventSource.all).toHaveLength(3);
    FakeEventSource.last.feed(opening(910, 905));
    await vi.advanceTimersByTimeAsync(0);
    expect(liveStatus()).toBe('live');

    window.dispatchEvent(new Event('offline'));
    window.dispatchEvent(new Event('tico:wake'));
    expect(FakeEventSource.all).toHaveLength(4);
    FakeEventSource.last.feed(opening(915, 910));
    await vi.advanceTimersByTimeAsync(0);
    expect(liveStatus()).toBe('live');

    // 3) Forced tico:wake-force (OS sleep resume) reconnects even when already live, and its 15s connect
    // timeout still tears down a hung replacement socket even though status stayed 'live'.
    window.dispatchEvent(new Event('tico:wake-force'));
    expect(FakeEventSource.all).toHaveLength(5);
    expect(liveStatus()).toBe('live');
    const hungAfterWake = FakeEventSource.last;
    vi.advanceTimersByTime(15_000);
    expect(hungAfterWake.readyState).toBe(2);
    expect(liveStatus()).toBe('connecting');
    vi.advanceTimersByTime(1_750);
    expect(FakeEventSource.all).toHaveLength(6);
    FakeEventSource.last.feed(opening(920, 915));
    await vi.advanceTimersByTimeAsync(0);
    expect(liveStatus()).toBe('live');
  });

  it('does not let normal API traffic or probe(/api/v2/me) interrupt a slow connecting stream', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => Response.json({ actor: 'human:a', email: '', role: 'human' })));
    queryClient.setQueryData(['me'], { id: 'human:a', email: '', role: 'person', slug: null });
    startLive();
    FakeEventSource.last.feed(opening(900));
    expect(liveStatus()).toBe('live');

    // Drop and let the resumed stream take >10s (past offlineTimer) before sending ready.
    FakeEventSource.last.fail();
    vi.advanceTimersByTime(1_750);
    expect(FakeEventSource.all).toHaveLength(2);
    vi.advanceTimersByTime(10_500);
    expect(liveStatus()).toBe('offline');

    // Normal page HTTP reads while es is still connecting must NOT tear down and restart es.
    await api.get('/api/v2/me', { once: true });
    expect(FakeEventSource.all).toHaveLength(2);

    // ready triggers probe(false) -> /api/v2/me 200 OK; stream cleanly transitions to 'live'.
    FakeEventSource.last.feed(opening(905, 900));
    await vi.advanceTimersByTimeAsync(0);
    expect(FakeEventSource.all).toHaveLength(2);
    expect(liveStatus()).toBe('live');
  });

  it('recovers a hidden warm tab whose forced wake stalled unconfirmed, and coalesces rapid iOS foreground double-wakes', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => Response.json({ actor: 'human:a', email: '', role: 'human' })));
    queryClient.setQueryData(['me'], { id: 'human:a', email: '', role: 'person', slug: null });

    const setHidden = (state: 'visible' | 'hidden') => {
      Object.defineProperty(document, 'visibilityState', { configurable: true, value: state });
      document.dispatchEvent(new Event('visibilitychange'));
    };

    // Start hidden (like a background warmed company view in Desktop).
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
    startLive();
    FakeEventSource.last.feed(opening(900));
    expect(liveStatus()).toBe('live');

    // OS sleep/wake sends tico:wake-force while hidden: replacement EventSource never confirms ready.
    window.dispatchEvent(new Event('tico:wake-force'));
    expect(FakeEventSource.all).toHaveLength(2);
    const stalled = FakeEventSource.last;
    vi.advanceTimersByTime(5_000);

    // User switches to the company: visibilitychange sees !liveConfirmed and reconnects instead of staying wedged.
    setHidden('visible');
    expect(FakeEventSource.all).toHaveLength(3);
    expect(stalled.readyState).toBe(2);

    // Immediate back-to-back tico:wake (within 1.5s while handshake is fresh) coalesces instead of tearing down ES #3.
    window.dispatchEvent(new Event('tico:wake'));
    expect(FakeEventSource.all).toHaveLength(3);

    FakeEventSource.last.feed(opening(910, 900));
    await vi.advanceTimersByTimeAsync(0);
    expect(liveStatus()).toBe('live');

    // Even after liveConfirmed flips true quickly (< 1.5s on fast Wi-Fi), an immediate duplicate tico:wake still coalesces.
    (window as { tico?: unknown }).tico = { platform: 'ios' };
    try {
      window.dispatchEvent(new Event('tico:wake'));
      expect(FakeEventSource.all).toHaveLength(3);
    } finally {
      delete (window as { tico?: unknown }).tico;
    }
  });

  it('in Desktop, keeps a healthy live stream open after being hidden >30s without redundant reconnects', () => {
    (window as { tico?: unknown }).tico = { platform: 'mac' };
    try {
      const setHidden = (state: 'visible' | 'hidden') => {
        Object.defineProperty(document, 'visibilityState', { configurable: true, value: state });
        document.dispatchEvent(new Event('visibilitychange'));
      };
      startLive();
      const first = FakeEventSource.last;
      first.feed(opening(900));
      setHidden('hidden');
      vi.advanceTimersByTime(120_000);
      setHidden('visible');
      expect(FakeEventSource.all).toEqual([first]);
      expect(first.readyState).not.toBe(2);
    } finally {
      delete (window as { tico?: unknown }).tico;
    }
  });
});
