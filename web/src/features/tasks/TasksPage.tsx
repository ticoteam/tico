import { useQuery, useSuspenseQuery } from '@tanstack/react-query';
import { Link, useNavigate, useRouter, useRouterState } from '@tanstack/react-router';
import { Suspense, useEffect, useState, type KeyboardEvent, type MouseEvent } from 'react';
import { lazyRetry } from '@/kit/lazyRetry';
import { useAction } from '@/actions';
import { meQuery } from '@/data';
import { lineFor, TaskSend } from '@/features/task/exports';
import { useFollow } from '@/live/follow';
import { Ago } from '@/kit/Ago';
import { Button } from '@/kit/Button';
import { announce, useDrag } from '@/kit/Drag';
import { Empty } from '@/kit/Empty';
import { FlowMark } from '@/kit/FlowMark';
import { Icon } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import { isComposing } from '@/lib/keyboard';
import { MenuItem, MenuRule } from '@/kit/Menu';
import { useCards } from '@/kit/Popover';
import { Pill } from '@/kit/Pill';
import { TaskRow } from '@/kit/Row';
import { Board, BoardColumn, faultHides, List, PageMore, ReadFault, Section } from '@/pagekinds';
import { usePref, writePref } from '@/prefs';
import { ArchivedSections, ShelfColumn, ShelfSection, shelfRows, SnoozedFold, useShelves } from './Archived';
import { BoardLog } from './BoardLog';
import { BoardFit } from './BoardFit';
import { AllRows, CARD_H, PHONE_ROW_H, ReadOn, ROW_H } from './capped';
import { FilterMenu } from './FilterMenu';
import { SelectBar, StageMenu } from './many';
import { useNeedsYou, yoursFirst } from './needs';
import { landsIn, NewTask } from './NewTask';
const TasksEditorPanel = lazyRetry(() => import('./PipelinePanels').then((m) => ({ default: m.TasksEditorPanel })));

/** The editor's place while its code loads, so the board beside it is drawn once, at the width it keeps. No Panel of its
    own: that would take the focus, and the editor could not give it back to what opened it. */
function EditorFrame({ panel, p, onClose }: { panel: string; p: Pipeline | undefined; onClose: () => void }) {
  const stage = panel.startsWith('stage:') ? p?.stages.find((s) => `stage:${s.id}` === panel)?.name : undefined;
  const cards = useCards();
  return (
    <aside className="pane side pnl" aria-busy="true">
      <header className="side-head">
        {cards && (
          <button type="button" className="ib back pk-back" aria-label="Back" title="Back" onClick={onClose}>
            <Icon name="chevron" className="flip" />
          </button>
        )}
        <b>{panel === 'new-pipeline' ? 'New pipeline' : (stage ?? p?.name ?? 'Pipeline')}</b>
        <span className="grow" />
        {!cards && <IconButton icon="close" label="Close" quiet onClick={onClose} />}
      </header>
    </aside>
  );
}
import { Blocks, Faces, isPending, markOf, Movable, StoppedMark, taskHref, waitsOnMe, workingOn } from './parts';
import { PipelinePick } from './PipelinePick';
import {
  isFiltered,
  listParams,
  loadMore,
  loadMoreOf,
  loadStageMore,
  pipelinesQuery,
  pipelineTasksQuery,
  refreshLoaded,
  shelfCountQuery,
  shelfParams,
  shelfQuery,
  shelfStageCountsQuery,
  STATUS_BACKSTOP_MS,
  stageCount,
  type Filters,
  type Pipeline,
  type Stage,
  type TaskListParams,
  type TaskItem,
} from './queries';
import { stripTitleTags } from '@/lib/titleTags';
import { filtersOf, LAST_PREF, NEW_TITLE, VIEW_PREF, type TasksSearch, type View } from './search';
import { StepSwipe, tomorrowMorning } from './swipe';
import { Chips, TaskFind } from './TaskFind';
import './pending.css';
import './tasks.css';
import { closingKeyboard } from '@/lib/keyboard';

const FOLD_PREF = 'tasks.fold.v1';
/** `tico-next:tasks.open.v1:<pipeline>`: what of the board is drawn open past its stages, all shut until opened: Done and
    Closed (`done`, `closed`), and each stage's Snoozed (`snoozed:<stage>`). */
