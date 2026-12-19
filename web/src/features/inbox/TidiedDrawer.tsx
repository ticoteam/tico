import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useState } from 'react';
import { Button } from '@/kit/Button';
import { Dialog } from '@/kit/Dialog';
import { Empty } from '@/kit/Empty';
import { Pill } from '@/kit/Pill';
import { toast } from '@/kit/Toast';
import { inboxTidiedQuery, markItem, rereadInbox, type InboxTidied, type InboxTidiedItem } from './queries';

/** What the person's Assistant cleared in its daily Inbox tidy: each item with its one-line reason and an Undo that
    clears the mark, so the item is back in the main list. */
export function TidiedDrawer({ open, onOpenChange }: { open: boolean; onOpenChange: (open: boolean) => void }) {
  const client = useQueryClient();
  const { data, isPending, isError, refetch } = useQuery({ ...inboxTidiedQuery, enabled: open });
  const [undoing, setUndoing] = useState<string | null>(null);
  const items = data?.items ?? [];
  const undo = async (item: InboxTidiedItem) => {
    if (undoing) return;
    setUndoing(item.item_ref);
    try {
      await markItem({ item_ref: item.item_ref, clear_state: true });
      client.setQueryData<InboxTidied>(inboxTidiedQuery.queryKey, (v) => v && { ...v, items: v.items.filter((i) => i.item_ref !== item.item_ref) });
      toast({ text: 'Back in your Inbox' });
    } catch {
      toast({ text: "Couldn't undo it", kind: 'failed' });
    } finally {
      setUndoing(null);
      void rereadInbox();
    }
  };
  return (
    <Dialog open={open} onOpenChange={onOpenChange} title="Tidied" description="Cleared by your Assistant.">
      {isPending ? (
        <p role="status">Loading</p>
      ) : isError && !items.length ? (
        <p className="ibx-status" role="alert">
          Couldn’t load them.{' '}
          <Button variant="quiet" onClick={() => void refetch()}>
            Retry
          </Button>
        </p>
      ) : !items.length ? (
        <Empty icon="inbox" title="Nothing tidied" />
      ) : (
        <ul className="ibx-hidden">
          {items.map((item) => (
            <li key={item.item_ref} className="ibx-hidden-row">
              <span className="ibx-row-title">{item.title}</span>
              <Pill>{item.reason}</Pill>
              <Button
                variant="quiet"
                busy={undoing === item.item_ref}
                disabled={undoing !== null && undoing !== item.item_ref}
                onClick={() => void undo(item)}
              >
                Undo
              </Button>
            </li>
          ))}
        </ul>
      )}
    </Dialog>
  );
}
