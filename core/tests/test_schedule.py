"""schedule 模块测试（ADR 0026）：并发归约 + 失败隔离 + fail-fast + 超时 + 优雅停 + 运行期限与这次 run 的记录（ADR 0054）。

用内存假 Engine（不起子进程）+ 假时间（不真等），验证 schedule 逻辑。job 的截止时刻按墙钟比较、排空与时长按单调时钟计，测超时的用例
用 `_FakeTime` 同时注入两者，在确定的时点推进时间（事件触发、钩子或每读前进），不数时钟被读了几次。

schedule 返回执行事实（`Execution`：判出结果的 job、余下的 job 不再启动的来源、墙钟时长），不给 run 的状态。断言 run 级状态、说明、
合计与没有启动的 job 记成什么的用例经 `_summary`：没有记录的执行按同一套规则在内存里给出的 run 结果（`run --no-report` 同一条路径）。
"""
from __future__ import annotations

import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from gherkai_core.errors import EventLineUnparseable, EventRecordWriteFailed, WorkerExitError
from gherkai_core.model import (
    RunMeta,
    Cost,
    DeviceFarmRequest,
    Job,
    JobResult,
    ReportRef,
    ResourceUri,
    Scenario,
    ScenarioDone,
    ScenarioResult,
    ScenarioStarted,
    ScopeDone,
    ScopeStarted,
    SessionClosed,
    SessionOpened,
    SessionRecord,
    Status,
    Step,
    StepDone,
    StepResult,
    StepStarted,
    Target,
    Votes,
)
from gherkai_core.model import RunResult
from gherkai_core.persist import result_without_record
from gherkai_core.project import TRUNCATION_CHECK_HINT
from gherkai_core.run_status import RUN_ENDINGS
from gherkai_core.schedule import Execution, ScheduleOpts, schedule
from gherkai_core.wire import WORKER_PROTOCOL_VERSION
from tests.fake_engine import FAR_DEADLINE, CollectSink, FakeEngine, FakeResolver, scope_done_processed

# 整份出口的共用辅助在 cli/tests（与 _doc_rules.py 同样经 sys.path 复用）
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli" / "tests"))
from _exits import Raised, matching, outcome, typed  # noqa: E402


class _IncClock:
    """确定性递增时钟：每次调用 +step（默认 1.0）。用于精确测时长。"""

    def __init__(self, step: float = 1.0) -> None:
        self.t = 0.0
        self.step = step

    def __call__(self) -> float:
        self.t += self.step
        return self.t


_T0 = datetime(2030, 1, 1, tzinfo=timezone.utc)  # 假墙钟的零点（远早于 FAR_DEADLINE）


def _summary(ex: Execution) -> RunResult:
    """没有记录的执行在内存里按同一套规则给出的 run 结果：判出结果的 job 记终态，余下的 job 按 ex.stopped_by 这条来路的结束写结束。"""
    return result_without_record(ex, ended_at=_T0.isoformat())


def _outcome(ex: Execution, scope_id: str):
    """run 结果里某个 job 的那一项（状态取运行态，有判定明细的另带明细）。"""
    return next(o for o in _summary(ex).jobs if o.scope_id == scope_id)


class _FakeTime:
    """一份假时间、两个读法：mono() 注入 ScheduleOpts.clock，每读一次前进 step 秒；wall() 注入 ScheduleOpts.wall_clock，读同一份时间、
    不前进。jump(s) 让时间立即前进 s 秒；n 是单调时钟被读的次数。用 opts(...) 构造同时注入两个时钟的 ScheduleOpts。"""

    def __init__(self, step: float = 0.001) -> None:
        self.t = 0.0
        self.step = step
        self.n = 0

    def mono(self) -> float:
        self.n += 1
        self.t += self.step
        return self.t

    def wall(self) -> datetime:
        return _T0 + timedelta(seconds=self.t)

    def jump(self, seconds: float) -> None:
        self.t += seconds

    def at(self, seconds: float) -> str:
        """假墙钟零点之后 seconds 秒的时刻（记录里的写法），用来给 RunMeta 一个贴近假时间的期限。"""
        return (_T0 + timedelta(seconds=seconds)).isoformat()

    def opts(self, **kw) -> ScheduleOpts:
        return ScheduleOpts(clock=self.mono, wall_clock=self.wall, **kw)


class _JumpSink(CollectSink):
    """sink 见到 trigger 类型的事件时让假时间前进 seconds 秒：sink 在 worker 的事件循环里、这条事件的检查之后被调，所以下一次检查
    （下一条事件或心跳）看到的是越过截止时刻的时间。触发点按事件认，不按时钟被读的次数推算。"""

    def __init__(self, time: _FakeTime, trigger: type, seconds: float = 1000.0):
        super().__init__()
        self.time, self.trigger, self.seconds = time, trigger, seconds
        self.fired = False

    def __call__(self, job, event) -> None:
        super().__call__(job, event)
        if isinstance(event, self.trigger) and not self.fired:
            self.fired = True
            self.time.jump(self.seconds)


def _job(scope_id: str, engine: str = "midscene", n_scenarios: int = 1, timeout_s: float = 7200.0,
         device: str = "desktop") -> Job:
    scenarios = tuple(
        Scenario(id=f"{scope_id}:{i}", name=f"sc{i}", steps=(Step(0, "When", "做事"),))
        for i in range(n_scenarios)
    )
    # 设备目标带完整的设备请求（与 definition 的结构校验一致）；缺省是桌面网页
    target = {} if device == "desktop" else dict(target=Target(device=device, ui_kind="web"),
                                                 device_request=DeviceFarmRequest(project_arn="arn:p", os_version="15", billing_method="METERED"))
    return Job(scope_id=scope_id, scope_name=scope_id, engine=engine, scenarios=scenarios, timeout_s=timeout_s, **target)


def _rm(jobs: list[Job], run_id: str = "test-run") -> RunMeta:
    """测试用：把 Job[] 包成 RunMeta（definition）喂 schedule（ADR 0016）。"""
    return RunMeta(run_id=run_id, created_at="", jobs=tuple(jobs), deadline_at=FAR_DEADLINE,
                   worker_protocol_version=WORKER_PROTOCOL_VERSION)


def _passing_events(scope_id: str, scenario_id: str) -> list:
    # 末尾必带 scope_done——真实 worker 契约（ADR 0024）：正常完成必发；EOF 落归约终态以它为前提（0026）。各事件的字段按关键字列全：
    # 进度显示原样转交 worker 的事件，用例也拿它们当期望
    return [
        ScenarioStarted(scenario_id=scenario_id, type="scenario_started"),
        StepDone(scenario_id=scenario_id, step_index=0, status=Status.PASSED, votes=Votes(yes=3, total=3), cost=None, error_type=None,
                 message=None, report_refs=(), type="step_done"),
        ScenarioDone(scenario_id=scenario_id, status=Status.PASSED, report_refs=(), type="scenario_done"),
        ScopeDone(scope_id=scope_id, session_id=None, report_refs=(), status=None, error_type=None, message=None, type="scope_done"),
    ]


def _events_by_job(sink: CollectSink) -> dict[str, list]:
    """进度显示收到的全部事件，按 job 分组、各组保持先后。不同 job 的事件之间的先后随线程调度变，不在比较之内。"""
    grouped: dict[str, list] = {}
    for scope_id, event in sink.pairs:
        grouped.setdefault(scope_id, []).append(event)
    return grouped


def _a_prefix_of(events: list):
    """期望里按要素比的一组事件：恰是 events 的一段非空前缀。被停下的 worker 交出几条事件随线程调度变，用例固定不了。"""
    return matching(f"<以 {events[0]!r} 开头、至多 {len(events)} 条的那一份清单的非空前缀>",
                    lambda got: type(got) is list and 1 <= len(got) <= len(events) and got == events[:len(got)])


def _failing_events(scope_id: str, scenario_id: str) -> list:
    return [
        ScenarioStarted(scenario_id=scenario_id),
        StepDone(scenario_id=scenario_id, step_index=0, status=Status.FAILED, votes=Votes(1, 3),
                 error_type="assertion_failed", message="没过多数票"),
        ScenarioDone(scenario_id=scenario_id, status=Status.FAILED),
        ScopeDone(scope_id=scope_id),
    ]


# ---- 正常归约：全 passed → RunResult passed ----
def test_all_pass():
    jobs = [_job("a"), _job("b")]
    engine = FakeEngine({
        "a": _passing_events("a", "a:0"),
        "b": _passing_events("b", "b:0"),
    })
    sink = CollectSink()
    result = schedule(_rm(jobs), FakeResolver(engine), sink)
    assert _summary(result).status == Status.PASSED
    assert len(result.results) == 2
    assert all(jr.status == Status.PASSED for jr in result.results)
    # sink 收到所有事件（2 job × 4 事件，含 scope_done）
    assert len(sink.events) == 8


# ---- 断言失败 → RunResult failed（区别于 error）----
def test_assertion_failed_is_failed_not_error():
    jobs = [_job("a")]
    engine = FakeEngine({"a": _failing_events("a", "a:0")})
    result = schedule(_rm(jobs), FakeResolver(engine), CollectSink())
    assert _summary(result).status == Status.FAILED
    assert result.results[0].status == Status.FAILED
    assert result.results[0].scenarios[0].status == Status.FAILED


# ---- 失败隔离（默认）：一个 job 崩(error)，其余照常运行 ----
def test_failure_isolation_default():
    jobs = [_job("crash"), _job("ok")]
    engine = FakeEngine(
        behaviors={
            "crash": _passing_events("crash", "crash:0"),
            "ok": _passing_events("ok", "ok:0"),
        },
        crash_after={"crash": 1},  # crash job 在第 1 个事件后崩
    )
    result = schedule(_rm(jobs), FakeResolver(engine), CollectSink())
    # 默认隔离：crash → error，ok 照样 passed
    crash_jr = next(jr for jr in result.results if jr.scope_id == "crash")
    ok_jr = next(jr for jr in result.results if jr.scope_id == "ok")
    assert crash_jr.status == Status.ERROR
    assert crash_jr.error_type == "engine_error"
    assert ok_jr.status == Status.PASSED  # 未受牵连
    assert _summary(result).status == Status.ERROR  # 总状态：有 error


# ---- fail-fast：一个 job 崩 → run 判 ERROR（中止生效）----
# 注：fail-fast 对「在运行的其余 worker」是协作式中止，多 worker 的精确结局依赖线程时序
# （slow 可能已完成/被拦在启动前/运行到一半被 stop——都合法），故此处只断言确定性保证：
# run 判 ERROR + crash 一定 error。stop() 的调用路径由 test_timeout_with_fake_clock 确定性覆盖。
def test_fail_fast_batch_errors():
    def long_stream(scenario_id):
        evs = [ScenarioStarted(scenario_id=scenario_id)]
        for i in range(50):
            evs.append(StepDone(scenario_id=scenario_id, step_index=i, status=Status.PASSED, votes=Votes(3, 3)))
        evs.append(ScenarioDone(scenario_id=scenario_id, status=Status.PASSED))
        evs.append(ScopeDone(scope_id=scenario_id.split(":")[0]))  # 完整运行结束必带（内容完整前置，0026）
        return evs

    jobs = [_job("crash"), _job("slow")]
    engine = FakeEngine(
        behaviors={
            "crash": _passing_events("crash", "crash:0"),
            "slow": long_stream("slow:0"),
        },
        crash_after={"crash": 0},  # crash 立刻崩
    )
    result = schedule(
        _rm(jobs), FakeResolver(engine), CollectSink(),
        opts=ScheduleOpts(max_concurrency=2, fail_fast=True),
    )
    assert _summary(result).status == Status.ERROR  # 确定性：run 判错
    crash_jr = next(jr for jr in result.results if jr.scope_id == "crash")
    assert crash_jr.status == Status.ERROR
    # 被牵连的 slow：协作式中止下结局依时序（已完成 passed / 运行到一半 aborted / 排队没起、由结束写记 skipped 都合法），
    # 但**绝不该是 error**——被牵连中止不是自身故障（ADR 0031；精确的 skipped/aborted 复现见 test_lifecycle_states）。
    # 注：PASSED 只在「见到 scope_done（真正完成）」时可达——运行到一半被掐、流 EOF 无 scope_done 必 ABORTED
    # （内容完整前置，0026），此断言不再可能掩盖「部分完成聚合成 PASSED」的假绿。
    slow = _outcome(result, "slow")
    assert slow.status in (Status.PASSED, Status.ABORTED, Status.SKIPPED)
    if slow.detail is None:  # 没有启动：不在执行事实里，来路是 fail-fast
        assert slow.status == Status.SKIPPED and result.stopped_by == "fail-fast"


# ---- fail-fast 关闭（默认隔离）对照：crash 崩但 slow 运行结束 → ERROR 但 slow passed ----
def test_no_fail_fast_lets_others_finish():
    jobs = [_job("crash"), _job("ok")]
    engine = FakeEngine(
        behaviors={
            "crash": _passing_events("crash", "crash:0"),
            "ok": _passing_events("ok", "ok:0"),
        },
        crash_after={"crash": 0},
    )
    result = schedule(_rm(jobs), FakeResolver(engine), CollectSink(), opts=ScheduleOpts(fail_fast=False))
    ok_jr = next(jr for jr in result.results if jr.scope_id == "ok")
    assert ok_jr.status == Status.PASSED  # 隔离：ok 运行结束


# ---- 超时（fake clock）：job 运行太久 → stop + error:timeout ----
def test_timeout_with_fake_clock():
    # 假时间：单调时钟每被读一次前进 10 秒（每个事件的时长归约读一次），job 预算 5 秒 → 第一个事件处理完之后的那次事件间检查就超时
    ft = _FakeTime(step=10.0)

    # 慢流：多个事件，每个事件推进一次时间
    long_events = [ScenarioStarted(scenario_id="slow:0")]
    for i in range(5):
        long_events.append(StepDone(scenario_id="slow:0", step_index=i, status=Status.PASSED, votes=Votes(3, 3)))
    long_events.append(ScenarioDone(scenario_id="slow:0", status=Status.PASSED))

    jobs = [_job("slow", timeout_s=5.0)]
    engine = FakeEngine({"slow": long_events})
    result = schedule(
        _rm(jobs), FakeResolver(engine), CollectSink(),
        opts=ft.opts(grace_period_s=2.0),
    )
    assert _summary(result).status == Status.ERROR
    assert result.results[0].error_type == "timeout"
    assert result.results[0].message == "job 超时（预算 5s，已中止）"  # 被自己的预算截断：原有的超时说明
    # 超时后 stop 被调，且传了 grace_period
    assert engine.handles["slow"].stopped
    assert engine.handles["slow"].stop_grace == 2.0


# ---- 起 worker 失败（engine resolver/run_scope 抛异常）→ job error，不拖垮 ----
def test_engine_start_failure():
    class BoomEngine:
        def run_scope(self, job):
            raise RuntimeError("spawn 失败")

    jobs = [_job("a"), _job("b")]
    # a 用 boom，b 正常 —— 但 FakeResolver 只给一个 engine，这里换个 resolver
    boom = BoomEngine()
    good = FakeEngine({"b": _passing_events("b", "b:0")})

    def resolver(name):
        return boom if name == "boom_engine" else good

    jobs = [_job("a", engine="boom_engine"), _job("b", engine="good")]
    result = schedule(_rm(jobs), resolver, CollectSink())
    a_jr = next(jr for jr in result.results if jr.scope_id == "a")
    b_jr = next(jr for jr in result.results if jr.scope_id == "b")
    assert a_jr.status == Status.ERROR
    assert "起 worker 失败" in a_jr.message
    assert b_jr.status == Status.PASSED  # 隔离：b 不受 a 影响


# ---- 输出顺序与输入 jobs 顺序一致（即便完成序不同）----
def test_output_order_stable():
    jobs = [_job("z"), _job("a"), _job("m")]
    engine = FakeEngine({
        "z": _passing_events("z", "z:0"),
        "a": _passing_events("a", "a:0"),
        "m": _passing_events("m", "m:0"),
    })
    result = schedule(_rm(jobs), FakeResolver(engine), CollectSink())
    assert [jr.scope_id for jr in result.results] == ["z", "a", "m"]


# ---- cost 归约：core 只各自合计 engine 报的原生量（tokens / time_worked_s），不算美元 ----
def _events_with_time(scenario_id: str, step_times: list[float]) -> list:
    """Nova 形态：每 step 报原生量 time_worked_s。"""
    evs = [ScenarioStarted(scenario_id=scenario_id)]
    for i, t in enumerate(step_times):
        evs.append(StepDone(
            scenario_id=scenario_id, step_index=i, status=Status.PASSED,
            cost=Cost(time_worked_s=t),
        ))
    evs.append(ScenarioDone(scenario_id=scenario_id, status=Status.PASSED))
    return evs


def _events_with_tokens(scenario_id: str, step_tokens: list[int]) -> list:
    """Midscene 形态：每 step 报原生量 tokens。"""
    evs = [ScenarioStarted(scenario_id=scenario_id)]
    for i, t in enumerate(step_tokens):
        evs.append(StepDone(
            scenario_id=scenario_id, step_index=i, status=Status.PASSED,
            cost=Cost(tokens=t),
        ))
    evs.append(ScenarioDone(scenario_id=scenario_id, status=Status.PASSED))
    return evs


def test_time_worked_aggregation_step_to_job_to_run():
    # Nova 形态：time_worked_s 累加 step→scope→run
    engine = FakeEngine({
        "a": _events_with_time("a:0", [9.0, 3.0]),   # scope a 合计 12.0s
        "b": _events_with_time("b:0", [5.0]),         # scope b 合计 5.0s
    })
    result = schedule(_rm([_job("a"), _job("b")]), FakeResolver(engine), CollectSink())
    a_jr = next(jr for jr in result.results if jr.scope_id == "a")
    b_jr = next(jr for jr in result.results if jr.scope_id == "b")
    assert abs(a_jr.total_time_worked_s - 12.0) < 1e-9
    assert abs(b_jr.total_time_worked_s - 5.0) < 1e-9
    assert abs(_summary(result).total_time_worked_s - 17.0) < 1e-9  # run 级跨 scope 合计
    assert _summary(result).total_tokens is None  # Nova 引擎不报 token


def test_token_aggregation():
    # Midscene 形态：tokens 累加
    engine = FakeEngine({"m": _events_with_tokens("m:0", [1000, 500])})
    result = schedule(_rm([_job("m")]), FakeResolver(engine), CollectSink())
    m_jr = result.results[0]
    assert m_jr.total_tokens == 1500
    assert m_jr.total_time_worked_s is None  # Midscene 不报时长
    assert _summary(result).total_tokens == 1500
    assert _summary(result).total_time_worked_s is None


def test_cost_none_when_no_cost_data():
    # 无 cost 的事件流 → 两个原生量合计都保持 None（不假装 0）
    engine = FakeEngine({"a": _passing_events("a", "a:0")})
    result = schedule(_rm([_job("a")]), FakeResolver(engine), CollectSink())
    assert result.results[0].total_tokens is None
    assert result.results[0].total_time_worked_s is None
    assert _summary(result).total_tokens is None
    assert _summary(result).total_time_worked_s is None


def test_mixed_legs_each_native_metric_aggregated_separately():
    # 混引擎：nova 报 time_worked_s、midscene 报 tokens → 各自合计、互不污染、都不丢
    engine = FakeEngine({
        "nova": _events_with_time("nova:0", [9.0]),
        "mid": _events_with_tokens("mid:0", [2000]),
    })
    result = schedule(_rm([_job("nova"), _job("mid")]), FakeResolver(engine), CollectSink())
    nova_jr = next(jr for jr in result.results if jr.scope_id == "nova")
    mid_jr = next(jr for jr in result.results if jr.scope_id == "mid")
    assert abs(nova_jr.total_time_worked_s - 9.0) < 1e-9 and nova_jr.total_tokens is None
    assert mid_jr.total_tokens == 2000 and mid_jr.total_time_worked_s is None
    # run 级：两个原生量各自合计，都不被静默漏掉
    assert abs(_summary(result).total_time_worked_s - 9.0) < 1e-9
    assert _summary(result).total_tokens == 2000


def test_failed_and_error_steps_cost_still_aggregated():
    # 失败/出错的 step 也真实产生了费用（act/投票照样消耗时长 token）→ cost 仍累加，不漏报成本。
    events = [
        ScenarioStarted(scenario_id="x:0"),
        # 失败的 AI 断言步带 cost
        StepDone(scenario_id="x:0", step_index=0, status=Status.FAILED,
                 votes=Votes(1, 3), error_type="assertion_failed", cost=Cost(tokens=1200)),
        # 出错的 step 带 cost
        StepDone(scenario_id="x:0", step_index=1, status=Status.ERROR,
                 error_type="engine_error", cost=Cost(tokens=800)),
        ScenarioDone(scenario_id="x:0", status=Status.ERROR),
    ]
    engine = FakeEngine({"x": events})
    result = schedule(_rm([_job("x")]), FakeResolver(engine), CollectSink())
    jr = result.results[0]
    assert jr.status == Status.ERROR        # 状态如实反映失败
    assert jr.total_tokens == 2000          # 但失败步消耗的 token 仍计入（1200+800）
    assert _summary(result).total_tokens == 2000


# ---- 并发上限：max_concurrency=1 → 串行，仍全部运行完成 ----
def test_serial_concurrency_one():
    jobs = [_job(f"j{i}") for i in range(5)]
    engine = FakeEngine({f"j{i}": _passing_events(f"j{i}", f"j{i}:0") for i in range(5)})
    result = schedule(_rm(jobs), FakeResolver(engine), CollectSink(), opts=ScheduleOpts(max_concurrency=1))
    assert _summary(result).status == Status.PASSED
    assert len(result.results) == 5


# ---- 三级执行时长：core 基于 started/done 事件到达时间戳算（ADR 0024）----
def _full_timed_events(scope_id: str, scenario_id: str, n_steps: int = 2) -> list:
    """完整 started/done 三级配对事件流（含 scope/step started）。"""
    evs: list = [ScopeStarted(scope_id=scope_id), ScenarioStarted(scenario_id=scenario_id)]
    for i in range(n_steps):
        evs.append(StepStarted(scenario_id=scenario_id, step_index=i))
        evs.append(StepDone(scenario_id=scenario_id, step_index=i, status=Status.PASSED))
    evs.append(ScenarioDone(scenario_id=scenario_id, status=Status.PASSED))
    evs.append(ScopeDone(scope_id=scope_id, session_id="s"))
    return evs


def test_three_level_durations():
    # 递增 clock（每事件到达 +1.0s）+ 完整 started/done 流 → core 算出三级时长。
    # 预算取上限 7200 秒、远不会到点，时长可预期且层级嵌套。
    engine = FakeEngine({"sc": _full_timed_events("sc", "sc:0", n_steps=2)})
    result = schedule(
        _rm([_job("sc")]), FakeResolver(engine), CollectSink(),
        opts=ScheduleOpts(clock=_IncClock(1.0)),  # 单位秒；core 乘 1000 → ms
    )
    jr = result.results[0]
    sr = jr.scenarios[0]
    # 每个 step 有时长，且 > 0
    assert len(sr.steps) == 2
    assert all(s.duration_ms is not None and s.duration_ms > 0 for s in sr.steps)
    # 层级嵌套：step ≤ scenario ≤ scope（scenario 含其所有 step + started/done 间隔）
    assert sr.duration_ms is not None and jr.duration_ms is not None
    assert max(s.duration_ms for s in sr.steps) <= sr.duration_ms
    assert sr.duration_ms <= jr.duration_ms
    # run 级时长由 schedule 整体包住（独立于 worker 事件，故 > 0）
    assert result.duration_ms is not None and result.duration_ms > 0
    # step 索引保序
    assert [s.index for s in sr.steps] == [0, 1]


def test_durations_none_without_started_events():
    # 旧式事件流（无 started 事件）→ 时长字段为 None（不报错、不假装）
    engine = FakeEngine({"a": _passing_events("a", "a:0")})  # 无 ScopeStarted/StepStarted
    result = schedule(_rm([_job("a")]), FakeResolver(engine), CollectSink(), opts=ScheduleOpts(clock=_IncClock()))
    jr = result.results[0]
    assert jr.duration_ms is None                      # 无 scope_started
    assert jr.scenarios[0].steps == [] or all(
        s.duration_ms is None for s in jr.scenarios[0].steps
    )  # 无 step_started → step 时长 None（且本流无 step_started，step 也没被记）


# ---- scope 级 reportRefs 从 scope_done 归约进 JobResult（Midscene report，ADR 0024）----
def test_scope_report_refs_reduced():
    events = [
        ScenarioStarted(scenario_id="m:0"),
        StepDone(scenario_id="m:0", step_index=0, status=Status.PASSED),
        ScenarioDone(scenario_id="m:0", status=Status.PASSED),
        ScopeDone(scope_id="m", session_id="sess-1",
                  report_refs=(ReportRef(kind="report", ref=ResourceUri("file:///midscene_run/report/x.html")),)),
    ]
    engine = FakeEngine({"m": events})
    result = schedule(_rm([_job("m")]), FakeResolver(engine), CollectSink())
    jr = result.results[0]
    assert len(jr.report_refs) == 1
    assert jr.report_refs[0].kind == "report"
    assert jr.report_refs[0].ref == "file:///midscene_run/report/x.html"


# ---- step 级 reportRefs 从 step_done 归约进 StepResult（Nova trajectory 下沉，ADR 0027）----
def test_step_report_refs_reduced():
    events = [
        ScenarioStarted(scenario_id="n:0"),
        StepDone(scenario_id="n:0", step_index=0, status=Status.PASSED, report_refs=(
            ReportRef(kind="trajectory", ref=ResourceUri("file:///t/act_0.html"), label="trajectory 1"),
            ReportRef(kind="trajectory", ref=ResourceUri("file:///t/act_1.html"), label="trajectory 2"),
        )),
        StepDone(scenario_id="n:0", step_index=1, status=Status.PASSED),  # 无 trajectory（如确定性步）
        ScenarioDone(scenario_id="n:0", status=Status.PASSED),
        ScopeDone(scope_id="n", session_id="sess-n"),
    ]
    engine = FakeEngine({"n": events})
    result = schedule(_rm([_job("n")]), FakeResolver(engine), CollectSink())
    steps = result.results[0].scenarios[0].steps
    # step 0 挂两个 trajectory、原样搬入不聚合到 scenario 级
    assert len(steps[0].report_refs) == 2 and steps[0].report_refs[0].kind == "trajectory"
    assert steps[1].report_refs == ()  # 无产物步为空
    assert result.results[0].scenarios[0].report_refs == ()  # 不再聚合到 scenario 级


# ---- scope 内短路：StepSkipped 归约进 StepResult(SKIPPED, shortcircuited=True)（ADR 0031 决定六）----
def test_step_skipped_reduced_to_skipped_shortcircuited():
    # worker 上游 step error 后短路后续 step，发 step_skipped；core 建 StepResult(SKIPPED, shortcircuited=True)。
    from gherkai_core.model import StepSkipped
    events = [
        ScenarioStarted(scenario_id="n:0"),
        StepStarted(scenario_id="n:0", step_index=0),
        StepDone(scenario_id="n:0", step_index=0, status=Status.ERROR, error_type="network_error"),
        StepSkipped(scenario_id="n:0", step_index=1),  # 被短路
        StepSkipped(scenario_id="n:0", step_index=2),  # 被短路
        ScenarioDone(scenario_id="n:0", status=Status.ERROR),  # scenario 判定由那个 error step 决定
        ScopeDone(scope_id="n", session_id="sess-n"),
    ]
    engine = FakeEngine({"n": events})
    result = schedule(_rm([_job("n")]), FakeResolver(engine), CollectSink())
    steps = result.results[0].scenarios[0].steps
    assert len(steps) == 3
    # step 0：实际执行产生的 error
    assert steps[0].status == Status.ERROR and steps[0].shortcircuited is False
    # step 1/2：被短路 → SKIPPED + shortcircuited=True（正交轴），未执行 → 无墙钟
    assert steps[1].status == Status.SKIPPED and steps[1].shortcircuited is True
    assert steps[2].status == Status.SKIPPED and steps[2].shortcircuited is True
    assert steps[1].duration_ms is None  # 被短路步没开始运行（无 step_started）→ 无墙钟


def test_step_skipped_does_not_pollute_scenario_or_run_status():
    # 关键不变量（ADR 0031 决定六）：step 级 SKIPPED 绝不写 scenario_status → 不参与 scenario 归约/severity。
    # 一个 [error, skipped, skipped] 的 scenario，其 scenario/job/run 判定必须是 error（skipped 零污染），
    # 且不会被 SKIPPED 拉低（severity -1）也不会误当 passed。
    from gherkai_core.model import StepSkipped
    events = [
        ScenarioStarted(scenario_id="n:0"),
        StepDone(scenario_id="n:0", step_index=0, status=Status.ERROR, error_type="network_error"),
        StepSkipped(scenario_id="n:0", step_index=1),
        ScenarioDone(scenario_id="n:0", status=Status.ERROR),
        ScopeDone(scope_id="n"),
    ]
    engine = FakeEngine({"n": events})
    result = schedule(_rm([_job("n")]), FakeResolver(engine), CollectSink())
    assert result.results[0].scenarios[0].status == Status.ERROR  # scenario 判定是 error（未被 skipped 影响）
    assert result.results[0].status == Status.ERROR               # job 判定是 error
    assert _summary(result).status == Status.ERROR                        # run 判定是 error


def test_step_skipped_without_scenario_done_still_recorded():
    # 兜底：即便 scenario_done 缺席（worker 中途被停），已归约的 skipped step 也不该丢——
    # 它们暂存在 timing.steps，只在 scenario_done 才挂入 scenarios。此处验证有 scenario_done 时挂入正确。
    # （无 scenario_done 的挂入由 schedule 既有兜底逻辑覆盖，非本 ADR 引入，不重复测。）
    from gherkai_core.model import StepSkipped
    events = [
        ScenarioStarted(scenario_id="n:0"),
        StepDone(scenario_id="n:0", step_index=0, status=Status.ERROR, error_type="engine_error"),
        StepSkipped(scenario_id="n:0", step_index=1),
        ScenarioDone(scenario_id="n:0", status=Status.ERROR),
        ScopeDone(scope_id="n"),
    ]
    engine = FakeEngine({"n": events})
    result = schedule(_rm([_job("n")]), FakeResolver(engine), CollectSink())
    steps = result.results[0].scenarios[0].steps
    assert [s.status for s in steps] == [Status.ERROR, Status.SKIPPED]
    assert steps[1].shortcircuited is True


