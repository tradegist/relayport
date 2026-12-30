import { Alert, Button, Center, Group, Loader, Paper, Stack, Text, Title } from "@mantine/core";
import { IconAlertTriangle, IconCircleCheck, IconInfoCircle } from "@tabler/icons-react";
import { useEffect, useSyncExternalStore } from "react";
import { Link } from "react-router";

import type { ReturnVisit, ReturnVisitState } from "./returnVisit";

interface Outcome {
  color: "green" | "yellow" | "red";
  text: string;
}

function describeOutcome({
  end,
  isReceived,
}: Extract<ReturnVisitState, { step: "ended" }>): Outcome {
  switch (end.kind) {
    case "completed":
      return isReceived === false
        ? {
            color: "yellow",
            text:
              "Your Google account is connected, but the form that asked for it is no longer " +
              "open. Open it again and choose the sheet there.",
          }
        : { color: "green", text: "Done. You can close this window." };
    case "cancelled":
      return {
        color: "yellow",
        text: "You cancelled at Google. Nothing was changed. You can close this window.",
      };
    case "failedAtGoogle":
      return {
        color: "red",
        text: "Google reported a problem. Nothing was changed. Start again from RelayPort.",
      };
    case "sessionEnded":
      return {
        color: "red",
        text: "Your session ended. Go back to RelayPort, sign in and choose the sheet again.",
      };
    case "refused":
      return { color: "red", text: end.message };
  }
}

const OUTCOME_ICONS: Record<Outcome["color"], typeof IconCircleCheck> = {
  green: IconCircleCheck,
  yellow: IconInfoCircle,
  red: IconAlertTriangle,
};

function OutcomeAlert({ color, text }: Outcome) {
  const Icon = OUTCOME_ICONS[color];
  return (
    <Alert color={color} icon={<Icon />} role="status">
      <Text size="sm" style={{ overflowWrap: "anywhere" }}>
        {text}
      </Text>
    </Alert>
  );
}

const EMPTY: ReturnVisitState = { step: "empty" };
const EMPTY_VISIT: ReturnVisit = { getState: () => EMPTY, subscribe: () => () => undefined };

/**
 * The page Google sends people back to, in the window that the console opened.
 *
 * It only shows how the visit goes: `main.tsx` started it. It needs no session,
 * so it is outside `RequireSession`: one that ended is one of the outcomes.
 */
export function GoogleReturnPage({ visit }: { visit: ReturnVisit | null }) {
  const { subscribe, getState } = visit ?? EMPTY_VISIT;
  const state = useSyncExternalStore(subscribe, getState);

  const isReceived = state.step === "ended" && state.isReceived === true;
  useEffect(() => {
    // The page that asked for the sign-in shows its end. A browser that does
    // not let this window close itself leaves the text below.
    if (isReceived) window.close();
  }, [isReceived]);

  return (
    <Center mih="100vh" p="md">
      <Paper withBorder shadow="sm" p="xl" w="100%" maw={440}>
        <Stack>
          <Title order={1} size="h3">
            RelayPort Console
          </Title>
          {state.step === "finishing" && (
            <Group gap="sm" wrap="nowrap" role="status">
              <Loader size="sm" aria-hidden />
              <Text size="sm">Connecting your Google account…</Text>
            </Group>
          )}
          {state.step === "ended" && <OutcomeAlert {...describeOutcome(state)} />}
          {state.step === "empty" && (
            <>
              <Text size="sm">
                There is nothing to finish here. This page is only used when Google sends you back.
              </Text>
              <Button component={Link} to="/" variant="default">
                Go to the console
              </Button>
            </>
          )}
        </Stack>
      </Paper>
    </Center>
  );
}
