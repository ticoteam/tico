import { useInfiniteQuery, useQuery, useSuspenseQuery } from '@tanstack/react-query';
import { Link, useLocation } from '@tanstack/react-router';
import { useEffect, useRef, useSyncExternalStore, type ReactNode, type SyntheticEvent } from 'react';
import { needsWaits } from '@/data';
import { hearPlaces, heldRow, holdRow } from '@/lib';
import { QuestionCard, questionLine } from '@/features/task/exports';
import { Button, FillContext } from '@/kit/Button';
import { Empty } from '@/kit/Empty';
import { IconButton } from '@/kit/IconButton';
import { Popover, useCards } from '@/kit/Popover';
import { TaskRow } from '@/kit/Row';
import { Swipe, useSwipeGuard, type SwipeSide } from '@/kit/Swipe';
import { useFollow } from '@/live/follow';
import { faultHides, List, ReadFault, Section } from '@/pagekinds';
import { AskRow } from './AskSheet';
import { Capped, LIST_CAP, LIST_SHOW, PHONE_ROW_H, RowMore, ROW_H } from './capped';
import { forYouRows, rowKeyOf, useForYouDrawn, useNeedsYouDrawn, type ForYouRow } from './needs';
import { Blocks, Face } from './parts';
import { snoozeSide, unsnoozeAskSide } from './swipe';
import { flowListParams, flowListQuery, flowOriginQuery, flowQuery, flowSnoozedAsksQuery, flowTask, useContactNames, useNeedsYouSort, type Flow, type FlowEntry, type FlowItem, type FlowQuestion } from './queries';
import './tasks.css';

/** How many rows stay live while Tico sorts the list (backend/needs_order.py); the rest wait for the new order. */
const LIVE = 5;

/** Mine's order, the rows down to the one the person is on kept in place: the last one they clicked or focused, until
    they pick another, click or focus anything outside the rows (a row's own popover is inside it, as React passes its
    events up), or it leaves the list; the task open from it, beside it (the shell). The order is useNeedsYouDrawn's,
    the same the list beside a task draws and an answer goes on down; each place in it (a request, a task) draws as
    For you's rows (forYouRows: one per task, with each item that waits there), `pipeline`'s alone when named. `on(id)`
    goes on each row. */
function useTicoOrder(flow: Flow, pipeline?: string) {
  const held = useSyncExternalStore(hearPlaces, heldRow);
  const inside = useRef<Event | null>(null);
  useEffect(() => {
    const away = (e: Event) => { if (e !== inside.current) holdRow(null); };
    document.addEventListener('pointerdown', away);
    document.addEventListener('focusin', away);
    return () => {
      document.removeEventListener('pointerdown', away);
      document.removeEventListener('focusin', away);
    };
  }, []);
  const on = (id: string) => (e: SyntheticEvent) => {
    inside.current = e.nativeEvent;
    holdRow(id);
  };
  // Needs you's task order, held the same way, for the list beside a task and the task an answer goes on to
  useNeedsYouDrawn(flow);
  return { rows: forYouRows(flow, useForYouDrawn(flow), pipeline), on, held };
}

/** Why a row is here: what it asks (`reason`: a For you row's own item, else the task's line), then where the task
    came from. */
function OriginDetails({ it, reason }: { it: FlowItem; reason: string | undefined }) {
  const origin = useQuery(flowOriginQuery(it.id));
  const hide = faultHides(origin);
  const data = hide ? undefined : origin.data;
  const cause = data?.cause;
  const madeBy = data?.made_by?.name;
  const detail = cause?.type === 'automation' ? cause.name
    : cause?.type === 'rule' ? cause.text
    : cause?.type === 'parent_task' ? cause.title
    : null;
  return (
    <>
      {reason && <p>{reason}</p>}
      {typeof detail === 'string' && detail && <p>{detail}</p>}
      {typeof madeBy === 'string' && madeBy && <p>Filed by {madeBy}</p>}
      {origin.isPending && <p role="status">Loading</p>}
      {hide && <ReadFault what="Origin" reads={[origin]} inline />}
    </>
  );
}

