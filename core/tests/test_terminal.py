"""终结函数与真值表（ADR 0034 机制二）、代表会话规则、scope 级 error 的合成 SKIPPED、设备计量合计（ADR 0051 决策 4、7）。

纯函数直测：按真值表逐行参数化，并验证按行序取第一个命中的行；真值表对桌面与设备目标各验证一遍（两者共用一套配对与释放判定，
只有追加的释放提示按目标给）。两条归约路径的对拍在 test_termination_parity。
"""
from __future__ import annotations

import sys
from dataclasses import replace
from pathlib import Path

import pytest

from gherkai_core.model import (
    DeviceFarmRequest,
    Job,
    JobResult,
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
)
from gherkai_core.project import (
    DEADLINE_TIMEOUT_MESSAGE,
    DESKTOP_RELEASE_FAILED_HINT,
    DEVICE_RELEASE_FAILED_HINT,
    ENDED_ELSEWHERE_ABORT_MESSAGE,
    TRUNCATION_CHECK_HINT,
    Termination,
    Timing,
    append_truncation_note,
    apply_device_metering,
    device_metering,
    finalize_job,
    reduce_event,
    representative_session,
    unconfirmed_sessions,
)
from gherkai_core.serialize import job_result_from_dict, job_result_to_dict

# 整份出口的共用辅助在 cli/tests（与 _doc_rules.py 同样经 sys.path 复用）
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli" / "tests"))
from _exits import Raised, outcome, typed  # noqa: E402


def _job(n_scenarios: int = 3, timeout_s: float = 60.0) -> Job:
    scs = tuple(Scenario(id=f"s:{i}", name=f"sc{i}", steps=(Step(0, "Given", "a"), Step(1, "Then", "b"))) for i in range(n_scenarios))
    return Job(scope_id="s", scope_name="s", engine="midscene", scenarios=scs, timeout_s=timeout_s)


def _on(job: Job, device: str) -> Job:
    """同一个 job 换到给定目标上；设备目标带完整的设备请求（与 definition 的结构校验一致）。"""
    if device == "desktop":
        return replace(job, target=Target(), device_request=None)
    return replace(job, target=Target(device=device, ui_kind="web"),
                   device_request=DeviceFarmRequest(project_arn="arn:p", os_version="15", billing_method="METERED"))


def _agentcore(sid: str, release: str | None) -> SessionRecord:
    """桌面会话记录（ADR 0051 决策 4）：name 与 session_id 都是 AgentCore 会话 id，不带计量与设备描述。"""
    return SessionRecord(session_id=sid, name=sid, origin="created", release=release, observed_s=None, provider_minutes=None,
                         device=None)


def _confirmed(name: str = "n1") -> SessionRecord:
    return SessionRecord(session_id=f"arn:{name}", name=name, origin="created", release="confirmed", observed_s=1.0,
                         provider_minutes=None, device=None)


def _unconfirmed(name: str = "n2") -> SessionRecord:
    return SessionRecord(session_id=f"arn:{name}", name=name, origin="created", release="unconfirmed", observed_s=None,
                         provider_minutes=None, device=None)


def _attempted(name: str = "n3") -> SessionRecord:
    return SessionRecord(session_id=None, name=name, origin="attempted", release="unconfirmed", observed_s=None, provider_minutes=None,
                         device=None)


def _term(status: Status, error_type: str | None = None, message: str | None = None) -> Termination:
    """期望里的终结函数输出：三个字段按关键字写全。"""
    return Termination(status=status, error_type=error_type, message=message)


def _step_result(index: int, status: Status) -> StepResult:
    """期望里的一条 step 明细：只有序号与状态，其余字段为空。"""
    return StepResult(index=index, status=status, duration_ms=None, votes=None, error_type=None, message=None, report_refs=(),
                      shortcircuited=False)


def _skipped_scenario(scenario_id: str) -> ScenarioResult:
    """scope 级 error 给零事件的 scenario 合成的明细：`_job` 的每个 scenario 有两个 step，都记 skipped。"""
    return ScenarioResult(scenario_id=scenario_id, status=Status.SKIPPED,
                          steps=[_step_result(0, Status.SKIPPED), _step_result(1, Status.SKIPPED)], duration_ms=None, report_refs=())


def _result(*, job: Job | None = None, status: Status = Status.PENDING, scenarios: tuple | list = (), session_id: str | None = None,
            duration_ms: float | None = None, sessions: tuple | list = (), device_observed_s: float | None = None,
            device_observed_missing: int | None = None) -> JobResult:
    """期望里的 JobResult：各字段按关键字写全，没有给出的取这里写下的值（缺省是 `_job()` 上一个还没有归约任何结果的 job）。"""
    return JobResult(job=_job() if job is None else job, status=status, scenarios=list(scenarios), session_id=session_id,
                     total_tokens=None, total_time_worked_s=None, duration_ms=duration_ms, report_refs=(), error_type=None, message=None,
                     sessions=list(sessions), device_observed_s=device_observed_s, device_observed_missing=device_observed_missing)


def _fin(**kw):
    base = dict(job=_job(), stop_reason="none", exited=True, exit_code=0, exit_reason=None, saw_scope_started=True,
                saw_session_opened=False, scope_done=ScopeDone(scope_id="s"), scenario_status={"s:0": Status.PASSED},
                sessions=[], timeout_cause="budget", truncation=None)
    base.update(kw)
    return finalize_job(**base)


# ---- 真值表逐行 ----

_HINT = "〈按目标给出的释放提示〉"  # 占位：期望说明里该 job 目标对应的那句释放提示的位置
_EXIT_1 = "worker 非正常退出（退出码 1；事件流里没有失败原因——详见 worker 日志）"
_EXIT_9 = "worker 非正常退出（退出码 -9；事件流里没有失败原因——详见 worker 日志）"
_NO_RESULT = "worker 正常退出但没有报完这次运行的结果——按错误处理（详见 worker 日志）"


