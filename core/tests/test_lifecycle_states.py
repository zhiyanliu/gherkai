"""job 生命周期态 + severity 单测（ADR 0031）：skipped/aborted/pending/running、severity 序、scenario 判定到 job 判定的归约。

纯逻辑 + 内存假 Engine（不起子进程），验证 fail-fast 下两类「未正常完成」被正确区分：已启动而被中止的 job 由终结函数判 aborted，
没有启动的 job 不在执行事实里、由结束写记 skipped（这里用没有记录时同一组作用 `run_status.state_without_record` 核对）。
"""
from __future__ import annotations

import sys
import threading
from pathlib import Path

from gherkai_core.model import (
    TERMINAL_STATUSES,
    JobState,
    RunState,
    ScenarioStarted,
    ScopeStarted,
    Status,
    StepDone,
    Target,
    Votes,
    _STATUS_SEVERITY,
    severity,
)
from gherkai_core.model import Job, JobResult
from gherkai_core.project import _aggregate
from gherkai_core.run_status import state_without_record
from gherkai_core.schedule import ScheduleOpts, schedule
from gherkai_core.serialize import job_result_from_dict, job_result_to_dict
from tests.fake_engine import CollectSink, FakeEngine, FakeResolver, FakeWorkerHandle
from tests.test_schedule import _FakeTime, _job, _passing_events, _rm

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli" / "tests"))
from _exits import Raised, outcome, typed  # noqa: E402


def _bare_result(job: Job, status: Status, *, session_id: str | None = None, error_type: str | None = None,
                 message: str | None = None) -> JobResult:
    """没有 scenario 结果、计量与产物的一份 JobResult（期望里用，存下再读回的用例也拿它作输入），各字段按关键字写全。"""
    return JobResult(job=job, status=status, scenarios=[], session_id=session_id, total_tokens=None, total_time_worked_s=None,
                     duration_ms=None, report_refs=(), error_type=error_type, message=message, sessions=[], device_observed_s=None,
                     device_observed_missing=None)


def _job_state(scope_id: str, status: Status, *, message: str | None = None) -> JobState:
    """期望里没有会话、认领与明细标识的一份 JobState，各字段按关键字写全。"""
    return JobState(scope_id=scope_id, status=status, session_id=None, claimed_at=None, result_id=None, message=message)


# 期望里的 JobResult、JobState 与 RunState 经被测的同一个构造函数，构造时改写了某一项对两侧同样起作用：各用例要守的判定（状态、
# 错误类型、说明）另从取回的值里取出，与字面量相比

def _verdicts(results) -> list[tuple]:
    """执行事实里各 job 的 (scope_id, 状态, 错误类型)，按先后。"""
    return [(jr.scope_id, jr.status, jr.error_type) for jr in results]


# ---- serialize round-trip 覆盖新态（ADR 0031 touch-point）----
def test_new_states_round_trip():
    # Status(str,Enum) 接受新字符串，JobResult 存下再读回与存下的那一份按值连同类型相同——补单测护住，免回归
    job = Job(scope_id="s", scope_name="s", engine="midscene", scenarios=(), assertion_votes=1, timeout_s=300.0,
              target=Target(device="desktop", ui_kind="web", app=None), device_request=None)
    for st in (Status.SKIPPED, Status.ABORTED, Status.PENDING, Status.RUNNING):
        sent = _bare_result(job, st)
        back = job_result_from_dict(job_result_to_dict(sent))
        assert typed((back, back.status)) == typed((sent, st))


# ---- severity 数值序（ADR 0031 决定二）----
def test_severity_order_fixes_string_sort_trap():
    # 避开 'error' < 'failed' 字母序反向坑：severity 上 error 必须 > failed
    assert severity(Status.ERROR) > severity(Status.FAILED) > severity(Status.PASSED)
    # 但字符串字母序是反的（证明「绝不拿 Status 字符串比大小」的必要性）
    assert Status.ERROR.value < Status.FAILED.value  # 'error' < 'failed' 字母序——若拿它比 severity 就错了


