import { useInfiniteQuery, useQueryClient } from '@tanstack/react-query';
import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { queryClient, threadLost } from '@/data';
import { letterQuery } from '@/features/threads/routing';
import { Button } from '@/kit/Button';
import { Count } from '@/kit/Count';
import { IconButton } from '@/kit/IconButton';
import { Segmented } from '@/kit/Segmented';
import { SkeletonRows } from '@/kit/Skeleton';
import { snoozeTimes } from '@/lib';
import { motionLevel } from '@/motion';
import { usePref } from '@/prefs';
import { setInboxAsker } from './asker';
import { useAsk } from './ask';
import { useCommits } from './commits';
import { HiddenDrawer } from './HiddenDrawer';
import { InboxDeck } from './InboxDeck';
import { InboxList } from './InboxList';
import { countText, inboxKeys, inboxQuery, refreshInbox, type InboxItem, type Lane, type Section } from './queries';
import { ReplyBar } from './ReplyBar';
import { RulesSheet } from './RulesSheet';
import { leftCount, markRead, pendingKey, snooze, visible, type Pending, type Triage } from './triage';
import './inbox.css';

type Mode = 'deck' | 'list';
const MODES = [
  { value: 'deck', label: 'Deck' },
  { value: 'list', label: 'List' },
] as const;
/** How many mail cards past the open one have their letters read ahead. */
const MAIL_AHEAD = 2;

const LANES: { value: Lane; label: string }[] = [
  { value: 'all', label: 'All' },
  { value: 'tasks', label: 'Tasks' },
  { value: 'threads', label: 'Threads' },
  { value: 'mail', label: 'Mail' },
];

const MAIL_STATUS: Record<string, string> = {
  refused: 'Gmail refused to share your mail: reconnect Google in Settings.',
  unavailable: "Gmail didn't answer: your mail will show when it does.",
};

/** A key press meant for the page, not for a box being typed in. */
const typing = (e: KeyboardEvent) => {
  const el = e.target as HTMLElement | null;
  return !!el && (el.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName));
};

/* The Inbox as a mode (tico-chat-first-t1.html, pass four): on a computer it stands in Tico's place on the desk, on a
   phone it is the page under the bar. Lane pills (All, Tasks, Threads, Mail), Hidden and Snoozed beside them, the rules
   and a refresh in the head; one card at a time, its answers as chips on it, the triage under it, and the box under the
   deck ("Reply to <asker>", ReplyBar). J and K flip the cards, 1 to 3 press a card's answers, all with no motion; a
   card changed by a click fades in (160ms). Who asks on the card shown lights in the desk's Team column (asker.ts).
   Deck is the default; List (one row a card, a row opens the deck on it) stays one click away in the head. */
