import { screen, waitFor } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { installFakeApi, TEST_PASSWORD } from "../test/fakeApi";
import { renderConsole } from "../test/render";

describe("signing in", () => {
  it("shows the login to a visitor with no session, and the dashboard after signing in", async () => {
    const api = installFakeApi({ signedIn: false });
    const { user } = renderConsole("/");

    await user.type(await screen.findByLabelText(/^Password/), TEST_PASSWORD);
    await user.click(screen.getByRole("button", { name: "Sign in" }));

    expect(await screen.findByRole("link", { name: "Prod hook" })).toBeInTheDocument();
    expect(screen.getByTestId("location")).toHaveTextContent(/^\/$/);
    expect(api.callsTo("POST /session")[0]?.body).toEqual({
      password: TEST_PASSWORD,
    });
  });

  it("says so when the password is wrong, and stays on the login", async () => {
    installFakeApi({ signedIn: false });
    const { user } = renderConsole("/");

    await user.type(await screen.findByLabelText(/^Password/), "not-the-password");
    await user.click(screen.getByRole("button", { name: "Sign in" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("Wrong password.");
    expect(screen.getByTestId("location")).toHaveTextContent("/login");
  });

  it("tells a throttled operator how long to wait", async () => {
    const api = installFakeApi({ signedIn: false });
    api.respondOnce("POST /session", {
      status: 429,
      body: { error: "Too many login attempts — try again later" },
      headers: { "Retry-After": "840" },
    });
    const { user } = renderConsole("/");

    await user.type(await screen.findByLabelText(/^Password/), TEST_PASSWORD);
    await user.click(screen.getByRole("button", { name: "Sign in" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Too many sign-in attempts. Try again in 14 minutes.",
    );
  });

  it("returns to a deep link after signing in", async () => {
    installFakeApi({ signedIn: false });
    const { user } = renderConsole("/notifiers/n1");

    await user.type(await screen.findByLabelText(/^Password/), TEST_PASSWORD);
    await user.click(screen.getByRole("button", { name: "Sign in" }));

    expect(await screen.findByRole("dialog", { name: "Prod hook" })).toBeInTheDocument();
    expect(screen.getByTestId("location")).toHaveTextContent("/notifiers/n1");
  });

  it("sends an unknown path to the dashboard", async () => {
    installFakeApi();
    renderConsole("/no-such-page");

    expect(await screen.findByRole("link", { name: "Prod hook" })).toBeInTheDocument();
    expect(screen.getByTestId("location")).toHaveTextContent(/^\/$/);
  });
});

describe("session end", () => {
  it("logs out and shows the login", async () => {
    const api = installFakeApi();
    const { user } = renderConsole("/");

    await user.click(await screen.findByRole("button", { name: "Log out" }));

    expect(await screen.findByRole("button", { name: "Sign in" })).toBeInTheDocument();
    expect(api.callsTo("DELETE /session")).toHaveLength(1);
    expect(screen.queryByText("Prod hook")).not.toBeInTheDocument();
  });

  it("stays signed in and says so when logging out fails, until a retry succeeds", async () => {
    const api = installFakeApi();
    api.respondOnce("DELETE /session", { status: 502 });
    const { user } = renderConsole("/");

    await user.click(await screen.findByRole("button", { name: "Log out" }));

    // The server session and its cookie are still valid: showing the login
    // here would let a reload sign straight back in.
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Could not log out");
    expect(alert).toHaveTextContent(
      "You are still signed in. RelayPort is not responding (HTTP 502)",
    );
    expect(screen.getByRole("link", { name: "Prod hook" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Sign in" })).not.toBeInTheDocument();
    expect(api.signedIn).toBe(true);

    await user.click(screen.getByRole("button", { name: "Log out" }));

    expect(await screen.findByRole("button", { name: "Sign in" })).toBeInTheDocument();
    expect(api.callsTo("DELETE /session")).toHaveLength(2);
    expect(api.signedIn).toBe(false);
  });

  it("shows the login when logging out finds the session already ended", async () => {
    const api = installFakeApi();
    const { user } = renderConsole("/");
    await screen.findByRole("link", { name: "Prod hook" });

    api.signedIn = false;
    await user.click(screen.getByRole("button", { name: "Log out" }));

    expect(await screen.findByRole("button", { name: "Sign in" })).toBeInTheDocument();
    expect(screen.queryByText("Could not log out")).not.toBeInTheDocument();
  });

  it("shows the login when the server no longer accepts the session", async () => {
    const api = installFakeApi();
    const { user } = renderConsole("/");
    await screen.findByRole("link", { name: "Prod hook" });

    // The session expired, or CONSOLE_PASSWORD was changed.
    api.signedIn = false;
    await user.click(screen.getByRole("button", { name: "Refresh" }));

    expect(await screen.findByRole("button", { name: "Sign in" })).toBeInTheDocument();
  });

  it("offers a retry when the session check cannot reach the server", async () => {
    const api = installFakeApi();
    api.offline = true;
    const { user } = renderConsole("/");

    expect(await screen.findByText("Can't reach RelayPort")).toBeInTheDocument();

    api.offline = false;
    await user.click(screen.getByRole("button", { name: "Try again" }));

    await waitFor(() => {
      expect(screen.getByRole("link", { name: "Prod hook" })).toBeInTheDocument();
    });
  });
});
