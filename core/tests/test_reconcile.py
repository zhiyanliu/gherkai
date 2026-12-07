"""reconciler tick 测试：推进编排 + 幂等 + CAS 起 job + 逐 job 写序 + 到期处理。

用真 SqliteEventLog + RunStore（LocalRunStore，部分用例另以 moto 上的 DynamoDBRunStore 对拍；以几个推进器重叠推进为前提的用例只用
DynamoDBRunStore：本机一个 run 任何时刻至多一个推进器，ADR 0034「推进器与触发源」）+ fake Launcher（记录被 launch 的 job，
不起真进程）+ 记下每次保存的判定存储（`_RecordingResultStore`，部分用例套在真 LocalResultStore 外面）与注入的假墙钟验证 tick 逻辑：
- 首 tick 从全 pending 起首批（≤max_concurrency），每次认领前另取一次时刻作认领时刻，截止时刻随 launch 交出；
- 逐 job 写序（ADR 0030 决定三、ADR 0034 机制三「run 级状态只进不退」条④的步骤）：每一轮为已有结果的 job 各存一份带标识的判定明细、
  再以一次终态写记下它们的终态并点名各自的那一份，run 的状态随之写下；投影只前进、不越过 running；推进决策在这一轮读到的运行态加上
  终态写的作用上作出，同一轮就能腾出并发位、判出「没有执行中的 job」；
- 按 job 判断快照：在这一轮读到的运行态里不带认领时刻的 job 这一轮不写，别的 job 照写；
- 幂等：重复 tick 不重复 launch（CAS 挡）；
- 已过停止启动的时刻：不认领；没有执行中的 job、仍有未启动的就做到期的结束写，写下时有 running 的 job 即写不成；
- 同一轮里认领因已过停止启动而没做时重新决策一次；
- 结果（TickResult）里的三种（TickOutcome）：继续推进 / 这一方的写使 run 成为终态 / run 已结束而使它成为终态的不是这一方；推进步骤不交回
  明细，报告由宿主经 `write_report_from_record` 从记录生成：读运行态，按其中点名的标识读回明细（ADR 0030 决定三「点名」条）；
- 结果另带事件流截断、仍在执行、没有退出记录的 job：取自这一遍读到的记录与运行态，重做时只取重做那一遍的；本机事件库上恒为空。
并发与先后类的性质用固定先后构造：在读与写之间经包装的 RunStore 或事件日志插入另一方的动作。
纯编排逻辑（launch 被 fake、时钟被注入）→ 绿即够；真进程脱离 / SQLite 并发是真实运行边界。
"""
from __future__ import annotations

import errno
import logging
import sys
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from gherkai_core.adapters.event_log import SqliteEventLog
from gherkai_core.adapters.result_store.local import LocalResultStore
from gherkai_core.adapters.run_store.local import LocalRunStore
from gherkai_core.errors import NamedDetailMissing
from gherkai_core.model import (
    Job, JobOutcome, JobResult, JobState, RunMeta, RunResult, RunState, Scenario, ScenarioResult, Status, Step)
from gherkai_core.project import DEADLINE_TIMEOUT_MESSAGE
from gherkai_core.reconcile import TickOutcome, TickResult, generate_report_from_record, tick, write_report_from_record
from gherkai_core.run_status import RUN_ENDINGS, CommitOutcome
from gherkai_core.serialize import CommonPartUnreadable, instant_to_iso
from gherkai_core.wire import WORKER_PROTOCOL_VERSION
from tests.fake_engine import FAR_DEADLINE

# 整份出口的共用辅助在 cli/tests（与 _doc_rules.py 同样经 sys.path 复用）
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli" / "tests"))
from _exits import (  # noqa: E402
    AwsRequest, CallExit, File, FileOp, Raised, aws_requests, call_exit, file_ops, json_doc, matching, outcome, tree, typed)

T0 = datetime(2030, 1, 1, tzinfo=timezone.utc)  # 假墙钟的零点（远早于 FAR_DEADLINE）


def _at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def _iso(seconds: float) -> str:
    return instant_to_iso(_at(seconds))


class Clock:
    """假墙钟：依次返回给定的时刻（秒，相对 T0），用完之后停在最后一个；记下读取次数。"""

    def __init__(self, *seconds: float) -> None:
        self._seq = list(seconds) or [0.0]
        self.reads = 0

    def set(self, *seconds: float) -> None:
        self._seq = list(seconds)

    def __call__(self) -> datetime:
        self.reads += 1
        s = self._seq.pop(0) if len(self._seq) > 1 else self._seq[0]
        return _at(s)


class FakeLauncher:
    def __init__(self) -> None:
        self.launched: list[str] = []
        self.cutoff_at: dict[str, datetime] = {}

    def launch(self, job: Job, *, cutoff_at: datetime) -> None:
        self.launched.append(job.scope_id)
        self.cutoff_at[job.scope_id] = cutoff_at


class _RecordingResultStore:
    """记下每次保存的判定存储：saved 是存下的明细、ids 是 (scope_id, 标识)，都按保存的次序；按标识读回，loads 记下读过的标识。

    给了 inner 时存与读都转交给它（几个替身可以共用一处存放，各自记下自己的保存）；没给时存在内存里。fail 为 True 时每次保存都抛
    OSError。seq 与别的替身共用，用来核对写的先后。"""

    def __init__(self, seq: list | None = None, fail: bool = False, *, inner=None) -> None:
        self.seq = seq if seq is not None else []
        self.fail, self.inner = fail, inner
        self.saved: list[JobResult] = []
        self.ids: list[tuple[str, str]] = []
        self.loads: list[str] = []
        self._by_id: dict[str, JobResult] = {}

    def save_job_result(self, run_id, result_id, jr):
        if self.fail:
            raise OSError("S3 不可达")
        if self.inner is not None:
            self.inner.save_job_result(run_id, result_id, jr)
        else:
            self._by_id[result_id] = jr
        self.seq.append(("verdict", jr.scope_id, jr.status))
        self.saved.append(jr)
        self.ids.append((jr.scope_id, result_id))

    def load_job_result(self, run_id, result_id):
        self.loads.append(result_id)
        if self.inner is not None:
            return self.inner.load_job_result(run_id, result_id)
        return self._by_id.get(result_id)

    def id_of(self, scope_id: str) -> str:
        """这个 job 唯一一次保存所用的标识（存过不止一次时报错，免得断言取错一份）。"""
        (rid,) = [rid for sid, rid in self.ids if sid == scope_id]
        return rid


def _job(sid: str) -> Job:
    return Job(scope_id=sid, scope_name=sid, engine="novaact",
               scenarios=(Scenario(id=f"{sid}:1", name="s", steps=(Step(0, "Given", "x"),)),), timeout_s=300.0)


def _meta(*sids: str, deadline_at: str = FAR_DEADLINE) -> RunMeta:
    return RunMeta(run_id="run-1", created_at="t0", jobs=tuple(_job(s) for s in sids), deadline_at=deadline_at,
                   worker_protocol_version=WORKER_PROTOCOL_VERSION)


# 期限在 T0 之后 100 秒：停止启动的时刻是 T0+40
_NEAR = instant_to_iso(_at(100))
_DEADLINE_ENDING = RUN_ENDINGS["deadline"]  # 到期的结束写：run 级说明与没有启动的 job 的说明


def _initial(*sids: str) -> RunState:
    return RunState(run_id="run-1", status=Status.PENDING, jobs={s: JobState(s, Status.PENDING) for s in sids},
                    started_at=_iso(0), high_water_mark=0)


def _setup(tmp_path, *sids: str, deadline_at: str = FAR_DEADLINE, store=None, lock_holder=None):
    meta = _meta(*sids, deadline_at=deadline_at)
    log = SqliteEventLog(tmp_path / "e.db")
    store = store if store is not None else LocalRunStore(tmp_path, lock_holder=lock_holder)
    store.create_run(meta, _initial(*sids))
    return meta, log, store


def _done_events(log, sid, base=1, exit_code=0):
    """给某 scope 落「运行完成 passed + 退出」的完整事件序列。"""
    log.append_event(sid, base, f'{{"type":"scope_started","scopeId":"{sid}","sessionId":"s"}}', 1.0)
    log.append_event(sid, base + 1, f'{{"type":"scenario_done","scenarioId":"{sid}:1","status":"passed"}}', 2.0)
    log.append_event(sid, base + 2, f'{{"type":"scope_done","scopeId":"{sid}"}}', 3.0)
    log.record_exit(sid, exit_code)


def _job_files(root) -> list[str]:
    """run-1 的判定明细目录里的文件名（排序后）。"""
    jobs_dir = root / "run-1" / "jobs"
    return sorted(p.name for p in jobs_dir.iterdir()) if jobs_dir.exists() else []


class _Store:
    """把一个 RunStore 包一层：记下 tick 发出的写（投影、认领、终态写、结束写）、每次终态写给出的 job 与每次投影写交出的运行态，并可在
    某个入口被调用之前或之后插入另一方的动作（各只插一次），用来固定读与写之间的先后。插入的动作直接用里面那个 store，不计入记录。"""

    def __init__(self, inner) -> None:
        self.inner = inner
        self.writes: list[str] = []
        self.commits: list[tuple[tuple[str, Status], ...]] = []
        self.projections: list[RunState] = []
        self.before: dict[str, Callable[[], None]] = {}
        self.after: dict[str, Callable[[], None]] = {}

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def _call(self, name: str, *args, **kwargs):
        hook = self.before.pop(name, None)
        if hook is not None:
            hook()
        result = getattr(self.inner, name)(*args, **kwargs)
        hook = self.after.pop(name, None)
        if hook is not None:
            hook()
        return result

    def clear(self) -> None:
        self.writes.clear()
        self.commits.clear()
        self.projections.clear()

    def load_run_state(self, run_id):
        return self._call("load_run_state", run_id)

    def load_run_state_unless_finished(self, run_id):
        return self._call("load_run_state_unless_finished", run_id)

    def project_state(self, run_id, state):
        self.writes.append("project_state")
        self.projections.append(state)
        return self._call("project_state", run_id, state)

    def try_claim_job(self, run_id, scope_id, *, claimed_at=None):
        self.writes.append("try_claim_job")
        return self._call("try_claim_job", run_id, scope_id, claimed_at=claimed_at)

    def commit_job_states(self, run_id, job_states, *, ended_at):
        self.writes.append("commit_job_states")
        self.commits.append(tuple((js.scope_id, js.status) for js in job_states))
        return self._call("commit_job_states", run_id, job_states, ended_at=ended_at)

    def end_run(self, run_id, ending, *, ended_at):
        self.writes.append("end_run")
        return self._call("end_run", run_id, ending, ended_at=ended_at)


@pytest.fixture(params=["local", "ddb"])
def any_store(request, tmp_path, lock_holder):
    """两个 RunStore adapter 各来一遍（对拍），外面包一层 `_Store`：本机用 tmp_path，云端用 moto 建好的表。"""
    if request.param == "local":
        return _Store(LocalRunStore(tmp_path, lock_holder=lock_holder))
    return _Store(request.getfixturevalue("ddb_run_store"))


def test_first_tick_starts_up_to_concurrency(tmp_path, lock_holder):
    meta, log, store = _setup(tmp_path, "a", "b", "c", lock_holder=lock_holder)
    launcher = FakeLauncher()
    done = tick("run-1", meta, log, store, launcher, max_concurrency=2, clock=Clock(), result_store=_RecordingResultStore())
    assert done.outcome is TickOutcome.CONTINUE
    assert len(launcher.launched) == 2  # 起首批 2 个
    # 被 claim 的两个在 RunStore 里是 running
    state = store.load_run_state("run-1")
    running = [s for s, js in state.jobs.items() if js.status == Status.RUNNING]
    assert len(running) == 2


def test_each_claim_takes_its_own_time_and_launch_receives_the_cutoff(tmp_path, lock_holder):
    """每次认领之前另取一次时刻作认领时刻（ADR 0054 决策二后台推进条「时刻」）：靠后的认领不沿用轮首的时刻。写进运行态的认领时刻
    与算截止时刻的是同一个值；截止时刻是认领时刻加预算，随 launch 交出。"""
    meta, log, store = _setup(tmp_path, "a", "b", lock_holder=lock_holder)
    launcher = FakeLauncher()
    tick("run-1", meta, log, store, launcher, max_concurrency=2, clock=Clock(0, 1, 7), result_store=_RecordingResultStore())
    state = store.load_run_state("run-1")
    assert (state.jobs["a"].claimed_at, state.jobs["b"].claimed_at) == (_iso(1), _iso(7))
    assert launcher.cutoff_at == {"a": _at(301), "b": _at(307)}


def test_cutoff_is_capped_by_the_run_deadline(tmp_path, lock_holder):
    """截止时刻以运行期限封顶（ADR 0054 决策二第 2 条）：认领时刻加预算晚于期限时，交给 launch 的是期限本身。"""
    meta, log, store = _setup(tmp_path, "a", deadline_at=_NEAR, lock_holder=lock_holder)
    launcher = FakeLauncher()
    tick("run-1", meta, log, store, launcher, max_concurrency=1, clock=Clock(0, 1), result_store=_RecordingResultStore())
    assert launcher.cutoff_at == {"a": _at(100)}


