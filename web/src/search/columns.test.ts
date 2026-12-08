import { describe, expect, it } from 'vitest';
import type { Actor } from '@/data';
import { columnsOf, GO_TO, isSubPage, moveIn, RECENT_COL, resultColumns, TEAM, teamOf } from './columns';
import { pillsOf, type Group } from './results';
import type { SearchHit } from './define';

const hit = (key: string, title: string): SearchHit => ({ key, title, run: { id: 'shell.openView', input: { to: '/' } } });
const actor = (id: string, name: string, kind: Actor['kind'], more: Partial<Actor> = {}): Actor => ({ id, name, kind, ...more });

describe('Search columns with nothing typed (desktop)', () => {
  const base = {
    recent: [],
    pages: [
      ['/tasks', 'Tasks'],
      ['/company', 'Company'],
      ['/company/finance', 'Company, Finance'],
      ['/company/risk', 'Company, Risk'],
    ] as const,
    pipelines: [{ id: 'eng', name: 'Engineering' }],
    shown: (page: string) => page !== 'company/finance',
    actors: [],
  };

  it('lists the menu under Go to: a board under Tasks, a section page under its section, none the company runs off', () => {
    const [go] = columnsOf(base);
    expect(go!.name).toBe(GO_TO);
    expect(go!.hits.map((h) => [h.title, isSubPage(h)])).toEqual([
      ['Tasks', false],
      ['Tasks, Engineering', true],
      ['Company', false],
      ['Company, Risk', true],
    ]);
    expect(go!.hits[1]!.run).toEqual({ id: 'shell.goTo', input: { to: '/tasks/eng' } });
    // a board's name with a comma in it is its whole name
    const [ops] = columnsOf({ ...base, pipelines: [{ id: 'ops', name: 'Design, Ops' }] });
    expect(ops!.hits[1]!.name).toBe('Design, Ops');
  });

  it('keeps every Recent item, two tasks of one name too, and Team to people then agents by name, without the Assistant; empty columns go', () => {
    const cols = columnsOf({
      ...base,
      recent: [
        { name: 'Recent views', hits: [hit('view:a', 'Company › Strategy'), hit('view:b', 'Tasks › Engineering')] },
        { name: 'Recent', hits: [hit('task:4', 'Fix login'), hit('task:5', 'Fix login')] },
      ],
      actors: [
        actor('bot:z', 'Zed', 'agent'),
        actor('bot:tico', 'Tico', 'agent', { assistant: true }),
        actor('human:b', 'Bea', 'person'),
        actor('bot:a', 'Ada', 'agent', { slug: 'ada' }),
      ],
    });
    expect(cols.map((c) => c.name)).toEqual([RECENT_COL, GO_TO, TEAM]);
    expect(cols[0]!.hits.map((h) => h.key)).toEqual(['view:a', 'view:b', 'task:4', 'task:5']);
    expect(cols[2]!.hits.map((h) => h.title)).toEqual(['Bea', 'Ada', 'Zed']);
    expect(cols[2]!.hits[1]!.run.input).toEqual({ to: '/team/ada' });
    expect(columnsOf({ ...base, pages: [], pipelines: [] })).toEqual([]);
  });

  it('sorts Team once a directory read, not on every open', () => {
    const actors = [actor('bot:z', 'Zed', 'agent'), actor('human:b', 'Bea', 'person')];
    expect(teamOf(actors)).toBe(teamOf(actors));
    expect(teamOf([...actors])).not.toBe(teamOf(actors));
  });
});

describe('arrow keys over the columns', () => {
  const L = [1, 4, 2];
  it('goes up and down within a column, round', () => {
    expect(moveIn(L, null, 'ArrowDown')).toEqual({ col: 0, row: 0 });
    expect(moveIn(L, null, 'ArrowUp')).toEqual({ col: 0, row: 0 });
    expect(moveIn(L, { col: 1, row: 3 }, 'ArrowDown')).toEqual({ col: 1, row: 0 });
    expect(moveIn(L, { col: 1, row: 0 }, 'ArrowUp')).toEqual({ col: 1, row: 3 });
  });

  it('goes left and right across columns, round, at the same row or the shorter one’s last', () => {
    expect(moveIn(L, { col: 0, row: 0 }, 'ArrowRight')).toEqual({ col: 1, row: 0 });
    expect(moveIn(L, { col: 1, row: 3 }, 'ArrowRight')).toEqual({ col: 2, row: 1 });
    expect(moveIn(L, { col: 2, row: 1 }, 'ArrowRight')).toEqual({ col: 0, row: 0 });
    expect(moveIn(L, { col: 0, row: 0 }, 'ArrowLeft')).toEqual({ col: 2, row: 0 });
    expect(moveIn([], null, 'ArrowDown')).toBeNull();
  });
});

describe('Search columns with words typed (desktop, All)', () => {
  const g = (name: string, n = 1): Group => ({ name, hits: Array.from({ length: n }, (_, i) => hit(`${name}:${i}`, `${name} ${i}`)) });
  const cols = (groups: Group[]) => resultColumns(pillsOf(groups), groups).map((c) => [c.name, c.parts.map((p) => p.name), c.hits.length]);

  it('leads with People whenever a teammate is found, then the other kinds best first, a column each up to three', () => {
    expect(cols([g('Tasks', 3), g('Threads', 2), g('People')])).toEqual([
      ['People', ['People'], 1],
      ['Tasks', ['Tasks'], 3],
      ['Comments', ['Comments'], 2],
    ]);
    expect(cols([g('Settings'), g('Tasks')])).toEqual([
      ['Settings', ['Settings'], 1],
      ['Tasks', ['Tasks'], 1],
    ]);
  });

  it('places remaining kinds past the first three into the shortest column so no group is buried below the fold', () => {
    expect(cols([g('Tasks', 2), g('People'), g('Settings'), g('Files', 2), g('Actions')])).toEqual([
      ['People, Files', ['People', 'Files'], 3],
      ['Tasks', ['Tasks'], 2],
      ['Settings, Actions', ['Settings', 'Actions'], 2],
    ]);
    // Regression: query with two 1-item kinds plus heavy Tasks/Files balances across all three columns
    expect(cols([g('People', 1), g('Skills', 1), g('Files', 3), g('Tasks', 6), g('Meetings', 1)])).toEqual([
      ['People, Tasks', ['People', 'Tasks'], 7],
      ['Skills, Meetings', ['Skills', 'Meetings'], 2],
      ['Files', ['Files'], 3],
    ]);
  });
});
