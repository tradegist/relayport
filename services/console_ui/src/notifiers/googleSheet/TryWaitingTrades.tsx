import { Button, Text } from "@mantine/core";

import type { GoogleSheetNotifier } from "../../api/types";
import type { WaitingTradesTry } from "./useWaitingTradesTry";
import { describeTryOutcome } from "./waitingTrades";

interface TryWaitingTradesProps {
  notifier: GoogleSheetNotifier;
  waitingTradesTry: WaitingTradesTry;
}

/** "Try again now" and what became of the try, for the callout that shows the last problem. */
export function TryWaitingTrades({ notifier, waitingTradesTry }: TryWaitingTradesProps) {
  const { start, isPending, error, outcome } = waitingTradesTry;
  // Not while it is off: nothing is written then. When the number is not
  // known, the server answers.
  const canTryNow = notifier.enabled && notifier.waitingTradeCount !== 0;
  return (
    <>
      {canTryNow && (
        <>
          <Button size="xs" variant="default" loading={isPending} onClick={start}>
            Try again now
          </Button>
          <Text size="xs" c="dimmed">
            {isPending
              ? "Trying. This can take up to 10 seconds."
              : "Tries the trades that wait, with this notifier as it is saved."}
          </Text>
        </>
      )}
      {outcome !== null && (
        <Text size="sm" role="status">
          {describeTryOutcome(outcome)}
        </Text>
      )}
      {error !== null && (
        <Text size="sm" c="red" role="alert">
          {error}
        </Text>
      )}
    </>
  );
}