/** Whether a row is answered in place, by a card under it: a ❓'s. A request is answered in its sheet (AskSheet), and
    an approval on its task: what it approves (a page, a file, an email, a payment) is shown there, where Approve opens
    the next one. */
const answersHere = (row: ForYouRow): boolean => !!row.entries?.some((e) => e.question);

/** The card under a ❓'s row: the row's title is its question, so the card (slim) holds the rest: its numbered
    lines, the answers the agent offers and a reply box. Answered, its row leaves For you; the
    task's other items keep theirs. */
function RowCard({ it, q }: { it: FlowItem; q: FlowQuestion }) {
  return <QuestionCard key={q.id} id={q.id} task={it.id} line={q.line} detail={q.detail} choices={q.choices} who={q.by} slim />;
}

/** A task's row, with no mark: a list that is all yours needs none. In For you (`entry`), one item that waits
    there, all of it its own: named by its line (a ❓'s without its mark), else the task's title, and beside it what
    that item is about when the server says (a page's title, a payment); never another item's. Elsewhere (All), the
    task. */
function FlowRow({ it, entry, contact, snooze }: { it: FlowItem; entry?: FlowEntry; contact?: string; snooze?: SwipeSide }) {
  const title = entry ? questionLine(entry.line) || it.title : it.about || it.title;
  // a ❓'s card under a task's row asks it: the row does not say it again
  const reason = entry ? entry.about : it.questions?.some((q) => q.line === it.reason) ? undefined : it.reason;
  const row = (
    <TaskRow
      title={title}
      href={`/task/${it.number ?? encodeURIComponent(it.id)}`}
      target={`task:${it.number ?? it.id}`}
      late={it.late}
      pills={<>{reason && reason !== title && <span className="flow-reason" title={reason}>{reason}</span>}{contact && <span className="pill flow-contact" title={contact}>{contact}</span>}<Blocks t={it} /></>}
      avatar={<Face actor={it.owner_id} />}
      at={it.since}
    />
  );
  return (
    // a ❓'s row is its question's one place (its card under it does not say it again): it says it whole
    <div className={entry?.question ? 'flow-row is-q' : 'flow-row'}>
      {snooze ? <Swipe left={snooze}>{row}</Swipe> : row}
      <Popover trigger={<IconButton icon="info" label={`Why here for ${title}`} size="sm" quiet className="flow-why-btn" />} className="flow-why" label="Why here" align="end">
        <OriginDetails it={it} reason={entry ? entry.line : it.reason} />
      </Popover>
    </div>
  );
}

/** The tasks of a view (All, Snoozed, Done) as one list, each row with its relationship's name as a chip. */
function TaskRows({ items, pages }: { items: readonly FlowItem[]; pages: readonly (readonly Pick<FlowItem, 'entity_id'>[])[] }) {
  const cards = useCards();
  const names = useContactNames(pages);
  return (
    <Section name="Tasks" count={items.length}>
      <Capped
        list={items}
        cap={LIST_CAP}
        show={LIST_SHOW}
        height={cards ? PHONE_ROW_H : ROW_H}
        measure={cards}
        more={undefined}
        draw={(it) => <FlowRow key={it.id} it={it} contact={it.entity_id ? names.get(it.entity_id) : undefined} />}
        moreRow={(n, open) => <RowMore key="more" n={n} onClick={open} />}
      />
    </Section>
  );
}

function TaskSections({ read }: { read: ReturnType<typeof useFlowList> }) {
  const pages = read.data?.pages.map((page) => page.tasks);
  const items = new Map(pages?.flatMap((tasks) => tasks.map((task) => [task.id, flowTask(task)] as const)));
  return (
    <>
      <TaskRows items={[...items.values()]} pages={pages ?? []} />
      {read.hasNextPage && <Button variant="quiet" disabled={read.isFetching} onClick={() => void read.fetchNextPage()}>
        {read.isFetchingNextPage ? 'Loading' : read.isFetchNextPageError ? 'Try again' : 'Show more'}
      </Button>}
    </>
  );
}

function useFlowList(owner: string | undefined, shelf: 'open' | 'snoozed' | 'done', enabled = true) {
  return useInfiniteQuery({ ...flowListQuery(flowListParams(owner, shelf)), enabled });
}

