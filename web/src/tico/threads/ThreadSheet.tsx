import { useInfiniteQuery, useQuery } from '@tanstack/react-query';
import { useLocation, useNavigate } from '@tanstack/react-router';
import { use, useEffect, useEffectEvent, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { directoryQuery, meQuery } from '@/data';
import { whoHref } from '@/features/team/routing';
import { countText, inboxCountQuery } from '@/features/inbox/routing';
import { Ago } from '@/kit/Ago';
import { Avatar } from '@/kit/Avatar';
import { Button } from '@/kit/Button';
import { Search } from '@/kit/Field';
import { Icon } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import { usePref } from '@/prefs';
import { MateLive, MateRecent } from '@/shell';
import { TEAM_SEEN_PREF, viewKey } from '@/shell/desk/model';
import { Dot } from '@/tico/dot';
import { restore, useBusy } from './act';
import { archivedRows, iconOf, NEW, unifiedSheetRows, type AsstThread, type IconPicks, type Open, type SheetMate } from './model';
import { asstArchivedQuery } from './queries';
import { setThreadSheet, useIconPicks } from './state';
import { ThreadTile } from './ThreadTile';
import './threads.css';

/* The phone's sheet of threads, up from Tico's mark (tico-chat-first-t1.html "Tap the mark"): search, the other
   threads and the teammates last written with or opened in one list, the newest at the bottom beside the thumb (the
   open thread is left out), with Inbox and the assistant always in reach.
   A row opens its thread in Tico's card; Inbox opens the Inbox page; Archived
   turns the list to the archived threads (read then, a page at a time), where a row brings its thread back and opens
   it. A teammate's row opens their view, Tico's card put away. */
export function ThreadSheet({ up, list, shown, onOpen, onPage, onChat }: { up: boolean; list: AsstThread[]; shown: Open | undefined; onOpen: (o: Open) => void; onPage: () => void; onChat: () => void }) {
  const navigate = useNavigate();
  const path = useLocation({ select: (l) => l.pathname });
  const [query, setQuery] = useState('');
  const [archived, setArchived] = useState(false);
  const [picks] = useIconPicks();
  const inbox = useQuery({ ...inboxCountQuery, select: (d) => (d.main ? countText(d.main, d.capped) : undefined) }).data;
  const me = useQuery(meQuery).data?.id;
  const actors = useQuery({ ...directoryQuery, enabled: up, select: (d) => d.actors }).data;
  const mates = useMemo<SheetMate[]>(
    () => (actors ?? []).filter((a) => a.id !== me && !a.assistant && a.lifecycle !== 'archived').map((a) => ({ id: a.id, name: a.name, kind: a.kind, hue: a.hue, to: whoHref(a) })),
    [actors, me],
  );
  const useRecent = use(MateRecent);
  const dms = useRecent(up);
  const [seen] = usePref<Record<string, number>>(TEAM_SEEN_PREF, {});
  const rows = unifiedSheetRows(list, shown ?? null, mates, dms, seen, viewKey, query);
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
  const go = (to: string) => {
    setThreadSheet(false);
    if (path === to && to.startsWith('/team/')) return onChat();
    onPage();
    void navigate({ to: to as never });
  };
  return (
    <>
      <div className={`th-scrim${up ? ' is-up' : ''}`} onClick={() => setThreadSheet(false)} aria-hidden="true" />
      <section className={`th-sheet${up ? ' is-up' : ''}`} aria-label={archived ? 'Archived threads' : 'Threads'} inert={!up}>
        <span className="th-grab" aria-hidden="true" />
        <div className="th-find">
          <Search label={archived ? 'Search archived' : 'Search threads and team'} placeholder={archived ? 'Search archived' : 'Search'} value={query} onValueChange={setQuery} wide />
          <IconButton
            icon={archived ? 'chevron' : 'archive'}
            className={archived ? 'flip' : undefined}
            label={archived ? 'Back to conversations' : 'Archived threads'}
            quiet
            onClick={() => {
              setQuery('');
              setArchived(!archived);
            }}
          />
          {!archived && <IconButton icon="plus" label="New thread" onClick={() => pick(NEW)} />}
        </div>
        <div className="th-list" ref={scroller}>
          <span className="grow" />
          {!archived && !rows.length && <p className="th-none">{query ? 'No matches' : 'Search for a teammate to start a chat'}</p>}
          {archived ? <ArchivedLines query={query} picks={picks} onFirst={toEnd} onRestore={pick} /> : rows.map((r) =>
                r.kind === 'thread' ? (
                  <Line key={r.t.id} t={r.t} picks={picks} onClick={() => pick(r.t.id)} />
                ) : (
                  <MateLine key={r.m.id} m={r.m} current={shown === undefined && path === r.m.to} at={r.at} onClick={() => go(r.m.to)} />
                ),
              )}
        </div>
        <div className="th-pins">
          <button
            type="button"
            className="th-line"
            onClick={() => go('/inbox')}
          >
            <span className="th-inbox">
              <Icon name="inbox" />
            </span>
            <span className="th-t">Inbox</span>
            {inbox && <span className="th-count">{inbox}</span>}
          </button>
          <button type="button" className="th-line" aria-current={shown === null || undefined} onClick={() => pick(null)}>
            <Dot size={28} still />
            <span className="th-t">Tico Assistant</span>
            {shown === null && <Icon name="check" />}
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

/** A teammate's row: their face (its ring while they run a turn), name and when last touched. */
function MateLine({ m, current, at, onClick }: { m: SheetMate; current: boolean; at: number; onClick: () => void }) {
  const useLive = use(MateLive);
  const live = useLive(m.id);
  return (
    <button type="button" className="th-line" aria-current={current || undefined} onClick={onClick}>
      <Avatar decorative kind={m.kind} name={m.name} hue={m.hue} size={28} live={live} />
      <span className="th-t">{m.name}</span>
      {current ? <Icon name="check" /> : at > 0 && <Ago at={new Date(at)} className="row-age" />}
    </button>
  );
}

/** The archived threads, the newest at the bottom, where the list is once the first page is in (`onFirst`); More, at
    the top, reads older ones and leaves the list where it is. A row brings its thread back and, once the server has,
    opens it (the row busy till then). */
function ArchivedLines({ query, picks, onFirst, onRestore }: { query: string; picks: IconPicks; onFirst: () => void; onRestore: (id: string) => void }) {
  const q = useInfiniteQuery(asstArchivedQuery);
  const first = useEffectEvent(onFirst);
  useEffect(() => {
    if (!q.isPending) first();
  }, [q.isPending]);
  const rows = archivedRows(q.data?.pages.flatMap((p) => p.threads) ?? [], query);
  // The restore still completes after leaving Archived. Only the latest tap in this
  // visit may change the open conversation or raise Tico over a different page.
  const request = useRef(0);
  useLayoutEffect(() => () => { request.current++; }, []);
  const back = (t: AsstThread) => {
    const pick = ++request.current;
    void restore(t, (id) => {
      if (request.current === pick) onRestore(id);
    });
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
        <Line key={t.id} t={t} picks={picks} onClick={() => back(t)} />
      ))}
    </>
  );
}
