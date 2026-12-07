import { describe, expect, it } from 'vitest';
import { dayKey } from './dates';
import { foldQuietDays, plainLine, quietDayOf, reportsQuiet, reportWords } from './quiet';
import type { ChatMessage } from './types';

const ME = 'human:ana';
const TICO = 'bot:assistant';
let seq = 0;
const msg = (sender: string, body: string, extra: Partial<ChatMessage> = {}): ChatMessage => ({ id: `m${++seq}`, seq, sender_id: sender, kind: 'say', body, ...extra });
type It = { k: string; key: string; m?: ChatMessage; cont?: boolean; label?: string; isNew?: boolean };
const day = (iso: string): It => ({ k: 'day', key: `day:${dayKey(iso)}`, label: iso.slice(0, 10), isNew: false });
const row = (m: ChatMessage, cont = false): It => ({ k: 'msg', key: m.id, m, cont });

describe('reportsQuiet', () => {
  it("makes Tico's plain lines before the person writes quiet rows; its answers after stay messages", () => {
    const routed = msg(TICO, 'Routed six requests.');
    const briefed = msg(TICO, 'Briefed Ben on the morning inbox: 28 filed, 5 need a reply.');
    const ask = msg(ME, 'What needs me today?');
    const answer = msg(TICO, 'Two things wait on you.');
    const out = reportsQuiet([day('2026-11-06T09:00:00Z'), row(routed), row(briefed, true), row(ask), row(answer)], ME);
    expect(out.map((it) => it.k)).toEqual(['day', 'report', 'report', 'msg', 'msg']);
    expect(out[2]).toMatchObject({ text: 'Briefed Ben on the morning inbox', detail: '28 filed, 5 need a reply', key: briefed.id });
  });

  it('starts afresh each day, and a message right after a report shows its author line', () => {
    const ask = msg(ME, 'Anything?');
    const next = msg(TICO, 'Checked the inbox.');
    const long = msg(TICO, 'Here is the plan:\n- one\n- two');
    const answer = msg(TICO, 'Nothing new.');
    const out = reportsQuiet([day('2026-11-05T09:00:00Z'), row(ask), row(answer), day('2026-11-06T09:00:00Z'), row(next), row(long, true)], ME);
    expect(out.map((it) => it.k)).toEqual(['day', 'msg', 'msg', 'day', 'report', 'msg']);
    expect(out[5]).toMatchObject({ cont: false });
  });

  it('keeps a message that draws more than plain words', () => {
    expect(plainLine(msg(TICO, 'See [the task](/task/4).'))).toBe(false);
    expect(plainLine(msg(TICO, 'Done.', { in_reply_to: 'x' }))).toBe(false);
    expect(plainLine(msg(TICO, 'Done.', { refs: { action: 'a1' } }))).toBe(false);
    expect(plainLine({ id: 'tmp:intro:tasks:0', sender_id: TICO, body: 'This is Tasks.' })).toBe(false);
    expect(plainLine(msg(TICO, 'x'.repeat(200)))).toBe(false);
    expect(plainLine(msg(TICO, 'Routed four requests.'))).toBe(true);
  });

  it('keeps a message that wants the person\'s eyes: a question, an ask, a mention, trouble', () => {
    for (const body of [
      'Should I send the Crown Hotel quote today?',
      'The price change is ready for your OK.',
      'Please look at the refund draft.',
      'Asked @ben about the port delay.',
      'Sent the summary to ana@acme.example.',
      'The firmware rollout failed on ring 2.',
      'Could not reach the Gmail account.',
      "Couldn't file three of the requests.",
      'Error reading the price sheet.',
      'Warning: ad spend is over the weekly budget.',
      'The refund is held for Ben under the refund rule.',
      'Drafted the Crown Hotel follow-up; it waits for approval.',
      'Two invoices are overdue.',
      'Ring 2 is at risk.',
      'Done!',
    ])
      expect(plainLine(msg(TICO, body)), body).toBe(false);
  });

  it('keeps a message that links or carries anything', () => {
    for (const body of ['The plan is at www.acme.example/plan.', 'Made page:file-0123456789ab@2 for the review.', 'See https://acme.example/plan.', 'Wrote ~~three~~ two drafts.'])
      expect(plainLine(msg(TICO, body)), body).toBe(false);
    // a task, a report back, a call's card, a file: whatever its refs hold besides the server's own marks
    expect(plainLine(msg(TICO, 'Back on the quote.', { refs: { report_back: true, task: 't1', quiet: true } }))).toBe(false);
    expect(plainLine(msg(TICO, 'Call started.', { refs: { call: { id: 'c1', card: true } } }))).toBe(false);
    expect(plainLine(msg(TICO, 'Stopped.', { refs: { quiet: true, stopped_by: 'human:ana' } }))).toBe(false);
    expect(plainLine(msg(TICO, 'Filed it.', { refs: { attachments: [{ id: 'f1' }] } }))).toBe(false);
    expect(plainLine(msg(TICO, 'Filed it.', { reply_to: { id: 'x' } }))).toBe(false);
    // a notice or a steer is not something said
    expect(plainLine(msg(TICO, 'Routed four requests.', { kind: 'notice' }))).toBe(false);
    // the server's own marks, and refs that hold nothing, change nothing
    expect(plainLine(msg(TICO, 'Routed four requests.', { refs: { turn_id: 'a1', from_page: { page: 'tasks', label: 'Tasks' }, attachments: [], fault: '' } }))).toBe(true);
    expect(plainLine(msg(TICO, 'Routed four requests.', { refs: '{}' as unknown as ChatMessage['refs'] }))).toBe(true);
  });

  it("keeps Tico's answer a message when it comes the day after the question", () => {
    const ask = msg(ME, 'Did pricing settle?');
    const answer = msg(TICO, 'Pricing settled on 189 dollars.');
    const routed = msg(TICO, 'Routed six requests.');
    const next = msg(TICO, 'Routed two requests.');
    const out = reportsQuiet([day('2026-11-05T23:50:00Z'), row(ask), day('2026-11-06T00:10:00Z'), row(answer), row(routed, true), day('2026-11-07T09:00:00Z'), row(next)], ME);
    // the day it answers in is the question's: all of it stays messages; the next day starts afresh
    expect(out.map((it) => it.k)).toEqual(['day', 'msg', 'day', 'msg', 'msg', 'day', 'report']);
  });

  it('keeps a message an ask hangs on, and marks the first report of each run', () => {
    const a = msg(TICO, 'Routed six requests.');
    const b = msg(TICO, 'Briefed Ben.');
    const c = msg(TICO, 'Filed the notes.');
    const asking = { ...row(msg(TICO, 'Filed the receipts.')), ask: { key: 'a1' } };
    const out = reportsQuiet([day('2026-11-06T09:00:00Z'), row(a), row(b, true), asking, row(c)], ME);
    expect(out.map((it) => it.k)).toEqual(['day', 'report', 'report', 'msg', 'report']);
    expect(out.map((it) => (it as { lead?: boolean }).lead)).toEqual([undefined, true, false, undefined, true]);
  });

  it('words a report without its full stop', () => {
    expect(reportWords('Routed six requests.')).toEqual({ text: 'Routed six requests', detail: '' });
  });
});

