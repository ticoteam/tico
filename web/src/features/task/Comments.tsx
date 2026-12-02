import { useInfiniteQuery, useQuery } from '@tanstack/react-query';
import { useEffect, useRef } from 'react';
import { useNavigate, useRouterState } from '@tanstack/react-router';
import type { TaskRequirement } from '@/api/schema';
import { aimWords, mentionText, rowsOf, timelineQuery, agentWords, windowOf, type Aim, type ChatMessage, type StreamAsk, type StreamLine } from '@/conversation';
import { meQuery } from '@/data';
import { useIdentities } from '@/data/directory';
import { messageOfHash } from '@/lib';
import { Button } from '@/kit/Button';
import { useCards } from '@/kit/Popover';
import { flowQuery, flowSnoozedAsksQuery } from '@/features/tasks/routing';
import { Asked, Decision } from './Answer';
import { AskCard } from './AskCard';
import { HeldDecision, isRuleReview } from './Held';
import { answerable, decisionName, decisionOf, DETAILS, emailOf, personOf, requirementOf, sendTitle, tabAddress, tabsOf, targetOf, thingsOf } from './model';
import { PENDING_ANSWER, type TaskData } from './queries';
import { heldReply, QuestionCard } from './QuestionCard';
import { useTaskWords } from './routing';
import { viewOf } from './shell';
import { askedAgain, askingMessage, inWindow, streamLines, type NameOf } from './rows';
import { StoppedDecision } from './Stopped';
import { useTabs, type Tab } from './tabs';
import { newestQuestionFor, questionLine, questionsFor } from './waits';

/* A task's Comments besides its messages (R2 to R4): what waits on the person drawn where it was asked, and the
   task's history as event lines and bundles. The Conversation places them by time inside the loaded messages. */

/** A Review › card's name: an email filed apart by whom it goes to, as its "Send:" task's title says (its preview is
    not read before it is opened); anything else by its name. */
function reviewName(x: Tab): string {
  const to = x.wait ? sendTitle(x.wait.title)?.to : undefined;
  return to ? `Email to ${personOf(to)}` : x.label;
}

/** A Review › card: what waits on the person to read first, opening it in the preview. While that thing is open beside
    it (a computer's preview, `reviewing`) it stays in place, flat and the same size, saying "Reviewing" in place of
    Review ›, so the open preview's own Approve is the one way to answer. Review › goes as it opens: its press hands
    focus to the top of the preview it opened (its way back to Details), never to the page's body. */
function ReviewCard({ name, slug, reviewing, onOpen }: { name: string; slug: string; reviewing: boolean; onOpen: () => void }) {
  const pressed = useRef(false);
  useEffect(() => {
    if (!reviewing || !pressed.current) return;
    pressed.current = false;
    const frame = requestAnimationFrame(() => document.querySelector<HTMLElement>('.tv-pane .tv-crumb-back')?.focus());
    return () => cancelAnimationFrame(frame);
  }, [reviewing]);
  const press = () => {
    pressed.current = true;
    onOpen();
  };
  return (
    <AskCard
      name={name}
      label="Waits on you"
      target={`task-review:${slug}`}
      current={reviewing}
      end={reviewing ? <span className="askcard-reviewing">Reviewing</span> : <Button onClick={press}>Review ›</Button>}
    />
  );
}

/** What a computer's preview beside Comments has open: the thing (the address's `tab`) and the ask it was opened for
    (`?ask=`), whose Review › row says it is being reviewed; nothing on a phone, where the preview covers the chat. */
interface Reviewing {
  slug?: string;
  ask?: string;
}

function useReviewing(): Reviewing {
  const { tab, ask } = useTaskWords();
  const cards = useCards();
  return cards ? {} : { slug: viewOf(tab).preview, ask };
}

/** In Comments, what waits on the person: a page, a file or an email is read before it is answered, so each shows
    as "Review ›", opening it in the preview sheet with Approve · Request changes at its foot; an ask with nothing to
    read (an OK on the stage, a rule's hold, a stopped agent) is answered here. Which thing an ask is about needs the
    files and the emails filed apart read: no card until then, never the wrong one. */
