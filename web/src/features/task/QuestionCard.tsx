import { useQuery } from '@tanstack/react-query';
import { useState } from 'react';
import { ApiError } from '@/api/client';
import { NeedsConnection } from '@/data';
import { Button } from '@/kit/Button';
import { AskCard, useAnswering } from './AskCard';
import { holdQuery, withdrawHold } from './holds';
import { answerInChat, answerQuestion } from './queries';
import { choiceLabel, questionLine } from './waits';

/* A ❓ an agent put to the person on a task, answered in place (backend/question_marks.py): the question, up to three
   answers the agent offers as buttons, and a reply box. A tap sends that answer as the person's reply on the task's
   chat, to the agent that asked; the server sends it only while the ❓ is open, so a second tap sends nothing. A ❓
   with no answers offered (a free-text one, or one from before) is the same card with the reply box alone. A reply a
   company rule held is not sent: the card stays, "Held · <reason> · Withdraw", until its reviewer decides (the `needs`
   push reads its hold again; nothing polls) or the person withdraws it; kept blocked or withdrawn, the card's answers
   and reply box are back. A card drawn again (the Chat tab left and come back to) keeps its hold; after a reload it is
   open again, and Send anyway of the held reply then sends nothing once it was answered. */

export interface QuestionCardProps {
  /** The ❓'s id as a wait or a Needs-you item names it (`qmark:<id>`). */
  id: string;
  /** The task whose chat it is on, or `thread`: the person's 1:1 chat with the agent, where the reply then posts. */
  task?: string;
  thread?: string;
  /** The agent's line: the question. */
  line: string;
  /** The message's lines after it, when it has more (numbered questions): shown whole under it. */
  detail?: string;
  /** Up to three answers, the agent's pick first. */
  choices?: readonly string[];
  /** The agent that asks. */
  who?: string | null;
  /** In a task's Comments, under the message that asks it (R2): no frame and no reply box (the Comments box answers a
      ❓, its ↩ chip naming it), its answers alone, labels only. A held reply says so in one line. */
  bare?: boolean;
  /** Under a row whose title is its question (For you): the card without its head line (the question, who asks), so
      the question shows once; its detail, reply box and answers stay. */
  slim?: boolean;
}

type State = { at: 'open' | 'sending' | 'sent' } | { at: 'held'; hold: string; why: string };

/** The held reply of each ❓ answered from this page, by the ❓'s id, so a card drawn again still follows its hold. */
const heldReplies = new Map<string, { hold: string; why: string }>();

/** Whether a reply to this ❓ sent from its card waits on a company rule's reviewer. */
export const heldReply = (id: string) => heldReplies.has(id);

