"""DynamoDBRunStore 的状态分组属性（写入规则见 ADR 0030 决定六「runs 表只有一个 GSI」条）。

不变量分两半：写 run 级 `status` 的路径在写之后建立 `status_group` 与 `status` 的对应（非终态为 `live`，终态为该终态的
状态值），含 `create_run` 传入终态初始状态的情形，以及带结果的 job 终态写 `commit_job_states`、结束写 `end_run` 与它的 error 变体
`end_run_as_error`；不写 run 级
`status` 的路径（投影的标量一步、全 pending 的投影、写不成的执行中写）保持已有的对应，写之前缺分组属性的记录写之后仍缺。投影只在
把 job 写成 running 的那次逐 job 写里写 run 级 `status` 与分组。断言直接读 STATE item 的原始属性：分组属性不进 `RunState`，经
`load_run_state` 看不到它。读回的条目、索引查询的结果与发出的请求都整份与本文件写出的字面量比对，期望值在本文件按上述规则独立写出，
不调用被测的派生函数；认领标记与 jobs 对象的地址是写入时随机生成的，用例固定不了，按要素比。

本机后端没有索引、不写分组属性，所以这里只有 DynamoDB 一侧。
"""
from __future__ import annotations

import dataclasses
import random
import sys
from decimal import Decimal
from pathlib import Path

import pytest

from gherkai_core.errors import RunAlreadyExists
from gherkai_core.model import JobState, RunMeta, RunState, Status
from gherkai_core.run_status import RUN_ENDINGS, CommitOutcome
from gherkai_core.wire import WORKER_PROTOCOL_VERSION
from tests.conftest import STATUS_GROUP_INDEX

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli" / "tests"))
from _exits import AwsRequest, Raised, aws_requests, matching_text, outcome, typed  # noqa: E402

_TERMINAL = (Status.PASSED, Status.FAILED, Status.ERROR, Status.SKIPPED, Status.ABORTED)
_ARNS = ["arn:aws:ecs:us-east-1:111122223333:task-definition/gherkai-worker-novaact:7"]
_CREATED = "2026-11-12T00:00:00Z"
_ENDED = "2026-11-12T01:00:00Z"
_ERROR_REASON = "提交记录不完整或形态不对"
# 认领时随机生成的认领标记（16 位十六进制）：用例固定不了，按要素比
_TOKEN = matching_text("[0-9a-f]{16}")


def _expected_group(status: str) -> str:
    """规则的独立写法：pending 与 running 归 `live`，其余各自以状态值成组。"""
    return "live" if status in (Status.PENDING.value, Status.RUNNING.value) else status


def _meta(run_id: str = "run-1", *scope_ids: str) -> RunMeta:
    from gherkai_core.model import Job, Scenario, Step
    ids = scope_ids or ("a", "b")
    jobs = tuple(
        Job(scope_id=s, scope_name=s, engine="novaact",
            scenarios=(Scenario(id=f"{s}:1", name="s", steps=(Step(index=0, keyword="Given", text="x"),)),), timeout_s=300.0)
        for s in ids
    )
    return RunMeta(run_id=run_id, created_at=_CREATED, jobs=jobs,
                   worker_task_defs={"novaact": _ARNS[0]}, deadline_at="2026-01-01T01:00:00+00:00",
                   worker_protocol_version=WORKER_PROTOCOL_VERSION)


def _initial(meta: RunMeta, status: Status = Status.PENDING) -> RunState:
    return RunState(
        run_id=meta.run_id, status=status,
        jobs={j.scope_id: JobState(scope_id=j.scope_id, status=Status.PENDING) for j in meta.jobs},
        started_at=_CREATED,
    )


def _projection(meta: RunMeta, hwm: int, **job_status: Status) -> RunState:
    """投影：各 job 取给定状态（未给的仍 pending）；run 级值无关紧要，投影写不按它落库。"""
    state = _initial(meta)
    jobs = {sid: dataclasses.replace(js, status=job_status.get(sid, Status.PENDING)) for sid, js in state.jobs.items()}
    return dataclasses.replace(state, jobs=jobs, high_water_mark=hwm)


@pytest.fixture
def table(aws):
    return aws["ddb"].Table(aws["table_name"])


@pytest.fixture
def store(table, jobs_objects):
    from gherkai_core.adapters.run_store.ddb import DynamoDBRunStore
    return DynamoDBRunStore(table, jobs_objects=jobs_objects)


def _raw(table, run_id: str = "run-1") -> dict:
    return table.get_item(Key={"run_id": run_id, "item_type": "STATE"}, ConsistentRead=True)["Item"]


