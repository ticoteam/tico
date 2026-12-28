import { queryOptions, useQuery } from '@tanstack/react-query';
import { useEffect } from 'react';
import { adaptMe } from '@/api/adapt';
import { api } from '@/api/client';
import type { GetMeResponse } from '@/api/schema';
import { keys } from '@/data/keys';
import { readPref, writePref } from '@/prefs';

/** The signed-in person (GET /api/v2/me). */
export const meQuery = queryOptions({
  queryKey: keys.me(),
  queryFn: async ({ signal }) => adaptMe(await api.get<GetMeResponse>('/api/v2/me', { signal })),
});

const MY_ID = 'my-id.v1';

/** Your actor id, to lay out a page by and to say "You". Until /me is read, the one this device read here last, so your
    own page and a teammate's open in their own shape, and your name never shows first and then turns into "You". A guess
    until then: what is read or sent waits for `meQuery` itself. */
export function useMyId(): string | undefined {
  const { data: id } = useQuery({ ...meQuery, select: (me) => me.id });
  useEffect(() => {
    if (id && id !== readPref(MY_ID, '')) writePref(MY_ID, id);
  }, [id]);
  return id ?? (readPref(MY_ID, '') || undefined);
}
