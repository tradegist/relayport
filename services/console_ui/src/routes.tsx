import { Alert, Center } from "@mantine/core";
import type { RouteObject } from "react-router";
import { createRoutesFromElements, Navigate, Route } from "react-router";

import { LoginPage } from "./auth/LoginPage";
import { RequireSession } from "./auth/RequireSession";
import { GoogleReturnPage } from "./googleAccounts/signIn/GoogleReturnPage";
import type { ReturnVisit } from "./googleAccounts/signIn/returnVisit";
import { NotifierDrawer } from "./notifiers/NotifierDrawer";
import { DashboardPage } from "./shell/DashboardPage";

/** In place of the router's own page, which shows the error and its stack. */
function BrokenPage() {
  return (
    <Center h="100vh" p="md">
      <Alert color="red" title="Something went wrong in the console">
        Reload the page.
      </Alert>
    </Center>
  );
}

/**
 * The routes of the console. *googleReturnVisit* is set when Google sent the
 * browser to this load of the page (main.tsx).
 *
 * Every form and detail view is a drawer with its own route, so it can be
 * linked to and Back closes it.
 */
export function buildRoutes(googleReturnVisit: ReturnVisit | null): RouteObject[] {
  return createRoutesFromElements(
    <Route errorElement={<BrokenPage />}>
      <Route path="/login" element={<LoginPage />} />
      <Route path="/google/return" element={<GoogleReturnPage visit={googleReturnVisit} />} />
      <Route element={<RequireSession />}>
        <Route path="/" element={<DashboardPage />}>
          <Route path="notifiers/new" element={<NotifierDrawer />} />
          <Route path="notifiers/new/:newType" element={<NotifierDrawer />} />
          <Route path="notifiers/:notifierId" element={<NotifierDrawer />} />
        </Route>
      </Route>
      <Route path="*" element={<Navigate to="/" replace />} />
    </Route>,
  );
}