def test_tick_idempotent_no_double_launch(tmp_path, lock_holder):
    """重复 tick 不重复 launch（CAS 挡已 running，机制四）。"""
    meta, log, store = _setup(tmp_path, "a", "b", lock_holder=lock_holder)
    launcher, rs = FakeLauncher(), _RecordingResultStore()
    tick("run-1", meta, log, store, launcher, max_concurrency=2, clock=Clock(), result_store=rs)
    n1 = len(launcher.launched)
    tick("run-1", meta, log, store, launcher, max_concurrency=2, clock=Clock(), result_store=rs)  # 再 tick
    assert len(launcher.launched) == n1  # 没多起（a/b 已 running）


def test_tick_starts_next_after_completion(tmp_path, lock_holder):
    """一个 job 完成（两件都要齐）后，同一轮先记下它的终态，再用腾出的并发位起下一个 pending。"""
    meta, log, store = _setup(tmp_path, "a", "b", "c", lock_holder=lock_holder)
    launcher, rs = FakeLauncher(), _RecordingResultStore()
    tick("run-1", meta, log, store, launcher, max_concurrency=2, clock=Clock(), result_store=rs)  # 起 a,b
    _done_events(log, "a")
    tick("run-1", meta, log, store, launcher, max_concurrency=2, clock=Clock(10), result_store=rs)
    assert "c" in launcher.launched  # a 完成腾位 → c 被起
    assert store.load_run_state("run-1").jobs["a"].status == Status.PASSED


def test_tick_commits_when_all_done(tmp_path, lock_holder):
    """全部 job 两件都要齐 → 这一方的终态写使 run 成为终态：返回 COMMITTED，job 的终态点名这一轮存下的那一份明细，run 的状态按取法
    写下，ended_at 是这一轮读运行态之前取的时刻。"""
    meta, log, store = _setup(tmp_path, "a", lock_holder=lock_holder)
    rs = _RecordingResultStore()
    tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=2, clock=Clock(), result_store=rs)  # 起 a
    _done_events(log, "a")
    done = tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=2, clock=Clock(20), result_store=rs)
    assert done.outcome is TickOutcome.COMMITTED
    assert [(jr.scope_id, jr.status) for jr in rs.saved] == [("a", Status.PASSED)]
    state = store.load_run_state("run-1")
    assert (state.status, state.ended_at, state.message) == (Status.PASSED, _iso(20), None)
    assert state.jobs["a"].result_id == rs.id_of("a")


def test_tick_nonzero_exit_commits_error(tmp_path, lock_holder):
    """job 非0退出（机制二）→ 该 job error → run 按取法为 error。"""
    meta, log, store = _setup(tmp_path, "a", lock_holder=lock_holder)
    rs = _RecordingResultStore()
    tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=2, clock=Clock(), result_store=rs)
    _done_events(log, "a", exit_code=1)  # 内容 passed 但进程非干净退出
    done = tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=2, clock=Clock(20), result_store=rs)
    assert done.outcome is TickOutcome.COMMITTED
    assert store.load_run_state("run-1").status == Status.ERROR


def test_tick_after_commit_reads_existing_terminal(tmp_path, lock_holder):
    """run 成为终态之后再 tick：读到既有终态即停（ADR 0034 机制三「run 级状态只进不退」条④），终态只写一次（ended_at 仍首次）。

    两次结果都让宿主结束推进：首次是这一方的写使 run 成为终态（宿主写报告），第二次是 run 已结束（宿主不写报告）——
    宿主不会因「别人已使 run 成为终态」永远等不到结束。"""
    meta, log, store = _setup(tmp_path, "a", lock_holder=lock_holder)
    rs = _RecordingResultStore()
    tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=2, clock=Clock(), result_store=rs)
    _done_events(log, "a")
    d1 = tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=2, clock=Clock(20), result_store=rs)
    d2 = tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=2, clock=Clock(30), result_store=rs)
    assert d1.outcome is TickOutcome.COMMITTED and d2.outcome is TickOutcome.ENDED
    assert store.load_run_state("run-1").ended_at == _iso(20)  # 终态只写一次（首次的时刻，未被第二次覆盖）
    assert len(rs.saved) == 1  # 读到既有终态的那一轮不再存明细


class _SpyRunStore(LocalRunStore):
    """真 LocalRunStore，另记下 tick 发出的写（投影、认领、终态写、结束写）。"""

    def __init__(self, root, **kwargs) -> None:
        super().__init__(root, **kwargs)
        self.writes: list[str] = []

    def project_state(self, run_id, state):
        self.writes.append("project_state")
        return super().project_state(run_id, state)

    def try_claim_job(self, run_id, scope_id, *, claimed_at=None):
        self.writes.append("try_claim_job")
        return super().try_claim_job(run_id, scope_id, claimed_at=claimed_at)

    def commit_job_states(self, run_id, job_states, *, ended_at):
        self.writes.append("commit_job_states")
        return super().commit_job_states(run_id, job_states, ended_at=ended_at)

    def end_run(self, run_id, ending, *, ended_at):
        self.writes.append("end_run")
        return super().end_run(run_id, ending, ended_at=ended_at)


class _CountingEventLog(SqliteEventLog):
    def __init__(self, path) -> None:
        super().__init__(path)
        self.record_reads = 0

    def records(self):
        self.record_reads += 1
        return super().records()


def test_tick_on_an_ended_run_reads_existing_terminal(tmp_path, lock_holder):
    """库中 run 已结束（这里是处置的结束写，两个 job 都没有启动、记 skipped）：tick 返回 ENDED，
    不读事件、不投影、不认领、不启动、不落判定真值（ADR 0034 机制三「run 级状态只进不退」条④）。

    不判停时，这一轮照常读事件、发出投影写，再提议启动（被认领条件挡下）。"""
    meta = _meta("a", "b")
    log = _CountingEventLog(tmp_path / "e.db")
    store = _SpyRunStore(tmp_path, lock_holder=lock_holder)
    store.create_run(meta, _initial("a", "b"))
    assert store.end_run("run-1", RUN_ENDINGS["settle-advancer-exited"], ended_at="t1") is True
    store.writes.clear()
    _done_events(log, "a")  # 库里有事件也不读
    before = store.load_run_state("run-1")
    launcher, rs = FakeLauncher(), _RecordingResultStore()

    ticked = tick("run-1", meta, log, store, launcher, max_concurrency=2, clock=Clock(), result_store=rs)

    assert ticked == (TickOutcome.ENDED, ())  # 没有读事件，也就不交回事件流截断的 job
    assert launcher.launched == [] and rs.saved == []
    assert store.writes == [] and log.record_reads == 0
    assert store.load_run_state("run-1") == before


def test_commit_lost_to_another_advancer_ends_without_a_result(tmp_path, lock_holder):
    """终态写写不成（并发推进器在本轮读 baseline 之后先使 run 成为终态）：终态写报告 run 在这次写之前已是终态，返回 ENDED、不另读，
    宿主不生成报告；这一方的明细照常先存下（写序不变），但没被点名；库中的终态与点名都是先写成的那一方的（ADR 0034 机制三「run 级
    状态只进不退」条④第 6 步与同条 K2，ADR 0030 决定三「被点名的那一份」条）。"""

    class _LosesCommit(LocalRunStore):
        def __init__(self, root, **kwargs) -> None:
            super().__init__(root, **kwargs)
            self.results: list[CommitOutcome] = []

        def commit_job_states(self, run_id, job_states, *, ended_at):
            # 另一推进器先写成：它点名的是它自己那次保存的标识
            super().commit_job_states(run_id, [replace(js, result_id="00000000000000ff") for js in job_states],
                                      ended_at="other")
            self.results.append(super().commit_job_states(run_id, job_states, ended_at=ended_at))
            return self.results[-1]

    meta, log, store = _setup(tmp_path, "a", store=_LosesCommit(tmp_path, lock_holder=lock_holder))
    tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=1, clock=Clock(), result_store=_RecordingResultStore())
    _done_events(log, "a")
    rs = _RecordingResultStore()

    ticked = tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=1, clock=Clock(20), result_store=rs)

    assert ticked.outcome is TickOutcome.ENDED
    assert store.results == [CommitOutcome.ALREADY_ENDED]  # 本实例确实写输
    assert [jr.scope_id for jr in rs.saved] == ["a"]
    state = store.load_run_state("run-1")
    assert state.status == Status.PASSED and state.ended_at == "other"
    assert state.jobs["a"].result_id == "00000000000000ff" != rs.id_of("a")


def test_commit_finding_the_run_ended_elsewhere_stops_without_claiming(any_store, tmp_path):
    """终态写返回 ALREADY_ENDED（读运行态之后、终态写之前，别处以结束写结束了 run）：返回 ENDED，之后不认领、不启动，也不另读；
    明细在终态写之前已存下（写序不变），没被点名：结束写不点名，a 由它记为 aborted、不带标识。仍有 pending 的 job 也不再提议启动。"""
    meta, log, store = _setup(tmp_path, "a", "b", store=any_store)
    tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=1, clock=Clock(0, 1),
         result_store=_RecordingResultStore())  # 起 a
    _done_events(log, "a")
    store.clear()
    store.before["commit_job_states"] = lambda: store.inner.end_run(
        "run-1", RUN_ENDINGS["settle-advancer-exited"], ended_at="other")
    launcher, rs = FakeLauncher(), _RecordingResultStore()

    ticked = tick("run-1", meta, log, store, launcher, max_concurrency=1, clock=Clock(10), result_store=rs)

    assert ticked.outcome is TickOutcome.ENDED
    assert store.writes == ["project_state", "commit_job_states"]  # 没有认领
    assert launcher.launched == [] and [jr.scope_id for jr in rs.saved] == ["a"]
    state = store.load_run_state("run-1")
    assert (state.status, state.ended_at, state.jobs["a"].status, state.jobs["b"].status) == (
        Status.ABORTED, "other", Status.ABORTED, Status.SKIPPED)
    assert (state.jobs["a"].result_id, state.jobs["b"].result_id) == (None, None)


def test_ending_inserted_after_baseline_read_continues_then_stops(tmp_path, lock_holder):
    """结束写插在本轮读 baseline 之后：本轮不在判停之内，投影写被终态守卫挡下、认领被条件挡下，返回 CONTINUE；
    下一轮读到终态即停（ADR 0034 机制三「run 级状态只进不退」条④末句）。"""

    class _EndedRightAfterRead(LocalRunStore):
        armed = False

        def load_run_state_unless_finished(self, run_id):
            read = super().load_run_state_unless_finished(run_id)
            if self.armed:
                self.armed = False
                assert self.end_run(run_id, RUN_ENDINGS["settle-advancer-exited"], ended_at="other") is True
            return read

    meta, log, store = _setup(tmp_path, "a", store=_EndedRightAfterRead(tmp_path, lock_holder=lock_holder))
    launcher, rs = FakeLauncher(), _RecordingResultStore()
    store.armed = True

    assert tick("run-1", meta, log, store, launcher, max_concurrency=1, clock=Clock(),
                result_store=rs).outcome is TickOutcome.CONTINUE
    assert launcher.launched == []  # 认领被「run 未结束」条件挡下
    assert tick("run-1", meta, log, store, launcher, max_concurrency=1, clock=Clock(),
                result_store=rs).outcome is TickOutcome.ENDED
    state = store.load_run_state("run-1")
    assert (state.status, state.ended_at, state.jobs["a"].status) == (Status.ABORTED, "other", Status.SKIPPED)


# ---------- launch 失败补偿（ADR 0034 机制二推论、ADR 0054 决策二后台推进条「时刻」）----------

class BoomLauncher:
    """launch 必抛的 fake（RunTask 放置失败/task-def 配错/Popen OSError 的抽象）；可在抛出前推进假墙钟（启动调用拖过截止时刻）。"""

    def __init__(self, clock: Clock | None = None, then: float | None = None) -> None:
        self.attempts: list[str] = []
        self._clock, self._then = clock, then

    def launch(self, job: Job, *, cutoff_at: datetime) -> None:
        self.attempts.append(job.scope_id)
        if self._clock is not None and self._then is not None:
            self._clock.set(self._then)
        raise RuntimeError(f"boom: {job.scope_id}")


def _claimed(store) -> dict[str, datetime]:
    from gherkai_core.serialize import instant_from_iso
    return {sid: instant_from_iso(js.claimed_at) for sid, js in store.load_run_state("run-1").jobs.items() if js.claimed_at}


def test_launch_failure_does_not_wedge_run(tmp_path, lock_holder):
    """launch 抛异常 → 补偿记退出 → 下轮判 ERROR 收敛，run 不 wedge（ADR 0034 机制二推论）。"""
    meta, log, store = _setup(tmp_path, "a", "b", lock_holder=lock_holder)
    boom, rs = BoomLauncher(), _RecordingResultStore()
    # tick1：两个 job 都被 claim、launch 都抛异常——异常不向外抛出、补偿落 task_exited
    assert tick("run-1", meta, log, store, boom, max_concurrency=2, clock=Clock(),
                result_store=rs).outcome is TickOutcome.CONTINUE
    assert boom.attempts == ["a", "b"]  # 第一个失败不拖垮第二个（失败隔离）
    # tick2：重放看到退出码未知 → 两 job ERROR → 一次终态写记下两者，run 随之成为终态
    assert tick("run-1", meta, log, store, boom, max_concurrency=2, clock=Clock(5),
                result_store=rs).outcome is TickOutcome.COMMITTED
    state = store.load_run_state("run-1")
    assert state.status == Status.ERROR
    assert all(js.status == Status.ERROR for js in state.jobs.values())
    assert boom.attempts == ["a", "b"]  # 不重复 launch（已 ERROR、plan_next 不再提议）


