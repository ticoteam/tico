import { fmtDate, fmtHours } from '@/lib';
import type { ExactCheck, Hook, OnlyIf, OrgRule, Routine, Run, StageRule, Trigger } from './types';

/* Plain words for what the server stores: a schedule, a trigger, a stage rule's When / If / Then. Ported from the old
   app (ui/app/format.ts cronWords, ui/app/automations.ts auCronWords and auSource, ui/app/stage-rules.ts srParts),
   with "agent" where it said "bot". */

/** Who runs it: the agent that takes the turn, or the owner. */
export const runnerOf = (r: Routine) => r.steps?.find((s) => s.type === 'bot_turn')?.bot ?? r.owner_id ?? null;

/** On: not turned off, not paused by the run guard, and its end date not passed. */
export const isOn = (r: Pick<Routine, 'enabled' | 'paused' | 'ended'>) => r.enabled !== false && !r.paused && !r.ended;

/** The last day it runs: the day before its end time (an end set here is the midnight after the picked day). */
export const lastDay = (endsAt: string) => new Date(new Date(endsAt).getTime() - 1);

/** The midnight after `day` in the viewer's zone, as a UTC time: it runs through that day. */
export const endAfter = (day: Date) => new Date(day.getFullYear(), day.getMonth(), day.getDate() + 1).toISOString();

/** "Ended Nov 28". */
export const endedWords = (r: Pick<Routine, 'ends_at'>) => `Ended ${r.ends_at ? fmtDate(lastDay(r.ends_at)) : ''}`.trim();

/** The task or thread a run made: the first one a step names. */
export function runLink(run: Pick<Run, 'steps'>): string | undefined {
  for (const s of run.steps ?? []) {
    const o = s.outputs;
    const task = o?.ref ?? o?.turn?.task;
    if (typeof task === 'string' && task) return `/task/${encodeURIComponent(task)}`;
    if (typeof o?.thread === 'string' && o.thread) return `/threads/${encodeURIComponent(o.thread)}`;
  }
  return undefined;
}

const DAYS = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];
const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
const LONG_DAYS = ['Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday'];

export const cap = (s: string) => s.charAt(0).toUpperCase() + s.slice(1);

/** Server text people read: "bot" said as "agent" (the app's word). */
export const agentWords = (s: string) =>
  s.replace(/\b([Bb])ots?\b/g, (w, b: string) => (b === 'B' ? 'Agent' : 'agent') + (w.endsWith('s') ? 's' : '')).replace(/\ba agent/g, 'an agent').replace(/\bA agent/g, 'An agent');

const clockAt = (h: number, m: number) => `${h % 12 || 12}:${String(m).padStart(2, '0')} ${h < 12 ? 'AM' : 'PM'}`;

/** Several minutes of each hour ("every hour at :17 and :47"), or some hours of the day, first run to last ("every 15
    minutes, 6:00 AM to 9:45 PM"); null for any other. */
function hourWords(mi: string, hr: string): string | null {
  if (hr === '*' && /^\d+(,\d+)+$/.test(mi)) {
    const at = mi.split(',').map(Number).sort((a, b) => a - b).map((m) => `:${String(m).padStart(2, '0')}`);
    return `every hour at ${at.slice(0, -1).join(', ')} and ${at.at(-1)}`;
  }
  const span = /^(\d+)-(\d+)(?:\/(\d+))?$/.exec(hr);
  if (!span) return null;
  const [from, to, step] = [Number(span[1]), Number(span[2]), Number(span[3] ?? 1)];
  if (from >= to || to > 23 || !step) return null;
  const each = /^\*\/(\d+)$/.exec(mi);
  if (each && step === 1 && +each[1]! > 0 && +each[1]! < 60)
    return `every ${+each[1]!} minutes, ${clockAt(from, 0)} to ${clockAt(to, 59 - (59 % +each[1]!))}`;
  if (!/^\d+$/.test(mi)) return null;
  return `every ${step > 1 ? `${step} hours` : 'hour'}, ${clockAt(from, +mi)} to ${clockAt(to - ((to - from) % step), +mi)}`;
}

