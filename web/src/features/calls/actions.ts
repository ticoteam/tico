import type { Call, MeetingImporterList } from '@/api/schema';
import * as z from 'zod/mini';
import { defineAction, type Ctx } from '@/actions';
import { meQuery } from '@/data';
import { callWindowControls, haptic, isCallWindow } from '@/desktop';
import { offOf, toggled, TRANSCRIPT_SOURCE_IDS, TYPES, VIEWS, whoWith, type TranscriptSource } from './model';
import {
  addToCall,
  callKeys,
  changeEndpoint,
  changeEvent,
  connectGranola,
  createEvent,
  disconnectGranola,
  dismissItem,
  editItem,
  editNote,
  endCall,
  importersQuery,
  joinCall,
  logMeeting,
  makeTask,
  meetKeys,
  removeEvent,
  reviewMeeting,
  setHours,
  setImporter,
  setMeetingSettings,
  startCall,
  startInThread,
  syncGranola,
  type MeetingItem,
  type MeetingItems,
  cancelCall,
  deleteMeeting,
  moveCall,
  scheduleCall,
  sendMeeting,
  setMeetingPrivate,
  startTitled,
} from './queries';
import { decline } from './ring';
import { claim, hear, join, leave, pickDevice, prime, setMuted, toggleMute } from './session';
import { clearStage, itemKey, keepItem, makeItemTask, setStage, takeOutAgent } from './queries';
import { callState, hideChat, setCaptions, shareScreen } from './session';

const id = (what: string) => z.string().check(z.minLength(1), z.maxLength(200), z.describe(what));
const day = z.string().check(z.regex(/^\d{4}-\d{2}-\d{2}$/), z.describe('a day, 2026-11-18'));
const when = z.string().check(z.regex(/^\d{4}-\d{2}-\d{2}T/), z.describe('an ISO time, 2026-11-18T10:30:00Z'));
const person = z.string().check(z.minLength(3), z.maxLength(200), z.regex(/^(human|bot):[^\s]+$/), z.describe('human:<id> or bot:<id>'));
const guest = z.string().check(z.minLength(3), z.maxLength(200), z.regex(/^((human|bot|team):[^\s]+|[^\s@]+@[^\s@]+)$/), z.describe('human:<id>, bot:<id>, team:<id> or an email'));

type Search = Record<string, unknown>;
const toCalendar = ({ router }: Ctx, search: (prev: Search) => Search) => router.navigate({ to: '/calendar', search });
/** This window is the desktop app's small call window. */
const smallWindow = ({ router }: Ctx) => isCallWindow(router.state.location.pathname, router.state.location.searchStr);
// The small window is its call's page already: a navigation there would drop ?window=1 and draw the whole app in it.
const openCall = (ctx: Ctx, room: string) => (smallWindow(ctx) ? undefined : ctx.router.navigate({ to: '/call/$room', params: { room } }));
const PAGE = { kind: 'page', id: '/calendar' } as const;
const SOURCES = { kind: 'dialog', id: 'meeting-sources' } as const;

/* ---------------------------------------------------------------- the calendar */

const showInput = z.strictObject({
  view: z.optional(z.enum(VIEWS)),
  date: z.optional(day),
  q: z.optional(z.string().check(z.maxLength(200), z.describe('words to find in List'))),
  review: z.optional(z.enum(['pending', 'dismissed', 'shared'] as const)),
});
const showRun = (ctx: Ctx, i: { view?: string; date?: string; q?: string; review?: string }) =>
  toCalendar(ctx, (prev) => {
    const next: Search = { ...prev, view: i.view ?? (i.q || i.review ? 'list' : prev.view), date: i.date ?? prev.date };
    if (i.q !== undefined) next.q = i.q || undefined;
    if (i.review !== undefined) next.review = i.review;
    return next;
  });

export const show = defineAction({
  id: 'calls.show',
  title: 'Show the calendar',
  kind: 'view',
  input: showInput,
  run: showRun,
  show: showRun,
  did: ({ view, q }) => (q ? `Searched meetings for ${q}` : view ? `Opened Calendar, ${view === '3day' ? '3 days' : view}` : 'Opened Calendar'),
  target: () => PAGE,
});

export const openEvent = defineAction({
  id: 'calls.openEvent',
  title: 'Open an event',
  kind: 'view',
  input: z.strictObject({ id: id('an occurrence id') }),
  run: (ctx, { id }) => toCalendar(ctx, (prev) => ({ ...prev, panel: `event:${id}` })),
  did: () => 'Opened the event',
  target: ({ id }) => ({ kind: 'event', id }),
});

