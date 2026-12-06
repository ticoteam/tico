import { useNavigate } from '@tanstack/react-router';
import { useMemo, type CSSProperties, type ReactNode } from 'react';
import { Avatar } from '@/kit/Avatar';
import { FlowMark } from '@/kit/FlowMark';
import { Icon } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import { ContextMenu } from '@/kit/Menu';
import { chatAddress, chatActor } from '@/lib';
import type { MenuMate, MenuNode, MenuTeam } from '@/shell/Menu';
import { useDesk } from './context';
import { flatOrg, lightsOf, type Light, type Ping } from './model';

/* The desk's Team column (tico-chat-first-t1.html): the company as a dark org chart, every row drawn. Only the
   teammates the open thread pings are lit, with a mark for each (a spinner while their task is open, the amber mark
   when one waits on you, a check when all are done); the one each reports to is half lit; everyone else sits back.
   A teammate's row opens your one chat with them in Tico's place (`?chat=`), and again closes it. The head's "+"
   starts a new chat (Message). Under 1280 the column is their faces alone (desk.css). */

export interface TeamProps {
  org: readonly MenuNode[];
  /** who the open thread pings, by actor id */
  pings: ReadonlyMap<string, Ping>;
  onMessage?: () => void;
  /** a team's Add teammate, Rules and Access, on a right click of the row that heads it */
  teamMenu?: (team: MenuTeam) => ReactNode;
  /** at the foot: the offline bar, or the newer desktop app */
  note?: ReactNode;
}

const MARK: Record<Ping, string> = { ask: 'waits on you', work: 'working', done: 'done' };

export function TeamColumn({ org, pings, onMessage, teamMenu, note }: TeamProps) {
  const navigate = useNavigate();
  // the chat in Tico's place, and whether a teammate's own page is open (a row then opens its chat over the root)
  const desk = useDesk();
  const chat = desk?.chat;
  const onPage = !!desk?.onPage;
  const rows = useMemo(() => flatOrg(org), [org]);
  const lights = useMemo(() => lightsOf(org, pings), [org, pings]);
  const open = chat ? chatActor(chat) : undefined;
  const toChat = (m: MenuMate) => {
    const to = chatAddress(m.id, m.kind);
    const shut = open === m.id || chat === to;
    if (onPage) void navigate({ to: '/', search: shut ? {} : { chat: to } } as never);
    else void navigate({ to: '.', search: ({ chat: _, ...rest }: Record<string, unknown>) => (shut ? rest : { ...rest, chat: to }) } as never);
  };
  return (
    <aside className="desk-team" aria-label="Team">
      <header className="desk-team-head">
        <b>Team</b>
        <span className="grow" />
        {onMessage && <IconButton icon="plus" label="Message" size="sm" quiet onClick={onMessage} />}
      </header>
      <div className="desk-org">
        {rows.map(({ node, depth }) => {
          const light = lights.get(node.key) ?? null;
          const row =
            node.kind === 'team' ? (
              <div className="desk-mate is-team" data-light={lightName(light)} style={{ '--depth': depth } as CSSProperties}>
                <span className="desk-face">
                  <Icon name="people" />
                </span>
                <span className="desk-name">{node.team.name}</span>
              </div>
            ) : (
              <button
                type="button"
                className={`desk-mate${open === node.mate.id ? ' is-open' : ''}`}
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
          const items = node.team && teamMenu ? teamMenu(node.team) : null;
          return <div key={node.key}>{items ? <ContextMenu items={items}>{row}</ContextMenu> : row}</div>;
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
