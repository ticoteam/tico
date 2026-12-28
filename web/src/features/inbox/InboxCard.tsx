import { useInfiniteQuery, useQuery } from '@tanstack/react-query';
import { useState } from 'react';
import { ApiError } from '@/api/client';
import type { TaskRequirement } from '@/api/schema';
import { CompactRuleBreaks, Conversation, MessageBones, rowsOf, timelineQuery } from '@/conversation';
import { meQuery } from '@/data';
import { useActorIdentity } from '@/data/directory';
import { AnswerDone, askOf, AskSlot, Decision, decisionShownQuery, HeldBox, holdQuery, RequestCard, reviewHref, targetOf, taskDetailQuery } from '@/features/task/exports';
import { flowQuery } from '@/features/tasks/routing';
import { letterQuery, senderName, type Letter } from '@/features/threads/routing';
import { Ago } from '@/kit/Ago';
import { Avatar } from '@/kit/Avatar';
import { Button } from '@/kit/Button';
import { Icon } from '@/kit/Icon';
import { Link } from '@/kit/Link';
import { Pill } from '@/kit/Pill';
import { Segmented } from '@/kit/Segmented';
import { idWords, isTico, TICO_NAME } from '@/lib/actors';
import { Dot } from '@/tico/dot';
import { receivedLetters, splitQuotedMail } from './mailFormat';
import { isRewriteEligible, normalizeRewrite, splitAskLead, useRevealableRewrite, type SplitAsk } from './mobileRewrite';
import type { InboxItem } from './queries';
import { answeredHere, inlineOf, nativeHref, pin, type Triage } from './triage';

/** A teammate's view (`/team/<who>`, a modal over the page) from their actor id; none for a mail sender. */
const mateHref = (id: string | null | undefined) => {
  const m = id ? /^(agent|bot|person|human):(.+)$/.exec(id) : null;
  return m ? `/team/${encodeURIComponent(m[2]!)}` : null;
};

/** Who it is from: a teammate by their directory name, a chip that opens their view; a mail sender by their From line. */
function From({ item }: { item: InboxItem }) {
  const system = item.lane !== 'mail' && isTico(item.sender);
  const actor = useActorIdentity(item.lane === 'mail' || system ? null : item.sender);
  const name = item.lane === 'mail' ? senderName({ from_header: item.sender }) : system ? TICO_NAME : actor?.name ?? (item.sender ? idWords(item.sender) : '');
  if (!name) return null;
  const face = (
    <>
      <Avatar
        kind={system ? 'agent' : actor?.kind ?? 'person'}
        name={name}
        hue={actor?.hue}
        dot={system ? <Dot size={22} still /> : undefined}
        size={22}
        decorative
      />
      <b>{name}</b>
    </>
  );
  const href = item.lane === 'mail' || system ? null : mateHref(item.sender);
  return href ? (
    <Link className="ibx-from is-link" href={href} title={`Open ${name}`}>
      {face}
    </Link>
  ) : (
    <span className="ibx-from">{face}</span>
  );
}

const KINDS = { tasks: ['tasks', 'Task'], mail: ['mail', 'Email'], threads: ['threads', 'Thread'] } as const;

/** What it is, quietly: a chip of its kind (Task, Email, Thread), then where it stands (a task's stage, else its
    pipeline; a letter's mailbox). */
function Kind({ item }: { item: InboxItem }) {
  const knownWhere = item.lane === 'tasks' ? item.stage_name || item.pipeline_name : undefined;
  const t = useQuery({
    ...taskDetailQuery(item.task_id),
    enabled: item.lane === 'tasks' && !!item.task_id && !item.stage_name && !item.pipeline_name,
  }).data;
  const where = item.lane === 'tasks' ? knownWhere || t?.stage?.name || t?.pipeline?.name : item.lane === 'mail' ? item.mailbox : undefined;
  const [icon, kind] = KINDS[item.lane];
  return (
    <>
      <span className="ibx-kind" data-lane={item.lane}>
        <Icon name={icon} />
        {kind}
      </span>
      {where && <span className="ibx-where">{where}</span>}
    </>
  );
}

/** The sheet's quiet top line: the kind and where it stands, who (`from`: unless the block of what it asks names them),
    the date at its end. */
