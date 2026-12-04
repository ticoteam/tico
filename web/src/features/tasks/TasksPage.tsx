import { useQuery, useSuspenseQuery } from '@tanstack/react-query';
import { Link, useNavigate, useRouter, useRouterState } from '@tanstack/react-router';
import { lazy, Suspense, useEffect, useState, type KeyboardEvent, type MouseEvent } from 'react';
import { useAction } from '@/actions';
import { meQuery } from '@/data';
import { CardFix, lineFor, StatusLine, TaskSend } from '@/features/task/exports';
import { useFollow } from '@/live/follow';
import { Ago } from '@/kit/Ago';
import { Button } from '@/kit/Button';
import { announce, useDrag } from '@/kit/Drag';
import { Empty } from '@/kit/Empty';
import { FlowMark } from '@/kit/FlowMark';
import { Icon } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import { Menu, MenuItem, MenuRule, MenuSub } from '@/kit/Menu';
import { useCards } from '@/kit/Popover';
import { Pill } from '@/kit/Pill';
import { TaskRow } from '@/kit/Row';
import { ValueButton } from '@/kit/ValueButton';
import { Board, BoardColumn, faultHides, List, PageMore, ReadFault, Section, type PageTab } from '@/pagekinds';
import { usePref, writePref } from '@/prefs';
import { ArchivedSections, ShelfRows, useShelves } from './Archived';
import { BoardLog } from './BoardLog';
import { BoardFit } from './BoardFit';
import { Capped, CARD_H, COL_CAP, COL_SHOW, LIST_CAP, LIST_SHOW, moreText, PHONE_ROW_H, RowMore, ROW_H } from './capped';
import { FilterItems, FilterMenu } from './FilterMenu';
import { SelectBar, StageMenu } from './many';
import { forYouCount, useNeedsYou, yoursFirst } from './needs';
import { NeedsYouList } from './NeedsYouList';
import { landsIn, NewTask } from './NewTask';
const TasksEditorPanel = lazy(() => import('./PipelinePanels').then((m) => ({ default: m.TasksEditorPanel })));
import { Blocks, Face, isPending, markOf, Movable, StoppedMark, taskHref, waitsOnMe } from './parts';
import {
  flowQuery,
  isFiltered,
  listParams,
  loadMore,
  loadMoreOf,
  loadStageMore,
  pipelinesQuery,
  pipelineTasksQuery,
  refreshLoaded,
  shelfCountQuery,
  shelfTotal,
  shelfQuery,
  stageTasksParams,
  stageTasksQuery,
  STATUS_BACKSTOP_MS,
  stageCount,
  type Filters,
  type Pipeline,
  type Shelf,
  type Stage,
  type TaskListParams,
  type TaskItem,
} from './queries';
import { stripTitleTags } from '@/lib/titleTags';
import { filtersOf, LAST_PREF, NEW_TITLE, VIEW_PREF, type PipelinePill, type TasksSearch, type View } from './search';
import { StepSwipe } from './swipe';
import { Chips, TaskFind } from './TaskFind';
import './tasks.css';

const FOLD_PREF = 'tasks.fold.v1';

/** One pipeline's tasks: open ones as a board (stages are columns) or a list (stages are sections), or the archived ones. */
export function TasksPage({ pipeline, search }: { pipeline: string; search: TasksSearch }) {
  useFollow({ allTasks: true });
  const pipes = useSuspenseQuery(pipelinesQuery).data;
  const p = pipes.find((x) => x.id === pipeline);
  const [saved] = usePref<'board' | 'list'>(`${VIEW_PREF}:${pipeline}`, 'board');
  const view: View = search.view ?? saved;

  useEffect(() => {
    if (p) writePref(LAST_PREF, p.id);
  }, [p]);

  const head = { path: `/tasks/${pipeline}`, className: 'tasks-page' };
  if (view === 'archived') return <ArchivedPage pipeline={pipeline} p={p} pipes={pipes} search={search} head={head} />;
  return <OpenPage pipeline={pipeline} p={p} pipes={pipes} search={search} view={view} head={head} />;
}

interface PageProps {
  pipeline: string;
  p: Pipeline | undefined;
  pipes: readonly Pipeline[];
  search: TasksSearch;
  head: { path: string; className: string };
}

