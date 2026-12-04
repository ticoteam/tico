import { useRouter } from '@tanstack/react-router';
import { useCallback } from 'react';
import { refusal, registry } from '@/actions';
import { runIn } from '@/actions/run';
import { toast } from '@/kit/Toast';

/** Press an action as the person's click, on this page's router; say why when the server refuses it (the change is
    already taken back). */
export function usePress() {
  const router = useRouter();
  return useCallback(
    async (id: string, input: unknown): Promise<boolean> => {
      const r = await runIn(registry, id, input, 'click', router);
      if (!r.ok) toast(refusal(r, "Couldn't save"));
      return r.ok;
    },
    [router],
  );
}
