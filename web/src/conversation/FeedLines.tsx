import { useState, type ReactNode } from 'react';
import { Icon } from '@/kit/Icon';
import { Link } from '@/kit/Link';
import './feedLines.css';

/* Lines a chat draws among its messages that stand for many things or wait on the person (paradigms P16): a day's
   group (T4), one muted line that opens in place to its rows, each a link when it has a page; and a hold the person can
   lift (T2), an amber dot before its words and Fix. Tico's chat feeds them (tico/feed.ts) through Conversation's typed
   `lines`, never through a message, so nothing a message says can draw one. */

/** A day's group: "14 done today", its rows (the server's newest, capped) and how many more it left out. */
export interface FeedGroup {
  kind: 'done' | 'notices';
  label: string;
  rows: { key: string; text: string; href?: string }[];
  more: number;
}

/** A hold the person can lift: its words and where they fix it (none: the Inbox holds it). */
export interface FeedBlocker {
  line: string;
  href: string | null;
}

/** One line among a chat's messages, at `at`: a group or a hold (Conversation `lines`). */
export type FeedLine = { key: string; at: string } & ({ kind: 'group'; group: FeedGroup } | { kind: 'blocker'; blocker: FeedBlocker });

export function GroupLine({ group }: { group: FeedGroup }) {
  const [open, setOpen] = useState(false);
  return (
    <div className={`feed-group is-${group.kind}`}>
      <button type="button" className="did feed-head" aria-expanded={open} onClick={() => setOpen(!open)}>
        <span className="did-ico">
          <Icon name={group.kind === 'done' ? 'check' : 'alert'} />
        </span>
        <span>{group.label}</span>
        <span className="feed-chev" aria-hidden>
          <Icon name="chevron" />
        </span>
      </button>
      {open && (
        <ul className="feed-rows">
          {group.rows.map((r) => (
            <li key={r.key}>{r.href ? <Link href={r.href}>{r.text}</Link> : r.text}</li>
          ))}
          {group.more > 0 && <li className="feed-more">{group.more} more</li>}
        </ul>
      )}
    </div>
  );
}

/** A run of finished tasks folded to one line (doneRuns.ts): "N tasks done · <days>", opening in place to its ✓
    lines. Who holds it open is the chat's, so a row scrolled away and back keeps it. */
export function DoneRunLine({ n, days, open, onToggle, children }: { n: number; days: string; open: boolean; onToggle: () => void; children: ReactNode }) {
  return (
    <div className="feed-group is-done is-run">
      <button type="button" className="did feed-head" aria-expanded={open} onClick={onToggle}>
        <span className="did-ico">
          <Icon name="check" />
        </span>
        <span>
          <b>{`${n} tasks done`}</b>
          {` · ${days}`}
        </span>
        <span className="feed-chev" aria-hidden>
          <Icon name="chevron" />
        </span>
      </button>
      {open && <div className="feed-run">{children}</div>}
    </div>
  );
}

/** One of Tico's routine reports as a quiet row (quiet.ts): the done tick, its words, the rest after its ": " faint.
    All of it shows, on as many lines as it takes: nothing it says is cut. `who`: the line of who and when over the
    first of a run. */
export function ReportLine({ id, text, detail, who }: { id: string; text: string; detail: string; who?: ReactNode }) {
  return (
    <>
      {who}
      <div className="did is-done is-report" data-target={`message:${id}`}>
        <span className="did-ico">
          <Icon name="check" />
        </span>
        <span>
          {text}
          {detail && <span className="did-detail">{detail}</span>}
        </span>
      </div>
    </>
  );
}

/** A past day of Tico's updates alone, folded to one line (quiet.ts): the chevron, the day, "N updates"; it opens in
    place to its rows. Who holds it open is the chat's, so a row scrolled away and back keeps it. */
export function QuietDayLine({ day, n, open, onToggle }: { day: string; n: number; open: boolean; onToggle: () => void }) {
  const count = n === 1 ? '1 update' : `${n} updates`;
  return (
    // named in one piece: read as it stands, the day's number runs into the count
    <button type="button" className="quiet-day" aria-expanded={open} aria-label={`${day}, ${count}`} onClick={onToggle}>
      <span className="feed-chev" aria-hidden>
        <Icon name="chevron" />
      </span>
      <span>{day}</span>
      <span className="quiet-n">{count}</span>
    </button>
  );
}

export function BlockerLine({ blocker }: { blocker: FeedBlocker }) {
  return (
    <div className="feed-blocker">
      <i className="feed-dot" role="img" aria-label="Needs you" />
      <span className="feed-line">{blocker.line}</span>
      {blocker.href && (
        <Link className="btn feed-fix" href={blocker.href}>
          Fix
        </Link>
      )}
    </div>
  );
}
