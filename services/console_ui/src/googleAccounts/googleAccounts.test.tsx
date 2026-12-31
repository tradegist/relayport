import { act, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { FakeApi } from "../test/fakeApi";
import { installFakeApi, makeGoogleSheetNotifier } from "../test/fakeApi";
import {
  FakePopup,
  installFakePopups,
  makeGoogleAccount,
  returnFromGoogle,
  SECRET_MARK,
} from "../test/fakeGoogle";
import { renderConsole } from "../test/render";
import { openSignInChannel } from "./signIn/signInChannel";
import { SIGN_IN_LIFETIME_MS } from "./signIn/useGoogleSignIn";

const EMAIL = "person@example.com";
const SIGN_IN = "POST /google/sign-in";
const WAITING = "Finish in Google's window. If you closed it, start again.";

afterEach(() => {
  vi.useRealTimers();
});

/** A console with one Google account, used by one notifier, whose access ended. */
function installEndedAccount(): FakeApi {
  const api = installFakeApi({ notifiers: [makeGoogleSheetNotifier()] });
  api.google.accounts = [makeGoogleAccount({ endedAt: "2026-05-01T00:00:00Z" })];
  return api;
}

async function findAccount(email = EMAIL) {
  return within(await screen.findByRole("article", { name: email }));
}

/** Render the dashboard and click a repair. Returns what the test goes on with. */
async function startRepair(button = "Reconnect Google") {
  const popups = installFakePopups();
  const { user } = renderConsole("/");
  await user.click((await findAccount()).getByRole("button", { name: button }));
  await screen.findByText(WAITING);
  const popup = popups[0];
  if (popup === undefined) throw new Error("No window was opened");
  return { user, popups, popup };
}

describe("the Google accounts on the dashboard", () => {
  it("show on a notifier that the access of its account ended", async () => {
    installEndedAccount();
    renderConsole("/");
    const row = (await screen.findByRole("link", { name: "Journal" })).closest("tr");
    if (row === null) throw new Error("The notifier is not in a table row");
    expect(await within(row).findByText("Access ended")).toBeInTheDocument();
    expect(
      within(row).getByText(
        "Google ended the access of its account. Reconnect it under Google accounts",
      ),
    ).toBeInTheDocument();
  });

  it("say nothing about a notifier's account when the accounts could not be read", async () => {
    const api = installFakeApi({ notifiers: [makeGoogleSheetNotifier()] });
    api.respondOnce("GET /google/connections", { status: 500, body: { error: "Broken" } });
    api.respondOnce("GET /google/connections", { status: 500, body: { error: "Broken" } });
    renderConsole("/");
    expect(await screen.findByText("Could not load your Google accounts")).toBeInTheDocument();
    const row = (await screen.findByRole("link", { name: "Journal" })).closest("tr");
    if (row === null) throw new Error("The notifier is not in a table row");
    expect(within(row).getByText("No deliveries yet")).toBeInTheDocument();
  });

  it("are not mentioned while there is none", async () => {
    const api = installFakeApi();
    renderConsole("/");
    expect(await screen.findByText("1 configured")).toBeInTheDocument();
    await waitFor(() => {
      expect(api.callsTo("GET /google/connections")).toHaveLength(1);
    });
    expect(screen.queryByText("Google accounts")).not.toBeInTheDocument();
  });

  it("name the notifiers that use each, and offer no repair while they work", async () => {
    const api = installFakeApi({
      notifiers: [
        makeGoogleSheetNotifier(),
        makeGoogleSheetNotifier({ id: "s2", name: "Options" }),
      ],
    });
    api.google.accounts = [
      makeGoogleAccount(),
      makeGoogleAccount({ id: "connection-2", email: "other@example.com" }),
    ];
    renderConsole("/");

    const used = await findAccount();
    expect(used.getByText("Connected")).toBeInTheDocument();
    expect(used.getByText("Used by: Journal, Options")).toBeInTheDocument();
    expect(used.queryByRole("button", { name: "Reconnect Google" })).not.toBeInTheDocument();
    expect(
      (await findAccount("other@example.com")).getByText("Not used by any notifier"),
    ).toBeInTheDocument();
  });

  it("offer another try when they cannot be loaded", async () => {
    const api = installFakeApi();
    api.google.accounts = [makeGoogleAccount()];
    api.respondOnce("GET /google/connections", { status: 500, body: { error: "Server broke" } });
    const { user } = renderConsole("/");

    expect(await screen.findByText("Could not load your Google accounts")).toBeInTheDocument();
    expect(screen.getByText("Server broke")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect((await findAccount()).getByText("Connected")).toBeInTheDocument();
    expect(screen.queryByText("Server broke")).not.toBeInTheDocument();
  });

  it("show HTML in a name or an address as text", async () => {
    const html = '<img src=x onerror="alert(1)">';
    const api = installFakeApi({ notifiers: [makeGoogleSheetNotifier({ name: html })] });
    api.google.accounts = [makeGoogleAccount({ email: `${html}@example.com` })];
    renderConsole("/");

    expect(await screen.findByText(`Used by: ${html}`)).toBeInTheDocument();
    expect(screen.getByText(`${html}@example.com`)).toBeInTheDocument();
    expect(document.querySelector("img")).toBeNull();
  });
});

describe("an account whose access ended", () => {
  it("is repaired by reconnecting it", async () => {
    const api = installEndedAccount();
    const { popup } = await startRepair();
    expect(api.callsTo(SIGN_IN)[0]?.body).toEqual({
      purpose: "reconnect",
      connectionId: "connection-1",
    });

    const visit = returnFromGoogle(popup.address);

    expect(await screen.findByText(`${EMAIL} is connected again`)).toBeInTheDocument();
    expect(screen.getByText(/Those of a paused notifier keep waiting/)).toBeInTheDocument();
    // Google's window is told, and closes.
    await waitFor(() => {
      expect(visit.getState()).toMatchObject({ isReceived: true });
    });
    const account = await findAccount();
    expect(await account.findByText("Connected")).toBeInTheDocument();
    expect(account.queryByText("Access ended")).not.toBeInTheDocument();
    expect(screen.queryByText(WAITING)).not.toBeInTheDocument();
    // What last went wrong with its notifiers may be over.
    expect(api.callsTo("GET /notifiers").length).toBeGreaterThan(1);
  });

  it("is repaired by choosing any Google Sheet, when its files are gone", async () => {
    const api = installEndedAccount();
    const { popup } = await startRepair("Choose any Google Sheet");
    expect(api.callsTo(SIGN_IN)[0]?.body).toEqual({
      purpose: "choose_spreadsheet",
      connectionId: "connection-1",
    });

    returnFromGoogle(popup.address);

    expect(await screen.findByText(`${EMAIL} is connected again`)).toBeInTheDocument();
    expect(await (await findAccount()).findByText("Connected")).toBeInTheDocument();
    // The notifier keeps its own file.
    expect(api.callsTo("PATCH /notifiers/s1")).toEqual([]);
  });

  it("stays ended when another account was chosen, and says so", async () => {
    const api = installEndedAccount();
    api.google.signsInAs = "other@example.com";
    const { popup } = await startRepair("Choose any Google Sheet");

    returnFromGoogle(popup.address);

    expect(await screen.findByText("You chose another Google account")).toBeInTheDocument();
    expect(screen.getByText(/other@example.com is connected now/)).toBeInTheDocument();
    expect((await findAccount()).getByText("Access ended")).toBeInTheDocument();
    expect(await screen.findByRole("article", { name: "other@example.com" })).toBeInTheDocument();
  });

  it("names the files that are refused, and those that could not be checked", async () => {
    const api = installEndedAccount();
    api.google.fileProblems = [
      {
        notifierId: "s1",
        notifierName: "Journal",
        wasChecked: true,
        message: "This <b>Google Sheet</b> is in the bin. Restore it or choose another one",
      },
      {
        notifierId: "s2",
        notifierName: "Options",
        wasChecked: false,
        message: "This Google Sheet could not be checked. If rows are missing, choose it again",
      },
    ];
    const { user, popup } = await startRepair();
    returnFromGoogle(popup.address);

    const alert = within(await screen.findByRole("status", { name: /look at these warnings/ }));
    expect(alert.getByText(/^This <b>Google Sheet<\/b> is in the bin/)).toBeInTheDocument();
    expect(alert.getByText(/could not be checked/)).toBeInTheDocument();
    expect(alert.getByRole("link", { name: "Journal" })).toHaveAttribute("href", "/notifiers/s1");

    // It stays until the user has read it.
    await user.click(alert.getByRole("button", { name: "Dismiss" }));
    expect(screen.queryByText(/look at these warnings/)).not.toBeInTheDocument();
  });
});

describe("Google's window", () => {
  it("opens empty and cut off from this page, then goes to Google", async () => {
    installEndedAccount();
    const { popup } = await startRepair();

    expect(popup.document.body.textContent).toBe("Opening Google…");
    expect(popup.opener).toBeNull();
    expect(popup.addresses).toHaveLength(1);
    expect(popup.address).toMatch(/^https:\/\/accounts\.google\.com\//);
  });

  it("is opened before RelayPort is asked for the address", async () => {
    const api = installEndedAccount();
    const callsWhenOpened: number[] = [];
    vi.spyOn(window, "open").mockImplementation(() => {
      callsWhenOpened.push(api.callsTo(SIGN_IN).length);
      return new FakePopup() as unknown as Window;
    });
    const { user } = renderConsole("/");
    await user.click((await findAccount()).getByRole("button", { name: "Reconnect Google" }));
    await screen.findByText(WAITING);
    expect(callsWhenOpened).toEqual([0]);
  });

  it("says so when the browser blocks it, and uses no sign-in", async () => {
    const api = installEndedAccount();
    vi.spyOn(window, "open").mockReturnValue(null);
    const { user } = renderConsole("/");
    await user.click((await findAccount()).getByRole("button", { name: "Reconnect Google" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(/Allow pop-ups for this site/);
    expect(api.callsTo(SIGN_IN)).toEqual([]);
    const popups = installFakePopups();
    await user.click(screen.getByRole("button", { name: "Start again" }));
    expect(await screen.findByText(WAITING)).toBeInTheDocument();
    expect(popups).toHaveLength(1);
  });

  it.each([
    [429, "Too many Google sign-ins — try again later", { "Retry-After": "600" }, "in 10 minutes"],
    [429, "Too many Google sign-ins — try again later", { "Retry-After": "40" }, "in 40 seconds"],
    [409, "Google is not set up on this RelayPort", {}, "not set up"],
    [502, "Google refuses this RelayPort. Its administrator was told", {}, "refuses"],
  ])("closes when there is no address to go to (%i)", async (status, error, headers, shown) => {
    const api = installEndedAccount();
    const popups = installFakePopups();
    api.respondOnce(SIGN_IN, { status, body: { error }, headers });
    const { user } = renderConsole("/");
    await user.click((await findAccount()).getByRole("button", { name: "Reconnect Google" }));

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(error);
    expect(alert).toHaveTextContent(shown);
    expect(popups[0]?.closed).toBe(true);
    expect(popups[0]?.addresses).toEqual([]);
  });

  it("closed before Google's address came is noticed", async () => {
    installEndedAccount();
    const popup = new FakePopup();
    vi.spyOn(window, "open").mockImplementation(() => {
      popup.closed = true;
      return popup as unknown as Window;
    });
    const { user } = renderConsole("/");
    await user.click((await findAccount()).getByRole("button", { name: "Reconnect Google" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("window was closed");
    expect(popup.addresses).toEqual([]);
  });

  it("closed halfway leaves the way to start again, and is never claimed to be closed", async () => {
    installEndedAccount();
    const { user, popup, popups } = await startRepair();
    // Also what a browser reports of a window that is open at Google.
    popup.closed = true;
    expect(screen.getByText(WAITING)).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Start again" }));
    await waitFor(() => {
      expect(popups[1]?.addresses).toHaveLength(1);
    });
    // The first attempt no longer counts, the second does.
    returnFromGoogle(popup.address, { error: "access_denied" });
    returnFromGoogle(popups[1]?.address ?? "");
    expect(await screen.findByText(`${EMAIL} is connected again`)).toBeInTheDocument();
  });

  it("can be given up, and a late end is then ignored", async () => {
    const api = installEndedAccount();
    const { user, popup } = await startRepair();
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByText(WAITING)).not.toBeInTheDocument();

    const visit = returnFromGoogle(popup.address);
    await waitFor(() => {
      expect(visit.getState()).toMatchObject({ step: "ended" });
    });
    // The account is connected all the same: the next refresh shows it.
    expect(api.google.accounts[0]?.endedAt).toBeNull();
    await user.click(screen.getByRole("button", { name: "Refresh" }));
    expect(await (await findAccount()).findByText("Connected")).toBeInTheDocument();
    expect(screen.queryByText(`${EMAIL} is connected again`)).not.toBeInTheDocument();
  });

  it("that takes more than ten minutes ends the wait", async () => {
    installEndedAccount();
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const { popup } = await startRepair();
    act(() => {
      vi.advanceTimersByTime(SIGN_IN_LIFETIME_MS);
    });
    expect(screen.getByRole("alert")).toHaveTextContent("This took longer than 10 minutes");
    expect(popup.closed).toBe(false);
  });

  it.each([
    [{ error: "access_denied" }, "You cancelled at Google. Nothing was changed."],
    [{ error: "server_error" }, "Google reported a problem. Nothing was changed. Start again."],
  ])("that comes back with an error says so (%o)", async (parameters, message) => {
    installEndedAccount();
    const { user, popup } = await startRepair();
    returnFromGoogle(popup.address, parameters);
    expect(await screen.findByRole("alert")).toHaveTextContent(message);

    await user.click(screen.getByRole("button", { name: "Dismiss" }));
    expect(
      (await findAccount()).getByRole("button", { name: "Reconnect Google" }),
    ).toBeInTheDocument();
  });

  it("shows why RelayPort refused the sign-in", async () => {
    const api = installEndedAccount();
    api.google.signsInAs = "other@example.com";
    const { popup } = await startRepair();
    returnFromGoogle(popup.address);
    expect(await screen.findByRole("alert")).toHaveTextContent(/another Google account than/);
  });

  it("whose session ended meanwhile shows the login", async () => {
    const api = installEndedAccount();
    const { popup } = await startRepair();
    api.signedIn = false;
    returnFromGoogle(popup.address);
    expect(await screen.findByLabelText(/^User name/)).toBeInTheDocument();
  });

  it("of another attempt changes nothing here", async () => {
    installEndedAccount();
    const { popup } = await startRepair();
    const other = openSignInChannel(() => undefined);
    const received = vi.fn();
    const witness = openSignInChannel(received);
    other.send({ kind: "ended", attemptId: "attempt-99", end: { kind: "cancelled" } });
    await waitFor(() => {
      expect(received).toHaveBeenCalled();
    });
    other.close();
    witness.close();
    expect(screen.getByText(WAITING)).toBeInTheDocument();
    // Nor did it answer for it.
    expect(received).toHaveBeenCalledTimes(1);

    returnFromGoogle(popup.address);
    expect(await screen.findByText(`${EMAIL} is connected again`)).toBeInTheDocument();
  });

  it("leaves no code and no state in the page or in the browser's storage", async () => {
    installEndedAccount();
    const { popup } = await startRepair();
    returnFromGoogle(popup.address);
    await screen.findByText(`${EMAIL} is connected again`);
    expect(document.documentElement.innerHTML).not.toContain(SECRET_MARK);
    expect(window.localStorage).toHaveLength(0);
    expect(window.sessionStorage).toHaveLength(0);
  });
});

describe("disconnecting an account", () => {
  async function openConfirmation(api: FakeApi) {
    api.google.accounts = [makeGoogleAccount()];
    const { user } = renderConsole("/");
    await user.click(await screen.findByRole("button", { name: `Disconnect ${EMAIL}` }));
    return {
      user,
      dialog: within(await screen.findByRole("dialog", { name: `Disconnect ${EMAIL}?` })),
    };
  }

  it("names the notifiers that stop, then disconnects", async () => {
    const api = installFakeApi({
      notifiers: [
        makeGoogleSheetNotifier(),
        makeGoogleSheetNotifier({ id: "s2", name: "Options" }),
      ],
    });
    const { user, dialog } = await openConfirmation(api);
    expect(
      dialog.getByText("These notifiers will stop writing to their sheets"),
    ).toBeInTheDocument();
    expect(dialog.getByText("Journal, Options")).toBeInTheDocument();
    expect(dialog.getByText(/choose a Google Sheet in each one/)).toBeInTheDocument();
    expect(api.callsTo("DELETE /google/connections/connection-1")).toEqual([]);

    await user.click(dialog.getByRole("button", { name: "Disconnect account" }));
    await waitFor(() => {
      expect(screen.queryByText("Google accounts")).not.toBeInTheDocument();
    });
    expect(api.google.accounts).toEqual([]);
  });

  it("then shows on its notifier that nothing can be written, whatever was delivered", async () => {
    const api = installFakeApi({ notifiers: [makeGoogleSheetNotifier()] });
    api.deliverySummaries = {
      s1: {
        lastState: "delivered",
        lastAt: new Date().toISOString(),
        retryingCount: 0,
        notDeliveredLast24hCount: 0,
      },
    };
    const { user, dialog } = await openConfirmation(api);
    const row = (await screen.findByRole("link", { name: "Journal" })).closest("tr");
    if (row === null) throw new Error("The notifier is not in a table row");
    expect(within(row).getByText("Healthy")).toBeInTheDocument();

    await user.click(dialog.getByRole("button", { name: "Disconnect account" }));
    expect(await within(row).findByText("Not connected")).toBeInTheDocument();
    expect(
      within(row).getByText("Its Google account was disconnected. Choose the Google Sheet again"),
    ).toBeInTheDocument();
    expect(within(row).queryByText("Healthy")).not.toBeInTheDocument();
  });

  it("speaks of one notifier when there is one", async () => {
    const { dialog } = await openConfirmation(
      installFakeApi({ notifiers: [makeGoogleSheetNotifier()] }),
    );
    expect(dialog.getByText("This notifier will stop writing to the sheet")).toBeInTheDocument();
    expect(dialog.getByText(/open it and choose a Google Sheet/)).toBeInTheDocument();
  });

  it("can be cancelled", async () => {
    const api = installFakeApi();
    const { user, dialog } = await openConfirmation(api);
    expect(dialog.getByText(/No notifier uses this account/)).toBeInTheDocument();
    await user.click(dialog.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    // The keyboard goes on where it was.
    await waitFor(() => {
      expect(screen.getByRole("button", { name: `Disconnect ${EMAIL}` })).toHaveFocus();
    });
    expect(api.google.accounts).toHaveLength(1);
  });

  it("says why it failed, and stays open", async () => {
    const api = installFakeApi();
    const { user, dialog } = await openConfirmation(api);
    api.respondOnce("DELETE /google/connections/connection-1", {
      status: 429,
      body: { error: "Too many calls to Google" },
    });
    await user.click(dialog.getByRole("button", { name: "Disconnect account" }));
    expect(
      await dialog.findByText(`Could not disconnect ${EMAIL}: Too many calls to Google`),
    ).toBeInTheDocument();
  });

  it("succeeds when another tab was faster", async () => {
    const api = installFakeApi();
    const { user, dialog } = await openConfirmation(api);
    api.google.accounts = [];
    await user.click(dialog.getByRole("button", { name: "Disconnect account" }));
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
  });
});