def _assert_corresponds(table, run_id: str = "run-1") -> None:
    """随机写序列的性质：分组与状态对应（这一条用例的写序列是随机的，没有可以逐条写出的整份期望）。"""
    item = _raw(table, run_id)
    assert item.get("status_group") == _expected_group(item["status"]), item


def _drop_group(table, run_id: str = "run-1") -> None:
    """造一条缺分组属性的 STATE：早于这一形态写出的记录（ADR 0030 决定六所列的两个来源）只能这样构造。去掉之后的条目是原来的条目少了
    分组属性。"""
    before = _raw(table, run_id)
    table.update_item(Key={"run_id": run_id, "item_type": "STATE"}, UpdateExpression="REMOVE status_group")
    assert typed(_raw(table, run_id)) == typed({k: v for k, v in before.items() if k != "status_group"})


# ---------- 期望里的条目与请求 ----------

def _jobs(**entries: dict) -> dict:
    """STATE 条目里的 jobs：未给的 a、b 是只有状态 pending 的条目。"""
    return {"a": {"status": "pending"}, "b": {"status": "pending"}, **entries}


def _state(jobs: dict, *, status: str, group: str | None, write_seq: int, claim_count: int = 0, run_id: str = "run-1",
           **more) -> dict:
    """期望里的一条 STATE 条目（读回的原始属性）：建 run 时写下的几项取 `_meta` 与 `_initial` 给的值，数值属性读回是 Decimal；group 为
    None 时条目里没有分组属性；more 是另有的顶层属性（结束时刻、run 级说明、HWM）。"""
    item = {"run_id": run_id, "item_type": "STATE", "status": status, "started_at": _CREATED, "jobs": jobs,
            "claim_count": Decimal(claim_count), "worker_task_def_arns": _ARNS, "write_seq": Decimal(write_seq), **more}
    if group is not None:
        item["status_group"] = group
    return item


_DEADLINE_JOB = "这个 run 已超过允许运行的时间，job 没有启动"
_DEADLINE_RUN = "已超过允许运行的时间"


def _deadline_ended(*, group: str | None = "aborted") -> dict:
    """建好的 run（a、b 都 pending）经到期的结束写之后的 STATE 条目。"""
    return _state({"a": {"status": "skipped", "message": _DEADLINE_JOB}, "b": {"status": "skipped", "message": _DEADLINE_JOB}},
                  status="aborted", group=group, write_seq=1, ended_at=_ENDED, message=_DEADLINE_RUN)


_KEY = {"run_id": "run-1", "item_type": "STATE"}


def _update(params: dict) -> AwsRequest:
    return AwsRequest("dynamodb", "UpdateItem", {"TableName": "gherkai-runs", "Key": _KEY, **params})


def _state_read() -> AwsRequest:
    """读 STATE 的那一次强一致读。"""
    return AwsRequest("dynamodb", "GetItem", {"TableName": "gherkai-runs", "Key": _KEY, "ConsistentRead": True})


def _claim_request(sid: str, claimed_at: str) -> AwsRequest:
    """认领 sid 的那一次更新：job 写成 running，run 级状态与分组写成 running 与 live，认领计数与写入序号各加一。"""
    return _update({
        "UpdateExpression": ("SET jobs.#sid.#st = :running, #st = :rst, #sg = :rsg, #cc = if_not_exists(#cc, :zero) + :one, "
                             "#ws = if_not_exists(#ws, :ws0) + :ws1, jobs.#sid.claimed_at = :ca, jobs.#sid.claim_token = :tk"),
        "ExpressionAttributeNames": {"#sid": sid, "#cc": "claim_count", "#st": "status", "#sg": "status_group", "#ws": "write_seq"},
        "ExpressionAttributeValues": {":running": "running", ":pending": "pending", ":zero": 0, ":one": 1, ":rst": "running",
                                      ":rsg": "live", ":ws0": 0, ":ws1": 1, ":ca": claimed_at, ":tk": _TOKEN},
        "ConditionExpression": "jobs.#sid.#st = :pending AND #st IN (:pending, :running)",
        "ReturnValuesOnConditionCheckFailure": "ALL_OLD"})


