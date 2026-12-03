import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useNavigate, useRouter } from '@tanstack/react-router';
import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react';
import { run, useAction } from '@/actions';
import { ApiError } from '@/api/client';
import type { TaskRequirement } from '@/api/schema';
import { agentWords, Conversation, MessageBones, SessionLine, type AimChanges, type ChatMessage, type ConversationProps, type Session } from '@/conversation';
import { meQuery, readJustNow, taskMoved, useActor } from '@/data';
import { FlowMark } from '@/kit/FlowMark';
import { Icon } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import { Link } from '@/kit/Link';
import { Pill } from '@/kit/Pill';
import { useCards } from '@/kit/Popover';
import { Viewer } from '@/kit/Viewer';
import { toast } from '@/kit/Toast';
import { useFollow } from '@/live/follow';
import { Document, faultHides, type PageState, ReadFault } from '@/pagekinds';
import { FilePreview } from '@/features/library/exports';
import { flowQuery, flowSnoozedAsksQuery } from '@/features/tasks/routing';
import { whoHref } from '@/features/team/routing';
import { changeWords, closeTask, FROM_LIST, FROM_NEEDS_YOU, NEEDS_YOU, nextInList, openedFromList, openOf, type TaskWords } from '@/lib';
import { answered as answeredNow, answering as answeringNow, onAnswered, onAnswering } from './answered';
import { Decision } from './Answer';
import { AddMenu, Details, type Adding } from './Details';
import { EmailSource, Email as EmailView } from './Email';
import { BlockedOn } from './Facts';
import { ArchiveMenu } from './Files';
import { FileTab, FileView, PageBones } from './FileView';
import { MoreMenu } from './Head';
import { askOf, changesAskedOf, decisionOf, DETAILS, emailOf, failedToast, FROM_DETAILS, requirementOf, tabAddress, tabsOf, targetOf, thingsOf } from './model';
import { Face } from './parts';
import { taskDetailQuery, taskRefQuery, type TaskData } from './queries';
import { useTaskWords } from './routing';
import { useTabs, type Tab } from './tabs';
import { TaskStatus } from './StatusLine';
import { approvalCard, useApprovalCards } from './ThreadCards';
import { QuestionCard } from './QuestionCard';
import { PageView, useVersions, VersionBar } from './Versions';
import { Brief, MatterBrief, MatterDates, MatterDatesOf } from './Waiting';
import { answersHere, questionsFor, waitsNow } from './waits';
import { viewOf } from './shell';
import { StageCrumb } from './StageSheet';
import { ChatNotRead, SessionRun, useTaskLive, useTaskReadMark, useThreadRead } from './sessions';
import { ChatDecision, notDrawn, useCommentRows } from './Comments';
import { PageAnswers } from './AskCard';
import './task.css';

/** How often an open task reads itself again, as a backstop for the stream. */
const STATUS_BACKSTOP_MS = 5 * 60_000;

export interface TaskPageProps {
  /** The address's task: its number, or its id. */
  task: string;
  /** The address's `tab`: Details, or a page, a file or an email of the task open in the preview (a computer: in place
      of Details, beside Comments; a phone: a sheet over Comments); none is Comments. */
  tab?: string;
  /** A file from Details, open in the page sheet. */
  file?: string;
  /** Under the task modal's own head (TaskHead): the page names itself but draws no crumb or ⋯ of its own. */
  bare?: boolean;
  /** A computer's preview over the whole window (⤢), held by the task modal, whose Esc takes it back first; without
      `onFull` the page holds it itself. */
  full?: boolean;
  onFull?: (full: boolean) => void;
}

/** The address's task, read once and kept current by the stream while it is open. `opens`: the task's page, which
    reads it afresh as it opens: what changed while it was closed (a ❓ cleared, say) reaches no copy off screen, and a
    later row merged into that copy would make it look fresh. The read that resolved this opening (loadTask's), landed a
    moment ago and started after the page last closed and after any stream event about the task, is that fresh read, so
    a click reads the task once. A read ahead (a hover's) shows at once while the page reads the task again behind it.
    The chat beside it shares that read. */
