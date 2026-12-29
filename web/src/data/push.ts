import { api } from '@/api/client';
import { desktop } from '@/desktop';

/* Web Push for this browser (docs/push.md): a call rings while Tico is closed. On with the person's Notifications
   switch, in each browser that allows Tico's notifications. The service worker (public/sw.js) is registered only here,
   for a browser that takes push. The desktop and iPhone apps have their own ways to ring. */

/** Whether this browser takes push now: it can, and the person allowed notifications in it. */
export const canPush = (): boolean =>
  typeof window !== 'undefined' && 'serviceWorker' in navigator && 'PushManager' in window && 'Notification' in window && Notification.permission === 'granted' && !desktop();

/** The registration that shows this browser's pushes; null until the server has its subscription. */
let taking: ServiceWorkerRegistration | null = null;
/** Whether a ring reaches this browser as a push, so the page shows none of its own. */
export const pushed = (): boolean => taking !== null;

const keyBytes = (key: string) => {
  const text = atob(key.replace(/-/g, '+').replace(/_/g, '/').padEnd(Math.ceil(key.length / 4) * 4, '='));
  return Uint8Array.from(text, (ch) => ch.charCodeAt(0));
};
const sameKey = (held: ArrayBuffer | null, key: Uint8Array) => {
  const bytes = new Uint8Array(held ?? new ArrayBuffer(0));
  return bytes.length === key.length && bytes.every((b, i) => b === key[i]);
};

/** Makes or keeps this browser's subscription and gives it to the server. One made for another key (the server was
    set up again) is replaced. */
export async function takePush(): Promise<void> {
  if (!canPush()) return;
  await navigator.serviceWorker.register('/sw.js');
  const worker = await navigator.serviceWorker.ready;
  const key = keyBytes((await api.get<{ key: string }>('/api/v2/push/key')).key);
  let sub = await worker.pushManager.getSubscription();
  if (sub && !sameKey(sub.options.applicationServerKey, key)) {
    await sub.unsubscribe();
    sub = null;
  }
  sub ??= await worker.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: key });
  await api.post('/api/v2/push/subscriptions', sub.toJSON());
  taking = worker;
}

/** Ends this browser's push, on the server too: the switch went off, or the person is signing out and whoever uses the
    browser next must not be rung for them. */
export async function endPush(): Promise<void> {
  taking = null;
  if (typeof navigator === 'undefined' || !('serviceWorker' in navigator)) return;
  const sub = await (await navigator.serviceWorker.getRegistration('/'))?.pushManager?.getSubscription();
  if (!sub) return;
  await api.delete('/api/v2/push/subscriptions', { once: true, keepalive: true }, { endpoint: sub.endpoint });
  await sub.unsubscribe();
}

/** Takes a push's notification away: the call it rang for was answered or ended. */
export async function clearPushed(tag: string): Promise<void> {
  for (const n of (await taking?.getNotifications({ tag })) ?? []) n.close();
}
