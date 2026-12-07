import { afterEach, describe, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import { inboxKeys, refreshInbox, saveRules, type InboxRead } from './queries';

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
});
