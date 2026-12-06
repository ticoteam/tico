import { useQuery } from '@tanstack/react-query';
import { useNavigate } from '@tanstack/react-router';
import { useEffect, useRef, useState } from 'react';
import { countText, inboxCountQuery } from '@/features/inbox/routing';
import { Ago } from '@/kit/Ago';
import { Search } from '@/kit/Field';
import { Icon } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import { Dot } from '@/tico/dot';
import { iconOf, NEW, sheetRows, type AsstThread, type Open } from './model';
import { setThreadSheet, useIconPicks } from './state';
import { ThreadTile } from './ThreadTile';
import './threads.css';

/* The phone's sheet of threads, up from Tico's mark (tico-chat-first-t1.html "Tap the mark"): search, the other
   threads with the newest at the bottom beside the thumb (the open one is left out), then Main and Inbox, each left out
   while it is what shows. A row opens its thread in Tico's card; Inbox opens the Inbox page. */
export function ThreadSheet({ up, list, shown, onOpen, onPage }: { up: boolean; list: AsstThread[]; shown: Open; onOpen: (o: Open) => void; onPage: () => void }) {
  const navigate = useNavigate();
  const [query, setQuery] = useState('');
  const [picks] = useIconPicks();
  const inbox = useQuery({ ...inboxCountQuery, select: (d) => (d.main ? countText(d.main, d.capped) : undefined) }).data;
  const rows = sheetRows(list, shown, query);
  const scroller = useRef<HTMLDivElement>(null);
  // the newest thread sits at the bottom: the list opens there
  useEffect(() => {
    if (up && scroller.current) scroller.current.scrollTop = scroller.current.scrollHeight;
  }, [up, rows.length]);
  const pick = (o: Open) => {
    setThreadSheet(false);
    setQuery('');
    onOpen(o);
  };
  return (
    <>
      <div className={`th-scrim${up ? ' is-up' : ''}`} onClick={() => setThreadSheet(false)} aria-hidden="true" />
      <section className={`th-sheet${up ? ' is-up' : ''}`} aria-label="Threads" inert={!up}>
        <span className="th-grab" aria-hidden="true" />
        <div className="th-find">
          <Search label="Search threads" placeholder="Search" value={query} onValueChange={setQuery} wide />
          <IconButton icon="plus" label="New thread" onClick={() => pick(NEW)} />
        </div>
        <div className="th-list" ref={scroller}>
          <span className="grow" />
          {rows.map((t) => (
            <button key={t.id} type="button" className="th-line" onClick={() => pick(t.id)}>
              <ThreadTile icon={iconOf(t, picks)} size={28} />
              <span className={`th-t${(t.me?.unread ?? 0) > 0 ? ' is-unseen' : ''}`}>{t.title}</span>
              {(t.last_message_at || t.created_at) && <Ago at={(t.last_message_at || t.created_at)!} className="row-age" />}
            </button>
          ))}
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
        </div>
      </section>
    </>
  );
}
