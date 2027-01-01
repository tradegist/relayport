import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef } from "react";

import { GOOGLE_ACCOUNTS_KEY } from "../api/queries/googleAccounts";
import type { Notifier } from "../api/types";

/** `{notifier id: when its last problem was}`, for the notifiers that write with an account. */
type ProblemTimes = ReadonlyMap<string, string | null>;

function findProblemTimes(notifiers: readonly Notifier[]): ProblemTimes {
  return new Map(
    notifiers.flatMap((notifier) =>
      notifier.type === "google_sheet"
        ? [[notifier.id, notifier.lastProblem?.at ?? null] as const]
        : [],
    ),
  );
}

function hasChangedProblem(before: ProblemTimes, now: ProblemTimes): boolean {
  return [...now].some(([id, at]) => before.has(id) && before.get(id) !== at);
}

/**
 * Read the Google accounts again when a notifier that writes with one has a
 * new problem, or lost the one it had. An access that Google ended shows on
 * the notifier first, and the accounts must not say "Connected" next to it
 * until their own refresh, minutes later. The same for one that was repaired
 * in another tab.
 *
 * While *paused*, a form is open and nothing is read: a change is looked at
 * when it closes.
 */
export function useAccountRefreshOnNewProblem(
  notifiers: readonly Notifier[] | undefined,
  { paused }: { paused: boolean },
): void {
  const queryClient = useQueryClient();
  // Null until the notifiers are known: the accounts are then read anyway.
  const seenRef = useRef<ProblemTimes | null>(null);
  useEffect(() => {
    if (notifiers === undefined) return;
    const now = findProblemTimes(notifiers);
    const before = seenRef.current;
    if (before !== null && paused) return;
    seenRef.current = now;
    if (before === null || !hasChangedProblem(before, now)) return;
    // A read that a change in this tab began is as good: none comes on top of it.
    void queryClient.invalidateQueries({ queryKey: GOOGLE_ACCOUNTS_KEY }, { cancelRefetch: false });
  }, [notifiers, paused, queryClient]);
}
