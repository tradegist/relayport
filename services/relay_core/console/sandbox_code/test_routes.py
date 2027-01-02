"""Unit tests for the /sandbox-code endpoints, with a stand-in for the container."""

import asyncio
import json
import logging
import tempfile
import threading
import time
import unittest
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

from relay_core.console.api import CONSOLE_API_PREFIX
from relay_core.console.models import SandboxCodeError, SandboxCodePreviewResult
from relay_core.console.sandbox_code import preview
from relay_core.console.sandbox_code import routes as sandbox_code_routes
from relay_core.console.sandbox_code.preview_turns import PreviewTurns
from relay_core.console.state import CONSOLE_STATE_KEY
from relay_core.console.test_support import ConsoleTestCase
from relay_core.deliveries.latest_trades import OwnedLatestTrades
from relay_core.deliveries.store import connect as connect_deliveries_db
from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId
from relay_core.user_code_sandbox.client import run_user_code
from relay_core.user_code_sandbox.test_support import FakeSandbox, Handler, reply_with, send
from shared import BuySell, Source, Trade

_TRADES_PATH = f"{CONSOLE_API_PREFIX}/sandbox-code/preview-trades"
_PREVIEW_PATH = f"{CONSOLE_API_PREFIX}/sandbox-code/preview"
_RELAY_PATH = f"{CONSOLE_API_PREFIX}/relays/ibkr"

_IBKR = RelayId("ibkr")

# What must never reach a log.
_ACCOUNT = "UXXXXXXX"
_CODE = "return [$context.trade.raw.accountId, 'secret-in-the-code']"
_CELL = "cell-of-the-user"
_ERROR_TEXT = "error-of-the-users-code"


def _trade(order_id: str = "ORD1", *, source: Source = "flex", fill_count: int = 1) -> Trade:
    return Trade(
        source=source, symbol="AAPL", assetClass="equity", side=BuySell.SELL,
        volume=3, price=100, cost=300, fee=1, orderId=order_id,
        timestamp="2026-01-02T10:00:00", execIds=["TX1"], fillCount=fill_count,
        raw={"accountId": _ACCOUNT},
    )


