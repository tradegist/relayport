"""Unit tests for relay_core.main — poll loop outage reporting, startup."""

import asyncio
import contextlib
import io
import logging
import os
import signal
import unittest
from dataclasses import dataclass
from unittest.mock import AsyncMock, MagicMock, call, patch

from relay_core import BrokerRelay, FetchConfigError, FetchError, PollerConfig
from relay_core.console.state import CONSOLE_STATE_KEY
from relay_core.deliveries.recorder import RetryNotQueuedError
from relay_core.health import OutageAlert
from relay_core.integration import Integration
from relay_core.main import (
    NEEDS_ACTION_PAUSE_S,
    _poll_loop,
    _stop_trade_queue_on_signal,
    amain,
    hide_request_urls_in_logs,
    main,
    parse_is_local_stack,
)
from relay_core.notifier import NotificationError
from relay_core.notifier.google_sheet.sheet_access import find_sheet_access, register_sheet_access
from relay_core.notifier.google_sheet.test_support import FakeSheetAccess
from relay_core.owner_id import OwnerId
from relay_core.relay_id import RelayId

_IBKR = RelayId("ibkr")

# The admin, as ``prepare_console_dbs`` returns it.
_ADMIN = OwnerId("a" * 32)


def _relay(pollers: int = 1, interval: int = 600) -> BrokerRelay:
    configs = [
        PollerConfig(fetch=lambda: "<xml/>", parse=lambda _raw: ([], []), interval=interval)
        for _ in range(pollers)
    ]
    relay = BrokerRelay(
        id=_IBKR, broker="ibkr", name="ibkr",
        notifiers=[], poller_configs=configs, outage_alert_after_s=900,
    )
    relay.poll_locks = [asyncio.Lock() for _ in configs]
    return relay


_ALERT = OutageAlert(subject="s", body="b", key="outage:ibkr:poller")


