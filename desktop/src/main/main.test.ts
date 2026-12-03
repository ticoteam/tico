import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import * as C from './companies';

const mocks = vi.hoisted(() => {
  let dataDir = '';
  let startFn: (() => void) | null = null;
  const shellOpts: Array<{ file: C.CompaniesFile }> = [];
  return {
    setDataDir(dir: string) {
      dataDir = dir;
    },
    getDataDir: () => dataDir,
    setStart(fn: () => void) {
      startFn = fn;
    },
    getStart: () => startFn,
    shellOpts,
  };
});

vi.mock('electron', () => ({
  app: {
    isPackaged: false,
    userAgentFallback: 'Chrome/130.0',
    getName: () => 'Tico',
    getVersion: () => '0.1.0',
    getPath: () => mocks.getDataDir(),
    setPath: vi.fn(),
    enableSandbox: vi.fn(),
    setAppUserModelId: vi.fn(),
    requestSingleInstanceLock: () => true,
    quit: vi.fn(),
    on: vi.fn(),
    setAsDefaultProtocolClient: vi.fn(),
    whenReady: () => ({
      then(fn: () => void) {
        mocks.setStart(fn);
      },
    }),
  },
}));

vi.mock('./shell', () => ({
  Shell: class FakeShell {
    readonly win = {};
    readonly callLive = false;
    constructor(opts: { file: C.CompaniesFile }) {
      mocks.shellOpts.push(opts);
    }
    openDeepLink = vi.fn();
    showWindow = vi.fn();
    setQuitting = vi.fn();
  },
}));

vi.mock('./updater', () => ({
  Updater: class FakeUpdater {
    readonly state = { state: 'idle' };
    readonly enabled = false;
    start = vi.fn();
  },
}));

vi.mock('./ipc', () => ({ registerIpc: vi.fn() }));
vi.mock('./menu', () => ({ buildMenus: vi.fn() }));
vi.mock('./contents', () => ({ attachContextMenu: vi.fn() }));
vi.mock('./portalSignIn', () => ({ openPortalSignIn: vi.fn() }));

import './main';

describe('main startup recovery', () => {
  let dataDir: string;

  beforeEach(() => {
    mocks.shellOpts.length = 0;
    dataDir = fs.mkdtempSync(path.join(os.tmpdir(), 'tico-main-test-'));
    mocks.setDataDir(dataDir);
  });

  afterEach(() => {
    fs.rmSync(dataDir, { recursive: true, force: true });
  });

  it('recovers gracefully when renaming a corrupt companies.json fails', () => {
    fs.writeFileSync(path.join(dataDir, 'companies.json'), '{corrupt json');
    // A non-empty directory at companies.json.corrupt makes fs.renameSync fail with EISDIR/ENOTEMPTY.
    fs.mkdirSync(path.join(dataDir, 'companies.json.corrupt'));
    fs.writeFileSync(path.join(dataDir, 'companies.json.corrupt', 'blocker'), 'x');

    const start = mocks.getStart();
    expect(start).not.toBeNull();

    expect(() => start!()).not.toThrow();
    expect(mocks.shellOpts).toHaveLength(1);
    expect(mocks.shellOpts[0]!.file).toEqual(C.emptyFile());
  });
});
