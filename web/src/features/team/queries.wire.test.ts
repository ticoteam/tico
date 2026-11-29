import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import {
  addAgent,
  addCloudAgent,
  agentFilesQuery,
  agentToolsQuery,
  agentMediaQuery,
  agentQuery,
  agentReposQuery,
  answerDream,
  cancelCloudRequest,
  cloudAgentsQuery,
  dmQuery,
  doneTasksQuery,
  dreamQuery,
  findToolsQuery,
  giveTask,
  groupsQuery,
  instructionsQuery,
  latestUpdateQuery,
  listTool,
  modelsQuery,
  moveToTeam,
  openBrowser,
  openScreenSession,
  openTasksQuery,
  ownerListQuery,
  paidByQuery,
  pauseQuery,
  profilesQuery,
  removePerson,
  requestCloudAgent,
  rulesQuery,
  seatAgentQuery,
  seatsQuery,
  sendBrowserInput,
  setAgentRepos,
  setBrowserControl,
  setPaidBy,
  setPersonFields,
  setPersonTitle,
  setProfile,
  setScreenMode,
  setTeammateAccess,
  sidebarPinsQuery,
  startDream,
  stopDream,
  taskTabsQuery,
  teammateAccessQuery,
  teamReposQuery,
  tellTico,
  toolRows,
  unlistTool,
} from './queries';

/* What the teammate, computer and cloud-agent calls put on the wire: method, URL, body and Idempotency-Key (a fresh
   key reads `key`; a key the call derives from its write's key keeps its suffix; a call that passes none still gets
   one from `api`). The typed calls (operation, src/api/client.ts) must send what the hand-built `api` calls sent
   before them, but for two the server reads the same: the media list sends `media=true` for `media=1` (a FastAPI
   bool), and a seat's cancel-request sends no body for `{}` (its route reads none). */

const ok = (body: unknown) => new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });

/** One answer every call here can read without crashing: each list empty, one made agent, one seat. */
const anything = {
  id: 'th1',
  slug: 'scout',
  tasks: [],
  next_after: null,
  updates: [],
  dream: null,
  files: [],
  tool_guides: [],
  next: null,
  profiles: [],
  agents: [],
  seats: [],
  subscriptions: {},
  repositories: [],
  revision: 2,
};

let sent: { method: string; url: string; body: unknown; key: string | null }[];

beforeEach(() => {
  sent = [];
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET';
    const raw = init?.body;
    const body = typeof raw === 'string' ? JSON.parse(raw) : (raw ?? null);
    const key = new Headers(init?.headers).get('Idempotency-Key');
    sent.push({ method, url, body, key: key && key.replace(/^[^:]+/, 'key') });
    return ok(url.endsWith('/api/v2/groups') && method === 'GET' ? [] : anything);
  });
});
afterEach(() => {
  queryClient.clear();
  vi.unstubAllGlobals();
});

const urls = () => sent.map((s) => `${s.method} ${s.url}`);
const writes = () => sent.filter((s) => s.method !== 'GET').map((s) => `${s.method} ${s.url} ${JSON.stringify(s.body)} ${s.key}`);

