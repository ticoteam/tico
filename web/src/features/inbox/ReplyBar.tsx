import { useQuery } from '@tanstack/react-query';
import { useEffect, useState } from 'react';
import { refusalFor } from '@/actions';
import { Composer, readDraft, sendFailure, sendMessage, writeDraft } from '@/conversation';
import { meQuery } from '@/data';
import { useActorIdentity } from '@/data/directory';
import { answerAsk, askKey, taskDetailQuery, type AnswerKey } from '@/features/task/exports';
import { discardMailDraft, letterQuery, replyMail, senderName, sendMailDraft } from '@/features/threads/routing';
import { Button } from '@/kit/Button';
import { Pill } from '@/kit/Pill';
import { toast } from '@/kit/Toast';
import { isTico, TICO_NAME } from '@/lib/actors';
import { findThreadDraft } from './mailFormat';
import { commentOnTask, type InboxItem } from './queries';
import { settleReply, startReply, useReply } from './replies';
import { inlineOf, type ReadMark } from './triage';

/** What became of a reply: sent (a thread's, with the message it became), held by a company rule (nothing sent yet,
    why), or failed (kept for Retry). */
type Outcome = 'sent' | { failed: string } | { held: string } | { read: ReadMark };

/** The key an ask's reply was first sent under, by its request identity: a Retry gives the version the person saw then,
    not one read since. */
const askKeys = new Map<string, AnswerKey | undefined>();

export interface ReplyTarget {
  to: string;
  label: string;
  hint?: string;
  ready?: boolean;
  internal?: boolean;
  draftKeySuffix?: string;
  gmailDraft?: {
    id: string;
    msgId: string;
    text: string;
    box: string;
    thread: string;
    attachmentCount: number;
    cc: string[];
  };
  send: (text: string, id: string) => Promise<Outcome>;
}

/** How the box under the deck answers a card: to whom, an explicit destination verb (`label`) and quiet cue (`hint`),
    and the lane's own route for free words, each sent under the request identity `id` (the same again for a Retry).
    When `segment === 'team'` on an item with a linked Team side chat, it targets ONLY that internal thread with
    separate draft/retry keys and `@mentions` enabled — never calling Gmail, task asks, or source triage. */
