import { useQuery } from '@tanstack/react-query';
import { useRouterState } from '@tanstack/react-router';
import { ticoRoomQuery } from '@/conversation';
import { useActor } from '@/data';
import { flowQuery, useFlowListLive, useForYouCount } from '@/features/tasks/routing';
import { Avatar } from '@/kit/Avatar';
import { FlowMark } from '@/kit/FlowMark';
import { Link } from '@/kit/Link';
import { Tooltip, TooltipGroup } from '@/kit/Tooltip';
import { foldSheet } from '@/shell';
import { askLines, openAsk, type AskLine } from './AskStrip';
import './yourTurn.css';

/* Tico's bar on a desktop (J1c, Dec 2), under its Dot: what waits on you, as the faces of who asks, each with the
   amber mark on its corner. The same rows as Tico's head strip (AskStrip, For you's read, in its order), up to MAX (3,
   so a short window keeps the menu's foot); a face opens as the strip's row does (openAsk): its task over the page
   (`/task/<n>` opens as `?task=`), an ask's sheet, or its chat at the Confirm card's message, in Tico's own chat too.
   "+N" opens Tico, whose head lists them all. Needs you's whole list is read only once something waits (its count
   first), as the Agent bar reads it. Nothing waiting: nothing drawn. */

export const MAX_FACES = 3;

const openTico = (e?: { detail?: number }) => {
  try {
    foldSheet('tico', false, e);
  } catch {
    // no sheets drawn
  }
};

function Face({ line }: { line: AskLine }) {
  const who = useActor(line.who ?? undefined);
  const kind = who?.kind ?? (line.who?.startsWith('bot:') ? 'agent' : 'person');
  const name = who?.name ?? (kind === 'agent' ? 'Agent' : 'Person');
  const label = line.title || line.line;
  const face = (
    <>
      <Avatar decorative kind={kind} name={name} hue={who?.hue} size={22} />
      <FlowMark size={8} className="yt-mark" label="Your turn" />
    </>
  );
  // an item waiting in Tico's own chat: Tico opens on it
  const go = (e: { detail?: number }) => {
    openTico(e);
    openAsk(line);
  };
  return (
    <Tooltip label={label} side="right">
      {line.href ? (
        <Link className="yt-face" href={line.href} aria-label={label} onClick={() => openAsk(line)}>
          {face}
        </Link>
      ) : (
        <button type="button" className="yt-face" aria-label={label} onClick={go}>
          {face}
        </button>
      )}
    </Tooltip>
  );
}

export function YourTurn() {
  const opened = useRouterState({ select: (s) => s.resolvedLocation !== undefined });
  const listLive = useFlowListLive();
  const count = useForYouCount(opened);
  const room = useQuery(ticoRoomQuery).data;
  const flow = useQuery({ ...flowQuery, enabled: opened && (listLive || (count ?? 0) > 0) });
  const lines = flow.data ? askLines(flow.data, room) : [];
  if (!lines.length) return null;
  const more = lines.length - MAX_FACES;
  return (
    <TooltipGroup>
      <ul className="yt" aria-label="Your turn">
        {lines.slice(0, MAX_FACES).map((l) => (
          <li key={l.key}>
            <Face line={l} />
          </li>
        ))}
      </ul>
      {more > 0 ? (
        <button type="button" className="yt-more" aria-label={`${more} more`} title={`${more} more`} onClick={(e) => openTico(e)}>
          +{more}
        </button>
      ) : null}
    </TooltipGroup>
  );
}
