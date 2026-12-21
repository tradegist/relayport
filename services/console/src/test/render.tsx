import { render } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, useLocation } from "react-router";

import { createQueryClient } from "../api/queries/queryClient";
import { App } from "../App";

function LocationProbe() {
  const location = useLocation();
  return <output data-testid="location">{location.pathname}</output>;
}

/**
 * Render the whole console at *path*, against whatever `fetch` is installed
 * (see `installFakeApi`). `screen.getByTestId("location")` holds the current
 * route.
 */
export function renderConsole(path = "/") {
  const queryClient = createQueryClient({ retry: false });
  const user = userEvent.setup();
  render(
    <MemoryRouter initialEntries={[path]}>
      <App queryClient={queryClient} env="test" />
      <LocationProbe />
    </MemoryRouter>,
  );
  return { user, queryClient };
}
