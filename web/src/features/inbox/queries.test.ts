import { InfiniteQueryObserver } from '@tanstack/react-query';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import { inboxKeys, inboxQuery, inboxRulesQuery, readRules, refreshInbox, saveRules, type InboxRead, type InboxRulesRead } from './queries';

/* The Inbox's reads are numbered as they start, so the rules sheet can tell a read that saw a save from one that may not
   have (RulesSheet.test.tsx tests the sheet's side). */
const json = (body: unknown) => new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });
const inbox = (rules: string) => ({
  items: [],
  next_cursor: null,
  reset: false,
  section: 'main',
  lane: 'all',
  counts: { main: 0, hidden: 0, snoozed: 0, capped: false, lanes: { tasks: 0, threads: 0, mail: 0 } },
  mail_status: 'unconfigured',
  partial_coverage: false,
  ranked_by: 'default',
  scoring: false,
  rules,
  previous_rules: null,
  can_revert: false,
});

afterEach(() => {
  vi.restoreAllMocks();
  queryClient.clear();
});

describe('Inbox reads and a rules save', () => {
  it('a Refresh sent before a save and landing after it is numbered as a read the save may not have reached', async () => {
    let land: (r: Response) => void = () => undefined;
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const method = (input instanceof Request ? input.method : init?.method) ?? 'GET';
      if (method === 'PUT') return json({ rules: 'Saved.', previous_rules: '', can_revert: true });
      return new Promise<Response>((r) => (land = r));
    });
    const refreshing = refreshInbox('all', 'main');
    await vi.waitFor(() => expect(fetch).toHaveBeenCalledTimes(1));
    const saved = await saveRules('Saved.');
    land(json(inbox('')));
    await vi.waitFor(() => expect(queryClient.getQueryData(inboxKeys.list('all', 'main'))).toBeTruthy());
    const [page] = queryClient.getQueryData<{ pages: InboxRead[] }>(inboxKeys.list('all', 'main'))!.pages;
    expect(page!.read_seq).toBeLessThanOrEqual(saved.after_read);
    void refreshing.catch(() => undefined);
  });

  it('patches cached Inbox pages in place when saveRules is called with reread: false', async () => {
    queryClient.setQueryData(inboxKeys.list('all', 'main'), { pages: [inbox('Old.')], pageParams: [null] });
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(json({ rules: 'New.', previous_rules: 'Old.', can_revert: true }));
    await saveRules('New.', { reread: false });
    expect(fetch).toHaveBeenCalledTimes(1);
    const [cached] = queryClient.getQueryData<{ pages: InboxRead[] }>(inboxKeys.list('all', 'main'))!.pages;
    expect(cached).toMatchObject({ rules: 'New.', previous_rules: 'Old.', can_revert: true });
  });

  it('omits rewrite on text-only PUT, preserves cached rewrite prefs, and numbers rules reads against saves', async () => {
    const rewrite = { enabled: true, model: 'tico-low-1.0', pool: 'default' };
    const choices = { rewrite_models: [{ id: 'tico-low-1.0', name: 'Haiku' }], rewrite_pools: [{ id: 'default', name: 'Default' }] };
    const baseRules = { previous_rules: null, can_revert: false, hiding: true, hiding_off: null, hiding_resumes_at: null };
    queryClient.setQueryData<InboxRulesRead>(inboxKeys.rules, { rules: 'Old.', ...baseRules, rewrite, ...choices, read_seq: 1 });
    const sent: unknown[] = [];
    let landRead: (r: Response) => void = () => undefined;
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      if (((input instanceof Request ? input.method : init?.method) ?? 'GET') === 'PUT') {
        sent.push(JSON.parse(String(init?.body ?? '{}')));
        return json({ rules: 'New.', ...baseRules, changed: true });
      }
      return new Promise<Response>((r) => (landRead = r));
    });

    await saveRules('New.', { reread: false });
    expect(sent[0]).toEqual({ rules: 'New.' });
    expect(queryClient.getQueryData<InboxRulesRead>(inboxKeys.rules)).toMatchObject({ rules: 'New.', rewrite, ...choices });

    const updated = { enabled: true, model: 'claude-sonnet-4-5', pool: 'human:u1' };
    const staleRead = queryClient.fetchQuery(inboxRulesQuery);
    await vi.waitFor(() => expect(fetch).toHaveBeenCalledTimes(2));
    const saved = await saveRules('New.', { reread: false, rewrite: updated });
    expect(sent[1]).toEqual({ rules: 'New.', rewrite: updated });
    expect(queryClient.getQueryData<InboxRulesRead>(inboxKeys.rules)).toMatchObject({ rewrite: updated, ...choices });

    landRead(json({ rules: 'Stale.', ...baseRules, rewrite: { enabled: false, model: 'tico-low-1.0', pool: 'default' }, ...choices }));
    expect((await staleRead).read_seq).toBeLessThanOrEqual(saved.after_read);
    vi.mocked(fetch).mockResolvedValueOnce(json({ rules: 'New.', ...baseRules, rewrite: updated, ...choices }));
    expect((await readRules()).read_seq).toBeGreaterThan(saved.after_read);
  });

  it('keeps a never-set-up mark through a rules save and drops it once a summary setting is saved', async () => {
    const rewrite = { enabled: false, model: 'tico-low-1.0', pool: 'default' };
    const baseRules = { previous_rules: null, can_revert: false, hiding: true, hiding_off: null, hiding_resumes_at: null };
    queryClient.setQueryData<InboxRulesRead>(inboxKeys.rules, {
      rules: '', ...baseRules, rewrite, rewrite_unset: true, rewrite_models: [], rewrite_pools: [], read_seq: 1,
    });
    const unset = () => queryClient.getQueryData<InboxRulesRead>(inboxKeys.rules)?.rewrite_unset;
    vi.spyOn(globalThis, 'fetch')
      .mockResolvedValueOnce(json({ rules: 'New.', ...baseRules, rewrite, rewrite_unset: true, changed: true }))
      .mockResolvedValueOnce(json({ rules: 'New.', ...baseRules, rewrite, changed: true }));
    await saveRules('New.', { reread: false });
    expect(unset()).toBe(true);
    const firstOff = { rewrite: { ...rewrite, summarize_all: false }, expected_rewrite: rewrite, expected_rewrite_unset: true as const };
    await saveRules(undefined, firstOff);
    expect(JSON.parse(String(vi.mocked(fetch).mock.lastCall?.[1]?.body))).toEqual(firstOff);
    expect(unset()).toBeUndefined();
  });

  it('omits rules key on settings-only PUT, sends expected_rewrite, and invalidates rules cache on 409 conflict', async () => {
    const prior = { enabled: true, model: 'tico-low-1.0', pool: 'default' };
    const updated = { enabled: true, model: 'claude-sonnet-4-5', pool: 'human:u1' };
    const choices = { rewrite_models: [{ id: 'tico-low-1.0', name: 'Haiku' }], rewrite_pools: [{ id: 'default', name: 'Default' }] };
    const baseRules = { previous_rules: null, can_revert: false, hiding: true, hiding_off: null, hiding_resumes_at: null };
    queryClient.setQueryData<InboxRulesRead>(inboxKeys.rules, { rules: 'Old.', ...baseRules, rewrite: prior, ...choices, read_seq: 1 });
    const sent: Record<string, unknown>[] = [];
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      if (((input instanceof Request ? input.method : init?.method) ?? 'GET') === 'PUT') {
        sent.push(JSON.parse(String(init?.body ?? '{}')) as Record<string, unknown>);
        if (sent.length === 1) return json({ rules: 'Old.', ...baseRules, rewrite: updated, changed: true });
        return new Response(
          JSON.stringify({ error: { code: 'revision', detail: 'Your LLM rewrite settings changed in another session.' } }),
          { status: 409, headers: { 'Content-Type': 'application/json' } },
        );
      }
      return json({ rules: 'Old.', ...baseRules, rewrite: { ...prior, enabled: false }, ...choices });
    });

    await saveRules(undefined, { reread: false, rewrite: updated, expected_rewrite: prior });
    expect('rules' in sent[0]!).toBe(false);
    expect(sent[0]).toEqual({ rewrite: updated, expected_rewrite: prior });

    await expect(
      saveRules('New.', { reread: false, rewrite: { ...updated, summarize_all: false }, expected_rewrite: { ...prior, summarize_all: true } }),
    ).rejects.toMatchObject({ status: 409, code: 'revision' });
    expect(sent[1]).toEqual({ rules: 'New.', rewrite: { ...updated, summarize_all: false }, expected_rewrite: { ...prior, summarize_all: true } });
    expect(queryClient.getQueryState(inboxKeys.rules)?.isInvalidated).toBe(true);
  });
});

