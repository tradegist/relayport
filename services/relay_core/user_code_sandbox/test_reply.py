import json

import pytest

from relay_core.user_code_sandbox.limits import (
    MAX_ERROR_CHARACTERS,
    MAX_FUNCTION_NAME_CHARACTERS,
    MAX_STACK_FRAMES,
)
from relay_core.user_code_sandbox.reply import (
    CodeStackFrame,
    InvalidReplyError,
    RunKind,
    SandboxRefusedError,
    SheetRow,
    SheetRowError,
    UserCodeError,
    clean_error_text,
    parse_reply,
)

_ROW = {"cells": ["AAPL"]}
_ERROR = {"error": {"message": "no", "line": 1, "stack": []}}


def _parse(
    reply: object, *, kind: RunKind = "preview", trade_count: int = 1,
) -> list[SheetRow | SheetRowError]:
    return parse_reply(json.dumps(reply).encode(), kind=kind, trade_count=trade_count)


class TestAcceptedReplies:
    def test_cells_keep_their_type(self) -> None:
        cells = ["AAPL", -3, 10.5, True, None, "a\nb"]
        [row] = _parse({"results": [{"cells": cells}]})
        assert isinstance(row, SheetRow)
        assert row.cells == cells
        assert row.cells[3] is True

    def test_failed_trade_has_its_message_and_line(self) -> None:
        assert _parse({"results": [_ERROR]}) == [SheetRowError("no", 1)]

    def test_failed_trade_has_the_calls_that_led_to_it(self) -> None:
        stack = [{"functionName": "toPrice", "line": 1}, {"functionName": None, "line": 5}]
        assert _parse({"results": [{"error": {"message": "no", "line": 1, "stack": stack}}]}) == [
            SheetRowError("no", 1, (CodeStackFrame("toPrice", 1), CodeStackFrame(None, 5))),
        ]

    def test_no_trade_has_no_result(self) -> None:
        assert _parse({"results": []}, trade_count=0) == []

    def test_delivery_can_stop_at_an_error(self) -> None:
        results = _parse({"results": [_ROW, _ERROR]}, kind="delivery", trade_count=5)
        assert results == [SheetRow(["AAPL"]), SheetRowError("no", 1)]

    def test_delivery_can_fail_at_its_last_trade(self) -> None:
        results = _parse({"results": [_ROW, _ERROR]}, kind="delivery", trade_count=2)
        assert results == [SheetRow(["AAPL"]), SheetRowError("no", 1)]

    def test_preview_goes_on_after_a_failed_trade(self) -> None:
        results = _parse({"results": [_ERROR, _ROW, _ERROR]}, kind="preview", trade_count=3)
        assert results == [SheetRowError("no", 1), SheetRow(["AAPL"]), SheetRowError("no", 1)]


class TestRunErrors:
    @pytest.mark.parametrize("code", ["syntax_error", "timed_out", "crashed"])
    def test_failure_of_the_code(self, code: str) -> None:
        with pytest.raises(UserCodeError, match=r"^why$") as raised:
            _parse({"error": {"code": code, "message": "why", "line": 7}})
        assert raised.value.line == 7
        assert raised.value.failure == code

    @pytest.mark.parametrize("code", ["busy", "invalid_request", "not_started"])
    def test_refusal_of_the_container_has_its_code_and_not_its_text(self, code: str) -> None:
        with pytest.raises(SandboxRefusedError, match=f"^{code}$"):
            _parse({"error": {"code": code, "message": "why", "line": None}})


