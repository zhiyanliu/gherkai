"""发出事件之前对说明与设备描述的截断（ADR 0024「字段语义」节「单条事件的大小」条）。

规则由跨语言夹具 `engines/fixtures/event-truncation-cases.json` 锁住，Midscene 的 `lib/event-bounds.mts` 的测试读同一个文件、逐条相等；
本文件另核对按真实上限的边界、事件出口的两种通道与 `message` 截断时写进 worker 日志的完整文字。
"""
from __future__ import annotations

import io
import json
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from gherkai_worker_novaact import run_scope as rs
from gherkai_worker_novaact.lib.event_bounds import (
    DEVICE_FIELD_MAX_BYTES, MESSAGE_MAX_BYTES, bound_event, bound_text, utf8_bytes,
)
from gherkai_worker_novaact.lib import event_sink
from gherkai_worker_novaact.lib.event_sink import EventSink
from gherkai_worker_novaact.lib.redact import redact_secrets

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "cli" / "tests"))
from _exits import CallExit, call_exit, json_lines, outcome, typed  # noqa: E402

_FIXTURE = json.loads((Path(__file__).resolve().parents[2] / "fixtures" / "event-truncation-cases.json")
                      .read_text(encoding="utf-8"))


def _size(text: str) -> int:
    return len(text.encode("utf-8"))


# ---- 跨语言夹具 ----
def test_limits_match_cross_language_fixture():
    """两个上限是整数 8192 与 255（连类型一起比），跨语言夹具里写的是同样的两个数。下面的用例按这两个常量布置输入。"""
    assert (typed(MESSAGE_MAX_BYTES), typed(DEVICE_FIELD_MAX_BYTES)) == (8192, 255)
    assert typed(_FIXTURE["limits"]) == {"message_bytes": 8192, "device_field_bytes": 255}


def test_bound_text_matches_cross_language_fixture():
    assert _FIXTURE["texts"]
    for c in _FIXTURE["texts"]:
        got = bound_text(c["input"], c["max"])
        assert got == c["expected"], (c["input"], c["max"])
        assert _size(got) <= c["max"], c
        assert redact_secrets(got) == got, c   # 出口对整行再脱敏一次不会把它加长


def test_bound_event_matches_cross_language_fixture():
    assert _FIXTURE["events"]
    for c in _FIXTURE["events"]:
        before = json.dumps(c["input"], sort_keys=True)
        assert bound_event(c["input"], _no_log) == c["expected"], c["input"]
        assert json.dumps(c["input"], sort_keys=True) == before, "传入的事件不被改动"


def _no_log(msg: str) -> None:
    raise AssertionError(f"说明没有超出上限，不该写日志：{msg}")


# ---- 按真实上限的边界 ----
def _logs():
    lines: list[str] = []
    return lines, lines.append


def _cut_notice(where: str, size: int, full: str) -> str:
    """说明被截断时写进 worker 日志的那一行：where 是「scenario f:1 的 step 0 」或「scope s 」，size 是脱敏之后的完整说明的字节数。"""
    return f"worker: {where}的说明长 {size} 字节，超过 8192 字节的上限，上报的说明只保留开头部分；完整说明：{full}"


def test_message_exactly_at_limit_is_kept_and_not_logged():
    msg = "x" * MESSAGE_MAX_BYTES
    assert typed(outcome(bound_event, {"type": "step_done", "message": msg}, _no_log)) == {"type": "step_done", "message": "x" * 8192}


def test_message_one_byte_over_is_cut_and_full_text_logged():
    msg = "x" * (MESSAGE_MAX_BYTES + 1)
    lines, log = _logs()
    out = outcome(bound_event, {"type": "step_done", "scenarioId": "f:3", "stepIndex": 2, "message": msg}, log)
    assert typed((out, lines)) == ({"type": "step_done", "scenarioId": "f:3", "stepIndex": 2, "message": "x" * 8192},
                                   [_cut_notice("scenario f:3 的 step 2 ", 8193, "x" * 8193)])


@pytest.mark.parametrize(("tail", "kept"), [("汉", MESSAGE_MAX_BYTES - 2), ("😀", MESSAGE_MAX_BYTES - 3), ("é", MESSAGE_MAX_BYTES - 1)])
def test_multibyte_char_across_the_limit_is_dropped_whole(tail, kept):
    """多字节字符压在 8192 字节的边界上：整个字符舍去，不出半个字符，说明恰是它前面的 kept 个 x。"""
    msg = "x" * kept + tail + "尾"
    out = outcome(bound_event, {"type": "scope_done", "scopeId": "s", "message": msg}, lambda _m: None)
    assert typed(out) == {"type": "scope_done", "scopeId": "s", "message": "x" * kept}


def test_redacts_before_cutting_at_the_limit():
    """凭据跨过 8192 字节的边界：先截断会留下没有 @ 的「https://admin:hunt」，脱敏规则认不出，口令片段就出了 worker。"""
    secret = "https://admin:hunter2hunter2@h.example/login"
    msg = "x" * (MESSAGE_MAX_BYTES - 20) + secret
    lines, log = _logs()
    out = bound_event({"type": "step_done", "message": msg}, log)["message"]
    assert "admin" not in out and "hunter2" not in out, out[-40:]
    assert out == ("x" * (MESSAGE_MAX_BYTES - 20) + redact_secrets(secret))[:MESSAGE_MAX_BYTES]
    assert "hunter2" not in lines[0] and redact_secrets(secret) in lines[0], "日志里的完整文字同样已脱敏"


