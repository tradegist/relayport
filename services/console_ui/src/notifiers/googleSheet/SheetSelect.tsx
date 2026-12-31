import { Alert, Box, Button, Group, Loader, Select, Stack, Text } from "@mantine/core";
import type { ReactNode } from "react";

import { errorMessageWithWait, isApiError } from "../../api/client";
import type { useGoogleFileSheets } from "../../api/queries/googleAccounts";
import type { GoogleFileSheet } from "../../api/types";

function describeSheet(sheet: GoogleFileSheet): string {
  if (sheet.isProtected) return `${sheet.title} (protected, you cannot edit it)`;
  return sheet.isHidden ? `${sheet.title} (hidden)` : sheet.title;
}

/** Why the saved sheet cannot be used any more. Null when it can. */
function describeLostSheet(
  sheets: readonly GoogleFileSheet[],
  sheetId: number | null,
  sheetName: string,
): string | null {
  if (sheetId === null) return null;
  const sheet = sheets.find((item) => item.id === sheetId);
  if (sheet === undefined) return `The sheet "${sheetName}" is gone. Choose another one.`;
  return sheet.isProtected
    ? `You cannot edit the sheet "${sheet.title}". Choose another one.`
    : null;
}

interface SheetSelectProps {
  sheets: ReturnType<typeof useGoogleFileSheets>;
  sheetId: number | null;
  /** The name the chosen sheet had when it was chosen. */
  sheetName: string;
  error: ReactNode;
  onChange: (sheet: GoogleFileSheet) => void;
}

/** The sheet of the chosen file the rows go to. */
export function SheetSelect({ sheets, sheetId, sheetName, error, onChange }: SheetSelectProps) {
  const reload = () => void sheets.refetch();
  if (sheets.data === undefined) {
    if (!sheets.isError || sheets.isFetching) {
      return (
        <Group gap="xs" role="status">
          <Loader size="xs" aria-hidden />
          <Text size="sm">Loading the sheets…</Text>
        </Group>
      );
    }
    // Behind the sign-in.
    if (isApiError(sheets.error) && sheets.error.status === 401) return null;
    return (
      <Alert color="red" role="alert">
        <Stack gap="sm" align="flex-start">
          <Text size="sm">{errorMessageWithWait(sheets.error)}</Text>
          <Button size="xs" variant="default" onClick={reload}>
            Try again
          </Button>
        </Stack>
      </Alert>
    );
  }

  const list = sheets.data.sheets;
  const lostSheet = describeLostSheet(list, sheetId, sheetName);
  const isListed = list.some((sheet) => sheet.id === sheetId);
  return (
    <Stack gap="xs">
      {list.every((sheet) => sheet.isProtected) && (
        <Alert color="yellow" role="status">
          This file has no sheet that can hold rows. Add one in Google Sheets, then reload the
          sheets.
        </Alert>
      )}
      <Select
        label="Sheet"
        placeholder="Choose a sheet"
        required
        allowDeselect={false}
        data={list.map((sheet) => ({
          value: String(sheet.id),
          label: describeSheet(sheet),
          disabled: sheet.isProtected,
        }))}
        value={isListed ? String(sheetId) : null}
        onChange={(value) => {
          const sheet = list.find((item) => String(item.id) === value);
          if (sheet !== undefined) onChange(sheet);
        }}
        error={error ?? lostSheet}
        styles={{ error: { overflowWrap: "anywhere" } }}
        // The button shares a row with the field only: the label is above
        // that row and an error below it, so neither moves the button.
        inputContainer={(field) => (
          <Group align="flex-start" gap="xs">
            <Box flex="1 1 200px">{field}</Box>
            <Button variant="default" loading={sheets.isFetching} onClick={reload}>
              Reload sheets
            </Button>
          </Group>
        )}
      />
      {sheets.isError && (
        <Text size="sm" c="red" role="alert">
          {errorMessageWithWait(sheets.error)}
        </Text>
      )}
      <Text size="sm" c="dimmed">
        Rows are inserted below the last row filled from column A, and what is below them moves
        down. Column A needs a header, and your code should fill it. If the sheet has a header and
        an ArrayFormula but no rows yet, fill in the first row yourself.
      </Text>
    </Stack>
  );
}