export function QuestionCard({ id, task = '', thread, line, detail, choices = [], who, bare = false, slim = false }: QuestionCardProps) {
  const [text, setText] = useState('');
  const [error, setError] = useState('');
  const [state, setNow] = useState<State>(() => {
    const kept = heldReplies.get(id);
    return kept ? { at: 'held', ...kept } : { at: 'open' };
  });
  const setState = (next: State) => {
    if (next.at === 'held') heldReplies.set(id, { hold: next.hold, why: next.why });
    else heldReplies.delete(id);
    setNow(next);
  };
  const busy = state.at === 'sending';
  // answered on a task, the open task's page goes on as an Approve does: to what still waits there, else the next task
  const answer = useAnswering();
  const send = async (reply: string) => {
    if (busy) return;
    setError('');
    setState({ at: 'sending' });
    if (!thread) answer.start(task, id);
    try {
      const held = await (thread ? answerInChat(thread, id, reply) : answerQuestion(task, id, reply));
      setState(held ? { at: 'held', hold: held.id, why: held.reason } : { at: 'sent' });
      if (!held && !thread) answer.moveOn();
    } catch (e) {
      setState({ at: 'open' });
      setError(e instanceof ApiError ? e.message : 'Not sent. Try again.');
    }
  };
  const held = state.at === 'held' ? state : null;
  // read when held, and again on each live `needs` frame (live/patch.ts): a hold's decision moves its people's Needs you
  const hold = useQuery({ ...holdQuery(held?.hold ?? ''), enabled: !!held?.hold }).data;
  // Withdraw, per hold: busy from the press until the server answers. Taken, the hold comes back kept with nothing said;
  // refused (decided meanwhile), its words stay with the answers the decision brings back.
  const [withdrawal, setWithdrawal] = useState<{ hold: string; at: 'pending' | 'done' | 'refused'; why?: string } | null>(null);
  const mine = withdrawal && held && withdrawal.hold === held.hold ? withdrawal : null;
  const withdrawing = mine?.at === 'pending';
  const withdraw =
    held?.hold && hold?.can_withdraw !== false
      ? async () => {
          if (withdrawing) return;
          const id = held.hold;
          setWithdrawal({ hold: id, at: 'pending' });
          setError('');
          try {
            await withdrawHold(id);
            setWithdrawal({ hold: id, at: 'done' });
          } catch (e) {
            const why = e instanceof NeedsConnection ? 'Needs a connection' : e instanceof ApiError ? e.message : 'Not withdrawn. Try again.';
            setWithdrawal({ hold: id, at: 'refused', why });
            setError(why);
          }
        }
      : undefined;
  // Decided: sent, the reply went (the ❓ clears and the card goes with it); kept, it was never sent: by the person's own
  // Withdraw (nothing more said), or by its reviewer ("Kept blocked", or the refused Withdraw's words). Not while a
  // Withdraw waits for its answer, which says which it was.
  if (held && hold && hold.id === held.hold && hold.state !== 'held' && !withdrawing) {
    if (hold.state === 'sent') setState({ at: 'sent' });
    else {
      setState({ at: 'open' });
      setError(mine?.at === 'done' ? '' : mine?.at === 'refused' ? (mine.why ?? '') : 'Kept blocked: not sent');
    }
  }
  if (state.at === 'sent') return null;
  const name = questionLine(line);
  if (bare) return <Choices id={id} choices={choices} busy={busy} held={held?.why} withdraw={withdraw} withdrawing={withdrawing} error={error} send={send} />;
  if (held) {
    return (
      <AskCard
        name={name}
        note={slim ? undefined : 'Held'}
        label="Question"
        who={who}
        target={`question:${id}`}
        whole
        headless={slim}
        error={error}
        actions={
          withdraw && (
            <Button busy={withdrawing} onClick={withdraw}>
              Withdraw
            </Button>
          )
        }
      >
        {slim ? (
          <p className="askcard-what askcard-held">
            <span>Held</span>
            <span>{held.why}</span>
          </p>
        ) : (
          <p className="askcard-what">{held.why}</p>
        )}
      </AskCard>
    );
  }
  // The agent's pick is the filled button, last in the row as on every card. Labels only when they tell every answer
  // apart: two answers sharing one (`Plan A | East`, `Plan A | West`) keep their whole words, never one button.
  const labels = choices.map(choiceLabel);
  const [pick, ...rest] = new Set(labels).size === choices.length ? labels : [...new Set(choices)];
  const typed = text.trim();
  return (
    <AskCard
      name={name}
      label="Question"
      who={who}
      target={`question:${id}`}
      whole
      headless={slim}
      error={error}
      actions={
        <>
          <input className="askcard-reply" aria-label="Reply" placeholder="Reply…" maxLength={4000} value={text} disabled={busy} onChange={(e) => setText(e.target.value)} onKeyDown={(e) => e.key === 'Enter' && !e.nativeEvent.isComposing && typed && void send(typed)} />
          {typed ? (
            <Button variant="primary" disabled={busy} onClick={() => send(typed)}>
              Send
            </Button>
          ) : (
            <>
              {rest.map((c) => (
                <Button key={c} className="askcard-choice" disabled={busy} onClick={() => send(c)}>
                  {c}
                </Button>
              ))}
              {pick && (
                <Button variant="primary" className="askcard-choice" disabled={busy} onClick={() => send(pick)}>
                  {pick}
                </Button>
              )}
            </>
          )}
        </>
      }
    >
      {detail && <p className="askcard-what askcard-text">{detail}</p>}
    </AskCard>
  );
}

/** A question's answers under the message that asks it: at most three offered answers, labels only, the agent's pick
    filled and last; a held reply in their place, one line "Held · <why> · Withdraw" (Withdraw while its author may).
    Typed words go from the Comments box, whose ↩ chip names the ❓ they answer. */
function Choices({ id, choices, busy, held, withdraw, withdrawing = false, error, send }: { id: string; choices: readonly string[]; busy: boolean; held?: string; withdraw?: () => Promise<void>; withdrawing?: boolean; error: string; send: (reply: string) => Promise<void> }) {
  if (held)
    return (
      <div className="ask-held" data-target={`question:${id}`}>
        <p>
          {withdraw ? `Held · ${held} · ` : `Held · ${held}`}
          {withdraw && (
            <button type="button" className="line-act" disabled={withdrawing} aria-busy={withdrawing || undefined} onClick={() => void withdraw()}>
              Withdraw
            </button>
          )}
        </p>
        {error && (
          <p className="an-err" role="alert">
            {error}
          </p>
        )}
      </div>
    );
  // labels only when they tell every answer apart, as the card's (QuestionCard)
  const few = choices.slice(0, 3);
  const labels = few.map(choiceLabel);
  const [pick, ...rest] = new Set(labels).size === few.length ? labels : [...new Set(few)];
  return (
    <div className="ask-choices" data-target={`question:${id}`}>
      {rest.map((c) => (
        <Button key={c} className="askcard-choice" disabled={busy} onClick={() => send(c)}>
          {c}
        </Button>
      ))}
      {pick && (
        <Button variant="primary" className="askcard-choice" disabled={busy} onClick={() => send(pick)}>
          {pick}
        </Button>
      )}
      {error && (
        <p className="an-err" role="alert">
          {error}
        </p>
      )}
    </div>
  );
}