function OpenPage({ pipeline, p, pipes, search, view, head }: PageProps & { view: 'board' | 'list' }) {
  const filters = filtersOf(search);
  const read = useSuspenseQuery(pipelineTasksQuery(pipeline, filters));
  const hidden = faultHides(read);
  const tasks = read.data;
  useBackstop(listParams(pipeline, filters));
  const me = useQuery(meQuery).data?.id;
  const needs = useNeedsYou();
  const [folds, setFolds] = usePref<string[]>(`${FOLD_PREF}:${pipeline}`, []);
  const edit = useAction('tasks.editPipeline');
  const [fromPipeline, setFromPipeline] = useState(false);
  const [newIn, setNewIn] = useState<{ stage: string | null } | null>(null);
  // The head keeps only ＋ and "⋯": "⋯" › Search brings the search up (in the head, or under it on a phone).
  const cards = useCards();
  const [finding, setFinding] = useState(false);
  const [logOpen, setLogOpen] = useState(false);
  // Select: null while off; the picked task ids while on. Another pipeline starts with it off.
  const [picked, setPicked] = useState<{ pipeline: string; ids: ReadonlySet<string> } | null>(null);
  const picking = !hidden && picked?.pipeline === pipeline ? picked.ids : null;

  const rows = hidden ? [] : tasks.tasks;
  const filtered = isFiltered(filters);
  const cut = !hidden && !!tasks.next_after;
  // A stage's count is the server's (under the filters, past what was read); a read without counts has only its rows.
  const countOf = (stage: string, loaded: number) => hidden ? undefined : stageCount(tasks, stage, loaded) ?? (cut ? undefined : loaded);
  const onNew = () => setNewIn({ stage: null });
  // search's "New task" lands here with `new=1`: the box is up, and closing it takes the word out of the address
  const navigate = useNavigate();
  const router = useRouter();
  const composing = newIn ?? (search.new ? { stage: null } : null);
  // search's Add: the words searched for, in the step's state (tasks.compose)
  const typed = useRouterState({ select: (r) => (r.location.state as unknown as Record<string, unknown> | undefined)?.[NEW_TITLE] });
  const closeNew = () => {
    setNewIn(null);
    if (search.new) void navigate({ to: '.', search: ((prev: TasksSearch) => ({ ...prev, new: undefined })) as never, replace: true });
  };
  const setPanel = (panel: string | undefined, replace = true) => {
    void navigate({
      to: '.',
      search: ((prev: TasksSearch) => {
        const next = { ...prev };
        if (panel) next.panel = panel;
        else delete next.panel;
        return next;
      }) as never,
      replace,
    });
  };
  const stageCounts = new Map<string, number>();
  if (p) {
    const loadedByStage = new Map<string, number>();
    for (const t of rows) if (t.stage_id) loadedByStage.set(t.stage_id, (loadedByStage.get(t.stage_id) ?? 0) + 1);
    for (const s of p.stages) {
      const n = countOf(s.id, loadedByStage.get(s.id) ?? 0);
      if (n !== undefined) stageCounts.set(s.id, n);
    }
  }
  const editorPanel = search.panel ? (
    <Suspense fallback={null}>
      <TasksEditorPanel
        pipeline={pipeline}
        p={p}
        pipes={pipes}
        panel={search.panel}
        stageCounts={stageCounts}
        fromPipeline={fromPipeline && search.panel.startsWith('stage:')}
        onOpenPipeline={() => {
          const back = fromPipeline;
          setFromPipeline(false);
          if (back) router.history.back();
          else setPanel('pipeline');
        }}
        onOpenStage={(sid, pushed) => {
          setFromPipeline(!!pushed);
          setPanel(`stage:${sid}`, !pushed);
        }}
        onClose={() => {
          setFromPipeline(false);
          setPanel(undefined);
        }}
      />
    </Suspense>
  ) : undefined;

  const pills = usePills(pipeline, p, search, filters, rows, countOf);
  // For you lists what waits on you here, whatever the filters: it has no search or filter to set
  const forYou = typeof pills.on === 'object' && 'pill' in pills.on && pills.on.pill === 'for-you';
  // One line: "Tasks › <pipeline>", the pipeline's name the pick to another; then only ＋ and "⋯", which holds the rest.
  const page = {
    ...head,
    title: p?.name ?? 'Tasks',
    crumb: p ? <PipelinePick pipelines={pipes} current={p} /> : true,
    tabs: pills.tabs,
    search: !forYou && (finding || search.q) ? <TaskFind search={search} focus={finding || cards} /> : undefined,
    actions: <IconButton icon="plus" label="New task" onClick={onNew} data-target="tasks:new" data-phone="" />,
    more: p && (
      <MoreMenu
        p={p}
        pipes={pipes}
        onSelect={() => setPicked({ pipeline, ids: new Set() })}
        onLog={() => setLogOpen(true)}
        view={view}
        search={search}
        onFind={forYou ? undefined : () => setFinding(true)}
      />
    ),
    state: p ? ('ready' as const) : ('empty' as const),
    empty: { title: 'No such pipeline', action: <Link to="/tasks">Open Tasks</Link> },
    filter:
      picking && p ? (
        <SelectBar p={p} ids={[...picking]} onDone={() => setPicked(null)} />
      ) : forYou ? undefined : (
        <Chips search={search} />
      ),
    panel: editorPanel,
  };
  const toggle = picking
    ? (id: string) => {
        const next = new Set(picking);
        if (!next.delete(id)) next.add(id);
        setPicked({ pipeline, ids: next });
      }
    : undefined;
  const fold = (id: string, open: boolean) => setFolds(open ? folds.filter((x) => x !== id) : [...folds, id]);
  const more = cut ? () => void loadMore(pipeline, filters) : undefined;
  const moreStage = (stage: string) => void loadStageMore(pipeline, stage, filters);
  const stageAfter = tasks.stageAfter;
  const body: BodyProps | null = p
    ? {
        p,
        rows,
        me,
        needs,
        folds,
        fold,
        more,
        moreStage,
        stageAfter,
        cut,
        countOf,
        picking,
        toggle,
        onNew: (stage) => setNewIn({ stage }),
        onEdit: (stage) => {
          setFromPipeline(false);
          void edit.run({ pipeline, ...(stage ? { stage } : {}) });
        },
      }
    : null;
  const bare = body && !body.rows.length && !filtered && <Bare p={body.p} board={view === 'board'} onNew={onNew} onEdit={body.onEdit} />;

  return (
    <>
      {pills.on !== 'all' && body ? (
        // a pill is one list, whichever view All has: its rows, no section head, its count in the pill
        <List {...page} sections={<PillRows on={pills.on} body={body} filters={filters} />} />
      ) : hidden ? (
        <List {...page} sections={<ReadFault what="Tasks" reads={[read]} />} />
      ) : view === 'board' ? (
        <Board {...page} columns={bare || (body ? <Columns {...body} /> : null)} />
      ) : (
        <List {...page} sections={bare || (body ? <Sections {...body} edit={p?.mayChange} /> : null)} />
      )}
      {p && <BoardLog p={p} open={logOpen} onOpenChange={setLogOpen} />}
      {composing && (
        <NewTask
          open
          onOpenChange={(o) => !o && closeNew()}
          pipelines={pipes}
          pipeline={pipeline}
          stage={composing.stage}
          owner={filters.owner ?? null}
          // as saved: in this pipeline, under these filters, its stage not drawn shut
          shows={(t) => landsIn(pipeline, filters, t, folds)}
          initialTitle={!newIn && typeof typed === 'string' ? typed : ''}
        />
      )}
    </>
  );
}

