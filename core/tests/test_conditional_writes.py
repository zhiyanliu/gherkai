"""RunStore 写入口的对拍测试（ADR 0034 机制三/机制四、ADR 0054 决策五、ADR 0030 决定四）：create_run / update_job_state / try_claim_job /
project_state。

**local（fcntl 文件锁）与 ddb（moto，条件表达式）运行同一批断言**（parametrize）——保两 adapter 语义一致。
moto 的条件写行为与真 DDB 可能有别（绿≠对边界）→ 真 DDB 复验单列在文件末（integration 标记，需真凭证才运行；
地基实测见 ADR 0034）。

覆盖三机制的正确性核心：
- 机制四 CAS：pending→running 只成功一次，并发认领只一个成功。
- 机制三 HWM：stale（更小 hwm）投影写被挡、不覆盖已推进态；DDB 逐 job 写的 HWM 条件挡住标量一步之后落下的更高 HWM 投影写下的值。
- 机制三② 投影不越过 running：投影里已有结果的 job 落成 running，终态只由终态写记下；run 状态只随把 job 写成 running 的那次写
  写成 running，没有 job 被写成 running 时（零个 job、全 pending、只有库中已是终态的 job）保留库中值，DDB 的标量一步不写 run 状态。
- 机制三②的写入开销：无效果的 pending 项 DDB 不发写，两侧落库结果仍等于投影前库中值（DDB 侧另断言写入次数）。
- run 级状态只进不退：认领与前台 `update_job_state` 写下 running 时 run 级为 running、已收尾的 run 上认领被挡且
  运行态不变、前台的执行中写在已收尾的 run 上写不成（ADR 0034 机制三「run 级状态只进不退」条③）、全 pending 的旧投影不把 run 级
  改回 pending（DDB 侧另断言 `update_job_state` 只发一次写）；run 已结束而 job 仍 pending 的记录（经端口写不出，直接改库造出）上，
  认领、执行中的写与投影只被 run 级那一项条件挡下，同样写不成。
- 建 run 只在 run 不存在时成立：对已有的 run 再建抛 `RunAlreadyExists`（FileExistsError 的子类）、不改任何东西（ADR 0054 决策五）。
- `update_job_state` 只写 running（写别的状态是参数错误）；返回 run 在这次写时是否仍未结束（ADR 0054 决策五，加 ADR 0034 机制三
  「run 级状态只进不退」条③）：run 级为 pending 或 running 时 True、已是终态时 False 且运行态不变；DDB 侧因 STATE 不存在被挡之后并发建出的新记录不收到这次写。job 已是终态或不在运行态里时不写、
  返回值照样只看 run，两侧对拍在 test_ending_and_commit_writes.py。
- 投影不改写库中已是终态的 job，同一等级的终态之间也不以投影为准。
- 点名的标识（ADR 0030 决定三「点名」条）：执行中的写带标识是参数错误；认领、执行中的写与投影都不写标识，投影里带着的标识不落库。
- 认领计数：建 run 为 0，认领成功加一、失败与其它写入口不变，缺键读作 0（ADR 0034 机制三「run 级状态只进不退」条①）。
- 运行态记录顶层与 job 条目一级不认识的键（不属于模型的键或属性）经各个写入口原样保留，整体替换 jobs 时模型里的键不从读到的值并入
  （ADR 0030 决定四「改写运行态时原样保留不认识的部分」条）。
- 投影与它读到的 baseline 相同时，读与写之间别的写方写下的同等级值照样被本次投影覆盖（比较的是写那一刻库中的值）。
结束写 `end_run` 与带结果的 job 终态写 `commit_job_states` 的语义对拍在 test_ending_and_commit_writes.py。
本机建 run 之后的写入口在文件锁内互斥的结论靠真实进程核对，见 test_local_run_store_lock.py。
"""
from __future__ import annotations

import itertools
import sys
from pathlib import Path

import pytest

from gherkai_core.model import JobState, RunMeta, RunState, Status
from gherkai_core.wire import WORKER_PROTOCOL_VERSION
from tests.conftest import jobs_objects_for

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli" / "tests"))
from _exits import Raised, json_doc, outcome, tree, typed  # noqa: E402

# 结束写说明表（`run_status.RUN_ENDINGS`）里处置的两行：进程已退出、已过运行期限。期望照 ADR 0031 决定三「结束写」小节手写
_EXITED = {"run": "执行这个 run 的 gherkai 进程已退出（已记为已结束）",
           "skipped": "执行这个 run 的 gherkai 进程已退出，job 没有启动（已记为已结束）",
           "aborted": "执行这个 run 的 gherkai 进程已退出，job 没有结果（已记为已结束）"}
_PAST_DEADLINE = {"run": "已超过允许运行的时间（已记为已结束）",
                  "skipped": "这个 run 已超过允许运行的时间，job 没有启动（已记为已结束）",
                  "aborted": "这个 run 已超过允许运行的时间，job 没有结果（已记为已结束）"}


def _job(scope_id: str, status: Status, *, session_id: str | None = None, claimed_at: str | None = None,
         result_id: str | None = None, message: str | None = None) -> JobState:
    """期望里的一个 job 条目：没有给出的各项读回时为 None。"""
    return JobState(scope_id=scope_id, status=status, session_id=session_id, claimed_at=claimed_at, result_id=result_id,
                    message=message)


def _stored(status: Status, *jobs: JobState, hwm: int | None = None, ended_at: str | None = None, message: str | None = None,
            claim_count: int = 0, run_id: str = "run-1") -> RunState:
    """期望：读回的运行态，started_at 是 `_initial` 写下的那一个，jobs 是给出的各个条目。"""
    return RunState(run_id=run_id, status=status, jobs={j.scope_id: j for j in jobs}, started_at="2026-07-19T00:00:00Z",
                    ended_at=ended_at, high_water_mark=hwm, message=message, claim_count=claim_count)


def _projected(status: Status, *jobs: JobState, hwm: int | None) -> RunState:
    """期望：`project()` 交给投影写的运行态，jobs 是给出的各个条目；它不带开始与结束时刻、run 级说明与认领计数。"""
    return RunState(run_id="run-1", status=status, jobs={j.scope_id: j for j in jobs}, started_at=None, ended_at=None,
                    high_water_mark=hwm, message=None, claim_count=0)


def _created(*, hwm: int | None = None) -> RunState:
    """期望：`create_run(meta, _initial(meta, hwm))` 刚写下、还没有别的写时读回的运行态（a、b 两个 job）。"""
    return _stored(Status.PENDING, _job("a", Status.PENDING), _job("b", Status.PENDING), hwm=hwm)


def _claimed_a(claimed_at: str | None, *, hwm: int | None = None) -> RunState:
    """期望：在 `_created` 之上认领了 a（认领时刻 claimed_at）之后读回的运行态。"""
    return _stored(Status.RUNNING, _job("a", Status.RUNNING, claimed_at=claimed_at), _job("b", Status.PENDING), hwm=hwm,
                   claim_count=1)


def _meta(run_id: str = "run-1", *scope_ids: str) -> RunMeta:
    from gherkai_core.model import Job, Scenario, Step
    ids = scope_ids or ("a", "b")
    jobs = tuple(
        Job(scope_id=s, scope_name=s, engine="novaact",
            scenarios=(Scenario(id=f"{s}:1", name="s", steps=(Step(index=0, keyword="Given", text="x"),)),), timeout_s=300.0)
        for s in ids
    )
    return RunMeta(run_id=run_id, created_at="2026-07-19T00:00:00Z", jobs=jobs, deadline_at="2026-01-01T01:00:00+00:00",
                   worker_protocol_version=WORKER_PROTOCOL_VERSION)


def _initial(meta: RunMeta, hwm: int | None = None) -> RunState:
    return RunState(
        run_id=meta.run_id, status=Status.PENDING,
        jobs={j.scope_id: JobState(scope_id=j.scope_id, status=Status.PENDING) for j in meta.jobs},
        started_at="2026-07-19T00:00:00Z", high_water_mark=hwm,
    )


@pytest.fixture(params=["local", "ddb"])
def run_store(request, tmp_path, aws, lock_holder):
    """两个 adapter 各来一遍（对拍）。local 用 tmp_path；ddb 用 moto aws fixture。"""
    if request.param == "local":
        from gherkai_core.adapters.run_store.local import LocalRunStore
        return LocalRunStore(tmp_path, lock_holder=lock_holder)
    from gherkai_core.adapters.run_store.ddb import DynamoDBRunStore
    return DynamoDBRunStore(aws["ddb"].Table(aws["table_name"]), jobs_objects=jobs_objects_for(aws))


# ---------- 机制四：CAS try_claim_job ----------

def test_claim_pending_succeeds_once(run_store):
    """pending 的 job 首次 claim 成功、置 running；再 claim 同一个 → False（已非 pending）。"""
    meta = _meta()
    run_store.create_run(meta, _initial(meta))
    assert run_store.try_claim_job("run-1", "a") is True
    assert typed(run_store.load_run_state("run-1")) == typed(_claimed_a(None))
    # 第二次认领同一个 → 失败（严格并发闸：不会重复 RunTask）
    assert run_store.try_claim_job("run-1", "a") is False


def test_claim_nonexistent_job_fails(run_store):
    """claim 不在 definition 里的 scope → False（不臆造 job），run 级不变（仍为 pending）。"""
    meta = _meta()
    run_store.create_run(meta, _initial(meta))
    assert run_store.try_claim_job("run-1", "ghost") is False
    assert typed(run_store.load_run_state("run-1")) == typed(_created())


def test_claim_two_different_jobs_both_succeed(run_store):
    """认领两个不同 pending job 各自成功（互不干扰）；run 级已是 running 时再认领另一个 pending job 照样成功。"""
    meta = _meta()
    run_store.create_run(meta, _initial(meta))
    assert run_store.try_claim_job("run-1", "a") is True
    assert typed(run_store.load_run_state("run-1")) == typed(_claimed_a(None))
    assert run_store.try_claim_job("run-1", "b") is True
    assert typed(run_store.load_run_state("run-1")) == typed(
        _stored(Status.RUNNING, _job("a", Status.RUNNING), _job("b", Status.RUNNING), claim_count=2))


# ---------- run 级状态只进不退（ADR 0034 机制三「run 级状态只进不退」条）----------

def test_claim_advances_run_status_in_the_same_write(run_store):
    """认领成功后 run 级即为 running（条①：认领与 run 级同一条条件写），HWM 不变，另一个 job 不受影响。"""
    meta = _meta()
    run_store.create_run(meta, _initial(meta, hwm=4))
    assert run_store.try_claim_job("run-1", "a", claimed_at="2026-08-13T01:02:03Z") is True
    assert typed(run_store.load_run_state("run-1")) == typed(_claimed_a("2026-08-13T01:02:03Z", hwm=4))


def test_claim_rejected_on_finalized_run_leaves_state_unchanged(run_store):
    """处置的结束写结束的 run（a 执行中记 aborted、b 没有启动记 skipped，各带说明）上认领返回 False，整份运行态不变：run 级、ended_at、
    run 级说明、job 态、job 级说明与 claimed_at（run 已结束后不再接受新认领，结束写结束的 run 不能被认领复活，ADR 0034 机制三「run 级
    状态只进不退」条①）。只剩「run 已结束」一项条件挡下认领的情形见 test_writes_rejected_by_the_ended_run_alone；由结束写的 error 变体
    结束的 run（只在云端）见 test_ddb_claim_rejected_on_a_run_ended_by_the_error_ending。"""
    from gherkai_core.run_status import RUN_ENDINGS

    meta = _meta()
    run_store.create_run(meta, _initial(meta, hwm=0))
    assert run_store.try_claim_job("run-1", "a", claimed_at="2026-08-13T01:02:03Z") is True
    assert run_store.end_run("run-1", RUN_ENDINGS["settle-advancer-exited"], ended_at="2026-08-13T02:00:00Z") is True
    ended = RunState(
        run_id="run-1", status=Status.ABORTED,
        jobs={"a": JobState(scope_id="a", status=Status.ABORTED, session_id=None, claimed_at="2026-08-13T01:02:03Z", result_id=None,
                            message=_EXITED["aborted"]),
              "b": JobState(scope_id="b", status=Status.SKIPPED, session_id=None, claimed_at=None, result_id=None,
                            message=_EXITED["skipped"])},
        started_at="2026-07-19T00:00:00Z", ended_at="2026-08-13T02:00:00Z", high_water_mark=0, message=_EXITED["run"], claim_count=1)
    assert typed(run_store.load_run_state("run-1")) == typed(ended), "前提：未结束的 job 都已结束"
    assert run_store.try_claim_job("run-1", "b", claimed_at="2026-08-13T03:00:00Z") is False
    assert typed(run_store.load_run_state("run-1")) == typed(ended)


