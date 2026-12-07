import { readPref } from '@/prefs';
import type { Pipeline } from './queries';
import { ALL_TASKS, LAST_PREF } from './search';

/** The pipeline opened last while it still exists, else General, else the first one. Null when there is none. */
export function firstPipeline(pipelines: readonly Pipeline[]): string | null {
  const last = readPref<string | null>(LAST_PREF, null);
  return (pipelines.find((p) => p.id === last) ?? pipelines.find((p) => p.id === 'general') ?? pipelines[0])?.id ?? null;
}

/** Where `/tasks` lands: All tasks (ALL_TASKS) when it was opened last or there is no pipeline, else firstPipeline's. */
export function tasksHome(pipelines: readonly Pipeline[]): string {
  if (readPref<string | null>(LAST_PREF, null) === ALL_TASKS) return ALL_TASKS;
  return firstPipeline(pipelines) ?? ALL_TASKS;
}
