import { afterEach, describe, expect, it } from 'vitest';
import { clearHeld, connectionChanged, heldCount, hold, shouldHold } from './held';

afterEach(() => {
  clearHeld();
});

describe('held writes', () => {
  it('does not drop a newly held write when clearHeld runs during an in-flight flush', async () => {
    connectionChanged('offline');

    let resolveFirst!: (value: string) => void;
    const first = hold(() => new Promise<string>((resolve) => { resolveFirst = resolve; }));
    first.catch(() => {});

    connectionChanged('live');
    clearHeld();

    connectionChanged('offline');
    let secondSent = 0;
    const second = hold(async () => {
      secondSent++;
      return 'second-ok';
    });

    resolveFirst('first-late');
    await Promise.resolve();
    await Promise.resolve();

    expect(heldCount()).toBe(1);
    expect(secondSent).toBe(0);

    connectionChanged('live');
    await expect(second).resolves.toBe('second-ok');
    expect(secondSent).toBe(1);
    expect(heldCount()).toBe(0);
  });

  it('releases the flush barrier on clearHeld, so a write after sign-out is not stuck behind a send that never answers', async () => {
    connectionChanged('offline');
    const stuck = hold(() => new Promise<string>(() => {}));
    stuck.catch(() => {});
    connectionChanged('live');
    await Promise.resolve();
    expect(shouldHold()).toBe(true);

    clearHeld();
    expect(shouldHold()).toBe(false);

    // Signed in again on the same page: a newly held write is sent, and the dropped one's late end changes nothing.
    connectionChanged('offline');
    let sent = 0;
    const next = hold(async () => {
      sent++;
      return 'next-ok';
    });
    connectionChanged('live');
    await expect(next).resolves.toBe('next-ok');
    expect(sent).toBe(1);
    expect(heldCount()).toBe(0);
    expect(shouldHold()).toBe(false);
  });
});
