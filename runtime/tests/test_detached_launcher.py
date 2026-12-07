"""SubprocessLauncher + reconcile loop 真实运行集成测试（ADR 0034 本机后端）。

**真 spawn echo_worker 子进程**（不产生 AWS 费用，但真 fd3/真退出码/真 SQLite）——这是「绿≠对」里该真实运行的：
launcher 读真 fd3 落 SQLite、真 handle.wait() 拿退出码写 task_exited、reconcile loop 真推进到终态。
纯逻辑部分（project/plan_next/条件写）已在 core 单测覆盖；此处补 launcher 接线的真进程边界。

复用 core/tests/fixtures/echo_worker.py（WORKER_MODE=pass/crash 控制行为）。
"""
from __future__ import annotations

import json
import os
import signal
import sqlite3
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from gherkai_core.adapters.event_log import SqliteEventLog
from gherkai_core.adapters.result_store.local import LocalResultStore
from gherkai_core.adapters.run_store.local import LocalRunStore
from gherkai_core.adapters.subprocess_engine import SubprocessEngine
from gherkai_core.model import (Job, JobResult, JobState, RunMeta, RunState, Scenario, ScenarioResult, ScopeStarted, Status, Step,
                                StepResult, Votes)
from gherkai_core.persist import result_without_record
from gherkai_core.project import DEADLINE_TIMEOUT_MESSAGE, TRUNCATION_CHECK_HINT, EventRecord, TaskExited
from gherkai_core.run_status import RUN_ENDINGS, CommitOutcome
from gherkai_core.serialize import instant_from_iso, instant_to_iso
from gherkai_core.wire import WORKER_PROTOCOL_VERSION

from gherkai_runtime.detached import SubprocessLauncher, run_reconcile_loop

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli" / "tests"))
from _exits import Raised, json_doc, matching, matching_text, outcome, spawns, tree, typed  # noqa: E402

# 运行期限规则不介入的用例统一用的期限：远在任何真实时刻与假墙钟之后
_FAR = "2999-01-01T00:00:00+00:00"

# echo_worker：core 的测试 fixture（真 worker 的假替身，吐 ADR 0024 事件到 fd3）
_ECHO = str(Path(__file__).resolve().parents[2] / "core" / "tests" / "fixtures" / "echo_worker.py")


def _echo_resolver(mode: str):
    """按 WORKER_MODE 起 echo_worker 的 SubprocessEngine，包成 resolver（所有 engine 名都映射到它）。"""
    env = {**os.environ, "WORKER_MODE": mode}
    engine = SubprocessEngine(cmd=[sys.executable, _ECHO], env=env)
    return lambda _name: engine


def _job(sid: str, timeout_s: float = 600.0) -> Job:  # 运行定义里的预算恒为有限正数（ADR 0054 决策十）
    return Job(scope_id=sid, scope_name=sid, engine="novaact", timeout_s=timeout_s,
               scenarios=(Scenario(id=f"{sid}:0", name="sc", steps=(
                   Step(0, "Given", '"https://x"'), Step(1, "When", "搜索"), Step(2, "Then", "进入"),
               )),))


# 注入确定性墙钟（避免真时钟；这里固定即可，期限远在其后）。固定的墙钟下截止时刻永远不到，用例里的 worker 都自行结束
def _now():
    return datetime(2026, 7, 19, tzinfo=timezone.utc)


def _one_hour_later():
    return datetime(2026, 7, 19, 1, tzinfo=timezone.utc)


def _wait_until(predicate, timeout_s: float = 10.0) -> None:
    """轮询到 predicate 成立；超时即让用例失败，不挂住。"""
    deadline = time.monotonic() + timeout_s
    while not predicate():
        assert time.monotonic() < deadline, "等待的条件没有出现"
        time.sleep(0.01)


def _setup(tmp_path, holder, mode, *sids, timeout_s: float = 600.0, clock=_now, deadline_at: str = _FAR,
           log: SqliteEventLog | None = None, resolver=None, jobs: tuple[Job, ...] | None = None):
    """建一个 run 与它的启动器。holder 收下建 run 时持生命期锁的描述符（用例传 `lock_holder` 夹具，用例结束时关闭）。clock 是
    启动器的截止时刻检查读的墙钟，用例须把同一个时钟交给推进循环（组合根两处注入的也是同一个读取点）：截止时刻由推进循环取的认领
    时刻算出，两处时钟不同就比较不出意义。log 与 resolver 不给时用 run 目录旁的真实事件库与按 mode 起 echo_worker 的引擎。jobs
    给出时运行定义用这几个 job（sids 不再用），否则按 sids 与 timeout_s 构造。"""
    jobs = jobs if jobs is not None else tuple(_job(s, timeout_s=timeout_s) for s in sids)
    meta = RunMeta(run_id="run-1", created_at="t0", jobs=jobs, deadline_at=deadline_at, worker_protocol_version=WORKER_PROTOCOL_VERSION)
    log = log if log is not None else SqliteEventLog(tmp_path / "events.db")
    store = LocalRunStore(tmp_path, lock_holder=holder)
    store.create_run(meta, RunState(run_id="run-1", status=Status.PENDING,
                                    jobs={j.scope_id: JobState(j.scope_id, Status.PENDING) for j in jobs},
                                    started_at="t0", high_water_mark=0))
    # 测试显式给短 grace（echo_worker 收 SIGTERM 即协作退）；生产由组合根注 compose.engine_min_grace，参数无缺省
    launcher = SubprocessLauncher(resolver or _echo_resolver(mode), log, min_grace_fn=lambda _engine: 1.0, clock=clock,
                                  run_id="run-1", report_dir=tmp_path)
    return meta, log, store, launcher


def test_single_job_passes_end_to_end(tmp_path, lock_holder):
    """真 spawn echo_worker(pass) → 事件落 SQLite → reconcile loop 推进到 passed 终态。"""
    meta, log, store, launcher = _setup(tmp_path, lock_holder, "pass", "a")
    run_reconcile_loop("run-1", meta, log, store, launcher, max_concurrency=1,
                       poll_interval_s=0.05, clock=_now, result_store=LocalResultStore(tmp_path))
    state = store.load_run_state("run-1")
    assert state.status == Status.PASSED
    assert state.jobs["a"].status == Status.PASSED
    assert state.ended_at == "2026-07-19T00:00:00+00:00"
    # 事件真落了 SQLite（scope_started + 各 step_done + scope_done）
    recs = log.records()
    assert any(r.kind == "event" for r in recs)
    assert any(r.kind == "exit" and r.exited.exit_code == 0 for r in recs)


def test_two_jobs_concurrency_one(tmp_path, lock_holder):
    """max_concurrency=1：两 job 串行推进、都 passed。验 loop 起完一个再起下一个。"""
    meta, log, store, launcher = _setup(tmp_path, lock_holder, "pass", "a", "b")
    run_reconcile_loop("run-1", meta, log, store, launcher, max_concurrency=1,
                       poll_interval_s=0.05, clock=_now, result_store=LocalResultStore(tmp_path))
    state = store.load_run_state("run-1")
    assert state.status == Status.PASSED
    assert state.jobs["a"].status == Status.PASSED
    assert state.jobs["b"].status == Status.PASSED


def test_job_timeout_stops_worker_and_attributes_timeout(tmp_path, lock_holder):
    """job timeout local enforce 真实运行（ADR 0034「job timeout」节）：silent worker 卡死不吐新事件、不自退——
    launcher 的截止时刻检查按墙钟到点协作停（SIGTERM→echo 干净地以退出码 0 退出）→ task_exited(timed_out=True)
    → project 判 ERROR + error_type=timeout。**协作停后退出码 0 也不误判 passed**（timed_out 短路内容判定）。"""
    from gherkai_core.project import project_full
    from gherkai_runtime import compose

    meta, log, store, launcher = _setup(tmp_path, lock_holder, "silent", "a", timeout_s=0.5, clock=compose.now)
    run_reconcile_loop("run-1", meta, log, store, launcher, max_concurrency=1,
                       poll_interval_s=0.05, clock=compose.now, result_store=LocalResultStore(tmp_path))
    state = store.load_run_state("run-1")
    assert state.status == Status.ERROR
    assert state.jobs["a"].status == Status.ERROR
    exits = [r for r in log.records() if r.kind == "exit"]
    assert len(exits) == 1 and exits[0].exited.timed_out is True
    claimed = {"a": instant_from_iso(state.jobs["a"].claimed_at)}
    assert exits[0].exited.exited_at > claimed["a"]  # 启动器记下它看到 worker 退出的那一刻（同一个注入的墙钟）
    [jr] = project_full(meta, log.records(), claimed_at=claimed)
    assert jr.error_type == "timeout"  # 归因链端到端（真进程边界）
    assert jr.session_id == "echo-sess"  # 血缘仍从 scope_started 捕获（超时不丢会话线索）


def test_grace_query_failure_never_spawns_a_worker(tmp_path, lock_holder):
    """grace 下限现在要 spawn 一次 worker 自述才能取得、**会抛**（ADR 0024「引擎自报下限」：旧 worker 不认入口 /
    定位不到 / 答非契约）——launch 必须问在起 worker **之前**：抛在 run_scope 之后就是「worker 已起、_pump 没起」，
    tick 的 launch 失败补偿（退出码未知的退出记录）以「进程没起」为前提，那时留下的是没人读 fd3、没人 wait、
    没人 stop 的孤儿 worker（真会话真计费）。这里钉：min_grace_fn 抛 → run_scope 零调用、job 经补偿收敛 ERROR。"""
    meta, log, store, _ = _setup(tmp_path, lock_holder, "pass", "a", timeout_s=60.0)
    spawned: list[str] = []
    real_engine = _echo_resolver("pass")("novaact")

    class _Spy:
        def run_scope(self, job, **kw):
            spawned.append(job.scope_id)
            return real_engine.run_scope(job, **kw)

    def _old_worker(_engine: str) -> float:
        raise RuntimeError("引擎 novaact 的能力自述超时（60s）")  # 旧 worker 不认 --capabilities 的真实形态之一，照 compose 的写法

    launcher = SubprocessLauncher(lambda _name: _Spy(), log, min_grace_fn=_old_worker, clock=_now,
                                  run_id="run-1", report_dir=tmp_path)
    run_reconcile_loop("run-1", meta, log, store, launcher, max_concurrency=1,
                       poll_interval_s=0.05, clock=_now, result_store=LocalResultStore(tmp_path))
    assert spawned == []  # 下限取不到 → 一个 worker 都没起（无孤儿）
    state = store.load_run_state("run-1")
    assert state.status == Status.ERROR
    exits = [r for r in log.records() if r.kind == "exit"]
    assert len(exits) == 1 and exits[0].exited.exit_code is None
    assert exits[0].exited.reason == "起 worker 失败：引擎 novaact 的能力自述超时（60s）"


def test_crash_worker_finalizes_error(tmp_path, lock_holder):
    """echo_worker(crash) 非 0 退出 → task_exited 带非0 → project 判 error → 终态写记下 error，run 随之为 error（机制二真实运行）。"""
    meta, log, store, launcher = _setup(tmp_path, lock_holder, "crash", "a")
    run_reconcile_loop("run-1", meta, log, store, launcher, max_concurrency=1,
                       poll_interval_s=0.05, clock=_now, result_store=LocalResultStore(tmp_path))
    state = store.load_run_state("run-1")
    assert state.status == Status.ERROR
    # task_exited 记了真实非 0 退出码
    exits = [r for r in log.records() if r.kind == "exit"]
    assert len(exits) == 1 and exits[0].exited.exit_code != 0


def test_report_is_generated_from_the_record_after_the_commit(tmp_path, lock_holder):
    """这一方的写使 run 成为终态之后，推进循环从记录生成报告、只生成一次（ADR 0034 机制三「run 级状态只进不退」条④）：报告里
    run 与 job 的状态就是记录里的运行态；两个 job 的终态各点名一份判定明细（两个标识不同，文件名只由标识构成），报告附上的正是
    按标识读回的那两份（ADR 0030 决定三「点名」条；两个 job 在哪一轮得出结果随真实进程的时序而定，读法不因此不同）；run 级墙钟由
    运行态的开始与结束时刻算出。"""
    from gherkai_core.project import run_duration_ms
    from gherkai_runtime import compose

    # 真时钟（非 _now 常量）：开始与结束两个时刻都要能解析，墙钟才有值
    meta = RunMeta(run_id="run-1", created_at=compose.now_iso(), jobs=(_job("a"), _job("b")), deadline_at=_FAR,
                   worker_protocol_version=WORKER_PROTOCOL_VERSION)
    log = SqliteEventLog(tmp_path / "events.db")
    store = LocalRunStore(tmp_path, lock_holder=lock_holder)
    store.create_run(meta, RunState(run_id="run-1", status=Status.PENDING,
                                    jobs={s: JobState(s, Status.PENDING) for s in ("a", "b")},
                                    started_at=compose.now_iso(), high_water_mark=0))
    launcher = SubprocessLauncher(_echo_resolver("pass"), log, min_grace_fn=lambda _engine: 1.0, clock=compose.now,
                                  run_id="run-1", report_dir=tmp_path)
    reports = _CapturingReports()
    run_reconcile_loop("run-1", meta, log, store, launcher, max_concurrency=2, poll_interval_s=0.05, clock=compose.now,
                       result_store=LocalResultStore(tmp_path), report_store=reports)

    recorded = store.load_run_state("run-1")
    [result] = reports.results
    assert result.run_id == "run-1"
    assert result.state == recorded and result.status == Status.PASSED  # 状态取记录
    assert [o.scope_id for o in result.jobs] == ["a", "b"]  # 按运行定义的次序列出全部 job
    assert [(d.scope_id, d.status) for d in result.details] == [("a", Status.PASSED), ("b", Status.PASSED)]
    named = {sid: recorded.jobs[sid].result_id for sid in ("a", "b")}
    assert None not in named.values() and named["a"] != named["b"]
    assert sorted(p.name for p in (tmp_path / "run-1" / "jobs").iterdir()) == sorted(f"{rid}.json" for rid in named.values())
    saved = LocalResultStore(tmp_path)
    assert list(result.details) == [saved.load_job_result("run-1", named[sid]) for sid in ("a", "b")]
    assert result.duration_ms is not None and result.duration_ms == run_duration_ms(recorded)


