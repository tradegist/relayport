"""Web console users and sign-in.

Modules:
    settings        — env getters: the admin's login, the session lifetime
    passwords       — Argon2id hashing, nothing else
    users           — the admin's row, kept in line with env at startup
    sessions        — sign-in, and issuing, checking and ending sessions
    sign_in_limits  — login throttle, password check queue
    middleware      — the session check in front of every console route
    routes          — the /session endpoints

The users and sessions tables are in ``relay_core.console_db``.

Nothing is imported here on purpose: the CLI reads ``settings`` without
loading the hashing library.
"""
