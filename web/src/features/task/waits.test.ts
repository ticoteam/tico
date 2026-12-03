import { QueryClient } from '@tanstack/react-query';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { TaskData } from './queries';
import { choiceLabel, isSendTask, newestQuestionFor, sendTasksOf, sendToGo, waitSlugs, waitsOnYou } from './waits';

/* An email's OK hung on a matter: which tasks are such OKs, and whether the matter opens on the email. */

const matter = (more: Partial<TaskData> = {}) => ({ id: 't5', children: [], relations: {}, ...more }) as unknown as TaskData;
const sub = { id: 't1', title: 'Send: Re: Notice → dana@example.test', status: 'open', owner_id: 'bot:lo', label: null, stage: null };

afterEach(() => vi.unstubAllGlobals());

describe('an email’s OK hung on a matter @approvals', () => {
  it('is an open "Send:" sub-task or a linked one, never the matter itself', () => {
    expect(isSendTask('Send: Re: Notice')).toBe(true);
    expect(isSendTask('Send an email')).toBe(true);
    expect(isSendTask('Sending the deck')).toBe(false);
    const t = matter({
      children: [sub, { ...sub, id: 't2', status: 'closed' }, { ...sub, id: 't3', title: 'Review: second opinion' }],
      relations: { depends_on: [{ ...sub, id: 't4', direction: 'out' }] },
    } as Partial<TaskData>);
    expect(sendTasksOf(t)).toEqual(['t1', 't4']);
  });

  it('reads the state of the send the OK shows, never another send of the task', () => {
    expect(sendToGo({ email_send: { id: 's2', state: 'canceled' } } as Partial<TaskData>, 's1')).toBe(true);
    expect(sendToGo({ email_send: { id: 's1', state: 'canceled' } } as Partial<TaskData>, 's1')).toBe(false);
    expect(sendToGo({ email_send: { id: 's1', state: 'waiting_approval' } } as Partial<TaskData>, 's1')).toBe(true);
  });

  it('names the emails’ tabs apart from the task’s own', () => {
    expect(waitSlugs(1, ['deadlines'])).toEqual(['email']);
    expect(waitSlugs(1, ['email'])).toEqual(['email-2']);
    expect(waitSlugs(2, [])).toEqual(['email-1', 'email-2']);
  });

  it('opens the matter on the email only while its send is still to go out, never reading its preview', async () => {
    let state = 'waiting_approval';
    const read: string[] = [];
    vi.stubGlobal('fetch', async (url: string) => {
      read.push(String(url));
      const ok = { requirement_id: 'r1', kind: 'ok', met: false, may: ['ok', 'no'], shows: ['email:s1'] };
      const body = { task: { ...sub, to_leave: [ok], email_send: { id: 's1', state } }, children: [] };
      return new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });
    });
    const t = matter({ children: [sub] } as Partial<TaskData>);
    expect(await waitsOnYou(new QueryClient(), t)).toBe(true);
    state = 'canceled';
    expect(await waitsOnYou(new QueryClient(), t)).toBe(false);
    expect(await waitsOnYou(new QueryClient(), matter())).toBe(false);
    expect(read.filter((u) => u.includes('/email/sends/'))).toEqual([]);
  });
});

describe('a ❓’s suggested answer', () => {
  it('is the label before the first |, and a plain or label-less answer is kept whole', () => {
    expect(choiceLabel('Remove it now|Section comes off the live page')).toBe('Remove it now');
    expect(choiceLabel(' Keep it | for now | maybe')).toBe('Keep it');
    expect(choiceLabel('Not now')).toBe('Not now');
    expect(choiceLabel('|only a hint')).toBe('|only a hint');
    // a U+FEFF the server's plain-words check kept stays, so no leading / reaches the reply
    expect(choiceLabel('﻿/skill|run it')).toBe('﻿/skill');
    expect(choiceLabel('﻿/skill')).toBe('﻿/skill');
  });
});

describe('the ❓ a plain comment answers', () => {
  it('is the newest free-text ❓ waiting on the person, never another person’s, an approval or one with choices', () => {
    const wait = (requirement_id: string, who: string, since: string, choices?: string[]) => ({ state: 'person', who, requirement_id, since, choices });
    const t = {
      waits: [
        wait('qmark:old', 'human:me', '2030-01-07T09:00:00Z'),
        wait('qmark:new', 'human:me', '2030-01-07T10:00:00Z'),
        wait('qmark:hers', 'human:ana', '2030-01-07T11:00:00Z'),
        wait('r1', 'human:me', '2030-01-07T12:00:00Z'),
        wait('qmark:draft', 'human:me', '2030-01-07T13:00:00Z', ['Approve', 'Edit', 'Drop']),
      ],
    } as unknown as TaskData;
    expect(newestQuestionFor(t, 'human:me')).toBe('qmark:new');
    expect(newestQuestionFor(t, 'human:ben')).toBeUndefined();
  });
});
