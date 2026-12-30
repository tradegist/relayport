import { Alert, Text } from "@mantine/core";
import { IconAlertTriangle } from "@tabler/icons-react";
import { useQueryClient } from "@tanstack/react-query";
import { useState } from "react";

import { errorMessageWithWait, isApiError } from "../../api/client";
import { GOOGLE_ACCOUNTS_KEY } from "../../api/queries/googleAccounts";
import type { GoogleSheetNotifier } from "../../api/types";
import { relativeAge, useNow } from "../../components/status/Freshness";
import type { NotifierFormProps } from "../NotifierForm";
import { NotifierForm } from "../NotifierForm";
import { ColumnsFields } from "./ColumnsFields";
import {
  emptyGoogleSheetValues,
  GOOGLE_SHEET_SERVER_FIELDS,
  googleSheetValuesFromNotifier,
  toGoogleSheetCreatePayload,
  toGoogleSheetPatchPayload,
  validateGoogleSheetValues,
} from "./googleSheetValues";
import { KeepUnsentDaysField } from "./KeepUnsentDaysField";
import { SheetFields } from "./SheetFields";

/** Why the notifier's trades are not all in the sheet. */
function LastProblem({ problem }: { problem: NonNullable<GoogleSheetNotifier["lastProblem"]> }) {
  const now = useNow();
  return (
    <Alert
      color="yellow"
      icon={<IconAlertTriangle />}
      role="note"
      title={`Last problem, ${relativeAge(Date.parse(problem.at), now)}`}
    >
      <Text size="sm" style={{ overflowWrap: "anywhere" }}>
        {problem.message}
      </Text>
    </Alert>
  );
}

interface GoogleSheetFormProps extends NotifierFormProps {
  notifier: GoogleSheetNotifier | null;
}

/** Add or edit a Google Sheet notifier. */
export function GoogleSheetForm(props: GoogleSheetFormProps) {
  const { notifier, relays } = props;
  const queryClient = useQueryClient();
  // The one the form was filled from: a change made elsewhere meanwhile is then
  // not taken for a change of the user's.
  const [original] = useState(notifier);
  return (
    <NotifierForm
      {...props}
      description="Google Sheet — adds one row for each trade."
      namePlaceholder="Trading journal"
      testDescription="Adds one row to the chosen sheet, with a text that says it is a test. It does not run your code."
      testDescriptionInDebugMode="The debug inbox is on: the row goes there, and Google is not contacted."
      testTexts={{
        button: "Add test row to sheet",
        waiting: "Adding the row. This can take up to 15 seconds.",
        succeeded: "Test row added",
        failed: "The test row was not added",
      }}
      // A test writes to the sheet, and does not run the code.
      pickTestedValues={({ connectionId, fileId, sheetId }) => ({ connectionId, fileId, sheetId })}
      enabledDescription="While off, new trades are not added to the sheet, now or later."
      describeError={errorMessageWithWait}
      onServerError={(error) => {
        // The access can have ended just now: the list of accounts then says so.
        if (isApiError(error) && error.fields["settings.connectionId"] !== undefined) {
          void queryClient.invalidateQueries({ queryKey: GOOGLE_ACCOUNTS_KEY });
        }
      }}
      goesToFirstError
      initialValues={
        original === null ? emptyGoogleSheetValues() : googleSheetValuesFromNotifier(original)
      }
      validate={validateGoogleSheetValues}
      toCreatePayload={toGoogleSheetCreatePayload}
      toPatchPayload={(values) =>
        original === null ? { type: "google_sheet" } : toGoogleSheetPatchPayload(original, values)
      }
      serverFields={GOOGLE_SHEET_SERVER_FIELDS}
      renderTypeFields={(form, test) => (
        <>
          {notifier !== null && notifier.lastProblem !== null && (
            <LastProblem problem={notifier.lastProblem} />
          )}
          <SheetFields form={form} test={test} />
          <ColumnsFields form={form} relays={relays} />
          <KeepUnsentDaysField form={form} notifier={notifier} />
        </>
      )}
    />
  );
}
