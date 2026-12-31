import { Alert, Input, Stack, Text } from "@mantine/core";
import type { UseFormReturnType } from "@mantine/form";
import { IconAlertTriangle } from "@tabler/icons-react";
import { useQueryClient } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { useEffect, useId, useState } from "react";

import { isApiError } from "../../api/client";
import {
  GOOGLE_FILE_SHEETS_KEY,
  useGoogleAccounts,
  useGoogleFiles,
  useGoogleFileSheets,
} from "../../api/queries/googleAccounts";
import { NOTIFIERS_KEY } from "../../api/queries/notifiers";
import type { GoogleAccount, GoogleSignInRequest, GoogleSignInResult } from "../../api/types";
import { FormSectionTitle } from "../../components/form/FormSectionTitle";
import { RepairButtons } from "../../googleAccounts/RepairButtons";
import type { AccountRepair } from "../../googleAccounts/RepairOutcome";
import { RepairOutcome } from "../../googleAccounts/RepairOutcome";
import { GoogleSignInProgress } from "../../googleAccounts/signIn/GoogleSignInProgress";
import { useGoogleSignIn } from "../../googleAccounts/signIn/useGoogleSignIn";
import type { TestDeliveryParts } from "../NotifierForm";
import type { ChosenFile } from "./fileOptions";
import { FileSelect } from "./FileSelect";
import type { GoogleSheetFormValues } from "./googleSheetValues";
import classes from "./SheetFields.module.css";
import { SheetSelect } from "./SheetSelect";

/** What the sign-in under way is for. */
interface StartedSignIn {
  request: GoogleSignInRequest;
  /** Set to repair this account: the notifier keeps its file, whichever is picked. */
  repairs: GoogleAccount | null;
}

interface SheetFieldsProps {
  form: UseFormReturnType<GoogleSheetFormValues>;
  test: TestDeliveryParts;
  /**
   * What the queue says of this notifier's trades: what last kept them from
   * being written, and the limit they wait for, if any. Both are left out
   * while the fields find themselves that the account or the file cannot be
   * used. The fields then say what is wrong now: a new try would fail the same
   * way, and a wait that says "nothing is wrong" would not be true. Left out
   * too until that is known, so that neither shows and then goes.
   */
  queueNotes: ReactNode;
}

