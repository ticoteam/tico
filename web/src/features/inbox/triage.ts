import { timelineKey, timelineQuery, type ChatMessage } from '@/conversation';
import { queryClient } from '@/data';
import { toast } from '@/kit/Toast';
import type { Commits, Send } from './commits';
import {
  BULK_MAIL_MSG_CAP,
  isMoved,
  markItem,
  organizeMail,
  organizeMailBatch,
  passItem,
  rereadInbox,
  returnPassedItem,
  type InboxItem,
  type InboxPassBody,
} from './queries';

/** At most this many threads of one item are read by a Mark read (the server's READ_MARKS_MAX). */
const READ_MARKS_MAX = 20;

/** When a snooze ends: a few hours, tomorrow morning, next Monday morning (the person's own clock). */
export function snoozeTimes(now = new Date()): { label: string; until: string }[] {
  const morning = (days: number) => {
    const d = new Date(now);
    d.setDate(d.getDate() + days);
    d.setHours(9, 0, 0, 0);
    return d;
  };
  const monday = (8 - now.getDay()) % 7 || 7;
  return [
    { label: 'In 3 hours', until: new Date(now.getTime() + 3 * 3600_000).toISOString() },
    { label: 'Tomorrow morning', until: morning(1).toISOString() },
    { label: 'Next week', until: morning(monday).toISOString() },
  ];
}

/** The Snooze menu's choices: 5 min first (a short step away from a card), then `snoozeTimes`. */
export function snoozeChoices(now = new Date()): { label: string; until: string }[] {
  return [{ label: '5 min', until: new Date(now.getTime() + 5 * 60_000).toISOString() }, ...snoozeTimes(now)];
}

/** What the primary button of a Tasks item answered on its task says: a held write reviewed, a task opened (a share
    waits there, on its own control: never marked done from the Inbox), anything else answered where it waits. */
export const answerLabel = (item: InboxItem) => (item.kind === 'hold' ? 'Review' : item.kind === 'task' ? 'Open task ↗' : 'Answer');

const REQUESTS = new Set(['access', 'key', 'key_drop', 'paused']);

/** How a Tasks item is answered on its own card: an ask (an approval among them) by its task's decision, a held write
    by its review, a request by its card. Null: it is answered where it waits (a task's share, on its task). */
export function inlineOf(item: InboxItem): 'ask' | 'hold' | 'request' | null {
  if (item.lane !== 'tasks') return null;
  if (item.kind === 'hold' && item.hold_id) return 'hold';
  if (REQUESTS.has(item.kind) && item.needs_id) return 'request';
  if (item.kind === 'ask' && item.task_id && item.requirement_id) return 'ask';
  return null;
}

/** What a pending triage does to its card: a read leaves every view; a snooze leaves all but Snoozed; a pass leaves all
    but With others. */
export type Pending = 'read' | 'snooze' | 'pass';

/** One version of one item: a new message is a new version, which a triage of the old one never hides. */
export const pendingKey = (item: Pick<InboxItem, 'item_ref' | 'item_version'>) => `${item.item_ref}\u0000${item.item_version}`;

/** The cards to show: one whose triage is pending is out of view, keeping snoozed in Snoozed and passed in Passed. */
export function visible(items: readonly InboxItem[], pending: ReadonlyMap<string, Pending>, section: string): InboxItem[] {
  return items.filter((i) => {
    const kind = pending.get(pendingKey(i));
    return !kind || (section === 'snoozed' && kind === 'snooze') || (section === 'passed' && kind === 'pass');
  });
}

/** N Left: the server's main count less the loaded main cards still waiting on a write. Once the server's read no
    longer lists one, its count already leaves it out, so it is never taken off twice. */
export function leftCount(main: number, items: readonly InboxItem[], pending: ReadonlyMap<string, Pending>, section: string): number {
  if (section !== 'main') return main;
  return Math.max(0, main - items.filter((i) => pending.has(pendingKey(i))).length);
}

