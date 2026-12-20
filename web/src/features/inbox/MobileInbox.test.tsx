import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { useState, type ReactNode } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { EmailSendDetail, NeedsYouItem } from '@/api/schema';
import { keys, queryClient } from '@/data';
import { CardsContext } from '@/kit/Popover';
import { Toasts } from '@/kit/Toast';
import { Commits } from './commits';
import { InboxPage } from './InboxPage';
import { MobileInboxItem } from './MobileInboxItem';
import { clearFeedbackMemoryDrafts } from './mobileRewrite';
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
let postResponder: (url: string, body: unknown) => Response | null = () => null;
const jsonResp = (data: unknown, status = 200) => new Response(JSON.stringify(data), { status, headers: { 'Content-Type': 'application/json' } });

const base = { created_at: '2026-12-05T10:00:00.000000Z', item_version: 'v1', pinned: false, score: 0.8, section: 'main' as const, line: '' };
const ACTORS = [
  { id: 'human:dana', kind: 'person' as const, name: 'Dana Ruiz', hue: 210 },
  { id: 'bot:ops', kind: 'agent' as const, name: 'Ops Lead', hue: 140 },
  { id: 'human:ben', kind: 'person' as const, name: 'Ben Patel', hue: 30 },
];
const makeInbox = (items: InboxItem[]): Inbox => ({
  items, next_cursor: null, reset: false, section: 'main', lane: 'all', mail_status: 'ok', partial_coverage: false,
  ranked_by: 'rules', scoring: false, quick: false, rules: '', previous_rules: null, can_revert: false,
  counts: { main: items.length, hidden: 0, snoozed: 0, passed: 0, capped: false, lanes: { tasks: items.length, threads: 0, mail: 0 } },
});
const makeEmailDetail = (to: string[], bcc: string[], more: Partial<EmailSendDetail> = {}): EmailSendDetail => ({
  to, cc: [], bcc, body: 'Full uncut body.\n\nFinal line.', bodies: [], not_before: null, preview_complete: true, shown_hash: 'sha-email-25',
  send: { id: 'send-25', subject: 'Q4 Update', recipients: [...to, ...bcc], state: 'waiting_approval', attachments: [] } as unknown as EmailSendDetail['send'],
  ...more,
});

function renderInbox(ui: ReactNode, opts: { cards?: boolean; requests?: NeedsYouItem[] } = {}) {
  const cards = opts.cards ?? true;
  if (cards) document.documentElement.dataset.layout = 'cards';
  else delete document.documentElement.dataset.layout;
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  const byId = Object.fromEntries(ACTORS.map((a) => [a.id, a]));
  for (const c of [client, queryClient]) {
    c.setQueryData(keys.me(), { id: 'human:dana', name: 'Dana Ruiz' });
    c.setQueryData(keys.directory(), { actors: ACTORS, byId });
  }
  client.setQueryData(['flow'], { items: [], requests: opts.requests ?? [], order: [], waits: {} });
  const router = createRouter({
    routeTree: createRootRoute({ component: () => <CardsContext value={cards}><Toasts />{ui}</CardsContext> }),
    history: createMemoryHistory({ initialEntries: ['/inbox'] }),
  });
  return render(<QueryClientProvider client={client}><RouterProvider router={router} /></QueryClientProvider>);
}
const makeTriage = (): Triage => ({ commits: new Commits(), hold: () => undefined, release: vi.fn() });

beforeEach(() => {
  sent.length = 0;
  getResponder = () => ({});
  postResponder = () => null;
  clearFeedbackMemoryDrafts();
  localStorage.clear();
  queryClient.clear();
  vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
    const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
    if (((init?.method ?? (input instanceof Request ? input.method : 'GET'))).toUpperCase() === 'GET') {
      const res = getResponder(url);
      return res instanceof Response ? res : jsonResp(res);
    }
    const body = init?.body ? JSON.parse(String(init.body)) : null;
    sent.push({ url, body });
    return postResponder(url, body) ?? jsonResp({ task: { id: 't1', version: 4 }, moved: true, version: 4 });
  });
});

afterEach(() => {
  cleanup();
  delete document.documentElement.dataset.layout;
  vi.restoreAllMocks();
  clearFeedbackMemoryDrafts();
  localStorage.clear();
  queryClient.clear();
});

