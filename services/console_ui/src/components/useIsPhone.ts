import { useMediaQuery } from "@mantine/hooks";

/** Whether the page is as narrow as a phone's: drawers fill it, tables become cards. */
export function useIsPhone(): boolean {
  return useMediaQuery("(max-width: 48em)");
}
