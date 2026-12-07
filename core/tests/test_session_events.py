"""会话事件与 scope 级 error 的协议红线（ADR 0051 决策 4、7；0024「会话事件」与「scope_done 的可选字段」；0034 机制二「退出信息」）。

本文件守 wire（JSON 行 → dataclass）、类别集差集、落盘往返三件事；归约与终结判定在 test_project / test_terminal 一侧。
"""
from __future__ import annotations

import json
import sys
from dataclasses import replace
from pathlib import Path
from typing import get_args

import pytest

from gherkai_core.errors import EventProtocolViolation, WorkerExitError, WorkerNetworkError
from gherkai_core.model import (
    ErrorType,
    Job,
    JobResult,
    RunMeta,
    Scenario,
    ScopeDone,
    SessionClosed,
    SessionOpened,
    SessionRecord,
    Status,
    Step,
    Target,
)
from gherkai_core.project import assemble_run_result
from gherkai_core.run_status import state_without_record
from gherkai_core.serialize import job_result_from_dict, job_result_to_dict, to_dict
from gherkai_core.wire import WORKER_PROTOCOL_VERSION, event_from_line, raise_for_worker_exit

# 整份出口的共用辅助在 cli/tests（与 _doc_rules.py 同样经 sys.path 复用）
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli" / "tests"))
from _exits import Raised, outcome, typed  # noqa: E402


# ---- wire：按 ADR 0024 的 camelCase 示例形状解析 ----

def _ev(d: dict):
    """把一条事件写成一行 JSON 文本，经唯一的解析入口 event_from_line 解析。"""
    return event_from_line(json.dumps(d))


def _rejected(d: dict):
    """一条应被拒绝的事件经 `_ev` 解析的结果：用例与 `Raised(EventProtocolViolation, 违约的那一句)` 相比。"""
    return outcome(_ev, d)


def test_session_opened_parses_all_origins_and_opaque_device():
    line = ('{"type":"session_opened","scopeId":"login","sessionId":"arn:aws:devicefarm:…","name":"gherkai:r1:ab12:1:login",'
            '"origin":"created","device":{"platform":"android","model":"Redmi Note 13","osVersion":"15","unit":"u1"}}')
    ev = event_from_line(line)
    assert isinstance(ev, SessionOpened)
    assert (ev.scope_id, ev.session_id, ev.name, ev.origin) == ("login", "arn:aws:devicefarm:…", "gherkai:r1:ab12:1:login", "created")
    assert ev.device == {"platform": "android", "model": "Redmi Note 13", "osVersion": "15", "unit": "u1"}  # 不透明原样搬运
    found = _ev({"type": "session_opened", "scopeId": "login", "sessionId": "arn:orphan", "name": "n", "origin": "discovered"})
    assert isinstance(found, SessionOpened) and found.session_id == "arn:orphan" and found.device is None  # 孤儿会话：device 可缺
    # 找回的孤儿会话是确实存在的会话，必带 sessionId（ADR 0024「事件的读法」条第 12 项）：不带时它失去配对键
    assert _rejected({"type": "session_opened", "scopeId": "login", "name": "n", "origin": "discovered"}) == Raised(
        EventProtocolViolation, 'session_opened 的 origin 为 "discovered" 时缺少 sessionId')
    tried = _ev({"type": "session_opened", "scopeId": "login", "sessionId": None, "name": "n", "origin": "attempted"})
    assert isinstance(tried, SessionOpened) and tried.session_id is None and tried.origin == "attempted"  # 结果未知的尝试只带名


def test_session_closed_keeps_null_observed_distinct_from_zero_and_carries_provider_minutes():
    base = {"type": "session_closed", "scopeId": "login", "sessionId": "arn:x", "name": "n", "release": "confirmed"}
    confirmed = _ev({**base, "observedS": 612.4, "providerMinutes": {"total": 11, "metered": 11, "unmetered": 0}})
    assert isinstance(confirmed, SessionClosed)
    assert confirmed.observed_s == 612.4 and confirmed.provider_minutes == {"total": 11, "metered": 11, "unmetered": 0}
    assert _ev({**base, "observedS": None}).observed_s is None  # null 保持 None、不改成 0（ADR 0051 决策 7）
    assert _ev({**base, "observedS": 0.0}).observed_s == 0.0
    assert _ev({**base}).observed_s is None and _ev({**base}).provider_minutes is None  # 两键可缺
    unconfirmed = _ev({**base, "sessionId": None, "release": "unconfirmed"})
    assert unconfirmed.session_id is None and unconfirmed.release == "unconfirmed"  # attempted 的尝试：只有名、未确认


