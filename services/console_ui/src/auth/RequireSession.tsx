import { Alert, Button, Center, Loader, Stack } from "@mantine/core";
import { IconPlugConnectedX } from "@tabler/icons-react";
import { Navigate, Outlet, useLocation } from "react-router";

import { errorMessage } from "../api/client";
import { useSession } from "../api/queries/session";

/** Renders the routes below it only for a signed-in operator. */
export function RequireSession() {
  const session = useSession();
  const location = useLocation();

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

  if (session.data === null) {
    // Remember where the operator was going, so a deep link survives the login.
    return <Navigate to="/login" replace state={{ from: location.pathname }} />;
  }

  return <Outlet />;
}
