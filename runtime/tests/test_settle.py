"""run 处置（`gherkai_runtime.settle`，ADR 0054 决策六到八）。

判定只在 `settle_run` 一处，命令行一侧的两个入口与云端的后端到期结束共用；本机依赖的锁、改名与条件写都是 mock 之外的真实行为（绿≠对），
所以本机的断言都落在真实文件与真实内核上（云端形态的用例用 moto 的表与桶，见「云端的处置目标」一组的说明）：

- **真实进程**：推进器是一个用生产代码建 run、持锁到进程退出的子进程（`_CHILD` 的 advancer），存活、被暂停、被强杀各一种；两个处置方
  同时处置、处置与推进器最后一次终态写交错，都由真实子进程在同一个文件出现时同时开始。这类用例带 `real_filesystem` 标记（子进程里没有
  替换文件系统类型）。
- **同一进程里的真实锁**：锁按打开的文件描述计，同一进程另一次打开同样被挡，所以测试进程用 `lock_holder` 持着建 run 时的描述符即是
  「锁被持有」，关掉它即是「锁拿到了」。各种状态组合的表驱动用例这样布置，期望的 reason 与 outcome 照 ADR 0054 决策八手写。
- **替身只换边界上的原语**：锁不可用把 `fcntl.flock` 的非阻塞一次换成抛 ENOLCK；边界检查沿用 conftest 对 `run_dir.filesystem_type`
  的替换；run 目录在某一步之间被删、被改，由包在真实试拿外面的一层在那一步做真实的文件操作。
"""
from __future__ import annotations

import errno
import json
import logging
import os
import re
import shutil
import signal
import sys
import contextlib
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from gherkai_core.adapters.run_store import run_dir
from gherkai_core.adapters.run_store.local import LocalRunStore
from gherkai_core.errors import DefinitionContractError, NamedDetailMissing, UnsupportedDefinitionSchema
from gherkai_core.model import Job, JobState, RunMeta, RunState, Scenario, Status, Step
from gherkai_core.persist import initial_run_state
from gherkai_core.run_status import RUN_ENDINGS
from gherkai_core.serialize import CommonPartUnreadable, instant_to_iso
from gherkai_core.wire import WORKER_PROTOCOL_VERSION
from gherkai_runtime import compose, settle
from gherkai_runtime.settle import DefinitionRead, Outcome, Reason, RecordFailure, ReportMissing

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli" / "tests"))
from _exits import (KEEP_OPEN, AwsRequest, Dir, File, FileOp, Raised, WorkerExit, aws_requests, file_ops,  # noqa: E402
                    json_doc, logged_exit, matching, matching_text, outcome, running_process, tree, typed)

_NOW = datetime(2026, 11, 21, 12, 0, tzinfo=timezone.utc)
_FAR = _NOW + timedelta(days=1)            # 期限远在之后
_WITHIN = _NOW - timedelta(seconds=100)    # 已过期限、还没过期限加 300 秒
_PAST = _NOW - timedelta(seconds=301)      # 已过期限加 300 秒
_RID = "20261121T120000Z-a1b2c3"

# 结束写说明表里处置的两行（ADR 0031 决定三「结束写」小节），照 ADR 原文手写，句末加「（已记为已结束）」
_EXITED = {"run": "执行这个 run 的 gherkai 进程已退出（已记为已结束）",
           "skipped": "执行这个 run 的 gherkai 进程已退出，job 没有启动（已记为已结束）",
           "aborted": "执行这个 run 的 gherkai 进程已退出，job 没有结果（已记为已结束）"}
_OVERDUE = {"run": "已超过允许运行的时间（已记为已结束）",
            "skipped": "这个 run 已超过允许运行的时间，job 没有启动（已记为已结束）",
            "aborted": "这个 run 已超过允许运行的时间，job 没有结果（已记为已结束）"}


def _job(sid: str) -> Job:
    return Job(scope_id=sid, scope_name=sid, engine="midscene", timeout_s=300.0,
               scenarios=(Scenario(id=f"{sid}:1", name="sc", steps=(Step(0, "Given", "x"),)),))


def _make_run(root: Path, holder, run_id: str = _RID, *, deadline: datetime = _FAR, scopes=("a", "b"),
              claim=("a",)) -> LocalRunStore:
    """用生产的建 run 入口建一个 run，holder 收下持锁的描述符；claim 里的 job 认领成 running。"""
    meta = RunMeta(run_id=run_id, created_at=instant_to_iso(_NOW - timedelta(hours=2)),
                   jobs=tuple(_job(s) for s in scopes), deadline_at=instant_to_iso(deadline),
                   worker_protocol_version=WORKER_PROTOCOL_VERSION)
    store = LocalRunStore(root, lock_holder=holder)
    store.create_run(meta, initial_run_state(meta, started_at=meta.created_at))
    for sid in claim:
        assert store.try_claim_job(run_id, sid, claimed_at=meta.created_at) is True
    return store


def _state_bytes(root: Path, run_id: str = _RID) -> bytes:
    return (root / run_id / "run_state.json").read_bytes()


def _fixed_clock(*readings: datetime):
    """依次给出 readings 的墙钟；多读一次即让用例失败。多读以 `pytest.fail` 报出：它不是 Exception 的子类，生成报告那一步把 Exception
    隔离在处置之内，接不住它。"""
    left = list(readings)

    def clock() -> datetime:
        if not left:
            pytest.fail("墙钟被多读了一次")
        return left.pop(0)

    return clock


class _Holder:
    """单独一个 run 的持有者：用例里要放开其中一个 run 的锁、其余照旧持有时用。"""

    def __init__(self) -> None:
        self.fds: list[int] = []

    def hold(self, fd: int) -> None:
        self.fds.append(fd)

    def close(self) -> None:
        while self.fds:
            os.close(self.fds.pop())


def _set_definition(root: Path, kind: str, run_id: str = _RID) -> None:
    """把这个 run 的提交记录改成 kind：missing 删去、malformed 写坏、bad_deadline 期限不是时刻、other_version 记录格式版本改成与本机不同的。"""
    path = root / run_id / "run_meta.json"
    if kind == "missing":
        path.unlink()
    elif kind == "malformed":
        path.write_text("{写坏了", encoding="utf-8")
    elif kind in ("bad_deadline", "other_version"):
        d = json_doc(path.read_bytes().decode("utf-8"), end="").value
        if kind == "bad_deadline":
            d["deadline_at"] = "快到了"
        else:
            d["schema_version"], d["cli_version"] = 99, "9.9.9"
        path.write_text(json.dumps(d), encoding="utf-8")
    else:
        assert kind == "readable", kind


def _inside(root: Path, run_id: str = _RID) -> dict:
    """对 run 目录这一次打开的边界检查（`_fields` 展开的形态）：在清单里，类型是 conftest 换上的本平台清单的第一项。"""
    run = str(root / run_id)
    return {"verdict": run_dir.Boundary.INSIDE, "requested": run, "checked": run,
            "fs_type": run_dir.ALLOWED_FILESYSTEMS[sys.platform][0], "unknown_reason": None}


def _fields(value):
    """处置结果按字段展开成可以整份相等比较的形态：嵌套的数据类（边界检查、报告没有生成的原因）同样展开，异常记成
    `Raised(确切类型, 整句)`（异常对象之间不按内容比较）。"""
    if isinstance(value, BaseException):
        return Raised.of(value)
    if hasattr(value, "__dataclass_fields__") and not isinstance(value, type):
        return {name: _fields(getattr(value, name)) for name in value.__dataclass_fields__}
    return value


def _result(result_outcome: Outcome, reason: Reason, definition: DefinitionRead, **given) -> dict:
    """一次处置结果的整份字段：给出的字段取 given，其余都是 None。"""
    fields = {"run_id": given.pop("run_id", None), "outcome": result_outcome, "reason": reason, "definition": definition, "deadline": None,
              "definition_error": None, "state_error": None, "boundary": None, "lock": None, "lock_error": None,
              "report_written": None, "report_missing": None}
    assert set(given) <= set(fields), given
    return {**fields, **given}


# 不阻塞的取锁得到 ENOLCK 时取锁的原错误（`_lock_unavailable`）
_ENOLCK = Raised(OSError, f"[Errno {errno.ENOLCK}] {os.strerror(errno.ENOLCK)}")


def _lock_unavailable(monkeypatch) -> None:
    """不阻塞的取锁一律得到 ENOLCK（取锁出错、且不是「已被持有」）；运行态短锁的阻塞取锁照旧。"""
    import fcntl

    real = fcntl.flock

    def flock(fd, op):
        if op & fcntl.LOCK_NB:
            raise OSError(errno.ENOLCK, os.strerror(errno.ENOLCK))
        return real(fd, op)

    monkeypatch.setattr(fcntl, "flock", flock)


# ---------- decide：锁与期限决定的五个 reason（纯函数，期望照 ADR 0054 决策八手写）----------

_EXACT = _NOW - timedelta(seconds=300)                     # now 恰是期限加 300 秒：还不算过
_JUST_PAST = _NOW - timedelta(seconds=300, microseconds=1)  # 晚一微秒：已过
_AHEAD = _NOW + timedelta(hours=1)
_A, _H, _U = run_dir.LockState.ACQUIRED, run_dir.LockState.HELD, run_dir.LockState.UNAVAILABLE


@pytest.mark.parametrize("lock, deadline, expected", [
    (_A, None, Reason.ADVANCER_EXITED), (_A, _AHEAD, Reason.ADVANCER_EXITED),
    (_A, _EXACT, Reason.ADVANCER_EXITED), (_A, _JUST_PAST, Reason.ADVANCER_EXITED),
    (_H, None, Reason.LOCK_HELD), (_H, _AHEAD, Reason.LOCK_HELD),
    (_H, _EXACT, Reason.LOCK_HELD), (_H, _JUST_PAST, Reason.PAST_DEADLINE),
    (_U, None, Reason.UNDETERMINED), (_U, _AHEAD, Reason.UNDETERMINED),
    (_U, _EXACT, Reason.UNDETERMINED), (_U, _JUST_PAST, Reason.PAST_DEADLINE),
    (None, None, Reason.UNDETERMINED), (None, _AHEAD, Reason.WITHIN_DEADLINE),
    (None, _EXACT, Reason.WITHIN_DEADLINE), (None, _JUST_PAST, Reason.PAST_DEADLINE),
])
def test_decide_takes_the_first_reason_that_holds(lock, deadline, expected):
    assert settle.decide(lock=lock, deadline=deadline, now=_NOW) is expected


# ---------- 各种状态组合（真实文件、同一进程里的真实锁）----------

_SETTLED, _WOULD, _SKIPPED = Outcome.SETTLED, Outcome.WOULD_SETTLE, Outcome.SKIPPED

# (编号, 运行态, 提交记录, 边界检查, 锁, 期限, dry_run, 期望的 outcome, 期望的 reason)
_COMBINATIONS = [
    ("exited", "running", "readable", "inside", "free", _FAR, False, _SETTLED, Reason.ADVANCER_EXITED),
    ("exited-and-overdue", "running", "readable", "inside", "free", _PAST, False, _SETTLED, Reason.ADVANCER_EXITED),
    ("exited-all-pending", "pending", "readable", "inside", "free", _FAR, False, _SETTLED, Reason.ADVANCER_EXITED),
    ("held", "running", "readable", "inside", "held", _FAR, False, _SKIPPED, Reason.LOCK_HELD),
    ("held-past-deadline-within-margin", "running", "readable", "inside", "held", _WITHIN, False, _SKIPPED,
     Reason.LOCK_HELD),
    ("held-overdue", "running", "readable", "inside", "held", _PAST, False, _SETTLED, Reason.PAST_DEADLINE),
    ("unavailable", "running", "readable", "inside", "unavailable", _FAR, False, _SKIPPED, Reason.UNDETERMINED),
    ("unavailable-overdue", "running", "readable", "inside", "unavailable", _PAST, False, _SETTLED,
     Reason.PAST_DEADLINE),
    ("exited-definition-missing", "running", "missing", "inside", "free", _PAST, False, _SETTLED,
     Reason.ADVANCER_EXITED),
    ("exited-definition-malformed", "running", "malformed", "inside", "free", _FAR, False, _SETTLED,
     Reason.ADVANCER_EXITED),
    ("held-definition-missing", "running", "missing", "inside", "held", _PAST, False, _SKIPPED, Reason.LOCK_HELD),
    ("held-definition-malformed", "running", "malformed", "inside", "held", _PAST, False, _SKIPPED, Reason.LOCK_HELD),
    ("unavailable-bad-deadline", "running", "bad_deadline", "inside", "unavailable", _PAST, False, _SKIPPED,
     Reason.UNDETERMINED),
    ("unavailable-definition-missing", "running", "missing", "inside", "unavailable", _PAST, False, _SKIPPED,
     Reason.UNDETERMINED),
    ("other-version", "running", "other_version", "inside", "free", _PAST, False, _SKIPPED, Reason.OTHER_VERSION),
    ("other-version-before-unreadable", "unreadable", "other_version", "inside", "free", _FAR, False, _SKIPPED,
     Reason.OTHER_VERSION),
    ("other-version-before-finished", "finished", "other_version", "inside", "free", _FAR, False, _SKIPPED,
     Reason.OTHER_VERSION),
    ("unreadable", "unreadable", "readable", "inside", "free", _PAST, False, _SKIPPED, Reason.UNREADABLE),
    ("unreadable-before-boundary", "unreadable", "readable", "outside", "free", _FAR, False, _SKIPPED,
     Reason.UNREADABLE),
    ("finished", "finished", "readable", "inside", "free", _FAR, False, _SKIPPED, Reason.ALREADY_FINISHED),
    ("finished-before-boundary", "finished", "readable", "outside", "held", _PAST, False, _SKIPPED,
     Reason.ALREADY_FINISHED),
    ("outside", "running", "readable", "outside", "free", _PAST, False, _SKIPPED, Reason.UNSUPPORTED_FILESYSTEM),
    ("unknown-filesystem", "running", "readable", "unknown", "free", _FAR, False, _SKIPPED,
     Reason.UNSUPPORTED_FILESYSTEM),
    ("dry-exited", "running", "readable", "inside", "free", _FAR, True, _WOULD, Reason.ADVANCER_EXITED),
    ("dry-held-overdue", "running", "readable", "inside", "held", _PAST, True, _WOULD, Reason.PAST_DEADLINE),
    ("dry-held", "running", "readable", "inside", "held", _FAR, True, _SKIPPED, Reason.LOCK_HELD),
]


# 各种提交记录读出的结果与读端的原异常
_DEFINITION_READS = {
    "readable": (DefinitionRead.READABLE, None), "missing": (DefinitionRead.MISSING, None),
    "malformed": (DefinitionRead.MALFORMED, Raised(DefinitionContractError, "definition 不是合法的 JSON")),
    "bad_deadline": (DefinitionRead.MALFORMED, Raised(
        DefinitionContractError, "definition 里 run_meta 的 deadline_at 须为带时区的 ISO 时刻，且在可表示的时刻范围之内（现为 '快到了'）")),
    "other_version": (DefinitionRead.OTHER_VERSION, Raised(UnsupportedDefinitionSchema, "提交记录的 run 记录格式版本是 99，本读端读写的是 2")),
}


@pytest.mark.parametrize("state, definition, boundary, lock, deadline, dry_run, outcome, reason",
                         [c[1:] for c in _COMBINATIONS], ids=[c[0] for c in _COMBINATIONS])
def test_each_combination_gets_its_reason_and_only_the_settled_ones_write(
        tmp_path, monkeypatch, lock_holder, state, definition, boundary, lock, deadline, dry_run, outcome, reason):
    """每种组合的 reason 与 outcome（ADR 0054 决策八「settle-runs」一条的次序）。只有 SETTLED 改记录：它的运行态按说明表写成终态、
    run 级说明对应它的 reason；其余的 run_state.json 逐字节不变，也不生成报告。提交记录读得出时期限记在结果里，读不出时为 None；写成
    的那一种提交记录读得出才有报告。结果的其余字段按这一格的布置写出：提交记录由别的格式写出、运行态读不出或已结束时不打开 run 目录（没有
    边界检查与锁）；边界检查不过时不试拿；锁不可用时带取锁的原错误；提交记录读不出而写成时报告没有生成的原因是它。"""
    root = tmp_path / "reports"
    store = _make_run(root, lock_holder, deadline=deadline, claim=() if state in ("pending", "finished") else ("a",))
    if state == "finished":
        assert store.end_run(_RID, RUN_ENDINGS["interrupt"], ended_at=instant_to_iso(_NOW)) is True
    elif state == "unreadable":
        (root / _RID / "run_state.json").write_text('{"run_id": ', encoding="utf-8")
    _set_definition(root, definition)
    if boundary == "outside":
        monkeypatch.setattr(run_dir, "filesystem_type", lambda fd: "nfs4")
    elif boundary == "unknown":
        def unknown(fd):
            raise run_dir.FilesystemUnknown("挂载信息里找不到这个目录所在的挂载")
        monkeypatch.setattr(run_dir, "filesystem_type", unknown)
    if lock == "free":
        lock_holder.close_all()
    elif lock == "unavailable":
        lock_holder.close_all()
        _lock_unavailable(monkeypatch)
    before = _state_bytes(root)

    r = settle.settle_run(settle.local_target(root), _RID, clock=_fixed_clock(_NOW, _NOW + timedelta(seconds=1)),
                          dry_run=dry_run)

    read, definition_error = _DEFINITION_READS[definition]
    state_read = definition != "other_version"   # 提交记录由别的格式写出时不读运行态
    opened = state_read and state not in ("unreadable", "finished")
    tried = opened and boundary == "inside"
    checked = {"inside": _inside(root),
               "outside": {**_inside(root), "verdict": run_dir.Boundary.OUTSIDE, "fs_type": "nfs4"},
               "unknown": {**_inside(root), "verdict": run_dir.Boundary.UNKNOWN, "fs_type": None,
                           "unknown_reason": "挂载信息里找不到这个目录所在的挂载"}}[boundary]
    settled = outcome is _SETTLED
    report_missing = None
    if settled and definition != "readable":
        report_missing = {"kind": ReportMissing.DEFINITION_UNREADABLE, "error": definition_error,
                          "detail": {"missing": "这个 run 的提交记录不存在，报告要按提交记录列出各个 job",
                                     "malformed": "这个 run 的提交记录不完整或形态不对，报告要按提交记录列出各个 job"}[definition]}
    assert typed(_fields(r)) == typed(_result(
        outcome, reason, read, run_id=_RID, deadline=deadline if definition == "readable" else None,
        definition_error=definition_error,
        state_error=Raised(ValueError, "运行态不是合法的 JSON") if state_read and state == "unreadable" else None,
        boundary=checked if opened else None,
        lock={"free": run_dir.LockState.ACQUIRED, "held": run_dir.LockState.HELD,
              "unavailable": run_dir.LockState.UNAVAILABLE}[lock] if tried else None,
        lock_error=_ENOLCK if tried and lock == "unavailable" else None,
        report_written=(definition == "readable") if settled else None, report_missing=report_missing))
    if not settled:
        assert _state_bytes(root) == before
        assert not (root / _RID / "index.html").exists()
        return
    # 运行态按说明表写成终态，run 级说明对应它的 reason；判定与结束时刻共用一个读数
    rows = _EXITED if reason is Reason.ADVANCER_EXITED else _OVERDUE
    claimed = state == "running"
    assert typed(LocalRunStore(root).load_run_state(_RID)) == typed(RunState(
        run_id=_RID, status=Status.ABORTED, started_at="2026-11-21T10:00:00+00:00", ended_at="2026-11-21T12:00:00+00:00",
        high_water_mark=None, message=rows["run"], claim_count=1 if claimed else 0,
        jobs={"a": JobState(scope_id="a", status=Status.ABORTED if claimed else Status.SKIPPED, session_id=None,
                            claimed_at="2026-11-21T10:00:00+00:00" if claimed else None, result_id=None,
                            message=rows["aborted" if claimed else "skipped"]),
              "b": JobState(scope_id="b", status=Status.SKIPPED, session_id=None, claimed_at=None, result_id=None,
                            message=rows["skipped"])}))
    assert (root / _RID / "index.html").exists() is (definition == "readable")