/** "every day at 9 AM", "weekdays at 3:30 PM", "every 15 minutes"; anything else comes back as the cron (format.ts:110). */
export function cronWords(expr: string): string {
  const f = expr.trim().split(/\s+/);
  if (f.length !== 5) return expr;
  const [mi = '', hr = '', dom = '', mon = '', dow = ''] = f;
  if (mon === '*' && dom === '*' && dow === '*') {
    if (/^\*\/\d+$/.test(mi) && hr === '*') return `every ${mi.slice(2)} minutes`;
    if (/^\d+$/.test(mi) && hr === '*') return +mi ? `every hour at :${mi.padStart(2, '0')}` : 'every hour';
    if (/^\d+$/.test(mi) && /^\*\/\d+$/.test(hr)) return `every ${hr.slice(2)} hours` + (+mi ? ` at :${mi.padStart(2, '0')}` : '');
    const some = hourWords(mi, hr);
    if (some) return some;
  }
  const month = /^\d{1,2}$/.test(mon) ? MONTHS[+mon - 1] : undefined;
  if (!/^\d+$/.test(mi) || (mon !== '*' && !month)) return expr;
  // "7:00 AM"; several read "1:30 AM, 9:30 AM and 5:30 PM" (rules.md: times like 10:15 AM)
  const clock = (h: number) => clockAt(h, +mi);
  const all = hr.split(',').every((h) => /^\d+$/.test(h)) ? hr.split(',').map((h) => clock(+h)) : null;
  const times = all && (all.length > 1 ? `${all.slice(0, -1).join(', ')} and ${all.at(-1)}` : all[0]);
  if (!times) return expr;
  const days = (d: string): string[] | null => {
    const out: string[] = [];
    for (const part of d.split(',')) {
      const m = /^([0-7])(?:-([0-7]))?$/.exec(part);
      if (!m) return null;
      const a = Number(m[1]);
      const b = m[2] === undefined ? a : Number(m[2]);
      if (a > b) return null;
      for (let i = a; i <= b; i++) out.push(DAYS[i]!);
    }
    return out;
  };
  let when: string;
  if (month) return dow === '*' && /^\d+$/.test(dom) ? `every ${month} ${+dom} at ${times}` : expr;
  if (dom === '*' && dow === '*') when = 'every day';
  else if (dom === '*' && dow === '1-5') when = 'weekdays';
  else if (dom === '*' && /^[0-7]$/.test(dow)) when = `every ${LONG_DAYS[+dow % 7]}`;
  else if (dom === '*' && /^[\d,-]+$/.test(dow)) {
    const list = days(dow);
    if (!list) return expr;
    when = list.join(', ');
  } else if (dow === '*' && /^\*\/(\d+)$/.test(dom)) when = `every ${dom.slice(2)} days`;
  else if (dom === '1-7' && /^[0-7]$/.test(dow)) when = `first ${DAYS[+dow]} of the month`;
  else if (dow === '*' && /^\d+$/.test(dom)) when = `day ${dom} of the month`;
  else return expr;
  return `${when} at ${times}`;
}

/** Every hour (or few) on some weekdays reads "every hour, Mon, Tue", not its cron (automations.ts:105). */
export function scheduleWords(cron: string): string {
  const f = cron.trim().split(/\s+/);
  const [mi = '', hr = '', dom = '', mon = '', dow = ''] = f;
  if (f.length === 5 && dom === '*' && mon === '*' && /^[\d,-]+$/.test(dow) && /^(\*|\*\/\d+|\d+-\d+(\/\d+)?)$/.test(hr) && /^(\d+(,\d+)*|\*\/\d+)$/.test(mi)) {
    const each = cronWords(`${mi} ${hr} * * *`);
    const days = cronWords(`0 0 * * ${dow}`).replace(/ at 12:00 AM$/, '').replace(/^every /, '');
    if (each !== `${mi} ${hr} * * *` && !days.includes('*')) return `${each}, ${days}`;
  }
  return cronWords(cron);
}

