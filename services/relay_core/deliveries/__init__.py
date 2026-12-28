"""Delivery records — one per payload and notifier, kept in the deliveries db.

The same file holds the latest trade of each relay and source, which the
owner sees when writing code for the user code sandbox.

Active only when the web console is enabled (notifiers then have a stable
id). It records what each notifier received, and it owns the retries of a
payload that reached some notifiers but not others:

    store.py       — SQLite persistence (``/data/config/deliveries.sqlite``):
                     the schema, and one owner's rows (``OwnedDeliveries``)
    latest_trades.py — the tables of the latest trades, and one owner's rows
                     (``OwnedLatestTrades``)
    latest_trade_recorder.py — the queue and the thread that keep them
    all_owners.py  — the jobs over every owner's rows: the retry worker's, and
                     those of the start, such as a change of encryption key
    recorder.py    — what ``notify()`` writes while it dispatches
    retries.py     — the background worker that re-sends ``retrying`` rows
    settings.py    — env getters

Every row belongs to the owner of the relay that sent the payload (see
``relay_core.owner_id``).
"""
