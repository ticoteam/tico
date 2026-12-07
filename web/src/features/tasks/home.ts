import { readPref } from '@/prefs';
import type { Pipeline } from './queries';
import { ALL_TASKS, LAST_PREF } from './search';

/** The pipeline opened last while it still exists, else General, else the first one. Null when there is none. */
export function firstPipeline(pipelines: readonly Pipeline[]): string | null {
  const last = readPref<string | null>(LAST_PREF, null);
  return (pipelines.find((p) => p.id === last) ?? pipelines.find((p) => p.id === 'general') ?? pipelines[0])?.id ?? null;
}

/** Where `/tasks` lands: the pipeline opened last (firstPipeline), All tasks (ALL_TASKS) only when the person sees none.
    All tasks is never the one remembered, so `/tasks` goes back to the last pipeline. */
export function tasksHome(pipelines: readonly Pipeline[]): string {
  return firstPipeline(pipelines) ?? ALL_TASKS;
}
