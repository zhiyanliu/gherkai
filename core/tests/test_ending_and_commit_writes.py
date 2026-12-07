"""RunStore 上 run 状态只由 job 终态算出的两个写入口（ADR 0031 决定三、ADR 0030 决定四）：结束写 `end_run` 与带结果的 job 终态写
`commit_job_states`。

本机（fcntl 文件锁内读改写）与云端（moto）运行同一批断言，保两个 adapter 的语义一致。覆盖：
- 结束写：run 未结束时 pending 记 skipped、running 记 aborted，各带说明表里的一句，会话与认领时刻保留，已是终态的 job 不变；run 状态
  按取法成为终态，run 级说明与结束时刻同一次写下；不结束执行中 job 的来路（说明表里 aborted 一格不出现）在有 running 的 job 时不写；
  run 已结束、记录不存在时返回 False、不改任何东西；同一个 run 两次结束写只有第一次写成。结束写的 error 变体只在 DDB adapter 上、不参与
  对拍（ADR 0030 决定四「error 变体是另一个写入口」条），见 test_ddb_error_ending.py。
- 终态写：三种返回值各自的情形，一次写记多个 job，已是终态的 job 不被改写，run 已结束时写不成、运行态不变，使 run 成为终态的那次写
  带上结束时刻，参数不合要求时不写；给出的 job 与库中的条目按字段合并（会话、认领时刻、job 级说明各自的规则）。
- 执行中的写（update_job_state）整项替换条目里属于模型的键：给出的 job 态里没有值的键写下之后也没有值（云端逐属性写、删去这些键）。
- 终态只写一次：执行中的写（update_job_state）不改写已结束的 job，run 未结束与已由结束写结束两种情形都是；投影不改写终态写与结束写
  记下的终态，云端在投影的标量一步与逐 job 写之间落下结束写时同样如此。执行中的写也不臆造运行态里没有的 job。
- 没有记录的执行在内存里算出的运行态（`run_status.state_without_record`）与两个写入口按同一组执行事实写下的记录相同。
- 先后：在调用方读运行态与它的写之间插入另一方的写（认领、执行中的写、投影、处置的结束写、另一方的终态写），按固定次序构造，不靠
  线程竞争。
- job 级说明：投影与认领保留库中的说明。
- 点名的标识（ADR 0030 决定三「点名」条）：终态写取给出的标识；同一个 job 的第二次终态写不改写第一次的点名；之后的终态写与结束写
  整体替换 jobs（云端）或整份写回（本机）时，先前点名的各 job 标识仍在，由结束写结束的 job 没有标识。
本机建 run 之后的写入口在同一把文件锁内互斥的结论靠真实进程核对，见 test_local_run_store_lock.py；这里的两个写入口与建 run 之后的
其余写入口共用同一个锁内读改写的路径。云端的写入序号、插在 adapter 自己的读与写之间的写、写入次数与重读的次数上限见 test_ddb_write_seq.py。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

from gherkai_core.model import Job, JobResult, JobState, RunMeta, RunState, Scenario, Status, Step
from gherkai_core.run_status import RUN_ENDINGS, CommitOutcome, state_without_record
from gherkai_core.wire import WORKER_PROTOCOL_VERSION
from tests.conftest import jobs_objects_for

# 整份出口的共用辅助在 cli/tests（与 _doc_rules.py 同样经 sys.path 复用）
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli" / "tests"))
from _exits import Raised, outcome, typed  # noqa: E402

_T0 = "2026-11-19T00:00:00Z"
_CLAIMED = "2026-11-19T00:01:00Z"
_ENDED = "2026-11-19T02:00:00Z"

# 说明表各行写下的三句：run 级说明、pending 的 job 记 skipped 时的说明、running 的 job 记 aborted 时的说明（不结束执行中 job 的
# 来路没有第三句）
_SAID = {
    "deadline": ("已超过允许运行的时间", "这个 run 已超过允许运行的时间，job 没有启动", None),
    "fail-fast": ("有 job 出错，余下的 job 不再启动（fail-fast）", "fail-fast：其他 job 出错，本 job 没有启动", None),
    "interrupt": ("收到中断信号，余下的 job 不再启动", "收到中断信号，本 job 没有启动", None),
    "settle-advancer-exited": ("执行这个 run 的 gherkai 进程已退出（已记为已结束）",
                               "执行这个 run 的 gherkai 进程已退出，job 没有启动（已记为已结束）",
                               "执行这个 run 的 gherkai 进程已退出，job 没有结果（已记为已结束）"),
    "settle-past-deadline": ("已超过允许运行的时间（已记为已结束）", "这个 run 已超过允许运行的时间，job 没有启动（已记为已结束）",
                             "这个 run 已超过允许运行的时间，job 没有结果（已记为已结束）"),
}


def _unclaimed(scope_id: str, status: Status = Status.PENDING, *, message: str | None = None) -> JobState:
    """期望里没有认领过的 job 的条目：给出的状态与说明，没有会话、认领时刻与标识。"""
    return JobState(scope_id=scope_id, status=status, session_id=None, claimed_at=None, result_id=None, message=message)


def _claimed(scope_id: str, status: Status = Status.RUNNING, *, session: str | None = None, result_id: str | None = None,
             message: str | None = None) -> JobState:
    """期望里认领过的 job 的条目（认领时刻是 `_CLAIMED`）：给出的状态、会话、标识与说明，各项都写明。"""
    return JobState(scope_id=scope_id, status=status, session_id=session, claimed_at=_CLAIMED, result_id=result_id, message=message)


def _meta(run_id: str, scope_ids: tuple[str, ...]) -> RunMeta:
    jobs = tuple(
        Job(scope_id=s, scope_name=s, engine="novaact", timeout_s=300.0,
            scenarios=(Scenario(id=f"{s}:1", name="s", steps=(Step(index=0, keyword="Given", text="x"),)),))
        for s in scope_ids)
    return RunMeta(run_id=run_id, created_at=_T0, jobs=jobs, deadline_at="2026-11-19T01:00:00+00:00",
                   worker_protocol_version=WORKER_PROTOCOL_VERSION)


def _create(store, scope_ids=("a", "b", "c"), *, run_id="run-1", hwm=None, messages=None) -> None:
    """建一个全 pending 的 run。messages 给出时，对应的 job 在初始运行态里就带 job 级说明（只为核对别的写保留它）。"""
    messages = messages or {}
    meta = _meta(run_id, scope_ids)
    store.create_run(meta, RunState(
        run_id=run_id, status=Status.PENDING, started_at=_T0, high_water_mark=hwm,
        jobs={s: JobState(s, Status.PENDING, message=messages.get(s)) for s in scope_ids}))


def _claim(store, scope_id, *, session=None, run_id="run-1") -> None:
    """认领一个 job（带认领时刻）；给出 session 时再以执行中的写带上会话。"""
    assert store.try_claim_job(run_id, scope_id, claimed_at=_CLAIMED) is True
    if session is not None:
        store.update_job_state(run_id, JobState(scope_id, Status.RUNNING, session_id=session, claimed_at=_CLAIMED))


def _done(scope_id, status, *, session=None, result_id=None) -> JobState:
    """由执行结果结束的 job 的终态（调用方带上会话与认领时刻；给出 result_id 时点名那一份明细）。"""
    return JobState(scope_id=scope_id, status=status, session_id=session, claimed_at=_CLAIMED, result_id=result_id, message=None)


@pytest.fixture(params=["local", "ddb"])
def run_store(request, tmp_path, lock_holder):
    """两个 adapter 各来一遍（对拍）。本机用 tmp_path；云端用 moto 建好的表。"""
    if request.param == "local":
        from gherkai_core.adapters.run_store.local import LocalRunStore
        return LocalRunStore(tmp_path, lock_holder=lock_holder)
    return request.getfixturevalue("ddb_run_store")


# ---------- 结束写 end_run ----------

# 刚建好、a 与 b 都没有启动的 run（`_create(store, ("a", "b"))`）
_ALL_PENDING = RunState(run_id="run-1", status=Status.PENDING, jobs={"a": _unclaimed("a"), "b": _unclaimed("b")}, started_at=_T0,
                        ended_at=None, high_water_mark=None, message=None, claim_count=0)


def test_end_run_marks_pending_skipped_running_aborted_and_leaves_terminal_jobs(run_store):
    """处置（锁拿到了）的结束写：pending 记 skipped、running 记 aborted，各带这一行的说明，会话与认领时刻保留；已是终态的 job 原样；
    run 状态按取法（passed、skipped、aborted 并存）为 aborted，run 级说明与结束时刻同一次写下；认领计数、HWM 与开始时刻不变。"""
    _create(run_store, hwm=3)
    _claim(run_store, "b", session="sess-b")
    _claim(run_store, "c", session="sess-c")
    assert run_store.commit_job_states("run-1", [_done("c", Status.PASSED, session="sess-c")],
                                       ended_at="never") is CommitOutcome.OPEN
    passed_c = _claimed("c", Status.PASSED, session="sess-c")
    assert typed(run_store.load_run_state("run-1")) == RunState(
        run_id="run-1", status=Status.RUNNING, jobs={"a": _unclaimed("a"), "b": _claimed("b", session="sess-b"), "c": passed_c},
        started_at=_T0, ended_at=None, high_water_mark=3, message=None, claim_count=2)

    assert run_store.end_run("run-1", RUN_ENDINGS["settle-advancer-exited"], ended_at=_ENDED) is True

    run_message, skipped, aborted = _SAID["settle-advancer-exited"]
    assert typed(run_store.load_run_state("run-1")) == RunState(
        run_id="run-1", status=Status.ABORTED,
        jobs={"a": _unclaimed("a", Status.SKIPPED, message=skipped), "b": _claimed("b", Status.ABORTED, session="sess-b", message=aborted),
              "c": passed_c},
        started_at=_T0, ended_at=_ENDED, high_water_mark=3, message=run_message, claim_count=2)


@pytest.mark.parametrize("route, setup, expected_jobs, expected_run, claim_count", [
    # 执行方自己到期：全部没有启动
    ("deadline", {}, {"a": _unclaimed("a", Status.SKIPPED, message=_SAID["deadline"][1]),
                      "b": _unclaimed("b", Status.SKIPPED, message=_SAID["deadline"][1])}, Status.ABORTED, 0),
    # fail-fast：一个 job 出错，余下没有启动，run 是 error 而不是 aborted
    ("fail-fast", {"a": Status.ERROR}, {"a": _claimed("a", Status.ERROR),
                                        "b": _unclaimed("b", Status.SKIPPED, message=_SAID["fail-fast"][1])}, Status.ERROR, 1),
    # 使用方中断：已执行的 job 通过，余下没有启动，run 没有执行完
    ("interrupt", {"a": Status.PASSED}, {"a": _claimed("a", Status.PASSED),
                                         "b": _unclaimed("b", Status.SKIPPED, message=_SAID["interrupt"][1])}, Status.ABORTED, 1),
    # 处置（已过期限加 300 秒）：一个 job 断言没过，一个已认领而没有结果
    ("settle-past-deadline", {"a": Status.FAILED, "b": Status.RUNNING},
     {"a": _claimed("a", Status.FAILED), "b": _claimed("b", Status.ABORTED, message=_SAID["settle-past-deadline"][2])}, Status.FAILED, 2),
])
def test_end_run_takes_the_run_status_from_the_job_statuses(run_store, route, setup, expected_jobs, expected_run, claim_count):
    """各条来路的结束写之后，未结束的 job 按运行态里的状态记成终态，run 状态由各 job 的终态按取法算出，run 级说明取这一行。"""
    _create(run_store, ("a", "b"))
    for sid, status in setup.items():
        _claim(run_store, sid)
        if status != Status.RUNNING:
            assert run_store.commit_job_states("run-1", [_done(sid, status)], ended_at="never") is CommitOutcome.OPEN

    assert run_store.end_run("run-1", RUN_ENDINGS[route], ended_at=_ENDED) is True

    assert typed(run_store.load_run_state("run-1")) == RunState(
        run_id="run-1", status=expected_run, jobs=expected_jobs, started_at=_T0, ended_at=_ENDED, high_water_mark=None,
        message=_SAID[route][0], claim_count=claim_count)


@pytest.mark.parametrize("route", ["deadline", "fail-fast", "interrupt"])
def test_end_run_of_a_route_that_does_not_end_running_jobs_leaves_a_run_with_a_running_job(run_store, route):
    """不结束执行中 job 的来路（ends_running_jobs 为 False）：运行态里有 running 的 job 时结束写不成立，返回 False，运行态整份不变。"""
    _create(run_store)
    _claim(run_store, "a")
    state = RunState(run_id="run-1", status=Status.RUNNING, jobs={"a": _claimed("a"), "b": _unclaimed("b"), "c": _unclaimed("c")},
                     started_at=_T0, ended_at=None, high_water_mark=None, message=None, claim_count=1)
    assert typed(run_store.load_run_state("run-1")) == state

    assert run_store.end_run("run-1", RUN_ENDINGS[route], ended_at=_ENDED) is False
    assert typed(run_store.load_run_state("run-1")) == state


def test_end_run_on_an_ended_run_changes_nothing(run_store):
    """run 已结束（这里由最后一个 job 的终态写结束）时结束写返回 False，运行态整份不变。"""
    _create(run_store, ("a",))
    _claim(run_store, "a")
    assert run_store.commit_job_states("run-1", [_done("a", Status.PASSED)], ended_at=_ENDED) is CommitOutcome.ENDED_RUN
    state = RunState(run_id="run-1", status=Status.PASSED, jobs={"a": _claimed("a", Status.PASSED)}, started_at=_T0, ended_at=_ENDED,
                     high_water_mark=None, message=None, claim_count=1)
    assert typed(run_store.load_run_state("run-1")) == state

    assert run_store.end_run("run-1", RUN_ENDINGS["settle-past-deadline"], ended_at="later") is False
    assert typed(run_store.load_run_state("run-1")) == state


def test_end_run_without_a_record_returns_false(run_store):
    """run 的记录不存在时结束写返回 False，不建出记录。"""
    assert run_store.end_run("ghost", RUN_ENDINGS["deadline"], ended_at=_ENDED) is False
    assert run_store.load_run_state("ghost") is None


def test_only_the_first_of_two_end_runs_lands(run_store):
    """同一个 run 两次结束写（两个处置方，或处置与执行方自己到期）：第一次写成，第二次返回 False，记录是第一次写下的。"""
    _create(run_store)
    _claim(run_store, "a")
    assert run_store.end_run("run-1", RUN_ENDINGS["settle-advancer-exited"], ended_at=_ENDED) is True
    run_message, skipped, aborted = _SAID["settle-advancer-exited"]
    first = RunState(run_id="run-1", status=Status.ABORTED,
                     jobs={"a": _claimed("a", Status.ABORTED, message=aborted), "b": _unclaimed("b", Status.SKIPPED, message=skipped),
                           "c": _unclaimed("c", Status.SKIPPED, message=skipped)},
                     started_at=_T0, ended_at=_ENDED, high_water_mark=None, message=run_message, claim_count=1)
    assert typed(run_store.load_run_state("run-1")) == first

    assert run_store.end_run("run-1", RUN_ENDINGS["settle-past-deadline"], ended_at="later") is False
    assert typed(run_store.load_run_state("run-1")) == first


def test_end_run_by_deadline_does_not_overtake_a_claim_landing_after_the_read(run_store):
    """执行方读到运行态（没有执行中的 job、余下的都没有启动）之后另一方的认领落下：到期的结束写不成立、run 不结束，新认领的 job
    仍是 running；那个 job 记下终态之后再做结束写才写成，余下没有启动的记 skipped。"""
    _create(run_store, ("a", "b"))
    # 前提：读到的运行态里没有执行中的 job
    assert typed(run_store.load_run_state("run-1")) == _ALL_PENDING
    _claim(run_store, "b")  # 另一方的认领落在读之后

    assert run_store.end_run("run-1", RUN_ENDINGS["deadline"], ended_at=_ENDED) is False
    assert typed(run_store.load_run_state("run-1")) == RunState(
        run_id="run-1", status=Status.RUNNING, jobs={"a": _unclaimed("a"), "b": _claimed("b")}, started_at=_T0, ended_at=None,
        high_water_mark=None, message=None, claim_count=1)

    assert run_store.commit_job_states("run-1", [_done("b", Status.PASSED)], ended_at="never") is CommitOutcome.OPEN
    assert run_store.end_run("run-1", RUN_ENDINGS["deadline"], ended_at=_ENDED) is True
    run_message, skipped, _ = _SAID["deadline"]
    assert typed(run_store.load_run_state("run-1")) == RunState(
        run_id="run-1", status=Status.ABORTED, jobs={"a": _unclaimed("a", Status.SKIPPED, message=skipped), "b": _claimed("b", Status.PASSED)},
        started_at=_T0, ended_at=_ENDED, high_water_mark=None, message=run_message, claim_count=1)


def test_end_run_by_deadline_lands_when_a_claim_after_the_read_already_has_its_result(run_store):
    """执行方读到运行态（两个 job 都没有启动）之后，另一方认领 b、起 task 失败、以启动失败的补偿记下 b 的终态，然后执行方才做到期的
    结束写：结束写按写下时的运行态判断，这时没有 running 的 job，写成；a 记 skipped，b 保留它的 error、不带说明，run 随之为 error。
    「读之后出现了新的认领」本身不使结束写不成立，不成立的只是写下时仍有执行中 job 的情形。"""
    _create(run_store, ("a", "b"))
    # 前提：读到的运行态里没有执行中的 job
    assert typed(run_store.load_run_state("run-1")) == _ALL_PENDING
    _claim(run_store, "b")  # 另一方的认领与补偿写都落在读之后
    assert run_store.commit_job_states("run-1", [_done("b", Status.ERROR)], ended_at="never") is CommitOutcome.OPEN

    assert run_store.end_run("run-1", RUN_ENDINGS["deadline"], ended_at=_ENDED) is True

    run_message, skipped, _ = _SAID["deadline"]
    assert typed(run_store.load_run_state("run-1")) == RunState(
        run_id="run-1", status=Status.ERROR, jobs={"a": _unclaimed("a", Status.SKIPPED, message=skipped), "b": _claimed("b", Status.ERROR)},
        started_at=_T0, ended_at=_ENDED, high_water_mark=None, message=run_message, claim_count=1)


# ---------- 带结果的 job 终态写 commit_job_states ----------

# a 与 b 都已认领、都在执行中的 run
_BOTH_RUNNING = RunState(run_id="run-1", status=Status.RUNNING, jobs={"a": _claimed("a"), "b": _claimed("b")}, started_at=_T0,
                         ended_at=None, high_water_mark=None, message=None, claim_count=2)

def test_commit_returns_open_while_other_jobs_are_unfinished(run_store):
    """还有 job 未结束时终态写写成、返回 OPEN：job 记为给出的终态，run 状态按取法为 running，不写结束时刻。"""
    _create(run_store, ("a", "b"), hwm=2)
    _claim(run_store, "a", session="sess-a")
    _claim(run_store, "b")

    assert run_store.commit_job_states("run-1", [_done("a", Status.PASSED, session="sess-a")],
                                       ended_at=_ENDED) is CommitOutcome.OPEN

    assert typed(run_store.load_run_state("run-1")) == RunState(
        run_id="run-1", status=Status.RUNNING, jobs={"a": _claimed("a", Status.PASSED, session="sess-a"), "b": _claimed("b")},
        started_at=_T0, ended_at=None, high_water_mark=2, message=None, claim_count=2)


def test_commit_of_the_last_unfinished_job_ends_the_run_with_its_ended_at(run_store):
    """记下最后一个未结束 job 的终态写返回 ENDED_RUN：run 状态按取法成为终态，同一次写下调用方给的结束时刻；run 级说明不写。"""
    _create(run_store, ("a", "b"))
    _claim(run_store, "a")
    _claim(run_store, "b")
    assert run_store.commit_job_states("run-1", [_done("a", Status.PASSED)], ended_at="not-this") is CommitOutcome.OPEN

    assert run_store.commit_job_states("run-1", [_done("b", Status.FAILED)], ended_at=_ENDED) is CommitOutcome.ENDED_RUN

    assert typed(run_store.load_run_state("run-1")) == RunState(
        run_id="run-1", status=Status.FAILED, jobs={"a": _claimed("a", Status.PASSED), "b": _claimed("b", Status.FAILED)},
        started_at=_T0, ended_at=_ENDED, high_water_mark=None, message=None, claim_count=2)


def test_one_commit_records_several_jobs(run_store):
    """一次终态写记多个 job：没有记到的 job 仍未结束时为 OPEN；一次记下全部未结束的 job 时为 ENDED_RUN，run 状态按取法取 error。"""
    _create(run_store)
    for sid in ("a", "b", "c"):
        _claim(run_store, sid)
    assert run_store.commit_job_states("run-1", [_done("a", Status.PASSED), _done("b", Status.FAILED)],
                                       ended_at="not-this") is CommitOutcome.OPEN
    assert typed(run_store.load_run_state("run-1")) == RunState(
        run_id="run-1", status=Status.RUNNING,
        jobs={"a": _claimed("a", Status.PASSED), "b": _claimed("b", Status.FAILED), "c": _claimed("c")},
        started_at=_T0, ended_at=None, high_water_mark=None, message=None, claim_count=3)

    _create(run_store, ("x", "y"), run_id="run-2")
    _claim(run_store, "x", run_id="run-2")
    _claim(run_store, "y", run_id="run-2")
    assert run_store.commit_job_states("run-2", [_done("x", Status.ERROR), _done("y", Status.PASSED)],
                                       ended_at=_ENDED) is CommitOutcome.ENDED_RUN
    assert typed(run_store.load_run_state("run-2")) == RunState(
        run_id="run-2", status=Status.ERROR, jobs={"x": _claimed("x", Status.ERROR), "y": _claimed("y", Status.PASSED)},
        started_at=_T0, ended_at=_ENDED, high_water_mark=None, message=None, claim_count=2)


def test_commit_does_not_rewrite_a_job_that_is_already_terminal(run_store):
    """job 的终态只写一次：库中已是终态的 job 不被后来的终态写改写。只带这个 job 的写返回 OPEN、运行态不变；与别的 job 一起写时只记
    别的 job，run 状态按库中保留的终态算。"""
    _create(run_store, ("a", "b"))
    _claim(run_store, "a", session="sess-a")
    _claim(run_store, "b")
    assert run_store.commit_job_states("run-1", [_done("a", Status.PASSED, session="sess-a")],
                                       ended_at="never") is CommitOutcome.OPEN
    passed_a = _claimed("a", Status.PASSED, session="sess-a")
    state = RunState(run_id="run-1", status=Status.RUNNING, jobs={"a": passed_a, "b": _claimed("b")}, started_at=_T0, ended_at=None,
                     high_water_mark=None, message=None, claim_count=2)
    assert typed(run_store.load_run_state("run-1")) == state

    assert run_store.commit_job_states("run-1", [_done("a", Status.ERROR, session="other")],
                                       ended_at="never") is CommitOutcome.OPEN
    assert typed(run_store.load_run_state("run-1")) == state

    assert run_store.commit_job_states("run-1", [_done("a", Status.ERROR), _done("b", Status.PASSED)],
                                       ended_at=_ENDED) is CommitOutcome.ENDED_RUN
    assert typed(run_store.load_run_state("run-1")) == RunState(
        run_id="run-1", status=Status.PASSED, jobs={"a": passed_a, "b": _claimed("b", Status.PASSED)}, started_at=_T0, ended_at=_ENDED,
        high_water_mark=None, message=None, claim_count=2)


def test_commit_on_an_ended_run_does_not_land(run_store):
    """run 已结束（这里由处置的结束写结束）时终态写返回 ALREADY_ENDED，运行态整份不变：结束写记下的 aborted 不被真实结果改写。"""
    _create(run_store, ("a",))
    _claim(run_store, "a")
    assert run_store.end_run("run-1", RUN_ENDINGS["settle-past-deadline"], ended_at=_ENDED) is True
    run_message, _, aborted = _SAID["settle-past-deadline"]
    state = RunState(run_id="run-1", status=Status.ABORTED, jobs={"a": _claimed("a", Status.ABORTED, message=aborted)}, started_at=_T0,
                     ended_at=_ENDED, high_water_mark=None, message=run_message, claim_count=1)
    assert typed(run_store.load_run_state("run-1")) == state

    assert run_store.commit_job_states("run-1", [_done("a", Status.PASSED)],
                                       ended_at="later") is CommitOutcome.ALREADY_ENDED
    assert typed(run_store.load_run_state("run-1")) == state


def test_commit_after_an_end_run_inserted_between_read_and_write_does_not_land(run_store):
    """调用方读到运行态（job 执行中）之后、写下终态之前，处置的结束写落下：这次终态写返回 ALREADY_ENDED，记录是结束写写下的。"""
    _create(run_store, ("a", "b"))
    _claim(run_store, "a")
    _claim(run_store, "b")
    # 前提：调用方读到的 run 未结束
    assert typed(run_store.load_run_state("run-1")) == _BOTH_RUNNING
    assert run_store.end_run("run-1", RUN_ENDINGS["settle-advancer-exited"], ended_at=_ENDED) is True  # 插在读与写之间
    run_message, _, aborted = _SAID["settle-advancer-exited"]
    ended = RunState(run_id="run-1", status=Status.ABORTED,
                     jobs={"a": _claimed("a", Status.ABORTED, message=aborted), "b": _claimed("b", Status.ABORTED, message=aborted)},
                     started_at=_T0, ended_at=_ENDED, high_water_mark=None, message=run_message, claim_count=2)
    assert typed(run_store.load_run_state("run-1")) == ended

    assert run_store.commit_job_states("run-1", [_done("a", Status.PASSED)],
                                       ended_at="later") is CommitOutcome.ALREADY_ENDED
    assert typed(run_store.load_run_state("run-1")) == ended


def test_only_one_of_two_writers_gets_ended_run(run_store):
    """两个写入方各持一个 job 的结果、都读到另一个 job 未结束：先写的一方得 OPEN，后写的一方的写使 run 成为终态、得 ENDED_RUN；
    先写的一方再写一次得 ALREADY_ENDED。返回 ENDED_RUN 的只有一方，生成报告的也就只有一方。"""
    _create(run_store, ("a", "b"))
    _claim(run_store, "a")
    _claim(run_store, "b")
    # 前提：两方读到的都是两个 job 执行中
    assert typed(run_store.load_run_state("run-1")) == _BOTH_RUNNING

    assert run_store.commit_job_states("run-1", [_done("b", Status.PASSED)], ended_at="t-b") is CommitOutcome.OPEN
    assert run_store.commit_job_states("run-1", [_done("a", Status.PASSED)], ended_at="t-a") is CommitOutcome.ENDED_RUN
    assert run_store.commit_job_states("run-1", [_done("b", Status.PASSED)],
                                       ended_at="t-b2") is CommitOutcome.ALREADY_ENDED
    assert typed(run_store.load_run_state("run-1")) == RunState(
        run_id="run-1", status=Status.PASSED, jobs={"a": _claimed("a", Status.PASSED), "b": _claimed("b", Status.PASSED)},
        started_at=_T0, ended_at="t-a", high_water_mark=None, message=None, claim_count=2)


def test_end_run_after_the_last_commit_ended_the_run_does_not_land(run_store):
    """最后一个 job 的终态写已使 run 成为终态之后，处置的结束写返回 False：run 成为终态只发生一次。"""
    _create(run_store, ("a",))
    _claim(run_store, "a")
    assert run_store.commit_job_states("run-1", [_done("a", Status.ERROR)], ended_at=_ENDED) is CommitOutcome.ENDED_RUN
    assert run_store.end_run("run-1", RUN_ENDINGS["settle-advancer-exited"], ended_at="later") is False
    assert typed(run_store.load_run_state("run-1")) == RunState(
        run_id="run-1", status=Status.ERROR, jobs={"a": _claimed("a", Status.ERROR)}, started_at=_T0, ended_at=_ENDED,
        high_water_mark=None, message=None, claim_count=1)


@pytest.mark.parametrize("job_states, message", [
    ([], "终态写至少要给出一个 job"),
    ([_done("a", Status.PASSED), _done("a", Status.FAILED)], "终态写里 job a 出现了不止一次"),
    ([_done("a", Status.RUNNING)], "终态写只记终态，job a 的状态是 running"),
    ([_done("a", Status.PENDING)], "终态写只记终态，job a 的状态是 pending"),
    ([_done("ghost", Status.PASSED)], "job ghost 不在 run run-1 的运行态里"),
])
def test_commit_rejects_bad_arguments_without_writing(run_store, job_states, message):
    """参数不合要求（空、scope_id 重复、不是终态、不在这个 run 里）抛 ValueError，运行态整份不变。"""
    _create(run_store, ("a", "b"))
    _claim(run_store, "a")
    state = RunState(run_id="run-1", status=Status.RUNNING, jobs={"a": _claimed("a"), "b": _unclaimed("b")}, started_at=_T0,
                     ended_at=None, high_water_mark=None, message=None, claim_count=1)
    assert typed(run_store.load_run_state("run-1")) == state

    assert outcome(run_store.commit_job_states, "run-1", job_states, ended_at=_ENDED) == Raised(ValueError, message)
    assert typed(run_store.load_run_state("run-1")) == state


# 记录不存在时终态写的说明：两个 adapter 各按自己存放运行态的那一项称呼它（本机的 run_state 文件、云端的 STATE item）
_NO_RECORD = {"LocalRunStore": "commit_job_states：run_state 不存在（须先 create_run）：ghost",
              "DynamoDBRunStore": "commit_job_states：STATE 不存在（须先 create_run）：ghost"}


def test_commit_without_a_record_raises_file_not_found(run_store):
    """run 的记录不存在时终态写抛 FileNotFoundError（须先 create_run），不建出记录。"""
    assert outcome(run_store.commit_job_states, "ghost", [_done("a", Status.PASSED)], ended_at=_ENDED) == Raised(
        FileNotFoundError, _NO_RECORD[type(run_store).__name__])
    assert run_store.load_run_state("ghost") is None


# ---------- 终态写的字段合并 ----------

def _session_by_job_write(store):
    """另一方认领 a，再以执行中的写给它写下会话。"""
    _claim(store, "a", session="sess-new")


def _session_by_projection(store):
    """另一方认领 a，再由投影给它写下会话（投影不带认领时刻）。"""
    _claim(store, "a")
    projected = RunState(run_id="run-1", status=Status.RUNNING, high_water_mark=1, jobs={
        "a": JobState("a", Status.RUNNING, session_id="sess-new"), "b": JobState("b", Status.PENDING)})
    assert store.project_state("run-1", projected) is True


@pytest.mark.parametrize(("own_session", "kept_session"), [(None, "sess-new"), ("sess-result", "sess-result")],
                         ids=["no-session-given", "own-session-given"])
@pytest.mark.parametrize("other_write, hwm", [(_session_by_job_write, 0), (_session_by_projection, 1)],
                         ids=["update_job_state", "project_state"])
def test_commit_merges_the_session_and_claim_time_written_after_the_caller_prepared_it(run_store, other_write, hwm,
                                                                                       own_session, kept_session):
    """调用方读到 a 仍 pending、按读到的条目准备好终态参数（没有认领时刻；会话为空，或是产出这个结果的那次执行的会话）之后，另一方
    认领 a（写下认领时刻）并写下会话；终态写之后 a 是给出的终态，认领时刻是另一方写下的。会话在参数没有会话时是另一方写下的、不被
    空值覆盖，参数带了会话时取参数的。"""
    _create(run_store, ("a", "b"), hwm=0)
    seen = run_store.load_run_state("run-1")
    # 前提：参数按读到的 pending 条目准备
    assert typed(seen) == RunState(run_id="run-1", status=Status.PENDING, jobs={"a": _unclaimed("a"), "b": _unclaimed("b")},
                                   started_at=_T0, ended_at=None, high_water_mark=0, message=None, claim_count=0)
    prepared = JobState("a", Status.PASSED, session_id=own_session, claimed_at=seen.jobs["a"].claimed_at)
    other_write(run_store)  # 落在准备参数之后、终态写之前

    assert run_store.commit_job_states("run-1", [prepared], ended_at="never") is CommitOutcome.OPEN
    # 投影写下的 HWM 留着，执行中的写不改它
    assert typed(run_store.load_run_state("run-1")) == RunState(
        run_id="run-1", status=Status.RUNNING, jobs={"a": _claimed("a", Status.PASSED, session=kept_session), "b": _unclaimed("b")},
        started_at=_T0, ended_at=None, high_water_mark=hwm, message=None, claim_count=1)


def test_commit_takes_the_given_session_and_the_recorded_claim_time(run_store):
    """库中与给出的都有值时，会话取给出的（产出这个结果的那次执行的会话），认领时刻取库中的（认领写下的）；库中没有认领时刻时取给出的。
    给出的 job 级说明不写下。"""
    _create(run_store, ("a", "b", "c"))
    _claim(run_store, "a", session="sess-recorded")
    given_claim = "2026-11-19T00:09:00Z"

    assert run_store.commit_job_states("run-1", [
        JobState("a", Status.FAILED, session_id="sess-result", claimed_at=given_claim, message="给出的说明"),
        JobState("b", Status.ERROR, claimed_at=given_claim),
    ], ended_at="never") is CommitOutcome.OPEN

    assert typed(run_store.load_run_state("run-1")) == RunState(
        run_id="run-1", status=Status.RUNNING,
        jobs={"a": _claimed("a", Status.FAILED, session="sess-result"),
              "b": JobState(scope_id="b", status=Status.ERROR, session_id=None, claimed_at=given_claim, result_id=None, message=None),
              "c": _unclaimed("c")},
        started_at=_T0, ended_at=None, high_water_mark=None, message=None, claim_count=1)


# ---------- 终态只写一次：执行中的写不重开已结束的 job ----------

def test_a_late_running_write_does_not_reopen_a_committed_job(run_store):
    """run 未结束时，a 的终态记下之后，迟到的执行中写（running、另一个会话与认领时刻）返回 True（run 仍未结束），a 不变；此后再给 a 记
    终态同样不改动它；b 记下终态之后，run 按 a 的第一个终态与 b 的终态为 passed。"""
    _create(run_store, ("a", "b"))
    _claim(run_store, "a")
    _claim(run_store, "b")
    first = JobState(scope_id="a", status=Status.PASSED, session_id="first", claimed_at=_CLAIMED, result_id=None, message=None)
    assert run_store.commit_job_states("run-1", [first], ended_at="never") is CommitOutcome.OPEN
    state = RunState(run_id="run-1", status=Status.RUNNING, jobs={"a": first, "b": _claimed("b")}, started_at=_T0, ended_at=None,
                     high_water_mark=None, message=None, claim_count=2)

    late = JobState("a", Status.RUNNING, session_id="late", claimed_at="2026-11-19T00:05:00Z")
    assert run_store.update_job_state("run-1", late) is True
    assert typed(run_store.load_run_state("run-1")) == state

    second = JobState("a", Status.ERROR, session_id="second", claimed_at="2026-11-19T00:06:00Z")
    assert run_store.commit_job_states("run-1", [second], ended_at="never") is CommitOutcome.OPEN
    assert typed(run_store.load_run_state("run-1")) == state

    assert run_store.commit_job_states("run-1", [_done("b", Status.PASSED)], ended_at=_ENDED) is CommitOutcome.ENDED_RUN
    assert typed(run_store.load_run_state("run-1")) == RunState(
        run_id="run-1", status=Status.PASSED, jobs={"a": first, "b": _claimed("b", Status.PASSED)}, started_at=_T0, ended_at=_ENDED,
        high_water_mark=None, message=None, claim_count=2)


@pytest.mark.parametrize("scope_id", ["a", "b", "ghost"], ids=["aborted", "skipped", "outside-the-run"])
def test_a_job_write_after_an_end_run_changes_nothing(run_store, scope_id):
    """run 由处置的结束写结束之后（a 记 aborted、b 记 skipped，各带说明），迟到的执行中写返回 False（run 已结束），运行态整份不变；
    写的是运行态里没有的 job 时同样如此（返回值只看 run）。"""
    _create(run_store, ("a", "b"))
    _claim(run_store, "a", session="sess-a")
    assert run_store.end_run("run-1", RUN_ENDINGS["settle-past-deadline"], ended_at=_ENDED) is True
    run_message, skipped, aborted = _SAID["settle-past-deadline"]
    state = RunState(run_id="run-1", status=Status.ABORTED,
                     jobs={"a": _claimed("a", Status.ABORTED, session="sess-a", message=aborted),
                           "b": _unclaimed("b", Status.SKIPPED, message=skipped)},
                     started_at=_T0, ended_at=_ENDED, high_water_mark=None, message=run_message, claim_count=1)
    assert typed(run_store.load_run_state("run-1")) == state

    late = JobState(scope_id, Status.RUNNING, session_id="late", claimed_at=_CLAIMED)
    assert run_store.update_job_state("run-1", late) is False
    assert typed(run_store.load_run_state("run-1")) == state


@pytest.mark.parametrize("claimed", [False, True], ids=["run-pending", "run-running"])
def test_a_job_write_for_a_job_outside_the_run_writes_nothing(run_store, claimed):
    """执行中的写不臆造 job：运行态里没有的 scope 不写，运行态整份不变（运行定义以外的 running 项会让 run 永远到不了终态）；run 仍未
    结束，返回 True。"""
    _create(run_store, ("a", "b"))
    if claimed:
        _claim(run_store, "a")
    state = RunState(run_id="run-1", status=Status.RUNNING if claimed else Status.PENDING,
                     jobs={"a": _claimed("a") if claimed else _unclaimed("a"), "b": _unclaimed("b")}, started_at=_T0, ended_at=None,
                     high_water_mark=None, message=None, claim_count=1 if claimed else 0)
    assert typed(run_store.load_run_state("run-1")) == state
    assert run_store.update_job_state("run-1", JobState("ghost", Status.RUNNING, session_id="s")) is True
    assert typed(run_store.load_run_state("run-1")) == state


def test_a_job_write_replaces_the_model_keys_of_its_entry(run_store):
    """执行中的写整项替换条目里属于模型的键（ADR 0030 决定三、决定四）：给出的 job 态带会话与认领时刻时两者写下；之后一次不带它们的写
    使两者都没有值，两个 adapter 落库结果相同（本机整项替换模型键，云端逐属性写、把这次没有值的键删去）。另一个 job 不受影响。保留
    会话与认领时刻是调用方（落库服务）带上记住的值的事，adapter 不以库中值回填。"""
    _create(run_store, ("a", "b"))
    _claim(run_store, "a")
    _claim(run_store, "b", session="sess-b")
    assert run_store.update_job_state("run-1", JobState("a", Status.RUNNING, session_id="sess-a",
                                                        claimed_at=_CLAIMED)) is True
    assert typed(run_store.load_run_state("run-1")) == RunState(
        run_id="run-1", status=Status.RUNNING, jobs={"a": _claimed("a", session="sess-a"), "b": _claimed("b", session="sess-b")},
        started_at=_T0, ended_at=None, high_water_mark=None, message=None, claim_count=2)

    assert run_store.update_job_state("run-1", JobState("a", Status.RUNNING)) is True

    assert typed(run_store.load_run_state("run-1")) == RunState(
        run_id="run-1", status=Status.RUNNING,
        jobs={"a": JobState(scope_id="a", status=Status.RUNNING, session_id=None, claimed_at=None, result_id=None, message=None),
              "b": _claimed("b", session="sess-b")},
        started_at=_T0, ended_at=None, high_water_mark=None, message=None, claim_count=2)


# ---------- 终态只写一次：投影不改写终态写与结束写记下的终态 ----------

@pytest.mark.parametrize("hwm", [1, 2], ids=["same_hwm", "higher_hwm"])
def test_projection_does_not_rewrite_a_terminal_job_written_by_a_commit(run_store, hwm):
    """run 未结束时 a 的终态由终态写记下之后，投影把 a 算成另一个终态（同级、另一个会话），HWM 相同或更高也不改写它；同一次投影里
    执行中的 b 照常写下新的会话。"""
    _create(run_store, ("a", "b"), hwm=0)
    _claim(run_store, "a")
    _claim(run_store, "b")
    first = _done("a", Status.PASSED, session="first")
    assert run_store.commit_job_states("run-1", [first], ended_at="never") is CommitOutcome.OPEN
    seeded = RunState(run_id="run-1", status=Status.RUNNING, high_water_mark=1,
                      jobs={"a": JobState("a", Status.PASSED, session_id="first"), "b": JobState("b", Status.RUNNING)})
    assert run_store.project_state("run-1", seeded) is True

    later = RunState(run_id="run-1", status=Status.RUNNING, high_water_mark=hwm,
                     jobs={"a": JobState("a", Status.ERROR, session_id="other"),
                           "b": JobState("b", Status.RUNNING, session_id="sess-b")})
    assert run_store.project_state("run-1", later) is True
    assert typed(run_store.load_run_state("run-1")) == RunState(
        run_id="run-1", status=Status.RUNNING, jobs={"a": first, "b": _claimed("b", session="sess-b")}, started_at=_T0, ended_at=None,
        high_water_mark=hwm, message=None, claim_count=2)


def test_projection_does_not_rewrite_jobs_ended_by_an_end_run_landing_after_its_scalar_step(aws, monkeypatch):
    """云端的投影分两步：标量一步写成之后、逐 job 写发出之前，另一方以处置的结束写结束这个 run（a、b 都还是 running，记 aborted 并带
    说明）。余下的逐 job 写（投影里已有结果的 a 按 running 写，给 b 写新会话）都以 run 未结束、库中 job 未结束为条件，写不成；记录保持
    那次结束写的结果。"""
    from gherkai_core.adapters.run_store.ddb import DynamoDBRunStore

    table = aws["ddb"].Table(aws["table_name"])
    store = DynamoDBRunStore(table, jobs_objects=jobs_objects_for(aws))
    other = DynamoDBRunStore(aws["ddb"].Table(aws["table_name"]), jobs_objects=jobs_objects_for(aws))
    _create(store, ("a", "b"), hwm=0)
    _claim(store, "a", session="sess-a")
    _claim(store, "b", session="sess-b")
    real_update = table.update_item
    calls: list[dict] = []
    ended = None

    def update_item(**kwargs):
        nonlocal ended
        calls.append(kwargs)  # 记下发出的每一次写，被条件挡下的也算
        resp = real_update(**kwargs)
        if len(calls) == 1:  # 标量一步写成之后、逐 job 写发出之前
            assert other.end_run("run-1", RUN_ENDINGS["settle-advancer-exited"], ended_at=_ENDED) is True
            ended = other.load_run_state("run-1")
        return resp

    monkeypatch.setattr(table, "update_item", update_item)
    projected = RunState(run_id="run-1", status=Status.RUNNING, high_water_mark=5,
                         jobs={"a": JobState("a", Status.PASSED, session_id="sess-a"),
                               "b": JobState("b", Status.RUNNING, session_id="sess-new")})
    assert store.project_state("run-1", projected) is True
    assert len(calls) == 3, "前提：标量一步之后两个 job 各发了一次逐 job 写"
    run_message, _, aborted = _SAID["settle-advancer-exited"]
    # 结束写落下时的记录与投影返回之后的记录相同：余下的逐 job 写一个也没有写成
    expected = RunState(run_id="run-1", status=Status.ABORTED,
                        jobs={"a": _claimed("a", Status.ABORTED, session="sess-a", message=aborted),
                              "b": _claimed("b", Status.ABORTED, session="sess-b", message=aborted)},
                        started_at=_T0, ended_at=_ENDED, high_water_mark=5, message=run_message, claim_count=2)
    assert (typed(ended), typed(store.load_run_state("run-1"))) == (expected, expected)


# ---------- 没有记录的执行：内存里算出的运行态与记录相同 ----------

@pytest.mark.parametrize("route, first, run_status", [("deadline", Status.PASSED, Status.ABORTED), ("fail-fast", Status.ERROR, Status.ERROR),
                                                      ("interrupt", Status.ABORTED, Status.ABORTED)])
def test_state_without_record_matches_the_record_written_by_the_two_entries(run_store, route, first, run_status):
    """同一组执行事实（a 判出结果，b、c 没有启动，余下的 job 不再启动的来源是 route）：有记录时经终态写与结束写写下的运行态，与没有
    记录时在内存里算出的相同（两边都没有开始时刻与认领写）。"""
    meta = _meta("run-1", ("a", "b", "c"))
    run_store.create_run(meta, RunState(run_id="run-1", status=Status.PENDING,
                                        jobs={j.scope_id: JobState(j.scope_id, Status.PENDING) for j in meta.jobs}))
    assert run_store.commit_job_states("run-1", [JobState("a", first, session_id="s-a")],
                                       ended_at=_ENDED) is CommitOutcome.OPEN
    assert run_store.end_run("run-1", RUN_ENDINGS[route], ended_at=_ENDED) is True
    results = [JobResult(job=meta.jobs[0], status=first, session_id="s-a")]
    run_message, skipped, _ = _SAID[route]
    expected = RunState(run_id="run-1", status=run_status,
                        jobs={"a": JobState(scope_id="a", status=first, session_id="s-a", claimed_at=None, result_id=None, message=None),
                              "b": _unclaimed("b", Status.SKIPPED, message=skipped), "c": _unclaimed("c", Status.SKIPPED, message=skipped)},
                        started_at=None, ended_at=_ENDED, high_water_mark=None, message=run_message, claim_count=0)
    assert (typed(state_without_record(meta, results, route, ended_at=_ENDED)), typed(run_store.load_run_state("run-1"))) == (
        expected, expected)


# ---------- job 级说明：别的写原样保留 ----------

def test_projection_and_claim_keep_the_job_message(run_store):
    """库中 job 带说明时，状态投影把它推进为 running、认领把 pending 的它置为 running，说明都原样保留。说明只由结束写写下，结束写又
    使 run 成为终态，这里借初始运行态造出 run 未结束而 job 带说明的记录。"""
    _create(run_store, ("a", "b"), hwm=0, messages={"a": "说明 a", "b": "说明 b"})
    projected = RunState(run_id="run-1", status=Status.RUNNING, high_water_mark=1,
                         jobs={"a": JobState("a", Status.RUNNING, session_id="sess-a"), "b": JobState("b", Status.PENDING)})
    assert run_store.project_state("run-1", projected) is True
    assert run_store.try_claim_job("run-1", "b", claimed_at=_CLAIMED) is True

    assert typed(run_store.load_run_state("run-1")) == RunState(
        run_id="run-1", status=Status.RUNNING,
        jobs={"a": JobState(scope_id="a", status=Status.RUNNING, session_id="sess-a", claimed_at=None, result_id=None, message="说明 a"),
              "b": _claimed("b", message="说明 b")},
        started_at=_T0, ended_at=None, high_water_mark=1, message=None, claim_count=1)


# ---------- 点名的标识：终态写写下、此后的写原样保留 ----------

def test_commit_names_the_given_id_and_later_whole_writes_keep_every_name(run_store):
    """a、b 由两次终态写各点名自己的一份；此后 c 的终态写与处置的结束写都整体改写 jobs（云端整体替换、本机整份写回），a、b 的标识
    仍在；c 点名自己的一份；由结束写结束的 d（running，记 aborted）与 e（pending，记 skipped）没有标识。只有多个 job 的 run 才照得出
    整体替换漏带标识。"""
    _create(run_store, ("a", "b", "c", "d", "e"))
    for sid in ("a", "b", "c", "d"):
        _claim(run_store, sid, session=f"sess-{sid}")
    assert run_store.commit_job_states("run-1", [_done("a", Status.PASSED, session="sess-a", result_id="00000000000000a1")],
                                       ended_at="never") is CommitOutcome.OPEN
    assert run_store.commit_job_states("run-1", [_done("b", Status.FAILED, result_id="00000000000000b1")],
                                       ended_at="never") is CommitOutcome.OPEN
    assert run_store.commit_job_states("run-1", [_done("c", Status.ERROR, result_id="00000000000000c1")],
                                       ended_at="never") is CommitOutcome.OPEN
    # 终态写没有带会话的 b、c 留着认领之后写下的会话
    named = {"a": _claimed("a", Status.PASSED, session="sess-a", result_id="00000000000000a1"),
             "b": _claimed("b", Status.FAILED, session="sess-b", result_id="00000000000000b1"),
             "c": _claimed("c", Status.ERROR, session="sess-c", result_id="00000000000000c1")}
    assert typed(run_store.load_run_state("run-1")) == RunState(
        run_id="run-1", status=Status.RUNNING, jobs={**named, "d": _claimed("d", session="sess-d"), "e": _unclaimed("e")},
        started_at=_T0, ended_at=None, high_water_mark=None, message=None, claim_count=4)

    assert run_store.end_run("run-1", RUN_ENDINGS["settle-advancer-exited"], ended_at=_ENDED) is True

    run_message, skipped, aborted = _SAID["settle-advancer-exited"]
    assert typed(run_store.load_run_state("run-1")) == RunState(
        run_id="run-1", status=Status.ERROR,
        jobs={**named, "d": _claimed("d", Status.ABORTED, session="sess-d", message=aborted),
              "e": _unclaimed("e", Status.SKIPPED, message=skipped)},
        started_at=_T0, ended_at=_ENDED, high_water_mark=None, message=run_message, claim_count=4)


def test_a_second_commit_of_a_job_does_not_rename_its_detail(run_store):
    """job 的终态只写一次，点名随之只写一次：另一个写入方为已是终态的 a 再写一次终态、带它自己存下的另一个标识，a 的标识仍是第一次
    写下的；同一次写里的 b 照常点名它的标识。"""
    _create(run_store, ("a", "b"))
    _claim(run_store, "a")
    _claim(run_store, "b")
    assert run_store.commit_job_states("run-1", [_done("a", Status.PASSED, result_id="00000000000000a1")],
                                       ended_at="never") is CommitOutcome.OPEN

    assert run_store.commit_job_states("run-1", [_done("a", Status.FAILED, result_id="00000000000000a2"),
                                                 _done("b", Status.PASSED, result_id="00000000000000b1")],
                                       ended_at=_ENDED) is CommitOutcome.ENDED_RUN
    assert typed(run_store.load_run_state("run-1")) == RunState(
        run_id="run-1", status=Status.PASSED,
        jobs={"a": _claimed("a", Status.PASSED, result_id="00000000000000a1"), "b": _claimed("b", Status.PASSED, result_id="00000000000000b1")},
        started_at=_T0, ended_at=_ENDED, high_water_mark=None, message=None, claim_count=2)


def test_commit_without_an_id_leaves_the_job_unnamed(run_store):
    """给出的终态不带标识时这个 job 不点名（终态写不要求标识）；读回的条目没有标识。"""
    _create(run_store, ("a", "b"))
    _claim(run_store, "a")
    assert run_store.commit_job_states("run-1", [_done("a", Status.PASSED)], ended_at="never") is CommitOutcome.OPEN
    assert typed(run_store.load_run_state("run-1")) == RunState(
        run_id="run-1", status=Status.RUNNING, jobs={"a": _claimed("a", Status.PASSED), "b": _unclaimed("b")}, started_at=_T0,
        ended_at=None, high_water_mark=None, message=None, claim_count=1)
