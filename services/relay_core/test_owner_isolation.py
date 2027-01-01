"""Unit tests for what keeps one owner's data from another, below the console API.

Three guarantees:

* Every statement of an owner-bound store names ``owner_id``, and every
  public method of such a store is exercised here, so a new one cannot be
  added without this check.
* An engine never sends a fill to a notifier of another owner, and never
  marks that fill as processed.
* With the web console off nothing is owned and no console file is opened.

The route side (two users of one console) is in
``console/test_isolation.py``; the registry, the live reload and the retry
worker have their own cases in ``test_registry.py``,
``notifier/test_relay_scope.py`` and ``deliveries/test_retries.py``.
"""

import inspect
import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, get_args
from unittest.mock import MagicMock, patch

import pytest

from relay_core import BrokerRelay, PollerConfig
from relay_core.console_db.connection import connect as connect_console_db
from relay_core.console_db.google_connections import (
    OwnedGoogleConnections,
    SignedInAccount,
    StoredRefreshToken,
)
from relay_core.console_db.notifiers import NotifierRow, OwnedNotifiers, RelayPortPause
from relay_core.console_db.test_support import insert_user
from relay_core.console_db.users import UserId
from relay_core.context import _reset, get_relay, init_relays
from relay_core.dedup import get_processed_ids, init_db
from relay_core.deliveries.latest_trades import OwnedLatestTrades
from relay_core.deliveries.store import DeliveryKey, OwnedDeliveries
from relay_core.deliveries.store import connect as connect_deliveries_db
from relay_core.deliveries.trade_queue.code_error import CodeErrorDetail
from relay_core.deliveries.trade_queue.code_runs import CodeRun, OwnedCodeRuns
from relay_core.deliveries.trade_queue.store import OwnedTradeQueue, SendEnd, TradesToQueue
from relay_core.listener_engine import _send_and_mark
from relay_core.notifier import NotifierOwnerMismatchError
from relay_core.owner_id import OwnerId
from relay_core.poller_engine import poll_once
from relay_core.registry import load_relays
from relay_core.relay_id import RelayId
from relay_core.routes import create_app
from shared import BuySell, Fill, aggregate_fills

_IBKR = RelayId("ibkr")

_OWNER = OwnerId("a" * 32)
_OTHER_OWNER = OwnerId("b" * 32)

_NOW = 1_800_000_000

_ROW = NotifierRow(
    id="n1", owner_id=_OWNER, type="webhook", name="Prod hook", enabled=True, relays=None,
    settings_json='{"url":"https://example.com/hook"}', secrets_json='{"secret":"s"}',
    created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z",
    turned_on_at=None, relayport_pause=None,
)
_KEY = DeliveryKey(relay_id=_IBKR, delivery_id="d1", notifier_id="n1")


def _public_method_names(store_class: type) -> set[str]:
    return {
        name for name, _ in inspect.getmembers(store_class, inspect.isfunction)
        if not name.startswith("_")
    }


def _record_statements(
    conn: sqlite3.Connection, calls: dict[str, Callable[[], object]],
) -> dict[str, list[str]]:
    """Run each call and return the row statements SQLite executed for it."""
    statements_by_method: dict[str, list[str]] = {}
    for method_name, call in calls.items():
        recorded: list[str] = []
        conn.set_trace_callback(recorded.append)
        try:
            call()
        finally:
            conn.set_trace_callback(None)
        statements_by_method[method_name] = [
            statement for statement in recorded
            if statement.lstrip().upper().startswith(("SELECT", "INSERT", "UPDATE", "DELETE"))
        ]
    return statements_by_method


def _assert_every_statement_names_the_owner(
    store_class: type, statements_by_method: dict[str, list[str]],
) -> None:
    # A public method without a call above was never checked.
    assert set(statements_by_method) == _public_method_names(store_class)
    for method_name, statements in statements_by_method.items():
        assert statements, f"{store_class.__name__}.{method_name} ran no statement"
        for statement in statements:
            assert "owner_id" in statement, (
                f"{store_class.__name__}.{method_name} runs a statement without owner_id: "
                f"{statement}"
            )


