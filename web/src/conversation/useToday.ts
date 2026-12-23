import { useSyncExternalStore } from 'react';
import { onMinute } from '@/lib';

/** The start of today. A page left open past midnight draws again with the new day. */
export function useToday(): Date {
  const day = useSyncExternalStore(onMinute, () => new Date().toDateString());
  return new Date(day);
}
