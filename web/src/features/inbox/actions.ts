import type { IconName } from '@/kit/Icon';
import type { InboxItem } from './queries';
import { inlineOf } from './triage';

export interface ActionGuideRow {
  icon: IconName;
  label: string;
  gesture?: string;
  body: string;
}

export interface CardActionGuide {
  title: string;
  rows: ActionGuideRow[];
  /** One quiet line under the rows (a thread's: where replies post). */
  note?: string;
}

/** Exact plain-English guide for the single (i) indicator on an Inbox card, covering every button and swipe gesture
    for this lane, task kind and section. */
export function cardActionGuide(
  item: InboxItem,
  section: 'main' | 'snoozed' | 'passed' = 'main',
  opts: { holdAway?: boolean; canMove?: boolean; hasNext?: boolean; docReview?: boolean } = {},
): CardActionGuide {
  if (section === 'passed') {
    return {
      title: 'With others actions',
      rows: [
        {
          icon: 'arrow',
          label: 'Take back',
          gesture: 'Swipe right',
          body: 'Moves this item back to your Main Inbox right now.',
        },
        {
          icon: 'person',
          label: 'Pass',
          body: 'Adds another teammate or agent to the linked Team chat or posts a follow-up note.',
        },
        {
          icon: 'chevron',
          label: 'Next card',
          gesture: 'Swipe left',
          body: 'Moves to the next item waiting with others.',
        },
      ],
    };
  }
  if (section === 'snoozed') {
    return {
      title: 'Snoozed actions',
      rows: [
        {
          icon: 'clock',
          label: 'Unsnooze',
          gesture: 'Swipe right',
          body: 'Moves this item back to your Main Inbox right now.',
        },
        {
          icon: 'chevron',
          label: 'Next card',
          gesture: 'Swipe left',
          body: 'Moves to the next snoozed card without changing its snooze.',
        },
      ],
    };
  }

  if (item.lane === 'mail') {
    return {
      title: 'Email actions',
      rows: [
        {
          icon: 'archive',
          label: 'Mark read & archive',
          gesture: 'Swipe left',
          body: 'Marks this thread read in Gmail and moves it out of your Gmail Inbox to All Mail (never deleted; Undo restores both).',
        },
        {
          icon: 'clock',
          label: 'Snooze',
          gesture: 'Swipe right',
          body: 'Hides this email from your Inbox until the time you pick (tomorrow morning on swipe). Returns early if a new reply arrives.',
        },
      ],
    };
  }

  if (item.lane === 'threads') {
    return {
      title: 'Thread actions',
      rows: [
        {
          icon: 'check',
          label: 'Mark read',
          gesture: 'Swipe left',
          body: item.mention
            ? 'Marks seen messages read and closes your @mention so this thread leaves your Inbox. Returns if someone replies.'
            : 'Marks seen messages read and clears this card from your Inbox. Returns if someone replies.',
        },
        {
          icon: 'clock',
          label: 'Snooze',
          gesture: 'Swipe right',
          body: 'Hides this thread until the time you pick (tomorrow morning on swipe). Returns early if someone posts a new message.',
        },
      ],
      note: item.title ? `Replies post to: ${item.reply_thread_id ? `a thread in ${item.title}` : item.title}` : undefined,
    };
  }

  const inline = inlineOf(item);
  const rows: ActionGuideRow[] = [];

  if (item.kind === 'task') {
    return {
      title: 'Task actions',
      rows: [
        {
          icon: 'archive',
          label: 'Archive',
          gesture: 'Swipe left',
          body: 'Takes this task out of your Inbox. It stays open and assigned to you, and new messages on it still reach you.',
        },
        {
          icon: 'clock',
          label: 'Snooze',
          gesture: 'Swipe right',
          body: 'Hides this task from your Inbox until the time you pick (tomorrow morning on swipe). Does not change the task.',
        },
        { icon: 'arrow', label: 'Open task', body: 'Opens the task to review or work on it.' },
      ],
    };
  }

  if (item.snoozable) {
    rows.push({
      icon: 'clock',
      label: 'Snooze',
      gesture: 'Swipe right',
      body: 'Hides this wait from your Inbox and Needs you until the time you pick (tomorrow morning on swipe). Does not change the task or wake any agent; returns early if the ask changes or the agent writes on it.',
    });
  }

  if (inline === 'ask') {
    rows.push({
      icon: 'reply',
      label: 'Push back',
      body: 'Sends "I don\'t have enough context to act on this. Please clarify…" as Request changes and hands the ask back to whoever asked.',
    });
    if (opts.canMove) {
      rows.push({
        icon: 'more',
        label: 'More task actions',
        body: opts.hasNext
          ? 'Move the task forward to its next stage, or mark it done / close it right from Inbox (with Undo).'
          : 'Mark this task done or close it right from Inbox (with Undo).',
      });
    }
  }

  rows.push({
    icon: 'chevron',
    label: 'Next card',
    gesture: 'Swipe left',
    body: 'Skips to the next card without answering or changing anything — this task stays waiting in your Inbox.',
  });

  if (inline === 'hold' && !opts.holdAway) {
    rows.push({
      icon: 'tasks',
      label: 'Keep blocked / Send anyway',
      body: 'Decides this held write right here. Held writes cannot be snoozed.',
    });
  } else if (inline === 'ask') {
    rows.push({
      icon: opts.docReview ? (opts.canMove ? (opts.hasNext ? 'arrow' : 'check') : 'arrow') : 'tasks',
      label: opts.docReview ? (opts.canMove ? (opts.hasNext ? 'Move forward' : 'Mark done') : 'Review the document') : 'Answer buttons',
      body: opts.docReview
        ? opts.canMove
          ? opts.hasNext
            ? 'Moves this task forward to its next stage and clears it from your Inbox. Use Review the document to sign off on the page itself.'
            : 'Marks this task done (with Undo) and clears it from your Inbox. Use Review the document to sign off on the page itself.'
          : 'Opens this document on the task so you can review and sign off on the exact version shown.'
        : 'Approving or requesting changes answers the ask right here and clears this card from your Inbox.',
    });
  } else if (inline === 'request') {
    rows.push({
      icon: 'tasks',
      label: 'Request buttons',
      body: item.snoozable
        ? 'Answers this request right here and clears it from your Inbox.'
        : 'Resolves this request right here. This wait cannot be snoozed.',
    });
  } else {
    rows.push({
      icon: 'arrow',
      label: item.kind === 'hold' ? 'Review' : 'Answer',
      body:
        item.kind === 'hold'
          ? 'Opens where this held write is reviewed. Held writes cannot be snoozed.'
          : 'Opens where this wait is answered.',
    });
  }

  return { title: 'Task actions', rows };
}

