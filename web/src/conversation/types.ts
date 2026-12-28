import type { ReactNode } from 'react';
import type { IconName } from '@/kit/Icon';
import type { FromPage } from '@/shell/pageOwner';
import type { Resend } from './queries';

/** Where the conversation sits: Tico's sheet, the 320 second chat, an agent's page (stretching), a task's chat. */
export type Variant = 'tico' | 'side' | 'page' | 'task';


export interface Attachment {
  id: string;
  name?: string;
  title?: string;
  content_type?: string;
  /** Where its bytes are (`/api/v2/files/<id>…`). */
  url?: string;
  size?: number;
  /** A page's signed address to show it live from (backend/visuals.py), fresh on each read; null when it can't. */
  src?: string | null;
  file_id?: string;
  version?: number;
  /** A page app (backend/page_apps.py): framed sealed, with its bridge. */
  app?: boolean;
}

/** What a message's `refs` holds that this module reads; the server sends more. */
export interface Refs {
  /** The page it was written on (backend/page_owners.py check_from): its owner's turn reads it. */
  from_page?: FromPage;
  /** An assistant action proposal (a confirm or approval card). */
  action?: string;
  /** The run that posted this reply via a tool (`by_run` wins over `turn_id`). */
  by_run?: string;
  /** The run that posted this reply: its live row gives way to it. */
  turn_id?: string;
  /** What Tico did on the page, one line each ("Opened Agents"). */
  did?: string | string[];
  /** A finished task's ✓ line among the messages (doneLines): the tick in the done green. */
  done?: boolean;
  /** Tico could not do something: shown as a fault line. */
  fault?: string;
  attachments?: Attachment[];
  /** Said in Slack: the channel, the message and its thread there (`thread_ts` is empty on a thread's first message),
      and the message's own link. */
  slack?: { channel?: string; channel_name?: string; ts?: string; thread_ts?: string | null; permalink?: string };
  [k: string]: unknown;
}

/** The message a reply answers, as the timeline quotes it (`reply_to`); `hidden` when the reader may not see it. */
export interface ReplyQuote {
  id: string;
  author?: string;
  author_name?: string;
  excerpt?: string;
  hidden?: boolean;
}

/** A timeline row (GET /api/v2/threads/{id}/timeline?flat=1), plus the local fields of a pending send. */
export interface ChatMessage {
  id: string;
  seq?: number | null;
  revision?: number;
  conversation_id?: string;
  thread_id?: string;
  depth?: number;
  sender_id?: string;
  sender_name?: string;
  kind?: string;
  body?: string | null;
  created_at?: string;
  deleted?: boolean;
  hidden?: boolean;
  refs?: Refs;
  run?: { run_id?: string; steps?: number; took_s?: number } | null;
  /** The message this one answers; `reply_to` is its quote (null: none). The stream sends only `in_reply_to`. */
  in_reply_to?: string | null;
  reply_to?: ReplyQuote | null;
  /** Local only: a send that has not been answered, or that failed. */
  pending?: 'sending' | 'failed' | 'held';
  /** Local only: the server's reason a send failed. */
  sendError?: string;
  /** Local only: the files a pending send carries, kept for Retry. */
  files?: File[];
  /** Local only: the request a pending send was sent as, and its Idempotency-Key: Retry sends exactly that again. Gone
      with the row. */
  resend?: Resend;
  /** Each Warn rule this bot's message broke, as its reader reads it (backend/rule_breaks.py view): the question
      "Yes, block" or "Don't block" on the message, or its answer. */
  rule_breaks?: RuleBreak[];
  /** What a reply to a Human approval ask counted as (backend/approval_asks.py views), once the decision model read
      it: the muted line under it, and Undo for whoever wrote it while it counts. */
  approval?: MessageApproval;
  /** When its author took back its @s (backend/thread_edits.py withdraw_mentions): it stays, shown quietly, waiting on
      no one. */
  withdrawn_at?: string | null;
}

/** A reply to a stage's Human approval ask, as it counted: `approved` ("Counted as approval"), `sent_back`, `undone`
    once its writer took it back, or `not_counted` when the model could not tell. */
export interface MessageApproval {
  state: 'approved' | 'sent_back' | 'undone' | 'not_counted';
  line: string;
  by: string;
  can_undo: boolean;
}

/** A Warn rule's break, saved on the rule (backend/rule_breaks.py view). The first line, note and where it was are
    empty for a reader who may not read that message now. */
export interface RuleBreak {
  id: string;
  rule_id: string;
  rule_text: string;
  bot: string;
  bot_name: string;
  first_line: string;
  message_id: string | null;
  task_id: string | null;
  conversation_id: string | null;
  created_at: string;
  answer: 'block' | 'pass' | null;
  answered_by: string | null;
  answered_by_name: string | null;
  answered_at: string | null;
  note: string | null;
  bot_told: boolean | null;
  may_answer: boolean;
  may_undo: boolean;
}

