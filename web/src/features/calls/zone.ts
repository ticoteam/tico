import { useEffect } from 'react';
import { ApiError, operation } from '@/api/client';
import { queryClient } from '@/data';
import { calKeys } from './queries';

// A person's time zone is the one they saved: working hours, free times and routing read it, and the server never
// asks Google for it on a read. A person who never saved one gets this device's, once, the first time they open Tico.
const MARK = 'tico-next:zone-checked:';

/** Saves this device's zone as the person's unless one is saved (the server decides, so a saved zone always wins);
 * asked once per person on a device. A refusal is final; a network or server failure is tried again next time. */
export async function saveDeviceZone(person: string): Promise<void> {
  const zone = Intl.DateTimeFormat().resolvedOptions().timeZone;
  if (!zone || localStorage.getItem(MARK + person)) return;
  try {
    const saved = await operation('PUT /api/v2/calendar/settings', { body: { time_zone: zone, only_if_unset: true } });
    if (saved.time_zone === zone) void queryClient.invalidateQueries({ queryKey: calKeys.list });
  } catch (error) {
    if (!(error instanceof ApiError) || error.status === 0 || error.status >= 500) throw error;
  }
  localStorage.setItem(MARK + person, '1');
}

/** `saveDeviceZone` for a signed-in person (not an agent). */
export function useDeviceZone(person: string | undefined) {
  useEffect(() => {
    if (person) saveDeviceZone(person).catch(() => undefined);
  }, [person]);
}
