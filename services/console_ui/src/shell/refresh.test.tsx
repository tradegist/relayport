import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import { NOTIFIERS_KEY } from "../api/queries/notifiers";
import type { FakeApi } from "../test/fakeApi";
import {
  installFakeApi,
  makeGoogleSheetNotifier,
  makeNotifier,
  TEST_PASSWORD,
  TEST_SIGN_IN_NAME,
} from "../test/fakeApi";
import { makeGoogleAccount } from "../test/fakeGoogle";
import { renderConsole } from "../test/render";

const NOTIFIERS = "GET /notifiers";
const ACCOUNTS = "GET /google/connections";
const FILES = "GET /google/files";
const SHEETS = "POST /google/connections/connection-1/files/get-sheets";

const SHEET_FORM = "/notifiers/s1";

beforeAll(async () => {
  // Loaded here, so that no test waits for it on fake timers.
  await import("../components/codeEditor/CodeEditor");
});

beforeEach(() => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
});

afterEach(() => {
  showTab("visible");
  vi.useRealTimers();
});

/** A console with a webhook, and a sheet notifier whose account is connected. */
function installConsole(): FakeApi {
  const api = installFakeApi({ notifiers: [makeNotifier(), makeGoogleSheetNotifier()] });
  api.google.accounts = [makeGoogleAccount()];
  api.google.files = { "connection-1": [{ id: "file-1", name: "Journal", isViewOnly: false }] };
  return api;
}

async function pass(ms: number) {
  await act(() => vi.advanceTimersByTimeAsync(ms));
}

function showTab(state: "visible" | "hidden") {
  Object.defineProperty(document, "visibilityState", { configurable: true, get: () => state });
  act(() => {
    window.dispatchEvent(new Event("visibilitychange"));
  });
}

/** Counts the requests to each route from now on. */
function countFromNow(api: FakeApi) {
  const before = api.calls.length;
  return (route: string) =>
    api.calls.slice(before).filter((call) => `${call.method} ${call.path}` === route).length;
}

async function renderDashboard(api: FakeApi) {
  const rendered = renderConsole("/");
  await screen.findByText("Google accounts");
  expect(api.callsTo(NOTIFIERS)).toHaveLength(1);
  expect(api.callsTo(ACCOUNTS)).toHaveLength(1);
  return rendered;
}

function openForm(name: string) {
  fireEvent.click(screen.getByRole("link", { name }));
}

async function openSheetForm() {
  openForm("Journal");
  await screen.findByRole("combobox", { name: "Sheet" });
  await pass(100);
}

function closeForm() {
  fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
}

/** Google ended the access, and a trade that was to be written found it. */
function endAccess(api: FakeApi) {
  api.google.accounts = [makeGoogleAccount({ endedAt: "2026-05-01T00:00:00Z" })];
  api.notifiers = [
    makeNotifier(),
    makeGoogleSheetNotifier({
      lastProblem: { message: "Google ended the access", at: "2026-05-01T00:00:00Z" },
    }),
  ];
}

describe("the dashboard", () => {
  it("reads the notifiers every 20 seconds and the accounts every 5 minutes", async () => {
    const api = installConsole();
    await renderDashboard(api);
    const count = countFromNow(api);
    await pass(60_500);
    expect([count(NOTIFIERS), count(ACCOUNTS)]).toEqual([3, 0]);
    await pass(4 * 60_000);
    expect([count(NOTIFIERS), count(ACCOUNTS)]).toEqual([15, 1]);
  });

  it("reads nothing while its tab is hidden, and both lists when it is shown", async () => {
    const api = installConsole();
    await renderDashboard(api);
    await pass(8_000);
    const count = countFromNow(api);
    showTab("hidden");
    await pass(10 * 60_000);
    expect([count(NOTIFIERS), count(ACCOUNTS)]).toEqual([0, 0]);
    showTab("visible");
    await pass(100);
    expect([count(NOTIFIERS), count(ACCOUNTS)]).toEqual([1, 1]);
  });

  it("shows that an access ended as soon as a notifier reports it", async () => {
    const api = installConsole();
    await renderDashboard(api);
    const account = within(screen.getByRole("article", { name: "person@example.com" }));
    expect(account.getByText("Connected")).toBeInTheDocument();
    endAccess(api);
    const count = countFromNow(api);
    await pass(20_500);
    expect(account.getByText("Access ended")).toBeInTheDocument();
    expect(account.queryByText("Connected")).not.toBeInTheDocument();
    // Once: the same problem is no reason to read them again.
    await pass(60_000);
    expect(count(ACCOUNTS)).toBe(1);
  });

  it("shows that an access works again as soon as the problem is over", async () => {
    const api = installConsole();
    endAccess(api);
    await renderDashboard(api);
    const account = within(screen.getByRole("article", { name: "person@example.com" }));
    expect(account.getByText("Access ended")).toBeInTheDocument();
    api.google.accounts = [makeGoogleAccount()];
    api.notifiers = [makeNotifier(), makeGoogleSheetNotifier()];
    await pass(20_500);
    expect(account.getByText("Connected")).toBeInTheDocument();
  });
});

