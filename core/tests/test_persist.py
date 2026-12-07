"""RunPersistence 应用服务直测（ADR 0030）：用 fake store 或本机 store 直接验 core 层不变量。

四刀审计发现 RunPersistence 此前零直接单测（只经 cli 端到端间接覆盖）。这里把它的核心契约钉到 core 层：
逐 job 的提交点（明细先存成带标识的一份、终态写后写并点名它，ADR 0030 决定三「点名」条）/ on_event 只对 ScopeStarted 与非 attempted
的 SessionOpened 刷 RUNNING，按调度交来的 job 定位、不读事件体里的 scopeId（ADR 0030 决定一「回调的形态」小节）/ finalize 的结束写
（ADR 0031 决定三「结束写」小节）、从记录组装结果（明细按运行态里点名的标识读回，不用内存里的那一份）、无报告路径与报告失败隔离 /
别处已结束 run 时不覆盖、不写报告 / begin 初始投影 / aborted 血缘保留 / 认领与认领时刻的保留、重试之前的读、三处发现汇成的停手信号
（ADR 0054 决策五）/ 没有记录的执行在内存里按同一套规则组装结果。
末尾几条经 schedule 走完整的前台路径，验运行期限的结束写、「发现 run 已被别处结束之后不再写」与事件体的 scopeId 写成别的 job 时的归属。
"""
from __future__ import annotations

import re
import sys
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from gherkai_core.errors import NamedDetailMissing, RunAlreadyEnded
from gherkai_core.model import (
    TERMINAL_STATUSES,
    Job,
    JobResult,
    JobState,
    RunMeta,
    RunState,
    RunStateRead,
    ScenarioDone,
    ScopeStarted,
    StepDone,
    Status,
    Votes,
)
from gherkai_core.persist import FinalizedRun, RunPersistence, initial_run_state, result_without_record
from gherkai_core.run_status import RUN_ENDINGS, CommitOutcome, RunEnding
from gherkai_core.schedule import Execution
from gherkai_core.serialize import CommonPartUnreadable
from gherkai_core.wire import WORKER_PROTOCOL_VERSION
from tests.fake_engine import FAR_DEADLINE

# 整份出口的共用辅助在 cli/tests（与 _doc_rules.py 同样经 sys.path 复用）
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli" / "tests"))
from _exits import Raised, json_doc, matching, outcome, tree, typed  # noqa: E402

_CLAIMED = datetime(2030, 1, 1, 8, 0, 0, tzinfo=timezone.utc)
_CLAIMED_ISO = "2030-01-01T08:00:00+00:00"  # _CLAIMED 按记录的写法（UTC 的 ISO 串）写出
_NOW = datetime(2030, 1, 1, 9, 0, 0, tzinfo=timezone.utc)  # 注入落库服务的墙钟：终态写与结束写的结束时刻、报告的生成时刻
_NOW_ISO = "2030-01-01T09:00:00+00:00"  # _NOW 按记录的写法（UTC 的 ISO 串）写出
# 结束写带的两行说明（说明表里的原文）：执行方自己到期，与 fail-fast
_DEADLINE_ENDING = RunEnding(run_message="已超过允许运行的时间", skipped_message="这个 run 已超过允许运行的时间，job 没有启动",
                             aborted_message=None, ends_running_jobs=False)
_FAIL_FAST_ENDING = RunEnding(run_message="有 job 出错，余下的 job 不再启动（fail-fast）",
                              skipped_message="fail-fast：其他 job 出错，本 job 没有启动", aborted_message=None, ends_running_jobs=False)
# run r 被别处记为已结束时 RunAlreadyEnded 的整句：读到 run 级状态时带上它，读不到时不带
_ENDED_ELSEWHERE_ABORTED = "run r 在本次执行结束之前已被记为已结束（aborted），本次的结果没有覆盖它"
_ENDED_ELSEWHERE_NO_STATUS = "run r 在本次执行结束之前已被记为已结束，本次的结果没有覆盖它"


class _ResultIds:
    """期望里各份判定明细的标识，按名字各给一个按要素比的期望。标识每次保存随机生成、用例给不进去，所以比它的形态（16 个小写十六进制
    字符）与各处的同异：同一个名字的各处是同一个值，不同名字的值互不相同。每条用例新建一个。"""

    def __init__(self) -> None:
        self._seen: dict[str, str] = {}

    def __getitem__(self, name: str):
        def same(value) -> bool:
            if type(value) is not str or re.fullmatch("[0-9a-f]{16}", value) is None:
                return False
            known = self._seen.setdefault(name, value)
            return known == value and all(other != value for n, other in self._seen.items() if n != name)

        return matching(f"<明细标识 {name}>", same)


def _job_state(scope_id: str, status: Status, *, session_id: str | None = None, claimed_at: str | None = None,
               result_id=None, message: str | None = None) -> JobState:
    """期望里的一份 JobState：全部字段按关键字给出，不随生产代码的缺省值变。"""
    return JobState(scope_id=scope_id, status=status, session_id=session_id, claimed_at=claimed_at, result_id=result_id,
                    message=message)


def _ticking(start: datetime):
    """每读一次前进一秒的墙钟（第一次读到 start）：期望里分得出各处的结束时刻是不是同一次读数。"""
    reads = iter(range(10_000))
    return lambda: start + timedelta(seconds=next(reads))


def _job(scope_id: str) -> Job:
    return Job(scope_id=scope_id, scope_name=scope_id, engine="midscene", scenarios=(), timeout_s=300.0)


def _meta(run_id: str, scope_ids: list[str]) -> RunMeta:
    return RunMeta(run_id=run_id, created_at="t0", jobs=tuple(_job(s) for s in scope_ids), deadline_at=FAR_DEADLINE,
                   worker_protocol_version=WORKER_PROTOCOL_VERSION)


def _jr(scope_id: str, status: Status = Status.PASSED, session_id: str | None = None) -> JobResult:
    return JobResult(job=_job(scope_id), status=status, session_id=session_id)


def _execution(meta: RunMeta, results: list[JobResult], stopped_by=None, duration_ms: float = 1500.0) -> Execution:
    return Execution(run_meta=meta, results=tuple(results), stopped_by=stopped_by, duration_ms=duration_ms)


def _state(meta: RunMeta, statuses: dict[str, Status], *, status: Status, message: str | None = None) -> RunState:
    """一份与运行定义对应的运行态（fake store 读回的那一份）。"""
    return RunState(run_id=meta.run_id, status=status, message=message, started_at="t0", ended_at="t9",
                    jobs={j.scope_id: JobState(j.scope_id, statuses.get(j.scope_id, Status.PENDING)) for j in meta.jobs})


def _recording(*, commit: CommitOutcome = CommitOutcome.ENDED_RUN, end_run_lands: bool = True, recorded=None,
               run_open_at_job_write: bool = True, claim_lands: bool = True):
    """fake RunStore/ResultStore/ReportStore 共享一个有序 calls log：(store, method, 参数)。

    commit：commit_job_states 的返回值。end_run_lands：end_run 是否写成。recorded：读回的运行态（`load_run_state` 读回它本身，
    `load_run_state_unless_finished` 按它的 run 级状态读作已结束或未结束而读得出）。
    run_open_at_job_write：update_job_state 报告的「这次写时 run 级是否仍未结束」。claim_lands：try_claim_job 是否写成。

    点名与真 store 一致：终态写写成（返回的不是 ALREADY_ENDED）时记下各 job 给出的标识，读回的 recorded 里这些 job 是终态的即带上它；
    没有点名时读回的就是 recorded 本身。判定存储按标识存取，存下的就是交来的那个对象。"""
    calls: list = []
    named: dict[str, str] = {}
    saved: dict[str, JobResult] = {}

    class FakeRunStore:
        def preflight(self): calls.append(("run", "preflight", None))
        def create_run(self, meta, initial_state): calls.append(("run", "create_run", initial_state))
        def update_job_state(self, run_id, js):
            calls.append(("run", "update_job_state", js))
            return run_open_at_job_write
        def commit_job_states(self, run_id, job_states, *, ended_at):
            calls.append(("run", "commit_job_states", (tuple(job_states), ended_at)))
            if commit is not CommitOutcome.ALREADY_ENDED:
                named.update((js.scope_id, js.result_id) for js in job_states if js.result_id is not None)
            return commit
        def end_run(self, run_id, ending, *, ended_at):
            calls.append(("run", "end_run", (ending, ended_at)))
            return end_run_lands
        def try_claim_job(self, run_id, scope_id, *, claimed_at=None):
            calls.append(("run", "try_claim_job", (scope_id, claimed_at)))
            return claim_lands
        def load_run_state(self, run_id):
            calls.append(("run", "load_run_state", None))
            if recorded is None or not named:
                return recorded
            return replace(recorded, jobs={
                sid: replace(js, result_id=named[sid]) if sid in named and js.status in TERMINAL_STATUSES else js
                for sid, js in recorded.jobs.items()})
        def load_run_state_unless_finished(self, run_id):
            calls.append(("run", "load_run_state_unless_finished", None))
            if recorded is None:
                return None
            if recorded.status in TERMINAL_STATUSES:
                return RunStateRead(status=recorded.status)
            return RunStateRead(status=recorded.status, state=recorded)

    class FakeResultStore:
        def preflight(self): calls.append(("result", "preflight", None))
        def save_job_result(self, run_id, result_id, jr):
            calls.append(("result", "save_job_result", (result_id, jr.scope_id)))
            saved[result_id] = jr
        def load_job_result(self, run_id, result_id):
            calls.append(("result", "load_job_result", result_id))
            return saved.get(result_id)

    class FakeReportStore:
        def preflight(self): calls.append(("report", "preflight", None))
        def write(self, run_id, result, *, created_at=""):
            calls.append(("report", "write", (result, created_at)))
            return f"file:///fake/{run_id}/index.html"

    return calls, FakeRunStore(), FakeResultStore(), FakeReportStore()


def _job_files(root) -> list[str]:
    """run r 的判定明细目录里的文件名（排序后）。"""
    jobs_dir = root / "r" / "jobs"
    return sorted(p.name for p in jobs_dir.iterdir()) if jobs_dir.exists() else []