export function CardHead({ item, from = true }: { item: InboxItem; from?: boolean }) {
  return (
    <header className="ibx-head">
      <Kind item={item} />
      {from && <From item={item} />}
      {item.pinned && (
        <button type="button" className="ibx-unpin" aria-label="Unpin" title="Unpin from Inbox" onClick={() => void pin(item, false)}>
          <Pill>Pinned ×</Pill>
        </button>
      )}
      {item.created_at && <Ago at={item.created_at} />}
    </header>
  );
}

/** Immediate fixed-height skeleton for ask/hold blocks so they never flash 0px -> 120px on card switches. */
const Loading = () => (
  <div className="ibx-ask-bone" role="status" aria-label="Loading what it asks">
    <span className="ibx-bone-line" />
    <span className="ibx-bone-line is-short" />
  </div>
);

/** Whether an ask requires signing off on a versioned document/page or bound file review (where approval binds to
    `page_version` or a version-pinned `file:`/`page:` ref), rather than a plain OK ask that merely attaches an
    unversioned reference page in `shows`. */
export const isDocumentApproval = (r: TaskRequirement | null | undefined): boolean =>
  !!(
    r?.approval?.file_id ||
    r?.page?.file_id ||
    r?.earlier?.file_id ||
    (r?.shows ?? []).some((s) => /^(?:file|page):[^@]+@v?\d+$/.test(s))
  );

/** An ask on a task, an approval among them: the task's own decision, its preview, Approve and Request changes. A
    versioned document's approval is given where the document is read, the version approved being the one shown: its
    tab with the ask open. Plain asks that attach a reference page still decide in place with a link to view it. */
function AskHere({ task, requirement, line }: { task: string; requirement: string; line?: string }) {
  const t = useQuery(taskDetailQuery(task));
  if (t.isError) return line ? <p className="ibx-ask">{line}</p> : null;
  if (!t.data) return <Loading />;
  const r = askOf(t.data, requirement);
  const fullLine = (r?.line || line || '').trim() || undefined;
  if (r && isDocumentApproval(r)) {
    const canMove = t.data.status === 'open' && !!(t.data.can_close || t.data.mover);
    return (
      <>
        {fullLine && <p className="ibx-ask">{fullLine}</p>}
        <Link className={canMove ? 'btn ibx-review' : 'btn btn-fill ibx-review'} href={reviewHref(t.data, r)}>
          Review the document ↗
        </Link>
      </>
    );
  }
  return (
    <>
      <Decision t={t.data} requirement={requirement} preview />
      {r && targetOf(r) && (
        <Link className="btn btn-quiet ibx-review-ref" href={reviewHref(t.data, r)}>
          View document ↗
        </Link>
      )}
    </>
  );
}

/** A held write: who wrote it and for whom, what it says, the rule it broke, Keep blocked or Send anyway, decided on
    its review task or, with none, on its own. One that will not open says its line. */
function HoldHere({ id, line }: { id: string; line?: string }) {
  const h = useQuery(holdQuery(id));
  if (h.isError) return line ? <p className="ibx-ask">{line}</p> : null;
  if (!h.data) return <Loading />;
  return <HeldBox task={h.data.task_id} summary={h.data} />;
}

/** A request with no task (access, a key, a key proposal, a paused agent): its own card, as Needs you holds it. */
function RequestHere({ id }: { id: string }) {
  const it = useQuery({ ...flowQuery, select: (f) => f.requests?.find((r) => r.id === id) }).data;
  return it ? <RequestCard it={it} /> : null;
}

/** What the task is about, under what it asks: its request in the person's words, once (its comments are on the task,
    the ↗ beside the title away). */
export function TaskRequest({ task }: { task: string }) {
  const q = useQuery(taskDetailQuery(task));
  if (q.isPending) return <div className="ibx-req-bone" aria-hidden="true" />;
  const request = (q.data?.request?.text || q.data?.body || '').trim();
  return request ? <p className="ibx-request">{request}</p> : null;
}

/** The line a Tasks item says, unless it only says its title again. */
export const lineOf = (item: InboxItem) => (item.line && item.line !== item.title ? item.line : undefined);

/** Whether the block of what it asks names who asks (their face and name on its first line): an ask, or a line said on
    a task. A held write or a request names its own (their card's face). */
const asksWithFace = (item: InboxItem) => {
  const inline = inlineOf(item);
  return item.lane === 'tasks' && (!!lineOf(item) || !!inline) && inline !== 'hold' && inline !== 'request';
};

