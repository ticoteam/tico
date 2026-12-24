import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { useState, type ReactNode } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { EmailSendDetail, NeedsYouItem } from '@/api/schema';
import { timelineKey } from '@/conversation';
import { keys, queryClient } from '@/data';
import { CardsContext } from '@/kit/Popover';
import { Toasts } from '@/kit/Toast';
import { Commits, UNDO_MS } from './commits';
import { InboxCard } from './InboxCard';
import { InboxPage } from './InboxPage';
import { MobileInboxItem } from './MobileInboxItem';
import type { Inbox, InboxItem } from './queries';
import type { Triage } from './triage';

/* High-risk mobile Inbox contracts: version-bound 25-recipient preview, feedback lock (never approves),
   item/version-scoped drafts & rewrites, direct masked key save with no chat bar, and desktop isolation. */

vi.mock('@/conversation', async (actual) => ({ ...(await actual<Record<string, unknown>>()), Conversation: () => <div data-testid="chat" /> }));
vi.mock('./RulesSheet', () => ({ RulesSheet: () => null }));
vi.mock('./HiddenDrawer', () => ({ HiddenDrawer: () => null }));
vi.mock('./TidiedDrawer', () => ({ TidiedDrawer: () => null }));
vi.mock('@/features/threads/exports', () => ({ MenuThreads: () => null }));

const sent: { url: string; body: unknown }[] = [];
let getResponder: (url: string) => unknown = () => ({});
let postResponder: ((url: string, body: unknown) => Response | undefined | Promise<Response | undefined>) | null = null;
const jsonResp = (data: unknown, status = 200) => new Response(JSON.stringify(data), { status, headers: { 'Content-Type': 'application/json' } });

const ACTORS = [
  { id: 'human:dana', kind: 'person' as const, name: 'Dana Ruiz', hue: 210 },
  { id: 'bot:ops', kind: 'agent' as const, name: 'Ops Lead', hue: 140 },
  { id: 'human:ben', kind: 'person' as const, name: 'Ben Patel', hue: 30 },
];
const ask = (id: string, taskId: string, more: Partial<InboxItem> = {}): InboxItem => ({
  created_at: '2026-12-05T10:00:00.000000Z', item_version: '1', pinned: false, score: 0.8, section: 'main',
  item_ref: `ask:v1:${id}`, lane: 'tasks', kind: 'ask', needs_id: `v1:${id}`, task_id: taskId, requirement_id: id,
  title: `Ask ${id}`, line: `Approve ${id}?`, sender: 'bot:ops', ...more,
});
const makeInbox = (items: InboxItem[]): Inbox => ({
  items, next_cursor: null, reset: false, section: 'main', lane: 'all', mail_status: 'ok', partial_coverage: false,
  ranked_by: 'rules', scoring: false, quick: false, rules: '', previous_rules: null, can_revert: false,
  counts: { main: items.length, hidden: 0, snoozed: 0, passed: 0, capped: false, lanes: { tasks: items.length, threads: 0, mail: 0 } },
});
const makeEmail = (to: string[], bcc: string[], more: Partial<EmailSendDetail> = {}): EmailSendDetail => ({
  to, cc: [], bcc, body: 'Full uncut body.\n\nFinal line.', bodies: [], not_before: null, preview_complete: true, shown_hash: 'sha-25',
  send: { id: 'send-25', subject: 'Q4 Update', recipients: [...to, ...bcc], state: 'waiting_approval', attachments: [] } as unknown as EmailSendDetail['send'],
  ...more,
});
const triage = (): Triage => ({ commits: new Commits(), hold: () => undefined, release: vi.fn() });

function renderInbox(ui: ReactNode, { cards = true, requests = [], me = { id: 'human:dana', name: 'Dana Ruiz' } }: { cards?: boolean; requests?: NeedsYouItem[]; me?: { id: string; name: string } | null } = {}) {
  if (cards) document.documentElement.dataset.layout = 'cards';
  else delete document.documentElement.dataset.layout;
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  const byId = Object.fromEntries(ACTORS.map((a) => [a.id, a]));
  for (const c of [client, queryClient]) {
    if (me) c.setQueryData(keys.me(), me);
    c.setQueryData(keys.directory(), { actors: ACTORS, byId });
  }
  client.setQueryData(['flow'], { items: [], requests, order: [], waits: {} });
  const router = createRouter({
    routeTree: createRootRoute({ component: () => <CardsContext value={cards}><Toasts />{ui}</CardsContext> }),
    history: createMemoryHistory({ initialEntries: ['/inbox'] }),
  });
  return { client, ...render(<QueryClientProvider client={client}><RouterProvider router={router} /></QueryClientProvider>) };
}

beforeEach(() => {
  sent.length = 0;
  getResponder = () => ({});
  postResponder = null;
  vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
    const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
    if ((init?.method ?? (input instanceof Request ? input.method : 'GET')).toUpperCase() === 'GET') {
      const res = await getResponder(url);
      return res instanceof Response ? res : jsonResp(res);
    }
    const body = init?.body ? JSON.parse(String(init.body)) : null;
    sent.push({ url, body });
    const custom = await postResponder?.(url, body);
    if (custom) return custom;
    return jsonResp({ ok: true, state: 'granted', level: 'read', task: { id: 't1', version: 4 }, moved: true, version: 4 });
  });
});

afterEach(() => {
  cleanup();
  delete document.documentElement.dataset.layout;
  vi.restoreAllMocks();
  localStorage.clear();
  queryClient.clear();
});

