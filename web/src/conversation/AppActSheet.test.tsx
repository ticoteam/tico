import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { useSyncExternalStore } from 'react';
import { describe, expect, it, vi } from 'vitest';
import type { ActSheet } from '@/data';
import { AppActSheet } from './AppActSheet';

let sheet: ActSheet | null = null;
const watchers = new Set<() => void>();
const ask = (next: ActSheet | null) => {
  sheet = next;
  for (const w of watchers) w();
};
vi.mock('@/data', async (real) => ({
  ...(await real<object>()),
  useActSheet: () =>
    useSyncExternalStore(
      (w) => {
        watchers.add(w);
        return () => watchers.delete(w);
      },
      () => sheet,
    ),
}));
const loads = vi.hoisted(() => ({ n: 0, gone: false }));
vi.mock('./AppActDialog', async (real) => {
  loads.n++;
  // the dialog's chunk is gone (a release replaced it): its import fails
  if (loads.gone) throw new Error('Failed to fetch dynamically imported module');
  return real();
});

/* A page app's ask to write: the dialog's code loads with the first ask, never with the page, and Confirm still writes. */
describe('a page app’s ask to write', () => {
  // Nothing is written until the viewer confirms, so an ask whose dialog cannot load is turned down, never left waiting.
  it('is turned down when its dialog cannot load', async () => {
    loads.gone = true;
    const { unmount } = render(<AppActSheet />);
    const answer = vi.fn(async () => {});
    act(() => ask({ page: 'Creative library', lines: [], answer }));
    await waitFor(() => expect(answer).toHaveBeenCalledWith(false));
    act(() => ask(null));
    unmount();
    loads.gone = false;
    loads.n = 0;
  });

  it('loads its dialog only once a page asks (again after a failed load), and answers with the viewer’s tap', async () => {
    render(<AppActSheet />);
    expect(loads.n).toBe(0);
    const answer = vi.fn(async (confirm: boolean) => {
      void confirm;
      ask(null);
    });
    act(() => ask({ page: 'Creative library', lines: [{ kind: 'comment', label: 'Comment on #12', detail: 'Ship it' }], answer }));
    fireEvent.click(await screen.findByRole('button', { name: 'Confirm' }));
    expect(answer).toHaveBeenCalledWith(true);
    expect(loads.n).toBe(1);
  });
});
