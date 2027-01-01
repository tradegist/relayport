import { Alert, Stack, Text } from "@mantine/core";
import { IconAlertTriangle } from "@tabler/icons-react";

import type { GoogleSheetNotifier } from "../../api/types";
import { relativeAge, useNow } from "../../components/status/Freshness";
import { hasRelayPortPauseNote } from "../relayPortPause";
import { EndedProblemNote } from "./EndedProblemNote";
import { TryWaitingTrades } from "./TryWaitingTrades";
import { useWaitingTradesTry } from "./useWaitingTradesTry";

interface LastProblemProps {
  notifier: GoogleSheetNotifier;
}

/**
 * Why the notifier's trades are not all in the sheet, and a way to have those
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
        <Text size="sm" style={{ overflowWrap: "anywhere" }}>
          {problem.message}
        </Text>
        <TryWaitingTrades notifier={notifier} waitingTradesTry={waitingTradesTry} />
      </Stack>
    </Alert>
  );
}
