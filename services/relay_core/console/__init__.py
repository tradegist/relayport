"""Web console backend — config store, users with session auth, and the console API.

Active only when ``WEB_CONSOLE_ENABLED`` is set. With the flag off,
nothing in this package runs and the relay is configured by env files
exactly as before.

One package per feature, each holding its own store (SQL), logic, routes
and tests:

    auth/       users, passwords, sessions, sign-in limits, the session middleware
    notifiers/  stored notifiers, live reload, env import, test delivery

Shared by the features:

    settings   — env getters (the flag, the store's path)
    models     — the console API contract (exported to TypeScript)
    db         — opens the config store file and creates every feature's tables
    api        — what every handler is built with (errors, parsing, responses)
    state      — per-application state the handlers share
    relays     — the /relays endpoint
    app        — registers every feature's routes
"""
