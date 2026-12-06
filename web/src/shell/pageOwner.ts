import { usePref } from '@/prefs';

/* Which page an address is (master plan P5): its key and name for `from_page` on every message written there
   (backend/page_owners.py check_from), and who answers in the shell's Agent bar:
   - 'page': a company page, owned by backend/page_owners.py PAGES[page] (an item's own owner first, then the page's,
     then the General Manager);
   - 'tico': a personal page (Calendar, Mail, the Inbox, Needs you, Learned, your threads): its chat is Tico itself;
   - null: the page is a chat already (a teammate's page, a thread, a task, a call) or not a page (the style guide).
   Every route maps here; web/src/shell/pageOwner.test.ts walks them all. */

export interface PageAt {
  /** The route key: a PAGES key when `owner` is 'page'. */
  page: string;
  label: string;
  owner: 'page' | 'tico' | null;
  /** What is open there (a doc, a pipeline, a task), as a pointer. */
  item?: { kind: string; id: string };
}

const decode = (s: string) => {
  try {
    return decodeURIComponent(s);
  } catch {
    return s;
  }
};

const page = (key: string, label: string, item?: PageAt['item']): PageAt => ({ page: key, label, owner: 'page', ...(item && { item }) });
const tico = (key: string, label: string): PageAt => ({ page: key, label, owner: 'tico' });
const chat = (key: string, label: string, item?: PageAt['item']): PageAt => ({ page: key, label, owner: null, ...(item && { item }) });

const COMPANY: Record<string, [string, string]> = {
  strategy: ['strategy', 'Strategy'],
  market: ['strategy', 'Market'],
  products: ['products', 'Products'],
  finance: ['finance', 'Finance'],
  risk: ['risk', 'Risk'],
  rules: ['rules', 'Rules'],
  routines: ['automations', 'Routines'],
  usage: ['usage', 'Usage'],
};
const MARKET = /^(?:\/next)?\/company\/market\/?$/;
const STRATEGY = /^(?:\/next)?\/company\/strategy\/?$/;
/** A channel or a KPI open beside Strategy's numbers: `?panel=channel:<slug>`, `kpi:<id>` or one of its forms, or Add
    KPI (`kpi-new`, on a goal `kpi-new:<goal>`), which has no item yet. The panels Strategy's address keeps
    (money/search.ts GROWTH_PANEL), `kpi-new:` included, which it reads as `kpi-new`. */
const GROWTH_PANEL = /^(channel|kpi|kpi-edit|kpi-place):(\S+)$|^kpi-new(?::\S*)?$/;
const LIBRARY: Record<string, [string, string]> = {
  docs: ['docs', 'Docs'],
  files: ['docs', 'Files'],
  pages: ['docs', 'Pages'],
  contacts: ['contacts', 'Contacts'],
  skills: ['skills', 'Skills'],
  tools: ['tools', 'Tools'],
};
/** A map's own entry for an address part: never one the object inherits ('constructor', '__proto__'). */
const own = (map: Record<string, [string, string]>, key: string | undefined) => (key !== undefined && Object.hasOwn(map, key) ? map[key] : undefined);

/** The page an address is; `search` (the address's search) names what is open there when the path does not: a file
    open over any page (`?file=`, files.view), the mail open in Mail (`?box=&open=`, as AgentBox names it), or a watch
    open in Market's place (`?watch=`), which is Listening's, so its owner answers there, or a channel or a KPI open
    beside Strategy's numbers, which are Growth's, so the Growth Manager does. */
export function pageAt(path: string, search = ''): PageAt {
  const q = new URLSearchParams(search);
  const watch = q.get('watch');
  const growth = STRATEGY.test(path) ? GROWTH_PANEL.exec(q.get('panel') ?? '') : null;
  const at =
    watch && MARKET.test(path)
      ? page('listening', 'Listening', { kind: 'automation', id: watch.slice(0, 200) })
      : growth
        ? page('growth', 'Growth', growth[1] && growth[2] ? { kind: growth[1] === 'channel' ? 'channel' : 'kpi', id: growth[2].slice(0, 200) } : undefined)
        : mapped(path);
  const file = q.get('file');
  if (file) return { ...at, item: { kind: 'file', id: file.slice(0, 200) } };
  const open = q.get('open');
  if (at.page === 'mail' && open) return { ...at, item: { kind: 'mail', id: `${q.get('box') ?? ''}/${open}`.slice(0, 200) } };
  return at;
}