def _local(tmp_path, scope_ids=("s",), report_store=None, *, lock_holder):
    from gherkai_core.adapters.result_store.local import LocalResultStore
    from gherkai_core.adapters.run_store.local import LocalRunStore

    run_store, result_store = LocalRunStore(tmp_path, lock_holder=lock_holder), LocalResultStore(tmp_path)
    p = RunPersistence("r", run_store, result_store, report_store, clock=lambda: _NOW)
    meta = _meta("r", list(scope_ids))
    p.begin(meta, started_at="t0")
    return p, run_store, result_store, meta


# ---- 决定三：on_job_complete 逐 job 的提交点——明细先存、终态写后写并点名它 ----
def test_on_job_complete_saves_result_before_commit():
    calls, run, result, report = _recording(commit=CommitOutcome.OPEN)
    p = RunPersistence("r", run, result, report, clock=lambda: _NOW)
    p.on_job_complete(_jr("a", Status.PASSED))
    # 数据面 save_job_result 严格早于控制面的终态写（逐 job 提交点的核心保证，ADR 0030 决定三）；结束时刻经注入的墙钟取；终态写点名的
    # 正是这次保存用的标识（ADR 0030 决定三「点名」条）
    ids = _ResultIds()
    assert typed(calls) == [("result", "save_job_result", (ids["a"], "a")),
                            ("run", "commit_job_states", ((_job_state("a", Status.PASSED, result_id=ids["a"]),), _NOW_ISO))]


def test_each_save_takes_its_own_id_and_the_terminal_write_names_it():
    """每次保存各生成一个标识（ADR 0030 决定三「点名」条）：两个 job 的标识不同，每个 job 的终态写点名的是它自己那次保存的标识。"""
    calls, run, result, report = _recording(commit=CommitOutcome.OPEN)
    p = RunPersistence("r", run, result, report, clock=lambda: _NOW)
    p.on_job_complete(_jr("a"))
    p.on_job_complete(_jr("b", Status.ERROR))
    ids = _ResultIds()
    assert typed(calls) == [
        ("result", "save_job_result", (ids["a"], "a")),
        ("run", "commit_job_states", ((_job_state("a", Status.PASSED, result_id=ids["a"]),), _NOW_ISO)),
        ("result", "save_job_result", (ids["b"], "b")),
        ("run", "commit_job_states", ((_job_state("b", Status.ERROR, result_id=ids["b"]),), _NOW_ISO))]


def test_on_job_complete_rejects_a_non_terminal_result_and_writes_nothing():
    """判定只有终态（ADR 0031 决定一·补）：交来的 JobResult 不是终态即抛 ValueError，明细与终态都不写。"""
    calls, run, result, report = _recording()
    p = RunPersistence("r", run, result, report)
    assert (outcome(p.on_job_complete, _jr("a", Status.RUNNING)), calls) == (
        Raised(ValueError, "job a 的结果不是终态（running），不能记下"), [])


# ---- on_event 旁路观察者只对 ScopeStarted 或 origin 不是 attempted 的 SessionOpened 刷 RUNNING、其余事件不落库
# （ADR 0030 决定三「实时写时序」的「job 进行中」条）----
def test_on_event_runs_only_on_scope_started():
    # on_event 不再装饰/转发 sink（进度转发是 schedule 的 progress_sink 的事）——它只是事件观察者：
    # 仅 ScopeStarted 触发一次 RUNNING 刷（带血缘），其余事件零落库（否则每个 step 都刷，就成了 RMW 风暴）。
    calls, run, result, report = _recording()
    p = RunPersistence("r", run, result, report)

    p.on_event(_job("a"), ScopeStarted(scope_id="a", session_id="s1"))            # → 刷 RUNNING
    p.on_event(_job("a"), StepDone(scenario_id="a:0", step_index=0, status=Status.PASSED, votes=Votes(1, 1)))  # → 不刷
    p.on_event(_job("a"), ScenarioDone(scenario_id="a:0", status=Status.PASSED))  # → 不刷

    # 只有 ScopeStarted 触发了一次
    assert typed(calls) == [("run", "update_job_state", _job_state("a", Status.RUNNING, session_id="s1"))]


# ---- 收尾：本进程的终态写已使 run 成为终态时不再写，读一次运行态组装结果；无报告路径 report_index 为 None
# （ADR 0030 决定二 RunPersistence.finalize 一行与决定三「run 结束」一段）----
def test_finalize_without_report_store_gives_no_report_index():
    meta = _meta("r", ["a"])
    calls, run, result, _ = _recording(commit=CommitOutcome.ENDED_RUN, recorded=_state(meta, {"a": Status.PASSED}, status=Status.PASSED))
    p = RunPersistence("r", run, result, report_store=None, clock=lambda: _NOW)  # WebUI/cron 前端可能不注入 report
    p.on_job_complete(_jr("a"))
    finalized = p.finalize(_execution(meta, [_jr("a")]))
    assert isinstance(finalized, FinalizedRun) and finalized.report_index is None
    # 终态写已结束 run：不做结束写；读运行态之后按其中点名的标识读回明细
    ids = _ResultIds()
    assert typed(calls) == [("result", "save_job_result", (ids["a"], "a")),
                            ("run", "commit_job_states", ((_job_state("a", Status.PASSED, result_id=ids["a"]),), _NOW_ISO)),
                            ("run", "load_run_state", None), ("result", "load_job_result", ids["a"])]
    assert (finalized.result.status, [o.status for o in finalized.result.jobs]) == (Status.PASSED, [Status.PASSED])


def test_finalize_with_report_store_returns_the_index_and_writes_the_report_last():
    meta = _meta("r", ["a"])
    calls, run, result, report = _recording(commit=CommitOutcome.ENDED_RUN,
                                            recorded=_state(meta, {"a": Status.PASSED}, status=Status.PASSED))
    p = RunPersistence("r", run, result, report, clock=lambda: _NOW)
    p.on_job_complete(_jr("a"))
    finalized = p.finalize(_execution(meta, [_jr("a")], duration_ms=4200.0))
    assert finalized.report_index == "file:///fake/r/index.html"
    # 读运行态、读回被点名的明细在先，ReportStore.write 在后（派生视图永远最后），写的就是收尾返回的那一份结果；报告的生成时刻经注入的
    # 墙钟取
    ids = _ResultIds()
    assert typed(calls) == [("result", "save_job_result", (ids["a"], "a")),
                            ("run", "commit_job_states", ((_job_state("a", Status.PASSED, result_id=ids["a"]),), _NOW_ISO)),
                            ("run", "load_run_state", None), ("result", "load_job_result", ids["a"]),
                            ("report", "write", (matching("收尾返回的那一份结果", lambda r: r is finalized.result), _NOW_ISO))]
    assert finalized.result.duration_ms == 4200.0 and [jr.scope_id for jr in finalized.result.details] == ["a"]


def test_finalize_isolates_report_write_failure(tmp_path, lock_holder):
    # ReportStore.write 失败不击穿已到终态的 run——终态写已落、判定明细在 ResultStore 安然无恙，故 write 抛异常被隔离：
    # report_index 为 None、不冒泡（报告可从记录重建）。
    class BoomReportStore:
        def preflight(self): pass  # 探活 no-op（真 LocalRunStore/ResultStore 已带 preflight）
        def write(self, run_id, result, *, created_at=""):
            raise OSError("磁盘满，报告写不下")

    p, run_store, _, meta = _local(tmp_path, ("s",), report_store=BoomReportStore(), lock_holder=lock_holder)
    p.on_job_complete(_jr("s"))
    finalized = p.finalize(_execution(meta, [_jr("s")]))
    assert finalized.report_index is None and finalized.result.status == Status.PASSED
    # 使 run 成为终态的终态写不在隔离范围内：run_state 是 PASSED 加结束时刻
    state = run_store.load_run_state("r")
    assert state is not None and state.status == Status.PASSED and state.ended_at == _NOW_ISO


def test_finalize_read_failure_after_the_run_ended_propagates_without_a_report():
    """本进程使 run 成为终态之后为组装而读运行态的那一次不在报告的失败隔离之内：读失败原样冒泡（按运行期落库失败处理），报告不生成。"""
    meta = _meta("r", ["a"])
    calls, run, result, report = _recording(commit=CommitOutcome.ENDED_RUN)
    boom = OSError("读不回运行态")

    def failing_read(run_id):
        calls.append(("run", "load_run_state", None))
        raise boom

    run.load_run_state = failing_read
    p = RunPersistence("r", run, result, report, clock=lambda: _NOW)
    p.on_job_complete(_jr("a"))
    got = outcome(p.finalize, _execution(meta, [_jr("a")]))
    ids = _ResultIds()
    assert typed((got, got.error is boom, calls)) == (
        Raised(OSError, "读不回运行态"), True,
        [("result", "save_job_result", (ids["a"], "a")),
         ("run", "commit_job_states", ((_job_state("a", Status.PASSED, result_id=ids["a"]),), _NOW_ISO)),
         ("run", "load_run_state", None)])


def test_finalize_takes_the_detail_named_in_the_run_state_not_the_result_in_memory(tmp_path, lock_holder):
    """收尾的明细按运行态里点名的标识从判定存储读回，不用本进程内存里的执行结果（ADR 0030 决定三「点名」条，ADR 0027「RunResult 的
    组装只有一处」条）。固定先后：本进程交来 a 的结果之前，另一个写入方已存下 a 的一份明细（error）并以终态写点名它；本进程随后为 a
    另存一份（passed），终态写跳过已是终态的 a，这一份没被点名；b 的终态写使 run 成为终态。汇总里 a 的状态与明细都是被点名的那一份。
    用真本机 store，点名与跳过都在 adapter 里。"""
    p, run_store, result_store, meta = _local(tmp_path, ("a", "b"), lock_holder=lock_holder)
    elsewhere = _jr("a", Status.ERROR)
    result_store.save_job_result("r", "00000000000000e1", elsewhere)
    assert run_store.commit_job_states("r", [JobState("a", Status.ERROR, result_id="00000000000000e1")],
                                       ended_at="t1") is CommitOutcome.OPEN

    p.on_job_complete(_jr("a", Status.PASSED))
    p.on_job_complete(_jr("b"))
    assert p.ended_run is True
    finalized = p.finalize(_execution(meta, [_jr("a", Status.PASSED), _jr("b")]))

    state = run_store.load_run_state("r")
    assert state.jobs["a"].result_id == "00000000000000e1"
    assert len(_job_files(tmp_path)) == 3  # a 有两份互不覆盖，b 一份
    a, b = finalized.result.jobs
    assert (a.status, a.detail.status) == (Status.ERROR, Status.ERROR)
    assert (b.status, b.detail.status, state.jobs["b"].result_id is not None) == (Status.PASSED, Status.PASSED, True)
    assert finalized.result.status == Status.ERROR


