import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { OperationAnswer, OperationInput } from '@/api/client';
import { queryClient } from '@/data';
import {
  addToCall,
  callQuery,
  cancelCall,
  changeEvent,
  clearStage,
  connectGranola,
  createEvent,
  disconnectGranola,
  dismissItem,
  editItem,
  endCall,
  eventsQuery,
  findEventsQuery,
  granolaQuery,
  importersQuery,
  itemsQuery,
  joinCall,
  leaveCall,
  liveCallsQuery,
  logMeeting,
  makeItemTask,
  makeTask,
  meetingQuery,
  meetingSettingsQuery,
  meetingsQuery,
  moveCall,
  notesQuery,
  pollGranola,
  removeEvent,
  reviewMeeting,
  ringingQuery,
  scheduleCall,
  setImporter,
  setMeetingSettings,
  setStage,
  sourcesQuery,
  startCall,
  startInThread,
  startTitled,
  syncGranola,
  takeOutAgent,
  threadCallsQuery,
  threadLiveQuery,
  upcomingCallsQuery,
  type MeetingItem,
} from './queries';

/* What the typed calendar, meeting and call calls (operation, src/api/client.ts) put on the wire: the same method, URL,
   body and Idempotency-Key the hand-built `api` calls sent before them, path parts encoded once. A query is now written
   by URLSearchParams, so a space is `+` and a comma `%2C` where encodeURIComponent wrote `%20` and `,`: the server reads
   the same values. One change is on purpose: a Granola connect or sync sends no body, as its spec takes none and its
   handler reads none. */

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
const noKeys = () => sent.map(({ key: _key, ...s }) => s);
const keyed = () => sent.filter((s) => s.method !== 'GET').every((s) => !!s.key);

describe('calendar by operation', () => {
  it('reads a range with its kinds, and searches', async () => {
    answer = () => ({ occurrences: [] });
    await queryClient.fetchQuery(eventsQuery(new Date('2026-11-01T00:00:00Z'), new Date('2026-12-01T00:00:00Z')));
    await queryClient.fetchQuery(findEventsQuery('board & pricing'));
    expect(urls()).toEqual([
      'GET /api/v2/calendar/events?from=2026-11-01T00%3A00%3A00.000Z&to=2026-12-01T00%3A00%3A00.000Z&kinds=event%2Crun%2Cdue%2Caway',
      'GET /api/v2/calendar/search?q=board+%26+pricing',
    ]);
  });

  it('adds, changes and removes an event with their bodies and keys', async () => {
    answer = () => ({ occurrence_id: 'o/1', title: 'Sync' });
    const fields = { title: 'Sync', start: new Date('2026-11-30T15:00:00Z'), minutes: 30, attendees: ['human:ana'], meet: true };
    await createEvent(fields);
    await changeEvent('o/1', fields);
    await removeEvent('o/1');
    const zone = Intl.DateTimeFormat().resolvedOptions().timeZone;
    const event = { title: 'Sync', start: '2026-11-30T15:00:00.000Z', end: '2026-11-30T15:30:00.000Z', attendees: ['human:ana'], add_meet: true, time_zone: zone };
    expect(noKeys().filter((s) => s.method !== 'GET')).toEqual([
      { method: 'POST', url: '/api/v2/calendar/events', body: event },
      { method: 'PATCH', url: '/api/v2/calendar/events/o%2F1', body: { ...event, scope: 'this' } },
      { method: 'DELETE', url: '/api/v2/calendar/events/o%2F1?scope=this', body: null },
    ]);
    expect(keyed()).toBe(true);
  });
});

