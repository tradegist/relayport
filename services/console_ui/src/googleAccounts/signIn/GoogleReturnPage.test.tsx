import { screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { installFakeApi } from "../../test/fakeApi";
import { returnFromGoogle, SECRET_MARK } from "../../test/fakeGoogle";
import { renderConsole } from "../../test/render";
import { GOOGLE_RETURN_PATH } from "./googleReturn";
import type { ReturnVisit } from "./returnVisit";
import { RECEIPT_WAIT_MS, startReturnVisit } from "./returnVisit";
import type { SignInChannel, SignInMessage } from "./signInChannel";
import { openSignInChannel } from "./signInChannel";

const ROUTE = "/google/return";
const COMPLETE = "POST /google/sign-in/complete";

/** Start a sign-in at the fake API, and return Google's address. */
async function startSignIn(api: ReturnType<typeof installFakeApi>): Promise<string> {
  const response = await api.fetch("/console/api/google/sign-in", {
    method: "POST",
    headers: { "X-RelayPort-Console": "1" },
    body: JSON.stringify({ purpose: "choose_spreadsheet" }),
  });
  return ((await response.json()) as { address: string }).address;
}

const openChannels: SignInChannel[] = [];

/** The page that asked for the sign-in. It says that it has the end, unless told not to. */
function listenAsTheConsole({ answers = true } = {}): SignInMessage[] {
  const received: SignInMessage[] = [];
  const channel = openSignInChannel((message) => {
    received.push(message);
    if (answers) channel.send({ kind: "received", attemptId: message.attemptId });
  });
  openChannels.push(channel);
  return received;
}

function spyOnClose() {
  return vi.spyOn(window, "close").mockImplementation(() => undefined);
}

afterEach(() => {
  for (const channel of openChannels.splice(0)) channel.close();
  vi.useRealTimers();
});

/** Render the page, and wait until it shows how the visit ended. */
async function renderEnd(visit: ReturnVisit): Promise<string> {
  renderConsole(ROUTE, visit);
  await waitFor(() => {
    expect(visit.getState().step).toBe("ended");
  });
  return (await screen.findByRole("status")).textContent;
}

describe("the return page", () => {
  it("connects the account, tells the console and closes", async () => {
    const api = installFakeApi();
    const close = spyOnClose();
    const received = listenAsTheConsole();
    const visit = returnFromGoogle(await startSignIn(api));
    renderConsole(ROUTE, visit);

    expect(screen.getByText("Connecting your Google account…")).toBeInTheDocument();
    expect(await screen.findByText("Done. You can close this window.")).toBeInTheDocument();
    await waitFor(() => {
      expect(close).toHaveBeenCalled();
    });
    expect(received).toMatchObject([
      { kind: "ended", attemptId: "attempt-1", end: { kind: "completed" } },
    ]);
    expect(api.callsTo(COMPLETE).map((call) => call.body)).toEqual([
      {
        state: `attempt-1.${SECRET_MARK}-state-1`,
        code: `${SECRET_MARK}-code`,
        fileId: "file-9",
      },
    ]);
  });

  it("never sends the code or the state to other windows, nor stores them", async () => {
    const api = installFakeApi();
    spyOnClose();
    const logged = (["log", "info", "warn", "error", "debug"] as const).map((level) =>
      vi.spyOn(console, level),
    );
    const post = vi.spyOn(BroadcastChannel.prototype, "postMessage");
    listenAsTheConsole();
    await renderEnd(returnFromGoogle(await startSignIn(api)));

    expect(post).toHaveBeenCalled();
    expect(JSON.stringify(post.mock.calls)).not.toContain(SECRET_MARK);
    expect(document.body.textContent).not.toContain(SECRET_MARK);
    expect(window.localStorage).toHaveLength(0);
    expect(window.sessionStorage).toHaveLength(0);
    for (const spy of logged) expect(spy).not.toHaveBeenCalled();
  });

  it("says so when no page asked for it any more, and stays open", async () => {
    const api = installFakeApi();
    const close = spyOnClose();
    const address = await startSignIn(api);
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const visit = returnFromGoogle(address);
    await vi.waitUntil(() => visit.getState().step === "ended");
    vi.advanceTimersByTime(RECEIPT_WAIT_MS);
    vi.useRealTimers();

    expect(await renderEnd(visit)).toBe(
      "Your Google account is connected, but the RelayPort page that asked for it is no longer open. Go back to RelayPort.",
    );
    expect(close).not.toHaveBeenCalled();
  });

  it("closes when the page that asked for it answers late", async () => {
    const api = installFakeApi();
    const close = spyOnClose();
    const received = listenAsTheConsole({ answers: false });
    const address = await startSignIn(api);
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const visit = returnFromGoogle(address);
    await vi.waitUntil(() => received.length > 0);
    vi.advanceTimersByTime(RECEIPT_WAIT_MS);
    vi.useRealTimers();
    renderConsole(ROUTE, visit);
    expect(await screen.findByText(/no longer open/)).toBeInTheDocument();

    const witness = vi.fn();
    openChannels.push(openSignInChannel(witness));
    openChannels[0]?.send({ kind: "received", attemptId: "another" });
    await waitFor(() => {
      expect(witness).toHaveBeenCalled();
    });
    expect(visit.getState()).toMatchObject({ isReceived: false });
    openChannels[0]?.send({ kind: "received", attemptId: "attempt-1" });
    expect(await screen.findByText("Done. You can close this window.")).toBeInTheDocument();
    await waitFor(() => {
      expect(close).toHaveBeenCalledTimes(1);
    });
  });

  it("explains itself when it was opened by hand, and asks the API nothing", async () => {
    const api = installFakeApi();
    const { user } = renderConsole(ROUTE, startReturnVisit({ kind: "empty" }));

    expect(screen.getByText(/There is nothing to finish here/)).toBeInTheDocument();
    expect(api.calls).toEqual([]);
    await user.click(screen.getByRole("link", { name: "Go to the console" }));
    expect(await screen.findByText("1 configured")).toBeInTheDocument();
  });

  it("explains itself when it is loaded again, without a visit", () => {
    installFakeApi();
    renderConsole(ROUTE);
    expect(screen.getByText(/There is nothing to finish here/)).toBeInTheDocument();
  });

  it("says that the user cancelled at Google, and tells the console", async () => {
    const api = installFakeApi();
    spyOnClose();
    const received = listenAsTheConsole();
    const text = await renderEnd(
      returnFromGoogle(await startSignIn(api), { error: "access_denied" }),
    );

    expect(text).toBe("You cancelled at Google. Nothing was changed. You can close this window.");
    expect(api.callsTo(COMPLETE)).toEqual([]);
    await waitFor(() => {
      expect(received).toEqual([
        { kind: "ended", attemptId: "attempt-1", end: { kind: "cancelled" } },
      ]);
    });
  });

  it("never shows the text of an error in the address", async () => {
    const api = installFakeApi();
    spyOnClose();
    listenAsTheConsole();
    const text = await renderEnd(
      returnFromGoogle(await startSignIn(api), {
        error: "<b>Call 555-0100</b>",
        error_description: "Call 555-0100",
      }),
    );

    expect(text).toBe(
      "Google reported a problem. Nothing was changed. Start again from RelayPort.",
    );
    expect(document.body.textContent).not.toContain("555-0100");
  });

  it("shows why RelayPort refused the sign-in, as text", async () => {
    const api = installFakeApi();
    spyOnClose();
    listenAsTheConsole();
    const address = await startSignIn(api);
    api.respondOnce(COMPLETE, { status: 400, body: { error: "<img src=x> was refused" } });

    expect(await renderEnd(returnFromGoogle(address))).toBe("<img src=x> was refused");
    expect(document.querySelector("img")).toBeNull();
  });

  it("says that the session ended, without showing the login in the window", async () => {
    const api = installFakeApi();
    spyOnClose();
    listenAsTheConsole();
    const address = await startSignIn(api);
    api.signedIn = false;

    expect(await renderEnd(returnFromGoogle(address))).toBe(
      "Your session ended. Go back to RelayPort, sign in and start again.",
    );
    expect(screen.getByTestId("location")).toHaveTextContent(ROUTE);
  });

  it("is where Google sends people back to", () => {
    expect(GOOGLE_RETURN_PATH).toBe(`/console${ROUTE}`);
  });
});
