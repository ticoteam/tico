import type { MouseEvent } from 'react';
import { run } from '@/actions';
import { pointerOf } from './links';

/** A plain left click on a link to one of the app's files or pages opens it over the page (`files.view`) instead of
    leaving for Files; a modified or middle click, or any other link, goes on as a link. True when it took the click. */
export function openFileLink(e: MouseEvent<HTMLAnchorElement>, href: string): boolean {
  if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return false;
  if (/\/library\/(?:files|pages)\/?$/.test(location.pathname)) return false;
  const hit = pointerOf(href, location.origin);
  if (hit?.kind !== 'file') return false;
  e.preventDefault();
  void run('files.view', { file: hit.file }, { via: 'click' });
  return true;
}
