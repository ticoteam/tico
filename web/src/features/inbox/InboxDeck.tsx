import { useQuery } from '@tanstack/react-query';
import { useNavigate } from '@tanstack/react-router';
import { useState, type ReactNode, type Ref } from 'react';
import { answerAsk, askKey, holdQuery, taskDetailQuery } from '@/features/task/exports';
import { Button } from '@/kit/Button';
import { Empty } from '@/kit/Empty';
import { IconButton } from '@/kit/IconButton';
import { Menu as Drop, MenuItem } from '@/kit/Menu';
import { useCards } from '@/kit/Popover';
import { InboxCard } from './InboxCard';
import type { InboxItem } from './queries';
import { answeredHere, answerLabel, inlineOf, markRead, nativeHref, snooze, snoozeTimes, unsnooze, type Triage } from './triage';

export interface DeckProps {
  /** The cards in view, in order (the page's pager in the head steps through them). */
  items: readonly InboxItem[];
  current: InboxItem | undefined;
  triage: Triage;
  /** Move on without a write (Keep unread), or back. */
  onStep: (by: 1 | -1) => void;
  /** The view it is in: a snoozed card is brought back from Snoozed. */
  section?: 'main' | 'snoozed';
  /** Under the row of actions, on a computer: the box that replies on the card (ReplyBar). */
  reply?: ReactNode;
}

/** Snooze's choices; `icon`: on a phone, an icon in the row at the thumb. */
function SnoozeButton({ t, item, icon = false }: { t: Triage; item: InboxItem; icon?: boolean }) {
  return (
    <Drop trigger={icon ? <IconButton icon="clock" label="Snooze" className="ibx-icon" /> : <Button icon="clock">Snooze</Button>} side="top" align="start">
      {snoozeTimes().map((s) => (
        <MenuItem key={s.label} label={s.label} onSelect={() => void snooze(t, item, s.until)} />
      ))}
    </Drop>
  );
}

/** Push back's words: the ask goes back to whoever asked, as changes asked. */
export const PUSH_BACK = "I don't have enough context to act on this. Please clarify what you're asking and try again if you still need me.";

/** The sheet's one row of actions, by lane: what puts the card aside at its start, the card's own answers (its AskCard's
    buttons, AskSlot: Close, then Request changes and Approve, or Keep blocked and Send anyway) after them, ending the
    row. Threads and Mail: Keep unread and Snooze, then Mark read (sent after the Undo window). Tasks: an ask Snooze and
    Push back; a hold or a request Snooze; a hold whose review task is not there Review where it waits; anything else
    Snooze, then Answer or Review where it waits (a task: Open task, its share is decided there). In the Snoozed view,
    Unsnooze. On a phone Snooze and a task's Push back are icons, so the row fits one line at the thumb. */
export function TriageBar({ item, triage, onStep, section, slot }: { item: InboxItem; triage: Triage; onStep: DeckProps['onStep']; section?: DeckProps['section']; slot?: Ref<HTMLDivElement> }) {
  const navigate = useNavigate();
  const phone = useCards();
  const [pushing, setPushing] = useState(false);
  const inline = inlineOf(item);
  const asked = inline === 'ask' ? item.requirement_id : undefined;
  // Push back answers the version of the ask's page the person was shown: its task, read first
  const detail = useQuery({ ...taskDetailQuery(item.task_id), enabled: !!asked && !!item.task_id }).data;
  // a held write is reviewed on its card when its review task is there; else where it waits
  const hold = useQuery({ ...holdQuery(item.hold_id ?? ''), enabled: inline === 'hold' && !!item.hold_id });
  const holdAway = inline === 'hold' && (hold.isError || (!!hold.data && !hold.data.task_id));
  const row = (start: ReactNode, end?: ReactNode) => (
    <div className="ibx-bar" role="toolbar" aria-label="Triage">
      {start}
      <div className="ibx-slot" ref={slot} />
      {end}
    </div>
  );
  if (section === 'snoozed')
    return row(
      null,
      <Button variant="primary" icon="clock" onClick={() => void unsnooze(triage, item)}>
        Unsnooze
      </Button>,
    );
  if (item.lane === 'tasks') {
    const away = !inline || holdAway;
    const href = nativeHref(item);
    const pushBack = async () => {
      if (!detail || !asked) return;
      setPushing(true);
      const ok = await answerAsk(item.task_id!, asked, 'no', PUSH_BACK, null, askKey(detail, asked)).then(
        () => true,
        () => false,
      );
      setPushing(false);
      void answeredHere(triage, item, ok);
    };
    return row(
      <>
        {item.snoozable && <SnoozeButton t={triage} item={item} icon={phone} />}
        {inline === 'ask' &&
          (phone ? (
            <IconButton icon="reply" label="Push back" className="ibx-icon" busy={pushing} disabled={!detail} onClick={() => void pushBack()} />
          ) : (
            <Button icon="reply" busy={pushing} disabled={!detail} onClick={() => void pushBack()}>
              Push back
            </Button>
          ))}
      </>,
      away ? (
        <Button variant="primary" disabled={!href} onClick={() => href && void navigate({ href })}>
          {answerLabel(item)}
        </Button>
      ) : null,
    );
  }
  return row(
    <>
      <Button onClick={() => onStep(1)}>Keep unread</Button>
      <SnoozeButton t={triage} item={item} icon={phone} />
    </>,
    <Button variant="primary" icon="check" onClick={() => markRead(triage, item, item.lane === 'mail')}>
      {item.lane === 'mail' ? 'Mark read & archive' : 'Mark read'}
    </Button>,
  );
}

/** One card at a time, as one flat sheet: its top and what it is about, then one footer of the row of actions and, on a
    computer, the box that replies. */
export function InboxDeck({ current, triage, onStep, section, reply }: DeckProps) {
  const [slot, setSlot] = useState<HTMLDivElement | null>(null);
  if (!current) return <Empty icon="inbox" title="Nothing waiting on you" />;
  return (
    <div className="ibx-deck">
      <InboxCard key={current.item_ref} item={current} triage={triage} slot={slot} />
      <footer className="ibx-act" data-testid={`inbox-acts:${current.item_ref}`}>
        <TriageBar item={current} triage={triage} onStep={onStep} section={section} slot={setSlot} />
        {reply}
      </footer>
    </div>
  );
}
