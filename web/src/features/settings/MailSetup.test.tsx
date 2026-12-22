// A bot's owner-confirmed mail setup on screen (MailSetup.tsx): the Confirm card says each setting before → after,
// what it keeps, its end date and who still has to confirm, and Confirm sends the hash it showed; a refusal or a part
// that failed is said on the card; Current setup lists the active one with History and Revoke, and Revoke names what
// it left. Made-up people and mailboxes on acme.example only.
import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ActionsRoot } from '@/actions';
import { run } from '@/actions/run';
import { mailSetupsShown } from '@/conversation/Message';
import { queryClient } from '@/data';
import { Toasts } from '@/kit/Toast';
import { CurrentSetup, MailSetupCard } from './MailSetup';
import type { MailSetup } from './queries';

vi.mock('@/search', () => ({ SearchDialog: () => null }));
vi.mock('@/tico/dot', () => ({ Dot: () => null, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));

type Reply = { status: number; body: unknown };
let sent: { url: string; method: string; body: unknown }[] = [];
function serve(reply: (url: string, method: string) => Reply | undefined) {
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET';
    if (method !== 'GET') sent.push({ url: String(url), method, body: typeof init?.body === 'string' ? JSON.parse(init.body) : init?.body });
    const r = reply(String(url), method) ?? { status: 200, body: {} };
    return new Response(JSON.stringify(r.body), { status: r.status, headers: { 'Content-Type': 'application/json' } });
  });
}
const ok = (body: unknown): Reply => ({ status: 200, body });

function show(node: ReactNode) {
  const root = createRootRoute({
    component: () => (
      <>
        <ActionsRoot dot={() => null} fold={() => {}} />
        {node}
      </>
    ),
  });
  const router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: ['/'] }) });
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
      <Toasts />
    </QueryClientProvider>,
  );
}

const ACTORS = [
  { id: 'bot:outreach', kind: 'agent', name: 'Outreach', slug: 'outreach', hue: 1 },
  { id: 'bot:botops', kind: 'agent', name: 'Agent Ops', slug: 'botops', hue: 2 },
  { id: 'human:ana', kind: 'person', name: 'Ana', hue: 3 },
  { id: 'human:ben', kind: 'person', name: 'Ben', hue: 4 },
];

const PROPOSED: MailSetup = {
  id: 's1',
  state: 'proposed',
  bot: 'outreach',
  mailbox: 'sales@acme.example',
  mailbox_kind: 'shared',
  content_sha256: 'abc123',
  lines: [
    { setting: 'access', before: 'none', after: 'read_write' },
    { setting: 'what', before: 'replies_only', after: 'replies_and_new' },
    { setting: 'to', before: 'anyone', after: 'known_addresses' },
    { setting: 'daily_cap', before: 50, after: 20 },
  ],
  loosens: ['access', 'what'],
  never_stays: false,
  ends_at: '2027-01-31T00:00:00Z',
  prepared_by: 'bot:botops',
  requested_by: 'human:ana',
  parts: [
    { part: 'access', who_can: 'an admin', confirmed_by: null },
    { part: 'policy', who_can: 'an admin who manages outreach', confirmed_by: null },
  ],
  kept: { waiting_sends: 2, blocked_recipients: 1, never: null },
  expires_at: '2026-12-28T00:00:00Z',
  applied_at: null,
  ended_at: null,
  ended_by: null,
  result: null,
  created_at: '2026-12-21T10:00:00Z',
};
const confirmedBy = (who: string) => PROPOSED.parts.map((p) => ({ ...p, confirmed_by: who }));
const ACTIVE: MailSetup = { ...PROPOSED, state: 'active', parts: confirmedBy('human:ana'), applied_at: '2026-12-21T11:00:00Z' };

beforeEach(() => {
  sent = [];
  queryClient.clear();
  queryClient.setQueryData(['directory'], { actors: ACTORS, byId: Object.fromEntries(ACTORS.map((a) => [a.id, a])) });
});
afterEach(() => {
  vi.unstubAllGlobals();
});