def _job_write_request(sid: str, session_id: str) -> AwsRequest:
    """前台把 sid 写成 running、带会话的那一次更新（没有给出的认领时刻、说明与明细标识从条目里去掉）。"""
    return _update({
        "UpdateExpression": ("SET jobs.#sid.#st = :running, jobs.#sid.#j_session_id = :j_session_id, #st = :rst, #sg = :rsg, "
                             "#ws = if_not_exists(#ws, :ws0) + :ws1 REMOVE jobs.#sid.#j_claimed_at, jobs.#sid.#j_message, "
                             "jobs.#sid.#j_result_id"),
        "ExpressionAttributeNames": {"#sid": sid, "#st": "status", "#sg": "status_group", "#ws": "write_seq",
                                     "#j_claimed_at": "claimed_at", "#j_message": "message", "#j_result_id": "result_id",
                                     "#j_session_id": "session_id"},
        "ExpressionAttributeValues": {":pending": "pending", ":running": "running", ":rst": "running", ":rsg": "live", ":ws0": 0,
                                      ":ws1": 1, ":j_session_id": session_id},
        "ConditionExpression": ("attribute_exists(run_id) AND #st IN (:pending, :running) AND "
                                "jobs.#sid.#st IN (:pending, :running)"),
        "ReturnValuesOnConditionCheckFailure": "ALL_OLD"})


def _hwm_request(hwm: int) -> AwsRequest:
    """投影的标量一步：只推进 HWM，条件要求 HWM 不倒退、run 未结束。"""
    return _update({
        "UpdateExpression": "SET high_water_mark = :h",
        "ConditionExpression": "(attribute_not_exists(high_water_mark) OR high_water_mark <= :h) AND #st IN (:pending, :running)",
        "ExpressionAttributeNames": {"#st": "status"},
        "ExpressionAttributeValues": {":h": hwm, ":pending": "pending", ":running": "running"}})


def _projected_running_request(sid: str, hwm: int) -> AwsRequest:
    """投影把 sid 写成 running 的那一次逐 job 写：run 级状态与分组同写成 running 与 live。"""
    return _update({
        "UpdateExpression": "SET jobs.#sid.#st = :st, #ws = if_not_exists(#ws, :ws0) + :ws1, #st = :rst, #sg = :rsg",
        "ConditionExpression": ("(attribute_not_exists(high_water_mark) OR high_water_mark <= :h) AND "
                                "jobs.#sid.#st IN (:pending, :running) AND (jobs.#sid.#st <> :st) AND #st IN (:pending, :running)"),
        "ExpressionAttributeNames": {"#sid": sid, "#st": "status", "#ws": "write_seq", "#sg": "status_group"},
        "ExpressionAttributeValues": {":st": "running", ":h": hwm, ":pending": "pending", ":running": "running", ":ws0": 0,
                                      ":ws1": 1, ":rst": "running", ":rsg": "live"}})


def _commit_request(jobs: dict, *, status: str, seen: int, ended_at: str | None = None) -> AwsRequest:
    """带结果的 job 终态写：整体替换 jobs，run 级状态与分组同写，条件是 run 未结束、写入序号仍是读到的 seen；使 run 成为终态时另写
    结束时刻。"""
    values = {":jobs": jobs, ":pending": "pending", ":running": "running", ":rst": status, ":rsg": _expected_group(status),
              ":ws0": 0, ":ws1": 1, ":seen": seen}
    expression = "SET jobs = :jobs, #st = :rst, #sg = :rsg, #ws = if_not_exists(#ws, :ws0) + :ws1"
    if ended_at is not None:
        expression += ", ended_at = :e"
        values[":e"] = ended_at
    return _update({
        "UpdateExpression": expression,
        "ExpressionAttributeNames": {"#st": "status", "#sg": "status_group", "#ws": "write_seq"},
        "ExpressionAttributeValues": values,
        "ConditionExpression": "#st IN (:pending, :running) AND #ws = :seen"})


def _deadline_ending_request() -> AwsRequest:
    """到期的结束写（建好的 run，a、b 都 pending，写入序号 0）。"""
    return _update({
        "UpdateExpression": "SET jobs = :jobs, #st = :rst, #sg = :rsg, #ws = if_not_exists(#ws, :ws0) + :ws1, ended_at = :e, #msg = :m",
        "ExpressionAttributeNames": {"#st": "status", "#sg": "status_group", "#ws": "write_seq", "#msg": "message"},
        "ExpressionAttributeValues": {
            ":jobs": {"a": {"status": "skipped", "message": _DEADLINE_JOB}, "b": {"status": "skipped", "message": _DEADLINE_JOB}},
            ":pending": "pending", ":running": "running", ":rst": "aborted", ":rsg": "aborted", ":ws0": 0, ":ws1": 1, ":e": _ENDED,
            ":m": _DEADLINE_RUN, ":seen": 0},
        "ConditionExpression": "#st IN (:pending, :running) AND #ws = :seen"})


