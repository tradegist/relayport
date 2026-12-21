import { MantineProvider } from "@mantine/core";
import type { QueryClient } from "@tanstack/react-query";
import { QueryClientProvider } from "@tanstack/react-query";
import { Navigate, Route, Routes } from "react-router";

import { LoginPage } from "./auth/LoginPage";
import { RequireSession } from "./auth/RequireSession";
import { NotifierDrawer } from "./notifiers/NotifierDrawer";
import { DashboardPage } from "./shell/DashboardPage";
import { theme } from "./theme";

interface AppProps {
  queryClient: QueryClient;
  /** "test" turns off Mantine transitions and portals (see src/test/render.tsx). */
  env?: "default" | "test";
}

/**
 * The console, minus its router: the caller wraps it in a `BrowserRouter`
 * (main.tsx) or a `MemoryRouter` (tests).
 *
 * Every form and detail view is a drawer with its own route, so it can be
 * linked to and Back closes it.
 */
export function App({ queryClient, env = "default" }: AppProps) {
  return (
    <MantineProvider theme={theme} defaultColorScheme="auto" env={env}>
      <QueryClientProvider client={queryClient}>
        <Routes>
          <Route path="/login" element={<LoginPage />} />
          <Route element={<RequireSession />}>
            <Route path="/" element={<DashboardPage />}>
              <Route path="notifiers/new" element={<NotifierDrawer />} />
              <Route path="notifiers/:notifierId" element={<NotifierDrawer />} />
            </Route>
          </Route>
          <Route path="*" element={<Navigate to="/" replace />} />
        </Routes>
      </QueryClientProvider>
    </MantineProvider>
  );
}
