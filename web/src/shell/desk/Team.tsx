import { Link, type LinkProps } from '@tanstack/react-router';
import { use, useEffect, useMemo, useRef, type CSSProperties, type ReactNode } from 'react';
import { Avatar } from '@/kit/Avatar';
import { Icon } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import { ContextMenu, Menu as Drop } from '@/kit/Menu';
import { MateLive, type MenuMate, type MenuNode, type MenuTeam } from '@/shell/Menu';
import { revealTeam } from '@/shell/orgTree';
import { useSheet } from '@/shell/Sheet';
import { flatOrg } from './model';

/* The desk's Team page, the Workspace's own at `/`: the company as an org chart, every row drawn and readable. The one
   live mark is a spinner on a teammate whose turn runs now. A teammate's row opens their view (`/team/<who>`: your chat
   with them beside their page). The head's "+" starts a new chat (Message), its phone a call (Call). A team's row has
   its More (Add teammate, Rules, Access), on a right click too. `?team=` (an old team link) brings the team's first row
   into view, marked. */

export interface TeamProps {
  org: readonly MenuNode[];
  onMessage?: () => void;
  onCall?: () => void;
  /** the team an old link names (`?team=`): its first row scrolled to and marked */
  reveal?: string;
  /** a team's Add teammate, Rules and Access: its More, and a right click of the row that heads it */
  teamMenu?: (team: MenuTeam) => ReactNode;
  /** at the foot: the offline bar, or the newer desktop app */
  note?: ReactNode;
}

const to = (path: string) => path as LinkProps['to'];

export function TeamColumn({ org, onMessage, onCall, reveal, teamMenu, note }: TeamProps) {
  const rows = useMemo(() => flatOrg(org), [org]);
  const { close } = useSheet();
  // `?team=`: once the chart is read, its first row of the team into view, once while the address names it
  const named = useMemo(() => (reveal ? revealTeam(org, reveal).first : undefined), [org, reveal]);
  const revealed = useRef<string | undefined>(undefined);
  useEffect(() => {
    if (!reveal) revealed.current = undefined;
    if (!named || revealed.current === reveal) return;
    revealed.current = reveal;
    requestAnimationFrame(() => document.querySelector(`.desk-org [data-row="${CSS.escape(named)}"]`)?.scrollIntoView?.({ block: 'center' }));
  }, [named, reveal]);
  return (
    <aside className="desk-team pane" aria-label="Team">
      <header className="desk-team-head">
        <b>Team</b>
        <span className="grow" />
        {onMessage && <IconButton icon="plus" label="Message" size="sm" quiet onClick={onMessage} />}
        {onCall && <IconButton icon="call" label="Call" size="sm" quiet onClick={onCall} />}
        {close && <IconButton icon="close" label="Close" size="sm" quiet onClick={close} />}
      </header>
      <div className="desk-org">
        {rows.map(({ node, depth }) => {
          const items = node.team && teamMenu ? teamMenu(node.team) : null;
          const hl = !!reveal && node.team?.id === reveal;
          const style = { '--depth': depth } as CSSProperties;
          const more = (label: string, cls: string, inner?: ReactNode) => (
            <Drop
              trigger={
                inner ? (
                  <button type="button" className={cls} aria-label={label} title={label} style={style}>
                    {inner}
                  </button>
                ) : (
                  <IconButton icon="more" label={label} size="sm" quiet className={cls} />
                )
              }
              side="bottom"
              align="end"
            >
              {items}
            </Drop>
          );
          const teamInner = node.kind === 'team' && (
            <>
              <span className="desk-face">
                <Icon name="people" />
              </span>
              <span className="desk-name">{node.team.name}</span>
            </>
          );
          const row =
            node.kind === 'team' ? (
              // a team's own row is its More: Add teammate, Rules, Access
              items ? (
                more(`More for ${node.team.name}`, `desk-mate is-team${hl ? ' is-hl' : ''}`, teamInner)
              ) : (
                <div className={`desk-mate is-team${hl ? ' is-hl' : ''}`} style={style}>
                  {teamInner}
                </div>
              )
            ) : (
              <Mate mate={node.mate} hl={hl} style={style} />
            );
          return (
            <div key={node.key} className="desk-line" data-row={node.key}>
              {items ? <ContextMenu items={items}>{row}</ContextMenu> : row}
              {/* a teammate who heads a team: the team's More beside their row */}
              {items && node.kind !== 'team' ? more(`More for ${node.team!.name}`, 'desk-more') : null}
            </div>
          );
        })}
      </div>
      {note}
    </aside>
  );
}

/** A teammate's row: their face, with a spinner while their turn runs (read by the row itself, so a turn starting or
    ending redraws it alone), and their name; it opens their view. */
function Mate({ mate, hl, style }: { mate: MenuMate; hl: boolean; style: CSSProperties }) {
  const useLive = use(MateLive);
  const working = useLive(mate.id) || !!mate.live;
  return (
    <Link
      to={to(mate.to)}
      className={`desk-mate${hl ? ' is-hl' : ''}`}
      style={style}
      aria-label={working ? `${mate.name}, working` : mate.name}
      title={mate.name}
    >
      <span className="desk-face">
        <Avatar decorative kind={mate.kind} name={mate.name} initials={mate.short} hue={mate.hue} size={22} />
        {working ? <span className="desk-ping desk-spin" aria-hidden="true" /> : null}
      </span>
      <span className="desk-name">{mate.name}</span>
    </Link>
  );
}