describe('meetings by operation', () => {
  it('reads the lists (words left out when none), a meeting and its items', async () => {
    answer = (url) => (url.includes('/items') ? { id: 'm 1', sections: { doc: [], task: [], feature: [] } } : { meetings: [], count: 0, pending_count: 0 });
    await queryClient.fetchQuery(meetingsQuery());
    await queryClient.fetchQuery(meetingsQuery('shared', 'q3 plan'));
    await queryClient.fetchQuery(meetingQuery('m 1'));
    await queryClient.fetchQuery(itemsQuery('m 1'));
    expect(urls()).toEqual(['GET /api/v2/meetings?review=live', 'GET /api/v2/meetings?review=shared&q=q3+plan', 'GET /api/v2/meetings/m%201', 'GET /api/v2/meetings/m%201/items']);
  });

  it('reviews a meeting, edits, dismisses and sends an item, each with its key', async () => {
    answer = () => ({ id: 'm1', title: 'x', review_state: 'live', item: { id: 'i1' } });
    const item: MeetingItem = { id: 'i/1', status: 'proposed', text: 'Ship', section: 'task', version: 3 };
    await reviewMeeting('m1', 'approve', { private: true, send_to: 'auto' });
    await reviewMeeting('m1', 'dismiss');
    await editItem('m1', item, 'Ship Friday');
    await dismissItem('m1', item);
    await makeTask('m1', item);
    expect(noKeys()).toEqual([
      { method: 'POST', url: '/api/v2/meetings/m1/review', body: { action: 'approve', private: true, send_to: 'auto' } },
      { method: 'POST', url: '/api/v2/meetings/m1/review', body: { action: 'dismiss' } },
      { method: 'POST', url: '/api/v2/meetings/m1/items/i%2F1', body: { text: 'Ship Friday', version: 3 } },
      { method: 'POST', url: '/api/v2/meetings/m1/items/i%2F1', body: { status: 'dismissed', version: 3 } },
      // The item's version, as edit and dismiss send it: with none the server takes 1 and refuses an edited item.
      { method: 'POST', url: '/api/v2/meetings/m1/items/i%2F1/push', body: { version: 3 } },
    ]);
    expect(keyed()).toBe(true);
  });

  it('logs a meeting by hand, shared at once, and a transcript as an upload', async () => {
    answer = () => ({ id: 'm9', status: 'done', existing: false, changed: true });
    await expect(logMeeting({ title: 'Standup', notes: 'Fine' })).resolves.toMatchObject({ id: 'm9' });
    await logMeeting({ transcript: 'Ana: hi' });
    expect(noKeys()).toEqual([
      { method: 'POST', url: '/api/v2/meetings/import', body: { title: 'Standup', notes: 'Fine', source: 'manual', review: 'live' } },
      { method: 'POST', url: '/api/v2/meetings/import', body: { transcript: 'Ana: hi', source: 'upload', review: 'live' } },
    ]);
  });
});

describe('meeting sources by operation', () => {
  it('reads sources, importers, Granola and the review settings', async () => {
    answer = () => ({ importers: [], computers: [], sources: [] });
    await queryClient.fetchQuery(sourcesQuery);
    await queryClient.fetchQuery(importersQuery);
    await queryClient.fetchQuery(granolaQuery);
    await queryClient.fetchQuery(meetingSettingsQuery);
    expect(urls()).toEqual(['GET /api/v2/meetings/sources', 'GET /api/v2/meeting-importers', 'GET /api/v2/meetings/granola', 'GET /api/v2/meetings/settings']);
  });

  it('saves an importer with its key, and the review settings', async () => {
    answer = () => ({ auto_share: true, effective_auto_share: true, review_default: 'auto' });
    await setImporter('zoom', { enabled: true, runner_id: 'r 2' });
    await setMeetingSettings({ auto_share: true });
    expect(noKeys()).toEqual([
      { method: 'POST', url: '/api/v2/meeting-importers/zoom', body: { enabled: true, runner_id: 'r 2' } },
      { method: 'POST', url: '/api/v2/meetings/settings', body: { auto_share: true } },
    ]);
    expect(sent[0]?.key).toBeTruthy();
  });

  it('connects, polls, syncs and disconnects Granola; connect and sync send no body', async () => {
    answer = () => ({ state: 'pending' });
    await connectGranola();
    await pollGranola();
    await syncGranola();
    await disconnectGranola();
    expect(noKeys().filter((s) => !s.url.endsWith('/granola'))).toEqual([
      { method: 'POST', url: '/api/v2/meetings/granola/connect', body: null },
      { method: 'GET', url: '/api/v2/meetings/granola/connect/status', body: null },
      { method: 'POST', url: '/api/v2/meetings/granola/sync?now=true', body: null },
      { method: 'DELETE', url: '/api/v2/meetings/granola/connect', body: null },
    ]);
  });
});