def test_finalize_with_the_named_detail_gone_raises_and_the_record_stays_terminal(tmp_path, lock_holder):
    """被点名的那一份读不到（这里是存放处里的文件被外部删去）：收尾抛 `NamedDetailMissing`（OSError 的子类，按运行期落库失败处理），
    不把这个 job 当作没有明细，不生成报告；终态写已使 run 成为终态，`ended_run` 为 True，调用方据此说明记录已是终态。"""
    calls, _, _, report = _recording()
    p, run_store, _, meta = _local(tmp_path, ("s",), report_store=report, lock_holder=lock_holder)
    p.on_job_complete(_jr("s"))
    (path,) = (tmp_path / "r" / "jobs").iterdir()
    path.unlink()
    result_id = path.stem  # 被删去的那一份的标识，即终态写点名的那一个

    got = outcome(p.finalize, _execution(meta, [_jr("s")]))
    # 它是 OSError 的子类：调用方按运行期落库失败接住它
    assert typed((got, isinstance(got.error, OSError), (got.error.scope_id, got.error.result_id), p.ended_run, calls,
                  run_store.load_run_state("r"))) == typed((
        Raised(NamedDetailMissing, f"run r 中 job s 的判定明细读不到（标识 {result_id}）：运行记录指向的那一份不在判定明细的存放处，"
                                   "可能已被删除"),
        True, ("s", result_id), True, [("report", "preflight", None)],
        RunState(run_id="r", status=Status.PASSED,
                 jobs={"s": JobState(scope_id="s", status=Status.PASSED, session_id=None, claimed_at=None, result_id=result_id,
                                     message=None)},
                 started_at="t0", ended_at=_NOW_ISO, high_water_mark=None, message=None, claim_count=0)))


@pytest.mark.parametrize("by", ["commit", "end-write"])
def test_ended_run_tells_whether_this_process_made_the_run_terminal(by):
    """`ended_run` 只在本进程的某次写使 run 成为终态之后为真：终态写返回 ENDED_RUN，或收尾的结束写写成。之前（终态写返回 OPEN、
    还没有收尾）为假；之后为组装而读运行态失败时它仍为真，调用方据此说明记录已是终态。"""
    meta = _meta("r", ["a", "b"] if by == "end-write" else ["a"])
    calls, run, result, report = _recording(commit=CommitOutcome.OPEN if by == "end-write" else CommitOutcome.ENDED_RUN)
    run.load_run_state = lambda run_id: (_ for _ in ()).throw(OSError("读不回运行态"))
    p = RunPersistence("r", run, result, report, clock=lambda: _NOW)
    assert p.ended_run is False
    p.on_job_complete(_jr("a"))
    assert p.ended_run is (by == "commit")
    got = outcome(p.finalize, _execution(meta, [_jr("a")], stopped_by="deadline" if by == "end-write" else None))
    ids = _ResultIds()
    # 结束写按执行事实交来的来路（这里是到期）带说明表里那一行
    end_write = [("run", "end_run", (_DEADLINE_ENDING, _NOW_ISO))] if by == "end-write" else []
    assert typed((got, p.ended_run, calls)) == (
        Raised(OSError, "读不回运行态"), True,
        [("result", "save_job_result", (ids["a"], "a")),
         ("run", "commit_job_states", ((_job_state("a", Status.PASSED, result_id=ids["a"]),), _NOW_ISO)), *end_write])


def test_ended_run_stays_false_when_the_failure_comes_before_the_run_ends():
    """执行中途存储失败（终态写本身抛错）：没有写使 run 成为终态，`ended_run` 为假，调用方按执行中途的失败说明。"""
    calls, run, result, report = _recording()

    def failing_commit(run_id, job_states, *, ended_at):
        raise OSError("写不进运行态")

    run.commit_job_states = failing_commit
    p = RunPersistence("r", run, result, report)
    assert (outcome(p.on_job_complete, _jr("a")), p.ended_run) == (Raised(OSError, "写不进运行态"), False)


# ---- 收尾的结束写：仍有未结束的 job 时按执行事实交来的来路结束 run ----
def test_finalize_ends_the_remaining_jobs_by_the_stop_source():
    """本进程的终态写没有使 run 成为终态（还有没有启动的 job）：以执行事实交来的来路做结束写（说明表里那一行），结束时刻经注入的墙钟
    取；写成之后读一次运行态，按其中点名的标识读回明细，组装结果并生成报告。没有启动的 job 由结束写结束、没有标识，不为它读判定存储，
    也没有明细。"""
    meta = _meta("r", ["a", "b"])
    recorded = _state(meta, {"a": Status.PASSED, "b": Status.SKIPPED}, status=Status.ABORTED,
                      message=RUN_ENDINGS["deadline"].run_message)
    calls, run, result, report = _recording(commit=CommitOutcome.OPEN, recorded=recorded)
    p = RunPersistence("r", run, result, report, clock=_ticking(_NOW))
    p.on_job_complete(_jr("a"))
    finalized = p.finalize(_execution(meta, [_jr("a")], stopped_by="deadline"))
    # 墙钟每读一次前进一秒：终态写取第一次读数；收尾只读一次，结束写的结束时刻与报告的生成时刻都是这一次读数
    ids = _ResultIds()
    assert typed(calls) == [
        ("result", "save_job_result", (ids["a"], "a")),
        ("run", "commit_job_states", ((_job_state("a", Status.PASSED, result_id=ids["a"]),), "2030-01-01T09:00:00+00:00")),
        ("run", "end_run", (_DEADLINE_ENDING, "2030-01-01T09:00:01+00:00")),
        ("run", "load_run_state", None), ("result", "load_job_result", ids["a"]),
        ("report", "write", (matching("收尾返回的那一份结果", lambda r: r is finalized.result), "2030-01-01T09:00:01+00:00"))]
    out = finalized.result
    assert (out.status, out.message) == (Status.ABORTED, "已超过允许运行的时间")
    assert [(o.scope_id, o.status, o.detail is not None) for o in out.jobs] == [("a", Status.PASSED, True), ("b", Status.SKIPPED, False)]


@pytest.mark.parametrize("stopped_by", [None, "ended-elsewhere"])
def test_finalize_without_a_usable_stop_source_is_an_internal_error(stopped_by):
    """仍有未结束的 job，而执行事实没有给出结束它们的来路（为空，或为「已发现 run 被别处结束」而停手信号没有成立）：执行事实不自洽，
    抛 ValueError（与没有记录时同一处检查），不写任何东西、不生成报告。"""
    meta = _meta("r", ["a", "b"])
    calls, run, result, report = _recording(commit=CommitOutcome.OPEN)
    p = RunPersistence("r", run, result, report, clock=lambda: _NOW)
    p.on_job_complete(_jr("a"))
    ids = _ResultIds()
    assert typed((outcome(p.finalize, _execution(meta, [_jr("a")], stopped_by=stopped_by)), calls)) == (
        Raised(ValueError, f"仍有没有结束的 job，而这次执行没有给出可用于结束它们的来路（{stopped_by!r}）"),
        [("result", "save_job_result", (ids["a"], "a")),
         ("run", "commit_job_states", ((_job_state("a", Status.PASSED, result_id=ids["a"]),), _NOW_ISO))])


def test_finalize_end_write_refused_on_a_run_ended_elsewhere_keeps_the_record_and_writes_no_report(tmp_path, lock_holder):
    """本次执行结束之前别处已把 run 结束（这里是处置的结束写），而本进程直到收尾才碰到它：收尾的结束写被已有的终态挡下，判断出已结束
    之后发出停手信号、为说明读回完整的运行态、抛 RunAlreadyEnded（带读回的运行态，其中有 run 级原因）；已有的终态、结束时刻与说明不被
    覆盖，不生成报告。本次已存下、终态写也写成的那一份明细原样在，别处的结束写保留了它的点名。用真 LocalRunStore，结束写的条件在
    adapter 里。"""
    calls, _, _, report = _recording()
    p, run_store, result_store, meta = _local(tmp_path, ("a", "b"), report_store=report, lock_holder=lock_holder)
    p.on_job_complete(_jr("a", Status.PASSED))
    (path,) = (tmp_path / "r" / "jobs").iterdir()
    a_id = path.stem  # 本次为 a 存下、终态写点名的那一份的标识
    settled = RUN_ENDINGS["settle-advancer-exited"]
    assert run_store.end_run("r", settled, ended_at="t5") is True

    got = outcome(p.finalize, _execution(meta, [_jr("a")], stopped_by="interrupt"))
    ended = RunState(run_id="r", status=Status.ABORTED,
                     jobs={"a": JobState(scope_id="a", status=Status.PASSED, session_id=None, claimed_at=None, result_id=a_id,
                                         message=None),
                           "b": JobState(scope_id="b", status=Status.SKIPPED, session_id=None, claimed_at=None, result_id=None,
                                         message="执行这个 run 的 gherkai 进程已退出，job 没有启动（已记为已结束）")},
                     started_at="t0", ended_at="t5", high_water_mark=None, message="执行这个 run 的 gherkai 进程已退出（已记为已结束）",
                     claim_count=0)
    # 异常带回的运行态与记录逐项相等；报告不生成：落库服务碰过的报告存放处只有建 run 时的探活
    assert typed((got, got.error.run_id, got.error.status, got.error.recorded, p.ended_elsewhere(), run_store.load_run_state("r"),
                  calls)) == typed((
        Raised(RunAlreadyEnded, _ENDED_ELSEWHERE_ABORTED), "r", Status.ABORTED, ended, True, ended, [("report", "preflight", None)]))
    assert (typed(result_store.load_job_result("r", a_id)), _job_files(tmp_path)) == (typed(_jr("a", Status.PASSED)), [f"{a_id}.json"])


