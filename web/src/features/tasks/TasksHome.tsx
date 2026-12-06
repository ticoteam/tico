import { useQuery, useSuspenseQuery } from '@tanstack/react-query';
import { meQuery } from '@/data';
import { useLocation } from '@tanstack/react-router';
import { useState } from 'react';
import { Empty } from '@/kit/Empty';
import { IconButton } from '@/kit/IconButton';
import { TaskRow } from '@/kit/Row';
import { useFollow } from '@/live/follow';
import { List, ReadFault, type PageTab } from '@/pagekinds';
import { usePref, useShownThread } from '@/prefs';
import { AskSheet, useAskSheet } from './AskSheet';
import { forYouCount, useNeedsYou } from './needs';
import { ForYouList, SnoozedAsks } from './ForYou';
import { NewTask } from './NewTask';
import { Face, markOf, taskHref } from './parts';
import { flowQuery, flowSnoozedAsksQuery, pipelinesQuery, useThreadTasks } from './queries';
import { roadmapPipeline } from './roadmap';
import { LAST_PREF } from './search';
import './tasks.css';

/** The pill Tasks has open, from its address (`?pill=snoozed`, `?pill=thread`); For you without one. */
type HomePill = 'for-you' | 'snoozed' | 'thread';
const PILLS: readonly HomePill[] = ['snoozed', 'thread'];

/**
 * Tasks: a row of pills over one list. For you (what waits on you, one row per item, the list that is also beside a
 * task opened from it) is open first; Snoozed, the asks the person snoozed, shows while there are any; This thread, the
 * tasks the thread open with Tico made; then one pill per pipeline, each opening its pipeline. Counts live only in the pills, each the rows of its own list. Done is a
 * pipeline's own pill (and Search's), never here. The pipelines show at once; For you fills as its read comes, and a
 * read that fails says so there alone. The head is one crumb line with ＋ as its only button: a new task goes to the
 * pipeline last open.
 */
export function TasksHome() {
  useFollow({ allTasks: true });
  const pipes = useSuspenseQuery(pipelinesQuery).data;
  const pill: HomePill = useLocation({ select: (l) => PILLS.find((p) => p === (l.search as { pill?: unknown }).pill) ?? 'for-you' });
  const flow = useQuery(flowQuery);
  const snoozed = useQuery(flowSnoozedAsksQuery).data?.counts.snoozed ?? 0;
  const rows = flow.data ? forYouCount(flow.data) : 0;
  // an ask with no task opens its sheet over For you (`?ask=`), from its row or from a link
  const asking = useAskSheet(pill === 'for-you');
  const tabs: PageTab[] = [
    { label: 'For you', to: '/tasks', count: rows || undefined, target: 'tasks:for-you' },
    // while it is the open pill it stays, so the last Unsnooze does not take the page out from under the person
    ...(snoozed > 0 || pill === 'snoozed' ? [{ label: 'Snoozed', to: '/tasks', search: { pill: 'snoozed' }, count: snoozed || undefined, target: 'tasks:snoozed' }] : []),
    { label: 'This thread', to: '/tasks', search: { pill: 'thread' }, target: 'tasks:thread' },
    ...pipes.map((p) => ({ label: p.name, to: `/tasks/${encodeURIComponent(p.id)}`, target: `pipeline:${p.id}` })),
    // the Features pipeline read as horizons, as the old menu had it: only a company that has one gets the pill
    ...(roadmapPipeline(pipes) ? [{ label: 'Roadmap', to: '/roadmap', target: 'tasks:roadmap' }] : []),
  ];
  const [last] = usePref<string | null>(LAST_PREF, null);
  const into = pipes.find((p) => p.id === last) ?? pipes[0];
  const [adding, setAdding] = useState(false);
  return (
    <>
      <List
        title="Tasks"
        path="/tasks"
        crumb
        actions={into && <IconButton icon="plus" label="New task" onClick={() => setAdding(true)} data-target="tasks:new" data-phone="" />}
        className="tasks-page tasks-home"
        tabs={tabs}
        state="ready"
        sections={
          <>
            {pill === 'snoozed' ? (
            <SnoozedAsks />
          ) : pill === 'thread' ? (
            <ThreadTasks />
          ) : flow.data ? (
            rows > 0 ? (
              <ForYouList bare />
            ) : (
              <Empty title="Nothing waits on you" />
            )
          ) : flow.isError ? (
            <p className="flow-shelf-state">
              <ReadFault what="For you" reads={[flow]} inline />
            </p>
          ) : (
            <p className="flow-shelf-state" role="status">
              Loading
            </p>
            )}
            {pill === 'for-you' && <AskSheet it={asking.it} onClose={asking.close} />}
          </>
        }
      />
      {adding && into && <NewTask open onOpenChange={setAdding} pipelines={pipes} pipeline={into.id} owner={null} />}
    </>
  );
}

/** This thread: the tasks the thread open with Tico made (Main's: those the person asked for there or before threads),
    open first, each with its owner and the amber mark when it waits on you. */
function ThreadTasks() {
  // the thread Tico shows, as Tico resolved it; one not started yet has made nothing
  const open = useShownThread();
  const me = useQuery(meQuery).data?.id;
  const read = useThreadTasks(open === 'new' ? null : (open ?? 'main'), me);
  const pipes = useSuspenseQuery(pipelinesQuery).data;
  const needs = useNeedsYou();
  if (open === 'new') return <Empty title="Nothing from this thread" />;
  if (read.isError)
    return (
      <p className="flow-shelf-state">
        <ReadFault what="This thread" reads={[read]} inline />
      </p>
    );
  if (read.data === undefined)
    return (
      <p className="flow-shelf-state" role="status">
        Loading
      </p>
    );
  const tasks = read.data?.tasks ?? [];
  if (!tasks.length) return <Empty title="Nothing from this thread" />;
  const rows = [...tasks.filter((t) => t.status === 'open'), ...tasks.filter((t) => t.status !== 'open')];
  return (
    <>
      {rows.map((t) => (
        <TaskRow
          key={t.id}
          title={t.title}
          href={t.pipeline_id && pipes.some((p) => p.id === t.pipeline_id) ? taskHref(t.pipeline_id, t) : `/task/${t.number ?? encodeURIComponent(t.id)}`}
          target={`task:${t.number ?? t.id}`}
          mark={markOf(t, needs)}
          avatar={<Face actor={t.owner_id} />}
          at={t.updated_at}
        />
      ))}
    </>
  );
}
