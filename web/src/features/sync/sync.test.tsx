import { QueryClientProvider } from '@tanstack/react-query';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import type { ReactNode } from 'react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import { Toasts } from '@/kit/Toast';
import { IssueSyncSettings, MapTable } from './IssueSyncSettings';
import { LinkSync } from './LinkSync';
import { wordsFor, type SyncPair, type SyncPreview } from './model';
import { SyncBanners } from './SyncBanners';

/* The sync screens against a stubbed server (backend/issue_sync_routes.py): the consent dialog's dry run and consent,
   its refusals and title-only states, each banner's answers, and the status map's checks before a save. Made-up rows
   only. */

type Reply = { status?: number; body: unknown };
const sent: { url: string; method: string; body: Record<string, unknown> }[] = [];
const read: string[] = [];
let reply: (url: string, method: string, body: Record<string, unknown>) => Reply | null | Promise<Reply | null> = () => null;
let pair: SyncPair | null = null;

const LINK = { id: 'l1', url: 'https://acme.atlassian.net/browse/HM-12', source: 'jira', item_type: 'issue', connection_id: 'c1' };

const preview = (more: Partial<SyncPreview> = {}): SyncPreview => ({
  task_id: 't1',
  link_id: 'l1',
  provider: 'jira',
  connection_id: 'c1',
  tenant_id: 'acme.atlassian.net',
  external_id: 'HM-12',
  readers: {
    tico: { private: false, who: 'everyone in the company' },
    outside: { provider: 'jira', site: 'acme.atlassian.net', scope: 'HM', estimate: true, who: "everyone who can see this issue's project on its site" },
  },
  start: {
    title: { tico: 'Fix the login page', remote: 'Login page broken', differs: true },
    status: { tico: 'Build', stage_id: 'eng-build', maps_to: 'In Progress', remote: 'In Progress', remote_id: 's-2', differs: false },
  },
  map_id: 'm1',
  fields: ['title', 'status'],
  status_locked: null,
  consent_hash: 'hash-1',
  ...more,
});

const active = (fields: SyncPair['fields'], more: Partial<SyncPair> = {}): SyncPair => ({
  id: 'p1',
  link_id: 'l1',
  task_id: 't1',
  provider: 'jira',
  external_key: 'HM-12',
  state: 'active',
  owner: 'human:me',
  paused_line: null,
  fields,
  ...more,
});

function base(url: string): Reply {
  if (url.endsWith('/api/v2/tasks/t1/sync')) return { body: { pair } };
  if (url.includes('/links/l1/sync')) return { body: { preview: preview() } };
  return { body: {} };
}

beforeAll(() => queryClient.setDefaultOptions({ queries: { ...queryClient.getDefaultOptions().queries, retry: false } }));
beforeEach(() => {
  sent.length = 0;
  read.length = 0;
  reply = () => null;
  pair = null;
  queryClient.clear();
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET';
    const body = typeof init?.body === 'string' ? (JSON.parse(init.body) as Record<string, unknown>) : {};
    if (method !== 'GET') sent.push({ url: String(url), method, body });
    else read.push(String(url));
    const r = (await reply(String(url), method, body)) ?? base(String(url));
    return new Response(JSON.stringify(r.body), { status: r.status ?? 200, headers: { 'Content-Type': 'application/json' } });
  });
});
afterEach(() => vi.unstubAllGlobals());

const show = (node: ReactNode) =>
  render(
    <QueryClientProvider client={queryClient}>
      <Toasts />
      {node}
    </QueryClientProvider>,
  );

const refused = (status: number, code: string, detail: string): Reply => ({ status, body: { error: { code, detail, retryable: false } } });

