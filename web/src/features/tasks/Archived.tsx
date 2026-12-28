import { useQuery, useSuspenseQuery } from '@tanstack/react-query';
import { Link } from '@tanstack/react-router';
import { useId } from 'react';
import { queryClient } from '@/data';
import { taskDetailQuery } from '@/features/task/exports';
import { Ago } from '@/kit/Ago';
import { Icon } from '@/kit/Icon';
import { Pill } from '@/kit/Pill';
import { useCards } from '@/kit/Popover';
import { Row } from '@/kit/Row';
import { Swipe } from '@/kit/Swipe';
import { fmtDate } from '@/lib';
import { stripTitleTags } from '@/lib/titleTags';
import { BoardColumn, faultHides, ReadFault, Section } from '@/pagekinds';
import { AllRows, CARD_H, PHONE_ROW_H, ReadOn, ROW_H } from './capped';
import { Face, taskHref } from './parts';
import { unsnoozeTaskSide } from './swipe';
import { loadMoreOf, shelfCountQuery, shelfParams, shelfQuery, shelfTotal, type Filters, type Pipeline, type Shelf, type TaskItem } from './queries';

/** Read a task's own page into the cache, unless a fresh read is there. */
const readTask = (id: string) => void queryClient.prefetchQuery(taskDetailQuery(id));

const SHELVES: readonly [Shelf, string][] = [
  ['snoozed', 'Snoozed'],
  ['done', 'Done'],
  ['closed', 'Closed'],
];

/** The three shelves, which the route's loader has read. */
export function useShelves(pipeline: string, f: Filters) {
  return {
    snoozed: useSuspenseQuery(shelfQuery(pipeline, 'snoozed', f)),
    done: useSuspenseQuery(shelfQuery(pipeline, 'done', f)),
    closed: useSuspenseQuery(shelfQuery(pipeline, 'closed', f)),
  };
}

/** Archived (list.js `archivedBody`): Snoozed, Done, Closed, each a section of rows that name their stage. */
export function ArchivedSections({ p, filters, shelves }: { p: Pipeline; filters: Filters; shelves: ReturnType<typeof useShelves> }) {
  const cards = useCards();
  const names = new Map<string, string>([...p.stages, ...(p.done ? [p.done] : []), ...(p.closed ? [p.closed] : [])].map((s) => [s.id, s.name]));
  return SHELVES.map(([shelf, name]) => {
    const read = shelves[shelf];
    if (faultHides(read)) return <ReadFault key={shelf} what={name} reads={[read]} inline />;
    const page = read.data;
    if (!page.tasks.length) return null;
    const params = shelfParams(p.id, shelf, filters);
    return (
      <Section key={shelf} name={name} count={shelfTotal(page)} target={`archived:${shelf}`}>
        <AllRows
          list={page.tasks}
          height={cards ? PHONE_ROW_H : ROW_H}
          measure={cards}
          draw={(t) => <ArchRow key={t.id} t={t} p={p} shelf={shelf} stage={t.stage_id ? names.get(t.stage_id) : undefined} />}
        />
        <ReadOn of={params} more={page.next_after ? () => loadMoreOf(params) : undefined} />
      </Section>
    );
  });
}

/** One shelf's rows, as its pill on the pipeline draws them: no section head, its count in the pill. */
export function ShelfRows({ p, filters, shelf }: { p: Pipeline; filters: Filters; shelf: Shelf }) {
  const cards = useCards();
  const read = useQuery(shelfQuery(p.id, shelf, filters));
  const name = SHELVES.find(([s]) => s === shelf)?.[1] ?? shelf;
  if (read.isPending) return <p className="flow-shelf-state" role="status">Loading</p>;
  if (faultHides(read) || !read.data)
    return (
      <p className="flow-shelf-state">
        <ReadFault what={name} reads={[read]} inline />
      </p>
    );
  const page = read.data;
  if (!page.tasks.length) return <p className="flow-shelf-state">Nothing {name.toLowerCase()} in {p.name}</p>;
  const names = new Map<string, string>([...p.stages, ...(p.done ? [p.done] : []), ...(p.closed ? [p.closed] : [])].map((s) => [s.id, s.name]));
  const params = shelfParams(p.id, shelf, filters);
  return (
    <>
      <AllRows
        list={page.tasks}
        height={cards ? PHONE_ROW_H : ROW_H}
        measure={cards}
        // the Snoozed pill's rows swipe right to unsnooze (swipe.tsx)
        draw={(t) =>
          shelf === 'snoozed' ? (
            // the task is read as the person takes hold of its row (a press, or focus), never as a pointer passes over it,
            // so its Undo knows what snooze it ends (timedSnoozeShown); Unsnooze waits on that read (swipe.tsx pressRead)
            <div key={t.id} onPointerDownCapture={() => readTask(t.id)} onFocusCapture={() => readTask(t.id)}>
              <Swipe right={unsnoozeTaskSide(t, p)}>
                <ArchRow t={t} p={p} shelf={shelf} stage={t.stage_id ? names.get(t.stage_id) : undefined} />
              </Swipe>
            </div>
          ) : (
            <ArchRow key={t.id} t={t} p={p} shelf={shelf} stage={t.stage_id ? names.get(t.stage_id) : undefined} />
          )
        }
      />
      <ReadOn of={params} more={page.next_after ? () => loadMoreOf(params) : undefined} />
    </>
  );
}

