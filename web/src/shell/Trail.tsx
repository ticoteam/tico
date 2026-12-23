import { Link, useRouter, type LinkProps } from '@tanstack/react-router';
import { Fragment, createContext, use, useEffect, useState, type MouseEvent } from 'react';
import { Icon } from '@/kit/Icon';
import { stepBackIs, watchSteps } from '@/lib';
import { RecentViews } from './Recent';
import { decodePart as decode } from '@/lib/decode';

/* The trail over every page: the company, the section, any page in between, then the open page. Read from the address
   alone, plus the names it needs; the open page's own name (its h1, tico/pageName) ends it when the address does not
   already name it (a doc, a task, a file opened with `?file=`). Every part but the last is a link. */

export interface TrailPart {
  label: string;
  /** Where it goes; none for the open page, and for Team, which has no page of its own. */
  to?: string;
}

export interface TrailNames {
  company: string;
  pipelines?: readonly { id: string; name: string }[];
  /** The teammate `/team/<who>` names. */
  who?: string;
  /** The open page's name, its h1. */
  page: string;
}

/** Sections whose first page has a name of its own and no address of its own. */
const FIRST_PAGES: Record<string, string> = { '/company': 'Overview', '/alignment': 'Goals & Plans' };

/** "catch-up" → "Catch up": a fixed part of an address, as the menu names it. */
const words = (slug: string) => {
  const s = slug.replace(/-/g, ' ');
  return s.charAt(0).toUpperCase() + s.slice(1);
};

/* the fixed pages under a section; anything else there is one thing by its id (a thread) */
const THREADS = new Set(['mail', 'messaging']);

export function trailOf(path: string, n: TrailNames): TrailPart[] {
  const [top, a, b] = path
    .replace(/^\/next(?=\/|$)/, '')
    .split('/')
    .filter(Boolean)
    .map(decode);
  const parts: TrailPart[] = [{ label: n.company, to: '/' }];
  const add = (label: string, to?: string) => parts.push({ label, to });
  const at = (...s: string[]) => `/${s.map(encodeURIComponent).join('/')}`;
  let page = n.page;
  switch (top) {
    case undefined:
      break;
    case 'fleet':
      add('Home');
      break;
    case 'call':
      // a call is reached from the calendar (its meetings) and goes back there when it ends. Its title is always its
      // own last part, even one that reads like a part above it; before it has loaded it is still a call.
      add('Calendar', '/calendar');
      add(page || 'Call');
      page = '';
      break;
    case 'tasks':
      add('Tasks', '/tasks');
      // `all` holds the tasks with no pipeline of their own; `<pipeline>/<n>/<tab>`'s tab is the page's own tab row
      if (a && a !== 'all') add(n.pipelines?.find((p) => p.id === a)?.name ?? '', at('tasks', a));
      if (b === 'edit') add('Edit', at('tasks', a!, 'edit'));
      break;
    case 'needs-you':
    case 'inbox':
      add('Inbox', '/inbox');
      break;
    case 'company':
      // routines and listening live in the Automations section of the desk
      if (a === 'routines' || a === 'listening') {
        add('Automations', '/company/routines');
        add(words(a), at('company', a));
        break;
      }
      add('Company', '/company');
      if (a) add(words(a), at('company', a));
      // Risk's disputes is a page under it; other company pages' second part is a tab
      if (a === 'risk' && b) add(words(b), at('company', a, b));
      break;
    case 'library':
      if (a === 'contacts') {
        add('Company', '/company');
        add('Contacts', '/library/contacts');
        break;
      }
      add('Library', '/library');
      if (a === 'tools') {
        add('Apps', '/library/tools');
        break;
      }
      // a doc by its id is one of Files
      if (a === 'skills') add('Skills', '/library/skills');
      else if (a) add('Files', '/library/files');
      break;
    case 'team':
      add('Team');
      if (a) add(n.who ?? '', at('team', a));
      break;
    case 'threads':
      // /threads itself redirects to the Inbox, which lists every thread
      add('Inbox', '/inbox');
      if (a && THREADS.has(a)) add(words(a), at('threads', a));
      break;
    case 'alignment':
      add('Alignment', '/alignment');
      break;
    case 'improve':
      add('Alignment', '/alignment');
      add('Changes', '/improve');
      break;
    case 'permissions':
      add('Alignment', '/alignment');
      add('Access & Budgets', '/permissions');
      break;
    case 'rules':
      add('Alignment', '/alignment');
      add('Rules', '/rules');
      if (a === 'links') add('Links', '/rules/links');
      break;
    case 'settings':
      add('Settings', '/settings');
      if (a) add(words(a), at('settings', a));
      break;
    default:
      add(words(top), at(top));
  }
  const named = parts.filter((p) => p.label);
  if (page && !named.some((p) => p.label === page)) named.push({ label: page });
  const last = named.at(-1);
  if (last) named[named.length - 1] = { label: last.label };
  // a section on its own first page (Automations on Routines, Company on Overview) is no step up: its link is the page
  // already open. A file or a doc opened over a page keeps its link, which puts it away.
  return named.map((p, i) => {
    const next = parts.filter((x) => x.label)[i + 1];
    const same = p.to && (next?.to === p.to || (i === named.length - 2 && FIRST_PAGES[p.to] === page));
    return same ? { label: p.label } : p;
  });
}