def _error_ending_request() -> AwsRequest:
    """结束写的 error 变体（建好的 run，a、b 都 pending，写入序号 0）。"""
    return _update({
        "UpdateExpression": "SET jobs = :jobs, #st = :rst, #sg = :rsg, ended_at = :e, #msg = :m, #ws = if_not_exists(#ws, :ws0) + :ws1",
        "ExpressionAttributeNames": {"#st": "status", "#sg": "status_group", "#ws": "write_seq", "#msg": "message"},
        "ExpressionAttributeValues": {
            ":jobs": {"a": {"status": "error", "message": _ERROR_REASON}, "b": {"status": "error", "message": _ERROR_REASON}},
            ":e": _ENDED, ":m": _ERROR_REASON, ":pending": "pending", ":running": "running", ":rst": "error", ":rsg": "error",
            ":ws0": 0, ":ws1": 1, ":seen": 0},
        "ConditionExpression": "#st IN (:pending, :running) AND #ws = :seen"})


# ---------- 写 run 级 status 的路径：写之后分组与状态对应 ----------

@pytest.mark.parametrize("status", list(Status))
def test_create_derives_group_from_the_initial_status(table, store, status):
    """`create_run` 按传入初始状态的 `status` 算分组：正常建 run 得 `live`，传入终态得该终态值，不写死 `live`；
    META item 不带分组属性（索引的稀疏由此构造）。"""
    meta = _meta()
    store.create_run(meta, _initial(meta, status))
    meta_item = table.get_item(Key={"run_id": "run-1", "item_type": "META"}, ConsistentRead=True)["Item"]
    assert (typed(_raw(table)), typed(meta_item)) == (
        typed(_state(_jobs(), status=status.value, group=_expected_group(status.value), write_seq=0)),
        typed({"run_id": "run-1", "item_type": "META", "schema_version": Decimal(2), "cli_version": None,
               "deadline_at": "2026-01-01T01:00:00+00:00",
               # jobs 对象的地址带建 run 时随机生成的 32 位十六进制名字：用例固定不了，按要素比
               "jobs_ref": matching_text(r"s3://gherkai-artifacts/definitions/run-1/[0-9a-f]{32}\.json"),
               "meta_json": ('{"schema_version": 2, "cli_version": null, "worker_protocol_version": 2, "run_id": "run-1", '
                             '"created_at": "2026-11-12T00:00:00Z", "deadline_at": "2026-01-01T01:00:00+00:00", '
                             '"extra_http_headers": null, "max_concurrency": null, "steps_dir": null, "worker_variant": null, '
                             f'"worker_task_defs": {{"novaact": "{_ARNS[0]}"}}, "session_warmup_url": null}}')}))


def _claim(store, meta):
    assert store.try_claim_job(meta.run_id, "a", claimed_at="2026-11-12T00:00:01Z") is True


def _job_write(store, meta):
    store.update_job_state(meta.run_id, JobState(scope_id="a", status=Status.RUNNING, session_id="s-1"))


def _project_running(store, meta):
    assert store.project_state(meta.run_id, _projection(meta, 3, a=Status.RUNNING)) is True


@pytest.mark.parametrize("write, after", [
    (_claim, _state(_jobs(a={"status": "running", "claimed_at": "2026-11-12T00:00:01Z", "claim_token": _TOKEN}), status="running",
                    group="live", write_seq=1, claim_count=1)),
    (_job_write, _state(_jobs(a={"status": "running", "session_id": "s-1"}), status="running", group="live", write_seq=1)),
    (_project_running, _state(_jobs(a={"status": "running"}), status="running", group="live", write_seq=1,
                              high_water_mark=Decimal(3))),
], ids=["claim", "job-write", "projection"])
@pytest.mark.parametrize("drop", [False, True], ids=["group-present", "group-missing"])
def test_writes_landing_running_set_live(table, store, write, after, drop):
    """认领、前台 job 写与把 run 级写成 running 的投影写 `live`。库中已是 `live` 时是同值写；写之前缺分组属性的记录由这次写
    补上（这一情形才能区分「写了分组」与「没碰分组」）。两者落在同一条更新请求里由下面的请求断言守。"""
    meta = _meta()
    store.create_run(meta, _initial(meta))
    if drop:
        _drop_group(table)
    write(store, meta)
    assert typed(_raw(table)) == typed(after)


