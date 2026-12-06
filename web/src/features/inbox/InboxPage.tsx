import { useInfiniteQuery, useQueryClient } from '@tanstack/react-query';
import { useEffect, useMemo, useRef, useState } from 'react';
import { queryClient, threadLost } from '@/data';
import { letterQuery } from '@/features/threads/routing';
import { Button } from '@/kit/Button';
import { IconButton } from '@/kit/IconButton';
import { Segmented } from '@/kit/Segmented';
import { SkeletonRows } from '@/kit/Skeleton';
import { usePref } from '@/prefs';
import { useCommits } from './commits';
import { HiddenDrawer } from './HiddenDrawer';
import { InboxDeck } from './InboxDeck';
import { InboxList } from './InboxList';
import { countText, inboxKeys, inboxQuery, refreshInbox, type InboxItem, type Section } from './queries';
import { RulesSheet } from './RulesSheet';
import { leftCount, markRead, pendingKey, snooze, snoozeTimes, visible, type Pending, type Triage } from './triage';
import './inbox.css';

type Mode = 'deck' | 'list';
const MODES = [
  { value: 'deck', label: 'Deck' },
  { value: 'list', label: 'List' },
] as const;
/** How many mail cards past the open one have their letters read ahead. */
const MAIL_AHEAD = 2;

const MAIL_STATUS: Record<string, string> = {
  refused: 'Gmail refused to share your mail: reconnect Google in Settings.',
  unavailable: "Gmail didn't answer: your mail will show when it does.",
};

/** A key press meant for the page, not for a box being typed in. */
const typing = (e: KeyboardEvent) => {
  const el = e.target as HTMLElement | null;
  return !!el && (el.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName));
};

