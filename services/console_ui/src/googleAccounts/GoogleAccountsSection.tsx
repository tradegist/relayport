import { Alert, Button, Group, Paper, Stack, Text, Title } from "@mantine/core";
import { IconAlertTriangle, IconCircleCheck } from "@tabler/icons-react";
import { useQueryClient } from "@tanstack/react-query";
import { useState } from "react";

import { errorMessage } from "../api/client";
import { useDisconnectGoogleAccount, useGoogleAccounts } from "../api/queries/googleAccounts";
import { NOTIFIERS_KEY } from "../api/queries/notifiers";
import type { GoogleAccount, GoogleSignInRequest } from "../api/types";
import { DisconnectAccountModal } from "./DisconnectAccountModal";
import type { AccountRepair } from "./RepairOutcome";
import { RepairOutcome } from "./RepairOutcome";
import { GoogleSignInProgress } from "./signIn/GoogleSignInProgress";
import type { GoogleSignInState } from "./signIn/useGoogleSignIn";
import { useGoogleSignIn } from "./signIn/useGoogleSignIn";

function describeUse(account: GoogleAccount): string {
  if (account.notifiers.length === 0) return "Not used by any notifier";
  return `Used by: ${account.notifiers.map((notifier) => notifier.name).join(", ")}`;
}

function AccessState({ hasEnded }: { hasEnded: boolean }) {
  return hasEnded ? (
    <Group gap={6} wrap="nowrap" c="red">
      <IconAlertTriangle size={16} aria-hidden />
      <Text size="sm">Access ended</Text>
    </Group>
  ) : (
    <Group gap={6} wrap="nowrap" c="green">
      <IconCircleCheck size={16} aria-hidden />
      <Text size="sm">Connected</Text>
    </Group>
  );
}

interface AccountCardProps {
  account: GoogleAccount;
  /** Idle unless the sign-in under way is for this account. */
  signIn: GoogleSignInState;
  onRepair: (purpose: GoogleSignInRequest["purpose"]) => void;
  onStartAgain: () => void;
  onCancel: () => void;
  onDisconnect: () => void;
}

function AccountCard({
  account,
  signIn,
  onRepair,
  onStartAgain,
  onCancel,
  onDisconnect,
}: AccountCardProps) {
  const hasEnded = account.endedAt !== null;
  return (
    <Paper withBorder p="sm" component="article" aria-label={account.email}>
      <Stack gap="xs">
        <Group justify="space-between" align="flex-start">
          <Stack gap={2} style={{ minWidth: 0, flex: "1 1 240px" }}>
            <Text fw={600} style={{ overflowWrap: "anywhere" }}>
              {account.email}
            </Text>
            <AccessState hasEnded={hasEnded} />
            <Text size="sm" c="dimmed" style={{ overflowWrap: "anywhere" }}>
              {describeUse(account)}
            </Text>
          </Stack>
          <Button
            size="xs"
            variant="subtle"
            color="red"
            aria-label={`Disconnect ${account.email}`}
            onClick={onDisconnect}
          >
            Disconnect
          </Button>
        </Group>
        {hasEnded && (
          <Stack gap="xs">
            <Text size="sm">
              RelayPort no longer has access to this Google account.
              {account.notifiers.length > 0 &&
                " New trades wait for as long as each notifier keeps them."}
            </Text>
            {signIn.step === "idle" && (
              <>
                <Group gap="xs">
                  <Button
                    size="xs"
                    onClick={() => {
                      onRepair("reconnect");
                    }}
                  >
                    Reconnect Google
                  </Button>
                  <Button
                    size="xs"
                    variant="default"
                    onClick={() => {
                      onRepair("choose_spreadsheet");
                    }}
                  >
                    Choose any Google Sheet
                  </Button>
                </Group>
                <Text size="xs" c="dimmed">
                  If none of your files are listed at Google, choose any Google Sheet with the same
                  account. This repairs the access too, and your notifiers keep their own files.
                </Text>
              </>
            )}
          </Stack>
        )}
        <GoogleSignInProgress state={signIn} onStartAgain={onStartAgain} onCancel={onCancel} />
      </Stack>
    </Paper>
  );
}