function useTask(param: string, opens = false) {
  const ref = useQuery(taskRefQuery(param));
  // On this screen only, the task reads itself again every few minutes: the stream sends its status line as it changes,
  // and this heals one it missed (a backstop, not the way it updates). A read that failed with nothing to show, or was
  // refused (a copy on screen or not), is not read again by it: its fault (ReadFault) reads it again when the stream is
  // back if that could help, else Try again does; a refusal would only be refused again every few minutes.
  const detail = useQuery({
    ...taskDetailQuery(ref.data),
    refetchInterval: (q) => (faultHides({ isError: q.state.status === 'error', error: q.state.error, data: q.state.data }) ? false : STATUS_BACKSTOP_MS),
    // the read that resolved this opening is the fresh read: the page does not read it a second time
    ...(opens && { refetchOnMount: () => (readJustNow(ref.data) ? true : ('always' as const)) }),
  });
  // a page closing (or moving to another task) ends that read's claim: the next open reads afresh
  const id = ref.data;
  useEffect(() => (opens && id ? () => taskMoved(id) : undefined), [opens, id]);
  useFollow(ref.data ? { task: ref.data } : null);
  const error = ref.error ?? detail.error;
  // a refusal hides the task read before too (faultHides): the page then says why; `fresh` once a read made as it
  // opened has come back, or none is on its way (a copy from before, or one whose read again failed, is not yet what
  // the task is)
  return {
    t: faultHides(detail) ? undefined : detail.data,
    error,
    reads: ref.isError ? [ref] : [detail],
    fresh: detail.isFetchedAfterMount ? detail.isSuccess : !detail.isFetching && !detail.isError,
  };
}

function stateOf(error: unknown): PageState {
  if (!error) return 'loading';
  if (error instanceof ApiError && error.status === 404) return 'empty';
  if (error instanceof ApiError && error.status === 403) return 'no-access';
  return 'fault';
}

/** One open task: a Document whose pages are the stage's pages and Details (page-types: "A task open"). Another task
    is another page, opened afresh (its read with it), never this one's reused: a route that keeps its component (the
    tab route, moving from one task to the next) would otherwise show a copy changed while it was away. */
export function TaskPage(props: TaskPageProps) {
  return <OneTask key={props.task} {...props} />;
}

function OneTask({ task, tab, file, bare, full, onFull }: TaskPageProps) {
  const { t, error, reads, fresh } = useTask(task, true);
  if (!t) {
    const path = `/task/${task}`;
    return (
      <Document
        className="tv"
        // no name until the task's own arrives: a placeholder would reach the tab title and what a message sends as its page
        title={error ? 'Task' : ''}
        path={path}
        body={null}
        state={stateOf(error)}
        empty={{ title: 'This task is gone' }}
        noAccess={{ text: "You don't have access" }}
        reads={error ? reads : undefined}
      />
    );
  }
  return <TaskView key={t.id} t={t} tab={tab} file={file} bare={bare} fresh={fresh} full={full} onFull={onFull} />;
}

/** On the person's own task the box is theirs to write on: never "Message <their own name>". */
const ownTask = (t: Pick<TaskData, 'owner_id'>, me: string | undefined): string | undefined => (me && t.owner_id === me ? 'Add a note' : undefined);

/** Back from an agent's session to the task's comments: the address without `session`, its other words kept. */
function useToComments() {
  const navigate = useNavigate();
  return () => void navigate({ to: '.', search: changeWords(({ session: _, ...rest }) => rest) as never, replace: true });
}

interface TaskConversationProps {
  t: TaskData;
  /** Its own thread (`useOwnThread`). */
  own: boolean;
  /** The agent whose session it shows; none: the comments. */
  session?: string;
  /** Over the comments' box. An agent's session has its run there instead, and `decision`. */
  foot?: ReactNode;
  /** The decision the task waits on and the ❓s for the person: over the box in a session too, so they stay in reach. */
  decision?: ReactNode;
  canPost?: boolean;
  extra?: ChatMessage[];
  card?: (m: ChatMessage) => ReactNode;
  /** Comments' rows besides its messages (useCommentRows): history lines, what waits on the person, a deep link, and
      whom its box writes to. */
  rows?: Pick<ConversationProps, 'lines' | 'asks' | 'focus' | 'aim' | 'answering' | 'sendChanges'>;
}

/** The task's chat: its comments, each a log entry that reaches only whom it names, with Reply in place on each; or one
    agent's session (`?session=`), the normal chat bar to that agent, its reply being written, its run while it waits.
    A task filed in its owner's main chat: that chat, as it is. */
