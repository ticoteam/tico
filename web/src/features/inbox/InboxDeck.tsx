import { useQuery } from '@tanstack/react-query';
import { useNavigate } from '@tanstack/react-router';
import { useEffect, useRef, useState, type MouseEvent, type PointerEvent, type ReactNode, type Ref } from 'react';
import { refusalFor } from '@/actions';
import { answerAsk, askKey, askOf, holdQuery, moveTask as moveTaskApi, stepsOf, taskDetailQuery } from '@/features/task/exports';
import { pipelinesQuery } from '@/features/tasks/routing';
import { Button } from '@/kit/Button';
import { Empty } from '@/kit/Empty';
import { Icon } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import { Menu as Drop, MenuItem } from '@/kit/Menu';
import { useCards } from '@/kit/Popover';
import { toast } from '@/kit/Toast';
import { CardActionInfo } from './ActionInfo';
import { cardActionGuide, swipeSpec, type CardSwipeSide } from './actions';
import { InboxCard, isDocumentApproval } from './InboxCard';
import { rereadInbox, type InboxItem } from './queries';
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

/** Snooze's choices; rendered as a clean icon in the action bar. */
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

/** The sheet's single clean row of actions: compact icons for Keep unread, Snooze, and Archive/Mark read on Mail &
    Threads, Snooze/Push back on Tasks, plus one single (i) indicator explaining every button and swipe on this card. */
export function TriageBar({ item, triage, onStep, section, slot }: { item: InboxItem; triage: Triage; onStep: DeckProps['onStep']; section?: DeckProps['section']; slot?: Ref<HTMLDivElement> }) {
  const navigate = useNavigate();
  const phone = useCards();
  const [pushing, setPushing] = useState(false);
  const [moving, setMoving] = useState(false);
  const busyRef = useRef(false);
  const inline = inlineOf(item);
  const asked = inline === 'ask' ? item.requirement_id : undefined;
  // Push back answers the version of the ask's page the person was shown: its task, read first
  const detail = useQuery({ ...taskDetailQuery(item.task_id), enabled: !!asked && !!item.task_id }).data;
  const pipelines = useQuery({ ...pipelinesQuery, enabled: !!detail?.pipeline_id }).data;
  const ask = asked && detail ? askOf(detail, asked) : null;
  const docReview = !!(ask && isDocumentApproval(ask));
  const canMove = inline === 'ask' && !!detail && detail.status === 'open' && !!(detail.can_close || detail.mover);
  const stages = detail?.pipeline_id ? pipelines?.find((p) => p.id === detail.pipeline_id)?.stages : undefined;
  // `detail.next` returns the Done stage on the last work stage (and on every General task); only treat another work
  // stage as "Move forward" so last-stage / General tasks offer "Mark done" with Undo instead.
  const hasNext =
    !!detail &&
    (stages
      ? !!stepsOf(stages, detail).next
      : !!detail.next && detail.pipeline_id !== 'general' && detail.next.name.toLowerCase() !== 'done');
  // a held write is reviewed on its card when its review task is there; else where it waits
  const hold = useQuery({ ...holdQuery(item.hold_id ?? ''), enabled: inline === 'hold' && !!item.hold_id });
  const holdAway = inline === 'hold' && (hold.isError || (!!hold.data && !hold.data.task_id));
  const guide = cardActionGuide(item, section, { holdAway, canMove, hasNext, docReview });

  const row = (start: ReactNode, end?: ReactNode) => (
    <div className="ibx-bar" role="toolbar" aria-label="Triage">
      {start}
      <div className="ibx-slot" ref={slot} />
      {end}
    </div>
  );
  if (section === 'snoozed')
    return row(
      <CardActionInfo guide={guide} />,
      <Button variant="primary" icon="clock" onClick={() => void unsnooze(triage, item)}>
        Unsnooze
      </Button>,
    );
  if (item.lane === 'tasks') {
    const away = !inline || holdAway;
    const href = nativeHref(item);
    const busy = pushing || moving;
    const pushBack = async () => {
      if (!detail || !asked || busyRef.current) return;
      busyRef.current = true;
      setPushing(true);
      const ok = await answerAsk(item.task_id!, asked, 'no', PUSH_BACK, null, askKey(detail, asked)).then(
        () => true,
        () => false,
      );
      busyRef.current = false;
      setPushing(false);
      void answeredHere(triage, item, ok);
    };
    const moveTask = async (to: 'next' | 'done' | 'closed') => {
      if (!detail || busyRef.current) return;
      busyRef.current = true;
      setMoving(true);
      // Only auto-supply `why` (push-past) when no unrelated unmet stage gate (like an unmerged PR or another person's
      // ask) would be bypassed; otherwise omit `why` so the server enforces its gate and reports what is missing.
      const onlyThisAskOrOwner = (detail.to_leave ?? []).every(
        (r) => r.met || r.kind === 'owner_done' || r.requirement_id === asked,
      );
      const why =
        to === 'closed' || !onlyThisAskOrOwner
          ? undefined
          : to === 'next'
            ? 'Moved forward from Inbox'
            : 'Marked done from Inbox';
      let res;
      try {
        res = await moveTaskApi(detail.id, to, why);
      } catch (e) {
        busyRef.current = false;
        setMoving(false);
        toast(refusalFor(e, 'Not saved'));
        return;
      }
      busyRef.current = false;
      setMoving(false);
      if ('held' in res) {
        toast({ text: res.held.text || 'Held by a company rule' });
        return;
      }
      if (!res.moved) {
        void rereadInbox();
        return;
      }
      if (to === 'done' || to === 'closed') {
        const undoWhy = to === 'done' ? 'Undid mark done' : 'Undid the close';
        const undoVersion = to === 'done' ? (res.version ?? res.task?.version) : undefined;
        toast({
          text: to === 'done' ? 'Marked done' : 'Closed',
          action: {
            label: 'Undo',
            run: () =>
              void moveTaskApi(detail.id, 'reopen', undoWhy, true, undoVersion).then(
                () => void rereadInbox(),
                (e) => void toast(refusalFor(e, 'Not saved')),
              ),
          },
        });
      } else {
        toast({ text: 'Moved forward' });
      }
      void answeredHere(triage, item, true);
    };
    const primaryMove = docReview && canMove ? (hasNext ? 'next' : 'done') : null;
    return row(
      <>
        {item.snoozable && <SnoozeButton t={triage} item={item} icon={phone} />}
        {inline === 'ask' &&
          (phone ? (
            <IconButton icon="reply" label="Push back" className="ibx-icon" busy={pushing} disabled={!detail || busy} onClick={() => void pushBack()} />
          ) : (
            <Button icon="reply" busy={pushing} disabled={!detail || busy} onClick={() => void pushBack()}>
              Push back
            </Button>
          ))}
        {canMove && (
          <Drop
            trigger={<IconButton icon="more" label="More task actions" className="ibx-icon" disabled={busy} />}
            side="top"
            align="start"
          >
            {hasNext && primaryMove !== 'next' && <MenuItem label="Move forward" icon="arrow" onSelect={() => void moveTask('next')} />}
            {primaryMove !== 'done' && <MenuItem label="Mark done" icon="check" onSelect={() => void moveTask('done')} />}
            <MenuItem label="Close task" icon="archive" onSelect={() => void moveTask('closed')} />
          </Drop>
        )}
        <CardActionInfo guide={guide} />
      </>,
      primaryMove ? (
        <Button variant="primary" icon={primaryMove === 'next' ? 'arrow' : 'check'} busy={moving} disabled={busy} onClick={() => void moveTask(primaryMove)}>
          {primaryMove === 'next' ? 'Move forward' : 'Mark done'}
        </Button>
      ) : away ? (
        <Button variant="primary" disabled={!href} onClick={() => href && void navigate({ href })}>
          {answerLabel(item)}
        </Button>
      ) : null,
    );
  }
  const mail = item.lane === 'mail';
  return row(
    <>
      <IconButton icon="issue" label="Keep unread" className="ibx-icon" onClick={() => onStep(1)} />
      <SnoozeButton t={triage} item={item} icon />
      <CardActionInfo guide={guide} />
    </>,
    <IconButton
      icon={mail ? 'archive' : 'check'}
      label={mail ? 'Mark read & archive' : 'Mark read'}
      className="ibx-primary-icon"
      onClick={() => markRead(triage, item, mail)}
    />,
  );
}