/** A shelved row, muted: a done one with a muted ✓, a closed or snoozed one with no mark. */
function ArchRow({ t, p, shelf, stage }: { t: TaskItem; p: Pipeline; shelf: Shelf; stage: string | undefined }) {
  return (
    <Row className="task is-arch" href={taskHref(p.id, t)} title={t.title} target={`task:${t.number ?? t.id}`}>
      <span className="row-mark">
        {shelf === 'done' && (
          <span className="arch-done" role="img" aria-label="Done">
            <Icon name="check" />
          </span>
        )}
      </span>
      <span className="row-title">{stripTitleTags(t.title)}</span>
      <span className="row-stage">{stage}</span>
      {/* Paid shots to reconcile (backend/paid_renders.py) still wait on a person on a card that ended. */}
      {t.reconcile && <Pill>{t.reconcile.line}</Pill>}
      {t.owner_id ? <Face actor={t.owner_id} /> : <span className="av-gap" />}
      <Ago at={t.updated_at} className="row-age" />
    </Row>
  );
}

/* ---------------------------------------------------------------- on the board: Snoozed, Done, Closed */

/** A shelf's name as the board says it. */
export const shelfName = (shelf: Shelf) => SHELVES.find(([s]) => s === shelf)?.[1] ?? shelf;

/** The rows a shelf read holds; none while it reads or when it failed. */
export const shelfRows = (page: { tasks?: TaskItem[] } | undefined): readonly TaskItem[] => page?.tasks ?? [];

/** When a snoozed task wakes: its turn's end, where the snooze has one (one that waits on a reply has none). */
const wakeOf = (t: TaskItem) => (t.turn?.state === 'snoozed' ? t.turn.until : null);

/**
 * A stage's snoozed tasks, under its cards: "Snoozed N", shut until opened, then a quiet row each, its title and the
 * day it wakes. On a phone a row swipes right to unsnooze (swipe.tsx), as the old Snoozed pill's rows did.
 */
export function SnoozedFold({ p, stage, rows, count, loading, open, onToggle, more, of }: {
  p: Pipeline;
  stage: string;
  rows: readonly TaskItem[];
  /** Stage snoozed count from the lightweight count read while all Snoozed folds stay closed. */
  count?: number;
  loading?: boolean;
  open: boolean;
  onToggle: () => void;
  /** The next page of the pipeline's snoozed tasks; resolves false when the read failed. */
  more?: () => Promise<boolean>;
  /** Which read `more` adds to (its params), so a filter change starts the fold's end over. */
  of?: unknown;
}) {
  const cards = useCards();
  const id = useId();
  const badge = rows.length ? (more ? `${rows.length}+` : rows.length) : count;
  if (!badge) return null;
  return (
    <div className={open ? 'snz is-open' : 'snz'} data-target={`snoozed:${stage}`}>
      <button type="button" className="snz-head" aria-expanded={open} aria-controls={id} onClick={onToggle}>
        <Icon name="chevdown" />
        <span>Snoozed</span>
        {/* what was read; "+" while the server holds more snoozed tasks than that */}
        <span className="stage-n">{badge}</span>
      </button>
      {open && (
        <div id={id} className="snz-rows">
          {loading && !rows.length ? (
            <p className="flow-shelf-state" role="status">Loading</p>
          ) : (
            rows.map((t) =>
              cards ? (
                // read as the row is taken hold of, so Unsnooze's Undo knows what snooze it ends (swipe.tsx pressRead)
                <div key={t.id} onPointerDownCapture={() => readTask(t.id)} onFocusCapture={() => readTask(t.id)}>
                  <Swipe right={unsnoozeTaskSide(t, p)}>
                    <SnoozedRow t={t} p={p} />
                  </Swipe>
                </div>
              ) : (
                <SnoozedRow key={t.id} t={t} p={p} />
              ),
            )
          )}
          {/* one read for every stage's snoozed tasks: where this stage's rows end, its next page comes in */}
          <ReadOn of={[of, stage]} more={more} look="col" />
        </div>
      )}
    </div>
  );
}