describe('calls by operation', () => {
  const call = { id: 'c/1', bots: ['scout'], stage: null };

  it('reads the live list, a thread’s live call and its calls, a call, its notes, the ringing and the booked', async () => {
    answer = () => ({ calls: [], available: true, providers: [] });
    await queryClient.fetchQuery(liveCallsQuery);
    await queryClient.fetchQuery(threadLiveQuery('t 1'));
    await queryClient.fetchQuery(threadCallsQuery('t 1'));
    await queryClient.fetchQuery(callQuery('c/1'));
    await queryClient.fetchQuery(notesQuery('c/1'));
    await queryClient.fetchQuery(ringingQuery);
    await queryClient.fetchQuery(upcomingCallsQuery);
    expect(urls()).toEqual([
      'GET /api/v2/calls/live',
      'GET /api/v2/calls/live?thread=t+1',
      'GET /api/v2/threads/t%201/calls?limit=1',
      'GET /api/v2/calls/c%2F1',
      'GET /api/v2/calls/c%2F1/notes',
      'GET /api/v2/calls/ringing',
      'GET /api/v2/calls/upcoming',
    ]);
  });

  it('starts a call with Tico, with one agent (its DM) and with several (a new group)', async () => {
    answer = (url) => (url === '/api/v2/assistant/info' ? { room_id: 'room1', bot: 'tico' } : url.includes('/threads/dm') ? { id: 'dm1' } : call);
    await startCall([]);
    await startCall(['bot:scout']);
    await startCall(['bot:scout', 'human:ana']);
    expect(noKeys()).toEqual([
      { method: 'GET', url: '/api/v2/assistant/info', body: null },
      { method: 'POST', url: '/api/v2/threads/room1/calls', body: { provider: 'tico', bots: ['tico'] } },
      { method: 'GET', url: '/api/v2/threads/dm?with=bot%3Ascout&create=true', body: null },
      { method: 'POST', url: '/api/v2/threads/dm1/calls', body: { provider: 'tico', bots: ['scout'] } },
      { method: 'POST', url: '/api/v2/threads/dm', body: { members: ['bot:scout', 'human:ana'] } },
      { method: 'POST', url: '/api/v2/threads/dm1/calls', body: { provider: 'tico', bots: ['scout'] } },
    ]);
  });

  it('starts in a thread, titled, and books one for later', async () => {
    answer = (url) => (url.includes('/threads/dm') ? { id: 'dm1' } : call);
    await startInThread('t1', 'google_meet', ['scout']);
    await startInThread('t1', 'tico', ['scout']);
    await startTitled(['human:ana'], 'Pricing');
    await scheduleCall(['bot:scout'], '', new Date('2026-12-01T10:00:00Z'), 45);
    expect(noKeys()).toEqual([
      { method: 'POST', url: '/api/v2/threads/t1/calls', body: { provider: 'google_meet' } },
      { method: 'POST', url: '/api/v2/threads/t1/calls', body: { provider: 'tico', bots: ['scout'] } },
      { method: 'GET', url: '/api/v2/threads/dm?with=human%3Aana&create=true', body: null },
      { method: 'POST', url: '/api/v2/threads/dm1/calls', body: { provider: 'tico', title: 'Pricing' } },
      { method: 'GET', url: '/api/v2/threads/dm?with=bot%3Ascout&create=true', body: null },
      {
        method: 'POST',
        url: '/api/v2/threads/dm1/calls',
        body: { provider: 'tico', bots: ['scout'], starts_at: '2026-12-01T10:00:00.000Z', ends_at: '2026-12-01T10:45:00.000Z' },
      },
    ]);
  });

  it('rings a person and brings agents in, joins, leaves and ends', async () => {
    answer = () => call;
    await addToCall('c/1', ['human:ana', 'bot:scout', 'bot:pip']);
    await joinCall('c/1');
    await leaveCall('c/1');
    await endCall('c/1');
    expect(noKeys().filter((s) => s.method !== 'GET')).toEqual([
      { method: 'POST', url: '/api/v2/calls/c%2F1/ring', body: { actor: 'human:ana' } },
      { method: 'POST', url: '/api/v2/calls/c%2F1/bots', body: { bots: ['scout', 'pip'] } },
      { method: 'POST', url: '/api/v2/calls/c%2F1/join', body: {} },
      { method: 'POST', url: '/api/v2/calls/c%2F1/leave', body: {} },
      { method: 'POST', url: '/api/v2/calls/c%2F1/end', body: {} },
    ]);
  });

  it('moves and cancels a booked call, shows and clears the stage and takes an agent out', async () => {
    answer = () => call;
    await moveCall('c/1', new Date('2026-12-01T10:00:00Z'), 30);
    await cancelCall('c/1');
    await setStage('c/1', { kind: 'screen' });
    await clearStage('c/1');
    await takeOutAgent('c/1', 'scout bot');
    const writes = sent.filter((s) => s.method !== 'GET');
    expect(writes.map(({ key: _key, ...s }) => s)).toEqual([
      { method: 'PATCH', url: '/api/v2/calls/c%2F1', body: { starts_at: '2026-12-01T10:00:00.000Z', ends_at: '2026-12-01T10:30:00.000Z' } },
      { method: 'POST', url: '/api/v2/calls/c%2F1/end', body: {} },
      { method: 'PUT', url: '/api/v2/calls/c%2F1/stage', body: { kind: 'screen' } },
      { method: 'DELETE', url: '/api/v2/calls/c%2F1/stage', body: {} },
      { method: 'DELETE', url: '/api/v2/calls/c%2F1/bots/scout%20bot', body: {} },
    ]);
    expect(keyed()).toBe(true);
  });

  it("makes a task from an action item, tied to the call's meeting", async () => {
    answer = () => ({ task: { id: 'tk1', title: 'Send deck' } });
    await expect(makeItemTask('lm1', 'Send deck', 'human:ana')).resolves.toEqual({ id: 'tk1', title: 'Send deck' });
    await makeItemTask(null, 'Book room', 'bot:scout');
    expect(noKeys()).toEqual([
      { method: 'POST', url: '/api/v2/tasks', body: { title: 'Send deck', owner: 'human:ana', live_meeting_id: 'lm1' } },
      { method: 'POST', url: '/api/v2/tasks', body: { title: 'Book room', owner: 'bot:scout' } },
    ]);
  });
});

