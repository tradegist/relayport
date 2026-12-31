import type {
  GoogleSheetChoice,
  GoogleSheetNotifier,
  GoogleSheetNotifierCreate,
  GoogleSheetNotifierPatch,
} from "../../api/types";
import { countBytes, MAX_CODE_BYTES } from "../../components/codeEditor/codeSize";
import type { FormErrors, ServerFields, SharedFormValues } from "../form";
import {
  emptySharedValues,
  findSharedChanges,
  relaysOf,
  SHARED_SERVER_FIELDS,
  sharedValuesFromNotifier,
  validateSharedValues,
} from "../form";

/** As `MAX_KEEP_UNSENT_DAYS` and its default in services/relay_core/notifier/queued_notifier.py. */
export const MAX_KEEP_UNSENT_DAYS = 30;
const DEFAULT_KEEP_UNSENT_DAYS = 7;

export const STARTING_CODE = `// Runs once for each trade. Return the cells of its row.
const { trade, relay } = $context;

return [
  trade.timestamp,
  trade.symbol,
  trade.side,
  trade.volume,
  trade.price,
  relay.broker
];
`;

export interface GoogleSheetFormValues extends SharedFormValues {
  /** The Google account and the file. Empty until one is chosen. */
  connectionId: string;
  fileId: string;
  /** For display only, as `sheetName`. */
  fileName: string;
  sheetId: number | null;
  sheetName: string;
  sandboxCode: string;
  /** Whether a trade that could not be written is kept and tried again. Off is 0 days for the API. */
  keepsUnsentTrades: boolean;
  /** For how many days, while they are kept. Text while the number is being typed. */
  keepUnsentDays: number | string;
}

export function emptyGoogleSheetValues(): GoogleSheetFormValues {
  return {
    ...emptySharedValues(),
    connectionId: "",
    fileId: "",
    fileName: "",
    sheetId: null,
    sheetName: "",
    sandboxCode: STARTING_CODE,
    keepsUnsentTrades: true,
    keepUnsentDays: DEFAULT_KEEP_UNSENT_DAYS,
  };
}

export function googleSheetValuesFromNotifier(
  notifier: GoogleSheetNotifier,
): GoogleSheetFormValues {
  const { keepUnsentDays, ...settings } = notifier.settings;
  const keepsUnsentTrades = keepUnsentDays > 0;
  return {
    ...sharedValuesFromNotifier(notifier),
    ...settings,
    keepsUnsentTrades,
    // What turning it on proposes, for a notifier that keeps none.
    keepUnsentDays: keepsUnsentTrades ? keepUnsentDays : DEFAULT_KEEP_UNSENT_DAYS,
  };
}

/**
 * What a test row uses of the form: the account, the file and the sheet. The
 * API wants a whole notifier, so the rest is as stored, or an example: neither
 * a missing name nor unfinished code can stop a test.
 */
export function toTestedSheetValues(
  original: GoogleSheetNotifier | null,
  { connectionId, fileId, sheetId }: GoogleSheetFormValues,
): GoogleSheetFormValues {
  const others =
    original === null
      ? { ...emptyGoogleSheetValues(), name: "Connection test" }
      : googleSheetValuesFromNotifier(original);
  return { ...others, connectionId, fileId, sheetId };
}

/** Whether unsent trades can be kept for this many days: a whole number from 1 to 30. */
export function canBeKeepUnsentDays(days: number): boolean {
  return Number.isInteger(days) && days >= 1 && days <= MAX_KEEP_UNSENT_DAYS;
}

/** The days as a number. Null while they are not one from 1 to 30. */
export function readKeepUnsentDays(value: number | string): number | null {
  const days = typeof value === "string" && value.trim() === "" ? NaN : Number(value);
  return canBeKeepUnsentDays(days) ? days : null;
}

/**
 * The days as the API holds them: 0 while unsent trades are not kept. Null
 * while they are kept and the days are not a number from 1 to 30.
 */
export function findKeepUnsentDays(
  values: Pick<GoogleSheetFormValues, "keepsUnsentTrades" | "keepUnsentDays">,
): number | null {
  return values.keepsUnsentTrades ? readKeepUnsentDays(values.keepUnsentDays) : 0;
}

/** What is wrong with the code before the server has seen it. Null for nothing. */
export function findCodeProblem(code: string): string | null {
  if (code.trim() === "") return "Write the code that returns the cells of a trade";
  if (countBytes(code) > MAX_CODE_BYTES) {
    return `The code is longer than ${MAX_CODE_BYTES.toLocaleString("en")} bytes`;
  }
  return null;
}

export function validateGoogleSheetValues(
  values: GoogleSheetFormValues,
): FormErrors<GoogleSheetFormValues> {
  const errors: FormErrors<GoogleSheetFormValues> = validateSharedValues(values);
  if (values.fileId === "") errors.fileId = "Choose a Google Sheet";
  else if (values.sheetId === null) errors.sheetId = "Choose a sheet";
  const codeProblem = findCodeProblem(values.sandboxCode);
  if (codeProblem !== null) errors.sandboxCode = codeProblem;
  if (findKeepUnsentDays(values) === null) {
    errors.keepUnsentDays = `Enter a number of days from 1 to ${MAX_KEEP_UNSENT_DAYS}`;
  }
  return errors;
}

/** Only for values that passed `validateGoogleSheetValues`. */
function toChoice(values: GoogleSheetFormValues): GoogleSheetChoice {
  const keepUnsentDays = findKeepUnsentDays(values);
  if (values.sheetId === null || keepUnsentDays === null) {
    throw new Error("A Google Sheet notifier was sent without a sheet or a number of days");
  }
  return {
    connectionId: values.connectionId,
    fileId: values.fileId,
    sheetId: values.sheetId,
    sandboxCode: values.sandboxCode,
    keepUnsentDays,
  };
}

export function toGoogleSheetCreatePayload(
  values: GoogleSheetFormValues,
): GoogleSheetNotifierCreate {
  return {
    type: "google_sheet",
    name: values.name.trim(),
    enabled: values.enabled,
    relays: relaysOf(values),
    settings: toChoice(values),
  };
}

/** The changes between a stored notifier and the form. `settings` replaces the whole choice. */
export function toGoogleSheetPatchPayload(
  original: GoogleSheetNotifier,
  values: GoogleSheetFormValues,
): GoogleSheetNotifierPatch {
  const patch: GoogleSheetNotifierPatch = {
    type: "google_sheet",
    ...findSharedChanges(original, values),
  };
  const choice = toChoice(values);
  const names = Object.keys(choice) as (keyof GoogleSheetChoice)[];
  if (names.some((name) => choice[name] !== original.settings[name])) patch.settings = choice;
  return patch;
}

export const GOOGLE_SHEET_SERVER_FIELDS: ServerFields<GoogleSheetFormValues> = {
  ...SHARED_SERVER_FIELDS,
  "settings.connectionId": "connectionId",
  "settings.fileId": "fileId",
  "settings.sheetId": "sheetId",
  "settings.sandboxCode": "sandboxCode",
  "settings.keepUnsentDays": "keepUnsentDays",
};
