import { act, renderHook } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { openCallWindow, reportToDesktop, resetDesktopReports, useCallWindow, watchCallWindow, type CallWindowState, type TicoDesktop } from '@/desktop';

type Listener = (s: CallWindowState) => void;

/** A bridge whose open() sends what the main process sends while it opens (in order), then settles. */
function bridge(open: (callId: string, send: Listener) => Promise<void>) {
  let listener: Listener | null = null;
  const send: Listener = (s) => listener?.(s);
  const t = {
    callWindow: {
      open: vi.fn((id: string) => open(id, send)),
      onState: vi.fn((cb: Listener) => {
        listener = cb;
        return () => (listener = null);
      }),
      current: vi.fn(async () => null),
    },
  } as unknown as TicoDesktop & Required<Pick<TicoDesktop, 'callWindow'>>;
  (window as { tico?: TicoDesktop }).tico = t;
  return t;
}

afterEach(() => {
  delete (window as { tico?: TicoDesktop }).tico;
  window.history.replaceState({}, '', '/');
  resetDesktopReports();
});

describe('opening a call in the small window', () => {
  it('shows the new call as out after a replacement in the same company, whatever the main process sent first', async () => {
    // An older app replaces a window in the same company with 'closed' then 'open'.
    let out = false;
    bridge(async (_id, send) => {
      if (out) send('closed');
      out = true;
      send('open');
    });
    const { result } = renderHook(() => useCallWindow());
    const stop = watchCallWindow(vi.fn());
    await act(() => openCallWindow('call-1'));
    expect(result.current).toEqual({ id: 'call-1', open: true });
    await act(() => openCallWindow('call-2'));
    expect(result.current).toEqual({ id: 'call-2', open: true });
    stop();
  });

  it('goes back to what was shown when the app refuses the open', async () => {
    let refuse = false;
    const t = bridge(async (_id, send) => {
      if (refuse) throw new Error('Refused: this page may not call the app.');
      send('open');
    });
    vi.mocked(t.callWindow.current!).mockResolvedValue('call-1'); // the app still shows the first call
    const { result } = renderHook(() => useCallWindow());
    const stop = watchCallWindow(vi.fn());
    await act(() => openCallWindow('call-1'));
    refuse = true;
    await act(async () => {
      await expect(openCallWindow('call-2')).rejects.toThrow('Refused');
    });
    expect(result.current).toEqual({ id: 'call-1', open: true });
    stop();
  });

  it('shows no call out when the open fails after the app already ended the old window', async () => {
    // The app ends the old window first, then could not make the new one: nothing is out any more.
    let fail = false;
    const t = bridge(async (_id, send) => {
      if (fail) throw new Error('could not create the window');
      send('open');
    });
    const { result } = renderHook(() => useCallWindow());
    const stop = watchCallWindow(vi.fn());
    await act(() => openCallWindow('call-1'));
    fail = true;
    vi.mocked(t.callWindow.current!).mockResolvedValue(null);
    await act(async () => {
      await expect(openCallWindow('call-2')).rejects.toThrow('could not create');
    });
    expect(result.current).toEqual({ id: null, open: false });
    stop();
  });
});

describe('reports from the small call window', () => {
  it('sends none of the main page’s reports (the app refuses them from the call window)', () => {
    const t = {
      setBadge: vi.fn(),
      setFilesOrigin: vi.fn(),
      companies: { reportSelf: vi.fn(), list: vi.fn(async () => []) },
    } as unknown as TicoDesktop;
    (window as { tico?: TicoDesktop }).tico = t;
    window.history.replaceState({}, '', '/next/call/abc?window=1');
    reportToDesktop({ signedIn: true, name: 'Acme', email: 'a@acme.example', needs: 3, filesOrigin: 'https://files.acme.example' });
    expect(t.setBadge).not.toHaveBeenCalled();
    expect(t.setFilesOrigin).not.toHaveBeenCalled();
    expect(t.companies.reportSelf).not.toHaveBeenCalled();

    window.history.replaceState({}, '', '/next/tasks');
    reportToDesktop({ signedIn: true, name: 'Acme', email: 'a@acme.example', needs: 3, filesOrigin: 'https://files.acme.example' });
    expect(t.setBadge).toHaveBeenCalledWith(3);
    expect(t.companies.reportSelf).toHaveBeenCalled();
  });
});