/** A Tasks item, answered on the card where it can be: the card leaves once its answer is taken (answeredHere). Anything
    else (a task's share among them) is answered on its task, the ↗ beside the title. What it asks is one block, the
    ask's accent at its left: who asks, then the ask; its buttons go in the sheet's row (`slot`). */
function TaskBody({ item, triage, slot }: { item: InboxItem; triage: Triage; slot?: HTMLElement | null }) {
  const inline = inlineOf(item);
  const line = lineOf(item);
  return (
    <>
      {(line || inline) && (
        <div className="ibx-askb">
          {asksWithFace(item) && <From item={item} />}
          {line && inline !== 'ask' && inline !== 'hold' && <p className="ibx-ask">{line}</p>}
          <AskSlot value={slot === undefined ? false : slot}>
            <AnswerDone value={(ok) => void answeredHere(triage, item, ok)}>
              {inline === 'ask' && <AskHere task={item.task_id!} requirement={item.requirement_id!} line={line} />}
              {inline === 'hold' && <HoldHere id={item.hold_id!} line={line} />}
              {inline === 'request' && <RequestHere id={item.needs_id!} />}
            </AnswerDone>
          </AskSlot>
        </div>
      )}
      {item.task_id && <TaskRequest task={item.task_id} />}
    </>
  );
}

const titleOf = (item: InboxItem) => (item.lane === 'mail' ? item.subject || item.title || '(no subject)' : item.title);

/** Whether the item's summary may head its card: a thread, or a free-text ask on a task. An ask counts as free text only
    once the reads its decision makes anyway show it binds nothing (no email, page or file, and no grant), so a
    structured action always keeps its own words. */
function useSummarizable(item: InboxItem): boolean {
  const ask = inlineOf(item) === 'ask' && !!normalizeRewrite(item.rewrite);
  const t = useQuery({ ...taskDetailQuery(item.task_id), enabled: ask }).data;
  const r = ask && t ? askOf(t, item.requirement_id!) : null;
  const bound = !!r && (!!r.shows?.length || isDocumentApproval(r));
  const shown = useQuery({
    ...decisionShownQuery(item.task_id ?? '', item.requirement_id ?? '', t?.version ?? 0),
    enabled: !!r && !bound,
  }).data;
  const freeText = item.lane === 'threads' || (ask && shown?.stage === true);
  return freeText && isRewriteEligible(item, { isBoundStructured: bound });
}

/** The item's summary as its card says it: a short heading and what is left of it. Words the card already says are left
    out; none until there is a summary to show. */
function useSummary(item: InboxItem): [{ heading: string; context: string } | null, (() => void) | undefined] {
  const [rewrite, reveal] = useRevealableRewrite(item, useSummarizable(item));
  if (!rewrite) return [null, reveal];
  const title = titleOf(item);
  const line = item.lane === 'tasks' ? lineOf(item) : undefined;
  const { lead, rest }: SplitAsk = rewrite.ask === line ? { lead: title } : splitAskLead(rewrite.ask);
  return [{ heading: lead, context: [rest, rewrite.context].filter((x) => x && x !== line && x !== title).join(' ') }, undefined];
}

/** The title (`heading`, its summary, in its place when there is one), and on a Tasks item the ↗ that opens where it
    waits (its task). */
function Title({ item, heading }: { item: InboxItem; heading?: string }) {
  const href = item.lane === 'tasks' ? nativeHref(item) : undefined;
  const label = item.task_id ? 'Open task' : 'Open';
  return (
    <div className="ibx-title-row">
      <h2 className="ibx-title">{heading ?? titleOf(item)}</h2>
      {href && (
        <Link className="ibx-open" href={href} aria-label={label} title={label}>
          <Icon name="arrow" />
        </Link>
      )}
    </div>
  );
}

/** A Threads item: the thread itself, read in place; the box under the card writes in it. The Inbox marks it read only
    when the person says so (Mark Read, sent late), so the chat never marks it read by being drawn (`pageReads`). An @'d
    card opens on its @ (`focus_message_id`), lit, not at the chat's bottom. */
export function ThreadBody({ item }: { item: InboxItem }) {
  if (!item.thread_id) return null;
  return (
    <div className="ibx-body ibx-chat">
      <CompactRuleBreaks.Provider value>
        <Conversation id={item.thread_id} variant="side" title={item.title} pageReads canPost={false} focus={item.focus_message_id ?? null} />
      </CompactRuleBreaks.Provider>
    </div>
  );
}