def test_loop_ends_normally_when_the_record_read_for_the_report_fails(tmp_path, lock_holder):
    """为生成报告而读运行态的那一次失败，不击穿已到终态的 run（ADR 0030 决定三「ReportStore.write 失败隔离」框，ADR 0034 机制三
    「run 级状态只进不退」条④）。

    这次读发生在这一方的终态写**之后**，落盘读会因 IO 错、文件写坏而抛。原样抛出去意味着 run 已到终态、报告没有生成，推进进程
    却按推进失败退出、给出推进失败的说明。所以循环正常返回；报告从记录组装，读不到记录就不生成；终态写本身不受影响。云端推进侧
    做法相同，两个宿主各一条护栏。
    """
    from gherkai_core.model import TERMINAL_STATUSES
    from gherkai_runtime import compose

    class _FailsOnTerminalRead:
        """代理真 RunStore：run 已终态时的 load_run_state（即为生成报告而读的那次）抛 OSError，其余原样转发。"""

        def __init__(self, inner):
            self._inner = inner
            self.raised = 0

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def load_run_state(self, run_id):
            state = self._inner.load_run_state(run_id)
            if state is not None and state.status in TERMINAL_STATUSES:
                self.raised += 1
                raise OSError("run_state.json 读坏了")
            return state

    meta, log, inner, launcher = _setup(tmp_path, lock_holder, "pass", "a")
    store, reports = _FailsOnTerminalRead(inner), _CapturingReports()

    # 不抛是第一件要钉的事（把这次读挪出失败隔离即 OSError 原样抛出）
    run_reconcile_loop("run-1", meta, log, store, launcher, max_concurrency=1,
                       poll_interval_s=0.05, clock=_now, result_store=LocalResultStore(tmp_path), report_store=reports)

    assert store.raised == 1                    # 失败确实落在为生成报告而读的那一次上
    assert reports.results == []                # 读不到记录就不生成报告
    assert inner.load_run_state("run-1").status == Status.PASSED  # 终态写本身不受影响


class _RecordingReports:
    def __init__(self) -> None:
        self.written: list[str] = []

    def write(self, run_id, result, *, created_at):
        self.written.append(run_id)


class _BoundedReads:
    """代理真 RunStore：按标识读运行态（两种读法合计）超过上限即抛，推进循环不结束时用例以失败结束而不是挂住。"""

    def __init__(self, inner, limit: int) -> None:
        self._inner, self._limit, self.reads = inner, limit, 0

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def _count(self) -> None:
        self.reads += 1
        if self.reads > self._limit:
            raise RuntimeError("推进循环没有结束")

    def load_run_state(self, run_id):
        self._count()
        return self._inner.load_run_state(run_id)

    def load_run_state_unless_finished(self, run_id):
        self._count()
        return self._inner.load_run_state_unless_finished(run_id)


def test_loop_ends_on_a_run_ended_by_a_settling_ending_without_report(tmp_path, lock_holder):
    """已由处置的结束写结束的 run（每个 job 都没有启动、记 skipped，run 为 aborted）：本机推进循环读到既有终态，第一轮即退出，不起
    worker、不写报告、不改运行态（ADR 0034 机制三④）。

    不判停时，这个 run 没有 pending 也没有 running 的 job，推进决策没有任何动作，每一轮都返回继续推进，循环永不结束。这里用读次数
    上限把「不结束」变成有界失败。"""
    meta, log, inner, _ = _setup(tmp_path, lock_holder, "pass", "a", "b")
    assert inner.end_run("run-1", RUN_ENDINGS["settle-advancer-exited"], ended_at="2026-07-19T00:00:00+00:00") is True
    before = inner.load_run_state("run-1")
    assert before.status == Status.ABORTED and {js.status for js in before.jobs.values()} == {Status.SKIPPED}  # 构造的前提
    spawned: list[str] = []
    launcher = SubprocessLauncher(lambda _name: spawned.append(_name), log, min_grace_fn=lambda _engine: 1.0, clock=_now,
                                  run_id="run-1", report_dir=tmp_path)
    store, reports = _BoundedReads(inner, limit=20), _RecordingReports()

    run_reconcile_loop("run-1", meta, log, store, launcher, max_concurrency=2,
                       poll_interval_s=0.01, clock=_now, result_store=LocalResultStore(tmp_path), report_store=reports)

    assert store.reads == 1            # 一轮即停
    assert spawned == [] and reports.written == []
    assert inner.load_run_state("run-1") == before


def test_loop_ends_without_report_when_its_commit_is_lost(tmp_path, lock_holder):
    """终态写写不成（并发推进器先写下了同样的终态，run 已结束）：循环照样结束，但不写报告——报告只由使 run 成为终态的一方生成
    （ADR 0054 决策二后台推进条「收尾与报告」）；库中终态是先写下的那一份（ADR 0034 机制三「run 级状态只进不退」条④）。"""

    class _LosesCommit:
        def __init__(self, inner) -> None:
            self._inner = inner
            self.results: list[CommitOutcome] = []

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def commit_job_states(self, run_id, job_states, *, ended_at):
            self._inner.commit_job_states(run_id, job_states, ended_at="other")  # 另一推进器先写下
            self.results.append(self._inner.commit_job_states(run_id, job_states, ended_at=ended_at))
            return self.results[-1]

    meta, log, inner, launcher = _setup(tmp_path, lock_holder, "pass", "a")
    store, reports = _LosesCommit(inner), _RecordingReports()
    run_reconcile_loop("run-1", meta, log, store, launcher, max_concurrency=1,
                       poll_interval_s=0.05, clock=_now, result_store=LocalResultStore(tmp_path), report_store=reports)
    assert store.results == [CommitOutcome.ALREADY_ENDED]
    assert reports.written == []
    state = inner.load_run_state("run-1")
    assert state.status == Status.PASSED and state.ended_at == "other"


def test_loop_does_not_rewrite_the_report_of_a_committed_run(tmp_path, lock_holder):
    """另一个推进器已提交终态并写过报告之后，本机推进循环读到既有终态即退出，不重写报告、不改运行态
    （ADR 0034 机制三「run 级状态只进不退」条④）。job 全为终态、事件完整，若照旧走收尾路径就能重写出一份报告，
    所以本例区分得出「读到既有终态时不写报告」。第二个循环经读次数上限代理，循环不结束时本例以失败结束而不是挂住。"""
    meta, log, store, launcher = _setup(tmp_path, lock_holder, "pass", "a")
    first = _RecordingReports()
    run_reconcile_loop("run-1", meta, log, store, launcher, max_concurrency=1,
                       poll_interval_s=0.05, clock=_now, result_store=LocalResultStore(tmp_path), report_store=first)
    assert first.written == ["run-1"]
    before = store.load_run_state("run-1")
    assert before.status == Status.PASSED

    again, bounded = _RecordingReports(), _BoundedReads(store, limit=20)
    run_reconcile_loop("run-1", meta, log, bounded, launcher, max_concurrency=1,
                       poll_interval_s=0.01, clock=_one_hour_later, result_store=LocalResultStore(tmp_path),
                       report_store=again)

    assert bounded.reads == 1          # 一轮即停

    assert again.written == []
    assert store.load_run_state("run-1") == before


# ---------- 本机推进的装配：后台推进进程经 `assemble_local_run`（ADR 0034）----------

def _def(run_id: str, **fields) -> RunMeta:
    """一个单 job 的运行定义，其余字段按参数。"""
    return RunMeta(run_id=run_id, created_at="t0", jobs=(_job("a"),), deadline_at=_FAR,
                   worker_protocol_version=WORKER_PROTOCOL_VERSION, **fields)


def _assembled(holder, tmp_path, meta: RunMeta, *, region=None, profile=None):
    """建好这个 run（后台推进进程在建 run 之后装配），再经 `assemble_local_run` 装配，返回 `LocalAdvancer`。"""
    from gherkai_core.persist import initial_run_state
    from gherkai_runtime import detached

    LocalRunStore(tmp_path, lock_holder=holder).create_run(meta, initial_run_state(meta, started_at="t0"))
    return detached.assemble_local_run(meta, str(tmp_path), region=region, profile=profile, cli_version="1.5.0")


def test_assembly_resolves_region_like_foreground(tmp_path, monkeypatch, lock_holder):
    """region 走与前台 run 相同的解析链（ADR 0016 决策 C）：不显式给 --region 时 env/profile config 兜底、
    落实成字符串注入 worker env——曾原样透传 None：worker 里 AgentCore validate_region 见 None 即崩
    （exit 1 零事件，detached 实际运行复现）。"""
    monkeypatch.setenv("AWS_REGION", "us-test-9")
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    parts = _assembled(lock_holder, tmp_path, _def("run-r"), region=None, profile=None)
    # 解析结果最终注进各引擎 worker 的 spawn env（与前台 run 同一注入面）
    assert parts.launcher._resolver("novaact")._env.get("AWS_REGION") == "us-test-9"


def test_assembly_goes_through_resolve_aws_identity(tmp_path, monkeypatch, lock_holder):
    """后台装配与前台 run 共用**同一个** region/profile 解析实现（ADR 0016 决策 C）：装配不自写一份。

    换掉 `compose.resolve_aws_identity` 即换掉后台这条链——两处各写一份时，改一处漏一处就让同一个 run 在
    提交进程与后台宿主下注入不同的 AWS_REGION/AWS_PROFILE。
    """
    from gherkai_runtime import compose

    seen = []

    def _fake_identity(region, profile):
        seen.append((region, profile))
        return "us-test-1", "prof-x"

    monkeypatch.setattr(compose, "resolve_aws_identity", _fake_identity)
    parts = _assembled(lock_holder, tmp_path, _def("run-id"), region=None, profile=None)
    assert seen == [(None, None)]  # 入参原样交给唯一实现，不在装配里预处理
    eng = parts.launcher._resolver("novaact")  # 解析结果最终注进 worker spawn env
    assert eng._env.get("AWS_REGION") == "us-test-1"
    assert eng._env.get("AWS_PROFILE") == "prof-x"


def test_assembly_injects_run_id_to_both_engines(tmp_path, monkeypatch, lock_holder):
    """本 run 的 id 经 env RUN_ID 注给两个 worker（ADR 0024「run_id + scope_id 注入 worker」条）：后台推进进程经这里起 worker，
    worker 用它编码会话名的 run 段（ADR 0051 决策 3、4），缺了它两个 worker 都在建会话前以 1 退出。
    取值是被推进的这个 run，宿主 shell 里残留的同名值不得越过它；本机只注 RUN_ID，不注 SCOPE_ID，事件出口仍是 fd 态。"""
    monkeypatch.setenv("RUN_ID", "host-run")
    # Midscene worker 经定位链第一级指到占位命令：本例只看 spawn env，不起进程，也不依赖本机有没有构建过 Midscene worker
    monkeypatch.setenv("GHERKAI_WORKER_MIDSCENE_CMD", "node /fake/midscene-worker.mjs")
    monkeypatch.delenv("GHERKAI_WORKER_MIDSCENE_CWD", raising=False)
    parts = _assembled(lock_holder, tmp_path, _def("run-id-x"), region="us-east-1")
    for engine in ("novaact", "midscene"):
        env = parts.launcher._resolver(engine)._env
        assert env is not None and env["RUN_ID"] == "run-id-x", engine
        assert "SCOPE_ID" not in env, engine


def test_assembly_takes_steps_dir_from_definition(tmp_path, monkeypatch, lock_holder):
    """使用方 step 目录随 definition 走：装配取 meta.steps_dir、经 env 注给 worker，**绝不重解析 `./steps`**（ADR 0037 决策 4）——
    按装配时的工作目录重解析，用到的确定性 step 集就可能与定义里记下的不同、判定不可复现。
    """
    # 宿主 CWD 下另有一个 ./steps：必须**不被**用上（definition 是唯一真源）
    (tmp_path / "steps").mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GHERKAI_STEPS_DIR", raising=False)
    parts = _assembled(lock_holder, tmp_path, _def("run-s", steps_dir="/abs/user/steps"), region="us-east-1")
    assert parts.launcher._resolver("novaact")._env["GHERKAI_STEPS_DIR"] == "/abs/user/steps"


def test_assembly_no_steps_dir_when_definition_has_none(tmp_path, monkeypatch, lock_holder):
    """对偶（防「恒注入」假绿）：definition 无 steps_dir（未给/云端后端）时装配不注入该 env，即便宿主 CWD 下恰好有个 `./steps`
    （宿主不重解析约定）。"""
    (tmp_path / "steps").mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GHERKAI_STEPS_DIR", raising=False)
    parts = _assembled(lock_holder, tmp_path, _def("run-n"), region="us-east-1")
    assert "GHERKAI_STEPS_DIR" not in parts.launcher._resolver("novaact")._env


def test_assembly_host_env_steps_dir_does_not_leak(tmp_path, monkeypatch, lock_holder):
    """宿主 shell 的 GHERKAI_STEPS_DIR **不得**越过 definition（装配一律取 definition 里的值）。

    与 `test_assembly_no_steps_dir_when_definition_has_none` 的区别正是漏检面：那条先 delenv 该 env，
    恰好绕开继承路径。真实形态是提交时没有确定性 step（definition steps_dir=None），而后台推进进程继承的环境里导出了该 env——
    若组合根只做加法，worker 会加载那个目录，本 run 的确定性 step 集与 definition 不符、判定不可复现。
    """
    monkeypatch.setenv("GHERKAI_STEPS_DIR", "/host/inherited/steps")
    monkeypatch.setenv("GHERKAI_NO_ARTIFACTS", "1")
    parts = _assembled(lock_holder, tmp_path, _def("run-leak"), region="us-east-1")
    env = parts.launcher._resolver("novaact")._env
    assert env is not None  # 本路径恒注入产物落点，env 必非 None
    assert "GHERKAI_STEPS_DIR" not in env
    assert "GHERKAI_NO_ARTIFACTS" not in env  # 同为组合根拥有的键（产物开关也随 definition 走）