export function InboxPage() {
  const [mode, setMode] = usePref<Mode>('inbox.mode.v1', 'deck');
  const [lane, setLane] = useState<Lane>('all');
  const [section, setSection] = useState<Extract<Section, 'main' | 'snoozed'>>('main');
  const [rulesOpen, setRulesOpen] = useState(false);
  const [hiddenOpen, setHiddenOpen] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const client = useQueryClient();
  const read = useInfiniteQuery(inboxQuery(lane, section));
  // the pills' badges are every lane's, whatever lane is read (the same read while it is All)
  const all = useInfiniteQuery(inboxQuery('all', section)).data?.pages[0]?.counts;
  const pages = read.data?.pages;
  const first = pages?.[0];
  // A page read after Decide's answers moved the order is the list's first page again (`reset`): the pages before it
  // leave, and the list goes on from it.
  const again = pages ? pages.findIndex((p, n) => n > 0 && p.reset) : -1;
  useEffect(() => {
    const restart = pages?.[again];
    if (again > 0 && restart) client.setQueryData(inboxKeys.list(lane, section), { pages: [restart], pageParams: [null] });
  }, [again, pages, client, lane, section]);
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
  const restart = () => {
    setAt(null);
    setLast(0);
  };
  const show = (s: Extract<Section, 'main' | 'snoozed'>) => {
    setSection(s);
    restart();
  };
  const pickLane = (l: Lane) => {
    setLane(l);
    restart();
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

  // Who asks on the card shown lights in the desk's Team column: the ❓'s agent, else the thread's last sender. Mail
  // lights no one. Leaving the Inbox puts it out.
  const ask = useAsk(current);
  const asker = mode !== 'deck' || !current || current.lane === 'mail' ? null : (ask?.question.by ?? current.sender ?? null);
  useEffect(() => setInboxAsker(asker), [asker]);
  useEffect(() => () => setInboxAsker(null), []);

  // A card changed by a pointer fades in; one changed by the keys snaps (a key pressed many times a day has no motion).
  const by = useRef<'keys' | 'pointer'>('keys');
  const deck = useRef<HTMLDivElement>(null);
  const shown = current?.item_ref;
  const was = useRef(shown);
  useLayoutEffect(() => {
    if (was.current === shown) return;
    const prev = was.current;
    was.current = shown;
    const card = deck.current?.querySelector<HTMLElement>('.ibx-card');
    if (!prev || !card || by.current !== 'pointer' || motionLevel() === 'off' || typeof card.animate !== 'function') return;
    card.animate([{ opacity: 0.35 }, { opacity: 1 }], { duration: 160, easing: 'cubic-bezier(.23,1,.32,1)' });
  }, [shown]);

  // the key handler reads the newest card and handlers, kept after each draw
  const keys = useRef({ current, step, triage, mode });
  useEffect(() => {
    keys.current = { current, step, triage, mode };
  });
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (typing(e) || e.metaKey || e.ctrlKey || e.altKey) return;
      if (document.querySelector('[role="dialog"]:not(.ly), [role="alertdialog"]')) return;
      // the Inbox under a card or a sheet (a phone's, its page inert) is out of reach of the keys too
      if (!deck.current || deck.current.closest('[inert]')) return;
      const { current: item, step: go, triage: t, mode: m } = keys.current;
      const k = e.key;
      by.current = 'keys';
      if (k === 'j') go(1);
      else if (k === 'k') go(-1);
      else if (k === 'h') setHiddenOpen(true);
      else if (!item || m !== 'deck') return;
      else if (/^[1-3]$/.test(k)) {
        // a key held down presses the answer once
        if (e.repeat) return;
        // the card's answers, in the order they are drawn
        const chip = deck.current?.querySelectorAll<HTMLButtonElement>('.ibx-card .askcard-choice')[Number(k) - 1];
        if (!chip || chip.disabled) return;
        chip.click();
      } else if ((k === 'e' || k === 'E') && item.lane !== 'tasks') markRead(t, item, k === 'E' && item.lane === 'mail');
      else if (k === 's' && (item.lane !== 'tasks' || item.snoozable)) void snooze(t, item, snoozeTimes()[1]!.until);
      else if (k === 'r') document.querySelector<HTMLElement>('.ibx-foot textarea')?.focus();
      else return;
      e.preventDefault();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, []);

  const counts = first?.counts;
  const capped = !!counts?.capped;
  // the counts read from every lane (the other pills, Hidden) are capped as that read says
  const allCapped = !!all?.capped;
  const left = leftCount(counts?.main ?? 0, loaded, pending, section);
  const laneCount = (l: Lane) => (section !== 'main' ? undefined : l === lane ? left : l === 'all' ? all?.main : all?.lanes[l]);
  const status = first ? MAIL_STATUS[first.mail_status] : undefined;
  return (
    <main className="pane page ibx" aria-labelledby="ibx-h" onPointerDownCapture={() => (by.current = 'pointer')}>
      <header className="ibx-top">
        <h1 id="ibx-h">Inbox</h1>
        <span className="grow" />
        <Segmented label="Show as" options={MODES} value={mode} onValueChange={setMode} />
        <IconButton
          icon="refresh"
          label="Refresh"
          quiet
          busy={refreshing}
          onClick={() => {
            setRefreshing(true);
            void refreshInbox(lane, section).finally(() => setRefreshing(false));
          }}
        />
        <IconButton icon="rules" label="Inbox rules" quiet onClick={() => setRulesOpen(true)} />
      </header>
      <nav className="page-tabs pk-tabs ibx-lanes" aria-label="Lanes">
        <div className="docs">
          {LANES.map((l) => {
            const n = laneCount(l.value);
            return (
              <button key={l.value} type="button" className={lane === l.value ? 'doc-tab is-on' : 'doc-tab'} aria-pressed={lane === l.value} onClick={() => pickLane(l.value)}>
                <span data-t={l.label}>{l.label}</span>
                {n ? <Count n={n} label={countText(n, l.value === lane ? capped : allCapped)} /> : null}
              </button>
            );
          })}
        </div>
        <span className="grow" />
        <Button variant="quiet" onClick={() => setHiddenOpen(true)}>
          {all?.hidden ? `Hidden ${countText(all.hidden, allCapped)}` : 'Hidden'}
        </Button>
        <Button variant="quiet" aria-pressed={section === 'snoozed'} className={section === 'snoozed' ? 'is-on' : undefined} onClick={() => show(section === 'snoozed' ? 'main' : 'snoozed')}>
          Snoozed
        </Button>
      </nav>
      {first?.scoring && (
        <p className="ibx-status" role="status">
          Sorting by your rules
        </p>
      )}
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
      <div className="ibx-main" ref={deck}>
        {/* the cards as last read, while they are there: the deck and the box under it show the same card, though a read
            again failed */}
        {!pages && read.isPending ? (
          <SkeletonRows label="Loading your Inbox" />
        ) : !pages ? (
          <p className="ibx-status" role="alert">
            Your Inbox didn't load. <Button variant="quiet" onClick={() => void read.refetch()}>Try again</Button>
          </p>
        ) : mode === 'deck' ? (
          <InboxDeck items={items} current={current} triage={triage} onStep={step} total={section === 'main' ? left : undefined} />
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
      </div>
      {mode === 'deck' && <ReplyBar item={pages ? current : undefined} />}
      <RulesSheet open={rulesOpen} onOpenChange={setRulesOpen} rules={first?.rules ?? ''} previous={first?.previous_rules ?? null} canRevert={!!first?.can_revert} />
      <HiddenDrawer open={hiddenOpen} onOpenChange={setHiddenOpen} />
    </main>
  );
}
