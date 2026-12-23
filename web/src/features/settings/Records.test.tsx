import { QueryClientProvider } from '@tanstack/react-query';
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from '@tanstack/react-router';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { ActionsRoot } from '@/actions';
import { run } from '@/actions/run';
import { queryClient } from '@/data';
import { Toasts } from '@/kit/Toast';
import { accessQuery, billingQuery, changelogQuery, directorySyncQuery, healthQuery, humansQuery, type AccessView } from './queries';
import { SettingsPage } from './SettingsPage';

vi.mock('@/search', () => ({ SearchDialog: () => null }));
vi.mock('@/tico/dot', () => ({ Dot: () => null, dot: { set: vi.fn(() => () => {}), clear: vi.fn(), el: () => null } }));

type Reply = { status: number; body: unknown };
let sent: { url: string; method: string; body: unknown }[] = [];
let read: string[] = [];
/** Anything `reply` leaves (undefined) answers 200 with {}. */
function serve(reply: (url: string, method: string) => Reply | undefined = () => undefined) {
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET';
    if (method === 'GET') read.push(String(url));
    else sent.push({ url: String(url), method, body: typeof init?.body === 'string' ? JSON.parse(init.body) : init?.body });
    const r = reply(String(url), method) ?? ok({});
    return new Response(JSON.stringify(r.body), { status: r.status, headers: { 'Content-Type': 'application/json' } });
  });
}

function show(node: ReactNode, at: string) {
  const root = createRootRoute({
    component: () => (
      <>
        <ActionsRoot dot={() => null} fold={() => {}} />
        {node}
      </>
    ),
  });
  const router = createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: [at] }) });
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
      <Toasts />
    </QueryClientProvider>,
  );
  return router;
}
const ok = (body: unknown): Reply => ({ status: 200, body });

async function pick(box: HTMLElement, name: RegExp) {
  fireEvent.click(box);
  const option = await screen.findByRole('option', { name });
  fireEvent.pointerDown(option, { pointerType: 'mouse' });
  fireEvent.click(option);
}

const LIST = { can_add: false, can_review: false, current_version: '0.0.1', drafts: [], next_offset: null, unread_count: 0 };

beforeAll(() => {
  queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false } });
});
beforeEach(() => {
  sent = [];
  read = [];
  queryClient.clear();
  queryClient.setQueryData(['me'], { id: 'human:p1', email: 'ana@example.test', role: 'owner', slug: null });
  queryClient.setQueryData(['directory'], { actors: [], byId: {} });
  queryClient.setQueryData(['config'], { company_name: 'Sample Co', owner_email: 'owner@example.test', version: '0.0.1', app_name: 'Tico', public_url: '' });
});
afterEach(() => vi.unstubAllGlobals());

