# Runs the JavaScript that users write for their sheet columns. What the
# container may do is set by the `user_code_sandbox` service in docker-compose.yml.
#
# Unlike the web console, this image installs its npm packages itself: the
# engine and nothing else, exactly as locked, with no install script (.npmrc).
#
# Node is named by its full version and the digest of the image, twice below.
# A tag such as `26-slim` moves, and a machine keeps the image it once pulled
# under it: Node 26 up to 26.15.0 has a fault in `JSON.parse` that users' code
# can use (CVE-2026-143945). Dependabot proposes each new version. The
# supervisor refuses to start on a Node older than MIN_NODE_VERSION (limits.ts):
# raise that when a release fixes something a run uses.
FROM node:26.15.1-slim@sha256:a74d637856659a6f5bb7e8e815a0c9c0be1901711ae0d0279c1e8a53e8d0c27e AS packages

WORKDIR /app
COPY services/user_code_sandbox/package.json services/user_code_sandbox/package-lock.json services/user_code_sandbox/.npmrc ./
RUN npm ci --omit=dev --no-audit --no-fund

FROM node:26.15.1-slim@sha256:a74d637856659a6f5bb7e8e815a0c9c0be1901711ae0d0279c1e8a53e8d0c27e

WORKDIR /app
COPY services/user_code_sandbox/package.json ./
COPY --from=packages /app/node_modules ./node_modules
COPY services/user_code_sandbox/src/ ./src/

# Root, because only root can start each run as a user of its own. It has three
# privileges, listed in docker-compose.yml, and never runs a user's code.
USER 0:0

CMD ["node", "--max-old-space-size=32", "src/supervisor.ts"]