// ---------------------------------------------------------------- the schedule picker

/** The schedule picker's choices; anything they cannot say is `custom` and keeps its cron. */
export type Every = 'hourly' | 'daily' | 'weekdays' | 'weekly' | 'monthly' | 'custom';
export interface Schedule {
  every: Every;
  /** 'HH:MM', 24 h. */
  at: string;
  /** weekly: 0 (Sunday) to 6. */
  day: number;
  cron: string;
}

export const EVERY: readonly { value: Every; label: string }[] = [
  { value: 'hourly', label: 'Every hour' },
  { value: 'daily', label: 'Every day' },
  { value: 'weekdays', label: 'Weekdays' },
  { value: 'weekly', label: 'Every week' },
  { value: 'monthly', label: 'Every month' },
  { value: 'custom', label: 'Custom' },
];
export const WEEKDAYS = LONG_DAYS.map((label, i) => ({ value: String(i), label }));

const pad = (n: number) => String(n).padStart(2, '0');

export function parseSchedule(cron: string): Schedule {
  const [mi = '', hr = '', dom = '', mon = '', dow = ''] = cron.trim().split(/\s+/);
  const ok = cron.trim().split(/\s+/).length === 5 && /^\d+$/.test(mi) && mon === '*';
  const at = /^\d+$/.test(hr) && /^\d+$/.test(mi) ? `${pad(+hr)}:${pad(+mi)}` : '09:00';
  const base = { at, day: 1, cron };
  if (ok && hr === '*' && dom === '*' && dow === '*' && +mi === 0) return { ...base, every: 'hourly' };
  if (ok && /^\d+$/.test(hr)) {
    if (dom === '*' && dow === '*') return { ...base, every: 'daily' };
    if (dom === '*' && dow === '1-5') return { ...base, every: 'weekdays' };
    if (dom === '*' && /^[0-6]$/.test(dow)) return { ...base, every: 'weekly', day: +dow };
    if (dom === '1' && dow === '*') return { ...base, every: 'monthly' };
  }
  return { ...base, every: 'custom' };
}

export function scheduleCron(s: Omit<Schedule, 'cron'> & { cron?: string }): string {
  const [h = '9', m = '0'] = s.at.split(':');
  const mi = String(+m);
  const hr = String(+h);
  switch (s.every) {
    case 'hourly':
      return '0 * * * *';
    case 'daily':
      return `${mi} ${hr} * * *`;
    case 'weekdays':
      return `${mi} ${hr} * * 1-5`;
    case 'weekly':
      return `${mi} ${hr} * * ${s.day}`;
    case 'monthly':
      return `${mi} ${hr} 1 * *`;
    default:
      return s.cron ?? '0 9 * * 1-5';
  }
}

/** The picker's times: every half hour, plus the one already set. */
export function timeChoices(current: string): { value: string; label: string }[] {
  const all = new Set<string>([current]);
  for (let h = 0; h < 24; h++) for (const m of [0, 30]) all.add(`${pad(h)}:${pad(m)}`);
  return [...all].sort().map((value) => {
    const [h = 0, m = 0] = value.split(':').map(Number);
    return { value, label: `${h % 12 || 12}:${pad(m)} ${h < 12 ? 'AM' : 'PM'}` };
  });
}

export const browserZone = () => {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
  } catch {
    return 'UTC';
  }
};

// ---------------------------------------------------------------- a trigger in words

const EVENTS: Record<string, string> = {
  'task.created': 'a task is created',
  'task.assigned': 'a task is given to someone',
  'task.step_changed': 'a task changes stage',
  'task.moved': 'a task changes pipeline',
  'task.commented': 'a task gets a comment',
  'task.done': 'a task is finished',
  'task.closed': 'a task is closed',
  'task.reopened': 'a task is reopened',
  'thread.created': 'a thread starts',
  'message.created': 'a message is sent',
  'message.held': 'a message is held',
  'bot.run_failed': 'an agent’s run fails',
  'bot.held': 'an agent is held',
  'bot.released': 'an agent is released',
  'org_rule.retired': 'a rule is removed',
  'rules.blocked': 'a rule blocks something',
  'rules.escalated': 'a rule asks first',
  'rules.warned': 'a rule warns',
  'meeting.ready': 'a meeting is ready',
  'inbound.received': 'a message comes in',
  'webhook.received': 'a webhook is called',
  'tico.wake': 'a message reaches an agent',
  'tico.builtin.wakes': 'anything happens',
};

