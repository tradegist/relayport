import { Alert } from "@mantine/core";
import { IconAlertTriangle, IconPlayerPause } from "@tabler/icons-react";

import type { GoogleSheetNotifier } from "../../api/types";
import {
  describeTradesOfRelayPortPause,
  findComingPause,
  relayPortPauseTitle,
} from "../relayPortPause";

interface RelayPortPauseNoteProps {
  notifier: GoogleSheetNotifier;
}

/** Says that RelayPort paused the notifier, or is about to. Nothing otherwise. */
export function RelayPortPauseNote({ notifier }: RelayPortPauseNoteProps) {
  const { pausedByRelayPort: pause, waitingTradeCount, lastProblem } = notifier;
  if (pause !== null) {
    return (
      <Alert color="red" icon={<IconPlayerPause />} role="note" title={relayPortPauseTitle(pause)}>
        {describeTradesOfRelayPortPause(pause, {
          waitingTradeCount,
          isProblemShown: lastProblem !== null,
        })}
      </Alert>
    );
  }
  const comingPause = findComingPause(notifier);
  if (comingPause === null) return null;
  return (
    <Alert color="yellow" icon={<IconAlertTriangle />} role="note" title={comingPause}>
      One written trade is enough to keep it running. A test row does not count.
    </Alert>
  );
}
