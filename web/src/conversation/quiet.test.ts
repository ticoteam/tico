import { describe, expect, it } from 'vitest';
import { dayKey } from './dates';
import { foldQuietDays, plainLine, reportsQuiet, reportWords } from './quiet';
import type { ChatMessage } from './types';

const ME = 'human:ana';
const TICO = 'bot:assistant';
let seq = 0;
const msg = (sender: string, body: string, extra: Partial<ChatMessage> = {}): ChatMessage => ({ id: `m${++seq}`, seq, sender_id: sender, body, ...extra });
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
    const out = reportsQuiet([day('2026-11-05T09:00:00Z'), row(ask), day('2026-11-06T09:00:00Z'), row(next), row(long, true)], ME);
    expect(out.map((it) => it.k)).toEqual(['day', 'msg', 'day', 'report', 'msg']);
    expect(out[4]).toMatchObject({ cont: false });
  });

  it('keeps a message that draws more than plain words', () => {
    expect(plainLine(msg(TICO, 'See [the task](/task/4).'))).toBe(false);
    expect(plainLine(msg(TICO, 'Done.', { in_reply_to: 'x' }))).toBe(false);
    expect(plainLine(msg(TICO, 'Done.', { refs: { action: 'a1' } }))).toBe(false);
    expect(plainLine({ id: 'tmp:intro:tasks:0', sender_id: TICO, body: 'This is Tasks.' })).toBe(false);
    expect(plainLine(msg(TICO, 'x'.repeat(200)))).toBe(false);
    expect(plainLine(msg(TICO, 'Routed four requests.'))).toBe(true);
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

  it('opens the day that holds a linked row', () => {
    const items = [day('2026-11-04T12:00:00Z'), report('a')];
    expect(foldQuietDays(items, closed, 'r:a', now).map((it) => it.k)).toEqual(['quiet-day', 'report']);
  });
});
