/* A press whose own code did not load. Its action answers with a refused result, which many callers drop, so recovery
   (features/notices/recovery.ts) is told here: it reloads, or says so. */

export const PRESS_LOST = 'tico:press-lost';

export function pressLost(reason: unknown): void {
  if (typeof window !== 'undefined') window.dispatchEvent(Object.assign(new Event(PRESS_LOST), { reason }));
}
