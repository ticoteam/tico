import { Ago } from '@/kit/Ago';
import { Empty } from '@/kit/Empty';
import { Pill } from '@/kit/Pill';
import type { InboxItem } from './queries';

const LANE: Record<InboxItem['lane'], string> = { tasks: 'Tasks', threads: 'Threads', mail: 'Mail' };

/** The same items as the deck, one row each in the same order; a row opens the deck on it. */
export function InboxList({ items, current, onOpen }: { items: readonly InboxItem[]; current?: InboxItem; onOpen: (item: InboxItem) => void }) {
  if (!items.length) return <Empty icon="inbox" title="You're all caught up" text="Nothing in your Inbox waits on you." />;
  return (
    <ul className="ibx-list" aria-label="Inbox">
      {items.map((item) => (
        <li key={item.item_ref}>
          <button
            type="button"
            className={item === current ? 'ibx-row is-current' : 'ibx-row'}
            aria-current={item === current ? 'true' : undefined}
            onClick={() => onOpen(item)}
          >
            <Pill>{LANE[item.lane]}</Pill>
            <span className="ibx-row-title">{item.title}</span>
            {item.line && item.line !== item.title && <span className="ibx-row-line">{item.line}</span>}
            {item.created_at && <Ago at={item.created_at} />}
          </button>
        </li>
      ))}
    </ul>
  );
}
