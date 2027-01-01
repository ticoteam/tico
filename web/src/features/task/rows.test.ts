import { describe, expect, it } from 'vitest';
import type { ChatMessage } from '@/conversation';
import { askingMe, inWindow, streamLines, type StreamEvent } from './rows';

/* Made-up rows only. */
const names: Record<string, string> = { keeper: 'Tico', 'bot:b': 'Builder', 'bot:qa': 'QA Owner', 'human:chris': 'Chris', 'human:me': 'Me' };
const name = (a: string | null | undefined) => names[a ?? ''] ?? 'Someone';
const at = (h: number, m = 0) => `2026-11-30T${String(h).padStart(2, '0')}:${String(m).padStart(2, '0')}:00Z`;
const ev = (id: string, field: string, h: number, more: Partial<StreamEvent> = {}): StreamEvent => ({ id, field, created_at: at(h), actor: 'bot:b', source: { kind: 'agent' }, ...more }) as StreamEvent;
const t = { children: [{ id: 'k1', title: 'Write the release notes', label: null, owner_id: null, stage: null, status: 'open' }] };
const lines = (events: StreamEvent[], times: number[] = []) => streamLines(t, events, times, name, 'human:me');

describe('a task’s history in Comments (R3)', () => {
  it('says Done, Closed, Reopened, and a handoff for a move whose stages are gone', () => {
    const out = lines([
      ev('e1', 'move', 9, { from_kind: 'work', to_kind: 'work', owner: 'bot:b', was_owner: 'bot:b' }),
      ev('e2', 'move', 10, { from_kind: 'work', to_kind: 'work', owner: 'bot:qa', was_owner: 'bot:b' }),
      ev('e3', 'move', 11, { from_kind: 'work', to_kind: 'done' }),
      ev('e4', 'move', 12, { from_kind: 'done', to_kind: 'work', actor: 'human:chris', via: 'slack' }),
      ev('e5', 'move', 13, { from_kind: 'work', to_kind: 'closed' }),
      ev('e6', 'snooze', 14),
      ev('e7', 'labels', 15),
    ]);
    expect(out.map((l) => [l.icon, l.who ?? '', l.to ?? '', l.text, l.via ?? ''])).toEqual([
      ['arrow', 'Builder', 'QA Owner', '', ''],
      ['check', '', '', 'Done', ''],
      ['refresh', '', '', 'Reopened by Chris', 'Slack'],
      ['close', '', '', 'Closed', ''],
    ]);
  });

  it('says a stage move from where to where, by whom, with why under it', () => {
    const out = lines([
      ev('s1', 'move', 9, { actor: 'keeper', from_kind: 'work', to_kind: 'work', from_stage: 'Build', to_stage: 'Merge', owner: 'bot:qa', was_owner: 'bot:b', reasons: ['Skipped Review: Docs only. Only docs changed.', 'Checks pass'] }),
      ev('s2', 'move', 10, { actor: 'human:chris', from_kind: 'work', to_kind: 'work', from_stage: 'Merge', to_stage: 'Build', note: 'The migration is missing' }),
      ev('s3', 'move', 11, { actor: 'human:me', from_kind: 'work', to_kind: 'work', from_stage: 'Ideas', to_stage: 'Spec' }),
      ev('s4', 'move', 12, { from_kind: 'work', to_kind: 'done', note: 'Shipped in v2.1' }),
      ev('s5', 'move', 13, { actor: 'human:me', from_kind: null, to_kind: 'work', to_stage: 'Ideas', move: 'new' }),
    ]);
    expect(out.map((l) => [l.who, l.to, l.text, l.detail])).toEqual([
      ['Build', 'Merge', 'by Tico', 'Skipped Review: Docs only. Only docs changed. Checks pass.'],
      ['Merge', 'Build', 'by Chris', 'The migration is missing.'],
      ['Ideas', 'Spec', 'by you', undefined],
      [undefined, undefined, 'Done', 'Shipped in v2.1.'],
    ]);
  });

  it('names the person whose comment a bot closed or finished a task for', () => {
    const out = lines([
      ev('c1', 'move', 9, { from_kind: 'work', to_kind: 'closed', actor: 'human:chris', via: 'comment' }),
      ev('c2', 'move', 10, { from_kind: 'work', to_kind: 'done', actor: 'human:me', via: 'comment' }),
    ]);
    expect(out.map((l) => [l.who, l.text, l.via])).toEqual([
      ['Chris', 'Closed', 'comment'],
      ['you', 'Done', 'your comment'],
    ]);
  });

  it('keeps the reviewer’s own words with the decision after a task is reopened', () => {
    const note = 'Name a rollback owner.\nWho checks the crash rate?';
    const out = lines([
      ev('a1', 'answer', 9, { new: 'no', note, actor: 'human:me' }),
      ev('a2', 'answer', 10, { new: 'no', note: ' ', actor: 'human:chris' }),
      ev('a3', 'answer', 11, { new: 'ok', note: 'Approved', actor: 'human:chris' }),
    ]);
    expect(out.map((line) => line.detail)).toEqual([note, undefined, undefined]);
  });

  it('folds an answered approval to who gave it and what, "You" for the person', () => {
    const out = lines([ev('a1', 'answer', 9, { new: 'ok', actor: 'human:me' }), ev('a2', 'answer', 10, { new: 'no', actor: 'human:chris', via: 'report_manager' })]);
    expect(out.map((l) => [l.who, l.text, l.via])).toEqual([
      ['You:', 'Approved', undefined],
      ['Chris:', 'Changes asked', 'manager'],
    ]);
  });
});

