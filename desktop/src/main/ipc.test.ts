import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => {
  const handlers = new Map<string, (event: unknown, ...args: unknown[]) => unknown>();
  const listeners = new Map<string, (event: unknown, ...args: unknown[]) => void>();
  return {
    handlers,
    listeners,
    reset() {
      handlers.clear();
      listeners.clear();
    },
  };
});

vi.mock('electron', () => ({
  app: {
    getLoginItemSettings: vi.fn(() => ({ openAtLogin: false })),
    setLoginItemSettings: vi.fn(),
  },
  ipcMain: {
    handle: vi.fn((channel: string, fn: (event: unknown, ...args: unknown[]) => unknown) => {
      mocks.handlers.set(channel, fn);
    }),
    on: vi.fn((channel: string, fn: (event: unknown, ...args: unknown[]) => void) => {
      mocks.listeners.set(channel, fn);
    }),
  },
  shell: { showItemInFolder: vi.fn() },
}));

import { log, openLog } from './log';
import { redactLogLines, registerIpc } from './ipc';
import type { Shell } from './shell';
import type { Updater } from './updater';

describe('app:log-tail isolation', () => {
  let logDir: string;

  beforeEach(() => {
    mocks.reset();
    logDir = fs.mkdtempSync(path.join(os.tmpdir(), 'tico-ipc-test-'));
    openLog(logDir);
  });

  afterEach(() => {
    fs.rmSync(logDir, { recursive: true, force: true });
  });

  it('redacts other configured companies origins while keeping the caller origin intact', () => {
    const companies = [
      { id: 'cacme', url: 'https://acme.example', partition: 'persist:company-cacme', name: 'Acme', email: '' },
      { id: 'cbeta', url: 'https://secret-beta.example', partition: 'persist:company-cbeta', name: 'Beta', email: '' },
      { id: 'cacme2', url: 'https://acme.example:8443', partition: 'persist:company-cacme2', name: 'Acme Staging', email: '' },
    ];
    const senders = new Map<number, (typeof companies)[number]>([
      [1, companies[0]!],
      [2, companies[1]!],
      [3, companies[2]!],
    ]);

    const fakeShell = {
      companies,
      callerOf: (wc: { id: number }) => {
        const company = senders.get(wc.id);
        return company ? { company, kind: 'main' as const } : null;
      },
    } as unknown as Shell;
    const fakeUpdater = { state: { state: 'idle' } } as unknown as Updater;

    registerIpc(fakeShell, fakeUpdater, '0.1.0');

    log('info', 'added https://acme.example');
    log('warn', 'could not load https://secret-beta.example (error -106)');
    log('error', 'page of https://acme.example:8443 stopped: crashed');
    log('info', 'removed https://secret-beta.example');
    // A company removed earlier is no longer configured, but its origin is still in the log.
    log('info', 'removed https://gone-company.example');

    const logTailHandler = mocks.handlers.get('app:log-tail');
    expect(logTailHandler).toBeDefined();

    const makeEvent = (id: number, origin: string) => ({
      sender: { id, mainFrame: { frameTreeNodeId: 10 } },
      senderFrame: { url: `${origin}/next/settings`, parent: null, frameTreeNodeId: 10 },
    });

    const acmeResult = logTailHandler!(makeEvent(1, 'https://acme.example')) as { version: string; lines: string[] };
    const acmeJoined = acmeResult.lines.join('\n');
    expect(acmeJoined).toContain('added https://acme.example');
    expect(acmeJoined).not.toContain('https://secret-beta.example');
    expect(acmeJoined).not.toContain('https://acme.example:8443');
    expect(acmeJoined).not.toContain('gone-company');
    expect(acmeJoined).toContain('removed [redacted]');

    // Caller whose origin starts with another company's origin must not have its own origin corrupted.
    const acmeStagingResult = logTailHandler!(makeEvent(3, 'https://acme.example:8443')) as { version: string; lines: string[] };
    const stagingJoined = acmeStagingResult.lines.join('\n');
    expect(stagingJoined).toContain('page of https://acme.example:8443 stopped: crashed');
    expect(stagingJoined).not.toContain('added https://acme.example');
    expect(stagingJoined).not.toContain('https://secret-beta.example');
  });

  it('keeps only the caller origin, case-insensitively, and leaves trailing punctuation', () => {
    expect(
      redactLogLines(
        ['added HTTPS://Acme.example.', 'page of http://localhost:3000 stopped', 'could not load https://acme.example:8443 (error -106)', 'removed https://foo_bar.example'],
        'https://acme.example',
      ),
    ).toEqual(['added HTTPS://Acme.example.', 'page of [redacted] stopped', 'could not load [redacted] (error -106)', 'removed [redacted]']);
  });

  it('enforces Find Bar sender and argument validation on find:* IPC channels', () => {
    const find = {
      isFindBar: vi.fn((wc: { id: number }, url: string | null, top: boolean) => wc.id === 99 && top && url === 'file:///app/dist/local/find.html'),
      search: vi.fn(),
      step: vi.fn(),
      close: vi.fn(),
    };
    const fakeShell = {
      companies: [],
      callerOf: () => null,
      find,
    } as unknown as Shell;
    const fakeUpdater = { state: { state: 'idle' } } as unknown as Updater;

    registerIpc(fakeShell, fakeUpdater, '0.1.0');

    const onSearch = mocks.listeners.get('find:search')!;
    const onStep = mocks.listeners.get('find:step')!;
    const onClose = mocks.listeners.get('find:close')!;
    expect(onSearch).toBeDefined();
    expect(onStep).toBeDefined();
    expect(onClose).toBeDefined();

    const validEvent = {
      sender: { id: 99, mainFrame: { frameTreeNodeId: 1 } },
      senderFrame: { url: 'file:///app/dist/local/find.html', parent: null, frameTreeNodeId: 1 },
    };
    const companyEvent = {
      sender: { id: 1, mainFrame: { frameTreeNodeId: 1 } },
      senderFrame: { url: 'https://acme.example/', parent: null, frameTreeNodeId: 1 },
    };
    const subframeEvent = {
      sender: { id: 99, mainFrame: { frameTreeNodeId: 1 } },
      senderFrame: { url: 'file:///app/dist/local/find.html', parent: {}, frameTreeNodeId: 2 },
    };

    // Valid Find Bar calls succeed.
    onSearch(validEvent, 'invoice');
    onStep(validEvent, true);
    onStep(validEvent, false);
    onClose(validEvent);
    expect(find.search).toHaveBeenCalledWith('invoice');
    expect(find.step).toHaveBeenNthCalledWith(1, true);
    expect(find.step).toHaveBeenNthCalledWith(2, false);
    expect(find.close).toHaveBeenCalledWith('keepSelection', true);

    // Unauthorized senders (company page, subframe) are refused.
    find.search.mockClear();
    find.step.mockClear();
    find.close.mockClear();
    onSearch(companyEvent, 'invoice');
    onStep(companyEvent, true);
    onClose(companyEvent);
    onSearch(subframeEvent, 'invoice');
    expect(find.search).not.toHaveBeenCalled();
    expect(find.step).not.toHaveBeenCalled();
    expect(find.close).not.toHaveBeenCalled();

    // Invalid arguments (non-string, > 512 chars, non-boolean) are refused.
    onSearch(validEvent, 123);
    onSearch(validEvent, 'x'.repeat(513));
    onStep(validEvent, 'yes');
    onStep(validEvent, undefined);
    expect(find.search).not.toHaveBeenCalled();
    expect(find.step).not.toHaveBeenCalled();

    // Exact max length (512 chars) and empty string are allowed.
    onSearch(validEvent, 'x'.repeat(512));
    onSearch(validEvent, '');
    expect(find.search).toHaveBeenCalledTimes(2);
  });
});