export const openMeeting = defineAction({
  id: 'calls.openMeeting',
  title: 'Open a meeting',
  kind: 'view',
  input: z.strictObject({ id: id('a meeting id') }),
  run: (ctx, { id }) => toCalendar(ctx, (prev) => ({ ...prev, view: 'list', panel: `meeting:${id}` })),
  did: () => 'Opened the meeting',
  target: ({ id }) => ({ kind: 'meeting', id }),
});

export const closePanel = defineAction({
  id: 'calls.closePanel',
  title: 'Close the event',
  kind: 'view',
  input: z.strictObject({}),
  run: (ctx) => toCalendar(ctx, ({ panel: _, ...rest }) => rest),
  target: () => PAGE,
});

const eventInput = {
  title: z.string().check(z.minLength(1), z.maxLength(300)),
  start: when,
  minutes: z.int().check(z.minimum(5), z.maximum(1440)),
  with: z.optional(z.array(guest).check(z.maxLength(100))),
  meet: z.optional(z.boolean()),
  /** It lasts the day of its start, as this device's clock has it, and `days` in all. */
  allDay: z.optional(z.boolean()),
  days: z.optional(z.int().check(z.minimum(1), z.maximum(366))),
};
const fields = (i: { title: string; start: string; minutes: number; with?: string[]; meet?: boolean; allDay?: boolean; days?: number; calendar?: string }) => ({
  title: i.title,
  start: new Date(i.start),
  minutes: i.minutes,
  attendees: i.with ?? [],
  meet: !!i.meet,
  ...(i.allDay === undefined ? {} : { allDay: i.allDay }),
  ...(i.days === undefined ? {} : { days: i.days }),
  ...(i.calendar === undefined ? {} : { calendar: i.calendar }),
});
const calendarRef = z.string().check(z.maxLength(300), z.regex(/^(human|bot|shared|google):[^\s,]+$/), z.describe('a calendar’s ref from the calendars list'));
export const newEvent = defineAction({
  id: 'calls.createEvent',
  title: 'Add an event',
  kind: 'change',
  input: z.strictObject({ ...eventInput, calendar: z.optional(calendarRef) }),
  run: async (ctx, input) => {
    const o = await createEvent(fields(input));
    const mine = myId(ctx);
    // The new event is on screen whatever the filter had put away.
    await toCalendar(ctx, (prev) => {
      const off = typeof prev.off === 'string' ? prev.off : undefined;
      return {
        ...prev,
        panel: `event:${o.occurrence_id}`,
        off: offOf(off).includes('meeting') ? toggled(TYPES, off, 'meeting') : off,
        who: whoWith(typeof prev.who === 'string' ? prev.who : undefined, input.calendar ?? mine ?? '', mine),
      };
    });
    return o;
  },
  did: ({ title }) => `Added ${title}`,
  target: (_i, o) => (o ? { kind: 'event', id: o.occurrence_id } : PAGE),
});

export const editEvent = defineAction({
  id: 'calls.changeEvent',
  title: 'Change an event',
  kind: 'change',
  input: z.strictObject({ id: id('an occurrence id'), ...eventInput }),
  run: (_ctx, { id, ...input }) => changeEvent(id, fields(input)),
  did: ({ title }) => `Changed ${title}`,
  target: ({ id }) => ({ kind: 'event', id }),
});

export const deleteEvent = defineAction({
  id: 'calls.removeEvent',
  title: 'Remove an event',
  kind: 'change',
  input: z.strictObject({ id: id('an occurrence id') }),
  run: async (ctx, { id }) => {
    await removeEvent(id);
    await toCalendar(ctx, ({ panel: _, ...rest }) => rest);
  },
  did: () => 'Removed the event',
  target: () => PAGE,
});

/* ---------------------------------------------------------------- working hours and booking links */

const hhmm = z.string().check(z.regex(/^([01]\d|2[0-3]):[0-5]\d$/), z.describe('a time of day, 09:00'));
const zone = z.string().check(z.minLength(1), z.maxLength(64), z.describe('an IANA time zone, America/Los_Angeles'));
const weekday = z.enum(['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun'] as const);

export const setHoursAction = defineAction({
  id: 'calls.setHours',
  title: 'Change someone’s working hours',
  kind: 'change',
  input: z.strictObject({
    person: z.string().check(z.maxLength(200), z.regex(/^human:[^\s]+$/), z.describe('human:<id>; the owner and admins may change anyone’s')),
    starts: z.optional(hhmm),
    ends: z.optional(hhmm),
    days: z.optional(z.array(weekday).check(z.minLength(1), z.maxLength(7))),
    zone: z.optional(zone),
  }),
  run: (_ctx, i) =>
    setHours(i.person, {
      ...(i.starts ? { work_starts: i.starts } : {}),
      ...(i.ends ? { work_ends: i.ends } : {}),
      ...(i.days ? { work_days: i.days.join(',') } : {}),
      ...(i.zone ? { time_zone: i.zone } : {}),
    }),
  did: () => 'Changed the working hours',
  target: () => PAGE,
});

