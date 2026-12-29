import { describe, expect, it } from 'vitest';
import { cardActionGuide, swipeSpec } from './actions';
import type { InboxItem } from './queries';

const base = {
  created_at: '2026-12-08T10:00:00Z',
  item_version: '1',
  pinned: false,
  section: 'main',
  line: '',
  score: 0.5,
} as const;

const mail: InboxItem = {
  ...base,
  item_ref: 'mail:box:m1',
  lane: 'mail',
  kind: 'mail',
  mailbox: 'ana@acme.example',
  mail_thread_id: 'm1',
  sender: 'Pat <pat@pitchco.example>',
  subject: 'Re: Quick sync',
  title: 'Re: Quick sync',
};

const thread: InboxItem = {
  ...base,
  item_ref: 'thread:t1',
  lane: 'threads',
  kind: 'thread',
  thread_id: 't1',
  sender: 'bot:qa',
  title: 'QA check complete',
};

const mentionThread: InboxItem = { ...thread, item_ref: 'thread:t2', mention: true };

const taskAsk: InboxItem = {
  ...base,
  item_ref: 'ask:v1:r1',
  lane: 'tasks',
  kind: 'ask',
  task_id: 'tk1',
  requirement_id: 'r1',
  sender: 'bot:ops',
  title: 'Approve deploy',
  snoozable: true,
};

const taskHold: InboxItem = {
  ...base,
  item_ref: 'hold:h1',
  lane: 'tasks',
  kind: 'hold',
  hold_id: 'h1',
  sender: 'bot:qa',
  title: 'A write is held for your review',
  snoozable: false,
};

describe('inbox action guide & swipe specs', () => {
  it('explains every action accurately across mail, threads, mentions, tasks and snoozed', () => {
    const mailGuide = cardActionGuide(mail);
    expect(mailGuide.rows.map((r) => r.label)).toEqual(['Mark read & archive', 'Snooze']);
    expect(mailGuide.rows[0]?.body).toMatch(/Gmail Inbox.*All Mail/);

    expect(cardActionGuide(thread).rows[0]?.body).toMatch(/Marks seen messages read/);
    expect(cardActionGuide(thread).rows.map((r) => r.label)).toEqual(['Mark read', 'Snooze']);
    expect(cardActionGuide(thread).note).toBe('Replies post to: QA check complete');
    expect(cardActionGuide({ ...thread, reply_thread_id: 'sub1' }).note).toBe('Replies post to: a thread in QA check complete');
    expect(mailGuide.note).toBeUndefined();
    expect(cardActionGuide(mentionThread).rows[0]?.body).toMatch(/@mention/);
    expect(cardActionGuide(taskAsk).rows.find((r) => r.label === 'Snooze')?.body).toMatch(/Does not change the task/);
    expect(cardActionGuide(taskHold).rows.some((r) => r.label === 'Snooze')).toBe(false);
    expect(cardActionGuide(taskHold).rows.find((r) => r.label === 'Keep blocked / Send anyway')?.body).toMatch(/cannot be snoozed/);
    expect(cardActionGuide(taskHold, 'main', { holdAway: true }).rows.find((r) => r.label === 'Review')?.body).toMatch(/Held writes/);
    expect(cardActionGuide(taskAsk, 'snoozed').rows[0]?.body).toMatch(/Main Inbox/);
  });

  it('maps swipe left and right safely for every lane, snoozable flag and section', () => {
    expect(swipeSpec(mail)).toMatchObject({ left: { action: 'archive_mail', icon: 'archive' }, right: { action: 'snooze' } });
    expect(swipeSpec(thread)).toMatchObject({ left: { action: 'mark_read' }, right: { action: 'snooze' } });
    expect(swipeSpec(taskAsk)).toMatchObject({ left: { action: 'skip' }, right: { action: 'snooze' } });
    expect(swipeSpec(taskAsk, 'main', false)).toMatchObject({ left: null, right: { action: 'snooze' } });
    const assigned: InboxItem = { ...taskAsk, item_ref: 'assignment:tk1', kind: 'task', requirement_id: undefined };
    expect(swipeSpec(assigned)).toMatchObject({ left: { action: 'archive_task' }, right: { action: 'snooze' } });
    expect(cardActionGuide(assigned).rows.map((r) => r.label)).toEqual(['Archive', 'Snooze', 'Open task']);
    expect(swipeSpec(taskHold)).toMatchObject({ left: { action: 'skip' }, right: null });
    expect(swipeSpec(mail, 'snoozed')).toMatchObject({ left: { action: 'skip' }, right: { action: 'unsnooze' } });
  });
});
