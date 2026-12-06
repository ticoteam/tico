import { describe, expect, it } from 'vitest';
import { foldDoneRuns, runDays, type DoneRun } from './doneRuns';

type It =
  | { k: 'day'; key: string; label: string; isNew: boolean }
  | { k: 'did'; key: string; task: boolean; at?: string }
  | { k: 'msg'; key: string };

const NOW = new Date(2026, 10, 18, 15, 0); // Wed, Nov 18 2026, local time
const on = (day: number, hour = 10) => new Date(2026, 10, day, hour).toISOString();
const day = (d: number): It => ({ k: 'day', key: `day:${d}`, label: `day ${d}`, isNew: false });
const done = (id: string, d: number, hour = 10): It => ({ k: 'did', key: `did:${id}`, task: true, at: on(d, hour) });
const msg = (id: string): It => ({ k: 'msg', key: id });
const keys = (items: readonly (It | DoneRun<It>)[]) => items.map((it) => (it.k === 'done-run' ? `run(${it.n}: ${it.label})` : it.key));

describe('folding runs of finished tasks', () => {
  it('folds three or more ✓ lines in a row into one, dropping the day breaks inside, keeping the rows', () => {
    const items = [day(16), msg('m1'), day(17), done('a', 17), done('b', 17), day(18), done('c', 18), done('d', 18, 11)];
    const out = foldDoneRuns(items, NOW);
    expect(keys(out)).toEqual(['day:16', 'm1', 'run(4: yesterday – today)']);
    const run = out[2] as DoneRun<It>;
    expect(run.rows.map((r) => r.key)).toEqual(['did:a', 'did:b', 'did:c', 'did:d']);
    expect(run.key).toBe('run:did:a');
    // opened, a run over days keeps its day breaks, its first day's included
    expect(run.body.map((r) => r.key)).toEqual(['day:17', 'did:a', 'did:b', 'day:18', 'did:c', 'did:d']);
  });

  it('opened, a run within one day is its rows alone: the folded line already names the day', () => {
    const run = foldDoneRuns([day(18), done('a', 18), done('b', 18), done('c', 18)], NOW)[0] as DoneRun<It>;
    expect(run.label).toBe('today');
    expect(run.body.map((r) => r.key)).toEqual(['did:a', 'did:b', 'did:c']);
  });

  it('leaves a run of one or two as it is, day breaks and all', () => {
    const items = [day(17), done('a', 17), day(18), done('b', 18), msg('m1'), done('c', 18)];
    expect(keys(foldDoneRuns(items, NOW))).toEqual(['day:17', 'did:a', 'day:18', 'did:b', 'm1', 'did:c']);
  });

  it('a message, an open task or anything else between ✓ lines ends a run', () => {
    const items = [done('a', 18, 9), done('b', 18, 9), msg('m1'), done('c', 18, 10), done('d', 18, 11), done('e', 18, 12)];
    expect(keys(foldDoneRuns(items, NOW))).toEqual(['did:a', 'did:b', 'm1', 'run(3: today)']);
  });

  it("what follows a run on its last day keeps that day's break", () => {
    const items = [day(16), done('a', 16), day(17), done('b', 17), done('c', 17), msg('m1'), day(18), msg('m2')];
    expect(keys(foldDoneRuns(items, NOW))).toEqual(['run(3: Mon, Nov 16 – yesterday)', 'day:17', 'm1', 'day:18', 'm2']);
  });

  it('the New line is never folded in: it ends a run', () => {
    const fresh: It = { k: 'day', key: 'new', label: 'New', isNew: true };
    const items = [done('a', 18), done('b', 18), fresh, done('c', 18)];
    expect(keys(foldDoneRuns(items, NOW))).toEqual(['did:a', 'did:b', 'new', 'did:c']);
  });

  it('a ✓ line that is not a finished task from the task lists (what Tico did, a message saying done) is not part of a run', () => {
    const did: It = { k: 'did', key: 'did:x', task: false, at: on(18) };
    const items = [done('a', 18), did, done('b', 18), done('c', 18)];
    expect(keys(foldDoneRuns(items, NOW))).toEqual(['did:a', 'did:x', 'did:b', 'did:c']);
  });

  it("names a run's days the way the day breaks do: one day alone, else first – last", () => {
    expect(runDays(on(18), on(18, 14), NOW)).toBe('today');
    expect(runDays(on(17), on(18), NOW)).toBe('yesterday – today');
    expect(runDays(on(10), on(12), NOW)).toBe('Tue, Nov 10 – Thu, Nov 12');
  });
});
