/** Makes a text box as tall as its words where the browser cannot do that itself: `field-sizing: content` came with
    Safari 26.2 and Firefox 152, and the iPhone app runs from iOS 17.4. The box's own min and max height still hold. */
export function fitText(el: HTMLElement | null): void {
  if (!(el instanceof HTMLTextAreaElement) || typeof CSS === 'undefined' || CSS.supports('field-sizing', 'content')) return;
  // The margin holds its place while it is measured: a conversation at its end would otherwise jump on every key.
  el.style.marginBottom = `${el.offsetHeight}px`;
  el.style.height = '0';
  const tall = el.scrollHeight;
  el.style.marginBottom = '';
  // 0 while it is not drawn
  el.style.height = tall ? `${tall}px` : '';
}
