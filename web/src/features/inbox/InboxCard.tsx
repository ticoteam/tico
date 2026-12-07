import { useQuery } from '@tanstack/react-query';
import { Conversation, MessageBones } from '@/conversation';
import { useActorIdentity } from '@/data/directory';
import { AnswerDone, askOf, Decision, HeldBox, holdQuery, RequestCard, reviewHref, targetOf, taskDetailQuery } from '@/features/task/exports';
import { flowQuery } from '@/features/tasks/routing';
import { letterQuery, senderName } from '@/features/threads/routing';
import { Ago } from '@/kit/Ago';
import { Avatar } from '@/kit/Avatar';
import { Button } from '@/kit/Button';
import { Link } from '@/kit/Link';
import { Pill } from '@/kit/Pill';
import type { InboxItem } from './queries';
import { answeredHere, inlineOf, nativeHref, type Triage } from './triage';

const LANE: Record<InboxItem['lane'], string> = { tasks: 'Tasks', threads: 'Threads', mail: 'Mail' };

/** Who it is from: a teammate by their directory name, a mail sender by their From line. */
function From({ item }: { item: InboxItem }) {
  const actor = useActorIdentity(item.lane === 'mail' ? null : item.sender);
  const name = item.lane === 'mail' ? senderName({ from_header: item.sender }) : actor?.name ?? item.sender ?? '';
  if (!name) return null;
  return (
    <span className="ibx-from">
      <Avatar kind={actor?.kind ?? 'person'} name={name} size={16} decorative />
      <b>{name}</b>
    </span>
  );
}

export function CardHead({ item }: { item: InboxItem }) {
  return (
    <header className="ibx-head">
      <Pill>{LANE[item.lane]}</Pill>
      <From item={item} />
      {item.pinned && <Pill>Pinned</Pill>}
      {item.created_at && <Ago at={item.created_at} />}
    </header>
  );
}

const Loading = () => <MessageBones label="Loading what it asks" className="ibx-bones" />;

/** An ask on a task, an approval among them: the task's own decision, its preview, Approve and Request changes. A
    document's approval is given where the document is read, the version approved being the one shown: its tab with
    the ask open. */
function AskHere({ task, requirement, line }: { task: string; requirement: string; line?: string }) {
  const t = useQuery(taskDetailQuery(task));
  if (t.isError) return line ? <p className="ibx-ask">{line}</p> : null;
  if (!t.data) return <Loading />;
  const r = askOf(t.data, requirement);
  if (r && targetOf(r))
    return (
      <>
        {line && <p className="ibx-ask">{line}</p>}
        <Link className="btn btn-fill ibx-review" href={reviewHref(t.data, r)}>
          Review the document ↗
        </Link>
      </>
    );
  return <Decision t={t.data} requirement={requirement} preview />;
}

/** A held write: what was held, the rule it broke, Keep blocked or Send anyway, decided on its review task. */
function HoldHere({ id }: { id: string }) {
  const h = useQuery(holdQuery(id));
  if (h.isError) return null;
  if (!h.data) return <Loading />;
  return h.data.task_id ? <HeldBox task={h.data.task_id} summary={h.data} /> : null;
}

/** A request with no task (access, a key, a key proposal, a paused agent): its own card, as Needs you holds it. */
function RequestHere({ id }: { id: string }) {
  const it = useQuery({ ...flowQuery, select: (f) => f.requests?.find((r) => r.id === id) }).data;
  return it ? <RequestCard it={it} /> : null;
}

/** A Tasks item, answered on the card where it can be: the card leaves once its answer is taken (answeredHere). Anything
    else (a task's share among them) is answered on its task, a quiet link away. */
function TaskBody({ item, triage }: { item: InboxItem; triage: Triage }) {
  const href = nativeHref(item);
  const inline = inlineOf(item);
  const line = item.line && item.line !== item.title ? item.line : undefined;
  return (
    <div className="ibx-body">
      <h2 className="ibx-title">{item.title}</h2>
      {line && inline !== 'ask' && <p className="ibx-ask">{line}</p>}
      <AnswerDone value={(ok) => void answeredHere(triage, item, ok)}>
        {inline === 'ask' && <AskHere task={item.task_id!} requirement={item.requirement_id!} line={line} />}
        {inline === 'hold' && <HoldHere id={item.hold_id!} />}
        {inline === 'request' && <RequestHere id={item.needs_id!} />}
      </AnswerDone>
      {href && (
        <Link className="ibx-context" href={href}>
          {item.task_id ? 'Open task ↗' : 'Open ↗'}
        </Link>
      )}
    </div>
  );
}

/** A Threads item: the thread itself, read in place; the box under the deck writes in it. The Inbox marks it read only
    when the person says so (Mark Read, sent late), so the chat never marks it read by being drawn (`pageReads`). */
function ThreadBody({ item }: { item: InboxItem }) {
  if (!item.thread_id) return null;
  return (
    <div className="ibx-body ibx-chat">
      <Conversation id={item.thread_id} variant="side" title={item.title} pageReads canPost={false} />
    </div>
  );
}

/** A Mail item: its letters read live from Gmail (the Inbox list carries headers alone); the box under the deck replies. */
function MailBody({ item }: { item: InboxItem }) {
  const box = item.mailbox ?? '';
  const id = item.mail_thread_id ?? '';
  const { data, isPending, isError, refetch } = useQuery({ ...letterQuery(box, id), enabled: !!box && !!id });
  return (
    <div className="ibx-body">
      <h2 className="ibx-title">{item.subject || item.title || '(no subject)'}</h2>
      {isPending ? (
        <MessageBones label="Loading mail" className="ibx-bones" />
      ) : isError ? (
        <div className="ibx-unreachable" role="status">
          <span>Gmail didn't answer. The mail is still in your inbox.</span>
          <Button variant="quiet" onClick={() => void refetch()}>
            Try again
          </Button>
        </div>
      ) : (
        data.map((l) => (
          <article key={l.msg_id} className="ibx-letter">
            <div className="ibx-letter-from">{senderName(l)}</div>
            <div className="ibx-letter-body">{l.body ?? l.snippet}</div>
          </article>
        ))
      )}
    </div>
  );
}

export function InboxCard({ item, triage }: { item: InboxItem; triage: Triage }) {
  return (
    <article className="ibx-card" data-lane={item.lane} aria-label={item.title}>
      <CardHead item={item} />
      {item.lane === 'tasks' ? <TaskBody item={item} triage={triage} /> : item.lane === 'threads' ? <ThreadBody item={item} /> : <MailBody item={item} />}
    </article>
  );
}