def test_severity_skipped_lightest_aborted_heaviest():
    sev = _STATUS_SEVERITY
    assert sev[Status.SKIPPED] == min(sev.values())   # skipped 最轻（没执行，最该被无视）
    assert sev[Status.ABORTED] == max(sev.values())   # aborted 最重（有现场，最该被人看）


def test_pending_running_have_no_severity():
    # 前置态不是判定结论，无 severity（查表即编程错误）
    for st, key in ((Status.PENDING, "<Status.PENDING: 'pending'>"), (Status.RUNNING, "<Status.RUNNING: 'running'>")):
        assert outcome(severity, st) == Raised(KeyError, key), f"{st} 不该有 severity"


# ---- 终态真源（ADR 0031 决定一·补末条）----
def test_terminal_statuses_is_everything_but_the_two_pre_terminal():
    # 锁真源集合：新增终态自动入集（取补定义），只有新增前置态才需改——两条都由本断言看住
    assert TERMINAL_STATUSES == frozenset(
        {Status.PASSED, Status.FAILED, Status.ERROR, Status.SKIPPED, Status.ABORTED}
    )
    assert frozenset(Status) - TERMINAL_STATUSES == frozenset({Status.PENDING, Status.RUNNING})


def test_terminal_statuses_equals_severity_table_keys():
    # 恒等式（决定二：severity 只给终态定义）——漂移则 severity(新终态) KeyError 或前置态被误排序
    terminal = frozenset({Status.PASSED, Status.FAILED, Status.ERROR, Status.SKIPPED, Status.ABORTED})
    assert (TERMINAL_STATUSES, frozenset(_STATUS_SEVERITY)) == (terminal, terminal)


# ---- _aggregate：scenario 判定到 job 判定的归约（ADR 0031 决定三「scenario 判定到 job 判定的归约是另一条路径」条）----
def test_aggregate_reduces_the_three_worker_states():
    # 只喂 worker 报的三态：有 error 为 error，否则有 failed 为 failed，否则 passed
    assert _aggregate([Status.PASSED, Status.FAILED, Status.ERROR]) == Status.ERROR
    assert _aggregate([Status.ERROR, Status.PASSED]) == Status.ERROR
    assert _aggregate([Status.PASSED, Status.FAILED]) == Status.FAILED
    assert _aggregate([Status.PASSED, Status.PASSED]) == Status.PASSED
    assert _aggregate([Status.FAILED]) == Status.FAILED


def test_aggregate_rejects_empty_input_and_states_outside_the_three():
    # 判定集为空的情形终结函数先判 error，走不到这里；core 派生态与前置态不是 scenario 判定。两者都是调用方的错，抛出而不给一个取值
    assert outcome(_aggregate, []) == Raised(ValueError, "scenario 判定集为空：终结函数应先把它判为 error")
    for extra, name in ((Status.SKIPPED, "skipped"), (Status.ABORTED, "aborted"), (Status.PENDING, "pending"),
                        (Status.RUNNING, "running")):
        rejected = Raised(ValueError, f"scenario 判定只有 passed、failed、error 三态，现有 ['{name}']")
        assert (outcome(_aggregate, [Status.PASSED, extra]), outcome(_aggregate, [extra])) == (rejected, rejected)


