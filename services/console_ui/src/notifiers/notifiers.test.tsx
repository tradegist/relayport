import { screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { renderBetweenKeyListeners } from "../test/browserKeys";
import { envRelay, installFakeApi, makeGoogleSheetNotifier, makeNotifier } from "../test/fakeApi";
import { makeGoogleAccount } from "../test/fakeGoogle";
import { renderConsole } from "../test/render";
import { formatTime } from "./format";

const prod = makeNotifier();
const backup = makeNotifier({
  id: "n2",
  name: "Backup hook",
  settings: { url: "https://backup.example.com/hook", headerName: null },
});

describe("notifier list", () => {
  it("lists notifiers with the destination host only, never its path", async () => {
    installFakeApi({ notifiers: [prod] });
    renderConsole("/");

    const row = (await screen.findByRole("link", { name: "Prod hook" })).closest("tr");
    if (row === null) throw new Error("The notifier is not in a table row");

    expect(within(row).getByText("hooks.example.com")).toBeInTheDocument();
    expect(within(row).getByText("All relays")).toBeInTheDocument();
    expect(within(row).getByRole("switch", { name: "Prod hook enabled" })).toBeChecked();
    expect(screen.queryByText(/path-token-123/)).not.toBeInTheDocument();
    expect(screen.getByText("1 configured")).toBeInTheDocument();
  });

  it("never shows a delivery status without a recorded delivery", async () => {
    installFakeApi({ notifiers: [prod] });
    renderConsole("/");

    const row = (await screen.findByRole("link", { name: "Prod hook" })).closest("tr");
    if (row === null) throw new Error("The notifier is not in a table row");

    expect(within(row).getByText("No deliveries yet")).toBeInTheDocument();
    expect(screen.queryByText("Healthy")).not.toBeInTheDocument();
  });

  it("shows each notifier's last delivery", async () => {
    const paused = makeNotifier({ id: "n3", name: "Paused hook", enabled: false });
    const api = installFakeApi({ notifiers: [prod, backup, paused] });
    const recently = new Date(Date.now() - 3 * 60_000).toISOString();
    api.deliverySummaries = {
      n1: {
        lastState: "delivered",
        lastAt: recently,
        retryingCount: 0,
        notDeliveredLast24hCount: 2,
      },
      n2: {
        lastState: "retrying",
        lastAt: recently,
        retryingCount: 1,
        notDeliveredLast24hCount: 0,
      },
      n3: {
        lastState: "delivered",
        lastAt: recently,
        retryingCount: 0,
        notDeliveredLast24hCount: 0,
      },
    };
    renderConsole("/");

    const rowOf = async (name: string) => {
      const row = (await screen.findByRole("link", { name })).closest("tr");
      if (row === null) throw new Error(`${name} is not in a table row`);
      return within(row);
    };

    const prodRow = await rowOf("Prod hook");
    expect(prodRow.getByText("Healthy")).toBeInTheDocument();
    expect(prodRow.getByText("Last delivered 3 min ago")).toBeInTheDocument();
    expect(prodRow.getByText("2 lost deliveries in the last 24 h")).toBeInTheDocument();

    const backupRow = await rowOf("Backup hook");
    expect(backupRow.getByText("Retrying")).toBeInTheDocument();
    expect(backupRow.getByText("1 delivery waiting for a retry")).toBeInTheDocument();

    const pausedRow = await rowOf("Paused hook");
    expect(pausedRow.getAllByText("Paused").length).toBeGreaterThan(0);
    expect(pausedRow.queryByText("Healthy")).not.toBeInTheDocument();
  });

  it("says on a line of its own when trades that wait for a limit are written", async () => {
    const limitWait = { limit: "writes_per_minute", until: "2026-06-01T12:00:00Z" } as const;
    const notifier = makeGoogleSheetNotifier({ limitWait, waitingTradeCount: 40 });
    const api = installFakeApi({ notifiers: [notifier] });
    api.google.accounts = [makeGoogleAccount()];
    renderConsole("/");

    expect(await screen.findByText("Waiting")).toBeInTheDocument();
    expect(
      screen.getByText("40 trades wait. Too many rows were sent in the last minute."),
    ).toBeInTheDocument();
    expect(screen.getByText("They are written shortly")).toBeInTheDocument();
  });

  it("says when RelayPort will pause a notifier, next to its status", async () => {
    const pausesAt = "2026-06-02T12:00:00Z";
    const api = installFakeApi({ notifiers: [makeGoogleSheetNotifier({ pausesAt })] });
    api.google.accounts = [makeGoogleAccount()];
    renderConsole("/");

    const warning = `Will be paused after 2 Jun, ${formatTime(pausesAt)} if no trade can be written`;
    expect(await screen.findByText(warning)).toBeInTheDocument();
    expect(screen.getByText("No deliveries yet")).toBeInTheDocument();
  });

  it("says that RelayPort paused a notifier until it is turned on", async () => {
    const paused = makeGoogleSheetNotifier({
      enabled: false,
      pausedByRelayPort: { at: "2026-06-01T12:00:00Z", afterDays: 7 },
    });
    const api = installFakeApi({ notifiers: [paused] });
    api.google.accounts = [makeGoogleAccount()];
    const { user } = renderConsole("/");

    const reason = "RelayPort paused it on 1 Jun: no trade could be written for 7 days";
    expect(await screen.findByText(reason)).toBeInTheDocument();
    expect(screen.queryByText(/are not sent later/)).not.toBeInTheDocument();
    // As after a pause by hand: nothing sends the relay's trades any more.
    expect(screen.getByText("No trades are being sent")).toBeInTheDocument();

    await user.click(screen.getByRole("switch", { name: "Journal enabled" }));
    await waitFor(() => {
      expect(screen.queryByText(reason)).not.toBeInTheDocument();
    });
  });

  it("says the delivery status is unknown when the records cannot be read", async () => {
    const api = installFakeApi({ notifiers: [prod] });
    api.deliverySummaries = null;
    renderConsole("/");

    expect(await screen.findByText("Unknown")).toBeInTheDocument();
    expect(screen.getByText("Delivery records could not be read")).toBeInTheDocument();
    expect(screen.queryByText("No deliveries yet")).not.toBeInTheDocument();
  });

  it("says that trades go nowhere when there is no notifier", async () => {
    installFakeApi({ notifiers: [] });
    renderConsole("/");

    expect(await screen.findByText("No notifiers yet")).toBeInTheDocument();
    expect(screen.getByText(/they are not sent anywhere/)).toBeInTheDocument();
  });

  it("warns that debug mode redirects every webhook", async () => {
    const api = installFakeApi();
    api.debugOverrideActive = true;
    renderConsole("/");

    expect(await screen.findByText("Debug mode is on")).toBeInTheDocument();
  });

  it("lists a relay by its own name and scopes a new notifier to its id", async () => {
    // Two relays on the same broker: only the id tells them apart.
    const api = installFakeApi({
      relays: [envRelay("ibkr"), { id: "3f9c2a7d", broker: "ibkr", name: "Second account" }],
    });
    const { user } = renderConsole("/");

    await user.click(await screen.findByRole("link", { name: "Add notifier" }));
    const drawer = await screen.findByRole("dialog", { name: "Add notifier" });
    await user.click(within(drawer).getByRole("link", { name: "Webhook" }));
    await user.type(within(drawer).getByLabelText(/^Name/), "Second account hook");
    await user.type(within(drawer).getByLabelText(/^URL/), "https://new.example.com/hook");
    await user.type(within(drawer).getByLabelText(/^Signing secret/), "a-signing-secret-1234");
    await user.click(within(drawer).getByRole("radio", { name: "Only selected relays" }));
    // The env relay is shown as its broker, the other one by its name.
    expect(within(drawer).getByRole("checkbox", { name: "IBKR" })).toBeInTheDocument();
    await user.click(within(drawer).getByRole("checkbox", { name: "Second account" }));
    await user.click(within(drawer).getByRole("button", { name: "Add notifier" }));

    const row = (await screen.findByRole("link", { name: "Second account hook" })).closest("tr");
    expect(row).not.toBeNull();
    expect(within(row as HTMLElement).getByText("Second account")).toBeInTheDocument();
    expect(api.callsTo("POST /notifiers")[0]?.body).toMatchObject({ relays: ["3f9c2a7d"] });
  });

  it("names a relay that no enabled notifier covers", async () => {
    installFakeApi({
      notifiers: [makeNotifier({ relays: ["ibkr"] })],
      relays: [envRelay("ibkr"), envRelay("kraken")],
    });
    renderConsole("/");

    expect(await screen.findByText("Trades from Kraken are not being sent")).toBeInTheDocument();
    expect(screen.getByText(/^Kraken has no enabled notifier/)).toBeInTheDocument();
  });

  it("says the data is stale when a refresh fails", async () => {
    const api = installFakeApi();
    const { user } = renderConsole("/");
    await screen.findByRole("link", { name: "Prod hook" });

    api.offline = true;
    await user.click(screen.getByRole("button", { name: "Refresh" }));

    expect(await screen.findByText("Can't reach RelayPort")).toBeInTheDocument();
    // What was loaded stays on screen.
    expect(screen.getByRole("link", { name: "Prod hook" })).toBeInTheDocument();
  });
});

describe("turning a notifier on and off", () => {
  it("pauses at once when another notifier still covers the relays", async () => {
    const api = installFakeApi({ notifiers: [prod, backup] });
    const { user } = renderConsole("/");

    await user.click(await screen.findByRole("switch", { name: "Backup hook enabled" }));

    await waitFor(() => {
      expect(api.callsTo("PATCH /notifiers/n2")[0]?.body).toEqual({
        type: "webhook",
        enabled: false,
      });
    });
    expect(await screen.findByText("2 configured · 1 paused")).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("does not open the drawer when the switch's label is clicked", async () => {
    // A click on the visible track or label lands on the <label>, not on
    // the input, and used to reach the row's own click handler.
    const api = installFakeApi({ notifiers: [prod, backup] });
    const { user } = renderConsole("/");

    const row = (await screen.findByText("Backup hook")).closest("tr");
    if (row === null) throw new Error("the notifier is not in a table row");
    await user.click(within(row).getByText("On"));

    await waitFor(() => {
      expect(api.callsTo("PATCH /notifiers/n2")[0]?.body).toEqual({
        type: "webhook",
        enabled: false,
      });
    });
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("asks first when pausing leaves trades with nowhere to go", async () => {
    const api = installFakeApi({ notifiers: [prod] });
    const { user } = renderConsole("/");

    await user.click(await screen.findByRole("switch", { name: "Prod hook enabled" }));

    const dialog = await screen.findByRole("dialog", {
      name: 'Pause "Prod hook"?',
    });
    expect(within(dialog).getByText(/will not be sent later/)).toBeInTheDocument();
    expect(api.callsTo("PATCH /notifiers/n1")).toHaveLength(0);

    await user.click(within(dialog).getByRole("button", { name: "Pause notifier" }));

    await waitFor(() => {
      expect(api.callsTo("PATCH /notifiers/n1")[0]?.body).toEqual({
        type: "webhook",
        enabled: false,
      });
    });
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
  });

  it("leaves the notifier on when the operator backs out", async () => {
    const api = installFakeApi({ notifiers: [prod] });
    const { user } = renderConsole("/");

    await user.click(await screen.findByRole("switch", { name: "Prod hook enabled" }));
    await user.click(await screen.findByRole("button", { name: "Keep it on" }));

    expect(api.callsTo("PATCH /notifiers/n1")).toHaveLength(0);
    expect(screen.getByRole("switch", { name: "Prod hook enabled" })).toBeChecked();
    await waitFor(() => {
      expect(screen.getByRole("switch", { name: "Prod hook enabled" })).toHaveFocus();
    });
  });

  it("shows why a change failed", async () => {
    const api = installFakeApi({
      notifiers: [makeNotifier({ enabled: false })],
    });
    api.respondOnce("PATCH /notifiers/n1", {
      status: 500,
      body: { error: "Internal server error" },
    });
    const { user } = renderConsole("/");

    await user.click(await screen.findByRole("switch", { name: "Prod hook enabled" }));

    expect(
      await screen.findByText('Could not turn on "Prod hook": Internal server error'),
    ).toBeInTheDocument();
  });
});

describe("a Google Sheet notifier", () => {
  const sheet = makeGoogleSheetNotifier();

  it("is listed with its file and its sheet", async () => {
    installFakeApi({ notifiers: [prod, sheet] });
    renderConsole("/");

    const row = (await screen.findByRole("link", { name: "Journal" })).closest("tr");
    if (row === null) throw new Error("The notifier is not in a table row");

    expect(within(row).getByText("Google Sheet")).toBeInTheDocument();
    expect(within(row).getByText("Trades 2026 › Journal sheet")).toBeInTheDocument();
  });

  it("is paused from the list with a patch of its own type", async () => {
    const api = installFakeApi({ notifiers: [prod, sheet] });
    const { user } = renderConsole("/");

    await user.click(await screen.findByRole("switch", { name: "Journal enabled" }));

    await waitFor(() => {
      expect(screen.getByRole("switch", { name: "Journal enabled" })).not.toBeChecked();
    });
    expect(api.callsTo("PATCH /notifiers/s1").map((call) => call.body)).toEqual([
      { type: "google_sheet", enabled: false },
    ]);
  });

  it.each([
    [12, "The 12 trades that already wait stay until their time is up"],
    [1, "The trade that already waits stays until its time is up"],
    // Not known: the user is told that there may be some.
    [null, "Trades that already wait stay until their time is up"],
  ])("asks before a pause while trades wait (%s)", async (waitingTradeCount, text) => {
    const waiting = makeGoogleSheetNotifier({ waitingTradeCount });
    const api = installFakeApi({ notifiers: [prod, waiting] });
    const { user } = renderConsole("/");

    await user.click(await screen.findByRole("switch", { name: "Journal enabled" }));
    const dialog = within(await screen.findByRole("dialog", { name: 'Pause "Journal"?' }));
    expect(dialog.getByText(new RegExp(text))).toBeInTheDocument();
    expect(
      dialog.getByText(/^New trades will not be added to the sheet, now or later/),
    ).toBeInTheDocument();
    expect(api.callsTo("PATCH /notifiers/s1")).toEqual([]);

    await user.click(dialog.getByRole("button", { name: "Pause notifier" }));
    expect(await screen.findByText("2 configured · 1 paused")).toBeInTheDocument();
  });

  it("asks before a pause that leaves trades with nowhere to go, also when none wait", async () => {
    const api = installFakeApi({ notifiers: [makeGoogleSheetNotifier({ waitingTradeCount: 0 })] });
    const { user } = renderConsole("/");

    await user.click(await screen.findByRole("switch", { name: "Journal enabled" }));
    const dialog = within(await screen.findByRole("dialog", { name: 'Pause "Journal"?' }));
    expect(dialog.getByText("No more trades will be sent")).toBeInTheDocument();
    expect(
      dialog.getByText("New trades will not be added to the sheet, now or later."),
    ).toBeInTheDocument();
    expect(dialog.queryByText(/already wait/)).not.toBeInTheDocument();
    expect(api.callsTo("PATCH /notifiers/s1")).toEqual([]);
  });

  const KEEPS_NO_TRADES =
    "Pausing instead keeps the notifier and its code. New trades are not added while it is paused.";
  const KEEPS_WAITING_TRADES =
    "Pausing instead keeps the notifier, its code and the trades that wait. " +
    "New trades are not added while it is paused.";

  it.each([
    [0, "This deletes the notifier and its code.", KEEPS_NO_TRADES],
    [
      1,
      "This deletes the notifier, its code and the trade that still waits to be written.",
      KEEPS_WAITING_TRADES,
    ],
    [
      12,
      "This deletes the notifier, its code and the 12 trades that still wait to be written.",
      KEEPS_WAITING_TRADES,
    ],
    // Not known: there may be some.
    [
      null,
      "This deletes the notifier, its code and any trades that still wait to be written.",
      KEEPS_WAITING_TRADES,
    ],
  ])(
    "says what a deletion takes with it and what a pause keeps (%s waiting)",
    async (waitingTradeCount, text, pauseInstead) => {
      installFakeApi({ notifiers: [prod, makeGoogleSheetNotifier({ waitingTradeCount })] });
      const { user } = renderConsole("/");
      await user.click(await screen.findByRole("button", { name: "Actions for Journal" }));
      await user.click(await screen.findByRole("menuitem", { name: "Delete" }));

      const dialog = await screen.findByRole("dialog", { name: 'Delete "Journal"?' });
      expect(dialog).toHaveTextContent(text);
      expect(dialog).toHaveTextContent("Your Google Sheet and its rows stay");
      expect(dialog).not.toHaveTextContent("secrets");
      expect(dialog).toHaveTextContent(pauseInstead);
      expect(dialog).not.toHaveTextContent("keeps the settings");
    },
  );

  it("is deleted from its drawer", async () => {
    const api = installFakeApi({ notifiers: [prod, sheet] });
    const { user } = renderConsole("/notifiers/s1");

    const drawer = await screen.findByRole("dialog", { name: "Journal" });
    await user.click(within(drawer).getByRole("button", { name: "Delete" }));
    const confirm = await screen.findByRole("dialog", { name: 'Delete "Journal"?' });
    await user.click(within(confirm).getByRole("button", { name: "Delete notifier" }));

    await waitFor(() => {
      expect(screen.getByTestId("location")).toHaveTextContent(/^\/$/);
    });
    expect(api.callsTo("DELETE /notifiers/s1")).toHaveLength(1);
  });
});

describe("deleting a notifier", () => {
  async function openDeleteDialog(user: ReturnType<typeof renderConsole>["user"]) {
    await user.click(await screen.findByRole("button", { name: "Actions for Prod hook" }));
    await user.click(await screen.findByRole("menuitem", { name: "Delete" }));
    return screen.findByRole("dialog", { name: 'Delete "Prod hook"?' });
  }

  it("deletes after confirmation", async () => {
    const api = installFakeApi({ notifiers: [prod, backup] });
    const { user } = renderConsole("/");

    const dialog = await openDeleteDialog(user);
    expect(within(dialog).queryByRole("alert")).not.toBeInTheDocument();
    await user.click(within(dialog).getByRole("button", { name: "Delete notifier" }));

    await waitFor(() => {
      expect(screen.queryByRole("link", { name: "Prod hook" })).not.toBeInTheDocument();
    });
    expect(api.callsTo("DELETE /notifiers/n1")).toHaveLength(1);
    expect(screen.getByRole("link", { name: "Backup hook" })).toBeInTheDocument();
  });

  it("states the consequence of deleting the last enabled notifier", async () => {
    installFakeApi({ notifiers: [prod] });
    const { user } = renderConsole("/");

    const dialog = await openDeleteDialog(user);

    expect(within(dialog).getByText("No more trades will be sent")).toBeInTheDocument();
    expect(within(dialog).getByText(/^No notifier will be left enabled/)).toBeInTheDocument();
    expect(
      within(dialog).getByText(
        "Pausing instead keeps the settings, but trades are not sent while it is paused either.",
      ),
    ).toBeInTheDocument();
  });

  it("can pause instead, which keeps the notifier", async () => {
    const api = installFakeApi({ notifiers: [prod, backup] });
    const { user } = renderConsole("/");

    const dialog = await openDeleteDialog(user);
    expect(
      within(dialog).getByText("Pausing instead keeps the settings and stops sending to it."),
    ).toBeInTheDocument();
    await user.click(within(dialog).getByRole("button", { name: "Pause instead" }));

    await waitFor(() => {
      expect(api.callsTo("PATCH /notifiers/n1")[0]?.body).toEqual({
        type: "webhook",
        enabled: false,
      });
    });
    expect(api.callsTo("DELETE /notifiers/n1")).toHaveLength(0);
    expect(screen.getByRole("link", { name: "Prod hook" })).toBeInTheDocument();
  });
});

describe("choosing the type of a new notifier", () => {
  it("offers a webhook and a Google Sheet, each with what it does", async () => {
    installFakeApi();
    const { user } = renderConsole("/notifiers/new");

    const drawer = within(await screen.findByRole("dialog", { name: "Add notifier" }));
    expect(drawer.getByRole("link", { name: "Webhook" })).toHaveAccessibleDescription(
      "Sends each trade to a URL, as signed JSON.",
    );
    const sheetCard = drawer.getByRole("link", { name: "Google Sheet" });
    expect(sheetCard).toHaveAccessibleDescription("Adds one row per trade to a Google Sheet.");
    await user.click(sheetCard);

    expect(
      await screen.findByRole("dialog", { name: "Add Google Sheet notifier" }),
    ).toBeInTheDocument();
    expect(screen.getByTestId("location")).toHaveTextContent("/notifiers/new/google-sheet");
  });

  it("is skipped while Google is not set up", async () => {
    const api = installFakeApi();
    api.google.isSetUp = false;
    renderConsole("/notifiers/new");

    expect(await screen.findByLabelText(/^URL/)).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Google Sheet" })).not.toBeInTheDocument();
  });

  it("says who can set up Google at the address of the sheet form", async () => {
    const api = installFakeApi();
    api.google.isSetUp = false;
    const { user } = renderConsole("/notifiers/new/google-sheet");

    expect(
      await screen.findByText(
        "Google Sheets are not available on this RelayPort. Its administrator has to set up Google first.",
      ),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Back to the dashboard" }));
    expect(screen.getByTestId("location")).toHaveTextContent(/^\/$/);
  });

  it("is asked for again at an address that names no type", async () => {
    installFakeApi();
    renderConsole("/notifiers/new/fax");
    expect(await screen.findByRole("link", { name: "Webhook" })).toBeInTheDocument();
  });

  it("closes without a question after Back from a form that was filled in", async () => {
    installFakeApi({ notifiers: [] });
    const { user, goBack } = renderConsole("/notifiers/new");
    await user.click(await screen.findByRole("link", { name: "Webhook" }));
    await user.type(await screen.findByLabelText(/^Name/), "Half-typed");

    await goBack();
    const drawer = within(await screen.findByRole("dialog", { name: "Add notifier" }));
    expect(await drawer.findByRole("link", { name: "Webhook" })).toBeInTheDocument();
    await user.click(drawer.getByRole("button", { name: "Close" }));

    await waitFor(() => {
      expect(screen.getByTestId("location")).toHaveTextContent(/^\/$/);
    });
    expect(screen.queryByRole("dialog", { name: "Discard your changes?" })).not.toBeInTheDocument();
  });

  it("drops a question about a form's changes once Back has left that form", async () => {
    installFakeApi({ notifiers: [] });
    const { user, goBack } = renderConsole("/notifiers/new");
    await user.click(await screen.findByRole("link", { name: "Webhook" }));
    await user.type(await screen.findByLabelText(/^Name/), "Half-typed");
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    const question = { name: "Discard your changes?" };
    await screen.findByRole("dialog", question);

    await goBack();
    const webhookCard = await screen.findByRole("link", { name: "Webhook" });
    expect(screen.queryByRole("dialog", question)).not.toBeInTheDocument();

    // Nor is it asked when the next form gets its first change.
    await user.click(webhookCard);
    await user.type(await screen.findByLabelText(/^Name/), "Typed again");
    expect(screen.queryByRole("dialog", question)).not.toBeInTheDocument();
  });
});

describe("adding a notifier", () => {
  it("creates the notifier and returns to the dashboard", async () => {
    const api = installFakeApi({ notifiers: [] });
    const { user } = renderConsole("/");

    await user.click(await screen.findByRole("link", { name: "Add notifier" }));
    const drawer = await screen.findByRole("dialog", { name: "Add notifier" });
    await user.click(within(drawer).getByRole("link", { name: "Webhook" }));
    expect(screen.getByTestId("location")).toHaveTextContent("/notifiers/new");

    await user.type(within(drawer).getByLabelText(/^Name/), "New hook");
    await user.type(within(drawer).getByLabelText(/^URL/), "https://new.example.com/hook");
    await user.type(within(drawer).getByLabelText(/^Signing secret/), "a-signing-secret-1234");
    await user.click(within(drawer).getByRole("button", { name: "Add notifier" }));

    expect(await screen.findByRole("link", { name: "New hook" })).toBeInTheDocument();
    // The list shows the new notifier just before the drawer closes.
    await waitFor(() => {
      expect(screen.getByTestId("location")).toHaveTextContent(/^\/$/);
    });
    expect(api.callsTo("POST /notifiers")[0]?.body).toEqual({
      type: "webhook",
      name: "New hook",
      enabled: true,
      relays: null,
      settings: { url: "https://new.example.com/hook", headerName: null },
      secrets: { secret: "a-signing-secret-1234", headerValue: null },
    });
  });

  it("does not send an incomplete form", async () => {
    const api = installFakeApi({ notifiers: [] });
    const { user } = renderConsole("/notifiers/new/webhook");

    const drawer = await screen.findByRole("dialog", { name: "Add notifier" });
    await user.click(within(drawer).getByRole("button", { name: "Add notifier" }));

    expect(await within(drawer).findByText("Give the notifier a name")).toBeInTheDocument();
    expect(within(drawer).getByText("Enter the signing secret")).toBeInTheDocument();
    expect(api.callsTo("POST /notifiers")).toHaveLength(0);
  });

  it("refuses the name of another notifier of the same type, whatever its capitals", async () => {
    const api = installFakeApi({ notifiers: [makeNotifier({ name: "Prod hook" })] });
    const { user } = renderConsole("/notifiers/new/webhook");

    const drawer = await screen.findByRole("dialog", { name: "Add notifier" });
    await user.type(within(drawer).getByLabelText(/^Name/), " prod HOOK ");
    await user.type(within(drawer).getByLabelText(/^URL/), "https://new.example.com/hook");
    await user.type(within(drawer).getByLabelText(/^Signing secret/), "a-signing-secret-1234");
    await user.click(within(drawer).getByRole("button", { name: "Add notifier" }));

    expect(within(drawer).getByLabelText(/^Name/)).toHaveAccessibleDescription(
      "Another Webhook notifier has this name",
    );
    expect(api.callsTo("POST /notifiers")).toHaveLength(0);

    // A name of its own is taken.
    await user.clear(within(drawer).getByLabelText(/^Name/));
    await user.type(within(drawer).getByLabelText(/^Name/), "Backup hook");
    await user.click(within(drawer).getByRole("button", { name: "Add notifier" }));
    expect(await screen.findByRole("link", { name: "Backup hook" })).toBeInTheDocument();
  });

  it("says that a name is in use as soon as the name is left", async () => {
    const api = installFakeApi({ notifiers: [makeNotifier({ name: "Prod hook" })] });
    const { user } = renderConsole("/notifiers/new/webhook");
    const drawer = await screen.findByRole("dialog", { name: "Add notifier" });
    const name = within(drawer).getByLabelText(/^Name/);

    // Leaving it empty says nothing yet.
    await user.click(name);
    await user.tab();
    expect(name).not.toHaveAccessibleDescription();

    await user.type(name, "prod hook");
    await user.tab();
    expect(name).toHaveAccessibleDescription("Another Webhook notifier has this name");
    // Only the name was checked.
    expect(within(drawer).queryByText("Enter the signing secret")).not.toBeInTheDocument();

    // The error goes with the next key, and a free name leaves none.
    await user.type(name, " 2");
    expect(name).not.toHaveAccessibleDescription();
    await user.tab();
    expect(name).not.toHaveAccessibleDescription();
    expect(api.callsTo("POST /notifiers")).toHaveLength(0);
  });

  it("takes the name of a notifier of another type", async () => {
    const api = installFakeApi({ notifiers: [makeGoogleSheetNotifier({ name: "Journal" })] });
    const { user } = renderConsole("/notifiers/new/webhook");

    const drawer = await screen.findByRole("dialog", { name: "Add notifier" });
    await user.type(within(drawer).getByLabelText(/^Name/), "Journal");
    await user.type(within(drawer).getByLabelText(/^URL/), "https://new.example.com/hook");
    await user.type(within(drawer).getByLabelText(/^Signing secret/), "a-signing-secret-1234");
    await user.click(within(drawer).getByRole("button", { name: "Add notifier" }));

    await waitFor(() => {
      expect(api.callsTo("POST /notifiers")).toHaveLength(1);
    });
    expect(await screen.findAllByRole("link", { name: "Journal" })).toHaveLength(2);
  });

  it("shows the API's refusal of a name on the name", async () => {
    // As when the name was taken in another tab since the list was read.
    const api = installFakeApi({ notifiers: [] });
    const { user } = renderConsole("/notifiers/new/webhook");
    const drawer = await screen.findByRole("dialog", { name: "Add notifier" });
    await screen.findByText("No notifiers yet");
    api.notifiers = [makeNotifier({ name: "Prod hook" })];

    await user.type(within(drawer).getByLabelText(/^Name/), "Prod hook");
    await user.type(within(drawer).getByLabelText(/^URL/), "https://new.example.com/hook");
    await user.type(within(drawer).getByLabelText(/^Signing secret/), "a-signing-secret-1234");
    await user.click(within(drawer).getByRole("button", { name: "Add notifier" }));

    await waitFor(() => {
      expect(within(drawer).getByLabelText(/^Name/)).toHaveAccessibleDescription(
        "Another notifier of this type has this name",
      );
    });
  });

  it("puts the server's validation errors on their fields", async () => {
    const api = installFakeApi({ notifiers: [] });
    api.respondOnce("POST /notifiers", {
      status: 400,
      body: {
        error: "Invalid request",
        fields: { "settings.url": "URL has no host" },
      },
    });
    const { user } = renderConsole("/notifiers/new/webhook");

    const drawer = await screen.findByRole("dialog", { name: "Add notifier" });
    await user.type(within(drawer).getByLabelText(/^Name/), "New hook");
    await user.type(within(drawer).getByLabelText(/^URL/), "https://");
    await user.type(within(drawer).getByLabelText(/^Signing secret/), "s3cret");
    await user.click(within(drawer).getByRole("button", { name: "Add notifier" }));

    expect(await within(drawer).findByText("URL has no host")).toBeInTheDocument();
    expect(within(drawer).getByLabelText(/^URL/)).toBeInvalid();
    expect(screen.getByTestId("location")).toHaveTextContent("/notifiers/new");
  });

  it("shows an error that belongs to no field at the top of the form", async () => {
    const api = installFakeApi({ notifiers: [] });
    api.respondOnce("POST /notifiers", {
      status: 500,
      body: { error: "Internal server error" },
    });
    const { user } = renderConsole("/notifiers/new/webhook");

    const drawer = await screen.findByRole("dialog", { name: "Add notifier" });
    await user.type(within(drawer).getByLabelText(/^Name/), "New hook");
    await user.type(within(drawer).getByLabelText(/^URL/), "https://new.example.com/hook");
    await user.type(within(drawer).getByLabelText(/^Signing secret/), "s3cret");
    await user.click(within(drawer).getByRole("button", { name: "Add notifier" }));

    expect(await within(drawer).findByRole("alert")).toHaveTextContent("Internal server error");
  });

  it("asks before discarding a form that was filled in", async () => {
    installFakeApi({ notifiers: [] });
    const { user } = renderConsole("/notifiers/new/webhook");

    const drawer = await screen.findByRole("dialog", { name: "Add notifier" });
    await user.type(within(drawer).getByLabelText(/^Name/), "Half-typed");
    await user.click(within(drawer).getByRole("button", { name: "Cancel" }));

    const confirm = await screen.findByRole("dialog", {
      name: "Discard your changes?",
    });
    expect(screen.getByTestId("location")).toHaveTextContent("/notifiers/new");

    await user.click(within(confirm).getByRole("button", { name: "Discard" }));

    await waitFor(() => {
      expect(screen.getByTestId("location")).toHaveTextContent(/^\/$/);
    });
  });
});

describe("renaming a notifier", () => {
  const prod = makeNotifier({ id: "n1", name: "Prod hook" });
  const backup = makeNotifier({ id: "n2", name: "Backup hook" });

  it("refuses the name of another notifier of the same type", async () => {
    const api = installFakeApi({ notifiers: [prod, backup] });
    const { user } = renderConsole("/notifiers/n2");
    const drawer = await screen.findByRole("dialog", { name: "Backup hook" });
    const name = within(drawer).getByLabelText(/^Name/);

    await user.clear(name);
    await user.type(name, "prod hook");
    await user.click(within(drawer).getByRole("button", { name: "Save changes" }));
    expect(name).toHaveAccessibleDescription("Another Webhook notifier has this name");
    expect(api.callsTo("PATCH /notifiers/n2")).toHaveLength(0);
  });

  it("lets a notifier change the capitals of a name that only it has", async () => {
    const api = installFakeApi({ notifiers: [prod, backup] });
    const { user } = renderConsole("/notifiers/n2");
    const drawer = await screen.findByRole("dialog", { name: "Backup hook" });
    const name = within(drawer).getByLabelText(/^Name/);

    await user.clear(name);
    await user.type(name, "BACKUP hook");
    await user.click(within(drawer).getByRole("button", { name: "Save changes" }));
    await waitFor(() => {
      expect(api.callsTo("PATCH /notifiers/n2")).toHaveLength(1);
    });
    expect(api.callsTo("PATCH /notifiers/n2")[0]?.body).toEqual({
      type: "webhook",
      name: "BACKUP hook",
    });
  });

  it("lets a notifier keep a name it shares already", async () => {
    const twin = makeNotifier({ id: "n2", name: "Prod hook" });
    const api = installFakeApi({ notifiers: [prod, twin] });
    const { user } = renderConsole("/notifiers/n2");
    const drawer = await screen.findByRole("dialog", { name: "Prod hook" });

    await user.click(within(drawer).getByRole("switch", { name: /^Enabled/ }));
    await user.click(within(drawer).getByRole("button", { name: "Save changes" }));
    await waitFor(() => {
      expect(api.callsTo("PATCH /notifiers/n2")).toHaveLength(1);
    });
    expect(api.callsTo("PATCH /notifiers/n2")[0]?.body).toEqual({
      type: "webhook",
      enabled: false,
    });
  });
});

describe("Escape in the drawer", () => {
  beforeEach(renderBetweenKeyListeners);
  afterEach(() => {
    vi.restoreAllMocks();
  });

  const QUESTION = { name: "Discard your changes?" };

  it("asks before it drops changes, and closes only the question the next time", async () => {
    installFakeApi({ notifiers: [prod] });
    const { user } = renderConsole("/notifiers/n1");
    const name = await screen.findByLabelText(/^Name/);
    await user.type(name, " changed");

    await user.keyboard("{Escape}");
    expect(await screen.findByRole("dialog", QUESTION)).toBeInTheDocument();

    await user.keyboard("{Escape}");
    await waitFor(() => {
      expect(screen.queryByRole("dialog", QUESTION)).not.toBeInTheDocument();
    });
    expect(name).toHaveValue(`${prod.name} changed`);
    expect(screen.getByTestId("location")).toHaveTextContent("/notifiers/n1");
  });

  it("closes the question about a deletion, and not the form behind it", async () => {
    installFakeApi({ notifiers: [prod] });
    const { user } = renderConsole("/notifiers/n1");
    await user.click(await screen.findByRole("button", { name: "Delete" }));
    const question = { name: `Delete "${prod.name}"?` };
    await screen.findByRole("dialog", question);

    await user.keyboard("{Escape}");
    await waitFor(() => {
      expect(screen.queryByRole("dialog", question)).not.toBeInTheDocument();
    });
    expect(screen.getByTestId("location")).toHaveTextContent("/notifiers/n1");
  });
});

describe("editing a notifier", () => {
  it("shows a stored secret as set, never as a value to edit", async () => {
    installFakeApi({ notifiers: [prod] });
    renderConsole("/notifiers/n1");

    const drawer = await screen.findByRole("dialog", { name: "Prod hook" });

    expect(within(drawer).getByText("Set · ends in a3f9")).toBeInTheDocument();
    expect(within(drawer).queryByLabelText(/^Signing secret/)).not.toBeInTheDocument();
    // The full URL, path included, is editable here.
    expect(within(drawer).getByLabelText(/^URL/)).toHaveValue(prod.settings.url);
  });

  it("saves only what changed and leaves the stored secret alone", async () => {
    const api = installFakeApi({ notifiers: [prod] });
    const { user } = renderConsole("/notifiers/n1");

    const drawer = await screen.findByRole("dialog", { name: "Prod hook" });
    const name = within(drawer).getByLabelText(/^Name/);
    await user.clear(name);
    await user.type(name, "Renamed hook");
    await user.click(within(drawer).getByRole("button", { name: "Save changes" }));

    expect(await screen.findByRole("link", { name: "Renamed hook" })).toBeInTheDocument();
    expect(api.callsTo("PATCH /notifiers/n1")[0]?.body).toEqual({
      type: "webhook",
      name: "Renamed hook",
    });
  });

  it("replaces the signing secret only when asked to", async () => {
    const api = installFakeApi({ notifiers: [prod] });
    const { user } = renderConsole("/notifiers/n1");

    const drawer = await screen.findByRole("dialog", { name: "Prod hook" });
    await user.click(within(drawer).getByRole("button", { name: "Replace signing secret" }));
    await user.type(within(drawer).getByLabelText(/^Signing secret/), "rotated-secret");
    await user.click(within(drawer).getByRole("button", { name: "Save changes" }));

    await waitFor(() => {
      expect(api.callsTo("PATCH /notifiers/n1")[0]?.body).toEqual({
        type: "webhook",
        secrets: { secret: "rotated-secret" },
      });
    });
  });

  it("makes no request when nothing changed", async () => {
    const api = installFakeApi({ notifiers: [prod] });
    const { user } = renderConsole("/notifiers/n1");

    const drawer = await screen.findByRole("dialog", { name: "Prod hook" });
    await user.click(within(drawer).getByRole("button", { name: "Save changes" }));

    await waitFor(() => {
      expect(screen.getByTestId("location")).toHaveTextContent(/^\/$/);
    });
    expect(api.callsTo("PATCH /notifiers/n1")).toHaveLength(0);
  });

  it("warns in the form when switching it off stops delivery", async () => {
    installFakeApi({ notifiers: [prod] });
    const { user } = renderConsole("/notifiers/n1");

    const drawer = await screen.findByRole("dialog", { name: "Prod hook" });
    expect(within(drawer).queryByText(/^If you save/)).not.toBeInTheDocument();

    await user.click(within(drawer).getByRole("switch", { name: /^Enabled/ }));

    expect(
      within(drawer).getByText("If you save, no more trades will be sent"),
    ).toBeInTheDocument();
  });

  it("deletes from the drawer and returns to the dashboard", async () => {
    const api = installFakeApi({ notifiers: [prod, backup] });
    const { user } = renderConsole("/notifiers/n1");

    const drawer = await screen.findByRole("dialog", { name: "Prod hook" });
    await user.click(within(drawer).getByRole("button", { name: "Delete" }));
    const confirm = await screen.findByRole("dialog", {
      name: 'Delete "Prod hook"?',
    });
    await user.click(within(confirm).getByRole("button", { name: "Delete notifier" }));

    await waitFor(() => {
      expect(screen.getByTestId("location")).toHaveTextContent(/^\/$/);
    });
    expect(api.callsTo("DELETE /notifiers/n1")).toHaveLength(1);
  });

  it("pauses instead from the drawer, returns to the dashboard and leaves it paused", async () => {
    const api = installFakeApi({ notifiers: [prod, backup] });
    const { user } = renderConsole("/notifiers/n1");

    const drawer = await screen.findByRole("dialog", { name: "Prod hook" });
    await user.click(within(drawer).getByRole("button", { name: "Delete" }));
    const confirm = await screen.findByRole("dialog", {
      name: 'Delete "Prod hook"?',
    });
    await user.click(within(confirm).getByRole("button", { name: "Pause instead" }));

    // The drawer closes: its form still held the notifier as enabled, so
    // saving it would have switched the notifier back on.
    await waitFor(() => {
      expect(screen.getByTestId("location")).toHaveTextContent(/^\/$/);
    });
    expect(await screen.findByRole("switch", { name: "Prod hook enabled" })).not.toBeChecked();
    expect(api.callsTo("PATCH /notifiers/n1").map((call) => call.body)).toEqual([
      { type: "webhook", enabled: false },
    ]);
    expect(api.callsTo("DELETE /notifiers/n1")).toHaveLength(0);
  });

  it("says so when the notifier does not exist", async () => {
    installFakeApi({ notifiers: [prod] });
    renderConsole("/notifiers/gone");

    expect(await screen.findByRole("dialog", { name: "Notifier not found" })).toBeInTheDocument();
  });
});

describe("test delivery", () => {
  it("tests the stored notifier with the form's unsaved changes, and shows the outcome", async () => {
    const api = installFakeApi({ notifiers: [prod] });
    api.testResult = {
      ok: false,
      detail: "HTTP 403 Forbidden",
      durationMs: 87,
    };
    const { user } = renderConsole("/notifiers/n1");

    const drawer = await screen.findByRole("dialog", { name: "Prod hook" });
    const url = within(drawer).getByLabelText(/^URL/);
    await user.clear(url);
    await user.type(url, "https://other.example.com/hook");
    await user.click(within(drawer).getByRole("button", { name: "Send test" }));

    expect(await within(drawer).findByText("Test failed")).toBeInTheDocument();
    expect(within(drawer).getByText("HTTP 403 Forbidden (87 ms)")).toBeInTheDocument();
    expect(api.callsTo("POST /notifiers/n1/test")[0]?.body).toEqual({
      type: "webhook",
      settings: { url: "https://other.example.com/hook", headerName: null },
    });
    // Testing saves nothing.
    expect(api.callsTo("PATCH /notifiers/n1")).toHaveLength(0);
  });

  it("drops a result once the values it was obtained with change", async () => {
    installFakeApi({ notifiers: [prod] });
    const { user } = renderConsole("/notifiers/n1");

    const drawer = await screen.findByRole("dialog", { name: "Prod hook" });
    await user.click(within(drawer).getByRole("button", { name: "Send test" }));
    expect(await within(drawer).findByText("Test delivered")).toBeInTheDocument();

    await user.type(within(drawer).getByLabelText(/^URL/), "/v2");

    expect(within(drawer).queryByText("Test delivered")).not.toBeInTheDocument();
  });

  it("tests a notifier that is not saved yet with the submitted values", async () => {
    const api = installFakeApi({ notifiers: [] });
    const { user } = renderConsole("/notifiers/new/webhook");

    const drawer = await screen.findByRole("dialog", { name: "Add notifier" });
    await user.type(within(drawer).getByLabelText(/^Name/), "New hook");
    await user.type(within(drawer).getByLabelText(/^URL/), "https://new.example.com/hook");
    await user.type(within(drawer).getByLabelText(/^Signing secret/), "s3cret");
    await user.click(within(drawer).getByRole("button", { name: "Send test" }));

    expect(await within(drawer).findByText("Test delivered")).toBeInTheDocument();
    expect(api.callsTo("POST /notifiers/test")[0]?.body).toMatchObject({
      name: "New hook",
      secrets: { secret: "s3cret" },
    });
    expect(api.callsTo("POST /notifiers")).toHaveLength(0);
  });
});
