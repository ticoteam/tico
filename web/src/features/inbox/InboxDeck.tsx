import { useQuery } from '@tanstack/react-query';
import { useNavigate } from '@tanstack/react-router';
import { useCallback, useEffect, useRef, useState, type MouseEvent, type PointerEvent, type ReactNode, type Ref } from 'react';
import { refusalFor } from '@/actions';
import { answerAsk, askKey, askOf, holdQuery, moveTask as moveTaskApi, stepsOf, taskDetailQuery } from '@/features/task/exports';
import { pipelinesQuery } from '@/features/tasks/routing';
import { Button } from '@/kit/Button';
import { Empty } from '@/kit/Empty';
import { Icon } from '@/kit/Icon';
import { IconButton } from '@/kit/IconButton';
import { Menu as Drop, MenuItem } from '@/kit/Menu';
import { Popover, useCards } from '@/kit/Popover';
import { toast } from '@/kit/Toast';
import { CardActionInfo } from './ActionInfo';
import { cardActionGuide, swipeSpec, type CardSwipeSide } from './actions';
import { InboxCard, isDocumentApproval } from './InboxCard';
import { MobileInboxItem } from './MobileInboxItem';
import { PassMenu } from './PassMenu';
import { rereadInbox, type InboxItem } from './queries';
import { answeredHere, answerLabel, inlineOf, markRead, nativeHref, returnToOwner, snooze, snoozeChoices, snoozeTimes, unsnooze, type Triage } from './triage';

export interface DeckProps {
  /** The cards in view, in order (the page's pager in the head steps through them). */
  items: readonly InboxItem[];
  current: InboxItem | undefined;
  triage: Triage;
  /** Move on without a write (a swipe's Next), or back. */
  onStep: (by: 1 | -1) => void;
  /** The view it is in: a snoozed card is brought back from Snoozed; a passed card from With others. */
  section?: 'main' | 'snoozed' | 'passed';
  /** Active conversation segment on the current card (source vs linked Team side chat). */
  segment?: 'source' | 'team';
  onSegmentChange?: (next: 'source' | 'team') => void;
  /** Controlled Pass popover open state (for keyboard shortcut P). */
  passOpen?: boolean;
  onPassOpenChange?: (open: boolean) => void;
  /** Copy a Team side-chat message into the external Email ReplyBar and switch to Email. */
  onUseInEmail?: (text: string) => void;
  /** 1-click "Hide similar" rule teaching from a Main card. */
  onTeachHide?: (item: InboxItem) => void;
  /** Under the row of actions, on a computer: the box that replies on the card (ReplyBar). */
  reply?: ReactNode;
  /** Mobile-only simplified Main Inbox card view (desktop, snoozed, passed keep full card + TriageBar). */
  mobileSimple?: boolean;
  /** Pinned bottom dock host element for mobile simplified approvals/requests. */
  mobileDock?: HTMLElement | null;
  /** Called right before a committed swipe triggers triage, so the page skips adding a second fade. */
  onSwipeCommit?: () => void;
}

/** Snooze's choices, 5 min first; rendered as a button or clean icon in the action bar. */
export function SnoozeButton({
  t,
  item,
  icon = false,
  className,
  isCurrent,
}: {
  t: Triage;
  item: InboxItem;
  icon?: boolean;
  className?: string;
  isCurrent?: (item: InboxItem) => boolean;
}) {
  const itemKey = `${item.item_ref}\u0000${item.item_version}`;
  const liveKey = useRef<string | null>(itemKey);
  useEffect(() => {
    liveKey.current = itemKey;
    return () => {
      liveKey.current = null;
    };
  }, [itemKey]);
  const [openFor, setOpenFor] = useState<string | null>(null);
  if (openFor !== null && openFor !== itemKey) setOpenFor(null);
  return (
    <Drop
      open={openFor === itemKey}
      onOpenChange={(next) => setOpenFor(next ? itemKey : null)}
      trigger={
        icon ? (
          <IconButton icon="clock" label="Snooze" className={['ibx-icon', className].filter(Boolean).join(' ')} />
        ) : (
          <Button icon="clock" className={className}>
            Snooze
          </Button>
        )
      }
      side="top"
      align="start"
    >
      {snoozeChoices().map((s, i) => (
        // the time is worked out on the tap: a menu drawn minutes ago would send 5 min as a time already past
        <MenuItem
          key={s.label}
          label={s.label}
          onSelect={() => {
            if (liveKey.current !== itemKey || (isCurrent && !isCurrent(item))) return;
            void snooze(t, item, snoozeChoices()[i]!.until);
          }}
        />
      ))}
    </Drop>
  );
}

