import { QueryClientProvider } from '@tanstack/react-query';
import { act, render, screen, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { directoryQuery, queryClient, type Actor } from '@/data';
import { writePref } from '@/prefs';
import { NO_SIDEBAR_SKILL, TeammateChat } from './TeammateChat';

vi.mock('@/conversation', async () => ({
  timelineQuery: (await import('@/conversation/queries')).timelineQuery,
  useDoneLines: () => [],
  useDoneReading: () => false,
  ChatBones: () => <div role="status" aria-label="Loading messages" />,
  Conversation: ({
    id,
    mentionOnly,
    mentions,
    starters,
    extra,
    foot,
  }: {
    id: string;
    mentionOnly?: readonly string[];
    mentions?: boolean;
    starters?: readonly string[];
    extra?: readonly { id: string }[];
    foot?: ReactNode;
  }) => (
    <>
      <div
        data-testid="conversation"
        data-mention-only={mentionOnly?.join(' ')}
        data-mentions={String(mentions ?? true)}
        data-starters={starters?.join('|')}
        data-extra={extra?.map((m) => m.id).join('|')}
      >
        {id}
      </div>
      {foot}
    </>
  ),
}));

beforeAll(() => {
  queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false } });
});

const pat: Actor = { id: 'human:p1', kind: 'person', name: 'Pat Doe' };
const ana: Actor = { id: 'bot:0190-ana', kind: 'agent', name: 'Ana', slug: 'ana' };
let asked: string[] = [];
let timeline: unknown[] = [];
let needs: unknown[] = [];
let tasks: Record<string, unknown> = {};
let answerMe: () => void = () => {};

beforeEach(() => {
  sessionStorage.clear();
  queryClient.clear();
  asked = [];
  timeline = [];
  needs = [];
  tasks = {};
  queryClient.setQueryData(directoryQuery.queryKey, { actors: [pat, ana], byId: { 'human:p1': pat, p1: pat, 'bot:0190-ana': ana, ana } });
  // /me answers only when the test says so, as on a slow first load.
  const me = new Promise<void>((r) => (answerMe = r));
  vi.stubGlobal('fetch', async (url: string) => {
    const u = String(url);
    asked.push(u);
    if (u.includes('/api/v2/me')) {
      await me;
      return Response.json({ actor: 'human:p1', email: '', role: 'member', slug: null });
    }
    if (u.includes('/threads/dm')) return Response.json({ id: 'th-1' });
    if (u.includes('/threads/th-1/timeline')) return Response.json({ messages: timeline, next_cursor: null });
    if (u.includes('/api/v2/needs-you')) return Response.json({ actor: 'human:p1', items: needs });
    for (const [id, task] of Object.entries(tasks)) {
      if (u.includes(`/api/v2/tasks/${id}`)) return Response.json({ task });
    }
    return Response.json({});
  });
});
afterEach(() => vi.unstubAllGlobals());

const show = (who: string) =>
  render(
    <QueryClientProvider client={queryClient}>
      <TeammateChat who={who} />
    </QueryClientProvider>,
  );