export function eventWords(name: string): string {
  if (EVENTS[name]) return `When ${EVENTS[name]}`;
  if (name.startsWith('tico.builtin.job.')) return 'System job';
  const words = name.replace(/^(tico\.builtin\.|tico\.|custom\.)/, '').replace(/[._*-]+/g, ' ').trim();
  return words ? `When ${agentWords(words)}` : 'When something happens';
}

const REPEATS: Record<string, string> = { once: 'once', weekly: 'every week', monthly: 'every month', quarterly: 'every quarter', yearly: 'every year' };

/** A day with no zone ("2026-03-01") as "Mar 1". */
export function dayWords(iso: string | undefined): string {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(iso ?? '');
  if (!m) return '';
  return new Date(+m[1]!, +m[2]! - 1, +m[3]!).toLocaleDateString('en-US', { month: 'short', day: 'numeric' });
}

/** When a routine runs, in a few words (automations.ts:134 auSource). `hookName` names a webhook trigger's caller. */
export function triggerWords(t: Trigger, names: { hook?: (id: string) => string | undefined; who?: (id: string) => string | undefined } = {}): string {
  switch (t.type) {
    case 'schedule':
      return t.cron ? cap(scheduleWords(t.cron)) : 'On a schedule';
    case 'event':
      return t.name ? eventWords(t.name) : 'When something happens';
    case 'webhook': {
      const name = (t.id && names.hook?.(t.id)) || t.id;
      return name ? `When ${name} calls` : 'When a webhook is called';
    }
    case 'due': {
      const day = dayWords(t.first_due);
      const before = t.open_days ?? 14;
      return `${before} days before ${day || 'a due date'}${t.repeats && t.repeats !== 'once' ? `, ${REPEATS[t.repeats] ?? t.repeats}` : ''}`;
    }
    case 'message':
      return t.inbox ? `When ${t.inbox} gets a message` : 'When a message comes in';
    case 'task_received': {
      const who = (t.to && names.who?.(t.to)) || t.to;
      return who ? `When ${who} gets a task` : 'When a task comes in';
    }
    case 'listening':
      return limitsWords(t.limits);
    default:
      return cap(t.type);
  }
}

// ---------------------------------------------------------------- Only if

/** An Only if's read as the editor draws it: tasks in a stage, a repository's pull requests, or any other read. */
export type OnlyIfSource = { kind: 'tasks'; stage: string } | { kind: 'prs'; repo: string; idle?: number } | { kind: 'query'; read: string };

/** A query value as the server reads it (parse_qsl): only what would split or end it is escaped, so it stays legible. */
const qv = (v: string) => encodeURIComponent(v).replace(/%20/g, ' ').replace(/%2F/g, '/');

/** A read back into the pickers when it is one of their shapes: `tasks?stage=<s>&status=open` or
   `prs?repo=<r>[&idle_hours=<h>]`. Anything else is a Query. */
export function onlyIfSource(read: string): OnlyIfSource {
  const at = read.indexOf('?');
  const path = at < 0 ? read : read.slice(0, at);
  const params = new URLSearchParams(at < 0 ? '' : read.slice(at + 1));
  const keys = [...params.keys()];
  const only = (allowed: string[]) => keys.every((k) => allowed.includes(k)) && new Set(keys).size === keys.length;
  const stage = params.get('stage');
  // Without status=open the read counts closed tasks too, which the stage picker does not say: it stays a Query.
  if (path === 'tasks' && stage && only(['stage', 'status']) && params.get('status') === 'open') return { kind: 'tasks', stage };
  const repo = params.get('repo');
  const idle = params.get('idle_hours');
  if (path === 'prs' && repo && only(['repo', 'idle_hours']) && (idle === null || /^\d+$/.test(idle))) {
    return { kind: 'prs', repo, ...(idle !== null ? { idle: Number(idle) } : {}) };
  }
  return { kind: 'query', read };
}