describe('mobile Inbox high-risk contracts', () => {
  it('enforces version-bound 25-recipient preview and ensures feedback can only request changes (never approve)', async () => {
    const bcc24 = Array.from({ length: 24 }, (_, i) => `member${i + 1}@acme.example`);
    const emailAsk: InboxItem = {
      ...base, item_ref: 'ask:v1:re1', item_version: '10', lane: 'tasks', kind: 'ask', needs_id: 'v1:re1',
      task_id: 't-email', requirement_id: 're1', title: 'Send: Q4 Update', line: 'Send this email?', sender: 'bot:ops',
      rewrite: { ask: 'REWRITTEN SHOULD NOT SHOW', context: 'FAKE' },
    };
    let ready = false;
    getResponder = (url) => {
      if (url.includes('/api/v2/tasks/t-email')) {
        return { task: { id: 't-email', version: 2, status: 'open', title: emailAsk.title, to_leave: [{ requirement_id: 're1', kind: 'ok', line: 'Send this email?', met: false, may: ['ok', 'no'], shows: ['email:send-25'], asked_by: 'bot:ops' }] } };
      }
      if (url.includes('/api/v2/oks/re1')) return { requirement_id: 're1', subject: 'email_send:send-25', shown_hash: ready ? 'sha-email-25' : null, standing: 'waiting', task_id: 't-email' };
      if (url.includes('/api/v2/email/sends/send-25')) {
        return ready ? makeEmailDetail(['Lead <lead@acme.example>'], bcc24) : makeEmailDetail([], [], { preview_complete: false, shown_hash: null });
      }
      return {};
    };

    // Incomplete/unhashed preview never guesses recipient count and keeps Send disabled.
    const first = renderInbox(<MobileInboxItem item={emailAsk} triage={makeTriage()} />);
    expect((await screen.findByRole('button', { name: /Send email/i })).hasAttribute('disabled')).toBe(true);
    expect(screen.queryByRole('heading', { name: /25/ })).toBeNull();
    first.unmount();

    // Complete preview binds 25 recipients (1 To + 24 Bcc), ignores rewrites, and enables Send to 25.
    ready = true;
    renderInbox(<MobileInboxItem item={emailAsk} triage={makeTriage()} />);
    expect(await screen.findByRole('heading', { name: /25 recipients/i })).toBeTruthy();
    expect(screen.queryByText('REWRITTEN SHOULD NOT SHOW')).toBeNull();
    expect(screen.getByText(/lead@acme\.example/)).toBeTruthy();
    const bccToggle = screen.queryByRole('button', { name: /Bcc.*24/i });
    if (bccToggle) fireEvent.click(bccToggle);
    expect(screen.getByText(/member24@acme\.example/)).toBeTruthy();
    expect(screen.getByRole('region', { name: /Email body/i }).textContent).toContain('Final line.');
    const sendBtn = await screen.findByRole('button', { name: /Send to 25/i });
    await waitFor(() => expect(sendBtn.hasAttribute('disabled')).toBe(false));

    // Typing feedback removes Send (even after blur); Discard restores it; Request changes sends value:'no' and never calls /ok.
    const feedback = screen.getByRole('textbox', { name: /Feedback/i }) as HTMLInputElement;
    fireEvent.change(feedback, { target: { value: 'Remove member24' } });
    fireEvent.blur(feedback);
    expect(screen.queryByRole('button', { name: /Send to 25/i })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: /Discard/i }));
    expect(await screen.findByRole('button', { name: /Send to 25/i })).toBeTruthy();

    fireEvent.change(feedback, { target: { value: 'Remove member24' } });
    fireEvent.click(screen.getByRole('button', { name: /Request changes/i }));
    await waitFor(() => expect(sent.some((s) => s.url.endsWith('/asks/re1/answer'))).toBe(true));
    expect(sent.some((s) => s.url.endsWith('/asks/re1/ok'))).toBe(false);
    expect(sent.find((s) => s.url.endsWith('/asks/re1/answer'))?.body).toMatchObject({ value: 'no', note: 'Remove member24' });
  });

  it('latches rewrites and scopes feedback drafts strictly by (item_ref, item_version)', async () => {
    const a1: InboxItem = { ...base, item_ref: 'ask:v1:ra', item_version: '1', lane: 'tasks', kind: 'ask', task_id: 'ta', requirement_id: 'ra', title: 'Original A', line: 'Original ask A?', sender: 'bot:ops' };
    const b1: InboxItem = { ...base, item_ref: 'ask:v1:rb', item_version: '1', lane: 'tasks', kind: 'ask', task_id: 'tb', requirement_id: 'rb', title: 'Original B', line: 'Original ask B?', sender: 'human:ben' };
    getResponder = (url) => {
      if (url.includes('/api/v2/tasks/ta')) return { task: { id: 'ta', version: 1, status: 'open', title: 'A', to_leave: [{ requirement_id: 'ra', met: false, may: ['ok', 'no'], line: 'Original ask A?', asked_by: 'bot:ops' }] } };
      if (url.includes('/api/v2/tasks/tb')) return { task: { id: 'tb', version: 1, status: 'open', title: 'B', to_leave: [{ requirement_id: 'rb', met: false, may: ['ok', 'no'], line: 'Original ask B?', asked_by: 'human:ben' }] } };
      return url.includes('/api/v2/oks/') ? jsonResp({}, 404) : {};
    };
    let setCur!: (next: InboxItem) => void;
    const Host = () => {
      const [cur, setState] = useState(a1);
      setCur = setState;
      return <MobileInboxItem item={cur} triage={makeTriage()} />;
    };
    renderInbox(<Host />);
    expect(await screen.findByRole('heading', { name: 'Original ask A?' })).toBeTruthy();

    const fb = () => screen.getByRole('textbox', { name: /Feedback/i }) as HTMLInputElement;
    fireEvent.change(fb(), { target: { value: 'Draft A1' } });
    // Late rewrite on same (item_ref, item_version) must not swap in or clear draft.
    act(() => setCur({ ...a1, rewrite: { ask: 'Late rewrite A?' } }));
    expect(screen.getByRole('heading', { name: 'Original ask A?' })).toBeTruthy();
    expect(fb().value).toBe('Draft A1');

    // Switching items isolates drafts; switching back restores A1; version bump resets rewrite latch & draft.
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
    const keyItem: InboxItem = { ...base, item_ref: 'key:req-key', lane: 'tasks', kind: 'key', needs_id: 'req-key', title: 'Replace Stripe key', sender: 'bot:ops' };
    getResponder = (url) => (url.includes('/api/v2/inbox/tidied') ? { at: null, items: [] } : url.includes('/api/v2/inbox') ? makeInbox([keyItem]) : {});
    postResponder = () => jsonResp({ ok: true, state: 'granted', level: 'read' });

    const keyView = renderInbox(<InboxPage />, { requests: [keyReq] });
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
    keyView.unmount();

    const accReq = { id: 'req-acc', kind: 'access', line: 'GitHub', from_id: 'bot:ops', access: { id: 'acc-1', subject: 'bot:ops', subject_name: 'Ops Lead', resource_name: 'GitHub', level: 'read_write', why: 'PRs' } } as NeedsYouItem;
    const accItem: InboxItem = { ...base, item_ref: 'access:req-acc', lane: 'tasks', kind: 'access', needs_id: 'req-acc', title: 'GitHub', sender: 'bot:ops' };
    const accView = renderInbox(<MobileInboxItem item={accItem} triage={makeTriage()} />, { requests: [accReq] });
    expect(await screen.findByRole('button', { name: /^Grant(?: read and write)?$/i })).toBeTruthy();
    expect(screen.queryByRole('textbox')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: /^(?:Grant )?read only$/i }));
    await waitFor(() => expect(sent.find((s) => s.url.includes('/access-requests/acc-1/grant'))?.body).toMatchObject({ level: 'read' }));
    accView.unmount();

    const deskAsk: InboxItem = { ...base, item_ref: 'ask:v1:r-desk', lane: 'tasks', kind: 'ask', needs_id: 'v1:r-desk', task_id: 't-desk', requirement_id: 'r-desk', title: 'Budget', line: 'Approve budget?', sender: 'bot:ops' };
    getResponder = (url) => {
      if (url.includes('/api/v2/inbox/tidied')) return { at: null, items: [] };
      if (url.includes('/api/v2/inbox')) return makeInbox([deskAsk]);
      if (url.includes('/api/v2/tasks/t-desk')) return { task: { id: 't-desk', version: 1, status: 'open', title: 'Budget', to_leave: [{ requirement_id: 'r-desk', met: false, may: ['ok', 'no'], line: 'Approve budget?' }] } };
      return {};
    };
    renderInbox(<InboxPage />, { cards: false });
    expect(await screen.findByRole('button', { name: 'Push back' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Inbox filters' })).toBeTruthy();
  });
});