function ArchivedPage({ pipeline, p, pipes, search, head }: PageProps) {
  const filters: Filters = filtersOf(search);
  const shelves = useShelves(pipeline, filters);
  const edit = useAction('tasks.editPipeline');
  const navigate = useNavigate();
  const router = useRouter();
  const [fromPipeline, setFromPipeline] = useState(false);
  const empty = !p || (Object.values(shelves).every((read) => !faultHides(read) && !read.data.tasks.length) && !isFiltered(filters));
  const [finding, setFinding] = useState(false);
  const setPanel = (panel: string | undefined, replace = true) => {
    void navigate({
      to: '.',
      search: ((prev: TasksSearch) => {
        const next = { ...prev };
        if (panel) next.panel = panel;
        else delete next.panel;
        return next;
      }) as never,
      replace,
    });
  };
  const editorPanel = search.panel ? (
    <Suspense fallback={null}>
      <TasksEditorPanel
        pipeline={pipeline}
        p={p}
        pipes={pipes}
        panel={search.panel}
        fromPipeline={fromPipeline && search.panel.startsWith('stage:')}
        onOpenPipeline={() => {
          const back = fromPipeline;
          setFromPipeline(false);
          if (back) router.history.back();
          else setPanel('pipeline');
        }}
        onOpenStage={(sid, pushed) => {
          setFromPipeline(!!pushed);
          setPanel(`stage:${sid}`, !pushed);
        }}
        onClose={() => {
          setFromPipeline(false);
          setPanel(undefined);
        }}
      />
    </Suspense>
  ) : undefined;
  return (
    <List
      {...head}
      // one crumb line, "<pipeline> › Archived", the pipeline the way back to its open tasks; then Filter and "⋯"
      title="Archived"
      crumb
      crumbUp={p && { label: p.name, to: `/tasks/${encodeURIComponent(p.id)}` }}
      search={finding || search.q ? <TaskFind search={search} focus={finding} /> : undefined}
      actions={<ArchivedActions search={search} />}
      panel={editorPanel}
      // "⋯" stays last in the head (list.js archived): Search, then the pipeline's own verb, for whoever may change it
      more={
        <PageMore target="tasks:more">
          <MenuItem icon="search" label="Search" onSelect={() => setFinding(true)} />
          {p?.mayChange && <MenuItem icon="edit" label="Edit pipeline" onSelect={() => void edit.run({ pipeline: p.id })} />}
        </PageMore>
      }
      state={empty ? 'empty' : 'ready'}
      empty={{ title: p ? `Nothing archived in ${p.name}` : 'No such pipeline' }}
      filter={<Chips search={search} />}
      sections={p ? <ArchivedSections p={p} filters={filters} shelves={shelves} /> : null}
    />
  );
}

/* ---------------------------------------------------------------- the pills */

/** The pill a pipeline has open: All (its stages, as the board or the list), what waits on you there, one stage, or a
    shelf. */
type PillOn = 'all' | { pill: PipelinePill } | { stage: Stage };

/** The shelves' pills: Snoozed and Closed only while they hold a task (or are open), Done always. */
const SHELF_PILLS: readonly { shelf: Shelf; label: string; always: boolean }[] = [
  { shelf: 'snoozed', label: 'Snoozed', always: false },
  { shelf: 'done', label: 'Done', always: true },
  { shelf: 'closed', label: 'Closed', always: false },
];

