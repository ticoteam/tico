import { useInfiniteQuery, useQueries, useQuery } from '@tanstack/react-query';
import { useEffect, useEffectEvent, useLayoutEffect, useRef, useState, type ReactNode } from 'react';
import { refusalFor } from '@/actions';
import { haptic } from '@/desktop';
import { toast } from '@/kit/Toast';
import { meQuery, queryClient, useActorIdentity, useNaming, type ActorIdentity } from '@/data';
import { DidLine } from '@/kit/DidLine';
import { Link } from '@/kit/Link';
import { useFollow, type TimelineView } from '@/live';
import { capCount } from '@/kit/Count';
import { IconButton } from '@/kit/IconButton';
import { motionLevel } from '@/motion';
import { VirtualList, type VirtualListHandle } from '@/kit/VirtualList';
import { SheetHead } from '@/shell';
import { fromPage, pageAt, type FromPage } from '@/shell/pageOwner';
import { usePageName } from '@/tico/pageName';
import { faultHides } from '@/pagekinds';
import { ChatFault, chatGone } from './ChatFault';
import { AimContext, aimWords, NO_AIM, readAims, writeAims, type Aim, type AimChanges, type AimState } from './aim';
import { MessageBones } from './Bones';
import { useLanded } from './useLanded';
import { BlockerLine, DoneRunLine, GroupLine, QuietDayLine, ReportLine, type FeedBlocker, type FeedGroup, type FeedLine } from './FeedLines';
import { Composer } from './Composer';
import { readDraft, writeDraft } from './drafts';
import { clock, dayKey, dayLabel } from './dates';
import { useToday } from './useToday';
import { foldDoneRuns, type DoneRun } from './doneRuns';
import { foldQuietDays, quietDayOf, reportsQuiet, type QuietDay, type Report } from './quiet';
import { isDoneLine } from './taskDots';
import { Face, LeftRunningLine, LiveRow, Message, ReplyLine, whoOf } from './Message';
import { RevealRuleCheck } from './RuleBreaks';
import { jumpTo, onJump } from './Outline';
import { ChatPlace } from './Rich';
import { unnamedWords } from '@/lib/actors';
import { quoteFrom, quoteOf, Replying } from './Quote';
import { SessionLine, type Session } from './Session';
import { installConversationLive, isDmChanged, markRead, placeOf, postableQuery, rootOf, rowsOf, sendMessage, timelineQuery, useUnsent, waitsKey, withUnsent, type TaskSend } from './queries';
import { useLeftRunning, useReplying, type Answering, type ShownIn } from './replying';
import { ReplyBox } from './ReplyBox';
import { StreamLineRow } from './Stream';
import type { ChatMessage, StreamAsk, StreamLine, Variant } from './types';
import { windowOf, type StreamWindow } from './window';
import { useDot } from './TicoDot';
import { VisibilityChip } from './VisibilityChip';

export { TicoDot } from './TicoDot';

/** Within this many pixels of the end counts as "at the bottom": what comes in is read, and the asks over the box come back. */
const READ_PX = 24;
/** Scrolled up past this, the asks over the box (Tico's chips) fade away. More than their own height, so the room
    they give back cannot bring the chat to its end again. */
const UP_PX = 120;
/** When a chat opens anchored on a specific message (`focus`), show Jump to latest once this much sits below the fold
    so newer updates off the bottom of a short Inbox card are never hidden without a cue. */
const FOCUS_JUMP_PX = 80;
/** Same-sender messages this far apart (or with missing/out-of-order timestamps) start a new author/time header. */
const CONT_GAP_MS = 15 * 60 * 1000;
/** A row's guess before it is measured. */
const ROW_PX = 60;
/** Pages a jump loads before it asks where its message is: one that is gone stops there, any other is paged back to,
    however old, and no further than its own place. */
const JUMP_PAGES = 40;
/** How long the row a jump or a deep link lands on stays lit. */
const LIT_MS = 2400;
const frame = () => new Promise((r) => requestAnimationFrame(() => r(null)));

export interface ConversationProps {
  id: string;
  variant: Variant;
  /** Who it is with: the head of a second chat and the box's "Message …". Tico's sheet says "Tico". */
  title?: string;
  /** The face in a second chat's head (bot:<id> or human:<id>). */
  actor?: string;
  /** A second chat's head, under the name: which of the agent's chats this is (a task's, or its main chat). */
  session?: Session;
  /** Header visibility chip text for DM / Assistant chats (Guard S3). */
  visibility?: string;
  /** Whether the chat is tainted with personal integration data (Guard S1). */
  tainted?: boolean;
  /** The page it was written on, sent as `from_page` with each message (nothing is drawn). Defaults to the address's
      page (shell/pageOwner.ts) with its own name. */
  from?: FromPage | null;
  /** With no messages yet: words to start with, each a press that puts them in the box (nothing is sent). */
  starters?: readonly string[];
  /** Optional introduction once the whole timeline has loaded with nothing to show. */
  welcome?: ReactNode;
  /** The Agent bar's: each message goes to the sender's DM with exactly this agent, found by the server as it writes;
      `onMoved` when that is another thread than this one (the chat then shows that one). */
  toDm?: string;
  onMoved?: (thread: string) => void;
  /** Above the composer, in the chat's foot: a card the chat is waiting on (a task's answer card). */
  foot?: ReactNode;
  /** What a message draws in place of its text, when it is more than words (a thread's call card). */
  card?: (m: ChatMessage) => ReactNode;
  /** What someone else's message draws under its words (Tico's approval card). */
  below?: (m: ChatMessage) => ReactNode;
  /** false: the person may read but not write here (an archived, closed or meeting thread): no box. */
  canPost?: boolean;
  /** Who may write here is still being read: no box yet, its room kept. */
  boxPending?: boolean;
  /** While `canPost` is false, the one muted line in the box's place that says why ("Archived · read only"). */
  readOnly?: string | null;
  /** The box's own words in place of "Message …": a person's own task, which they write on, not to themself. */
  compose?: string;
  /** Not the thread's own messages, drawn among them by time (a team's updates, through `card`): no reply, no rating. */
  extra?: ChatMessage[];
  /** `extra` or `asks` still being read: the messages wait a moment for them as the chat first loads (useLanded). */
  extraPending?: boolean;
  /** Tico's feed: lines that are not messages at all, drawn among them by time (a day's group, a hold with Fix), each
      one quiet line in its day's place that never opens a day of its own. Typed here and nowhere read from a message,
      so no stored message's refs can draw one. */
  feed?: readonly FeedLine[];
  /** An agent's page: a run of three or more finished tasks' ✓ lines, nothing else between them, folds into one line
      that opens in place (doneRuns.ts). */
  foldDone?: boolean;
  /** This thread as the shell's `?chat=` (a second chat's own address): a page a message links to opens beside it.
      Defaults to `thread:<id>`; Tico's sheet has none (it is always there). */
  chat?: string;
  /** Actor ids the box's @ list names first (a task's people and agents). */
  mentionFirst?: readonly string[];
  /** The only actor ids the box's @ list may name (a direct chat's members). */
  mentionOnly?: readonly string[];
  /** false: the box offers no @ list. A 1:1 chat with an agent needs none: every message reaches it (paradigms P8).
      Tico's own chat never has one, and nor does the Agent bar's (`toDm`). */
  mentions?: boolean;
  /** A task's chat: each message is a task comment, to `to`'s session when one is named (queries.ts Send.task). */
  task?: TaskSend;
  /** One view of a task's thread: its comments, each reply one level under its comment and Reply in place under it; or
      one agent's session, with that agent's reply being written. Neither marks the thread read by itself: the task's
      page does (one read mark per task). */
  view?: TimelineView;
  /** false: the box shows, but nothing can be sent from it (who may not message the agent). */
  canSend?: boolean;
  /** Over the messages of a chat drawn as the page: which chat this is, and the way out of it (an agent's session). */
  head?: ReactNode;
  /** A second chat's head, right after the name: the agent's status dots. */
  status?: ReactNode;
  /** A task's Comments: its stored activity as event lines and bundles (R3, R4), drawn among the messages by time and
      only inside the time the loaded messages cover, never from before the oldest one while older pages are left. */
  lines?: StreamLine[];
  /** A task's Comments: what waits on the person (R2), under the message that asks it, else a row of its own by its
      time (one older than the loaded messages stands at their top, so it is always in reach). The foot says "Your turn
      · N ↑" while any is out of view. */
  asks?: StreamAsk[];
  /** A row to bring into view and light up once it is drawn: a message's id, or an ask's key (a deep link). */
  focus?: string | null;
  /** Its page marks it read, not the chat: a task's own thread, one read mark per task (as a view of it). */
  pageReads?: boolean;
  /** A task's Comments: whom the box writes to until the person picks another (paradigms v3.2, composer token), a chip
      in the box: a Reply to the newest comment that asks them, else @ its owner or assignee; null, a plain comment.
      ↩ on a message aims it there, Request changes on an approval at its note (AimContext); × leaves the draft a plain
      comment. Left out: no chip, and Reply as each chat has it. */
  aim?: Aim | null;
  /** With `aim`: Request changes' note sent from its box when no card's own send is at hand (the draft restored after a
      reload): whether it was taken. */
  sendChanges?: (changes: AimChanges, note: string) => Promise<boolean>;
}

