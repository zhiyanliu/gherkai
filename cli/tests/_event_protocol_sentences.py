"""说明文字整句护栏（`test_user_facing_messages.py` 里事件协议违约那一组）的样本：事件协议违约、事件流截断与它们的后续处置给出的、
能到用户终端、报告与日志的整句。每一句都由生产代码在执行时拼出，这里只摆出触发它的情形，不抄写句子。

放在名字唯一的模块里（与 `_event_mutations.py` 同理）：`cli/tests` 没有 `__init__.py`，`conftest.py` 以顶层模块名载入。每组样本由一个
函数给出；需要本机目录或生命期锁的几组收下测试的 `tmp_path` 与 `lock_holder` 夹具，其余几组只依赖生产代码，结果缓存在进程里。

两类文字按设计原样带在说明里、不是 code 写下的文案，样本里换成标记，护栏只核固定的部分：原错误的文字（写不进事件库时 SQLite 给的、
explain 读取失败时 SQLite 或 AWS SDK 给的、推进 Lambda 记下的异常文字）换成 `CAUSE_MARK`，回显的报告目录换成 `PATH_MARK`。替换之前
先核那段文字确实在句子里，句子改成不再带它时这一步失败，提示同步改这里。
"""
from __future__ import annotations

import contextlib
import dataclasses
import functools
import io
import json
import os
import sqlite3
import types
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import get_args

import pytest

from _event_mutations import (A, ARN, B, BASES, CLOUD_REGION, CLOUD_REPORT_PREFIX, JOB_A, JOB_B, T0, TARGETS, Cloud,
                              _cloud_cli_hooks, field_paths, generate_cases, parse_changed, run_meta, whole_line_cases)
from _exits import Raised, cli_exit, json_doc, outcome
from gherkai_core import project, run_deadline, wire
from gherkai_core.errors import EventLineUnparseable
from gherkai_core.model import JobResult, JobState, ReportRef, RunMeta, RunState, ScopeDone, SessionRecord, Status
from gherkai_core.persist import initial_run_state
from gherkai_core.run_status import RUN_ENDINGS
from gherkai_core.serialize import instant_to_iso
from gherkai_core.wire import WORKER_PROTOCOL_VERSION
from gherkai_runtime import compose

# 样本里代替原样带入的文字的两个标记
CAUSE_MARK = "<原错误>"
PATH_MARK = "<报告目录>"


@dataclass(frozen=True)
class Sample:
    """一句样本：label 说明它取自哪里、是哪一种情形（失败时报出），text 是整句（原样带入的文字已换成标记）。"""

    label: str
    text: str


def _masked(label: str, text: str, original: str, mark: str = CAUSE_MARK) -> Sample:
    """把句子里原样带入的一段文字换成标记：先核它确实在句子里。"""
    assert original and original in text, f"{label}：句子里没有 {original!r}：{text}"
    return Sample(label, text.replace(original, mark))


def _raised(call, *args, kind: type[Exception], **kwargs) -> Raised:
    """调用一次，核它抛出的恰是 kind 这个类（不是子类），返回取回的 `Raised`；整句由护栏核对，这里不抄写。"""
    got = outcome(call, *args, **kwargs)
    assert isinstance(got, Raised) and got.type is kind, got
    return got


# ============================================================================
# 事件行不合协议：字段变异生成器里全部被拒用例的违约句，与四句固定句
# ============================================================================


