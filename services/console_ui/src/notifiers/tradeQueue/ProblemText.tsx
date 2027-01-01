import { Text } from "@mantine/core";

import { endWithDot } from "../format";
import { LastCodeErrorLink } from "../sandboxCode/LastCodeErrorLink";
import type { QueuedNotifier } from "./queuedNotifier";

interface ProblemTextProps {
  notifier: QueuedNotifier;
  /** Said before the problem, such as when it happened. */
  prefix?: string;
  now: number;
}

/** The last problem of a notifier in one line, with a link to the last error of its code. */
export function ProblemText({ notifier, prefix = "", now }: ProblemTextProps) {
  const { lastProblem, lastCodeError } = notifier;
  if (lastProblem === null) return null;
  return (
    <Text size="sm" style={{ overflowWrap: "anywhere" }}>
      {prefix}
      {endWithDot(lastProblem.message)}
      {lastCodeError !== null && (
        <>
          {" "}
          <LastCodeErrorLink error={lastCodeError} now={now} />
        </>
      )}
    </Text>
  );
}
