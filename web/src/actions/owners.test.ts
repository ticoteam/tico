import type { AnyRouter } from '@tanstack/react-router';
import { describe, expect, it, vi } from 'vitest';
import { allActions, allSources, ownersFile, ownersOf } from './all';
import { EAGER_FILES, LAZY, loadAction, ownerOf, registry } from './registry';
import { runIn } from './run';
import { isAction } from './types';
import ownersText from './owners.ts?raw';

// the real modules, so feature actions that set up their queries on load still find what they use
vi.mock('@/data', async (real) => {
  const { QueryClient } = await import('@tanstack/react-query');
  return { ...(await real<object>()), queryClient: new QueryClient() };
});
vi.mock('@/search', async (real) => ({ ...(await real<object>()), openSearch: vi.fn() }));

/* The app loads each area's actions the first time one is asked for (registry.ts). owners.ts says which file holds an
   id; a stale one would send a Tico request or a press to the wrong file, and the action would be unknown. */

const lazyActions = () =>
  Object.entries(allSources())
    .filter(([file]) => !EAGER_FILES.includes(file))
    .flatMap(([file, mod]) => Object.values(mod ?? {}).flatMap((v) => (isAction(v) ? [{ file, a: v }] : [])));

describe('the lazy action registry', () => {
  it('owners.ts is what gen-screen-actions writes from the actions files (npm run gen:screen-actions)', () => {
    expect(ownersText).toBe(ownersFile(ownersOf(allSources())));
  });

  it('finds the file of every action that loads with its area, and every such file is one it can load', () => {
    const lazy = lazyActions();
    expect(lazy.length).toBeGreaterThan(300);
    for (const { file, a } of lazy) expect(ownerOf(a.id), a.id).toBe(file);
    for (const { file } of lazy) expect(Object.keys(LAZY)).toContain(file);
  });

  it('keeps shortcuts on the actions loaded with the app: the key listener reads those alone', () => {
    for (const { a } of lazyActions()) expect(a.keys, a.id).toBeUndefined();
  });

  it('starts with the base, calls and notices actions only, and loads an area when one of its actions is asked for', async () => {
    expect(registry.has('shell.goTo')).toBe(true);
    expect(registry.has('calls.start')).toBe(true);
    expect(registry.has('notices.openBilling')).toBe(true);
    expect(registry.has('support.open')).toBe(false);
    expect((await loadAction('support.open'))?.id).toBe('support.open');
    expect(registry.has('support.send')).toBe(true);
    expect(await loadAction('support.noSuchThing')).toBeUndefined();
    expect(await loadAction('nosuch.area')).toBeUndefined();
  });

  it('a press on an action not loaded yet loads its file and runs it', async () => {
    expect(registry.has('routines.new')).toBe(false);
    const navigate = vi.fn(async () => {});
    const r = await runIn(registry, 'routines.new', {}, 'click', { navigate } as unknown as AnyRouter);
    expect(r.ok).toBe(true);
    expect(navigate).toHaveBeenCalled();
  });

  it('runs a loaded action inside the press itself, before anything is awaited (a tab or the microphone needs it)', () => {
    const open = vi.spyOn(window, 'open').mockReturnValue(null);
    try {
      void runIn(registry, 'notices.openBilling', {}, 'click', {} as AnyRouter);
      expect(open).toHaveBeenCalledTimes(1);
    } finally {
      open.mockRestore();
    }
  });

  it('holds every action the app defines once all are loaded', async () => {
    const { loadAllActions } = await import('./registry');
    expect([...(await loadAllActions()).keys()].sort()).toEqual([...allActions().keys()].sort());
  });
});
