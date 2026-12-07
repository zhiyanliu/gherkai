"""本机 submit 经生产的 `_start_background` 起一个真实的后台推进进程，推进走完一个 run（ADR 0035 决策 3「本机 `submit`」）。

别的 submit 用例把后台推进进程换成线程（`_inline_children`）；这里不换：submit 在测试进程里经 `cli_exit` 执行，`_start_background` 照常
以 `-P`、新会话、`pass_fds` 与接在 fd 2 上的两条流起 `python -m gherkai_cli _reconcile`，子进程从继承来的环境里找 worker（指向本文件
写下的假 worker），建 run、回报、改接日志、推进到 run 结束、生成报告、退出。用例整份比对 submit 的出口，等到 run 目录上的生命期锁
放开（子进程退出时随之放开；出口比不上时同样等），再整份比对 reconcile.log 的全文与 run 目录的整份快照。
"""
from __future__ import annotations

import json
import re
import shlex
import sys
import time
from datetime import datetime, timedelta, timezone
from importlib import metadata
from pathlib import Path

import pytest

from gherkai_core.adapters.run_store import run_dir
from gherkai_core.wire import WORKER_PROTOCOL_VERSION

from _exits import Exit, File, cli_exit, json_doc, matching, matching_text, tree, typed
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


def _instant(since: datetime, until: datetime):
    """按要素比的时刻：带时区的 ISO 8601 时刻文字，落在 [since, until] 之内（时刻每次执行都不同）。"""
    def holds(text: str) -> bool:
        at = datetime.fromisoformat(text)
        return at.tzinfo is not None and since <= at <= until
    return matching(f"<{since.isoformat()} 与 {until.isoformat()} 之间的时刻>", holds)


# 按要素比的耗时：非负的浮点数（耗时每次执行都不同）
_DURATION = matching("<耗时>", lambda value: type(value) is float and value >= 0)


def _job(scope: str) -> dict:
    """demo.feature 唯一的 job（一个场景、一步 When "打开首页"）在记录里的写法。"""
    return {"scope_id": scope, "scope_name": "s", "engine": "novaact",
            "scenarios": [{"id": scope, "name": "s", "steps": [{"index": 0, "keyword": "When", "text": '"打开首页"'}]}],
            "assertion_votes": 1, "timeout_s": 300.0, "target": {"device": "desktop", "ui_kind": "web"}, "device_request": None}


def _record(entry: File):
    """被测代码写下的一个 JSON 记录文件（末尾没有换行），按 `json_doc` 读出。"""
    assert isinstance(entry, File), entry
    return json_doc(entry.data.decode("utf-8"), end="")


def _report_page(entry: File) -> str:
    """报告页的全文，各处时长写成 `<时长>`（每次执行不同）。"""
    return re.sub(r'(墙钟 |<span class="t">)\d+\.\ds', r"\1<时长>", entry.data.decode("utf-8"))


def _page_head(run_id: str) -> str:
    """报告页 `<body>` 之前的全文：标题带 run 标识，样式表按总状态取色（passed 是绿色）。"""
    return ('<!doctype html>\n<html lang="zh"><head><meta charset="utf-8">\n'
            f'<title>运行报告 {run_id}</title>\n'
            '<style>\n'
            '  body { font: 14px/1.5 -apple-system, system-ui, sans-serif; margin: 2rem; color: #1f2328; }\n'
            '  h1 { font-size: 1.2rem; }\n'
            '  h2 { font-size: 1rem; margin: 1.4rem 0 .5rem; }\n'
            '  .summary { padding: .6rem .9rem; border-left: 4px solid #1a7f37; background: #f6f8fa; margin: 1rem 0; }\n'
            '  .status { font-weight: 700; color: #1a7f37; text-transform: uppercase; }\n'
            '  .job { margin: .8rem 0; padding: .5rem .8rem; border: 1px solid #e1e4e8; border-radius: 6px; }\n'
            '  .jobhd b { text-transform: uppercase; font-size: .85em; }\n'
            '  .jobmeta { color: #57606a; font-size: .85em; margin: .2rem 0 .3rem 1.1rem; }\n'
            '  ul.scns, ul.steps { list-style: none; padding-left: 1.1rem; margin: .2rem 0; }\n'
            '  ul.steps { padding-left: 1.6rem; }\n'
            '  ul.scns li, ul.steps li { padding: .15rem 0; }\n'
            '  .scn { color: #1f2328; }\n'
            '  .stp { color: #57606a; }\n'
            '  .t { color: #8c959f; font-size: .85em; }\n'
            '  .votes { color: #0969da; font-size: .85em; }\n'
            '  .err { color: #cf222e; font-size: .85em; }\n'
            '  .note { color: #57606a; font-size: .85em; }\n'
            '  .taint { color: #9a6700; font-size: .85em; }\n'
            '  ul.refs { list-style: none; padding: 0; }\n'
            '  ul.refs li { padding: .35rem 0; border-bottom: 1px solid #eee; }\n'
            '  .dot { display: inline-block; width: .6rem; height: .6rem; border-radius: 50%; margin-right: .5rem; '
            'vertical-align: middle; }\n'
            '  .eng { color: #57606a; }\n'
            '  .kind { color: #8250df; font-size: .85em; }\n'
            '  code { background: #eff1f3; padding: .1rem .3rem; border-radius: 4px; }\n'
            '  .empty { color: #57606a; }\n'
            '  /* 判定明细树 ↔ 产物列表的双向关联：📎（树→产物）、↑（产物→树），点击平滑滚动 + 高亮落点 */\n'
            '  .clip, .uplink { text-decoration: none; font-size: .85em; }\n'
            '  .clip { color: #8250df; }\n'
            '  .uplink { color: #57606a; }\n'
            '  html { scroll-behavior: smooth; }\n'
            '  :target { background: #fff8c5; border-radius: 4px; box-shadow: 0 0 0 4px #fff8c5; }\n'
            '</style></head>\n')


