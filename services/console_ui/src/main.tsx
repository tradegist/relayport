// First: it takes Google's code out of the address before anything else loads.
import { capturedGoogleReturn } from "./googleAccounts/signIn/captureGoogleReturn";

import "@mantine/core/styles.css";

import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { BrowserRouter } from "react-router";

import { createQueryClient } from "./api/queries/queryClient";
import { App } from "./App";
import { startReturnVisit } from "./googleAccounts/signIn/returnVisit";

// Must match `base` in vite.config.ts and the Caddy route.
const BASENAME = "/console";

const root = document.getElementById("root");
if (root === null) throw new Error("index.html has no #root element");

// Here and not in a component: RelayPort accepts a sign-in once, and StrictMode
// runs effects twice in development.
const googleReturnVisit =
  capturedGoogleReturn === null ? null : startReturnVisit(capturedGoogleReturn);

createRoot(root).render(
  <StrictMode>
    <BrowserRouter basename={BASENAME}>
      <App queryClient={createQueryClient()} googleReturnVisit={googleReturnVisit} />
    </BrowserRouter>
  </StrictMode>,
);
