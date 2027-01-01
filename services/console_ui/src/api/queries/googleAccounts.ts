import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { apiRequest, isApiError } from "../client";
import type {
  GoogleConnectionListResponse,
  GoogleFileListResponse,
  GoogleSignInComplete,
  GoogleSignInRequest,
  GoogleSignInResult,
  GoogleSignInStarted,
  GoogleFileSheetsResponse,
} from "../types";
import { refreshOptions } from "./queryClient";

export const GOOGLE_ACCOUNTS_KEY = ["googleAccounts"] as const;

/**
 * The accounts change when the user does something, which reads them again, or
 * when Google ends an access: the notifiers then report a problem, which reads
 * them again too (`useAccountRefreshOnNewProblem`). This is for the rest, such
 * as an access that ended while its notifiers had nothing to write.
 */
const ACCOUNTS_REFRESH_INTERVAL_MS = 5 * 60_000;

/** The Google accounts the user connected, each with the notifiers that write with it. */
export function useGoogleAccounts(options: { paused: boolean }) {
  return useQuery({
    queryKey: GOOGLE_ACCOUNTS_KEY,
    queryFn: () => apiRequest<GoogleConnectionListResponse>("GET", "/google/connections"),
    ...refreshOptions({ paused: options.paused, intervalMs: ACCOUNTS_REFRESH_INTERVAL_MS }),
  });
}

export const GOOGLE_FILES_KEY = ["googleFiles"] as const;

/** So that opening one form after another does not ask Google for the same list each time. */
const FILES_STALE_MS = 60_000;

/** The files the user's accounts gave RelayPort, read from Google when a form opens. */
export function useGoogleFiles(options: { isEnabled: boolean }) {
  return useQuery({
    queryKey: GOOGLE_FILES_KEY,
    queryFn: () => apiRequest<GoogleFileListResponse>("GET", "/google/files"),
    enabled: options.isEnabled,
    staleTime: FILES_STALE_MS,
    retry: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });
}

/** So that going back to a file does not use one of the few checks a minute. */
const FILE_SHEETS_STALE_MS = 60_000;

export const GOOGLE_FILE_SHEETS_KEY = ["googleFileSheets"] as const;

/**
 * The sheets of a file, read from Google. Few of these are allowed a
 * minute, and saving counts too: it is only asked again when the user asks.
 */
export function useGoogleFileSheets(
  file: { connectionId: string; fileId: string },
  options: { isEnabled: boolean },
) {
  const queryClient = useQueryClient();
  return useQuery({
    queryKey: [...GOOGLE_FILE_SHEETS_KEY, file.connectionId, file.fileId],
    queryFn: async () => {
      try {
        return await apiRequest<GoogleFileSheetsResponse>(
          "POST",
          `/google/connections/${encodeURIComponent(file.connectionId)}/files/get-sheets`,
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
    staleTime: FILE_SHEETS_STALE_MS,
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
      // A form must not offer the files of this account.
      queryClient.removeQueries({ queryKey: GOOGLE_FILES_KEY });
      void queryClient.invalidateQueries({ queryKey: GOOGLE_ACCOUNTS_KEY });
    },
  });
}