/**
 * A pipeline's pills: All · For you · each stage that has tasks · Snoozed · Done · Closed. Each counts the rows of its
 * own list: All and a stage the open tasks under the filters (the server's count), For you one row per item that waits
 * on the person on this pipeline (the same rows its list draws), a shelf the server's total while it is not open and its
 * list's own once it is. Snoozed here is the pipeline's snoozed tasks, never the asks the person snoozed (Tasks' own
 * Snoozed). A pill keeps the address's filters and view.
 */
function usePills(pipeline: string, p: Pipeline | undefined, search: TasksSearch, filters: Filters, rows: readonly TaskItem[], countOf: BodyProps['countOf']) {
  const flow = useQuery(flowQuery).data;
  const stage = search.stage ? p?.stages.find((s) => s.id === search.stage) : undefined;
  const on: PillOn = search.pill ? { pill: search.pill } : stage ? { stage } : 'all';
  const openShelf = typeof on === 'object' && 'pill' in on && on.pill !== 'for-you' ? on.pill : null;
  const probes = {
    snoozed: useQuery({ ...shelfCountQuery(pipeline, 'snoozed', filters), enabled: !!p && openShelf !== 'snoozed' }).data,
    done: useQuery({ ...shelfCountQuery(pipeline, 'done', filters), enabled: !!p && openShelf !== 'done' }).data,
    closed: useQuery({ ...shelfCountQuery(pipeline, 'closed', filters), enabled: !!p && openShelf !== 'closed' }).data,
  };
  const open = useQuery({ ...shelfQuery(pipeline, openShelf ?? 'done', filters), enabled: !!p && !!openShelf });
  // the open stage's own read (StageRows): its count is that read's, the same selection as its rows
  const stageRead = useQuery({ ...stageTasksQuery(pipeline, stage?.id ?? '', filters), enabled: !!p && !!stage });
  const staged = stageRead.data;
  if (!p) return { on: 'all' as const, tabs: undefined };
  const to = `/tasks/${encodeURIComponent(pipeline)}`;
  // the address's filters and view go with every pill
  const keep: Record<string, string> = {};
  for (const [k, v] of Object.entries({ ...filtersOf(search), view: search.view })) if (v !== undefined && v !== '') keep[k] = String(v);
  const loaded = new Map<string, number>();
  for (const t of rows) if (t.stage_id) loaded.set(t.stage_id, (loaded.get(t.stage_id) ?? 0) + 1);
  const stageCounts = p.stages.map((s) => countOf(s.id, loaded.get(s.id) ?? 0));
  const all = stageCounts.every((n) => n !== undefined) ? stageCounts.reduce<number>((a, n) => a + (n ?? 0), 0) : undefined;
  const isOn = (pill: PipelinePill) => typeof on === 'object' && 'pill' in on && on.pill === pill;
  const shown = (n: number | undefined) => (n ? n : undefined);
  const tabs: PageTab[] = [
    { label: 'All', to, search: keep, on: on === 'all', count: shown(all), target: 'tasks:all' },
    { label: 'For you', to, search: { ...keep, pill: 'for-you' }, on: isOn('for-you'), count: flow ? shown(forYouCount(flow, p.id)) : undefined, target: 'tasks:for-you' },
    ...p.stages.flatMap((s, i) => {
      const here = typeof on === 'object' && 'stage' in on && on.stage.id === s.id;
      const own = here && staged ? (stageCount(staged, s.id, staged.tasks.length) ?? (staged.next_after ? undefined : staged.tasks.length)) : undefined;
      const n = here && faultHides(stageRead) ? undefined : own ?? stageCounts[i] ?? loaded.get(s.id) ?? 0;
      return (n ?? 0) > 0 || here ? [{ label: s.name, to, search: { ...keep, stage: s.id }, on: here, count: shown(n), target: `stage:${s.id}` }] : [];
    }),
    ...SHELF_PILLS.flatMap(({ shelf, label, always }) => {
      const n = openShelf === shelf ? (faultHides(open) ? undefined : shelfTotal(open.data)) : probes[shelf];
      return always || (n ?? 0) > 0 || isOn(shelf) ? [{ label, to, search: { ...keep, pill: shelf }, on: isOn(shelf), count: shown(n), target: `tasks:${shelf}` }] : [];
    }),
  ];
  return { on, tabs };
}

/** The open pill's list (not All): what waits on you here, one stage's rows, or a shelf's. */
function PillRows({ on, body, filters }: { on: Exclude<PillOn, 'all'>; body: BodyProps; filters: Filters }) {
  const flow = useQuery(flowQuery);
  if ('stage' in on) return <StageRows {...body} stage={on.stage} filters={filters} />;
  if (on.pill !== 'for-you') return <ShelfRows p={body.p} filters={filters} shelf={on.pill} />;
  if (flow.data) return <NeedsYouList sorting={false} pipeline={body.p.id} none={<p className="flow-shelf-state">Nothing in {body.p.name} waits on you</p>} />;
  return <p className="flow-shelf-state" role="status">Loading</p>;
}