@functools.cache
def violation_sentences() -> tuple[Sample, ...]:
    """字段变异护栏的生成器（`_event_mutations`）里全部被拒用例得到的违约句：每个落点上每条路径的全部取值与结构性改法
    （`generate_cases`，与 `test_event_field_mutations.py` 的参数化同一组落点与路径），加整行用例（`whole_line_cases`）。样本取使用者
    看到的形态：读端把违约句包成「worker 异常：」加违约句（`EventLineUnparseable`，job 的说明与截断记录都是这一句）。同一句只留一份，
    label 取第一个得到它的用例。整套生成只解析、不走流水线，用时不到一秒，所以不取样。"""
    cases = [case for base, target in TARGETS
             for path in field_paths(BASES[base].events[BASES[base].targets[target][0]][BASES[base].targets[target][1]]["type"])
             for case in generate_cases(base, target, path)]
    cases += whole_line_cases()
    seen: dict[str, Sample] = {}
    for case in cases:
        rejection = parse_changed(case).rejection
        if rejection is not None:
            text = str(EventLineUnparseable(case.changed[0][0], rejection))
            seen.setdefault(text, Sample(f"字段变异 {case.label}", text))
    return tuple(seen.values())


# 触发四句固定句的事件行（含行尾的换行符），按 label 给出
_FIXED_TRIGGERS: Mapping[str, bytes] = {
    "不是 UTF-8 文本": b"\xff\n",
    "不是 JSON": b"not json\n",
    "嵌套过深": ("[" * (wire.MAX_EVENT_NESTING + 1) + "]" * (wire.MAX_EVENT_NESTING + 1) + "\n").encode(),
    "数字字面量过长": ('{"type": "scope_started", "scopeId": "A", "zz": ' + "1" * (wire.MAX_NUMBER_LITERAL_CHARS + 1) + "}\n").encode(),
}


@functools.cache
def fixed_sentences() -> tuple[Sample, ...]:
    """不回显取值的四句固定句：不是 UTF-8 文本、不是 JSON、嵌套过深、数字字面量过长。各经子进程读端的逐行处理（`line_to_event`）触发，
    取读端给出的整句与其中的违约句。"""
    from gherkai_core.adapters.subprocess_engine import line_to_event

    out: list[Sample] = []
    for label, raw in _FIXED_TRIGGERS.items():
        got = _raised(line_to_event, raw, None, scope_id=A, kind=EventLineUnparseable)
        out += [Sample(f"固定句 {label}（读端给出的整句）", got.message),
                Sample(f"固定句 {label}（违约句）", str(got.error.cause))]
    return tuple(out)


# ============================================================================
# 云端 events 表里的条目形态不合
# ============================================================================

# 每种类型标记的一个取值：对 seq 与 expires_at 是类型不合或（N 的）取值不合，对 body 是类型不合或（S 的）事件行不是 JSON，对
# item_type 一律是「不得带」。键须与读端认识的类型标记相同（`ddb._TYPE_TAGS`，见 entry_shape_sentences 开头的核对）
_TAG_CONTENTS: Mapping[str, object] = {
    "S": "x", "N": "0", "B": b"x", "SS": ["x"], "NS": ["1"], "BS": [b"x"], "M": {}, "L": [], "NULL": True, "BOOL": True}
# 读端不认识的形态：类型标记不在十种之内
_UNRECOGNIZED = {"X": "1"}