# ---- 网络瞬时故障的 job 级重试（ADR 0028）----

_NOSLEEP = lambda _s: None  # 注入 no-op sleep，保单测不真等


def test_network_error_retried_then_succeeds():
    # 前两次 attempt 建连失败（零事件），第三次成功 → job 重试后 passed
    sid = "n:0"
    engine = FakeEngine(
        {"n": _passing_events("n", sid)},
        network_crash_after={"n": [0, 0]},  # attempt 0/1 崩（第0个事件前），attempt 2 不在 list→成功
    )
    result = schedule(_rm([_job("n")]), FakeResolver(engine), CollectSink(),
                      opts=ScheduleOpts(network_retry=2, retry_sleep=_NOSLEEP))
    assert _summary(result).status == Status.PASSED
    assert engine.run_count["n"] == 3  # 起了 3 次 worker（2 次重试）


def test_network_error_exhausted_is_network_error():
    # 每次 attempt 都建连失败 → 重试耗尽 → job error_type=network_error
    engine = FakeEngine({"n": _passing_events("n", "n:0")}, network_crash_after={"n": 0})
    result = schedule(_rm([_job("n")]), FakeResolver(engine), CollectSink(),
                      opts=ScheduleOpts(network_retry=2, retry_sleep=_NOSLEEP))
    assert _summary(result).status == Status.ERROR
    assert result.results[0].error_type == "network_error"
    assert engine.run_count["n"] == 3  # network_retry=2 → 总 3 次


def test_network_error_not_retried_when_session_started():
    # 会话已起（已 emit 过 step_done）后才网络崩 → 不 job 级重试（防重复副作用，ADR 0028）
    sid = "n:0"
    events = [
        ScenarioStarted(scenario_id=sid),
        StepDone(scenario_id=sid, step_index=0, status=Status.PASSED, votes=Votes(3, 3)),
    ]
    engine = FakeEngine({"n": events}, network_crash_after={"n": 2})  # 第2个事件后崩（已过 step_done）
    result = schedule(_rm([_job("n")]), FakeResolver(engine), CollectSink(),
                      opts=ScheduleOpts(network_retry=2, retry_sleep=_NOSLEEP))
    assert _summary(result).status == Status.ERROR
    assert result.results[0].error_type == "network_error"
    assert engine.run_count["n"] == 1  # 会话已起 → 不重试，只运行 1 次


def test_network_retry_default_off():
    # 默认 network_retry=0 → 网络崩不重试，记 network_error
    engine = FakeEngine({"n": _passing_events("n", "n:0")}, network_crash_after={"n": 0})
    result = schedule(_rm([_job("n")]), FakeResolver(engine), CollectSink())
    assert _summary(result).status == Status.ERROR
    assert result.results[0].error_type == "network_error"
    assert engine.run_count["n"] == 1  # 默认不重试


def test_non_network_crash_not_retried():
    # 普通 worker 崩（engine_error）即使开了 network_retry 也不重试
    engine = FakeEngine({"n": _passing_events("n", "n:0")}, crash_after={"n": 0})
    result = schedule(_rm([_job("n")]), FakeResolver(engine), CollectSink(),
                      opts=ScheduleOpts(network_retry=2, retry_sleep=_NOSLEEP))
    assert _summary(result).status == Status.ERROR
    assert result.results[0].error_type == "engine_error"
    assert engine.run_count["n"] == 1  # engine_error 不重试


def test_network_retry_deadline_not_reset_across_attempts():
    # job timeout 跨 attempt 不重置（ADR 0028）：截止时刻在认领时算出（认领时刻加预算），重试共享。退避消耗的时间计入墙钟
    # （假 sleep 让假时间前进退避的秒数），timeout_s=2.5 → 第一次退避 2 秒后仍在截止时刻之前、第二次退避 4 秒后已过 → 记 timeout
    # （不再无限重试）
    engine = FakeEngine({"n": _passing_events("n", "n:0")}, network_crash_after={"n": 0})
    ft = _FakeTime()
    result = schedule(_rm([_job("n", timeout_s=2.5)]), FakeResolver(engine), CollectSink(),
                      opts=ft.opts(network_retry=5, retry_sleep=ft.jump))
    # 截止时刻跨 attempt 共享：几次 attempt 后墙钟超 2s → 转 timeout，不会用满 network_retry=5
    assert (_summary(result).status, result.results[0].error_type) == (Status.ERROR, "timeout")
    assert engine.run_count["n"] == 3  # 没用满 5 次重试（被共享的截止时刻截断）


# ---- on_job_complete 回调（ADR 0030 实时写接缝）----
def test_on_job_complete_fires_once_per_job_with_final_jobresult():
    # 每个 job 完成回调一次，传的是已归约好的最终 JobResult（含 status/scope_id）
    jobs = [_job("a"), _job("b")]
    engine = FakeEngine({"a": _passing_events("a", "a:0"), "b": _failing_events("b", "b:0")})
    seen: list[tuple[str, Status]] = []
    schedule(_rm(jobs), FakeResolver(engine), CollectSink(),
             opts=ScheduleOpts(max_concurrency=2),
             on_job_complete=lambda jr: seen.append((jr.scope_id, jr.status)))
    # 两个 job 各回调一次，且拿到的是终态判定（a passed / b failed）
    assert len(seen) == 2
    assert dict(seen) == {"a": Status.PASSED, "b": Status.FAILED}


def test_on_job_complete_default_none_is_noop():
    # 不传回调（默认 None）：行为与从前完全一致（无回调路径，保纯 reducer）
    engine = FakeEngine({"a": _passing_events("a", "a:0")})
    result = schedule(_rm([_job("a")]), FakeResolver(engine), CollectSink())  # 不传 on_job_complete
    assert _summary(result).status == Status.PASSED


def test_on_job_complete_streams_not_batched():
    # 流式：job 完成即回调，不是攒到最后一起。用 on_event 钩子让 a 先于 b 完成，
    # 断言回调到达时 job_results 尚未集齐全部（证明边完成边回调）。
    fired_at_len: list[int] = []
    # max_concurrency=1 串行：a 完整运行结束→回调→b 才开始。回调发生在 b 尚未完成时。
    jobs = [_job("a"), _job("b")]
    engine = FakeEngine({"a": _passing_events("a", "a:0"), "b": _passing_events("b", "b:0")})
    order: list[str] = []
    def cb(jr):
        order.append(jr.scope_id)
        fired_at_len.append(len(order))
    schedule(_rm(jobs), FakeResolver(engine), CollectSink(),
             opts=ScheduleOpts(max_concurrency=1), on_job_complete=cb)
    # 串行下回调按完成序逐个到达：第一次 fire 时只有 1 个、第二次 2 个（增量，非末尾一次性 2 个）
    assert fired_at_len == [1, 2]
    assert len(order) == 2


def test_on_job_complete_is_not_fired_for_a_job_that_never_started():
    # 没有启动的 job 没有执行结果：不回调、不存明细，执行事实里也没有它；余下的 job 不再启动的来源随执行事实交出，由收尾的结束写把它
    # 记 skipped（ADR 0031 决定三「结束写」小节；ADR 0030 决定三）。
    jobs = [_job("crash"), _job("queued")]
    engine = FakeEngine({"crash": _passing_events("crash", "crash:0"),
                         "queued": _passing_events("queued", "queued:0")},
                        crash_after={"crash": 0})
    seen: dict[str, Status] = {}
    ex = schedule(_rm(jobs), FakeResolver(engine), CollectSink(),
                  opts=ScheduleOpts(max_concurrency=1, fail_fast=True),
                  on_job_complete=lambda jr: seen.__setitem__(jr.scope_id, jr.status))
    assert seen == {"crash": Status.ERROR}
    assert [jr.scope_id for jr in ex.results] == ["crash"] and ex.stopped_by == "fail-fast"
    queued = _outcome(ex, "queued")
    assert (queued.status, queued.state.message, queued.detail) == (
        Status.SKIPPED, RUN_ENDINGS["fail-fast"].skipped_message, None)


def test_on_job_complete_exception_propagates_not_swallowed():
    # ADR 0030：回调异常不应被吞——落库失败是真问题，必须冒泡（而非被 ThreadPoolExecutor/as_completed 静默丢）。
    # 若有人给回调加 try/except 兜底（看似稳健、实则掩盖落库失败），此测试变红。
    engine = FakeEngine({"a": _passing_events("a", "a:0")})

    def boom(jr):
        raise RuntimeError("落库炸了")

    sink = CollectSink()
    # 进度显示照常收到这个 job 的全部事件
    assert typed((outcome(schedule, _rm([_job("a")]), FakeResolver(engine), sink, on_job_complete=boom), _events_by_job(sink))) == (
        Raised(RuntimeError, "落库炸了"), {"a": _passing_events("a", "a:0")})


def test_on_job_complete_exception_stops_inflight_workers_before_raise():
    # 回调抛异常时，冒泡前必须先 stop 所有运行中的 worker——否则异常跳出 with、shutdown(wait=True)
    # 会等它们自然结束（实际的 AgentCore 会话持续计费）。验：异常仍抛 + in-flight worker 的 handle 被 stop。
    slow_started = threading.Event()  # slow 已 spawn 且在事件循环里
    release_fast = threading.Event()  # 放行 fast 完成（确保 slow 先在运行）

    def slow_stream(scope_id):
        # slow 先吐一个事件（证明已 spawn、在循环里）→ 宣告 started → 阻塞直到被 stop（handle.stopped 后协作退出）
        yield ScenarioStarted(scenario_id=f"{scope_id}:0")
        slow_started.set()
        for i in range(200):
            release_fast.wait(timeout=2)
            yield StepDone(scenario_id=f"{scope_id}:0", step_index=i, status=Status.PASSED, votes=Votes(3, 3))

    def fast_stream(scope_id):
        slow_started.wait(timeout=2)  # 等 slow 真的在运行了，fast 才完成 → 保证 fast 回调抛错时 slow 是 in-flight
        yield from _passing_events(scope_id, f"{scope_id}:0")

    engine = FakeEngine({"fast": fast_stream("fast"), "slow": slow_stream("slow")})

    def boom_on_fast(jr):
        if jr.scope_id == "fast":
            release_fast.set()  # 让 slow 能在被 stop 后从 wait 醒来、看到 handle.stopped 协作退出
            raise RuntimeError("fast 落库炸了")

    sink = CollectSink()
    got = outcome(schedule, _rm([_job("fast"), _job("slow")]), FakeResolver(engine), sink,
                  opts=ScheduleOpts(max_concurrency=2), on_job_complete=boom_on_fast)
    # 关键断言：slow 的 worker 在异常冒泡前被 stop（止血，不让会话空转计费）。进度显示里 fast 的事件齐全，slow 的是它交出的前若干条
    # （条数随线程调度变）
    slow = [ScenarioStarted(scenario_id="slow:0", type="scenario_started"),
            *[StepDone(scenario_id="slow:0", step_index=i, status=Status.PASSED, votes=Votes(yes=3, total=3), cost=None, error_type=None,
                       message=None, report_refs=(), type="step_done") for i in range(200)]]
    assert typed((got, engine.handles["slow"].stopped, _events_by_job(sink))) == (
        Raised(RuntimeError, "fast 落库炸了"), True, {"fast": _passing_events("fast", "fast:0"), "slow": _a_prefix_of(slow)})


def test_sink_and_on_event_get_the_job_whose_worker_read_the_event():
    """事件归属由通道决定（ADR 0030 决定一「回调的形态」小节）：sink 与 on_event 收到的 job 是读到这条事件的那个 worker 所属的 job，
    不看事件体里的 scopeId。a 的 worker 把 session_opened、scope_started、session_closed、scope_done 的 scopeId 都写成 b；b 在执行前被拒，
    scope_done 的 scopeId 是 worker 读不出输入时兜底写的 unknown。a 的事件全在 a 名下、b 的全在 b 名下，不带 scopeId 的 scenario 与 step
    事件同样如此；两个 job 的判定与会话记录不受影响。"""
    from gherkai_core.model import SessionClosed, SessionOpened

    a_events = [SessionOpened(scope_id="b", name="sess-A", origin="created", session_id="sess-A", device=None, type="session_opened"),
                ScopeStarted(scope_id="b", session_id="sess-A", type="scope_started"), *_passing_events("b", "a:0")[:-1],
                SessionClosed(scope_id="b", name="sess-A", release="confirmed", session_id="sess-A", observed_s=None,
                              provider_minutes=None, type="session_closed"),
                ScopeDone(scope_id="b", session_id=None, report_refs=(), status=None, error_type=None, message=None, type="scope_done")]
    b_events = [ScopeDone(scope_id="unknown", session_id=None, report_refs=(), status=Status.ERROR, error_type="precheck_failed",
                          message="输入不合要求", type="scope_done")]
    observed: list[tuple[str, object]] = []
    lock = threading.Lock()

    def on_event(job, event):
        with lock:  # on_event 在 sink_lock 之外、各 worker 线程里调用
            observed.append((job.scope_id, event))

    sink = CollectSink()
    # 单调时钟固定不动：两个 worker 并发读它，读数的先后不影响时长（各段时长都是 0.0），有没有记下起点看得出来
    ex = schedule(_rm([_job("a"), _job("b")]), FakeResolver(FakeEngine({"a": a_events, "b": b_events})), sink,
                  opts=ScheduleOpts(max_concurrency=2, clock=lambda: 0.0), on_event=on_event)
    observed_by_job: dict[str, list] = {}
    for scope_id, event in observed:
        observed_by_job.setdefault(scope_id, []).append(event)
    assert typed((_events_by_job(sink), observed_by_job)) == ({"a": a_events, "b": b_events}, {"a": a_events, "b": b_events})
    assert typed(list(ex.results)) == [
        JobResult(job=_job("a"), status=Status.PASSED,
                  scenarios=[ScenarioResult(scenario_id="a:0", status=Status.PASSED,
                                            steps=[StepResult(index=0, status=Status.PASSED, duration_ms=None, votes=Votes(yes=3, total=3),
                                                              error_type=None, message=None, report_refs=(), shortcircuited=False)],
                                            duration_ms=0.0, report_refs=())],
                  session_id="sess-A", total_tokens=None, total_time_worked_s=None, duration_ms=0.0, report_refs=(), error_type=None,
                  message=None,
                  sessions=[SessionRecord(session_id="sess-A", name="sess-A", origin="created", release="confirmed", observed_s=None,
                                          provider_minutes=None, device=None)],
                  device_observed_s=None, device_observed_missing=None),
        JobResult(job=_job("b"), status=Status.ERROR,
                  scenarios=[ScenarioResult(scenario_id="b:0", status=Status.SKIPPED,
                                            steps=[StepResult(index=0, status=Status.SKIPPED, duration_ms=None, votes=None, error_type=None,
                                                              message=None, report_refs=(), shortcircuited=False)],
                                            duration_ms=None, report_refs=())],
                  session_id=None, total_tokens=None, total_time_worked_s=None, duration_ms=None, report_refs=(), error_type="precheck_failed",
                  message="输入不合要求", sessions=[], device_observed_s=None, device_observed_missing=None)]


def test_on_event_exception_propagates_as_is_without_verdict_and_stops_workers():
    """on_event（实时落库）在运行期抛异常时冒泡出 schedule()，类型与对象都不变（组合根据此以非零退出码报运行期落库失败，ADR 0030
    决定七「非零（run 已开始执行，只有本机 run）」条；冒泡的方式另见 ADR 0030 决定三）；它不进「worker 异常」分支，故不给这个 job
    产生 engine_error 判定；冒泡前本 worker 与其余运行中的 worker 都收到停止请求。"""

    class _StoreDown(Exception):
        pass

    slow_started = threading.Event()

    def slow_gen(_job):
        yield ScenarioStarted(scenario_id="slow:0")
        slow_started.set()
        yield StepDone(scenario_id="slow:0", step_index=0, status=Status.PASSED, votes=Votes(3, 3))

    def obs_gen(_job):
        slow_started.wait(5.0)  # slow 已在运行，obs 的落库失败冒泡时它是运行中的 worker
        yield from _passing_events("obs", "obs:0")

    engine = FakeEngine({"obs": obs_gen, "slow": slow_gen}, tail_after_stop={"obs": [], "slow": []})
    boom = _StoreDown("运行期落库失败")

    def on_event(_job, event):
        if isinstance(event, StepDone) and event.scenario_id == "obs:0":
            raise boom

    seen: list = []
    sink = CollectSink()
    got = outcome(schedule, _rm([_job("obs"), _job("slow")]), FakeResolver(engine), sink,
                  opts=ScheduleOpts(max_concurrency=2), on_job_complete=seen.append, on_event=on_event)
    # 没有任何判定经回调落库，尤其没有归因成「worker 异常」的 engine_error；进度显示里 obs 的事件到抛出的那一条为止，也没有补发归因成
    # worker 异常的 scope_done；slow 的是它交出的前若干条（条数随线程调度变）
    slow = [ScenarioStarted(scenario_id="slow:0", type="scenario_started"),
            StepDone(scenario_id="slow:0", step_index=0, status=Status.PASSED, votes=Votes(yes=3, total=3), cost=None, error_type=None,
                     message=None, report_refs=(), type="step_done")]
    assert typed((got, got.error is boom, seen, _events_by_job(sink))) == (
        Raised(_StoreDown, "运行期落库失败"), True, [], {"obs": _passing_events("obs", "obs:0")[:2], "slow": _a_prefix_of(slow)})
    assert engine.handles["obs"].stopped  # 本 worker：冒泡前停掉
    assert engine.handles["slow"].stopped  # 其余运行中的 worker：主线程冒泡前停掉


# ---- grace 硬约束 enforce（ADR 0024）：schedule 起 worker 前校验 grace 合法且 ≥ min_grace_s ----
def test_grace_below_min_grace_raises():
    # grace < 声明下限 → 起任何 worker 前就 raise ValueError（引擎无关的关系校验，core 不认下限从何而来）。
    engine = FakeEngine({"a": _passing_events("a", "a:0")})
    sink = CollectSink()
    got = outcome(schedule, _rm([_job("a")]), FakeResolver(engine), sink, opts=ScheduleOpts(grace_period_s=5.0, min_grace_s=180.0))
    # 起 worker 前就拒 → 引擎根本没被 run（无副作用、不建会话），进度显示什么也没收到
    assert (got, engine.handles, sink.pairs) == (
        Raised(ValueError, "停止宽限 grace=5.0s 非法：须 > 0 且 ≥ 180.0s（宽限短于声明的最短收尾宽限时，worker 可能在释放会话或保存产物"
                           "之前被强制终止）"), {}, [])


def test_grace_nonpositive_raises():
    engine = FakeEngine({"a": _passing_events("a", "a:0")})
    sink = CollectSink()
    assert (outcome(schedule, _rm([_job("a")]), FakeResolver(engine), sink, opts=ScheduleOpts(grace_period_s=0.0)), engine.handles,
            sink.pairs) == (
        Raised(ValueError, "停止宽限 grace=0.0s 非法：须 > 0 且 ≥ 0.0s（宽限短于声明的最短收尾宽限时，worker 可能在释放会话或保存产物之前被强制终止）"),
        {}, [])


def test_grace_at_or_above_min_grace_ok():
    # grace == min_grace（边界）与 grace > min_grace 都放行（正常运行结束）。
    engine = FakeEngine({"a": _passing_events("a", "a:0")})
    result = schedule(_rm([_job("a")]), FakeResolver(engine), CollectSink(),
                      opts=ScheduleOpts(grace_period_s=180.0, min_grace_s=180.0))
    assert _summary(result).status == Status.PASSED


def test_default_opts_no_min_grace_backcompat():
    # 默认 min_grace_s=0.0 → 不破直接构造 ScheduleOpts 的调用方（默认 grace 5.0 > 0 且 ≥ 0，放行）。
    engine = FakeEngine({"a": _passing_events("a", "a:0")})
    result = schedule(_rm([_job("a")]), FakeResolver(engine), CollectSink())
    assert _summary(result).status == Status.PASSED


# ---- 内容完整前置（ADR 0024/0026）：EOF 无 scope_done 不落归约终态,按来源分流 ----


def test_partial_completion_without_scope_done_not_passed():
    """假绿回归（对抗验证探针场景）：worker 干净 EOF 但没发 scope_done → error+engine_error，绝不 PASSED。

    修复前：部分完成的 scenario 聚合出 PASSED（3 个 scenario 只完成 1 个也报 passed）。
    """
    partial = [
        ScenarioStarted(scenario_id="p:0"),
        StepDone(scenario_id="p:0", step_index=0, status=Status.PASSED, votes=Votes(3, 3)),
        ScenarioDone(scenario_id="p:0", status=Status.PASSED),
        # 无 scope_done：流在此 EOF（协作停/异常截断的形状）
    ]
    engine = FakeEngine({"p": partial})
    result = schedule(_rm([_job("p")]), FakeResolver(engine), CollectSink())
    jr = result.results[0]
    assert jr.status == Status.ERROR
    assert jr.error_type == "engine_error"
    assert _summary(result).status == Status.ERROR


def test_abort_then_clean_eof_is_aborted_not_passed():
    """fail-fast 掐停后 worker 干净退出（不吐 scope_done）→ ABORTED（有现场），绝不 PASSED 假绿。

    时序构造：victim 吐完首个 scenario 的事件后，on_event 钩子置 abort_flag（模拟别的 job 崩了触发
    fail-fast）——victim 下一轮事件间检查看到 abort → stop → FakeEngine 配合 return（EOF 无 scope_done）。
    """
    import threading as _th

    crash_now = _th.Event()

    victim_events = [
        ScenarioStarted(scenario_id="v:0"),
        StepDone(scenario_id="v:0", step_index=0, status=Status.PASSED, votes=Votes(3, 3)),
        ScenarioDone(scenario_id="v:0", status=Status.PASSED),
        ScenarioStarted(scenario_id="v:1"),  # 第二个 scenario 运行到一半被掐
        StepDone(scenario_id="v:1", step_index=0, status=Status.PASSED, votes=Votes(3, 3)),
        ScenarioDone(scenario_id="v:1", status=Status.PASSED),
        ScopeDone(scope_id="v"),
    ]
    crash_events = [ScenarioStarted(scenario_id="c:0")]  # 之后崩

    def on_event(scope_id, i):
        if scope_id == "v" and i == 2:
            crash_now.set()  # victim 吐完第一个 scenario → 让 crash job 崩

    def crash_gen(job):
        yield crash_events[0]
        crash_now.wait(timeout=5)
        raise RuntimeError("crash job 崩了")

    engine = FakeEngine({"v": victim_events, "c": crash_gen}, on_event=on_event)
    sink = CollectSink()
    result = schedule(_rm([_job("c"), _job("v")]), FakeResolver(engine), sink,
                      opts=ScheduleOpts(max_concurrency=2, fail_fast=True))
    v_jr = next(jr for jr in result.results if jr.scope_id == "v")
    # victim 结局依时序：真正完成（见 scope_done）→ PASSED 合法；被掐（EOF 无 scope_done）→ ABORTED。
    # 关键断言：绝不 ERROR（被牵连非自身故障）；PASSED 当且仅当 sink 真收到 v 的 scope_done（内容完整）。
    assert v_jr.status in (Status.PASSED, Status.ABORTED)
    v_scope_done_seen = any(isinstance(e, ScopeDone) and e.scope_id == "v" for e in sink.events)
    assert (v_jr.status == Status.PASSED) == v_scope_done_seen  # 假绿不可能：没内容完整就没有 PASSED


# ---- 停止后继续有界消费 + stop_reason 首次仲裁（ADR 0034 机制二；0051 决策 5）----

def test_tail_events_after_stop_are_still_reduced_and_release_confirmed():
    """超时处置后 worker 收 SIGTERM 走收尾、发出 session_closed(confirmed)：core 停止后继续消费到 EOF，U 为空、消息里没有释放失败提示。"""
    from gherkai_core.model import SessionClosed, SessionOpened

    scope = "d"
    events = [SessionOpened(scope_id=scope, name="n", origin="created", session_id="arn:n"),
              ScopeStarted(scope_id=scope, session_id="arn:n"), ScenarioStarted(scenario_id="d:0")]
    tail = [SessionClosed(scope_id=scope, name="n", release="confirmed", session_id="arn:n", observed_s=3.0)]
    engine = FakeEngine({scope: events}, tail_after_stop={scope: tail})
    # 处理完 scenario_started 后时间一次性越过截止时刻，之后慢走——排空上界（grace 加余量）不该被假时间立刻耗尽
    ft = _FakeTime()
    res = schedule(_rm([_job(scope, timeout_s=5.0, device="android")]), FakeResolver(engine), _JumpSink(ft, ScenarioStarted),
                   opts=ft.opts(max_concurrency=1, heartbeat_interval_s=0.05, grace_period_s=1.0))
    jr = res.results[0]
    assert (jr.status, jr.error_type) == (Status.ERROR, "timeout")
    assert [s.release for s in jr.sessions] == ["confirmed"] and (jr.device_observed_s, jr.device_observed_missing) == (3.0, 0)
    assert "未能确认停止" not in (jr.message or "")
    assert engine.handles[scope].stopped


def test_timeout_wins_over_abort_when_deadline_already_passed_on_every_branch():
    """首次仲裁：那一刻 deadline 已过就取 timeout，即使 abort_flag 也已置位——事件分支、WorkerExitError 分支、EOF 分支都一样；
    deadline 未过时同样的置位则判 abort（ABORTED）。abort_flag 在 worker 已 spawn、首事件之前置位（起 worker 前置位则不启动）。"""
    import gherkai_core.schedule as sch
    from gherkai_core.errors import WorkerExitError

    def run(scope: str, behavior, *, deadline_passed: bool, set_flag: bool):
        ft = _FakeTime()  # 认领时刻在零点附近；deadline 情形在 worker 起来之后越过截止时刻，之后慢走（别把排空上界也耗尽）
        captured = {}
        orig = sch._Worker.__init__

        def spy(self, *a, **kw):
            orig(self, *a, **kw)
            captured["w"] = self

        def gen(job):  # worker 已 spawn、首事件前：先越过截止时刻，再把 fail-fast 标志置位（模拟其他 job 恰在此刻失败）
            if deadline_passed:
                ft.jump(1000.0)
            if set_flag:
                captured["w"].abort_flag.set()
            return behavior(job)

        sch._Worker.__init__ = spy
        try:
            res = schedule(_rm([_job(scope, timeout_s=1.0)]), FakeResolver(FakeEngine({scope: gen})), CollectSink(),
                           opts=ft.opts(max_concurrency=1, heartbeat_interval_s=0.05, grace_period_s=1.0))
        finally:
            sch._Worker.__init__ = orig
        return res.results[0]

    def events(job):  # 事件分支：首事件到达时检查（内容不完整——没有 scope_done）
        return iter([ScopeStarted(scope_id="s"), ScenarioStarted(scenario_id="s:0")])

    def network_exit(job):  # WorkerExitError 分支：零事件、worker 以 80 退出
        raise WorkerExitError(80, "fake 建连失败")

    def eof(job):  # EOF 分支：零事件干净退出
        return iter([])

    for behavior in (events, network_exit, eof):
        jr = run("s", behavior, deadline_passed=True, set_flag=True)
        assert (jr.status, jr.error_type) == (Status.ERROR, "timeout"), behavior.__name__  # 不是 ABORTED / network_error / engine_error
    for behavior in (events, network_exit, eof):
        jr = run("s", behavior, deadline_passed=False, set_flag=True)
        assert (jr.status, jr.error_type) == (Status.ABORTED, None), behavior.__name__


def test_drain_bound_ends_consumption_when_worker_hangs_after_stop():
    """排空上界（ADR 0034 机制二）：停止请求后 worker 卡死、再无事件也不退出 → 消费在 grace 加余量处终止、不挂死；判定由 stop_reason 给出。"""
    import time

    scope = "h"
    # 处理完 scope_started 后越过截止时刻（第二条事件的事件间检查即落定超时）；停止请求之后单调时钟每读前进 1 秒，排空上界（1 加 5 秒）
    # 几次心跳内到点
    ft = _FakeTime()
    engine = FakeEngine({scope: [ScopeStarted(scope_id=scope), ScenarioStarted(scenario_id="h:0")]}, hang_after_stop={scope},
                        on_stop=lambda _s: setattr(ft, "step", 1.0))
    t0 = time.monotonic()
    res = schedule(_rm([_job(scope, timeout_s=5.0)]), FakeResolver(engine), _JumpSink(ft, ScopeStarted),
                   opts=ft.opts(max_concurrency=1, heartbeat_interval_s=0.05, grace_period_s=1.0))
    assert time.monotonic() - t0 < 3.0  # 不等真实的 6 秒、也不永远等
    jr = res.results[0]
    assert (jr.status, jr.error_type) == (Status.ERROR, "timeout") and engine.handles[scope].stopped


def test_deadline_after_scope_done_hurries_exit_but_keeps_verdict():
    """内容完整后停止原因不改判（ADR 0034 机制二）：scope_done 已到、worker 收尾期间 deadline 到点时同样落定 timeout 并催停（发停止
    请求），worker 随后干净退出，终结函数不拿超时改判，仍按内容（PASSED）。"""
    scope = "p"
    events = _passing_events(scope, "p:0")  # 末尾带 scope_done
    ft = _FakeTime()  # 处理完 scope_done 后越过截止时刻：之后的第一次心跳检查看到它
    engine = FakeEngine({scope: events}, tail_after_stop={scope: []})  # 发完事件后活着等停（模拟释放阶段拖过预算）
    res = schedule(_rm([_job(scope, timeout_s=5.0)]), FakeResolver(engine), _JumpSink(ft, ScopeDone),
                   opts=ft.opts(max_concurrency=1, heartbeat_interval_s=0.05, grace_period_s=1.0))
    jr = res.results[0]
    assert (jr.status, jr.error_type) == (Status.PASSED, None) and engine.handles[scope].stopped