describe('Sync title & status on a link', () => {
  it('is drawn only on a Jira or Linear issue linked through its connection', async () => {
    show(<LinkSync task="t1" pipeline="eng" link={{ ...LINK, source: null, connection_id: '' }} />);
    expect(screen.queryByRole('switch')).toBeNull();
  });

  it('opens a dry run naming both audiences and where each side starts, and consents to the preview shown', async () => {
    show(<LinkSync task="t1" pipeline="eng" link={LINK} />);
    fireEvent.click(await screen.findByRole('switch', { name: /Sync title & status/ }));
    const dialog = await screen.findByRole('dialog');
    await within(dialog).findByText('everyone in the company');
    expect(within(dialog).getByText("everyone who can see this issue's project on its site")).toBeTruthy();
    expect(within(dialog).getByText(/Tico can't list who reads Jira/)).toBeTruthy();
    expect(within(dialog).getByText('Login page broken')).toBeTruthy();
    expect(within(dialog).getByText(/Pick which wins first/)).toBeTruthy();
    expect(sent[0]).toMatchObject({ method: 'POST', body: { dry_run: true, title_only: false } });

    reply = (_url, method, body) => {
      if (method !== 'POST' || body.dry_run !== false) return null;
      pair = active([{ field: 'status', state: 'synced', shown: 'matching', needs_owner: 0, line: '' }]); // the server's state from now on
      return { body: { pair } };
    };
    fireEvent.click(within(dialog).getByRole('button', { name: 'Sync' }));
    await waitFor(() => expect(sent.some((s) => s.body.consent_hash === 'hash-1' && s.body.dry_run === false)).toBe(true));
    expect(await screen.findByRole('switch', { name: 'Syncing' })).toBeTruthy();
  });

  it('a changed preview is read again rather than consented to', async () => {
    let reads = 0;
    reply = (_url, _method, body) => {
      if (body.dry_run === true) return { body: { preview: preview({ consent_hash: `hash-${++reads}` }) } };
      if (body.dry_run === false) return refused(409, 'preview_changed', 'What syncing would do has changed');
      return null;
    };
    show(<LinkSync task="t1" pipeline="eng" link={LINK} />);
    fireEvent.click(await screen.findByRole('switch'));
    const dialog = await screen.findByRole('dialog');
    fireEvent.click(await within(dialog).findByRole('button', { name: 'Sync' }));
    await waitFor(() => expect(reads).toBe(2));
  });

  it('says why a link cannot sync, with nothing to confirm', async () => {
    reply = (_url, _method, body) => (body.dry_run ? refused(422, 'record_integration', 'Syncing goes only through a company record integration') : null);
    show(<LinkSync task="t1" pipeline="eng" link={LINK} />);
    fireEvent.click(await screen.findByRole('switch'));
    const dialog = await screen.findByRole('dialog');
    expect(await within(dialog).findByText("Needs the company's Jira connection")).toBeTruthy();
    expect(within(dialog).queryByRole('button', { name: 'Sync' })).toBeNull();
  });

  it('without a status mapping offers Title only, or the mapping for this pipeline', async () => {
    reply = (_url, _method, body) => (body.dry_run ? { body: { preview: preview({ status_locked: 'no_status_map', fields: ['title'], map_id: null }) } } : null);
    show(<LinkSync task="t1" pipeline="eng" link={LINK} />);
    fireEvent.click(await screen.findByRole('switch'));
    const dialog = await screen.findByRole('dialog');
    expect(await within(dialog).findByRole('button', { name: 'Title only' })).toBeTruthy();
    expect(within(dialog).getByRole('link', { name: 'Set up status mapping' }).getAttribute('href')).toBe('/settings/issue-sync?open=eng');
  });

  it('release close-out owning the status leaves the title alone to sync', async () => {
    reply = (_url, _method, body) => (body.dry_run ? { body: { preview: preview({ status_locked: 'release_closeout', fields: ['title'] }) } } : null);
    show(<LinkSync task="t1" pipeline="eng" link={LINK} />);
    fireEvent.click(await screen.findByRole('switch'));
    const dialog = await screen.findByRole('dialog');
    expect(await within(dialog).findByText(/Release close-out sets this issue's status/)).toBeTruthy();
    expect(within(dialog).queryByRole('link', { name: 'Set up status mapping' })).toBeNull();
  });
});

describe('the banners on a synced task', () => {
  const held = active([
    {
      field: 'status',
      state: 'conflict',
      shown: 'needs_you',
      needs_owner: 1,
      line: 'Tico held the move from Jira: Not met: PR open',
      hold: { code: 'held', line: 'Tico held the move from Jira: Not met: PR open', detail: { target: 'eng-review', missing: ['PR open'], remote: 's-3' }, seen: 'k1' },
    },
  ]);

  it('Held by Tico names the unmet check, and Move it as me asks for a reason once the move is refused', async () => {
    pair = held;
    show(<SyncBanners task="t1" pipeline="eng" links={[LINK]} />);
    const banner = await screen.findByRole('region', { name: 'Held by Tico' });
    expect(within(banner).getByText('PR open')).toBeTruthy();
    reply = (url) => (url.endsWith('/sync/resolve') ? refused(409, 'task_not_met', 'Not met: PR open') : null);
    fireEvent.click(within(banner).getByRole('button', { name: 'Move it as me' }));
    const why = await within(banner).findByRole('textbox', { name: 'Why move it anyway' });
    expect(sent.at(-1)?.body).toEqual({ field: 'status', choice: 'move_as_me', seen: 'k1' });
    fireEvent.change(why, { target: { value: 'Reviewed on a call' } });
    reply = (url) => {
      if (!url.endsWith('/sync/resolve')) return null;
      pair = active([]);
      return { body: { pair } };
    };
    fireEvent.click(within(banner).getByRole('button', { name: 'Move it as me' }));
    await waitFor(() => expect(sent.at(-1)?.body).toEqual({ field: 'status', choice: 'move_as_me', why: 'Reviewed on a call', seen: 'k1' }));
    await waitFor(() => expect(screen.queryByRole('region', { name: 'Held by Tico' })).toBeNull());
  });

  it('a move refused for anything but what the stage misses says why, and asks no reason to push past', async () => {
    pair = held;
    show(<SyncBanners task="t1" pipeline="eng" links={[LINK]} />);
    const banner = await screen.findByRole('region', { name: 'Held by Tico' });
    reply = (url) => (url.endsWith('/sync/resolve') ? refused(403, 'task_not_shared', 'You cannot work this task') : null);
    fireEvent.click(within(banner).getByRole('button', { name: 'Move it as me' }));
    expect(await within(banner).findByText('You cannot work this task')).toBeTruthy();
    expect(within(banner).queryByRole('textbox', { name: 'Why move it anyway' })).toBeNull();
  });

  it('an answer to a hold that changed since it was shown is refused, and the banner reads the hold again', async () => {
    pair = held;
    show(<SyncBanners task="t1" pipeline="eng" links={[LINK]} />);
    const banner = await screen.findByRole('region', { name: 'Held by Tico' });
    const reads = read.filter((u) => u.endsWith('/tasks/t1/sync')).length;
    reply = (url) => (url.endsWith('/sync/resolve') ? refused(409, 'hold_changed', 'This changed since you looked. Read it again') : null);
    fireEvent.click(within(banner).getByRole('button', { name: "Send Tico's status" }));
    expect(await within(banner).findByText('This changed since you looked. Read it again')).toBeTruthy();
    await waitFor(() => expect(read.filter((u) => u.endsWith('/tasks/t1/sync')).length).toBe(reads + 1));
  });

  it('a reason typed for one held move is not sent with the next hold on that field', async () => {
    pair = held;
    show(<SyncBanners task="t1" pipeline="eng" links={[LINK]} />);
    let banner = await screen.findByRole('region', { name: 'Held by Tico' });
    reply = (url) => (url.endsWith('/sync/resolve') ? refused(409, 'task_not_met', 'Not met: PR open') : null);
    fireEvent.click(within(banner).getByRole('button', { name: 'Move it as me' }));
    fireEvent.change(await within(banner).findByRole('textbox', { name: 'Why move it anyway' }), { target: { value: 'Reviewed on a call' } });
    const next = { ...held.fields[0]!, line: 'Tico held the move from Jira: Not met: QA report', hold: { ...held.fields[0]!.hold!, line: 'Tico held the move from Jira: Not met: QA report', detail: { target: 'eng-qa', missing: ['QA report'], remote: 's-4' }, seen: 'k2' } };
    pair = active([next]); // the issue moved again: the server and the open task now show the newer hold
    act(() => {
      queryClient.setQueryData(['tasks', 'detail', 't1', 'sync'], pair);
    });
    expect(await screen.findByText('QA report')).toBeTruthy();
    banner = screen.getByRole('region', { name: 'Held by Tico' });
    expect(within(banner).queryByRole('textbox', { name: 'Why move it anyway' })).toBeNull();
  });

  it('a sync change is said aloud: the banners sit in a polite status region that stays while none show', async () => {
    pair = active([]);
    show(<SyncBanners task="t1" pipeline="eng" links={[LINK]} />);
    await waitFor(() => expect(read.some((u) => u.endsWith('/tasks/t1/sync'))).toBe(true));
    const region = await screen.findByRole('status');
    expect(region.textContent).toBe('');
    act(() => {
      queryClient.setQueryData(['tasks', 'detail', 't1', 'sync'], held);
    });
    expect(await within(region).findByRole('region', { name: 'Held by Tico' })).toBeTruthy();
    expect(screen.getByRole('status')).toBe(region);
  });

  it('a task whose only linked items cannot sync never reads a sync pair', async () => {
    const pr = { id: 'l2', url: 'https://github.com/acme/app/pull/7', source: 'github', item_type: 'pull_request', connection_id: 'c9' };
    show(<SyncBanners task="t1" pipeline="eng" links={[pr]} />);
    await new Promise((r) => setTimeout(r, 20));
    expect(read.filter((u) => u.endsWith('/sync'))).toEqual([]);
  });

  it("Send Tico's status and Wait answer the held field", async () => {
    pair = held;
    show(<SyncBanners task="t1" pipeline="eng" links={[LINK]} />);
    const banner = await screen.findByRole('region', { name: 'Held by Tico' });
    fireEvent.click(within(banner).getByRole('button', { name: "Send Tico's status" }));
    await waitFor(() => expect(sent.at(-1)?.body).toEqual({ field: 'status', choice: 'keep_tico', seen: 'k1' }));
  });

  it('Both changed shows each side and Stop syncing ends the sync on its link', async () => {
    pair = active([
      { field: 'title', state: 'conflict', shown: 'needs_you', needs_owner: 1, line: 'The title changed on both sides', hold: { code: 'conflict', line: 'The title changed on both sides', detail: { local: 'Fix login', remote: 'Login broken' } } },
    ]);
    show(<SyncBanners task="t1" pipeline="eng" links={[LINK]} />);
    const banner = await screen.findByRole('region', { name: 'Both changed' });
    expect(within(banner).getByText('Login broken')).toBeTruthy();
    reply = (_url, method) => (method === 'DELETE' ? { body: { pair: null } } : null);
    fireEvent.click(within(banner).getByRole('button', { name: 'Stop syncing' }));
    await waitFor(() => expect(sent.at(-1)).toMatchObject({ method: 'DELETE', url: '/api/v2/tasks/t1/links/l1/sync' }));
  });

  it("a refused change gives Jira's reason and opens the issue there", async () => {
    pair = active([
      { field: 'status', state: 'conflict', shown: 'needs_you', needs_owner: 1, line: 'The change to Jira did not go (failed)', hold: { code: 'failed', line: 'The change to Jira did not go (failed)', detail: { error: 'Field Sprint is required' } } },
    ]);
    show(<SyncBanners task="t1" pipeline="eng" links={[LINK]} />);
    const banner = await screen.findByRole('region', { name: 'Jira refused the change' });
    expect(within(banner).getByText('Field Sprint is required')).toBeTruthy();
    expect(within(banner).getByRole('link', { name: 'Open in Jira' }).getAttribute('href')).toBe(LINK.url);
  });

  it('a paused sync is confirmed again through the consent dialog', async () => {
    pair = active([], { state: 'paused', paused_line: 'Who can see this task changed. Confirm sync again' });
    show(<SyncBanners task="t1" pipeline="eng" links={[LINK]} />);
    const banner = await screen.findByRole('region', { name: 'Sync paused' });
    fireEvent.click(within(banner).getByRole('button', { name: 'Confirm sync' }));
    expect(await screen.findByRole('dialog')).toBeTruthy();
    await waitFor(() => expect(sent.some((s) => s.body.dry_run === true)).toBe(true));
  });
});

describe('the status mapping table', () => {
  const stages = [
    { id: 'eng-build', name: 'Build' },
    { id: 'eng-review', name: 'Review' },
  ];
  const statuses = [
    { id: 's-1', name: 'To Do', category: 'new' },
    { id: 's-2', name: 'In Progress', category: 'indeterminate' },
    { id: 's-3', name: 'Done', category: 'done' },
  ];
  const row = (stage_id: string, status_id: string, inbound: boolean, outbound: boolean) => ({ stage_id, status_id, status_name: '', category: '', inbound, outbound });

  it('will not save one status moving a task to two stages, and saves once it is fixed', async () => {
    reply = (url, method) => (url.includes('/issue-sync/statuses') ? { body: { statuses } } : method === 'PUT' ? { body: { map: {} } } : null);
    const saved = { id: 'm1', pipeline_id: 'eng', provider: 'jira', connection_id: 'c1', scope: 'HM', rows: [row('eng-build', 's-2', true, true), row('eng-review', 's-2', true, false), row('__done__', 's-3', true, true)] };
    show(<MapTable pipelineId="eng" stages={stages} mayChange provider="jira" connectionId="c1" scope="HM" saved={saved} words={wordsFor('jira')} />);
    expect(await screen.findByText('In Progress already moves a task to Review')).toBeTruthy();
    expect(screen.getByText('Not shown in Jira: Review')).toBeTruthy();
    const save = screen.getByRole('button', { name: 'Save' });
    expect(save.hasAttribute('disabled')).toBe(true);
    fireEvent.click(screen.getByRole('switch', { name: 'It moves a task to Review' }));
    await waitFor(() => expect(screen.getByRole('button', { name: 'Save' }).hasAttribute('disabled')).toBe(false));
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(sent.at(-1)).toMatchObject({ method: 'PUT', url: '/api/v2/issue-sync/maps/m1' }));
    expect(sent.at(-1)?.body.rows).toEqual([
      { stage_id: 'eng-build', status_id: 's-2', status_name: 'In Progress', category: 'indeterminate', inbound: true, outbound: true },
      { stage_id: 'eng-review', status_id: 's-2', status_name: 'In Progress', category: 'indeterminate', inbound: false, outbound: false },
      { stage_id: '__done__', status_id: 's-3', status_name: 'Done', category: 'done', inbound: true, outbound: true },
    ]);
  });

  it('a Jira map asks for its project before reading statuses, in Jira words', () => {
    show(<MapTable pipelineId="eng" stages={stages} mayChange provider="jira" connectionId="c1" scope="" words={wordsFor('jira')} />);
    expect(screen.getByText('Name the project to map its statuses.')).toBeTruthy();
    expect(sent).toEqual([]);
    expect(read.filter((u) => u.includes('/issue-sync/statuses'))).toEqual([]);
  });

  it('someone who may not change the pipeline reads the map without saving it', async () => {
    const saved = { id: 'm1', pipeline_id: 'eng', provider: 'linear', connection_id: 'c1', scope: '', rows: [row('eng-build', 's-2', true, true)] };
    show(<MapTable pipelineId="eng" stages={stages} mayChange={false} provider="linear" connectionId="c1" scope="" saved={saved} words={wordsFor('linear')} />);
    expect(await screen.findByText('Only someone who may change this pipeline maps it.')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Save' })).toBeNull();
    expect(screen.getByRole('table', { name: 'Stages and Linear workflow states' })).toBeTruthy();
  });
});

describe('Settings > Issue sync', () => {
  it('starts the table from the saved map even when the maps are read after the connection', async () => {
    queryClient.setQueryData(['pipelines'], [
      { id: 'eng', name: 'Eng', mayChange: true, stages: [{ id: 'eng-build', name: 'Build' }, { id: 'eng-review', name: 'Review' }, { id: 'eng-blocked', name: 'Blocked', side: true }] },
    ]);
    queryClient.setQueryData(['issue-sync', 'connections'], [{ provider: 'linear', label: 'Linear', connection_id: 'c1', name: 'Linear HQ', tenant: 'acme' }]);
    let arrive: (r: Reply) => void = () => {};
    const maps = new Promise<Reply>((go) => (arrive = go));
    const statuses = [
      { id: 's-2', name: 'In Progress', category: 'started' },
      { id: 's-3', name: 'Done', category: 'completed' },
    ];
    reply = (url) => (url.includes('/issue-sync/maps') ? maps : url.includes('/issue-sync/statuses') ? { body: { statuses } } : null);
    show(<IssueSyncSettings open="eng" />);
    fireEvent.click(await screen.findByRole('button', { name: 'Linear' }));
    await waitFor(() => expect(read.some((u) => u.includes('/issue-sync/maps'))).toBe(true));
    const rows = [
      { stage_id: 'eng-build', status_id: 's-2', status_name: 'In Progress', category: 'started', inbound: true, outbound: true },
      { stage_id: 'eng-blocked', status_id: 's-2', status_name: 'In Progress', category: 'started', inbound: false, outbound: true },
      { stage_id: '__done__', status_id: 's-3', status_name: 'Done', category: 'completed', inbound: true, outbound: true },
    ];
    arrive({ body: { maps: [{ id: 'm1', pipeline_id: 'eng', provider: 'linear', connection_id: 'c1', scope: '', rows }] } });
    expect(await screen.findByText('Not shown in Linear: Review')).toBeTruthy();
    // a side stage is a stage like any other: its saved row stays in the table, so a save keeps it
    expect(screen.getByRole('switch', { name: 'Blocked sends it to Linear' })).toBeTruthy();
  });

  it('a failed read of the connections says so and reads again, rather than saying there is none', async () => {
    queryClient.setQueryData(['pipelines'], [{ id: 'eng', name: 'Eng', mayChange: true, stages: [{ id: 'eng-build', name: 'Build' }] }]);
    reply = (url) => (url.includes('/issue-sync/connections') ? refused(503, 'unavailable', 'Try again in a moment') : null);
    show(<IssueSyncSettings open="eng" />);
    expect(await screen.findByText(/Try again in a moment/)).toBeTruthy();
    expect(screen.queryByText('No Jira connection')).toBeNull();
    const reads = read.filter((u) => u.includes('/issue-sync/connections')).length;
    reply = (url) => (url.includes('/issue-sync/connections') ? { body: { connections: [] } } : null);
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    expect(await screen.findByText('No Jira connection')).toBeTruthy();
    expect(read.filter((u) => u.includes('/issue-sync/connections')).length).toBe(reads + 1);
  });

  it('opening the page reads the connections again, so one added in Tools since shows', async () => {
    queryClient.setQueryData(['pipelines'], [{ id: 'eng', name: 'Eng', mayChange: true, stages: [{ id: 'eng-build', name: 'Build' }] }]);
    queryClient.setQueryData(['issue-sync', 'connections'], []);
    const added = { provider: 'jira', label: 'Jira', connection_id: 'c1', name: 'Tracker', tenant: 'acme.atlassian.net' };
    reply = (url) => (url.includes('/issue-sync/connections') ? { body: { connections: [added] } } : url.includes('/issue-sync/maps') ? { body: { maps: [] } } : null);
    show(<IssueSyncSettings open="eng" />);
    expect(await screen.findByRole('textbox', { name: 'Project' })).toBeTruthy();
    expect(screen.queryByText('No Jira connection')).toBeNull();
  });

  it('a failed read of the saved maps shows no table to save over them', async () => {
    queryClient.setQueryData(['pipelines'], [{ id: 'eng', name: 'Eng', mayChange: true, stages: [{ id: 'eng-build', name: 'Build' }] }]);
    queryClient.setQueryData(['issue-sync', 'connections'], [{ provider: 'jira', label: 'Jira', connection_id: 'c1', name: 'Tracker', tenant: 'acme.atlassian.net' }]);
    reply = (url) => (url.includes('/issue-sync/maps') ? refused(503, 'unavailable', 'Try again in a moment') : null);
    show(<IssueSyncSettings open="eng" />);
    expect(await screen.findByText(/Try again in a moment/)).toBeTruthy();
    expect(screen.queryByRole('table')).toBeNull();
    expect(screen.queryByText('Name the project to map its statuses.')).toBeNull();
  });
});