describe('the Confirm card', () => {
  it('says each setting before and after, what it keeps, its end date and who still has to confirm', async () => {
    serve((url) => (url === '/api/v2/mail-setups/s1' ? ok(PROPOSED) : undefined));
    show(<MailSetupCard id="s1" />);
    const card = await screen.findByRole('region', { name: 'Tico asks first' });
    expect(within(card).getByText('Set up Outreach on sales@acme.example?')).toBeTruthy();
    for (const [title, detail] of [
      ['Mailbox access', 'None → Read and write'],
      ['What it may send', 'Replies only → Replies and new'],
      ['To', 'Anyone → Known addresses'],
      ['Daily cap (bot)', '50 → 20'],
    ] as const) {
      const step = within(card).getByText(title).closest('li')!;
      expect(step.textContent).toContain(detail);
    }
    expect(card.textContent).toContain('Kept as they are: 2 sends waiting to send, 1 blocked recipient, Never rules above the bot.');
    expect(card.textContent).toContain('Ends 31 Jan 2027, or when it is revoked.');
    expect(card.textContent).toContain("Prepared by Agent Ops at Ana's request.");
    expect(card.textContent).toContain('Still to confirm: mailbox access, by an admin; sending, by an admin who manages outreach.');
  });

  it('Confirm setup sends the hash the card showed, and the card then says it applies', async () => {
    let answer: MailSetup = PROPOSED;
    serve((url, method) => {
      if (url === '/api/v2/mail-setups/s1/confirm' && method === 'POST') answer = ACTIVE;
      if (url.startsWith('/api/v2/mail-setups/s1')) return ok(answer);
      return undefined;
    });
    show(<MailSetupCard id="s1" />);
    fireEvent.click(await screen.findByRole('button', { name: 'Confirm setup' }));
    await screen.findByText('Outreach on sales@acme.example: Set up: it applies now.');
    expect(sent).toEqual([{ url: '/api/v2/mail-setups/s1/confirm', method: 'POST', body: { content_sha256: 'abc123' } }]);
  });

  it('Decline sends a decline', async () => {
    let answer: MailSetup = PROPOSED;
    serve((url, method) => {
      if (url === '/api/v2/mail-setups/s1/decline' && method === 'POST') answer = { ...PROPOSED, state: 'declined', ended_by: 'human:ana' };
      if (url.startsWith('/api/v2/mail-setups/s1')) return ok(answer);
      return undefined;
    });
    show(<MailSetupCard id="s1" />);
    fireEvent.click(await screen.findByRole('button', { name: 'Decline' }));
    await screen.findByText('Outreach on sales@acme.example: Declined by Ana. Nothing changed.');
    expect(sent.map((s) => s.url)).toEqual(['/api/v2/mail-setups/s1/decline']);
  });

  it('a person who may not confirm it is told who can, on the card, and nothing changes', async () => {
    serve((url, method) => {
      if (url === '/api/v2/mail-setups/s1/confirm' && method === 'POST')
        return { status: 403, body: { error: { code: 'forbidden', detail: 'Only an admin may confirm this setup' } } };
      if (url.startsWith('/api/v2/mail-setups/s1')) return ok(PROPOSED);
      return undefined;
    });
    show(<MailSetupCard id="s1" />);
    fireEvent.click(await screen.findByRole('button', { name: 'Confirm setup' }));
    const said = await screen.findByRole('alert');
    expect(said.textContent).toContain('Only an admin may confirm this setup');
    expect(screen.getByRole('button', { name: 'Confirm setup' })).toBeTruthy();
  });

  it('a setup that failed to apply says which value failed', async () => {
    serve((url) => (url === '/api/v2/mail-setups/s1' ? ok({ ...PROPOSED, state: 'failed', result: { value: 'policy', why: 'Invalid daily_cap' } }) : undefined));
    show(<MailSetupCard id="s1" />);
    await screen.findByText('Outreach on sales@acme.example: Not applied: sending failed (Invalid daily_cap). Nothing changed.');
    expect(screen.queryByRole('button', { name: 'Confirm setup' })).toBeNull();
  });

  it('says before confirming that a Never above the bot still wins', async () => {
    const never = { ...PROPOSED, never_stays: true, kept: { ...PROPOSED.kept, never: 'company' }, lines: [{ setting: 'mode', before: 'never', after: 'never' }] };
    serve((url) => (url === '/api/v2/mail-setups/s1' ? ok(never) : undefined));
    show(<MailSetupCard id="s1" />);
    const step = (await screen.findByText('Sending stays Never')).closest('li')!;
    expect(step.textContent).toContain('A Never set by the company wins over this setup.');
  });

  it('shows the value it saves for the bot beside one a setting above the bot keeps', async () => {
    const masked = {
      ...PROPOSED,
      never_stays: true,
      kept: { ...PROPOSED.kept, never: 'company' },
      lines: [{ setting: 'mode', before: 'never', after: 'never' }],
      policy: { mode: { before: 'ask_first', after: 'on_their_own' } },
    };
    serve((url) => (url === '/api/v2/mail-setups/s1' ? ok(masked) : undefined));
    show(<MailSetupCard id="s1" />);
    const step = (await screen.findByText('Sending')).closest('li')!;
    expect(step.textContent).toContain('Never → Never');
    expect(step.textContent).toContain('Saved for this bot: Ask first → On its own');
  });

  it('is never pressed by Tico: Confirm and Decline are the person’s own click', async () => {
    serve(() => undefined);
    show(<p>Chat</p>);
    await screen.findByText('Chat');
    expect(await run('settings.confirmMailSetup', { setup: 's1', sha: 'abc123' }, { via: 'tico' })).toMatchObject({ ok: false, error: 'not_allowed' });
    expect(await run('settings.declineMailSetup', { setup: 's1' }, { via: 'tico' })).toMatchObject({ ok: false, error: 'not_allowed' });
    expect(sent).toEqual([]);
  });

  it('a message shows the card to a person who reads it, not to its sender', () => {
    const m = { refs: { shows: ['mail_setup:s1', 'connect:google'] }, deleted: false, sender_id: 'bot:botops' };
    expect(mailSetupsShown(m, 'human:ana')).toEqual(['s1']);
    expect(mailSetupsShown({ ...m, sender_id: 'human:ana' }, 'human:ana')).toEqual([]);
    expect(mailSetupsShown(m, 'bot:outreach')).toEqual([]);
    expect(mailSetupsShown({ ...m, deleted: true }, 'human:ana')).toEqual([]);
  });

  it('lets an admin open an ended setup’s history from its notice', async () => {
    serve((url) =>
      url === '/api/v2/mail-setups/s1'
        ? ok({
            ...ACTIVE,
            state: 'expired',
            history: [{ id: 'e1', actor: 'system', created_at: '2027-01-31T00:00:00Z', after: { event: 'expired', kept_looser: ['daily_cap', 'approvers', 'owner_handles', 'who_can_ok'] } }],
          })
        : undefined,
    );
    show(<MailSetupCard id="s1" />);
    fireEvent.click(await screen.findByRole('button', { name: 'History' }));
    const history = await screen.findByRole('dialog', { name: 'History' });
    expect((await within(history).findByRole('listitem')).textContent).toContain(
      'Kept tighter: Daily cap (bot). Approval settings left in place: Approvers, Handled by their owner, Who can OK.',
    );
  });
});

