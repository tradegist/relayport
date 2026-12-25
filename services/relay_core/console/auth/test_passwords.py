"""Unit tests for web console password hashing (Argon2id)."""

import unittest

from argon2 import PasswordHasher

from relay_core.console.auth.passwords import (
    hash_password,
    is_hash_outdated,
    is_password_correct,
)

_PASSWORD = "correct-horse-battery"


class TestHashPassword(unittest.TestCase):
    def test_hash_is_argon2id_with_the_agreed_parameters(self) -> None:
        """19 MiB, 2 passes, 1 lane — a change here must be a decision."""
        self.assertTrue(
            hash_password(_PASSWORD).startswith("$argon2id$v=19$m=19456,t=2,p=1$"),
        )

    def test_same_password_hashes_differently_each_time(self) -> None:
        self.assertNotEqual(hash_password(_PASSWORD), hash_password(_PASSWORD))

    def test_hash_does_not_contain_the_password(self) -> None:
        self.assertNotIn(_PASSWORD, hash_password(_PASSWORD))


class TestIsPasswordCorrect(unittest.TestCase):
    def test_match(self) -> None:
        self.assertTrue(is_password_correct(_PASSWORD, hash_password(_PASSWORD)))

    def test_mismatch(self) -> None:
        self.assertFalse(is_password_correct(_PASSWORD + "x", hash_password(_PASSWORD)))

    def test_non_ascii_password(self) -> None:
        password_hash = hash_password("pässwörd-長い-secret")
        self.assertTrue(is_password_correct("pässwörd-長い-secret", password_hash))
        self.assertFalse(is_password_correct("passwörd-長い-secret", password_hash))

    def test_empty_or_damaged_stored_hash_never_matches(self) -> None:
        """A row without a usable hash must not sign anyone in."""
        truncated = hash_password(_PASSWORD)[:40]
        for stored in ("", "not-a-hash", "$argon2id$v=19$m=19456,t=2,p=1$", truncated):
            with self.subTest(stored=stored):
                self.assertFalse(is_password_correct("", stored))
                self.assertFalse(is_password_correct(_PASSWORD, stored))

    def test_damaged_stored_hash_is_not_logged(self) -> None:
        with self.assertLogs("console.auth.passwords", "ERROR") as logs:
            is_password_correct(_PASSWORD, "damaged-stored-value")
        self.assertNotIn("damaged-stored-value", "\n".join(logs.output))


class TestIsHashOutdated(unittest.TestCase):
    def test_fresh_hash_is_current(self) -> None:
        self.assertFalse(is_hash_outdated(hash_password(_PASSWORD)))

    def test_hash_made_with_other_parameters_is_outdated_but_still_valid(self) -> None:
        older = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1).hash(_PASSWORD)
        self.assertTrue(is_hash_outdated(older))
        self.assertTrue(is_password_correct(_PASSWORD, older))


if __name__ == "__main__":
    unittest.main()
