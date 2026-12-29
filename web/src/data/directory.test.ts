import { QueryClientProvider } from '@tanstack/react-query';
import { act, renderHook, waitFor } from '@testing-library/react';
import { createElement, type ReactNode } from 'react';
import { afterEach, describe, expect, it } from 'vitest';
import type { GetOrgResponse } from '@/api/schema';
import { buildDirectory, identitiesOf, useActor, useActorIdentity, useDirectory, useDirectoryShape, useFace, useIdentities, useWorking, withStatus, withStatuses, type Directory } from './directory';
import { keys } from './keys';
import { queryClient } from './query-client';

afterEach(() => queryClient.clear());

const access = { see: true, read: true, write: true, manage: false };
const org = {
  people: [{ id: 'p1', name: 'Dana Whit', title: 'Founder', team: 'g1', org_parent: '' }],
  bots: [
    { id: 'builder', display_name: 'Builder', team: 'g1', status: 'active', org_parent: 'g:g1', access },
    { id: 'p1', display_name: 'Same slug', status: 'active', org_parent: '', access },
  ],
  org_groups: [{ id: 'g1', name: 'Engineering' }],
  seats: [],
  teams: {},
} as unknown as GetOrgResponse;

const dir = () => buildDirectory(org, [{ bot: 'builder', state: 'running', focus: 'Fixing the login page' }]);