@functools.cache
def entry_shape_sentences() -> tuple[Sample, ...]:
    """events 表里一条 worker 条目的四个属性（seq、body、expires_at、item_type）各取每种类型标记、读端不认识的形态与缺席，经云端
    读端的逐条解码（`ddb._decode_worker_item`）与共用的截断（`truncate_scope`）得到截断的那一句。item_type 缺席是合规的条目，
    不出句子；body 取 S 时条目形态合规，句子是事件行的违约句。"""
    from gherkai_core.adapters.event_log import ddb
    from gherkai_core.adapters.event_log._truncate import truncate_scope
    from gherkai_core.adapters.fargate_engine import BODY_ATTR, EXPIRES_AT_ATTR, ITEM_TYPE_ATTR, PK_ATTR, SK_ATTR

    assert ddb._TYPE_TAGS == frozenset(_TAG_CONTENTS), "读端认识的类型标记变了：按新的标记集合补上 _TAG_CONTENTS"
    good = {PK_ATTR: {"S": f"r#{A}"}, SK_ATTR: {"N": "1"}, BODY_ATTR: {"S": '{"type": "scope_started", "scopeId": "A"}'},
            EXPIRES_AT_ATTR: {"N": "1000"}}
    shapes: list[tuple[str, object]] = [(tag, {tag: content}) for tag, content in sorted(_TAG_CONTENTS.items())]
    shapes += [("无法识别的类型", _UNRECOGNIZED), ("缺席", None)]
    out: list[Sample] = []
    for attr in (SK_ATTR, BODY_ATTR, EXPIRES_AT_ATTR, ITEM_TYPE_ATTR):
        for shape, value in shapes:
            item = dict(good)
            if value is None:
                item.pop(attr, None)
            else:
                item[attr] = value
            [record] = truncate_scope(A, [item], decode=lambda it: ddb._decode_worker_item(A, it), position=ddb._position)
            if attr == ITEM_TYPE_ATTR and value is None:
                assert record.kind == "event", "item_type 缺席的条目应当读得出"
                continue
            assert record.kind == "truncated", f"{attr} 取 {shape} 时应当截断"
            out.append(Sample(f"条目形态 {attr} 取 {shape}", record.reason))
    return tuple(out)


# ============================================================================
# 事件写不进本机事件库
# ============================================================================

# SQLite 在磁盘写满与读写出错时给的原错误文字
_DISK_FULL = "database or disk is full"
_IO_ERROR = "disk I/O error"


@functools.cache
def write_failure_sentences() -> tuple[Sample, ...]:
    """一条事件写不进事件库：子进程读端的逐行处理在旁路落库抛错时给出的那一句（`EventRecordWriteFailed`），原错误是 SQLite 的。"""
    from gherkai_core.adapters.subprocess_engine import line_to_event
    from gherkai_core.errors import EventRecordWriteFailed

    out: list[Sample] = []
    for cause in (_DISK_FULL, _IO_ERROR):
        def sink(_line: str, cause=cause) -> None:
            raise sqlite3.OperationalError(cause)

        got = _raised(line_to_event, b'{"type": "scope_started", "scopeId": "A"}\n', sink, scope_id=A, kind=EventRecordWriteFailed)
        out.append(_masked(f"写不进事件库（{cause}）", got.message, cause))
    return tuple(out)


# ============================================================================
# 终结函数拼出的整条说明
# ============================================================================


def _unconfirmed(job) -> list[SessionRecord]:
    """一个未确认停止的会话与一次结果未知的创建尝试：释放提示据此给出，按 job 的目标选句。"""
    return [SessionRecord(session_id=ARN, name=f"gherkai-{job.scope_id}-1", origin="created"),
            SessionRecord(session_id=None, name=f"gherkai-{job.scope_id}-0", origin="attempted")]