def test_fail_fast_does_not_preempt_network_retry():
    """开 fail_fast 时，可重试的瞬时网络故障（零 step_done 的 network_error）先重试、不触发 run 中止；重试成功则 run 通过。"""
    engine = FakeEngine({"a": _passing_events("a", "a:0"), "b": _passing_events("b", "b:0")}, network_crash_after={"a": [0]})
    res = schedule(_rm([_job("a"), _job("b")]), FakeResolver(engine), CollectSink(),
                   opts=ScheduleOpts(max_concurrency=1, fail_fast=True, network_retry=1, retry_sleep=lambda s: None))
    assert engine.run_count["a"] == 2 and _summary(res).status == Status.PASSED
    assert [jr.status for jr in res.results] == [Status.PASSED, Status.PASSED]


def test_fail_fast_stops_running_workers_from_main_thread_without_heartbeat():
    """fail-fast：主线程的 _stop_all 对仍在运行的 worker 当场落定并发停止请求，不依赖该 worker 自己的心跳检查（这里关掉心跳、
    victim 卡在等停里看不到 abort_flag）。那一刻 deadline 未过的 victim 记 ABORTED，已过的记 timeout。"""
    import time

    def run(scope: str, timeout_s: float, crash_delay_s: float):
        crash_now = threading.Event()

        def crash_gen(job):
            yield ScenarioStarted(scenario_id="c:0")
            crash_now.wait(timeout=5)
            time.sleep(crash_delay_s)
            raise RuntimeError("crash job 崩了")

        def on_event(scope_id, i):
            if scope_id == scope:
                crash_now.set()  # victim 吐出首事件后让 crash job 崩

        engine = FakeEngine({scope: [ScopeStarted(scope_id=scope)], "c": crash_gen}, on_event=on_event,
                            tail_after_stop={scope: []})  # victim 发完事件后活着等停
        t0 = time.monotonic()
        res = schedule(_rm([_job(scope, timeout_s=timeout_s), _job("c")]), FakeResolver(engine), CollectSink(),
                       opts=ScheduleOpts(max_concurrency=2, fail_fast=True, heartbeat_interval_s=0, grace_period_s=1.0))
        assert time.monotonic() - t0 < crash_delay_s + 3.0  # 没等到 FakeEngine 的 5 秒等停超时：停止请求由主线程当场发出
        return next(jr for jr in res.results if jr.scope_id == scope)

    jr = run("v", timeout_s=7200.0, crash_delay_s=0.0)
    assert (jr.status, jr.error_type) == (Status.ABORTED, None)
    jr = run("w", timeout_s=0.3, crash_delay_s=0.8)  # 实时钟：crash job 崩时 victim 的 deadline 已过 → _stop_all 当场落定 timeout
    assert (jr.status, jr.error_type) == (Status.ERROR, "timeout")


def test_abort_decided_before_deadline_stays_aborted_when_deadline_passes_during_tail():
    """首次仲裁：先判 abort（那一刻 deadline 未过），收尾期间 deadline 才到 → 仍 ABORTED；停止后到达的收尾事件照常归约。"""
    from gherkai_core.model import SessionClosed, SessionOpened

    crash_now = threading.Event()

    def crash_gen(job):
        yield ScenarioStarted(scenario_id="c:0")
        crash_now.wait(timeout=5)
        raise RuntimeError("crash job 崩了")

    def on_event(scope_id, i):
        if scope_id == "v":
            crash_now.set()

    tail = [SessionClosed(scope_id="v", name="n", release="confirmed", session_id="arn:n", observed_s=1.0)]
    engine = FakeEngine({"v": [SessionOpened(scope_id="v", name="n", origin="created", session_id="arn:n"),
                               ScopeStarted(scope_id="v", session_id="arn:n")], "c": crash_gen},
                        on_event=on_event, tail_after_stop={"v": tail}, tail_delay_s=0.6)
    res = schedule(_rm([_job("v", timeout_s=0.3), _job("c")]), FakeResolver(engine), CollectSink(),
                   opts=ScheduleOpts(max_concurrency=2, fail_fast=True, heartbeat_interval_s=0.05, grace_period_s=1.0))
    v = next(jr for jr in res.results if jr.scope_id == "v")
    assert (v.status, v.error_type) == (Status.ABORTED, None)
    assert [s.release for s in v.sessions] == ["confirmed"] and "未能确认停止" not in (v.message or "")


def test_attempted_session_without_arn_plus_abort_stays_aborted_and_lists_the_attempt():
    """0034 对拍矩阵「无 ARN 的未知 Create 加取消」的取消组合：设备 job 只发出 attempted 的 session_opened（结果未知的创建尝试，没有 ARN），
    另一 job 崩溃触发 fail-fast 中止；停止后到达的 attempted session_closed(unconfirmed) 照常归约。判定仍为 ABORTED（中止先于 deadline，
    不是 release_failed），U 非空时 message 追加「未能确认停止」提示并把这次尝试标为结果未知的创建尝试；两个计量键都不计 attempted。"""
    from gherkai_core.model import SessionClosed, SessionOpened

    crash_now = threading.Event()

    def crash_gen(job):
        yield ScenarioStarted(scenario_id="c:0")
        crash_now.wait(timeout=5)
        raise RuntimeError("crash job 崩了")

    def on_event(scope_id, i):
        if scope_id == "v":
            crash_now.set()

    tail = [SessionClosed(scope_id="v", name="n", release="unconfirmed", session_id=None, observed_s=None)]
    engine = FakeEngine({"v": [SessionOpened(scope_id="v", name="n", origin="attempted", session_id=None)], "c": crash_gen},
                        on_event=on_event, tail_after_stop={"v": tail}, tail_delay_s=0.6)
    res = schedule(_rm([_job("v", timeout_s=5.0, device="android"), _job("c")]), FakeResolver(engine), CollectSink(),
                   opts=ScheduleOpts(max_concurrency=2, fail_fast=True, heartbeat_interval_s=0.05, grace_period_s=1.0))
    v = next(jr for jr in res.results if jr.scope_id == "v")
    assert (v.status, v.error_type) == (Status.ABORTED, None)
    assert v.session_id is None
    assert [(x.origin, x.release, x.session_id) for x in v.sessions] == [("attempted", "unconfirmed", None)]
    assert (v.device_observed_s, v.device_observed_missing) == (0.0, 0)  # attempted 不计入两个计量键
    assert "未能确认停止" in (v.message or "") and "结果未知的创建尝试" in (v.message or "")


def test_generic_exception_still_stops_worker_and_spawn_failure_goes_through_finalize():
    """事件流中的普通异常（产品自身的缺陷）后仍向 worker 发停止请求（别留孤儿进程），判定上按事件流在这一条截断处理（ADR 0042 决策七
    第 1 条「前台的调度循环消费一条事件时」一句）：截断的那一句是「worker 异常：」加原错误，之后接核对提示；起 worker 失败以退出码未知
    进终结函数：消息保留「起 worker 失败」、不带核对提示，已过 deadline 的按首次仲裁记 timeout。"""
    engine = FakeEngine({"x": [ScopeStarted(scope_id="x"), ScenarioStarted(scenario_id="x:0")]}, crash_after={"x": 1})
    res = schedule(_rm([_job("x")]), FakeResolver(engine), CollectSink(), opts=ScheduleOpts(max_concurrency=1))
    jr = res.results[0]
    assert (jr.status, jr.error_type, jr.message) == (Status.ERROR, "engine_error",
                                                      f"worker 异常：fake worker x 在第 1 个事件后崩溃；{TRUNCATION_CHECK_HINT}")
    assert engine.handles["x"].stopped

    class Boom:
        def run_scope(self, job):
            raise OSError("spawn 失败")

    res = schedule(_rm([_job("y")]), FakeResolver(Boom()), CollectSink(), opts=ScheduleOpts(max_concurrency=1))
    assert (res.results[0].status, res.results[0].error_type, res.results[0].message) == (Status.ERROR, "engine_error", "起 worker 失败：spawn 失败")

    ft = _FakeTime()

    class SlowBoom:  # 起 worker 的调用拖过了截止时刻才失败（认领在调用之前，截止时刻已定）
        def run_scope(self, job):
            ft.jump(1000.0)
            raise OSError("spawn 失败")

    res = schedule(_rm([_job("z", timeout_s=1.0)]), FakeResolver(SlowBoom()), CollectSink(), opts=ft.opts(max_concurrency=1))
    assert (res.results[0].status, res.results[0].error_type) == (Status.ERROR, "timeout")


@pytest.mark.parametrize("heartbeat_s", [0, 0.05], ids=["no-reader-thread", "reader-thread"])
def test_a_progress_sink_failure_is_a_truncation_with_the_check_hint(heartbeat_s):
    """调度循环处理一条事件时进度回调（sink）抛错，是产品自身的缺陷：按事件流在这一条截断处理（ADR 0042 决策七第 1 条「前台的调度循环
    消费一条事件时」一句），之后的事件不再消费、停掉 worker，判定出自截断，说明是「worker 异常：」加原错误，之后接核对提示。起不起读线程
    结果相同。"""

    class _Sink(CollectSink):
        def __call__(self, job, event) -> None:
            if isinstance(event, ScenarioStarted):
                raise RuntimeError("进度显示出错")
            super().__call__(job, event)

    engine = FakeEngine({"x": [ScopeStarted(scope_id="x"), ScenarioStarted(scenario_id="x:0"),
                               StepDone(scenario_id="x:0", step_index=0, status=Status.PASSED)]}, tail_after_stop={"x": []})
    sink = _Sink()
    res = schedule(_rm([_job("x")]), FakeResolver(engine), sink,
                   opts=ScheduleOpts(max_concurrency=1, heartbeat_interval_s=heartbeat_s, grace_period_s=1.0))
    jr = res.results[0]
    assert (jr.status, jr.error_type, jr.message) == (Status.ERROR, "engine_error",
                                                      f"worker 异常：进度显示出错；{TRUNCATION_CHECK_HINT}")
    assert [e.type for e in sink.events] == ["scope_started"]  # 出错的那一条之后不再消费
    assert engine.handles["x"].stopped


_SINK_FAILURE = f"worker 异常：进度显示出错；{TRUNCATION_CHECK_HINT}"


@pytest.mark.timeout(30)
@pytest.mark.parametrize("heartbeat_s", [0, 0.05], ids=["no-reader-thread", "reader-thread"])
@pytest.mark.parametrize("failing, expected", [
    # 带独有原因的 scope 级 error：那一句不进说明
    (ScopeDone(scope_id="x", status=Status.ERROR, error_type="acquire_timeout", message="只在出错那一条里的原因"),
     (Status.ERROR, "engine_error", _SINK_FAILURE, [], None)),
    # 会话开启：不进会话清单，也就没有未确认的会话、没有释放提示
    (SessionOpened(scope_id="x", name="n", origin="created", session_id="arn:n"), (Status.ERROR, "engine_error", _SINK_FAILURE, [], None)),
    # 带用量的 step 记录：用量不进 job 级合计
    (StepDone(scenario_id="x:0", step_index=0, status=Status.PASSED, cost=Cost(tokens=7)),
     (Status.ERROR, "engine_error", _SINK_FAILURE, [], None)),
], ids=["scope-error", "session-opened", "step-done"])
def test_the_event_whose_processing_fails_takes_no_part_in_the_verdict(failing, expected, heartbeat_s):
    """进度回调处理某一条事件时抛错（产品自身的缺陷）：按事件流在这一条截断，这一条不参与判定（ADR 0042 决策七第 1 条「前台的调度
    循环消费一条事件时」一句）——它带的 scope 级 error 原因不进说明，它开的会话不进会话清单，它的用量不进合计。判定出自截断：error、
    engine_error，说明是「worker 异常：」加原错误与核对提示。先记下这一条的内容、再调进度回调的实现让出错那一条的原因进了说明首句。
    起不起读线程结果相同。"""

    class _Sink(CollectSink):
        def __call__(self, job, event) -> None:
            if event is failing:
                raise RuntimeError("进度显示出错")
            super().__call__(job, event)

    engine = FakeEngine({"x": [ScopeStarted(scope_id="x"), ScenarioStarted(scenario_id="x:0"), failing]}, tail_after_stop={"x": []})
    res = schedule(_rm([_job("x")]), FakeResolver(engine), _Sink(),
                   opts=ScheduleOpts(max_concurrency=1, heartbeat_interval_s=heartbeat_s, grace_period_s=1.0))
    jr = res.results[0]
    assert (jr.status, jr.error_type, jr.message, jr.sessions, jr.total_tokens) == expected
    assert engine.handles["x"].stopped


@pytest.mark.timeout(30)
@pytest.mark.parametrize("heartbeat_s", [0, 0.05], ids=["no-reader-thread", "reader-thread"])
def test_a_scope_done_whose_reduction_fails_takes_no_part_in_the_verdict(monkeypatch, heartbeat_s):
    """归约（`reduce_event`）处理 scope_done 这一条时、在第一次改写归约结果之前抛错（产品自身的缺陷）：进度回调已照常交出这一条，
    按事件流在这一条截断，这一条不参与判定（ADR 0042 决策七第 1 条「前台的调度循环消费一条事件时」一句）——它带的 scope 级 error
    原因不进说明，说明只有截断的原因（「worker 异常：」加原错误）与核对提示。进度回调出错的情形见
    test_the_event_whose_processing_fails_takes_no_part_in_the_verdict；先记下 scope_done、置上「已处理到 scope_done」的标志再归约的
    实现，进度回调出错时判定照样正确，归约出错时却让出错那一条的原因进了说明首句。起不起读线程结果相同。"""
    import gherkai_core.schedule as sch

    real_reduce = sch.reduce_event

    def reduce_event(event, result, scenario_status, timing, now) -> None:
        if isinstance(event, ScopeDone):
            raise RuntimeError("归约出错")  # 在第一次改写之前
        real_reduce(event, result, scenario_status, timing, now)

    monkeypatch.setattr(sch, "reduce_event", reduce_event)
    failing = ScopeDone(scope_id="x", status=Status.ERROR, error_type="acquire_timeout", message="只在出错那一条里的原因")
    engine = FakeEngine({"x": [ScopeStarted(scope_id="x"), ScenarioStarted(scenario_id="x:0"), failing]}, tail_after_stop={"x": []})
    sink = CollectSink()
    res = schedule(_rm([_job("x")]), FakeResolver(engine), sink,
                   opts=ScheduleOpts(max_concurrency=1, heartbeat_interval_s=heartbeat_s, grace_period_s=1.0))
    jr = res.results[0]
    assert sink.events[-1] is failing  # 进度回调已交出这一条，出错的是之后的归约
    assert (jr.status, jr.error_type, jr.message) == (Status.ERROR, "engine_error", f"worker 异常：归约出错；{TRUNCATION_CHECK_HINT}")
    assert engine.handles["x"].stopped


@pytest.mark.timeout(30)
@pytest.mark.parametrize("heartbeat_s", [0, 0.05], ids=["no-reader-thread", "reader-thread"])
@pytest.mark.parametrize("stage, error", [("progress-callback", "进度显示出错"), ("reduction", "归约出错")],
                         ids=["progress-callback", "reduction"])
@pytest.mark.parametrize("fails", [True, False], ids=["fails", "returns"])
def test_a_batch_abort_while_a_scope_done_is_processed_reaches_the_job(monkeypatch, fails, stage, error, heartbeat_s):
    """调度循环取到 a 的 scope_done、正在处理它时使用方第一次中断（整批中止）。处理这一条先调进度回调、再归约（`reduce_event`），
    中断在哪一段之内到达由 stage 选定。有没有处理到 scope_done 以这一条处理完为准，整批中止与截断时的仲裁看的是同一个视图（ADR 0034 机制二
    「终结函数与真值表」stop_reason 条；ADR 0042 决策七第 1 条：处理中途出错的那一条不参与判定）。这一条还没有处理完，整批中止落到 a
    上，落定中止并发出停止请求，那一段等到这次停止请求才往下走。那一段随后抛错的（归约在第一次改写之前），判定跟随这次中止；照常返回
    的，之后的干净退出内容完整，判 passed。取到 scope_done 即算处理到、截断时的仲裁却按处理完判的实现，整批中止不落定也不发停止请求，
    截断时再取中止，判定与实际停下 worker 的决定不符；两个决定方都按取到即算的实现取 fault，记成 error。只把置上「已处理到
    scope_done」的标志提前到归约之前的实现，进度回调之内的中断照常落定，归约之内的中断不落定、不发停止请求，归约随后出错时取
    fault，记成 error。起不起读线程结果相同。"""
    import gherkai_core.schedule as sch

    processing, first_handled = threading.Event(), threading.Event()
    handle = _SlowStopHandle(released=True)
    stop_sent_while_processing: list[bool] = []

    def hold() -> None:
        """处理 a 的 scope_done 的那一段之内：等第一次中断处置完，记下这时停止请求是否已经发出；fails 时随后抛错。"""
        processing.set()
        assert first_handled.wait(10.0)
        stop_sent_while_processing.append(handle.stopping.wait(2.0))
        if fails:
            raise RuntimeError(error)

    class _Sink(CollectSink):
        def __call__(self, job, event) -> None:
            if stage == "progress-callback" and isinstance(event, ScopeDone):
                hold()
            super().__call__(job, event)

    if stage == "reduction":
        real_reduce = sch.reduce_event

        def reduce_event(event, result, scenario_status, timing, now) -> None:
            if isinstance(event, ScopeDone):
                hold()  # 在第一次改写之前
            real_reduce(event, result, scenario_status, timing, now)

        monkeypatch.setattr(sch, "reduce_event", reduce_event)

    def on_interrupt(level: int) -> None:
        first_handled.set()

    def gen(_job):
        yield ScopeStarted(scope_id="a")
        yield from _passing_events("a", "a:0")

    res = schedule(_rm([_job("a")]), lambda _name: _HandleEngine({"a": (handle, gen)}), _Sink(),
                   opts=ScheduleOpts(max_concurrency=1, heartbeat_interval_s=heartbeat_s, grace_period_s=1.0, interrupt_poll_s=0.02,
                                     interrupt=lambda: 1 if processing.is_set() else 0, on_interrupt=on_interrupt))
    jr = res.results[0]
    if fails:
        # 这一条按截断处理、不参与判定，判定跟随已落定的中止，说明接截断的事实与核对提示；终结之前补发一次停止请求
        expected = (Status.ABORTED, None, f"收到中断信号：本 job 被中止；事件流被截断：worker 异常：{error}；{TRUNCATION_CHECK_HINT}")
        graces = [1.0, 1.0]
    else:
        # 照常返回、a 之后干净退出：内容完整，停止原因不改判
        expected, graces = (Status.PASSED, None, None), [1.0]
    assert (jr.status, jr.error_type, jr.message) == expected
    assert (stop_sent_while_processing, handle.graces) == ([True], graces)


def test_stop_all_decides_for_every_worker_before_any_blocking_stop():
    """fail-fast 批量中止：先对全部运行中的 worker 落定停止原因、再发停止请求。真 stop() 会阻塞到宽限到点，边落定边停会让前一个 worker
    消耗的宽限把后一个的仲裁推到它的 deadline 之后、把本该的 ABORTED 记成 timeout。这里让假 stop() 把假时钟推过所有 deadline。"""
    clock = _FakeTime()
    seen = {"v1": threading.Event(), "v2": threading.Event()}

    def crash_gen(job):
        yield ScenarioStarted(scenario_id="c:0")
        seen["v1"].wait(5)
        seen["v2"].wait(5)
        raise RuntimeError("crash job 崩了")

    def on_event(scope_id, i):
        if scope_id in seen:
            seen[scope_id].set()

    engine = FakeEngine({"v1": [ScopeStarted(scope_id="v1")], "v2": [ScopeStarted(scope_id="v2")], "c": crash_gen},
                        on_event=on_event, tail_after_stop={"v1": [], "v2": []},
                        # 模拟 victim 的 stop() 阻塞消耗的宽限：越过所有 deadline（crash job 自己收尾的 stop 不算，它发生在批量中止之前）
                        on_stop=lambda scope: scope.startswith("v") and clock.jump(1000.0))
    res = schedule(_rm([_job("v1", timeout_s=50.0), _job("v2", timeout_s=50.0), _job("c")]), FakeResolver(engine), CollectSink(),
                   opts=clock.opts(max_concurrency=3, fail_fast=True, heartbeat_interval_s=0, grace_period_s=1.0))
    by = {jr.scope_id: (jr.status, jr.error_type) for jr in res.results}
    assert by["v1"] == (Status.ABORTED, None) and by["v2"] == (Status.ABORTED, None), by


def test_generic_exception_arbitrates_before_blocking_stop():
    """普通异常分支先按首次仲裁落定、再发停止请求：停止前已成立的 abort 不被停止期间越过的 deadline 改成 timeout。判定出自中止，说明
    在中止那一句之后接截断的事实与核对提示（ADR 0034 机制二「事件流被截断过时无论判定为何」条）。"""
    import gherkai_core.schedule as sch

    clock = _FakeTime()
    captured = {}
    orig = sch._Worker.__init__

    def spy(self, *a, **kw):
        orig(self, *a, **kw)
        captured["w"] = self

    def gen(job):  # 零事件：这个 run 已被中止，随后事件流以普通异常断掉
        captured["w"].abort_flag.set()
        raise RuntimeError("解析失败")

    engine = FakeEngine({"x": gen}, on_stop=lambda scope: clock.jump(1000.0))
    sch._Worker.__init__ = spy
    try:
        res = schedule(_rm([_job("x", timeout_s=50.0)]), FakeResolver(engine), CollectSink(),
                       opts=clock.opts(max_concurrency=1, heartbeat_interval_s=0.05, grace_period_s=1.0))
    finally:
        sch._Worker.__init__ = orig
    jr = res.results[0]
    assert (jr.status, jr.error_type) == (Status.ABORTED, None) and engine.handles["x"].stopped
    assert jr.message == f"fail-fast：其他 job 失败，本 job 被中止；事件流被截断：worker 异常：解析失败；{TRUNCATION_CHECK_HINT}"


# ---- 事件流出异常而决定停止的那一刻即首次停止决定（ADR 0034 机制二、ADR 0042 决策七第 1 条）----
# 停止较慢的 worker：决定停止之后、worker 退出之前到来的全体停止与跨过的截止时刻，都不改写那一刻落定的停止原因。先后由句柄与生成函数里
# 的事件固定，不靠睡眠：a 的事件流出异常，停止请求阻塞住；这之后才有 b 出错、使用方中断或停手信号；全体停止发给哨兵 c 的停止请求放行
# a。c 收到停止请求时，全体停止对每个 worker 的落定都已做完（先全部落定、再发停止请求，见 test_stop_all_decides_for_every_worker_before
# _any_blocking_stop）。心跳关闭：c 的事件循环只会被全体停止叫醒，不会自己看到中止标志、提前放行 a。

def _stream_failure(kind: str) -> Exception:
    """a 的事件流抛出的异常，与子进程 adapter 抛出的类型相同：事件写不进事件库，或事件行解析不出。"""
    if kind == "write-failed":
        return EventRecordWriteFailed("a", OSError(28, "No space left on device"))
    return EventLineUnparseable("a", ValueError("事件行不是 JSON"))


# 两种异常各自给出的说明：判定出自截断，决定判定的那一句是异常自带的整句（事件写不进时是那一句提醒，解析不出时是「worker 异常：」
# 加原错误），之后接核对提示（ADR 0034 机制二「事件流被截断过时无论判定为何」条）。改期望的原因：核对提示原先写在事件写不进的那一句
# 里，不合协议的截断带不上它，现在由「事件流被截断过」这一事实决定、两种截断都带
_STREAM_FAILURE_MESSAGE = {
    "write-failed": f"{EventRecordWriteFailed('a', OSError(28, 'No space left on device'))}；{TRUNCATION_CHECK_HINT}",
    "bad-line": f"worker 异常：事件行不是 JSON；{TRUNCATION_CHECK_HINT}",
}
_STREAM_FAILURE_KINDS = pytest.mark.parametrize("failure", list(_STREAM_FAILURE_MESSAGE))


class _SlowStopHandle:
    """停止较慢的 worker 的句柄。带宽限的停止请求先调钩子 on_stop、再置位 stopping，然后阻塞到 released 被置位（至多 10 秒）；零宽限的
    停止请求（使用方再次中断时的强制结束）当场置位 released。released=True 的句柄不阻塞。graces 记下每次停止请求的宽限。"""

    def __init__(self, on_stop=None, *, released: bool = False) -> None:
        self.stopping = threading.Event()
        self.released = threading.Event()
        if released:
            self.released.set()
        self.graces: list[float] = []
        self._on_stop = on_stop

    def stop(self, grace_period_s: float) -> None:
        self.graces.append(grace_period_s)
        if grace_period_s == 0.0:
            self.released.set()
        if not self.stopping.is_set():
            if self._on_stop is not None:
                self._on_stop()
            self.stopping.set()
        self.released.wait(10.0)


class _HandleEngine:
    """每个 scope 一个句柄与一个事件生成函数；生成函数可以等别的 job 的句柄上的事件。"""

    def __init__(self, scripts: dict) -> None:
        self.scripts = scripts

    def run_scope(self, job):
        handle, gen = self.scripts[job.scope_id]
        return handle, gen(job)


def _failing_a(failure: str, *, on_stop=None, device: bool = False, after: threading.Event | None = None,
               after_done: bool = False):
    """a：交出 scope 开始（设备 job 写不进的恰是第一条会话开启事件，一条也不交出）之后事件流抛出 failure，停止请求阻塞住；给了 after
    时先等它置位（至多 10 秒）再抛出。after_done 时先交出一个通过的 scenario 与 scope_done（内容已完整），出异常的是 scope_done 之后
    的下一条。返回 (句柄, 生成函数)。"""
    handle = _SlowStopHandle(on_stop)

    def gen(_job):
        if after is not None:
            after.wait(10.0)
        if not device:
            yield ScopeStarted(scope_id="a")
        if after_done:
            yield from _passing_events("a", "a:0")
        raise _stream_failure(failure)

    return handle, gen


def _sentinel_c(a: _SlowStopHandle, *, started: threading.Event | None = None):
    """哨兵 c：一直执行到收到停止请求，它的停止请求放行 a，之后干净退出。返回 (句柄, 生成函数, c 已在执行的事件)。"""
    handle = _SlowStopHandle(a.released.set, released=True)
    started = started if started is not None else threading.Event()

    def gen(_job):
        started.set()  # 生成函数开始执行时 c 的句柄已经返回：全体停止看得到它
        yield ScopeStarted(scope_id="c")
        handle.stopping.wait(10.0)

    return handle, gen, started


def _fail_fast_after_a_stops(failure: str, *, on_a_stop=None, device: bool = False, after_done: bool = False):
    """a 的事件流出异常、停止请求阻塞住；b 等 a 的停止请求到了、c 也已在执行时以退出码 3 结束（给了 fail-fast 时引起全体停止）；c 的
    停止请求放行 a。after_done 见 `_failing_a`。返回 (引擎, a 的句柄)。"""
    a, a_gen = _failing_a(failure, on_stop=on_a_stop, device=device, after_done=after_done)
    c, c_gen, c_started = _sentinel_c(a)

    def b_gen(_job):
        yield ScopeStarted(scope_id="b")
        a.stopping.wait(10.0)
        c_started.wait(10.0)
        raise WorkerExitError(3, "worker 退出码 3")

    return _HandleEngine({"a": (a, a_gen), "b": (_SlowStopHandle(released=True), b_gen), "c": (c, c_gen)}), a


@pytest.mark.timeout(30)
@_STREAM_FAILURE_KINDS
def test_fail_fast_after_a_stream_failure_keeps_the_failure_verdict(failure):
    """a 的事件流出异常，停止请求还没有完成时 b 以非零退出码结束，给了 fail-fast：a 仍是 error、engine_error 与那一句说明，不被改判为
    「fail-fast：其他 job 失败」；b 照常是 error，仍在执行的 c 照常被中止。"""
    engine, a = _fail_fast_after_a_stops(failure)
    res = schedule(_rm([_job("a"), _job("b"), _job("c")]), lambda _name: engine, CollectSink(),
                   opts=ScheduleOpts(max_concurrency=3, fail_fast=True, heartbeat_interval_s=0, grace_period_s=1.0))
    by = {jr.scope_id: jr for jr in res.results}
    assert (by["a"].status, by["a"].error_type, by["a"].message) == (Status.ERROR, "engine_error", _STREAM_FAILURE_MESSAGE[failure])
    assert (by["b"].status, by["b"].error_type) == (Status.ERROR, "engine_error")
    assert (by["c"].status, by["c"].message) == (Status.ABORTED, "fail-fast：其他 job 失败，本 job 被中止")
    assert a.graces == [1.0]  # a 只收到它自己那一次停止请求，全体停止没有再停它一次


@pytest.mark.timeout(30)
@_STREAM_FAILURE_KINDS
def test_a_stream_failure_after_scope_done_keeps_the_failure_verdict_under_fail_fast(failure):
    """a 交出 scope_done 之后事件流出异常（scope_done 之后的下一条写不进，或下一行解析失败），停止请求还没有完成时 b 以非零退出码
    结束、给了 fail-fast：退出信息未知，不算内容完整（ADR 0034 机制二「进程终止优先于内容完整」），决定停止的那一刻照样落定，a 仍是
    error、engine_error 与那一句说明，不被改判为「fail-fast：其他 job 失败」。事件写不进时，后台同一先后的退出记录是退出码未知、
    原因是同一句，投影经终结函数给出的也是这一个判定（ADR 0042 决策七第 1 条）。"""
    engine, a = _fail_fast_after_a_stops(failure, after_done=True)
    res = schedule(_rm([_job("a"), _job("b"), _job("c")]), lambda _name: engine, CollectSink(),
                   opts=ScheduleOpts(max_concurrency=3, fail_fast=True, heartbeat_interval_s=0, grace_period_s=1.0))
    by = {jr.scope_id: jr for jr in res.results}
    assert (by["a"].status, by["a"].error_type, by["a"].message) == (Status.ERROR, "engine_error", _STREAM_FAILURE_MESSAGE[failure])
    assert (by["b"].status, by["b"].error_type) == (Status.ERROR, "engine_error")
    assert (by["c"].status, by["c"].message) == (Status.ABORTED, "fail-fast：其他 job 失败，本 job 被中止")
    assert a.graces == [1.0]  # a 只收到它自己那一次停止请求，全体停止没有再停它一次


