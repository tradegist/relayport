"""When the relay accepts made-up fills (``make fake-fill``, ``FAKE_FILL_RELAYS``)."""

from relay_core.notifier.debug_inbox import debug_webhook_url


def are_made_up_fills_accepted(*, is_local_stack: bool) -> bool:
    """Return whether a made-up fill may be sent through the notifiers.

    On the local stack always: it goes where the notifiers send, which is
    their own destinations unless ``DEBUG_WEBHOOK_PATH`` is set. On any other
    stack only while ``DEBUG_WEBHOOK_PATH`` sends every notifier to the debug
    inbox, so that a made-up trade never reaches a real destination there.

    *is_local_stack* comes from the ``--local-stack`` argument of
    ``relay_core.main``, never from an env var: an env file can be copied to
    the droplet, and cannot add an argument.
    """
    return is_local_stack or bool(debug_webhook_url())
