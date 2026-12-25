import { useRouter } from '@tanstack/react-router';
import { useEffect, useSyncExternalStore } from 'react';

/* The open page's name, as the person reads it: the h1 in the page's sheet (a record's name, "Tasks", a thread's
   title). It is what the tab's title shows, and what a message to Tico says the person was looking at.
   Read when a route has drawn, and when a page's head says its name changed (`showPageName`): never by watching the
   page, whose chats change on every streamed word. */
const H1 = '.pane.page h1';
// Team's own page is a list, not a sheet of its kind; behind a teammate's view (inert) it names nothing
const TEAM = '.desk-ws:not([inert]) .desk-team h1';

export const pageName = (): string => (document.querySelector(H1) ?? document.querySelector(TEAM))?.textContent?.trim() ?? '';

let name = '';
const heard = new Set<() => void>();
const listen = (on: () => void) => {
  heard.add(on);
  return () => heard.delete(on);
};

/** A page's head names the page: its data arrived after the route drew, or it was renamed while open. */
export function showPageName(title: string | undefined): void {
  // a head still waiting for its name holds a blank, or nothing
  const next = title?.trim() ?? '';
  if (next === name) return;
  name = next;
  for (const on of heard) on();
}
const reread = () => showPageName(pageName());

/** The page's name, kept current: read again each time a route has drawn. */
export function usePageName(): string {
  // a part drawn alone (a test, a call window) has no router: the page's head still names the page
  const router = useRouter({ warn: false }) as ReturnType<typeof useRouter> | undefined;
  useEffect(() => {
    reread();
    return router?.subscribe('onRendered', reread);
  }, [router]);
  return useSyncExternalStore(listen, () => name, () => '');
}