def test_ddb_claim_rejected_on_a_run_ended_by_the_error_ending(aws):
    """结束写的 error 变体（只在 DDB adapter 上，ADR 0030 决定四）结束的 run（a 执行中、b 没有启动，两者都记 error、带同一句原因）上
    认领返回 False，整份运行态不变。"""
    from gherkai_core.adapters.run_store.ddb import DynamoDBRunStore

    store = DynamoDBRunStore(aws["ddb"].Table(aws["table_name"]), jobs_objects=jobs_objects_for(aws))
    meta = _meta()
    store.create_run(meta, _initial(meta, hwm=0))
    assert store.try_claim_job("run-1", "a", claimed_at="2026-08-13T01:02:03Z") is True
    assert store.end_run_as_error("run-1", "原因", ended_at="2026-08-13T02:00:00Z") is True
    ended = RunState(
        run_id="run-1", status=Status.ERROR,
        jobs={"a": JobState(scope_id="a", status=Status.ERROR, session_id=None, claimed_at="2026-08-13T01:02:03Z", result_id=None,
                            message="原因"),
              "b": JobState(scope_id="b", status=Status.ERROR, session_id=None, claimed_at=None, result_id=None, message="原因")},
        started_at="2026-07-19T00:00:00Z", ended_at="2026-08-13T02:00:00Z", high_water_mark=0, message="原因", claim_count=1)
    assert typed(store.load_run_state("run-1")) == typed(ended)
    assert store.try_claim_job("run-1", "b", claimed_at="2026-08-13T03:00:00Z") is False
    assert typed(store.load_run_state("run-1")) == typed(ended)


@pytest.mark.parametrize("hwm", [0, 3], ids=["same_hwm", "higher_hwm"])
def test_all_pending_projection_after_claim_keeps_run_running(run_store, hwm):
    """认领之后，拿着认领之前 baseline 的全 pending 投影（同 HWM 或更高 HWM，都过得了 HWM 守卫）不把 run 级改回 pending，
    HWM 按条件前进，已认领的 job 仍为 running（条②：全 pending 的投影不写 run 级）。"""
    meta = _meta()
    run_store.create_run(meta, _initial(meta, hwm=0))
    assert run_store.try_claim_job("run-1", "a") is True
    assert run_store.project_state("run-1", _initial(meta, hwm=hwm)) is True
    assert typed(run_store.load_run_state("run-1")) == typed(_claimed_a(None, hwm=hwm))


def test_job_write_of_running_advances_run_status(run_store):
    """前台的执行中写把 job 记为 running 时 run 级随之为 running（取法：有 job 离开 pending、未全部结束；ADR 0034 机制三「run 级
    状态只进不退」条③）；另一个 job 不受影响。"""
    meta = _meta()
    run_store.create_run(meta, _initial(meta))
    assert run_store.update_job_state("run-1", JobState("a", Status.RUNNING, session_id="sess-a")) is True
    assert typed(run_store.load_run_state("run-1")) == typed(RunState(
        run_id="run-1", status=Status.RUNNING,
        jobs={"a": JobState(scope_id="a", status=Status.RUNNING, session_id="sess-a", claimed_at=None, result_id=None, message=None),
              "b": _job("b", Status.PENDING)},
        started_at="2026-07-19T00:00:00Z", ended_at=None, high_water_mark=None, message=None, claim_count=0))


@pytest.mark.parametrize("job_status", [Status.PENDING, Status.PASSED, Status.FAILED, Status.ERROR, Status.SKIPPED,
                                        Status.ABORTED])
def test_job_write_of_a_state_other_than_running_is_rejected(run_store, job_status):
    """执行中的写只记 running：写 pending 或终态是参数错误，抛 ValueError、运行态不变（终态由终态写与结束写写下）。"""
    meta = _meta()
    run_store.create_run(meta, _initial(meta))
    assert outcome(run_store.update_job_state, "run-1", JobState("a", job_status, session_id="sess-a")) == Raised(
        ValueError, f"执行中的写只记 running，job a 的状态是 {job_status.value}")
    assert typed(run_store.load_run_state("run-1")) == typed(_created())


@pytest.mark.parametrize("claimed", [False, True], ids=["pending", "running"])
def test_job_write_carrying_a_result_id_is_rejected(run_store, claimed):
    """执行中的写不点名：带标识的 running 是参数错误，抛 ValueError、运行态不变（点名只由带结果的终态写写下，ADR 0030 决定三「点名」
    条）。库中这个 job 是 pending 与 running 两种情形都一样。"""
    meta = _meta()
    run_store.create_run(meta, _initial(meta))
    if claimed:
        assert run_store.try_claim_job("run-1", "a", claimed_at="t0") is True
    assert outcome(run_store.update_job_state, "run-1",
                   JobState("a", Status.RUNNING, session_id="sess-a", result_id="00000000000000a1")) == Raised(
        ValueError, "执行中的写不点名判定明细，job a 带了标识 00000000000000a1")
    assert typed(run_store.load_run_state("run-1")) == typed(_claimed_a("t0") if claimed else _created())


@pytest.mark.parametrize("claimed", [False, True], ids=["pending", "running"])
def test_job_write_carrying_a_job_message_is_rejected(run_store, claimed):
    """执行中的写不带 job 级说明：带说明的 running 是参数错误，抛 ValueError、运行态不变（job 级说明只由结束写写下，ADR 0030 决定五；
    写进执行中的条目会被之后的终态写按「库中的原样保留」带到一个由执行结果结束的 job 上）。库中这个 job 是 pending 与 running 两种
    情形都一样。"""
    meta = _meta()
    run_store.create_run(meta, _initial(meta))
    if claimed:
        assert run_store.try_claim_job("run-1", "a", claimed_at="t0") is True
    assert outcome(run_store.update_job_state, "run-1",
                   JobState("a", Status.RUNNING, session_id="sess-a", message="执行中")) == Raised(
        ValueError, "执行中的写不带 job 级说明，job a 带了说明 '执行中'")
    assert typed(run_store.load_run_state("run-1")) == typed(_claimed_a("t0") if claimed else _created())


def test_claim_job_write_and_projection_leave_result_ids_alone(run_store):
    """认领、执行中的写与投影都不写点名的标识：a 由终态写点名之后，认领 b、给 b 写会话、再写一次带着标识的投影（投影里 a 是另一个终态、
    执行中的 b 也带一个标识，如同取自读到的运行态），a 的标识不变，b 仍没有标识。"""
    from gherkai_core.run_status import CommitOutcome

    meta = _meta("run-1", "a", "b", "c")
    run_store.create_run(meta, _initial(meta, hwm=0))
    assert run_store.try_claim_job("run-1", "a", claimed_at="t0") is True
    assert run_store.commit_job_states("run-1", [JobState("a", Status.PASSED, claimed_at="t0", result_id="00000000000000a1")],
                                       ended_at="never") is CommitOutcome.OPEN
    named = JobState(scope_id="a", status=Status.PASSED, session_id=None, claimed_at="t0", result_id="00000000000000a1", message=None)
    assert typed(run_store.load_run_state("run-1")) == typed(RunState(
        run_id="run-1", status=Status.RUNNING, jobs={"a": named, "b": _job("b", Status.PENDING), "c": _job("c", Status.PENDING)},
        started_at="2026-07-19T00:00:00Z", ended_at=None, high_water_mark=0, message=None, claim_count=1))

    assert run_store.try_claim_job("run-1", "b", claimed_at="t1") is True
    assert run_store.update_job_state("run-1", JobState("b", Status.RUNNING, session_id="sess-b", claimed_at="t1")) is True
    projected = RunState(run_id="run-1", status=Status.RUNNING, high_water_mark=3, jobs={
        "a": JobState("a", Status.FAILED, session_id="other", result_id="00000000000000a9"),
        "b": JobState("b", Status.RUNNING, session_id="sess-b2", result_id="00000000000000b9"),
        "c": JobState("c", Status.PENDING)})
    assert run_store.project_state("run-1", projected) is True

    assert typed(run_store.load_run_state("run-1")) == typed(RunState(
        run_id="run-1", status=Status.RUNNING,
        jobs={"a": named,
              "b": JobState(scope_id="b", status=Status.RUNNING, session_id="sess-b2", claimed_at="t1", result_id=None, message=None),
              "c": _job("c", Status.PENDING)},
        started_at="2026-07-19T00:00:00Z", ended_at=None, high_water_mark=3, message=None, claim_count=2))


def test_job_write_on_finalized_run_changes_nothing(run_store):
    """结束写结束的 run（没有启动的 a 记 skipped）上写 job：写不成、返回 False，运行态整份不变（run 到终态之后不再接受任何写，ADR
    0054 决策五；ADR 0034 机制三「run 级状态只进不退」条③）。经端口结束的 run 里没有未结束的 job，只剩 run 级一项条件挡下这次写的
    情形见 test_writes_rejected_by_the_ended_run_alone。"""
    from gherkai_core.run_status import RUN_ENDINGS

    meta = _meta()
    run_store.create_run(meta, _initial(meta))
    assert run_store.end_run("run-1", RUN_ENDINGS["settle-advancer-exited"], ended_at="t1") is True
    ended = _stored(Status.ABORTED, _job("a", Status.SKIPPED, message=_EXITED["skipped"]),
                    _job("b", Status.SKIPPED, message=_EXITED["skipped"]), ended_at="t1", message=_EXITED["run"])
    assert typed(run_store.load_run_state("run-1")) == typed(ended), "前提：结束写结束了没有启动的 job"
    assert run_store.update_job_state("run-1", JobState("a", Status.RUNNING, session_id="sess-a")) is False
    assert typed(run_store.load_run_state("run-1")) == typed(ended)


def test_job_write_before_create_raises(run_store):
    """运行态不存在时 update_job_state 抛 FileNotFoundError（须先 create_run）。"""
    with pytest.raises(FileNotFoundError):
        run_store.update_job_state("nope", JobState("a", Status.RUNNING))


def test_job_write_reports_the_run_still_open(run_store):
    """update_job_state 返回 run 在这次写时是否仍未结束（ADR 0054 决策五）：run 级为 pending 与为 running 时都返回 True；落库
    结果与不看返回值时相同，running 的 job 再写一次取这次的会话。"""
    meta = _meta()
    run_store.create_run(meta, _initial(meta))
    assert run_store.update_job_state("run-1", JobState("a", Status.RUNNING)) is True  # run 级 pending
    assert run_store.try_claim_job("run-1", "b") is True  # run 级 running
    assert run_store.update_job_state("run-1", JobState("a", Status.RUNNING, session_id="sess-a")) is True
    assert typed(run_store.load_run_state("run-1")) == typed(RunState(
        run_id="run-1", status=Status.RUNNING,
        jobs={"a": JobState(scope_id="a", status=Status.RUNNING, session_id="sess-a", claimed_at=None, result_id=None, message=None),
              "b": JobState(scope_id="b", status=Status.RUNNING, session_id=None, claimed_at=None, result_id=None, message=None)},
        started_at="2026-07-19T00:00:00Z", ended_at=None, high_water_mark=None, message=None, claim_count=1))


def test_job_write_on_a_finalized_run_reports_it_ended(run_store):
    """run 级已是终态时 update_job_state 返回 False、不写：job、run 级、ended_at、message 与认领计数都不变（前台执行者据此得知
    run 已被别处记为已结束）。run 由处置的结束写结束，执行中的 a 记 aborted。"""
    from gherkai_core.run_status import RUN_ENDINGS

    meta = _meta()
    run_store.create_run(meta, _initial(meta))
    assert run_store.try_claim_job("run-1", "a", claimed_at="2026-11-15T08:00:00+00:00") is True
    assert run_store.end_run("run-1", RUN_ENDINGS["settle-past-deadline"], ended_at="t1") is True
    ended = _stored(Status.ABORTED,
                    _job("a", Status.ABORTED, claimed_at="2026-11-15T08:00:00+00:00", message=_PAST_DEADLINE["aborted"]),
                    _job("b", Status.SKIPPED, message=_PAST_DEADLINE["skipped"]), ended_at="t1", message=_PAST_DEADLINE["run"],
                    claim_count=1)
    assert typed(run_store.load_run_state("run-1")) == typed(ended)
    written = JobState("a", Status.RUNNING, session_id="sess-a", claimed_at="2026-11-15T08:00:00+00:00")
    assert run_store.update_job_state("run-1", written) is False
    assert typed(run_store.load_run_state("run-1")) == typed(ended)


def test_claim_writes_claimed_at(run_store):
    """claim 随写 claimed_at（timeout 起算点，ADR 0034「job timeout」节）；未 claim 的 job 无值。"""
    meta = _meta()
    run_store.create_run(meta, _initial(meta))
    assert run_store.try_claim_job("run-1", "a", claimed_at="2026-08-13T01:02:03Z") is True
    assert typed(run_store.load_run_state("run-1")) == typed(_claimed_a("2026-08-13T01:02:03Z"))


