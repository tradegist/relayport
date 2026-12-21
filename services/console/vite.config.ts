import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

// Where `npm run dev` proxies the console API. The default is the relays
// container of `make local-up`; the E2E stack (`make e2e-up`) listens on
// http://localhost:15011 with the console already enabled.
const apiTarget = process.env.CONSOLE_API_TARGET?.trim() || "http://localhost:15001";

export default defineConfig({
  // The bundle is served under /console/ (see ../../infra/caddy/sites/console.caddy).
  base: "/console/",
  plugins: [react()],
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
    // One bundle, loaded once by one operator: splitting it buys nothing.
    chunkSizeWarningLimit: 800,
  },
  test: {
    environment: "jsdom",
    setupFiles: ["./src/test/setup.ts"],
    restoreMocks: true,
    unstubGlobals: true,
  },
});