@patch("relay_core.main.send_alert")
@patch("relay_core.main.OutageTracker")
@patch("relay_core.main.poll_once")
class TestPollLoopOutageReporting(unittest.IsolatedAsyncioTestCase):
    """Each cycle's outcome reaches the tracker; its alerts reach send_alert.

    poll_once's last side effect is CancelledError, which ends the loop.
    asyncio.sleep is mocked, so self.mock_sleep records each delay chosen.
    """

    def setUp(self) -> None:
        patcher = patch("relay_core.main.asyncio.sleep", new_callable=AsyncMock)
        self.mock_sleep = patcher.start()
        self.addCleanup(patcher.stop)

    async def _run(
        self, mock_poll: MagicMock, *outcomes: object, relay: BrokerRelay | None = None,
    ) -> None:
        mock_poll.side_effect = [*outcomes, asyncio.CancelledError()]
        with self.assertRaises(asyncio.CancelledError):
            await _poll_loop(relay or _relay(), 0)

    async def test_fetch_error_records_failure_with_reason(
        self, mock_poll: MagicMock, mock_tracker_cls: MagicMock, mock_send: MagicMock,
    ) -> None:
        tracker = mock_tracker_cls.return_value
        tracker.record_failure.return_value = None
        await self._run(mock_poll, FetchError("Flex SendRequest failed: [1018] Too many requests"))
        mock_tracker_cls.assert_called_once_with("ibkr", "poller", 900)
        tracker.record_failure.assert_called_once_with(
            "Flex SendRequest failed: [1018] Too many requests",
            needs_action=False, retry_in_s=None,
        )
        mock_send.assert_not_called()
        # A transient failure keeps the normal interval.
        self.assertEqual(self.mock_sleep.call_args_list, [call(600)])

    async def test_fetch_config_error_needs_action(
        self, mock_poll: MagicMock, mock_tracker_cls: MagicMock, mock_send: MagicMock,
    ) -> None:
        tracker = mock_tracker_cls.return_value
        tracker.record_failure.return_value = _ALERT
        await self._run(
            mock_poll, FetchConfigError("Flex SendRequest failed: [1015] Token is invalid."),
        )
        tracker.record_failure.assert_called_once_with(
            "Flex SendRequest failed: [1015] Token is invalid.",
            needs_action=True, retry_in_s=NEEDS_ACTION_PAUSE_S,
        )
        mock_send.assert_called_once_with(subject="s", body="b", key="outage:ibkr:poller")
        self.assertEqual(self.mock_sleep.call_args_list, [call(NEEDS_ACTION_PAUSE_S)])

    async def test_needs_action_pause_is_two_hours(
        self, mock_poll: MagicMock, mock_tracker_cls: MagicMock, mock_send: MagicMock,
    ) -> None:
        self.assertEqual(NEEDS_ACTION_PAUSE_S, 2 * 3600)

    async def test_pause_never_shortens_a_longer_interval(
        self, mock_poll: MagicMock, mock_tracker_cls: MagicMock, mock_send: MagicMock,
    ) -> None:
        mock_tracker_cls.return_value.record_failure.return_value = None
        await self._run(
            mock_poll, FetchConfigError("[1012] Token has expired."),
            relay=_relay(interval=4 * 3600),
        )
        self.assertEqual(self.mock_sleep.call_args_list, [call(4 * 3600)])

    async def test_poll_after_pause_returns_to_normal_interval(
        self, mock_poll: MagicMock, mock_tracker_cls: MagicMock, mock_send: MagicMock,
    ) -> None:
        tracker = mock_tracker_cls.return_value
        tracker.record_failure.return_value = None
        tracker.record_success.return_value = None
        await self._run(mock_poll, FetchConfigError("[1012] Token has expired."), [])
        self.assertEqual(
            self.mock_sleep.call_args_list, [call(NEEDS_ACTION_PAUSE_S), call(600)],
        )

    async def test_success_records_success(
        self, mock_poll: MagicMock, mock_tracker_cls: MagicMock, mock_send: MagicMock,
    ) -> None:
        tracker = mock_tracker_cls.return_value
        tracker.record_success.return_value = None
        await self._run(mock_poll, [])
        tracker.record_success.assert_called_once_with()
        tracker.record_failure.assert_not_called()

    async def test_notification_error_counts_as_fetch_success(
        self, mock_poll: MagicMock, mock_tracker_cls: MagicMock, mock_send: MagicMock,
    ) -> None:
        """Delivery failures alert from the notifier — not a broker outage."""
        tracker = mock_tracker_cls.return_value
        tracker.record_success.return_value = None
        await self._run(mock_poll, NotificationError([("WebhookNotifier", RuntimeError("503"))]))
        tracker.record_success.assert_called_once_with()
        tracker.record_failure.assert_not_called()

    async def test_unqueued_delivery_retry_is_not_a_broker_outage(
        self, mock_poll: MagicMock, mock_tracker_cls: MagicMock, mock_send: MagicMock,
    ) -> None:
        """The fetch worked; only the deliveries db write failed."""
        tracker = mock_tracker_cls.return_value
        tracker.record_success.return_value = None
        await self._run(mock_poll, RetryNotQueuedError("cannot queue the retry"))
        tracker.record_success.assert_called_once_with()
        tracker.record_failure.assert_not_called()

    async def test_unexpected_error_reports_type_only(
        self, mock_poll: MagicMock, mock_tracker_cls: MagicMock, mock_send: MagicMock,
    ) -> None:
        tracker = mock_tracker_cls.return_value
        tracker.record_failure.return_value = None
        await self._run(mock_poll, KeyError("https://example.com/?t=secret"))
        reason = tracker.record_failure.call_args.args[0]
        self.assertEqual(reason, "Poll cycle crashed with KeyError — see relay logs")
        self.assertNotIn("secret", reason)

    async def test_tracker_alert_is_sent(
        self, mock_poll: MagicMock, mock_tracker_cls: MagicMock, mock_send: MagicMock,
    ) -> None:
        tracker = mock_tracker_cls.return_value
        tracker.record_failure.return_value = _ALERT
        await self._run(mock_poll, FetchError("down"))
        mock_send.assert_called_once_with(subject="s", body="b", key="outage:ibkr:poller")

    async def test_multi_poller_relay_names_each_poller(
        self, mock_poll: MagicMock, mock_tracker_cls: MagicMock, mock_send: MagicMock,
    ) -> None:
        mock_poll.side_effect = [asyncio.CancelledError()]
        with self.assertRaises(asyncio.CancelledError):
            await _poll_loop(_relay(pollers=2), 1)
        self.assertEqual(mock_tracker_cls.call_args, call("ibkr", "poller 2", 900))


_CONSOLE_STATE = MagicMock()


@dataclass(frozen=True, slots=True)
class _StartupMocks:
    hide_request_urls_in_logs: MagicMock
    prepare_console_dbs: MagicMock
    load_relays: MagicMock
    validate_delivery_settings: MagicMock
    delivery_retry_worker: AsyncMock
    start_api_server: AsyncMock
    build_integration: MagicMock
    integration: Integration
    integration_job: AsyncMock
    delete_latest_trades: MagicMock
    start_latest_trade_recorder: MagicMock
    start_trade_queue: MagicMock
    pause_job: MagicMock


