import { describe, expect, it } from 'vitest';
import { leaveWords, lockedReq, skipBlocked, skipRuleOn } from './stageHelpers';
import type { StageRule } from './types';

describe('stageHelpers', () => {
  it('describes requirements in plain words and flags locked gates', () => {
    expect(leaveWords({ kind: 'item', condition: 'pr_open' })).toBe('PR open');
    expect(leaveWords({ kind: 'ok', who_oks: 'people_only' })).toBe('Human approval');
    expect(leaveWords({ kind: 'page', settings: { document: 'Spec' } })).toBe('Approve Spec');
    expect(leaveWords({ kind: 'item', condition: 'checks_pass' })).toBe('Checks pass');
    expect(lockedReq({ kind: 'item', condition: 'in_release' })).toBe(true);
    expect(lockedReq({ kind: 'pr_merged' })).toBe(true);
    expect(lockedReq({ kind: 'item', condition: 'checks_pass' })).toBe(false);
    expect(lockedReq({ kind: 'item', condition: 'checks_pass', can_push_past: false })).toBe(true);
  });

  it('says why a skip cannot be set from a stage draft, or empty for an ordinary stage', () => {
    expect(skipBlocked({ name: 'Inbox', first: true, on_enter: {}, requirements: [] })).toBe(
      "Inbox is the pipeline's first stage: a new task would skip it as it is filed.",
    );
    expect(
      skipBlocked({ name: 'Ship', first: false, on_enter: { file_into: 'p2' }, requirements: [] }, (id) => (id === 'p2' ? 'Product' : id)),
    ).toBe('Ship files a task into Product when a task enters it: a skip would leave that undone.');
    expect(skipBlocked({ name: 'Merge', first: false, on_enter: { act: 'github.queue' }, requirements: [] })).toBe(
      'Merge queues PRs to merge when a task enters it: a skip would leave that undone.',
    );
    expect(skipBlocked({ name: 'Review', first: false, on_enter: {}, requirements: [{ kind: 'item', condition: 'pr_merged' }] })).toBe(
      'Review has PR merged, which nobody moves a task past.',
    );
    expect(skipBlocked({ name: 'Review', first: false, on_enter: {}, requirements: [{ kind: 'ok', who_oks: 'people_only' }] })).toBe(
      'Review has Human approval, which only a person OKs.',
    );
    expect(skipBlocked({ name: 'Review', first: false, on_enter: {}, requirements: [{ kind: 'owner_done' }, { kind: 'ok' }] })).toBe('');
  });

  it('finds the one active Skip rule on a stage', () => {
    const active = { id: 'sr1', pipeline_id: 'p1', stages: ['s2'], then: 'skip', status: 'active' } as StageRule;
    const retired = { id: 'sr2', pipeline_id: 'p1', stages: ['s2'], then: 'skip', status: 'retired' } as StageRule;
    const other = { id: 'sr3', pipeline_id: 'p1', stages: ['s2'], then: 'monitor', status: 'active' } as StageRule;
    expect(skipRuleOn([retired, other, active], 'p1', 's2')?.id).toBe('sr1');
    expect(skipRuleOn([retired, other], 'p1', 's2')).toBeUndefined();
  });
});