export function ChatDecision({ t, onAsking }: { t: TaskData; onAsking: (asking: boolean) => void }) {
  const { ask, session } = useTaskWords();
  const { tabs, settled } = useTabs(t, (ask && requirementOf(t, ask)) || undefined);
  const navigate = useNavigate();
  if (!settled) return null;
  // The ask the address names, else the first that is not an email's: one about a page or a file is answered only in
  // its preview, never here unseen.
  const named = ask ? requirementOf(t, ask) : null;
  const first = named ?? decisionOf(t, null);
  const previewed = !!first && (!!targetOf(first) || thingsOf(first).size > 0);
  // One Review › an ask: what it is about, not the review page it also shows; each email's OK its own.
  const target = first ? targetOf(first)?.id : undefined;
  const review = tabs.filter((x) => x.mark === 'ask' && !x.chat && x.slug !== DETAILS && (x.email || !target || (x.doc?.file_id ?? x.file?.id ?? x.other) === target));
  const open = (slug: string) => void navigate({ to: tabAddress(t, slug) as never, search: { ...(ask && { ask }), ...(session && { session }) } as never });
  return (
    <>
      {review.length > 0 && (
        <div className="tv-waits">
          {review.map((x) => (
            <ReviewCard key={x.slug} name={reviewName(x)} slug={x.slug} reviewing={false} onOpen={() => open(x.slug)} />
          ))}
        </div>
      )}
      {!previewed && <Decision t={t} onAsking={onAsking} email={null} requirement={named ? ask : undefined} />}
    </>
  );
}

/** The task's history (task.events) as Comments draws it: R3 lines and R4 bundles of what happened inside the loaded
    messages' time (`windowOf`), split by those messages; none while no message is loaded. */
function useLines(t: TaskData, rows: ChatMessage[], readAt: number, me: string | undefined): StreamLine[] {
  const names = useIdentities()?.byId;
  const name: NameOf = (actor) => {
    if (!actor) return 'Someone';
    if (actor === 'keeper' || actor === 'bot:keeper') return 'Tico';
    return names?.[actor]?.name ?? (actor.startsWith('bot:') ? agentWords(actor) : 'Someone');
  };
  const events = inWindow(t.events ?? [], windowOf(rows, readAt));
  const times = rows.filter((m) => !m.hidden && !m.pending).map((m) => Date.parse(m.created_at ?? '')).filter((n) => !Number.isNaN(n));
  return streamLines(t, events, times, name, me);
}

/** The thing a requirement is about, as the preview opens it: its email's tab, else the tab of what it is about (its
    target, else the first thing it shows), at the version it pinned. None until the files are read. */
export function reviewSlug(t: TaskData, r: TaskRequirement, tabs: Tab[], files: Parameters<typeof tabsOf>[1]): string | undefined {
  const send = emailOf(r);
  if (send) return tabs.find((x) => x.email === send && !x.wait)?.slug;
  const about = targetOf(r)?.id ?? [...thingsOf(r)][0];
  return tabsOf(t, files, r).find((x) => !x.chat && x.slug !== DETAILS && (x.doc?.file_id ?? x.file?.id ?? x.other) === about)?.slug;
}

/** Whether a requirement is about something to read first (a page, a file, an email): answered in its preview. */
export const previewed = (r: TaskRequirement) => !!emailOf(r) || !!targetOf(r) || thingsOf(r).size > 0;

/** What waits on the person here besides the ❓s, each a row of its own keyed by its requirement (R2): every OK they may
    give (one about a page, a file or an email as "Review ›" opening it with that ask, any other answered in place), an
    email filed apart, and changes they asked. An answer on its way keeps its row (its card holds the answer being
    sent) until the server settles it. A rule's hold or a stopped agent is one row. Review cards wait for the files.
    `drawn` names each ask a live Review › or decision row draws, by its task and its requirement (`approvalKey`), so
    the chat's approval cards never draw it twice; a row of changes asked, or one not drawn yet, names none.
    The row of the thing open in a computer's preview says "Reviewing": the ask it was opened for when the address
    names one, else the one row that opens that thing (two asks about one thing, neither named, keep Review ›). */
