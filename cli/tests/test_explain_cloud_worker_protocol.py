"""云端 `explain` 在从事件流补取之前比 worker 协议版本（ADR 0042 决策七「explain 的用法」，ADR 0037 决策 7「各入口比什么」表 explain
补取一行、「说明的要点」表「explain 不补取事件时的原因」一行）：运行定义记下的号与本机的不同时不查询 events 表，要补取的各 job 的
补取提示是前半句接协议版本那一句；号相同时照常按事件保留期筛、再读。本机后端的同一组情形在 test_main.py。

证据边界：runs 表、产物桶与参数存储取 `test_settle_cloud` 的 `cloud` 夹具（moto 的内存实现、可调的墙钟），另在同一个 moto 里建 events
表。建 run、认领、执行中的写、结束写、存判定明细都经生产的运行存储与判定存储，运行定义里的协议版本与写出版本由生产代码写下、由 explain
经生产代码读回；events 表的条目按 worker 写的原始形态写入（pk、seq、body、expires_at）。explain 发出的请求在 botocore 一层整份比对：
有没有查询 events 表、有没有任何写，都由这一份序列判定。
"""
from __future__ import annotations

import json
from datetime import timedelta

import pytest

from gherkai_core.model import JobResult, JobState, RunMeta, SessionRecord, Status
from gherkai_core.persist import initial_run_state
from gherkai_core.run_status import RUN_ENDINGS, CommitOutcome
from gherkai_core.serialize import instant_to_iso
from gherkai_runtime import compose

from _exits import AwsRequest, Tree, aws_requests, cli_exit, json_doc, parse_output
from test_main import (_ONE_STEP_DONE, _SESSION_ARN, _SESSION_CONSOLE, _device_closed, _device_explain_job, _device_opened,
                       _first_step_recovered_scenarios_json, _save_detail, _typed, _unrecorded_scenario_nodes,
                       _unrecorded_scenarios_json)
from test_settle_cloud import BUCKET, CLOUD, NOW, TABLE, cloud  # noqa: F401 —— cloud 是夹具

_RUN = "20300101T000007Z-7a7a7a"
_EVENTS_TABLE = "gherkai-events"  # 默认前缀推出的 events 表名
_ENDED_PAST_DEADLINE = "这个 run 已超过允许运行的时间，job 没有结果（已记为已结束）"
_CHECK = "无法据事件流确认这个 job 是否开启过远程访问会话、会话是否已经停止，需要时请在设备控制台核对"


def _events_table():
    """在夹具的 moto 里建 events 表（键结构同部署：pk 为 `run_id#scope_id`，seq 为数值），返回低层 client。"""
    import boto3

    client = boto3.client("dynamodb", region_name="us-east-1")
    client.create_table(TableName=_EVENTS_TABLE,
                        KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "seq", "KeyType": "RANGE"}],
                        AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"},
                                              {"AttributeName": "seq", "AttributeType": "N"}],
                        BillingMode="PAY_PER_REQUEST")
    return client


def _write_events(client, scope_id: str, lines: list[dict]) -> None:
    """按 worker 写的原始形态把这个 scope 的事件行依次写进 events 表：seq 从 1 起；写入时刻从现在之前半小时起每条加一秒，expires_at 是
    写入时刻加保留期。"""
    from gherkai_core.adapters.event_log.ddb import EVENTS_TTL_S

    first = int(NOW.timestamp()) - 1800
    for i, line in enumerate(lines, start=1):
        client.put_item(TableName=_EVENTS_TABLE, Item={
            "pk": {"S": f"{_RUN}#{scope_id}"}, "seq": {"N": str(i)},
            "body": {"S": json.dumps({"scopeId": scope_id, **line}, ensure_ascii=False)},
            "expires_at": {"N": str(first + i + EVENTS_TTL_S)}})


