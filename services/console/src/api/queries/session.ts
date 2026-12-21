import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { apiRequest, isApiError } from "../client";
import type { LoginRequest, SessionResponse } from "../types";

export const SESSION_KEY = ["session"] as const;

/** The current session, or `null` when not signed in. */
export function useSession() {
  return useQuery({
    queryKey: SESSION_KEY,
    queryFn: async (): Promise<SessionResponse | null> => {
      try {
        return await apiRequest<SessionResponse>("GET", "/session");
      } catch (error) {
        if (isApiError(error) && error.status === 401) return null;
        throw error;
      }
    },
    staleTime: Infinity,
    refetchOnWindowFocus: false,
  });
}

export function useLogin() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: LoginRequest) => apiRequest<SessionResponse>("POST", "/session", body),
    onSuccess: (session) => {
      queryClient.setQueryData(SESSION_KEY, session);
    },
  });
}

export function useLogout() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () => apiRequest<undefined>("DELETE", "/session"),
    onSettled: () => {
      // Signed out even if the call failed: drop everything that was read
      // under the session, then show the login.
      queryClient.removeQueries({
        predicate: (query) => query.queryKey[0] !== SESSION_KEY[0],
      });
      queryClient.setQueryData(SESSION_KEY, null);
    },
  });
}
