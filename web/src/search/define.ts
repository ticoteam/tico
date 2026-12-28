import type { IconName } from '@/kit/Icon';

/* What a feature adds to search: `features/<area>/search.ts` exports `defineSearch({...})`. Every hit is an action
   with its input, so choosing one goes through the same dispatch as a click (via 'search'). */

/** Before the title: a face (the mock's `.av av-22`) or a kind icon (the mock's `.tl-kind`). Plain data, so a hit can
    be remembered in Recent. */
export type Lead = { icon: IconName } | { face: { initials: string; hue: number; bot?: boolean; name?: string } };

export interface SearchHit {
  /** Stable for the thing it names ('task:412'); Recent keeps one of each. */
  key: string;
  title: string;
  /** The thing's own name, when the title says more or less: "Billing" for "Settings, Billing", "#412" for a task.
      Ranking reads it beside the title. */
  name?: string;
  /** What else it is called, never shown: "dark mode" for Appearance. A word of it finds the hit, after any found by name. */
  words?: string;
  /** The right column: a stage, a time, a team. */
  meta?: string;
  /** A task that is finished: listed after the open ones, under a divider and muted (done with a ✓). */
  ended?: 'done' | 'closed';
  /** A task's number: shown beside the title only when it is what was searched for. */
  number?: number;
  /** Where it lives (a task's pipeline): shown after the title only when another row has the same title. */
  aside?: string;
  /** The words it was found by (a file's text around the word searched), shown muted after the title. */
  excerpt?: string;
  lead?: Lead;
  /** The action choosing it runs. */
  run: { id: string; input: unknown };
}

export interface SearchProvider {
  /** The group's name: "Tasks", "Threads", "Files". */
  group: string;
  /** Lower comes first. */
  order: number;
  /** Added to its best hit when the groups are ranked (results.ts rank): a teammate by name comes before a file or a
      task that is named after them. */
  boost?: number;
  /** It asks the server: the dialog waits for a pause in the typing before calling it. */
  remote?: boolean;
  /** From the cache where it can; a server search should go through the one cache too. */
  find(q: string, signal: AbortSignal): SearchHit[] | Promise<SearchHit[]>;
}

/* Its own module, with nothing heavy behind it: every search.ts imports it, and providers.ts loads those. */
export const defined = new WeakSet<object>();

export function defineSearch(p: SearchProvider): SearchProvider {
  defined.add(p);
  return p;
}