const question = z.strictObject({
  id: z.string().check(z.regex(/^[a-z][a-z0-9_]{0,39}$/), z.describe('the answer’s name, lower case')),
  label: z.string().check(z.minLength(1), z.maxLength(200)),
  required: z.boolean(),
  max: z.int().check(z.minimum(1), z.maximum(2000)),
  choices: z.nullable(z.array(z.string().check(z.minLength(1), z.maxLength(200))).check(z.maxLength(50))),
});

const minutesBefore = z.array(z.literal([15, 60, 120, 1440, 2880])).check(z.maxLength(3));

/** Every field saves on its own: what is left out stays as it is. */
export const changeLinkAction = defineAction({
  id: 'calls.changeLink',
  title: 'Change a booking link’s rules',
  kind: 'change',
  input: z.strictObject({
    slug: z.string().check(z.regex(/^[a-z0-9-]{2,60}$/), z.describe('the endpoint’s slug')),
    on: z.optional(z.boolean()),
    url: z.optional(z.string().check(z.maxLength(2000), z.regex(/^(https:\/\/\S+)?$/), z.describe('the page where guests book, https://…; empty takes it away'))),
    hosts: z.optional(z.array(z.string().check(z.maxLength(200), z.regex(/^human:[^\s]+$/), z.describe('human:<id>'))).check(z.minLength(1), z.maxLength(20))),
    rules: z.optional(z.string().check(z.maxLength(8000), z.describe('plain English for the decision model'))),
    minutes: z.optional(z.int().check(z.minimum(5), z.maximum(480))),
    step: z.optional(z.int().check(z.minimum(5), z.maximum(240))),
    buffer: z.optional(z.int().check(z.minimum(0), z.maximum(240), z.describe('free minutes kept before and after a meeting'))),
    min_notice_minutes: z.optional(z.int().check(z.minimum(0), z.maximum(20_160), z.describe('the shortest notice'))),
    per_person: z.optional(z.int().check(z.minimum(1), z.maximum(10), z.describe('upcoming bookings one email address may hold'))),
    /** null: each host’s own working hours alone. */
    hours: z.optional(z.nullable(z.strictObject({ days: z.array(weekday).check(z.minLength(1), z.maxLength(7)), starts: hhmm, ends: hhmm, time_zone: zone }))),
    questions: z.optional(z.array(question).check(z.maxLength(20))),
    reminders: z.optional(z.strictObject({ email_minutes_before: minutesBefore, sms_minutes_before: minutesBefore })),
  }),
  // Who can take the company's time, and the page guests are sent to: the person's own press.
  tico: false,
  run: (_ctx, { slug, on, url, hosts, rules, ...policy }) =>
    changeEndpoint(slug, {
      ...(on === undefined ? {} : { archived: !on }),
      ...(url === undefined ? {} : { booking_url: url }),
      ...(hosts ? { hosts } : {}),
      ...(rules === undefined ? {} : { rules }),
      ...(Object.keys(policy).length ? { policy } : {}),
    }),
  did: ({ on }) => (on === undefined ? 'Changed the booking link' : on ? 'Turned the booking link on' : 'Turned the booking link off'),
  target: () => PAGE,
});

/* ---------------------------------------------------------------- meetings */

const itemOf = ({ queryClient }: Ctx, meeting: string, item: string): MeetingItem => {
  const d = queryClient.getQueryData<MeetingItems>(meetKeys.items(meeting));
  const found = d && [...d.sections.doc, ...d.sections.task, ...d.sections.feature].find((x) => x.id === item);
  if (!found) throw new Error('not_found: that item is not on screen');
  return found;
};

export const dismissMeetingItem = defineAction({
  id: 'calls.dismissItem',
  title: 'Hide a meeting item',
  kind: 'change',
  input: z.strictObject({ meeting: id('a meeting id'), item: id('an item id') }),
  run: (ctx, { meeting, item }) => dismissItem(meeting, itemOf(ctx, meeting, item)),
  did: () => 'Hid it',
  target: ({ meeting }) => ({ kind: 'meeting', id: meeting }),
});

export const editMeetingItem = defineAction({
  id: 'calls.editItem',
  title: 'Reword a meeting item',
  kind: 'change',
  input: z.strictObject({ meeting: id('a meeting id'), item: id('an item id'), text: z.string().check(z.minLength(1), z.maxLength(2000)) }),
  run: (ctx, { meeting, item, text }) => editItem(meeting, itemOf(ctx, meeting, item), text),
  did: () => 'Changed it',
  target: ({ meeting }) => ({ kind: 'meeting', id: meeting }),
});