describe('The first read of a list', () => {
  const item = (ref: string) => ({ item_ref: ref, lane: 'tasks', title: ref }) as unknown as InboxRead['items'][number];
  const pages = () => queryClient.getQueryData<{ pages: InboxRead[] }>(inboxKeys.list('all', 'main'))?.pages;
  const quick = () => queryClient.getQueryData<InboxRead>(inboxKeys.quick('all', 'main'));
  const isQuick = (input: RequestInfo | URL) => String(input instanceof Request ? input.url : input).includes('quick=true');

  it('keeps the quick read apart while the full read is out; the list is the full read alone', async () => {
    let land: (r: Response) => void = () => undefined;
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) =>
      isQuick(input) ? json({ ...inbox(''), quick: true, items: [item('task:a')] }) : new Promise<Response>((r) => (land = r)),
    );
    const reading = queryClient.fetchInfiniteQuery(inboxQuery('all', 'main'));
    await vi.waitFor(() => expect(quick()?.items.map((i) => i.item_ref)).toEqual(['task:a']));
    expect(pages()).toBeUndefined();
    land(json({ ...inbox(''), quick: false, items: [item('thread:b'), item('task:a')] }));
    await reading;
    expect(pages()!.map((p) => p.items.map((i) => i.item_ref))).toEqual([['thread:b', 'task:a']]);
  });

  it('keeps the quick page on screen when a write rereads the Inbox while the first read is out', async () => {
    // TanStack Query never cancels a first read (no data yet) for a reread: the read out answers both.
    const lands: ((r: Response) => void)[] = [];
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) =>
      isQuick(input) ? json({ ...inbox(''), quick: true, items: [item('task:a')] }) : new Promise<Response>((r) => lands.push(r)),
    );
    const observer = new InfiniteQueryObserver(queryClient, inboxQuery('all', 'main'));
    const stop = observer.subscribe(() => undefined);
    await vi.waitFor(() => expect(quick()?.items).toHaveLength(1));
    void queryClient.invalidateQueries({ queryKey: inboxKeys.root });
    await new Promise((r) => setTimeout(r, 0));
    expect(lands).toHaveLength(1);
    expect(quick()?.items).toHaveLength(1);
    lands[0]!(json({ ...inbox(''), quick: false, items: [item('thread:c')] }));
    await vi.waitFor(() => expect(observer.getCurrentResult().data).toBeTruthy());
    stop();
  });

  it('drops a quick read that lands after the full one, and asks for none once the list is read', async () => {
    let late: (r: Response) => void = () => undefined;
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) =>
      isQuick(input) ? new Promise<Response>((r) => (late = r)) : json({ ...inbox(''), quick: false, items: [item('thread:b')] }),
    );
    await queryClient.fetchInfiniteQuery(inboxQuery('all', 'main'));
    late(json({ ...inbox(''), quick: true, items: [item('task:a')] }));
    await new Promise((r) => setTimeout(r, 0));
    expect(quick()).toBeUndefined();
    vi.mocked(fetch).mockClear();
    await queryClient.refetchQueries({ queryKey: inboxKeys.list('all', 'main') });
    expect(vi.mocked(fetch).mock.calls.filter(([u]) => isQuick(u as RequestInfo))).toHaveLength(0);
  });
});