@pytest.mark.parametrize(("bad", "sentence"), [
    ({"type": "session_opened", "scopeId": "s", "name": "n", "origin": "pending"},
     'session_opened 的 origin 须为 "created"、"discovered" 或 "attempted"，收到 "pending"'),
    ({"type": "session_opened", "scopeId": "s", "origin": "created"}, "session_opened 缺少 name"),
    ({"type": "session_opened", "scopeId": "s", "name": "", "origin": "created"}, 'session_opened 的 name 须为非空字符串，收到 ""'),
    ({"type": "session_closed", "scopeId": "s", "name": "n", "release": "stopped"},
     'session_closed 的 release 须为 "confirmed" 或 "unconfirmed"，收到 "stopped"'),
    ({"type": "session_closed", "scopeId": "s", "release": "confirmed"}, "session_closed 缺少 name"),
], ids=["origin", "no-name", "empty-name", "release", "closed-no-name"])
def test_session_events_reject_unknown_enums_and_missing_pairing_key(bad, sentence):
    """core 会按 origin / release 分支、按 name 回退配对，故不认的取值与缺键按协议核对拒绝（与未知事件类型同一口径）。"""
    assert _rejected(bad) == Raised(EventProtocolViolation, sentence)


def test_scope_done_optional_fields_come_and_go_together():
    plain = _ev({"type": "scope_done", "scopeId": "s", "sessionId": "x"})
    assert isinstance(plain, ScopeDone) and (plain.status, plain.error_type, plain.message) == (None, None, None)  # 正常路径形态不变
    # 「缺省」是键不在或值为 null：三项都写 null 与都不写是同一个普通的 scope_done
    assert _ev({"type": "scope_done", "scopeId": "s", "sessionId": "x", "status": None, "errorType": None, "message": None}) == plain
    failed = _ev({"type": "scope_done", "scopeId": "s", "status": "error", "errorType": "acquire_timeout",
                  "message": "在等待时间内没有拿到可用设备 https://u:p@h.example/x"})
    assert failed.status == Status.ERROR and failed.error_type == "acquire_timeout"
    assert failed.message == "在等待时间内没有拿到可用设备 https://***@h.example/x"  # 与 step_done 同样脱敏（ADR 0035 决策 5）
    together = "scope_done 的 status、errorType、message 须同时给出或同时缺省，只给出了 "
    for partial, given in (({"status": "error"}, "status"), ({"errorType": "precheck_failed"}, "errorType"),
                           ({"message": "m"}, "message"), ({"status": "error", "errorType": "precheck_failed"}, "status、errorType"),
                           ({"status": "error", "message": "m"}, "status、message"),
                           ({"errorType": "precheck_failed", "message": "m"}, "errorType、message"),
                           # message 为 null 即缺省：status 与 errorType 给出、message 为 null 是只给出了两项
                           ({"status": "error", "errorType": "precheck_failed", "message": None}, "status、errorType"),
                           # errorType 为 null 同理，按只给出了 status 与 message 拒绝
                           ({"status": "error", "errorType": None, "message": "m"}, "status、message")):
        assert _rejected({"type": "scope_done", "scopeId": "s", **partial}) == Raised(EventProtocolViolation, together + given)
    assert _rejected({"type": "scope_done", "scopeId": "s", "status": "passed", "errorType": "x", "message": "m"}) == Raised(
        EventProtocolViolation, 'scope_done 的 status 须为 "error"，收到 "passed"')
    for bad, echoed in (("", ' ""'), (7, " 7")):  # 给出了的 errorType 须为非空字符串：scope 级 error 没有归因，使用方无从处置
        assert _rejected({"type": "scope_done", "scopeId": "s", "status": "error", "errorType": bad, "message": "m"}) == Raised(
            EventProtocolViolation, f"scope_done 的 errorType 须为非空字符串，收到{echoed}")
    assert _rejected({"type": "scope_done", "scopeId": "s", "status": "error", "errorType": "x", "message": 5}) == Raised(
        EventProtocolViolation, "scope_done 的 message 须为字符串，收到 5")


