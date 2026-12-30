import { screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";

import { GOOGLE_RETURN_PATH } from "./googleAccounts/signIn/googleReturn";
import { installFakeApi } from "./test/fakeApi";

/** What the address held when a module of React was loaded, and when React rendered. */
const queriesSeen: string[] = [];

vi.mock("react", async (importOriginal) => {
  queriesSeen.push(window.location.search);
  return importOriginal();
});
vi.mock("react-dom/client", async (importOriginal) => {
  queriesSeen.push(window.location.search);
  return importOriginal();
});

it("takes the code out of the address before React loads, and sends it once in StrictMode", async () => {
  // Everything above loaded React already: load it again, as the browser does.
  vi.resetModules();
  queriesSeen.length = 0;
  const api = installFakeApi();
  document.body.innerHTML = '<div id="root"></div>';
  const historyLength = window.history.length;
  window.history.replaceState(
    null,
    "",
    `${GOOGLE_RETURN_PATH}?state=a1.secret&code=xyz&picked_file_ids=file-1`,
  );

  await import("./main");

  expect(await screen.findByText(/no longer valid/)).toBeInTheDocument();
  expect(queriesSeen.length).toBeGreaterThanOrEqual(2);
  expect(new Set(queriesSeen)).toEqual(new Set([""]));
  expect(window.location.href).not.toContain("?");
  expect(window.location.pathname).toBe(GOOGLE_RETURN_PATH);
  expect(window.history.length).toBe(historyLength);
  expect(api.callsTo("POST /google/sign-in/complete").map((call) => call.body)).toEqual([
    { state: "a1.secret", code: "xyz", fileId: "file-1" },
  ]);
});
