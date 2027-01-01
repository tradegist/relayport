import { useQueryClient } from "@tanstack/react-query";
import { useState } from "react";

import { errorMessageWithWait, isApiError } from "../../api/client";
import { GOOGLE_ACCOUNTS_KEY } from "../../api/queries/googleAccounts";
import type { GoogleSheetNotifier } from "../../api/types";
import type { NotifierFormProps } from "../NotifierForm";
import { NotifierForm } from "../NotifierForm";
import { ColumnsFields } from "./ColumnsFields";
import {
  emptyGoogleSheetValues,
  GOOGLE_SHEET_SERVER_FIELDS,
  googleSheetValuesFromNotifier,
  toGoogleSheetCreatePayload,
  toGoogleSheetPatchPayload,
  toTestedSheetValues,
  validateGoogleSheetValues,
} from "./googleSheetValues";
import { KeepUnsentDaysField } from "./KeepUnsentDaysField";
import { LastProblem } from "./LastProblem";
import { LimitWaitNote } from "./LimitWaitNote";
import { RelayPortPauseNote } from "./RelayPortPauseNote";
import { SheetFields } from "./SheetFields";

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
      type="google_sheet"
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
      toTestedValues={(values) => toTestedSheetValues(original, values)}
      enabledDescription="While off, new trades are not added to the sheet, now or later."
      renderPauseNote={(form) =>
        notifier !== null && <RelayPortPauseNote notifier={notifier} values={form.values} />
      }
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
          <SheetFields
            form={form}
            test={test}
            queueNotes={
              notifier !== null && (
                <>
                  <LastProblem notifier={notifier} />
                  <LimitWaitNote notifier={notifier} />
                </>
              )
            }
          />
          <ColumnsFields form={form} relays={relays} />
          <KeepUnsentDaysField form={form} notifier={notifier} />
        </>
      )}
    />
  );
}