describe('the contract the calls are typed by', () => {
  it('refuses a misspelt or wrongly typed input, and declares what the item and calendar answers carry', () => {
    // @ts-expect-error: the spec has no `reviw` parameter
    const misspelt: OperationInput<'GET /api/v2/meetings'>['query'] = { reviw: 'live' };
    // @ts-expect-error: `review` is one of the lists, not any text
    const unknownList: OperationInput<'GET /api/v2/meetings'>['query'] = { review: 'all' };
    // @ts-expect-error: `limit` is a number
    const textLimit: OperationInput<'GET /api/v2/threads/{thread_id}/calls'>['query'] = { limit: '1' };
    // @ts-expect-error: an item edit answers {item}, not the item itself
    const bare: string = ({} as OperationAnswer<'POST /api/v2/meetings/{rid}/items/{iid}'>).text;
    // Typed only, never called: the answer here is a cast `{}`, so reading a field would throw at run time.
    const countsOf = (found: OperationAnswer<'GET /api/v2/calendar/events'>): number =>
      // @ts-expect-error: month_counts comes only for a range over 7 days with a bot's runs
      found.month_counts.length;
    // Typed only, never called: a meeting's turns, outcome and edit right are declared, so they read with their types.
    const readMeeting = (m: OperationAnswer<'GET /api/v2/meetings/{id}'>): [string[], string, boolean] => [m.turns.map((t) => t.text), m.outcome.summary, m.can_edit];
    expect([misspelt, unknownList, textLimit, bare, countsOf, readMeeting]).toHaveLength(6);
  });
});