interface GoogleAccountsSectionProps {
  /** A form is open over the dashboard: nothing is refreshed under it. */
  paused: boolean;
}

/**
 * The Google accounts the user connected, and what each needs. Nothing at all
 * until there is one: an account is connected from the form of a notifier.
 */
export function GoogleAccountsSection({ paused }: GoogleAccountsSectionProps) {
  const queryClient = useQueryClient();
  const accounts = useGoogleAccounts({ paused });
  const disconnect = useDisconnectGoogleAccount();
  const [accountToDisconnect, setAccountToDisconnect] = useState<GoogleAccount | null>(null);
  // One sign-in at a time: another one takes its place.
  const [started, setStarted] = useState<{
    account: GoogleAccount;
    request: GoogleSignInRequest;
  } | null>(null);
  const [repair, setRepair] = useState<AccountRepair | null>(null);

  const signIn = useGoogleSignIn({
    onCompleted: (result) => {
      if (started !== null) setRepair({ account: started.account, result });
      // What last went wrong with the notifiers may be over.
      void queryClient.invalidateQueries({ queryKey: NOTIFIERS_KEY });
    },
  });
  const startSignIn = (account: GoogleAccount, request: GoogleSignInRequest) => {
    setRepair(null);
    setStarted({ account, request });
    signIn.start(request);
  };

  const list = accounts.data?.connections ?? [];
  if (list.length === 0 && !accounts.isError) return null;

  return (
    <Paper withBorder p="md" component="section" aria-labelledby="google-accounts-title">
      <Stack gap="md">
        <Title order={2} size="h4" id="google-accounts-title">
          Google accounts
        </Title>

        {accounts.isError && (
          <Alert
            color="red"
            title={
              accounts.data === undefined
                ? "Could not load your Google accounts"
                : "Could not refresh your Google accounts"
            }
          >
            <Stack gap="sm" align="flex-start">
              <Text size="sm">{errorMessage(accounts.error)}</Text>
              <Button
                variant="default"
                size="xs"
                loading={accounts.isFetching}
                onClick={() => void accounts.refetch()}
              >
                Try again
              </Button>
            </Stack>
          </Alert>
        )}

        {repair !== null && (
          <RepairOutcome
            repair={repair}
            onDismiss={() => {
              setRepair(null);
            }}
          />
        )}

        {/* Dimmed while out of date: an access may have ended since. */}
        <Stack gap="sm" style={{ opacity: accounts.isError ? 0.55 : 1 }}>
          {list.map((account) => (
            <AccountCard
              key={account.id}
              account={account}
              signIn={started?.account.id === account.id ? signIn.state : { step: "idle" }}
              onRepair={(purpose) => {
                startSignIn(account, { purpose, connectionId: account.id });
              }}
              onStartAgain={() => {
                if (started !== null) startSignIn(started.account, started.request);
              }}
              onCancel={signIn.cancel}
              onDisconnect={() => {
                disconnect.reset();
                setAccountToDisconnect(account);
              }}
            />
          ))}
        </Stack>
      </Stack>

      {accountToDisconnect !== null && (
        <DisconnectAccountModal
          account={accountToDisconnect}
          isPending={disconnect.isPending}
          error={
            disconnect.isError
              ? `Could not disconnect ${accountToDisconnect.email}: ${errorMessage(disconnect.error)}`
              : null
          }
          onConfirm={() => {
            disconnect.mutate(accountToDisconnect.id, {
              onSuccess: () => {
                setAccountToDisconnect(null);
              },
            });
          }}
          onClose={() => {
            setAccountToDisconnect(null);
          }}
        />
      )}
    </Paper>
  );
}