@pytest.mark.timeout(30)
@_STREAM_FAILURE_KINDS
def test_a_cutoff_crossed_while_stopping_does_not_turn_a_stream_failure_into_a_timeout(failure):
    """a 的预算 2 秒、事件流在截止时刻之前出异常；停止期间截止时刻过去，随后 b 以非零退出码结束、给了 fail-fast：全体停止再看 a 时截止
    时刻已过，a 仍是 error、engine_error 与那一句说明，不是超时。"""
    ft = _FakeTime()
    engine, _a = _fail_fast_after_a_stops(failure, on_a_stop=lambda: ft.jump(1000.0))
    res = schedule(_rm([_job("a", timeout_s=2.0), _job("b"), _job("c")]), lambda _name: engine, CollectSink(),
                   opts=ft.opts(max_concurrency=3, fail_fast=True, heartbeat_interval_s=0, grace_period_s=1.0))
    a = next(jr for jr in res.results if jr.scope_id == "a")
    assert (a.status, a.error_type, a.message) == (Status.ERROR, "engine_error", _STREAM_FAILURE_MESSAGE[failure])


@pytest.mark.timeout(30)
@_STREAM_FAILURE_KINDS
def test_a_stream_failure_after_the_cutoff_is_a_timeout(failure):
    """决定停止的那一刻已过截止时刻的照现有规则按超时：a 的预算 2 秒，截止时刻过去之后事件流才出异常，a 是 error 加 timeout；说明是
    超时那一句，之后接截断的事实（引导语加截断的那一句）与核对提示。"""
    ft = _FakeTime()
    handle = _SlowStopHandle(released=True)

    def gen(_job):
        yield ScopeStarted(scope_id="a")
        ft.jump(1000.0)
        raise _stream_failure(failure)

    res = schedule(_rm([_job("a", timeout_s=2.0)]), lambda _name: _HandleEngine({"a": (handle, gen)}), CollectSink(),
                   opts=ft.opts(max_concurrency=1, heartbeat_interval_s=0, grace_period_s=1.0))
    jr = res.results[0]
    cut = str(_stream_failure(failure))
    assert (jr.status, jr.error_type, jr.message) == (Status.ERROR, "timeout",
                                                      f"job 超时（预算 2s，已中止）；事件流被截断：{cut}；{TRUNCATION_CHECK_HINT}")


@pytest.mark.timeout(30)
@_STREAM_FAILURE_KINDS
def test_an_interrupt_while_stopping_does_not_turn_a_stream_failure_into_an_abort(failure):
    """只有一个 job：事件流出异常、停止请求还没有完成时使用方按了一次 Ctrl-C。a 仍是 error、engine_error 与那一句说明，不是「收到中断
    信号」；中断照常被处置（on_interrupt 收到 1）。中断处置完之后才放行 a 的停止。"""
    a, gen = _failing_a(failure)
    levels: list[int] = []

    def on_interrupt(level: int) -> None:
        levels.append(level)
        a.released.set()

    res = schedule(_rm([_job("a")]), lambda _name: _HandleEngine({"a": (a, gen)}), CollectSink(),
                   opts=ScheduleOpts(max_concurrency=1, heartbeat_interval_s=0, grace_period_s=1.0, interrupt_poll_s=0.02,
                                     interrupt=lambda: 1 if a.stopping.is_set() else 0, on_interrupt=on_interrupt))
    jr = res.results[0]
    assert (jr.status, jr.error_type, jr.message) == (Status.ERROR, "engine_error", _STREAM_FAILURE_MESSAGE[failure])
    assert levels == [1] and a.graces == [1.0]


@pytest.mark.timeout(30)
@_STREAM_FAILURE_KINDS
def test_a_second_interrupt_still_forces_the_stop_and_keeps_the_stream_failure_verdict(failure):
    """停止请求还没有完成时使用方连按两次 Ctrl-C：强制结束照常生效（a 收到零宽限的停止请求，阻塞的停止由它放行），强制结束之后 a 仍是
    error、engine_error 与那一句说明。"""
    a, gen = _failing_a(failure)
    levels: list[int] = []
    res = schedule(_rm([_job("a")]), lambda _name: _HandleEngine({"a": (a, gen)}), CollectSink(),
                   opts=ScheduleOpts(max_concurrency=1, heartbeat_interval_s=0, grace_period_s=1.0, interrupt_poll_s=0.02,
                                     interrupt=lambda: 2 if a.stopping.is_set() else 0, on_interrupt=levels.append))
    jr = res.results[0]
    assert levels == [1, 2] and a.graces[0] == 1.0 and 0.0 in a.graces
    assert (jr.status, jr.error_type, jr.message) == (Status.ERROR, "engine_error", _STREAM_FAILURE_MESSAGE[failure])


@pytest.mark.timeout(30)
@_STREAM_FAILURE_KINDS
def test_finding_the_run_ended_elsewhere_while_stopping_does_not_turn_a_stream_failure_into_an_abort(failure):
    """事件流出异常、停止请求还没有完成时发现 run 已在别处结束（停手信号在 a 的停止请求到达时发出）：全体停止中止了 c，a 仍是 error、
    engine_error 与那一句说明。"""
    record = _FakeRecord()
    c_started = threading.Event()
    a, a_gen = _failing_a(failure, on_stop=record.ended.set, after=c_started)  # c 已在执行之后 a 才出异常：c 不会因停手信号而没有启动
    c, c_gen, c_started = _sentinel_c(a, started=c_started)
    engine = _HandleEngine({"a": (a, a_gen), "c": (c, c_gen)})
    res = schedule(_rm([_job("a"), _job("c")]), lambda _name: engine, CollectSink(),
                   opts=ScheduleOpts(max_concurrency=2, heartbeat_interval_s=0, grace_period_s=1.0, interrupt_poll_s=0.02,
                                     record=record))
    by = {jr.scope_id: jr for jr in res.results}
    assert (by["a"].status, by["a"].error_type, by["a"].message) == (Status.ERROR, "engine_error", _STREAM_FAILURE_MESSAGE[failure])
    assert (by["c"].status, by["c"].message) == (Status.ABORTED, ENDED_ELSEWHERE_ABORT_MESSAGE)
    assert res.stopped_by == "ended-elsewhere"


@pytest.mark.timeout(30)
def test_a_device_job_whose_session_opened_event_cannot_be_recorded_keeps_the_console_reminder_under_fail_fast():
    """设备 job 写不进的恰是会话开启事件（这个会话不在记录里），停止期间另一个 job 出错、给了 fail-fast：它仍是 error 与写不进的那一句，
    说明里到控制台核对会话的提醒还在；会话清单为空，两个计量键是 0 与 0（只含记到的会话）。"""
    engine, _a = _fail_fast_after_a_stops("write-failed", device=True)
    res = schedule(_rm([_job("a", device="android"), _job("b"), _job("c")]), lambda _name: engine, CollectSink(),
                   opts=ScheduleOpts(max_concurrency=3, fail_fast=True, heartbeat_interval_s=0, grace_period_s=1.0))
    a = next(jr for jr in res.results if jr.scope_id == "a")
    assert (a.status, a.error_type, a.message) == (Status.ERROR, "engine_error", _STREAM_FAILURE_MESSAGE["write-failed"])
    assert "需要时请到控制台核对" in a.message
    assert (a.sessions, a.device_observed_s, a.device_observed_missing) == ([], 0.0, 0)


# ---- 前台的截断由调度循环取到它的那一刻落定（ADR 0034 机制二「事件流截断」小节「停止原因由在现场作决定的一方当场记下」条）----
# reader 线程只搬事件，读到截断时把异常排进队列。先后由事件固定：调度循环停在一条事件的 sink 回调里，回调等 reader 线程结束（它把异常
# 放进队列之后即返回）或按需越过截止时刻，回调返回之后调度循环才取到队列里的条目。

_BAD_LINE = "worker 异常：事件行不是 JSON"  # 下面各用例的坏行解析不出时截断的那一句


def _bad_line(scope_id: str) -> EventLineUnparseable:
    """子进程 adapter 读到一行不是 JSON 的东西时抛出的异常。"""
    return EventLineUnparseable(scope_id, ValueError("事件行不是 JSON"))


def _wait_reader_done(scope_id: str, timeout_s: float = 10.0) -> None:
    """等这个 job 的 reader 线程结束（至多 timeout_s 秒）：它把事件流里的异常放进队列之后即返回，结束即说明那条异常已排在队列里。"""
    name = f"gherkai-events-{scope_id}"
    deadline = time.monotonic() + timeout_s
    while any(t.name == name for t in threading.enumerate()):
        assert time.monotonic() < deadline, "reader 线程没有结束"
        time.sleep(0.005)


@pytest.mark.timeout(30)
@pytest.mark.parametrize("order", ["queued-taken-cutoff", "queued-cutoff-taken", "cutoff-queued-taken"])
def test_a_truncation_is_settled_when_the_scheduler_takes_it_not_when_the_reader_queues_it(order):
    """读到截断的 reader 线程只把异常排进队列，停止原因由调度循环取到它的那一刻落定（ADR 0034 机制二「事件流截断」小节「停止原因由在
    现场作决定的一方当场记下」条前台一项）。三种先后由 sink 回调固定：调度循环停在 scenario_started 的回调里，回调等 reader 线程把异常
    放进队列（截止之前、或先越过截止时刻再等），回调返回之后调度循环取到异常。
    - 入队、取出、越过截止（截止时刻在停止请求的宽限里才越过）：worker 异常，说明是截断那一句加核对提示；
    - 入队、越过截止、取出：超时，说明是超时那一句之后接截断的事实与核对提示。后台在读到坏行的那一刻落定、记 worker 异常，这是两边已
      接受的发现时延（同一小节「方式固有的差别」）；
    - 越过截止、入队、取出：超时，说明同上。
    三种都只有一次停止请求，由调度循环在取到异常之后发出；截断之前确认停止的会话照常记为已确认，说明不带释放提示。"""
    ft = _FakeTime()
    crossed = threading.Event()

    def cross() -> None:
        ft.jump(1000.0)
        crossed.set()

    handle = _SlowStopHandle(cross if order == "queued-taken-cutoff" else None, released=True)

    def gen(_job):
        yield SessionOpened(scope_id="q", name="n", origin="created", session_id="arn:n")
        yield ScopeStarted(scope_id="q", session_id="arn:n")
        yield SessionClosed(scope_id="q", name="n", release="confirmed", session_id="arn:n", observed_s=2.0)
        yield ScenarioStarted(scenario_id="q:0")
        if order == "cutoff-queued-taken":
            assert crossed.wait(10.0)
        raise _bad_line("q")

    class _Sink(CollectSink):
        def __call__(self, job, event) -> None:
            super().__call__(job, event)
            if not isinstance(event, ScenarioStarted):
                return
            if order == "cutoff-queued-taken":
                cross()
            _wait_reader_done("q")
            if order == "queued-cutoff-taken":
                cross()

    res = schedule(_rm([_job("q", timeout_s=2.0)]), lambda _name: _HandleEngine({"q": (handle, gen)}), _Sink(),
                   opts=ft.opts(max_concurrency=1, heartbeat_interval_s=0.05, grace_period_s=1.0))
    jr = res.results[0]
    if order == "queued-taken-cutoff":
        assert (jr.status, jr.error_type, jr.message) == (Status.ERROR, "engine_error", f"{_BAD_LINE}；{TRUNCATION_CHECK_HINT}")
    else:
        assert (jr.status, jr.error_type, jr.message) == (
            Status.ERROR, "timeout", f"job 超时（预算 2s，已中止）；事件流被截断：{_BAD_LINE}；{TRUNCATION_CHECK_HINT}")
    assert crossed.is_set()
    assert [(s.release, s.observed_s) for s in jr.sessions] == [("confirmed", 2.0)]
    assert handle.graces == [1.0]


@pytest.mark.timeout(30)
def test_legit_events_queued_ahead_of_a_truncation_are_checked_and_reduced_before_it():
    """坏行之前排着合法事件（调度循环的积压），截止时刻在调度循环取到它们之前越过：事件间检查在第一条积压的事件上落定超时并发停止
    请求，积压的事件照常归约（step_done 的用量计进 job 级合计），随后取到的截断不改写停止原因，说明在超时那一句之后接截断的事实与核对提示。后台在读到
    坏行的那一刻落定、记 worker 异常，属 ADR 0034 机制二「事件流截断」小节「方式固有的差别」所列的发现时延，这里只断言前台一侧。"""
    ft = _FakeTime()
    handle = _SlowStopHandle(released=True)

    def gen(_job):
        yield ScopeStarted(scope_id="k")
        yield ScenarioStarted(scenario_id="k:0")
        yield StepDone(scenario_id="k:0", step_index=0, status=Status.PASSED, cost=Cost(tokens=7))
        raise _bad_line("k")

    class _Sink(CollectSink):
        def __call__(self, job, event) -> None:
            super().__call__(job, event)
            if isinstance(event, ScopeStarted):
                _wait_reader_done("k")  # 其后的两条事件与异常都已排进队列
                ft.jump(1000.0)

    sink = _Sink()
    res = schedule(_rm([_job("k", timeout_s=2.0)]), lambda _name: _HandleEngine({"k": (handle, gen)}), sink,
                   opts=ft.opts(max_concurrency=1, heartbeat_interval_s=0.05, grace_period_s=1.0))
    jr = res.results[0]
    assert (jr.status, jr.error_type, jr.message) == (
        Status.ERROR, "timeout", f"job 超时（预算 2s，已中止）；事件流被截断：{_BAD_LINE}；{TRUNCATION_CHECK_HINT}")
    assert [e.type for e in sink.events] == ["scope_started", "scenario_started", "step_done"]
    assert jr.total_tokens == 7  # 积压的 step_done 归约进了 job 级合计
    # 到点时发出一次；取到截断之后 worker 可能仍在运行，终结之前再发一次
    assert handle.graces == [1.0, 1.0]


class _CountedStopHandle:
    """记下每次停止请求的宽限：第一次置 first，之后的（终结之前补发的那一次）置 again。停止请求都来自同一个 worker 线程。"""

    def __init__(self) -> None:
        self.graces: list[float] = []
        self.first, self.again = threading.Event(), threading.Event()

    def stop(self, grace_period_s: float) -> None:
        self.graces.append(grace_period_s)
        (self.first if len(self.graces) == 1 else self.again).set()


@pytest.mark.timeout(30)
@pytest.mark.parametrize("case", ["truncation-queued", "closed-queued", "truncation-after-close"])
def test_closing_the_verdict_input_at_the_drain_bound_processes_what_is_already_queued(case):
    """排空上界到点时调度循环在停止锁里关闭判定输入，关闭那一刻已在队列里的条目照常处理完再终结，之后才到的不进判定与说明（ADR 0034
    机制二「停止后继续有界消费完整事件流」条）。超时落定、停止请求发出之后，worker 收尾时先发两条事件、再发一条确认停止的
    session_closed；调度循环停在第一条的回调里，回调越过排空上界、等所需的条目排进队列，回调返回之后、取第二条之前关闭。
    - 截断异常排在队列里，前面是那条 session_closed：会话记为已确认、没有释放提示，说明在超时那一句之后接截断的事实与核对提示；
    - 队列里只有那条 session_closed（worker 之后挂着）：会话记为已确认、没有释放提示，说明不带截断；
    - 关闭之后才到（worker 在终结之前补发的停止请求之后才发出 session_closed 与坏行）：两者都不进判定，会话记为未确认、说明带释放
      提示、不带截断。
    三种的停止原因都是超时，终结之前都补发一次停止请求。到点即终结、不处理已排队条目的实现在前两种里丢掉会话的确认与截断。"""
    from gherkai_core.project import DESKTOP_RELEASE_FAILED_HINT

    ft = _FakeTime()
    handle = _CountedStopHandle()
    closed_queued = threading.Event()

    def gen(_job):
        yield SessionOpened(scope_id="z", name="n", origin="created", session_id="arn:n")
        yield ScopeStarted(scope_id="z", session_id="arn:n")
        yield ScenarioStarted(scenario_id="z:0")
        assert handle.first.wait(10.0)  # 收到停止请求之后收尾
        yield StepStarted(scenario_id="z:0", step_index=0)
        yield StepDone(scenario_id="z:0", step_index=0, status=Status.PASSED)
        if case == "truncation-after-close":
            assert handle.again.wait(10.0)
        yield SessionClosed(scope_id="z", name="n", release="confirmed", session_id="arn:n", observed_s=1.0)
        if case == "closed-queued":
            closed_queued.set()  # reader 线程已把 session_closed 放进队列、回来取下一条
            assert handle.again.wait(10.0)
            return
        raise _bad_line("z")

    class _Sink(CollectSink):
        def __call__(self, job, event) -> None:
            super().__call__(job, event)
            if isinstance(event, ScenarioStarted):
                ft.jump(1000.0)  # 越过截止时刻：下一次检查落定超时并发停止请求
            elif isinstance(event, StepStarted):
                ft.jump(1000.0)  # 越过排空上界（停止请求时刻加宽限 1 秒、再加余量 5 秒）
                if case == "truncation-queued":
                    _wait_reader_done("z")
                elif case == "closed-queued":
                    assert closed_queued.wait(10.0)

    sink = _Sink()
    res = schedule(_rm([_job("z", timeout_s=5.0)]), lambda _name: _HandleEngine({"z": (handle, gen)}), sink,
                   opts=ft.opts(max_concurrency=1, heartbeat_interval_s=0.05, grace_period_s=1.0))
    jr = res.results[0]
    timeout_message = "job 超时（预算 5s，已中止）"
    assert (jr.status, jr.error_type) == (Status.ERROR, "timeout")
    if case == "truncation-after-close":
        assert jr.message == f"{timeout_message}；{DESKTOP_RELEASE_FAILED_HINT}；未确认停止的会话：n"
        assert [s.confirmed for s in jr.sessions] == [False]
        assert "session_closed" not in [e.type for e in sink.events]
    else:
        truncation = f"；事件流被截断：{_BAD_LINE}；{TRUNCATION_CHECK_HINT}" if case == "truncation-queued" else ""
        assert jr.message == timeout_message + truncation
        assert [(s.release, s.observed_s) for s in jr.sessions] == [("confirmed", 1.0)]
        assert [e.type for e in sink.events][-3:] == ["step_started", "step_done", "session_closed"]
    assert handle.graces == [1.0, 1.0]


@pytest.mark.timeout(30)
def test_closing_the_verdict_input_fixes_its_entries_while_the_reader_keeps_queueing(monkeypatch):
    """关闭判定输入之后交出的条目在关闭的那一刻定下（ADR 0034 机制二「停止后继续有界消费完整事件流」条）：读事件的一方比调度循环快、
    调度循环每取一条它都又放进一条时，关闭之后交出的仍只是关闭时已排着的三条，接着交出关闭的哨兵，此后一直是哨兵；关闭之后 reader
    线程读到的事件与截断都不交出、不抛出。取到队列为空才停的取法会把取的同时放进来的条目一并收下，取的时间也随放的速度变长。"""
    import queue
    import types

    import gherkai_core.schedule as sch

    late_limit = 50
    late: list[str] = []

    class _ReaderOutrunsTakes(queue.Queue):
        """每取一条之前队尾先多出一条事件（至多 late_limit 条）：reader 线程在调度循环取条目的同时仍在放。"""

        def get(self, block=True, timeout=None):
            if len(late) < late_limit:
                late.append(f"late:{len(late)}")
                self.put(("ev", ScenarioStarted(scenario_id=late[-1])))
            return super().get(block, timeout)

    monkeypatch.setattr(sch, "_queue", types.SimpleNamespace(Queue=_ReaderOutrunsTakes, Empty=queue.Empty))
    resume = threading.Event()

    def events():
        for i in range(3):
            yield ScenarioStarted(scenario_id=f"q:{i}")
        assert resume.wait(10.0)
        yield ScenarioStarted(scenario_id="after-close")
        raise _bad_line("feed")

    feed = sch._heartbeat_wrap(events(), 0.05, name="gherkai-events-feed")
    deadline = time.monotonic() + 10.0
    while feed._queue.qsize() < 3:
        assert time.monotonic() < deadline, "reader 线程没有放进三条事件"
        time.sleep(0.005)
    feed.close_input()
    resume.set()
    _wait_reader_done("feed")  # 关闭之后 reader 线程读到的事件与截断都已排进队列
    taken = []
    for _ in range(late_limit + 10):
        item = next(feed)
        if item is sch._INPUT_CLOSED:
            break
        taken.append(item.scenario_id)
    assert taken == ["q:0", "q:1", "q:2"]
    assert [next(feed), next(feed)] == [sch._INPUT_CLOSED, sch._INPUT_CLOSED]


@pytest.mark.timeout(30)
@pytest.mark.parametrize("heartbeat_s", [0, 0.05], ids=["no-reader-thread", "reader-thread"])
@pytest.mark.parametrize("end", ["eof", "bad-line"])
def test_no_read_is_started_after_the_drain_bound_so_a_late_end_stays_out_of_the_verdict(monkeypatch, end, heartbeat_s):
    """处理完一条事件时已经过了排空上界、队列又是空的：调度循环在下一次读取之前查上界、关闭判定输入，不再发起可能阻塞的读取，之后
    才到的 EOF 或坏行不进判定与说明（ADR 0034 机制二「停止后继续有界消费完整事件流」条）。z 处理到 scope_done 之后越过截止时刻，催收尾
    落定超时、发停止请求；收尾发出的 session_closed 的进度回调越过排空上界。之后 worker 才结束：起读线程时由队列上的钩子固定先后——
    调度循环在过界之后新发起一次等待时才放行 worker 的结束，不发起就在终结之前补发的停止请求之后放行；不起读线程时 worker 的结束就是
    事件流的下一条。两种都是超时（预算），说明不带截断，会话已确认；终结之前补发一次停止请求。先取下一条、后查上界的实现在新等到的
    EOF 上判 passed，在坏行上多出截断的说明。"""
    import queue
    import types

    import gherkai_core.schedule as sch

    ft = _FakeTime()
    armed, release = threading.Event(), threading.Event()

    class _Handle:
        def __init__(self) -> None:
            self.graces: list[float] = []
            self.stopped = threading.Event()

        def stop(self, grace_period_s: float) -> None:
            self.graces.append(grace_period_s)
            if self.stopped.is_set():
                release.set()  # 终结之前补发的停止请求：worker 随后结束
            self.stopped.set()

    handle = _Handle()

    def gen(_job):
        yield SessionOpened(scope_id="z", name="n", origin="created", session_id="arn:n")
        yield ScopeStarted(scope_id="z", session_id="arn:n")
        yield from _passing_events("z", "z:0")
        if heartbeat_s:
            assert handle.stopped.wait(10.0)  # 收到催收尾的停止请求之后收尾
        yield SessionClosed(scope_id="z", name="n", release="confirmed", session_id="arn:n", observed_s=1.0)
        if heartbeat_s:
            assert release.wait(10.0)
        if end == "bad-line":
            raise _bad_line("z")

    class _ReleaseOnLateWait(queue.Queue):
        """过界之后调度循环在队列上新发起一次等待时，放行 worker 的结束，等 reader 线程把它放进队列再交出。"""

        def get(self, block=True, timeout=None):
            if armed.is_set() and block and not release.is_set():
                release.set()
                _wait_reader_done("z")
            return super().get(block, timeout)

    monkeypatch.setattr(sch, "_queue", types.SimpleNamespace(Queue=_ReleaseOnLateWait, Empty=queue.Empty))

    class _Sink(CollectSink):
        def __call__(self, job, event) -> None:
            super().__call__(job, event)
            if isinstance(event, ScopeDone):
                ft.jump(1000.0)  # 越过截止时刻：下一次检查催收尾
            elif isinstance(event, SessionClosed):
                ft.jump(1000.0)  # 越过排空上界（停止请求时刻加宽限 1 秒、再加余量 5 秒）
                armed.set()

    sink = _Sink()
    res = schedule(_rm([_job("z", timeout_s=5.0)]), lambda _name: _HandleEngine({"z": (handle, gen)}), sink,
                   opts=ft.opts(max_concurrency=1, heartbeat_interval_s=heartbeat_s, grace_period_s=1.0))
    jr = res.results[0]
    assert (jr.status, jr.error_type, jr.message) == (Status.ERROR, "timeout", "job 超时（预算 5s，已中止）")
    assert [(s.release, s.observed_s) for s in jr.sessions] == [("confirmed", 1.0)]
    assert [e.type for e in sink.events][-2:] == ["scope_done", "session_closed"]
    assert handle.graces == [1.0, 1.0]


@pytest.mark.timeout(30)
@pytest.mark.parametrize("heartbeat_s", [0, 0.05], ids=["no-reader-thread", "reader-thread"])
@pytest.mark.parametrize("source", ["fail-fast", "interrupt"])
def test_a_truncation_after_scope_done_is_a_worker_fault_even_after_a_batch_abort(monkeypatch, source, heartbeat_s):
    """调度循环已处理到 a 的 scope_done（a 正在释放），之后整批中止（fail-fast，或使用方第一次中断），再之后 a 发出一行不合协议的事件：
    整批中止不落到已处理到 scope_done 的 job 上（不落定、不打断释放），截断是第一个落到它身上的停止决定、截止时刻未过，取 fault——a 是
    error、engine_error，说明是截断那一句加核对提示（ADR 0034 机制二「终结函数与真值表」stop_reason 条）。按「中止标志已置即取 abort」
    的取法 a 会被记为 aborted，而停下它的是截断。仍在执行的 c 照常被中止。起不起读线程结果相同。
    先后由事件固定：c 已在执行之后 a 才交出 scope_done；调度循环处理过 a 的 scope_done（「已处理到 scope_done」的标志已置上，见
    `scope_done_processed`）之后才有整批中止；c 收到停止请求（整批中止对每个 worker 的落定都已做完）之后 a 才发出坏行。"""
    a_done, c_started = scope_done_processed(monkeypatch, "a"), threading.Event()
    a, c = _SlowStopHandle(released=True), _SlowStopHandle(released=True)

    def a_gen(_job):
        yield ScopeStarted(scope_id="a")
        assert c_started.wait(10.0)
        yield from _passing_events("a", "a:0")
        assert c.stopping.wait(10.0)
        raise _bad_line("a")

    def c_gen(_job):
        c_started.set()  # 生成函数开始执行时 c 的句柄已经返回：整批中止看得到它
        yield ScopeStarted(scope_id="c")
        c.stopping.wait(10.0)

    scripts = {"a": (a, a_gen), "c": (c, c_gen)}
    jobs = [_job("a"), _job("c")]
    opts = dict(max_concurrency=3, heartbeat_interval_s=heartbeat_s, grace_period_s=1.0)
    if source == "fail-fast":
        def b_gen(_job):
            yield ScopeStarted(scope_id="b")
            assert a_done.wait(10.0)
            raise WorkerExitError(3, "worker 退出码 3")

        scripts["b"] = (_SlowStopHandle(released=True), b_gen)
        jobs.append(_job("b"))
        opts["fail_fast"] = True
    else:
        opts.update(interrupt=lambda: 1 if a_done.is_set() else 0, interrupt_poll_s=0.02)

    res = schedule(_rm(jobs), lambda _name: _HandleEngine(scripts), CollectSink(), opts=ScheduleOpts(**opts))
    assert a_done.is_set()  # 标志确实经过测试加的那层属性置上：fail-fast 时 b 不是因为等不到它才出错
    by = {jr.scope_id: jr for jr in res.results}
    assert (by["a"].status, by["a"].error_type, by["a"].message) == (
        Status.ERROR, "engine_error", f"{_BAD_LINE}；{TRUNCATION_CHECK_HINT}")
    assert a.graces == [1.0]  # 整批中止没有停它：唯一的停止请求在调度循环取到截断之后发出
    abort_message = "fail-fast：其他 job 失败，本 job 被中止" if source == "fail-fast" else "收到中断信号：本 job 被中止"
    assert (by["c"].status, by["c"].message) == (Status.ABORTED, abort_message)


@pytest.mark.timeout(30)
@pytest.mark.parametrize("end, expected, graces", [
    # 干净退出且发了 scope_done：内容完整，落定的中止不改判
    ("exit-0", (Status.PASSED, None, None), [1.0]),
    # 以 1 退出：不算内容完整，按落定的中止判
    ("exit-1", (Status.ABORTED, None, "fail-fast：其他 job 失败，本 job 被中止"), [1.0]),
    # 发出一行坏行：同样按落定的中止判，说明后接截断的事实与核对提示；取到截断之后、终结之前补发一次停止请求
    ("bad-line", (Status.ABORTED, None,
                  f"fail-fast：其他 job 失败，本 job 被中止；事件流被截断：{_BAD_LINE}；{TRUNCATION_CHECK_HINT}"), [1.0, 1.0]),
], ids=["exit-0", "exit-1", "bad-line"])
def test_a_batch_abort_reaches_a_job_whose_scope_done_is_queued_but_not_yet_processed(end, expected, graces):
    """「有没有处理到 scope_done」按调度循环的视图判（ADR 0034 机制二「终结函数与真值表」stop_reason 条）：读线程已把 a 的 scope_done
    放进队列，调度循环还停在前一条事件（scenario_done）的 on_event 回调里，这时 b 以非零退出码结束、给了 fail-fast。a 按内容不完整算，
    整批中止落到它上面（a 收到停止请求），之后 a 以不同方式结束，判定见参数。按读线程的视图判的实现会跳过 a，a 收不到停止请求。
    先后由事件固定：a 的生成函数在 scope_done 之后恢复执行时，scope_done 已在队列里；回调等到这一刻才放行 b，之后等 a 收到停止请求。
    调度循环停在回调里、不作事件间检查，a 的停止请求只能来自整批中止。阻塞放在 on_event 回调里、不放在进度回调（sink）里：进度回调
    持有全体 worker 共用的锁，阻塞在那里会挡住 b。"""
    queued, a_in_callback = threading.Event(), threading.Event()
    a, b = _SlowStopHandle(released=True), _SlowStopHandle(released=True)

    def a_gen(_job):
        yield ScopeStarted(scope_id="a")
        yield from _passing_events("a", "a:0")
        queued.set()  # 生成函数在 scope_done 之后恢复执行：读线程已把 scope_done 放进队列
        assert a.stopping.wait(10.0)
        if end == "exit-1":
            raise WorkerExitError(1, "worker 退出码 1")
        if end == "bad-line":
            raise _bad_line("a")

    def b_gen(_job):
        yield ScopeStarted(scope_id="b")
        assert a_in_callback.wait(10.0)
        raise WorkerExitError(3, "worker 退出码 3")

    def on_event(job, event) -> None:
        if job.scope_id == "a" and isinstance(event, ScenarioDone):
            assert queued.wait(10.0)
            a_in_callback.set()
            assert a.stopping.wait(10.0), "整批中止没有落到 a 上"

    res = schedule(_rm([_job("a"), _job("b")]), lambda _name: _HandleEngine({"a": (a, a_gen), "b": (b, b_gen)}), CollectSink(),
                   on_event=on_event,
                   opts=ScheduleOpts(max_concurrency=2, fail_fast=True, heartbeat_interval_s=0.05, grace_period_s=1.0))
    jr = next(r for r in res.results if r.scope_id == "a")
    assert (jr.status, jr.error_type, jr.message) == expected
    assert a.graces == graces


