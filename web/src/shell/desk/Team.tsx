import { useNavigate } from '@tanstack/react-router';
import { useEffect, useMemo, useRef, type CSSProperties, type ReactNode } from 'react';
import { Avatar } from '@/kit/Avatar';
import { FlowMark } from '@/kit/FlowMark';
import { Icon } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import { ContextMenu, Menu as Drop } from '@/kit/Menu';
import { chatAddress, chatActor } from '@/lib';
import type { MenuMate, MenuNode, MenuTeam } from '@/shell/Menu';
import { revealTeam } from '@/shell/orgTree';
import { useDesk } from './context';
import { flatOrg, lightsOf, type Light, type Ping } from './model';

/* The desk's Team column (tico-chat-first-t1.html): the company as a dark org chart, every row drawn. Only the
   teammates the open thread pings are lit, with a mark for each (a spinner while their task is open, the amber mark
   when one waits on you, a check when all are done); the one each reports to is half lit; everyone else sits back.
   A teammate's row opens your one chat with them in Tico's place (`?chat=`), and again closes it. The head's "+"
   starts a new chat (Message), its phone a call (Call). A team's row has its More (Add teammate, Rules, Access), on a
   right click too. `?team=` (an old team link) brings the team's first row into view, marked. Under 1280 the column is their faces alone (desk.css). */

export interface TeamProps {
  org: readonly MenuNode[];
  /** who the open thread pings, by actor id */
  pings: ReadonlyMap<string, Ping>;
  onMessage?: () => void;
  onCall?: () => void;
  /** the team an old link names (`?team=`): its first row scrolled to and marked */
  reveal?: string;
  /** a team's Add teammate, Rules and Access: its More, and a right click of the row that heads it */
  teamMenu?: (team: MenuTeam) => ReactNode;
  /** at the foot: the offline bar, or the newer desktop app */
  note?: ReactNode;
}

const MARK: Record<Ping, string> = { ask: 'waits on you', work: 'working', done: 'done' };

export function TeamColumn({ org, pings, onMessage, onCall, reveal, teamMenu, note }: TeamProps) {
  const navigate = useNavigate();
  // the chat in Tico's place, and whether a teammate's own page is open (a row then opens its chat over the root)
  const desk = useDesk();
  const chat = desk?.chat;
  const onPage = !!desk?.onPage;
  const wide = !!desk?.wide;
  const rows = useMemo(() => flatOrg(org), [org]);
  // `?team=`: once the chart is read, its first row of the team into view, once while the address names it
  const named = useMemo(() => (reveal ? revealTeam(org, reveal).first : undefined), [org, reveal]);
  const revealed = useRef<string | undefined>(undefined);
  useEffect(() => {
    if (!reveal) revealed.current = undefined;
    if (!named || revealed.current === reveal) return;
    revealed.current = reveal;
    requestAnimationFrame(() => document.querySelector(`.desk-org [data-row="${CSS.escape(named)}"]`)?.scrollIntoView?.({ block: 'center' }));
  }, [named, reveal]);
  const lights = useMemo(() => lightsOf(org, pings), [org, pings]);
  const open = chat ? chatActor(chat) : undefined;
  const toChat = (m: MenuMate) => {
    const to = chatAddress(m.id, m.kind);
    const shut = !wide && (open === m.id || chat === to);
    // over a teammate's own page or a wide page (Tasks, a call), their chat takes Tico's place over the root
    if (onPage || wide) void navigate({ to: '/', search: shut ? {} : { chat: to } } as never);
    else void navigate({ to: '.', search: ({ chat: _, ...rest }: Record<string, unknown>) => (shut ? rest : { ...rest, chat: to }) } as never);
  };
  return (
    <aside className="desk-team" aria-label="Team">
      <header className="desk-team-head">
        <b>Team</b>
        <span className="grow" />
        {onMessage && <IconButton icon="plus" label="Message" size="sm" quiet onClick={onMessage} />}
        {onCall && <IconButton icon="call" label="Call" size="sm" quiet onClick={onCall} />}
      </header>
      <div className="desk-org">
        {rows.map(({ node, depth }) => {
          const light = lights.get(node.key) ?? null;
          const items = node.team && teamMenu ? teamMenu(node.team) : null;
          const hl = !!reveal && node.team?.id === reveal;
          const more = (label: string, cls: string, inner?: ReactNode) => (
            <Drop
              trigger={
                inner ? (
                  <button type="button" className={cls} aria-label={label} title={label} data-light={lightName(light)} style={{ '--depth': depth } as CSSProperties}>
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
                <div className={`desk-mate is-team${hl ? ' is-hl' : ''}`} data-light={lightName(light)} style={{ '--depth': depth } as CSSProperties}>
                  {teamInner}
                </div>
              )
            ) : (
              <button
                type="button"
                className={`desk-mate${open === node.mate.id ? ' is-open' : ''}${hl ? ' is-hl' : ''}`}
                data-light={lightName(light)}
                style={{ '--depth': depth } as CSSProperties}
                aria-label={light && light !== 'boss' ? `${node.mate.name}, ${MARK[light.lit]}` : node.mate.name}
                aria-pressed={open === node.mate.id}
                title={node.mate.name}
                onClick={() => toChat(node.mate)}
              >
                <span className="desk-face">
                  <Avatar decorative kind={node.mate.kind} name={node.mate.name} initials={node.mate.short} hue={node.mate.hue} size={22} />
                  {light && light !== 'boss' ? <PingMark ping={light.lit} /> : node.mate.needs ? <PingMark ping="ask" /> : null}
                </span>
                <span className="desk-name">{node.mate.name}</span>
              </button>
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

const lightName = (l: Light): string | undefined => (l === 'boss' ? 'boss' : l ? 'lit' : undefined);

function PingMark({ ping }: { ping: Ping }) {
  if (ping === 'ask') return <FlowMark size={10} className="desk-ping" label="Waits on you" />;
  if (ping === 'work') return <span className="desk-ping desk-spin" aria-hidden="true" />;
  return (
    <span className="desk-ping desk-done" aria-hidden="true">
      <Icon name="check" />
    </span>
  );
}