def test_finalize_end_write_refused_without_a_run_state_is_not_reported_as_ended():
    """结束写没有写成而读回发现运行态不存在：不说成「已被记为已结束」，抛 FileNotFoundError；报告同样不生成。"""
    meta = _meta("r", ["a"])
    calls, run, result, report = _recording(end_run_lands=False, recorded=None)
    p = RunPersistence("r", run, result, report, clock=lambda: _NOW)
    assert typed((outcome(p.finalize, _execution(meta, [], stopped_by="fail-fast")), calls)) == (
        Raised(FileNotFoundError, "run r 的运行状态不存在，无法记下结果"),
        [("run", "end_run", (_FAIL_FAST_ENDING, _NOW_ISO)), ("run", "load_run_state_unless_finished", None)])


def test_finalize_end_write_refused_while_a_job_is_still_running_is_an_internal_error():
    """结束写没有写成、读回的 run 仍未结束：说明运行态里有 running 的 job，而本进程的 job 都已结束，是内部不一致，抛 RuntimeError。"""
    meta = _meta("r", ["a"])
    calls, run, result, report = _recording(end_run_lands=False, recorded=_state(meta, {"a": Status.RUNNING}, status=Status.RUNNING))
    p = RunPersistence("r", run, result, report, clock=lambda: _NOW)
    assert typed((outcome(p.finalize, _execution(meta, [], stopped_by="fail-fast")), p.ended_elsewhere(), calls)) == (
        Raised(RuntimeError, "run r 仍有执行中的 job，无法结束它"), False,
        [("run", "end_run", (_FAIL_FAST_ENDING, _NOW_ISO)), ("run", "load_run_state_unless_finished", None)])


def test_finalize_end_write_refused_and_the_read_back_failing_raises_the_read_failure():
    """结束写没有写成、随后为判断原因而读回运行态本身失败：读回的异常原样抛出，不说成「已被记为已结束」（这个结论要靠读回，读回没有
    成功）；不生成报告，停手信号不成立，本进程也没有使 run 成为终态。"""
    meta = _meta("r", ["a"])
    calls, run, result, report = _recording(end_run_lands=False)
    boom = OSError("读不回运行态")

    def failing_read(run_id):
        calls.append(("run", "load_run_state_unless_finished", None))
        raise boom

    run.load_run_state_unless_finished = failing_read
    p = RunPersistence("r", run, result, report, clock=lambda: _NOW)
    got = outcome(p.finalize, _execution(meta, [], stopped_by="fail-fast"))
    # 没有写报告
    assert typed((got, got.error is boom, calls, p.ended_elsewhere(), p.ended_run)) == (
        Raised(OSError, "读不回运行态"), True,
        [("run", "end_run", (_FAIL_FAST_ENDING, _NOW_ISO)), ("run", "load_run_state_unless_finished", None)], False, False)


def _finish_with_a_damaged_rest(tmp_path) -> bytes:
    """把本机 run r 的运行态改成 run 级状态已是终态（aborted）、其余部分解析不了（没有 jobs）的记录，返回改后的字节。"""
    import json

    path = tmp_path / "r" / "run_state.json"
    d = json_doc(path.read_bytes().decode("utf-8"), end="").value
    d["status"] = "aborted"
    d.pop("jobs")
    path.write_text(json.dumps(d), encoding="utf-8")
    return path.read_bytes()


def test_finalize_on_a_finished_run_whose_rest_cannot_be_parsed_reports_it_as_ended_elsewhere(tmp_path, lock_holder):
    """收尾时运行态已是终态而其余部分解析不了（别处先使 run 成为终态、之后记录被改坏）：收尾的结束写按已结束写不成、不改记录，重读按
    run 级状态读出已结束，发出停手信号、抛 RunAlreadyEnded（带读出的 run 级状态），不按读不出的记录报错；不生成报告，记录字节不变
    （ADR 0054 决策六末条：run 是否结束只看 run 级状态）。"""
    calls, _, _, report = _recording()
    p, _run_store, _rs, meta = _local(tmp_path, ("a", "b"), report_store=report, lock_holder=lock_holder)
    p.on_job_complete(_jr("a", Status.PASSED))
    before = _finish_with_a_damaged_rest(tmp_path)

    got = outcome(p.finalize, _execution(meta, [_jr("a")], stopped_by="interrupt"))
    assert typed((got, got.error.recorded, got.error.status, p.ended_elsewhere(), p.ended_run, calls,
                  (tmp_path / "r" / "run_state.json").read_bytes())) == typed((
        Raised(RunAlreadyEnded, _ENDED_ELSEWHERE_ABORTED), None, Status.ABORTED, True, False, [("report", "preflight", None)], before))


@pytest.mark.parametrize("found_by", ["claim", "still_open"])
def test_finalize_after_the_stop_signal_on_a_finished_run_whose_rest_cannot_be_parsed_gives_the_run_status(
        tmp_path, lock_holder, found_by):
    """停手信号成立之后（认领被拒，或重试之前的读读到已结束）收尾，记录是 run 级状态已是终态、其余部分解析不了：为说明的完整读回失败，
    再按 run 级状态读一次，抛 RunAlreadyEnded（recorded 为 None，status 是记录里的终态，完整读回的异常仍是起因），说明里给得出记录的
    状态；不做结束写、不生成报告，记录字节不变。"""
    calls, _, _, report = _recording()
    p, _run_store, _rs, meta = _local(tmp_path, ("a",), report_store=report, lock_holder=lock_holder)
    before = _finish_with_a_damaged_rest(tmp_path)
    if found_by == "claim":
        assert p.claim("a", _CLAIMED) is False
    else:
        assert p.still_open() is False
    assert p.ended_elsewhere() is True

    got = outcome(p.finalize, _execution(meta, [], stopped_by="ended-elsewhere"))
    assert typed((got, got.error.recorded, got.error.status, Raised.of(got.error.__cause__), p.ended_run, calls,
                  (tmp_path / "r" / "run_state.json").read_bytes())) == typed((
        Raised(RunAlreadyEnded, _ENDED_ELSEWHERE_ABORTED), None, Status.ABORTED, Raised(ValueError, "job 清单缺失或形态不对"), False,
        [("report", "preflight", None)], before))


def test_finalize_after_the_stop_signal_gives_no_status_when_the_run_status_cannot_be_read_either(tmp_path, lock_holder):
    """停手信号成立之后收尾，完整读回失败（其余部分解析不了），再读 run 级状态时读取本身也失败：仍抛 RunAlreadyEnded，不带状态，起因是
    完整读回的那个异常，不被这次读的异常盖掉。"""
    p, run_store, _rs, meta = _local(tmp_path, ("a",), lock_holder=lock_holder)
    _finish_with_a_damaged_rest(tmp_path)
    assert p.claim("a", _CLAIMED) is False

    def failing_read(run_id):
        raise OSError("读不回运行态")

    run_store.load_run_state_unless_finished = failing_read
    got = outcome(p.finalize, _execution(meta, [], stopped_by="ended-elsewhere"))
    assert typed((got, got.error.recorded, got.error.status, Raised.of(got.error.__cause__))) == typed((
        Raised(RunAlreadyEnded, _ENDED_ELSEWHERE_NO_STATUS), None, None, Raised(ValueError, "job 清单缺失或形态不对")))


def test_still_open_reads_a_finished_run_whose_rest_cannot_be_parsed_as_ended(tmp_path, lock_holder):
    """重试之前的读遇到 run 级状态已是终态、其余部分解析不了的记录：按已被别处结束处理（返回 False、发出停手信号），不当作读写记录
    失败抛出；记录字节不变。"""
    p, _run_store, _rs, _meta_ = _local(tmp_path, lock_holder=lock_holder)
    before = _finish_with_a_damaged_rest(tmp_path)
    assert p.still_open() is False and p.ended_elsewhere() is True
    assert (tmp_path / "r" / "run_state.json").read_bytes() == before


def _scope_id_a_number(d: dict) -> None:
    d["jobs"][0]["scope_id"] = 3


def _claim_count_not_an_integer(d: dict) -> None:
    d["claim_count"] = "many"


# 把未结束的 run 的运行态改成读不出的两种改法，与各自抛出的异常（确切类型与整句）：公共部分读不出（某个 job 的 scope_id 不是字符串），
# 与公共部分读得出、按本格式解析不了（认领计数不是整数，run 级状态照样读得出）
_UNREADABLE_WHILE_UNFINISHED = {
    "common-part-unreadable": (_scope_id_a_number, Raised(CommonPartUnreadable, "job 清单缺失或形态不对")),
    "rest-unreadable": (_claim_count_not_an_integer, Raised(ValueError, "运行态的 claim_count 须为整数")),
}


@pytest.mark.parametrize("damage", list(_UNREADABLE_WHILE_UNFINISHED))
def test_still_open_on_an_unfinished_run_whose_state_cannot_be_read_raises_the_parse_error(tmp_path, lock_holder, damage):
    """run 未结束而运行态读不出（公共部分读不出，或公共部分读得出、其余部分按本格式解析不了）：照常按读不出抛出解析的原异常（确切类型与
    整句），不当作已结束、不返回可以重试，不发停手信号。"""
    import json

    p, _run_store, _rs, _meta_ = _local(tmp_path, lock_holder=lock_holder)
    path = tmp_path / "r" / "run_state.json"
    d = json_doc(path.read_bytes().decode("utf-8"), end="").value
    change, raised = _UNREADABLE_WHILE_UNFINISHED[damage]
    change(d)
    path.write_text(json.dumps(d), encoding="utf-8")
    assert typed((outcome(p.still_open), p.ended_elsewhere())) == typed((raised, False))


