import { act } from '@testing-library/react';
import { vi } from 'vitest';

/** Android Chrome's Back for a test: the press goes to the newest CloseWatcher, and with none it leaves the page
    (returns false). */
export function fakeBack() {
  const open: EventTarget[] = [];
  vi.stubGlobal(
    'CloseWatcher',
    class extends EventTarget {
      constructor() {
        super();
        open.push(this);
      }
      destroy() {
        const at = open.indexOf(this);
        if (at >= 0) open.splice(at, 1);
      }
    },
  );
  vi.spyOn(navigator, 'userAgent', 'get').mockReturnValue('Mozilla/5.0 (Linux; Android 16) Chrome/143 Mobile');
  return () => {
    const top = open.pop();
    act(() => void top?.dispatchEvent(new Event('close')));
    return !!top;
  };
}