/* ---------------------------------------------------------------- the head */

function PipelinePick({ pipelines, current }: { pipelines: readonly Pipeline[]; current: Pipeline }) {
  const open = useAction('tasks.open');
  return (
    <Menu
      align="start"
      trigger={
        <ValueButton look="scope" data-target="tasks:pipeline">
          {current.name}
        </ValueButton>
      }
    >
      {pipelines.map((x) => (
        <MenuItem key={x.id} label={x.name} on={x.id === current.id} onSelect={() => void open.run({ pipeline: x.id })} />
      ))}
    </Menu>
  );
}

/** A stage's name as a box in its head (the stage menu's Rename): Enter saves the new name, Esc or leaving it keeps the
    old one. Only the name changes; the stage keeps its id, so its tasks stay in it. */
function RenameBox({ p, stage, onDone }: { p: Pipeline; stage: Stage; onDone: () => void }) {
  const rename = useAction('tasks.renameStage');
  const [name, setName] = useState(stage.name);
  // The name as it was when the box opened: a later read of the board must not make a stale edit look current.
  const [from] = useState(stage.name);
  const onKeyDown = (e: KeyboardEvent<HTMLInputElement>) => {
    // Enter or Esc that confirms an input method's candidate belongs to it, not to the rename.
    if (e.nativeEvent.isComposing) return;
    if (e.key === 'Escape') {
      e.preventDefault();
      onDone();
    } else if (e.key === 'Enter') {
      e.preventDefault();
      const next = name.trim();
      onDone();
      if (next && next !== from) void rename.run({ pipeline: p.id, stage: stage.id, from, name: next });
    }
  };
  return (
    <input
      className="stage-rename"
      aria-label="Stage name"
      value={name}
      maxLength={80}
      autoFocus
      onChange={(e) => setName(e.target.value)}
      onKeyDown={onKeyDown}
      onBlur={onDone}
    />
  );
}

/** The page's "⋯" (list.js moreItems), since the head keeps only ＋ and "⋯": Search and Filter (not on For you), the
    other view, then Archived, Select, Log (what changed on the board), then Edit
    pipeline, and New pipeline (not drawn in the mock; quiet here) for whoever may make one: the company's owner, or who
    may change every pipeline (an Admin). */
function MoreMenu({
  p,
  pipes,
  onSelect,
  onLog,
  view,
  search,
  onFind,
}: {
  p: Pipeline;
  pipes: readonly Pipeline[];
  onSelect: () => void;
  onLog: () => void;
  view: 'board' | 'list';
  search: TasksSearch;
  /** Search and Filter, where the open list takes them (not For you). */
  onFind?: () => void;
}) {
  const setView = useAction('tasks.setView');
  const edit = useAction('tasks.editPipeline');
  const make = useAction('tasks.newPipeline');
  const owner = useQuery(meQuery).data?.role === 'owner';
  const mayMake = owner || (pipes.length > 0 && pipes.every((x) => x.mayChange));
  return (
    <PageMore target="tasks:more">
      {onFind && (
        <>
          <MenuItem icon="search" label="Search" onSelect={onFind} />
          <MenuSub icon="filter" label="Filter">
            <FilterItems filters={search} />
          </MenuSub>
        </>
      )}
      {view === 'list' ? (
        <MenuItem icon="columns" label="Columns" onSelect={() => void setView.run({ pipeline: p.id, view: 'board' })} />
      ) : (
        <MenuItem icon="list" label="List" onSelect={() => void setView.run({ pipeline: p.id, view: 'list' })} />
      )}
      <MenuRule />
      <MenuItem icon="archive" label="Archived" onSelect={() => void setView.run({ pipeline: p.id, view: 'archived' })} />
      <MenuItem icon="square" label="Select" onSelect={onSelect} />
      <MenuItem icon="clock" label="Log" onSelect={onLog} />
      {(p.mayChange || mayMake) && <MenuRule />}
      {p.mayChange && <MenuItem icon="edit" label="Edit pipeline" onSelect={() => void edit.run({ pipeline: p.id })} />}
      {mayMake && <MenuItem icon="plus" label="New pipeline" onSelect={() => void make.run({ pipeline: p.id })} />}
    </PageMore>
  );
}

/** Archived's head keeps its filter, the one control that acts on the shelves. */
function ArchivedActions({ search }: { search: TasksSearch }) {
  return <FilterMenu filters={search} phone />;
}

/** While the board is on screen, its loaded rows are read again every few minutes in place (`refreshLoaded`): the
    stream sends each status line as it changes, and this heals one it missed. */
function useBackstop(params: TaskListParams) {
  const key = JSON.stringify(params);
  useEffect(() => {
    const at = JSON.parse(key) as TaskListParams;
    const timer = setInterval(() => {
      if (!document.hidden) void refreshLoaded(at).catch(() => undefined);
    }, STATUS_BACKSTOP_MS);
    return () => clearInterval(timer);
  }, [key]);
}

/* ---------------------------------------------------------------- the body */