def test_redaction_shrinking_to_the_limit_means_no_cut_and_no_log():
    """原文超出上限、脱敏之后恰好等于上限：要不要截断与写日志按脱敏之后的长度判断，所以原样（已脱敏）发出、不写日志。"""
    secret = "https://admin:hunter2hunter2@h/"   # 脱敏之后短 17 字节
    msg = "x" * (MESSAGE_MAX_BYTES - _size(redact_secrets(secret))) + secret
    assert _size(msg) == 8209
    out = outcome(bound_event, {"type": "step_done", "scenarioId": "f:1", "stepIndex": 0, "message": msg}, _no_log)
    # 8178 个 x 接 14 字节的脱敏结果，恰是 8192 字节
    assert typed(out) == {"type": "step_done", "scenarioId": "f:1", "stepIndex": 0, "message": "x" * 8178 + "https://***@h/"}


def test_redaction_growing_over_the_limit_means_cut_and_log():
    """原文恰好等于上限、脱敏之后超出：截断，日志写一行，行尾是脱敏之后的全文。"""
    tail = "?X-Amz-Signature=a"   # 脱敏之后长 2 字节
    msg = "x" * (MESSAGE_MAX_BYTES - len(tail)) + tail
    assert _size(msg) == 8192
    lines, log = _logs()
    out = outcome(bound_event, {"type": "scope_done", "scopeId": "s", "message": msg}, log)
    # 说明退到 `=` 之前，出口补回 `***` 时不超限；日志恰一行，行尾是脱敏之后的全文
    assert typed((out, lines)) == ({"type": "scope_done", "scopeId": "s", "message": "x" * 8174 + "?X-Amz-Signature"},
                                   [_cut_notice("scope s ", 8194, "x" * 8174 + "?X-Amz-Signature=***")])


def test_cut_inside_masked_value_backs_off_so_the_exit_redaction_stays_within_limit():
    """截断点正好落在 `X-Amz-Signature=` 之后：整行再脱敏会补回 `***`、超出上限 3 字节；截断改为退到 `=` 之前，补回之后不再超限。"""
    head = "x" * (MESSAGE_MAX_BYTES - len("?X-Amz-Signature="))
    out = outcome(bound_text, head + "?X-Amz-Signature=sig&a=1", MESSAGE_MAX_BYTES)
    # 出口对它再脱敏一次结果不变（8175 个 x 接 16 个字符，8191 字节）
    assert (out, redact_secrets(out)) == ("x" * 8175 + "?X-Amz-Signature", "x" * 8175 + "?X-Amz-Signature")


def test_non_string_message_is_converted_first():
    class Long:
        def __str__(self) -> str:
            return "原因" * 2000   # 12000 字节

    lines, log = _logs()
    out = bound_event({"type": "step_done", "message": Long()}, log)["message"]
    assert isinstance(out, str) and out == "原因" * 1365   # 再多一个字就是 8193 字节
    assert _size(out) == 8190 and len(lines) == 1


def test_device_model_and_os_version_cut_to_255_bytes():
    ev = {"type": "session_opened", "scopeId": "s", "sessionId": "arn", "name": "n", "origin": "created",
          "device": {"platform": "android", "model": "机" * 100, "osVersion": "1" * 256, "unit": "u" * 300}}
    out = outcome(bound_event, ev, _no_log)
    exact = {**ev, "device": {**ev["device"], "model": "m" * DEVICE_FIELD_MAX_BYTES}}
    # 型号截到 85 个「机」（255 字节）、系统版本截到 255 个字符，只截这两项；传入的事件不被改动；恰好 255 字节的型号不截
    head = {"type": "session_opened", "scopeId": "s", "sessionId": "arn", "name": "n", "origin": "created"}
    assert typed((out, ev, outcome(bound_event, exact, _no_log))) == (
        {**head, "device": {"platform": "android", "model": "机" * 85, "osVersion": "1" * 255, "unit": "u" * 300}},
        {**head, "device": {"platform": "android", "model": "机" * 100, "osVersion": "1" * 256, "unit": "u" * 300}},
        {**head, "device": {"platform": "android", "model": "m" * 255, "osVersion": "1" * 255, "unit": "u" * 300}})


def test_lone_surrogate_counts_as_replacement_char():
    assert utf8_bytes("a\ud800") == "a\ufffd".encode("utf-8")


# ---- 事件出口：两种通道同一规则；两条标准流上什么也不写（三通道分离，ADR 0024），各条经 call_exit 发出、连同两条流一起比 ----
_SILENT = CallExit(None, "", "")


