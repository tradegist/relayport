"""The trade queue — trades that wait in the deliveries db until they are written.

For the notifiers that are a ``QueuedNotifier``
(``relay_core.notifier.queued_notifier``). ``notify()`` commits their trades
here and the engine then marks the fills: from that commit on, this package
is the only thing that still owes the trades to the notifier.

    schema.py     — the tables
    limits.py     — every number: part size, schedule, limits per owner
    trade_ids.py  — what stands for a trade in "was it queued already?"
    store.py      — one owner's rows (``OwnedTradeQueue``)
    all_owners.py — the jobs over every owner's rows: finding what is due,
                    expiry, the numbers of the whole queue, the key change
    code_turns.py — whose code runs next in the user code sandbox
    code_runs.py  — running a user's code for a delivery, and its numbers
    notifier_lookup.py — the notifier a waiting trade is owed to, as stored now
    worker.py     — the threads that write the parts
    upkeep.py     — the thread that expires, checks and alerts, every minute
    alerts.py     — the emails to an owner and to the host
    failing_notifiers/ — when a notifier that keeps failing is warned about and
                    paused, and the job that does it
    notifier_changes.py — what a save or a deletion of a notifier does to
                    its waiting trades

How a trade can end, and what a crash at each step causes, is in
``services/relay_core/CLAUDE.md`` ("The trade queue").
"""
