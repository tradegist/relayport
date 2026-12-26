"""The id of a relay — what every stored and in-memory key of a relay is built from.

A relay is identified three ways, each with its own use:

    id      this type. Permanent, unique in the deployment. Dedup rows,
            watermarks, the bridge cursor, in-flight orders, alert cooldowns,
            the relay context and a notifier's scope are all keyed on it.
    broker  which adapter it runs (``shared.RelayName``: ``ibkr``, ``kraken``).
            It is the ``relay`` field of the webhook payload, the public
            contract, and several relays may share one.
    name    a label for people.

A relay defined in env (``RELAYS=ibkr,kraken``) has its env name as id.

Its own type so that mypy rejects a broker name, a relay's label or another
id where a relay id is expected.
"""

from typing import NewType

from shared import RelayName

RelayId = NewType("RelayId", str)


def env_relay_id(relay_name: RelayName) -> RelayId:
    """Return the id of the relay that env defines under *relay_name*.

    It is the name itself. The dedup rows, watermarks and delivery records
    of a deployment are keyed on it: changing what this returns makes every
    relay send its trades again.
    """
    return RelayId(relay_name)
