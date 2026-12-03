import { useQuery } from '@tanstack/react-query';
import { Conversation, useDoneLines } from '@/conversation';
import { callCard } from '@/features/calls/exports';
import { approvalCard, ChatApprovals, ChatQuestions, useApprovalCards } from '@/features/task/exports';
import { AgentBox } from './AgentBox';
import { agentOf, dmAgentOf, outsideOf, readOnlyOf, tasksAgentOf, teamOf } from './model';
import { useMe, useTitle } from './people';
import { threadQuery } from './queries';
import { TeamThread } from './TeamThread';
import { ThreadHead } from './ThreadHead';
import { ThreadPane, ThreadsIndex } from './ThreadPane';

export interface ThreadsPageProps {
  /** What the page holds: the thread `thread`, or nothing open yet. */
  pane: 'thread' | 'none';
  thread?: string;
}

/** Threads: one open conversation. Its list is anchored in the menu's Threads tab (plan/threads-team.html). */
export function ThreadsPage({ pane, thread }: ThreadsPageProps) {
  if (pane === 'none' || !thread) return <ThreadsIndex />;
  return (
    <ThreadPane>
      <ThreadHead key={thread} id={thread} />
      <ThreadConversation id={thread} />
    </ThreadPane>
  );
}

/** A team's thread draws its updates and meetings as cards; a thread from outside has a box only to its agent. */
function ThreadConversation({ id }: { id: string }) {
  const { data } = useQuery(threadQuery(id));
  const title = useTitle(data);
  // A thread with an agent shows what it asked you to approve, as cards among its messages; a card's page opens
  // beside this thread.
  const me = useMe();
  const approvals = useApprovalCards({ agent: agentOf(data, me) }, `thread:${id}`);
  const done = useDoneLines(tasksAgentOf(data, me));
  const team = data && teamOf(data);
  // its ❓s are cards only in the viewer's 1:1 chat with an agent
  const agent = dmAgentOf(data, me);
  if (team) return <TeamThread who={team} />;
  const outside = outsideOf(data);
  return (
    <Conversation
      id={id}
      variant="page"
      title={title || undefined}
      card={(m) => approvalCard(m) ?? callCard(m)}
      extra={done.length ? [...approvals, ...done] : approvals}
      canPost={!outside && data?.me?.can_post !== false}
      // a thread from outside has its agent's box in its foot, not a read-only line
      readOnly={outside ? null : readOnlyOf(data, title)}
      // a 1:1 chat with an agent: every message reaches it, so the box has no @ list
      mentions={!agent}
      foot={
        <>
          {/* the viewer's 1:1 chat with an agent only, once the thread is read */}
          {data && agent && <ChatApprovals agent={agent} chat={`thread:${id}`} canPost={!outside && data.me?.can_post !== false} />}
          {data && agent && <ChatQuestions thread={id} agent={agent} canPost={!outside && data.me?.can_post !== false} />}
          {outside?.handler && <AgentBox agent={outside.handler} from={{ page: 'thread', label: 'Thread', item: { kind: 'thread', id } }} draftId={`agent:/threads/${id}`} />}
        </>
      }
    />
  );
}
