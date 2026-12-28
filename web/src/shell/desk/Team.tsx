import { Link, type LinkProps } from '@tanstack/react-router';
import { use, useEffect, useMemo, useRef, type CSSProperties, type ReactNode } from 'react';
import { Avatar } from '@/kit/Avatar';
import { Icon } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import { ContextMenu, Menu as Drop } from '@/kit/Menu';
import { Pill } from '@/kit/Pill';
import { SkeletonRows } from '@/kit/Skeleton';
import { Tooltip } from '@/kit/Tooltip';
import { ReadFault, type FailedRead } from '@/pagekinds';
import { readPref, usePref, writePref } from '@/prefs';
import { MateLive, MateRecent, type MenuMate, type MenuNode, type MenuTeam } from '@/shell/Menu';
import { revealTeam } from '@/shell/orgTree';
import { useSheet } from '@/shell/Sheet';
import { flatOrg, recentMates, TEAM_SEEN_PREF as SEEN_PREF, TEAM_SHUT_PREF as SHUT_PREF, TEAM_SORT_PREF as SORT_PREF, viewKey, type TeamSort as Sort } from './model';

/* The company as an org chart, every row drawn and readable: the Team page (`/team`) and the rail's Team section. The
   one live mark is a thin breathing ring round the face of a teammate whose turn runs now. A teammate's row opens their view (`/team/<who>`, a
   modal over the stage). "+" starts a new chat (Message), the phone a call (Call). A team's row has its More (Add
   teammate, Rules, Access), on a right click too. `?team=` (an old team link) brings the team's first row into view,
   marked. */

export interface TeamProps {
  /** none while the directory is first read */
  org?: readonly MenuNode[];
  onMessage?: () => void;
  onCall?: () => void;
  /** the team an old link names (`?team=`): its first row scrolled to and marked */
  reveal?: string;
  /** a team's Add teammate, Rules and Access: its More, and a right click of the row that heads it */
  teamMenu?: (team: MenuTeam) => ReactNode;
  /** the directory's read once it failed: said in place of the rows */
  fault?: FailedRead;
}

const to = (path: string) => path as LinkProps['to'];

export function TeamColumn({ org, onMessage, onCall, reveal, teamMenu, fault }: TeamProps) {
  const { close } = useSheet();
  return (
    <aside className="desk-team pane" aria-label="Team">
      <header className="desk-team-head">
        <h1>Team</h1>
        <span className="grow" />
        {onMessage && <IconButton icon="plus" label="Message" size="sm" quiet onClick={onMessage} />}
        {onCall && <IconButton icon="call" label="Call" size="sm" quiet onClick={onCall} />}
        {close && <IconButton icon="close" label="Close" size="sm" quiet onClick={close} />}
      </header>
      {fault ? (
        <ReadFault what="Team" reads={[fault]} variant="primary" />
      ) : org ? (
        <OrgRows org={org} reveal={reveal} teamMenu={teamMenu} />
      ) : (
        <SkeletonRows label="Loading your team" />
      )}
    </aside>
  );
}

/** `tico-next:desk.team.open.v1`: the rail's Team section is open (it is, at first). */
const OPEN_PREF = 'desk.team.open.v1';
const SEEN_KEEP = 200;

/** A teammate's view opened now: their row rises to the top of the rail's Recent list. */
export function noteTeammate(path: string): void {
  const seen = readPref<Record<string, number>>(SEEN_PREF, {});
  const kept = Object.entries({ ...seen, [viewKey(path)]: Date.now() })
    .sort((a, b) => b[1] - a[1])
    .slice(0, SEEN_KEEP);
  writePref(SEEN_PREF, Object.fromEntries(kept));
}

const NOBODY: readonly MenuNode[] = [];

/** The rail's Team section: a header that folds it, with Message, Call and an Org/Recent flip icon; under it the org
    chart or every teammate with the ones you were last with on top. Its list scrolls in the rail's room above Help. */