/** Whether the words already name `at` ("@ro"), so a send puts it first only once. */
const names = (text: string, at: string) => new RegExp(`(^|\\s)${at.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}(?![\\w.-])`).test(text);

type Item =
  | { k: 'day'; key: string; label: string; isNew: boolean }
  | { k: 'did'; key: string; text: string; fault: boolean; done: boolean; at?: string; task?: boolean }
  | DoneRun<Item>
  | Report
  | QuietDay
  | { k: 'group'; key: string; group: FeedGroup }
  | { k: 'blocker'; key: string; blocker: FeedBlocker }
  | { k: 'msg'; key: string; m: ChatMessage; cont: boolean; under?: string; prev?: string; ask?: StreamAsk }
  | Answering
  | { k: 'reply'; key: string; m: ChatMessage }
  | { k: 'line'; key: string; line: StreamLine }
  // an ask's own row: under the message that asks it (`of`, its answers alone), else by itself
  | { k: 'ask'; key: string; a: StreamAsk; of?: string };

/** What is drawn among the messages by its time: an event line or bundle, or an ask no loaded message backs. */
type Placed = { at: number; item: Item };

const timeOf = (iso: string | null | undefined): number => {
  const t = Date.parse(iso ?? '');
  return Number.isNaN(t) ? Infinity : t;
};

/** The lines and the standalone asks to draw among the messages, by time: only the lines inside the loaded messages'
    window (`windowOf`), none with no window; an ask from before it at its top, so it is always in reach. */
export function placedOf(lines: StreamLine[], asks: StreamAsk[], win: StreamWindow | null): Placed[] {
  const from = win?.from ?? -Infinity;
  const kept = win ? lines.filter((l) => timeOf(l.at) >= win.from && timeOf(l.at) <= win.to) : [];
  return [
    ...kept.map((line) => ({ at: timeOf(line.at), item: { k: 'line' as const, key: `line:${line.key}`, line } })),
    ...asks.map((a) => ({ at: Math.max(timeOf(a.at), from), item: { k: 'ask' as const, key: `ask:${a.key}`, a } })),
  ].sort((a, b) => a.at - b.at);
}

/** A message that is someone's (a person's or an agent's), not a Tico line: what Reply answers in a task's comments. */
const someones = (m: ChatMessage) => /^(human|bot):./.test(m.sender_id ?? '');

/** A task's comments as they read: each comment, then the replies under it, one level deep (a reply to a reply sits
    under the same comment). A reply whose comment is not loaded stays where it is, with its quote. `under` is the
    comment a reply sits under. */
export function nest(rows: ChatMessage[]): { m: ChatMessage; under?: string }[] {
  const byId = new Map(rows.map((m) => [m.id, m]));
  const topOf = (m: ChatMessage) => {
    let at = m;
    const seen = new Set([m.id]);
    for (let up = at.in_reply_to && byId.get(at.in_reply_to); up && !seen.has(up.id); up = at.in_reply_to && byId.get(at.in_reply_to)) {
      seen.add(up.id);
      at = up;
    }
    return at;
  };
  const tops: ChatMessage[] = [];
  const replies = new Map<string, ChatMessage[]>();
  for (const m of rows) {
    const top = topOf(m);
    if (top === m) tops.push(m);
    else replies.set(top.id, [...(replies.get(top.id) ?? []), m]);
  }
  return tops.flatMap((m) => [{ m }, ...(replies.get(m.id) ?? []).map((r) => ({ m: r, under: m.id }))]);
}

const didsOf = (m: ChatMessage): string[] => {
  const d = m.refs?.did;
  return (Array.isArray(d) ? d : d ? [d] : []).filter((x): x is string => typeof x === 'string' && !!x.trim());
};

/** A message drawn as one: its words, its files or a card, or a tombstone. */
const saysSomething = (m: ChatMessage) => !!m.deleted || !!(m.body ?? '').trim() || !!m.refs?.attachments?.length || !!m.refs?.action;

/** Whether a row draws anything in the list: a message that says something, or what Tico did. */
const displayable = (m: ChatMessage) => !m.hidden && (saysSomething(m) || didsOf(m).length > 0 || typeof m.refs?.fault === 'string');

/** The list as it reads, oldest first: day breaks, the "New" line, what Tico did, messages, and the agents answering
    (replying.ts). `nested`: a task's comments, each reply under its comment (`nest`), and the Reply being written there
    (`replying`). `stream`, a task's Comments: `placed`, lines and asks of their own, each ahead of the first message
    after it; `attached`, the ask each message carries by its id, its answers a row of their own right under it (so
    they are measured and reached as themselves); `log`, every message has its own author row, where ↩ sits. */
interface Stream {
  placed: Placed[];
  attached: Map<string, StreamAsk>;
  log: boolean;
}
const NO_STREAM: Stream = { placed: [], attached: new Map(), log: false };