/** The page an address names, before the page itself has: "Tasks", "Access & Budgets". None for one thing by its id (a
    task, a thread, a teammate), which only its own read can name. */
export function pageNamed(path: string): string | undefined {
  const here = path.replace(/^\/next(?=\/)/, '');
  const at = trailOf(here, { company: '', page: '\0' }).findLast((p) => p.to);
  return at?.to === here ? (FIRST_PAGES[here] ?? at.label) : undefined;
}

/** Whether the trail still waits for a name: the company's, a pipeline's, a teammate's, or the page's own where the
    address does not say it. */
export function trailWaits(path: string, n: TrailNames): boolean {
  const [top, a] = path
    .replace(/^\/next(?=\/|$)/, '')
    .split('/')
    .filter(Boolean);
  if (!n.company) return true;
  if (top === 'tasks' && a && a !== 'all' && !n.pipelines) return true;
  if (top === 'team' && a && !n.who) return true;
  return !n.page && !pageNamed(path);
}

/* addresses that only pass on to another page: nothing to go back up to */
const HOPS = new Set(['/', '/library']);

/** Where a phone's Back goes: up the trail one step, unless that step is a section that only passes on, or Team. */
export function upOf(parts: readonly TrailPart[]): Required<TrailPart> | undefined {
  const up = parts.at(-2);
  return up?.to && !HOPS.has(up.to) ? { label: up.label, to: up.to } : undefined;
}

/** The trail the frame draws, for a page's head (a phone's Back). Empty outside the frame. */
export const TrailContext = createContext<readonly TrailPart[]>([]);
export const useTrail = () => use(TrailContext);

/** The company and the chevron after it, which a narrow window leaves out (TitleBar.css). */
const CO = 'shell-trail-co';

/** Whether the open page's trail still waits for a name or for the page itself (`trailWaits`). */
export const TrailWaits = createContext(false);
/** How long the trail holds for the names it waits on. */
const HOLD = 1500;

/* The trail as drawn: while the next one waits for its names, the last one whole, so it changes once and not part by
   part. Undefined with none to keep (the app has just opened). */
function useHeld(parts: readonly TrailPart[]): readonly TrailPart[] | undefined {
  const waits = use(TrailWaits);
  const [late, setLate] = useState(false);
  const [whole, setWhole] = useState<readonly TrailPart[]>();
  const holds = waits && !late;
  const text = (p: readonly TrailPart[] | undefined) => JSON.stringify(p);
  if (!holds && text(whole) !== text(parts)) setWhole(parts);
  useEffect(() => {
    if (!waits) return;
    const t = setTimeout(() => setLate(true), HOLD);
    return () => {
      clearTimeout(t);
      setLate(false);
    };
  }, [waits]);
  return holds ? whole : parts;
}

/* The trail on the frame's ground, over the sheets: "TIDY › Tasks › Legal › <task>". A part goes where the menu
   would; when the step before in history is that very page, it goes back to it instead, so a board comes back with its
   filters and place. */
export function Trail({ parts: next }: { parts: readonly TrailPart[] }) {
  const held = useHeld(next);
  const parts = held ?? next;
  const router = useRouter();
  useEffect(() => watchSteps(router), [router]);
  const back = (e: MouseEvent, to: string) => {
    if (e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0 || !stepBackIs(router, to)) return;
    e.preventDefault();
    router.history.back();
  };
  return (
    <nav className={held ? 'shell-trail' : 'shell-trail is-waiting'} aria-label="Breadcrumb">
      {/* Recent views, left of the first part: the top bar's first stop */}
      <RecentViews />
      {parts.map((p, i) => (
        <Fragment key={i}>
          {i > 0 && <Icon name="chevron" className={i === 1 ? CO : undefined} />}
          {p.to ? (
            <Link to={p.to as LinkProps['to']} activeOptions={{ exact: true }} className={i ? undefined : CO} title={p.label} onClick={(e) => back(e, p.to!)}>
              {p.label}
            </Link>
          ) : (
            <span title={p.label} aria-current={i === parts.length - 1 ? 'page' : undefined}>
              {p.label}
            </span>
          )}
        </Fragment>
      ))}
    </nav>
  );
}