def test_the_result_carries_what_the_decision_used(tmp_path, monkeypatch, lock_holder):
    """结果里带判定用到的结构化字段：别的格式写出时是读端的原异常（带两边的记录格式版本与写出它的版本），运行态读不出时是解析的原异常，
    文件系统不在清单里时是边界检查的结论与类型，锁不可用时是取锁的原错误。"""
    root = tmp_path / "reports"
    _make_run(root, lock_holder, run_id="20261121T120001Z-000001")
    _make_run(root, lock_holder, run_id="20261121T120002Z-000002")
    _make_run(root, lock_holder, run_id="20261121T120003Z-000003")
    _make_run(root, lock_holder, run_id="20261121T120004Z-000004")
    lock_holder.close_all()
    _set_definition(root, "other_version", "20261121T120001Z-000001")
    (root / "20261121T120002Z-000002" / "run_state.json").write_text("[]", encoding="utf-8")
    target = settle.local_target(root)

    other = settle.settle_run(target, "20261121T120001Z-000001", clock=_fixed_clock(), dry_run=False)
    assert typed(_fields(other)) == typed(_result(
        _SKIPPED, Reason.OTHER_VERSION, DefinitionRead.OTHER_VERSION, run_id="20261121T120001Z-000001",
        definition_error=Raised(UnsupportedDefinitionSchema, "提交记录的 run 记录格式版本是 99，本读端读写的是 2")))
    assert (other.definition_error.found, other.definition_error.supported, other.definition_error.cli_version) == (
        99, 2, "9.9.9")
    unreadable = settle.settle_run(target, "20261121T120002Z-000002", clock=_fixed_clock(), dry_run=False)
    assert typed(_fields(unreadable)) == typed(_result(
        _SKIPPED, Reason.UNREADABLE, DefinitionRead.READABLE, run_id="20261121T120002Z-000002", deadline=_FAR,
        state_error=Raised(CommonPartUnreadable, "运行态不是对象")))

    monkeypatch.setattr(run_dir, "filesystem_type", lambda fd: "nfs4")
    outside = settle.settle_run(target, "20261121T120003Z-000003", clock=_fixed_clock(), dry_run=False)
    assert typed(_fields(outside)) == typed(_result(
        _SKIPPED, Reason.UNSUPPORTED_FILESYSTEM, DefinitionRead.READABLE, run_id="20261121T120003Z-000003", deadline=_FAR,
        boundary={**_inside(root, "20261121T120003Z-000003"), "verdict": run_dir.Boundary.OUTSIDE, "fs_type": "nfs4"}))

    monkeypatch.setattr(run_dir, "filesystem_type", lambda fd: run_dir.ALLOWED_FILESYSTEMS[sys.platform][0])
    _lock_unavailable(monkeypatch)
    unavailable = settle.settle_run(target, "20261121T120004Z-000004", clock=_fixed_clock(_NOW), dry_run=False)
    assert typed(_fields(unavailable)) == typed(_result(
        _SKIPPED, Reason.UNDETERMINED, DefinitionRead.READABLE, run_id="20261121T120004Z-000004", deadline=_FAR,
        boundary=_inside(root, "20261121T120004Z-000004"), lock=run_dir.LockState.UNAVAILABLE, lock_error=_ENOLCK))
    assert unavailable.lock_error.errno == errno.ENOLCK


def test_without_a_lock_only_the_deadline_decides(tmp_path, lock_holder):
    """没有锁的处置目标（云端的形态，`run_dirs` 为 None）：不打开 run 目录、不试拿，只比期限。锁这时其实被持有：走了试拿就会是
    lock_held，这里给出的是 within_deadline；期限读不出即 undetermined；过了期限加 300 秒即按期限处置。"""
    root = tmp_path / "reports"
    _make_run(root, lock_holder, run_id="20261121T120001Z-000001", deadline=_FAR)
    _make_run(root, lock_holder, run_id="20261121T120002Z-000002", deadline=_FAR)
    _make_run(root, lock_holder, run_id="20261121T120003Z-000003", deadline=_PAST)
    _set_definition(root, "malformed", "20261121T120002Z-000002")
    target = replace(settle.local_target(root), run_dirs=None)

    def one(run_id):
        return typed(_fields(settle.settle_run(target, run_id, clock=_fixed_clock(_NOW, _NOW), dry_run=False)))

    assert one("20261121T120001Z-000001") == typed(_result(
        _SKIPPED, Reason.WITHIN_DEADLINE, DefinitionRead.READABLE, run_id="20261121T120001Z-000001", deadline=_FAR))
    assert one("20261121T120002Z-000002") == typed(_result(
        _SKIPPED, Reason.UNDETERMINED, DefinitionRead.MALFORMED, run_id="20261121T120002Z-000002",
        definition_error=Raised(DefinitionContractError, "definition 不是合法的 JSON")))
    assert one("20261121T120003Z-000003") == typed(_result(
        _SETTLED, Reason.PAST_DEADLINE, DefinitionRead.READABLE, run_id="20261121T120003Z-000003", deadline=_PAST,
        report_written=True))


