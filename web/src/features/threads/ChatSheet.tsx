import { useQuery } from '@tanstack/react-query';
import { Conversation, MessageBones, SideHead, StatusDots, useDoneLines, visibilityText, type FromPage, type Session } from '@/conversation';
import { callCard } from '@/features/calls/exports';
import { approvalCard, ChatApprovals, ChatQuestions, useApprovalCards } from '@/features/task/exports';
import { dmAgentOf, isDm, othersOf, readOnlyOf, tasksAgentOf } from './model';
import { useMe, useNameOf, useTitle } from './people';
import { chatQuery } from './queries';
import { chatActor } from '@/lib';
import { ReadFault } from '@/pagekinds';

export interface ChatSheetProps {
  /** The shell's `?chat=`: agent:<slug>, person:<id> or thread:<id>; or the page owner's, in the Agent bar. */
  chat: string;
  /** The Agent bar's: the page its messages carry, the words to start with while it is empty, and `dm`: each message
      goes to the viewer's DM with exactly this agent, which the server finds as it writes. */
  from?: FromPage;
  starters?: readonly string[];
  dm?: boolean;
}

/** The second chat's body: the address resolved to a thread, drawn as the side conversation (its head and the
    conversation). The root puts it in the shell's chat sheet. */
export function ChatSheet({ chat, from, starters, dm = false }: ChatSheetProps) {
  const { data: t, isError, error, refetch } = useQuery(chatQuery(chat, dm ? 'private' : undefined));
  const me = useMe();
  const nameOf = useNameOf();
  const title = useTitle(t);
  // The face in the head: the agent or person the address names, or the other one in a DM.
  const actor = chatActor(chat) ?? (t && isDm(t) ? othersOf(t, me)[0] : undefined);
  // With an agent: what it asked you to approve, as cards among its messages; a card's page opens beside this chat.
  const approvals = useApprovalCards({ agent: actor }, chat);
  const tasksOf = tasksAgentOf(t, me);
  const done = useDoneLines(tasksOf);
  if (isError)
    return (
      <>
        {/* the head stays, with the frame's fold or close control */}
        <SideHead actor={actor} name={(actor && nameOf(actor)) || 'Chat'} />
        <ReadFault what="This chat" reads={[{ error, refetch }]} />
      </>
    );
  if (!t) return <MessageBones />;
  const name = (actor && nameOf(actor)) || title;
  // its ❓s are cards only in the viewer's 1:1 chat with an agent
  const agent = dmAgentOf(t, me);
  // Under the name, a task's own chat says which task (unless the head already names it by the task); an agent's main
  // chat has no line.
  const session: Session | undefined = t.task_id && name !== title ? { task: String(t.task_id), title } : undefined;
  const visibility = visibilityText(t);
  return (
    <Conversation
      key={t.id}
      id={t.id}
      variant="side"
      chat={chat}
      title={name}
      actor={actor}
      session={session}
      visibility={visibility ?? undefined}
      tainted={Boolean(t.personal_tainted)}
      status={tasksOf && <StatusDots who={tasksOf} />}
      card={(m) => approvalCard(m) ?? callCard(m)}
      extra={done.length ? [...approvals, ...done] : approvals}
      foot={
        agent && (
          <>
            <ChatApprovals agent={agent} chat={chat} canPost={t.me?.can_post !== false} />
            <ChatQuestions thread={t.id} agent={agent} canPost={t.me?.can_post !== false} />
          </>
        )
      }
      canPost={t.me?.can_post !== false}
      readOnly={readOnlyOf(t, name)}
      // a 1:1 chat with an agent: every message reaches it, so the box has no @ list
      mentions={!agent}
      from={from}
      starters={starters}
      {...(dm && actor && { toDm: actor, onMoved: () => void refetch() })}
    />
  );
}
