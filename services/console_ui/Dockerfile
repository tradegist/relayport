# Web console: the pre-built static bundle behind a file server.
#
# There is no Node build here on purpose. The bundle (services/console_ui/dist/)
# is built on the developer machine by the CLI and shipped next to the source
# (see cli/CLAUDE.md), so the droplet never installs node_modules. A missing
# dist/ fails this build — run `make console-build` first.
#
# Caddy is named by its full version and the digest of the image: a tag such as
# `2-alpine` moves, and a machine keeps the image it once pulled under it.
# Dependabot proposes each new version.
FROM caddy:2.11.9-alpine@sha256:003a97808e781aa9f7e75cc2f43d34d461099031faf5e20faefb9f61126836f0

COPY services/console_ui/Caddyfile /etc/caddy/Caddyfile
COPY services/console_ui/dist/ /srv/console/