function SnoozedRow({ t, p }: { t: TaskItem; p: Pipeline }) {
  const wake = wakeOf(t);
  return (
    <Link className="snz-row" to="/tasks/$pipeline/$task" params={{ pipeline: p.id, task: String(t.number ?? t.id) }} title={t.title} data-target={`task:${t.number ?? t.id}`} data-list={p.id}>
      <Icon name="clock" />
      <span className="snz-title">{stripTitleTags(t.title)}</span>
      {wake && <time dateTime={wake}>{fmtDate(wake)}</time>}
    </Link>
  );
}

/**
 * Done or Closed at the board's far right: a thin quiet column with its count, shut until opened, then its tasks as
 * cards, the latest first. On a phone it is a quiet row at the end, opening the same way. Closed shows only while it
 * holds a task (or is open).
 */
export function ShelfColumn({ p, shelf, filters, open, onToggle }: { p: Pipeline; shelf: Exclude<Shelf, 'snoozed'>; filters: Filters; open: boolean; onToggle: () => void }) {
  const count = useQuery({ ...shelfCountQuery(p.id, shelf, filters), enabled: !open }).data;
  const read = useQuery({ ...shelfQuery(p.id, shelf, filters), enabled: open });
  const n = open ? (faultHides(read) ? undefined : shelfTotal(read.data)) : count;
  if (shelf === 'closed' && !open && !n) return null;
  return (
    <BoardColumn name={shelfName(shelf)} count={n} folded={!open} onToggle={onToggle} target={`tasks:${shelf}`} className={`is-quiet is-shelf is-${shelf}`}>
      {read.isPending ? null : faultHides(read) || !read.data ? (
        <p className="col-state">
          <ReadFault what={shelfName(shelf)} reads={[read]} inline />
        </p>
      ) : (
        <>
          <AllRows list={shelfRows(read.data)} height={CARD_H} measure draw={(t) => <ShelfCard key={t.id} t={t} p={p} />} />
          <ReadOn of={shelfParams(p.id, shelf, filters)} more={read.data.next_after ? () => loadMoreOf(shelfParams(p.id, shelf, filters)) : undefined} look="col" />
        </>
      )}
    </BoardColumn>
  );
}

/** A done or closed task's card: its title, face and when it ended, muted. */
function ShelfCard({ t, p }: { t: TaskItem; p: Pipeline }) {
  return (
    <Link className="card is-line is-arch" to="/tasks/$pipeline/$task" params={{ pipeline: p.id, task: String(t.number ?? t.id) }} title={t.title} data-target={`task:${t.number ?? t.id}`} data-list={p.id}>
      <span className="card-title">{stripTitleTags(t.title)}</span>
      <span className="card-end">
        <Face actor={t.owner_id} live={false} />
        <Ago at={t.updated_at} className="row-age" />
      </span>
    </Link>
  );
}

/** Done or Closed at the end of the list view: a quiet section, shut until opened, then its rows. */
export function ShelfSection({ p, shelf, filters, open, onToggle }: { p: Pipeline; shelf: Exclude<Shelf, 'snoozed'>; filters: Filters; open: boolean; onToggle: () => void }) {
  const count = useQuery({ ...shelfCountQuery(p.id, shelf, filters), enabled: !open }).data;
  const read = useQuery({ ...shelfQuery(p.id, shelf, filters), enabled: open });
  const n = open ? (faultHides(read) ? undefined : shelfTotal(read.data)) : count;
  if (shelf === 'closed' && !open && !n) return null;
  return (
    <Section name={shelfName(shelf)} count={n} open={open} onOpenChange={onToggle} target={`tasks:${shelf}`}>
      <ShelfRows p={p} filters={filters} shelf={shelf} />
    </Section>
  );
}