export const editNotes = defineAction({
  id: 'calls.editNote',
  title: 'Write notes on a meeting',
  kind: 'change',
  input: z.strictObject({ meeting: id('a meeting id'), note: z.string().check(z.maxLength(20000)) }),
  run: (_ctx, { meeting, note }) => editNote(meeting, note),
  did: () => 'Saved the notes',
  target: ({ meeting }) => ({ kind: 'meeting', id: meeting }),
});

export const review = defineAction({
  id: 'calls.review',
  title: 'Share or put away a meeting',
  kind: 'change',
  input: z.strictObject({
    meeting: id('a meeting id'),
    action: z.enum(['approve', 'dismiss', 'restore'] as const),
    // Sharing only: who sees it once shared, and the agent that files its tasks then ('auto': Tico routes it).
    private: z.optional(z.boolean()),
    send: z.optional(z.string().check(z.minLength(4), z.maxLength(200), z.regex(/^(auto|bot:\S+)$/), z.describe('auto or bot:<id>'))),
  }),
  // Sharing shows a meeting only the person saw to the whole company: their own press.
  can: (ctx, { action }) => !(ctx.via === 'tico' && action === 'approve'),
  run: (_ctx, { meeting, action, private: hidden, send }) =>
    reviewMeeting(meeting, action, action === 'approve' ? { private: hidden, send_to: send && send !== 'auto' ? send.slice(4) : send } : {}),
  did: ({ action, send }) =>
    action === 'approve' ? (send ? 'Shared and sent the meeting' : 'Shared the meeting') : action === 'dismiss' ? 'Put the meeting away' : 'Brought the meeting back',
  target: ({ meeting }) => ({ kind: 'meeting', id: meeting }),
});

export const makeMeetingTask = defineAction({
  id: 'calls.makeTask',
  title: 'Make a task from a meeting',
  kind: 'change',
  input: z.strictObject({ meeting: id('a meeting id'), item: id('an item id') }),
  run: (ctx, { meeting, item }) => makeTask(meeting, itemOf(ctx, meeting, item)),
  did: () => 'Made the task',
  target: ({ meeting }) => ({ kind: 'meeting', id: meeting }),
});

/* ---------------------------------------------------------------- calls */

// The microphone opens only from the person's own press: these are never Tico's. prime() runs before the first await,
// so it is still inside the press when the browser asks.
async function openAndJoin(ctx: Ctx, id: string, attempt: number): Promise<void> {
  if (!claim(id, attempt)) return;
  await openCall(ctx, id);
  await join(id, attempt);
}

async function startVoiceCall(ctx: Ctx, create: () => Promise<Call>): Promise<Call> {
  const attempt = prime(null);
  const call = await create().catch((e: unknown) => {
    void leave(attempt);
    throw e;
  });
  await openAndJoin(ctx, call.id, attempt);
  return call;
}

export const startCallAction = defineAction({
  id: 'calls.start',
  title: 'Start a call',
  kind: 'change',
  tico: false,
  input: z.strictObject({ with: z.array(person).check(z.maxLength(50)) }),
  run: (ctx, input) => startVoiceCall(ctx, () => startCall(input.with)),
  did: () => 'Started the call',
});

/** A tab opened inside the press (a pop-up blocker lets that one through); it goes to the Meet once the server answers. */
function blankTab(): Window | null {
  try {
    const tab = window.open('', '_blank');
    if (tab) tab.opener = null;
    return tab;
  } catch {
    return null;
  }
}
function sendTab(tab: Window | null, url: string | null | undefined): void {
  if (!url) return void tab?.close();
  if (tab && !tab.closed) tab.location.href = url;
  else window.open(url, '_blank', 'noopener');
}
/** A Google Meet: the server notes the join and answers its link, which opens in the tab the press made. */
async function intoMeet(tab: Window | null, run: () => Promise<{ url?: string | null; call?: Call }>, fallback?: string | null): Promise<void> {
  try {
    const r = await run();
    sendTab(tab, r.url || r.call?.join_url || fallback);
  } catch (e) {
    tab?.close();
    throw e;
  }
}

/** Start a call in a thread: a voice call rings its people and brings in the agents picked; a Google Meet takes people only. */
export const startInThreadAction = defineAction({
  id: 'calls.startIn',
  title: 'Start a call in a thread',
  kind: 'change',
  tico: false,
  input: z.strictObject({ thread: id('a thread id'), meet: z.optional(z.boolean()), agents: z.optional(z.array(person).check(z.maxLength(50))) }),
  run: async (ctx, { thread, meet, agents = [] }) => {
    if (meet) {
      const tab = blankTab();
      let call: Call | undefined;
      await intoMeet(tab, async () => {
        call = await startInThread(thread, 'google_meet', []);
        return { call };
      });
      return call;
    }
    return startVoiceCall(ctx, () => {
      const bots = agents.filter((a) => a.startsWith('bot:')).map((a) => a.slice(4));
      return startInThread(thread, 'tico', bots);
    });
  },
  did: () => 'Started the call',
});

