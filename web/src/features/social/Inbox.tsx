import { useInfiniteQuery } from '@tanstack/react-query';
import { useState, type FormEvent } from 'react';
import { Button } from '@/kit/Button';
import { Empty } from '@/kit/Empty';
import { Field } from '@/kit/Field';
import { Pill } from '@/kit/Pill';
import { Row } from '@/kit/Row';
import { Segmented } from '@/kit/Segmented';
import { fmtWhen } from '@/lib';
import { Section } from '@/pagekinds';
import { DeliveryFeedback, ReadBody, useSocialSend } from './parts';
import { inboxQuery, type InboxKind } from './queries';
import { decodeHtmlEntities, deliveryProblem, displayState, httpUrl, obj, platformName, rows, text } from './values';

const KINDS = [
  { value: 'comments', label: 'Comments' },
  { value: 'reviews', label: 'Reviews' },
  { value: 'conversations', label: 'DMs' },
  { value: 'mentions', label: 'Mentions' },
] as const;
const EMPTY: Record<InboxKind, string> = {
  comments: 'No posts with comments', reviews: 'No reviews', conversations: 'No direct messages', mentions: 'No mentions',
};

type ReplyTarget =
  | { operation: 'reply_comment'; post_id: string; comment_id?: string }
  | { operation: 'reply_review'; review_id: string }
  | { operation: 'reply_dm'; conversation_id: string };

function Reply({ target, accountId, platform }: { target: ReplyTarget; accountId: string; platform: string }) {
  const [open, setOpen] = useState(false);
  const [message, setMessage] = useState('');
  const send = useSocialSend();
  const { operation, ...ids } = target;
  function submit(event: FormEvent) {
    event.preventDefault();
    if (!message.trim() || send.isPending) return;
    send.mutate({
      operation, destination: platform ? `${platform}:${accountId}` : accountId,
      payload: { account_id: accountId, ...ids, message },
    }, { onSuccess: ({ action }) => {
      if (!deliveryProblem(action)) setMessage('');
    } });
  }
  return open ? <form className="social-form" onSubmit={submit}>
    <Field label="Write a reply" area value={message} onValueChange={setMessage} maxLength={5000} disabled={send.isPending} />
    <div className="social-actions">
      <Button type="submit" variant="primary" disabled={!message.trim()} busy={send.isPending}>Send reply</Button>
      <Button variant="quiet" onClick={() => setOpen(false)} disabled={send.isPending}>Close reply</Button>
    </div>
    <DeliveryFeedback action={send.data?.action} error={send.error} />
  </form> : <Button variant="quiet" onClick={() => setOpen(true)}>Reply</Button>;
}

function byline(item: Record<string, unknown>) {
  const author = obj(item.author ?? item.reviewer ?? item.sender ?? item.from);
  return text(item.participantName, item.participant_name, author.name, author.displayName, author.username, item.author_name, item.accountUsername);
}

function itemText(item: Record<string, unknown>) {
  const last = obj(item.lastMessage);
  return text(item.text, item.content, item.message, item.comment, item.postContent, item.post_content,
    item.lastMessage, item.last_message, last.text, last.content, obj(item.post).content);
}

function InboxTime({ item }: { item: Record<string, unknown> }) {
  const date = text(item.createdAt, item.createdTime, item.created_at, item.created, item.lastMessageAt, item.timestamp,
    item.publishedAt, item.updatedTime);
  const label = fmtWhen(date);
  return label ? <time dateTime={date}>{label}</time> : null;
}

function InboxRow({ item, fallback, children }: { item: Record<string, unknown>; fallback: string; children?: React.ReactNode }) {
  const body = itemText(item);
  const author = byline(item) || fallback;
  const platform = text(item.platform);
  const url = [item.reviewUrl, item.url, item.permalink, item.postUrl].map(httpUrl).find(Boolean);
  const replies = [...rows(item.replies), obj(item.reply)].filter((reply) => itemText(reply));
  return <div className="social-inbox-item">
    <Row className="social-row" title={author}>
      <div className="social-grow">
        <strong>{author}</strong>
        <div className="social-meta">
          {platform && <Pill>{platformName(platform)}</Pill>}
          {typeof item.rating === 'number' && <span>{item.rating} / 5</span>}
          <InboxTime item={item} />
          {url && <a href={url} target="_blank" rel="noreferrer">{item.reviewUrl === url ? 'Open review' : 'Open on platform'}</a>}
          {item.hasReply === true && !replies.length && <Pill>Replied</Pill>}
        </div>
        {body && <p>{decodeHtmlEntities(body)}</p>}
      </div>
    </Row>
    {replies.length > 0 && <div className="social-thread" role="group" aria-label="Existing replies">
      {replies.map((reply, index) => (
        <div key={`${text(reply.id, reply.commentId)}:${index}`}>
          <div className="social-meta"><strong>{byline(reply) || 'Reply'}</strong><InboxTime item={reply} /></div>
          <p>{decodeHtmlEntities(itemText(reply))}</p>
        </div>
      ))}
    </div>}
    {children}
  </div>;
}

