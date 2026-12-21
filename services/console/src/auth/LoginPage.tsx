import { Alert, Button, Center, Paper, PasswordInput, Stack, Text, Title } from "@mantine/core";
import { IconAlertCircle } from "@tabler/icons-react";
import { type SubmitEvent, useState } from "react";
import { Navigate, useLocation } from "react-router";

import { type ApiError, isApiError } from "../api/client";
import { useLogin, useSession } from "../api/queries/session";

function loginErrorMessage(error: ApiError): string {
  if (error.status === 401) return "Wrong password.";
  if (error.status === 429) {
    const minutes = error.retryAfterS === null ? null : Math.ceil(error.retryAfterS / 60);
    const wait = minutes === null ? "later" : `in ${minutes} minute${minutes === 1 ? "" : "s"}`;
    return `Too many sign-in attempts. Try again ${wait}.`;
  }
  return error.message;
}

function destinationAfterLogin(state: unknown): string {
  if (typeof state === "object" && state !== null && "from" in state) {
    const from = state.from;
    // Only an in-app path: never navigate to something a link smuggled in.
    if (typeof from === "string" && from.startsWith("/") && !from.startsWith("//")) return from;
  }
  return "/";
}

export function LoginPage() {
  const session = useSession();
  const login = useLogin();
  const location = useLocation();
  const [password, setPassword] = useState("");

  if (session.data) {
    return <Navigate to={destinationAfterLogin(location.state)} replace />;
  }

  const handleSubmit = (event: SubmitEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (password === "") return;
    login.mutate({ password });
  };

  const error = login.error;

  return (
    <Center mih="100vh" p="md">
      <Paper withBorder shadow="sm" p="xl" w="100%" maw={380}>
        <form onSubmit={handleSubmit}>
          <Stack>
            <div>
              <Title order={1} size="h3">
                RelayPort Console
              </Title>
              <Text c="dimmed" size="sm">
                Sign in with the console password.
              </Text>
            </div>
            {error !== null && (
              <Alert color="red" icon={<IconAlertCircle />}>
                {isApiError(error) ? loginErrorMessage(error) : "Sign-in failed. Reload the page."}
              </Alert>
            )}
            {/* A username lets password managers save and fill the entry. */}
            <input
              type="text"
              name="username"
              autoComplete="username"
              value="relayport"
              readOnly
              hidden
            />
            <PasswordInput
              label="Password"
              name="password"
              autoComplete="current-password"
              autoFocus
              required
              value={password}
              onChange={(event) => {
                setPassword(event.currentTarget.value);
              }}
            />
            <Button type="submit" loading={login.isPending}>
              Sign in
            </Button>
          </Stack>
        </form>
      </Paper>
    </Center>
  );
}
