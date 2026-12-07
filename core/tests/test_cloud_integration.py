"""云端 adapter 集成测试（@pytest.mark.integration）：连**真** DDB/S3，专测 moto 抓不到的真 AWS 语义。

**默认不运行**（pyproject addopts `-m 'not integration'`）。运行方式（见 tests/README.md）：
    export AWS_DDB_TABLE=<你建的真表>  AWS_S3_BUCKET=<你建的真桶>
    uv run pytest -m integration
没设环境变量 → `real_aws` fixture skip（不误连）。用真凭证（default profile），每用例自清理写入的数据。

**为何要连真**：moto 是模拟实现，与真 DDB/S3 在若干边界可能不一致——本文件正是钉这些差异（也是 review
时对抗验证过的疑点）：DDB 空串 SET / 保留字 / 空 Map / `SET jobs.#sid` 单元素刷；按规模上限取最宽形态的运行态上，结束写整体替换
jobs 在单条记录的大小上限之内写成；S3 按标识存取判定明细（含中文与
斜杠的 scope_id，同一个 job 的两份互不覆盖）；云端提交记录（约 550KB 的定义经头与 jobs 对象往返、同一个 run 标识再建时 jobs 对象的
条件写、缺键得到的错误、建 run 的各步已写成而响应丢失时 SDK 的重发被自己挡下）；认领已写成而响应丢失时同样被自己挡下、按认领成功返回，
两方用同一个认领时刻认领同一个 job、后写的一方的重发被先写的一方挡下时按没有认领到返回（两者都凭条目里的认领标记分辨）。单测（moto）
已覆盖行为契约，这里只补「真后端语义」这一层。
"""
from __future__ import annotations

import itertools
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from gherkai_core.errors import RunAlreadyExists
from gherkai_core.model import DefinitionHeader, JobState, RunMeta, RunState, Status
from gherkai_core.run_status import RUN_ENDINGS, CommitOutcome
from gherkai_core.wire import WORKER_PROTOCOL_VERSION
from tests.conftest import jobs_objects_for
from tests.test_stores import _sample_run

# 整份出口的共用辅助在 cli/tests（与 _doc_rules.py 同样经 sys.path 复用）
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli" / "tests"))
from _exits import Raised, json_doc, matching_text, outcome, typed  # noqa: E402

pytestmark = pytest.mark.integration  # 本文件全部用例都是集成测试（默认 deselect）

_counter = itertools.count(1)  # 单进程内递增，给 run_id 去重


def _uniq(prefix: str) -> str:
    """给真表/真桶造一个本次运行专属的 run_id，避免多次执行撞名（无随机源，用递增计数）。
    跨进程靠 it- 前缀 + fixture 自清理兜底（真资源是你专用的测试表/桶）。"""
    return f"it-{prefix}-{next(_counter)}"


def _ddb_store(real_aws):
    from gherkai_core.adapters.run_store.ddb import DynamoDBRunStore
    return DynamoDBRunStore(real_aws["ddb"].Table(real_aws["table_name"]), jobs_objects=jobs_objects_for(real_aws))


def _s3_result_store(real_aws):
    from gherkai_core.adapters.result_store.s3 import S3ResultStore
    return S3ResultStore(real_aws["s3"], real_aws["bucket"])


def _job(scope_id: str, status: Status, *, session_id: str | None = None, claimed_at: str | None = None,
         message: str | None = None) -> JobState:
    """期望读回的一个 job，每个字段都写出（这里的写入口都不点名明细）。"""
    return JobState(scope_id=scope_id, status=status, session_id=session_id, claimed_at=claimed_at, result_id=None, message=message)


def _state(rid: str, status: Status, jobs: dict[str, JobState], *, started_at: str | None = "2026-07-01T00:00:00Z",
           ended_at: str | None = None, high_water_mark: int | None = None, message: str | None = None,
           claim_count: int = 0) -> RunState:
    """期望读回的运行态，每个字段都写出。"""
    return RunState(run_id=rid, status=status, jobs=jobs, started_at=started_at, ended_at=ended_at, high_water_mark=high_water_mark,
                    message=message, claim_count=claim_count)


# ---- DynamoDBRunStore：真 DDB 的生命周期 + 真语义边界 ----
def test_ddb_run_store_lifecycle_real(real_aws):
    """真 DDB 上执行完整实时写生命周期：create_run → update_job_state（RUNNING）→ commit_job_states（两个 job 的终态，后一次使
    run 成为终态）→ 读回。覆盖真语义：空 Map jobs 能存、SET jobs.#sid 单元素刷、以写入序号为条件整体替换 jobs 并 SET
    status(保留字)/ended_at、含 /:中文 scope_id；对已有的 run 再建被条件挡下。"""
    store = _ddb_store(real_aws)
    rid = _uniq("ddb-life")
    real_aws["cleanup_run_id"](rid)  # 登记清理

    meta = _sample_run(rid).run_meta  # 含 features/wiki.feature:6（/:）+ 登录场景（中文）
    scope_ids = [j.scope_id for j in meta.jobs]

    # create：全 pending（含空/非空 jobs Map 落真表）
    store.create_run(meta, RunState(
        run_id=rid, status=Status.PENDING,
        jobs={sid: JobState(scope_id=sid, status=Status.PENDING) for sid in scope_ids},
        started_at="2026-07-01T00:00:00Z",
    ))
    assert store.load_run_state(rid) == _state(rid, Status.PENDING, {sid: _job(sid, Status.PENDING) for sid in scope_ids})

    # update：单元素刷 RUNNING（含血缘）→ 另一个不受影响（真 SET jobs.#sid 的隔离性）；job 离开 pending 的同一次写把 run 级推进为
    # running（ADR 0034 机制三）
    store.update_job_state(rid, JobState(scope_ids[0], Status.RUNNING, session_id="sess-real"))
    assert store.load_run_state(rid) == _state(rid, Status.RUNNING, {
        scope_ids[0]: _job(scope_ids[0], Status.RUNNING, session_id="sess-real"), scope_ids[1]: _job(scope_ids[1], Status.PENDING)})

    # 各自完成：终态写，最后一个使 run 成为终态（真 DDB 保留字 status/ended_at 的 SET）
    assert store.commit_job_states(rid, [JobState(scope_ids[0], Status.PASSED, session_id="sess-real")],
                                   ended_at="2026-07-01T00:04:00Z") is CommitOutcome.OPEN
    assert store.commit_job_states(rid, [JobState(scope_ids[1], Status.FAILED)],
                                   ended_at="2026-07-01T00:05:00Z") is CommitOutcome.ENDED_RUN
    assert outcome(store.create_run, meta, RunState(run_id=rid, status=Status.PENDING, jobs={})) == Raised(
        RunAlreadyExists, f"run {rid} 已存在，不重新建立")

    # create 填的起点保留
    assert store.load_run_state(rid) == _state(rid, Status.FAILED, {
        scope_ids[0]: _job(scope_ids[0], Status.PASSED, session_id="sess-real"), scope_ids[1]: _job(scope_ids[1], Status.FAILED)},
        ended_at="2026-07-01T00:05:00Z")
    # definition 也读回（META item JSON blob 真往返）
    assert store.load_run_meta(rid) == meta


def test_ddb_update_before_create_raises_real(real_aws):
    """真 DDB：未 create 就写 → 执行中的写与终态写抛 FileNotFoundError（对拍 local 报错语义；执行中的写的原因取自条件不成立时
    带回的条目）；结束写写不成；都不臆造 STATE。"""
    store = _ddb_store(real_aws)
    rid = _uniq("ddb-nocreate")  # 从不 create，无需登记清理（没写入）
    assert outcome(store.update_job_state, rid, JobState("s", Status.RUNNING)) == Raised(
        FileNotFoundError, f"update_job_state：STATE 不存在（须先 create_run）：{rid}")
    assert outcome(store.commit_job_states, rid, [JobState("s", Status.PASSED)], ended_at="t") == Raised(
        FileNotFoundError, f"commit_job_states：STATE 不存在（须先 create_run）：{rid}")
    assert store.end_run(rid, RUN_ENDINGS["deadline"], ended_at="t") is False
    assert store.load_run_state(rid) is None


