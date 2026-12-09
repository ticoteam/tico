import { useInfiniteQuery, useQuery, useQueryClient } from '@tanstack/react-query';
import { Suspense, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { queryClient, threadLost } from '@/data';
import { MenuThreads } from '@/features/threads/exports';
import { asksOf, catchUpQuery, letterQuery } from '@/features/threads/routing';
import { Button } from '@/kit/Button';
import { IconButton } from '@/kit/IconButton';
import { Menu as Drop, MenuItem } from '@/kit/Menu';
import { useCards } from '@/kit/Popover';
import { SkeletonRows } from '@/kit/Skeleton';
import { toast } from '@/kit/Toast';
import { hasOpenModal, OPEN_DIALOG_SELECTOR } from '@/lib/keyboard';
import { motionLevel } from '@/motion';
import { FrameButtons } from '@/pagekinds';
import { useCommits } from './commits';
import { HiddenDrawer } from './HiddenDrawer';
import { InboxDeck } from './InboxDeck';
import { countText, inboxKeys, inboxQuery, refreshInbox, type InboxItem, type Lane, type Section } from './queries';
import { ReplyBar } from './ReplyBar';
import { RulesSheet } from './RulesSheet';
import { Sources, useSourcesOff } from './Sources';
import { answeredHere, inlineOf, leftCount, markRead, pendingKey, readAfterReply, snooze, snoozeTimes, visible, type Pending, type ReadMark, type Triage } from './triage';
import './inbox.css';

/** How many mail cards past the open one have their letters read ahead. */
const MAIL_AHEAD = 2;
/** The next page is read once the card shown is this close to the last one loaded. */
const READ_AHEAD = 5;

/** What a lane an address names narrows the feed to, said under the head. */
const LANE_VIEW: Record<Exclude<Lane, 'all'>, string> = { tasks: 'Tasks only', threads: 'Threads only', mail: 'Mail only' };

const MAIL_STATUS: Record<string, string> = {
  refused: 'Gmail refused to share your mail: reconnect Google in Settings.',
  unavailable: "Gmail didn't answer: your mail will show when it does.",
};

/** A key press meant for the page, not for a box being typed in. */
const typing = (e: KeyboardEvent) => {
  const el = e.target as HTMLElement | null;
  return !!el && (el.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName));
};

/* The Inbox: one feed of what waits on the person, one card at a time on one flat sheet, each answered, replied to or
   put aside in the sheet's one row of actions (or by swiping on touch) and the next one shown. The head holds the
   rules icon beside the title, where the person is ("‹ 1 of N ›"), the Sources (what feeds it, each turned on or off
   here), and a ⋯ of Snoozed, Hidden and All threads (every thread, newest first, where the old Threads list was); a
   narrowed or filtered view says so under the head with the way back. The box under the row replies on any card
   ("Reply to <asker>", ReplyBar), on a phone in the bar at the foot. The next page is read as the cards near the end.
   J and K flip the cards, 1 to 3 press a card's answers, all with no motion; a card changed by a click fades in
   (160ms). */
export interface InboxProps {
  /** the lane an address narrows it to (`?lane=`: an old Threads link opens All threads) */
  lane?: Lane;
  /** the section it opens on (`?section=snoozed`: an old Snoozed link) */
  section?: Extract<Section, 'main' | 'snoozed'>;
}