function More({ read }: { read: { hasNextPage: boolean; isFetchingNextPage: boolean; fetchNextPage: () => unknown } }) {
  return read.hasNextPage ? <Button busy={read.isFetchingNextPage} onClick={() => { void read.fetchNextPage(); }}>Load more</Button> : null;
}

type ThreadProps = { kind: 'comments' | 'conversations'; id: string; accountId: string; platform: string; canSend: boolean };

function Thread({ kind, id, accountId, platform, canSend }: ThreadProps) {
  const read = useInfiniteQuery(inboxQuery(kind, { id, accountId }));
  const comments = kind === 'comments';
  const name = comments ? 'comments' : 'messages';
  const items = read.data?.pages.flatMap((page) => page.items) ?? [];
  return <div className="social-thread">
    <ReadBody read={read} name={name}>
      {items.length === 0 && <Empty title={`No ${name} yet`} />}
      {items.map((item, index) => {
        const commentId = text(item.comment_id, item.commentId, item.id, item._id);
        return <InboxRow key={`${commentId}:${index}`} item={item} fallback={comments ? 'Comment' : displayState(text(item.direction) || 'message')}>
          {comments && canSend && commentId && <Reply accountId={accountId} platform={platform}
            target={{ operation: 'reply_comment', post_id: id, comment_id: commentId }} />}
        </InboxRow>;
      })}
      <More read={read} />
    </ReadBody>
  </div>;
}

function ThreadEntry({ item, kind, canSend }: { item: Record<string, unknown>; kind: ThreadProps['kind']; canSend: boolean }) {
  const [open, setOpen] = useState(false);
  const comments = kind === 'comments';
  const accountId = text(item.account_id, item.accountId);
  const id = comments ? text(item.post_id, item.postId, item.id, item._id) : text(item.conversation_id, item.conversationId, item.id, item._id);
  const platform = text(item.platform);
  return <InboxRow item={item} fallback={comments ? 'Post' : 'Conversation'}>
    {accountId && id && <div className="social-actions">
      <Button variant="quiet" aria-expanded={open} onClick={() => setOpen(!open)}>
        {comments ? (open ? 'Hide comments' : 'View comments') : (open ? 'Hide messages' : 'View messages')}
      </Button>
      {canSend && <Reply accountId={accountId} platform={platform}
        target={comments ? { operation: 'reply_comment', post_id: id } : { operation: 'reply_dm', conversation_id: id }} />}
    </div>}
    {open && accountId && id && <Thread kind={kind} id={id} accountId={accountId} platform={platform} canSend={canSend} />}
  </InboxRow>;
}

function InboxList({ kind, canSend }: { kind: InboxKind; canSend: boolean }) {
  const read = useInfiniteQuery(inboxQuery(kind));
  const items = read.data?.pages.flatMap((page) => page.items) ?? [];
  return <ReadBody read={read} name={KINDS.find(({ value }) => value === kind)?.label.toLowerCase() ?? 'inbox'}>
    {items.length === 0 && <Empty title={EMPTY[kind]} />}
    {items.map((item, index) => {
      const id = text(item.id, item._id, item.postId, item.conversationId, item.reviewId);
      const accountId = text(item.account_id, item.accountId);
      const key = `${accountId}:${id}:${index}`;
      if (kind === 'comments' || kind === 'conversations') return <ThreadEntry key={key} item={item} kind={kind} canSend={canSend} />;
      const reviewId = text(item.review_id, item.reviewId, id);
      return <InboxRow key={key} item={item} fallback={kind === 'reviews' ? 'Review' : 'Mention'}>
        {kind === 'reviews' && canSend && accountId && reviewId && <Reply
          accountId={accountId} platform={text(item.platform)} target={{ operation: 'reply_review', review_id: reviewId }} />}
      </InboxRow>;
    })}
    <More read={read} />
  </ReadBody>;
}

export function Inbox({ canSend }: { canSend: boolean }) {
  const [kind, setKind] = useState<InboxKind>('comments');
  return <Section name="Inbox and reviews">
    <div className="social-tabs"><Segmented label="Inbox view" options={KINDS} value={kind} onValueChange={setKind} /></div>
    <InboxList key={kind} kind={kind} canSend={canSend} />
  </Section>;
}