describe('an agent’s stored activity in Comments (R4)', () => {
  it('bundles two or more pieces by one agent with no message between, by their shown names', () => {
    const out = lines([
      ev('f1', 'file', 9, { new: 'release-report.md' }),
      ev('f2', 'link', 9, { new: 'https://ci.acme.example/run/7', note: 'CI run' }),
      ev('f3', 'subtask', 9, { new: 'k1' }),
      ev('f4', 'subtask', 9, { new: 'k-unseen' }),
    ]);
    expect(out).toHaveLength(1);
    expect(out[0]).toMatchObject({ icon: 'chevron', who: 'Builder', text: '4 files, links & sub-tasks' });
    expect(out[0]!.items).toEqual([
      { key: 'f1', text: 'release-report' },
      { key: 'f2', text: 'CI run', href: 'https://ci.acme.example/run/7' },
      { key: 'f3', text: 'Write the release notes', href: '/task/k1' },
      { key: 'f4', text: 'A sub-task' },
    ]);
  });

  it('starts a new bundle at a message, another agent or an event line, and leaves out what was removed', () => {
    const out = lines(
      [
        ev('f1', 'file', 9, { new: 'a.md' }),
        ev('f2', 'file', 10, { new: 'b.md' }),
        ev('f3', 'file', 12, { new: 'c.md' }),
        ev('f4', 'file', 12, { new: 'd.md', actor: 'bot:qa' }),
        ev('f5', 'link', 13, { old: 'https://x.acme.example', new: null, note: 'removed' }),
        ev('m1', 'move', 14, { to_kind: 'done', from_kind: 'work' }),
        ev('f6', 'document', 15, { new: 'Plan.md' }),
      ],
      [Date.parse(at(11))],
    );
    expect(out.map((l) => `${l.who ?? ''}|${l.text}`)).toEqual(['Builder|2 files', 'Builder|c', 'QA Owner|d', '|Done', 'Builder|Plan']);
  });

  it('shows a merge-queue failure on its own, with its reason and its link', () => {
    const [line] = lines([ev('q1', 'merge_queue_failed', 9, { actor: 'keeper', new: 'https://github.example/acme/app/pull/4@abc123', note: 'checks failed' })]);
    expect(line).toMatchObject({ icon: 'alert', text: 'Merge queue failed: checks failed', href: 'https://github.example/acme/app/pull/4' });
    expect(line!.who).toBeUndefined();
  });
});

describe('the history Comments reads', () => {
  it('keeps only what happened inside the loaded messages\u2019 time, before anything is bundled, and nothing with no window', () => {
    const events = [ev('f0', 'file', 8, { new: 'before.md' }), ev('f1', 'file', 9, { new: 'a.md' }), ev('f2', 'file', 10, { new: 'b.md' }), ev('f3', 'file', 12, { new: 'after.md' })];
    const kept = inWindow(events, { from: Date.parse(at(9)), to: Date.parse(at(10)) });
    expect(kept.map((e) => e.id)).toEqual(['f1', 'f2']);
    expect(lines(kept)[0]).toMatchObject({ text: '2 files', items: [{ key: 'f1', text: 'a' }, { key: 'f2', text: 'b' }] });
    expect(inWindow(events, null)).toEqual([]);
  });
});

describe('asks in Comments (R2)', () => {
  it('aims a Reply at the newest comment that asks me, until I post after it, never a deleted one', () => {
    const row = (id: string, sender_id: string, refs?: object, deleted?: boolean) => ({ id, sender_id, refs, deleted }) as unknown as ChatMessage;
    const asked = [row('a', 'bot:qa', { asks: 'human:me' }), row('b', 'bot:qa', { asks: 'human:me' }, true), row('c', 'bot:qa', { asks: 'human:ana' })];
    expect(askingMe(asked, 'human:me')?.id).toBe('a');
    expect(askingMe([...asked, row('d', 'human:me')], 'human:me')).toBeUndefined();
    expect(askingMe(asked, undefined)).toBeUndefined();
  });
});
