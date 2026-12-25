import {
  Alert,
  Button,
  Center,
  Paper,
  PasswordInput,
  Stack,
  Text,
  TextInput,
  Title,
} from "@mantine/core";
import { IconAlertCircle } from "@tabler/icons-react";
import { type SubmitEvent, useState } from "react";
import { Navigate, useLocation } from "react-router";

import { type ApiError, isApiError } from "../api/client";
import { useLogin, useSession } from "../api/queries/session";

function loginErrorMessage(error: ApiError): string {
  // The server does not say which of the two is wrong, on purpose.
  if (error.status === 401) return "Wrong user name or password.";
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
  const [signInName, setSignInName] = useState("");
  const [password, setPassword] = useState("");

  if (session.data) {
    return <Navigate to={destinationAfterLogin(location.state)} replace />;
  }

  const handleSubmit = (event: SubmitEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (signInName.trim() === "" || password === "") return;
    login.mutate({ signInName: signInName.trim(), password });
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
                Sign in with your user name and password.
              </Text>
            </div>
            {error !== null && (
              <Alert color="red" icon={<IconAlertCircle />}>
                {isApiError(error) ? loginErrorMessage(error) : "Sign-in failed. Reload the page."}
              </Alert>
            )}
            <TextInput
              label="User name"
              name="username"
              autoComplete="username"
              autoCapitalize="none"
              autoCorrect="off"
              spellCheck={false}
              autoFocus
              required
              value={signInName}
              onChange={(event) => {
                setSignInName(event.currentTarget.value);
              }}
            />
            <PasswordInput
              label="Password"
              name="password"
              autoComplete="current-password"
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