class SandboxCodeTestCase(ConsoleTestCase):
    """The console, and a container that answers what the test says."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        tmp = tempfile.TemporaryDirectory(prefix="sandbox-")
        self.addCleanup(tmp.cleanup)
        self.socket_path = str(Path(tmp.name) / "sandbox.sock")
        self.deadline_s: float | None = None

        def run_in_stand_in(*args: Any, **kwargs: Any) -> Any:
            return run_user_code(
                *args, **kwargs, socket_path=self.socket_path, deadline_s=self.deadline_s,
            )

        patcher = patch.object(preview, "run_user_code", run_in_stand_in)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.auth = await self._login()

    def _start_sandbox(self, handler: Handler) -> FakeSandbox:
        sandbox = FakeSandbox(self.socket_path, handler)
        self.addCleanup(sandbox.close)
        return sandbox

    def _start_sandbox_with_rows(self, count: int = 4) -> FakeSandbox:
        return self._start_sandbox(reply_with({"results": [{"cells": [_CELL]}] * count}))

    def _store(
        self, trade: Trade, executed_at: int = 100, *, relay_id: RelayId = _IBKR,
        is_made_up: bool = False, owner_id: OwnerId | None = None,
    ) -> None:
        with connect_deliveries_db(self.deliveries_db_path) as conn:
            OwnedLatestTrades(conn, owner_id or self.admin_owner_id).record_trade(
                relay_id, trade, executed_at=executed_at, is_made_up=is_made_up,
            )

    async def _preview(
        self, sandbox_code: Any = _CODE, relays: Any = None, *,
        auth: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        resp = await self.client.post(
            _PREVIEW_PATH, json={"sandboxCode": sandbox_code, "relays": relays},
            headers=auth or self.auth,
        )
        self.assertEqual(resp.headers["Cache-Control"], "no-store")
        self.retry_after = resp.headers.get("Retry-After")
        body: dict[str, Any] = await resp.json()
        return resp.status, body


class TestPreviewTrades(SandboxCodeTestCase):
    async def _get(self) -> dict[str, Any]:
        resp = await self.client.get(_TRADES_PATH, headers=self.auth)
        self.assertEqual(resp.status, 200, await resp.text())
        self.assertEqual(resp.headers["Cache-Control"], "no-store")
        body: dict[str, Any] = await resp.json()
        return body

    async def test_before_any_trade(self) -> None:
        body = await self._get()
        self.assertEqual(body["relays"], [
            {"relayId": name, "broker": name, "keepsLatestTrade": True, "latestTrades": []}
            for name in ("ibkr", "kraken")
        ])
        self.assertEqual(
            [sample["name"] for sample in body["samples"]],
            ["stock_buy", "stock_sell", "option", "crypto"],
        )

    async def test_latest_trades_are_with_their_relay_newest_first(self) -> None:
        self._store(_trade("older"), 100)
        self._store(_trade("newer", source="commissionReportEvent", fill_count=2), 200)
        self._store(_trade("fake"), 300, relay_id=RelayId("kraken"), is_made_up=True)
        self._store(_trade("gone"), 400, relay_id=RelayId("not-running"))
        ibkr, kraken = (await self._get())["relays"]
        self.assertEqual(
            [
                (latest["context"]["trade"]["orderId"], latest["context"]["trade"]["fillCount"])
                for latest in ibkr["latestTrades"]
            ],
            [("newer", 2), ("older", 1)],
        )
        self.assertEqual(
            ibkr["latestTrades"][0]["context"]["trade"]["raw"], {"accountId": _ACCOUNT},
        )
        [fake] = kraken["latestTrades"]
        self.assertTrue(fake["isMadeUp"])

    async def test_relay_that_keeps_none_says_so(self) -> None:
        self._store(_trade())
        resp = await self.client.patch(
            _RELAY_PATH, json={"keepsLatestTrade": False}, headers=self.auth,
        )
        self.assertEqual(resp.status, 200)
        ibkr, kraken = (await self._get())["relays"]
        self.assertEqual((ibkr["keepsLatestTrade"], ibkr["latestTrades"]), (False, []))
        self.assertTrue(kraken["keepsLatestTrade"])

    async def test_values_are_those_the_code_reads(self) -> None:
        self._store(_trade())
        sandbox = self._start_sandbox_with_rows(5)
        await self._preview()
        body = await self._get()
        shown = [
            *(sample["context"] for sample in body["samples"]),
            *(
                latest["context"] for relay in body["relays"] for latest in relay["latestTrades"]
            ),
        ]
        sent = json.loads(sandbox.requests[0].partition(b" ")[2])["contexts"]
        self.assertEqual(shown, sent)

    async def test_deliveries_db_that_cannot_be_read(self) -> None:
        Path(self.deliveries_db_path).write_bytes(b"not a database" * 100)
        with self.assertLogs("console.api", level="ERROR"):
            resp = await self.client.get(_TRADES_PATH, headers=self.auth)
            status, _ = await self._preview()
        self.assertEqual((resp.status, status), (500, 500))
        self.assertEqual(await resp.json(), {"error": "Internal server error"})


class TestAccess(SandboxCodeTestCase):
    async def test_session_is_required_and_the_api_token_is_not_one(self) -> None:
        for headers in ({}, {"Authorization": "Bearer test-token", "X-RelayPort-Console": "1"}):
            resp = await self.client.get(_TRADES_PATH, headers=headers)
            self.assertEqual(resp.status, 401)
        resp = await self.client.post(
            _PREVIEW_PATH, json={"sandboxCode": "return [1]", "relays": None},
            headers={"Authorization": "Bearer test-token", "X-RelayPort-Console": "1"},
        )
        self.assertEqual(resp.status, 401)

    async def test_preview_needs_the_csrf_header(self) -> None:
        resp = await self.client.post(
            _PREVIEW_PATH, json={"sandboxCode": "return [1]", "relays": None},
            headers={"Cookie": self.auth["Cookie"]},
        )
        self.assertEqual(resp.status, 403)


class TestPreview(SandboxCodeTestCase):
    async def test_row_or_error_of_each_trade(self) -> None:
        self._store(_trade(fill_count=2), is_made_up=True)
        sandbox = self._start_sandbox(reply_with({"results": [
            {"cells": ["ACME", 10.5, True, None]},
            {"cells": ["ACME"]},
            {"error": {
                "message": _ERROR_TEXT, "line": 3, "stack": [{"functionName": "f", "line": 3}],
            }},
            {"cells": ["BTC/USD"]},
            {"cells": [_CELL]},
        ]}))
        status, body = await self._preview()
        self.assertEqual(status, 200, body)
        self.assertIsNone(body["error"])
        self.assertEqual(body["leftOutTradeCount"], 0)
        results = body["results"]
        self.assertEqual(
            [result["trade"]["sampleName"] for result in results],
            ["stock_buy", "stock_sell", "option", "crypto", None],
        )
        self.assertEqual(results[0]["cells"], ["ACME", 10.5, True, None])
        # The code fails on an option only.
        self.assertEqual(
            (results[2]["cells"], results[2]["error"]), (None, {"message": _ERROR_TEXT, "line": 3}),
        )
        self.assertEqual([result["error"] for result in results if result["cells"]], [None] * 4)
        self.assertEqual(results[4]["trade"], {
            "sampleName": None, "isMadeUp": True, "relayId": "ibkr", "broker": "ibkr",
            "source": "flex", "symbol": "AAPL", "timestamp": "2026-01-02T10:00:00",
            "fillCount": 2,
        })
        kind, _, request = sandbox.requests[0].partition(b" ")
        self.assertEqual((kind, json.loads(request)["code"]), (b"preview", _CODE))

    async def test_code_that_fails_as_a_whole(self) -> None:
        for code in ("syntax_error", "timed_out", "crashed"):
            with self.subTest(code):
                sandbox = self._start_sandbox(
                    reply_with({"error": {"code": code, "message": _ERROR_TEXT, "line": 2}}),
                )
                status, body = await self._preview()
                self.assertEqual((status, body), (200, {
                    "results": [], "error": {"message": _ERROR_TEXT, "line": 2},
                    "leftOutTradeCount": 0,
                }))
                sandbox.close()
                Path(self.socket_path).unlink()

    async def test_only_the_chosen_relays_are_used(self) -> None:
        self._store(_trade("a"))
        self._store(_trade("b", source="ws_execution"), relay_id=RelayId("kraken"))
        self._start_sandbox_with_rows(5)
        status, body = await self._preview(relays=["kraken", "no-such-relay"])
        self.assertEqual(status, 200, body)
        self.assertEqual(body["results"][4]["trade"]["relayId"], "kraken")

    async def test_code_that_cannot_be_sent_is_a_field_error(self) -> None:
        for sandbox_code, message in (
            ("é" * 5121, "longer than 10240 bytes"), ("return [1]\0", "NUL character"),
        ):
            status, body = await self._preview(sandbox_code)
            self.assertEqual(status, 400)
            self.assertIn(message, body["fields"]["sandboxCode"])

    async def test_invalid_body(self) -> None:
        bodies: list[dict[str, Any]] = [
            {}, {"sandboxCode": "x"}, {"sandboxCode": 1, "relays": None},
            {"sandboxCode": "x", "relays": "ibkr"},
            {"sandboxCode": "x", "relays": None, "trades": []},
        ]
        for body in bodies:
            resp = await self.client.post(_PREVIEW_PATH, json=body, headers=self.auth)
            self.assertEqual(resp.status, 400, body)


class TestSandboxThatGivesNoAnswer(SandboxCodeTestCase):
    async def test_each_cause_has_its_answer(self) -> None:
        def refusal(code: str) -> Handler:
            return reply_with({"error": {"code": code, "message": _ERROR_TEXT, "line": None}})

        cases: list[tuple[Handler | None, int, str]] = [
            (None, 503, "is not running"),
            (refusal("busy"), 503, "is busy"),
            (refusal("not_started"), 502, "did not answer as expected"),
            (send(b"0 garbage\n"), 502, "did not answer as expected"),
            (lambda _: None, 504, "did not answer in time"),
        ]
        self.deadline_s = 0.3
        for handler, expected_status, message in cases:
            with self.subTest(message), self.assertLogs("console.sandbox_code", "WARNING"):
                sandbox = None if handler is None else self._start_sandbox(handler)
                status, body = await self._preview()
                self.assertEqual(status, expected_status)
                self.assertIn(message, body["error"])
                self.assertNotIn(_ERROR_TEXT, body["error"])
                self.assertEqual(self.retry_after is not None, message == "is busy")
                if sandbox is not None:
                    sandbox.close()
                    Path(self.socket_path).unlink()


class TestLimits(SandboxCodeTestCase):
    def _start_sandbox_that_waits(self) -> tuple[threading.Event, threading.Semaphore]:
        """A container that answers once the event is set. The semaphore counts its runs."""
        may_answer, has_started = threading.Event(), threading.Semaphore(0)
        answer = reply_with({"results": [{"cells": [1]}] * 4})

        def wait_then_answer(connection: Any) -> None:
            has_started.release()
            may_answer.wait(10)
            answer(connection)

        self._start_sandbox(wait_then_answer)
        self.addCleanup(may_answer.set)
        return may_answer, has_started

    async def test_second_preview_of_a_user_is_refused_at_once_and_not_counted(self) -> None:
        may_answer, has_started = self._start_sandbox_that_waits()
        first = asyncio.get_running_loop().create_task(self._preview())
        self.assertTrue(await asyncio.to_thread(has_started.acquire, True, 5))
        # More than a user has in a minute: none of them counts.
        for _ in range(25):
            status, body = await self._preview()
            self.assertEqual(status, 429)
            self.assertIn("still running", body["error"])
        may_answer.set()
        self.assertEqual((await first)[0], 200)
        # The place is free again.
        self.assertEqual((await self._preview())[0], 200)

    async def test_twenty_previews_a_minute(self) -> None:
        self._start_sandbox_with_rows()
        with patch("relay_core.console.api.time.monotonic", return_value=1000.0):
            for _ in range(20):
                self.assertEqual((await self._preview())[0], 200)
            status, body = await self._preview()
        self.assertEqual((status, self.retry_after), (429, "60"))
        self.assertIn("Too many previews", body["error"])
        with patch("relay_core.console.api.time.monotonic", return_value=1060.0):
            self.assertEqual((await self._preview())[0], 200)

    async def _sign_in_users(self, count: int) -> list[dict[str, str]]:
        users = []
        for number in range(count):
            name, password = f"user{number}@example.com", f"long-password-of-{number}"
            self.add_user(name, password)
            users.append(await self._login(password, name))
        return users

    async def test_previews_of_many_users_wait_for_their_turn_and_hold_one_thread(self) -> None:
        """One at a time is sent to the container, which would take them in the order they came."""
        may_answer, has_started = self._start_sandbox_that_waits()
        users = await self._sign_in_users(8)
        running = [
            asyncio.get_running_loop().create_task(self._preview(auth=user)) for user in users
        ]
        self.assertTrue(await asyncio.to_thread(has_started.acquire, True, 5))
        turns = self.client.app[sandbox_code_routes.PREVIEW_TURNS_KEY]
        await self._until(lambda: turns.waiting_count == len(users) - 1)
        # The others wait in the relay, and not in a thread.
        self.assertFalse(has_started.acquire(blocking=False))
        names = [thread.name for thread in threading.enumerate()]
        self.assertEqual(sum(name.startswith("preview") for name in names), 1)
        may_answer.set()
        self.assertEqual([(await preview)[0] for preview in running], [200] * len(running))

    async def _preview_while_the_last_place_is_still_taken(
        self, first_user: dict[str, str], next_user: dict[str, str],
    ) -> list[int]:
        """The statuses of two previews, the second sent once the first gave its turn back.

        The thread of the first frees its place only when the second was started.
        """
        previews = self.client.app[CONSOLE_STATE_KEY].previews
        free_place, start = previews._give_back, previews.start
        is_turn_free, was_next_started = threading.Event(), threading.Event()

        def free_place_late(owner_id: OwnerId) -> None:
            is_turn_free.set()
            was_next_started.wait(5)
            free_place(owner_id)

        def start_and_tell(*args: Any) -> Any:
            try:
                return start(*args)
            finally:
                if is_turn_free.is_set():
                    was_next_started.set()

        with patch.object(previews, "_give_back", free_place_late), \
             patch.object(previews, "start", start_and_tell):
            first = asyncio.get_running_loop().create_task(self._preview(auth=first_user))
            self.assertTrue(await asyncio.to_thread(is_turn_free.wait, 5))
            next_status, _ = await self._preview(auth=next_user)
            return [(await first)[0], next_status]

    async def test_next_preview_starts_before_the_place_of_the_last_one_is_free(self) -> None:
        """A run gives the turn back from its own thread, which frees the place just after."""
        self._start_sandbox_with_rows()
        user, other_user = await self._sign_in_users(2)
        for name, next_user in (("another user", other_user), ("the same user", user)):
            with self.subTest(name):
                self.assertEqual(
                    await self._preview_while_the_last_place_is_still_taken(user, next_user),
                    [200, 200],
                )

    async def test_request_cancelled_before_its_run_has_started_loses_no_turn(self) -> None:
        """Its run waits for the thread: it must still run, because it gives the turn back."""
        state, turns = self.client.app[CONSOLE_STATE_KEY], PreviewTurns(max_waiting=1)
        owner_id, may_run = OwnerId("owner"), threading.Event()
        self.addCleanup(may_run.set)
        self._start_sandbox_with_rows()
        other_run = state.previews.start(OwnerId("other"), may_run.wait, 5)
        await turns.take_turn(owner_id, wait_limit_s=0)
        request = sandbox_code_routes._start_preview_and_give_the_turn_back(
            state, turns, owner_id, _CODE, None,
        )
        request.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await request
        may_run.set()
        await other_run
        await turns.take_turn(OwnerId("next"), wait_limit_s=5)

    async def test_preview_whose_turn_does_not_come_in_time_says_so(self) -> None:
        may_answer, has_started = self._start_sandbox_that_waits()
        first, second = await self._sign_in_users(2)
        running = asyncio.get_running_loop().create_task(self._preview(auth=first))
        self.assertTrue(await asyncio.to_thread(has_started.acquire, True, 5))
        with patch.object(sandbox_code_routes, "PREVIEW_TURN_WAIT_S", 0.05):
            status, body = await self._preview(auth=second)
        self.assertEqual((status, self.retry_after), (503, "10"))
        self.assertEqual(
            body["error"],
            "Too many previews are running at the moment. Try again in a few seconds",
        )
        may_answer.set()
        self.assertEqual((await running)[0], 200)
        # Nothing of the wait that ended is left: the next preview has its turn.
        self.assertEqual((await self._preview(auth=second))[0], 200)

    async def _until(self, is_so: Callable[[], bool]) -> None:
        ends_at = time.monotonic() + 5
        while not is_so():
            self.assertLess(time.monotonic(), ends_at, "It did not happen in time")
            await asyncio.sleep(0.005)

    async def test_user_who_previews_again_and_again_takes_one_turn_in_each_round(self) -> None:
        """Slow code of one user, previewed without a pause, must not keep the others out."""
        answer = reply_with({"results": [{"cells": [1]}] * 4})
        may_answer = threading.Semaphore(0)

        def answer_when_told(connection: Any) -> None:
            may_answer.acquire(timeout=10)
            answer(connection)

        sandbox = self._start_sandbox(answer_when_told)
        turns = self.client.app[sandbox_code_routes.PREVIEW_TURNS_KEY]
        hasty, *others = await self._sign_in_users(4)
        loop = asyncio.get_running_loop()

        first = loop.create_task(self._preview("return ['hasty 1']", auth=hasty))
        await self._until(lambda: len(sandbox.requests) == 1)
        waiting = []
        for number, user in enumerate(others):
            waiting.append(loop.create_task(self._preview(f"return ['other {number}']", auth=user)))
            await self._until(lambda: turns.waiting_count == len(waiting))
        may_answer.release()
        self.assertEqual((await first)[0], 200)
        # Back at once, before two of the others were served.
        again = loop.create_task(self._preview("return ['hasty 2']", auth=hasty))
        await self._until(lambda: len(sandbox.requests) == 2 and turns.waiting_count == 3)
        for _ in range(4):
            may_answer.release()
        self.assertEqual([(await task)[0] for task in (*waiting, again)], [200] * 4)
        codes = [json.loads(line.partition(b" ")[2])["code"] for line in sandbox.requests]
        self.assertEqual(codes, [
            "return ['hasty 1']", "return ['other 0']", "return ['other 1']",
            "return ['other 2']", "return ['hasty 2']",
        ])

class TestLogs(SandboxCodeTestCase):
    """No trade value, code, cell or error text in any log."""

    async def _logs_of(self, *steps: Callable[[], Any]) -> str:
        with self.assertLogs(level="DEBUG") as logs:
            logging.getLogger("test").info("something, or assertLogs fails")
            for step in steps:
                await step()
        text = "\n".join(logs.output)
        for value in (_ACCOUNT, "secret-in-the-code", _CELL, _ERROR_TEXT, "AAPL", "ACME"):
            self.assertNotIn(value, text)
        return text

    async def test_every_outcome(self) -> None:
        self._store(_trade())
        self.deadline_s = 0.3

        async def get() -> None:
            await self.client.get(_TRADES_PATH, headers=self.auth)

        await self._logs_of(get)
        handlers: list[Handler] = [
            reply_with({"results": [{"cells": [_CELL]}] * 5}),
            reply_with({"results": [{"error": {"message": _ERROR_TEXT, "line": 1, "stack": []}}] * 5}),
            reply_with({"results": [{"cells": [_CELL]}]}),
            reply_with({"results": [{"cells": [_CELL], "more": _CELL}]}),
            reply_with({"error": {"code": "timed_out", "message": _ERROR_TEXT, "line": 1}}),
            reply_with({"error": {"code": "invalid_request", "message": _ERROR_TEXT, "line": 1}}),
            send(f"{_CELL}\n".encode()),
            lambda _: None,
        ]
        for handler in handlers:
            sandbox = self._start_sandbox(handler)
            await self._logs_of(self._preview)
            sandbox.close()
            Path(self.socket_path).unlink()

    async def test_unexpected_failure(self) -> None:
        """``json_errors`` logs it with its traceback."""
        self._store(_trade())
        self._start_sandbox(reply_with({"results": [{"cells": [_CELL]}] * 5}))
        with patch.object(preview, "SandboxCodePreviewResult", side_effect=RuntimeError("boom")):
            text = await self._logs_of(self._preview)
        self.assertIn("RuntimeError: boom", text)

    async def test_validation_error_of_an_answer_does_not_quote_it(self) -> None:
        with self.assertRaises(ValueError) as raised:
            SandboxCodeError.model_validate({"message": [_ERROR_TEXT], "line": None})
        self.assertNotIn(_ERROR_TEXT, str(raised.exception))
        with self.assertRaises(ValueError) as raised:
            SandboxCodePreviewResult.model_validate({"cells": [_CELL * 1000]})
        self.assertNotIn(_CELL, str(raised.exception))


if __name__ == "__main__":
    unittest.main()