export function InboxPage({ lane: openLane = 'all', section: openSection = 'main' }: InboxProps = {}) {
  const [lane, setLane] = useState<Lane>(openLane === 'threads' ? 'all' : openLane);
  const [section, setSection] = useState<Extract<Section, 'main' | 'snoozed'>>(openSection);
  const [everyThread, setEveryThread] = useState(openLane === 'threads');
  // a new address (a link followed while the Inbox is open) opens its view again
  const [opened, setOpened] = useState(`${openLane}:${openSection}`);
  if (opened !== `${openLane}:${openSection}`) {
    setOpened(`${openLane}:${openSection}`);
    setLane(openLane === 'threads' ? 'all' : openLane);
    setSection(openSection);
    setEveryThread(openLane === 'threads');
  }
  const [rulesOpen, setRulesOpen] = useState(false);
  const [hiddenOpen, setHiddenOpen] = useState(false);
  // every thread's row carries its Dot when it asks the person, as the menu's did
  const { data: catchUp } = useQuery({ ...catchUpQuery, enabled: everyThread });
  const [reprioritizing, setReprioritizing] = useState(false);
  const [reorgPrompt, setReorgPrompt] = useState<'saved' | 'reverted' | null>(null);
  const client = useQueryClient();
  const read = useInfiniteQuery({ ...inboxQuery(lane, section), enabled: !everyThread });
  const pages = read.data?.pages;
  const first = pages?.[0];
  // Every page carries the person's rules: the page whose read started last has the newest (a next page can land after a
  // reread of the first one failed).
  const rulesRead = pages?.reduce((a, p) => ((p.read_seq ?? 0) > (a.read_seq ?? 0) ? p : a));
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
  // a source turned off leaves its cards out of the feed here, unless the address narrowed it to one
  const [off, setSource, allOn] = useSourcesOff();
  const filtered = lane === 'all' && !everyThread && off.size > 0;
  const listed = useMemo(() => visible(loaded, pending, section).filter((i) => !filtered || !off.has(i.lane)), [loaded, pending, section, filtered, off]);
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
  const allSources = () => {
    allOn();
    restart();
  };
  // the whole feed again, from a narrowed view
  const everything = () => {
    setLane('all');
    setSection('main');
    setEveryThread(false);
    restart();
  };
  const showSnoozed = (on: boolean) => {
    setSection(on ? 'snoozed' : 'main');
    setEveryThread(false);
    restart();
  };
  const commits = useCommits();
  // A triage settles after its click (an answer, a reply, an Undo): it reads the deck as it is then, never as it was
  // drawn when the click came.
  const live = useRef({ items, current, section });
  useEffect(() => {
    live.current = { items, current, section };
  });
  // each held card's place, by its version: the card that took it, so an Undo opens it again only while the person
  // is still there
  const tookPlace = useRef(new Map<string, string | null>());
  const triage: Triage = {
    commits,
    hold: (item, kind) => {
      const { items: now, current: on, section: view } = live.current;
      const key = pendingKey(item);
      setPending((m) => new Map(m).set(key, kind));
      // the next card shows in its place, unless the person already moved on from it (a reply that lands late)
      if (!on || pendingKey(on) !== key || (view === 'snoozed' && kind === 'snooze')) return;
      const next = now[now.indexOf(on) + 1]?.item_ref ?? null;
      tookPlace.current.set(key, next);
      setAt(next);
    },
    release: (item, focus = false) => {
      const key = pendingKey(item);
      setPending((m) => {
        if (!m.has(key)) return m;
        const n = new Map(m);
        n.delete(key);
        return n;
      });
      const took = tookPlace.current.get(key);
      tookPlace.current.delete(key);
      if (!focus || took === undefined) return;
      const on = live.current.current?.item_ref ?? null;
      if (took === null || on === took) setAt(item.item_ref);
    },
  };
  const step = (by: 1 | -1) => {
    if (!current) return;
    const next = items[items.indexOf(current) + by];
    if (next) setAt(next.item_ref);
  };
  /* A reply sent from the box: a thread is read up to it (the reply among what is read), with no Done, so the reply
     that moved the item on is no conflict; a letter is marked read; an ask answered by it (changes asked in the
     person's words) leaves as any answer does; a comment on a task leaves the task waiting, so the next card shows. */
  const replied = (item: InboxItem, sent?: ReadMark) => {
    const { triage: t, step: go, current: on } = keys.current;
    if (item.lane === 'threads') void readAfterReply(t, item, sent);
    else if (item.lane === 'mail') markRead(t, item, false);
    else if (inlineOf(item) === 'ask') void answeredHere(t, item, true);
    else if (on?.item_ref === item.item_ref) go(1);
  };

  // The next page, read as the cards near the end of what is loaded: the deck goes on without a More.
  // (filtered: every card loaded may be left out, so the next page is read until one shows)
  const near = current ? items.length - items.indexOf(current) <= READ_AHEAD : filtered && !!pages;
  // A page that failed is not asked for again by itself (the person's Retry does), nor while the list is read again.
  const { hasNextPage, isFetchingNextPage, fetchNextPage, isFetchNextPageError, isRefetching } = read;
  useEffect(() => {
    if (near && hasNextPage && !isFetchingNextPage && !isFetchNextPageError && !isRefetching && !everyThread) void fetchNextPage();
  }, [near, hasNextPage, isFetchingNextPage, isFetchNextPageError, isRefetching, fetchNextPage, everyThread]);

  // The next mail cards' letters, read while the person is on this one.
  const ahead = !everyThread && current ? items.slice(items.indexOf(current) + 1).filter((i) => i.lane === 'mail').slice(0, MAIL_AHEAD) : [];
  const aheadKey = ahead.map((i) => i.item_ref).join(',');
  useEffect(() => {
    if (everyThread) return;
    for (const i of ahead) if (i.mailbox && i.mail_thread_id) void queryClient.prefetchQuery(letterQuery(i.mailbox, i.mail_thread_id));
    // eslint-disable-next-line react-hooks/exhaustive-deps -- the refs say which cards; the array is new each draw
  }, [aheadKey, everyThread]);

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
  const keys = useRef({ current, step, triage, everyThread });
  useEffect(() => {
    keys.current = { current, step, triage, everyThread };
  });
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      // All threads is a list, not the deck: the deck's keys are off while it shows
      if (typing(e) || e.metaKey || e.ctrlKey || e.altKey || keys.current.everyThread) return;
      if (hasOpenModal(null, OPEN_DIALOG_SELECTOR)) return;
      // the Inbox under a card or a sheet (a phone's, its page inert) is out of reach of the keys too
      if (!deck.current || deck.current.closest('[inert]')) return;
      const { current: item, step: go, triage: t } = keys.current;
      const k = e.key;
      by.current = 'keys';
      if (k === 'j') go(1);
      else if (k === 'k') go(-1);
      else if (k === 'h') setHiddenOpen(true);
      else if (!item) return;
      else if (/^[1-3]$/.test(k)) {
        // a key held down presses the answer once
        if (e.repeat) return;
        // the card's answers, in left-to-right order in the footer slot
        const chip = deck.current?.querySelectorAll<HTMLButtonElement>('.ibx-slot .an-row.is-slotted button')[Number(k) - 1];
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

  const reorgSeq = useRef(0);
  const reprioritize = () => {
    const prev = reorgPrompt;
    const seq = ++reorgSeq.current;
    setReorgPrompt(null);
    setReprioritizing(true);
    void refreshInbox(lane, section, client)
      .then(() => {
        if (reorgSeq.current !== seq) return;
        restart();
      })
      .catch(() => {
        if (reorgSeq.current !== seq) return;
        if (prev) setReorgPrompt(prev);
        toast({ text: "Couldn't re-prioritize your Inbox", kind: 'failed' });
      })
      .finally(() => {
        if (reorgSeq.current === seq) setReprioritizing(false);
      });
  };
  const onRulesSaved = (kind: 'saved' | 'reverted') => {
    setReorgPrompt(kind);
  };
  const counts = first?.counts;
  const lanes = counts?.lanes;
  const offCount = filtered ? [...off].reduce((n, s) => n + (lanes?.[s] ?? 0), 0) : 0;
  const left = leftCount(counts?.main ?? 0, loaded, pending, section) - offCount;
  const of = Math.max(section === 'main' ? left : 0, items.length);
  // on a computer the box replies under the sheet's row; on a phone it is the bar's box at the foot
  const cards = useCards();
  const reply = !everyThread && <ReplyBar item={pages ? current : undefined} onSent={replied} />;
  const status = first ? MAIL_STATUS[first.mail_status] : undefined;
  const view = everyThread ? 'All threads' : section === 'snoozed' ? 'Snoozed' : lane !== 'all' ? LANE_VIEW[lane] : null;
  return (
    <main className="pane page ibx" aria-labelledby="ibx-h" onPointerDownCapture={() => (by.current = 'pointer')}>
      <header className="ibx-top">
        <h1 id="ibx-h">Inbox</h1>
        <IconButton icon="rules" label="Inbox rules" quiet onClick={() => setRulesOpen(true)} />
        {current && !everyThread && (
          <span className="ibx-pager">
            <IconButton icon="chevron" label="Back" size="sm" quiet className="ibx-back" disabled={index <= 0} onClick={() => step(-1)} />
            <span aria-live="polite">
              {index + 1} of {of}
            </span>
            <IconButton icon="chevron" label="Next" size="sm" quiet disabled={index >= items.length - 1} onClick={() => step(1)} />
          </span>
        )}
        <span className="grow" />
        {!everyThread && lane === 'all' && <Sources counts={lanes} off={off} onChange={(s, on) => {
              setSource(s, on);
              restart();
            }} />}
        <Drop trigger={<IconButton icon="more" label="More" quiet />} side="bottom" align="end">
          <MenuItem label="Snoozed" icon="clock" on={section === 'snoozed'} onSelect={() => showSnoozed(section !== 'snoozed')} />
          <MenuItem label="Hidden" icon="filter" meta={counts?.hidden ? countText(counts.hidden, !!counts.capped) : undefined} onSelect={() => setHiddenOpen(true)} />
          <MenuItem
            label="All threads"
            icon="threads"
            on={everyThread}
            onSelect={() => {
              setEveryThread(!everyThread);
              restart();
            }}
          />
        </Drop>
        <FrameButtons />
      </header>
      {view && (
        <p className="ibx-view" role="status">
          {view}
          <Button variant="quiet" onClick={everything}>
            Show all
          </Button>
        </p>
      )}
      {!view && filtered && (
        <p className="ibx-view" role="status">
          Filtered by Sources
          <Button variant="quiet" onClick={allSources}>
            Show all
          </Button>
        </p>
      )}
      {reorgPrompt && !everyThread && (
        <div className="ibx-reorg" role="status">
          <span>{reorgPrompt === 'reverted' ? 'Rules reverted.' : 'Rules saved.'} Re-prioritize?</span>
          <span className="ibx-reorg-acts">
            <Button busy={reprioritizing} onClick={reprioritize}>
              Re-prioritize
            </Button>
            <IconButton icon="close" label="Not now" size="sm" quiet onClick={() => setReorgPrompt(null)} />
          </span>
        </div>
      )}
      {(first?.scoring || reprioritizing) && (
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
      <div className="ibx-main" ref={deck}>
        {/* the cards as last read, while they are there: the deck and the box under it show the same card, though a read
            again failed */}
        {everyThread ? (
          <Suspense fallback={<SkeletonRows label="Loading your threads" />}>
            <MenuThreads asks={asksOf(catchUp).threads} />
          </Suspense>
        ) : !pages && read.isPending ? (
          <SkeletonRows label="Loading your Inbox" />
        ) : !pages ? (
          <p className="ibx-status" role="alert">
            Your Inbox didn't load. <Button variant="quiet" onClick={() => void read.refetch()}>Try again</Button>
          </p>
        ) : (
          <>
            <InboxDeck items={items} current={current} triage={triage} onStep={step} section={section} reply={cards ? undefined : reply} />
            {isFetchNextPageError && (
              <p className="ibx-status ibx-more" role="status">
                Couldn't load more ·{' '}
                <Button variant="quiet" onClick={() => void fetchNextPage()}>
                  Retry
                </Button>
              </p>
            )}
          </>
        )}
      </div>
      {cards && reply}
      <RulesSheet
        open={rulesOpen}
        onOpenChange={setRulesOpen}
        rules={rulesRead?.rules ?? ''}
        previous={rulesRead?.previous_rules ?? null}
        canRevert={!!rulesRead?.can_revert}
        readSeq={rulesRead?.read_seq ?? 0}
        onSaved={everyThread ? undefined : onRulesSaved}
      />
      <HiddenDrawer open={hiddenOpen} onOpenChange={setHiddenOpen} />
    </main>
  );
}