@pytest.mark.parametrize("device", ["android", "desktop"])
@pytest.mark.parametrize("kw, status, error_type, message", [
    # 行 1：timeout 优先于一切（含 U 非空与非零退出）
    (dict(stop_reason="timeout", exit_code=137, sessions=[_unconfirmed()]), Status.ERROR, "timeout",
     f"job 超时（预算 60s，已中止）；{_HINT}；未确认停止的会话：n2"),
    (dict(stop_reason="timeout", scope_done=None), Status.ERROR, "timeout", "job 超时（预算 60s，已中止）"),
    (dict(stop_reason="timeout", exit_code=1), Status.ERROR, "timeout", "job 超时（预算 60s，已中止）"),  # scope_done 已到但非零退出：不算内容完整
    # 行 2：abort → ABORTED、归因为空（优先于非零退出）；U 非空不改判定、只追加提示
    (dict(stop_reason="abort", exit_code=1), Status.ABORTED, None, "fail-fast：其他 job 失败，本 job 被中止"),
    (dict(stop_reason="abort", exit_code=1, sessions=[_unconfirmed()]), Status.ABORTED, None,
     f"fail-fast：其他 job 失败，本 job 被中止；{_HINT}；未确认停止的会话：n2"),
    # 内容完整（干净退出且有 scope_done）后停止原因不再改写判定：判定按内容给出
    (dict(stop_reason="timeout"), Status.PASSED, None, None),
    (dict(stop_reason="abort", scenario_status={"s:0": Status.FAILED}), Status.FAILED, None, None),
    (dict(stop_reason="timeout", sessions=[_unconfirmed()]), Status.ERROR, "release_failed", f"{_HINT}；未确认停止的会话：n2"),
    (dict(stop_reason="timeout", scope_done=ScopeDone(scope_id="s", status=Status.ERROR, error_type="acquire_timeout", message="没拿到设备")),
     Status.ERROR, "acquire_timeout", "没拿到设备"),
    # 行 3：退出码非零 / 未知；U 非空只改归因、退出原因的消息保留
    (dict(exit_code=1, sessions=[_unconfirmed()]), Status.ERROR, "release_failed", f"{_EXIT_1}；{_HINT}；未确认停止的会话：n2"),
    (dict(exit_code=-9, sessions=[_unconfirmed(), _attempted()]), Status.ERROR, "release_failed",
     f"{_EXIT_9}；{_HINT}；未确认停止的会话：n2；结果未知的创建尝试：n3"),
    (dict(exit_code=80), Status.ERROR, "network_error", "worker 建连失败（网络/SSL 瞬时故障），退出码 80"),
    (dict(exit_code=1), Status.ERROR, "engine_error", _EXIT_1),
    (dict(exit_code=1, scope_done=ScopeDone(scope_id="s", status=Status.ERROR, error_type="acquire_timeout", message="没拿到设备")),
     Status.ERROR, "engine_error", "没拿到设备；worker 随后非正常退出（退出码 1）"),  # 先报 scope 级 error 再非零退出：原因保留
    (dict(exit_code=-9), Status.ERROR, "engine_error", _EXIT_9),
    (dict(exit_code=None), Status.ERROR, "engine_error", "worker 已终止但退出码未知——无法判定为通过，按错误处理"),
    (dict(exit_code=None, exit_reason="worker 异常：解析失败"), Status.ERROR, "engine_error", "worker 异常：解析失败"),  # 消息由调用方带上下文
    (dict(exit_code=255, exit_reason="TaskFailedToStart: 拉不到镜像"), Status.ERROR, "engine_error",
     "worker 未能启动或未正常结束（退出码 255；平台侧未取到退出码时也记为 255）：TaskFailedToStart: 拉不到镜像"),
    # 行 4：退出码 0、无 scope_done（U 非空也不改判 release_failed，只追加提示）
    (dict(scope_done=None), Status.ERROR, "engine_error", _NO_RESULT),
    (dict(scope_done=None, sessions=[_unconfirmed()]), Status.ERROR, "engine_error", f"{_NO_RESULT}；{_HINT}；未确认停止的会话：n2"),
    # 行 5：scope_done.status = error → 取其归因；U 非空改 release_failed、worker 报的消息保留
    (dict(scope_done=ScopeDone(scope_id="s", status=Status.ERROR, error_type="acquire_timeout", message="没拿到设备")),
     Status.ERROR, "acquire_timeout", "没拿到设备"),
    (dict(scope_done=ScopeDone(scope_id="s", status=Status.ERROR, error_type="session_lost", message="m"), sessions=[_attempted()]),
     Status.ERROR, "release_failed", f"m；{_HINT}；结果未知的创建尝试：n3"),
    (dict(scope_done=ScopeDone(scope_id="s", status=Status.ERROR, error_type="session_lost", message="远程访问会话中途丢失"), sessions=[_attempted()]),
     Status.ERROR, "release_failed", f"远程访问会话中途丢失；{_HINT}；结果未知的创建尝试：n3"),
    # 行 6：零 scenario → ERROR（曾被 _aggregate([]) 判成 PASSED）；U 非空同样只追加提示
    (dict(scenario_status={}), Status.ERROR, "engine_error", "worker 未报告任何 scenario 判定"),
    (dict(scenario_status={}, sessions=[_unconfirmed()]), Status.ERROR, "engine_error",
     f"worker 未报告任何 scenario 判定；{_HINT}；未确认停止的会话：n2"),
    # 行 7：判定集非空 → _aggregate；U 非空改判 release_failed
    (dict(scenario_status={"s:0": Status.PASSED, "s:1": Status.FAILED}), Status.FAILED, None, None),
    (dict(scenario_status={"s:0": Status.PASSED}, sessions=[_confirmed()]), Status.PASSED, None, None),
    (dict(scenario_status={"s:0": Status.PASSED}, sessions=[_confirmed(), _unconfirmed("x")]), Status.ERROR, "release_failed",
     f"{_HINT}；未确认停止的会话：x"),
])
def test_truth_table_rows(kw, status, error_type, message, device):
    """同一张真值表对桌面与设备目标都成立（ADR 0051 决策 4：未确认会话判 release_failed 的规则对桌面同样成立）；期望说明里的释放提示按
    job 的目标代入。"""
    hint = DESKTOP_RELEASE_FAILED_HINT if device == "desktop" else DEVICE_RELEASE_FAILED_HINT
    term = _fin(**{**kw, "job": _on(kw.get("job", _job()), device)})
    assert typed(term) == _term(status, error_type, None if message is None else message.replace(_HINT, hint))