def test_run_state_timestamps_share_one_format(tmp_path, lock_holder):
    """RunState 内时间戳**格式统一**（ADR 0034「时钟也只一份」）：submit 侧写的 started_at 与推进器写的
    claimed_at/ended_at 出自同一个 `compose.now_iso`——曾各宿主一份 `_now_iso`、两种 ISO 格式并存
    （`+00:00` vs `…Z`），`status --json` 的机读消费者被迫兼容两种。故本例用真时钟（非 fake），
    逐字比对「解析回来再 isoformat 是否原样」——任一宿主退回 `strftime` 的 `…Z` 写法即失败。
    """
    from gherkai_runtime import compose

    meta = RunMeta(run_id="run-1", created_at=compose.now_iso(), jobs=(_job("a"),), deadline_at=_FAR,
                   worker_protocol_version=WORKER_PROTOCOL_VERSION)
    log = SqliteEventLog(tmp_path / "events.db")
    store = LocalRunStore(tmp_path, lock_holder=lock_holder)
    store.create_run(meta, RunState(run_id="run-1", status=Status.PENDING,
                                    jobs={"a": JobState("a", Status.PENDING)},
                                    started_at=compose.now_iso(), high_water_mark=0))
    launcher = SubprocessLauncher(_echo_resolver("pass"), log, min_grace_fn=lambda _engine: 1.0, clock=compose.now,
                                  run_id="run-1", report_dir=tmp_path)
    run_reconcile_loop("run-1", meta, log, store, launcher, max_concurrency=1,
                       poll_interval_s=0.05, clock=compose.now, result_store=LocalResultStore(tmp_path))
    state = store.load_run_state("run-1")
    stamps = {"created_at": meta.created_at, "started_at": state.started_at,
              "ended_at": state.ended_at, "claimed_at": state.jobs["a"].claimed_at}
    assert all(stamps.values()), stamps  # 三个写者都真写了（否则断言空转）
    for name, ts in stamps.items():
        assert ts == instant_from_iso(ts).isoformat(), f"{name}={ts} 与 compose.now_iso 格式不同"


def test_assembly_takes_session_warmup_url_from_definition(tmp_path, monkeypatch, lock_holder):
    """预热地址随 definition 走（ADR 0051 决策 13）：装配取运行定义里的值、注进两个引擎的 worker env；宿主进程继承的同名值不算
    （同一个 run 在各宿主下要用同一个值）。"""
    url = "https://t.ngrok-free.app/.well-known/gherkai-tunnel-auth?gherkai_tunnel_token=" + "a" * 32
    meta = _def("run-w", extra_http_headers=(("ngrok-skip-browser-warning", "1"),), session_warmup_url=url)
    monkeypatch.setenv("GHERKAI_SESSION_WARMUP_URL", "https://leaked/.well-known/gherkai-tunnel-auth?gherkai_tunnel_token=x")
    monkeypatch.setenv("AWS_REGION", "us-test-9")
    monkeypatch.setenv("GHERKAI_WORKER_MIDSCENE_CMD", "node /nonexistent/midscene.mjs")  # 不找真 worker、只看注入面
    launcher = _assembled(lock_holder, tmp_path, meta, region=None, profile=None).launcher
    for engine in ("novaact", "midscene"):
        env = launcher._resolver(engine)._env
        assert env["GHERKAI_SESSION_WARMUP_URL"] == url, engine
        assert env["GHERKAI_EXTRA_HTTP_HEADERS"] == '{"ngrok-skip-browser-warning": "1"}', engine


def test_the_assembled_run_store_cannot_create_a_run(tmp_path, lock_holder):
    """装配出的 RunStore 不带锁的持有者（ADR 0030 决定四「持锁的描述符交给注入的持有者」条）：后台推进进程的 run 在装配之前已经
    建好、锁在建它时交出的持有者手里，不经这个存储建 run。用它建一个新 run 即 RuntimeError，报告目录里只有原来那个 run 的目录；推进的
    写照常经它落下。"""
    from gherkai_core.persist import initial_run_state

    parts = _assembled(lock_holder, tmp_path, _def("run-a"), region="us-east-1")
    other = _def("run-b")
    assert (outcome(parts.run_store.create_run, other, initial_run_state(other, started_at="t0")), os.listdir(tmp_path)) == (
        Raised(RuntimeError, "这个 LocalRunStore 没有注入锁的持有者，不能建 run：只有推进 run 的进程构造带持有者的 store"), ["run-a"])
    assert parts.run_store.try_claim_job("run-a", "a", claimed_at="2026-07-19T00:00:00+00:00") is True


# ---------- 本机后台推进进程：用自己生成的运行定义装配与推进（ADR 0035 决策 3「本机 `submit`」）----------


def test_assemble_local_run_starts_no_child_process(tmp_path, monkeypatch, lock_holder):
    """装配不启动子进程：后台推进进程在回报 submit 之前调用它，回报之前起的子进程会继承接在 submit 标准错误上的描述符，经管道捕获
    submit 输出的调用方要等那个子进程退出才读到文件结束（ADR 0035 决策 3「输出」）。装配期间起任何进程都被拒绝（`spawns(refuse=…)`），
    装配照常：事件库已建成，两个引擎都装配好、注入面带着这个 run，一个进程也没有起，停止宽限的查询（要起一次 worker 自述）也没有在
    装配期间调用。"""
    from gherkai_core.persist import initial_run_state
    from gherkai_runtime import compose, detached

    meta = _def("run-p", max_concurrency=1)
    LocalRunStore(tmp_path, detached=True, lock_holder=lock_holder).create_run(
        meta, initial_run_state(meta, started_at="t0"))
    monkeypatch.setenv("AWS_REGION", "us-test-9")
    monkeypatch.setenv("GHERKAI_WORKER_NOVAACT_CMD", f"{sys.executable} {_ECHO}")
    monkeypatch.setenv("GHERKAI_WORKER_MIDSCENE_CMD", "node /fake/midscene-worker.mjs")
    grace_queries: list[str] = []
    monkeypatch.setattr(compose, "engine_min_grace", lambda engine, **kw: grace_queries.append(engine) or 1.0)
    with spawns(refuse="装配期间不应启动子进程") as spawned:
        parts = detached.assemble_local_run(meta, str(tmp_path), region=None, profile=None, cli_version="1.5.0")

    assert (spawned, compose.events_db_path(tmp_path, "run-p").is_file(), grace_queries) == ([], True, [])
    for engine in ("novaact", "midscene"):
        assert parts.launcher._resolver(engine)._env["RUN_ID"] == "run-p", engine


def test_assemble_local_run_hands_the_cli_version_to_the_worker_lookups(tmp_path, monkeypatch, lock_holder):
    """命令行工具自己的发行版本由后台推进进程传入（ADR 0037 决策 7 开头一段：由调用点传入），装配把它交给引擎的定位链（第四级取哪一份
    worker 包）与停止宽限的查询（launch 时才问）。"""
    from gherkai_core.persist import initial_run_state
    from gherkai_runtime import compose, detached

    meta = _def("run-v", max_concurrency=1)
    LocalRunStore(tmp_path, detached=True, lock_holder=lock_holder).create_run(meta, initial_run_state(meta, started_at="t0"))
    monkeypatch.setenv("AWS_REGION", "us-test-9")
    seen: dict = {}
    monkeypatch.setattr(compose, "build_engines", lambda **kw: seen.setdefault("engines", kw) and {"novaact": object()})
    monkeypatch.setattr(compose, "engine_min_grace", lambda engine, **kw: seen.setdefault("grace", (engine, kw)) and 1.0)
    parts = detached.assemble_local_run(meta, str(tmp_path), region=None, profile=None, cli_version="1.5.2")
    assert seen["engines"]["cli_version"] == "1.5.2" and "grace" not in seen
    assert parts.launcher._min_grace_fn("novaact") == 1.0
    assert seen["grace"] == ("novaact", {"cli_version": "1.5.2"})


def test_advance_local_run_uses_the_definition_it_is_given_not_the_record(tmp_path, monkeypatch, lock_holder):
    """后台推进进程用自己生成的那份运行定义推进、不从记录读回（ADR 0035 决策 3「本机 `submit`」）：建 run 之后把磁盘上的
    run_meta.json 改坏（此后读回即定义违约），装配与推进照常，run 推到 passed、终态点名的明细已存下、报告照常生成。"""
    from gherkai_core.errors import DefinitionContractError
    from gherkai_core.persist import initial_run_state
    from gherkai_runtime import compose, detached

    meta = _def("run-mem", max_concurrency=1)
    started_at = compose.now_iso()
    LocalRunStore(tmp_path, detached=True, lock_holder=lock_holder).create_run(
        meta, initial_run_state(meta, started_at=started_at))
    (tmp_path / "run-mem" / "run_meta.json").write_text("{写坏了", encoding="utf-8")
    # 前提：此后从记录读回必然失败
    assert outcome(LocalRunStore(tmp_path).load_run_meta, "run-mem") == Raised(DefinitionContractError, "definition 不是合法的 JSON")
    monkeypatch.setenv("AWS_REGION", "us-test-9")
    env = {**os.environ, "WORKER_MODE": "pass"}
    monkeypatch.setattr(compose, "build_engines",
                        lambda **kw: {"novaact": SubprocessEngine(cmd=[sys.executable, _ECHO], env=env)})
    monkeypatch.setattr(compose, "engine_min_grace", lambda _engine, **kw: 1.0)

    parts = detached.assemble_local_run(meta, str(tmp_path), region=None, profile=None, cli_version="1.5.0")
    detached.advance_local_run(parts, meta, poll_interval_s=0.01)

    state = LocalRunStore(tmp_path).load_run_state("run-mem")
    # 认领与结束的时刻取自真实的钟：只核它们是建 run 之后的时刻；点名的标识每次保存新生成，按它的形态比；已处理到的序号 7 是
    # echo_worker 在 pass 模式下的最后一个事件
    after_start = matching("<建 run 之后的时刻>", lambda t: datetime.fromisoformat(t) >= datetime.fromisoformat(started_at))
    assert typed(state) == RunState(
        run_id="run-mem", status=Status.PASSED,
        jobs={"a": JobState(scope_id="a", status=Status.PASSED, session_id="echo-sess", claimed_at=after_start,
                            result_id=matching_text("[0-9a-f]{16}"), message=None)},
        started_at=started_at, ended_at=after_start, high_water_mark=7, message=None, claim_count=1)
    # 终态点名的明细：job 是运行定义里的那一个；耗时是真实的，只核它是非负的毫秒数
    elapsed = matching("<非负的耗时（毫秒）>", lambda ms: isinstance(ms, float) and ms >= 0)
    passed = [StepResult(index=i, status=Status.PASSED, duration_ms=None, votes=votes, error_type=None, message=None,
                         report_refs=(), shortcircuited=False)
              for i, votes in ((0, None), (1, None), (2, Votes(yes=3, total=3)))]
    assert typed(LocalResultStore(tmp_path).load_job_result("run-mem", state.jobs["a"].result_id)) == JobResult(
        job=meta.jobs[0], status=Status.PASSED,
        scenarios=[ScenarioResult(scenario_id="a:0", status=Status.PASSED, steps=passed, duration_ms=elapsed, report_refs=())],
        session_id="echo-sess", total_tokens=None, total_time_worked_s=None, duration_ms=elapsed, report_refs=(), error_type=None,
        message=None, sessions=[], device_observed_s=None, device_observed_missing=None)
    # 报告与清单照常生成（内容由报告模块的用例核）
    assert sorted(tree(tmp_path / "run-mem")) == [
        ".", ".runstate.lock", "events.db", "index.html", "jobs", f"jobs/{state.jobs['a'].result_id}.json", "manifest.json",
        "run_meta.json", "run_state.json"]


@pytest.mark.parametrize("max_concurrency", [1, 2])
def test_advance_local_run_takes_the_concurrency_from_the_definition(tmp_path, monkeypatch, max_concurrency, lock_holder):
    """并发上限取运行定义里的 max_concurrency（advance_local_run 没有别的来源）。两个 job 的 worker 都卡住不退，预算 1 秒到点由推进
    进程停下：上限为 2 时两个在同一轮里被认领，认领时刻相差不到 0.5 秒；上限为 1 时第二个等第一个停下之后才被认领，相差至少 1 秒。"""
    from gherkai_core.persist import initial_run_state
    from gherkai_runtime import compose, detached

    meta = RunMeta(run_id="run-c", created_at=compose.now_iso(), jobs=(_job("a", timeout_s=1.0), _job("b", timeout_s=1.0)),
                   deadline_at=_FAR, worker_protocol_version=WORKER_PROTOCOL_VERSION, max_concurrency=max_concurrency)
    LocalRunStore(tmp_path, detached=True, lock_holder=lock_holder).create_run(
        meta, initial_run_state(meta, started_at=meta.created_at))
    monkeypatch.setenv("AWS_REGION", "us-test-9")
    env = {**os.environ, "WORKER_MODE": "silent"}
    monkeypatch.setattr(compose, "build_engines",
                        lambda **kw: {"novaact": SubprocessEngine(cmd=[sys.executable, _ECHO], env=env)})
    monkeypatch.setattr(compose, "engine_min_grace", lambda _engine, **kw: 1.0)

    parts = detached.assemble_local_run(meta, str(tmp_path), region=None, profile=None, cli_version="1.5.0")
    detached.advance_local_run(parts, meta, poll_interval_s=0.02)

    state = LocalRunStore(tmp_path).load_run_state("run-c")
    assert {js.status for js in state.jobs.values()} == {Status.ERROR}  # 两个都按预算到点停下
    gap = abs((instant_from_iso(state.jobs["b"].claimed_at) - instant_from_iso(state.jobs["a"].claimed_at)).total_seconds())
    if max_concurrency == 2:
        assert gap < 0.5, gap
    else:
        assert gap >= 1.0, gap