/** Push back's words: the ask goes back to whoever asked, as changes asked. */
export const PUSH_BACK = "I don't have enough context to act on this. Please clarify what you're asking and try again if you still need me.";

/** The sheet's single clean row of actions: compact icons for Snooze, and Archive/Mark read on Mail &
    Threads, Snooze/Push back on Tasks, plus one single (i) indicator explaining every button and swipe on this card. */
export function TriageBar({
  item,
  triage,
  section,
  slot,
  passOpen = false,
  onPassOpenChange,
  onPassed,
  onTeachHide,
}: {
  item: InboxItem;
  triage: Triage;
  section?: DeckProps['section'];
  slot?: Ref<HTMLDivElement>;
  passOpen?: boolean;
  onPassOpenChange?: (open: boolean) => void;
  onPassed?: () => void;
  onTeachHide?: (item: InboxItem) => void;
}) {
  const navigate = useNavigate();
  const phone = useCards();
  const [localPassOpen, setLocalPassOpen] = useState<string | null>(null);
  const isPassOpen = onPassOpenChange ? passOpen : localPassOpen === item.item_ref;
  const setPassOpen = onPassOpenChange ?? ((open: boolean) => setLocalPassOpen(open ? item.item_ref : null));
  const [busyByRef, setBusyByRef] = useState<ReadonlyMap<string, 'push' | 'move'>>(() => new Map());
  const busyRefs = useRef(new Set<string>());
  const [pushPreviewFor, setPushPreviewFor] = useState<string | null>(null);
  const activeBusy = busyByRef.get(item.item_ref);
  const pushing = activeBusy === 'push';
  const moving = activeBusy === 'move';
  const pushPreview = pushPreviewFor === item.item_ref;
  const setPushPreview = (open: boolean) => setPushPreviewFor(open ? item.item_ref : null);
  const setBusyFor = (ref: string, kind: 'push' | 'move' | null) => {
    if (kind) busyRefs.current.add(ref);
    else busyRefs.current.delete(ref);
    setBusyByRef((prev) => {
      if (kind === null && !prev.has(ref)) return prev;
      if (kind !== null && prev.get(ref) === kind) return prev;
      const next = new Map(prev);
      if (kind) next.set(ref, kind);
      else next.delete(ref);
      return next;
    });
  };
  const inline = inlineOf(item);
  const asked = inline === 'ask' ? item.requirement_id : undefined;
  // Push back answers the version of the ask's page the person was shown: its task, read first
  const detail = useQuery({ ...taskDetailQuery(item.task_id), enabled: !!asked && !!item.task_id }).data;
  const pipelineId = item.pipeline_id ?? detail?.pipeline_id;
  const pipelinesResult = useQuery({ ...pipelinesQuery, enabled: !!pipelineId });
  const pipelines = pipelinesResult.data;
  const ask = asked && detail ? askOf(detail, asked) : null;
  const docReview = !!(ask && isDocumentApproval(ask));
  const canMove = inline === 'ask' && !!detail && detail.status === 'open' && !!(detail.can_close || detail.mover);
  const stages = pipelineId ? pipelines?.find((p) => p.id === pipelineId)?.stages : undefined;
  // Wait for pipelinesQuery to settle on non-general pipelines so the primary label never flips mid-tap,
  // while still falling back to detail.next if the pipeline is retired or omitted from the active list.
  const pipelinesReady = !pipelineId || pipelineId === 'general' || !pipelinesResult.isPending;
  // `detail.next` returns the Done stage on the last work stage (and on every General task); only treat another work
  // stage as "Move forward" so last-stage / General tasks offer "Mark done" with Undo instead.
  const hasNext =
    !!detail &&
    (stages
      ? !!stepsOf(stages, detail).next
      : !!detail.next && detail.pipeline_id !== 'general' && detail.next.name.toLowerCase() !== 'done');
  // a held write is reviewed on its card; one that will not open, where it waits
  const hold = useQuery({ ...holdQuery(item.hold_id ?? ''), enabled: inline === 'hold' && !!item.hold_id });
  const holdAway = inline === 'hold' && hold.isError;
  const guide = cardActionGuide(item, section, { holdAway, canMove, hasNext, docReview });

  const row = (start: ReactNode, end?: ReactNode) => (
    <div className="ibx-bar" data-lane={item.lane} role="toolbar" aria-label="Triage">
      {start}
      <div className="ibx-slot" ref={slot} />
      {end}
    </div>
  );
  if (section === 'passed')
    return row(
      <>
        <PassMenu
          key={`pass:${item.item_ref}`}
          item={item}
          triage={triage}
          open={isPassOpen}
          onOpenChange={setPassOpen}
          icon={phone}
          onPassed={onPassed}
        />
        <CardActionInfo key={item.item_ref} guide={guide} />
      </>,
      item.side?.thread_id ? (
        <Button variant="primary" icon="arrow" onClick={() => void returnToOwner(triage, item, item.side!.thread_id, { takeBack: true })}>
          Take back
        </Button>
      ) : null,
    );
  if (section === 'snoozed')
    return row(
      <CardActionInfo key={item.item_ref} guide={guide} />,
      <Button variant="primary" icon="clock" onClick={() => void unsnooze(triage, item)}>
        Unsnooze
      </Button>,
    );
  if (item.lane === 'tasks') {
    const away = !inline || holdAway;
    const href = nativeHref(item);
    const busy = pushing || moving;
    const activeRef = item.item_ref;
    const pushBack = async () => {
      if (!detail || !asked || busyRefs.current.has(activeRef)) return;
      setBusyFor(activeRef, 'push');
      setPushPreviewFor((prev) => (prev === activeRef ? null : prev));
      let ok: boolean;
      try {
        ok = await answerAsk(item.task_id!, asked, 'no', PUSH_BACK, null, askKey(detail, asked)).then(
          () => true,
          () => false,
        );
      } finally {
        setBusyFor(activeRef, null);
      }
      void answeredHere(triage, item, ok);
    };
    const moveTask = async (to: 'next' | 'done' | 'closed') => {
      if (!detail || busyRefs.current.has(activeRef)) return;
      setBusyFor(activeRef, 'move');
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
        toast(refusalFor(e, 'Not saved'));
        return;
      } finally {
        setBusyFor(activeRef, null);
      }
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
    const primaryMove = docReview && canMove && pipelinesReady ? (hasNext ? 'next' : 'done') : null;
    const waitingPrimary = docReview && canMove && !pipelinesReady;
    return row(
      <>
        {item.snoozable && <SnoozeButton key={`snz:${item.item_ref}`} t={triage} item={item} icon={phone} />}
        {inline === 'ask' &&
          (phone ? (
            <Popover
              open={pushPreview}
              onOpenChange={setPushPreview}
              side="top"
              align="start"
              className="ibx-push-pop"
              label="Push back preview"
              trigger={
                <IconButton
                  icon="reply"
                  label="Push back"
                  className="ibx-icon"
                  busy={pushing}
                  disabled={!detail || busy}
                />
              }
            >
              <p className="ibx-info-title">Push back on this ask?</p>
              <p className="ibx-push-msg">{PUSH_BACK}</p>
              <div className="ibx-push-acts">
                <Button variant="quiet" onClick={() => setPushPreview(false)}>
                  Cancel
                </Button>
                <Button variant="primary" busy={pushing} disabled={busy} onClick={() => void pushBack()}>
                  Push back
                </Button>
              </div>
            </Popover>
          ) : (
            <Button icon="reply" title={PUSH_BACK} busy={pushing} disabled={!detail || busy} onClick={() => void pushBack()}>
              Push back
            </Button>
          ))}
        {(canMove || onTeachHide) && (
          <Drop
            key={`more:${item.item_ref}`}
            trigger={<IconButton icon="more" label="More task actions" className="ibx-icon" disabled={busy} />}
            side="top"
            align="start"
          >
            {canMove && pipelinesReady && hasNext && primaryMove !== 'next' && (
              <MenuItem label="Move forward" icon="arrow" onSelect={() => void moveTask('next')} />
            )}
            {canMove && primaryMove !== 'done' && <MenuItem label="Mark done" icon="check" onSelect={() => void moveTask('done')} />}
            {canMove && <MenuItem label="Close task" icon="archive" onSelect={() => void moveTask('closed')} />}
            {onTeachHide && <MenuItem label="Hide similar" icon="filter" onSelect={() => onTeachHide(item)} />}
          </Drop>
        )}
        <PassMenu
          key={`pass:${item.item_ref}`}
          item={item}
          triage={triage}
          open={isPassOpen}
          onOpenChange={setPassOpen}
          icon={phone}
          onPassed={onPassed}
        />
        <CardActionInfo key={`info:${item.item_ref}`} guide={guide} />
      </>,
      primaryMove ? (
        <Button variant="primary" icon={primaryMove === 'next' ? 'arrow' : 'check'} busy={moving} disabled={busy} onClick={() => void moveTask(primaryMove)}>
          {primaryMove === 'next' ? 'Move forward' : 'Mark done'}
        </Button>
      ) : waitingPrimary ? (
        <Button variant="primary" disabled>
          …
        </Button>
      ) : away ? (
        <Button variant="primary" disabled={!href} onClick={() => href && void navigate({ href })}>
          {answerLabel(item)}
        </Button>
      ) : null,
    );
  }
  const mail = item.lane === 'mail';
  const passedBackThread = item.lane === 'threads' && item.passed_from?.waiting && item.thread_id ? item.thread_id : null;
  return row(
    <>
      <SnoozeButton key={`snz:${item.item_ref}`} t={triage} item={item} icon />
      <PassMenu
        key={`pass:${item.item_ref}`}
        item={item}
        triage={triage}
        open={isPassOpen}
        onOpenChange={setPassOpen}
        icon
        onPassed={onPassed}
      />
      {onTeachHide && (
        <Drop
          key={`more:${item.item_ref}`}
          trigger={<IconButton icon="more" label="More card actions" className="ibx-icon" />}
          side="top"
          align="start"
        >
          <MenuItem label="Hide similar" icon="filter" onSelect={() => onTeachHide(item)} />
        </Drop>
      )}
      <CardActionInfo key={`info:${item.item_ref}`} guide={guide} />
    </>,
    <>
      {passedBackThread && (
        <Button
          variant="primary"
          icon="arrow"
          onClick={() => void returnToOwner(triage, item, passedBackThread)}
        >
          Send back
        </Button>
      )}
      <IconButton
        icon={mail ? 'archive' : 'check'}
        label={mail ? 'Mark read & archive' : 'Mark read'}
        className={passedBackThread ? 'ibx-icon' : 'ibx-primary-icon'}
        onClick={() => markRead(triage, item, mail)}
      />
    </>,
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
  itemVersion: string;
  section: 'main' | 'snoozed' | 'passed';
  x: number;
  y: number;
  width: number;
  on: boolean;
  left: CardSwipeSide | null;
  right: CardSwipeSide | null;
}

interface DragUi {
  key: string;
  dir: 'left' | 'right' | null;
  armed: boolean;
}

const NO_DRAG: DragUi = { key: '', dir: null, armed: false };

/** One card at a time, as one flat sheet: swipe left/right on touch to triage (revealing the exact action before
    release), with one clean row of actions and, on a computer, the reply box. */
export function InboxDeck({
  items,
  current,
  triage,
  onStep,
  section = 'main',
  segment = 'source',
  onSegmentChange,
  passOpen = false,
  onPassOpenChange,
  onUseInEmail,
  onTeachHide,
  reply,
  mobileSimple = false,
  mobileDock,
  onSwipeCommit,
}: DeckProps) {
  const [slot, setSlot] = useState<HTMLDivElement | null>(null);
  const slotRef = useCallback((el: HTMLDivElement | null) => {
    setSlot((prev) => (prev === el ? prev : el));
  }, []);
  const [dragUi, setDragUi] = useState<DragUi>(NO_DRAG);
  const drag = useRef<CardDrag | null>(null);
  const cardEl = useRef<HTMLDivElement | null>(null);
  const raf = useRef<number | null>(null);
  const swiped = useRef(false);

  const deckKey = `${section}:${current?.item_ref ?? ''}:${current?.item_version ?? ''}`;
  const clearTransform = useCallback(() => {
    if (raf.current !== null) {
      cancelAnimationFrame(raf.current);
      raf.current = null;
    }
    if (cardEl.current) cardEl.current.style.transform = '';
  }, []);
  const cancelDragVisual = useCallback(() => {
    clearTransform();
    setDragUi((prev) => (prev.dir === null && !prev.armed ? prev : NO_DRAG));
  }, [clearTransform]);

  useEffect(() => {
    drag.current = null;
    swiped.current = false;
    clearTransform();
    return () => {
      if (raf.current !== null) {
        cancelAnimationFrame(raf.current);
        raf.current = null;
      }
    };
  }, [deckKey, clearTransform]);

  if (!current) return <Empty icon="inbox" title="Nothing waiting on you" />;

  const idx = items.indexOf(current);
  const hasNext = idx >= 0 && idx < items.length - 1;
  const spec = swipeSpec(current, section, hasNext);
  const runSwipe = (side: CardSwipeSide, item: InboxItem) => {
    onSwipeCommit?.();
    if (side.action === 'archive_mail') markRead(triage, item, true);
    else if (side.action === 'mark_read') markRead(triage, item, false);
    else if (side.action === 'skip') onStep(1);
    else if (side.action === 'snooze') void snooze(triage, item, snoozeTimes()[1]!.until);
    else if (side.action === 'unsnooze') void unsnooze(triage, item);
    else if (side.action === 'take_back' && item.side?.thread_id) void returnToOwner(triage, item, item.side.thread_id, { takeBack: true });
  };

  const applyTransform = (x: number) => {
    const write = () => {
      raf.current = null;
      if (cardEl.current) cardEl.current.style.transform = x ? `translateX(${x}px)` : '';
    };
    if (typeof requestAnimationFrame !== 'function') {
      write();
      return;
    }
    if (raf.current !== null) cancelAnimationFrame(raf.current);
    raf.current = requestAnimationFrame(write);
  };

  const onPointerDown = (e: PointerEvent<HTMLDivElement>) => {
    if (drag.current || segment === 'team') return;
    swiped.current = false;
    // Mouse keeps normal text selection inside emails/threads; touches near left/right edges belong to OS Back gestures.
    const nearEdge = e.clientX < SWIPE_EDGE || (typeof window !== 'undefined' && window.innerWidth > 0 && e.clientX > window.innerWidth - SWIPE_EDGE);
    if (e.pointerType === 'mouse' || !e.isPrimary || nearEdge) return;
    if (typeof window !== 'undefined' && window.getSelection?.()?.toString()) return;
    const target = e.target as Element | null;
    if (target?.closest(INTERACTIVE)) return;
    const width = e.currentTarget.offsetWidth || 320;
    drag.current = {
      pointer: e.pointerId,
      itemRef: current.item_ref,
      itemVersion: current.item_version,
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
    if (d.itemRef !== current.item_ref || d.itemVersion !== current.item_version || d.section !== section) {
      drag.current = null;
      cancelDragVisual();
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
      e.currentTarget.setPointerCapture?.(e.pointerId);
    }
    const side = mx > 0 ? d.right : d.left;
    const dx = side ? mx : mx * SWIPE_RESIST;
    applyTransform(dx);
    const dir: DragUi['dir'] = dx > 0 ? 'right' : dx < 0 ? 'left' : null;
    const threshold = Math.min(SWIPE_FAR, d.width / 3 || SWIPE_FAR);
    const armed = !!side && Math.abs(mx) >= threshold;
    setDragUi((prev) => (prev.key === deckKey && prev.dir === dir && prev.armed === armed ? prev : { key: deckKey, dir, armed }));
  };

  const endDrag = (e: PointerEvent<HTMLDivElement>, commit: boolean) => {
    const d = drag.current;
    if (!d || d.pointer !== e.pointerId) return;
    drag.current = null;
    if (!d.on) return;
    cancelDragVisual();
    if (!commit || d.itemRef !== current.item_ref || d.itemVersion !== current.item_version || d.section !== section) return;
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

  const activeDrag = dragUi.key === deckKey ? dragUi : NO_DRAG;
  const activeSide = activeDrag.dir === 'right' ? spec.right : activeDrag.dir === 'left' ? spec.left : null;
  const dragging = activeDrag.dir !== null;

  return (
    <div className="ibx-deck">
      <div
        className={['ibx-swipe', dragging && 'is-dragging'].filter(Boolean).join(' ')}
        data-testid="inbox-card-swipe"
        onPointerDown={onPointerDown}
        onPointerMove={onPointerMove}
        onPointerUp={(e) => endDrag(e, true)}
        onPointerCancel={(e) => endDrag(e, false)}
        onLostPointerCapture={onLostCapture}
        onClickCapture={onClickCapture}
      >
        {dragging && (
          <div
            className={['ibx-swipe-reveal', activeDrag.dir === 'right' ? 'is-right' : 'is-left', activeSide ? `tone-${activeSide.tone}` : 'is-blocked', activeDrag.armed && 'is-armed']
              .filter(Boolean)
              .join(' ')}
            aria-hidden="true"
          >
            {activeSide ? (
              <span className="ibx-swipe-pill">
                <Icon name={activeSide.icon} />
                <span>{activeDrag.armed ? `Release to ${activeSide.label.toLowerCase()}` : activeSide.label}</span>
              </span>
            ) : (
              <span className="ibx-swipe-pill">{activeDrag.dir === 'right' ? "Can't snooze" : 'Last card'}</span>
            )}
          </div>
        )}
        <div key={current.item_ref} ref={cardEl} className="ibx-swipe-card">
          {mobileSimple ? (
            <MobileInboxItem
              item={current}
              triage={triage}
              dock={mobileDock}
              segment={segment}
              onSegmentChange={onSegmentChange}
              onUseInEmail={onUseInEmail}
            />
          ) : (
            <InboxCard
              item={current}
              triage={triage}
              slot={slot}
              segment={segment}
              onSegmentChange={onSegmentChange}
              onUseInEmail={onUseInEmail}
            />
          )}
        </div>
      </div>
      {!mobileSimple && (
        <footer className="ibx-act" data-testid={`inbox-acts:${current.item_ref}`}>
          <TriageBar
            item={current}
            triage={triage}
            section={section}
            slot={slotRef}
            passOpen={passOpen}
            onPassOpenChange={onPassOpenChange}
            onPassed={() => onSegmentChange?.('team')}
            onTeachHide={onTeachHide}
          />
          {reply}
        </footer>
      )}
    </div>
  );
}