def test_not_exited_is_running_or_pending():
    assert typed(_fin(exited=False, exit_code=None, scope_done=None, scenario_status={})) == _term(Status.RUNNING)
    assert typed(_fin(exited=False, exit_code=None, scope_done=None, scenario_status={}, saw_scope_started=False,
                      saw_session_opened=True)) == _term(Status.RUNNING)  # 只见过非 attempted 的 session_opened（取设备期间）也算 RUNNING
    assert typed(_fin(exited=False, exit_code=None, scope_done=None, scenario_status={}, saw_scope_started=False)) == _term(Status.PENDING)


@pytest.mark.parametrize("n_scenarios", [0, 2], ids=["empty-definition", "two-scenarios"])
def test_a_clean_exit_with_scope_done_and_no_scenario_verdict_is_an_engine_error(n_scenarios):
    """干净退出、发了 scope_done，却没有任何 scenario 判定：终结函数在 scenario 归约那一行之前就判 error、engine_error，说明是那一句
    （ADR 0034 机制二「终结函数与真值表」；归约函数对空集合抛错，见 test_lifecycle_states）。运行定义本身没有 scenario 时同样如此：
    定义的读端能读回空的 scenario 清单。"""
    assert typed(_fin(job=_job(n_scenarios), scenario_status={})) == _term(Status.ERROR, "engine_error", "worker 未报告任何 scenario 判定")


def test_timeout_message_follows_the_cutoff_that_applied():
    """超时按起作用的截止时刻分两行：job 自己的预算到点记 error 加 timeout，说明是原有那一句；被 run 的期限截断记 aborted、没有
    归因，说明是期限那一句（run 的时间用完不是这个 job 自己出错；ADR 0031 决定一）。起作用的截止时刻由记录算出（ADR 0054 决策二第 2 条），
    两种到点各占真值表的一行（ADR 0034 机制二「终结函数与真值表」）。这一项没有缺省值：漏传即报错，不悄悄落到预算那一行。"""
    budget = _fin(stop_reason="timeout", scope_done=None, timeout_cause="budget")
    assert typed(budget) == _term(Status.ERROR, "timeout", "job 超时（预算 60s，已中止）")
    assert outcome(finalize_job, job=_job(), stop_reason="timeout", exited=True, exit_code=0, exit_reason=None, saw_scope_started=True,
                   saw_session_opened=False, scope_done=None, scenario_status={}, sessions=[], truncation=None) == Raised(
        TypeError, "finalize_job() missing 1 required keyword-only argument: 'timeout_cause'")
    deadline = _fin(stop_reason="timeout", scope_done=None, timeout_cause="deadline")
    assert typed(deadline) == _term(Status.ABORTED, None, "这个 run 已超过允许运行的时间，job 被中止")
    assert DEADLINE_TIMEOUT_MESSAGE == "这个 run 已超过允许运行的时间，job 被中止"


@pytest.mark.parametrize("device", ["android", "desktop"])
def test_deadline_timeout_keeps_the_other_rules_of_the_table(device):
    """被期限截断与被预算截断共用真值表的其余规则：内容已经完整的 job 不改判；未确认的会话照样追加释放提示，被期限截断的仍没有归因。"""
    job = _on(_job(), device)
    # 干净退出且有 scope_done：与没有超时时同样判 passed
    assert typed((_fin(job=job, stop_reason="timeout", timeout_cause="deadline"), _fin(job=job))) == (
        _term(Status.PASSED), _term(Status.PASSED))
    term = _fin(job=job, stop_reason="timeout", timeout_cause="deadline", exit_code=137, sessions=[_unconfirmed()])
    hint = DESKTOP_RELEASE_FAILED_HINT if device == "desktop" else DEVICE_RELEASE_FAILED_HINT
    assert typed(term) == _term(Status.ABORTED, None, f"这个 run 已超过允许运行的时间，job 被中止；{hint}；未确认停止的会话：n2")


@pytest.mark.parametrize("cause, message", [
    ("fail-fast", "fail-fast：其他 job 失败，本 job 被中止"),
    ("interrupt", "收到中断信号：本 job 被中止"),
    ("ended-elsewhere", "这个 run 已被记为已结束，job 被中止"),
])
def test_abort_message_follows_its_source(cause, message):
    """三种中止来源走同一行：aborted、归因为空，只有说明按来源给（ADR 0054 决策二：发现 run 已被别处记为已结束是第三种来源）；
    内容已经完整的 job 不改判。缺省来源是 fail-fast。"""
    assert typed(_fin(stop_reason="abort", exit_code=1, abort_cause=cause)) == _term(Status.ABORTED, None, message)
    # 内容已经完整：与没有中止时同样判 passed
    assert typed((_fin(stop_reason="abort", abort_cause=cause), _fin())) == (_term(Status.PASSED), _term(Status.PASSED))
    assert ENDED_ELSEWHERE_ABORT_MESSAGE == "这个 run 已被记为已结束，job 被中止"
    # 不给来源时是 fail-fast 那一句
    assert typed(_fin(stop_reason="abort", exit_code=1)) == _term(Status.ABORTED, None, "fail-fast：其他 job 失败，本 job 被中止")


def test_unknown_causes_are_rejected():
    """来源与截止时刻只取给定的几个值：调用方传错时报错，不悄悄落到某一句说明上。"""
    assert outcome(_fin, stop_reason="timeout", scope_done=None, timeout_cause="run") == Raised(
        ValueError, "timeout_cause 须为 budget 或 deadline，现为 'run'")
    with pytest.raises(KeyError):
        _fin(stop_reason="abort", exit_code=1, abort_cause="settled")


def test_network_exit_message_is_not_duplicated_and_reason_only_appends():
    """退出码 80 的消息只有一句（同步路径不再把异常文本当平台归因传入）；平台归因存在时作为后缀追加。"""
    assert typed(_fin(exit_code=80)) == _term(Status.ERROR, "network_error", "worker 建连失败（网络/SSL 瞬时故障），退出码 80")
    assert typed(_fin(exit_code=80, exit_reason="Essential container exited")) == _term(
        Status.ERROR, "network_error", "worker 建连失败（网络/SSL 瞬时故障），退出码 80：Essential container exited")