@functools.cache
def termination_messages() -> tuple[Sample, ...]:
    """终结函数（`project.finalize_job`）给被截断的 job 拼出的整条说明：判定出自截断（另有 worker 先报了 scope 级 error 的一种）、
    超时在先（预算与期限两种）、中止在先（每一种中止来源），各配两类截断原因（不合协议、写不进事件库），各带与不带释放提示（带的分设备
    与桌面两种目标）。截断的事实与核对提示由它经 `append_truncation_note` 接上，释放提示经 `append_release_hint`。"""
    worker_error = ScopeDone(scope_id=A, status=Status.ERROR, error_type="acquire_timeout", message="在 600 秒内没有拿到可用设备")
    situations: list[tuple[str, dict]] = [
        ("判定出自截断", {"stop_reason": "fault", "scope_done": None}),
        ("判定出自截断，worker 先报了 scope 级 error", {"stop_reason": "fault", "scope_done": worker_error}),
    ]
    situations += [(f"超时在先（{cause}）", {"stop_reason": "timeout", "scope_done": None, "timeout_cause": cause})
                   for cause in get_args(run_deadline.TimeoutCause)]
    situations += [(f"中止在先（{cause}）", {"stop_reason": "abort", "scope_done": None, "abort_cause": cause})
                   for cause in get_args(project.AbortCause)]
    [not_json] = [s for s in fixed_sentences() if s.label == "固定句 不是 JSON（读端给出的整句）"]
    reasons = [("不合协议", not_json.text), ("写不进事件库", write_failure_sentences()[0].text)]
    out: list[Sample] = []
    for situation, inputs in situations:
        for reason_kind, truncation in reasons:
            for job, hint in ((JOB_A, "不带释放提示"), (JOB_A, "带设备的释放提示"), (JOB_B, "带桌面的释放提示")):
                sessions = [] if hint == "不带释放提示" else _unconfirmed(job)
                termination = project.finalize_job(
                    job=job, exited=True, exit_code=None, exit_reason=None, saw_scope_started=True, saw_session_opened=bool(sessions),
                    scenario_status={}, sessions=sessions, truncation=truncation, **{"timeout_cause": "budget", **inputs})
                out.append(Sample(f"终结函数 {situation}，截断原因{reason_kind}，{hint}", termination.message))
    return tuple(out)


# ============================================================================
# explain 从事件流补取时与截断、读取失败有关的说明与原因句
# ============================================================================

_EXPLAIN_RUN = "guard-explain"
_DEFECT = "读端出错"  # 注入的「意外出错」的原错误文字
_OPENED = json.dumps({"type": "session_opened", "scopeId": A, "sessionId": ARN, "name": "gherkai-A-1", "origin": "created"})
_STARTED = json.dumps({"type": "scope_started", "scopeId": A, "sessionId": ARN})
_UNKNOWN_TYPE = json.dumps({"type": "brand_new_event", "scopeId": B})


def _ended_local_run(root: Path, *, lock_holder, lines: Mapping[str, list[str]] | None) -> None:
    """一个本机 run：两个 job（A 是设备、B 是桌面）都已认领、执行中被结束写结束（没有判定明细），lines 给出时按序写进事件库。"""
    from gherkai_core.adapters.event_log import SqliteEventLog

    meta = run_meta(_EXPLAIN_RUN)
    run_store, _rs, _ps, _mk = compose.build_local_stores(report_dir=root, lock_holder=lock_holder)
    run_store.create_run(meta, initial_run_state(meta, started_at=instant_to_iso(T0)))
    for job in meta.jobs:
        assert run_store.try_claim_job(meta.run_id, job.scope_id, claimed_at=instant_to_iso(T0)) is True
    if lines is not None:
        log = SqliteEventLog(compose.events_db_path(root, meta.run_id))
        for sid, scope_lines in lines.items():
            for seq, line in enumerate(scope_lines, start=1):
                log.append_event(sid, seq, line, 1000.0 + seq)
    assert run_store.end_run(meta.run_id, RUN_ENDINGS["settle-advancer-exited"], ended_at=instant_to_iso(T0)) is True


def _explain_scopes(argv: list[str]) -> list[dict]:
    """从命令行入口执行 explain --json：以退出码 0 结束、标准错误为空，标准输出恰是一份 JSON 文档，取其中的各个 scope。"""
    got = cli_exit(["explain", _EXPLAIN_RUN, "--json", *argv])
    assert (got.code, got.err) == (0, ""), got
    return json_doc(got.out).value["scopes"]


def _scope_texts(label: str, scopes: list[dict], cause: str | None = None) -> list[Sample]:
    """explain --json 里每个 scope 的说明与补取提示；cause 给出时，带着它的那一项里的原错误换成标记。"""
    out: list[Sample] = []
    for sc in scopes:
        for key in ("message", "aborted_hint"):
            text = sc.get(key)
            if text is not None:
                where = f"{label}，{sc['scope_id']} 的 {key}"
                out.append(_masked(where, text, cause) if cause is not None and cause in text else Sample(where, text))
    return out