export const endCallAction = defineAction({
  id: 'calls.end',
  title: 'End a call for everyone',
  kind: 'change',
  input: z.strictObject({ id: id('a call id') }),
  // For everyone at once: a started call by its starter only (calls.may_end), for Tico as for a click.
  can: (ctx, { id }) => {
    const c = ctx.queryClient.getQueryData<Call>(callKeys.one(id));
    const me = ctx.queryClient.getQueryData(meQuery.queryKey)?.id;
    return !c || c.state === 'scheduled' || !me || c.connector === me;
  },
  run: (_ctx, { id }) => endCall(id),
  did: () => 'Ended the call',
});

export const joinCallAction = defineAction({
  id: 'calls.join',
  title: 'Join a call',
  kind: 'change',
  tico: false,
  input: z.strictObject({ id: id('a call id') }),
  run: async (ctx, { id }) => {
    const known = ctx.queryClient.getQueryData<Call>(callKeys.one(id));
    if (known?.provider === 'google_meet') return intoMeet(blankTab(), () => joinCall(id), known.join_url);
    const attempt = prime(id);
    await openAndJoin(ctx, id, attempt);
  },
  did: () => 'Joined the call',
});

export const openCallAction = defineAction({
  id: 'calls.open',
  title: 'Open a call',
  kind: 'view',
  input: z.strictObject({ id: id('a call id') }),
  run: (ctx, { id }) => openCall(ctx, id),
  show: (ctx, { id }) => openCall(ctx, id),
  did: () => 'Opened the call',
  target: ({ id }) => ({ kind: 'page', id: `/call/${id}` }),
});

export const mute = defineAction({
  id: 'calls.mute',
  title: 'Mute',
  kind: 'change',
  tico: false,
  input: z.strictObject({ on: z.boolean() }),
  run: (_ctx, { on }) => setMuted(on),
  did: ({ on }) => (on ? 'Muted' : 'Unmuted'),
});

/** The phone's lip and the bar press this: mute if on, unmute if off. */
export const toggleMuteAction = defineAction({
  id: 'calls.toggleMute',
  title: 'Mute or unmute',
  kind: 'change',
  tico: false,
  input: z.strictObject({}),
  run: () => {
    haptic('medium');
    return toggleMute();
  },
});

export const addPeople = defineAction({
  id: 'calls.add',
  title: 'Add to a call',
  kind: 'change',
  input: z.strictObject({ id: id('a call id'), with: z.array(person).check(z.maxLength(50)) }),
  run: (_ctx, i) => addToCall(i.id, i.with),
  did: ({ with: w }) => (w.length === 1 ? 'Added one to the call' : `Added ${w.length} to the call`),
  target: ({ id }) => ({ kind: 'page', id: `/call/${id}` }),
});

export const declineAction = defineAction({
  id: 'calls.decline',
  title: 'Decline a call',
  kind: 'change',
  input: z.strictObject({ id: id('a call id') }),
  run: (_ctx, { id }) => decline(id),
  did: () => 'Declined the call',
});

export const device = defineAction({
  id: 'calls.device',
  title: 'Pick a microphone',
  kind: 'change',
  tico: false,
  input: z.strictObject({ id: id('a device id') }),
  run: (_ctx, { id }) => pickDevice(id),
});

export const hearAction = defineAction({
  id: 'calls.hear',
  title: 'Turn on the call’s sound',
  kind: 'change',
  tico: false,
  input: z.strictObject({}),
  run: () => hear(),
});

export const leaveAction = defineAction({
  id: 'calls.leave',
  title: 'Leave the call',
  kind: 'change',
  input: z.strictObject({}),
  run: () => leave(),
  did: () => 'Left the call',
});

/* ---------------------------------------------------------------- the desktop app's small call window (platforms.md 4.6)
   Moving the call into it is the shell's `shell.openCallWindow`. These two live in the small window itself. */

const NO_WINDOW = 'not_here: only the desktop app’s small call window';

export const keepOnTop = defineAction({
  id: 'calls.keepOnTop',
  title: 'Keep the call window on top',
  kind: 'view',
  tico: false,
  input: z.strictObject({ on: z.boolean() }),
  can: (ctx) => !!callWindowControls() && smallWindow(ctx),
  run: async (_ctx, { on }) => {
    const w = callWindowControls();
    if (!w) throw new Error(NO_WINDOW);
    await w.setOnTop(on);
  },
  did: ({ on }) => (on ? 'Kept the call on top' : 'Let the call go behind'),
});

