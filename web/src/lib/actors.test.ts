import { describe, expect, it } from 'vitest';
import { agentWords, idWords, isTico, unnamedWords } from './actors';

// Every web source but this helper and tests: none may know Tico's stored actor id, so none can show it.
const sources = import.meta.glob<string>(['/src/**/*.{ts,tsx}', '!/src/**/*.test.{ts,tsx}', '!/src/**/*.d.ts', '!/src/lib/actors.ts'], {
  eager: true,
  query: '?raw',
  import: 'default',
});

describe('Tico as an actor', () => {
  it('reads "Tico" for its stored ids, never "Keeper"', () => {
    for (const id of ['keeper', 'bot:keeper']) {
      expect(isTico(id)).toBe(true);
      expect(agentWords(id)).toBe('Tico');
    }
    expect(isTico('bot:release-owner')).toBe(false);
    expect(isTico(null)).toBe(false);
    expect(agentWords('bot:release-owner')).toBe('Release owner');
    expect(agentWords('bot:01a1d238-42ce-71b6-8320-642c4ee85a2f')).toBe('Agent');
    expect(unnamedWords('keeper', 'Someone')).toBe('Tico');
    expect(unnamedWords('bot:qa-owner', 'Someone')).toBe('Qa owner');
    expect(unnamedWords('human:ana', 'Someone')).toBe('Someone');
    expect(['keeper', 'bot:release-owner', 'human:ana', 'ana'].map(idWords)).toEqual(['Tico', 'Release owner', 'ana', 'ana']);
  });

  it('is named only in lib/actors.ts: no other source compares to or writes the stored id', () => {
    const leaks = Object.entries(sources)
      .filter(([, src]) => /['"`](bot:)?keeper['"`]|\bKeeper\b/.test(src))
      .map(([file]) => file);
    expect(leaks).toEqual([]);
  });
});
