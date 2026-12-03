import { describe, expect, it } from 'vitest';
import { banners, checkMap, consentRefusal, isSyncable, lockOf, rowsToSave, unshown, wordsFor, type MapDraftRow, type SyncPair } from './model';

const pair = (over: Partial<SyncPair> = {}): SyncPair => ({
  id: 'p1',
  link_id: 'l1',
  task_id: 't1',
  provider: 'jira',
  external_key: 'HM-12',
  state: 'active',
  owner: 'human:ana',
  paused_line: null,
  fields: [],
  ...over,
});

const held = (field: 'title' | 'status', code: string, detail: Record<string, unknown> = {}, waited = false) => ({
  field,
  state: 'conflict',
  shown: 'needs_you' as const,
  needs_owner: waited ? 0 : 1,
  line: `line for ${code}`,
  hold: { field, code, line: `line for ${code}`, detail, waited_at: waited ? '2026-12-01T10:00:00Z' : null },
});

const choices = (b: { actions: { choice: string }[] }) => b.actions.map((a) => a.choice);

describe('which links sync', () => {
  it('only a Jira or Linear issue linked through its connection', () => {
    expect(isSyncable({ source: 'jira', item_type: 'issue', connection_id: 'c1' })).toBe(true);
    expect(isSyncable({ source: 'linear', item_type: 'issue', connection_id: 'c1' })).toBe(true);
    expect(isSyncable({ source: 'jira', item_type: 'issue', connection_id: '' })).toBe(false);
    expect(isSyncable({ source: 'close', item_type: 'opportunity', connection_id: 'c1' })).toBe(false);
    expect(isSyncable({ source: null, item_type: null })).toBe(false);
  });

  it('speaks each tracker in its own words', () => {
    expect(wordsFor('jira')).toMatchObject({ label: 'Jira', scope: 'Project', status: 'Status' });
    expect(wordsFor('linear')).toMatchObject({ label: 'Linear', scope: 'Team', status: 'Workflow state' });
  });
});

describe('the consent dialog', () => {
  it('says why a link may not sync, and which refusals still allow the title alone', () => {
    const w = wordsFor('jira');
    expect(consentRefusal('counsel_page_copy', '', w)).toMatchObject({ titleOnly: false });
    expect(consentRefusal('record_integration', '', w)?.text).toMatch(/person's or an agent's own key/);
    expect(consentRefusal('already_paired', '', w)?.title).toMatch(/already syncs/);
    expect(consentRefusal('issue_already_paired', '', w)?.title).toMatch(/Another task/);
    expect(consentRefusal('forbidden', 'Syncing needs Read and write', w)?.text).toBe('Syncing needs Read and write');
    expect(consentRefusal('network', '', w)).toBeNull();
  });

  it('turns a status that cannot sync into a title-only state with its way out', () => {
    expect(lockOf('release_closeout', wordsFor('jira'))).toMatchObject({ choices: [] });
    expect(lockOf('no_status_map', wordsFor('linear'))).toMatchObject({ choices: ['title_only', 'map'] });
    expect(lockOf('title_only', wordsFor('jira'))).toMatchObject({ choices: ['both'] });
    expect(lockOf(null, wordsFor('jira'))).toBeNull();
  });
});

