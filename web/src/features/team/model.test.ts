import { describe, expect, it } from 'vitest';
import type { Actor, Directory } from '@/data';
import {
  computerStatus,
  connectStep,
  fileName,
  fileOpen,
  GB,
  historyOf,
  instructionsChange,
  managerOf,
  modelLine,
  modelName,
  needsNewerCodex,
  pickable,
  resolveWho,
  routeTo,
  runFigures,
  seatBoss,
  seatHref,
  startOfWeek,
  teamSlug,
  whoHref,
} from './model';
import type { AgentFile, AgentRow, Group, PersonRow } from './queries';

const ana: Actor = { id: 'bot:0190-ana', kind: 'agent', name: 'Ana', slug: 'ana' };
const pat: Actor = { id: 'human:p1', kind: 'person', name: 'Pat Doe' };
const dir: Directory = { actors: [ana, pat], byId: { 'bot:0190-ana': ana, ana, 'human:p1': pat, p1: pat } };
const group = (id: string, name: string, parent: string, bots: string[] = [], people: string[] = [], lead = ''): Group => ({
  id,
  name,
  parent,
  bots,
  bot_slugs: bots,
  people,
  lead,
  order: 0,
});
const groups = [group('g1', 'Product & Design', ''), group('g2', 'Design', 'g1', ['0190-ana']), group('g3', 'Brand', 'g2', [], ['p1'])];

describe('team model', () => {
  it('reads an address as an agent, a person or a team', () => {
    expect(resolveWho('ana', dir, groups)).toEqual({ kind: 'agent', actor: ana });
    expect(resolveWho('p1', dir, groups)).toEqual({ kind: 'person', actor: pat });
    expect(resolveWho('product-design', dir, groups)).toEqual({ kind: 'team', group: groups[0] });
    expect(resolveWho('g2', dir, groups)).toEqual({ kind: 'team', group: groups[1] });
    expect(resolveWho('0190-ana', dir, groups)).toEqual({ kind: 'agent', actor: ana });
    expect(resolveWho('nobody', dir, groups)).toBeNull();
    expect(resolveWho('ana', undefined, undefined)).toBeNull();
  });

  it('gives each teammate the address the menu uses', () => {
    expect(whoHref(ana)).toBe('/team/ana');
    expect(whoHref(pat)).toBe('/team/p1');
    expect(teamSlug('Product & Design')).toBe('team:Product & Design');
  });

  it('uses distinct addresses when an agent and a team share a slug', () => {
    const sharedName = group('ana', 'Ana', '');
    expect(resolveWho(teamSlug(sharedName.name), dir, [sharedName])).toEqual({ kind: 'team', group: sharedName });
    expect(resolveWho('ana', dir, [sharedName])).toEqual({ kind: 'agent', actor: ana });
  });

  it('finds the manager: the lead, else the teammate most members report to', () => {
    expect(managerOf(group('x', 'X', '', ['0190-ana'], ['p1'], 'person:p1'), [], [])).toBe('human:p1');
    expect(managerOf(group('x', 'X', '', ['0190-ana'], [], 'bot:0190-ana'), [], [])).toBe('bot:0190-ana');
    const agents = [
      { id: '0190-ana', slug: 'ana', reports_to: 'p1' },
      { id: 'bo', slug: 'bo', reports_to: 'p1' },
      { id: 'cy', slug: 'cy', reports_to: '0190-ana' },
    ] as AgentRow[];
    expect(managerOf(group('x', 'X', '', ['0190-ana', 'bo'], ['p1']), agents, [] as PersonRow[])).toBe('human:p1');
    expect(managerOf(group('x', 'X', '', ['0190-ana', 'cy']), agents, [])).toBe('bot:0190-ana');
    expect(managerOf(group('x', 'X', '', ['0190-ana', 'bo']), agents, [])).toBeNull();
  });

  it('writes the model line from the server’s model list', () => {
    const row = { model: 'm-1', reasoning_effort: 'xhigh' } as AgentRow;
    expect(modelLine(row, [{ id: 'm-1', label: 'Opus 5.5' } as never])).toBe('Opus 5.5, XHigh');
    expect(modelLine({ resolved_model_label: 'haiku 5.5' } as AgentRow)).toBe('Claude Haiku 5.5, Default');
    expect(modelLine({ resolved_model_label: 'gpt 6.2 sol', reasoning_effort: 'high' } as AgentRow)).toBe('GPT 6.2 Sol, High');
    expect(modelLine({} as AgentRow)).toBe('');
  });

  it('counts turns today and spend this month', () => {
    const now = new Date(2026, 10, 19, 15);
    const runs = [
      { id: '1', finished_at: new Date(2026, 10, 19, 9).toISOString(), cost_usd: 1.5 },
      { id: '2', finished_at: new Date(2026, 10, 2).toISOString(), cost_usd: 2 },
      { id: '3', finished_at: new Date(2026, 9, 30).toISOString(), cost_usd: 9 },
    ];
    expect(runFigures(runs, now)).toEqual({ turns: 1, spend: 3.5 });
    expect(startOfWeek(now).getDay()).toBe(1);
  });

  it('merges runs and changes, newest first, a stopped run marked', () => {
    const h = historyOf(
      [{ id: 'r1', issue: '42', finished_at: '2026-11-19T10:00:00Z', outcome: 'failed', duration_s: 480 }],
      [{ id: 'c1', field: 'model', created_at: '2026-11-19T09:00:00Z' }],
    );
    expect(h.map((x) => x.title)).toEqual(['Task 42', 'Model changed']);
    expect(h[0]).toMatchObject({ bad: 'Stopped', dur: '8m', task: '42' });
  });

  it('says how a computer is doing in short facts', () => {
    expect(computerStatus({ online: true, readiness: { disk: { total_bytes: 100 * GB, free_bytes: 40 * GB } } }, () => '')).toEqual([
      'Online',
      'Disk 60 of 100 GB',
    ]);
    expect(computerStatus({ online: false, last_seen_at: '2026-11-19T10:41:00Z' }, () => '10:41 AM')).toEqual(['Offline since 10:41 AM']);
  });

  it('words a change to the instructions as the one stretch that differs @s617', () => {
    expect(instructionsChange('A\n\nB', 'A\n\nB')).toBeNull();
    expect(instructionsChange('A\n\nB', 'A\n\nB\n\nC')).toBe('Add this after the paragraph that starts "B":\n\nC');
    expect(instructionsChange('A\n\nB\n\nC', 'A\n\nC')).toBe('Remove this:\n\nB');
  });
});

