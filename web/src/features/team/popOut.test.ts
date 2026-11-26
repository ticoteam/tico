import { afterEach, describe, expect, it, vi } from 'vitest';
import type { Ctx } from '@/actions';
import { openChatWindow } from '@/desktop';
import { toast } from '@/kit/Toast';
import { popOutChat } from './actions';

vi.mock('@/desktop', async (real) => ({ ...(await real<object>()), openChatWindow: vi.fn() }));
vi.mock('@/kit/Toast', async (real) => ({ ...(await real<object>()), toast: vi.fn() }));

const ctx = {} as Ctx;
const opened = vi.mocked(openChatWindow);
const said = vi.mocked(toast);

afterEach(() => vi.restoreAllMocks());

describe("opening an agent's chat in its own window", () => {
  it('offers to open the tab with a click when the browser blocked both the window and the tab', async () => {
    opened.mockResolvedValue('blocked');
    await popOutChat.run(ctx, { who: 'release-owner' });
    const shown = said.mock.calls.at(-1)![0];
    expect(shown.action?.label).toBe('Open');
    const tab = vi.spyOn(window, 'open').mockReturnValue(null);
    shown.action!.run();
    expect(tab).toHaveBeenCalledWith(`${window.location.origin}/team/release-owner?window=1`, '_blank');
  });

  it('says what happened, not that a window opened, when none did', () => {
    const did = (out: string) => popOutChat.did!({ who: 'release-owner' }, out as never);
    expect(did('window')).toBe('Opened the chat in a new window');
    expect(did('tab')).toBe('Opened the chat in a new tab');
    expect(did('full')).not.toMatch(/^Opened/);
    expect(did('blocked')).not.toMatch(/^Opened/);
  });
});
