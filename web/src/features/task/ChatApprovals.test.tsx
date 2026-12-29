import { QueryClientProvider } from '@tanstack/react-query';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import { plainTaskUrl } from '@/test/taskReads';
import { ChatApprovals } from './ChatApprovals';
import type { TaskData } from './queries';

/* Pinned, dismissible approval dock above an agent chat's composer:
   - Never fetches /api/v2/email/sends/ until the user explicitly clicks Review & send.
   - Expanding fetches the frozen preview + OK hash and lets the user send or cancel in place.
   - Dismissing (×) hides without canceling, shows a compact re-open pill, and auto-reopens on any new approval ID. */

type Reply = { status?: number; body: unknown };
type Sent = { url: string; method: string; body: unknown; idempotencyKey: string | null };

const read: string[] = [];
const sent: Sent[] = [];

const emailAsk = (task: string, by: string, send: string, title = 'Send: Re: Notice of claim → Dana Price <dana.price@acme.example>', rid = 'r1', about?: string) => ({
  kind: 'ask',
  id: `${task}:${rid}`,
  task_id: task,
  line: 'Send this email?',
  ...(about && { about }),
  since: '2026-11-19T09:00:00Z',
  task: { id: task, number: 40, title, pipeline_id: 'legal', stage_id: 'review', owner_id: by },
  ask: { requirement_id: rid, kind: 'ok', line: 'Send this email?', met: false, asked_by: by, shows: [`email:${send}`], may: ['ok', 'no'] },
});

const pageAsk = (task: string, by: string, title = 'Release report', rid = 'r2') => ({
  kind: 'ask',
  id: `${task}:${rid}`,
  task_id: task,
  line: 'Approve before launch',
  since: '2026-11-19T10:00:00Z',
  task: { id: task, number: 41, title, pipeline_id: 'ops', stage_id: 'review', owner_id: by },
  ask: { requirement_id: rid, kind: 'page', line: 'Approve before launch', met: false, asked_by: by, shows: ['page:doc-1@2'], may: ['ok', 'no'] },
});

const emailTask = (id: string, title = 'Send: Re: Notice of claim → Dana Price <dana.price@acme.example>', send = 's1', rid = 'r1') =>
  ({
    id,
    number: 40,
    title,
    status: 'open',
    version: 3,
    pipeline_id: 'legal',
    owner_id: 'bot:lo',
    children: [],
    relations: {},
    to_leave: [{ requirement_id: rid, kind: 'ok', line: 'Send this email?', met: false, may: ['ok', 'no'], shows: [`email:${send}`], asked_by: 'bot:lo' }],
    email_send: { id: send, state: 'waiting_approval' },
  }) as unknown as TaskData;

const pageTask = (id: string, title = 'Release report', rid = 'r2') =>
  ({
    id,
    number: 41,
    title,
    status: 'open',
    version: 2,
    pipeline_id: 'ops',
    owner_id: 'bot:lo',
    children: [],
    relations: {},
    documents: [{ file_id: 'doc-1', name: 'release-report.md', title: 'Release report', kind: 'page', version: 2 }],
    to_leave: [{ requirement_id: rid, kind: 'page', line: 'Approve before launch', met: false, may: ['ok', 'no'], shows: ['page:doc-1@2'], asked_by: 'bot:lo' }],
  }) as unknown as TaskData;

let needs: unknown[] = [];
let overrideReply: ((url: string, method: string) => Reply | null) | null = null;

const mailPreview = {
  send: {
    id: 's1',
    subject: 'Re: Notice of claim',
    mailbox: 'legal@acme.example',
    task_id: 't1',
    state: 'waiting_approval',
    recipients: ['Dana Price <dana.price@acme.example>', 'ops@acme.example'],
    attachments: [{ part: 1, name: 'response-letter.pdf', size: 4096, type: 'application/pdf' }],
  },
  to: ['Dana Price <dana.price@acme.example>'],
  cc: ['ops@acme.example'],
  bcc: [],
  body: 'Hi Dana,\n\nAttached is our formal response.',
  bodies: [],
  preview_complete: true,
  shown_hash: 'h-mail-s1',
};

