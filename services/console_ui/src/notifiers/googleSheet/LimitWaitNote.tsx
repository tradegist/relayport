import { Alert } from "@mantine/core";
import { IconClock } from "@tabler/icons-react";

import type { GoogleSheetNotifier } from "../../api/types";
import { describeLimitWait, describeNextWrite } from "../limitWait";

interface LimitWaitNoteProps {
  notifier: GoogleSheetNotifier;
}

/** Says that trades wait for a limit on writes. Nothing while none does, or while it is off. */
export function LimitWaitNote({ notifier }: LimitWaitNoteProps) {
  if (notifier.limitWait === null || !notifier.enabled) return null;
  const { limitWait, waitingTradeCount } = notifier;
  return (
    <Alert color="gray" icon={<IconClock />} role="note" title="Waiting">
      {describeLimitWait(limitWait, waitingTradeCount)}{" "}
      {describeNextWrite(limitWait, waitingTradeCount)}. Nothing is wrong, and you do not have to do
      anything.
    </Alert>
  );
}
