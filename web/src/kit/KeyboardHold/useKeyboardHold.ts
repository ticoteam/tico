import { useEffect, useRef } from 'react';
import { closingKeyboard } from '@/lib/keyboard';

/** For a field that saves when it loses focus. `hold(save)` in its blur: during closeKeyboard it keeps `save` for later
    and answers true (the draft stays, unsaved); otherwise it answers false and the field saves as usual. A held save
    runs if the field goes away (the page is left) before it is focused again; `release` in its focus drops it. */
export function useKeyboardHold(): { hold: (save: () => void) => boolean; release: () => void } {
  const held = useRef<(() => void) | null>(null);
  useEffect(
    () => () => {
      const save = held.current;
      held.current = null;
      save?.();
    },
    [],
  );
  return {
    hold: (save) => {
      const now = closingKeyboard();
      held.current = now ? save : null;
      return now;
    },
    release: () => {
      held.current = null;
    },
  };
}
