import type { MouseEvent } from 'react';
import { run } from '@/actions';
import { Link, type LinkProps } from '@/kit/Link';

/** A click that opens in place: the main button with no key held (a new tab, a window or a download are the link's). */
export const plainClick = (e: MouseEvent) => e.button === 0 && !e.metaKey && !e.ctrlKey && !e.shiftKey && !e.altKey;

/** Where a file lives in Library › Files: what a new-tab click on a FileLink opens. */
export const filesHref = (file: string, version?: number) => `/library/files?${new URLSearchParams(version ? { file, v: String(version) } : { file }).toString()}`;

/** A link to one of the library's files from anywhere: a plain click opens it over the page (`files.preview`), never
    leaving for Files; a new-tab or modified click follows the link to its place in Files. */
export function FileLink({ file, version, onClick, ...rest }: Omit<LinkProps, 'href'> & { file: string; version?: number }) {
  const open = (e: MouseEvent<HTMLAnchorElement>) => {
    onClick?.(e);
    if (e.defaultPrevented || !plainClick(e)) return;
    e.preventDefault();
    void run('files.preview', version ? { file, version } : { file }, { via: 'click' });
  };
  return <Link {...rest} href={filesHref(file, version)} onClick={open} />;
}
