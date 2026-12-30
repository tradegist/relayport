import { Alert, Anchor, List, Stack, Text } from "@mantine/core";
import { IconAlertTriangle, IconCircleCheck } from "@tabler/icons-react";
import { Link } from "react-router";

import type { GoogleAccount, GoogleSignInResult } from "../api/types";

/** A sign-in that was meant to repair *account*, and what came of it. */
export interface AccountRepair {
  account: GoogleAccount;
  result: GoogleSignInResult;
}

interface RepairOutcomeProps {
  repair: AccountRepair;
  onDismiss: () => void;
}

/** Whether the account works again, and which of its files still need the user. */
export function RepairOutcome({ repair: { account, result }, onDismiss }: RepairOutcomeProps) {
  const dismissal = { withCloseButton: true, closeButtonLabel: "Dismiss", onClose: onDismiss };

  // Choosing a file works with any Google account, so the user can pick another.
  if (result.connection.id !== account.id) {
    return (
      <Alert
        {...dismissal}
        color="red"
        icon={<IconAlertTriangle />}
        role="status"
        title="You chose another Google account"
      >
        <Text size="sm" style={{ overflowWrap: "anywhere" }}>
          {result.connection.email} is connected now. RelayPort still has no access to{" "}
          {account.email}. Try again and choose that account at Google.
        </Text>
      </Alert>
    );
  }
  const { fileProblems } = result;
  if (fileProblems.length === 0) {
    return (
      <Alert
        {...dismissal}
        color="green"
        icon={<IconCircleCheck />}
        role="status"
        title={`${result.connection.email} is connected again`}
        styles={{ title: { overflowWrap: "anywhere" } }}
      >
        <Text size="sm">
          Trades that waited are tried again now. Those of a paused notifier keep waiting until you
          turn it on or their time is up.
        </Text>
      </Alert>
    );
  }
  return (
    <Alert
      {...dismissal}
      color="yellow"
      icon={<IconAlertTriangle />}
      role="status"
      title={`${result.connection.email} is connected again, but look at these warnings`}
      styles={{ title: { overflowWrap: "anywhere" } }}
    >
      <List size="sm">
        {fileProblems.map((problem) => (
          <List.Item key={problem.notifierId} style={{ overflowWrap: "anywhere" }}>
            <Stack gap={2}>
              <Anchor
                component={Link}
                to={`/notifiers/${encodeURIComponent(problem.notifierId)}`}
                size="sm"
                fw={600}
                // The colour of a link is hard to read on this background.
                c="inherit"
                underline="always"
              >
                {problem.notifierName}
              </Anchor>
              <Text size="sm">{problem.message}</Text>
            </Stack>
          </List.Item>
        ))}
      </List>
    </Alert>
  );
}
