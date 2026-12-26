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

  it('keeps a newer loaded import when an older failure is taken down late', async () => {
    const errSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
    let attempts = 0;
    const Flaky = lazyRetry(() => {
      const failed = ++attempts === 1;
      return new Promise<{ default: () => ReactNode }>((resolve, reject) =>
        setTimeout(() => (failed ? reject(new Error('Failed to fetch dynamically imported module')) : resolve({ default: () => <div>Loaded task</div> })), 10),
      );
    });
    // the second slot's error view is itself still loading, so React keeps that slot's failed import mounted until it arrives
    let showSlowError = () => {};
    const SlowError = lazyRetry(
      () =>
        new Promise<{ default: () => ReactNode }>((resolve) => {
          showSlowError = () => resolve({ default: () => <div>Second slot failed</div> });
        }),
    );

    function Host() {
      const [key, setKey] = useState(1);
      const [third, setThird] = useState(false);
      return (
        <>
          <button type="button" onClick={() => setKey((k) => k + 1)}>
            Retry first
          </button>
          <button type="button" onClick={() => setThird(true)}>
            Open third
          </button>
          <CatchBoundary getResetKey={() => key} errorComponent={() => <div>First slot failed</div>}>
            <Suspense fallback={null}>
              <Flaky />
            </Suspense>
          </CatchBoundary>
          <Suspense fallback={<div>Second slot waiting</div>}>
            <CatchBoundary getResetKey={() => 'second'} errorComponent={() => <SlowError />}>
              <Suspense fallback={null}>
                <Flaky />
              </Suspense>
            </CatchBoundary>
          </Suspense>
          {third && (
            <Suspense fallback={<div>Third slot waiting</div>}>
              <Flaky />
            </Suspense>
          )}
        </>
      );
    }

    render(<Host />);
    expect(await screen.findByText('First slot failed')).toBeTruthy();
    expect(await screen.findByText('Second slot waiting')).toBeTruthy();
    act(() => screen.getByRole('button', { name: 'Retry first' }).click());
    expect(await screen.findByText('Loaded task')).toBeTruthy();
    expect(attempts).toBe(2);

    await act(async () => showSlowError());
    expect(await screen.findByText('Second slot failed')).toBeTruthy();
    act(() => screen.getByRole('button', { name: 'Open third' }).click());
    expect(screen.queryByText('Third slot waiting')).toBeNull();
    expect(screen.getAllByText('Loaded task')).toHaveLength(2);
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
