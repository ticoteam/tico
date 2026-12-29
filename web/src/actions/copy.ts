import { SECTIONS } from '@/shell/desk/model';

// Every string a person reads from the base actions: titles (search rows, the catalog) and did lines.
export const goTo = 'Go to a page';
export const recentViews = 'Recent views';
export const openView = 'Open a recent view';
export const didGoTo = (name: string) => `Opened ${name}`;
export const openChat = 'Open a second chat';
export const didOpenChat = 'Opened the chat';
export const closeChat = 'Close the second chat';
export const didCloseChat = 'Closed the chat';
export const fold = 'Fold or open a sheet';
export const didFold = (name: string, folded: boolean | undefined) =>
  folded === false ? `Opened ${name}` : folded ? `Folded ${name}` : `Folded or opened ${name}`;
export const resetSizes = 'Reset sheet sizes';
export const didResetSizes = 'Sheet sizes reset';
export const openTask = 'Open a task';
export const didOpenTask = (n: number) => `Opened #${n}`;
export const filter = 'Filter the page';
export const didFilter = 'Filtered the page';
export const search = 'Search';
export const didSearch = (q: string | undefined) => (q ? `Searched for ${q}` : 'Opened Search');

export const sheetName: Record<string, string> = {
  tico: 'Tico',
  menu: 'the menu',
  widgets: 'the widgets',
  side: "the call's chat",
};

// Each section's own row heads its pages in search's Go to column, so the page at the section's address (Goals & Plans,
// Overview) is that row, named for the section.
const sectionPages = SECTIONS.flatMap((s) => [
  [s.to, s.label] as const,
  ...s.pages.filter((p) => p.to !== s.to).map((p) => [p.to, `${s.label}, ${p.label}`] as const),
]);

/** The menu's pages, for search rows and did lines: [path, name]. The sections' pages come from the desk's SECTIONS so
    the list cannot drift from the menu; every section is a row of its own.
    Tasks, Calendar and Inbox lead: they are what Go to shows before anything is typed. */
export const pages: ReadonlyArray<readonly [string, string]> = [
  ...new Map<string, string>([
    ['/tasks', 'Tasks'],
    ['/calendar', 'Calendar'],
    ['/inbox', 'Inbox'],
    ['/threads/mail', 'Mail'],
    ['/threads/messaging', 'Messaging'],
    ...sectionPages,
    ['/settings', 'Settings'],
  ]),
];
