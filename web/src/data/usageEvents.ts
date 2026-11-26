import { ApiError, api } from '@/api/client';

let off = false;

/** Counts a use of a feature the team measures (POST /api/v2/usage-events). Quiet, like recordVisit: a refusal (a
    server without it answers 404 or 405) stops the calls for this load, and any other failure is dropped. */
export function recordUsage(name: 'chat_window.opened', surface: 'web' | 'desktop'): void {
  if (off) return;
  api.post('/api/v2/usage-events', { name, surface }).catch((e: unknown) => {
    if (e instanceof ApiError && e.status >= 400 && e.status < 500 && e.status !== 429) off = true;
  });
}