@pytest.mark.real_filesystem
def test_local_submit_starts_a_real_background_advancer_that_finishes_the_run(tmp_path, monkeypatch):
    """submit 以 0 结束，标准输出是 run 标识一行，标准错误是计数行与已提交一行；后台推进进程在子进程里建 run、回报、推进到 passed、生成
    报告、退出。reconcile.log 为空（后台推进进程改接日志之后没有写字）。run 目录的整份快照：短锁文件、提交记录、运行态、这个 job 的
    判定明细、事件库（worker 发出的五条事件与退出记录）、报告页与报告清单（生命期锁在 run 目录本身上，没有单独的文件）。时刻、耗时与
    run 标识每次不同，按要素比。"""
    from gherkai_core.adapters.event_log import SqliteEventReader
    from gherkai_core.model import ScenarioDone, ScenarioStarted, ScopeDone, ScopeStarted, Status, StepDone
    from gherkai_core.project import EventRecord, TaskExited

    _novaact_worker(tmp_path, monkeypatch)
    feature = tmp_path / "demo.feature"
    feature.write_text('Feature: demo\n  Scenario: s\n    When "打开首页"\n', encoding="utf-8")
    scope = f"{feature}:2"
    reports = tmp_path / "reports"
    before = datetime.now(timezone.utc)
    got = cli_exit(["submit", str(feature), "--report-dir", str(reports)])
    # run 标识每次不同，按要素比：建立时刻（UTC，到秒）接 6 位十六进制；标准错误里的 run 标识与标准输出的是同一个
    run_id = got.out[:-1]
    try:
        assert typed(got) == Exit(0, matching_text(r"\d{8}T\d{6}Z-[0-9a-f]{6}\n"),
                                  "plan: 1 job(s)  (default_engine=novaact)\n已提交（本机后台推进中）。查进度："
                                  f"gherkai status {run_id} --backend local --report-dir {reports.resolve()}\n")
    finally:   # 比不上时也等后台推进进程退出，它不在用例结束之后还往 tmp_path 下写
        _wait_for_the_advancer_to_exit(reports / run_id)
    # 记录里的各个时刻都落在 submit 开始之前与后台推进进程退出之后的两次读钟之间
    after = datetime.now(timezone.utc)
    records = tree(reports / run_id)
    state = _record(records["run_state.json"])
    result_id = state.value["jobs"][0]["result_id"]
    assert {name: type(entry).__name__ for name, entry in records.items()} == {
        ".": "Dir", ".runstate.lock": "File", "events.db": "File", "index.html": "File", "jobs": "Dir",
        f"jobs/{result_id}.json": "File", "manifest.json": "File", "reconcile.log": "File", "run_meta.json": "File",
        "run_state.json": "File"}
    meta = _record(records["run_meta.json"])
    created = meta.value["created_at"]
    since = datetime.fromisoformat(created)
    assert (records[".runstate.lock"], records["reconcile.log"]) == (File(b""), File(b""))
    # 期限比创建时刻晚 1510 秒：这个 job 的预算 300 秒加上本机 submit 按 novaact 的停止宽限算出的尾段与一次性余量
    assert meta == {
        "schema_version": 2, "cli_version": metadata.version("gherkai"), "worker_protocol_version": 2,
        "run_id": run_id, "created_at": _instant(before, after), "deadline_at": (since + timedelta(seconds=1510)).isoformat(),
        "jobs": [_job(scope)], "extra_http_headers": None, "max_concurrency": 4, "steps_dir": None, "worker_variant": None,
        "worker_task_defs": None, "session_warmup_url": None}
    assert state == {
        "detached": True, "run_id": run_id, "status": "passed", "started_at": _instant(since, after),
        "ended_at": _instant(since, after), "high_water_mark": 5, "claim_count": 1,
        "jobs": [{"scope_id": scope, "status": "passed", "session_id": "echo-sess", "claimed_at": _instant(since, after),
                  "result_id": matching_text(r"[0-9a-f]{16}")}]}
    assert _record(records[f"jobs/{result_id}.json"]) == {
        "job": _job(scope), "status": "passed", "duration_ms": _DURATION, "total_tokens": None, "total_time_worked_s": None,
        "session_id": "echo-sess", "error_type": None, "message": None, "report_refs": [],
        "scenarios": [{"scenario_id": scope, "status": "passed", "duration_ms": _DURATION, "report_refs": [],
                       "steps": [{"index": 0, "status": "passed", "duration_ms": None, "votes": None, "error_type": None,
                                  "message": None, "report_refs": [], "shortcircuited": False}]}]}
    assert _record(records["manifest.json"]) == {"schema_version": 1, "run_id": run_id, "created_at": _instant(since, after),
                                               "report_index": []}
    # 到达时刻与退出时刻每次不同，按要素比：都在创建时刻与后台推进进程退出之后那次读钟之间；其余各项整份比对
    arrived = matching(f"<{created} 与 {after.isoformat()} 之间的到达时刻（秒）>",
                       lambda value: type(value) is float and since.timestamp() <= value <= after.timestamp())
    exited_at = matching(f"<{created} 与 {after.isoformat()} 之间的退出时刻>",
                         lambda value: type(value) is datetime and value.tzinfo is not None and since <= value <= after)

    def event(seq: int, payload) -> EventRecord:
        return EventRecord(scope_id=scope, kind="event", seq=seq, event=payload, emit_ts=arrived, exited=None, reason=None)

    assert typed(SqliteEventReader(reports / run_id / "events.db").records()) == [
        event(1, ScopeStarted(scope_id=scope, session_id="echo-sess", type="scope_started")),
        event(2, ScenarioStarted(scenario_id=scope, type="scenario_started")),
        event(3, StepDone(scenario_id=scope, step_index=0, status=Status.PASSED, votes=None, cost=None, error_type=None,
                          message=None, report_refs=(), type="step_done")),
        event(4, ScenarioDone(scenario_id=scope, status=Status.PASSED, report_refs=(), type="scenario_done")),
        event(5, ScopeDone(scope_id=scope, session_id="echo-sess", report_refs=(), status=None, error_type=None, message=None,
                           type="scope_done")),
        EventRecord(scope_id=scope, kind="exit", seq=None, event=None, emit_ts=None,
                    exited=TaskExited(scope_id=scope, exit_code=0, timed_out=False, reason=None, exited_at=exited_at,
                                      truncation=None),
                    reason=None)]
    dot = '<span class="dot" style="background:#1a7f37"></span>'
    assert _report_page(records["index.html"]) == _page_head(run_id) + (
        f'<body>\n<h1>运行报告</h1>\n<div class="summary">\n  <div>run_id: <code>{run_id}</code></div>\n'
        '  <div>总状态: <span class="status">passed</span> · 墙钟 <时长> · 成本 —</div>\n</div>\n<h2>判定明细（1 job）</h2>\n'
        f'<div class="job" id="node-j0"><div class="jobhd">{dot}<code>{scope}</code> <b>passed</b><div class="jobmeta">novaact · 墙钟 '
        f'<时长> · 会话 <code>echo-sess</code></div></div><ul class="scns"><li id="node-j0-s0">{dot}<span class="scn">{scope}</span> '
        f'passed <span class="t"><时长></span><ul class="steps"><li id="node-j0-s0-t0">{dot}<span class="stp">step[0]</span> passed '
        '<span class="t">?</span></li></ul></li></ul></div>\n<h2>报告产物（0）——引擎原生产物 + 每个 AI 步骤的证据</h2>\n'
        '<p class="empty">本次 run 无报告产物（纯确定性步骤既不产引擎报告、也不产 AI 步骤证据；判定明细见上）。</p>\n</body></html>\n')