interface BodyProps {
  p: Pipeline;
  rows: readonly TaskItem[];
  me: string | undefined;
  /** The tasks Needs you names: the Dot's one meaning. */
  needs: ReadonlySet<string> | undefined;
  folds: readonly string[];
  fold: (stage: string, open: boolean) => void;
  /** Read the next page; only while the server has one. */
  more: (() => void) | undefined;
  /** Read remaining rows for one truncated stage. */
  moreStage: (stage: string) => void;
  /** Per-stage continuation cursors returned after loading more for a stage. */
  stageAfter?: Record<string, string | null>;
  /** The server holds more than was read. */
  cut: boolean;
  /** A stage's count: what was read when that is all, else the Floor's, else none. */
  countOf: (stage: string, loaded: number) => number | undefined;
  /** Select is on: the picked ids. A click picks instead of opening. */
  picking: ReadonlySet<string> | null;
  toggle: ((id: string) => void) | undefined;
  onNew: (stage: string) => void;
  onEdit: (stage?: string) => void;
}

function byStage(stages: readonly Stage[], rows: readonly TaskItem[]) {
  const out = new Map<string, TaskItem[]>(stages.map((s) => [s.id, []]));
  for (const t of rows) if (t.stage_id) out.get(t.stage_id)?.push(t);
  return out;
}

/* Shown order only (yoursFirst): what waits on you leads its stage, so a long stage never hides it below the cap. Bulk
   moves keep the stage's own order. */

/** In Select, the box in the mark's place. */
const Pick = ({ on }: { on: boolean }) => (
  <span className={on ? 'check is-on' : 'check'} aria-hidden="true">
    <span className="check-box">
      <Icon name="check" />
    </span>
  </span>
);

const picker = (toggle: BodyProps['toggle'], id: string) =>
  toggle &&
  ((e: MouseEvent) => {
    e.preventDefault();
    toggle(id);
  });

function Card({ t, p, me, waits, picked, onPick }: { t: TaskItem; p: Pipeline; me: string | undefined; waits: boolean; picked?: boolean; onPick?: (e: MouseEvent) => void }) {
  // The card's status line in the mark's place (Starting, Up next, Working, Needs you, Paused · Fix); Select's box while
  // picking. Needs you is Needs you's own answer, not the turn's.
  const line = !onPick && lineFor(t, me, waits);
  const inner = (
    <>
      <span className="card-title">{stripTitleTags(t.title)}</span>
      <span className="card-foot">
        {(onPick || line || t.stuck || t.blocks?.length || t.email_send || t.reconcile) && (
          <span className="card-marks">
            {onPick ? (
              <Pick on={!!picked} />
            ) : (
              <>
                {line && <StatusLine t={t} me={me} waits={waits} inLink />}
                {t.stuck && <StoppedMark />}
              </>
            )}
            {/* Paid shots to reconcile (backend/paid_renders.py): their own mark, apart from the turn and status line. */}
            {t.reconcile && <Pill>{t.reconcile.line}</Pill>}
            <Blocks t={t} />
            <TaskSend send={t.email_send} />
          </span>
        )}
        <span className="card-end">
          <Face actor={t.owner_id} />
          <Ago at={t.stage_since ?? t.updated_at} className="row-age" />
        </span>
      </span>
    </>
  );
  if (isPending(t))
    return (
      <div className="card" title={t.title}>
        {inner}
      </div>
    );
  return (
    <Link
      className={picked ? 'card is-selected' : 'card'}
      to="/tasks/$pipeline/$task"
      params={{ pipeline: p.id, task: String(t.number ?? t.id) }}
      title={t.title}
      data-target={`task:${t.number ?? t.id}`}
      aria-pressed={onPick ? !!picked : undefined}
      onClick={onPick}
      // opened from its board, its list is the board's pipeline
      data-list={p.id}
      // the card's wrapper drags it, not the link (while picking nothing drags)
      draggable={picked === undefined ? false : undefined}
    >
      {inner}
    </Link>
  );
}

/** Where a board card lands: a stage's column. */
const COLUMN = '.col[data-target^="stage:"]';

