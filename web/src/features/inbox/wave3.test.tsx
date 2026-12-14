import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { Letter } from '@/features/threads/routing';
import type { InboxItem } from './queries';
import { groupQueueItems, InboxList } from './InboxList';
import { appendRuleLine, findThreadDraft, receivedLetters, ruleCueForItem, splitQuotedMail } from './mailFormat';

const mailItem = (overrides: Partial<InboxItem> = {}): InboxItem => ({
  item_ref: 'mail:b1:t1',
  lane: 'mail',
  kind: 'mail',
  title: 'Q4 pricing',
  line: '',
  subject: 'Q4 pricing',
  sender: 'Dana Ruiz <dana@larkspur.example>',
  mailbox: 'chris@acme.example',
  mailbox_id: 'b1',
  mail_thread_id: 't1',
  msg_ids: ['m1'],
  created_at: '2026-12-10T10:00:00Z',
  item_version: 'v1',
  section: 'main',
  score: 0.4,
  pinned: false,
  ...overrides,
});

const wrap = (node: React.ReactElement) => {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={qc}>{node}</QueryClientProvider>);
};

afterEach(cleanup);

describe('mailFormat', () => {
  it('folds On ... wrote: and trailing > quote blocks while keeping fresh paragraphs', () => {
    const res1 = splitQuotedMail('Sounds good, let us proceed.\n\nOn Fri, Dec 5, 2026 Dana wrote:\n> Can we get 20% off?');
    expect(res1.main).toBe('Sounds good, let us proceed.');
    expect(res1.quoted).toContain('Can we get 20% off?');

    const res2 = splitQuotedMail('Approved.\n\n> Line one\n> Line two');
    expect(res2.main).toBe('Approved.');
    expect(res2.quoted).toBe('> Line one\n> Line two');

    const res3 = splitQuotedMail('Just a plain reply with no quotes.');
    expect(res3.main).toBe('Just a plain reply with no quotes.');
    expect(res3.quoted).toBe('');

    // 2-line wrapped Gmail reply header splits cleanly, while travel From/To lines do NOT false-positive.
    const res4 = splitQuotedMail('Looks good!\n\nOn Fri, Dec 5, 2026 Dana <dana@acme.example>\nwrote:\n> Question');
    expect(res4.main).toBe('Looks good!');
    expect(res4.quoted).toContain('wrote:');

    const res5 = splitQuotedMail('Flight itinerary\nFrom: SFO\nTo: JFK\nDepart: 08:00');
    expect(res5.main).toContain('From: SFO');
    expect(res5.quoted).toBe('');
  });

  it('separates unsent Gmail drafts from received thread letters', () => {
    const letters: Letter[] = [
      { msg_id: 'm1', thread_id: 't1', mailbox: 'a@b.c', body: 'Hello there', labels: ['INBOX'] },
      { msg_id: 'm2', thread_id: 't1', mailbox: 'a@b.c', body: 'Proposed reply', labels: ['DRAFT'], draft_id: 'r-123' },
    ];
    expect(findThreadDraft(letters)?.draft_id).toBe('r-123');
    expect(receivedLetters(letters).map((l) => l.msg_id)).toEqual(['m1']);
    expect(receivedLetters([letters[1]!])).toEqual([]);
  });

  it('builds deduplicated Prioritize / Hide rules for Show these and Hide similar', () => {
    const it = mailItem();
    const cue = ruleCueForItem(it, 'hide');
    expect(cue).toBe('Hide emails from dana@larkspur.example');
    const once = appendRuleLine('Prioritize:\nCustomers', 'hide', cue);
    expect(once).toContain('Hide:\nHide emails from dana@larkspur.example');
    const twice = appendRuleLine(once, 'hide', cue);
    expect(twice).toBe(once);
  });
});

describe('InboxList queue & bounded mail bulk archive', () => {
  it('groups Main into Needs you and Worth seeing, jumps on click, and locks bulk select to one mailbox', async () => {
    const taskCard: InboxItem = {
      item_ref: 'ask:v1:r1',
      lane: 'tasks',
      kind: 'ask',
      title: 'Approve Q4 budget',
      line: '',
      created_at: '2026-12-10T09:00:00Z',
      item_version: 'v1',
      section: 'main',
      score: 0.9,
      pinned: false,
    };
    const m1 = mailItem({ item_ref: 'mail:b1:t1', subject: 'Invoice 1', mailbox: 'chris@acme.example', msg_ids: ['m1'] });
    const m2 = mailItem({ item_ref: 'mail:b1:t2', subject: 'Invoice 2', mailbox: 'chris@acme.example', msg_ids: ['m2'] });
    const mOther = mailItem({ item_ref: 'mail:b2:t3', subject: 'Support ticket', mailbox: 'help@acme.example', msg_ids: ['m3'] });

    const groups = groupQueueItems([taskCard, m1, m2], 'main');
    expect(groups.map((g) => g.id)).toEqual(['needs_you', 'worth_seeing']);
    expect(groups[0]!.items.map((i) => i.item_ref)).toEqual(['ask:v1:r1']);
    expect(groups[1]!.items.map((i) => i.item_ref)).toEqual(['mail:b1:t1', 'mail:b1:t2']);

    const onSelect = vi.fn();
    const onBulkArchive = vi.fn();
    wrap(
      <InboxList
        items={[taskCard, m1, m2, mOther]}
        currentRef={taskCard.item_ref}
        section="main"
        lane="all"
        passedCount={2}
        onSelect={onSelect}
        onLaneChange={vi.fn()}
        onSectionChange={vi.fn()}
        onBulkArchive={onBulkArchive}
      />,
    );

    fireEvent.click(screen.getByText('Invoice 1'));
    expect(onSelect).toHaveBeenCalledWith('mail:b1:t1');

    // Enter bulk select mode: pick Invoice 1 -> locks to chris@acme.example, disables Task & help@acme.example mail
    fireEvent.click(screen.getByRole('button', { name: 'Select' }));
    const boxes = screen.getAllByRole('checkbox') as HTMLInputElement[];
    expect(boxes[0]!.disabled).toBe(true); // task item
    expect(boxes[1]!.disabled).toBe(false); // m1
    expect(boxes[2]!.disabled).toBe(false); // m2
    expect(boxes[3]!.disabled).toBe(false); // mOther before lock

    fireEvent.click(boxes[1]!);
    expect(boxes[3]!.disabled).toBe(true); // locked to chris@acme.example!
    fireEvent.click(boxes[2]!);

    fireEvent.click(screen.getByRole('button', { name: 'Archive 2' }));
    await waitFor(() => expect(onBulkArchive).toHaveBeenCalledTimes(1));
    expect(onBulkArchive.mock.calls[0]![0].map((i: InboxItem) => i.item_ref)).toEqual(['mail:b1:t1', 'mail:b1:t2']);
  });
});
