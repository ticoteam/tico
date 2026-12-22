import { CatchBoundary } from '@tanstack/react-router';
import { act, render, screen } from '@testing-library/react';
import { Suspense, useState, type ReactNode } from 'react';
import { describe, expect, it, vi } from 'vitest';
import { Toasts } from '@/kit/Toast';
import { lazyRetry } from '@/kit/lazyRetry';
import { Later } from '@/routes/__root';

describe('lazyRetry and Later', () => {
  it('retries a failed lazy import on CatchBoundary reset instead of poisoning forever', async () => {
    const errSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
    let shouldFail = true;
    let attempts = 0;
    const Flaky = lazyRetry(() => {
      attempts++;
      // over a network the failure comes after React has shown the fallback, not in the same turn
      return new Promise<{ default: () => ReactNode }>((resolve, reject) =>
        setTimeout(() => (shouldFail ? reject(new Error('Failed to fetch dynamically imported module')) : resolve({ default: () => <div>Loaded task</div> })), 10),
      );
    });

    function Host() {
      const [key, setKey] = useState(1);
      return (
        <>
          <button type="button" onClick={() => setKey((k) => k + 1)}>
            Next
          </button>
          <CatchBoundary getResetKey={() => key} errorComponent={() => <div>Load failed</div>}>
            <Suspense fallback={null}>
              <Flaky />
            </Suspense>
          </CatchBoundary>
        </>
      );
    }

    render(<Host />);
    expect(await screen.findByText('Load failed')).toBeTruthy();
    expect(attempts).toBe(1);

    shouldFail = false;
    act(() => screen.getByRole('button', { name: 'Next' }).click());
    expect(await screen.findByText('Loaded task')).toBeTruthy();
    expect(attempts).toBe(2);
    errSpy.mockRestore();
  });

  it('isolates an overlay chunk failure inside Later without unmounting the shell or live call', async () => {
    const errSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
    const Broken = lazyRetry(() => Promise.reject(new Error('Failed to fetch dynamically imported module')));

    function Shell() {
      const [open, setOpen] = useState(false);
      return (
        <>
          <div data-testid="live-call">Call active</div>
          <button type="button" onClick={() => setOpen(true)}>
            Open overlay
          </button>
          <Later on={open}>
            <Broken />
          </Later>
          <Toasts />
        </>
      );
    }

    render(<Shell />);
    act(() => screen.getByRole('button', { name: 'Open overlay' }).click());
    expect(await screen.findByText(/Could not load this view/i)).toBeTruthy();
    expect(screen.getByTestId('live-call')).toBeTruthy();
    errSpy.mockRestore();
  });
});
