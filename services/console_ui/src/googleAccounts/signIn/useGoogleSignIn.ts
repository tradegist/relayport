import { useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useRef, useState } from "react";

import { errorMessageWithWait } from "../../api/client";
import {
  GOOGLE_ACCOUNTS_KEY,
  GOOGLE_FILES_KEY,
  useStartGoogleSignIn,
} from "../../api/queries/googleAccounts";
import type { GoogleSignInRequest, GoogleSignInResult } from "../../api/types";
import type { SignInChannel, SignInEnd } from "./signInChannel";
import { openSignInChannel } from "./signInChannel";

/** Must match `SIGN_IN_LIFETIME_S` in services/integrations/google/console/pending_sign_ins.py. */
export const SIGN_IN_LIFETIME_MS = 10 * 60_000;

const POPUP_FEATURES = "popup,width=620,height=760";

export type GoogleSignInState =
  | { step: "idle" }
  /** The window is open and empty: RelayPort was asked for Google's address. */
  | { step: "opening" }
  /** The user is at Google. */
  | { step: "waiting" }
  /** Ended without an account. The user may have chosen that, at Google. */
  | { step: "failed"; message: string; isCancelledByUser: boolean };

/** A sign-in this page started and still waits for. */
interface Attempt {
  popup: Window;
  channel: SignInChannel;
  /** Null until RelayPort answered. */
  attemptId: string | null;
  expiry: number | null;
}

const IDLE: GoogleSignInState = { step: "idle" };

function describeFailedEnd(end: Exclude<SignInEnd, { kind: "completed" }>): string {
  switch (end.kind) {
    case "cancelled":
      return "You cancelled at Google. Nothing was changed.";
    case "failedAtGoogle":
      return "Google reported a problem. Nothing was changed. Start again.";
    case "sessionEnded":
      return "Your session ended. Sign in to RelayPort and start again.";
    case "refused":
      return end.message;
  }
}

/** Open an empty window. Null when the browser blocks it. */
function openPopup(): Window | null {
  const popup = window.open("about:blank", "_blank", POPUP_FEATURES);
  if (popup === null) return null;
  popup.document.title = "Opening Google…";
  popup.document.body.textContent = "Opening Google…";
  // Google's pages, and any page after them, cannot move this one.
  popup.opener = null;
  return popup;
}

/**
 * A sign-in at Google, in a window of its own.
 *
 * Call `start` in the handler of a click, without waiting for anything first:
 * the browser blocks a window that no click opened. The window therefore opens
 * empty, and goes to Google once RelayPort has given the address.
 *
 * Whether the user closed the window is not known (see `signInChannel.ts`):
 * while `waiting`, always offer to start again and to cancel.
 */
export function useGoogleSignIn({
  onCompleted,
}: {
  onCompleted: (result: GoogleSignInResult) => void;
}) {
  const queryClient = useQueryClient();
  const { mutateAsync: requestAddress } = useStartGoogleSignIn();
  const [state, setState] = useState<GoogleSignInState>(IDLE);
  const attemptRef = useRef<Attempt | null>(null);

  // The end can come long after `start`: it goes to the current callback.
  const onCompletedRef = useRef(onCompleted);
  useEffect(() => {
    onCompletedRef.current = onCompleted;
  }, [onCompleted]);

  /** Stop waiting. What the window still sends is ignored. */
  const abandon = useCallback(() => {
    const attempt = attemptRef.current;
    if (attempt === null) return;
    attemptRef.current = null;
    attempt.channel.close();
    if (attempt.expiry !== null) window.clearTimeout(attempt.expiry);
    // Closes the window while it is still empty. At Google it stays open.
    if (attempt.attemptId === null) attempt.popup.close();
  }, []);

  useEffect(
    () => () => {
      if (attemptRef.current === null) return;
      abandon();
      // The form can come back: it was hidden behind the sign-in to RelayPort.
      setState({
        step: "failed",
        message: "Your session ended meanwhile. Start again.",
        isCancelledByUser: false,
      });
    },
    [abandon],
  );

  const fail = (message: string, { isCancelledByUser = false } = {}) => {
    abandon();
    setState({ step: "failed", message, isCancelledByUser });
  };

  const handleEnd = (end: SignInEnd) => {
    // Also after a failure: the account can be connected all the same. When the
    // session is over, this read finds it, and the login shows.
    void queryClient.invalidateQueries({ queryKey: GOOGLE_ACCOUNTS_KEY });
    // A file was added, or an account works again.
    void queryClient.invalidateQueries({ queryKey: GOOGLE_FILES_KEY });
    if (end.kind === "completed") {
      abandon();
      setState(IDLE);
      onCompletedRef.current(end.result);
      return;
    }
    fail(describeFailedEnd(end), { isCancelledByUser: end.kind === "cancelled" });
  };

  const start = async (request: GoogleSignInRequest) => {
    abandon();
    const popup = openPopup();
    if (popup === null) {
      fail("Your browser blocked Google's window. Allow pop-ups for this site, then try again.");
      return;
    }
    // Listens before the window goes anywhere, so that no end is missed.
    const channel = openSignInChannel((message) => {
      if (message.kind !== "ended" || attempt.attemptId === null) return;
      if (message.attemptId !== attempt.attemptId) return;
      channel.send({ kind: "received", attemptId: attempt.attemptId });
      handleEnd(message.end);
    });
    const attempt: Attempt = { popup, channel, attemptId: null, expiry: null };
    attemptRef.current = attempt;
    setState({ step: "opening" });

    const isCurrent = () => attemptRef.current === attempt;
    try {
      const started = await requestAddress(request);
      if (!isCurrent()) return;
      // Reliable here only: the window is still an empty page of this origin.
      if (popup.closed) {
        fail("Google's window was closed. Start again.");
        return;
      }
      attempt.attemptId = started.attemptId;
      attempt.expiry = window.setTimeout(() => {
        fail("This took longer than 10 minutes. Start again.");
      }, SIGN_IN_LIFETIME_MS);
      popup.location.replace(started.address);
      setState({ step: "waiting" });
    } catch (error) {
      if (isCurrent()) fail(errorMessageWithWait(error));
    }
  };

  return {
    state,
    start: (request: GoogleSignInRequest) => void start(request),
    /** Stop waiting, and forget a failure. */
    cancel: () => {
      abandon();
      setState(IDLE);
    },
  };
}
