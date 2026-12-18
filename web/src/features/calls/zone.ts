import { useEffect } from 'react';
import { operation } from '@/api/client';

// A person's time zone is the one they saved: working hours, free times and routing read it, and the server never
// asks Google for it. A person who never saved one gets this device's, once, the first time they open Tico.
const MARK = 'tico-next:zone-checked:';

/** Saves this device's zone as the person's when they have none saved; asked once per person on a device. */
export async function saveDeviceZone(person: string): Promise<void> {
  const zone = Intl.DateTimeFormat().resolvedOptions().timeZone;
  if (!zone || localStorage.getItem(MARK + person)) return;
  const now = await operation('GET /api/v2/calendar/settings', {});
  if (!now.time_zone_set) await operation('PUT /api/v2/calendar/settings', { body: { time_zone: zone } });
  localStorage.setItem(MARK + person, '1');
}

/** `saveDeviceZone` for a signed-in person (not an agent); a failure is tried again the next time Tico opens. */
export function useDeviceZone(person: string | undefined) {
  useEffect(() => {
    if (person) saveDeviceZone(person).catch(() => undefined);
  }, [person]);
}