class _FailingLog:
    """本机事件库的替身：读取时意外出错（产品自身的缺陷）。"""

    def records(self):
        raise RuntimeError(_DEFECT)


def explain_local_reasons(root: Path, *, lock_holder) -> list[Sample]:
    """本机 explain 给执行中被结束的 job 补取时的说明与补取提示，经 CLI 的 explain --json 取。情形：事件库读取失败（SQLite 的错误）、
    读取时意外出错、没有事件库；事件流截断两种：A 读到几条事件之后截断、开过一个未确认停止的会话，B 第一条就不合协议；以及反过来，
    设备 job A 第一条就不合协议（补取提示接到设备控制台核对的那一句）。读取失败与意外出错由事件库的装配抛出或交出替身注入。"""
    from gherkai_cli import __main__ as m

    out: list[Sample] = []
    injected = {"读取失败": (_IO_ERROR, sqlite3.OperationalError(_IO_ERROR)), "读取时意外出错": (_DEFECT, None)}
    for label, (cause, error) in injected.items():
        case_root = root / label
        _ended_local_run(case_root, lock_holder=lock_holder, lines=None)
        with pytest.MonkeyPatch.context() as mp:
            if error is not None:
                def raising(*_a, error=error, **_kw):
                    raise error
                mp.setattr(m.compose, "build_local_event_log", raising)
            else:
                mp.setattr(m.compose, "build_local_event_log", lambda *_a, **_kw: _FailingLog())
            scopes = _explain_scopes(["--report-dir", str(case_root)])
        out += _scope_texts(f"本机 explain {label}", scopes, cause)
    streams = {
        "没有事件库": None,
        "截断（A 读到几条之后，B 第一条）": {A: [_OPENED, _STARTED, "not json"], B: [_UNKNOWN_TYPE]},
        "截断（A 第一条）": {A: ["not json"], B: [_UNKNOWN_TYPE]},
    }
    for label, lines in streams.items():
        case_root = root / label
        _ended_local_run(case_root, lock_holder=lock_holder, lines=lines)
        out += _scope_texts(f"本机 explain {label}", _explain_scopes(["--report-dir", str(case_root)]))
    return out


class _FailingEventsClient:
    """云端 events 表的低层 client 替身：查询时抛出给定的异常。"""

    def __init__(self, error: Exception) -> None:
        self._error = error

    def query(self, **_kwargs):
        raise self._error


