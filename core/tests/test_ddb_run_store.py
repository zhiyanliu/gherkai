"""DynamoDBRunStore 对拍测试（ADR 0030 决定六）：与 LocalRunStore 同一批行为断言，moto mock、不产生真实 AWS 费用。

对拍的是**后端无关的行为契约**（create/load round-trip、实时写生命周期、Map 单元素刷、未 create 报错、
omit-null 时间戳）——即 test_stores.py 里 LocalRunStore 那批。物理落点断言（文件存在/JSON 是 list）是
Local 专属、不在此。复用 test_stores 的 _sample_run/_initial_state 造数据。DDB 一侧才有的：云端提交记录的头加 jobs 对象（ADR 0030
决定六「云端提交记录」条：形态、读整份定义、取不到时的类别、装配缺失、建 run 的三次条件写与各步留下的，三次写各自被这一次先前写成的
结果挡下时按建成处理，用 SDK 的事件钩子让一次已成功的写再重发一次来模拟），认领被这一次先前已生效的写挡下时按认领成功返回的
判据（带回的条目里这个 job 是 running、认领标记等于这次写下的）与认领标记在各写入口下的去留，jobs Map 条目里点名标识的键，以及
终态写被写入序号挡下、重读再算时点名的仍是同一个标识。云端的提交记录（头与 jobs 对象）与 STATE 条目经各写入口写下之后读回整份、与
字面量比对，读的各入口忽略不认识的键与属性（ADR 0037 决策 7「读的一方」与「机械护栏（暂不做）」的前提）。
"""
from __future__ import annotations