# ---- fail-fast：排队没起 → 不启动、不进执行事实，由结束写记 SKIPPED（worker 从未 spawn）----
def test_fail_fast_queued_job_is_skipped():
    # max_concurrency=1 串行：crash 先运行→崩→set abort_flag→第二个 job 还在排队→启动前命中 abort 检查→不启动、留在 pending
    jobs = [_job("crash"), _job("queued")]
    engine = FakeEngine(
        behaviors={
            "crash": _passing_events("crash", "crash:0"),
            "queued": _passing_events("queued", "queued:0"),
        },
        crash_after={"crash": 0},  # crash 立刻崩
    )
    meta = _rm(jobs)
    ex = schedule(
        meta, FakeResolver(engine), CollectSink(),
        opts=ScheduleOpts(max_concurrency=1, fail_fast=True),
    )
    # 执行事实里只有触发者 crash（自身崩），queued 没有判出结果；余下的 job 不再启动的来源是 fail-fast；
    # 关键：queued 的 worker 从未被 run_scope（没花钱），只有 crash 起过一次
    assert typed((ex.results, ex.stopped_by, engine.run_count, _verdicts(ex.results))) == typed((
        (_bare_result(jobs[0], Status.ERROR, error_type="engine_error",
                      message="worker 异常：fake worker crash 在第 0 个事件后崩溃；事件记录在这里中断，之后开过的远程会话可能没有记全，"
                              "需要时请到控制台核对"),),
        "fail-fast", {"crash": 1}, [("crash", Status.ERROR, "engine_error")]))
    # 由结束写记 skipped（没有记录时同一组作用），说明取 fail-fast 一行；run 级仍 error（crash 顶上去）
    state = state_without_record(meta, ex.results, ex.stopped_by, ended_at="t1")
    queued = state.jobs["queued"]
    skipped = "fail-fast：其他 job 出错，本 job 没有启动"
    assert typed((state, (state.status, queued.status, queued.message, queued.session_id))) == typed((RunState(
        run_id="test-run", status=Status.ERROR,
        jobs={"crash": _job_state("crash", Status.ERROR), "queued": _job_state("queued", Status.SKIPPED, message=skipped)},
        started_at=None, ended_at="t1", high_water_mark=None, message="有 job 出错，余下的 job 不再启动（fail-fast）", claim_count=0),
        (Status.ERROR, Status.SKIPPED, skipped, None)))


# 死锁逃生用的宽松超时（秒）：远大于正常执行（~0.01s），仅防「放行信号因逻辑 bug 永不到来」时测试永久挂死。
# **正常路径绝不该触及它**——用它的两个夹具（_AbortProbeEngine / _NetRaiseEngine）都配了后置断言校验确被真正
# 放行（gate_released=True），超时（False）视为测试失败，绝不让超时静默退化成误判（本文件两个 fail-fast 夹具
# 曾各有一条此类残留 flaky：短超时兜底打破「被放行 ⟺ abort_flag 已 set」耦合，对抗验证暴露后统一改无限等 + 断言）。
_DEADLOCK_ESCAPE_S = 30.0


# ---- fail-fast：运行到一半被掐 → ABORTED（已 spawn、有现场）----
# 标准 FakeEngine 在被 stop 时「协作式干净返回」→偏向 passed，且并发下 victim 常在 crash 崩之前/之后被
# SKIPPED，无法确定性命中 ABORTED 分支。故用一个小专用 engine 确定性复现「已 spawn、运行到一半、收到 stop
# 后仍越过 abort 检查」：victim 先吐一个事件（已有现场）→ 阻塞等 crash 崩并 set abort_flag → 再吐事件，
# 让 schedule 的事件间 abort 检查（schedule.py 的 abort_flag 分支）确定性命中 → ABORTED。
class _AbortProbeEngine:
    def __init__(self) -> None:
        self.handles: dict[str, FakeWorkerHandle] = {}
        self.run_count: dict[str, int] = {}
        self.crashed = threading.Event()   # crash 已崩并（由 schedule）set 了 abort_flag
        self.victim_started = threading.Event()  # victim 已吐过首个事件（已有现场）
        self.gate_released = False  # victim 是否被真正放行（True）而非死锁逃生超时（False）——供测试后置断言

    def run_scope(self, job):
        h = FakeWorkerHandle()
        self.handles[job.scope_id] = h
        self.run_count[job.scope_id] = self.run_count.get(job.scope_id, 0) + 1
        return h, self._gen(job, h)

    def _gen(self, job, handle):
        if job.scope_id == "crash":
            self.victim_started.wait(timeout=_DEADLOCK_ESCAPE_S)  # 先让 victim 起来、吐出首事件，保证它"已 spawn 有现场"
            raise RuntimeError("crash 立刻崩")    # schedule 收到→记 error→set abort_flag
        # victim：吐首事件（建立现场）→ 等 crash 崩 + abort 生效 → 之后**持续**吐事件（不因 handle.stopped
        # 提前收尾）。关键（去 flake）：schedule 的 abort 检查在**事件间**（下一次迭代的循环顶），故 abort 生效后
        # 必须还有下一个事件被 next() 拉出来、触发那次检查 → 命中 abort 分支 → ABORTED。若像原来只吐一个 StepDone
        # 就自然结束（或一醒来见 stopped 就 return），for 可能在 abort 检查前 StopIteration 正常收尾 → 误判 PASSED。
        # schedule 命中 abort 分支后 return、不再 next() 本生成器，故实际不会走满 range（1000 只是防御性上限）。
        yield ScenarioStarted(scenario_id="victim:0")
        self.victim_started.set()
        # 接近无限等（_DEADLOCK_ESCAPE_S 仅死锁逃生）：**不用短超时兜底**——短超时会打破「被放行 ⟺ abort_flag
        # 已 set」的耦合：极端饥饿下 wait 超时先于 _stop_all 返回，victim 带 abort_flag=False 继续吐 StepDone →
        # abort 检查读 False → 一路吐完自然收尾 → 误判 PASSED（与姊妹测试 test_network_error_during_abort 同源的
        # 残留 flaky，对抗验证暴露）。gate_released 记录是否真放行（非超时逃生）供测试后置断言，杜绝超时静默退化。
        self.gate_released = self.crashed.wait(timeout=_DEADLOCK_ESCAPE_S)
        for i in range(1000):
            yield StepDone(scenario_id="victim:0", step_index=i, status=Status.PASSED, votes=Votes(3, 3))


