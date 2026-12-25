import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useEffect, useRef, useState } from 'react';
import type { OutboundAction } from '@/api/schema';
import { useActorIdentity } from '@/data';
import { Button } from '@/kit/Button';
import { Dialog } from '@/kit/Dialog';
import { Empty } from '@/kit/Empty';
import { Link } from '@/kit/Link';
import { Pill } from '@/kit/Pill';
import { Row } from '@/kit/Row';
import { toast } from '@/kit/Toast';
import { fmtWhen } from '@/lib';
import { Section } from '@/pagekinds';
import { Confirm, DateTimeField, More, OutsideLink, ReadBody } from './parts';
import { actionQuery, actionsQuery, cancelAction, deletePost, postsQuery, refreshDelivery, reschedulePost } from './queries';
import { decodeHtmlEntities, displayState, errorMessage, futureDate, inputDate, platformName, rows, text, timezone } from './values';

type Post = { id: string; content: string; state: string; scheduled: string; platforms: Record<string, unknown>[]; error: string };
function postOf(value: Record<string, unknown>): Post {
  return {
    id: text(value.post_id, value.id),
    content: decodeHtmlEntities(text(value.content, value.title)) || 'Media post',
    state: text(value.status),
    scheduled: text(value.scheduled_for),
    platforms: rows(value.platforms),
    error: text(value.error_message, value.error_category),
  };
}
const FAILED = ['failed', 'partial', 'blocked', 'unknown'];
const CANCELABLE = ['queued', 'waiting_approval', 'blocked'];

function PostRow({ post, admin, onDelete, onReschedule }: { post: Post; admin: boolean; onDelete: () => void; onReschedule: () => void }) {
  return <Row title={post.content} className="social-row">
    <div className="social-grow">
      <div className="social-clip">{post.content}</div>
      <div className="social-meta">
        {post.platforms.map((target) => (
          <Pill key={`${text(target.platform)}:${text(target.account_id)}`} flag={target.status === 'failed'}>
            <OutsideLink url={target.platform_post_url ?? target.url}>{platformName(text(target.platform))}</OutsideLink>
          </Pill>
        ))}
        {post.scheduled && <time dateTime={post.scheduled}>{fmtWhen(post.scheduled)}</time>}
      </div>
      {post.error && <div className="social-muted">{post.error}</div>}
      {post.platforms.map((target) => target.error_message && target.error_message !== post.error
        ? <div className="social-muted" key={text(target.account_id)}>{platformName(text(target.platform))} · {text(target.error_message)}</div>
        : null)}
    </div>
    <Pill flag={FAILED.includes(post.state)}>{displayState(post.state)}</Pill>
    {admin && post.id && <div className="social-actions">
      {post.state === 'scheduled' && <Button variant="quiet" onClick={onReschedule}>Reschedule</Button>}
      <Button variant="quiet" onClick={onDelete}>Delete post</Button>
    </div>}
  </Row>;
}

function RescheduleDialog({ post, onClose }: { post: Post; onClose: () => void }) {
  const [date, setDate] = useState(() => inputDate(post.scheduled));
  const client = useQueryClient();
  const save = useMutation({
    mutationFn: () => reschedulePost(post.id, new Date(date).toISOString(), timezone()),
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: postsQuery.queryKey });
      toast({ text: 'Post rescheduled' });
      onClose();
    },
  });
  return <Dialog open onOpenChange={(open) => { if (!open && !save.isPending) onClose(); }} title="Reschedule post"
    actions={<>
      <Button onClick={onClose} disabled={save.isPending}>Cancel</Button>
      <Button variant="primary" busy={save.isPending} disabled={!futureDate(date)} onClick={() => save.mutate()}>Save time</Button>
    </>}>
    <DateTimeField label={`Publish date and time (${timezone()})`} value={date} onChange={setDate} />
    {save.isError && <p role="alert">{errorMessage(save.error)}</p>}
  </Dialog>;
}

const OPERATIONS: Record<string, string> = { send: 'Post', post: 'Post', reply_comment: 'Comment reply', reply_review: 'Review reply', reply_dm: 'Direct message reply' };

function ActionReceipt({ id }: { id: string }) {
  const detail = useQuery(actionQuery(id));
  const receipt = detail.data?.action.receipt;
  return <ReadBody read={detail} name="delivery receipt">
    <p className="social-muted">{text(receipt?.status) ? displayState(text(receipt?.status)) : 'No delivery receipt'}
      {text(receipt?.post_id) && ` · ${text(receipt?.post_id)}`}
      {text(receipt?.error_message) && ` · ${text(receipt?.error_message)}`}
    </p>
  </ReadBody>;
}

