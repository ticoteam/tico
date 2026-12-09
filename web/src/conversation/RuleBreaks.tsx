import { useState } from 'react';
import { ApiError } from '@/api/client';
import { Button } from '@/kit/Button';
import { Field } from '@/kit/Field';
import { fmtDate } from '@/lib/format';
import { answerRuleBreak, undoRuleBreak } from './queries';
import type { RuleBreak } from './types';

/* A Warn rule's break shows a question beside the original message. Eligible readers can answer Yes, block or
   Don't block with an optional note. A block folds the message until a reader chooses Show message. The person who
   answered can undo it within 24 hours. Older messages may carry a warning prefix that the renderer strips when
   displaying the saved break. */

// A warning line as the server writes it (org_rule_check.WARN_LINE), alone in its paragraph at the head of the words.
const WARN_LINE = /^Warning: [^\n]*'s message (?:may break|was too long to check against|could not be checked against) the rule '[^\n]*'\.$/;

/** The words without the warning lines put before them (org_rule_check.unwarned). */
export function unwarned(body: string): string {
  let text = body;
  for (;;) {
    const cut = text.indexOf('\n\n');
    const head = cut < 0 ? text : text.slice(0, cut);
    if (!WARN_LINE.test(head)) return text;
    text = cut < 0 ? '' : text.slice(cut + 2);
  }
}

const by = (b: RuleBreak) => [b.answered_by_name, b.answered_at ? fmtDate(b.answered_at) : ''].filter(Boolean).join(', ');

export function answerLine(b: RuleBreak): string {
  const who = by(b);
  if (b.answer === 'block' && b.task_id && !b.message_id) return `Marked for correction under “${b.rule_text}”${who ? ` · ${who}` : ''}`;
  if (b.answer === 'block') return `Blocked by your rule “${b.rule_text}”${who ? ` · ${who}` : ''}${b.bot_told ? ' · the bot was asked to rewrite it' : ''}`;
  if (b.answer === 'pass') return `You said this doesn't break “${b.rule_text}”${who ? ` · ${who}` : ''}`;
  return `Your rule “${b.rule_text}” would block this`;
}

/** One break's question, or its answer, as `onChange` keeps it. `shown`/`onShow`: a folded message's Show message. */
export function RuleCheck({ b, onChange, shown, onShow }: { b: RuleBreak; onChange: (b: RuleBreak) => void; shown?: boolean; onShow?: (shown: boolean) => void }) {
  const [note, setNote] = useState('');
  const [busy, setBusy] = useState<'block' | 'pass' | 'undo' | null>(null);
  const [error, setError] = useState('');
  const act = async (what: 'block' | 'pass' | 'undo') => {
    if (busy) return;
    setBusy(what);
    setError('');
    try {
      const now = what === 'undo' ? await undoRuleBreak(b.id) : await answerRuleBreak(b.id, what, note);
      if (what === 'undo') setNote('');
      onChange(now);
    } catch (e) {
      setError(e instanceof ApiError ? e.message : 'Not saved. Try again.');
    } finally {
      setBusy(null);
    }
  };
  const open = !b.answer;
  return (
    <div className={['rule-check', b.answer && `is-${b.answer}`].filter(Boolean).join(' ')} role="group" aria-label="Rule check" data-target={`rule-break:${b.id}`}>
      <p className="rule-check-line">{answerLine(b)}</p>
      {!b.message_id && b.task_id && b.first_line && <p className="rule-check-line">{b.first_line}</p>}
      {open && b.may_answer && (
        <div className="rule-check-acts">
          <Button variant="primary" busy={busy === 'block'} disabled={!!busy} onClick={() => void act('block')}>
            Yes, block
          </Button>
          <Button busy={busy === 'pass'} disabled={!!busy} onClick={() => void act('pass')}>
            Don't block
          </Button>
          <Field label="Note" labelHidden placeholder="Note (optional)" value={note} onValueChange={setNote} disabled={!!busy} />
        </div>
      )}
      {!open && (onShow || b.may_undo) && (
        <div className="rule-check-acts">
          {b.answer === 'block' && onShow && (
            <Button variant="quiet" onClick={() => onShow(!shown)}>
              {shown ? 'Hide message' : 'Show message'}
            </Button>
          )}
          {b.may_undo && (
            <Button variant="quiet" busy={busy === 'undo'} disabled={!!busy} onClick={() => void act('undo')}>
              Undo
            </Button>
          )}
        </div>
      )}
      {error && (
        <p className="rule-check-error" role="alert">
          {error}
        </p>
      )}
    </div>
  );
}

/** A message's breaks, one question per rule, as answered here since its read (`m` changes: its read wins again).
    Show message opens the message for the blocks it was pressed on: a new block (another rule's, or one undone and
    given again) folds it again. */
export function useRuleBreaks(breaks: readonly RuleBreak[] | undefined, foldMessage = true) {
  const [kept, setKept] = useState<{ from: readonly RuleBreak[] | undefined; by: Record<string, RuleBreak> }>({ from: breaks, by: {} });
  const [shownFor, setShownFor] = useState<string | null>(null);
  const mine = kept.from === breaks ? kept.by : {};
  const now = (breaks ?? []).map((b) => mine[b.id] ?? b);
  const keep = (b: RuleBreak) => setKept((k) => ({ from: breaks, by: { ...(k.from === breaks ? k.by : {}), [b.id]: b } }));
  const blocks = now
    .filter((b) => b.answer === 'block')
    .map((b) => `${b.id}@${b.answered_at ?? ''}`)
    .join(',');
  const shown = !!blocks && shownFor === blocks;
  const folded = !!blocks && !shown;
  const node = now.length ? (
    <div className="rule-checks">
      {now.map((b) => (
        <RuleCheck key={b.id} b={b} onChange={keep} shown={shown} onShow={foldMessage ? (open) => setShownFor(open ? blocks : null) : undefined} />
      ))}
    </div>
  ) : null;
  return { breaks: now, folded, node };
}

/** Task writes without their own message stay in the task's history. A block asks the writer to correct it. */
export function TaskRuleChecks({ breaks }: { breaks?: readonly RuleBreak[] }) {
  const { node } = useRuleBreaks(breaks, false);
  return node;
}
