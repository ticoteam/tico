import { useSuspenseQuery } from '@tanstack/react-query';
import { useEffect, useState } from 'react';
import { useFollow } from '@/live/follow';
import { Menu } from '@/kit/Menu';
import { IconButton } from '@/kit/IconButton';
import { useCards } from '@/kit/Popover';
import { faultHides, List, ReadFault, Section } from '@/pagekinds';
import { writePref } from '@/prefs';
import { FilterItems } from './FilterMenu';
import { useNeedsYou, yoursFirst } from './needs';
import { Capped, LIST_CAP, LIST_SHOW, PHONE_ROW_H, RowMore, ROW_H } from './capped';
import { allTasksParams, allTasksQuery, isFiltered, loadMoreOf, pipelinesQuery, type Pipeline, type TaskItem } from './queries';
import { ALL_TASKS, filtersOf, LAST_PREF, type TasksSearch } from './search';
import { Chips, TaskFind } from './TaskFind';
import { ListRow, PipelinePick } from './TasksPage';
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
  useEffect(() => writePref(LAST_PREF, ALL_TASKS), []);

  const hidden = faultHides(read);
  const groups = hidden ? [] : byPipeline(pipes, read.data.tasks);
  const more = !hidden && read.data.next_after ? () => void loadMoreOf(allTasksParams(filters)) : undefined;
  const page = {
    path: '/tasks/all',
    className: 'tasks-page tasks-all',
    title: 'All tasks',
    crumb: <PipelinePick pipelines={pipes} current={ALL_TASKS} />,
    search: finding || search.q ? <TaskFind search={search} focus={finding || cards} /> : undefined,
    more: (
      <Menu trigger={<IconButton icon="more" label="More" data-target="tasks:more" />}>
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
      sections={groups.map(({ p, rows }, i) => (
        <Section key={p.id} name={p.name} count={rows.length} target={`pipeline:${p.id}`}>
          <Capped
            list={yoursFirst(rows, needs)}
            cap={LIST_CAP}
            show={LIST_SHOW}
            // the server pages every pipeline together: the last group reads the next page
            more={i === groups.length - 1 ? more : undefined}
            height={cards ? PHONE_ROW_H : ROW_H}
            measure={cards}
            draw={(t) => <ListRow key={t.id} t={t} p={p} needs={needs} picking={null} toggle={undefined} />}
            moreRow={(n, open) => <RowMore key="more" n={n} cut={!!more} onClick={open} />}
          />
        </Section>
      ))}
    />
  );
}
