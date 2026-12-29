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

/** Whether a goal list (or a goal in it) takes `dragged`: only a list the viewer may put in order (`data-arrange`), and
    another owner's only a goal the viewer may hand on (`data-move`), so a drop the server would refuse is never offered. */
export function takesGoal(zone: Element, dragged: HTMLElement): boolean {
  const list = zone.closest<HTMLElement>('.al-goals');
  if (zone === dragged || !list || list.dataset.arrange === undefined) return false;
  return list.dataset.owner === dragged.closest<HTMLElement>('.al-goals')?.dataset.owner || dragged.dataset.move !== undefined;
}
