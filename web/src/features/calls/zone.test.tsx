import { beforeEach, describe, expect, it, vi } from 'vitest';
import type * as ApiClient from '@/api/client';
import { saveDeviceZone } from './zone';

const opMock = vi.fn();
vi.mock('@/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof ApiClient>();
  return { ...actual, operation: (...args: unknown[]) => opMock(...args) };
});

const device = Intl.DateTimeFormat().resolvedOptions().timeZone;
const answer = (set: boolean) => (op: string) => (op.startsWith('GET') ? { time_zone_set: set } : {});

describe('saveDeviceZone', () => {
  beforeEach(() => {
    localStorage.clear();
    opMock.mockReset();
  });

  it("saves this device's zone for a person with none saved, and asks only once", async () => {
    opMock.mockImplementation(answer(false));
    await saveDeviceZone('human:ana');
    await saveDeviceZone('human:ana');
    expect(opMock.mock.calls).toEqual([
      ['GET /api/v2/calendar/settings', {}],
      ['PUT /api/v2/calendar/settings', { body: { time_zone: device } }],
    ]);
  });

  it('never changes a zone the person saved', async () => {
    opMock.mockImplementation(answer(true));
    await saveDeviceZone('human:ben');
    expect(opMock.mock.calls).toEqual([['GET /api/v2/calendar/settings', {}]]);
  });

  it('tries again the next time when the save failed', async () => {
    opMock.mockRejectedValueOnce(new Error('offline'));
    await expect(saveDeviceZone('human:cara')).rejects.toThrow('offline');
    opMock.mockImplementation(answer(true));
    await saveDeviceZone('human:cara');
    expect(opMock).toHaveBeenCalledTimes(2);
  });
});
