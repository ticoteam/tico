import { afterEach, describe, expect, it } from 'vitest';
import { ApiError } from '@/api/client';
import { queryClient } from './query-client';
import { faultHides, passing } from './readFault';

const limited = new ApiError(429, 'rate_limited', 'Too many requests', true);
const refused = new ApiError(403, 'forbidden', 'Not yours');

afterEach(() => queryClient.clear());

describe('a read refused for too many requests (429)', () => {
  it('may pass, as no answer and a server error may; any other refusal and a stopped company do not', () => {
    expect(passing(limited)).toBe(true);
    expect(passing(new ApiError(0, 'network', 'No answer', true))).toBe(true);
    expect(passing(new ApiError(503, 'busy', 'Busy', true))).toBe(true);
    expect(passing(new ApiError(503, 'stopped', 'Stopped'))).toBe(false);
    for (const status of [400, 401, 403, 404, 409, 422]) expect(passing(new ApiError(status, 'x', 'x'))).toBe(false);
    expect(passing(new Error('ours'))).toBe(false);
  });

  it('keeps the rows on screen, where a refusal hides them', () => {
    expect(faultHides({ isError: true, error: limited, data: ['row'] })).toBe(false);
    expect(faultHides({ isError: true, error: limited })).toBe(true);
    expect(faultHides({ isError: true, error: refused, data: ['row'] })).toBe(true);
  });

  it('still takes a live update into a list whose last read got it, where a refused list takes none', () => {
    const key = ['tasks', 'list', 'mine'];
    const failWith = (error: Error) => {
      queryClient.setQueryData(key, ['before']);
      queryClient.getQueryCache().find({ queryKey: key })!.setState({ status: 'error', error });
      queryClient.setQueryData(key, ['after']);
      return queryClient.getQueryData(key);
    };
    expect(failWith(limited)).toEqual(['after']);
    queryClient.clear();
    expect(failWith(refused)).toEqual(['before']);
  });
});