function itemsOf(today: Date, rows: ChatMessage[], answering: Answering[], me: string | undefined, id: string, marks: Map<string, number> | null, nested = false, replying: ChatMessage | null = null, stream: Stream = NO_STREAM): Item[] {
  const { placed, attached, log } = stream;
  const out: Item[] = [];
  const left = [...placed];
  // the lines and asks from before a message go in ahead of it
  const flush = (before: number) => {
    while (left.length && left[0]!.at <= before) out.push(left.shift()!.item);
  };
  let day = '';
  // a day met again (rows out of time order: the list reads by sequence) gets a key of its own, as every row must
  const met = new Map<string, number>();
  let newShown = false;
  let last: ChatMessage | null = null;
  let prevMsg: string | undefined;
  const ordered = nested ? nest(rows) : rows.map((m) => ({ m, under: undefined }));
  // the "New" line, once: before the first message past the read mark as the list reads, a reply under an older
  // comment included
  const isNew = (m: ChatMessage) => {
    const mark = marks?.get(m.thread_id || id) ?? marks?.get(id);
    return !newShown && mark != null && typeof m.seq === 'number' && m.seq > mark && m.sender_id !== me && !m.pending;
  };
  for (const { m, under } of ordered) {
    if (m.hidden) continue;
    if (under) {
      if (m.deleted || (m.body ?? '').trim() || m.refs?.attachments?.length) {
        if (isNew(m)) {
          newShown = true;
          out.push({ k: 'day', key: 'new', label: 'New', isNew: true });
        }
        out.push({ k: 'msg', key: m.id, m, cont: false, under, prev: prevMsg });
        prevMsg = m.id;
      }
      last = null;
      continue;
    }
    if (left.length) {
      const before = out.length;
      flush(timeOf(m.created_at));
      if (out.length > before) last = null;
    }
    const d = dayKey(m.created_at);
    if (d && d !== day) {
      day = d;
      const n = (met.get(d) ?? 0) + 1;
      met.set(d, n);
      out.push({ k: 'day', key: n > 1 ? `day:${d}:${n}` : `day:${d}`, label: dayLabel(m.created_at, today), isNew: false });
      last = null;
    }
    if (isNew(m)) {
      newShown = true;
      out.push({ k: 'day', key: 'new', label: 'New', isNew: true });
      last = null;
    }
    const dids = didsOf(m);
    for (const [i, text] of dids.entries()) out.push({ k: 'did', key: `did:${m.id}:${i}`, text, fault: false, done: m.refs?.done === true, at: m.created_at, task: isDoneLine(m) });
    if (typeof m.refs?.fault === 'string') out.push({ k: 'did', key: `fault:${m.id}`, text: m.refs.fault, fault: true, done: false });
    if (dids.length || m.refs?.fault) last = null;
    if (!saysSomething(m)) continue;
    // a task's comments are a log: each has its author row (where a phone's Reply sits), never run on from the one above;
    // one written for the person by someone else (refs.via) starts its own run, so its line says who wrote it; a gap of
    // CONT_GAP_MS or more (or missing/reversed times) also starts a fresh header so later updates never fuse under an
    // earlier ask's timestamp.
    const prevAt = last ? timeOf(last.created_at) : Infinity;
    const curAt = timeOf(m.created_at);
    const withinGap = Number.isFinite(prevAt) && Number.isFinite(curAt) && curAt >= prevAt && curAt - prevAt < CONT_GAP_MS;
    const cont = !nested && !log && !!last && last.sender_id === m.sender_id && last.refs?.via === m.refs?.via && withinGap;
    const ask = attached.get(m.id);
    out.push({ k: 'msg', key: m.id, m, cont, prev: prevMsg, ...(ask && { ask }) });
    if (ask?.node) out.push({ k: 'ask', key: `ask:${ask.key}`, a: ask, of: m.id });
    last = m;
    prevMsg = m.id;
  }
  flush(Infinity);
  out.push(...answering);
  if (replying) {
    // under the comment and its replies, or under the reply itself when its comment is not loaded
    const top = ordered.find((x) => x.m.id === replying.id)?.under ?? replying.id;
    const at = out.findLastIndex((it) => it.k === 'msg' && (it.key === top || it.under === top));
    if (at >= 0) out.splice(at + 1, 0, { k: 'reply', key: `reply:${replying.id}`, m: replying });
  }
  return out;
}

/** The messages from others after `seen` (the newest when the person scrolled away): what Jump to latest counts. */
function newSince(items: Item[], seen: string, me: string | undefined): number {
  const from = items.findLastIndex((it) => it.key === seen);
  if (from < 0) return 0;
  let n = 0;
  for (const it of items.slice(from + 1)) if (it.k === 'msg' && it.m.sender_id !== me && !it.m.hidden) n++;
  return n;
}

/** Which agents' answers a view of a task's thread draws: a session, its agent's; the comments, those to a comment
    loaded here; any other chat, all of them. */
function shownIn(view: TimelineView | undefined, rows: ChatMessage[]): ShownIn | undefined {
  if (!view) return undefined;
  if ('session' in view) return (bot) => bot === view.session;
  const ids = new Set(rows.map((m) => m.id));
  return (_bot, message) => ids.has(message);
}

/** A teammate's page, `/team/<agent slug or id>` as features/team's whoHref writes it; none for Tico or no one. */
function teammateHref(actor: string | undefined, a: ActorIdentity | undefined): string | null {
  if (!actor || !/^(bot|human):./.test(actor)) return null;
  return `/team/${encodeURIComponent(a?.kind === 'agent' && a.slug ? a.slug : actor.slice(actor.indexOf(':') + 1))}`;
}

/* the page the person is on, by its own name (its h1, as the tab's title says it), not the window's "<name> - Tico". Kept
   current: a page whose data comes after the chat drew (a task opened beside its thread) names itself once it has. */
function useHerePage(): FromPage {
  usePageName(); // read again as the page changes
  return fromPage(typeof location === 'undefined' ? pageAt('/') : pageAt(location.pathname, location.search));
}


installConversationLive();

/** A second chat's head: the face and the name, which go to the teammate's page (one link is read out, the face's is
    for the pointer), and which of their chats this is; the frame adds its fold or close control. Drawn too while the chat
    cannot load, so that control stays. */
export function SideHead({ actor, name, session, status, visibility, tainted }: { actor?: string; name: string; session?: Session; status?: ReactNode; visibility?: string; tainted?: boolean }) {
  const { data: me } = useQuery(meQuery);
  const mate = useActorIdentity(actor);
  const mateHref = teammateHref(actor, mate);
  const face = <Face who={{ ...whoOf({ sender_id: actor ?? '' }, 'side', me?.id, undefined, mate?.hue), name }} size={28} />;
  const sub = session ? (
    <SessionLine session={session} />
  ) : visibility ? (
    <VisibilityChip label={visibility} tainted={tainted} />
  ) : undefined;
  return (
    <SheetHead
      kind="side"
      title={mateHref ? <Link className="head-name" href={mateHref}>{name}</Link> : name}
      lead={mateHref ? <Link className="head-face" href={mateHref} tabIndex={-1} aria-hidden>{face}</Link> : face}
      sub={sub}
      status={status}
    />
  );
}

/** `extra` less each finished task's ✓ line that a loaded "Back on …" in Tico's chat reports on: one about that task,
    sent at or after it finished (a report on an earlier finish leaves a later one's ✓). */
function withoutReported(rows: ChatMessage[], extra: ChatMessage[] | undefined, tico: boolean): ChatMessage[] | undefined {
  if (!tico || !extra) return extra;
  const reported = new Map<string, number>();
  for (const m of rows)
    if (m.refs?.report_back && typeof m.refs.task === 'string') reported.set(m.refs.task, Math.max(reported.get(m.refs.task) ?? -Infinity, Date.parse(m.created_at ?? '')));
  if (!reported.size) return extra;
  return extra.filter((m) => !(m.refs?.done === true && (reported.get(String(m.refs.task)) ?? -Infinity) >= Date.parse(m.created_at ?? '')));
}

/** The feed's lines to draw among the messages by time; while older pages are left, groups from before the oldest
    message loaded wait, while active blockers stay visible at the live end of the timeline. */
