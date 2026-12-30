import { useMutation, useQuery } from "@tanstack/react-query";

import { apiRequest } from "../client";
import type {
  PreviewTradesResponse,
  SandboxCodePreviewRequest,
  SandboxCodePreviewResponse,
} from "../types";

export const PREVIEW_TRADES_KEY = ["previewTrades"] as const;

/** The user's latest trades and the samples: what a preview runs the code on. */
export function usePreviewTrades() {
  return useQuery({
    queryKey: PREVIEW_TRADES_KEY,
    queryFn: () => apiRequest<PreviewTradesResponse>("GET", "/sandbox-code/preview-trades"),
    // Not under the user's hands: they read the fields while they write.
    refetchOnWindowFocus: false,
  });
}

/** Run unsaved code. A failure of the code is part of the answer, not an error. */
export function usePreview() {
  return useMutation({
    mutationFn: (request: SandboxCodePreviewRequest) =>
      apiRequest<SandboxCodePreviewResponse>("POST", "/sandbox-code/preview", request),
  });
}
