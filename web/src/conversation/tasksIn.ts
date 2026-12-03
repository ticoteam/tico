import { linksIn } from '@/kit/Markdown';
import { taskRefOf, withFileRefs } from './links';

/* Apart from links.ts, which the head's tracker loads on the first page: this one reads Markdown. */

/** The app's tasks a message's text links to, read from the links its Markdown draws, each once (taskRefOf). */
export function tasksIn(text: string, origin: string): string[] {
  const out = new Set<string>();
  for (const href of linksIn(withFileRefs(text), true)) {
    const key = taskRefOf(href, origin);
    if (key) out.add(key);
  }
  return [...out.values()];
}