function feedIn(feed: readonly FeedLine[] | undefined, rows: ChatMessage[], more: boolean): Placed[] {
  if (!feed?.length) return [];
  const from = more ? (rows[0]?.created_at ?? '') : '';
  const finiteTime = (iso: string | null | undefined) => {
    const t = Date.parse(iso ?? '');
    return Number.isNaN(t) ? 0 : t;
  };
  const liveEnd = Math.max(0, ...rows.map((m) => finiteTime(m.created_at)), ...feed.map((l) => finiteTime(l.at))) + 1;
  return feed
    .filter((l) => l.kind === 'blocker' || l.at >= from)
    .map((l) => ({
      at: l.kind === 'blocker' ? liveEnd : timeOf(l.at),
      item: l.kind === 'group' ? { k: 'group' as const, key: l.key, group: l.group } : { k: 'blocker' as const, key: l.key, blocker: l.blocker },
    }));
}

/** The thread's rows with `extra` among them by time; while older pages are left, none from before the oldest loaded. */
function withExtra(rows: ChatMessage[], extra: ChatMessage[] | undefined, more: boolean): ChatMessage[] {
  if (!extra?.length) return rows;
  const at = (m: ChatMessage) => m.created_at ?? '';
  const from = more ? (rows[0]?.created_at ?? '') : '';
  const left = extra.filter((m) => at(m) >= from).sort((a, b) => (at(a) < at(b) ? -1 : 1));
  const out: ChatMessage[] = [];
  for (const m of rows) {
    while (left.length && at(left[0]!) < at(m)) out.push(left.shift()!);
    out.push(m);
  }
  return [...out, ...left];
}

