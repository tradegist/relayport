import { useQueryClient } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { useRef, useState } from "react";

import { errorMessageWithWait, isApiError } from "../../api/client";
import { GOOGLE_ACCOUNTS_KEY } from "../../api/queries/googleAccounts";
import type { GoogleSheetNotifier } from "../../api/types";
import type { CodeBoxHandle } from "../../components/codeEditor/codeBox";
import type { NotifierFormProps } from "../NotifierForm";
import { NotifierForm } from "../NotifierForm";
import { CodeInFormContext } from "../sandboxCode/codeInForm";
import { SaveLastCodeErrorField } from "../sandboxCode/SaveLastCodeErrorField";
import { KeepUnsentDaysField } from "../tradeQueue/KeepUnsentDaysField";
import { LastProblem } from "../tradeQueue/LastProblem";
import { LimitWaitNote } from "../tradeQueue/LimitWaitNote";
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
import { SheetFields } from "./SheetFields";
import { SHEET_QUEUE_TEXTS } from "./sheetNotifierTexts";
import { SheetPauseNote } from "./SheetPauseNote";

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
  const codeBoxRef = useRef<CodeBoxHandle>(null);
  /** For the notes that link to the last error of the code, which are in two places. */
  const provideCode = (code: string, children: ReactNode) => (
    <CodeInFormContext
      value={{
        code,
        showLine: (line) => {
          codeBoxRef.current?.showLine(line);
        },
      }}
    >
      {children}
    </CodeInFormContext>
  );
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
        notifier !== null &&
        provideCode(
          form.values.sandboxCode,
          <SheetPauseNote notifier={notifier} values={form.values} />,
        )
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
              notifier !== null &&
              provideCode(
                form.values.sandboxCode,
                <>
                  <LastProblem notifier={notifier} />
                  <LimitWaitNote notifier={notifier} />
                </>,
              )
            }
          />
          <ColumnsFields
            form={form}
            relays={relays}
            lastCodeError={notifier?.lastCodeError ?? null}
            codeBoxRef={codeBoxRef}
          />
          <KeepUnsentDaysField form={form} notifier={notifier} texts={SHEET_QUEUE_TEXTS} />
          <SaveLastCodeErrorField form={form} />
        </>
      )}
    />
  );
}
