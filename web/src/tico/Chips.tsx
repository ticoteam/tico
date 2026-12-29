import { useInfiniteQuery, useQuery } from '@tanstack/react-query';
import { useLocation, useRouterState } from '@tanstack/react-router';
import { useState, useSyncExternalStore } from 'react';
import { run } from '@/actions';
import { liveQuery, timelineQuery } from '@/conversation';
import { inboxCountQuery } from '@/features/inbox/routing';
import { Icon, type IconName } from '@/kit/Icon';
import { askReplay, hereKey, nowShown, subscribe } from './intros';
import './chips.css';

/* What to ask Tico, over its box (plan/threads-team.html "Catch up", widened): at most a few plain asks that follow
   the open page. A press sends the words through tico.ask, which carries the page as `refs.page`. The row hides while
   the person types (CSS: the box is `is-typing`), fades while the chat is scrolled up (the foot's `data-up`), and
   is gone while Tico answers. A chip pressed on a page goes until that page
   is left; Catch up goes until something else comes in. On a page with a first-visit intro, "Show me how this works"
   plays it again here, with nothing sent. */
export interface Chip {
  text: string;
  icon: IconName;
}

const CATCH_UP: Chip = { text: 'Catch up', icon: 'archive' };
const NEEDS: Chip = { text: 'What needs me?', icon: 'inbox' };
const THREAD: Chip = { text: 'Summarize thread', icon: 'list' };
const CHANGED: Chip = { text: 'What changed?', icon: 'clock' };
/** A page with a first-visit intro (intros.ts) plays it again: here, with nothing sent. */
const SHOW_ME: Chip = { text: 'Show me how this works', icon: 'help' };

/** Threads' own tabs, which share `/threads/<x>` with a thread. */
const THREAD_TABS = new Set(['mail', 'messaging', 'catch-up']);
/** The Company pages that change over time: the Company page's and Finance's numbers. */
const NUMBERS = new Set([undefined, 'finance']);

/** The asks for a page: a thread's, the Company numbers', or the default (Catch up only while something is new). */
export function chipsFor(pathname: string, news: boolean): Chip[] {
  const [root, a] = pathname.replace(/^\/next(?=\/|$)/, '').split('/').filter(Boolean);
  if (root === 'threads' && a && !THREAD_TABS.has(a)) return [THREAD];
  if (root === 'company' && NUMBERS.has(a)) return [CHANGED];
  return news ? [CATCH_UP, NEEDS] : [NEEDS];
}

/** Tico is answering in its chat: a run still going, or the person's message still on its way. With no room yet, no.
    The timeline is the chat's to read: this reads what is held (the page intro asks on every page, Tico's chat parked
    or not), never the timeline itself. */
export function useAnswering(room: string | null | undefined): boolean {
  const { data: live = [] } = useQuery(liveQuery(room ?? ''));
  const { data: sending = false } = useInfiniteQuery({
    ...timelineQuery(room ?? ''),
    enabled: false,
    select: (d) => d.pages.some((p) => p.messages?.some((m) => m.pending === 'sending')),
  });
  return !!room && (sending || live.some((r) => !r.ended));
}

export function TicoChips({ room }: { room: string }) {
  const path = useLocation({ select: (l) => l.pathname });
  // What is new is the Inbox's main list (GET /api/v2/inbox/count): it waits for the first page to open, as the
  // menu's counts do.
  const opened = useRouterState({ select: (s) => s.resolvedLocation !== undefined });
  const { data: news = 0, isPending } = useQuery({ ...inboxCountQuery, enabled: opened, select: (d) => d.main });
  const answering = useAnswering(room);
  // Catch up remembers what it caught up on; the page's own asks are remembered for that page only.
  const [caught, setCaught] = useState(0);
  const [asked, setAsked] = useState<{ path: string; texts: string[] }>({ path, texts: [] });
  const done = asked.path === path ? asked.texts : [];
  const intro = useSyncExternalStore(subscribe, hereKey, hereKey);
  const playing = useSyncExternalStore(subscribe, nowShown, nowShown)?.key;
  const own = intro && intro !== playing ? [SHOW_ME] : [];
  const chips = [...chipsFor(path, news > 0 && news !== caught), ...own].filter((c) => !done.includes(c.text));
  // Catch up goes first: the row shows once it is known whether it is there
  const waits = isPending && chips.includes(NEEDS);
  if (answering || !chips.length) return null;
  return (
    <div className={waits ? 'qchips is-waiting' : 'qchips'}>
      {chips.map((c) => (
        <button
          key={c.text}
          type="button"
          className="qchip"
          onClick={() => {
            if (c === SHOW_ME) return void askReplay();
            if (c === CATCH_UP) setCaught(news);
            else setAsked({ path, texts: [...done, c.text] });
            void run('tico.ask', { text: c.text }, { via: 'click' });
          }}
        >
          <Icon name={c.icon} />
          {c.text}
        </button>
      ))}
    </div>
  );
}
