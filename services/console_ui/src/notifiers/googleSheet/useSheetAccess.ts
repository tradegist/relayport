import { isApiError } from "../../api/client";
import { useGoogleAccounts, useGoogleFileSheets } from "../../api/queries/googleAccounts";
import type { GoogleSheetFormValues } from "./googleSheetValues";

/**
 * What the relay says now about the account and the file the form has. The
 * answers are shared: using this in two places asks for them once.
 */
export function useSheetAccess({
  connectionId,
  fileId,
}: Pick<GoogleSheetFormValues, "connectionId" | "fileId">) {
  const hasFile = fileId !== "";
  const accounts = useGoogleAccounts({ paused: true });
  // While they are read again, a new or a repaired account is not known yet.
  const areAccountsKnown = accounts.data !== undefined && !accounts.isFetching;
  const account = accounts.data?.connections.find((item) => item.id === connectionId);
  const endedAccount =
    areAccountsKnown && account !== undefined && account.endedAt !== null ? account : null;
  const isDisconnected = hasFile && areAccountsKnown && account === undefined;
  const sheets = useGoogleFileSheets(
    { connectionId, fileId },
    {
      isEnabled:
        hasFile &&
        endedAccount === null &&
        !isDisconnected &&
        (areAccountsKnown || accounts.isError),
    },
  );
  // Another file is what helps when this one is gone, in the bin or read only.
  const needsOtherFile = isApiError(sheets.error) && sheets.error.status === 400;
  // The file was read just now, or Google could not be asked about it.
  const isFileCheckOver = sheets.data !== undefined || (sheets.isError && !needsOtherFile);
  return {
    accounts,
    account,
    /** The account of the file, when Google ended its access. */
    endedAccount,
    isDisconnected,
    sheets,
    needsOtherFile,
    /** Nothing is known to keep rows from being written. False until the file is checked. */
    isUsable: !isDisconnected && endedAccount === null && isFileCheckOver,
  };
}
