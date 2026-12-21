import "@mantine/core/styles.css";

import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { BrowserRouter } from "react-router";

import { createQueryClient } from "./api/queries/queryClient";
import { App } from "./App";

// Must match `base` in vite.config.ts and the Caddy route.
const BASENAME = "/console";

const root = document.getElementById("root");
if (root === null) throw new Error("index.html has no #root element");

createRoot(root).render(
  <StrictMode>
    <BrowserRouter basename={BASENAME}>
      <App queryClient={createQueryClient()} />
    </BrowserRouter>
  </StrictMode>,
);