/** The read a source saves. */
export function onlyIfRead(s: OnlyIfSource): string {
  if (s.kind === 'tasks') return `tasks?stage=${qv(s.stage)}&status=open`;
  if (s.kind === 'prs') return `prs?repo=${qv(s.repo)}${s.idle !== undefined ? `&idle_hours=${s.idle}` : ''}`;
  return s.read.trim();
}

/** The Only if row as it is edited: its source in the pickers, its rule, and N as typed. */
export interface OnlyIfDraft {
  src: OnlyIfSource;
  none: boolean;
  n: string;
}

/** The editor's pickers have no idle hours: a PR read with them opens as a Query, so they stay in sight and editable. */
export function onlyIfDraft(o: OnlyIf): OnlyIfDraft {
  const s = onlyIfSource(o.read);
  return { src: s.kind === 'prs' && s.idle !== undefined ? { kind: 'query', read: o.read } : s, none: o.none === true, n: String(o.at_least ?? 1) };
}

/** What the row saves, or null while it is not whole (no stage or repository picked, no read, N outside 1 to 1000). */
export function onlyIfOf(d: OnlyIfDraft): OnlyIf | null {
  const read = onlyIfRead(d.src);
  if (!read || (d.src.kind === 'tasks' && !d.src.stage.trim()) || (d.src.kind === 'prs' && !d.src.repo.trim())) return null;
  if (d.none) return { read, none: true };
  const n = Number(d.n);
  return Number.isInteger(n) && n >= 1 && n <= 1000 ? { read, at_least: n } : null;
}

/** Open tasks narrowed by stage, owner, label or search, in words: "2 open tasks in Triage for Quinn labelled “bug”
    with “refund”". Undefined for any other read, or an owner nobody here is: its row shows the read itself. */
function taskReadWords(o: OnlyIf, stageName: (id: string) => string | undefined, who: (id: string) => string | undefined): string | undefined {
  const [path, query = ''] = o.read.split('?');
  const params = [...new URLSearchParams(query)];
  const by = new Map(params);
  if (path !== 'tasks' || by.size !== params.length || by.get('status') !== 'open') return undefined;
  if (params.some(([k, v]) => !v || !['status', 'stage', 'owner', 'label', 'q'].includes(k))) return undefined;
  const [stage, owner, label, q] = ['stage', 'owner', 'label', 'q'].map((k) => by.get(k));
  const name = owner && who(owner);
  if (owner && !name) return undefined;
  const n = o.at_least ?? 1;
  return [
    o.none ? 'No open tasks' : n === 1 ? 'An open task' : `${n} open tasks`,
    stage && `in ${stageName(stage) ?? stage}`,
    name && `for ${name}`,
    label && `labelled “${label}”`,
    q && `with “${q}”`,
  ]
    .filter(Boolean)
    .join(' ');
}

/** The About row: "Release ready has a task", "app has a PR idle 48h", "An open task labelled “bug”", otherwise the
    read; `none` "… is empty". */
export function onlyIfWords(o: OnlyIf, stageName: (id: string) => string | undefined = () => undefined, who: (id: string) => string | undefined = () => undefined): string {
  const s = onlyIfSource(o.read);
  const n = o.at_least ?? 1;
  if (s.kind === 'tasks') {
    const name = stageName(s.stage) ?? s.stage;
    return o.none ? `${name} is empty` : n === 1 ? `${name} has a task` : `${name} has ${n} tasks`;
  }
  if (s.kind === 'prs') {
    const idle = s.idle !== undefined ? ` idle ${s.idle}h` : '';
    return o.none ? `${s.repo} PRs${idle} is empty` : n === 1 ? `${s.repo} has a PR${idle}` : `${s.repo} has ${n} PRs${idle}`;
  }
  return taskReadWords(o, stageName, who) ?? (o.none ? `${o.read} is empty` : `${o.read} has at least ${n}`);
}