@pytest.mark.parametrize("drop", [False, True], ids=["group-present", "group-missing"])
def test_commit_leaving_the_run_open_sets_live(table, store, drop):
    """没有使 run 成为终态的终态写把 run 级写成 running，分组为 `live`：库中已是 `live` 时是同值写，缺分组属性的记录由这次写补上。"""
    meta = _meta()
    store.create_run(meta, _initial(meta))
    _claim(store, meta)
    if drop:
        _drop_group(table)
    assert store.commit_job_states("run-1", [JobState("a", Status.PASSED)], ended_at="never") is CommitOutcome.OPEN
    assert typed(_raw(table)) == typed(_state(_jobs(a={"status": "passed", "claimed_at": "2026-11-12T00:00:01Z"}), status="running",
                                              group="live", write_seq=2, claim_count=1))


# 只有一个 job 的 run：这个 job 的终态 → run 的状态（ADR 0031 决定三的取法，skipped 与 aborted 都使 run 没有执行完）
_RUN_STATUS_OF_ONE_JOB = {Status.PASSED: "passed", Status.FAILED: "failed", Status.ERROR: "error",
                          Status.SKIPPED: "aborted", Status.ABORTED: "aborted"}


@pytest.mark.parametrize("job_status", _TERMINAL)
@pytest.mark.parametrize("drop", [False, True], ids=["group-present", "group-missing"])
def test_commit_ending_the_run_sets_the_terminal_group(table, store, job_status, drop):
    """使 run 成为终态的终态写把分组改为 run 的终态值（缺分组属性的记录同样补上）。"""
    meta = _meta("run-1", "a")
    store.create_run(meta, _initial(meta))
    _claim(store, meta)
    if drop:
        _drop_group(table)
    assert store.commit_job_states("run-1", [JobState("a", job_status)], ended_at=_ENDED) is CommitOutcome.ENDED_RUN
    run_status = _RUN_STATUS_OF_ONE_JOB[job_status]
    assert typed(_raw(table)) == typed(_state({"a": {"status": job_status.value, "claimed_at": "2026-11-12T00:00:01Z"}},
                                              status=run_status, group=run_status, write_seq=2, claim_count=1, ended_at=_ENDED))


def _end_with(ending):
    def end(store):
        return store.end_run("run-1", ending, ended_at=_ENDED)
    return end


def _end_as_error(store):
    return store.end_run_as_error("run-1", _ERROR_REASON, ended_at=_ENDED)


_SETTLE_JOB = "执行这个 run 的 gherkai 进程已退出，job 没有启动（已记为已结束）"


@pytest.mark.parametrize("end, after", [
    (_end_with(RUN_ENDINGS["deadline"]), _deadline_ended()),
    (_end_with(RUN_ENDINGS["settle-advancer-exited"]),
     _state({"a": {"status": "skipped", "message": _SETTLE_JOB}, "b": {"status": "skipped", "message": _SETTLE_JOB}},
            status="aborted", group="aborted", write_seq=1, ended_at=_ENDED,
            message="执行这个 run 的 gherkai 进程已退出（已记为已结束）")),
    (_end_as_error,
     _state({"a": {"status": "error", "message": _ERROR_REASON}, "b": {"status": "error", "message": _ERROR_REASON}},
            status="error", group="error", write_seq=1, ended_at=_ENDED, message=_ERROR_REASON)),
], ids=["deadline", "settle", "error-ending"])
@pytest.mark.parametrize("drop", [False, True], ids=["group-present", "group-missing"])
def test_end_run_sets_the_terminal_group(table, store, end, after, drop):
    """结束写（按模型算出的与 error 变体）把分组改为 run 的终态值（缺分组属性的记录同样补上）。"""
    meta = _meta()
    store.create_run(meta, _initial(meta))
    if drop:
        _drop_group(table)
    assert end(store) is True
    assert typed(_raw(table)) == typed(after)


def _commit_open(store, meta):
    assert store.commit_job_states(meta.run_id, [JobState("a", Status.PASSED)], ended_at="never") is CommitOutcome.OPEN


def _commit_ending_failed(store, meta):
    assert store.commit_job_states(meta.run_id, [JobState("a", Status.PASSED), JobState("b", Status.FAILED)],
                                   ended_at=_ENDED) is CommitOutcome.ENDED_RUN


def _end_run_deadline(store, meta):
    assert store.end_run(meta.run_id, RUN_ENDINGS["deadline"], ended_at=_ENDED) is True


def _end_run_as_error(store, meta):
    assert store.end_run_as_error(meta.run_id, _ERROR_REASON, ended_at=_ENDED) is True