describe('mobile Inbox high-risk contracts', () => {
  it('enforces version-bound 25-recipient preview and ensures feedback can only request changes (never approve)', async () => {
    const bcc24 = Array.from({ length: 24 }, (_, i) => `member${i + 1}@acme.example`);
    const emailAsk = ask('re1', 't-email', { item_version: '10', line: 'Send this email?', rewrite: { ask: 'IGNORED', context: 'IGNORED' } });
    let ready = false;
    getResponder = (url) => {
      if (url.includes('/api/v2/tasks/t-email')) return { task: { id: 't-email', version: 2, status: 'open', title: 'Send', to_leave: [{ requirement_id: 're1', kind: 'ok', line: 'Send this email?', met: false, may: ['ok', 'no'], shows: ['email:send-25'], asked_by: 'bot:ops' }] } };
      if (url.includes('/api/v2/oks/re1')) return { requirement_id: 're1', subject: 'email_send:send-25', shown_hash: ready ? 'sha-25' : null, standing: 'waiting', task_id: 't-email' };
      if (url.includes('/api/v2/email/sends/send-25')) return ready ? makeEmail(['Lead <lead@acme.example>'], bcc24) : makeEmail([], [], { preview_complete: false, shown_hash: null });
      return {};
    };

    // Incomplete/unhashed preview never guesses recipient count and keeps Send disabled.
    renderInbox(<MobileInboxItem item={emailAsk} triage={triage()} />);
    expect((await screen.findByRole('button', { name: /Send email/i })).hasAttribute('disabled')).toBe(true);
    expect(screen.queryByRole('heading', { name: /25/ })).toBeNull();
    cleanup();

    // Complete preview binds 25 recipients (1 To + 24 Bcc), ignores rewrites, and enables Send to 25.
    ready = true;
    renderInbox(<MobileInboxItem item={emailAsk} triage={triage()} />);
    expect(await screen.findByRole('heading', { name: /25 recipients/i })).toBeTruthy();
    expect(screen.queryByText('IGNORED')).toBeNull();
    expect(screen.getByText(/lead@acme\.example/)).toBeTruthy();
    const bccToggle = screen.queryByRole('button', { name: /Bcc.*24/i });
    if (bccToggle) fireEvent.click(bccToggle);
    expect(screen.getByText(/member24@acme\.example/)).toBeTruthy();
    expect(screen.getByRole('region', { name: /Email body/i }).textContent).toContain('Final line.');
    const sendBtn = await screen.findByRole('button', { name: /Send to 25/i });
    await waitFor(() => expect(sendBtn.hasAttribute('disabled')).toBe(false));

    // Feedback removes Send (even after blur); Discard restores it; Request changes posts value:'no' and never /ok.
    const fb = screen.getByRole('textbox', { name: /Feedback/i }) as HTMLInputElement;
    fireEvent.change(fb, { target: { value: 'Remove member24' } });
    fireEvent.blur(fb);
    expect(screen.queryByRole('button', { name: /Send to 25/i })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: /Discard/i }));
    expect(await screen.findByRole('button', { name: /Send to 25/i })).toBeTruthy();

    fireEvent.change(fb, { target: { value: 'Remove member24' } });
    fireEvent.click(screen.getByRole('button', { name: /Request changes/i }));
    await waitFor(() => expect(sent.some((s) => s.url.endsWith('/asks/re1/answer'))).toBe(true));
    expect(sent.some((s) => s.url.endsWith('/asks/re1/ok'))).toBe(false);
    expect(sent.find((s) => s.url.endsWith('/asks/re1/answer'))?.body).toMatchObject({ value: 'no', note: 'Remove member24' });
  });

  it('latches rewrites and scopes feedback drafts strictly by (item_ref, item_version)', async () => {
    const a1 = ask('ra', 'ta', { line: 'Original ask A?' });
    const b1 = ask('rb', 'tb', { line: 'Original ask B?', sender: 'human:ben' });
    getResponder = (url) => {
      if (url.includes('/api/v2/tasks/ta')) return { task: { id: 'ta', version: 1, status: 'open', title: 'A', to_leave: [{ requirement_id: 'ra', met: false, may: ['ok', 'no'], line: 'Original ask A?', asked_by: 'bot:ops' }] } };
      if (url.includes('/api/v2/tasks/tb')) return { task: { id: 'tb', version: 1, status: 'open', title: 'B', to_leave: [{ requirement_id: 'rb', met: false, may: ['ok', 'no'], line: 'Original ask B?', asked_by: 'human:ben' }] } };
      return url.includes('/api/v2/oks/') ? jsonResp({}, 404) : {};
    };
    let setCur!: (next: InboxItem) => void;
    const Host = () => { const [cur, set] = useState(a1); setCur = set; return <MobileInboxItem item={cur} triage={triage()} />; };
    renderInbox(<Host />);
    expect(await screen.findByRole('heading', { name: 'Original ask A?' })).toBeTruthy();
    const fb = () => screen.getByRole('textbox', { name: /Feedback/i }) as HTMLInputElement;

    fireEvent.change(fb(), { target: { value: 'Draft A1' } });
    act(() => setCur({ ...a1, rewrite: { ask: 'Late rewrite A?' } }));
    expect(screen.getByRole('heading', { name: 'Original ask A?' })).toBeTruthy();
    expect(fb().value).toBe('Draft A1');

    act(() => setCur(b1));
    expect(await screen.findByRole('heading', { name: 'Original ask B?' })).toBeTruthy();
    expect(fb().value).toBe('');
    expect(screen.getByRole('button', { name: /Approve/i })).toBeTruthy();

    act(() => setCur(a1));
    expect(fb().value).toBe('Draft A1');
    expect(screen.queryByRole('button', { name: /Approve/i })).toBeNull();

    act(() => setCur({ ...a1, item_version: '2', rewrite: { ask: 'Fresh rewrite A2?' } }));
    expect(await screen.findByRole('heading', { name: 'Fresh rewrite A2?' })).toBeTruthy();
    expect(fb().value).toBe('');
    expect(screen.getByRole('button', { name: /Approve/i })).toBeTruthy();
  });

  it('saves keys via direct masked input to credential-requests with no chat box, grants read-only access, and preserves desktop Push back', async () => {
    const keyReq = { id: 'req-key', kind: 'key', line: 'Stripe key', from_id: 'bot:ops', key: { id: 'k-stripe', title: 'Replace Stripe key', env: 'STRIPE_KEY', label: 'Stripe' } } as NeedsYouItem;
    const keyItem = ask('req-key', '', { item_ref: 'key:req-key', kind: 'key', needs_id: 'req-key', task_id: undefined, requirement_id: undefined, title: 'Replace Stripe key' });
    getResponder = (url) => (url.includes('/api/v2/inbox/tidied') ? { at: null, items: [] } : url.includes('/api/v2/inbox') ? makeInbox([keyItem]) : {});

    renderInbox(<InboxPage />, { requests: [keyReq] });
    const keyInput = (await screen.findByLabelText(/^Key$/i, { selector: 'input' })) as HTMLInputElement;
    expect(keyInput.type).toBe('password');
    expect(keyInput.getAttribute('autocomplete')).toBe('off');
    expect(screen.queryByRole('textbox')).toBeNull();
    const saveBtn = screen.getByRole('button', { name: /^Save(?: key)?$/i });
    expect(saveBtn.hasAttribute('disabled')).toBe(true);
    fireEvent.change(keyInput, { target: { value: '   ' } });
    expect(saveBtn.hasAttribute('disabled')).toBe(true);
    fireEvent.change(keyInput, { target: { value: 'sk_test_synthetic_123' } });
    fireEvent.click(saveBtn);
    await waitFor(() => expect(sent.find((s) => s.url.includes('/credential-requests/k-stripe/save'))?.body).toEqual({ value: 'sk_test_synthetic_123' }));
    expect(keyInput.value).toBe('');
    cleanup();

    const accReq = { id: 'req-acc', kind: 'access', line: 'GitHub', from_id: 'bot:ops', access: { id: 'acc-1', subject: 'bot:ops', subject_name: 'Ops Lead', resource_name: 'GitHub', level: 'read_write', why: 'PRs' } } as NeedsYouItem;
    const accItem = ask('req-acc', '', { item_ref: 'access:req-acc', kind: 'access', needs_id: 'req-acc', task_id: undefined, requirement_id: undefined, title: 'GitHub' });
    renderInbox(<MobileInboxItem item={accItem} triage={triage()} />, { requests: [accReq] });
    expect(await screen.findByRole('button', { name: /^Grant(?: read and write)?$/i })).toBeTruthy();
    expect(screen.queryByRole('textbox')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: /^(?:Grant )?read only$/i }));
    await waitFor(() => expect(sent.find((s) => s.url.includes('/access-requests/acc-1/grant'))?.body).toMatchObject({ level: 'read' }));
    cleanup();

    const deskAsk = ask('r-desk', 't-desk', { title: 'Budget', line: 'Approve budget?' });
    getResponder = (url) => (url.includes('/api/v2/inbox/tidied') ? { at: null, items: [] } : url.includes('/api/v2/inbox') ? makeInbox([deskAsk]) : url.includes('/api/v2/tasks/t-desk') ? { task: { id: 't-desk', version: 1, status: 'open', title: 'Budget', to_leave: [{ requirement_id: 'r-desk', met: false, may: ['ok', 'no'], line: 'Approve budget?' }] } } : {});
    renderInbox(<InboxPage />, { cards: false });
    expect(await screen.findByRole('button', { name: 'Push back' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Inbox filters' })).toBeTruthy();
  });

  it('blocks mismatched email hashes with refresh for both, requires explicit review on fresh hash while open, and passes same-version approval', async () => {
    const bcc24 = Array.from({ length: 24 }, (_, i) => `member${i + 1}@acme.example`);
    const emailAsk = ask('re1', 't-email', { item_version: '10', line: 'Send this email?' });
    const hits = { ok: 0, mail: 0 };
    let mode: 'mismatch' | 'match25' | 'match26' = 'mismatch';
    getResponder = (url) => {
      if (url.includes('/api/v2/me')) {
        return { actor: 'human:dana', email: 'dana@acme.example', role: 'person' };
      }
      if (url.includes('/api/v2/tasks/t-email')) {
        return {
          task: {
            id: 't-email',
            version: mode === 'match26' ? 3 : 2,
            status: 'open',
            title: 'Send',
            to_leave: [{ requirement_id: 're1', kind: 'ok', line: 'Send this email?', met: false, may: ['ok', 'no'], shows: ['email:send-25'], asked_by: 'bot:ops' }],
          },
        };
      }
      if (url.includes('/api/v2/oks/re1')) {
        hits.ok += 1;
        return {
          requirement_id: 're1',
          subject: mode === 'mismatch' ? 'email_send:send-other' : 'email_send:send-25',
          shown_hash: mode === 'match25' ? 'sha-25' : mode === 'match26' ? 'sha-26' : 'sha-other',
          standing: 'waiting',
          task_id: 't-email',
        };
      }
      if (url.includes('/api/v2/email/sends/send-other')) {
        return makeEmail(['Other <other@acme.example>'], [], { shown_hash: 'sha-other' });
      }
      if (url.includes('/api/v2/email/sends/send-25')) {
        hits.mail += 1;
        if (mode === 'match26') {
          return makeEmail(['Lead <lead@acme.example>', 'New <new@acme.example>'], bcc24, {
            shown_hash: 'sha-26',
            body: 'Updated body after edit.',
            not_before: '2026-12-25T15:00:00Z',
          });
        }
        return makeEmail(['Lead <lead@acme.example>'], bcc24, {
          shown_hash: 'sha-25',
          not_before: '2026-12-25T15:00:00Z',
        });
      }
      return {};
    };

    // Mismatched preview disables Send, shows alert + Try again refetching both, and never approves.
    renderInbox(<MobileInboxItem item={emailAsk} triage={triage()} />);
    expect(await screen.findByRole('alert')).toBeTruthy();
    const sendMismatch = screen.getByRole('button', { name: /Send to 25/i });
    expect(sendMismatch.hasAttribute('disabled')).toBe(true);
    fireEvent.click(sendMismatch);
    expect(sent.some((s) => s.url.endsWith('/asks/re1/ok'))).toBe(false);

    // Refreshing into matching same-version preview enables Send and preserves schedule semantics.
    const beforeHits = { ...hits };
    mode = 'match25';
    fireEvent.click(screen.getByRole('button', { name: /Try again/i }));
    await waitFor(() => {
      expect(hits.ok).toBeGreaterThan(beforeHits.ok);
      expect(hits.mail).toBeGreaterThan(beforeHits.mail);
      expect(screen.getByRole('button', { name: /Send to 25/i }).hasAttribute('disabled')).toBe(false);
    });
    expect(screen.getByText(/Sends Dec 25/i)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: /Send to 25/i }));
    await waitFor(() => expect(sent.find((s) => s.url.endsWith('/asks/re1/ok'))?.body).toEqual({ shown_hash: 'sha-25' }));
    cleanup();
    sent.length = 0;

    // Fresh hash arriving while open (even when item_version bumps) requires explicit review before approving.
    let setCur!: (next: InboxItem) => void;
    const Host = () => {
      const [cur, set] = useState(emailAsk);
      setCur = set;
      return <MobileInboxItem item={cur} triage={triage()} />;
    };
    const { client } = renderInbox(<Host />);
    await waitFor(() => expect(screen.getByRole('button', { name: /Send to 25/i }).hasAttribute('disabled')).toBe(false));

    mode = 'match26';
    act(() => setCur({ ...emailAsk, item_version: '11' }));
    await act(async () => {
      await client.invalidateQueries();
      await queryClient.invalidateQueries();
    });
    expect(await screen.findByRole('heading', { name: /26 recipients/i })).toBeTruthy();
    expect(screen.getByRole('region', { name: /Email body/i }).textContent).toContain('Updated body after edit.');
    expect(screen.getByText(/Sends Dec 25/i)).toBeTruthy();
    expect(screen.getByRole('button', { name: /Send to 26/i }).hasAttribute('disabled')).toBe(true);
    fireEvent.click(screen.getByRole('button', { name: /Send to 26/i }));
    expect(sent.some((s) => s.url.endsWith('/asks/re1/ok'))).toBe(false);

    // Typing and discarding feedback never bypasses the review gate.
    const fb = screen.getByRole('textbox', { name: /Feedback/i });
    fireEvent.change(fb, { target: { value: 'Hold on' } });
    fireEvent.click(screen.getByRole('button', { name: /Discard/i }));
    expect(screen.getByRole('button', { name: /Send to 26/i }).hasAttribute('disabled')).toBe(true);

    // Explicit acknowledgment enables Send for the reviewed hash.
    fireEvent.click(screen.getByRole('button', { name: /changes reviewed/i }));
    await waitFor(() => expect(screen.getByRole('button', { name: /Send to 26/i }).hasAttribute('disabled')).toBe(false));
    fireEvent.click(screen.getByRole('button', { name: /Send to 26/i }));
    await waitFor(() => expect(sent.find((s) => s.url.endsWith('/asks/re1/ok'))?.body).toEqual({ shown_hash: 'sha-26' }));
  });

  it('renders SideSegment once on ask, hold, and key items with item.side, toggles back and forth, and keeps Team replies internal', async () => {
    const side = { thread_id: 'side-1', members: ['human:dana', 'human:ben'], unread: 1, last_line: 'Can you check?', passed: false };
    const askWithSide = ask('r-side', 't-side', { title: 'Approve spend', line: 'Approve $500?', side });
    const holdWithSide = ask('h-side', '', {
      item_ref: 'hold:h-side', kind: 'hold', needs_id: undefined, task_id: undefined, requirement_id: undefined,
      hold_id: 'h-side', title: 'Held message', line: 'Held message', side,
    });
    const keyReq = { id: 'req-key-side', kind: 'key', line: 'Stripe key', from_id: 'bot:ops', key: { id: 'k-side', title: 'Save Stripe key', env: 'STRIPE_KEY', label: 'Stripe' } } as NeedsYouItem;
    const keyWithSide = ask('req-key-side', '', {
      item_ref: 'key:req-key-side', kind: 'key', needs_id: 'req-key-side', task_id: undefined, requirement_id: undefined,
      title: 'Save Stripe key', side,
    });

    const cases: { item: InboxItem; requests?: NeedsYouItem[]; sourceCheck: () => void }[] = [
      { item: askWithSide, sourceCheck: () => expect(screen.getByRole('button', { name: /^Approve$/i })).toBeTruthy() },
      { item: holdWithSide, sourceCheck: () => expect(screen.getByRole('button', { name: /Keep blocked/i })).toBeTruthy() },
      { item: keyWithSide, requests: [keyReq], sourceCheck: () => expect(screen.getByLabelText(/^Key$/i, { selector: 'input' })).toBeTruthy() },
    ];

    for (const c of cases) {
      sent.length = 0;
      getResponder = (url) => {
        if (url.includes('/api/v2/inbox/tidied')) return { at: null, items: [] };
        if (url.includes('/api/v2/inbox')) return makeInbox([c.item]);
        if (url.includes('/api/v2/tasks/t-side')) return { task: { id: 't-side', version: 1, status: 'open', title: 'Approve spend', to_leave: [{ requirement_id: 'r-side', met: false, may: ['ok', 'no'], line: 'Approve $500?', asked_by: 'bot:ops' }] } };
        if (url.includes('/api/v2/oks/r-side')) return jsonResp({}, 404);
        if (url.includes('/api/v2/rule-holds/h-side')) return { id: 'h-side', operation: 'mail', state: 'held', outcome: 'blocked', to: ['Client'], task_id: null, created_at: '2026-12-05T10:00:00Z', can_withdraw: false, text: 'Draft email', text_cut: 0, can_send: true, nonce: 'n-1', author: 'bot:ops', rules: [{ id: 'rule-1', kind: 'external', text: 'Approval required', if_broken: 'block' }] };
        return {};
      };

      renderInbox(<InboxPage />, { requests: c.requests ?? [] });
      await waitFor(() => {
        expect(screen.getAllByRole('group', { name: 'Conversation view' })).toHaveLength(1);
        c.sourceCheck();
      });

      // Switch to Team: segment switch still appears once, internal chat and Message team composer appear.
      fireEvent.click(screen.getByRole('button', { name: /^Team/i }));
      await waitFor(() => {
        expect(screen.getAllByRole('group', { name: 'Conversation view' })).toHaveLength(1);
        expect(screen.getByTestId('inbox-side-chat')).toBeTruthy();
      });
      const teamBox = screen.getByRole('textbox', { name: /Message team/i });
      fireEvent.change(teamBox, { target: { value: 'Internal check only' } });
      fireEvent.click(screen.getByRole('button', { name: 'Send' }));
      await waitFor(() => expect(sent.some((s) => s.url.endsWith('/api/v2/threads/side-1/messages'))).toBe(true));
      expect(sent.every((s) => s.url.endsWith('/api/v2/threads/side-1/messages'))).toBe(true);

      // Switch back to source and back to Team again.
      fireEvent.click(screen.getByRole('button', { name: /^Task$/i }));
      await waitFor(() => {
        expect(screen.getAllByRole('group', { name: 'Conversation view' })).toHaveLength(1);
        c.sourceCheck();
      });
      fireEvent.click(screen.getByRole('button', { name: /^Team/i }));
      await waitFor(() => expect(screen.getByTestId('inbox-side-chat')).toBeTruthy());
      cleanup();
    }
  });

  it('guards mobile More move/done actions against email approvals, non-stage asks, and answered tasks while allowing doc approvals', async () => {
    const cases: {
      name: string;
      item: InboxItem;
      task: Record<string, unknown>;
      okResp: () => unknown;
      canMove: boolean;
      canClose: boolean;
    }[] = [
      {
        name: 'email approval',
        item: ask('re1', 't-mail', { line: 'Send this email?' }),
        task: {
          id: 't-mail', version: 2, status: 'open', title: 'Send', can_close: true, mover: true,
          to_leave: [{ requirement_id: 're1', kind: 'ok', line: 'Send this email?', met: false, may: ['ok', 'no'], shows: ['email:send-25'], asked_by: 'bot:ops' }],
        },
        okResp: () => ({ requirement_id: 're1', subject: 'email_send:send-25', shown_hash: 'sha-25', standing: 'waiting', task_id: 't-mail' }),
        canMove: false,
        canClose: false,
      },
      {
        name: 'outbound non-stage ask',
        item: ask('ro1', 't-out', { line: 'Approve post?' }),
        task: {
          id: 't-out', version: 2, status: 'open', title: 'Post', can_close: true, mover: true,
          to_leave: [{ requirement_id: 'ro1', kind: 'ok', line: 'Approve post?', met: false, may: ['ok', 'no'], shows: ['outbound:o1'], asked_by: 'bot:ops' }],
        },
        okResp: () => ({ requirement_id: 'ro1', subject: 'outbound:o1', shown_hash: 'sha-o1', standing: 'waiting', task_id: 't-out', action: { id: 'o1', kind: 'post', text: 'Hi' } }),
        canMove: false,
        canClose: false,
      },
      {
        name: 'answered ask',
        item: ask('ra1', 't-ans', { line: 'Approve?' }),
        task: {
          id: 't-ans', version: 2, status: 'open', title: 'Done ask', can_close: true, mover: true,
          to_leave: [{ requirement_id: 'ra1', kind: 'ok', line: 'Approve?', met: true, may: ['ok', 'no'], asked_by: 'bot:ops' }],
        },
        okResp: () => jsonResp({}, 404),
        canMove: false,
        canClose: false,
      },
      {
        name: 'document review ask',
        item: ask('rd1', 't-doc', { line: 'Review spec?' }),
        task: {
          id: 't-doc', version: 2, status: 'open', title: 'Spec', can_close: true, mover: true,
          documents: [{ file_id: 'doc-1', version: 1, title: 'Spec', name: 'spec.md' }],
          to_leave: [{ requirement_id: 'rd1', kind: 'document', line: 'Review spec?', met: false, may: ['ok', 'no'], shows: ['file:doc-1@v1'], approval: { file_id: 'doc-1', document: 'Spec', version: 1 }, asked_by: 'bot:ops' }],
        },
        okResp: () => jsonResp({}, 404),
        canMove: true,
        canClose: true,
      },
      {
        name: 'plain stage ask',
        item: ask('rp1', 't-plain', { line: 'Approve budget?' }),
        task: {
          id: 't-plain', version: 2, status: 'open', title: 'Budget', can_close: true, mover: true,
          to_leave: [{ requirement_id: 'rp1', kind: 'ok', line: 'Approve budget?', met: false, may: ['ok', 'no'], asked_by: 'bot:ops' }],
        },
        okResp: () => jsonResp({}, 404),
        canMove: true,
        canClose: true,
      },
    ];

    for (const c of cases) {
      getResponder = (url) => {
        if (url.includes('/api/v2/inbox/tidied')) return { at: null, items: [] };
        if (url.includes('/api/v2/inbox')) return makeInbox([c.item]);
        if (url.includes(`/api/v2/tasks/${c.item.task_id}`)) return { task: c.task, can_close: true, mover: true };
        if (url.includes('/api/v2/oks/')) return c.okResp();
        if (url.includes('/api/v2/email/sends/send-25')) return makeEmail(['Lead <lead@acme.example>'], []);
        return {};
      };
      renderInbox(<InboxPage />);
      await waitFor(() => expect(screen.getByRole('button', { name: 'More' })).toBeTruthy());
      // Wait for task detail & preview queries to settle before opening More.
      if (c.name === 'email approval') {
        const b = await screen.findByRole('button', { name: /Send email/i });
        await waitFor(() => expect(b.hasAttribute('disabled')).toBe(false));
      } else if (c.name === 'document review ask') {
        await screen.findByRole('link', { name: /Review v1/i });
      } else if (c.name === 'plain stage ask') {
        const b = await screen.findByRole('button', { name: /^Approve$/i });
        await waitFor(() => expect(b.hasAttribute('disabled')).toBe(false));
      } else if (c.name === 'outbound non-stage ask') {
        await screen.findByRole('alert');
      } else {
        await screen.findByRole('heading', { name: new RegExp(c.item.line!) });
        await waitFor(() => expect(screen.queryByRole('button', { name: /^Approve$/i })).toBeNull());
      }

      fireEvent.click(screen.getByRole('button', { name: 'More' }));
      await screen.findByRole('menuitem', { name: 'View details' });
      expect(!!screen.queryByRole('menuitem', { name: 'Mark done' }), `${c.name}: Mark done`).toBe(c.canMove);
      expect(!!screen.queryByRole('menuitem', { name: 'Close task' }), `${c.name}: Close task`).toBe(c.canClose);
      cleanup();
    }
  });

  it('guards approval while task_changed refetches are pending, preserves Changes reviewed on updated preview, and surfaces failedToast if preview is unchanged', async () => {
    const emailAsk = ask('re1', 't-email', { item_version: '10', line: 'Send this email?' });
    let phase: 'v2' | 'v3' | 'same' = 'v2';
    const releases: (() => void)[] = [];
    let blockRefetch = false;
    getResponder = async (url) => {
      if (blockRefetch && url.includes('/api/v2/email/sends/send-25')) {
        await new Promise<void>((resolve) => {
          releases.push(resolve);
        });
      }
      if (url.includes('/api/v2/tasks/t-email')) {
        return {
          task: {
            id: 't-email',
            version: phase === 'v3' ? 3 : 2,
            status: 'open',
            title: 'Send',
            to_leave: [{ requirement_id: 're1', kind: 'ok', line: 'Send this email?', met: false, may: ['ok', 'no'], shows: ['email:send-25'], asked_by: 'bot:ops' }],
          },
        };
      }
      if (url.includes('/api/v2/oks/re1')) {
        return {
          requirement_id: 're1',
          subject: 'email_send:send-25',
          shown_hash: phase === 'v3' ? 'sha-26' : 'sha-25',
          standing: 'waiting',
          task_id: 't-email',
        };
      }
      if (url.includes('/api/v2/email/sends/send-25')) {
        if (phase === 'v3') {
          return makeEmail(['Lead <lead@acme.example>', 'New <new@acme.example>'], [], { shown_hash: 'sha-26', body: 'Changed body.' });
        }
        return makeEmail(['Lead <lead@acme.example>'], [], { shown_hash: 'sha-25' });
      }
      return {};
    };
    let rejectNext = true;
    postResponder = (url) => {
      if (url.endsWith('/asks/re1/ok') && rejectNext) {
        rejectNext = false;
        return jsonResp({ error: 'task_changed', detail: 'Changed since you saw it' }, 409);
      }
      return undefined;
    };

    // 1) task_changed with updated preview: Send stays disabled while refetches are pending, then requires Changes reviewed.
    renderInbox(<MobileInboxItem item={emailAsk} triage={triage()} />);
    const sendBtn = await screen.findByRole('button', { name: /Send email/i });
    await waitFor(() => expect(sendBtn.hasAttribute('disabled')).toBe(false));

    phase = 'v3';
    blockRefetch = true;
    fireEvent.click(sendBtn);
    await waitFor(() => expect(releases.length).toBeGreaterThan(0));
    // Pending refresh must keep Send disabled and block duplicate /ok requests.
    expect(screen.getByRole('button', { name: /Send email/i }).hasAttribute('disabled')).toBe(true);
    fireEvent.click(screen.getByRole('button', { name: /Send email/i }));
    expect(sent.filter((s) => s.url.endsWith('/asks/re1/ok'))).toHaveLength(1);

    blockRefetch = false;
    act(() => {
      releases.splice(0).forEach((fn) => fn());
    });
    expect(await screen.findByRole('button', { name: /Changes reviewed/i })).toBeTruthy();
    expect(screen.getByRole('button', { name: /Send to 2/i }).hasAttribute('disabled')).toBe(true);
    fireEvent.click(screen.getByRole('button', { name: /Changes reviewed/i }));
    await waitFor(() => expect(screen.getByRole('button', { name: /Send to 2/i }).hasAttribute('disabled')).toBe(false));
    fireEvent.click(screen.getByRole('button', { name: /Send to 2/i }));
    await waitFor(() => expect(sent.filter((s) => s.url.endsWith('/asks/re1/ok')).at(-1)?.body).toEqual({ shown_hash: 'sha-26' }));
    cleanup();
    sent.length = 0;

    // 2) task_changed where refresh returns unchanged preview: shows one failedToast (no duplicate generic toast).
    phase = 'same';
    rejectNext = true;
    const sameTriage = triage();
    renderInbox(<MobileInboxItem item={emailAsk} triage={sameTriage} />);
    const sendSame = await screen.findByRole('button', { name: /Send email/i });
    await waitFor(() => expect(sendSame.hasAttribute('disabled')).toBe(false));
    const notifications = screen.getByRole('region', { name: 'Notifications' });
    expect(notifications.querySelectorAll('.kit-toast[data-type="failed"]')).toHaveLength(0);
    fireEvent.click(sendSame);
    await waitFor(() => expect(sameTriage.release).toHaveBeenCalledWith(emailAsk, true));
    const alert = screen.getByRole('alert');
    expect(alert.textContent?.trim()).not.toBe('');
    const failedToasts = notifications.querySelectorAll('.kit-toast[data-type="failed"]');
    expect(failedToasts).toHaveLength(1);
    expect(failedToasts[0]?.textContent).toContain(alert.textContent?.trim() ?? '');
    expect(failedToasts[0]?.textContent).not.toContain("Couldn't save that answer");
    expect(screen.queryByRole('button', { name: /Changes reviewed/i })).toBeNull();
  });

  it('computes mobile More > Snooze deadline at selection time after long idle', async () => {
    const snoozable = ask('rs1', 't-snz', { snoozable: true, line: 'Approve plan?' });
    getResponder = (url) => {
      if (url.includes('/api/v2/inbox/tidied')) return { at: null, items: [] };
      if (url.includes('/api/v2/inbox')) return makeInbox([snoozable]);
      if (url.includes('/api/v2/tasks/t-snz')) {
        return { task: { id: 't-snz', version: 1, status: 'open', title: 'Plan', to_leave: [{ requirement_id: 'rs1', met: false, may: ['ok', 'no'], line: 'Approve plan?', asked_by: 'bot:ops' }] } };
      }
      return url.includes('/api/v2/oks/') ? jsonResp({}, 404) : {};
    };
    vi.useFakeTimers({ toFake: ['Date'] });
    try {
      vi.setSystemTime(new Date('2026-12-20T12:00:00.000Z'));
      renderInbox(<InboxPage />);
      await screen.findByRole('button', { name: /^Approve$/i });

      fireEvent.click(screen.getByRole('button', { name: 'More' }));
      fireEvent.click(await screen.findByRole('menuitem', { name: 'Snooze' }));
      const fiveMin = await screen.findByRole('menuitem', { name: '5 min' });

      // Simulate long idle before selecting the already-rendered Snooze item.
      vi.setSystemTime(new Date('2026-12-20T12:20:00.000Z'));
      fireEvent.click(fiveMin);

      await waitFor(() => expect(sent.some((s) => s.url.includes('/api/v2/inbox/mark'))).toBe(true));
      expect(sent.find((s) => s.url.includes('/api/v2/inbox/mark'))?.body).toMatchObject({
        item_ref: snoozable.item_ref,
        state: 'snoozed',
        until: '2026-12-20T12:25:00.000Z',
      });
    } finally {
      vi.useRealTimers();
    }
  });

  it('blocks Request changes on stale document approval versions, requires explicit re-review, and keeps feedback recoverable', async () => {
    const docAsk = ask('rd1', 't-doc', { item_version: '1', line: 'Review spec?' });
    let docVer = 1;
    getResponder = (url) => {
      if (url.includes('/api/v2/tasks/t-doc')) {
        return {
          task: {
            id: 't-doc',
            version: docVer + 1,
            visit_id: `visit-${docVer}`,
            status: 'open',
            title: 'Spec',
            documents: [{ file_id: 'doc-1', version: docVer, title: 'Spec', name: 'spec.md' }],
            to_leave: [
              {
                requirement_id: 'rd1',
                kind: 'document',
                line: 'Review spec?',
                met: false,
                may: ['ok', 'no'],
                shows: [`file:doc-1@v${docVer}`],
                approval: { file_id: 'doc-1', document: 'Spec', version: docVer, visit_id: `visit-${docVer}` },
                asked_by: 'bot:ops',
              },
            ],
          },
        };
      }
      return url.includes('/api/v2/oks/') ? jsonResp({}, 404) : {};
    };

    let setCur!: (next: InboxItem) => void;
    const Host = () => {
      const [cur, set] = useState(docAsk);
      setCur = set;
      return <MobileInboxItem item={cur} triage={triage()} />;
    };
    const { client } = renderInbox(<Host />);
    await screen.findByRole('link', { name: /Review v1/i });

    // Type feedback against v1, then update the document to v2 (new page version + visit) on the same item_version.
    const fb = () => screen.getByRole('textbox', { name: /Feedback/i }) as HTMLInputElement;
    fireEvent.change(fb(), { target: { value: 'Clarify section 2' } });
    expect(screen.getByRole('button', { name: /Request changes/i }).hasAttribute('disabled')).toBe(false);

    docVer = 2;
    await act(async () => {
      await client.invalidateQueries({ queryKey: keys.tasks.detail('t-doc') });
      await queryClient.invalidateQueries({ queryKey: keys.tasks.detail('t-doc') });
    });

    // Request changes is blocked (button + Enter), feedback remains in place, and explicit re-review unlocks it.
    await screen.findByRole('button', { name: /Changes reviewed/i });
    expect(fb().value).toBe('Clarify section 2');
    const reqBtn = screen.getByRole('button', { name: /Request changes/i });
    expect(reqBtn.hasAttribute('disabled')).toBe(true);
    fireEvent.click(reqBtn);
    fireEvent.keyDown(fb(), { key: 'Enter' });
    expect(sent.filter((s) => s.url.endsWith('/asks/rd1/answer'))).toHaveLength(0);

    fireEvent.click(screen.getByRole('button', { name: /Changes reviewed/i }));
    await waitFor(() => expect(screen.getByRole('button', { name: /Request changes/i }).hasAttribute('disabled')).toBe(false));
    expect(fb().value).toBe('Clarify section 2');
    fireEvent.click(screen.getByRole('button', { name: /Request changes/i }));
    await waitFor(() => expect(sent.filter((s) => s.url.endsWith('/asks/rd1/answer'))).toHaveLength(1));
    expect(sent.find((s) => s.url.endsWith('/asks/rd1/answer'))?.body).toMatchObject({
      value: 'no',
      note: 'Clarify section 2',
      page_version: 'doc-1@2',
      visit_id: 'visit-2',
    });

    // When item_version also bumps while typing, note never silently targets v3 and stays recoverable via explicit restore.
    fireEvent.change(fb(), { target: { value: 'Hold on v2' } });
    docVer = 3;
    act(() => setCur({ ...docAsk, item_version: '2' }));
    await act(async () => {
      await client.invalidateQueries({ queryKey: keys.tasks.detail('t-doc') });
      await queryClient.invalidateQueries({ queryKey: keys.tasks.detail('t-doc') });
    });
    await screen.findByRole('link', { name: /Review v3/i });
    expect(fb().value).toBe('');
    fireEvent.click(await screen.findByRole('button', { name: /Restore draft/i }));
    expect(fb().value).toBe('Hold on v2');
    expect(screen.getByRole('button', { name: /Request changes/i }).hasAttribute('disabled')).toBe(true);
    fireEvent.click(screen.getByRole('button', { name: /Changes reviewed/i }));
    await waitFor(() => expect(screen.getByRole('button', { name: /Request changes/i }).hasAttribute('disabled')).toBe(false));
    fireEvent.click(screen.getByRole('button', { name: /Request changes/i }));
    await waitFor(() => expect(sent.filter((s) => s.url.endsWith('/asks/rd1/answer'))).toHaveLength(2));
    expect(sent.filter((s) => s.url.endsWith('/asks/rd1/answer')).at(-1)?.body).toMatchObject({
      value: 'no',
      note: 'Hold on v2',
      page_version: 'doc-1@3',
      visit_id: 'visit-3',
    });
  });

  it('drops a displayed rewrite immediately when removed on same version, stays non-jumpy on arrivals, and avoids mismatching drafts', async () => {
    const withRewrite = ask('rr1', 'tr1', {
      item_version: '1',
      line: 'Original ask text?',
      rewrite: { ask: 'Rewritten ask?', context: 'Short summary' },
    });
    getResponder = (url) => {
      if (url.includes('/api/v2/tasks/tr1')) {
        return { task: { id: 'tr1', version: 1, status: 'open', title: 'R', to_leave: [{ requirement_id: 'rr1', met: false, may: ['ok', 'no'], line: 'Original ask text?', asked_by: 'bot:ops' }] } };
      }
      return url.includes('/api/v2/oks/') ? jsonResp({}, 404) : {};
    };
    let setCur!: (next: InboxItem) => void;
    const Host = () => {
      const [cur, set] = useState(withRewrite);
      setCur = set;
      return <MobileInboxItem item={cur} triage={triage()} />;
    };
    renderInbox(<Host />);
    expect(await screen.findByRole('heading', { name: 'Rewritten ask?' })).toBeTruthy();
    expect(screen.getByText('Short summary')).toBeTruthy();
    await waitFor(() => expect(screen.getByRole('button', { name: /^Approve$/i }).hasAttribute('disabled')).toBe(false));

    const fb = () => screen.getByRole('textbox', { name: /Feedback/i }) as HTMLInputElement;
    fireEvent.change(fb(), { target: { value: 'Draft for rewritten copy' } });

    // Refreshed item on same version with rewrite gone drops the rewrite immediately and does not mismatch the draft.
    act(() => setCur({ ...withRewrite, rewrite: undefined }));
    expect(screen.getByRole('heading', { name: 'Original ask text?' })).toBeTruthy();
    expect(screen.queryByText('Short summary')).toBeNull();
    expect(fb().value).toBe('');
    expect(screen.getByRole('button', { name: /Changes reviewed/i })).toBeTruthy();

    // Subsequent late-arriving rewrite on the same version remains non-jumpy.
    act(() => setCur({ ...withRewrite, rewrite: { ask: 'Late replacement?' } }));
    expect(screen.getByRole('heading', { name: 'Original ask text?' })).toBeTruthy();
  });

  it('shows a late thread summary above the thread, which stays mounted', async () => {
    const thread: InboxItem = {
      ...ask('late', 't-late'), item_ref: 'thread:m1', lane: 'threads', kind: 'thread', needs_id: undefined, requirement_id: undefined,
      task_id: undefined, thread_id: 'm1', message_id: 'x1', title: 'Lease', sender: 'human:ben',
    };
    let setCur!: (next: InboxItem) => void;
    const Host = () => {
      const [cur, set] = useState(thread);
      setCur = set;
      return <MobileInboxItem item={cur} triage={triage()} />;
    };
    renderInbox(<Host />);
    const chat = await screen.findByTestId('chat');
    act(() => setCur({ ...thread, rewrite: { ask: 'Renew the lease until June?', context: 'It ends in May.' } }));
    expect(screen.getByRole('heading', { name: 'Lease' })).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Show summary' }));
    expect(screen.getByRole('heading', { name: 'Renew the lease until June?' })).toBeTruthy();
    expect(screen.getByText('It ends in May.')).toBeTruthy();
    expect(screen.getByTestId('chat')).toBe(chat);
  });

  it('draws an update’s summary as a plain statement, adding no question or control, on the phone card alone', async () => {
    const summary = { ask: 'The March invoices were paid.', context: 'Nothing is needed from you.' };
    const update: InboxItem = {
      ...ask('fyi', 't-fyi'), item_ref: 'task:t-fyi', kind: 'task', needs_id: undefined, requirement_id: undefined,
      title: 'Invoices', line: 'All March invoices went out and cleared.', rewrite: summary,
    };
    getResponder = (url) => (url.includes('/api/v2/tasks/t-fyi') ? { task: { id: 't-fyi', version: 1, status: 'open', title: 'Invoices', to_leave: [] } } : {});
    const controls = () => screen.getAllByRole('button').map((b) => b.textContent);
    renderInbox(<MobileInboxItem item={{ ...update, rewrite: undefined }} triage={triage()} />);
    expect(await screen.findByRole('heading', { name: 'Invoices' })).toBeTruthy();
    const before = controls();
    cleanup();

    renderInbox(<MobileInboxItem item={update} triage={triage()} />);
    expect(await screen.findByRole('heading', { name: summary.ask })).toBeTruthy();
    expect(screen.getByText(summary.context)).toBeTruthy();
    expect(controls()).toEqual(before);
    expect(screen.queryByRole('button', { name: /Approve|Answer|Request changes/ })).toBeNull();
    cleanup();

    // The wide card keeps the original.
    renderInbox(<InboxCard item={update} triage={triage()} />, { cards: false });
    expect(await screen.findByRole('heading', { name: 'Invoices' })).toBeTruthy();
    expect(screen.queryByText(summary.ask)).toBeNull();
  });

  it('gates feedback composing until identity loads and never copies drafts across accounts', async () => {
    const plain = ask('rm1', 'tm1', { item_version: '1', line: 'Approve launch?' });
    let resolveMe!: (resp: Response) => void;
    getResponder = (url) => {
      if (url.includes('/api/v2/me')) {
        return new Promise<Response>((resolve) => {
          resolveMe = resolve;
        });
      }
      if (url.includes('/api/v2/tasks/tm1')) {
        return { task: { id: 'tm1', version: 1, status: 'open', title: 'Launch', to_leave: [{ requirement_id: 'rm1', met: false, may: ['ok', 'no'], line: 'Approve launch?', asked_by: 'bot:ops' }] } };
      }
      return url.includes('/api/v2/oks/') ? jsonResp({}, 404) : {};
    };

    const { client } = renderInbox(<MobileInboxItem item={plain} triage={triage()} />, { me: null });
    const fb = (await screen.findByRole('textbox', { name: /Feedback/i })) as HTMLInputElement;
    expect(fb.hasAttribute('disabled')).toBe(true);

    // Identity resolves as Dana -> composer unlocks.
    act(() => {
      resolveMe(jsonResp({ actor: 'human:dana', email: 'dana@acme.example', role: 'person' }));
    });
    await waitFor(() => expect(fb.hasAttribute('disabled')).toBe(false));
    fireEvent.change(fb, { target: { value: 'Dana private note' } });
    expect(fb.value).toBe('Dana private note');

    // Switching identity to Ben never copies Dana's draft across accounts.
    act(() => {
      client.setQueryData(keys.me(), { id: 'human:ben', name: 'Ben Patel' });
    });
    await waitFor(() => expect(fb.value).toBe(''));

    // Switching back to Dana retains Dana's own scoped draft.
    act(() => {
      client.setQueryData(keys.me(), { id: 'human:dana', name: 'Dana Ruiz' });
    });
    await waitFor(() => expect(fb.value).toBe('Dana private note'));
  });

  it('shows mobile thread Snooze + Mark read shortcuts, remounts on version/card switch, handles undo/passed/self, and scopes to Main source threads', async () => {
    const side = { thread_id: 'side-t1', members: ['human:dana', 'human:ben'], unread: 0, last_line: 'Side note', passed: false };
    const thread1: InboxItem = {
      created_at: '2026-12-05T10:00:00.000000Z', item_version: '1', pinned: false, score: 0.9, section: 'main',
      item_ref: 'thread:th-1', lane: 'threads', kind: 'thread', thread_id: 'th-1', title: 'Launch checklist',
      line: 'Can you confirm timing?', sender: 'human:ben', mention: true, side,
    };
    const thread2: InboxItem = {
      created_at: '2026-12-05T10:05:00.000000Z', item_version: '1', pinned: false, score: 0.7, section: 'main',
      item_ref: 'thread:th-2', lane: 'threads', kind: 'thread', thread_id: 'th-2', title: 'Self DM',
      line: 'My latest message', sender: 'human:dana', mention: true,
      passed_from: { owner: 'human:ben', owner_name: 'Ben Patel', waiting: true },
    };
    const mailItem: InboxItem = {
      created_at: '2026-12-05T10:10:00.000000Z', item_version: '1', pinned: false, score: 0.6, section: 'main',
      item_ref: 'mail:b1:m1', lane: 'mail', kind: 'mail', mailbox: 'dana@acme.example', mail_thread_id: 'm1',
      title: 'Vendor quote', line: '', sender: 'Vendor <v@acme.example>',
    };

    let currentItems: InboxItem[] = [thread1, thread2, mailItem];
    getResponder = (url) => {
      if (url.includes('/api/v2/inbox/tidied')) return { at: null, items: [] };
      if (url.includes('/api/v2/inbox')) return makeInbox(currentItems);
      if (url.includes('/api/v2/mail/')) return { messages: [] };
      return {};
    };
    queryClient.setQueryData(timelineKey('th-1'), { pages: [{ messages: [{ id: 'm1', seq: 4, conversation_id: 'th-1' }] }], pageParams: [null] });

    const { client, container } = renderInbox(<InboxPage />);
    const bar = await screen.findByRole('group', { name: 'Thread actions' });
    expect(within(bar).getAllByRole('button').map((b) => b.textContent)).toEqual(['Snooze', 'Mark read']);
    expect(container.querySelector('.ibx-main')?.contains(bar)).toBe(false);
    expect(bar.nextElementSibling?.classList.contains('ibx-foot')).toBe(true);

    // Team segment hides shortcuts; Thread restores them.
    fireEvent.click(screen.getByRole('button', { name: /^Team/i }));
    await waitFor(() => expect(screen.queryByRole('group', { name: 'Thread actions' })).toBeNull());
    fireEvent.click(screen.getByRole('button', { name: /^Thread$/i }));
    await screen.findByRole('group', { name: 'Thread actions' });

    // Same ref with newer version remounts the whole bar, closing open Snooze and replacing Mark read.
    const markBefore = screen.getByRole('button', { name: 'Mark read' });
    fireEvent.click(screen.getByRole('button', { name: 'Snooze' }));
    await screen.findByRole('menuitem', { name: '5 min' });
    currentItems = [{ ...thread1, item_version: '2' }, thread2, mailItem];
    await act(() => client.invalidateQueries({ queryKey: ['inbox'] }));
    await waitFor(() => expect(screen.queryByRole('menuitem', { name: '5 min' })).toBeNull());
    expect(screen.getByRole('button', { name: 'Mark read' })).not.toBe(markBefore);

    // Card switch while Snooze is open closes it; self-sender card shows "You" header, "Reply in chat", and non-primary Mark read when passed.
    fireEvent.click(screen.getByRole('button', { name: 'Snooze' }));
    await screen.findByRole('menuitem', { name: '5 min' });
    currentItems = [thread2, mailItem];
    await act(() => client.invalidateQueries({ queryKey: ['inbox'] }));
    await waitFor(() => expect(screen.queryByRole('menuitem', { name: '5 min' })).toBeNull());
    expect(container.querySelector('.ibx-mob-name')?.textContent).toBe('You');
    expect(screen.getByRole('textbox', { name: 'Reply in chat' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Mark read' }).className).not.toContain('btn-fill');

    // Snooze writes mark and advances to Mail where shortcuts disappear.
    fireEvent.click(screen.getByRole('button', { name: 'Snooze' }));
    fireEvent.click(await screen.findByRole('menuitem', { name: '5 min' }));
    await waitFor(() =>
      expect(sent.find((s) => s.url.includes('/api/v2/inbox/marks'))?.body).toMatchObject({ item_ref: 'thread:th-2', state: 'snoozed', expected_version: '1' }),
    );
    await waitFor(() => expect(screen.getByRole('heading', { name: 'Vendor quote' })).toBeTruthy());
    expect(screen.queryByRole('group', { name: 'Thread actions' })).toBeNull();
    cleanup();
    sent.length = 0;

    // Mark read uses undo window; Undo cancels, expiry writes done + read_marks.
    currentItems = [thread1, thread2];
    renderInbox(<InboxPage />);
    await screen.findByRole('group', { name: 'Thread actions' });
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    try {
      fireEvent.click(screen.getByRole('button', { name: 'Mark read' }));
      fireEvent.click(screen.getByRole('button', { name: 'Undo' }));
      await act(() => vi.advanceTimersByTimeAsync(UNDO_MS + 100));
      expect(sent).toHaveLength(0);

      fireEvent.click(screen.getByRole('button', { name: 'Mark read' }));
      await act(() => vi.advanceTimersByTimeAsync(UNDO_MS + 100));
      expect(sent.find((s) => s.url.includes('/api/v2/inbox/marks'))?.body).toMatchObject({
        item_ref: 'thread:th-1', state: 'done', expected_version: '1', read_marks: [{ thread_id: 'th-1', seq: 4 }],
      });
    } finally {
      vi.useRealTimers();
    }
    cleanup();

    // Absent on desktop and Snoozed.
    currentItems = [thread1];
    renderInbox(<InboxPage />, { cards: false });
    await screen.findByRole('toolbar', { name: 'Triage' });
    expect(screen.queryByRole('group', { name: 'Thread actions' })).toBeNull();
    cleanup();

    renderInbox(<InboxPage section="snoozed" />);
    await screen.findByRole('toolbar', { name: 'Triage' });
    expect(screen.queryByRole('group', { name: 'Thread actions' })).toBeNull();
  });

  it('an empty Snoozed has no reply bar, so nothing covers the way to message; one with a card keeps it', async () => {
    let items: InboxItem[] = [];
    getResponder = (url) => (url.includes('/api/v2/inbox/tidied') ? { at: null, items: [] } : url.includes('/api/v2/inbox') ? makeInbox(items) : {});
    const { container } = renderInbox(<InboxPage section="snoozed" />);
    await waitFor(() => expect(screen.getByRole('status').textContent).toContain('Snoozed'));
    await waitFor(() => expect(container.querySelector('.ibx-foot')).toBeNull());
    cleanup();

    items = [ask('r1', 't1')];
    const full = renderInbox(<InboxPage section="snoozed" />);
    await waitFor(() => expect(full.container.querySelector('.ibx-foot')).toBeTruthy());
  });
});