describe('teammate reads', () => {
  it("reads an agent: its detail, pause, instructions, rules, dream, update, payers and access", async () => {
    await queryClient.fetchQuery(agentQuery('scout/1'));
    await queryClient.fetchQuery(pauseQuery('scout 1'));
    await queryClient.fetchQuery(instructionsQuery('scout'));
    await expect(queryClient.fetchQuery(rulesQuery('scout'))).resolves.toEqual([]);
    await expect(queryClient.fetchQuery(dreamQuery('scout'))).resolves.toBeNull();
    await expect(queryClient.fetchQuery(latestUpdateQuery('scout one'))).resolves.toBeNull();
    await queryClient.fetchQuery(paidByQuery('scout'));
    await queryClient.fetchQuery(paidByQuery('scout', true));
    await queryClient.fetchQuery(teammateAccessQuery('person', 'human:ana'));
    await queryClient.fetchQuery(teammateAccessQuery('team', 'g 1'));
    expect(urls()).toMatchInlineSnapshot(`
      [
        "GET /api/v2/bots/scout%2F1",
        "GET /api/v2/bots/scout%201/pause-state",
        "GET /api/v2/bots/scout/instructions",
        "GET /api/v2/bots/scout/rules",
        "GET /api/v2/bots/scout/dream",
        "GET /api/v2/updates?bot=scout+one&limit=1",
        "GET /api/v2/bots/scout/subscriptions",
        "GET /api/v2/bots/scout/subscriptions?last_turn=true",
        "GET /api/v2/humans/human%3Aana/access",
        "GET /api/v2/groups/g%201/access",
      ]
    `);
  });

  it('reads the roster around it: models, groups, a chat, task lists, tabs, pins, files, tools, repositories', async () => {
    await queryClient.fetchQuery(modelsQuery);
    await queryClient.fetchQuery(groupsQuery);
    await expect(queryClient.fetchQuery(dmQuery('human:ana'))).resolves.toBe('th1');
    await queryClient.fetchQuery(openTasksQuery('bot:scout'));
    await queryClient.fetchQuery(ownerListQuery('human:ana'));
    await queryClient.fetchQuery(doneTasksQuery('bot:scout', '2026-11-01'));
    await queryClient.fetchQuery(taskTabsQuery('scout'));
    await queryClient.fetchQuery(sidebarPinsQuery('scout'));
    await queryClient.fetchInfiniteQuery(agentFilesQuery('scout'));
    await queryClient.fetchInfiniteQuery(agentFilesQuery('scout', 'q3 plan'));
    await queryClient.fetchInfiniteQuery(findToolsQuery('send mail'));
    await queryClient.fetchQuery(agentMediaQuery('scout'));
    await queryClient.fetchQuery(agentReposQuery('scout'));
    await queryClient.fetchQuery(teamReposQuery);
    await queryClient.fetchQuery(profilesQuery);
    await queryClient.fetchQuery(cloudAgentsQuery);
    await queryClient.fetchQuery(seatsQuery);
    await queryClient.fetchQuery(seatAgentQuery('seat/1'));
    expect(urls()).toMatchInlineSnapshot(`
      [
        "GET /api/v2/models",
        "GET /api/v2/groups",
        "GET /api/v2/threads/dm?with=human%3Aana",
        "GET /api/v2/tasks?owner=bot%3Ascout&status=open&brief=true&limit=200",
        "GET /api/v2/tasks?owner=human%3Aana&status=open&brief=true&exact=true&limit=200",
        "GET /api/v2/tasks?owner=bot%3Ascout&status=done&brief=true&updated_since=2026-11-01&limit=500",
        "GET /api/v2/bots/scout/task-tabs",
        "GET /api/v2/places/bot%3Ascout",
        "GET /api/v2/bots/scout/files?limit=20",
        "GET /api/v2/bots/scout/files?limit=20&q=q3+plan",
        "GET /api/v2/tool-guides?q=send+mail&limit=20",
        "GET /api/v2/bots/scout/files?media=true&limit=6",
        "GET /api/v2/bots/scout/repositories",
        "GET /api/v2/repositories",
        "GET /api/v2/profiles",
        "GET /api/v2/cloud-agents",
        "GET /api/v2/seats",
        "GET /api/v2/seats/seat%2F1/request",
      ]
    `);
  });

  it('reads every page of a task list past its first', async () => {
    let page = 0;
    vi.stubGlobal('fetch', async (url: string) => {
      sent.push({ method: 'GET', url, body: null, key: null });
      page++;
      return ok(page === 1 ? { tasks: [{ id: 'a' }], next_after: 'c/1' } : { tasks: [{ id: 'b' }], next_after: null });
    });
    const all = await queryClient.fetchQuery(openTasksQuery('bot:scout'));
    expect(all.tasks.map((t) => t.id)).toEqual(['a', 'b']);
    expect(urls()).toEqual([
      'GET /api/v2/tasks?owner=bot%3Ascout&status=open&brief=true&limit=200',
      'GET /api/v2/tasks?owner=bot%3Ascout&status=open&brief=true&limit=200&after=c%2F1',
    ]);
  });

  it("reads an agent's tools a page at a time, by the server's cursor", async () => {
    vi.stubGlobal('fetch', async (url: string) => {
      sent.push({ method: 'GET', url, body: null, key: null });
      const first = !url.includes('cursor=');
      return ok({ bot: 'scout', tool_guides: [{ slug: first ? 'mail' : 'drive' }], next: first ? 'c/2' : null });
    });
    const tools = agentToolsQuery('scout/1');
    await queryClient.fetchInfiniteQuery({ ...tools, pages: 2 });
    expect(toolRows(queryClient.getQueryData(tools.queryKey)).map((t) => t.slug)).toEqual(['mail', 'drive']);
    expect(urls()).toEqual(['GET /api/v2/bots/scout%2F1/tool-guides', 'GET /api/v2/bots/scout%2F1/tool-guides?cursor=c%2F2']);
  });
});