describe('a requested seat', () => {
  const steps = ['requested', 'building', 'ready'];
  it('is at its first step while filed or being filed, then where the server says', () => {
    expect(connectStep(steps, 'filing')).toBe(0);
    expect(connectStep(steps, 'requested')).toBe(0);
    expect(connectStep(steps, 'building')).toBe(1);
    expect(connectStep(steps, 'ready')).toBe(2);
    expect(connectStep(steps, 'canceling')).toBe(0);
  });
  it('reports to a person, an agent by its bot id, or a seat with no face', () => {
    expect(seatBoss('human:p1')).toBe('human:p1');
    expect(seatBoss('0190-ana')).toBe('bot:0190-ana');
    expect(seatBoss('seat:s2')).toBeNull();
    expect(seatBoss('')).toBeNull();
    expect(seatHref('s9')).toBe('/team/seat%3As9');
  });
});

describe('what a model picker offers', () => {
  const data = {
    enabled_providers: ['anthropic'],
    harnesses: [
      { id: 'claude' },
      { id: 'cursor', offered: false },
      { id: 'gemini', offered: false },
      { id: 'antigravity' },
      { id: 'hermes', external: true },
    ],
    models: [
      { id: 'opus', provider: 'anthropic', harnesses: ['claude'] },
      { id: 'auto', provider: '', harnesses: ['cursor'] },
      { id: 'neon', provider: '', harnesses: ['gemini', 'antigravity'] },
      { id: 'profile', provider: '', harnesses: ['hermes'] },
      { id: 'gpt', provider: 'openai', harnesses: ['claude'] },
      { id: 'old', provider: 'anthropic', harnesses: ['claude'], deprecated: true },
    ],
  };
  const ids = (xs: { id: string }[]) => xs.map((x) => x.id);

  it('leaves out harnesses no longer offered, and models only they run', () => {
    const { models, harnesses } = pickable(data);
    expect(ids(harnesses)).toEqual(['claude', 'antigravity', 'hermes']);
    expect(ids(models)).toEqual(['opus', 'neon', 'profile']);
  });

  it('keeps the harness and model the agents being changed are already on', () => {
    const { models, harnesses } = pickable(data, { harness: 'cursor', model: 'old' });
    expect(ids(harnesses)).toEqual(['claude', 'cursor', 'antigravity', 'hermes']);
    expect(ids(models)).toEqual(['opus', 'auto', 'neon', 'profile', 'old']);
  });

  it('managed picks never offer an external harness', () => {
    const { models, harnesses } = pickable(data, { managed: true });
    expect(ids(harnesses)).toEqual(['claude', 'antigravity']);
    expect(ids(models)).toEqual(['opus', 'neon']);
  });

  it('offers what OpenRouter runs, whoever made it', () => {
    const { models } = pickable({
      enabled_providers: ['openrouter'],
      harnesses: [{ id: 'pi' }, { id: 'claude' }],
      models: [
        { id: 'deepseek', provider: 'deepseek', harnesses: ['pi'], served: true },
        { id: 'opus', provider: 'anthropic', harnesses: ['claude'], served: false },
      ],
    });
    expect(ids(models)).toEqual(['deepseek']);
  });

  it('routes a pick to the first harness still offered, or nowhere when the agent can stay', () => {
    expect(routeTo(['gemini', 'antigravity'], 'claude', data.harnesses)).toBe('antigravity');
    expect(routeTo(['gemini', 'antigravity'], 'gemini', data.harnesses)).toBeUndefined();
    expect(routeTo(['cursor'], 'claude', data.harnesses)).toBe('cursor');
    expect(routeTo(undefined, 'claude', data.harnesses)).toBeUndefined();
  });

  it('marks a Codex model whose minimum is above the computer\'s Codex, even when a cached model list names it', () => {
    const sol = { id: 'gpt-6.2-sol', codex_min_version: '0.166.0' };
    expect(needsNewerCodex(sol, { installed: true, version: 'codex-cli 0.165.2' })).toEqual({ min: '0.166.0', installed: '0.165.2' });
    // a prerelease of the minimum is older than it, as semver orders them
    expect(needsNewerCodex(sol, { installed: true, version: 'codex-cli 0.166.0-alpha.3' })).toEqual({ min: '0.166.0', installed: '0.166.0-alpha.3' });
    expect(needsNewerCodex(sol, { installed: true, version: 'codex-cli 0.166.0' })).toBeUndefined();
    expect(needsNewerCodex(sol, { installed: true, version: 'codex-cli 0.172.1' })).toBeUndefined();
    // a model in the runner's cached Codex list still needs the newer Codex: that cache may be left from a newer
    // Codex before a downgrade, or come from another login on the computer
    const cached = { installed: true, version: 'codex-cli 0.160.0', models: ['gpt-6.2-sol'] };
    expect(needsNewerCodex(sol, cached)).toEqual({ min: '0.166.0', installed: '0.160.0' });
    // nothing to compare: no version read, no Codex, or a model with no minimum
    expect(needsNewerCodex(sol, { installed: true, version: '' })).toBeUndefined();
    expect(needsNewerCodex(sol, undefined)).toBeUndefined();
    expect(needsNewerCodex({ id: 'claude-opus-5' }, { installed: true, version: 'codex-cli 0.100.0' })).toBeUndefined();
  });
});