@pytest.mark.timeout(30)
@pytest.mark.parametrize("heartbeat_s", [0, 0.05], ids=["no-reader-thread", "reader-thread"])
@pytest.mark.parametrize("source", ["fail-fast", "interrupt"])
def test_a_batch_abort_reaches_a_retry_attempt_after_the_previous_attempt_sent_scope_done(source, heartbeat_s):
    """「调度循环已处理到 scope_done」只算这一次尝试的（ADR 0034 机制二「终结函数与真值表」stop_reason 条）：a 的第一次尝试交出 scope
    开始与 scope_done（没有 step_done）之后以 80 退出，是会话未起的 network_error，job 级重试；第二次尝试还没有交出 scope_done 时遇到
    整批中止（b 以非零退出码结束、给了 fail-fast，或使用方第一次中断）。中止落到第二次尝试上：aborted，说明是中止的那一句，第二次尝试
    的句柄收到一次停止请求，第一次的没有收到。带着上一次尝试的标志时，整批中止会跳过第二次尝试，事件间检查也不把中止落到它上面。
    起不起读线程结果相同。
    先后由事件固定：第二次尝试的生成函数交出 scope 开始、恢复执行之后才有整批中止（不起读线程时，调度循环这时已处理完这一条、正在等
    下一条，只有整批中止能停下它）；第二次尝试收到停止请求之后才结束。"""
    resumed = threading.Event()
    first, again = _SlowStopHandle(released=True), _SlowStopHandle(released=True)

    def first_attempt(_job):
        yield ScopeStarted(scope_id="a")
        yield ScopeDone(scope_id="a")
        raise WorkerExitError(80, "worker 退出码 80")

    def second_attempt(_job):
        yield ScopeStarted(scope_id="a")
        resumed.set()
        assert again.stopping.wait(10.0)

    attempts = [(first, first_attempt), (again, second_attempt)]

    class _RetryEngine(_HandleEngine):
        def run_scope(self, job):  # a 每起一次 worker，取下一次尝试的句柄与生成函数
            if job.scope_id != "a":
                return super().run_scope(job)
            handle, gen = attempts.pop(0)
            return handle, gen(job)

    scripts: dict = {}
    jobs = [_job("a")]
    opts = dict(max_concurrency=2, network_retry=1, retry_sleep=lambda _s: None, heartbeat_interval_s=heartbeat_s,
                grace_period_s=1.0)
    if source == "fail-fast":
        def b_gen(_job):
            yield ScopeStarted(scope_id="b")
            assert resumed.wait(10.0)
            raise WorkerExitError(3, "worker 退出码 3")

        scripts["b"] = (_SlowStopHandle(released=True), b_gen)
        jobs.append(_job("b"))
        opts["fail_fast"] = True
    else:
        opts.update(interrupt=lambda: 1 if resumed.is_set() else 0, interrupt_poll_s=0.02)

    res = schedule(_rm(jobs), lambda _name: _RetryEngine(scripts), CollectSink(), opts=ScheduleOpts(**opts))
    jr = next(r for r in res.results if r.scope_id == "a")
    abort_message = "fail-fast：其他 job 失败，本 job 被中止" if source == "fail-fast" else "收到中断信号：本 job 被中止"
    assert attempts == []  # 起了两次 worker
    assert (jr.status, jr.error_type, jr.message) == (Status.ABORTED, None, abort_message)
    assert (first.graces, again.graces) == ([], [1.0])


@pytest.mark.timeout(30)
def test_a_truncation_after_scope_done_and_the_cutoff_follows_the_timeout_settled_when_hurrying():
    """调度循环处理到 scope_done 之后截止时刻到点：同样落定 timeout 并催收尾（ADR 0034 机制二「内容完整后停止原因不改判」）；worker 收尾
    时发出一行不合协议的事件，退出码未知、不算内容完整，判定跟随已落定的超时：error、timeout，说明在超时那一句之后接截断的事实与核对
    提示。同一情形干净退出时仍为 passed（test_deadline_after_scope_done_hurries_exit_but_keeps_verdict）。"""
    ft = _FakeTime()
    handle = _SlowStopHandle(released=True)

    def gen(_job):
        yield ScopeStarted(scope_id="p")
        yield from _passing_events("p", "p:0")
        assert handle.stopping.wait(10.0)
        raise _bad_line("p")

    res = schedule(_rm([_job("p", timeout_s=5.0)]), lambda _name: _HandleEngine({"p": (handle, gen)}), _JumpSink(ft, ScopeDone),
                   opts=ft.opts(max_concurrency=1, heartbeat_interval_s=0.05, grace_period_s=1.0))
    jr = res.results[0]
    assert (jr.status, jr.error_type, jr.message) == (
        Status.ERROR, "timeout", f"job 超时（预算 5s，已中止）；事件流被截断：{_BAD_LINE}；{TRUNCATION_CHECK_HINT}")
    assert handle.graces == [1.0, 1.0]  # 催收尾的那一次；取到截断之后终结之前再发一次


@pytest.mark.timeout(30)
@pytest.mark.parametrize("kill", ["sigkill", "half-line"])
def test_a_forced_stop_settles_the_abort_of_a_releasing_job_before_the_zero_grace_stop(monkeypatch, kill):
    """使用方连按两次中断时 a 已处理到 scope_done、正在释放：第一次中断（整批中止）不落到它上面；再次中断的强制停止先在它的停止锁里
    落定中止、再发零宽限的停止（ADR 0034 机制二「终结函数与真值表」stop_reason 条）。强杀之后 worker 以 -9 退出，或强杀截出半行（一行
    不合协议的事件），判定都跟随这次落定：aborted，说明是中断那一句，截出半行的另接截断的事实与核对提示。不先落定的实现在截出半行时
    按「已处理到 scope_done 的 job 被截断」记成 error，同一次操作两种结果。两次中断在「已处理到 scope_done」的标志置上之后才到（见
    `scope_done_processed`）。"""
    import gherkai_core.schedule as sch

    captured = {}
    orig = sch._Worker.__init__

    def spy(self, *a, **kw):
        orig(self, *a, **kw)
        captured["w"] = self

    monkeypatch.setattr(sch._Worker, "__init__", spy)
    a_done, forced = scope_done_processed(monkeypatch, "a"), threading.Event()
    graces: list[float] = []
    reason_at_force: list[str] = []

    class _Handle:
        def stop(self, grace_period_s: float) -> None:
            graces.append(grace_period_s)
            if grace_period_s == 0.0 and not forced.is_set():
                reason_at_force.append(captured["w"]._stop_reason)  # 零宽限的停止发出时这个 job 的停止原因
                forced.set()

    def gen(_job):
        yield ScopeStarted(scope_id="a")
        yield from _passing_events("a", "a:0")
        assert forced.wait(10.0)
        if kill == "sigkill":
            raise WorkerExitError(-9, "worker 被强杀")
        raise _bad_line("a")

    levels: list[int] = []
    res = schedule(_rm([_job("a")]), lambda _name: _HandleEngine({"a": (_Handle(), gen)}), CollectSink(),
                   opts=ScheduleOpts(max_concurrency=1, heartbeat_interval_s=0.05, grace_period_s=1.0, interrupt_poll_s=0.02,
                                     interrupt=lambda: 2 if a_done.is_set() else 0, on_interrupt=levels.append))
    jr = res.results[0]
    assert levels == [1, 2] and reason_at_force == ["abort"]
    truncation = "" if kill == "sigkill" else f"；事件流被截断：{_BAD_LINE}；{TRUNCATION_CHECK_HINT}"
    assert (jr.status, jr.error_type, jr.message) == (Status.ABORTED, None, "收到中断信号：本 job 被中止" + truncation)
    # 第一次中断没有停它；截出半行时终结之前补发的那一次同样是零宽限
    assert graces == ([0.0] if kill == "sigkill" else [0.0, 0.0])


_EXIT_1_MESSAGE = "worker 非正常退出（退出码 1；事件流里没有失败原因——详见 worker 日志）"


@pytest.mark.timeout(30)
@pytest.mark.parametrize("heartbeat_s", [0, 0.05], ids=["no-reader-thread", "reader-thread"])
@pytest.mark.parametrize("case, expected, levels_seen, graces_seen, reason_seen", [
    # 处理到 scope_done、第一次中断之后 a 自己以 1 退出；调度循环观察到退出之后才到的再次中断不落定，判定照它的退出给，零宽限的停止
    # 照发（清理进程组）
    ("force-after-exit", (Status.ERROR, "engine_error", _EXIT_1_MESSAGE), [1, 2], [0.0], "none"),
    # 没有 scope_done、自己以 1 退出；调度循环观察到退出之后才到的第一次中断（整批中止）不落定、不发停止请求
    ("batch-abort-after-exit", (Status.ERROR, "engine_error", _EXIT_1_MESSAGE), [1], [], "none"),
    # 相反的先后：再次中断的强制停止在先、落定中止，退出码 1 在后，判定跟随这次落定
    ("force-before-exit", (Status.ABORTED, None, "收到中断信号：本 job 被中止"), [1, 2], [0.0], "abort"),
], ids=["force-after-exit", "batch-abort-after-exit", "force-before-exit"])
def test_a_stop_after_the_scheduler_saw_the_worker_exit_settles_nothing(monkeypatch, case, expected, levels_seen, graces_seen,
                                                                         reason_seen, heartbeat_s):
    """调度循环一旦观察到这一次尝试的 worker 已经退出（拿到退出码），之后到来的强制停止与整批中止不再给它落定停止原因，判定照它的
    退出给（ADR 0034 机制二「终结函数与真值表」stop_reason 条：强制停止落到还没有结束的 worker 上）。先后由钩子固定：观察到退出之后
    的两种，钩在终结函数上，在那里触发这次中断、等它处置完（零宽限的停止已发出，或第一次中断已处置）再终结；强制停止在先的一种，
    worker 等到零宽限的停止之后才以 1 退出。reason_seen 是那一刻这个 job 的停止原因。终结之前的检查与读停止原因不在同一把锁里时，
    检查之后到来的再次中断把已经自行退出的 worker 记成中止。处理到 scope_done 的两种，第一次中断在「已处理到 scope_done」的标志置上
    之后才到（见 `scope_done_processed`）。起不起读线程结果相同。"""
    import gherkai_core.schedule as sch

    captured = {}
    orig_init = sch._Worker.__init__

    def spy(self, *a, **kw):
        orig_init(self, *a, **kw)
        captured["w"] = self

    monkeypatch.setattr(sch._Worker, "__init__", spy)
    a_done, first_handled, zero_stop = scope_done_processed(monkeypatch, "a"), threading.Event(), threading.Event()
    late = threading.Event()  # 钩子要求的那一次中断
    graces: list[float] = []
    reason: list[str] = []

    class _Handle:
        def stop(self, grace_period_s: float) -> None:
            graces.append(grace_period_s)
            if grace_period_s == 0.0 and not zero_stop.is_set():
                reason.append(captured["w"]._stop_reason)
                zero_stop.set()

    def gen(_job):
        yield ScopeStarted(scope_id="a")
        if case == "batch-abort-after-exit":
            yield ScenarioStarted(scenario_id="a:0")
        else:
            yield from _passing_events("a", "a:0")
            assert (zero_stop if case == "force-before-exit" else first_handled).wait(10.0)
        raise WorkerExitError(1, "worker 退出码 1")

    real_finalize = sch.finalize_job

    def finalize_after_a_late_interrupt(**kw):
        if case != "force-before-exit":
            late.set()
            if case == "force-after-exit":
                assert zero_stop.wait(10.0)
            else:
                assert first_handled.wait(10.0)
                reason.append(captured["w"]._stop_reason)
        return real_finalize(**kw)

    monkeypatch.setattr(sch, "finalize_job", finalize_after_a_late_interrupt)

    def interrupt() -> int:
        if case == "batch-abort-after-exit":
            return 1 if late.is_set() else 0
        if (case == "force-after-exit" and late.is_set()) or (case == "force-before-exit" and first_handled.is_set()):
            return 2
        return 1 if a_done.is_set() else 0

    levels: list[int] = []

    def on_interrupt(level: int) -> None:
        levels.append(level)
        if level == 1:
            first_handled.set()

    res = schedule(_rm([_job("a")]), lambda _name: _HandleEngine({"a": (_Handle(), gen)}), CollectSink(),
                   opts=ScheduleOpts(max_concurrency=1, heartbeat_interval_s=heartbeat_s, grace_period_s=1.0, interrupt_poll_s=0.02,
                                     interrupt=interrupt, on_interrupt=on_interrupt))
    jr = res.results[0]
    assert (jr.status, jr.error_type, jr.message) == expected
    assert (levels, graces, reason) == (levels_seen, graces_seen, [reason_seen])


@pytest.mark.timeout(30)
@pytest.mark.parametrize("heartbeat_s", [0, 0.05], ids=["no-reader-thread", "reader-thread"])
def test_a_forced_stop_during_the_check_before_finalizing_waits_until_the_stop_reason_is_fixed(monkeypatch, heartbeat_s):
    """终结之前的那次检查与停止原因的固定在这个 job 的同一把停止锁里完成（ADR 0034 机制二「终结函数与真值表」stop_reason 条）。a 处理到
    scope_done，第一次中断之后自己以 1 退出；调度循环作这次检查、读截止时刻的那一刻（钩子挂在这次检查里）再次中断，钩子等到强制停止
    的请求已经登记，再至多等 0.5 秒零宽限的停止。强制停止要等检查与固定完成才能落定，钩子等不到它；那时停止原因已固定为 none，判定照退出
    给，零宽限的停止随后照发、发出时停止原因仍是 none。检查放在锁外、固定仍在锁里的实现，强制停止在两者之间落定中止，a 记成
    aborted。第一次中断在「已处理到 scope_done」的标志置上之后才到（见 `scope_done_processed`）。起不起读线程结果相同。"""
    import gherkai_core.schedule as sch

    captured = {}
    orig_init = sch._Worker.__init__

    def spy(self, *a, **kw):
        orig_init(self, *a, **kw)
        captured["w"] = self

    monkeypatch.setattr(sch._Worker, "__init__", spy)
    in_check = threading.local()
    orig_fix, orig_past_cutoff = sch._Worker._fix_verdict_inputs, sch._Worker._past_cutoff

    def fix(self, **kw):
        in_check.on = True
        try:
            return orig_fix(self, **kw)
        finally:
            in_check.on = False

    a_done = scope_done_processed(monkeypatch, "a")
    first_handled, late, zero_stop = (threading.Event() for _ in range(3))
    zero_stop_seen_in_check: list[bool] = []

    def past_cutoff(self):
        if getattr(in_check, "on", False) and not late.is_set():
            late.set()  # 这次检查里再次中断
            assert self._force_requested.wait(10.0)
            zero_stop_seen_in_check.append(zero_stop.wait(0.5))
        return orig_past_cutoff(self)

    monkeypatch.setattr(sch._Worker, "_fix_verdict_inputs", fix)
    monkeypatch.setattr(sch._Worker, "_past_cutoff", past_cutoff)
    graces: list[float] = []
    reason: list[str] = []

    class _Handle:
        def stop(self, grace_period_s: float) -> None:
            graces.append(grace_period_s)
            if grace_period_s == 0.0 and not zero_stop.is_set():
                reason.append(captured["w"]._stop_reason)
                zero_stop.set()

    def gen(_job):
        yield ScopeStarted(scope_id="a")
        yield from _passing_events("a", "a:0")
        assert first_handled.wait(10.0)
        raise WorkerExitError(1, "worker 退出码 1")

    def on_interrupt(level: int) -> None:
        if level == 1:
            first_handled.set()

    res = schedule(_rm([_job("a")]), lambda _name: _HandleEngine({"a": (_Handle(), gen)}), CollectSink(),
                   opts=ScheduleOpts(max_concurrency=1, heartbeat_interval_s=heartbeat_s, grace_period_s=1.0, interrupt_poll_s=0.02,
                                     interrupt=lambda: 2 if late.is_set() else (1 if a_done.is_set() else 0),
                                     on_interrupt=on_interrupt))
    assert zero_stop.wait(10.0)  # 零宽限的停止在另起的线程里发出，schedule 返回时不一定已经发出
    jr = res.results[0]
    assert (jr.status, jr.error_type, jr.message) == (Status.ERROR, "engine_error", _EXIT_1_MESSAGE)
    assert (zero_stop_seen_in_check, graces, reason) == ([False], [0.0], ["none"])


@pytest.mark.parametrize("heartbeat_s", [0, 0.05], ids=["no-reader-thread", "reader-thread"])
def test_a_progress_sink_failure_after_the_timeout_keeps_the_timeout_and_adds_the_truncation(heartbeat_s):
    """调度循环落定超时之后进度回调（sink）抛错：截断发生在超时之后，停止原因仍是超时，说明在超时那一句之后接截断的事实（「worker 异常：」
    加原错误）与核对提示。截断在先的一种见 test_a_progress_sink_failure_is_a_truncation_with_the_check_hint。起不起读线程结果相同。"""
    ft = _FakeTime()

    class _Sink(CollectSink):
        def __call__(self, job, event) -> None:
            if isinstance(event, ScenarioStarted):
                raise RuntimeError("进度显示出错")
            super().__call__(job, event)
            if isinstance(event, ScopeStarted):
                ft.jump(1000.0)  # 下一条事件的检查落定超时，之后它的进度回调才抛错

    engine = FakeEngine({"x": [ScopeStarted(scope_id="x"), ScenarioStarted(scenario_id="x:0")]}, tail_after_stop={"x": []})
    res = schedule(_rm([_job("x", timeout_s=5.0)]), FakeResolver(engine), _Sink(),
                   opts=ft.opts(max_concurrency=1, heartbeat_interval_s=heartbeat_s, grace_period_s=1.0))
    jr = res.results[0]
    assert (jr.status, jr.error_type, jr.message) == (
        Status.ERROR, "timeout", f"job 超时（预算 5s，已中止）；事件流被截断：worker 异常：进度显示出错；{TRUNCATION_CHECK_HINT}")
    assert engine.handles["x"].stopped


def test_hang_after_hurry_exit_is_timeout_like_stateless_path():
    """内容完整后催停、worker 却卡死不退出：排空上界到点、退出码未知，不算内容完整，判定跟随催停时落定的 timeout，与无状态路径的
    timed_out 记录一致。"""
    scope = "p"
    events = _passing_events(scope, "p:0")
    # 处理完 scope_done 后越过截止时刻（下一次心跳检查即催收尾）；停止请求之后单调时钟每读前进 1 秒，排空上界几次心跳内到点
    ft = _FakeTime()
    engine = FakeEngine({scope: events}, hang_after_stop={scope}, on_stop=lambda _s: setattr(ft, "step", 1.0))
    res = schedule(_rm([_job(scope, timeout_s=5.0)]), FakeResolver(engine), _JumpSink(ft, ScopeDone),
                   opts=ft.opts(max_concurrency=1, heartbeat_interval_s=0.05, grace_period_s=1.0))
    assert (res.results[0].status, res.results[0].error_type) == (Status.ERROR, "timeout")


def test_fail_fast_during_retry_backoff_keeps_the_network_error_of_the_attempt_that_ran():
    """退避期间 run 被 fail-fast 中止：不再重试，但已经运行过一次的 job 保留上次的 network_error 判定（不当作没有启动）。"""
    import gherkai_core.schedule as sch

    captured = {}
    orig = sch._Worker.__init__

    def spy(self, *a, **kw):
        orig(self, *a, **kw)
        captured["w"] = self

    engine = FakeEngine({"a": _passing_events("a", "a:0")}, network_crash_after={"a": [0]})
    sch._Worker.__init__ = spy
    try:
        res = schedule(_rm([_job("a")]), FakeResolver(engine), CollectSink(),
                       opts=ScheduleOpts(max_concurrency=1, network_retry=1, retry_sleep=lambda s: captured["w"].abort_flag.set()))
    finally:
        sch._Worker.__init__ = orig
    jr = res.results[0]
    assert engine.run_count["a"] == 1 and (jr.status, jr.error_type) == (Status.ERROR, "network_error")
    assert "未再重试" in jr.message


def test_drain_bound_counts_from_stop_request_not_after_blocking_stop():
    """排空上界从停止请求时刻起算：真 stop() 阻塞消耗的宽限不再额外加进上界。假 stop() 把时钟推进很多，正确实现随后第一次心跳检查就到点；
    若从 stop() 返回后起算，还要再等满宽限加余量（多读六次以上时钟）。"""
    scope = "h"
    ft = _FakeTime()  # 处理完 scope_started 后越过截止时刻；停止请求之后单调时钟每读前进 1 秒
    n_at_stop: list[int] = []

    def on_stop(scope_id):
        ft.jump(100.0)  # 模拟 stop() 阻塞消耗的时间（远超宽限加余量）
        ft.step = 1.0
        if not n_at_stop:
            n_at_stop.append(ft.n)

    engine = FakeEngine({scope: [ScopeStarted(scope_id=scope), ScenarioStarted(scenario_id="h:0")]}, hang_after_stop={scope}, on_stop=on_stop)
    res = schedule(_rm([_job(scope, timeout_s=5.0)]), FakeResolver(engine), _JumpSink(ft, ScopeStarted),
                   opts=ft.opts(max_concurrency=1, heartbeat_interval_s=0.05, grace_period_s=1.0))
    assert (res.results[0].status, res.results[0].error_type) == (Status.ERROR, "timeout")
    assert ft.n - n_at_stop[0] <= 4, ft.n - n_at_stop[0]


def test_drain_bound_applies_before_deadline_under_fail_fast():
    """deadline 远未到的 job 被 fail-fast 中止后卡死不退出：排空上界同样起作用（靠心跳醒来），不挂死，判 ABORTED。"""
    import time

    class _Clock:
        def __init__(self): self.t = 0.0; self.stopped = False
        def __call__(self): self.t += 1.0 if self.stopped else 0.001; return self.t

    clock = _Clock()
    crash_now = threading.Event()

    def crash_gen(job):
        yield ScenarioStarted(scenario_id="c:0")
        crash_now.wait(5)
        raise RuntimeError("崩")

    def on_event(scope_id, i):
        if scope_id == "v":
            crash_now.set()

    def on_stop(scope_id):
        if scope_id == "v":
            clock.stopped = True  # 停止请求之后每次读时钟前进一秒，排空上界几次心跳内到点

    engine = FakeEngine({"v": [ScopeStarted(scope_id="v")], "c": crash_gen}, on_event=on_event, hang_after_stop={"v"}, on_stop=on_stop)
    t0 = time.monotonic()
    res = schedule(_rm([_job("v"), _job("c")]), FakeResolver(engine), CollectSink(),
                   opts=ScheduleOpts(max_concurrency=2, fail_fast=True, heartbeat_interval_s=0.05, grace_period_s=1.0, clock=clock))
    assert time.monotonic() - t0 < 3.0
    v = next(jr for jr in res.results if jr.scope_id == "v")
    assert (v.status, v.error_type) == (Status.ABORTED, None)


# ---- 停止后的等待预算就是 grace：排空上界取首次停止请求时刻加 grace、再加余量（ADR 0034 机制二「停止后继续有界消费完整事件流」条）----

class _StopWindowTime(_FakeTime):
    """停止前每次读单调时钟前进 1 ms；发出停止请求后时间停在请求时刻加 window 秒（两个读法都停在那里）。越过截止时刻由 `_JumpSink` 触发。

    停在一个固定时刻，把「停止后的收尾在请求后 window 秒到达」写成确定的时序：之后每次排空检查读到的都是这个时刻，
    收尾落在排空上界之内还是之外只由取法决定，与心跳次数无关。"""

    def __init__(self, window: float):
        super().__init__()
        self.window = window
        self.frozen: float | None = None

    def mono(self) -> float:
        return self.frozen if self.frozen is not None else super().mono()

    def wall(self) -> datetime:
        return _T0 + timedelta(seconds=self.frozen) if self.frozen is not None else super().wall()

    def on_stop(self, scope_id: str) -> None:  # FakeEngine 的 on_stop 钩子：handle.stop() 被调时，停止请求时刻已经记下
        if self.frozen is None:
            self.frozen = self.t + self.window


@pytest.mark.parametrize("grace, eof_in_bound", [
    (1.0, False),  # 排空上界为请求后 1 + 5 = 6 秒，20 秒处到达的 EOF 在它之外
    (30.0, True),  # 排空上界为请求后 35 秒，20 秒处的 EOF 在它之内
])
def test_grace_sets_drain_window_for_eof_after_hurry_exit(grace, eof_in_bound):
    """内容完整后 deadline 才到（落定 timeout 并催收尾）、EOF 在停止请求后 20 秒到达：在排空上界之内即干净退出、判 PASSED；在上界
    之外则关闭判定输入时 EOF 还不在队列里，退出码未知、不算内容完整，判定跟随催收尾时落定的 ERROR timeout。"""
    scope = "p"
    clock = _StopWindowTime(window=20.0)
    engine = FakeEngine({scope: _passing_events(scope, "p:0")}, tail_after_stop={scope: []}, tail_delay_s=0.2,
                        on_stop=clock.on_stop)  # 发完事件后活着等停，收到停止请求后过一会儿才 EOF
    res = schedule(_rm([_job(scope, timeout_s=5.0)]), FakeResolver(engine), _JumpSink(clock, ScopeDone),
                   opts=clock.opts(max_concurrency=1, heartbeat_interval_s=0.02, grace_period_s=grace))
    jr = res.results[0]
    assert engine.handles[scope].stopped and clock.frozen is not None  # 确实走了催收尾、时钟停在请求后 20 秒
    expected = (Status.PASSED, None) if eof_in_bound else (Status.ERROR, "timeout")
    assert (jr.status, jr.error_type) == expected
    # 终结处只在排空上界到点退出时补发一次停止请求；事件流在上界内正常结束的不补发
    assert len(engine.handles[scope].stop_graces) == (1 if eof_in_bound else 2)


@pytest.mark.parametrize("grace, closed_in_bound", [(1.0, False), (30.0, True)])
def test_grace_lets_late_session_closed_be_reduced(grace, closed_in_bound):
    """停止决定落在 scope 中途（超时）、confirmed 的 session_closed 在停止请求后 20 秒到达：在排空上界之内（grace 30 秒，上界为请求后
    35 秒）即被归约，未确认集为空、job message 不带释放提示；grace 1 秒（排空上界为请求后 6 秒）时它被丢弃，message 多出「未能确认停止」
    的提示。两种情形的判定都是 ERROR timeout：停止原因在作出停止决定那一刻已落定，收尾到没到只影响会话记录与提示。"""
    from gherkai_core.model import SessionClosed, SessionOpened

    scope = "n"
    clock = _StopWindowTime(window=20.0)
    events = [SessionOpened(scope_id=scope, name="s-1", origin="created", session_id="s-1"),
              ScopeStarted(scope_id=scope, session_id="s-1"), ScenarioStarted(scenario_id="n:0")]
    tail = [SessionClosed(scope_id=scope, name="s-1", release="confirmed", session_id="s-1")]
    engine = FakeEngine({scope: events}, tail_after_stop={scope: tail}, tail_delay_s=0.2, on_stop=clock.on_stop)
    res = schedule(_rm([_job(scope, timeout_s=5.0)]), FakeResolver(engine), _JumpSink(clock, ScenarioStarted),
                   opts=clock.opts(max_concurrency=1, heartbeat_interval_s=0.02, grace_period_s=grace))
    jr = res.results[0]
    assert (jr.status, jr.error_type) == (Status.ERROR, "timeout") and clock.frozen is not None
    if closed_in_bound:
        assert [s.release for s in jr.sessions] == ["confirmed"]
        assert "未能确认停止" not in (jr.message or "")
    else:
        assert "未能确认停止" in (jr.message or "") and "s-1" in jr.message
    assert len(engine.handles[scope].stop_graces) == (1 if closed_in_bound else 2)  # 到点退出才补发


# ---- 终结处的补发停止请求（ADR 0034 机制二「停止调用自身也有界」条）：只在事件流没有正常结束时补发 ----
# 排空上界到点退出与普通异常两种情形各有覆盖：上面两组排空上界测试的上界之外分支、test_generic_exception_still_stops_worker_*。

@pytest.mark.parametrize("exit_kind", ["eof", "exit_code"])
@pytest.mark.parametrize("trigger", ["deadline", "abort"])
def test_re_arbitration_after_worker_exit_sends_no_stop(monkeypatch, trigger, exit_kind):
    """worker 在事件间检查有机会执行之前就已退出（零事件 EOF，或以非零退出码退出）：终结前的回判按首次仲裁落定停止原因，但不跟停止请求。
    事件流已正常结束说明 worker 已经退出，再发一次不改变任何事实，只会在控制面迟缓时把 job 的结束推迟一段客户端超时。"""
    import gherkai_core.schedule as sch
    from gherkai_core.errors import WorkerExitError

    captured = {}
    orig = sch._Worker.__init__

    def spy(self, *a, **kw):
        orig(self, *a, **kw)
        captured["w"] = self

    monkeypatch.setattr(sch._Worker, "__init__", spy)

    ft = _FakeTime()  # abort 情形慢走、不越过截止时刻

    def gen(job):  # worker 已 spawn、首事件之前：deadline 情形越过截止时刻，abort 情形置中止标志（模拟其他 job 恰在此刻失败），随后零事件即退出
        if trigger == "deadline":
            ft.jump(1000.0)
        if trigger == "abort":
            captured["w"].abort_flag.set()
        if exit_kind == "exit_code":
            raise WorkerExitError(80, "fake 建连失败")
        return iter([])

    engine = FakeEngine({"s": gen})
    # 关掉心跳：零事件的事件流直接结束，循环里的事件间检查一次也不执行，停止原因只能由终结前的回判落定
    res = schedule(_rm([_job("s", timeout_s=1.0)]), FakeResolver(engine), CollectSink(),
                   opts=ft.opts(max_concurrency=1, heartbeat_interval_s=0, grace_period_s=1.0))
    jr = res.results[0]
    expected = (Status.ERROR, "timeout") if trigger == "deadline" else (Status.ABORTED, None)
    assert (jr.status, jr.error_type) == expected
    assert not engine.handles["s"].stopped


