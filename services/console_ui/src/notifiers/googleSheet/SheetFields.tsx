import { Alert, Button, Divider, Group, Input, Stack, Text } from "@mantine/core";
import type { UseFormReturnType } from "@mantine/form";
import { IconAlertTriangle, IconFileSpreadsheet } from "@tabler/icons-react";
import { useQueryClient } from "@tanstack/react-query";
import { useState } from "react";

import { isApiError } from "../../api/client";
import {
  GOOGLE_SHEET_TABS_KEY,
  useGoogleAccounts,
  useGoogleSheetTabs,
} from "../../api/queries/googleAccounts";
import type { GoogleAccount, GoogleSignInRequest, GoogleSignInResult } from "../../api/types";
import { RepairButtons } from "../../googleAccounts/RepairButtons";
import type { AccountRepair } from "../../googleAccounts/RepairOutcome";
import { RepairOutcome } from "../../googleAccounts/RepairOutcome";
import { GoogleSignInProgress } from "../../googleAccounts/signIn/GoogleSignInProgress";
import { useGoogleSignIn } from "../../googleAccounts/signIn/useGoogleSignIn";
import type { GoogleSheetFormValues } from "./googleSheetValues";
import { TabSelect } from "./TabSelect";

/** What the sign-in under way is for. */
interface StartedSignIn {
  request: GoogleSignInRequest;
  /** Set to repair this account: the notifier keeps its file, whichever is picked. */
  repairs: GoogleAccount | null;
}

interface SheetFieldsProps {
  form: UseFormReturnType<GoogleSheetFormValues>;
}

/** The Google account, the file and the tab the rows go to. */
export function SheetFields({ form }: SheetFieldsProps) {
  const queryClient = useQueryClient();
  const { connectionId, fileId, fileName, tabId, tabName } = form.values;
  const hasFile = fileId !== "";

  const accounts = useGoogleAccounts({ paused: true });
  // While they are read again, a new or a repaired account is not known yet.
  const areAccountsKnown = accounts.data !== undefined && !accounts.isFetching;
  const account = accounts.data?.connections.find((item) => item.id === connectionId);
  const hasEnded = areAccountsKnown && account !== undefined && account.endedAt !== null;
  const isDisconnected = hasFile && areAccountsKnown && account === undefined;

  const tabs = useGoogleSheetTabs(
    { connectionId, fileId },
    {
      isEnabled: hasFile && !hasEnded && !isDisconnected && (areAccountsKnown || accounts.isError),
    },
  );

  const [started, setStarted] = useState<StartedSignIn | null>(null);
  const [repair, setRepair] = useState<AccountRepair | null>(null);

  const readTabsAgain = () => {
    void queryClient.resetQueries({ queryKey: GOOGLE_SHEET_TABS_KEY });
  };

  const takeChosenFile = ({ connection, spreadsheet }: GoogleSignInResult) => {
    if (spreadsheet === null) return;
    const isSameFile = connection.id === connectionId && spreadsheet.id === fileId;
    form.setValues({
      connectionId: connection.id,
      fileId: spreadsheet.id,
      fileName: spreadsheet.name,
      ...(isSameFile ? {} : { tabId: null, tabName: "" }),
    });
    for (const field of ["connectionId", "fileId", "tabId"] as const) form.clearFieldError(field);
    // The tabs of another file are loaded by themselves.
    if (isSameFile) readTabsAgain();
  };

  const signIn = useGoogleSignIn({
    onCompleted: (result) => {
      if (started?.repairs) {
        setRepair({ account: started.repairs, result });
        readTabsAgain();
      } else {
        takeChosenFile(result);
      }
    },
  });
  const startSignIn = (signInToStart: StartedSignIn) => {
    setRepair(null);
    setStarted(signInToStart);
    signIn.start(signInToStart.request);
  };
  const chooseFile = () => {
    startSignIn({
      // Google then proposes the account of the file first.
      request: { purpose: "choose_spreadsheet", connectionId: account?.id ?? null },
      repairs: null,
    });
  };

  // Another file is what helps when this one is gone, in the bin or read only.
  const needsOtherFile = isApiError(tabs.error) && tabs.error.status === 400;
  const accountError = form.errors.connectionId;
  const fileError = form.errors.fileId;

  return (
    <>
      <Divider label="Google Sheet" labelPosition="left" />
      <Stack gap="sm">
        <Text size="sm">
          RelayPort adds a row to the Google Sheet you choose for each trade. Google gives it access
          to read and change that whole file, and no other file in your Drive. RelayPort reads the
          file&apos;s name and its tabs, not your cells. It stores your Google account&apos;s email
          address, the names of the file and tab, and the access Google gives it, and uses them only
          for this. You can disconnect the account on the dashboard at any time.
        </Text>

        <div>
          <Group gap="sm">
            {hasFile && (
              <Text size="sm" fw={600} style={{ overflowWrap: "anywhere" }}>
                {account === undefined ? fileName : `${fileName} · ${account.email}`}
              </Text>
            )}
            <Button
              variant={hasFile && !needsOtherFile ? "default" : "filled"}
              size={hasFile ? "xs" : "sm"}
              leftSection={<IconFileSpreadsheet size={16} aria-hidden />}
              onClick={chooseFile}
              aria-invalid={fileError || accountError ? true : undefined}
              aria-describedby="google-sheet-file-error"
            >
              {hasFile ? "Choose another file" : "Choose a Google Sheet"}
            </Button>
          </Group>
          <Input.Error id="google-sheet-file-error" mt={4} style={{ overflowWrap: "anywhere" }}>
            {fileError}
            {accountError}
          </Input.Error>
        </div>

        <GoogleSignInProgress
          state={signIn.state}
          onStartAgain={() => {
            if (started !== null) startSignIn(started);
          }}
          onCancel={signIn.cancel}
        />

        {repair !== null && (
          <RepairOutcome
            repair={repair}
            onDismiss={() => {
              setRepair(null);
            }}
          />
        )}

        {isDisconnected && (
          <Alert color="red" icon={<IconAlertTriangle />} role="alert">
            This Google account is not connected. Choose the Google Sheet again.
          </Alert>
        )}

        {hasEnded && (
          <Alert color="red" icon={<IconAlertTriangle />} role="alert">
            <Stack gap="xs">
              <Text size="sm">RelayPort no longer has access to this Google account.</Text>
              {signIn.state.step === "idle" && (
                <RepairButtons
                  onRepair={(purpose) => {
                    startSignIn({
                      request: { purpose, connectionId: account.id },
                      repairs: account,
                    });
                  }}
                />
              )}
            </Stack>
          </Alert>
        )}

        {hasFile && !hasEnded && !isDisconnected && (
          <TabSelect
            tabs={tabs}
            tabId={tabId}
            tabName={tabName}
            error={form.errors.tabId}
            onChange={(tab) => {
              form.setValues({ tabId: tab.id, tabName: tab.title });
              form.clearFieldError("tabId");
            }}
          />
        )}
      </Stack>
    </>
  );
}
