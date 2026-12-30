/**
 * What Google put in the address of the return page.
 *
 * This module is the first one the app loads (`captureGoogleReturn.ts`), so it
 * imports nothing at run time.
 */

/** Must match `RETURN_PATH` in services/integrations/google/console/settings.py. */
export const GOOGLE_RETURN_PATH = "/console/google/return";

export type GoogleReturn =
  /** Opened by hand, or loaded again: there is nothing in the address. */
  | { kind: "empty" }
  | {
      kind: "answered";
      attemptId: string;
      state: string;
      code: string;
      /** Null when no file was picked. */
      fileId: string | null;
    }
  /** The user refused at Google. */
  | { kind: "cancelled"; attemptId: string | null }
  /** Google reported another error, or its answer is incomplete. */
  | { kind: "failed"; attemptId: string | null };

/**
 * The public id of a sign-in: the start of its `state`
 * (services/integrations/google/console/pending_sign_ins.py).
 */
function attemptIdOf(state: string | null): string | null {
  const [attemptId = "", secret = ""] = (state ?? "").split(".", 2);
  return attemptId === "" || secret === "" ? null : attemptId;
}

function readGoogleReturn(query: string): GoogleReturn {
  const parameters = new URLSearchParams(query);
  const state = parameters.get("state");
  const code = parameters.get("code");
  const error = parameters.get("error");
  if (state === null && code === null && error === null) return { kind: "empty" };

  const attemptId = attemptIdOf(state);
  // Anyone can make a link to this page: the error's own text is never shown.
  if (error === "access_denied") return { kind: "cancelled", attemptId };
  if (error !== null || state === null || attemptId === null || code === null || code === "") {
    return { kind: "failed", attemptId };
  }
  // Several ids are separated by commas. Only a reconnection returns more than
  // one, and it does not use them.
  const fileId = parameters.get("picked_file_ids")?.split(",", 1)[0] ?? "";
  return { kind: "answered", attemptId, state, code, fileId: fileId === "" ? null : fileId };
}

/**
 * Read what Google returned, and remove it from the address and from the
 * history entry. Null on any other page, whose address is left alone.
 */
export function takeGoogleReturn(
  location: Pick<Location, "pathname" | "search">,
  history: Pick<History, "replaceState">,
): GoogleReturn | null {
  if (location.pathname !== GOOGLE_RETURN_PATH) return null;
  const query = location.search;
  history.replaceState(null, "", GOOGLE_RETURN_PATH);
  return readGoogleReturn(query);
}