@pytest.mark.parametrize("damage", list(_UNREADABLE_WHILE_UNFINISHED))
def test_finalize_end_write_refused_then_an_unfinished_run_that_cannot_be_read_raises_the_parse_error(tmp_path, lock_holder,
                                                                                                    damage):
    """收尾的结束写没有写成（另一方认领的 b 仍在执行，fail-fast 这条来路不结束执行中的 job），随后的重读读到 run 未结束而运行态读不出
    （结束写之后记录被改坏，交错用钩子固定在结束写之后；公共部分读不出，或公共部分读得出、其余部分解析不了）：抛解析的原异常（确切类型
    与整句），不说成仍有执行中的 job（RuntimeError），也不说成已被别处结束；停手信号不成立，本进程也没有使 run 成为终态。"""
    import json

    p, run_store, _rs, meta = _local(tmp_path, ("a", "b"), lock_holder=lock_holder)
    p.on_job_complete(_jr("a", Status.PASSED))
    assert run_store.try_claim_job("r", "b", claimed_at="t1") is True
    path = tmp_path / "r" / "run_state.json"
    real_end_run = run_store.end_run
    change, raised = _UNREADABLE_WHILE_UNFINISHED[damage]

    def end_run(run_id, ending, *, ended_at):
        written = real_end_run(run_id, ending, ended_at=ended_at)
        d = json_doc(path.read_bytes().decode("utf-8"), end="").value
        change(d)
        path.write_text(json.dumps(d), encoding="utf-8")
        return written

    run_store.end_run = end_run
    assert typed((outcome(p.finalize, _execution(meta, [_jr("a")], stopped_by="fail-fast")), p.ended_elsewhere(),
                   p.ended_run)) == typed((raised, False, False))


def test_finalize_after_the_last_terminal_write_ended_the_run_does_not_use_the_stop_source():
    """执行事实带着来路（这里是 fail-fast），而本进程最后一次终态写已使 run 成为终态：收尾不做结束写，run 的状态取读回的运行态，
    结果里没有来路的说明。"""
    meta = _meta("r", ["a"])
    recorded = _state(meta, {"a": Status.ERROR}, status=Status.ERROR)
    calls, run, result, report = _recording(commit=CommitOutcome.ENDED_RUN, recorded=recorded)
    p = RunPersistence("r", run, result, report, clock=lambda: _NOW)
    p.on_job_complete(_jr("a", Status.ERROR))
    finalized = p.finalize(_execution(meta, [_jr("a", Status.ERROR)], stopped_by="fail-fast"))
    # 没有结束写
    ids = _ResultIds()
    assert typed(calls) == [("result", "save_job_result", (ids["a"], "a")),
                            ("run", "commit_job_states", ((_job_state("a", Status.ERROR, result_id=ids["a"]),), _NOW_ISO)),
                            ("run", "load_run_state", None), ("result", "load_job_result", ids["a"]),
                            ("report", "write", (matching("收尾返回的那一份结果", lambda r: r is finalized.result), _NOW_ISO))]
    assert finalized.result.message is None
    assert finalized.result.status == recorded.status == Status.ERROR


# ---- ADR 0054 决策五：已发现 run 被别处结束之后不存明细、不写终态，收尾不写、不生成报告，抛 RunAlreadyEnded ----
def test_stop_signal_stops_saving_details_and_writing_terminal_states():
    """停手信号成立之后（这里是认领被拒）交来的结果不被采用：不存明细、不写终态。"""
    calls, run, result, report = _recording(claim_lands=False)
    p = RunPersistence("r", run, result, report)
    assert p.claim("a", _CLAIMED) is False and p.ended_elsewhere() is True
    p.on_job_complete(_jr("b", Status.ABORTED))
    assert calls == [("run", "try_claim_job", ("a", _CLAIMED_ISO))]


def test_terminal_write_that_finds_the_run_ended_raises_the_stop_signal_and_finalize_raises():
    """终态写报告 run 在这次写之前已是终态（ALREADY_ENDED）：发出停手信号，此后交来的结果不再保存；收尾不做结束写、不生成报告，读回
    一次运行态并抛 RunAlreadyEnded。"""
    meta = _meta("r", ["a", "b"])
    recorded = _state(meta, {"a": Status.ABORTED, "b": Status.SKIPPED}, status=Status.ABORTED)
    calls, run, result, report = _recording(commit=CommitOutcome.ALREADY_ENDED, recorded=recorded)
    p = RunPersistence("r", run, result, report, clock=lambda: _NOW)
    p.on_job_complete(_jr("a"))
    assert p.ended_elsewhere() is True
    p.on_job_complete(_jr("b"))
    got = outcome(p.finalize, _execution(meta, [_jr("a")], stopped_by="fail-fast"))
    ids = _ResultIds()
    assert typed((got, got.error.recorded is recorded, calls)) == (
        Raised(RunAlreadyEnded, _ENDED_ELSEWHERE_ABORTED), True,
        [("result", "save_job_result", (ids["a"], "a")),
         ("run", "commit_job_states", ((_job_state("a", Status.PASSED, result_id=ids["a"]),), _NOW_ISO)),
         ("run", "load_run_state", None)])


@pytest.mark.parametrize("how", ["claim", "still_open", "running_write", "terminal_write"])
def test_the_stop_signal_is_published_inside_the_store_lock(how):
    """得知 run 已被别处结束的那次存储操作与停手信号的发布在落库服务的同一把锁内完成（四条途径都是）：on_job_complete 也在这把锁内
    先看信号、再存明细，所以信号发布之后才取到锁的回调不会再存一份明细。"""
    ended = RunState(run_id="r", status=Status.ABORTED, jobs={"a": JobState(scope_id="a", status=Status.ABORTED)})
    calls, run, result, report = _recording(claim_lands=False, recorded=ended, run_open_at_job_write=False,
                                            commit=CommitOutcome.ALREADY_ENDED)
    p = RunPersistence("r", run, result, report)
    held: list[bool] = []
    publish = p._ended.set

    def recording_publish():
        held.append(p._lock.locked())
        publish()

    p._ended.set = recording_publish
    if how == "claim":
        assert p.claim("a", _CLAIMED) is False
    elif how == "still_open":
        assert p.still_open() is False
    elif how == "running_write":
        p.on_event(_job("a"), ScopeStarted(scope_id="a"))
    else:
        p.on_job_complete(_jr("a"))
    assert held == [True] and p.ended_elsewhere() is True


def test_a_result_handed_over_while_the_claim_is_being_refused_is_not_saved():
    """下一个 job 的认领正被拒（那次认领写还没有返回）时，主线程把上一个 job 的结果交给落库服务：它要等认领那一步连同停手信号的发布
    做完才取到锁，随后看到信号，不存明细、不写终态。"""
    import threading as _th

    calls, run, result, report = _recording(claim_lands=False)
    p = RunPersistence("r", run, result, report)
    handed: list[_th.Thread] = []
    refuse = run.try_claim_job

    def refusing_claim(run_id, scope_id, *, claimed_at=None):
        t = _th.Thread(target=lambda: p.on_job_complete(_jr("a")))
        handed.append(t)
        t.start()
        t.join(0.3)  # 结果在认领写返回之前交来：它应当停在锁上，这里等不到它结束
        return refuse(run_id, scope_id, claimed_at=claimed_at)

    run.try_claim_job = refusing_claim
    assert p.claim("b", _CLAIMED) is False
    handed[0].join(5.0)
    assert not handed[0].is_alive()
    assert calls == [("run", "try_claim_job", ("b", _CLAIMED_ISO))]  # 没有 save_job_result，也没有 commit_job_states


def test_finalize_after_the_stop_signal_still_reports_ended_elsewhere_when_the_run_state_is_gone():
    """停手信号成立之后收尾读回发现运行态不存在：run 已被别处结束这个结论来自之前被拒的那次写，不靠读回，仍抛 RunAlreadyEnded
    （recorded 为 None），调用方走同一个出口。"""
    calls, run, result, report = _recording(claim_lands=False, recorded=None)
    p = RunPersistence("r", run, result, report)
    assert p.claim("a", _CLAIMED) is False
    got = outcome(p.finalize, _execution(_meta("r", ["a"]), [], stopped_by="ended-elsewhere"))
    assert (got, got.error.recorded, got.error.__cause__, calls) == (
        Raised(RunAlreadyEnded, _ENDED_ELSEWHERE_NO_STATUS), None, None,
        [("run", "try_claim_job", ("a", _CLAIMED_ISO)), ("run", "load_run_state", None)])


def test_finalize_after_the_stop_signal_still_reports_ended_elsewhere_when_the_read_back_fails():
    """停手信号成立之后收尾的那次读回本身失败（如云端的读取报错）：仍抛 RunAlreadyEnded，recorded 为 None、读回的异常是它的起因。
    调用方因此走同一个出口（说明、按信号取的退出码），不会因为多出的这次读得到一个未归类的异常。读回失败之后再按 run 级状态读一次，
    这里读到运行态不存在，不带状态。不做结束写、不生成报告。"""
    calls, run, result, report = _recording(claim_lands=False)
    boom = RuntimeError("读取失败")

    def failing_read(run_id):
        calls.append(("run", "load_run_state", None))
        raise boom

    run.load_run_state = failing_read
    p = RunPersistence("r", run, result, report)
    assert p.claim("a", _CLAIMED) is False
    got = outcome(p.finalize, _execution(_meta("r", ["a"]), [], stopped_by="ended-elsewhere"))
    # 没有读到状态：整句里不留一对空括号；没有结束写、报告没有写
    assert (got, got.error.recorded, got.error.run_id, got.error.__cause__ is boom, calls) == (
        Raised(RunAlreadyEnded, _ENDED_ELSEWHERE_NO_STATUS), None, "r", True,
        [("run", "try_claim_job", ("a", _CLAIMED_ISO)), ("run", "load_run_state", None),
         ("run", "load_run_state_unless_finished", None)])


