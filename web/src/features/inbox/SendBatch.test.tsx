import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import type * as ApiClient from '@/api/client';
import type * as InboxQueries from './queries';
import type { InboxItem } from './queries';
import { collapseSendAsks, isSendAsk, SendBatchCard } from './SendBatch';

const opMock = vi.fn();
const rereadMock = vi.fn();

vi.mock('@/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof ApiClient>();
  return { ...actual, operation: (...args: unknown[]) => opMock(...args) };
});

vi.mock('./queries', async (importOriginal) => {
  const actual = await importOriginal<typeof InboxQueries>();
  return { ...actual, rereadInbox: (...args: unknown[]) => rereadMock(...args) };
});

vi.mock('@/kit/Link', () => ({
  Link: ({ href, children, ...rest }: { href: string; children: React.ReactNode }) => (
    <a href={href} {...rest}>
      {children}
    </a>
  ),
}));

vi.mock('@/kit/Toast', () => ({
  toast: vi.fn(),
}));

const makeSend = (n: number, extra: Partial<InboxItem> = {}): InboxItem =>
  ({
    item_ref: `ask:v${n}:r${n}`,
    lane: 'tasks',
    kind: 'ask',
    needs_id: `v${n}:r${n}`,
    task_id: `t${n}`,
    requirement_id: `r${n}`,
    title: `Send: Pitch ${n} → a${n}@example.com`,
    line: 'Send this email?',
    created_at: '2026-12-17T21:38:00Z',
    section: 'main',
    score: 0.5,
    pinned: false,
    ...extra,
  }) as InboxItem;