describe('directory', () => {
  it('names people and agents, with team names and status lines', () => {
    const d = dir();
    expect(d.byId['human:p1']).toMatchObject({ kind: 'person', name: 'Dana Whit', title: 'Founder', team: 'Engineering' });
    expect(d.byId['bot:builder']).toMatchObject({
      kind: 'agent',
      name: 'Builder',
      slug: 'builder',
      team: 'Engineering',
      status: 'Fixing the login page',
      working: true,
    });
    expect(d.byId['human:p1']?.hue).toBe(buildDirectory(org, []).byId['human:p1']?.hue);
  });

  it('answers bare ids: an agent slug first, a person id where no agent has it', () => {
    const d = dir();
    expect(d.byId['builder']).toBe(d.byId['bot:builder']);
    expect(d.byId['p1']).toBe(d.byId['bot:p1']);
    expect(d.actors).toHaveLength(3);
  });

  it('reads who each one reports to, the teams in their order with their leads, and the Assistant', () => {
    const d = buildDirectory(
      {
        people: [
          { id: 'p1', name: 'Dana Whit', team: 'g1', reports_to: '' },
          { id: 'p2', name: 'Lee Park', team: 'g2', reports_to: 'p1' },
        ],
        bots: [
          { id: '0190-em', slug: 'em', display_name: 'Engineering Manager', team: 'g1', reports_to: 'human:p1', access },
          { id: '0191-qa', slug: 'qa', display_name: 'QA Owner', team: 'g1', reports_to: 'em', access },
          { id: '0192-ops', slug: 'ops', display_name: 'Ops', team: '', reports_to: 'p1', access },
          { id: 'assistant', slug: 'assistant', display_name: 'Assistant', template: 'assistant', reports_to: 'human:p1', access },
          { id: '0193-lost', slug: 'lost', display_name: 'Lost', team: 'g9', reports_to: 'nobody', access },
        ],
        org_groups: [
          { id: 'g1', name: 'Engineering', parent: '', order: 1, lead: 'bot:0190-em' },
          { id: 'g2', name: 'Platform', parent: 'g1', order: 2, lead: 'person:p2' },
        ],
        seats: [],
        teams: {},
      } as unknown as GetOrgResponse,
      [],
    );
    expect(d.byId['human:p2']).toMatchObject({ teamId: 'g2', reportsTo: 'human:p1' });
    expect(d.byId['bot:0190-em']).toMatchObject({ teamId: 'g1', reportsTo: 'human:p1' });
    // a slug, and a bare person id, read as who they name
    expect(d.byId['bot:0191-qa']?.reportsTo).toBe('bot:0190-em');
    expect(d.byId['bot:0192-ops']?.reportsTo).toBe('human:p1');
    expect(d.byId['bot:0192-ops']?.teamId).toBeUndefined();
    expect(d.byId['bot:assistant']?.assistant).toBe(true);
    // no one there, no team there: neither is kept
    expect([d.byId['bot:0193-lost']?.reportsTo, d.byId['bot:0193-lost']?.teamId]).toEqual([undefined, undefined]);
    expect(d.teams).toEqual([
      { id: 'g1', name: 'Engineering', parent: '', order: 1, lead: 'bot:0190-em' },
      { id: 'g2', name: 'Platform', parent: 'g1', order: 2, lead: 'human:p2' },
    ]);
  });

  it('places each one where the server hangs it, a department stepped through to the person it reports to', () => {
    const placed = {
      ...org,
      people: [...org.people, { id: 'p2', name: 'Ira', org_parent: 'p:p1' }],
      bots: [...org.bots, { id: 'qa', display_name: 'QA', status: 'active', org_parent: 'b:gone', access }],
      org_groups: [{ id: 'g1', name: 'Engineering', reports_to: 'p2' }],
    } as unknown as GetOrgResponse;
    const d = buildDirectory(placed, []);
    expect([d.byId['human:p1']?.orgParent, d.byId['human:p2']?.orgParent]).toEqual(['', 'human:p1']);
    expect(d.byId['bot:builder']?.orgParent).toBe('human:p2');
    expect(d.byId['bot:qa']?.orgParent).toBe(''); // a manager not in the directory: the top
  });

  it('keeps each one’s saved place among their manager’s reports, the first (0) too, and none where nobody ordered them', () => {
    const ordered = {
      ...org,
      people: [{ id: 'p1', name: 'Dana Whit', org_parent: '', report_position: null }],
      bots: [{ id: 'builder', display_name: 'Builder', status: 'paused', reports_to: 'human:p1', report_position: 0, org_parent: 'p:p1', access }],
    } as unknown as GetOrgResponse;
    const d = buildDirectory(ordered, []);
    expect(d.byId['bot:builder']).toMatchObject({ reportsTo: 'human:p1', reportPosition: 0, lifecycle: 'paused' });
    expect(d.byId['human:p1']?.reportPosition).toBeUndefined();
  });

  it('changes only the one agent whose status moved and preserves teams', () => {
    const d = dir();
    expect(d.teams).toEqual([{ id: 'g1', name: 'Engineering', parent: '', order: 0, lead: '' }]);
    expect(withStatus(d, 'builder', { bot: 'builder', state: 'running', focus: 'Fixing the login page' })).toBe(d);
    const next = withStatus(d, 'builder', { bot: 'builder', state: 'idle', focus: '' }) as Directory;
    expect(next.byId['bot:builder']).toMatchObject({ status: undefined, working: false });
    expect(next.byId['builder']).toBe(next.byId['bot:builder']);
    expect(next.byId['human:p1']).toBe(d.byId['human:p1']);
    expect(next.teams).toBe(d.teams);
    expect(withStatus(d, 'newcomer', null)).toBeNull();
  });

  it('applies a frame of status lines at once, the last line of an agent winning', () => {
    const d = dir();
    const next = withStatuses(d, [
      ['builder', { bot: 'builder', state: 'idle', focus: 'Done' }],
      ['p1', { bot: 'p1', state: 'running', focus: 'Reading mail' }],
      ['builder', { bot: 'builder', state: 'running', focus: 'Fixing the signup page' }],
    ]) as Directory;
    expect(next.byId['bot:builder']).toMatchObject({ status: 'Fixing the signup page', working: true });
    expect(next.byId['builder']).toBe(next.byId['bot:builder']);
    expect(next.byId['bot:p1']).toMatchObject({ status: 'Reading mail', working: true });
    expect(next.byId['p1']).toBe(next.byId['bot:p1']);
    expect(next.byId['human:p1']).toBe(d.byId['human:p1']);
    expect(next.actors.filter((a) => a.kind === 'agent')).toEqual([next.byId['bot:builder'], next.byId['bot:p1']]);
    // a frame that ends where it began changes nothing; one naming an agent not held reads the directory again
    expect(withStatuses(d, [['builder', null], ['builder', { bot: 'builder', state: 'running', focus: 'Fixing the login page' }]])).toBe(d);
    expect(withStatuses(d, [['builder', null], ['newcomer', null]])).toBeNull();
  });

  it('keeps a row still when another agent changes', () => {
    queryClient.setQueryData(keys.directory(), dir());
    const wrapper = ({ children }: { children: ReactNode }) => createElement(QueryClientProvider, { client: queryClient }, children);
    let renders = 0;
    const { result } = renderHook(
      () => {
        renders++;
        return useActor('human:p1');
      },
      { wrapper },
    );
    expect(result.current?.name).toBe('Dana Whit');
    const before = renders;
    act(() => {
      queryClient.setQueryData(keys.directory(), (d: Directory | undefined) => d && withStatus(d, 'builder', null));
    });
    expect(renders).toBe(before);
  });

  it('draws a selected part again only when that part changes', () => {
    queryClient.setQueryData(keys.directory(), dir());
    const wrapper = ({ children }: { children: ReactNode }) => createElement(QueryClientProvider, { client: queryClient }, children);
    let renders = 0;
    const select = (d: Directory) => !!d.byId['bot:builder'];
    const { result } = renderHook(
      () => {
        renders++;
        return useDirectory(select);
      },
      { wrapper },
    );
    expect(result.current).toBe(true);
    const before = renders;
    act(() => {
      queryClient.setQueryData(keys.directory(), (d: Directory | undefined) => d && withStatus(d, 'builder', null));
    });
    expect(renders).toBe(before);
  });

  it('keeps the org shape the same object while an agent starts and stops working', async () => {
    queryClient.setQueryData(keys.directory(), buildDirectory(org, []));
    const wrapper = ({ children }: { children: ReactNode }) => createElement(QueryClientProvider, { client: queryClient }, children);
    const { result } = renderHook(() => ({ shape: useDirectoryShape(), working: useWorking('bot:builder') }), { wrapper });
    const shape = result.current.shape;
    expect(shape?.actors.some((a) => a.id === 'bot:builder')).toBe(true);
    expect(result.current.working).toBe(false);
    await act(async () => {
      queryClient.setQueryData(keys.directory(), (d: Directory | undefined) => d && withStatus(d, 'builder', { bot: 'builder', state: 'running', focus: 'Fixing the login page' }));
    });
    await waitFor(() => expect(result.current.working).toBe(true));
    expect(result.current.shape).toBe(shape);
    await act(async () => {
      queryClient.setQueryData(keys.directory(), buildDirectory({ ...org, org_groups: [{ id: 'g1', name: 'Platform' }] } as unknown as GetOrgResponse, []));
    });
    await waitFor(() => expect(result.current.shape).not.toBe(shape));
  });

  it('answers the same identities while only status lines change, with every alias kept', () => {
    const d = dir();
    const ids = identitiesOf(d);
    expect(ids.byId['bot:builder']).toEqual({ id: 'bot:builder', kind: 'agent', name: 'Builder', slug: 'builder', avatar: null, team: 'Engineering', teamId: 'g1', hue: d.byId['bot:builder']!.hue, lifecycle: 'active', orgParent: '' });
    expect(ids.byId['builder']).toBe(ids.byId['bot:builder']);
    // a bare id an agent has answers the agent, as byId does; the person keeps their own id form
    expect(ids.byId['p1']).toBe(ids.byId['bot:p1']);
    expect(ids.byId['human:p1']?.name).toBe('Dana Whit');
    expect(ids.actors.map((a) => a.id)).toEqual(d.actors.map((a) => a.id));
    const focused = withStatuses(d, [['builder', { bot: 'builder', state: 'idle', focus: 'Reviewing' }]])!;
    expect(focused).not.toBe(d);
    expect(identitiesOf(focused)).toBe(ids);
    const renamed = buildDirectory({ ...org, bots: [{ ...org.bots[0]!, display_name: 'Maker' }, org.bots[1]!] } as unknown as GetOrgResponse, []);
    expect(identitiesOf(renamed).byId['builder']?.name).toBe('Maker');
  });

  it('a face is blank until the directory is read, then theirs; one it does not hold goes by the name given, else its id', async () => {
    queryClient.setQueryDefaults(keys.directory(), { enabled: false });
    const wrapper = ({ children }: { children: ReactNode }) => createElement(QueryClientProvider, { client: queryClient }, children);
    const { result } = renderHook(() => ({ one: useFace('bot:builder'), gone: useFace('bot:old-hand'), guest: useFace('human:x', 'Gia Moss') }), { wrapper });
    expect(result.current.one).toMatchObject({ kind: 'agent', blank: true, hue: undefined });
    act(() => void queryClient.setQueryData(keys.directory(), dir()));
    await waitFor(() => expect(result.current.one).toEqual({ kind: 'agent', name: 'Builder', hue: dir().byId['bot:builder']!.hue, blank: false }));
    expect(result.current.gone).toEqual({ kind: 'agent', name: 'Old hand', hue: undefined, blank: false });
    expect(result.current.guest).toEqual({ kind: 'person', name: 'Gia Moss', hue: undefined, blank: false });
  });

  it('draws a name or a face again on a rename, never on that agent’s turn', async () => {
    queryClient.setQueryData(keys.directory(), dir());
    const wrapper = ({ children }: { children: ReactNode }) => createElement(QueryClientProvider, { client: queryClient }, children);
    let renders = 0;
    const { result } = renderHook(
      () => {
        renders++;
        return { one: useActorIdentity('builder'), all: useIdentities() };
      },
      { wrapper },
    );
    expect(result.current.one?.name).toBe('Builder');
    const before = renders;
    const all = result.current.all;
    await act(async () => {
      queryClient.setQueryData(keys.directory(), (d: Directory | undefined) => d && withStatus(d, 'builder', { bot: 'builder', state: 'idle', focus: 'Reviewing' }));
    });
    await act(async () => {
      queryClient.setQueryData(keys.directory(), (d: Directory | undefined) => d && withStatus(d, 'builder', { bot: 'builder', state: 'running', focus: 'Writing' }));
    });
    expect(renders).toBe(before);
    expect(result.current.all).toBe(all);
    await act(async () => {
      queryClient.setQueryData(keys.directory(), buildDirectory({ ...org, bots: [{ ...org.bots[0]!, display_name: 'Maker' }, org.bots[1]!] } as unknown as GetOrgResponse, []));
    });
    await waitFor(() => expect(result.current.one?.name).toBe('Maker'));
  });

  it('tells only the face whose agent flipped, through one cache listener, not a query observer per face', async () => {
    const two = { ...org, bots: [...org.bots, { id: 'writer', display_name: 'Writer', status: 'active', org_parent: '', access }] } as unknown as GetOrgResponse;
    queryClient.setQueryData(keys.directory(), buildDirectory(two, []));
    const wrapper = ({ children }: { children: ReactNode }) => createElement(QueryClientProvider, { client: queryClient }, children);
    const draws = { builder: 0, writer: 0 };
    const builder = renderHook(() => (draws.builder++, useWorking('bot:builder')), { wrapper });
    const writer = renderHook(() => (draws.writer++, useWorking('writer')), { wrapper });
    expect(queryClient.getQueryCache().find({ queryKey: keys.directory(), exact: true })?.getObserversCount()).toBe(0);
    const before = { ...draws };
    await act(async () => {
      queryClient.setQueryData(keys.directory(), (d: Directory | undefined) => d && withStatus(d, 'builder', { bot: 'builder', state: 'running' }));
    });
    expect(builder.result.current).toBe(true);
    expect(writer.result.current).toBe(false);
    expect(draws.writer).toBe(before.writer);
    // a status line that changes no flag (only the focus) tells no face
    const after = { ...draws };
    await act(async () => {
      queryClient.setQueryData(keys.directory(), (d: Directory | undefined) => d && withStatus(d, 'builder', { bot: 'builder', state: 'running', focus: 'Reviewing' }));
    });
    expect(draws).toEqual(after);
    // the directory dropped (sign-out): nobody runs
    await act(async () => queryClient.clear());
    expect(builder.result.current).toBe(false);
  });
});