/** A watch's limits: "10 a day". */
export function limitsWords(limits: Trigger['limits']): string {
  const first = limits?.[0];
  if (!first) return '';
  const per: Record<string, string> = { hour: 'an hour', day: 'a day', week: 'a week', month: 'a month' };
  return `${first.count} ${per[first.per] ?? `a ${first.per}`}`;
}

// ---------------------------------------------------------------- rules in one line

export const STAGE_EVENTS = [
  { value: 'enters', label: 'A task enters' },
  { value: 'owner_changes', label: 'The owner changes' },
  { value: 'bot_snoozes', label: 'An agent snoozes' },
  { value: 'timer', label: 'A timer' },
] as const;
export const STAGE_TIMERS = [
  { value: 'in_stage', label: 'in the stage' },
  { value: 'quiet', label: 'quiet' },
  { value: 'waiting_person', label: 'waiting on a person' },
] as const;
export const STAGE_THENS = [
  { value: 'block', label: 'Block' },
  { value: 'tell_manager', label: 'Tell the manager' },
  { value: 'monitor', label: 'Wake owner' },
] as const;
/** What a stage rule does, in words: the Then choices, and a stage's own Skip this stage when (saved in the pipeline
    editor, never chosen here). */
const THEN_WORDS: Record<string, string> = { ...Object.fromEntries(STAGE_THENS.map((t) => [t.value, t.label])), skip: 'Skip this stage' };

/** A stage's Skip this stage when: its question is what the rule is, so the rule acts. */
export const isSkipRule = (r: Pick<StageRule, 'then'>) => r.then === 'skip';

/** A server's reason with its wire field names said the way the pages say them: never a field's raw name. */
export function wireWords(text: string): string {
  return text
    .replace(/\b(?:body\.)?(?:stages\[\d+\]\.)?skip_rule\.question\b/g, 'Skip this stage when')
    .replace(/\b(?:body\.)?(?:stages\[\d+\]\.)?(?:requirements\[\d+\]\.)?settings\.rubric\b/g, 'Move on when')
    .replace(/\b(?:body\.)?(?:stage\.)?(?:jev|decisionModel)\b/gi, 'decision model question');
}

export const BROKEN = [
  { value: 'block', label: 'Block' },
  { value: 'escalate', label: 'Escalate' },
  // stored as `warn`: a rule still deciding, so each break asks a person (backend/rule_breaks.py)
  { value: 'warn', label: 'Ask: block or not' },
] as const;

const DO_WORDS: Record<string, string> = {
  wake: 'Wake',
  wake_owner: 'Wake owner',
  tell_manager: 'Wake manager',
  wake_manager: 'Wake manager',
  leave_alone: 'Leave alone',
  block: 'Block',
  escalate: 'Escalate',
  hold: 'Hold',
  ask: 'Leave for you',
  warn: 'Ask: block or not',
  note: 'Note',
  ignore: 'Archive',
  move_forward: 'Move forward',
  create_task: 'Create task',
  file: 'Create task',
};

/** What a rule in the Rules table does, from its `do` (or its `action` when `do` has no words). */
export const doWords = (d: string, action?: string) => DO_WORDS[d] ?? (action ? DO_WORDS[action] : undefined) ?? d;

function stageWhen(r: Pick<StageRule, 'event' | 'timer'>, where: string): string {
  if (r.event === 'timer' && r.timer?.hours) {
    const kind = r.timer.kind ?? 'in_stage';
    if (kind === 'in_stage' && where) return `${fmtHours(r.timer.hours)} in ${where}`;
    return `${fmtHours(r.timer.hours)} ${STAGE_TIMERS.find((t) => t.value === kind)?.label ?? 'in the stage'}`;
  }
  const said = r.event
    .split(',')
    .filter(Boolean)
    .map((e, i) => {
      const w: string = e === 'enters' && where ? `Enters ${where}` : (STAGE_EVENTS.find((x) => x.value === e)?.label ?? 'Something happens');
      return i ? w.charAt(0).toLowerCase() + w.slice(1) : w;
    });
  return said.join(' or ') || 'Something happens';
}

