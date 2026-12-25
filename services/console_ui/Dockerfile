# Web console: the pre-built static bundle behind a file server.
#
# There is no Node build here on purpose. The bundle (services/console_ui/dist/)
# is built on the developer machine by the CLI and shipped next to the source
# (see cli/CLAUDE.md), so the droplet never installs node_modules. A missing
# dist/ fails this build — run `make console-build` first.
FROM caddy:2-alpine

COPY services/console_ui/Caddyfile /etc/caddy/Caddyfile
COPY services/console_ui/dist/ /srv/console/
