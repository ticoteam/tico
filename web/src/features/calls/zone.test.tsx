import { beforeEach, describe, expect, it, vi } from 'vitest';
import type * as ApiClient from '@/api/client';
import { ApiError } from '@/api/client';
import { queryClient } from '@/data';
import { saveDeviceZone } from './zone';

const opMock = vi.fn();
vi.mock('@/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof ApiClient>();
  return { ...actual, operation: (...args: unknown[]) => opMock(...args) };
});

const device = Intl.DateTimeFormat().resolvedOptions().timeZone;
const save = ['PUT /api/v2/calendar/settings', { body: { time_zone: device, only_if_unset: true } }];

describe('saveDeviceZone', () => {
  beforeEach(() => {
    localStorage.clear();
    opMock.mockReset();
  });

  it("asks the server to save this device's zone unless one is saved, once, and refreshes the calendars", async () => {
    const refresh = vi.spyOn(queryClient, 'invalidateQueries');
    opMock.mockResolvedValue({ time_zone: device, time_zone_set: true });
    await saveDeviceZone('human:ana');
    await saveDeviceZone('human:ana');
    expect(opMock.mock.calls).toEqual([save]);
    expect(refresh).toHaveBeenCalledWith({ queryKey: ['calendar', 'calendars'] });
    refresh.mockRestore();
  });

  it('takes a refusal as final', async () => {
    opMock.mockRejectedValue(new ApiError(403, 'person_only', 'no'));
    await saveDeviceZone('human:ben');
    await saveDeviceZone('human:ben');
    expect(opMock).toHaveBeenCalledTimes(1);
  });

  it('tries again the next time when the network or the server failed', async () => {
    opMock.mockRejectedValueOnce(new ApiError(0, 'network', 'offline', true));
    await expect(saveDeviceZone('human:cara')).rejects.toThrow('offline');
    opMock.mockRejectedValueOnce(new ApiError(503, 'busy', 'busy', true));
    await expect(saveDeviceZone('human:cara')).rejects.toThrow('busy');
    opMock.mockResolvedValue({ time_zone: 'Asia/Tokyo', time_zone_set: true });
    await saveDeviceZone('human:cara');
    await saveDeviceZone('human:cara');
    expect(opMock).toHaveBeenCalledTimes(3);
  });
});
