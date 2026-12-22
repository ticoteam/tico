/** Vite's preload helper notes each file it asked for, and one that failed as if it had loaded: a later import of the
    same page adds no link and draws it without its styles. The note goes when the file fails, so the next import asks
    for it again (features/notices/recovery.ts). Null when Vite's helper is no longer written this way. */
export function askAgain(helper: string): string | null {
  const failed = /seen\[href\] = void 0;(?=\s*throw err;)/g;
  return helper.match(failed)?.length === 1 ? helper.replace(failed, 'delete seen[href];') : null;
}