class TestEveryStatementOfAnOwnedStoreNamesTheOwner:
    def test_owned_notifiers(self, tmp_path: Path) -> None:
        with connect_console_db(str(tmp_path / "console.sqlite")) as conn:
            notifiers = OwnedNotifiers(conn, _OWNER)

            def insert_without_commit() -> None:
                notifiers.insert_without_commit(_ROW)
                conn.commit()

            statements = _record_statements(conn, {
                "insert_without_commit": insert_without_commit,
                "list_notifiers": notifiers.list_notifiers,
                "list_notifiers_of_type": lambda: notifiers.list_notifiers_of_type("webhook"),
                "get_notifier": lambda: notifiers.get_notifier("n1"),
                "pause_without_commit": lambda: notifiers.pause_without_commit(
                    "n1", RelayPortPause(paused_at="2026-01-08T00:00:00Z", after_days=7),
                ),
                "update_notifier": lambda: notifiers.update_notifier(_ROW),
                "delete_notifier": lambda: notifiers.delete_notifier("n1"),
                "insert_notifier": lambda: notifiers.insert_notifier(_ROW),
            })
        _assert_every_statement_names_the_owner(OwnedNotifiers, statements)

    def test_owned_google_connections(self, tmp_path: Path) -> None:
        account = SignedInAccount("permission-1", "person@example.com", "token")
        with connect_console_db(str(tmp_path / "console.sqlite")) as conn:
            insert_user(conn, UserId(_OWNER))
            connections = OwnedGoogleConnections(conn, _OWNER)

            def save_connection() -> None:
                # Inserts, then updates.
                for _ in range(2):
                    connections.save_connection(
                        account, id_if_new="g1", max_connections=3, now=_NOW,
                    )

            statements = _record_statements(conn, {
                "save_connection": save_connection,
                "list_connections": connections.list_connections,
                "get_connection": lambda: connections.get_connection("g1"),
                "find_account_hash": lambda: connections.find_account_hash("g1"),
                "get_refresh_token": lambda: connections.get_refresh_token("g1"),
                "renew_connection": lambda: connections.renew_connection("g1", account, now=_NOW),
                "record_refreshed": lambda: connections.record_refreshed("g1", now=_NOW),
                "record_ended": lambda: connections.record_ended(
                    "g1", StoredRefreshToken("token", "stored"), now=_NOW,
                ),
                "delete_connection": lambda: connections.delete_connection("g1"),
            })
        _assert_every_statement_names_the_owner(OwnedGoogleConnections, statements)

    def test_owned_deliveries(self, tmp_path: Path) -> None:
        with connect_deliveries_db(str(tmp_path / "deliveries.sqlite")) as conn:
            deliveries = OwnedDeliveries(conn, _OWNER)
            statements = _record_statements(conn, {
                "record_send_outcome": lambda: deliveries.record_send_outcome(
                    _KEY, notifier_name="Prod hook", state="retrying", attempts=1,
                    error="HTTP 503", now=_NOW, payload_json="{}", next_attempt_at=_NOW + 60,
                ),
                "get_retry_payload": lambda: deliveries.get_retry_payload(_KEY),
                "get_delivery_states": lambda: deliveries.get_delivery_states(_IBKR, "d1"),
                "record_retry_outcome": lambda: deliveries.record_retry_outcome(
                    _KEY, state="delivered", was_sent=True, error=None, now=_NOW + 60,
                ),
                "record_skipped": lambda: deliveries.record_skipped(
                    DeliveryKey(relay_id=_IBKR, delivery_id="d2", notifier_id="n1"),
                    notifier_name="Prod hook", now=_NOW,
                ),
                "count_deliveries_by_notifier": lambda: deliveries.count_deliveries_by_notifier(
                    ["n1"], _NOW,
                ),
            })
        _assert_every_statement_names_the_owner(OwnedDeliveries, statements)

    def test_owned_latest_trades(self, tmp_path: Path) -> None:
        [trade] = aggregate_fills([_fill()])
        with connect_deliveries_db(str(tmp_path / "deliveries.sqlite")) as conn:
            latest_trades = OwnedLatestTrades(conn, _OWNER)
            statements = _record_statements(conn, {
                "record_trade": lambda: latest_trades.record_trade(
                    _IBKR, trade, executed_at=_NOW, is_made_up=False,
                ),
                "list_latest_trades": latest_trades.list_latest_trades,
                "find_relays_keeping_none": latest_trades.find_relays_keeping_none,
                "set_keeps_latest_trade": lambda: latest_trades.set_keeps_latest_trade(
                    _IBKR, False,
                ),
                "delete_trades_of_other_relays": (
                    lambda: latest_trades.delete_trades_of_other_relays([_IBKR])
                ),
            })
        _assert_every_statement_names_the_owner(OwnedLatestTrades, statements)


    def test_owned_trade_queue(self, tmp_path: Path) -> None:
        [trade] = aggregate_fills([_fill()])
        waiting = DeliveryKey(relay_id=_IBKR, delivery_id="d1", notifier_id="q1")
        ended = DeliveryKey(relay_id=_IBKR, delivery_id="d2", notifier_id="q1")
        lost = DeliveryKey(relay_id=_IBKR, delivery_id="d3", notifier_id="q1")

        def entry(key: DeliveryKey) -> TradesToQueue:
            return TradesToQueue(
                key=key, notifier_name="Sheet", broker="ibkr",
                trades=[trade.model_copy(update={"orderId": key.delivery_id})],
                keep_until=_NOW + 86400, has_debug_override=False,
            )

        with connect_deliveries_db(str(tmp_path / "deliveries.sqlite")) as conn:
            queue = OwnedTradeQueue(conn, _OWNER)

            def forget_code_error() -> None:
                queue.record_code_error(
                    "q1", CodeErrorDetail("The code crashed", "x", 1, (), ()), try_round=0, now=_NOW,
                )
                queue.forget_code_error("q1")

            def refuse_begun_attempts() -> None:
                queue.refuse_begun_attempts_without_commit("q1")
                conn.commit()

            statements = _record_statements(conn, {
                "queue_trades": lambda: queue.queue_trades(
                    [entry(waiting), entry(ended), entry(lost)], now=_NOW,
                ),
                "get_usage": queue.get_usage,
                # While a delivery waits with another time: it writes only then.
                "apply_keep_unsent_days": lambda: queue.apply_keep_unsent_days("q1", 3),
                "find_trades_not_handled": lambda: queue.find_trades_not_handled(
                    DeliveryKey(relay_id=_IBKR, delivery_id="d9", notifier_id="q1"),
                    "ibkr", [trade],
                ),
                "begin_direct_send": lambda: queue.begin_direct_send(
                    waiting, "ibkr", [trade], now=_NOW,
                ),
                "end_direct_send": lambda: [
                    queue.end_direct_send(
                        waiting, "ibkr", [trade], end, notifier_name="Sheet", now=_NOW,
                    )
                    for end in get_args(SendEnd)
                ],
                "give_up_unanswered_trades": lambda: queue.give_up_unanswered_trades(
                    waiting, "ibkr", [trade], notifier_name="Sheet", now=_NOW,
                ),
                "record_trades_sent_directly": lambda: queue.record_trades_sent_directly(
                    waiting, "ibkr", [trade], now=_NOW,
                ),
                "list_due_deliveries": lambda: queue.list_due_deliveries(
                    "q1", now=_NOW, limit=10,
                ),
                "find_first_part_number": lambda: queue.find_first_part_number(waiting),
                "read_part": lambda: queue.read_part(waiting, 0),
                "begin_send": lambda: queue.begin_send(
                    waiting, 0, seen_unanswered_send_count=0, try_round=0, now=_NOW,
                ),
                "end_send": lambda: queue.end_send(waiting, 0, "no_answer"),
                "record_failure": lambda: queue.record_failure(
                    waiting, error="HTTP 503", owner_detail="detail", next_attempt_at=_NOW,
                    try_round=0, now=_NOW,
                ),
                "get_error_detail": lambda: queue.get_error_detail(waiting),
                "record_code_error": lambda: queue.record_code_error(
                    "q1", CodeErrorDetail("The code crashed", "x", 1, (), ()), try_round=0, now=_NOW,
                ),
                "find_code_error": lambda: queue.find_code_error("q1"),
                "get_notifier_state_and_code_error": (
                    lambda: queue.get_notifier_state_and_code_error("q1")
                ),
                # Each of the two writes only while there is an error.
                "forget_code_error_before": lambda: queue.forget_code_error_before(
                    "q1", _NOW + 1,
                ),
                "forget_code_error": forget_code_error,
                "count_waiting_trades": lambda: queue.count_waiting_trades("q1"),
                "find_last_problem": lambda: queue.find_last_problem("q1"),
                "find_last_delivery_problem": lambda: queue.find_last_delivery_problem("q1"),
                "postpone_deliveries": lambda: queue.postpone_deliveries(
                    "q1", relay_id=_IBKR, until=_NOW, try_round=0, now=_NOW,
                ),
                "postpone_delivery": lambda: queue.postpone_delivery(
                    waiting, until=_NOW, try_round=0,
                ),
                "record_part_written": lambda: queue.record_part_written(waiting, 0, now=_NOW),
                "record_part_lost": lambda: queue.record_part_lost(
                    lost, 0, error="No answer", now=_NOW,
                ),
                "end_delivery": lambda: queue.end_delivery(
                    ended, error="Gone", reports_loss=True, now=_NOW,
                ),
                "end_deliveries_of_notifier": lambda: queue.end_deliveries_of_notifier(
                    "q1", error="Deleted", reports_loss=False, now=_NOW,
                ),
                "get_notifier_state": lambda: queue.get_notifier_state("q1"),
                "record_notifier_failure": lambda: queue.record_notifier_failure(
                    "q1", hold_cause="destination", try_round=0, now=_NOW,
                ),
                "hold_for_wait": lambda: queue.hold_for_wait(
                    "q1", cause="rows_per_hour", until=_NOW + 60, try_round=0, now=_NOW,
                ),
                "find_limit_wait": lambda: queue.find_limit_wait("q1", now=_NOW),
                "count_rows": lambda: queue.count_rows(3, now=_NOW),
                "give_back_rows": lambda: queue.give_back_rows(3, counted_at=_NOW),
                "record_notifier_success": lambda: queue.record_notifier_success(
                    "q1", now=_NOW,
                ),
                "try_at_once": lambda: [
                    queue.try_at_once("q1", now=_NOW),
                    queue.try_at_once("q1", now=_NOW, unless_send_unanswered=True),
                    queue.try_at_once("q1", now=_NOW, is_turned_on=True),
                ],
                "record_counted_failure": lambda: queue.record_counted_failure(
                    "q1", try_round=queue.get_notifier_state("q1").try_round, now=_NOW,
                ),
                "set_pause_warning_due_since": lambda: queue.set_pause_warning_due_since(
                    "q1", _NOW,
                ),
                "move_failing_times_back": lambda: queue.move_failing_times_back(
                    "q1", seconds=60,
                ),
                "forget_failures_before": lambda: queue.forget_failures_before("q1", _NOW),
                "mark_sending_directly": lambda: queue.mark_sending_directly("q1", now=_NOW),
                "is_send_under_way": lambda: queue.is_send_under_way("q1", begun_after=0),
                "clear_sending_directly": lambda: queue.clear_sending_directly("q1"),
                "refuse_begun_attempts_without_commit": refuse_begun_attempts,
                "record_direct_success": lambda: queue.record_direct_success("q1", now=_NOW),
                "is_email_due": lambda: queue.is_email_due(
                    "q1", "first_failure", interval_s=60, now=_NOW,
                ),
                "was_emailed_since": lambda: queue.was_emailed_since(
                    "q1", "first_failure", _NOW,
                ),
                "record_email": lambda: queue.record_email("q1", "first_failure", now=_NOW),
                "summarise_unreported_losses": lambda: queue.summarise_unreported_losses("q1"),
                "record_losses_reported": lambda: queue.record_losses_reported(
                    queue.summarise_unreported_losses("q1"),
                ),
                "forget_notifier": lambda: queue.forget_notifier("q1"),
            })
        _assert_every_statement_names_the_owner(OwnedTradeQueue, statements)

    def test_owned_code_runs(self, tmp_path: Path) -> None:
        with connect_deliveries_db(str(tmp_path / "deliveries.sqlite")) as conn:
            code_runs = OwnedCodeRuns(conn, _OWNER)
            statements = _record_statements(conn, {
                "record_run": lambda: code_runs.record_run(CodeRun(
                    notifier_id="q1", ran_at=_NOW, trade_count=1, request_bytes=10,
                    waited_ms=1, ran_ms=2, outcome="done",
                )),
                "list_runs": lambda: code_runs.list_runs(since=0),
            })
        _assert_every_statement_names_the_owner(OwnedCodeRuns, statements)