def test_release_failed_hint_lists_sessions_and_attempts_separately_even_on_timeout():
    """U 非空时无论判定为何都追加提示：会话名与「结果未知的创建尝试」分开列。"""
    term = _fin(stop_reason="timeout", scope_done=None, sessions=[_unconfirmed("a"), _attempted("b"), _confirmed("c")])
    # 已确认停止的 c 不在其中
    assert typed(term) == _term(Status.ERROR, "timeout",
                                f"job 超时（预算 60s，已中止）；{DESKTOP_RELEASE_FAILED_HINT}；未确认停止的会话：a；结果未知的创建尝试：b")
    assert typed(unconfirmed_sessions([_unconfirmed("a"), _attempted("b"), _confirmed("c")])) == [_unconfirmed("a"), _attempted("b")]


def test_release_failed_hint_follows_the_job_target():
    """释放提示按 job 目标给、不按有没有会话事件给（ADR 0051 决策 4、7）：设备 job 指向设备控制台；桌面 job 说 AgentCore 浏览器会话
    未能确认停止、不提设备控制台与远程访问会话。会话名与结果未知的创建尝试照样分开列。

    两句提示逐字取自 ADR 0051 决策 4「用户可见消息」条（ADR 0034 机制二同文），这里锁字面量、不只比常量：改动须同步 ADR、
    用户指南 troubleshooting 与 CHANGELOG。"""
    assert DESKTOP_RELEASE_FAILED_HINT == (
        "AgentCore 浏览器会话未能确认停止，可能仍在计费，请在 Amazon Bedrock AgentCore 控制台核对并手动停止"
    )
    assert DEVICE_RELEASE_FAILED_HINT == "远程访问会话未能确认停止，可能仍在计费，请在设备控制台核对并手动停止"
    sessions = [_agentcore("s-1", "unconfirmed"), _attempted("gherkai:r:ab12:2:s")]
    assert typed(_fin(job=_job(), sessions=sessions)) == _term(
        Status.ERROR, "release_failed", f"{DESKTOP_RELEASE_FAILED_HINT}；未确认停止的会话：s-1；结果未知的创建尝试：gherkai:r:ab12:2:s")
    assert typed(_fin(job=_on(_job(), "ios"), sessions=[_unconfirmed("a")])) == _term(
        Status.ERROR, "release_failed", f"{DEVICE_RELEASE_FAILED_HINT}；未确认停止的会话：a")


def test_desktop_session_pairs_confirmed_leave_the_verdict_unchanged():
    """桌面 worker 成对发会话事件且确认停止（ADR 0051 决策 4）：判定与没有会话事件时相同，不追加任何提示。"""
    for scenario_status, status in (({"s:0": Status.PASSED}, Status.PASSED), ({"s:0": Status.FAILED}, Status.FAILED)):
        with_sessions = _fin(scenario_status=scenario_status, sessions=[_agentcore("s-1", "confirmed")])
        assert typed((with_sessions, _fin(scenario_status=scenario_status))) == (_term(status), _term(status))


def test_desktop_network_exit_keeps_network_error_when_discarded_sessions_are_confirmed():
    """桌面建连重试耗尽（退出码 80）：被丢弃的 attempt 建起的会话都确认停止时仍判 network_error、消息不带释放提示，job 级重试的
    门槛随之照旧（ADR 0028）；其中一个没能确认停止即按释放优先改判 release_failed，退出原因保留（ADR 0051 决策 4）。"""
    base = dict(exit_code=80, scope_done=None, saw_scope_started=False, saw_session_opened=True, scenario_status={})
    ok = _fin(**base, sessions=[_agentcore("s-1", "confirmed"), _agentcore("s-2", "confirmed")])
    assert typed(ok) == _term(Status.ERROR, "network_error", "worker 建连失败（网络/SSL 瞬时故障），退出码 80")
    bad = _fin(**base, sessions=[_agentcore("s-1", "confirmed"), _agentcore("s-2", None)])  # s-2 没收到 session_closed
    assert typed(bad) == _term(Status.ERROR, "release_failed",
                               f"worker 建连失败（网络/SSL 瞬时故障），退出码 80；{DESKTOP_RELEASE_FAILED_HINT}；未确认停止的会话：s-2")


# ---- 事件流截断（ADR 0034 机制二「终结函数与真值表」：stop_reason 的 fault、「事件流被截断过」与说明的组成）----

_CUT = "worker 异常：事件行不是 JSON"  # 截断的那一句（errors.EventLineUnparseable 的说明）
_FACT = f"事件流被截断：{_CUT}"


def _cut(**kw):
    """事件流被截断过、退出码未知的 job（两条路径交给终结函数的形态）。"""
    return _fin(**{"exit_code": None, "exit_reason": _CUT, "truncation": _CUT, **kw})


def test_truncation_check_hint_literal():
    """核对提示逐字锁定：改动须同步用户指南 troubleshooting 与 CHANGELOG。"""
    assert TRUNCATION_CHECK_HINT == "事件记录在这里中断，之后开过的远程会话可能没有记全，需要时请到控制台核对"


@pytest.mark.parametrize("device", ["android", "desktop"])
def test_fault_takes_the_truncation_as_the_deciding_sentence_and_appends_the_check_hint(device):
    """停止原因是 fault（首次停止决定出自截断）：走退出码未知那一行，决定判定的那一句就是截断的那一句，之后只接核对提示、不另接截断的
    事实；先报了 scope 级 error 的，worker 报的那一句排在前面；U 非空时归因改 release_failed，释放提示接在核对提示之后。"""
    job = _on(_job(), device)
    hint = DESKTOP_RELEASE_FAILED_HINT if device == "desktop" else DEVICE_RELEASE_FAILED_HINT
    plain = _term(Status.ERROR, "engine_error", f"{_CUT}；{TRUNCATION_CHECK_HINT}")
    assert typed(_cut(job=job, stop_reason="fault")) == plain
    said = _cut(job=job, stop_reason="fault",
                scope_done=ScopeDone(scope_id="s", status=Status.ERROR, error_type="acquire_timeout", message="没拿到设备"))
    assert typed(said) == _term(Status.ERROR, "engine_error", f"没拿到设备；{_CUT}；{TRUNCATION_CHECK_HINT}")
    leaked = _cut(job=job, stop_reason="fault", sessions=[_unconfirmed("a")])
    assert typed(leaked) == _term(Status.ERROR, "release_failed", f"{_CUT}；{TRUNCATION_CHECK_HINT}；{hint}；未确认停止的会话：a")
    # 决定判定的那一句取 truncation，不取 exit_reason：两条路径都从截断那一处交来同一句
    assert typed(_cut(job=job, stop_reason="fault", exit_reason="另一句")) == plain