export function RailTeam({ org = NOBODY, onMessage, onCall, reveal, teamMenu, fault }: TeamProps) {
  const [open, setOpen] = usePref<boolean>(OPEN_PREF, true);
  const [sort, setSort] = usePref<Sort>(SORT_PREF, 'org');
  const [seen] = usePref<Record<string, number>>(SEEN_PREF, {});
  const useRecent = use(MateRecent);
  const dms = useRecent(open && sort === 'recent');
  const recent = useMemo(() => (sort === 'recent' ? recentMates(org, dms, seen) : []), [sort, org, dms, seen]);
  return (
    <section className={open ? 'desk-tm is-open' : 'desk-tm'} aria-label="Team">
      <div className="desk-tm-head">
        <button type="button" className="desk-mode desk-tm-fold" aria-expanded={open} onClick={() => setOpen(!open)}>
          <Icon name="chevron" />
          <span className="desk-mode-l">Team</span>
        </button>
        {onMessage && <IconButton icon="plus" label="Message" size="sm" quiet onClick={onMessage} />}
        {onCall && <IconButton icon="call" label="Call" size="sm" quiet onClick={onCall} />}
        {open && (
          <Tooltip label={sort === 'org' ? 'Org chart. Click for Recent' : 'Recent. Click for Org chart'}>
            <button
              type="button"
              className="ib ib-sm desk-tm-flip"
              aria-label={sort === 'org' ? 'Ordered as the org chart. Show recent first' : 'Ordered by recent. Show the org chart'}
              onClick={() => setSort(sort === 'org' ? 'recent' : 'org')}
            >
              <Icon name={sort === 'org' ? 'org' : 'clock'} />
            </button>
          </Tooltip>
        )}
      </div>
      {open &&
        (fault ? (
          <p className="desk-tm-fault" role="alert">
            <ReadFault what="Team" reads={[fault]} inline />
          </p>
        ) : sort === 'org' ? (
          <OrgRows org={org} reveal={reveal} teamMenu={teamMenu} fold />
        ) : (
          <div className="desk-org">
            {recent.map((m) => (
              <div key={m.id} className="desk-line" data-row={m.id}>
                <Mate mate={m} hl={false} style={{ '--depth': 0 } as CSSProperties} />
              </div>
            ))}
          </div>
        ))}
    </section>
  );
}

/** The chart's rows, each indented by its depth; `?team=` brings its team's first row into view, once while the
    address names it. With `fold` (the rail) a row with reports has a chevron that closes it, and a closed row shows how
    many are under it; every row is open until the person closes it, and a team the address names is opened down to. */
function OrgRows({ org, reveal, teamMenu, fold = false }: Required<Pick<TeamProps, 'org'>> & Pick<TeamProps, 'reveal' | 'teamMenu'> & { fold?: boolean }) {
  const [shut, setShut] = usePref<Record<string, boolean>>(SHUT_PREF, {});
  const closed = (key: string) => fold && shut[key] === true;
  const rows = useMemo(() => flatOrg(org, fold ? (k) => shut[k] === true : undefined), [org, fold, shut]);
  const box = useRef<HTMLDivElement>(null);
  const named = useMemo(() => (reveal ? revealTeam(org, reveal) : undefined), [org, reveal]);
  const revealed = useRef<string | undefined>(undefined);
  useEffect(() => {
    if (!reveal) revealed.current = undefined;
    const first = named?.first;
    if (!first || revealed.current === reveal) return;
    revealed.current = reveal;
    if (fold && named.open.some((k) => shut[k])) setShut({ ...shut, ...Object.fromEntries(named.open.map((k) => [k, false])) });
    requestAnimationFrame(() => box.current?.querySelector(`[data-row="${CSS.escape(first)}"]`)?.scrollIntoView?.({ block: 'center' }));
  }, [named, reveal, fold, shut, setShut]);
  return (
    <div className="desk-org" ref={box}>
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
        const who = node.kind === 'team' ? node.team.name : node.mate.name;
        const isShut = closed(node.key);
        return (
          <div key={node.key} className="desk-line" data-row={node.key} style={style}>
            {items ? <ContextMenu items={items}>{row}</ContextMenu> : row}
            {/* a teammate who heads a team: the team's More beside their row */}
            {items && node.kind !== 'team' ? more(`More for ${node.team!.name}`, 'desk-more') : null}
            {fold && node.kids.length ? (
              <button
                type="button"
                className="desk-fold"
                aria-expanded={!isShut}
                aria-label={isShut ? `${node.size} under ${who}` : `Fold ${who}'s reports`}
                title={isShut ? `${node.size} under ${who}` : undefined}
                onClick={() => setShut({ ...shut, [node.key]: !isShut })}
              >
                {isShut ? <span className="desk-fold-n">{node.size}</span> : null}
                <Icon name="chevron" />
              </button>
            ) : null}
          </div>
        );
      })}
    </div>
  );
}

/** A teammate's row: their face, ringed while their turn runs (read by the row itself, so a turn starting or ending
    redraws it alone), and their name; it opens their view, and is lit while that view is open. */
function Mate({ mate, hl, style }: { mate: MenuMate; hl: boolean; style: CSSProperties }) {
  const useLive = use(MateLive);
  const working = useLive(mate.id) || !!mate.live;
  return (
    <Link
      to={to(mate.to)}
      className={`desk-mate${hl ? ' is-hl' : ''}`}
      style={style}
      aria-label={[mate.name, working && 'working', mate.paused && 'paused'].filter(Boolean).join(', ')}
      title={mate.name}
    >
      <span className="desk-face">
        <Avatar decorative kind={mate.kind} name={mate.name} initials={mate.short} hue={mate.hue} size={22} live={working} />
      </span>
      <span className="desk-name">{mate.name}</span>
      {mate.paused && <Pill flag>Paused</Pill>}
    </Link>
  );
}
