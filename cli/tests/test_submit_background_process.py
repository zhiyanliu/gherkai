"""本机 submit 经生产的 `_start_background` 起一个真实的后台推进进程，推进走完一个 run（ADR 0035 决策 3「本机 `submit`」）。

别的 submit 用例把后台推进进程换成线程（`_inline_children`）；这里不换：submit 在测试进程里经 `cli_exit` 执行，`_start_background` 照常
以 `-P`、新会话、`pass_fds` 与接在 fd 2 上的两条流起 `python -m gherkai_cli _reconcile`，子进程从继承来的环境里找 worker（指向本文件
写下的假 worker），建 run、回报、改接日志、推进到 run 结束、生成报告、退出。用例等到 run 目录上的生命期锁放开（子进程退出时随之放开），
再整份比对 submit 的出口、reconcile.log 的全文与 run 目录的整份快照。
"""
from __future__ import annotations

import dataclasses
import json
import re
import shlex
import sys
import time
from datetime import datetime, timedelta
from importlib import metadata
from pathlib import Path

import pytest

from gherkai_core.adapters.run_store import run_dir
from gherkai_core.wire import WORKER_PROTOCOL_VERSION

from _exits import Exit, File, cli_exit, tree
from _fake_worker import FAKE_DETERMINISTIC_STEPS, FAKE_MIN_GRACE_S, FAKE_MODEL_ID

_ECHO = Path(__file__).resolve().parents[2] / "core" / "tests" / "fixtures" / "echo_worker.py"

# 假 worker：问能力自述时答合约定的那一份（与 conftest 在测试进程里给出的相同），job 模式交给 core 的 echo_worker（全部通过）
_WORKER = r'''
import json, runpy, sys
if sys.argv[-1] == "--capabilities":
    print(json.dumps(json.loads(sys.argv[1])))
    sys.exit(0)
sys.argv = [sys.argv[2]]
runpy.run_path(sys.argv[0], run_name="__main__")
'''


def _novaact_worker(tmp_path: Path, monkeypatch) -> None:
    """GHERKAI_WORKER_NOVAACT_CMD 指向假 worker：submit 在测试进程里、后台推进进程在子进程里都经它找到 novaact。"""
    caps = {"schema_version": WORKER_PROTOCOL_VERSION, "engine": "novaact", "min_grace_s": FAKE_MIN_GRACE_S["novaact"],
            "targets": [{"device": "desktop", "ui_kinds": ["web"]}], "deterministic_steps": FAKE_DETERMINISTIC_STEPS,
            "model_id": FAKE_MODEL_ID["novaact"], "session_warmup": True}
    script = tmp_path / "worker.py"
    script.write_text(_WORKER, encoding="utf-8")
    monkeypatch.setenv("GHERKAI_WORKER_NOVAACT_CMD", shlex.join([sys.executable, str(script), json.dumps(caps), str(_ECHO)]))
    monkeypatch.delenv("GHERKAI_WORKER_NOVAACT_CWD", raising=False)
    monkeypatch.setenv("WORKER_MODE", "pass")


def _wait_for_the_advancer_to_exit(path: Path, timeout: float = 60.0) -> None:
    """等 run 目录上的生命期锁放开：后台推进进程把锁持有到进程退出。"""
    deadline = time.monotonic() + timeout
    while True:
        with run_dir.probe_run_dir(path) as probe:
            if probe.lock is not None and probe.lock.state is run_dir.LockState.ACQUIRED:
                return
        assert time.monotonic() < deadline, f"后台推进进程没有在 {timeout} 秒内退出"
        time.sleep(0.05)


class _Instant:
    """与一个带时区的 ISO 8601 时刻文字相等：时刻每次执行都不同，按要素比（是带时区的时刻，且不早于 `after`）。"""

    def __init__(self, after: "str | None" = None) -> None:
        self.after = after

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, str):
            return False
        try:
            at = datetime.fromisoformat(other)
        except ValueError:
            return False
        return at.tzinfo is not None and (self.after is None or at >= datetime.fromisoformat(self.after))

    def __repr__(self) -> str:
        return "<时刻>" if self.after is None else f"<不早于 {self.after} 的时刻>"