/** How far a finger travels before the card follows it (a scroll or a tap moves less). */
const SWIPE_SLOP = 10;
/** How far a swipe must go to commit: this much, or a third of the card on a narrow phone. */
const SWIPE_FAR = 96;
/** Touches this close to the screen's left edge belong to iOS's Back swipe. */
const SWIPE_EDGE = 20;
/** A disabled swipe side still gives slightly, then springs back. */
const SWIPE_RESIST = 0.2;
const INTERACTIVE = 'button, a, input, textarea, select, [role="button"], [contenteditable="true"], pre';

interface CardDrag {
  pointer: number;
  itemRef: string;
  section: 'main' | 'snoozed';
  x: number;
  y: number;
  width: number;
  on: boolean;
  left: CardSwipeSide | null;
  right: CardSwipeSide | null;
}

/** One card at a time, as one flat sheet: swipe left/right on touch to triage (revealing the exact action before
    release), with one clean row of actions and, on a computer, the reply box. */
export function InboxDeck({ items, current, triage, onStep, section = 'main', reply }: DeckProps) {
  const [slot, setSlot] = useState<HTMLDivElement | null>(null);
  const [dx, setDx] = useState(0);
  const [cardWidth, setCardWidth] = useState(320);
  const drag = useRef<CardDrag | null>(null);
  const swiped = useRef(false);

  const deckKey = `${section}:${current?.item_ref ?? ''}`;
  const [prevKey, setPrevKey] = useState(deckKey);
  if (prevKey !== deckKey) {
    setPrevKey(deckKey);
    if (dx !== 0) setDx(0);
  }
  useEffect(() => {
    drag.current = null;
    swiped.current = false;
  }, [deckKey]);

  if (!current) return <Empty icon="inbox" title="Nothing waiting on you" />;

  const idx = items.indexOf(current);
  const hasNext = idx >= 0 && idx < items.length - 1;
  const spec = swipeSpec(current, section, hasNext);
  const runSwipe = (side: CardSwipeSide, item: InboxItem) => {
    if (side.action === 'archive_mail') markRead(triage, item, true);
    else if (side.action === 'mark_read') markRead(triage, item, false);
    else if (side.action === 'skip') onStep(1);
    else if (side.action === 'snooze') void snooze(triage, item, snoozeTimes()[1]!.until);
    else if (side.action === 'unsnooze') void unsnooze(triage, item);
  };

  const onPointerDown = (e: PointerEvent<HTMLDivElement>) => {
    if (drag.current) return;
    swiped.current = false;
    // Mouse keeps normal text selection inside emails/threads; touches near left edge stay iOS Back.
    if (e.pointerType === 'mouse' || !e.isPrimary || e.clientX < SWIPE_EDGE) return;
    const target = e.target as Element | null;
    if (target?.closest(INTERACTIVE)) return;
    const width = e.currentTarget.offsetWidth || 320;
    drag.current = {
      pointer: e.pointerId,
      itemRef: current.item_ref,
      section,
      x: e.clientX,
      y: e.clientY,
      width,
      on: false,
      left: spec.left,
      right: spec.right,
    };
  };

  const onPointerMove = (e: PointerEvent<HTMLDivElement>) => {
    const d = drag.current;
    if (!d || d.pointer !== e.pointerId) return;
    if (d.itemRef !== current.item_ref || d.section !== section) {
      drag.current = null;
      setDx(0);
      return;
    }
    const mx = e.clientX - d.x;
    if (!d.on) {
      const my = e.clientY - d.y;
      if (Math.abs(my) > SWIPE_SLOP && Math.abs(my) >= Math.abs(mx)) {
        drag.current = null;
        return;
      }
      if (Math.abs(mx) < SWIPE_SLOP) return;
      d.on = true;
      setCardWidth(d.width);
      e.currentTarget.setPointerCapture?.(e.pointerId);
    }
    const side = mx > 0 ? d.right : d.left;
    setDx(side ? mx : mx * SWIPE_RESIST);
  };

  const endDrag = (e: PointerEvent<HTMLDivElement>, commit: boolean) => {
    const d = drag.current;
    if (!d || d.pointer !== e.pointerId) return;
    drag.current = null;
    if (!d.on) return;
    setDx(0);
    if (!commit || d.itemRef !== current.item_ref || d.section !== section) return;
    swiped.current = true;
    const mx = e.clientX - d.x;
    const side = mx > 0 ? d.right : d.left;
    const threshold = Math.min(SWIPE_FAR, d.width / 3 || SWIPE_FAR);
    if (side && Math.abs(mx) >= threshold) runSwipe(side, current);
  };

  const onLostCapture = (e: PointerEvent<HTMLDivElement>) => {
    if (e.target !== e.currentTarget) return;
    endDrag(e, false);
  };

  const onClickCapture = (e: MouseEvent) => {
    if (!swiped.current || e.detail === 0) return;
    swiped.current = false;
    e.preventDefault();
    e.stopPropagation();
  };

  const activeSide = dx > 0 ? spec.right : dx < 0 ? spec.left : null;
  const threshold = Math.min(SWIPE_FAR, cardWidth / 3 || SWIPE_FAR);
  const armed = !!activeSide && Math.abs(dx) >= threshold;

  return (
    <div className="ibx-deck">
      <div
        className={['ibx-swipe', dx !== 0 && 'is-dragging'].filter(Boolean).join(' ')}
        data-testid="inbox-card-swipe"
        onPointerDown={onPointerDown}
        onPointerMove={onPointerMove}
        onPointerUp={(e) => endDrag(e, true)}
        onPointerCancel={(e) => endDrag(e, false)}
        onLostPointerCapture={onLostCapture}
        onClickCapture={onClickCapture}
      >
        {dx !== 0 && (
          <div
            className={['ibx-swipe-reveal', dx > 0 ? 'is-right' : 'is-left', activeSide ? `tone-${activeSide.tone}` : 'is-blocked', armed && 'is-armed']
              .filter(Boolean)
              .join(' ')}
            aria-hidden="true"
          >
            {activeSide ? (
              <span className="ibx-swipe-pill">
                <Icon name={activeSide.icon} />
                <span>{activeSide.label}</span>
              </span>
            ) : (
              <span className="ibx-swipe-pill">{dx > 0 ? "Can't snooze" : 'Last card'}</span>
            )}
          </div>
        )}
        <div className="ibx-swipe-card" style={dx !== 0 ? { transform: `translateX(${dx}px)` } : undefined}>
          <InboxCard key={current.item_ref} item={current} triage={triage} slot={slot} />
        </div>
      </div>
      <footer className="ibx-act" data-testid={`inbox-acts:${current.item_ref}`}>
        <TriageBar key={current.item_ref} item={current} triage={triage} onStep={onStep} section={section} slot={setSlot} />
        {reply}
      </footer>
    </div>
  );
}