def test_advance_local_run_refuses_a_definition_without_concurrency(tmp_path, monkeypatch, lock_holder):
    """后台推进进程生成的运行定义恒带并发上限；没有时是调用方的装配错误：在推进之前抛 ValueError，不认领、不起 worker。"""
    from gherkai_core.persist import initial_run_state
    from gherkai_runtime import compose, detached

    meta = _def("run-nc", max_concurrency=None)
    LocalRunStore(tmp_path, detached=True, lock_holder=lock_holder).create_run(
        meta, initial_run_state(meta, started_at="t0"))
    before = LocalRunStore(tmp_path).load_run_state("run-nc")
    monkeypatch.setenv("AWS_REGION", "us-test-9")
    monkeypatch.setattr(compose, "build_engines", lambda **kw: {"novaact": object()})
    parts = detached.assemble_local_run(meta, str(tmp_path), region=None, profile=None, cli_version="1.5.0")

    assert outcome(detached.advance_local_run, parts, meta, poll_interval_s=0.01) == Raised(
        ValueError, "run run-nc 的运行定义没有并发上限，无法推进")
    assert LocalRunStore(tmp_path).load_run_state("run-nc") == before


def test_the_loop_claims_and_commits_alike_with_or_without_the_high_water_mark(tmp_path, lock_holder):
    """`initial_run_state` 建出的运行态不带 high_water_mark（run_state.json 里没有这个键），推进循环对它的认领、投影与终态写与
    带 0 时相同：同一个 run 分别以两种初始运行态建成，推进到终态之后两份运行态除各 job 点名的标识（每次保存新生成）之外逐项相同。"""
    from dataclasses import replace

    from gherkai_core.persist import initial_run_state

    finals = {}
    for name, hwm in (("absent", None), ("zero", 0)):
        root = tmp_path / name
        meta = RunMeta(run_id="run-1", created_at="t0", jobs=(_job("a"), _job("b")), deadline_at=_FAR,
                       worker_protocol_version=WORKER_PROTOCOL_VERSION)
        store = LocalRunStore(root, detached=True, lock_holder=lock_holder)
        store.create_run(meta, replace(initial_run_state(meta, started_at="t0"), high_water_mark=hwm))
        raw = json_doc((root / "run-1" / "run_state.json").read_bytes().decode("utf-8"), end="")
        assert raw == {"detached": True, "run_id": "run-1", "status": "pending", "started_at": "t0",
                       **({} if hwm is None else {"high_water_mark": 0}), "claim_count": 0,
                       "jobs": [{"scope_id": "a", "status": "pending", "session_id": None},
                                {"scope_id": "b", "status": "pending", "session_id": None}]}
        log = SqliteEventLog(root / "events.db")
        launcher = SubprocessLauncher(_echo_resolver("pass"), log, min_grace_fn=lambda _engine: 1.0, clock=_now,
                                      run_id="run-1", report_dir=root)
        run_reconcile_loop("run-1", meta, log, store, launcher, max_concurrency=1,
                           poll_interval_s=0.05, clock=_now, result_store=LocalResultStore(root))
        finals[name] = store.load_run_state("run-1")
    # 认领与结束的时刻取自固定的墙钟；点名的标识每次保存新生成，按它的形态比；已处理到的序号 7 是 echo_worker 在 pass 模式下的
    # 最后一个事件
    final = RunState(
        run_id="run-1", status=Status.PASSED,
        jobs={sid: JobState(scope_id=sid, status=Status.PASSED, session_id="echo-sess", claimed_at="2026-07-19T00:00:00+00:00",
                            result_id=matching_text("[0-9a-f]{16}"), message=None) for sid in ("a", "b")},
        started_at="t0", ended_at="2026-07-19T00:00:00+00:00", high_water_mark=7, message=None, claim_count=2)
    assert typed(finals) == {"absent": final, "zero": final}


# ---------- 后台推进的到期处理（ADR 0054 决策二后台推进条，实测项 2）----------


class _FastClock:
    """真实时间按倍数走的墙钟：从 start 起，真实的 1 秒算作 factor 秒。推进循环、启动器的截止时刻检查与前台的调度循环读同一种
    时钟，期限可以落在几秒之内，停止启动的提前量（60 秒）仍按规则生效。"""

    def __init__(self, start: datetime, factor: float) -> None:
        self._start, self._factor, self._t0 = start, factor, time.monotonic()

    def __call__(self) -> datetime:
        return self._start + timedelta(seconds=(time.monotonic() - self._t0) * self._factor)


class _CapturingReports:
    """记下每次写报告用的 RunResult。"""

    def __init__(self) -> None:
        self.results: list = []

    def write(self, run_id, result, *, created_at):
        self.results.append(result)


def _verdict(result) -> tuple:
    """报告由它生成的那几项：run 级状态与说明；按运行定义的次序，各 job 的状态与 job 级说明（取运行态），有判定明细的另带明细里
    的错误类型与说明，由结束写结束的 job 没有明细、记为 None。"""
    return (result.status, result.message,
            [(o.scope_id, o.status, o.state.message,
              None if o.detail is None else (o.detail.error_type, o.detail.message)) for o in result.jobs])


def _foreground_result(execution):
    """前台同一情形的 run 结果：调度循环交回的执行事实按与记录相同的取法在内存里组装（与 `run --no-report` 同一条路）。"""
    return result_without_record(execution, ended_at="2026-07-19T00:00:00+00:00")


def test_advancer_stops_the_running_job_at_the_run_deadline_like_the_foreground(tmp_path, lock_holder):
    """本机推进进程到期（ADR 0054 实测项 2、4 的本机一对）：a 在停止启动之前被认领、它的预算远长于期限，截止时刻因此是期限；b 因
    并发上限排在后面，到了停止启动的时刻不再启动。期限一到推进进程按墙钟停下 a（真 echo_worker 收 SIGTERM 退出），a 记 aborted、
    说明是期限那一句、没有错误类型；b 由结束写记 skipped、带到期的说明、没有判定明细；run 状态按取法为 aborted、带 run 级的到期
    说明，报告生成。同一情形交给前台的调度循环（同一个 worker、同一种时钟），按同一套取法得到的结果逐项相同。"""
    from gherkai_core.schedule import ScheduleOpts, schedule

    ending = RUN_ENDINGS["deadline"]
    start = datetime(2026, 7, 19, tzinfo=timezone.utc)
    deadline_at = instant_to_iso(start + timedelta(seconds=120))  # 真实 2 秒后到期，1 秒后过停止启动的时刻
    clock = _FastClock(start, 60.0)
    meta, log, store, launcher = _setup(tmp_path, lock_holder, "silent", "a", "b", timeout_s=7200.0, clock=clock,
                                        deadline_at=deadline_at)
    reports = _CapturingReports()
    run_reconcile_loop("run-1", meta, log, store, launcher, max_concurrency=1, poll_interval_s=0.05, clock=clock,
                       result_store=LocalResultStore(tmp_path), report_store=reports)

    state = store.load_run_state("run-1")
    assert (state.status, state.message) == (Status.ABORTED, ending.run_message)
    assert (state.jobs["a"].status, state.jobs["b"].status) == (Status.ABORTED, Status.SKIPPED)
    assert state.jobs["b"].message == ending.skipped_message
    exits = [r for r in log.records() if r.kind == "exit"]
    assert [(r.scope_id, r.exited.timed_out) for r in exits] == [("a", True)]  # 推进进程到点停下的 a；b 从没启动
    # a 的终态点名它的那一份；b 由结束写结束，没有判定明细、终态不点名
    assert state.jobs["a"].result_id is not None and state.jobs["b"].result_id is None
    assert [p.name for p in (tmp_path / "run-1" / "jobs").iterdir()] == [f"{state.jobs['a'].result_id}.json"]
    [background] = reports.results
    assert _verdict(background) == (Status.ABORTED, ending.run_message,
                                    [("a", Status.ABORTED, None, (None, DEADLINE_TIMEOUT_MESSAGE)),
                                     ("b", Status.SKIPPED, ending.skipped_message, None)])

    execution = schedule(meta, _echo_resolver("silent"), lambda _job, _event: None,
                         opts=ScheduleOpts(max_concurrency=1, grace_period_s=1.0, wall_clock=_FastClock(start, 60.0),
                                           heartbeat_interval_s=0.05))
    assert _verdict(_foreground_result(execution)) == _verdict(background)


# ---------- 启动器记下退出时刻（ADR 0054 决策二后台推进条） ----------


class _SettableClock:
    """只在用例改它时才变的墙钟。"""

    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class _ParkedChecks:
    """由用例掌握启动器检查线程的到点决定：第一次决定照常做，做完置 first_done；之后的每一次在进入决定之前停住、置 parked，等用例
    置 go 才做，做完置 later_done。decisions 依次记下每一次决定的结果（True 是到点、要停）。install 换掉启动器为每个 job 建的互斥
    对象，只换外面这一层，看到退出与到点决定本身照旧由被测的实现做。"""

    def __init__(self) -> None:
        self.first_done, self.parked, self.go, self.later_done = (threading.Event() for _ in range(4))
        self.decisions: list[bool] = []

    def install(self, monkeypatch) -> None:
        from gherkai_runtime import detached

        checks = self

        class _Probed(detached._ExitOrCutoff):
            def stop_due(self) -> bool:
                later = checks.first_done.is_set()
                if later:
                    checks.parked.set()
                    checks.go.wait(30)
                due = super().stop_due()
                checks.decisions.append(due)
                (checks.later_done if later else checks.first_done).set()
                return due

        monkeypatch.setattr(detached, "_ExitOrCutoff", _Probed)


def _by_thread(*, check, pump, other):
    """按读墙钟的线程返回时刻的墙钟：启动器给 job a 起的检查线程读 check()，推进线程（看到 a 退出时读退出时刻）读 pump()，
    其余（推进循环取认领时刻与收尾时刻）读 other。"""

    def clock() -> datetime:
        name = threading.current_thread().name
        if name == "cutoff-a":
            return check()
        if name == "launcher-a":
            return pump()
        return other

    return clock


def _run_in_thread(meta, log, store, launcher, clock, reports, tmp_path) -> threading.Thread:
    """在后台线程里推进 run-1 到结束（并发上限 1），报告记进 reports。"""
    loop = threading.Thread(target=run_reconcile_loop, args=("run-1", meta, log, store, launcher, 1), daemon=True,
                            kwargs={"poll_interval_s": 0.02, "clock": clock, "report_store": reports,
                                    "result_store": LocalResultStore(tmp_path)})
    loop.start()
    return loop


def test_worker_exiting_on_its_own_after_its_cutoff_gets_the_foreground_verdict(tmp_path, monkeypatch, lock_holder):
    """worker 在截止时刻之后、启动器下一次到点决定之前自己异常退出（真进程，实测项 11 的本机一侧）：启动器只记事实，退出记录不带超时
    标志、带它看到 worker 退出的那一刻；投影按退出时刻晚于截止时刻判为超时，判定、错误类型与说明和前台同一情形相同（前台在终结
    之前对内容不完整的 job 再查一次截止时刻）。先后由事件确立：检查线程的第一次到点决定做完（读到的是截止之前的时刻）之后才拨过截止
    时刻、建让 worker 崩溃的文件；此后的到点决定停在进入之前，直到推进结束才放行，所以 worker 退出之前没有第二次决定，退出码保持 worker
    自己的 3，超时只能来自投影对退出时刻的判断。"""
    from gherkai_core.model import ScenarioStarted
    from gherkai_core.schedule import ScheduleOpts, schedule

    start = datetime(2026, 7, 19, tzinfo=timezone.utc)
    past_cutoff = start + timedelta(seconds=61)  # 预算 60 秒，认领时刻即 start

    checks = _ParkedChecks()
    checks.install(monkeypatch)
    bg_gate = tmp_path / "bg-crash-now"
    monkeypatch.setenv("WORKER_CRASH_AFTER_FILE", str(bg_gate))
    bg_clock = _SettableClock(start)
    meta, log, store, launcher = _setup(tmp_path, lock_holder, "crash", "a", timeout_s=60.0, clock=bg_clock)
    reports = _CapturingReports()
    loop = _run_in_thread(meta, log, store, launcher, bg_clock, reports, tmp_path)
    try:
        assert checks.first_done.wait(10), "检查线程没有做第一次到点决定"
        assert checks.decisions == [False]  # 读到的是截止之前的时刻（worker 还在等那个文件，没有退出）
        bg_clock.now = past_cutoff
        bg_gate.touch()
        loop.join(timeout=20)
    finally:
        checks.go.set()
    assert not loop.is_alive(), "推进没有结束"
    [exit_rec] = [r for r in log.records() if r.kind == "exit"]
    assert (exit_rec.exited.exit_code, exit_rec.exited.timed_out, exit_rec.exited.exited_at) == (3, False, past_cutoff)
    [background] = reports.results

    fg_gate = tmp_path / "fg-crash-now"
    monkeypatch.setenv("WORKER_CRASH_AFTER_FILE", str(fg_gate))
    fg_clock, started, out = _SettableClock(start), threading.Event(), {}

    def sink(_job, event) -> None:
        if isinstance(event, ScenarioStarted):
            started.set()

    def run_foreground() -> None:
        out["result"] = schedule(meta, _echo_resolver("crash"), sink,
                                 opts=ScheduleOpts(max_concurrency=1, grace_period_s=1.0, wall_clock=fg_clock,
                                                   heartbeat_interval_s=0.05))

    foreground = threading.Thread(target=run_foreground, daemon=True)
    foreground.start()
    assert started.wait(10)
    fg_clock.now = past_cutoff
    fg_gate.touch()
    foreground.join(timeout=20)
    assert not foreground.is_alive(), "前台没有结束"

    expected = (Status.ERROR, None, [("a", Status.ERROR, None, ("timeout", "job 超时（预算 60s，已中止）"))])
    assert _verdict(background) == expected
    assert _verdict(_foreground_result(out["result"])) == expected