def explain_cloud_reasons() -> list[Sample]:
    """云端 explain 补取时读 events 表失败的两句：表不可达或缺权限（AWS SDK 的错误），与读取时意外出错。在 moto 上建 run、认领、
    结束写，再经 CLI 的云端 explain --json 取；读 events 表的低层 client 换成查询即抛错的替身。"""
    import boto3
    from botocore.exceptions import EndpointConnectionError
    from moto import mock_aws

    meta = run_meta(_EXPLAIN_RUN)
    out: list[Sample] = []
    with pytest.MonkeyPatch.context() as env:
        for key, value in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing", "AWS_SESSION_TOKEN": "testing",
                           "AWS_DEFAULT_REGION": CLOUD_REGION}.items():
            env.setenv(key, value)
        env.delenv("AWS_ENDPOINT_URL", raising=False)
        env.delenv("AWS_PROFILE", raising=False)
        with mock_aws():
            ddb = boto3.resource("dynamodb", region_name=CLOUD_REGION)
            runs = ddb.create_table(
                TableName="guard-runs",
                KeySchema=[{"AttributeName": "run_id", "KeyType": "HASH"}, {"AttributeName": "item_type", "KeyType": "RANGE"}],
                AttributeDefinitions=[{"AttributeName": "run_id", "AttributeType": "S"},
                                      {"AttributeName": "item_type", "AttributeType": "S"}],
                BillingMode="PAY_PER_REQUEST")
            events = ddb.create_table(
                TableName="guard-events",
                KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "seq", "KeyType": "RANGE"}],
                AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}, {"AttributeName": "seq", "AttributeType": "N"}],
                BillingMode="PAY_PER_REQUEST")
            cloud = Cloud(runs, events, boto3.client("dynamodb", region_name=CLOUD_REGION),
                          boto3.client("s3", region_name=CLOUD_REGION))
            target = compose.resolve_cloud_target(prefix="guard-", region=CLOUD_REGION)
            cloud.s3.create_bucket(Bucket=target.bucket)
            run_store, _rs, _ps = compose.build_cloud_stores(
                table=target.runs_table, bucket=target.bucket, prefix=CLOUD_REPORT_PREFIX, region=CLOUD_REGION, detached=True,
                ddb_table=cloud.runs_table, s3=cloud.s3)
            run_store.create_run(meta, initial_run_state(meta, started_at=instant_to_iso(T0)))
            for job in meta.jobs:
                assert run_store.try_claim_job(meta.run_id, job.scope_id, claimed_at=instant_to_iso(T0)) is True
            assert run_store.end_run(meta.run_id, RUN_ENDINGS["settle-advancer-exited"], ended_at=instant_to_iso(T0)) is True
            unreachable = EndpointConnectionError(endpoint_url=f"https://dynamodb.{CLOUD_REGION}.amazonaws.com")
            for label, error in (("读取失败", unreachable), ("读取时意外出错", RuntimeError(_DEFECT))):
                with _cloud_cli_hooks(cloud, target), pytest.MonkeyPatch.context() as mp:
                    mp.setattr(compose, "_make_ddb_client", lambda error=error, **_kw: _FailingEventsClient(error))
                    # 「现在」取认领之后一小时，在事件保留期之内，补取照常读 events 表
                    mp.setattr(compose, "now", lambda: T0 + timedelta(hours=1))
                    scopes = _explain_scopes(["--backend", "cloud", "--region", CLOUD_REGION, "--prefix", target.prefix,
                                              "--report-dir", CLOUD_REPORT_PREFIX])
                out += _scope_texts(f"云端 explain {label}", scopes, str(error))
    return out


# ============================================================================
# 报告目录的路径不能按 UTF-8 编码；报告入口页上生成不了链接的两句
# ============================================================================


def report_dir_not_utf8_sentence(root: Path) -> list[Sample]:
    """会起 worker 的入口在前置检查里拒绝不能按 UTF-8 编码的报告目录时的那一句（经 `_check_report_dir_boundary`，run 与本机 submit
    共用这一处）。从 run 的命令行入口执行：以退出码 2 结束，标准输出为空，标准错误恰是这一句加一个换行。回显的路径换成 PATH_MARK。"""
    bad = root.resolve() / "\udcff" / "reports"
    feature = root / "demo.feature"
    feature.write_text('Feature: demo\n  Scenario: s\n    When "做点啥"\n', encoding="utf-8")
    got = cli_exit(["run", str(feature), "--report-dir", str(bad)])
    sentence, newline, rest = got.err.partition("\n")
    assert (got.code, got.out, newline, rest) == (2, "", "\n", ""), got
    shown = os.fsencode(str(bad)).decode("utf-8", "backslashreplace")
    return [_masked("报告目录的路径不能按 UTF-8 编码", sentence, shown, PATH_MARK)]


