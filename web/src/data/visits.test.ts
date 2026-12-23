import { afterEach, expect, it, vi } from 'vitest';
import { ApiError, api } from '@/api/client';
import { recordVisit } from './visits';

afterEach(() => vi.restoreAllMocks());

it('keeps a very long title to what the server takes, and one refused page does not stop the next', async () => {
  const post = vi.spyOn(api, 'post').mockRejectedValueOnce(new ApiError(422, 'validation', 'no')).mockResolvedValue({});
  recordVisit('/task/1', '🎉'.repeat(260));
  expect((post.mock.calls[0]![1] as { title: string }).title).toBe('🎉'.repeat(200));
  await Promise.resolve();
  await Promise.resolve();
  recordVisit('/task/2', 'Two');
  expect(post).toHaveBeenLastCalledWith('/api/v2/page-history', { page: '/task/2', title: 'Two' });
});
