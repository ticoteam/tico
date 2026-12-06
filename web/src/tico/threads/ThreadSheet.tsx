import { useInfiniteQuery, useQuery } from '@tanstack/react-query';
import { useNavigate } from '@tanstack/react-router';
import { useEffect, useEffectEvent, useRef, useState } from 'react';
import { countText, inboxCountQuery } from '@/features/inbox/routing';
import { Ago } from '@/kit/Ago';
import { Button } from '@/kit/Button';
import { Search } from '@/kit/Field';
import { Icon } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import { fmtWhen } from '@/lib';
import { Dot } from '@/tico/dot';
import { restore, unsnooze, useBusy } from './act';
import { archivedRows, iconOf, NEW, sheetRows, type AsstThread, type IconPicks, type Open } from './model';
import { asstArchivedQuery, asstSnoozedQuery } from './queries';
import { setThreadSheet, useIconPicks } from './state';
import { ThreadTile } from './ThreadTile';
import './threads.css';

/* The phone's sheet of threads, up from Tico's mark (tico-chat-first-t1.html "Tap the mark"): search, the other
   threads with the newest at the bottom beside the thumb (the open one is left out), then Main, Inbox, Snoozed (while
   any is) and Archived, Main left out while it is what shows. A row opens its thread in Tico's card; Inbox opens the
   Inbox page; Snoozed and Archived turn the list to those threads (the archived read then, a page at a time), where a
   row brings its thread back and opens it. */
export function ThreadSheet({ up, list, shown, onOpen, onPage }: { up: boolean; list: AsstThread[]; shown: Open; onOpen: (o: Open) => void; onPage: () => void }) {
  const navigate = useNavigate();
  const [query, setQuery] = useState('');
  const [fold, setFold] = useState<'archived' | 'snoozed' | null>(null);
  const snoozed = useQuery(asstSnoozedQuery).data ?? [];
  const [picks] = useIconPicks();
  const inbox = useQuery({ ...inboxCountQuery, select: (d) => (d.main ? countText(d.main, d.capped) : undefined) }).data;
  const rows = sheetRows(list, shown, query);
  const scroller = useRef<HTMLDivElement>(null);
  // put down, it opens on the threads again
  if (!up && (fold || query)) {
    setFold(null);
    setQuery('');
  }
  // the last snoozed one woke or came back: the threads again
  if (fold === 'snoozed' && !snoozed.length) setFold(null);
  // the newest thread sits at the bottom: the list opens there
  const toEnd = () => {
    if (scroller.current) scroller.current.scrollTop = scroller.current.scrollHeight;
  };
  useEffect(() => {
    if (up) toEnd();
  }, [up, rows.length, fold]);
  const pick = (o: Open) => {
    setThreadSheet(false);
    onOpen(o);
  };
  const back = async (t: AsstThread) => {
    if (await unsnooze(t)) setThreadSheet(false);
  };
  return (
    <>
      <div className={`th-scrim${up ? ' is-up' : ''}`} onClick={() => setThreadSheet(false)} aria-hidden="true" />
      <section className={`th-sheet${up ? ' is-up' : ''}`} aria-label={fold === 'archived' ? 'Archived threads' : fold === 'snoozed' ? 'Snoozed threads' : 'Threads'} inert={!up}>
        <span className="th-grab" aria-hidden="true" />
        <div className="th-find">
          <Search label={fold ? `Search ${fold}` : 'Search threads'} placeholder="Search" value={query} onValueChange={setQuery} wide />
          {!fold && <IconButton icon="plus" label="New thread" onClick={() => pick(NEW)} />}
        </div>
        <div className="th-list" ref={scroller}>
          <span className="grow" />
          {fold === 'archived' ? (
            <ArchivedLines query={query} picks={picks} onFirst={toEnd} />
          ) : fold === 'snoozed' ? (
            archivedRows(snoozed, query).map((t) => <Line key={t.id} t={t} picks={picks} at={t.snoozed_until} onClick={() => void back(t)} />)
          ) : (
            rows.map((t) => <Line key={t.id} t={t} picks={picks} onClick={() => pick(t.id)} />)
          )}
        </div>
        <div className="th-pins">
          <button
            type="button"
            className="th-line"
            onClick={() => {
              setThreadSheet(false);
              onPage();
              void navigate({ to: '/inbox' });
            }}
          >
            <span className="th-inbox">
              <Icon name="inbox" />
            </span>
            <span className="th-t">Inbox</span>
            {inbox && <span className="th-count">{inbox}</span>}
          </button>
          {shown !== null && (
            <button type="button" className="th-line" onClick={() => pick(null)}>
              <Dot size={28} still />
              <span className="th-t">Main</span>
            </button>
          )}
          {snoozed.length > 0 && (
            <button type="button" className={`th-line${fold === 'snoozed' ? ' is-on' : ''}`} aria-pressed={fold === 'snoozed'} onClick={() => setFold(fold === 'snoozed' ? null : 'snoozed')}>
              <span className="th-inbox is-quiet">
                <Icon name="clock" />
              </span>
              <span className="th-t">Snoozed</span>
            </button>
          )}
          <button type="button" className={`th-line${fold === 'archived' ? ' is-on' : ''}`} aria-pressed={fold === 'archived'} onClick={() => setFold(fold === 'archived' ? null : 'archived')}>
            <span className="th-inbox is-quiet">
              <Icon name="archive" />
            </span>
            <span className="th-t">Archived</span>
          </button>
        </div>
      </section>
    </>
  );
}

/** A thread's row, with how long ago it was written in, or with `at` (a snoozed one's), when it comes back. */
function Line({ t, picks, at, onClick }: { t: AsstThread; picks: IconPicks; at?: string | null; onClick: () => void }) {
  const busy = useBusy(t.id);
  const ago = t.last_message_at || t.created_at;
  return (
    <button type="button" className="th-line" aria-busy={busy || undefined} disabled={busy} onClick={onClick}>
      <ThreadTile icon={iconOf(t, picks)} size={28} />
      <span className={`th-t${(t.me?.unread ?? 0) > 0 ? ' is-unseen' : ''}`}>{t.title}</span>
      {at ? <time className="row-age" dateTime={at}>{fmtWhen(at)}</time> : ago && <Ago at={ago} className="row-age" />}
    </button>
  );
}

/** The archived threads, the newest at the bottom, where the list is once the first page is in (`onFirst`); More, at
    the top, reads older ones and leaves the list where it is. A row brings its thread back and, once the server has,
    opens it (the row busy till then). */
function ArchivedLines({ query, picks, onFirst }: { query: string; picks: IconPicks; onFirst: () => void }) {
  const q = useInfiniteQuery(asstArchivedQuery);
  const first = useEffectEvent(onFirst);
  useEffect(() => {
    if (!q.isPending) first();
  }, [q.isPending]);
  const rows = archivedRows(q.data?.pages.flatMap((p) => p.threads) ?? [], query);
  const back = async (t: AsstThread) => {
    if (await restore(t)) setThreadSheet(false);
  };
  if (q.isPending) return null;
  if (!rows.length && !q.hasNextPage) return <p className="th-none">{q.isError ? "Couldn't load" : 'Nothing archived'}</p>;
  return (
    <>
      {q.hasNextPage && (
        <div className="th-more">
          <Button onClick={() => q.fetchNextPage()}>More</Button>
        </div>
      )}
      {rows.map((t) => (
        <Line key={t.id} t={t} picks={picks} onClick={() => void back(t)} />
      ))}
    </>
  );
}