def report_index_notes(root: Path) -> list[Sample]:
    """本机报告入口页上生成不了链接的两句：引用为空，与不是本机文件的绝对路径。经本机报告存储写出入口页，从页面里取说明。"""
    import html
    import re

    from gherkai_core.adapters.report_store.local import LocalReportStore

    meta = RunMeta(run_id="guard-report", created_at=instant_to_iso(T0), jobs=(JOB_B,),
                   deadline_at=instant_to_iso(T0 + timedelta(days=1)), worker_protocol_version=WORKER_PROTOCOL_VERSION)
    state = RunState(run_id=meta.run_id, status=Status.PASSED, jobs={B: JobState(B, Status.PASSED)},
                     started_at=instant_to_iso(T0), ended_at=instant_to_iso(T0))
    detail = JobResult(job=JOB_B, status=Status.PASSED, report_refs=(ReportRef(kind="summary", ref=""),
                                                                      ReportRef(kind="summary", ref="file://rel")))
    result = project.assemble_run_result(meta, state, [detail], duration_ms=None)
    LocalReportStore(root).write(meta.run_id, result, created_at=instant_to_iso(T0))
    page = (root / meta.run_id / "index.html").read_bytes().decode("utf-8")
    notes = [html.unescape(n) for n in re.findall(r'<span class="note">([^<]*没有生成链接[^<]*)</span>', page)]
    assert len(notes) == 2, notes
    return [Sample(f"报告入口页 {kind}", note) for kind, note in zip(("引用为空", "不是本机文件的绝对路径"), notes)]


# ============================================================================
# 云端推进 Lambda 停掉事件流截断的 job 的 task：给 ECS 的停止原因与日志
# ============================================================================

_RECONCILE_RUN = "guard-run"
_CLAIMED = "2030-01-01T10:00:00+00:00"
_BEFORE_CUTOFF = datetime(2030, 1, 1, 10, 1, tzinfo=timezone.utc)
_AFTER_CUTOFF = datetime(2030, 1, 1, 10, 6, tzinfo=timezone.utc)
_STOP_FAILED = "StopTask 被限流"  # 注入的 StopTask 失败的原错误文字


def _task(scope_id: str, *, last: str = "RUNNING", desired: str = "RUNNING") -> dict:
    task = {"taskArn": f"arn:aws:ecs:us-east-1:123456789012:task/c/{scope_id}", "lastStatus": last, "desiredStatus": desired,
            "overrides": {"containerOverrides": [{"environment": [{"name": "SCOPE_ID", "value": scope_id}]}]}}
    if last == "STOPPED":
        task.update(containers=[{"exitCode": 1}], stoppedReason="Essential container in task exited",
                    executionStoppedAt="2030-01-01T10:00:30Z")
    return task


class _Ecs:
    """ECS 的替身：按 desiredStatus 列出 task、按 ARN 描述，记下 StopTask 的停止原因；stop_error 给出时 StopTask 抛出它。"""

    def __init__(self, tasks: list[dict], stop_error: Exception | None = None) -> None:
        self.tasks = tasks
        self.stop_error = stop_error
        self.reasons: list[str] = []

    def list_tasks(self, *, cluster, startedBy, desiredStatus, nextToken=None):
        return {"taskArns": [t["taskArn"] for t in self.tasks if t["desiredStatus"] == desiredStatus]}

    def describe_tasks(self, *, cluster, tasks):
        return {"tasks": [t for t in self.tasks if t["taskArn"] in tasks]}

    def stop_task(self, *, cluster, task, reason):
        if self.stop_error is not None:
            raise self.stop_error
        self.reasons.append(reason)


class _ExitLog:
    """停止分支写退出记录的两个入口的替身：补写超时的条件写按 written 给出成立与否。"""

    def __init__(self, written: bool = True) -> None:
        self.written = written

    def record_exit(self, scope_id, exit_code, **_kw) -> None:
        pass

    def record_timed_out_if_absent(self, scope_id) -> bool:
        return self.written


def _meta(*, budget: float = 300.0, deadline: str = "2999-01-01T00:00:00+00:00") -> RunMeta:
    return RunMeta(run_id=_RECONCILE_RUN, created_at=_CLAIMED, jobs=(dataclasses.replace(JOB_B, timeout_s=budget),),
                   deadline_at=deadline, worker_protocol_version=WORKER_PROTOCOL_VERSION)


