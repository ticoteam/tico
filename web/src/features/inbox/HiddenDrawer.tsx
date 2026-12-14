import { useInfiniteQuery } from '@tanstack/react-query';
import { Ago } from '@/kit/Ago';
import { Button } from '@/kit/Button';
import { Dialog } from '@/kit/Dialog';
import { Empty } from '@/kit/Empty';
import { Link } from '@/kit/Link';
import { Pill } from '@/kit/Pill';
import { inboxQuery } from './queries';
import { nativeHref, pin } from './triage';

const LANE_LABEL = { tasks: 'Task', threads: 'Thread', mail: 'Email' } as const;

/** What the person's Inbox Rules hid: each with why it is here, a Pin that keeps it in the main list, and a way to
    open it where it lives. */
export function HiddenDrawer({ open, onOpenChange }: { open: boolean; onOpenChange: (open: boolean) => void }) {
  const { data, isPending, isError, isFetchNextPageError, refetch, hasNextPage, fetchNextPage, isFetchingNextPage } = useInfiniteQuery({
    ...inboxQuery('all', 'hidden'),
    enabled: open,
  });
  const pages = data?.pages;
  const resetAt = pages ? pages.findLastIndex((p, n) => n > 0 && p.reset) : -1;
  const activePages = resetAt > 0 ? pages!.slice(resetAt) : pages ?? [];
  const seen = new Set<string>();
  const items = activePages.flatMap((p) => p.items).filter((i) => !seen.has(i.item_ref) && !!seen.add(i.item_ref));
  return (
    <Dialog open={open} onOpenChange={onOpenChange} title="Hidden" description="Items your Inbox Rules keep out of your main list.">
      {isPending ? (
        <p role="status">Loading</p>
      ) : isError && !items.length ? (
        <p className="ibx-status" role="alert">
          Couldn’t load hidden items.{' '}
          <Button variant="quiet" onClick={() => void refetch()}>
            Retry
          </Button>
        </p>
      ) : !items.length ? (
        <Empty icon="inbox" title="Nothing hidden" />
      ) : (
        <ul className="ibx-hidden">
          {items.map((item) => {
            const href = nativeHref(item);
            return (
              <li key={item.item_ref} className="ibx-hidden-row">
                <span className="ibx-row-title">{item.title}</span>
                <Pill>{LANE_LABEL[item.lane]}</Pill>
                <Pill>Filtered by your Inbox Rules</Pill>
                {item.created_at && <Ago at={item.created_at} />}
                <Button variant="quiet" onClick={() => void pin(item)}>
                  Pin
                </Button>
                {href && <Link href={href}>Open</Link>}
              </li>
            );
          })}
        </ul>
      )}
      {isFetchNextPageError ? (
        <p className="ibx-status" role="alert">
          Couldn’t load more.{' '}
          <Button variant="quiet" onClick={() => void fetchNextPage()}>
            Retry
          </Button>
        </p>
      ) : (
        hasNextPage && (
          <Button variant="quiet" busy={isFetchingNextPage} onClick={() => void fetchNextPage()}>
            More
          </Button>
        )
      )}
    </Dialog>
  );
}
