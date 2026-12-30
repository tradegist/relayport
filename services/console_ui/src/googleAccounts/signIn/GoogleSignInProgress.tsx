import { Alert, Button, Group, Loader, Stack, Text } from "@mantine/core";
import { IconAlertTriangle } from "@tabler/icons-react";

import type { GoogleSignInState } from "./useGoogleSignIn";

interface GoogleSignInProgressProps {
  state: GoogleSignInState;
  /** Called by a click: it opens a window (see `useGoogleSignIn`). */
  onStartAgain: () => void;
  onCancel: () => void;
}

/** Where a sign-in at Google stands. Nothing while there is none. */
export function GoogleSignInProgress({ state, onStartAgain, onCancel }: GoogleSignInProgressProps) {
  if (state.step === "idle") return null;
  if (state.step === "failed") {
    return (
      <Alert
        color={state.isCancelledByUser ? "yellow" : "red"}
        icon={<IconAlertTriangle />}
        role="alert"
      >
        <Stack gap="sm" align="flex-start">
          <Text size="sm" style={{ overflowWrap: "anywhere" }}>
            {state.message}
          </Text>
          <Group gap="xs">
            <Button size="xs" variant="default" onClick={onStartAgain}>
              Start again
            </Button>
            <Button size="xs" variant="subtle" color="gray" onClick={onCancel}>
              Dismiss
            </Button>
          </Group>
        </Stack>
      </Alert>
    );
  }
  return (
    <Stack gap="xs" align="flex-start">
      <Group gap="xs" wrap="nowrap" role="status">
        <Loader size="xs" aria-hidden />
        <Text size="sm">
          {state.step === "opening"
            ? "Opening Google…"
            : "Finish in Google's window. If you closed it, start again."}
        </Text>
      </Group>
      {state.step === "waiting" && (
        <Group gap="xs">
          <Button size="xs" variant="default" onClick={onStartAgain}>
            Start again
          </Button>
          <Button size="xs" variant="subtle" color="gray" onClick={onCancel}>
            Cancel
          </Button>
        </Group>
      )}
    </Stack>
  );
}