def test_fail_fast_inflight_job_is_aborted():
    engine = _AbortProbeEngine()
    jobs = [_job("crash"), _job("victim")]

    # 放行信号必须精确对应「abort_flag 已 set」。曾出现过的问题：crash 崩溃时 schedule 会 self._stop() 停**它自己**的
    # handle（schedule.py except 分支），这早于主线程 _stop_all() 的 abort_flag.set()——若见任意 stop 就放行，
    # victim 会在 abort_flag 还是 False 时醒来吐事件、一路查到 False → 误判 PASSED（flaky 根因）。
    # 正解：只在 **victim 自己的 handle** 被 stop 时才放行——victim 的 handle 只由 _stop_all() 停，那时 abort_flag 必已 set。
    orig_stop = FakeWorkerHandle.stop

    def stop_hook(self, grace_period_s):
        if self is engine.handles.get("victim"):  # 只认 victim 被停（即 _stop_all，abort_flag 已 set），不认 crash 自停
            engine.crashed.set()
        return orig_stop(self, grace_period_s)

    FakeWorkerHandle.stop = stop_hook
    meta = _rm(jobs)
    try:
        ex = schedule(
            meta, FakeResolver(engine), CollectSink(),
            opts=ScheduleOpts(max_concurrency=2, fail_fast=True, grace_period_s=0.1),
        )
    finally:
        FakeWorkerHandle.stop = orig_stop

    # 前置校验：victim 确被真正放行（crashed.set()，即 _stop_all 已 abort_flag.set()），而非死锁逃生超时——
    # 后者意味着「被放行 ⟺ abort_flag 已 set」耦合被超时旁路打破，此时 ABORTED 断言即便偶过也不可信。
    assert engine.gate_released, "victim 未被真正放行（crashed 超时），耦合被打破——测试环境异常，非有效断言"
    # victim 已 spawn（区别于 skipped 的从未 spawn），运行到一半被 fail-fast 掐：记 aborted、不带 errorType（不是引擎故障，是被叫停；
    # 关键回归：被牵连中止绝不再记成 error，ADR 0031）
    assert typed((ex.results, ex.stopped_by, engine.run_count, _verdicts(ex.results))) == typed((
        (_bare_result(jobs[0], Status.ERROR, error_type="engine_error",
                      message="worker 异常：crash 立刻崩；事件记录在这里中断，之后开过的远程会话可能没有记全，需要时请到控制台核对"),
         _bare_result(jobs[1], Status.ABORTED, message="fail-fast：其他 job 失败，本 job 被中止")),
        "fail-fast", {"crash": 1, "victim": 1}, [("crash", Status.ERROR, "engine_error"), ("victim", Status.ABORTED, None)]))
    # run 级仍 error（crash 顶上去）：两个 job 都有结果，run 状态按取法由它们算出
    state = state_without_record(meta, ex.results, ex.stopped_by, ended_at="t1")
    assert typed((state, state.status)) == typed((RunState(
        run_id="test-run", status=Status.ERROR,
        jobs={"crash": _job_state("crash", Status.ERROR), "victim": _job_state("victim", Status.ABORTED)},
        started_at=None, ended_at="t1", high_water_mark=None, message=None, claim_count=0), Status.ERROR))


