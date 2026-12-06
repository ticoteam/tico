import { queryClient } from '@/data';
import { toast } from '@/kit/Toast';
import type { Commits } from './commits';
import { inboxKeys, isMoved, markItem, organizeMail, readThread, type InboxItem } from './queries';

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

/** What the primary button of a Tasks item says: it is answered or approved where it waits, never marked Done. */
export const answerLabel = (item: InboxItem) => (item.kind === 'hold' ? 'Review' : item.kind === 'approval' || item.kind === 'ok' ? 'Approve' : 'Answer');

export interface Triage {
  /** Take the card out of view now (the next one shows); `back` puts it back (Undo). */
  leave: (item: InboxItem) => void;
  back: (item: InboxItem) => void;
  commits: Commits;
}

const reread = () => void queryClient.invalidateQueries({ queryKey: inboxKeys.root });

/** Mark Read: the card leaves at once; after the Undo window the thread is read, and an open @ there is marked Done
    (at the version the person saw, so a later message brings it back). Mail is marked read in Gmail. `archive` also
    archives the mail. */
export function markRead(t: Triage, item: InboxItem, archive = false) {
  t.leave(item);
  const text = item.lane === 'mail' ? (archive ? 'Read and archived' : 'Marked read') : 'Marked read';
  const run = async () => {
    try {
      if (item.lane === 'threads' && item.thread_id) {
        await readThread(item.thread_id);
        if (item.mention) await markItem({ item_ref: item.item_ref, state: 'done', expected_version: item.item_version });
      } else if (item.lane === 'mail') {
        await organizeMail(item, 'mark_read');
        if (archive) await organizeMail(item, 'archive');
      }
    } catch (e) {
      if (!isMoved(e)) throw e;
      toast({ text: 'It changed since you saw it: it is back in your Inbox', kind: 'failed' });
    } finally {
      reread();
    }
  };
  t.commits.schedule(item.item_ref, text, run, () => t.back(item));
}

/** Snooze until `until`: written at once at the version the person saw; Undo brings it back. */
export async function snooze(t: Triage, item: InboxItem, until: string) {
  t.leave(item);
  try {
    await markItem({ item_ref: item.item_ref, state: 'snoozed', until, expected_version: item.item_version });
    toast({
      text: 'Snoozed',
      action: {
        label: 'Undo',
        run: () => {
          t.back(item);
          void markItem({ item_ref: item.item_ref, clear_state: true });
        },
      },
    });
  } catch (e) {
    t.back(item);
    toast({ text: isMoved(e) ? 'It changed since you saw it: look again' : "Couldn't snooze it", kind: 'failed' });
  }
}

/** Keep it in the person's main list whatever a rule hides (the Hidden drawer's Pin). */
export async function pin(item: InboxItem, pinned = true) {
  try {
    await markItem({ item_ref: item.item_ref, pinned });
    toast({ text: pinned ? 'Pinned to your Inbox' : 'Unpinned' });
  } catch {
    toast({ text: "Couldn't pin it", kind: 'failed' });
  }
}

/** Where the item lives in the app (the Hidden drawer's Open). */
export function nativeHref(item: InboxItem): string | undefined {
  if (item.lane === 'threads' && item.thread_id) return `/threads/${encodeURIComponent(item.thread_id)}`;
  if (item.lane === 'mail' && item.mailbox && item.mail_thread_id)
    return `/threads/mail?box=${encodeURIComponent(item.mailbox)}&open=${encodeURIComponent(item.mail_thread_id)}`;
  if (item.task_number != null) return `/task/${item.task_number}`;
  if (item.task_id) return `/task/${encodeURIComponent(item.task_id)}`;
  return item.href || undefined;
}