function FlowShelf({ owner, shelf }: { owner?: string; shelf: 'snoozed' | 'done' }) {
  const read = useFlowList(owner, shelf);
  if (read.isPending) return <p className="flow-shelf-state" role="status">Loading</p>;
  if (faultHides(read))
    return (
      <p className="flow-shelf-state">
        <ReadFault what={shelf === 'done' ? 'Done tasks' : 'Snoozed tasks'} reads={[read]} inline />
      </p>
    );
  if (!read.data?.pages[0]?.tasks.length) return <p className="flow-shelf-state">{shelf === 'done' ? 'No done tasks' : 'No snoozed tasks'}</p>;
  return <TaskSections read={read} />;
}

function SnoozedAsk({ id, title, href, until }: { id: string; title: string; href?: string; until: string }) {
  // a swipe right and its own Unsnooze are the one change, one at a time (one guard), each with the Undo bar once the
  // server has taken it
  const unsnooze = unsnoozeAskSide(id, until);
  const guard = useSwipeGuard();
  return (
    <div className="flow-row">
      <Swipe right={unsnooze} buttons={false} guard={guard}>
        <TaskRow title={title} href={href} at={until} />
      </Swipe>
      <Button variant="quiet" disabled={guard.busy} onClick={() => guard.go(unsnooze.run)}>Unsnooze</Button>
    </div>
  );
}

/** The asks the person snoozed, each with Unsnooze. `bare`: the rows alone, as Tasks' Snoozed pill draws them, its
    count in the pill. */
function SnoozedAsks({ bare = false }: { bare?: boolean }) {
  const read = useQuery(flowSnoozedAsksQuery);
  if (read.isPending) return <p className="flow-shelf-state" role="status">Loading asks</p>;
  if (faultHides(read))
    return (
      <p className="flow-shelf-state">
        <ReadFault what="Asks" reads={[read]} inline />
      </p>
    );
  // a task's row holds each snoozed item on it (`children`): each has its own row and Unsnooze, by its own id
  const items = (read.data?.items ?? []).flatMap((row) => needsWaits(row).map((it) => ({ ...it, until: it.snoozed_until ?? row.snoozed_until })));
  if (!items.length) return bare ? <p className="flow-shelf-state">Nothing snoozed</p> : null;
  const rows = items.map((it) => (
    <SnoozedAsk key={it.id} id={it.id} title={it.about || it.line || it.task?.title || 'Ask'}
      href={it.href ?? (it.task ? `/task/${it.task.number ?? encodeURIComponent(it.task.id)}` : undefined)}
      until={it.until} />
  ));
  if (bare) return rows;
  return (
    <Section name="Asks" count={items.length}>
      {rows}
    </Section>
  );
}

/** What waits on you, as one list in Tico's order: a row for each request, which opens its sheet (AskSheet), and one
    card for each task (forYouRows), with a line for each item that waits on the person there, each snoozed on its own,
    with its relationship's name, and under a ❓'s line its card.
    The first card has the filled button. While Tico sorts it, rows past the top LIVE wait, dimmed. `pipeline`: that
    pipeline's rows alone (its For you pill), with `none` drawn when it has none. */
interface MineProps {
  sorting: boolean;
  bare?: boolean;
  pipeline?: string;
  none?: ReactNode;
}

function Mine(props: MineProps) {
  const read = useSuspenseQuery(flowQuery);
  if (faultHides(read)) return <ReadFault what="Needs you" reads={[read]} />;
  return <MineRows {...props} flow={read.data} />;
}

