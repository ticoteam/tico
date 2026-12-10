import { Link, useLocation, type LinkProps } from '@tanstack/react-router';
import type { ReactNode } from 'react';
import { Icon, type IconName } from '@/kit/Icon';
import { SECTIONS, sectionOf } from './model';

const at = (path: string) => path.replace(/^\/next(?=\/|$)/, '') || '/';
const to = (path: string) => path as LinkProps['to'];
const under = (base: string) => (path: string) => path === base || path.startsWith(`${base}/`);

interface Mode {
  id: string;
  label: string;
  icon: IconName;
  to: string;
  on: (path: string) => boolean;
  count?: 'improve';
}
/* The rail's modes after the Assistant's threads (tico/threads Dock draws the Inbox and the Assistant above): Tasks,
   then the sections (model.ts SECTIONS), each lit on every page of its own. Alignment carries Improve's count, which its
   strip shows on Improve's tab. Team is a section of its own under them (Team.tsx RailTeam). */
const MODES: Mode[] = [
  { id: 'tasks', label: 'Tasks', icon: 'tasks', to: '/tasks', on: (p) => ['/tasks', '/tags', '/needs-you'].some((b) => under(b)(p)) },
  ...SECTIONS.map((s) => ({
    id: s.id,
    label: s.label,
    icon: s.icon,
    to: s.to,
    on: (p: string) => sectionOf(p)?.id === s.id,
    count: s.pages.find((k) => k.count)?.count,
  })),
];

export interface DeskRailProps {
  can?: (page: string) => boolean;
  counts?: { support?: number; improve?: number };
  onHelp?: () => void;
  /** Tico support's popover is open: Help shows it pressed, and a press closes it */
  helpOpen?: boolean;
  /** over Help: the offline bar, or the newer desktop app */
  note?: ReactNode;
  /** under the modes: the Team section (RailTeam), which takes the room left above Help */
  team?: ReactNode;
}

/** The rail's lower half: Tasks and the sections, each a full-width page of its own, the Team section, and Help at the foot. */
export function DeskRail({ can = () => true, counts: c = {}, onHelp, helpOpen = false, note, team }: DeskRailProps) {
  const path = useLocation({ select: (l) => at(l.pathname) });
  return (
    <>
      <div className="desk-modes">
        {MODES.filter((m) => can(m.id)).map((m) => {
          const on = m.on(path);
          const n = m.count ? c[m.count] : undefined;
          return (
            <Link
              key={m.id}
              className={on ? 'desk-mode is-on' : 'desk-mode'}
              to={to(m.to)}
              aria-current={on ? 'page' : undefined}
              // lit by its section alone: the router would mark Company on Automations' /company/routines too
              activeOptions={{ exact: true }}
              aria-label={n ? `${m.label}, ${n}` : undefined}
              data-target={`nav:${m.id}`}
            >
              <Icon name={m.icon} />
              <span className="desk-mode-l">{m.label}</span>
              {n ? <span className="desk-n is-quiet">{n > 99 ? '99+' : n}</span> : null}
            </Link>
          );
        })}
      </div>
      {team}
      <span className="grow" />
      {note}
      {onHelp && (
        <button
          type="button"
          className={helpOpen ? 'desk-mode is-on' : 'desk-mode'}
          aria-label={c.support ? `Tico support, ${c.support} unread` : 'Tico support'}
          aria-expanded={helpOpen}
          onClick={onHelp}
        >
          <Icon name="help" />
          <span className="desk-mode-l">Help</span>
          {c.support ? <span className="desk-n is-quiet">{c.support}</span> : null}
        </button>
      )}
    </>
  );
}
