import { useQuery, useSuspenseQuery } from '@tanstack/react-query';
import { queryClient } from '@/data';
import { taskDetailQuery } from '@/features/task/exports';
import { Ago } from '@/kit/Ago';
import { Icon } from '@/kit/Icon';
import { Pill } from '@/kit/Pill';
import { useCards } from '@/kit/Popover';
import { Row } from '@/kit/Row';
import { Swipe } from '@/kit/Swipe';
import { stripTitleTags } from '@/lib/titleTags';
import { faultHides, ReadFault, Section } from '@/pagekinds';
import { Capped, LIST_CAP, LIST_SHOW, PHONE_ROW_H, RowMore, ROW_H } from './capped';
import { Face, taskHref } from './parts';
import { unsnoozeTaskSide } from './swipe';
import { loadMoreOf, shelfParams, shelfQuery, shelfTotal, type Filters, type Pipeline, type Shelf, type TaskItem } from './queries';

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
    const cut = !!page.next_after;
    return (
      <Section key={shelf} name={name} count={shelfTotal(page)} target={`archived:${shelf}`}>
        <Capped
          list={page.tasks}
          cap={LIST_CAP}
          show={LIST_SHOW}
          height={cards ? PHONE_ROW_H : ROW_H}
          measure={cards}
          more={cut ? () => void loadMoreOf(shelfParams(p.id, shelf, filters)) : undefined}
          draw={(t) => <ArchRow key={t.id} t={t} p={p} shelf={shelf} stage={t.stage_id ? names.get(t.stage_id) : undefined} />}
          moreRow={(n, open) => <RowMore key="more" n={n} cut={cut} onClick={open} />}
        />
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
  const cut = !!page.next_after;
  return (
    <Capped
      list={page.tasks}
      cap={LIST_CAP}
      show={LIST_SHOW}
      height={cards ? PHONE_ROW_H : ROW_H}
      measure={cards}
      more={cut ? () => void loadMoreOf(shelfParams(p.id, shelf, filters)) : undefined}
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
      moreRow={(n, open) => <RowMore key="more" n={n} cut={cut} onClick={open} />}
    />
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
