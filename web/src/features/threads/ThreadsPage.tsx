import { useQuery } from '@tanstack/react-query';
import { Conversation, useDoneLines, useDoneReading } from '@/conversation';
import { callCard } from '@/features/calls/exports';
import { approvalCard, useApprovals } from '@/features/task/exports';
import { AgentBox } from './AgentBox';
import { agentOf, dmAgentOf, outsideOf, readOnlyOf, tasksAgentOf, teamOf } from './model';
import { useMe, useTitle } from './people';
import { threadQuery } from './queries';
import { TeamThread } from './TeamThread';
import { ThreadHead } from './ThreadHead';
import { ThreadPane } from './ThreadPane';

export interface ThreadsPageProps {
  /** What the page holds: the thread `thread` (the list of every thread is the Inbox's All threads). */
  pane: 'thread';
  thread: string;
  /** The message a link names (`?m=`): the thread opens on it. */
  message?: string;
}

/** Threads: one open conversation; every thread is listed in the Inbox's All threads (`/threads` lands there). */
export function ThreadsPage({ thread, message }: ThreadsPageProps) {
  return (
    <ThreadPane>
      <ThreadHead key={thread} id={thread} />
      <ThreadConversation id={thread} message={message} />
    </ThreadPane>
  );
}

/** A team's thread draws its updates and meetings as cards; a thread from outside has a box only to its agent. */
function ThreadConversation({ id, message }: { id: string; message?: string }) {
  const { data, isPending } = useQuery(threadQuery(id));
  const title = useTitle(data);
  // A thread with an agent shows what it asked you to approve, as cards among its messages; a card's page opens
  // beside this thread.
  const me = useMe();
  const approvals = useApprovals({ agent: agentOf(data, me) }, `thread:${id}`);
  const done = useDoneLines(tasksAgentOf(data, me));
  const doneReading = useDoneReading(tasksAgentOf(data, me));
  const team = data && teamOf(data);
  // 1:1 chat with an agent
  const agent = dmAgentOf(data, me);
  if (team) return <TeamThread who={team} message={message} />;
  const outside = outsideOf(data);
  return (
    <Conversation
      id={id}
      variant="page"
      focus={message}
      title={title || undefined}
      card={(m) => approvalCard(m) ?? callCard(m)}
      extra={done.length ? [...approvals.cards, ...done] : approvals.cards}
      extraPending={approvals.pending || doneReading}
      // no box until the thread says who may write in it; its room is kept meanwhile
      canPost={!isPending && !outside && data?.me?.can_post !== false}
      boxPending={isPending}
      // a thread from outside has its agent's box in its foot, not a read-only line
      readOnly={outside ? null : readOnlyOf(data, title)}
      // a 1:1 chat with an agent: every message reaches it, so the box has no @ list
      mentions={!agent}
      foot={
        outside?.handler ? (
          <AgentBox agent={outside.handler} from={{ page: 'thread', label: 'Thread', item: { kind: 'thread', id } }} draftId={`agent:/threads/${id}`} />
        ) : undefined
      }
    />
  );
}
