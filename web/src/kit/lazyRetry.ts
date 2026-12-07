import { createElement, lazy, type ComponentType, type LazyExoticComponent } from 'react';

/** Like `React.lazy`, but discards a rejected import so a subsequent mount or error-boundary reset retries it. */
export function lazyRetry<P extends object>(load: () => Promise<{ default: ComponentType<P> }>): ComponentType<P> {
  let inner: LazyExoticComponent<ComponentType<P>> | null = null;
  const make = () =>
    lazy(() =>
      load().catch((e: unknown) => {
        inner = null;
        throw e;
      }),
    );
  function LazyRetry(props: P) {
    inner ??= make();
    return createElement(inner, props);
  }
  return LazyRetry;
}
