import { describe, expect, it } from 'vitest';
import { askedAgain, askingMessage, streamLines, type StreamEvent } from './rows';

/* Made-up rows only. */
const names: Record<string, string> = { 'bot:b': 'Builder', 'bot:qa': 'QA Owner', 'human:chris': 'Chris', 'human:me': 'Me' };
const name = (a: string | null | undefined) => names[a ?? ''] ?? 'Someone';
const at = (h: number, m = 0) => `2026-11-30T${String(h).padStart(2, '0')}:${String(m).padStart(2, '0')}:00Z`;
const ev = (id: string, field: string, h: number, more: Partial<StreamEvent> = {}): StreamEvent => ({ id, field, created_at: at(h), actor: 'bot:b', source: { kind: 'agent' }, ...more }) as StreamEvent;
const t = { children: [{ id: 'k1', title: 'Write the release notes', label: null, owner_id: null, stage: null, status: 'open' }] };
const lines = (events: StreamEvent[], times: number[] = []) => streamLines(t, events, times, name, 'human:me');

describe('a task’s history in Comments (R3)', () => {
  it('says Done, Closed, Reopened and a handoff, and keeps a plain stage move silent', () => {
    const out = lines([
      ev('e1', 'move', 9, { from_kind: 'work', to_kind: 'work', owner: 'bot:b', was_owner: 'bot:b' }),
      ev('e2', 'move', 10, { from_kind: 'work', to_kind: 'work', owner: 'bot:qa', was_owner: 'bot:b' }),
      ev('e3', 'move', 11, { from_kind: 'work', to_kind: 'done' }),
      ev('e4', 'move', 12, { from_kind: 'done', to_kind: 'work', actor: 'human:chris', via: 'slack' }),
      ev('e5', 'move', 13, { from_kind: 'work', to_kind: 'closed' }),
      ev('e6', 'snooze', 14),
      ev('e7', 'labels', 15),
    ]);
    expect(out.map((l) => [l.icon, l.who ?? '', l.text])).toEqual([
      ['⇄', 'Builder → QA Owner', ''],
      ['✓', '', 'Done'],
      ['↺', '', 'Reopened by Chris · via Slack'],
      ['✕', '', 'Closed'],
    ]);
  });

  it('folds an answered approval to who gave it and what, "You" for the person', () => {
    const out = lines([ev('a1', 'answer', 9, { new: 'ok', actor: 'human:me' }), ev('a2', 'answer', 10, { new: 'no', actor: 'human:chris', via: 'report_manager' })]);
    expect(out.map((l) => `${l.who} ${l.text}`)).toEqual(['You: Approved', 'Chris: Changes asked · via manager']);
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
    expect(out[0]).toMatchObject({ icon: '▸', who: 'Builder', text: '4 files, links & sub-tasks' });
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
    expect(line).toMatchObject({ icon: '✕', text: 'Merge queue failed: checks failed', href: 'https://github.example/acme/app/pull/4' });
    expect(line!.who).toBeUndefined();
  });
});

describe('asks in Comments (R2)', () => {
  it('folds all but the newest of the open asks with the same question', () => {
    const again = askedAgain([
      { key: 'q1', line: '❓ Which DSN should production use?', at: at(9) },
      { key: 'q2', line: 'Ship it today?', at: at(10) },
      { key: 'q3', line: 'which DSN  should production use?', at: at(11) },
    ]);
    expect([...again]).toEqual(['q1']);
  });

  it('finds the loaded message that asks a ❓ by its mark, never a deleted one', () => {
    const rows = [
      { id: 'a', refs: { question: { id: 'm1' } }, deleted: true },
      { id: 'b', refs: { question: { id: 'm1' } } },
    ];
    expect(askingMessage(rows, 'qmark:m1')?.id).toBe('b');
    expect(askingMessage(rows, 'r1')).toBeUndefined();
  });
});