def test_projection_preserves_claimed_at(run_store):
    """投影的整 job 覆盖不抹 claimed_at：claimed_at 只由 claim 落库、事件推演不出——真实 tick 流里
    project() 经 baseline 带回（ADR 0034「job timeout」节），两 adapter 对拍。"""
    from gherkai_core.model import ScopeStarted
    from gherkai_core.project import EventRecord, project

    meta = _meta()
    run_store.create_run(meta, _initial(meta, hwm=0))
    assert run_store.try_claim_job("run-1", "a", claimed_at="2026-08-13T01:02:03Z") is True
    baseline = run_store.load_run_state("run-1")
    recs = [EventRecord(scope_id="a", kind="event", seq=1,
                        event=ScopeStarted(scope_id="a", session_id="sess-1"), emit_ts=0.0)]
    projected = project(meta, recs, baseline)
    assert typed(projected) == typed(_projected(  # 认领时刻由投影经 baseline 带回
        Status.RUNNING, _job("a", Status.RUNNING, session_id="sess-1", claimed_at="2026-08-13T01:02:03Z"), _job("b", Status.PENDING),
        hwm=1))
    assert run_store.project_state("run-1", projected) is True
    # 落库后 claimed_at 仍在（整 job 覆盖没抹），血缘同机制带回
    assert typed(run_store.load_run_state("run-1")) == typed(_stored(
        Status.RUNNING, _job("a", Status.RUNNING, session_id="sess-1", claimed_at="2026-08-13T01:02:03Z"), _job("b", Status.PENDING),
        hwm=1, claim_count=1))


# ---------- 机制三：HWM project_state ----------

def test_project_advances_hwm(run_store):
    """hwm 递增的投影写成功。"""
    meta = _meta()
    run_store.create_run(meta, _initial(meta, hwm=0))
    s = _initial(meta, hwm=5)
    s = RunState(run_id="run-1", status=Status.RUNNING, jobs=s.jobs, high_water_mark=5)
    assert run_store.project_state("run-1", s) is True
    # 投影里没有 job 被写成 running：run 级保留库中的 pending
    assert typed(run_store.load_run_state("run-1")) == typed(_created(hwm=5))


def test_stale_projection_rejected(run_store):
    """关键（机制三）：先写 hwm=10，再用 stale 快照 hwm=5 投影：被挡（False），不覆盖。stale 投影给执行中的 a 带的是旧会话，与库中
    同为 running，只有 HWM 条件挡得住它。"""
    meta = _meta()
    run_store.create_run(meta, _initial(meta, hwm=0))
    fresh = RunState(run_id="run-1", status=Status.RUNNING,
                     jobs={"a": JobState("a", Status.RUNNING, session_id="s-new"), "b": JobState("b", Status.RUNNING)},
                     high_water_mark=10)
    assert run_store.project_state("run-1", fresh) is True
    stale = RunState(run_id="run-1", status=Status.RUNNING,
                     jobs={"a": JobState("a", Status.RUNNING, session_id="s-old"), "b": JobState("b", Status.PENDING)},
                     high_water_mark=5)
    assert run_store.project_state("run-1", stale) is False  # 被 HWM 挡
    # 库里仍是 fresh（hwm=10），未被 stale 覆盖
    assert typed(run_store.load_run_state("run-1")) == typed(RunState(
        run_id="run-1", status=Status.RUNNING,
        jobs={"a": JobState(scope_id="a", status=Status.RUNNING, session_id="s-new", claimed_at=None, result_id=None, message=None),
              "b": JobState(scope_id="b", status=Status.RUNNING, session_id=None, claimed_at=None, result_id=None, message=None)},
        started_at="2026-07-19T00:00:00Z", ended_at=None, high_water_mark=10, message=None, claim_count=0))


def test_equal_hwm_projection_allowed(run_store):
    """同 hwm 投影写允许（幂等：同一批 events 重放算出同 state，覆盖无害）。"""
    meta = _meta()
    run_store.create_run(meta, _initial(meta, hwm=0))
    s = RunState(run_id="run-1", status=Status.RUNNING, jobs=_initial(meta).jobs, high_water_mark=7)
    assert run_store.project_state("run-1", s) is True
    assert run_store.project_state("run-1", s) is True  # 同 hwm 再写仍允许


def test_same_hwm_terminal_job_not_regressed(run_store):
    """关键（机制三②，ADR 0034）：task_exited 无数值 seq，两次投影可带相同 HWM，job 终态不得被 stale 投影改回 running。

    场景（对抗验证复现的永久错读模型）：实例 B 见 scope_done 与 task_exited，投影（hwm=3）之后以终态写记下 a=PASSED；
    实例 A 对 a 视图旧（只见 scope_started）、对 b 视图新，以同一 hwm=3 投影 a=RUNNING。
    ① HWM 挡不住（两者相等），必须靠 job 级单调条件写挡。否则 a 被改回 RUNNING，run 若已结束
    则永久错态（run 为终态而 job 一直 running）。
    """
    from gherkai_core.run_status import CommitOutcome

    meta = _meta()
    run_store.create_run(meta, _initial(meta, hwm=0))
    fresh = RunState(run_id="run-1", status=Status.RUNNING,
                     jobs={"a": JobState("a", Status.RUNNING), "b": JobState("b", Status.RUNNING)},
                     high_water_mark=3)
    assert run_store.project_state("run-1", fresh) is True
    assert run_store.commit_job_states("run-1", [JobState("a", Status.PASSED)], ended_at="t1") is CommitOutcome.OPEN
    stale = RunState(run_id="run-1", status=Status.RUNNING,
                     jobs={"a": JobState("a", Status.RUNNING), "b": JobState("b", Status.RUNNING)},
                     high_water_mark=3)  # 同 HWM——① 不挡；靠 job 级 ② 挡
    run_store.project_state("run-1", stale)  # 整体返回值不限（local 合并写 True / 语义一致即可）
    # 终态不回退（机制三② job 级）
    assert typed(run_store.load_run_state("run-1")) == typed(
        _stored(Status.RUNNING, _job("a", Status.PASSED), _job("b", Status.RUNNING), hwm=3))


@pytest.mark.parametrize("hwm", [3, 4], ids=["same_hwm", "higher_hwm"])
def test_projection_does_not_rewrite_a_terminal_job(run_store, hwm):
    """库中已是终态的 job 不被投影改写（终态只写一次，ADR 0031 决定一·补）：a 的终态由终态写记下（会话是先前投影写下的 s1）之后，
    投影把它算成另一个终态、带另一个会话，HWM 相同或更高，库中仍是先写下的那一份；同一次投影里未结束的 job 照常推进。"""
    from gherkai_core.run_status import CommitOutcome

    meta = _meta()
    run_store.create_run(meta, _initial(meta, hwm=0))
    first = RunState(run_id="run-1", status=Status.RUNNING, high_water_mark=3,
                     jobs={"a": JobState("a", Status.RUNNING, session_id="s1"), "b": JobState("b", Status.PENDING)})
    assert run_store.project_state("run-1", first) is True
    assert run_store.commit_job_states("run-1", [JobState("a", Status.PASSED)], ended_at="t1") is CommitOutcome.OPEN
    later = RunState(run_id="run-1", status=Status.RUNNING, high_water_mark=hwm,
                     jobs={"a": JobState("a", Status.ERROR, session_id="s2"), "b": JobState("b", Status.RUNNING)})
    assert run_store.project_state("run-1", later) is True
    assert typed(run_store.load_run_state("run-1")) == typed(RunState(
        run_id="run-1", status=Status.RUNNING,
        jobs={"a": JobState(scope_id="a", status=Status.PASSED, session_id="s1", claimed_at=None, result_id=None, message=None),
              "b": JobState(scope_id="b", status=Status.RUNNING, session_id=None, claimed_at=None, result_id=None, message=None)},
        started_at="2026-07-19T00:00:00Z", ended_at=None, high_water_mark=hwm, message=None, claim_count=0))


def test_claimed_running_not_regressed_to_pending_same_hwm(run_store):
    """机制四护栏：已认领的 RUNNING 不被同 HWM 的 pending 视图投影刷回（防 double-launch 窗口重开）。"""
    meta = _meta()
    run_store.create_run(meta, _initial(meta, hwm=0))
    assert run_store.try_claim_job("run-1", "a") is True  # a: pending→running
    stale = _initial(meta, hwm=0)  # 全 pending 视图、同 hwm=0
    run_store.project_state("run-1", stale)
    assert typed(run_store.load_run_state("run-1")) == typed(_claimed_a(None, hwm=0))  # claim 不被刷回


def test_claimed_running_not_regressed_by_a_pending_projection_that_carries_a_session(run_store):
    """带会话的 pending 投影（它有内容可写，不属于跳过不发的那一类）遇到库中已是执行中的 job：写 pending 的条件是库中为 pending，
    这次写不成立，job 仍是执行中，投影带来的会话也不写进去（ADR 0034 机制三「② 的 job 级半边落地形态」段）。"""
    meta = _meta()
    run_store.create_run(meta, _initial(meta, hwm=0))
    assert run_store.try_claim_job("run-1", "a", claimed_at="2026-09-01T00:00:00+00:00") is True
    stale = RunState(run_id="run-1", status=Status.PENDING, high_water_mark=0,
                     jobs={"a": JobState("a", Status.PENDING, session_id="s-late"), "b": JobState("b", Status.PENDING)})
    run_store.project_state("run-1", stale)
    assert typed(run_store.load_run_state("run-1")) == typed(_claimed_a("2026-09-01T00:00:00+00:00", hwm=0))


def test_projection_preserves_started_at(run_store):
    """投影写不抹 create_run 落的 started_at（曾为 ddb put_item 整 item 覆盖之疾，对拍 local）。"""
    meta = _meta()
    run_store.create_run(meta, _initial(meta, hwm=0))
    s = RunState(run_id="run-1", status=Status.RUNNING, jobs=_initial(meta).jobs,
                 high_water_mark=2)  # project() 产出的 RunState 不带 started_at
    assert run_store.project_state("run-1", s) is True
    assert typed(run_store.load_run_state("run-1")) == typed(_created(hwm=2))  # create_run 落的起点仍在


def test_projection_writes_only_hwm_run_status_and_jobs(run_store):
    """投影写只写 HWM、run 级与 jobs：投影带来的 started_at、ended_at、message 一律不用，库中值原样保留；HWM 为 None 时按 0 落库。
    两个 adapter 落库结果逐项相等（ADR 0034 机制三「两端对拍口径」）。"""
    from dataclasses import replace

    meta = _meta()
    run_store.create_run(meta, replace(_initial(meta), message="库中消息"))
    carried = RunState(run_id="run-1", status=Status.RUNNING,
                       jobs={"a": JobState("a", Status.RUNNING, session_id="s1"), "b": JobState("b", Status.PENDING)},
                       started_at="2099-01-01T00:00:00Z", ended_at="2099-01-02T00:00:00Z", message="投影消息")
    assert run_store.project_state("run-1", carried) is True
    assert typed(run_store.load_run_state("run-1")) == typed(RunState(
        run_id="run-1", status=Status.RUNNING,
        jobs={"a": JobState(scope_id="a", status=Status.RUNNING, session_id="s1", claimed_at=None, result_id=None, message=None),
              "b": _job("b", Status.PENDING)},
        started_at="2026-07-19T00:00:00Z", ended_at=None, high_water_mark=0, message="库中消息", claim_count=0))


def test_projection_keeps_pending_while_no_job_started(run_store):
    """喂**真 project() 产物**（非手搓 RunState）验 run 级 status 的 pending 半边：全 pending 的投影不写 run 级，库中
    还没有 job 被认领时 run 级仍是 `create_run` 落的 **pending**（status 如实反映「未启动」，ADR 0034 机制三「run 级状态只进
    不退」条②）。project 的 run 级 status 此时也是 pending（取法：全部 job 为 pending，ADR 0031 决定三），但落库取值只看这次写把
    哪些 job 写成了 running，不依赖它。投影之后 run 仍未结束，记下全部 job 的终态写使它成为终态。
    """
    from gherkai_core.project import project
    from gherkai_core.run_status import CommitOutcome

    meta = _meta()
    run_store.create_run(meta, _initial(meta, hwm=0))
    projected = project(meta, [])  # 零事件、全 job pending
    assert typed(projected) == typed(_projected(Status.PENDING, _job("a", Status.PENDING), _job("b", Status.PENDING), hwm=0))
    assert run_store.project_state("run-1", projected) is True
    assert typed(run_store.load_run_state("run-1")) == typed(_created(hwm=0))  # 不虚报 running
    assert run_store.commit_job_states("run-1", [JobState("a", Status.PASSED), JobState("b", Status.PASSED)],
                                       ended_at="2026-07-19T02:00:00Z") is CommitOutcome.ENDED_RUN
    assert typed(run_store.load_run_state("run-1")) == typed(
        _stored(Status.PASSED, _job("a", Status.PASSED), _job("b", Status.PASSED), hwm=0, ended_at="2026-07-19T02:00:00Z"))


