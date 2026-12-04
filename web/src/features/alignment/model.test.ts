import { describe, expect, it } from 'vitest';
import type { Actor } from '@/data';
import type { TreeGoal } from '@/features/company/exports';
import type { Update } from '@/features/threads/exports';
import { atRisk, cadenceLabel, companyGoals, goalsByOwner, latestByAuthor, myTeam, nextColour, orgRows, placeGoal, shownRows, stepGoal } from './model';
import { alignmentSearch, fromGoals, fromUpdates } from './routing';

/* Alignment's rules apart from drawing: the chart from reports_to, My team, the filters, colours, cadence and the
   moves. Made-up teammates at Acme only. */

const person = (id: string, name: string, reportsTo?: string): Actor => ({ id: `human:${id}`, kind: 'person', name, ...(reportsTo && { reportsTo: `human:${reportsTo}` }) });
const agent = (slug: string, name: string, reportsTo: string): Actor => ({ id: `bot:${slug}`, kind: 'agent', name, slug, reportsTo });
const goal = (id: string, owner: string, more: Partial<TreeGoal> = {}): TreeGoal =>
  ({ id, title: `Goal ${id}`, owner_id: owner, parent_id: null, rank: null, status: null, created_at: `2026-11-0${id.length}T00:00:00Z`, kpis: [], open_tasks: 0, ...more }) as TreeGoal;
const update = (id: string, bot: string, more: Partial<Update> = {}): Update => ({ id, bot, kind: 'daily', created_at: '2026-12-01T00:00:00Z', headline: `Update ${id}`, ...more }) as Update;

const ANA = person('ana', 'Ana');
const BO = person('bo', 'Bo', 'ana');
const CY = person('cy', 'Cy', 'ana');
const DEV = person('dev', 'Dev', 'bo');
const OPS = agent('ops', 'Ops', 'human:bo');
const TICO: Actor = { id: 'bot:tico', kind: 'agent', name: 'Tico', assistant: true };
const OLD: Actor = { id: 'bot:old', kind: 'agent', name: 'Old', lifecycle: 'archived' };
const ALL = [OPS, DEV, CY, BO, ANA, TICO, OLD];
const dir = { byId: Object.fromEntries(ALL.flatMap((a) => [[a.id, a], ...(a.slug ? [[a.slug, a]] : [])])) as Record<string, Actor> };

describe('the chart', () => {
  it('draws each teammate under their manager, people before agents, never the Assistant or an archived agent', () => {
    const rows = orgRows(ALL);
    expect(rows.map((r) => `${'  '.repeat(r.depth)}${r.actor.name}`)).toEqual(['Ana', '  Bo', '    Dev', '    Ops', '  Cy']);
    expect(rows.find((r) => r.actor.name === 'Bo')).toMatchObject({ reports: 2, above: ['human:ana'] });
  });

  it('draws a reports_to loop once, at the top', () => {
    const rows = orgRows([person('x', 'X', 'y'), person('y', 'Y', 'x')]);
    expect(rows.map((r) => [r.actor.name, r.depth])).toEqual([
      ['X', 0],
      ['Y', 1],
    ]);
  });
});

describe('My team', () => {
  const rows = orgRows(ALL);
  it('is the viewer and everyone under them', () => {
    expect([...myTeam(rows, 'human:bo')].sort()).toEqual(['bot:ops', 'human:bo', 'human:dev']);
  });
  it('with no one under the viewer, is the viewer and the teammates who share their manager, so it is never blank', () => {
    expect([...myTeam(rows, 'human:cy')].sort()).toEqual(['human:bo', 'human:cy']);
  });
  it('is everyone for a viewer not on the chart', () => {
    expect(myTeam(rows, 'human:owner').size).toBe(rows.length);
  });
});

