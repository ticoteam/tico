import { afterEach, describe, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import { inboxKeys, inboxQuery, refreshInbox, saveRules, type InboxRead } from './queries';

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
});

describe('The first read of a list', () => {
  const item = (ref: string) => ({ item_ref: ref, lane: 'tasks', title: ref }) as unknown as InboxRead['items'][number];
  const pages = () => queryClient.getQueryData<{ pages: InboxRead[] }>(inboxKeys.list('all', 'main'))?.pages;
  const isQuick = (input: RequestInfo | URL) => String(input instanceof Request ? input.url : input).includes('quick=true');

  it('draws the quick read while the full read is out, then the full read replaces it', async () => {
    let land: (r: Response) => void = () => undefined;
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) =>
      isQuick(input) ? json({ ...inbox(''), quick: true, items: [item('task:a')] }) : new Promise<Response>((r) => (land = r)),
    );
    const reading = queryClient.fetchInfiniteQuery(inboxQuery('all', 'main'));
    await vi.waitFor(() => expect(pages()?.[0]?.items.map((i) => i.item_ref)).toEqual(['task:a']));
    expect(pages()![0]!.quick).toBe(true);
    land(json({ ...inbox(''), quick: false, items: [item('thread:b'), item('task:a')] }));
    await reading;
    expect(pages()!.map((p) => p.items.map((i) => i.item_ref))).toEqual([['thread:b', 'task:a']]);
    expect(pages()![0]!.quick).toBe(false);
  });

  it('drops a quick read that lands after the full one, and asks for none once the list is read', async () => {
    let quick: (r: Response) => void = () => undefined;
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) =>
      isQuick(input) ? new Promise<Response>((r) => (quick = r)) : json({ ...inbox(''), quick: false, items: [item('thread:b')] }),
    );
    await queryClient.fetchInfiniteQuery(inboxQuery('all', 'main'));
    quick(json({ ...inbox(''), quick: true, items: [item('task:a')] }));
    await new Promise((r) => setTimeout(r, 0));
    expect(pages()!.map((p) => p.items.map((i) => i.item_ref))).toEqual([['thread:b']]);
    vi.mocked(fetch).mockClear();
    await queryClient.refetchQueries({ queryKey: inboxKeys.list('all', 'main') });
    expect(vi.mocked(fetch).mock.calls.filter(([u]) => isQuick(u as RequestInfo))).toHaveLength(0);
  });
});

