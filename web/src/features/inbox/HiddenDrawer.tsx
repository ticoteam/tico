import { useInfiniteQuery } from '@tanstack/react-query';
import { useState } from 'react';
import { Ago } from '@/kit/Ago';
import { Button } from '@/kit/Button';
import { Dialog } from '@/kit/Dialog';
import { Empty } from '@/kit/Empty';
import { Link } from '@/kit/Link';
import { Pill } from '@/kit/Pill';
import { inboxQuery, type InboxItem } from './queries';
import { nativeHref, pin } from './triage';

const LANE_LABEL = { tasks: 'Task', threads: 'Thread', mail: 'Email' } as const;

/** What the person's Inbox Rules hid, and the duplicates folded under a card in Main: each with why it is here, a
    1-click "Show these" rule action (not for a duplicate: no rule hid it), a Pin that keeps this specific item in Main,
    and a way to open it where it lives. */
export function HiddenDrawer({
  open,
  onOpenChange,
  onTeachShow,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onTeachShow?: (item: InboxItem) => Promise<void> | void;
}) {
  const [teachingRef, setTeachingRef] = useState<string | null>(null);
  const { data, isPending, isError, isFetchNextPageError, refetch, hasNextPage, fetchNextPage, isFetchingNextPage } = useInfiniteQuery({
    ...inboxQuery('all', 'hidden'),
    enabled: open,
  });
  const pages = data?.pages;
  const resetAt = pages ? pages.findLastIndex((p, n) => n > 0 && p.reset) : -1;
  const activePages = resetAt > 0 ? pages!.slice(resetAt) : pages ?? [];
  const seen = new Set<string>();
  const items = activePages.flatMap((p) => p.items).filter((i) => !seen.has(i.item_ref) && !!seen.add(i.item_ref));
  const teach = async (item: InboxItem) => {
    if (!onTeachShow || teachingRef) return;
    setTeachingRef(item.item_ref);
    try {
      await onTeachShow(item);
    } finally {
      setTeachingRef(null);
    }
  };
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
                <Pill>{item.hidden_by || 'Filtered by your Inbox Rules'}</Pill>
                {item.created_at && <Ago at={item.created_at} />}
                {onTeachShow && !item.folded_into && (
                  <Button
                    variant="quiet"
                    busy={teachingRef === item.item_ref}
                    disabled={teachingRef !== null && teachingRef !== item.item_ref}
                    onClick={() => void teach(item)}
                  >
                    Show these
                  </Button>
                )}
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
