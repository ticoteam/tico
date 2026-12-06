import { useQuery } from '@tanstack/react-query';
import { useState } from 'react';
import { Conversation, MessageBones } from '@/conversation';
import { useActorIdentity } from '@/data/directory';
import { QuestionCard } from '@/features/task/exports';
import { flowQuery } from '@/features/tasks/routing';
import { letterQuery, replyMail, senderName } from '@/features/threads/routing';
import { Ago } from '@/kit/Ago';
import { Avatar } from '@/kit/Avatar';
import { Button } from '@/kit/Button';
import { Link } from '@/kit/Link';
import { Pill } from '@/kit/Pill';
import type { InboxItem } from './queries';
import { nativeHref } from './triage';

/** How many of a ❓'s answers the card offers as chips; the rest are on the task. */
export const CHOICES_SHOWN = 3;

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

/** A Tasks item: the ask, at most CHOICES_SHOWN answers when it is a ❓, and the task it is on. It is answered (or
    approved) there or here, never marked Done: it leaves when its cause clears. */
function TaskBody({ item }: { item: InboxItem }) {
  const { data: flow } = useQuery(flowQuery);
  const on = flow?.items.find((i) => i.id === item.task_id);
  const question = on?.entries?.find((e) => e.id === item.needs_id)?.question;
  const href = nativeHref(item);
  return (
    <div className="ibx-body">
      <h2 className="ibx-title">{item.title}</h2>
      {item.line && item.line !== item.title && <p className="ibx-ask">{item.line}</p>}
      {question && on && (
        <QuestionCard
          id={question.id}
          task={on.id}
          line={question.line}
          detail={question.detail}
          choices={question.choices.slice(0, CHOICES_SHOWN)}
          who={question.by}
          slim
        />
      )}
      {href && (
        <Link className="ibx-context" href={href}>
          Open the task
        </Link>
      )}
    </div>
  );
}

/** A Threads item: the thread itself, read and written in place. The Inbox marks it read only when the person says so
    (Mark Read, sent late), so the chat never marks it read by being drawn (`pageReads`). */
function ThreadBody({ item }: { item: InboxItem }) {
  if (!item.thread_id) return null;
  return (
    <div className="ibx-body ibx-chat">
      <Conversation id={item.thread_id} variant="side" title={item.title} pageReads />
    </div>
  );
}

/** A Mail item: its letters read live from Gmail (the Inbox list carries headers alone), and a reply box. */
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
      {box && id && <MailReply box={box} thread={id} />}
    </div>
  );
}

function MailReply({ box, thread }: { box: string; thread: string }) {
  const [text, setText] = useState('');
  return (
    <form
      className="ibx-reply"
      onSubmit={(e) => {
        e.preventDefault();
        if (!text.trim()) return;
        void replyMail(box, thread, text.trim()).then(() => setText(''));
      }}
    >
      <textarea aria-label="Reply" placeholder="Reply…" value={text} onChange={(e) => setText(e.target.value)} rows={2} />
      <Button type="submit" variant="primary" disabled={!text.trim()}>
        Send
      </Button>
    </form>
  );
}

export function InboxCard({ item }: { item: InboxItem }) {
  return (
    <article className="ibx-card" data-lane={item.lane} aria-label={item.title}>
      <CardHead item={item} />
      {item.lane === 'tasks' ? <TaskBody item={item} /> : item.lane === 'threads' ? <ThreadBody item={item} /> : <MailBody item={item} />}
    </article>
  );
}
