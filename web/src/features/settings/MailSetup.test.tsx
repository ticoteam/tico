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
  return render(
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
  may_confirm: true,
  may_decline: true,
};
const confirmedBy = (who: string) => PROPOSED.parts.map((p) => ({ ...p, confirmed_by: who }));
const ACTIVE: MailSetup = { ...PROPOSED, state: 'active', parts: confirmedBy('human:ana'), applied_at: '2026-12-21T11:00:00Z', may_confirm: false, may_decline: false };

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
      ['Daily cap (agent)', '50 → 20'],
    ] as const) {
      const step = within(card).getByText(title).closest('li')!;
      expect(step.textContent).toContain(detail);
    }
    expect(card.textContent).toContain('Kept as they are: 2 sends waiting to send, 1 blocked recipient, Never rules above the agent.');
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

  it('a card its reader cannot load says why in one line, the same for one that is gone as for one that is not theirs', async () => {
    const GONE = 'You can’t open this setup, or it no longer exists.';
    for (const status of [404, 403]) {
      queryClient.removeQueries({ queryKey: ['settings'] });
      serve((url) => (url === '/api/v2/mail-setups/s1' ? { status, body: { error: { code: 'x', detail: 'Setup of sales@acme.example' } } } : undefined));
      const view = show(<MailSetupCard id="s1" />);
      expect((await screen.findByText(GONE)).textContent).toBe(GONE);
      expect(document.body.textContent).not.toContain('sales@acme.example');
      expect(screen.queryByRole('button')).toBeNull();
      view.unmount();
    }
  });

  it('a card that did not load for now says so, not that it is gone', async () => {
    serve((url) => (url === '/api/v2/mail-setups/s1' ? { status: 500, body: { error: { code: 'internal', detail: 'Broken' } } } : undefined));
    show(<MailSetupCard id="s1" />);
    expect(await screen.findByText(/^This mail setup didn't load/)).toBeTruthy();
    expect(screen.queryByText(/no longer exists/)).toBeNull();
  });

  it('a card its reader may not confirm has no Confirm and says who can', async () => {
    serve((url) => (url === '/api/v2/mail-setups/s1' ? ok({ ...PROPOSED, may_confirm: false, may_decline: false }) : undefined));
    show(<MailSetupCard id="s1" />);
    const card = await screen.findByRole('region', { name: 'Tico asks first' });
    expect(card.textContent).toContain('You can’t confirm this one. Still to confirm: mailbox access, by an admin; sending, by an admin who manages outreach.');
    expect(within(card).queryByRole('button')).toBeNull();
  });

  it('someone who may confirm only a part another person confirmed has just Decline, and is not told they confirmed it', async () => {
    const parts = [{ ...PROPOSED.parts[0]!, confirmed_by: 'human:ana' }, PROPOSED.parts[1]!];
    serve((url) => (url === '/api/v2/mail-setups/s1' ? ok({ ...PROPOSED, parts, may_confirm: false, may_decline: true }) : undefined));
    show(<MailSetupCard id="s1" />);
    const card = await screen.findByRole('region', { name: 'Tico asks first' });
    expect(card.textContent).toContain('Nothing here is left for you to confirm. mailbox access confirmed by Ana. Still to confirm: sending, by an admin who manages outreach.');
    expect(card.textContent).not.toContain('Your part');
    expect(within(card).getAllByRole('button').map((b) => b.textContent)).toEqual(['Decline']);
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
    expect(step.textContent).toContain('Saved for this agent: Ask first → On its own');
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
});

describe('Current setup', () => {
  it.each([{ entries: [] }, { entries: ['sales@acme.example'] }])('shows the same address note on the card and in history (%j)', async ({ entries }) => {
    const setup: MailSetup = {
      ...PROPOSED,
      content_sha256: undefined,
      may_confirm: false,
      may_decline: false,
      lines: [
        { setting: 'blocked_recipients', before_hidden: true, after: entries },
        { setting: 'owner_handles', before_hidden: true, after: entries },
      ],
      history: [{ id: 'e1', actor: 'bot:botops', created_at: PROPOSED.created_at, after: { event: 'proposed' } }],
    };
    serve((url) => {
      if (url === '/api/v2/bots/outreach/mail-setups') return ok({ setups: [setup] });
      if (url === '/api/v2/mail-setups/s1') return ok(setup);
      return undefined;
    });
    show(<><MailSetupCard id="s1" /><CurrentSetup bot="outreach" /></>);
    const card = await screen.findByRole('region', { name: 'Tico asks first' });
    const notice = 'Addresses already on the list are not shown.';
    expect(within(card).getAllByText(new RegExp(notice))).toHaveLength(2);
    expect(card.textContent).not.toMatch(/None|Not set|→/);
    fireEvent.click(await screen.findByRole('button', { name: 'History' }));
    const history = await screen.findByRole('dialog', { name: 'History' });
    expect(within(history).getByText(notice)).toBeTruthy();
  });

  it('lists the active setup with who confirmed it, what it set, History and Revoke; Revoke names what it left', async () => {
    let list = [ACTIVE];
    serve((url, method) => {
      if (url === '/api/v2/bots/outreach/mail-setups') return ok({ setups: list });
      if (url === '/api/v2/mail-setups/s1/revoke' && method === 'POST') {
        list = [];
        return ok({ ...ACTIVE, state: 'revoked', ended_by: 'human:ana', result: { restored: ['access', 'what', 'to'], kept_looser: [], changed_since: ['daily_cap'] } });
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
    expect(done.textContent).toBe('Revoked. Put back: Mailbox access, What it may send, To. Left as changed since: Daily cap (agent).');
    // The list reads again and the setup leaves it; what Revoke did stays on screen until Done.
    await waitFor(() => expect(screen.queryByText('Mail setup')).toBeNull());
    expect(screen.getByRole('dialog', { name: "Revoke Outreach's setup for sales@acme.example?" }).textContent).toContain('Left as changed since: Daily cap (agent).');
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
    expect(screen.getByRole('status').textContent).toBe('Revoked. Put back: Daily cap (agent).');
  });

  /* A waiting setup's line on Outreach's Settings: `decide` answers the click; the list then holds what it left. */
  const waiting = async (setup: MailSetup, decide: () => Reply, left: MailSetup[] = []) => {
    let list = [setup];
    serve((url, method) => {
      if (url === '/api/v2/bots/outreach/mail-setups') return ok({ setups: list });
      if (method === 'POST') {
        const r = decide();
        if (r.status === 200) list = left;
        return r;
      }
      return undefined;
    });
    show(<CurrentSetup bot="outreach" />);
    return (await screen.findByText('Mail setup')).closest<HTMLElement>('.fact')!;
  };

  it('a waiting setup has Confirm and Decline on its line, says each value before and after, and Confirm sends the hash it showed', async () => {
    const line = await waiting(PROPOSED, () => ok(ACTIVE), [ACTIVE]);
    expect(line.textContent).toContain('Mailbox access: None → Read and write · What it may send: Replies only → Replies and new · To: Anyone → Known addresses · Daily cap (agent): 50 → 20');
    expect(line.textContent).toContain('Kept as they are: 2 sends waiting to send, 1 blocked recipient, Never rules above the agent.');
    expect(line.textContent).toContain('Ends 31 Jan 2027, or when it is revoked.');
    expect(line.textContent).toContain("Prepared by Agent Ops at Ana's request.");
    expect(within(line).getByRole('button', { name: 'Decline' })).toBeTruthy();
    fireEvent.click(within(line).getByRole('button', { name: 'Confirm' }));
    await waitFor(() => expect(screen.getByText('Mail setup').closest('.fact')!.textContent).toContain('Confirmed by Ana on 21 Dec 2026'));
    expect(sent).toEqual([{ url: '/api/v2/mail-setups/s1/confirm', method: 'POST', body: { content_sha256: 'abc123' } }]);
    expect(screen.queryByRole('button', { name: 'Confirm' })).toBeNull();
  });

  it('says on the line what a setting above the bot keeps, before the confirm', async () => {
    const line = await waiting(
      { ...PROPOSED, never_stays: true, kept: { ...PROPOSED.kept, never: 'company' }, lines: [{ setting: 'mode', before: 'never', after: 'never' }], policy: { mode: { before: 'ask_first', after: 'on_their_own' } } },
      () => ok(ACTIVE),
    );
    expect(line.textContent).toContain('Sending: Never → Never. Saved for this agent: Ask first → On its own');
    expect(line.textContent).toContain('A Never set by the company wins over this setup.');
  });

  it('Decline on the line is said once the setup leaves the list', async () => {
    const line = await waiting(PROPOSED, () => ok({ ...PROPOSED, state: 'declined', ended_by: 'human:ana' }));
    fireEvent.click(within(line).getByRole('button', { name: 'Decline' }));
    expect((await screen.findByRole('status', { name: 'Mail setup' })).textContent).toBe('sales@acme.example: Declined by Ana. Nothing changed.');
    expect(sent.map((s) => s.url)).toEqual(['/api/v2/mail-setups/s1/decline']);
    expect(screen.queryByRole('button', { name: 'Decline' })).toBeNull();
  });

  it('a value that failed as it applied is said once the setup leaves the list', async () => {
    const line = await waiting(PROPOSED, () => ok({ ...PROPOSED, state: 'failed', result: { value: 'policy', why: 'Invalid daily_cap' } }));
    fireEvent.click(within(line).getByRole('button', { name: 'Confirm' }));
    expect((await screen.findByRole('status', { name: 'Mail setup' })).textContent).toBe('sales@acme.example: Not applied: sending failed (Invalid daily_cap). Nothing changed.');
  });

  it('a refused click is said on the line, which keeps its buttons', async () => {
    const line = await waiting(PROPOSED, () => ({ status: 409, body: { error: { code: 'changed', detail: 'This setup changed; read it again' } } }));
    fireEvent.click(within(line).getByRole('button', { name: 'Confirm' }));
    expect((await within(line).findByRole('alert')).textContent).toContain('This setup changed; read it again');
    expect(within(line).getByRole('button', { name: 'Confirm' })).toBeTruthy();
  });

  it('a reader who may not confirm the waiting setup has neither button, and reads who can', async () => {
    const line = await waiting({ ...PROPOSED, may_confirm: false, may_decline: false }, () => ok(ACTIVE));
    expect(within(line).getAllByRole('button').map((b) => b.textContent)).toEqual(['History']);
    expect(line.textContent).toContain('Still to confirm: mailbox access, by an admin');
  });
});