def test_an_exit_seen_before_the_cutoff_decision_keeps_the_verdict_the_foreground_gives(tmp_path, monkeypatch, lock_holder):
    """看到 worker 退出与到点决定互斥，推进线程先看到退出的一种先后（ADR 0054 决策二后台推进条「截止时刻与说明」）。worker 在截止时刻
    之前自己以 3 退出；推进线程读到的退出时刻是截止前 1 秒，读完停在看到退出的中途；这时放行检查线程的下一次到点决定，它若读墙钟会
    读到截止后 1 秒。互斥时这次决定要等推进线程做完，随后看到已经退出，不再读墙钟、不置超时标志、不停止：退出记录是 (3, 不带标志,
    截止前 1 秒)，后台给这个 job 的状态、错误类型与说明与前台在截止时刻之前看到同样的退出时相同。不互斥时检查线程在这个间隔里置上
    标志，记录被判为超时。检查线程的第一次决定在 worker 退出之前做完（截止之前），第二次停在进入决定之前，由用例在推进线程停住之后
    放行，先后因此固定。"""
    from gherkai_core.schedule import ScheduleOpts, schedule

    start = datetime(2026, 7, 19, tzinfo=timezone.utc)
    cutoff = start + timedelta(seconds=60)  # 预算 60 秒，认领时刻即 start
    pump_paused, release_pump = threading.Event(), threading.Event()

    def pump_reads_exit_time() -> datetime:
        pump_paused.set()
        release_pump.wait(30)
        return cutoff - timedelta(seconds=1)

    clock = _by_thread(check=lambda: cutoff + timedelta(seconds=1) if pump_paused.is_set() else start,
                       pump=pump_reads_exit_time, other=start)
    checks = _ParkedChecks()
    checks.install(monkeypatch)
    gate = tmp_path / "crash-now"
    monkeypatch.setenv("WORKER_CRASH_AFTER_FILE", str(gate))
    meta, log, store, launcher = _setup(tmp_path, lock_holder, "crash", "a", timeout_s=60.0, clock=clock)
    reports = _CapturingReports()
    loop = _run_in_thread(meta, log, store, launcher, clock, reports, tmp_path)
    try:
        assert checks.parked.wait(10), "检查线程的第二次到点决定没有停住"
        gate.touch()  # worker 自己以 3 退出
        assert pump_paused.wait(10), "推进线程没有读退出时刻"
        checks.go.set()
        assert not checks.later_done.wait(0.5), "推进线程看到退出的中途，检查线程做成了到点决定"
    finally:
        release_pump.set()
        checks.go.set()
    loop.join(timeout=20)
    assert not loop.is_alive(), "推进没有结束"
    assert checks.later_done.wait(10)
    assert checks.decisions == [False, False]
    [exit_rec] = [r.exited for r in log.records() if r.kind == "exit"]
    assert (exit_rec.exit_code, exit_rec.timed_out, exit_rec.exited_at) == (3, False, cutoff - timedelta(seconds=1))
    [background] = reports.results
    assert [jr.error_type for jr in background.details] == ["engine_error"]

    execution = schedule(meta, _echo_resolver("crash"), lambda _job, _event: None,  # 那个文件已在：worker 报出 scenario_started 即崩
                         opts=ScheduleOpts(max_concurrency=1, grace_period_s=1.0, wall_clock=lambda: start,
                                           heartbeat_interval_s=0.05))
    assert _verdict(_foreground_result(execution)) == _verdict(background)


def test_a_cutoff_decided_before_the_exit_marks_the_exit_as_timed_out(tmp_path, monkeypatch, lock_holder):
    """反过来的先后：检查线程先做到点决定（读到截止后 1 秒），置上超时标志、要发停止请求；停止请求挡在发出之前，worker 随后自己以 3
    退出，推进线程看到退出时读到截止后 2 秒。退出记录带超时标志、退出时刻是推进线程读的那一刻，判为超时。停止请求在互斥之外发：它被
    挡住期间推进线程照常看到退出、写下退出记录。"""
    start = datetime(2026, 7, 19, tzinfo=timezone.utc)
    cutoff = start + timedelta(seconds=60)  # 预算 60 秒，认领时刻即 start
    clock = _by_thread(check=lambda: cutoff + timedelta(seconds=1), pump=lambda: cutoff + timedelta(seconds=2),
                       other=start)
    stop_entered, release_stop = threading.Event(), threading.Event()
    real_engine = _echo_resolver("crash")("novaact")

    class _HeldStop:
        """worker 句柄的代理：停止请求先挡住，用例放行之后才发给 worker。"""

        def __init__(self, inner) -> None:
            self._inner = inner

        def wait(self, *args):
            return self._inner.wait(*args)

        def stop(self, grace_period_s):
            stop_entered.set()
            release_stop.wait(30)
            return self._inner.stop(grace_period_s)

    class _Engine:
        def run_scope(self, job, **kw):
            handle, events = real_engine.run_scope(job, **kw)
            return _HeldStop(handle), events

    gate = tmp_path / "crash-now"
    monkeypatch.setenv("WORKER_CRASH_AFTER_FILE", str(gate))
    meta, log, store, _ = _setup(tmp_path, lock_holder, "crash", "a", timeout_s=60.0, clock=clock)
    launcher = SubprocessLauncher(lambda _name: _Engine(), log, min_grace_fn=lambda _engine: 1.0, clock=clock,
                                  run_id="run-1", report_dir=tmp_path)
    reports = _CapturingReports()
    loop = _run_in_thread(meta, log, store, launcher, clock, reports, tmp_path)
    try:
        assert stop_entered.wait(10), "检查线程没有决定停止"
        gate.touch()  # worker 自己以 3 退出，停止请求还没有发出
        _wait_until(lambda: any(r.kind == "exit" for r in log.records()))
    finally:
        release_stop.set()
    loop.join(timeout=20)
    assert not loop.is_alive(), "推进没有结束"
    [exit_rec] = [r.exited for r in log.records() if r.kind == "exit"]
    assert (exit_rec.exit_code, exit_rec.timed_out, exit_rec.exited_at) == (3, True, cutoff + timedelta(seconds=2))
    [background] = reports.results
    assert _verdict(background) == (Status.ERROR, None,
                                    [("a", Status.ERROR, None, ("timeout", "job 超时（预算 60s，已中止）"))])


# ---------- 事件写不进事件库（ADR 0042 决策七第 1 条）----------


class _WriteRecordingEventLog(SqliteEventLog):
    """真实的 SQLite 事件库，另按调用次序记下退出记录的每一次写入：`record_exit` 记进 exit_writes（scope、退出码、超时标志、原因、
    退出时刻、「事件流截断」一项），`record_truncation` 记进 truncation_writes（scope、截断的原因）。事后读库分不出「一条语句写全
    两组」与「分两次写」，两者写完之后的库内容相同，所以写入的次数与参数由这里核对。"""

    def __init__(self, path) -> None:
        super().__init__(path)
        self.exit_writes: list[tuple] = []
        self.truncation_writes: list[tuple[str, str]] = []

    def record_exit(self, scope_id, exit_code, *, timed_out=False, reason=None, exited_at=None, truncation=None):
        self.exit_writes.append((scope_id, exit_code, timed_out, reason, exited_at, truncation))
        super().record_exit(scope_id, exit_code, timed_out=timed_out, reason=reason, exited_at=exited_at, truncation=truncation)

    def record_truncation(self, scope_id, reason):
        self.truncation_writes.append((scope_id, reason))
        super().record_truncation(scope_id, reason)


class _FullEventLog(_WriteRecordingEventLog):
    """真实的 SQLite 事件库，写到类型为 full_on 的那一条事件时报磁盘写满；exits_full 时退出记录也写不进。写成的退出记录照
    `_WriteRecordingEventLog` 记下。"""

    def __init__(self, path, *, full_on: str, exits_full: bool = False) -> None:
        super().__init__(path)
        self._full_on, self._exits_full = f'"type": "{full_on}"', exits_full

    def append_event(self, scope_id, seq, line, emit_ts):
        if self._full_on in line:
            raise sqlite3.OperationalError("database or disk is full")
        super().append_event(scope_id, seq, line, emit_ts)

    def record_exit(self, scope_id, exit_code, **kw):
        if self._exits_full:
            raise sqlite3.OperationalError("database or disk is full")
        super().record_exit(scope_id, exit_code, **kw)


# 事件写不进时截断的那一句（退出记录的「事件流截断」一项），与这个 job 的说明：判定出自截断，那一句之后接核对提示
_WRITE_FAILED = ("这个 job 的事件记录写不进报告目录（database or disk is full），已停止这个 job；请检查报告目录所在磁盘的空间与读写权限之后"
                 "重新执行")
_WRITE_FAILED_MESSAGE = f"{_WRITE_FAILED}；{TRUNCATION_CHECK_HINT}"


def _pids(pid_file: Path) -> list[int]:
    return [int(p) for p in pid_file.read_bytes().decode("utf-8").split()] if pid_file.exists() else []


def _assert_dead_or_kill(pid_file: Path) -> None:
    """pid 文件里的每个 worker 都已不存在；还活着的先强杀整个进程组（不留给后面的用例），再让用例失败。pid 文件里一个都没有时同样
    失败：那时无从确认，也无从强杀。"""
    pids = _pids(pid_file)
    assert pids, "worker 没有写下自己的 pid"
    alive = []
    for pid in pids:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            continue
        alive.append(pid)
        try:
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except PermissionError:
            # 进程组正在退出时 killpg 可能报没有权限（macOS 上见过）：改为只强杀这个进程，不让清理的报错盖住下面的断言
            try:
                os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
    assert not alive, f"worker 进程 {alive} 仍存活"


def _in_thread(target, *args, **kwargs) -> threading.Thread:
    t = threading.Thread(target=target, args=args, kwargs=kwargs, daemon=True)
    t.start()
    return t


def test_a_job_whose_event_cannot_be_recorded_is_stopped_with_the_foreground_verdict(tmp_path, monkeypatch, lock_holder):
    """后台推进经真实组件（ADR 0042 决策七第 1 条）：真实的子进程 worker、启动器与 SQLite 事件库，写 scenario_started 那一条时库报
    写满。hang 形态的 worker 只在收到停止请求时退出，推进结束即说明启动器停下了它；进程已不存在。退出记录是退出码未知、不带超时标志、
    原因一列为空，「事件流截断」一项是异常自带的那一句，两组由启动器的一次 `record_exit` 写全、不另调 `record_truncation`；这个 job
    投影为 error、归因 engine_error、说明是那一句（带原错误）加核对提示，run 随之为 error。同一情形交给前台（同一个 worker、同一种
    事件记录器与写不进的事件库），按同一套取法得到的结果逐项相同；前台库里的退出记录带 worker 收到停止请求之后的真实退出码与同一句
    截断。两边都在自己的线程里执行、有时限：实现退回吞掉异常继续，或后台不停 worker 时推进不结束，用例在时限到时失败，并强杀留下的
    进程。"""
    from gherkai_core.adapters.event_log import EventRecordingEngine
    from gherkai_core.schedule import ScheduleOpts, schedule

    pid_file = tmp_path / "pids"
    monkeypatch.setenv("WORKER_PID_FILE", str(pid_file))
    log = _FullEventLog(tmp_path / "events.db", full_on="scenario_started")
    meta, log, store, launcher = _setup(tmp_path, lock_holder, "hang", "a", log=log)
    reports = _CapturingReports()
    loop = _run_in_thread(meta, log, store, launcher, _now, reports, tmp_path)
    loop.join(20)
    try:
        assert not loop.is_alive(), "事件写不进之后后台推进没有停下 worker"
    finally:
        _assert_dead_or_kill(pid_file)
    # 事件的发出时刻是 worker 写下的真实时刻，只核它是浮点数；退出时刻是固定的墙钟
    emitted = matching("<worker 写下的发出时刻>", lambda ts: isinstance(ts, float))
    assert typed(log.records()) == [
        EventRecord(scope_id="a", kind="event", seq=1, event=ScopeStarted(scope_id="a", session_id="echo-sess", type="scope_started"),
                    emit_ts=emitted, exited=None, reason=None),
        EventRecord(scope_id="a", kind="exit", seq=None, event=None, emit_ts=None,
                    exited=TaskExited(scope_id="a", exit_code=None, timed_out=False, reason=None,
                                      exited_at=datetime(2026, 7, 19, tzinfo=timezone.utc), truncation=_WRITE_FAILED),
                    reason=None)]
    # 两组在一次 record_exit 里写全，不另写截断一组：分两次写时推进循环可能在两次之间投影出错误的终态
    assert (log.exit_writes, log.truncation_writes) == ([("a", None, False, None, _now(), _WRITE_FAILED)], [])
    [background] = reports.results
    assert _verdict(background) == (Status.ERROR, None, [("a", Status.ERROR, None, ("engine_error", _WRITE_FAILED_MESSAGE))])

    fg_pids = tmp_path / "fg-pids"
    monkeypatch.setenv("WORKER_PID_FILE", str(fg_pids))
    fg_log = _FullEventLog(tmp_path / "fg-events.db", full_on="scenario_started")
    engine = EventRecordingEngine(_echo_resolver("hang")("novaact"), fg_log)
    out: dict = {}
    foreground = _in_thread(lambda: out.setdefault("ex", schedule(
        meta, lambda _name: engine, lambda _job, _event: None,
        opts=ScheduleOpts(max_concurrency=1, grace_period_s=1.0, wall_clock=_now, heartbeat_interval_s=0.05))))
    foreground.join(20)
    try:
        assert not foreground.is_alive(), "事件写不进之后前台没有停下 worker"
    finally:
        _assert_dead_or_kill(fg_pids)
    assert _verdict(_foreground_result(out["ex"])) == _verdict(background)
    assert typed(fg_log.records()) == [
        EventRecord(scope_id="a", kind="event", seq=1, event=ScopeStarted(scope_id="a", session_id="echo-sess", type="scope_started"),
                    emit_ts=emitted, exited=None, reason=None),
        EventRecord(scope_id="a", kind="exit", seq=None, event=None, emit_ts=None,
                    exited=TaskExited(scope_id="a", exit_code=0, timed_out=False, reason=None, exited_at=None, truncation=_WRITE_FAILED),
                    reason=None)]