def _fill() -> Fill:
    return Fill(
        source="flex", symbol="AAPL", assetClass="equity", side=BuySell.BUY,
        volume=1.0, price=100.0, cost=100.0, fee=0.0,
        execId="TX1", orderId="ORD1", timestamp="2025-04-03T10:00:00", raw={},
    )


def _notifier(notifier_id: str, owner_id: OwnerId | None) -> MagicMock:
    notifier = MagicMock()
    notifier.owner_id = owner_id
    notifier.instance_label = notifier_id
    notifier.display_name = f"Notifier {notifier_id}"
    return notifier


@pytest.fixture(autouse=True)
def _quiet(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from relay_core.fx import _reset_for_tests

    monkeypatch.setenv("FX_RATES_ENABLED", "false")
    _reset_for_tests()
    with patch("relay_core.notifier.send_alert"), patch("relay_core.notifier.log_payload"), \
         patch("relay_core.poller_engine.log_fills"), \
         patch("relay_core.listener_engine.log_fills"):
        yield
    _reset_for_tests()
    _reset()


def _run_relay(notifiers: list[MagicMock], owner_id: OwnerId | None) -> None:
    config = PollerConfig(fetch=lambda: "<xml/>", parse=lambda _raw: ([_fill()], []), interval=600)
    _reset()
    init_relays([
        BrokerRelay(
            id=_IBKR, broker="ibkr", name="ibkr", notifiers=list(notifiers),
            owner_id=owner_id, poller_configs=[config],
        ),
    ])


def _meta_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT)")
    conn.commit()
    return conn


