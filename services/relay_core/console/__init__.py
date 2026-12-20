"""Web console backend — config store, session auth, and the console API.

Active only when ``WEB_CONSOLE_ENABLED`` is set. With the flag off,
nothing in this package runs and the relay is configured by env files
exactly as before.

Modules:
    settings   — env getters (flag, password, session lifetime, DB path)
    models     — the console API contract (exported to TypeScript)
    store      — SQLite persistence (notifiers, sessions, seed marker)
    notifiers  — typed records: env import, views, live reload, test-send
    auth       — password check, sessions, login throttle, middleware
    routes     — aiohttp handlers under ``CONSOLE_API_PREFIX``
"""