class TestRefusedReplies:
    @pytest.mark.parametrize("line", [
        b"", b"garbage", b"{", b"null", b"[]", b"1", b"\xff\xfe", b'{"results":',
        b'{"results":[{"cells":[NaN]}]}',
        b'{"results":[{"cells":[Infinity]}]}',
        b'{"results":[{"cells":[-Infinity]}]}',
        b'{"results":[{"cells":[1e999]}]}',
        b'{"results":[{"cells":[' + b"9" * 5000 + b"]}]}",
        # Half of a surrogate pair: Python could hold it, but not write it as UTF-8.
        b'{"results":[{"cells":["\\ud800"]}]}',
        b'{"error":{"code":"crashed","message":"\\udfff","line":null}}',
        b'{"results":[{"cells":["\xff"]}]}',
        b"[" * 500_000,
        b'{"results":' + b"[" * 100_000 + b"]" * 100_000 + b"}",
        b'{"a":' * 100_000,
    ], ids=lambda line: repr(line[:40]))
    def test_what_is_not_a_reply(self, line: bytes) -> None:
        with pytest.raises(InvalidReplyError):
            parse_reply(line, kind="preview", trade_count=1)

    @pytest.mark.parametrize("line", [
        # The supervisor lets through what starts like a run's own answer. The last of a
        # repeated key would make it a refusal of the container, which holds back nothing.
        b'{"results":[],"results":null,"error":{"code":"busy","message":"x","line":null}}',
        b'{"error":{"code":"syntax_error","code":"busy","message":"x","line":null}}',
        b'{"error":{"code":"syntax_error","message":"x","line":null},'
        b'"error":{"code":"not_started","message":"x","line":null}}',
        b'{"results":[{"cells":["a"],"cells":["b"]}]}',
    ], ids=lambda line: repr(line[:50]))
    def test_key_given_twice_is_refused(self, line: bytes) -> None:
        with pytest.raises(InvalidReplyError, match="gives a key twice"):
            parse_reply(line, kind="preview", trade_count=1)

    @pytest.mark.parametrize("cells", [
        [], ["x"] * 51, ["x" * 1001], ["x" * 1000] * 6, [["x"]], [{}], "x", None, {"0": "x"},
    ], ids=lambda cells: repr(cells)[:40])
    def test_what_is_not_a_row(self, cells: object) -> None:
        with pytest.raises(InvalidReplyError):
            _parse({"results": [{"cells": cells}]})

    @pytest.mark.parametrize("reply", [
        {},
        {"results": None},
        {"results": [_ROW], "error": {"code": "busy", "message": "", "line": None}},
        {"results": [_ROW], "more": 1},
        {"results": [{**_ROW, "more": 1}]},
        {"results": [{**_ROW, **_ERROR}]},
        {"results": [{}]},
        {"results": [{"error": {"message": 1, "line": 1, "stack": []}}]},
        {"results": [{"error": {"message": "no", "line": "1", "stack": []}}]},
        {"results": [{"error": {"message": "no", "line": 0, "stack": []}}]},
        {"results": [{"error": {"message": "no", "line": 10**30, "stack": []}}]},
        {"results": [{"error": {"message": "no", "stack": []}}]},
        {"results": [{"error": {"message": "no", "line": 1}}]},
        *(
            {"results": [{"error": {"message": "no", "line": 1, "stack": stack}}]}
            for stack in (
                None, "at x", [1], [{"functionName": "x"}], [{"line": 1}],
                [{"functionName": 1, "line": 1}], [{"functionName": "x", "line": 0}],
                [{"functionName": "x", "line": None}],
                [{"functionName": "x", "line": 1, "file": "/etc/passwd"}],
                [{"functionName": "x", "line": 1}] * (MAX_STACK_FRAMES + 1),
            )
        ),
        {"error": {"code": "crashed", "message": "", "line": None, "stack": []}},
        {"error": {"code": "other", "message": "", "line": None}},
        {"error": "text"},
    ], ids=lambda reply: json.dumps(reply)[:50])
    def test_what_has_another_shape(self, reply: object) -> None:
        with pytest.raises(InvalidReplyError):
            _parse(reply)

    @pytest.mark.parametrize(("kind", "results", "trade_count"), [
        ("preview", [], 1),
        ("preview", [_ROW, _ROW], 1),
        ("preview", [_ROW, _ERROR], 3),
        ("delivery", [], 1),
        ("delivery", [_ROW], 2),
        ("delivery", [_ERROR, _ROW], 3),
        ("delivery", [_ROW, _ERROR], 1),
    ])
    def test_wrong_number_of_results(
        self, kind: RunKind, results: list[object], trade_count: int,
    ) -> None:
        with pytest.raises(InvalidReplyError, match="result"):
            _parse({"results": results}, kind=kind, trade_count=trade_count)

    @pytest.mark.parametrize(("results", "trade_count"), [
        ([_ERROR, _ROW], 2),
        ([_ERROR, _ERROR], 2),
        ([_ROW, _ERROR, _ROW], 3),
        ([_ERROR, _ERROR], 3),
    ])
    def test_delivery_with_a_result_after_a_failed_trade(
        self, results: list[object], trade_count: int,
    ) -> None:
        with pytest.raises(InvalidReplyError, match="after a failed trade"):
            _parse({"results": results}, kind="delivery", trade_count=trade_count)

    def test_refusal_does_not_repeat_the_reply(self) -> None:
        with pytest.raises(InvalidReplyError) as raised:
            _parse({"results": [{"cells": [{"secret-key": "secret-value"}]}], "secret-field": 1})
        assert "secret" not in str(raised.value)
        assert raised.value.__cause__ is None
        assert raised.value.__suppress_context__


class TestCleanErrorText:
    def test_becomes_one_line_without_control_characters(self) -> None:
        text = "a\r\nb\t\tc\x1b[31md\x00\x07\u202ee\u200bf\u2028g"
        assert clean_error_text(text) == "a b c[31mdef g"

    def test_is_cut(self) -> None:
        assert len(clean_error_text("x" * 1_000_000)) == MAX_ERROR_CHARACTERS

    def test_is_applied_to_every_error_of_a_reply(self) -> None:
        hostile = "\x1b[2Jno" + "x" * 1000
        [result] = _parse({"results": [{"error": {
            "message": hostile, "line": None,
            "stack": [{"functionName": hostile, "line": 1}, {"functionName": "\u202e", "line": 2}],
        }}]})
        assert isinstance(result, SheetRowError)
        first, second = result.stack
        assert first.function_name == hostile.replace("\x1b", "")[:MAX_FUNCTION_NAME_CHARACTERS - 1]
        assert second.function_name is None
        with pytest.raises(UserCodeError) as raised:
            _parse({"error": {"code": "crashed", "message": hostile, "line": None}})
        for message in (result.message, str(raised.value)):
            assert message.startswith("[2Jno")
            assert len(message) < MAX_ERROR_CHARACTERS + 1