@pytest.mark.parametrize("kw, status, error_type, head", [
    (dict(stop_reason="timeout"), Status.ERROR, "timeout", "job 超时（预算 60s，已中止）"),
    (dict(stop_reason="timeout", timeout_cause="deadline"), Status.ABORTED, None, DEADLINE_TIMEOUT_MESSAGE),
    (dict(stop_reason="abort"), Status.ABORTED, None, "fail-fast：其他 job 失败，本 job 被中止"),
    (dict(stop_reason="abort", abort_cause="interrupt"), Status.ABORTED, None, "收到中断信号：本 job 被中止"),
], ids=["budget", "deadline", "fail-fast", "interrupt"])
def test_truncation_after_a_timeout_or_abort_keeps_the_verdict_and_appends_the_fact_and_the_hint(kw, status, error_type, head):
    """截断发生在超时或中止已经落定之后：判定照停止原因给出，说明在决定判定的那一句之后接截断的事实（引导语加截断的原因）与核对提示；
    内容完整（scope_done 已到）的也一样，退出码未知不算内容完整。"""
    expected = _term(status, error_type, f"{head}；{_FACT}；{TRUNCATION_CHECK_HINT}")
    assert typed((_cut(**kw), _cut(**kw, scope_done=None))) == (expected, expected)


@pytest.mark.parametrize("kw, status, error_type, head", [
    (dict(stop_reason="timeout"), Status.ERROR, "timeout", "job 超时（预算 60s，已中止）"),
    (dict(stop_reason="abort", abort_cause="interrupt"), Status.ABORTED, None, "收到中断信号：本 job 被中止"),
], ids=["timeout", "abort"])
def test_a_scope_error_reported_before_a_timeout_or_abort_and_a_truncation_is_not_in_the_message(kw, status, error_type, head):
    """worker 先报了 scope 级 error，之后被超时或中止停下，事件流又被截断：判定照停止原因给出，说明是决定判定的那一句、截断的事实与
    核对提示，没有 worker 报的那一句。worker 报的那一句只在「退出码非零或未知」一行排在前面（ADR 0034 机制二「事件流被截断过时无论
    判定为何」条的段序）；超时与中止两行不带它，与没有截断、以非零退出时这两行的说明相同。这条用例断言现状的全文，改这条规则时要
    一并改它。"""
    said = ScopeDone(scope_id="s", status=Status.ERROR, error_type="acquire_timeout", message="获取设备失败，已停止等待")
    assert typed(_cut(**kw, scope_done=said)) == _term(status, error_type, f"{head}；{_FACT}；{TRUNCATION_CHECK_HINT}")
    assert typed(_fin(**kw, scope_done=said, exit_code=1)) == _term(status, error_type, head)


def test_truncation_message_parts_keep_their_order_before_the_release_hint():
    """说明各段的先后：决定判定的那一句、截断的事实、核对提示、释放提示（ADR 0034 机制二「事件流被截断过时无论判定为何」条）。"""
    job = _on(_job(), "android")
    term = _cut(job=job, stop_reason="timeout", sessions=[_unconfirmed("a"), _attempted("t")])
    assert typed(term) == _term(Status.ERROR, "timeout", (
        f"job 超时（预算 60s，已中止）；{_FACT}；{TRUNCATION_CHECK_HINT}；{DEVICE_RELEASE_FAILED_HINT}"
        "；未确认停止的会话：a；结果未知的创建尝试：t"))


def test_a_truncated_job_without_an_exit_record_is_running():
    """事件流截断、还没有退出记录：投影为执行中，占着并发名额——即使事件流里一条普通事件都没有（第一条就是坏条目）。"""
    term = _fin(exited=False, exit_code=None, scope_done=None, scenario_status={}, saw_scope_started=False, truncation=_CUT)
    assert typed(term) == _term(Status.RUNNING, None, f"{_FACT}；{TRUNCATION_CHECK_HINT}")
    assert typed(_fin(exited=False, exit_code=None, scope_done=None, scenario_status={}, saw_scope_started=False)) == _term(Status.PENDING)


def test_fault_without_a_truncation_or_with_a_known_exit_code_breaks_the_contract():
    """fault 只出自事件流截断、走退出码未知那一行：没有截断的原因或退出码不是未知时直接报错，不悄悄落到别的行。truncation 没有
    缺省值，漏传即 TypeError。"""
    broken = Raised(AssertionError, "停止原因是 fault，却没有事件流截断，或退出信息不是未知")
    assert outcome(_fin, stop_reason="fault", exit_code=None) == broken
    assert outcome(_fin, stop_reason="fault", exit_code=0, truncation=_CUT) == broken
    assert outcome(_fin, stop_reason="fault", exited=False, exit_code=None, truncation=_CUT) == broken
    assert outcome(finalize_job, job=_job(), stop_reason="none", exited=True, exit_code=0, exit_reason=None, saw_scope_started=True,
                   saw_session_opened=False, scope_done=None, scenario_status={}, sessions=[], timeout_cause="budget") == Raised(
        TypeError, "finalize_job() missing 1 required keyword-only argument: 'truncation'")


def test_append_truncation_note_is_the_single_rule():
    """截断的事实与核对提示只由一处生成：判定出自截断时只接核对提示，否则先接截断的事实；说明为空时只有追加的部分；没有截断时原样
    返回。终结函数给出的说明与它逐字相同。"""
    assert append_truncation_note("m", _CUT, decided_by_truncation=False) == f"m；{_FACT}；{TRUNCATION_CHECK_HINT}"
    assert append_truncation_note(_CUT, _CUT, decided_by_truncation=True) == f"{_CUT}；{TRUNCATION_CHECK_HINT}"
    assert append_truncation_note(None, _CUT, decided_by_truncation=False) == f"{_FACT}；{TRUNCATION_CHECK_HINT}"
    assert append_truncation_note("m", None, decided_by_truncation=False) == "m"
    assert append_truncation_note(None, None, decided_by_truncation=True) is None
    assert typed(_cut(stop_reason="timeout")) == _term(Status.ERROR, "timeout", f"job 超时（预算 60s，已中止）；{_FACT}；{TRUNCATION_CHECK_HINT}")


