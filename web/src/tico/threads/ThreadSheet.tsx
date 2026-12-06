import { useInfiniteQuery, useQuery } from '@tanstack/react-query';
import { useNavigate } from '@tanstack/react-router';
import { useEffect, useEffectEvent, useRef, useState } from 'react';
import { countText, inboxCountQuery } from '@/features/inbox/routing';
import { Ago } from '@/kit/Ago';
import { Button } from '@/kit/Button';
import { Search } from '@/kit/Field';
import { Icon } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import { Dot } from '@/tico/dot';
import { restore, useBusy } from './act';
import { archivedRows, iconOf, NEW, sheetRows, type AsstThread, type IconPicks, type Open } from './model';
import { asstArchivedQuery } from './queries';
import { setThreadSheet, useIconPicks } from './state';
import { ThreadTile } from './ThreadTile';
import './threads.css';

/* The phone's sheet of threads, up from Tico's mark (tico-chat-first-t1.html "Tap the mark"): search, the other
   threads with the newest at the bottom beside the thumb (the open one is left out), then Main, Inbox and Archived,
   Main left out while it is what shows. A row opens its thread in Tico's card; Inbox opens the Inbox page; Archived
   turns the list to the archived threads (read then, a page at a time), where a row brings its thread back and opens
   it. */
export function ThreadSheet({ up, list, shown, onOpen, onPage }: { up: boolean; list: AsstThread[]; shown: Open; onOpen: (o: Open) => void; onPage: () => void }) {
  const navigate = useNavigate();
  const [query, setQuery] = useState('');
  const [archived, setArchived] = useState(false);
  const [picks] = useIconPicks();
  const inbox = useQuery({ ...inboxCountQuery, select: (d) => (d.main ? countText(d.main, d.capped) : undefined) }).data;
  const rows = sheetRows(list, shown, query);
  const scroller = useRef<HTMLDivElement>(null);
  // put down, it opens on the threads again
  if (!up && (archived || query)) {
    setArchived(false);
    setQuery('');
  }
  // the newest thread sits at the bottom: the list opens there
  const toEnd = () => {
    if (scroller.current) scroller.current.scrollTop = scroller.current.scrollHeight;
  };
  useEffect(() => {
    if (up) toEnd();
  }, [up, rows.length, archived]);
  const pick = (o: Open) => {
    setThreadSheet(false);
    onOpen(o);
  };
  return (
    <>
      <div className={`th-scrim${up ? ' is-up' : ''}`} onClick={() => setThreadSheet(false)} aria-hidden="true" />
      <section className={`th-sheet${up ? ' is-up' : ''}`} aria-label={archived ? 'Archived threads' : 'Threads'} inert={!up}>
        <span className="th-grab" aria-hidden="true" />
        <div className="th-find">
          <Search label={archived ? 'Search archived' : 'Search threads'} placeholder="Search" value={query} onValueChange={setQuery} wide />
          {!archived && <IconButton icon="plus" label="New thread" onClick={() => pick(NEW)} />}
        </div>
        <div className="th-list" ref={scroller}>
          <span className="grow" />
          {archived ? <ArchivedLines query={query} picks={picks} onFirst={toEnd} /> : rows.map((t) => <Line key={t.id} t={t} picks={picks} onClick={() => pick(t.id)} />)}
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
          <button type="button" className={`th-line${archived ? ' is-on' : ''}`} aria-pressed={archived} onClick={() => setArchived(!archived)}>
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

function Line({ t, picks, onClick }: { t: AsstThread; picks: IconPicks; onClick: () => void }) {
  const busy = useBusy(t.id);
  const at = t.last_message_at || t.created_at;
  return (
    <button type="button" className="th-line" aria-busy={busy || undefined} disabled={busy} onClick={onClick}>
      <ThreadTile icon={iconOf(t, picks)} size={28} />
      <span className={`th-t${(t.me?.unread ?? 0) > 0 ? ' is-unseen' : ''}`}>{t.title}</span>
      {at && <Ago at={at} className="row-age" />}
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