def test_the_cutoff_is_compared_with_the_moment_the_stop_was_decided(tmp_path, monkeypatch, lock_holder):
    """事件写不进时启动器先落定这一刻、再停 worker（ADR 0042 决策七第 1 条）：决定停止时墙钟在截止时刻之前，停止请求发出之后推进
    线程读到的已在截止时刻之后（预算 60 秒，认领时刻即 start）。退出记录的退出时刻是决定停止的那一刻、不带超时标志，判定是事件写不进
    的那一个，不是超时：前台在发停止请求之前比较截止时刻，同一情形给的也是它。停止之后才仲裁的实现会把它判成超时。"""
    start = datetime(2026, 7, 19, tzinfo=timezone.utc)
    decided, after_stop = start + timedelta(seconds=30), start + timedelta(seconds=61)
    stop_sent = threading.Event()
    clock = _by_thread(check=lambda: decided, pump=lambda: after_stop if stop_sent.is_set() else decided, other=start)
    pid_file = tmp_path / "pids"
    monkeypatch.setenv("WORKER_PID_FILE", str(pid_file))
    real_engine = _echo_resolver("hang")("novaact")

    class _FlaggedStop:
        """worker 句柄的代理：停止请求发出时先置 stop_sent，再原样交给 worker 句柄。"""

        def __init__(self, inner) -> None:
            self._inner = inner

        def wait(self, *args):
            return self._inner.wait(*args)

        def stop(self, grace_period_s):
            stop_sent.set()
            return self._inner.stop(grace_period_s)

    class _Engine:
        def run_scope(self, job, **kw):
            handle, events = real_engine.run_scope(job, **kw)
            return _FlaggedStop(handle), events

    log = _FullEventLog(tmp_path / "events.db", full_on="scenario_started")
    meta, log, store, launcher = _setup(tmp_path, lock_holder, "hang", "a", timeout_s=60.0, clock=clock, log=log,
                                        resolver=lambda _name: _Engine())
    reports = _CapturingReports()
    loop = _run_in_thread(meta, log, store, launcher, clock, reports, tmp_path)
    loop.join(20)
    try:
        assert not loop.is_alive(), "推进没有结束"
    finally:
        _assert_dead_or_kill(pid_file)
    assert stop_sent.is_set()
    [exit_rec] = [r.exited for r in log.records() if r.kind == "exit"]
    assert (exit_rec.exit_code, exit_rec.timed_out, exit_rec.exited_at, exit_rec.truncation) == (None, False, decided, _WRITE_FAILED)
    [background] = reports.results
    assert _verdict(background) == (Status.ERROR, None, [("a", Status.ERROR, None, ("engine_error", _WRITE_FAILED_MESSAGE))])


def test_the_pump_returns_after_stopping_the_worker_when_the_exit_record_cannot_be_written_either(tmp_path, monkeypatch,
                                                                                                    caplog):
    """事件与退出记录都写不进（磁盘仍然写不进）：启动器照样停下 worker，推进线程正常返回、不抛出；记一行日志，点名 job、带原错误，
    说明 worker 已结束而记录里这个 job 仍在执行，以及检查磁盘与之后用 settle-runs 结束这个 run：可以记为已结束的时刻由期限之后的余量
    换算（把余量换成 600 秒，日志里随之是 10 分钟），命令是带这个 run 的标识、`--backend local` 与报告目录绝对路径的整条命令，交回命令行解析器还原出同一个
    run 与报告目录。库里没有退出记录，这个 job 留给已有的途径结束。推进线程有时限：不停 worker 的实现在回收进程时一直等，用例在时限到
    时失败，并强杀留下的进程。"""
    import logging
    import shlex

    from gherkai_core import run_deadline

    monkeypatch.setattr(run_deadline, "OVERDUE_MARGIN_S", 600.0)

    done, raised = threading.Event(), []

    class _Watched(SubprocessLauncher):
        def _pump(self, *args):
            try:
                super()._pump(*args)
            except BaseException as e:  # noqa: BLE001  记下再抛，用例据此断言推进线程没有抛出
                raised.append(e)
                raise
            finally:
                done.set()

    pid_file = tmp_path / "pids"
    monkeypatch.setenv("WORKER_PID_FILE", str(pid_file))
    caplog.set_level(logging.WARNING, logger="gherkai_runtime.detached")
    log = _FullEventLog(tmp_path / "events.db", full_on="scenario_started", exits_full=True)
    reports = tmp_path / "my reports"  # 带空格：命令里的报告目录要经转义才能照抄
    launcher = _Watched(_echo_resolver("hang"), log, min_grace_fn=lambda _engine: 1.0, clock=_now,
                        run_id="run-1", report_dir=reports)
    launcher.launch(_job("a"), cutoff_at=_one_hour_later())
    try:
        assert done.wait(20), "推进线程没有返回"
    finally:
        _assert_dead_or_kill(pid_file)
    assert raised == []
    assert [r.kind for r in log.records()] == ["event"]  # 只有写不进的那一条之前的 scope_started，没有退出记录
    [line] = [r for r in caplog.records if r.name == "gherkai_runtime.detached"]
    text = line.getMessage()
    assert text.startswith("job a 的结束状态写不进报告目录（database or disk is full）；它的 worker 已结束")
    head, command = text.split("可以用 ", 1)
    assert head.endswith("到了这个 run 的允许运行的时间之后再过 10 分钟，")
    command = command.removesuffix(" 把它记为已结束")
    assert shlex.split(command) == ["gherkai", "settle-runs", "run-1", "--backend", "local", "--report-dir", str(reports)]


# ---------- 事件行解析不出（ADR 0042 决策七第 1 条）----------

# echo_worker 的坏行形态 → 事件库里留下的事件类型（坏行之前的那几条）与这个 job 的归因。各形态的坏行之后都紧跟一条合法事件，它同样
# 不该进库：开过会话的那一种紧跟的是这个会话的关闭事件，读到它时归因会变成 engine_error；scope_done 之后的那一种紧跟另一个会话的
# 开启事件，读到它时归因会变成 release_failed
_BAD_LINE_CASES = {
    "bad_line_first": ([], "engine_error"),
    "bad_line_after_session": (["scope_started", "session_opened"], "release_failed"),
    "bad_line_after_done": (["scope_started", "scenario_started", "step_done", "step_done", "step_done", "scenario_done",
                             "scope_done"], "engine_error"),
}


def _unparseable_reason(scope_id: str) -> str:
    """echo_worker 的坏行解析不出时这个 job 的说明，取 adapter 抛出的那个异常类型自带的整句。"""
    from gherkai_core.errors import EventLineUnparseable
    from gherkai_core.wire import event_from_line

    try:
        event_from_line("this is not json")
    except ValueError as e:
        return str(EventLineUnparseable(scope_id, e))
    raise AssertionError("坏行解析得出")


def _mode_job(sid: str, mode: str) -> Job:
    """scope 名为 mode:<形态> 的 job：同一个引擎下的各个 job 由此使用不同的 echo_worker 形态。"""
    job = _job(sid)
    return Job(scope_id=job.scope_id, scope_name=f"mode:{mode}", engine=job.engine, timeout_s=job.timeout_s,
               scenarios=job.scenarios)


def _stored_types(db: Path, scope_id: str) -> list[str]:
    """事件库里这个 scope 的各行原始文本各自的事件类型，按 seq 排。直接读表、逐行按 JSON 读：坏行进了库时在这里报错。"""
    with sqlite3.connect(db) as conn:
        rows = conn.execute("SELECT line FROM events WHERE scope_id = ? ORDER BY seq", (scope_id,)).fetchall()
    return [json.loads(line)["type"] for (line,) in rows]


@pytest.mark.parametrize("mode", list(_BAD_LINE_CASES))
def test_a_job_whose_worker_sends_an_unparseable_line_is_stopped_with_the_foreground_verdict(tmp_path, monkeypatch,
                                                                                               lock_holder, mode):
    """后台推进经真实组件（ADR 0042 决策七第 1 条）：真实的子进程 worker、启动器、推进循环与 SQLite 事件库。a 的 worker 发出一行不是
    JSON 的东西（事件通道上的第一行、会话开启事件之后、scope_done 之后各一种），之后挂着只等停止请求；b 正常通过。推进结束即说明
    启动器停下了 a 的 worker，进程都已不存在；推进循环照常继续，启动并完成了 b。a 的退出记录是退出码未知、不带超时标志、原因一列为空、
    「事件流截断」一项是解析不出的那一句，两组由启动器的一次 `record_exit` 写全；事件库里只有坏行之前的那几条，坏行与紧跟其后的合法
    事件都不在库里。a 投影为 error（会话开启之后出坏行的那一种归因 release_failed、说明之后另接释放提示，其余 engine_error），说明
    以那一句加核对提示开头，run 随之为 error。
    同一情形交给前台（同一个 worker、同一种事件记录器），按同一套取法得到的结果逐项相同，前台的事件库里同样只有坏行之前的那几条，
    退出记录带 worker 收到停止请求之后的真实退出码 0 与同一句截断。

    两边都在自己的线程里执行、有时限，收尾时强杀留下的进程：后台不停 worker 时推进不结束，用例在时限到时失败；先落库后解析时坏行进了
    库，用例在核对库内容处失败。"""
    from gherkai_core.adapters.event_log import EventRecordingEngine
    from gherkai_core.schedule import ScheduleOpts, schedule

    stored, error_type = _BAD_LINE_CASES[mode]
    reason = _unparseable_reason("a")
    assert reason.startswith("worker 异常：")
    pid_file = tmp_path / "pids"
    monkeypatch.setenv("WORKER_PID_FILE", str(pid_file))
    meta, log, store, launcher = _setup(tmp_path, lock_holder, "pass", jobs=(_mode_job("a", mode), _mode_job("b", "pass")),
                                        log=_WriteRecordingEventLog(tmp_path / "events.db"))
    reports = _CapturingReports()
    loop = _run_in_thread(meta, log, store, launcher, _now, reports, tmp_path)
    loop.join(20)
    try:
        assert not loop.is_alive(), "worker 发出解析不出的一行之后后台推进没有结束"
    finally:
        _assert_dead_or_kill(pid_file)
    assert len(_pids(pid_file)) == 2  # a 与 b 都启动过
    state = store.load_run_state("run-1")
    assert (state.status, state.jobs["a"].status, state.jobs["b"].status) == (Status.ERROR, Status.ERROR, Status.PASSED)
    exits = {r.scope_id: r.exited for r in log.records() if r.kind == "exit"}
    assert (exits["a"].exit_code, exits["a"].timed_out, exits["a"].reason, exits["a"].truncation) == (None, False, None, reason)
    assert exits["b"].truncation is None
    # 每个 job 一次 record_exit；a 的两组在这一次里写全，不另写截断一组（并发上限 1：a 结束之后 b 才启动）
    assert (log.exit_writes, log.truncation_writes) == (
        [("a", None, False, None, _now(), reason), ("b", 0, False, None, _now(), None)], [])
    assert _stored_types(tmp_path / "events.db", "a") == stored
    [background] = reports.results
    run_status, _run_message, [(_, a_status, _, a_detail), (_, b_status, _, _)] = _verdict(background)
    assert (run_status, a_status, a_detail[0], b_status) == (Status.ERROR, Status.ERROR, error_type, Status.PASSED)
    if error_type == "release_failed":
        assert a_detail[1].startswith(f"{reason}；{TRUNCATION_CHECK_HINT}；")
    else:
        assert a_detail[1] == f"{reason}；{TRUNCATION_CHECK_HINT}"

    fg_pids = tmp_path / "fg-pids"
    monkeypatch.setenv("WORKER_PID_FILE", str(fg_pids))
    fg_log = SqliteEventLog(tmp_path / "fg-events.db")
    engine = EventRecordingEngine(_echo_resolver("pass")("novaact"), fg_log)
    out: dict = {}
    foreground = _in_thread(lambda: out.setdefault("ex", schedule(
        meta, lambda _name: engine, lambda _job, _event: None,
        opts=ScheduleOpts(max_concurrency=1, grace_period_s=1.0, wall_clock=_now, heartbeat_interval_s=0.05))))
    foreground.join(20)
    try:
        assert not foreground.is_alive(), "worker 发出解析不出的一行之后前台没有停下它"
    finally:
        _assert_dead_or_kill(fg_pids)
    assert _verdict(_foreground_result(out["ex"])) == _verdict(background)
    assert _stored_types(tmp_path / "fg-events.db", "a") == stored
    fg_exits = {r.scope_id: r.exited for r in fg_log.records() if r.kind == "exit"}
    assert (fg_exits["a"].exit_code, fg_exits["a"].timed_out, fg_exits["a"].truncation) == (0, False, reason)


# ---------- 事件流截断时启动器的仲裁（ADR 0034 机制二「事件流截断」小节「停止原因由在现场作决定的一方当场记下」条）----------
# 截断的 job 的投影不比退出时刻、只认退出记录里的超时标志，所以截止时刻与截断谁先由启动器在发现截断的那一刻当场仲裁、记进标志。
# 先后由事件固定：worker 用 bad_line 形态（scope_started 之后一行不是 JSON，然后只等停止请求），推进线程读事件通道之前先等用例放行。


