/* The file `files.view` or `files.preview` opened over the page, or the doc `docs.preview` did, for FileViewerHost.
   Not in the address: a viewer over a task or a chat is a moment, and Back should not reopen it. */

export interface Viewing {
  /** The library file's id, or the doc's when `doc`. */
  file: string;
  /** A Library doc, read as its words, not a file. */
  doc?: boolean;
  version?: number;
  name: string;
  /** Shown whatever it is, in the full-screen layer (`files.preview`); without it only a picture shows. */
  full?: {
    mime: string;
    kind?: string;
    /** The file's own name, when the title is a caption: what it is reads from it (`lease.pdf`) and Download keeps it. */
    name?: string;
    size?: number | null;
    /** A message's own file (an attachment), read from this address: it is not one of the library's files. */
    url?: string;
  };
}

let now: Viewing | null = null;
const subs = new Set<() => void>();

export const viewing = {
  get: (): Viewing | null => now,
  set(next: Viewing | null) {
    now = next;
    for (const f of subs) f();
  },
  subscribe(f: () => void) {
    subs.add(f);
    return () => {
      subs.delete(f);
    };
  },
};
