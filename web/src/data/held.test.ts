import { afterEach, describe, expect, it } from 'vitest';
import { clearHeld, connectionChanged, heldCount, hold } from './held';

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
});
