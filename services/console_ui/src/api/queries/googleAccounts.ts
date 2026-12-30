import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { apiRequest, isApiError } from "../client";
import type {
  GoogleConnectionListResponse,
  GoogleSignInComplete,
  GoogleSignInRequest,
  GoogleSignInResult,
  GoogleSignInStarted,
} from "../types";
import { REFRESH_INTERVAL_MS } from "./queryClient";

export const GOOGLE_ACCOUNTS_KEY = ["googleAccounts"] as const;

/** The Google accounts the user connected, each with the notifiers that write with it. */
export function useGoogleAccounts(options: { paused: boolean }) {
  return useQuery({
    queryKey: GOOGLE_ACCOUNTS_KEY,
    queryFn: () => apiRequest<GoogleConnectionListResponse>("GET", "/google/connections"),
    // Paused while a form is open, as the notifiers are.
    refetchInterval: options.paused ? false : REFRESH_INTERVAL_MS,
    refetchOnWindowFocus: !options.paused,
  });
}

/** Start a sign-in at Google. The answer holds the address to open. */
export function useStartGoogleSignIn() {
  return useMutation({
    mutationFn: (body: GoogleSignInRequest) =>
      apiRequest<GoogleSignInStarted>("POST", "/google/sign-in", body),
    // The address holds the `state`: it is not kept once it was used.
    gcTime: 0,
  });
}

/**
 * Finish a sign-in with what Google returned. Not a hook: it must run once per
 * load of the return page (see `returnVisit.ts`).
 */
export function completeGoogleSignIn(body: GoogleSignInComplete): Promise<GoogleSignInResult> {
  return apiRequest<GoogleSignInResult>("POST", "/google/sign-in/complete", body);
}

export function useDisconnectGoogleAccount() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (connectionId: string) => {
      try {
        await apiRequest<undefined>(
          "DELETE",
          `/google/connections/${encodeURIComponent(connectionId)}`,
        );
      } catch (error) {
        // Disconnected in another tab: that is what was asked for.
        if (!isApiError(error) || error.status !== 404) throw error;
      }
    },
    onSuccess: (_result, connectionId) => {
      queryClient.setQueryData<GoogleConnectionListResponse>(GOOGLE_ACCOUNTS_KEY, (list) =>
        list === undefined
          ? undefined
          : { connections: list.connections.filter((item) => item.id !== connectionId) },
      );
      void queryClient.invalidateQueries({ queryKey: GOOGLE_ACCOUNTS_KEY });
    },
  });
}
