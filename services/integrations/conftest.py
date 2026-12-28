"""Shared fixtures for the tests of the integrations."""

from collections.abc import Generator

import pytest

from relay_core.encryption import loaded_key
from relay_core.encryption.test_support import TEST_KEY


@pytest.fixture(autouse=True)
def _load_test_encryption_key() -> Generator[None]:
    """Load a key, as the start does with the web console on."""
    loaded_key.set_loaded_key(TEST_KEY)
    yield
    loaded_key._reset()