/** The small window closes and the main window takes the call again: the room moves, so this one leaves it first and
    the main window joins on hearing 'return'. */
export const backToApp = defineAction({
  id: 'calls.backToApp',
  title: 'Move the call back to the app',
  kind: 'view',
  tico: false,
  input: z.strictObject({}),
  can: (ctx) => !!callWindowControls() && smallWindow(ctx),
  run: async () => {
    const w = callWindowControls();
    if (!w) throw new Error(NO_WINDOW);
    await leave();
    // 'return': the main window takes the call; a plain close() would end as 'closed' (left)
    await w.close('return');
  },
  did: () => 'Moved the call back to the app',
});

/* ---------------------------------------------------------------- meetings brought in: logged, Granola, settings */

export const logMeetingAction = defineAction({
  id: 'calls.logMeeting',
  title: 'Log a meeting',
  kind: 'change',
  input: z.strictObject({
    title: z.optional(z.string().check(z.maxLength(300), z.describe('a title'))),
    start: z.optional(when),
    with: z.optional(z.array(z.string().check(z.minLength(1), z.maxLength(200), z.describe('a name or an email'))).check(z.maxLength(100))),
    notes: z.optional(z.string().check(z.maxLength(200_000), z.describe('notes, in markdown'))),
    transcript: z.optional(z.string().check(z.maxLength(2_000_000), z.describe('a transcript: Name: text, WebVTT, SRT or JSON'))),
    /** Where the transcript came from (upload when left out). */
    source: z.optional(z.enum(TRANSCRIPT_SOURCE_IDS as readonly TranscriptSource[])),
    recording: z.optional(z.string().check(z.maxLength(2000), z.regex(/^https:\/\/\S+$/), z.describe('a recording link, https://…'))),
    private: z.optional(z.boolean()),
    /** An agent to hand it to once filed ('auto': Tico routes it). */
    send: z.optional(z.string().check(z.minLength(4), z.maxLength(200), z.regex(/^(auto|bot:\S+)$/), z.describe('auto or bot:<id>'))),
  }),
  run: async (ctx, i) => {
    if (!i.notes?.trim() && !i.transcript?.trim()) throw new Error('empty: add notes or a transcript');
    const transcript = i.transcript?.trim() ? i.transcript : undefined;
    const m = await logMeeting({
      title: i.title?.trim() || undefined,
      started_at: i.start,
      participants: i.with?.length ? i.with : undefined,
      notes: i.notes?.trim() || undefined,
      transcript,
      source: transcript ? i.source : undefined,
      media_url: transcript ? i.recording : undefined,
      private: i.private || undefined,
      send_to: i.send && i.send !== 'auto' ? i.send.slice(4) : i.send,
    });
    if (m.id) await toCalendar(ctx, (prev) => ({ ...prev, view: 'list', panel: `meeting:${m.id}` }));
    return m;
  },
  did: ({ title }) => (title ? `Logged ${title}` : 'Logged a meeting'),
  target: (_i, m) => (m?.id ? { kind: 'meeting', id: m.id } : PAGE),
});

const share = z.enum(['default', 'review', 'auto'] as const);
export const meetingSettingsAction = defineAction({
  id: 'calls.meetingSettings',
  title: 'Change meeting settings',
  kind: 'change',
  input: z.strictObject({ mine: share, team: z.optional(z.enum(['review', 'auto'] as const)) }),
  // Sharing at once shows every meeting brought in to the company without a look first: the person's own press.
  can: (ctx, { mine, team }) => !(ctx.via === 'tico' && (mine === 'auto' || team === 'auto')),
  run: (_ctx, { mine, team }) => setMeetingSettings({ auto_share: mine === 'default' ? null : mine === 'auto', ...(team ? { review_default: team } : {}) }),
  did: ({ mine }) => (mine === 'auto' ? 'Set meetings to share at once' : mine === 'review' ? 'Set meetings to wait for review' : 'Set meetings to the company default'),
});

// Signing in to Granola is the person's own: the code it gives must reach only their screen.
export const connectGranolaAction = defineAction({
  id: 'calls.connectGranola',
  title: 'Connect Granola',
  kind: 'change',
  tico: false,
  input: z.strictObject({}),
  run: () => connectGranola(),
  did: () => 'Started connecting Granola',
});