describe("an agent's files", () => {
  const file = (over: Partial<AgentFile>): AgentFile =>
    ({ id: 'f1', bot: '0190-ana', kind: 'document', locator: 'stored', title: 'notes/plan.md', name: 'plan.md', open: { type: 'tico', url: '/api/v2/files/f1' }, ...over }) as AgentFile;

  it('names a stored file by its own name and opens it over the page; a link opens at its provider over https', () => {
    expect(fileName(file({}))).toBe('plan.md');
    expect(fileOpen(file({}))).toEqual({ href: '/api/v2/files/f1', view: true });
    expect(fileOpen(file({ locator: 'remote_link', open: { type: 'external', url: 'https://example.com/a' } }))).toEqual({ href: 'https://example.com/a', view: false });
    expect(fileOpen(file({ locator: 'remote_link', open: { type: 'external', url: 'https://docs.google.com/d/1' } }))?.view).toBe(true);
    expect(fileOpen(file({ locator: 'remote_link', open: { type: 'external', url: 'http://example.com/a' } }))).toBeNull();
    expect(fileOpen(file({ open: null }))).toBeNull();
  });
});

describe('modelName', () => {
  it.each([
    ['opus 5.5', 'Claude Opus 5.5'],
    ['claude-opus-5-5', 'Claude Opus 5.5'],
    ['claude-haiku-4-5-20251001', 'Claude Haiku 4.5'],
    ['claude-opus-5-5[1m]', 'Claude Opus 5.5 1M'],
    ['gpt-6.2-sol', 'GPT 6.2 Sol'],
    ['gpt-5.4-2026-03-05', 'GPT 5.4'],
    ['gemini-4-neon', 'Gemini 4 Neon'],
    ['Not recorded', 'Not recorded'],
  ])('reads %s as %s', (id, name) => expect(modelName(id)).toBe(name));
});
