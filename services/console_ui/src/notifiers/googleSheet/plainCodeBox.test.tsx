import { screen, waitFor } from "@testing-library/react";
import { expect, it, vi } from "vitest";

import { installFakeApi, makeGoogleSheetNotifier } from "../../test/fakeApi";
import { makeGoogleAccount } from "../../test/fakeGoogle";
import { renderConsole } from "../../test/render";

// As after a deployment that removed the file, or on a connection that broke.
vi.mock("../../components/codeEditor/CodeEditor", () => {
  throw new Error("The file could not be loaded");
});

it("lets the user write and insert code when the editor cannot be loaded", async () => {
  const api = installFakeApi({ notifiers: [] });
  const { user } = renderConsole("/notifiers/new/google-sheet");
  const box = await screen.findByRole("textbox", { name: "Code" });
  expect(screen.getByText(/The code editor could not be loaded/)).toBeInTheDocument();

  await user.clear(box);
  await user.type(box, "return [[1");
  await user.click(await screen.findByRole("button", { name: "Insert $context.trade.symbol" }));
  await waitFor(() => {
    expect(box).toHaveFocus();
  });
  expect(box).toHaveValue("return [1, $context.trade.symbol");

  await user.click(screen.getByRole("button", { name: "Run preview" }));
  await screen.findByRole("table", { name: "Rows of the preview" });
  expect(api.callsTo("POST /sandbox-code/preview")[0]?.body).toMatchObject({
    sandboxCode: "return [1, $context.trade.symbol",
  });
});

it("leads to the line of the last error all the same", async () => {
  const at = "2026-06-01T11:00:00Z";
  const notifier = makeGoogleSheetNotifier({
    lastProblem: { at, message: "The code failed for a trade" },
    lastCodeError: {
      whatFailed: "The code failed for a trade",
      message: "TypeError",
      line: 2,
      stack: [],
      codeLines: [{ line: 2, text: "fail();" }],
      at,
    },
  });
  notifier.settings.sandboxCode = "const a = 1;\nfail();\nreturn [a];";
  installFakeApi({ notifiers: [notifier] }).google.accounts = [makeGoogleAccount()];
  const { user } = renderConsole(`/notifiers/${notifier.id}`);
  const box = await screen.findByRole<HTMLTextAreaElement>("textbox", { name: "Code" });
  expect(screen.getByText("Line 2: the last error of the code came from here.")).toBeVisible();

  await user.click(await screen.findByRole("button", { name: "See the last error of the code" }));
  await user.click(await screen.findByRole("button", { name: "Show in the code" }));
  await waitFor(() => {
    expect(box).toHaveFocus();
  });
  expect(box.selectionStart).toBe("const a = 1;\n".length);
});
