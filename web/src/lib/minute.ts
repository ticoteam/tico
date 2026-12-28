// One clock for every age and day on the page. It ticks each minute while the page is looked at, and at once when the
// person comes back to it.

const hearers = new Set<() => void>();
let timer: ReturnType<typeof setInterval> | undefined;

const tick = () => {
  if (document.visibilityState === 'hidden') return;
  for (const hear of [...hearers]) hear();
};

/** Tells `hear` each minute, until the function it gives back is called. */
export function onMinute(hear: () => void): () => void {
  if (!hearers.size) {
    timer = setInterval(tick, 60_000);
    document.addEventListener('visibilitychange', tick);
  }
  hearers.add(hear);
  return () => {
    hearers.delete(hear);
    if (hearers.size) return;
    clearInterval(timer);
    document.removeEventListener('visibilitychange', tick);
  };
}
