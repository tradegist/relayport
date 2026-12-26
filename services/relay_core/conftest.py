"""Shared fixtures for relay_core tests."""

from collections.abc import Generator

import pytest

from relay_core import BrokerRelay
from relay_core.context import _reset, init_relays
from relay_core.encryption import loaded_key
from relay_core.encryption.test_support import TEST_KEY
from relay_core.relay_id import RelayId


@pytest.fixture(autouse=True)
def _init_relay_context() -> Generator[None]:
    """Initialise the relay context with a default test relay.

    Uses autouse so every relay_core test has access to ``get_relay("ibkr")``.
    Resets after each test to avoid cross-test leakage.

    Tests that need custom relay config (e.g. with specific PollerConfigs)
    should call ``_reset()`` + ``init_relays(...)`` within the test body.
    """
    _reset()
    init_relays([BrokerRelay(id=RelayId("ibkr"), broker="ibkr", name="ibkr", notifiers=[])])
    yield
    _reset()


@pytest.fixture(autouse=True)
def _load_test_encryption_key() -> Generator[None]:
    """Load a key, as the start does with the web console on.

    The stores that hold secrets take the key from there. Only for tests of
    a relay_core module: a test of the start itself reads a key file.
    """
    loaded_key.set_loaded_key(TEST_KEY)
    yield
    loaded_key._reset()