def test_launch_failure_records_unknown_exit_with_the_same_reason_as_the_foreground(tmp_path, lock_holder):
    """launch 抛错的补偿与前台起 worker 失败交给终结函数的输入相同：退出码未知、原因是「起 worker 失败：异常文本」，不再用平台哨兵
    退出码；退出时刻是失败时取的那一刻（截止时刻之前），不带超时标志；job 的说明就是这句原因，与前台逐字相同。"""
    from gherkai_core.project import project_full

    meta, log, store = _setup(tmp_path, "a", lock_holder=lock_holder)
    tick("run-1", meta, log, store, BoomLauncher(), max_concurrency=1, clock=Clock(), result_store=_RecordingResultStore())
    (exit_rec,) = [r.exited for r in log.records() if r.kind == "exit"]
    assert (exit_rec.exit_code, exit_rec.timed_out, exit_rec.reason) == (None, False, "起 worker 失败：boom: a")
    assert exit_rec.exited_at == _at(0)
    (jr,) = project_full(meta, log.records(), claimed_at=_claimed(store))
    assert (jr.status, jr.error_type, jr.message) == (Status.ERROR, "engine_error", "起 worker 失败：boom: a")


@pytest.mark.parametrize("deadline_at, expected", [
    (FAR_DEADLINE, (Status.ERROR, "timeout", "job 超时（预算 300s，已中止）")),
    (_NEAR, (Status.ABORTED, None, DEADLINE_TIMEOUT_MESSAGE)),
])
def test_launch_failure_after_the_cutoff_projects_as_timeout(tmp_path, deadline_at, expected, lock_holder):
    """启动调用失败时再取一次时刻，记为退出时刻：补偿只记这个事实、不带超时标志，投影时它晚于这个 job 的截止时刻即按到点处理，与前台
    起 worker 失败的分支得到同一个判定；按起作用的那个截止时刻记：预算是 error 加 timeout，期限是 aborted（ADR 0031 决定一）。"""
    from gherkai_core.project import project_full

    meta, log, store = _setup(tmp_path, "a", deadline_at=deadline_at, lock_holder=lock_holder)
    clock = Clock(0, 1)
    tick("run-1", meta, log, store, BoomLauncher(clock, then=1000), max_concurrency=1, clock=clock,
         result_store=_RecordingResultStore())
    (exit_rec,) = [r.exited for r in log.records() if r.kind == "exit"]
    assert (exit_rec.exit_code, exit_rec.timed_out, exit_rec.exited_at) == (None, False, _at(1000))
    (jr,) = project_full(meta, log.records(), claimed_at=_claimed(store))
    assert (jr.status, jr.error_type, jr.message) == expected


def test_launch_failure_isolated_other_job_completes(tmp_path, lock_holder):
    """一个 job 起不来，另一个照常运行完成——失败隔离 + 聚合 ERROR。"""

    class HalfBoom:
        def __init__(self) -> None:
            self.launched: list[str] = []

        def launch(self, job: Job, *, cutoff_at: datetime) -> None:
            if job.scope_id == "a":
                raise RuntimeError("boom: a")
            self.launched.append(job.scope_id)

    meta, log, store = _setup(tmp_path, "a", "b", lock_holder=lock_holder)
    hb, rs = HalfBoom(), _RecordingResultStore()
    tick("run-1", meta, log, store, hb, max_concurrency=2, clock=Clock(), result_store=rs)
    assert hb.launched == ["b"]  # b 照常起
    _done_events(log, "b")  # b 运行完成 passed
    assert tick("run-1", meta, log, store, hb, max_concurrency=2, clock=Clock(5),
                result_store=rs).outcome is TickOutcome.COMMITTED
    state = store.load_run_state("run-1")
    assert state.jobs["a"].status == Status.ERROR
    assert state.jobs["b"].status == Status.PASSED
    assert state.status == Status.ERROR  # 任一 error → run error（ADR 0031 决定三）


# ---------- 逐 job 写序：判定明细先存、终态写后写并点名它，推进决策在终态写之后（ADR 0030 决定三「后台推进同守」条与「点名」条，
# ADR 0034 机制三「run 级状态只进不退」条④的步骤）----------

class _OrderRecordingRunStore(LocalRunStore):
    def __init__(self, root, seq: list, **kwargs) -> None:
        super().__init__(root, **kwargs)
        self.seq = seq

    def commit_job_states(self, run_id, job_states, *, ended_at):
        self.seq.append(("commit", tuple((js.scope_id, js.status) for js in job_states),
                         {js.scope_id: js.result_id for js in job_states}))
        return super().commit_job_states(run_id, job_states, ended_at=ended_at)


def test_verdicts_are_saved_before_the_terminal_write(tmp_path, lock_holder):
    """同一轮两个 job 都有结果：ResultStore 各 job 判定明细**先**落，再一次终态写记下这一轮的全部终态（ADR 0030 决定三「后台推进同守」
    条）——看到终态即保证它点名的那一份已存下；反序在 detached 下崩在中间就是永久缺失（无人重试）。每个 job 的明细各用一个标识，终态写
    给出的正是这些标识，运行态随之点名（同决定三「点名」条）。"""
    seq: list = []
    meta, log, store = _setup(tmp_path, "a", "b", store=_OrderRecordingRunStore(tmp_path, seq, lock_holder=lock_holder))
    rs = _RecordingResultStore(seq)
    tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=2, clock=Clock(), result_store=rs)
    _done_events(log, "a"); _done_events(log, "b", base=10)
    assert tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=2, clock=Clock(5),
                result_store=rs).outcome is TickOutcome.COMMITTED
    kinds = [x[0] for x in seq]
    assert kinds == ["verdict", "verdict", "commit"], seq
    assert seq[-1][1] == (("a", Status.PASSED), ("b", Status.PASSED))  # 一次写记下这一轮全部的终态
    assert seq[-1][2] == dict(rs.ids) and rs.id_of("a") != rs.id_of("b")
    state = store.load_run_state("run-1")
    assert {sid: js.result_id for sid, js in state.jobs.items()} == dict(rs.ids)
    assert all(jr.status == Status.PASSED for jr in rs.saved) and state.status == Status.PASSED


def test_a_job_that_ends_first_is_committed_in_its_own_round_and_the_run_stays_open(any_store, tmp_path):
    """两个 job 先后结束：先结束的那一轮由终态写记下它（终态写只收到它一个），run 仍为 running；另一个 job 结束的那一轮使 run 成为
    终态，结束时刻是这一轮的轮首时刻。先写下的 a 点名的标识在 b 的终态写之后原样保留（云端那次写整体替换 jobs，同样带上它）。"""
    meta, log, store = _setup(tmp_path, "a", "b", store=any_store)
    rs = _RecordingResultStore()
    tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=2, clock=Clock(0, 1, 2), result_store=rs)  # 起 a、b
    _done_events(log, "a")
    store.clear()

    first = tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=2, clock=Clock(10), result_store=rs)

    assert first.outcome is TickOutcome.CONTINUE
    assert store.commits == [(("a", Status.PASSED),)]
    state = store.load_run_state("run-1")
    assert (state.status, state.ended_at, state.jobs["a"].status, state.jobs["b"].status) == (
        Status.RUNNING, None, Status.PASSED, Status.RUNNING)
    assert state.jobs["a"].claimed_at == _iso(1)  # 终态写保留认领时刻
    assert (state.jobs["a"].result_id, state.jobs["b"].result_id) == (rs.id_of("a"), None)

    _done_events(log, "b", base=10)
    second = tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=2, clock=Clock(20), result_store=rs)

    assert second.outcome is TickOutcome.COMMITTED
    assert store.commits[-1] == (("b", Status.PASSED),)
    state = store.load_run_state("run-1")
    assert (state.status, state.ended_at) == (Status.PASSED, _iso(20))
    assert (state.jobs["a"].result_id, state.jobs["b"].result_id) == (rs.id_of("a"), rs.id_of("b"))


def test_jobs_already_terminal_in_the_baseline_are_not_handed_to_the_projection(any_store, tmp_path):
    """推进步骤只把这一轮读到的运行态（baseline）里未结束的 job 交给投影写（ADR 0034 机制三「逐 job 写：内容不变不写，注定不成立的
    不发」段）：a 的终态在上一轮已写下，这一轮的事件推演里它仍有结果，但不在交出的投影里；执行中的 b（这一轮得出结果）与 c 照常交出，
    带着这一轮推演出的状态。已是终态的 job 记录不变，b 的终态照常写下。两个 adapter 各来一遍。"""
    meta, log, store = _setup(tmp_path, "a", "b", "c", store=any_store)
    rs = _RecordingResultStore()
    tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=3, clock=Clock(0, 1, 2, 3), result_store=rs)
    _done_events(log, "a")
    assert tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=3, clock=Clock(10),
                result_store=rs).outcome is TickOutcome.CONTINUE  # a 的终态在这一轮写下
    a_before = store.load_run_state("run-1").jobs["a"]
    assert a_before.status == Status.PASSED, "前提：a 已是终态"
    _done_events(log, "b", base=10)
    store.clear()

    assert tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=3, clock=Clock(20),
                result_store=rs).outcome is TickOutcome.CONTINUE

    [projected] = store.projections
    assert set(projected.jobs) == {"b", "c"}
    assert (projected.jobs["b"].status, projected.jobs["c"].status) == (Status.PASSED, Status.RUNNING)
    assert store.commits == [(("b", Status.PASSED),)]
    got = store.load_run_state("run-1")
    assert (got.jobs["a"], got.jobs["b"].status, got.jobs["c"].status) == (a_before, Status.PASSED, Status.RUNNING)


def test_a_freed_slot_is_used_in_the_same_round(any_store, tmp_path):
    """并发上限为 1、a 结束而 b 未启动：同一轮先写下 a 的终态，再在加上这次写的作用的运行态上决策、认领 b，不停住（推进决策若只看这一轮
    读到的运行态，a 仍占着并发位，b 要等下一次触发）。"""
    meta, log, store = _setup(tmp_path, "a", "b", store=any_store)
    rs = _RecordingResultStore()
    tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=1, clock=Clock(0, 1), result_store=rs)  # 起 a
    _done_events(log, "a")
    store.clear()
    launcher = FakeLauncher()

    ticked = tick("run-1", meta, log, store, launcher, max_concurrency=1, clock=Clock(10, 11), result_store=rs)

    assert ticked.outcome is TickOutcome.CONTINUE
    assert store.writes == ["project_state", "commit_job_states", "try_claim_job"]
    assert launcher.launched == ["b"]
    state = store.load_run_state("run-1")
    assert (state.jobs["a"].status, state.jobs["b"].status, state.jobs["b"].claimed_at) == (
        Status.PASSED, Status.RUNNING, _iso(11))


def test_proposed_starts_follow_the_definition_order_not_the_stored_order(any_store, tmp_path):
    """交给推进决策的运行态按运行定义的次序重排：存储读回的 jobs 次序与运行定义相反时（DynamoDB 的 Map 不保证次序），提议启动的仍是
    运行定义里靠前的那个。各推进器按同一次序提议，并发上限才靠认领碰撞守得住。"""

    class _Reversed(_Store):
        def load_run_state_unless_finished(self, run_id):
            read = super().load_run_state_unless_finished(run_id)
            if read is None or read.state is None:
                return read
            return replace(read, state=replace(read.state, jobs=dict(sorted(read.state.jobs.items(), reverse=True))))

    meta, log, store = _setup(tmp_path, "a", "b", "c", store=_Reversed(any_store.inner))
    assert list(store.load_run_state_unless_finished("run-1").state.jobs) == ["c", "b", "a"]
    launcher = FakeLauncher()

    tick("run-1", meta, log, store, launcher, max_concurrency=1, clock=Clock(), result_store=_RecordingResultStore())

    assert launcher.launched == ["a"]


def _entry(scope_id: str, status: Status, *, session_id: str | None = "s", claimed_at: str | None = _iso(0),
           result_id: str | None = None) -> JobState:
    """期望读回的一个 job，每个字段都写出：执行过的 job 带事件里的会话 s，认领时刻缺省是 T0（假墙钟停在 0 时的认领）。"""
    return JobState(scope_id=scope_id, status=status, session_id=session_id, claimed_at=claimed_at, result_id=result_id, message=None)


def _run_1(*jobs: JobState, status: Status = Status.RUNNING, ended_at: str | None = None, high_water_mark: int,
           claim_count: int) -> RunState:
    """期望读回的 run-1 的运行态，每个字段都写出：jobs 按给出的先后；开始时刻是建 run 时的 T0。"""
    return RunState(run_id="run-1", status=status, jobs={js.scope_id: js for js in jobs}, started_at=_iso(0), ended_at=ended_at,
                    high_water_mark=high_water_mark, message=None, claim_count=claim_count)


def test_verdict_write_failure_fails_tick_before_commit_and_retry_heals(tmp_path, lock_holder):
    """判定真值落库失败 → 异常原样抛出、**未**写终态（job 与 run 仍为 running，不点名）；下一轮 tick（触发源重试）成功落完并写下终态，
    点名的是这一轮存下的那一份。若反过来先写终态再落，失败发生在终态写之后就没有下一轮了。"""
    seq: list = []
    meta, log, store = _setup(tmp_path, "a", lock_holder=lock_holder)
    tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=1, clock=Clock(), result_store=_RecordingResultStore())
    _done_events(log, "a")
    assert outcome(tick, "run-1", meta, log, store, FakeLauncher(), max_concurrency=1, clock=Clock(5),
                   result_store=_RecordingResultStore(seq, fail=True)) == Raised(OSError, "S3 不可达")
    assert store.load_run_state("run-1") == _run_1(_entry("a", Status.RUNNING), high_water_mark=3, claim_count=1)
    healthy = _RecordingResultStore(seq)
    assert tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=1, clock=Clock(6),
                result_store=healthy).outcome is TickOutcome.COMMITTED
    assert seq == [("verdict", "a", Status.PASSED)]
    assert store.load_run_state("run-1") == _run_1(
        _entry("a", Status.PASSED, result_id=healthy.id_of("a")), status=Status.PASSED, ended_at=_iso(6), high_water_mark=3,
        claim_count=1)