# ---- 代表会话（ADR 0051 决策 4 / 0024 sessionId 取值优先级）----

def test_representative_session_rules():
    got = representative_session(None, False, SessionOpened(scope_id="s", name="A", origin="created", session_id="A"))
    assert typed(got) == ("A", False)
    got = representative_session(*got, SessionOpened(scope_id="s", name="B", origin="created", session_id="B"))  # 换台：后到覆盖
    assert typed(got) == ("B", False)
    got = representative_session(*got, SessionOpened(scope_id="s", name="T", origin="attempted"))  # attempted 不写入
    assert typed(got) == ("B", False)
    got = representative_session(*got, ScopeStarted(scope_id="s", session_id="B"))  # 锁定
    assert typed(got) == ("B", True)
    got = representative_session(*got, SessionOpened(scope_id="s", name="C", origin="discovered", session_id="C"))
    assert typed(got) == ("B", True)  # 锁定后不改写
    got = representative_session(*got, ScopeDone(scope_id="s", session_id="D"))
    assert typed(got) == ("B", True)  # scope_done 不覆盖已取到的值
    assert typed(representative_session(None, False, ScopeDone(scope_id="s", session_id="D"))) == ("D", False)  # 没值时 scope_done 补
    # 只有 attempted → None
    assert typed(representative_session(None, False, SessionOpened(scope_id="s", name="T", origin="attempted"))) == (None, False)


def test_reduce_event_tracks_sessions_and_representative_session():
    result = JobResult(job=_job(), status=Status.PENDING)
    ss: dict = {}
    t = Timing()
    reduce_event(SessionOpened(scope_id="s", name="A", origin="created", session_id="arn:A", device={"platform": "android"}), result, ss, t, 1.0)
    reduce_event(SessionOpened(scope_id="s", name="B", origin="created", session_id="arn:B"), result, ss, t, 2.0)
    reduce_event(ScopeStarted(scope_id="s", session_id="arn:B"), result, ss, t, 3.0)
    reduce_event(SessionOpened(scope_id="s", name="T", origin="attempted"), result, ss, t, 4.0)
    reduce_event(SessionClosed(scope_id="s", name="A", release="confirmed", session_id="arn:A", observed_s=10.0,
                               provider_minutes={"total": 1, "metered": 1, "unmetered": 0}), result, ss, t, 5.0)
    reduce_event(SessionClosed(scope_id="s", name="T", release="unconfirmed"), result, ss, t, 6.0)  # attempted 按名配对
    reduce_event(ScopeDone(scope_id="s", session_id="arn:C"), result, ss, t, 7.0)
    a = SessionRecord(session_id="arn:A", name="A", origin="created", release="confirmed", observed_s=10.0,
                      provider_minutes={"total": 1, "metered": 1, "unmetered": 0}, device={"platform": "android"})
    tried = SessionRecord(session_id=None, name="T", origin="attempted", release="unconfirmed", observed_s=None, provider_minutes=None,
                          device=None)

    def b(release, device):
        return SessionRecord(session_id="arn:B", name="B", origin="created", release=release, observed_s=None, provider_minutes=None,
                             device=device)

    # device 原样留在记录上；scope 从第 3 秒到第 7 秒
    assert (typed(result), ss) == (_result(session_id="arn:B", duration_ms=4000.0, sessions=[a, b(None, None), tried]), {})
    # 同一 ARN 重发 session_opened 不重复登记；补发的 device 填进已有记录
    reduce_event(SessionOpened(scope_id="s", name="A", origin="created", session_id="arn:A"), result, ss, t, 8.0)
    reduce_event(SessionOpened(scope_id="s", name="B", origin="created", session_id="arn:B", device={"model": "m"}), result, ss, t, 8.5)
    assert (typed(result), ss) == (_result(session_id="arn:B", duration_ms=4000.0, sessions=[a, b(None, {"model": "m"}), tried]), {})
    # 序列化往返保留 device；没收到 session_closed 的 B 写成 unconfirmed
    assert typed(job_result_from_dict(job_result_to_dict(result))) == _result(
        session_id="arn:B", duration_ms=4000.0, sessions=[a, b("unconfirmed", {"model": "m"}), tried])


def test_session_pairing_only_on_the_same_kind_of_key():
    """配对键（ADR 0024「配对键」条）：配对只在同一种键上成立。一侧带 sessionId、另一侧不带的同名事件不配对、各自登记：不带 sessionId
    的关闭配不上带标识的开启，登记为结果未知的创建尝试，那个真实会话仍未确认停止；带 sessionId 的关闭配不上不带标识的尝试，登记为
    确实存在的会话，尝试仍是结果未知；同名而 ARN 不同的两条真实会话不混为一条。改期望的原因：原先按名跨键配对，一条不带 sessionId、
    写着已确认停止的关闭会把同名的真实会话记成已确认停止。"""
    result, ss = _run_events([
        SessionOpened(scope_id="s", name="A", origin="created", session_id="arn:A"),
        SessionClosed(scope_id="s", name="A", release="confirmed", observed_s=4.0),  # 没带 sessionId
        SessionOpened(scope_id="s", name="T", origin="attempted"),
        SessionClosed(scope_id="s", name="T", release="confirmed", session_id="arn:T", observed_s=1.0),  # 带 sessionId
        SessionOpened(scope_id="s", name="B", origin="created", session_id="arn:B1"),
        SessionOpened(scope_id="s", name="B", origin="created", session_id="arn:B2"),
    ])
    def record(session_id, name, origin, release, observed_s):
        return SessionRecord(session_id=session_id, name=name, origin=origin, release=release, observed_s=observed_s,
                             provider_minutes=None, device=None)

    arn_a, closed_a = record("arn:A", "A", "created", None, None), record(None, "A", "attempted", "confirmed", 4.0)
    tried_t, arn_t = record(None, "T", "attempted", None, None), record("arn:T", "T", "created", "confirmed", 1.0)
    b1, b2 = record("arn:B1", "B", "created", None, None), record("arn:B2", "B", "created", None, None)
    assert (typed(result), ss) == (_result(session_id="arn:B2", sessions=[arn_a, closed_a, tried_t, arn_t, b1, b2]), {})
    assert typed(unconfirmed_sessions(result.sessions)) == [arn_a, closed_a, tried_t, b1, b2]  # arn:T 已确认停止，不在其中
    assert typed(device_metering(result.sessions)) == (1.0, 3)  # 只计 arn:T 的 1 秒；arn:A、B1、B2 缺计量，两条尝试不计


