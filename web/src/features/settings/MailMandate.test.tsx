// An owner's mandate on screen (MailMandate.tsx): the card says every limit and sends the hash it showed; the bot's and
// the mailbox's pages show it with its uses and Revoke; a setup made under it says so and never that anyone confirmed
// it. Made-up people and mailboxes on acme.example only.
import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { fireEvent, render, screen, within } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ActionsRoot } from '@/actions';
import { run } from '@/actions/run';
import { queryClient } from '@/data';
import { Toasts } from '@/kit/Toast';
import { limitWord, MailMandateCard } from './MailMandate';
import { CurrentSetup, MailSetupCard } from './MailSetup';
import type { MailMandate, MailSetup } from './queries';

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

const DRAFT: MailMandate = {
  id: 'm1',
  state: 'draft',
  agent: 'botops',
  bot: 'outreach',
  mailbox: 'ana@acme.example',
  content_sha256: 'abc123',
  limits: [
    { setting: 'access', limit: 'read_write' },
    { setting: 'mode', limit: 'ask_first' },
    { setting: 'what', limit: 'replies_and_new' },
    { setting: 'to', limit: 'known_addresses' },
    { setting: 'daily_cap', limit: 20 },
  ],
  expires_at: '2027-01-21T00:00:00Z',
  drafted_by: 'bot:botops',
  requested_by: 'human:ben',
  parts: [
    { part: 'access', who_can: 'Ana', signed_by: null, signed_at: null },
    { part: 'policy', who_can: 'an admin who manages outreach', signed_by: null, signed_at: null },
  ],
  may_sign: true,
  may_decline: true,
  may_revoke: false,
  uses: [],
  uses_total: 0,
  signed_at: null,
  ended_at: null,
  ended_by: null,
  result: null,
  created_at: '2026-12-22T10:00:00Z',
};
const ACTIVE: MailMandate = {
  ...DRAFT,
  state: 'active',
  may_sign: false,
  may_decline: false,
  may_revoke: true,
  signed_at: '2026-12-22T11:00:00Z',
  parts: DRAFT.parts.map((p) => ({ ...p, signed_by: 'human:ana', signed_at: '2026-12-22T11:00:00Z' })),
  uses: [{ setup: 's1', at: '2026-12-22T12:00:00Z', asked_by: 'human:ana', state: 'active' }],
  uses_total: 1,
};
const SETUP: MailSetup = {
  id: 's1',
  state: 'active',
  bot: 'outreach',
  mailbox: 'ana@acme.example',
  mailbox_kind: 'personal',
  content_sha256: 'def456',
  lines: [{ setting: 'daily_cap', before: 50, after: 20 }],
  loosens: [],
  never_stays: false,
  ends_at: null,
  prepared_by: 'bot:botops',
  requested_by: 'human:ana',
  parts: [{ part: 'policy', who_can: 'a person who manages outreach', confirmed_by: null }],
  may_confirm: false,
  may_decline: false,
  kept: { waiting_sends: 0, blocked_recipients: 0, never: null },
  expires_at: '2026-12-29T00:00:00Z',
  applied_at: '2026-12-22T12:00:00Z',
  ended_at: null,
  ended_by: null,
  mandate: { id: 'm1', signers: { access: 'human:ana', policy: 'human:ana' }, expires_at: '2027-01-21T00:00:00Z' },
  result: null,
  created_at: '2026-12-22T12:00:00Z',
};

beforeEach(() => {
  sent = [];
  queryClient.clear();
  queryClient.setQueryData(['directory'], { actors: ACTORS, byId: Object.fromEntries(ACTORS.map((a) => [a.id, a])) });
});
afterEach(() => {
  vi.unstubAllGlobals();
});

