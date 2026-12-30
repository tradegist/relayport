import { Alert, Button, Center, Loader, Stack } from "@mantine/core";
import { IconPlugConnectedX } from "@tabler/icons-react";
import { Activity, useState } from "react";
import { Navigate, Outlet, useLocation } from "react-router";

import { errorMessage } from "../api/client";
import { useSession } from "../api/queries/session";
import { KeepFormContext } from "./keptForm";
import { SessionEndedCover } from "./SessionEndedCover";

/**
 * Renders the routes below it only for a signed-in operator.
 *
 * When the session ends under a form that asked to be kept
 * (`useKeepFormBehindSignIn`), the routes stay in memory, hidden behind the
 * sign-in. The same user goes on with the form; for anyone else it is dropped.
 */
export function RequireSession() {
  const session = useSession();
  const location = useLocation();
  const [hasFormToKeep, setHasFormToKeep] = useState(false);
  const [lastUserId, setLastUserId] = useState<string | null>(null);
  /** Whose form waits behind the sign-in. Null while none does. */
  const [formOwnerId, setFormOwnerId] = useState<string | null>(null);

  const userId = session.data?.userId ?? null;
  if (userId !== null && userId !== lastUserId) setLastUserId(userId);
  if (session.data === null && hasFormToKeep && formOwnerId === null) setFormOwnerId(lastUserId);
  if (userId !== null && formOwnerId !== null) {
    if (userId !== formOwnerId && location.pathname !== "/") return <Navigate to="/" replace />;
    // The same user is back, or the form of the other one is gone.
    setFormOwnerId(null);
  }

  if (session.isPending) {
    return (
      <Center h="100vh">
        <Loader aria-label="Loading the console" />
      </Center>
    );
  }

  if (session.isError) {
    return (
      <Center h="100vh" p="md">
        <Stack maw={420}>
          <Alert color="red" icon={<IconPlugConnectedX />} title="Can't reach RelayPort">
            {errorMessage(session.error)}
          </Alert>
          <Button
            variant="default"
            loading={session.isFetching}
            onClick={() => void session.refetch()}
          >
            Try again
          </Button>
        </Stack>
      </Center>
    );
  }

  if (session.data === null && formOwnerId === null) {
    // Remember where the operator was going, so a deep link survives the login.
    return <Navigate to="/login" replace state={{ from: location.pathname }} />;
  }

  const isCovered = session.data === null;
  return (
    <KeepFormContext value={setHasFormToKeep}>
      {/* Hidden, it keeps its state and stops its effects: no request, no sign-in at Google. */}
      <Activity mode={isCovered ? "hidden" : "visible"}>
        <Outlet />
      </Activity>
      {isCovered && (
        <SessionEndedCover
          onDiscard={() => {
            setHasFormToKeep(false);
            setFormOwnerId(null);
          }}
        />
      )}
    </KeepFormContext>
  );
}
