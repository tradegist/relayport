import { Alert, Stack } from "@mantine/core";
import { IconAlertTriangle } from "@tabler/icons-react";

import { relativeAge, useNow } from "../../components/status/Freshness";
import { EndedProblemNote } from "./EndedProblemNote";
import { ProblemText } from "./ProblemText";
import type { QueuedNotifier } from "./queuedNotifier";
import { hasRelayPortPauseNote } from "./relayPortPause";
import { TryWaitingTrades } from "./TryWaitingTrades";
import { useWaitingTradesTry } from "./useWaitingTradesTry";

interface LastProblemProps {
  notifier: QueuedNotifier;
}

/**
 * Why the notifier's trades are not all written, and a way to have those
 * that wait tried without waiting for the next try. After such a try it says
 * what became of it. Nothing at all while nothing is wrong and nothing was
 * tried, nor while `RelayPortPauseNote` says it.
 */
export function LastProblem({ notifier }: LastProblemProps) {
  const now = useNow();
  const waitingTradesTry = useWaitingTradesTry(notifier);
  const problem = notifier.lastProblem;

  if (hasRelayPortPauseNote(notifier)) return null;
  if (problem === null) {
    return waitingTradesTry.outcome === null ? null : (
      <EndedProblemNote outcome={waitingTradesTry.outcome} />
    );
  }
  return (
    <Alert
      color="yellow"
      icon={<IconAlertTriangle />}
      role="note"
      title={`Last problem, ${relativeAge(Date.parse(problem.at), now)}`}
    >
      <Stack gap="xs" align="flex-start">
        <ProblemText notifier={notifier} now={now} />
        <TryWaitingTrades notifier={notifier} waitingTradesTry={waitingTradesTry} />
      </Stack>
    </Alert>
  );
}
