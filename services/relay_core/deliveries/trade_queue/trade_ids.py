"""What stands for a trade when the queue asks whether it was queued already.

A payload's ``deliveryId`` covers all its trades: the listener sends one
order, the poller every new trade, so the same trade comes back under
another id when the other engine sends it again. This hash covers one
trade, from the identifiers its broker gave it, like the ``deliveryId``
and never from its values.

An order that gains a fill has other execution ids, so it is another
trade here: a row for the first fills and a row for all of them.
"""

import hashlib
import json

from shared import Trade

_HASH_LENGTH = 32


def hash_trade(broker: str, trade: Trade) -> str:
    """Return the hash that stands for *trade* of *broker*."""
    material = json.dumps([broker, trade.orderId, sorted(trade.execIds)])
    return hashlib.sha256(material.encode()).hexdigest()[:_HASH_LENGTH]
