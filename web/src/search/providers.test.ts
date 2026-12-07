import { describe, expect, it, vi } from 'vitest';
import { defineSearch, far, loadProviders, loaded, providers } from './providers';

describe('search providers lazy retry', () => {
  it('retries a failed feature provider on the next loadProviders() call', async () => {
    const key = '/src/features/__retry_test__/search.ts';
    let calls = 0;
    const provider = defineSearch({
      id: '__retry_test__',
      label: 'RetryTest',
      order: 99,
      search: () => [],
    });
    const loader = vi.fn(async () => {
      calls++;
      if (calls === 1) throw new Error('Failed to fetch dynamically imported module');
      return { retryTestSearch: provider };
    });
    far[key] = loader;
    try {
      await loadProviders();
      expect(calls).toBe(1);
      expect(loaded).toBe(false);
      expect(providers.some((p) => p.id === '__retry_test__')).toBe(false);

      await loadProviders();
      expect(calls).toBe(2);
      expect(loaded).toBe(true);
      expect(providers.some((p) => p.id === '__retry_test__')).toBe(true);
    } finally {
      delete far[key];
    }
  });
});
