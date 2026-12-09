import { useSuspenseQuery } from '@tanstack/react-query';
import { Link } from '@tanstack/react-router';
import { Fragment, useState } from 'react';
import { useAction } from '@/actions';
import { useFollow } from '@/live/follow';
import { Button } from '@/kit/Button';
import { FlowMark } from '@/kit/FlowMark';
import { Icon } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import { ContextMenu, Menu, MenuItem, MenuRule, MenuSub } from '@/kit/Menu';
import { useCards } from '@/kit/Popover';
import { Row } from '@/kit/Row';
import { faultHides, List, PageMore, ReadFault, Section } from '@/pagekinds';
import { usePref } from '@/prefs';
import { fmtDate } from '@/lib';
import { AllRows, ReadOn, ROW_H } from './capped';
import { FilterItems, FilterMenu } from './FilterMenu';
import { landsIn, NewTask } from './NewTask';
import { useNeedsYou } from './needs';
import { Face, isPending, taskHref, waitsOnMe } from './parts';
import { isFiltered, listParams, loadMore, loadMoreOf, loadStageMore, perStage, pipelinesQuery, pipelineTasksQuery, shelfParams, shelfQuery, shelfTotal, stageCount, type Filters, type Pipeline, type TaskItem, type TaskPage } from './queries';
import { RequestersDialog } from './Requesters';
import { byHorizon, horizonOf, HORIZONS, roadmapPipeline, stageName, trackOf, type Horizon } from './roadmap';
import { filtersOf, type RoadmapSearch } from './search';
import { Chips } from './TaskFind';
import './tasks.css';

const FOLD_PREF = 'roadmap.fold.v1';

/**
 * Roadmap (more.js roadmapPage): the Features pipeline's tasks as three horizons, Now, Next and Later, then Shipped
 * drawn shut. A row is a task: its track through the pipeline, its owner, its date. A List page.
 */
export function RoadmapPage({ search }: { search: RoadmapSearch }) {
  useFollow({ allTasks: true });
  const pipes = useSuspenseQuery(pipelinesQuery).data;
  const p = roadmapPipeline(pipes);
  if (!p)
    return (
      <List
        title="Roadmap"
        path="/roadmap"
        className="tasks-page"
        state="empty"
        empty={{ title: 'No Features pipeline', action: <Link to="/tasks">Open Tasks</Link> }}
        sections={null}
      />
    );
  return <Roadmap p={p} pipes={pipes} search={search} />;
}

function Roadmap({ p, pipes, search }: { p: Pipeline; pipes: readonly Pipeline[]; search: RoadmapSearch }) {
  const filters = filtersOf(search);
  const open = useSuspenseQuery(pipelineTasksQuery(p.id, filters));
  const hidden = faultHides(open);
  const shipped = useSuspenseQuery(shelfQuery(p.id, 'done', filters));
  const shippedHidden = faultHides(shipped);
  const needs = useNeedsYou();
  const [folds, setFolds] = usePref<Horizon[]>(FOLD_PREF, ['shipped']);
  const [adding, setAdding] = useState(false);
  const requesters = useAction('tasks.openRequesters');

  const rows = hidden ? [] : open.data.tasks;
  const done = shippedHidden ? [] : shipped.data.tasks;
  const none = !hidden && !shippedHidden && !rows.length && !done.length && !isFiltered(filters);

  const fold = (h: Horizon, isOpen: boolean) => setFolds(isOpen ? folds.filter((x) => x !== h) : [...folds, h]);
  const openTask = search.requesters ? [...rows, ...done].find((t) => t.id === search.requesters) : undefined;
  const newFeature = () => setAdding(true);

  return (
    <>
      <List
        title="Roadmap"
        path="/roadmap"
        className="tasks-page"
        actions={<HeadActions search={search} onNew={newFeature} none={none} />}
        more={<MoreMenu p={p} search={search} none={none} />}
        state={none ? 'empty' : 'ready'}
        empty={{
          title: 'No features yet',
          action: (
            <Button icon="plus" onClick={newFeature}>
              New feature
            </Button>
          ),
        }}
        filter={<Chips search={search} />}
        sections={
          <>
            {hidden && <ReadFault what="Open features" reads={[open]} inline />}
            <Horizons
              p={p}
              rows={rows}
              done={done}
              needs={needs}
              folds={folds}
              fold={fold}
              page={hidden ? undefined : open.data}
              shippedHidden={shippedHidden}
              shippedCut={!shippedHidden && !!shipped.data.next_after}
              shippedCount={shippedHidden ? undefined : shelfTotal(shipped.data)}
              filters={filters}
            />
            {shippedHidden && <ReadFault what="Shipped features" reads={[shipped]} inline />}
          </>
        }
      />
      {adding && (
        <NewTask
          open
          onOpenChange={(o) => !o && setAdding(false)}
          pipelines={pipes}
          pipeline={p.id}
          owner={filters.owner ?? null}
          // as saved: in this pipeline, under these filters, its horizon not drawn shut
          shows={(t) => {
            const h = horizonOf(p, t);
            return !!h && !folds.includes(h) && landsIn(p.id, filters, t);
          }}
        />
      )}
      {search.requesters && (
        <RequestersDialog
          task={search.requesters}
          title={openTask?.title ?? ''}
          onClose={() => void requesters.run({ task: search.requesters, open: false })}
        />
      )}
    </>
  );
}