def test_exit_code_after_stop_request_is_not_followed_by_another_stop():
    """事件循环里作出停止决定后，worker 收尾并以非零退出码退出（已拿到退出码）：终结处不补发，停止请求只有作出决定时的那一次。"""
    scope = "e"
    clock = _StopWindowTime(window=0.5)  # 收尾在请求后 0.5 秒结束，落在排空上界（1 加 5 秒）之内
    engine = FakeEngine({scope: [ScopeStarted(scope_id=scope), ScenarioStarted(scenario_id="e:0")]},
                        tail_after_stop={scope: []}, exit_code={scope: 1}, on_stop=clock.on_stop)
    res = schedule(_rm([_job(scope, timeout_s=5.0)]), FakeResolver(engine), _JumpSink(clock, ScenarioStarted),
                   opts=clock.opts(max_concurrency=1, heartbeat_interval_s=0.02, grace_period_s=1.0))
    jr = res.results[0]
    assert (jr.status, jr.error_type) == (Status.ERROR, "timeout") and clock.frozen is not None
    assert len(engine.handles[scope].stop_graces) == 1


@pytest.mark.parametrize("exit_kind", ["sigkill", "network", "exception"])
@pytest.mark.parametrize("trigger", ["deadline", "abort"])
def test_non_clean_exit_after_scope_done_follows_the_timeout_or_the_exit(exit_kind, trigger):
    """调度循环已处理到 scope_done 之后 worker 非干净退出（SIGKILL 负码 / 80 / 普通异常）：不算内容完整。截止时刻已过的按首次仲裁
    记 timeout；中止标志已置而截止时刻未过的照它的退出判（与没有中止时相同），因为整批中止不落到已处理到 scope_done 的 job 上（ADR 0034
    机制二「终结函数与真值表」stop_reason 条）。改期望的原因：中止一组原先记 ABORTED，那正是该条列为被拒的取法——停下它的是它自己的
    退出，不是中止。"""
    import gherkai_core.schedule as sch
    from gherkai_core.errors import WorkerExitError

    scope = "p"
    events = _passing_events(scope, "p:0")
    captured = {}
    orig = sch._Worker.__init__

    def spy(self, *a, **kw):
        orig(self, *a, **kw)
        captured["w"] = self

    ft = _FakeTime()
    done = threading.Event()

    class _Sink(CollectSink):
        def __call__(self, job, ev):
            super().__call__(job, ev)
            if isinstance(ev, ScopeDone):
                done.set()  # core 已把 scope_done 记为内容完整

    def gen(job):
        yield from events
        done.wait(5)
        if trigger == "deadline":
            ft.jump(1000.0)  # 全部事件处理完之后越过截止时刻
        if trigger == "abort":
            captured["w"].abort_flag.set()
        if exit_kind == "sigkill":
            raise WorkerExitError(-9, "x")
        if exit_kind == "network":
            raise WorkerExitError(80, "x")
        raise RuntimeError("崩")

    sch._Worker.__init__ = spy
    try:
        res = schedule(_rm([_job(scope, timeout_s=5.0)]), FakeResolver(FakeEngine({scope: gen})), _Sink(),
                       opts=ft.opts(max_concurrency=1, heartbeat_interval_s=0.05, grace_period_s=1.0))
    finally:
        sch._Worker.__init__ = orig
    jr = res.results[0]
    if trigger == "deadline":
        assert (jr.status, jr.error_type) == (Status.ERROR, "timeout"), jr.message
        return
    expected = {
        "sigkill": (Status.ERROR, "engine_error", "worker 非正常退出（退出码 -9；事件流里没有失败原因——详见 worker 日志）"),
        "network": (Status.ERROR, "network_error", "worker 建连失败（网络/SSL 瞬时故障），退出码 80"),
        "exception": (Status.ERROR, "engine_error", f"worker 异常：崩；{TRUNCATION_CHECK_HINT}"),
    }[exit_kind]
    assert (jr.status, jr.error_type, jr.message) == expected


@pytest.mark.parametrize("trigger", ["deadline", "abort"])
def test_synthesized_details_survive_sync_path_timeout_and_abort(trigger):
    """合成明细与判定分开（ADR 0034 机制二）：scope 级 error 合成 SKIPPED 之后 worker 非零退出。已过 deadline 的同步路径判 timeout；
    中止标志已置而截止时刻未过的照退出判：worker 先报的那一句保留、接退出的说明，开过而没有确认停止的会话使归因为 release_failed
    （整批中止不落到已处理到 scope_done 的 job 上，ADR 0034 机制二「终结函数与真值表」stop_reason 条；改期望的原因同
    test_non_clean_exit_after_scope_done_follows_the_timeout_or_the_exit）。两种情形合成的明细都原样保留在 JobResult 里。"""
    import gherkai_core.schedule as sch
    from gherkai_core.errors import WorkerExitError
    from gherkai_core.model import SessionOpened

    scope = "d"
    events = [SessionOpened(scope_id=scope, name="n", origin="created", session_id="arn:n"),
              ScopeDone(scope_id=scope, status=Status.ERROR, error_type="acquire_timeout", message="没拿到设备")]
    captured = {}
    orig = sch._Worker.__init__

    def spy(self, *a, **kw):
        orig(self, *a, **kw)
        captured["w"] = self

    ft = _FakeTime()
    done = threading.Event()

    class _Sink(CollectSink):
        def __call__(self, job, ev):
            super().__call__(job, ev)
            if isinstance(ev, ScopeDone):
                done.set()

    def gen(job):
        yield from events
        done.wait(5)
        if trigger == "deadline":
            ft.jump(1000.0)  # 全部事件处理完之后越过截止时刻
        if trigger == "abort":
            captured["w"].abort_flag.set()
        raise WorkerExitError(1, "x")

    sch._Worker.__init__ = spy
    try:
        res = schedule(_rm([_job(scope, n_scenarios=2, timeout_s=5.0)]), FakeResolver(FakeEngine({scope: gen})), _Sink(),
                       opts=ft.opts(max_concurrency=1, heartbeat_interval_s=0.05, grace_period_s=1.0))
    finally:
        sch._Worker.__init__ = orig
    jr = res.results[0]
    if trigger == "deadline":
        assert (jr.status, jr.error_type) == (Status.ERROR, "timeout"), jr.message
    else:
        assert (jr.status, jr.error_type) == (Status.ERROR, "release_failed"), jr.message
        assert jr.message.startswith("没拿到设备；worker 随后非正常退出（退出码 1）；")
    assert [sr.status for sr in jr.scenarios] == [Status.SKIPPED, Status.SKIPPED]
    assert all(st.status == Status.SKIPPED and not st.shortcircuited for sr in jr.scenarios for st in sr.steps)


def test_fail_fast_between_check_and_spawn_on_retry_aborts_the_attempt():
    """起 worker 前的检查到 spawn 之间的窗口（无法原子化）：重试时 fail-fast 恰在其中置位，worker 已起——立即落定 abort 并停它，
    判 ABORTED（不是 SKIPPED，也不是重试执行完之后的 PASSED），且不再有第三次 spawn。"""
    import gherkai_core.schedule as sch

    captured = {}
    orig = sch._Worker.__init__

    def spy(self, *a, **kw):
        orig(self, *a, **kw)
        captured["w"] = self

    # 第二次 attempt 的假 worker 不发事件、活着等停止请求（tail_after_stop 的键存在即等停）：这样它只能被停止请求结束，
    # 判定不可能靠「自己执行完」变成 PASSED，ABORTED 与「新 handle 确被停」才是确定性的断言
    engine = FakeEngine({"a": []}, network_crash_after={"a": [0]}, tail_after_stop={"a": []})
    calls = {"n": 0}

    def resolver(name):  # 第二次解析（重试那次）时置位：恰落在起 worker 前的检查之后、spawn 之前
        calls["n"] += 1
        if calls["n"] == 2:
            captured["w"].abort_flag.set()
        return engine

    import time

    sch._Worker.__init__ = spy
    t0 = time.monotonic()
    try:
        res = schedule(_rm([_job("a")]), resolver, CollectSink(),
                       opts=ScheduleOpts(max_concurrency=1, network_retry=2, retry_sleep=lambda s: None, grace_period_s=1.0))
    finally:
        sch._Worker.__init__ = orig
    elapsed = time.monotonic() - t0
    jr = res.results[0]
    assert engine.run_count["a"] == 2 and (jr.status, jr.error_type) == (Status.ABORTED, None), (jr.status, jr.error_type, jr.message)
    assert engine.handles["a"].stopped
    # 新 handle 是被 spawn 之后的停止请求停下的：假 worker 没收到停止请求会等满 5 秒才自然 EOF（之后收尾的幂等停也会把 stopped 置位），
    # 故耗时上界才是真正的护栏
    assert elapsed < 3.0, elapsed


def test_device_job_network_error_is_not_retried():
    """设备 job 的建连失败不做 job 级重试（ADR 0051 决策 2）：同样的零 step_done network_error，桌面 job 重试、设备 job 不重试。"""
    def run(device: str):
        engine = FakeEngine({"a": _passing_events("a", "a:0")}, network_crash_after={"a": [0]})
        res = schedule(_rm([_job("a", device=device)]), FakeResolver(engine), CollectSink(),
                       opts=ScheduleOpts(max_concurrency=1, network_retry=1, retry_sleep=lambda s: None))
        return engine.run_count["a"], res.results[0]

    n, jr = run("desktop")
    assert n == 2 and jr.status == Status.PASSED
    n, jr = run("android")
    assert n == 1 and (jr.status, jr.error_type) == (Status.ERROR, "network_error")


def test_desktop_network_error_retry_follows_session_release():
    """桌面 worker 也成对发会话事件（ADR 0051 决策 4）：建连重试耗尽前被丢弃的 attempt 建起的会话都确认停止时，退出码 80 仍判
    network_error、job 级重试照旧（ADR 0028）；有会话没能确认停止即按释放优先改判 release_failed，不再重试。"""
    from gherkai_core.model import SessionClosed, SessionOpened

    def discarded(sid: str, release: str) -> list:
        return [SessionOpened(scope_id="a", name=sid, origin="created", session_id=sid),
                SessionClosed(scope_id="a", name=sid, release=release, session_id=sid)]

    def run(release: str):
        attempts = iter([discarded("s-1", release), [SessionOpened(scope_id="a", name="s-2", origin="created", session_id="s-2"),
                                                       ScopeStarted(scope_id="a", session_id="s-2"),
                                                       *_passing_events("a", "a:0")[:-1],
                                                       SessionClosed(scope_id="a", name="s-2", release="confirmed", session_id="s-2"),
                                                       ScopeDone(scope_id="a")]])
        engine = FakeEngine({"a": lambda job: iter(next(attempts))}, network_crash_after={"a": [2]})
        res = schedule(_rm([_job("a")]), FakeResolver(engine), CollectSink(),
                       opts=ScheduleOpts(max_concurrency=1, network_retry=1, retry_sleep=lambda s: None))
        return engine.run_count["a"], res.results[0]

    n, jr = run("confirmed")
    assert n == 2 and (jr.status, jr.error_type) == (Status.PASSED, None) and jr.session_id == "s-2"
    assert (jr.device_observed_s, jr.device_observed_missing) == (None, None)
    n, jr = run("unconfirmed")
    assert n == 1 and (jr.status, jr.error_type) == (Status.ERROR, "release_failed")
    assert "退出码 80" in jr.message and "未确认停止的会话：s-1" in jr.message and "设备控制台" not in jr.message


def test_sigkill_negative_exit_code_is_error_not_clean():
    """被信号强杀（负退出码）不再按干净退出处理（ADR 0034 机制二）：零事件、exit -9 → ERROR engine_error，消息带退出码。"""
    engine = FakeEngine({"k": []}, exit_code={"k": -9})
    res = schedule(_rm([_job("k")]), FakeResolver(engine), CollectSink(), opts=ScheduleOpts(max_concurrency=1))
    jr = res.results[0]
    assert (jr.status, jr.error_type) == (Status.ERROR, "engine_error") and "退出码 -9" in jr.message


def test_worker_exit_error_text_does_not_reach_job_message():
    """终结函数只看 WorkerExitError 上有类型的退出码：异常消息文本不当归因、不进 job message，消息由终结函数按码给出。"""
    from gherkai_core.errors import WorkerExitError

    def exits(code):
        def gen(job):
            raise WorkerExitError(code, "异常消息文本")
        return gen

    res = schedule(_rm([_job("s"), _job("n")]), FakeResolver(FakeEngine({"s": exits(255), "n": exits(3)})), CollectSink(),
                   opts=ScheduleOpts(max_concurrency=2))
    by = {jr.scope_id: jr for jr in res.results}
    for sid, code in (("s", 255), ("n", 3)):
        assert (by[sid].status, by[sid].error_type) == (Status.ERROR, "engine_error")
        assert f"退出码 {code}" in by[sid].message and "异常消息文本" not in by[sid].message


def test_scope_done_after_nonzero_exit_is_error_and_zero_scenario_scope_done_is_error():
    """发完 scope_done 又非零退出 → ERROR（不是 PASSED）；零 scenario 的 scope_done 以 0 退出 → ERROR「未报告任何 scenario 判定」。"""
    engine = FakeEngine({"a": _passing_events("a", "a:0"), "z": [ScopeStarted(scope_id="z"), ScopeDone(scope_id="z")]},
                        exit_code={"a": 1})
    res = schedule(_rm([_job("a"), _job("z")]), FakeResolver(engine), CollectSink(), opts=ScheduleOpts(max_concurrency=2))
    by = {jr.scope_id: jr for jr in res.results}
    assert (by["a"].status, by["a"].error_type) == (Status.ERROR, "engine_error") and "退出码 1" in by["a"].message
    assert (by["z"].status, by["z"].error_type) == (Status.ERROR, "engine_error") and "未报告任何 scenario 判定" in by["z"].message


def test_run_level_device_metering_sums_device_jobs_and_omits_for_desktop_runs():
    from gherkai_core.model import SessionClosed, SessionOpened

    def dev(scope: str, observed: float | None):
        return [SessionOpened(scope_id=scope, name=scope, origin="created", session_id=f"arn:{scope}"),
                ScopeStarted(scope_id=scope, session_id=f"arn:{scope}"), *_passing_events(scope, f"{scope}:0")[:-1],
                SessionClosed(scope_id=scope, name=scope, release="confirmed", session_id=f"arn:{scope}", observed_s=observed),
                ScopeDone(scope_id=scope)]
    # 桌面 job 也带一对已确认的 AgentCore 会话事件（ADR 0051 决策 4）：计量两键只按目标给，它不进合计、自身也是 None
    engine = FakeEngine({"d1": dev("d1", 10.0), "d2": dev("d2", None), "desk": dev("desk", None)})
    res = schedule(_rm([_job("d1", device="android"), _job("d2", device="ios"), _job("desk")]), FakeResolver(engine), CollectSink(),
                   opts=ScheduleOpts(max_concurrency=3))
    assert (_summary(res).device_observed_s, _summary(res).device_observed_missing) == (10.0, 1)
    desk = next(jr for jr in res.results if jr.scope_id == "desk")
    assert (desk.device_observed_s, desk.device_observed_missing) == (None, None)
    assert desk.status == Status.PASSED and [s.release for s in desk.sessions] == ["confirmed"]
    only_desk = schedule(_rm([_job("desk")]), FakeResolver(FakeEngine({"desk": _passing_events("desk", "desk:0")})), CollectSink(),
                         opts=ScheduleOpts(max_concurrency=1))
    assert (_summary(only_desk).device_observed_s, _summary(only_desk).device_observed_missing) == (None, None)


def test_device_job_that_never_started_has_no_detail_and_the_run_level_metering_keys_stay():
    """没有启动的设备 job 没有判定明细，也就没有 job 级的计量两键；run 级两键按运行定义里有设备 job 照常给出（合计 0.0、缺计量 0），
    不按有明细的 job 判断（ADR 0051 决策 7；ADR 0031 决定三「结束写」小节）。"""
    engine = FakeEngine({"crash": _passing_events("crash", "crash:0")}, crash_after={"crash": 0})
    res = schedule(_rm([_job("crash"), _job("dev", device="android"), _job("desk")]), FakeResolver(engine), CollectSink(),
                   opts=ScheduleOpts(max_concurrency=1, fail_fast=True))
    assert [jr.scope_id for jr in res.results] == ["crash"] and res.stopped_by == "fail-fast"
    summary = _summary(res)
    assert {o.scope_id: (o.status, o.detail) for o in summary.jobs if o.scope_id != "crash"} == {
        "dev": (Status.SKIPPED, None), "desk": (Status.SKIPPED, None)}
    assert (summary.device_observed_s, summary.device_observed_missing) == (0.0, 0)


def test_device_job_spawn_failure_still_carries_metering_keys():
    """起 worker 失败的设备 job 也成对带计量两键（合计 0.0、缺计量 0、会话记录为空），run 级两键随之出现；桌面 job 两键保持 None。"""

    class Boom:
        def run_scope(self, job):
            raise OSError("spawn 失败")

    res = schedule(_rm([_job("dev", device="ios"), _job("desk")]), FakeResolver(Boom()), CollectSink(),
                   opts=ScheduleOpts(max_concurrency=1))
    dev = next(jr for jr in res.results if jr.scope_id == "dev")
    desk = next(jr for jr in res.results if jr.scope_id == "desk")
    assert (dev.status, dev.message) == (Status.ERROR, "起 worker 失败：spawn 失败") and dev.sessions == []
    assert (dev.device_observed_s, dev.device_observed_missing) == (0.0, 0)
    assert desk.status == Status.ERROR and (desk.device_observed_s, desk.device_observed_missing) == (None, None)
    assert (_summary(res).device_observed_s, _summary(res).device_observed_missing) == (0.0, 0)


# ---- 使用方中断（ADR 0024 终止契约「使用方中断」条）----

def _interrupt_sequence(levels):
    """按轮询次数给出中断级别：第 i 次轮询返回 levels[min(i, len(levels) - 1)]。返回 (回调, 轮询计数列表)。"""
    polls: list[None] = []

    def interrupt() -> int:
        polls.append(None)
        return levels[min(len(polls) - 1, len(levels) - 1)]

    return interrupt, polls


_RUNNING_HALF = [  # 执行到一半、仍在等待停止请求的 worker（配 tail_after_stop 键）
    ScenarioStarted(scenario_id="a:0", type="scenario_started"),
    StepDone(scenario_id="a:0", step_index=0, status=Status.PASSED, votes=Votes(yes=3, total=3), cost=None, error_type=None, message=None,
             report_refs=(), type="step_done"),
]
_WHOLE_PASS = _passing_events("b", "b:0")


def test_user_interrupt_level1_stops_running_skips_queued_marks_run_aborted():
    """首次中断（级别 1）走与 fail-fast 同一条路：运行中 worker 被协作停止、按 abort 判 ABORTED；排队中的 job 不启动、不在执行事实里，
    余下的 job 不再启动的来源是 interrupt，由结束写记 skipped 并带中断的说明；run 按取法记 aborted；on_interrupt(1) 恰被调一次。"""
    engine = FakeEngine({"a": _RUNNING_HALF, "b": _WHOLE_PASS}, tail_after_stop={"a": []})
    interrupt, polls = _interrupt_sequence([0, 1])  # 第一次轮询还没中断，之后一直是 1
    levels: list[int] = []
    result = schedule(_rm([_job("a"), _job("b")]), FakeResolver(engine), CollectSink(),
                      opts=ScheduleOpts(max_concurrency=1, interrupt=interrupt, on_interrupt=levels.append,
                                        interrupt_poll_s=0.05))
    (a,) = result.results
    assert a.scope_id == "a" and a.status == Status.ABORTED  # 有现场、被掐断
    assert result.stopped_by == "interrupt" and "b" not in engine.run_count  # worker 从未起
    # 说明按来源区分（真机演练实测：此前两处都写成 fail-fast 的文案）
    assert a.message == "收到中断信号：本 job 被中止" and a.error_type is None
    b = _outcome(result, "b")
    assert (b.status, b.state.message) == (Status.SKIPPED, "收到中断信号，本 job 没有启动")
    assert (_summary(result).status, _summary(result).message) == (Status.ABORTED, "收到中断信号，余下的 job 不再启动")
    assert levels == [1]
    assert len(polls) >= 2
    h = engine.handles["a"]
    # 协作停止：每次停止请求都带宽限，没有零宽限的强制
    assert h.stopped and h.stop_graces and all(g > 0 for g in h.stop_graces)


def test_user_interrupt_with_passed_and_aborted_marks_run_aborted():
    """中断时已有 job 出了判定（b 已 passed、a 被中止）：两个 job 都有结果、不需要结束写，run 按取法记 aborted（没有 error 与 failed、
    有 aborted），不是 passed；余下的 job 不再启动的来源照样记下 interrupt。"""
    a_started, b_done = threading.Event(), threading.Event()

    def a_gen(_job):
        a_started.set()  # 事件开始读出时 a 的句柄已返回：中断到达时 a 必是运行中的 worker、不会被记成 skipped
        yield from _RUNNING_HALF

    def b_gen(_job):
        a_started.wait(5.0)
        yield from _WHOLE_PASS

    engine = FakeEngine({"a": a_gen, "b": b_gen}, tail_after_stop={"a": []})
    levels: list[int] = []
    result = schedule(_rm([_job("a"), _job("b")]), FakeResolver(engine), CollectSink(),
                      opts=ScheduleOpts(max_concurrency=2, interrupt=lambda: 1 if b_done.is_set() else 0,
                                        on_interrupt=levels.append, interrupt_poll_s=0.05),
                      on_job_complete=lambda jr: b_done.set() if jr.scope_id == "b" else None)
    statuses = {jr.scope_id: jr.status for jr in result.results}
    assert statuses == {"a": Status.ABORTED, "b": Status.PASSED}
    assert result.stopped_by == "interrupt"
    assert _summary(result).status == Status.ABORTED
    assert levels == [1]


def test_zero_job_run_has_no_results_and_no_stop_source():
    """零个 job 的 run：执行事实里没有结果，也没有余下的 job 不再启动的来源。"""
    result = schedule(_rm([]), FakeResolver(FakeEngine({})), CollectSink())
    assert (result.results, result.stopped_by) == ((), None)


def test_user_interrupt_level2_forces_running_worker_with_zero_grace():
    """再次中断（级别 2）：在协作停止之外对运行中 worker 再发一次零宽限的 stop（子进程 adapter 即 SIGKILL）；
    on_interrupt 依次收到 1、2；判定仍按首次仲裁的 abort 落 ABORTED。"""
    import time as _t
    # on_stop 拖住每次 stop 0.2 秒：worker 在第一次 stop 返回前不会结束，保证 _force_all 看到的是仍在运行的 worker
    engine = FakeEngine({"a": _RUNNING_HALF}, tail_after_stop={"a": []}, on_stop=lambda _sid: _t.sleep(0.2))
    interrupt, _ = _interrupt_sequence([2])
    levels: list[int] = []
    result = schedule(_rm([_job("a")]), FakeResolver(engine), CollectSink(),
                      opts=ScheduleOpts(max_concurrency=1, interrupt=interrupt, on_interrupt=levels.append,
                                        interrupt_poll_s=0.05))
    assert levels == [1, 2]
    h = engine.handles["a"]
    assert 0.0 in h.stop_graces and any(g > 0 for g in h.stop_graces)  # 协作停止的宽限之外多了一次零宽限的强制
    assert result.results[0].status == Status.ABORTED
    assert _summary(result).status == Status.ABORTED


def test_user_interrupt_level_only_rises_once_per_level():
    """级别回调只在首次升高时触发：轮询多次仍为 1 不重复 on_interrupt，也不会升到强制。"""
    engine = FakeEngine({"a": _RUNNING_HALF}, tail_after_stop={"a": []}, tail_delay_s=0.3)  # 收尾拖 0.3 秒，期间会多轮询几次
    interrupt, polls = _interrupt_sequence([1])
    levels: list[int] = []
    schedule(_rm([_job("a")]), FakeResolver(engine), CollectSink(),
             opts=ScheduleOpts(max_concurrency=1, interrupt=interrupt, on_interrupt=levels.append, interrupt_poll_s=0.05))
    assert len(polls) >= 3
    assert levels == [1]
    assert 0.0 not in engine.handles["a"].stop_graces  # 级别没升到 2，没有零宽限的强制


def test_interrupt_arriving_after_all_jobs_done_is_not_acted_on():
    """全部 job 完成后才到的中断不处置：on_interrupt 不被调、判定照常 PASSED（组合根据此按判定给退出码）。
    轮询间隔放长，使 job 在第一次轮询前就完成。"""
    engine = FakeEngine({"b": _WHOLE_PASS})
    interrupt, polls = _interrupt_sequence([1])
    levels: list[int] = []
    result = schedule(_rm([_job("b")]), FakeResolver(engine), CollectSink(),
                      opts=ScheduleOpts(max_concurrency=1, interrupt=interrupt, on_interrupt=levels.append,
                                        interrupt_poll_s=5.0))
    assert _summary(result).status == Status.PASSED
    assert levels == []
    assert polls == []  # pending 已空，不再轮询


def test_no_interrupt_callback_keeps_passed_run_passed():
    """不注入 interrupt：等待循环与此前相同，正常 run 仍 PASSED（回归护栏）。"""
    engine = FakeEngine({"b": _WHOLE_PASS})
    result = schedule(_rm([_job("b")]), FakeResolver(engine), CollectSink(), opts=ScheduleOpts(max_concurrency=1))
    assert _summary(result).status == Status.PASSED


_WHOLE_PASS_A = [
    ScenarioStarted(scenario_id="a:0"),
    StepDone(scenario_id="a:0", step_index=0, status=Status.PASSED, votes=Votes(3, 3)),
    ScenarioDone(scenario_id="a:0", status=Status.PASSED),
    ScopeDone(scope_id="a"),
]


def test_on_job_complete_timeout_error_propagates_and_stops_running_workers():
    """落库回调抛 TimeoutError 必须冒泡（Python 3.11 起 concurrent.futures.TimeoutError 就是内建 TimeoutError 的别名，等待循环
    不得为了醒来轮询而把它吞掉），且冒泡前停掉仍在运行的 worker；注入了 interrupt 也一样。"""
    engine = FakeEngine({"b": _WHOLE_PASS, "a": _RUNNING_HALF}, tail_after_stop={"a": []})

    def on_job_complete(_jr):
        raise TimeoutError("persistence timed out")

    sink = CollectSink()
    got = outcome(schedule, _rm([_job("a"), _job("b")]), FakeResolver(engine), sink,
                  opts=ScheduleOpts(max_concurrency=2, interrupt=lambda: 0, interrupt_poll_s=0.05), on_job_complete=on_job_complete)
    # 止血：冒泡前停掉仍在运行的 worker；进度显示里两个 job 的事件都是 worker 交出的原样
    assert typed((got, engine.handles["a"].stopped, _events_by_job(sink))) == (
        Raised(TimeoutError, "persistence timed out"), True, {"a": _RUNNING_HALF, "b": _WHOLE_PASS})


def test_interrupt_arriving_during_a_failing_on_job_complete_is_not_acted_on():
    """中断在落库回调执行期间到达（本机保存明细失败、正在退避重试时按下 Ctrl-C），回调随后抛出存储异常：异常冒泡、仍在运行的 worker
    照样被停下，这次中断不再被处置（不调 on_interrupt），组合根因此按运行期落库失败的出口取退出码（ADR 0030 决定三「前台在锁内重试」
    条的代价）。先后由构造固定：a 一直在运行、等被停，b 先完成，中断级别在 b 的回调里才变为 1。"""
    engine = FakeEngine({"b": _WHOLE_PASS, "a": _RUNNING_HALF}, tail_after_stop={"a": []})
    level = [0]
    acted: list[int] = []

    def on_job_complete(jr):
        assert jr.scope_id == "b"
        level[0] = 1  # 信号处理器在回调执行期间记下了中断
        raise OSError(28, "No space left on device")

    sink = CollectSink()
    got = outcome(schedule, _rm([_job("a"), _job("b")]), FakeResolver(engine), sink,
                  opts=ScheduleOpts(max_concurrency=2, interrupt=lambda: level[0], on_interrupt=acted.append, interrupt_poll_s=0.05),
                  on_job_complete=on_job_complete)
    assert typed((got, acted, engine.handles["a"].stopped, _events_by_job(sink))) == (
        Raised(OSError, "[Errno 28] No space left on device"), [], True, {"a": _RUNNING_HALF, "b": _WHOLE_PASS})


def test_force_requested_before_handle_returns_is_honored():
    """起 worker 期间（句柄尚未返回）到达的第二次中断不丢：句柄返回后的首次停止即用零宽限。"""
    import threading as _th

    class SlowStart(FakeEngine):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self.started = _th.Event()
            self.release = _th.Event()

        def run_scope(self, job):
            self.started.set()
            self.release.wait(5.0)
            return super().run_scope(job)

    engine = SlowStart({"a": _RUNNING_HALF}, tail_after_stop={"a": []})
    levels: list[int] = []

    def on_interrupt(level: int) -> None:
        levels.append(level)
        if level == 2:
            engine.release.set()  # 两级都处置完才让句柄返回

    result = schedule(_rm([_job("a")]), FakeResolver(engine), CollectSink(),
                      opts=ScheduleOpts(max_concurrency=1, interrupt=lambda: 2 if engine.started.is_set() else 0,
                                        on_interrupt=on_interrupt, interrupt_poll_s=0.05))
    assert levels == [1, 2]
    h = engine.handles["a"]
    assert h.stop_graces and all(g == 0.0 for g in h.stop_graces)  # 句柄返回后的停止全部零宽限
    assert result.results[0].status == Status.ABORTED
    assert _summary(result).status == Status.ABORTED


