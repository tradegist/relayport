"""Delivery records — one per payload and notifier, kept in the deliveries db.

Active only when the web console is enabled (notifiers then have a stable
id). It records what each notifier received, and it owns the retries of a
payload that reached some notifiers but not others:

    store.py       — SQLite persistence (``/data/config/deliveries.sqlite``):
                     the schema, and one owner's rows (``OwnedDeliveries``)
    all_owners.py  — the retry worker's jobs over every owner's rows, and the
                     change of their encryption key at startup
    recorder.py    — what ``notify()`` writes while it dispatches
    retries.py     — the background worker that re-sends ``retrying`` rows
    settings.py    — env getters

Every row belongs to the owner of the relay that sent the payload (see
``relay_core.owner_id``).
"""