/** One fixed condition in words (stage-rules.ts:230 srCond); one it does not know reads "a condition holds". */
function condWords(k: string, v: unknown, team: (id: string) => string | undefined): string {
  const val = typeof v === 'string' || typeof v === 'number' ? String(v) : '';
  if (k === 'owner_on_team' || k === 'owner_not_on_team') return `the owner is ${k === 'owner_on_team' ? 'on' : 'not on'} ${(val && team(val)) || val || "the manager's team"}`;
  if (k === 'owner_kind') return `the owner is ${val === 'person' ? 'a person' : 'an agent'}`;
  if (k === 'turn') return `it is ${val === 'person' ? "a person's" : "an agent's"} turn`;
  if (k === 'snooze_hours_over') return `snoozed over ${val} h`;
  if (k === 'label') return `labeled ${val}`;
  if (k === 'requester_person') return v ? 'asked by a person' : 'asked by an agent';
  if (k === 'sent_back') return val ? `sent back ${val} times` : 'sent back';
  return 'a condition holds';
}

/** A stage rule as When, the checks, Then: each part on its own so the row can set a mark between them. */
export function stageParts(
  r: Pick<StageRule, 'event' | 'timer' | 'cond' | 'jev' | 'then' | 'stage_names'>,
  team: (id: string) => string | undefined = () => undefined,
): string[] {
  const ifs = Object.entries(r.cond ?? {}).flatMap(([k, v]): string[] => {
    if (k === 'owner_on_team' || k === 'owner_not_on_team') return [condWords(k, v, team)];
    if (v === '' || v === null || v === undefined || (v === false && k !== 'requester_person')) return [];
    return [condWords(k, v, team)];
  });
  if (r.jev) ifs.push('the decision model decides');
  const then = THEN_WORDS[r.then] ?? 'It acts';
  return [stageWhen(r, (r.stage_names ?? []).join(' or ')), ...(ifs.length ? [ifs.join(', ')] : []), then];
}

/** A company rule as its own words, then what happens when it is broken. */
/** A typed check in words: "refund: amount_usd at most $100", "mail: to only acme.example, beta.example". */
export function exactWords(c: ExactCheck): string {
  return c.kind === 'max_usd' ? `${c.action}: ${c.field} at most $${c.max_usd}` : `${c.action}: ${c.field} only ${c.values.join(', ')}`;
}

export function orgParts(r: Pick<OrgRule, 'text' | 'if_broken' | 'reviewer'>): string[] {
  const text = agentWords(r.text.trim());
  if (r.if_broken === 'escalate') return [text, r.reviewer?.name ? `Ask ${r.reviewer.name}` : 'Ask first'];
  if (r.if_broken === 'warn') return [text, 'Ask: block or not'];
  return [text, 'Stop'];
}

// ---------------------------------------------------------------- built in, and a run

export const MAINTENANCE_EVERY = [
  { value: 'hourly', label: 'Every hour' },
  { value: '2h', label: 'Every 2 hours' },
  { value: '3h', label: 'Every 3 hours' },
  { value: '6h', label: 'Every 6 hours' },
  { value: '12h', label: 'Every 12 hours' },
  { value: 'daily', label: 'Every day' },
] as const;
export type MaintenanceEvery = (typeof MAINTENANCE_EVERY)[number]['value'];

export const maintenanceWords = (schedule: string) => MAINTENANCE_EVERY.find((e) => e.value === schedule)?.label ?? cap(schedule);

/** Heartbeat's choices, inside the server's own bounds. */
export const heartbeatChoices = (min = 5, max = 60, current?: number) =>
  [...new Set([5, 10, 15, 20, 30, 45, 60, ...(current ? [current] : [])])]
    .filter((s) => s >= min && s <= max)
    .sort((a, b) => a - b)
    .map((s) => ({ value: String(s), label: `Every ${s} seconds` }));