# ---- 决定二：begin 写初始全 pending 态，jobs Map 与 run_meta 对齐 ----
def test_initial_run_state_is_all_pending_with_the_given_start():
    """新 run 的初始运行态（建 run 的各处共用）：run 与各 job 都是 pending、job 的键集与运行定义一致，started_at 照填；结束时刻、
    run 级说明、high_water_mark 与各 job 的会话、认领时刻、点名的标识都缺席，认领计数为 0。"""
    state = initial_run_state(_meta("r", ["a", "b"]), started_at="2030-01-01T08:00:00+00:00")
    assert typed(state) == typed(RunState(
        run_id="r", status=Status.PENDING,
        jobs={"a": JobState(scope_id="a", status=Status.PENDING, session_id=None, claimed_at=None, result_id=None, message=None),
              "b": JobState(scope_id="b", status=Status.PENDING, session_id=None, claimed_at=None, result_id=None, message=None)},
        started_at="2030-01-01T08:00:00+00:00", ended_at=None, high_water_mark=None, message=None, claim_count=0))


def test_begin_writes_all_pending_initial_state():
    calls, run, result, report = _recording()
    p = RunPersistence("r", run, result, report)
    meta = _meta("r", ["a", "b"])
    p.begin(meta, started_at="t0")
    # 先探活，再建 run；create_run 收到的初始运行态：总 pending、各 job pending、key 集与 run_meta 一致，started_at 照填
    initial = RunState(
        run_id="r", status=Status.PENDING,
        jobs={"a": _job_state("a", Status.PENDING), "b": _job_state("b", Status.PENDING)},
        started_at="t0", ended_at=None, high_water_mark=None, message=None, claim_count=0)
    assert typed(calls) == [("run", "preflight", None), ("result", "preflight", None), ("report", "preflight", None),
                            ("run", "create_run", initial)]


@pytest.mark.parametrize("failing", ["run", "result", "report"])
def test_begin_probes_every_store_before_creating_the_run(failing):
    """begin 先探活三个 store（`ports.Preflight`，ADR 0030 决定七），再建 run；任一个探活失败即原样抛出、不建 run。"""
    calls, run, result, report = _recording()
    RunPersistence("r", run, result, report).begin(_meta("r", ["a"]), started_at="t0")
    assert typed(calls) == [
        ("run", "preflight", None), ("result", "preflight", None), ("report", "preflight", None),
        ("run", "create_run", RunState(run_id="r", status=Status.PENDING, jobs={"a": _job_state("a", Status.PENDING)}, started_at="t0",
                                       ended_at=None, high_water_mark=None, message=None, claim_count=0))]

    calls, run, result, report = _recording()

    def down():
        calls.append((failing, "preflight", None))
        raise OSError("探活失败")

    {"run": run, "result": result, "report": report}[failing].preflight = down
    probed = {"run": [("run", "preflight", None)],
              "result": [("run", "preflight", None), ("result", "preflight", None)],
              "report": [("run", "preflight", None), ("result", "preflight", None), ("report", "preflight", None)]}
    assert (outcome(RunPersistence("r", run, result, report).begin, _meta("r", ["a"]), started_at="t0"), calls) == (
        Raised(OSError, "探活失败"), probed[failing])


def test_begin_on_an_existing_run_raises_run_already_exists_and_changes_nothing(tmp_path, lock_holder):
    """对已有的 run 再 begin（真本机 store）：create_run 抛 `RunAlreadyExists`（调用方据此判断「run 已存在」），definition 与运行态
    不变。"""
    from gherkai_core.adapters.result_store.local import LocalResultStore
    from gherkai_core.adapters.run_store.local import LocalRunStore
    from gherkai_core.errors import RunAlreadyExists

    meta = _meta("r", ["a"])
    store = LocalRunStore(tmp_path, lock_holder=lock_holder)
    RunPersistence("r", store, LocalResultStore(tmp_path)).begin(meta, started_at="t0")
    # 建 run 先在存放处根目录下写暂存目录、再改名：根目录的修改时刻随之变，所以根目录只比内容，run 目录连修改时刻一起比
    before = (tree(tmp_path), tree(tmp_path / "r", stat=True))
    got = outcome(RunPersistence("r", store, LocalResultStore(tmp_path)).begin, _meta("r", ["x"]), started_at="t1")
    assert (got, got.error.run_id, (tree(tmp_path), tree(tmp_path / "r", stat=True))) == (
        Raised(RunAlreadyExists, "run r 已存在，不重新建立"), "r", before)


# ---- 决定五 + 0031 决定一：aborted 的 session_id 经实时写路径保留（卖点：有现场可查）----
def test_aborted_job_preserves_session_id_through_realtime_write(tmp_path, lock_holder):
    # 用真 LocalRunStore（非 fake）验真合并语义：RUNNING 阶段刷了血缘，aborted 终态写不应清掉它。
    p, run_store, _, _ = _local(tmp_path, ("s",), lock_holder=lock_holder)
    # ① ScopeStarted 刷 RUNNING + 血缘（worker 线程经 sink 的路径）
    p.on_event(_job("s"), ScopeStarted(scope_id="s", session_id="sess-1"))
    # ② aborted 终态：in-flight 被掐的 jr 带 session_id（schedule 的 result 已从 ScopeStarted 累积，见 _reduce）
    p.on_job_complete(_jr("s", Status.ABORTED, session_id="sess-1"))
    js = run_store.load_run_state("r").jobs["s"]
    assert js.status == Status.ABORTED
    assert js.session_id == "sess-1"  # 血缘保留——有现场可查（ADR 0031 决定一）


def test_aborted_with_none_session_does_not_resurrect_but_documents_edge(tmp_path, lock_holder):
    # 边界（记录现状）：若 aborted 在任何 ScopeStarted 抵达前被掐，jr.session_id=None——终态写按字段合并，给出的会话为空时保留库中的，
    # 库中也没有（血缘从未到达）时就是 None。这是「血缘从未收到」的诚实结果，非 bug（无法保留从未到达的血缘）。
    # 正常 in-flight abort（上一个测试）jr 必带 session_id，不走这条。
    p, run_store, _, _ = _local(tmp_path, ("s",), lock_holder=lock_holder)
    # 没有 ScopeStarted（血缘从未到达）→ 直接 aborted 终态、session_id=None
    p.on_job_complete(_jr("s", Status.ABORTED, session_id=None))
    js = run_store.load_run_state("r").jobs["s"]
    assert js.status == Status.ABORTED and js.session_id is None  # 诚实：从未收到血缘


def test_running_phase_has_no_data_plane_file_until_complete(tmp_path, lock_holder):
    """锁定「两面分离」（ADR 0016「三层切分」）——提交者实测会困惑的点：
    job 处于 RUNNING 时，控制面 run_state.json 显示 running，数据面 jobs/ 下**还没有**这个 job 的明细，运行态里它也不带标识；
    job 完成（on_job_complete）出了判定，才存下一份 `jobs/<标识>.json`，并由终态点名（ADR 0030 决定三「点名」条）：文件名只是标识、
    与 scope_id 无关，读者按运行态里的标识取那一份，不从目录认出 job。RUNNING 的 job 还没判定，故意不写半截。"""
    p, run_store, result_store, _ = _local(tmp_path, ("s",), lock_holder=lock_holder)

    # —— RUNNING 阶段（job 开始运行、尚未完成）——
    p.on_event(_job("s"), ScopeStarted(scope_id="s", session_id="sess-1"))
    # 控制面：run_state 显示 running（进度可见），还没有点名
    js = run_store.load_run_state("r").jobs["s"]
    assert (js.status, js.result_id) == (Status.RUNNING, None)
    # 数据面：还没有明细（RUNNING 的 job 没判定，不写半截）——这正是提交者看到的现象
    assert _job_files(tmp_path) == []

    # —— complete 阶段（on_job_complete 出了判定）——
    p.on_job_complete(_jr("s", Status.PASSED))
    # 控制面：终态写写下终态，并点名存下的那一份
    js = run_store.load_run_state("r").jobs["s"]
    assert js.status == Status.PASSED and js.result_id is not None
    # 数据面：现在才出现一份明细，文件名就是被点名的标识
    assert _job_files(tmp_path) == [f"{js.result_id}.json"]
    assert result_store.load_job_result("r", js.result_id).scope_id == "s"


def test_run_status_follows_the_terminal_writes_and_the_last_one_ends_the_run(tmp_path, lock_holder):
    """前台 run 的 run 级状态由每次 job 状态写按取法随之写下（ADR 0031 决定三；ADR 0034 机制三「run 级状态只进不退」条③）：begin 后为
    pending；第一个 job 的终态写之后为 running（另一个 job 还没结束）；最后一个 job 的终态写使 run 成为终态（error：有 job 出错），结束
    时刻随这次写写下，收尾不再做结束写。RunPersistence 不另记「是否第一次」，推进由 RunStore 的写自身保证。"""
    p, run_store, _, meta = _local(tmp_path, ("a", "b"), lock_holder=lock_holder)
    assert run_store.load_run_state("r").status == Status.PENDING
    p.on_job_complete(_jr("a", Status.ERROR))
    state = run_store.load_run_state("r")
    assert (state.status, state.jobs["a"].status, state.jobs["b"].status) == (Status.RUNNING, Status.ERROR, Status.PENDING)
    p.on_event(_job("b"), ScopeStarted(scope_id="b", session_id="sess-b"))
    p.on_job_complete(_jr("b", Status.PASSED, session_id="sess-b"))
    state = run_store.load_run_state("r")
    assert (state.status, state.ended_at) == (Status.ERROR, _NOW_ISO)
    finalized = p.finalize(_execution(meta, [_jr("a", Status.ERROR), _jr("b")]))
    assert (finalized.result.status, finalized.result.message) == (Status.ERROR, None)


