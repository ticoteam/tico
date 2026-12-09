import { useQuery } from '@tanstack/react-query';
import { useState } from 'react';
import type { TaskRequirement } from '@/api/schema';
import { AimContext, FileRefCard, TaskRuleChecks, tasksIn, type ChatMessage } from '@/conversation';
import { AnswerFrom, AskCard, askOf, Decision, reviewHref, taskAddress, taskDetailQuery, targetOf, thingsOf } from '@/features/task/exports';
import { flowQuery, type ApprovalItem, type FlowItem } from '@/features/tasks/routing';

/* Tico's approval card (spec: Assistant warns, then does it): a Tico message that links one task, whose OK waits on the
   person in their Needs you, shows that OK under its words. An OK bound to what it shows in its own preview (an action,
   a rule, an email) is the task's own decision, as in the Inbox: its preview (GET /api/v2/oks/{rid}, which records that
   the person was shown it) and Approve, which sends the hash of exactly that as the person's own press (the
   `task.approve` action, which Tico may never run; the server gives a bound OK only to the person's own click). An OK
   on a document (a page, several pages, a file) shows each page it covers at the version asked, and its Approve stays
   where the whole document is read: the card's button opens the task on it, with the ask (the Inbox's rule). Nothing
   is written until the person presses. Which OK is read from the Needs-you list Tico's status dots already hold; the
   card starts no read of that list. Once drawn, the card stays while an answer sent from it settles, so a refusal
   still shows in it with the person's note. While the task cannot be read, the card is the link that opens it. A
   message that links more than one task stays linked text. */

/** The pending approval a message's text links to: its one linked task (its addresses counted as one), when an
    approval on it waits on the person; else null. A task is matched by its number or id alone, so a link written
    before the task moved to another pipeline still counts; the card opens it where it is now. */
export function linkedOk<T extends FlowItem>(text: string, approvals: readonly T[], origin: string): T | null {
  const found = new Map<string, T | null>();
  for (const key of tasksIn(text, origin)) {
    const ok = approvals.find((it) => it.id === key || String(it.number) === key);
    found.set(ok ? ok.id : key, ok ?? null);
  }
  return found.size === 1 ? ([...found.values()][0] ?? null) : null;
}

export function OkCard({ m, pinned }: { m: ChatMessage; pinned?: (it: FlowItem) => boolean }) {
  const text = m.body ?? '';
  // Observed, never fetched here: the status dots in Tico's head read it, and the stream keeps it current.
  const approvals = useQuery({ ...flowQuery, enabled: false, select: (f) => f.approvals ?? [] }).data;
  const linked = approvals && linkedOk(text, approvals, location.origin);
  // One the chat pins over its box (`pinned`: its dock draws it now) is given there alone: the message keeps its link.
  const ok = linked && !pinned?.(linked) ? linked : null;
  // An answer takes the OK out of Needs you before it is sent: the card it was given from stays, so a refusal (which
  // puts it back) finds the same card, its note and its reason.
  const [kept, setKept] = useState<ApprovalItem | null>(null);
  if (ok && keyOf(ok) !== (kept && keyOf(kept))) setKept(ok);
  // An answer given from this card, told by the card itself (never guessed from Needs you), held with the OK it
  // answers: `why` undefined while it is on its way, else the refusal said; `waited`: refused, then seen waiting again.
  const [from, setFrom] = useState<{ ok: ApprovalItem; why?: string; waited?: boolean } | null>(null);
  // The OK it answers waits on the person again, wherever Needs you lists it among its task's others, while the
  // message still links that task.
  const waiting = from ? approvals?.find((it) => keyOf(it) === keyOf(from.ok)) : undefined;
  const again = !!waiting && !!linked && linked.id === waiting.id;
  // A refusal is kept until its OK, once waiting again, leaves Needs you: answered since, from the dock or anywhere.
  // Its leaving while the refused answer was still on its way (the OK not yet back) does not retire it.
  if (from && from.why !== undefined) {
    if (again && !from.waited) setFrom({ ...from, waited: true });
    else if (!again && from.waited) setFrom(null);
  }
  const key = kept && keyOf(kept);
  const sending = !!key && from?.why === undefined && keyOf(from?.ok) === key;
  // Only while the message still links that one task: a message that comes to link more drops it, and so does the
  // chat pinning it (Tico's identity read late, its task read again). In a chat with a dock, it stays only while an
  // answer from here is on its way; in a chat without one, as it was answered.
  const shown = ok ?? (kept && (sending || !pinned) && linkedOk(text, [kept], location.origin));
  // Refused here and back in the dock: the dock alone offers it again, the reason stays where it was given, whatever
  // other OK of the task the message's own card shows now.
  const back = from?.why !== undefined && again && waiting && pinned?.(waiting) ? from : null;
  // Taken: nothing of it is held here any more, so an OK that waits again (Undo) is the dock's alone.
  const told = (why?: string | null) => shown && setFrom(why === null ? null : { ok: shown, why });
  if (!shown && !back) return null;
  return (
    <>
      {back && <AskCard name={back.ok.about || back.ok.ask.line || back.ok.title} who={back.ok.ask.by ?? back.ok.owner_id} error={back.why} />}
      {shown && (
        <AnswerFrom value={told}>
          <OkHere ok={shown} live={!!ok} />
        </AnswerFrom>
      )}
    </>
  );
}

