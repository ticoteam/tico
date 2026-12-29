import { afterEach, describe, expect, it, vi } from 'vitest';
import type { Ctx } from '@/actions';
import { allActions } from '@/actions/all';
import { callWindowControls, desktop, desktopApp, haptic, hasCallWindow, nativeCalls, openCallWindow, watchCallWindow, type TicoDesktop } from '@/desktop';

// The page checks each member of the bridge it uses, never the bridge alone: the iPhone app has a bridge with no small
// call window and no updater, and only it has a native call and haptics. Electron and a browser behave as before.

const companies = () => ({ list: vi.fn(async () => []), switchTo: vi.fn(async () => {}), add: vi.fn(), remove: vi.fn(), reportSelf: vi.fn(), onChange: vi.fn(() => () => {}) });

const electron = () =>
  ({
    version: '2.0.0',
    platform: 'mac',
    companies: companies(),
    setBadge: vi.fn(),
    callWindow: { open: vi.fn(async () => {}), close: vi.fn(async () => {}), setOnTop: vi.fn(async () => {}), onState: vi.fn(() => () => {}) },
    app: { updateState: vi.fn(), restartToUpdate: vi.fn(async () => {}), checkForUpdates: vi.fn(), showLog: vi.fn(), logTail: vi.fn(), openAtLogin: vi.fn() },
  }) satisfies TicoDesktop;

const iphone = () =>
  ({
    version: '1.0',
    platform: 'ios',
    companies: companies(),
    setBadge: vi.fn(),
    calls: { join: vi.fn(), leave: vi.fn(), setMuted: vi.fn(), showRoutes: vi.fn(), showScreen: vi.fn(), watchLevels: vi.fn(), current: vi.fn(), onState: vi.fn(() => () => {}) },
    haptic: vi.fn(),
  }) satisfies TicoDesktop;

const install = (t: TicoDesktop | null) => {
  if (t) (window as { tico?: TicoDesktop }).tico = t;
  return t;
};

const ctx = (via: Ctx['via'] = 'click', path = '/call/c1', search = '?window=1') =>
  ({ via, queryClient: {}, router: { state: { location: { pathname: path, searchStr: search } } } }) as unknown as Ctx;

afterEach(() => {
  delete (window as { tico?: TicoDesktop }).tico;
});

const actions = allActions();
const action = (id: string) => {
  const a = actions.get(id);
  if (!a) throw new Error(`no action ${id}`);
  return a;
};

describe.each([
  ['a browser', () => null, { app: false, window: false, native: false }],
  ['the desktop app', electron, { app: true, window: true, native: false }],
  ['the iPhone app', iphone, { app: false, window: false, native: true }],
])('in %s', (_where, make, has) => {
  it('each feature shows where its bridge member is', async () => {
    install(make());
    expect(!!desktopApp()).toBe(has.app);
    expect(hasCallWindow()).toBe(has.window);
    expect(!!callWindowControls()).toBe(has.window);
    expect(!!nativeCalls()).toBe(has.native);
    if (!has.window) await expect(openCallWindow('c1')).rejects.toThrow('only the desktop app');
    const stop = watchCallWindow(vi.fn());
    expect(typeof stop).toBe('function');
    stop();
  });

  it('the actions for the small window and the updater are offered only where they work', () => {
    install(make());
    expect(!!action('shell.openCallWindow').can?.(ctx(), { id: 'c1' })).toBe(has.window);
    expect(!!action('calls.keepOnTop').can?.(ctx(), { on: true })).toBe(has.window);
    expect(!!action('calls.backToApp').can?.(ctx(), {})).toBe(has.window);
    expect(!!action('settings.restartToUpdate').can?.(ctx(), {})).toBe(has.app);
  });
});

describe('haptics', () => {
  it('only the iPhone app feels them: mute and the person’s own company switch, never Tico’s', async () => {
    const phone = install(iphone()) as ReturnType<typeof iphone>;
    void action('calls.toggleMute').run(ctx(), {});
    expect(phone.haptic).toHaveBeenLastCalledWith('medium');
    await action('shell.switchCompany').run(ctx('click'), { id: 'co2' });
    expect(phone.haptic).toHaveBeenLastCalledWith('selection');
    phone.haptic.mockClear();
    await action('shell.switchCompany').run(ctx('tico'), { id: 'co2' });
    expect(phone.haptic).not.toHaveBeenCalled();
    expect(phone.companies.switchTo).toHaveBeenCalledTimes(2);

    install(electron());
    expect(() => haptic('light')).not.toThrow();
    delete (window as { tico?: TicoDesktop }).tico;
    expect(desktop()).toBeNull();
    expect(() => haptic('light')).not.toThrow();
  });
});
