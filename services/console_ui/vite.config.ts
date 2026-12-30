import react from "@vitejs/plugin-react";
import type { Plugin } from "vite";
import { defineConfig } from "vitest/config";

// Must match `BASENAME` in src/main.tsx and the Caddy route.
const BASE_PATH = "/console";

// Where `npm run dev` proxies the console API. The default is the relays
// container of `make local-up`; the E2E stack (`make e2e-up`) listens on
// http://localhost:15011 with the console already enabled.
const apiTarget = process.env.CONSOLE_API_TARGET?.trim() || "http://localhost:15001";

/**
 * Dev server only: redirect `/console` to `/console/`, as the public Caddy
 * does (`redir /console /console/` in ../../infra/caddy/sites/console.caddy).
 * Without it Vite answers the bare path with an error page, and the app
 * itself navigates there (closing a drawer goes to `/console`), so a browser
 * refresh would fail in development only.
 */
function redirectBasePathWithoutSlash(): Plugin {
  return {
    name: "redirect-base-path-without-slash",
    configureServer(server) {
      server.middlewares.use((request, response, next) => {
        const [path, query] = (request.url ?? "").split("?", 2);
        if (path !== BASE_PATH) {
          next();
          return;
        }
        // 307, not Caddy's 308: a browser caches a permanent redirect for
        // localhost:5173, which other projects use too.
        response.statusCode = 307;
        response.setHeader("Location", `${BASE_PATH}/${query ? `?${query}` : ""}`);
        response.end();
      });
    },
  };
}

export default defineConfig({
  // The bundle is served under /console/ (see ../../infra/caddy/sites/console.caddy).
  base: `${BASE_PATH}/`,
  plugins: [react(), redirectBasePathWithoutSlash()],
  server: {
    port: 5173,
    strictPort: true,
    proxy: {
      "/console/api": {
        target: apiTarget,
        configure(proxy) {
          // Dev only. The session cookie is always `Secure`; Safari refuses
          // to store a Secure cookie from http://localhost (Chrome and
          // Firefox accept it), so drop the attribute on the way through.
          proxy.on("proxyRes", (proxyRes) => {
            const cookies = proxyRes.headers["set-cookie"];
            if (cookies) {
              proxyRes.headers["set-cookie"] = cookies.map((cookie) =>
                cookie.replace(/;\s*Secure/i, ""),
              );
            }
          });
        },
      },
    },
  },
  build: {
    outDir: "dist",
    emptyOutDir: true,
    // One bundle, except for the code editor, which only one form needs.
    chunkSizeWarningLimit: 800,
  },
  test: {
    environment: "jsdom",
    setupFiles: ["./src/test/setup.ts"],
    restoreMocks: true,
    unstubGlobals: true,
    // The tests of a whole form go through many steps.
    testTimeout: 15_000,
  },
});