function mapped(path: string): PageAt {
  const [top, a, b] = path.replace(/^\/next(?=\/|$)/, '').split('/').filter(Boolean).map(decode);
  switch (top) {
    case undefined:
      return page('tasks', 'Tasks');
    case 'tasks':
      if (!a || a === 'all') return b && b !== 'edit' ? chat('task', 'Task', { kind: 'task', id: b }) : page('tasks', 'Tasks');
      if (b && b !== 'edit') return chat('task', 'Task', { kind: 'task', id: b });
      return page('tasks', 'Tasks', { kind: 'pipeline', id: a });
    case 'task':
      return a ? chat('task', 'Task', { kind: 'task', id: a }) : page('tasks', 'Tasks');
    case 'needs-you':
      return tico('needs-you', 'Needs you');
    case 'inbox':
      return tico('inbox', 'Inbox');
    case 'roadmap':
      return page('roadmap', 'Roadmap');
    // Updates is part of Alignment: an old address lands there, and the page is Goals' (its owner key stays `goals`).
    case 'alignment':
    case 'updates':
      return page('goals', 'Alignment');
    case 'limits':
      return page('limits', 'Limits');
    case 'rules':
      return page('rules', 'Rules');
    case 'permissions':
      return page('settings', 'Permissions');
    case 'company': {
      if (a === 'strategy' && b === 'goals') return page('goals', 'Alignment');
      const [key, label] = own(COMPANY, a) ?? ['company', 'Company'];
      return page(key, label);
    }
    case 'library': {
      if (a && !own(LIBRARY, a)) return page('docs', 'Docs', { kind: 'doc', id: a });
      const [key, label] = own(LIBRARY, a ?? 'docs')!;
      return page(key, label);
    }
    case 'tags':
      return page('tags', 'Tags', a ? { kind: 'tag', id: a } : undefined);
    case 'settings': {
      if (a === 'style-guide') return chat('style-guide', 'Style guide');
      return page('settings', 'Settings');
    }
    case 'calendar':
      return tico('calendar', 'Calendar');
    case 'improve':
      return tico('improve', 'Improve');
    case 'learned':
      return tico('learned', 'Learned');
    case 'threads':
      if (a === 'messaging') return page('messaging', 'Messaging');
      if (a === 'mail') return tico('mail', 'Mail');
      if (!a || a === 'catch-up') return tico('threads', 'Threads');
      return chat('thread', 'Thread', { kind: 'thread', id: a });
    case 'team':
      return chat('teammate', 'Teammate', a ? { kind: 'teammate', id: a } : undefined);
    case 'call':
      return chat('call', 'Call', a ? { kind: 'call', id: a } : undefined);
    default:
      // dev pages, and an address no route has (its page says Not found)
      return chat(top.slice(0, 40), 'Page');
  }
}

/** The page context every message carries (`from_page`): the page's key and name, and what is open there as a pointer
    {kind, id} with no words, which the agent reads under its own rights (backend/page_owners.py check_from). */
export interface FromPage {
  page: string;
  label: string;
  item?: { kind: string; id: string };
}
export function fromPage(at: PageAt): FromPage {
  return { page: at.page, label: at.label, ...(at.item && { item: at.item }) };
}

/* The Agent bar's fold, per page per person, on this device: `{page: true}` folded by hand, `false` opened by hand.
   A page with no hand choice is open on a wide window (C.BAR_OPEN_AT and up) and folded under it and on a phone. An
   ask from the owner that waits on you opens it until you fold it again, on a computer of any width; a phone keeps the
   page up and the ask behind the Agent icon. */
const KEY = 'owner-bar.v1';
type Folds = Record<string, Record<string, boolean>>;

export function useBarFold(me: string | undefined, key: string): [boolean | undefined, (folded: boolean) => void] {
  const [all, setAll] = usePref<Folds>(KEY, {});
  const mine = (me && all && typeof all === 'object' ? all[me] : undefined) ?? {};
  const set = (folded: boolean) => {
    if (!me) return;
    setAll({ ...all, [me]: { ...mine, [key]: folded } });
  };
  return [typeof mine[key] === 'boolean' ? mine[key] : undefined, set];
}

/** Folded or open now: an ask waiting opens it; else the person's choice for this page; else open on a wide window. */
export const barFolded = (hand: boolean | undefined, ask: boolean, wide: boolean): boolean => (ask ? false : (hand ?? !wide));
