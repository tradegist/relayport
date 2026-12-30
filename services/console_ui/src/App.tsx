import { MantineProvider } from "@mantine/core";
import type { QueryClient } from "@tanstack/react-query";
import { QueryClientProvider } from "@tanstack/react-query";
import type { DataRouter } from "react-router";
import { RouterProvider } from "react-router/dom";

import { theme } from "./theme";

interface AppProps {
  /** Built from `buildRoutes`, outside React: by main.tsx, or by a test. */
  router: DataRouter;
  queryClient: QueryClient;
  /** "test" turns off Mantine transitions and portals (see src/test/render.tsx). */
  env?: "default" | "test";
}

/** The console. */
export function App({ router, queryClient, env = "default" }: AppProps) {
  return (
    <MantineProvider theme={theme} defaultColorScheme="auto" env={env}>
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>
    </MantineProvider>
  );
}