def _real_run(store, real_aws, tag: str):
    """在真表上建一个全 pending 的 run，返回 (run_id, meta, scope_ids, 初始运行态)。"""
    rid = _uniq(tag)
    real_aws["cleanup_run_id"](rid)
    meta = _sample_run(rid).run_meta
    scope_ids = [j.scope_id for j in meta.jobs]
    initial = RunState(run_id=rid, status=Status.PENDING,
                       jobs={sid: JobState(scope_id=sid, status=Status.PENDING) for sid in scope_ids},
                       started_at="2026-07-01T00:00:00Z", high_water_mark=0)
    store.create_run(meta, initial)
    return rid, meta, scope_ids, initial


def test_ddb_claim_advances_run_and_is_rejected_after_the_run_ends_real(real_aws):
    """真 DDB 上的认领（ADR 0034 机制三「run 级状态只进不退」条①）：认领成功的同一次写把 run 级置为 running；结束写的 error 变体
    把 run 与未结束的 job 都记为 error 之后，认领返回 False，run 级、结束时刻、原因、job 态与认领时刻都不变。同一条更新表达式
    同时写顶层属性与 Map 内路径、条件同时判两处，是真 DDB 的表达式语义，moto 上通过不能替代。"""
    store = _ddb_store(real_aws)
    rid, _meta, scope_ids, _initial = _real_run(store, real_aws, "ddb-claim")
    assert store.try_claim_job(rid, scope_ids[0], claimed_at="2026-07-01T00:00:01Z") is True
    claimed = _job(scope_ids[0], Status.RUNNING, claimed_at="2026-07-01T00:00:01Z")
    assert store.load_run_state(rid) == _state(rid, Status.RUNNING, {
        scope_ids[0]: claimed, scope_ids[1]: _job(scope_ids[1], Status.PENDING)}, high_water_mark=0, claim_count=1)

    assert store.end_run_as_error(rid, "原因", ended_at="2026-07-01T00:01:00Z") is True
    ended = _state(rid, Status.ERROR, {
        scope_ids[0]: _job(scope_ids[0], Status.ERROR, claimed_at="2026-07-01T00:00:01Z", message="原因"),
        scope_ids[1]: _job(scope_ids[1], Status.ERROR, message="原因")},
        ended_at="2026-07-01T00:01:00Z", high_water_mark=0, message="原因", claim_count=1)
    assert store.load_run_state(rid) == ended
    assert store.try_claim_job(rid, scope_ids[1], claimed_at="2026-07-01T00:02:00Z") is False
    assert store.load_run_state(rid) == ended


@pytest.mark.parametrize("hwm", [0, 3], ids=["same_hwm", "higher_hwm"])
def test_ddb_stale_all_pending_projection_keeps_run_running_real(real_aws, hwm):
    """真 DDB 上认领之后写入全 pending 的旧投影（同 HWM 与更高 HWM）：run 级保持 running，HWM 按条件前进，已认领的 job
    仍为 running（条②：全 pending 的投影只写事件进度、不写 run 级）。"""
    store = _ddb_store(real_aws)
    rid, _meta, scope_ids, initial = _real_run(store, real_aws, f"ddb-stale-{hwm}")
    assert store.try_claim_job(rid, scope_ids[0]) is True
    stale = RunState(run_id=rid, status=Status.PENDING, jobs=dict(initial.jobs),
                     started_at=initial.started_at, high_water_mark=hwm)
    assert store.project_state(rid, stale) is True
    got = store.load_run_state(rid)
    assert got.status == Status.RUNNING
    assert got.high_water_mark == hwm
    assert got.jobs[scope_ids[0]].status == Status.RUNNING


def test_ddb_job_write_on_finalized_run_changes_nothing_real(real_aws):
    """真 DDB 上由结束写结束的 run 再收到前台的执行中写：那一次带 run 级条件的写被挡下、返回 False，记录整份不变（ADR 0034 机制三
    「run 级状态只进不退」条③）。两种起点：没有启动过 job（都记 skipped），以及有执行中的 job（记 aborted）。被挡下的原因取自条件不
    成立时带回的条目（`ReturnValuesOnConditionCheckFailure`），这一参数的真实行为只能在真 DDB 上核对。"""
    store = _ddb_store(real_aws)
    rid, _meta, scope_ids, _initial = _real_run(store, real_aws, "ddb-latejob")
    assert store.end_run(rid, RUN_ENDINGS["settle-advancer-exited"], ended_at="2026-07-01T00:01:00Z") is True
    before = store.load_run_state(rid)
    assert store.update_job_state(rid, JobState(scope_ids[0], Status.RUNNING, session_id="late")) is False
    assert store.load_run_state(rid) == before

    rid2, _meta2, scope_ids2, _initial2 = _real_run(store, real_aws, "ddb-latejob-ended")
    assert store.try_claim_job(rid2, scope_ids2[0], claimed_at="2026-07-01T00:00:01Z") is True
    assert store.end_run(rid2, RUN_ENDINGS["settle-advancer-exited"], ended_at="2026-07-01T00:01:00Z") is True
    before2 = store.load_run_state(rid2)
    assert store.update_job_state(rid2, JobState(scope_ids2[0], Status.RUNNING, session_id="late")) is False
    assert store.load_run_state(rid2) == before2


def test_ddb_session_id_none_omitted_real(real_aws):
    """真 DDB：session_id=None omit-when-None，读回仍 None（真 Map entry 缺键的读回语义）。"""
    store = _ddb_store(real_aws)
    rid = _uniq("ddb-nonesess")
    real_aws["cleanup_run_id"](rid)
    meta = _sample_run(rid).run_meta
    store.create_run(meta, RunState(run_id=rid, status=Status.PENDING,
                                    jobs={meta.jobs[0].scope_id: JobState(meta.jobs[0].scope_id, Status.PENDING)}))
    assert store.update_job_state(rid, JobState(meta.jobs[0].scope_id, Status.RUNNING, session_id=None)) is True
    js = store.load_run_state(rid).jobs[meta.jobs[0].scope_id]
    assert js.status == Status.RUNNING and js.session_id is None


def _raw_state(real_aws, rid: str) -> dict:
    return real_aws["ddb"].Table(real_aws["table_name"]).get_item(
        Key={"run_id": rid, "item_type": "STATE"}, ConsistentRead=True)["Item"]


def _set_entry_attr(real_aws, rid: str, scope_id: str, attr: str, value) -> None:
    """直接在真表的 jobs Map 条目里写一个属性：别的写方写下、本版本不认识的属性只能这样造。"""
    real_aws["ddb"].Table(real_aws["table_name"]).update_item(
        Key={"run_id": rid, "item_type": "STATE"}, UpdateExpression="SET jobs.#sid.#a = :v",
        ExpressionAttributeNames={"#sid": scope_id, "#a": attr}, ExpressionAttributeValues={":v": value})