def test_projection_clamps_the_terminal_run_status_from_project(run_store):
    """喂**真 project() 产物**验钳制仍承重（ADR 0034 机制三「投影写的 run 状态按 0031 决定三的取法给出」段）：两个 job 都已结束时
    project 的 job 态是终态、run 级 status 按取法已是 passed，投影写把两个 job 都写成 running、run 级写成 running；否则紧接的终态写
    会读到 run 已结束（ALREADY_ENDED），run 的终态与报告不再由终态写写下。随后的终态写记下两个 job 的终态、使 run 成为终态
    （ENDED_RUN），a 带着投影写下的会话。"""
    from gherkai_core.model import ScenarioDone, ScopeDone, ScopeStarted
    from gherkai_core.project import EventRecord, TaskExited, project
    from gherkai_core.run_status import CommitOutcome

    meta = _meta()
    run_store.create_run(meta, _initial(meta, hwm=0))
    recs = []
    for sid in ("a", "b"):
        evs = [ScopeStarted(scope_id=sid, session_id=f"sess-{sid}"), ScenarioDone(scenario_id=f"{sid}:1", status=Status.PASSED),
               ScopeDone(scope_id=sid)]
        recs += [EventRecord(scope_id=sid, kind="event", seq=i + 1, event=ev, emit_ts=0.0) for i, ev in enumerate(evs)]
        recs.append(EventRecord(scope_id=sid, kind="exit", exited=TaskExited(scope_id=sid, exit_code=0)))
    projected = project(meta, recs)
    # 前提：全部 job 都结束，取法给出终态
    assert typed(projected) == typed(_projected(Status.PASSED, _job("a", Status.PASSED, session_id="sess-a"),
                                                _job("b", Status.PASSED, session_id="sess-b"), hwm=3))
    assert run_store.project_state("run-1", projected) is True
    assert typed(run_store.load_run_state("run-1")) == typed(RunState(
        run_id="run-1", status=Status.RUNNING,
        jobs={"a": JobState(scope_id="a", status=Status.RUNNING, session_id="sess-a", claimed_at=None, result_id=None, message=None),
              "b": JobState(scope_id="b", status=Status.RUNNING, session_id="sess-b", claimed_at=None, result_id=None, message=None)},
        started_at="2026-07-19T00:00:00Z", ended_at=None, high_water_mark=3, message=None, claim_count=0))
    committed = run_store.commit_job_states("run-1", [JobState("a", Status.PASSED), JobState("b", Status.PASSED)],
                                            ended_at="2026-07-19T02:00:00Z")
    assert committed is CommitOutcome.ENDED_RUN
    assert typed(run_store.load_run_state("run-1")) == typed(RunState(
        run_id="run-1", status=Status.PASSED,
        jobs={"a": JobState(scope_id="a", status=Status.PASSED, session_id="sess-a", claimed_at=None, result_id=None, message=None),
              "b": JobState(scope_id="b", status=Status.PASSED, session_id="sess-b", claimed_at=None, result_id=None, message=None)},
        started_at="2026-07-19T00:00:00Z", ended_at="2026-07-19T02:00:00Z", high_water_mark=3, message=None, claim_count=0))


def test_projection_lands_running_once_any_job_advanced(run_store):
    """钳制的 running 半边：任一 job 已推进（running / 终态）→ run 级落 running、不再 pending。"""
    from gherkai_core.model import ScopeStarted
    from gherkai_core.project import EventRecord, project

    meta = _meta()
    run_store.create_run(meta, _initial(meta, hwm=0))
    recs = [EventRecord(scope_id="a", kind="event", seq=1,
                        event=ScopeStarted(scope_id="a", session_id="sess-1"), emit_ts=0.0)]
    projected = project(meta, recs)  # a=RUNNING、b=PENDING
    assert typed(projected) == typed(_projected(Status.RUNNING, _job("a", Status.RUNNING, session_id="sess-1"), _job("b", Status.PENDING),
                                                hwm=1))
    assert run_store.project_state("run-1", projected) is True
    assert typed(run_store.load_run_state("run-1")) == typed(
        _stored(Status.RUNNING, _job("a", Status.RUNNING, session_id="sess-1"), _job("b", Status.PENDING), hwm=1))


def test_projection_never_lands_terminal_run_status(run_store):
    """全 job 已终态（传入的 run 级也是终态）时投影把每个 job 写成 running、run 级写成 running（ADR 0034 机制三「投影写的 run 状态按
    0031 决定三的取法给出」段）：job 与 run 的终态只由终态写写下，若投影提前写下 run 终态，紧接的终态写会被它挡成 ALREADY_ENDED。
    随后的终态写要记下全部 job 才使 run 成为终态：只记下 b 时 run 仍未结束（OPEN），再记下 a 才得 ENDED_RUN。"""
    from gherkai_core.run_status import CommitOutcome

    meta = _meta()
    run_store.create_run(meta, _initial(meta, hwm=0))
    all_done = RunState(run_id="run-1", status=Status.FAILED,  # 手搓：传入的 run 级是终态
                        jobs={"a": JobState("a", Status.PASSED), "b": JobState("b", Status.FAILED)},
                        high_water_mark=9)
    def stored(run_status: Status, a: Status, b: Status, ended_at: str | None) -> RunState:
        return RunState(run_id="run-1", status=run_status,
                        jobs={"a": JobState(scope_id="a", status=a, session_id=None, claimed_at=None, result_id=None, message=None),
                              "b": JobState(scope_id="b", status=b, session_id=None, claimed_at=None, result_id=None, message=None)},
                        started_at="2026-07-19T00:00:00Z", ended_at=ended_at, high_water_mark=9, message=None, claim_count=0)

    assert run_store.project_state("run-1", all_done) is True
    # run 级不是 passed/failed
    assert typed(run_store.load_run_state("run-1")) == typed(stored(Status.RUNNING, Status.RUNNING, Status.RUNNING, None))
    assert run_store.commit_job_states("run-1", [JobState("b", Status.FAILED)], ended_at="t0") is CommitOutcome.OPEN
    assert typed(run_store.load_run_state("run-1")) == typed(stored(Status.RUNNING, Status.RUNNING, Status.FAILED, None))
    assert run_store.commit_job_states("run-1", [JobState("a", Status.PASSED)], ended_at="t1") is CommitOutcome.ENDED_RUN
    assert typed(run_store.load_run_state("run-1")) == typed(stored(Status.FAILED, Status.PASSED, Status.FAILED, "t1"))


# ---------- 机制三②：投影不越过 running，run 状态只随把 job 写成 running 的那次写 ----------

@pytest.mark.parametrize("result", [Status.PASSED, Status.FAILED, Status.ERROR, Status.SKIPPED, Status.ABORTED])
def test_projection_lands_a_job_with_a_result_as_running(run_store, result):
    """投影里已有结果的 job 在两个 adapter 上都落成 running（ADR 0034 机制三「② 的 job 级半边落地形态」段）：库中已认领的 a 带着投影的
    会话、保留认领时刻；库中仍是 pending 的 b 同样落成 running；run 级为 running，没有结束时刻。终态只由之后的终态写记下。"""
    meta = _meta()
    run_store.create_run(meta, _initial(meta, hwm=0))
    assert run_store.try_claim_job("run-1", "a", claimed_at="2026-08-13T01:02:03Z") is True
    projected = RunState(run_id="run-1", status=result, high_water_mark=4,
                         jobs={"a": JobState("a", result, session_id="sess-a"), "b": JobState("b", result)})
    assert run_store.project_state("run-1", projected) is True
    assert typed(run_store.load_run_state("run-1")) == typed(RunState(
        run_id="run-1", status=Status.RUNNING,
        jobs={"a": JobState(scope_id="a", status=Status.RUNNING, session_id="sess-a", claimed_at="2026-08-13T01:02:03Z",
                            result_id=None, message=None),
              "b": JobState(scope_id="b", status=Status.RUNNING, session_id=None, claimed_at=None, result_id=None, message=None)},
        started_at="2026-07-19T00:00:00Z", ended_at=None, high_water_mark=4, message=None, claim_count=1))


def _all_pending_before_any_claim(run_store) -> RunState:
    meta = _meta()
    run_store.create_run(meta, _initial(meta, hwm=0))
    return RunState(run_id="run-1", status=Status.PENDING, high_water_mark=2,
                    jobs={"a": JobState("a", Status.PENDING, session_id="sess-a"), "b": JobState("b", Status.PENDING)})


def _all_pending_after_a_claim(run_store) -> RunState:
    meta = _meta()
    run_store.create_run(meta, _initial(meta, hwm=0))
    assert run_store.try_claim_job("run-1", "a", claimed_at="2026-08-13T01:02:03Z") is True
    return RunState(run_id="run-1", status=Status.PENDING, high_water_mark=2,
                    jobs={"a": JobState("a", Status.PENDING), "b": JobState("b", Status.PENDING, session_id="sess-b")})


def _only_jobs_already_terminal(run_store) -> RunState:
    from gherkai_core.run_status import CommitOutcome

    meta = _meta("run-1", "a", "b", "c")
    run_store.create_run(meta, _initial(meta, hwm=0))
    for sid in ("a", "b"):
        assert run_store.try_claim_job("run-1", sid, claimed_at="2026-08-13T01:02:03Z") is True
    assert run_store.commit_job_states("run-1", [JobState("a", Status.PASSED), JobState("b", Status.FAILED)],
                                       ended_at="t1") is CommitOutcome.OPEN
    return RunState(run_id="run-1", status=Status.ERROR, high_water_mark=2,
                    jobs={"a": JobState("a", Status.ERROR, session_id="other"), "b": JobState("b", Status.RUNNING)})


def test_create_run_rejects_a_definition_without_jobs(run_store):
    """建 run 的入口拒绝没有 job 的运行定义（两个 adapter 对拍，ADR 0031 决定三「取法」）：抛 ValueError，什么都不写。run 的终态只由
    job 的终态写与结束写带出，没有 job 的 run 建得出来就没有任何一次写能使它结束。"""
    meta = RunMeta(run_id="run-1", created_at="2026-07-19T00:00:00Z", jobs=(), deadline_at="2026-01-01T01:00:00+00:00",
                   worker_protocol_version=WORKER_PROTOCOL_VERSION)
    assert outcome(run_store.create_run, meta, RunState(run_id="run-1", status=Status.PENDING, jobs={})) == Raised(
        ValueError, "run run-1 的运行定义里没有 job，不建立")
    assert run_store.load_run_state("run-1") is None and run_store.load_run_meta("run-1") is None


@pytest.mark.parametrize("side", ["local", "ddb"])
@pytest.mark.parametrize("text, sentence", [("{", "definition 不是合法的 JSON"), ("[1, 2]", "definition 须为 JSON 对象，现为 list")],
                         ids=["truncated", "not-an-object"])
def test_a_stored_definition_that_is_not_a_json_object_reads_as_a_contract_violation(side, text, sentence, tmp_path, aws, lock_holder):
    """读得到提交记录而它不是一个 JSON 对象：与缺键、形态不对同属定义违约（抛 DefinitionContractError），不是一个未归类的解析异常，
    推进器与读端据此按同一种情形处理（两个 adapter 对拍）。运行态不受影响，结束写仍写得成：云端是运行定义不可用时的 error 变体，本机
    没有那种情形，用处置的结束写。"""
    from gherkai_core.errors import DefinitionContractError
    from gherkai_core.run_status import RUN_ENDINGS

    meta = _meta()
    if side == "local":
        from gherkai_core.adapters.run_store.local import LocalRunStore

        store = LocalRunStore(tmp_path, lock_holder=lock_holder)
        store.create_run(meta, _initial(meta, hwm=0))
        (tmp_path / "run-1" / "run_meta.json").write_text(text, encoding="utf-8")
        assert outcome(store.peek_definition_header, "run-1") == Raised(DefinitionContractError, sentence)
    else:
        from gherkai_core.adapters.run_store.ddb import DynamoDBRunStore

        table = aws["ddb"].Table(aws["table_name"])
        store = DynamoDBRunStore(table, jobs_objects=jobs_objects_for(aws))
        store.create_run(meta, _initial(meta, hwm=0))
        table.update_item(Key={"run_id": "run-1", "item_type": "META"}, UpdateExpression="SET meta_json = :v",
                          ExpressionAttributeValues={":v": text})
    assert outcome(store.load_run_meta, "run-1") == Raised(DefinitionContractError, sentence)
    if side == "local":
        assert store.end_run("run-1", RUN_ENDINGS["settle-advancer-exited"], ended_at="t1") is True
        status, run_message, a_status, a_message, b_status, b_message = (
            Status.ABORTED, _EXITED["run"], Status.SKIPPED, _EXITED["skipped"], Status.SKIPPED, _EXITED["skipped"])
    else:
        assert store.end_run_as_error("run-1", "原因", ended_at="t1") is True
        status, run_message, a_status, a_message, b_status, b_message = (
            Status.ERROR, "原因", Status.ERROR, "原因", Status.ERROR, "原因")
    assert typed(store.load_run_state("run-1")) == typed(RunState(
        run_id="run-1", status=status,
        jobs={"a": JobState(scope_id="a", status=a_status, session_id=None, claimed_at=None, result_id=None, message=a_message),
              "b": JobState(scope_id="b", status=b_status, session_id=None, claimed_at=None, result_id=None, message=b_message)},
        started_at="2026-07-19T00:00:00Z", ended_at="t1", high_water_mark=0, message=run_message, claim_count=0))


