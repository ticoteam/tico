import { useState, type ReactNode } from 'react';
import { Icon } from '@/kit/Icon';
import { Link } from '@/kit/Link';
import { FileChip } from './Rich';
import { clock } from './dates';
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

/** Only the attachment links appended to a review note become chips. Keep the reviewer's words literal. */
function feedback(text: string) {
  return text.split(/\[Attachment \d+\]\(\/api\/v2\/files\/([\w-]+)\?v=1\)/).map((part, i) =>
    i % 2 === 0 ? part : <FileChip key={i} p={{ kind: 'file', file: part, version: 1 }} words={null} />,
  );
}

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
      <>
        <div className="stream-ev" data-target={`event:${line.key}`}>
          <span className="stream-ev-ico" aria-hidden>
            <Icon name={line.icon} />
          </span>
          {words}
        </div>
        {line.detail && (
          <p className="stream-ev-detail" data-said={line.said || undefined} title={line.detail}>
            {line.said ? feedback(line.detail) : line.detail}
          </p>
        )}
      </>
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