@pytest.mark.parametrize("write, requests", [
    (_claim, [_claim_request("a", "2026-11-12T00:00:01Z")]),
    (_job_write, [_job_write_request("a", "s-1")]),
    (_project_running, [_hwm_request(3), _projected_running_request("a", 3)]),
    (_commit_open, [_state_read(), _commit_request(_jobs(a={"status": "passed"}), status="running", seen=0)]),
    (_commit_ending_failed, [_state_read(), _commit_request({"a": {"status": "passed"}, "b": {"status": "failed"}}, status="failed",
                                                            seen=0, ended_at=_ENDED)]),
    (_end_run_deadline, [_state_read(), _deadline_ending_request()]),
    (_end_run_as_error, [_state_read(), _error_ending_request()]),
], ids=["claim", "job-write", "projection", "commit-open", "commit-ending", "end-run", "error-ending"])
def test_run_status_and_group_are_set_in_the_same_update_request(table, store, monkeypatch, write, requests):
    """写 run 级 `status` 的更新路径把分组写在同一条更新请求里：这次写发出的请求整份比对，在顶层写 `status` 与 `status_group` 的恰是
    其中一条更新请求，两者取值对应。只看写之后的属性照不出这一点：把一次写拆成先写 `status`、再另发一条写 `status_group`，最终属性
    相同，中间却有一刻两者不对应。"""
    meta = _meta()
    store.create_run(meta, _initial(meta))
    sent = aws_requests(monkeypatch)
    write(store, meta)
    assert typed(list(sent)) == typed(requests)


def test_second_end_run_leaves_the_terminal_status_and_group(table, store):
    """run 级终态不可变（ADR 0054 决策五）：终态之后的另一次结束写被挡，状态与分组都留在第一次结束写的终态上，不发生终态之间的
    分组移动（第二次若写成，分组会从 aborted 换到 error）。"""
    meta = _meta()
    store.create_run(meta, _initial(meta))
    assert store.end_run("run-1", RUN_ENDINGS["deadline"], ended_at=_ENDED) is True
    assert store.end_run_as_error("run-1", _ERROR_REASON, ended_at="2026-11-12T01:00:01Z") is False
    assert typed(_raw(table)) == typed(_deadline_ended())


def test_group_changes_only_in_the_write_that_ends_the_run(table, store, monkeypatch):
    """一个 run 从建立到结束的一串写里，分组的值只在使 run 成为终态的那次写里改变：认领、执行中的 job 写、投影与没有使 run 成为
    终态的终态写之后都是 `live`，记下最后一个 job 的终态写改成终态值，之后的结束写与终态写被挡下、不再改它。每次写的返回值、发出的
    请求与写之后的 STATE 条目整份比对：顶层写 `status_group` 且值不是 `live` 的请求只有那一条。"""
    meta = _meta()
    store.create_run(meta, _initial(meta))
    sent = aws_requests(monkeypatch)
    writes = [
        lambda: store.try_claim_job("run-1", "a", claimed_at="2026-11-12T00:00:01Z"),
        lambda: store.update_job_state("run-1", JobState("a", Status.RUNNING, session_id="s-1")),
        lambda: store.project_state("run-1", _projection(meta, 2, a=Status.RUNNING)),
        lambda: store.try_claim_job("run-1", "b", claimed_at="2026-11-12T00:00:02Z"),
        lambda: store.commit_job_states("run-1", [JobState("a", Status.PASSED, session_id="s-1")], ended_at="never"),
        lambda: store.commit_job_states("run-1", [JobState("b", Status.ERROR)], ended_at=_ENDED),
        lambda: store.end_run("run-1", RUN_ENDINGS["settle-advancer-exited"], ended_at="2026-11-12T01:00:01Z"),
        lambda: store.commit_job_states("run-1", [JobState("b", Status.PASSED)], ended_at="2026-11-12T01:00:02Z"),
    ]
    steps = []
    for write in writes:
        start = len(sent)
        returned = write()
        steps.append((returned, sent[start:], _raw(table)))  # 先取下这次写的请求，再读条目（读条目的那次请求不算进去）

    a_running = {"status": "running", "session_id": "s-1", "claim_token": _TOKEN}
    b_claimed = {"status": "running", "claimed_at": "2026-11-12T00:00:02Z", "claim_token": _TOKEN}
    a_passed = {"status": "passed", "session_id": "s-1"}
    b_error = {"status": "error", "claimed_at": "2026-11-12T00:00:02Z"}
    ended = _state({"a": a_passed, "b": b_error}, status="error", group="error", write_seq=5, claim_count=2,
                   high_water_mark=Decimal(2), ended_at=_ENDED)
    assert typed(steps) == typed([
        (True, [_claim_request("a", "2026-11-12T00:00:01Z")],
         _state(_jobs(a={"status": "running", "claimed_at": "2026-11-12T00:00:01Z", "claim_token": _TOKEN}), status="running",
                group="live", write_seq=1, claim_count=1)),
        (True, [_job_write_request("a", "s-1")], _state(_jobs(a=a_running), status="running", group="live", write_seq=2, claim_count=1)),
        # a 已是 running：逐 job 写的条件不成立、没有写成，只有 HWM 推进
        (True, [_hwm_request(2), _projected_running_request("a", 2)],
         _state(_jobs(a=a_running), status="running", group="live", write_seq=2, claim_count=1, high_water_mark=Decimal(2))),
        (True, [_claim_request("b", "2026-11-12T00:00:02Z")],
         _state({"a": a_running, "b": b_claimed}, status="running", group="live", write_seq=3, claim_count=2,
                high_water_mark=Decimal(2))),
        (CommitOutcome.OPEN, [_state_read(), _commit_request({"a": a_passed, "b": b_claimed}, status="running", seen=3)],
         _state({"a": a_passed, "b": b_claimed}, status="running", group="live", write_seq=4, claim_count=2,
                high_water_mark=Decimal(2))),
        (CommitOutcome.ENDED_RUN, [_state_read(), _commit_request({"a": a_passed, "b": b_error}, status="error", seen=4, ended_at=_ENDED)],
         ended),
        (False, [_state_read()], ended),
        (CommitOutcome.ALREADY_ENDED, [_state_read()], ended),
    ])


