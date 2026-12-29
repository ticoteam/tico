/* Back on an Android phone closes what is open over the page, one layer at a time, and only then leaves the page. The
   browser hands the press to the newest CloseWatcher, so the history is never touched: nothing is added when a sheet
   opens, and nothing is left behind when it closes by a tap or a link in it. Elsewhere (a computer, where it would
   also hear Escape, and iOS, which has none) this does nothing. */

type Watcher = EventTarget & { destroy: () => void };

const watcher = () =>
  /Android/.test(navigator.userAgent) ? (window as { CloseWatcher?: new () => Watcher }).CloseWatcher : undefined;

/** The next Back calls `close` and stays on the page. Returns how to stop hearing it. */
export function onBack(close: () => void): () => void {
  const Watch = watcher();
  if (!Watch) return () => {};
  const watch = new Watch();
  watch.addEventListener('close', close);
  return () => watch.destroy();
}

/** The ref of a Base UI popup: while it is open, Back does what Escape does in it. A popup can be drawn before it opens
    (a select's list) and stays through its way out, so its own `data-open` says when. */
export function backCloses(el: HTMLElement | null) {
  if (!el || !watcher()) return;
  let stop: (() => void) | null = null;
  const follow = () => {
    const open = el.isConnected && el.hasAttribute('data-open');
    if (open === !!stop) return;
    stop?.();
    stop = open ? onBack(back) : null;
  };
  const back = () => {
    stop = null;
    el.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }));
    // one that did not close (a form being sent) hears the next Back too
    setTimeout(follow);
  };
  const watch = new MutationObserver(follow);
  watch.observe(el, { attributes: true, attributeFilter: ['data-open'] });
  follow();
  return () => {
    watch.disconnect();
    stop?.();
    stop = null;
  };
}