def _gated_engine(mode: str, gate: threading.Event, *, held: threading.Event | None = None, entered: threading.Event | None = None):
    """按 mode 起 echo_worker 的引擎，推进线程读事件通道之前等 gate 置位（至多 30 秒）。给了 held 时，检查线程（cutoff-a）发出的停止
    请求先置 entered、再挡到 held 置位；推进线程自己的停止请求照常发出。"""
    real_engine = _echo_resolver(mode)("novaact")

    class _Handle:
        def __init__(self, inner) -> None:
            self._inner = inner

        def wait(self, *args):
            return self._inner.wait(*args)

        def stop(self, grace_period_s):
            if held is not None and threading.current_thread().name == "cutoff-a":
                entered.set()
                held.wait(30)
            return self._inner.stop(grace_period_s)

    class _Engine:
        def run_scope(self, job, **kw):
            handle, events = real_engine.run_scope(job, **kw)

            def gated():
                assert gate.wait(30), "用例没有放行推进线程"
                yield from events

            return _Handle(handle), gated()

    return lambda _name: _Engine()


_UNPARSEABLE = "worker 异常：事件行不是 JSON"


def test_a_cutoff_decided_before_the_truncation_keeps_the_timeout(tmp_path, monkeypatch, lock_holder):
    """检查线程先到点决定（读到截止后 1 秒），置上超时标志、它的停止请求挡在发出之前；随后推进线程才读到坏行，仲裁时保持超时。推进
    线程仲裁时读到的墙钟已调回到截止时刻之前 2 秒（系统校时可以让墙钟后退），所以超时只能来自检查线程先前的决定：按仲裁这一刻重新
    比较截止时刻的实现会判成 worker 异常。退出记录由启动器的一次 `record_exit` 写全：退出码未知、带超时标志、退出时刻是仲裁的那一刻、
    「事件流截断」一项是解析不出的那一句；判定 error、timeout，说明是超时那一句之后接截断的事实与核对提示。停止原因只取决于记下的
    标志：投影对截断的 job 不比退出时刻。"""
    start = datetime(2026, 7, 19, tzinfo=timezone.utc)
    cutoff = start + timedelta(seconds=60)  # 预算 60 秒，认领时刻即 start
    decided = cutoff - timedelta(seconds=2)
    clock = _by_thread(check=lambda: cutoff + timedelta(seconds=1), pump=lambda: decided, other=start)
    held, entered = threading.Event(), threading.Event()
    pid_file = tmp_path / "pids"
    monkeypatch.setenv("WORKER_PID_FILE", str(pid_file))
    meta, log, store, launcher = _setup(tmp_path, lock_holder, "bad_line", "a", timeout_s=60.0, clock=clock,
                                        log=_WriteRecordingEventLog(tmp_path / "events.db"),
                                        resolver=_gated_engine("bad_line", entered, held=held, entered=entered))
    reports = _CapturingReports()
    loop = _run_in_thread(meta, log, store, launcher, clock, reports, tmp_path)
    try:
        assert entered.wait(10), "检查线程没有决定停止"
        loop.join(20)
        assert not loop.is_alive(), "推进没有结束"
    finally:
        held.set()
        _assert_dead_or_kill(pid_file)
    [exit_rec] = [r.exited for r in log.records() if r.kind == "exit"]
    assert (exit_rec.exit_code, exit_rec.timed_out, exit_rec.reason, exit_rec.exited_at, exit_rec.truncation) == (
        None, True, None, decided, _UNPARSEABLE)
    assert (log.exit_writes, log.truncation_writes) == ([("a", None, True, None, decided, _UNPARSEABLE)], [])
    [background] = reports.results
    assert _verdict(background) == (Status.ERROR, None, [("a", Status.ERROR, None, (
        "timeout", f"job 超时（预算 60s，已中止）；事件流被截断：{_UNPARSEABLE}；{TRUNCATION_CHECK_HINT}"))])


@pytest.mark.parametrize("cause", ["budget", "deadline"])
def test_a_truncation_read_after_the_cutoff_is_a_timeout_decided_by_the_launcher(tmp_path, monkeypatch, lock_holder, cause):
    """截止之后才读到坏行、检查线程还没有决定（它的第一次决定读到的是截止之前的时刻，之后的停在进入之前）：启动器在发现截断的那一刻
    仲裁，这一刻已过截止时刻即置上超时标志。起作用的是预算的判 error、timeout，是运行期限的判 aborted；说明都在那一句之后接截断的
    事实与核对提示。投影不比退出时刻，不置标志的实现会把它判成 worker 异常。前台在调度循环取到这一行的那一刻落定，不在读到它的那一刻：
    两边作停止决定的时刻不同，属 ADR 0034 机制二「方式固有的差别」所列的发现时延，不对拍。"""
    start = datetime(2026, 7, 19, tzinfo=timezone.utc)
    timeout_s, deadline_at = (60.0, _FAR) if cause == "budget" else (7200.0, instant_to_iso(start + timedelta(seconds=600)))
    cutoff = start + timedelta(seconds=60 if cause == "budget" else 600)
    past = cutoff + timedelta(seconds=1)
    checks = _ParkedChecks()
    checks.install(monkeypatch)
    gate = threading.Event()
    bg_clock = _SettableClock(start)
    pid_file = tmp_path / "pids"
    monkeypatch.setenv("WORKER_PID_FILE", str(pid_file))
    meta, log, store, launcher = _setup(tmp_path, lock_holder, "bad_line", "a", timeout_s=timeout_s, clock=bg_clock,
                                        deadline_at=deadline_at, resolver=_gated_engine("bad_line", gate))
    reports = _CapturingReports()
    loop = _run_in_thread(meta, log, store, launcher, bg_clock, reports, tmp_path)
    try:
        assert checks.first_done.wait(10), "检查线程没有做第一次到点决定"
        assert checks.decisions == [False]
        bg_clock.now = past
        gate.set()
        loop.join(20)
        assert not loop.is_alive(), "推进没有结束"
    finally:
        checks.go.set()
        gate.set()
        _assert_dead_or_kill(pid_file)
    assert checks.decisions == [False]  # 检查线程在截断之前没有做成第二次决定
    [exit_rec] = [r.exited for r in log.records() if r.kind == "exit"]
    assert (exit_rec.exit_code, exit_rec.timed_out, exit_rec.exited_at, exit_rec.truncation) == (None, True, past, _UNPARSEABLE)
    [background] = reports.results
    [(_, status, _, (error_type, message))] = _verdict(background)[2]
    tail = f"；事件流被截断：{_UNPARSEABLE}；{TRUNCATION_CHECK_HINT}"
    if cause == "budget":
        assert (status, error_type, message) == (Status.ERROR, "timeout", "job 超时（预算 60s，已中止）" + tail)
    else:
        assert (status, error_type, message) == (Status.ABORTED, None, DEADLINE_TIMEOUT_MESSAGE + tail)


def test_the_truncation_arbitration_and_the_cutoff_decision_have_one_order():
    """`_ExitOrCutoff.truncate` 与检查线程的到点决定之间的各种先后，按墙钟逐一核对：检查线程已决定超时停止的，墙钟随后调回到截止
    时刻之前，仲裁照样保持超时；没有决定过的，仲裁这一刻墙钟严格晚于截止时刻才置上超时标志，恰在截止时刻与截止之前都不置；仲裁之后
    检查线程不再决定，墙钟过了截止时刻也不置标志，等退出的一方立即返回。"""
    from gherkai_runtime.detached import _ExitOrCutoff

    cutoff = datetime(2026, 7, 19, 0, 1, tzinfo=timezone.utc)
    clock = _SettableClock(cutoff + timedelta(seconds=1))
    kept = _ExitOrCutoff(clock, cutoff)
    assert kept.stop_due()
    clock.now = cutoff - timedelta(seconds=2)
    assert kept.truncate() == (cutoff - timedelta(seconds=2), True)

    for now, timed_out in ((cutoff + timedelta(microseconds=1), True), (cutoff, False), (cutoff - timedelta(seconds=1), False)):
        clock.now = now
        assert _ExitOrCutoff(clock, cutoff).truncate() == (now, timed_out)

    clock.now = cutoff - timedelta(seconds=1)
    first = _ExitOrCutoff(clock, cutoff)
    assert first.truncate() == (cutoff - timedelta(seconds=1), False)
    clock.now = cutoff + timedelta(seconds=5)
    assert (first.stop_due(), first.wait_for_exit(0)) == (False, True)
    assert first.see_exit() == (cutoff + timedelta(seconds=5), False)  # 读回标志：检查线程没有置上它


# ---------- 前台与本机后台对拍停止之后的截断（ADR 0034 机制二「事件流截断」小节「三种执行方式对拍是实施护栏」条）----------
# 前台与本机后台之间另加的几种先后，同一份 worker 输出交给两边，状态、错误类型与说明逐项相同。worker 用 lines_until_stop 形态：先写
# 一段事件行，收到停止请求之后写收尾的几行、再以 0 退出；截止时刻由用例拨动墙钟越过，先后由句柄代理与前台的 sink 回调固定。读端发现
# 坏行之后调度循环在截止之后才处理到它、坏行之前排着截止之后才处理的合法事件这两种，两边作停止决定的时刻不同、停止原因可以不同（同一
# 小节「方式固有的差别」），前台一侧在 core 的 test_schedule 里断言，这里不对拍。