@functools.cache
def reconciler_texts() -> tuple[Sample, ...]:
    """云端推进 Lambda 停掉事件流截断的 job 的 task 时给 ECS 的停止原因与写下的日志（`_stop_truncated`，及按推进步骤的结果收尾的
    `_advance` 里停不下时的那一行）。情形：截止之前 task 在执行、正在停止、已停止而没有退出记录、找不到；截止之后（预算与期限两种）与
    截止时刻算不出时按超时停，task 在执行、找不到而补写成立与不成立；StopTask 失败。日志行里的 run、scope 与 task 标识是这里给的。"""
    from gherkai_core import reconcile
    from gherkai_deploy_aws.lambdas import reconciler

    target = [JobState(B, Status.RUNNING, claimed_at=_CLAIMED)]
    unreadable = [JobState(B, Status.RUNNING, claimed_at="2030-01-01T10:00:00")]  # 不带时区：截止时刻算不出
    deadline_meta = _meta(budget=3600.0, deadline="2030-01-01T10:05:00+00:00")
    cases: list[tuple[str, RunMeta, list, list[dict], datetime, bool]] = [
        ("截止之前 task 在执行", _meta(), target, [_task(B)], _BEFORE_CUTOFF, True),
        ("截止之前 task 正在停止", _meta(), target, [_task(B, desired="STOPPED")], _BEFORE_CUTOFF, True),
        ("截止之前 task 已停止而没有退出记录", _meta(), target, [_task(B, last="STOPPED", desired="STOPPED")], _BEFORE_CUTOFF, True),
        ("截止之前找不到 task", _meta(), target, [], _BEFORE_CUTOFF, True),
        ("预算已尽 task 在执行", _meta(), target, [_task(B)], _AFTER_CUTOFF, True),
        ("期限已到 task 在执行", deadline_meta, target, [_task(B)], _AFTER_CUTOFF, True),
        ("截止时刻算不出 task 在执行", _meta(), unreadable, [_task(B)], _BEFORE_CUTOFF, True),
        ("预算已尽找不到 task、补写成立", _meta(), target, [], _AFTER_CUTOFF, True),
        ("预算已尽找不到 task、补写不成立", _meta(), target, [], _AFTER_CUTOFF, False),
    ]
    out: list[Sample] = []
    for label, meta, targets, tasks, now, written in cases:
        ecs = _Ecs(tasks)
        built = reconciler._Assembled(meta, _ExitLog(written), None, None, 1, None, None)
        logs = io.StringIO()
        with contextlib.redirect_stdout(logs):
            reconciler._stop_truncated(_RECONCILE_RUN, targets, built, types.SimpleNamespace(ecs=ecs, cluster="c"),
                                       now_fn=lambda now=now: now)
        out += [Sample(f"推进 Lambda {label}：日志", line) for line in logs.getvalue().splitlines()]
        out += [Sample(f"推进 Lambda {label}：停止原因", reason) for reason in ecs.reasons]
    ecs = _Ecs([_task(B)], stop_error=RuntimeError(_STOP_FAILED))
    built = reconciler._Assembled(_meta(), _ExitLog(), None, None, 1, None, None)
    logs = io.StringIO()
    with pytest.MonkeyPatch.context() as mp, contextlib.redirect_stdout(logs):
        mp.setattr(reconcile, "tick", lambda *_a, **_kw: reconcile.TickResult(reconcile.TickOutcome.CONTINUE, tuple(target)))
        mp.setattr(compose, "now", lambda: _BEFORE_CUTOFF)
        reconciler._advance(_RECONCILE_RUN, built, types.SimpleNamespace(ecs=ecs, cluster="c"), "reconciler",
                            written_scopes=frozenset({B}), defensive_scan=False)
    out += [_masked("推进 Lambda StopTask 失败：日志", line, _STOP_FAILED) if _STOP_FAILED in line
            else Sample("推进 Lambda StopTask 失败：日志", line) for line in logs.getvalue().splitlines()]
    return tuple(out)