const OPEN_PREF = 'tasks.open.v1';
const SNOOZED = 'snoozed:';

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
  const [opens, setOpens] = usePref<string[]>(`${OPEN_PREF}:${pipeline}`, []);
  // Defer fetching the full snoozed shelf until a Snoozed fold is actually opened; keep the 1-row stage counts
  // query for the badge while every Snoozed fold stays closed.
  const snoozedOpen = opens.some((id) => id.startsWith(SNOOZED));
  const snoozedCounts = useQuery({ ...shelfStageCountsQuery(pipeline, 'snoozed', filters), enabled: !!p && !snoozedOpen }).data;
  const snoozedRead = useQuery({ ...shelfQuery(pipeline, 'snoozed', filters), enabled: !!p && snoozedOpen });
  const edit = useAction('tasks.editPipeline');
  const [fromPipeline, setFromPipeline] = useState(false);
  const [newIn, setNewIn] = useState<{ stage: string | null } | null>(null);
  // The head: Find, Filter, ＋ and "⋯". On a phone Find is a button that brings the field up under the head.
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
    <Suspense fallback={<EditorFrame panel={search.panel} p={p} onClose={() => setPanel(undefined)} />}>
      <TasksEditorPanel
        pipeline={pipeline}
        p={p}
        pipes={pipes}
        panel={search.panel}
        stageCounts={stageCounts}
        fromPipeline={fromPipeline && search.panel.startsWith('stage:')}
        onOpenPipeline={() => {
          if (fromPipeline) router.history.back();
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

  // The old pills' addresses open what they named on the board, then leave the address: `?pill=done|closed` that
  // column, `?pill=snoozed` every stage's Snoozed, `?stage=<id>` that stage, unfolded.
  const { pill, stage: linked } = search;
  useEffect(() => {
    if (!p || (!pill && !linked)) return;
    if (pill) setOpens([...new Set([...opens, ...(pill === 'snoozed' ? p.stages.map((s) => `${SNOOZED}${s.id}`) : [pill])])]);
    if (linked) setFolds(folds.filter((x) => x !== linked));
    void navigate({ to: '.', search: ((prev: TasksSearch) => ({ ...prev, pill: undefined, stage: undefined })) as never, replace: true });
    // eslint-disable-next-line react-hooks/exhaustive-deps -- once per address: the prefs it adds to are read as they are then
  }, [p, pill, linked]);
  // One line: "Tasks › <pipeline>", the pipeline's name the pick to another; then Find, Filter, ＋ and "⋯".
  const page = {
    ...head,
    title: p?.name ?? 'Tasks',
    crumb: p ? <PipelinePick pipelines={pipes} current={p.id} /> : true,
    // by pipeline: words still settling as another one is opened stay behind with the board they were typed on
    search: !cards || finding || search.q ? <TaskFind key={pipeline} search={search} focus={finding} placeholder="Find" /> : undefined,
    actions: (
      <>
        {cards && (
          <IconButton
            icon="search"
            label="Find"
            on={finding || !!search.q}
            onClick={() => {
              const on = finding || !!search.q;
              setFinding(!on);
              if (on && search.q) void navigate({ to: '.', search: ((prev: TasksSearch) => ({ ...prev, q: undefined })) as never, replace: true });
            }}
            data-phone=""
          />
        )}
        <FilterMenu filters={search} phone />
        <IconButton icon="plus" label="New task" onClick={onNew} data-target="tasks:new" data-phone="" />
      </>
    ),
    more: p && <MoreMenu p={p} pipes={pipes} onSelect={() => setPicked({ pipeline, ids: new Set() })} onLog={() => setLogOpen(true)} view={view} />,
    state: p ? ('ready' as const) : ('empty' as const),
    empty: { title: 'No such pipeline', action: <Link to="/tasks">Open Tasks</Link> },
    filter:
      picking && p ? (
        <SelectBar
          p={p}
          ids={[...picking]}
          onDone={(remaining) => {
            // Remove only completed picks. Someone may have selected another task during the request.
            const skipped = new Set(remaining);
            setPicked((current) => {
              if (current?.pipeline !== pipeline) return current;
              const ids = new Set(current.ids);
              for (const id of picking) if (!skipped.has(id)) ids.delete(id);
              return ids.size ? { pipeline, ids } : null;
            });
          }}
        />
      ) : (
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
  const toggleOpen = (id: string) => setOpens(opens.includes(id) ? opens.filter((x) => x !== id) : [...opens, id]);
  const snoozed = new Map<string, TaskItem[]>();
  for (const t of faultHides(snoozedRead) ? [] : shelfRows(snoozedRead.data)) if (t.stage_id) snoozed.set(t.stage_id, [...(snoozed.get(t.stage_id) ?? []), t]);
  const snoozedMore = snoozedRead.data?.next_after ? () => loadMoreOf(shelfParams(pipeline, 'snoozed', filters)) : undefined;
  const snoozedByStage = snoozedCounts?.stage ?? {};
  const snoozedLoading = snoozedOpen && snoozedRead.isPending;
  const more = cut ? () => loadMore(pipeline, filters) : undefined;
  const moreStage = (stage: string) => loadStageMore(pipeline, stage, filters);
  const of = listParams(pipeline, filters);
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
        of,
        countOf,
        picking,
        toggle,
        filters,
        snoozed,
        snoozedByStage,
        snoozedLoading,
        snoozedMore,
        opens,
        toggleOpen,
        onNew: (stage) => setNewIn({ stage }),
        onEdit: (stage) => {
          setFromPipeline(false);
          void edit.run({ pipeline, ...(stage ? { stage } : {}) });
        },
      }
    : null;
  // With nothing open, Done and Closed keep their place while they hold a task (or are open), as the Done pill did: what
  // ended stays in reach. Read only then; the columns' own counts are the same reads.
  const none = !!body && !body.rows.length;
  const doneHeld = useQuery({ ...shelfCountQuery(pipeline, 'done', filters), enabled: none }).data;
  const closedHeld = useQuery({ ...shelfCountQuery(pipeline, 'closed', filters), enabled: none }).data;
  const ended = !!doneHeld || !!closedHeld || opens.includes('done') || opens.includes('closed');
  const hasSnoozed = snoozed.size > 0 || (snoozedCounts?.total ?? 0) > 0;
  const bare = body && none && !hasSnoozed && !filtered && !ended && <Bare p={body.p} board={view === 'board'} onNew={onNew} onEdit={body.onEdit} />;

  return (
    <>
      {hidden ? (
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
    <Suspense fallback={<EditorFrame panel={search.panel} p={p} onClose={() => setPanel(undefined)} />}>
      <TasksEditorPanel
        pipeline={pipeline}
        p={p}
        pipes={pipes}
        panel={search.panel}
        fromPipeline={fromPipeline && search.panel.startsWith('stage:')}
        onOpenPipeline={() => {
          if (fromPipeline) router.history.back();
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

/* ---------------------------------------------------------------- the head */

/** A stage's name as a box in its head (the stage menu's Rename): Enter saves the new name, Esc or leaving it keeps the
    old one. Only the name changes; the stage keeps its id, so its tasks stay in it. */
function RenameBox({ p, stage, onDone }: { p: Pipeline; stage: Stage; onDone: () => void }) {
  const rename = useAction('tasks.renameStage');
  const [name, setName] = useState(stage.name);
  // The name as it was when the box opened: a later read of the board must not make a stale edit look current.
  const [from] = useState(stage.name);
  const onKeyDown = (e: KeyboardEvent<HTMLInputElement>) => {
    // Enter or Esc that confirms an input method's candidate belongs to it, not to the rename.
    if (isComposing(e)) return;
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
      onBlur={() => closingKeyboard() || onDone()}
    />
  );
}

/** The page's "⋯" (list.js moreItems), Find and Filter being in the head: the other view, then Archived, Select, Log
    (what changed on the board), then Edit pipeline, and New pipeline (not drawn in the mock; quiet here) for whoever may
    make one: the company's owner, or who may change every pipeline (an Admin). */
function MoreMenu({ p, pipes, onSelect, onLog, view }: { p: Pipeline; pipes: readonly Pipeline[]; onSelect: () => void; onLog: () => void; view: 'board' | 'list' }) {
  const setView = useAction('tasks.setView');
  const edit = useAction('tasks.editPipeline');
  const make = useAction('tasks.newPipeline');
  const owner = useQuery(meQuery).data?.role === 'owner';
  const mayMake = owner || (pipes.length > 0 && pipes.every((x) => x.mayChange));
  return (
    <PageMore target="tasks:more">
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
  /** Read the next page; only while the server has one. Resolves false when the read failed. */
  more: (() => Promise<boolean>) | undefined;
  /** Read the next rows of one truncated stage; resolves false when the read failed. */
  moreStage: (stage: string) => Promise<boolean>;
  /** Per-stage continuation cursors returned after loading more for a stage. */
  stageAfter?: Record<string, string | null>;
  /** Which list `more` reads (its query's params): a filter change starts each stage's end over. */
  of: TaskListParams;
  /** A stage's count: what was read when that is all, else the Floor's, else none. */
  countOf: (stage: string, loaded: number) => number | undefined;
  /** Select is on: the picked ids. A click picks instead of opening. */
  picking: ReadonlySet<string> | null;
  toggle: ((id: string) => void) | undefined;
  filters: Filters;
  /** Each stage's snoozed tasks, as read. */
  snoozed: ReadonlyMap<string, readonly TaskItem[]>;
  /** Each stage's snoozed count from the 1-row count read while Snoozed folds stay shut. */
  snoozedByStage: Readonly<Record<string, number>>;
  snoozedLoading: boolean;
  /** Read the next page of snoozed tasks; only while the server has one. Resolves false when the read failed. */
  snoozedMore: (() => Promise<boolean>) | undefined;
  /** What is drawn open past the stages (OPEN_PREF): `done`, `closed`, `snoozed:<stage>`. */
  opens: readonly string[];
  toggleOpen: (id: string) => void;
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

/** Paused, as a mark: the pause sign, its why on hover. The task's own head says it in words, with its Fix. */
const PausedMark = ({ why }: { why: string | null | undefined }) => (
  <span className="stuck" title={why ? `Paused: ${why}` : 'Paused'} role="img" aria-label={why ? `Paused: ${why}` : 'Paused'}>
    <Icon name="pause" />
  </span>
);

/**
 * A board card: one line when its title fits (title, face, date); under a longer title, the face and date. Its state is a
 * mark, never words: the amber Dot before the title where it waits on you, the pause sign where it is paused or stopped,
 * a ring on the owner's face while an agent works on it now; queued shows nothing. Pills (Blocks, shots to reconcile, an
 * email's send) take a second line only when there are any. Select's box stands in the mark's place.
 */
function Card({ t, p, me, waits, picked, onPick }: { t: TaskItem; p: Pipeline; me: string | undefined; waits: boolean; picked?: boolean; onPick?: (e: MouseEvent) => void }) {
  const line = lineFor(t, me, waits);
  const mark = onPick ? (
    <Pick on={!!picked} />
  ) : line === 'needs_you' ? (
    <FlowMark size={8} />
  ) : line === 'paused' ? (
    <PausedMark why={t.turn?.line} />
  ) : t.stuck ? (
    <StoppedMark />
  ) : null;
  const pills = t.reconcile || t.blocks?.length || t.email_send;
  const inner = (
    <>
      <span className="card-title">
        {mark && <span className="card-mark">{mark}</span>}
        {stripTitleTags(t.title)}
      </span>
      <span className="card-end">
        <Faces t={t} live={workingOn(t)} />
        <Ago at={t.stage_since ?? t.updated_at} className="row-age" />
      </span>
      {pills && (
        <span className="card-marks">
          {/* Paid shots to reconcile (backend/paid_renders.py): their own mark, apart from the turn. */}
          {t.reconcile && <Pill>{t.reconcile.line}</Pill>}
          <Blocks t={t} />
          <TaskSend send={t.email_send} />
        </span>
      )}
    </>
  );
  if (isPending(t))
    return (
      <div className="card is-line" title={t.title}>
        {inner}
      </div>
    );
  return (
    <Link
      className={picked ? 'card is-line is-selected' : 'card is-line'}
      to="/tasks/$pipeline/$task"
      params={{ pipeline: p.id, task: String(t.number ?? t.id) }}
      title={t.title}
      data-target={`task:${t.number ?? t.id}`}
      aria-pressed={onPick ? !!picked : undefined}
      onClick={onPick}
      // opened from its board, its list is the board's pipeline
      data-list={p.id}
      // the card's wrapper drags it, not the link
      draggable={false}
    >
      {inner}
    </Link>
  );
}

/** Under a pointer, a card's two quick verbs beside its "⋯": Snooze (until tomorrow morning, as a swipe snoozes) and
    Done. Each is busy until the server answers and says why when it refuses. A touch screen has neither: its swipe and
    long press stay. */
function CardQuick({ t }: { t: TaskItem }) {
  const snooze = useAction('task.snooze');
  const done = useAction('task.done');
  return (
    <span className="card-quick">
      <IconButton icon="clock" label="Snooze until tomorrow" size="sm" busy={snooze.pending} disabled={done.pending} onClick={() => snooze.run({ task: t.id, until: tomorrowMorning() })} />
      <IconButton icon="check" label="Done" size="sm" busy={done.pending} disabled={snooze.pending} onClick={() => done.run({ task: t.id })} />
    </span>
  );
}

/** Where a board card lands: a stage's column. */
const COLUMN = '.col[data-target^="stage:"]';

/**
 * The board: a column per stage, then Done and Closed, thin and quiet at the far right. A stage with nothing in it is a
 * thin column too; a stage's snoozed tasks fold under its cards. On a phone the same columns stack as rows that open on
 * tap (tasks.css), and a linear pipeline's cards swipe on and back a stage (swipe.tsx).
 */
function Columns({ p, rows, me, needs, folds, fold, more, moreStage, stageAfter, of, countOf, picking, toggle, onEdit, filters, snoozed, snoozedByStage, snoozedLoading, snoozedMore, opens, toggleOpen }: BodyProps) {
  const move = useAction('tasks.move');
  const cards = useCards();
  const [renaming, setRenaming] = useState<string | null>(null);
  // Dragging only moves: a card let go over another stage's column moves there.
  const drag = useDrag({
    zones: COLUMN,
    controls: '.tk-more, .card-quick',
    drop: (zone, card) => {
      const task = card.getAttribute('data-task') ?? '';
      const to = zone.getAttribute('data-target')?.slice('stage:'.length) ?? '';
      if (rows.find((t) => t.id === task)?.stage_id === to) return;
      const name = p.stages.find((s) => s.id === to)?.name;
      void move.run({ task, to }).then((r) => {
        if (!r.ok) return;
        const held = (r.out as { held?: string } | undefined)?.held;
        announce(held ? `Held: ${held}` : `${r.did} to ${name}`);
      });
    },
  });
  const groups = byStage(p.stages, rows);
  // Closed shows only while it holds a task: the same read its column makes, so its arrival fits the board again
  const closedHeld = useQuery({ ...shelfCountQuery(p.id, 'closed', filters), enabled: !opens.includes('closed') }).data;
  // what the fit counts: each column's cards, its fold and what of it waits on you (the arrows say so when it lies past
  // the edge), its Snoozed, and Done and Closed open or shut, so Needs you read late or changed fits the board again
  const shape = [
    ...p.stages.map((s) => {
      const list = groups.get(s.id) ?? [];
      const asleepCount = snoozed.get(s.id)?.length ?? snoozedByStage[s.id] ?? 0;
      return `${s.id}:${list.length}:${folds.includes(s.id) ? 1 : 0}:${list.filter((t) => waitsOnMe(t, needs)).length}:${asleepCount}`;
    }),
    ...opens.filter((x) => x === 'done' || x === 'closed'),
    closedHeld ? 'closed-held' : '',
  ].join(',');
  return (
    <>
      {p.stages.map((s) => {
        const list = groups.get(s.id) ?? [];
        const asleep = snoozed.get(s.id) ?? [];
        const asleepCount = snoozedByStage[s.id] ?? 0;
        const total = countOf(s.id, list.length);
        const stageTruncated = Boolean(stageAfter?.[s.id]) || (stageAfter?.[s.id] !== null && total !== undefined && list.length < total);
        const stageMore = stageTruncated ? () => moreStage(s.id) : more;
        const waits = list.filter((t) => waitsOnMe(t, needs)).length;
        const empty = !list.length && !asleep.length && !asleepCount;
        const folded = empty || folds.includes(s.id);
        return (
          <BoardColumn
            key={s.id}
            name={s.name}
            count={total}
            folded={folded}
            className={empty && !total ? 'is-quiet' : undefined}
            onToggle={!empty ? () => fold(s.id, folded) : stageTruncated ? () => void moreStage(s.id) : undefined}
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
            <AllRows
              list={yoursFirst(list, needs)}
              height={CARD_H}
              measure
              draw={(t) => (
                // a phone swipes a card on and back a stage, as a linear pipeline allows; never while Select is on
                <StepSwipe key={t.id} t={t} p={p} off={!cards || !!picking}>
                  <Movable
                    off={!!picking}
                    task={t}
                    stages={p.stages}
                    wrap={picking || cards ? undefined : { 'data-task': t.id, ref: drag }}
                    after={!picking && !cards && !isPending(t) && <CardQuick t={t} />}
                  >
                    <Card t={t} p={p} me={me} waits={waitsOnMe(t, needs)} picked={picking?.has(t.id)} onPick={picker(toggle, t.id)} />
                  </Movable>
                </StepSwipe>
              )}
            />
            {/* the stage's own end: its next cards come in as it nears the screen */}
            <ReadOn of={[of, s.id]} more={stageMore} look="col" />
            <SnoozedFold p={p} stage={s.id} rows={asleep} count={asleepCount} loading={snoozedLoading} open={opens.includes(`${SNOOZED}${s.id}`)} onToggle={() => toggleOpen(`${SNOOZED}${s.id}`)} more={snoozedMore} of={shelfParams(p.id, 'snoozed', filters)} />
          </BoardColumn>
        );
      })}
      <ShelfColumn p={p} shelf="done" filters={filters} open={opens.includes('done')} onToggle={() => toggleOpen('done')} />
      <ShelfColumn p={p} shelf="closed" filters={filters} open={opens.includes('closed')} onToggle={() => toggleOpen('closed')} />
      <BoardFit shape={shape} />
    </>
  );
}

function Sections({ p, rows, needs, folds, fold, more, moreStage, stageAfter, of, countOf, picking, toggle, onNew, onEdit, edit, filters, snoozed, snoozedByStage, snoozedLoading, snoozedMore, opens, toggleOpen }: BodyProps & { edit?: boolean }) {
  const cards = useCards();
  const [renaming, setRenaming] = useState<string | null>(null);
  const groups = byStage(p.stages, rows);
  const has = (s: Stage) => !!groups.get(s.id)?.length || !!snoozed.get(s.id)?.length || !!(snoozedByStage[s.id] ?? 0);
  const none = p.stages.filter((s) => !has(s));
  return (
    <>
      {p.stages.filter(has).map((s) => {
        const list = groups.get(s.id) ?? [];
        const total = countOf(s.id, list.length);
        const stageTruncated = Boolean(stageAfter?.[s.id]) || (stageAfter?.[s.id] !== null && total !== undefined && list.length < total);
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
            <AllRows
              list={yoursFirst(list, needs)}
              height={cards ? PHONE_ROW_H : ROW_H}
              measure={cards}
              draw={(t) => <ListRow key={t.id} t={t} p={p} needs={needs} picking={picking} toggle={toggle} />}
            />
            <ReadOn of={[of, s.id]} more={stageMore} />
            <SnoozedFold
              p={p}
              stage={s.id}
              rows={snoozed.get(s.id) ?? []}
              count={snoozedByStage[s.id] ?? 0}
              loading={snoozedLoading}
              open={opens.includes(`${SNOOZED}${s.id}`)}
              onToggle={() => toggleOpen(`${SNOOZED}${s.id}`)}
              more={snoozedMore}
              of={shelfParams(p.id, 'snoozed', filters)}
            />
          </Section>
        );
      })}
      <StageLine stages={none} countOf={countOf} p={p} onEdit={edit ? onEdit : undefined} />
      <ShelfSection p={p} shelf="done" filters={filters} open={opens.includes('done')} onToggle={() => toggleOpen('done')} />
      <ShelfSection p={p} shelf="closed" filters={filters} open={opens.includes('closed')} onToggle={() => toggleOpen('closed')} />
    </>
  );
}

/** A task's row in the list: its mark (the Dot, or Select's box while picking), title, the card's pills (paid
    shots to reconcile, Blocks), owner (its ring while an agent works on it now) and age. */
export function ListRow({ t, p, needs, picking, toggle }: { t: TaskItem } & Pick<BodyProps, 'p' | 'needs' | 'picking' | 'toggle'>) {
  return (
    <Movable task={t} stages={p.stages} off={!!picking}>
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
        avatar={<Faces t={t} live={workingOn(t)} />}
        at={t.stage_since ?? t.updated_at}
      />
    </Movable>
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
