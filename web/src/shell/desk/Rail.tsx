import { Link, useLocation, type LinkProps } from '@tanstack/react-router';
import type { ReactNode } from 'react';
import { Icon, type IconName } from '@/kit/Icon';
import { KIDS } from '@/shell/Menu';
import { isCompany } from './model';

const at = (path: string) => path.replace(/^\/next(?=\/|$)/, '') || '/';
const to = (path: string) => path as LinkProps['to'];
const under = (base: string) => (path: string) => path === base || path.startsWith(`${base}/`);

interface Mode {
  id: string;
  label: string;
  icon: IconName;
  to: string;
  on: (path: string) => boolean;
}
/* The rail's modes after the Assistant's threads (tico/threads Dock draws the Inbox and the Assistant above); Team is a
   section of its own under them (Team.tsx RailTeam). */
const MODES: Mode[] = [
  { id: 'tasks', label: 'Tasks', icon: 'tasks', to: '/tasks', on: (p) => ['/tasks', '/roadmap', '/tags', '/needs-you'].some((b) => under(b)(p)) },
  { id: 'company', label: 'Company', icon: 'company', to: '/company', on: isCompany },
];

export interface DeskRailProps {
  can?: (page: string) => boolean;
  counts?: { support?: number };
  onHelp?: () => void;
  /** over Help: the offline bar, or the newer desktop app */
  note?: ReactNode;
  /** under the modes: the Team section (RailTeam), which takes the room left above Help */
  team?: ReactNode;
}

/** The rail's lower half: Tasks and Company, each a full-width page of its own, the Team section, and Help at the foot. */
export function DeskRail({ can = () => true, counts: c = {}, onHelp, note, team }: DeskRailProps) {
  const path = useLocation({ select: (l) => at(l.pathname) });
  return (
    <>
      <div className="desk-modes">
        {MODES.filter((m) => can(m.id)).map((m) => {
          const on = m.on(path);
          return (
            <Link key={m.id} className={on ? 'desk-mode is-on' : 'desk-mode'} to={to(m.to)} aria-current={on ? 'page' : undefined}>
              <Icon name={m.icon} />
              <span className="desk-mode-l">{m.label}</span>
            </Link>
          );
        })}
      </div>
      {team}
      <span className="grow" />
      {note}
      {onHelp && (
        <button type="button" className="desk-mode" aria-label={c.support ? `Tico support, ${c.support} unread` : 'Tico support'} onClick={onHelp}>
          <Icon name="help" />
          <span className="desk-mode-l">Help</span>
          {c.support ? <span className="desk-n is-quiet">{c.support}</span> : null}
        </button>
      )}
    </>
  );
}

interface Sub {
  id: string;
  label: string;
  to: string;
  icon?: IconName;
  count?: 'improve';
}
/* Company's pages, Overview first; the company module pages (Menu's KIDS) last, in the old menu's order. */
const SUBS: Sub[] = [
  { id: 'company', label: 'Overview', to: '/company' },
  { id: 'rules', label: 'Rules', to: '/rules', icon: 'rules' },
  { id: 'calendar', label: 'Calendar', to: '/calendar' },
  { id: 'library', label: 'Library', to: '/library' },
  { id: 'alignment', label: 'Alignment', to: '/alignment' },
  { id: 'improve', label: 'Improve', to: '/improve', count: 'improve' },
  { id: 'company/routines', label: 'Automations', to: '/company/routines' },
  { id: 'permissions', label: 'Permissions', to: '/permissions' },
  { id: 'limits', label: 'Limits', to: '/limits' },
  ...(KIDS.company ?? []).filter((k) => k !== 'Routines').map((k) => ({ id: `company/${k.toLowerCase()}`, label: k, to: `/company/${k.toLowerCase()}` })),
];

export interface CompanyStripProps {
  can?: (page: string) => boolean;
  counts?: { improve?: number };
}

/** Company's strip of pages over each of them, and Library's own pages under it on Library; nothing on any other page
    (a phone draws it over every page, Frame). */
export function CompanyStrip({ can = () => true, counts: c = {} }: CompanyStripProps) {
  const path = useLocation({ select: (l) => at(l.pathname) });
  if (!isCompany(path)) return null;
  const onOf = (t: string) => (t === '/company' ? path === '/company' || path === '/company/' : under(t)(path));
  const library = under('/library')(path)
    ? (KIDS.library ?? []).filter((k) => can(`library/${k.toLowerCase()}`)).map((k) => ({ id: k, label: k, to: `/library/${k.toLowerCase()}` }))
    : [];
  const row = (items: Sub[], label: string, cls: string) => (
    <nav className={`page-tabs pk-tabs desk-kids ${cls}`} aria-label={label}>
      <div className="docs">
        {items.map((k) => {
          const on = onOf(k.to);
          const n = k.count ? c[k.count] : undefined;
          return (
            <Link key={k.to} className={on ? 'doc-tab is-on' : 'doc-tab'} to={to(k.to)} aria-current={on ? 'page' : undefined} aria-label={n ? `${k.label}, ${n}` : undefined}>
              {k.icon ? <Icon name={k.icon} /> : null}
              <span data-t={k.label}>{k.label}</span>
              {n ? <span className="desk-kid-n">{n > 99 ? '99+' : n}</span> : null}
            </Link>
          );
        })}
      </div>
    </nav>
  );
  return (
    <>
      {row(SUBS.filter((s) => can(s.id)), 'Company pages', 'is-company')}
      {library.length ? row(library, 'Library pages', 'is-library') : null}
    </>
  );
}