def test_the_cloud_target_settles_on_the_cloud_stores(monkeypatch):
    """云端的处置目标（`settle.cloud_target`，后端到期结束与命令行一侧的云端处置共用）：三个存储是 `compose.build_cloud_stores` 的装配
    （RunStore 带 jobs 对象的存取，读得出整份运行定义；判定与报告存储在产物桶的报告前缀下），没有锁与暂存目录。判定只比期限：未过期限加
    300 秒为 within_deadline、不写；已过的以说明表里那一行结束，执行中的 job 记 aborted，报告写在报告前缀下。moto 内存表与桶，先盖假凭证、
    再 mock，绝不连真 AWS。"""
    import boto3
    from moto import mock_aws

    from gherkai_core.adapters.run_store.ddb import DynamoDBRunStore
    from gherkai_core.adapters.run_store.jobs_object import S3JobsObjects
    from gherkai_runtime import names

    for k, v in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing", "AWS_SESSION_TOKEN": "testing",
                 "AWS_DEFAULT_REGION": "us-east-1"}.items():
        monkeypatch.setenv(k, v)
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name="us-east-1")
        table = ddb.create_table(
            TableName="gherkai-runs",
            KeySchema=[{"AttributeName": "run_id", "KeyType": "HASH"}, {"AttributeName": "item_type", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": "run_id", "AttributeType": "S"},
                                  {"AttributeName": "item_type", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST")
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket="gherkai-artifacts")
        writer = DynamoDBRunStore(table, jobs_objects=S3JobsObjects(s3, "gherkai-artifacts", names.DEFINITIONS_PREFIX))
        for run_id, deadline in (("20261121T120001Z-000001", _FAR), ("20261121T120002Z-000002", _PAST)):
            meta = RunMeta(run_id=run_id, created_at="t0", jobs=(_job("a"), _job("b")), deadline_at=instant_to_iso(deadline),
                           worker_protocol_version=WORKER_PROTOCOL_VERSION)
            writer.create_run(meta, initial_run_state(meta, started_at="t0"))
            assert writer.try_claim_job(run_id, "a", claimed_at=instant_to_iso(_NOW)) is True

        target = settle.cloud_target(table="gherkai-runs", bucket="gherkai-artifacts", report_dir="reports",
                                     ddb_table=table, s3=s3)
        assert target.run_dirs is None

        within = settle.settle_run(target, "20261121T120001Z-000001", clock=_fixed_clock(_NOW), dry_run=False)
        assert typed(_fields(within)) == typed(_result(_SKIPPED, Reason.WITHIN_DEADLINE, DefinitionRead.READABLE,
                                                       run_id="20261121T120001Z-000001", deadline=_FAR))
        assert typed(writer.load_run_state("20261121T120001Z-000001")) == typed(
            replace(_RUNNING_CLOUD_STATE, run_id="20261121T120001Z-000001"))

        past = settle.settle_run(target, "20261121T120002Z-000002", clock=_fixed_clock(_NOW, _NOW), dry_run=False)
        assert typed(_fields(past)) == typed(_result(_SETTLED, Reason.PAST_DEADLINE, DefinitionRead.READABLE,
                                                     run_id="20261121T120002Z-000002", deadline=_PAST, report_written=True))
        assert typed(writer.load_run_state("20261121T120002Z-000002")) == typed(_OVERDUE_CLOUD_STATE)
        listed = s3.list_objects_v2(Bucket="gherkai-artifacts", Prefix="reports/")
        assert [o["Key"] for o in listed.get("Contents", [])] == [
            "reports/20261121T120002Z-000002/index.html", "reports/20261121T120002Z-000002/manifest.json"]


# ---------- 云端的处置目标：读写记录失败的类别、jobs 对象、结束写这一步的失败与 SDK 的重发、列举（ADR 0054 决策六到八，ADR 0030 决定六）----------
# moto 内存表与桶，先盖假凭证、再 mock，绝不连真 AWS。替身只换 boto3 句柄上的一个调用（让它抛出指定的 AWS 错误，或在两次读写之间插进
# 另一方的写），或在 botocore 的事件上让 SDK 重发一次已生效的请求、由替身代替服务端回限流；错误码到类别的归类、处置的次序、SDK 的重试与
# 条件写的裁定都是生产代码与真实的 botocore。真实 AWS 上没有列举权限时取不存在的键得到什么，替身照不出，列在部署之后要核的项里。

_CLOUD_RID = "20261121T120002Z-000002"
# 建 run 时 jobs 对象键里的随机段（`cloud` 夹具把它的来源固定成这一个）
_JOBS_SEGMENT = "5e9a" * 8


@pytest.fixture
def cloud(monkeypatch):
    """moto 上的 runs 表（带状态分组索引）与产物桶，加一个写入方与 `settle.cloud_target`；`run(run_id, deadline)` 用生产的建 run 入口
    建一个两个 job 的 run，a 认领成 running，jobs 对象键里的随机段是 `_JOBS_SEGMENT`。`jobs_key(run_id)` 是提交记录的头点名的 jobs 对象
    键，布置用。"""
    import boto3
    from moto import mock_aws

    from gherkai_core.adapters.run_store import jobs_object
    from gherkai_core.adapters.run_store.ddb import DynamoDBRunStore
    from gherkai_core.adapters.run_store.jobs_object import S3JobsObjects
    from gherkai_runtime import names

    for k, v in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing", "AWS_SESSION_TOKEN": "testing",
                 "AWS_DEFAULT_REGION": "us-east-1"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(jobs_object, "_new_segment", lambda: _JOBS_SEGMENT)
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name="us-east-1")
        table = ddb.create_table(
            TableName="gherkai-runs",
            KeySchema=[{"AttributeName": "run_id", "KeyType": "HASH"}, {"AttributeName": "item_type", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": "run_id", "AttributeType": "S"},
                                  {"AttributeName": "item_type", "AttributeType": "S"},
                                  {"AttributeName": "status_group", "AttributeType": "S"}],
            GlobalSecondaryIndexes=[{"IndexName": names.RUNS_STATUS_GROUP_GSI,
                                     "KeySchema": [{"AttributeName": "status_group", "KeyType": "HASH"},
                                                   {"AttributeName": "run_id", "KeyType": "RANGE"}],
                                     "Projection": {"ProjectionType": "KEYS_ONLY"}}],
            BillingMode="PAY_PER_REQUEST")
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket="gherkai-artifacts")
        writer = DynamoDBRunStore(table, jobs_objects=S3JobsObjects(s3, "gherkai-artifacts", names.DEFINITIONS_PREFIX))

        def run(run_id: str = _CLOUD_RID, deadline: datetime = _PAST) -> None:
            meta = RunMeta(run_id=run_id, created_at="t0", jobs=(_job("a"), _job("b")), deadline_at=instant_to_iso(deadline),
                           worker_protocol_version=WORKER_PROTOCOL_VERSION)
            writer.create_run(meta, initial_run_state(meta, started_at="t0"))
            assert writer.try_claim_job(run_id, "a", claimed_at=instant_to_iso(_NOW)) is True

        def target(**kw):
            return settle.cloud_target(table="gherkai-runs", bucket="gherkai-artifacts", report_dir="reports",
                                       ddb_table=table, s3=s3, **kw)

        def state_item(run_id: str = _CLOUD_RID) -> dict:
            return table.get_item(Key={"run_id": run_id, "item_type": "STATE"}, ConsistentRead=True)["Item"]

        def jobs_key(run_id: str = _CLOUD_RID) -> str:
            head = table.get_item(Key={"run_id": run_id, "item_type": "META"}, ConsistentRead=True)["Item"]
            return head["jobs_ref"].split("/", 3)[3]

        yield type("Cloud", (), {"table": table, "s3": s3, "writer": writer, "run": staticmethod(run),
                                 "target": staticmethod(target), "state_item": staticmethod(state_item),
                                 "jobs_key": staticmethod(jobs_key)})


def _client_error(code: str, op: str = "GetItem"):
    from botocore.exceptions import ClientError

    return ClientError({"Error": {"Code": code, "Message": code}}, op)


def _failure(got: Raised):
    """处置或列举抛出的读写记录失败的整份：异常本身（确切类型与整句）、各个结构化字段、原异常，以及起因是不是原异常。包成 `typed`：
    与期望相比时各字段按确切类型比（`False` 与 `0`、`True` 与 `1` 分得开）。"""
    error = got.error
    return typed({"raised": got, "category": error.category, "run_id": error.run_id,
                  "jobs_object_unavailable": error.jobs_object_unavailable, "write_uncertain": error.write_uncertain,
                  "error": Raised.of(error.error), "caused_by_the_error": error.__cause__ is error.error})


def _failed(category: RecordFailure, error: Raised, *, run_id: str | None = _CLOUD_RID, jobs_object_unavailable: bool = False,
            write_uncertain: bool = False) -> dict:
    """期望的读写记录失败（`_failure` 的形态）：整句即原异常的整句，起因是原异常。"""
    return {"raised": Raised(settle.RecordAccessFailed, error.message), "category": category, "run_id": run_id,
            "jobs_object_unavailable": jobs_object_unavailable, "write_uncertain": write_uncertain, "error": error,
            "caused_by_the_error": True}


def _jobs_object_unreadable(what: str, run_id: str = _CLOUD_RID) -> Raised:
    """取这个 run 的 jobs 对象失败时读端的原异常：点名 jobs 对象的位置（定义前缀、run 标识与 `cloud` 夹具固定的随机段）与失败的情形 what。"""
    from gherkai_core.adapters.run_store.jobs_object import JobsObjectUnreadable

    return Raised(JobsObjectUnreadable,
                  f"读取 run {run_id} 的提交记录里的 job 列表（s3://gherkai-artifacts/definitions/{run_id}/{_JOBS_SEGMENT}.json）失败：{what}")


def _raising_once(real, error, *, when=lambda kw: True, nth: int = 1):
    """包住 boto3 句柄上的一个调用：第 nth 次满足 when 的调用抛 error，其余照常交给真实的调用。"""
    seen: list = []

    def call(**kw):
        if when(kw):
            seen.append(kw)
            if len(seen) == nth:
                raise error
        return real(**kw)

    return call


def _is_state(kw) -> bool:
    return kw["Key"]["item_type"] == "STATE"


class _Raw:
    """AWSResponse 的 raw：只给出整段响应体。"""

    def __init__(self, body: bytes) -> None:
        self._body = body

    def stream(self, **kw):
        yield self._body


def _resend_applied_update(client, *, then_throttle: bool = False) -> list:
    """让第一次已得到 200 的 UpdateItem 被 SDK 立即再发一次（在 needs-retry 事件上要求重发，等于读超时之后的重试）。then_throttle 为真时，
    之后的每一次尝试都由替身代替服务端回限流（before-send 上给出 400 的 ThrottlingException），重试与退避交给 SDK 自己，直到重试用尽。
    返回记下的事件：("resent", 次数) 与每次替身回的 ("throttled", 次数)。"""
    from botocore.awsrequest import AWSResponse

    events = client.meta.events
    seen: list = []

    def resend_once(response=None, attempts=None, caught_exception=None, **kw):
        if not seen and caught_exception is None and response is not None and response[0].status_code == 200:
            seen.append(("resent", attempts))
            return 0  # 不等待，立即重发
        return None

    def throttle(request=None, **kw):
        if not seen:
            return None
        seen.append(("throttled", len(seen)))
        body = json.dumps({"__type": "com.amazonaws.dynamodb.v20120810#ThrottlingException",
                           "message": "Rate of requests exceeds the allowed throughput."}).encode()
        return AWSResponse(request.url, 400, {"x-amzn-RequestId": "throttled", "Content-Type": "application/x-amz-json-1.0"},
                           _Raw(body))

    events.register_first("needs-retry.dynamodb.UpdateItem", resend_once)
    if then_throttle:
        events.register_first("before-send.dynamodb.UpdateItem", throttle)
    return seen


def test_a_corrupted_jobs_object_makes_the_deadline_unreadable_and_nothing_is_written(cloud):
    """jobs 对象的内容损坏是定义违约：期限读不出，云端即 undetermined、不写（ADR 0054 决策六），不当作读写记录失败。"""
    cloud.run()
    cloud.s3.put_object(Bucket="gherkai-artifacts", Key=cloud.jobs_key(), Body=b"{not json")
    before = cloud.state_item()
    r = settle.settle_run(cloud.target(), _CLOUD_RID, clock=_fixed_clock(_NOW), dry_run=False)
    assert typed(_fields(r)) == typed(_result(_SKIPPED, Reason.UNDETERMINED, DefinitionRead.MALFORMED, run_id=_CLOUD_RID,
                                              definition_error=Raised(DefinitionContractError, "提交记录里的 job 列表不是合法的 JSON")))
    assert cloud.state_item() == before


# 云端两个 job 的 run（a 在 _NOW 认领、执行中，b 没有启动）的运行态：建出之后的那一份，与按期限结束之后读回的那一份（说明取结束写
# 说明表里按期限的那一行，结束时刻是判定那一次的墙钟读数）
_RUNNING_CLOUD_STATE = RunState(
    run_id=_CLOUD_RID, status=Status.RUNNING, started_at="t0", ended_at=None, high_water_mark=None, message=None, claim_count=1,
    jobs={"a": JobState(scope_id="a", status=Status.RUNNING, session_id=None, claimed_at="2026-11-21T12:00:00+00:00",
                        result_id=None, message=None),
          "b": JobState(scope_id="b", status=Status.PENDING, session_id=None, claimed_at=None, result_id=None, message=None)})
_OVERDUE_CLOUD_STATE = RunState(
    run_id=_CLOUD_RID, status=Status.ABORTED, started_at="t0", ended_at="2026-11-21T12:00:00+00:00", high_water_mark=None,
    message=_OVERDUE["run"], claim_count=1,
    jobs={"a": JobState(scope_id="a", status=Status.ABORTED, session_id=None, claimed_at="2026-11-21T12:00:00+00:00",
                        result_id=None, message=_OVERDUE["aborted"]),
          "b": JobState(scope_id="b", status=Status.SKIPPED, session_id=None, claimed_at=None, result_id=None,
                        message=_OVERDUE["skipped"])})


def _record_protocol_in_the_head(cloud, value, run_id: str = _CLOUD_RID) -> None:
    """把云端提交记录的头里 meta_json 记下的 worker 协议版本改成 value。"""
    head = cloud.table.get_item(Key={"run_id": run_id, "item_type": "META"}, ConsistentRead=True)["Item"]
    meta = json.loads(head["meta_json"])
    meta["worker_protocol_version"] = value
    cloud.table.put_item(Item={**head, "meta_json": json.dumps(meta)})


# 运行定义里的 worker_protocol_version 为 null 时读端的原异常（异常的文字只进日志）
_NULL_PROTOCOL_ERROR = Raised(DefinitionContractError, "definition 里 run_meta 的 worker_protocol_version 须为整数（现为 None）")


def _report_keys(cloud, run_id: str = _CLOUD_RID) -> list[str]:
    listed = cloud.s3.list_objects_v2(Bucket="gherkai-artifacts", Prefix=f"reports/{run_id}/")
    return [o["Key"] for o in listed.get("Contents", [])]


@pytest.mark.parametrize("dry_run", [True, False], ids=["preview", "settle"])
def test_a_null_worker_protocol_makes_the_deadline_unreadable_on_the_cloud(cloud, dry_run):
    """处置读整份运行定义（ADR 0054 决策六）：云端 run（两个 job，a 执行中）的运行定义里 worker_protocol_version 为 null 是定义违约，
    期限读不出；云端没有锁，即使记下的期限已过加 300 秒，预览与实际处置都给 skipped、undetermined（ADR 0054 决策八），结果里 definition
    为 malformed、deadline 为 None、definition_error 是读端的原异常，其余字段为 None。不写：运行态条目不变，报告前缀下这个 run 没有对象。
    结果与条目都按值连同类型比（`typed`）。"""
    cloud.run(deadline=_PAST)
    _record_protocol_in_the_head(cloud, None)
    before = cloud.state_item()
    r = settle.settle_run(cloud.target(), _CLOUD_RID, clock=_fixed_clock(_NOW), dry_run=dry_run)
    assert typed(_fields(r)) == typed(_result(_SKIPPED, Reason.UNDETERMINED, DefinitionRead.MALFORMED, run_id=_CLOUD_RID,
                                                definition_error=_NULL_PROTOCOL_ERROR))
    assert (typed(cloud.state_item()), _report_keys(cloud)) == (typed(before), [])


@pytest.mark.parametrize("dry_run", [True, False], ids=["preview", "settle"])
@pytest.mark.parametrize("lock", ["free", "held", "unavailable"])
def test_a_null_worker_protocol_leaves_a_local_run_to_its_lock(tmp_path, monkeypatch, lock_holder, lock, dry_run):
    """本机 run（两个 job，a 执行中）的运行定义里 worker_protocol_version 为 null、记下的期限已过加 300 秒：期限读不出（definition 为
    malformed、deadline 为 None、definition_error 是读端的原异常），结果由生命期锁决定（ADR 0054 决策八）。锁空闲（执行它的进程已退出）
    时预览给 would_settle、advancer_exited，run_state.json 逐字节不变；实际处置给 settled、advancer_exited，运行态整份改写为执行进程已退出
    的那一份（run 与 a 记 aborted、b 记 skipped，说明取结束写说明表里进程已退出的那一行，结束时刻是判定那一次的墙钟读数），报告没有生成
    （report_written 为 false，原因是提交记录读不出），run 目录里没有 index.html。锁被持有时预览与实际处置都给 skipped、lock_held；锁
    不可用（不阻塞的取锁得到 ENOLCK）时都给 skipped、undetermined，lock_error 是取锁的原错误；这两种都不写，期限已过加 300 秒也一样。
    边界检查都是对 run 目录这一次打开的、在清单里的那一种文件系统。结果与读回的运行态都按值连同类型比（`typed`）。期望值照 ADR 0031
    决定三「结束写」小节手写（`_EXITED`）。"""
    root = tmp_path / "reports"
    _make_run(root, lock_holder, deadline=_PAST)
    _record_protocol_in_the_run_meta(root, None)
    if lock != "held":
        lock_holder.close_all()
    if lock == "unavailable":
        _lock_unavailable(monkeypatch)
    before = _state_bytes(root)
    r = settle.settle_run(settle.local_target(root), _RID, clock=_fixed_clock(_NOW, _NOW), dry_run=dry_run)

    common = {"run_id": _RID, "definition_error": _NULL_PROTOCOL_ERROR, "boundary": _inside(root)}
    if lock == "held":
        expected = _result(_SKIPPED, Reason.LOCK_HELD, DefinitionRead.MALFORMED, lock=run_dir.LockState.HELD, **common)
    elif lock == "unavailable":
        expected = _result(_SKIPPED, Reason.UNDETERMINED, DefinitionRead.MALFORMED, lock=run_dir.LockState.UNAVAILABLE,
                           lock_error=_ENOLCK, **common)
    elif dry_run:
        expected = _result(_WOULD, Reason.ADVANCER_EXITED, DefinitionRead.MALFORMED, lock=run_dir.LockState.ACQUIRED, **common)
    else:
        expected = _result(_SETTLED, Reason.ADVANCER_EXITED, DefinitionRead.MALFORMED, lock=run_dir.LockState.ACQUIRED,
                           report_written=False,
                           report_missing={"kind": ReportMissing.DEFINITION_UNREADABLE,
                                           "detail": "这个 run 的提交记录不完整或形态不对，报告要按提交记录列出各个 job",
                                           "error": _NULL_PROTOCOL_ERROR}, **common)
    assert typed(_fields(r)) == typed(expected)
    assert not (root / _RID / "index.html").exists()
    if expected["outcome"] is not _SETTLED:
        assert _state_bytes(root) == before
        return
    assert typed(LocalRunStore(root).load_run_state(_RID)) == typed(_EXITED_STATE)


@pytest.mark.parametrize("recorded", [1, 3], ids=["lower", "higher"])
def test_a_worker_protocol_other_than_this_cli_one_still_lets_the_cloud_settle_past_the_overdue_time(cloud, recorded):
    """运行定义记下的 worker 协议版本是比本方（2）小的 1 或大的 3：处置只核它是整数、不与本方比（比它的是后端的闸与 explain，ADR 0037
    决策 7「运行定义记下 worker_protocol_version」、ADR 0054 决策六），已过期限加 300 秒的云端 run 照常按期限处置。预览给 would_settle、
    past_deadline，期限读得出、是记下的那一个，其余字段为 None，运行态条目不变；实际处置给 settled、past_deadline，报告生成，读回的运行态
    整份是按期限结束的那一份：run 与执行中的 a 记 aborted，没有启动的 b 记 skipped，说明取结束写说明表里按期限的那一行，结束时刻是判定
    那一次的墙钟读数。结果、条目与读回的运行态都按值连同类型比（`typed`）。期望值照 ADR 0031 决定三「结束写」小节手写。"""
    cloud.run(deadline=_PAST)
    _record_protocol_in_the_head(cloud, recorded)
    before = cloud.state_item()

    preview = settle.settle_run(cloud.target(), _CLOUD_RID, clock=_fixed_clock(_NOW), dry_run=True)
    assert typed(_fields(preview)) == typed(_result(_WOULD, Reason.PAST_DEADLINE, DefinitionRead.READABLE, run_id=_CLOUD_RID,
                                                      deadline=_PAST))
    assert (typed(cloud.state_item()), _report_keys(cloud)) == (typed(before), [])

    r = settle.settle_run(cloud.target(), _CLOUD_RID, clock=_fixed_clock(_NOW, _NOW), dry_run=False)
    assert typed(_fields(r)) == typed(_result(_SETTLED, Reason.PAST_DEADLINE, DefinitionRead.READABLE, run_id=_CLOUD_RID,
                                                deadline=_PAST, report_written=True))
    assert typed(cloud.writer.load_run_state(_CLOUD_RID)) == typed(_OVERDUE_CLOUD_STATE)


@pytest.mark.parametrize("recorded", [1, 3], ids=["lower", "higher"])
def test_a_worker_protocol_other_than_this_cli_one_leaves_a_cloud_run_within_the_overdue_time_untouched(cloud, recorded):
    """运行定义记下比本方（2）小的 1 或大的 3、已过期限而还没过期限加 300 秒的云端 run：处置不比协议版本，照常按期限判定（ADR 0054
    决策八），预览与实际处置都给 skipped、within_deadline，期限读得出、是记下的那一个，其余字段为 None；不写，运行态条目不变、报告前缀下
    没有对象。结果与条目都按值连同类型比（`typed`）。"""
    cloud.run(deadline=_WITHIN)
    _record_protocol_in_the_head(cloud, recorded)
    before = cloud.state_item()
    for dry_run in (True, False):
        r = settle.settle_run(cloud.target(), _CLOUD_RID, clock=_fixed_clock(_NOW), dry_run=dry_run)
        assert typed(_fields(r)) == typed(_result(_SKIPPED, Reason.WITHIN_DEADLINE, DefinitionRead.READABLE, run_id=_CLOUD_RID,
                                                    deadline=_WITHIN)), dry_run
        assert typed(cloud.state_item()) == typed(before), dry_run
    listed = cloud.s3.list_objects_v2(Bucket="gherkai-artifacts", Prefix="reports/")
    assert [o["Key"] for o in listed.get("Contents", [])] == []


# 本机两个 job 的 run（a 执行中、b 没有启动）在锁空闲时由处置结束之后读回的整份运行态：run 与 a 记 aborted、b 记 skipped，说明取结束写
# 说明表里进程已退出的那一行（`_EXITED`），结束时刻是判定那一次的墙钟读数（_NOW）
_EXITED_STATE = RunState(
    run_id=_RID, status=Status.ABORTED, started_at="2026-11-21T10:00:00+00:00", ended_at="2026-11-21T12:00:00+00:00",
    high_water_mark=None, message=_EXITED["run"], claim_count=1,
    jobs={"a": JobState(scope_id="a", status=Status.ABORTED, session_id=None, claimed_at="2026-11-21T10:00:00+00:00",
                        result_id=None, message=_EXITED["aborted"]),
          "b": JobState(scope_id="b", status=Status.SKIPPED, session_id=None, claimed_at=None, result_id=None,
                        message=_EXITED["skipped"])})


def _manifest(path: Path) -> object:
    """报告目录里的 manifest.json（被测代码写下、末尾没有换行）读成的值。"""
    return json_doc(path.read_bytes().decode("utf-8"), end="")


def _record_protocol_in_the_run_meta(root: Path, value: int, run_id: str = _RID) -> None:
    """把本机 run 的 run_meta.json 记下的 worker 协议版本改成 value。"""
    path = root / run_id / "run_meta.json"
    d = json_doc(path.read_bytes().decode("utf-8"), end="").value
    d["worker_protocol_version"] = value
    path.write_text(json.dumps(d), encoding="utf-8")


@pytest.mark.parametrize("recorded", [1, 3], ids=["lower", "higher"])
def test_a_worker_protocol_other_than_this_cli_one_still_lets_a_local_run_be_settled_by_its_lock(tmp_path, lock_holder, recorded):
    """本机 run 的运行定义记下比本方（2）小的 1 或大的 3、执行它的进程已退出（生命期锁空闲）、期限远在之后：处置不比协议版本，照常按锁
    处置（ADR 0037 决策 7「运行定义记下 worker_protocol_version」、ADR 0054 决策八）。预览给 would_settle、advancer_exited，期限读得出、
    锁拿到了，其余字段为 None，run_state.json 逐字节不变、不生成报告；实际处置给 settled、advancer_exited，提交记录读得出，报告照常生成
    （report_written 为真，run 目录里有 index.html 与按这个 run 写的 manifest.json）；读回的运行态整份是执行进程已退出的那一份：run 与
    执行中的 a 记 aborted，没有启动的 b 记 skipped，说明取结束写说明表里进程已退出的那一行，结束时刻是判定那一次的墙钟读数。结果与读回
    的运行态都按值连同类型比（`typed`）。期望值照 ADR 0031 决定三「结束写」小节手写（`_EXITED`）。"""
    root = tmp_path / "reports"
    _make_run(root, lock_holder)
    _record_protocol_in_the_run_meta(root, recorded)
    lock_holder.close_all()
    before = _state_bytes(root)

    common = {"run_id": _RID, "deadline": _FAR, "lock": run_dir.LockState.ACQUIRED, "boundary": _inside(root)}

    preview = settle.settle_run(settle.local_target(root), _RID, clock=_fixed_clock(_NOW), dry_run=True)
    assert typed(_fields(preview)) == typed(_result(_WOULD, Reason.ADVANCER_EXITED, DefinitionRead.READABLE, **common))
    assert _state_bytes(root) == before
    assert not (root / _RID / "index.html").exists() and not (root / _RID / "manifest.json").exists()

    r = settle.settle_run(settle.local_target(root), _RID, clock=_fixed_clock(_NOW, _NOW), dry_run=False)
    assert typed(_fields(r)) == typed(_result(_SETTLED, Reason.ADVANCER_EXITED, DefinitionRead.READABLE, report_written=True,
                                                **common))
    assert (root / _RID / "index.html").is_file()
    assert _manifest(root / _RID / "manifest.json") == {
        "schema_version": 1, "run_id": _RID, "created_at": "2026-11-21T12:00:00+00:00", "report_index": []}
    assert typed(LocalRunStore(root).load_run_state(_RID)) == typed(_EXITED_STATE)


@pytest.mark.parametrize("how", ["deleted", "access-denied"])
def test_a_jobs_object_that_cannot_be_fetched_is_a_credentials_failure_that_may_mean_an_incomplete_record(cloud, how):
    """用户一侧取不到 jobs 对象（键已被删去，或得到拒绝访问）：读写记录失败、类别是凭证与权限、带「jobs 对象取不到」这一项；不当作这个
    名字下已没有 run、不当作期限读不出，记录不变（ADR 0030 决定六「jobs 对象取不到时」、ADR 0054 决策八「读写记录失败的类别」）。"""
    cloud.run()
    if how == "deleted":
        cloud.s3.delete_object(Bucket="gherkai-artifacts", Key=cloud.jobs_key())
    else:
        cloud.s3.get_object = _raising_once(cloud.s3.get_object, _client_error("AccessDenied", "GetObject"))
    before = cloud.state_item()
    got = outcome(settle.settle_run, cloud.target(), _CLOUD_RID, clock=_fixed_clock(_NOW), dry_run=False)
    error = _jobs_object_unreadable({"deleted": "对象不存在", "access-denied": "被拒绝访问"}[how])
    assert (_failure(got), cloud.state_item()) == (
        _failed(RecordFailure.CREDENTIALS, error, jobs_object_unavailable=True), before)


def test_a_throttled_jobs_object_fetch_is_classified_by_its_own_error_without_the_incomplete_record_hint(cloud):
    """取 jobs 对象时得到拒绝访问与「键不存在」之外的错误（S3 的限流）：按原错误归类为限流，不带「jobs 对象取不到」那一项。"""
    cloud.run()
    cloud.s3.get_object = _raising_once(cloud.s3.get_object, _client_error("SlowDown", "GetObject"))
    got = outcome(settle.settle_run, cloud.target(), _CLOUD_RID, clock=_fixed_clock(_NOW), dry_run=False)
    assert _failure(got) == _failed(
        RecordFailure.THROTTLED,
        _jobs_object_unreadable("An error occurred (SlowDown) when calling the GetObject operation: SlowDown"))


@pytest.mark.parametrize("how", ["deleted", "access-denied"])
def test_a_finished_run_whose_jobs_object_cannot_be_fetched_is_already_finished(cloud, how):
    """已结束的 run 取不到 jobs 对象（后端发现 jobs 对象缺失、以 error 变体结束它之后；或用户一侧没有列举权限、缺键得到拒绝访问）：读提交
    记录本身的失败只在要处置时作数，照常读运行态，已结束即 already_finished（definition 为 ACCESS_FAILED、期限读不出、原失败在
    definition_error 里），不抛读写记录失败、不写。"""
    from gherkai_core.run_status import DEFINITION_CONTRACT_REASON

    cloud.run()
    cloud.s3.delete_object(Bucket="gherkai-artifacts", Key=cloud.jobs_key())
    assert cloud.writer.end_run_as_error(_CLOUD_RID, DEFINITION_CONTRACT_REASON, ended_at="t") is True
    if how == "access-denied":
        cloud.s3.get_object = _raising_once(cloud.s3.get_object, _client_error("AccessDenied", "GetObject"))
    before = cloud.state_item()
    r = settle.settle_run(cloud.target(), _CLOUD_RID, clock=_fixed_clock(), dry_run=False)
    unreadable = _jobs_object_unreadable({"deleted": "对象不存在", "access-denied": "被拒绝访问"}[how])
    assert typed(_fields(r)) == typed(_result(_SKIPPED, Reason.ALREADY_FINISHED, DefinitionRead.ACCESS_FAILED, run_id=_CLOUD_RID,
                                              definition_error=Raised(settle.RecordAccessFailed, unreadable.message)))
    assert _failure(Raised.of(r.definition_error)) == _failed(RecordFailure.CREDENTIALS, unreadable, jobs_object_unavailable=True)
    assert cloud.state_item() == before


def test_a_definition_failure_is_still_raised_when_the_state_cannot_be_read_either(cloud):
    """读提交记录失败（jobs 对象已被删去）之后读运行态同样失败（被限流）：分不出 run 是否已结束，抛的是读提交记录的那个失败；运行态
    不存在时按这个名字下已没有 run 处理。"""
    cloud.run()
    cloud.s3.delete_object(Bucket="gherkai-artifacts", Key=cloud.jobs_key())
    cloud.table.get_item = _raising_once(cloud.table.get_item, _client_error("ThrottlingException"),
                                         when=lambda kw: kw["Key"]["item_type"] == "STATE")
    got = outcome(settle.settle_run, cloud.target(), _CLOUD_RID, clock=_fixed_clock(), dry_run=False)
    assert _failure(got) == _failed(RecordFailure.CREDENTIALS, _jobs_object_unreadable("对象不存在"),
                                    jobs_object_unavailable=True)
    cloud.table.delete_item(Key={"run_id": _CLOUD_RID, "item_type": "STATE"})
    got = outcome(settle.settle_run, cloud.target(), _CLOUD_RID, clock=_fixed_clock(), dry_run=False)
    assert (got, got.error.run_id) == (Raised(settle.RunGone, _CLOUD_RID), _CLOUD_RID)


def test_an_end_write_resent_by_the_sdk_after_it_took_effect_is_already_finished_without_a_report(cloud):
    """结束写第一次其实已经写成、客户端没有拿到响应，SDK 自动重发同一个条件写：重发被写入序号的条件挡下，adapter 重读到终态、返回未写成，
    处置按 run 已被别处结束给出 already_finished，这一方不生成报告。这是已接受的代价（ADR 0034 机制三「run 级状态只进不退」条④的
    「代价」），与推进器一侧同一口径：不凭重读到的结束时刻另认这次写是本方的。记录里是本次写下的内容，说明这次写确已生效。"""
    cloud.run()
    seen = _resend_applied_update(cloud.table.meta.client)
    r = settle.settle_run(cloud.target(), _CLOUD_RID, clock=_fixed_clock(_NOW), dry_run=False)
    assert seen == [("resent", 1)], "第一次结束写没有被重发，断言会空转"
    assert typed(_fields(r)) == typed(_result(_SKIPPED, Reason.ALREADY_FINISHED, DefinitionRead.READABLE, run_id=_CLOUD_RID,
                                              deadline=_PAST))
    assert typed(cloud.writer.load_run_state(_CLOUD_RID)) == typed(_OVERDUE_CLOUD_STATE)
    assert _report_keys(cloud) == []


def test_an_end_write_that_took_effect_then_was_throttled_on_every_resend_is_uncertain(cloud, monkeypatch):
    """结束写第一次已经生效，SDK 重发之后每一次都被限流，直到重试用尽：最后抛出的是带响应的限流错误，而写其实已经写成。读写记录失败的
    类别是限流，写成与否不确定（失败出在结束写这一步），不能凭最后一次尝试的结果说没有写成（ADR 0054 决策八「读写记录失败的类别」）。"""
    import time

    cloud.run()
    monkeypatch.setattr(time, "sleep", lambda s: None)  # SDK 重试之间的退避
    seen = _resend_applied_update(cloud.table.meta.client, then_throttle=True)
    got = outcome(settle.settle_run, cloud.target(), _CLOUD_RID, clock=_fixed_clock(_NOW), dry_run=False)
    # 重试的次数是 botocore 对 DynamoDB 的缺省（legacy 重试模式下 10 次尝试）：第一次尝试生效，SDK 随即重发；从这次重发起的九次尝试
    # 都被限流
    assert seen == [("resent", 1), *(("throttled", n) for n in range(1, 10))], "没有出现「生效、重发、限流到重试用尽」这一先后"
    assert _failure(got) == _failed(RecordFailure.THROTTLED, Raised(
        cloud.table.meta.client.exceptions.ThrottlingException,
        "An error occurred (ThrottlingException) when calling the UpdateItem operation (reached max retries: 9): "
        "Rate of requests exceeds the allowed throughput."), write_uncertain=True)
    assert typed(cloud.writer.load_run_state(_CLOUD_RID)) == typed(_OVERDUE_CLOUD_STATE)


def test_a_botocore_error_that_is_a_value_error_is_a_record_failure_not_a_malformed_definition(cloud):
    """读提交记录时得到继承 ValueError 的 botocore 异常（这里是 UnknownEndpointError）：是读取本身的失败，不归为定义违约、不当作期限
    读不出（ADR 0054 决策六）。"""
    from botocore.exceptions import UnknownEndpointError

    cloud.run()
    assert issubclass(UnknownEndpointError, ValueError)
    cloud.table.get_item = _raising_once(cloud.table.get_item, UnknownEndpointError(service_name="dynamodb", region_name="x"),
                                         when=lambda kw: kw["Key"]["item_type"] == "META")
    got = outcome(settle.settle_run, cloud.target(), _CLOUD_RID, clock=_fixed_clock(_NOW), dry_run=False)
    assert _failure(got) == _failed(RecordFailure.OTHER,
                                    Raised(UnknownEndpointError, "Unable to construct an endpoint for dynamodb in region x"))


def _aws_error(name: str, op: str = "UpdateItem"):
    from botocore import exceptions as bx

    return {"read-timeout": lambda: bx.ReadTimeoutError(endpoint_url="https://dynamodb"),
            "connection-closed": lambda: bx.ConnectionClosedError(endpoint_url="https://dynamodb"),
            "cannot-connect": lambda: bx.EndpointConnectionError(endpoint_url="https://dynamodb"),
            "credential-refresh": lambda: bx.CredentialRetrievalError(provider="sso", error_msg="expired"),
            "throttled": lambda: _client_error("ProvisionedThroughputExceededException", op),
            "denied": lambda: _client_error("AccessDeniedException", op),
            "no-credentials": lambda: bx.NoCredentialsError(),
            "invalid-parameter": lambda: bx.ParamValidationError(report="bad"),
            "missing-table": lambda: _client_error("ResourceNotFoundException", op),
            "internal": lambda: _client_error("InternalServerError", op)}[name]()


def _aws_error_raised(name: str, op: str = "UpdateItem") -> Raised:
    """`_aws_error(name, op)` 做出的那个异常的确切类型与整句。"""
    from botocore import exceptions as bx
    from botocore.exceptions import ClientError

    codes = {"throttled": "ProvisionedThroughputExceededException", "denied": "AccessDeniedException",
             "missing-table": "ResourceNotFoundException", "internal": "InternalServerError"}
    if name in codes:
        return Raised(ClientError, f"An error occurred ({codes[name]}) when calling the {op} operation: {codes[name]}")
    return {"read-timeout": Raised(bx.ReadTimeoutError, 'Read timeout on endpoint URL: "https://dynamodb"'),
            "connection-closed": Raised(bx.ConnectionClosedError, 'Connection was closed before we received a valid response from '
                                                                  'endpoint URL: "https://dynamodb".'),
            "cannot-connect": Raised(bx.EndpointConnectionError, 'Could not connect to the endpoint URL: "https://dynamodb"'),
            "credential-refresh": Raised(bx.CredentialRetrievalError, "Error when retrieving credentials from sso: expired"),
            "no-credentials": Raised(bx.NoCredentialsError, "Unable to locate credentials"),
            "invalid-parameter": Raised(bx.ParamValidationError, "Parameter validation failed:\nbad")}[name]


def _permission_denied(path: Path) -> Raised:
    """打开 path 没有权限时的 PermissionError：错误号的说明取本平台的。"""
    return Raised(PermissionError, f"[Errno {errno.EACCES}] {os.strerror(errno.EACCES)}: {str(path)!r}")


_CATEGORY = {"read-timeout": RecordFailure.OTHER, "connection-closed": RecordFailure.OTHER, "cannot-connect": RecordFailure.OTHER,
             "credential-refresh": RecordFailure.CREDENTIALS, "throttled": RecordFailure.THROTTLED,
             "denied": RecordFailure.CREDENTIALS, "no-credentials": RecordFailure.CREDENTIALS,
             "invalid-parameter": RecordFailure.OTHER, "missing-table": RecordFailure.RESOURCE_MISSING,
             "internal": RecordFailure.OTHER}


@pytest.mark.parametrize("error", list(_CATEGORY))
def test_any_failure_of_the_end_write_itself_is_uncertain(cloud, error):
    """结束写的条件写失败，不论类别、不论有没有收到响应、是不是在发出请求之前就失败：写成与否不确定（ADR 0054 决策八「读写记录失败的
    类别」：SDK 会自动重发，最后抛出的异常不代表此前每一次尝试的结果，判据只看失败是不是出在结束写这一步）。记录没有被改动（替身在发出之前
    就抛出），类别照原错误归类。"""
    cloud.run()
    before = cloud.state_item()
    cloud.table.update_item = _raising_once(cloud.table.update_item, _aws_error(error))
    got = outcome(settle.settle_run, cloud.target(), _CLOUD_RID, clock=_fixed_clock(_NOW), dry_run=False)
    assert (_failure(got), cloud.state_item()) == (
        _failed(_CATEGORY[error], _aws_error_raised(error), write_uncertain=True), before)


def test_an_end_write_contended_until_its_retries_run_out_is_uncertain(cloud, monkeypatch):
    """结束写的条件写每一次都被读与写之间落下的别的写挡下（每次 UpdateItem 之前插进一次使写入序号加一的写），重读再算的次数用尽：类别是
    写入竞争，写成与否同样不确定。"""
    import time

    from gherkai_core.adapters.run_store.ddb import RunStateWriteContended
    from gherkai_core.serialize import WRITE_SEQ_KEY

    cloud.run()
    real_update = cloud.table.update_item

    def update_item(**kw):
        real_update(Key={"run_id": _CLOUD_RID, "item_type": "STATE"}, UpdateExpression="ADD #ws :one",
                    ExpressionAttributeNames={"#ws": WRITE_SEQ_KEY}, ExpressionAttributeValues={":one": 1})
        return real_update(**kw)

    cloud.table.update_item = update_item
    monkeypatch.setattr(time, "sleep", lambda s: None)  # adapter 重读之前的退避
    got = outcome(settle.settle_run, cloud.target(), _CLOUD_RID, clock=_fixed_clock(_NOW), dry_run=False)
    assert _failure(got) == _failed(RecordFailure.CONTENDED, Raised(
        RunStateWriteContended, f"写入运行状态表 gherkai-runs 里 run {_CLOUD_RID} 的状态时，连续 11 次都有同时进行的其他写入先落下，"
                                "这次没有写成；请稍后重试。"), write_uncertain=True)
    assert typed(cloud.writer.load_run_state(_CLOUD_RID)) == typed(_RUNNING_CLOUD_STATE)


@pytest.mark.parametrize("where", ["read-inside-the-end-write", "reread-after-it-was-not-written"])
def test_a_read_failure_within_the_end_write_step_is_uncertain(cloud, monkeypatch, where):
    """结束写这一步里的读同样算在这一步之内，不按它是读还是写细分：adapter 在条件写之前读运行态的那一次（第 2 次读 STATE，第 1 次是
    处置读运行态那一步），与结束写写不成之后分辨原因的那一次重读（另一方先在条件写之前结束了它；第 4 次读 STATE：处置、adapter 写之前、
    adapter 被条件挡下之后、处置分辨原因）。两者被限流都是写成与否不确定。"""
    import time

    import boto3

    from gherkai_core.adapters.run_store.ddb import DynamoDBRunStore

    cloud.run()
    if where == "reread-after-it-was-not-written":
        # 另一方用自己的句柄写，它的读不计入下面对 STATE 的计数
        rival = DynamoDBRunStore(boto3.resource("dynamodb", region_name="us-east-1").Table("gherkai-runs"))
        real_update = cloud.table.update_item

        def update_item(**kw):
            cloud.table.update_item = real_update
            assert rival.end_run(_CLOUD_RID, RUN_ENDINGS["settle-advancer-exited"], ended_at="elsewhere") is True
            return real_update(**kw)

        cloud.table.update_item = update_item
    monkeypatch.setattr(time, "sleep", lambda s: None)
    nth = 2 if where == "read-inside-the-end-write" else 4
    cloud.table.get_item = _raising_once(cloud.table.get_item, _aws_error("throttled", "GetItem"), when=_is_state, nth=nth)
    got = outcome(settle.settle_run, cloud.target(), _CLOUD_RID, clock=_fixed_clock(_NOW), dry_run=False)
    assert _failure(got) == _failed(RecordFailure.THROTTLED, _aws_error_raised("throttled", "GetItem"), write_uncertain=True)


@pytest.mark.parametrize("step, error", [
    ("head", "denied"), ("head", "throttled"), ("head", "read-timeout"),
    ("jobs-object", "denied"), ("jobs-object", "internal"),
    ("state", "throttled"), ("state", "read-timeout"), ("state", "missing-table"),
])
def test_a_failure_before_the_end_write_leaves_the_record_unchanged_and_certain(cloud, step, error):
    """失败出在结束写之前的各步（读提交记录的头、取 jobs 对象、读运行态，都只读）：写成与否没有不确定，这个 run 没有被本次处置改动。"""
    cloud.run()
    before = cloud.state_item()
    if step == "jobs-object":
        cloud.s3.get_object = _raising_once(cloud.s3.get_object, _aws_error(error, "GetObject"))
    else:
        when = (lambda kw: kw["Key"]["item_type"] == "META") if step == "head" else _is_state
        cloud.table.get_item = _raising_once(cloud.table.get_item, _aws_error(error, "GetItem"), when=when)
    got = outcome(settle.settle_run, cloud.target(), _CLOUD_RID, clock=_fixed_clock(), dry_run=False)
    if step == "jobs-object":
        raised = _jobs_object_unreadable(_aws_error_raised(error, "GetObject").message)
    else:
        raised = _aws_error_raised(error, "GetItem")
    assert (_failure(got), cloud.state_item()) == (_failed(_CATEGORY[error], raised), before)


def test_a_run_ended_elsewhere_between_the_read_and_the_cloud_end_write_is_already_finished(cloud):
    """读运行态之后、结束写的条件写之前，另一方先结束了它（在条件写发出之前插进另一方的结束写）：条件写被写入序号挡下，重读到已结束即
    already_finished，记录是先写成的那一方的，这一方不生成报告。"""
    cloud.run()
    real_update = cloud.table.update_item
    interposed: list = []

    def update_item(**kw):
        if not interposed:
            interposed.append(True)
            assert cloud.writer.end_run(_CLOUD_RID, RUN_ENDINGS["settle-advancer-exited"], ended_at="elsewhere") is True
        return real_update(**kw)

    cloud.table.update_item = update_item
    r = settle.settle_run(cloud.target(), _CLOUD_RID, clock=_fixed_clock(_NOW), dry_run=False)
    assert typed(_fields(r)) == typed(_result(_SKIPPED, Reason.ALREADY_FINISHED, DefinitionRead.READABLE, run_id=_CLOUD_RID,
                                              deadline=_PAST))
    # 记录是另一方的结束写写下的：进程已退出的那一行，结束时刻是它给的
    assert typed(cloud.writer.load_run_state(_CLOUD_RID)) == typed(RunState(
        run_id=_CLOUD_RID, status=Status.ABORTED, started_at="t0", ended_at="elsewhere", high_water_mark=None,
        message=_EXITED["run"], claim_count=1,
        jobs={"a": JobState(scope_id="a", status=Status.ABORTED, session_id=None, claimed_at="2026-11-21T12:00:00+00:00",
                            result_id=None, message=_EXITED["aborted"]),
              "b": JobState(scope_id="b", status=Status.SKIPPED, session_id=None, claimed_at=None, result_id=None,
                            message=_EXITED["skipped"])}))
    assert _report_keys(cloud) == []


def test_a_report_that_cannot_be_read_or_written_on_the_cloud_is_an_access_failure(cloud):
    """云端处置写成之后写报告得到拒绝访问：处置照样写成，报告没有生成、类别是读写失败并带上原错误（与 explain 对同一情形的说法一样指向
    产物桶里对象的读写权限），不是「别的异常」（ADR 0054 决策七「报告」）。"""
    from botocore.exceptions import ClientError

    cloud.run()
    cloud.s3.put_object = _raising_once(cloud.s3.put_object, _client_error("AccessDenied", "PutObject"),
                                        when=lambda kw: kw["Key"].startswith("reports/"))
    r = settle.settle_run(cloud.target(), _CLOUD_RID, clock=_fixed_clock(_NOW, _NOW), dry_run=False)
    assert typed(_fields(r)) == typed(_result(
        _SETTLED, Reason.PAST_DEADLINE, DefinitionRead.READABLE, run_id=_CLOUD_RID, deadline=_PAST, report_written=False,
        report_missing={"kind": ReportMissing.ACCESS_FAILED,
                        "detail": "读写这个 run 的判定明细或报告失败，需要产物桶里这些对象的读写权限："
                                  "An error occurred (AccessDenied) when calling the PutObject operation: AccessDenied",
                        "error": Raised(ClientError, "An error occurred (AccessDenied) when calling the PutObject operation: AccessDenied")}))
    assert typed(cloud.writer.load_run_state(_CLOUD_RID)) == typed(_OVERDUE_CLOUD_STATE)


def test_the_cloud_target_lists_only_when_asked_and_checks_the_index_first(cloud):
    """`cloud_target(listing=True)` 装配时先过索引就绪检查、之后能列举；不带它的目标调列举即报装配缺失（ADR 0054 决策八「settle-runs」
    一条）。索引缺失时装配即抛 `RunListIndexUnavailable`、不列举。"""
    cloud.run("20261121T120001Z-000001", deadline=_FAR)
    cloud.run("20261121T120002Z-000002")
    assert settle.unfinished_run_ids(cloud.target(listing=True)) == ["20261121T120002Z-000002", "20261121T120001Z-000001"]
    assert outcome(cloud.target().run_store.list_runs, [Status.PENDING], limit=None) == Raised(
        RuntimeError, "本进程的 RunStore 没有配置列举 run 用的索引名，列不出 run（配置缺失：起 RunStore 的地方须注入 list_index_name）")

    real_describe = cloud.table.meta.client.describe_table

    def without_index(**kw):
        desc = real_describe(**kw)
        desc["Table"].pop("GlobalSecondaryIndexes", None)
        return desc

    cloud.table.meta.client.describe_table = without_index
    assert outcome(cloud.target, listing=True) == Raised(
        compose.RunListIndexUnavailable, "runs 表 gherkai-runs 的索引 status_group-run_id-index 不能查询（不存在）")


class _ListedStore:
    """列举时给出指定行的 RunStore 替身（只有 list_runs）：云端的状态分组索引是最终一致的，读回的状态可能已是终态。"""

    def __init__(self, rows=None, error=None) -> None:
        self.rows, self.error = rows or [], error

    def list_runs(self, statuses, *, limit):
        if self.error is not None:
            raise self.error
        return self.rows


def test_the_runs_to_settle_leave_out_listed_runs_that_read_back_finished():
    """范围按列举项读回的 run 级状态定：经未结束的分组列出、读回已结束的行（索引滞后）不在要处置的 run 里，显示不了的也一样；读回未结束
    的（显示得了与否都一样）与 run 级状态读不出的照常在其中，次序照列举的次序。"""
    from gherkai_core.model import RunListing, RunState

    def row(run_id, status, *, displayable=True):
        state = RunState(run_id=run_id, status=status, jobs={}) if status is not None and displayable else None
        return RunListing(run_id=run_id, status=status, state=state, detached=None, header=None, deadline_at=None)

    rows = [row("r6", Status.RUNNING, displayable=False), row("r5", Status.PASSED, displayable=False),
            row("r4", Status.RUNNING), row("r3", Status.PASSED), row("r2", None), row("r1", Status.PENDING),
            row("r0", Status.ABORTED)]
    target = settle.SettleTarget(run_store=_ListedStore(rows), result_store=None, report_store=None, run_dirs=None)
    assert settle.unfinished_run_ids(target) == ["r6", "r4", "r2", "r1"]


@pytest.mark.parametrize("backend", ["local", "cloud"])
def test_the_runs_to_settle_are_scoped_by_the_run_status_on_both_backends(request, tmp_path, lock_holder, backend):
    """同一对不合约定的样本两端同一结果：run 级状态是 passed 而某个 job 的状态坏了的不在范围之内（已结束的 run 没有可处置的）；run 级
    状态坏了的没有状态可归，在范围之内（云端这一条仍在 live 分组里，找得到）。可读、未结束的照常在其中。云端另有一条 run 级状态读不出、
    状态分组是终态值的：范围只经 live 分组找，它不在其中（ADR 0041 决策七「不合约定的记录」④）。"""
    open_id, ended_id, stateless_id = "20261121T120001Z-000001", "20261121T120002Z-000002", "20261121T120003Z-000003"
    if backend == "local":
        root = tmp_path / "reports"
        for run_id in (open_id, ended_id, stateless_id):
            _make_run(root, lock_holder, run_id=run_id)

        def corrupt(run_id, **attrs):
            path = root / run_id / "run_state.json"
            d = json_doc(path.read_bytes().decode("utf-8"), end="").value
            if "job_status" in attrs:
                d["jobs"][0]["status"] = attrs.pop("job_status")
            path.write_text(json.dumps({**d, **attrs}), encoding="utf-8")
        target = settle.local_target(root)
    else:
        cloud = request.getfixturevalue("cloud")
        for run_id in (open_id, ended_id, stateless_id):
            cloud.run(run_id)

        def corrupt(run_id, **attrs):
            item = cloud.state_item(run_id)
            if "job_status" in attrs:
                item["jobs"]["a"]["status"] = attrs.pop("job_status")
            cloud.table.put_item(Item={**item, **attrs})  # 状态分组照旧是 live
        target = cloud.target(listing=True)
    corrupt(ended_id, status="passed", job_status="queued")
    corrupt(stateless_id, status="paused")
    if backend == "cloud":
        grouped_id = "20261121T120004Z-000004"
        cloud.run(grouped_id)
        cloud.table.put_item(Item={**cloud.state_item(grouped_id), "status": "cancelled", "status_group": "aborted"})
    # 云端那一条状态分组是终态值的不在其中
    assert settle.unfinished_run_ids(target) == [stateless_id, open_id]
    # 给出 run 标识时同一条判断（ADR 0054 决策八「处置的次序」）：不在范围里的那一条给出 already_finished，在范围里的读不出的给出 unreadable
    deadline = _FAR if backend == "local" else _PAST
    given = {rid: typed(_fields(settle.settle_run(target, rid, clock=_fixed_clock(), dry_run=True))) for rid in (ended_id, stateless_id)}
    assert given == {
        ended_id: typed(_result(_SKIPPED, Reason.ALREADY_FINISHED, DefinitionRead.READABLE, run_id=ended_id, deadline=deadline)),
        stateless_id: typed(_result(_SKIPPED, Reason.UNREADABLE, DefinitionRead.READABLE, run_id=stateless_id, deadline=deadline,
                                    state_error=Raised(CommonPartUnreadable, "run 级状态缺失或不是认得的状态值")))}


# ---------- 给出 run 标识的处置读一次运行态，先按 run 级状态判断是否已结束（ADR 0054 决策六末条、决策八「处置的次序」）----------
# 两个后端对同一组不合约定的样本：本机用真实的 run_state.json，云端用 moto 表里的 STATE 条目（状态分组照旧）。处置对记录的读写取整份
# 记录：本机是报告目录之下的每一次文件操作（`file_ops`），云端是经 botocore 发出的每一个请求（`aws_requests`）。

# 处置读一次提交记录、一次运行态，别的都不碰时两个后端的整份记录：本机是对这两个文件各一次只读的打开（没有打开 run 目录），云端是读提交
# 记录的头、取 jobs 对象与读 STATE 各一次（没有写）
_READ_ONCE = {
    "local": [FileOp("open", f"{_RID}/run_meta.json", "O_RDONLY"), FileOp("open", f"{_RID}/run_state.json", "O_RDONLY")],
    "cloud": [AwsRequest("dynamodb", "GetItem", {"TableName": "gherkai-runs", "Key": {"run_id": _RID, "item_type": "META"},
                                                 "ConsistentRead": True}),
              AwsRequest("s3", "GetObject", {"Bucket": "gherkai-artifacts", "Key": f"definitions/{_RID}/{_JOBS_SEGMENT}.json"}),
              AwsRequest("dynamodb", "GetItem", {"TableName": "gherkai-runs", "Key": {"run_id": _RID, "item_type": "STATE"},
                                                 "ConsistentRead": True})]}


# 对已有记录的改动：run 级状态之外的部分坏了（每项是 (本机的改法, 云端的改法)，作用于解析出的原始记录）
_REST_DAMAGE = {
    "job-status-unknown": (lambda d: d["jobs"][0].update(status="queued"), lambda d: d["jobs"]["a"].update(status="queued")),
    "without-jobs": (lambda d: d.pop("jobs"), lambda d: d.pop("jobs")),
    "jobs-not-a-container": (lambda d: d.update(jobs="坏了"), lambda d: d.update(jobs="坏了")),
    "claim-count-not-an-integer": (lambda d: d.update(claim_count="many"), lambda d: d.update(claim_count="many")),
}


def _damaged_run(request, tmp_path, lock_holder, monkeypatch, backend: str, damage: str, *, finished: bool):
    """建一个两个 job 的 run（a 认领成 running），finished 为真时先以结束写结束它，再按 damage 改坏 run 级状态之外的部分。返回
    (处置目标, 读写记录, 取记录现状的函数)：读写记录按后端取（见上），从布置完成之后开始、随读写增长，用例在处置之前清掉此前记下的部分，
    在做别的读写之前取下处置的那一段（云端取记录现状的那一次读同样记进去）。"""
    if backend == "local":
        root = tmp_path / "reports"
        store = _make_run(root, lock_holder)
        if finished:
            assert store.end_run(_RID, RUN_ENDINGS["settle-past-deadline"], ended_at="t") is True
        path = root / _RID / "run_state.json"
        d = json_doc(path.read_bytes().decode("utf-8"), end="").value
        _REST_DAMAGE[damage][0](d)
        path.write_text(json.dumps(d), encoding="utf-8")
        local = settle.local_target(root)
        recording = contextlib.ExitStack()
        request.addfinalizer(recording.close)
        ops = recording.enter_context(file_ops(root))
        dirs = _InterposedDirs(local.run_dirs)

        def snapshot():  # 快照自己的读取不进 file_ops 的记录
            return tree(path)["."], dirs.probed
        return replace(local, run_dirs=dirs), ops, snapshot
    cloud = request.getfixturevalue("cloud")
    cloud.run(_RID, deadline=_PAST)
    if finished:
        assert cloud.writer.end_run(_RID, RUN_ENDINGS["settle-past-deadline"], ended_at="t") is True
    item = cloud.state_item(_RID)
    _REST_DAMAGE[damage][1](item)
    cloud.table.put_item(Item=item)
    requests = aws_requests(monkeypatch)

    def snapshot():
        return cloud.table.get_item(Key={"run_id": _RID, "item_type": "STATE"}, ConsistentRead=True)["Item"]

    return cloud.target(), requests, snapshot


@pytest.mark.parametrize("backend", ["local", "cloud"])
@pytest.mark.parametrize("damage", list(_REST_DAMAGE))
def test_a_finished_run_whose_rest_cannot_be_parsed_is_already_finished_after_one_state_read(request, tmp_path, monkeypatch,
                                                                                             lock_holder, backend, damage):
    """run 级状态已是终态、其余部分按本格式解析不了：给出 run 标识的处置给出 already_finished（带与不带 dry_run 都一样），不解析其余部分、
    不打开 run 目录、不读墙钟、不写；每次处置只读一次提交记录、一次运行态（读写记录整份比）。"""
    target, accesses, snapshot = _damaged_run(request, tmp_path, lock_holder, monkeypatch, backend, damage, finished=True)
    before = snapshot()
    for dry_run in (True, False):
        accesses.clear()
        r = settle.settle_run(target, _RID, clock=_fixed_clock(), dry_run=dry_run)
        assert (typed(_fields(r)), list(accesses)) == (typed(_result(
            _SKIPPED, Reason.ALREADY_FINISHED, DefinitionRead.READABLE, run_id=_RID,
            deadline=_FAR if backend == "local" else _PAST)), _READ_ONCE[backend]), dry_run
    assert snapshot() == before


@pytest.mark.parametrize("backend", ["local", "cloud"])
@pytest.mark.parametrize("damage", ["job-status-unknown", "claim-count-not-an-integer"])
def test_an_unfinished_run_whose_rest_cannot_be_parsed_stays_unreadable_after_one_state_read(request, tmp_path, monkeypatch,
                                                                                            lock_holder, backend, damage):
    """run 未结束而其余部分解析不了（公共部分读不出的 job 状态，与公共部分读得出、按本格式读不出的认领计数）：照旧给出 unreadable，
    原异常与读完整运行态时抛出的相同；不打开 run 目录、不写，只读一次提交记录、一次运行态（读写记录整份比）。"""
    target, accesses, snapshot = _damaged_run(request, tmp_path, lock_holder, monkeypatch, backend, damage, finished=False)
    before = snapshot()
    accesses.clear()
    r = settle.settle_run(target, _RID, clock=_fixed_clock(), dry_run=False)
    accessed = list(accesses)
    state_error = {"job-status-unknown": Raised(CommonPartUnreadable, "某个 job 的状态缺失或不是认得的状态值"),
                   "claim-count-not-an-integer": Raised(ValueError, "运行态的 claim_count 须为整数")}[damage]
    assert (typed(_fields(r)), accessed) == (typed(_result(
        _SKIPPED, Reason.UNREADABLE, DefinitionRead.READABLE, run_id=_RID, deadline=_FAR if backend == "local" else _PAST,
        state_error=state_error)), _READ_ONCE[backend])
    assert outcome(target.run_store.load_run_state, _RID) == state_error
    assert snapshot() == before


def _definition_unreadable(request, tmp_path, backend: str):
    """让提交记录读不了（读取本身失败）：本机把 run_meta.json 的读权限去掉，云端删去 jobs 对象。返回恢复的函数。"""
    if backend == "local":
        meta_file = tmp_path / "reports" / _RID / "run_meta.json"
        meta_file.chmod(0o000)
        return lambda: meta_file.chmod(0o644)
    cloud = request.getfixturevalue("cloud")
    cloud.s3.delete_object(Bucket="gherkai-artifacts", Key=cloud.jobs_key(_RID))
    return lambda: None


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root 不受文件权限限制")
@pytest.mark.parametrize("backend", ["local", "cloud"])
@pytest.mark.parametrize("finished", [True, False], ids=["finished", "unfinished"])
def test_a_definition_read_failure_then_a_damaged_state_is_decided_by_the_run_status(request, tmp_path, monkeypatch, lock_holder,
                                                                                    backend, finished):
    """读提交记录本身失败之后照常读运行态（ADR 0054 决策八「处置的次序」）：run 级状态已是终态而其余部分解析不了的给出 already_finished
    （definition 为 ACCESS_FAILED），未结束而读不出的抛读提交记录的那个失败；都只试读一次提交记录、读一次运行态，不写（读写记录整份比）。"""
    target, accesses, snapshot = _damaged_run(request, tmp_path, lock_holder, monkeypatch, backend, "job-status-unknown",
                                              finished=finished)
    before = snapshot()
    restore = _definition_unreadable(request, tmp_path, backend)
    accesses.clear()  # 让提交记录读不了的那几步不算
    try:
        if backend == "local":
            expected = _failed(RecordFailure.CREDENTIALS, _permission_denied(tmp_path / "reports" / _RID / "run_meta.json"),
                               run_id=_RID)
        else:
            expected = _failed(RecordFailure.CREDENTIALS, _jobs_object_unreadable("对象不存在", _RID),
                               run_id=_RID, jobs_object_unavailable=True)
        if finished:
            r = settle.settle_run(target, _RID, clock=_fixed_clock(), dry_run=False)
            accessed = list(accesses)
            assert typed(_fields(r)) == typed(_result(_SKIPPED, Reason.ALREADY_FINISHED, DefinitionRead.ACCESS_FAILED, run_id=_RID,
                                                      definition_error=expected["raised"]))
            assert _failure(Raised.of(r.definition_error)) == expected
        else:
            got = outcome(settle.settle_run, target, _RID, clock=_fixed_clock(), dry_run=False)
            accessed = list(accesses)
            assert _failure(got) == expected
    finally:
        restore()
    assert (accessed, snapshot()) == (_READ_ONCE[backend], before)


def test_a_listing_that_cannot_be_read_in_full_is_a_record_failure():
    """列举时批量读回重试耗尽（`RunListingIncomplete`）与表不存在（ResourceNotFoundException）：包成读写记录失败，各是列举没有读完与
    表或索引不存在，不带 run 标识。"""
    from gherkai_core.adapters.run_store.ddb import RunListingIncomplete

    from botocore.exceptions import ClientError

    for error, category, raised in (
            (RunListingIncomplete("gherkai-runs", 3, 5), RecordFailure.LISTING_INCOMPLETE,
             Raised(RunListingIncomplete, "读取运行状态表 gherkai-runs 时重试 5 次后仍有 3 个 run 没有读回（通常是读取被限流），"
                                          "为免给出缺行的清单，这次没有列出；请稍后重试。")),
            (_client_error("ResourceNotFoundException", "Query"), RecordFailure.RESOURCE_MISSING,
             Raised(ClientError, "An error occurred (ResourceNotFoundException) when calling the Query operation: "
                                 "ResourceNotFoundException"))):
        target = settle.SettleTarget(run_store=_ListedStore(error=error), result_store=None, report_store=None, run_dirs=None)
        got = outcome(settle.unfinished_run_ids, target)
        assert (_failure(got), got.error.error is error) == (_failed(category, raised, run_id=None), True)


def _record_errors():
    """读写记录本身的各种错误与期望的类别（ADR 0054 决策八「读写记录失败的类别」，期望照 ADR 手写）。"""
    from botocore import exceptions as bx

    from gherkai_core.adapters.run_store.ddb import RunListingIncomplete, RunStateWriteContended

    return [
        (PermissionError(errno.EACCES, "denied"), RecordFailure.CREDENTIALS),
        (OSError(errno.EIO, "io"), RecordFailure.OTHER),
        (_client_error("AccessDeniedException"), RecordFailure.CREDENTIALS),
        (_client_error("AccessDenied", "GetObject"), RecordFailure.CREDENTIALS),
        (_client_error("UnrecognizedClientException"), RecordFailure.CREDENTIALS),
        (_client_error("ExpiredTokenException"), RecordFailure.CREDENTIALS),
        (_client_error("ExpiredToken", "GetObject"), RecordFailure.CREDENTIALS),
        (bx.NoCredentialsError(), RecordFailure.CREDENTIALS),
        (RunStateWriteContended("gherkai-runs", "r", 11), RecordFailure.CONTENDED),
        (_client_error("ThrottlingException"), RecordFailure.THROTTLED),
        (_client_error("ProvisionedThroughputExceededException"), RecordFailure.THROTTLED),
        (_client_error("RequestLimitExceeded"), RecordFailure.THROTTLED),
        (RunListingIncomplete("gherkai-runs", 1, 5), RecordFailure.LISTING_INCOMPLETE),
        (_client_error("ResourceNotFoundException"), RecordFailure.RESOURCE_MISSING),
        (bx.EndpointConnectionError(endpoint_url="https://x"), RecordFailure.OTHER),
        (bx.ReadTimeoutError(endpoint_url="https://x"), RecordFailure.OTHER),
        (_client_error("InternalServerError"), RecordFailure.OTHER),
    ]


@pytest.mark.parametrize("error, category", _record_errors(), ids=lambda v: type(v).__name__ if isinstance(v, Exception) else v.value)
def test_each_record_error_maps_to_its_category(error, category):
    """读写记录本身的错误包成读写记录失败（`_failure` 的形态整份比）：整句即原错误的整句，带它的类别与原错误（同一个对象），不带「jobs
    对象取不到」；不是结束写这一步时写成与否是确定的，是结束写这一步时一律不确定、不随类别变。包的时候没有抛出，所以没有起因。"""
    expected = {"raised": Raised(settle.RecordAccessFailed, str(error)), "category": category, "run_id": "r",
                "jobs_object_unavailable": False, "write_uncertain": False, "error": Raised.of(error), "caused_by_the_error": False}
    failure = settle.record_access_failure(error, run_id="r")
    ending = settle.record_access_failure(error, run_id="r", ending=True)
    assert (_failure(Raised.of(failure)), failure.error is error, _failure(Raised.of(ending)), ending.error is error) == (
        expected, True, {**expected, "write_uncertain": True}, True)


@pytest.mark.parametrize("error", [ValueError("内容坏了"), KeyError("jobs"), RuntimeError("装配缺失")])
def test_errors_that_are_not_record_access_are_left_to_the_caller(error):
    assert settle.record_access_failure(error) is None


# ---------- 这个名字下已没有 run：读运行态之后任一步遇到「不存在」（ADR 0054 决策八「处置的次序」）----------


class _InterposedDirs:
    """包在真实的本机 run 目录入口外面：试拿之前（before）或真实试拿已打开 run 目录之后（inside）对文件系统做一次真实的改动。"""

    def __init__(self, real, *, before=None, inside=None) -> None:
        self._real, self._before, self._inside = real, before, inside
        self.probed = 0

    @contextmanager
    def probe_run_dir(self, run_id):
        self.probed += 1
        if self._before:
            self._before()
        with self._real.probe_run_dir(run_id) as probe:
            if self._inside:
                self._inside()
            yield probe

    def staging_names(self):
        return self._real.staging_names()

    def sweep_staging_dir(self, name, *, dry_run):
        return self._real.sweep_staging_dir(name, dry_run=dry_run)


def _replace_with_file(path: Path) -> None:
    shutil.rmtree(path)
    path.write_text("不是目录", encoding="utf-8")


@pytest.mark.parametrize("when", ["before-probe", "after-probe", "replaced-by-a-file-after-probe"])
def test_a_run_dir_removed_after_the_state_was_read_is_gone(tmp_path, lock_holder, when):
    """run 目录在读运行态之后被删去（打开 run 目录时已不在；或打开之后、结束写之前被删去、被换成文件）：按这个名字下已没有 run 处理，
    抛 `RunGone`，结束写什么都没有建出（目录没有被重新建出，短锁的锁文件也没有）。"""
    root = tmp_path / "reports"
    _make_run(root, lock_holder)
    lock_holder.close_all()
    path = root / _RID
    hooks = {"before-probe": {"before": lambda: shutil.rmtree(path)},
             "after-probe": {"inside": lambda: shutil.rmtree(path)},
             "replaced-by-a-file-after-probe": {"inside": lambda: _replace_with_file(path)}}[when]
    target = settle.local_target(root)
    target = replace(target, run_dirs=_InterposedDirs(target.run_dirs, **hooks))

    assert outcome(settle.settle_run, target, _RID, clock=_fixed_clock(_NOW), dry_run=False) == Raised(settle.RunGone, _RID)
    assert tree(root) == ({".": Dir()} if when != "replaced-by-a-file-after-probe" else
                          {".": Dir(), _RID: File("不是目录".encode("utf-8"))})


def test_a_run_dir_removed_in_the_middle_of_the_end_write_is_gone(tmp_path, monkeypatch, lock_holder):
    """run 目录在结束写的中途被删去（已在短锁内读到运行态、正要建出原子写的临时文件时）：写以「不存在」失败，按这个名字下已没有 run
    处理（`RunGone`），什么都没有建出。删除经建临时文件的那个系统原语之前的一次真实的删除做出。"""
    import tempfile

    root = tmp_path / "reports"
    _make_run(root, lock_holder)
    lock_holder.close_all()
    real_mkstemp = tempfile.mkstemp

    def mkstemp(*args, **kwargs):
        if Path(kwargs.get("dir", "")) == root / _RID:
            shutil.rmtree(root / _RID)
        return real_mkstemp(*args, **kwargs)

    monkeypatch.setattr(tempfile, "mkstemp", mkstemp)
    assert outcome(settle.settle_run, settle.local_target(root), _RID, clock=_fixed_clock(_NOW), dry_run=False) == Raised(
        settle.RunGone, _RID)
    assert tree(root) == {".": Dir()}


@pytest.mark.parametrize("run_id", ["20261121T000000Z-000000", ".gherkai-creating-0123456789abcdef", "", "a/b"])
def test_a_name_that_is_not_a_run_is_gone(tmp_path, lock_holder, run_id):
    """没有这个 run、或名字不合 run 标识的规则（暂存目录的名字、空的、含路径分隔符的）都是 `RunGone`；暂存目录里即便有完整的两个
    文件也不认它，什么都不改。"""
    root = tmp_path / "reports"
    _make_run(root, lock_holder, run_id="20261121T120000Z-ffffff")
    lock_holder.close_all()
    staging = root / ".gherkai-creating-0123456789abcdef"
    shutil.copytree(root / "20261121T120000Z-ffffff", staging)
    before = tree(root)

    got = outcome(settle.settle_run, settle.local_target(root), run_id, clock=_fixed_clock(_NOW), dry_run=False)
    assert (got, got.error.run_id, tree(root)) == (Raised(settle.RunGone, run_id), run_id, before)


def test_a_state_damaged_between_the_read_and_the_end_write_is_unreadable(tmp_path, lock_holder):
    """读运行态时读得出、结束写在短锁内读到的已解析不了：记为 unreadable，带解析的原异常，文件保持损坏之后的字节、不被覆盖。"""
    root = tmp_path / "reports"
    _make_run(root, lock_holder)
    lock_holder.close_all()
    state_file = root / _RID / "run_state.json"
    target = settle.local_target(root)
    target = replace(target, run_dirs=_InterposedDirs(target.run_dirs,
                                                      inside=lambda: state_file.write_bytes(b'{"jobs": ')))

    r = settle.settle_run(target, _RID, clock=_fixed_clock(_NOW), dry_run=False)
    assert typed(_fields(r)) == typed(_result(
        _SKIPPED, Reason.UNREADABLE, DefinitionRead.READABLE, run_id=_RID, deadline=_FAR, boundary=_inside(root),
        lock=run_dir.LockState.ACQUIRED, state_error=Raised(ValueError, "运行态不是合法的 JSON")))
    assert state_file.read_bytes() == b'{"jobs": '


class _GoneAtTheEndWrite:
    """包住一个 run store：结束写之前运行态被删去（`drop`），结束写因而按不存在写不成；结束写之后这个名字下出现一条读不出的运行态
    （`put`）。其余照常交给它。用来把「结束写没有写成、随后的重读读到 run 未结束而读不出」这一种先后固定下来。"""

    def __init__(self, inner, drop, put) -> None:
        self._inner, self._drop, self._put = inner, drop, put

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def end_run(self, run_id, ending, *, ended_at):
        self._drop()
        written = self._inner.end_run(run_id, ending, ended_at=ended_at)
        self._put()
        return written


@pytest.mark.parametrize("backend", ["local", "cloud"])
def test_an_end_write_refused_then_an_unfinished_run_that_cannot_be_read_is_unreadable(request, tmp_path, lock_holder,
                                                                                       backend):
    """结束写没有写成，随后的重读读到 run 未结束而运行态读不出（jobs 不是容器，公共部分读不出）：给出 unreadable，带的原异常与读完整
    运行态时抛出的相同；不说成已结束，也不说成这个名字下已没有 run。两个后端一样。"""
    if backend == "local":
        root = tmp_path / "reports"
        _make_run(root, lock_holder)
        lock_holder.close_all()  # 管它的进程已退出：处置走到结束写
        path = root / _RID / "run_state.json"
        target = settle.local_target(root)
        drop = path.unlink
        put = lambda: path.write_text(json.dumps({"run_id": _RID, "status": "running", "jobs": "坏了"}), encoding="utf-8")
    else:
        cloud = request.getfixturevalue("cloud")
        cloud.run(_RID, deadline=_PAST)
        target = cloud.target()
        key = {"run_id": _RID, "item_type": "STATE"}
        drop = lambda: cloud.table.delete_item(Key=key)
        put = lambda: cloud.table.put_item(Item={**key, "status": "running", "status_group": "live", "jobs": "坏了"})
    target = replace(target, run_store=_GoneAtTheEndWrite(target.run_store, drop, put))

    r = settle.settle_run(target, _RID, clock=_fixed_clock(_NOW), dry_run=False)
    unreadable = Raised(CommonPartUnreadable, "job 清单缺失或形态不对")
    if backend == "local":
        expected = _result(_SKIPPED, Reason.UNREADABLE, DefinitionRead.READABLE, run_id=_RID, deadline=_FAR, state_error=unreadable,
                           boundary=_inside(tmp_path / "reports"), lock=run_dir.LockState.ACQUIRED)
    else:
        expected = _result(_SKIPPED, Reason.UNREADABLE, DefinitionRead.READABLE, run_id=_RID, deadline=_PAST, state_error=unreadable)
    assert typed(_fields(r)) == typed(expected)
    assert outcome(target.run_store.load_run_state, _RID) == unreadable


def test_a_run_ended_elsewhere_between_the_read_and_the_end_write_is_already_finished(tmp_path, lock_holder):
    """读运行态之后、结束写之前另一方先结束了它：结束写写不成，重读到终态即 already_finished；记录是先写成的那一方的，这一方不生成
    报告。"""
    root = tmp_path / "reports"
    _make_run(root, lock_holder, claim=())
    lock_holder.close_all()
    target = settle.local_target(root)

    def end_elsewhere():
        assert LocalRunStore(root).end_run(_RID, RUN_ENDINGS["interrupt"], ended_at="elsewhere") is True

    target = replace(target, run_dirs=_InterposedDirs(target.run_dirs, inside=end_elsewhere))
    r = settle.settle_run(target, _RID, clock=_fixed_clock(_NOW), dry_run=False)
    assert typed(_fields(r)) == typed(_result(_SKIPPED, Reason.ALREADY_FINISHED, DefinitionRead.READABLE, run_id=_RID, deadline=_FAR,
                                              boundary=_inside(root), lock=run_dir.LockState.ACQUIRED))
    # 记录是先写成的那一方的：结束写说明表里中断的那一行，结束时刻是它给的
    assert typed(LocalRunStore(root).load_run_state(_RID)) == typed(RunState(
        run_id=_RID, status=Status.ABORTED, started_at="2026-11-21T10:00:00+00:00", ended_at="elsewhere", high_water_mark=None,
        message="收到中断信号，余下的 job 不再启动", claim_count=0,
        jobs={"a": JobState(scope_id="a", status=Status.SKIPPED, session_id=None, claimed_at=None, result_id=None,
                            message="收到中断信号，本 job 没有启动"),
              "b": JobState(scope_id="b", status=Status.SKIPPED, session_id=None, claimed_at=None, result_id=None,
                            message="收到中断信号，本 job 没有启动")}))
    assert not (root / _RID / "index.html").exists()


def test_finished_and_unreadable_runs_are_decided_without_opening_the_run_dir(tmp_path, lock_holder):
    """已结束、运行态读不出、提交记录由别的格式写出的 run 不打开 run 目录、不做边界检查、不试拿（ADR 0054 决策八「处置的次序」）。"""
    root = tmp_path / "reports"
    store = _make_run(root, lock_holder, run_id="20261121T120001Z-000001", claim=())
    assert store.end_run("20261121T120001Z-000001", RUN_ENDINGS["interrupt"], ended_at="t") is True
    _make_run(root, lock_holder, run_id="20261121T120002Z-000002")
    (root / "20261121T120002Z-000002" / "run_state.json").write_text("{", encoding="utf-8")
    _make_run(root, lock_holder, run_id="20261121T120003Z-000003")
    _set_definition(root, "other_version", "20261121T120003Z-000003")
    target = settle.local_target(root)
    dirs = _InterposedDirs(target.run_dirs)
    target = replace(target, run_dirs=dirs)

    results = [typed(_fields(settle.settle_run(target, rid, clock=_fixed_clock(), dry_run=False)))
               for rid in ("20261121T120001Z-000001", "20261121T120002Z-000002", "20261121T120003Z-000003")]
    assert results == [
        typed(_result(_SKIPPED, Reason.ALREADY_FINISHED, DefinitionRead.READABLE, run_id="20261121T120001Z-000001", deadline=_FAR)),
        typed(_result(_SKIPPED, Reason.UNREADABLE, DefinitionRead.READABLE, run_id="20261121T120002Z-000002", deadline=_FAR,
                      state_error=Raised(ValueError, "运行态不是合法的 JSON"))),
        typed(_result(_SKIPPED, Reason.OTHER_VERSION, DefinitionRead.OTHER_VERSION, run_id="20261121T120003Z-000003",
                      definition_error=Raised(UnsupportedDefinitionSchema, "提交记录的 run 记录格式版本是 99，本读端读写的是 2")))]
    assert dirs.probed == 0


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root 不受目录权限限制")
def test_a_run_dir_that_cannot_be_opened_is_a_record_access_failure(tmp_path, lock_holder):
    """run 目录打开得到「不存在」之外的失败（这里是没有读权限，运行态照样读得出）：读写记录失败（`RecordAccessFailed`），类别是凭证与
    权限、原异常是那个 PermissionError、写成与否没有不确定；不当作锁不可用、不按期限写，记录逐字节不变（ADR 0054 决策三「结果的判读」、
    决策八「读写记录失败的类别」）。"""
    root = tmp_path / "reports"
    _make_run(root, lock_holder, deadline=_PAST)
    lock_holder.close_all()
    before = _state_bytes(root)
    os.chmod(root / _RID, 0o300)
    try:
        got = outcome(settle.settle_run, settle.local_target(root), _RID, clock=_fixed_clock(_NOW), dry_run=False)
    finally:
        os.chmod(root / _RID, 0o700)
    assert (_failure(got), _state_bytes(root)) == (
        _failed(RecordFailure.CREDENTIALS, _permission_denied(root / _RID), run_id=_RID), before)


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root 不受文件权限限制")
@pytest.mark.parametrize("finished", [True, False], ids=["finished", "unfinished"])
def test_a_definition_that_cannot_be_read_only_counts_when_the_run_is_unfinished(tmp_path, lock_holder, finished):
    """提交记录读不了（`run_meta.json` 没有读权限）：已结束的 run 照常给出 already_finished（definition 为 ACCESS_FAILED），不打开 run
    目录；未结束的抛读写记录失败（凭证与权限），记录逐字节不变。"""
    root = tmp_path / "reports"
    store = _make_run(root, lock_holder, deadline=_PAST, claim=())
    lock_holder.close_all()
    if finished:
        assert store.end_run(_RID, RUN_ENDINGS["interrupt"], ended_at="t") is True
    before = _state_bytes(root)
    target = settle.local_target(root)
    dirs = _InterposedDirs(target.run_dirs)
    target = replace(target, run_dirs=dirs)
    meta_file = root / _RID / "run_meta.json"
    meta_file.chmod(0o000)
    try:
        if finished:
            r = settle.settle_run(target, _RID, clock=_fixed_clock(), dry_run=False)
            denied = _failed(RecordFailure.CREDENTIALS, _permission_denied(meta_file), run_id=_RID)
            assert typed(_fields(r)) == typed(_result(_SKIPPED, Reason.ALREADY_FINISHED, DefinitionRead.ACCESS_FAILED, run_id=_RID,
                                                      definition_error=denied["raised"]))
            assert _failure(Raised.of(r.definition_error)) == denied
        else:
            got = outcome(settle.settle_run, target, _RID, clock=_fixed_clock(), dry_run=False)
            assert _failure(got) == _failed(RecordFailure.CREDENTIALS, _permission_denied(meta_file), run_id=_RID)
    finally:
        meta_file.chmod(0o644)
    assert dirs.probed == 0 and _state_bytes(root) == before


@pytest.mark.parametrize("error, category", [(errno.EIO, RecordFailure.OTHER), (errno.EACCES, RecordFailure.CREDENTIALS)],
                         ids=["eio", "eacces"])
def test_a_local_end_write_that_fails_is_uncertain(tmp_path, monkeypatch, lock_holder, error, category):
    """本机结束写得到「不存在」之外的系统错误（建原子写的临时文件时 EIO 或 EACCES）：读写记录失败，类别照原错误归类；失败出在结束写这一步，
    与云端同一判据，写成与否不确定（ADR 0054 决策八「读写记录失败的类别」）。记录没有被改动（替身在建临时文件时就抛出）。"""
    import tempfile

    root = tmp_path / "reports"
    _make_run(root, lock_holder)
    lock_holder.close_all()
    before = _state_bytes(root)

    def mkstemp(*args, **kwargs):
        raise (PermissionError if error == errno.EACCES else OSError)(error, os.strerror(error))

    monkeypatch.setattr(tempfile, "mkstemp", mkstemp)
    got = outcome(settle.settle_run, settle.local_target(root), _RID, clock=_fixed_clock(_NOW), dry_run=False)
    raised = Raised(PermissionError if error == errno.EACCES else OSError, f"[Errno {error}] {os.strerror(error)}")
    assert (_failure(got), _state_bytes(root)) == (_failed(category, raised, run_id=_RID, write_uncertain=True), before)


# ---------- 报告：写成之后按被处置的标识生成，失败隔离在处置之内（ADR 0054 决策七「报告」）----------


def test_the_report_is_written_while_the_lock_is_still_held_and_from_two_clock_readings(tmp_path, lock_holder):
    """锁持有到报告生成之后：写报告的那一刻，同一进程另开一次 run 目录试拿得到「已被持有」（处置方的那次打开还在）；处置返回之后即拿得到。
    墙钟读两次：结束时刻是第一次的读数，报告的生成时刻是第二次的。"""
    root = tmp_path / "reports"
    _make_run(root, lock_holder)
    lock_holder.close_all()
    target = settle.local_target(root)
    seen: list = []

    class _ProbingReports:
        def write(self, run_id, result, *, created_at):
            with run_dir.probe_run_dir(root / run_id) as probe:
                seen.append(probe.lock.state)
            return target.report_store.write(run_id, result, created_at=created_at)

    t1, t2 = _NOW, _NOW + timedelta(seconds=7)
    r = settle.settle_run(replace(target, report_store=_ProbingReports()), _RID, clock=_fixed_clock(t1, t2),
                          dry_run=False)
    assert typed(_fields(r)) == typed(_result(_SETTLED, Reason.ADVANCER_EXITED, DefinitionRead.READABLE, run_id=_RID, deadline=_FAR,
                                              boundary=_inside(root), lock=run_dir.LockState.ACQUIRED, report_written=True))
    assert seen == [run_dir.LockState.HELD]
    with run_dir.probe_run_dir(root / _RID) as probe:
        assert probe.lock.state is run_dir.LockState.ACQUIRED
    assert typed(LocalRunStore(root).load_run_state(_RID)) == typed(_EXITED_STATE)  # 结束时刻是 t1
    assert _manifest(root / _RID / "manifest.json") == {
        "schema_version": 1, "run_id": _RID, "created_at": "2026-11-21T12:00:07+00:00", "report_index": []}


def test_a_copied_run_dir_is_reported_under_its_own_name(tmp_path, lock_holder):
    """复制出来的 run 目录里提交记录的标识是原来那个：报告按被处置的那个标识（目录名）读写，原来那个 run 不受影响。"""
    root = tmp_path / "reports"
    _make_run(root, lock_holder, run_id="20261121T120000Z-000001")
    lock_holder.close_all()
    shutil.copytree(root / "20261121T120000Z-000001", root / "20261121T120000Z-000002")
    original = tree(root / "20261121T120000Z-000001")

    r = settle.settle_run(settle.local_target(root), "20261121T120000Z-000002", clock=_fixed_clock(_NOW, _NOW),
                          dry_run=False)
    assert typed(_fields(r)) == typed(_result(
        _SETTLED, Reason.ADVANCER_EXITED, DefinitionRead.READABLE, run_id="20261121T120000Z-000002", deadline=_FAR,
        boundary=_inside(root, "20261121T120000Z-000002"), lock=run_dir.LockState.ACQUIRED, report_written=True))
    assert _manifest(root / "20261121T120000Z-000002" / "manifest.json") == {
        "schema_version": 1, "run_id": "20261121T120000Z-000002", "created_at": "2026-11-21T12:00:00+00:00", "report_index": []}
    # 原来那个 run 的目录整份不变：没有生成报告，记录逐字节不变
    assert tree(root / "20261121T120000Z-000001") == original


def test_a_report_that_cannot_be_written_is_a_fact_in_the_result_and_nothing_is_logged(tmp_path, monkeypatch, lock_holder,
                                                                                     caplog):
    """写报告失败（manifest.json 的位置被一个目录占着，原子写的改名失败）：处置照样写成，结果里报告没有生成、类别是读写失败、带原
    异常；不记日志，两条流上什么都没有（CLI 进程没有配置日志，记下的警告会连同回溯落到终端），也没有记录到达根 logger（后端到期结束
    在推进 Lambda 里调用同一个函数，那里根 logger 上有处理器，到达根的记录都进日志）。"""
    root = tmp_path / "reports"
    _make_run(root, lock_holder)
    lock_holder.close_all()
    (root / _RID / "manifest.json").mkdir()
    before = tree(root / _RID)
    # 根 logger 放到 DEBUG，任何级别的记录都产生出来：到达根的记录记进出口的日志记录；传不到根、一路上又没有处理器的，落到兜底的
    # 那一个处理器（它也收 DEBUG）、写到标准错误。日志记录为空、标准错误为空即一条都没有记
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(logging.lastResort, "level", logging.DEBUG)
    got = logged_exit(settle.settle_run, settle.local_target(root), _RID, clock=_fixed_clock(_NOW, _NOW), dry_run=False)

    # 改名失败的说明里点名原子写的临时文件，它的名字带 tempfile 给的随机段，按要素比
    manifest = re.escape(str(root / _RID / "manifest.json"))
    rename_failed = (f"\\[Errno {errno.EISDIR}\\] {re.escape(os.strerror(errno.EISDIR))}: '{manifest}\\.[a-z0-9_]{{8}}\\.tmp' -> "
                     f"'{manifest}'")
    assert (typed(_fields(got.value)), got.out, got.err, got.logged) == (typed(_result(
        _SETTLED, Reason.ADVANCER_EXITED, DefinitionRead.READABLE, run_id=_RID, deadline=_FAR, boundary=_inside(root),
        lock=run_dir.LockState.ACQUIRED, report_written=False,
        report_missing={"kind": ReportMissing.ACCESS_FAILED, "detail": matching_text(f"读写这个 run 的记录或报告失败：{rename_failed}"),
                        "error": Raised(IsADirectoryError, matching_text(rename_failed))})), "", "", [])
    assert typed(LocalRunStore(root).load_run_state(_RID)) == typed(_EXITED_STATE)
    # run 目录的整份快照，运行态按记录读成值：只有运行态写成了终态；manifest.json 的位置仍是那个空目录，原子写的临时文件已删去，
    # 提交记录与锁文件逐字节不变
    after = {name: json_doc(entry.data.decode("utf-8"), end="") if name == "run_state.json" else entry
             for name, entry in tree(root / _RID).items()}
    assert after == {**before, "run_state.json": {
        "run_id": _RID, "status": "aborted", "started_at": "2026-11-21T10:00:00+00:00", "ended_at": "2026-11-21T12:00:00+00:00",
        "message": _EXITED["run"], "claim_count": 1,
        "jobs": [{"scope_id": "a", "status": "aborted", "session_id": None, "claimed_at": "2026-11-21T10:00:00+00:00",
                  "message": _EXITED["aborted"]},
                 {"scope_id": "b", "status": "skipped", "session_id": None, "message": _EXITED["skipped"]}]}}


def test_a_definition_that_does_not_match_the_state_leaves_the_run_settled_without_a_report(tmp_path, lock_holder):
    """提交记录读得出、却列着运行态里没有的 job（记录被改动过）：处置照样写成，报告组装不出，类别是记录读不出、带原异常。"""
    root = tmp_path / "reports"
    _make_run(root, lock_holder)
    lock_holder.close_all()
    path = root / _RID / "run_meta.json"
    d = json_doc(path.read_bytes().decode("utf-8"), end="").value
    d["jobs"].append({**d["jobs"][0], "scope_id": "c", "scope_name": "c"})
    path.write_text(json.dumps(d), encoding="utf-8")

    r = settle.settle_run(settle.local_target(root), _RID, clock=_fixed_clock(_NOW, _NOW), dry_run=False)
    assert typed(_fields(r)) == typed(_result(
        _SETTLED, Reason.ADVANCER_EXITED, DefinitionRead.READABLE, run_id=_RID, deadline=_FAR, boundary=_inside(root),
        lock=run_dir.LockState.ACQUIRED, report_written=False,
        report_missing={"kind": ReportMissing.RECORD_UNREADABLE, "detail": f"这个 run 的记录读不出：run {_RID} 的运行态里没有 job 'c'",
                        "error": Raised(ValueError, f"run {_RID} 的运行态里没有 job 'c'")}))
    assert typed(LocalRunStore(root).load_run_state(_RID)) == typed(_EXITED_STATE)
    assert not (root / _RID / "index.html").exists()


def test_any_other_failure_while_writing_the_report_is_isolated_too(tmp_path, lock_holder):
    """写报告时抛出别的异常（报告存储这一边界上的替身抛 RuntimeError）：同样隔离在处置之内，类别是别的异常，处置照样写成。"""
    root = tmp_path / "reports"
    _make_run(root, lock_holder)
    lock_holder.close_all()

    class _Broken:
        def write(self, run_id, result, *, created_at):
            raise RuntimeError("报告模板坏了")

    target = replace(settle.local_target(root), report_store=_Broken())
    r = settle.settle_run(target, _RID, clock=_fixed_clock(_NOW, _NOW), dry_run=False)
    assert typed(_fields(r)) == typed(_result(
        _SETTLED, Reason.ADVANCER_EXITED, DefinitionRead.READABLE, run_id=_RID, deadline=_FAR, boundary=_inside(root),
        lock=run_dir.LockState.ACQUIRED, report_written=False,
        report_missing={"kind": ReportMissing.OTHER, "detail": "生成报告时出错：报告模板坏了",
                        "error": Raised(RuntimeError, "报告模板坏了")}))
    assert typed(LocalRunStore(root).load_run_state(_RID)) == typed(_EXITED_STATE)


def test_a_named_detail_that_cannot_be_read_leaves_the_run_settled_without_a_report(tmp_path, lock_holder):
    """运行态点名了一份不在存放处的判定明细：处置写成，报告没有生成，类别是明细缺失，说明是读端给使用者的那一句。"""
    root = tmp_path / "reports"
    store = _make_run(root, lock_holder)
    store.commit_job_states(_RID, [JobState("a", Status.PASSED, result_id="0123456789abcdef")], ended_at="t")
    lock_holder.close_all()

    r = settle.settle_run(settle.local_target(root), _RID, clock=_fixed_clock(_NOW, _NOW), dry_run=False)
    # 说明就是读端给使用者的那一句
    missing = (f"run {_RID} 中 job a 的判定明细读不到（标识 0123456789abcdef）：运行记录指向的那一份不在判定明细的存放处，"
               "可能已被删除")
    assert typed(_fields(r)) == typed(_result(
        _SETTLED, Reason.ADVANCER_EXITED, DefinitionRead.READABLE, run_id=_RID, deadline=_FAR, boundary=_inside(root),
        lock=run_dir.LockState.ACQUIRED, report_written=False,
        report_missing={"kind": ReportMissing.DETAIL_MISSING, "detail": missing, "error": Raised(NamedDetailMissing, missing)}))
    # a 由执行结果结束、点名那一份明细，b 由结束写记为没有启动
    assert typed(LocalRunStore(root).load_run_state(_RID)) == typed(RunState(
        run_id=_RID, status=Status.ABORTED, started_at="2026-11-21T10:00:00+00:00", ended_at="2026-11-21T12:00:00+00:00",
        high_water_mark=None,
        message=_EXITED["run"], claim_count=1,
        jobs={"a": JobState(scope_id="a", status=Status.PASSED, session_id=None, claimed_at="2026-11-21T10:00:00+00:00",
                            result_id="0123456789abcdef", message=None),
              "b": JobState(scope_id="b", status=Status.SKIPPED, session_id=None, claimed_at=None, result_id=None,
                            message=_EXITED["skipped"])}))


# ---------- 不给 run 标识时处理哪些 run ----------


def _batch_root(tmp_path, lock_holder) -> Path:
    """五个 run：持锁的、管它的进程已不在的、已结束的、运行态读不出的、提交记录由别的格式写出的。"""
    root = tmp_path / "reports"
    _make_run(root, lock_holder, run_id="20261121T120005Z-000005")
    gone = _Holder()
    _make_run(root, gone, run_id="20261121T120004Z-000004")
    gone.close()
    finished = _make_run(root, lock_holder, run_id="20261121T120003Z-000003", claim=())
    assert finished.end_run("20261121T120003Z-000003", RUN_ENDINGS["interrupt"], ended_at="t") is True
    _make_run(root, lock_holder, run_id="20261121T120002Z-000002")
    (root / "20261121T120002Z-000002" / "run_state.json").write_text("{", encoding="utf-8")
    _make_run(root, lock_holder, run_id="20261121T120001Z-000001")
    _set_definition(root, "other_version", "20261121T120001Z-000001")
    return root


def test_the_runs_to_settle_are_the_unfinished_and_unreadable_ones_in_descending_order(tmp_path, lock_holder):
    """要处置的是未结束与运行态读不出的 run（已结束的不在其中，提交记录由别的格式写出的也在其中、由处置给出 other_version），按 run
    标识降序；只列举、不处置，记录逐字节不变。对报告目录的操作整份比：列一次目录，各 run 的运行态各一次只读的打开，要处置的那几个
    run 的提交记录各一次只读的打开（读提交记录的头），不碰锁文件。"""
    root = _batch_root(tmp_path, lock_holder)
    before = tree(root)
    with file_ops(root) as ops:
        listed = settle.unfinished_run_ids(settle.local_target(root))
    everyone = ["20261121T120005Z-000005", "20261121T120004Z-000004", "20261121T120003Z-000003", "20261121T120002Z-000002",
                "20261121T120001Z-000001"]
    to_settle = [rid for rid in everyone if rid != "20261121T120003Z-000003"]
    # 各 run 的先后随列目录时文件系统给出的次序而变，操作记录按排序之后的整份比
    assert (listed, sorted(ops), tree(root)) == (to_settle, sorted([
        FileOp("scandir", ".", ""), *(FileOp("open", f"{rid}/run_state.json", "O_RDONLY") for rid in everyone),
        *(FileOp("open", f"{rid}/run_meta.json", "O_RDONLY") for rid in to_settle)]), before)


# ---------- 真实进程：推进器存活、被暂停、被强杀；两个处置方同时；处置与推进器的写交错 ----------

# 子进程只用 ASCII，参数经一个 JSON 串传入。advancer 用生产的建 run 入口建 run、持锁到进程退出，然后按标准输入里的每一行命令写；
# settler 经 `settle.local_target` 处置。带 go 的命令先回一行 waiting，等那个文件出现（再等 delay 秒）才动手，几个子进程由此同时开始
_CHILD = r"""
import json, pathlib, sys, time
a = json.loads(sys.argv[1])
if a["role"] == "advancer":
    from gherkai_core.adapters.run_store.local import LocalRunStore
    from gherkai_core.adapters.run_store.run_dir import HoldUntilExit
    from gherkai_core.model import Job, JobState, RunMeta, Scenario, Status, Step
    from gherkai_core.persist import initial_run_state
    from gherkai_core.wire import WORKER_PROTOCOL_VERSION
    store = LocalRunStore(a["root"], lock_holder=HoldUntilExit())
    for r in a["runs"]:
        jobs = tuple(Job(scope_id=s, scope_name=s, engine="midscene", timeout_s=300.0,
                         scenarios=(Scenario(id=s + ":1", name="sc", steps=(Step(0, "Given", "x"),)),)) for s in r["scopes"])
        meta = RunMeta(run_id=r["run_id"], created_at=a["at"], jobs=jobs, deadline_at=r["deadline_at"],
                       worker_protocol_version=WORKER_PROTOCOL_VERSION)
        store.create_run(meta, initial_run_state(meta, started_at=a["at"]))
        for sid in r["claim"]:
            assert store.try_claim_job(r["run_id"], sid, claimed_at=a["at"])
else:
    from gherkai_core.adapters.run_store import run_dir
    from gherkai_runtime import compose, settle
    target = settle.local_target(a["root"])
print("ready", flush=True)
for line in sys.stdin:
    c = json.loads(line)
    if "go" in c:
        print(json.dumps("waiting"), flush=True)
        go = pathlib.Path(c["go"])
        while not go.exists():
            time.sleep(0.0002)
        time.sleep(c.get("delay", 0))
    op, rid = c["op"], c["run_id"]
    if op == "claim":
        out = store.try_claim_job(rid, c["scope"], claimed_at=a["at"])
    elif op == "update":
        out = store.update_job_state(rid, JobState(c["scope"], Status.RUNNING, session_id="s"))
    elif op == "commit":
        out = store.commit_job_states(rid, [JobState(c["scope"], Status.PASSED)], ended_at=a["at"]).value
    elif op == "settle":
        try:
            r = settle.settle_run(target, rid, clock=compose.now, dry_run=c["dry_run"])
            out = [r.outcome.value, r.reason.value]
        except settle.RunGone:
            out = "gone"
    else:
        with run_dir.probe_run_dir(pathlib.Path(a["root"]) / rid) as p:
            out = p.lock.state.value
    print(json.dumps(out), flush=True)
"""


@pytest.fixture
def children():
    """起真实子进程（`_CHILD`）的工厂，交回 `running_process` 的句柄（推进器另交回建 run 用的时刻），子进程回了 ready 才交回。用例
    让每个子进程结束（`_ended` 或发 SIGKILL）并整份比它的出口；用例结束时还没有结束的，由辅助结束，用例随之失败。"""
    with contextlib.ExitStack() as stack:
        def start(args: dict):
            proc = stack.enter_context(running_process([sys.executable, "-c", _CHILD, json.dumps(args)], stdin=KEEP_OPEN))
            proc.wait_line("stdout", "ready\n")
            return proc

        def advancer(root: Path, runs: list[dict]):
            at = instant_to_iso(compose.now() - timedelta(hours=2))
            return start({"role": "advancer", "root": str(root), "runs": runs, "at": at}), at

        def settler(root: Path):
            return start({"role": "settler", "root": str(root)})

        yield advancer, settler


def _run(run_id: str = _RID, *, deadline: datetime, scopes=("a", "b"), claim=("a",)) -> dict:
    return {"run_id": run_id, "deadline_at": instant_to_iso(deadline), "scopes": list(scopes), "claim": list(claim)}


def _ask(child, **cmd) -> None:
    """发一条命令，等子进程回一行再返回；回的内容由用例在子进程的整份出口里比。"""
    child.write(json.dumps(cmd) + "\n")
    child.wait_line("stdout")


def _ended(child):
    """关掉子进程的标准输入（它读到文件结束即退出），交回整份出口。"""
    child.close_stdin()
    return child.wait()


def _together(tmp_path: Path, name: str, *pairs) -> list:
    """把 (子进程, 命令) 逐个发出，等它们都回了 waiting，再让同一个文件出现；返回各自回的那一行。"""
    go = tmp_path / f"go-{name}"
    for child, cmd in pairs:
        child.write(json.dumps({"go": str(go), **cmd}) + "\n")
    for child, _cmd in pairs:
        child.wait_line("stdout", '"waiting"\n')
    go.touch()
    return [child.wait_line("stdout") for child, _cmd in pairs]


# 带 `real_filesystem` 标记的用例里边界检查取宿主真实的文件系统类型（conftest 不替换），随宿主而变，按要素比：本平台清单里的一种
_HOST_FS = matching("本平台清单里的文件系统类型", lambda t: t in {
    "darwin": ("apfs",), "linux": ("ext4", "tmpfs", "overlay", "xfs", "btrfs", "ext3")}[sys.platform])


def _read_between(before: datetime, after: datetime) -> object:
    """处置以 `compose.now` 读墙钟，结束时刻固定不了，按要素比：用例在处置开始之前与结束之后各读一次墙钟（before、after），结束时刻
    是这两次读数之间的一个 UTC 的 ISO 时刻。"""
    def read_between(t: str) -> bool:
        ended = datetime.fromisoformat(t)
        return ended.utcoffset() == timedelta(0) and before <= ended <= after
    return matching(f"{before.isoformat()} 与 {after.isoformat()} 之间的 UTC 时刻", read_between)


# 处置方子进程回的几种结果（`[outcome, reason]` 的一行）与推进器终态写回的两种
_SETTLED_EXITED, _SETTLED_OVERDUE = '["settled", "advancer_exited"]\n', '["settled", "past_deadline"]\n'
_FOUND_FINISHED, _FOUND_HELD = '["skipped", "already_finished"]\n', '["skipped", "lock_held"]\n'
_COMMIT_ENDED_RUN, _COMMIT_ALREADY_ENDED = '"ended_run"\n', '"already_ended"\n'


def _rounds(rounds: int, replies) -> object:
    """一个子进程整个标准输出的形态：ready 之后每轮一行 waiting、接 replies 里的一行。每轮回哪一行随几个子进程的先后而变，按要素比。"""
    reply = "(?:" + "|".join(re.escape(line) for line in replies) + ")"
    return matching_text(f"ready\\n(?:\"waiting\"\\n{reply}){{{rounds}}}")


def _ended_by_settle(run_id: str, at: str, rows: dict, ended_at: object, *, scopes=("a", "b")) -> RunState:
    """推进器建的 run（a 已认领）由处置写成终态之后的整份运行态：a 记 aborted，其余记 skipped，说明取 rows 的各行；结束时刻是处置时
    读到的墙钟，由 ended_at（`_read_between` 给出）判定。"""
    skipped = {s: JobState(scope_id=s, status=Status.SKIPPED, session_id=None, claimed_at=None, result_id=None, message=rows["skipped"])
               for s in scopes[1:]}
    return RunState(run_id=run_id, status=Status.ABORTED, started_at=at, ended_at=ended_at, high_water_mark=None,
                    message=rows["run"], claim_count=1,
                    jobs={"a": JobState(scope_id="a", status=Status.ABORTED, session_id=None, claimed_at=at, result_id=None,
                                        message=rows["aborted"]), **skipped})


@pytest.mark.real_filesystem
def test_a_live_or_paused_advancer_keeps_its_run_untouched(tmp_path, children):
    """推进器进程还在（含被 SIGSTOP 暂停）时锁被持有：期限未到即 lock_held，run 目录里各项的内容都不变，什么都没有多出来。"""
    advancer, _ = children
    root = tmp_path / "reports"
    deadline = compose.now() + timedelta(days=1)
    adv, _at = advancer(root, [_run(deadline=deadline)])
    target = settle.local_target(root)
    before = tree(root / _RID)
    try:
        for pause in (False, True):
            if pause:
                adv.send(signal.SIGSTOP)
            r = settle.settle_run(target, _RID, clock=compose.now, dry_run=False)
            assert typed(_fields(r)) == typed(_result(
                _SKIPPED, Reason.LOCK_HELD, DefinitionRead.READABLE, run_id=_RID, deadline=deadline,
                boundary={**_inside(root), "fs_type": _HOST_FS}, lock=run_dir.LockState.HELD))
            assert tree(root / _RID) == before
    finally:
        adv.send(signal.SIGCONT)
    assert _ended(adv) == WorkerExit(0, "ready\n", "")


@pytest.mark.real_filesystem
def test_a_killed_advancer_is_settled_once_and_the_lock_is_free_afterwards(tmp_path, children):
    """推进器被 SIGKILL 之后锁拿得到：记为已结束（锁拿到了那一行），执行中的 job 记 aborted、未启动的记 skipped，报告生成；再处置一次
    即 already_finished、run 目录里各项的内容都不变（报告没有重写）；处置返回之后锁已放开。"""
    advancer, _ = children
    root = tmp_path / "reports"
    deadline = compose.now() + timedelta(days=1)
    adv, at = advancer(root, [_run(deadline=deadline)])
    adv.send(signal.SIGKILL)
    assert adv.wait() == WorkerExit(-signal.SIGKILL, "ready\n", "")
    target = settle.local_target(root)

    started = compose.now()
    r = settle.settle_run(target, _RID, clock=compose.now, dry_run=False)
    finished = compose.now()
    assert typed(_fields(r)) == typed(_result(
        _SETTLED, Reason.ADVANCER_EXITED, DefinitionRead.READABLE, run_id=_RID, deadline=deadline,
        boundary={**_inside(root), "fs_type": _HOST_FS}, lock=run_dir.LockState.ACQUIRED, report_written=True))
    assert typed(LocalRunStore(root).load_run_state(_RID)) == typed(
        _ended_by_settle(_RID, at, _EXITED, _read_between(started, finished)))
    assert (root / _RID / "index.html").exists() and (root / _RID / "manifest.json").exists()

    after = tree(root / _RID)
    again = settle.settle_run(target, _RID, clock=compose.now, dry_run=False)
    assert typed(_fields(again)) == typed(_result(
        _SKIPPED, Reason.ALREADY_FINISHED, DefinitionRead.READABLE, run_id=_RID, deadline=deadline))
    assert tree(root / _RID) == after
    with run_dir.probe_run_dir(root / _RID) as probe:
        assert probe.lock.state is run_dir.LockState.ACQUIRED


@pytest.mark.real_filesystem
def test_a_dry_run_writes_nothing_and_another_process_gets_the_lock_at_once(tmp_path, children):
    """只看不写：给出 would_settle，run 目录里什么都没有改、没有多出来（运行态的短锁文件也没有建出）；返回之后另一个进程立即拿得到锁。"""
    advancer, settler = children
    root = tmp_path / "reports"
    deadline = compose.now() + timedelta(days=1)
    adv, _at = advancer(root, [_run(deadline=deadline)])
    adv.send(signal.SIGKILL)
    assert adv.wait() == WorkerExit(-signal.SIGKILL, "ready\n", "")
    other = settler(root)
    before = tree(root / _RID)

    r = settle.settle_run(settle.local_target(root), _RID, clock=compose.now, dry_run=True)
    assert typed(_fields(r)) == typed(_result(
        _WOULD, Reason.ADVANCER_EXITED, DefinitionRead.READABLE, run_id=_RID, deadline=deadline,
        boundary={**_inside(root), "fs_type": _HOST_FS}, lock=run_dir.LockState.ACQUIRED))
    assert tree(root / _RID) == before
    _ask(other, op="probe", run_id=_RID)
    # 另一个进程试拿的结果是 acquired
    assert _ended(other) == WorkerExit(0, 'ready\n"acquired"\n', "")


@pytest.mark.real_filesystem
def test_a_paused_advancer_past_the_overdue_time_is_settled_and_its_writes_fail_after_resuming(tmp_path, children):
    """推进器被暂停、已过期限加 300 秒：锁被持有，按期限那一行记为已结束；SIGCONT 之后它的认领、执行中的写与终态写都写不成，run
    目录里各项的内容都不变（ADR 0054 决策五）。"""
    advancer, _ = children
    root = tmp_path / "reports"
    deadline = compose.now() - timedelta(hours=1)
    adv, at = advancer(root, [_run(deadline=deadline)])
    adv.send(signal.SIGSTOP)
    try:
        started = compose.now()
        r = settle.settle_run(settle.local_target(root), _RID, clock=compose.now, dry_run=False)
        finished = compose.now()
    finally:
        adv.send(signal.SIGCONT)
    assert typed(_fields(r)) == typed(_result(
        _SETTLED, Reason.PAST_DEADLINE, DefinitionRead.READABLE, run_id=_RID, deadline=deadline,
        boundary={**_inside(root), "fs_type": _HOST_FS}, lock=run_dir.LockState.HELD, report_written=True))
    assert typed(LocalRunStore(root).load_run_state(_RID)) == typed(
        _ended_by_settle(_RID, at, _OVERDUE, _read_between(started, finished)))

    after = tree(root / _RID)
    _ask(adv, op="claim", run_id=_RID, scope="b")
    _ask(adv, op="update", run_id=_RID, scope="a")
    _ask(adv, op="commit", run_id=_RID, scope="a")
    assert tree(root / _RID) == after
    # 认领与执行中的写都回 false，终态写回 already_ended
    assert _ended(adv) == WorkerExit(0, 'ready\nfalse\nfalse\n"already_ended"\n', "")


@pytest.mark.real_filesystem
@pytest.mark.parametrize("overdue", [False, True], ids=["within-deadline", "past-overdue"])
def test_two_settlers_at_once_write_once(tmp_path, children, overdue):
    """两个处置方在同一时刻开始处置同一个 run（推进器已被强杀），各做多轮：每轮恰好一方写成，另一方给出它那一刻的判定（期限未到时
    锁被另一方持有即 lock_held，或读到已结束）；run 级说明对应写成的那一方的 reason（两行都是真实情形，ADR 0054 决策八）。"""
    advancer, settler = children
    root = tmp_path / "reports"
    deadline = compose.now() + (timedelta(hours=-1) if overdue else timedelta(days=1))
    rounds = [f"20261121T1200{k:02d}Z-00000{k % 10}" for k in range(8)]
    adv, at = advancer(root, [_run(rid, deadline=deadline, scopes=("a",)) for rid in rounds])
    adv.send(signal.SIGKILL)
    assert adv.wait() == WorkerExit(-signal.SIGKILL, "ready\n", "")
    first, second = settler(root), settler(root)
    # 每轮两方回的那一对（按字典序排好）可能是哪几种，与写成的那一方的 reason 对应的说明表
    possible = ({(_SETTLED_EXITED, _FOUND_FINISHED): _EXITED, (_SETTLED_OVERDUE, _FOUND_FINISHED): _OVERDUE} if overdue else
                {(_SETTLED_EXITED, _FOUND_FINISHED): _EXITED, (_SETTLED_EXITED, _FOUND_HELD): _EXITED})
    seen = []
    for rid in rounds:
        started = compose.now()
        pair = tuple(sorted(_together(tmp_path, rid, (first, {"op": "settle", "run_id": rid, "dry_run": False}),
                                      (second, {"op": "settle", "run_id": rid, "dry_run": False}))))
        finished = compose.now()
        # 哪一方写成、另一方看到什么随两个进程的先后而变，按要素比
        assert typed(pair) == matching(f"{sorted(possible)} 之一", lambda got: got in possible)
        assert typed(LocalRunStore(root).load_run_state(rid)) == typed(
            _ended_by_settle(rid, at, possible[pair], _read_between(started, finished), scopes=("a",)))
        seen.append(pair)
    if not overdue:
        # 两个处置方至少有一轮真正交错：另一方遇到了被持有的锁
        assert typed(set(seen)) == matching("含另一方遇到被持有的锁的那一对", lambda got: got in (
            {(_SETTLED_EXITED, _FOUND_HELD)}, {(_SETTLED_EXITED, _FOUND_FINISHED), (_SETTLED_EXITED, _FOUND_HELD)}))
    replies = {line for each in possible for line in each}
    assert (typed(_ended(first)), typed(_ended(second))) == (
        WorkerExit(0, _rounds(len(rounds), replies), ""), WorkerExit(0, _rounds(len(rounds), replies), ""))


@pytest.mark.real_filesystem
def test_a_settler_and_the_advancers_last_commit_write_once(tmp_path, children):
    """处置方（已过期限加 300 秒、锁被推进器持有）与推进器最后一个 job 的终态写同时开始，各做多轮：每轮恰好一方写成，记录与写成的
    那一方一致：终态写先成时 run 通过、处置方读到已结束；处置先成时 run 按期限那一行结束、终态写得到 run 已结束。终态写比处置的几步
    快，同时开始时多是它先成，所以后几轮让终态写晚一点开始，两种先后都要出现。"""
    advancer, settler = children
    root = tmp_path / "reports"
    delays = [0, 0, 0, 0.0002, 0.0005, 0.001, 0.05, 0.2]
    rounds = [f"20261121T1200{k:02d}Z-00000{k % 10}" for k in range(len(delays))]
    adv, at = advancer(root, [_run(rid, deadline=compose.now() - timedelta(hours=1), scopes=("a",)) for rid in rounds])
    other = settler(root)
    seen = []
    for rid, delay in zip(rounds, delays):
        started = compose.now()
        pair = tuple(_together(tmp_path, rid, (adv, {"op": "commit", "run_id": rid, "scope": "a", "delay": delay}),
                               (other, {"op": "settle", "run_id": rid, "dry_run": False})))
        finished = compose.now()
        # 终态写先成与处置先成两种先后下的（终态写回的、处置方回的）与运行态
        possible = {
            (_COMMIT_ENDED_RUN, _FOUND_FINISHED): RunState(
                run_id=rid, status=Status.PASSED, started_at=at, ended_at=at, high_water_mark=None, message=None, claim_count=1,
                jobs={"a": JobState(scope_id="a", status=Status.PASSED, session_id=None, claimed_at=at, result_id=None,
                                    message=None)}),
            (_COMMIT_ALREADY_ENDED, _SETTLED_OVERDUE): _ended_by_settle(rid, at, _OVERDUE, _read_between(started, finished),
                                                                        scopes=("a",))}
        # 哪一方先成随两个进程的先后而变，按要素比
        assert typed(pair) == matching(f"{sorted(possible)} 之一", lambda got: got in possible)
        assert typed(LocalRunStore(root).load_run_state(rid)) == typed(possible[pair])
        seen.append(pair)
    assert set(seen) == {(_COMMIT_ENDED_RUN, _FOUND_FINISHED), (_COMMIT_ALREADY_ENDED, _SETTLED_OVERDUE)}
    assert (typed(_ended(adv)), typed(_ended(other))) == (
        WorkerExit(0, _rounds(len(rounds), {_COMMIT_ENDED_RUN, _COMMIT_ALREADY_ENDED}), ""),
        WorkerExit(0, _rounds(len(rounds), {_FOUND_FINISHED, _SETTLED_OVERDUE}), ""))
