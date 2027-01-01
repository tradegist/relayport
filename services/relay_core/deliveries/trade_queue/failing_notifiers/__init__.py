"""A notifier that keeps failing is paused by RelayPort, and its owner is told.

Without it, a notifier that nobody repairs would try for ever: every few
hours with the trade queue, at every poll without it.

    rules.py     — since when a notifier fails, when its owner is warned and
                   when it is paused. No SQL and no clock.
    pause_job.py — looks every minute, warns, pauses, and sends the emails
    emails.py    — the texts of the emails

A failure counts only when the notifier's owner can end it: whoever raises it
says so (``QueuedSendError.counts_towards_pause``). The queue's worker and
the direct sends record it, and a written trade forgets it
(``OwnedTradeQueue``).
"""
