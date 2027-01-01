import { useState } from "react";

import { errorMessageWithWait } from "../../api/client";
import { useTryWaitingTrades } from "../../api/queries/notifiers";
import { isQueuedNotifier, type QueuedNotifier } from "./queuedNotifier";
import { findTryOutcome, type TryOutcome } from "./tryOutcome";

/** A try the user asked for, with the notifier before it and as the answer gave it. */
interface AnsweredTry {
  before: QueuedNotifier;
  after: QueuedNotifier;
}

export interface WaitingTradesTry {
  start: () => void;
  isPending: boolean;
  /** Why the trades were not tried. Null when they were, or nothing was asked. */
  error: string | null;
  /** What became of the last try. Null when none was made, or something newer is on screen. */
  outcome: TryOutcome | null;
}

/** Has the trades that wait tried when the user asks, and says what became of it. */
export function useWaitingTradesTry(notifier: QueuedNotifier): WaitingTradesTry {
  const tryWaitingTrades = useTryWaitingTrades();
  const [answeredTry, setAnsweredTry] = useState<AnsweredTry | null>(null);

  const findOutcome = (): TryOutcome | null => {
    if (answeredTry === null || tryWaitingTrades.isPending) return null;
    const { before, after } = answeredTry;
    if (notifier.lastProblem === null) return findTryOutcome(before, notifier);
    // The answer is about this problem only while nothing newer is on screen.
    return after.lastProblem?.at === notifier.lastProblem.at ? findTryOutcome(before, after) : null;
  };

  return {
    start: () => {
      setAnsweredTry(null);
      tryWaitingTrades.mutate(notifier.id, {
        onSuccess: (after) => {
          if (isQueuedNotifier(after)) setAnsweredTry({ before: notifier, after });
        },
      });
    },
    isPending: tryWaitingTrades.isPending,
    error: tryWaitingTrades.isError ? errorMessageWithWait(tryWaitingTrades.error) : null,
    outcome: findOutcome(),
  };
}