export type SwipeActionKind = 'archive_mail' | 'archive_task' | 'mark_read' | 'skip' | 'snooze' | 'unsnooze' | 'take_back';

export interface CardSwipeSide {
  label: string;
  icon: IconName;
  action: SwipeActionKind;
  tone: 'clear' | 'defer' | 'skip';
}

export interface CardSwipeSpec {
  left: CardSwipeSide | null;
  right: CardSwipeSide | null;
}

/** What swiping the current card left or right does, for every lane, task kind and section. */
export function swipeSpec(item: InboxItem, section: 'main' | 'snoozed' | 'passed' = 'main', hasNext = true): CardSwipeSpec {
  if (section === 'passed') {
    return {
      left: hasNext ? { label: 'Next', icon: 'chevron', action: 'skip', tone: 'skip' } : null,
      right: item.side?.thread_id ? { label: 'Take back', icon: 'arrow', action: 'take_back', tone: 'clear' } : null,
    };
  }
  if (section === 'snoozed') {
    return {
      left: hasNext ? { label: 'Next', icon: 'chevron', action: 'skip', tone: 'skip' } : null,
      right: { label: 'Unsnooze', icon: 'clock', action: 'unsnooze', tone: 'clear' },
    };
  }
  if (item.lane === 'mail') {
    return {
      left: { label: 'Archive', icon: 'archive', action: 'archive_mail', tone: 'clear' },
      right: { label: 'Snooze', icon: 'clock', action: 'snooze', tone: 'defer' },
    };
  }
  if (item.lane === 'threads') {
    return {
      left: { label: 'Mark read', icon: 'check', action: 'mark_read', tone: 'clear' },
      right: { label: 'Snooze', icon: 'clock', action: 'snooze', tone: 'defer' },
    };
  }
  if (item.kind === 'task') {
    return {
      left: { label: 'Archive', icon: 'archive', action: 'archive_task', tone: 'clear' },
      right: { label: 'Snooze', icon: 'clock', action: 'snooze', tone: 'defer' },
    };
  }
  return {
    left: hasNext ? { label: 'Next', icon: 'chevron', action: 'skip', tone: 'skip' } : null,
    right: item.snoozable ? { label: 'Snooze', icon: 'clock', action: 'snooze', tone: 'defer' } : null,
  };
}
