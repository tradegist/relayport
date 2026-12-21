"""Delivery records — one per payload and notifier, kept in the deliveries db.

Active only when the web console is enabled (notifiers then have a stable
id). It records what each notifier received, and it owns the retries of a
payload that reached some notifiers but not others:

    store.py     — SQLite persistence (``/data/config/deliveries.db``)
    recorder.py  — what ``notify()`` writes while it dispatches
    retries.py   — the background worker that re-sends ``retrying`` rows
    settings.py  — env getters
"""
