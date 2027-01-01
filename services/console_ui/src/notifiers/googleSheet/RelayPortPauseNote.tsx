import { Alert, Stack, Text } from "@mantine/core";
import { IconAlertTriangle, IconPlayerPause } from "@tabler/icons-react";

import type { GoogleSheetNotifier } from "../../api/types";
import { relativeAge, useNow } from "../../components/status/Freshness";
import {
  describeTradesOfRelayPortPause,
  findComingPause,
  relayPortPauseTitle,
} from "../relayPortPause";
import { EndedProblemNote } from "./EndedProblemNote";
import type { GoogleSheetFormValues } from "./googleSheetValues";
import { TryWaitingTrades } from "./TryWaitingTrades";
import { useSheetAccess } from "./useSheetAccess";
import { useWaitingTradesTry } from "./useWaitingTradesTry";

interface RelayPortPauseNoteProps {
  notifier: GoogleSheetNotifier;
  values: GoogleSheetFormValues;
}

/**
 * Says that RelayPort paused the notifier, or is about to, and why: the last
 * problem is part of it, so that the form has one callout and not two.
 * Nothing when there is no such pause.
 */
export function RelayPortPauseNote({ notifier, values }: RelayPortPauseNoteProps) {
  const now = useNow();
  const waitingTradesTry = useWaitingTradesTry(notifier);
  // A try would fail the same way while the account or the file is refused.
  const { isUsable } = useSheetAccess(values);
  const { pausedByRelayPort: pause, waitingTradeCount, lastProblem } = notifier;
  const comingPause = findComingPause(notifier);

  if (pause === null && comingPause === null) {
    // The try that was asked for here ended the problem, and the pause with it.
    return lastProblem !== null || waitingTradesTry.outcome === null ? null : (
      <EndedProblemNote outcome={waitingTradesTry.outcome} />
    );
  }
  return (
    <Alert
      color={pause === null ? "yellow" : "red"}
      icon={pause === null ? <IconAlertTriangle /> : <IconPlayerPause />}
      role="note"
      title={pause === null ? comingPause : relayPortPauseTitle(pause)}
    >
      <Stack gap="xs" align="flex-start">
        {lastProblem !== null && (
          <Text size="sm" style={{ overflowWrap: "anywhere" }}>
            Last problem, {relativeAge(Date.parse(lastProblem.at), now)}: {lastProblem.message}
          </Text>
        )}
        <Text size="sm">
          {pause === null
            ? "One written trade is enough to keep it running. A test row does not count."
            : describeTradesOfRelayPortPause(pause, {
                waitingTradeCount,
                isProblemShown: lastProblem !== null,
              })}
        </Text>
        {lastProblem !== null && isUsable && (
          <TryWaitingTrades notifier={notifier} waitingTradesTry={waitingTradesTry} />
        )}
      </Stack>
    </Alert>
  );
}