function TaskConversation({ t, own, session, foot, decision, canPost, extra, card, rows }: TaskConversationProps) {
  const me = useQuery(meQuery).data?.id;
  const owner = useActor(t.owner_id);
  const agent = useActor(session);
  if (!t.conversation_id) return null;
  if (own && session)
    return (
      <Conversation
        key={session}
        id={t.conversation_id}
        variant="task"
        title={agent?.name ?? agentWords(session)}
        actor={session}
        view={{ session }}
        mentionFirst={onTask(t)}
        task={{ id: t.id, to: session }}
        canSend={t.can_direct}
        canPost={canPost}
        foot={
          <>
            <SessionRun t={t} agent={session} />
            {decision}
          </>
        }
        extra={extra}
        card={card}
      />
    );
  return (
    <Conversation
      id={t.conversation_id}
      variant="task"
      title={owner?.name}
      actor={t.owner_id ?? undefined}
      compose={own ? 'Comment' : ownTask(t, me)}
      mentionFirst={onTask(t)}
      task={{ id: t.id }}
      foot={foot}
      canPost={canPost}
      extra={extra}
      card={card}
      {...(own && { ...rows, pageReads: true })}
    />
  );
}

/** Whom a task's @ list names first: who asked, who it is for, who has it, then its roles' people. */
const onTask = (t: Pick<TaskData, 'requester_id' | 'assignee_id' | 'owner_id' | 'roles'>): string[] => [
  ...new Set([t.requester_id, t.assignee_id, t.owner_id, ...Object.values(t.roles ?? {}).flat()].filter((x): x is string => !!x)),
];

/** The requirement a page or file of the task is about: the ask the address names when it is about this thing, else
    the first open one about it that the person may answer or asked changes on. None for an email (its own OK is
    found by its send) or a thing nothing asks about. */
function requirementFor(t: TaskData, x: Tab, me: string | undefined, ask: string | undefined): string | null {
  const id = x.doc?.file_id ?? x.file?.id ?? x.other;
  if (!id || x.email) return null;
  const about = (r: TaskRequirement) => !emailOf(r) && (targetOf(r)?.id === id || thingsOf(r).has(id));
  const named = ask ? requirementOf(t, ask) : null;
  if (named && about(named)) return named.requirement_id;
  const open = (r: TaskRequirement) => r.may.includes('ok') || r.may.includes('no') || (!!me && r.answer?.value === 'no' && r.answer.by === me);
  return (t.to_leave ?? []).find((r) => !r.met && about(r) && open(r))?.requirement_id ?? null;
}

interface TaskViewProps extends Pick<TaskPageProps, 'tab' | 'file' | 'bare' | 'full' | 'onFull'> {
  t: TaskData;
  /** The task as read since it opened (useTask's `fresh`). */
  fresh: boolean;
}