function Columns({ p, rows, me, needs, folds, fold, more, moreStage, stageAfter, cut, countOf, picking, toggle, onEdit }: BodyProps) {
  const move = useAction('tasks.move');
  const [renaming, setRenaming] = useState<string | null>(null);
  // Dragging only moves: a card let go over another stage's column moves there.
  const drag = useDrag({
    zones: COLUMN,
    controls: '.tk-more',
    drop: (zone, card) => {
      if (zone.contains(card)) return;
      const task = card.getAttribute('data-task') ?? '';
      const to = zone.getAttribute('data-target')?.slice('stage:'.length) ?? '';
      const name = p.stages.find((s) => s.id === to)?.name;
      void move.run({ task, to }).then((r) => r.ok && announce(`${r.did} to ${name}`));
    },
  });
  const groups = byStage(p.stages, rows);
  // what the fit counts: each column's cards, its fold and what of it waits on you (the arrows say so when it lies past
  // the edge), so Needs you read late or changed fits the board again
  const shape = p.stages
    .map((s) => {
      const list = groups.get(s.id) ?? [];
      return `${s.id}:${list.length}:${folds.includes(s.id) ? 1 : 0}:${list.filter((t) => waitsOnMe(t, needs)).length}`;
    })
    .join(',');
  return (
    <>
      {p.stages.map((s) => {
        const list = groups.get(s.id) ?? [];
        const total = countOf(s.id, list.length);
        const stageTruncated = Boolean(stageAfter?.[s.id]) || (stageAfter?.[s.id] !== null && total !== undefined && list.length < total);
        const stageCut = stageTruncated || cut;
        const stageMore = stageTruncated ? () => moreStage(s.id) : more;
        const waits = list.filter((t) => waitsOnMe(t, needs)).length;
        const folded = !list.length || folds.includes(s.id);
        return (
          <BoardColumn
            key={s.id}
            name={s.name}
            count={total}
            folded={folded}
            onToggle={list.length ? () => fold(s.id, folded) : stageTruncated ? () => moreStage(s.id) : undefined}
            target={`stage:${s.id}`}
            editing={renaming === s.id ? <RenameBox p={p} stage={s} onDone={() => setRenaming(null)} /> : undefined}
            menu={
              !picking &&
              (p.mayChange || list.length > 0) && (
                <StageMenu
                  p={p}
                  stage={s}
                  ids={list.filter((t) => !isPending(t)).map((t) => t.id)}
                  onEdit={p.mayChange ? () => onEdit(s.id) : undefined}
                  onRename={p.mayChange ? () => setRenaming(s.id) : undefined}
                />
              )
            }
            waits={
              waits > 0 && (
                <span className="col-flow" title={`${waits} wait${waits === 1 ? 's' : ''} on you`}>
                  <FlowMark />
                  <b>{waits}</b>
                </span>
              )
            }
          >
            <Capped
              list={yoursFirst(list, needs)}
              cap={COL_CAP}
              show={COL_SHOW}
              more={stageMore}
              height={CARD_H}
              measure
              draw={(t) => (
                <Movable
                  key={t.id}
                  task={t}
                  stages={p.stages}
                  wrap={picking ? undefined : { 'data-task': t.id, ref: drag }}
                  after={!picking && <CardFix t={t} me={me} />}
                >
                  <Card t={t} p={p} me={me} waits={waitsOnMe(t, needs)} picked={picking?.has(t.id)} onPick={picker(toggle, t.id)} />
                </Movable>
              )}
              moreRow={(n, open) => (
                <button key="more" className="col-more" type="button" onClick={open}>
                  {moreText(n, stageCut)}
                </button>
              )}
            />
          </BoardColumn>
        );
      })}
      <BoardFit shape={shape} />
    </>
  );
}

function Sections({ p, rows, needs, folds, fold, more, moreStage, stageAfter, cut, countOf, picking, toggle, onNew, onEdit, edit }: BodyProps & { edit?: boolean }) {
  const cards = useCards();
  const [renaming, setRenaming] = useState<string | null>(null);
  const groups = byStage(p.stages, rows);
  const none = p.stages.filter((s) => !groups.get(s.id)?.length);
  return (
    <>
      {p.stages
        .filter((s) => groups.get(s.id)?.length)
        .map((s) => {
          const list = groups.get(s.id) ?? [];
          const total = countOf(s.id, list.length);
          const stageTruncated = Boolean(stageAfter?.[s.id]) || (stageAfter?.[s.id] !== null && total !== undefined && list.length < total);
          const stageCut = stageTruncated || cut;
          const stageMore = stageTruncated ? () => moreStage(s.id) : more;
          return (
            <Section
              key={s.id}
              name={s.name}
              editing={renaming === s.id ? <RenameBox p={p} stage={s} onDone={() => setRenaming(null)} /> : undefined}
              count={total}
              open={!folds.includes(s.id)}
              onOpenChange={(o) => fold(s.id, o)}
              target={`stage:${s.id}`}
              actions={
                <>
                  <IconButton icon="plus" label={`New task in ${s.name}`} size="sm" className="ib-ghost" onClick={() => onNew(s.id)} />
                  <StageMenu
                    p={p}
                    stage={s}
                    ids={list.filter((t) => !isPending(t)).map((t) => t.id)}
                    onEdit={edit ? () => onEdit(s.id) : undefined}
                    onRename={edit ? () => setRenaming(s.id) : undefined}
                  />
                </>
              }
            >
              <Capped
                list={yoursFirst(list, needs)}
                cap={LIST_CAP}
                show={LIST_SHOW}
                more={stageMore}
                height={cards ? PHONE_ROW_H : ROW_H}
                measure={cards}
                draw={(t) => <ListRow key={t.id} t={t} p={p} needs={needs} picking={picking} toggle={toggle} />}
                moreRow={(n, open) => <RowMore key="more" n={n} cut={stageCut} onClick={open} />}
              />
            </Section>
          );
        })}
      <StageLine stages={none} countOf={countOf} p={p} onEdit={edit ? onEdit : undefined} />
    </>
  );
}

/** A task's row in the list: its mark (the Dot, or Select's box while picking), title, the card's pills (paid
    shots to reconcile, Blocks), owner and age. */
