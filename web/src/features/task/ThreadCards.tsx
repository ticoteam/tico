import { useQueries, useQuery, useQueryClient } from '@tanstack/react-query';
import { useEffect } from 'react';
import type { ChatMessage } from '@/conversation';
import { useActorIdentity, useIdentities } from '@/data/directory';
import { Icon } from '@/kit/Icon';
import { besideThread } from '@/lib';
import { flowQuery, type FlowItem } from '@/features/tasks/routing';
import { AskCard } from './AskCard';
import { askOf, personOf, sendTitle, tabAddress, tabsOf, targetOf, thingsOf } from './model';
import { taskDetailQuery, taskFilesQuery, type TaskData } from './queries';
import { useTabs } from './tabs';
import { matterOf } from './Waiting';
import { isSendTask, sendTasksOf, sendToGo } from './waits';

/* An approval an agent asked for that waits on the person, as a card in the agent's thread at the time it was asked
   (plan/threads-team.html: an approval waiting, as a link in a thread). An OK the agent asked for (an email, a finance
   item, a file) or a page its task's stage needs approved (a page OK, asked by no one: the task's owner holds it). The
   card only points: Approve stays where the thing itself is on screen, the case's Email tab, the Send task's page, the
   task's page that opens on what waits. Answered, sent or canceled, it drops off. */

/** Chips a card shows before it counts the rest. */
const CHIPS = 3;

interface Approval {
  /** The OK task. */
  task: string;
  /** The email it shows: its send's id. */
  send: string | null;
  /** The requirement it answers (Needs you names it). */
  requirement: string;
  /** The thread the card sits in, as the shell's `?chat=`: what it opens comes beside that thread (plan/layers.html). */
  chat?: string;
  /** What it is about in Needs you's own words ('Add the finance rule …'), when the OK task's title is generic. */
  about?: string;
  /** The server's line under a person's comment that asked a bot for this OK (backend/comment_cards.py ok_note): drawn
      only while the OK waits on the reader, an email's from what the OK shows. */
  comment?: boolean;
}

/** The ask a server's line under a comment names (refs.comment_ok), as the card of that ask. */
const commentOkOf = (m: ChatMessage): Approval | null => {
  const ok = m.refs?.comment_ok as { task?: unknown; requirement?: unknown } | undefined;
  return typeof ok?.task === 'string' && typeof ok.requirement === 'string' ? { task: ok.task, requirement: ok.requirement, send: null, comment: true } : null;
};

const approvalOf = (m: ChatMessage): Approval | null => (m.kind === 'approval' ? ((m.refs?.approval as Approval | undefined) ?? null) : commentOkOf(m));
const emailIn = (shows: readonly string[]) => shows.find((x) => x.startsWith('email:'))?.slice(6) || null;

/** Whether the task's read has the requirement a card stands for at all (answered or not): one it lacks is read again. */
const hasAsk = (sub: TaskData, requirement: string) => !!sub.to_leave?.some((r) => r.requirement_id === requirement);

/** Which approvals a thread shows: those `agent` asked for (the person's DM with it, or its Home; its id or slug), or
    those hung on `task` (a case's chat: its "Send:" OKs). */
export type ApprovalScope = { agent: string | undefined } | { task: TaskData | undefined };

/** Each open approval in scope that waits on the viewer, as a row for the conversation's `extra`, once what it shows is
    read (so a card never draws half, and an email already sent or canceled never flashes). `chat`: the thread the
    cards sit in (a `?chat=` address), so what one opens comes beside it; left out, it opens as a page of its own.
    `pending`: a card may still be on its way. */