def _three_device_jobs_ended_while_running(cloud, *, recorded: int, written: "str | None" = None) -> str:
    """云端 run 里三个设备 job i、e、u 都已认领、执行中（会话标识为远程访问会话的 ARN），由后端到期结束：结束写把它们记为 aborted、没有
    判定明细。现在（夹具的墙钟）恰等于 e 的认领时刻加 7 天；i 认领于一小时之前，在保留期之内；u 的认领时刻是 not-a-time。运行定义记下的
    worker 协议版本是 recorded、写出版本是 written。events 表里三者都有远程访问会话的开启与关闭（observedS 300.5）和 :12 第 0 步的
    step_done。返回 jobs 对象在产物桶里的键（建 run 时生成）。"""
    claimed = {"i": instant_to_iso(NOW - timedelta(hours=1)), "e": instant_to_iso(NOW - timedelta(days=7)), "u": "not-a-time"}
    meta = RunMeta(run_id=_RUN, created_at=instant_to_iso(NOW - timedelta(days=7, minutes=1)),
                   jobs=tuple(_device_explain_job(sid) for sid in claimed), deadline_at=instant_to_iso(NOW - timedelta(days=6)),
                   worker_protocol_version=recorded, cli_version=written)
    cloud.writer.create_run(meta, initial_run_state(meta, started_at=meta.created_at))
    for sid, at in claimed.items():
        assert cloud.writer.try_claim_job(_RUN, sid, claimed_at=at) is True
        assert cloud.writer.update_job_state(_RUN, JobState(sid, Status.RUNNING, session_id=_SESSION_ARN, claimed_at=at)) is True
    assert cloud.writer.end_run(_RUN, RUN_ENDINGS["settle-past-deadline"], ended_at=instant_to_iso(NOW)) is True
    events = _events_table()
    for sid in claimed:
        _write_events(events, sid, [_device_opened(), *_ONE_STEP_DONE, _device_closed(300.5)])
    return cloud.jobs_key(_RUN)


def _reads_of_the_run(jobs_key: str, *more: AwsRequest) -> list[AwsRequest]:
    """explain 读这个 run 的请求序列：先读一次后端的数据版本，再读 META 的头（三项投影）、整个 META、jobs 对象与 STATE，之后接 more。"""
    return [AwsRequest("ssm", "GetParameter", {"Name": "/gherkai-backend/data-versions"}),
            AwsRequest("dynamodb", "GetItem", {
                "TableName": TABLE, "Key": {"run_id": _RUN, "item_type": "META"}, "ConsistentRead": True,
                "ProjectionExpression": "#sv, #cv, #dl",
                "ExpressionAttributeNames": {"#sv": "schema_version", "#cv": "cli_version", "#dl": "deadline_at"}}),
            AwsRequest("dynamodb", "GetItem", {"TableName": TABLE, "Key": {"run_id": _RUN, "item_type": "META"}, "ConsistentRead": True}),
            AwsRequest("s3", "GetObject", {"Bucket": BUCKET, "Key": jobs_key}),
            AwsRequest("dynamodb", "GetItem", {"TableName": TABLE, "Key": {"run_id": _RUN, "item_type": "STATE"}, "ConsistentRead": True}),
            *more]


def _events_query(scope_id: str) -> AwsRequest:
    return AwsRequest("dynamodb", "Query", {
        "TableName": _EVENTS_TABLE, "KeyConditionExpression": "#pk = :pk", "ExpressionAttributeNames": {"#pk": "pk"},
        "ExpressionAttributeValues": {":pk": {"S": f"{_RUN}#{scope_id}"}}, "ScanIndexForward": True, "ConsistentRead": True})


def _not_recovered_scope(sid: str, hint: str) -> dict:
    """三个设备 job 之一没有补取时在 explain --json 里的整个 scope：step 都没有记录，会话为空，来源与两个计量键为 null。"""
    return {"scope_id": sid, "engine": "midscene", "status": "aborted", "error_type": None, "message": _ENDED_PAST_DEADLINE,
            "session_id": _SESSION_ARN, "report_refs": [], "aborted_hint": hint, "has_step_records": False, "recovered_steps": 0,
            "sessions": [], "device_observed_s": None, "device_observed_missing": None, "sessions_source": None,
            "console_url": _SESSION_CONSOLE, "scenarios": _unrecorded_scenarios_json()}


