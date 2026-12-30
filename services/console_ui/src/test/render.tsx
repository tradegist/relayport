import { render } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, useLocation } from "react-router";

import { createQueryClient } from "../api/queries/queryClient";
import { App } from "../App";
import type { ReturnVisit } from "../googleAccounts/signIn/returnVisit";

function LocationProbe() {
  const location = useLocation();
  return <div data-testid="location">{location.pathname}</div>;
}

/**
 * Render the whole console at *path*, against whatever `fetch` is installed
 * (see `installFakeApi`). `screen.getByTestId("location")` holds the current
 * route. *googleReturnVisit*: the page was loaded by Google's redirect.
 */
export function renderConsole(path = "/", googleReturnVisit: ReturnVisit | null = null) {
  const queryClient = createQueryClient({ retry: false });
  const user = userEvent.setup();
  render(
    <MemoryRouter initialEntries={[path]}>
      <App queryClient={queryClient} googleReturnVisit={googleReturnVisit} env="test" />
      <LocationProbe />
    </MemoryRouter>,
  );
  return { user, queryClient };
}
