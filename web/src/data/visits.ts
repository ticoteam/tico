import { ApiError, api } from '@/api/client';

let off = false;

/** The longest title the server keeps (backend/page_history.py). */
const TITLE_MAX = 200;

/** Records a page the person opened (POST /api/v2/page-history). Quiet: a server without it (404 or 405) stops the calls
    for this load, and any other failure is dropped with its page. */
export function recordVisit(page: string, title?: string): void {
  if (off) return;
  api.post('/api/v2/page-history', title ? { page, title: [...title].slice(0, TITLE_MAX).join('') } : { page }).catch((e: unknown) => {
    if (e instanceof ApiError && (e.status === 404 || e.status === 405)) off = true;
  });
}