function ListRow({ t, p, needs, picking, toggle }: { t: TaskItem } & Pick<BodyProps, 'p' | 'needs' | 'picking' | 'toggle'>) {
  return (
    <Movable task={t} stages={p.stages}>
      <TaskRow
        title={t.title}
        href={isPending(t) ? undefined : taskHref(p.id, t)}
        target={`task:${t.number ?? t.id}`}
        mark={picking ? <Pick on={picking.has(t.id)} /> : markOf(t, needs)}
        selected={picking?.has(t.id)}
        aria-pressed={picking ? picking.has(t.id) : undefined}
        onClick={picker(toggle, t.id)}
        // opened from its board, as its card is
        data-list={p.id}
        pills={
          <>
            {t.reconcile && <Pill>{t.reconcile.line}</Pill>}
            <Blocks t={t} />
          </>
        }
        avatar={<Face actor={t.owner_id} />}
        at={t.stage_since ?? t.updated_at}
      />
    </Movable>
  );
}

/** One stage's pill: its own read of the stage (`?stage=`, paged on its own, so a stage whose tasks lie past the
    pipeline's first page still lists them), what waits on you first, with no section head. */
function StageRows({ p, needs, picking, toggle, stage, filters }: BodyProps & { stage: Stage; filters: Filters }) {
  const cards = useCards();
  const read = useQuery(stageTasksQuery(p.id, stage.id, filters));
  if (read.isPending) return <p className="flow-shelf-state" role="status">Loading</p>;
  if (faultHides(read) || !read.data)
    return (
      <p className="flow-shelf-state">
        <ReadFault what={stage.name} reads={[read]} inline />
      </p>
    );
  const list = read.data.tasks.filter((t) => t.stage_id === stage.id);
  const cut = !!read.data.next_after;
  const more = cut ? () => void loadMoreOf(stageTasksParams(p.id, stage.id, filters)) : undefined;
  if (!list.length) return <p className="flow-shelf-state">Nothing in {stage.name}</p>;
  return (
    <Capped
      list={yoursFirst(list, needs)}
      cap={LIST_CAP}
      show={LIST_SHOW}
      more={more}
      height={cards ? PHONE_ROW_H : ROW_H}
      measure={cards}
      // one stage's pill swipes its rows on and back (swipe.tsx), never while Select is on
      draw={(t) => (
        <StepSwipe key={t.id} t={t} p={p} off={!!picking}>
          <ListRow t={t} p={p} needs={needs} picking={picking} toggle={toggle} />
        </StepSwipe>
      )}
      moreRow={(n, open) => <RowMore key="more" n={n} cut={cut} onClick={open} />}
    />
  );
}

/** Stages with no loaded rows: their names folded on one line under the list. Whoever may change the board (`onEdit`)
    gets each one's menu, Rename and Edit stage, as a stage with tasks has. */
function StageLine({ p, stages, countOf, onEdit }: { p: Pipeline; stages: readonly Stage[]; countOf?: BodyProps['countOf']; onEdit?: (stage?: string) => void }) {
  const [renaming, setRenaming] = useState<string | null>(null);
  if (!stages.length) return null;
  return (
    <div className="stage-line">
      {stages.map((s) => (
        <h2 key={s.id} className="sec-name" data-target={`stage:${s.id}`}>
          {renaming === s.id ? (
            <RenameBox p={p} stage={s} onDone={() => setRenaming(null)} />
          ) : (
            <span className="sec-fold">
              <span>{s.name}</span>
              <span className="stage-n">{countOf ? countOf(s.id, 0) : 0}</span>
            </span>
          )}
          {onEdit && <StageMenu p={p} stage={s} ids={[]} onEdit={() => onEdit(s.id)} onRename={() => setRenaming(s.id)} />}
        </h2>
      ))}
    </div>
  );
}

/** Nothing in the pipeline: its stages stay (the board's heads, the list's folded line), with one line and New task
    (list.js listBody, boardBody). */
function Bare({ p, board, onNew, onEdit }: { p: Pipeline; board: boolean; onNew: () => void; onEdit: (stage?: string) => void }) {
  const [renaming, setRenaming] = useState<string | null>(null);
  const empty = (
    <Empty title={`Nothing in ${p.name}`}>
      <Button icon="plus" onClick={onNew}>
        New task
      </Button>
    </Empty>
  );
  if (!board)
    return (
      <>
        {empty}
        <StageLine p={p} stages={p.stages} onEdit={p.mayChange ? onEdit : undefined} />
      </>
    );
  return (
    <>
      <div className="tk-heads">
        {p.stages.map((s) => (
          <BoardColumn
            key={s.id}
            name={s.name}
            target={`stage:${s.id}`}
            editing={renaming === s.id ? <RenameBox p={p} stage={s} onDone={() => setRenaming(null)} /> : undefined}
            menu={p.mayChange && <StageMenu p={p} stage={s} ids={[]} onEdit={() => onEdit(s.id)} onRename={() => setRenaming(s.id)} />}
          />
        ))}
      </div>
      {empty}
    </>
  );
}