def test_ddb_job_write_sets_and_removes_model_keys_and_leaves_unknown_attributes_real(real_aws):
    """真 DDB 上执行中的写逐属性写条目里的模型键（ADR 0030 决定四「改写运行态时原样保留不认识的部分」条）：同一条更新表达式里 SET
    这次有值的键、REMOVE 这次没有值的键（含条目里本来不存在的键），不认识的属性与认领写下的认领标记原样留下；条件里的 job 路径与 run
    级状态同一次判断。嵌套路径上 SET 与 REMOVE 并用、REMOVE 一个不存在的嵌套属性不报错，是真 DDB 的表达式语义。"""
    store = _ddb_store(real_aws)
    rid, _meta, scope_ids, _initial = _real_run(store, real_aws, "ddb-jobattrs")
    sid = scope_ids[0]
    assert store.try_claim_job(rid, sid, claimed_at="2026-07-01T00:00:01Z") is True
    token = _raw_state(real_aws, rid)["jobs"][sid]["claim_token"]
    _set_entry_attr(real_aws, rid, sid, "future_note", {"origin": "future-writer"})
    assert store.update_job_state(rid, JobState(sid, Status.RUNNING, session_id="sess-1")) is True
    assert _raw_state(real_aws, rid)["jobs"][sid] == {"status": "running", "session_id": "sess-1", "claim_token": token,
                                                      "future_note": {"origin": "future-writer"}}
    assert store.update_job_state(rid, JobState(sid, Status.RUNNING)) is True
    assert _raw_state(real_aws, rid)["jobs"][sid] == {"status": "running", "claim_token": token,
                                                      "future_note": {"origin": "future-writer"}}
    # 不在 Map 里的 job：父路径不存在的 SET 与 REMOVE 先被条件挡成条件不成立（不是表达式错误），返回 True、记录不变
    before = _raw_state(real_aws, rid)
    assert store.update_job_state(rid, JobState("ghost", Status.RUNNING, session_id="s")) is True
    assert _raw_state(real_aws, rid) == before


def test_ddb_projection_writes_a_job_only_when_its_content_differs_real(real_aws):
    """真 DDB 上投影的逐 job 写以「这次写提及的字段至少一项与库中不同」为条件（ADR 0034 机制三「② 的 job 级半边落地形态」段）：库中
    缺会话与认领时刻、投影带了时写成、写入序号加一；同一份投影再发一遍不写、序号不变；标量一步不改序号。这次核的是产品代码发出的
    请求，此前同一写法只在写入层核过。"""
    store = _ddb_store(real_aws)
    rid, _meta, scope_ids, _initial = _real_run(store, real_aws, "ddb-projdiff")
    sid = scope_ids[0]
    assert store.try_claim_job(rid, sid) is True  # 不带认领时刻：库中这个 job 缺会话与认领时刻
    seq = _raw_state(real_aws, rid)["write_seq"]
    projected = RunState(run_id=rid, status=Status.RUNNING, high_water_mark=1, jobs={
        sid: JobState(sid, Status.RUNNING, session_id="sess-1", claimed_at="2026-07-01T00:00:01Z")})
    assert store.project_state(rid, projected) is True
    assert _raw_state(real_aws, rid)["write_seq"] == seq + 1
    assert store.project_state(rid, projected) is True
    raw = _raw_state(real_aws, rid)
    assert (raw["write_seq"], raw["high_water_mark"]) == (seq + 1, 1)
    assert store.load_run_state(rid) == _state(rid, Status.RUNNING, {
        sid: _job(sid, Status.RUNNING, session_id="sess-1", claimed_at="2026-07-01T00:00:01Z"),
        scope_ids[1]: _job(scope_ids[1], Status.PENDING)}, high_water_mark=1, claim_count=1)


def test_ddb_whole_jobs_writes_merge_unknown_attributes_real(real_aws):
    """真 DDB 上整体替换 jobs 的两个按模型的写入口经产品代码各写一次（ADR 0034 机制三②「实测项」）：读到的条目带一个不认识的属性，
    写下之后它原样在，各已知键取这次算出的值，这次算出的条目省去的已知键（终态写没有给出的点名标识）不按读到的旧值写回；认领写下的
    认领标记随这个 job 写成终态去掉（ADR 0034 机制三「run 级状态只进不退」条④的「代价」一项）。"""
    store = _ddb_store(real_aws)
    rid, _meta, scope_ids, _initial = _real_run(store, real_aws, "ddb-merge")
    first, second = scope_ids[0], scope_ids[1]
    assert store.try_claim_job(rid, first, claimed_at="2026-07-01T00:00:01Z") is True
    for sid in (first, second):
        _set_entry_attr(real_aws, rid, sid, "future_note", "kept")
    _set_entry_attr(real_aws, rid, first, "result_id", "stale-id")
    assert "claim_token" in _raw_state(real_aws, rid)["jobs"][first], "前提：认领写下了认领标记"
    assert store.commit_job_states(rid, [JobState(first, Status.PASSED)], ended_at="t1") is CommitOutcome.OPEN
    entry = _raw_state(real_aws, rid)["jobs"][first]
    assert entry == {"status": "passed", "claimed_at": "2026-07-01T00:00:01Z", "future_note": "kept"}
    ending = RUN_ENDINGS["settle-advancer-exited"]
    assert store.end_run(rid, ending, ended_at="t2") is True
    jobs = _raw_state(real_aws, rid)["jobs"]
    assert jobs[second] == {"status": "skipped", "message": ending.skipped_message, "future_note": "kept"}
    assert jobs[first] == entry


def _meta_of(rid: str, scope_ids) -> RunMeta:
    """只为建 run 用的运行定义：每个 job 一个只有一步的 scenario，scope 名与 scenario 标识都取短值，提交记录不随 scope 标识变长。"""
    from gherkai_core.model import Job, Scenario, Step
    jobs = tuple(
        Job(scope_id=sid, scope_name=f"job-{i}", engine="novaact", timeout_s=300.0,
            scenarios=(Scenario(id=f"{i}:1", name="s", steps=(Step(index=0, keyword="Given", text="x"),)),))
        for i, sid in enumerate(scope_ids))
    return RunMeta(run_id=rid, created_at="2026-07-01T00:00:00Z", jobs=jobs, deadline_at="2026-07-01T02:00:00+00:00",
                   worker_protocol_version=WORKER_PROTOCOL_VERSION)


def test_ddb_error_ending_copies_entries_and_ends_the_run_real(real_aws):
    """真 DDB 上结束写的 error 变体（ADR 0030 决定四「error 变体是另一个写入口」条，结果的完整核对是 ADR 0054 实测项 21、23）：执行中与
    没有启动的条目记 error 带原因、其余属性（含不认识的与认领标记）原样复制；已由终态写结束、带点名标识与不认识属性的条目逐字段原样
    （终态写已去掉它的认领标记）；run 级与状态分组记 error，写入序号加一；以读到的写入序号为条件的整体替换在真表上写成，第二次调用读到
    已结束、返回 False。"""
    store = _ddb_store(real_aws)
    rid = _uniq("ddb-errend")
    real_aws["cleanup_run_id"](rid)
    running, pending, ended = "features/wiki.feature:6", "登录场景", "第三个/job:9"
    store.create_run(_meta_of(rid, (running, pending, ended)), RunState(
        run_id=rid, status=Status.PENDING, started_at="2026-07-01T00:00:00Z", high_water_mark=0,
        jobs={sid: JobState(sid, Status.PENDING) for sid in (running, pending, ended)}))
    for sid in (running, ended):
        assert store.try_claim_job(rid, sid, claimed_at="2026-07-01T00:00:01Z") is True
    assert store.commit_job_states(rid, [JobState(ended, Status.PASSED, session_id="sess-e",
                                                  result_id="0123456789abcdef")], ended_at="t-never") is CommitOutcome.OPEN
    for sid in (running, ended):
        _set_entry_attr(real_aws, rid, sid, "future_note", "kept")
    before = _raw_state(real_aws, rid)
    assert before["jobs"][ended] == {"status": "passed", "session_id": "sess-e", "claimed_at": "2026-07-01T00:00:01Z",
                                     "result_id": "0123456789abcdef", "future_note": "kept"}, "前提：已结束的条目带满各项"
    assert store.end_run_as_error(rid, "原因", ended_at="2026-07-01T00:01:00Z") is True
    after = _raw_state(real_aws, rid)
    assert after["jobs"][running] == {"status": "error", "message": "原因", "claimed_at": "2026-07-01T00:00:01Z",
                                      "claim_token": before["jobs"][running]["claim_token"], "future_note": "kept"}
    assert after["jobs"][pending] == {"status": "error", "message": "原因"}
    assert after["jobs"][ended] == before["jobs"][ended]
    assert (after["status"], after["status_group"], after["ended_at"], after["message"]) == (
        "error", "error", "2026-07-01T00:01:00Z", "原因")
    assert after["write_seq"] == before["write_seq"] + 1
    assert store.end_run_as_error(rid, "第二句", ended_at="2026-07-01T00:02:00Z") is False
    assert _raw_state(real_aws, rid) == after


