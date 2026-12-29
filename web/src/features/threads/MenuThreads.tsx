import { useInfiniteQuery, useQuery } from '@tanstack/react-query';
import { Link } from '@tanstack/react-router';
import { useMemo, useRef, useState, useSyncExternalStore, type ReactNode } from 'react';
import { queryClient } from '@/data';
import { Ago } from '@/kit/Ago';
import { Avatar } from '@/kit/Avatar';
import { FlowMark } from '@/kit/FlowMark';
import { Icon, type IconName } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import { SkeletonRows, useHeld } from '@/kit/Skeleton';
import { faultHides, ReadFault } from '@/pagekinds';
import { contactsOf, conversationsOf, isDm, isTaskThread, letterAt, letterRows, letterUnread, othersOf, rowsOf, senderName, teamOf, unreadOf, type Letter, type LetterRow, type Text, type Thread } from './model';
import { Face, press, useMe, useTitle } from './people';
import { archivedQuery, mailboxesQuery, mailFindQuery, textListQuery, threadListQuery } from './queries';

const ACTIVE = { className: 'is-active', 'aria-current': 'page' as const };
/* the faces beside a folded Archived */
const FACES = 3;

export interface MenuThreadsProps {
  /** The threads that ask you something: the Dot on their rows. */
  asks: ReadonlySet<string>;
}

type Item =
  | { kind: 'thread'; key: string; at: number; t: Thread }
  | { kind: 'mail'; key: string; at: number; r: LetterRow; box: string; organize: boolean }
  | { kind: 'text'; key: string; at: number; t: Text };

const when = (s: string | null | undefined) => (s ? Date.parse(s) : 0);

/**
 * The menu's Threads tab (plan/threads-team.html, pass 7): every conversation but your 1:1 DMs, newest first. Team
 * threads, group DMs, and what came from outside (mail and texts), each a row: its face, its title, one quiet mark
 * for where it came from, and its age, or the Dot when it asks you. Bold is new. Archive is the one verb, where it is
 * the viewer's own (mail): on hover, or a swipe on a phone. Archived threads fold at the foot.
 */
export function MenuThreads({ asks }: MenuThreadsProps) {
  const me = useMe();
  const list = useInfiniteQuery(threadListQuery);
  const mailboxes = useQuery(mailboxesQuery);
  const boxes = ((faultHides(mailboxes) ? undefined : mailboxes.data) ?? []).filter((b) => b.connection !== 'none');
  const inboxes = useInboxes(boxes.map((b) => b.address));
  const texts = useInfiniteQuery(textListQuery);
  const [swiped, setSwiped] = useState<string | null>(null);
  const [archOpen, setArchOpen] = useState(false);
  // Archived is read once it is wanted: pointed at or focused (so it is often there by the click), or opened
  const [archWanted, setArchWanted] = useState(false);
  const archived = useInfiniteQuery({ ...archivedQuery, enabled: archWanted || archOpen });
  const wantArchived = () => setArchWanted(true);

  const hideThreads = faultHides(list);
  const hideArchived = faultHides(archived);
  const items: Item[] = [
    ...conversationsOf(rowsOf(hideThreads ? undefined : list.data), me).map((t): Item => ({ kind: 'thread', key: `thread:${t.id}`, at: when(t.last_message_at), t })),
    ...boxes.flatMap((b, i) =>
      letterRows(inboxes[i] ?? []).map(
        (r): Item => ({ kind: 'mail', key: `mail:${r.letter.thread_id}`, at: letterAt(r.letter)?.getTime() ?? 0, r, box: b.address, organize: b.may?.organize !== false }),
      ),
    ),
    ...contactsOf((faultHides(texts) ? undefined : texts.data)?.pages.flatMap((p) => p.messages ?? []) ?? []).map((t): Item => ({ kind: 'text', key: `text:${t.from ?? t.message_id}`, at: when(t.received_at), t })),
  ].sort((a, b) => b.at - a.at);
  const gone = ((hideArchived ? undefined : archived.data)?.pages.flatMap((p) => p.threads ?? []) ?? []).filter((t) => !isTaskThread(t) && !t.assistant);
  // Archived takes its place once the rows over it are in: drawn sooner, each list that arrives would push it down.
  // A read that failed once has had its turn: Archived stays while it is tried again.
  const reading = [list, mailboxes, texts].some((r) => r.isLoading && !r.isFetched) || inboxes.some((x) => !x);
  // Threads, mail and texts are one list by age: drawn as each arrives, the rows would slip in between one another.
  const held = useHeld(reading) && !hideThreads;
  const swipe = (key: string) => (on: boolean) => setSwiped(on ? key : null);

  return (
    <>
      {boxes.map((b) => (
        <InboxRead key={b.address} box={b.address} />
      ))}
      <div className="ca-list">
        {held || (reading && !items.length && !hideThreads) ? <SkeletonRows rows={3} label="Loading threads" /> : null}
        {hideThreads ? (
          <div className="tree-row ca-more">
            <ReadFault what="Threads" reads={[list]} inline />
          </div>
        ) : null}
        {(held ? [] : items).map((it) =>
          it.kind === 'thread' ? (
            <ThreadLine key={it.key} t={it.t} ask={asks.has(it.t.id) || !!it.t.mentioned} />
          ) : it.kind === 'mail' ? (
            <MailLine key={it.key} r={it.r} box={it.box} organize={it.organize} swiped={swiped === it.key} onSwipe={swipe(it.key)} />
          ) : (
            <TextLine key={it.key} t={it.t} />
          ),
        )}
        {!reading && !items.length && !hideThreads && !list.hasNextPage ? (
          <div className="tree-row ca-more">
            <span className="tree-ic" />
            <span className="tree-name">No threads yet</span>
          </div>
        ) : null}
        {list.hasNextPage && !hideThreads && !held ? (
          <button type="button" className="tree-row ca-more" disabled={list.isFetchingNextPage} onClick={() => void list.fetchNextPage()}>
            <span className="tree-ic" />
            <span className="tree-name">{list.isFetchNextPageError ? 'Try again' : 'Older'}</span>
          </button>
        ) : null}
        {/* one button, open or folded, so a press leaves it (and the focus) where it is. Drawn before Archived is read, so
            nothing reads it until it is wanted; its faces once it has been */}
        {reading && !archOpen ? null : (
          <button type="button" className="grp ca-arch" aria-expanded={archOpen} onPointerEnter={wantArchived} onFocus={wantArchived} onClick={() => setArchOpen(!archOpen)}>
            <span className="tree-name">Archived</span>
            {archOpen ? null : (
              <span className="faces">
                {gone.slice(0, FACES).map((t) => (
                  <ThreadFace key={t.id} t={t} size={16} />
                ))}
              </span>
            )}
            <Icon name={archOpen ? 'chevdown' : 'chevron'} />
          </button>
        )}
        {archOpen ? (
          <>
            {archived.isPending ? <SkeletonRows rows={2} label="Loading archived threads" /> : null}
            {hideArchived ? (
              <div className="tree-row ca-more">
                <ReadFault what="Archived threads" reads={[archived]} inline />
              </div>
            ) : null}
            {archived.isSuccess && !gone.length ? (
              <div className="tree-row ca-more">
                <span className="tree-ic" />
                <span className="tree-name">No archived threads</span>
              </div>
            ) : null}
            {gone.map((t) => (
              <ThreadLine key={t.id} t={t} ask={false} gone />
            ))}
          </>
        ) : null}
      </div>
    </>
  );
}