async def _start_amain(
    test: unittest.TestCase, web_console_enabled: str, *, is_local_stack: bool = False,
) -> _StartupMocks:
    """Run amain() until it waits forever, then stop it."""
    integration_job = AsyncMock()
    integration = Integration("example", MagicMock(), [integration_job])
    with patch.dict(os.environ, {"WEB_CONSOLE_ENABLED": web_console_enabled}), \
         patch("relay_core.main.configure_logging"), \
         patch("relay_core.main.hide_request_urls_in_logs") as hide_urls, \
         patch("relay_core.main.prepare_console_dbs", return_value=_ADMIN) as prepare, \
         patch("relay_core.main.load_relays", return_value=[]) as load_relays, \
         patch(
             "relay_core.main.delete_latest_trades_of_relays_not_loaded",
         ) as delete_latest_trades, \
         patch("relay_core.main.start_latest_trade_recorder") as start_recorder, \
         patch("relay_core.main.start_trade_queue") as start_trade_queue, \
         patch("relay_core.main.init_relays"), \
         patch("relay_core.main.start_api_server", new_callable=AsyncMock) as start_api, \
         patch(
             "relay_core.main.build_google_integration", return_value=integration,
         ) as build_integration, \
         patch("relay_core.main.validate_delivery_settings") as validate, \
         patch("relay_core.main.FailingNotifierPauseJob") as pause_job, \
         patch("relay_core.main.run_delivery_retries", new_callable=AsyncMock) as worker:
        pause_job.return_value.run_forever = AsyncMock()
        start_api.return_value = {CONSOLE_STATE_KEY: _CONSOLE_STATE}
        task = asyncio.get_running_loop().create_task(
            amain(is_local_stack=is_local_stack),
        )
        # Everything amain awaits before its final wait is mocked, so a
        # few loop turns reach that wait and run the tasks it started.
        for _ in range(3):
            await asyncio.sleep(0)
        test.assertFalse(task.done())
        task.cancel()
        with test.assertRaises(asyncio.CancelledError):
            await task
    return _StartupMocks(
        hide_urls, prepare, load_relays, validate, worker, start_api, build_integration,
        integration, integration_job, delete_latest_trades, start_recorder,
        start_trade_queue, pause_job,
    )


class TestDeliveryRetryWorkerStartup(unittest.IsolatedAsyncioTestCase):
    """The delivery retry worker runs only with the web console on.

    With the flag off nothing of the deliveries db may run: the worker would
    create deliveries.db, and a bad delivery setting would stop a relay that
    does not use it.
    """

    async def test_worker_starts_with_the_web_console_on(self) -> None:
        mocks = await _start_amain(self, "true")
        mocks.validate_delivery_settings.assert_called_once_with()
        mocks.delivery_retry_worker.assert_awaited_once_with()

    async def test_worker_does_not_start_with_the_web_console_off(self) -> None:
        mocks = await _start_amain(self, "false")
        mocks.validate_delivery_settings.assert_not_called()
        mocks.delivery_retry_worker.assert_not_called()


class TestFailingNotifierPauseJobAtStartup(unittest.IsolatedAsyncioTestCase):
    async def test_runs_with_the_relays_and_the_lock_of_the_console(self) -> None:
        mocks = await _start_amain(self, "true")
        mocks.pause_job.assert_called_once_with(
            _CONSOLE_STATE.relays, _CONSOLE_STATE.mutation_lock,
        )
        mocks.pause_job.return_value.run_forever.assert_awaited_once_with()

    async def test_does_not_run_with_the_web_console_off(self) -> None:
        mocks = await _start_amain(self, "false")
        mocks.pause_job.assert_not_called()


class TestLatestTradesAtStartup(unittest.IsolatedAsyncioTestCase):
    async def test_kept_with_the_web_console_on(self) -> None:
        mocks = await _start_amain(self, "true")
        mocks.start_latest_trade_recorder.assert_called_once_with()
        mocks.delete_latest_trades.assert_called_once_with(_ADMIN, [])

    async def test_neither_kept_nor_deleted_with_the_web_console_off(self) -> None:
        mocks = await _start_amain(self, "false")
        mocks.start_latest_trade_recorder.assert_not_called()
        mocks.delete_latest_trades.assert_not_called()