# 部署侧的并发上限（deploy_aws 的 stack.py 里 DEPLOY_SIDE_MAX_CONCURRENCY）：一个 run 里同时执行中的 job 至多这么多个。core 的测试不
# import 部署包，数值照 ADR 0034 机制三②「实测项」写在这里。
_RUNNING_AT_MOST = 20


# DynamoDB 数值类型能存下的最大整数：38 位有效数字、至多 9.99…E+125，读回是 126 位的整数。云端读头时记录格式版本数只受这一点约束
# （`DynamoDBRunStore` 读 META 顶层的 schema_version 接受任意整数值）；协议版本数取自 meta_json，是没有上界的 JSON 整数。两者在原因句里
# 都按字节截断，这里取超过截断上限的值。
_LARGEST_DDB_INTEGER = int("9" * 38) * 10 ** 88


def _widest_reason() -> str:
    """结束写的 error 变体可能带的原因里最长的一句（ADR 0034 机制三②「条目大小」）：在四句原因之间按最终的 UTF-8 字节数取最长。带值
    的两句里，版本数取上界（正负两种都试），写出版本取满 64 字节的两类值（截断过的与恰为上限、不截断的，与 core/tests/test_run_status.py
    钉住上界的那条用例同一组 `_WIDEST_WRITERS`）。原因句的写法与截断见 `gherkai_core.run_status`，最长那一句的字节数在那条用例里钉住，
    这里取到的必须就是它。"""
    from gherkai_core.run_status import (
        DEFINITION_CONTRACT_REASON,
        NO_WORKER_IMAGES_REASON,
        format_mismatch_reason,
        protocol_mismatch_reason,
    )
    from tests.test_run_status import _WIDEST_REASON_BYTES, _WIDEST_WRITERS

    numbers = (_LARGEST_DDB_INTEGER, -_LARGEST_DDB_INTEGER)
    candidates = [DEFINITION_CONTRACT_REASON, NO_WORKER_IMAGES_REASON,
                  *(format_mismatch_reason(found, writer) for found in numbers for writer in _WIDEST_WRITERS),
                  *(protocol_mismatch_reason(found) for found in numbers)]
    widest = max(candidates, key=lambda reason: len(reason.encode()))
    assert len(widest.encode()) == _WIDEST_REASON_BYTES, "前提：取到的是上界那一句"
    return widest


def _widest_run(store, real_aws, tag: str, *, others_finished: bool) -> tuple[str, dict[str, JobState], dict[str, str]]:
    """在真表上建一个按规模上限取最宽形态的 run（ADR 0034 机制三②「实测项」）：`MAX_JOBS_PER_RUN` 个 job，scope 标识与会话标识都取
    上限字节数；`_RUNNING_AT_MOST` 个执行中，带会话、认领时刻与认领标记。其余的形态由 others_finished 定：为 True 时都由执行结果结束，
    带会话、认领时刻与点名明细的标识，状态取各终态值里最长的 aborted（终态写已去掉它们的认领标记）；为 False 时都没有启动（只有状态）。
    建 run 原样写下给出的初始运行态，记录由这一次写建出，不经逐个 job 的认领与终态写；认领标记不在 JobState 里，建 run 之后直接写进执行中
    那几个 job 的原始条目，编码与认领写下的相同。返回 (run_id, 写下的各 job 条目, 执行中各 job 的认领标记)。"""
    import secrets

    from gherkai_core.adapters.run_store.ddb import _CLAIM_TOKEN_BYTES
    from gherkai_core.model import MAX_ID_BYTES, MAX_JOBS_PER_RUN
    from gherkai_core.wire import MAX_SESSION_ID_BYTES

    rid = _uniq(tag)
    real_aws["cleanup_run_id"](rid)
    scope_ids = [f"{i:03d}/".ljust(MAX_ID_BYTES, "s") for i in range(MAX_JOBS_PER_RUN)]
    claimed = "2026-07-01T00:00:01.123456+00:00"
    jobs = {}
    for i, sid in enumerate(scope_ids):
        session = f"sess-{i:03d}-".ljust(MAX_SESSION_ID_BYTES, "v")
        if i < _RUNNING_AT_MOST:
            jobs[sid] = JobState(sid, Status.RUNNING, session_id=session, claimed_at=claimed)
        elif others_finished:
            jobs[sid] = JobState(sid, Status.ABORTED, session_id=session, claimed_at=claimed, result_id=f"{i:016x}")
        else:
            jobs[sid] = JobState(sid, Status.PENDING)
    assert all(len(s.encode()) == MAX_ID_BYTES for s in scope_ids), "前提：scope 标识取满上限"
    assert all(len(js.session_id.encode()) == MAX_SESSION_ID_BYTES for js in jobs.values() if js.session_id), "前提：会话标识取满上限"
    store.create_run(_meta_of(rid, scope_ids), RunState(
        run_id=rid, status=Status.RUNNING, started_at="2026-07-01T00:00:00Z", high_water_mark=10**9,
        claim_count=MAX_JOBS_PER_RUN if others_finished else _RUNNING_AT_MOST, jobs=jobs))
    tokens = {sid: secrets.token_hex(_CLAIM_TOKEN_BYTES) for sid, js in jobs.items() if js.status == Status.RUNNING}
    for sid, token in tokens.items():
        _set_entry_attr(real_aws, rid, sid, "claim_token", token)
    return rid, jobs, tokens


def _entry(js: JobState, **changed) -> dict:
    """一个 job 在真表 jobs Map 里的条目（与 adapter 写下的形态相同：没有值的键不写），changed 是结束写改掉的那几项。"""
    entry = {"status": js.status.value, "session_id": js.session_id, "claimed_at": js.claimed_at, "result_id": js.result_id}
    return {k: v for k, v in {**entry, **changed}.items() if v is not None}