export function useApprovals(scope: ApprovalScope, chat?: string): { cards: ChatMessage[]; pending: boolean } {
  // An agent by its slug (`bot:<slug>`, a chat address) is the same agent as by its id, which an ask names.
  const named = 'agent' in scope ? scope.agent : undefined;
  const agent = useActorIdentity(named)?.id ?? named;
  const task = 'task' in scope ? scope.task : undefined;
  // A case's chat: its "Send:" OKs, and the email OKs on the case itself, as Needs you lists them now (the stream keeps
  // it current), never as the case's cached read last had them.
  const hung = task ? new Set([...sendTasksOf(task), task.id]) : null;
  const on = !!agent?.startsWith('bot:') || !!task;
  const flow = useQuery({ ...flowQuery, enabled: on });
  const { data } = flow;
  // An ask names its agent by id or by slug (`bot:finance-owner`): both read as the agent's id here.
  const byId = useIdentities()?.byId;
  const whose = (it: FlowItem) => {
    // no asker named (a page its stage needs approved): the task's owner holds it, as Needs you groups it (views.needs_actor)
    const by = it.ask?.by ?? (it.ask?.kind === 'page' ? it.owner_id : null);
    return by?.startsWith('bot:') ? (byId?.[by]?.id ?? by) : null;
  };
  // Each card stands for its own approval entry (`approvals`: one per approval, one per email's OK), so another ask on
  // the task (an older question) hides none. A case's chat shows whoever asked (a person too); an agent's thread, what
  // that agent asked.
  const mine = (it: FlowItem) =>
    hung
      ? it.ask?.kind === 'ok' && hung.has(it.id) && (it.id !== task?.id || !!emailIn(it.ask?.shows ?? []))
      : (it.ask?.kind === 'ok' || it.ask?.kind === 'page') && !!agent && whose(it) === agent;
  const asks = on ? (data?.approvals ?? []).filter(mine) : [];
  const subs = useQueries({ queries: asks.map((it) => ({ ...taskDetailQuery(it.id), retry: false })) });
  // The files any other OK shows (its chips, ThingCard), read before the card draws.
  const files = useQueries({
    queries: asks.map((it, i) => {
      const sub = subs[i]?.data;
      return { ...taskFilesQuery(it.id), enabled: !!sub && !emailIn(it.ask.shows) && thingsOf(askOf(sub, it.ask.requirement)).size > 0, retry: false };
    }),
  });
  // An approval entry its task's cached read does not have yet (a new OK): that read is refreshed, once.
  const client = useQueryClient();
  const stale = asks
    .filter((it, i) => {
      const sub = subs[i]?.data;
      return !!sub && !hasAsk(sub, it.ask.requirement);
    })
    .map((it) => `${it.id}:${it.ask.requirement}`)
    .join(',');
  useEffect(() => {
    for (const id of new Set(stale.split(',').filter(Boolean).map((k) => k.split(':')[0]!)))
      void client.invalidateQueries({ queryKey: taskDetailQuery(id).queryKey, exact: true });
  }, [stale, client]);
  const pending = [flow, ...subs, ...files].some((read) => read.isPending && read.fetchStatus !== 'idle');
  const cards = asks.flatMap((it, i) => {
    const sub = subs[i]?.data;
    const send = emailIn(it.ask?.shows ?? []);
    // An email's card stands for that email's own open OK on the task, never another ask there.
    // Any other card, the task's own decision that is not an email's (an email's OK beside it has its own card).
    const requirement = it.ask.requirement;
    // Only an open ask it can still answer is drawn.
    if (!sub || !askOf(sub, requirement)) return [];
    // An email's: still to go out, as its OK task's row says (sendToGo); its preview is read only on its Email tab.
    if (send) {
      if (!sendToGo(sub, send)) return [];
    } else if (files[i]?.isPending && files[i]?.fetchStatus !== 'idle') return [];
    // The words stand for the card where words are read (a row with none is not drawn).
    const row: ChatMessage = {
      id: `approval:${it.id}:${requirement}`,
      sender_id: whose(it) ?? it.ask?.by ?? undefined,
      created_at: it.since,
      kind: 'approval',
      body: `Approve: ${it.title}`,
      refs: { approval: { task: it.id, send, chat, requirement, about: it.about?.trim() || it.entries?.[0]?.about?.trim() || undefined } },
    };
    return [row];
  });
  return { cards, pending };
}

/** What a conversation draws for an approval's row (its `card`); nothing for any other message. */
export function approvalCard(m: ChatMessage) {
  const a = approvalOf(m);
  if (!a) return null;
  // The line under a comment is read by everyone in the thread; its card, under it, only by whom the OK waits on.
  if (a.comment)
    return (
      <>
        <div className="bubble">{m.body}</div>
        <ApprovalCard {...a} />
      </>
    );
  return <ApprovalCard {...a} />;
}

function ApprovalCard({ task, send, chat, requirement, about, comment }: Approval) {
  const sub = useQuery(taskDetailQuery(task)).data;
  if (!sub) return null;
  if (comment) {
    // Only while it waits on the one who reads it: another reader, or an OK given since, gets the line alone.
    const ask = askOf(sub, requirement);
    if (!ask) return null;
    send = emailIn(ask.shows ?? []);
  }
  return send ? <EmailCard sub={sub} send={send} chat={chat} /> : <ThingCard sub={sub} chat={chat} requirement={requirement} about={about} />;
}

/** Any other OK (a page, a file, a finance item): what it is about (else the task's title), and the files it shows as
    chips. It opens the task's page, which opens on what waits on the person. */