@pytest.mark.parametrize("seed", [_all_pending_before_any_claim, _all_pending_after_a_claim, _only_jobs_already_terminal],
                         ids=["all-pending", "all-pending-after-claim", "only-terminal-in-store"])
def test_projection_writing_no_job_as_running_keeps_the_stored_run_status(run_store, seed):
    """这次投影没有把任何 job 写成 running 时，run 级与库中原值相同，两个 adapter 对拍：投影里全部 pending（认领之前库中为
    pending，认领之后为 running）、投影里已离开 pending 的 job 在库中都已是终态（c 不在投影里、仍为 pending）。投影本身写成，
    HWM 前进，job 态不变或只多了会话。"""
    claimed = "2026-08-13T01:02:03Z"
    expected = {
        _all_pending_before_any_claim: _stored(Status.PENDING, _job("a", Status.PENDING, session_id="sess-a"), _job("b", Status.PENDING),
                                               hwm=2),
        _all_pending_after_a_claim: _stored(Status.RUNNING, _job("a", Status.RUNNING, claimed_at=claimed),
                                            _job("b", Status.PENDING, session_id="sess-b"), hwm=2, claim_count=1),
        _only_jobs_already_terminal: _stored(Status.RUNNING, _job("a", Status.PASSED, claimed_at=claimed),
                                             _job("b", Status.FAILED, claimed_at=claimed), _job("c", Status.PENDING), hwm=2,
                                             claim_count=2),
    }[seed]
    projected = seed(run_store)
    assert run_store.project_state("run-1", projected) is True
    assert typed(run_store.load_run_state("run-1")) == typed(expected)


def test_projection_without_baseline_keeps_stored_lineage(run_store):
    """**不带 baseline** 的投影（session_id 从事件来、claimed_at 事件推演不出 → None）落库后，库中的 claimed_at 仍在、
    session_id 已刷——两 adapter 对拍：local 靠「投影缺字段回填库中值」，DDB 靠逐属性 SET 不提及即保留
    （曾整 entry 覆盖，一次不带 baseline 的投影就把只由 claim 落库的 claimed_at 静默抹掉）。"""
    from gherkai_core.model import ScopeStarted
    from gherkai_core.project import EventRecord, project

    meta = _meta()
    run_store.create_run(meta, _initial(meta, hwm=0))
    assert run_store.try_claim_job("run-1", "a", claimed_at="2026-08-13T01:02:03Z") is True
    recs = [EventRecord(scope_id="a", kind="event", seq=1,
                        event=ScopeStarted(scope_id="a", session_id="sess-1"), emit_ts=0.0)]
    projected = project(meta, recs)  # 无 baseline
    # 投影自己不知道 claimed_at
    assert typed(projected) == typed(_projected(Status.RUNNING, _job("a", Status.RUNNING, session_id="sess-1"), _job("b", Status.PENDING),
                                                hwm=1))
    assert run_store.project_state("run-1", projected) is True
    assert typed(run_store.load_run_state("run-1")) == typed(_stored(
        Status.RUNNING, _job("a", Status.RUNNING, session_id="sess-1", claimed_at="2026-08-13T01:02:03Z"), _job("b", Status.PENDING),
        hwm=1, claim_count=1))


def test_projection_with_unknown_scope_is_ignored_not_invented(run_store):
    """投影带一个 definition 外的 scope（不该发生：project 只吐 meta.jobs 的键）→ 两 adapter 都**不臆造** job、不抛：
    local 跳过、DDB 的条件（库中这个 job 为 pending 或 running）不成立、走 CCF 跳过（曾整 entry SET 会补建，改逐属性后父路径
    不存在会 ValidationException 穿出、整 tick 失败——收敛成同一语义并锁定）。"""
    meta = _meta()
    run_store.create_run(meta, _initial(meta, hwm=0))
    projected = RunState(run_id="run-1", status=Status.RUNNING,
                         jobs={"a": JobState("a", Status.PASSED), "b": JobState("b", Status.PENDING),
                               "ghost": JobState("ghost", Status.PASSED)},
                         started_at="2026-07-19T00:00:00Z", high_water_mark=1)
    assert run_store.project_state("run-1", projected) is True
    # 没有 ghost；投影不越过 running
    assert typed(run_store.load_run_state("run-1")) == typed(
        _stored(Status.RUNNING, _job("a", Status.RUNNING), _job("b", Status.PENDING), hwm=1))


def test_bare_pending_projection_leaves_stored_job_unchanged(run_store):
    """投影里的 job 为 pending 且无会话、无认领时刻时，库中该 job 原为 pending、已 claim 的 running、终态还是不在 Map 里，
    落库结果都等于投影前库中该 job 的值（不在 Map 里时仍不在）。DDB 对这类 job 不发写、local 照常合并（ADR 0034 机制三
    「逐 job 写跳过无效果的 pending 项」段），两 adapter 对拍。"""
    from gherkai_core.run_status import CommitOutcome

    meta = _meta("run-1", "p", "r", "t")
    run_store.create_run(meta, _initial(meta, hwm=0))
    seeded = RunState(run_id="run-1", status=Status.RUNNING,
                      jobs={"p": JobState("p", Status.PENDING), "r": JobState("r", Status.PENDING),
                            "t": JobState("t", Status.RUNNING, session_id="sess-t")},
                      high_water_mark=1)
    assert run_store.project_state("run-1", seeded) is True
    assert run_store.commit_job_states("run-1", [JobState("t", Status.PASSED)], ended_at="t1") is CommitOutcome.OPEN
    assert run_store.try_claim_job("run-1", "r", claimed_at="2026-08-13T01:02:03Z") is True
    jobs = (_job("p", Status.PENDING), _job("r", Status.RUNNING, claimed_at="2026-08-13T01:02:03Z"),
            _job("t", Status.PASSED, session_id="sess-t"))
    assert typed(run_store.load_run_state("run-1")) == typed(_stored(Status.RUNNING, *jobs, hwm=1, claim_count=1)), (
        "前提：库中三个 job 分处三个等级")

    bare = RunState(run_id="run-1", status=Status.PENDING,
                    jobs={sid: JobState(sid, Status.PENDING) for sid in ("p", "r", "t", "ghost")},
                    high_water_mark=2)
    assert run_store.project_state("run-1", bare) is True
    # 标量写成功（HWM 为 2），跳过的只是逐 job 写：各 job 逐字段等于投影前的值（含 r 的 claimed_at、t 的 session_id），ghost 仍不在
    assert typed(run_store.load_run_state("run-1")) == typed(_stored(Status.RUNNING, *jobs, hwm=2, claim_count=1))


def test_projection_equal_to_its_baseline_still_lands_over_a_write_after_the_read(run_store):
    """「内容与库中相同不写」比较的是写那一刻库中的值，不是调用方读到的 baseline（ADR 0034 机制三「逐 job 写：内容不变不写，注定不成立的
    不发」段与它下面的两条被拒方案）：实例 A 读到执行中的 a 带会话 sess-1，之后实例 B 以同一个 HWM 的投影把 a 的会话改为 sess-2；A 的
    投影与它读到的 baseline 相同（a 仍是 sess-1），照样落下，库中 a 的会话以本次投影为准。两个 adapter 对拍。"""
    meta = _meta()
    run_store.create_run(meta, _initial(meta, hwm=0))
    assert run_store.try_claim_job("run-1", "a", claimed_at="2026-08-13T01:02:03Z") is True
    seeded = RunState(run_id="run-1", status=Status.RUNNING, high_water_mark=1,
                      jobs={"a": JobState("a", Status.RUNNING, session_id="sess-1"), "b": JobState("b", Status.PENDING)})
    assert run_store.project_state("run-1", seeded) is True
    baseline = run_store.load_run_state("run-1")  # A 读到的 baseline
    # 没有新事件：A 的投影里各 job 与它的 baseline 逐字段相同
    a_projection = RunState(run_id="run-1", status=Status.RUNNING, high_water_mark=1, jobs=dict(baseline.jobs))

    b_projection = RunState(run_id="run-1", status=Status.RUNNING, high_water_mark=1,
                            jobs={"a": JobState("a", Status.RUNNING, session_id="sess-2"), "b": JobState("b", Status.PENDING)})
    def stored(session_id: str) -> RunState:
        return RunState(run_id="run-1", status=Status.RUNNING,
                        jobs={"a": JobState(scope_id="a", status=Status.RUNNING, session_id=session_id,
                                            claimed_at="2026-08-13T01:02:03Z", result_id=None, message=None),
                              "b": _job("b", Status.PENDING)},
                        started_at="2026-07-19T00:00:00Z", ended_at=None, high_water_mark=1, message=None, claim_count=1)

    assert run_store.project_state("run-1", b_projection) is True  # B 在 A 读之后、写之前落下
    assert typed(run_store.load_run_state("run-1")) == typed(stored("sess-2"))

    assert run_store.project_state("run-1", a_projection) is True
    assert typed(run_store.load_run_state("run-1")) == typed(stored("sess-1"))


def _ddb_store_counting_updates(aws, monkeypatch):
    """DDB store 加 update_item 计数：返回 (store, calls)，calls 依次记下每次 update_item 的参数。"""
    from gherkai_core.adapters.run_store.ddb import DynamoDBRunStore

    table = aws["ddb"].Table(aws["table_name"])
    calls: list[dict] = []
    real_update_item = table.update_item

    def counting_update_item(**kwargs):
        calls.append(kwargs)
        return real_update_item(**kwargs)

    monkeypatch.setattr(table, "update_item", counting_update_item)
    return DynamoDBRunStore(table, jobs_objects=jobs_objects_for(aws)), calls


def test_ddb_projection_writes_scalar_once_plus_unskipped_jobs(aws, monkeypatch):
    """DDB 侧写入次数（ADR 0034 机制三「逐 job 写跳过无效果的 pending 项」段），前提是标量写成功：一次 project_state 发出的
    update_item 为标量写一次加未跳过的 job 数。只跳过 status 为 pending、session_id 与 claimed_at 都为空的 job；
    带认领时刻或带会话的 pending、running、终态照常发写。"""
    store, calls = _ddb_store_counting_updates(aws, monkeypatch)
    meta = _meta("run-1", "p1", "p2", "pc", "ps", "r", "t")
    store.create_run(meta, _initial(meta, hwm=0))
    calls.clear()
    projected = RunState(run_id="run-1", status=Status.RUNNING, jobs={
        "p1": JobState("p1", Status.PENDING),
        "p2": JobState("p2", Status.PENDING),
        "pc": JobState("pc", Status.PENDING, claimed_at="2026-08-13T01:02:03Z"),
        "ps": JobState("ps", Status.PENDING, session_id="sess-ps"),
        "r": JobState("r", Status.RUNNING, session_id="sess-r"),
        "t": JobState("t", Status.PASSED),
    }, high_water_mark=1)
    assert store.project_state("run-1", projected) is True
    assert "#sid" not in calls[0]["ExpressionAttributeNames"], "首次 update_item 应是标量写"
    assert len(calls) == 1 + 4
    assert sorted(c["ExpressionAttributeNames"]["#sid"] for c in calls[1:]) == ["pc", "ps", "r", "t"]


def test_ddb_claim_is_one_write_setting_job_and_run_status(aws, monkeypatch):
    """DDB 侧认领只发一次 update_item，同一条更新表达式里同时置 job 与 run 级（连同状态分组，ADR 0030 决定六）并把认领计数加一，
    条件同时判 job 仍 pending 与 run 未收尾（ADR 0034 机制三「run 级状态只进不退」条①）。只看调用结束后的
    运行态分不出「一次写」与「先写 job、再写 run 级与计数」。"""
    store, calls = _ddb_store_counting_updates(aws, monkeypatch)
    meta = _meta()
    store.create_run(meta, _initial(meta))
    calls.clear()
    assert store.try_claim_job("run-1", "a", claimed_at="2026-08-13T01:02:03Z") is True
    assert len(calls) == 1
    update = calls[0]["UpdateExpression"].replace(" ", "")
    values, attr_names = calls[0]["ExpressionAttributeValues"], calls[0]["ExpressionAttributeNames"]
    assert "jobs.#sid.#st=:running" in update and ",#st=:rst" in update and values[":rst"] == "running"
    assert "#sg=:rsg" in update and attr_names["#sg"] == "status_group" and values[":rsg"] == "live"
    assert "#cc=if_not_exists(#cc,:zero)+:one" in update and attr_names["#cc"] == "claim_count"
    assert (values[":zero"], values[":one"]) == (0, 1)
    condition = calls[0]["ConditionExpression"].replace(" ", "")
    assert "jobs.#sid.#st=:pending" in condition and "#stIN(:pending,:running)" in condition