/** Which OK an item is: its task and the ask on it. */
const keyOf = (it: ApprovalItem | undefined | null) => it && `${it.id}:${it.ask.requirement}`;

/** Each page a document's OK covers, at the version asked: every page of a whole submission, else the one it is about. */
function pagesOf(r: TaskRequirement): { id: string; version?: number }[] {
  const many = r.approval?.pages?.length ? r.approval.pages : r.page?.pages;
  if (many?.length) return many.map((p) => ({ id: p.file_id, ...(p.version && { version: p.version }) }));
  const one = targetOf(r);
  return one ? [one] : [];
}

/** The OK's own decision, once its task is read; until then, or when it cannot be, the card that opens the task.
    `live`: it still waits on the person in Needs you (else only a decision being answered from here is drawn). */
function OkHere({ ok, live }: { ok: ApprovalItem; live: boolean }) {
  const t = useQuery({ ...taskDetailQuery(ok.id), retry: false }).data;
  const rid = ok.ask.requirement;
  // What it asks, answered or not: whether it is a document's OK does not change while an answer is sent.
  const r = t ? (askOf(t, rid) ?? t.to_leave?.find((x) => x.requirement_id === rid) ?? null) : null;
  const name = ok.about || ok.ask.line || ok.title;
  if (!t || !r)
    return live ? (
      <AskCard name={name} who={ok.ask.by ?? ok.owner_id} href={taskAddress(ok)} actions={<span className="btn">Review and approve</span>} />
    ) : null;
  if (thingsOf(r).size > 0) {
    if (!live || !askOf(t, rid)) return null;
    return (
      <>
        <TaskRuleChecks breaks={t.rule_breaks} />
        {pagesOf(r).map((p) => (
          <FileRefCard key={p.id} file={p.id} version={p.version} />
        ))}
        <AskCard name={name} who={ok.ask.by ?? ok.owner_id} href={reviewHref(t, r)} actions={<span className="btn">Review and approve</span>} />
      </>
    );
  }
  return (
    // Request changes keeps its own line in the card: Tico's message box is never aimed at the OK.
    <AimContext value={null}>
      <TaskRuleChecks breaks={t.rule_breaks} />
      <Decision t={t} requirement={rid} preview />
    </AimContext>
  );
}

/** What Tico's chat draws under a message: its approval card, when it links one. */
export const okCard = (m: ChatMessage) => <OkCard m={m} />;

/** The same, in a chat that pins some OKs over its box (`pinned`): a message linking one of those draws no card. */
export const okCardBeside = (pinned: (it: FlowItem) => boolean) => (m: ChatMessage) => <OkCard m={m} pinned={pinned} />;