# ---- severity 完整传递序（ADR 0031 决定二）：一行锁定全序，抗中间调换回归 ----
def test_severity_full_chain():
    # 现有 test_severity_* 只验两端极值 + 中间三态；这里锁定完整 5 态传递序
    assert (severity(Status.SKIPPED) < severity(Status.PASSED) < severity(Status.FAILED)
            < severity(Status.ERROR) < severity(Status.ABORTED))


# ---- WorkerNetworkError 竞态块按 abort_flag 拆分（最易回归的坑）----
# schedule.py 的 except WorkerNetworkError 块有三子分支：abort_flag→ABORTED / 超时→error+timeout / else→network_error。
# 超时与 fail-fast 两条路径都会主动停 worker，故网络块的回填判据取 abort_flag。现有 network 测试只命中
# else 分支，timeout 测试命中的是事件循环里的 deadline 而非 network 块里的重判——故专门复现这两条竞态子分支。
from gherkai_core.errors import WorkerNetworkError  # noqa: E402


class _NetRaiseEngine:
    """victim job 的 worker：等一个 gate 放行后才抛 WorkerNetworkError（模拟「建连退避期间」被中止/超时后以退出码 80 结束）。
    crash job：立刻崩，让 schedule set abort_flag（fail-fast 场景用）。

    **确定性同步（去 flake 关键）**：victim 对 gate 用**接近无限**的等待（_DEADLOCK_ESCAPE_S，仅作死锁逃生），
    **不用短超时兜底**——短超时会打破「被放行 ⟺ abort_flag 已 set」的耦合：极端调度饥饿下 wait 超时先于
    _stop_all 返回，victim 带 abort_flag=False 往下抛 → 误落 network_error（实测 ~0.8% 残留 flaky，对抗验证
    暴露）。改无限等 + 后置断言 gate 确被放行后，「被放行」与「abort_flag 已 set」由 _stop_all 的程序序
    （先 set 后 stop）刚性耦合，无超时旁路。crash 的 entered.wait 同理放宽。gate_released 记录放行事实供断言。"""
    def __init__(self, gate: threading.Event, set_on_victim_entry: threading.Event | None = None):
        self.handles: dict = {}
        self.run_count: dict = {}
        self._gate = gate
        self._entered = set_on_victim_entry
        self.gate_released = False  # victim 是否被真正放行（True）而非死锁逃生超时（False）——供测试后置断言

    def run_scope(self, job):
        h = FakeWorkerHandle()
        self.handles[job.scope_id] = h
        self.run_count[job.scope_id] = self.run_count.get(job.scope_id, 0) + 1
        return h, self._gen(job)

    def _gen(self, job):
        if job.scope_id == "crash":
            # crash 必须等 victim 先进入事件循环（过了启动前 abort 检查）才崩——否则 victim 不会启动、不会被判 ABORTED
            if self._entered is not None:
                self._entered.wait(timeout=_DEADLOCK_ESCAPE_S)
            raise RuntimeError("crash 崩 → set abort_flag")
        # victim：先吐一个事件证明已 spawn、在事件循环里（过了启动前检查）；宣告 entered；
        # 再 wait gate（被 fail-fast stop 时放行）→ 抛网络故障 → 命中 except WorkerNetworkError 块的 abort 分支。
        yield ScopeStarted(scope_id="victim", session_id="sess-v")
        if self._entered is not None:
            self._entered.set()
        # 接近无限等（仅死锁逃生）：正常必被 gate.set() 唤醒。记录是否真放行（非超时）供断言。
        self.gate_released = self._gate.wait(timeout=_DEADLOCK_ESCAPE_S)
        raise WorkerNetworkError("victim 建连失败、以网络故障退出码退出")


