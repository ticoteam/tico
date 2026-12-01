/* Leading "(B)", "(F) (CA)", "(SHIP ASAP)", "(P0)" groups and a leading 🤖 are a board's own filing marks: a row drops
   them for display, with one separator after them ("-", "–", ":"). Only short upper-case code tags count, so words in
   brackets ("(Do not deploy) Publish the release") stay, and so does a "[SEC-004]" id. The stored title never changes. */
const LEAD = /^\s*(?:(?:\([A-Z0-9][A-Z0-9 _/-]{0,14}\)|🤖\uFE0F?)\s*)+(?:[-–:]\s*)?/u;

/** A task's title as a row shows it: its leading tags gone, or the title as it is when nothing else is left. */
export function stripTitleTags(title: string): string {
  const shown = title.replace(LEAD, '').trim();
  return shown || title;
}