def _not_recovered_nodes(sid: str, hint: str) -> list[tuple[int, str]]:
    """同上在文本形态的树里：scope 节点与其下的各节点。"""
    return [(1, f"scope {sid}  engine=midscene  status=aborted  session={_SESSION_ARN}"),
            (2, f"console_url: {_SESSION_CONSOLE}"),
            (2, "device_observed_s: null  device_observed_missing: null"),
            (2, f"判定：aborted  ({_ENDED_PAST_DEADLINE})"),
            (2, "诊断细节见 worker 日志"),
            (2, hint),
            *_unrecorded_scenario_nodes(2)]


@pytest.mark.parametrize("recorded, written", [(3, None), (1, None), (1, "9.9.0")],
                         ids=["higher", "lower", "lower-written-by-9.9.0"])
def test_explain_cloud_does_not_query_the_events_table_for_a_run_that_records_another_worker_protocol(cloud, monkeypatch, capsys,
                                                                                                     recorded, written):
    """运行定义记下比本机（2）大的 3 或小的 1、写出版本为 null，另加记下 1、写出版本为 9.9.0：保留期之内的 i、恰到保留期末的 e、认领时刻
    读不出的 u 都不补取。explain --json 与 explain 都以退出码 0 结束、标准错误为空，标准输出整份比对：三者的补取提示都是前半句（step 的
    记录、证据与会话记录）接协议版本那一句，不带写出版本；协议版本先于保留期判断，e 不给保留期那一句；到设备控制台核对的那一句 i 与 u
    接，确知已过保留期的 e 不接。会话为空，来源与两个计量键为 null，判定与说明照常。两次调用发出的请求整份比对：只有读这个 run 的那几次，
    没有对 events 表的查询，也没有任何写；运行记录不变。"""
    jobs_key = _three_device_jobs_ended_while_running(cloud, recorded=recorded, written=written)
    before = _typed({kind: cloud.item(_RUN, kind) for kind in ("META", "STATE")})
    not_recovered = f"无法从事件流补取本 job 已执行 step 的记录、证据与会话记录：这个 run 记下的 worker 协议版本是 {recorded}，本机是 2"
    hints = {"e": not_recovered, "i": f"{not_recovered}；{_CHECK}", "u": f"{not_recovered}；{_CHECK}"}
    requests = aws_requests(monkeypatch)

    got = cli_exit(capsys, ["explain", _RUN, *CLOUD, "--json"])
    seen = list(requests)
    assert (got.code, _typed(json_doc(got.out)), got.err) == (0, _typed({"run_id": _RUN, "status": "aborted", "scopes": [
        _not_recovered_scope(sid, hints[sid]) for sid in ("e", "i", "u")]}), "")
    assert _typed(seen) == _typed(_reads_of_the_run(jobs_key))

    requests.clear()
    got = cli_exit(capsys, ["explain", _RUN, *CLOUD])
    seen = list(requests)
    assert (got.code, parse_output(got.out), got.err) == (0, [Tree([
        (0, f"run {_RUN}  status=aborted"), *(node for sid in ("e", "i", "u") for node in _not_recovered_nodes(sid, hints[sid]))])], "")
    assert _typed(seen) == _typed(_reads_of_the_run(jobs_key))
    assert _typed({kind: cloud.item(_RUN, kind) for kind in ("META", "STATE")}) == before
    assert cloud.lam.calls == []  # 推进 Lambda 的替身不经 botocore，另看它没有被调用


