import { QueryClientProvider } from '@tanstack/react-query';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import { QuestionCard } from './QuestionCard';

/* A ❓ answered in place (backend/question_marks.py): the agent's question, the answers it offers as buttons (its pick
   the filled one), and a reply box. A tap posts that answer on the task's chat, naming the ❓ (`ask`), and the card
   goes; a ❓ answered already says so; a reply a company rule held keeps the card, marked Held, until a `needs` push
   says its hold was decided, or the person withdraws it. An old free-text ❓
   is the same card with the reply box alone. Made-up rows only. */

// Read with node's fs (tests load no CSS), as requests.test.tsx does.
const fs = (await import(/* @vite-ignore */ 'node:' + 'fs')) as { readFileSync(file: URL, encoding: 'utf8'): string };
const here = import.meta.url;

type Reply = { status?: number; body: unknown };
const sent: { url: string; body: Record<string, unknown> }[] = [];
let reply: () => Reply = () => ({ body: { comment: { id: 'm9' } } });
let hold: Record<string, unknown> = {};

beforeEach(() => {
  sent.length = 0;
  reply = () => ({ body: { comment: { id: 'm9' } } });
  hold = { id: 'h1', state: 'held' };
  queryClient.clear();
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    if ((init?.method ?? 'GET') !== 'GET') sent.push({ url: String(url), body: JSON.parse(String(init?.body ?? '{}')) as Record<string, unknown> });
    if (String(url).includes('/rule-holds/')) return new Response(JSON.stringify(hold), { status: 200, headers: { 'Content-Type': 'application/json' } });
    const r = reply();
    return new Response(JSON.stringify(r.body), { status: r.status ?? 200, headers: { 'Content-Type': 'application/json' } });
  });
});
afterEach(() => vi.unstubAllGlobals());

const show = (choices?: string[]) =>
  render(
    <QueryClientProvider client={queryClient}>
      <QuestionCard id="qmark:q1" task="t1" line="❓ Switch the HeyGen check to the new address?" choices={choices} who="bot:gm" />
    </QueryClientProvider>,
  );

const card = () => screen.getByRole('region', { name: 'Question' });
// The card's first read of its hold has come back. A refetch while that read is in flight joins it rather than reading
// again, so a decision made before it lands is never seen.
const heldRead = () => waitFor(() => expect(queryClient.getQueryData(['rules', 'holds', 'one', 'h1'])).toEqual({ id: 'h1', state: 'held' }));

