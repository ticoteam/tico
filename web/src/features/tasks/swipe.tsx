import { useState, type ReactElement } from 'react';
import { refusalFor } from '@/actions';
import { keys, queryClient } from '@/data';
import { Button } from '@/kit/Button';
import { Dialog } from '@/kit/Dialog';
import { Field } from '@/kit/Field';
import { Swipe, type SwipeSide } from '@/kit/Swipe';
import { toast } from '@/kit/Toast';
import { settleNeedsYou, settleRequestGone, snoozableRow, type ForYouRow } from './needs';
import { isPending } from './parts';
import {
  resnoozeTask,
  snoozeForYou,
  stepRefusalOf,
  stepTask,
  timedSnoozeShown,
  unsnoozeForYou,
  unsnoozeTaskNow,
  unstepTask,
  type Pipeline,
  type Stage,
  type StepRefusal,
  type TaskItem,
} from './queries';

/* Swipe follows the list (P10). Inside one work-stage pill of a linear pipeline, right moves a task on a stage (past
   the last, Done) and left back one (the first springs back). For you: left snoozes until tomorrow. Snoozed: right
   unsnoozes. Each sends at once, and the Undo bar shows only once the server has saved it (a company rule's hold
   saved nothing, so it has none), for UNDO_MS. A desktop has the same two as ← and → on the hovered row. */

/** How long a swipe's Undo stays. */
export const UNDO_MS = 4000;

/** Where a swipe takes a task in `stage`: the work stage before it (none on the first) and the one after it (Done past
    the last). Only a linear pipeline's work stages swipe: one with a manager and two or more work stages, never a side
    stage. Null where nothing swipes (General, Support, a side stage). */
export function stepsOf(p: Pipeline, stage: string | null): { back: Stage | null; next: Stage | 'done' } | null {
  const work = p.stages.filter((s) => !s.side);
  const at = work.findIndex((s) => s.id === stage);
  if (!p.manager || work.length < 2 || at < 0) return null;
  return { back: work[at - 1] ?? null, next: work[at + 1] ?? 'done' };
}

/** Tomorrow at 8:00 in the person's own time: where For you's swipe snoozes a row until. */
export function tomorrowMorning(now = new Date()): string {
  const at = new Date(now);
  at.setDate(at.getDate() + 1);
  at.setHours(8, 0, 0, 0);
  return at.toISOString();
}

const said = (e: unknown, failed: string) => void toast(refusalFor(e, failed));

/** The Undo bar of a change the server saved: `undo` takes it back, and says so if it can't. */
function undoBar(text: string, undo: (() => Promise<unknown>) | null) {
  toast({ text, timeout: UNDO_MS, ...(undo && { action: { label: 'Undo', run: () => void undo().catch((e: unknown) => said(e, "Couldn't undo")) } }) });
}

/* ---------------------------------------------------------------- a stage pill: on and back */

/** A move as the row showed it when the swipe or its button started: the task, the stage it was in (`from`, where an
    Undo takes it back) and its version then. Move anyway sends the same one. */
interface Shot {
  id: string;
  pipeline: string;
  from: string;
  version: number;
  to: string;
  name: string;
}

interface Held {
  shot: Shot;
  refusal: StepRefusal;
}

/** Send one move and say its answer: saved, the Undo bar, which takes it back from the stage it left at the version
    the move answered; held by a company rule, why (nothing was saved). A refusal is handed back for the caller to say. */
async function send(shot: Shot, why?: string): Promise<{ refused?: { refusal: StepRefusal; error: unknown } }> {
  const done = shot.to === 'done';
  let r: Awaited<ReturnType<typeof stepTask>>;
  try {
    r = await stepTask(shot.id, shot.pipeline, shot.to, shot.version, why);
  } catch (error) {
    return { refused: { refusal: stepRefusalOf(error), error } };
  }
  if ('held' in r) toast({ text: 'Held', name: r.held, kind: 'failed' });
  else if (r.moved) undoBar(done ? 'Done' : `Moved to ${shot.name}`, () => unstepTask(shot.id, shot.pipeline, { version: r.version, done, from: shot.from }));
  return {};
}

/** A swipe's move: refused for what is missing, and every unmet rule may be pushed past (S7 answers that as
    `task_not_met`, never offering a push that would fail), it asks for Move anyway; any other refusal says why. */
async function step(shot: Shot, onHeld: (h: Held) => void): Promise<void> {
  const { refused } = await send(shot);
  if (!refused) return;
  if (refused.refusal.code === 'task_not_met') onHeld({ shot, refusal: refused.refusal });
  else said(refused.error, "Couldn't move the task");
}

/** A task's row in one work-stage pill, swiping on and back as the stage allows. Any other row, a pending one or one
    while Select is on is drawn as it is. */
export function StepSwipe({ t, p, off = false, children }: { t: TaskItem; p: Pipeline; off?: boolean; children: ReactElement }) {
  const [held, setHeld] = useState<Held | null>(null);
  const steps = off || isPending(t) ? null : stepsOf(p, t.stage_id);
  if (!steps) return children;
  const { back, next } = steps;
  const nextName = next === 'done' ? 'Done' : next.name;
  // taken from the row as drawn, as the press starts
  const shot = (to: string, name: string): Shot => ({ id: t.id, pipeline: p.id, from: t.stage_id ?? '', version: t.version, to, name });
  const right: SwipeSide = {
    label: nextName,
    name: next === 'done' ? 'Done' : `Move to ${nextName}`,
    icon: next === 'done' ? 'check' : 'arrow',
    run: () => step(shot(next === 'done' ? 'done' : next.id, nextName), setHeld),
  };
  const left: SwipeSide | undefined = back
    ? { label: back.name, name: `Back to ${back.name}`, icon: 'arrow', run: () => step(shot(back.id, back.name), setHeld) }
    : undefined;
  return (
    <>
      <Swipe left={left} right={right}>
        {children}
      </Swipe>
      {held && <MoveAnyway held={held} onClose={() => setHeld(null)} />}
    </>
  );
}

