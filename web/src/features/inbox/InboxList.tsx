import { useEffect, useRef, useState } from 'react';
import { useActorIdentity } from '@/data/directory';
import { senderName } from '@/features/threads/routing';
import { Ago } from '@/kit/Ago';
import { Button } from '@/kit/Button';
import { Empty } from '@/kit/Empty';
import { Icon, type IconName } from '@/kit/Icon';
import { Pill } from '@/kit/Pill';
import { isTico, TICO_NAME } from '@/lib/actors';
import { BULK_MAIL_MSG_CAP, type InboxItem, type Lane } from './queries';

const LANE_ICON: Record<InboxItem['lane'], IconName> = { tasks: 'check', threads: 'threads', mail: 'mail' };

const LANE_TABS: readonly { value: Lane; label: string }[] = [
  { value: 'all', label: 'All' },
  { value: 'tasks', label: 'Tasks' },
  { value: 'threads', label: 'Threads' },
  { value: 'mail', label: 'Mail' },
];

export interface QueueGroup {
  id: 'needs_you' | 'worth_seeing' | 'all';
  label: string;
  items: InboxItem[];
}

/** True when a Main item belongs in the high-priority "Needs you" group (tasks, open @mentions, DMs, due items,
    automation-flagged `needs_owner` mail, or high Decide score). */
export function isNeedsYou(item: InboxItem): boolean {
  if (item.lane === 'tasks') return true;
  if (item.mention || item.direct || item.needs_owner || item.due_at || item.pinned) return true;
  if (item.side?.handed_back_by) return true;
  return item.score >= 0.65;
}

/** Group queue items for quick visual scanning: Main splits into Needs you / Worth seeing; other sections stay flat. */
export function groupQueueItems(
  items: readonly InboxItem[],
  section: 'main' | 'snoozed' | 'passed',
): QueueGroup[] {
  if (section !== 'main') {
    return items.length ? [{ id: 'all', label: section === 'passed' ? 'With others' : 'Snoozed', items: [...items] }] : [];
  }
  const needs: InboxItem[] = [];
  const worth: InboxItem[] = [];
  for (const item of items) {
    if (isNeedsYou(item)) needs.push(item);
    else worth.push(item);
  }
  const groups: QueueGroup[] = [];
  if (needs.length) groups.push({ id: 'needs_you', label: 'Needs you', items: needs });
  if (worth.length) groups.push({ id: 'worth_seeing', label: 'Worth seeing', items: worth });
  return groups;
}

function RowSender({ item }: { item: InboxItem }) {
  const actor = useActorIdentity(item.lane === 'mail' ? null : item.sender);
  const name =
    item.lane === 'mail'
      ? senderName({ from_header: item.sender }) || item.mailbox || 'Email'
      : actor?.name || (isTico(item.sender) ? TICO_NAME : '');
  if (!name) return null;
  return <span className="ibx-q-who">{name}</span>;
}

export interface InboxListProps {
  items: readonly InboxItem[];
  currentRef: string | null;
  section: 'main' | 'snoozed' | 'passed';
  lane: Lane;
  passedCount?: number;
  loading?: boolean;
  hasMore?: boolean;
  loadingMore?: boolean;
  onSelect: (itemRef: string) => void;
  onLaneChange: (lane: Lane) => void;
  onSectionChange: (section: 'main' | 'snoozed' | 'passed') => void;
  onLoadMore?: () => void;
  onBulkArchive?: (items: InboxItem[]) => void;
}

/** Scannable queue of Inbox items — rendered both as the collapsible Desktop left rail and inside the Mobile Queue
    sheet. Preserves exact deck order so J/K never jumps across rows, supports quick lane filtering, and offers bounded
    single-mailbox Mail bulk archive. */
