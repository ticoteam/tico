import type { InboxItem } from './queries';

export type QueueRow = { item: InboxItem; members: InboxItem[] };

// Folds each sibling under its anchor in deck order. `members` is the whole group, anchor first; `item` is the one shown:
// the anchor, or the member the cursor names, so the card and its reply go to that thread. A sibling whose anchor is not
// on the page, or comes after it, keeps its own row, so no thread ever becomes unreachable when the anchor is answered,
// snoozed or paged out.
export function groupMatchingThreads(items: InboxItem[], activeRef?: string | null): QueueRow[] {
  const rows: QueueRow[] = [];
  const byAnchor = new Map<string, QueueRow>();
  for (const item of items) {
    const anchor = item.matching_thread_ref && byAnchor.get(item.matching_thread_ref);
    if (anchor && item.lane === 'threads' && !item.pinned && !item.passed_from && item.sender?.startsWith('human:') && item.sender === anchor.item.sender) {
      anchor.members.push(item);
      continue;
    }
    const own: QueueRow = { item, members: [item] };
    rows.push(own);
    if (item.lane === 'threads' && !item.matching_thread_ref && !item.pinned && !item.passed_from) byAnchor.set(item.item_ref, own);
  }
  for (const row of rows) {
    const picked = activeRef ? row.members.find((m) => m.item_ref === activeRef) : undefined;
    if (picked) row.item = picked;
  }
  return rows;
}
