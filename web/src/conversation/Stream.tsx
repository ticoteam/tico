import { useState, type ReactNode } from 'react';
import { useActor } from '@/data';
import { FlowMark } from '@/kit/FlowMark';
import { Icon } from '@/kit/Icon';
import { Link } from '@/kit/Link';
import { clock } from './dates';
import { agentWords } from './Quote';
import type { StreamLine } from './types';

/* The rows of a task's Comments that are not messages (R3, R4), and the two quiet rows R2 adds: an older ask folded
   under a newer one with the same question, and the foot's Your turn with its count. Each starts at the avatar edge with
   its own mark and no name column, so none reads as part of the message above it. Its parts stand apart by spacing,
   never a middle dot. */

/** A link a line names: one off Tico opens in a new tab, one of Tico's own in place. */
const Out = ({ href, children }: { href: string; children: ReactNode }) =>
  /^https?:\/\//.test(href) ? (
    <a href={href} target="_blank" rel="noreferrer">
      {children}
    </a>
  ) : (
    <Link href={href}>{children}</Link>
  );

/** R3: one muted line, its mark, who in bold (to whom after an arrow, a handoff), what happened, by whose hand ("via
    Slack") and when (faint). R4 (`items`): the same line as a button that opens what it holds in place, its chevron
    turning down while open. The spaces between the parts are for its name as read out: the line's flex gap draws the
    space. */
export function StreamLineRow({ line }: { line: StreamLine }) {
  const [open, setOpen] = useState(false);
  const what = line.href && !line.items?.length ? <Out href={line.href}>{line.text}</Out> : line.text;
  const words = (
    <span className="stream-ev-text">
      {line.who && <b>{line.who}</b>}
      {line.to && (
        <>
          {' '}
          <Icon name="arrow" className="stream-ev-to" />
          <span className="sr-only">to</span> <b>{line.to}</b>
        </>
      )}
      {line.who && line.text ? ' ' : ''}
      {line.text && <span className="stream-ev-what">{what}</span>}{' '}
      {line.via && <span className="stream-ev-via">via {line.via}</span>}{' '}
      <time className="stream-ev-at" dateTime={line.at}>
        {clock(line.at)}
      </time>
    </span>
  );
  if (!line.items?.length)
    return (
      <div className="stream-ev" data-target={`event:${line.key}`}>
        <span className="stream-ev-ico" aria-hidden>
          <Icon name={line.icon} />
        </span>
        {words}
      </div>
    );
  return (
    <div className="stream-ev-bundle" data-target={`bundle:${line.key}`}>
      <button type="button" className="stream-ev" aria-expanded={open} onClick={() => setOpen((o) => !o)}>
        <span className="stream-ev-ico" aria-hidden>
          <Icon name="chevron" />
        </span>
        {words}
      </button>
      {open && (
        <ul className="stream-ev-items">
          {line.items.map((x) => (
            <li key={x.key}>
              {x.href ? <Out href={x.href}>{x.text}</Out> : x.text}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

/** An older ask with the same question as a newer one still open: one line that opens it in place. */
export function AskedAgain({ who, onOpen }: { who?: string | null; onOpen: () => void }) {
  const actor = useActor(who ?? undefined);
  const name = actor?.name ?? (who?.startsWith('bot:') ? agentWords(who) : 'Someone');
  return (
    <button type="button" className="stream-ev stream-ev-again" onClick={onOpen}>
      <span className="stream-ev-ico" aria-hidden>
        <Icon name="reply" />
      </span>
      <span className="stream-ev-text">
        <b>{name}</b> <span className="stream-ev-what">Asked again below</span>
      </span>
    </button>
  );
}

/** Over the box while an open ask is out of view: the mark, how many wait on the person, and the way up to them. */
export function YourTurn({ n, onGo }: { n: number; onGo: () => void }) {
  return (
    <button type="button" className="your-turn" aria-label={`Your turn (${n})`} onClick={onGo}>
      <span aria-hidden>
        <FlowMark size={8} />
      </span>
      Your turn
      <span className="your-turn-n">{n}</span>
      <Icon name="chevdown" className="flip" />
    </button>
  );
}