/** Filter and New feature (the pipeline's agent is in the Agent bar). Share is left out: there is no public roadmap
    page. A phone's head keeps New feature; Filter moves into the "⋯". */
function HeadActions({ search, onNew, none }: { search: RoadmapSearch; onNew: () => void; none: boolean }) {
  return (
    <>
      {!none && <FilterMenu filters={search} />}
      {!none && <IconButton icon="plus" label="New feature" onClick={onNew} data-target="tasks:new" data-phone />}
    </>
  );
}

function MoreMenu({ p, search, none }: { p: Pipeline; search: RoadmapSearch; none: boolean }) {
  const openTasks = useAction('tasks.open');
  const edit = useAction('tasks.editPipeline');
  const cards = useCards();
  return (
    <PageMore target="roadmap:more">
      {cards && !none && (
        <MenuSub label="Filter" icon="filter">
          <FilterItems filters={search} />
        </MenuSub>
      )}
      <MenuItem icon="tasks" label={`Open ${p.name}`} onSelect={() => void openTasks.run({ pipeline: p.id })} />
      {p.mayChange && <MenuItem icon="edit" label="Edit pipeline" onSelect={() => void edit.run({ pipeline: p.id })} />}
    </PageMore>
  );
}

interface HorizonsProps {
  p: Pipeline;
  rows: readonly TaskItem[];
  done: readonly TaskItem[];
  /** The tasks Needs you names: the Dot's one meaning. */
  needs: ReadonlySet<string> | undefined;
  folds: readonly Horizon[];
  fold: (h: Horizon, open: boolean) => void;
  /** The open features' read, as far as it was read; none when it failed. */
  page: TaskPage | undefined;
  shippedHidden: boolean;
  shippedCut: boolean;
  /** How many shipped, past what was read too; none when unknown. */
  shippedCount: number | undefined;
  filters: Filters;
}

/** The stages whose features were not all read: the server reads a board a few rows a stage. */
const cutStages = (p: Pipeline, page: TaskPage) => {
  const held = perStage(page.tasks);
  return p.stages.filter((s) => {
    const after = page.stageAfter?.[s.id];
    if (after !== undefined) return after !== null;
    const total = stageCount(page, s.id, held[s.id] ?? 0);
    return total !== undefined && (held[s.id] ?? 0) < total;
  });
};

