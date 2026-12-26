import { createContext, useContext, useId, useRef, useState } from 'react';
import { ApiError } from '@/api/client';
import { Button } from '@/kit/Button';
import { Field } from '@/kit/Field';
import { fmtDate } from '@/lib/format';
import { answerRuleBreak, undoRuleBreak } from './queries';
import type { RuleBreak } from './types';

/** When true (Inbox thread cards), unanswered actionable Warn rule checks start folded behind a one-line Review
    disclosure so rule calibration does not compete with Inbox triage. */
export const CompactRuleBreaks = createContext(false);

/** Provided by `Conversation` so expanding a compact rule check unpins a bottom-anchored list and brings the expanded
    check into view after measurement. */
export const RevealRuleCheck = createContext<((el: HTMLElement) => void) | null>(null);

/* A Warn rule's break on a bot's message (backend/rule_breaks.py; Spec "Rule warning asks Block or Don't block"): in
   place of the warning line the server put before the words, the question "Your rule "<rule>" would block this" with
   Yes, block and Don't block and an optional note, one per rule. Answered, one line says who answered and when, with
   Undo for whoever answered (within 24 hours, `may_undo`). "Yes, block" folds the message behind its line, with Show
   message. A reader who may not answer (`may_answer` false) reads the question without buttons. A message with no saved
   break (one from before, a check that could not run, the switch off) keeps its warning line as it is. */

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
  if (b.answer === 'block') return `Blocked by your rule “${b.rule_text}”${who ? ` · ${who}` : ''}${b.bot_told ? ' · the agent was asked to rewrite it' : ''}`;
  if (b.answer === 'pass') return `You said this doesn't break “${b.rule_text}”${who ? ` · ${who}` : ''}`;
  return `Your rule “${b.rule_text}” would block this`;
}

/** One break's question, or its answer, as `onChange` keeps it. `shown`/`onShow`: a folded message's Show message. */
export function RuleCheck({ b, onChange, shown, onShow }: { b: RuleBreak; onChange: (b: RuleBreak) => void; shown?: boolean; onShow?: (shown: boolean) => void }) {
  const compact = useContext(CompactRuleBreaks);
  const reveal = useContext(RevealRuleCheck);
  const boxRef = useRef<HTMLDivElement>(null);
  const [expanded, setExpanded] = useState(false);
  const panelId = useId();
  const [note, setNote] = useState('');
  const [busy, setBusy] = useState<'block' | 'pass' | 'undo' | null>(null);
  const [error, setError] = useState('');
  const act = async (what: 'block' | 'pass' | 'undo') => {
    if (busy) return;
    setBusy(what);
    setError('');
    try {
      const now = what === 'undo' ? await undoRuleBreak(b.id) : await answerRuleBreak(b.id, what, note);
      if (what === 'undo') {
        setNote('');
        setExpanded(true);
      }
      onChange(now);
    } catch (e) {
      setError(e instanceof ApiError ? e.message : 'Not saved. Try again.');
    } finally {
      setBusy(null);
    }
  };
  const open = !b.answer;
  const collapsible = compact && open && b.may_answer;
  if (collapsible && !expanded) {
    return (
      <div ref={boxRef} className="rule-check is-compact" role="group" aria-label="Rule check" data-target={`rule-break:${b.id}`}>
        <div className="rule-check-compact">
          <span className="rule-check-line">May break a rule</span>
          <button
            type="button"
            className="line-act"
            aria-expanded={false}
            onClick={() => {
              setExpanded(true);
              if (boxRef.current) reveal?.(boxRef.current);
            }}
          >
            Review
          </button>
        </div>
        {error && (
          <p className="rule-check-error" role="alert">
            {error}
          </p>
        )}
      </div>
    );
  }
  return (
    <div ref={boxRef} className={['rule-check', b.answer && `is-${b.answer}`].filter(Boolean).join(' ')} role="group" aria-label="Rule check" data-target={`rule-break:${b.id}`}>
      <p className="rule-check-line">{answerLine(b)}</p>
      {open && b.may_answer && (
        <div id={collapsible ? panelId : undefined} className="rule-check-acts">
          <Button variant="primary" busy={busy === 'block'} disabled={!!busy} onClick={() => void act('block')}>
            Yes, block
          </Button>
          <Button busy={busy === 'pass'} disabled={!!busy} onClick={() => void act('pass')}>
            Don't block
          </Button>
          <Field label="Note" labelHidden placeholder="Note (optional)" value={note} onValueChange={setNote} disabled={!!busy} />
          {collapsible && (
            <button type="button" className="line-act" aria-expanded aria-controls={panelId} onClick={() => setExpanded(false)}>
              Hide
            </button>
          )}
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
export function useRuleBreaks(breaks: readonly RuleBreak[] | undefined) {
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
        <RuleCheck key={b.id} b={b} onChange={keep} shown={shown} onShow={(open) => setShownFor(open ? blocks : null)} />
      ))}
    </div>
  ) : null;
  return { breaks: now, folded, node };
}
