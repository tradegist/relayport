"""Web console notifiers — stored configuration applied to the running relays.

Modules:
    store            — SQLite: the notifiers table, the env-import marker
    records          — typed records: row ⇄ record → API view / notifier instance
    relay_scope      — which notifiers a relay sends to, and the live reload
    env_import       — one-time import of the env-defined notifiers
    delivery_tester  — the test delivery
    routes           — the /notifiers endpoints
"""