/** The Google account, the file and the sheet the rows go to, and the test of all three. */
export function SheetFields({ form, test, queueNotes }: SheetFieldsProps) {
  const queryClient = useQueryClient();
  const testLabelId = useId();
  const { connectionId, fileId, fileName, sheetId, sheetName } = form.values;
  const hasFile = fileId !== "";

  const accounts = useGoogleAccounts({ paused: true });
  // While they are read again, a new or a repaired account is not known yet.
  const areAccountsKnown = accounts.data !== undefined && !accounts.isFetching;
  const account = accounts.data?.connections.find((item) => item.id === connectionId);
  const hasEnded = areAccountsKnown && account !== undefined && account.endedAt !== null;
  const isDisconnected = hasFile && areAccountsKnown && account === undefined;

  const connections = accounts.data?.connections ?? [];
  const endedAccounts = connections.filter((item) => item.endedAt !== null);
  const files = useGoogleFiles({
    isEnabled: accounts.isError || connections.length > endedAccounts.length,
  });
  const sheets = useGoogleFileSheets(
    { connectionId, fileId },
    {
      isEnabled: hasFile && !hasEnded && !isDisconnected && (areAccountsKnown || accounts.isError),
    },
  );

  // The chosen sheet can be gone or protected by now: there is then nothing to test.
  const chosenSheet = sheets.data?.sheets.find((item) => item.id === sheetId);
  const hasUsableSheet = chosenSheet !== undefined && !chosenSheet.isProtected;

  // The file or the sheet was renamed at Google. The relay stored the new
  // names when it read the sheets, so the list behind the form is read again.
  const areNamesOutOfDate =
    sheets.data !== undefined &&
    (sheets.data.spreadsheet.name !== fileName ||
      (chosenSheet !== undefined && chosenSheet.title !== sheetName));
  useEffect(() => {
    if (areNamesOutOfDate) void queryClient.invalidateQueries({ queryKey: NOTIFIERS_KEY });
  }, [areNamesOutOfDate, queryClient]);

  const [started, setStarted] = useState<StartedSignIn | null>(null);
  const [repair, setRepair] = useState<AccountRepair | null>(null);

  const readSheetsAgain = () => {
    void queryClient.resetQueries({ queryKey: GOOGLE_FILE_SHEETS_KEY });
  };

  /** Returns whether it is the file the form already had. */
  const takeFile = (file: ChosenFile): boolean => {
    const isSameFile = file.connectionId === connectionId && file.fileId === fileId;
    // The sheets of another file are loaded by themselves.
    form.setValues({ ...file, ...(isSameFile ? {} : { sheetId: null, sheetName: "" }) });
    for (const field of ["connectionId", "fileId", "sheetId"] as const) form.clearFieldError(field);
    return isSameFile;
  };

  const takeFileOfSignIn = ({ connection, spreadsheet }: GoogleSignInResult) => {
    if (spreadsheet === null) return;
    const isSameFile = takeFile({
      connectionId: connection.id,
      fileId: spreadsheet.id,
      fileName: spreadsheet.name,
    });
    if (isSameFile) readSheetsAgain();
  };

  const signIn = useGoogleSignIn({
    onCompleted: (result) => {
      if (started?.repairs) {
        setRepair({ account: started.repairs, result });
        readSheetsAgain();
      } else {
        takeFileOfSignIn(result);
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
  const needsOtherFile = isApiError(sheets.error) && sheets.error.status === 400;
  const accountError = form.errors.connectionId;
  const fileError = form.errors.fileId;

  // The file was read just now, or Google could not be asked about it.
  const isFileCheckOver = sheets.data !== undefined || (sheets.isError && !needsOtherFile);
  const showsQueueNotes = !isDisconnected && !hasEnded && isFileCheckOver;

  return (
    <>
      {showsQueueNotes && queueNotes}
      <FormSectionTitle>Google Sheet</FormSectionTitle>
      <Stack gap="sm">
        <Text size="sm">
          Google lets RelayPort read and change the whole of each file you choose in its window, and
          no other file. RelayPort only adds rows, and reads the names of these files and of their
          sheets, not your cells. Your Google email address, the names of the file and sheet you
          choose, and the access Google gives are stored encrypted (AES-256) and used only for this.
          Google gives this access to the account: someone else who connects the same Google account
          to this RelayPort finds these files too. You can disconnect the account on the dashboard
          at any time.
        </Text>

        <FileSelect
          files={files}
          current={hasFile ? { connectionId, fileId, fileName } : null}
          account={account}
          endedAccounts={endedAccounts.filter((item) => item.id !== connectionId)}
          needsOtherFile={needsOtherFile}
          error={fileError ?? accountError}
          onChange={takeFile}
          onChooseAtGoogle={chooseFile}
        />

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
          <div className={classes.sheetAndTest}>
            <SheetSelect
              sheets={sheets}
              sheetId={sheetId}
              sheetName={sheetName}
              error={form.errors.sheetId}
              onChange={(sheet) => {
                form.setValues({ sheetId: sheet.id, sheetName: sheet.title });
                form.clearFieldError("sheetId");
              }}
            />
            {hasUsableSheet && (
              <Stack gap="xs" role="group" aria-labelledby={testLabelId}>
                <div>
                  <Input.Label id={testLabelId} labelElement="div">
                    Test connection
                  </Input.Label>
                  {test.button}
                </div>
                {test.description}
                {test.result}
              </Stack>
            )}
          </div>
        )}
      </Stack>
    </>
  );
}