class _FailsOnSecondSave(_RecordingResultStore):
    """存下第一份之后，此后的每次保存都失败。"""

    def save_job_result(self, run_id, result_id, jr):
        if self.saved:
            raise OSError("S3 不可达")
        super().save_job_result(run_id, result_id, jr)


def test_later_verdict_write_failure_leaves_the_run_uncommitted(tmp_path, lock_holder):
    """前一个 job 的判定已保存、后一个 job 的保存失败：异常原样抛出，这一轮没有发出终态写，两个 job 与 run 都仍为 running，已存下的那一份
    没被点名；重试的一轮另生成标识、保存完全部判定之后才写终态，点名的是重试这一轮的标识（ADR 0034 机制三「run 级状态只进不退」条④
    K3；ADR 0030 决定三「保存明细失败」条与「后台推进同守」条）。"""
    seq: list = []
    meta, log, store = _setup(tmp_path, "a", "b", store=_OrderRecordingRunStore(tmp_path, seq, lock_holder=lock_holder))
    tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=2, clock=Clock(), result_store=_RecordingResultStore())
    _done_events(log, "a"); _done_events(log, "b", base=10)
    failing = _FailsOnSecondSave(seq)
    assert outcome(tick, "run-1", meta, log, store, FakeLauncher(), max_concurrency=2, clock=Clock(5),
                   result_store=failing) == Raised(OSError, "S3 不可达")
    assert seq == [("verdict", "a", Status.PASSED)]  # 前一个保存了，没有终态写
    assert store.load_run_state("run-1") == _run_1(_entry("a", Status.RUNNING), _entry("b", Status.RUNNING), high_water_mark=12,
                                                   claim_count=2)
    retry = _RecordingResultStore(seq)
    assert tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=2, clock=Clock(6),
                result_store=retry).outcome is TickOutcome.COMMITTED
    assert seq == [("verdict", "a", Status.PASSED), ("verdict", "a", Status.PASSED), ("verdict", "b", Status.PASSED),
                   ("commit", (("a", Status.PASSED), ("b", Status.PASSED)), {"a": retry.id_of("a"), "b": retry.id_of("b")})]
    assert store.load_run_state("run-1") == _run_1(
        _entry("a", Status.PASSED, result_id=retry.id_of("a")), _entry("b", Status.PASSED, result_id=retry.id_of("b")),
        status=Status.PASSED, ended_at=_iso(6), high_water_mark=12, claim_count=2)
    assert retry.id_of("a") != failing.id_of("a")


def test_a_round_that_cannot_save_a_verdict_starts_no_job(any_store, tmp_path):
    """保存明细失败的那一轮不认领、不启动：两个执行中的 job 都有结果，第二份存不成时原样抛出，没有终态写、没有认领，仍有的 pending
    不被启动，执行中的 job（含已存下明细的）留在 running。重试的一轮重存全部、一次写下，再用腾出的并发位启动 pending 的 job。"""
    meta, log, store = _setup(tmp_path, "a", "b", "c", store=any_store)
    tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=2, clock=Clock(),
         result_store=_RecordingResultStore())  # 起 a、b
    _done_events(log, "a"); _done_events(log, "b", base=10)
    store.clear()
    launcher = FakeLauncher()

    assert outcome(tick, "run-1", meta, log, store, launcher, max_concurrency=2, clock=Clock(5),
                   result_store=_FailsOnSecondSave()) == Raised(OSError, "S3 不可达")

    assert store.writes == ["project_state"] and launcher.launched == []
    assert store.load_run_state("run-1") == _run_1(
        _entry("a", Status.RUNNING), _entry("b", Status.RUNNING), _entry("c", Status.PENDING, session_id=None, claimed_at=None),
        high_water_mark=12, claim_count=2)

    healthy = _RecordingResultStore()
    store.clear()
    assert tick("run-1", meta, log, store, launcher, max_concurrency=2, clock=Clock(6),
                result_store=healthy).outcome is TickOutcome.CONTINUE
    assert healthy.seq == [("verdict", "a", Status.PASSED), ("verdict", "b", Status.PASSED)]
    assert store.commits == [(("a", Status.PASSED), ("b", Status.PASSED))]
    assert store.writes == ["project_state", "commit_job_states", "try_claim_job"] and launcher.launched == ["c"]
    assert store.load_run_state("run-1") == _run_1(
        _entry("a", Status.PASSED, result_id=healthy.id_of("a")), _entry("b", Status.PASSED, result_id=healthy.id_of("b")),
        _entry("c", Status.RUNNING, session_id=None, claimed_at=_iso(6)), high_water_mark=12, claim_count=3)


# ---------- 按 job 判断快照（ADR 0054 决策二后台推进条「快照」）----------

@pytest.mark.parametrize("deadline_at, at", [(FAR_DEADLINE, 10), (_NEAR, 41)], ids=["未过停止启动", "已过停止启动"])
def test_a_job_claimed_after_the_read_is_not_committed_this_round(ddb_run_store, tmp_path, deadline_at, at):
    """同一轮两个 job 都有结果，一个在这一轮读到的运行态里带认领时刻，另一个是读运行态之后才被另一个推进器认领的（云端多次调用重叠
    推进；读到的运行态里它是 pending、不带认领时刻）：只为前者存明细、写终态，后者这一轮不写明细、不写终态，下一轮读到新的运行态再写。后者在决策用的运行态里
    仍是 pending：未过停止启动的时刻时多一次被认领条件挡下的启动提议；已过而没有别的执行中的 job 时多一次没写成的到期结束写（库中它
    是 running），重读之后继续推进。"""
    meta, log, store = _setup(tmp_path, "a", "b", deadline_at=deadline_at, store=_Store(ddb_run_store))
    tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=1, clock=Clock(0, 1),
         result_store=_RecordingResultStore())  # 起 a
    _done_events(log, "a")

    def _other_advancer_claims_and_b_finishes():
        assert store.inner.try_claim_job("run-1", "b", claimed_at=_iso(5)) is True
        _done_events(log, "b", base=10)

    store.clear()
    store.after["load_run_state_unless_finished"] = _other_advancer_claims_and_b_finishes
    rs, launcher = _RecordingResultStore(), FakeLauncher()

    ticked = tick("run-1", meta, log, store, launcher, max_concurrency=1, clock=Clock(at), result_store=rs)

    assert ticked.outcome is TickOutcome.CONTINUE
    assert [jr.scope_id for jr in rs.saved] == ["a"] and store.commits == [(("a", Status.PASSED),)]
    assert launcher.launched == []
    assert store.writes == ["project_state", "commit_job_states",
                            "try_claim_job" if deadline_at == FAR_DEADLINE else "end_run"]
    state = store.load_run_state("run-1")
    assert (state.status, state.jobs["a"].status, state.jobs["b"].status, state.message) == (
        Status.RUNNING, Status.PASSED, Status.RUNNING, None)

    done = tick("run-1", meta, log, store, launcher, max_concurrency=1, clock=Clock(at + 1), result_store=rs)

    assert done.outcome is TickOutcome.COMMITTED
    assert [jr.scope_id for jr in rs.saved] == ["a", "b"]
    state = store.load_run_state("run-1")
    assert (state.status, state.message, state.jobs["b"].claimed_at) == (Status.PASSED, None, _iso(5))
    assert (state.jobs["a"].result_id, state.jobs["b"].result_id) == (rs.id_of("a"), rs.id_of("b"))


@pytest.mark.parametrize("claimed_at", [None, "t1", "2030-01-01T00:00:00"])
def test_job_without_a_readable_claim_time_is_not_committed_this_round(tmp_path, claimed_at, lock_holder):
    """运行态里的认领时刻缺、读不出或不带时区的 job（ADR 0054 决策二后台推进条「快照」）：投影为终态也不存明细、不写终态，按继续推进
    处理；没有「按预算说明」的回落。对照：同样的事件、运行态里带认领时刻的 run 照常写下终态。"""
    meta, log, store = _setup(tmp_path, "a", store=_SpyRunStore(tmp_path, lock_holder=lock_holder))
    store.update_job_state("run-1", JobState("a", Status.RUNNING, claimed_at=claimed_at))
    _done_events(log, "a")
    rs = _RecordingResultStore()

    assert tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=1, clock=Clock(5),
                result_store=rs).outcome is TickOutcome.CONTINUE
    assert rs.saved == [] and "commit_job_states" not in store.writes
    assert store.load_run_state("run-1").status == Status.RUNNING

    control_dir = tmp_path / "control"
    control_dir.mkdir()
    meta, log, store = _setup(control_dir, "a", store=_SpyRunStore(control_dir, lock_holder=lock_holder))
    store.update_job_state("run-1", JobState("a", Status.RUNNING, claimed_at=_iso(0)))
    _done_events(log, "a")
    assert tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=1, clock=Clock(6),
                result_store=rs).outcome is TickOutcome.COMMITTED
    assert [jr.scope_id for jr in rs.saved] == ["a"]


# ---------- 两个推进器重叠（云端多次调用），各记一部分 job（ADR 0034 机制三「run 级状态只进不退」条④；ADR 0030 决定三「被点名的那一份」
# 条）----------

@pytest.mark.parametrize("first", ["partial", "complete"])
def test_overlapping_advancers_each_commit_a_part_and_exactly_one_commits_the_run(ddb_run_store, tmp_path, first):
    """两个推进器（云端多次调用重叠推进）读到的事件快照不同：P 只看到 a 有结果（passed），Q 看到 a（进程非干净退出，error）与 b 都有结果。固定先后：一方读完
    运行态之后、写下终态之前，另一方走完一整轮。两方的明细存进同一处判定存储、各用自己的标识，互不覆盖。

    先写成的是 P（first=partial）时，P 记下 a、run 仍未结束，返回继续推进；Q 再写时 a 已是终态被跳过、记下 b 之后 run 成为终态，Q 返回
    COMMITTED。先写成的是 Q 时，Q 使 run 成为终态；P 的终态写返回 ALREADY_ENDED，P 返回 ENDED。两种先后下都恰有一方得到 COMMITTED，
    run 的结束时刻是它这一轮的轮首时刻；运行态里 a 点名的是先写成的那一方的标识，报告按点名读回的 a 正是那一份、与 a 的终态一致，后写
    一方为 a 存下的那一份不被读。"""
    meta, log_p, store = _setup(tmp_path, "a", "b", store=_Store(ddb_run_store))
    tick("run-1", meta, log_p, store, FakeLauncher(), max_concurrency=2, clock=Clock(0, 1, 2),
         result_store=_RecordingResultStore())  # 起 a、b
    _done_events(log_p, "a")
    log_q = SqliteEventLog(tmp_path / "q.db")
    _done_events(log_q, "a", exit_code=1); _done_events(log_q, "b", base=10)
    shared = LocalResultStore(tmp_path / "results")
    rs = {"P": _RecordingResultStore(inner=shared), "Q": _RecordingResultStore(inner=shared)}
    results: dict[str, TickOutcome] = {}

    def _run(name, log, at):
        def go():
            results[name] = tick("run-1", meta, log, store.inner, FakeLauncher(), max_concurrency=2, clock=Clock(at),
                                 result_store=rs[name]).outcome
        return go

    if first == "partial":
        store.before["commit_job_states"] = _run("P", log_p, 10)  # Q 读完运行态、写终态之前，P 走完一轮
        results["Q"] = tick("run-1", meta, log_q, store, FakeLauncher(), max_concurrency=2, clock=Clock(20),
                            result_store=rs["Q"]).outcome
        expected, a_by, a_status = {"P": TickOutcome.CONTINUE, "Q": TickOutcome.COMMITTED}, "P", Status.PASSED
    else:
        store.before["commit_job_states"] = _run("Q", log_q, 20)  # P 读完运行态、写终态之前，Q 走完一轮
        results["P"] = tick("run-1", meta, log_p, store, FakeLauncher(), max_concurrency=2, clock=Clock(10),
                            result_store=rs["P"]).outcome
        expected, a_by, a_status = {"P": TickOutcome.ENDED, "Q": TickOutcome.COMMITTED}, "Q", Status.ERROR
    later = "Q" if a_by == "P" else "P"

    assert results == expected
    assert list(results.values()).count(TickOutcome.COMMITTED) == 1
    state = store.load_run_state("run-1")
    assert (state.status, state.ended_at, state.jobs["a"].status, state.jobs["b"].status) == (
        a_status, _iso(20), a_status, Status.PASSED)  # b passed：run 的状态随 a 的终态
    assert (state.jobs["a"].result_id, state.jobs["b"].result_id) == (rs[a_by].id_of("a"), rs["Q"].id_of("b"))
    assert rs[later].id_of("a") != rs[a_by].id_of("a")  # 后写一方也存下了一份
    assert len(list((tmp_path / "results" / "run-1" / "jobs").iterdir())) == 3

    reader, reports = _RecordingResultStore(inner=shared), _Report()
    write_report_from_record(meta, store.inner, reader, reports, created_at="t")
    ((_run_id, result, _created_at),) = reports.written
    assert sorted(reader.loads) == sorted([rs[a_by].id_of("a"), rs["Q"].id_of("b")])
    assert [(o.scope_id, o.status, o.detail.status) for o in result.jobs] == [
        ("a", a_status, a_status), ("b", Status.PASSED, Status.PASSED)]