def test_interrupt_after_all_jobs_done_but_unconsumed_is_not_acted_on():
    """慢落库回调期间其他 job 已全部完成（future 已完成、尚未消费），随后才到的中断不处置：没有可停的 worker、判定已完整。"""
    import threading as _th
    import time as _t

    a_persist_started = _th.Event()

    def b_gen(_job):
        a_persist_started.wait(5.0)  # 等 a 的落库回调开始后再完成：此时 a 正被消费、b 完成后留在 pending
        yield from _WHOLE_PASS

    engine = FakeEngine({"a": _WHOLE_PASS_A, "b": b_gen})

    def on_job_complete(jr):
        if jr.scope_id == "a":
            a_persist_started.set()
            _t.sleep(0.4)

    levels: list[int] = []
    result = schedule(_rm([_job("a"), _job("b")]), FakeResolver(engine), CollectSink(),
                      opts=ScheduleOpts(max_concurrency=2, interrupt=lambda: 1, on_interrupt=levels.append,
                                        interrupt_poll_s=0.05),
                      on_job_complete=on_job_complete)
    assert _summary(result).status == Status.PASSED
    assert levels == []


def test_interrupt_read_after_the_last_job_finished_is_not_acted_on(monkeypatch):
    """调度循环看过「还有 job 没完成」之后、读到中断之前，最后一个 job 完成，中断在它完成之后才到：不处置。先后这样固定：job 停在
    门闩上，第一次读中断级别的回调放行它、等全部 future 完成之后才报告中断。循环先读中断级别、再看有没有未完成的 job，所以这次
    中断不被处置：on_interrupt 不被调，余下的 job 不再启动的来源为空，结果照常通过。"""
    import concurrent.futures as _cf
    import threading as _th

    import gherkai_core.schedule as schedule_module

    release = _th.Event()
    futures: set = set()
    real_wait = schedule_module._wait_futures

    def recording_wait(pending, **kw):
        futures.update(pending)
        return real_wait(pending, **kw)

    monkeypatch.setattr(schedule_module, "_wait_futures", recording_wait)

    def b_gen(_job):
        release.wait(5.0)
        yield from _WHOLE_PASS

    reported: list[bool] = []

    def interrupt() -> int:
        release.set()
        _cf.wait(futures, timeout=5.0)
        reported.append(all(f.done() for f in futures))
        return 1

    levels: list[int] = []
    result = schedule(_rm([_job("b")]), FakeResolver(FakeEngine({"b": b_gen})), CollectSink(),
                      opts=ScheduleOpts(max_concurrency=1, interrupt=interrupt, on_interrupt=levels.append,
                                        interrupt_poll_s=0.05))
    assert reported == [True]  # 报告中断的那一刻全部 future 已完成
    assert levels == [] and result.stopped_by is None
    assert _summary(result).status == Status.PASSED


def test_stop_start_checks_run_one_at_a_time_so_a_clock_set_back_cannot_reopen_starts():
    """停止启动的时刻一经观察到就记下：一次检查读墙钟、登记来源与记下在同一把锁内完成。先后这样固定：第一次检查登记来源时，另一个
    线程开始第二次检查，这时墙钟已被回拨到停止启动的时刻之前。第二次检查要等第一次做完，随后按已过处理、不再读墙钟。"""
    import threading as _th
    from datetime import timedelta as _td

    from gherkai_core.schedule import _StartsStopped, _StopStart

    deadline = datetime(2026, 1, 1, tzinfo=timezone.utc)
    reads: list[None] = []

    def wall_clock() -> datetime:
        reads.append(None)
        return deadline if len(reads) == 1 else deadline - _td(hours=1)  # 第一次读已过期限，之后都被回拨

    ledger = _StartsStopped()
    stop = _StopStart(wall_clock, deadline, ledger)
    second: list[bool] = []
    threads: list[_th.Thread] = []
    real_note = ledger.note

    def note(source):
        real_note(source)
        t = _th.Thread(target=lambda: second.append(stop.check()))
        threads.append(t)
        t.start()
        t.join(0.3)  # 第二次检查在登记之后、记下之前开始：它应当停在锁上，这里等不到它结束

    ledger.note = note
    assert stop.check() is True
    threads[0].join(5.0)
    assert second == [True] and len(reads) == 1 and ledger.first == "deadline"


# ---- 运行期限与这次 run 的记录（ADR 0054 决策二、五）：墙钟截止时刻、起 worker 与重试之前的检查次序、第三种中止来源、run 级裁决 ----

from gherkai_core.project import DEADLINE_TIMEOUT_MESSAGE, ENDED_ELSEWHERE_ABORT_MESSAGE  # noqa: E402

_DEADLINE_ENDING = RUN_ENDINGS["deadline"]  # 到期的结束写：run 级说明与没有启动的 job 的说明


class _FakeRecord:
    """注入 ScheduleOpts.record 的假记录（落库服务的替身）：claim 对 reject 里的 scope 拒绝并发出停手信号，记下每次认领与认领时刻；
    still_open 返回 open_ 并计数，读到「已结束」同样发出停手信号；ended 是停手信号本身，测试也可以直接置位它（模拟写 job 状态时得知
    run 级已结束）。claim_error / read_error 给出时对应调用抛出它（模拟存储不可达）。signals=False 时认领被拒与读到「已结束」不汇进
    停手信号，用来确认调度循环自己记下这两处发现、不依赖记录一侧。"""

    def __init__(self, *, reject=(), open_: bool = True, claim_error: BaseException | None = None,
                 read_error: BaseException | None = None, signals: bool = True):
        self.claims: list[tuple[str, datetime]] = []
        self.reads = 0
        self.reject = set(reject)
        self.open_ = open_
        self.claim_error = claim_error
        self.read_error = read_error
        self.signals = signals
        self.ended = threading.Event()

    def claim(self, scope_id: str, claimed_at: datetime) -> bool:
        if self.claim_error is not None and scope_id in self.reject:
            raise self.claim_error
        self.claims.append((scope_id, claimed_at))
        if scope_id in self.reject:
            if self.signals:
                self.ended.set()
            return False
        return True

    def still_open(self) -> bool:
        self.reads += 1
        if self.read_error is not None:
            raise self.read_error
        if not self.open_ and self.signals:
            self.ended.set()
        return self.open_

    def ended_elsewhere(self) -> bool:
        return self.ended.is_set()


def _rm_at(jobs: list[Job], deadline_at: str) -> RunMeta:
    return RunMeta(run_id="test-run", created_at="", jobs=tuple(jobs), deadline_at=deadline_at,
                   worker_protocol_version=WORKER_PROTOCOL_VERSION)


def test_job_budget_is_judged_on_the_wall_clock_not_the_monotonic_one():
    """job 的截止时刻按墙钟比较（ADR 0054 决策二第 2 条）：单调时钟一动不动（发起机器休眠时单调时钟不走），墙钟越过认领时刻加预算，
    job 照样按自己的预算超时、说明是原有的预算那一句。"""
    ft = _FakeTime(step=0.0)
    engine = FakeEngine({"a": [ScopeStarted(scope_id="a"), ScenarioStarted(scenario_id="a:0")]}, tail_after_stop={"a": []})
    res = schedule(_rm([_job("a", timeout_s=5.0)]), FakeResolver(engine), _JumpSink(ft, ScenarioStarted, seconds=6.0),
                   opts=ScheduleOpts(clock=lambda: 0.0, wall_clock=ft.wall, max_concurrency=1, heartbeat_interval_s=0.02,
                                     grace_period_s=1.0))
    jr = res.results[0]
    assert (jr.status, jr.error_type, jr.message) == (Status.ERROR, "timeout", "job 超时（预算 5s，已中止）")


_BUDGET_100 = (Status.ERROR, "timeout", "job 超时（预算 100s，已中止）")


@pytest.mark.parametrize("deadline_s, budget_s, expected", [
    (99.5, 100.0, (Status.ABORTED, None, DEADLINE_TIMEOUT_MESSAGE)),  # 期限早于认领时刻加预算：被期限截断
    (100.0, 100.0, _BUDGET_100),  # 两者相等：算 job 自己的预算到点
    (100.5, 100.0, _BUDGET_100),
])
def test_cutoff_is_the_earlier_of_budget_and_run_deadline(deadline_s, budget_s, expected):
    """截止时刻取认领时刻加预算与运行期限中较早的一个，相等时算预算（ADR 0054 决策二第 2 条）；被期限截断的 job 记 aborted、没有归因，
    说明是期限那一句，被自己的预算截断的记 error 加 timeout（ADR 0031 决定一）。全部 job 都有结果时不做结束写，run 的状态按取法、
    不带到期说明（第 4 条）。"""
    ft = _FakeTime(step=0.0)  # 认领时刻恰为假墙钟零点
    record = _FakeRecord()
    engine = FakeEngine({"a": [ScopeStarted(scope_id="a"), ScenarioStarted(scenario_id="a:0")]}, tail_after_stop={"a": []})
    res = schedule(_rm_at([_job("a", timeout_s=budget_s)], ft.at(deadline_s)), FakeResolver(engine), _JumpSink(ft, ScenarioStarted),
                   opts=ft.opts(max_concurrency=1, heartbeat_interval_s=0.02, grace_period_s=1.0, record=record))
    jr = res.results[0]
    assert (jr.status, jr.error_type, jr.message) == expected
    assert record.claims == [("a", _T0)]  # 认领时刻就是起 worker 之前读到的墙钟
    assert res.stopped_by is None
    assert (_summary(res).status, _summary(res).message) == (expected[0], None)


@pytest.mark.parametrize("deadline_s, starts", [(60.0, True), (59.999, False)])
def test_stop_start_boundary_is_strictly_after_deadline_minus_lead(deadline_s, starts):
    """停止启动的时刻是期限减 60 秒，「已过」取严格晚于：恰在那一刻仍启动，晚一点即不启动。"""
    ft = _FakeTime(step=0.0)
    engine = FakeEngine({"a": _passing_events("a", "a:0")})
    res = schedule(_rm_at([_job("a")], ft.at(deadline_s)), FakeResolver(engine), CollectSink(), opts=ft.opts(max_concurrency=1))
    assert ("a" in engine.run_count) is starts
    assert [jr.status for jr in res.results] == ([Status.PASSED] if starts else [])


def test_past_stop_start_starts_nothing_and_the_run_ends_with_the_deadline_ending():
    """一开始就已过停止启动的时刻（ADR 0054 决策二第 1 条）：不认领、不起 worker、不产出判定（不回调 on_job_complete），执行事实里
    没有结果，来路是 deadline；到期的结束写把每个 job 记 skipped 并带到期的说明，run 按取法记 aborted、run 级说明是「已超过允许运行的
    时间」（第 3 条）。设备 job 全部没有启动时设备计量两项为 0、不省键。"""
    ft = _FakeTime()
    record = _FakeRecord()
    engine = FakeEngine({"a": _passing_events("a", "a:0"), "d": _passing_events("d", "d:0")})
    seen: list = []
    res = schedule(_rm_at([_job("a"), _job("d", device="android")], ft.at(30.0)), FakeResolver(engine), CollectSink(),
                   opts=ft.opts(max_concurrency=2, record=record), on_job_complete=seen.append)
    assert engine.run_count == {} and record.claims == [] and seen == [] and res.results == ()
    assert res.stopped_by == "deadline"
    summary = _summary(res)
    assert (summary.status, summary.message) == (Status.ABORTED, _DEADLINE_ENDING.run_message)
    assert [(o.status, o.state.message) for o in summary.jobs] == [(Status.SKIPPED, _DEADLINE_ENDING.skipped_message)] * 2
    assert (summary.device_observed_s, summary.device_observed_missing) == (0.0, 0)


def test_queued_job_after_stop_start_has_no_verdict_and_the_finished_one_keeps_its_own():
    """执行中途越过停止启动的时刻：已在执行、内容完整的 job 保留它的判定；排队中的 job 不启动、不产出判定，由到期的结束写记 skipped，
    run 按取法记 aborted 并带到期的说明。"""
    ft = _FakeTime()
    engine = FakeEngine({"a": _passing_events("a", "a:0"), "b": _passing_events("b", "b:0")})
    seen: list = []
    res = schedule(_rm_at([_job("a"), _job("b")], ft.at(1000.0)), FakeResolver(engine), _JumpSink(ft, ScopeDone, seconds=950.0),
                   opts=ft.opts(max_concurrency=1), on_job_complete=seen.append)
    assert [(jr.scope_id, jr.status) for jr in res.results] == [("a", Status.PASSED)]
    assert [jr.scope_id for jr in seen] == ["a"] and "b" not in engine.run_count
    assert res.stopped_by == "deadline"
    assert (_outcome(res, "b").status, _outcome(res, "b").state.message) == (Status.SKIPPED, _DEADLINE_ENDING.skipped_message)
    assert (_summary(res).status, _summary(res).message) == (Status.ABORTED, _DEADLINE_ENDING.run_message)


def test_running_job_is_stopped_at_the_run_deadline_and_queued_job_stays_without_verdict():
    """到了运行期限，执行中的 job 的截止时刻已到（以期限封顶），走到点停止：内容不完整，记 aborted、没有归因、说明是期限那一句；之后
    排队中的 job 已过停止启动的时刻，不启动。开着 fail-fast 也一样：被期限截断不是这个 job 自己出错，不触发 fail-fast，来路是
    deadline，到期的结束写把排队的 job 记 skipped。"""
    ft = _FakeTime()
    engine = FakeEngine({"a": [ScopeStarted(scope_id="a"), ScenarioStarted(scenario_id="a:0")], "b": _passing_events("b", "b:0")},
                        tail_after_stop={"a": []})
    seen: list = []
    res = schedule(_rm_at([_job("a"), _job("b")], ft.at(1000.0)), FakeResolver(engine), _JumpSink(ft, ScenarioStarted, seconds=1001.0),
                   opts=ft.opts(max_concurrency=1, fail_fast=True, heartbeat_interval_s=0.02, grace_period_s=1.0),
                   on_job_complete=seen.append)
    a = res.results[0]
    assert [jr.scope_id for jr in res.results] == ["a"] and [jr.scope_id for jr in seen] == ["a"]
    assert (a.status, a.error_type, a.message) == (Status.ABORTED, None, DEADLINE_TIMEOUT_MESSAGE)
    assert engine.handles["a"].stopped and "b" not in engine.run_count
    assert res.stopped_by == "deadline"
    assert (_outcome(res, "b").status, _outcome(res, "b").state.message) == (Status.SKIPPED, _DEADLINE_ENDING.skipped_message)
    assert (_summary(res).status, _summary(res).message) == (Status.ABORTED, _DEADLINE_ENDING.run_message)


def test_stop_start_once_observed_is_kept_after_a_clock_rollback():
    """停止启动一经成立不撤销：墙钟先返回已过停止启动的时刻，之后回拨到更早的时刻。看到已过的那次检查拦下 b；回拨之后排队的 c 也不
    启动；来路取记下的事实、不重读墙钟：deadline，到期的结束写给 run 带上「已超过允许运行的时间」，没有启动的 job 不在执行事实里。"""
    t = {"s": 0.0}

    def wall() -> datetime:
        now = _T0 + timedelta(seconds=t["s"])
        if t["s"] >= 950.0:
            t["s"] = 0.0  # 返回已过停止启动的时刻的只有这一次读，之后墙钟回拨到期限之前很远
        return now

    class _Sink(CollectSink):  # a 的内容一完整，墙钟就越过停止启动的时刻（期限减 60 秒）
        def __call__(self, job, event) -> None:
            super().__call__(job, event)
            if isinstance(event, ScopeDone):
                t["s"] = 950.0

    engine = FakeEngine({sid: _passing_events(sid, f"{sid}:0") for sid in ("a", "b", "c")})
    res = schedule(_rm_at([_job("a"), _job("b"), _job("c")], (_T0 + timedelta(seconds=1000)).isoformat()), FakeResolver(engine),
                   _Sink(), opts=ScheduleOpts(max_concurrency=1, heartbeat_interval_s=0, wall_clock=wall))
    assert t["s"] == 0.0  # 已过的时刻确实被读到过、墙钟随后回拨
    assert [jr.scope_id for jr in res.results] == ["a"] and set(engine.run_count) == {"a"}
    assert res.stopped_by == "deadline"
    assert (_summary(res).status, _summary(res).message) == (Status.ABORTED, _DEADLINE_ENDING.run_message)


def test_job_cutoff_once_observed_is_kept_after_a_clock_rollback():
    """job 的截止时刻一经观察到已过就不撤销：事件间检查读到已过本 job 的截止时刻（认领时刻加预算 10 秒），随后的首次仲裁读到回拨
    之后的墙钟。job 仍记超时、说明是预算那一句，不落成中止：没有开 fail-fast，也没有任何中止来源。"""
    state = {"armed": False, "fired": False}

    def wall() -> datetime:
        if state["armed"] and not state["fired"]:
            state["fired"] = True
            return _T0 + timedelta(seconds=20)  # 只有这一次读越过截止时刻，之后墙钟回拨到认领时刻
        return _T0

    class _Sink(CollectSink):  # 第一个事件处理完之后，下一次事件间检查读墙钟时越过截止时刻
        def __call__(self, job, event) -> None:
            super().__call__(job, event)
            if isinstance(event, ScopeStarted):
                state["armed"] = True

    engine = FakeEngine({"a": [ScopeStarted(scope_id="a"), ScenarioStarted(scenario_id="a:0"),
                               ScenarioDone(scenario_id="a:0", status=Status.PASSED), ScopeDone(scope_id="a")]},
                        tail_after_stop={"a": []})
    res = schedule(_rm([_job("a", timeout_s=10.0)]), FakeResolver(engine), _Sink(),
                   opts=ScheduleOpts(max_concurrency=1, heartbeat_interval_s=0, wall_clock=wall, grace_period_s=1.0))
    assert state["fired"]  # 已过的时刻确实被读到过、墙钟随后回拨
    jr = res.results[0]
    assert (jr.status, jr.error_type, jr.message) == (Status.ERROR, "timeout", "job 超时（预算 10s，已中止）")
    assert _summary(res).status == Status.ERROR


def test_claim_rejected_means_ended_elsewhere_and_later_jobs_are_not_claimed():
    """认领被拒即发现 run 已被别处记为已结束：这个 job 不启动，之后的 job 在认领之前就被「已发现」那一项拦下，不再认领；都不产出判定，
    余下的 job 不再启动的来源是 ended-elsewhere（记录已是终态，落库服务不做结束写）。"""
    record = _FakeRecord(reject={"a"})
    engine = FakeEngine({"a": _passing_events("a", "a:0"), "b": _passing_events("b", "b:0")})
    seen: list = []
    res = schedule(_rm([_job("a"), _job("b")]), FakeResolver(engine), CollectSink(),
                   opts=ScheduleOpts(max_concurrency=1, wall_clock=lambda: _T0, record=record), on_job_complete=seen.append)
    assert record.claims == [("a", _T0)] and engine.run_count == {} and seen == [] and res.results == ()
    assert res.stopped_by == "ended-elsewhere"


def test_scheduler_keeps_its_own_discoveries_without_the_record_signal():
    """认领被拒、重试之前读到 run 级终态是调度循环自己看到的发现，当场记下、不等记录一侧把它们汇进停手信号：认领被拒之后的 job 不再
    认领、不启动；读到终态的重试不再进行，这一次的结果不被采用；两种情形来源都是 ended-elsewhere。"""
    record = _FakeRecord(reject={"a"}, signals=False)
    engine = FakeEngine({"a": _passing_events("a", "a:0"), "b": _passing_events("b", "b:0")})
    res = schedule(_rm([_job("a"), _job("b")]), FakeResolver(engine), CollectSink(),
                   opts=ScheduleOpts(max_concurrency=1, wall_clock=lambda: _T0, record=record))
    assert record.claims == [("a", _T0)] and res.results == () and res.stopped_by == "ended-elsewhere"
    assert not record.ended.is_set()  # 记录一侧确实没有给信号

    record = _FakeRecord(open_=False, signals=False)
    engine = FakeEngine({"n": _passing_events("n", "n:0")}, network_crash_after={"n": [0]})
    res = schedule(_rm([_job("n")]), FakeResolver(engine), CollectSink(),
                   opts=ScheduleOpts(max_concurrency=1, network_retry=1, retry_sleep=_NOSLEEP, wall_clock=lambda: _T0, record=record))
    assert (record.claims, record.reads, engine.run_count) == ([("n", _T0)], 1, {"n": 1})
    assert (res.results, res.stopped_by) == ((), "ended-elsewhere")


def test_no_claim_when_the_run_is_already_aborted():
    """认领排在各项检查之后、紧贴起 worker：run 已因 fail-fast 中止时排队的 job 不认领、不启动，来源是 fail-fast（已过停止启动的时刻
    也不认领，见上面「一开始就已过停止启动的时刻」那一条）。"""
    record = _FakeRecord()
    engine = FakeEngine({"crash": _passing_events("crash", "crash:0"), "q": _passing_events("q", "q:0")}, crash_after={"crash": 0})
    res = schedule(_rm([_job("crash"), _job("q")]), FakeResolver(engine), CollectSink(),
                   opts=ScheduleOpts(max_concurrency=1, fail_fast=True, wall_clock=lambda: _T0, record=record))
    assert (record.claims, record.reads) == ([("crash", _T0)], 0)
    assert [(jr.scope_id, jr.status) for jr in res.results] == [("crash", Status.ERROR)] and res.stopped_by == "fail-fast"


def test_ended_elsewhere_check_precedes_abort_for_queued_jobs():
    """排队中的 job 起 worker 之前，「已发现 run 被别处结束」排在「run 已中止」之前、也在认领之前：两者都成立时它不认领、不启动。
    这里 crash job 崩溃之前（同一个 worker 线程里）停手信号已成立，随后它的 error 在判定得出时登记 fail-fast；调度循环这时还没有读停手
    信号，余下的 job 不再启动的来源取最先登记的 fail-fast。记录已被别处结束时落库服务按停手信号收尾、不做结束写。"""
    record = _FakeRecord()

    def crash_gen(job):
        record.ended.set()  # 写 job 状态时得知 run 级已结束
        raise RuntimeError("崩")
        yield  # 使它成为生成器函数：第一次取事件时才执行上面两行

    engine = FakeEngine({"crash": crash_gen, "q": _passing_events("q", "q:0")})
    res = schedule(_rm([_job("crash"), _job("q")]), FakeResolver(engine), CollectSink(),
                   opts=ScheduleOpts(max_concurrency=1, fail_fast=True, wall_clock=lambda: _T0, record=record, interrupt_poll_s=5.0))
    assert [(jr.scope_id, jr.status) for jr in res.results] == [("crash", Status.ERROR)]
    assert "q" not in engine.run_count and (record.claims, record.reads) == ([("crash", _T0)], 0)
    assert res.stopped_by == "fail-fast"


def test_queued_job_is_not_claimed_when_the_abort_source_is_ended_elsewhere(monkeypatch):
    """读停手信号得到「未发现」之后、看中止标志之前，另一个线程以 ended-elsewhere 登记了中止标志：排队中的 job 不认领、不启动、不产出
    判定，来源是 ended-elsewhere。这里直接构造这个状态：中止标志已以 ended-elsewhere 置位，停手信号的读取返回 False。"""
    import gherkai_core.schedule as sch

    monkeypatch.setattr(sch._EndedElsewhere, "seen", lambda self: False)
    orig = sch._Worker.__init__

    def spy(self, *a, **kw):
        orig(self, *a, **kw)
        self.abort_flag.set("ended-elsewhere")

    monkeypatch.setattr(sch._Worker, "__init__", spy)
    record = _FakeRecord()
    engine = FakeEngine({"q": _passing_events("q", "q:0")})
    seen: list = []
    res = schedule(_rm([_job("q")]), FakeResolver(engine), CollectSink(),
                   opts=ScheduleOpts(max_concurrency=1, record=record), on_job_complete=seen.append)
    assert res.results == () and seen == [] and engine.run_count == {} and (record.claims, record.reads) == ([], 0)
    assert res.stopped_by == "ended-elsewhere"


def test_claim_rejected_concurrently_keeps_the_other_queued_job_unclaimed(monkeypatch):
    """两个 job 并发起步，a 的认领被拒：b 恰在读完停手信号（未发现）之后、看中止标志之前碰上 a 登记 ended-elsewhere。b 同样不认领、
    不启动、不产出判定，来源是 ended-elsewhere。钩子把这个交错固定下来：a 的认领等 b 读完停手信号才被拒，b 读完之后等 a 登记完再往下走。"""
    import gherkai_core.schedule as sch

    who = threading.local()
    b_read, a_noted = threading.Event(), threading.Event()
    orig_run, orig_seen, orig_note = sch._Worker.run, sch._EndedElsewhere.seen, sch._EndedElsewhere.note

    def run(self):
        who.scope = self.job.scope_id
        return orig_run(self)

    def seen(self):
        found = orig_seen(self)
        if getattr(who, "scope", None) == "b" and not found and not b_read.is_set():
            b_read.set()
            a_noted.wait(5.0)
        return found

    def note(self):
        orig_note(self)
        if getattr(who, "scope", None) == "a":
            a_noted.set()

    monkeypatch.setattr(sch._Worker, "run", run)
    monkeypatch.setattr(sch._EndedElsewhere, "seen", seen)
    monkeypatch.setattr(sch._EndedElsewhere, "note", note)
    record = _FakeRecord(reject={"a"})
    orig_claim = record.claim

    def claim(scope_id, claimed_at):
        if scope_id == "a":
            b_read.wait(5.0)
        return orig_claim(scope_id, claimed_at)

    record.claim = claim
    engine = FakeEngine({"a": _passing_events("a", "a:0"), "b": _passing_events("b", "b:0")})
    done: list = []
    res = schedule(_rm([_job("a"), _job("b")]), FakeResolver(engine), CollectSink(),
                   opts=ScheduleOpts(max_concurrency=2, wall_clock=lambda: _T0, record=record), on_job_complete=done.append)
    assert b_read.is_set() and a_noted.is_set()  # 交错确实发生
    assert res.results == () and done == [] and engine.run_count == {} and (record.claims, record.reads) == ([("a", _T0)], 0)
    assert res.stopped_by == "ended-elsewhere"


def test_stop_signal_is_polled_with_the_interrupt_cadence_and_stops_running_jobs():
    """停手信号（写 job 状态时得知 run 级已结束）由等待循环按使用方中断的节拍读取：这里没有注入 interrupt、worker 也没有心跳（卡在等停
    里看不到中止标志），仍由主线程当场落定并发停止请求；运行中的 job 记 aborted、说明是「这个 run 已被记为已结束」，排队的不启动。"""
    import time

    record = _FakeRecord()

    class _Sink(CollectSink):
        def __call__(self, job, event) -> None:
            super().__call__(job, event)
            if isinstance(event, ScopeStarted):
                record.ended.set()

    engine = FakeEngine({"a": [ScopeStarted(scope_id="a")], "b": _passing_events("b", "b:0")}, tail_after_stop={"a": []})
    t0 = time.monotonic()
    res = schedule(_rm([_job("a"), _job("b")]), FakeResolver(engine), _Sink(),
                   opts=ScheduleOpts(max_concurrency=1, heartbeat_interval_s=0, grace_period_s=1.0, record=record,
                                     interrupt_poll_s=0.02))
    assert time.monotonic() - t0 < 3.0  # 没等到假 worker 的 5 秒等停超时
    a = res.results[0]
    assert [jr.scope_id for jr in res.results] == ["a"] and "b" not in engine.run_count
    assert (a.status, a.error_type, a.message) == (Status.ABORTED, None, ENDED_ELSEWHERE_ABORT_MESSAGE)
    assert res.stopped_by == "ended-elsewhere"


def test_claim_rejected_for_one_job_stops_the_other_running_job():
    """认领被拒（另一个 job 起 worker 之前）同样停下运行中的 job：worker 线程当场记下，运行中的 job 在下一次事件间检查按首次仲裁记 aborted。"""
    record = _FakeRecord(reject={"b"})
    a_running = threading.Event()

    def a_gen(job):
        yield ScopeStarted(scope_id="a")
        a_running.set()

    engine = FakeEngine({"a": a_gen, "b": _passing_events("b", "b:0")}, tail_after_stop={"a": []})
    orig_claim = record.claim  # b 的认领在 a 已经运行之后才发生

    def claim(scope_id, claimed_at):
        if scope_id == "b":
            a_running.wait(5.0)
        return orig_claim(scope_id, claimed_at)

    record.claim = claim
    res = schedule(_rm([_job("a"), _job("b")]), FakeResolver(engine), CollectSink(),
                   opts=ScheduleOpts(max_concurrency=2, heartbeat_interval_s=0.02, grace_period_s=1.0, record=record))
    assert [jr.scope_id for jr in res.results] == ["a"] and "b" not in engine.run_count
    assert (res.results[0].status, res.results[0].message) == (Status.ABORTED, ENDED_ELSEWHERE_ABORT_MESSAGE)


def test_fail_fast_first_then_ended_elsewhere_keeps_the_fail_fast_message():
    """运行中的 job 的停止原因按首次仲裁落定一次、中止的说明取最先成立的来源：fail-fast 先成立、随后才发现 run 已被别处结束（在 victim
    已被落定、发出停止请求之后），说明仍是 fail-fast 那一句，余下的 job 不再启动的来源也是 fail-fast。"""
    record = _FakeRecord()
    crash_now = threading.Event()

    def crash_gen(job):
        yield ScenarioStarted(scenario_id="c:0")
        crash_now.wait(5)
        raise RuntimeError("崩")

    def on_event(scope_id, i):
        if scope_id == "v":
            crash_now.set()  # v 已运行：让 crash job 崩，fail-fast 先成立

    def on_stop(scope_id):
        if scope_id == "v":
            record.ended.set()

    engine = FakeEngine({"v": [ScopeStarted(scope_id="v")], "c": crash_gen}, on_event=on_event, on_stop=on_stop,
                        tail_after_stop={"v": []})
    res = schedule(_rm([_job("v"), _job("c")]), FakeResolver(engine), CollectSink(),
                   opts=ScheduleOpts(max_concurrency=2, fail_fast=True, heartbeat_interval_s=0.02, grace_period_s=1.0,
                                     record=record, interrupt_poll_s=0.02))
    v = next(jr for jr in res.results if jr.scope_id == "v")
    assert (v.status, v.message) == (Status.ABORTED, "fail-fast：其他 job 失败，本 job 被中止")
    assert res.stopped_by == "fail-fast"