def test_ddb_endings_of_the_widest_run_land_real(real_aws):
    """真 DDB 上一条记录装得下按规模上限取最宽形态的 run 的结束写（ADR 0034 机制三②「条目大小」与「实测项」：结束写给由它结束的 job
    各添一句说明，落在结束这类 run 必须写成的那一次写上）。各对一个这样的 run 写一次，都整条写成、读回的每个条目与预期逐项相同：
    - 处置的结束写：其余由执行结果结束（处置的句子不到 90 字节，给没有启动的 job 添一句也窄于由执行结果结束的条目），说明取处置两行里
      较长的一行；执行中的记 aborted、带那一句，认领标记随之去掉，其余不变。
    - 运行定义不可用时的 error 变体，原因取它可能带的最长的一句（`_widest_reason`），其余 job 的两种形态各写一次：其余由执行结果结束
      （只有执行中的那几个添上原因），与其余都没有启动（每个没有启动的 job 都添上原因）。哪一种更宽取决于原因的长度与由执行结果结束的
      条目多出的会话、认领时刻与点名的标识，两种都写，不论原因句以后变长还是变短都覆盖最宽的那一格。执行中与没有启动的都记 error、带
      那一句，其余属性不变，执行中那几个的认领标记留着（ADR 0034 机制三「run 级状态只进不退」条④的「代价」一项：标记占的字节以同时在
      执行的 job 数为界）。
    超出单条记录的大小上限时这几次写以 ValidationException 失败（不是条件不成立），这条用例随之失败。"""
    store = _ddb_store(real_aws)
    ended_at = "2026-07-01T03:00:00.000000+00:00"

    settle_rows = [ending for ending in RUN_ENDINGS.values() if ending.ends_running_jobs]
    ending = max(settle_rows, key=lambda e: _RUNNING_AT_MOST * len(e.aborted_message.encode()) + len(e.run_message.encode()))
    rid, jobs, _tokens = _widest_run(store, real_aws, "ddb-widest-settle", others_finished=True)
    assert store.end_run(rid, ending, ended_at=ended_at) is True
    raw = _raw_state(real_aws, rid)
    assert (raw["status"], raw["status_group"], raw["message"], raw["ended_at"]) == (
        "aborted", "aborted", ending.run_message, ended_at)
    assert raw["jobs"] == {sid: (_entry(js, status="aborted", message=ending.aborted_message)
                                 if js.status == Status.RUNNING else _entry(js))
                           for sid, js in jobs.items()}

    reason = _widest_reason()
    for others_finished in (True, False):
        tag = "ddb-widest-error-" + ("finished" if others_finished else "not-started")
        rid, jobs, tokens = _widest_run(store, real_aws, tag, others_finished=others_finished)
        assert store.end_run_as_error(rid, reason, ended_at=ended_at) is True
        raw = _raw_state(real_aws, rid)
        assert (raw["status"], raw["status_group"], raw["message"], raw["ended_at"]) == ("error", "error", reason, ended_at)
        assert raw["jobs"] == {sid: (_entry(js, status="error", message=reason, claim_token=tokens.get(sid))
                                     if js.status in (Status.PENDING, Status.RUNNING) else _entry(js))
                               for sid, js in jobs.items()}, tag


# ---- S3ResultStore：真 S3 上按标识存取 ----
def test_s3_result_store_round_trip_real(real_aws):
    """真 S3：每份明细以一个标识存下、按标识取回（含 /:中文 scope_id 的明细，键里只有标识）；同一个 job 以两个标识各存一份互不覆盖；
    不存在的标识取回 None（测试凭证带列举权限时 S3 回 NoSuchKey）。"""
    store = _s3_result_store(real_aws)
    rid = _uniq("s3-rt")
    real_aws["cleanup_prefix"](f"{rid}/")  # 登记清理该 run 的所有对象

    run = _sample_run(rid)
    ids = {jr.scope_id: f"{n:016x}" for n, jr in enumerate(run.details)}
    for jr in run.details:
        store.save_job_result(rid, ids[jr.scope_id], jr)
    for jr in run.details:
        assert store.load_job_result(rid, ids[jr.scope_id]) == jr

    again = run.details[0]
    store.save_job_result(rid, "00000000000000ff", again)
    assert store.load_job_result(rid, "00000000000000ff") == again
    assert store.load_job_result(rid, ids[again.scope_id]) == again  # 前一份仍在

    listed = real_aws["s3"].list_objects_v2(Bucket=real_aws["bucket"], Prefix=f"{rid}/jobs/")
    assert sorted(o["Key"] for o in listed["Contents"]) == sorted(
        f"{rid}/jobs/{i}.json" for i in [*ids.values(), "00000000000000ff"])
    assert store.load_job_result(rid, "ffffffffffffffff") is None  # 这个 run 下从没存过的标识


# ---- 云端提交记录：头加 jobs 对象（ADR 0030 决定六「云端提交记录」条的实测项 1、2、4）----
def _wide_meta(rid: str, n_jobs: int, n_steps: int) -> RunMeta:
    """n_jobs 个 job、每个一个 scenario、n_steps 个约 55 个字符的 step 的运行定义（实测项 1 那一格是 500 × 8）。"""
    from gherkai_core.model import Job, Scenario, Step

    def job(i: int) -> Job:
        sid = f"features/checkout-{i:03d}.feature:{10 + i}"
        return Job(scope_id=sid, scope_name=f"下单流程 {i}", engine="midscene", timeout_s=300.0, scenarios=(
            Scenario(id=sid, name=f"下单流程 {i}", steps=tuple(
                Step(k, "When", f"在结算页填写第 {k} 项收货信息并确认页面显示正确的合计金额与优惠-{i:03d}")
                for k in range(n_steps))),))
    return RunMeta(run_id=rid, created_at="t", jobs=tuple(job(i) for i in range(n_jobs)),
                   deadline_at="2026-01-01T01:00:00+00:00", worker_protocol_version=WORKER_PROTOCOL_VERSION)


def _jobs_keys_real(real_aws, rid: str) -> list[str]:
    listed = real_aws["s3"].list_objects_v2(Bucket=real_aws["bucket"], Prefix=f"definitions/{rid}/")
    return sorted(o["Key"] for o in listed.get("Contents", []))


def test_wide_definition_round_trips_through_head_and_jobs_object_real(real_aws):
    """实测项 1：约 550KB 的定义（500 个 job、每个 8 个 step）建 run 之后读回，读回的运行定义与写入的相同；jobs 对象超过单条记录的
    上限，头仍只有几百字节。"""
    from gherkai_core.serialize import run_meta_to_dict

    store = _ddb_store(real_aws)
    rid = _uniq("wide-def")
    real_aws["cleanup_run_id"](rid)
    meta = _wide_meta(rid, 500, 8)
    store.create_run(meta, RunState(run_id=rid, status=Status.PENDING,
                                    jobs={j.scope_id: JobState(j.scope_id, Status.PENDING) for j in meta.jobs}))

    assert store.load_run_meta(rid) == meta
    [key] = _jobs_keys_real(real_aws, rid)
    size = real_aws["s3"].head_object(Bucket=real_aws["bucket"], Key=key)["ContentLength"]
    assert size > 409_600, f"前提：jobs 对象应超过单条记录的上限，实际 {size} 字节"
    head = real_aws["ddb"].Table(real_aws["table_name"]).get_item(
        Key={"run_id": rid, "item_type": "META"}, ConsistentRead=True)["Item"]
    assert len(head["meta_json"].encode("utf-8")) < 1024
    assert json_doc(real_aws["s3"].get_object(Bucket=real_aws["bucket"], Key=key)["Body"].read().decode("utf-8"), end="") == \
        run_meta_to_dict(meta)["jobs"]


def _snapshot_real(real_aws, rid: str):
    table = real_aws["ddb"].Table(real_aws["table_name"])
    items = tuple(table.get_item(Key={"run_id": rid, "item_type": t}, ConsistentRead=True).get("Item") for t in ("META", "STATE"))
    objects = {k: real_aws["s3"].get_object(Bucket=real_aws["bucket"], Key=k)["Body"].read() for k in _jobs_keys_real(real_aws, rid)}
    return items[0], items[1], objects