# ---------- 不写 run 级 status 的路径：保持已有的对应 ----------

def _project_all_pending(store, meta):
    assert store.project_state(meta.run_id, _projection(meta, 2)) is True


def _job_write_outside_the_run(store, meta):
    assert store.update_job_state(meta.run_id, JobState(scope_id="ghost", status=Status.RUNNING, session_id="s-2")) is True


@pytest.mark.parametrize("write, more", [
    (_project_all_pending, {"high_water_mark": Decimal(2)}),
    (_job_write_outside_the_run, {}),
], ids=["all-pending-projection", "rejected-job-write"])
@pytest.mark.parametrize("drop", [False, True], ids=["group-present", "group-missing"])
def test_writes_not_touching_run_status_leave_the_group(table, store, write, more, drop):
    """全 pending 的投影只写事件进度、写不成的执行中写（运行态里没有这个 job）什么都不写：两者都不碰分组属性，库中的 `live` 保持，
    缺的仍缺。"""
    meta = _meta()
    store.create_run(meta, _initial(meta))
    if drop:
        _drop_group(table)
    write(store, meta)
    assert typed(_raw(table)) == typed(_state(_jobs(), status="pending", group=None if drop else "live", write_seq=0, **more))


@pytest.mark.parametrize("projection, requests", [
    ({"a": Status.RUNNING}, [_hwm_request(3), _projected_running_request("a", 3)]),
    ({"a": Status.PASSED, "b": Status.FAILED}, [_hwm_request(3), _projected_running_request("a", 3), _projected_running_request("b", 3)]),
    ({}, [_hwm_request(3)]),
], ids=["one-running", "results", "all-pending"])
def test_projection_scalar_step_writes_neither_status_nor_group(table, store, monkeypatch, projection, requests):
    """投影的标量一步只推进 HWM，不写 run 级 `status`、`status_group` 与写入序号；它的条件仍要求 run 未结束。在顶层写 `status` 的
    只有把 job 写成 running 的那几次逐 job 写，投影里已有结果的 job 同样按 running 写、带上 run 级与 `live`；全 pending 的投影没有
    这样的写。发出的请求整份比对。"""
    meta = _meta()
    store.create_run(meta, _initial(meta))
    sent = aws_requests(monkeypatch)
    assert store.project_state("run-1", _projection(meta, 3, **projection)) is True
    assert typed(list(sent)) == typed(requests)


@pytest.mark.parametrize("drop", [False, True], ids=["group-present", "group-missing"])
def test_job_write_on_a_finalized_run_leaves_the_group(table, store, drop):
    """已由结束写结束的 run 上前台的执行中写写不成：job、run 级与分组都不变，缺的仍缺。"""
    meta = _meta()
    store.create_run(meta, _initial(meta))
    assert store.end_run("run-1", RUN_ENDINGS["deadline"], ended_at=_ENDED) is True
    if drop:
        _drop_group(table)
    assert store.update_job_state("run-1", JobState(scope_id="a", status=Status.RUNNING, session_id="s-1")) is False
    assert typed(_raw(table)) == typed(_deadline_ended(group=None if drop else "aborted"))


# ---------- 随机写序列的性质 ----------

