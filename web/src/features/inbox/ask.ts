import { useQuery } from '@tanstack/react-query';
import { flowQuery } from '@/features/tasks/routing';
import type { InboxItem } from './queries';

/** The ❓ a Tasks item asks, as its task has it in Needs you: what the card's chips answer and what the box under the
    deck answers. None for another lane, or a Tasks item that is an approval or a held write. */
export function useAsk(item: InboxItem | undefined) {
  const { data: flow } = useQuery({ ...flowQuery, enabled: item?.lane === 'tasks' && !!item.needs_id });
  const on = item?.lane === 'tasks' ? flow?.items.find((i) => i.id === item.task_id) : undefined;
  const question = on?.entries?.find((e) => e.id === item?.needs_id)?.question;
  return on && question ? { task: on.id, question } : null;
}
