"""Unit tests for the Google sign-ins under way."""

import unittest

from integrations.google.console.pending_sign_ins import (
    MAX_PENDING_PER_OWNER,
    SIGN_IN_LIFETIME_S,
    PendingSignIns,
    SignInRequester,
)
from relay_core.owner_id import OwnerId

_REQUESTER = SignInRequester(OwnerId("a"), "session-1")
_SAME_USER_OTHER_SESSION = SignInRequester(OwnerId("a"), "session-2")
_OTHER_USER = SignInRequester(OwnerId("b"), "session-1")


class TestPendingSignIns(unittest.TestCase):
    def setUp(self) -> None:
        self.pending = PendingSignIns()

    def _start(self, requester: SignInRequester = _REQUESTER, now: float = 0) -> str:
        state, _ = self.pending.start(requester, reconnected_id=None, now=now)
        return state

    def test_taken_once(self) -> None:
        state, started = self.pending.start(_REQUESTER, reconnected_id="c1", now=5)
        self.assertEqual((started.reconnected_id, started.began_at), ("c1", 5))
        self.assertEqual(self.pending.take(state, _REQUESTER, now=6), started)
        self.assertIsNone(self.pending.take(state, _REQUESTER, now=6))

    def test_unknown_state(self) -> None:
        self._start()
        self.assertIsNone(self.pending.take("", _REQUESTER, now=1))
        self.assertIsNone(self.pending.take("other", _REQUESTER, now=1))

    def test_of_another_session_or_user_and_still_valid_for_its_own(self) -> None:
        state = self._start()
        self.assertIsNone(self.pending.take(state, _SAME_USER_OTHER_SESSION, now=1))
        self.assertIsNone(self.pending.take(state, _OTHER_USER, now=1))
        self.assertIsNotNone(self.pending.take(state, _REQUESTER, now=1))

    def test_expires(self) -> None:
        state = self._start()
        self.assertIsNone(self.pending.take(state, _REQUESTER, now=SIGN_IN_LIFETIME_S))
        state = self._start()
        self.assertIsNotNone(self.pending.take(state, _REQUESTER, now=SIGN_IN_LIFETIME_S - 1))

    def test_a_new_one_replaces_the_oldest_of_the_same_user_only(self) -> None:
        others = self._start(_OTHER_USER)
        states = [self._start() for _ in range(MAX_PENDING_PER_OWNER + 1)]
        self.assertIsNone(self.pending.take(states[0], _REQUESTER, now=1))
        for state in states[1:]:
            self.assertIsNotNone(self.pending.take(state, _REQUESTER, now=1))
        self.assertIsNotNone(self.pending.take(others, _OTHER_USER, now=1))

    def test_state_begins_with_the_public_id_of_the_attempt(self) -> None:
        state, started = self.pending.start(_REQUESTER, reconnected_id=None, now=0)
        attempt_id, secret = state.split(".")
        self.assertEqual(attempt_id, started.attempt_id)
        self.assertNotIn(attempt_id, secret)
        # The id alone, or with another secret, is no proof.
        for forged in (attempt_id, f"{attempt_id}.", f"{attempt_id}.x"):
            self.assertIsNone(self.pending.take(forged, _REQUESTER, now=1))
        self.assertIsNotNone(self.pending.take(state, _REQUESTER, now=1))

    def test_every_sign_in_has_its_own_long_secrets(self) -> None:
        states = [self._start(now=n) for n in range(3)]
        verifiers = [pending.verifier for pending in self.pending._pending.values()]
        self.assertEqual(len({*states, *verifiers}), 6)
        # 256 bits, and what PKCE allows: 43 to 128 characters.
        self.assertTrue(all(len(state.split(".")[1]) >= 43 for state in states))
        self.assertTrue(all(43 <= len(verifier) <= 128 for verifier in verifiers))
        self.assertNotIn(verifiers[0], repr(self.pending._pending[states[0]]))
