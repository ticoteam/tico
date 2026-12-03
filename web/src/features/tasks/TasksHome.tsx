import { useQuery, useSuspenseQuery } from '@tanstack/react-query';
import { useLocation } from '@tanstack/react-router';
import { useState } from 'react';
import { Empty } from '@/kit/Empty';
import { IconButton } from '@/kit/IconButton';
import { useFollow } from '@/live/follow';
import { List, ReadFault, type PageTab } from '@/pagekinds';
import { usePref } from '@/prefs';
import { AskSheet, useAskSheet } from './AskSheet';
import { forYouCount } from './needs';
import { NeedsYouList } from './NeedsYouList';
import { NeedsYouSnoozedAsks, useNeedsYouSorting } from './NeedsYouPage';
import { NewTask } from './NewTask';
import { flowQuery, flowSnoozedAsksQuery, pipelinesQuery } from './queries';
import { LAST_PREF } from './search';
import './tasks.css';

/** The pill Tasks has open, from its address (`?pill=snoozed`); For you without one. */
type HomePill = 'for-you' | 'snoozed';

/**
 * Tasks: a row of pills over one list. For you (what waits on you, one row per item, the list that is also beside a
 * task opened from it) is open first; Snoozed, the asks the person snoozed, shows while there are any; then one pill
 * per pipeline, each opening its pipeline. Counts live only in the pills, each the rows of its own list. Done is a
 * pipeline's own pill (and Search's), never here. The pipelines show at once; For you fills as its read comes, and a
 * read that fails says so there alone. The head is one crumb line with ＋ as its only button: a new task goes to the
 * pipeline last open.
 */
export function TasksHome() {
  useFollow({ allTasks: true });
  const pipes = useSuspenseQuery(pipelinesQuery).data;
  const pill: HomePill = useLocation({ select: (l) => ((l.search as { pill?: unknown }).pill === 'snoozed' ? 'snoozed' : 'for-you') });
  const flow = useQuery(flowQuery);
  const snoozed = useQuery(flowSnoozedAsksQuery).data?.items.length ?? 0;
  // For you here is the Needs you page: it asks Tico to sort it, as the page does (never the list beside a task)
  const sorting = useNeedsYouSorting(true);
  const rows = flow.data ? forYouCount(flow.data) : 0;
  // an ask with no task opens its sheet over For you (`?ask=`), from its row or from a link
  const asking = useAskSheet(pill === 'for-you');
  const tabs: PageTab[] = [
    { label: 'For you', to: '/tasks', count: rows || undefined, target: 'tasks:for-you' },
    // while it is the open pill it stays, so the last Unsnooze does not take the page out from under the person
    ...(snoozed > 0 || pill === 'snoozed' ? [{ label: 'Snoozed', to: '/tasks', search: { pill: 'snoozed' }, count: snoozed || undefined, target: 'tasks:snoozed' }] : []),
    ...pipes.map((p) => ({ label: p.name, to: `/tasks/${encodeURIComponent(p.id)}`, target: `pipeline:${p.id}` })),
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
        // always there on For you, the same height either way, so the rows never shift when it clears
        tabsAfter={pill === 'for-you' ? <span className="flow-sorting" role="status">{sorting ? 'Tico is sorting…' : ''}</span> : undefined}
        state="ready"
        sections={
          <>
            {pill === 'snoozed' ? (
            <NeedsYouSnoozedAsks bare />
          ) : flow.data ? (
            rows > 0 ? (
              <NeedsYouList sorting={sorting} />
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