describe('Settings › Changelog @s1068', () => {
  const entry = (id: string, version: string, more: Record<string, unknown> = {}) => ({
    id,
    version,
    title: `Change ${id}`,
    area: 'tasks',
    bullets: [],
    kind: 'product',
    shipped_at: '2026-03-04T00:00:00Z',
    unread: false,
    ...more,
  });

  it('groups the product updates by version, newest first; a version with unread updates is New and they are read', async () => {
    serve();
    queryClient.setQueryData(changelogQuery.queryKey, {
      ...LIST,
      unread_count: 1,
      entries: [entry('e1', '0.0.2', { unread: true }), entry('e2', '0.0.2', { area: 'fix' }), entry('e3', '0.0.1')],
    } as never);
    show(<SettingsPage section="changelog" />, '/settings/changelog');
    const newest = await screen.findByRole('region', { name: '0.0.2' });
    expect(within(newest).getByText('Change e1')).toBeTruthy();
    expect(within(newest).getByText('Fixed')).toBeTruthy();
    expect(within(newest).getByText('New')).toBeTruthy();
    expect(within(newest).getByText(/^Mar 4/)).toBeTruthy(); // with its year once that is over
    const older = screen.getByRole('region', { name: '0.0.1' });
    expect(within(older).getByText('Change e3')).toBeTruthy();
    expect(within(older).queryByText('New')).toBeNull();
    expect(newest.compareDocumentPosition(older) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    await waitFor(() => expect(sent.at(-1)).toMatchObject({ url: '/api/v2/changelog/read', method: 'POST', body: { ids: ['e1'] } }));
  });

  it('Load older reads the next page and adds its versions', async () => {
    serve((url) => (url.includes('offset=60') ? ok({ ...LIST, entries: [entry('e9', '0.0.0')] }) : undefined));
    queryClient.setQueryData(changelogQuery.queryKey, { ...LIST, next_offset: 60, entries: [entry('e1', '0.0.2')] } as never);
    show(<SettingsPage section="changelog" />, '/settings/changelog');
    fireEvent.click(await screen.findByRole('button', { name: 'Load older' }));
    expect(await screen.findByRole('region', { name: '0.0.0' })).toBeTruthy();
    expect(read.some((u) => u.includes('/api/v2/changelog?kind=product&limit=60&offset=60'))).toBe(true);
    expect(screen.queryByRole('button', { name: 'Load older' })).toBeNull();
  });

  it('empty, it is one quiet line; Add update in its head publishes a title and its bullets @s1120', async () => {
    serve();
    queryClient.setQueryData(changelogQuery.queryKey, { ...LIST, can_add: true, entries: [] });
    show(<SettingsPage section="changelog" />, '/settings/changelog');
    const log = await screen.findByRole('region', { name: 'Changelog' });
    expect(log.textContent).toContain('No changes yet');
    expect(document.querySelector('.empty')).toBeNull();
    const add = log.querySelector('.stage-head')?.querySelector('[aria-label="Add update"]') as HTMLElement;
    fireEvent.click(add);
    const dlg = await screen.findByRole('dialog', { name: 'Product update' });
    const publish = within(dlg).getByRole('button', { name: 'Publish' });
    expect(publish.hasAttribute('disabled')).toBe(true);
    fireEvent.change(within(dlg).getByLabelText('Title'), { target: { value: 'Calls on the phone' } });
    fireEvent.change(within(dlg).getByLabelText('Bullets, one a line'), { target: { value: '- Ring on the phone\n- Answer from the lock screen' } });
    fireEvent.click(publish);
    await waitFor(() =>
      expect(sent.at(-1)).toMatchObject({
        url: '/api/changelog',
        method: 'POST',
        body: { title: 'Calls on the phone', bullets: ['Ring on the phone', 'Answer from the lock screen'] },
      }),
    );
    // It cannot be taken back, so only the person publishes one.
    sent = [];
    expect(await run('settings.productUpdate', { title: 'New', bullets: ['A line'] }, { via: 'tico' })).toMatchObject({ ok: false, error: 'not_allowed' });
    expect(sent).toHaveLength(0);
  });
});

describe('Settings › Health @s1082', () => {
  it('links both credential sources when model sign-ins are rejected', async () => {
    const health = {
      checks: [{
        id: 'models', label: 'Models', status: 'bad', summary: 'Sign-in rejected',
        fixes: [
          { label: 'Open Keys', href: '#/tools/keys?show=credentials' },
          { label: 'Open Computer on Studio', href: '#/bot/alpha/computer' },
        ],
      }],
    };
    serve((url) => url === '/api/v2/health' ? ok(health) : undefined);
    show(<SettingsPage section="status" statusView="health" />, '/settings/status');
    const models = within(await screen.findByTitle('Models'));
    expect(models.getByRole('link', { name: 'Open Keys' }).getAttribute('href')).toBe('/library/tools');
    expect(models.getByRole('link', { name: 'Open Computer on Studio' }).getAttribute('href')).toBe('/team/alpha?tab=computer');
  });

  it('splits Needs a look from Fine with the checked time, links a fix and a stuck agent, and Check now reads again', async () => {
    const HEALTH = {
      checked: new Date().toISOString(),
      attention: 1,
      checks: [
        { id: 'db', label: 'Database', status: 'ok', summary: 'Answers in 12 ms' },
        { id: 'mail', label: 'Mail', status: 'bad', summary: 'Nothing received today', fixes: [{ label: 'Read how', href: 'https://example.test/mail' }] },
      ],
      stuck: [{ bot: 'alpha', name: 'Alpha Agent', reason: 'no_computer', why: 'No computer is online' }],
    };
    serve((url) => (url === '/api/v2/health' ? ok(HEALTH) : undefined));
    queryClient.setQueryData(healthQuery.queryKey, HEALTH as never);
    show(<SettingsPage section="status" statusView="health" />, '/settings/status');
    const bad = await screen.findByRole('region', { name: 'Needs a look' });
    const mail = within(bad).getByTitle('Mail');
    expect(mail.className).toContain('is-bad');
    expect(within(mail).getByText('Broken')).toBeTruthy();
    expect(within(mail).getByRole('link', { name: 'Read how' }).getAttribute('href')).toBe('https://example.test/mail');
    expect(within(bad).getByText(/^Checked /)).toBeTruthy();
    expect(within(within(screen.getByRole('region', { name: 'Fine' })).getByTitle('Database')).getByText('Fine')).toBeTruthy();
    const stuck = screen.getByRole('region', { name: 'Stuck agents' });
    expect(within(stuck).getByRole('link', { name: /Alpha Agent/ }).getAttribute('href')).toBe('/team/alpha');
    read = [];
    fireEvent.click(screen.getByRole('button', { name: 'Check now' }));
    await waitFor(() => expect(read).toContain('/api/v2/health'));
  });

  it("lists each bot's session worktrees on each computer with their size, small ones included", async () => {
    const GB = 1024 ** 3;
    const health = {
      checks: [],
      computers: [
        {
          id: 'r1',
          label: 'QA box',
          disk: {
            total_bytes: 157 * GB,
            free_bytes: 3 * GB,
            session_worktrees: [
              { bot: 'qa', name: 'Acme QA', count: 68, bytes: 102 * GB },
              { bot: 'dev', name: 'Dev', count: 2, bytes: 1.5 * GB },
            ],
          },
        },
        { id: 'r2', label: 'Spare', disk: { total_bytes: 100 * GB, free_bytes: 90 * GB } },
      ],
    };
    serve((url) => (url === '/api/v2/health' ? ok(health) : undefined));
    show(<SettingsPage section="status" statusView="health" />, '/settings/status');
    const region = await screen.findByRole('region', { name: 'Session worktrees' });
    expect(within(region).getByTitle('Acme QA on QA box').textContent).toContain('68 worktrees, 102.0 GB');
    expect(within(region).getByTitle('Dev on QA box').textContent).toContain('2 worktrees, 1.5 GB');
    expect(within(region).queryByText(/Spare/)).toBeNull();
  });

  it('shows the plain Rules block above live checks with an Access & Budgets link and revision-checked Only if edit', async () => {
    const health = { checks: [{ id: 'db', label: 'Database', status: 'ok', summary: 'Fine' }] };
    const healthMon = {
      on: 'system:health',
      truncated: false,
      groups: [
        {
          level: 'system',
          monitors: [
            {
              id: 'sys_health',
              name: 'Health',
              status: 'active',
              revision: 3,
              ask: 'Is this a real issue?',
              do: 'file',
              on_kind: 'system',
              can_edit: true,
            },
          ],
        },
      ],
    };
    serve((url, method) => {
      if (url === '/api/v2/health') return ok(health);
      if (method === 'GET' && url.includes('/api/v2/monitors?on=system%3Ahealth')) return ok(healthMon);
      if (method === 'POST' && url.includes('/api/v2/monitors/system%3Ahealth')) return ok({ ...healthMon.groups[0]!.monitors[0], revision: 4, ask: 'Only page on real outages' });
      return undefined;
    });
    show(<SettingsPage section="status" statusView="health" />, '/settings/status');
    const rulesSec = await screen.findByRole('region', { name: 'Rules' });
    expect(within(rulesSec).getByText('On a health warning → Create task for Agent Ops')).toBeTruthy();
    expect(await within(rulesSec).findByText('Is this a real issue?')).toBeTruthy();
    expect(within(rulesSec).getByRole('link', { name: 'Access & Budgets' }).getAttribute('href')).toBe('/permissions?tab=caps');

    fireEvent.click(within(rulesSec).getByRole('button', { name: 'Edit rule' }));
    fireEvent.change(within(rulesSec).getByRole('textbox', { name: 'Only if' }), { target: { value: 'Only page on real outages' } });
    fireEvent.click(within(rulesSec).getByRole('button', { name: 'Save' }));
    await waitFor(() =>
      expect(sent.at(-1)).toMatchObject({
        url: '/api/v2/monitors/system%3Ahealth',
        method: 'POST',
        body: { monitor_id: 'sys_health', revision: 3, ask: 'Only page on real outages', do: 'file' },
      }),
    );
  });

  it('locks revision at edit start, surfaces 409 intervening edits without overwriting, and shows Paused for intentional queue waits', async () => {
    let rev = 3;
    let savedAsk = 'Original question';
    const health = {
      checks: [
        { id: 'queue', label: 'Queue', status: 'info', summary: 'Work is waiting on purpose' },
        { id: 'idle', label: 'Idle check', status: 'resting', summary: 'Quiet' },
      ],
    };
    const makeMon = () => ({
      on: 'system:health',
      truncated: false,
      groups: [
        {
          level: 'system',
          monitors: [{ id: 'sys_health', name: 'Health', status: 'active', revision: rev, ask: savedAsk, do: 'file', on_kind: 'system', can_edit: true }],
        },
      ],
    });
    serve((url, method) => {
      if (url === '/api/v2/health') return ok(health);
      if (method === 'GET' && url.includes('/api/v2/monitors?on=system%3Ahealth')) return ok(makeMon());
      if (method === 'POST' && url.includes('/api/v2/monitors/system%3Ahealth')) {
        return { status: 409, body: { error: { code: 'conflict', detail: 'Changed by someone else' } } };
      }
      return undefined;
    });
    show(<SettingsPage section="status" statusView="health" />, '/settings/status');

    // Queue waiting on purpose renders Paused and resting renders Fine/Paused (never is-bad)
    const queueRow = await screen.findByTitle('Queue');
    expect(within(queueRow).getByText('Paused')).toBeTruthy();
    expect(queueRow.className).not.toContain('is-bad');
    const idleRow = screen.getByTitle('Idle check');
    expect(idleRow.className).not.toContain('is-bad');

    // Open edit at rev 3, then simulate intervening update to rev 4 before saving
    const rulesSec = await screen.findByRole('region', { name: 'Rules' });
    fireEvent.click(within(rulesSec).getByRole('button', { name: 'Edit rule' }));
    rev = 4;
    savedAsk = 'Updated by another admin';
    fireEvent.change(within(rulesSec).getByRole('textbox', { name: 'Only if' }), { target: { value: 'My conflicting edit' } });
    fireEvent.click(within(rulesSec).getByRole('button', { name: 'Save' }));

    // Sends locked rev 3, receives 409, and surfaces the intervening edit without clobbering
    await waitFor(() =>
      expect(sent.at(-1)).toMatchObject({
        url: '/api/v2/monitors/system%3Ahealth',
        method: 'POST',
        body: { monitor_id: 'sys_health', revision: 3, ask: 'My conflicting edit', do: 'file' },
      }),
    );
    expect(await within(rulesSec).findByRole('alert')).toHaveProperty('textContent', expect.stringContaining('Updated by another admin'));
  });
});

/* jsdom lays nothing out, so these read the Health row's grid from parts.css and settings.css the way a browser's cascade
   picks it: of the rules whose selector matches, the most specific wins, and the later one on a tie (as desktop.test.tsx does). */
// Read with node's fs: web's types leave node out, and `?raw` CSS is empty under vitest.
const fs = (await import(/* @vite-ignore */ 'node:' + 'fs')) as { readFileSync(file: URL, encoding: 'utf8'): string };
const here = import.meta.url; // not inline: Vite would turn `new URL('…', import.meta.url)` into an asset import
const bare = (css: string) => css.replace(/\/\*[\s\S]*?\*\//g, '');
const block = (at: string) => new RegExp(`@${at}[^{]*\\{(?:[^{}]*\\{[^{}]*\\})*[^{}]*\\}`, 'g');
const PARTS = fs.readFileSync(new URL('../../styles/parts.css', here), 'utf8');
const SETTINGS = fs.readFileSync(new URL('./settings.css', here), 'utf8');
const PAGE_CSS =
  bare(PARTS).replace(block('(?:media|container|supports|keyframes)'), '') + bare(SETTINGS).replace(block('container'), ''); // the fleet's and computers' narrow cards only

/** Drops each `:where(…)`, which counts for nothing, matching its brackets however deep they go. */
function dropWhere(sel: string): string {
  for (let at = sel.indexOf(':where('); at >= 0; at = sel.indexOf(':where(')) {
    let depth = 0;
    let end = at + 6;
    for (; end < sel.length; end++) {
      if (sel[end] === '(') depth++;
      else if (sel[end] === ')' && --depth === 0) break;
    }
    sel = sel.slice(0, at) + sel.slice(end + 1);
  }
  return sel;
}

/** A selector's specificity as one number: ids, then classes, attributes and pseudo-classes, then elements. */
function specificity(sel: string): number {
  const s = dropWhere(sel.replace(/"[^"]*"/g, '""')).replace(/:(?:has|not|is)\(/g, ' (');
  const ids = (s.match(/#[\w-]+/g) ?? []).length;
  const classes = (s.match(/\.[\w-]+|\[[^\]]*\]|:(?!:)[\w-]+/g) ?? []).length;
  const elements = (s.replace(/\[[^\]]*\]/g, '').match(/(?:^|[\s>+~(])[a-z][\w-]*/gi) ?? []).length;
  return ids * 10000 + classes * 100 + elements;
}

const CSS_RULES = PAGE_CSS.split('}')
  .map((r) => r.split('{'))
  .filter((r): r is [string, string] => r.length === 2)
  .flatMap(([sel, body], order) => sel.split(/,(?![^(]*\))/).map((s) => ({ sel: s.trim(), body, order })));

/** The value the two files give `prop` on `el`, or undefined when no rule there sets it. */
function cascaded(el: Element, prop: string): string | undefined {
  const own = new RegExp(`(?:^|;)\\s*${prop.replace(/[-]/g, '\\-')}\\s*:\\s*([^;]+)`);
  let best: { spec: number; order: number; value: string } | undefined;
  for (const r of CSS_RULES) {
    const m = own.exec(r.body);
    if (!m || !el.matches(r.sel)) continue;
    const spec = specificity(r.sel);
    if (!best || spec > best.spec || (spec === best.spec && r.order >= best.order)) best = { spec, order: r.order, value: m[1]!.trim() };
  }
  return best?.value;
}

describe('Settings › Health: wrapping on desktop and phone @s1082', () => {
  const HEALTH = {
    checked: new Date().toISOString(),
    attention: 3,
    checks: [
      { id: 'turns', label: 'Turns', status: 'bad', summary: 'Since 09:12, checkout is on Shared cloud machine', fixes: [{ label: 'Open Shared cloud machine', href: '#/bot/alpha/computer' }] },
      { id: 'mail', label: 'Mail', status: 'bad', summary: 'Nothing received today', fixes: [{ label: 'Read how', href: 'https://example.test/mail' }, { label: 'Open Keys', href: '#/tools/keys' }] },
      { id: 'queue', label: 'Queued work ready', status: 'warn', summary: 'Task waiting for an owner to assign a computer before it can run' },
      { id: 'db', label: 'Database', status: 'ok', summary: 'Answers in 12 ms' },
    ],
  };

  async function rows() {
    serve((url) => (url === '/api/v2/health' ? ok(HEALTH) : undefined));
    queryClient.setQueryData(healthQuery.queryKey, HEALTH as never);
    show(<SettingsPage section="status" statusView="health" />, '/settings/status');
    const bad = await screen.findByRole('region', { name: 'Needs a look' });
    return {
      turns: within(bad).getByTitle('Turns'),
      mail: within(bad).getByTitle('Mail'),
      queue: within(bad).getByTitle('Queued work ready'),
      db: within(screen.getByRole('region', { name: 'Fine' })).getByTitle('Database'),
    };
  }
  const title = (row: HTMLElement) => row.querySelector('.row-title')!;
  const sub = (row: HTMLElement) => row.querySelector('.row-sub')!;
  const fixes = (row: HTMLElement) => row.querySelector('.hl-act')!;
  afterEach(() => delete document.documentElement.dataset.layout);

  it('puts the reason on its own wrapping line under the name and the one fix below it, never beside it', async () => {
    const { turns } = await rows();
    expect(sub(turns).textContent).toBe('Since 09:12, checkout is on Shared cloud machine');
    expect(cascaded(turns, 'grid-template-areas')).toBe('"name word" "sub sub" "fixes fixes"');
    expect(cascaded(turns, '--g')).toBe('minmax(0,1fr) auto');
    expect(cascaded(turns, 'height')).toBe('auto');
    expect(cascaded(title(turns), 'white-space')).toBe('normal');
    expect(cascaded(sub(turns), 'white-space')).toBe('normal');
    expect(cascaded(fixes(turns), 'justify-content')).toBe('flex-start');
    // a computer's name may be 100 characters with no space: the reason and its fix break it rather than overflow
    expect(cascaded(sub(turns), 'overflow-wrap')).toBe('anywhere');
    expect(cascaded(fixes(turns), 'min-width')).toBe('0');
    expect(cascaded(fixes(turns).firstElementChild!, 'overflow-wrap')).toBe('anywhere');
    expect(cascaded(fixes(turns).firstElementChild!, 'max-width')).toBe('100%');
  });

  it('wraps Needs a look rows with no fix button on desktop, while leaving Fine rows on one line', async () => {
    const { mail, queue, db } = await rows();
    expect(cascaded(mail, 'grid-template-areas')).toBe('"name word" "sub sub" "fixes fixes"');
    expect(cascaded(sub(mail), 'white-space')).toBe('normal');
    // Needs a look row without a fix button stacks and wraps both check name and reason (#6939)
    expect(cascaded(queue, 'grid-template-areas')).toBe('"name word" "sub sub"');
    expect(cascaded(queue, '--g')).toBe('minmax(0,1fr) auto');
    expect(cascaded(queue, 'height')).toBe('auto');
    expect(cascaded(title(queue), 'white-space')).toBe('normal');
    expect(cascaded(title(queue), 'overflow-wrap')).toBe('anywhere');
    expect(cascaded(sub(queue), 'white-space')).toBe('normal');
    expect(cascaded(sub(queue), 'overflow-wrap')).toBe('anywhere');
    // Fine row stays on its single line
    expect(cascaded(db, 'grid-template-areas')).toBe('"name sub fixes word"');
    expect(cascaded(db, '--g')).toBe('120px minmax(0,1fr) auto auto');
    expect(cascaded(title(db), 'white-space')).toBe('nowrap');
    expect(cascaded(sub(db), 'white-space')).toBe('nowrap');
  });

  it('on a phone, every row stacks and breaks long unbroken computer names inside the viewport', async () => {
    document.documentElement.dataset.layout = 'cards';
    const { turns, mail, queue, db } = await rows();
    for (const row of [turns, mail]) {
      expect(cascaded(row, 'grid-template-areas')).toBe('"name word" "sub sub" "fixes fixes"');
      expect(cascaded(row, '--g')).toBe('minmax(0,1fr) auto');
      expect(cascaded(title(row), 'white-space')).toBe('normal');
      expect(cascaded(sub(row), 'white-space')).toBe('normal');
      expect(cascaded(sub(row), 'line-height')).toBe('1.35');
      expect(cascaded(sub(row), 'overflow-wrap')).toBe('anywhere');
    }
    expect(cascaded(queue, 'grid-template-areas')).toBe('"name word" "sub sub"');
    expect(cascaded(db, 'grid-template-areas')).toBe('"name word" "sub sub"');
    // long unbroken computer names wrap instead of clipping or pushing the fix button off screen (#6867)
    expect(cascaded(fixes(turns), 'min-width')).toBe('0');
    expect(cascaded(fixes(turns).firstElementChild!, 'overflow-wrap')).toBe('anywhere');
    expect(cascaded(fixes(turns).firstElementChild!, 'max-width')).toBe('100%');
  });

  it("puts a check that can't tell under Needs a look and never says every part is fine", async () => {
    const health = {
      checked: new Date().toISOString(),
      attention: 0,
      unknown: 1,
      checks: [
        { id: 'slack', label: 'Slack', status: 'unknown', summary: 'The Slack service has not reported since 14:02 UTC. Is it running?' },
        { id: 'claimed_oks', label: "OK'd sends", status: 'ok', summary: "Nothing OK'd waits to be sent." },
      ],
    };
    serve((url) => (url === '/api/v2/health' ? ok(health) : undefined));
    queryClient.setQueryData(healthQuery.queryKey, health as never);
    show(<SettingsPage section="status" statusView="health" />, '/settings/status');
    const bad = await screen.findByRole('region', { name: 'Needs a look' });
    expect(within(within(bad).getByTitle('Slack')).getByText("Can't tell")).toBeTruthy();
    expect(screen.queryByRole('region', { name: 'Every part is fine' })).toBeNull();
    expect(within(screen.getByRole('region', { name: 'Fine' })).getByTitle("OK'd sends")).toBeTruthy();
  });
});

describe('Settings › Account', () => {
  it('reads the people list where the server keeps it', async () => {
    const asked: string[] = [];
    vi.stubGlobal('fetch', async (url: string) => {
      asked.push(String(url));
      return new Response(JSON.stringify({ people: [{ id: 'p1', email_digest: true }] }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    });
    expect(await queryClient.fetchQuery(humansQuery)).toEqual([{ id: 'p1', email_digest: true }]);
    expect(asked).toEqual(['/api/humans']);
  });
});

const ACCESS: AccessView = {
  owner: { email: 'owner@example.test', person: 'p1' },
  people: [{ id: 'p1', name: 'Ana Test', email: 'ana@example.test', left: false, owner: true, role: 'admin', sign_in: true }],
  allowed: [],
  allowed_domains: [],
  revision: 1,
  rules: {},
  you: 'owner',
  invites: {},
  invite_email: true,
};

const SYNC = {
  source: 'scim' as const,
  filter: { groups: [], org_units: [], domains: [] },
  interval_minutes: 360,
  mass_leave_limit: 10,
  revision: 4,
  last: {},
  confirmed: true,
  credentials: { google: { configured: false, hint: '' }, entra: { configured: false, hint: '' } },
  scim: { enabled: true, created_at: '2026-01-01T00:00:00Z', url: 'https://tico.example.test/scim/v2' },
};

describe('Settings › People › Directory sync', () => {
  it('a new SCIM token shows once, in its dialog, and is kept nowhere else @s812', async () => {
    serve((url, method) =>
      method === 'POST' && url === '/api/v2/directory/scim-token' ? { status: 200, body: { token: 'scim-sample-0000' } } : { status: 200, body: SYNC },
    );
    queryClient.setQueryData(accessQuery.queryKey, ACCESS);
    queryClient.setQueryData(directorySyncQuery.queryKey, SYNC);
    show(<SettingsPage section="people" />, '/settings/people');
    fireEvent.click(await screen.findByRole('button', { name: 'Replace token' }));
    expect(await screen.findByText('scim-sample-0000')).toBeTruthy();
    // Not in the query cache, not in a toast, not in the address.
    expect(JSON.stringify(queryClient.getQueryCache().getAll().map((q) => q.state.data))).not.toContain('scim-sample-0000');
    expect(document.querySelector('.toast')?.textContent ?? '').not.toContain('scim-sample-0000');
    expect(window.location.href).not.toContain('scim-sample-0000');
    fireEvent.click(screen.getByRole('button', { name: 'Done' }));
    await waitFor(() => expect(screen.queryByText('scim-sample-0000')).toBeNull());
  });

  it('Sync now previews first, and a first sync applies only once the list is checked @s812', async () => {
    const pullSync = { ...SYNC, source: 'google' as const, credentials: { ...SYNC.credentials, google: { configured: true, hint: 'admin@example.test' } } };
    const plan = { hash: 'h1', adds: [{ email: 'new@example.test' }], updates: [], restores: [], leaves: [], protected: [], skipped: [] };
    serve((url) => {
      if (url === '/api/v2/directory/preview') return { status: 200, body: { plan, needs_confirmation: { first: true }, mass_leave_limit: 10 } };
      if (url === '/api/v2/directory/sync') return { status: 200, body: { plan, needs_confirmation: {}, mass_leave_limit: 10, applied: true } };
      return { status: 200, body: pullSync };
    });
    queryClient.setQueryData(accessQuery.queryKey, ACCESS);
    queryClient.setQueryData(directorySyncQuery.queryKey, pullSync);
    show(<SettingsPage section="people" />, '/settings/people');
    fireEvent.click(await screen.findByRole('button', { name: 'Sync now' }));
    const apply = await screen.findByRole('button', { name: 'Apply' });
    expect(apply.hasAttribute('disabled') || apply.getAttribute('aria-disabled') === 'true').toBe(true);
    fireEvent.click(screen.getByRole('checkbox', { name: 'I checked this list' }));
    fireEvent.click(screen.getByRole('button', { name: 'Apply' }));
    await waitFor(() => expect(sent.at(-1)).toMatchObject({ url: '/api/v2/directory/sync', body: { confirm: true, plan_hash: 'h1' } }));
  });
});

describe('Settings › Billing @s1081', () => {
  const BILL = {
    state: 'active' as const,
    month: '2026-11',
    months: ['2026-11', '2026-10'],
    balance_micros: 0,
    min_balance_micros: 0,
    cloud: { plan: 'Team', access: 'frozen', billing_url: 'https://billing.example.test/pay' },
    credits: [],
    usage: [
      { period: '2026-11-03', total_micros: 5_000_000 },
      { period: '2026-11-04', total_micros: 2_000_000 },
    ],
    statement: { opening_micros: 10_000_000, credits_by_source: { grant: 5_000_000 }, debits_by_product: { gateway: 4_000_000 }, expired_micros: 0, closing_micros: 11_000_000 },
  };

  it('sums the month, and links the statement and credit', async () => {
    serve();
    queryClient.setQueryData(billingQuery.queryKey, BILL);
    show(<SettingsPage section="billing" />, '/settings/billing');
    expect(await screen.findByText('$7.00')).toBeTruthy();
    expect(screen.getByText('Out of credit')).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Download CSV' }).getAttribute('href')).toBe('/api/v2/billing/statements/2026-11.csv');
    expect(screen.getByRole('link', { name: 'Add credit' }).getAttribute('href')).toBe('https://billing.example.test/pay');
    expect(screen.getByText('Credit, Grant')).toBeTruthy();
    expect(screen.queryByText(/No monthly subscription/)).toBeNull();
  });

  it('another month reads that month, its total and its statement', async () => {
    serve(() => ok({ ...BILL, month: '2026-10', usage: [], statement: { ...BILL.statement, closing_micros: 1 } }));
    queryClient.setQueryData(billingQuery.queryKey, BILL);
    show(<SettingsPage section="billing" />, '/settings/billing');
    await pick(await screen.findByRole('combobox', { name: 'Month' }), /October 2026/);
    await waitFor(() => expect(read).toContain('/api/v2/billing?month=2026-10'));
    const figures = await screen.findByRole('group', { name: 'Billing' });
    expect(await within(figures).findByText('October 2026', { selector: '.widget-title' })).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Download CSV' }).getAttribute('href')).toBe('/api/v2/billing/statements/2026-10.csv');
  });

  it('a company on its own servers adds credit by talking to us', async () => {
    serve();
    queryClient.setQueryData(billingQuery.queryKey, { ...BILL, cloud: null, booking_url: 'https://book.example.test' } as never);
    show(<SettingsPage section="billing" />, '/settings/billing');
    const link = await screen.findByRole('link', { name: 'Add credit' });
    expect(link.getAttribute('href')).toBe('https://book.example.test');
    expect(screen.queryByRole('link', { name: 'Pay now' })).toBeNull();
  });

  it('Billing shows the balance, the credit left, pay-as-you-go copy and Add credit', async () => {
    serve();
    queryClient.setQueryData(billingQuery.queryKey, {
      state: 'active',
      month: '2026-11',
      balance_micros: 12_000_000,
      min_balance_micros: 0,
      cloud: { plan: 'starter', access: 'open', price_micros: 0, period_end: null, billing_url: 'https://billing.example.test' },
      credits: [{ label: 'Welcome credit', amount_micros: 5_000_000, left_micros: 5_000_000, expires: null, current: true }],
      usage: [{ period: '2026-11', total_micros: 8_000_000 }],
      statement: { opening_micros: 0, closing_micros: 0, debits_by_product: {} },
      months: ['2026-11'],
    });
    show(<SettingsPage section="billing" />, '/settings/billing');
    expect(await screen.findByTitle('Welcome credit')).toBeTruthy();
    expect(screen.getAllByText('Pay as you go').length).toBeGreaterThan(0);
    expect(screen.getByText(/No monthly subscription/)).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Add credit' }).getAttribute('href')).toBe('https://billing.example.test');
  });

  it('hides pay-as-you-go billing copy for priced starter or custom plans', async () => {
    serve();
    queryClient.setQueryData(billingQuery.queryKey, {
      ...BILL,
      cloud: { plan: 'starter', access: 'open', price_micros: 20_000_000, period_end: null, billing_url: 'https://billing.example.test' },
    });
    show(<SettingsPage section="billing" />, '/settings/billing');
    expect(await screen.findByText('$7.00')).toBeTruthy();
    expect(screen.getByText('starter')).toBeTruthy();
    expect(screen.queryByText(/No monthly subscription/)).toBeNull();
  });

  it('in the iPhone app, shows the balance with no link to pay or pay-as-you-go copy outside the App Store', async () => {
    serve();
    queryClient.setQueryData(billingQuery.queryKey, {
      ...BILL,
      cloud: { plan: 'starter', access: 'locked', price_micros: 0, period_end: null, billing_url: 'https://billing.example.test' },
      booking_url: 'https://book.example.test',
    } as never);
    (window as { tico?: unknown }).tico = { platform: 'ios' };
    try {
      show(<SettingsPage section="billing" />, '/settings/billing');
      expect(await screen.findByText('$7.00')).toBeTruthy();
      for (const name of ['Add credit', 'Pay now']) expect(screen.queryByRole('link', { name })).toBeNull();
      expect(screen.queryByText(/No monthly subscription/)).toBeNull();
    } finally {
      delete (window as { tico?: unknown }).tico;
    }
  });

  it('rejects non-https billing_url for Add credit link', async () => {
    serve();
    queryClient.setQueryData(billingQuery.queryKey, {
      ...BILL,
      cloud: { plan: 'Team', access: 'open', billing_url: 'javascript:alert(1)' },
      booking_url: null,
    } as never);
    show(<SettingsPage section="billing" />, '/settings/billing');
    expect(await screen.findByText('$7.00')).toBeTruthy();
    expect(screen.queryByRole('link', { name: 'Add credit' })).toBeNull();
  });
});