def test_session_closed_observed_s_must_be_a_finite_nonnegative_number_or_absent():
    base = {"type": "session_closed", "scopeId": "s", "name": "n", "release": "confirmed"}
    for observed in (None, 12, 0.5, 0):  # 读回的数原样：整数仍是整数
        assert typed(_ev({**base, "observedS": observed})) == typed(SessionClosed(
            scope_id="s", name="n", release="confirmed", session_id=None, observed_s=observed, provider_minutes=None,
            type="session_closed")), observed
    rule = "session_closed 的 observedS 须为不超过 2 的 53 次方的非负有限数，收到"
    for bad, echoed in (("12", ' "12"'), (True, " true"), ([1], "数组"), ({"s": 1}, "对象"), (-1, " -1"), (1e308, " 1e+308")):
        assert _rejected({**base, "observedS": bad}) == Raised(EventProtocolViolation, rule + echoed)
    # 解码溢出的 1e400 是非有限数、不回显取值；NaN 不属 JSON，按「不是 JSON」那一句拒绝
    closed = '{"type": "session_closed", "scopeId": "s", "name": "n", "release": "confirmed", "observedS": %s}'
    assert outcome(event_from_line, closed % "1e400") == Raised(EventProtocolViolation, rule + "非有限数")
    assert outcome(event_from_line, closed % "NaN") == Raised(EventProtocolViolation, "事件行不是 JSON")


def test_error_type_category_set_is_exactly_the_eleven_of_adr_0024():
    """差集护栏：类别集是原六项加设备目标五项（ADR 0024「errorType」条、0051 决策 4 类别表），用显式集合做相等断言。"""
    assert set(get_args(ErrorType)) == {
        "assertion_failed", "timeout", "guardrail", "engine_error", "navigation_error", "network_error",
        "precheck_failed", "acquire_timeout", "session_lost", "capability_unavailable", "release_failed",
    }


def test_worker_exit_error_carries_exit_code_and_network_is_a_subclass():
    got = outcome(raise_for_worker_exit, 137, code_label="exitCode")
    assert (got, got.error.exit_code) == (Raised(WorkerExitError, "worker 异常退出 exitCode=137"), 137)
    neg = outcome(raise_for_worker_exit, -9, code_label="returncode")
    assert (neg, neg.error.exit_code) == (Raised(WorkerExitError, "worker 异常退出 returncode=-9"), -9)
    assert issubclass(WorkerNetworkError, WorkerExitError)
    assert WorkerNetworkError("x").exit_code == 80


# ---- serialize：设备 job 带 sessions[] 与两个计量键、没有会话记录的桌面 job 省键、带会话记录的桌面 job 只有 sessions[]、往返一致、缺键读出空列表与 None ----

def _job(scope_id: str = "s") -> Job:
    return Job(scope_id=scope_id, scope_name=scope_id, engine="midscene",
               scenarios=(Scenario(id=f"{scope_id}:1", name="n", steps=(Step(0, "Given", "x"),)),), timeout_s=300.0)


def test_device_job_round_trips_sessions_and_metering_and_desktop_job_omits_them():
    sessions = [
        SessionRecord(session_id="arn:a", name="n-a", origin="created", release="confirmed", observed_s=10.0,
                      provider_minutes={"total": 1, "metered": 1, "unmetered": 0}),
        SessionRecord(session_id="arn:b", name="n-b", origin="discovered", release="unconfirmed", observed_s=None),
        SessionRecord(session_id=None, name="n-c", origin="attempted", release="unconfirmed"),
        SessionRecord(session_id="arn:d", name="n-d", origin="created", release=None),  # 没收到 session_closed
    ]
    device = JobResult(job=_job("dev"), status=Status.ERROR, sessions=sessions, device_observed_s=10.0, device_observed_missing=2)
    d = job_result_to_dict(device)
    assert [s["release"] for s in d["sessions"]] == ["confirmed", "unconfirmed", "unconfirmed", "unconfirmed"]  # None 写端归 unconfirmed
    assert d["sessions"][2]["session_id"] is None and d["device_observed_s"] == 10.0 and d["device_observed_missing"] == 2
    back = job_result_from_dict(d)
    assert back.device_observed_s == 10.0 and back.device_observed_missing == 2
    assert [(s.session_id, s.name, s.origin, s.release, s.observed_s, s.provider_minutes) for s in back.sessions] == [
        ("arn:a", "n-a", "created", "confirmed", 10.0, {"total": 1, "metered": 1, "unmetered": 0}),
        ("arn:b", "n-b", "discovered", "unconfirmed", None, None),
        (None, "n-c", "attempted", "unconfirmed", None, None),
        ("arn:d", "n-d", "created", "unconfirmed", None, None),  # 读回即 unconfirmed（写端已规范化）
    ]
    desktop = job_result_to_dict(JobResult(job=_job("desk"), status=Status.PASSED))
    assert not {"sessions", "device_observed_s", "device_observed_missing"} & set(desktop)  # 没有会话记录的桌面 job 三键都不出现
    desk_back = job_result_from_dict(desktop)  # 没有会话记录的桌面 job 缺这三个键：读出空列表与 None，不报错
    assert desk_back.sessions == [] and desk_back.device_observed_s is None and desk_back.device_observed_missing is None