class TestAnEngineNeverSendsToANotifierOfAnotherOwner:
    """A relay's list that holds another owner's notifier: nothing leaves, nothing is marked."""

    def test_poller(self) -> None:
        mine, theirs = _notifier("mine", _OWNER), _notifier("theirs", _OTHER_OWNER)
        _run_relay([mine, theirs], _OWNER)
        dedup_db = init_db(Path(":memory:"))

        with pytest.raises(NotifierOwnerMismatchError):
            poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=_meta_db())

        mine.send.assert_not_called()
        theirs.send.assert_not_called()
        # Not marked: the fill is delivered once the list is right again.
        assert get_processed_ids(dedup_db, {"ibkr:TX1"}) == set()

    def test_listener(self, tmp_path: Any) -> None:
        mine, theirs = _notifier("mine", _OWNER), _notifier("theirs", _OTHER_OWNER)
        _run_relay([mine, theirs], _OWNER)
        db_path = str(tmp_path / "dedup.db")

        with pytest.raises(NotifierOwnerMismatchError):
            _send_and_mark(_IBKR, [_fill()], db_path)

        mine.send.assert_not_called()
        theirs.send.assert_not_called()
        conn = init_db(Path(db_path))
        try:
            assert get_processed_ids(conn, {"ibkr:TX1"}) == set()
        finally:
            conn.close()

    def test_poller_sends_when_every_notifier_is_the_relays_owners(self) -> None:
        mine = _notifier("mine", _OWNER)
        _run_relay([mine], _OWNER)
        dedup_db = init_db(Path(":memory:"))

        poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=_meta_db())

        mine.send.assert_called_once()
        assert get_processed_ids(dedup_db, {"ibkr:TX1"}) == {"ibkr:TX1"}

    def test_poller_replay_sends_for_the_relays_owner_too(self) -> None:
        """A replay re-sends fills that are already processed."""
        mine = _notifier("mine", _OWNER)
        _run_relay([mine], _OWNER)
        dedup_db, meta_db = init_db(Path(":memory:")), _meta_db()
        poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db)

        poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db, replay=1)

        assert mine.send.call_count == 2

    def test_poller_replay_refuses_a_notifier_of_another_owner(self) -> None:
        mine = _notifier("mine", _OWNER)
        _run_relay([mine], _OWNER)
        dedup_db, meta_db = init_db(Path(":memory:")), _meta_db()
        poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db)
        theirs = _notifier("theirs", _OTHER_OWNER)
        get_relay(_IBKR).notifiers = [mine, theirs]

        with pytest.raises(NotifierOwnerMismatchError):
            poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=meta_db, replay=1)

        theirs.send.assert_not_called()