def _event_line(obj: dict) -> bytes:
    return (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")


_NOT_JSON_LINE = b"this is not json\n"
_SCOPE_STARTED = {"type": "scope_started", "scopeId": "a", "sessionId": "n-id"}
_SCENARIO_STARTED = {"type": "scenario_started", "scenarioId": "a:0"}
_SESSION_OPENED = {"type": "session_opened", "scopeId": "a", "name": "n", "origin": "created", "sessionId": "n-id"}
_SESSION_CLOSED = {"type": "session_closed", "scopeId": "a", "name": "n", "release": "confirmed", "sessionId": "n-id",
                   "observedS": 1.0}
_STEP_STARTED = {"type": "step_started", "scenarioId": "a:0", "stepIndex": 0}
_STEP_DONE = {"type": "step_done", "scenarioId": "a:0", "stepIndex": 0, "status": "passed"}
_SCENARIO_PASSED = [{"type": "step_done", "scenarioId": "a:0", "stepIndex": i, "status": "passed"} for i in range(3)] + [
    {"type": "scenario_done", "scenarioId": "a:0", "status": "passed"}, {"type": "scope_done", "scopeId": "a", "sessionId": "n-id"}]
_TIMED_OUT = "job 超时（预算 60s，已中止）"
_TRUNCATED_AFTER_TIMEOUT = f"{_TIMED_OUT}；事件流被截断：{_UNPARSEABLE}；{TRUNCATION_CHECK_HINT}"

# 情形 → (先写的事件、收尾的行、截止之后在停止请求发出之前把墙钟拨回截止之前、前台在收尾的第一条上越过排空上界、说明)
_STOPPED_TRUNCATION_CASES = {
    # 两边都已落定超时之后墙钟回拨，worker 随后发出坏行
    "rollback": ([_SCOPE_STARTED, _SCENARIO_STARTED], [_NOT_JSON_LINE], True, False, _TRUNCATED_AFTER_TIMEOUT),
    # 内容已完整（前台已处理到 scope_done、到点时催收尾），两边都已观察到越过截止时刻之后墙钟回拨，收尾时出坏行
    "rollback-after-scope-done": ([_SCOPE_STARTED, _SCENARIO_STARTED, *_SCENARIO_PASSED], [_NOT_JSON_LINE], True, False,
                                  _TRUNCATED_AFTER_TIMEOUT),
    # 停止请求已发、前台调度循环的积压越过排空上界：关闭时排在队列里的会话关闭事件照常归约
    "backlog-past-drain-bound": ([_SESSION_OPENED, _SCOPE_STARTED, _SCENARIO_STARTED],
                                 [_STEP_STARTED, _STEP_DONE, _SESSION_CLOSED], False, True, _TIMED_OUT),
    # 同上，关闭时队列里还排着截断异常（前面是会话关闭事件）
    "truncation-queued-at-close": ([_SESSION_OPENED, _SCOPE_STARTED, _SCENARIO_STARTED],
                                   [_STEP_STARTED, _STEP_DONE, _SESSION_CLOSED, _NOT_JSON_LINE], False, True,
                                   _TRUNCATED_AFTER_TIMEOUT),
}


class _HoldFirstStop:
    """worker 引擎的代理：每个句柄的第一次停止请求先置 entered、再挡到 release 置位（至多 30 秒），之后的停止请求照常发出；句柄的
    其余成员原样转发。两边由此在停止请求发出之前、截止时刻已经越过的那段间隔里拨回墙钟。"""

    def __init__(self, inner, entered: threading.Event, release: threading.Event) -> None:
        self._inner, self._entered, self._release = inner, entered, release

    def run_scope(self, job, **kw):
        handle, events = self._inner.run_scope(job, **kw)
        return _HoldFirstStop._Handle(handle, self._entered, self._release), events

    class _Handle:
        def __init__(self, inner, entered: threading.Event, release: threading.Event) -> None:
            self._inner, self._entered, self._release = inner, entered, release
            self._lock, self._first = threading.Lock(), True

        def stop(self, grace_period_s):
            with self._lock:
                first, self._first = self._first, False
            if first:
                self._entered.set()
                assert self._release.wait(30), "用例没有放行停止请求"
            return self._inner.stop(grace_period_s)

        def __getattr__(self, name: str):
            return getattr(self._inner, name)


class _JumpableMonotonic:
    """单调时钟：真实的单调时钟加上用例拨过的秒数。"""

    def __init__(self) -> None:
        self.offset = 0.0

    def __call__(self) -> float:
        return time.monotonic() + self.offset


def _wait_reader_done(scope_id: str, timeout_s: float = 10.0) -> None:
    """等前台这个 job 的 reader 线程（schedule 给它起名 gherkai-events-<scope>）结束：事件流结束或截断的异常放进队列之后它即返回。"""
    _wait_until(lambda: not any(t.name == f"gherkai-events-{scope_id}" for t in threading.enumerate()), timeout_s)


@pytest.mark.timeout(60)
@pytest.mark.parametrize("case", list(_STOPPED_TRUNCATION_CASES))
def test_a_truncation_after_the_timeout_stop_gets_the_same_verdict_on_both_sides(tmp_path, monkeypatch, lock_holder, case):
    """前台与本机后台对拍停止之后的截断与积压（真实的子进程 worker、启动器、推进循环与 SQLite；前台经同一种事件记录器）。两边都在截止
    时刻越过之后落定超时、发停止请求（后台是检查线程，前台是调度循环的事件间检查，内容已完整的前台由催收尾落定），worker 收到停止请求
    之后写收尾的行并以 0 退出。
    - 拨回墙钟的两种：停止请求发出之前墙钟拨回截止之前，之后读到的坏行不改写已落定的超时；
    - 积压的两种：前台的调度循环停在收尾的第一条上、越过排空上界，等 reader 线程读完收尾的行（事件流结束或截断的异常已排进队列）
      之后、取第二条之前关闭判定输入，关闭时排队的条目照常处理：会话关闭事件被归约（没有释放提示），排着的截断进说明。后台没有排空上界，
      读到每一行。
    两边的状态、错误类型与说明逐项相同。退出记录：后台带超时标志，截断的那一种退出码未知、带截断一项；前台带 worker 的真实退出码 0，
    截断的那几种另带截断一项——worker 先写坏行、再退出，前台停止调用返回时写下退出码，读线程读到坏行时补写截断，两组先后到达都保留。"""
    from gherkai_core.adapters.event_log import EventRecordingEngine
    from gherkai_core.model import ScenarioStarted, ScopeDone, StepStarted
    from gherkai_core.schedule import ScheduleOpts, schedule

    first, tail, rollback, backlog, message = _STOPPED_TRUNCATION_CASES[case]
    lines_file, stop_lines_file = tmp_path / "lines", tmp_path / "stop-lines"
    lines_file.write_bytes(b"".join(_event_line(e) for e in first))
    stop_lines_file.write_bytes(b"".join(line if isinstance(line, bytes) else _event_line(line) for line in tail))
    monkeypatch.setenv("WORKER_LINES_FILE", str(lines_file))
    monkeypatch.setenv("WORKER_STOP_LINES_FILE", str(stop_lines_file))
    pid_file = tmp_path / "pids"
    monkeypatch.setenv("WORKER_PID_FILE", str(pid_file))
    start = datetime(2026, 7, 19, tzinfo=timezone.utc)
    past, before = start + timedelta(seconds=61), start + timedelta(seconds=30)  # 预算 60 秒，认领时刻即 start
    truncated = _NOT_JSON_LINE in tail
    expected = (Status.ERROR, None, [("a", Status.ERROR, None, ("timeout", message))])

    def cross_then_maybe_roll_back(clock: _SettableClock, entered: threading.Event, release: threading.Event) -> None:
        clock.now = past
        if rollback:
            assert entered.wait(10), "越过截止时刻之后没有发出停止请求"
            clock.now = before
        release.set()

    # 后台
    bg_clock, bg_entered, bg_release = _SettableClock(start), threading.Event(), threading.Event()
    real = _echo_resolver("lines_until_stop")("novaact")
    meta, log, store, launcher = _setup(tmp_path, lock_holder, "lines_until_stop", "a", timeout_s=60.0, clock=bg_clock,
                                        resolver=lambda _name: _HoldFirstStop(real, bg_entered, bg_release))
    reports = _CapturingReports()
    loop = _run_in_thread(meta, log, store, launcher, bg_clock, reports, tmp_path)
    try:
        _wait_until(lambda: len([r for r in log.records() if r.kind == "event"]) == len(first))
        cross_then_maybe_roll_back(bg_clock, bg_entered, bg_release)
        loop.join(20)
        assert not loop.is_alive(), "推进没有结束"
    finally:
        bg_release.set()
        _assert_dead_or_kill(pid_file)
    [bg_exit] = [r.exited for r in log.records() if r.kind == "exit"]
    assert (bg_exit.exit_code, bg_exit.timed_out, bg_exit.truncation) == ((None, True, _UNPARSEABLE) if truncated else (0, True, None))
    [background] = reports.results
    assert _verdict(background) == expected

    # 前台
    fg_pids = tmp_path / "fg-pids"
    monkeypatch.setenv("WORKER_PID_FILE", str(fg_pids))
    fg_clock, fg_mono, fg_entered, fg_release = _SettableClock(start), _JumpableMonotonic(), threading.Event(), threading.Event()
    first_done = threading.Event()
    last_first = ScopeDone if case == "rollback-after-scope-done" else ScenarioStarted

    def sink(_job, event) -> None:
        if isinstance(event, last_first):
            first_done.set()  # 先写的事件都已处理完
        elif backlog and isinstance(event, StepStarted):
            fg_mono.offset += 1000.0  # 越过排空上界（停止请求时刻加宽限 1 秒、再加余量 5 秒）
            _wait_reader_done("a")

    fg_log = SqliteEventLog(tmp_path / "fg-events.db")
    engine = EventRecordingEngine(_HoldFirstStop(_echo_resolver("lines_until_stop")("novaact"), fg_entered, fg_release), fg_log)
    out: dict = {}
    foreground = _in_thread(lambda: out.setdefault("ex", schedule(
        meta, lambda _name: engine, sink,
        opts=ScheduleOpts(max_concurrency=1, grace_period_s=1.0, wall_clock=fg_clock, clock=fg_mono, heartbeat_interval_s=0.05))))
    try:
        assert first_done.wait(10), "前台没有处理完先写的事件"
        cross_then_maybe_roll_back(fg_clock, fg_entered, fg_release)
        foreground.join(20)
        assert not foreground.is_alive(), "前台没有结束"
    finally:
        fg_release.set()
        _assert_dead_or_kill(fg_pids)
    assert _verdict(_foreground_result(out["ex"])) == expected
    [fg_exit] = [r.exited for r in fg_log.records() if r.kind == "exit"]
    assert (fg_exit.exit_code, fg_exit.timed_out, fg_exit.truncation) == (0, False, _UNPARSEABLE if truncated else None)


# ---------- 判定存储的装配与保存明细失败（ADR 0030 决定三「保存明细失败」条）----------


class _FlakySaves:
    """代理判定存储：前 fail_first 次保存抛 OSError（磁盘写不进），之后原样转交；saves 依次记下每次保存的 (scope_id, 标识, 成败)。
    读与探活原样转交。"""

    def __init__(self, inner, *, fail_first: int) -> None:
        self._inner, self._left, self.saves = inner, fail_first, []

    def save_job_result(self, run_id, result_id, job):
        if self._left > 0:
            self._left -= 1
            self.saves.append((job.scope_id, result_id, "failed"))
            raise OSError(28, "No space left on device")
        self._inner.save_job_result(run_id, result_id, job)
        self.saves.append((job.scope_id, result_id, "saved"))

    def load_job_result(self, run_id, result_id):
        return self._inner.load_job_result(run_id, result_id)

    def preflight(self) -> None:
        self._inner.preflight()


def test_assembly_takes_the_result_store_from_the_single_local_entry(tmp_path, monkeypatch, lock_holder):
    """后台推进进程的装配经 `compose.local_result_store` 取判定存储，与前台 run 的 `build_local_stores` 是同一个入口，保存失败的
    退避重试因此对两种推进器一致。换掉那个入口，这里拿到的就是换上的那一个、入参是 report_dir；不换时拿到的是带
    重试的那一种。"""
    from gherkai_core.adapters.result_store.retrying import RetryingResultStore
    from gherkai_runtime import compose

    assert isinstance(_assembled(lock_holder, tmp_path / "plain", _def("run-rs"), region="us-east-1").result_store,
                      RetryingResultStore)
    seen: list = []
    sentinel = object()
    monkeypatch.setattr(compose, "local_result_store", lambda root: seen.append(root) or sentinel)
    assert _assembled(lock_holder, tmp_path / "swapped", _def("run-rs"), region="us-east-1").result_store is sentinel
    assert seen == [tmp_path / "swapped"]


def test_a_failed_save_is_retried_with_the_same_id_and_the_terminal_state_names_it(tmp_path, lock_holder):
    """后台推进保存判定明细失败一次：判定存储等 1 秒之后再保存，两次用同一个标识；存成之后照常写下终态并点名这个标识，run 照常通过，
    报告附上的就是这一份，推进循环不抛。判定存储照组合根的形态装配（本机文件存储外面套保存重试），等待换成记录。"""
    from gherkai_core.adapters.result_store.retrying import RetryingResultStore

    meta, log, store, launcher = _setup(tmp_path, lock_holder, "pass", "a")
    flaky, sleeps, reports = _FlakySaves(LocalResultStore(tmp_path), fail_first=1), [], _CapturingReports()
    run_reconcile_loop("run-1", meta, log, store, launcher, max_concurrency=1, poll_interval_s=0.05, clock=_now,
                       result_store=RetryingResultStore(flaky, sleep=sleeps.append), report_store=reports)

    assert [(sid, outcome) for sid, _rid, outcome in flaky.saves] == [("a", "failed"), ("a", "saved")]
    first_id, second_id = (rid for _sid, rid, _outcome in flaky.saves)
    assert first_id == second_id and sleeps == [1.0]
    state = store.load_run_state("run-1")
    assert (state.status, state.jobs["a"].status, state.jobs["a"].result_id) == (Status.PASSED, Status.PASSED, first_id)
    [result] = reports.results
    assert list(result.details) == [LocalResultStore(tmp_path).load_job_result("run-1", first_id)]


def test_advance_local_run_stops_when_saves_keep_failing(tmp_path, monkeypatch, lock_holder):
    """保存判定明细一直失败（磁盘写不进）：重试 3 次（间隔 1、2、4 秒，四次都用同一个标识）之后 OSError 原样穿出后台推进进程的推进
    入口，说明与退出码由调用方给出；这个 job 不写终态、在记录里仍为 running、不点名，run 没有结束，不生成报告。组合根照真实装配，只把
    引擎换成 echo_worker、把判定存储的装配入口换成「一直失败的本机文件存储外面套等待换成记录的重试」。"""
    from gherkai_core.adapters.result_store.retrying import RetryingResultStore
    from gherkai_core.persist import initial_run_state
    from gherkai_runtime import compose, detached

    meta = _def("run-f", max_concurrency=1)
    started_at = compose.now_iso()
    LocalRunStore(tmp_path, detached=True, lock_holder=lock_holder).create_run(
        meta, initial_run_state(meta, started_at=started_at))
    monkeypatch.setenv("AWS_REGION", "us-test-9")
    env = {**os.environ, "WORKER_MODE": "pass"}
    monkeypatch.setattr(compose, "build_engines",
                        lambda **kw: {"novaact": SubprocessEngine(cmd=[sys.executable, _ECHO], env=env)})
    monkeypatch.setattr(compose, "engine_min_grace", lambda _engine, **kw: 1.0)
    stores: list[_FlakySaves] = []
    sleeps: list[float] = []

    def _always_failing(root):
        stores.append(_FlakySaves(LocalResultStore(root), fail_first=1_000))
        return RetryingResultStore(stores[-1], sleep=sleeps.append)

    monkeypatch.setattr(compose, "local_result_store", _always_failing)
    parts = detached.assemble_local_run(meta, str(tmp_path), region=None, profile=None, cli_version="1.5.0")

    assert outcome(detached.advance_local_run, parts, meta, poll_interval_s=0.01) == Raised(
        OSError, "[Errno 28] No space left on device")

    [flaky] = stores
    # 标识每次保存新生成：第一次的按它的形态比，其余三次须与它相同
    rid = flaky.saves[0][1]
    assert typed((rid, flaky.saves, sleeps)) == (matching_text("[0-9a-f]{16}"), [("a", rid, "failed")] * 4, [1.0, 2.0, 4.0])
    state = LocalRunStore(tmp_path).load_run_state("run-f")
    # 认领时刻取自真实的钟：只核它是建 run 之后的带时区时刻；已处理到的序号 7 是 echo_worker 在 pass 模式下的最后一个事件
    assert typed(state) == RunState(
        run_id="run-f", status=Status.RUNNING,
        jobs={"a": JobState(scope_id="a", status=Status.RUNNING, session_id="echo-sess",
                            claimed_at=matching("<建 run 之后的认领时刻>",
                                                lambda t: datetime.fromisoformat(t) >= datetime.fromisoformat(started_at)),
                            result_id=None, message=None)},
        started_at=started_at, ended_at=None, high_water_mark=7, message=None, claim_count=1)
    # 没有存下判定明细，也没有报告与清单
    assert sorted(tree(tmp_path / "run-f")) == [".", ".runstate.lock", "events.db", "run_meta.json", "run_state.json"]


# ---------- 后台推进进程不读配置文件（ADR 0053 决策 1）----------


def test_the_runtime_package_never_imports_the_cli_package():
    """后台推进进程按运行定义推进、不读项目配置文件（ADR 0053 决策 1）：配置文件那一层由命令行工具在启动它之前解析好、经参数与运行
    定义传入。结构上，本包的任何模块都不导入命令行工具的包（配置文件的读法在那里），推进与装配所在的 detached 模块连这个包名都不出现
    （经字符串动态导入同样被挡住）。扫描面是本包目录下全部源文件，一个都没扫到时失败，不静默空扫。"""
    import ast
    import inspect

    from gherkai_runtime import detached

    root = Path(detached.__file__).resolve().parent
    sources = sorted(root.glob("*.py"))
    assert len(sources) >= 5, sources
    offenders = []
    for path in sources:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
            names = ([a.name for a in node.names] if isinstance(node, ast.Import)
                     else [node.module or ""] if isinstance(node, ast.ImportFrom) else [])
            offenders += [(path.name, n) for n in names if n == "gherkai_cli" or n.startswith("gherkai_cli.")]
    assert offenders == []
    assert "gherkai_cli" not in inspect.getsource(detached)
