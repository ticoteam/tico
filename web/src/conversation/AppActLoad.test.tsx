import { act, render, waitFor } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import type { ActSheet } from '@/data';
import { AppActSheet } from './AppActSheet';

let sheet: ActSheet | null = null;
vi.mock('@/data', async (real) => ({ ...(await real<object>()), useActSheet: () => sheet }));
// the dialog's chunk is gone (a release replaced it): its import fails
vi.mock('./AppActDialog', () => {
  throw new Error('Failed to fetch dynamically imported module');
});

/* Nothing is written until the viewer confirms, so an ask whose dialog cannot load is turned down, never left waiting. */
describe('a page app’s ask whose dialog cannot load', () => {
  it('is turned down', async () => {
    const answer = vi.fn(async () => {});
    sheet = { page: 'Creative library', lines: [], answer };
    await act(async () => {
      render(<AppActSheet />);
    });
    await waitFor(() => expect(answer).toHaveBeenCalledWith(false));
  });
});