def _recorded(fake: MagicMock) -> list[tuple[str, tuple, dict]]:
    """替身记下的调用，每个写成 (名字, 位置参数, 关键字参数) 的元组：mock 的调用记录按普通相等比，交给 typed 之后参数里的整数与浮点数
    才分得开。"""
    return [(name, args, kwargs) for name, args, kwargs in fake.mock_calls]


def _long_step_done() -> dict:
    return {"type": "step_done", "scenarioId": "f:1", "stepIndex": 0, "status": "failed", "errorType": "assertion_failed",
            "votes": {"yes": 0, "total": 1}, "message": "断言未过：" + "长" * 4000}


# _long_step_done 的说明（15 字节的「断言未过：」接 4000 个「长」，12015 字节）截到上限之内：2725 个「长」，共 8190 字节
_LONG_FAILURE_KEPT = "断言未过：" + "长" * 2725
_LONG_FAILURE_NOTICE = _cut_notice("scenario f:1 的 step 0 ", 12015, "断言未过：" + "长" * 4000)


def test_fd_sink_bounds_message_and_logs_full_text():
    out = io.StringIO()
    lines, log = _logs()
    ev = _long_step_done()
    got = call_exit(EventSink(out=out, log=log).emit, ev)
    # 写出恰一行：说明截到上限之内，其余字段照原样；传入的事件不被改动；日志恰一行，行尾是完整说明
    assert typed((got, json_lines(out.getvalue()), ev, lines)) == (
        _SILENT, [{**_long_step_done(), "message": _LONG_FAILURE_KEPT}], _long_step_done(), [_LONG_FAILURE_NOTICE])


def test_ddb_sink_bounds_message_and_logs_full_text(monkeypatch):
    monkeypatch.setattr(event_sink, "time", types.SimpleNamespace(time=lambda: 1_767_225_600.25))  # 条目的 expires_at 是写入时刻加 7 天
    lines, log = _logs()
    sink = EventSink(log=log, table_name="ev", run_id="r", scope_id="s")
    sink._client = MagicMock()
    emitted = [call_exit(sink.emit, _long_step_done()),
               call_exit(sink.emit, {"type": "scope_done", "scopeId": "s", "status": "error", "errorType": "engine_error",
                                     "message": "y" * 9000})]
    # 两个条目的 body 里的说明都截到上限之内（第二条恰是 8192 个 y），日志各一行
    assert typed((emitted, _recorded(sink._client), lines)) == (
        [_SILENT, _SILENT],
        [("put_item", (), {"Item": {"pk": "r#s", "seq": 1, "expires_at": 1_767_830_400,
                                    "body": '{"type": "step_done", "scenarioId": "f:1", "stepIndex": 0, "status": "failed", '
                                            '"errorType": "assertion_failed", "votes": {"yes": 0, "total": 1}, '
                                            f'"message": "{_LONG_FAILURE_KEPT}"}}'}}),
         ("put_item", (), {"Item": {"pk": "r#s", "seq": 2, "expires_at": 1_767_830_400,
                                    "body": '{"type": "scope_done", "scopeId": "s", "status": "error", "errorType": "engine_error", '
                                            f'"message": "{"y" * 8192}"}}'}})],
        [_LONG_FAILURE_NOTICE, _cut_notice("scope s ", 9000, "y" * 9000)])


def test_sink_exit_redaction_does_not_push_message_over_the_limit():
    """出口对整行的脱敏在截断之后执行：截在 `=` 之后时它会补回 `***`，所以截断退到 `=` 之前，sink 写出的说明仍在上限之内。"""
    out = io.StringIO()
    head = "x" * (MESSAGE_MAX_BYTES - len("?X-Amz-Signature="))
    got = call_exit(EventSink(out=out, log=lambda _m: None).emit, {"type": "step_done", "message": head + "?X-Amz-Signature=sig"})
    assert (got, out.getvalue()) == (_SILENT, '{"type": "step_done", "message": "' + "x" * 8175 + '?X-Amz-Signature"}\n')


def test_deterministic_step_done_is_bounded_by_the_sink():
    """不经 evidence 的 step_done（确定性 step 带多行参数）直接 sink.emit：sink 这一处兜住，不漏。结果是 error；写出的 step_done 的说明
    截到上限之内（66 字节的说明开头与 21 个字符的地址开头之后留 8105 个 a），日志恰一行，行尾是完整说明。"""
    out = io.StringIO()
    lines, log = _logs()
    step = {"index": 0, "keyword": "Given", "text": '"https://example.com/' + "a" * 9000 + '"',
            "argument": {"type": "docString", "content": "x"}}
    said = "确定性 step 不接受多行参数（DataTable / DocString）："
    got = call_exit(rs._run_step, object(), "f:1", step, 1, EventSink(out=out, log=log))
    assert typed((got, json_lines(out.getvalue()), lines)) == (
        CallExit("error", "", ""),
        [{"type": "step_started", "scenarioId": "f:1", "stepIndex": 0},
         {"type": "step_done", "scenarioId": "f:1", "stepIndex": 0, "status": "error", "errorType": "engine_error",
          "message": said + '"https://example.com/' + "a" * 8105}],
        [_cut_notice("scenario f:1 的 step 0 ", 9088, said + '"https://example.com/' + "a" * 9000 + '"')])
