import { act, fireEvent, render, screen } from '@testing-library/react';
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
const loads = vi.hoisted(() => ({ n: 0 }));
vi.mock('./AppActDialog', async (real) => {
  loads.n++;
  return real();
});

/* A page app's ask to write: the dialog's code loads with the first ask, never with the page, and Confirm still writes. */
describe('a page app’s ask to write', () => {
  it('loads its dialog only once a page asks, and answers with the viewer’s tap', async () => {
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