export function useReplyTo(
  item: InboxItem | undefined,
  segment: 'source' | 'team' = 'source',
  discardedIds?: ReadonlySet<string>,
): ReplyTarget | null {
  const me = useQuery(meQuery).data?.id;
  const who = useActorIdentity(item?.lane === 'mail' ? null : item?.sender);
  const asked = item && segment === 'source' && inlineOf(item) === 'ask' ? item.requirement_id : undefined;
  // an ask is answered on the version of its page the person was shown: its task, read before the box may send
  const detail = useQuery({ ...taskDetailQuery(item?.task_id), enabled: !!asked && !!item?.task_id }).data;
  const mailBox = item?.lane === 'mail' && segment === 'source' ? item.mailbox ?? '' : '';
  const mailTid = item?.lane === 'mail' && segment === 'source' ? item.mail_thread_id ?? '' : '';
  const letters = useQuery({ ...letterQuery(mailBox, mailTid), enabled: !!mailBox && !!mailTid }).data;
  if (!item || !me) return null;
  if (segment === 'team' && item.side?.thread_id) {
    const sideThread = item.side.thread_id;
    return {
      to: 'team',
      label: 'Message team',
      hint: "Internal team chat · external sender won't see this",
      internal: true,
      draftKeySuffix: `:team:${sideThread}`,
      send: async (text, id) => {
        const tmp = `tmp:${id}`;
        const m = await sendMessage({ id: sideThread, variant: 'side', text, me, retry: tmp });
        if (m) return 'sent';
        const why = sendFailure(sideThread, tmp);
        return why ? { failed: why } : { held: 'Held for review' };
      },
    };
  }
  if (item.lane === 'mail') {
    const box = item.mailbox;
    const thread = item.mail_thread_id;
    if (!box || !thread) return null;
    const sender = senderName({ from_header: item.sender }) || 'sender';
    const foundDraft = findThreadDraft(letters);
    const notDiscarded = foundDraft?.draft_id && !discardedIds?.has(foundDraft.draft_id);
    const gmailDraft =
      notDiscarded && foundDraft?.draft_id && (foundDraft.body ?? foundDraft.snippet ?? '').trim()
        ? {
            id: foundDraft.draft_id,
            msgId: foundDraft.msg_id,
            text: (foundDraft.body ?? foundDraft.snippet ?? '').trim(),
            box,
            thread,
            attachmentCount: foundDraft.attachments?.length ?? 0,
            cc: foundDraft.cc ?? [],
          }
        : undefined;
    return {
      to: sender,
      label: `Email ${sender}`,
      hint: `Email from ${box}`,
      gmailDraft,
      send: async (text, id) => {
        if (gmailDraft && text.trim() === gmailDraft.text) {
          await sendMailDraft(box, gmailDraft.id, thread, id);
          return 'sent';
        }
        await replyMail(box, thread, text, id);
        if (gmailDraft) {
          void discardMailDraft(box, gmailDraft.id, thread, gmailDraft.msgId).catch(() => undefined);
        }
        return 'sent';
      },
    };
  }
  const to = who?.name ?? (isTico(item.sender) ? TICO_NAME : 'them');
  if (item.lane === 'threads') {
    const thread = item.thread_id;
    if (!thread) return null;
    // an @ inside a sub-thread (a Slack thread reply) is answered there, so the reply lands in that Slack thread
    const under = item.reply_thread_id;
    const self = !!item.sender && (item.sender === me || who?.id === me || item.sender.replace(/^person:/, 'human:') === me);
    return {
      to,
      label: self ? (under ? 'Reply in thread' : 'Reply in chat') : under ? `Reply in thread to ${to}` : `Reply to ${to}`,
      // sendMessage resolves null both when it failed (its row kept for Retry, under `retry`) and when a rule held it
      send: async (text, id) => {
        const tmp = `tmp:${id}`;
        const m = await sendMessage({ id: thread, variant: 'side', text, me, retry: tmp, ...(under && { under }) });
        if (m) return typeof m.seq === 'number' ? { read: { thread_id: m.conversation_id ?? thread, seq: m.seq } } : 'sent';
        const why = sendFailure(thread, tmp);
        return why ? { failed: why } : { held: 'Held for review' };
      },
    };
  }
  const task = item.task_id;
  if (!task) return null;
  if (asked)
    return {
      to,
      label: `Request changes from ${to}`,
      hint: detail ? 'Sends as Request changes' : 'Loading the ask…',
      ready: !!detail,
      send: async (text, id) => {
        if (!askKeys.has(id)) askKeys.set(id, detail ? askKey(detail, asked) : undefined);
        await answerAsk(task, asked, 'no', text, null, askKeys.get(id));
        askKeys.delete(id);
        return 'sent';
      },
    };
  return {
    to,
    label: 'Comment on task',
    hint: 'Comment on task · leaves task open',
    send: async (text, id) => {
      // a company rule may hold the comment (HTTP 200, `held`): nothing was written yet
      const res = await commentOnTask(task, text, id);
      const held = 'held' in res ? res.held : undefined;
      return held ? { held: (typeof held === 'string' ? held : held.reason) || 'Held for review' } : 'sent';
    },
  };
}

/** The box under the deck (tico-chat-first-t1.html, Inbox mode): "Reply to <asker>", one per card. On a phone it is
    the bar's box (shell/phone: `.bar-box`). Busy until the server answers, on whichever card the person is by then; a
    failed send keeps the words and a Retry that sends the same request. A reply that went is told to `onSent` with its
    card (the Inbox marks it read and moves on; Undo brings the card back, never the reply). */
