import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { api } from '@/api/client';
import { canPush, clearPushed, endPush, pushed, takePush } from './push';

// This browser's Web Push (docs/push.md), with a stand-in for the browser's push service.

const KEY = 'AQIDBA'; // bytes 1 2 3 4
const bytes = (...b: number[]) => Uint8Array.from(b).buffer;
class Sub {
  options: { applicationServerKey: ArrayBuffer };
  unsubscribe = vi.fn(async () => {
    if (held === this) held = null;
    return true;
  });
  constructor(key: ArrayBuffer) {
    this.options = { applicationServerKey: key };
  }
  endpoint = 'https://push.example/one';
  toJSON() {
    return { endpoint: this.endpoint, keys: { p256dh: 'p', auth: 'a' } };
  }
}
let held: Sub | null = null;
const shown = [{ tag: 'call-c1', close: vi.fn() }];
const subscribe = vi.fn(async (o: { applicationServerKey: Uint8Array<ArrayBuffer> }) => (held = new Sub(o.applicationServerKey.buffer)));
const worker = { pushManager: { getSubscription: async () => held, subscribe }, getNotifications: async ({ tag }: { tag: string }) => shown.filter((n) => n.tag === tag) };
const register = vi.fn(async () => worker);

beforeEach(() => {
  held = null;
  Object.defineProperty(navigator, 'serviceWorker', { configurable: true, value: { register, ready: Promise.resolve(worker), getRegistration: async () => worker } });
  vi.stubGlobal('PushManager', class {});
  vi.stubGlobal('Notification', { permission: 'granted' });
  vi.spyOn(api, 'get').mockResolvedValue({ key: KEY });
  vi.spyOn(api, 'post').mockResolvedValue({ subscribed: true });
  vi.spyOn(api, 'delete').mockResolvedValue({ subscribed: false });
});
afterEach(async () => {
  await endPush();
  Reflect.deleteProperty(navigator, 'serviceWorker');
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  vi.clearAllMocks();
});

describe('this browser’s push', () => {
  it('subscribes with the server’s key and gives the server the subscription', async () => {
    await takePush();
    expect(register).toHaveBeenCalledWith('/sw.js');
    expect([...new Uint8Array(held!.options.applicationServerKey)]).toEqual([1, 2, 3, 4]);
    expect(api.post).toHaveBeenCalledWith('/api/v2/push/subscriptions', { endpoint: 'https://push.example/one', keys: { p256dh: 'p', auth: 'a' } });
    expect(pushed()).toBe(true);
  });

  it('keeps a subscription made for this key, and replaces one made for another', async () => {
    const own = (held = new Sub(bytes(1, 2, 3, 4)));
    await takePush();
    expect(held).toBe(own);
    expect(subscribe).not.toHaveBeenCalled();

    const old = (held = new Sub(bytes(9, 9)));
    await takePush();
    expect(old.unsubscribe).toHaveBeenCalled();
    expect(subscribe).toHaveBeenCalledTimes(1);
  });

  it('asks for nothing where notifications are not allowed', async () => {
    vi.stubGlobal('Notification', { permission: 'default' });
    expect(canPush()).toBe(false);
    await takePush();
    expect(register).not.toHaveBeenCalled();
    expect(pushed()).toBe(false);
  });

  it('ends on the server and in the browser, and takes away a notification it showed', async () => {
    await takePush();
    await clearPushed('call-c1');
    expect(shown[0]!.close).toHaveBeenCalled();
    const sub = held!;
    await endPush();
    expect(api.delete).toHaveBeenCalledWith('/api/v2/push/subscriptions', expect.anything(), { endpoint: 'https://push.example/one' });
    expect(sub.unsubscribe).toHaveBeenCalled();
    expect(pushed()).toBe(false);
  });
});