describe('SendBatch', () => {
  beforeEach(() => {
    opMock.mockReset();
    rereadMock.mockReset();
  });

  it('collapses >= 2 plain unpinned Send asks and leaves pinned/other items alone', () => {
    const other = makeSend(0, { item_ref: 'thread:1', lane: 'threads', kind: 'thread', title: 'Hello', line: 'Hi' });
    const s1 = makeSend(1);
    const s2 = makeSend(2);
    const pinned = makeSend(3, { pinned: true });
    expect(isSendAsk(s1)).toBe(true);
    expect(isSendAsk(pinned)).toBe(false);
    expect(isSendAsk(other)).toBe(false);

    const single = collapseSendAsks([other, s1]);
    expect(single.batches).toHaveLength(0);
    expect(single.items).toHaveLength(2);

    const grouped = collapseSendAsks([other, s1, s2, pinned]);
    expect(grouped.batches[0]!.map((i) => i.item_ref)).toEqual([s1.item_ref, s2.item_ref]);
    expect(grouped.items.map((i) => i.item_ref)).toEqual([other.item_ref, s1.item_ref, pinned.item_ref]);
    expect(grouped.items[1]!.title).toBe('Send 2 emails?');
  });

  it('keeps approvals labeled as tests out of the regular batch, even when a second one arrives', () => {
    const r1 = makeSend(1);
    const t2 = makeSend(2, { title: 'Send: [TEST 1] Pitch 2 → a2@example.com' });
    const r3 = makeSend(3);
    const t4 = makeSend(4, { title: 'Send: [Test-2]: Pitch 4 → a4@example.com' });
    expect(collapseSendAsks([r1, t2, r3]).batches).toEqual([[r1, r3]]);
    const mixed = collapseSendAsks([r1, t2, r3, t4]);
    expect(mixed.batches).toEqual([[r1, r3], [t2, t4]]);
    expect(mixed.items.map((i) => i.item_ref)).toEqual([r1.item_ref, t2.item_ref]);
    const client = new QueryClient();
    render(
      <QueryClientProvider client={client}>
        <SendBatchCard batch={mixed.batches[1]!} onExpand={vi.fn()} onStep={vi.fn()} />
      </QueryClientProvider>,
    );
    expect(screen.queryByRole('button', { name: 'Select previewed' })).toBeNull();
    expect(opMock).not.toHaveBeenCalled();
  });

  it('fetches previews lazily on expand (oks + email/sends) and approves only explicitly selected complete emails', async () => {
    const s1 = makeSend(1);
    const s2 = makeSend(2);
    opMock.mockImplementation((route: string, params: { path: { requirement_id?: string; sid?: string } }) => {
      if (route === 'GET /api/v2/oks/{requirement_id}') {
        const rid = params.path.requirement_id!;
        return Promise.resolve({
          requirement_id: rid,
          subject: `email_send:e${rid.slice(1)}`,
          standing: 'waiting',
          shown_hash: `hash-${rid}`,
          content: {},
        });
      }
      if (route === 'GET /api/v2/email/sends/{sid}') {
        const sid = params.path.sid!;
        return Promise.resolve({
          send: { id: sid, subject: `Subject ${sid}`, mailbox: 'ana@acme.example', attachments: [] },
          to: [`${sid}@example.com`],
          cc: ['cc@example.com'],
          bcc: [],
          body: `Hello body for ${sid}`,
          preview_complete: true,
          shown_hash: sid === 'e2' ? null : `hash-${sid}`,
        });
      }
      return Promise.resolve({});
    });
    rereadMock.mockResolvedValue(undefined);

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <SendBatchCard batch={[s1, s2]} canSkip={false} onExpand={vi.fn()} onStep={vi.fn()} />
      </QueryClientProvider>,
    );

    // Zero preview fetches on mount (S1/S4), all unchecked (S2), Skip disabled when last (S7).
    expect(opMock).not.toHaveBeenCalled();
    expect((screen.getByRole('button', { name: 'Approve' }) as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByRole('button', { name: 'Skip' }) as HTMLButtonElement).disabled).toBe(true);

    // Expand first row to fetch both /oks and /email/sends and render full body + separate To/Cc.
    const previewBtns = screen.getAllByRole('button', { name: 'Preview' });
    fireEvent.click(previewBtns[0]!);
    await screen.findByText('Hello body for e1');
    expect(screen.getByText('To: e1@example.com')).toBeTruthy();
    expect(screen.getByText('Cc: cc@example.com')).toBeTruthy();

    // Second row has detail.shown_hash === null (unbound): stays unselectable even after preview (N1).
    fireEvent.click(previewBtns[1]!);
    await screen.findByText('Hello body for e2');
    const box = (n: number) => screen.getByRole('checkbox', { name: `Select Subject e${n}` });
    expect(box(1).getAttribute('aria-checked')).toBe('false');
    expect(box(1).getAttribute('aria-disabled')).not.toBe('true');
    expect(box(2).getAttribute('aria-disabled')).toBe('true');

    fireEvent.click(box(1));
    expect(box(1).getAttribute('aria-checked')).toBe('true');
    // one button picks every previewed email, then none
    fireEvent.click(screen.getByRole('button', { name: 'Select none' }));
    expect(box(1).getAttribute('aria-checked')).toBe('false');
    fireEvent.click(screen.getByRole('button', { name: 'Select previewed' }));
    expect(box(2).getAttribute('aria-checked')).toBe('false');
    const approveBtn = screen.getByRole('button', { name: 'Approve 1' }) as HTMLButtonElement;
    expect(approveBtn.disabled).toBe(false);
    fireEvent.click(approveBtn);

    await waitFor(() => expect(rereadMock).toHaveBeenCalledTimes(1));
    const posts = opMock.mock.calls.filter(([route]) => route === 'POST /api/v2/tasks/{tid}/asks/{requirement_id}/ok');
    expect(posts).toHaveLength(1);
    expect(posts[0]![1]).toEqual({ path: { tid: 't1', requirement_id: 'r1' }, body: { shown_hash: 'hash-e1' } });
  });

  it('opens the batch individually from its stable test id, whatever the button says', () => {
    const onExpand = vi.fn();
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <SendBatchCard batch={[makeSend(1), makeSend(2)]} canSkip={false} onExpand={onExpand} onStep={vi.fn()} />
      </QueryClientProvider>,
    );
    fireEvent.click(screen.getByTestId('inbox-batch-open-individually'));
    expect(onExpand).toHaveBeenCalledOnce();
  });
});