class TestTradeQueueAtStartup(unittest.IsolatedAsyncioTestCase):
    """The trade queue lives in the deliveries db, so it runs only with the web console on."""

    async def test_starts_with_the_web_console_on(self) -> None:
        mocks = await _start_amain(self, "true")
        mocks.start_trade_queue.assert_called_once_with()

    async def test_does_not_start_with_the_web_console_off(self) -> None:
        mocks = await _start_amain(self, "false")
        mocks.start_trade_queue.assert_not_called()


class TestStopSignal(unittest.IsolatedAsyncioTestCase):
    async def test_trade_queue_ends_its_writes_before_the_process_ends(self) -> None:
        events: list[str] = []

        def stop(wait_s: float) -> bool:
            events.append(f"stop {wait_s:g}")
            return True

        def end_the_process(code: int) -> None:
            events.append(f"exit {code}")

        trade_queue = MagicMock()
        trade_queue.stop.side_effect = stop
        with patch("relay_core.main.os._exit", side_effect=end_the_process):
            task = asyncio.get_running_loop().create_task(
                _stop_trade_queue_on_signal(trade_queue),
            )
            await asyncio.sleep(0)
            self.assertEqual(events, [])
            os.kill(os.getpid(), signal.SIGTERM)
            await asyncio.wait_for(task, timeout=5)
        self.assertEqual(events, ["stop 8", "exit 0"])

    async def test_no_handler_with_the_web_console_off(self) -> None:
        """Without the trade queue the relay stops exactly as it did: by being killed."""
        before = signal.getsignal(signal.SIGTERM)
        await _start_amain(self, "false")
        self.assertIs(signal.getsignal(signal.SIGTERM), before)


class TestIntegrationsAtStartup(unittest.IsolatedAsyncioTestCase):
    async def test_api_gets_them_and_their_jobs_run(self) -> None:
        mocks = await _start_amain(self, "true")
        mocks.start_api_server.assert_awaited_once_with(
            [], [mocks.integration], is_local_stack=False,
        )
        mocks.integration_job.assert_awaited_once_with()

    async def test_notifiers_get_the_sheet_access_before_the_relays_load(self) -> None:
        self.addCleanup(register_sheet_access, None)
        access = FakeSheetAccess()
        integration = Integration("example", MagicMock(), sheet_access=access)
        seen: list[object] = []

        def load(*_args: object, **_options: object) -> list[object]:
            seen.append(find_sheet_access())
            raise SystemExit("stop here")

        with patch.dict(os.environ, {"WEB_CONSOLE_ENABLED": "true"}), \
             patch("relay_core.main.configure_logging"), \
             patch("relay_core.main.hide_request_urls_in_logs"), \
             patch("relay_core.main.build_google_integration", return_value=integration), \
             patch("relay_core.main.prepare_console_dbs", return_value=_ADMIN), \
             patch("relay_core.main.load_relays", side_effect=load), \
             self.assertRaises(SystemExit):
            await amain(is_local_stack=False)
        self.assertEqual(seen, [access])

    async def test_none_with_the_web_console_off(self) -> None:
        mocks = await _start_amain(self, "false")
        mocks.build_integration.assert_not_called()
        mocks.start_api_server.assert_awaited_once_with([], [], is_local_stack=False)

    async def test_one_that_cannot_be_built_stops_the_start_before_anything_is_written(
        self,
    ) -> None:
        with patch.dict(os.environ, {"WEB_CONSOLE_ENABLED": "true"}), \
             patch("relay_core.main.configure_logging"), \
             patch("relay_core.main.hide_request_urls_in_logs"), \
             patch(
                 "relay_core.main.build_google_integration",
                 side_effect=SystemExit("CONSOLE_PUBLIC_URL is required"),
             ), \
             patch("relay_core.main.prepare_console_dbs") as prepare, \
             self.assertRaisesRegex(SystemExit, "CONSOLE_PUBLIC_URL"):
            await amain(is_local_stack=False)
        prepare.assert_not_called()