# ---------- 报告：使 run 成为终态的那一方从记录生成，明细一律按运行态里点名的标识读回
# （ADR 0027「ReportStore 接口：整 run 一次写」节；ADR 0034 机制三「run 级状态只进不退」条④ K2）----------

class _Report:
    def __init__(self) -> None:
        self.written: list = []

    def write(self, run_id, result, *, created_at):
        self.written.append((run_id, result, created_at))


def test_report_comes_from_the_record_and_the_named_details_not_from_a_second_read_of_the_events(tmp_path, lock_holder):
    """报告从记录组装：状态取运行态，判定明细取运行态点名的那一份；之后事件再变（云端补写的未知退出被真实退出码覆盖之类），报告里的
    判定仍是记下终态时存下的那一份。run 级墙钟由运行态的起止算出。"""
    meta, log, store = _setup(tmp_path, "a", lock_holder=lock_holder)
    rs = _RecordingResultStore()
    tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=1, clock=Clock(), result_store=rs)
    _done_events(log, "a")
    assert tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=1, clock=Clock(5),
                result_store=rs).outcome is TickOutcome.COMMITTED
    log.record_exit("a", 1)  # 提交之后退出记录被改写：再读一次事件重算会得出 error
    reports = _Report()
    write_report_from_record(meta, store, rs, reports, created_at="2030-01-01T00:00:06+00:00")
    ((run_id, result, created_at),) = reports.written
    assert (run_id, result.status, result.jobs[0].status, result.details[0].status) == (
        "run-1", Status.PASSED, Status.PASSED, Status.PASSED)
    assert rs.loads == [rs.id_of("a")]
    assert result.duration_ms == 5000.0  # 运行态的 started_at（T0）到 ended_at（T0+5）
    assert created_at == "2030-01-01T00:00:06+00:00"


def test_report_follows_the_committing_round_when_two_advancers_read_different_snapshots(tmp_path, ddb_run_store):
    """两个推进器（云端多次调用重叠推进）读到不同的快照、竞争使 run 成为终态（ADR 0034 机制三「run 级状态只进不退」条④ K1、K2）。固定先后：B 读完运行态、读
    事件之前，A 走完一轮并写成终态；B 随后按自己的快照（只有补写的未知退出，判超时）存下明细、发出终态写，终态写报告 run 已结束。A 写成、
    返回 COMMITTED；B 返回 ENDED；run 级的状态、说明与结束时刻是 A 写下的。两方的明细存进同一处、各用自己的标识，B 存下的那一份与 A 的
    互不覆盖（ADR 0034 机制三「判定明细」条），运行态点名 A 的那一份，从记录生成的报告只读它，是 A 的判定（ADR 0030 决定三「点名」条）。"""
    meta, log_a, store = _setup(tmp_path, "a", store=ddb_run_store)
    tick("run-1", meta, log_a, store, FakeLauncher(), max_concurrency=1, clock=Clock(),
         result_store=_RecordingResultStore())  # 认领并启动 a
    _done_events(log_a, "a")  # A 读到的快照：完整的结果，判 passed
    shared = LocalResultStore(tmp_path)
    rs_a, rs_b = _RecordingResultStore(inner=shared), _RecordingResultStore(inner=shared)

    class _OtherAdvancerCommitsFirst(SqliteEventLog):
        """B 的事件日志：B 第一次读事件时，先让 A 走完一轮。"""

        committed = None

        def records(self):
            if self.committed is None:
                self.committed = tick("run-1", meta, log_a, store, FakeLauncher(), max_concurrency=1, clock=Clock(20),
                                      result_store=rs_a)
            return super().records()

    log_b = _OtherAdvancerCommitsFirst(tmp_path / "b.db")
    log_b.record_exit("a", None, timed_out=True)  # B 读到的快照：只有补写的未知退出（云端超时处置找不到 task 时），判超时

    outcome_b = tick("run-1", meta, log_b, store, FakeLauncher(), max_concurrency=1, clock=Clock(30), result_store=rs_b)

    assert log_b.committed.outcome is TickOutcome.COMMITTED
    assert outcome_b.outcome is TickOutcome.ENDED  # B 读运行态时 run 未结束：发出了终态写、终态写报告 run 已结束
    assert [jr.status for jr in rs_a.saved] == [Status.PASSED] and [jr.status for jr in rs_b.saved] == [Status.ERROR]
    state = store.load_run_state("run-1")
    assert (state.status, state.ended_at, state.message) == (Status.PASSED, _iso(20), None)
    assert state.jobs["a"].result_id == rs_a.id_of("a") != rs_b.id_of("a")
    assert _job_files(tmp_path) == sorted([f"{rs_a.id_of('a')}.json", f"{rs_b.id_of('a')}.json"])

    reader, reports = _RecordingResultStore(inner=shared), _Report()
    write_report_from_record(meta, store, reader, reports, created_at="2030-01-01T00:00:21+00:00")
    ((_run_id, result, _created_at),) = reports.written
    assert reader.loads == [rs_a.id_of("a")]
    assert (result.status, [o.status for o in result.jobs], [jr.status for jr in result.details]) == (
        Status.PASSED, [Status.PASSED], [Status.PASSED])


def test_report_reads_only_the_details_named_in_the_run_state(tmp_path, lock_holder):
    """报告的明细按运行态里点名的标识读回，较早轮次与最后一轮写下终态的 job 读法相同；由到期的结束写记 skipped 的 job 没有标识，一次都
    不读、报告里不带明细。"""
    meta, log, store = _setup(tmp_path, "a", "b", "c", deadline_at=_NEAR, lock_holder=lock_holder)
    rs = _RecordingResultStore(inner=LocalResultStore(tmp_path))
    tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=2, clock=Clock(0, 1, 2), result_store=rs)  # 起 a、b
    _done_events(log, "a")
    assert tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=2, clock=Clock(41),
                result_store=rs).outcome is TickOutcome.CONTINUE  # 记下 a；b 仍在执行，不做结束写
    _done_events(log, "b", base=10)
    assert tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=2, clock=Clock(42),
                result_store=rs).outcome is TickOutcome.COMMITTED
    state = store.load_run_state("run-1")
    assert [state.jobs[s].status for s in ("a", "b", "c")] == [Status.PASSED, Status.PASSED, Status.SKIPPED]
    assert state.jobs["c"].result_id is None

    reports = _Report()
    write_report_from_record(meta, store, rs, reports, created_at="t")
    ((_run_id, result, _created_at),) = reports.written
    assert sorted(rs.loads) == sorted([rs.id_of("a"), rs.id_of("b")])
    assert [(o.scope_id, o.status, o.detail is not None) for o in result.jobs] == [
        ("a", Status.PASSED, True), ("b", Status.PASSED, True), ("c", Status.SKIPPED, False)]


def test_report_generation_failures_are_isolated(tmp_path, caplog, lock_holder):
    """生成报告的各步都在失败隔离之内（ADR 0030 决定三「ReportStore.write 失败隔离」注）：写报告失败、为组装而读运行态失败、运行态不存在、
    从判定存储读回明细失败、被点名的那一份读不到，都不击穿已到终态的 run，也不抛出，各留一条警告；没有报告落点时什么都不做、不读运行态，
    也不读回明细。"""

    class _Boom:
        def write(self, run_id, result, *, created_at):
            raise OSError("S3 不可达")

    class _ReadFails(LocalRunStore):
        def load_run_state(self, run_id):
            raise OSError("读不回运行态")

    class _Counting(LocalRunStore):
        reads = 0

        def load_run_state(self, run_id):
            self.reads += 1
            return super().load_run_state(run_id)

    class _LoadFails:
        loads = 0

        def load_job_result(self, run_id, result_id):
            self.loads += 1
            raise OSError("S3 不可达")

    meta, log, store = _setup(tmp_path, "a", "b", lock_holder=lock_holder)
    rs = LocalResultStore(tmp_path)
    tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=2, clock=Clock(), result_store=rs)
    _done_events(log, "a")
    tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=2, clock=Clock(4), result_store=rs)  # 较早一轮记下 a
    _done_events(log, "b", base=10)
    assert tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=2, clock=Clock(5),
                result_store=rs).outcome is TickOutcome.COMMITTED

    reports = _Report()
    with caplog.at_level(logging.WARNING, logger="gherkai_core.reconcile"):
        write_report_from_record(meta, store, rs, _Boom(), created_at="t")
        write_report_from_record(meta, _ReadFails(tmp_path), rs, reports, created_at="t")
        write_report_from_record(meta, LocalRunStore(tmp_path / "elsewhere"), rs, reports, created_at="t")
        failing = _LoadFails()
        write_report_from_record(meta, store, failing, reports, created_at="t")
        assert failing.loads == 1
        (tmp_path / "run-1" / "jobs" / f"{store.load_run_state('run-1').jobs['b'].result_id}.json").unlink()
        write_report_from_record(meta, store, rs, reports, created_at="t")
    assert reports.written == []
    warnings = [r for r in caplog.records if r.getMessage() == "这个 run 的报告没有生成：run=run-1"]
    assert len(warnings) == 5
    assert isinstance(warnings[-1].exc_info[1], NamedDetailMissing)

    counting, untouched = _Counting(tmp_path), _LoadFails()
    write_report_from_record(meta, counting, untouched, None, created_at="t")
    assert counting.reads == 0 and untouched.loads == 0


# ---------- 处置方生成报告：不记日志、失败原样交给调用方，按传入的 run 标识读写（ADR 0054 决策七「报告」）----------

def _committed_two_job_run(tmp_path, lock_holder):
    """一个两 job 都已由推进步骤记下终态、使 run 成为终态的本机 run（a 在较早一轮、b 在最后一轮）。"""
    meta, log, store = _setup(tmp_path, "a", "b", lock_holder=lock_holder)
    rs = LocalResultStore(tmp_path)
    tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=2, clock=Clock(), result_store=rs)
    _done_events(log, "a")
    tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=2, clock=Clock(4), result_store=rs)
    _done_events(log, "b", base=10)
    assert tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=2, clock=Clock(5),
                result_store=rs).outcome is TickOutcome.COMMITTED
    return meta, store, rs


def _committed_two_job_result(run_meta: RunMeta, ids: dict[str, str]) -> RunResult:
    """`_committed_two_job_run` 的 run 从记录组装出的结果，每个字段都写出：运行态是 run-1 的（记录里的标识），两个 job 都在 T0 认领、
    由事件得出 passed、带会话 s，job 的墙钟是 scope_started 到 scope_done 的 2 秒，run 的墙钟是运行态的起止之差 5 秒。run_meta 是交给
    组装的运行定义，ids 是运行态点名的各 job 的标识。"""
    state = _run_1(_entry("a", Status.PASSED, result_id=ids["a"]), _entry("b", Status.PASSED, result_id=ids["b"]),
                   status=Status.PASSED, ended_at=_iso(5), high_water_mark=12, claim_count=2)

    def outcome_of(job: Job) -> JobOutcome:
        detail = JobResult(
            job=job, status=Status.PASSED,
            scenarios=[ScenarioResult(scenario_id=f"{job.scope_id}:1", status=Status.PASSED, steps=[], duration_ms=None, report_refs=())],
            session_id="s", total_tokens=None, total_time_worked_s=None, duration_ms=2000.0, report_refs=(), error_type=None,
            message=None, sessions=[], device_observed_s=None, device_observed_missing=None)
        return JobOutcome(job=job, state=state.jobs[job.scope_id], detail=detail)

    return RunResult(run_meta=run_meta, state=state, jobs=[outcome_of(job) for job in run_meta.jobs], duration_ms=5000.0,
                     total_tokens=None, total_time_worked_s=None, device_observed_s=None, device_observed_missing=None)


def _logging_everything(fn: Callable[..., object]) -> Callable[..., object]:
    """在真实进程的缺省之上把根 logger 的级别降到 DEBUG 再调用 fn：任何一条日志都按 `logging.basicConfig` 的格式写进标准错误。"""

    def call(*args, **kwargs):
        logging.basicConfig(level=logging.DEBUG)
        return fn(*args, **kwargs)

    return call