function LetterView({
  letter,
  defaultOpen,
}: {
  letter: Letter;
  defaultOpen: boolean;
}) {
  const [toggled, setToggled] = useState(false);
  const [showQuote, setShowQuote] = useState(false);
  const open = toggled ? !defaultOpen : defaultOpen;
  const raw = letter.body ?? letter.snippet ?? '';
  const { main, quoted } = splitQuotedMail(raw);
  const snippet = (letter.snippet || main || '').replace(/\s+/g, ' ').trim();
  const who = senderName(letter) || 'Unknown sender';
  const dateIso = letter.epoch ? new Date(letter.epoch * 1000).toISOString() : undefined;

  if (!open) {
    return (
      <article className="ibx-letter is-collapsed">
        <button type="button" className="ibx-letter-head" aria-expanded={false} onClick={() => setToggled((v) => !v)}>
          <span className="ibx-letter-from">{who}</span>
          <span className="ibx-letter-snip">{snippet}</span>
          {dateIso && <Ago at={dateIso} />}
        </button>
      </article>
    );
  }

  return (
    <article className="ibx-letter">
      <div className="ibx-letter-top">
        {!defaultOpen ? (
          <button type="button" className="ibx-letter-head is-open" aria-expanded onClick={() => setToggled((v) => !v)}>
            <span className="ibx-letter-from">{who}</span>
            {dateIso && <Ago at={dateIso} />}
          </button>
        ) : (
          <>
            <span className="ibx-letter-from">{who}</span>
            {dateIso && <Ago at={dateIso} />}
          </>
        )}
      </div>
      <div className="ibx-letter-body">{main || raw}</div>
      {quoted && (
        <div className="ibx-quote-wrap">
          <button
            type="button"
            className="ibx-quote-toggle"
            aria-expanded={showQuote}
            onClick={() => setShowQuote((v) => !v)}
          >
            {showQuote ? 'Hide quoted' : '…'}
          </button>
          {showQuote && <div className="ibx-letter-quoted">{quoted}</div>}
        </div>
      )}
      {letter.attachments && letter.attachments.length > 0 && (
        <div className="ibx-letter-atts" aria-label="Attachments">
          {letter.attachments.map((att, i) => (
            <span key={`${att.name}:${i}`} className="ibx-att-chip">
              <Icon name="file" />
              <span>{att.name}</span>
            </span>
          ))}
        </div>
      )}
    </article>
  );
}

/** A Mail item: its letters read live from Gmail (the Inbox list carries headers alone); older messages in a thread
    collapse to 1-line headers, quoted history folds behind `…`, and unsent drafts live in ReplyBar. */
export function MailBody({ item }: { item: InboxItem }) {
  const box = item.mailbox ?? '';
  const id = item.mail_thread_id ?? '';
  const { data, isPending, isError, error, refetch } = useQuery({ ...letterQuery(box, id), enabled: !!box && !!id });
  const notConnected = error instanceof ApiError && (error.status === 403 || error.code === 'not_connected');
  const letters = receivedLetters(data);
  return (
    <div className="ibx-body">
      {isPending ? (
        <MessageBones label="Loading mail" className="ibx-bones" />
      ) : isError ? (
        <div className="ibx-unreachable" role="status">
          {notConnected ? (
            <>
              <span>Mail isn’t connected. Connect Google in Email settings to read this email.</span>
              <Link className="btn btn-quiet" href="/library/tools?tool=mailbox">
                Email settings
              </Link>
            </>
          ) : (
            <>
              <span>Gmail didn't answer. The mail is still in your inbox.</span>
              <Button variant="quiet" onClick={() => void refetch()}>
                Try again
              </Button>
            </>
          )}
        </div>
      ) : letters.length === 0 && (data?.length ?? 0) > 0 ? (
        <p className="ibx-status" role="status">
          Draft ready in the reply box below.
        </p>
      ) : (
        letters.map((l, idx) => (
          <LetterView key={l.msg_id} letter={l} defaultOpen={idx === letters.length - 1} />
        ))
      )}
    </div>
  );
}

const SOURCE_LABEL = { mail: 'Email', threads: 'Thread', tasks: 'Task' } as const;

