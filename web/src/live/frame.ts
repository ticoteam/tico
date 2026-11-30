import { notifyManager } from '@tanstack/react-query';

// Events wait here and are applied together once per animation frame, inside one notify batch, so a burst of
// changes is one cache write and one redraw, not one per event. A hidden tab suspends requestAnimationFrame, so
// while hidden we flush on a 50 ms timer instead so OS notifications and incoming-call rings still fire.
type Sink = (channel: string, batch: unknown[]) => void;

const queue = new Map<string, unknown[]>();
let sink: Sink = () => {};
let rafHandle: number | null = null;
let timerHandle: ReturnType<typeof setTimeout> | null = null;

const isHidden = () => typeof document !== 'undefined' && document.hidden;

function cancelScheduled(): void {
  if (rafHandle != null) {
    cancelAnimationFrame(rafHandle);
    rafHandle = null;
  }
  if (timerHandle != null) {
    clearTimeout(timerHandle);
    timerHandle = null;
  }
}

// A frame asked for just before the tab was hidden may never fire: move it to the timer, or what comes in while
// hidden (a call ring) waits behind it until the tab is shown.
if (typeof document !== 'undefined')
  document.addEventListener('visibilitychange', () => {
    if (!isHidden() || rafHandle == null) return;
    cancelAnimationFrame(rafHandle);
    rafHandle = null;
    timerHandle = setTimeout(flushFrame, 50);
  });

export function setSink(next: Sink): void {
  sink = next;
}

export function push(channel: string, data: unknown): void {
  const held = queue.get(channel);
  if (held) held.push(data);
  else queue.set(channel, [data]);
  if (rafHandle == null && timerHandle == null) {
    if (isHidden()) timerHandle = setTimeout(flushFrame, 50);
    else if (typeof requestAnimationFrame === 'function') rafHandle = requestAnimationFrame(flushFrame);
    else timerHandle = setTimeout(flushFrame, 16);
  }
}

/** Apply everything queued now (the frame callback; tests call it to stand in for a frame). */
export function flushFrame(): void {
  cancelScheduled();
  if (!queue.size) return;
  const batches = [...queue];
  queue.clear();
  notifyManager.batch(() => {
    for (const [channel, batch] of batches) sink(channel, batch);
  });
}

/** Forget what is queued (a reset reads everything again; sign-out). */
export function dropFrame(): void {
  cancelScheduled();
  queue.clear();
}
