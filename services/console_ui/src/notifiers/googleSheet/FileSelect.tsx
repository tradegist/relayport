import { Button, Group, Input, Loader, Select, Stack, Text } from "@mantine/core";
import { IconFileSpreadsheet } from "@tabler/icons-react";
import type { ReactNode } from "react";

import { errorMessageWithWait, isApiError } from "../../api/client";
import type { useGoogleFiles } from "../../api/queries/googleAccounts";
import type { GoogleAccount } from "../../api/types";
import type { ChosenFile } from "./fileOptions";
import { buildFileOptions, findListedFile, toFileValue } from "./fileOptions";

/** Why files are missing from the list, one text for each reason. */
function describeMissingFiles(
  files: ReturnType<typeof useGoogleFiles>,
  endedAccounts: readonly GoogleAccount[],
): string[] {
  const listed = files.data?.accounts ?? [];
  return [
    ...(files.isError ? [errorMessageWithWait(files.error)] : []),
    ...listed.flatMap(({ email, error }) => (error === null ? [] : [`${email}: ${error}`])),
    ...endedAccounts
      .filter(({ id }) => !listed.some((item) => item.connectionId === id))
      .map(
        ({ email }) =>
          `RelayPort no longer has access to ${email}. Reconnect it on the dashboard to see its files.`,
      ),
  ];
}

interface FileSelectProps {
  files: ReturnType<typeof useGoogleFiles>;
  /** The file the form writes to. Null before one was chosen. */
  current: ChosenFile | null;
  /** The account of the current file, while it is connected. */
  account: GoogleAccount | undefined;
  /** Accounts, other than the current file's, that must be reconnected first. */
  endedAccounts: readonly GoogleAccount[];
  /** Another file is what helps now: the button stands out. */
  needsOtherFile: boolean;
  error: ReactNode;
  onChange: (file: ChosenFile) => void;
  /** Open Google's window, to give RelayPort a file that is not in the list. */
  onChooseAtGoogle: () => void;
}

/** The Google Sheet the rows go to: one RelayPort was given before, or another one. */
export function FileSelect({
  files,
  current,
  account,
  endedAccounts,
  needsOtherFile,
  error,
  onChange,
  onChooseAtGoogle,
}: FileSelectProps) {
  const accounts = files.data?.accounts ?? [];
  const options = buildFileOptions(
    accounts,
    current === null ? null : { ...current, email: account?.email },
  );
  const hasOptions = options.length > 0;
  // A refusal for a session that ended is behind the sign-in.
  const isSignedOut = isApiError(files.error) && files.error.status === 401;
  const missingFiles = isSignedOut ? [] : describeMissingFiles(files, endedAccounts);
  const canLoadAgain =
    !isSignedOut && (files.isError || accounts.some((item) => item.error !== null));
  const cutAccounts = accounts.filter((item) => !item.isComplete && item.error === null);

  const chooseButton = (
    <Button
      variant={hasOptions && !needsOtherFile ? "default" : "filled"}
      leftSection={<IconFileSpreadsheet size={16} aria-hidden />}
      onClick={onChooseAtGoogle}
      {...(hasOptions
        ? {}
        : {
            "aria-invalid": error ? true : undefined,
            "aria-describedby": "google-sheet-file-error",
          })}
    >
      {hasOptions ? "Choose another Google Sheet" : "Choose a Google Sheet"}
    </Button>
  );

  return (
    <Stack gap="xs">
      {hasOptions ? (
        <Group align="flex-end" gap="xs">
          <Select
            label="Google Sheet"
            placeholder="Choose a Google Sheet"
            required
            flex="1 1 200px"
            searchable
            // What is typed replaces the name of the chosen file, and does not follow it.
            onFocus={(event) => {
              event.currentTarget.select();
            }}
            onClick={(event) => {
              event.currentTarget.select();
            }}
            nothingFoundMessage="No file has this in its name"
            allowDeselect={false}
            data={options}
            value={current === null ? null : toFileValue(current)}
            onChange={(value) => {
              const file = findListedFile(accounts, value);
              if (file !== undefined) onChange(file);
            }}
            error={error}
            styles={{ error: { overflowWrap: "anywhere" }, option: { overflowWrap: "anywhere" } }}
          />
          {chooseButton}
        </Group>
      ) : (
        <div>
          {chooseButton}
          <Input.Error id="google-sheet-file-error" mt={4} style={{ overflowWrap: "anywhere" }}>
            {error}
          </Input.Error>
        </div>
      )}
      {account !== undefined && (
        <Text size="sm" c="dimmed" style={{ overflowWrap: "anywhere" }}>
          Google account: {account.email}
        </Text>
      )}
      {files.isLoading && (
        <Group gap="xs" role="status">
          <Loader size="xs" aria-hidden />
          <Text size="sm">Loading your Google Sheets…</Text>
        </Group>
      )}
      {missingFiles.length > 0 && (
        <Stack gap={4} role="status" align="flex-start">
          {missingFiles.map((text) => (
            <Text key={text} size="sm" c="red" style={{ overflowWrap: "anywhere" }}>
              {text}
            </Text>
          ))}
          {canLoadAgain && (
            <Button
              size="xs"
              variant="default"
              loading={files.isFetching}
              onClick={() => void files.refetch()}
            >
              Load the files again
            </Button>
          )}
        </Stack>
      )}
      {cutAccounts.map(({ connectionId, email }) => (
        <Text key={connectionId} size="sm" c="dimmed" style={{ overflowWrap: "anywhere" }}>
          {email} has more files than are listed here. Use the button to choose another one.
        </Text>
      ))}
    </Stack>
  );
}