def test_ddb_job_write_update_item_counts(aws, monkeypatch):
    """DDB 侧 `update_job_state` 恒只发一次 update_item（ADR 0034 机制三「run 级状态只进不退」条③与「两端对拍口径」条；ADR 0054
    决策五）：run 未结束时写成；库中这个 job 已是终态、不在 Map 里时这一次被挡下，不再写；run 已结束时（job 由结束写或由终态写结束）
    这一次被挡下、返回 False，没有只写 job 的第二次写；STATE 不存在时一次之后报错。参数错误不发写。被挡下的原因由这次写带回的条目
    分辨，不另读。"""
    from gherkai_core.run_status import CommitOutcome

    store, calls = _ddb_store_counting_updates(aws, monkeypatch)
    meta = _meta()
    store.create_run(meta, _initial(meta))
    assert store.commit_job_states("run-1", [JobState("b", Status.PASSED)], ended_at="t0") is CommitOutcome.OPEN
    for js, still_open in ((JobState("a", Status.RUNNING), True), (JobState("a", Status.RUNNING, session_id="s"), True),
                           (JobState("b", Status.RUNNING), True), (JobState("ghost", Status.RUNNING), True)):
        calls.clear()
        assert store.update_job_state("run-1", js) is still_open
        assert len(calls) == 1
    passed_b = JobState(scope_id="b", status=Status.PASSED, session_id=None, claimed_at=None, result_id=None, message=None)
    assert typed(store.load_run_state("run-1")) == typed(RunState(
        run_id="run-1", status=Status.RUNNING,
        jobs={"a": JobState(scope_id="a", status=Status.RUNNING, session_id="s", claimed_at=None, result_id=None, message=None),
              "b": passed_b},
        started_at="2026-07-19T00:00:00Z", ended_at=None, high_water_mark=None, message=None, claim_count=0))

    from gherkai_core.run_status import RUN_ENDINGS
    assert store.end_run("run-1", RUN_ENDINGS["settle-advancer-exited"], ended_at="t1") is True
    for js in (JobState("a", Status.RUNNING), JobState("b", Status.RUNNING)):  # a 由结束写结束、b 由终态写结束
        calls.clear()
        assert store.update_job_state("run-1", js) is False
        assert len(calls) == 1
    assert typed(store.load_run_state("run-1")) == typed(RunState(
        run_id="run-1", status=Status.ABORTED,
        jobs={"a": JobState(scope_id="a", status=Status.ABORTED, session_id="s", claimed_at=None, result_id=None,
                            message=_EXITED["aborted"]),
              "b": passed_b},
        started_at="2026-07-19T00:00:00Z", ended_at="t1", high_water_mark=None, message=_EXITED["run"], claim_count=0))

    calls.clear()
    with pytest.raises(FileNotFoundError):
        store.update_job_state("nope", JobState("a", Status.RUNNING))
    assert len(calls) == 1
    calls.clear()
    assert outcome(store.update_job_state, "run-1", JobState("a", Status.PASSED)) == Raised(
        ValueError, "执行中的写只记 running，job a 的状态是 passed")
    assert calls == []


def test_ddb_job_write_reports_a_missing_state_even_if_the_run_is_created_after_the_rejection(aws, monkeypatch):
    """DDB 侧的那一次写因 STATE 不存在被挡下时即报 STATE 不存在（ADR 0034 机制三「run 级状态只进不退」条③）：原因取自这次写带回的
    条目（条件判断那一刻没有条目），被挡之后并发建出全 pending 的 run 也不改变它，job 不落进新记录，也不会报告一个仍为 pending 的
    run 已结束；与本机「运行态不存在即报错」一致。"""
    from gherkai_core.adapters.run_store.ddb import DynamoDBRunStore
    table = aws["ddb"].Table(aws["table_name"])
    store = DynamoDBRunStore(table, jobs_objects=jobs_objects_for(aws))
    ccf = table.meta.client.exceptions.ConditionalCheckFailedException
    meta = _meta("run-race")
    real_update_item = table.update_item
    created = []

    def update_item_creating_the_run_after_the_first_rejection(**kwargs):
        try:
            return real_update_item(**kwargs)
        except ccf:
            if not created:  # 第一次写被挡之后，另一个写入方建出这个 run
                created.append(True)
                DynamoDBRunStore(table, jobs_objects=jobs_objects_for(aws)).create_run(meta, _initial(meta))
            raise

    monkeypatch.setattr(table, "update_item", update_item_creating_the_run_after_the_first_rejection)
    with pytest.raises(FileNotFoundError):
        store.update_job_state("run-race", JobState("a", Status.RUNNING))
    assert created == [True]
    assert typed(store.load_run_state("run-race")) == typed(RunState(
        run_id="run-race", status=Status.PENDING, jobs={"a": _job("a", Status.PENDING), "b": _job("b", Status.PENDING)},
        started_at="2026-07-19T00:00:00Z", ended_at=None, high_water_mark=None, message=None, claim_count=0))


def test_ddb_rejected_scalar_write_issues_no_job_writes(aws, monkeypatch):
    """标量写条件不成立（更小 HWM）时 project_state 直接返回 False、不发逐 job 写：update_item 只有标量写那一次。"""
    store, calls = _ddb_store_counting_updates(aws, monkeypatch)
    meta = _meta()
    store.create_run(meta, _initial(meta, hwm=0))
    fresh = RunState(run_id="run-1", status=Status.RUNNING,
                     jobs={"a": JobState("a", Status.PASSED), "b": JobState("b", Status.RUNNING)},
                     high_water_mark=10)
    assert store.project_state("run-1", fresh) is True
    calls.clear()
    stale = RunState(run_id="run-1", status=Status.RUNNING,
                     jobs={"a": JobState("a", Status.RUNNING), "b": JobState("b", Status.RUNNING)},
                     high_water_mark=5)  # 两个 job 都不属于跳过项：标量写被挡后若仍发逐 job 写，调用次数会多出两次
    assert store.project_state("run-1", stale) is False
    assert len(calls) == 1


@pytest.mark.parametrize("landed_before", [1, 2], ids=["before-the-job-writes", "between-the-job-writes"])
def test_ddb_job_writes_yield_to_a_higher_projection_landing_after_the_scalar_step(aws, monkeypatch, landed_before):
    """逐 job 写的 HWM 条件（ADR 0034 机制三「② 的 job 级半边落地形态」段要求的回归护栏）：一次投影（hwm=3）的标量一步写成之后，另一方
    以更高 HWM（5）的投影为执行中的 a 写下另一个代表会话；它落在前者的逐 job 写都还没有发出时，或 a 的那一次已写成、b 的还没有发出时。
    前者此后的逐 job 写都被 HWM 条件挡下：a 留着后到投影的会话，b 不被写回前者的旧会话，库中 HWM 为 5。逐 job 写若只以等级与 run 未
    结束为条件，a、b 在库中与投影里同为 running，旧值会被写回。先后由包住被测表对象的 update_item 固定，不靠线程竞争。"""
    from gherkai_core.adapters.run_store.ddb import DynamoDBRunStore

    table = aws["ddb"].Table(aws["table_name"])
    store, other = DynamoDBRunStore(table, jobs_objects=jobs_objects_for(aws)), DynamoDBRunStore(aws["ddb"].Table(aws["table_name"]), jobs_objects=jobs_objects_for(aws))
    meta = _meta()
    store.create_run(meta, _initial(meta, hwm=0))
    for sid in ("a", "b"):
        assert store.try_claim_job("run-1", sid, claimed_at="2026-08-13T01:02:03Z") is True
    ccf = table.meta.client.exceptions.ConditionalCheckFailedException
    real_update = table.update_item
    log: list[str] = []

    def update_item(**kwargs):
        try:
            resp = real_update(**kwargs)
        except ccf:
            log.append("rejected")
            raise
        log.append("landed")
        if len(log) == landed_before:  # 被测投影的标量一步（与 a 的逐 job 写）写成之后
            newer = RunState(run_id="run-1", status=Status.RUNNING, high_water_mark=5,
                             jobs={"a": JobState("a", Status.RUNNING, session_id="sess-a-new"),
                                   "b": JobState("b", Status.RUNNING)})
            assert other.project_state("run-1", newer) is True
        return resp

    monkeypatch.setattr(table, "update_item", update_item)
    older = RunState(run_id="run-1", status=Status.RUNNING, high_water_mark=3,
                     jobs={"a": JobState("a", Status.RUNNING, session_id="sess-a-old"),
                           "b": JobState("b", Status.RUNNING, session_id="sess-b-old")})
    assert store.project_state("run-1", older) is True  # 标量一步写成即为 True
    assert log == ["landed"] * landed_before + ["rejected"] * (3 - landed_before)
    assert typed(store.load_run_state("run-1")) == typed(RunState(
        run_id="run-1", status=Status.RUNNING,
        jobs={"a": JobState(scope_id="a", status=Status.RUNNING, session_id="sess-a-new", claimed_at="2026-08-13T01:02:03Z",
                            result_id=None, message=None),
              "b": JobState(scope_id="b", status=Status.RUNNING, session_id=None, claimed_at="2026-08-13T01:02:03Z", result_id=None,
                            message=None)},
        started_at="2026-07-19T00:00:00Z", ended_at=None, high_water_mark=5, message=None, claim_count=2))


def test_ddb_job_writes_after_the_scalar_step_are_rejected_once_the_run_ends(aws, monkeypatch):
    """逐 job 写的「run 未结束」一项（ADR 0034 机制三「② 的 job 级半边落地形态」段：run 在两步之间结束时，后面的逐 job 写因这一项写不
    成）：投影的标量一步写成之后、逐 job 写发出之前，run 级被直接改成终态，执行中的 a 与没有启动的 b 仍未结束（经端口写不出：结束写总会
    结束未结束的 job，这里直接改库，使 job 级的条件仍成立）。两次逐 job 写的 HWM、等级与「内容不同」三项都成立，只有 run 级那一项挡下：
    两次都写不成，运行态与 run 被结束那一刻逐项相同。"""
    from gherkai_core.adapters.run_store.ddb import DynamoDBRunStore

    table = aws["ddb"].Table(aws["table_name"])
    raw_table = aws["ddb"].Table(aws["table_name"])  # 直接改库用，不经包住的那个表对象
    key = {"run_id": "run-1", "item_type": "STATE"}
    store = DynamoDBRunStore(table, jobs_objects=jobs_objects_for(aws))
    meta = _meta()
    store.create_run(meta, _initial(meta, hwm=0))
    assert store.try_claim_job("run-1", "a", claimed_at="2026-08-13T01:02:03Z") is True
    ccf = table.meta.client.exceptions.ConditionalCheckFailedException
    real_update = table.update_item
    log: list[str] = []
    ended: list[dict] = []

    def update_item(**kwargs):
        try:
            resp = real_update(**kwargs)
        except ccf:
            log.append("rejected")
            raise
        log.append("landed")
        if len(log) == 1:  # 被测投影的标量一步写成之后、逐 job 写发出之前
            raw_table.update_item(Key=key, UpdateExpression="SET #st = :x, status_group = :x",
                                  ExpressionAttributeNames={"#st": "status"}, ExpressionAttributeValues={":x": "aborted"})
            ended.append(raw_table.get_item(Key=key, ConsistentRead=True)["Item"])
        return resp

    monkeypatch.setattr(table, "update_item", update_item)
    projected = RunState(run_id="run-1", status=Status.RUNNING, high_water_mark=1,
                         jobs={"a": JobState("a", Status.RUNNING, session_id="sess-a"),
                               "b": JobState("b", Status.RUNNING, session_id="sess-b")})
    assert store.project_state("run-1", projected) is True  # 标量一步写成即为 True
    assert log == ["landed", "rejected", "rejected"]
    after = raw_table.get_item(Key=key, ConsistentRead=True)["Item"]
    assert after == ended[0]
    assert typed(store.load_run_state("run-1")) == typed(_stored(
        Status.ABORTED, _job("a", Status.RUNNING, claimed_at="2026-08-13T01:02:03Z"), _job("b", Status.PENDING), hwm=1,
        claim_count=1)), "前提：job 仍未结束"


# ---------- 真 DDB 复验（integration 标记，默认 deselect；需真表 + 真凭证）----------
# moto 的条件表达式是模拟实现——认领的排他性与 job 级单调条件写是**机制三/四的承重面**（ADR 0034），
# 绿≠对：这两条在真 DDB 上复验同一语义，只挑「moto 失真就会静默放过」的那两个断言，不复刻全部对拍。
# 运行：`uv run pytest core/tests -m integration`（真表/真桶名经 AWS_DDB_TABLE / AWS_S3_BUCKET 传，见 tests/README.md）。

_real_counter = itertools.count(1)  # 单进程内递增，给真表上的 run_id 去重（无随机源）


def _real_store(real_aws):
    from gherkai_core.adapters.run_store.ddb import DynamoDBRunStore
    return DynamoDBRunStore(real_aws["ddb"].Table(real_aws["table_name"]), jobs_objects=jobs_objects_for(real_aws))