def test_explain_cloud_with_the_same_worker_protocol_reads_only_the_job_within_the_retention(cloud, monkeypatch, capsys):
    """对照：同样三个设备 job，运行定义记下的 worker 协议版本与本机相同（2）、写出版本为 null。explain --json 与 explain 都以退出码 0 结束、
    标准错误为空，标准输出整份比对：只有保留期之内的 i 进读取的清单，补到 :12 的第 0 步与事件流里的会话（observed_s 300.5，来源
    events），没有补取提示；e 给保留期那一句、不接核对句；u 给认领时刻读不出那一句、接核对句。两次调用发出的请求整份比对：读这个 run
    的那几次之后，对 events 表只查询 i 的分区一次，没有任何写；运行记录不变。"""
    jobs_key = _three_device_jobs_ended_while_running(cloud, recorded=2)
    before = _typed({kind: cloud.item(_RUN, kind) for kind in ("META", "STATE")})
    past = ("无法从事件流补取本 job 已执行 step 的记录、证据与会话记录：这个 job 开始执行已超过 7 天，云端 events 表的记录只保留 7 天、"
            "按写入时刻逐条过期，可能已不完整")
    unreadable = ("无法从事件流补取本 job 已执行 step 的记录、证据与会话记录：运行状态记录里这个 job 开始执行的时刻（claimed_at）缺失或"
                  f"读不出，无法确认事件流里它的记录是否已开始过期；{_CHECK}")
    i_nodes = _unrecorded_scenario_nodes(2)
    i_nodes[:2] = [(2, "scenario features/login.feature:12  密码错误时不放行  未完成"),
                   (3, 'step 0  Given "https://app.example.com/login"  passed  (1.0s)  （记录取自事件流）')]
    requests = aws_requests(monkeypatch)

    got = cli_exit(capsys, ["explain", _RUN, *CLOUD, "--json"])
    seen = list(requests)
    assert (got.code, _typed(json_doc(got.out)), got.err) == (0, _typed({"run_id": _RUN, "status": "aborted", "scopes": [
        _not_recovered_scope("e", past),
        {"scope_id": "i", "engine": "midscene", "status": "aborted", "error_type": None, "message": _ENDED_PAST_DEADLINE,
         "session_id": _SESSION_ARN, "report_refs": [], "aborted_hint": None, "has_step_records": False, "recovered_steps": 1,
         "sessions": [{"session_id": _SESSION_ARN, "name": "gherkai-r-d", "origin": "created", "release": "confirmed",
                       "observed_s": 300.5, "provider_minutes": None, "device": {"platform": "android", "model": "Pixel 8"}}],
         "device_observed_s": 300.5, "device_observed_missing": 0, "sessions_source": "events", "console_url": _SESSION_CONSOLE,
         "scenarios": _first_step_recovered_scenarios_json()},
        _not_recovered_scope("u", unreadable)]}), "")
    assert _typed(seen) == _typed(_reads_of_the_run(jobs_key, _events_query("i")))

    requests.clear()
    got = cli_exit(capsys, ["explain", _RUN, *CLOUD])
    seen = list(requests)
    assert (got.code, parse_output(got.out), got.err) == (0, [Tree([
        (0, f"run {_RUN}  status=aborted"),
        *_not_recovered_nodes("e", past),
        (1, f"scope i  engine=midscene  status=aborted  session={_SESSION_ARN}"),
        (2, "device: platform=android  model=Pixel 8"),
        (2, f"console_url: {_SESSION_CONSOLE}"),
        (2, "device_observed_s: 300.5  device_observed_missing: 0"),
        (2, "sessions: gherkai-r-d (origin=created, release=confirmed, observed_s=300.5)"),
        (2, "sessions_source: events"),
        (2, f"判定：aborted  ({_ENDED_PAST_DEADLINE})"),
        *i_nodes,
        *_not_recovered_nodes("u", unreadable)])], "")
    assert _typed(seen) == _typed(_reads_of_the_run(jobs_key, _events_query("i")))
    assert _typed({kind: cloud.item(_RUN, kind) for kind in ("META", "STATE")}) == before
    assert cloud.lam.calls == []  # 推进 Lambda 的替身不经 botocore，另看它没有被调用