function answer(url: string, method: string): Reply {
  const custom = overrideReply?.(url, method);
  if (custom) return custom;
  if (url.includes('/needs-you')) return { body: { actor: 'human:me', items: needs } };
  if (url.endsWith('/api/v2/tasks/t1') && method === 'GET') return { body: { task: emailTask('t1') } };
  if (url.endsWith('/api/v2/tasks/t2') && method === 'GET') return { body: { task: pageTask('t2') } };
  if (url.endsWith('/api/v2/oks/r1') && method === 'GET') {
    return { body: { requirement_id: 'r1', subject: 'email_send:s1', content: {}, shown_hash: 'h-grant-r1', standing: 'waiting', task_id: 't1' } };
  }
  if (url.endsWith('/api/v2/email/sends/s1') && method === 'GET') return { body: mailPreview };
  if (url.endsWith('/api/v2/tasks/t1/asks/r1/ok') && method === 'POST') {
    needs = needs.filter((n) => (n as { id?: string }).id !== 't1:r1');
    return { body: { answer_id: 'ans-1', task: { ...emailTask('t1'), to_leave: [{ ...emailTask('t1').to_leave![0], met: true, may: [], answer: { id: 'ans-1', value: 'ok' } }] } } };
  }
  if (url.endsWith('/api/v2/email/sends/s1/cancel') && method === 'POST') {
    needs = needs.filter((n) => (n as { id?: string }).id !== 't1:r1');
    return { body: { send: { ...mailPreview.send, state: 'canceled' } } };
  }
  return { status: 404, body: {} };
}

beforeAll(() => {
  queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false } });
});

beforeEach(() => {
  sessionStorage.clear();
  read.length = 0;
  sent.length = 0;
  overrideReply = null;
  needs = [emailAsk('t1', 'bot:lo', 's1')];
  queryClient.clear();
  queryClient.setQueryData(['me'], { id: 'human:me', email: '', role: 'owner', slug: null });
  const actors = [{ id: 'bot:lo', kind: 'agent', name: 'Legal Owner', slug: 'legal-owner' }];
  queryClient.setQueryData(['directory'], { actors, byId: { 'bot:lo': actors[0], 'bot:legal-owner': actors[0] } });
  vi.stubGlobal('fetch', async (sentUrl: string, init?: RequestInit) => {
    const url = plainTaskUrl(String(sentUrl));
    const method = init?.method ?? 'GET';
    if (method === 'GET') {
      read.push(url);
    } else {
      sent.push({
        url,
        method,
        body: init?.body ? JSON.parse(String(init.body)) : undefined,
        idempotencyKey: new Headers(init?.headers).get('Idempotency-Key'),
      });
    }
    const r = answer(url, method);
    return new Response(JSON.stringify(r.body), { status: r.status ?? 200, headers: { 'Content-Type': 'application/json' } });
  });
});

afterEach(() => {
  vi.unstubAllGlobals();
});

const show = (agent = 'bot:lo', chat = 'agent:lo') =>
  render(
    <QueryClientProvider client={queryClient}>
      <ChatApprovals agent={agent} chat={chat} />
    </QueryClientProvider>,
  );

