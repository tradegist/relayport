import { describe, expect, it } from "vitest";

import { countBytes, MAX_CODE_BYTES } from "../../components/codeEditor/codeSize";
import { findUnknownFields, parseCode } from "../../components/codeEditor/contextReferences";
import { makeGoogleSheetNotifier } from "../../test/fakeApi";
import { findKeepUnsentDays } from "../tradeQueue/keepUnsentDays";
import type { GoogleSheetFormValues } from "./googleSheetValues";
import {
  emptyGoogleSheetValues,
  googleSheetValuesFromNotifier,
  STARTING_CODE,
  toGoogleSheetCreatePayload,
  toGoogleSheetPatchPayload,
  validateGoogleSheetValues,
} from "./googleSheetValues";

function makeValues(overrides: Partial<GoogleSheetFormValues> = {}): GoogleSheetFormValues {
  return {
    ...emptyGoogleSheetValues(),
    name: "Journal",
    connectionId: "connection-1",
    fileId: "file-9",
    fileName: "Trades 2026",
    sheetId: 0,
    sheetName: "Journal sheet",
    ...overrides,
  };
}

describe("the values of the sheet form", () => {
  it("are accepted when they are complete, the first sheet (0) included", () => {
    expect(validateGoogleSheetValues(makeValues())).toEqual({});
  });

  it.each([
    [{ fileId: "", sheetId: null }, { fileId: "Choose a Google Sheet" }],
    [{ sheetId: null }, { sheetId: "Choose a sheet" }],
    [{ sandboxCode: " \n" }, { sandboxCode: "Write the code that returns the cells of a trade" }],
    [
      { sandboxCode: "é".repeat(MAX_CODE_BYTES / 2 + 1) },
      { sandboxCode: "The code is longer than 10,240 bytes" },
    ],
    [{ keepUnsentDays: "" }, { keepUnsentDays: "Enter a number of days from 1 to 30" }],
    [{ keepUnsentDays: 0 }, { keepUnsentDays: "Enter a number of days from 1 to 30" }],
    [{ keepUnsentDays: 31 }, { keepUnsentDays: "Enter a number of days from 1 to 30" }],
  ])("%j is refused", (overrides, errors) => {
    expect(validateGoogleSheetValues(makeValues(overrides))).toEqual(errors);
  });

  it("allow code of exactly the largest size, counted in bytes", () => {
    const sandboxCode = "é".repeat(MAX_CODE_BYTES / 2);
    expect(countBytes(sandboxCode)).toBe(MAX_CODE_BYTES);
    expect(validateGoogleSheetValues(makeValues({ sandboxCode }))).toEqual({});
  });

  it("ask for no days while unsent trades are not kept", () => {
    for (const keepUnsentDays of ["", 0, 31]) {
      const values = makeValues({ keepsUnsentTrades: false, keepUnsentDays });
      expect(validateGoogleSheetValues(values)).toEqual({});
      expect(findKeepUnsentDays(values)).toBe(0);
    }
  });

  it("read a notifier that keeps none as off, with the usual days to propose", () => {
    const keepsNone = makeGoogleSheetNotifier();
    keepsNone.settings.keepUnsentDays = 0;
    const values = googleSheetValuesFromNotifier(keepsNone);
    expect([values.keepsUnsentTrades, values.keepUnsentDays]).toEqual([false, 7]);
    expect(toGoogleSheetPatchPayload(keepsNone, values)).toEqual({ type: "google_sheet" });

    const keepsSome = googleSheetValuesFromNotifier(makeGoogleSheetNotifier());
    expect([keepsSome.keepsUnsentTrades, keepsSome.keepUnsentDays]).toEqual([true, 30]);
  });
});

describe("what the sheet form sends", () => {
  it("is the choice, without the names of the file and the sheet", () => {
    expect(toGoogleSheetCreatePayload(makeValues({ keepUnsentDays: "3" })).settings).toEqual({
      connectionId: "connection-1",
      fileId: "file-9",
      sheetId: 0,
      sandboxCode: emptyGoogleSheetValues().sandboxCode,
      keepUnsentDays: 3,
      saveLastCodeError: true,
    });
  });

  it("is only what changed, and the whole choice when a part of it did", () => {
    const notifier = makeGoogleSheetNotifier();
    const values = googleSheetValuesFromNotifier(notifier);

    expect(toGoogleSheetPatchPayload(notifier, values)).toEqual({ type: "google_sheet" });
    expect(toGoogleSheetPatchPayload(notifier, { ...values, name: "Other" })).toEqual({
      type: "google_sheet",
      name: "Other",
    });
    const { connectionId, fileId, sheetId, sandboxCode } = notifier.settings;
    // Not kept any more is 0 days for the API, whatever days the form still holds.
    expect(toGoogleSheetPatchPayload(notifier, { ...values, keepsUnsentTrades: false })).toEqual({
      type: "google_sheet",
      settings: {
        connectionId,
        fileId,
        sheetId,
        sandboxCode,
        keepUnsentDays: 0,
        saveLastCodeError: true,
      },
    });
    expect(
      toGoogleSheetPatchPayload(notifier, { ...values, saveLastCodeError: false }).settings,
    ).toMatchObject({ saveLastCodeError: false });
  });
});

it("start with code that reads only what $context has", () => {
  expect(findUnknownFields(parseCode(STARTING_CODE), STARTING_CODE)).toEqual([]);
});