def test_recreating_a_run_changes_no_record_real(real_aws, monkeypatch):
    """实测项 2：同一个 run 标识再建一次。键不同时以 run 已存在失败，头、运行态与先前的 jobs 对象都不改，只多出一个没有记录指向的
    jobs 对象，头的条件写被挡下时错误里带回的是先建的那份头；让再建每次都取到相同的键（随机段的来源固定住）时，jobs 对象的条件写得到
    412（PreconditionFailed），换键仍是同一个键，以 run 已存在失败，什么都不改、也不多出对象。受限角色下的 412 要部署之后另核。"""
    from botocore.exceptions import ClientError

    from gherkai_core.adapters.run_store import jobs_object

    store = _ddb_store(real_aws)
    for same_key in (False, True):
        rid = _uniq(f"recreate-{'same' if same_key else 'new'}-key")
        real_aws["cleanup_run_id"](rid)
        if same_key:
            monkeypatch.setattr(jobs_object, "_new_segment", lambda: "0" * 32)
        meta = _sample_run(rid).run_meta
        store.create_run(meta, RunState(run_id=rid, status=Status.PENDING,
                                        jobs={j.scope_id: JobState(j.scope_id, Status.PENDING) for j in meta.jobs}))
        before = _snapshot_real(real_aws, rid)
        got = outcome(store.create_run, _wide_meta(rid, 2, 1), RunState(run_id=rid, status=Status.PENDING, jobs={}))
        after = _snapshot_real(real_aws, rid)
        assert got == Raised(RunAlreadyExists, f"run {rid} 已存在，不重新建立")
        assert after[:2] == before[:2]
        if same_key:
            # 说明的后半句出自 S3、用例固定不了：按错误码与操作比
            assert typed(Raised.of(got.error.__cause__)) == typed(Raised(ClientError, matching_text(
                r"An error occurred \(PreconditionFailed\) when calling the PutObject operation: .*")))
            assert after[2] == before[2]
        else:
            assert {k: after[2][k] for k in before[2]} == before[2] and len(after[2]) == len(before[2]) + 1
            # 头的条件写被挡下时错误里带回已有的头（ReturnValuesOnConditionCheckFailure），它指向先建的 jobs 对象
            assert got.error.__cause__.response["Item"]["jobs_ref"] == {"S": before[0]["jobs_ref"]}
        assert store.load_run_meta(rid) == meta
        monkeypatch.undo()


# ---- 建 run 与认领的条件写在真实的表与桶上被自己先前已写成的结果挡下（ADR 0030 决定六「建 run 是条件写」条；认领见 ADR 0034
# 机制三「run 级状态只进不退」条④的「代价」一项，另有被别的认领方挡下、不认作自己的写的一条）----
def _store_with_retry_mode(real_aws, mode: str):
    """用指定重试模式（legacy 或 standard，其余取 SDK 缺省）的 client 装配 DynamoDBRunStore，返回 (store, DDB client, S3 client)。"""
    import boto3
    from botocore.config import Config

    from gherkai_core.adapters.run_store.ddb import DynamoDBRunStore
    from gherkai_core.adapters.run_store.jobs_object import S3JobsObjects
    from tests.conftest import DEFINITIONS_PREFIX

    region = real_aws["s3"].meta.region_name
    cfg = Config(retries={"mode": mode})
    table = boto3.resource("dynamodb", region_name=region, config=cfg).Table(real_aws["table_name"])
    s3 = boto3.client("s3", region_name=region, config=cfg)
    store = DynamoDBRunStore(table, jobs_objects=S3JobsObjects(s3, real_aws["bucket"], DEFINITIONS_PREFIX))
    return store, table.meta.client, s3


def _lose_the_first_response(client, operation: str, *, target) -> tuple[list, list]:
    """client 上第一次 target 不为 None 的 operation 请求照常发给 AWS、等它完成，然后把收到的响应丢掉，向 SDK 报成读超时：服务端已经
    执行了这次请求，客户端没有拿到响应。SDK 按可重试的错误重发，重发照常发给 AWS，被第一次写下的内容挡下。target(请求正文或
    request_dict) 给出这次请求写的是哪一项（DDB 为 item_type，S3 为 URL），不关心的请求返回 None。

    丢响应这一步由用例注入，不靠很短的读超时去碰：那样做时客户端在请求到达之前就关掉了连接，服务端未必执行它（同一台机器上 50 毫秒的
    读超时，一次执行里 UpdateItem 写成了，另一次执行里 PutItem 没有写成），要测的情形时有时无。要核的是真实的服务对重发怎样答复，
    这一半照常经过 AWS。

    返回 (记录, 被丢掉的响应的状态码)：记录逐次尝试 (目标, 尝试序号, 结果, 是否收到响应)；收到响应时结果是错误码（没有错误码时为 HTTP
    状态码），没有收到时是异常类名。"""
    from botocore.exceptions import ReadTimeoutError

    dropped: list = []
    log: list = []

    def before_send(request=None, **kw):
        which = target(request)
        if dropped or which is None:
            return None
        response = client._endpoint.http_session.send(request)  # 照常发出、等到响应：服务端已执行这次请求
        dropped.append(response.status_code)
        raise ReadTimeoutError(endpoint_url=request.url)  # 丢掉响应，按读超时报给 SDK，SDK 照常按可重试的错误处理

    def on_attempt(response=None, attempts=None, caught_exception=None, request_dict=None, **kw):
        which = target(request_dict)
        if which is None:
            return None
        if response is None:
            outcome = type(caught_exception).__name__
        else:
            outcome = response[1].get("Error", {}).get("Code") or str(response[0].status_code)
        log.append((which, attempts, outcome, response is not None))
        return None  # 重不重发交给 SDK 自己的重试逻辑

    service = client.meta.service_model.service_id.hyphenize()
    client.meta.events.register_first(f"before-send.{service}.{operation}", before_send)
    client.meta.events.register(f"needs-retry.{service}.{operation}", on_attempt)
    return log, dropped


def _ddb_item_type(request) -> str | None:
    """PutItem 请求写的条目的 item_type；request 是发出之前的请求（before-send）或 request_dict（needs-retry）。"""
    body = request.body if hasattr(request, "body") else request.get("body")
    return json.loads(body or b"{}").get("Item", {}).get("item_type", {}).get("S")


def _s3_url(request) -> str | None:
    """PutObject 请求的 URL（含对象键），同上两种形态。"""
    return request.url if hasattr(request, "url") else request.get("url")


@pytest.mark.parametrize("step", ["jobs_object", "META", "STATE"])
@pytest.mark.parametrize("mode", ["legacy", "standard"])
def test_create_run_takes_its_own_lost_write_as_written_real(real_aws, mode, step):
    """建 run 的一步「已写成而响应丢失」（第一次请求照常写成，响应被用例丢掉、报成读超时）：SDK 重发，重发被第一次写下的内容挡下
    （DDB 条件不成立、S3 得到 412），建 run 按建成返回，记录完整：读回的运行定义与运行态与写入的相同，头指向的 jobs 对象取得回。
    jobs 对象那一步换了键，先前那个对象没有记录指向、留在桶里。逐次尝试都记下来核对：第一次确实写成了、SDK 只重发一次、重发得到的
    正是被自己挡下的那种答复。"""
    store, ddb_client, s3 = _store_with_retry_mode(real_aws, mode)
    if step == "jobs_object":
        log, dropped = _lose_the_first_response(s3, "PutObject", target=_s3_url)
        blocked_by_itself = "PreconditionFailed"
    else:
        log, dropped = _lose_the_first_response(
            ddb_client, "PutItem", target=lambda r: step if _ddb_item_type(r) == step else None)
        blocked_by_itself = "ConditionalCheckFailedException"
    rid = _uniq(f"lost-{step.lower()}-{mode}")
    real_aws["cleanup_run_id"](rid)
    meta = _sample_run(rid).run_meta
    state = RunState(run_id=rid, status=Status.PENDING, started_at="t", ended_at=None, high_water_mark=None, message=None,
                     claim_count=0, jobs={j.scope_id: JobState(scope_id=j.scope_id, status=Status.PENDING, session_id=None,
                                                               claimed_at=None, result_id=None, message=None) for j in meta.jobs})

    store.create_run(meta, state)

    assert dropped == [200], f"第一次请求没有写成（状态码 {dropped}），没有测到要测的情形"
    first_target, _, first_outcome, first_responded = log[0]
    assert (first_outcome, first_responded) == ("ReadTimeoutError", False)
    resends = [outcome for which, attempt, outcome, _ in log if which == first_target and attempt > 1]
    assert resends == [blocked_by_itself]  # SDK 只重发一次，真实的服务答复的是被第一次写下的内容挡下

    assert store.load_run_meta(rid) == meta
    assert store.load_run_state(rid) == state
    head, raw_state, objects = _snapshot_real(real_aws, rid)
    assert raw_state["write_seq"] == 0 and raw_state["claim_count"] == 0
    keys = _jobs_keys_real(real_aws, rid)
    referenced = [k for k in keys if head["jobs_ref"] == f"s3://{real_aws['bucket']}/{k}"]
    assert len(referenced) == 1
    assert len(keys) == (2 if step == "jobs_object" else 1)


