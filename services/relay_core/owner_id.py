"""The owner of what the web console stores — the user it belongs to.

Relays, notifiers and deliveries each have one owner. An owner is a user:
its id is that user's id (``console_db.users.owner_id_of_user``).

Code that serves a user reads and writes owned rows only through a store
object bound to that user's ``OwnerId`` (``console_db.notifiers.OwnedNotifiers``,
``deliveries.store.OwnedDeliveries``). The id comes from the session, or,
for engine code, from the running relay (``BrokerRelay.owner_id``). It never
comes from a URL or a request body.

With the web console off nothing is owned, and a relay's owner is ``None``.

Its own type so that mypy rejects a notifier id, a relay id or a sign-in
name where an owner is expected.
"""

from typing import NewType

OwnerId = NewType("OwnerId", str)