export interface Triage {
  /** Take the card out of view while its write is pending (the next one shows). */
  hold: (item: InboxItem, kind: Pending) => void;
  /** Take a batch of cards out of view atomically, advancing focus past the entire batch. */
  holdMany?: (items: readonly InboxItem[], kind: Pending) => void;
  /** Its write settled, failed or was undone: the card is shown as the server has it (`focus`: and opened again). */
  release: (item: InboxItem, focus?: boolean) => void;
  /** Release a batch of cards atomically, optionally restoring focus to the active card from the batch on Undo. */
  releaseMany?: (items: readonly InboxItem[], focus?: boolean) => void;
  /** Open a specific item back in the deck (e.g. after undoing an immediate snooze). */
  focus?: (itemRef: string) => void;
  commits: Commits;
}

/** The newest message of each thread the card showed, by its seq: what Mark read reads up to, never further, so a
    reply that comes while the Undo waits stays unread. */
export function shownReads(root: string): ReadMark[] {
  const top = new Map<string, number>();
  for (const [, data] of queryClient.getQueriesData<{ pages?: { messages?: ChatMessage[] }[] }>({ queryKey: timelineKey(root) }))
    for (const page of data?.pages ?? [])
      for (const m of page.messages ?? []) {
        if (typeof m.seq !== 'number' || m.pending) continue;
        const id = m.conversation_id ?? root;
        top.set(id, Math.max(top.get(id) ?? 0, m.seq));
      }
  return [...top].slice(0, READ_MARKS_MAX).map(([thread_id, seq]) => ({ thread_id, seq }));
}

export type ReadMark = { thread_id: string; seq: number };

/** `reads` with `mark` in it: its thread read up to the later of the two. */
function withRead(reads: ReadMark[], mark?: ReadMark): ReadMark[] {
  if (!mark) return reads;
  const has = reads.some((r) => r.thread_id === mark.thread_id);
  const out = reads.map((r) => (r.thread_id === mark.thread_id ? { ...r, seq: Math.max(r.seq, mark.seq) } : r));
  return has ? out : [...out, mark].slice(0, READ_MARKS_MAX);
}

const failed = (e: unknown, what: string) =>
  void toast({ text: isMoved(e) ? 'It changed since you saw it: it is back in your Inbox' : `Couldn't ${what}`, kind: 'failed' });

/** Mark Read: the card leaves at once; after the Undo window one write goes. A thread is read up to what the card showed,
    with an open @ marked Done in the same write at the version the person saw (409 when it moved on: nothing is read,
    and the card is back). If a thread has neither shown messages nor an open @, fail closed without dismissing it so
    unloaded messages are never marked read unshown. Mail is read, or read and archived, in one Gmail change. */
export function markRead(t: Triage, item: InboxItem, archive = false) {
  const reads = item.lane === 'threads' && item.thread_id ? shownReads(item.thread_id) : [];
  const done = item.lane === 'threads' && !!item.mention;
  if (item.lane === 'threads' && !reads.length && !done) {
    toast({ text: "Messages haven't loaded. Try again.", kind: 'failed' });
    if (item.thread_id) void queryClient.prefetchInfiniteQuery({ ...timelineQuery(item.thread_id), staleTime: 0 });
    return;
  }
  t.hold(item, 'read');
  const run: Send = async ({ keepalive }) => {
    try {
      if (item.lane === 'mail') await organizeMail(item, archive ? 'read_and_archive' : 'mark_read', { keepalive });
      else if (reads.length || done)
        await markItem(
          {
            item_ref: item.item_ref,
            ...(reads.length && { read_marks: reads }),
            ...(done && { state: 'done' as const, expected_version: item.item_version }),
          },
          { keepalive },
        );
      await rereadInbox();
    } catch (e) {
      failed(e, 'save that triage');
      void rereadInbox();
    } finally {
      t.release(item);
    }
  };
  t.commits.schedule(pendingKey(item), archive ? 'Read and archived' : 'Marked read', run, () => t.release(item, true));
}