def _real_run_id(real_aws, tag: str) -> str:
    """真表上本次运行专属的 run_id，并登记自清理（多次执行不撞名、不留垃圾）。"""
    rid = f"it-cw-{tag}-{next(_real_counter)}"
    real_aws["cleanup_run_id"](rid)
    return rid


@pytest.mark.integration
def test_claim_is_exclusive_on_real_ddb(real_aws):
    """真 DDB 的机制四 CAS：两个推进器认领同一个 pending job，**恰一个**成功（另一个见条件失败）。

    两个 store 实例对应两个推进器各持自己的表句柄（对位云端多次调用重叠推进同一 run）。
    赢家是谁不重要、「只有一个」才是承重的：若真 DDB 的条件写放过第二次，就会重复 RunTask、同一 scope 执行两遍。
    """
    rid = _real_run_id(real_aws, "claim")
    store_a, store_b = _real_store(real_aws), _real_store(real_aws)
    meta = _meta(rid)
    store_a.create_run(meta, _initial(meta))

    claims = [store_a.try_claim_job(rid, "a"), store_b.try_claim_job(rid, "a")]
    assert claims.count(True) == 1, f"CAS 不排他：{claims}"
    state = store_a.load_run_state(rid)
    assert state.jobs["a"].status == Status.RUNNING
    assert state.jobs["b"].status == Status.PENDING  # 另一个 job 不受污染


@pytest.mark.integration
def test_stale_projection_never_regresses_terminal_job_on_real_ddb(real_aws):
    """真 DDB 的机制三②：终态写记下的 job 终态不被 stale 投影改回 running，两道闸各验一遍。

    - 同 HWM（task_exited 无数值 seq，两投影 HWM 相等）：run 级 HWM 闸挡不住，靠 job 级单调条件写挡；
    - 更小 HWM：run 级 HWM 闸直接挡下整次投影（返回 False）。
    改回的后果是永久错态（run 为终态而 job 一直 running），故这两道闸的真 DDB 行为必须实证、不能只信 moto。
    """
    from gherkai_core.run_status import CommitOutcome

    rid = _real_run_id(real_aws, "stale")
    store = _real_store(real_aws)
    meta = _meta(rid)
    store.create_run(meta, _initial(meta, hwm=0))

    fresh = RunState(run_id=rid, status=Status.RUNNING,
                     jobs={"a": JobState("a", Status.RUNNING), "b": JobState("b", Status.RUNNING)},
                     high_water_mark=3)
    assert store.project_state(rid, fresh) is True
    assert store.commit_job_states(rid, [JobState("a", Status.PASSED)], ended_at="t1") is CommitOutcome.OPEN

    same_hwm = RunState(run_id=rid, status=Status.RUNNING,
                        jobs={"a": JobState("a", Status.RUNNING), "b": JobState("b", Status.RUNNING)},
                        high_water_mark=3)
    store.project_state(rid, same_hwm)  # 整体返回值不限（HWM 相等本就允许写）——看的是终态有没有被刷回
    assert store.load_run_state(rid).jobs["a"].status == Status.PASSED

    older = RunState(run_id=rid, status=Status.RUNNING,
                     jobs={"a": JobState("a", Status.RUNNING), "b": JobState("b", Status.PENDING)},
                     high_water_mark=2)
    assert store.project_state(rid, older) is False  # 更小 HWM：整次投影被挡
    got = store.load_run_state(rid)
    assert got.jobs["a"].status == Status.PASSED and got.high_water_mark == 3


def test_finalized_run_keeps_message_against_later_projection_and_claim(run_store):
    """run 级消息的边界护栏：处置的结束写带着原因结束的 run，再来更高 HWM 的投影被挡（运行态整份不变，含 status、ended_at、message）；
    之后的认领同样被挡，不抹掉消息（local 的读改写与 DDB 的逐属性 SET 对拍）。"""
    from gherkai_core.run_status import RUN_ENDINGS

    ending = RUN_ENDINGS["settle-past-deadline"]
    meta = _meta()
    run_store.create_run(meta, _initial(meta, hwm=0))
    assert run_store.end_run("run-1", ending, ended_at="t1") is True
    ended = _stored(Status.ABORTED, _job("a", Status.SKIPPED, message=_PAST_DEADLINE["skipped"]),
                    _job("b", Status.SKIPPED, message=_PAST_DEADLINE["skipped"]), hwm=0, ended_at="t1", message=_PAST_DEADLINE["run"])
    assert typed(run_store.load_run_state("run-1")) == typed(ended)
    later = RunState(run_id="run-1", status=Status.RUNNING,
                     jobs={"a": JobState("a", Status.RUNNING), "b": JobState("b", Status.PENDING)}, high_water_mark=5)
    assert run_store.project_state("run-1", later) is False
    assert typed(run_store.load_run_state("run-1")) == typed(ended)
    assert run_store.try_claim_job("run-1", "a", claimed_at="c1") is False
    assert typed(run_store.load_run_state("run-1")) == typed(ended)


# ---------- 建 run 只在 run 不存在时成立（ADR 0054 决策五）----------

def test_create_run_on_an_existing_run_fails_and_changes_nothing(run_store, tmp_path):
    """对已有的 run 再建抛 `RunAlreadyExists`（调用方据此判断「run 已存在」，它是 FileExistsError 的子类）：definition 与运行态
    都不变——不论再建时给的 definition、初始运行态是否不同，也不论这个 run 已推进到哪一步（这里已认领、已由结束写结束）。没有
    整份重写运行态的入口，终态不会被一次建 run 改回 pending。本机的报告目录之下整份不变：再建时的暂存目录不留下（云端一侧不往这个
    目录写，它始终是空的）。"""
    from gherkai_core.errors import RunAlreadyExists
    from gherkai_core.run_status import RUN_ENDINGS

    meta = _meta()
    run_store.create_run(meta, _initial(meta))
    assert run_store.try_claim_job("run-1", "a", claimed_at="2026-08-13T01:02:03Z") is True
    assert run_store.end_run("run-1", RUN_ENDINGS["settle-advancer-exited"], ended_at="t1") is True
    ended = RunState(
        run_id="run-1", status=Status.ABORTED,
        jobs={"a": JobState(scope_id="a", status=Status.ABORTED, session_id=None, claimed_at="2026-08-13T01:02:03Z", result_id=None,
                            message=_EXITED["aborted"]),
              "b": JobState(scope_id="b", status=Status.SKIPPED, session_id=None, claimed_at=None, result_id=None,
                            message=_EXITED["skipped"])},
        started_at="2026-07-19T00:00:00Z", ended_at="t1", high_water_mark=None, message=_EXITED["run"], claim_count=1)
    assert (typed(run_store.load_run_meta("run-1")), typed(run_store.load_run_state("run-1"))) == (typed(meta), typed(ended))
    files = tree(tmp_path)

    other = _meta("run-1", "x")
    got = outcome(run_store.create_run, other, _initial(other))
    assert (got, got.error.run_id) == (Raised(RunAlreadyExists, "run run-1 已存在，不重新建立"), "run-1")
    assert RunAlreadyExists.__mro__ == (RunAlreadyExists, FileExistsError, OSError, Exception, BaseException, object)
    assert (typed(run_store.load_run_meta("run-1")), typed(run_store.load_run_state("run-1"))) == (typed(meta), typed(ended))
    assert tree(tmp_path) == files


# ---------- 认领计数（ADR 0034 机制三「run 级状态只进不退」条①：只作诊断，不作任何写的条件）----------

def test_claim_count_starts_at_zero_and_counts_successful_claims_only(run_store):
    """建 run 时为 0；每次认领成功加一；三种认领失败（已非 pending、job 不存在、run 已结束）都不改它
    （ADR 0034 机制三「run 级状态只进不退」条①）。"""
    from gherkai_core.run_status import RUN_ENDINGS

    meta = _meta("run-1", "a", "b", "c")
    run_store.create_run(meta, _initial(meta))
    assert typed(run_store.load_run_state("run-1")) == typed(
        _stored(Status.PENDING, _job("a", Status.PENDING), _job("b", Status.PENDING), _job("c", Status.PENDING)))
    assert run_store.try_claim_job("run-1", "a") is True
    assert run_store.try_claim_job("run-1", "b") is True
    two_claims = _stored(Status.RUNNING, _job("a", Status.RUNNING), _job("b", Status.RUNNING), _job("c", Status.PENDING), claim_count=2)
    assert typed(run_store.load_run_state("run-1")) == typed(two_claims)
    assert run_store.try_claim_job("run-1", "a") is False  # 已非 pending
    assert run_store.try_claim_job("run-1", "ghost") is False  # 不在 definition 里
    assert typed(run_store.load_run_state("run-1")) == typed(two_claims)
    assert run_store.end_run("run-1", RUN_ENDINGS["settle-advancer-exited"], ended_at="t1") is True
    assert run_store.try_claim_job("run-1", "c") is False  # run 已结束
    assert typed(run_store.load_run_state("run-1")) == typed(_stored(
        Status.ABORTED, _job("a", Status.ABORTED, message=_EXITED["aborted"]), _job("b", Status.ABORTED, message=_EXITED["aborted"]),
        _job("c", Status.SKIPPED, message=_EXITED["skipped"]), ended_at="t1", message=_EXITED["run"], claim_count=2))


def test_claim_count_is_left_alone_by_the_other_write_entries(run_store):
    """执行中的写、终态写、投影写（传入的运行态带着别的计数）与结束写都不改认领计数：它只由认领写。"""
    meta = _meta()
    run_store.create_run(meta, _initial(meta, hwm=0))
    from gherkai_core.run_status import RUN_ENDINGS, CommitOutcome

    assert run_store.try_claim_job("run-1", "a") is True
    assert run_store.update_job_state("run-1", JobState("a", Status.RUNNING, session_id="sess-a")) is True
    assert run_store.commit_job_states("run-1", [JobState("b", Status.PASSED)], ended_at="t0") is CommitOutcome.OPEN
    carried = RunState(run_id="run-1", status=Status.RUNNING, high_water_mark=3, claim_count=99,
                       jobs={"a": JobState("a", Status.PASSED), "b": JobState("b", Status.PASSED)})
    assert run_store.project_state("run-1", carried) is True
    assert typed(run_store.load_run_state("run-1")) == typed(
        _stored(Status.RUNNING, _job("a", Status.RUNNING, session_id="sess-a"), _job("b", Status.PASSED), hwm=3, claim_count=1))
    assert run_store.commit_job_states("run-1", [JobState("a", Status.PASSED)], ended_at="t1") is CommitOutcome.ENDED_RUN
    assert typed(run_store.load_run_state("run-1")) == typed(_stored(
        Status.PASSED, _job("a", Status.PASSED, session_id="sess-a"), _job("b", Status.PASSED), hwm=3, ended_at="t1", claim_count=1))

    meta2 = _meta("run-2")
    run_store.create_run(meta2, _initial(meta2, hwm=0))
    assert run_store.try_claim_job("run-2", "a") is True
    assert run_store.end_run("run-2", RUN_ENDINGS["settle-advancer-exited"], ended_at="t1") is True
    assert typed(run_store.load_run_state("run-2")) == typed(_stored(
        Status.ABORTED, _job("a", Status.ABORTED, message=_EXITED["aborted"]), _job("b", Status.SKIPPED, message=_EXITED["skipped"]),
        hwm=0, ended_at="t1", message=_EXITED["run"], claim_count=1, run_id="run-2"))


@pytest.fixture
def raw_run_store(request, tmp_path, aws, lock_holder):
    """对拍用的 adapter，连同改写库中原始记录的两个手段（写顶层键、删掉认领计数），两端各一套。

    产出 (store, set_extra(run_id, key, value), get_extra(run_id, key), drop_claim_count(run_id))。本机直接改 run_state.json 的
    顶层键，云端直接改 STATE item 的顶层属性：附加键只能这样造（模型里没有它），缺认领计数的记录同样只能这样造（写端恒写）。
    set_extra 也能改写模型里的顶层键，用来造出经端口写不出的记录形态（run 已结束而 job 仍 pending）。
    """
    import json

    if request.param == "local":
        from gherkai_core.adapters.run_store.local import LocalRunStore

        def path(run_id):
            return tmp_path / run_id / "run_state.json"

        def record(run_id):
            return json_doc(path(run_id).read_bytes().decode("utf-8"), end="").value

        def edit(run_id, change):
            d = record(run_id)
            change(d)
            path(run_id).write_text(json.dumps(d), encoding="utf-8")

        return (LocalRunStore(tmp_path, lock_holder=lock_holder),
                lambda run_id, key, value: edit(run_id, lambda d: d.__setitem__(key, value)),
                lambda run_id, key: record(run_id).get(key),
                lambda run_id: edit(run_id, lambda d: d.pop("claim_count")))
    from gherkai_core.adapters.run_store.ddb import DynamoDBRunStore

    table = aws["ddb"].Table(aws["table_name"])

    def key_of(run_id):
        return {"run_id": run_id, "item_type": "STATE"}

    return (DynamoDBRunStore(table, jobs_objects=jobs_objects_for(aws)),
            lambda run_id, key, value: table.update_item(Key=key_of(run_id), UpdateExpression="SET #k = :v",
                                                         ExpressionAttributeNames={"#k": key},
                                                         ExpressionAttributeValues={":v": value}),
            lambda run_id, key: table.get_item(Key=key_of(run_id), ConsistentRead=True)["Item"].get(key),
            lambda run_id: table.update_item(Key=key_of(run_id), UpdateExpression="REMOVE claim_count"))