def test_ended_elsewhere_first_then_interrupt_keeps_the_ended_message():
    """反过来：先发现 run 已被别处结束、运行中的 job 已被落定之后使用方才中断（收尾期间），说明仍是「这个 run 已被记为已结束」那一句。"""
    record = _FakeRecord()

    class _Sink(CollectSink):
        def __call__(self, job, event) -> None:
            super().__call__(job, event)
            record.ended.set()  # 写 job 状态时得知 run 级已结束

    engine = FakeEngine({"a": _RUNNING_HALF}, tail_after_stop={"a": []}, tail_delay_s=0.3)  # 收尾拖 0.3 秒，期间中断到达

    def interrupt() -> int:
        h = engine.handles.get("a")
        return 1 if h is not None and h.stopped else 0

    levels: list[int] = []
    res = schedule(_rm([_job("a")]), FakeResolver(engine), _Sink(),
                   opts=ScheduleOpts(max_concurrency=1, interrupt=interrupt, on_interrupt=levels.append, interrupt_poll_s=0.02,
                                     record=record))
    assert levels == [1]
    assert (res.results[0].status, res.results[0].message) == (Status.ABORTED, ENDED_ELSEWHERE_ABORT_MESSAGE)
    assert res.stopped_by == "ended-elsewhere"


def test_interrupt_then_ended_elsewhere_keeps_the_interrupt_message():
    """使用方中断先成立、随后才发现 run 已被别处结束：运行中的 job 的说明仍是中断那一句，来源也是 interrupt。"""
    record = _FakeRecord()
    engine = FakeEngine({"a": _RUNNING_HALF}, tail_after_stop={"a": []}, on_stop=lambda _s: record.ended.set())
    levels: list[int] = []
    res = schedule(_rm([_job("a")]), FakeResolver(engine), CollectSink(),
                   opts=ScheduleOpts(max_concurrency=1, interrupt=lambda: 1 if "a" in engine.handles else 0,
                                     on_interrupt=levels.append, interrupt_poll_s=0.02, record=record))
    assert levels == [1]
    assert (res.results[0].status, res.results[0].message) == (Status.ABORTED, "收到中断信号：本 job 被中止")
    assert res.stopped_by == "interrupt"


def test_ended_found_in_a_persistence_callback_before_an_interrupt_keeps_the_ended_message():
    """落库服务在一次落库回调里发现 run 已结束，使用方中断在这之后才到，两者都早于等待循环的下一次轮询：中止的说明取最先登记的来源，
    被停的 job 记「这个 run 已被记为已结束」。那次回调一直等到中断被处置之后才返回，所以这里看的是等待循环的次序：同一次轮询里先读
    停手信号、再处理中断。"""
    record = _FakeRecord()
    handled = threading.Event()

    def on_event(_job, event):
        if isinstance(event, ScopeStarted):
            record.ended.set()  # 写 job 状态时得知 run 级已结束
            handled.wait(5.0)

    levels: list[int] = []

    def on_interrupt(level: int) -> None:
        levels.append(level)
        handled.set()

    engine = FakeEngine({"a": [ScopeStarted(scope_id="a"), ScenarioStarted(scenario_id="a:0")]}, tail_after_stop={"a": []})
    res = schedule(_rm([_job("a")]), FakeResolver(engine), CollectSink(),
                   opts=ScheduleOpts(max_concurrency=1, interrupt=lambda: 1 if record.ended.is_set() else 0,
                                     on_interrupt=on_interrupt, interrupt_poll_s=0.02, grace_period_s=1.0, record=record),
                   on_event=on_event)
    assert levels == [1]
    assert (res.results[0].status, res.results[0].message) == (Status.ABORTED, ENDED_ELSEWHERE_ABORT_MESSAGE)
    assert res.stopped_by == "ended-elsewhere"


def test_interrupt_registered_before_ended_is_found_in_a_persistence_callback_keeps_the_interrupt_message():
    """反过来：中断先被轮询登记，之后才在一次落库回调里发现 run 已结束：说明是中断那一句，后登记的来源不改写先登记的。"""
    record = _FakeRecord()
    interrupted = threading.Event()  # 中断已登记、停止请求已发出

    def on_event(_job, event):
        if interrupted.is_set():
            record.ended.set()  # 收尾事件的那次写 job 状态时得知 run 级已结束

    engine = FakeEngine({"a": [ScopeStarted(scope_id="a"), ScenarioStarted(scenario_id="a:0")]},
                        tail_after_stop={"a": [ScenarioDone(scenario_id="a:0", status=Status.PASSED)]},
                        on_stop=lambda _s: interrupted.set())
    levels: list[int] = []
    res = schedule(_rm([_job("a")]), FakeResolver(engine), CollectSink(),
                   opts=ScheduleOpts(max_concurrency=1, interrupt=lambda: 1 if "a" in engine.handles else 0,
                                     on_interrupt=levels.append, interrupt_poll_s=0.02, grace_period_s=1.0, record=record),
                   on_event=on_event)
    assert levels == [1] and record.ended.is_set()
    assert (res.results[0].status, res.results[0].message) == (Status.ABORTED, "收到中断信号：本 job 被中止")
    assert res.stopped_by == "interrupt"


def test_ended_found_in_on_event_is_registered_before_a_later_fail_fast():
    """落库服务在 v 的一次落库回调里发现 run 已结束，随后 c 才得出 error 判定（fail-fast 在判定得出时登记），两者都早于等待循环的下一次
    轮询：发现在那次回调返回之后当场登记、先于 fail-fast，v 的说明是「这个 run 已被记为已结束」。c 在发现之前已报出 scope 级 error，
    判定不受后来的中止影响；关掉心跳，事件逐个取出：c 的事件流等 v 的那次回调返回、v 取下一个事件时才结束。"""
    record = _FakeRecord()
    c_reported, v_moved_on = threading.Event(), threading.Event()

    def on_event(job, event):
        if isinstance(event, ScopeStarted) and job.scope_id == "v":
            c_reported.wait(5.0)
            record.ended.set()  # 写 v 的 job 状态时得知 run 级已结束

    def engine_on_event(scope_id, i):
        if scope_id == "v" and i == 1:  # v 的第二个事件产出时，第一个事件的落库回调已经返回
            v_moved_on.set()

    def c_gen(job):
        yield ScopeDone(scope_id="c", status=Status.ERROR, error_type="engine_error", message="未就绪")
        c_reported.set()  # c 的事件循环已处理完 scope 级 error、来取下一个事件
        v_moved_on.wait(5.0)

    engine = FakeEngine({"v": [ScopeStarted(scope_id="v"), ScenarioStarted(scenario_id="v:0")], "c": c_gen},
                        on_event=engine_on_event, tail_after_stop={"v": []})
    res = schedule(_rm([_job("v"), _job("c")]), FakeResolver(engine), CollectSink(),
                   opts=ScheduleOpts(max_concurrency=2, fail_fast=True, heartbeat_interval_s=0, grace_period_s=1.0,
                                     record=record, interrupt_poll_s=5.0),
                   on_event=on_event)
    statuses = {jr.scope_id: (jr.status, jr.message) for jr in res.results}
    assert statuses["v"] == (Status.ABORTED, ENDED_ELSEWHERE_ABORT_MESSAGE)
    assert statuses["c"][0] == Status.ERROR
    assert res.stopped_by == "ended-elsewhere"


def test_ended_found_in_on_job_complete_is_registered_before_a_later_fail_fast(monkeypatch):
    """p、q 同批交给等待循环：落库服务在写其中第一个的终态时发现 run 已结束；第二个的落库回调一直等到 c 得出 error、以 fail-fast 登记
    之后才返回，这都早于等待循环的下一次轮询。发现在第一次回调返回之后当场登记、先于 fail-fast，被停下的 v 的说明是「这个 run 已被记为
    已结束」。c 在发现之前已报出 scope 级 error，判定不受后来的中止影响；关掉心跳、不接 on_event，回调之间没有别处读停手信号。"""
    import time

    import gherkai_core.schedule as sch

    record = _FakeRecord()
    v_started, c_reported, c_go, c_registered = (threading.Event() for _ in range(4))
    calls: list[str] = []
    orig_run, orig_wait = sch._Worker.run, sch._wait_futures

    def run(self):
        try:
            return orig_run(self)
        finally:
            if self.job.scope_id == "c":
                c_registered.set()  # c 的判定已得出，fail-fast 在返回之前已登记

    def wait(fs, timeout=None, return_when=sch.FIRST_COMPLETED):
        done, rest = orig_wait(fs, timeout=timeout, return_when=return_when)
        if done and not calls:  # 第一次有 job 完成时等到 p、q 都完成，两者同批交出（c 与 v 此刻都仍在运行）
            end = time.monotonic() + 5.0
            while sum(f.done() for f in fs) < 2 and time.monotonic() < end:
                time.sleep(0.005)
            done = {f for f in fs if f.done()}
            rest = set(fs) - done
        return done, rest

    def on_job_complete(jr):
        calls.append(jr.scope_id)
        if len(calls) == 1:
            v_started.wait(5.0)
            c_reported.wait(5.0)
            record.ended.set()  # 写这个 job 的终态时得知 run 级已结束
        elif len(calls) == 2:
            c_go.set()
            c_registered.wait(5.0)

    def c_gen(job):
        yield ScopeDone(scope_id="c", status=Status.ERROR, error_type="engine_error", message="未就绪")
        c_reported.set()  # c 的事件循环已处理完 scope 级 error、来取下一个事件
        c_go.wait(5.0)

    def engine_on_event(scope_id, i):
        if scope_id == "v" and i == 0:  # v 已通过起 worker 之前的检查、认领并起了 worker
            v_started.set()

    monkeypatch.setattr(sch._Worker, "run", run)
    monkeypatch.setattr(sch, "_wait_futures", wait)
    engine = FakeEngine({"p": _passing_events("p", "p:0"), "q": _passing_events("q", "q:0"), "c": c_gen,
                         "v": [ScopeStarted(scope_id="v"), ScenarioStarted(scenario_id="v:0")]},
                        on_event=engine_on_event, tail_after_stop={"v": []})
    res = schedule(_rm([_job("p"), _job("q"), _job("c"), _job("v")]), FakeResolver(engine), CollectSink(),
                   opts=ScheduleOpts(max_concurrency=4, fail_fast=True, heartbeat_interval_s=0, grace_period_s=1.0,
                                     record=record, interrupt_poll_s=5.0),
                   on_job_complete=on_job_complete)
    assert sorted(calls[:2]) == ["p", "q"] and c_registered.is_set()  # 交错确实发生
    statuses = {jr.scope_id: (jr.status, jr.message) for jr in res.results}
    assert statuses["v"] == (Status.ABORTED, ENDED_ELSEWHERE_ABORT_MESSAGE)
    assert statuses["c"][0] == Status.ERROR and statuses["p"][0] == statuses["q"][0] == Status.PASSED
    assert res.stopped_by == "ended-elsewhere"


def test_abort_flag_records_only_the_first_cause_under_concurrent_set():
    """并发的两次登记只有第一次记下来源：判空与赋值之间插不进另一次登记。这里让第一次登记读到「尚无来源」之后停一下，给第二个线程插进来
    的机会；它只能等第一次登记完成，读到已有的来源，不再赋值。"""
    import time

    import gherkai_core.schedule as sch

    first_read = threading.Event()
    assigned: list[str] = []

    class _Probe(sch._AbortFlag):
        @property
        def cause(self):
            value = self.__dict__.get("_probe_cause")
            if value is None and threading.current_thread().name == "first":
                first_read.set()
                time.sleep(0.2)  # 第二个线程此刻若能进来，会同样读到「尚无来源」
            return value

        @cause.setter
        def cause(self, value):
            self.__dict__["_probe_cause"] = value
            if value is not None:
                assigned.append(value)

    ledger = sch._StartsStopped()
    flag = _Probe(ledger)
    first = threading.Thread(target=flag.set, args=("fail-fast",), name="first")
    second = threading.Thread(target=lambda: (first_read.wait(5.0), flag.set("interrupt")), name="second")
    first.start()
    second.start()
    first.join(5.0)
    second.join(5.0)
    assert assigned == ["fail-fast"] and flag.cause == "fail-fast" and flag.is_set()
    assert ledger.first == "fail-fast"  # 余下的 job 不再启动的来源同样只记第一次


def test_deadline_passed_at_the_moment_of_decision_wins_over_ended_elsewhere():
    """做出停止决定的那一刻截止时刻已过即为到点：墙钟越过期限的同时发现 run 已被别处结束，运行中的 job 按期限截断记（aborted、期限
    那一句），不记「这个 run 已被记为已结束」那一句。"""
    ft = _FakeTime()
    record = _FakeRecord()

    class _Sink(CollectSink):
        def __call__(self, job, event) -> None:
            super().__call__(job, event)
            if isinstance(event, ScenarioStarted):
                ft.jump(1001.0)
                record.ended.set()

    engine = FakeEngine({"a": [ScopeStarted(scope_id="a"), ScenarioStarted(scenario_id="a:0")]}, tail_after_stop={"a": []})
    res = schedule(_rm_at([_job("a")], ft.at(1000.0)), FakeResolver(engine), _Sink(),
                   opts=ft.opts(max_concurrency=1, heartbeat_interval_s=0.02, grace_period_s=1.0, record=record,
                                interrupt_poll_s=0.02))
    a = res.results[0]
    assert (a.status, a.error_type, a.message) == (Status.ABORTED, None, DEADLINE_TIMEOUT_MESSAGE)


def test_interrupt_then_past_stop_start_ends_the_run_by_the_interrupt():
    """使用方中断之后、排队中的 job 起 worker 之前已过停止启动的时刻：它不启动、不产出判定；余下的 job 不再启动的来源取最先登记的
    interrupt，结束写把它记 skipped、带中断的说明，run 级说明也是中断那一句（退出码按信号取，由组合根给）。"""
    ft = _FakeTime()
    engine = FakeEngine({"a": _RUNNING_HALF, "b": _WHOLE_PASS}, tail_after_stop={"a": []},
                        on_stop=lambda scope: scope == "a" and ft.jump(950.0))  # 中断停下 a 期间墙钟越过停止启动的时刻
    levels: list[int] = []
    res = schedule(_rm_at([_job("a"), _job("b")], ft.at(1000.0)), FakeResolver(engine), CollectSink(),
                   opts=ft.opts(max_concurrency=1, interrupt=lambda: 1 if "a" in engine.handles else 0,
                                on_interrupt=levels.append, interrupt_poll_s=0.02))
    assert levels == [1] and "b" not in engine.run_count
    assert [(jr.scope_id, jr.status, jr.message) for jr in res.results] == [("a", Status.ABORTED, "收到中断信号：本 job 被中止")]
    assert res.stopped_by == "interrupt"
    assert (_outcome(res, "b").status, _outcome(res, "b").state.message) == (Status.SKIPPED, RUN_ENDINGS["interrupt"].skipped_message)
    assert (_summary(res).status, _summary(res).message) == (Status.ABORTED, RUN_ENDINGS["interrupt"].run_message)


def test_fail_fast_registered_before_stop_start_is_the_stop_source(monkeypatch):
    """余下的 job 不再启动的来源取最先登记的一条：fail-fast 在判定得出时登记之后，排队的 q 起 worker 之前的检查才观察到已过停止启动的
    时刻。q 因停止启动而不启动，来源仍是 fail-fast：结束写把 q 记 skipped、带 fail-fast 的说明，run 有 error 即记 error。"""
    import gherkai_core.schedule as sch

    ft = _FakeTime()
    orig_set = sch._AbortFlag.set

    def set_then_pass_stop_start(self, cause="fail-fast"):  # fail-fast 一登记，墙钟就越过停止启动的时刻（期限减 60 秒）
        orig_set(self, cause)
        ft.jump(950.0)

    monkeypatch.setattr(sch._AbortFlag, "set", set_then_pass_stop_start)
    engine = FakeEngine({"crash": _passing_events("crash", "crash:0"), "q": _passing_events("q", "q:0")}, crash_after={"crash": 0})
    res = schedule(_rm_at([_job("crash"), _job("q")], ft.at(1000.0)), FakeResolver(engine), CollectSink(),
                   opts=ft.opts(max_concurrency=1, fail_fast=True))
    assert [(jr.scope_id, jr.status) for jr in res.results] == [("crash", Status.ERROR)] and "q" not in engine.run_count
    assert res.stopped_by == "fail-fast"
    q = _outcome(res, "q")
    assert (q.status, q.state.message) == (Status.SKIPPED, RUN_ENDINGS["fail-fast"].skipped_message)
    assert (_summary(res).status, _summary(res).message) == (Status.ERROR, RUN_ENDINGS["fail-fast"].run_message)


def test_stop_start_observed_before_fail_fast_is_the_stop_source(monkeypatch):
    """反过来：排队的 c 起 worker 之前的检查先观察到已过停止启动的时刻、登记 deadline，此后执行中的 a 才出错、登记 fail-fast。来源是
    deadline：结束写把 c 记 skipped、带到期的说明，run 有 error 即记 error、带到期的 run 级说明。"""
    import gherkai_core.schedule as sch

    ft = _FakeTime()
    observed = threading.Event()
    orig_check = sch._StopStart.check

    def check(self):
        hit = orig_check(self)
        if hit:
            observed.set()
        return hit

    monkeypatch.setattr(sch._StopStart, "check", check)

    def a_gen(job):  # 等 c 的检查观察到停止启动之后才出错
        yield ScopeStarted(scope_id="a")
        observed.wait(5.0)
        raise RuntimeError("崩")

    engine = FakeEngine({"a": a_gen, "b": _passing_events("b", "b:0"), "c": _passing_events("c", "c:0")})
    res = schedule(_rm_at([_job("a"), _job("b"), _job("c")], ft.at(1000.0)), FakeResolver(engine),
                   _JumpSink(ft, ScopeDone, seconds=950.0),  # b 的内容一完整，墙钟就越过停止启动的时刻
                   opts=ft.opts(max_concurrency=2, fail_fast=True))
    assert observed.is_set() and "c" not in engine.run_count
    assert {jr.scope_id: jr.status for jr in res.results} == {"a": Status.ERROR, "b": Status.PASSED}
    assert res.stopped_by == "deadline"
    c = _outcome(res, "c")
    assert (c.status, c.state.message) == (Status.SKIPPED, _DEADLINE_ENDING.skipped_message)
    assert (_summary(res).status, _summary(res).message) == (Status.ERROR, _DEADLINE_ENDING.run_message)


def test_claim_failure_is_a_persistence_failure():
    """认领本身失败（存储不可达）按运行期落库失败处理：异常原样冒泡出 schedule()，冒泡前停掉运行中的 worker，失败的 job 不产出判定。"""
    boom = OSError("存储不可达")
    record = _FakeRecord(reject={"b"}, claim_error=boom)
    a_running = threading.Event()

    def a_gen(job):
        yield ScopeStarted(scope_id="a")
        a_running.set()

    engine = FakeEngine({"a": a_gen, "b": _passing_events("b", "b:0")}, tail_after_stop={"a": []})
    orig_claim = record.claim

    def claim(scope_id, claimed_at):
        if scope_id == "b":
            a_running.wait(5.0)
        return orig_claim(scope_id, claimed_at)

    record.claim = claim
    seen: list = []
    sink = CollectSink()
    got = outcome(schedule, _rm([_job("a"), _job("b")]), FakeResolver(engine), sink,
                  opts=ScheduleOpts(max_concurrency=2, heartbeat_interval_s=0, grace_period_s=1.0, wall_clock=lambda: _T0, record=record),
                  on_job_complete=seen.append)
    # 记录上只有 a 的那次认领写成（b 的认领抛出，没有记下），没有重试之前的读；进度显示里只有 a 交出的那一条
    assert typed((got, got.error is boom, record.claims, record.reads, _events_by_job(sink))) == (
        Raised(OSError, "存储不可达"), True, [("a", _T0)], 0, {"a": [ScopeStarted(scope_id="a", session_id=None, type="scope_started")]})
    assert engine.handles["a"].stopped and "b" not in engine.run_count and all(jr.scope_id != "b" for jr in seen)


# ---- 重试之前的检查（ADR 0054 决策二「上一次尝试已经结束、正在等待重试的 job」一条）：产品的 run 不开 job 级重试，规则在调度层核 ----

_NOT_RETRIED_DEADLINE = "这个 run 已接近或超过允许运行的时间：未再重试"
_NOT_RETRIED_FAIL_FAST = "fail-fast：其他 job 失败，未再重试"
_NOT_RETRIED_INTERRUPT = "收到中断信号：未再重试"


@pytest.mark.parametrize("hold, expected, reads", [
    ({"deadline", "ended", "abort", "closed"}, _NOT_RETRIED_DEADLINE, 0),
    ({"ended", "abort", "closed"}, None, 0),
    ({"abort", "closed"}, _NOT_RETRIED_FAIL_FAST, 0),
    ({"interrupt", "closed"}, _NOT_RETRIED_INTERRUPT, 0),
    ({"closed"}, None, 1),
])
def test_retry_checks_run_in_order_and_note_the_first_hit(monkeypatch, hold, expected, reads):
    """退避期间成立的停止原因按次序检查、取最先命中的一条：已过停止启动的时刻；已发现 run 被别处结束；run 已中止（说明按中止来源区分
    fail-fast 与使用方中断）；读到 run 级已是终态。命中即不再重试。命中已过停止启动或 run 已中止时保留上一次的 network_error 判定并
    注明原因，经 on_job_complete 作为终态写下；命中「已发现 run 被别处结束」（含读到终态）时这一次的结果不被采用：不进执行事实、
    不回调（expected 为 None，ADR 0054 决策五）。前三项命中时不读存储。重试不再认领：认领只在第一次起 worker 之前做一次。"""
    import gherkai_core.schedule as sch

    ft = _FakeTime()
    record = _FakeRecord()
    captured = {}
    orig = sch._Worker.__init__

    def spy(self, *a, **kw):
        orig(self, *a, **kw)
        captured["w"] = self

    monkeypatch.setattr(sch._Worker, "__init__", spy)

    def backoff(_s):  # 上一次尝试已经结束、正在等待重试时，这些原因同时成立
        if "deadline" in hold:
            ft.jump(950.0)
        if "ended" in hold:
            record.ended.set()
        if "abort" in hold:
            captured["w"].abort_flag.set("fail-fast")
        if "interrupt" in hold:
            captured["w"].abort_flag.set("interrupt")
        if "closed" in hold:
            record.open_ = False

    engine = FakeEngine({"n": _passing_events("n", "n:0")}, network_crash_after={"n": [0]})
    seen: list = []
    res = schedule(_rm_at([_job("n")], ft.at(1000.0)), FakeResolver(engine), CollectSink(),
                   opts=ft.opts(max_concurrency=1, network_retry=1, retry_sleep=backoff, record=record),
                   on_job_complete=seen.append)
    assert engine.run_count["n"] == 1
    # 认领时刻是假墙钟在起 worker 之前的读数：单调时钟每读一次假时间就前进一步，认领之前读了几次不归用例控制，按要素比
    claimed_at = matching("<假墙钟零点之后一秒之内的时刻>", lambda t: type(t) is datetime and _T0 <= t < _T0 + timedelta(seconds=1))
    assert typed((record.claims, record.reads)) == ([("n", claimed_at)], reads)
    if expected is None:
        assert res.results == () and seen == []
        return
    (jr,) = res.results
    assert (jr.status, jr.error_type) == (Status.ERROR, "network_error")
    assert jr.message.endswith("；" + expected), jr.message
    assert [x.message for x in seen] == [jr.message]


def test_retry_proceeds_after_one_read_without_claiming_again():
    """检查都不命中时照常重试：重新起 worker 之前读一次 run 级状态、不再认领，截止时刻沿用第一次认领时算出的那个。"""
    record = _FakeRecord()
    engine = FakeEngine({"n": _passing_events("n", "n:0")}, network_crash_after={"n": [0, 0]})
    res = schedule(_rm([_job("n")]), FakeResolver(engine), CollectSink(),
                   opts=ScheduleOpts(max_concurrency=1, network_retry=2, retry_sleep=_NOSLEEP, wall_clock=lambda: _T0, record=record))
    assert engine.run_count["n"] == 3 and res.results[0].status == Status.PASSED
    assert (record.claims, record.reads) == ([("n", _T0)], 2)


def test_retry_found_ended_before_backoff_drops_the_result_without_waiting():
    """上一次尝试结束时 run 已被别处结束（这次尝试期间写 job 状态时得知）：不必等退避、不读存储，这一次的结果不被采用，不进执行事实。"""
    record = _FakeRecord()
    sleeps: list[float] = []

    def gen(job):
        record.ended.set()
        return iter([])

    engine = FakeEngine({"n": gen}, network_crash_after={"n": [0]})
    res = schedule(_rm([_job("n")]), FakeResolver(engine), CollectSink(),
                   opts=ScheduleOpts(max_concurrency=1, network_retry=1, retry_sleep=sleeps.append, record=record,
                                     interrupt_poll_s=5.0))  # 主线程这期间不轮询：这次尝试的判定只由 worker 自己给出
    assert sleeps == [] and record.reads == 0 and engine.run_count["n"] == 1
    assert (res.results, res.stopped_by) == ((), "ended-elsewhere")


def test_retry_drops_the_result_when_the_abort_source_is_ended_elsewhere(monkeypatch):
    """等待重试的 job 碰上同一个交错：退避期间另一个线程以 ended-elsewhere 登记了中止标志，而停手信号的读取返回 False。重新启动之前的
    检查按「已发现 run 被别处结束」处理，不按 fail-fast：这一次的结果不被采用；中止标志那一项已命中，不再读存储。"""
    import gherkai_core.schedule as sch

    monkeypatch.setattr(sch._EndedElsewhere, "seen", lambda self: False)
    captured = {}
    orig = sch._Worker.__init__

    def spy(self, *a, **kw):
        orig(self, *a, **kw)
        captured["w"] = self

    monkeypatch.setattr(sch._Worker, "__init__", spy)
    record = _FakeRecord()
    engine = FakeEngine({"n": _passing_events("n", "n:0")}, network_crash_after={"n": [0]})
    res = schedule(_rm([_job("n")]), FakeResolver(engine), CollectSink(),
                   opts=ScheduleOpts(max_concurrency=1, network_retry=1, record=record,
                                     retry_sleep=lambda _s: captured["w"].abort_flag.set("ended-elsewhere")))
    assert engine.run_count["n"] == 1 and record.reads == 0
    assert (res.results, res.stopped_by) == ((), "ended-elsewhere")


def test_retry_is_not_restarted_after_a_clock_rollback_once_stop_start_was_observed(monkeypatch):
    """停止启动一经成立不撤销，对等待重试的 job 同样成立：n 退避期间，排队的 b 的检查读到已过停止启动的时刻、没有启动；随后墙钟回拨到
    更早的时刻，n 重新启动之前的检查仍按已过处理，不再重试、注明原因。来路是 deadline：到期的结束写记下 b，run 有 error 即记 error，
    带「已超过允许运行的时间」。"""
    import gherkai_core.schedule as sch

    t = {"s": 0.0}
    in_backoff, b_done = threading.Event(), threading.Event()
    orig_run = sch._Worker.run

    def run(self):
        if self.job.scope_id != "b":
            return orig_run(self)
        in_backoff.wait(5.0)  # b 在 n 等待重试期间才起步
        try:
            return orig_run(self)
        finally:
            b_done.set()

    def backoff(_s):
        t["s"] = 950.0  # 越过停止启动的时刻（期限减 60 秒）
        in_backoff.set()
        b_done.wait(5.0)
        t["s"] = 10.0  # b 的检查已经看到已过，墙钟随后回拨

    monkeypatch.setattr(sch._Worker, "run", run)
    engine = FakeEngine({"n": _passing_events("n", "n:0"), "b": _passing_events("b", "b:0")}, network_crash_after={"n": [0]})
    res = schedule(_rm_at([_job("n"), _job("b")], (_T0 + timedelta(seconds=1000)).isoformat()), FakeResolver(engine), CollectSink(),
                   opts=ScheduleOpts(max_concurrency=2, network_retry=1, retry_sleep=backoff,
                                     wall_clock=lambda: _T0 + timedelta(seconds=t["s"])))
    assert b_done.is_set() and engine.run_count == {"n": 1}
    n = res.results[0]
    assert [jr.scope_id for jr in res.results] == ["n"] and n.error_type == "network_error"
    assert n.message.endswith("；" + _NOT_RETRIED_DEADLINE), n.message
    assert res.stopped_by == "deadline" and _outcome(res, "b").status == Status.SKIPPED
    assert (_summary(res).status, _summary(res).message) == (Status.ERROR, _DEADLINE_ENDING.run_message)


def test_retry_read_failure_is_a_persistence_failure():
    """重试之前那次读本身失败（存储不可达）按运行期落库失败处理：异常原样冒泡出 schedule()，不再重试、不产出判定。"""
    boom = OSError("存储不可达")
    record = _FakeRecord(read_error=boom)
    engine = FakeEngine({"n": _passing_events("n", "n:0")}, network_crash_after={"n": [0]})
    seen: list = []
    sink = CollectSink()
    got = outcome(schedule, _rm([_job("n")]), FakeResolver(engine), sink,
                  opts=ScheduleOpts(max_concurrency=1, network_retry=1, retry_sleep=_NOSLEEP, wall_clock=lambda: _T0, record=record),
                  on_job_complete=seen.append)
    # 重试不再认领：记录上只有第一次尝试之前的那一次认领，随后是重试之前的那一次读
    assert typed((got, got.error is boom, engine.run_count, seen, record.claims, record.reads, sink.pairs)) == (
        Raised(OSError, "存储不可达"), True, {"n": 1}, [], [("n", _T0)], 1, [])