/** Reads a mailbox's inbox as the Mail page does (mailFindQuery, the same query): the menu shows its first page, so
    the menu and Mail never read it twice. Draws nothing: useInboxes reads what it holds. */
function InboxRead({ box }: { box: string }) {
  useInfiniteQuery(mailFindQuery(box));
  return null;
}

type InboxPage = { messages: Letter[] } | undefined;

/* a mailbox that did not answer: nothing to show, and nothing more to wait for */
const NO_INBOX: InboxPage = { messages: [] };

/** The held first inbox page of each mailbox named (one per line), as a store: the same array until one changes. One
    still being read is undefined. */
function inboxStore(named: string) {
  const boxes = named ? named.split('\n') : [];
  let held: { pages: InboxPage[]; inboxes: (Letter[] | undefined)[] } | undefined;
  return {
    subscribe: (on: () => void) =>
      queryClient.getQueryCache().subscribe((e) => {
        if (e.query.queryKey[0] === 'mail' && e.query.queryKey[1] === 'list') on();
      }),
    read: () => {
      const pages = boxes.map((box) => {
        const state = queryClient.getQueryState<{ pages: InboxPage[] }>(mailFindQuery(box).queryKey);
        if (!state) return undefined;
        const page = faultHides({ isError: state.status === 'error', error: state.error, data: state.data }) ? undefined : state.data?.pages[0];
        return page ?? (state.errorUpdateCount > 0 || state.fetchStatus === 'paused' ? NO_INBOX : undefined);
      });
      const last = held;
      if (last && pages.every((p, i) => p === last.pages[i])) return last.inboxes;
      held = { pages, inboxes: pages.map((p) => p?.messages) };
      return held.inboxes;
    },
  };
}

/** Each mailbox's inbox, its first page as held (InboxRead reads them). */
function useInboxes(boxes: readonly string[]): (Letter[] | undefined)[] {
  const named = boxes.join('\n');
  const store = useMemo(() => inboxStore(named), [named]);
  return useSyncExternalStore(store.subscribe, store.read);
}

/** A thread's face: who it is with (the other person in a DM, the first others in a group DM), a team's mark, or the
    thread's mark. */
function ThreadFace({ t, size = 22 }: { t: Thread; size?: 16 | 22 }) {
  const me = useMe();
  if (teamOf(t))
    return (
      <span className="tree-ic">
        <Icon name="people" />
      </span>
    );
  const who = isDm(t) ? othersOf(t, me)[0] : undefined;
  if (who) return <Face actor={who} size={size} />;
  return (
    <span className="tree-ic">
      <Icon name="threads" />
    </span>
  );
}