export function InboxList({
  items,
  currentRef,
  section,
  lane,
  passedCount = 0,
  loading = false,
  hasMore = false,
  loadingMore = false,
  onSelect,
  onLaneChange,
  onSectionChange,
  onLoadMore,
  onBulkArchive,
}: InboxListProps) {
  const viewKey = `${section}:${lane}`;
  const [sel, setSel] = useState<{ view: string; on: boolean; refs: readonly string[] }>({
    view: viewKey,
    on: false,
    refs: [],
  });
  const scrollRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!currentRef || !scrollRef.current) return;
    const row = scrollRef.current.querySelector<HTMLElement>('[data-queue-current="true"]');
    row?.scrollIntoView?.({ block: 'nearest' });
  }, [currentRef]);

  const visibleMail = items.filter((i) => i.lane === 'mail' && !!i.mailbox && (i.msg_ids?.length ?? 0) > 0);
  const canBulk = !!onBulkArchive && section === 'main' && visibleMail.length > 0;
  const activeSelecting = sel.view === viewKey && sel.on && canBulk;
  const rawPicked = activeSelecting ? sel.refs : [];

  // Enforce single-mailbox lock, non-empty msg_ids, and <= 500 msg_ids cap consistently with `bulkArchiveMail`.
  const byRef = new Map(items.map((i) => [i.item_ref, i]));
  let lockedBox: string | null = null;
  const pickedItems: InboxItem[] = [];
  const pickedSet = new Set<string>();
  const pickedMsgIds = new Set<string>();
  for (const ref of rawPicked) {
    const it = byRef.get(ref);
    if (!it || it.lane !== 'mail' || !it.mailbox || !(it.msg_ids?.length ?? 0)) continue;
    if (lockedBox === null) lockedBox = it.mailbox;
    else if (it.mailbox !== lockedBox) continue;
    const add = (it.msg_ids ?? []).filter((id) => !pickedMsgIds.has(id));
    if (pickedMsgIds.size + add.length > BULK_MAIL_MSG_CAP) continue;
    for (const id of add) pickedMsgIds.add(id);
    pickedItems.push(it);
    pickedSet.add(it.item_ref);
  }

  const togglePick = (item: InboxItem) => {
    if (item.lane !== 'mail' || !item.mailbox || !(item.msg_ids?.length ?? 0)) return;
    if (pickedSet.has(item.item_ref)) {
      setSel({ view: viewKey, on: true, refs: [...pickedSet].filter((r) => r !== item.item_ref) });
      return;
    }
    if (lockedBox && item.mailbox !== lockedBox) return;
    const extra = (item.msg_ids ?? []).filter((id) => !pickedMsgIds.has(id)).length;
    if (pickedMsgIds.size + extra > BULK_MAIL_MSG_CAP) return;
    setSel({ view: viewKey, on: true, refs: [...pickedSet, item.item_ref] });
  };

  const exitSelect = () => setSel({ view: viewKey, on: false, refs: [] });

  const runBulk = () => {
    if (!pickedItems.length || !onBulkArchive) return;
    onBulkArchive(pickedItems);
    exitSelect();
  };

  return (
    <aside className="ibx-queue" aria-label="Inbox queue">
      <div className="ibx-q-top">
        <div className="ibx-q-chips" role="tablist" aria-label="Filter queue">
          {section === 'main' &&
            LANE_TABS.map((t) => (
              <button
                key={t.value}
                type="button"
                role="tab"
                aria-selected={lane === t.value}
                className={lane === t.value ? 'ibx-q-chip is-on' : 'ibx-q-chip'}
                onClick={() => {
                  exitSelect();
                  onLaneChange(t.value);
                }}
              >
                {t.label}
              </button>
            ))}
          {section !== 'main' && (
            <button
              type="button"
              role="tab"
              aria-selected={false}
              className="ibx-q-chip"
              onClick={() => {
                exitSelect();
                onSectionChange('main');
              }}
            >
              Main
            </button>
          )}
          {(passedCount > 0 || section === 'passed') && (
            <button
              type="button"
              role="tab"
              aria-selected={section === 'passed'}
              className={section === 'passed' ? 'ibx-q-chip is-on' : 'ibx-q-chip'}
              onClick={() => {
                exitSelect();
                onSectionChange(section === 'passed' ? 'main' : 'passed');
              }}
            >
              With others{passedCount > 0 ? ` · ${passedCount}` : ''}
            </button>
          )}
        </div>
        {canBulk && !activeSelecting && (
          <Button variant="quiet" onClick={() => setSel({ view: viewKey, on: true, refs: [] })}>
            Select
          </Button>
        )}
      </div>

      {activeSelecting && (
        <div className="ibx-q-bulk" role="region" aria-label="Bulk archive mail">
          <span className="ibx-q-bulk-note">
            {pickedItems.length
              ? `${pickedItems.length} email${pickedItems.length === 1 ? '' : 's'} (${lockedBox})`
              : 'Pick emails from one mailbox'}
          </span>
          <span className="ibx-q-bulk-acts">
            <Button variant="quiet" onClick={exitSelect}>
              Cancel
            </Button>
            <Button variant="primary" disabled={!pickedItems.length} onClick={runBulk}>
              {pickedItems.length ? `Archive ${pickedItems.length}` : 'Archive'}
            </Button>
          </span>
        </div>
      )}

      <div className="ibx-q-scroll" ref={scrollRef}>
        {loading && !items.length ? (
          <p className="ibx-status" role="status">
            Loading
          </p>
        ) : !items.length ? (
          <Empty icon="inbox" title="Nothing here" />
        ) : (
          <ul className="ibx-q-list" aria-label="Queue items">
            {items.map((item) => {
              const selected = item.item_ref === currentRef;
              const title = item.lane === 'mail' ? item.subject || item.title || '(no subject)' : item.title;
              const mailSelectable = item.lane === 'mail' && !!item.mailbox && (item.msg_ids?.length ?? 0) > 0;
              const checked = pickedSet.has(item.item_ref);
              const disabledPick =
                !mailSelectable ||
                (!!lockedBox && item.mailbox !== lockedBox) ||
                (!checked &&
                  pickedMsgIds.size + (item.msg_ids ?? []).filter((id) => !pickedMsgIds.has(id)).length >
                    BULK_MAIL_MSG_CAP);
              const needsYou = section === 'main' && isNeedsYou(item);
              return (
                <li key={item.item_ref} className="ibx-q-item">
                  {activeSelecting ? (
                    <label className={disabledPick ? 'ibx-q-row is-pick is-disabled' : 'ibx-q-row is-pick'}>
                      <input
                        type="checkbox"
                        checked={checked}
                        disabled={disabledPick}
                        onChange={() => togglePick(item)}
                      />
                      <span className="ibx-q-row-body">
                        <span className="ibx-q-row-top">
                          <Icon name={LANE_ICON[item.lane]} />
                          <RowSender item={item} />
                          {item.created_at && <Ago at={item.created_at} />}
                        </span>
                        <span className="ibx-q-title">{title}</span>
                      </span>
                    </label>
                  ) : (
                    <button
                      type="button"
                      className={selected ? 'ibx-q-row is-current' : 'ibx-q-row'}
                      aria-current={selected ? 'true' : undefined}
                      data-queue-current={selected ? 'true' : undefined}
                      onClick={() => onSelect(item.item_ref)}
                    >
                      <span className="ibx-q-row-top">
                        <Icon name={LANE_ICON[item.lane]} />
                        <RowSender item={item} />
                        {item.created_at && <Ago at={item.created_at} />}
                      </span>
                      <span className="ibx-q-title">{title}</span>
                      {(needsYou || item.side || item.passed_from?.waiting) && (
                        <span className="ibx-q-meta">
                          {needsYou && <Pill>Needs you</Pill>}
                          {item.side && (
                            <Pill>{item.side.unread > 0 ? `Team · ${item.side.unread}` : 'Team'}</Pill>
                          )}
                          {item.passed_from?.waiting && <Pill>Send back</Pill>}
                        </span>
                      )}
                    </button>
                  )}
                </li>
              );
            })}
          </ul>
        )}
        {hasMore && onLoadMore && (
          <div className="ibx-q-more">
            <Button variant="quiet" busy={loadingMore} onClick={onLoadMore}>
              Load more
            </Button>
          </div>
        )}
      </div>
    </aside>
  );
}