export function ReplyBar({
  item,
  segment = 'source',
  externalFill,
  onExternalFillConsumed,
  onSent,
}: {
  item: InboxItem | undefined;
  segment?: 'source' | 'team';
  /** Explicit text copied from Team chat via "Use reply" into this card's external Email box. */
  externalFill?: { key: string; id: number; text: string } | null;
  /** Called once `externalFill` has been applied so parent state clears it before any later unmount/remount. */
  onExternalFillConsumed?: (id: number) => void;
  onSent?: (item: InboxItem, read?: ReadMark) => void;
}) {
  const me = useQuery(meQuery).data?.id;
  const [discardedIds, setDiscardedIds] = useState<ReadonlySet<string>>(() => new Set());
  const [discardingIds, setDiscardingIds] = useState<ReadonlySet<string>>(() => new Set());
  const reply = useReplyTo(item, segment, discardedIds);
  const card = item?.item_ref ?? '';
  const replyKey = `${card}${reply?.draftKeySuffix ?? ''}`;
  const going = useReply(replyKey);
  const draft = `inbox:${replyKey}`;
  const activeGmailDraft = reply?.gmailDraft;
  const discardingThis = !!activeGmailDraft && discardingIds.has(activeGmailDraft.id);
  const [consumedExt, setConsumedExt] = useState<ReadonlySet<number>>(() => new Set());
  const [liveBox, setLiveBox] = useState<{ key: string; text: string }>({ key: '', text: '' });
  // Keep Composer mounted across sends and card switches so the phone keyboard stays open; sync its text via `fill`
  // when the current card's send settles, when an existing Gmail draft loads into an empty box, or when "Use reply" runs.
  const [settled, setSettled] = useState<{
    key: string;
    n: number;
    draftId: string | null;
    fill: { text: string; blank?: boolean; focus?: boolean } | null;
  }>({
    key: replyKey,
    n: going.n,
    draftId: null,
    fill: null,
  });
  const freshExt = externalFill && externalFill.key === replyKey && !consumedExt.has(externalFill.id) ? externalFill : null;
  if (freshExt) {
    setConsumedExt((prev) => new Set(prev).add(freshExt.id));
    setSettled({
      key: replyKey,
      n: going.n,
      draftId: activeGmailDraft?.id ?? null,
      fill: { text: freshExt.text, focus: true },
    });
    setLiveBox({ key: replyKey, text: freshExt.text });
  } else if (settled.key !== replyKey) {
    const saved = me ? readDraft(me, draft) : '';
    const fillDraft = activeGmailDraft && !saved.trim() ? { text: activeGmailDraft.text, blank: true as const, focus: false as const } : null;
    setSettled({
      key: replyKey,
      n: going.n,
      draftId: activeGmailDraft?.id ?? null,
      fill: fillDraft,
    });
    setLiveBox({ key: replyKey, text: fillDraft ? fillDraft.text : saved });
  } else if (settled.n !== going.n) {
    const nextText = me ? readDraft(me, draft) : '';
    setSettled({
      key: replyKey,
      n: going.n,
      draftId: activeGmailDraft?.id ?? null,
      fill: { text: nextText, focus: false },
    });
    setLiveBox({ key: replyKey, text: nextText });
  } else if (activeGmailDraft && settled.draftId !== activeGmailDraft.id) {
    const currentText = liveBox.key === replyKey ? liveBox.text : me ? readDraft(me, draft) : '';
    const fillDraft = !currentText.trim() ? { text: activeGmailDraft.text, blank: true as const, focus: false as const } : null;
    setSettled({
      key: replyKey,
      n: going.n,
      draftId: activeGmailDraft.id,
      fill: fillDraft,
    });
    if (fillDraft) setLiveBox({ key: replyKey, text: fillDraft.text });
  }
  const consumedId = externalFill && consumedExt.has(externalFill.id) ? externalFill.id : null;
  useEffect(() => {
    if (consumedId !== null) onExternalFillConsumed?.(consumedId);
  }, [consumedId, onExternalFillConsumed]);

  if (!item || !me || !reply) return <footer className="chat-foot ibx-foot bar-box is-none" />;
  const visibleText = liveBox.key === replyKey ? liveBox.text : readDraft(me, draft);
  const send = async (text: string) => {
    const trimmed = text.trim();
    if (!trimmed) return false;
    const r = startReply(replyKey, trimmed);
    if (!r) return false;
    let out: Outcome;
    try {
      out = await reply.send(trimmed, r.id);
    } catch (e) {
      settleReply(replyKey, true);
      toast(refusalFor(e, 'Not sent. Try again.'));
      return false;
    }
    if (typeof out === 'object' && 'failed' in out) {
      settleReply(replyKey, true);
      toast({ text: out.failed, kind: 'failed' });
      return false;
    }
    // sent or held: the words leave the draft first, so the box drawn again as it settles comes up empty
    if (readDraft(me, draft).trim() === trimmed) writeDraft(me, draft, '');
    settleReply(replyKey, false);
    if (reply.internal) {
      if (typeof out === 'object' && 'held' in out) toast({ text: `Held · ${out.held}` });
      return true;
    }
    if (out === 'sent') onSent?.(item);
    else if ('read' in out) onSent?.(item, out.read);
    else toast({ text: `Held · ${out.held}` });
    return true;
  };
  const discardDraft = async () => {
    if (!activeGmailDraft || discardingThis) return;
    const targetDraftId = activeGmailDraft.id;
    const targetKey = replyKey;
    const targetDraftKey = draft;
    setDiscardingIds((prev) => new Set(prev).add(targetDraftId));
    try {
      await discardMailDraft(activeGmailDraft.box, targetDraftId, activeGmailDraft.thread, activeGmailDraft.msgId);
      setDiscardedIds((prev) => new Set(prev).add(targetDraftId));
      writeDraft(me, targetDraftKey, '');
      setSettled((prev) => (prev.key === targetKey ? { ...prev, draftId: null, fill: { text: '', focus: false } } : prev));
      setLiveBox((prev) => (prev.key === targetKey ? { key: targetKey, text: '' } : prev));
      toast({ text: 'Draft discarded' });
    } catch (e) {
      toast(refusalFor(e, "Couldn't discard draft"));
    } finally {
      setDiscardingIds((prev) => {
        if (!prev.has(targetDraftId)) return prev;
        const next = new Set(prev);
        next.delete(targetDraftId);
        return next;
      });
    }
  };
  const draftMeta = activeGmailDraft
    ? [
        activeGmailDraft.attachmentCount > 0
          ? `${activeGmailDraft.attachmentCount} file${activeGmailDraft.attachmentCount === 1 ? '' : 's'}`
          : '',
        activeGmailDraft.cc.length > 0 ? `Cc ${activeGmailDraft.cc.length}` : '',
      ]
        .filter(Boolean)
        .join(' · ')
    : '';
  return (
    <footer className={reply.internal ? 'chat-foot ibx-foot bar-box is-team' : 'chat-foot ibx-foot bar-box'} data-dock>
      {going.state === 'failed' && (
        <p className="ibx-unsent" role="status">
          Not sent
          <Button variant="quiet" onClick={() => void send(going.text)}>
            Retry
          </Button>
        </p>
      )}
      {activeGmailDraft && !reply.internal && (
        <div className="ibx-draft-bar" role="status">
          <span className="ibx-draft-info">
            <Pill>Draft ready</Pill>
            {draftMeta && <span className="ibx-draft-meta">{draftMeta}</span>}
          </span>
          <span className="ibx-draft-acts">
            <Button
              variant="quiet"
              data-draft-send="1"
              disabled={going.state === 'sending' || discardingThis || !visibleText.trim()}
              onClick={() => void send(visibleText)}
            >
              Send draft
            </Button>
            <Button variant="quiet" busy={discardingThis} disabled={going.state === 'sending'} onClick={() => void discardDraft()}>
              Discard
            </Button>
          </span>
        </div>
      )}
      {reply.hint && <p className={reply.internal ? 'ibx-reply-hint is-team' : 'ibx-reply-hint'}>{reply.hint}</p>}
      <Composer
        id={draft}
        me={me}
        to={reply.to}
        label={reply.label}
        fill={settled.fill}
        attach={false}
        needsText
        mentions={!!reply.internal}
        canSend={going.state !== 'sending' && !discardingThis && reply.ready !== false}
        onText={(t) => setLiveBox({ key: replyKey, text: t })}
        onSend={(text) => send(text)}
      />
    </footer>
  );
}