def test_network_error_during_abort_is_aborted_not_network():
    # 竞态：worker 已在事件循环里、abort_flag 已 set 后才抛 WorkerNetworkError → 走 abort 分支 → ABORTED（非 network_error）
    gate = threading.Event()
    entered = threading.Event()
    engine = _NetRaiseEngine(gate, set_on_victim_entry=entered)
    # victim 被 stop 时（schedule fail-fast → 调 handle.stop）放行 gate，让它在 abort 已生效后才抛网络故障。
    # **只认 victim 自己的 handle.stop**——否则 crash 崩溃时它 except 里的 self._stop() 也会触发本 hook、
    # 提前 set gate（那发生在主线程 _stop_all 的 abort_flag.set() 之前），victim 会在 abort_flag 未 set 时
    # 就抛 WorkerNetworkError → 误落 network_error 分支（曾致本测试 ~44% 误判，根因是共享 gate 被计划外路径放行）。
    orig_stop = FakeWorkerHandle.stop

    def stop_hook(self, grace_period_s):
        if self is engine.handles.get("victim"):  # 仅 victim 的 stop（fail-fast 真正掐 victim 时，此刻 abort_flag 必已 set）放行
            gate.set()
        return orig_stop(self, grace_period_s)

    FakeWorkerHandle.stop = stop_hook
    jobs = [_job("crash"), _job("victim")]
    try:
        ex = schedule(
            _rm(jobs), FakeResolver(engine), CollectSink(),
            opts=ScheduleOpts(max_concurrency=2, fail_fast=True, grace_period_s=0.1),
        )
    finally:
        FakeWorkerHandle.stop = orig_stop
    # 前置校验：victim 确被真正放行（gate.set()），而非死锁逃生超时——后者意味着「被放行 ⟺ abort_flag 已 set」
    # 的耦合被超时旁路打破，此时下面的 ABORTED 断言即便偶然通过也不可信。锁定这一条，杜绝超时静默退化。
    assert engine.gate_released, "victim 未被真正放行（gate 超时），耦合被打破——测试环境异常，非有效断言"
    # abort 分支优先：victim 记 aborted、不带 errorType，不记成 network_error
    assert typed((ex.results, ex.stopped_by, _verdicts(ex.results))) == typed((
        (_bare_result(jobs[0], Status.ERROR, error_type="engine_error",
                      message="worker 异常：crash 崩 → set abort_flag；事件记录在这里中断，之后开过的远程会话可能没有记全，需要时请到控制台核对"),
         _bare_result(jobs[1], Status.ABORTED, session_id="sess-v", message="fail-fast：其他 job 失败，本 job 被中止")),
        "fail-fast", [("crash", Status.ERROR, "engine_error"), ("victim", Status.ABORTED, None)]))


def test_network_error_during_timeout_is_timeout_not_aborted():
    # 竞态：单 job，worker 在建连退避里以网络故障退出码退出，但此刻墙钟已过 deadline → 走 timeout 分支 → error+timeout（非 aborted、非 network_error）
    gate = threading.Event(); gate.set()  # 立刻放行：victim 一进来就抛网络故障
    engine = _NetRaiseEngine(gate)
    # 单调时钟每读前进 10 秒（首事件的时长归约读一次），job_timeout=5 → 认领时刻约为 10 秒、截止时刻约为 15 秒，网络故障退出后的回判时
    # 墙钟已到 20 秒，必判超时
    ft = _FakeTime(step=10.0)
    victim = _job("victim", timeout_s=5.0)
    ex = schedule(
        _rm([victim]), FakeResolver(engine), CollectSink(),
        opts=ft.opts(network_retry=0),
    )
    # 超时不被网络故障绕过、不归 aborted
    assert typed((ex.results, ex.stopped_by, _verdicts(ex.results))) == typed((
        (_bare_result(victim, Status.ERROR, session_id="sess-v", error_type="timeout", message="job 超时（预算 5s，已中止）"),), None,
        [("victim", Status.ERROR, "timeout")]))