/** A thread replied to from the box: read up to the newest message the card holds now (the reply sent among them),
    with no Done and no version, so a reply that moved the item on never makes the write a conflict. The card leaves
    at once and is let go once the Inbox is read again. */
export async function readAfterReply(t: Triage, item: InboxItem, sent?: ReadMark) {
  const reads = withRead(item.thread_id ? shownReads(item.thread_id) : [], sent);
  t.hold(item, 'read');
  try {
    if (reads.length) await markItem({ item_ref: item.item_ref, read_marks: reads });
  } catch (e) {
    failed(e, 'mark it read');
  } finally {
    try {
      await rereadInbox();
    } finally {
      t.release(item);
    }
  }
}

/** A card answered in place (Approve, Request changes, a hold's decision, a request's), once the server
    answered: taken, it leaves at once and is let go once the Inbox is read again without it; refused, the card is shown
    again, saying why, and a toast says so too. */
export async function answeredHere(t: Triage, item: InboxItem, ok: boolean) {
  if (!ok) {
    t.release(item, true);
    toast({ text: "Couldn't save that answer", kind: 'failed' });
    return;
  }
  t.hold(item, 'read');
  try {
    await rereadInbox();
  } finally {
    t.release(item);
  }
}

/** Snooze until `until`: written at once at the version the person saw; Undo brings it back. */
export const snooze = (t: Triage, item: InboxItem, until: string) => putAway(t, item, until);

/** Archive a task assigned to the person: out of their Inbox, still open and theirs; Undo brings it back. */
export const archiveTask = (t: Triage, item: InboxItem) => putAway(t, item);

async function putAway(t: Triage, item: InboxItem, until?: string) {
  t.hold(item, until ? 'snooze' : 'read');
  try {
    await markItem({ item_ref: item.item_ref, ...(until ? { state: 'snoozed', until } : { state: 'done' }), expected_version: item.item_version });
    toast({
      text: until ? 'Snoozed' : 'Archived',
      action: {
        label: 'Undo',
        run: () => {
          void markItem({ item_ref: item.item_ref, clear_state: true })
            .then(
              () => rereadInbox().then(() => t.focus?.(item.item_ref)),
              (e: unknown) => {
                failed(e, 'bring it back');
                void rereadInbox();
              },
            );
        },
      },
    });
    await rereadInbox();
  } catch (e) {
    failed(e, until ? 'snooze it' : 'archive it');
    void rereadInbox();
  } finally {
    t.release(item);
  }
}

/** Out of Snoozed and back in the person's main list now (the Snoozed view's Unsnooze): the next snoozed card shows. */
export async function unsnooze(t: Triage, item: InboxItem) {
  t.hold(item, 'read');
  try {
    await markItem({ item_ref: item.item_ref, clear_state: true });
    toast({ text: 'Back in your Inbox' });
  } catch (e) {
    failed(e, 'bring it back');
  } finally {
    try {
      await rereadInbox();
    } finally {
      t.release(item);
    }
  }
}

/** Keep it in the person's main list whatever a rule hides (the Hidden drawer's Pin). */
export async function pin(item: InboxItem, pinned = true) {
  try {
    await markItem({ item_ref: item.item_ref, pinned });
    toast({ text: pinned ? 'Pinned to your Inbox' : 'Unpinned' });
  } catch {
    toast({ text: pinned ? "Couldn't pin it" : "Couldn't unpin it", kind: 'failed' });
  } finally {
    void rereadInbox();
  }
}

/** Bounded bulk archive for mail items from a single mailbox (capped at 500 `msg_ids`): holds all selected cards
    optimistically and schedules one group Undo commit executing a single `POST /api/v2/mail/messages/organize` call. */