def test_generating_the_report_raises_each_failure_as_it_is_and_logs_nothing(tmp_path, lock_holder):
    """`generate_report_from_record` 不做失败隔离、不记日志：写报告失败、读运行态失败、运行态不存在、被点名的那一份读不到，各以原来的
    异常抛出，什么报告都没写，两条流上什么都没有（任何级别的日志都会写到标准错误上）；都能读到时写出的报告与推进器那一路
    （`write_report_from_record`）的相同。"""

    class _Boom:
        def write(self, run_id, result, *, created_at):
            raise OSError(errno.ENOSPC, "No space left on device")

    class _ReadFails(LocalRunStore):
        def load_run_state(self, run_id):
            raise PermissionError(errno.EACCES, "Permission denied")

    meta, store, rs = _committed_two_job_run(tmp_path, lock_holder)
    ids = {sid: js.result_id for sid, js in store.load_run_state("run-1").jobs.items()}
    reports = _Report()
    generate = _logging_everything(generate_report_from_record)
    got = call_exit(generate, "run-1", meta, store, rs, _Boom(), created_at="t")
    assert (got, got.value.error.errno) == (CallExit(Raised(OSError, f"[Errno {errno.ENOSPC}] No space left on device"), "", ""),
                                            errno.ENOSPC)
    assert call_exit(generate, "run-1", meta, _ReadFails(tmp_path), rs, reports, created_at="t") == CallExit(
        Raised(PermissionError, f"[Errno {errno.EACCES}] Permission denied"), "", "")
    assert call_exit(generate, "run-1", meta, LocalRunStore(tmp_path / "elsewhere"), rs, reports, created_at="t") == CallExit(
        Raised(FileNotFoundError, "run run-1 的运行状态不存在，无法生成报告"), "", "")
    named = tmp_path / "run-1" / "jobs" / f"{ids['b']}.json"
    saved = named.read_bytes()
    named.unlink()
    assert call_exit(generate, "run-1", meta, store, rs, reports, created_at="t") == CallExit(Raised(
        NamedDetailMissing, f"run run-1 中 job b 的判定明细读不到（标识 {ids['b']}）：运行记录指向的那一份不在判定明细的存放处，可能已被删除"),
        "", "")
    named.write_bytes(saved)
    assert reports.written == []

    via_advancer = _Report()
    assert call_exit(generate, "run-1", meta, store, rs, reports, created_at="t") == CallExit(None, "", "")
    write_report_from_record(meta, store, rs, via_advancer, created_at="t")
    expected = [("run-1", _committed_two_job_result(meta, ids), "t")]
    assert (typed(reports.written), typed(via_advancer.written)) == (expected, expected)


def _copied_run_page() -> str:
    """`_committed_two_job_run` 的 run 复制成 copy 之后按 copy 生成的入口页：标识处处是 copy，两个 job 各一棵判定明细树，没有报告产物。"""
    dot = '<span class="dot" style="background:#1a7f37"></span>'
    job = ('<div class="job" id="node-j{i}"><div class="jobhd">' + dot + '<code>{sid}</code> <b>passed</b><div class="jobmeta">novaact'
           ' · 墙钟 2.0s · 会话 <code>s</code></div></div><ul class="scns"><li id="node-j{i}-s0">' + dot + '<span class="scn">{sid}:1</span>'
           ' passed <span class="t">?</span></li></ul></div>\n')
    return (
        "<!doctype html>\n"
        '<html lang="zh"><head><meta charset="utf-8">\n'
        "<title>运行报告 copy</title>\n"
        "<style>\n"
        "  body { font: 14px/1.5 -apple-system, system-ui, sans-serif; margin: 2rem; color: #1f2328; }\n"
        "  h1 { font-size: 1.2rem; }\n"
        "  h2 { font-size: 1rem; margin: 1.4rem 0 .5rem; }\n"
        "  .summary { padding: .6rem .9rem; border-left: 4px solid #1a7f37; background: #f6f8fa; margin: 1rem 0; }\n"
        "  .status { font-weight: 700; color: #1a7f37; text-transform: uppercase; }\n"
        "  .job { margin: .8rem 0; padding: .5rem .8rem; border: 1px solid #e1e4e8; border-radius: 6px; }\n"
        "  .jobhd b { text-transform: uppercase; font-size: .85em; }\n"
        "  .jobmeta { color: #57606a; font-size: .85em; margin: .2rem 0 .3rem 1.1rem; }\n"
        "  ul.scns, ul.steps { list-style: none; padding-left: 1.1rem; margin: .2rem 0; }\n"
        "  ul.steps { padding-left: 1.6rem; }\n"
        "  ul.scns li, ul.steps li { padding: .15rem 0; }\n"
        "  .scn { color: #1f2328; }\n"
        "  .stp { color: #57606a; }\n"
        "  .t { color: #8c959f; font-size: .85em; }\n"
        "  .votes { color: #0969da; font-size: .85em; }\n"
        "  .err { color: #cf222e; font-size: .85em; }\n"
        "  .note { color: #57606a; font-size: .85em; }\n"
        "  .taint { color: #9a6700; font-size: .85em; }\n"
        "  ul.refs { list-style: none; padding: 0; }\n"
        "  ul.refs li { padding: .35rem 0; border-bottom: 1px solid #eee; }\n"
        "  .dot { display: inline-block; width: .6rem; height: .6rem; border-radius: 50%; margin-right: .5rem; vertical-align: middle; }\n"
        "  .eng { color: #57606a; }\n"
        "  .kind { color: #8250df; font-size: .85em; }\n"
        "  code { background: #eff1f3; padding: .1rem .3rem; border-radius: 4px; }\n"
        "  .empty { color: #57606a; }\n"
        "  /* 判定明细树 ↔ 产物列表的双向关联：📎（树→产物）、↑（产物→树），点击平滑滚动 + 高亮落点 */\n"
        "  .clip, .uplink { text-decoration: none; font-size: .85em; }\n"
        "  .clip { color: #8250df; }\n"
        "  .uplink { color: #57606a; }\n"
        "  html { scroll-behavior: smooth; }\n"
        "  :target { background: #fff8c5; border-radius: 4px; box-shadow: 0 0 0 4px #fff8c5; }\n"
        "</style></head>\n"
        "<body>\n"
        "<h1>运行报告</h1>\n"
        '<div class="summary">\n'
        "  <div>run_id: <code>copy</code></div>\n"
        '  <div>总状态: <span class="status">passed</span> · 墙钟 5.0s · 成本 —</div>\n'
        "</div>\n"
        "<h2>判定明细（2 job）</h2>\n"
        + job.format(i=0, sid="a") + job.format(i=1, sid="b")
        + "<h2>报告产物（0）——引擎原生产物 + 每个 AI 步骤的证据</h2>\n"
        '<p class="empty">本次 run 无报告产物（纯确定性步骤既不产引擎报告、也不产 AI 步骤证据；判定明细见上）。</p>\n'
        "</body></html>\n"
    )


def test_the_report_follows_the_given_run_identifier_not_the_one_in_the_definition(tmp_path, lock_holder):
    """复制出来的 run 目录里，提交记录的标识（原来那个 run 的）与目录名不同：按传入的标识读运行态与判定明细、写报告，报告里写的标识也是
    它；原来那个标识的位置什么都不读、什么都不写。"""
    import shutil

    from gherkai_core.adapters.report_store.local import LocalReportStore

    class _Recording(LocalReportStore):
        """照常写报告，另记下每次 write 收到的 (run_id, result, created_at)。"""

        def __init__(self, root) -> None:
            super().__init__(root)
            self.written: list = []

        def write(self, run_id, result, *, created_at=""):
            self.written.append((run_id, result, created_at))
            return super().write(run_id, result, created_at=created_at)

    meta, store, rs = _committed_two_job_run(tmp_path, lock_holder)
    shutil.copytree(tmp_path / "run-1", tmp_path / "copy")
    shutil.rmtree(tmp_path / "run-1")
    copied = store.load_run_meta("copy")
    assert copied.run_id == "run-1"  # 前提：提交记录里是原来那个 run 的标识
    ids = {sid: js.result_id for sid, js in store.load_run_state("copy").jobs.items()}
    before = tree(tmp_path)
    reports = _Recording(tmp_path)

    generate_report_from_record("copy", copied, store, rs, reports, created_at="2030-01-01T00:00:09+00:00")

    assert typed(reports.written) == [
        ("copy", _committed_two_job_result(replace(copied, run_id="copy"), ids), "2030-01-01T00:00:09+00:00")]
    manifest = {"schema_version": 1, "run_id": "copy", "created_at": "2030-01-01T00:00:09+00:00", "report_index": []}
    assert typed(tree(tmp_path)) == {
        **before,
        "copy/manifest.json": matching("<manifest>", lambda f: json_doc(f.data.decode("utf-8"), end="") == manifest),
        "copy/index.html": File(data=_copied_run_page().encode("utf-8"), mode=None, mtime_ns=None),
    }


# ---------- 补写的超时退出（云端超时处置找不到 task 时；ADR 0034「job timeout」节「`timed_out` 归因链」）----------

def test_a_supplemented_timeout_is_committed_and_a_later_real_exit_changes_nothing(tmp_path, ddb_run_store):
    """云端超时处置补写一条带超时标志、退出码未知的退出记录之后，下一轮由这一轮的快照存下明细（预算到点：error 加 timeout）再以终态写
    记下、点名它；之后才到的真实退出覆盖了退出记录，但运行态里这个 job 已是终态、不再被选中：记录、点名与存下的明细都不变，也不再
    另存一份。"""
    meta, log, store = _setup(tmp_path, "a", "b", store=_Store(ddb_run_store))
    rs = LocalResultStore(tmp_path)
    tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=2, clock=Clock(), result_store=rs)  # 起 a、b
    log.record_exit("a", None, timed_out=True)

    assert tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=2, clock=Clock(400),
                result_store=rs).outcome is TickOutcome.CONTINUE
    named = store.load_run_state("run-1").jobs["a"]
    saved = rs.load_job_result("run-1", named.result_id)
    assert (saved.status, saved.error_type) == (Status.ERROR, "timeout")
    assert named.status == Status.ERROR

    _done_events(log, "a")  # 真实的退出（干净退出、内容完整）在补写之后到达，覆盖了退出记录
    store.clear()
    assert tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=2, clock=Clock(401),
                result_store=rs).outcome is TickOutcome.CONTINUE
    assert store.writes == ["project_state"]  # 没有终态写
    assert store.load_run_state("run-1").jobs["a"] == named
    assert rs.load_job_result("run-1", named.result_id) == saved
    assert _job_files(tmp_path) == [f"{named.result_id}.json"]


# ---------- 到期处理：到期的结束写把未启动的 job 记 skipped 并带到期的说明，run 随之成为终态
# （ADR 0054 决策二第 3 条与后台推进条）----------

def test_past_stop_start_claims_nothing_and_expires_the_run(tmp_path, lock_holder):
    """已过停止启动的时刻，最后一个执行中的 job 在这一轮得出结果，仍有未启动的 job：不认领、不启动；同一轮先写下这个 job 的终态，
    再在加上这次写的作用的运行态上判出「没有执行中的 job」、做到期的结束写——写的次序是投影、终态写、结束写。结束写把未启动的 job
    记 skipped 并带到期的说明、不点名，run 按取法记 aborted、带「已超过允许运行的时间」；返回 COMMITTED，已记下的 job 点名的标识
    原样保留。"""
    meta, log, store = _setup(tmp_path, "a", "b", deadline_at=_NEAR, store=_SpyRunStore(tmp_path, lock_holder=lock_holder))
    launcher, rs = FakeLauncher(), _RecordingResultStore()
    tick("run-1", meta, log, store, launcher, max_concurrency=1, clock=Clock(0, 1), result_store=_RecordingResultStore())  # 起 a
    _done_events(log, "a")
    store.writes.clear()

    done = tick("run-1", meta, log, store, launcher, max_concurrency=1, clock=Clock(41), result_store=rs)

    assert launcher.launched == ["a"]  # b 没有被认领、没有启动
    assert done.outcome is TickOutcome.COMMITTED
    assert [jr.scope_id for jr in rs.saved] == ["a"]
    assert store.writes == ["project_state", "commit_job_states", "end_run"]
    state = store.load_run_state("run-1")
    assert (state.status, state.message, state.ended_at) == (Status.ABORTED, _DEADLINE_ENDING.run_message, _iso(41))
    assert (state.jobs["a"].status, state.jobs["b"].status, state.jobs["b"].message) == (
        Status.PASSED, Status.SKIPPED, _DEADLINE_ENDING.skipped_message)
    assert (state.jobs["a"].result_id, state.jobs["b"].result_id) == (rs.id_of("a"), None)


def test_all_done_after_the_deadline_ends_by_the_terminal_write(tmp_path, lock_holder):
    """没有执行中的、也没有未启动的 job：run 在记下各 job 终态的那次写里随之成为终态，不论是否已过期限，不做结束写、不带到期的说明
    （ADR 0054 决策二第 4 条）。"""
    meta, log, store = _setup(tmp_path, "a", deadline_at=_NEAR, store=_SpyRunStore(tmp_path, lock_holder=lock_holder))
    rs = _RecordingResultStore()
    tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=1, clock=Clock(0, 1), result_store=rs)
    _done_events(log, "a")
    done = tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=1, clock=Clock(500), result_store=rs)
    assert done.outcome is TickOutcome.COMMITTED
    assert "commit_job_states" in store.writes and "end_run" not in store.writes
    state = store.load_run_state("run-1")
    assert (state.status, state.message) == (Status.PASSED, None)


def test_past_stop_start_with_a_running_job_continues(tmp_path, lock_holder):
    """已过停止启动的时刻而还有执行中的 job：不认领、不做结束写，继续推进，这一轮只有投影写；执行中的 job 由它的截止时刻停下。"""
    meta, log, store = _setup(tmp_path, "a", "b", deadline_at=_NEAR, store=_SpyRunStore(tmp_path, lock_holder=lock_holder))
    launcher, rs = FakeLauncher(), _RecordingResultStore()
    tick("run-1", meta, log, store, launcher, max_concurrency=1, clock=Clock(0, 1), result_store=rs)  # 起 a，a 仍在执行
    store.writes.clear()
    assert tick("run-1", meta, log, store, launcher, max_concurrency=1, clock=Clock(41),
                result_store=rs).outcome is TickOutcome.CONTINUE
    assert launcher.launched == ["a"] and store.writes == ["project_state"]