# ---- 会话事件（ADR 0051 决策 4）：session_opened 刷 RUNNING 带代表会话；attempted 不产生带 None 的写入；锁定后不改写 ----
def test_on_event_session_opened_sets_running_and_never_writes_none_session_id():
    from gherkai_core.model import SessionOpened

    calls, run, result, report = _recording()
    p = RunPersistence("r", run, result, report, clock=lambda: _NOW)
    p.on_event(_job("a"), SessionOpened(scope_id="a", name="A", origin="created", session_id="arn:A"))
    p.on_event(_job("a"), SessionOpened(scope_id="a", name="T", origin="attempted"))            # 结果未知的尝试：不写 None
    p.on_event(_job("a"), SessionOpened(scope_id="a", name="B", origin="created", session_id="arn:B"))  # 换台：后到覆盖
    p.on_event(_job("a"), ScopeStarted(scope_id="a", session_id="arn:B"))                        # 锁定
    p.on_event(_job("a"), SessionOpened(scope_id="a", name="C", origin="discovered", session_id="arn:C"))  # 锁定后不改写
    p.on_job_complete(_jr("a", Status.ERROR, session_id=None))                        # 终态写退回已记的代表会话
    ids = _ResultIds()
    running = [("run", "update_job_state", _job_state("a", Status.RUNNING, session_id=sid))
               for sid in ("arn:A", "arn:A", "arn:B", "arn:B", "arn:B")]
    assert typed(calls) == [
        *running, ("result", "save_job_result", (ids["a"], "a")),
        ("run", "commit_job_states", ((_job_state("a", Status.ERROR, session_id="arn:B", result_id=ids["a"]),), _NOW_ISO))]


def test_on_event_only_attempted_sessions_write_nothing():
    from gherkai_core.model import SessionOpened

    calls, run, result, report = _recording()
    p = RunPersistence("r", run, result, report)
    p.on_event(_job("a"), SessionOpened(scope_id="a", name="T", origin="attempted"))
    assert calls == []


# ---- 事件归属由通道决定（ADR 0030 决定一「回调的形态」小节）：on_event 按调度交来的 job 定位，不读事件体里的 scopeId ----
def test_on_event_locates_by_the_given_job_not_by_the_event_scope_id():
    """a 的事件把 scopeId 写成 b：执行中的写写的是 a 的条目、带 a 的会话，不碰 b；之后 b 的终态写不带会话时退回的是 b 自己已记的值
    （没有），不是从 a 的事件记下的 sess-A。"""
    from gherkai_core.model import SessionOpened

    calls, run, result, report = _recording(commit=CommitOutcome.OPEN)
    p = RunPersistence("r", run, result, report, clock=lambda: _NOW)
    p.on_event(_job("a"), SessionOpened(scope_id="b", name="A", origin="created", session_id="sess-A"))
    p.on_event(_job("a"), ScopeStarted(scope_id="b", session_id="sess-A"))
    p.on_job_complete(_jr("b", Status.ERROR))
    ids = _ResultIds()
    assert typed(calls) == [
        *[("run", "update_job_state", _job_state("a", Status.RUNNING, session_id="sess-A"))] * 2,
        ("result", "save_job_result", (ids["b"], "b")),
        ("run", "commit_job_states", ((_job_state("b", Status.ERROR, result_id=ids["b"]),), _NOW_ISO))]


# ---- ADR 0054 决策五：落库服务向调度循环提供认领、重试之前的读与停手信号；认领时刻在此后的写里保留 ----

def test_claim_writes_the_claim_time_and_later_job_writes_keep_it(tmp_path, lock_holder):
    """认领写成：job 置为 running、认领计数加一、认领时刻按记录的写法（UTC 的 ISO 串）落库；此后开始执行与结束两次 job 状态写都带上它
    （执行中的写是整项替换，不带就会被抹掉；终态写按字段合并、以库中的为准），代表会话照常保留。"""
    p, run_store, _, _ = _local(tmp_path, lock_holder=lock_holder)
    assert p.claim("s", _CLAIMED) is True
    state = run_store.load_run_state("r")
    assert (state.status, state.claim_count) == (Status.RUNNING, 1)
    assert (state.jobs["s"].status, state.jobs["s"].claimed_at) == (Status.RUNNING, _CLAIMED_ISO)
    p.on_event(_job("s"), ScopeStarted(scope_id="s", session_id="sess-1"))
    js = run_store.load_run_state("r").jobs["s"]
    assert (js.status, js.session_id, js.claimed_at) == (Status.RUNNING, "sess-1", _CLAIMED_ISO)
    p.on_job_complete(_jr("s", Status.PASSED))
    js = run_store.load_run_state("r").jobs["s"]
    assert (js.status, js.session_id, js.claimed_at) == (Status.PASSED, "sess-1", _CLAIMED_ISO)
    assert p.ended_elsewhere() is False


def test_claim_rejected_after_the_run_ended_elsewhere_raises_the_stop_signal(tmp_path, lock_holder):
    """别处已把 run 结束（这里是处置的结束写，s 被记 skipped）：认领被拒、job 不变（没有认领时刻），停手信号成立。"""
    p, run_store, _, _ = _local(tmp_path, lock_holder=lock_holder)
    assert run_store.end_run("r", RUN_ENDINGS["settle-advancer-exited"], ended_at="t5") is True
    assert p.claim("s", _CLAIMED) is False
    assert p.ended_elsewhere() is True
    js = run_store.load_run_state("r").jobs["s"]
    assert (js.status, js.claimed_at) == (Status.SKIPPED, None)


@pytest.mark.parametrize("write", ["on_event", "on_job_complete"])
def test_job_state_write_that_finds_the_run_ended_raises_the_stop_signal(tmp_path, write, lock_holder):
    """写 job 状态时 RunStore 报告 run 级已是终态（没有写成）：开始执行与结束两处的写都发出停手信号；别处的结束写记下的终态不被改写。
    结束那一处已先存下一份明细（写序是明细在先）：终态写没有写成，这一份没被点名，运行态里这个 job 不带标识。"""
    p, run_store, _, _ = _local(tmp_path, lock_holder=lock_holder)
    assert p.claim("s", _CLAIMED) is True
    settled = RUN_ENDINGS["settle-advancer-exited"]
    assert run_store.end_run("r", settled, ended_at="t5") is True
    assert p.ended_elsewhere() is False  # 只有写或读的时候才发现
    if write == "on_event":
        p.on_event(_job("s"), ScopeStarted(scope_id="s", session_id="sess-1"))
    else:
        p.on_job_complete(_jr("s", Status.PASSED))
    assert p.ended_elsewhere() is True
    state = run_store.load_run_state("r")
    assert (state.status, state.jobs["s"].status, state.jobs["s"].message, state.jobs["s"].result_id) == (
        Status.ABORTED, Status.ABORTED, settled.aborted_message, None)
    assert len(_job_files(tmp_path)) == (1 if write == "on_job_complete" else 0)


def test_still_open_reads_the_run_level_status_and_raises_the_signal_on_terminal(tmp_path, lock_holder):
    """重试之前的读：run 级未结束为 True、不发信号；已是终态为 False 并发出停手信号。"""
    p, run_store, _, _ = _local(tmp_path, lock_holder=lock_holder)
    assert p.still_open() is True and p.ended_elsewhere() is False
    assert run_store.end_run("r", RUN_ENDINGS["settle-advancer-exited"], ended_at="t5") is True
    assert p.still_open() is False and p.ended_elsewhere() is True


def test_still_open_without_a_run_state_is_an_error_not_a_verdict():
    """读回发现运行态不存在（begin 之后不该发生）：抛 FileNotFoundError，按运行期落库失败处理，不当作「run 已结束」。"""
    calls, run, result, report = _recording(recorded=None)
    p = RunPersistence("r", run, result, report)
    assert (outcome(p.still_open), p.ended_elsewhere()) == (
        Raised(FileNotFoundError, "run r 的运行状态不存在，无法确认它是否已结束"), False)


# ---- 没有记录的执行（run --no-report）：在内存里按同一套规则给出 run 的结果 ----
def test_result_without_record_applies_the_terminal_writes_then_the_end_write():
    """判出结果的 job 记终态，余下的 job 按执行事实交来的来路做结束写（skipped 加说明），run 的状态按取法；明细取执行事实里的结果，
    墙钟取执行事实的整体时长。与有记录时两个写入口对运行态的作用相同。"""
    meta = _meta("r", ["a", "b", "c"])
    ending = RUN_ENDINGS["fail-fast"]
    out = result_without_record(_execution(meta, [_jr("a", Status.ERROR), _jr("b")], stopped_by="fail-fast", duration_ms=900.0),
                                ended_at=_NOW_ISO)
    assert (out.status, out.message, out.duration_ms) == (Status.ERROR, ending.run_message, 900.0)
    assert [(o.scope_id, o.status, o.state.message, o.detail is not None) for o in out.jobs] == [
        ("a", Status.ERROR, None, True), ("b", Status.PASSED, None, True), ("c", Status.SKIPPED, ending.skipped_message, False)]
    assert out.state.ended_at == _NOW_ISO


# ---- 经 schedule 走完整的前台路径 ----

def test_deadline_finalize_ends_unstarted_jobs_by_the_end_write(tmp_path, lock_holder):
    """经 schedule 的前台执行越过停止启动的时刻（真 LocalRunStore）：已执行的 job 落判定明细并保留认领时刻；没有启动的 job 不落判定
    明细、不认领，收尾的到期结束写把它记 skipped 并带到期的说明，run 按取法记 aborted、run 级说明是「已超过允许运行的时间」。写的次序：
    判定明细先于终态写，没有启动的 job 由结束写结束。"""
    from datetime import timedelta

    from gherkai_core.model import ScenarioDone, ScenarioStarted, ScopeDone
    from gherkai_core.schedule import ScheduleOpts, schedule
    from tests.fake_engine import CollectSink, FakeEngine, FakeResolver

    t = {"s": 0.0}
    base = datetime(2030, 1, 1, tzinfo=timezone.utc)
    p, run_store, result_store, _ = _local(tmp_path, ("a", "b"), lock_holder=lock_holder)
    meta = RunMeta(run_id="r", created_at="t0", jobs=_meta("r", ["a", "b"]).jobs,
                   deadline_at=(base + timedelta(seconds=1000)).isoformat(), worker_protocol_version=WORKER_PROTOCOL_VERSION)

    class _Sink(CollectSink):  # a 的内容一完整，墙钟就越过停止启动的时刻（期限减 60 秒）
        def __call__(self, job, event) -> None:
            super().__call__(job, event)
            if isinstance(event, ScopeDone):
                t["s"] = 950.0

    def events(sid):
        return [ScopeStarted(scope_id=sid, session_id=f"sess-{sid}"), ScenarioStarted(scenario_id=f"{sid}:0"),
                ScenarioDone(scenario_id=f"{sid}:0", status=Status.PASSED), ScopeDone(scope_id=sid)]

    engine = FakeEngine({"a": events("a"), "b": events("b")})
    ex = schedule(meta, FakeResolver(engine), _Sink(),
                  opts=ScheduleOpts(max_concurrency=1, wall_clock=lambda: base + timedelta(seconds=t["s"]), record=p),
                  on_job_complete=p.on_job_complete, on_event=p.on_event)
    assert ex.stopped_by == "deadline"
    finalized = p.finalize(ex)
    ending = RUN_ENDINGS["deadline"]
    state = run_store.load_run_state("r")
    assert (state.status, state.message, state.ended_at, state.claim_count) == (Status.ABORTED, ending.run_message, _NOW_ISO, 1)
    assert (state.jobs["a"].status, state.jobs["a"].claimed_at) == (Status.PASSED, "2030-01-01T00:00:00+00:00")
    assert (state.jobs["b"].status, state.jobs["b"].message, state.jobs["b"].claimed_at, state.jobs["b"].result_id) == (
        Status.SKIPPED, ending.skipped_message, None, None)
    assert _job_files(tmp_path) == [f"{state.jobs['a'].result_id}.json"]
    assert result_store.load_job_result("r", state.jobs["a"].result_id).scope_id == "a"
    assert "b" not in engine.run_count
    assert (finalized.result.status, [jr.scope_id for jr in finalized.result.details]) == (Status.ABORTED, ["a"])


