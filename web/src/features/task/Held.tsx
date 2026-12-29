import { useQuery } from '@tanstack/react-query';
import { useAction } from '@/actions';
import { Button } from '@/kit/Button';
import { toast } from '@/kit/Toast';
import { ReadFault } from '@/pagekinds';
import { AskCard, Docked, useAnswering } from './AskCard';
import { holdQuery, othersHeld, REVIEW_LABEL, taskHoldsQuery, type Hold, type HoldRule } from './holds';
import { Go } from './parts';
import type { TaskData } from './queries';

/* A held message's decision (plan/approvals.html: a send outside is a real approval, in the approval box). On a rule's
   review task ("Held by: <rule>") the box shows what was held, oldest first, one at a time: who it was for, the text
   with the part that breaks the rule marked, and the rule with its Why. Send anyway is the one filled button and is
   drawn only over the whole text the person can read; Keep blocked is always there while it waits. The server says
   who may decide, and a refusal is said in the box. */

/** Whether the task is a rule's review: its holds wait on whoever reviews the rule. */
export const isRuleReview = (t: Pick<TaskData, 'labels'>): boolean => !!t.labels?.includes(REVIEW_LABEL);

/** What was held, as a noun (org_rule_check.OPERATIONS). */
const NOUN: Record<string, string> = {
  mail: 'Email',
  letter: 'Letter',
  comment: 'Comment',
  comment_edit: 'Comment edit',
  threads_edit: 'Message edit',
  reply: 'Reply',
  task_create: 'New task',
  task_update: 'Task change',
  task_owner: 'Assignment',
  task_ask: 'Question',
  question: 'Question',
  chat_question: 'Question',
  bulk: 'Task changes',
  automation: 'Automation step',
  update: 'Update',
  note: 'Note',
};

/** "Email to Dana Ruiz", "Message to Ana, Ben +2": what was held and who it was for. */
export function holdName(h: Pick<Hold, 'operation' | 'to'>): string {
  const noun = NOUN[h.operation] ?? 'Message';
  const to = h.to ?? [];
  if (!to.length) return noun;
  return `${noun} to ${to.slice(0, 2).join(', ')}${to.length > 2 ? ` +${to.length - 2}` : ''}`;
}

/** The rule it is held on: the first that is not Warn (the server lists it first; an older hold may not). */
const ruleOf = (h: Hold): HoldRule | undefined => h.rules.find((r) => r.if_broken !== 'warn') ?? h.rules[0];

/** An ask held before its copy dropped its labels reads without them too. */
const ASKS = new Set(['question', 'chat_question', 'task_ask']);
const textOf = (h: Hold): string => (ASKS.has(h.operation) ? (h.text ?? '').replace(/^(?:Ask|Shows): /gm, '') : (h.text ?? ''));

/** The part of the text a rule says breaks it, '' when none does. */
const partOf = (h: Hold, text: string): string => h.rules.map((r) => r.part ?? '').find((p) => !!p && text.includes(p)) ?? '';

/** The rule's own page: an outside rule under its tab. */
const ruleAddress = (r: HoldRule) => ({ to: '/rules', search: { ...(r.kind === 'external' && { tab: 'outside' }), panel: `org:${r.id}` } });

/** The review's holds that still wait, oldest first: the first is decided now. Nothing while none waits on this task. */
export function HeldDecision({ t, dock = false }: { t: TaskData; dock?: boolean }) {
  const list = useQuery(taskHoldsQuery(t.id));
  const first = (list.data ?? []).find((h) => h.state === 'held');
  if (!first) return null;
  return (
    <Docked dock={dock}>
      <HeldBox key={first.id} task={t.id} summary={first} />
    </Docked>
  );
}

/** One held write and its decision, on its review task `task`, or on its own where it has none (a run's held reply). */
export function HeldBox({ task = null, summary }: { task?: string | null; summary: Hold }) {
  const opened = useQuery(holdQuery(summary.id));
  const keep = useAction('task.keepHold');
  const send = useAction('task.sendHold');
  const { error, refused, moveOn, taken, start } = useAnswering();
  const busy = keep.pending || send.pending;

  const h = opened.data ?? summary;
  const text = textOf(h);
  const part = partOf(h, text);
  const rule = ruleOf(h);
  // Send anyway only over what the person read: the whole text loaded, none of it cut, and a nonce for them.
  const whole = !!opened.data && !!text && !h.text_cut;
  const sendable = whole && h.can_send && !!h.nonce;

  const decide = async (how: 'keep' | 'send') => {
    const more = othersHeld(task, h.id);
    start(task, more ? h.id : null);
    const on = task ? { task, hold: h.id } : { hold: h.id };
    const res = how === 'send' ? await send.run({ ...on, nonce: h.nonce }) : await keep.run(on);
    if (!res.ok) return refused(res);
    toast({ text: how === 'send' ? 'Sent anyway' : 'Kept blocked', name: holdName(h) });
    // Another hold of the rule waits: it takes this one's place in the box (an Inbox card is still told it was taken).
    // Else the review is done.
    if (more) taken();
    else moveOn();
  };

  return (
    <AskCard
      name={holdName(h)}
      who={h.author}
      target={task ? `task-answer:${task}` : `hold:${h.id}`}
      actions={
        <>
          <Button busy={keep.pending} disabled={busy} onClick={() => decide('keep')}>
            Keep blocked
          </Button>
          {sendable && (
            <Button variant="primary" busy={send.pending} disabled={busy} onClick={() => decide('send')}>
              Send anyway
            </Button>
          )}
        </>
      }
      error={error}
    >
      <div className="hold-body">
        {opened.isError ? (
          <p className="an-err" role="alert">
            <ReadFault what="It" reads={[opened]} inline />
          </p>
        ) : opened.data ? (
          text && (
            <blockquote className="hold-text" aria-label="What was held">
              {part ? (
                <>
                  {text.slice(0, text.indexOf(part))}
                  <mark>{part}</mark>
                  {text.slice(text.indexOf(part) + part.length)}
                </>
              ) : (
                text
              )}
              {h.text_cut ? '…' : null}
            </blockquote>
          )
        ) : (
          <div className="hold-text is-bones" aria-busy="true" />
        )}
        {!!h.text_cut && <p className="hold-note">Too long to show in full</p>}
        {h.why && <p className="hold-why">{h.why}</p>}
        {rule && (
          <p className="hold-rule">
            <span>{rule.text}</span>
            <Go to={ruleAddress(rule).to} search={ruleAddress(rule).search} className="hold-edit">
              Edit rule
            </Go>
            {rule.description && <span className="hold-reason">{rule.description}</span>}
          </p>
        )}
      </div>
    </AskCard>
  );
}