def _random_write(rng: random.Random, store, table, meta: RunMeta, hwm: list[int]) -> None:
    sid = rng.choice([j.scope_id for j in meta.jobs])
    op = rng.randrange(6)
    if op == 0:
        store.try_claim_job(meta.run_id, sid, claimed_at="2026-11-12T00:00:01Z")
    elif op == 1:
        store.update_job_state(meta.run_id, JobState(scope_id=sid, status=Status.RUNNING, session_id=rng.choice([None, "s-1"])))
    elif op == 2:
        hwm[0] += rng.choice([-1, 0, 1, 2])  # 含过期的投影（被条件挡下）
        statuses = {j.scope_id: rng.choice([Status.PENDING, Status.RUNNING, *_TERMINAL]) for j in meta.jobs}
        if rng.random() < 0.4:
            statuses = {s: Status.PENDING for s in statuses}  # 全 pending 的投影
        store.project_state(meta.run_id, _projection(meta, hwm[0], **statuses))
    elif op == 3:
        store.commit_job_states(meta.run_id, [JobState(scope_id=sid, status=rng.choice(_TERMINAL))], ended_at=_ENDED)
    elif op == 4:
        if rng.random() < 0.8:
            store.end_run(meta.run_id, RUN_ENDINGS[rng.choice(list(RUN_ENDINGS))], ended_at=_ENDED)
        else:
            store.end_run_as_error(meta.run_id, _ERROR_REASON, ended_at=_ENDED)
    else:
        state = dataclasses.replace(_initial(meta), status=rng.choice(list(Status)))
        # 对已有的 run 再建被拒，STATE 与 META 两个条目都不变
        before = _state_and_meta(table, meta.run_id)
        assert (outcome(store.create_run, meta, state), typed(_state_and_meta(table, meta.run_id))) == (
            Raised(RunAlreadyExists, f"run {meta.run_id} 已存在，不重新建立"), typed(before))


def _state_and_meta(table, run_id: str) -> tuple[dict, dict]:
    """一个 run 的 STATE 与 META 两个条目（读回的原始属性）。"""
    return _raw(table, run_id), table.get_item(Key={"run_id": run_id, "item_type": "META"}, ConsistentRead=True)["Item"]


def test_group_corresponds_to_status_after_every_write_of_a_random_sequence(table, store):
    """由写 run 级 `status` 的路径建立的记录，经任意写序列（认领、执行中的写、含全 pending 与过期的投影、终态写、各条来路的结束写与
    error 变体、对已有 run 的重建），每次写之后都满足「分组为 `live` 当且仅当状态非终态」，终态时分组等于状态值。种子固定，失败可复现。"""
    rng = random.Random(20261112)
    for seq in range(40):
        meta = _meta(f"run-{seq:02d}", "a", "b", "c")
        store.create_run(meta, dataclasses.replace(_initial(meta), status=rng.choice(list(Status))))
        _assert_corresponds(table, meta.run_id)
        hwm = [0]
        for _ in range(15):
            _random_write(rng, store, table, meta, hwm)
            _assert_corresponds(table, meta.run_id)


# ---------- 索引成员资格 ----------

def test_state_items_enter_the_status_group_index_and_move_when_the_run_ends(table, store):
    """STATE item 按分组进入状态分组索引、带投影的 revision 列表，META item 不进；结束写之后离开 `live` 分组、进入终态分组（结束写的
    error 变体进 error，到期的结束写进 aborted）。查询结果整份比对：投影只有键、分组与 revision 列表。"""
    def members(group: str) -> list[dict]:
        return table.query(IndexName=STATUS_GROUP_INDEX, KeyConditionExpression="status_group = :g",
                           ExpressionAttributeValues={":g": group})["Items"]

    def indexed(run_id: str, group: str) -> dict:
        return {"run_id": run_id, "item_type": "STATE", "status_group": group, "worker_task_def_arns": _ARNS}

    meta = _meta()
    store.create_run(meta, _initial(meta))
    assert typed(members("live")) == typed([indexed("run-1", "live")])

    assert store.end_run_as_error("run-1", _ERROR_REASON, ended_at=_ENDED) is True
    assert typed((members("live"), members("error"))) == typed(([], [indexed("run-1", "error")]))

    meta2 = _meta("run-2")
    store.create_run(meta2, _initial(meta2))
    assert typed(members("live")) == typed([indexed("run-2", "live")])
    assert store.end_run("run-2", RUN_ENDINGS["deadline"], ended_at=_ENDED) is True
    assert typed((members("live"), members("aborted"))) == typed(([], [indexed("run-2", "aborted")]))
