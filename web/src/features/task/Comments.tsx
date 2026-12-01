import { useInfiniteQuery, useQuery } from '@tanstack/react-query';
import { useNavigate } from '@tanstack/react-router';
import { rowsOf, timelineQuery, agentWords, type StreamAsk, type StreamLine } from '@/conversation';
import { meQuery, useDirectory } from '@/data';
import { Button } from '@/kit/Button';
import { flowQuery, flowSnoozedAsksQuery } from '@/features/tasks/routing';
import { Decision } from './Answer';
import { AskCard } from './AskCard';
import { isRuleReview } from './Held';
import { changesAskedOf, decisionOf, DETAILS, personOf, requirementOf, sendTitle, tabAddress, targetOf, thingsOf } from './model';
import type { TaskData } from './queries';
import { QuestionCard } from './QuestionCard';
import { useTaskWords } from './routing';
import { askedAgain, askingMessage, streamLines, type NameOf } from './rows';
import { useTabs, type Tab } from './tabs';
import { questionLine, questionsFor } from './waits';

/* A task's Comments besides its messages (R2 to R4): what waits on the person drawn where it was asked, and the
   task's history as event lines and bundles. The Conversation places them by time inside the loaded messages. */

/** A Review › card's name: an email filed apart by whom it goes to, as its "Send:" task's title says (its preview is
    not read before it is opened); anything else by its name. */
function reviewName(x: Tab): string {
  const to = x.wait ? sendTitle(x.wait.title)?.to : undefined;
  return to ? `Email to ${personOf(to)}` : x.label;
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
            <AskCard key={x.slug} name={reviewName(x)} label="Waits on you" target={`task-review:${x.slug}`} end={<Button onClick={() => open(x.slug)}>Review ›</Button>} />
          ))}
        </div>
      )}
      {!previewed && <Decision t={t} onAsking={onAsking} email={null} requirement={named ? ask : undefined} />}
    </>
  );
}

/** The task's history (task.events) as Comments draws it: R3 lines and R4 bundles, split by the loaded messages. */
function useLines(t: TaskData, rows: ReturnType<typeof rowsOf>, me: string | undefined): StreamLine[] {
  const names = useDirectory((d) => d.byId);
  const name: NameOf = (actor) => {
    if (!actor) return 'Someone';
    if (actor === 'keeper' || actor === 'bot:keeper') return 'Tico';
    return names?.[actor]?.name ?? (actor.startsWith('bot:') ? agentWords(actor) : 'Someone');
  };
  const times = rows.filter((m) => !m.hidden).map((m) => Date.parse(m.created_at ?? '')).filter((n) => !Number.isNaN(n));
  return streamLines(t, t.events ?? [], times, name, me);
}

/** The key the decision's row answers to (`?ask=`): the ask the address names when it is one of the task's, else the
    first that waits. */
const decisionKey = (t: TaskData, ask: string | undefined) => (ask && !ask.startsWith('qmark:') && requirementOf(t, ask) ? ask : (decisionOf(t)?.requirement_id ?? 'decision'));

/** Whether anything but a question waits on the person here: an OK to give, changes they asked, a rule's hold, a
    stopped agent to release. */
const deciding = (t: TaskData, me: string | undefined) => !!decisionOf(t) || !!changesAskedOf(t, me) || isRuleReview(t) || (!!t.stopped_agent && t.status === 'open');

/** A link to one message (`#msg-<id>`), read from the address's hash. */
const messageInHash = () => (typeof location === 'undefined' ? null : (/^#msg-(.+)$/.exec(location.hash)?.[1] ?? null));

/** What a task's Comments draws besides its messages, and the row a deep link lands on: `?ask=` names an ask (its R2),
    `#msg-<id>` a message. Each ❓ to the person sits under the message that asks it (its answers as buttons, none for a
    free-text one: the box answers it), else in a row of its own by who asked; an older one asking the same as a newer
    one folds to "Asked again below". Anything else that waits on them is one row by its time. */
export function useCommentRows(t: TaskData, thread: string | null, onAsking: (asking: boolean) => void): { lines: StreamLine[]; asks: StreamAsk[]; focus: string | null } {
  const me = useQuery(meQuery).data?.id;
  const { ask } = useTaskWords();
  const timeline = useInfiniteQuery({ ...timelineQuery(thread ?? ''), enabled: !!thread });
  const rows = rowsOf(timeline.data);
  const lines = useLines(t, rows, me);
  const ids = questionsFor(t, me);
  // who asked each ❓: its message's author, else as Needs you has it, else the task's owner
  const asks = useQuery({ ...flowQuery, enabled: ids.length > 0 }).data?.asks;
  const snoozed = !!asks && ids.some((id) => !asks.some((a) => a.id === id));
  const later = useQuery({ ...flowSnoozedAsksQuery, enabled: snoozed }).data?.items;
  const by = (id: string) => asks?.find((a) => a.id === id)?.by ?? later?.find((it) => it.id === id)?.from_id ?? t.owner_id;
  const questions = (t.waits ?? []).filter((w) => !!w.requirement_id && ids.includes(w.requirement_id));
  const again = askedAgain(questions.map((w) => ({ key: w.requirement_id!, line: w.line, at: w.since })));
  const out: StreamAsk[] = questions.map((w) => {
    const id = w.requirement_id!;
    const m = askingMessage(rows, id);
    const who = m?.sender_id ?? by(id);
    const node = w.choices?.length ? <QuestionCard bare id={id} task={t.id} line={w.line} choices={w.choices} who={who} /> : undefined;
    return { key: id, ...(m && { message: m.id }), who, at: m?.created_at ?? w.since, node, ...(!m && { text: questionLine(w.line) }), ...(again.has(id) && { again: true }) };
  });
  if (deciding(t, me)) {
    const key = decisionKey(t, ask);
    const r = requirementOf(t, key);
    const since = (t.waits ?? []).find((w) => w.requirement_id === key)?.since;
    out.push({ key, who: r?.asked_by ?? t.owner_id, at: since ?? null, node: <ChatDecision t={t} onAsking={onAsking} />, bare: true });
  }
  // an ask the address names lands on its row; one answered since lands where any task link does (New, else the end)
  const named = ask && out.some((a) => a.key === ask) ? ask : null;
  return { lines, asks: out, focus: named ?? messageInHash() };
}
