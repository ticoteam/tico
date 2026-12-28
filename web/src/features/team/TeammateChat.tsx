import { useQuery } from '@tanstack/react-query';
import { ChatBones, Conversation, useDoneLines, useDoneReading } from '@/conversation';
import { meQuery, useActorIdentity, useMyId } from '@/data';
import { approvalCard, useApprovals } from '@/features/task/exports';
import { Avatar } from '@/kit/Avatar';
import { chatAddress } from '@/lib';
import { ReadFault } from '@/pagekinds';
import { ticoInfoQuery } from '@/conversation/queries';
import { LiveButton } from '@/conversation/voice/LiveVoice';
import { dmQuery } from './queries';
import './hello.css';

/** Words an agent's empty chat offers to start with: they fill the box, never send. */
export const AGENT_STARTERS = ['Draft or update your plan', 'What did you make this week?'] as const;
/** The templates whose card leaves out the sidebar skill (`base_skip: [.claude/skills/arrange-your-sidebar]` in
    templates/catalog/<template>/card.yaml; TeammateChat.test.tsx checks they match): they are not asked for a widget. */
export const NO_SIDEBAR_SKILL: ReadonlySet<string> = new Set(['agent-ops', 'assistant']);
const startersFor = (template: string | undefined) => (template && NO_SIDEBAR_SKILL.has(template) ? AGENT_STARTERS.slice(1) : AGENT_STARTERS);

/**
 * The chat with a teammate, the wide sheet of their page: the direct thread with them (made the first time). Only the
 * root route can place it (the frame's chat place), so it is exported. On my own page there is none: I do not chat with
 * myself, and my assistant is Tico at the far left of every page (threads.js: the Assistant's own page is gone).
 */
export function TeammateChat({ who }: { who: string }) {
  const byKey = useActorIdentity(who);
  const byPerson = useActorIdentity(`human:${who}`);
  const actor = byKey ?? byPerson;
  const me = useQuery(meQuery);
  const myId = useMyId();
  // Until I know who I am, any teammate could be me: the server refuses a DM with yourself (422).
  const other = !!actor && !!me.data && actor.id !== me.data.id;
  const dm = useQuery({ ...dmQuery(actor?.id ?? ''), enabled: other });
  // With an agent: what it asked you to approve, as cards among its messages; a card's page opens beside this chat.
  const agent = other && actor.kind === 'agent' ? actor.id : undefined;
  const voice = useQuery({ ...ticoInfoQuery, enabled: !!agent, staleTime: 60_000 }).data?.live_voice;
  const chat = agent && chatAddress(agent, 'agent');
  const approvals = useApprovals({ agent }, chat);
  // its finished tasks as ✓ lines among its messages (its open ones are the head's dots), a run of them as one line
  const done = useDoneLines(agent);
  const doneReading = useDoneReading(agent);
  // a chat shows as loading at once, but on the page this device knows as mine
  if (!other) return actor && me.isPending && actor.id !== myId ? <ChatBones page /> : null;
  if (dm.isError) return <ReadFault what="The chat" reads={[dm]} />;
  if (!dm.data) return <ChatBones page />;
  // A direct chat's @ reaches only its two members (the server refuses anyone else): the list offers just them. With an
  // agent there is none: every message reaches it.
  return (
    <Conversation
      id={dm.data}
      variant="page"
      title={actor.name}
      head={voice && agent ? <LiveButton room={dm.data} agent={agent} title={actor.name} assistant={false} /> : undefined}
      welcome={agent ? (
        <div className="team-hello">
          <Avatar name={actor.name} decorative kind="agent" hue={actor.hue} size={36} />
          <b>{actor.name}</b>
          {actor.team && <span>{actor.team}</span>}
        </div>
      ) : undefined}
      actor={actor.id}
      card={approvalCard}
      extra={done.length ? [...approvals.cards, ...done] : approvals.cards}
      extraPending={approvals.pending || doneReading}
      foldDone
      starters={agent ? startersFor(actor.template) : undefined}
      mentionOnly={[actor.id]}
      mentions={!agent}
    />
  );
}

/** An agent's chat, by its slug. */
export function AgentChat({ slug }: { slug: string }) {
  return <TeammateChat who={slug} />;
}
