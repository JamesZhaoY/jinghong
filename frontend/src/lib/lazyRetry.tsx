import { type ComponentProps, type ComponentType, lazy } from "react";

export function lazyRetry<T extends ComponentType<any>>(
  loader: () => Promise<{ default: T }>
): ComponentType<ComponentProps<T>> {
  let Inner = lazy(load);
  function load() {
    return loader().catch((err) => {
      Inner = lazy(load);
      throw err;
    });
  }
  return function LazyWithRetry(props: ComponentProps<T>) {
    return <Inner {...props} />;
  };
}