function decisionRows(t: TaskData, me: string | undefined, tabs: Tab[], settled: boolean, files: Parameters<typeof tabsOf>[1], reviewing: Reviewing, open: (slug: string, ask?: string) => void, onAsking: (asking: boolean) => void): { rows: StreamAsk[]; waiting: string[]; drawn: Set<string> } {
  const since = (rid: string) => (t.waits ?? []).find((w) => w.requirement_id === rid)?.since ?? null;
  const drawn = new Set<string>();
  // each Review › row once its things are read: its row, and the ask it is drawn for (its task and requirement)
  const reviews: { row: StreamAsk; name: string; slug: string; ask?: string; drawn?: string }[] = [];
  const review = (row: StreamAsk, name: string, slug: string | undefined, ask?: string, key?: string) => {
    if (settled && slug) reviews.push({ row, name, slug, ...(ask && { ask }), ...(key && { drawn: key }) });
  };
  const out: StreamAsk[] = [];
  // the rows still waiting on an answer (a link may land on one): not one being sent, nor changes asked
  const waiting: string[] = [];
  for (const r of t.to_leave ?? []) {
    const rid = r.requirement_id;
    const sending = r.answer?.id === PENDING_ANSWER;
    const asked = !r.met && !sending && r.answer?.value === 'no' && !!me && r.answer.by === me;
    if (!answerable(r) && !sending && !asked) continue;
    const row: StreamAsk = { key: rid, who: r.asked_by ?? t.owner_id, at: since(rid), node: null, bare: true };
    if (asked) row.node = <Asked t={t} r={r} />;
    else if (previewed(r)) review(row, emailOf(r) ? (tabs.find((x) => x.email === emailOf(r) && !x.wait)?.label ?? 'Email') : decisionName(t, r), reviewSlug(t, r, tabs, files), rid, approvalKey(t.id, rid));
    else {
      row.node = <Decision t={t} email={null} requirement={rid} onAsking={onAsking} />;
      drawn.add(approvalKey(t.id, rid));
    }
    out.push(row);
    if (answerable(r) && !sending) waiting.push(rid);
  }
  for (const x of tabs) {
    if (!x.wait || !x.email || x.mark !== 'ask') continue;
    const r = decisionOf(x.wait);
    const key = r?.requirement_id ?? `email:${x.email}`;
    const row: StreamAsk = { key, who: r?.asked_by ?? x.wait.owner_id, at: null, node: null, bare: true };
    review(row, reviewName(x), x.slug, undefined, r ? approvalKey(x.wait.id, r.requirement_id) : undefined);
    out.push(row);
    waiting.push(key);
  }
  const opening = (slug: string) => reviews.filter((v) => v.slug === slug).length;
  for (const v of reviews) {
    const on = !!reviewing.slug && v.slug === reviewing.slug && (reviewing.ask ? v.ask === reviewing.ask : opening(v.slug) === 1);
    v.row.node = <ReviewCard name={v.name} slug={v.slug} reviewing={on} onOpen={() => open(v.slug, v.ask)} />;
    if (v.drawn) drawn.add(v.drawn);
  }
  if (isRuleReview(t)) out.push({ key: 'hold', who: t.owner_id, at: null, node: <HeldDecision t={t} />, bare: true });
  else if (t.stopped_agent && t.status === 'open') out.push({ key: 'stopped', who: t.owner_id, at: null, node: <StoppedDecision t={t} />, bare: true });
  return { rows: out, waiting, drawn };
}

/** An approval card's key as `decisionRows` notes what it draws: its task and its requirement. */
const approvalKey = (task: string, requirement: string) => `${task}:${requirement}`;

/** The chat's approval cards (ThreadCards useApprovalCards) less each ask a live row in Comments already draws, by its
    exact task and requirement: one card per ask, never two. Any other (another OK on a "Send:" task, one whose row is
    not drawn) stays. */
export function notDrawn(extra: ChatMessage[], drawn: Set<string>): ChatMessage[] {
  return extra.filter((m) => {
    const a = m.kind === 'approval' ? (m.refs?.approval as { task?: string; requirement?: string } | undefined) : undefined;
    return !(a?.task && a.requirement && drawn.has(approvalKey(a.task, a.requirement)));
  });
}

/** A link to one message, `#msg-<id>`, from the address the router holds (kept as the task opens over a page). */
function useMessageInHash(): string | null {
  return messageOfHash(useRouterState({ select: (s) => s.location.hash }));
}

/** Whom the Comments box writes to (paradigms v3.2, composer token): the newest free-text ❓ to the person, as "↩ QA:
    Which DSN should…" (a Reply to its message when that is loaded), whoever asked it, named once that is known; else
    @ the task's owner, else its assignee, never the person themself; else none. A ❓ with answers to tap, or an
    approval, never sets it. */
