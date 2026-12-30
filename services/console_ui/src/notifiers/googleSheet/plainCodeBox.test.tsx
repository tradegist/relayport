import { screen, waitFor } from "@testing-library/react";
import { expect, it, vi } from "vitest";

import { installFakeApi } from "../../test/fakeApi";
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
