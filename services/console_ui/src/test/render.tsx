import { act, render } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useSyncExternalStore } from "react";
import type { DataRouter } from "react-router";
import { createMemoryRouter } from "react-router";

import { createQueryClient } from "../api/queries/queryClient";
import { App } from "../App";
import type { ReturnVisit } from "../googleAccounts/signIn/returnVisit";
import { buildRoutes } from "../routes";

function LocationProbe({ router }: { router: DataRouter }) {
  const path = useSyncExternalStore(
    (onChange) => router.subscribe(onChange),
    () => router.state.location.pathname,
  );
  return <div data-testid="location">{path}</div>;
}

/**
 * Render the whole console at *path*, against whatever `fetch` is installed
 * (see `installFakeApi`). `screen.getByTestId("location")` holds the current
 * route, and `goBack` is the browser's Back button. *googleReturnVisit*: the
 * page was loaded by Google's redirect.
 */
export function renderConsole(path = "/", googleReturnVisit: ReturnVisit | null = null) {
  const queryClient = createQueryClient({ retry: false });
  const user = userEvent.setup();
  const router = createMemoryRouter(buildRoutes(googleReturnVisit), {
    // The dashboard is behind a deep link, for Back.
    initialEntries: path === "/" ? ["/"] : ["/", path],
  });
  render(
    <>
      <App router={router} queryClient={queryClient} env="test" />
      <LocationProbe router={router} />
    </>,
  );
  const goBack = () => act(() => router.navigate(-1));
  return { user, queryClient, goBack };
}
