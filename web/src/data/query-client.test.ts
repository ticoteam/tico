import { describe, expect, it } from 'vitest';
import { ApiError } from '@/api/client';
import { queryClient } from './query-client';

const retry = queryClient.getDefaultOptions().queries!.retry as (n: number, e: Error) => boolean;

describe('read retries', () => {
  it('does not retry a gateway error the client already resent for a minute', () => {
    expect(retry(0, new ApiError(502, 'http_502', 'Bad Gateway', true))).toBe(false);
    expect(retry(0, new ApiError(504, 'http_504', 'Gateway Timeout', true))).toBe(false);
    expect(retry(0, new ApiError(503, 'starting', 'Tico is starting', true))).toBe(false);
    expect(retry(0, new ApiError(0, 'network', 'The server did not answer', true))).toBe(false);
    expect(retry(0, new ApiError(429, 'rate_limited', 'Too many requests', true))).toBe(false);
  });

  it('retries once a server error the client sent only once, never a refusal', () => {
    expect(retry(0, new ApiError(500, 'http_500', 'Internal Server Error', true))).toBe(true);
    expect(retry(0, new ApiError(502, 'upstream', 'Bad Gateway', false))).toBe(true);
    expect(retry(1, new ApiError(500, 'http_500', 'Internal Server Error', true))).toBe(false);
    expect(retry(0, new ApiError(404, 'not_found', 'Not found'))).toBe(false);
  });
});