@pytest.mark.parametrize("with_close", [True, False], ids=["unidentified-close", "no-close"])
def test_unidentified_confirmed_close_does_not_confirm_a_real_session(with_close):
    """真实会话 x 开启之后，一条不带 sessionId、写着已确认停止、7 秒的同名关闭不配上 x（ADR 0024「配对键」条）：x 仍未确认停止，
    判 release_failed、计量缺一项，与不发这条关闭的对照组判定与计量相同；这条关闭另登记为结果未知的创建尝试，不计量。"""
    job = _on(_job(), "android")
    events = [SessionOpened(scope_id="s", name="x", origin="created", session_id="arn:x")]
    if with_close:
        events.append(SessionClosed(scope_id="s", name="x", release="confirmed", observed_s=7.0))
    result, ss = _run_events(events, job)
    arn_x = SessionRecord(session_id="arn:x", name="x", origin="created", release=None, observed_s=None, provider_minutes=None,
                          device=None)
    closed = SessionRecord(session_id=None, name="x", origin="attempted", release="confirmed", observed_s=7.0, provider_minutes=None,
                           device=None)
    expected = [arn_x, closed] if with_close else [arn_x]
    assert (typed(result), ss) == (_result(job=job, session_id="arn:x", sessions=expected), {})
    assert arn_x.confirmed is False
    assert typed(unconfirmed_sessions(result.sessions)) == expected
    assert typed(device_metering(result.sessions)) == (0.0, 1)
    term = _fin(job=job, sessions=result.sessions)
    listed = "；未确认停止的会话：x" + ("；结果未知的创建尝试：x" if with_close else "")
    assert typed(term) == _term(Status.ERROR, "release_failed", DEVICE_RELEASE_FAILED_HINT + listed)


@pytest.mark.parametrize("with_open", [True, False], ids=["attempt-then-close", "close-only"])
def test_identified_close_does_not_pair_with_an_unidentified_attempt(with_open):
    """结果未知的尝试（不带 sessionId）之后，一条带 sessionId x、已确认停止、7 秒的同名关闭不与尝试并成一条（ADR 0024「配对键」条）：
    尝试仍是结果未知、不计量，x 按已确认停止计 7 秒；少读到开启那一条时，x 同样按已确认停止、7 秒计，同一对事实不因少读一条换计法。"""
    job = _on(_job(), "android")
    close = SessionClosed(scope_id="s", name="x", release="confirmed", session_id="arn:x", observed_s=7.0)
    events = [SessionOpened(scope_id="s", name="x", origin="attempted"), close] if with_open else [close]
    result, ss = _run_events(events, job)
    arn_x = SessionRecord(session_id="arn:x", name="x", origin="created", release="confirmed", observed_s=7.0, provider_minutes=None,
                          device=None)
    attempt = SessionRecord(session_id=None, name="x", origin="attempted", release=None, observed_s=None, provider_minutes=None,
                            device=None)
    assert (typed(result), ss) == (_result(job=job, sessions=[attempt, arn_x] if with_open else [arn_x]), {})
    assert arn_x.confirmed is True
    assert typed(device_metering(result.sessions)) == (7.0, 0)
    term = _fin(job=job, sessions=result.sessions)
    if with_open:  # 尝试本身是一项事实：它仍结果未知，判 release_failed，只列为结果未知的创建尝试
        assert typed(term) == _term(Status.ERROR, "release_failed", DEVICE_RELEASE_FAILED_HINT + "；结果未知的创建尝试：x")
    else:
        assert typed(term) == _term(Status.PASSED)


# ---- 合成 SKIPPED（ADR 0051 决策 4；0031 决定一、六）----

def _run_events(events, job=None):
    result = JobResult(job=job or _job(), status=Status.PENDING)
    ss: dict = {}
    t = Timing()
    for i, ev in enumerate(events):
        reduce_event(ev, result, ss, t, float(i))
    return result, ss


def test_scope_error_synthesizes_skipped_only_for_zero_event_scenarios():
    result, ss = _run_events([
        ScopeStarted(scope_id="s", session_id="x"),
        ScenarioStarted(scenario_id="s:0"), StepDone(scenario_id="s:0", step_index=0, status=Status.PASSED),
        StepDone(scenario_id="s:0", step_index=1, status=Status.PASSED), ScenarioDone(scenario_id="s:0", status=Status.PASSED),
        ScenarioStarted(scenario_id="s:1"), StepStarted(scenario_id="s:1", step_index=0),  # 在途：有 started 无 done
        ScopeDone(scope_id="s", status=Status.ERROR, error_type="session_lost", message="设备没了"),
    ])
    passed = ScenarioResult(scenario_id="s:0", status=Status.PASSED,
                            steps=[_step_result(0, Status.PASSED), _step_result(1, Status.PASSED)], duration_ms=3000.0, report_refs=())
    # 在途的 s:1 整条不合成；合成的 SKIPPED 不写 scenario_status（不进 _aggregate）
    expected = _result(session_id="x", duration_ms=7000.0, scenarios=[passed, _skipped_scenario("s:2")])
    assert (typed(result), typed(ss)) == (expected, {"s:0": Status.PASSED})
    assert typed(job_result_from_dict(job_result_to_dict(result))) == expected  # 序列化往返保留 shortcircuited=False


def test_finalize_after_synthesis_keeps_synthesized_details():
    """合成明细与判定分开（ADR 0034 机制二）：scope 级 error 合成 SKIPPED 后，终结函数判 timeout / abort 不撤销明细。"""
    sd = ScopeDone(scope_id="s", status=Status.ERROR, error_type="acquire_timeout", message="没拿到设备")
    result, ss = _run_events([sd])
    synthesized = _result(scenarios=[_skipped_scenario(f"s:{i}") for i in range(3)])
    assert (typed(result), ss) == (synthesized, {})
    for stop_reason, expected in (("timeout", _term(Status.ERROR, "timeout", "job 超时（预算 60s，已中止）")),
                                  ("abort", _term(Status.ABORTED, None, "fail-fast：其他 job 失败，本 job 被中止"))):
        term = _fin(stop_reason=stop_reason, exit_code=1, scope_done=sd, scenario_status=ss)  # 非零退出：内容不完整，停止原因生效
        assert (typed(term), typed(result)) == (expected, synthesized)