/** Turn a meeting importer on or off, or move it to another computer. Left out, the computer stays, or is the first online one. */
export const setImporterAction = defineAction({
  id: 'calls.setImporter',
  title: 'Turn a meeting importer on or off',
  kind: 'change',
  input: z.strictObject({
    source: id('an importer: zoom, google-meet or granola'),
    on: z.boolean(),
    computer: z.optional(id('a computer id from the importers list')),
  }),
  can: ({ queryClient }) => queryClient.getQueryData(meQuery.queryKey)?.role === 'owner',
  run: async ({ queryClient }, { source, on, computer }) => {
    const d = queryClient.getQueryData<MeetingImporterList>(importersQuery.queryKey) ?? (await queryClient.fetchQuery(importersQuery));
    const now = d.importers.find((i) => i.source === source);
    if (!now) throw new Error('not_found: no such importer');
    const runner = computer ?? (now.runner_id || (d.computers.find((c) => c.online) ?? d.computers[0])?.id || '');
    if (on && !runner) throw new Error('no_computer: add a computer first');
    return setImporter(source, { enabled: on, runner_id: runner });
  },
  did: ({ on }) => (on ? 'Turned the importer on' : 'Turned the importer off'),
  target: () => SOURCES,
});

export const syncGranolaAction = defineAction({
  id: 'calls.syncGranola',
  title: 'Sync Granola now',
  kind: 'change',
  input: z.strictObject({}),
  run: () => syncGranola(),
  did: () => 'Asked Granola for new notes',
});

export const disconnectGranolaAction = defineAction({
  id: 'calls.disconnectGranola',
  title: 'Remove Granola',
  kind: 'change',
  input: z.strictObject({}),
  // Only a person can connect it again (above), so removing it is the person's own press too.
  tico: false,
  run: () => disconnectGranola(),
  did: () => 'Removed Granola',
});

/* ---------------------------------------------------------------- a meeting's details: who sees it, its agent, its tasks */

const meetingId = id('a meeting id');

export const setPrivateAction = defineAction({
  id: 'calls.setPrivate',
  title: 'Make a meeting private or the team’s',
  kind: 'change',
  input: z.strictObject({ meeting: meetingId, private: z.boolean() }),
  // Opening a meeting to the whole company is the person's own press; keeping it private is not.
  can: (ctx, i) => !(ctx.via === 'tico' && !i.private),
  run: (_ctx, i) => setMeetingPrivate(i.meeting, i.private),
  did: (i) => (i.private ? 'Made the meeting private' : 'Showed the meeting to the team'),
  target: ({ meeting }) => ({ kind: 'meeting', id: meeting }),
});

export const sendMeetingAction = defineAction({
  id: 'calls.sendMeeting',
  title: 'Send a meeting to an agent',
  kind: 'change',
  input: z.strictObject({ meeting: meetingId, agent: z.string().check(z.minLength(5), z.maxLength(200), z.regex(/^bot:[^\s]+$/), z.describe('bot:<id>')) }),
  run: (_ctx, { meeting, agent }) => sendMeeting(meeting, agent.slice(4)),
  did: () => 'Sent the meeting to the agent',
  target: ({ meeting }) => ({ kind: 'meeting', id: meeting }),
});

export const deleteMeetingAction = defineAction({
  id: 'calls.deleteMeeting',
  title: 'Delete a meeting',
  kind: 'change',
  // It cannot be undone from the app: the person's own press.
  tico: false,
  input: z.strictObject({ meeting: meetingId }),
  run: async (ctx, { meeting }) => {
    await deleteMeeting(meeting);
    await toCalendar(ctx, ({ panel: _, ...rest }) => rest);
  },
  did: () => 'Deleted the meeting',
  target: () => PAGE,
});

/* ---------------------------------------------------------------- booked calls */

const callWith = z.array(person).check(z.maxLength(50));

/** A voice call now, from New call: its title kept. The microphone opens on the person's own press. */
export const startNowAction = defineAction({
  id: 'calls.startNow',
  title: 'Start a voice call now',
  kind: 'change',
  tico: false,
  input: z.strictObject({ with: callWith, title: z.optional(z.string().check(z.maxLength(200))) }),
  run: (ctx, i) => startVoiceCall(ctx, () => startTitled(i.with, i.title?.trim() ?? '')),
  did: () => 'Started the call',
});

export const scheduleAction = defineAction({
  id: 'calls.schedule',
  title: 'Book a voice call',
  kind: 'change',
  input: z.strictObject({
    with: callWith,
    title: z.optional(z.string().check(z.maxLength(200))),
    start: when,
    minutes: z.int().check(z.minimum(5), z.maximum(1440)),
  }),
  run: (_ctx, i) => {
    if (!i.with.length) throw new Error('empty: pick who the call is with');
    const at = new Date(i.start);
    if (at.getTime() < Date.now() - 60_000) throw new Error('past: pick a time from now on');
    return scheduleCall(i.with, i.title?.trim() ?? '', at, i.minutes);
  },
  did: ({ title }) => (title?.trim() ? `Booked ${title.trim()}` : 'Booked the call'),
  target: () => PAGE,
});