describe('ChatApprovals', () => {
  it('pins waiting email approval collapsed without ever fetching /email/sends/ until Review & send is clicked', async () => {
    show();
    const dock = await screen.findByRole('region', { name: 'Waiting approval' });
    expect(within(dock).getByText('Send email to Dana Price')).toBeTruthy();
    expect(within(dock).getByText('Notice of claim')).toBeTruthy();
    expect(within(dock).getByRole('button', { name: 'Review & send' })).toBeTruthy();
    expect(within(dock).getByRole('button', { name: 'Hide waiting approvals' })).toBeTruthy();
    // Strict server-side seen-before-OK invariant: preview is NEVER fetched before explicit click.
    expect(read.filter((u) => u.includes('/email/sends/'))).toEqual([]);
    expect(read.filter((u) => u.includes('/oks/'))).toEqual([]);
  });

  it('fetches preview on Review & send, displays envelope + body, and sends OK with shown_hash', async () => {
    show();
    fireEvent.click(await screen.findByRole('button', { name: 'Review & send' }));

    const preview = await screen.findByRole('region', { name: 'Email approval preview' });
    expect(await within(preview).findByText('legal@acme.example')).toBeTruthy();
    expect(within(preview).getByText('Dana Price <dana.price@acme.example>')).toBeTruthy();
    expect(within(preview).getByText('ops@acme.example')).toBeTruthy();
    expect(within(preview).getByText('Re: Notice of claim')).toBeTruthy();
    expect(within(preview).getByText('response-letter.pdf')).toBeTruthy();
    expect(within(preview).getByRole('region', { name: 'Email body' }).textContent).toContain('Attached is our formal response.');
    expect(read.some((u) => u.includes('/api/v2/email/sends/s1'))).toBe(true);

    const okBtn = within(preview).getByRole('button', { name: /OK.*Send email/ });
    await waitFor(() => expect((okBtn as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(okBtn);

    await waitFor(() => expect(sent.some((s) => s.url === '/api/v2/tasks/t1/asks/r1/ok')).toBe(true));
    expect(sent.find((s) => s.url === '/api/v2/tasks/t1/asks/r1/ok')?.body).toEqual({ shown_hash: 'h-mail-s1' });
    expect(await screen.findByText('Queued to send')).toBeTruthy();
  });

  it('cancels the queued email send when Cancel send is clicked', async () => {
    show();
    fireEvent.click(await screen.findByRole('button', { name: 'Review & send' }));
    const preview = await screen.findByRole('region', { name: 'Email approval preview' });
    await within(preview).findByText('legal@acme.example');

    fireEvent.click(within(preview).getByRole('button', { name: 'Cancel send' }));

    await waitFor(() => expect(sent.some((s) => s.url === '/api/v2/email/sends/s1/cancel')).toBe(true));
    expect(sent.find((s) => s.url === '/api/v2/email/sends/s1/cancel')?.idempotencyKey).toBeTruthy();
    expect(await screen.findByText('Send canceled')).toBeTruthy();
  });

  it('surfaces inline error after optimistic rollback when OK fails', async () => {
    overrideReply = (url, method) =>
      url.endsWith('/api/v2/tasks/t1/asks/r1/ok') && method === 'POST'
        ? { status: 409, body: { error: { code: 'send_blocked', detail: 'Sending is paused for this mailbox.' } } }
        : null;
    show();
    fireEvent.click(await screen.findByRole('button', { name: 'Review & send' }));
    const preview = await screen.findByRole('region', { name: 'Email approval preview' });
    const okBtn = within(preview).getByRole('button', { name: /OK.*Send email/ });
    await waitFor(() => expect((okBtn as HTMLButtonElement).disabled).toBe(false));

    fireEvent.click(okBtn);

    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toContain('Sending is paused for this mailbox.');
    expect(screen.getByRole('region', { name: 'Email approval preview' })).toBeTruthy();
  });

  it('surfaces inline error after optimistic rollback when Cancel send fails', async () => {
    overrideReply = (url, method) =>
      url.endsWith('/api/v2/email/sends/s1/cancel') && method === 'POST'
        ? { status: 403, body: { error: { code: 'forbidden', detail: 'Only an inbox admin can cancel this send.' } } }
        : null;
    show();
    fireEvent.click(await screen.findByRole('button', { name: 'Review & send' }));
    const preview = await screen.findByRole('region', { name: 'Email approval preview' });
    await within(preview).findByText('legal@acme.example');

    fireEvent.click(within(preview).getByRole('button', { name: 'Cancel send' }));

    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toContain('Only an inbox admin can cancel this send.');
    expect(screen.getByRole('region', { name: 'Email approval preview' })).toBeTruthy();
  });

  it('disables OK · Send email when the email preview refetch enters an error state', async () => {
    show();
    fireEvent.click(await screen.findByRole('button', { name: 'Review & send' }));
    const preview = await screen.findByRole('region', { name: 'Email approval preview' });
    const okBtn = within(preview).getByRole('button', { name: /OK.*Send email/ });
    await waitFor(() => expect((okBtn as HTMLButtonElement).disabled).toBe(false));

    // Now fail a subsequent refetch of /api/v2/email/sends/s1: stale mail.data stays in cache, but UI shows error.
    overrideReply = (url, method) =>
      url.endsWith('/api/v2/email/sends/s1') && method === 'GET' ? { status: 500, body: { code: 'server_error', message: 'Temporary failure' } } : null;
    await act(async () => {
      await queryClient.refetchQueries({ queryKey: ['tasks', 'detail', 't1', 'email', 's1'] });
    });

    await waitFor(() => expect((within(preview).getByRole('button', { name: /OK.*Send email/ }) as HTMLButtonElement).disabled).toBe(true));
    expect(within(preview).queryByRole('region', { name: 'Email body' })).toBeNull();
  });

  it('collapses back to the compact single-row card when Collapse is clicked', async () => {
    show();
    fireEvent.click(await screen.findByRole('button', { name: 'Review & send' }));
    const preview = await screen.findByRole('region', { name: 'Email approval preview' });
    fireEvent.click(within(preview).getByRole('button', { name: 'Collapse' }));

    expect(await screen.findByRole('region', { name: 'Waiting approval' })).toBeTruthy();
    expect(screen.queryByRole('region', { name: 'Email approval preview' })).toBeNull();
  });

  it('dismisses without canceling, shows quiet re-open pill, restores on click, and auto-reopens when a new approval arrives', async () => {
    show();
    await screen.findByRole('region', { name: 'Waiting approval' });

    fireEvent.click(screen.getByRole('button', { name: 'Hide waiting approvals' }));

    // Dismissing NEVER cancels or rejects.
    expect(sent).toEqual([]);
    expect(screen.queryByRole('region', { name: 'Waiting approval' })).toBeNull();

    // Quiet compact re-open pill appears.
    const pill = await screen.findByRole('button', { name: 'Show 1 waiting approval' });
    expect(pill.textContent).toContain('1 to OK');

    // Clicking re-open brings the dock back without fetching /email/sends/.
    fireEvent.click(pill);
    expect(await screen.findByRole('region', { name: 'Waiting approval' })).toBeTruthy();
    expect(read.filter((u) => u.includes('/email/sends/'))).toEqual([]);

    // Dismiss again, then simulate a NEW approval arriving.
    fireEvent.click(screen.getByRole('button', { name: 'Hide waiting approvals' }));
    expect(await screen.findByRole('button', { name: 'Show 1 waiting approval' })).toBeTruthy();

    needs = [emailAsk('t1', 'bot:lo', 's1'), pageAsk('t2', 'bot:lo')];
    await act(async () => {
      await queryClient.refetchQueries({ queryKey: ['flow'] });
    });

    // Automatically re-opens on the newly arrived approval and offers +1 more to cycle.
    const reopened = await screen.findByRole('region', { name: 'Waiting approval' });
    // one line: the thing itself, no "Approve:" before it
    expect(within(reopened).getByText('Release report')).toBeTruthy();
    const reviewLink = within(reopened).getByRole('link', { name: /Review/ });
    expect(reviewLink.getAttribute('href')).toBe('/tasks/ops/41/release-report-md?ask=r2&chat=agent%3Alo&via=thread');

    // Cycle to the other waiting approval.
    fireEvent.click(within(reopened).getByRole('button', { name: /Next waiting approval/ }));
    expect(within(reopened).getByText('Send email to Dana Price')).toBeTruthy();
    expect(read.filter((u) => u.includes('/email/sends/'))).toEqual([]);
  });
});