class TestNothingIsOwnedWithTheWebConsoleOff:
    """No console db, no deliveries db: neither file is opened, let alone made."""

    @pytest.fixture(autouse=True)
    def _web_console_off(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.config_dir = tmp_path / "config"
        monkeypatch.delenv("WEB_CONSOLE_ENABLED", raising=False)
        monkeypatch.delenv("DEBUG_WEBHOOK_PATH", raising=False)
        monkeypatch.delenv("FAKE_FILL_RELAYS", raising=False)
        monkeypatch.setenv("RELAYS", "")
        monkeypatch.setenv("API_TOKEN", "test-token")
        monkeypatch.setenv("CONSOLE_DB_PATH", str(self.config_dir / "console.sqlite"))
        monkeypatch.setenv("DELIVERIES_DB_PATH", str(self.config_dir / "deliveries.sqlite"))

    def test_loading_relays_serving_the_api_and_sending_a_fill_open_no_console_file(
        self,
    ) -> None:
        assert load_relays() == []

        # A notifier built from env: nobody owns it, like its relay.
        from_env = _notifier("", None)
        _run_relay([from_env], None)
        create_app([])
        dedup_db = init_db(Path(":memory:"))
        poll_once(_IBKR, dedup_conn=dedup_db, meta_conn=_meta_db())

        from_env.send.assert_called_once()
        assert get_processed_ids(dedup_db, {"ibkr:TX1"}) == {"ibkr:TX1"}
        # Opening either file would have made its directory and the file.
        assert not self.config_dir.exists()
