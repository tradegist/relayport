import { useQuery } from "@tanstack/react-query";

import { apiRequest } from "../client";
import type { RelayListResponse } from "../types";

export const RELAYS_KEY = ["relays"] as const;

/** The relays this instance runs. They only change with a redeploy. */
export function useRelays() {
  return useQuery({
    queryKey: RELAYS_KEY,
    queryFn: () => apiRequest<RelayListResponse>("GET", "/relays"),
    staleTime: 5 * 60_000,
  });
}
