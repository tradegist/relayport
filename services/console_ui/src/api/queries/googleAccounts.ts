import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { apiRequest, isApiError } from "../client";
import type {
  GoogleConnectionListResponse,
  GoogleSignInComplete,
  GoogleSignInRequest,
  GoogleSignInResult,
  GoogleSignInStarted,
  GoogleTabsResponse,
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

export const GOOGLE_SHEET_TABS_KEY = ["googleSheetTabs"] as const;

/**
 * The tabs of a Google Sheet, read from Google. Few of these are allowed a
 * minute, and saving counts too: it is only asked again when the user asks.
 */
export function useGoogleSheetTabs(
  file: { connectionId: string; fileId: string },
  options: { isEnabled: boolean },
) {
  const queryClient = useQueryClient();
  return useQuery({
    queryKey: [...GOOGLE_SHEET_TABS_KEY, file.connectionId, file.fileId],
    queryFn: async () => {
      try {
        return await apiRequest<GoogleTabsResponse>(
          "POST",
          `/google/connections/${encodeURIComponent(file.connectionId)}/sheets/get-tabs`,
          { fileId: file.fileId },
        );
      } catch (error) {
        // The access can have ended just now: the list of accounts then says so.
        if (isApiError(error) && (error.status === 409 || error.status === 404)) {
          void queryClient.invalidateQueries({ queryKey: GOOGLE_ACCOUNTS_KEY });
        }
        throw error;
      }
    },
    enabled: options.isEnabled,
    retry: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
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
