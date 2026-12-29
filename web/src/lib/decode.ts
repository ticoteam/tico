/** A URI part decoded, or the part as it is when its escapes are malformed (`50%off`, `%ZZ`): an address someone
    typed must never throw while a page draws. */
export function decodePart(s: string): string {
  try {
    return decodeURIComponent(s);
  } catch {
    return s;
  }
}

/** A URI part decoded, or '' when its escapes are malformed (so a broken escape names nothing). */
export function decodePartOrEmpty(s: string): string {
  try {
    return decodeURIComponent(s);
  } catch {
    return '';
  }
}