function ActionRow({ action, canCancel, onCancel }: { action: OutboundAction; canCancel: boolean; onCancel: () => void }) {
  const [show, setShow] = useState(false);
  const actor = useActorIdentity(action.actor)?.name ?? action.actor;
  return <Row className="social-row" title={action.destination}>
    <div className="social-grow">
      <strong>{OPERATIONS[action.operation] ?? displayState(action.operation)}</strong>
      <div className="social-meta"><span>{actor}</span><span>{action.destination}</span></div>
      {action.last_error && <div className="social-muted">{action.last_error}</div>}
      {action.state === 'waiting_approval' && action.approval_task_id && <Link href={`/task/${action.approval_task_id}`}>View approval task</Link>}
      {show && <ActionReceipt id={action.id} />}
    </div>
    <Pill flag={FAILED.includes(action.state)}>{displayState(action.state)}</Pill>
    {action.state === 'done' && <Button variant="quiet" aria-expanded={show} onClick={() => setShow(!show)}>{show ? 'Hide receipt' : 'Receipt'}</Button>}
    {canCancel && CANCELABLE.includes(action.state) && <Button variant="quiet" onClick={onCancel}>Cancel action</Button>}
  </Row>;
}

export function Posts({ admin, actor }: { admin: boolean; actor?: string }) {
  const posts = useInfiniteQuery(postsQuery);
  // A post moved to an earlier time while paging comes back on a later page: show it once, as last read.
  const listed = [...new Map(posts.data?.pages.flatMap((page) => page.posts).map(postOf).map((post) => [post.id, post])).values()];
  const actions = useQuery(actionsQuery);
  const client = useQueryClient();
  const [remove, setRemove] = useState<Post | null>(null);
  const [reschedule, setReschedule] = useState<Post | null>(null);
  const [cancel, setCancel] = useState<OutboundAction | null>(null);
  const removePost = useMutation({
    mutationFn: deletePost,
    onSuccess: () => {
      setRemove(null);
      void client.invalidateQueries({ queryKey: postsQuery.queryKey });
      toast({ text: 'Post deleted' });
    },
  });
  const cancelSend = useMutation({
    mutationFn: cancelAction,
    onSuccess: () => {
      setCancel(null);
      void client.invalidateQueries({ queryKey: actionsQuery.queryKey });
      toast({ text: 'Action canceled' });
    },
  });
  const done = actions.data?.items.filter((action) => action.state === 'done').map(({ id }) => id).join(',');
  const lastDone = useRef<string | undefined>(undefined);
  useEffect(() => {
    if (done === undefined || lastDone.current === done) return;
    if (lastDone.current !== undefined || posts.data) refreshDelivery(client);
    lastDone.current = done;
  }, [done, posts.data, client]);
  return <>
    <Section name="Recent and scheduled posts">
      <ReadBody read={posts} name="posts">
        {listed.length
          ? listed.map((post) => <PostRow key={post.id} post={post} admin={admin}
              onDelete={() => { removePost.reset(); setRemove(post); }} onReschedule={() => setReschedule(post)} />)
          : !posts.hasNextPage && <Empty title="No posts yet" />}
        <More read={posts} />
      </ReadBody>
    </Section>
    <Section name="Outbound queue">
      <ReadBody read={actions} name="outbound queue">
        {actions.data?.items.length
          ? actions.data.items.map((action) => <ActionRow key={action.id} action={action} canCancel={admin || actor === action.actor}
              onCancel={() => { cancelSend.reset(); setCancel(action); }} />)
          : <Empty title="No outbound actions yet" />}
      </ReadBody>
    </Section>
    <Confirm open={remove !== null} title="Delete this post?" description="This asks the provider to delete the post." label="Delete post"
      busy={removePost.isPending} error={removePost.error} onClose={() => setRemove(null)}
      onConfirm={() => { if (remove) removePost.mutate(remove.id); }} />
    <Confirm open={cancel !== null} title="Cancel this action?" description="Tico will stop it from going out." label="Cancel action"
      busy={cancelSend.isPending} error={cancelSend.error} onClose={() => setCancel(null)}
      onConfirm={() => { if (cancel) cancelSend.mutate(cancel.id); }} />
    {reschedule ? <RescheduleDialog key={reschedule.id} post={reschedule} onClose={() => setReschedule(null)} /> : null}
  </>;
}
