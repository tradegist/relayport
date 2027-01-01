import { Alert } from "@mantine/core";
import { IconCircleCheck, IconInfoCircle } from "@tabler/icons-react";

import { describeTryOutcome, type TryOutcome } from "./waitingTrades";

/** Takes the place of a problem that a try ended, for the user who has just asked for it. */
export function EndedProblemNote({ outcome }: { outcome: TryOutcome }) {
  const isKnown = outcome !== "notKnownYet";
  return (
    <Alert
      color={isKnown ? "green" : "yellow"}
      icon={isKnown ? <IconCircleCheck /> : <IconInfoCircle />}
      role="status"
    >
      {describeTryOutcome(outcome)}
    </Alert>
  );
}
