import { describe, expect, it } from 'vitest';
import { CHECKING_REPLY, foldSteps, stepRun, THINKING } from './queries';
import { replyingRows } from './replying';
import type { BotWait, LiveRun } from './types';

const T = 't1';
const out = (run: string, output: Record<string, unknown>) => ({ run_id: run, conversation_id: T, bot_id: 'qa', output });
const tool = (run: string, label?: string) => out(run, { kind: 'tool', compact: true, ...(label && { label }) });
const words = (run: string, text: string) => out(run, { kind: 'delta', payload: { text, delta_kind: 'text' } });
const thought = (run: string) => out(run, { kind: 'delta', compact: true });
const fold = (events: ReturnType<typeof out>[], runs: LiveRun[] = []) => events.reduce(stepRun, runs);
const working = (run: string, detail: string, more: Partial<BotWait> = {}): BotWait => ({
  actor: 'bot:qa', name: 'QA', state: 'working', detail, since: '2026-12-14T12:00:00Z', run_id: run, message_id: 'm2', ...more,
});

describe('a live row from the runs stream', () => {
  it('starts from a tool call of a run whose start came before the view opened, and never loses its labels', () => {
    const [row] = fold([tool('a1', 'Reading a task')]);
    expect(row).toMatchObject({ run: 'a1', bot: 'bot:qa', doing: 'work', label: 'Reading a task', ended: false });
  });

  it('draws no words of a reply first seen mid-sentence until its next piece, then draws that piece', () => {
    let runs = fold([words('a2', 'the middle of a sent'), words('a2', 'ence.')]);
    expect(runs).toHaveLength(1);
    expect(runs[0]).toMatchObject({ typing: null, parts: [], label: 'Writing a reply' });
    runs = fold([tool('a2', 'Filing a task'), words('a2', 'Filed it.')], runs);
    expect(runs[0]).toMatchObject({ label: 'Filing a task', typing: 'Filed it.' });
  });

  it('says it thinks again after a tool call, never the thought itself, and keeps the words written so far', () => {
    let runs = fold([tool('a3', 'Ran Bash'), thought('a3')]);
    expect(runs[0]).toMatchObject({ doing: 'think', label: THINKING });
    runs = fold([words('a3', 'Done'), thought('a3')], runs);
    expect(runs[0]).toMatchObject({ doing: 'think', typing: 'Done' });
    // a thought sent whole (a stream without compact output) is a thought too
    const whole = fold([tool('a4', 'Ran Bash'), out('a4', { kind: 'delta', payload: { text: 'secret plan', delta_kind: 'thought' } })]);
    expect(whole[0]).toMatchObject({ label: THINKING, typing: null, parts: [] });
  });

  it('says a held reply is being checked, and shows none of it', () => {
    const runs = fold([tool('a5', 'Ran Bash'), out('a5', { kind: 'message', compact: true, held: true })]);
    expect(runs[0]).toMatchObject({ doing: 'work', label: CHECKING_REPLY, parts: [], typing: null });
  });
});

describe('the rows a chat draws', () => {
  it("shows the bot status's step while the stream's row for its run names none", () => {
    const bare: LiveRun = { run: 'r1', bot: 'bot:qa', parts: [], typing: null, doing: 'think', ended: false };
    const [row] = replyingRows([bare], [working('r1', 'Reading a task')]);
    expect(row).toMatchObject({ k: 'live', r: { run: 'r1', doing: 'work', label: 'Reading a task' } });
    // the stream's own step, once it has one, is newer
    const [named] = replyingRows([{ ...bare, doing: 'work', label: 'Filing a task' }], [working('r1', 'Reading a task')]);
    expect(named).toMatchObject({ r: { label: 'Filing a task' } });
  });

  it('keeps an agent at work on one message and marks a newer one queued for its next turn, in either order', () => {
    const next: BotWait = { actor: 'bot:qa', name: 'QA', state: 'up_next', detail: 'Busy with other work', since: '2026-12-14T12:01:00Z', run_id: null, message_id: 'm3' };
    for (const waits of [[working('r1', 'Thinking'), next], [next, working('r1', 'Thinking')]]) {
      const rows = replyingRows([], waits);
      expect(rows).toHaveLength(1);
      expect(rows[0]).toMatchObject({ k: 'live', queued: true, r: { run: 'r1', label: THINKING } });
    }
    expect(replyingRows([], [working('r1', 'Thinking')])[0]).not.toHaveProperty('queued');
  });
});

describe("a run's activity drawer", () => {
  it('lists tool calls by label, one line per stretch of thinking or writing, marks a failed call, and counts calls', () => {
    const at = (s: number) => `2026-12-14T12:00:${String(s).padStart(2, '0')}Z`;
    const first = foldSteps({ lines: [], calls: 0, after: 0 }, [
      { seq: 1, kind: 'delta', compact: true, created_at: at(1) },
      { seq: 2, kind: 'delta', compact: true, created_at: at(2) },
      { seq: 3, kind: 'tool', compact: true, label: 'Reading a task', created_at: at(3) },
      { seq: 4, kind: 'tool', compact: true, status: 'failed', created_at: at(4) },
    ]);
    const next = foldSteps(first, [
      { seq: 5, kind: 'tool', compact: true, label: 'Filing a task', created_at: at(5) },
      { seq: 6, kind: 'tool', compact: true, created_at: at(6) },
      { seq: 7, kind: 'delta', created_at: at(7) },
      { seq: 8, kind: 'message', created_at: at(8) },
    ]);
    expect(next.calls).toBe(2);
    expect(next.after).toBe(8);
    expect(next.lines.map((l) => [l.what, !!l.failed])).toEqual([
      [THINKING, false],
      ['Reading a task', true],
      ['Filing a task', false],
      ['Writing a reply', false],
    ]);
    expect(next.lines[0]?.at).toBe(at(2));
  });

  it('marks no stretch of thinking or writing failed for a failed status with no call before it', () => {
    const at = (s: number) => `2026-12-14T12:00:${String(s).padStart(2, '0')}Z`;
    const held = foldSteps({ lines: [], calls: 0, after: 0 }, [
      { seq: 1, kind: 'delta', compact: true, created_at: at(1) },
      { seq: 2, kind: 'tool', compact: true, status: 'failed', created_at: at(2) },
      { seq: 3, kind: 'message', created_at: at(3) },
      { seq: 4, kind: 'tool', compact: true, status: 'failed', created_at: at(4) },
    ]);
    expect(held.lines.map((l) => [l.what, !!l.failed])).toEqual([
      [THINKING, false],
      ['Writing a reply', false],
    ]);
  });
});