describe("opening a form", () => {
  it("reads neither list again", async () => {
    const api = installConsole();
    await renderDashboard(api);
    await pass(8_000);
    const count = countFromNow(api);
    openForm("Prod hook");
    await screen.findByRole("textbox", { name: "Name" });
    await pass(60_000);
    expect([count(NOTIFIERS), count(ACCOUNTS)]).toEqual([0, 0]);
  });

  it("of a sheet checks its file at Google, and reads neither list again", async () => {
    const api = installConsole();
    await renderDashboard(api);
    await pass(8_000);
    const count = countFromNow(api);
    await openSheetForm();
    expect([count(NOTIFIERS), count(ACCOUNTS)]).toEqual([0, 0]);
    expect([count(FILES), count(SHEETS)]).toEqual([1, 1]);
  });

  it("finds out that the access ended, although the list still says connected", async () => {
    const api = installConsole();
    await renderDashboard(api);
    api.google.accounts = [makeGoogleAccount({ endedAt: "2026-05-01T00:00:00Z" })];
    api.respondOnce(SHEETS, { status: 409, body: { error: "The access ended" } });
    openForm("Journal");
    const form = within(await screen.findByRole("dialog"));
    expect(
      await form.findByText("RelayPort no longer has access to this Google account."),
    ).toBeInTheDocument();
  });

  it("from a link loads both lists", async () => {
    const api = installConsole();
    renderConsole(SHEET_FORM);
    expect(await screen.findByRole("combobox", { name: "Sheet" })).toBeInTheDocument();
    expect([api.callsTo(NOTIFIERS).length, api.callsTo(ACCOUNTS).length]).toEqual([1, 1]);
  });

  it("holds back what a problem has read again until it closes", async () => {
    const api = installConsole();
    const { queryClient } = await renderDashboard(api);
    await openSheetForm();
    endAccess(api);
    const count = countFromNow(api);
    // As a try of the waiting trades from the form does.
    await act(() => queryClient.invalidateQueries({ queryKey: NOTIFIERS_KEY }));
    await pass(1_000);
    expect([count(NOTIFIERS), count(ACCOUNTS)]).toEqual([1, 0]);
    closeForm();
    await pass(1_000);
    expect(count(ACCOUNTS)).toBe(1);
  });

  it("that waited behind a new sign-in reads both lists again", async () => {
    const api = installConsole();
    await renderDashboard(api);
    await openSheetForm();
    // The session ends: the next request finds it.
    api.signedIn = false;
    fireEvent.change(screen.getByRole("textbox", { name: "Name" }), { target: { value: "New" } });
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
    fireEvent.change(await screen.findByLabelText(/^User name/), {
      target: { value: TEST_SIGN_IN_NAME },
    });
    fireEvent.change(screen.getByLabelText(/^Password/), { target: { value: TEST_PASSWORD } });
    const count = countFromNow(api);
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));
    await screen.findByText("Google accounts");
    await waitFor(() => {
      expect([count(NOTIFIERS), count(ACCOUNTS)]).toEqual([1, 1]);
    });
  });
});

describe("the files of the accounts", () => {
  it("are read once for the forms opened within a minute", async () => {
    const api = installConsole();
    await renderDashboard(api);
    await openSheetForm();
    closeForm();
    await pass(30_000);
    const count = countFromNow(api);
    await openSheetForm();
    expect(count(FILES)).toBe(0);
    closeForm();
    await pass(60_000);
    await openSheetForm();
    expect(count(FILES)).toBe(1);
  });
});