def test_claim_refused_by_the_deadline_triggers_one_replan_in_the_same_round(tmp_path, lock_holder):
    """这一轮里有认领因已过停止启动的时刻而没有做（每次认领前重做检查）：同一轮里重新取时刻、重新读取运行态与事件、按已过停止启动再
    决策一次（ADR 0054 决策二后台推进条「时刻」），满足到期的结束写就当场做，不留给不会再来的下一轮。结束时刻取重新读取之前的
    那一次。"""
    meta, log, store = _setup(tmp_path, "a", deadline_at=_NEAR, lock_holder=lock_holder)
    clock = Clock(0, 50, 51)  # 轮首未过停止启动的时刻（T0+40）；认领前已过；重新读取之前再取一次
    rs = _RecordingResultStore()

    done = tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=1, clock=clock, result_store=rs)

    assert done.outcome is TickOutcome.COMMITTED and rs.saved == []  # 一个 job 都没有启动，也没有存明细
    state = store.load_run_state("run-1")
    assert (state.status, state.message, state.ended_at, state.jobs["a"].status, state.jobs["a"].result_id) == (
        Status.ABORTED, _DEADLINE_ENDING.run_message, _iso(51), Status.SKIPPED, None)
    assert clock.reads == 3


@pytest.mark.parametrize("launch_fails, outcome", [(False, TickOutcome.CONTINUE), (True, TickOutcome.COMMITTED)])
def test_replan_counts_the_jobs_claimed_earlier_in_the_round(tmp_path, launch_fails, outcome, lock_holder):
    """重新决策时这一轮里先前认领成功的 job 计入：它在执行中就不做到期的结束写、继续推进；它的启动已失败（补写了退出记录）就在重做的
    那一遍存下它的明细、写下它的终态并点名，随后做到期的结束写，run 有 error 即记 error。重新决策只做一次：只多读一次时钟。"""

    class _Launcher(FakeLauncher):
        def launch(self, job, *, cutoff_at):
            super().launch(job, cutoff_at=cutoff_at)
            if launch_fails:
                raise RuntimeError("boom")

    meta, log, store = _setup(tmp_path, "a", "b", deadline_at=_NEAR, store=_SpyRunStore(tmp_path, lock_holder=lock_holder))
    clock = Clock(0, 1, 50, 51)
    launcher, rs = _Launcher(), _RecordingResultStore()
    done = tick("run-1", meta, log, store, launcher, max_concurrency=2, clock=clock, result_store=rs)
    assert done.outcome is outcome and launcher.launched == ["a"]
    assert clock.reads == 4 + (1 if launch_fails else 0)  # 轮首、两次认领前、重新读取前；启动失败时另取一次
    state = store.load_run_state("run-1")
    assert state.jobs["a"].claimed_at == _iso(1)
    if launch_fails:
        assert [jr.scope_id for jr in rs.saved] == ["a"] and state.jobs["a"].result_id == rs.id_of("a")
        assert store.writes == ["project_state", "try_claim_job", "project_state", "commit_job_states", "end_run"]
        assert (state.status, state.message, state.jobs["b"].status) == (Status.ERROR, _DEADLINE_ENDING.run_message, Status.SKIPPED)
    else:
        assert rs.saved == []
        assert store.writes == ["project_state", "try_claim_job", "project_state"]
        assert (state.status, state.jobs["b"].status) == (Status.RUNNING, Status.PENDING)


def test_replan_keeps_what_the_first_pass_committed(any_store, tmp_path):
    """重做的那一遍读到第一遍已记下的终态：不再为它存明细、不再写它的终态，只为这之后才有结果的 job 存、写；重做那一遍做结束写使 run
    成为终态时，两遍各自点名的标识都在运行态里。固定先后：第一遍记下 a，认领 b 而 b 启动失败（补写了退出记录），认领 c 之前已过
    停止启动的时刻；重做的那一遍记下 b，再以到期的结束写结束 c。"""

    class _BFails(FakeLauncher):
        def launch(self, job, *, cutoff_at):
            super().launch(job, cutoff_at=cutoff_at)
            if job.scope_id == "b":
                raise RuntimeError("boom: b")

    meta, log, store = _setup(tmp_path, "a", "b", "c", deadline_at=_NEAR, store=any_store)
    tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=1, clock=Clock(0, 1),
         result_store=_RecordingResultStore())  # 起 a
    _done_events(log, "a")
    store.clear()
    rs = _RecordingResultStore()
    clock = Clock(30, 31, 32, 50, 51)  # 轮首、认领 b、b 启动失败的退出时刻、认领 c 之前（已过 T0+40）、重新读取之前

    done = tick("run-1", meta, log, store, _BFails(), max_concurrency=2, clock=clock, result_store=rs)

    assert done.outcome is TickOutcome.COMMITTED
    assert [jr.scope_id for jr in rs.saved] == ["a", "b"]
    assert store.writes == ["project_state", "commit_job_states", "try_claim_job",
                            "project_state", "commit_job_states", "end_run"]
    assert store.commits == [(("a", Status.PASSED),), (("b", Status.ERROR),)]
    state = store.load_run_state("run-1")
    assert (state.status, state.ended_at, state.message) == (Status.ERROR, _iso(51), _DEADLINE_ENDING.run_message)
    assert [state.jobs[s].status for s in ("a", "b", "c")] == [Status.PASSED, Status.ERROR, Status.SKIPPED]
    assert [state.jobs[s].result_id for s in ("a", "b", "c")] == [rs.id_of("a"), rs.id_of("b"), None]


def test_a_save_failure_in_the_redo_pass_keeps_what_the_first_pass_wrote(any_store, tmp_path):
    """保存失败的保护按「遍」算（从读运行态起算，同一轮的重做是另一遍）：重做那一遍有明细存不成时原样抛出，这一遍不写终态、不认领、
    不做结束写；第一遍已写下的终态、点名与已做的认领不收回（终态只写一次）。固定先后同上一条：第一遍记下 a、认领 b 而 b 启动失败，认领 c
    之前已过停止启动的时刻；重做的那一遍为 b 存明细时失败。"""

    class _BFails(FakeLauncher):
        def launch(self, job, *, cutoff_at):
            super().launch(job, cutoff_at=cutoff_at)
            if job.scope_id == "b":
                raise RuntimeError("boom: b")

    class _CannotSaveB(_RecordingResultStore):
        def save_job_result(self, run_id, result_id, jr):
            if jr.scope_id == "b":
                raise OSError("判定存储写不进")
            super().save_job_result(run_id, result_id, jr)

    meta, log, store = _setup(tmp_path, "a", "b", "c", deadline_at=_NEAR, store=any_store)
    tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=1, clock=Clock(0, 1),
         result_store=_RecordingResultStore())  # 起 a
    _done_events(log, "a")
    store.clear()
    rs = _CannotSaveB()
    assert outcome(tick, "run-1", meta, log, store, _BFails(), max_concurrency=2, clock=Clock(30, 31, 32, 50, 51),
                   result_store=rs) == Raised(OSError, "判定存储写不进")

    assert rs.seq == [("verdict", "a", Status.PASSED)]
    assert store.writes == ["project_state", "commit_job_states", "try_claim_job", "project_state"]  # 重做那一遍只有投影写
    assert store.commits == [(("a", Status.PASSED),)]
    assert store.load_run_state("run-1") == _run_1(
        _entry("a", Status.PASSED, claimed_at=_iso(1), result_id=rs.id_of("a")),
        _entry("b", Status.RUNNING, session_id=None, claimed_at=_iso(31)), _entry("c", Status.PENDING, session_id=None, claimed_at=None),
        high_water_mark=3, claim_count=2)


def test_no_writes_and_no_event_reads_in_a_round_that_cannot_read_the_run_state(tmp_path, lock_holder):
    """读不到运行态的那一轮返回继续推进，不读事件、不写任何东西：认领、投影与结束写都写不成，终态写会抛错（ADR 0054 决策二后台推进条
    「收尾与报告」）。已过停止启动的时刻也不做到期的结束写，也不存明细。"""
    meta = _meta("a", deadline_at=_NEAR)
    store = _SpyRunStore(tmp_path, lock_holder=lock_holder)  # 没有建 run：运行态读不到
    log, launcher, rs = _CountingEventLog(tmp_path / "e.db"), FakeLauncher(), _RecordingResultStore()
    ticked = tick("run-1", meta, log, store, launcher, max_concurrency=1, clock=Clock(50), result_store=rs)
    assert ticked == (TickOutcome.CONTINUE, ())  # 没有读事件，也就不交回事件流截断的 job
    assert store.writes == [] and log.record_reads == 0 and launcher.launched == [] and rs.saved == []



# ---------- 结果里事件流截断、仍在执行的 job（ADR 0034 机制三「run 级状态只进不退」条④；机制二「事件流截断」小节）----------
# 本机的启动器不把出异常的那一行写进事件库，读端要交出截断记录，只能是事件库被改动过：下面几条直接往库里写一行解不出的文本（`_BAD_LINE`），
# 照出推进步骤怎样从读到的截断记录算出这个集合。本机的启动器在现场记下截断的情形见最后一条。

_BAD_LINE = "not json"


def _truncated_events(log, sid: str) -> None:
    """给某 scope 落一条正常的开始事件，再落一行解不出的文本：读端在 seq 2 交出截断记录。"""
    log.append_event(sid, 1, f'{{"type":"scope_started","scopeId":"{sid}","sessionId":"s"}}', 1.0)
    log.append_event(sid, 2, _BAD_LINE, 2.0)


def _named(result) -> list[tuple[str, Status, str | None]]:
    return [(js.scope_id, js.status, js.claimed_at) for js in result.truncated_running]


def test_the_result_names_a_running_job_whose_event_stream_is_truncated(any_store, tmp_path):
    """推进步骤交回这一遍读到的事件流截断、没有退出记录、运行态里仍在执行的 job，交出运行态里的那一份（带认领时刻，宿主据它重算截止
    时刻）：这样的 job 投影为执行中、这一轮不存明细、不写终态，结果是继续推进；同一轮里已有结果的别的 job 照常写下终态。补上退出记录
    之后它不再在其中，这一轮写下它的终态，run 随之成为终态。"""
    meta, log, store = _setup(tmp_path, "a", "b", store=any_store)
    tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=2, clock=Clock(0, 1, 2),
         result_store=_RecordingResultStore())  # 起 a、b
    _truncated_events(log, "a")
    _done_events(log, "b")
    rs = _RecordingResultStore()

    ticked = tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=2, clock=Clock(10), result_store=rs)

    assert ticked.outcome is TickOutcome.CONTINUE
    assert _named(ticked) == [("a", Status.RUNNING, _iso(1))]
    assert [jr.scope_id for jr in rs.saved] == ["b"]
    state = store.load_run_state("run-1")
    assert (state.jobs["a"].status, state.jobs["a"].result_id, state.jobs["b"].status) == (Status.RUNNING, None, Status.PASSED)

    log.record_exit("a", 143)
    ticked = tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=2, clock=Clock(20), result_store=rs)

    assert ticked == (TickOutcome.COMMITTED, ())
    assert [jr.scope_id for jr in rs.saved] == ["b", "a"]
    assert store.load_run_state("run-1").jobs["a"].status == Status.ERROR


@pytest.mark.parametrize("other_commits, outcome", [
    pytest.param(("a",), TickOutcome.COMMITTED, id="this-side-ends-the-run"),
    pytest.param(("a", "b"), TickOutcome.ENDED, id="ended-elsewhere"),
])
def test_the_truncated_jobs_of_the_pass_come_back_with_every_outcome(any_store, tmp_path, other_commits, outcome):
    """交回的集合描述这一遍读到的记录，与结果是哪一种无关：a 截断、没有退出记录，b 已有结果。这一方读完事件之后、终态写之前，a 的退出
    记录到了，另一个推进方读到它、写下 other_commits 里各 job 的终态。只写了 a 时，这一方为 b 发出的终态写使 run 成为终态；a、b 都写了
    时，run 已由别处结束。两种结果都交回这一遍读到的 a。"""
    from gherkai_core.named_details import new_result_id

    meta, log, store = _setup(tmp_path, "a", "b", store=any_store)
    tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=2, clock=Clock(0, 1, 2),
         result_store=_RecordingResultStore())  # 起 a、b
    _truncated_events(log, "a")
    _done_events(log, "b")
    claimed = store.load_run_state("run-1").jobs

    def another_advancer_commits() -> None:
        log.record_exit("a", 143)
        finals = {"a": Status.ERROR, "b": Status.PASSED}
        store.inner.commit_job_states(
            "run-1", [JobState(sid, finals[sid], claimed_at=claimed[sid].claimed_at, result_id=new_result_id())
                      for sid in other_commits], ended_at=_iso(9))

    store.before["commit_job_states"] = another_advancer_commits

    ticked = tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=2, clock=Clock(10),
                  result_store=_RecordingResultStore())

    assert "commit_job_states" not in store.before, "前提：另一个推进方的写落在这一方的终态写之前"
    assert ticked.outcome is outcome
    assert _named(ticked) == [("a", Status.RUNNING, _iso(1))]
    assert store.load_run_state("run-1").status == Status.ERROR


