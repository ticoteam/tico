import { useEffect, useState, type ComponentType } from 'react';
import { useActSheet, type ActSheet } from '@/data';
import { toast } from '@/kit/Toast';

type Dialog = ComponentType<{ sheet: ActSheet }>;

let loaded: Dialog | null = null;
let loading: Promise<Dialog> | null = null;

/** The dialog and its styles, loaded with a page app's first ask to write rather than with every page; a failed load
    is tried again on the next ask. */
function load(): Promise<Dialog> {
  loading ??= import('./AppActDialog').then(
    (m) => (loaded = m.AppActDialog),
    (e: unknown) => {
      loading = null;
      throw e;
    },
  );
  return loading;
}

/* A page app's ask to write (data/pageApp.ts), drawn by Tico outside the frame. Nothing is written until Confirm, so a
   dialog that cannot load turns the ask down. */
export function AppActSheet() {
  const sheet = useActSheet();
  const [Shown, setShown] = useState<Dialog | null>(() => loaded);
  useEffect(() => {
    if (!sheet || Shown) return;
    let live = true;
    load().then(
      (d) => live && setShown(() => d),
      () => {
        if (!live) return;
        void sheet.answer(false);
        toast({
          text: 'Could not open confirmation. Reload and try again.',
          kind: 'failed',
          action: { label: 'Reload', run: () => location.reload() },
        });
      },
    );
    return () => {
      live = false;
    };
  }, [sheet, Shown]);
  return sheet && Shown ? <Shown sheet={sheet} /> : null;
}
