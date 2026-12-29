import { createElement, lazy, useEffect, useState, type ComponentProps, type ComponentType, type LazyExoticComponent } from 'react';

/** Like `React.lazy`, but a rejected import is discarded once its failure has shown, so a later mount or an
    error-boundary reset loads it again. Discarded any sooner, the retry React makes as the import settles would start a
    new import each time: the fallback would stay up and the file be asked for without end. */
// eslint-disable-next-line @typescript-eslint/no-explicit-any -- matches React.lazy's own ComponentType<any> signature
export function lazyRetry<T extends ComponentType<any>>(load: () => Promise<{ default: T }>): ComponentType<ComponentProps<T>> {
  let inner: LazyExoticComponent<T> | null = null;
  /** Stands in for what did not load: mounts, throws to the boundary, and discards the import as it is taken down,
      unless a newer one has already replaced it. */
  const failing = (error: unknown, created: LazyExoticComponent<T>) =>
    function Failing() {
      const [mounted, setMounted] = useState(false);
      useEffect(() => {
        setMounted(true);
        return () => {
          if (inner === created) inner = null;
        };
      }, []);
      if (mounted) throw error;
      return null;
    };
  const make = () => {
    const created: LazyExoticComponent<T> = lazy(() => load().catch((e: unknown) => ({ default: failing(e, created) as unknown as T })));
    return created;
  };
  function LazyRetry(props: ComponentProps<T>) {
    inner ??= make();
    return createElement(inner, props);
  }
  return LazyRetry;
}