def _ddb_claim(request) -> str | None:
    """UpdateItem 请求是不是认领（认领的更新表达式里有认领计数的占位名）：是则为 "claim"，否则为 None；同上两种形态。"""
    body = request.body if hasattr(request, "body") else request.get("body")
    names = json.loads(body or b"{}").get("ExpressionAttributeNames", {})
    return "claim" if names.get("#cc") == "claim_count" else None


def _claim_tokens_sent(client) -> list:
    """记下 client 上每次认领调用写下的认领标记（取自请求正文里 `:tk` 的值）。before-call 事件按调用触发、不按 SDK 的重发触发，一次调用
    记一个。"""
    sent: list = []

    def before_call(params=None, **kw):
        body = json.loads(params.get("body") or b"{}")
        if body.get("ExpressionAttributeNames", {}).get("#cc") == "claim_count":
            sent.append(body["ExpressionAttributeValues"][":tk"]["S"])

    client.meta.events.register("before-call.dynamodb.UpdateItem", before_call)
    return sent


class _InjectedBody:
    """用例给出的答复的正文：AWSResponse 经 `raw.stream()` 读出正文。"""

    def __init__(self, data: bytes) -> None:
        self._data = data

    def stream(self, **kw):
        yield self._data


def _answer_the_first_request_before_sending(client, operation: str, *, target, before_answer) -> list:
    """client 上第一次 target 不为 None 的 operation 请求不发给 AWS：先调用 before_answer（把另一方的写固定在这次请求与 SDK 的重发之间），
    再由用例答复一个可重试的错误（HTTP 500，错误码 InternalServerError）。SDK 按可重试的错误重发，重发照常发给 AWS。返回逐次尝试的记录
    (尝试序号, 结果)：收到答复时结果是错误码（没有错误码时为 HTTP 状态码），没有收到时是异常类名。"""
    from botocore.awsrequest import AWSResponse

    answered: list = []
    log: list = []

    def before_send(request=None, **kw):
        if answered or target(request) is None:
            return None
        answered.append(True)
        before_answer()
        body = json.dumps({"__type": "com.amazonaws.dynamodb.v20120810#InternalServerError",
                           "message": "用例在发送之前给出的答复"}).encode()
        return AWSResponse(request.url, 500, {"Content-Type": "application/x-amz-json-1.0"}, _InjectedBody(body))

    def on_attempt(response=None, attempts=None, caught_exception=None, request_dict=None, **kw):
        if target(request_dict) is None:
            return None
        if response is None:
            log.append((attempts, type(caught_exception).__name__))
        else:
            log.append((attempts, response[1].get("Error", {}).get("Code") or str(response[0].status_code)))
        return None  # 重不重发交给 SDK 自己的重试逻辑

    service = client.meta.service_model.service_id.hyphenize()
    client.meta.events.register_first(f"before-send.{service}.{operation}", before_send)
    client.meta.events.register(f"needs-retry.{service}.{operation}", on_attempt)
    return log


@pytest.mark.parametrize("mode", ["legacy", "standard"])
def test_a_claim_takes_its_own_lost_write_as_claimed_real(real_aws, mode):
    """认领的条件写「已写成而响应丢失」（第一次请求照常写成，响应被用例丢掉、报成读超时）：SDK 重发，重发被第一次写下的 running 挡下，
    认领按成功返回（ADR 0034 机制三「run 级状态只进不退」条④的「代价」一项）。记录里这个 job 是 running、认领时刻是这次写下的值、认领
    标记是这次请求写下的那一个（16 个十六进制字符），认领计数与写入序号为 1；逐次尝试记下两次，第二次得到条件不成立。认出自己的写凭的是
    真实的服务在条件不成立时随错误带回的条目里的认领标记。"""
    store, ddb_client, _ = _store_with_retry_mode(real_aws, mode)
    rid = _uniq(f"lost-claim-{mode}")
    real_aws["cleanup_run_id"](rid)
    meta = _sample_run(rid).run_meta
    sid = meta.jobs[0].scope_id
    store.create_run(meta, RunState(run_id=rid, status=Status.PENDING, started_at="t",
                                    jobs={j.scope_id: JobState(j.scope_id, Status.PENDING) for j in meta.jobs}))
    log, dropped = _lose_the_first_response(ddb_client, "UpdateItem", target=_ddb_claim)
    sent = _claim_tokens_sent(ddb_client)
    claimed_at = "2026-07-01T00:01:00.123456+00:00"

    assert store.try_claim_job(rid, sid, claimed_at=claimed_at) is True

    assert dropped == [200], f"第一次请求没有写成（状态码 {dropped}），没有测到要测的情形"
    assert [(attempt, outcome, responded) for _, attempt, outcome, responded in log] == [
        (1, "ReadTimeoutError", False), (2, "ConditionalCheckFailedException", True)]
    assert store.load_run_state(rid) == _state(rid, Status.RUNNING, {
        sid: _job(sid, Status.RUNNING, claimed_at=claimed_at), meta.jobs[1].scope_id: _job(meta.jobs[1].scope_id, Status.PENDING)},
        started_at="t", claim_count=1)
    _, raw_state, _ = _snapshot_real(real_aws, rid)
    assert (raw_state["claim_count"], raw_state["write_seq"]) == (1, 1)
    [token] = sent
    assert re.fullmatch(r"[0-9a-f]{16}", token) and raw_state["jobs"][sid]["claim_token"] == token


@pytest.mark.parametrize("mode", ["legacy", "standard"])
def test_a_resent_claim_stopped_by_another_claimant_at_the_same_instant_is_not_taken_real(real_aws, mode):
    """两方用同一个认领时刻（同一微秒）认领同一个 job（ADR 0034 机制三「run 级状态只进不退」条④的「代价」一项）：先写的一方照常写成；
    后写的一方的第一次请求不发给 AWS，由用例在发送之前答复一个可重试的错误（500），SDK 重发的那一次真实送达，被先写的一方的认领挡下、
    得到条件不成立。带回的认领时刻与后写的一方的相同，认领标记是先写的一方的：只有先写的一方返回 True；认领计数与写入序号各为 1，条目
    里的认领标记是先写的一方写下的、没有变。"""
    store, ddb_client, _ = _store_with_retry_mode(real_aws, mode)
    first = _ddb_store(real_aws)
    rid = _uniq(f"same-instant-{mode}")
    real_aws["cleanup_run_id"](rid)
    meta = _sample_run(rid).run_meta
    sid = meta.jobs[0].scope_id
    store.create_run(meta, RunState(run_id=rid, status=Status.PENDING, started_at="t",
                                    jobs={j.scope_id: JobState(j.scope_id, Status.PENDING) for j in meta.jobs}))
    claimed_at = "2026-07-01T00:01:00.123456+00:00"
    first_claim: list = []

    def first_claims():
        first_claim.append(first.try_claim_job(rid, sid, claimed_at=claimed_at))
        first_claim.append(_raw_state(real_aws, rid))

    log = _answer_the_first_request_before_sending(ddb_client, "UpdateItem", target=_ddb_claim,
                                                   before_answer=first_claims)
    sent = _claim_tokens_sent(ddb_client)

    assert store.try_claim_job(rid, sid, claimed_at=claimed_at) is False

    assert first_claim[0] is True
    assert log == [(1, "InternalServerError"), (2, "ConditionalCheckFailedException")]
    after = _raw_state(real_aws, rid)
    assert (after["claim_count"], after["write_seq"]) == (1, 1)
    entry = after["jobs"][sid]
    assert entry == first_claim[1]["jobs"][sid] and (entry["status"], entry["claimed_at"]) == ("running", claimed_at)
    [later] = sent
    assert re.fullmatch(r"[0-9a-f]{16}", entry["claim_token"]) and entry["claim_token"] != later