def test_a_truncated_job_that_is_not_running_in_the_state_read_is_not_named(any_store, tmp_path):
    """只交出这一遍读到的运行态里在执行的：还没有认领的 job（运行态里是 pending）有截断记录时不交出，交出的集合按运行定义的次序排，
    与截断记录在读端交出的次序无关。"""
    meta, log, store = _setup(tmp_path, "c", "a", "b", store=any_store)
    tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=2, clock=Clock(0, 1, 2),
         result_store=_RecordingResultStore())  # 起 c、a；b 还是 pending
    for sid in ("b", "a", "c"):
        _truncated_events(log, sid)

    ticked = tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=2, clock=Clock(10),
                  result_store=_RecordingResultStore())

    assert ticked.outcome is TickOutcome.CONTINUE
    assert _named(ticked) == [("c", Status.RUNNING, _iso(1)), ("a", Status.RUNNING, _iso(2))]


class _WritesBeforeTheRedoRead(SqliteEventLog):
    """给了 between 之后，这一次 tick 第二次读事件（同一轮重做的那一遍）之前先执行它一次：固定「第一遍读完、重做那一遍读之前」这一刻
    发生的写。"""

    def __init__(self, path) -> None:
        super().__init__(path)
        self.between: Callable[[], None] | None = None
        self._reads = 0

    def records(self):
        if self.between is not None:
            self._reads += 1
            if self._reads == 2:
                action, self.between = self.between, None
                action()
        return super().records()


@pytest.mark.parametrize("first_pass", ["truncated", "clean"])
def test_the_truncated_jobs_come_from_the_last_pass_of_the_round(tmp_path, lock_holder, first_pass):
    """这一轮重做过时（认领因已过停止启动的时刻而没有做），交回的集合取自重做那一遍读到的运行态与事件，第一遍的不计入。固定先后：a 在
    执行，第一遍读完事件之后、重做那一遍读事件之前，事件库里多了一样东西。
    - truncated：第一遍读到 a 截断、没有退出记录；之后 a 的退出记录到了。重做那一遍里 a 已有退出记录，不交出，这一遍写下 a 的终态，
      再做到期的结束写；
    - clean：第一遍没有截断；之后 a 多了一行解不出的文本。重做那一遍交出 a，结果是继续推进（a 仍在执行，不做结束写）。"""
    meta = _meta("a", "b", deadline_at=_NEAR)
    log = _WritesBeforeTheRedoRead(tmp_path / "e.db")
    store = LocalRunStore(tmp_path, lock_holder=lock_holder)
    store.create_run(meta, _initial("a", "b"))
    tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=1, clock=Clock(0, 1),
         result_store=_RecordingResultStore())  # 起 a；b 还是 pending
    if first_pass == "truncated":
        _truncated_events(log, "a")
        log.between = lambda: log.record_exit("a", 143)
    else:
        log.append_event("a", 1, '{"type":"scope_started","scopeId":"a","sessionId":"s"}', 1.0)
        log.between = lambda: log.append_event("a", 2, _BAD_LINE, 2.0)
    clock = Clock(30, 50, 51)  # 轮首、认领 b 之前（已过 T0+40）、重做那一遍的轮首

    ticked = tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=2, clock=clock,
                  result_store=_RecordingResultStore())

    assert log.between is None and clock.reads == 3, "前提：这一轮重做过，写落在两遍之间"
    state = store.load_run_state("run-1")
    if first_pass == "truncated":
        assert ticked == (TickOutcome.COMMITTED, ())
        assert (state.jobs["a"].status, state.jobs["b"].status) == (Status.ERROR, Status.SKIPPED)
    else:
        assert ticked.outcome is TickOutcome.CONTINUE
        assert _named(ticked) == [("a", Status.RUNNING, _iso(1))]
        assert (state.jobs["a"].status, state.jobs["b"].status) == (Status.RUNNING, Status.PENDING)


def test_the_truncated_jobs_are_empty_when_the_launcher_records_the_truncation(tmp_path, lock_holder):
    """本机后台：启动器读到不合协议的那一行即停掉 worker，那一行不进事件库，截断记在 worker 退出之后写下的退出记录里（ADR 0034 机制二
    「事件流截断」小节「截断的事实源」条）。退出记录写下之前读端读不出截断，这个 job 照常在执行；写下之后它已有退出记录。两个时刻交回的
    集合都为空，终态在退出记录写下之后的那一轮写下。"""
    meta, log, store = _setup(tmp_path, "a", lock_holder=lock_holder)
    tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=1, clock=Clock(0, 1),
         result_store=_RecordingResultStore())  # 起 a
    log.append_event("a", 1, '{"type":"scope_started","scopeId":"a","sessionId":"s"}', 1.0)
    rs = _RecordingResultStore()

    before_exit = tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=1, clock=Clock(10), result_store=rs)
    log.record_exit("a", None, truncation="worker 异常：事件行不是 JSON")
    after_exit = tick("run-1", meta, log, store, FakeLauncher(), max_concurrency=1, clock=Clock(20), result_store=rs)

    assert before_exit == (TickOutcome.CONTINUE, ())
    assert after_exit == (TickOutcome.COMMITTED, ())
    assert [jr.scope_id for jr in rs.saved] == ["a"]
    assert store.load_run_state("run-1").jobs["a"].status == Status.ERROR


# ---------- run 是否结束只看 run 级状态：run 级状态已是终态而其余部分解析不了的记录读作已结束（ADR 0054 决策六末条）----------

def _damage_the_rest_of_an_ended_run(inner) -> object:
    """把 run-1 的运行态改成 run 级状态已是终态（aborted）、其余部分解析不了（没有 jobs）的记录（本机改文件、云端改条目），返回读原始
    记录的函数。"""
    import json as _json

    if isinstance(inner, LocalRunStore):
        path = inner._root / "run-1" / "run_state.json"
        d = json_doc(path.read_bytes().decode("utf-8"), end="").value
        d["status"] = "aborted"
        d.pop("jobs")
        path.write_text(_json.dumps(d), encoding="utf-8")
        return path.read_bytes
    key = {"run_id": "run-1", "item_type": "STATE"}
    item = inner._table.get_item(Key=key, ConsistentRead=True)["Item"]
    item.pop("jobs")
    item.update(status="aborted", status_group="aborted")
    inner._table.put_item(Item=item)
    return lambda: inner._table.get_item(Key=key, ConsistentRead=True)["Item"]


def test_an_expiry_end_write_that_finds_a_run_ended_with_a_damaged_rest_returns_ended(any_store, tmp_path):
    """到期的结束写之前（这一轮读运行态之后）别处结束了这个 run、记录随后被改坏：结束写按已结束写不成、不改记录，重读按 run 级状态读出
    已结束，tick 返回 ENDED、不带事件流截断的 job，不当作读不出的记录抛出；记录原样不动。交错用钩子固定在结束写之前。两个 RunStore
    一样。"""
    meta, log, store = _setup(tmp_path, "a", deadline_at=_NEAR, store=any_store)
    damaged: list = []

    def damage() -> None:
        raw = _damage_the_rest_of_an_ended_run(store.inner)
        damaged.append((raw, raw()))

    store.before["end_run"] = damage

    got = outcome(tick, "run-1", meta, log, store, FakeLauncher(), max_concurrency=1, clock=Clock(41),
                  result_store=_RecordingResultStore())

    [(raw, before)] = damaged
    assert typed((got, store.writes, raw())) == typed((TickResult(TickOutcome.ENDED, ()), ["project_state", "end_run"], before))


def _damage_the_jobs_of_an_unfinished_run(inner) -> None:
    """把 run-1 的运行态里的 jobs 改成不是容器的值，run 级状态照旧未结束：公共部分读不出（本机改文件、云端改条目）。"""
    import json as _json

    if isinstance(inner, LocalRunStore):
        path = inner._root / "run-1" / "run_state.json"
        path.write_text(_json.dumps({**json_doc(path.read_bytes().decode("utf-8"), end="").value, "jobs": "坏了"}), encoding="utf-8")
        return
    inner._table.update_item(Key={"run_id": "run-1", "item_type": "STATE"}, UpdateExpression="SET jobs = :v",
                             ExpressionAttributeValues={":v": "坏了"})


def _set_the_claim_count_of_an_unfinished_run(inner) -> None:
    """把 run-1 的运行态里的认领计数改成不是整数的值，run 级状态照旧未结束：公共部分读得出、其余部分按本格式解析不了。"""
    import json as _json

    if isinstance(inner, LocalRunStore):
        path = inner._root / "run-1" / "run_state.json"
        path.write_text(_json.dumps({**json_doc(path.read_bytes().decode("utf-8"), end="").value, "claim_count": "many"}),
                        encoding="utf-8")
        return
    inner._table.update_item(Key={"run_id": "run-1", "item_type": "STATE"}, UpdateExpression="SET claim_count = :v",
                             ExpressionAttributeValues={":v": "many"})


@pytest.mark.parametrize("damage, raised", [
    (_damage_the_jobs_of_an_unfinished_run, Raised(CommonPartUnreadable, "job 清单缺失或形态不对")),
    (_set_the_claim_count_of_an_unfinished_run, Raised(ValueError, "运行态的 claim_count 须为整数")),
], ids=["common-part-unreadable", "rest-unreadable"])
def test_an_expiry_end_write_refused_then_an_unfinished_run_that_cannot_be_read_raises_the_parse_error(any_store, tmp_path, damage,
                                                                                                     raised):
    """到期的结束写没有写成（写下时有执行中的 job：读取之后有了新的认领），随后的重读读到 run 未结束而运行态读不出（公共部分读不出，或
    公共部分读得出、其余部分按本格式解析不了）：抛解析的原异常，类型确切、整句是读端的说明；不按继续推进返回、也不按已结束返回。交错用
    钩子固定：结束写之前另一方认领 a，结束写之后记录被改坏。两个 RunStore 一样。"""
    meta, log, store = _setup(tmp_path, "a", deadline_at=_NEAR, store=any_store)
    store.before["end_run"] = lambda: store.inner.try_claim_job("run-1", "a", claimed_at=_iso(40))
    store.after["end_run"] = lambda: damage(store.inner)

    got = outcome(tick, "run-1", meta, log, store, FakeLauncher(), max_concurrency=1, clock=Clock(41),
                  result_store=_RecordingResultStore())

    assert typed((got, store.writes)) == typed((raised, ["project_state", "end_run"]))


def _raw_state(inner):
    """run-1 的运行态记录原样：本机是文件的字节，云端是 STATE 条目。"""
    if isinstance(inner, LocalRunStore):
        return (inner._root / "run-1" / "run_state.json").read_bytes()
    return inner._table.get_item(Key={"run_id": "run-1", "item_type": "STATE"}, ConsistentRead=True)["Item"]


# 每一轮第一次读运行态时三种记录各自的出口（tick 的返回值或异常）：run 级状态已是终态而其余部分解析不了，读作已结束；run 未结束而运行态
# 读不出的两种（公共部分读不出，或公共部分读得出、其余部分按本格式解析不了），抛解析的原异常
_FIRST_READ = {
    "ended-rest-damaged": (_damage_the_rest_of_an_ended_run, TickResult(TickOutcome.ENDED, ())),
    "common-part-unreadable": (_damage_the_jobs_of_an_unfinished_run, Raised(CommonPartUnreadable, "job 清单缺失或形态不对")),
    "rest-unreadable": (_set_the_claim_count_of_an_unfinished_run, Raised(ValueError, "运行态的 claim_count 须为整数")),
}
# 这一次读在最低一层留下的痕迹，两个 RunStore 各一份：本机打开一次运行态文件、只读；云端对 STATE 条目发一次强一致 GetItem。事件库
# 是同一个目录下的 SQLite 文件，它被连接即会在打开文件的那一份里出现
_FIRST_READ_OPENS = {"local": [FileOp("open", "run-1/run_state.json", "O_RDONLY")], "ddb": []}
_FIRST_READ_REQUESTS = {"local": [], "ddb": [AwsRequest("dynamodb", "GetItem", {
    "TableName": "gherkai-runs", "Key": {"run_id": "run-1", "item_type": "STATE"}, "ConsistentRead": True})]}


@pytest.mark.parametrize("record", list(_FIRST_READ))
def test_the_first_read_of_a_round_judges_the_run_by_its_run_status_and_reads_no_event_or_writes(any_store, tmp_path, monkeypatch,
                                                                                                  record):
    """每一轮的第一次读按 run 级状态判断是否已结束：已是终态而其余部分解析不了的记录读作已结束，返回 ENDED，不当作读不出的记录抛出；run
    未结束而运行态读不出的，抛解析的原异常（确切类型与整句），不按继续推进返回。三种都不读事件、不发任何写：运行状态存储只收到那一次读，
    事件库一次也没有连接，判定存储没有存也没有读，启动器没有启动任何 job；记录原样不动。两个 RunStore 一样。"""
    meta, log, store = _setup(tmp_path, "a", "b", store=any_store)
    damage, expected = _FIRST_READ[record]
    damage(store.inner)
    before = _raw_state(store.inner)
    launcher, rs = FakeLauncher(), _RecordingResultStore()
    kind = "local" if isinstance(store.inner, LocalRunStore) else "ddb"
    requests = aws_requests(monkeypatch)

    with file_ops(tmp_path) as opens:
        got = outcome(tick, "run-1", meta, log, store, launcher, max_concurrency=1, clock=Clock(0, 1), result_store=rs)
    seen = list(requests)

    assert typed((got, opens, seen, rs.saved, rs.loads, launcher.launched, _raw_state(store.inner))) == typed((
        expected, _FIRST_READ_OPENS[kind], _FIRST_READ_REQUESTS[kind], [], [], [], before))