_both = pytest.mark.parametrize("raw_run_store", ["local", "ddb"], indirect=True)


@_both
def test_missing_claim_count_reads_as_zero_and_claims_count_from_it(raw_run_store):
    """缺认领计数的记录读作 0，认领从 0 起算得 1（两端同一口径）。"""
    store, _set, get_extra, drop_claim_count = raw_run_store
    meta = _meta()
    store.create_run(meta, _initial(meta))
    assert get_extra("run-1", "claim_count") == 0, "前提：写端恒写认领计数"
    drop_claim_count("run-1")
    assert get_extra("run-1", "claim_count") is None
    assert typed(store.load_run_state("run-1")) == typed(_created())
    assert store.try_claim_job("run-1", "a") is True
    assert typed(store.load_run_state("run-1")) == typed(_claimed_a(None))


# ---------- 只剩「run 未结束」一项条件挡下的写 ----------

@_both
def test_writes_rejected_by_the_ended_run_alone(raw_run_store):
    """run 级已是终态而 b 仍 pending 的记录（经端口写不出：结束写总会结束未结束的 job，这里直接改库造出）：认领 b、给 b 的执行中写与
    把 b 写成 running 的投影都写不成，运行态整份不变，认领与执行中写返回 False（ADR 0034 机制三「run 级状态只进不退」条①③，ADR 0054
    决策五）。job 级的条件此时都成立，挡下这三次写的只有 run 级那一项。"""
    store, set_extra, _get, _drop = raw_run_store
    meta = _meta()
    store.create_run(meta, _initial(meta, hwm=0))
    set_extra("run-1", "status", Status.ERROR.value)
    forged = _stored(Status.ERROR, _job("a", Status.PENDING), _job("b", Status.PENDING), hwm=0)
    assert typed(store.load_run_state("run-1")) == typed(forged), "前提：run 已结束而 job 仍 pending"
    assert store.try_claim_job("run-1", "b", claimed_at="2026-08-13T03:00:00Z") is False
    assert store.update_job_state("run-1", JobState("b", Status.RUNNING, session_id="late")) is False
    projected = RunState(run_id="run-1", status=Status.RUNNING, high_water_mark=1,
                         jobs={"a": JobState("a", Status.PENDING), "b": JobState("b", Status.RUNNING, session_id="late")})
    assert store.project_state("run-1", projected) is False
    assert typed(store.load_run_state("run-1")) == typed(forged)


# ---------- 顶层附加键整体保留（ADR 0030 决定四「改写运行态时原样保留不认识的部分」条）----------

_LAUNCHER = {"pid_namespace": "ns-1", "pid": 4242, "start_time": "123456", "host": "dev-box"}


def _job_write(store):
    assert store.update_job_state("run-1", JobState("a", Status.RUNNING, session_id="sess-a")) is True


def _claim(store):
    assert store.try_claim_job("run-1", "a", claimed_at="2026-08-13T01:02:03Z") is True


def _project(store):
    projected = RunState(run_id="run-1", status=Status.RUNNING, high_water_mark=2,
                         jobs={"a": JobState("a", Status.RUNNING, session_id="sess-a"), "b": JobState("b", Status.PENDING)})
    assert store.project_state("run-1", projected) is True


def _commit(store):
    from gherkai_core.run_status import CommitOutcome
    assert store.try_claim_job("run-1", "a", claimed_at="2026-08-13T01:02:03Z") is True
    assert store.commit_job_states("run-1", [JobState("a", Status.PASSED, claimed_at="2026-08-13T01:02:03Z")],
                                   ended_at="t1") is CommitOutcome.OPEN


def _end(store):
    from gherkai_core.run_status import RUN_ENDINGS
    assert store.end_run("run-1", RUN_ENDINGS["settle-advancer-exited"], ended_at="t1") is True


_WRITES = [_job_write, _claim, _project, _commit, _end]
_WRITE_IDS = ["update_job_state", "try_claim_job", "project_state", "commit_job_states", "end_run"]
# 期望：上面各写入口在 `create_run(meta, _initial(meta, hwm=0))` 刚建出的 run 上写成之后读回的运行态
_AFTER_WRITE = {
    _job_write: _stored(Status.RUNNING, _job("a", Status.RUNNING, session_id="sess-a"), _job("b", Status.PENDING), hwm=0),
    _claim: _claimed_a("2026-08-13T01:02:03Z", hwm=0),
    _project: _stored(Status.RUNNING, _job("a", Status.RUNNING, session_id="sess-a"), _job("b", Status.PENDING), hwm=2),
    _commit: _stored(Status.RUNNING, _job("a", Status.PASSED, claimed_at="2026-08-13T01:02:03Z"), _job("b", Status.PENDING), hwm=0,
                     claim_count=1),
    _end: _stored(Status.ABORTED, _job("a", Status.SKIPPED, message=_EXITED["skipped"]),
                  _job("b", Status.SKIPPED, message=_EXITED["skipped"]), hwm=0, ended_at="t1", message=_EXITED["run"]),
}


@_both
@pytest.mark.parametrize("write", _WRITES, ids=_WRITE_IDS)
def test_each_write_entry_keeps_top_level_extras(raw_run_store, write):
    """运行态记录顶层不属于 RunState 模型的键（这里是一个发起进程标识形态的对象与后台执行标记）经每个写入口原样保留：
    本机在锁内读到的文件里整体带回，云端 update_item 本来就不碰未提及的属性。每个写入口都确认写成（读回的运行态整份是这次写之后的
    样子），免得保留是因为没写。"""
    store, set_extra, get_extra, _drop = raw_run_store
    meta = _meta()
    store.create_run(meta, _initial(meta, hwm=0))
    set_extra("run-1", "launcher", _LAUNCHER)
    set_extra("run-1", "detached", True)
    write(store)
    assert get_extra("run-1", "launcher") == _LAUNCHER
    assert get_extra("run-1", "detached") is True
    got = store.load_run_state("run-1")
    assert typed(got) == typed(_AFTER_WRITE[write])
    assert not hasattr(got, "launcher")  # 附加键不进模型：整份相等只比模型的字段，照不出以属性带上的附加键


# ---------- job 条目一级不认识的键（ADR 0030 决定四「改写运行态时原样保留不认识的部分」条）----------

@pytest.fixture
def job_entry_store(request, tmp_path, aws, lock_holder):
    """对拍用的 adapter，连同直接改写、读取库中某个 job 条目的两个手段，两端各一套。

    产出 (store, set_entry_key(run_id, scope_id, key, value), entry(run_id, scope_id) -> dict)。本机改 run_state.json 里 scope_id
    对应的那一项，云端改 STATE item 的 jobs Map 里那一个条目：别的写方写下、本版本不认识的键只能这样造。entry 返回原始的条目（本机
    去掉 scope_id 一项，与云端以 scope_id 为 Map 键的条目形态相同）。"""
    import json

    if request.param == "local":
        from gherkai_core.adapters.run_store.local import LocalRunStore

        def path(run_id):
            return tmp_path / run_id / "run_state.json"

        def record(run_id):
            return json_doc(path(run_id).read_bytes().decode("utf-8"), end="").value

        def set_entry_key(run_id, scope_id, key, value):
            d = record(run_id)
            next(e for e in d["jobs"] if e["scope_id"] == scope_id)[key] = value
            path(run_id).write_text(json.dumps(d), encoding="utf-8")

        def entry(run_id, scope_id):
            d = record(run_id)
            found = next(e for e in d["jobs"] if e["scope_id"] == scope_id)
            return {k: v for k, v in found.items() if k != "scope_id"}

        return LocalRunStore(tmp_path, lock_holder=lock_holder), set_entry_key, entry
    from gherkai_core.adapters.run_store.ddb import DynamoDBRunStore

    table = aws["ddb"].Table(aws["table_name"])

    def key_of(run_id):
        return {"run_id": run_id, "item_type": "STATE"}

    def set_entry_key(run_id, scope_id, key, value):
        table.update_item(Key=key_of(run_id), UpdateExpression="SET jobs.#sid.#k = :v",
                          ExpressionAttributeNames={"#sid": scope_id, "#k": key}, ExpressionAttributeValues={":v": value})

    def entry(run_id, scope_id):
        return table.get_item(Key=key_of(run_id), ConsistentRead=True)["Item"]["jobs"][scope_id]

    return DynamoDBRunStore(table, jobs_objects=jobs_objects_for(aws)), set_entry_key, entry


_both_entries = pytest.mark.parametrize("job_entry_store", ["local", "ddb"], indirect=True)
_FUTURE = {"origin": "future-writer", "n": 3}  # 别的写方写下的一个嵌套值


@_both_entries
@pytest.mark.parametrize("write", _WRITES, ids=_WRITE_IDS)
def test_each_write_entry_keeps_job_entry_extras(job_entry_store, write):
    """job 条目里不属于模型的键经每个写入口原样保留（两个 adapter 对拍）：本机按 scope_id 把读到的条目里的附加键带回，云端的认领、投影
    与执行中的写逐属性写、不提及它们，终态写与结束写整体替换 jobs 时把它们并进要写下的条目。被写的 job（a）与没被写的 job（b）都保留，
    模型键取这次写算出的值。每个写入口都确认写成（读回的运行态整份是这次写之后的样子）。"""
    store, set_entry_key, entry = job_entry_store
    meta = _meta()
    store.create_run(meta, _initial(meta, hwm=0))
    for sid in ("a", "b"):
        set_entry_key("run-1", sid, "future_note", _FUTURE)
    write(store)
    for sid in ("a", "b"):
        assert entry("run-1", sid)["future_note"] == _FUTURE
    got = store.load_run_state("run-1")
    assert typed(got) == typed(_AFTER_WRITE[write])
    # 附加键不进模型：整份相等只比模型的字段，照不出以属性带上的附加键
    assert not hasattr(got.jobs["a"], "future_note") and not hasattr(got.jobs["b"], "future_note")


@pytest.mark.parametrize("job_entry_store, side", [("local", "local"), ("ddb", "ddb")], indirect=["job_entry_store"],
                         ids=["local", "ddb"])
def test_whole_jobs_writes_do_not_write_back_a_model_key_the_new_state_omits(job_entry_store, side):
    """终态写与结束写整体替换 jobs 时只并入不认识的键，模型里的键不从读到的值并入（ADR 0030 决定四同一条）：这次算出的条目里省去的
    模型键，写下之后也不在。a 的条目里有一个本不该在执行中的 job 上出现的点名标识，终态写没有给出标识，写下之后 a 没有 result_id；
    b 的条目里认领时刻是空值，结束写算出的条目省去它，写下之后 b 没有这个键。两条目里不认识的键都在。"""
    from decimal import Decimal

    from gherkai_core.run_status import RUN_ENDINGS, CommitOutcome

    store, set_entry_key, entry = job_entry_store
    meta = _meta()
    store.create_run(meta, _initial(meta, hwm=0))
    assert store.try_claim_job("run-1", "a", claimed_at="2026-08-13T01:02:03Z") is True
    set_entry_key("run-1", "a", "result_id", "stale-id")
    set_entry_key("run-1", "a", "future_note", _FUTURE)
    set_entry_key("run-1", "b", "claimed_at", None)
    set_entry_key("run-1", "b", "future_note", _FUTURE)
    # 期望：库中的原始条目。形态随存放处：本机写出值为空的 session_id，云端不写值为空的属性、数读回是 Decimal
    future = {"local": _FUTURE, "ddb": {"origin": "future-writer", "n": Decimal("3")}}[side]
    a_passed = {"local": {"future_note": future, "status": "passed", "session_id": None, "claimed_at": "2026-08-13T01:02:03Z"},
                "ddb": {"future_note": future, "status": "passed", "claimed_at": "2026-08-13T01:02:03Z"}}[side]
    b_skipped = {"local": {"future_note": future, "status": "skipped", "session_id": None, "message": _EXITED["skipped"]},
                 "ddb": {"future_note": future, "status": "skipped", "message": _EXITED["skipped"]}}[side]

    assert store.commit_job_states("run-1", [JobState("a", Status.PASSED)], ended_at="t1") is CommitOutcome.OPEN
    assert typed(entry("run-1", "a")) == a_passed

    assert store.end_run("run-1", RUN_ENDINGS["settle-advancer-exited"], ended_at="t2") is True
    assert (typed(entry("run-1", "a")), typed(entry("run-1", "b"))) == (a_passed, b_skipped)