def test_missing_jobs_object_reads_as_missing_key_with_list_permission_real(real_aws):
    """删去 jobs 对象之后读整份定义：有桶的列举权限时（执行本测试的凭证）得到「键不存在」。没有列举权限时得到拒绝访问，要以按最小
    权限授予的角色另核。"""
    from gherkai_core.adapters.run_store.jobs_object import JobsObjectFailure, JobsObjectUnreadable

    store = _ddb_store(real_aws)
    rid = _uniq("jobs-gone")
    real_aws["cleanup_run_id"](rid)
    meta = _sample_run(rid).run_meta
    store.create_run(meta, RunState(run_id=rid, status=Status.PENDING, jobs={}))
    [key] = _jobs_keys_real(real_aws, rid)
    real_aws["s3"].delete_object(Bucket=real_aws["bucket"], Key=key)
    got = outcome(store.load_run_meta, rid)
    assert (got, got.error.failure, got.error.error_code) == (Raised(
        JobsObjectUnreadable, f"读取 run {rid} 的提交记录里的 job 列表（s3://{real_aws['bucket']}/{key}）失败：对象不存在"),
        JobsObjectFailure.MISSING, "NoSuchKey")


def test_store_without_jobs_objects_reports_missing_wiring_real(real_aws):
    """实测项 4：没给 jobs 对象存取的 DynamoDBRunStore，建 run 与读整份定义都报装配缺失（不带多行参数的 run 同样报，什么都不写）；
    只读头的读照常。"""
    from gherkai_core.adapters.run_store.ddb import DynamoDBRunStore

    rid = _uniq("no-wiring")
    real_aws["cleanup_run_id"](rid)
    meta = _sample_run(rid).run_meta
    _ddb_store(real_aws).create_run(meta, RunState(run_id=rid, status=Status.PENDING, jobs={}))
    bare = DynamoDBRunStore(real_aws["ddb"].Table(real_aws["table_name"]))
    other = _uniq("no-wiring-create")
    real_aws["cleanup_run_id"](other)
    unwired = Raised(RuntimeError, "本进程的 RunStore 没有配置提交记录里 job 列表的存取，建不了 run、也读不了整份提交记录"
                                   "（配置缺失：起 RunStore 的地方须注入 jobs_objects）")
    assert outcome(bare.create_run, _sample_run(other).run_meta, RunState(run_id=other, status=Status.PENDING, jobs={})) == unwired
    assert outcome(bare.load_run_meta, rid) == unwired
    assert typed(bare.peek_definition_header(rid)) == typed(DefinitionHeader(
        schema_version=2, cli_version=None, deadline_at=datetime(2026, 6, 29, 2, 15, tzinfo=timezone.utc)))
    assert bare.load_run_state(rid) == _state(rid, Status.PENDING, {}, started_at=None)
    assert _snapshot_real(real_aws, other) == (None, None, {})


# ============================================================================
# DDB 400KB item 上限：moto 抓不到的真语义（真连独有价值，见 tests/README + ADR 0030 决定六）
# moto 5.x 只在 put_item 校验 400KB、update_item 增量路径**零校验**；真 DDB 对两条路径都计入 400KB。
# ============================================================================


def test_ddb_state_item_grows_past_400kb_on_incremental_update_real(real_aws):
    """真 DDB：STATE item 经反复 `SET jobs.#sid` 增量长大、整个 item 越过 400KB 时 update_item 抛 ValidationException。

    钉「STATE 控制面 jobs Map 无上限保护」这个真实天花板——**运行态只在 runs 表里**（产物桶里只放提交记录的 jobs 对象），
    jobs 规模撞 400KB 无兜底。moto **只在 put_item 校验 400KB、update_item 增量路径零校验**（实测连刷近 1MB 全 ACCEPT），
    故只有真 DDB 能证。session_id 是 `_job_state_to_item` 里唯一可控放大点（每 entry 塞 ~30KB）。
    """
    from botocore.exceptions import ClientError

    store = _ddb_store(real_aws)
    rid = _uniq("ddb-400k-state")
    real_aws["cleanup_run_id"](rid)  # 撞限那次 update 失败、item 停在 <400KB，仍登记兜底清理

    scope_ids = [f"scope-{i:03d}" for i in range(100)]  # 执行中的写只写运行态里已有的 job：建 run 时先放好（每个条目很小）
    store.create_run(rid_meta := _sample_run(rid).run_meta,
                     RunState(run_id=rid, status=Status.PENDING, jobs={sid: JobState(sid, Status.PENDING) for sid in scope_ids}))
    del rid_meta

    big = "x" * 30000  # 每个 job entry ~30KB（session_id 放大点）；~14 个即越 400KB

    def grow() -> None:
        for sid in scope_ids:  # 硬上限防死循环（远早于此就该撞限）
            store.update_job_state(rid, JobState(sid, Status.RUNNING, session_id=big))

    got = outcome(grow)
    # 错误的说明出自 DynamoDB、用例固定不了：按错误码与说明里提到大小比；不写死字节数与次数，上限或服务的版本变了照样成立
    assert typed(got) == typed(Raised(ClientError, matching_text(
        r"An error occurred \(ValidationException\) when calling the UpdateItem operation: (?i:.*size.*)"))), \
        f"应因 STATE item 超 400KB 抛 ValidationException，实际 {got!r}"


def test_ddb_empty_string_scalar_and_map_entry_real(real_aws):
    """真 DDB（2026）空串行为的回归基线：使 run 成为终态的终态写写 ended_at=""（顶层标量 SET）、执行中的写写 session_id=""
    （原生 Map entry 内空串）被接受、读回仍 ""。区分 ""-存（空串）与 None-omit（键消失）两条真代码路径。

    空串是 DDB 史上最著名的 moto/真分叉源。现代真 DDB（2020 后）已放行非 key String 空串，故此测在真 AWS 上
    会通过——它是「把当前真语义固化成回归基线」的 pin 测试（moto 对空串一律 ACCEPT、不能作权威）。
    与 test_ddb_session_id_none_omitted_real（None-omit）互补：`if session_id is not None` vs 收尾时恒 SET ended_at。
    """
    store = _ddb_store(real_aws)
    rid = _uniq("ddb-emptystr")
    real_aws["cleanup_run_id"](rid)

    meta = _sample_run(rid).run_meta
    sid = meta.jobs[0].scope_id
    store.create_run(meta, RunState(run_id=rid, status=Status.PENDING,
                                    jobs={sid: JobState(sid, Status.PENDING)}))
    assert store.update_job_state(rid, JobState(sid, Status.RUNNING, session_id="")) is True  # 空串 Map entry
    # 空串顶层标量；给出的终态不带会话，库中的空串会话保留
    assert store.commit_job_states(rid, [JobState(sid, Status.PASSED)], ended_at="") is CommitOutcome.ENDED_RUN
    # 注：若未来真 DDB 意外改回拒空串，此断言会红——届时改断 pytest.raises 并更新 README 分叉说明。
    final = store.load_run_state(rid)
    assert final.ended_at == ""                       # 空串顶层标量存/读回
    assert final.jobs[sid].session_id == ""            # 空串 Map entry 存/读回