/** "Move to Bot QA?": what the stage still needs, as the server said it, and a reason to move past it. It sends the
    move the swipe took (its version), and saved, has the Undo bar as a swipe does. */
function MoveAnyway({ held, onClose }: { held: Held; onClose: () => void }) {
  const [why, setWhy] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const press = async () => {
    setBusy(true);
    setError('');
    const { refused } = await send(held.shot, why.trim());
    setBusy(false);
    if (!refused) return onClose();
    setError(refused.refusal.reason || "Couldn't move the task");
  };
  return (
    <Dialog
      open
      onOpenChange={(o) => !o && onClose()}
      title={`Move to ${held.shot.name}?`}
      description={held.refusal.reason}
      actions={
        <>
          <Button onClick={onClose}>Cancel</Button>
          <Button variant="primary" busy={busy} disabled={!why.trim() || busy} onClick={() => press()}>
            Move anyway
          </Button>
        </>
      }
    >
      {held.refusal.missing.length > 0 && (
        <ul className="sw-missing">
          {held.refusal.missing.map((m) => (
            <li key={m}>{m}</li>
          ))}
        </ul>
      )}
      <Field label="Why" area autoFocus value={why} onValueChange={setWhy} error={error || undefined} />
    </Dialog>
  );
}

/* ---------------------------------------------------------------- For you and Snoozed */

/** For you's left: snooze this row until tomorrow, for the person alone (an ask, or a row the server says may be
    snoozed). None for a row that may not be. Its run answers true once saved (Tico's tracker drops the row then). */
export function snoozeSide(row: ForYouRow): SwipeSide | undefined {
  const id = row.request ? row.request.id : row.entry.id;
  const version = row.request ? row.request.item_version : row.entry.version;
  if (!snoozableRow(row)) return undefined;
  return {
    label: 'Snooze',
    name: 'Snooze until tomorrow',
    icon: 'arrow',
    run: async () => {
      try {
        await snoozeForYou(id, tomorrowMorning(), version);
      } catch (e) {
        return said(e, "Couldn't snooze it");
      }
      if (row.request) settleRequestGone(id);
      else settleNeedsYou({ task: row.task.id, wait: row.entry.wait });
      undoBar('Snoozed until tomorrow', () => unsnoozeForYou(id));
      return true;
    },
  };
}

/** Tasks' Snoozed pill's right: this ask back in For you now; its Undo snoozes it again until it would have ended, at
    the version it was snoozed at (`version`). */
export function unsnoozeAskSide(id: string, until: string, version?: string): SwipeSide {
  return {
    label: 'Unsnooze',
    name: 'Unsnooze',
    icon: 'arrow',
    run: async () => {
      try {
        await unsnoozeForYou(id);
      } catch (e) {
        return said(e, "Couldn't unsnooze it");
      }
      undoBar('Unsnoozed', async () => {
        await snoozeForYou(id, until, version);
        settleNeedsYou();
      });
    },
  };
}

/** How long Unsnooze waits on the task's read its row's press began before it sends. */
const PRESS_READ_MS = 1500;

/** The task's read its row's press began (Archived reads it on a press or focus, never on hover), awaited before an
    unsnooze so its Undo knows the snooze it ends; at most PRESS_READ_MS, so a slow read never holds the unsnooze back.
    None begins here: a row never pressed (a key on a hovered row) has none, and so no Undo. */
async function pressRead(id: string): Promise<void> {
  const read = queryClient.getQueryCache().find({ queryKey: keys.tasks.detail(id), exact: true });
  const pending = read?.state.fetchStatus === 'fetching' ? read.promise : undefined;
  if (!pending) return;
  let bound: ReturnType<typeof setTimeout> | undefined;
  await Promise.race([pending.then(() => undefined, () => undefined), new Promise<void>((done) => (bound = setTimeout(done, PRESS_READ_MS)))]);
  clearTimeout(bound);
}

/** A pipeline's Snoozed pill's right: the whole task back on its stage now. Its Undo snoozes it again until the snooze
    the row showed would have ended, only when that was a plain timed snooze (timedSnoozeShown, read as the press
    starts): an on-ice snooze or one that waits on a reply is never put back as a timed one, so it has none. */
export function unsnoozeTaskSide(t: TaskItem, p: Pipeline): SwipeSide {
  return {
    label: 'Unsnooze',
    name: 'Unsnooze',
    icon: 'arrow',
    run: async () => {
      await pressRead(t.id);
      const until = timedSnoozeShown(t.id, t.version);
      let version: number;
      try {
        version = await unsnoozeTaskNow(t.id, p.id);
      } catch (e) {
        return said(e, "Couldn't unsnooze the task");
      }
      undoBar('Unsnoozed', until ? () => resnoozeTask(t.id, p.id, until, version) : null);
    },
  };
}