function MineRows({ flow, sorting, bare = false, pipeline, none }: MineProps & { flow: Flow }) {
  const { rows, on, held } = useTicoOrder(flow, pipeline);
  const names = useContactNames([flow.items]);
  const cards = useCards();
  // a place in Tico's order (a request, a task) is what waits while it sorts, and what the person is on
  const places = [...new Set(rows.map((row) => row.id))];
  const at = new Map(places.map((id, i) => [id, i] as const));
  const firstCard = rows.find(answersHere)?.key;
  // For you swipes left to snooze; a pipeline's For you pill does not swipe (P10)
  const swipes = pipeline === undefined;
  const heldAt = held ? rows.findLastIndex((row) => row.id === held) : -1;
  const shownTo = heldAt + 1; // the rows down to the one the person is on stay drawn
  const draw = (row: ForYouRow) => (
    <div key={rowKeyOf(row)} className={sorting && places.length > LIVE && (at.get(row.id) ?? 0) >= LIVE ? 'flow-item flow-wait' : 'flow-item'}
      onPointerDownCapture={on(row.id)} onFocusCapture={on(row.id)}>
      <FillContext value={row.key === firstCard}>
        {row.request
          ? <AskRow it={row.request} snooze={swipes ? snoozeSide(row) : undefined} />
          : row.entries.map((entry) => (
            <div key={entry.id} className={row.entries.length > 1 ? 'flow-wait-line' : undefined}>
              <FlowRow it={row.task} entry={entry} contact={row.task.entity_id ? names.get(row.task.entity_id) : undefined} snooze={swipes ? snoozeSide({ ...row, entry }) : undefined} />
              {entry.question && <div className="flow-card"><RowCard it={row.task} q={entry.question} /></div>}
            </div>
          ))}
      </FillContext>
    </div>
  );
  // `bare`: inside a list of its own (Tasks' For you pill), its count in the pill
  const list = (
    <Capped list={rows} keyOf={rowKeyOf} cap={Math.max(LIST_CAP, shownTo)} show={Math.max(LIST_SHOW, shownTo)} height={cards ? PHONE_ROW_H : ROW_H} measure more={undefined} draw={draw}
      moreRow={(n, open) => <RowMore key="more" n={n} onClick={open} />} />
  );
  if (!rows.length && none) return none;
  return (
    <>
      {rows.length > 0 && (bare ? list : (
        // a task opened from here opens with Needs you as its list (router.tsx)
        <section className="stage pk-sec flow-mine" aria-label="Needs you" data-list="">
          {list}
        </section>
      ))}
      {!flow.count && !bare && <Empty title="Nothing waits on you"><Link to="/tasks" className="btn">Open Tasks</Link></Empty>}
    </>
  );
}

/** Mine's ask for Tico to sort it, sent where Mine shows (`on`): this page's Mine, and Needs you on top of Tasks, never
    the list beside a task. Whether its rows past the top LIVE wait for the new order. */
function useMineSort(on: boolean): boolean {
  const flow = useQuery({ ...flowQuery, enabled: on });
  const data = on && !faultHides(flow) ? flow.data : undefined;
  const sorting = useNeedsYouSort(data);
  return sorting && (data?.count ?? 0) > LIVE;
}

/** Needs you as a page of its own: what waits on you (Mine), or, from the All link in its head on Tasks (`?view=all`),
    every task anyone could claim. The link picks the view, so no tabs; Snoozed and Done are the head's other links. A
    row opens the task, and closing it comes back here. */
export function NeedsYouPage() {
  useFollow({ allTasks: true });
  const all = useLocation({ select: (l) => (l.search as { view?: string }).view === 'all' });
  const read = useFlowList(undefined, 'open', all);
  const waiting = useMineSort(!all);

  return (
    <List
      title={all ? 'All' : 'Needs you'}
      path="/needs-you"
      // Always here, the same height either way: the rows never shift when it clears.
      after={all ? undefined : <span className="flow-sorting" role="status">{waiting ? 'Tico is sorting…' : ''}</span>}
      state={all && read.isPending ? 'loading' : all && faultHides(read) ? 'fault' : 'ready'}
      reads={[read]}
      className="tasks-page"
      sections={all
        ? read.data?.pages[0]?.tasks.length ? <TaskSections read={read} /> : <Empty title="No work to claim" />
        : <Mine sorting={waiting} />}
    />
  );
}

/** What waits on you as a list (Mine): Tasks draws it on top, and beside a task opened from it (NeedsYouList). */
export { Mine as NeedsYouRows, FlowShelf as NeedsYouShelf, SnoozedAsks as NeedsYouSnoozedAsks, useMineSort as useNeedsYouSorting };