describe('teammate writes', () => {
  it("writes an agent's dream, tools, repositories, payers, profile and access", async () => {
    await startDream('scout');
    await answerDream('scout', 't/1', 'Yes');
    await stopDream('scout', 't 1');
    await listTool('scout', 'mail/send', 'For invoices');
    await listTool('scout', 'mail', '');
    await unlistTool('scout', 'mail send');
    await setAgentRepos('scout', { mode: 'chosen', chosen: ['acme/app'] } as never);
    await setPaidBy('scout', 'claude', { subscription: 's1' } as never);
    await setProfile('scout', 'doer');
    await setProfile('scout', 'custom', true);
    await setTeammateAccess('person', 'human:ana', { see: { everyone: true }, read: { everyone: true }, write: { everyone: false } } as never);
    await setTeammateAccess('team', 'g 1', { see: { everyone: true }, read: { everyone: false }, write: { everyone: false } } as never);
    expect(writes()).toMatchInlineSnapshot(`
      [
        "POST /api/v2/bots/scout/dream {} key",
        "POST /api/v2/tasks/t%2F1/comments {"text":"Yes"} key",
        "POST /api/v2/tasks/t%201/move {"to":"closed"} key",
        "PUT /api/v2/bots/scout/tool-guides/mail%2Fsend {"note":"For invoices"} key",
        "PUT /api/v2/bots/scout/tool-guides/mail {} key",
        "DELETE /api/v2/bots/scout/tool-guides/mail%20send null key",
        "PUT /api/v2/bots/scout/repositories {"mode":"chosen","chosen":["acme/app"]} key",
        "PUT /api/v2/bots/scout/subscriptions {"subscriptions":{"claude":{"subscription":"s1"}}} key",
        "POST /api/v2/bots/scout/profile {"profile":"doer","expected_revision":1} key",
        "POST /api/v2/bots/scout/profile {"profile":"custom","expected_revision":1,"confirm_drop_rules":true} key",
        "PUT /api/v2/humans/human%3Aana/access {"see":{"everyone":true},"read":{"everyone":true},"write":{"everyone":false},"revision":0} key",
        "PUT /api/v2/groups/g%201/access {"see":{"everyone":true},"read":{"everyone":false},"write":{"everyone":false},"revision":0} key",
      ]
    `);
  });

  it('writes people, teams and tasks', async () => {
    await moveToTeam('agent', 'scout', 'g/1');
    await moveToTeam('person', 'human:ana', 'g 2');
    await addAgent({ name: 'Scout', team: 'g1' });
    await setPersonTitle('human:ana', 'CFO');
    await setPersonFields('human:ana', { reports_to: 'human:ben', github: 'ana' });
    await removePerson('human:ben');
    await giveTask('bot:scout', 'Ship it');
    await giveTask('bot:scout', 'Ship it', 'Today');
    await tellTico('Add a scout');
    expect(writes()).toMatchInlineSnapshot(`
      [
        "PATCH /api/v2/groups/g%2F1 {"add":{"bots":["scout"]}} key",
        "PATCH /api/v2/groups/g%202 {"add":{"people":["human:ana"]}} key",
        "POST /api/v2/bots {"display_name":"Scout","description":"","status":"active"} key",
        "PATCH /api/v2/groups/g1 {"add":{"bots":["scout"]}} key",
        "POST /api/v2/humans/human%3Aana {"title":"CFO"} key",
        "POST /api/v2/humans/human%3Aana {"reports_to":"human:ben","github":"ana"} key",
        "POST /api/v2/humans/human%3Aben {"left":true} key",
        "POST /api/v2/tasks {"title":"Ship it","owner":"bot:scout"} key",
        "POST /api/v2/tasks {"title":"Ship it","owner":"bot:scout","message":"Today"} key",
        "POST /api/v2/assistant/messages {"text":"Add a scout"} key",
      ]
    `);
  });

  it('writes screens, browsers and cloud agents', async () => {
    await openScreenSession('r/1', true);
    await setScreenMode('r 1', 'view');
    await openBrowser('t/1', 'a 1');
    await setBrowserControl('t1', 'a1', true);
    await sendBrowserInput('t1', 'a1', { kind: 'text', text: 'hi' } as never);
    await addCloudAgent('ag/1', { name: 'Scout' } as never);
    await requestCloudAgent('ag 1', { note: 'please' } as never);
    await cancelCloudRequest('seat/1');
    expect(writes()).toMatchInlineSnapshot(`
      [
        "POST /api/v2/computers/r%2F1/screen/sessions {"control":true} key",
        "POST /api/v2/computers/r%201/screen {"mode":"view"} key",
        "POST /api/v2/website-tools/t%2F1/accounts/a%201/browser {} key",
        "POST /api/v2/website-tools/t1/accounts/a1/browser/control {"take":true} key",
        "POST /api/v2/website-tools/t1/accounts/a1/browser/input {"kind":"text","text":"hi"} key",
        "POST /api/v2/cloud-agents/ag%2F1/add {"name":"Scout"} key",
        "POST /api/v2/cloud-agents/ag%201/request {"note":"please"} key",
        "POST /api/v2/seats/seat%2F1/cancel-request null key",
      ]
    `);
  });
});
