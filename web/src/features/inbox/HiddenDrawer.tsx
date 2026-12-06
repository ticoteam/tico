import { useInfiniteQuery } from '@tanstack/react-query';
import { Button } from '@/kit/Button';
import { Dialog } from '@/kit/Dialog';
import { Empty } from '@/kit/Empty';
import { Link } from '@/kit/Link';
import { Pill } from '@/kit/Pill';
import { inboxQuery } from './queries';
import { nativeHref, pin } from './triage';

/** What the person's Inbox Rules hid: each with why it is here, a Pin that keeps it in the main list, and a way to
    open it where it lives. */
export function HiddenDrawer({ open, onOpenChange }: { open: boolean; onOpenChange: (open: boolean) => void }) {
  const { data, isPending, hasNextPage, fetchNextPage, isFetchingNextPage } = useInfiniteQuery({ ...inboxQuery('all', 'hidden'), enabled: open });
  const items = data?.pages.flatMap((p) => p.items) ?? [];
  return (
    <Dialog open={open} onOpenChange={onOpenChange} title="Hidden" description="Items your Inbox Rules keep out of your main list.">
      {isPending ? (
        <p role="status">Loading</p>
      ) : !items.length ? (
        <Empty icon="inbox" title="Nothing hidden" />
      ) : (
        <ul className="ibx-hidden">
          {items.map((item) => {
            const href = nativeHref(item);
            return (
              <li key={item.item_ref} className="ibx-hidden-row">
                <span className="ibx-row-title">{item.title}</span>
                <Pill>Filtered by your Inbox Rules</Pill>
                <Button variant="quiet" onClick={() => void pin(item)}>
                  Pin
                </Button>
                {href && <Link href={href}>Open</Link>}
              </li>
            );
          })}
        </ul>
      )}
      {hasNextPage && (
        <Button variant="quiet" busy={isFetchingNextPage} onClick={() => void fetchNextPage()}>
          More
        </Button>
      )}
    </Dialog>
  );
}