@pytest.mark.parametrize("recorded", [1, 3], ids=["lower", "higher"])
def test_explain_cloud_keeps_the_verdict_sessions_of_a_job_with_detail_when_the_worker_protocol_differs(cloud, monkeypatch, capsys,
                                                                                                       recorded):
    """有判定明细的设备 job v：明细为 aborted（「收到中断信号」）、没有 step 记录、有一条已关闭的会话（n-v，observed_s 120.0），认领于
    一小时之前（保留期之内）；events 表里有 v 的会话（observedS 999.0）与一条 step 的事件，运行定义记下 1 或 3。explain --json 以退出码 0
    结束、标准错误为空，标准输出整份比对：step 不补，补取提示的前半句只说 step（记录与证据）、接协议版本那一句，不接到设备控制台核对的
    那一句；会话与计量仍取自明细（来源 verdict，120.0 与 0）。发出的请求整份比对：读这个 run 与点名的那份明细，没有对 events 表的查询，
    也没有任何写。"""
    at = instant_to_iso(NOW - timedelta(hours=1))
    job = _device_explain_job("v")
    meta = RunMeta(run_id=_RUN, created_at=instant_to_iso(NOW - timedelta(hours=2)), jobs=(job,),
                   deadline_at=instant_to_iso(NOW + timedelta(hours=1)), worker_protocol_version=recorded)
    cloud.writer.create_run(meta, initial_run_state(meta, started_at=meta.created_at))
    assert cloud.writer.try_claim_job(_RUN, "v", claimed_at=at) is True
    assert cloud.writer.update_job_state(_RUN, JobState("v", Status.RUNNING, session_id="arn:n-v", claimed_at=at)) is True
    _runs, results, _reports = compose.build_cloud_stores(table=TABLE, bucket=BUCKET, prefix="reports", region="us-east-1")
    session = SessionRecord(session_id="arn:n-v", name="n-v", origin="created", release="confirmed", observed_s=120.0)
    result_id = _save_detail(results, _RUN, JobResult(job=job, status=Status.ABORTED, session_id="arn:n-v", message="收到中断信号",
                                                      sessions=[session], device_observed_s=120.0, device_observed_missing=0))
    assert cloud.writer.commit_job_states(_RUN, [JobState("v", Status.ABORTED, session_id="arn:n-v", claimed_at=at, result_id=result_id)],
                                          ended_at=instant_to_iso(NOW)) == CommitOutcome.ENDED_RUN
    _write_events(_events_table(), "v", [
        {"type": "session_opened", "name": "n-v", "origin": "created", "sessionId": "arn:n-v"}, *_ONE_STEP_DONE,
        {"type": "session_closed", "name": "n-v", "release": "confirmed", "sessionId": "arn:n-v", "observedS": 999.0}])
    jobs_key = cloud.jobs_key(_RUN)
    requests = aws_requests(monkeypatch)

    got = cli_exit(capsys, ["explain", _RUN, *CLOUD, "--json"])
    seen = list(requests)
    assert (got.code, _typed(json_doc(got.out)), got.err) == (0, _typed({"run_id": _RUN, "status": "aborted", "scopes": [
        {"scope_id": "v", "engine": "midscene", "status": "aborted", "error_type": None, "message": "收到中断信号",
         "session_id": "arn:n-v", "report_refs": [],
         "aborted_hint": f"无法从事件流补取本 job 已执行 step 的记录与证据：这个 run 记下的 worker 协议版本是 {recorded}，本机是 2",
         "has_step_records": False, "recovered_steps": 0,
         "sessions": [{"session_id": "arn:n-v", "name": "n-v", "origin": "created", "release": "confirmed", "observed_s": 120.0,
                       "provider_minutes": None, "device": None}],
         "device_observed_s": 120.0, "device_observed_missing": 0, "sessions_source": "verdict",
         "scenarios": _unrecorded_scenarios_json()}]}), "")
    assert _typed(seen) == _typed(_reads_of_the_run(jobs_key, AwsRequest("s3", "GetObject", {
        "Bucket": BUCKET, "Key": f"reports/{_RUN}/jobs/{result_id}.json"})))
    assert cloud.lam.calls == []
