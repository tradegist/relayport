import { Alert, AppShell, Button, Container, Group, Stack, Text, Title } from "@mantine/core";
import { IconAlertTriangle, IconBug, IconLogout, IconPlugConnectedX } from "@tabler/icons-react";
import { useQueryClient } from "@tanstack/react-query";
import { Outlet, useLocation } from "react-router";

import { errorMessage } from "../api/client";
import { GOOGLE_ACCOUNTS_KEY, useGoogleAccounts } from "../api/queries/googleAccounts";
import { useNotifiers } from "../api/queries/notifiers";
import { useRelays } from "../api/queries/relays";
import { useLogout } from "../api/queries/session";
import { Freshness, relativeAge, useNow } from "../components/status/Freshness";
import { GoogleAccountsSection } from "../googleAccounts/GoogleAccountsSection";
import { useAccountRefreshOnNewProblem } from "../googleAccounts/useAccountRefreshOnNewProblem";
import { NotifiersSection } from "../notifiers/NotifiersSection";

function StaleBanner({ updatedAt }: { updatedAt: number }) {
  const now = useNow();
  return (
    <Alert color="red" icon={<IconPlugConnectedX />} title="Can't reach RelayPort">
      What you see was loaded {relativeAge(updatedAt, now)} and may be out of date. The console
      keeps retrying.
    </Alert>
  );
}

/**
 * The single dashboard page. Phase 1 holds the notifiers only; later phases
 * add status, alerts and trades above them.
 */
export function DashboardPage() {
  const location = useLocation();
  // A drawer route is open: stop refreshing so a refetch cannot move the
  // data under the form the operator is filling in.
  const formOpen = location.pathname !== "/";

  const notifiers = useNotifiers({ paused: formOpen });
  const relays = useRelays();
  // Read here too: a notifier's row says when its account is no longer usable.
  const googleAccounts = useGoogleAccounts({ paused: formOpen });
  useAccountRefreshOnNewProblem(notifiers.data?.notifiers, { paused: formOpen });
  const logout = useLogout();
  const queryClient = useQueryClient();

  // Two failed fetches in a row (the query retries once) while older data is
  // still on screen: say so, since that data can no longer be trusted.
  const isStale = notifiers.isError && notifiers.data !== undefined;

  const refresh = () => {
    void notifiers.refetch();
    void relays.refetch();
    void queryClient.invalidateQueries({ queryKey: GOOGLE_ACCOUNTS_KEY });
  };

  return (
    <AppShell header={{ height: 56 }} padding="md">
      <AppShell.Header>
        <Container size="lg" h="100%">
          <Group h="100%" justify="space-between" wrap="nowrap">
            <Title order={1} size="h4">
              RelayPort
            </Title>
            <Group gap="sm" wrap="nowrap">
              <Freshness
                updatedAt={notifiers.dataUpdatedAt}
                isFetching={notifiers.isFetching}
                onRefresh={refresh}
              />
              <Button
                variant="default"
                size="xs"
                leftSection={<IconLogout size={16} />}
                loading={logout.isPending}
                onClick={() => {
                  logout.mutate();
                }}
              >
                Log out
              </Button>
            </Group>
          </Group>
        </Container>
      </AppShell.Header>

      <AppShell.Main>
        <Container size="lg" px={0}>
          <Stack gap="md">
            {logout.isError && (
              <Alert
                color="red"
                icon={<IconAlertTriangle />}
                title="Could not log out"
                withCloseButton
                closeButtonLabel="Dismiss"
                onClose={() => {
                  logout.reset();
                }}
              >
                You are still signed in. {errorMessage(logout.error)}
              </Alert>
            )}
            {isStale && <StaleBanner updatedAt={notifiers.dataUpdatedAt} />}
            {notifiers.data?.debugOverrideActive === true && (
              <Alert color="yellow" icon={<IconBug />} title="Debug mode is on" role="note">
                <Text size="sm">
                  <code>DEBUG_WEBHOOK_PATH</code> is set on the server, so every delivery goes to
                  the debug inbox instead of the destinations shown below.
                </Text>
              </Alert>
            )}
            <NotifiersSection
              notifiers={notifiers}
              relays={relays.data?.relays ?? null}
              googleAccounts={
                // After a failed read, what is on screen may no longer be true.
                googleAccounts.isError ? null : (googleAccounts.data?.connections ?? null)
              }
              isStale={isStale}
            />
            <GoogleAccountsSection paused={formOpen} />
          </Stack>
        </Container>
      </AppShell.Main>

      {/* The drawer routes render here, over the dashboard. */}
      <Outlet />
    </AppShell>
  );
}