/* No Archive on a Tico thread yet: the server's archive (PATCH archived) archives the thread for everyone in it.
   Server need: a per-person archive for threads, a member-level archived flag that clears when someone writes. Until
   then only mail, whose archive is the viewer's own mailbox's, has the verb. */
function ThreadLine({ t, ask, gone }: { t: Thread; ask: boolean; gone?: boolean }) {
  const title = useTitle(t);
  const isNew = !gone && (unreadOf(t) > 0 || !!t.me?.activity);
  const at = gone ? t.archived_at : t.last_message_at;
  return (
    <Line>
      <Link
        className={isNew ? 'tree-row is-new' : 'tree-row'}
        to="/threads/$thread"
        params={{ thread: t.id }}
        activeProps={ACTIVE}
        title={title}
        data-target={`thread:${t.id}`}
      >
        <ThreadFace t={t} />
        {/* the thread's mark is a # already: a channel's own is not drawn twice */}
        <Tail title={teamOf(t) || isDm(t) ? title : title.replace(/^#(?=\S)/, '')} ask={ask} at={at} />
      </Link>
    </Line>
  );
}

function MailLine({ r, box, organize, swiped, onSwipe }: { r: LetterRow; box: string; organize: boolean; swiped: boolean; onSwipe: (on: boolean) => void }) {
  const l = r.letter;
  const from = senderName(l);
  const title = l.subject || from;
  return (
    <Line archive={organize ? () => void press('mail.archive', { box, letter: l.thread_id, ids: r.ids }) : undefined} swiped={swiped} onSwipe={onSwipe}>
      <Link
        className={letterUnread(l) ? 'tree-row is-new' : 'tree-row'}
        to="/threads/mail"
        search={{ box, open: l.thread_id }}
        activeProps={ACTIVE}
        activeOptions={{ includeSearch: true }}
        title={`${from}: ${title}`}
        data-target={`letter:${l.thread_id}`}
      >
        <Avatar kind="person" name={from} className="is-out" decorative />
        <Tail title={title} mark="mail" markLabel="Mail" at={letterAt(l)?.toISOString()} />
      </Link>
    </Line>
  );
}

/** A contact who texted the company's numbers: no archive yet (texts have none). */
function TextLine({ t }: { t: Text }) {
  const from = t.from || 'Unknown';
  return (
    <Line>
      <Link className="tree-row" to="/threads/messaging" search={{ open: from }} activeProps={ACTIVE} activeOptions={{ includeSearch: true }} title={from} data-target={`contact:${from}`}>
        <Avatar kind="person" name={from} className="is-out" decorative />
        <Tail title={from} mark="sms" markLabel="Text" at={t.received_at} />
      </Link>
    </Line>
  );
}

/** Title, the one quiet mark, then the Dot when it asks you, else its age. */
function Tail({ title, mark, markLabel, ask, at }: { title: string; mark?: IconName; markLabel?: string; ask?: boolean; at?: string | null }) {
  return (
    <>
      <span className="tree-name">{title}</span>
      {mark ? <Icon name={mark} label={markLabel} className="cr-mark" /> : null}
      {ask ? <FlowMark label="Asks you" /> : at ? <Ago at={at} className="cr-age" /> : null}
    </>
  );
}

/** A row with Archive: its icon on hover, or a swipe to the left on a touch screen. */
function Line({ archive, swiped = false, onSwipe, children }: { archive?: () => void; swiped?: boolean; onSwipe?: (on: boolean) => void; children: ReactNode }) {
  const start = useRef<{ x: number; y: number } | null>(null);
  const moved = useRef(false);
  return (
    <div
      className={swiped ? 'cr is-swiped' : 'cr'}
      onPointerDown={(e) => {
        moved.current = false;
        start.current = archive && e.pointerType === 'touch' ? { x: e.clientX, y: e.clientY } : null;
      }}
      onPointerMove={(e) => {
        const s = start.current;
        if (!s) return;
        const dx = e.clientX - s.x;
        if (Math.abs(dx) < 24 || Math.abs(dx) < Math.abs(e.clientY - s.y)) return;
        moved.current = true;
        start.current = null;
        onSwipe?.(dx < 0);
      }}
      onPointerUp={() => (start.current = null)}
      onClickCapture={(e) => {
        if (!moved.current && !swiped) return;
        // a swipe is not a tap; a tap on a swiped row puts it back
        if (!(e.target as Element).closest('.cr-swipe')) {
          e.preventDefault();
          e.stopPropagation();
          if (!moved.current) onSwipe?.(false);
        }
        moved.current = false;
      }}
    >
      {children}
      {archive && !swiped ? <IconButton className="cr-arch" icon="archive" label="Archive" size="sm" quiet onClick={archive} /> : null}
      {archive && swiped ? (
        <button type="button" className="cr-swipe" onClick={archive}>
          <Icon name="archive" />
          Archive
        </button>
      ) : null}
    </div>
  );
}
