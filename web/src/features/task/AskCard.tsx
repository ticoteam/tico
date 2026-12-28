import { createContext, use, useContext, useEffect, useRef, useState, type ReactNode } from 'react';
import { createPortal } from 'react-dom';
import { Dock } from '@/kit/Dock';
import { FlowMark } from '@/kit/FlowMark';
import { Link } from '@/kit/Link';
import { useCards } from '@/kit/Popover';
import { toast } from '@/kit/Toast';
import { answered, answering } from './answered';
import { failedToast, reasonOf } from './model';
import { Face } from './parts';
import './ask.css';

/* One ask card (master plan P1): whatever waits on a person draws in this one frame, its body by its kind. One line
   heads it: the Dot, the ask, what answering does, who asks. Then the kind's own body, one row of buttons (the primary
   last), and what went wrong, said in place. In a thread the whole card is a link to where it is answered. */

export interface AskCardProps {
  /** The ask in one line; `note` what answering does ("Sends now") or where it stands ("Changes asked"). */
  name: ReactNode;
  note?: ReactNode;
  /** Who asks (their face), or `end` in its place (Open, a chevron); `pill` stands before it (the second review). */
  who?: string | null;
  pill?: ReactNode;
  end?: ReactNode;
  /** `asked`: it waits on someone else now (a hollow ring for the Dot); `asking`: "What should change?" is open. */
  asked?: boolean;
  asking?: boolean;
  /** The buttons, the primary last; `error` a refusal or what did not load; `href` makes the whole card a link, named by
      what it says. */
  actions?: ReactNode;
  error?: ReactNode;
  href?: string;
  label?: string;
  target?: string;
  /** Every word shown, never cut short: a request, whose name and level say what Grant gives. In a sheet of its own
      (AskSlot) the sheet's title and face say all of that, so its head line is left out. */
  whole?: boolean;
  /** Under what it decides, which names it already (a computer's preview): no head line, its buttons' row alone, whose
      `actions` carry what it still says. */
  slim?: boolean;
  /** What it is about is open beside it (a computer's preview): drawn flat in place, its `end` saying so. */
  current?: boolean;
  children?: ReactNode;
}

/** A sheet with one row of actions of its own (the Inbox): a card drawn in it is flat, its head and body in place and its
    buttons in that row, here. Null while the row is not drawn yet; false (the default) outside such a sheet. */
export const AskSlot = createContext<HTMLElement | null | false>(false);

/** The card is drawn flat in a sheet whose row holds its buttons (AskSlot). */
export const useFlat = () => use(AskSlot) !== false;

export function AskCard({ name, note, who, pill, end, asked, asking, actions, error, href, label = 'The decision', target, whole, slim, current, children }: AskCardProps) {
  const slot = use(AskSlot);
  const flat = slot !== false && !href;
  const row = !!slim && !!actions;
  const className = ['answer askcard', asked && 'is-asked', asking && 'is-asking', href && 'is-link', whole && 'is-whole', row && 'is-slim', current && 'is-current', flat && 'is-flat']
    .filter(Boolean)
    .join(' ');
  // On a computer what answering does sits at the left of the buttons' row while that row ends the card, and goes while
  // "What should change?" is open; on a phone, or with no row, it stays in the top line.
  const cards = useCards();
  const where = !note || (asking && !cards) ? null : !flat && !cards && !asked && actions && !error ? 'row' : 'top';
  const noted = <span className="askcard-note">{note}</span>;
  const inner = (
    <>
      {!row && !(flat && whole) && (
        <div className="askcard-top">
          {asked ? <i className="hollow" /> : <FlowMark />}
          <b className="an-name" title={typeof name === 'string' ? name : undefined}>
            {name}
          </b>
          {where === 'top' && noted}
          <span className="grow" />
          {pill}
          {end ?? <Face id={who} />}
        </div>
      )}
      {children}
      {actions && flat ? (
        slot && createPortal(<div className="an-row is-slotted">{actions}</div>, slot)
      ) : actions ? (
        <div className="an-row">
          {!row && where === 'row' && noted}
          <div className="askcard-acts">{actions}</div>
        </div>
      ) : null}
      {error && (
        <p className="an-err" role="alert">
          {error}
        </p>
      )}
    </>
  );
  return href ? (
    <Link className={className} href={href} data-target={target}>
      {inner}
    </Link>
  ) : (
    <section className={className} aria-label={label} data-target={target}>
      {inner}
    </section>
  );
}

/** On a phone the card holds the bottom, above the bar (kit Dock); elsewhere it stands where it is drawn. */
export const Docked = ({ dock, children }: { dock: boolean; children: ReactNode }) => (dock ? <Dock>{children}</Dock> : children);

/** Cards drawn as rows of a list that draws only what is in view (a task's Comments): a row can go while its answer is
    on its way (scrolled away, or its ask settled first). There the open task's page hears every answer that lands, as
    it decides for itself whether the task is still open to go on from (TaskPage `stillOpen`). */
export const PageAnswers = createContext(false);

/** Told how a card's answer ended (true: taken, false: refused), where a card is answered away from its task (the
    Inbox, which moves to its next card). */
export const AnswerDone = createContext<((ok: boolean) => void) | null>(null);

/** Told how an answer given in a card goes: started (`why` undefined), refused (`why`: the reason said) or taken
    (null), where the card's holder must know the answer went from that card and not another showing the same ask
    (Tico's chat). */
export const AnswerFrom = createContext<((why?: string | null) => void) | null>(null);

/** Around a card's answer: a refusal is said in the card, or in a toast once the card has gone (never silent). After
    the answer the open task's page decides whether to stay or close, not once the person has moved on (a card that
    went, unless it is a row of the page's own list: PageAnswers). */
export function useAnswering() {
  const owned = useContext(PageAnswers);
  const done = useContext(AnswerDone);
  const from = useContext(AnswerFrom);
  const [error, setError] = useState('');
  const here = useRef(true);
  useEffect(() => {
    here.current = true;
    return () => {
      here.current = false;
    };
  }, []);
  const refused = (res: { error?: string; why?: string }) => {
    if (!here.current) toast(failedToast(res));
    const why = reasonOf(res.error);
    setError(why);
    from?.(why);
    done?.(false);
  };
  const moveOn = () => {
    from?.(null);
    done?.(true);
    if (owned || here.current) answered();
  };
  // taken, with more of the same waiting on the task: the card answered away from it is told, the task stays open
  const taken = () => {
    from?.(null);
    done?.(true);
  };
  // an answer to `wait` on `task` starts (null: all that waits there): what it said last goes, and what else Needs you
  // has the person do there is read now (answered.ts). No task (a hold decided on its own): only the card is told.
  const start = (task: string | null, wait: string | null) => {
    setError('');
    from?.();
    if (task) answering(task, wait);
  };
  return { error, here, refused, moveOn, taken, start };
}
