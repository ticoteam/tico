import { useQuery } from '@tanstack/react-query';
import { useLocation, useSearch } from '@tanstack/react-router';
import { decodePart } from '@/lib';
import { Board, List } from '@/pagekinds';
import { usePref } from '@/prefs';
import { PipelinePick } from './PipelinePick';
import { pipelinesQuery } from './queries';
import { ALL_TASKS, VIEW_PREF } from './search';
import './pending.css';

/** While a pipeline's tasks are read: the page in the view it opens in, with its bars (list.js loading: a column of
    cards for each stage, or the list's rows) and the head it will have, so nothing in it moves as the tasks arrive.
    Tico and the menu are already there. */
export function TasksPending() {
  const path = useLocation({ select: (l) => l.pathname });
  // none where the address does not say it (`/tasks`, `/task/<n>`, which pass on): the head is blank, never another name
  const [, top, step = ''] = path.split('/');
  const pipeline = top === 'tasks' ? decodePart(step) : '';
  const { view } = useSearch({ strict: false }) as { view?: string };
  const { data: pipelines = [] } = useQuery(pipelinesQuery);
  const [saved] = usePref<'board' | 'list'>(`${VIEW_PREF}:${pipeline}`, 'board');
  const page = { title: pipelines.find((p) => p.id === pipeline)?.name ?? ((pipeline && pipelines.length) || pipeline === ALL_TASKS ? 'Tasks' : '\u00a0'), crumb: <PipelinePick pipelines={pipelines} current={pipeline} />, ...(!pipeline && { crumbUp: { label: '', to: '' } }), path, className: 'tasks-page' };
  // All tasks is always a list
  return pipeline !== ALL_TASKS && (view ?? saved) === 'board' ? <Board {...page} state="loading" columns={null} stages={pipelines.find((p) => p.id === pipeline)?.stages.length} /> : <List {...page} state="loading" sections={null} />;
}
