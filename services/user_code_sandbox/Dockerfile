# Runs the JavaScript that users write for their sheet columns. What the
# container may do is set by the `user_code_sandbox` service in docker-compose.yml.
#
# Unlike the web console, this image installs its npm packages itself: the
# engine and nothing else, exactly as locked, with no install script (.npmrc).
FROM node:26-slim AS packages

WORKDIR /app
COPY services/user_code_sandbox/package.json services/user_code_sandbox/package-lock.json services/user_code_sandbox/.npmrc ./
RUN npm ci --omit=dev --no-audit --no-fund

FROM node:26-slim

WORKDIR /app
COPY services/user_code_sandbox/package.json ./
COPY --from=packages /app/node_modules ./node_modules
COPY services/user_code_sandbox/src/ ./src/

# Root, because only root can start each run as a user of its own. It has three
# privileges, listed in docker-compose.yml, and never runs a user's code.
USER 0:0

CMD ["node", "--max-old-space-size=32", "src/supervisor.ts"]
