import { completionStatus, startCompletion } from "@codemirror/autocomplete";
import { act, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";

import { findCodeEditor, readCode, writeCode } from "../../test/codeBox";
import type { FakeApi } from "../../test/fakeApi";
import {
  installFakeApi,
  makeContext,
  makeGoogleSheetNotifier,
  TEST_PASSWORD,
  TEST_SIGN_IN_NAME,
} from "../../test/fakeApi";
import { installFakePopups, makeGoogleAccount } from "../../test/fakeGoogle";
import { renderConsole } from "../../test/render";

const CODE = "return ['not saved yet'];";
const COVER = "Your session has ended. Sign in to continue. Your changes are still here.";
const QUESTION = "Discard your changes?";
const LOGIN = "Sign in with your user name and password.";

type User = ReturnType<typeof renderConsole>["user"];

beforeAll(async () => {
  await import("../../components/codeEditor/CodeEditor");
});

afterEach(() => {
  vi.useRealTimers();
});

/** The form of a saved notifier, with code that is not saved. */
async function openWithUnsavedCode() {
  const api = installFakeApi({ notifiers: [makeGoogleSheetNotifier()] });
  api.google.accounts = [makeGoogleAccount()];
  api.latestTrades.ibkr = [{ isMadeUp: false, context: makeContext({ symbol: "FIRST-USERS" }) }];
  const page = renderConsole("/notifiers/s1");
  await screen.findByRole("combobox", { name: "Fields of" });
  await writeCode(CODE);
  return { api, ...page };
}

async function endSession(api: FakeApi, user: User) {
  api.signedIn = false;
  await user.click(screen.getByRole("button", { name: "Run preview" }));
  await screen.findByText(COVER);
}

async function signIn(user: User) {
  await user.type(screen.getByLabelText(/^User name/), TEST_SIGN_IN_NAME);
  await user.type(screen.getByLabelText(/^Password/), TEST_PASSWORD);
  await user.click(screen.getByRole("button", { name: "Sign in" }));
}

function location() {
  return screen.getByTestId("location").textContent;
}

/** Whether the browser would ask before it closes or reloads the page. */
function isAskedBeforeClosing(): boolean {
  const event = new Event("beforeunload", { cancelable: true });
  window.dispatchEvent(event);
  return event.defaultPrevented;
}

describe("a session that ends while code is not saved", () => {
  it("covers the form, and gives it back to the same user", async () => {
    const { api, user, goBack } = await openWithUnsavedCode();
    await user.click(screen.getByRole("radio", { name: "Only selected relays" }));
    await endSession(api, user);

    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(screen.queryByRole("textbox", { name: "Code" })).not.toBeInTheDocument();
    await signIn(user);

    expect(await readCode()).toBe(CODE);
    expect(screen.getByRole("radio", { name: "Only selected relays" })).toBeChecked();
    expect(location()).toBe("/notifiers/s1");
    expect(screen.queryByText(COVER)).not.toBeInTheDocument();
    // Its changes count again: Back asks before it drops them.
    await goBack();
    const question = within(await screen.findByRole("dialog", { name: QUESTION }));
    await user.click(question.getByRole("button", { name: "Keep editing" }));
    // The form works on: it is saved with the new session.
    await user.click(screen.getByRole("checkbox", { name: "IBKR" }));
    await user.click(screen.getByRole("button", { name: "Save changes" }));
    await waitFor(() => {
      expect(location()).toBe("/");
    });
    expect(api.callsTo("PATCH /notifiers/s1")).toHaveLength(1);
  });

  it("keeps it after a wrong password too", async () => {
    const { api, user } = await openWithUnsavedCode();
    await endSession(api, user);
    await user.type(screen.getByLabelText(/^User name/), TEST_SIGN_IN_NAME);
    await user.type(screen.getByLabelText(/^Password/), "wrong");
    await user.click(screen.getByRole("button", { name: "Sign in" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Wrong user name or password.");
    await user.clear(screen.getByLabelText(/^User name/));
    await user.clear(screen.getByLabelText(/^Password/));
    await signIn(user);
    expect(await readCode()).toBe(CODE);
  });

  it("keeps it however long the user is away", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const { api, user } = await openWithUnsavedCode();
    await endSession(api, user);
    await act(() => vi.advanceTimersByTimeAsync(60 * 60_000));
    await signIn(user);
    expect(await readCode()).toBe(CODE);
  });

  it("shows another user nothing of it", async () => {
    const { api, user } = await openWithUnsavedCode();
    await endSession(api, user);
    api.userId = "user-2";
    api.notifiers = [];
    api.google.accounts = [];
    api.latestTrades = {};
    // Before anything of the second user is loaded, too.
    const release = api.holdOnce("GET /notifiers");
    await signIn(user);

    await waitFor(() => {
      expect(location()).toBe("/");
    });
    expect(screen.queryByText("Journal")).not.toBeInTheDocument();
    expect(document.body.textContent).not.toMatch(/person@example\.com|not saved yet/);
    release();
    expect(await screen.findByText("No notifiers yet")).toBeInTheDocument();

    await user.click(screen.getAllByRole("link", { name: "Add notifier" })[0] as HTMLElement);
    await user.click(await screen.findByRole("link", { name: "Google Sheet" }));
    expect(await readCode()).not.toBe(CODE);
    await screen.findByRole("combobox", { name: "Fields of" });
    expect(document.body.innerHTML).not.toContain("FIRST-USERS");
  });

  it("can be left without the changes", async () => {
    const { api, user } = await openWithUnsavedCode();
    await endSession(api, user);
    await user.click(screen.getByRole("button", { name: "Discard changes" }));

    await waitFor(() => {
      expect(location()).toBe("/login");
    });
    expect(screen.queryByText(COVER)).not.toBeInTheDocument();
    await signIn(user);
    expect(await readCode()).not.toBe(CODE);
  });

  it("asks before Back drops it", async () => {
    const { api, user, goBack } = await openWithUnsavedCode();
    await endSession(api, user);
    await goBack();
    const question = within(await screen.findByRole("dialog", { name: QUESTION }));
    await user.click(question.getByRole("button", { name: "Keep editing" }));
    await signIn(user);
    expect(await readCode()).toBe(CODE);
  });

  it("drops it when the user confirms Back, and no longer says it is there", async () => {
    const { api, user, goBack } = await openWithUnsavedCode();
    await endSession(api, user);
    await goBack();
    const question = within(await screen.findByRole("dialog", { name: QUESTION }));
    await user.click(question.getByRole("button", { name: "Discard" }));

    // The router is at the login before the page shows it.
    expect(await screen.findByText(LOGIN)).toBeInTheDocument();
    expect(location()).toBe("/login");
    expect(screen.queryByText(COVER)).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Discard changes" })).not.toBeInTheDocument();
    expect(screen.queryByText(QUESTION)).not.toBeInTheDocument();
    // Back led to the dashboard, so that is where the sign-in leads.
    await signIn(user);
    expect(await screen.findByRole("link", { name: "Journal" })).toBeInTheDocument();
    expect(location()).toBe("/");
    expect(screen.queryByText(QUESTION)).not.toBeInTheDocument();
  });

  it("ends a sign-in at Google that was under way, and says so", async () => {
    installFakePopups();
    const { api, user } = await openWithUnsavedCode();
    await user.click(screen.getByRole("button", { name: "Choose another Google Sheet" }));
    await screen.findByText(/^Finish in Google's window/);
    await endSession(api, user);
    await signIn(user);
    expect(await screen.findByText(/Your session ended meanwhile\. Start again\./)).toBeVisible();
    expect(await readCode()).toBe(CODE);
  });

  it("goes straight to the login when nothing was changed, and for a webhook", async () => {
    const api = installFakeApi();
    const { user } = renderConsole("/notifiers/n1");
    await user.type(await screen.findByLabelText(/^Name/), " changed");
    api.signedIn = false;
    await user.click(screen.getByRole("button", { name: "Save changes" }));
    await waitFor(() => {
      expect(location()).toBe("/login");
    });
    expect(screen.queryByText(COVER)).not.toBeInTheDocument();
  });
});

describe("leaving a form with unsaved code", () => {
  it("with Back asks first", async () => {
    const { user, goBack } = await openWithUnsavedCode();
    await goBack();
    const question = within(await screen.findByRole("dialog", { name: QUESTION }));
    await user.click(question.getByRole("button", { name: "Keep editing" }));
    expect(location()).toBe("/notifiers/s1");
    expect(await readCode()).toBe(CODE);

    await goBack();
    await user.click(
      within(await screen.findByRole("dialog", { name: QUESTION })).getByRole("button", {
        name: "Discard",
      }),
    );
    await waitFor(() => {
      expect(location()).toBe("/");
    });
  });

  it("with Cancel asks once", async () => {
    const { user } = await openWithUnsavedCode();
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    await user.click(
      within(await screen.findByRole("dialog", { name: QUESTION })).getByRole("button", {
        name: "Discard",
      }),
    );
    await waitFor(() => {
      expect(location()).toBe("/");
    });
    expect(screen.queryByText(QUESTION)).not.toBeInTheDocument();
  });

  it("with Escape asks first, but not while the key closes the suggestions", async () => {
    const { user } = await openWithUnsavedCode();
    await writeCode("return [$context.");
    const editor = await findCodeEditor();
    act(() => {
      editor.focus();
      startCompletion(editor);
    });
    await waitFor(() => {
      expect(completionStatus(editor.state)).toBe("active");
    });

    await user.keyboard("{Escape}");
    expect(completionStatus(editor.state)).toBeNull();
    expect(screen.queryByText(QUESTION)).not.toBeInTheDocument();
    await user.keyboard("{Escape}");
    expect(await screen.findByText(QUESTION)).toBeInTheDocument();
  });

  it("by closing the tab makes the browser ask", async () => {
    await openWithUnsavedCode();
    expect(isAskedBeforeClosing()).toBe(true);
  });

  it("asks nothing when nothing was changed", async () => {
    const api = installFakeApi({ notifiers: [makeGoogleSheetNotifier()] });
    api.google.accounts = [makeGoogleAccount()];
    const { goBack } = renderConsole("/notifiers/s1");
    await findCodeEditor();
    expect(isAskedBeforeClosing()).toBe(false);
    await goBack();
    await waitFor(() => {
      expect(location()).toBe("/");
    });
  });

  it("asks nothing new of a webhook", async () => {
    installFakeApi();
    const { user, goBack } = renderConsole("/notifiers/n1");
    await user.type(await screen.findByLabelText(/^Name/), " changed");
    expect(isAskedBeforeClosing()).toBe(false);
    await goBack();
    await waitFor(() => {
      expect(location()).toBe("/");
    });
  });
});