describe('TeammateChat', () => {
  it('never asks for a chat with myself, even before it knows who I am', async () => {
    writePref('my-id.v1', 'human:p1'); // as this device read it last
    show('p1');
    await act(async () => {
      await Promise.resolve();
    });
    expect(asked.some((u) => u.includes('/threads/dm'))).toBe(false);
    expect(screen.queryByRole('status')).toBeNull();
    await act(async () => {
      answerMe();
      await new Promise((r) => setTimeout(r, 0));
    });
    expect(asked.some((u) => u.includes('/api/v2/me'))).toBe(true);
    expect(asked.some((u) => u.includes('/threads/dm'))).toBe(false);
    expect(screen.queryByTestId('conversation')).toBeNull();
    expect(screen.queryByText(/didn't load/)).toBeNull();
  });

  it('opens the direct thread with a teammate once it knows who I am @s604', async () => {
    show('ana');
    expect(asked.some((u) => u.includes('/threads/dm'))).toBe(false);
    // an agent is never me: its chat shows as loading meanwhile, not an empty pane
    expect(screen.getByRole('status', { name: 'Loading messages' })).toBeTruthy();
    await act(async () => {
      answerMe();
    });
    const chat = await screen.findByTestId('conversation');
    expect(screen.queryByRole('status')).toBeNull();
    expect(chat.textContent).toBe('th-1');
    expect(asked.find((u) => u.includes('/threads/dm'))).toContain('with=bot%3A0190-ana');
    // every message reaches the agent: its box has no @ list
    expect(chat.getAttribute('data-mentions')).toBe('false');
  });

  it("offers an agent's empty chat two starters", async () => {
    show('ana');
    await act(async () => {
      answerMe();
    });
    const chat = await screen.findByTestId('conversation');
    expect(chat.getAttribute('data-starters')).toBe('Draft or update your plan|What did you make this week?');
  });

  it('offers no widget starter to an agent whose card leaves out the sidebar skill (Agent Ops)', async () => {
    const ops: Actor = { id: 'bot:0190-ops', kind: 'agent', name: 'Agent Ops', slug: 'agent-ops', template: 'agent-ops' };
    queryClient.setQueryData(directoryQuery.queryKey, { actors: [pat, ops], byId: { 'human:p1': pat, p1: pat, 'bot:0190-ops': ops, 'agent-ops': ops } });
    show('agent-ops');
    await act(async () => {
      answerMe();
    });
    const chat = await screen.findByTestId('conversation');
    expect(chat.getAttribute('data-starters')).toBe('What did you make this week?');
  });

  it('knows the very templates whose card leaves out the sidebar skill', async () => {
    const fs = (await import(/* @vite-ignore */ 'node:' + 'fs')) as {
      readdirSync(dir: URL): string[];
      readFileSync(file: URL, encoding: 'utf8'): string;
    };
    const here = import.meta.url; // not inline: Vite would turn `new URL('…', import.meta.url)` into an asset import
    const catalog = new URL('../../../../templates/catalog/', here);
    const card = (t: string) => {
      try {
        return fs.readFileSync(new URL(`${t}/card.yaml`, catalog), 'utf8');
      } catch {
        return '';
      }
    };
    // `base_skip:` and its list, inline or one item a line
    const skips = (t: string) => /^base_skip:(.*(?:\n[ \t]+-.*)*)/m.exec(card(t))?.[1]?.includes('arrange-your-sidebar') ?? false;
    const skipping = fs.readdirSync(catalog).filter(skips);
    expect(skipping.length).toBeGreaterThan(0);
    expect(new Set(skipping)).toEqual(NO_SIDEBAR_SKILL);
  });

  it('shows waiting approvals inline in the chat stream without pinning a dock over the composer', async () => {
    needs = [
      {
        kind: 'ask',
        id: 't1:r1',
        task_id: 't1',
        line: 'Send this email?',
        since: '2026-11-19T09:00:00Z',
        task: { id: 't1', number: 12, title: 'Send: Welcome note → Dana Price <dana.price@acme.example>', pipeline_id: 'legal', stage_id: 'review', owner_id: 'bot:0190-ana' },
        ask: { requirement_id: 'r1', kind: 'ok', line: 'Send this email?', met: false, asked_by: 'bot:0190-ana', shows: ['email:s1'], may: ['ok', 'no'] },
      },
    ];
    tasks = {
      t1: {
        id: 't1',
        number: 12,
        title: 'Send: Welcome note → Dana Price <dana.price@acme.example>',
        status: 'open',
        version: 1,
        pipeline_id: 'legal',
        owner_id: 'bot:0190-ana',
        children: [],
        relations: {},
        to_leave: [{ requirement_id: 'r1', kind: 'ok', line: 'Send this email?', met: false, may: ['ok', 'no'], shows: ['email:s1'], asked_by: 'bot:0190-ana' }],
        email_send: { id: 's1', state: 'waiting_approval' },
      },
    };
    show('ana');
    await act(async () => {
      answerMe();
    });
    const chat = await screen.findByTestId('conversation');
    await waitFor(() => expect(chat.getAttribute('data-extra')).toBe('approval:t1:r1'));
    expect(screen.queryByRole('region', { name: 'Waiting approval' })).toBeNull();
    expect(asked.filter((u) => u.includes('/email/sends/'))).toEqual([]);
  });
});
