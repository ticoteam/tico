/** A task read's URL without the task page's own opt-ins (`view=detail` on the task, `versions=latest` on its files, an
    open file's `file=` on its versions read), so a test's fake server answers it by what it reads. queries.wire.test.ts
    holds the URLs as sent. */
export const plainTaskUrl = (url: string): string => url.replace(/\?view=detail$/, '').replace(/&(versions=latest|file=[^&]*)$/, '');
