import { Alert, Stack, Text } from "@mantine/core";
import { IconAlertTriangle, IconPlayerPause } from "@tabler/icons-react";

import { relativeAge, useNow } from "../../components/status/Freshness";
import { EndedProblemNote } from "./EndedProblemNote";
import { ProblemText } from "./ProblemText";
import type { QueuedNotifier, QueuedNotifierTexts } from "./queuedNotifier";
import {
  describeTradesOfRelayPortPause,
  findComingPause,
  relayPortPauseTitle,
} from "./relayPortPause";
import { TryWaitingTrades } from "./TryWaitingTrades";
import { useWaitingTradesTry } from "./useWaitingTradesTry";

interface RelayPortPauseNoteProps {
  notifier: QueuedNotifier;
  texts: QueuedNotifierTexts;
  /** Whether a try can succeed as far as is known: false while the destination is refused. */
  isTryOffered: boolean;
}

/**
 * Says that RelayPort paused the notifier, or is about to, and why: the last
 * problem is part of it, so that the form has one callout and not two.
 * Nothing when there is no such pause.
 */
export function RelayPortPauseNote({ notifier, texts, isTryOffered }: RelayPortPauseNoteProps) {
  const now = useNow();
  const waitingTradesTry = useWaitingTradesTry(notifier);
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
          <ProblemText
            notifier={notifier}
            prefix={`Last problem, ${relativeAge(Date.parse(lastProblem.at), now)}: `}
            now={now}
          />
        )}
        <Text size="sm">
          {pause === null
            ? "One written trade is enough to keep it running. A test row does not count."
            : describeTradesOfRelayPortPause(pause, {
                waitingTradeCount,
                isProblemShown: lastProblem !== null,
                texts,
              })}
        </Text>
        {lastProblem !== null && isTryOffered && (
          <TryWaitingTrades notifier={notifier} waitingTradesTry={waitingTradesTry} />
        )}
      </Stack>
    </Alert>
  );
}