function TaskView({ t, tab, file, bare = false, fresh, full, onFull }: TaskViewProps) {
  const navigate = useNavigate();
  const search = useTaskWords();
  // The ask a card opened it for (`?ask=`): its thing, at the version it pinned, and its Approve in the preview.
  // Its pin holds while its answer is being sent (that clears `may`) or was refused.
  const ask = search.ask;
  const named = ask ? requirementOf(t, ask) : null;
  const { tabs, videos, files, waiting } = useTabs(t, named ?? undefined);
  const { preview } = viewOf(tab);
  // Which thing a slug is needs the files and the emails filed apart read: nothing is opened or dropped before, and a
  // file list that failed keeps the slug, its sheet saying so with a way to read it again.
  const settled = files.isSuccess && waiting.settled;
  const current = preview ? tabs.find((x) => x.slug === preview && !x.chat && x.slug !== DETAILS) : undefined;
  const me = useQuery(meQuery).data?.id;
  // Closing: the history steps back, and this page changes no address in the meantime; nor once the address no longer
  // opens it (closed while its files were read, the layer still fading).
  const router = useRouter();
  const leaving = useRef(false);
  // whether the address still opens this task: not once it closed (its layer still fading) or another took its place
  const stillOpen = useCallback(() => {
    const open = openOf(router.latestLocation.search as Record<string, unknown>)?.task;
    return !leaving.current && (open === String(t.number) || open === t.id);
  }, [router, t.id, t.number]);
  // A slug that is not a thing of the task (now). An old link to a video's own tab (`…/beach-cut-mp4?v=2`) opens that
  // video over Comments at the version it named. A thing shown here that went (an email's OK answered, its preview
  // with it) gives way to what waits on the person now, never a blank sheet; any other slug (a page since removed, a
  // mistyped one) leaves the preview for Comments.
  const video = preview ? videos.get(preview) : undefined;
  const asks = tabs.find((x) => x.mark === 'ask')?.slug;
  const had = useRef<string | null>(null);
  useEffect(() => {
    if (current && preview) had.current = preview;
  }, [current, preview]);
  useEffect(() => {
    if (!preview || current || !settled || !stillOpen()) return;
    const next = had.current === preview && asks !== preview ? asks : undefined;
    const words = video
      ? ({ v, vs: _vs, tab: _t, ...rest }: TaskWords) => ({ ...rest, file: video.id, ...(v ? { fv: v } : {}) })
      : ({ tab: _t, ask: _a, v: _v, vs: _vs, part: _p, ...rest }: TaskWords) => (next ? { ...rest, tab: next } : rest);
    void navigate({ to: router.latestLocation.pathname, search: changeWords(words) as never, replace: true });
  }, [preview, current, settled, video, asks, navigate, router, stillOpen]);
  /* Answered: while another ask on this task waits on the person, its thing opens in the preview; while only a
     question to them does, the task stays as it is; once nothing does, a task opened from a list (Needs you, a board,
     a teammate's list, search hits, or a step on from one) goes on: the task below it there opens (in its place: one
     Back still closes it), and at the list's end it closes, back to the page under it. One opened from a standalone
     or related-task link stays open. An answer that lands once the task has closed or another is open does none of
     this. */
  const client = useQueryClient();
  const list = search.list ?? NEEDS_YOU;
  const close = useCallback(() => {
    leaving.current = true;
    closeTask(router);
  }, [router]);
  const [seek, setSeek] = useState(0);
  const sought = useRef(0);
  useEffect(
    () =>
      onAnswered((given) => {
        if (!given || !answersHere(t, given.task) || !stillOpen()) return;
        const waits = waitsNow(client, t.id, me);
        if (waits === 'ask') return setSeek((n) => n + 1);
        if (waits) return;
        // Needs you, as read when the person answered, has them do more here (paid shots to reconcile, say): it stays
        if (given?.task === t.id && given.more) return;
        if (!openedFromList(router)) return;
        const next = nextInList(t.id, list);
        if (!next) return close();
        leaving.current = true;
        // the next row is opened from the same list too: it goes on in turn
        const state = { [FROM_LIST]: true, ...(list === NEEDS_YOU && { [FROM_NEEDS_YOU]: true }) };
        void navigate({ to: '/task/$task', params: { task: next }, state: state as never });
      }),
    [t, me, client, close, navigate, list, stillOpen, router],
  );
  /* On a computer, a task opened with nothing named (no tab, ask, file or session) whose page or file waits on the
     person opens that thing in place of Details as it is first read (the read made as it opened, not a copy from
     before), so what to review is in sight beside Comments. Once per task shown, never later: an ask that arrives
     while Comments is read, or the next one after an answer (`seek` opens that), leaves the pane alone, and an answer
     started before it opened (in Comments, say) leaves the rest to that answer. Never an email: landing on Send
     unasked is not a review. Named by its ask too, as Review › opens it, so the thing and its version hold while its
     answer settles. In place, so one Back still leaves the task; Details or ✕ writes `tab=details`, so a reload or
     Back does not open it again. */
  const cards = useCards();
  const autoOpened = useRef<string | null>(null);
  useEffect(
    () =>
      onAnswering((task) => {
        if (answersHere(t, task)) autoOpened.current = t.id;
      }),
    [t],
  );
  useEffect(() => {
    if (!settled || !fresh || autoOpened.current === t.id) return;
    autoOpened.current = t.id;
    if (cards || tab || file || search.tab || search.ask || search.file || search.session || !stillOpen()) return;
    const first = tabs.find((x) => x.mark === 'ask' && !x.chat && x.slug !== DETAILS && !x.email && !x.wait);
    const rid = first && requirementFor(t, first, me, undefined);
    if (!first || !rid) return;
    void navigate({ to: router.latestLocation.pathname, search: changeWords((w) => ({ ...w, tab: first.slug, ask: rid })) as never, replace: true });
  }, [settled, fresh, t, cards, tab, file, search, tabs, me, navigate, router, stillOpen]);
  const [adding, setAdding] = useState<Adding | null>(null);

  const versions = useVersions(current?.doc, search.v, search.vs, current?.version);
  // The change stepped to, from Changes' two arrows; a new page, version or comparison starts before the first.
  const [step, setStep] = useState({ key: '', at: -1 });
  const key = `${preview ?? ''}:${versions?.shown ?? ''}:${versions?.on ? versions.before : ''}`;
  const at = step.key === key ? step.at : -1;
  const onAt = (n: number) => setStep({ key, at: n });
  const address = tabAddress(t, preview);
  const rename = async (title: string) => {
    const r = await run('task.rename', { task: t.id, title }, { via: 'click' });
    if (!r.ok) toast(failedToast(r));
  };

  const ownThread = useThreadRead(t).own;
  // one read mark per task: kept as the page opens, then the task is marked read; its sessions and runs kept current
  useTaskReadMark(t, ownThread);
  useTaskLive(t, ownThread);

  // The preview: a page, a file or an email of the task, its decision at the foot. On a phone it is a sheet over
  // Comments, which Esc, its Close or a pull down takes away, back to where the person was: Comments, or Details' own
  // card for a thing opened from it. On a computer it takes Details' place beside Comments, under a crumb back to
  // Details; its Details, its ✕ or Esc goes back to Details and names it (`tab=details`), so nothing opens it again by
  // itself. In place either way: one Back still closes the task.
  const [ownFull, setOwnFull] = useState(false);
  const isFull = onFull ? !!full : ownFull;
  const setFull = onFull ?? setOwnFull;
  const closePreview = useCallback(() => {
    setFull(false);
    const details = !cards || (router.latestLocation.state as unknown as Record<string, unknown> | undefined)?.[FROM_DETAILS] === true;
    void navigate({
      to: router.latestLocation.pathname,
      search: changeWords(({ tab: _t, ask: _a, v: _v, vs: _vs, part: _p, ...rest }) => (details ? { ...rest, tab: DETAILS } : rest)) as never,
      replace: true,
    });
  }, [setFull, navigate, router, cards]);
  const thing = !current ? (
    files.isError ? (
      <ReadFault what="This file" reads={[files]} />
    ) : (
      <PageBones />
    )
  ) : versions ? (
    <PageView task={t.id} vs={versions} at={at} />
  ) : current.other ? (
    <div className="frame fv">
      <FilePreview file={current.other} version={search.v ?? current.version} />
    </div>
  ) : current.file ? (
    <FileTab task={t.id} f={current.file} version={search.v ?? current.version} />
  ) : current.wait && current.email ? (
    <EmailView
      task={current.wait.id}
      send={current.email}
      part={search.part}
      at={address}
      lead={
        <div className="tv-lead">
          <Brief note={t.note} />
          <MatterDates matter={t.matter} />
        </div>
      }
    />
  ) : current.email ? (
    <EmailView task={t.id} send={current.email} part={search.part} at={address} lead={decisionOf(t, current.email) || changesAskedOf(t, me, current.email) ? <MatterBrief t={t} send={current.email} /> : <MatterDatesOf t={t} send={current.email} />} />
  ) : null;
  // The footer decides what the thing is about. Once shown for a requirement it stays through the answer's send and
  // settling (the answer clears `may` at once), so a refusal is said there and the answer's next step still runs.
  const rid = current ? requirementFor(t, current, me, ask) : null;
  const [kept, setKept] = useState<{ slug: string; rid: string } | null>(null);
  if (current && rid && (kept?.slug !== current.slug || kept.rid !== rid)) setKept({ slug: current.slug, rid });
  const footFor = rid ?? (current && kept?.slug === current.slug ? kept.rid : null);
  useEffect(() => {
    if (seek === sought.current || !stillOpen()) return;
    // Opened for one ask (`?ask=`): once it is answered, the next one still waiting opens, its thing (the same one
    // too): a page or a file for its own ask, at its own pinned version; an email by its slug. The thread beside it
    // stays in the address; the answered ask and the version the last page was opened at go.
    if (ask && named && askOf(t, ask)) return; // the answer to it is not read back yet
    const next = ask && named ? decisionOf(t) : null;
    if (next) {
      sought.current = seek;
      const send = emailOf(next);
      const target = targetOf(next);
      const slug = send
        ? tabs.find((x) => x.email === send && !x.wait)?.slug
        : tabsOf(t, files.data, next).find((x) => (x.doc?.file_id ?? x.file?.id ?? x.other) === target?.id)?.slug;
      const search = (s: Record<string, unknown>) => {
        const { ask: _a, v: _v, vs: _vs, ...kept } = s;
        return send ? kept : { ...kept, ask: next.requirement_id };
      };
      void navigate({ to: tabAddress(t, slug) as never, search: search as never, replace: true });
      return;
    }
    if (!asks) return;
    // the thing just answered still asks it: its answer is not read back yet
    if (asks === preview && footFor && askOf(t, footFor)) return;
    sought.current = seek;
    // in place: one Back still leaves the task, never steps through each ask answered
    if (asks !== preview) void navigate({ to: tabAddress(t, asks) as never, replace: true });
  }, [seek, asks, preview, t, navigate, ask, named, files.data, tabs, stillOpen, footFor]);
  // On a computer the crumb names a page or a file and its version, so its decision under it is one row of buttons. An
  // email's keeps its head: whom it goes to and when it sends are said there, not by the crumb's "Email".
  const foot = !current ? null : current.wait ? (
    <Decision t={current.wait} />
  ) : current.email ? (
    <Decision key={current.email} t={t} email={current.email} />
  ) : footFor ? (
    <Decision key={footFor} t={t} email={null} requirement={footFor} slim={!cards} />
  ) : null;
  const tools = current && (
    <>
      {current.email && <EmailSource t={current.wait ?? t} send={current.email} />}
      {versions && <VersionBar task={t.id} vs={versions} at={at} onAt={onAt} />}
    </>
  );
  const showing = !!preview && !video && (!!current || !settled);
  const target = current ? `task-tab:${current.slug}` : undefined;
  // ⤢ on a computer: the same preview over the whole window, never a second copy, so what is typed in its decision
  // (Request changes' note), the version it pinned and an answer on its way all stay through ⤢ and back
  const wide = showing && !cards && isFull;
  if (isFull && !showing && !onFull) setOwnFull(false);
  const box = useRef<HTMLElement | null>(null);
  // Esc pressed inside the page's own frame never reaches the task: the frame passes on what it left unhandled
  // (backend/visual-reporter.js, frameDoc), and from a frame of this preview it goes back as Esc outside it does
  useEffect(() => {
    if (!showing) return;
    const hear = (e: MessageEvent) => {
      if ((e.data as { ticoVisualKey?: unknown } | null)?.ticoVisualKey !== 'Escape') return;
      const frames = box.current?.querySelectorAll('iframe') ?? [];
      if (![...frames].some((f) => f.contentWindow === e.source)) return;
      if (wide) setFull(false);
      else closePreview();
    };
    window.addEventListener('message', hear);
    return () => window.removeEventListener('message', hear);
  }, [showing, wide, setFull, closePreview]);
  const sheet = showing && cards && (
    <Viewer open onClose={closePreview} title={current?.label ?? 'Preview'} actions={tools}>
      <div ref={(el) => void (box.current = el)} className="tv tv-layer tv-preview" data-target={target}>
        <div className="tv-view">{thing}</div>
        {foot && <footer className="tv-preview-foot">{foot}</footer>}
      </div>
    </Viewer>
  );
  // the version shown, where no version picker says it: a page's one version, the one an ask pinned, a file's current
  const shownVersion = versions
    ? versions.list.length < 2
      ? versions.shown
      : null
    : current
      ? (search.v ?? current.version ?? current.file?.current_version ?? current.file?.versions.at(-1)?.n ?? null)
      : null;
  const label = current?.label ?? 'Preview';
  const pane = showing && !cards && (
    <section
      ref={(el) => void (box.current = el)}
      className={wide ? 'tv-pane is-full' : 'tv-pane'}
      {...(wide ? { role: 'dialog', 'aria-modal': true, 'aria-label': label } : { 'aria-label': `${label} preview` })}
      data-target={target}
      onKeyDown={(e) => {
        // what is in it takes Esc first (a field, a menu); outside the task modal nothing else would take it back
        if (e.key !== 'Escape' || !wide || e.defaultPrevented || !e.currentTarget.contains(e.target as Node)) return;
        e.preventDefault();
        setFull(false);
      }}
    >
      <div className="tv-crumb">
        <button type="button" className="tv-crumb-back" onClick={closePreview}>
          Details
        </button>
        <Icon name="chevron" className="tv-crumb-sep" />
        <span className="tv-crumb-what">
          {current?.mark === 'ask' && <FlowMark size={8} />}
          <Icon name={current?.email ? 'mail' : current?.doc ? 'file' : 'attach'} />
          <span className="tv-crumb-name">{label}</span>
          {shownVersion ? <Pill>v{shownVersion}</Pill> : null}
        </span>
        <span className="grow" />
        {tools}
        {wide ? (
          <IconButton icon="shrink" label="Exit full screen" size="sm" quiet onClick={() => setFull(false)} />
        ) : (
          <IconButton icon="expand" label="Full screen" size="sm" quiet onClick={() => setFull(true)} />
        )}
        <IconButton icon="close" label="Close preview" size="sm" quiet onClick={closePreview} />
      </div>
      <div className="tv-view">{thing}</div>
      {foot && <footer className="tv-preview-foot">{foot}</footer>}
    </section>
  );

  // a file from Details opens one layer up; Esc or its Close takes it away, back to Details
  const fileName = file ? files.data?.find((x) => x.id === file) : undefined;
  const closeFile = () =>
    void navigate({ to: '.', search: changeWords(({ file: _f, full: _p, fv: _v, fvs: _vs, ...rest }) => rest) as never, replace: true });
  const layer = file && (
    <Viewer open onClose={closeFile} title={fileName?.title || fileName?.name || 'File'}>
      <div className="tv tv-layer">
        <FileView t={t} file={file} full={search.full} back="Details" onClose={closeFile} />
      </div>
    </Viewer>
  );
  const things = tabs.filter((x) => !x.chat && x.slug !== DETAILS);

  return (
    <>
      <Document
        className={pane ? 'tv is-preview' : 'tv is-details'}
        title={t.title}
        path={tabAddress(t)}
        sub={
          bare ? undefined : (
            <>
              <StageCrumb t={t} />
              <BlockedOn t={t} />
            </>
          )
        }
        onRename={bare ? undefined : (title) => void rename(title)}
        more={bare ? undefined : <MoreMenu t={t} />}
        onBack={close}
        framed
        body={
          pane || (
            <div className="tv-view">
              {/* Details' own bar: its name, then Add and the archived files */}
              <div className="tv-tools">
                <b className="tv-tools-name">Details</b>
                {bare && <BlockedOn t={t} />}
                <span className="grow" />
                <AddMenu onAdding={setAdding} />
                <ArchiveMenu t={t} />
              </div>
              <Details t={t} adding={adding} onAdding={setAdding} things={things} />
            </div>
          )
        }
      />
      {sheet}
      {layer}
    </>
  );
}

