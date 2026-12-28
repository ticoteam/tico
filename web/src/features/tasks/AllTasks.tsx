import { useSuspenseQuery } from '@tanstack/react-query';
import { useState } from 'react';
import { useFollow } from '@/live/follow';
import { Menu } from '@/kit/Menu';
import { IconButton } from '@/kit/IconButton';
import { useCards } from '@/kit/Popover';
import { faultHides, List, ReadFault, Section } from '@/pagekinds';
import { FilterItems } from './FilterMenu';
import { useNeedsYou, yoursFirst } from './needs';
import { AllRows, PHONE_ROW_H, ReadOn, ROW_H } from './capped';
import { allTasksParams, allTasksQuery, isFiltered, loadMoreOf, pipelinesQuery, type Pipeline, type TaskItem } from './queries';
import { ALL_TASKS, filtersOf, type TasksSearch } from './search';
import { Chips, TaskFind } from './TaskFind';
import { PipelinePick } from './PipelinePick';
import { ListRow } from './TasksPage';
import './tasks.css';

/** Each pipeline's open tasks, in the pipelines' order; a task on a pipeline the person cannot see is left out. */
export function byPipeline(pipes: readonly Pipeline[], rows: readonly TaskItem[]): { p: Pipeline; rows: TaskItem[] }[] {
  const groups = new Map<string, TaskItem[]>();
  for (const t of rows) if (t.pipeline_id) groups.set(t.pipeline_id, [...(groups.get(t.pipeline_id) ?? []), t]);
  return pipes.flatMap((p) => (groups.get(p.id)?.length ? [{ p, rows: groups.get(p.id)! }] : []));
}

/** `/tasks/all`: every open task the person may read, grouped by pipeline, with Tasks' own search and filters. */
export function AllTasksPage({ search }: { search: TasksSearch }) {
  useFollow({ allTasks: true });
  const filters = filtersOf(search);
  const pipes = useSuspenseQuery(pipelinesQuery).data;
  const read = useSuspenseQuery(allTasksQuery(filters));
  const needs = useNeedsYou();
  const cards = useCards();
  const [finding, setFinding] = useState(false);

  const hidden = faultHides(read);
  const groups = hidden ? [] : byPipeline(pipes, read.data.tasks);
  const params = allTasksParams(filters);
  const more = !hidden && read.data.next_after ? () => loadMoreOf(params) : undefined;
  const page = {
    path: '/tasks/all',
    className: 'tasks-page tasks-all',
    title: 'All tasks',
    crumb: <PipelinePick pipelines={pipes} current={ALL_TASKS} />,
    search: finding || search.q ? <TaskFind search={search} focus={finding || cards} /> : undefined,
    more: (
      <Menu searchable={false} trigger={<IconButton icon="more" label="More" data-target="tasks:more" />}>
        <FilterItems filters={filters} />
      </Menu>
    ),
    actions: <IconButton icon="search" label="Search" onClick={() => setFinding(true)} data-target="tasks:find" />,
    filter: <Chips search={search} />,
    state: hidden || groups.length ? ('ready' as const) : ('empty' as const),
    empty: { title: isFiltered(filters) ? 'No open task matches' : 'No open tasks' },
  };
  if (hidden) return <List {...page} sections={<ReadFault what="Tasks" reads={[read]} />} />;
  return (
    <List
      {...page}
      sections={
        <>
          {groups.map(({ p, rows }) => (
            <Section key={p.id} name={p.name} count={rows.length} target={`pipeline:${p.id}`}>
              <AllRows
                list={yoursFirst(rows, needs)}
                height={cards ? PHONE_ROW_H : ROW_H}
                measure={cards}
                draw={(t) => <ListRow key={t.id} t={t} p={p} needs={needs} picking={null} toggle={undefined} />}
              />
            </Section>
          ))}
          {/* the server pages every pipeline together: where the last group ends, the next page comes in */}
          <ReadOn of={params} more={more} />
        </>
      }
    />
  );
}