export const moveCallAction = defineAction({
  id: 'calls.moveCall',
  title: 'Change a booked call’s time',
  kind: 'change',
  input: z.strictObject({ id: id('a call id'), start: when, minutes: z.int().check(z.minimum(5), z.maximum(1440)) }),
  run: (_ctx, i) => moveCall(i.id, new Date(i.start), i.minutes),
  did: () => 'Changed the call’s time',
  target: () => PAGE,
});

export const cancelCallAction = defineAction({
  id: 'calls.cancel',
  title: 'Cancel a booked call',
  kind: 'change',
  input: z.strictObject({ id: id('a call id') }),
  run: async (ctx, { id }) => {
    await cancelCall(id);
    await toCalendar(ctx, ({ panel: _, ...rest }) => rest);
  },
  did: () => 'Canceled the call',
  target: () => PAGE,
});

/* ---------------------------------------------------------------- on the call: show, agents, captions, items after it */

const cachedCall = (ctx: Ctx, id: string) => ctx.queryClient.getQueryData<Call>(callKeys.one(id));
const myId = (ctx: Ctx) => ctx.queryClient.getQueryData(meQuery.queryKey)?.id;

export const shareAction = defineAction({
  id: 'calls.share',
  title: 'Share my screen on the call, or stop',
  kind: 'change',
  // It sends what is on the person's own screen to everyone in the call, from the browser's picker: their own press.
  tico: false,
  input: z.strictObject({ id: id('a call id'), on: z.boolean() }),
  run: async (ctx, { id, on }) => {
    if (!on) return stopShowing(ctx, id);
    if (!(await shareScreen(true))) return;
    await setStage(id, { kind: 'screen' }).catch(async (e: unknown) => {
      await shareScreen(false);
      throw e;
    });
  },
  did: ({ on }) => (on ? 'Shared the screen' : 'Stopped sharing'),
});

/** My screen stops, then what I showed (or, for the starter, what anyone showed) leaves the stage. */
async function stopShowing(ctx: Ctx, id: string): Promise<void> {
  await shareScreen(false);
  const c = cachedCall(ctx, id);
  const me = callState().me ?? myId(ctx);
  if (c?.stage && (c.stage.by === me || c.connector === me)) await clearStage(id);
}

export const stopShowAction = defineAction({
  id: 'calls.stopShow',
  title: 'Stop showing on the call',
  kind: 'change',
  input: z.strictObject({ id: id('a call id') }),
  run: (ctx, { id }) => stopShowing(ctx, id),
  did: () => 'Stopped showing',
});

export const captionsAction = defineAction({
  id: 'calls.captions',
  title: 'Show or hide captions in the call bar',
  kind: 'view',
  input: z.strictObject({ on: z.boolean() }),
  run: (_ctx, { on }) => setCaptions(on),
  did: ({ on }) => (on ? 'Captions on' : 'Captions off'),
});

export const takeOutAction = defineAction({
  id: 'calls.takeOut',
  title: 'Take an agent out of the call',
  kind: 'change',
  input: z.strictObject({ id: id('a call id'), agent: id('the agent’s id in the call') }),
  run: (_ctx, { id, agent }) => takeOutAgent(id, agent),
  did: () => 'Took the agent out',
  target: ({ id }) => ({ kind: 'page', id: `/call/${id}` }),
});

const item = { id: id('a call id'), owner: z.string().check(z.maxLength(200)), title: z.string().check(z.minLength(1), z.maxLength(2000)) };

export const makeItemTaskAction = defineAction({
  id: 'calls.makeItemTask',
  title: 'Make a task from a call’s action item',
  kind: 'change',
  input: z.strictObject(item),
  run: async (ctx, i) => {
    const task = await makeItemTask(cachedCall(ctx, i.id)?.meeting_id ?? null, i.title, i.owner || myId(ctx) || '');
    keepItem(i.id, itemKey(i), task.id);
    return task;
  },
  did: (i) => `Made ${i.title}`,
});

export const hideItemAction = defineAction({
  id: 'calls.hideItem',
  title: 'Hide a call’s action item',
  kind: 'view',
  input: z.strictObject(item),
  run: (_ctx, i) => keepItem(i.id, itemKey(i), ''),
  did: () => 'Hid the item',
});

export const hideChatAction = defineAction({
  id: 'calls.hideChat',
  title: 'Close the call’s chat beside the page',
  kind: 'view',
  input: z.strictObject({}),
  run: () => hideChat(),
  did: () => 'Closed the chat',
});