export interface TaskChatProps {
  /** The address's task: its number, or its id. */
  task: string;
}

/**
 * The task's chat, the task modal's middle column: its owner's face and name (or the agent whose session is open), then
 * the conversation with the answer card over its message box.
 */
export function TaskChat({ task }: TaskChatProps) {
  const { t } = useTask(task);
  // An agent's session open (`?session=`): its face and name head the chat, and ✕ goes back to the comments.
  const open = useTaskWords().session;
  const toComments = useToComments();
  const room = useThreadRead(t);
  const own = room.own;
  const session = own ? open : undefined;
  const who = session ?? t?.owner_id;
  const owner = useActor(who);
  const me = useQuery(meQuery).data?.id;
  const [asking, setAsking] = useState(false);
  // What waits on the person sits over the box, on a phone too: Review › for a thing to read, else the decision.
  const decision = t && <ChatDecision key={t.id} t={t} onAsking={setAsking} />;
  // An email's OK hung on this task waits on the person: a card in its chat, pointing to the email.
  const approvals = useApprovalCards({ task: t });
  // Its conversation is the task's own, or (a task filed in its owner's room) the owner's main chat: the head says only
  // the second, since the task's own title is already the line over it (TaskHead).
  if (!t) return <MessageBones />;
  const name = owner?.name ?? (who?.startsWith('bot:') ? agentWords(who) : 'Person');
  const place: Session | null = own === false ? 'main' : null;
  const sub = place && <SessionLine session={place} />;
  const asked = questionsFor(t, me);
  return (
    <>
      <header className="side-head">
        {/* The face and the name go to the owner's page; one link is read out, the face's is for the pointer. */}
        {owner ? (
          <>
            <Link className="head-face" href={whoHref(owner)} tabIndex={-1} aria-hidden>
              <Face id={who} size={22} decorative />
            </Link>
            <span className="head-who">
              <b>
                <Link className="head-name" href={whoHref(owner)}>
                  {name}
                </Link>
              </b>
              {sub}
            </span>
          </>
        ) : (
          <>
            <Face id={who} size={22} decorative />
            <span className="head-who">
              <b>{name}</b>
              {sub}
            </span>
          </>
        )}
        <span className="grow" />
        {session && <IconButton icon="close" label="Back to comments" size="sm" onClick={toComments} />}
      </header>
      {t.conversation_id && room.failed ? (
        <ChatNotRead read={room.room} />
      ) : t.conversation_id && own === undefined ? (
        <MessageBones />
      ) : t.conversation_id && own && !session ? (
        <TaskComments t={t} onAsking={setAsking} canPost={!asking} extra={approvals} />
      ) : t.conversation_id ? (
        <TaskConversation
          t={t}
          own={!!own}
          session={session}
          foot={
            <>
              {/* a pinned ❓ already says it needs them: the status line would say it again */}
              {!asked.length && <TaskStatus t={t} />}
              {decision}
              <Questions t={t} ids={asked} />
            </>
          }
          decision={
            <>
              {decision}
              <Questions t={t} ids={asked} />
            </>
          }
          canPost={!asking}
          extra={approvals}
          card={approvalCard}
        />
      ) : (
        <>
          <TaskStatus t={t} />
          {decision}
        </>
      )}
    </>
  );
}