describe('the banners on a synced task', () => {
  it('a paused pair asks to confirm again, and nothing else shows while it is paused', () => {
    const got = banners(pair({ state: 'paused', paused_line: 'Who can see this task changed. Confirm sync again', fields: [held('title', 'conflict')] }));
    expect(got.map((b) => b.kind)).toEqual(['paused']);
    expect(got[0]?.line).toMatch(/Who can see/);
    expect(choices(got[0]!)).toEqual(['confirm', 'stop']);
  });

  it('a move Tico held names its unmet checks and offers Move it as me, Send Tico\'s status and Wait', () => {
    const [b] = banners(pair({ fields: [held('status', 'held', { target: 'eng-review', missing: ['PR open', 'Checks pass'], remote: 's-3' })] }));
    expect(b?.kind).toBe('held');
    expect(b?.missing).toEqual(['PR open', 'Checks pass']);
    expect(choices(b!)).toEqual(['move_as_me', 'keep_tico', 'wait']);
  });

  it('a held status whose issue moved to a status that maps nowhere still sends Tico\'s status, with no move to make', () => {
    const [b] = banners(pair({ fields: [held('status', 'held', { target: null, missing: ['PR open'], remote: 's-9' })] }));
    expect(choices(b!)).toEqual(['keep_tico', 'wait']);
    expect(b?.actions[0]?.label).toBe("Send Tico's status");
  });

  it('a held title has no move to make as you', () => {
    const [b] = banners(pair({ fields: [held('title', 'held', { remote: 'New title' })] }));
    expect(choices(b!)).toEqual(['keep_tico', 'wait']);
  });

  it('both sides changed: Keep Tico\'s, Keep Jira\'s or Stop syncing, in the tracker\'s name', () => {
    const [b] = banners(pair({ provider: 'linear', fields: [held('title', 'conflict', { local: 'A', remote: 'B' })] }));
    expect(b?.kind).toBe('conflict');
    expect(b?.actions.map((a) => a.label)).toEqual(["Keep Tico's", "Keep Linear's", 'Stop syncing']);
    expect(b?.sides).toEqual({ tico: 'A', remote: 'B' });
  });

  it('a status conflict shows the stage and the tracker status by name, and an id only where no name is known', () => {
    const f = { ...held('status', 'conflict', { local: 'eng-review', remote: '10001' }), hold: { ...held('status', 'conflict', { local: 'eng-review', remote: '10001' }).hold, names: { local: 'Review', remote: 'In QA' } } };
    expect(banners(pair({ fields: [f] }))[0]?.sides).toEqual({ tico: 'Review', remote: 'In QA' });
    const unnamed = { ...f, hold: { ...f.hold, names: { local: 'Review' } } };
    expect(banners(pair({ fields: [unnamed] }))[0]?.sides).toEqual({ tico: 'Review', remote: '10001' });
  });

  it('a starting difference is answered like a conflict', () => {
    const [b] = banners(pair({ fields: [held('status', 'start_differs', { local: 'eng-build', remote: 's-1' })] }));
    expect(choices(b!)).toEqual(['keep_tico', 'keep_external', 'stop']);
  });

  it('unsure whether a write landed: Check again, Keep Tico\'s or Keep Jira\'s', () => {
    const [b] = banners(pair({ fields: [held('status', 'unknown', { action: 'a1', value: 's-2' })] }));
    expect(b?.kind).toBe('unsure');
    expect(choices(b!)).toEqual(['retry', 'keep_tico', 'keep_external']);
  });

  it('a refused write gives the tracker\'s reason and a way to open the issue there', () => {
    const [failed] = banners(pair({ fields: [held('status', 'failed', { error: 'Field Sprint is required' })] }), 'https://acme.atlassian.net/browse/HM-12');
    expect(failed?.kind).toBe('refused');
    expect(failed?.reason).toBe('Field Sprint is required');
    expect(failed?.open).toBe('https://acme.atlassian.net/browse/HM-12');
    expect(choices(failed!)).toEqual(['retry']);
    const [long] = banners(pair({ fields: [held('title', 'too_long', { over: 12 })] }));
    expect(long?.kind).toBe('refused');
    expect(choices(long!)).toEqual(['keep_external']);
  });

  it('a status that maps nowhere points at the mapping', () => {
    const [b] = banners(pair({ fields: [held('status', 'unmapped_status', { remote: 's-9' })] }));
    expect(b?.kind).toBe('unmapped');
    expect(choices(b!)).toEqual(['map', 'wait']);
  });

  it('a field its owner chose to wait on, or one that matches, shows nothing', () => {
    expect(banners(pair({ fields: [held('status', 'held', { target: 'x' }, true)] }))).toEqual([]);
    expect(banners(pair({ fields: [{ field: 'title', state: 'synced', shown: 'matching', needs_owner: 0, line: '' }] }))).toEqual([]);
  });
});

describe('the status mapping table', () => {
  const stages = [
    { id: 'eng-build', name: 'Build' },
    { id: 'eng-review', name: 'Review' },
    { id: '__done__', name: 'Finish task' },
  ];
  const names = { 's-1': 'To Do', 's-2': 'In Progress', 's-3': 'Done' };
  const row = (stage_id: string, status_id: string, inbound = true, outbound = true): MapDraftRow => ({ stage_id, status_id, inbound, outbound });

  it('flags one status taken in to two stages on both rows, and blocks saving', () => {
    const got = checkMap([row('eng-build', 's-2'), row('eng-review', 's-2')], stages, names, wordsFor('jira'));
    expect(got.ok).toBe(false);
    expect(got.rows[0]?.error).toMatch(/In Progress already moves a task to Review/);
    expect(got.rows[1]?.error).toMatch(/In Progress already moves a task to Build/);
  });

  it('two stages sending to one status is said on each, but only one may take it back', () => {
    const got = checkMap([row('eng-build', 's-2', true, true), row('eng-review', 's-2', false, true)], stages, names, wordsFor('jira'));
    expect(got.ok).toBe(true);
    expect(got.rows[0]?.note).toMatch(/Review also sends In Progress/);
    expect(got.rows[1]?.note).toMatch(/Build also sends In Progress/);
  });

  it('one stage taking the same status in twice is refused, as the server refuses it', () => {
    const got = checkMap([row('eng-build', 's-2', true, true), row('eng-build', 's-2', true, false)], stages, names, wordsFor('jira'));
    expect(got.ok).toBe(false);
    expect(got.rows[1]?.error).toMatch(/In Progress already moves a task to Build/);
  });

  it('a stage that sends two statuses is refused', () => {
    const got = checkMap([row('eng-build', 's-1', false, true), row('eng-build', 's-2', false, true)], stages, names, wordsFor('jira'));
    expect(got.ok).toBe(false);
    expect(got.rows[1]?.error).toMatch(/Build already sends To Do/);
  });

  it('a stage with nothing sent out is not shown in the tracker', () => {
    expect(unshown([row('eng-build', 's-1'), row('eng-review', 's-2', true, false), row('__done__', '')], stages)).toEqual(['eng-review', '__done__']);
  });

  it('saves only rows with a status, with its name and category', () => {
    const statuses = [{ id: 's-3', name: 'Done', category: 'done' }];
    expect(rowsToSave([row('eng-build', ''), row('__done__', 's-3', true, true)], statuses)).toEqual([
      { stage_id: '__done__', status_id: 's-3', status_name: 'Done', category: 'done', inbound: true, outbound: true },
    ]);
  });
});