function ThingCard({ sub, chat, requirement, about }: { sub: TaskData; chat?: string; requirement: string; about?: string }) {
  // Its own requirement, never an email's OK or another ask beside it on the task (each has its own card).
  const decision = askOf(sub, requirement);
  const shown = thingsOf(decision);
  const files = useQuery({ ...taskFilesQuery(sub.id), enabled: shown.size > 0, retry: false });
  // Named once its files are read, never opening a guess first (useApprovals waits the same way).
  if (files.isPending && files.fetchStatus !== 'idle') return null;
  const chips = (files.data ?? []).filter((f) => shown.has(f.id)).map((f) => ({ key: f.id, name: f.title || f.name, type: typeOf(f.name, undefined) }));
  // It opens on the tab of what it is about (`targetOf`, never a review page it also shows), named as the task's page
  // names its tabs (tabsOf), a file of another task included.
  const target = targetOf(decision);
  const tabs = target ? tabsOf(sub, files.data ?? (files.isError ? [] : undefined), decision) : [];
  const tab = tabs.find((x) => (x.doc?.file_id ?? x.file?.id ?? x.other) === target?.id);
  // Always the task's own tab, where Approve is (the page marks and pins the same file: tabsOf).
  // The address names its ask (`?ask=`): the page opens on its tab at the version it pinned, with its Approve.
  return <Card to={`${tabAddress(sub, tab?.slug)}?ask=${encodeURIComponent(requirement)}`} chat={chat} what={about || sub.title} files={chips} />;
}

/** An email's OK: the case it answers (else the subject) and who it goes to, from the OK task itself (its title and its
    parent or the case that waits on it, `matterOf`): the email's preview is read only on its Email tab, since that
    read counts as showing it. It opens on the case's Email tab, or on the Send task's own page when the case has more
    than one email (the tab would be a guess). */
function EmailCard({ sub, send, chat }: { sub: TaskData; send: string; chat?: string }) {
  const matter = matterOf(sub);
  const read = useQuery({ ...taskDetailQuery(matter?.id), retry: false });
  const held = read.data?.id === matter?.id ? read.data : undefined;
  const one = !!matter && (!held || sendTasksOf(held).length <= 1);
  // The tab it opens, as the page it opens names it (useTabs), by this send: the case's own tab for an OK on the case
  // itself; for a "Send:" task, its tab on the matter, or on the task's own page when the matter has more than one.
  const direct = !isSendTask(sub.title);
  const target = direct || !one ? sub : held;
  // Read once, for the page it opens only.
  const resolver = useTabs(target);
  // Named once what it reads is in, never guessed first: until then its room is kept, with nothing in it to read or press.
  const waits = (matter && !read.isFetched) || (target && !resolver.settled);
  const slug = resolver.tabs.find((x) => x.email === send && (target === sub ? !x.wait : !!x.wait))?.slug;
  const to = target && slug ? tabAddress(target, slug) : one && matter ? matter.to : tabAddress(sub);
  const title = sendTitle(sub.title);
  const what = matter?.title ?? title?.subject ?? sub.title;
  const card = <Card to={to} chat={chat} what={title?.to ? `${what}, to ${personOf(title.to)}` : what} />;
  return waits ? (
    <div className="askcard-room" inert aria-hidden="true">
      {card}
    </div>
  ) : (
    card
  );
}

/** A file's kind as a chip names it: from its media type, else its name's ending ("PDF"). */
const typeOf = (name: string, mime: string | undefined) => (mime?.split('/')[1] ?? (name.includes('.') ? name.split('.').pop() : '') ?? '').toUpperCase();

interface Chip {
  key: string;
  name: string;
  type: string;
}

/** The card is headed by the thing itself, the Dot saying it waits on the person; "Approve" is for a screen reader. */
function Card({ to, chat, what, files = [] }: { to: string; chat?: string; what: string; files?: Chip[] }) {
  const more = files.length - CHIPS;
  const name = (
    <>
      <span className="sr-only">Approve: </span>
      {what}
    </>
  );
  return (
    <AskCard name={name} href={besideThread(to, chat)} target={`approval:${to}`} end={<Icon name="chevron" />}>
      {files.length > 0 && (
        <span className="askcard-files">
          {files.slice(0, more > 1 ? CHIPS : files.length).map((f) => (
            <span key={f.key} className="file">
              <Icon name="file" />
              <span>{f.name}</span>
              {f.type && <em>{f.type}</em>}
            </span>
          ))}
          {more > 1 && <span className="file is-more">+{more}</span>}
        </span>
      )}
    </AskCard>
  );
}
