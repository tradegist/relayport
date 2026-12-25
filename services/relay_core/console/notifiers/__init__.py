"""Web console notifiers — the API to manage the stored notifiers.

Modules:
    conversion       — API payloads ⇄ stored records, API views
    delivery_tester  — the test delivery
    routes           — the /notifiers endpoints

The stored records, which relays they apply to and the live reload are in
``relay_core.notifier`` (``records``, ``relay_scope``, ``env_import``); the
table is in ``relay_core.console_db.notifiers``.
"""