import itertools
import json
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from gherkai_core.errors import RunAlreadyExists
from gherkai_core.model import JobState, RunState, Status
from gherkai_core.run_status import RUN_ENDINGS, CommitOutcome
from gherkai_core.wire import WORKER_PROTOCOL_VERSION
from tests.test_stores import (
    _STATE_WRITES,
    _T0,
    _T1,
    _full_meta,
    _full_meta_record,
    _initial_state,
    _sample_run,
    _with_unknown_definition_keys,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli" / "tests"))
from _exits import AwsRequest, Raised, aws_requests, json_doc, matching_text, outcome, typed  # noqa: E402


# ---- create/load round-trip（对拍 test_run_store_create_load）----
def test_create_load_round_trip(ddb_run_store):
    r = _sample_run("run-1")
    ddb_run_store.create_run(r.run_meta, r.state)

    # definition 读回：深树完整重建（含 assertion_votes 非默认值），与写入的相同
    assert typed(ddb_run_store.load_run_meta("run-1")) == r.run_meta
    # 运行态读回（jobs 是 Map，按 scope_id 取）
    assert typed(ddb_run_store.load_run_state("run-1")) == RunState(
        run_id="run-1", status=Status.FAILED,
        jobs={"features/wiki.feature:6": JobState(scope_id="features/wiki.feature:6", status=Status.PASSED, session_id="sess-1",
                                                  claimed_at=None, result_id=None, message=None),
              "登录场景": JobState(scope_id="登录场景", status=Status.FAILED, session_id=None, claimed_at=None, result_id=None,
                                  message=None)},
        started_at=None, ended_at=None, high_water_mark=None, message=None, claim_count=0)


def test_load_missing_returns_none(ddb_run_store):
    assert ddb_run_store.load_run_meta("nope") is None
    assert ddb_run_store.load_run_state("nope") is None


def _deep_meta(run_id: str):
    """step 参数齐全的运行定义：DataTable 含空 cell，一个 scenario 里有两段多行 DocString，scope 标识含中文。用它核的是 step 参数
    整份内联进 jobs 对象之后原样往返、头里不带 step 正文；正文的具体取值不承担别的检查。"""
    from gherkai_core.model import Job, RunMeta, RunState, Scenario, Step, StepArgument, Status

    job = Job(scope_id="features/表单.feature:3", scope_name="s", engine="midscene", scenarios=(
        Scenario(id="features/表单.feature:3", name="sc", steps=(
            Step(0, "When", "填表", StepArgument(kind="dataTable", rows=(("k", "v"), ("", "空cell")))),
            Step(1, "Then", "看结果", StepArgument(kind="docString", content="第一段正文\n多行\n内容")),
            Step(2, "Then", "再看", StepArgument(kind="docString", content="同一 scenario 的第二段正文")),
        )),
    ), timeout_s=300.0)
    meta = RunMeta(run_id=run_id, created_at="t", jobs=(job,), deadline_at="2026-01-01T01:00:00+00:00",
                   worker_protocol_version=WORKER_PROTOCOL_VERSION)
    return meta, RunState(run_id=run_id, status=Status.PENDING, jobs={job.scope_id: JobState(job.scope_id, Status.PENDING)})


def _jobs_object_keys(aws, run_id: str) -> list[str]:
    listed = aws["s3"].list_objects_v2(Bucket=aws["bucket"], Prefix=f"definitions/{run_id}/")
    return sorted(o["Key"] for o in listed.get("Contents", []))


# ---- 期望里的云端记录：随机段固定住之后，头、STATE 条目与 jobs 对象都写得出字面量 ----
_SEGMENT = "0" * 32


def _fixed_segments(monkeypatch, *segments: str) -> None:
    """jobs 对象键的随机段换成依次给出的 segments，用完之后一直是最后一个：键与头里的 jobs_ref 写得出字面量。"""
    from gherkai_core.adapters.run_store import jobs_object

    given = itertools.chain(segments, itertools.repeat(segments[-1]))
    monkeypatch.setattr(jobs_object, "_new_segment", lambda: next(given))


def _key(run_id: str, segment: str = _SEGMENT) -> str:
    """run_id 的 jobs 对象在随机段为 segment 时的键。"""
    return f"definitions/{run_id}/{segment}.json"


def _short_meta_json(run_id: str, **present) -> dict:
    """创建时刻为 t、期限为 2026-01-01T01:00:00+00:00 的运行定义（`_deep_meta`、`_pending_run`、`_doc_meta`）写在头的 meta_json 里的
    内容：run 级可省的各项除 present 给出的之外都没有值。"""
    return {"schema_version": 2, "cli_version": None, "worker_protocol_version": 2, "run_id": run_id, "created_at": "t",
            "deadline_at": "2026-01-01T01:00:00+00:00", "extra_http_headers": None, "max_concurrency": None, "steps_dir": None,
            "worker_variant": None, "worker_task_defs": None, "session_warmup_url": None, **present}


def _short_head(run_id: str, key: str, **present) -> dict:
    """这类运行定义写下的头（meta_json 读成值，见 `_values`）：顶层的三个副本、指向 key 的 jobs_ref 与 meta_json。"""
    return {"run_id": run_id, "item_type": "META", "schema_version": Decimal(2), "cli_version": None,
            "deadline_at": "2026-01-01T01:00:00+00:00", "jobs_ref": f"s3://gherkai-artifacts/{key}",
            "meta_json": _short_meta_json(run_id, **present)}


def _pending_item(run_id: str, scope_ids: tuple[str, ...] = ("s",), *, started_at: str | None = "t") -> dict:
    """create_run 写下的 STATE 条目：各 job 都 pending，认领计数与写入序号为 0；started_at 为 None 时没有这个属性。"""
    item = {"run_id": run_id, "item_type": "STATE", "status": "pending", "status_group": "live", "claim_count": Decimal(0),
            "write_seq": Decimal(0), "jobs": {s: {"status": "pending"} for s in scope_ids}}
    if started_at is not None:
        item["started_at"] = started_at
    return item


def _pending_state(run_id: str, scope_ids: tuple[str, ...] = ("s",), *, started_at: str | None = "t") -> RunState:
    """各 job 都 pending、没有认领过的运行态读回。"""
    return RunState(run_id=run_id, status=Status.PENDING,
                    jobs={s: JobState(scope_id=s, status=Status.PENDING, session_id=None, claimed_at=None, result_id=None, message=None)
                          for s in scope_ids},
                    started_at=started_at, ended_at=None, high_water_mark=None, message=None, claim_count=0)


# `_deep_meta` 的 job 列表写在 jobs 对象里的内容
_DEEP_JOBS = [
    {"scope_id": "features/表单.feature:3", "scope_name": "s", "engine": "midscene",
     "scenarios": [{"id": "features/表单.feature:3", "name": "sc", "steps": [
         {"index": 0, "keyword": "When", "text": "填表", "argument": {"kind": "dataTable", "rows": [["k", "v"], ["", "空cell"]]}},
         {"index": 1, "keyword": "Then", "text": "看结果", "argument": {"kind": "docString", "content": "第一段正文\n多行\n内容"}},
         {"index": 2, "keyword": "Then", "text": "再看", "argument": {"kind": "docString", "content": "同一 scenario 的第二段正文"}},
     ]}],
     "assertion_votes": 1, "timeout_s": 300.0, "target": {"device": "desktop", "ui_kind": "web"}, "device_request": None},
]


def test_run_meta_deep_argument_round_trip_through_the_jobs_object(aws, ddb_run_store, monkeypatch):
    """运行定义经 jobs 对象往返：读回的与写入的相同（空 cell、多行正文原样）；jobs 对象读回整份，与逐键写出的 job 列表相等，step
    参数原样内联其中；头的 meta_json 里没有 jobs，也没有 step 正文。"""
    _fixed_segments(monkeypatch, _SEGMENT)
    meta, state = _deep_meta("deep")
    ddb_run_store.create_run(meta, state)

    assert typed(ddb_run_store.load_run_meta("deep")) == meta
    assert typed(_values(aws, "deep")) == (_short_head("deep", _key("deep")), _pending_item("deep", ("features/表单.feature:3",), started_at=None),
                                           {_key("deep"): _DEEP_JOBS})


def test_head_carries_the_top_level_attributes_and_does_not_grow_with_jobs(aws, ddb_run_store, monkeypatch):
    """头的顶层属性恰是键属性、三个副本、jobs_ref 与 meta_json；jobs_ref 指向 definitions/<run_id>/ 下的 jobs 对象；job 数从 1 到 200，
    头只在 run 标识与 jobs 对象的键上不同，不随 job 数变大。"""
    import dataclasses

    from gherkai_core.model import Job, Scenario, Step

    _fixed_segments(monkeypatch, _SEGMENT)

    table = aws["ddb"].Table(aws["table_name"])

    def head_of(run_id: str, n_jobs: int) -> dict:
        jobs = tuple(Job(scope_id=f"f.feature:{i}", scope_name="s", engine="novaact", timeout_s=300.0, scenarios=(
            Scenario(id=f"f.feature:{i}", name="sc", steps=(Step(0, "Given", "一步" * 20),)),)) for i in range(n_jobs))
        meta = dataclasses.replace(_deep_meta(run_id)[0], jobs=jobs)
        ddb_run_store.create_run(meta, _initial_state(run_id, [j.scope_id for j in jobs]))
        return table.get_item(Key={"run_id": run_id, "item_type": "META"})["Item"]

    small, large = head_of("h-1", 1), head_of("h-200", 200)
    assert (typed({**small, "meta_json": json_doc(small["meta_json"], end="")}),
            typed({**large, "meta_json": json_doc(large["meta_json"], end="")})) == (
        _short_head("h-1", _key("h-1")), _short_head("h-200", _key("h-200")))
    assert (_jobs_object_keys(aws, "h-1"), _jobs_object_keys(aws, "h-200")) == ([_key("h-1")], [_key("h-200")])


def _pending_full(run_id: str) -> RunState:
    """`_full_meta(run_id)` 的两个 job 都还没有启动的初始运行态。"""
    return RunState(run_id=run_id, status=Status.PENDING,
                    jobs={s: JobState(s, Status.PENDING) for s in ("features/wiki.feature:6", "登录场景")})


def test_a_cloud_commit_record_reads_back_whole_as_written(aws, ddb_run_store, monkeypatch):
    """云端建 run 写下的提交记录读回整份（ADR 0037 决策 7「机械护栏（暂不做）」的前提；形态见 ADR 0030 决定六「云端提交记录」条）：
    头的全部属性、头里 meta_json 的内容与 jobs 对象的内容，与逐键写出的字面量相等。头的三个顶层副本与 meta_json 里的同名键同值；jobs
    对象的键在 definitions/<run_id>/ 下、带一段随机的 32 位十六进制（这里固定住），头的 jobs_ref 指向它。"""
    _fixed_segments(monkeypatch, "0123456789abcdef" * 2)
    ddb_run_store.create_run(_full_meta("run-w"), _pending_full("run-w"))
    key = "definitions/run-w/0123456789abcdef0123456789abcdef.json"
    record = _full_meta_record("run-w")
    jobs = record.pop("jobs")
    head, _state, objects = _values(aws, "run-w")
    assert (typed(head), typed(objects)) == (
        {"run_id": "run-w", "item_type": "META", "schema_version": Decimal(2), "cli_version": "1.5.0",
         "deadline_at": "2026-06-29T02:15:00+00:00", "jobs_ref": f"s3://gherkai-artifacts/{key}", "meta_json": record}, {key: jobs})


def test_reading_a_cloud_commit_record_ignores_keys_it_does_not_know(aws, ddb_run_store):
    """云端读提交记录的各入口（读整份运行定义、只读头、后端各入口的闸读头再拼回整份）对头的顶层多出的属性、meta_json 与 jobs 对象里
    顶层与嵌套各层多出的不认识的键都忽略（ADR 0037 决策 7「读的一方」）：读出的与同一份不带这些键的记录相同，也与写出它的运行定义相同。"""
    ddb_run_store.create_run(_full_meta("run-w"), _pending_full("run-w"))
    table = aws["ddb"].Table(aws["table_name"])
    [key] = _jobs_object_keys(aws, "run-w")
    written = table.get_item(Key={"run_id": "run-w", "item_type": "META"}, ConsistentRead=True)["Item"]

    def reads() -> tuple:
        head = ddb_run_store.read_head("run-w")
        return (outcome(ddb_run_store.load_run_meta, "run-w"), outcome(ddb_run_store.peek_definition_header, "run-w"),
                (head.schema_version(), head.cli_version, head.deadline(), outcome(ddb_run_store.meta_from_head, head)))

    got = {}
    for name, record, extra in (("plain", _full_meta_record("run-w"), {}),
                                ("with-unknown", _with_unknown_definition_keys(_full_meta_record("run-w")),
                                 {"written_by_a_later_release": {"x": [1, 2]}})):
        jobs = record.pop("jobs")
        table.put_item(Item={**written, **extra, "meta_json": json.dumps(record, ensure_ascii=False)})
        aws["s3"].put_object(Bucket=aws["bucket"], Key=key, Body=json.dumps(jobs, ensure_ascii=False).encode("utf-8"))
        got[name] = reads()
    from gherkai_core.model import DefinitionHeader

    deadline = datetime(2026, 6, 29, 2, 15, tzinfo=timezone.utc)
    expected = (_full_meta("run-w"), DefinitionHeader(schema_version=2, cli_version="1.5.0", deadline_at=deadline),
                (2, "1.5.0", deadline, _full_meta("run-w")))
    assert (typed(got["with-unknown"]), typed(got["plain"])) == (expected, expected)


# ---- 实时写生命周期（对拍 test_realtime_write_lifecycle）----
def test_realtime_write_lifecycle(ddb_run_store):
    meta = _sample_run("rt-run").run_meta
    scope_ids = ["features/wiki.feature:6", "登录场景"]

    def job(scope_id: str, status: Status, session_id: str | None = None) -> JobState:
        """期望里的条目：这条用例里的写都不带认领时刻、标识与说明。"""
        return JobState(scope_id=scope_id, status=status, session_id=session_id, claimed_at=None, result_id=None, message=None)

    def state(status: Status, wiki: JobState, login: JobState, ended_at: str | None = None) -> RunState:
        """期望里的运行态：create_run 填的起点一直保留，这条用例里没有认领、投影与 run 级说明。"""
        return RunState(run_id="rt-run", status=status, jobs={"features/wiki.feature:6": wiki, "登录场景": login},
                        started_at="2026-07-01T00:00:00Z", ended_at=ended_at, high_water_mark=None, message=None, claim_count=0)

    # 1) 开始：全 pending；definition 也落了
    ddb_run_store.create_run(meta, _initial_state("rt-run", scope_ids))
    assert typed(ddb_run_store.load_run_state("rt-run")) == state(
        Status.PENDING, job("features/wiki.feature:6", Status.PENDING), job("登录场景", Status.PENDING))
    assert typed(ddb_run_store.load_run_meta("rt-run")) == meta

    # 2) 一个 job 开始运行 → running（带血缘）；中途读到部分完成态（Map 单元素刷不互相污染，另一个没动）；job 记为 running 时 run 级
    # 随之为 running
    ddb_run_store.update_job_state("rt-run", JobState("features/wiki.feature:6", Status.RUNNING, session_id="sess-1"))
    assert typed(ddb_run_store.load_run_state("rt-run")) == state(
        Status.RUNNING, job("features/wiki.feature:6", Status.RUNNING, "sess-1"), job("登录场景", Status.PENDING))

    # 3) 第一个 job 完成：终态写记下它，run 仍 running、没有结束时刻
    assert ddb_run_store.commit_job_states(
        "rt-run", [JobState("features/wiki.feature:6", Status.PASSED, session_id="sess-1")],
        ended_at="2026-07-01T00:04:00Z") is CommitOutcome.OPEN
    assert typed(ddb_run_store.load_run_state("rt-run")) == state(
        Status.RUNNING, job("features/wiki.feature:6", Status.PASSED, "sess-1"), job("登录场景", Status.PENDING))

    # 4) 最后一个 job 完成：这次终态写使 run 成为终态，run 状态按取法写下，同一次写下结束时刻；各 job 态保留
    assert ddb_run_store.commit_job_states("rt-run", [JobState("登录场景", Status.FAILED)],
                                           ended_at="2026-07-01T00:05:00Z") is CommitOutcome.ENDED_RUN
    assert typed(ddb_run_store.load_run_state("rt-run")) == state(
        Status.FAILED, job("features/wiki.feature:6", Status.PASSED, "sess-1"), job("登录场景", Status.FAILED),
        ended_at="2026-07-01T00:05:00Z")


_TOKEN_A, _TOKEN_B = "a1a1a1a1a1a1a1a1", "b2b2b2b2b2b2b2b2"
_EXITED = "执行这个 run 的 gherkai 进程已退出"
_RID = "0123456789abcdef"
_ARN_TD = "arn:aws:ecs:us-east-1:111122223333:task-definition/gherkai-novaact-worker:7"

# 云端 STATE 条目在 `_STATE_WRITES` 每一步之后的全部属性（建 run 的实例带后台执行标记），数值按 DynamoDB 读回的 Decimal 写。认领标记取自
# 替换掉的随机源，依次是 a 与 b 的
_CLOUD_STATE_AFTER = {
    "create_run": {"run_id": "run-s", "item_type": "STATE", "detached": True, "worker_task_def_arns": [_ARN_TD],
                   "status": "pending", "status_group": "live", "started_at": _T0, "claim_count": Decimal(0), "write_seq": Decimal(0),
                   "jobs": {"a": {"status": "pending"}, "b": {"status": "pending"}, "c": {"status": "pending"}}},
    "try_claim_job a": {"run_id": "run-s", "item_type": "STATE", "detached": True, "worker_task_def_arns": [_ARN_TD],
                        "status": "running", "status_group": "live", "started_at": _T0, "claim_count": Decimal(1), "write_seq": Decimal(1),
                        "jobs": {"a": {"status": "running", "claimed_at": _T1, "claim_token": _TOKEN_A},
                                 "b": {"status": "pending"}, "c": {"status": "pending"}}},
    "try_claim_job b": {"run_id": "run-s", "item_type": "STATE", "detached": True, "worker_task_def_arns": [_ARN_TD],
                        "status": "running", "status_group": "live", "started_at": _T0, "claim_count": Decimal(2), "write_seq": Decimal(2),
                        "jobs": {"a": {"status": "running", "claimed_at": _T1, "claim_token": _TOKEN_A},
                                 "b": {"status": "running", "claimed_at": _T1, "claim_token": _TOKEN_B}, "c": {"status": "pending"}}},
    "update_job_state": {"run_id": "run-s", "item_type": "STATE", "detached": True, "worker_task_def_arns": [_ARN_TD],
                         "status": "running", "status_group": "live", "started_at": _T0, "claim_count": Decimal(2), "write_seq": Decimal(3),
                         "jobs": {"a": {"status": "running", "session_id": "sess-a", "claimed_at": _T1, "claim_token": _TOKEN_A},
                                  "b": {"status": "running", "claimed_at": _T1, "claim_token": _TOKEN_B}, "c": {"status": "pending"}}},
    "project_state": {"run_id": "run-s", "item_type": "STATE", "detached": True, "worker_task_def_arns": [_ARN_TD],
                      "status": "running", "status_group": "live", "started_at": _T0, "high_water_mark": Decimal(3), "claim_count": Decimal(2),
                      "write_seq": Decimal(4),
                      "jobs": {"a": {"status": "running", "session_id": "sess-a", "claimed_at": _T1, "claim_token": _TOKEN_A},
                               "b": {"status": "running", "session_id": "sess-b", "claimed_at": _T1, "claim_token": _TOKEN_B},
                               "c": {"status": "pending"}}},
    "commit_job_states": {"run_id": "run-s", "item_type": "STATE", "detached": True, "worker_task_def_arns": [_ARN_TD],
                          "status": "running", "status_group": "live", "started_at": _T0, "high_water_mark": Decimal(3), "claim_count": Decimal(2),
                          "write_seq": Decimal(5),
                          "jobs": {"a": {"status": "passed", "session_id": "sess-a", "claimed_at": _T1, "result_id": _RID},
                                   "b": {"status": "running", "session_id": "sess-b", "claimed_at": _T1, "claim_token": _TOKEN_B},
                                   "c": {"status": "pending"}}},
    "end_run": {"run_id": "run-s", "item_type": "STATE", "detached": True, "worker_task_def_arns": [_ARN_TD],
                "status": "aborted", "status_group": "aborted", "started_at": _T0, "ended_at": "2026-07-01T00:10:00Z",
                "high_water_mark": Decimal(3), "message": f"{_EXITED}（已记为已结束）", "claim_count": Decimal(2), "write_seq": Decimal(6),
                "jobs": {"a": {"status": "passed", "session_id": "sess-a", "claimed_at": _T1, "result_id": _RID},
                         "b": {"status": "aborted", "session_id": "sess-b", "claimed_at": _T1,
                               "message": f"{_EXITED}，job 没有结果（已记为已结束）"},
                         "c": {"status": "skipped", "message": f"{_EXITED}，job 没有启动（已记为已结束）"}}},
}


def _fixed_claim_tokens(monkeypatch, *tokens: str) -> None:
    """认领标记的随机源换成依次给出 tokens 的替身：读回的条目才能与写出的字面量整份比对。"""
    import types

    from gherkai_core.adapters.run_store import ddb

    given = iter(tokens)
    monkeypatch.setattr(ddb, "secrets", types.SimpleNamespace(token_hex=lambda nbytes: next(given)))


def test_each_cloud_write_entry_leaves_the_whole_state_item_as_written(aws, jobs_objects, monkeypatch):
    """云端运行态的每个写入口写下之后（ADR 0037 决策 7「机械护栏（暂不做）」的前提；形态见 ADR 0030 决定六），读回的 STATE 条目的全部
    属性与逐键写出的字面量相等：jobs 是以 scope 标识为键的 Map，可省的属性只在有值时出现；状态分组随 run 级状态写下；写入序号只由改变了
    jobs 或 run 状态的写加一（投影里内容不变的 a 不发写）；认领标记只留在仍执行中的条目上；后台执行标记与记下的 worker 修订只由建 run
    写下。"""
    from gherkai_core.adapters.run_store.ddb import DynamoDBRunStore

    _fixed_claim_tokens(monkeypatch, _TOKEN_A, _TOKEN_B)
    table = aws["ddb"].Table(aws["table_name"])
    store = DynamoDBRunStore(table, jobs_objects=jobs_objects, detached=True)
    written = []
    for name, write, returned in _STATE_WRITES:
        written.append((name, write(store), table.get_item(Key={"run_id": "run-s", "item_type": "STATE"}, ConsistentRead=True)["Item"]))
    assert typed(written) == [(name, returned, _CLOUD_STATE_AFTER[name]) for name, _write, returned in _STATE_WRITES]


# 别的写方写下、本版本不认识的属性：STATE 顶层一个，每个 jobs 条目各一个（属性名或值各不相同，带回到别的条目或顶层时照得出）
_UNKNOWN_TOP_LEVEL = {"launcher": {"pid_namespace": "ns-1", "pid": Decimal(4242), "start_time": "123456", "host": "dev-box"}}
_UNKNOWN_IN_ENTRY = {"a": {"future_note": {"origin": "future-writer", "n": Decimal(1)}},
                     "b": {"future_note": {"origin": "future-writer", "n": Decimal(2)}}, "c": {"future_flag": True}}


def _with_unknown_cloud_attrs(item: dict) -> dict:
    """STATE 条目 item 的一份副本：顶层与 jobs Map 的各条目里加上上面那些不认识的属性。"""
    return {**item, **_UNKNOWN_TOP_LEVEL, "jobs": {sid: {**entry, **_UNKNOWN_IN_ENTRY[sid]} for sid, entry in item["jobs"].items()}}


def test_each_cloud_write_entry_carries_back_attributes_it_does_not_know(aws, jobs_objects, monkeypatch):
    """云端运行态按模型的改写入口原样保留不认识的部分（ADR 0037 决策 7「写的一方」云端运行态一条：逐属性写不提及它们，整体替换 jobs 的
    写把它们并进要写下的条目）：建 run 之后把 STATE 条目换成同一份内容、顶层与每个 jobs 条目里各多一个不认识的属性，之后按上一条的
    次序经每个改写入口写一次，读回的全部属性与上一条的字面量加上这些属性相等：属性在原位、值不变，不被并进别的条目或顶层，模型属性与
    认领标记取这次写算出的值。error 变体原样复制条目，见 test_ddb_error_ending.py。"""
    from gherkai_core.adapters.run_store.ddb import DynamoDBRunStore

    _fixed_claim_tokens(monkeypatch, _TOKEN_A, _TOKEN_B)
    table = aws["ddb"].Table(aws["table_name"])
    store = DynamoDBRunStore(table, jobs_objects=jobs_objects, detached=True)
    (_create, create, _created), *rewrites = _STATE_WRITES
    create(store)
    table.put_item(Item=_with_unknown_cloud_attrs(_CLOUD_STATE_AFTER["create_run"]))
    written = []
    for name, write, _returned in rewrites:
        written.append((name, write(store), table.get_item(Key={"run_id": "run-s", "item_type": "STATE"}, ConsistentRead=True)["Item"]))
    assert typed(written) == [(name, returned, _with_unknown_cloud_attrs(_CLOUD_STATE_AFTER[name])) for name, _write, returned in rewrites]


def test_the_error_ending_leaves_the_whole_state_item_as_written(aws, jobs_objects, monkeypatch):
    """结束写的 error 变体写下之后，读回的 STATE 条目的全部属性与逐键写出的字面量相等：未结束的条目记 error、带原因，认领标记原样
    复制；run 级记 error，状态分组同为 error，带结束时刻与原因，写入序号加一（ADR 0030 决定四「error 变体是另一个写入口」条）。"""
    from gherkai_core.adapters.run_store.ddb import DynamoDBRunStore
    from gherkai_core.run_status import DEFINITION_CONTRACT_REASON
    from tests.test_stores import _create_abc

    _fixed_claim_tokens(monkeypatch, _TOKEN_B)
    table = aws["ddb"].Table(aws["table_name"])
    store = DynamoDBRunStore(table, jobs_objects=jobs_objects)
    _create_abc(store, "run-e")
    assert store.try_claim_job("run-e", "b", claimed_at=_T1) is True
    assert store.end_run_as_error("run-e", DEFINITION_CONTRACT_REASON, ended_at="2026-07-01T00:10:00Z") is True
    assert typed(table.get_item(Key={"run_id": "run-e", "item_type": "STATE"}, ConsistentRead=True)["Item"]) == {
        "run_id": "run-e", "item_type": "STATE", "worker_task_def_arns": [_ARN_TD], "status": "error", "status_group": "error",
        "started_at": _T0, "ended_at": "2026-07-01T00:10:00Z", "message": DEFINITION_CONTRACT_REASON, "claim_count": Decimal(1),
        "write_seq": Decimal(2),
        "jobs": {"a": {"status": "error", "message": DEFINITION_CONTRACT_REASON},
                 "b": {"status": "error", "message": DEFINITION_CONTRACT_REASON, "claimed_at": _T1, "claim_token": _TOKEN_B},
                 "c": {"status": "error", "message": DEFINITION_CONTRACT_REASON}}}


def test_reading_a_cloud_state_item_ignores_attributes_it_does_not_know(aws, jobs_objects):
    """云端读运行态的各入口（读整份、先判断是否已结束的读、后端各入口的闸先读公共部分再读其余部分、列举）对 STATE 顶层与 job 条目里
    多出的不认识的属性都忽略（ADR 0037 决策 7「读的一方」）：读出的与同一份不带这些属性的记录相同。"""
    from gherkai_core.adapters.run_store.ddb import DynamoDBRunStore
    from gherkai_core.model import RunListing, RunStateRead
    from tests.conftest import STATUS_GROUP_INDEX
    from tests.test_stores import _create_abc

    table = aws["ddb"].Table(aws["table_name"])
    store = DynamoDBRunStore(table, jobs_objects=jobs_objects, list_index_name=STATUS_GROUP_INDEX)
    _create_abc(store, "run-u")
    plain = {"run_id": "run-u", "item_type": "STATE", "status": "running", "status_group": "live", "started_at": _T0,
             "high_water_mark": 3, "claim_count": 1, "write_seq": 1,
             "jobs": {"a": {"status": "running", "session_id": "sess-a", "claimed_at": _T1}, "b": {"status": "pending"},
                      "c": {"status": "pending"}}}
    unknown = {**plain, "written_by_a_later_release": {"x": [1]},
               "jobs": {**plain["jobs"], "a": {**plain["jobs"]["a"], "future_note": {"origin": "future-writer", "n": 3}},
                        "b": {**plain["jobs"]["b"], "future_flag": True}}}

    def reads() -> tuple:
        common = store.read_state_common("run-u")
        return (outcome(store.load_run_state, "run-u"), outcome(store.load_run_state_unless_finished, "run-u"),
                (common.status, outcome(store.state_from_common, common)), outcome(store.list_runs, [Status.RUNNING], limit=None))

    got = {}
    for name, item in (("plain", plain), ("with-unknown", unknown)):
        table.put_item(Item=item)
        got[name] = reads()
    state = RunState(run_id="run-u", status=Status.RUNNING, started_at=_T0, ended_at=None, high_water_mark=3, message=None, claim_count=1,
                     jobs={"a": JobState(scope_id="a", status=Status.RUNNING, session_id="sess-a", claimed_at=_T1, result_id=None,
                                         message=None),
                           "b": JobState(scope_id="b", status=Status.PENDING, session_id=None, claimed_at=None, result_id=None, message=None),
                           "c": JobState(scope_id="c", status=Status.PENDING, session_id=None, claimed_at=None, result_id=None,
                                         message=None)})
    expected = (state, RunStateRead(status=Status.RUNNING, state=state, error=None), (Status.RUNNING, state), [
        RunListing(run_id="run-u", status=Status.RUNNING, state=state, detached=False, header=(2, None),
                   deadline_at=datetime(2026, 7, 1, 2, 0, tzinfo=timezone.utc))])
    assert (typed(got["with-unknown"]), typed(got["plain"])) == (expected, expected)


def test_writes_before_create_raise_or_write_nothing(ddb_run_store):
    # 未 create_run 就写 → 执行中的写与终态写报错（对拍 local：条件不成立且带回的条目为空 → FileNotFoundError）；结束写写不成；
    # 都不臆造 STATE
    assert outcome(ddb_run_store.update_job_state, "nope", JobState("s", Status.RUNNING)) == Raised(
        FileNotFoundError, "update_job_state：STATE 不存在（须先 create_run）：nope")
    assert outcome(ddb_run_store.commit_job_states, "nope", [JobState("s", Status.PASSED)], ended_at="t") == Raised(
        FileNotFoundError, "commit_job_states：STATE 不存在（须先 create_run）：nope")
    assert ddb_run_store.end_run("nope", RUN_ENDINGS["deadline"], ended_at="t") is False
    assert ddb_run_store.load_run_state("nope") is None


def test_session_id_none_omitted_and_roundtrips(ddb_run_store):
    # session_id=None：omit-when-None（不写该键），读回仍 None（对拍 local/serialize 语义）
    meta = _sample_run("s-run").run_meta
    ddb_run_store.create_run(meta, _initial_state("s-run", ["features/wiki.feature:6", "登录场景"]))
    assert ddb_run_store.update_job_state("s-run", JobState("登录场景", Status.RUNNING, session_id=None)) is True
    # 条目里没有 session_id 这个键
    assert typed(_state_item(ddb_run_store, "s-run")) == {
        "run_id": "s-run", "item_type": "STATE", "status": "running", "status_group": "live", "started_at": "2026-07-01T00:00:00Z",
        "claim_count": Decimal(0), "write_seq": Decimal(1),
        "jobs": {"features/wiki.feature:6": {"status": "pending"}, "登录场景": {"status": "running"}}}
    assert typed(ddb_run_store.load_run_state("s-run")) == RunState(
        run_id="s-run", status=Status.RUNNING,
        jobs={"features/wiki.feature:6": JobState(scope_id="features/wiki.feature:6", status=Status.PENDING, session_id=None,
                                                  claimed_at=None, result_id=None, message=None),
              "登录场景": JobState(scope_id="登录场景", status=Status.RUNNING, session_id=None, claimed_at=None, result_id=None,
                                  message=None)},
        started_at="2026-07-01T00:00:00Z", ended_at=None, high_water_mark=None, message=None, claim_count=0)


def test_started_ended_omit_when_none_round_trip(ddb_run_store):
    # 起止为 None 时不写、读回仍 None；非 None 时完整保留（对拍 test_run_state_omits/timestamps）
    meta = _sample_run("ts-run").run_meta
    # 初始态 started 填、ended 缺
    ddb_run_store.create_run(meta, _initial_state("ts-run", ["s"]))
    assert typed(ddb_run_store.load_run_state("ts-run")) == _pending_state("ts-run", started_at="2026-07-01T00:00:00Z")
    # 使 run 成为终态的那次写之后 ended 出现
    assert ddb_run_store.commit_job_states("ts-run", [JobState("s", Status.PASSED)],
                                           ended_at="2026-07-01T01:00:00Z") is CommitOutcome.ENDED_RUN
    assert typed(ddb_run_store.load_run_state("ts-run")) == RunState(
        run_id="ts-run", status=Status.PASSED,
        jobs={"s": JobState(scope_id="s", status=Status.PASSED, session_id=None, claimed_at=None, result_id=None, message=None)},
        started_at="2026-07-01T00:00:00Z", ended_at="2026-07-01T01:00:00Z", high_water_mark=None, message=None, claim_count=0)


def test_detached_flag_on_state_item(aws, jobs_objects):
    """detached 组合根的 create_run 在 STATE item 落 detached=true 标记;默认不落。标记只作描述（`list-runs --json` 的 `detached`
    键），触发过滤与云端后端各入口都不看它（ADR 0034 端到端 cloud 1b「触发过滤不看后台执行标记」）。"""
    from gherkai_core.adapters.run_store.ddb import DynamoDBRunStore
    from gherkai_core.model import Job, JobState, RunMeta, RunState, Scenario, Status, Step

    def _mk(run_id):
        job = Job(scope_id="s", scope_name="s", engine="novaact", scenarios=(
            Scenario(id="s:1", name="sc", steps=(Step(0, "Given", "x"),)),), timeout_s=300.0)
        meta = RunMeta(run_id=run_id, created_at="t", jobs=(job,), deadline_at="2026-01-01T01:00:00+00:00",
                       worker_protocol_version=WORKER_PROTOCOL_VERSION)
        state = RunState(run_id=run_id, status=Status.PENDING,
                         jobs={"s": JobState("s", Status.PENDING)}, started_at="t")
        return meta, state

    table = aws["ddb"].Table(aws["table_name"])
    meta, state = _mk("det-1")
    DynamoDBRunStore(table, jobs_objects=jobs_objects, detached=True).create_run(meta, state)
    item = table.get_item(Key={"run_id": "det-1", "item_type": "STATE"}, ConsistentRead=True)["Item"]
    assert typed(item) == {**_pending_item("det-1"), "detached": True}

    meta, state = _mk("sync-1")
    DynamoDBRunStore(table, jobs_objects=jobs_objects).create_run(meta, state)  # 默认不带
    item = table.get_item(Key={"run_id": "sync-1", "item_type": "STATE"}, ConsistentRead=True)["Item"]
    assert typed(item) == _pending_item("sync-1")


def test_worker_task_def_arns_on_state_item(aws, jobs_objects):
    """create_run 把 definition 的 worker revision ARN 摊平成 STATE 顶层属性（ADR 0038 清理 pass 的运行中 run 引用检查）。

    为什么必须摊平：同一批 ARN 也在 definition 里，但那在 META 的 `meta_json` 字符串内、DDB 查不动；清理 pass
    要按 `status` GSI Query 非终态 run + `contains` 过滤引用，只有顶层属性做得到（沿用 `detached` 顶层标记先例）。
    未设 → 属性缺席（`contains` 对缺属性天然不匹配，语义即「未引用」）——不落空 list。
    """
    from gherkai_core.adapters.run_store.ddb import DynamoDBRunStore
    from gherkai_core.model import Job, JobState, RunMeta, RunState, Scenario, Status, Step

    # 属性名写死在此（**不 import `gherkai_runtime.names`**：core 是窄腰下层，其测试也不该反向依赖组合根
    # 共享层）。与读端命名真源 `names.STATE_WORKER_TASK_DEF_ARNS_ATTR` 的逐字一致由 runtime 侧的对拍测试
    # `runtime/tests/test_names_worker.py` 守——那里能同时看见两边。
    ATTR = "worker_task_def_arns"

    def _mk(run_id, worker_task_defs=None):
        job = Job(scope_id="s", scope_name="s", engine="novaact", scenarios=(
            Scenario(id="s:1", name="sc", steps=(Step(0, "Given", "x"),)),), timeout_s=300.0)
        meta = RunMeta(run_id=run_id, created_at="t", jobs=(job,),
                       worker_task_defs=worker_task_defs, deadline_at="2026-01-01T01:00:00+00:00",
                       worker_protocol_version=WORKER_PROTOCOL_VERSION)
        state = RunState(run_id=run_id, status=Status.PENDING,
                         jobs={"s": JobState("s", Status.PENDING)}, started_at="t")
        return meta, state

    table = aws["ddb"].Table(aws["table_name"])
    nova = "arn:aws:ecs:us-east-1:1:task-definition/gherkai-novaact-worker:7"
    mid = "arn:aws:ecs:us-east-1:1:task-definition/gherkai-midscene-worker:3"
    meta, state = _mk("wk-1", {"novaact": nova, "midscene": mid})
    DynamoDBRunStore(table, jobs_objects=jobs_objects).create_run(meta, state)
    item = table.get_item(Key={"run_id": "wk-1", "item_type": "STATE"}, ConsistentRead=True)["Item"]
    assert typed(item) == {**_pending_item("wk-1"), ATTR: [mid, nova]}  # list of ARN、稳定排序（item 可比对）

    # 两引擎共用同一 revision（同一 variant 名跨引擎、极端下 ARN 相同）→ 去重，不留重复项
    meta, state = _mk("wk-dup", {"novaact": nova, "midscene": nova})
    DynamoDBRunStore(table, jobs_objects=jobs_objects).create_run(meta, state)
    item = table.get_item(Key={"run_id": "wk-dup", "item_type": "STATE"}, ConsistentRead=True)["Item"]
    assert typed(item) == {**_pending_item("wk-dup"), ATTR: [nova]}

    # 旧 definition / 本机后端（无该字段）→ 属性缺席
    meta, state = _mk("wk-none")
    DynamoDBRunStore(table, jobs_objects=jobs_objects).create_run(meta, state)
    item = table.get_item(Key={"run_id": "wk-none", "item_type": "STATE"}, ConsistentRead=True)["Item"]
    assert typed(item) == _pending_item("wk-none")


# ---- run 记录格式版本摊成 META 顶层属性 + 轻量读头（ADR 0037 决策 7）----
def test_meta_item_carries_schema_header_top_level_and_peek_reads_only_it(ddb_run_store, monkeypatch):
    import dataclasses

    from gherkai_core.errors import UnsupportedDefinitionSchema
    from gherkai_core.model import DefinitionHeader

    _fixed_segments(monkeypatch, _SEGMENT)
    r = _sample_run("hdr")
    meta = dataclasses.replace(r.run_meta, cli_version="1.5.0")
    ddb_run_store.create_run(meta, r.state)
    assert typed(ddb_run_store.peek_definition_header("hdr")) == DefinitionHeader(
        schema_version=2, cli_version="1.5.0", deadline_at=datetime(2026, 6, 29, 2, 15, tzinfo=timezone.utc))
    assert ddb_run_store.peek_definition_header("nope") is None
    raw = ddb_run_store._table.get_item(Key={"run_id": "hdr", "item_type": "META"})["Item"]
    # 记录格式版本、写出版本与运行期限（ADR 0054 决策二）摊成顶层属性，值与 meta_json 里的同名键恒同，读回的 definition 也带着它
    assert typed({**raw, "meta_json": json_doc(raw["meta_json"], end="")}) == {
        "run_id": "hdr", "item_type": "META", "schema_version": Decimal(2), "cli_version": "1.5.0",
        "deadline_at": "2026-06-29T02:15:00+00:00", "jobs_ref": f"s3://gherkai-artifacts/{_key('hdr')}",
        "meta_json": {"schema_version": 2, "cli_version": "1.5.0", "worker_protocol_version": 2, "run_id": "hdr",
                      "created_at": "2026-06-29T00:00:00Z", "deadline_at": "2026-06-29T02:15:00+00:00", "extra_http_headers": None,
                      "max_concurrency": None, "steps_dir": None, "worker_variant": None, "worker_task_defs": None,
                      "session_warmup_url": None}}
    assert typed(ddb_run_store.load_run_meta("hdr")) == meta
    # 没有顶层属性的 META（没有这个号的记录）：读头得 (0, None)，整读按记录格式版本不同拒绝
    ddb_run_store._table.put_item(Item={"run_id": "old", "item_type": "META",
                                        "meta_json": '{"run_id": "old", "created_at": "", "jobs": []}'})
    assert typed(ddb_run_store.peek_definition_header("old")) == DefinitionHeader(schema_version=0, cli_version=None, deadline_at=None)
    assert outcome(ddb_run_store.load_run_meta, "old") == Raised(UnsupportedDefinitionSchema, "提交记录的 run 记录格式版本是 0，本读端读写的是 2")


@pytest.mark.parametrize("bad", ["1", True], ids=["string", "bool"])
def test_peek_rejects_non_integer_schema_attribute(ddb_run_store, bad):
    from gherkai_core.errors import DefinitionContractError

    ddb_run_store._table.put_item(Item={"run_id": "weird", "item_type": "META", "schema_version": bad, "meta_json": "{}"})
    assert outcome(ddb_run_store.peek_definition_header, "weird") == Raised(
        DefinitionContractError, f"META 的 schema_version 须为整数，现为 {bad!r}")


def test_peek_rejects_fractional_and_accepts_integral_decimal(ddb_run_store):
    from gherkai_core.errors import DefinitionContractError

    ddb_run_store._table.put_item(Item={"run_id": "frac", "item_type": "META", "schema_version": Decimal("1.9"), "meta_json": "{}"})
    assert outcome(ddb_run_store.peek_definition_header, "frac") == Raised(
        DefinitionContractError, "META 的 schema_version 须为整数，现为 Decimal('1.9')")
    from gherkai_core.model import DefinitionHeader

    ddb_run_store._table.put_item(Item={"run_id": "whole", "item_type": "META", "schema_version": Decimal("1"), "cli_version": "1.5.0", "meta_json": "{}"})
    assert typed(ddb_run_store.peek_definition_header("whole")) == DefinitionHeader(schema_version=1, cli_version="1.5.0", deadline_at=None)


# ---- 云端后端各入口共用的闸用到的两种读（ADR 0054 决策九「落实时，后端各入口先过同一道闸」）----
def _pending_run(run_id: str):
    from gherkai_core.model import Job, JobState, RunMeta, RunState, Scenario, Status, Step

    job = Job(scope_id="s", scope_name="s", engine="novaact", scenarios=(
        Scenario(id="s:1", name="sc", steps=(Step(0, "Given", "x"),)),), timeout_s=300.0)
    return (RunMeta(run_id=run_id, created_at="t", jobs=(job,), deadline_at="2026-01-01T01:00:00+00:00",
                    worker_protocol_version=WORKER_PROTOCOL_VERSION),
            RunState(run_id=run_id, status=Status.PENDING, jobs={"s": JobState("s", Status.PENDING)}, started_at="t"))


def _state_item(store, run_id: str) -> dict:
    return store._table.get_item(Key={"run_id": run_id, "item_type": "STATE"}, ConsistentRead=True)["Item"]


def test_read_state_common_gives_the_four_outcomes_from_one_strongly_consistent_read(ddb_run_store, monkeypatch):
    """闸的第一步只读一次 STATE（强一致），按公共部分分出四种：不存在为 None；公共部分读不出抛 RunStateUnreadable（判据与 error 变体
    同一处）；读得出时已结束与未结束由 `ended` 分开（只看 run 级状态，状态分组缺席不算读不出）。"""
    from gherkai_core.adapters.run_store.ddb import RunStateUnreadable

    reads: list[dict] = []
    real = ddb_run_store._table.get_item
    monkeypatch.setattr(ddb_run_store._table, "get_item", lambda **kw: reads.append(kw) or real(**kw))

    from gherkai_core.adapters.run_store.ddb import StateCommonPart

    assert ddb_run_store.read_state_common("nope") is None
    meta, state = _pending_run("open")
    ddb_run_store.create_run(meta, state)
    reads.clear()
    common = ddb_run_store.read_state_common("open")
    item = _pending_item("open")
    assert (typed(common), common.ended) == (StateCommonPart(run_id="open", status=Status.PENDING, item=item), False)
    assert typed(reads) == [{"Key": {"run_id": "open", "item_type": "STATE"}, "ConsistentRead": True}]

    # 未结束的条目缺状态分组与写入序号同样读得出：状态分组只供索引查询，写入序号缺席时写入口以「仍没有这个属性」为条件
    trimmed = {k: v for k, v in item.items() if k not in ("status_group", "write_seq")}
    ddb_run_store._table.put_item(Item=trimmed)
    common = ddb_run_store.read_state_common("open")
    assert (typed(common), common.ended) == (StateCommonPart(run_id="open", status=Status.PENDING, item=trimmed), False)

    item.pop("status_group")
    ended = {**item, "status": "passed", "jobs": {"s": {"status": "passed"}}}
    ddb_run_store._table.put_item(Item=ended)
    common = ddb_run_store.read_state_common("open")
    assert (typed(common), common.ended) == (StateCommonPart(run_id="open", status=Status.PASSED, item=ended), True)

    for broken in ({"status": "unknown-status"}, {"jobs": "不是 Map"}, {"jobs": {"s": {"status": "?"}}},
                   {"write_seq": "x"}):
        ddb_run_store._table.put_item(Item={**item, **broken})
        with pytest.raises(RunStateUnreadable):
            ddb_run_store.read_state_common("open")
        # 同样的损坏落在 run 级状态已是终态的记录上：先读 run 级状态，已结束即到此为止，不算读不出
        if "status" not in broken:
            failed = {**item, **broken, "status": "failed"}
            ddb_run_store._table.put_item(Item=failed)
            common = ddb_run_store.read_state_common("open")
            assert (typed(common), common.ended) == (StateCommonPart(run_id="open", status=Status.FAILED, item=failed), True)


def test_state_from_common_reads_the_rest_from_the_same_item_and_reports_it_unreadable(ddb_run_store, monkeypatch):
    """闸的第二步按本格式读运行态的其余部分：解析第一步读到的同一个条目、不另读；公共部分读得出而其余部分按本格式读不出时抛
    RunStateUnreadable。"""
    from gherkai_core.adapters.run_store.ddb import RunStateUnreadable

    meta, state = _pending_run("r")
    ddb_run_store.create_run(meta, state)
    common = ddb_run_store.read_state_common("r")
    monkeypatch.setattr(ddb_run_store._table, "get_item", lambda **kw: pytest.fail("不另读"))
    assert typed(ddb_run_store.state_from_common(common)) == _pending_state("r")
    monkeypatch.undo()

    ddb_run_store._table.put_item(Item={**_state_item(ddb_run_store, "r"), "claim_count": "许多"})
    with pytest.raises(RunStateUnreadable):
        ddb_run_store.state_from_common(ddb_run_store.read_state_common("r"))


def test_the_gate_reads_a_pending_state_item_without_jobs_as_unreadable(ddb_run_store):
    """STATE 缺 jobs、run 未结束：闸的第一步同样读不出（公共部分要求 jobs 是 Map），抛 RunStateUnreadable，条目原样不动。按标识读运行态
    与结束写见下一条。"""
    from gherkai_core.adapters.run_store.ddb import RunStateUnreadable

    meta, state = _pending_run("nojobs")
    ddb_run_store.create_run(meta, state)
    item = {k: v for k, v in _state_item(ddb_run_store, "nojobs").items() if k != "jobs"}
    ddb_run_store._table.put_item(Item=item)
    with pytest.raises(RunStateUnreadable):
        ddb_run_store.read_state_common("nojobs")
    assert typed(_state_item(ddb_run_store, "nojobs")) == {k: v for k, v in _pending_item("nojobs").items() if k != "jobs"}


def _advance_cloud_run(store, run_id: str, status: str) -> None:
    """经写入口把 `_pending_run(run_id)` 的 run 推到 run 级状态 status：pending 是刚建好；running 是它的 job 已认领、执行中；passed 是
    这个 job 以 passed 结束、run 随之结束（状态分组随之换成已结束的那一组）。"""
    meta, state = _pending_run(run_id)
    store.create_run(meta, state)
    if status == "pending":
        return
    assert store.try_claim_job(run_id, "s", claimed_at="2026-07-01T00:00:01Z") is True
    if status == "passed":
        assert store.commit_job_states(run_id, [JobState("s", Status.PASSED)], ended_at="2026-07-01T00:01:00Z") == CommitOutcome.ENDED_RUN


@pytest.mark.parametrize("call", ["load_run_state", "end_run"])
@pytest.mark.parametrize("status", ["pending", "running", "passed"])
def test_a_state_item_without_jobs_is_unreadable_until_finished_and_never_ended_as_passed(ddb_run_store, monkeypatch, status, call):
    """云端 STATE 经写入口写成之后删去 jobs（其余不变），run 级状态为 pending 或 running：`load_run_state` 与结束写
    （settle-past-deadline）都抛 CommonPartUnreadable（ValueError 的子类），说明是「job 清单缺失或形态不对」，不读成空、不把这个 run
    写成 passed；run 级状态为 passed（已结束）：`load_run_state` 抛的类型恰为 ValueError、说明是同一句，结束写返回 False。各情形下整个
    STATE 条目读回都不变（ADR 0037 决策 7「读的一方」里「缺席的键」，与本机 run_state.json 同一规则）。结束写没有写在 botocore 一层
    观察：调用发出的请求整份比对，每一格都只有一次强一致读 STATE 的 GetItem，没有 PutItem、UpdateItem 或别的写请求。返回值与异常、
    发出的请求与读回的条目都按值连同类型比（结束写返回的是 False，不是 0 或 None）。"""
    from gherkai_core.serialize import CommonPartUnreadable

    _advance_cloud_run(ddb_run_store, "nojobs", status)
    item = {k: v for k, v in _state_item(ddb_run_store, "nojobs").items() if k != "jobs"}
    # 构造的前提：经写入口推到的 STATE 条目去掉 jobs（认领标记只在 jobs 里）
    without_jobs = {
        "pending": {k: v for k, v in _pending_item("nojobs").items() if k != "jobs"},
        "running": {"run_id": "nojobs", "item_type": "STATE", "status": "running", "status_group": "live", "started_at": "t",
                    "claim_count": Decimal(1), "write_seq": Decimal(1)},
        "passed": {"run_id": "nojobs", "item_type": "STATE", "status": "passed", "status_group": "passed", "started_at": "t",
                   "ended_at": "2026-07-01T00:01:00Z", "claim_count": Decimal(1), "write_seq": Decimal(2)}}[status]
    assert typed(item) == without_jobs
    ddb_run_store._table.put_item(Item=item)
    calls = {"load_run_state": lambda: ddb_run_store.load_run_state("nojobs"),
             "end_run": lambda: ddb_run_store.end_run("nojobs", RUN_ENDINGS["settle-past-deadline"],
                                                      ended_at="2026-11-20T02:00:00Z")}
    expected = {("pending", "load_run_state"): Raised(CommonPartUnreadable, "job 清单缺失或形态不对"),
                ("pending", "end_run"): Raised(CommonPartUnreadable, "job 清单缺失或形态不对"),
                ("running", "load_run_state"): Raised(CommonPartUnreadable, "job 清单缺失或形态不对"),
                ("running", "end_run"): Raised(CommonPartUnreadable, "job 清单缺失或形态不对"),
                ("passed", "load_run_state"): Raised(ValueError, "job 清单缺失或形态不对"),
                ("passed", "end_run"): False}
    requests = aws_requests(monkeypatch)
    got = outcome(calls[call])
    seen = list(requests)
    assert typed((got, seen)) == typed((expected[(status, call)], [AwsRequest("dynamodb", "GetItem", {
        "TableName": "gherkai-runs", "Key": {"run_id": "nojobs", "item_type": "STATE"}, "ConsistentRead": True})]))
    assert typed(_state_item(ddb_run_store, "nojobs")) == without_jobs


def test_read_head_reads_the_head_once_without_the_jobs_object(aws, ddb_run_store, monkeypatch):
    """闸的第二步先只读头（强一致、整个 META 条目，不取 jobs 对象），看头里的记录格式版本；是本格式的再由同一份头拼回整份运行定义，
    头不另读、jobs 对象只取一次。`load_run_meta` 是这两步的合成，结果相同，读头同样强一致。

    强一致只能在调用参数上核：替身不模拟最终一致。真实的表上退回最终一致时，kicker 由 STATE 的新建触发、META 只早一次写，可能读到
    「头不在」，闸会以 error 变体结束一个刚提交的正常 run。"""
    from gherkai_core.adapters.run_store.ddb import SubmissionHead
    from gherkai_core.errors import DefinitionContractError

    _fixed_segments(monkeypatch, _SEGMENT)
    meta, state = _deep_meta("h")
    ddb_run_store.create_run(meta, state)
    fetched = _recording_get_object(aws, monkeypatch)
    real = ddb_run_store._table.get_item
    reads: list[dict] = []
    monkeypatch.setattr(ddb_run_store._table, "get_item", lambda **kw: reads.append(kw) or real(**kw))
    assert ddb_run_store.read_head("nope") is None
    head = ddb_run_store.read_head("h")
    # 读头带回整个 META 条目
    assert typed((type(head), head.run_id, {**head.item, "meta_json": json_doc(head.item["meta_json"], end="")})) == (
        SubmissionHead, "h", _short_head("h", _key("h")))
    assert typed((head.schema_version(), head.cli_version)) == (2, None)
    assert fetched == []
    meta_reads = [{"Key": {"run_id": rid, "item_type": "META"}, "ConsistentRead": True} for rid in ("nope", "h")]
    assert typed(reads) == meta_reads
    monkeypatch.setattr(ddb_run_store._table, "get_item", lambda **kw: pytest.fail("头不另读"))
    assert typed(ddb_run_store.meta_from_head(head)) == meta
    assert typed(fetched) == [{"Bucket": "gherkai-artifacts", "Key": _key("h")}]
    reads.clear()
    monkeypatch.setattr(ddb_run_store._table, "get_item", lambda **kw: reads.append(kw) or real(**kw))
    assert typed(ddb_run_store.load_run_meta("h")) == meta
    assert typed(reads) == meta_reads[1:]
    monkeypatch.setattr(ddb_run_store._table, "get_item", real)

    raw = _head(aws, "h")
    for value, want in ((None, 0), ("2", Raised(DefinitionContractError, "META 的 schema_version 须为整数，现为 '2'")),
                        (Decimal("2.5"), Raised(DefinitionContractError, "META 的 schema_version 须为整数，现为 Decimal('2.5')")),
                        (True, Raised(DefinitionContractError, "META 的 schema_version 须为整数，现为 True"))):
        item = {k: v for k, v in raw.items() if k != "schema_version"}
        if value is not None:
            item["schema_version"] = value
        ddb_run_store._table.put_item(Item=item)
        assert typed(outcome(ddb_run_store.read_head("h").schema_version)) == want


def test_the_head_carries_the_deadline_without_the_jobs_object(aws, ddb_run_store, monkeypatch):
    """头顶层的运行期限（ADR 0054 决策二「落点是运行定义」一段）随读头带回：运行态读不出时后端到期结束只读头里的记录格式版本与期限，
    不取 jobs 对象、不拼回运行定义（ADR 0054 决策九「落实时」一段第一步）。与运行定义里的期限是同一个时刻；缺失、不是字符串、不带时区、
    读不出，或由它推出的时刻越出可表示范围的，都是定义违约（与读整份运行定义同一取法，`run_deadline.deadline_from_iso`）。"""
    from gherkai_core.errors import DefinitionContractError

    meta, state = _pending_run("d")
    ddb_run_store.create_run(meta, state)
    fetched = _recording_get_object(aws, monkeypatch)
    # 运行定义里的期限 2026-01-01T01:00:00+00:00
    assert typed(ddb_run_store.read_head("d").deadline()) == datetime(2026, 1, 1, 1, 0, tzinfo=timezone.utc)
    assert fetched == []

    raw = _head(aws, "d")
    ddb_run_store._table.put_item(Item={k: v for k, v in raw.items() if k != "deadline_at"})
    with pytest.raises(DefinitionContractError, match="deadline_at"):
        ddb_run_store.read_head("d").deadline()
    for value in (Decimal(7), "2026-11-08T10:00:00", "不是时刻", "9999-12-31T23:59:00+00:00"):
        ddb_run_store._table.put_item(Item={**raw, "deadline_at": value})
        # 说明里带着读到的值
        assert outcome(ddb_run_store.read_head("d").deadline) == Raised(
            DefinitionContractError, f"提交记录的头里的 deadline_at 须为带时区的 ISO 时刻，且在可表示的时刻范围之内（现为 {value!r}）")


@pytest.mark.parametrize("meta_json", [None, 7], ids=["absent", "not-a-string"])
def test_meta_from_head_reports_a_head_without_meta_json_as_a_contract_error(aws, ddb_run_store, meta_json):
    """头缺 meta_json 或它不是字符串：定义违约（推进器据此以 error 变体结束），不是别的异常。"""
    from gherkai_core.errors import DefinitionContractError

    meta, state = _pending_run("m")
    ddb_run_store.create_run(meta, state)
    item = {k: v for k, v in _head(aws, "m").items() if k != "meta_json"}
    if meta_json is not None:
        item["meta_json"] = meta_json
    ddb_run_store._table.put_item(Item=item)
    assert outcome(ddb_run_store.meta_from_head, ddb_run_store.read_head("m")) == Raised(
        DefinitionContractError, "提交记录的头缺 meta_json，或它不是字符串")


@pytest.mark.parametrize("read", ["read_state_common", "read_head"])
def test_the_gate_reads_raise_a_failed_get_item_as_it_is(ddb_run_store, monkeypatch, read):
    """闸的两种读，读取本身的错误原样抛出（ADR 0054 决策九「落实时」第一、二步），不吞成「不存在」：吞掉的话，一次限流在第一步会被当成
    运行态不存在而清扫一个仍在执行的 run，在第二步会被当成头不在而以 error 变体结束一个正常的 run。"""
    from botocore.exceptions import ClientError

    meta, state = _pending_run("t")
    ddb_run_store.create_run(meta, state)
    throttled = ClientError({"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "slow down"}}, "GetItem")

    def get_item(**kw):
        raise throttled

    monkeypatch.setattr(ddb_run_store._table, "get_item", get_item)
    got = outcome(getattr(ddb_run_store, read), "t")
    assert (got, got.error is throttled) == (
        Raised(ClientError, "An error occurred (ProvisionedThroughputExceededException) when calling the GetItem operation: slow down"), True)


# ---- 读整份运行定义（ADR 0030 决定六「云端提交记录」条的「读整份定义」「jobs 对象取不到时」两项）----
def _head(aws, run_id: str) -> dict:
    return aws["ddb"].Table(aws["table_name"]).get_item(Key={"run_id": run_id, "item_type": "META"},
                                                        ConsistentRead=True)["Item"]


def _recording_get_object(aws, monkeypatch) -> list[dict]:
    """包住共享 s3 client 的 get_object，记下每次调用的参数。"""
    calls: list[dict] = []
    real = aws["s3"].get_object

    def get_object(**kwargs):
        calls.append(kwargs)
        return real(**kwargs)

    monkeypatch.setattr(aws["s3"], "get_object", get_object)
    return calls


def _meta_get_item(aws, run_id: str) -> AwsRequest:
    """读整份运行定义时读头的那一次请求：强一致地读这个 run 的整个 META 条目。"""
    return AwsRequest("dynamodb", "GetItem", {"TableName": aws["table_name"], "Key": {"run_id": run_id, "item_type": "META"},
                                              "ConsistentRead": True})


def test_load_run_meta_checks_the_schema_before_fetching_the_jobs_object(aws, ddb_run_store, monkeypatch):
    """头顶层的记录格式版本为 3、顶层的写出版本为 9.9.0，meta_json 里的副本同为 3、写出版本写 1.0.0：抛的类型恰为
    UnsupportedDefinitionSchema，说明是「提交记录的 run 记录格式版本是 3，本读端读写的是 2」，found 为 3，写出版本取顶层的 9.9.0；发出的
    请求整份比对，只有读头的那一次 GetItem，不取 jobs 对象。同一条记录把顶层与副本都换回 2 即照常读出，请求是读头之后取一次这个 run
    的 jobs 对象，说明前面没有取是因为版本。异常的各项、读回的运行定义与发出的请求都按值连同类型比。"""
    from gherkai_core.errors import UnsupportedDefinitionSchema

    _fixed_segments(monkeypatch, _SEGMENT)
    meta, state = _deep_meta("future")
    ddb_run_store.create_run(meta, state)
    head = _head(aws, "future")
    later = json.loads(head["meta_json"]) | {"schema_version": 3, "cli_version": "1.0.0"}
    ddb_run_store._table.put_item(Item={**head, "schema_version": 3, "cli_version": "9.9.0", "meta_json": json.dumps(later)})
    requests = aws_requests(monkeypatch)

    raised = None
    try:
        ddb_run_store.load_run_meta("future")
    except Exception as exc:  # noqa: BLE001 —— 异常本身就是要比对的出口
        raised = exc
    seen = list(requests)
    assert typed((type(raised), str(raised), raised.found, raised.cli_version)) == typed((
        UnsupportedDefinitionSchema, "提交记录的 run 记录格式版本是 3，本读端读写的是 2", 3, "9.9.0"))
    assert typed(seen) == typed([_meta_get_item(aws, "future")])
    ddb_run_store._table.put_item(Item=head)
    requests.clear()
    assert typed(ddb_run_store.load_run_meta("future")) == typed(meta)
    seen = list(requests)
    assert typed(seen) == typed([_meta_get_item(aws, "future"),
                                   AwsRequest("s3", "GetObject", {"Bucket": "gherkai-artifacts", "Key": _key("future")})])


@pytest.mark.parametrize("meta_json", ["a-copy-of-3", "{不是 JSON", None], ids=["copy", "broken", "absent"])
def test_load_run_meta_compares_the_top_level_version_before_reading_meta_json(aws, ddb_run_store, monkeypatch, meta_json):
    """读整份运行定义先比头顶层的记录格式版本（与闸读的是同一个属性，ADR 0030 决定六「云端提交记录」条）：顶层为 3、顶层的写出版本是
    数值 17，meta_json 是副本为 3 的一份、写成「{不是 JSON」或缺席，都抛类型恰为 UnsupportedDefinitionSchema、说明为「提交记录的 run
    记录格式版本是 3，本读端读写的是 2」的异常，found 为 3，写出版本原样带出 17（不是字符串也不核）；不解析 meta_json，写坏或缺席时
    同样给出别的格式，而不是定义违约。发出的请求整份比对，只有读头的那一次 GetItem，不取 jobs 对象。异常的各项与请求都按值连同类型比：
    found 是整数 3，写出版本是 DynamoDB 读回的 Decimal("17")。"""
    from gherkai_core.errors import UnsupportedDefinitionSchema

    meta, state = _deep_meta("other")
    ddb_run_store.create_run(meta, state)
    head = {**_head(aws, "other"), "schema_version": 3, "cli_version": 17}
    if meta_json is None:
        del head["meta_json"]
    elif meta_json == "a-copy-of-3":
        head["meta_json"] = json.dumps(json.loads(head["meta_json"]) | {"schema_version": 3})
    else:
        head["meta_json"] = meta_json
    ddb_run_store._table.put_item(Item=head)
    requests = aws_requests(monkeypatch)

    raised = None
    try:
        ddb_run_store.load_run_meta("other")
    except Exception as exc:  # noqa: BLE001 —— 异常本身就是要比对的出口
        raised = exc
    seen = list(requests)
    assert typed((type(raised), str(raised), raised.found, raised.cli_version)) == typed((
        UnsupportedDefinitionSchema, "提交记录的 run 记录格式版本是 3，本读端读写的是 2", 3, Decimal("17")))
    assert typed(seen) == typed([_meta_get_item(aws, "other")])


@pytest.mark.parametrize("copy", [3, 1, None], ids=["higher", "lower", "absent"])
def test_load_run_meta_treats_a_disagreeing_copy_in_meta_json_as_a_contract_error(aws, ddb_run_store, monkeypatch, copy):
    """头顶层是本格式（2）、meta_json 里的副本为 3、1 或缺这个键（读作 0）：两处本该恒同而不同，抛的类型恰为 DefinitionContractError，
    说明为「提交记录 meta_json 里的记录格式版本与头的顶层不同」，不是别的格式写出；发出的请求整份比对，只有读头的那一次 GetItem，不取
    jobs 对象（换回 2 时照常取，见上面第一条）。"""
    from gherkai_core.errors import DefinitionContractError

    meta, state = _deep_meta("copy")
    ddb_run_store.create_run(meta, state)
    head = _head(aws, "copy")
    inner = json.loads(head["meta_json"])
    if copy is None:
        del inner["schema_version"]
    else:
        inner["schema_version"] = copy
    ddb_run_store._table.put_item(Item={**head, "meta_json": json.dumps(inner)})
    requests = aws_requests(monkeypatch)

    got = outcome(ddb_run_store.load_run_meta, "copy")
    seen = list(requests)
    assert typed((got, seen)) == typed((Raised(DefinitionContractError, "提交记录 meta_json 里的记录格式版本与头的顶层不同"),
                                          [_meta_get_item(aws, "copy")]))


def _python_says(call) -> str:
    """解释器对 call 报的错，写成「类型：原文」。拼回运行定义时形态不对的说明转述这一段，它的原文随 Python 版本而变，期望按执行测试的
    解释器取。"""
    try:
        call()
    except Exception as exc:  # noqa: BLE001 —— 取的就是解释器自己的说明
        return f"{type(exc).__name__}：{exc}"
    raise AssertionError(f"{call} 没有抛出")


# 拼回运行定义时形态不对的说明的前一半
_SHAPE_WRONG = "提交记录里的运行定义形态不对"


@pytest.mark.parametrize("corrupt, message", [
    ("no_ref", "提交记录的头缺 jobs_ref，找不到其中的 job 列表"),
    ("ref_not_s3", "提交记录头里的 jobs_ref 须为 s3:// 地址，现为 str"),
    ("ref_without_key", "提交记录头里的 jobs_ref 缺桶名或键：'s3://gherkai-artifacts'"),
    ("ref_not_text", "提交记录头里的 jobs_ref 须为 s3:// 地址，现为 Decimal"),
    ("jobs_in_head", "提交记录的头里不应有 job 列表"),
    ("body_not_json", "提交记录里的 job 列表不是合法的 JSON"),
    ("body_not_array", "提交记录里的 job 列表须为 JSON 数组，现为 dict"),
    ("headers_a_list", f"{_SHAPE_WRONG}（{_python_says(lambda: ['x'].items())}）"),
    ("task_defs_a_string", f"{_SHAPE_WRONG}（{_python_says(lambda: dict('abc'))}）"),
    ("task_defs_a_list", f"{_SHAPE_WRONG}（{_python_says(lambda: dict([1]))}）"),
    ("scenarios_null", f"{_SHAPE_WRONG}（{_python_says(lambda: tuple(None))}）"),
])
def test_load_run_meta_reports_malformed_records_as_contract_errors(aws, ddb_run_store, corrupt, message):
    """头缺 jobs_ref、地址不是 s3://<桶>/<键>、meta_json 里另有 jobs、jobs 对象的内容不是 JSON 数组，以及拼回运行定义时字段的形态不对
    （额外请求头是数组、worker 修订表是字符串或数组、job 的 scenarios 为 null）：都是定义违约，不漏成 KeyError、TypeError、ValueError
    或 AttributeError。漏出去的话，云端推进器把它当成读取失败、对这条记录一再重试，这个 run 永远结束不了。"""
    from gherkai_core.errors import DefinitionContractError

    meta, state = _deep_meta("bad")
    ddb_run_store.create_run(meta, state)
    head = _head(aws, "bad")
    [key] = _jobs_object_keys(aws, "bad")
    table = ddb_run_store._table
    in_meta_json = {"headers_a_list": ("extra_http_headers", ["x"]), "task_defs_a_string": ("worker_task_defs", "abc"),
                    "task_defs_a_list": ("worker_task_defs", [1])}
    if corrupt in in_meta_json:
        name, value = in_meta_json[corrupt]
        table.put_item(Item={**head, "meta_json": json.dumps(json.loads(head["meta_json"]) | {name: value})})
    elif corrupt == "scenarios_null":
        jobs = json.loads(aws["s3"].get_object(Bucket=aws["bucket"], Key=key)["Body"].read())
        jobs[0]["scenarios"] = None
        aws["s3"].put_object(Bucket=aws["bucket"], Key=key, Body=json.dumps(jobs).encode())
    elif corrupt == "no_ref":
        table.put_item(Item={k: v for k, v in head.items() if k != "jobs_ref"})
    elif corrupt == "ref_not_s3":
        table.put_item(Item={**head, "jobs_ref": f"https://{aws['bucket']}/{key}"})
    elif corrupt == "ref_without_key":
        table.put_item(Item={**head, "jobs_ref": f"s3://{aws['bucket']}"})
    elif corrupt == "ref_not_text":
        table.put_item(Item={**head, "jobs_ref": Decimal(1)})
    elif corrupt == "jobs_in_head":
        table.put_item(Item={**head, "meta_json": json.dumps(json.loads(head["meta_json"]) | {"jobs": []})})
    else:
        body = b"{not json" if corrupt == "body_not_json" else b'{"jobs": []}'
        aws["s3"].put_object(Bucket=aws["bucket"], Key=key, Body=body)
    assert outcome(ddb_run_store.load_run_meta, "bad") == Raised(DefinitionContractError, message)


def _client_error(code: str, status: int):
    from botocore.exceptions import ClientError

    return ClientError({"Error": {"Code": code, "Message": code}, "ResponseMetadata": {"HTTPStatusCode": status}}, "GetObject")


@pytest.mark.parametrize("case", ["missing", "access_denied", "no_such_bucket", "no_response", "body_read"])
def test_load_run_meta_marks_jobs_object_read_failures_with_their_kind(aws, ddb_run_store, monkeypatch, case):
    """取 jobs 对象的那一次读失败：抛 JobsObjectUnreadable，类别区分键不存在、拒绝访问与别的错误（错误码另带，没有收到响应时为
    None），原异常在 __cause__；它不落在「内容不合法」的口径里，调用方不会把它当成定义违约。缺键在替身上真实删去对象，拒绝访问与
    没有响应由替换后的 get_object 抛出（替身在没有列举权限时取缺键的行为不等价，真实的表上另核）。jobs 对象键的随机段固定住，地址
    写得出字面量。"""
    from botocore.exceptions import ClientError, EndpointConnectionError, ReadTimeoutError

    from gherkai_core.adapters.run_store.jobs_object import JobsObjectFailure, JobsObjectUnreadable
    from gherkai_core.serialize import UNREADABLE_RECORD_ERRORS

    _fixed_segments(monkeypatch, _SEGMENT)
    meta, state = _deep_meta("gone")
    ddb_run_store.create_run(meta, state)
    key = _key("gone")
    assert _jobs_object_keys(aws, "gone") == [key]
    ref = f"s3://gherkai-artifacts/{key}"
    real_get = aws["s3"].get_object
    if case == "missing":
        aws["s3"].delete_object(Bucket=aws["bucket"], Key=key)
        want = (JobsObjectFailure.MISSING, "NoSuchKey", "对象不存在",
                Raised(aws["s3"].exceptions.NoSuchKey,
                       "An error occurred (NoSuchKey) when calling the GetObject operation: The specified key does not exist."))
    elif case == "access_denied":
        monkeypatch.setattr(aws["s3"], "get_object", lambda **kw: (_ for _ in ()).throw(_client_error("AccessDenied", 403)))
        want = (JobsObjectFailure.ACCESS_DENIED, "AccessDenied", "被拒绝访问",
                Raised(ClientError, "An error occurred (AccessDenied) when calling the GetObject operation: AccessDenied"))
    elif case == "no_such_bucket":
        ref = f"s3://no-such-bucket-gherkai-x/{key}"
        ddb_run_store._table.put_item(Item={**_head(aws, "gone"), "jobs_ref": ref})
        bucket_missing = "An error occurred (NoSuchBucket) when calling the GetObject operation: The specified bucket does not exist"
        want = (JobsObjectFailure.OTHER, "NoSuchBucket", bucket_missing, Raised(aws["s3"].exceptions.NoSuchBucket, bucket_missing))
    elif case == "no_response":
        monkeypatch.setattr(aws["s3"], "get_object",
                            lambda **kw: (_ for _ in ()).throw(EndpointConnectionError(endpoint_url="https://s3")))
        want = (JobsObjectFailure.OTHER, None, 'Could not connect to the endpoint URL: "https://s3"',
                Raised(EndpointConnectionError, 'Could not connect to the endpoint URL: "https://s3"'))
    else:
        class _Body:
            def read(self):
                raise ReadTimeoutError(endpoint_url="https://s3")

        monkeypatch.setattr(aws["s3"], "get_object", lambda **kw: {**real_get(**kw), "Body": _Body()})
        want = (JobsObjectFailure.OTHER, None, 'Read timeout on endpoint URL: "https://s3"',
                Raised(ReadTimeoutError, 'Read timeout on endpoint URL: "https://s3"'))

    got = outcome(ddb_run_store.load_run_meta, "gone")
    failure, code, said, cause = want
    assert (got, got.error.failure, got.error.error_code, got.error.run_id, got.error.ref, Raised.of(got.error.__cause__)) == (
        Raised(JobsObjectUnreadable, f"读取 run gone 的提交记录里的 job 列表（{ref}）失败：{said}"), failure, code, "gone", ref, cause)
    assert not isinstance(got.error, UNREADABLE_RECORD_ERRORS)


def test_load_run_meta_lets_non_s3_errors_through_unwrapped(aws, ddb_run_store, monkeypatch):
    """S3 之外的异常（注入的句柄不对一类的装配错误）不包成 JobsObjectUnreadable：那不是这次读的结果。"""
    from gherkai_core.adapters.run_store.jobs_object import JobsObjectUnreadable

    meta, state = _deep_meta("wired")
    ddb_run_store.create_run(meta, state)
    monkeypatch.setattr(aws["s3"], "get_object", lambda **kw: (_ for _ in ()).throw(AttributeError("not an s3 client")))
    # 类型恰为 AttributeError：不是 JobsObjectUnreadable
    assert outcome(ddb_run_store.load_run_meta, "wired") == Raised(AttributeError, "not an s3 client")


def test_tunnel_headers_and_warmup_url_stay_in_the_head(aws, ddb_run_store, monkeypatch):
    """会话预热地址（带隧道令牌）与额外请求头留在头的 meta_json 里，jobs 对象里没有它们（ADR 0030 决定六「令牌与额外请求头留在头里」）。"""
    import dataclasses

    _fixed_segments(monkeypatch, _SEGMENT)
    meta, state = _deep_meta("tun")
    meta = dataclasses.replace(meta, extra_http_headers=(("x-gherkai-tunnel", "secret-header-value"),),
                               session_warmup_url="https://edge.example/warmup?token=secret-token-value")
    ddb_run_store.create_run(meta, state)
    head, _state, objects = _values(aws, "tun")
    assert (typed(head), typed(objects)) == (
        _short_head("tun", _key("tun"), extra_http_headers={"x-gherkai-tunnel": "secret-header-value"},
                    session_warmup_url="https://edge.example/warmup?token=secret-token-value"),
        {_key("tun"): _DEEP_JOBS})
    assert typed(ddb_run_store.load_run_meta("tun")) == meta


def test_header_only_reads_never_fetch_the_jobs_object(aws, jobs_objects, monkeypatch):
    """只读头的各处不取 jobs 对象（ADR 0030 决定六「读整份定义」一项），注入了 jobs 对象存取的 store 也一样：读头、读运行态与列举都
    不发 GetObject。最后读一次整份定义（一次 GetObject），说明记录调用的替身接上了。"""
    from gherkai_core.adapters.run_store.ddb import DynamoDBRunStore
    from tests.conftest import STATUS_GROUP_INDEX

    from gherkai_core.model import DefinitionHeader, RunListing

    _fixed_segments(monkeypatch, _SEGMENT)
    store = DynamoDBRunStore(aws["ddb"].Table(aws["table_name"]), jobs_objects=jobs_objects,
                             list_index_name=STATUS_GROUP_INDEX)
    meta, state = _deep_meta("hdr-only")
    store.create_run(meta, state)
    fetched = _recording_get_object(aws, monkeypatch)

    deadline = datetime(2026, 1, 1, 1, 0, tzinfo=timezone.utc)
    pending = _pending_state("hdr-only", ("features/表单.feature:3",), started_at=None)
    assert typed(store.peek_definition_header("hdr-only")) == DefinitionHeader(schema_version=2, cli_version=None, deadline_at=deadline)
    assert typed(store.load_run_state("hdr-only")) == pending
    assert typed(store.list_runs([Status.PENDING], limit=None)) == [
        RunListing(run_id="hdr-only", status=Status.PENDING, state=pending, detached=False, header=(2, None), deadline_at=deadline)]
    assert fetched == []
    assert typed(store.load_run_meta("hdr-only")) == meta
    assert typed(fetched) == [{"Bucket": "gherkai-artifacts", "Key": _key("hdr-only")}]


# ---- 没有注入 jobs 对象的存取（ADR 0030 决定六「云端提交记录」条的「装配」一项）----
def test_store_without_jobs_objects_refuses_create_and_full_read_for_every_run(aws, ddb_run_store, monkeypatch):
    """没有注入 jobs 对象存取的 DynamoDBRunStore：建 run 与读整份运行定义一律报装配缺失，不带多行参数的 run 同样报，没有 job 的运行
    定义也先报装配缺失；报之前不发任何读写。只读头的读照常。"""
    from gherkai_core.adapters.run_store.ddb import DynamoDBRunStore
    from gherkai_core.model import RunMeta, RunState

    plain = _sample_run("plain")  # step 没有参数
    ddb_run_store.create_run(plain.run_meta, _initial_state("plain", [j.scope_id for j in plain.run_meta.jobs]))
    table = aws["ddb"].Table(aws["table_name"])
    bare = DynamoDBRunStore(table)
    calls: list[str] = []
    for name in ("get_item", "put_item", "update_item"):
        monkeypatch.setattr(table, name, lambda _n=name, **kw: calls.append(_n))
    for name in ("get_object", "put_object"):
        monkeypatch.setattr(aws["s3"], name, lambda _n=name, **kw: calls.append(_n))

    other = _sample_run("other").run_meta
    empty = RunMeta(run_id="empty", created_at="t", jobs=(), deadline_at="2026-01-01T01:00:00+00:00",
                    worker_protocol_version=WORKER_PROTOCOL_VERSION)
    not_wired = Raised(RuntimeError, "本进程的 RunStore 没有配置提交记录里 job 列表的存取，建不了 run、也读不了整份提交记录"
                                     "（配置缺失：起 RunStore 的地方须注入 jobs_objects）")
    assert outcome(bare.create_run, other, _initial_state("other", [j.scope_id for j in other.jobs])) == not_wired
    assert outcome(bare.create_run, empty, RunState(run_id="empty", status=Status.PENDING, jobs={})) == not_wired
    for run_id in ("plain", "nope"):
        assert outcome(bare.load_run_meta, run_id) == not_wired
    assert calls == []

    monkeypatch.undo()
    from gherkai_core.model import DefinitionHeader

    assert typed(bare.peek_definition_header("plain")) == DefinitionHeader(
        schema_version=2, cli_version=None, deadline_at=datetime(2026, 6, 29, 2, 15, tzinfo=timezone.utc))
    assert typed(bare.load_run_state("plain")) == _pending_state(
        "plain", ("features/wiki.feature:6", "登录场景"), started_at="2026-07-01T00:00:00Z")
    assert table.get_item(Key={"run_id": "other", "item_type": "META"}).get("Item") is None
    assert _jobs_object_keys(aws, "other") == [] and _jobs_object_keys(aws, "empty") == []


# ---- 建 run 是条件写（ADR 0030 决定六「建 run 是条件写」条与「建 run 的次序与失败时留下的」一项，ADR 0054 决策五）----
def _doc_meta(run_id: str, content: str, *, extra_scope: bool = False):
    """带 docString 的 definition。同一 run_id 下换 content 再建，jobs 对象若被重写，正文就会变；extra_scope 再多一个 scope，运行态
    若被重写会多出一个条目。"""
    from gherkai_core.model import Job, RunMeta, RunState, Scenario, Step, StepArgument

    def job(scope_id):
        return Job(scope_id=scope_id, scope_name=scope_id, engine="midscene", timeout_s=300.0, scenarios=(
            Scenario(id=f"{scope_id}:1", name="sc", steps=(
                Step(0, "Then", "看结果", StepArgument(kind="docString", content=content)),)),))
    jobs = (job("s"), job("t")) if extra_scope else (job("s"),)
    meta = RunMeta(run_id=run_id, created_at="t", jobs=jobs, deadline_at="2026-01-01T01:00:00+00:00",
                   worker_protocol_version=WORKER_PROTOCOL_VERSION)
    state = RunState(run_id=run_id, status=Status.PENDING, started_at="t",
                     jobs={j.scope_id: JobState(j.scope_id, Status.PENDING) for j in jobs})
    return meta, state


def _snapshot(aws, run_id: str) -> tuple[dict | None, dict | None, dict[str, bytes]]:
    """库中原样：META item、STATE item 与桶里全部对象（key → 正文）。"""
    table = aws["ddb"].Table(aws["table_name"])
    items = tuple(table.get_item(Key={"run_id": run_id, "item_type": t}, ConsistentRead=True).get("Item")
                  for t in ("META", "STATE"))
    s3 = aws["s3"]
    objects = {o["Key"]: s3.get_object(Bucket=aws["bucket"], Key=o["Key"])["Body"].read()
               for o in s3.list_objects_v2(Bucket=aws["bucket"]).get("Contents", [])}
    return items[0], items[1], objects


def _values(aws, run_id: str) -> tuple[dict | None, dict | None, dict]:
    """`_snapshot` 读成值：头的 meta_json 与桶里各对象的正文按 UTF-8 严格解码、读成 JSON 值（两者末尾都没有换行），其余原样。"""
    head, state, objects = _snapshot(aws, run_id)
    if head is not None:
        head = {**head, "meta_json": json_doc(head["meta_json"], end="")}
    return head, state, {key: json_doc(body.decode("utf-8"), end="") for key, body in objects.items()}


def _doc_jobs(content: str, *, extra_scope: bool = False) -> list:
    """`_doc_meta(…, content, extra_scope=…)` 的 job 列表写在 jobs 对象里的内容。"""
    return [{"scope_id": s, "scope_name": s, "engine": "midscene",
             "scenarios": [{"id": f"{s}:1", "name": "sc", "steps": [
                 {"index": 0, "keyword": "Then", "text": "看结果", "argument": {"kind": "docString", "content": content}}]}],
             "assertion_votes": 1, "timeout_s": 300.0, "target": {"device": "desktop", "ui_kind": "web"}, "device_request": None}
            for s in (("s", "t") if extra_scope else ("s",))]


def _claimed_item(run_id: str, token: str) -> dict:
    """`_doc_meta(run_id, …)` 建好之后认领 s（不给认领时刻）、认领标记为 token 时的 STATE 条目。"""
    return {**_pending_item(run_id), "status": "running", "claim_count": Decimal(1), "write_seq": Decimal(1),
            "jobs": {"s": {"status": "running", "claim_token": token}}}


def test_create_run_writes_the_jobs_object_then_head_then_state_without_reading_first(aws, ddb_run_store, monkeypatch):
    """次序：带「键不存在才写」条件的 jobs 对象写在前，两次带「条目不存在」条件的 put 在后（头先于运行态）；建 run 之前不读表。jobs
    对象不带 tag。"""
    order: list[str] = []
    table = ddb_run_store._table
    real_get, real_put, real_s3_put = table.get_item, table.put_item, aws["s3"].put_object

    def get_item(**kwargs):
        order.append("get")
        return real_get(**kwargs)

    def put_item(**kwargs):
        returned = kwargs.get("ReturnValuesOnConditionCheckFailure")
        order.append(f"put {kwargs['Item']['item_type']} if {kwargs.get('ConditionExpression')}"
                     + (f" returning {returned}" if returned else ""))
        return real_put(**kwargs)

    def put_object(**kwargs):
        order.append(f"s3 put if-none-match={kwargs.get('IfNoneMatch')} tagged={'Tagging' in kwargs}")
        return real_s3_put(**kwargs)

    monkeypatch.setattr(table, "get_item", get_item)
    monkeypatch.setattr(table, "put_item", put_item)
    monkeypatch.setattr(aws["s3"], "put_object", put_object)
    ddb_run_store.create_run(*_doc_meta("ord", "正文"))
    # 头的写在条件不成立时带回已有的头（认出是不是这一次先前写成的，不另读）
    assert order == ["s3 put if-none-match=* tagged=False",
                     "put META if attribute_not_exists(run_id) returning ALL_OLD",
                     "put STATE if attribute_not_exists(run_id)"]
    [key] = _jobs_object_keys(aws, "ord")
    assert aws["s3"].get_object_tagging(Bucket=aws["bucket"], Key=key)["TagSet"] == []


def test_create_run_twice_writes_jobs_objects_under_different_keys(aws, ddb_run_store):
    """同一个 run 标识的两次建 run 各写一个新键：键形态是 definitions/<run_id>/<32 个十六进制字符>.json，两次的键不同。"""
    ddb_run_store.create_run(*_doc_meta("twice", "第一版正文"))
    assert outcome(ddb_run_store.create_run, *_doc_meta("twice", "第二版正文")) == Raised(RunAlreadyExists, "run twice 已存在，不重新建立")
    # 键里的随机段出自生产的随机源，这条用例核的就是它，固定不了，按形态比；桶里列出两个键即两次的键不同
    one_key = matching_text(r"definitions/twice/[0-9a-f]{32}\.json")
    assert typed(_jobs_object_keys(aws, "twice")) == [one_key, one_key]


def test_create_run_on_existing_run_leaves_records_and_adds_only_an_unreferenced_jobs_object(aws, ddb_run_store, monkeypatch):
    """对已有的 run 再建（jobs 对象的键不同）：抛 RunAlreadyExists，头、运行态与先前的 jobs 对象都不变，只多出一个没有记录指向的
    jobs 对象（正文是这次的）。读回的仍是先建的那份运行定义。"""
    _fixed_segments(monkeypatch, "a" * 32, "b" * 32)
    _fixed_claim_tokens(monkeypatch, _TOKEN_A)
    first, second = _key("dup", "a" * 32), _key("dup", "b" * 32)
    meta, state = _doc_meta("dup", "第一版正文")
    ddb_run_store.create_run(meta, state)
    assert ddb_run_store.try_claim_job("dup", "s") is True
    head, claimed = _short_head("dup", first), _claimed_item("dup", _TOKEN_A)
    assert typed(_values(aws, "dup")) == (head, claimed, {first: _doc_jobs("第一版正文")})

    got = outcome(ddb_run_store.create_run, *_doc_meta("dup", "第二版正文", extra_scope=True))
    # 挡下它的是先建的头：条件不成立时带回了那份头，它指向先建的 jobs 对象，不是这一次写下的
    assert (got, got.error.__cause__.response["Item"]["jobs_ref"]) == (
        Raised(RunAlreadyExists, "run dup 已存在，不重新建立"), {"S": f"s3://gherkai-artifacts/{first}"})
    assert typed(_values(aws, "dup")) == (
        head, claimed, {first: _doc_jobs("第一版正文"), second: _doc_jobs("第二版正文", extra_scope=True)})
    assert typed(ddb_run_store.load_run_meta("dup")) == meta


def test_create_run_with_the_same_jobs_object_key_is_stopped_by_the_conditional_put(aws, ddb_run_store, monkeypatch):
    """让第二次建 run 每次都取到与第一次相同的 jobs 对象键（随机段的来源固定住）：jobs 对象的写得到 412，换键再写仍是同一个键，
    试满三个键（ADR 0030 决定六「建 run 是条件写」条定的上限）之后抛 RunAlreadyExists，不再写头与运行态；先前的 jobs 对象、头与
    运行态都不变，也不多出对象。"""
    from botocore.exceptions import ClientError

    _fixed_segments(monkeypatch, _SEGMENT)
    _fixed_claim_tokens(monkeypatch, _TOKEN_A)
    meta, state = _doc_meta("same", "第一版正文")
    ddb_run_store.create_run(meta, state)
    assert ddb_run_store.try_claim_job("same", "s") is True
    recorded = (_short_head("same", _key("same")), _claimed_item("same", _TOKEN_A), {_key("same"): _doc_jobs("第一版正文")})
    assert typed(_values(aws, "same")) == recorded
    puts: list[str] = []
    s3_puts: list[str] = []
    real_put, real_s3_put = ddb_run_store._table.put_item, aws["s3"].put_object
    monkeypatch.setattr(ddb_run_store._table, "put_item", lambda **kw: puts.append(kw["Item"]["item_type"]) or real_put(**kw))
    monkeypatch.setattr(aws["s3"], "put_object", lambda **kw: s3_puts.append(kw["Key"]) or real_s3_put(**kw))

    got = outcome(ddb_run_store.create_run, *_doc_meta("same", "第二版正文", extra_scope=True))
    assert (got, Raised.of(got.error.__cause__), got.error.__cause__.response["Error"]["Code"]) == (
        Raised(RunAlreadyExists, "run same 已存在，不重新建立"),
        Raised(ClientError, "An error occurred (PreconditionFailed) when calling the PutObject operation: "
                            "At least one of the pre-conditions you specified did not hold"),
        "PreconditionFailed")
    assert s3_puts == [_key("same")] * 3
    assert puts == []
    assert typed(_values(aws, "same")) == recorded


def test_create_run_head_put_is_conditional_when_another_writer_lands_after_the_jobs_object(aws, ddb_run_store, monkeypatch):
    """本方写成 jobs 对象之后、写头之前，另一方完整地建了同一个 run 标识（键不同）：头的条件写挡下本方，抛 RunAlreadyExists；头与
    运行态是另一方的，头指向另一方的 jobs 对象，本方的 jobs 对象留在桶里、没有记录指向。另一方用自己的 s3 client，先后靠包住本方
    client 的 put_object 固定。"""
    import boto3

    from gherkai_core.adapters.run_store.ddb import DynamoDBRunStore
    from gherkai_core.adapters.run_store.jobs_object import S3JobsObjects
    from tests.conftest import DEFINITIONS_PREFIX

    other = DynamoDBRunStore(aws["ddb"].Table(aws["table_name"]),
                             jobs_objects=S3JobsObjects(boto3.client("s3", region_name="us-east-1"), aws["bucket"],
                                                        DEFINITIONS_PREFIX))
    # 随机段依次取 a、b：本方的 jobs 对象先取到 a，插进来的另一方取到 b
    _fixed_segments(monkeypatch, "a" * 32, "b" * 32)
    other_meta, other_state = _doc_meta("race", "另一方的正文", extra_scope=True)
    real_put = aws["s3"].put_object
    log: list[str] = []

    def put_object(**kwargs):
        resp = real_put(**kwargs)
        log.append(kwargs["Key"])
        other.create_run(other_meta, other_state)  # 插在本方的 jobs 对象与头之间
        return resp

    monkeypatch.setattr(aws["s3"], "put_object", put_object)
    assert outcome(ddb_run_store.create_run, *_doc_meta("race", "本方的正文")) == Raised(RunAlreadyExists, "run race 已存在，不重新建立")
    monkeypatch.undo()

    mine, theirs = _key("race", "a" * 32), _key("race", "b" * 32)
    assert log == [mine]
    assert typed(_values(aws, "race")) == (
        _short_head("race", theirs), _pending_item("race", ("s", "t")),
        {mine: _doc_jobs("本方的正文"), theirs: _doc_jobs("另一方的正文", extra_scope=True)})
    assert typed(ddb_run_store.load_run_meta("race")) == other_meta


def test_create_run_stopped_at_the_head_when_only_the_head_exists(aws, ddb_run_store, monkeypatch):
    """只有头在（运行态被绕过端口删去）：再建在头的条件写被挡下，抛 RunAlreadyExists；头不变、运行态仍不在，只多出一个没有记录指向
    的 jobs 对象。"""
    _fixed_segments(monkeypatch, "a" * 32, "b" * 32)
    first, second = _key("half", "a" * 32), _key("half", "b" * 32)
    ddb_run_store.create_run(*_doc_meta("half", "正文"))
    ddb_run_store._table.delete_item(Key={"run_id": "half", "item_type": "STATE"})
    assert typed(_values(aws, "half")) == (_short_head("half", first), None, {first: _doc_jobs("正文")})

    assert outcome(ddb_run_store.create_run, *_doc_meta("half", "另一份正文")) == Raised(RunAlreadyExists, "run half 已存在，不重新建立")
    assert typed(_values(aws, "half")) == (_short_head("half", first), None, {first: _doc_jobs("正文"), second: _doc_jobs("另一份正文")})


def test_create_run_state_put_is_conditional_on_its_own(aws, ddb_run_store, monkeypatch):
    """STATE 那一次写自己带「条目不存在」的条件，已有的 STATE 不被覆盖。头不在（被绕过端口删去）而运行态在时，再建写成新的 jobs 对象
    与头，到运行态被已有的 STATE 挡下：头是这一次写成的，按「别的调用要先写成头才写得到 STATE」，挡下它的 STATE 被当作这一次先前写成
    的、按建成返回（这一推断以记录只经端口写入为前提，这里的前提已被绕过端口的删除打破）；STATE 仍是原来的内容（含已有的认领）。建
    run 之前不读，所以走得到这一次写。写成的头与 jobs 对象留在原处、不补偿：头指向这次新写的 jobs 对象，桶里只多出这一个对象。"""
    _fixed_segments(monkeypatch, "a" * 32, "b" * 32)
    _fixed_claim_tokens(monkeypatch, _TOKEN_A)
    first, second = _key("race2", "a" * 32), _key("race2", "b" * 32)
    ddb_run_store.create_run(*_doc_meta("race2", "先到的正文"))
    assert ddb_run_store.try_claim_job("race2", "s") is True
    table = aws["ddb"].Table(aws["table_name"])
    table.delete_item(Key={"run_id": "race2", "item_type": "META"})
    claimed = _claimed_item("race2", _TOKEN_A)
    assert typed(_values(aws, "race2")) == (None, claimed, {first: _doc_jobs("先到的正文")})

    puts: list[str] = []
    real_put = ddb_run_store._table.put_item
    with monkeypatch.context() as mp:
        mp.setattr(ddb_run_store._table, "put_item", lambda **kw: puts.append(kw["Item"]["item_type"]) or real_put(**kw))
        ddb_run_store.create_run(*_doc_meta("race2", "后到的正文", extra_scope=True))
    assert puts == ["META", "STATE"]
    assert typed(_values(aws, "race2")) == (
        _short_head("race2", second), claimed, {first: _doc_jobs("先到的正文"), second: _doc_jobs("后到的正文", extra_scope=True)})


@pytest.mark.parametrize("kind", ["client_error", "timeout"])
@pytest.mark.parametrize("step", ["jobs_object", "META", "STATE"])
def test_create_run_failure_at_a_step_propagates_and_leaves_earlier_writes(aws, ddb_run_store, monkeypatch, step, kind):
    """某一步以条件之外的读写错误失败（拒绝访问、限流一类，或读超时）：不报成 run 已存在；前面各步写下的原样留下、不补偿（ADR 0030
    决定六「建 run 的次序与失败时留下的」）。这里注入的是没有在服务端生效的失败（请求在发出之前就抛出），所以出错的那一步什么都没有
    写下；已生效而响应丢失、重发全部失败的那一支，头那一步可能已写下头、运行态那一步可能已写下运行态，那时的分类同样成立（头即使已
    写下也不使 run 被推进或被查到，运行态那一步本来就按不确定报出）。jobs 对象与头这两步原样抛出那个错误（运行态还没有写，run 确定
    没有建成）：jobs 对象那一步失败，什么都没写下；头那一步失败，只留下一个没有记录指向的 jobs 对象。运行态那一步不论哪种错误都包成
    RunCreationUncertain、原错误在 __cause__（SDK 重发之后最后得到的错误不说明此前的请求没有生效）：头与它指向的 jobs 对象都在，
    没有运行态。"""
    from botocore.exceptions import ClientError, ReadTimeoutError

    from gherkai_core.errors import RunCreationUncertain

    if kind == "timeout":
        boom = ReadTimeoutError(endpoint_url="https://example.invalid/")
    elif step == "jobs_object":
        boom = ClientError({"Error": {"Code": "AccessDenied", "Message": "denied"}}, "PutObject")
    else:
        boom = ClientError({"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "slow down"}}, "PutItem")
    _fixed_segments(monkeypatch, _SEGMENT)
    real_s3_put, real_put = aws["s3"].put_object, ddb_run_store._table.put_item

    def put_object(**kw):
        if step == "jobs_object":
            raise boom
        return real_s3_put(**kw)

    def put_item(**kw):
        if kw["Item"]["item_type"] == step:
            raise boom
        return real_put(**kw)

    with monkeypatch.context() as mp:
        mp.setattr(aws["s3"], "put_object", put_object)
        mp.setattr(ddb_run_store._table, "put_item", put_item)
        got = outcome(ddb_run_store.create_run, *_doc_meta("fail", "正文"))
    if step == "STATE":
        assert (got, got.error.run_id, got.error.__cause__ is boom) == (
            Raised(RunCreationUncertain, "写入 run fail 的运行状态时出错，不确定这个 run 有没有建成"), "fail", True)
    else:
        assert (got, got.error is boom) == (Raised.of(boom), True)

    written = {_key("fail"): _doc_jobs("正文")}
    assert typed(_values(aws, "fail")) == {"jobs_object": (None, None, {}), "META": (None, None, written),
                                           "STATE": (_short_head("fail", _key("fail")), None, written)}[step]


# ---- 被这一次自己先前已写成的结果挡下（ADR 0030 决定六「建 run 是条件写」条）：第一次请求已生效、响应丢失，SDK 重发 ----
def _resend_once_after_success(client, operation: str, *, matches=lambda request_dict: True, times: int = 1,
                               before_resend=None) -> list:
    """让 client 上 matches 为真的 operation 请求前 times 次得到 2xx 时，各被 SDK 立即再发一次（在 needs-retry 事件上要求重发，与第一次
    请求已在服务端生效而响应没有回来时 SDK 的重试相同）；before_resend 给出时，在要求重发之前调用它，把另一方的写固定在第一次写成与
    重发之间。返回 matches 为真的每一次尝试的记录：(尝试序号, HTTP 状态, 错误码)。"""
    log: list = []
    resent: list = []

    def on_attempt(response=None, attempts=None, caught_exception=None, request_dict=None, **kw):
        if response is None or not matches(request_dict):
            return None
        http, parsed = response
        log.append((attempts, http.status_code, parsed.get("Error", {}).get("Code")))
        if len(resent) < times and 200 <= http.status_code < 300:
            resent.append(attempts)
            if before_resend is not None:
                before_resend()
            return 0  # 这一次已写成：不等待，立即重发
        return None

    service = client.meta.service_model.service_id.hyphenize()
    client.meta.events.register_first(f"needs-retry.{service}.{operation}", on_attempt)
    return log


def _item_type_of(request_dict) -> str | None:
    """PutItem 请求正文里条目的 item_type（META 或 STATE）。"""
    return json.loads(request_dict["body"]).get("Item", {}).get("item_type", {}).get("S")


@contextmanager
def _record_operations(aws, ddb_run_store):
    """记下块内表与桶的 client 上发起的每一次调用的操作名（before-call 事件，按调用计、不按重发计）。挂在 client 一层，resource 的
    方法、client 的方法与分页器都经过它，用来断言建 run 只发 PutObject 与 PutItem、一次读也没有。"""
    names: list[str] = []

    def on_call(model=None, **kw):
        names.append(model.name)

    clients = (ddb_run_store._table.meta.client, aws["s3"])
    for client in clients:
        client.meta.events.register("before-call", on_call)
    try:
        yield names
    finally:
        for client in clients:
            client.meta.events.unregister("before-call", on_call)


def test_create_run_rekeys_when_the_resent_jobs_object_put_is_stopped_by_its_own_first_write(aws, ddb_run_store, monkeypatch):
    """jobs 对象的写第一次已写成、SDK 重发被它挡下（412）：不读对象、换一个新键再写，建 run 成功。头指向新键上的对象；先前那个对象
    正文相同、没有记录指向它，留在桶里。读回的运行定义与运行态与写入的相同。"""
    _fixed_segments(monkeypatch, "a" * 32, "b" * 32)
    log = _resend_once_after_success(aws["s3"], "PutObject")
    meta, state = _doc_meta("own-obj", "正文")
    with _record_operations(aws, ddb_run_store) as calls:
        ddb_run_store.create_run(meta, state)

    assert log == [(1, 200, None), (2, 412, "PreconditionFailed"), (1, 200, None)]
    assert calls == ["PutObject", "PutObject", "PutItem", "PutItem"]
    first, second = _key("own-obj", "a" * 32), _key("own-obj", "b" * 32)
    assert typed(_values(aws, "own-obj")) == (
        _short_head("own-obj", second), _pending_item("own-obj"), {first: _doc_jobs("正文"), second: _doc_jobs("正文")})
    assert typed((ddb_run_store.load_run_meta("own-obj"), ddb_run_store.load_run_state("own-obj"))) == (meta, _pending_state("own-obj"))


def test_create_run_tries_three_jobs_object_keys_before_giving_up(aws, ddb_run_store, monkeypatch):
    """前两个键上的写都是第一次已写成、重发被它挡下：至多试三个键（ADR 0030 决定六「建 run 是条件写」条），第三个键写成，建 run
    成功，头指向第三个键上的对象，桶里有这三个对象。上限少于三个时这里抛 RunAlreadyExists。"""
    _fixed_segments(monkeypatch, "a" * 32, "b" * 32, "c" * 32)
    log = _resend_once_after_success(aws["s3"], "PutObject", times=2)
    meta, state = _doc_meta("three", "正文")
    ddb_run_store.create_run(meta, state)

    assert log == [(1, 200, None), (2, 412, "PreconditionFailed"), (1, 200, None), (2, 412, "PreconditionFailed"), (1, 200, None)]
    keys = [_key("three", c * 32) for c in "abc"]
    assert typed(_values(aws, "three")) == (_short_head("three", keys[2]), _pending_item("three"), {k: _doc_jobs("正文") for k in keys})
    assert typed((ddb_run_store.load_run_meta("three"), ddb_run_store.load_run_state("three"))) == (meta, _pending_state("three"))


def test_create_run_takes_a_head_that_points_to_its_own_jobs_object_as_its_own(aws, ddb_run_store, monkeypatch):
    """头的写第一次已写成、SDK 重发被它挡下：条件不成立时带回的头指向这一次写下的 jobs 对象，认定是这一次的头，接着写运行态，建 run
    成功；不另读。读回的运行定义与运行态与写入的相同。"""
    _fixed_segments(monkeypatch, _SEGMENT)
    log = _resend_once_after_success(ddb_run_store._table.meta.client, "PutItem",
                                     matches=lambda rd: _item_type_of(rd) == "META")
    meta, state = _doc_meta("own-head", "正文")
    with _record_operations(aws, ddb_run_store) as calls:
        ddb_run_store.create_run(meta, state)

    assert log == [(1, 200, None), (2, 400, "ConditionalCheckFailedException")]
    assert calls == ["PutObject", "PutItem", "PutItem"]
    assert typed(_values(aws, "own-head")) == (
        _short_head("own-head", _key("own-head")), _pending_item("own-head"), {_key("own-head"): _doc_jobs("正文")})
    assert typed((ddb_run_store.load_run_meta("own-head"), ddb_run_store.load_run_state("own-head"))) == (meta, _pending_state("own-head"))


def test_create_run_returns_when_the_resent_state_put_is_stopped_by_its_own_first_write(aws, ddb_run_store, monkeypatch):
    """运行态的写第一次已写成、SDK 重发被它挡下：头是这一次写成的，挡下它的运行态只可能出自这一次先前的那次写，按建成返回；不读、
    不抛。读回的运行定义与运行态与写入的相同。"""
    _fixed_segments(monkeypatch, _SEGMENT)
    log = _resend_once_after_success(ddb_run_store._table.meta.client, "PutItem",
                                     matches=lambda rd: _item_type_of(rd) == "STATE")
    meta, state = _doc_meta("own-state", "正文")
    with _record_operations(aws, ddb_run_store) as calls:
        ddb_run_store.create_run(meta, state)

    assert log == [(1, 200, None), (2, 400, "ConditionalCheckFailedException")]
    assert calls == ["PutObject", "PutItem", "PutItem"]
    assert typed(_values(aws, "own-state")) == (
        _short_head("own-state", _key("own-state")), _pending_item("own-state"), {_key("own-state"): _doc_jobs("正文")})
    assert typed((ddb_run_store.load_run_meta("own-state"), ddb_run_store.load_run_state("own-state"))) == (
        meta, _pending_state("own-state"))


def test_create_run_returns_when_the_state_was_claimed_between_its_first_write_and_the_resend(aws, ddb_run_store, monkeypatch):
    """产品里的先后：运行态第一次已写成，流随即触发 kicker 认领了一个 job，之后 SDK 的重发才到、被这个运行态挡下。建 run 按建成
    返回、不覆盖：运行态是认领之后的内容（这个 job 为 running、认领计数 1、写入序号 1），头与 jobs 对象完整。"""
    _fixed_segments(monkeypatch, _SEGMENT)
    _fixed_claim_tokens(monkeypatch, _TOKEN_A)
    meta, state = _doc_meta("claimed", "正文")
    claimed: list[bool] = []
    log = _resend_once_after_success(ddb_run_store._table.meta.client, "PutItem",
                                     matches=lambda rd: _item_type_of(rd) == "STATE",
                                     before_resend=lambda: claimed.append(ddb_run_store.try_claim_job("claimed", "s")))
    ddb_run_store.create_run(meta, state)

    assert claimed == [True]
    assert log == [(1, 200, None), (2, 400, "ConditionalCheckFailedException")]
    assert typed(_values(aws, "claimed")) == (
        _short_head("claimed", _key("claimed")), _claimed_item("claimed", _TOKEN_A), {_key("claimed"): _doc_jobs("正文")})
    assert typed(ddb_run_store.load_run_state("claimed")) == RunState(
        run_id="claimed", status=Status.RUNNING,
        jobs={"s": JobState(scope_id="s", status=Status.RUNNING, session_id=None, claimed_at=None, result_id=None, message=None)},
        started_at="t", ended_at=None, high_water_mark=None, message=None, claim_count=1)
    assert typed(ddb_run_store.load_run_meta("claimed")) == meta


def test_create_run_reports_an_existing_run_when_the_stopped_head_put_brings_no_item_back(aws, ddb_run_store, monkeypatch):
    """头的条件写被挡下而错误里没有带回条目：认不出是不是这一次的头，按 run 已存在报出（抛 RunAlreadyExists），不再写运行态。"""
    _fixed_segments(monkeypatch, _SEGMENT)
    table = ddb_run_store._table
    ccf = table.meta.client.exceptions.ConditionalCheckFailedException
    puts: list[str] = []
    real_put = table.put_item

    def put_item(**kw):
        puts.append(kw["Item"]["item_type"])
        if kw["Item"]["item_type"] == "META":
            raise ccf({"Error": {"Code": "ConditionalCheckFailedException", "Message": "The conditional request failed"}},
                      "PutItem")
        return real_put(**kw)

    monkeypatch.setattr(table, "put_item", put_item)
    got = outcome(ddb_run_store.create_run, *_doc_meta("no-item", "正文"))
    monkeypatch.undo()
    assert (got, Raised.of(got.error.__cause__), puts) == (
        Raised(RunAlreadyExists, "run no-item 已存在，不重新建立"),
        Raised(ccf, "An error occurred (ConditionalCheckFailedException) when calling the PutItem operation: The conditional request failed"),
        ["META"])
    # 只留下先写的 jobs 对象
    assert typed(_values(aws, "no-item")) == (None, None, {_key("no-item"): _doc_jobs("正文")})


def test_create_run_writes_claim_count_zero_on_the_state_item(aws, ddb_run_store):
    """STATE item 写下认领计数 0（写端恒写，数值属性）。"""
    meta, state = _doc_meta("cc", "正文")
    ddb_run_store.create_run(meta, state)
    item = aws["ddb"].Table(aws["table_name"]).get_item(Key={"run_id": "cc", "item_type": "STATE"}, ConsistentRead=True)["Item"]
    assert typed(item) == _pending_item("cc")


# ---- 认领被这一次自己先前已生效的那次写挡下（ADR 0034 机制三「run 级状态只进不退」条④的「代价」一项）----
# 认领的那次写在这个 job 的条目里写下这次随机生成的认领标记；条件不成立时，随错误带回的条目里这个 job 是 running、认领标记等于这次
# 写下的，才认作被自己挡下。认领时刻与 SDK 报告的重发次数都不参与判断。条目一律读原始 STATE，不经 JobState。
_MINE = "2026-07-01T00:01:00.123456+00:00"
_THEIRS = "2026-07-01T00:01:00.654321+00:00"
_CCF = "ConditionalCheckFailedException"


def _is_claim(request_dict) -> bool:
    """UpdateItem 请求是不是认领（认领的更新表达式里有认领计数的占位名）。"""
    return json.loads(request_dict["body"]).get("ExpressionAttributeNames", {}).get("#cc") == "claim_count"


def _other_claimant(aws):
    """另一个写入方：另起一个 client 的 DynamoDBRunStore，挂在被测 store 的 client 上的钩子不经过它。"""
    import boto3
    from gherkai_core.adapters.run_store.ddb import DynamoDBRunStore

    return DynamoDBRunStore(boto3.resource("dynamodb", region_name="us-east-1").Table(aws["table_name"]))


def _raw_state(store, run_id: str) -> dict:
    """经 store 自己的表对象强一致读回原始 STATE。在被测 client 的钩子里读时传另一个写入方，读取不经过被测 client。"""
    return store._table.get_item(Key={"run_id": run_id, "item_type": "STATE"}, ConsistentRead=True)["Item"]


def _set_entry_attr(store, run_id: str, scope_id: str, attr: str, value) -> None:
    """直接在 jobs Map 的一个条目里写一个属性：别的写方写下、本版本不认识的属性只能这样造。"""
    store._table.update_item(Key={"run_id": run_id, "item_type": "STATE"}, UpdateExpression="SET jobs.#sid.#a = :v",
                             ExpressionAttributeNames={"#sid": scope_id, "#a": attr}, ExpressionAttributeValues={":v": value})


def _record_claim_answers(client) -> list:
    """记下 client 上每次认领最后交给调用方的答复：(错误码, 响应元数据里的 RetryAttempts)。after-call 事件在 SDK 的重发结束之后、
    抛出错误之前触发，这里看到的就是 adapter 收到的那一份。"""
    answers: list = []

    def after_call(parsed=None, model=None, **kw):
        answers.append((parsed.get("Error", {}).get("Code"), parsed.get("ResponseMetadata", {}).get("RetryAttempts")))

    client.meta.events.register("after-call.dynamodb.UpdateItem", after_call)
    return answers


def _lose_before_reaching_the_table(client, *, before_loss) -> None:
    """client 上第一次认领的请求没有发到表就报成读超时（请求没有生效），报之前调用 before_loss，把另一方的写固定在这次请求与 SDK 的
    重发之间。SDK 按可重试的错误重发。"""
    lost: list = []

    def before_send(request=None, **kw):
        from botocore.exceptions import ReadTimeoutError

        if lost or not _is_claim({"body": request.body}):
            return None
        lost.append(True)
        before_loss()
        raise ReadTimeoutError(endpoint_url=request.url)

    client.meta.events.register_first("before-send.dynamodb.UpdateItem", before_send)


def _two_pending_jobs_run(ddb_run_store, run_id: str) -> None:
    """建一个两 job（s、t）都 pending 的 run。"""
    ddb_run_store.create_run(*_doc_meta(run_id, "正文", extra_scope=True))


def _two_job_item(run_id: str, s: dict, t: dict, *, claim_count: int, write_seq: int, **run) -> dict:
    """`_two_pending_jobs_run(run_id)` 建的 run 经若干次写之后的 STATE 条目：s 与 t 的条目、认领计数与写入序号；run 级状态缺省为执行中，
    run 给出别的顶层属性（结束之后的状态、状态分组、结束时刻与说明，或 HWM）。"""
    return {**_pending_item(run_id, ("s", "t")), "status": "running", "claim_count": Decimal(claim_count),
            "write_seq": Decimal(write_seq), "jobs": {"s": s, "t": t}, **run}


def test_each_claim_writes_its_own_claim_token(ddb_run_store):
    """认领在这个 job 的条目里写下认领标记：16 个十六进制字符（64 位），每次认领各自随机生成，两个 job 的标记不同；它不是模型键，读回的
    JobState 里没有它。"""
    _two_pending_jobs_run(ddb_run_store, "tokens")
    for sid in ("s", "t"):
        assert ddb_run_store.try_claim_job("tokens", sid, claimed_at=_MINE) is True

    raw = _raw_state(ddb_run_store, "tokens")
    # 认领标记出自生产的随机源，这条用例核的就是它，固定不了，按形态比；两个 job 的标记不同
    token = matching_text(r"[0-9a-f]{16}")
    assert typed(raw) == _two_job_item("tokens", {"status": "running", "claimed_at": _MINE, "claim_token": token},
                                       {"status": "running", "claimed_at": _MINE, "claim_token": token}, claim_count=2, write_seq=2)
    assert raw["jobs"]["s"]["claim_token"] != raw["jobs"]["t"]["claim_token"]
    claimed = {sid: JobState(scope_id=sid, status=Status.RUNNING, session_id=None, claimed_at=_MINE, result_id=None, message=None)
               for sid in ("s", "t")}
    assert typed(ddb_run_store.load_run_state("tokens")) == RunState(
        run_id="tokens", status=Status.RUNNING, jobs=claimed, started_at="t", ended_at=None, high_water_mark=None, message=None,
        claim_count=2)


@pytest.mark.parametrize("claimed_at", [_MINE, None], ids=["with-claim-time", "without-claim-time"])
def test_a_claim_stopped_by_its_own_first_write_is_taken_as_claimed(aws, ddb_run_store, monkeypatch, claimed_at):
    """认领的条件写第一次已写成、SDK 重发被它挡下：带回的条目里这个 job 是 running、认领标记等于这次写下的，认作认领成功、返回 True；
    不给认领时刻的认领同样认得出。认领计数与写入序号只由第一次写加一，条目里是第一次写下的标记。"""
    _fixed_claim_tokens(monkeypatch, _TOKEN_A)
    client = ddb_run_store._table.meta.client
    _two_pending_jobs_run(ddb_run_store, "own-claim")
    other = _other_claimant(aws)
    written: list[dict] = []
    log = _resend_once_after_success(client, "UpdateItem", matches=_is_claim, before_resend=lambda: written.append(
        _raw_state(other, "own-claim")["jobs"]["s"]))

    assert ddb_run_store.try_claim_job("own-claim", "s", claimed_at=claimed_at) is True

    assert log == [(1, 200, None), (2, 400, _CCF)]
    entry = {"status": "running", "claim_token": _TOKEN_A, **({"claimed_at": claimed_at} if claimed_at else {})}
    assert typed((written, _raw_state(ddb_run_store, "own-claim"))) == (
        [entry], _two_job_item("own-claim", entry, {"status": "pending"}, claim_count=1, write_seq=1))


@pytest.mark.parametrize("metadata", [None, {}, {"RetryAttempts": 0}], ids=["no-metadata", "no-retry-attempts", "zero"])
def test_a_claim_stopped_by_its_own_write_is_taken_whatever_the_resend_count(ddb_run_store, monkeypatch, metadata):
    """条件不成立的错误里没有响应元数据、没有重发次数、或重发次数为 0：带回的条目里这个 job 是 running、认领标记等于这次写下的，照样
    认作认领成功，判断只看带回的条目。先照常写成这次认领，再抛出带回写成之后条目的错误。认领计数与写入序号只加一。"""
    from boto3.dynamodb.types import TypeSerializer

    _fixed_claim_tokens(monkeypatch, _TOKEN_A)
    _two_pending_jobs_run(ddb_run_store, "no-count")
    table = ddb_run_store._table
    ccf = table.meta.client.exceptions.ConditionalCheckFailedException
    real_update = table.update_item

    def update_item(**kw):
        real_update(**kw)
        item = table.get_item(Key={"run_id": "no-count", "item_type": "STATE"}, ConsistentRead=True)["Item"]
        response = {"Error": {"Code": _CCF, "Message": "The conditional request failed"},
                    "Item": TypeSerializer().serialize(item)["M"]}
        if metadata is not None:
            response["ResponseMetadata"] = metadata
        raise ccf(response, "UpdateItem")

    monkeypatch.setattr(table, "update_item", update_item)
    assert ddb_run_store.try_claim_job("no-count", "s", claimed_at=_MINE) is True
    monkeypatch.undo()
    assert typed(_raw_state(ddb_run_store, "no-count")) == _two_job_item(
        "no-count", {"status": "running", "claimed_at": _MINE, "claim_token": _TOKEN_A}, {"status": "pending"}, claim_count=1, write_seq=1)
    assert typed(ddb_run_store.load_run_state("no-count")) == RunState(
        run_id="no-count", status=Status.RUNNING,
        jobs={"s": JobState(scope_id="s", status=Status.RUNNING, session_id=None, claimed_at=_MINE, result_id=None, message=None),
              "t": JobState(scope_id="t", status=Status.PENDING, session_id=None, claimed_at=None, result_id=None, message=None)},
        started_at="t", ended_at=None, high_water_mark=None, message=None, claim_count=1)


@pytest.mark.parametrize("theirs", [_THEIRS, _MINE], ids=["other-time", "same-time"])
def test_a_claim_stopped_by_another_claimant_without_a_resend_is_not_taken(aws, ddb_run_store, monkeypatch, theirs):
    """别的认领方抢先、这次请求没有重发：带回的认领标记是对方的，返回 False，认领时刻恰好与这次的相同也一样。"""
    _fixed_claim_tokens(monkeypatch, _TOKEN_A, _TOKEN_B)  # 对方先认领，取到 a
    _two_pending_jobs_run(ddb_run_store, "other-first")
    assert _other_claimant(aws).try_claim_job("other-first", "s", claimed_at=theirs) is True
    by_them = _two_job_item("other-first", {"status": "running", "claimed_at": theirs, "claim_token": _TOKEN_A}, {"status": "pending"},
                            claim_count=1, write_seq=1)
    assert typed(_raw_state(ddb_run_store, "other-first")) == by_them

    assert ddb_run_store.try_claim_job("other-first", "s", claimed_at=_MINE) is False

    assert typed(_raw_state(ddb_run_store, "other-first")) == by_them


@pytest.mark.parametrize("theirs", [_MINE, _THEIRS], ids=["same-time", "other-time"])
def test_a_resent_claim_stopped_by_another_claimant_is_not_taken(aws, ddb_run_store, monkeypatch, theirs):
    """两方认领同一个 job：这一方的第一次请求没有发到表、报成读超时，其间另一方认领写成，SDK 的重发被它挡下。SDK 报告这次重发过，两方
    用同一个认领时刻（同一微秒）时带回的认领时刻也与这次的相同，而认领标记是对方的：返回 False，两方里只有对方返回 True；认领计数与写入
    序号各只由对方那一次加一，条目里是对方的标记。"""
    _fixed_claim_tokens(monkeypatch, _TOKEN_A, _TOKEN_B)  # 这一方先生成认领标记 a，其间对方取到 b
    client = ddb_run_store._table.meta.client
    _two_pending_jobs_run(ddb_run_store, "resent-lost")
    other = _other_claimant(aws)
    theirs_seen: list = []

    def other_claims():
        theirs_seen.append(other.try_claim_job("resent-lost", "s", claimed_at=theirs))
        theirs_seen.append(_raw_state(other, "resent-lost")["jobs"]["s"])

    _lose_before_reaching_the_table(client, before_loss=other_claims)
    answers = _record_claim_answers(client)

    assert ddb_run_store.try_claim_job("resent-lost", "s", claimed_at=_MINE) is False

    assert answers == [(_CCF, 1)]  # 前提：SDK 报告这次请求重发过
    by_them = {"status": "running", "claimed_at": theirs, "claim_token": _TOKEN_B}
    assert typed((theirs_seen, _raw_state(ddb_run_store, "resent-lost"))) == (
        [True, by_them], _two_job_item("resent-lost", by_them, {"status": "pending"}, claim_count=1, write_seq=1))


@pytest.mark.parametrize("change", ["job-ended", "run-ended"])
def test_a_resent_claim_whose_job_or_run_ended_in_between_is_not_taken(aws, ddb_run_store, monkeypatch, change):
    """这次认领第一次已写成，SDK 重发之前这个 job 被记下终态，或 run 被处置结束：这两种写把这个 job 写成别的状态，同时去掉它的认领标记。
    重发被挡下，带回的条目里这个 job 已不是 running，返回 False，不起 task。"""
    _fixed_claim_tokens(monkeypatch, _TOKEN_A)
    client = ddb_run_store._table.meta.client
    _two_pending_jobs_run(ddb_run_store, "ended-between")
    other = _other_claimant(aws)

    def end_it():
        # 前提：第一次写已写下认领标记
        assert typed(_raw_state(other, "ended-between")["jobs"]["s"]) == {"status": "running", "claimed_at": _MINE, "claim_token": _TOKEN_A}
        if change == "job-ended":
            assert other.commit_job_states("ended-between", [JobState("s", Status.PASSED)], ended_at="never") is CommitOutcome.OPEN
        else:
            assert other.end_run("ended-between", RUN_ENDINGS["settle-advancer-exited"], ended_at="2026-07-01T00:02:00Z")

    log = _resend_once_after_success(client, "UpdateItem", matches=_is_claim, before_resend=end_it)

    assert ddb_run_store.try_claim_job("ended-between", "s", claimed_at=_MINE) is False

    assert log == [(1, 200, None), (2, 400, _CCF)]
    if change == "job-ended":
        expected = _two_job_item("ended-between", {"status": "passed", "claimed_at": _MINE}, {"status": "pending"}, claim_count=1,
                                 write_seq=2)
    else:
        expected = _two_job_item(
            "ended-between", {"status": "aborted", "claimed_at": _MINE, "message": f"{_EXITED}，job 没有结果（已记为已结束）"},
            {"status": "skipped", "message": f"{_EXITED}，job 没有启动（已记为已结束）"}, claim_count=1, write_seq=2, status="aborted",
            status_group="aborted", ended_at="2026-07-01T00:02:00Z", message=f"{_EXITED}（已记为已结束）")
    assert typed(_raw_state(ddb_run_store, "ended-between")) == expected


def test_a_resent_claim_whose_run_was_ended_as_error_in_between_is_not_taken(aws, ddb_run_store, monkeypatch):
    """这次认领第一次已写成，SDK 重发之前 run 由结束写的 error 变体结束：它原样复制读到的条目，这个 job 记 error，条目里还留着这次写下的
    认领标记与别的写方写下的不认识的属性。重发被挡下，带回的标记等于这次写下的，而这个 job 已不是 running：返回 False，不起 task。只比较
    标记、不看状态的判断会在这里把它认作认领成功。"""
    _fixed_claim_tokens(monkeypatch, _TOKEN_A)
    client = ddb_run_store._table.meta.client
    _two_pending_jobs_run(ddb_run_store, "error-between")
    other = _other_claimant(aws)

    def end_as_error():
        _set_entry_attr(other, "error-between", "s", "future_note", "kept")
        assert other.end_run_as_error("error-between", "原因", ended_at="2026-07-01T00:02:00Z") is True

    log = _resend_once_after_success(client, "UpdateItem", matches=_is_claim, before_resend=end_as_error)

    assert ddb_run_store.try_claim_job("error-between", "s", claimed_at=_MINE) is False

    assert log == [(1, 200, None), (2, 400, _CCF)]
    assert typed(_raw_state(ddb_run_store, "error-between")) == _two_job_item(
        "error-between", {"status": "error", "message": "原因", "claimed_at": _MINE, "claim_token": _TOKEN_A, "future_note": "kept"},
        {"status": "error", "message": "原因"}, claim_count=1, write_seq=2, status="error", status_group="error",
        ended_at="2026-07-01T00:02:00Z", message="原因")


def test_the_claim_token_outlives_writes_that_keep_the_job_running(aws, ddb_run_store, monkeypatch):
    """s 与 t 都已认领：这一方认领 s 的第一次已写成，SDK 重发之前另一方依次投影写下 s 的会话、执行中的写再写一次 s、记下 t 的终态。前两种
    写不提及认领标记，s 的标记原样在；终态写把 t 写成别的状态，去掉 t 的标记，s 仍为 running、标记并回。之后迟到的重发被挡下，带回的条目
    里 s 是 running、标记是这次写下的，认作认领成功；认领计数为 2。"""
    mine, theirs = _TOKEN_B, _TOKEN_A
    _fixed_claim_tokens(monkeypatch, theirs, mine)  # 另一方先认领 t
    client = ddb_run_store._table.meta.client
    _two_pending_jobs_run(ddb_run_store, "outlive")
    other = _other_claimant(aws)
    assert other.try_claim_job("outlive", "t", claimed_at=_THEIRS) is True
    seen: dict = {}

    def write_in_between():
        seen["claimed"] = _raw_state(other, "outlive")["jobs"]
        projected = RunState(run_id="outlive", status=Status.RUNNING, high_water_mark=1, jobs={
            "s": JobState("s", Status.RUNNING, session_id="sess-1"), "t": JobState("t", Status.RUNNING)})
        assert other.project_state("outlive", projected) is True
        seen["project_state"] = _raw_state(other, "outlive")["jobs"]["s"]
        assert other.update_job_state("outlive", JobState("s", Status.RUNNING, session_id="sess-2", claimed_at=_MINE)) is True
        seen["update_job_state"] = _raw_state(other, "outlive")["jobs"]["s"]
        assert other.commit_job_states("outlive", [JobState("t", Status.PASSED)], ended_at="never") is CommitOutcome.OPEN
        seen["commit_job_states"] = _raw_state(other, "outlive")["jobs"]

    log = _resend_once_after_success(client, "UpdateItem", matches=_is_claim, before_resend=write_in_between)

    assert ddb_run_store.try_claim_job("outlive", "s", claimed_at=_MINE) is True

    assert log == [(1, 200, None), (2, 400, _CCF)]
    s_last = {"status": "running", "claimed_at": _MINE, "session_id": "sess-2", "claim_token": mine}
    t_done = {"status": "passed", "claimed_at": _THEIRS}
    assert typed(seen) == {
        "claimed": {"s": {"status": "running", "claimed_at": _MINE, "claim_token": mine},
                    "t": {"status": "running", "claimed_at": _THEIRS, "claim_token": theirs}},
        "project_state": {"status": "running", "claimed_at": _MINE, "session_id": "sess-1", "claim_token": mine},
        "update_job_state": s_last, "commit_job_states": {"s": s_last, "t": t_done}}
    assert typed(_raw_state(ddb_run_store, "outlive")) == _two_job_item("outlive", s_last, t_done, claim_count=2, write_seq=5,
                                                                         high_water_mark=Decimal(1))


def test_end_run_drops_the_claim_token_of_the_jobs_it_ends_and_keeps_unknown_attributes(ddb_run_store, monkeypatch):
    """处置的结束写把执行中的 s 记为 aborted、没有启动的 t 记 skipped：s 的认领标记随之去掉，条目里本版本不认识的属性原样在。"""
    _fixed_claim_tokens(monkeypatch, _TOKEN_A)
    _two_pending_jobs_run(ddb_run_store, "end-drops")
    assert ddb_run_store.try_claim_job("end-drops", "s", claimed_at=_MINE) is True
    _set_entry_attr(ddb_run_store, "end-drops", "s", "future_note", "kept")
    # 前提：执行中的 s 带认领标记
    assert typed(_raw_state(ddb_run_store, "end-drops")["jobs"]["s"]) == {
        "status": "running", "claimed_at": _MINE, "claim_token": _TOKEN_A, "future_note": "kept"}

    assert ddb_run_store.end_run("end-drops", RUN_ENDINGS["settle-advancer-exited"], ended_at="2026-07-01T00:02:00Z") is True

    assert typed(_raw_state(ddb_run_store, "end-drops")) == _two_job_item(
        "end-drops",
        {"status": "aborted", "message": f"{_EXITED}，job 没有结果（已记为已结束）", "claimed_at": _MINE, "future_note": "kept"},
        {"status": "skipped", "message": f"{_EXITED}，job 没有启动（已记为已结束）"}, claim_count=1, write_seq=2, status="aborted",
        status_group="aborted", ended_at="2026-07-01T00:02:00Z", message=f"{_EXITED}（已记为已结束）")


# ---- 点名的标识（ADR 0030 决定三「点名」条）：jobs Map 条目里的键，与重读再算时的沿用 ----
def test_job_entries_carry_result_id_only_when_named(aws, ddb_run_store):
    """STATE 的 jobs Map 里，被点名的 job 的条目带 `result_id`，没被点名的（未结束、由结束写结束）省键；读回与写下的标识相同。读原始
    STATE，不经 load_run_state。"""
    meta = _sample_run("rid-run").run_meta
    sid0, sid1 = (j.scope_id for j in meta.jobs)
    ddb_run_store.create_run(meta, _initial_state("rid-run", [sid0, sid1]))
    assert ddb_run_store.try_claim_job("rid-run", sid0, claimed_at="2026-07-01T00:01:00Z") is True
    assert ddb_run_store.commit_job_states("rid-run", [JobState(sid0, Status.PASSED, result_id="0123456789abcdef")],
                                           ended_at="never") is CommitOutcome.OPEN
    assert ddb_run_store.end_run("rid-run", RUN_ENDINGS["deadline"], ended_at="2026-07-01T00:05:00Z") is True

    run_message, skipped = "已超过允许运行的时间", "这个 run 已超过允许运行的时间，job 没有启动"
    assert typed(_state_item(ddb_run_store, "rid-run")) == {
        "run_id": "rid-run", "item_type": "STATE", "status": "aborted", "status_group": "aborted", "started_at": "2026-07-01T00:00:00Z",
        "ended_at": "2026-07-01T00:05:00Z", "message": run_message, "claim_count": Decimal(1), "write_seq": Decimal(3),
        "jobs": {sid0: {"status": "passed", "claimed_at": "2026-07-01T00:01:00Z", "result_id": "0123456789abcdef"},
                 sid1: {"status": "skipped", "message": skipped}}}
    assert typed(ddb_run_store.load_run_state("rid-run")) == RunState(
        run_id="rid-run", status=Status.ABORTED,
        jobs={sid0: JobState(scope_id=sid0, status=Status.PASSED, session_id=None, claimed_at="2026-07-01T00:01:00Z",
                             result_id="0123456789abcdef", message=None),
              sid1: JobState(scope_id=sid1, status=Status.SKIPPED, session_id=None, claimed_at=None, result_id=None, message=skipped)},
        started_at="2026-07-01T00:00:00Z", ended_at="2026-07-01T00:05:00Z", high_water_mark=None, message=run_message, claim_count=1)


def test_commit_rejected_by_the_write_seq_names_the_same_id_after_rereading(aws, jobs_objects, monkeypatch):
    """终态写读到 STATE 之后、发出写之前，另一个写入方认领了 b：整体替换被写入序号的条件挡下，重读再算之后写成，a 点名的仍是调用方给出
    的那个标识（重读再算用的是同一组 JobState，不另生成标识），b 的认领也留下。先后靠包住被测表对象的 update_item 固定。"""
    from gherkai_core.adapters.run_store.ddb import DynamoDBRunStore

    table = aws["ddb"].Table(aws["table_name"])
    store, other = DynamoDBRunStore(table, jobs_objects=jobs_objects), DynamoDBRunStore(aws["ddb"].Table(aws["table_name"]))
    meta = _sample_run("seq-run").run_meta
    sid_a, sid_b = (j.scope_id for j in meta.jobs)
    store.create_run(meta, _initial_state("seq-run", [sid_a, sid_b]))
    assert store.try_claim_job("seq-run", sid_a, claimed_at="2026-07-01T00:01:00Z") is True

    ccf = table.meta.client.exceptions.ConditionalCheckFailedException
    real_update = table.update_item
    log: list[str] = []

    def update_item(**kwargs):
        if not log:
            assert other.try_claim_job("seq-run", sid_b, claimed_at="2026-07-01T00:02:00Z") is True  # 插在读与写之间
            log.append("other")
        try:
            resp = real_update(**kwargs)
        except ccf:
            log.append("write-rejected")
            raise
        log.append("write-ok")
        return resp

    monkeypatch.setattr(table, "update_item", update_item)
    given = JobState(sid_a, Status.PASSED, session_id="sess-a", result_id="00000000000000a1")
    assert store.commit_job_states("seq-run", [given], ended_at="never") is CommitOutcome.OPEN

    assert log == ["other", "write-rejected", "write-ok"]
    assert typed(store.load_run_state("seq-run")) == RunState(
        run_id="seq-run", status=Status.RUNNING,
        jobs={sid_a: JobState(scope_id=sid_a, status=Status.PASSED, session_id="sess-a", claimed_at="2026-07-01T00:01:00Z",
                              result_id="00000000000000a1", message=None),
              sid_b: JobState(scope_id=sid_b, status=Status.RUNNING, session_id=None, claimed_at="2026-07-01T00:02:00Z", result_id=None,
                              message=None)},
        started_at="2026-07-01T00:00:00Z", ended_at=None, high_water_mark=None, message=None, claim_count=2)