export interface TimelinePage {
  messages: ChatMessage[];
  next_cursor?: string | number | null;
  read_marks?: Record<string, number>;
  /** First page only: the thread it reads, whose root's bot status `bot_status` is (a sub-thread's root is another). */
  thread?: { root_id?: string | null } | null;
  /** First page only: the bots the thread waits on, and the version of that read (a later read is never older). */
  bot_status?: BotWait[];
  bot_status_version?: number;
  /** First page only: what finished runs left running, as the bot status gives it. */
  left_running?: LeftRunning[];
}

/** A finished run that left a command, schedule or child agent running on its computer (backend/kept_sessions.py), sent
    only to a reader who may stop it. */
export interface LeftRunning {
  actor: string;
  name: string;
  run_id: string;
  since: string;
  /** A Stop was asked for; its computer has not ended it yet. */
  stopping: boolean;
}

/** A reply being written, from the `runs` topic (compact output). */
export interface LiveRun {
  run: string;
  /** bot:<id> */
  bot: string;
  parts: string[];
  typing: string | null;
  /** The last thing it did: 'think' before any output, 'work' on a tool step, 'type' while text streams; 'wait': it
      got the message and its run has not started (replying.ts draws it from the thread's bot status). */
  doing: 'think' | 'work' | 'type' | 'wait';
  /** Its newest tool call in a few words ("Reading Finance"), from the `runs` topic's step `label`; while it waits, what
      it finishes first ("Busy with other work"). */
  label?: string;
  /** Since when it has worked on the message (its status row's `since`): its line counts the minutes past two. */
  since?: string;
  ended: boolean;
}

/** A person's message that woke a bot here, and what became of it (GET /api/v2/threads/{id}/bot-status,
    backend/thread_bot_status.py): the timeline's first page brings them and the `threads` topic's `bot_status` keeps
    them current. */
/** A wait's one fix: a page to open (`href`, an old-app "#/" address), or an action to run (`post`, e.g. Wake now). */
export interface BotFix {
  label: string;
  href: string | null;
  post?: string;
}

export interface BotWait {
  actor: string;
  name: string;
  /** 'up_next': it got the message and finishes other work first; 'cant_reply': something stops it (`detail` says
      what); 'working': a run took it; 'deferred': waiting for its next turn or digest (`until` if a deadline is set);
      'replied', 'no_reply': how that run ended, for a minute; 'stopped': its run stopped before replying, kept until
      it is retried, a newer message or turn supersedes it, or its task ends. */
  state: 'up_next' | 'cant_reply' | 'working' | 'deferred' | 'replied' | 'no_reply' | 'stopped';
  detail: string;
  since: string;
  /** The run, while it works and the reader reads it. */
  run_id: string | null;
  /** The message that woke it (the newest, when several did). */
  message_id: string;
  /** Where a person fixes what stops it ('cant_reply' only): the server's label and page (an old-app "#/" address). */
  fix?: BotFix | null;
  /** The claim's code for what stops it ('cant_reply' only), e.g. 'payer_wait' (backend/wait_reasons.py). */
  code?: string | null;
  /** When a plan's usage limit resets ('cant_reply') or a deferred delivery's deadline ('deferred'), ISO: the line
      says it in the reader's time. */
  until?: string | null;
  /** The wake of `message_id`: what a Retry names (POST /api/v2/wakes/{wake_id}/retry). */
  wake_id?: string;
  /** 'stopped' only: this reader may Retry it now (running it again repeats nothing, and they may wake the agent here). */
  retryable?: boolean;
  /** 'stopped' and `retryable` only: the stopped run, which a Retry claims. */
  retry_id?: string | null;
}

/** A row of a task's Comments that is not a message, drawn among the messages by its time: one muted event line at the
    avatar edge (R3: Builder to QA Owner, Done), or a bundle of an agent's stored activity between two messages that
    opens in place (R4: Builder, 6 files & links). Only lines inside the loaded messages' time are drawn. */
export interface StreamLine {
  key: string;
  /** When it happened (ISO). */
  at: string;
  /** Its mark, a stroke icon (check, close, refresh, arrow, file, link, tasks, alert, chevron). */
  icon: IconName;
  /** Who it names in bold, then the rest; `said`: what they said follows straight on ("You: Approved"). `to`: whom it
      went to from `who` (a handoff), drawn after an arrow. */
  who?: string;
  to?: string;
  said?: boolean;
  text: string;
  /** Who did it by another's hand ("Slack"), said apart after the line as "via Slack". */
  via?: string;
  /** Why, in sentences: a quiet line of its own under it, two lines at most (a stage move's reasons, a Done's note). */
  detail?: string;
  /** Where one line goes when tapped (a link, a merge-queue failure). */
  href?: string;
  /** R4: what it holds, each a line that may open what it names. */
  items?: { key: string; text: string; href?: string }[];
}

/** Something that waits on the person, drawn where it was asked (R2): under the message that asks it (`message`), with
    the amber dot before the asker's name; else a row of its own, by `who` at `at`. */
export interface StreamAsk {
  key: string;
  message?: string;
  who?: string | null;
  at?: string | null;
  /** What answering takes: its buttons, or its Review ›. */
  node?: ReactNode;
  /** A row of its own: what it asks, under who asked. */
  text?: string;
  /** A row of its own that is its card alone (an approval, a rule's hold, a stopped agent): its card names who asks. */
  bare?: boolean;
}
