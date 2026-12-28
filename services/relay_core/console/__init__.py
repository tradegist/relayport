"""Web console backend — the API behind the console UI (``services/console_ui``).

Active only when ``WEB_CONSOLE_ENABLED`` is set. With the flag off,
nothing in this package runs and the relay is configured by env files
exactly as before.

This package is the HTTP side only. What the console sets up is stored in
the console db (``relay_core.console_db``), and what the engines do with
it is with the engines (``relay_core.notifier``): neither imports from
here.

One package per feature, each holding its logic, routes and tests:

    auth/       sign-in, passwords, sessions, sign-in limits, the session middleware
    notifiers/  the /notifiers endpoints, API ⇄ record conversion, test delivery
    sandbox_code/  the /sandbox-code endpoints: the trades and the runs of a preview

Shared by the features:

    settings   — env getters: the flag and the console's public address
    models     — the console API contract (exported to TypeScript)
    api        — what every handler is built with (errors, parsing, responses)
    state      — per-application state the handlers share
    attempt_limit — how often someone may do something
    call_queue — the threads of the calls that can be slow, and their limits
    relays     — the /relays endpoints
    app        — registers every feature's routes
"""
