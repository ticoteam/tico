import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import { ApprovalLine } from './Message';
import { timelineKey, undoApproval, type Timeline } from './queries';
import type { ChatMessage, MessageApproval } from './types';

const reply = (approval?: MessageApproval): ChatMessage => ({
  id: 'm1',
  seq: 1,
  thread_id: 't1',
  conversation_id: 't1',
  sender_id: 'human:ana',
  body: 'Looks good, ship it',
  created_at: new Date().toISOString(),
  approval,
});

const calls: { url: string; method: string }[] = [];
function serve(status: number, body: unknown) {
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    calls.push({ url: String(url), method: init?.method ?? 'GET' });
    return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
  });
}

afterEach(() => {
  vi.unstubAllGlobals();
  calls.length = 0;
  queryClient.clear();
});

describe('ApprovalLine', () => {
  it('shows nothing under an ordinary comment', () => {
    const { container } = render(<ApprovalLine m={reply()} />);
    expect(container.textContent).toBe('');
  });

  it('offers Undo only to whoever wrote a counted reply', () => {
    const { rerender } = render(<ApprovalLine m={reply({ state: 'approved', line: 'Counted as approval', by: 'human:ana', can_undo: true })} />);
    expect(screen.getByRole('status').textContent).toContain('Counted as approval');
    expect(screen.getByRole('button', { name: 'Undo' })).toBeTruthy();
    rerender(<ApprovalLine m={reply({ state: 'sent_back', line: 'Sent back', by: 'human:ana', can_undo: false })} />);
    expect(screen.getByRole('status').textContent).toBe('Sent back');
    expect(screen.queryByRole('button', { name: 'Undo' })).toBeNull();
  });

  it('says why when Undo is refused because the task moved on', async () => {
    const moved = 'The task already moved on: Undo does not move it back.';
    serve(409, { error: { code: 'task_changed', detail: moved } });
    render(<ApprovalLine m={reply({ state: 'approved', line: 'Counted as approval', by: 'human:ana', can_undo: true })} />);
    fireEvent.click(screen.getByRole('button', { name: 'Undo' }));
    await waitFor(() => expect(screen.getByRole('status').textContent).toContain(moved));
    expect(calls).toEqual([{ url: expect.stringContaining('/api/v2/approvals/m1/undo'), method: 'POST' }]);
  });

  it('marks the reply taken back in every chat that shows it', async () => {
    serve(200, { task: { id: 'task1' } });
    const counted = reply({ state: 'approved', line: 'Counted as approval', by: 'human:ana', can_undo: true });
    const page = (messages: ChatMessage[]): Timeline => ({ pages: [{ messages }], pageParams: [null] });
    queryClient.setQueryData(timelineKey('t1'), page([counted]));
    queryClient.setQueryData(timelineKey('t2'), page([{ ...counted, id: 'other' }]));
    await undoApproval('m1');
    const shown = queryClient.getQueryData<Timeline>(timelineKey('t1'))?.pages[0]?.messages[0]?.approval;
    expect(shown).toEqual({ state: 'undone', line: 'Taken back', by: 'human:ana', can_undo: false });
    expect(queryClient.getQueryData<Timeline>(timelineKey('t2'))?.pages[0]?.messages[0]?.approval?.state).toBe('approved');
  });
});