class TestConsoleDbsArePreparedAtStartup(unittest.IsolatedAsyncioTestCase):
    """The console's databases are prepared first — only with the web console on.

    With the flag off there are no users and nothing is owned: preparing
    would create the console db and require a CONSOLE_PASSWORD a headless
    deployment does not have.
    """

    async def test_relays_load_for_the_admin_with_the_web_console_on(self) -> None:
        with patch("relay_core.main.time.time", return_value=1234.9):
            mocks = await _start_amain(self, "true")
        mocks.prepare_console_dbs.assert_called_once_with(now=1234)
        # The admin owns every relay defined in env.
        mocks.load_relays.assert_called_once_with(_ADMIN, is_local_stack=False)

    async def test_start_says_once_that_the_debug_inbox_is_on(self) -> None:
        """Not each build of a notifier, which happens again and again."""
        with patch.dict(os.environ, {"DEBUG_WEBHOOK_PATH": "zz-debug-path"}), \
             self.assertLogs("relays", level="INFO") as logs:
            await _start_amain(self, "false")
        said = [line for line in logs.output if "DEBUG_WEBHOOK_PATH" in line]
        self.assertEqual(len(said), 1)
        self.assertNotIn("zz-debug-path", said[0])

    async def test_start_says_nothing_of_the_debug_inbox_while_it_is_off(self) -> None:
        with patch.dict(os.environ), self.assertLogs(level="INFO") as logs:
            os.environ.pop("DEBUG_WEBHOOK_PATH", None)
            await _start_amain(self, "false")
        self.assertFalse(any("DEBUG_WEBHOOK_PATH" in line for line in logs.output))

    async def test_preparing_comes_first(self) -> None:
        """A failure must stop the start before anything else reads the console db."""
        with patch.dict(os.environ, {"WEB_CONSOLE_ENABLED": "true"}), \
             patch("relay_core.main.build_google_integration"), \
             patch("relay_core.main.configure_logging"), \
             patch("relay_core.main.hide_request_urls_in_logs"), \
             patch(
                 "relay_core.main.prepare_console_dbs",
                 side_effect=SystemExit("CONSOLE_PASSWORD is required"),
             ), \
             patch("relay_core.main.load_relays") as load_relays, \
             self.assertRaises(SystemExit):
            await amain(is_local_stack=False)
        load_relays.assert_not_called()

    async def test_nothing_is_prepared_and_nobody_owns_the_relays_with_the_web_console_off(
        self,
    ) -> None:
        mocks = await _start_amain(self, "false")
        mocks.prepare_console_dbs.assert_not_called()
        mocks.load_relays.assert_called_once_with(None, is_local_stack=False)


class TestLocalStackArgument(unittest.IsolatedAsyncioTestCase):
    """Only the command line says that this is the local stack."""

    def test_is_off_unless_given(self) -> None:
        with patch.dict(os.environ, {"LOCAL_STACK": "true", "IS_LOCAL_STACK": "true"}):
            self.assertFalse(parse_is_local_stack([]))
        self.assertTrue(parse_is_local_stack(["--local-stack"]))

    def test_unknown_or_shortened_argument_stops_the_start(self) -> None:
        for argument in ("--local", "--local-stack=true", "local-stack"):
            with self.subTest(argument=argument), \
                 contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                parse_is_local_stack([argument])

    def test_main_passes_it_on(self) -> None:
        for arguments, is_local_stack in (([], False), (["--local-stack"], True)):
            with self.subTest(arguments=arguments), \
                 patch("sys.argv", ["relay_core.main", *arguments]), \
                 patch("relay_core.main.amain", new_callable=MagicMock) as mock_amain, \
                 patch("relay_core.main.asyncio.run"):
                main()
            mock_amain.assert_called_once_with(is_local_stack=is_local_stack)

    async def test_reaches_the_relays_and_the_api(self) -> None:
        mocks = await _start_amain(self, "false", is_local_stack=True)
        mocks.load_relays.assert_called_once_with(None, is_local_stack=True)
        mocks.start_api_server.assert_awaited_once_with([], [], is_local_stack=True)


class TestRequestUrlsInLogs(unittest.IsolatedAsyncioTestCase):
    """httpx logs the URL of every request, and one to an external service can hold a file id."""

    async def test_hidden_only_with_the_web_console_on(self) -> None:
        on, off = await _start_amain(self, "true"), await _start_amain(self, "false")
        on.hide_request_urls_in_logs.assert_called_once_with()
        off.hide_request_urls_in_logs.assert_not_called()

    def test_neither_httpx_nor_httpcore_logs_below_warning(self) -> None:
        """httpcore logs request headers, tokens included, at DEBUG."""
        loggers = [logging.getLogger(name) for name in ("httpx", "httpcore")]
        for logger in loggers:
            self.addCleanup(logger.setLevel, logger.level)
            logger.setLevel(logging.DEBUG)
        hide_request_urls_in_logs()
        for logger in loggers:
            self.assertFalse(logger.isEnabledFor(logging.INFO))
            self.assertTrue(logger.isEnabledFor(logging.WARNING))
