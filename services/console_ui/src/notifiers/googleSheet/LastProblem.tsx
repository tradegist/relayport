import { Alert, Button, Stack, Text } from "@mantine/core";
import { IconAlertTriangle, IconCircleCheck, IconInfoCircle } from "@tabler/icons-react";
import { useState } from "react";

import { errorMessageWithWait } from "../../api/client";
import { useTryWaitingTrades } from "../../api/queries/notifiers";
import type { GoogleSheetNotifier } from "../../api/types";
import { relativeAge, useNow } from "../../components/status/Freshness";
import { describeTryOutcome, findTryOutcome } from "./waitingTrades";

/** A try the user asked for, with the notifier before it and as the answer gave it. */
interface AnsweredTry {
  before: GoogleSheetNotifier;
  after: GoogleSheetNotifier;
}

interface LastProblemProps {
  notifier: GoogleSheetNotifier;
}

/**
 * Why the notifier's trades are not all in the sheet, and a way to have those
 * that wait tried without waiting for the next try. After such a try it says
 * what became of it. Nothing at all while nothing is wrong and nothing was tried.
 */
export function LastProblem({ notifier }: LastProblemProps) {
  const now = useNow();
  const tryWaitingTrades = useTryWaitingTrades();
  const [answeredTry, setAnsweredTry] = useState<AnsweredTry | null>(null);
  const problem = notifier.lastProblem;

  if (problem === null) {
    // Said only to who has just asked for the try that ended the problem.
    if (answeredTry === null) return null;
    const outcome = findTryOutcome(answeredTry.before, notifier);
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

  // Not while it is off: nothing is written then. When the number is not
  // known, the server answers.
  const canTryNow = notifier.enabled && notifier.waitingTradeCount !== 0;
  // The answer is about this problem only while nothing newer is on screen.
  const outcome =
    answeredTry !== null && answeredTry.after.lastProblem?.at === problem.at
      ? findTryOutcome(answeredTry.before, answeredTry.after)
      : null;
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
        {canTryNow && (
          <>
            <Button
              size="xs"
              variant="default"
              loading={tryWaitingTrades.isPending}
              onClick={() => {
                setAnsweredTry(null);
                tryWaitingTrades.mutate(notifier.id, {
                  onSuccess: (after) => {
                    if (after.type === "google_sheet") setAnsweredTry({ before: notifier, after });
                  },
                });
              }}
            >
              Try again now
            </Button>
            <Text size="xs" c="dimmed">
              {tryWaitingTrades.isPending
                ? "Trying. This can take up to 10 seconds."
                : "Tries the trades that wait, with this notifier as it is saved."}
            </Text>
          </>
        )}
        {outcome !== null && !tryWaitingTrades.isPending && (
          <Text size="sm" role="status">
            {describeTryOutcome(outcome)}
          </Text>
        )}
        {tryWaitingTrades.isError && (
          <Text size="sm" c="red" role="alert">
            {errorMessageWithWait(tryWaitingTrades.error)}
          </Text>
        )}
      </Stack>
    </Alert>
  );
}