/** The task's own thread as its Comments: one conversation of every agent's session and the comments, what waits on
    the person drawn where it was asked (R2), and its history as event lines and bundles (R3, R4). The status line stays
    over the box while nothing asks the person. An email OK its Review › row draws is not drawn again as an approval card. */
function TaskComments({ t, onAsking, canPost, extra }: { t: TaskData; onAsking: (asking: boolean) => void; canPost: boolean; extra?: ChatMessage[] }) {
  const { drawn, ...comments } = useCommentRows(t, t.conversation_id, onAsking);
  const changes = useAction('task.requestChanges');
  // an answer the box sends goes on as a card's does (useAnswering): only one the server took and did not hold
  const answering = { start: (ask: string) => answeringNow(t.id, ask), taken: () => answeredNow() };
  // Request changes' note restored with its draft (no card's send at hand): the request as it was pinned
  const sendChanges = async (c: AimChanges, note: string) => {
    answeringNow(t.id, c.requirement);
    const res = await changes.run({ task: t.id, requirement: c.requirement, note, ...(c.on && { key: c.on }) });
    if (!res.ok) {
      toast(failedToast(res));
      return false;
    }
    answeredNow();
    return true;
  };
  const rows = { ...comments, answering, sendChanges };
  // its asks are rows of a list that draws only what is in view: the page hears each answer, the row there or not
  return (
    <PageAnswers value>
      <TaskConversation t={t} own foot={!rows.asks.length && <TaskStatus t={t} />} canPost={canPost} extra={extra && notDrawn(extra, drawn)} card={approvalCard} rows={rows} />
    </PageAnswers>
  );
}