describe('foldQuietDays', () => {
  const now = new Date('2026-11-07T12:00:00Z');
  const report = (body: string): It => ({ k: 'report', key: `r:${body}` });
  const closed = () => false;

  it('folds a past day of updates alone to one line, and opens it in place', () => {
    const items = [day('2026-11-04T12:00:00Z'), report('a'), report('b'), day('2026-11-05T12:00:00Z'), row(msg(ME, 'Hi'))];
    const folded = foldQuietDays(items, closed, null, now);
    expect(folded.map((it) => it.k)).toEqual(['quiet-day', 'day', 'msg']);
    expect(folded[0]).toMatchObject({ n: 2, label: '2026-11-04', open: false });
    const open = foldQuietDays(items, (key) => key === folded[0]!.key, null, now);
    expect(open.map((it) => it.k)).toEqual(['quiet-day', 'report', 'report', 'day', 'msg']);
  });

  it('keeps today, a day with a real exchange and a day with the New line open', () => {
    const today = [day(now.toISOString()), report('a')];
    expect(foldQuietDays(today, closed, null, now).map((it) => it.k)).toEqual(['day', 'report']);
    const talk = [day('2026-11-04T12:00:00Z'), report('a'), row(msg(ME, 'Hi'))];
    expect(foldQuietDays(talk, closed, null, now).map((it) => it.k)).toEqual(['day', 'report', 'msg']);
    const fresh = [day('2026-11-04T12:00:00Z'), { k: 'day', key: 'new', label: 'New', isNew: true }, report('a')];
    expect(foldQuietDays(fresh, closed, null, now).map((it) => it.k)).toEqual(['day', 'day', 'report']);
  });

  it('keeps a day open that holds a fault line or a group of notices; a done group folds', () => {
    const did = (fault: boolean): It & { fault: boolean } => ({ k: 'did', key: `did:${fault}`, fault });
    const group = (kind: string) => ({ k: 'group', key: `g:${kind}`, group: { kind } });
    const d = day('2026-11-04T12:00:00Z');
    expect(foldQuietDays([d, report('a'), did(true)], closed, null, now).map((it) => it.k)).toEqual(['day', 'report', 'did']);
    expect(foldQuietDays([d, report('a'), group('notices')], closed, null, now).map((it) => it.k)).toEqual(['day', 'report', 'group']);
    expect(foldQuietDays([d, report('a'), did(false), group('done')], closed, null, now)).toMatchObject([{ k: 'quiet-day', n: 3 }]);
    // a hold the person can lift, an agent answering, an ask: none is a quiet row
    for (const k of ['blocker', 'live', 'stuck', 'quiet', 'ask', 'line']) expect(foldQuietDays([d, report('a'), { k, key: k }], closed, null, now).map((it) => it.k)).toEqual(['day', 'report', k]);
  });

  it('gives a day met again its own line, and never folds today met again', () => {
    const again = (iso: string, n: number): It => ({ ...day(iso), key: `day:${dayKey(iso)}:${n}` });
    const items = [day('2026-11-04T12:00:00Z'), report('a'), day('2026-11-05T12:00:00Z'), report('b'), again('2026-11-04T12:00:00Z', 2), report('c'), again(now.toISOString(), 2), report('d')];
    const folded = foldQuietDays(items, closed, null, now);
    expect(folded.map((it) => it.k)).toEqual(['quiet-day', 'quiet-day', 'quiet-day', 'day', 'report']);
    expect(new Set(folded.map((it) => it.key)).size).toBe(folded.length);
    // opening one leaves the other of the same day folded
    expect(foldQuietDays(items, (key) => key === folded[2]!.key, null, now).map((it) => it.k)).toEqual(['quiet-day', 'quiet-day', 'quiet-day', 'report', 'day', 'report']);
  });

  it('names the folded day that holds a row, for a jump to it', () => {
    const items = [day('2026-11-04T12:00:00Z'), report('a'), day('2026-11-05T12:00:00Z'), report('b'), row(msg(ME, 'Hi')), day(now.toISOString()), report('c')];
    const key = quietDayOf(items, 'r:a', now);
    expect(key).toBe(foldQuietDays(items, closed, null, now)[0]!.key);
    // a row in a day that does not fold, or in none
    expect(quietDayOf(items, 'r:b', now)).toBeNull();
    expect(quietDayOf(items, 'r:c', now)).toBeNull();
    expect(quietDayOf(items, 'nope', now)).toBeNull();
  });

  it('opens the day that holds a linked row', () => {
    const items = [day('2026-11-04T12:00:00Z'), report('a')];
    expect(foldQuietDays(items, closed, 'r:a', now).map((it) => it.k)).toEqual(['quiet-day', 'report']);
  });
});
