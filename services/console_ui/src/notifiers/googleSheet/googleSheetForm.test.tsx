import { screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import { openSignInChannel } from "../../googleAccounts/signIn/signInChannel";
import { MAX_CODE_BYTES } from "../../components/codeEditor/codeSize";
import { renderBetweenKeyListeners } from "../../test/browserKeys";
import { findCodeEditor, readCode, readMarkedLines, writeCode } from "../../test/codeBox";
import type { GoogleSheetNotifier } from "../../api/types";
import type { FakeApi } from "../../test/fakeApi";
import { envRelay, installFakeApi, makeContext, makeGoogleSheetNotifier } from "../../test/fakeApi";
import {
  ACCESS_ENDED,
  installFakePopups,
  makeGoogleAccount,
  returnFromGoogle,
  SECRET_MARK,
} from "../../test/fakeGoogle";
import { renderConsole } from "../../test/render";
import { STARTING_CODE } from "./googleSheetValues";

const NEW_FORM = "/notifiers/new/google-sheet";
const SHEETS = "POST /google/connections/connection-1/files/get-sheets";
const PREVIEW = "POST /sandbox-code/preview";
const HTML = '<img src=x onerror="alert(1)">';

type User = ReturnType<typeof renderConsole>["user"];

beforeAll(async () => {
  // Loaded with the first form otherwise, which can take longer than a test waits.
  await import("../../components/codeEditor/CodeEditor");
});

/** A button of the form: the dashboard behind it can have one of the same name. */
function button(name: string | RegExp) {
  return within(screen.getByRole("dialog")).getByRole("button", { name });
}

function fileField() {
  return screen.getByRole("combobox", { name: /^Google Sheet/ });
}

function sheetField() {
  return screen.findByRole("combobox", { name: /^Sheet/ });
}

/** An empty form, with the editor loaded. */
async function openNewForm(options: Parameters<typeof installFakeApi>[0] = { notifiers: [] }) {
  const api = installFakeApi(options);
  const popups = installFakePopups();
  const page = renderConsole(NEW_FORM);
  await findCodeEditor();
  await screen.findByRole("combobox", { name: "Fields of" });
  return { api, popups, ...page };
}

/** The form of a saved notifier, whose account is connected unless `endedAt` is set. */
async function openSavedForm(
  notifier = makeGoogleSheetNotifier(),
  { endedAt = null, prepare }: { endedAt?: string | null; prepare?: (api: FakeApi) => void } = {},
) {
  const api = installFakeApi({ notifiers: [notifier] });
  api.google.accounts = [makeGoogleAccount({ endedAt })];
  prepare?.(api);
  const popups = installFakePopups();
  const page = renderConsole(`/notifiers/${notifier.id}`);
  await findCodeEditor();
  return { api, popups, ...page };
}

async function chooseFile(user: User, popups: ReturnType<typeof installFakePopups>) {
  await user.click(button(/^Choose a(nother)? Google Sheet$/));
  await screen.findByText(/^Finish in Google's window/);
  const popup = popups.at(-1);
  if (popup === undefined) throw new Error("No window was opened");
  returnFromGoogle(popup.address);
  await waitFor(() => {
    expect(fileField()).toHaveValue("Trades 2026");
  });
  await screen.findByText("Google account: person@example.com");
}

async function chooseSheet(user: User, name: string) {
  await user.click(await sheetField());
  await user.click(await screen.findByRole("option", { name }));
}

/** Everything a new notifier needs. */
async function fillForm(user: User, popups: ReturnType<typeof installFakePopups>) {
  await user.type(screen.getByLabelText(/^Name/), "Journal");
  await chooseFile(user, popups);
  await chooseSheet(user, "Fills");
}

describe("adding a Google Sheet notifier", () => {
  it("goes from the dashboard to a saved notifier", async () => {
    const api = installFakeApi({ notifiers: [] });
    const popups = installFakePopups();
    const { user } = renderConsole("/");
    await user.click(await screen.findByRole("link", { name: "Add notifier" }));
    await user.click(await screen.findByRole("link", { name: "Google Sheet" }));

    // Nothing has to be written to start: the box holds an example that works.
    expect(await readCode()).toBe(STARTING_CODE);
    await fillForm(user, popups);
    const code = "return [$context.trade.symbol];";
    await writeCode(code);
    await user.click(button("Run preview"));
    expect(await screen.findByRole("table", { name: "Rows of the preview" })).toBeInTheDocument();
    await user.click(button("Add test row to sheet"));
    expect(await screen.findByText("Test row added")).toBeInTheDocument();
    await user.click(button("Add notifier"));

    expect(await screen.findByRole("link", { name: "Journal" })).toBeInTheDocument();
    expect(screen.getByTestId("location")).toHaveTextContent(/^\/$/);
    const settings = {
      connectionId: "connection-1",
      fileId: "file-9",
      sheetId: 7,
      sandboxCode: code,
      keepUnsentDays: 7,
      // On without a choice of the user's.
      saveLastCodeError: true,
    };
    const payload = {
      type: "google_sheet",
      name: "Journal",
      enabled: true,
      relays: null,
      settings,
    };
    // The test is about the sheet: the rest is an example.
    expect(api.callsTo("POST /notifiers/test")[0]?.body).toEqual({
      ...payload,
      name: "Connection test",
      settings: { ...settings, sandboxCode: STARTING_CODE },
    });
    expect(api.callsTo("POST /notifiers")[0]?.body).toEqual(payload);
    // The account on the dashboard is up to date too.
    expect(await screen.findByText("Used by: Journal")).toBeInTheDocument();
  });

  it("asks Google for a file, and says what RelayPort gets access to first", async () => {
    const { api, user, popups } = await openNewForm();
    const notice = screen.getByText(/read and change the whole of each file you choose/);
    expect(notice).toHaveTextContent("and no other file");
    expect(notice).toHaveTextContent("stored encrypted (AES-256) and used only for this");
    expect(notice).toHaveTextContent(
      "someone else who connects the same Google account to this RelayPort finds these files too",
    );
    expect(notice).toHaveTextContent("You can disconnect the account");

    await chooseFile(user, popups);

    expect(api.callsTo("POST /google/sign-in")[0]?.body).toEqual({
      purpose: "choose_spreadsheet",
      connectionId: null,
    });
    expect(api.callsTo(SHEETS)[0]?.body).toEqual({ fileId: "file-9" });
  });

  it("forgets the sheet when another file is chosen", async () => {
    const { api, user, popups } = await openSavedForm();
    expect(await sheetField()).toHaveValue("Journal sheet");

    await chooseFile(user, popups);

    expect(api.callsTo("POST /google/sign-in")[0]?.body).toMatchObject({
      connectionId: "connection-1",
    });
    expect(await sheetField()).toHaveValue("");
    await user.click(button("Save changes"));
    expect(await screen.findByText("Choose a sheet")).toBeInTheDocument();
    expect(api.callsTo("PATCH /notifiers/s1")).toHaveLength(0);
  });

  it("is not sent while something is missing, and goes to what is", async () => {
    const { api, user } = await openNewForm();
    await user.type(screen.getByLabelText(/^Name/), "Journal");
    await user.click(button("Add notifier"));

    const choose = button("Choose a Google Sheet");
    expect(choose).toHaveAccessibleDescription("Choose a Google Sheet");
    await waitFor(() => {
      expect(choose).toHaveFocus();
    });
    expect(api.callsTo("POST /notifiers")).toHaveLength(0);
  });

  it("ignores the end of a sign-in that another form started", async () => {
    const { user } = await openNewForm();
    await user.click(button("Choose a Google Sheet"));
    await screen.findByText(/^Finish in Google's window/);

    const channel = openSignInChannel(() => undefined);
    channel.send({
      kind: "ended",
      attemptId: "attempt-of-another-form",
      end: {
        kind: "completed",
        result: {
          connection: makeGoogleAccount(),
          spreadsheet: { id: "file-of-another-form", name: "Another file" },
          fileProblems: [],
        },
      },
    });
    // The page answers its own end: once it has, the other message was read too.
    await new Promise((resolve) => setTimeout(resolve, 50));
    channel.close();

    expect(screen.queryByText(/Another file/)).not.toBeInTheDocument();
    expect(screen.getByText(/^Finish in Google's window/)).toBeInTheDocument();
  });

  it("says why Google's window did not open", async () => {
    const { user } = await openNewForm();
    vi.spyOn(window, "open").mockReturnValue(null);
    await user.click(button("Choose a Google Sheet"));
    expect(await screen.findByText(/Your browser blocked Google's window/)).toBeInTheDocument();
  });

  it("keeps no code, token, state or trade in the browser's storage, address or log", async () => {
    const logs = (["log", "info", "warn", "error", "debug"] as const).map((name) =>
      vi.spyOn(console, name).mockImplementation(() => undefined),
    );
    const { user, popups } = await openNewForm();
    await fillForm(user, popups);
    await writeCode("return ['MY-CODE'];");
    await user.click(button("Run preview"));
    await screen.findByRole("table");

    expect([localStorage.length, sessionStorage.length]).toEqual([0, 0]);
    expect(screen.getByTestId("location")).toHaveTextContent(NEW_FORM);
    expect(window.location.href).not.toMatch(/MY-CODE|ACME|SECRET/);
    expect(JSON.stringify(logs.flatMap((log) => log.mock.calls))).not.toMatch(
      new RegExp(`MY-CODE|ACME|${SECRET_MARK}`),
    );
    expect(document.body.textContent).not.toContain(SECRET_MARK);
  });
});

describe("the files of the connected accounts", () => {
  const FILES = "GET /google/files";
  const file = (id: string, name: string, isViewOnly = false) => ({ id, name, isViewOnly });

  /** An empty form of a user who connected Google before. */
  async function openConnected(prepare: (api: FakeApi) => void = () => undefined) {
    const api = installFakeApi({ notifiers: [] });
    api.google.accounts = [makeGoogleAccount()];
    api.google.files = {
      "connection-1": [file("file-1", "Trades 2025"), file("file-2", "Journal")],
    };
    api.google.sheetsOfFile = {
      "file-1": [{ id: 0, title: "January", isHidden: false, isProtected: false }],
      "file-2": [{ id: 0, title: "Notes", isHidden: false, isProtected: false }],
    };
    prepare(api);
    const popups = installFakePopups();
    const page = renderConsole(NEW_FORM);
    await findCodeEditor();
    return { api, popups, ...page };
  }

  async function chooseListedFile(user: User, name: string) {
    await user.click(await screen.findByRole("combobox", { name: /^Google Sheet/ }));
    await user.click(await screen.findByRole("option", { name }));
  }

  it("can be chosen without Google's window, and the sheets follow the file", async () => {
    const { api, user } = await openConnected();
    await user.type(screen.getByLabelText(/^Name/), "Journal of trades");
    await chooseListedFile(user, "Trades 2025");
    await chooseSheet(user, "January");
    expect(button("Choose another Google Sheet")).toBeEnabled();

    await chooseListedFile(user, "Journal");
    // The two sheets have the same id: only the file tells them apart.
    await waitFor(async () => {
      expect(await sheetField()).toHaveValue("");
    });
    await chooseSheet(user, "Notes");
    expect(screen.queryByRole("option", { name: "January" })).not.toBeInTheDocument();
    await user.click(button("Add notifier"));

    await screen.findByRole("link", { name: "Journal of trades" });
    expect(api.callsTo("POST /notifiers")[0]?.body).toMatchObject({
      settings: { connectionId: "connection-1", fileId: "file-2", sheetId: 0 },
    });
    expect(api.callsTo("POST /google/sign-in")).toHaveLength(0);
  });

  it("can be searched by name while one is chosen", async () => {
    const { user } = await openConnected();
    await chooseListedFile(user, "Trades 2025");
    await user.click(fileField());
    await user.keyboard("jour");
    expect(screen.getAllByRole("option").map((option) => option.textContent)).toEqual(["Journal"]);
    await user.keyboard("{ArrowDown}{Enter}");
    expect(fileField()).toHaveValue("Journal");
  });

  it("are asked for their sheets once, also when the user goes back to one", async () => {
    const { api, user } = await openConnected();
    await chooseListedFile(user, "Trades 2025");
    await sheetField();
    await chooseListedFile(user, "Journal");
    await sheetField();
    await chooseListedFile(user, "Trades 2025");
    await chooseSheet(user, "January");
    expect(api.callsTo(SHEETS)).toHaveLength(2);
  });

  it("are grouped by account, and each is used with its own", async () => {
    const { api, user } = await openConnected((fake) => {
      fake.google.accounts.push(
        makeGoogleAccount({ id: "connection-2", email: "second@example.com" }),
      );
      // The same file, shared between the two.
      fake.google.files["connection-2"] = [file("file-1", "Shared trades")];
    });
    await user.click(await screen.findByRole("combobox", { name: /^Google Sheet/ }));
    const form = within(screen.getByRole("dialog"));
    expect(form.getByText("person@example.com")).toBeInTheDocument();
    expect(form.getByText("second@example.com")).toBeInTheDocument();
    await user.click(screen.getByRole("option", { name: "Shared trades" }));

    expect(await screen.findByText("Google account: second@example.com")).toBeInTheDocument();
    await waitFor(() => {
      expect(
        api.callsTo("POST /google/connections/connection-2/files/get-sheets")[0]?.body,
      ).toEqual({ fileId: "file-1" });
    });
  });

  it("cannot be chosen when they are view only, and their names are text", async () => {
    const { user } = await openConnected((api) => {
      api.google.files["connection-1"] = [file("file-1", HTML), file("file-2", "Read me", true)];
    });
    await chooseListedFile(user, "Read me (view only, you cannot edit it)");
    expect(fileField()).toHaveValue("");
    await user.click(screen.getByRole("option", { name: HTML }));
    expect(fileField()).toHaveValue(HTML);
    expect(document.querySelector("img")).toBeNull();
  });

  it("are the first thing to go to when none was chosen", async () => {
    const { user } = await openConnected();
    await user.type(screen.getByLabelText(/^Name/), "Journal");
    await screen.findByRole("combobox", { name: /^Google Sheet/ });
    await user.click(button("Add notifier"));
    await waitFor(() => {
      expect(fileField()).toHaveFocus();
    });
    expect(fileField()).toHaveAccessibleDescription("Choose a Google Sheet");
  });

  it("include a file chosen in Google's window meanwhile", async () => {
    const { api, user, popups } = await openConnected();
    await screen.findByRole("combobox", { name: /^Google Sheet/ });
    await chooseFile(user, popups);
    // Read again: it is then in the list for the next choice too.
    await waitFor(() => {
      expect(api.callsTo(FILES)).toHaveLength(2);
    });
    await user.click(fileField());
    expect(await screen.findByRole("option", { name: "Trades 2025" })).toBeInTheDocument();
    expect(screen.getAllByRole("option", { name: "Trades 2026" })).toHaveLength(1);
  });

  it("include the file of a saved notifier when Google leaves it out", async () => {
    const saved = makeGoogleSheetNotifier();
    const { api, user } = await openSavedForm(saved, {
      prepare: (fake) => {
        fake.google.files = { "connection-1": [file("file-2", "Journal")] };
      },
    });
    await waitFor(() => {
      expect(api.callsTo(FILES)).toHaveLength(1);
    });
    expect(fileField()).toHaveValue(saved.settings.fileName);
    expect(await sheetField()).toHaveValue("Journal sheet");
    await user.click(fileField());
    expect(await screen.findByRole("option", { name: "Journal" })).toBeInTheDocument();
    expect(screen.getByRole("option", { name: saved.settings.fileName })).toBeInTheDocument();
  });

  it("say which account could not be asked, and show the others", async () => {
    const { user } = await openConnected((api) => {
      api.google.accounts.push(
        makeGoogleAccount({
          id: "connection-3",
          email: "ended@example.com",
          endedAt: "2026-05-01T00:00:00Z",
        }),
      );
      api.respondOnce(FILES, {
        status: 200,
        body: {
          accounts: [
            {
              connectionId: "connection-1",
              email: "person@example.com",
              files: [file("file-1", "Trades 2025")],
              isComplete: false,
              error: null,
            },
            {
              connectionId: "connection-2",
              email: "second@example.com",
              files: [],
              isComplete: false,
              error: "Google did not answer as expected. Try again later",
            },
          ],
        },
      });
    });
    const failed = "second@example.com: Google did not answer as expected. Try again later";
    expect(await screen.findByText(failed)).toBeInTheDocument();
    expect(
      screen.getByText(/^RelayPort no longer has access to ended@example\.com\. Reconnect it on/),
    ).toBeInTheDocument();
    expect(screen.getByText(/^person@example\.com has more files than/)).toBeInTheDocument();
    await chooseListedFile(user, "Trades 2025");

    await user.click(button("Load the files again"));
    await waitFor(() => {
      expect(screen.queryByText(failed)).not.toBeInTheDocument();
    });
    expect(fileField()).toHaveValue("Trades 2025");
  });

  it("can be loaded again, while Google's window still works", async () => {
    let release: () => void = () => undefined;
    const { user } = await openConnected((api) => {
      release = api.holdOnce(FILES);
      api.respondOnce(FILES, {
        status: 429,
        body: { error: "Too many requests" },
        headers: { "Retry-After": "40" },
      });
    });
    expect(await screen.findByText("Loading your Google Sheets…")).toBeInTheDocument();
    release();
    expect(
      await screen.findByText("Too many requests. You can try again in 40 seconds."),
    ).toBeInTheDocument();
    expect(button("Choose a Google Sheet")).toBeEnabled();
    await user.click(button("Load the files again"));
    expect(await screen.findByRole("combobox", { name: /^Google Sheet/ })).toBeInTheDocument();
  });

  it("are not asked for without a connected account", async () => {
    const { api } = await openNewForm();
    expect(button("Choose a Google Sheet")).toBeEnabled();
    expect(api.callsTo(FILES)).toHaveLength(0);
  });

  it("are no longer offered once their account is disconnected", async () => {
    const { user } = await openConnected();
    await screen.findByRole("combobox", { name: /^Google Sheet/ });
    await user.click(button("Cancel"));
    await user.click(await screen.findByRole("button", { name: /^Disconnect/ }));
    const question = within(await screen.findByRole("dialog"));
    await user.click(question.getByRole("button", { name: /^Disconnect/ }));
    await screen.findByRole("link", { name: "Add notifier" });
    await waitFor(() => {
      expect(screen.queryByText("person@example.com")).not.toBeInTheDocument();
    });
    await user.click(screen.getByRole("link", { name: "Add notifier" }));
    await user.click(await screen.findByRole("link", { name: "Google Sheet" }));
    await findCodeEditor();
    expect(screen.queryByRole("combobox", { name: /^Google Sheet/ })).not.toBeInTheDocument();
  });
});

describe("the sheet of the chosen file", () => {
  it("can be a hidden one, but not one the user cannot edit", async () => {
    const { user } = await openSavedForm(undefined, {
      prepare: (api) => {
        api.google.sheets = [
          { id: 0, title: "Journal sheet", isHidden: false, isProtected: false },
          { id: 1, title: "Fills", isHidden: true, isProtected: false },
          { id: 2, title: "Totals", isHidden: false, isProtected: true },
        ];
      },
    });
    await user.click(await sheetField());
    await user.click(
      await screen.findByRole("option", { name: "Totals (protected, you cannot edit it)" }),
    );
    expect(await sheetField()).toHaveValue("Journal sheet");
    await user.click(screen.getByRole("option", { name: "Fills (hidden)" }));
    expect(await sheetField()).toHaveValue("Fills (hidden)");
  });

  it("is asked for again when it is gone", async () => {
    await openSavedForm(undefined, {
      prepare: (api) => {
        api.google.sheets = [{ id: 7, title: "Fills", isHidden: false, isProtected: false }];
      },
    });
    expect(await sheetField()).toHaveValue("");
    expect(await sheetField()).toHaveAccessibleDescription(
      'The sheet "Journal sheet" is gone. Choose another one.',
    );
  });

  it("is asked for again when it was protected meanwhile", async () => {
    await openSavedForm(undefined, {
      prepare: (api) => {
        api.google.sheets = [
          { id: 0, title: "Journal sheet", isHidden: false, isProtected: true },
          { id: 7, title: "Fills", isHidden: false, isProtected: false },
        ];
      },
    });
    expect(await sheetField()).toHaveAccessibleDescription(
      'You cannot edit the sheet "Journal sheet". Choose another one.',
    );
  });

  it("has the dashboard show its new name, without a save or a trade", async () => {
    const { api, user } = await openSavedForm(undefined, {
      prepare: (fake) => {
        fake.google.sheets = [{ id: 0, title: "Renamed", isHidden: false, isProtected: false }];
      },
    });
    expect(await sheetField()).toHaveValue("Renamed");
    // The relay stored the name when it read the sheets: the list is read again.
    await waitFor(() => {
      expect(api.callsTo("GET /notifiers")).toHaveLength(2);
    });

    // Nothing of the form changed, so this sends nothing.
    await user.click(button("Save changes"));
    expect(await screen.findByText("Trades 2026 › Renamed")).toBeInTheDocument();
    expect(api.callsTo("PATCH /notifiers/s1")).toEqual([]);
  });

  it("does not read the list again while the names are those it has", async () => {
    const { api } = await openSavedForm();
    expect(await sheetField()).toHaveValue("Journal sheet");
    expect(api.callsTo("GET /notifiers")).toHaveLength(1);
  });

  it("keeps the reload button next to the field when an error is under it", async () => {
    await openSavedForm(undefined, {
      prepare: (api) => {
        api.google.sheets = [{ id: 0, title: "Journal sheet", isHidden: false, isProtected: true }];
      },
    });
    const field = await sheetField();
    expect(field).toHaveAccessibleDescription(/You cannot edit the sheet/);

    // The row of the field and the button holds neither the label nor the
    // error, so the error cannot move the button down.
    const row = button("Reload sheets").parentElement;
    expect(row).toContainElement(field);
    expect(row).not.toHaveTextContent("You cannot edit the sheet");
    expect(row).not.toContainElement(screen.getByText("Sheet", { selector: "label" }));
  });

  it("says what to do when the file has none left, and finds a new one", async () => {
    const { api, user } = await openSavedForm(undefined, {
      prepare: (fake) => {
        fake.google.sheets = [];
      },
    });
    const noSheet =
      "This file has no sheet that can hold rows. Add one in Google Sheets, then reload the sheets.";
    expect(await screen.findByText(noSheet)).toBeInTheDocument();

    api.google.sheets = [{ id: 3, title: "New one", isHidden: false, isProtected: false }];
    await user.click(button("Reload sheets"));
    await waitFor(() => {
      expect(screen.queryByText(noSheet)).not.toBeInTheDocument();
    });
    await chooseSheet(user, "New one");
    expect(await sheetField()).toHaveValue("New one");
  });

  it("shows that the sheets are loading, and why they could not be", async () => {
    let release: () => void = () => undefined;
    const { user } = await openSavedForm(undefined, {
      prepare: (api) => {
        release = api.holdOnce(SHEETS);
        api.respondOnce(SHEETS, {
          status: 429,
          body: { error: "Too many file checks" },
          headers: { "Retry-After": "40" },
        });
      },
    });
    expect(await screen.findByText("Loading the sheets…")).toBeInTheDocument();
    release();
    expect(
      await screen.findByText("Too many file checks. You can try again in 40 seconds."),
    ).toBeInTheDocument();

    await user.click(button("Try again"));
    expect(await sheetField()).toHaveValue("Journal sheet");
  });

  it("offers another file when this one is gone", async () => {
    await openSavedForm(undefined, {
      prepare: (api) => {
        api.respondOnce(SHEETS, { status: 400, body: { error: "The file is in the bin" } });
      },
    });
    expect(await screen.findByText("The file is in the bin")).toBeInTheDocument();
    expect(button("Choose another Google Sheet")).toBeEnabled();
  });
});

describe("the Google account of a saved notifier", () => {
  it.each([
    ["Reconnect Google", "reconnect"],
    ["Choose any Google Sheet", "choose_spreadsheet"],
  ])("is repaired with %j, and the notifier keeps its file", async (repair, purpose) => {
    const { api, user, popups } = await openSavedForm(undefined, {
      endedAt: "2026-05-01T00:00:00Z",
    });
    expect(
      await screen.findByText("RelayPort no longer has access to this Google account."),
    ).toBeInTheDocument();
    // Google would refuse: the sheets are not even asked for.
    expect(api.callsTo(SHEETS)).toHaveLength(0);

    await user.click(button(repair));
    await screen.findByText(/^Finish in Google's window/);
    returnFromGoogle(popups[0]?.address ?? "", {
      code: `${SECRET_MARK}-code`,
      ...(purpose === "reconnect" ? {} : { picked_file_ids: "file-of-any-kind" }),
    });

    expect(await screen.findByText("person@example.com is connected again")).toBeInTheDocument();
    expect(await sheetField()).toHaveValue("Journal sheet");
    expect(api.callsTo("POST /google/sign-in")[0]?.body).toEqual({
      purpose,
      connectionId: "connection-1",
    });
    // Neither the file nor the sheet changed: there is nothing to save.
    await user.click(button("Save changes"));
    await waitFor(() => {
      expect(screen.getByTestId("location")).toHaveTextContent(/^\/$/);
    });
    expect(api.callsTo("PATCH /notifiers/s1")).toHaveLength(0);
  });

  it("whose access ends while the sheets are read offers the repairs", async () => {
    await openSavedForm(undefined, {
      prepare: (api) => {
        api.respondOnce(SHEETS, { status: 409, body: { error: ACCESS_ENDED } });
        // Google said so just now: the next list of accounts has it.
        const release = api.holdOnce(SHEETS);
        void Promise.resolve().then(async () => {
          await waitFor(() => {
            expect(api.callsTo(SHEETS)).toHaveLength(1);
          });
          api.google.accounts = [makeGoogleAccount({ endedAt: "2026-05-01T00:00:00Z" })];
          release();
        });
      },
    });
    await waitFor(() => {
      expect(button("Reconnect Google")).toBeInTheDocument();
    });
  });

  it("that was disconnected asks for the file again", async () => {
    await openSavedForm(undefined, {
      prepare: (api) => {
        api.google.accounts = [];
      },
    });
    expect(
      await screen.findByText(
        "This Google account is not connected. Choose the Google Sheet again.",
      ),
    ).toBeInTheDocument();
    expect(button("Choose another Google Sheet")).toBeEnabled();
  });
});

describe("the fields next to the code", () => {
  const latest = (raw: Record<string, unknown>, fillCount = 1) => [
    { isMadeUp: false, context: makeContext({ symbol: "MINE", raw, fillCount }) },
  ];

  async function openWithTrades(raw: Record<string, unknown>, fillCount = 1) {
    const api = installFakeApi({ notifiers: [] });
    api.latestTrades.ibkr = latest(raw, fillCount);
    const { user } = renderConsole(NEW_FORM);
    await findCodeEditor();
    const chooser = await screen.findByRole("combobox", { name: "Fields of" });
    return { api, user, chooser };
  }

  it("are those of the user's latest trade first, raw included, with their values", async () => {
    const { user, chooser } = await openWithTrades({ accountId: "UXXXXXXX", "Trade ID": 5 });
    expect(chooser).toHaveValue("IBKR · flex · MINE");
    const raw = within(
      screen.getByRole("region", { name: "raw: what the broker sent, IBKR · flex" }),
    );
    expect(raw.getByText("raw.accountId")).toBeInTheDocument();
    expect(raw.getByText('"UXXXXXXX"')).toBeInTheDocument();

    await user.click(chooser);
    await user.click(screen.getByRole("option", { name: /^Crypto/ }));
    expect(await screen.findByText('"BTC/EUR"')).toBeInTheDocument();
    expect(screen.queryByText('"UXXXXXXX"')).not.toBeInTheDocument();
  });

  it("are put into the code where the cursor is, by their full path", async () => {
    const { user } = await openWithTrades({ "Trade ID": 5 });
    await writeCode("return [");
    await user.click(button("Insert $context.trade.symbol"));
    await user.click(button('Insert $context.trade.raw["Trade ID"]'));

    expect(await readCode()).toBe('return [$context.trade.symbol, $context.trade.raw["Trade ID"]');
    expect((await findCodeEditor()).hasFocus).toBe(true);
    expect(
      screen.getByText('$context.trade.raw["Trade ID"] was inserted in your code'),
    ).toBeInTheDocument();
  });

  it("are put after the last value of the example at first", async () => {
    const { user } = await openWithTrades({});
    await user.click(button("Insert $context.trade.fee"));
    expect(await readCode()).toContain("  relay.broker,\n  $context.trade.fee\n];");
  });

  it("can be searched", async () => {
    const { user } = await openWithTrades({ accountId: "UXXXXXXX" });
    await user.type(screen.getByRole("textbox", { name: "Find a field" }), "ACCOUNT");
    expect(screen.getByText("raw.accountId", { exact: false })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /symbol/ })).not.toBeInTheDocument();
    await user.type(screen.getByRole("textbox", { name: "Find a field" }), "zzz");
    expect(screen.getByText("No field has this in its name.")).toBeInTheDocument();
  });

  it("say what raw holds of a trade with several fills", async () => {
    await openWithTrades({}, 2);
    expect(screen.getByText(/^This trade has 2 fills\./)).toHaveTextContent(
      "raw is from the first one, while price, volume, cost and fee cover them all.",
    );
  });

  it("show HTML of a broker as text", async () => {
    await openWithTrades({ [HTML]: HTML });
    expect(screen.getByText(JSON.stringify(HTML))).toBeInTheDocument();
    expect(document.querySelector("img")).toBeNull();
  });

  it("are those of the samples before the first trade", async () => {
    await openNewForm();
    expect(
      screen.getByText(/^No trade received yet\. You can use the samples below\./),
    ).toBeInTheDocument();
    expect(screen.getByRole("combobox", { name: "Fields of" })).toHaveValue(
      "Stock, bought · IBKR flex",
    );
  });

  it("can be loaded again, while the code can be written without them", async () => {
    const api = installFakeApi({ notifiers: [] });
    api.respondOnce("GET /sandbox-code/preview-trades", {
      status: 500,
      body: { error: "Server broke" },
    });
    const { user } = renderConsole(NEW_FORM);
    expect(await screen.findByText("Could not load your trades.")).toBeInTheDocument();
    await writeCode("return [1];");
    await user.click(button("Try again"));
    expect(await screen.findByRole("combobox", { name: "Fields of" })).toBeInTheDocument();
    expect(await readCode()).toBe("return [1];");
  });

  it("no longer hold the trades of a relay that stops keeping them", async () => {
    const { api, user, chooser } = await openWithTrades({ accountId: "UXXXXXXX" });
    const keeps = screen.getByRole("switch", {
      name: /^Keep the latest trades of IBKR for the preview/,
    });
    expect(keeps).toBeChecked();
    expect(keeps).toHaveAccessibleName(
      /A setting of the relay, shared by all your notifiers\. .*Turning it off deletes them\.$/,
    );

    api.respondOnce("PATCH /relays/ibkr", {
      status: 429,
      body: { error: "Too many changes" },
      headers: { "Retry-After": "60" },
    });
    await user.click(keeps);
    expect(
      await screen.findByText("Too many changes. You can try again in 60 seconds."),
    ).toBeInTheDocument();
    expect(keeps).toBeChecked();

    await user.click(keeps);
    await waitFor(() => {
      expect(keeps).not.toBeChecked();
    });
    expect(api.callsTo("PATCH /relays/ibkr").at(-1)?.body).toEqual({ keepsLatestTrade: false });
    expect(chooser).toHaveValue("Stock, bought · IBKR flex");
    expect(screen.getByText(/RelayPort does not keep your latest trades/)).toBeInTheDocument();
  });
});

describe("the code box", () => {
  it("names a field that does not exist, with its line, and lets it be saved", async () => {
    const { api, user, popups } = await openNewForm();
    await fillForm(user, popups);
    await writeCode("const { trade } = $context;\nreturn [trade.simbol];");
    expect(await screen.findByText(/has no field/)).toHaveTextContent(
      "Line 2: the trade has no field simbol, so it is always empty.",
    );
    expect(document.querySelector(".cm-unknownField")).toHaveTextContent("simbol");

    await user.click(button("Add notifier"));
    await screen.findByRole("link", { name: "Journal" });
    expect(api.callsTo("POST /notifiers")).toHaveLength(1);
  });

  it("counts the bytes, and refuses too many before anything is sent", async () => {
    const { api, user } = await openNewForm();
    await writeCode("é".repeat(MAX_CODE_BYTES / 2 + 1));
    expect(screen.getByText("10,242 of 10,240 bytes")).toBeInTheDocument();

    await user.click(button("Run preview"));
    expect(await screen.findByText("The code is longer than 10,240 bytes")).toBeInTheDocument();
    expect(await screen.findByRole("textbox", { name: "Code" })).toBeInvalid();
    expect(api.callsTo(PREVIEW)).toHaveLength(0);
  });
});

describe("the preview", () => {
  const trade = {
    relayId: "ibkr",
    broker: "ibkr" as const,
    source: "flex" as const,
    symbol: "MINE",
    timestamp: "2026-01-05T10:30:00",
    fillCount: 1,
    sampleName: null,
    isMadeUp: false,
  };

  async function runPreview(
    prepare: (api: FakeApi) => void = () => undefined,
    options?: Parameters<typeof installFakeApi>[0],
  ) {
    const page = await openNewForm(options);
    prepare(page.api);
    await page.user.click(button("Run preview"));
    return page;
  }

  it("shows the user's trades first, marks a made-up one, then the samples", async () => {
    const api = installFakeApi({ notifiers: [] });
    api.latestTrades.ibkr = [
      { isMadeUp: false, context: makeContext({ symbol: "MINE" }) },
      {
        isMadeUp: true,
        context: makeContext({ symbol: "FAKE", source: "commissionReportEvent" }),
      },
    ];
    const { user } = renderConsole(NEW_FORM);
    await findCodeEditor();
    await user.click(button("Run preview"));

    const table = await screen.findByRole("table", { name: "Rows of the preview" });
    expect(
      within(table)
        .getAllByRole("rowheader")
        .map((cell) => cell.textContent),
    ).toEqual([
      "IBKR · flex · MINE",
      "IBKR · commissionReportEvent · FAKE (made up)",
      "Sample: Stock, bought",
      "Sample: Crypto",
    ]);
    expect(screen.getByText("Nothing is written to your sheet.")).toBeInTheDocument();
  });

  it("numbers the columns, and shows every kind of cell as text", async () => {
    await runPreview((api) => {
      api.runCode = () => ({
        results: [
          { trade, cells: [HTML, 1.5, true, null], error: null },
          { trade: { ...trade, fillCount: 2 }, cells: ["=1+1"], error: null },
        ],
      });
    });
    const table = within(await screen.findByRole("table"));
    expect(table.getAllByRole("columnheader").map((cell) => cell.textContent)).toEqual([
      "Trade",
      "1",
      "2",
      "3",
      "4",
    ]);
    const [, first, second] = table.getAllByRole("row");
    expect(
      within(first as HTMLElement)
        .getAllByRole("cell")
        .map((cell) => cell.textContent),
    ).toEqual([HTML, "1.5", "TRUE", ""]);
    expect(second).toHaveTextContent("=1+1");
    expect(document.querySelector("img")).toBeNull();
    expect(screen.getByText(/^When a trade has several fills,/)).toBeInTheDocument();
  });

  it("shows the line of an error on one trade, and the rows of the others", async () => {
    await runPreview((api) => {
      api.runCode = () => ({
        results: [
          { trade, cells: null, error: { message: `TypeError ${HTML}`, line: 3 } },
          { trade, cells: ["fine"], error: null },
        ],
        leftOutTradeCount: 2,
      });
    });
    expect(await screen.findByText(`Line 3: TypeError ${HTML}`)).toBeInTheDocument();
    expect(screen.getByRole("cell", { name: "fine" })).toBeInTheDocument();
    expect(screen.getByText("1 row. The code failed on 1 trade")).toBeInTheDocument();
    expect(
      screen.getByText(
        "2 of your latest trades were left out: a preview runs a limited number of trades.",
      ),
    ).toBeInTheDocument();
    expect(document.querySelector("img")).toBeNull();
  });

  it.each([
    [{ message: "Unexpected token", line: 2 }, "Line 2: Unexpected token"],
    [{ message: "The code took too long", line: null }, "The code took too long"],
  ])("shows one error and no table when the code did not run", async (error, text) => {
    await runPreview((api) => {
      api.runCode = () => ({ results: [], error });
    });
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("The code did not run");
    expect(alert).toHaveTextContent(text);
    expect(screen.queryByRole("table")).not.toBeInTheDocument();
  });

  it.each([
    [503, undefined, "The sandbox is not running", "The sandbox is not running"],
    [429, "20", "Too many previews", "Too many previews. You can try again in 20 seconds."],
  ])("says why there is none (%i), and keeps the code", async (status, wait, error, text) => {
    await runPreview((api) => {
      api.respondOnce(PREVIEW, {
        status,
        body: { error },
        ...(wait === undefined ? {} : { headers: { "Retry-After": wait } }),
      });
    });
    expect(await screen.findByText(text)).toBeInTheDocument();
    expect(await readCode()).toBe(STARTING_CODE);
  });

  it("puts a refusal of the code on the code", async () => {
    await runPreview((api) => {
      api.respondOnce(PREVIEW, {
        status: 400,
        body: { error: "Invalid request", fields: { sandboxCode: "The code is too long" } },
      });
    });
    expect(await screen.findByText("The code is too long")).toBeInTheDocument();
    expect(await screen.findByRole("textbox", { name: "Code" })).toBeInvalid();
    expect(screen.queryByText("Invalid request")).not.toBeInTheDocument();
  });

  it("says that it is old once the code changed, until it runs again", async () => {
    const { user } = await runPreview();
    await screen.findByRole("table");
    const isOld = "The code changed since this preview. Run it again.";
    expect(screen.queryByText(isOld)).not.toBeInTheDocument();

    await writeCode("return [2];");
    expect(await screen.findByText(isOld)).toBeInTheDocument();
    await user.click(button("Run preview"));
    await waitFor(() => {
      expect(screen.queryByText(isOld)).not.toBeInTheDocument();
    });
  });

  it("marks the lines it failed on, for the code that it ran only", async () => {
    const { api, user } = await openNewForm();
    const code = "const a = 1;\nfail();\nreturn [a];";
    await writeCode(code);
    api.runCode = () => ({
      results: [
        { trade, cells: null, error: { message: "no", line: 2 } },
        { trade, cells: null, error: { message: "no", line: 40 } },
      ],
    });
    await user.click(button("Run preview"));
    await screen.findByRole("table");
    expect(screen.getByText("Line 2: the preview failed here.")).toBeInTheDocument();
    expect(await readMarkedLines()).toEqual(["fail();"]);

    await writeCode(`${code}\n`);
    expect(screen.queryByText(/the preview failed here/)).not.toBeInTheDocument();
    expect(await readMarkedLines()).toEqual([]);
  });

  it("runs on the trades of the chosen relays only", async () => {
    const { api, user } = await openNewForm({
      notifiers: [],
      relays: [envRelay("ibkr"), envRelay("kraken")],
    });
    await user.click(screen.getByRole("radio", { name: "Only selected relays" }));
    await user.click(screen.getByRole("checkbox", { name: "Kraken" }));
    expect(screen.queryByRole("switch", { name: /latest trades of IBKR/ })).not.toBeInTheDocument();
    await user.click(button("Run preview"));
    await screen.findByRole("table");
    expect(api.callsTo(PREVIEW)[0]?.body).toEqual({
      sandboxCode: STARTING_CODE,
      relays: ["kraken"],
    });

    await user.click(screen.getByRole("radio", { name: /^All relays/ }));
    expect(
      await screen.findByText("The relays changed since this preview. Run it again."),
    ).toBeInTheDocument();
  });

  it("is a list of cards on a phone, with the fields folded", async () => {
    vi.spyOn(window, "matchMedia").mockImplementation(
      (query) =>
        ({
          matches: query.includes("max-width"),
          media: query,
          addEventListener: () => undefined,
          removeEventListener: () => undefined,
        }) as unknown as MediaQueryList,
    );
    const api = installFakeApi({ notifiers: [] });
    const { user } = renderConsole(NEW_FORM);
    await findCodeEditor();
    const showFields = await screen.findByRole("button", { name: "Show the trade's fields" });
    expect(showFields).toHaveAttribute("aria-expanded", "false");
    await user.click(showFields);
    expect(button("Hide the trade's fields")).toHaveAttribute("aria-expanded", "true");
    expect(await screen.findByRole("combobox", { name: "Fields of" })).toBeInTheDocument();

    api.runCode = () => ({ results: [{ trade, cells: ["one", "two"], error: null }] });
    await user.click(button("Run preview"));
    expect(await screen.findByText("IBKR · flex · MINE")).toBeInTheDocument();
    expect(screen.getByText("two")).toBeInTheDocument();
    expect(screen.queryByRole("table")).not.toBeInTheDocument();
  });
});

describe("a save the server refuses", () => {
  it.each([
    ["name", () => screen.getByLabelText(/^Name/)],
    ["settings.connectionId", fileField],
    ["settings.fileId", fileField],
    ["settings.sheetId", () => screen.getByRole("combobox", { name: /^Sheet/ })],
    ["settings.sandboxCode", () => screen.getByRole("textbox", { name: "Code" })],
    ["settings.keepUnsentDays", () => screen.getByLabelText(/^Keep unsent trades for/)],
  ])("because of %s shows it there, as text, and goes there", async (field, getControl) => {
    const { api, user, popups } = await openNewForm();
    await fillForm(user, popups);
    const message = `Refused ${HTML}`;
    api.respondOnce("POST /notifiers", {
      status: 400,
      body: { error: "Invalid request", fields: { [field]: message } },
    });
    await user.click(button("Add notifier"));

    expect(await screen.findByText(message)).toBeInTheDocument();
    const control = getControl();
    expect(control).toHaveAttribute("aria-invalid", "true");
    expect(control).toHaveAccessibleDescription(expect.stringContaining(message) as string);
    await waitFor(() => {
      expect(control).toHaveFocus();
    });
    expect(screen.queryByText("Invalid request")).not.toBeInTheDocument();
    expect(document.querySelector("img")).toBeNull();
  });

  it.each([
    [
      { status: 400, body: { error: "x", fields: { "settings.other": "Odd" } } },
      "settings.other: Odd",
    ],
    [
      {
        status: 409,
        body: { error: "This notifier was changed meanwhile. Reload it and try again" },
      },
      "This notifier was changed meanwhile. Reload it and try again",
    ],
    [
      {
        status: 429,
        body: { error: "Too many changes" },
        headers: { "Retry-After": "120" },
      },
      "Too many changes. You can try again in 2 minutes.",
    ],
    [{ status: 503, body: { error: "The sandbox is busy" } }, "The sandbox is busy"],
  ])("for another reason shows it at the top", async (canned, text) => {
    const { api, user } = await openSavedForm();
    await sheetField();
    await writeCode("return [1];");
    api.respondOnce("PATCH /notifiers/s1", canned);
    await user.click(button("Save changes"));

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(text);
    await waitFor(() => {
      expect(alert).toHaveFocus();
    });
    expect(await readCode()).toBe("return [1];");
  });

  it("because the access just ended offers the repairs", async () => {
    const { api, user } = await openSavedForm();
    await sheetField();
    await writeCode("return [1];");
    api.google.accounts = [makeGoogleAccount({ endedAt: "2026-05-01T00:00:00Z" })];
    api.respondOnce("PATCH /notifiers/s1", {
      status: 400,
      body: { error: "Invalid request", fields: { "settings.connectionId": ACCESS_ENDED } },
    });
    await user.click(button("Save changes"));
    await waitFor(() => {
      expect(button("Reconnect Google")).toBeInTheDocument();
    });
  });
});

describe("the test row", () => {
  it("comes after the file and the sheet, and before the code", async () => {
    await openSavedForm();
    const test = await screen.findByRole("group", { name: "Test connection" });
    const controls = [
      fileField(),
      await sheetField(),
      within(test).getByRole("button", { name: "Add test row to sheet" }),
      screen.getByRole("textbox", { name: "Code" }),
    ];
    const inPageOrder = [...controls].sort((a, b) =>
      a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING ? -1 : 1,
    );
    expect(controls).toEqual(inPageOrder);
  });

  it("is not offered before both a file and a sheet are chosen", async () => {
    const { user, popups } = await openNewForm();
    const findTest = () => screen.queryByRole("group", { name: "Test connection" });
    expect(findTest()).not.toBeInTheDocument();
    await chooseFile(user, popups);
    await sheetField();
    expect(findTest()).not.toBeInTheDocument();

    await chooseSheet(user, "Fills");
    expect(findTest()).toBeInTheDocument();
    // Another file has other sheets.
    await user.click(button("Choose another Google Sheet"));
    await screen.findByText(/^Finish in Google's window/);
    returnFromGoogle(popups.at(-1)?.address ?? "", {
      code: `${SECRET_MARK}-code`,
      picked_file_ids: "file-10",
    });
    await waitFor(() => {
      expect(findTest()).not.toBeInTheDocument();
    });
  });

  it.each([
    ["is gone", []],
    ["was protected", [{ id: 0, title: "Journal sheet", isHidden: false, isProtected: true }]],
  ])("is not offered for a saved sheet that %s", async (_reason, sheets) => {
    await openSavedForm(undefined, {
      prepare: (api) => {
        api.google.sheets = sheets;
      },
    });
    expect(await sheetField()).toHaveAccessibleDescription(/Choose another one\.$/);
    expect(screen.queryByRole("group", { name: "Test connection" })).not.toBeInTheDocument();
  });

  it("is not offered while the account has no access", async () => {
    const { api, user } = await openSavedForm();
    await screen.findByRole("group", { name: "Test connection" });
    // The sheets were read before the access ended.
    api.google.accounts = [makeGoogleAccount({ endedAt: "2026-05-01T00:00:00Z" })];
    api.respondOnce("POST /notifiers/s1/test", {
      status: 400,
      body: { error: "Invalid request", fields: { "settings.connectionId": ACCESS_ENDED } },
    });
    await user.click(button("Add test row to sheet"));
    await waitFor(() => {
      expect(button("Reconnect Google")).toBeInTheDocument();
    });
    expect(screen.queryByRole("group", { name: "Test connection" })).not.toBeInTheDocument();
  });

  it("needs neither a name, nor code that is finished, nor a number of days", async () => {
    const { api, user, popups } = await openNewForm();
    await chooseFile(user, popups);
    await chooseSheet(user, "Fills");
    await writeCode("");
    await user.clear(screen.getByLabelText(/^Keep unsent trades for/));
    await user.click(button("Add test row to sheet"));

    expect(await screen.findByText("Test row added")).toBeInTheDocument();
    expect(screen.queryByText("Give the notifier a name")).not.toBeInTheDocument();
    expect(api.callsTo("POST /notifiers/test")[0]?.body).toMatchObject({
      settings: { connectionId: "connection-1", fileId: "file-9", sheetId: 7 },
    });
    // Saving still needs them.
    await user.click(button("Add notifier"));
    expect(await screen.findByText("Give the notifier a name")).toBeInTheDocument();
    expect(api.callsTo("POST /notifiers")).toHaveLength(0);
  });

  it("sends the new sheet of a saved notifier, and none of its other changes", async () => {
    const saved = makeGoogleSheetNotifier();
    const { api, user } = await openSavedForm(saved);
    await sheetField();
    await user.clear(screen.getByLabelText(/^Name/));
    await writeCode("return [");
    await user.click(button("Add test row to sheet"));
    await screen.findByText("Test row added");
    await chooseSheet(user, "Fills");
    await user.click(button("Add test row to sheet"));
    await screen.findByText("Test row added");

    const { connectionId, fileId, sandboxCode, keepUnsentDays, saveLastCodeError } = saved.settings;
    // Without a change it tests what is stored.
    expect(api.callsTo("POST /notifiers/s1/test").map((call) => call.body ?? null)).toEqual([
      null,
      {
        type: "google_sheet",
        settings: {
          connectionId,
          fileId,
          sheetId: 7,
          sandboxCode,
          keepUnsentDays,
          saveLastCodeError,
        },
      },
    ]);
  });

  it("keeps its result while the code changes, and loses it with another sheet", async () => {
    const { user } = await openSavedForm();
    await sheetField();
    await user.click(button("Add test row to sheet"));
    expect(await screen.findByText("Test row added")).toBeInTheDocument();
    await writeCode("return [1];");
    await user.type(screen.getByLabelText(/^Name/), " 2");
    expect(screen.getByText("Test row added")).toBeInTheDocument();

    await chooseSheet(user, "Fills");
    expect(screen.queryByText("Test row added")).not.toBeInTheDocument();
  });

  it("shows that it can take a while, then why it failed", async () => {
    const { api, user } = await openSavedForm();
    await sheetField();
    api.testResult = { ok: false, detail: `Google refused ${HTML}`, durationMs: 5 };
    const release = api.holdOnce("POST /notifiers/s1/test");
    await user.click(button("Add test row to sheet"));
    expect(
      await screen.findByText("Adding the row. This can take up to 15 seconds."),
    ).toBeInTheDocument();
    release();
    expect(await screen.findByText("The test row was not added")).toBeInTheDocument();
    expect(screen.getByText(new RegExp("Google refused <img"))).toBeInTheDocument();
    expect(document.querySelector("img")).toBeNull();
  });

  it("goes to the debug inbox while that is on, and the form says so", async () => {
    await openSavedForm(undefined, {
      prepare: (api) => {
        api.debugOverrideActive = true;
      },
    });
    expect(
      await screen.findByText(
        /The debug inbox is on: the row goes there, and Google is not contacted\./,
      ),
    ).toBeInTheDocument();
  });
});

describe("editing a Google Sheet notifier", () => {
  it("sends the whole choice when a part of it changed, and nothing else", async () => {
    const saved = makeGoogleSheetNotifier();
    const { api, user } = await openSavedForm(saved);
    expect(await sheetField()).toHaveValue("Journal sheet");
    await writeCode("return ['new'];");
    await user.click(button("Save changes"));

    await waitFor(() => {
      expect(screen.getByTestId("location")).toHaveTextContent(/^\/$/);
    });
    const { connectionId, fileId, sheetId, keepUnsentDays, saveLastCodeError } = saved.settings;
    expect(api.callsTo("PATCH /notifiers/s1")[0]?.body).toEqual({
      type: "google_sheet",
      settings: {
        connectionId,
        fileId,
        sheetId,
        keepUnsentDays,
        saveLastCodeError,
        sandboxCode: "return ['new'];",
      },
    });
  });

  it("shows the last problem as text", async () => {
    await openSavedForm(
      makeGoogleSheetNotifier({
        lastProblem: { at: new Date().toISOString(), message: `The sheet ${HTML} is gone` },
      }),
    );
    expect(await screen.findByRole("note", { name: /^Last problem/ })).toHaveTextContent(
      `The sheet ${HTML} is gone`,
    );
    expect(document.querySelector("img")).toBeNull();
  });

  describe("the last error of the code", () => {
    // Its dialog is over the drawer, and Escape closes the dialog only.
    beforeEach(renderBetweenKeyListeners);
    afterEach(() => {
      vi.restoreAllMocks();
    });

    const AT = "2026-06-01T11:00:00Z";
    const lastCodeError = {
      whatFailed: `The code failed for the trade of ${HTML}`,
      message: `TypeError: ${HTML} is not a function`,
      line: 3,
      stack: [
        { functionName: "toPrice", line: 3 },
        { functionName: null, line: 9 },
      ],
      codeLines: [
        { line: 3, text: `  return trade.${HTML}();\u202e` },
        { line: 9, text: `return ["${"x".repeat(300)}"];` },
      ],
      at: AT,
    };
    const failed = (overrides: Partial<GoogleSheetNotifier> = {}) =>
      makeGoogleSheetNotifier({
        lastProblem: { at: AT, message: "The code failed for a trade" },
        lastCodeError,
        ...overrides,
      });
    const link = () => screen.findByRole("button", { name: "See the last error of the code" });

    it.each([
      ["with a problem", {}],
      ["with a pause to come", { pausesAt: "2026-06-09T11:00:00Z" }],
      ["with a pause", { enabled: false, pausedByRelayPort: { at: AT, afterDays: 7 } }],
    ])("opens from the note %s, as text", async (_, overrides) => {
      const { user, api } = await openSavedForm(failed(overrides));
      const note = await screen.findByRole("note");
      expect(note).toHaveTextContent(
        /The code failed for a trade\. See the last error of the code/,
      );
      // Nothing that it quotes is shown before the user asks for it.
      expect(note).not.toHaveTextContent("toPrice");

      await user.click(await link());
      const dialog = await screen.findByRole("dialog", { name: "Last error of the code" });
      expect(dialog).toHaveTextContent(`The code failed for the trade of ${HTML}.`);
      expect(dialog).toHaveTextContent(`TypeError: ${HTML} is not a function`);
      expect(
        within(dialog)
          .getAllByRole("listitem")
          .map((item) => item.textContent),
      ).toEqual([
        // As it was when it ran, without what would reorder it, and cut.
        `Line 3, in toPrice(): return trade.${HTML}();\\u202e`,
        `Line 9: return ["${"x".repeat(191)}…`,
      ]);
      expect(document.querySelector("img")).toBeNull();

      await user.keyboard("{Escape}");
      await waitFor(() => {
        expect(
          screen.queryByRole("dialog", { name: "Last error of the code" }),
        ).not.toBeInTheDocument();
      });
      // The form stays. The link is inside the form, and is no button that saves it.
      expect(api.callsTo("PATCH /notifiers/s1")).toEqual([]);
      expect(await link()).toHaveFocus();
    });

    it.each([
      ["the line alone when the calls and its text are not known", 3, ["Line 3"]],
      ["no line when none is known", null, []],
    ])("shows %s", async (_, line, lines) => {
      const { user } = await openSavedForm(
        failed({ lastCodeError: { ...lastCodeError, stack: [], codeLines: [], line } }),
      );
      await user.click(await link());
      const dialog = await screen.findByRole("dialog", { name: "Last error of the code" });
      expect(
        within(dialog)
          .queryAllByRole("listitem")
          .map((item) => item.textContent),
      ).toEqual(lines);
      expect(within(dialog).queryByText(/^Where it happened/) !== null).toBe(lines.length > 0);
    });

    describe("in the code", () => {
      const CODE = "const symbol = $context.trade.symbol;\n\nfail(symbol);\nreturn [symbol];";
      const NOTE = /^Line \d+: the last error of the code came from here\.$/;
      const failedOnLine3 = (overrides: Partial<GoogleSheetNotifier> = {}) =>
        failed({
          settings: { ...makeGoogleSheetNotifier().settings, sandboxCode: CODE },
          lastCodeError: {
            ...lastCodeError,
            stack: [{ functionName: null, line: 3 }],
            codeLines: [{ line: 3, text: "fail(symbol);" }],
          },
          ...overrides,
        });
      const showButton = () => screen.queryByRole("button", { name: "Show in the code" });

      it("marks its line, in words too, until that line changes", async () => {
        await openSavedForm(failedOnLine3());
        const note = await screen.findByText(NOTE);
        expect(note).toHaveTextContent("Line 3: ");
        expect(await readMarkedLines()).toEqual(["fail(symbol);"]);
        expect(screen.getByRole("textbox", { name: "Code" })).toHaveAccessibleDescription(
          /Line 3: the last error of the code came from here/,
        );

        await writeCode(`// A note\n${CODE}`);
        expect(screen.getByText(NOTE)).toHaveTextContent("Line 4: ");
        expect(await readMarkedLines()).toEqual(["fail(symbol);"]);

        await writeCode(CODE.replace("fail(symbol)", "work(symbol)"));
        expect(screen.queryByText(NOTE)).not.toBeInTheDocument();
        expect(await readMarkedLines()).toEqual([]);

        await writeCode(CODE);
        expect(screen.getByText(NOTE)).toHaveTextContent("Line 3: ");
        expect(await readMarkedLines()).toEqual(["fail(symbol);"]);
      });

      it.each([
        ["with a problem", {}],
        ["with a pause", { enabled: false, pausedByRelayPort: { at: AT, afterDays: 7 } }],
      ])("is where the dialog leads to, from a note %s", async (_, overrides) => {
        const { user } = await openSavedForm(failedOnLine3(overrides));
        await writeCode(`// A note\n${CODE}`);
        await user.click(await link());
        await user.click(await screen.findByRole("button", { name: "Show in the code" }));
        await waitFor(() => {
          expect(
            screen.queryByRole("dialog", { name: "Last error of the code" }),
          ).not.toBeInTheDocument();
        });
        const { state } = await findCodeEditor();
        expect(state.doc.lineAt(state.selection.main.head).number).toBe(4);
        expect(screen.getByRole("textbox", { name: "Code" })).toHaveFocus();
      });

      it("is not offered once the line changed", async () => {
        const { user } = await openSavedForm(failedOnLine3());
        await writeCode("return [1];");
        await user.click(await link());
        await screen.findByRole("dialog", { name: "Last error of the code" });
        expect(showButton()).not.toBeInTheDocument();
      });
    });

    it("has no link when there is none", async () => {
      await openSavedForm(failed({ lastCodeError: null }));
      expect(await screen.findByRole("note", { name: /^Last problem/ })).toHaveTextContent(
        "The code failed for a trade.",
      );
      expect(screen.queryByRole("button", { name: /last error/ })).not.toBeInTheDocument();
    });

    it("is no longer saved once the user turns that off, and the form says what it can hold", async () => {
      const { api, user } = await openSavedForm(failed());
      const saves = await screen.findByLabelText("Save the last error of the code");
      expect(saves).toBeChecked();
      expect(screen.getByText(/can quote values from a trade/)).toBeInTheDocument();
      await user.click(saves);
      expect(screen.getByText(/you only see that it failed/)).toBeInTheDocument();
      await user.click(button("Save changes"));
      await waitFor(() => {
        expect(api.callsTo("PATCH /notifiers/s1")[0]?.body).toMatchObject({
          settings: { saveLastCodeError: false },
        });
      });
    });
  });

  describe("the trades that wait after a problem", () => {
    const TRY = "POST /notifiers/s1/try-waiting-trades";
    const failing = (overrides: Partial<GoogleSheetNotifier> = {}) =>
      makeGoogleSheetNotifier({
        lastProblem: { at: new Date().toISOString(), message: "You cannot edit this file" },
        waitingTradeCount: 3,
        ...overrides,
      });
    /** The callout, which comes once the file is checked. */
    const findProblem = async () =>
      within(await screen.findByRole("note", { name: /^Last problem/ }));

    it("are tried when asked, and the problem goes once they are written", async () => {
      const { api, user } = await openSavedForm(failing(), {
        prepare: (fake) => {
          fake.outcomeOfTry = { lastProblem: null, waitingTradeCount: 0 };
        },
      });
      await user.click((await findProblem()).getByRole("button", { name: "Try again now" }));
      expect(await screen.findByText("The waiting trades were written.")).toBeInTheDocument();
      expect(screen.queryByRole("note", { name: /^Last problem/ })).not.toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Try again now" })).not.toBeInTheDocument();
      expect(api.callsTo(TRY)).toHaveLength(1);
    });

    it("say that it works again while the rest is being written", async () => {
      const { user } = await openSavedForm(failing(), {
        prepare: (fake) => {
          fake.outcomeOfTry = { lastProblem: null, waitingTradeCount: 1 };
        },
      });
      await user.click((await findProblem()).getByRole("button", { name: "Try again now" }));
      expect(
        await screen.findByText("It works again: the waiting trades are being written."),
      ).toBeInTheDocument();
      expect(screen.queryByRole("note", { name: /^Last problem/ })).not.toBeInTheDocument();
    });

    it("are not said to be written when only the problem is gone", async () => {
      const { user } = await openSavedForm(failing(), {
        prepare: (fake) => {
          fake.outcomeOfTry = { lastProblem: null };
        },
      });
      await user.click((await findProblem()).getByRole("button", { name: "Try again now" }));
      expect(
        await screen.findByText(/^The waiting trades are being tried\. Close this form/),
      ).toBeInTheDocument();
      expect(screen.queryByText(/It works again/)).not.toBeInTheDocument();
    });

    it("show the new problem when the try failed again", async () => {
      const { user } = await openSavedForm(failing(), {
        prepare: (fake) => {
          fake.outcomeOfTry = {
            lastProblem: { at: new Date(Date.now() + 1000).toISOString(), message: "Still no" },
          };
        },
      });
      await user.click((await findProblem()).getByRole("button", { name: "Try again now" }));
      const problem = await findProblem();
      expect(await problem.findByRole("status")).toHaveTextContent(
        "Tried again, and it failed again.",
      );
      expect(problem.getByText("Still no.")).toBeInTheDocument();
      expect(problem.getByRole("button", { name: "Try again now" })).toBeInTheDocument();
    });

    it("say where to look when the try shows nothing in time", async () => {
      const { user } = await openSavedForm(failing());
      await user.click((await findProblem()).getByRole("button", { name: "Try again now" }));
      expect(await (await findProblem()).findByRole("status")).toHaveTextContent(
        "The waiting trades are being tried. Close this form to see on the dashboard",
      );
    });

    it("say that the try takes time while it is going on", async () => {
      let release: () => void = () => undefined;
      const { user } = await openSavedForm(failing(), {
        prepare: (fake) => {
          release = fake.holdOnce(TRY);
        },
      });
      await user.click((await findProblem()).getByRole("button", { name: "Try again now" }));
      expect(
        await (await findProblem()).findByText("Trying. This can take up to 10 seconds."),
      ).toBeInTheDocument();
      release();
      expect(await (await findProblem()).findByRole("status")).toBeInTheDocument();
    });

    it("say why they are not tried", async () => {
      const refusal =
        "The last write is still going on or got no answer, so its trades may already be written. The next try comes on its own";
      const { user } = await openSavedForm(failing(), {
        prepare: (api) => {
          api.respondOnce(TRY, { status: 409, body: { error: refusal } });
        },
      });
      await user.click((await findProblem()).getByRole("button", { name: "Try again now" }));
      expect(await (await findProblem()).findByRole("alert")).toHaveTextContent(refusal);
      expect((await findProblem()).queryByRole("status")).not.toBeInTheDocument();
    });

    it("cannot be tried when none waits", async () => {
      await openSavedForm(failing({ waitingTradeCount: 0 }));
      expect(
        (await findProblem()).queryByRole("button", { name: "Try again now" }),
      ).not.toBeInTheDocument();
    });

    it("cannot be tried while the notifier is off", async () => {
      await openSavedForm(failing({ enabled: false }));
      expect(
        (await findProblem()).queryByRole("button", { name: "Try again now" }),
      ).not.toBeInTheDocument();
    });

    it("leave the word to the check of the file while it is refused", async () => {
      const refusal = "This Google account can only view this Google Sheet";
      const { user } = await openSavedForm(
        failing({ lastProblem: { at: new Date().toISOString(), message: refusal } }),
        {
          prepare: (api) => {
            api.respondOnce(SHEETS, { status: 400, body: { error: refusal } });
          },
        },
      );
      // Said once, with the one button that checks the file again.
      expect(await screen.findByText(refusal)).toBeInTheDocument();
      expect(screen.queryByRole("note", { name: /^Last problem/ })).not.toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Try again now" })).not.toBeInTheDocument();

      await user.click(button("Try again"));
      expect(await sheetField()).toHaveValue("Journal sheet");
      expect(
        (await findProblem()).getByRole("button", { name: "Try again now" }),
      ).toBeInTheDocument();
    });

    it("leave the word to the account while its access has ended", async () => {
      await openSavedForm(failing(), { endedAt: "2026-05-01T00:00:00Z" });
      expect(
        await screen.findByText("RelayPort no longer has access to this Google account."),
      ).toBeInTheDocument();
      expect(screen.queryByRole("note", { name: /^Last problem/ })).not.toBeInTheDocument();
    });

    it("leave the word to the account while it is not connected", async () => {
      await openSavedForm(failing(), {
        prepare: (api) => {
          api.google.accounts = [];
        },
      });
      expect(
        await screen.findByText(
          "This Google account is not connected. Choose the Google Sheet again.",
        ),
      ).toBeInTheDocument();
      expect(screen.queryByRole("note", { name: /^Last problem/ })).not.toBeInTheDocument();
    });

    it("can be tried when their number is not known", async () => {
      await openSavedForm(failing({ waitingTradeCount: null }));
      expect(
        (await findProblem()).getByRole("button", { name: "Try again now" }),
      ).toBeInTheDocument();
    });
  });

  describe("a pause by RelayPort", () => {
    const paused = (overrides: Partial<GoogleSheetNotifier> = {}) =>
      makeGoogleSheetNotifier({
        enabled: false,
        pausedByRelayPort: { at: "2026-06-01T12:00:00Z", afterDays: 7 },
        lastProblem: { at: "2026-06-01T11:00:00Z", message: "You cannot edit this file" },
        waitingTradeCount: 12,
        ...overrides,
      });
    const PAUSED = { name: "RelayPort paused this notifier on 1 June" };

    const COMING = { name: /^Will be paused after 2 Jun, / };
    const aboutToBePaused = (overrides: Partial<GoogleSheetNotifier> = {}) =>
      paused({
        enabled: true,
        pausedByRelayPort: null,
        pausesAt: "2026-06-02T12:00:00Z",
        ...overrides,
      });

    it("is explained in one callout, with the problem to fix", async () => {
      const { api } = await openSavedForm(paused());
      const note = await screen.findByRole("note", PAUSED);
      expect(note).toHaveTextContent(/Last problem, .+ ago: You cannot edit this file/);
      expect(note).toHaveTextContent(
        "No trade could be written for 7 days. New trades are not added to the sheet, now or later. Fix the problem, then turn the notifier on. The 12 trades that still wait are written if you do so before their time is up.",
      );
      // The other callouts come once the file is checked.
      expect(await sheetField()).toHaveValue("Journal sheet");
      expect(screen.getAllByText(/You cannot edit this file/)).toHaveLength(1);
      expect(screen.getAllByRole("note")).toHaveLength(1);
      expect(screen.queryByRole("button", { name: "Try again now" })).not.toBeInTheDocument();
      // Google's checks are limited: two parts of the form share this one.
      expect(api.callsTo(SHEETS)).toHaveLength(1);
    });

    it("is explained while the account has no access too", async () => {
      await openSavedForm(paused(), { endedAt: "2026-05-01T00:00:00Z" });
      expect(await screen.findByRole("note", PAUSED)).toBeInTheDocument();
    });

    it("names what to check when no problem is known", async () => {
      await openSavedForm(paused({ lastProblem: null }));
      const note = await screen.findByRole("note", PAUSED);
      expect(note).toHaveTextContent("Check the Google account, the sheet and your code");
      expect(note).not.toHaveTextContent("Last problem");
    });

    it("ends when the notifier is turned on and saved", async () => {
      const { api, user } = await openSavedForm(paused());
      await user.click(await screen.findByRole("switch", { name: /^Enabled/ }));
      await user.click(button("Save changes"));
      await waitFor(() => {
        expect(api.callsTo("PATCH /notifiers/s1")[0]?.body).toEqual({
          type: "google_sheet",
          enabled: true,
        });
      });
    });

    it("to come is said in one callout, with the problem and what prevents it", async () => {
      await openSavedForm(aboutToBePaused());
      expect(await sheetField()).toHaveValue("Journal sheet");
      const note = screen.getByRole("note", COMING);
      expect(note).toHaveTextContent(/Last problem, .+ ago: You cannot edit this file/);
      expect(note).toHaveTextContent("One written trade is enough to keep it running.");
      expect(screen.getAllByRole("note")).toHaveLength(1);
    });

    it("to come ends with a try that writes the trades", async () => {
      const { user } = await openSavedForm(aboutToBePaused(), {
        prepare: (fake) => {
          fake.outcomeOfTry = { lastProblem: null, pausesAt: null, waitingTradeCount: 0 };
        },
      });
      const note = within(await screen.findByRole("note", COMING));
      await user.click(await note.findByRole("button", { name: "Try again now" }));
      expect(await screen.findByText("The waiting trades were written.")).toBeInTheDocument();
      expect(screen.queryByRole("note")).not.toBeInTheDocument();
    });

    it("to come stays after a try that failed again", async () => {
      const { user } = await openSavedForm(aboutToBePaused(), {
        prepare: (fake) => {
          fake.outcomeOfTry = {
            lastProblem: { at: new Date().toISOString(), message: "Still no" },
          };
        },
      });
      const note = within(await screen.findByRole("note", COMING));
      await user.click(await note.findByRole("button", { name: "Try again now" }));
      expect(await note.findByRole("status")).toHaveTextContent(
        "Tried again, and it failed again.",
      );
      expect(screen.getByRole("note", COMING)).toHaveTextContent("Still no");
    });

    it("to come offers no try while the account has no access", async () => {
      await openSavedForm(aboutToBePaused(), { endedAt: "2026-05-01T00:00:00Z" });
      expect(
        await screen.findByText("RelayPort no longer has access to this Google account."),
      ).toBeInTheDocument();
      expect(screen.getByRole("note", COMING)).toHaveTextContent("You cannot edit this file");
      expect(screen.queryByRole("button", { name: "Try again now" })).not.toBeInTheDocument();
    });

    it("by hand needs no explanation", async () => {
      await openSavedForm(paused({ pausedByRelayPort: null }));
      expect(await screen.findByRole("note", { name: /^Last problem/ })).toBeInTheDocument();
      expect(screen.queryByRole("note", PAUSED)).not.toBeInTheDocument();
    });
  });

  describe("the trades that wait for a limit", () => {
    const limitWait = { limit: "writes_per_minute", until: "2026-06-01T12:00:00Z" } as const;

    it("are nothing to worry about", async () => {
      await openSavedForm(makeGoogleSheetNotifier({ limitWait, waitingTradeCount: 40 }));
      expect(await screen.findByRole("note", { name: "Waiting" })).toHaveTextContent(
        "40 trades wait. Too many rows were sent in the last minute. They are written shortly. Nothing is wrong, and you do not have to do anything.",
      );
      expect(screen.queryByRole("button", { name: "Try again now" })).not.toBeInTheDocument();
    });

    it("are not written shortly while the notifier is off", async () => {
      await openSavedForm(
        makeGoogleSheetNotifier({ limitWait, waitingTradeCount: 40, enabled: false }),
      );
      expect(await sheetField()).toHaveValue("Journal sheet");
      expect(screen.queryByRole("note", { name: "Waiting" })).not.toBeInTheDocument();
    });

    it("were not tried when the user asks for it", async () => {
      const { user } = await openSavedForm(
        makeGoogleSheetNotifier({
          lastProblem: { at: new Date().toISOString(), message: "You cannot edit this file" },
          waitingTradeCount: 3,
        }),
        {
          prepare: (fake) => {
            fake.outcomeOfTry = { limitWait };
          },
        },
      );
      await user.click(await screen.findByRole("button", { name: "Try again now" }));
      expect(await screen.findByText(/^Not tried yet, because too many rows/)).toBeInTheDocument();
      expect(screen.getByRole("note", { name: "Waiting" })).toBeInTheDocument();
    });
  });

  it("says what fewer days do to the trades that wait, and what is kept elsewhere", async () => {
    const saved = makeGoogleSheetNotifier({ waitingTradeCount: 4 });
    const { user } = await openSavedForm(saved);
    const days = screen.getByLabelText(/^Keep unsent trades for/);
    expect(screen.getByText(/tries again for this long/)).toBeInTheDocument();
    expect(
      screen.getByText(
        /a log of all fills, kept for 30 days\. .* It holds what RelayPort knows of each fill and trade, such as the symbol, side, volume, price, cost, fee, time, and order and execution numbers, but not the raw data of your broker\.$/,
      ),
    ).toBeInTheDocument();

    await user.clear(days);
    await user.type(days, "2");
    expect(
      screen.getByText(
        "This also applies to trades that already wait. When you save, those older than 2 days are given up.",
      ),
    ).toBeInTheDocument();

    // No days is the switch's to say, not a number: the key does nothing.
    await user.clear(days);
    await user.type(days, "0");
    expect(days).toHaveValue("");
    await user.type(days, "07");
    expect(days).toHaveValue("7 days");
    // Nor can the days pass the most.
    await user.clear(days);
    await user.type(days, "31");
    expect(days).toHaveValue("3 days");
    await user.type(days, "0");
    expect(days).toHaveValue("30 days");
  });

  it("does not save without a number of days while unsent trades are kept", async () => {
    const { api, user } = await openSavedForm();
    await user.clear(screen.getByLabelText(/^Keep unsent trades for/));
    await user.click(button("Save changes"));
    expect(await screen.findByText("Enter a number of days from 1 to 30")).toBeInTheDocument();
    expect(api.callsTo("PATCH /notifiers/s1")).toEqual([]);
  });

  it("keeps no unsent trade once that is turned off, and says what it means", async () => {
    const saved = makeGoogleSheetNotifier({ waitingTradeCount: 4 });
    const { api, user } = await openSavedForm(saved);
    const keeps = screen.getByRole("switch", { name: "Save the trade and try again" });
    expect(keeps).toBeChecked();
    expect(
      screen.getByText(/After that, the trade is deleted from the database/),
    ).toBeInTheDocument();

    await user.click(keeps);
    expect(screen.queryByLabelText(/^Keep unsent trades for/)).not.toBeInTheDocument();
    expect(
      screen.getByText("When you save, all 4 trades that wait are given up."),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/^Each trade is sent once and not saved for later/),
    ).toBeInTheDocument();
    // What is kept elsewhere is said either way.
    expect(
      screen.getByText(
        /a log of all fills, kept for 30 days\. .* It holds what RelayPort knows of each fill and trade, such as the symbol, side, volume, price, cost, fee, time, and order and execution numbers, but not the raw data of your broker\.$/,
      ),
    ).toBeInTheDocument();

    await user.click(button("Save changes"));
    await waitFor(() => {
      expect(api.callsTo("PATCH /notifiers/s1")).toHaveLength(1);
    });
    expect(api.callsTo("PATCH /notifiers/s1")[0]?.body).toMatchObject({
      settings: { keepUnsentDays: 0 },
    });
  });

  it("proposes the days it had when unsent trades are kept again", async () => {
    const { user } = await openSavedForm();
    const keeps = screen.getByRole("switch", { name: "Save the trade and try again" });
    await user.click(keeps);
    await user.click(keeps);
    expect(screen.getByLabelText(/^Keep unsent trades for/)).toHaveValue("30 days");
  });

  it("opens with the switch off for a notifier that keeps none", async () => {
    const saved = makeGoogleSheetNotifier();
    saved.settings.keepUnsentDays = 0;
    const { user } = await openSavedForm(saved);
    const keeps = screen.getByRole("switch", { name: "Save the trade and try again" });
    expect(keeps).not.toBeChecked();
    expect(screen.queryByLabelText(/^Keep unsent trades for/)).not.toBeInTheDocument();

    await user.click(keeps);
    expect(screen.getByLabelText(/^Keep unsent trades for/)).toHaveValue("7 days");
  });

  it("has the preview button directly under the code, in its column", async () => {
    await openSavedForm();
    const column = button("Run preview").parentElement?.parentElement;
    expect(column).toContainElement(screen.getByText(/of 10,240 bytes$/));
    // After the count of bytes, which ends the code box.
    expect(column).toHaveTextContent(/bytes\s*Run preview/);
  });
});

describe("the controls of the form", () => {
  it("all have a name", async () => {
    const { user } = await openSavedForm(makeGoogleSheetNotifier({ relays: ["ibkr"] }));
    await sheetField();
    await user.click(button("Run preview"));
    await screen.findByRole("table", { name: "Rows of the preview" });
    const drawer = within(screen.getByRole("dialog", { name: "Journal" }));
    const controls = (
      ["button", "textbox", "combobox", "switch", "radio", "checkbox", "link"] as const
    ).flatMap((role) => drawer.queryAllByRole(role));

    expect(controls.length).toBeGreaterThan(20);
    // The arrows of the number of days are for the mouse: the field has the arrow keys.
    const reached = controls.filter((control) => control.tabIndex !== -1);
    for (const control of reached) expect(control).toHaveAccessibleName();
  });

  it("can all be reached with the Tab key, the code box included", async () => {
    const { user } = await openNewForm();
    const drawer = screen.getByRole("dialog", { name: "Add Google Sheet notifier" });
    screen.getByLabelText(/^Name/).focus();
    const seen = new Set<Element>();
    for (let step = 0; step < 80 && !seen.has(button("Add notifier")); step += 1) {
      await user.tab();
      if (document.activeElement !== null) seen.add(document.activeElement);
    }
    for (const name of ["Choose a Google Sheet", "Run preview", "Cancel"]) {
      expect(seen).toContain(button(name));
    }
    expect(seen).toContain(await screen.findByRole("textbox", { name: "Code" }));
    expect(drawer).toContainElement(document.activeElement as HTMLElement);
  });
});