function useDefaultAim(t: TaskData, me: string | undefined, rows: ChatMessage[], askerOf: (id: string) => string | undefined): Aim | null {
  const byId = useIdentities()?.byId;
  const rid = newestQuestionFor(t, me);
  if (rid) {
    const w = (t.waits ?? []).find((x) => x.requirement_id === rid);
    const m = askingMessage(rows, rid);
    const who = askerOf(rid);
    return { key: `ask:${rid}`, who: who && who !== me ? who : '', words: aimWords(questionLine(w?.line ?? '')), ask: rid, ...(m && { replyTo: m }) };
  }
  for (const who of [t.owner_id, t.assignee_id]) {
    const actor = who && who !== me ? byId?.[who] : undefined;
    if (actor) return { key: `at:${actor.id}`, who: actor.id, at: mentionText(actor) };
  }
  return null;
}

/** What a task's Comments draws besides its messages, the row a deep link lands on, and whom its box writes to (`aim`):
    `?ask=` names an open ask (its R2), `#msg-<id>` a message. Each ❓ to the person sits under the message that asks it
    (its offered answers; a free-text one has none, the box answers it), else in a row of its own by who asked; an older
    one asking exactly what a newer one asks, with the same answers, folds to "Asked again below". Anything else that
    waits on them is a row each. */
export function useCommentRows(t: TaskData, thread: string | null, onAsking: (asking: boolean) => void): { lines: StreamLine[]; asks: StreamAsk[]; focus: string | null; aim: Aim | null; drawn: Set<string> } {
  const me = useQuery(meQuery).data?.id;
  const { ask, session } = useTaskWords();
  const navigate = useNavigate();
  const { tabs, settled, files } = useTabs(t);
  const timeline = useInfiniteQuery({ ...timelineQuery(thread ?? ''), enabled: !!thread });
  const rows = rowsOf(timeline.data);
  const lines = useLines(t, rows, timeline.dataUpdatedAt, me);
  const ids = questionsFor(t, me);
  // who asked each ❓: its message's author, else as Needs you has it, else the task's owner
  const flow = useQuery({ ...flowQuery, enabled: ids.length > 0 }).data?.asks;
  const snoozed = !!flow && ids.some((id) => !flow.some((a) => a.id === id));
  const later = useQuery({ ...flowSnoozedAsksQuery, enabled: snoozed }).data?.items;
  // who asked, as far as it is known: never a stand-in while Needs you is read
  const asker = (id: string) => askingMessage(rows, id)?.sender_id ?? flow?.find((a) => a.id === id)?.by ?? later?.find((it) => it.id === id)?.from_id ?? undefined;
  const by = (id: string) => asker(id) ?? t.owner_id;
  const questions = (t.waits ?? []).filter((w) => !!w.requirement_id && ids.includes(w.requirement_id)).map((w) => ({ w, m: askingMessage(rows, w.requirement_id!) }));
  // the whole question only where its message is loaded: what is not loaded is never taken for the same
  const again = askedAgain(questions.map(({ w, m }) => ({ key: w.requirement_id!, question: m ? (m.body ?? '').trim() : null, choices: w.choices ?? [], at: m?.created_at ?? w.since })));
  const out: StreamAsk[] = questions.map(({ w, m }) => {
    const id = w.requirement_id!;
    const who = m?.sender_id ?? by(id);
    // a free-text ❓ has nothing to tap: the box holds it ("↩ QA: …") and answers it; one held says so in its place
    const node = w.choices?.length || heldReply(id) ? <QuestionCard bare id={id} task={t.id} line={w.line} choices={w.choices} who={who} /> : undefined;
    return { key: id, ...(m && { message: m.id }), who, at: m?.created_at ?? w.since, ...(node && { node }), ...(!m && { text: questionLine(w.line) }), ...(again.has(id) && { again: true }), answers: true };
  });
  const open = (slug: string, rid?: string) => void navigate({ to: tabAddress(t, slug) as never, search: { ...(rid && { ask: rid }), ...(session && { session }) } as never });
  const reviewing = useReviewing();
  const decisions = decisionRows(t, me, tabs, settled, files.data, reviewing, open, onAsking);
  out.push(...decisions.rows);
  // an ask the address names lands on its row while it waits; one answered (or being answered) since lands where any
  // task link does
  const hash = useMessageInHash();
  const named = ask && (ids.includes(ask) || decisions.waiting.includes(ask)) ? ask : null;
  const aim = useDefaultAim(t, me, rows, asker);
  return { lines, asks: out, focus: named ?? hash, aim, drawn: decisions.drawn };
}
