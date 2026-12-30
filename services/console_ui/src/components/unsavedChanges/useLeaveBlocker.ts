import { useCallback, useEffect, useRef } from "react";
import type { BlockerFunction } from "react-router";
import { useBlocker } from "react-router";

/**
 * Hold the user on the page while *isActive*: the Back button and links wait
 * for an answer (`isBlocked`), and the browser asks its own question before the
 * tab is closed or reloaded.
 *
 * The router takes one blocker at a time: only one component on the page may
 * use this.
 */
export function useLeaveBlocker(isActive: boolean) {
  const mayLeaveRef = useRef(false);
  const shouldBlock = useCallback<BlockerFunction>(
    ({ currentLocation, nextLocation }) =>
      isActive && !mayLeaveRef.current && currentLocation.pathname !== nextLocation.pathname,
    [isActive],
  );
  const blocker = useBlocker(shouldBlock);

  useEffect(() => {
    if (!isActive) return;
    const askBeforeUnload = (event: BeforeUnloadEvent) => {
      event.preventDefault();
    };
    window.addEventListener("beforeunload", askBeforeUnload);
    return () => {
      window.removeEventListener("beforeunload", askBeforeUnload);
    };
  }, [isActive]);

  return {
    /** A navigation waits for `stay` or `leave`. */
    isBlocked: blocker.state === "blocked",
    stay: () => blocker.reset?.(),
    leave: () => blocker.proceed?.(),
    /** Call before a navigation that must not be asked about, such as after a save. */
    allowLeaving: () => {
      mayLeaveRef.current = true;
    },
  };
}
