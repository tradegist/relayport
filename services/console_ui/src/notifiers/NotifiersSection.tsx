import { Alert, Button, Group, Paper, Skeleton, Stack, Text, Title } from "@mantine/core";
import { IconAlertTriangle, IconPlus } from "@tabler/icons-react";
import type { UseQueryResult } from "@tanstack/react-query";
import { Link } from "react-router";

import { errorMessage } from "../api/client";
import type { GoogleAccount, Notifier, NotifierListResponse, RelaySummary } from "../api/types";
import {
  describeRelaysWithoutNotifier,
  findRelaysWithoutNotifier,
  summariseRelaysWithoutNotifier,
} from "./relaysWithoutNotifier";
import { NotifierList } from "./NotifierList";
import { useNotifierActions } from "./useNotifierActions";

function summary(notifiers: readonly Notifier[]): string {
  const paused = notifiers.filter((notifier) => !notifier.enabled).length;
  const configured = `${notifiers.length} configured`;
  return paused === 0 ? configured : `${configured} · ${paused} paused`;
}

function AddButton() {
  return (
    <Button component={Link} to="/notifiers/new" leftSection={<IconPlus size={16} />}>
      Add notifier
    </Button>
  );
}

interface NotifiersSectionProps {
  notifiers: UseQueryResult<NotifierListResponse>;
  /** Relays the instance runs; null while that is not known. */
  relays: readonly RelaySummary[] | null;
  /** The Google accounts the user connected; null while they are not known. */
  googleAccounts: readonly GoogleAccount[] | null;
  /** The list on screen may be out of date (see DashboardPage). */
  isStale: boolean;
}

export function NotifiersSection({
  notifiers,
  relays,
  googleAccounts,
  isStale,
}: NotifiersSectionProps) {
  const list = notifiers.data?.notifiers ?? [];
  const actions = useNotifierActions({ notifiers: list, relays });

  if (notifiers.data === undefined) {
    return (
      <Stack gap="md">
        <Title order={2} size="h4">
          Notifiers
        </Title>
        {notifiers.isError ? (
          <Alert color="red" title="Could not load the notifiers">
            <Stack gap="sm" align="flex-start">
              <Text size="sm">{errorMessage(notifiers.error)}</Text>
              <Button
                variant="default"
                size="xs"
                loading={notifiers.isFetching}
                onClick={() => void notifiers.refetch()}
              >
                Try again
              </Button>
            </Stack>
          </Alert>
        ) : (
          <Stack gap="xs" aria-busy="true" aria-label="Loading notifiers">
            <Skeleton height={44} />
            <Skeleton height={44} />
          </Stack>
        )}
      </Stack>
    );
  }

  const withoutNotifier = findRelaysWithoutNotifier(relays ?? [], list);

  return (
    <Stack gap="md">
      <Paper withBorder p="md">
        <Text size="xs" tt="uppercase" fw={700} c="dimmed">
          Notifiers
        </Text>
        <Text size="xl" fw={600}>
          {summary(list)}
        </Text>
      </Paper>

      {/* With no notifier at all, the empty state below says the same thing. */}
      {withoutNotifier.kind !== "none" && list.length > 0 && (
        <Alert
          color="red"
          icon={<IconAlertTriangle />}
          title={summariseRelaysWithoutNotifier(withoutNotifier, "now")}
        >
          {describeRelaysWithoutNotifier(withoutNotifier, "now")}
        </Alert>
      )}

      {actions.inlineError !== null && (
        <Alert color="red" withCloseButton onClose={actions.clearInlineError}>
          {actions.inlineError}
        </Alert>
      )}

      <Paper withBorder p="md">
        <Stack gap="md">
          <Group justify="space-between">
            <Title order={2} size="h4">
              Notifiers
            </Title>
            {list.length > 0 && <AddButton />}
          </Group>

          {list.length === 0 ? (
            <Stack align="center" gap="sm" py="xl">
              <Text fw={600}>No notifiers yet</Text>
              <Text size="sm" c="dimmed" ta="center" maw={460}>
                Trades are received and marked as processed, but they are not sent anywhere. Add a
                notifier to start delivering them.
              </Text>
              <AddButton />
            </Stack>
          ) : (
            // Dimmed while stale: the states shown may no longer be true.
            <div style={{ opacity: isStale ? 0.55 : 1 }}>
              <NotifierList
                notifiers={list}
                relays={relays ?? []}
                deliverySummaries={notifiers.data.deliverySummaries}
                googleAccounts={googleAccounts}
                busyId={actions.busyId}
                onToggle={actions.toggle}
                onDelete={actions.requestDelete}
              />
            </div>
          )}
        </Stack>
      </Paper>

      {actions.modals}
    </Stack>
  );
}