describe('Current setup', () => {
  it('lists the active setup with who confirmed it, what it set, History and Revoke; Revoke names what it left', async () => {
    let list = [ACTIVE];
    serve((url, method) => {
      if (url === '/api/v2/bots/outreach/mail-setups') return ok({ setups: list });
      if (url === '/api/v2/mail-setups/s1/revoke' && method === 'POST') {
        list = [];
        return ok({ ...ACTIVE, state: 'revoked', ended_by: 'human:ana', result: { restored: ['access', 'what', 'to'], kept_looser: ['approvers'], changed_since: ['daily_cap'] } });
      }
      if (url === '/api/v2/mail-setups/s1')
        return ok({
          ...ACTIVE,
          history: [
            { id: 'e1', actor: 'bot:botops', created_at: '2026-12-21T10:00:00Z', after: { event: 'proposed' } },
            { id: 'e2', actor: 'human:ana', created_at: '2026-12-21T11:00:00Z', after: { event: 'confirmed' } },
            { id: 'e3', actor: 'system', created_at: '2026-12-21T11:00:00Z', after: { event: 'applied' } },
          ],
        });
      return undefined;
    });
    show(<CurrentSetup bot="outreach" />);
    const line = (await screen.findByText('Mail setup')).closest('.fact')!;
    expect(line.textContent).toContain('sales@acme.example. Confirmed by Ana on 21 Dec 2026, prepared by Agent Ops. Ends 31 Jan 2027, or when it is revoked.');
    expect(line.textContent).toContain('Mailbox access: Read and write · What it may send: Replies and new · To: Known addresses · 20 a day');

    fireEvent.click(within(line as HTMLElement).getByRole('button', { name: 'History' }));
    const history = await screen.findByRole('dialog', { name: 'History' });
    await waitFor(() => expect(within(history).getAllByRole('listitem')).toHaveLength(3));
    expect(history.textContent).toContain('Prepared by Agent Ops');
    expect(history.textContent).toContain('Confirmed by Ana');
    fireEvent.keyDown(history, { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('dialog', { name: 'History' })).toBeNull());

    fireEvent.click(within(line as HTMLElement).getByRole('button', { name: 'Revoke' }));
    const dialog = await screen.findByRole('dialog', { name: "Revoke Outreach's setup for sales@acme.example?" });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Revoke' }));
    const done = await within(dialog).findByRole('status');
    expect(done.textContent).toBe('Revoked. Put back: Mailbox access, What it may send, To. Left as changed since: Daily cap (bot). Approval settings left in place: Approvers.');
    // The list reads again and the setup leaves it; what Revoke did stays on screen until Done.
    await waitFor(() => expect(screen.queryByText('Mail setup')).toBeNull());
    expect(screen.getByRole('dialog', { name: "Revoke Outreach's setup for sales@acme.example?" }).textContent).toContain('Left as changed since: Daily cap (bot).');
    fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Done' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(sent.map((s) => s.url)).toEqual(['/api/v2/mail-setups/s1/revoke']);
  });

  it('on a mailbox page finds a setup that grants no access, and keeps what Revoke did on screen until Done', async () => {
    const policyOnly: MailSetup = { ...ACTIVE, lines: [{ setting: 'daily_cap', before: 50, after: 20 }], parts: [{ part: 'policy', who_can: 'an admin', confirmed_by: 'human:ana' }] };
    let list = [policyOnly];
    serve((url, method) => {
      if (url === '/api/v2/mailboxes/mb1/mail-setups') return ok({ setups: list });
      if (url === '/api/v2/mail-setups/s1/revoke' && method === 'POST') {
        list = [];
        return ok({ ...policyOnly, state: 'revoked', ended_by: 'human:ana', result: { restored: ['daily_cap'], kept_looser: [], changed_since: [] } });
      }
      return undefined;
    });
    show(<CurrentSetup mailbox="mb1" />);
    const line = (await screen.findByText("Outreach's setup")).closest('.fact')!;
    expect(line.textContent).toContain('20 a day');
    fireEvent.click(within(line as HTMLElement).getByRole('button', { name: 'Revoke' }));
    const dialog = await screen.findByRole('dialog');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Revoke' }));
    await within(dialog).findByRole('status');
    await waitFor(() => expect(screen.queryByText("Outreach's setup")).toBeNull());
    expect(screen.getByRole('status').textContent).toBe('Revoked. Put back: Daily cap (bot).');
  });
});