describe('QuestionCard', () => {
  it('shows the offered answers and a tap answers the question on its task', async () => {
    show(['Yes', 'Not now']);
    const box = card();
    expect(within(box).getByText('Switch the HeyGen check to the new address?')).toBeTruthy();
    const buttons = within(box).getAllByRole('button').map((b) => b.textContent);
    expect(buttons).toEqual(['Not now', 'Yes']); // the agent's pick last, filled
    fireEvent.click(within(box).getByRole('button', { name: 'Yes' }));
    await waitFor(() => expect(screen.queryByRole('region', { name: 'Question' })).toBeNull());
    expect(sent).toEqual([{ url: '/api/v2/tasks/t1/comments', body: { text: 'Yes', ask: 'qmark:q1' } }]);
  });

  it('shows and sends an answer’s label alone, never the agent’s |hint, and keeps the question’s detail', async () => {
    render(
      <QueryClientProvider client={queryClient}>
        <QuestionCard id="qmark:q1" task="t1" line="❓ Remove the pricing section?" detail="It still lists the old plans." choices={['Remove it now|Section comes off the live page', 'Keep it']} who="bot:gm" />
      </QueryClientProvider>,
    );
    const box = card();
    expect(within(box).getAllByRole('button').map((b) => b.textContent)).toEqual(['Keep it', 'Remove it now']);
    expect(box.textContent).not.toContain('Section comes off the live page');
    expect(within(box).getByText('It still lists the old plans.')).toBeTruthy();
    fireEvent.click(within(box).getByRole('button', { name: 'Remove it now' }));
    await waitFor(() => expect(sent.map((s) => s.body)).toEqual([{ text: 'Remove it now', ask: 'qmark:q1' }]));
  });

  it('slim, under a row that names it, drops the question and who asks but keeps its detail, reply box and answers', async () => {
    const { container } = render(
      <QueryClientProvider client={queryClient}>
        <QuestionCard id="qmark:q1" task="t1" line="❓ Ship the launch note on Friday?" detail={'1. Is the pricing line final?\n2. Should the beta list get it too?'} choices={['Yes', 'Not now']} who="bot:gm" slim />
      </QueryClientProvider>,
    );
    const box = card();
    expect(box.textContent).not.toContain('Ship the launch note on Friday?');
    expect(container.querySelector('.askcard-top')).toBeNull();
    expect(box.textContent).toContain('2. Should the beta list get it too?');
    expect(within(box).getByRole('textbox', { name: 'Reply' })).toBeTruthy();
    fireEvent.click(within(box).getByRole('button', { name: 'Yes' }));
    await waitFor(() => expect(sent.map((s) => s.body)).toEqual([{ text: 'Yes', ask: 'qmark:q1' }]));
  });

  it('slim and held, says Held and its reason apart, with no middle dot and no question', async () => {
    reply = () => ({ body: { held: { id: 'h1', reason: 'Waiting on a reviewer' } } });
    render(
      <QueryClientProvider client={queryClient}>
        <QuestionCard id="qmark:q9" task="t1" line="❓ Ship the launch note on Friday?" choices={['Yes']} who="bot:gm" slim />
      </QueryClientProvider>,
    );
    fireEvent.click(within(card()).getByRole('button', { name: 'Yes' }));
    expect(await within(card()).findByText('Held')).toBeTruthy();
    expect(within(card()).getByText('Waiting on a reviewer')).toBeTruthy();
    expect(card().textContent).not.toMatch(/·|Ship the launch note/);
  });

  it('keeps two answers whole when their labels are the same, never one button', async () => {
    show(['Plan A | East', 'Plan A | West']);
    const box = card();
    expect(within(box).getAllByRole('button').map((b) => b.textContent)).toEqual(['Plan A | West', 'Plan A | East']);
    fireEvent.click(within(box).getByRole('button', { name: 'Plan A | West' }));
    await waitFor(() => expect(sent.map((s) => s.body)).toEqual([{ text: 'Plan A | West', ask: 'qmark:q1' }]));
  });

  it('shows an old free-text question with the reply box alone, which answers it', async () => {
    show();
    const box = card();
    expect(within(box).getByText('Switch the HeyGen check to the new address?')).toBeTruthy();
    expect(within(box).queryAllByRole('button')).toEqual([]);
    fireEvent.change(within(box).getByRole('textbox', { name: 'Reply' }), { target: { value: 'Yes, switch it.' } });
    fireEvent.click(within(box).getByRole('button', { name: 'Send' }));
    await waitFor(() => expect(sent.map((s) => s.body)).toEqual([{ text: 'Yes, switch it.', ask: 'qmark:q1' }]));
  });

  it('says so when the question was answered already', async () => {
    reply = () => ({ status: 409, body: { error: { code: 'answered', detail: 'Already answered' } } });
    show(['Yes']);
    fireEvent.click(within(card()).getByRole('button', { name: 'Yes' }));
    expect(await within(card()).findByRole('alert')).toBeTruthy();
    expect(card().textContent).toContain('Already answered');
  });

  it('keeps the card, marked Held, when a company rule held the reply, drawn again too, and a push of its decision takes it away', async () => {
    reply = () => ({ body: { held: { id: 'h1', reason: 'Waiting on a reviewer' } } });
    const first = show(['Yes']);
    fireEvent.click(within(card()).getByRole('button', { name: 'Yes' }));
    expect(await within(card()).findByText('Held')).toBeTruthy();
    expect(within(card()).getByText('Waiting on a reviewer')).toBeTruthy();
    // nothing to answer again while it waits: Withdraw alone
    expect(within(card()).getAllByRole('button').map((b) => b.textContent)).toEqual(['Withdraw']);
    first.unmount(); // the Chat tab left and come back to
    show(['Yes']);
    expect(within(card()).getByText('Held')).toBeTruthy();
    await heldRead();
    // read again on the live `needs` frame its decision makes (live/patch.ts reads ['rules', 'holds'] again), never on a timer
    const observer = queryClient.getQueryCache().find({ queryKey: ['rules', 'holds', 'one', 'h1'] })?.observers[0];
    expect(observer?.options.refetchInterval).toBeUndefined();
    hold = { id: 'h1', state: 'sent' };
    await queryClient.invalidateQueries({ queryKey: ['rules', 'holds'] });
    await waitFor(() => expect(screen.queryByRole('region', { name: 'Question' })).toBeNull());
  });

  it('sends a typed reply on Enter, never on the Enter that picks a word while composing', async () => {
    show(['Yes']);
    const box = within(card()).getByRole('textbox', { name: 'Reply' });
    fireEvent.change(box, { target: { value: 'はい' } });
    fireEvent.keyDown(box, { key: 'Enter', isComposing: true });
    expect(sent).toEqual([]);
    fireEvent.keyDown(box, { key: 'Enter' });
    await waitFor(() => expect(sent.map((s) => s.body)).toEqual([{ text: 'はい', ask: 'qmark:q1' }]));
  });

  it('brings its answers back when the reviewer keeps the held reply blocked', async () => {
    reply = () => ({ body: { held: { id: 'h1', reason: 'Waiting on a reviewer' } } });
    show(['Yes']);
    fireEvent.click(within(card()).getByRole('button', { name: 'Yes' }));
    expect(await within(card()).findByText('Held')).toBeTruthy();
    await heldRead();
    hold = { id: 'h1', state: 'kept' };
    await queryClient.invalidateQueries({ queryKey: ['rules', 'holds'] });
    expect(await within(card()).findByRole('button', { name: 'Yes' })).toBeTruthy();
    expect(within(card()).getByRole('alert').textContent).toContain('Kept blocked');
  });

  it('withdraws a held reply under the question: busy until the server has it, then the answers are back with nothing said', async () => {
    reply = () => ({ body: { held: { id: 'h1', reason: 'Asks to a person' } } });
    render(
      <QueryClientProvider client={queryClient}>
        <QuestionCard id="qmark:q1" task="t1" line="❓ Which DSN?" choices={['Staging']} who="bot:qa" bare />
      </QueryClientProvider>,
    );
    fireEvent.click(screen.getByRole('button', { name: 'Staging' }));
    const line = await screen.findByText((_, el) => el?.tagName === 'P' && el.textContent === 'Held · Asks to a person · Withdraw');
    await heldRead();
    hold = { id: 'h1', state: 'kept', can_withdraw: false };
    const withdraw = within(line).getByRole('button', { name: 'Withdraw' });
    fireEvent.click(withdraw);
    expect(withdraw.getAttribute('aria-busy')).toBe('true');
    expect(await screen.findByRole('button', { name: 'Staging' })).toBeTruthy();
    expect(sent.at(-1)).toEqual({ url: '/api/v2/rule-holds/h1/withdraw', body: {} });
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('says a refused Withdraw beside the held line and keeps it', async () => {
    // its own question: the hold it keeps across draws stays with it, not with the other tests' cards
    reply = () => ({ body: { held: { id: 'h1', reason: 'Asks to a person' } } });
    render(
      <QueryClientProvider client={queryClient}>
        <QuestionCard id="qmark:q7" task="t1" line="❓ Which DSN?" choices={['Staging']} who="bot:qa" bare />
      </QueryClientProvider>,
    );
    fireEvent.click(screen.getByRole('button', { name: 'Staging' }));
    await heldRead();
    vi.stubGlobal('fetch', async (url: string, init?: RequestInit) =>
      (init?.method ?? 'GET') === 'POST' && String(url).endsWith('/withdraw')
        ? new Response(JSON.stringify({ error: { code: 'conflict', detail: 'This hold is already decided' } }), { status: 409, headers: { 'Content-Type': 'application/json' } })
        : new Response(JSON.stringify(hold), { status: 200, headers: { 'Content-Type': 'application/json' } }),
    );
    fireEvent.click(screen.getByRole('button', { name: 'Withdraw' }));
    expect((await screen.findByRole('alert')).textContent).toBe('This hold is already decided');
    expect(screen.getByRole('button', { name: 'Withdraw' }).getAttribute('aria-busy')).toBeNull();
  });

  it('keeps a refused Withdraw’s words when the reviewer’s decision brings the answers back, never "Kept blocked"', async () => {
    reply = () => ({ body: { held: { id: 'h1', reason: 'Asks to a person' } } });
    render(
      <QueryClientProvider client={queryClient}>
        <QuestionCard id="qmark:q8" task="t1" line="❓ Which DSN?" choices={['Staging']} who="bot:qa" bare />
      </QueryClientProvider>,
    );
    fireEvent.click(screen.getByRole('button', { name: 'Staging' }));
    await heldRead();
    // the reviewer kept it blocked just before the Withdraw: the server refuses it, and the hold read again says kept
    hold = { id: 'h1', state: 'kept', can_withdraw: false };
    vi.stubGlobal('fetch', async (_url: string, init?: RequestInit) =>
      (init?.method ?? 'GET') === 'POST'
        ? new Response(JSON.stringify({ error: { code: 'conflict', detail: 'This hold is already decided' } }), { status: 409, headers: { 'Content-Type': 'application/json' } })
        : new Response(JSON.stringify(hold), { status: 200, headers: { 'Content-Type': 'application/json' } }),
    );
    fireEvent.click(screen.getByRole('button', { name: 'Withdraw' }));
    expect(await screen.findByRole('button', { name: 'Staging' })).toBeTruthy();
    expect(screen.getByRole('alert').textContent).toBe('This hold is already decided');
  });

  it('wraps a long question and answer inside the card rather than clipping them, and shows focus', () => {
    const style = document.createElement('style');
    style.textContent = ['../../styles/parts.css', './ask.css'].map((f) => fs.readFileSync(new URL(f, here), 'utf8')).join('\n');
    document.head.append(style);
    try {
      const long = 'Yes, switch it now and tell the Growth Manager once it passes';
      show([long.slice(0, 60)]);
      const css = getComputedStyle(within(card()).getByRole('button', { name: long.slice(0, 60) }));
      expect([css.whiteSpace, css.height, css.maxWidth]).toEqual(['normal', 'auto', '100%']);
      expect(getComputedStyle(within(card()).getByText('Switch the HeyGen check to the new address?')).whiteSpace).toBe('normal');
      // the app's focus ring (parts.css :focus-visible) is never reset on the reply box
      expect(/\.askcard-reply\{[^}]*\}/.exec(style.textContent)?.[0]).not.toContain('outline');
    } finally {
      style.remove();
    }
  });
});