def test_scenario_done_after_synthesis_replaces_the_synthesized_record():
    """worker 违约（scope_done 之后仍发 scenario_done）时同一 scenario 只留一条记录：真实判定取代合成的 SKIPPED。"""
    result, ss = _run_events([
        ScopeDone(scope_id="s", status=Status.ERROR, error_type="session_lost", message="m"),
        ScenarioStarted(scenario_id="s:1"), ScenarioDone(scenario_id="s:1", status=Status.FAILED),
    ])
    failed = ScenarioResult(scenario_id="s:1", status=Status.FAILED, steps=[], duration_ms=1000.0, report_refs=())
    assert (typed(result), typed(ss)) == (_result(scenarios=[_skipped_scenario("s:0"), failed, _skipped_scenario("s:2")]),
                                          {"s:1": Status.FAILED})


@pytest.mark.parametrize("inflight", [
    [StepStarted(scenario_id="s:1", step_index=0)],
    [StepDone(scenario_id="s:1", step_index=0, status=Status.PASSED)],
    ["step_skipped"],
    [ScenarioStarted(scenario_id="s:1")],
], ids=["step_started", "step_done", "step_skipped", "scenario_started"])
def test_any_single_event_marks_scenario_in_flight(inflight):
    """零事件判据：见过任何一种事件（不只 scenario_started）的 scenario 都算在途、整条不合成。"""
    from gherkai_core.model import StepSkipped

    events = [StepSkipped(scenario_id="s:1", step_index=1) if e == "step_skipped" else e for e in inflight]
    result, ss = _run_events([*events, ScopeDone(scope_id="s", status=Status.ERROR, error_type="session_lost", message="m")])
    assert (typed(result), ss) == (_result(scenarios=[_skipped_scenario("s:0"), _skipped_scenario("s:2")]), {})


def test_no_synthesis_without_scope_error():
    result, ss = _run_events([ScopeStarted(scope_id="s"), ScopeDone(scope_id="s")])  # 正常 scope_done 不带 status
    assert (typed(result), ss) == (_result(duration_ms=1000.0), {})
    result, ss = _run_events([ScopeStarted(scope_id="s")])  # 没有 scope_done
    assert (typed(result), ss) == (_result(), {})


def test_synthesis_happens_at_scope_done_and_later_events_do_not_undo_it():
    result, ss = _run_events([ScopeDone(scope_id="s", status=Status.ERROR, error_type="precheck_failed", message="m")])
    synthesized = [_skipped_scenario(f"s:{i}") for i in range(3)]
    assert (typed(result), ss) == (_result(scenarios=synthesized), {})
    # 之后到达的事件（如停止后的 session_closed）不撤销明细；这条不带 sessionId 的关闭登记为结果未知的创建尝试
    reduce_event(SessionClosed(scope_id="s", name="n", release="confirmed"), result, ss, Timing(), 9.0)
    closed = SessionRecord(session_id=None, name="n", origin="attempted", release="confirmed", observed_s=None, provider_minutes=None,
                           device=None)
    assert (typed(result), ss) == (_result(scenarios=synthesized, sessions=[closed]), {})


# ---- 设备计量（ADR 0051 决策 7）----

def test_device_metering_counts_created_and_discovered_only():
    """计量只计 created 与 discovered 的会话（ADR 0051 决策 7）；就地写上计量两键时，会话记录原样留着。期望里的会话记录另行构造、
    不与交给被测调用的共用对象：会话记录是可变的，共用时被测调用就地改写了它们，期望随之一起改变，这处差异就查不出。"""
    def record(session_id, name, origin, release, observed_s):
        return SessionRecord(session_id=session_id, name=name, origin=origin, release=release, observed_s=observed_s,
                             provider_minutes=None, device=None)

    def sessions():
        return [
            record("a", "a", "created", "confirmed", 10.0),
            record("b", "b", "discovered", "confirmed", None),
            record("c", "c", "created", None, None),  # 没收到 session_closed
            record(None, "d", "attempted", "unconfirmed", None),
            record("e", "e", "created", "confirmed", 0.0),  # 0 计入合计、不算缺失
        ]

    assert typed(device_metering(sessions())) == (10.0, 2)
    jr = JobResult(job=_on(_job(), "android"), status=Status.ERROR, sessions=sessions())
    apply_device_metering(jr)
    assert typed(jr) == _result(job=_on(_job(), "android"), status=Status.ERROR, sessions=sessions(), device_observed_s=10.0,
                                device_observed_missing=2)
    bare = JobResult(job=_on(_job(), "android"), status=Status.ERROR)  # 设备 job 没有会话记录（建会话前即结束）：两键照样成对给出
    apply_device_metering(bare)
    assert typed(bare) == _result(job=_on(_job(), "android"), status=Status.ERROR, device_observed_s=0.0, device_observed_missing=0)
    desktop = JobResult(job=_job(), status=Status.PASSED)
    apply_device_metering(desktop)
    assert typed(desktop) == _result(status=Status.PASSED)  # 桌面 job 两键都 None（序列化省键）


def test_metering_keys_follow_the_target_not_the_session_records():
    """计量两键只按 job 目标判、不按有没有会话记录判（ADR 0051 决策 7）：桌面 worker 也发会话事件，AgentCore 浏览器会话不是
    设备分钟，桌面 job 带已确认、未确认或结果未知的会话记录时两键都保持 None，会话记录原样留着。期望里的会话记录另行构造、不与交给
    被测调用的共用对象：共用时被测调用就地改写了它们，期望随之一起改变。"""
    def sessions():
        return [_agentcore("s-1", "confirmed"), _agentcore("s-2", "unconfirmed"), _attempted("gherkai:r:ab12:3:s")]

    desktop = JobResult(job=_job(), status=Status.ERROR, sessions=sessions())
    apply_device_metering(desktop)
    assert typed(desktop) == _result(status=Status.ERROR, sessions=sessions())