/** Each ❓ on the task waiting on the person, pinned over the message box (an agent's session, or a task filed in its
    owner's main chat; Comments draws each where it was asked): a Question card (the question, the answers
    the agent offers, a reply box) and who asked, as their Needs you has it (the agent the server holds for the ❓; a
    snoozed one's from the snoozed list), else the task's owner. Their reply clears it on the server, whose `question`
    change reads the task again (live/patch.ts), and the pin goes. Several scroll in a bounded stack, so the message box
    stays in reach. */
function Questions({ t, ids }: { t: TaskData; ids: string[] }) {
  // Needs you, which the chat's approval cards read already (ThreadCards useApprovalCards): one read for both. A ❓ the
  // person snoozed still waits on the task but leaves that list: only then its own short list is read.
  const asks = useQuery({ ...flowQuery, enabled: ids.length > 0 }).data?.asks;
  const snoozed = !!asks && ids.some((id) => !asks.some((a) => a.id === id));
  const later = useQuery({ ...flowSnoozedAsksQuery, enabled: snoozed }).data?.items;
  const by = (id: string) => asks?.find((a) => a.id === id)?.by ?? later?.find((it) => it.id === id)?.from_id ?? t.owner_id;
  const asked = (t.waits ?? []).filter((w) => !!w.requirement_id && ids.includes(w.requirement_id));
  if (!asked.length) return null;
  return (
    <div className="chat-pins">
      {asked.map((w) => (
        <QuestionCard key={w.requirement_id} id={w.requirement_id ?? ''} task={t.id} line={w.line} choices={w.choices} who={by(w.requirement_id ?? '')} />
      ))}
    </div>
  );
}