def test_found_ended_during_execution_stores_nothing_more_and_finalize_raises():
    """写 job 状态时得知 run 级已结束（执行中的写没有写成）：此后这个 job 的结果不被采用——不存明细、不写终态；收尾不做结束写、不生成
    报告，读回记录、抛 RunAlreadyEnded。全部 job 都通过也不改变这一点：结果不写进记录。"""
    from gherkai_core.model import ScenarioDone, ScenarioStarted, ScopeDone
    from gherkai_core.schedule import ScheduleOpts, schedule
    from tests.fake_engine import CollectSink, FakeEngine, FakeResolver

    meta = _meta("r", ["a"])
    recorded = _state(meta, {"a": Status.ABORTED}, status=Status.ABORTED)
    calls, run, result, report = _recording(run_open_at_job_write=False, recorded=recorded)  # 每次执行中的写都报告 run 级已结束
    p = RunPersistence("r", run, result, report)
    engine = FakeEngine({"a": [ScopeStarted(scope_id="a"), ScenarioStarted(scenario_id="a:0"),
                               ScenarioDone(scenario_id="a:0", status=Status.PASSED), ScopeDone(scope_id="a")]})
    ex = schedule(meta, FakeResolver(engine), CollectSink(),
                  opts=ScheduleOpts(max_concurrency=1, wall_clock=lambda: _CLAIMED, record=p),
                  on_job_complete=p.on_job_complete, on_event=p.on_event)
    assert [jr.status for jr in ex.results] == [Status.PASSED] and p.ended_elsewhere() is True
    got = outcome(p.finalize, ex)
    # 执行中的写是整项替换：带上认领时刻，不然会把它抹掉
    assert typed((got, got.error.recorded is recorded, calls)) == (
        Raised(RunAlreadyEnded, _ENDED_ELSEWHERE_ABORTED), True,
        [("run", "try_claim_job", ("a", _CLAIMED_ISO)),
         ("run", "update_job_state", _job_state("a", Status.RUNNING, claimed_at=_CLAIMED_ISO)), ("run", "load_run_state", None)])


# ---- 前台实时落库的事件归属（ADR 0030 决定一「回调的形态」小节；ADR 0024「字段语义」节 scopeId 条）----

def _foreground_two_jobs(tmp_path, lock_holder, behaviors, *, max_concurrency, after_event=None):
    """经 schedule 走前台路径（真 LocalRunStore 与 LocalResultStore，报告用记录调用的替身）执行 a、b 两个 job，另记下每一次执行中的写。
    调度循环的墙钟固定为 _CLAIMED（各 job 的认领时刻）。after_event(job, event) 在落库服务处理完一条事件之后调用，供用例安排两个 worker
    的先后。"""
    from gherkai_core.schedule import ScheduleOpts, schedule
    from tests.fake_engine import CollectSink, FakeEngine, FakeResolver

    _, _, _, report = _recording()
    p, run_store, result_store, meta = _local(tmp_path, ("a", "b"), report_store=report, lock_holder=lock_holder)
    writes: list[JobState] = []
    real_update = run_store.update_job_state

    def spy(run_id, job_state):
        writes.append(job_state)
        return real_update(run_id, job_state)

    run_store.update_job_state = spy

    def on_event(job, event):
        p.on_event(job, event)
        if after_event is not None:
            after_event(job, event)

    ex = schedule(meta, FakeResolver(FakeEngine(behaviors)), CollectSink(),
                  opts=ScheduleOpts(max_concurrency=max_concurrency, wall_clock=lambda: _CLAIMED, record=p),
                  on_job_complete=p.on_job_complete, on_event=on_event)
    return p, run_store, result_store, ex, writes


def _terminal_and_detail(run_store, result_store, scope_id):
    """运行态里这个 job 的（状态, 会话）与点名的那份明细的（scope_id, 状态, 归因, 会话）。"""
    js = run_store.load_run_state("r").jobs[scope_id]
    detail = result_store.load_job_result("r", js.result_id)
    return (js.status, js.session_id), (detail.scope_id, detail.status, detail.error_type, detail.session_id)


def test_foreground_event_naming_an_unclaimed_job_does_not_touch_it(tmp_path, lock_holder):
    """并发 1：a 的 session_opened、scope_started 与 session_closed 把 scopeId 写成还没有认领的 b。执行中的写只写 a 的条目，带 a 的会话与
    认领时刻；b 照常认领与执行，两个 job 都 passed，收尾写成、不抛 RunAlreadyEnded，生成报告。终态与点名的明细里 a 的会话是 sess-A，b
    没有会话。按事件体定位时，b 在认领之前就被写成执行中、认领被拒，run 以「已被记为已结束」收尾，没有报告。"""
    from gherkai_core.model import ScenarioDone, ScenarioStarted, ScopeDone, SessionClosed, SessionOpened

    a_events = [SessionOpened(scope_id="b", name="A", origin="created", session_id="sess-A"),
                ScopeStarted(scope_id="b", session_id="sess-A"), ScenarioStarted(scenario_id="a:0"),
                ScenarioDone(scenario_id="a:0", status=Status.PASSED),
                SessionClosed(scope_id="b", name="A", session_id="sess-A", release="confirmed"), ScopeDone(scope_id="a")]
    b_events = [ScopeStarted(scope_id="b"), ScenarioStarted(scenario_id="b:0"), ScenarioDone(scenario_id="b:0", status=Status.PASSED),
                ScopeDone(scope_id="b")]
    p, run_store, result_store, ex, writes = _foreground_two_jobs(tmp_path, lock_holder, {"a": a_events, "b": b_events},
                                                                 max_concurrency=1)
    finalized = p.finalize(ex)
    state = run_store.load_run_state("r")
    assert (state.jobs["a"].claimed_at, state.jobs["b"].claimed_at, state.claim_count) == (_CLAIMED_ISO, _CLAIMED_ISO, 2)
    assert typed(writes) == [_job_state("a", Status.RUNNING, session_id="sess-A", claimed_at=_CLAIMED_ISO)] * 2 + [
        _job_state("b", Status.RUNNING, claimed_at=_CLAIMED_ISO)]
    assert _terminal_and_detail(run_store, result_store, "a") == ((Status.PASSED, "sess-A"), ("a", Status.PASSED, None, "sess-A"))
    assert _terminal_and_detail(run_store, result_store, "b") == ((Status.PASSED, None), ("b", Status.PASSED, None, None))
    assert (state.status, finalized.result.status, finalized.report_index) == (Status.PASSED, Status.PASSED, "file:///fake/r/index.html")


def test_foreground_event_naming_a_job_rejected_before_execution_leaves_its_session_empty(tmp_path, lock_holder):
    """并发 2：a 的 scope_started 把 scopeId 写成 b，b 在执行前被拒、没有会话（scope_done 的 scopeId 是兜底写的 unknown）。执行中的写只有
    a 的那一次；判定照常（a passed，b error 加 precheck_failed），b 的终态与点名的明细都没有会话。按事件体定位时，a 的会话被记在 b 名下，
    b 的终态写在会话为空时退回它，运行态显示 sess-A，而 b 的明细里会话为空。"""
    import threading

    from gherkai_core.model import ScenarioDone, ScenarioStarted, ScopeDone, SessionClosed

    a_written = threading.Event()

    def after_event(job, event):
        if isinstance(event, ScopeStarted):
            a_written.set()

    def b_gen(job):
        assert a_written.wait(5.0)  # b 的结果在 a 的那次执行中的写之后才交出
        yield ScopeDone(scope_id="unknown", status=Status.ERROR, error_type="precheck_failed", message="输入不合要求")

    a_events = [ScopeStarted(scope_id="b", session_id="sess-A"), ScenarioStarted(scenario_id="a:0"),
                ScenarioDone(scenario_id="a:0", status=Status.PASSED),
                SessionClosed(scope_id="b", name="A", session_id="sess-A", release="confirmed"), ScopeDone(scope_id="a")]
    p, run_store, result_store, ex, writes = _foreground_two_jobs(tmp_path, lock_holder, {"a": a_events, "b": b_gen},
                                                                 max_concurrency=2, after_event=after_event)
    finalized = p.finalize(ex)
    state = run_store.load_run_state("r")
    assert typed(writes) == [_job_state("a", Status.RUNNING, session_id="sess-A", claimed_at=_CLAIMED_ISO)]
    assert _terminal_and_detail(run_store, result_store, "a") == ((Status.PASSED, "sess-A"), ("a", Status.PASSED, None, "sess-A"))
    assert _terminal_and_detail(run_store, result_store, "b") == ((Status.ERROR, None), ("b", Status.ERROR, "precheck_failed", None))
    assert (state.status, finalized.result.status, finalized.report_index) == (Status.ERROR, Status.ERROR, "file:///fake/r/index.html")