describe('filters', () => {
  const rows = orgRows(ALL);
  const goals = goalsByOwner([goal('g1', 'human:dev', { status: 'red' }), goal('g22', 'human:cy', { title: 'Ship the Acme app' }), goal('g333', 'bot:ops', { status: 'green' })], dir);
  const latest = latestByAuthor([update('u1', 'ops', { body: 'Invoices are late' })], dir);
  const f = { scope: 'all' as const, risk: false, words: '', folded: new Set<string>() };
  const names = (s: ReturnType<typeof shownRows>) => s.map((x) => `${x.row.actor.name}${x.context ? '*' : ''}`);

  it('Yellow & red keeps the teammates with such a goal, and their managers as context', () => {
    expect(names(shownRows(rows, { ...f, risk: true }, new Set(), goals, latest))).toEqual(['Ana*', 'Bo*', 'Dev']);
  });
  it('Search finds a name, a goal title or an update', () => {
    expect(names(shownRows(rows, { ...f, words: 'acme' }, new Set(), goals, latest))).toEqual(['Ana*', 'Cy']);
    expect(names(shownRows(rows, { ...f, words: 'invoices' }, new Set(), goals, latest))).toEqual(['Ana*', 'Bo*', 'Ops']);
  });
  it('a folded manager hides everyone under it; My team keeps to the team', () => {
    expect(names(shownRows(rows, { ...f, folded: new Set(['human:bo']) }, new Set(), goals, latest))).toEqual(['Ana', 'Bo', 'Cy']);
    expect(names(shownRows(rows, { ...f, scope: 'team' }, myTeam(rows, 'human:bo'), goals, latest))).toEqual(['Bo', 'Dev', 'Ops']);
  });
  it('a goal is at risk by its colour, or with no colour by its latest check-in', () => {
    expect(atRisk(goal('a', 'x', { status: 'yellow' }))).toBe(true);
    expect(atRisk(goal('a', 'x', { status: 'green', checkin: { signal: 'off_track' } as never }))).toBe(false);
    expect(atRisk(goal('a', 'x', { checkin: { signal: 'at_risk' } as never }))).toBe(true);
  });
});

describe('goals and updates', () => {
  it('keys goals by the directory’s id, live ones only, in rank order; the company’s apart', () => {
    const all = [goal('g1', 'ops', { rank: 2 }), goal('g2', 'bot:ops', { rank: 1 }), goal('g3', 'bot:ops', { status: 'done' }), goal('g4', 'company')];
    expect(goalsByOwner(all, dir).get('bot:ops')?.map((g) => g.id)).toEqual(['g2', 'g1']);
    expect(companyGoals(all).map((g) => g.id)).toEqual(['g4']);
  });
  it('takes each author’s newest update that is not archived', () => {
    const l = latestByAuthor([update('u3', 'ops', { archived: true }), update('u2', 'ops'), update('u1', 'ops'), update('u0', 'human:ana')], dir);
    expect(l.get('bot:ops')?.id).toBe('u2');
    expect(l.get('human:ana')?.id).toBe('u0');
  });
  it('cycles a dot green, yellow, red and back; an uncoloured goal starts at green', () => {
    expect([null, 'green', 'yellow', 'red'].map(nextColour)).toEqual(['green', 'yellow', 'red', 'green']);
  });
  it('names a cadence by its days, never Every', () => {
    expect([1, 3, 7, 14, 30].map(cadenceLabel)).toEqual(['1-day', '3-day', '7-day', '14-day', '30-day']);
  });
  it('places a dropped goal before another, or last; Alt+Arrow steps it, stopping at the ends', () => {
    expect(placeGoal(['a', 'b', 'c'], 'c', 'a')).toEqual(['c', 'a', 'b']);
    expect(placeGoal(['a', 'b'], 'x', null)).toEqual(['a', 'b', 'x']);
    expect(stepGoal(['a', 'b', 'c'], 'b', -1)).toEqual(['b', 'a', 'c']);
    expect(stepGoal(['a', 'b'], 'a', -1)).toBeNull();
  });
});

describe('the address', () => {
  it('keeps open, scope, status, q, goal and panel; an old update link opens its update; day is dropped', () => {
    expect(alignmentSearch({ update: 'u1', day: '2026-12-01', scope: 'all', status: 'at_risk', q: ' acme ', goal: 'g1', panel: 'proposals', x: 1 })).toEqual({
      open: 'u1',
      scope: 'all',
      status: 'at_risk',
      q: 'acme',
      goal: 'g1',
      panel: 'proposals',
    });
    expect(alignmentSearch({ scope: 'team', status: 'red' })).toEqual({});
  });
  it('sends old Updates and Goals addresses on: a KPI to Growth, a goal to its row', () => {
    expect(fromUpdates({ open: 'u1', day: 'x' })).toEqual({ open: 'u1' });
    expect(fromUpdates({ update: 'u2' })).toEqual({ open: 'u2' });
    expect(fromUpdates({})).toEqual({});
    expect(fromGoals('kpi:k1')).toEqual({ to: '/company/growth', search: { panel: 'kpi:k1' } });
    expect(fromGoals('goal:g1')).toEqual({ to: '/alignment', search: { goal: 'g1' } });
    expect(fromGoals(undefined)).toEqual({ to: '/alignment', search: {} });
  });
});
