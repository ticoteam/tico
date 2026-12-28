import { useRouter } from '@tanstack/react-router';
import { useEffect, useState, type ComponentType } from 'react';
import { abandonSearch, useSearchState } from '@/search/state';
import { installHistoryKeys } from '@/shell';
import { bind, type Bound } from './bind';
import { installKeys } from './keys';
import { startScreen } from './screen';

export interface ActionsRootProps {
  /** `dot.el` from @/tico/dot: where Tico's flights start. */
  dot: Bound['dot'];
  /** The shell's hand fold for a sheet (undefined flips it). */
  fold: NonNullable<Bound['fold']>;
  /** Called when the search dialog chunk fails to load so the shell can surface a retry/reload notice. */
  onSearchLoadError?: () => void;
}

/** Rendered once by the shell, inside the router: lends the router, the Dot and folding to dispatch, and starts the
    one key listener (and Back and Forward's, shell/historyNav), Tico's `screen` topic and the search dialog. */
export function ActionsRoot({ dot, fold, onSearchLoadError }: ActionsRootProps) {
  const router = useRouter();
  useEffect(() => {
    bind({ router, dot, fold });
    const offKeys = installKeys();
    const offHistory = installHistoryKeys(router.history);
    const offScreen = startScreen();
    return () => {
      offKeys();
      offHistory();
      offScreen();
    };
  }, [router, dot, fold]);
  return <Search onLoadError={onSearchLoadError} />;
}

let palette: ComponentType | null = null;
let loading: Promise<ComponentType> | null = null;

/** The palette's code and styles, loaded once; a failed load is tried again on the next open. */
function loadPalette(): Promise<ComponentType> {
  loading ??= import('@/search/SearchDialog').then(
    (m) => (palette = m.SearchDialog),
    (e: unknown) => {
      loading = null;
      throw e;
    },
  );
  return loading;
}

/* The palette loads the first time search opens, and stays for the page's life. Until it draws, the cursor waits in
   search's catcher (search/state.ts), which keeps what is typed and a phone's keyboard up. */
function Search({ onLoadError }: { onLoadError?: () => void }) {
  const { open } = useSearchState();
  const [Palette, setPalette] = useState<ComponentType | null>(() => palette);
  useEffect(() => {
    if (!open || Palette) return;
    let live = true;
    loadPalette().then(
      (p) => live && setPalette(() => p),
      () => {
        if (!live) return;
        abandonSearch();
        onLoadError?.();
      },
    );
    return () => {
      live = false;
    };
  }, [open, Palette, onLoadError]);
  return Palette ? <Palette /> : null;
}
