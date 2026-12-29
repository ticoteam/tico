import { describe, expect, it } from 'vitest';
import type { Actor } from '@/data';
import type { TreeGoal } from '@/features/company/exports';
import type { Update } from '@/features/threads/exports';
import { atRisk, cadenceLabel, companyGoals, goalsByOwner, latestByAuthor, moveTargets, myTeam, nextColour, orgRows, placeGoal, shownRows, stepGoal } from './model';
import { alignmentSearch, fromGoals, fromUpdates } from './routing';

/* Alignment's rules apart from drawing: the chart from org_parent (else reports_to), My team, the filters, colours, cadence and the
   moves. Made-up teammates at Acme only. */

const person = (id: string, name: string, reportsTo?: string): Actor => ({ id: `human:${id}`, kind: 'person', name, ...(reportsTo && { reportsTo: `human:${reportsTo}` }) });
const agent = (slug: string, name: string, reportsTo: string): Actor => ({ id: `bot:${slug}`, kind: 'agent', name, slug, reportsTo });
const goal = (id: string, owner: string, more: Partial<TreeGoal> = {}): TreeGoal =>
  ({ id, title: `Goal ${id}`, owner_id: owner, parent_id: null, rank: null, status: null, created_at: `2026-11-0${id.length}T00:00:00Z`, open_tasks: 0, ...more }) as TreeGoal;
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

describe('Move to', () => {
  it('offers the lists the viewer may put in order, each goal going last so no goal there moves', () => {
    const rows = orgRows(ALL);
    const goals = goalsByOwner([goal('g1', 'human:bo', { rank: 1 }), goal('g2', 'human:dev', { rank: 1 })], dir);
    const bo = (r: Parameters<Parameters<typeof moveTargets>[3]>[0]) => !!r && (r.actor.id === 'human:bo' || r.above.includes('human:bo'));
    expect(moveTargets(rows, goals, [], bo)).toEqual([
      { owner: 'human:bo', name: 'Bo', order: ['g1'] },
      { owner: 'human:dev', name: 'Dev', order: ['g2'] },
      { owner: 'bot:ops', name: 'Ops', order: [] },
    ]);
    // the company's owner may put every list in order, the company's first
    expect(moveTargets(rows, goals, [goal('g0', 'company')], () => true).map((t) => t.name)).toEqual(['Company', 'Ana', 'Bo', 'Dev', 'Ops', 'Cy']);
  });
});

describe('the chart', () => {
  it('draws each teammate under their manager, people before agents, never the Assistant or an archived agent', () => {
    const rows = orgRows(ALL);
    expect(rows.map((r) => `${'  '.repeat(r.depth)}${r.actor.name}`)).toEqual(['Ana', '  Bo', '    Dev', '    Ops', '  Cy']);
    expect(rows.find((r) => r.actor.name === 'Bo')).toMatchObject({ reports: 2, above: ['human:ana'] });
  });

  it('hangs each teammate where the server places it (org_parent), so My team matches the server’s chart', () => {
    // Ops names a manager that is archived and Eve none at all: the server hangs them under Bo and Ana. From reports_to
    // alone they would start branches of their own, and Kit, under Ops, would leave Bo's team with it.
    const ops: Actor = { ...OPS, reportsTo: 'bot:old', orgParent: 'human:bo' };
    const eve: Actor = { id: 'bot:eve', kind: 'agent', name: 'Eve', slug: 'eve', orgParent: 'human:ana' };
    const kit: Actor = { id: 'bot:kit', kind: 'agent', name: 'Kit', slug: 'kit', reportsTo: 'bot:ops', orgParent: 'bot:ops' };
    const top: Actor = { ...ANA, orgParent: '' };
    const rows = orgRows([top, { ...BO, orgParent: 'human:ana' }, { ...CY, orgParent: 'human:ana' }, { ...DEV, orgParent: 'human:bo' }, ops, eve, kit, OLD]);
    expect(rows.map((r) => `${'  '.repeat(r.depth)}${r.actor.name}`)).toEqual(['Ana', '  Bo', '    Dev', '    Ops', '      Kit', '  Cy', '  Eve']);
    expect([...myTeam(rows, 'human:bo')]).toEqual(['human:bo', 'human:dev', 'bot:ops', 'bot:kit']);
  });

  it('lists a manager’s reports in their saved order, agents and people alike, before any with no place', () => {
    const at = (a: Actor, reportPosition: number): Actor => ({ ...a, reportPosition });
    const names = (actors: Actor[]) => orgRows(actors).map((r) => `${'  '.repeat(r.depth)}${r.actor.name}`);
    expect(names([ANA, at(CY, 0), at(BO, 1), at(OPS, 0), at(DEV, 1)])).toEqual(['Ana', '  Cy', '  Bo', '    Ops', '    Dev']);
    // Ops hangs from Ana here, not from the manager it was placed under: that place says nothing about Ana's reports
    expect(names([ANA, BO, CY, at({ ...OPS, orgParent: 'human:ana' }, 0)])).toEqual(['Ana', '  Bo', '  Cy', '  Ops']);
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
  it('names a cadence in hours by its hours or whole days, never Every, and 0 as Off', () => {
    expect([1, 4, 12, 24, 72, 168, 720, 36, 0].map(cadenceLabel)).toEqual(['1-hour', '4-hour', '12-hour', '1-day', '3-day', '7-day', '30-day', '36-hour', 'Off']);
  });
  it('places a dropped goal before another, or last; Alt+Arrow steps it, stopping at the ends', () => {
    expect(placeGoal(['a', 'b', 'c'], 'c', 'a')).toEqual(['c', 'a', 'b']);
    expect(placeGoal(['a', 'b'], 'x', null)).toEqual(['a', 'b', 'x']);
    expect(stepGoal(['a', 'b', 'c'], 'b', -1)).toEqual(['b', 'a', 'c']);
    expect(stepGoal(['a', 'b'], 'a', -1)).toBeNull();
  });
});

describe('the address', () => {
  it('keeps open, scope, status, q and goal; an old update link opens its update; day is dropped', () => {
    expect(alignmentSearch({ update: 'u1', day: '2026-12-01', scope: 'all', status: 'at_risk', q: ' acme ', goal: 'g1', panel: 'proposals', x: 1 })).toEqual({
      open: 'u1',
      scope: 'all',
      status: 'at_risk',
      q: 'acme',
      goal: 'g1',
    });
    expect(alignmentSearch({ scope: 'team', status: 'red' })).toEqual({});
  });
  it('sends old Updates and Goals addresses on: a goal to its row', () => {
    expect(fromUpdates({ open: 'u1', day: 'x' })).toEqual({ open: 'u1' });
    expect(fromUpdates({ update: 'u2' })).toEqual({ open: 'u2' });
    expect(fromUpdates({})).toEqual({});
    expect(fromGoals('goal:g1')).toEqual({ to: '/alignment', search: { goal: 'g1' } });
    expect(fromGoals('kpi:k1')).toEqual({ to: '/alignment', search: {} });
    expect(fromGoals(undefined)).toEqual({ to: '/alignment', search: {} });
  });
});
