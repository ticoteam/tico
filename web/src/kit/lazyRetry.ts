import { createElement, lazy, type ComponentProps, type ComponentType, type LazyExoticComponent } from 'react';

/** Like `React.lazy`, but discards a rejected import so a subsequent mount or error-boundary reset retries it. */
// eslint-disable-next-line @typescript-eslint/no-explicit-any -- matches React.lazy's own ComponentType<any> signature
export function lazyRetry<T extends ComponentType<any>>(load: () => Promise<{ default: T }>): ComponentType<ComponentProps<T>> {
  let inner: LazyExoticComponent<T> | null = null;
  const make = () =>
    lazy(() =>
      load().catch((e: unknown) => {
        inner = null;
        throw e;
      }),
    );
  function LazyRetry(props: ComponentProps<T>) {
    inner ??= make();
    return createElement(inner, props);
  }
  return LazyRetry;
}