export function bulkArchiveMail(t: Triage, selected: readonly InboxItem[]): boolean {
  const mail = selected.filter((i) => i.lane === 'mail' && !!i.mailbox && (i.msg_ids?.length ?? 0) > 0);
  if (!mail.length) return false;
  const mailbox = mail[0]!.mailbox!;
  const sameBox = mail.filter((i) => i.mailbox === mailbox);
  const picked: InboxItem[] = [];
  const ids: string[] = [];
  const seen = new Set<string>();
  for (const item of sameBox) {
    const add = (item.msg_ids ?? []).filter((id) => !seen.has(id));
    if (ids.length + add.length > BULK_MAIL_MSG_CAP) break;
    for (const id of add) {
      seen.add(id);
      ids.push(id);
    }
    picked.push(item);
  }
  if (!picked.length || !ids.length) return false;
  if (t.holdMany) t.holdMany(picked, 'read');
  else for (const item of picked) t.hold(item, 'read');
  const key = `bulk:${mailbox}:${picked.map((i) => pendingKey(i)).join('|')}`;
  const run: Send = async ({ keepalive }) => {
    try {
      await organizeMailBatch(mailbox, ids, 'read_and_archive', { keepalive });
      await rereadInbox();
    } catch (e) {
      failed(e, 'archive those emails');
      void rereadInbox();
    } finally {
      if (t.releaseMany) t.releaseMany(picked, false);
      else for (const item of picked) t.release(item);
    }
  };
  const label = picked.length === 1 ? 'Read and archived' : `Archived ${picked.length} emails`;
  t.commits.schedule(key, label, run, () => {
    if (t.releaseMany) t.releaseMany(picked, true);
    else for (let i = picked.length - 1; i >= 0; i--) t.release(picked[i]!, i === 0);
  });
  return true;
}

/** Pass an Inbox item to teammates or agents: with `wait` true it leaves Main for With others. */
export async function passToTeam(t: Triage, item: InboxItem, body: InboxPassBody, names?: string[]) {
  if (body.wait !== false) t.hold(item, 'pass');
  try {
    const res = await passItem(body);
    const who = names && names.length ? `With ${names.slice(0, 2).join(', ')}${names.length > 2 ? ` +${names.length - 2}` : ''}` : 'Passed';
    toast({ text: body.wait === false ? 'Added to Team chat' : who });
    await rereadInbox();
    return res;
  } catch (e) {
    failed(e, 'pass it');
    void rereadInbox();
    return null;
  } finally {
    if (body.wait !== false) t.release(item);
  }
}

/** Hand a delegated item back to its owner's Main Inbox (delegate "Send back" or owner "Take back"). */
export async function returnToOwner(t: Triage, item: InboxItem, threadId: string, opts: { takeBack?: boolean; note?: string } = {}) {
  t.hold(item, 'read');
  try {
    await returnPassedItem({ thread_id: threadId, ...(opts.note ? { note: opts.note } : {}) });
    toast({ text: opts.takeBack ? 'Back in your Inbox' : 'Sent back' });
  } catch (e) {
    failed(e, opts.takeBack ? 'take it back' : 'send it back');
  } finally {
    try {
      await rereadInbox();
    } finally {
      t.release(item);
    }
  }
}

/** Where the item lives in the app (Review on a held write, the Hidden drawer's Open). */
export function nativeHref(item: InboxItem): string | undefined {
  if (item.lane === 'threads' && item.thread_id) return `/threads/${encodeURIComponent(item.thread_id)}`;
  if (item.lane === 'mail' && item.mailbox && item.mail_thread_id)
    return `/threads/mail?box=${encodeURIComponent(item.mailbox)}&open=${encodeURIComponent(item.mail_thread_id)}`;
  if (item.task_number != null) return `/task/${item.task_number}`;
  if (item.task_id) return `/task/${encodeURIComponent(item.task_id)}`;
  return item.href || undefined;
}