def test_desktop_job_with_sessions_writes_sessions_without_metering_keys():
    """桌面 worker 也发会话事件（ADR 0051 决策 4）：桌面 job 带会话记录时写出 sessions[]，两个计量键仍省略——它们只按目标是否含设备
    出现（决策 7），AgentCore 浏览器会话不是设备分钟；写成两个 null 也不行，读者会把「有键」当成设备 job。"""
    desk = JobResult(job=_job("desk"), status=Status.ERROR, sessions=[
        SessionRecord(session_id="bs-1", name="bs-1", origin="created", release="confirmed"),
        SessionRecord(session_id=None, name="gherkai:r:ab:2:desk", origin="attempted", release="unconfirmed"),
    ])  # 两个计量键保持 None：apply_device_metering 只给设备 job 填
    d = job_result_to_dict(desk)
    assert [s["name"] for s in d["sessions"]] == ["bs-1", "gherkai:r:ab:2:desk"]
    assert not {"device_observed_s", "device_observed_missing"} & set(d)
    back = job_result_from_dict(json.loads(json.dumps(d)))
    assert [s.origin for s in back.sessions] == ["created", "attempted"]
    assert back.device_observed_s is None and back.device_observed_missing is None


def test_device_job_without_sessions_still_writes_both_metering_keys_and_empty_sessions():
    """设备 job 没有会话记录时两键也成对给出（合计 0、缺计量 0，ADR 0051 决策 7），sessions[] 随之写成空数组：出现与否只看目标。"""
    d = job_result_to_dict(JobResult(job=_job("dev"), status=Status.ERROR, device_observed_s=0.0, device_observed_missing=0))
    assert d["sessions"] == [] and d["device_observed_s"] == 0.0 and d["device_observed_missing"] == 0
    back = job_result_from_dict(d)
    assert back.sessions == [] and (back.device_observed_s, back.device_observed_missing) == (0.0, 0)


def _assembled(meta: RunMeta, details: list[JobResult]):
    """前台没有记录时的组装路径：运行态按两个写入口的作用在内存里算出，再经唯一的组装处得到 RunResult。"""
    state = state_without_record(meta, details, None, ended_at="2026-01-01T00:10:00+00:00")
    return assemble_run_result(meta, state, details, duration_ms=None)


def test_run_result_run_level_metering_keys_follow_the_same_omit_rule():
    """run 级的两个设备计量键按运行定义里有没有设备 job 出现（ADR 0051 决策 7）。RunResult 只有写端，断言 to_dict 与它的 JSON。"""
    desk = _job("a")
    desktop_meta = RunMeta(run_id="r", created_at="t", jobs=(desk,), deadline_at="2026-01-01T01:00:00+00:00",
                           worker_protocol_version=WORKER_PROTOCOL_VERSION)
    desktop_run = _assembled(desktop_meta, [JobResult(job=desk, status=Status.PASSED)])
    assert not {"device_observed_s", "device_observed_missing"} & set(to_dict(desktop_run))
    dev = replace(_job("b"), target=Target(device="android", ui_kind="web"))
    device_meta = RunMeta(run_id="r", created_at="t", jobs=(desk, dev), deadline_at="2026-01-01T01:00:00+00:00",
                          worker_protocol_version=WORKER_PROTOCOL_VERSION)
    device_run = _assembled(device_meta, [
        JobResult(job=desk, status=Status.PASSED),
        JobResult(job=dev, status=Status.ERROR, sessions=[
            SessionRecord(session_id="arn:x", name="n", origin="created", release="confirmed", observed_s=25.5)],
            device_observed_s=25.5, device_observed_missing=1)])
    d = json.loads(json.dumps(to_dict(device_run)))
    assert d["device_observed_s"] == 25.5 and d["device_observed_missing"] == 1
    assert [j["scope_id"] for j in d["jobs"]] == ["a", "b"] and d["jobs"][1]["sessions"][0]["name"] == "n"
