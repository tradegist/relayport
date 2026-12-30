import { describe, expect, it, vi } from "vitest";

import { GOOGLE_RETURN_PATH, takeGoogleReturn } from "./googleReturn";

function take(search: string, pathname = GOOGLE_RETURN_PATH) {
  const replaceState = vi.fn();
  return { taken: takeGoogleReturn({ pathname, search }, { replaceState }), replaceState };
}

describe("takeGoogleReturn", () => {
  it("reads the code, the state and the picked file", () => {
    expect(take("?state=a1.secret&code=4%2Fxyz&scope=s&picked_file_ids=file-1").taken).toEqual({
      kind: "answered",
      attemptId: "a1",
      state: "a1.secret",
      code: "4/xyz",
      fileId: "file-1",
    });
  });

  it("removes everything from the address and from the history entry", () => {
    const { replaceState } = take("?state=a1.secret&code=xyz");
    expect(replaceState.mock.calls).toEqual([[null, "", GOOGLE_RETURN_PATH]]);
  });

  it("leaves every other page alone", () => {
    for (const path of ["/console/", "/console/notifiers/new", "/console/google/return/more"]) {
      const { taken, replaceState } = take("?state=a1.secret&code=xyz", path);
      expect(taken).toBeNull();
      expect(replaceState).not.toHaveBeenCalled();
    }
  });

  it("is empty when it was opened by hand", () => {
    expect(take("").taken).toEqual({ kind: "empty" });
    expect(take("?other=1").taken).toEqual({ kind: "empty" });
  });

  it("tells a refusal from another error, and names the attempt of both", () => {
    expect(take("?error=access_denied&state=a1.secret").taken).toEqual({
      kind: "cancelled",
      attemptId: "a1",
    });
    expect(take("?error=server_error&state=a1.secret").taken).toEqual({
      kind: "failed",
      attemptId: "a1",
    });
    // Never both an error and an answer.
    expect(take("?error=server_error&state=a1.secret&code=xyz").taken?.kind).toBe("failed");
    expect(take("?error=access_denied").taken).toEqual({ kind: "cancelled", attemptId: null });
  });

  it("fails on an incomplete answer", () => {
    for (const query of [
      "?code=xyz",
      "?state=a1.secret",
      "?state=a1.secret&code=",
      "?state=a1&code=xyz",
      "?state=.secret&code=xyz",
    ]) {
      expect(take(query).taken?.kind).toBe("failed");
    }
  });

  it("has no file when none was picked, and one when several were", () => {
    expect(take("?state=a1.s&code=x").taken).toMatchObject({ fileId: null });
    expect(take("?state=a1.s&code=x&picked_file_ids=").taken).toMatchObject({ fileId: null });
    expect(take("?state=a1.s&code=x&picked_file_ids=f1,f2").taken).toMatchObject({ fileId: "f1" });
  });
});