export function Conversation({ id, variant, title, actor, session, visibility, tainted, from, starters, welcome, toDm, onMoved, foot, card, below, canPost: mayPost = true, boxPending = false, readOnly, compose, extra, extraPending = false, chat, mentionFirst, mentionOnly, task, view, canSend = true, head, status, lines, feed, foldDone = false, asks, focus, pageReads = false, mentions = true, aim, sendChanges }: ConversationProps) {
  useFollow({ thread: id });

  const { data: me } = useQuery(meQuery);
  const myId = me?.id;
  const timeline = useInfiniteQuery(timelineQuery(id, view));
  const hide = faultHides(timeline);
  // the box and its starters need me: they land with the messages, not after
  const laid = useLanded(id, !timeline.isPending, extraPending || !myId);
  const data = hide ? undefined : timeline.data;
  // nobody writes in a chat that is gone
  const canPost = mayPost && !(hide && chatGone(timeline.error));
  const comments = !!view && 'comments' in view;
  // the Agent bar's rows that failed when its DM changed under them, kept by its agent, for Retry here
  // a send that failed stays, with its words, files and Retry, even where a read of the timeline again no longer holds it
  const own = withUnsent(rowsOf(data), useUnsent(id, view));
  // Every agent answering, the same row in every chat: a session shows its own agent's, and every run of its here; the
  // comments, each agent's answer to a comment shown here (its work for anything else is in its session).
  const directBot = variant === 'tico' ? 'bot:tico' : actor?.startsWith('bot:') && !comments ? actor : undefined;
  // only a DM with its agent stops that agent's turn: a task's session and comments are the task's, not a DM
  const dm = !!directBot && variant !== 'task';
  const [sendingBot, setSendingBot] = useState<{ id: string; bot: string } | null>(null);
  const liveAnswering = useReplying(id, shownIn(view, own), view && 'session' in view ? view.session : undefined);
  const left = useLeftRunning(id).filter((r) => dm && r.actor === directBot && !liveAnswering.some((a) => a.k === 'live' && a.r.bot === r.actor));
  const hasDirectStatus = !!directBot && liveAnswering.some((a) => (a.k === 'live' ? a.r.bot : a.bot) === directBot);
  const showDirectWait =
    !!directBot &&
    !hasDirectStatus &&
    (own.some((m) => m.pending === 'sending') || (sendingBot?.id === id && sendingBot.bot === directBot));
  const answering: Answering[] = showDirectWait
    ? [
        ...liveAnswering,
        {
          k: 'live',
          key: `sending:${directBot}`,
          r: { run: `sending:${directBot}`, bot: directBot, parts: [], typing: null, doing: 'wait', ended: false },
          text: '',
        },
      ]
    : liveAnswering;
  const shown = withoutReported(own, extra, variant === 'tico');
  const rows = withExtra(own, shown, !!timeline.hasNextPage);
  const extraIds = new Set(shown?.map((m) => m.id));

  // Flat pages can hold replies from several threads, each with its own read mark.
  const [opened, setOpened] = useState<{ id: string; pages: typeof timeline.data; marks: Map<string, number> } | null>(null);
  if (timeline.data && (opened?.id !== id || opened.pages !== timeline.data)) {
    const marks = new Map(opened?.id === id ? opened.marks : undefined);
    for (const page of timeline.data.pages)
      for (const [thread, seq] of Object.entries(page.read_marks ?? {}))
        if (!marks.has(thread)) marks.set(thread, seq);
    setOpened({ id, pages: timeline.data, marks });
  }
  const marks = opened?.id === id ? opened.marks : null;

  /* ---- a reply being written: in a task's comments, in place under the comment it answers (`inline`); elsewhere the
     message it answers sits above the box until it is sent or dropped. Tico's own chat takes no reply (POST
     /api/v2/assistant/messages has no in_reply_to). */
  const [replying, setReplying] = useState<{ id: string; m: ChatMessage; inline: boolean } | null>(null);
  const shownReply = !hide && replying?.id === id ? replying : null;
  const replyTo = shownReply && !shownReply.inline ? shownReply.m : null;
  const inline = shownReply?.inline ? shownReply.m : null;

  // R2: each ask under the loaded message that asks it, else a row of its own; R3 and R4 by time, inside the window
  const loaded = new Set(own.filter((m) => !m.hidden && !m.deleted).map((m) => m.id));
  const attached = new Map<string, StreamAsk>();
  const alone: StreamAsk[] = [];
  for (const a of asks ?? []) {
    if (a.message && loaded.has(a.message)) attached.set(a.message, a);
    else alone.push(a);
  }
  const placed = [
    ...(lines?.length || alone.length ? placedOf(lines ?? [], alone, windowOf(own, timeline.dataUpdatedAt)) : []),
    ...feedIn(feed, own, !!timeline.hasNextPage),
  ].sort((a, b) => a.at - b.at);
  const today = useToday();
  const listed = itemsOf(today, rows, answering, myId, id, marks, comments, inline, { placed, attached, log: variant === 'task' });
  // the folded runs of finished tasks the person opened, by their rows' keys: a run stays open as a new finish joins it
  // and the oldest leaves the lists (its first row, and so its own key, changes); and Tico's quiet days, by their own
  const [openRows, setOpenRows] = useState<ReadonlySet<string>>(() => new Set());
  // Tico's own chat: its routine lines as quiet rows, and a past day of only those folded (quiet.ts); a link opens its day
  const reported = !foldDone && variant === 'tico' ? reportsQuiet(listed, myId) : null;
  // a day the linked row opened stays open only until it is shut by hand
  const [shutDays, setShutDays] = useState<ReadonlySet<string>>(() => new Set());
  const items: Item[] = foldDone
    ? foldDoneRuns(listed, today)
    : reported
      ? foldQuietDays(reported, (key) => openRows.has(key), focus && !shutDays.has(quietDayOf(reported, focus, today) ?? '') ? focus : null, today)
      : listed;
  // a jump to a row in a folded day opens the day: whether it had to (the row is drawn a frame later)
  const openDayOf = useEffectEvent((row: string) => {
    const day = reported && quietDayOf(reported, row, today);
    if (!day || openRows.has(day)) return false;
    setOpenRows((was) => new Set(was).add(day));
    return true;
  });
  const toggleDay = (key: string, open: boolean) => {
    setOpenRows((was) => {
      const next = new Set(was);
      if (open) next.delete(key);
      else next.add(key);
      return next;
    });
    setShutDays((was) => {
      if (open === was.has(key)) return was;
      const next = new Set(was);
      if (open) next.add(key);
      else next.delete(key);
      return next;
    });
    if (open) return;
    // as a run opens (below): the chat stops following its end, and the day comes into view
    scroller.current?.unpin();
    requestAnimationFrame(() => scroller.current?.reveal(key));
  };
  const runOpen = (run: DoneRun<Item>) => run.rows.some((r) => openRows.has(r.key));
  const toggleRun = (run: DoneRun<Item>) => {
    const open = runOpen(run);
    setOpenRows((was) => {
      const next = new Set(was);
      for (const r of run.rows) {
        if (open) next.delete(r.key);
        else next.add(r.key);
      }
      return next;
    });
    if (open) return;
    // opening grows the row in place: the chat stops following its end (which would carry the line up out of view),
    // then, once the opened rows are laid out, brings the run into view: all of it when it fits, else its line at the top
    scroller.current?.unpin();
    requestAnimationFrame(() => scroller.current?.reveal(run.key));
  };
  // the row each ask's answers are drawn in (what "Your turn" measures and a link lands on): their own row, under its
  // message or by itself; an ask with nothing to answer from, its message's
  const askItem = (a: StreamAsk) => (a.message && attached.get(a.message) === a && !a.node ? a.message : `ask:${a.key}`);
  const mate = useActorIdentity(actor);
  const naming = useNaming();
  // never a stand-in word for someone: their name, else what they are; nothing while that is still being read
  const name = variant === 'tico' ? 'Tico' : (title ?? mate?.name ?? (actor && naming ? '' : actor?.startsWith('bot:') ? 'Agent' : 'Person'));
  const here = useHerePage();
  const at = from === undefined ? here : from;
  // the Agent bar's box keeps its draft by its agent, not by the thread it shows (which may change under it)
  const draftId = toDm ? `dm:${toDm}` : undefined;
  // each view of a task's thread keeps its own draft: words for one agent never wait in another's box, or the comments'
  const boxId = draftId ?? (!view ? id : 'session' in view ? `${id}:session:${view.session}` : `${id}:comments`);

  /* ---- whom a task's Comments box writes to (`aim`): one the person picked (↩), else the default as it stood when
     they began typing, else the default now; × leaves the draft a plain comment until it is sent. Request changes opens a box
     of its own over the comment's, which keeps its words and files. Kept with the draft (readAims), so a reload or
     another view and back sends where it was aimed. */
  const aiming = aim !== undefined;
  const aimBox = `${myId ?? ''}:${boxId}`;
  const [aims, setAims] = useState<{ box: string; s: AimState; changed?: boolean }>(() => ({ box: aimBox, s: aiming ? readAims(myId, boxId) : NO_AIM }));
  let held = aims.s;
  if (aims.box !== aimBox) {
    held = aiming ? readAims(myId, boxId) : NO_AIM;
    setAims({ box: aimBox, s: held });
  }
  // each change from the state as it is by then: a send and the box clearing after it, in one go, keep both
  const keepAims = (change: (s: AimState) => AimState) =>
    setAims((was) => ({ box: aimBox, s: change(was.box === aimBox ? was.s : held), changed: true }));
  useEffect(() => {
    if (aiming && aims.changed && myId && aims.box === aimBox) writeAims(myId, boxId, aims.s);
  }, [aims, aiming, myId, aimBox, boxId]);
  // the card's own send for Request changes, while its card is drawn (it holds the card through the send)
  const cardSends = useRef(new Map<string, (text: string) => Promise<boolean>>());
  const commentAim = !aiming ? null : (held.picked ?? (held.plain ? null : held.typed !== undefined ? held.typed : (aim ?? null)));
  const changes = aiming ? held.changes : null;
  const changesBox = changes?.changes ? `${boxId}:changes:${changes.changes.requirement}:${changes.changes.pin}` : null;
  const chipFor = (a: Aim | null, known: string | undefined, onDrop: () => void) => {
    if (!a) return null;
    const name = nameOf(a, known);
    // an @ token reads by name; what is sent keeps the handle the server reads (`at`)
    const text = a.words === undefined ? (known || !a.at ? `@${name}` : a.at) : name ? `↩ ${name}: ${a.words}` : `↩ ${a.words}`;
    return { text, at: a.words === undefined, onDrop };
  };
  const nameOf = (a: Aim | null, known: string | undefined) =>
    !a?.who ? '' : a.who === myId ? 'You' : (a.replyTo?.sender_name ?? known ?? unnamedWords(a.who, 'Someone'));
  const commentAt = useActorIdentity(commentAim?.who || undefined);
  const changesAt = useActorIdentity(changes?.who || undefined);
  // ×: the draft is a plain comment until it is sent, whatever it was aimed at (never back to the default)
  const commentChip = chipFor(commentAim, commentAt?.name, () => keepAims((h) => ({ ...h, picked: null, plain: true })));
  const changesChip = chipFor(changes, changesAt?.name, () => keepAims((h) => ({ ...h, changes: null })));
  const onText = (text: string) => {
    const typing = !!text.trim();
    if (typing === (held.typed !== undefined)) return;
    keepAims(({ typed: _t, ...h }) => (typing ? { ...h, typed: aim ?? null } : h));
  };
  const aimSent = () => keepAims((h) => ({ ...NO_AIM, changes: h.changes }));
  // a starter puts its words in the box; opening the chat never sends anything, so it never starts a run. Only in the
  // box it was pressed for: another chat shown here (another agent's page) never takes them.
  const [filling, setFill] = useState<{ text: string; blank?: boolean; box: string } | null>(null);
  const fill = filling?.box === boxId ? filling : null;
  // only the thread's own messages count: lines drawn among them (a finished task's ✓) leave the starters
  const empty = !!starters?.length && !!data && !own.some((m) => !m.hidden) && !answering.length;

  /* VirtualList follows the end while the person is at it (a new row, a reply growing) and keeps their place
     otherwise, and when older pages load above. */
  const scroller = useRef<VirtualListHandle>(null);
  // What the person sends takes them to the end, wherever they had scrolled.
  const jump = useRef(false);
  useLayoutEffect(() => {
    if (!jump.current) return;
    jump.current = false;
    scroller.current?.scrollToEnd();
  });

  const byId = new Map(rows.map((m) => [m.id, m]));

  const footRef = useRef<HTMLElement>(null);
  // An agent's session takes no Reply: a reply reaches its author as a comment does, so it lives in the comments.
  const canReply = canPost && variant !== 'tico' && (!view || comments);
  // A task's chat shows the open sub-threads under its thread too (an older task's): a reply to one of their messages
  // goes in that thread, by its own route, and only where the person may post there.
  const subOf = (m: ChatMessage) => (task && m.thread_id && m.thread_id !== id ? m.thread_id : null);
  const subs = [...new Set(own.flatMap((m) => (subOf(m) && !m.hidden ? [subOf(m)!] : [])))];
  const postable = useQueries({ queries: subs.map((t) => ({ ...postableQuery(t), enabled: canReply })) });
  const mayReply = (m: ChatMessage) => {
    const sub = subOf(m);
    return !sub || postable[subs.indexOf(sub)]?.data === true;
  };
  // the box shown (Request changes' over the comment's) takes the focus once it is drawn
  const focusing = useRef(false);
  useLayoutEffect(() => {
    if (!focusing.current) return;
    focusing.current = false;
    footRef.current?.querySelector<HTMLTextAreaElement>(':scope > .composer-drop:not([hidden]) .composer-text')?.focus();
  });
  const aimAt = (a: Aim, send?: (text: string) => Promise<boolean>) => {
    focusing.current = true;
    if (!a.changes) return keepAims((h) => ({ ...h, picked: a, changes: null }));
    if (send) cardSends.current.set(a.key, send);
    keepAims((h) => ({ ...h, changes: a }));
  };
  const startReply = (m: ChatMessage) => {
    // a task's Comments: the box's chip, a Reply to the message
    if (aiming) return aimAt({ key: `reply:${m.id}`, who: m.sender_id ?? '', words: aimWords(m.body), replyTo: m });
    setReplying({ id, m, inline: comments });
    if (!comments) footRef.current?.querySelector('textarea')?.focus();
  };
  // Request changes' note: its card's send while the card is drawn, else the page's (a draft restored)
  const sendNote = (text: string): Promise<boolean> => {
    const c = changes;
    const go = c && (cardSends.current.get(c.key) ?? (c.changes && sendChanges ? (note: string) => sendChanges(c.changes!, note) : null));
    if (!c || !go) return Promise.resolve(false);
    return go(text).then((ok) => {
      if (ok) {
        cardSends.current.delete(c.key);
        keepAims((h) => ({ ...h, changes: null }));
      }
      return ok;
    });
  };
  /* ---- going to a row (a jump, a deep link, a quote, "Your turn"): one at a time. Each new one, and a link's target
     changing or going, stops the one before: its paging back and its frame. */
  const nav = useRef(0);
  const frameId = useRef(0);
  const go = () => {
    cancelAnimationFrame(frameId.current);
    return ++nav.current;
  };
  useEffect(
    () => () => {
      cancelAnimationFrame(frameId.current);
      nav.current += 1;
    },
    [],
  );

  // A quote goes to the message it names when that is loaded.
  const toQuoted = (message: string) => {
    go();
    if (!scroller.current?.scrollToKey(message)) toast({ text: 'That message is not loaded', kind: 'failed' });
  };

  /* ---- the row a jump or a deep link lands on is lit for a moment */
  const [lit, setLit] = useState<string | null>(null);
  useEffect(() => {
    if (!lit) return;
    const t = setTimeout(() => setLit(null), LIT_MS);
    return () => clearTimeout(t);
  }, [lit]);

  /* ---- a jump from the Outline: page back until the message is loaded, then bring it to the middle */
  const { fetchNextPage } = timeline;
  // Listened for once the first page is in (the list is drawn then, even for an empty page with older ones behind
  // it): a jump that waited for this chat pages back from there.
  const drawn = laid && !!data;
  const pagesDrawn = useRef(0);
  const pageCount = data?.pages.length ?? 0;
  useLayoutEffect(() => {
    pagesDrawn.current = pageCount;
  }, [pageCount]);
  const undrawn = useEffectEvent(() => pagesDrawn.current < (queryClient.getQueryData<typeof timeline.data>(timelineQuery(id, view).queryKey)?.pages.length ?? 0));
  useEffect(() => {
    if (!drawn) return;
    let live = true;
    const off = onJump(id, (message) => {
      const g = go();
      const active = () => live && g === nav.current;
      void (async () => {
        // the row, brought into view; one inside a folded day of Tico's chat opens its day first
        const reach = async () => {
          if (openDayOf(message)) await frame();
          return active() && !!scroller.current?.scrollToKey(message);
        };
        // the message's place in time, once it was asked for; the next page's cursor is the place it ends at
        let place: number | null = null;
        let older: unknown = null;
        for (let n = 0; ; n++) {
          if (!active()) return;
          if (await reach()) return setLit(message);
          if (!active()) return;
          if (n === JUMP_PAGES) {
            place = await placeOf(message);
            if (!active()) return;
            if (place === null) break;
          }
          if (place !== null && older !== null && Number(older) <= place) break;
          const r = await fetchNextPage();
          // a page that failed is said by the read's own line; the jump does not ask for it again and again
          if (!active() || faultHides(r) || r.isFetchNextPageError) return;
          older = r.data?.pages.at(-1)?.next_cursor ?? null;
          // a busy computer draws the page some frames after its read: until then its rows are not there to go to
          do await frame();
          while (active() && undrawn());
          if (!active()) return;
          if (!r.hasNextPage && !(await reach())) break;
        }
        if (!active()) return;
        if (await reach()) setLit(message);
        else if (active()) toast({ text: 'That message is not in this chat', kind: 'failed' });
      })();
    });
    return () => {
      live = false;
      go();
      off();
    };
  }, [id, fetchNextPage, drawn]);

  /* ---- a page of rows the reader may not see (all hidden) draws nothing, so the list never reaches its top to ask for
     more: the next older page is read at once, until one draws something, none is left, or a read fails (said). */
  const pages = data?.pages;
  const blank = !!pages?.length && !(pages.at(-1)?.messages ?? []).some(displayable);
  const { hasNextPage, isFetchingNextPage, isFetchNextPageError } = timeline;
  useEffect(() => {
    if (blank && hasNextPage && !isFetchingNextPage && !isFetchNextPageError) void fetchNextPage();
  }, [blank, pages?.length, hasNextPage, isFetchingNextPage, isFetchNextPageError, fetchNextPage]);
  useEffect(() => {
    if (isFetchNextPageError && !hide) toast({ text: "Older messages didn't load", kind: 'failed' });
  }, [isFetchNextPageError, hide]);

  // A failed read of older messages is tried again as the person scrolls at the start, never by itself.
  const retryOlder = () => {
    const top = items[0]?.key;
    if (isFetchNextPageError && hasNextPage && !isFetchingNextPage && top && scroller.current?.inView(top)) void fetchNextPage();
  };

  /* ---- where the person is: scrolled up past UP_PX, the asks over the box fade; up more than a window, Jump to latest
     shows, counting what came in since. Set only when that changes, so scrolling draws nothing. */
  const [place, setPlace] = useState({ id, up: false, far: false, seen: '' });
  const where = place.id === id ? place : { id, up: false, far: false, seen: '' };
  const followPlace = () => {
    const s = scroller.current;
    if (!s) return;
    const off = s.fromEnd();
    const up = off > UP_PX ? true : off <= READ_PX ? false : where.up;
    const farThreshold = focus ? Math.min(s.height(), FOCUS_JUMP_PX) : s.height();
    const far = off > farThreshold;
    if (up === where.up && far === where.far) return;
    const newest = items.findLast((it) => it.k === 'msg')?.key ?? '';
    setPlace({ id, up, far, seen: far ? (where.far ? where.seen : newest) : '' });
  };
  const fresh = where.far ? newSince(items, where.seen, myId) : 0;
  const toLatest = () => {
    go();
    scroller.current?.scrollToEnd(motionLevel() !== 'off');
  };

  /* ---- read up to the last message shown, while it is in view; a view of a task's thread, or its Comments, never does
     (its page does) */
  const readAtEnd = () => {
    if (hide || view || pageReads || (scroller.current?.fromEnd() ?? 0) > READ_PX || document.visibilityState !== 'visible') return;
    const newest = new Map<string, number>();
    for (const m of rows) {
      if (m.hidden || typeof m.seq !== 'number') continue;
      const thread = m.thread_id || id;
      if (m.seq > (newest.get(thread) ?? marks?.get(thread) ?? 0)) newest.set(thread, m.seq);
    }
    for (const [thread, seq] of newest) markRead(thread, seq);
  };
  const readOnMessage = useEffectEvent(readAtEnd);
  useEffect(() => readOnMessage(), [id, data]);

  /* ---- a deep link: the ask it names (its message's row, or its own), or a message, once it can be drawn. An ask's row
     waits for the ask; a message not loaded is paged back to, as a jump is. */
  const named = focus ? (asks ?? []).find((a) => a.key === focus) : undefined;
  const focusKey = !focus ? null : named ? askItem(named) : focus;
  const goingTo = useRef<string | null>(null);
  const landed = useRef(false);
  const land = useEffectEvent(() => {
    if (goingTo.current !== focusKey) {
      goingTo.current = focusKey;
      landed.current = false;
      go();
    }
    if (!drawn || !focusKey || landed.current) return;
    if (!items.some((it) => it.key === focusKey)) {
      if (named || focusKey.startsWith('ask:')) return;
      landed.current = true;
      jumpTo(id, focusKey);
      return;
    }
    landed.current = true;
    const g = go();
    frameId.current = requestAnimationFrame(() => {
      if (g === nav.current && scroller.current?.scrollToKey(focusKey)) {
        setLit(focusKey);
        followPlace();
      }
    });
  });
  useEffect(() => land(), [drawn, focusKey, items.length]);

  /* ---- the Dot, for Tico's own chat only */
  useDot(!hide && variant === 'tico' ? id : null, own, answering);

  const send = (text: string, files: File[], retry?: ChatMessage, answering?: ChatMessage) => {
    if (!myId) return;
    haptic('light');
    // the box's chip: a comment to whom it names
    const target = !retry && !answering ? commentAim : null;
    if (aiming && !retry && !answering) aimSent();
    // a reply written in place stays where it is: the list does not jump to its end
    jump.current = !answering;
    const to = answering ?? (target ? (target.replyTo ?? null) : replyTo);
    const answers = retry ? retry.in_reply_to : to?.id;
    const quote = retry ? retry.reply_to : to && quoteFrom(to);
    const under = (retry ? subOf(retry) : to && subOf(to)) ?? undefined;
    const replied = replyTo;
    if (!retry) setReplying(null);
    // The Agent bar's send that fails (any refusal or fault) keeps no row: its words go back into the box, its draft
    // kept by the agent (`draftId`), so they stay through the bar reading its DM again; the reason shows; and the
    // quote stays unless the DM changed under it (what it answered is in the other one). Send again sends it.
    // Newer words are never written over: with something typed since, the box keeps it and the toast holds the unsent
    // words until it is closed, so nothing is lost.
    let failed = false;
    const onFailed = (e: unknown) => {
      failed = true;
      const why = refusalFor(e, 'Not sent').name;
      const empty = !myId || !draftId || !readDraft(myId, draftId).trim();
      if (empty) {
        if (myId && draftId) writeDraft(myId, draftId, text);
        setFill({ text, box: boxId }); // the box it was sent from, which holds its draft
        toast({ text: 'Not sent', ...(why && { name: why }), kind: 'failed' });
      } else toast({ text: why ? `Not sent (${why})` : 'Not sent', name: text, kind: 'failed', timeout: 0 });
      if (replied && !isDmChanged(e)) setReplying({ id, m: replied, inline: false });
      onMoved?.('');
    };
    if (directBot) setSendingBot({ id, bot: directBot });
    void sendMessage({
      id,
      variant,
      text: target?.at && !names(text, target.at) ? `${target.at} ${text}` : text,
      files,
      // a retry is the same message: it says the page it was first written on
      from: retry ? (retry.refs?.from_page ?? null) : at,
      me: myId,
      box: boxId,
      ...(toDm && { toDm, onMoved, onFailed }),
      ...(task && { task }),
      ...(under && { under }),
      ...(view && { view }),
      ...(retry && { retry: retry.id }),
      ...(answers && { replyTo: answers, quote }),
    }).then((sent) => {
      // the org rules held it: said, as everywhere a message is held
      if (toDm && !sent && !failed) toast({ text: 'Held for a check' });
      if (!directBot) return;
      if (!sent) {
        setSendingBot((cur) => (cur?.id === id ? null : cur));
        return;
      }
      const targetThread = sent.conversation_id ?? sent.thread_id ?? under ?? id;
      void queryClient
        .refetchQueries({ queryKey: waitsKey(rootOf(targetThread)), exact: true })
        .finally(() => setSendingBot((cur) => (cur?.id === id ? null : cur)));
    });
  };

  // the row a jump or a deep link landed on, lit for a moment (an ask's answers light their message too)
  const litClass = (it: Item) => (lit && (it.key === lit || (it.k === 'msg' && it.ask && `ask:${it.ask.key}` === lit)) ? 'is-lit' : undefined);

  const revealRuleCheck = (el: HTMLElement) => {
    scroller.current?.unpin();
    requestAnimationFrame(() => {
      scroller.current?.reveal(el);
      followPlace();
    });
  };

  const list = (
    <ChatPlace value={variant === 'tico' ? undefined : (chat ?? `thread:${id}`)}>
      <RevealRuleCheck.Provider value={revealRuleCheck}>
        <VirtualList
          key={id}
          ref={scroller}
          items={items}
          getKey={(it) => it.key}
          itemClassName={litClass}
          estimateSize={ROW_PX}
          measure
          anchor="end"
          role="log"
          label={`Chat with ${name}`}
          className={comments ? 'chat-body is-comments' : 'chat-body'}
          onScroll={() => {
            readAtEnd();
            followPlace();
            retryOlder();
          }}
          onResize={focus ? followPlace : undefined}
        onReachStart={() => {
          // told again on every draw at the start: a read that failed waits for a scroll (retryOlder), and a blank page's
          // next one is read by the effect above, which a second ask would cancel and start again
          if (!blank && !isFetchNextPageError && timeline.hasNextPage && !timeline.isFetchingNextPage) void timeline.fetchNextPage();
        }}
        renderItem={(it) => {
          if (it.k === 'day')
            return (
              <div className={it.isNew ? 'day is-new' : 'day'}>
                <span>{it.label}</span>
              </div>
            );
          if (it.k === 'did') return <DidLine text={it.text} fault={it.fault} done={it.done} />;
          if (it.k === 'report') {
            // the first of a run says who and when, as a message's own line does
            const who = whoOf(it.m, variant, myId);
            const lead = it.lead ? (
              <div className="report-who">
                <Face who={who} size={16} decorative />
                <b>{who.name}</b>
                {it.m.created_at && <time dateTime={it.m.created_at}>{clock(it.m.created_at)}</time>}
              </div>
            ) : undefined;
            return <ReportLine id={it.m.id} text={it.text} detail={it.detail} who={lead} />;
          }
          if (it.k === 'quiet-day') return <QuietDayLine day={it.label} n={it.n} open={it.open} onToggle={() => toggleDay(it.key, it.open)} />;
          if (it.k === 'group') return <GroupLine group={it.group} />;
          if (it.k === 'done-run')
            return (
              <DoneRunLine n={it.n} days={it.label} open={runOpen(it)} onToggle={() => toggleRun(it)}>
                {it.body.map((r) =>
                  r.k === 'did' ? (
                    <DidLine key={r.key} text={r.text} fault={r.fault} done={r.done} />
                  ) : r.k === 'day' ? (
                    <div key={r.key} className="day">
                      <span>{r.label}</span>
                    </div>
                  ) : null,
                )}
              </DoneRunLine>
            );
          if (it.k === 'blocker') return <BlockerLine blocker={it.blocker} />;
          if (it.k === 'live') return <LiveRow r={it.r} variant={variant} text={it.text} queued={it.queued} stoppable={dm && it.r.bot === directBot} />;
          if (it.k === 'stuck') return <ReplyLine key={`${it.key}:${it.code ?? ''}:${it.detail}`} bot={it.bot} name={it.name} variant={variant} why="stuck" detail={it.detail} fix={it.fix} code={it.code} until={it.until} />;
          if (it.k === 'deferred') return <ReplyLine key={it.key} bot={it.bot} name={it.name} variant={variant} why="deferred" detail={it.detail} until={it.until} />;
          if (it.k === 'quiet') return <ReplyLine bot={it.bot} variant={variant} why={it.why} thread={id} wake={it.wake} retry={it.retry} />;
          if (it.k === 'line') return <StreamLineRow line={it.line} />;
          if (it.k === 'ask') {
            const a = it.a;
            // its answers, right under the message that asks it, level with its words
            if (it.of) return <div className="ask-under">{a.node}</div>;
            if (a.bare) return <div className="chat-ask">{a.node}</div>;
            // an ask no loaded message backs: a row of its own by whoever asked, as their message would be
            const m: ChatMessage = { id: it.key, sender_id: a.who ?? '', created_at: a.at ?? undefined, body: a.text ?? '' };
            return <Message m={m} variant={variant} me={myId} turn ask={a.node} />;
          }
          if (it.k === 'reply')
            return myId ? (
              <ReplyBox thread={it.m.thread_id || id} m={it.m} me={myId} draft={`${id}:reply:${it.m.id}`} canSend={canSend} mentionFirst={mentionFirst}
                onSend={(text, files) => send(text, files, undefined, it.m)} onDrop={() => setReplying(null)} />
            ) : null;
          const message = (
            <Message
              m={it.m}
              turn={!!it.ask}
              variant={variant}
              me={myId}
              cont={it.cont}
              // Retry only where the box would send: a thread that went read-only keeps the failed words, without Retry
              onRetry={canPost ? (m) => send(m.body ?? '', m.files ?? [], m) : undefined}
              card={card}
              below={below}
              onReply={canReply && !extraIds.has(it.m.id) && (!comments || someones(it.m)) && mayReply(it.m) ? startReply : undefined}
              // Assistant threads never draw automatic reply quotes; a reply nested under its parent, an adjacent bot
              // reply, or an automatic bot turn reply (refs.turn_id) to an inline message (one not itself sent via
              // Reply) needs no quote either — explicit human replies still quote what they answer
              quote={(() => {
                if (variant === 'tico' || (it.under && it.m.in_reply_to === it.under)) return null;
                const replyTargetId = it.m.in_reply_to || it.m.reply_to?.id;
                if (it.m.sender_id?.startsWith('bot:') && replyTargetId) {
                  if (it.prev && replyTargetId === it.prev) return null;
                  if (it.m.refs?.turn_id) {
                    const target = byId.get(replyTargetId);
                    if (!target?.in_reply_to) return null;
                  }
                }
                return quoteOf(it.m, byId);
              })()}
              onQuote={toQuoted}
            />
          );
          return it.under ? <div className="msg-under">{message}</div> : message;
        }}
      />
      </RevealRuleCheck.Provider>
    </ChatPlace>
  );

  // Bones while the first page loads; a read that failed says why (the box stays, unless the chat is gone).
  const body = !laid && !hide ? (
    <MessageBones />
  ) : hide ? (
    <ChatFault read={timeline} />
  ) : welcome && !items.length && !timeline.hasNextPage && !answering.length ? (
    <div className="chat-body" role="log" aria-label={`Chat with ${name}`}>{welcome}</div>
  ) : (
    list
  );

  // Jump to latest floats over the messages, centred above the box; it rides the foot's top edge.
  const footer = (
    <footer className="chat-foot" data-dock data-up={where.up || undefined} data-posting={canPost || boxPending || undefined} ref={footRef}>
      <div className={!hide && where.far ? 'jump is-on' : 'jump'}>
        <IconButton icon="chevdown" label={!hide && fresh ? `Jump to latest, ${fresh} new` : 'Jump to latest'} onClick={toLatest} />
        {!hide && fresh > 0 && (
          <i className="jump-n" aria-hidden>
            {capCount(fresh)}
          </i>
        )}
      </div>
      {foot}
      {!hide && left.map((r) => <LeftRunningLine key={r.run_id} left={r} />)}
      {canReply && replyTo && myId && <Replying q={quoteFrom(replyTo)} me={myId} onDrop={() => setReplying(null)} />}
      {myId && canPost && laid && empty && (
        <div className="qchips">
          {starters!.map((words) => (
            <button key={words} type="button" className="qchip" onClick={() => setFill({ text: words.replace(/…$/, ' '), blank: true, box: boxId })}>
              {words}
            </button>
          ))}
        </div>
      )}
      {/* no files where the box writes to an agent's session (`attach`; sendMessage drops any); Tico's upload route takes
          files only with words (backend/models.py AssistantUpload) */}
      {!canPost && readOnly && (
        <p className="chat-ro" role="note">
          {readOnly}
        </p>
      )}
      {myId && canPost && <Composer key={boxId} id={boxId} me={myId} to={name} label={compose} fill={fill} canSend={canSend && !!data} mentions={mentions && !toDm && variant !== 'tico'} mentionFirst={mentionFirst} mentionOnly={mentionOnly} chip={hide || !laid ? undefined : commentChip} waits={aiming && !laid && !hide} onText={aiming ? onText : undefined} hidden={!hide && !!changesBox} onSend={(text, files) => send(text, files)} />}
      {/* Request changes' note: a box and a draft of its own per approval and version, over the comment's (kept, with its
          files, for after); words only */}
      {!hide && myId && canPost && changes && changesBox && <Composer key={changesBox} id={changesBox} me={myId} to={name} label={changes.label} canSend={canSend} attach={false} needsText mentions={false} chip={changesChip} onSend={(text) => sendNote(text)} />}
    </footer>
  );

  if (variant === 'page')
    return (
      <div className="tv-col chat-page">
        {head}
        {body}
        {footer}
      </div>
    );
  // a task's Comments: an approval's Request changes, drawn among the rows, aims the box at its note
  if (aiming)
    return (
      <AimContext value={canPost ? aimAt : null}>
        {body}
        {footer}
      </AimContext>
    );
  if (variant === 'side') {
    return (
      <>
        <SideHead actor={actor} name={name} session={session} status={status} visibility={visibility} tainted={tainted} />
        {body}
        {footer}
      </>
    );
  }
  return (
    <>
      {body}
      {footer}
    </>
  );
}