class _Duration:
    """与一个非负的浮点数相等：耗时每次执行都不同，按要素比。"""

    def __eq__(self, other: object) -> bool:
        return type(other) is float and other >= 0

    def __repr__(self) -> str:
        return "<耗时>"


def _job(scope: str) -> dict:
    """demo.feature 唯一的 job（一个场景、一步 When "打开首页"）在记录里的写法。"""
    return {"scope_id": scope, "scope_name": "s", "engine": "novaact",
            "scenarios": [{"id": scope, "name": "s", "steps": [{"index": 0, "keyword": "When", "text": '"打开首页"'}]}],
            "assertion_votes": 1, "timeout_s": 300.0, "target": {"device": "desktop", "ui_kind": "web"}, "device_request": None}


def _json(entry: File) -> object:
    assert isinstance(entry, File), entry
    return json.loads(entry.data.decode("utf-8"))


def _report_body(entry: File) -> str:
    """报告页 `<body>` 之后的全文，各处时长写成 `<时长>`（每次执行不同）；页头的样式表是排版，不在比较之内。"""
    html = entry.data.decode("utf-8")
    return re.sub(r'(墙钟 |<span class="t">)\d+\.\ds', r"\1<时长>", html[html.index("<body>"):])


@pytest.mark.real_filesystem
def test_local_submit_starts_a_real_background_advancer_that_finishes_the_run(tmp_path, monkeypatch):
    """submit 以 0 结束，标准输出是 run 标识一行，标准错误是计数行与已提交一行；后台推进进程在子进程里建 run、回报、推进到 passed、生成
    报告、退出。reconcile.log 为空（后台推进进程改接日志之后没有写字）。run 目录的整份快照：短锁文件、提交记录、运行态、这个 job 的
    判定明细、事件库（worker 发出的五条事件与退出记录）、报告页与报告清单（生命期锁在 run 目录本身上，没有单独的文件）。时刻、耗时与
    run 标识每次不同，按要素比。"""
    from gherkai_core.adapters.event_log import SqliteEventReader
    from gherkai_core.model import ScenarioDone, ScenarioStarted, ScopeDone, ScopeStarted, Status, StepDone
    from gherkai_core.project import TaskExited

    _novaact_worker(tmp_path, monkeypatch)
    feature = tmp_path / "demo.feature"
    feature.write_text('Feature: demo\n  Scenario: s\n    When "打开首页"\n', encoding="utf-8")
    scope = f"{feature}:2"
    reports = tmp_path / "reports"
    got = cli_exit(["submit", str(feature), "--report-dir", str(reports)])
    # run 标识每次不同，按要素比：建立时刻（UTC，到秒）接 6 位十六进制
    assert re.fullmatch(r"\d{8}T\d{6}Z-[0-9a-f]{6}\n", got.out), got
    run_id = got.out[:-1]
    _wait_for_the_advancer_to_exit(reports / run_id)
    records = tree(reports / run_id)
    assert got == Exit(0, f"{run_id}\n", "plan: 1 job(s)  (default_engine=novaact)\n已提交（本机后台推进中）。查进度："
                                         f"gherkai status {run_id} --backend local --report-dir {reports.resolve()}\n")
    state = _json(records["run_state.json"])
    result_id = state["jobs"][0]["result_id"]
    assert {name: type(entry).__name__ for name, entry in records.items()} == {
        ".": "Dir", ".runstate.lock": "File", "events.db": "File", "index.html": "File", "jobs": "Dir",
        f"jobs/{result_id}.json": "File", "manifest.json": "File", "reconcile.log": "File", "run_meta.json": "File",
        "run_state.json": "File"}
    meta = _json(records["run_meta.json"])
    created = meta["created_at"]
    assert (records[".runstate.lock"], records["reconcile.log"]) == (File(b""), File(b""))
    assert meta == {
        "schema_version": 2, "cli_version": metadata.version("gherkai"), "worker_protocol_version": 2,
        "run_id": run_id, "created_at": _Instant(), "deadline_at": _Instant(created), "jobs": [_job(scope)],
        "extra_http_headers": None, "max_concurrency": 4, "steps_dir": None, "worker_variant": None, "worker_task_defs": None,
        "session_warmup_url": None}
    # 期限比创建时刻晚 1510 秒：这个 job 的预算 300 秒加上本机 submit 按 novaact 的停止宽限算出的尾段与一次性余量
    assert datetime.fromisoformat(meta["deadline_at"]) - datetime.fromisoformat(created) == timedelta(seconds=1510)
    assert state == {
        "detached": True, "run_id": run_id, "status": "passed", "started_at": _Instant(created),
        "ended_at": _Instant(created), "high_water_mark": 5, "claim_count": 1,
        "jobs": [{"scope_id": scope, "status": "passed", "session_id": "echo-sess", "claimed_at": _Instant(created),
                  "result_id": result_id}]}
    assert re.fullmatch(r"[0-9a-f]{16}", result_id), result_id
    assert _json(records[f"jobs/{result_id}.json"]) == {
        "job": _job(scope), "status": "passed", "duration_ms": _Duration(), "total_tokens": None, "total_time_worked_s": None,
        "session_id": "echo-sess", "error_type": None, "message": None, "report_refs": [],
        "scenarios": [{"scenario_id": scope, "status": "passed", "duration_ms": _Duration(), "report_refs": [],
                       "steps": [{"index": 0, "status": "passed", "duration_ms": None, "votes": None, "error_type": None,
                                  "message": None, "report_refs": [], "shortcircuited": False}]}]}
    assert _json(records["manifest.json"]) == {"schema_version": 1, "run_id": run_id, "created_at": _Instant(created),
                                               "report_index": []}
    events = SqliteEventReader(reports / run_id / "events.db").records()
    # 到达时刻与退出时刻每次不同，不在比较之内；其余各项整份比对
    assert [(r.scope_id, r.kind, r.seq, r.event, r.exited and dataclasses.replace(r.exited, exited_at=None), r.reason)
            for r in events] == [
        (scope, "event", 1, ScopeStarted(scope_id=scope, session_id="echo-sess"), None, None),
        (scope, "event", 2, ScenarioStarted(scenario_id=scope), None, None),
        (scope, "event", 3, StepDone(scenario_id=scope, step_index=0, status=Status.PASSED), None, None),
        (scope, "event", 4, ScenarioDone(scenario_id=scope, status=Status.PASSED), None, None),
        (scope, "event", 5, ScopeDone(scope_id=scope, session_id="echo-sess"), None, None),
        (scope, "exit", None, None, TaskExited(scope_id=scope, exit_code=0, timed_out=False, exited_at=None), None)]
    dot = '<span class="dot" style="background:#1a7f37"></span>'
    assert _report_body(records["index.html"]) == (
        f'<body>\n<h1>运行报告</h1>\n<div class="summary">\n  <div>run_id: <code>{run_id}</code></div>\n'
        '  <div>总状态: <span class="status">passed</span> · 墙钟 <时长> · 成本 —</div>\n</div>\n<h2>判定明细（1 job）</h2>\n'
        f'<div class="job" id="node-j0"><div class="jobhd">{dot}<code>{scope}</code> <b>passed</b><div class="jobmeta">novaact · 墙钟 '
        f'<时长> · 会话 <code>echo-sess</code></div></div><ul class="scns"><li id="node-j0-s0">{dot}<span class="scn">{scope}</span> '
        f'passed <span class="t"><时长></span><ul class="steps"><li id="node-j0-s0-t0">{dot}<span class="stp">step[0]</span> passed '
        '<span class="t">?</span></li></ul></li></ul></div>\n<h2>报告产物（0）——引擎原生产物 + 每个 AI 步骤的证据</h2>\n'
        '<p class="empty">本次 run 无报告产物（纯确定性步骤既不产引擎报告、也不产 AI 步骤证据；判定明细见上）。</p>\n</body></html>\n')