function Horizons({ p, rows, done, needs, folds, fold, page, shippedHidden, shippedCut, shippedCount, filters }: HorizonsProps) {
  const cards = useCards();
  const groups = { ...byHorizon(p, rows), shipped: [...done] };
  const stages = page ? cutStages(p, page) : [];
  const cut = !!page?.next_after || stages.length > 0;
  // Now, Next and Later are one read of every stage: its next rows, for each stage that holds more
  const more = cut
    ? () =>
        Promise.all([...(page?.next_after ? [loadMore(p.id, filters)] : []), ...stages.map((s) => loadStageMore(p.id, s.id, filters))]).then((oks) =>
          oks.every(Boolean),
        )
    : undefined;
  const moreShipped = shippedCut ? () => loadMoreOf(shelfParams(p.id, 'done', filters)) : undefined;
  return (
    <>
      {HORIZONS.map(([h, name]) => {
        const list = groups[h];
        const section = () => {
          if (h === 'shipped' ? shippedHidden : !list.length) return null;
          // A phone folds Shipped to one line that opens the pipeline's Archived (more.js: "14 since Oct 1").
          if (h === 'shipped' && cards && list.length) {
            const n = shippedCount ?? list.length;
            return (
              <div className="stage-fold">
                <span className="fold-label">Shipped</span>
                <Link to="/tasks/$pipeline" params={{ pipeline: p.id }} search={{ view: 'archived' }}>
                  {`${n}${shippedCount === undefined ? '+' : ''} ${n === 1 ? 'feature' : 'features'}`}
                </Link>
              </div>
            );
          }
          const count = h === 'shipped' ? shippedCount : cut ? undefined : list.length;
          return (
            <Section name={name} count={count} open={!folds.includes(h)} onOpenChange={(o) => fold(h, o)} target={`horizon:${h}`}>
              <AllRows list={list} height={ROW_H} draw={(t) => <RoadmapRow key={t.id} t={t} p={p} needs={needs} />} />
              {h === 'shipped' && <ReadOn of={shelfParams(p.id, 'done', filters)} more={moreShipped} />}
            </Section>
          );
        };
        return (
          <Fragment key={h}>
            {/* where Now, Next and Later end, the open features' next rows come in */}
            {h === 'shipped' && <ReadOn of={listParams(p.id, filters)} more={more} />}
            {section()}
          </Fragment>
        );
      })}
    </>
  );
}

/** The track: how far the task is through the pipeline's stages; read out as the stage's name. */
function Track({ p, t }: { p: Pipeline; t: TaskItem }) {
  const { steps, at } = trackOf(p, t);
  const name = stageName(p, t);
  return (
    <span className="track" role="img" aria-label={name} title={name}>
      {Array.from({ length: steps }, (_, i) => (
        <i key={i} className={i < at ? 'is-done' : i === at ? 'is-on' : undefined} />
      ))}
    </span>
  );
}

/** A roadmap row (more.js roadmapRow): mark, title, the lock, the track, owner, date; "⋯" holds Requesters. */
function RoadmapRow({ t, p, needs }: { t: TaskItem; p: Pipeline; needs: ReadonlySet<string> | undefined }) {
  const requesters = useAction('tasks.openRequesters');
  const move = useAction('tasks.move');
  const locked = !!t.visibility && t.visibility !== 'public';
  const row = (
    <Row className="task rm" href={isPending(t) ? undefined : taskHref(p.id, t)} title={t.title} target={`task:${t.number ?? t.id}`}>
      <span className="row-mark">{waitsOnMe(t, needs) && <FlowMark />}</span>
      <span className="row-title">{t.title}</span>
      <span className="row-sub">
        <span className="row-pills">
          {locked && (
            <span className="rm-lock" title="Not public">
              <Icon name="lock" />
            </span>
          )}
        </span>
        <Track p={p} t={t} />
      </span>
      {t.owner_id ? <Face actor={t.owner_id} /> : <span className="av-gap" />}
      <span className="row-age">{t.due_at ? fmtDate(t.due_at) : ''}</span>
    </Row>
  );
  if (isPending(t)) return <div className="tk-item">{row}</div>;
  const items = [
    <MenuItem key="rq" icon="people" label="Requesters" onSelect={() => void requesters.run({ task: t.id })} />,
    ...(t.status === 'open'
      ? [
          <MenuRule key="rule" />,
          ...p.stages.map((s) => (
            <MenuItem key={s.id} label={s.name} on={s.id === t.stage_id} onSelect={() => s.id !== t.stage_id && void move.run({ task: t.id, to: s.id })} />
          )),
        ]
      : []),
  ];
  return (
    <div className="tk-item">
      <ContextMenu items={items}>{row}</ContextMenu>
      <Menu trigger={<IconButton icon="more" label="More" size="sm" className="tk-more" />}>{items}</Menu>
    </div>
  );
}