const RUN_WORDS: Record<string, string> = {
  queued: 'Waiting to start',
  running: 'Running',
  waiting: 'Waiting on an answer',
  ok: 'Done',
  partial: 'Partly done',
  failed: 'Failed',
  empty: 'Nothing to do',
  skipped: 'Skipped',
  held: 'Held',
};
export const runWords = (status: string) => RUN_WORDS[status] ?? cap(status);

/** What a webhook starts, in a few words. */
export const startsWords = (h: Pick<Hook, 'automations'>) => {
  const names = (h.automations ?? []).map((a) => a.name);
  return names.length ? `Starts ${names.join(', ')}` : 'Starts nothing yet';
};

// ---------------------------------------------------------------- a version against another

type FlowLike = { trigger?: Trigger; steps?: { type?: string; [k: string]: unknown }[] };
const condLine = (c: unknown) => {
  const x = (c ?? {}) as { field?: unknown; op?: unknown; value?: unknown };
  return [x.field, x.op ?? 'is', JSON.stringify(x.value ?? '')].map(String).join(' ');
};

/** A routine's trigger and steps as lines to compare (automations-editors.ts auFlowLines, shorter). */
export function flowLines(flow: FlowLike | null | undefined): string[] {
  const out: string[] = [];
  const t = flow?.trigger;
  if (t) out.push(`Trigger: ${triggerWords(t)}`, ...(t.filters ?? []).map((c) => `  filter ${condLine(c)}`));
  // The exact read and rule, so a proposal that only changes the check shows it.
  if (t?.only_if) out.push(`  only if ${t.only_if.read} ${t.only_if.none ? 'is empty' : `has at least ${t.only_if.at_least ?? 1}`}`);
  const walk = (steps: FlowLike['steps'], pad: string) => {
    for (const s of steps ?? []) {
      const off = s.enabled === false ? ' (off)' : '';
      if (s.type === 'bot_turn') out.push(`${pad}Agent turn ${String(s.bot ?? '')}: ${String(s.prompt ?? '')}${off}`);
      else if (s.type === 'action') out.push(`${pad}${String(s.do ?? 'action')} ${s.args ? JSON.stringify(s.args) : ''}${off}`.trimEnd());
      else if (s.type === 'filter') for (const r of (s.rules as { when?: unknown[] }[] | undefined) ?? []) out.push(`${pad}filter ${(r.when ?? []).map(condLine).join(', ')}${off}`);
      else if (s.type === 'paths') {
        for (const p of (s.paths as { name?: string; steps?: FlowLike['steps'] }[] | undefined) ?? []) {
          out.push(`${pad}path ${p.name ?? ''}`);
          walk(p.steps, `${pad}  `);
        }
      } else out.push(`${pad}${String(s.type ?? 'step')}${s.prompt ? `: ${String(s.prompt)}` : ''}${off}`);
    }
  };
  walk(flow?.steps, '');
  return out;
}

/** The lines added (`+ `) and taken out (`- `) from `a` to `b`, in order (a longest common run of lines). */
export function lineDiff(a: string[], b: string[]): string[] {
  const n = a.length;
  const m = b.length;
  const L = Array.from({ length: n + 1 }, () => new Array<number>(m + 1).fill(0));
  for (let i = n - 1; i >= 0; i--) for (let j = m - 1; j >= 0; j--) L[i]![j] = a[i] === b[j] ? L[i + 1]![j + 1]! + 1 : Math.max(L[i + 1]![j]!, L[i]![j + 1]!);
  const out: string[] = [];
  let i = 0;
  let j = 0;
  while (i < n || j < m) {
    if (i < n && j < m && a[i] === b[j]) {
      i++;
      j++;
    } else if (j < m && (i >= n || L[i]![j + 1]! >= L[i + 1]![j]!)) out.push(`+ ${b[j++]!.trim()}`);
    else out.push(`- ${a[i++]!.trim()}`);
  }
  return out;
}