describe('the mandate card', () => {
  it('shows every limit and the end date, and Give mandate sends the hash it showed', async () => {
    let answer = DRAFT;
    serve((url, method) => {
      if (method === 'POST') answer = ACTIVE;
      return url.startsWith('/api/v2/mail-mandates/m1') ? ok(answer) : undefined;
    });
    show(<MailMandateCard id="m1" />);
    const card = await screen.findByRole('region', { name: 'Tico asks first' });
    for (const l of DRAFT.limits) expect(card.textContent).toContain(limitWord(l));
    expect(card.textContent).toContain('21 Jan 2027');
    expect(card.textContent).toContain("at Ben's request");
    fireEvent.click(within(card).getByRole('button', { name: 'Give mandate' }));
    await screen.findByRole('button', { name: 'Revoke' });
    expect(sent).toEqual([{ url: '/api/v2/mail-mandates/m1/sign', method: 'POST', body: { content_sha256: 'abc123' } }]);
  });

  it('says a refusal on the card, and a half-signed one names who is left', async () => {
    const half = { ...DRAFT, parts: [{ ...DRAFT.parts[0]!, signed_by: 'human:ana' }, DRAFT.parts[1]!] };
    serve((_url, method) => (method === 'POST' ? { status: 403, body: { error: { code: 'forbidden', detail: 'Only an admin may sign this mandate' } } } : ok(half)));
    show(<MailMandateCard id="m1" />);
    fireEvent.click(await screen.findByRole('button', { name: 'Give mandate' }));
    expect((await screen.findByRole('alert')).textContent).toBe('Only an admin may sign this mandate');
    expect(screen.getByRole('region', { name: 'Tico asks first' }).textContent).toContain('sending, by an admin who manages outreach');
  });

  it('offers only what is its reader’s, and says one line when they may not open it', async () => {
    serve((url) => (url.endsWith('/m1') ? ok({ ...DRAFT, may_sign: false }) : { status: 404, body: { error: { code: 'not_found', detail: 'Mandate not found' } } }));
    show(
      <>
        <MailMandateCard id="m1" />
        <MailMandateCard id="m2" />
      </>,
    );
    await screen.findByRole('button', { name: 'Decline' });
    expect(screen.queryByRole('button', { name: 'Give mandate' })).toBeNull();
    expect(await screen.findByText(/^You can’t open this mandate/)).toBeTruthy();
  });

  it('is never signed, declined or revoked by Tico', async () => {
    serve(() => ok(DRAFT));
    for (const [id, input] of [
      ['settings.signMailMandate', { mandate: 'm1', sha: 'abc123' }],
      ['settings.declineMailMandate', { mandate: 'm1' }],
      ['settings.revokeMailMandate', { mandate: 'm1' }],
    ] as const) {
      expect((await run(id, input, { via: 'tico' })).ok).toBe(false);
    }
    expect(sent).toEqual([]);
  });
});

describe('on the bot and mailbox pages', () => {
  it.each([
    ['bots/outreach', <CurrentSetup key="b" bot="outreach" />],
    ['mailboxes/mb1', <CurrentSetup key="m" mailbox="mb1" />],
  ])('%s shows its limits, uses and Revoke, and its setup as made under it', async (at, page) => {
    serve((url, method) => {
      if (url === `/api/v2/${at}/mail-mandates`) return ok({ mandates: [ACTIVE] });
      if (url === `/api/v2/${at}/mail-setups`) return ok({ setups: [SETUP] });
      return method === 'POST' ? ok({ ...ACTIVE, state: 'revoked', ended_by: 'human:ana' }) : undefined;
    });
    show(page);
    const line = (await screen.findByText(/Used once, last on 22 Dec 2026/)).closest<HTMLElement>('.setup-line')!;
    expect(line.textContent).toContain('Daily cap (agent): Up to 20 a day');
    const setup = (await screen.findByText(/under Ana's mandate/)).closest<HTMLElement>('.setup-line')!;
    expect(setup.textContent).not.toContain('Confirmed');
    expect(setup.textContent).toContain('Ends 21 Jan 2027');
    fireEvent.click(within(line).getByRole('button', { name: 'Revoke' }));
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Revoke' }));
    await vi.waitFor(() => expect(sent.map((s) => s.url)).toEqual(['/api/v2/mail-mandates/m1/revoke']));
  });
});

it('the notice of a use shows each setting before and after, with Revoke', async () => {
  serve((url) => (url === '/api/v2/mail-setups/s1' ? ok(SETUP) : undefined));
  show(<MailSetupCard id="s1" />);
  await screen.findByText('50 → 20');
  fireEvent.click(screen.getByRole('button', { name: 'Revoke' }));
  expect((await screen.findByRole('dialog')).textContent).toContain('The mandate it was made under ends too.');
});