export function InboxPage() {
  const [mode, setMode] = usePref<Mode>('inbox.mode.v1', 'deck');
  const [section, setSection] = useState<Extract<Section, 'main' | 'snoozed'>>('main');
  const [rulesOpen, setRulesOpen] = useState(false);
  const [hiddenOpen, setHiddenOpen] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const client = useQueryClient();
  const read = useInfiniteQuery(inboxQuery('all', section));
  const pages = read.data?.pages;
  const first = pages?.[0];
  // A page read after Decide's answers moved the order is the list's first page again (`reset`): the pages before it
  // leave, and the list goes on from it.
  const again = pages ? pages.findIndex((p, n) => n > 0 && p.reset) : -1;
  useEffect(() => {
    const restart = pages?.[again];
    if (again > 0 && restart) client.setQueryData(inboxKeys.list('all', section), { pages: [restart], pageParams: [null] });
  }, [again, pages, client, section]);
  // Triaged here with its write pending, by the version the person saw: out of view until it settles (or Undo).
  const [pending, setPending] = useState<ReadonlyMap<string, Pending>>(new Map());
  const [at, setAt] = useState<string | null>(null);
  const [last, setLast] = useState(0);
  const [held, setHeld] = useState<InboxItem | null>(null);
  // Each item once: pages read across a move of the order may both hold it.
  const loaded = useMemo(() => {
    const seen = new Set<string>();
    return (pages ?? []).flatMap((p) => p.items).filter((i) => !seen.has(i.item_ref) && !!seen.add(i.item_ref));
  }, [pages]);
  const listed = useMemo(() => visible(loaded, pending, section), [loaded, pending, section]);
  // The card on screen stays on screen when the Inbox is read again (answers about other items landed and moved them):
  // `at` names it from its first draw. Moved past the pages loaded, it is kept where it was while the list may still
  // hold it; it goes when the whole list is read without it, its thread is lost, or it is triaged, and the card that
  // took its place shows.
  const keep =
    !!held &&
    held.item_ref === at &&
    !listed.some((i) => i.item_ref === at) &&
    read.hasNextPage &&
    visible([held], pending, section).length > 0 &&
    !(held.lane === 'threads' && held.thread_id && threadLost(held.thread_id));
  const items = keep && held ? [...listed.slice(0, last), held, ...listed.slice(last)] : listed;
  const found = items.findIndex((i) => i.item_ref === at);
  const index = found >= 0 ? found : Math.min(last, Math.max(0, items.length - 1));
  const current = items[index];
  if (current && current.item_ref !== at) setAt(current.item_ref);
  if (current && current !== held) setHeld(current);
  if (index !== last) setLast(index);
  const show = (s: Extract<Section, 'main' | 'snoozed'>) => {
    setSection(s);
    setAt(null);
    setLast(0);
  };
  const commits = useCommits();
  const triage: Triage = {
    commits,
    hold: (item, kind) => {
      const next = items[items.indexOf(item) + 1];
      setPending((m) => new Map(m).set(pendingKey(item), kind));
      if (!(section === 'snoozed' && kind === 'snooze')) setAt(next?.item_ref ?? null);
    },
    release: (item, focus = false) => {
      setPending((m) => {
        if (!m.has(pendingKey(item))) return m;
        const n = new Map(m);
        n.delete(pendingKey(item));
        return n;
      });
      if (focus) setAt(item.item_ref);
    },
  };
  const step = (by: 1 | -1) => {
    if (!current) return;
    const next = items[items.indexOf(current) + by];
    if (next) setAt(next.item_ref);
  };

  // The next mail cards' letters, read while the person is on this one.
  const ahead = current ? items.slice(items.indexOf(current) + 1).filter((i) => i.lane === 'mail').slice(0, MAIL_AHEAD) : [];
  const aheadKey = ahead.map((i) => i.item_ref).join(',');
  useEffect(() => {
    for (const i of ahead) if (i.mailbox && i.mail_thread_id) void queryClient.prefetchQuery(letterQuery(i.mailbox, i.mail_thread_id));
    // eslint-disable-next-line react-hooks/exhaustive-deps -- the refs say which cards; the array is new each draw
  }, [aheadKey]);

  // the key handler reads the newest card and handlers, kept after each draw
  const keys = useRef({ current, step, triage, mode });
  useEffect(() => {
    keys.current = { current, step, triage, mode };
  });
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (typing(e) || e.metaKey || e.ctrlKey || e.altKey) return;
      const { current: item, step: go, triage: t, mode: m } = keys.current;
      const k = e.key;
      if (k === 'j') go(1);
      else if (k === 'k') go(-1);
      else if (k === 'h') setHiddenOpen(true);
      else if (!item || m !== 'deck') return;
      else if ((k === 'e' || k === 'E') && item.lane !== 'tasks') markRead(t, item, k === 'E' && item.lane === 'mail');
      else if (k === 's' && (item.lane !== 'tasks' || item.snoozable)) void snooze(t, item, snoozeTimes()[1]!.until);
      else if (k === 'r') document.querySelector<HTMLElement>('.ibx-card textarea, .ibx-card [contenteditable="true"]')?.focus();
      else return;
      e.preventDefault();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, []);

  const counts = first?.counts;
  const left = leftCount(counts?.main ?? 0, loaded, pending, section);
  const status = first ? MAIL_STATUS[first.mail_status] : undefined;
  return (
    <main className="pane page ibx" aria-labelledby="ibx-h">
      <header className="ibx-top">
        <h1 id="ibx-h">Inbox</h1>
        <span className="ibx-left" aria-live="polite">
          {countText(left, !!counts?.capped)} Left
          {first?.scoring && <span className="ibx-scoring">Sorting by your rules</span>}
        </span>
        <Segmented label="Show as" options={MODES} value={mode} onValueChange={setMode} />
        <Button variant="quiet" onClick={() => setHiddenOpen(true)}>
          Hidden ({countText(counts?.hidden ?? 0, !!counts?.capped)})
        </Button>
        <Button variant={section === 'snoozed' ? 'primary' : 'quiet'} aria-pressed={section === 'snoozed'} onClick={() => show(section === 'snoozed' ? 'main' : 'snoozed')}>
          Snoozed
        </Button>
        <Button variant="quiet" icon="rules" onClick={() => setRulesOpen(true)}>
          Rules
        </Button>
        <IconButton
          icon="refresh"
          label="Refresh"
          quiet
          disabled={refreshing}
          onClick={() => {
            setRefreshing(true);
            void refreshInbox('all', section).finally(() => setRefreshing(false));
          }}
        />
      </header>
      {status && (
        <p className="ibx-status" role="status">
          {status}
        </p>
      )}
      {first?.ranked_by === 'rules_off' && (
        <p className="ibx-status" role="status">
          Your Rules are paused: Decide is off or at its monthly limit, so nothing is hidden.
        </p>
      )}
      {first?.partial_coverage && (
        <p className="ibx-status" role="status">
          Some threads were left out: there were more than the Inbox reads at once.
        </p>
      )}
      {read.isPending ? (
        <SkeletonRows label="Loading your Inbox" />
      ) : read.isError ? (
        <p className="ibx-status" role="alert">
          Your Inbox didn't load. <Button variant="quiet" onClick={() => void read.refetch()}>Try again</Button>
        </p>
      ) : mode === 'deck' ? (
        <InboxDeck items={items} current={current} triage={triage} onStep={step} />
      ) : (
        <InboxList
          items={items}
          current={current}
          onOpen={(item: InboxItem) => {
            setAt(item.item_ref);
            setMode('deck');
          }}
        />
      )}
      {read.hasNextPage && (
        <Button variant="quiet" busy={read.isFetchingNextPage} onClick={() => void read.fetchNextPage()}>
          More
        </Button>
      )}
      <RulesSheet open={rulesOpen} onOpenChange={setRulesOpen} rules={first?.rules ?? ''} previous={first?.previous_rules ?? null} canRevert={!!first?.can_revert} />
      <HiddenDrawer open={hiddenOpen} onOpenChange={setHiddenOpen} />
    </main>
  );
}
