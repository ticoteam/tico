import { useQuery } from '@tanstack/react-query';
import { AimContext, FileRefCard, tasksIn, type ChatMessage } from '@/conversation';
import { AskCard, askOf, Decision, taskAddress, taskDetailQuery, targetOf } from '@/features/task/exports';
import { flowQuery, type ApprovalItem, type FlowItem } from '@/features/tasks/routing';

/* Tico's approval card (spec: Assistant warns, then does it): a Tico message that links one task, whose OK waits on the
   person in their Needs you, shows that OK under its words as the task's own decision does in the Inbox: what it is,
   its preview and Approve. The preview is the OK's own (GET /api/v2/oks/{rid}, which records that the person was
   shown it), and Approve sends the hash of exactly that, as the person's own press (the `task.approve` action, which
   Tico may never run; the server gives a bound OK only to the person's own click). An OK that shows a page draws that
   page at the version asked, and Approve answers that version. Nothing is written until the person presses. Which OK
   is read from the Needs-you list Tico's status dots already hold; the card starts no read of that list. While the task
   cannot be read, the card is the link that opens it. A message that links more than one task stays linked text. */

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

export function OkCard({ m }: { m: ChatMessage }) {
  const text = m.body ?? '';
  // Observed, never fetched here: the status dots in Tico's head read it, and the stream keeps it current.
  const ok = useQuery({ ...flowQuery, enabled: false, select: (f) => linkedOk(text, f.approvals ?? [], location.origin) }).data;
  return ok ? <OkHere ok={ok} /> : null;
}

/** The OK's own decision, once its task is read; until then, or when it cannot be, the card that opens the task. */
function OkHere({ ok }: { ok: ApprovalItem }) {
  const t = useQuery({ ...taskDetailQuery(ok.id), retry: false }).data;
  const r = t ? askOf(t, ok.ask.requirement) : null;
  if (!t || !r)
    return (
      <AskCard
        name={ok.about || ok.ask.line || ok.title}
        who={ok.ask.by ?? ok.owner_id}
        href={taskAddress(ok)}
        actions={<span className="btn">Review and approve</span>}
      />
    );
  const page = targetOf(r);
  return (
    // Request changes keeps its own line in the card: Tico's message box is never aimed at the OK.
    <AimContext value={null}>
      {page && <FileRefCard file={page.id} version={page.version} />}
      <Decision t={t} requirement={r.requirement_id} preview />
    </AimContext>
  );
}

/** What Tico's chat draws under a message: its approval card, when it links one. */
export const okCard = (m: ChatMessage) => <OkCard m={m} />;