/** Inline switch between the original item (Email/Thread/Task) and its linked internal Team side chat. */
export function SideSegment({
  item,
  segment,
  onSegmentChange,
}: {
  item: InboxItem;
  segment: 'source' | 'team';
  onSegmentChange?: (next: 'source' | 'team') => void;
}) {
  const side = item.side;
  const handedBy = useActorIdentity(side?.handed_back_by ?? null);
  if (!side) return null;
  const teamLabel = segment !== 'team' && side.unread > 0 ? `Team · ${side.unread}` : 'Team';
  return (
    <div className="ibx-seg-row">
      <Segmented<'source' | 'team'>
        label="Conversation view"
        value={segment}
        options={[
          { value: 'source', label: SOURCE_LABEL[item.lane] },
          { value: 'team', label: teamLabel },
        ]}
        onValueChange={(v) => onSegmentChange?.(v)}
      />
      {side.handed_back_by && <Pill>Returned by {handedBy?.name ?? side.handed_back_by}</Pill>}
      {side.passed && !side.handed_back_by && <Pill>With others</Pill>}
    </div>
  );
}

/** Linked internal Team side chat folded onto an Inbox card; marks itself read when opened and never posts externally.
    When attached to a Mail card, offers a one-tap "Use reply" bridge copying the latest team reply into the email box. */
export function SideChatBody({ threadId, onUseInEmail }: { threadId: string; onUseInEmail?: (text: string) => void }) {
  const me = useQuery(meQuery).data?.id;
  const tl = useInfiniteQuery({ ...timelineQuery(threadId), enabled: !!onUseInEmail });
  const msgs = rowsOf(tl.data);
  const latestFromTeam = me
    ? [...msgs].reverse().find((m) => !m.deleted && !m.pending && (m.body ?? '').trim() && m.sender_id !== me)
    : undefined;
  const candidate = latestFromTeam?.body?.trim() ?? '';

  return (
    <div className="ibx-body ibx-chat ibx-side-chat" data-testid="inbox-side-chat">
      <CompactRuleBreaks.Provider value>
        <Conversation id={threadId} variant="side" title="Team chat" canPost={false} />
      </CompactRuleBreaks.Provider>
      {onUseInEmail && candidate && (
        <div className="ibx-use-mail" role="region" aria-label="Copy reply into email">
          <span className="ibx-use-mail-label">Copy latest team message to email reply</span>
          <Button variant="quiet" onClick={() => onUseInEmail(candidate)}>
            Use reply
          </Button>
        </div>
      )}
    </div>
  );
}

/** The sheet's top and what it is about: its kind, where it stands and when, its title, optional Email|Team switch,
    then the ask (one block, its buttons in the sheet's one row, `slot`, once it is drawn) and the context under it. */
export function InboxCard({
  item,
  triage,
  slot,
  segment = 'source',
  onSegmentChange,
  onUseInEmail,
}: {
  item: InboxItem;
  triage: Triage;
  slot?: HTMLElement | null;
  segment?: 'source' | 'team';
  onSegmentChange?: (next: 'source' | 'team') => void;
  onUseInEmail?: (text: string) => void;
}) {
  const showSide = segment === 'team' && !!item.side?.thread_id;
  const [summary, revealSummary] = useSummary(item);
  const showSummary = item.lane === 'threads' && !showSide ? revealSummary : undefined;
  return (
    <article className="ibx-card" data-lane={item.lane} aria-label={item.title} data-target={`inbox-item:${item.item_ref}`}>
      <CardHead item={item} from={!asksWithFace(item)} />
      <Title item={item} heading={summary?.heading} />
      {summary?.context && <p className="ibx-sum">{summary.context}</p>}
      {summary && summary.heading !== titleOf(item) && <p className="ibx-title-was">{titleOf(item)}</p>}
      {showSummary && (
        <Button variant="quiet" onClick={showSummary}>
          Show summary
        </Button>
      )}
      {item.passed_from && (
        <div className="ibx-passed-banner" role="note">
          <Pill>Passed by {item.passed_from.owner_name}</Pill>
          {item.passed_from.waiting && <span className="ibx-passed-wait">Waiting for you to send back</span>}
        </div>
      )}
      {item.side && <SideSegment item={item} segment={segment} onSegmentChange={onSegmentChange} />}
      {showSide ? (
        <SideChatBody
          threadId={item.side!.thread_id}
          onUseInEmail={item.lane === 'mail' ? onUseInEmail : undefined}
        />
      ) : item.lane === 'tasks' ? (
        <TaskBody item={item} triage={triage} slot={slot} />
      ) : item.lane === 'threads' ? (
        <ThreadBody item={item} />
      ) : (
        <MailBody item={item} />
      )}
    </article>
  );
}
