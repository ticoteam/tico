import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { CallWindowState } from '../bridge';
import * as mocks from './__test__/fakes';
import type { Company } from './companies';

vi.mock('electron', async () => {
  const { electron } = await import('./__test__/fakes.js');
  return { ...electron, dialog: { showMessageBox: vi.fn(async () => ({ response: 2 })) } };
});

import { CallWindow, type CallHooks } from './callWindow';

const company = (id: string, url: string): Company => ({ id, url, partition: `persist:${id}`, name: '', email: '' }) as Company;
const ACME = company('cacme', 'https://acme.example');
const BETA = company('cbeta', 'https://beta.example');

function setup(over: Partial<CallHooks> = {}) {
  const told: Array<[string, CallWindowState]> = [];
  let quitting = false;
  const hooks: CallHooks = {
    preloadArgs: () => [],
    userAgent: 'TicoDesktop/3',
    others: () => [],
    switchTo: vi.fn(),
    notify: (id, state) => told.push([id, state]),
    quitting: () => quitting,
    filesOrigin: () => null,
    ...over,
  };
  return { call: new CallWindow(hooks), told, quit: () => (quitting = true) };
}

beforeEach(() => {
  mocks.windows.length = 0;
  mocks.electron.shell.openExternal.mockClear();
});

describe('replacing the small call window', () => {
  it('a newer call in the same company never tells its page the call window closed', () => {
    const { call, told } = setup();
    call.open(ACME, 'call-1');
    call.open(ACME, 'call-2');
    expect(told).toEqual([
      ['cacme', 'open'],
      ['cacme', 'open'],
    ]);
    expect(call.currentId).toBe('call-2');
  });

  it("a call in another company tells the old company's page its window closed", () => {
    const { call, told } = setup();
    call.open(ACME, 'call-1');
    call.open(BETA, 'call-2');
    expect(told).toEqual([
      ['cacme', 'open'],
      ['cacme', 'closed'],
      ['cbeta', 'open'],
    ]);
  });
});

describe('destroying the small call window', () => {
  it('destroy() ends the window at once, clears its owner and tells its page once', () => {
    const { call, told } = setup();
    call.open(ACME, 'call-1');
    const win = mocks.windows[0]!;
    call.destroy();
    expect(win.isDestroyed()).toBe(true);
    expect(call.live).toBe(false);
    expect(call.belongsTo('cacme')).toBe(false);
    expect(call.currentId).toBeNull();
    expect(told).toEqual([
      ['cacme', 'open'],
      ['cacme', 'closed'],
    ]);
    call.destroy(); // nothing open: nothing happens
    expect(told).toHaveLength(2);
  });

  it("a page's beforeunload cannot hold a window the app ends or a quitting app", () => {
    const { call, told } = setup();
    call.open(ACME, 'call-1');
    const win = mocks.windows[0]!;
    win.holdsUnload = true;

    // the person's own close (the red button): the page may still ask, and the window stays
    win.close();
    expect(win.isDestroyed()).toBe(false);

    // Leave the call: the app ends it, so the page cannot hold it
    call.close('closed');
    expect(win.isDestroyed()).toBe(true);
    expect(told.at(-1)).toEqual(['cacme', 'closed']);

    const second = setup();
    second.call.open(BETA, 'call-2');
    const other = mocks.windows[1]!;
    other.holdsUnload = true;
    second.quit();
    other.close();
    expect(other.isDestroyed()).toBe(true);
  });
});

describe("the small call window's navigation guard", () => {
  it("uses the company's files origin, so a user-made page never loads top level or goes to the browser", () => {
    const { call } = setup({ filesOrigin: (id) => (id === 'cacme' ? 'https://files.acme.example' : null) });
    call.open(ACME, 'call-1');
    const wc = mocks.windows[0]!.webContents;
    const e = { url: 'https://files.acme.example/page/1', isMainFrame: true, preventDefault: vi.fn() };
    wc.emit('will-navigate', e);
    expect(e.preventDefault).toHaveBeenCalled();
    expect(mocks.electron.shell.openExternal).not.toHaveBeenCalled();
  });

  it('tears down and clears live call state if the call renderer crashes', () => {
    const { call, told } = setup();
    call.open(ACME, 'call-crash');
    const win = mocks.windows[0]!;
    expect(call.live).toBe(true);
    win.webContents.emit('render-process-gone', {}, { reason: 'crashed' });
    expect(win.isDestroyed()).toBe(true);
    expect(call.live).toBe(false);
    expect(call.currentId).toBeNull();
    expect(told).toEqual([
      ['cacme', 'open'],
      ['cacme', 'closed'],
    ]);
  });
});
