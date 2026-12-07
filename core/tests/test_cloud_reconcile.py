"""cloud 无状态批量运行 core 侧测试（ADR 0034 云端后端）：DdbEventLog + CloudLauncher + reconcile.tick(DDB 后端)。

moto mock DDB/ECS——验 DdbEventLog 读全量重放 + task_exited 独立键空间 + CloudLauncher start_scope 调对 +
reconcile.tick 用 DdbEventLog/DynamoDBRunStore/CloudLauncher 走通（与 local SqliteEventLog/LocalRunStore 对拍语义）。
moto 抓不到的真 DDB Stream 触发 / EventBridge / 真 Fargate 是真实运行边界。
"""
from __future__ import annotations

import sys
import weakref
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from gherkai_core.adapters.event_log import DdbEventLog
from gherkai_core.adapters.event_log.ddb import EVENTS_TTL_S
from gherkai_core.adapters.fargate_engine import EXIT_SK, events_pk
from gherkai_core.model import Job, JobState, RunMeta, RunState, Scenario, Status, Step
from gherkai_core.project import project
from gherkai_core.serialize import instant_to_iso
from gherkai_core.wire import WORKER_PROTOCOL_VERSION
from tests.conftest import jobs_objects_for
from tests.fake_engine import FAR_DEADLINE

# 整份出口的共用辅助在 cli/tests（与 _doc_rules.py 同样经 sys.path 复用）
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli" / "tests"))
from _exits import Raised, json_lines, matching, outcome, process_exit, worker_env  # noqa: E402


def _job(sid: str, timeout_s: float = 7200.0) -> Job:
    return Job(scope_id=sid, scope_name=sid, engine="novaact", timeout_s=timeout_s,
               scenarios=(Scenario(id=f"{sid}:1", name="s", steps=(Step(0, "Given", "x"),)),))


def _meta(*sids: str, deadline_at: str = FAR_DEADLINE) -> RunMeta:
    return RunMeta(run_id="run-1", created_at="t0", jobs=tuple(_job(s) for s in sids), deadline_at=deadline_at,
                   worker_protocol_version=WORKER_PROTOCOL_VERSION)


_EVENTS_TABLE = "gherkai-events"


@pytest.fixture
def events_table(aws):
    """events 表（PK=pk/SK=seq，同 conftest 的 runs 表不同）——云端后端测试单独建，schema 见 ADR 0033/0024。返回 Table 资源，只用来
    写种子数据与核对存下的属性；读端经 `_log` 用低层 client。"""
    import boto3
    ddb = boto3.resource("dynamodb", region_name="us-east-1")
    ddb.create_table(
        TableName=_EVENTS_TABLE,
        KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"},
                   {"AttributeName": "seq", "KeyType": "RANGE"}],
        AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"},
                              {"AttributeName": "seq", "AttributeType": "N"}],
        BillingMode="PAY_PER_REQUEST",
    )
    return ddb.Table(_EVENTS_TABLE)


def _client():
    """moto 上的低层 DynamoDB client：生产里读写 events 表注入的就是这一种句柄（`compose._make_ddb_client`）。"""
    import boto3
    return boto3.client("dynamodb", region_name="us-east-1")


def _log(scope_ids: list[str], run_id: str = "run-1") -> DdbEventLog:
    return DdbEventLog(_client(), _EVENTS_TABLE, run_id, scope_ids)


def _put_worker_event(table, run_id, scope_id, seq, body, emit_ts=100.0):
    """模拟 worker PutItem 一条执行事件（含 expires_at=emit_ts+7d，DdbEventLog 据此还原 emit_ts）。"""
    table.put_item(Item={"pk": events_pk(run_id, scope_id), "seq": seq, "body": body,
                         "expires_at": int(emit_ts + 7 * 24 * 3600)})


def _passed_worker_events(table, scope_id):
    _put_worker_event(table, "run-1", scope_id, 1, f'{{"type":"scope_started","scopeId":"{scope_id}","sessionId":"s"}}')
    _put_worker_event(table, "run-1", scope_id, 2, f'{{"type":"scenario_done","scenarioId":"{scope_id}:1","status":"passed"}}')
    _put_worker_event(table, "run-1", scope_id, 3, f'{{"type":"scope_done","scopeId":"{scope_id}"}}')


# ---------- DdbEventLog ----------

def test_ddb_event_log_reads_worker_events(events_table):
    _passed_worker_events(events_table, "a")
    log = _log(["a"])
    recs = log.records()
    evs = [r for r in recs if r.kind == "event"]
    assert len(evs) == 3
    assert evs[0].seq == 1 and evs[0].event.type == "scope_started"
    assert evs[0].emit_ts == 100.0  # expires_at - 7d 还原


def test_ddb_record_exit_independent_keyspace(events_table):
    """task_exited 写保留高位 SK（机制一独立键空间），records() 里 kind='exit'、不占 worker seq 段。"""
    _passed_worker_events(events_table, "a")
    log = _log(["a"])
    log.record_exit("a", 0)
    recs = log.records()
    exits = [r for r in recs if r.kind == "exit"]
    assert len(exits) == 1 and exits[0].exited.exit_code == 0
    # worker events 仍是 3 条（exit 在高位 SK、不混入）
    assert len([r for r in recs if r.kind == "event"]) == 3
    # 底层：exit item 的 SK 是保留高位
    got = events_table.get_item(Key={"pk": events_pk("run-1", "a"), "seq": EXIT_SK})
    assert got["Item"]["item_type"] == "exit"


def test_ddb_has_exit_single_scope(events_table):
    """has_exit 只看本 scope 的退出记录（超时处置的「已在即让路」判据，不重放整 run）：有退出记录才 True，
    只有 worker 事件的 scope / 同 run 别的 scope 都 False。每次点查是 events 表上一次强一致的 GetItem、键是这个 scope 的退出键：判据是
    刚写下的退出记录在不在，最终一致读会漏看在途的写入、去处置一个本可当场让路的 job。参数在 SDK 组装请求的那一步取得，是实际发出的那一份。"""
    _passed_worker_events(events_table, "a")
    client = _client()
    sent: list[dict] = []
    client.meta.events.register("before-parameter-build.dynamodb.GetItem", lambda params, **_: sent.append(dict(params)))
    log = DdbEventLog(client, _EVENTS_TABLE, "run-1", ["a", "b"])
    assert log.has_exit("a") is False  # 有 worker 事件但无退出记录
    log.record_exit("a", 0)
    assert log.has_exit("a") is True
    assert log.has_exit("b") is False  # 同 run 别的 scope 不串扰
    assert sent == [{"TableName": "gherkai-events", "Key": {"pk": {"S": f"run-1#{sid}"}, "seq": {"N": "1000000000000000000"}},
                     "ConsistentRead": True} for sid in ("a", "a", "b")]


def test_ddb_record_exit_exited_at_roundtrip_and_omitted_when_absent(events_table):
    """退出时刻随退出记录落库（UTC 的 ISO 串）、读回为同一时刻；没有值时不写这个属性（与 timed_out、reason 同样省略）。"""
    from gherkai_core.adapters.fargate_engine import EXIT_SK

    log = _log(["a", "b"])
    at = datetime(2026, 11, 8, 18, 5, 1, 473000, tzinfo=timezone(timedelta(hours=8)))
    log.record_exit("a", 3, exited_at=at)
    log.record_exit("b", 0)
    exits = {r.scope_id: r.exited for r in log.records() if r.kind == "exit"}
    assert exits["a"].exited_at == at and exits["b"].exited_at is None
    item_a = events_table.get_item(Key={"pk": events_pk("run-1", "a"), "seq": EXIT_SK})["Item"]
    item_b = events_table.get_item(Key={"pk": events_pk("run-1", "b"), "seq": EXIT_SK})["Item"]
    assert item_a["exited_at"] == "2026-11-08T10:05:01.473000+00:00"
    assert "exited_at" not in item_b and "timed_out" not in item_b and "reason" not in item_b


def test_ddb_record_timed_out_if_absent_writes_only_when_there_is_no_exit_record(events_table):
    """补写判为超时的未知退出（对位 SqliteEventLog）：还没有退出记录时写成（退出码未知、带超时标志、不带退出时刻），返回 True；已有
    退出记录时条件写不成立、不报错，返回 False，原记录原样保留。之后到达的真实退出照旧经 record_exit 覆盖补写的那一条。"""
    log = _log(["seen", "lost"])
    at = datetime(2026, 11, 8, 10, 5, 1, tzinfo=timezone.utc)
    log.record_exit("seen", 3, exited_at=at)
    assert log.record_timed_out_if_absent("seen") is False
    assert log.record_timed_out_if_absent("lost") is True
    assert log.record_timed_out_if_absent("lost") is False
    exits = {r.scope_id: r.exited for r in log.records() if r.kind == "exit"}
    assert (exits["seen"].exit_code, exits["seen"].timed_out, exits["seen"].exited_at) == (3, False, at)
    assert (exits["lost"].exit_code, exits["lost"].timed_out, exits["lost"].exited_at) == (None, True, None)
    log.record_exit("lost", 0, exited_at=at)
    exits = {r.scope_id: r.exited for r in log.records() if r.kind == "exit"}
    assert (exits["lost"].exit_code, exits["lost"].timed_out, exits["lost"].exited_at) == (0, False, at)


def test_ddb_records_feed_project(events_table):
    """DdbEventLog.records() → project() 推正确终态（两件都要齐 → passed）。"""
    _passed_worker_events(events_table, "a")
    log = _log(["a"])
    log.record_exit("a", 0)
    state = project(_meta("a"), log.records())
    assert state.jobs["a"].status == Status.PASSED
    assert state.high_water_mark == 3


def test_ddb_multi_scope_records(events_table):
    """多 scope：逐 scope Query 拼全量（不需 GSI）。"""
    _passed_worker_events(events_table, "a")
    _passed_worker_events(events_table, "b")
    log = _log(["a", "b"])
    log.record_exit("a", 0)
    log.record_exit("b", 0)
    state = project(_meta("a", "b"), log.records())
    assert state.jobs["a"].status == Status.PASSED
    assert state.jobs["b"].status == Status.PASSED


def test_ddb_records_read_only_the_listed_scopes(events_table):
    """按 PK=run_id#scope_id 查询即分流（ADR 0024「消费天然定向 + 天然幂等」条）：同一张表里同 run 别的 scope 的事件不混入，
    每条 record 的 scope_id 与事件自带的 scopeId 一致；重读一遍结果不变（Query 非破坏性）。"""
    _put_worker_event(events_table, "run-1", "browse", 1, '{"type":"scope_started","scopeId":"browse"}')
    _put_worker_event(events_table, "run-1", "browse", 2, '{"type":"scope_done","scopeId":"browse"}')
    _put_worker_event(events_table, "run-1", "search", 1, '{"type":"scope_started","scopeId":"search"}')
    _put_worker_event(events_table, "run-1", "search", 2, '{"type":"scope_done","scopeId":"search"}')
    log = _log(["browse"])
    recs = log.records()
    assert [(r.scope_id, r.event.scope_id) for r in recs] == [("browse", "browse"), ("browse", "browse")]
    assert log.records() == recs


def test_ddb_records_read_midscene_lowlevel_items_in_seq_order(events_table):
    """跨引擎编组同构 + 升序读（ADR 0024）：Midscene worker 用低层 PutItemCommand 写（seq 显式 {N: 字符串}、body {S}、expires_at
    {N: 整秒}），Nova worker 用 resource 层 put_item（原生 int）。低层写的 item 由 records() 读出、条数与类型都对，且按 seq 升序（跨
    9/10 边界），写入时刻由 expires_at 还原。

    守得住的：两种编组不兼容（如 seq 误写成 {S}）时 moto 拒写或读不出；读端误用降序时顺序断言变红。守不住的：漏写
    ScanIndexForward——moto 默认即按排序键升序返回。moto 对 DDB 数据模型（N 键编组、排序键升序）保真，可用来验证。"""
    low = _client()
    pk = events_pk("run-1", "browse")
    for i in range(1, 11):
        low.put_item(TableName=_EVENTS_TABLE, Item={
            "pk": {"S": pk}, "seq": {"N": str(i)}, "expires_at": {"N": str(1000 + i + EVENTS_TTL_S)},
            "body": {"S": f'{{"type":"step_done","scenarioId":"sc:0","stepIndex":{i - 1},"status":"passed"}}'},
        })
    low.put_item(TableName=_EVENTS_TABLE, Item={
        "pk": {"S": pk}, "seq": {"N": "11"}, "expires_at": {"N": str(1011 + EVENTS_TTL_S)},
        "body": {"S": '{"type":"scope_done","scopeId":"browse"}'}})
    recs = _log(["browse"]).records()
    assert [r.seq for r in recs] == list(range(1, 12))
    assert [r.event.type for r in recs] == ["step_done"] * 10 + ["scope_done"]
    assert [r.event.step_index for r in recs[:10]] == list(range(10))
    assert [r.emit_ts for r in recs] == [float(1000 + i) for i in range(1, 12)]


def _raw_item(seq: str, body: str, *, expires_at: str = str(100 + EVENTS_TTL_S)) -> dict:
    """原始形态的一条 worker 条目（不带分区键）：seq、body、expires_at 三项，与 worker 写的同一形态。"""
    return {"seq": {"N": seq}, "body": {"S": body}, "expires_at": {"N": expires_at}}


def _step_body(index: int) -> str:
    return f'{{"type":"step_done","scenarioId":"sc:0","stepIndex":{index},"status":"passed"}}'


class _PagingClient:
    """按 scope 分页返回原始形态条目的低层 client 替身：`pages` 按分区键给出各页，第 i 页之后还有页时带 LastEvaluatedKey（原始形态，
    取该页最后一条的 seq）。每次查询的参数记在 `calls` 里。moto 难造 1MB 分页，用它照出翻页。"""

    def __init__(self, pages: dict[str, list[list[dict]]]):
        self.pages = pages
        self.calls: list[dict] = []

    def query(self, **kw):
        self.calls.append(kw)
        pk = kw["ExpressionAttributeValues"][":pk"]["S"]
        pages = self.pages.get(pk, [[]])
        start = kw.get("ExclusiveStartKey")
        index = 0 if start is None else next(i + 1 for i, page in enumerate(pages) if page and page[-1]["seq"] == start["seq"])
        resp = {"Items": [{"pk": {"S": pk}, **item} for item in pages[index]]}
        if index + 1 < len(pages):
            resp["LastEvaluatedKey"] = {"pk": {"S": pk}, "seq": pages[index][-1]["seq"]}
        return resp


def test_ddb_records_paginate_across_last_evaluated_key():
    """records() 拉全所有页：DDB Query 单页上限 1MB，超出时返回 LastEvaluatedKey，不续 ExclusiveStartKey 就会静默丢掉后面的事件。
    查询参数是原始形态（表名、分区键 {"S": …}、强一致、升序），LastEvaluatedKey 原样作为下一页的 ExclusiveStartKey。"""
    pk = events_pk("run-1", "browse")
    client = _PagingClient({pk: [[_raw_item("1", _step_body(1)), _raw_item("2", _step_body(2))],
                                 [_raw_item("3", _step_body(3)), _raw_item("4", _step_body(4))]]})
    recs = DdbEventLog(client, _EVENTS_TABLE, "run-1", ["browse"]).records()
    assert [r.event.step_index for r in recs] == [1, 2, 3, 4]
    first, second = client.calls
    assert (first["TableName"], first["KeyConditionExpression"], first["ExpressionAttributeNames"],
            first["ExpressionAttributeValues"]) == (_EVENTS_TABLE, "#pk = :pk", {"#pk": "pk"}, {":pk": {"S": pk}})
    assert (first["ConsistentRead"], first["ScanIndexForward"]) == (True, True) and "ExclusiveStartKey" not in first
    assert second["ExclusiveStartKey"] == {"pk": {"S": pk}, "seq": {"N": "2"}}


def test_ddb_event_log_queries_with_consistent_read():
    """records() 是 reconcile 的投影输入：worker 与退出观察者刚写的尾事件必须**立即**可读
    （ADR 0030 决定六），最终一致读可能漏尾事件、把已完成 job 投成仍在运行——故 Query 必带 ConsistentRead。"""
    client = _PagingClient({})
    assert DdbEventLog(client, _EVENTS_TABLE, "run-1", ["a", "b"]).records() == []
    assert len(client.calls) == 2
    assert all(kw.get("ConsistentRead") is True for kw in client.calls), client.calls


# ---------- 条目形态（ADR 0024「DynamoDB 作 events-out 传输」节「条目形态」条）----------

_SEQ_RULE = "事件条目的 seq 属性须为小于 10 的 18 次方的正整数"
_BODY_RULE = "事件条目的 body 属性须为字符串"
_EXPIRES_RULE = "事件条目的 expires_at 属性须为不超过 2 的 53 次方的正整数"
_TINY = "1.1234567890123456789012345678901234567E-130"  # 服务端接受、转成十进制数时下溢的数值（真实 DynamoDB 上已核）


def _put_raw(scope_id: str, item: dict, run_id: str = "run-1") -> None:
    _client().put_item(TableName=_EVENTS_TABLE, Item={"pk": {"S": events_pk(run_id, scope_id)}, **item})


def _seed_around(bad: dict) -> None:
    """scope a：seq 1 与 3 是正常条目，另写一条给定的条目（通常在 seq 2），a 有退出记录；同一 run 的 scope b 是一组正常的事件加
    退出记录。"""
    _put_raw("a", _raw_item("1", '{"type":"scope_started","scopeId":"a"}'))
    _put_raw("a", bad)
    _put_raw("a", _raw_item("3", _step_body(3)))
    for i, body in enumerate(['{"type":"scope_started","scopeId":"b"}', _step_body(0), '{"type":"scope_done","scopeId":"b"}'],
                             start=1):
        _put_raw("b", _raw_item(str(i), body))
    _log(["a", "b"]).record_exit("a", 0)
    _log(["a", "b"]).record_exit("b", 0)


def _with(seq: str = "2", **attrs) -> dict:
    """在 seq 处的一条正常条目上改几项属性：取值为 None 的属性去掉。"""
    item = _raw_item(seq, _step_body(2))
    for name, value in attrs.items():
        if value is None:
            item.pop(name)
        else:
            item[name] = value
    return item


# (标识, 写进去的条目, 违约句, 截断之前交出的序号, 截断记录的位置, 不应出现在说明里的取值)
_SHAPE_CASES = [
    ("seq 为负数", _with("-3"), f"{_SEQ_RULE}，实际类型为 N", [], None, "-3"),
    ("seq 为零", _with("0"), f"{_SEQ_RULE}，实际类型为 N", [], None, None),
    ("seq 带小数", _with("1.5"), f"{_SEQ_RULE}，实际类型为 N", [1], None, "1.5"),
    ("seq 在退出键之后", _with(str(EXIT_SK + 1)), f"{_SEQ_RULE}，实际类型为 N", [1, 3], None, str(EXIT_SK + 1)),
    ("body 缺席", _with(body=None), "事件条目缺少 body 属性", [1], 2, None),
    ("body 为数值", _with(body={"N": "777001"}), f"{_BODY_RULE}，实际类型为 N", [1], 2, "777001"),
    ("body 为二进制", _with(body={"B": b"\x00\xffHIDDEN"}), f"{_BODY_RULE}，实际类型为 B", [1], 2, "HIDDEN"),
    ("body 为字符串集合", _with(body={"SS": ["HIDDEN-b", "HIDDEN-a"]}), f"{_BODY_RULE}，实际类型为 SS", [1], 2, "HIDDEN"),
    ("body 为数值集合", _with(body={"NS": ["777001", "777002"]}), f"{_BODY_RULE}，实际类型为 NS", [1], 2, "777001"),
    ("body 为二进制集合", _with(body={"BS": [b"HIDDEN"]}), f"{_BODY_RULE}，实际类型为 BS", [1], 2, "HIDDEN"),
    ("body 为 Map", _with(body={"M": {"type": {"S": "HIDDEN"}}}), f"{_BODY_RULE}，实际类型为 M", [1], 2, "HIDDEN"),
    ("body 为 List", _with(body={"L": [{"S": "HIDDEN"}]}), f"{_BODY_RULE}，实际类型为 L", [1], 2, "HIDDEN"),
    ("body 为 NULL", _with(body={"NULL": True}), f"{_BODY_RULE}，实际类型为 NULL", [1], 2, None),
    ("body 为布尔", _with(body={"BOOL": True}), f"{_BODY_RULE}，实际类型为 BOOL", [1], 2, "True"),
    ("expires_at 缺席", _with(expires_at=None), "事件条目缺少 expires_at 属性", [1], 2, None),
    ("expires_at 为字符串", _with(expires_at={"S": "NaN"}), f"{_EXPIRES_RULE}，实际类型为 S", [1], 2, "NaN"),
    ("expires_at 为布尔", _with(expires_at={"BOOL": True}), f"{_EXPIRES_RULE}，实际类型为 BOOL", [1], 2, "True"),
    ("expires_at 为数值集合", _with(expires_at={"NS": ["777001"]}), f"{_EXPIRES_RULE}，实际类型为 NS", [1], 2, "777001"),
    ("expires_at 为零", _with(expires_at={"N": "0"}), f"{_EXPIRES_RULE}，实际类型为 N", [1], 2, None),
    ("expires_at 带小数", _with(expires_at={"N": "1.5"}), f"{_EXPIRES_RULE}，实际类型为 N", [1], 2, "1.5"),
    ("expires_at 超过 2 的 53 次方", _with(expires_at={"N": str(2 ** 53 + 1)}), f"{_EXPIRES_RULE}，实际类型为 N", [1], 2,
     str(2 ** 53 + 1)),
    ("expires_at 下溢", _with(expires_at={"N": _TINY}), f"{_EXPIRES_RULE}，实际类型为 N", [1], 2, "E-130"),
    ("普通序号上带 item_type", _with(item_type={"S": "exit"}), "事件条目不得带 item_type 属性，实际类型为 S", [1], 2, None),
    ("item_type 为 NULL", _with(item_type={"NULL": True}), "事件条目不得带 item_type 属性，实际类型为 NULL", [1], 2, None),
]


@pytest.mark.parametrize("item, sentence, before, position, hidden", [c[1:] for c in _SHAPE_CASES],
                         ids=[c[0] for c in _SHAPE_CASES])
def test_an_entry_of_the_wrong_shape_truncates_only_its_scope(events_table, item, sentence, before, position, hidden):
    """条目形态不合（三项之一的类型、取值或缺席，或普通序号上带 item_type）与事件行不合协议同样处理：这个 scope 在那一条截断（ADR 0042
    决策七第 1 条）。交出那一条之前的事件与一条截断记录（位置与「worker 异常：」加违约句），那一条与之后的 worker 条目不交出，退出记录
    照常交出；同一 run 的别的 scope 不受影响。违约句写属性、不合哪一条与实际的类型标记或缺少，不回显取值。按条目的原始形态经低层
    client 写进 moto，seq 带小数、为负数或在退出键之后的条目照序号排在各自的位置上。"""
    _seed_around(item)
    recs = _log(["a", "b"]).records()
    a = [r for r in recs if r.scope_id == "a"]
    assert [(r.kind, r.seq) for r in a] == [("event", s) for s in before] + [("truncated", position), ("exit", None)]
    [cut] = [r for r in a if r.kind == "truncated"]
    assert cut.reason == f"worker 异常：{sentence}"
    if hidden is not None:
        assert hidden not in cut.reason
    assert [(r.kind, r.seq) for r in recs if r.scope_id == "b"] == [("event", 1), ("event", 2), ("event", 3), ("exit", None)]


def test_the_first_failing_item_of_the_entry_shape_is_reported_in_the_fixed_order(events_table):
    """几项同时不合时按「不带 item_type、seq、body、expires_at」的次序报第一项，相邻的每两项都在同一条条目里同时不合（item_type 与
    seq 同时不合时报 item_type）；条目形态先于事件行核对：body 是字符串但不是 JSON、expires_at 又缺席时报 expires_at。"""
    cases = [
        (_with("1.5", item_type={"S": "exit"}, body={"B": b"x"}, expires_at=None), "事件条目不得带 item_type 属性，实际类型为 S"),
        (_with(item_type={"S": "exit"}, body={"B": b"x"}, expires_at=None), "事件条目不得带 item_type 属性，实际类型为 S"),
        (_with("1.5", body={"B": b"x"}, expires_at=None), f"{_SEQ_RULE}，实际类型为 N"),
        (_with(body={"B": b"x"}, expires_at={"S": "x"}), f"{_BODY_RULE}，实际类型为 B"),
        (_with(body={"S": "{not json"}, expires_at=None), "事件条目缺少 expires_at 属性"),
        (_with(body={"S": "{not json"}), "事件行不是 JSON"),
    ]
    for i, (item, sentence) in enumerate(cases):
        scope = f"s{i}"
        _put_raw(scope, item)
        [cut] = [r for r in _log([scope]).records() if r.kind == "truncated"]
        assert cut.reason == f"worker 异常：{sentence}", scope


def test_numbers_are_judged_by_value_and_the_upper_bound_of_expires_at_is_accepted(events_table):
    """数值按值判、不按字面（真实的 DynamoDB 规范化数值，moto 原样存）：seq 写成 1.0、expires_at 写成 2 的 53 次方（上界本身）与带指数
    的 1E+3，都照整数接受；写入时刻由 expires_at 减保留期还原。"""
    _put_raw("a", _raw_item("1.0", '{"type":"scope_started","scopeId":"a"}', expires_at=str(2 ** 53)))
    _put_raw("a", _raw_item("2", _step_body(0), expires_at="1E+3"))
    recs = _log(["a"]).records()
    assert [(r.kind, r.seq, r.emit_ts) for r in recs] == [("event", 1, float(2 ** 53 - 7 * 24 * 3600)),
                                                         ("event", 2, float(1000 - 7 * 24 * 3600))]


def test_an_underflowing_number_in_an_extra_attribute_is_not_read(events_table):
    """额外属性里有服务端接受、转成十进制数时下溢的数值：读端不解码 seq、body、expires_at 与 item_type 之外的属性，这一条与同一分区里
    别的条目照常读出、不截断；同一个数写在 expires_at 里时在那一条截断。对照：经 Table 资源查询同一个分区整页抛下溢，读端注入低层
    client 正是为此（ADR 0024「条目形态」条）。"""
    from decimal import Underflow

    from boto3.dynamodb.conditions import Key

    _put_raw("a", _raw_item("1", '{"type":"scope_started","scopeId":"a"}'))
    _put_raw("a", {**_raw_item("2", _step_body(0)), "zz": {"N": _TINY}})
    _put_raw("a", _raw_item("3", '{"type":"scope_done","scopeId":"a"}'))
    _put_raw("b", _raw_item("1", '{"type":"scope_started","scopeId":"b"}'))
    _put_raw("b", _raw_item("2", _step_body(0), expires_at=_TINY))
    recs = _log(["a", "b"]).records()
    assert [(r.scope_id, r.kind, r.seq) for r in recs] == [
        ("a", "event", 1), ("a", "event", 2), ("a", "event", 3), ("b", "event", 1), ("b", "truncated", 2)]
    assert recs[-1].reason == f"worker 异常：{_EXPIRES_RULE}，实际类型为 N"
    assert outcome(events_table.query, KeyConditionExpression=Key("pk").eq(events_pk("run-1", "a"))) == Raised(
        Underflow, "[<class 'decimal.Underflow'>, <class 'decimal.Inexact'>, <class 'decimal.Rounded'>]")


def test_a_truncation_on_the_first_page_keeps_the_exit_record_on_the_next_page():
    """截断发生在第一页、真正的退出记录在下一页：翻页照常读完，退出记录照常交出；同一 run 的另一个 scope 正常。推进（`project`）与查看
    （`recover_from_events`）读到各自应得的记录：被截断的 a 有退出记录、不带超时标志，判 error、engine_error，说明是截断的那一句加核对
    提示，查看拿到同一句截断；b 判 passed、没有截断。"""
    from gherkai_core.project import TRUNCATION_CHECK_HINT, project_full, recover_from_events

    pk_a, pk_b = events_pk("run-1", "a"), events_pk("run-1", "b")
    exit_a = {"seq": {"N": str(EXIT_SK)}, "item_type": {"S": "exit"}, "exit_code": {"N": "0"}}
    client = _PagingClient({
        pk_a: [[_raw_item("1", '{"type":"scope_started","scopeId":"a"}'), _raw_item("2", "{not json")],
               [_raw_item("3", '{"type":"scope_done","scopeId":"a"}'), exit_a]],
        pk_b: [[_raw_item("1", '{"type":"scope_started","scopeId":"b"}'),
                _raw_item("2", '{"type":"scenario_done","scenarioId":"b:1","status":"passed"}')],
               [_raw_item("3", '{"type":"scope_done","scopeId":"b"}'), {**exit_a}]],
    })
    meta = _meta("a", "b")
    recs = DdbEventLog(client, _EVENTS_TABLE, "run-1", ["a", "b"]).records()
    assert [(r.scope_id, r.kind, r.seq) for r in recs] == [
        ("a", "event", 1), ("a", "truncated", 2), ("a", "exit", None),
        ("b", "event", 1), ("b", "event", 2), ("b", "event", 3), ("b", "exit", None)]
    reason = "worker 异常：事件行不是 JSON"
    claimed = {s: _T0 for s in ("a", "b")}
    a, b = project_full(meta, recs, claimed_at=claimed)
    assert (a.status, a.error_type, a.message) == (Status.ERROR, "engine_error", f"{reason}；{TRUNCATION_CHECK_HINT}")
    assert b.status == Status.PASSED
    views = {j.scope_id: recover_from_events(j, [r for r in recs if r.scope_id == j.scope_id], recorded=set())
             for j in meta.jobs}
    assert (views["a"].truncation, views["b"].truncation) == (reason, None)


class _Tracked(dict):
    """可以取弱引用的原始条目与属性取值：测试据此查看读端还引用着哪些。"""


class _LazyPagesClient:
    """按需生成各页的低层 client 替身，自己不留生成过的条目：`scopes` 按 scope 给出页数与第一条是否截断。页数为 0 的 scope 没有任何
    条目；其余 scope 每页 `per_page` 条 worker 条目、每条带一项读端不用的大属性（`zz`，`pad` 个字符），第一条截断时它的 body 是二进制
    （读端在那一条截断），退出记录在最后一页。每次查询记下参数（`calls`），并记下这一刻之前生成的原始条目（连同额外属性）有哪些仍被
    引用（`alive_at_query`，每次查询一个集合，元素是条目所在的 scope 与序号，退出记录的序号为 None）。"""

    def __init__(self, scopes: dict[str, tuple[int, bool]], *, per_page: int = 20, pad: int = 2000):
        self.scopes, self.per_page, self.pad = scopes, per_page, pad
        self.calls: list[dict] = []
        self.refs: list[tuple[str, int | None, weakref.ref]] = []
        self.alive_at_query: list[set[tuple[str, int | None]]] = []

    def alive(self) -> set[tuple[str, int | None]]:
        return {(scope_id, seq) for scope_id, seq, ref in self.refs if ref() is not None}

    def _track(self, scope_id: str, seq: int | None, *objs: _Tracked) -> None:
        self.refs += [(scope_id, seq, weakref.ref(obj)) for obj in objs]

    def query(self, **kw):
        self.calls.append(kw)
        self.alive_at_query.append(self.alive())
        pk = kw["ExpressionAttributeValues"][":pk"]["S"]
        scope_id = next(sid for sid in self.scopes if events_pk("run-1", sid) == pk)
        pages, bad_first = self.scopes[scope_id]
        if pages == 0:
            return {"Items": []}
        start = kw.get("ExclusiveStartKey")
        index = 0 if start is None else int(start["seq"]["N"]) // self.per_page
        items = []
        for seq in range(index * self.per_page + 1, (index + 1) * self.per_page + 1):
            extra = _Tracked(S=f"{seq:0{self.pad}d}")
            item = _Tracked(pk={"S": pk}, **_raw_item(str(seq), _step_body(seq)), zz=extra)
            if seq == 1 and bad_first:
                item["body"] = {"B": b"\x00\xff"}
            self._track(scope_id, seq, item, extra)
            items.append(item)
        if index + 1 < pages:
            return {"Items": items, "LastEvaluatedKey": {"pk": {"S": pk}, "seq": {"N": str((index + 1) * self.per_page)}}}
        exit_item = _Tracked(pk={"S": pk}, seq={"N": str(EXIT_SK)}, item_type={"S": "exit"}, exit_code={"N": "0"})
        self._track(scope_id, None, exit_item)
        return {"Items": items + [exit_item]}


def test_a_long_scope_is_decoded_page_by_page_and_its_raw_entries_are_not_kept():
    """读一个 scope 占用的内存以交出的记录加一页原始条目为界（`DdbEventLog` 模块头「逐页解码」段）：scope a 有 30 页条目、每条带一项
    读端不用的大属性，每一次查询之前，此前各页的原始条目与额外属性都已不被引用，读完之后一条不留。a 在第一条就截断时同样如此，占用与
    截断之后还有多少页无关，同一次读取照常交出 b；截断之后照旧翻完余下的页、认出最后一页上的退出记录，发出的查询与没有截断时逐项相同
    （逐页、强一致、续上一页的键）。先攒齐全部页再截断时，取第 30 页时还引用着前 29 页的全部原始条目。"""
    pages, per_page = 30, 20
    outcomes = {}
    for bad_first in (True, False):
        client = _LazyPagesClient({"a": (pages, bad_first), "b": (1, False)}, per_page=per_page)
        recs = DdbEventLog(client, _EVENTS_TABLE, "run-1", ["a", "b"]).records()
        assert client.alive_at_query == [set()] * len(client.calls), (bad_first, client.alive_at_query)
        assert client.alive() == set()
        outcomes[bad_first] = recs, client.calls
    truncated, truncated_calls = outcomes[True]
    assert [(r.scope_id, r.kind, r.seq) for r in truncated] == [("a", "truncated", 1), ("a", "exit", None)] + [
        ("b", "event", s) for s in range(1, per_page + 1)] + [("b", "exit", None)]
    assert truncated[0].reason == f"worker 异常：{_BODY_RULE}，实际类型为 B"
    clean, clean_calls = outcomes[False]
    a = [r for r in clean if r.scope_id == "a"]
    assert [(r.kind, r.seq) for r in a] == [("event", s) for s in range(1, pages * per_page + 1)] + [("exit", None)]
    assert truncated_calls == clean_calls
    pk_a = events_pk("run-1", "a")
    calls_a = [kw for kw in truncated_calls if kw["ExpressionAttributeValues"][":pk"]["S"] == pk_a]
    assert [kw.get("ExclusiveStartKey") for kw in calls_a] == [None] + [
        {"pk": {"S": pk_a}, "seq": {"N": str(i * per_page)}} for i in range(1, pages)]
    assert all(kw["ConsistentRead"] is True for kw in truncated_calls)


def test_raw_entries_already_read_are_released_before_the_next_page_and_the_next_scope():
    """一页的上界跨页、跨 scope 同样成立（`DdbEventLog` 模块头「逐页解码」段）：a 在第一条截断、b 正常，两个 scope 各三页、每条带一项
    320 KiB 的额外属性，c 没有任何条目。取 b 的第二页时，a 的条目与 b 第一页的条目都已不被引用；读到 c 时，前两个 scope 的条目都已不被
    引用。逐页查询、逐条交出条目的生成器，逐条解码的截断函数，以及截断之后翻完余下的页的循环，这三处的循环任何一处在取下一条之前还
    引用着上一条，上一页或上一个 scope 的最后一条（连同额外属性）就会留到下一次查询之后。"""
    per_page = 3
    client = _LazyPagesClient({"a": (3, True), "b": (3, False), "c": (0, False)}, per_page=per_page, pad=320 * 1024)
    recs = DdbEventLog(client, _EVENTS_TABLE, "run-1", ["a", "b", "c"]).records()
    assert [(r.scope_id, r.kind, r.seq) for r in recs] == [("a", "truncated", 1), ("a", "exit", None)] + [
        ("b", "event", s) for s in range(1, 3 * per_page + 1)] + [("b", "exit", None)]
    pk_b, pk_c = events_pk("run-1", "b"), events_pk("run-1", "c")
    queries = [(kw["ExpressionAttributeValues"][":pk"]["S"], kw.get("ExclusiveStartKey")) for kw in client.calls]
    b_second_page = queries.index((pk_b, {"pk": {"S": pk_b}, "seq": {"N": str(per_page)}}))
    c_first_page = queries.index((pk_c, None))
    assert client.alive_at_query[b_second_page] == set()
    assert client.alive_at_query[c_first_page] == set()
    assert client.alive_at_query == [set()] * len(client.calls), client.alive_at_query
    assert client.alive() == set()


def test_rereading_the_same_entries_gives_the_same_records(events_table):
    """截断的事实源是那条坏条目本身（ADR 0034 机制二「事件流截断」小节「截断的事实源」条）：同一份数据重读一遍，records 逐项相同。"""
    _seed_around(_with(body={"SS": ["x", "y", "z"]}))
    log = _log(["a", "b"])
    assert log.records() == log.records()


def test_the_sentence_for_a_string_set_does_not_depend_on_the_hash_seed(tmp_path):
    """字符串集合的成员在 Python 的集合里的先后随解释器的哈希种子变（ADR 0024「条目形态」条的依据）：违约句只写类型标记，几个不同的
    哈希种子之下逐字相同。替身交出的集合成员取自集合，各个种子下的成员先后确实不同，断言才不空转。"""
    script = tmp_path / "probe.py"
    script.write_text(
        "import json\n"
        "from gherkai_core.adapters.event_log import DdbEventLog\n"
        "members = list({'alpha', 'bravo', 'charlie', 'delta', 'echo', 'foxtrot'})\n"
        "class Client:\n"
        "    def query(self, **kw):\n"
        "        return {'Items': [{'pk': {'S': 'r#a'}, 'seq': {'N': '1'}, 'body': {'SS': members}, 'expires_at': {'N': '1'}}]}\n"
        "[cut] = DdbEventLog(Client(), 't', 'r', ['a']).records()\n"
        "print(json.dumps([cut.reason, members]))\n", encoding="utf-8")
    names = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot"]
    seen = []
    for seed in ("1", "2", "3", "4", "5", "6"):
        got = process_exit([sys.executable, str(script)], env=worker_env(PYTHONHASHSEED=seed))
        # 成员的先后随种子变，用例固定不了：按要素比（恰是这几个成员的一种排列），句子逐字比
        assert (got.code, json_lines(got.out), got.err) == (
            0, [[f"worker 异常：{_BODY_RULE}，实际类型为 SS", matching("这几个成员的一种排列", lambda m: sorted(m) == names)]], ""), seed
        seen.append(tuple(json_lines(got.out)[0].value[1]))
    assert len(set(seen)) > 1


def test_only_the_reserved_key_holds_the_exit_record(events_table):
    """退出记录只认平台保留键上的那一条（ADR 0034 机制一「读 events 表的一方按键分出退出记录」条）：普通序号上误带 item_type 为 exit
    的条目是形态不合的 worker 条目，全量读取在那一条截断、不交出退出记录，点查同样答没有；平台随后的条件补写照常写成，全量读取与点查都
    认到保留键上的那一条。"""
    _put_raw("a", _raw_item("1", '{"type":"scope_started","scopeId":"a"}'))
    _put_raw("a", {"seq": {"N": "2"}, "item_type": {"S": "exit"}, "exit_code": {"N": "0"}})
    log = _log(["a"])
    assert [(r.kind, r.seq, r.reason) for r in log.records()] == [
        ("event", 1, None), ("truncated", 2, "worker 异常：事件条目不得带 item_type 属性，实际类型为 S")]
    assert log.has_exit("a") is False
    assert log.record_timed_out_if_absent("a") is True
    [exit_rec] = [r.exited for r in log.records() if r.kind == "exit"]
    assert (exit_rec.exit_code, exit_rec.timed_out) == (None, True)
    assert log.has_exit("a") is True
    assert [r.kind for r in log.records()] == ["event", "truncated", "exit"]


def test_the_exit_record_is_decoded_from_its_raw_attributes(events_table):
    """退出键上的条目按原始形态解码：exit_code 是 N，timed_out 是 BOOL，reason 与 exited_at 是 S；存下的属性与经 Table 资源写时逐字段
    相同（exit_code 读回为数，timed_out 为布尔）。退出条目由平台写，解不出时按产品缺陷抛出、不按截断处理（这里 exited_at 不是带时区的
    ISO 串，解析时刻的错误原样抛出）。"""
    at = datetime(2026, 11, 8, 10, 5, 1, tzinfo=timezone.utc)
    log = _log(["a", "b"])
    log.record_exit("a", 137, timed_out=True, reason="TaskFailedToStart: x", exited_at=at)
    [exit_rec] = [r.exited for r in log.records() if r.scope_id == "a"]
    assert (exit_rec.exit_code, exit_rec.timed_out, exit_rec.reason, exit_rec.exited_at) == (137, True, "TaskFailedToStart: x", at)
    stored = events_table.get_item(Key={"pk": events_pk("run-1", "a"), "seq": EXIT_SK})["Item"]
    assert stored == {"pk": "run-1#a", "seq": 10 ** 18, "item_type": "exit", "exit_code": 137, "timed_out": True,
                      "reason": "TaskFailedToStart: x", "exited_at": "2026-11-08T10:05:01+00:00"}
    # timed_out 显式写成假时解出假（平台写退出记录时省掉值为假的这一项，这里守住写了的情形）
    _put_raw("b", {"seq": {"N": str(EXIT_SK)}, "item_type": {"S": "exit"}, "exit_code": {"N": "0"}, "timed_out": {"BOOL": False}})
    [exit_b] = [r.exited for r in log.records() if r.scope_id == "b"]
    assert (exit_b.exit_code, exit_b.timed_out) == (0, False) and exit_b.timed_out is False
    _put_raw("b", {"seq": {"N": str(EXIT_SK)}, "item_type": {"S": "exit"}, "exit_code": {"N": "0"}, "exited_at": {"S": "不是时刻"}})
    # 确切类型是 ValueError，不是违约类型（EventProtocolViolation 是 ValueError 的子类）：解析时刻的错误原样抛出
    assert outcome(log.records) == Raised(ValueError, "Invalid isoformat string: '不是时刻'")


def test_the_exit_code_is_read_by_its_integer_value(events_table):
    """退出码按十进制的整数值读，与 seq、expires_at 同一种判法：同一个 100 写成 1E+2 或 100.0 都读成 100（真实的 DynamoDB 存储时规范化
    数值，替身原样存）。是否整数与读出的值都按精确的十进制值：2 的 53 次方加 1 逐位读回，小数部分超出浮点精度的取值也不是整数。不是整数的
    与类型不是 N 的按产品缺陷抛 ValueError：不是违约类型、不按截断处理，那一句写属性与实际的类型标记、不回显取值。"""
    cases = (("100", 100), ("1E+2", 100), ("100.0", 100), (str(2 ** 53 + 1), 2 ** 53 + 1))
    for i, (raw, _) in enumerate(cases):
        _put_raw(f"s{i}", {"seq": {"N": str(EXIT_SK)}, "item_type": {"S": "exit"}, "exit_code": {"N": raw}})
    assert [(r.kind, r.exited.exit_code) for r in _log([f"s{i}" for i in range(len(cases))]).records()] == [
        ("exit", code) for _, code in cases]
    for scope, value, tag in (("fraction", {"N": "1.5"}, "N"), ("beyond_float", {"N": "100.00000000000000000000000000000000001"}, "N"),
                              ("string", {"S": "100"}, "S")):
        _put_raw(scope, {"seq": {"N": str(EXIT_SK)}, "item_type": {"S": "exit"}, "exit_code": value})
        # 确切类型是 ValueError，不是违约类型（EventProtocolViolation 是 ValueError 的子类）
        assert outcome(_log([scope]).records) == Raised(ValueError, f"退出记录的 exit_code 属性须为整数，实际类型为 {tag}")


def test_the_timed_out_exit_record_reads_back_whole_as_written(events_table):
    """补写的判为超时的未知退出读回整份（ADR 0037 决策 7「机械护栏（暂不做）」的前提）：退出键上的条目恰是这几个属性，不带退出码与
    退出时刻。退出观察者与超时处置经 Lambda 写下的条目整份比对见 deploy_aws/tests/test_lambda_handlers.py 的
    test_the_exit_observer_writes_the_whole_exit_record 与 test_late_observer_rewrites_the_exit_record_from_describe_tasks_unchanged。"""
    assert _log(["lost"]).record_timed_out_if_absent("lost") is True
    assert events_table.get_item(Key={"pk": events_pk("run-1", "lost"), "seq": EXIT_SK}, ConsistentRead=True)["Item"] == {
        "pk": "run-1#lost", "seq": 10 ** 18, "item_type": "exit", "timed_out": True}


def test_the_exit_record_written_when_a_job_cannot_start_reads_back_whole_as_written(events_table, ddb_run_store):
    """推进步骤起 worker 失败时补写的退出记录读回整份（ADR 0037 决策 7「机械护栏（暂不做）」的前提）：tick 认领 a、经 CloudLauncher
    起 task 时 start_scope 抛错，退出键上的条目恰是这几个属性：退出码未知，不带 exit_code 属性（不写成哨兵）；不带超时标志；原因是
    「起 worker 失败：」接异常文本；退出时刻是失败时取的那一刻。"""
    from gherkai_core.adapters.cloud_launcher import CloudLauncher
    from gherkai_core.reconcile import tick

    class RefusingEngine:
        def start_scope(self, job):
            raise RuntimeError("RunTask placement failure")

    meta = _meta("a")
    ddb_run_store.create_run(meta, RunState(run_id="run-1", status=Status.PENDING, jobs={"a": JobState("a", Status.PENDING)},
                                            started_at="t0", high_water_mark=0))
    tick("run-1", meta, _log(["a"]), ddb_run_store, CloudLauncher(lambda name: RefusingEngine(), run_id="run-1"), 1,
         clock=lambda: datetime(2030, 1, 1, tzinfo=timezone.utc), result_store=_Results())
    assert events_table.get_item(Key={"pk": "run-1#a", "seq": 10 ** 18}, ConsistentRead=True)["Item"] == {
        "pk": "run-1#a", "seq": 10 ** 18, "item_type": "exit", "reason": "起 worker 失败：RunTask placement failure",
        "exited_at": "2030-01-01T00:00:00+00:00"}


def test_attributes_an_entry_does_not_know_leave_the_records_unchanged(events_table):
    """读 events 表的一方忽略条目上不认识的属性（ADR 0037 决策 7「读的一方」）：同一个 scope 的 worker 条目与退出键上的条目在另一个
    run 里各多两个属性（数值与 Map 各一个），全量读取交出的记录与不带这些属性的那个 run 相同，点查同样认到退出记录。条目的属性只有一层，
    Map 属性里的键不被读取。"""
    exit_attrs = {"seq": {"N": str(EXIT_SK)}, "item_type": {"S": "exit"}, "exit_code": {"N": "3"}, "timed_out": {"BOOL": True},
                  "reason": {"S": "TaskFailedToStart: x"}, "exited_at": {"S": "2026-11-08T10:05:01+00:00"}}
    extra = {"zz_written_by_a_later_release": {"M": {"k": {"N": "1"}}}, "zz_count": {"N": "7"}}
    for run_id, more in (("run-plain", {}), ("run-unknown", extra)):
        _put_raw("a", {**_raw_item("1", '{"type":"scope_started","scopeId":"a"}'), **more}, run_id=run_id)
        _put_raw("a", {**_raw_item("2", _step_body(0)), **more}, run_id=run_id)
        _put_raw("a", {**exit_attrs, **more}, run_id=run_id)
    plain = _log(["a"], run_id="run-plain").records()
    assert [r.kind for r in plain] == ["event", "event", "exit"], "前提：两条事件与一条退出记录都读出"
    assert _log(["a"], run_id="run-unknown").records() == plain
    assert _log(["a"], run_id="run-unknown").has_exit("a") is True


# ---------- CloudLauncher ----------

# tick 认领时算出的截止时刻（认领时刻加预算，以运行期限封顶），随 launch 交出；CloudLauncher 把它原样交给 arm。
_CUTOFF = datetime(2026, 11, 8, 10, 5, 0, 250000, tzinfo=timezone.utc)


def test_cloud_launcher_calls_start_scope():
    """CloudLauncher.launch → resolver 选 engine → start_scope（fire-and-forget，不轮询）。"""
    from gherkai_core.adapters.cloud_launcher import CloudLauncher

    class FakeEngine:
        def __init__(self): self.started = []
        def start_scope(self, job): self.started.append(job.scope_id); return "arn:task/x"

    eng = FakeEngine()
    CloudLauncher(lambda name: eng, run_id="run-1").launch(_job("a"), cutoff_at=_CUTOFF)
    assert eng.started == ["a"]


class _RecorderWatch:
    def __init__(self, raise_on_arm: bool = False):
        self.armed: list[tuple] = []
        self._raise = raise_on_arm

    def arm(self, run_id, scope_id, at):
        if self._raise:
            raise RuntimeError("scheduler down")
        self.armed.append((run_id, scope_id, at))


class _FakeStartEngine:
    def __init__(self): self.started = []
    def start_scope(self, job): self.started.append(job.scope_id)


def _launched(caplog, launcher, job):
    """launch 一次：返回（返回值或 `Raised`，这一次记下的全部日志）。日志每条是（logger 名, 级别名, 消息, 带着的异常的 `Raised` 或
    None）；cloud_launcher 的 logger 的级别在这一次里放到 DEBUG，它各级别的记录都收得到。"""
    import logging

    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="gherkai_core.adapters.cloud_launcher"):
        got = outcome(launcher.launch, job, cutoff_at=_CUTOFF)
    return got, [(r.name, r.levelname, r.getMessage(), Raised.of(r.exc_info[1]) if r.exc_info else None) for r in caplog.records]


def test_cloud_launcher_arms_timeout_watch(caplog):
    """每个 job 都有截止时刻 → launch 后 arm(run_id, scope_id, at)（ADR 0034「job timeout」节的云端后端一侧）：at 就是 tick 算出的
    截止时刻，原样转交，launcher 不再由预算推算，到点时刻也不按 arm 时刻。不记日志。"""
    from gherkai_core.adapters.cloud_launcher import CloudLauncher

    eng, watch = _FakeStartEngine(), _RecorderWatch()
    got = _launched(caplog, CloudLauncher(lambda name: eng, run_id="run-1", timeout_watch=watch), _job("a", timeout_s=60.0))
    assert (got, eng.started, watch.armed) == ((None, []), ["a"], [("run-1", "a", _CUTOFF)])


def test_cloud_launcher_arms_before_start_scope(caplog):
    """武装先于起 task（ADR 0034「job timeout」节 best-effort 边界）：launch 与其失败补偿双失败时，
    先建的 schedule 到点仍收敛——顺序倒过来（先 start 后 arm）双失败会失去最后兜底。不记日志。"""
    from gherkai_core.adapters.cloud_launcher import CloudLauncher

    order = []

    class OrderWatch:
        def arm(self, run_id, scope_id, at): order.append("arm")

    class OrderEngine:
        def start_scope(self, job): order.append("start")

    got = _launched(caplog, CloudLauncher(lambda name: OrderEngine(), run_id="run-1", timeout_watch=OrderWatch()),
                    _job("a", timeout_s=60.0))
    assert (got, order) == ((None, []), ["arm", "start"])


def test_cloud_launcher_launch_failure_still_armed_and_raises(caplog):
    """start_scope 抛异常：arm 已先行（schedule 在，双失败兜底生效）、异常照常冒泡（tick 靠它触发
    launch 失败补偿——不许被吞）。不记日志。"""
    from gherkai_core.adapters.cloud_launcher import CloudLauncher

    watch = _RecorderWatch()

    class BoomEngine:
        def start_scope(self, job): raise RuntimeError("RunTask placement failure")

    launcher = CloudLauncher(lambda name: BoomEngine(), run_id="run-1", timeout_watch=watch)
    # 武装已完成、不随 launch 失败丢失
    assert (_launched(caplog, launcher, _job("a", timeout_s=60.0)), watch.armed) == (
        (Raised(RuntimeError, "RunTask placement failure"), []), [("run-1", "a", _CUTOFF)])


def test_cloud_launcher_arm_failure_does_not_block_launch(caplog):
    """武装失败 best-effort（ADR 0034「job timeout」节边界）：不抛、task 已起——降级 tick 防御扫，记一条带着那个异常的警告。"""
    from gherkai_core.adapters.cloud_launcher import CloudLauncher

    eng = _FakeStartEngine()
    got = _launched(caplog, CloudLauncher(lambda name: eng, run_id="run-1", timeout_watch=_RecorderWatch(raise_on_arm=True)),
                    _job("a", timeout_s=60.0))
    assert (got, eng.started) == ((None, [(
        "gherkai_core.adapters.cloud_launcher", "WARNING",
        "这个 job 的超时看护没能设置好（不影响本次启动）：run=run-1 scope=a——超时改由后台巡检兜底收敛；若反复出现，按日志中的错误信息检查"
        "后端配置（常见原因是定时权限不足）",
        Raised(RuntimeError, "scheduler down"))]), ["a"])


def test_cloud_launcher_requires_run_id_and_warns_only_for_missing_watch(caplog):
    """run_id 是必给参数（漏传在构造时就报 TypeError）；「没有超时看护」的降级日志只对应 timeout_watch 为 None
    （推进 Lambda 的环境里缺建定时触发所需的配置）这一种情形，task 照常起。"""
    from gherkai_core.adapters.cloud_launcher import CloudLauncher

    assert outcome(CloudLauncher, lambda name: _FakeStartEngine()) == Raised(
        TypeError, "CloudLauncher.__init__() missing 1 required keyword-only argument: 'run_id'")
    eng = _FakeStartEngine()
    got = _launched(caplog, CloudLauncher(lambda name: eng, run_id="run-1"), _job("a", timeout_s=60.0))
    assert (got, eng.started) == ((None, [(
        "gherkai_core.adapters.cloud_launcher", "WARNING",
        "这个 job 没有超时看护：后端没有配置建定时触发所需的目标函数与执行角色（重新部署后端即可补上）——scope=a 截止时刻 "
        "2026-11-08T10:05:00.250000+00:00；超时仍由后台巡检兜底收敛，只是不如到点准时", None)]), ["a"])


# ---------- reconcile.tick 用 DDB 后端（与 local 对拍）----------

_T0 = datetime(2030, 1, 1, tzinfo=timezone.utc)  # 假墙钟（远早于 FAR_DEADLINE）

class _Results:
    """记下每次保存的判定存储替身：ids 是 (scope_id, 标识)，按保存的次序；按标识读回。"""

    def __init__(self) -> None:
        self.ids: list[tuple[str, str]] = []
        self._by_id: dict = {}

    def save_job_result(self, run_id, result_id, jr):
        self.ids.append((jr.scope_id, result_id))
        self._by_id[result_id] = jr

    def load_job_result(self, run_id, result_id):
        return self._by_id.get(result_id)


def test_tick_with_ddb_backend(events_table, ddb_run_store):
    """reconcile.tick 用 DdbEventLog + DynamoDBRunStore + CloudLauncher（fake engine）走通：起 job → 先存明细、再以终态写记下 job 的
    终态并点名那一份，run 随之成为终态 → 再推进读到既有终态即停。"""
    from gherkai_core.adapters.cloud_launcher import CloudLauncher
    from gherkai_core.reconcile import TickOutcome, tick

    meta = _meta("a")
    ddb_run_store.create_run(meta, RunState(
        run_id="run-1", status=Status.PENDING,
        jobs={"a": JobState("a", Status.PENDING)}, started_at="t0", high_water_mark=0))
    log = _log(["a"])

    class FakeEngine:
        def __init__(self): self.started = []
        def start_scope(self, job): self.started.append(job.scope_id)
    eng = FakeEngine()
    launcher = CloudLauncher(lambda name: eng, run_id="run-1")
    results = _Results()

    # tick1：起 a（认领 + launch）
    tick("run-1", meta, log, ddb_run_store, launcher, 1, clock=lambda: _T0, result_store=results)
    assert eng.started == ["a"]
    state = ddb_run_store.load_run_state("run-1")
    assert state.jobs["a"].status == Status.RUNNING
    # 本轮投影在认领之前（全 pending、不写 run 级），run 级由认领同一次写推进（ADR 0034 机制三「run 级状态只进不退」条①）
    assert state.status == Status.RUNNING

    # worker 事件 + 退出落表
    _passed_worker_events(events_table, "a")
    log.record_exit("a", 0)

    # tick2：投影把 a 写成 running（不写终态），终态写记下 a 的 passed 并点名存下的那一份，run 随之成为终态
    done = tick("run-1", meta, log, ddb_run_store, launcher, 1, clock=lambda: _T0 + timedelta(seconds=20),
                result_store=results)
    assert done.outcome is TickOutcome.COMMITTED and [sid for sid, _ in results.ids] == ["a"]
    state = ddb_run_store.load_run_state("run-1")
    assert (state.status, state.jobs["a"].status, state.jobs["a"].claimed_at, state.jobs["a"].result_id) == (
        Status.PASSED, Status.PASSED, instant_to_iso(_T0), results.ids[0][1])
    # 再 tick：读到既有终态即停，不再推演，也不再存明细
    assert tick("run-1", meta, log, ddb_run_store, launcher, 1, clock=lambda: _T0 + timedelta(seconds=30),
                result_store=results).outcome is TickOutcome.ENDED
    assert len(results.ids) == 1
    assert ddb_run_store.load_run_state("run-1").ended_at == instant_to_iso(_T0 + timedelta(seconds=20))


def test_ddb_record_exit_reason_roundtrip(events_table):
    """DDB 侧 reason 属性 omit-when-empty、records() 读回进 TaskExited.reason（观察者落哨兵时的用户可见归因）。"""
    log = _log(["a", "b"])
    log.record_exit("a", 255, reason="TaskFailedToStart: CannotPullContainerError")
    log.record_exit("b", 0)
    exits = {r.scope_id: r.exited for r in log.records() if r.kind == "exit"}
    assert exits["a"].exit_code == 255 and exits["a"].reason == "TaskFailedToStart: CannotPullContainerError"
    assert exits["b"].reason is None
    item = events_table.get_item(Key={"pk": events_pk("run-1", "b"), "seq": EXIT_SK})["Item"]
    assert "reason" not in item


def _expiry_setup(events_table, ddb_run_store):
    """云端后端上的到期情形：期限在 T0+100（停止启动的时刻是 T0+40），a 在 T0 认领并已结束，b 还没有启动。"""
    from gherkai_core.adapters.cloud_launcher import CloudLauncher
    from gherkai_core.reconcile import tick

    meta = _meta("a", "b", deadline_at=instant_to_iso(_T0 + timedelta(seconds=100)))
    ddb_run_store.create_run(meta, RunState(
        run_id="run-1", status=Status.PENDING,
        jobs={s: JobState(s, Status.PENDING) for s in ("a", "b")}, started_at="t0", high_water_mark=0))
    launcher = CloudLauncher(lambda name: _FakeStartEngine(), run_id="run-1")
    log = _log(["a", "b"])
    tick("run-1", meta, log, ddb_run_store, launcher, 1, clock=lambda: _T0, result_store=_Results())  # 起 a
    _passed_worker_events(events_table, "a")
    log.record_exit("a", 0)
    return meta, launcher


def test_expiry_commits_on_ddb(events_table, ddb_run_store):
    """云端后端上的到期：已过停止启动的时刻，最后一个执行中的 a 在这一轮得出结果，b 还没有启动。同一轮先以终态写记下 a 并点名它的那一份，
    再做到期的结束写：不认领 b，b 记 skipped 并带到期的说明、不点名，run 按取法记 aborted、带「已超过允许运行的时间」；结束写整体替换
    jobs 时带上 a 已有的点名（与本机对拍）。"""
    from gherkai_core.reconcile import TickOutcome, tick
    from gherkai_core.run_status import RUN_ENDINGS

    meta, launcher = _expiry_setup(events_table, ddb_run_store)
    log = _log(["a", "b"])
    results = _Results()
    done = tick("run-1", meta, log, ddb_run_store, launcher, 1, clock=lambda: _T0 + timedelta(seconds=41),
                result_store=results)
    assert done.outcome is TickOutcome.COMMITTED and [sid for sid, _ in results.ids] == ["a"]
    ending = RUN_ENDINGS["deadline"]
    state = ddb_run_store.load_run_state("run-1")
    assert (state.status, state.message, state.jobs["a"].status, state.jobs["b"].status, state.jobs["b"].message) == (
        Status.ABORTED, ending.run_message, Status.PASSED, Status.SKIPPED, ending.skipped_message)
    assert (state.jobs["a"].result_id, state.jobs["b"].result_id) == (results.ids[0][1], None)


def test_expiry_loses_to_a_claim_that_landed_after_the_read_on_ddb(events_table, ddb_run_store):
    """到期的结束写与认领并发（云端的条件写）：一个推进器读到「没有执行中的、仍有未启动的」之后，另一个推进器的认领落下——前者的结束写
    按写下时的运行态判断（以写入序号为条件、不成立即重读再算），那时已有 running 的 job，写不成；重读到 run 仍未结束，返回继续推进；
    run 没有结束、新认领的 job 仍是 running，同一轮得出结果的 a 已由终态写记下。"""
    from gherkai_core.reconcile import TickOutcome, tick

    meta, launcher = _expiry_setup(events_table, ddb_run_store)

    class _ClaimLandsAfterRead(DdbEventLog):
        landed = False

        def records(self):
            recs = super().records()
            if not self.landed:
                self.landed = ddb_run_store.try_claim_job("run-1", "b", claimed_at=instant_to_iso(_T0 + timedelta(seconds=39)))
            return recs

    log = _ClaimLandsAfterRead(_client(), _EVENTS_TABLE, "run-1", ["a", "b"])
    ticked = tick("run-1", meta, log, ddb_run_store, launcher, 1, clock=lambda: _T0 + timedelta(seconds=41),
                   result_store=_Results())

    assert log.landed is True
    assert ticked.outcome is TickOutcome.CONTINUE
    state = ddb_run_store.load_run_state("run-1")
    assert (state.status, state.claim_count, state.jobs["a"].status, state.jobs["b"].status, state.message) == (
        Status.RUNNING, 2, Status.PASSED, Status.RUNNING, None)


def test_commit_rejected_by_the_write_seq_names_the_same_id_after_rereading(aws, events_table, s3_result_store):
    """云端的终态写被写入序号挡下、重读再算之后写成：运行态里点名的仍是推进步骤这一轮存下的那一份的标识（重读再算用的是同一组
    JobState，不另生成标识、不另存一份；ADR 0030 决定三「被点名的那一份」条），按点名的标识从 S3 读回的正是 a 的那一份。固定先后：终态写
    读到 STATE 之后、发出条件写之前，另一个推进方认领了 b（包住被测表对象的 update_item，只在终态写里插一次）。"""
    from gherkai_core.adapters.cloud_launcher import CloudLauncher
    from gherkai_core.adapters.run_store.ddb import DynamoDBRunStore
    from gherkai_core.named_details import load_named_details
    from gherkai_core.reconcile import TickOutcome, tick

    table = aws["ddb"].Table(aws["table_name"])
    other = DynamoDBRunStore(aws["ddb"].Table(aws["table_name"]), jobs_objects=jobs_objects_for(aws))
    ccf = table.meta.client.exceptions.ConditionalCheckFailedException
    real_update = table.update_item
    log_of_writes: list[str] = []

    class _ArmedOnCommit(DynamoDBRunStore):
        armed = False

        def commit_job_states(self, run_id, job_states, *, ended_at):
            self.armed = True
            return super().commit_job_states(run_id, job_states, ended_at=ended_at)

    store = _ArmedOnCommit(table, jobs_objects=jobs_objects_for(aws))

    def update_item(**kwargs):
        if store.armed:
            store.armed = False
            assert other.try_claim_job("run-1", "b", claimed_at=instant_to_iso(_T0 + timedelta(seconds=5))) is True
            log_of_writes.append("other")
            try:
                resp = real_update(**kwargs)
            except ccf:
                log_of_writes.append("write-rejected")
                raise
            log_of_writes.append("write-ok")
            return resp
        if log_of_writes == ["other", "write-rejected"]:
            log_of_writes.append("reread-write")
        return real_update(**kwargs)

    table.update_item = update_item
    meta = _meta("a", "b")
    store.create_run(meta, RunState(run_id="run-1", status=Status.PENDING, started_at="t0", high_water_mark=0,
                                    jobs={s: JobState(s, Status.PENDING) for s in ("a", "b")}))
    log = _log(["a", "b"])
    launcher = CloudLauncher(lambda name: _FakeStartEngine(), run_id="run-1")
    saved: list[tuple[str, str]] = []

    class _Recording:
        def save_job_result(self, run_id, result_id, jr):
            saved.append((jr.scope_id, result_id))
            s3_result_store.save_job_result(run_id, result_id, jr)

    tick("run-1", meta, log, store, launcher, 1, clock=lambda: _T0, result_store=_Recording())  # 起 a
    _passed_worker_events(events_table, "a")
    log.record_exit("a", 0)

    ticked = tick("run-1", meta, log, store, launcher, 1, clock=lambda: _T0 + timedelta(seconds=20),
                   result_store=_Recording())

    assert ticked.outcome is TickOutcome.CONTINUE  # b 已被另一方认领：这一方的认领被挡下
    assert log_of_writes == ["other", "write-rejected", "reread-write"]
    (scope_id, result_id), = saved
    state = store.load_run_state("run-1")
    assert (state.jobs["a"].status, state.jobs["a"].result_id) == (Status.PASSED, result_id)
    assert (state.jobs["b"].status, state.jobs["b"].result_id) == (Status.RUNNING, None)
    details = load_named_details("run-1", state.jobs.values(), s3_result_store)
    assert list(details) == ["a"] and (details["a"].scope_id, details["a"].status) == ("a", Status.PASSED)


def test_two_advancers_claiming_a_job_at_the_same_instant_start_it_once(aws, events_table, ddb_run_store):
    """两个推进入口经推进步骤认领同一个 job，两方的墙钟相同，写下的认领时刻是同一微秒（ADR 0034 机制三「run 级状态只进不退」条④的
    「代价」一项）：被测一方读到 a 仍 pending、发出认领，第一次请求没有发到表、报成读超时；其间另一个推进入口完整推进一步，认领 a 并
    启动它。SDK 的重发被对方的认领挡下，SDK 报告重发过、带回的认领时刻与这次的相同，而认领标记是对方的：被测一方按没有认领到处理、不
    启动，a 只启动一次。数的是启动的次数：误认时认领计数同样是 1，a 却启动了两次。"""
    import boto3

    from gherkai_core.adapters.cloud_launcher import CloudLauncher
    from gherkai_core.adapters.run_store.ddb import DynamoDBRunStore
    from gherkai_core.reconcile import TickOutcome, tick
    from tests.test_ddb_run_store import _lose_before_reaching_the_table

    meta = _meta("a")
    ddb_run_store.create_run(meta, RunState(run_id="run-1", status=Status.PENDING, started_at="t0", high_water_mark=0,
                                            jobs={"a": JobState("a", Status.PENDING)}))
    engine = _FakeStartEngine()

    def advance(store):
        return tick("run-1", meta, _log(["a"]), store, CloudLauncher(lambda name: engine, run_id="run-1"), 1,
                    clock=lambda: _T0, result_store=_Results())

    other = DynamoDBRunStore(boto3.resource("dynamodb", region_name="us-east-1").Table(aws["table_name"]))
    other_outcomes: list = []
    _lose_before_reaching_the_table(ddb_run_store._table.meta.client,
                                    before_loss=lambda: other_outcomes.append(advance(other).outcome))

    assert advance(ddb_run_store).outcome is TickOutcome.CONTINUE

    assert other_outcomes == [TickOutcome.CONTINUE]
    assert engine.started == ["a"]
    state = ddb_run_store.load_run_state("run-1")
    assert (state.jobs["a"].status, state.jobs["a"].claimed_at, state.claim_count) == (
        Status.RUNNING, instant_to_iso(_T0), 1)


# ---------- tick 交回的事件流截断、仍在执行的 job（ADR 0034 机制三「run 级状态只进不退」条④；机制二「事件流截断」小节）----------

def _truncated_entries(scope_id: str) -> None:
    """worker 在这个 scope 写下一条正常的开始事件，再写一条事件体不是 JSON 的条目（条目形态合规）：读端在 seq 2 交出截断记录。"""
    _put_raw(scope_id, _raw_item("1", f'{{"type":"scope_started","scopeId":"{scope_id}"}}'))
    _put_raw(scope_id, _raw_item("2", "not json"))


def _cloud_launcher():
    from gherkai_core.adapters.cloud_launcher import CloudLauncher
    return CloudLauncher(lambda name: _FakeStartEngine(), run_id="run-1")


def test_tick_on_ddb_names_a_truncated_running_job_until_its_exit_record_arrives(events_table, ddb_run_store):
    """云端后端上：a 已认领、在执行，事件流截断、还没有退出记录；同一轮里只有 b 有结果。推进步骤返回继续推进，交回 a 在这一轮读到的运行态
    里的那一份（带认领时刻）；这一轮不为 a 存明细、不写它的终态，b 照常写下。a 的退出记录到了之后交回的集合为空，a 写成终态，run 随之
    成为终态。"""
    from gherkai_core.reconcile import TickOutcome, tick

    meta = _meta("a", "b")
    ddb_run_store.create_run(meta, RunState(run_id="run-1", status=Status.PENDING, started_at="t0", high_water_mark=0,
                                            jobs={s: JobState(s, Status.PENDING) for s in ("a", "b")}))
    log, launcher, results = _log(["a", "b"]), _cloud_launcher(), _Results()
    tick("run-1", meta, log, ddb_run_store, launcher, 2, clock=lambda: _T0, result_store=_Results())  # 起 a、b
    _truncated_entries("a")
    _passed_worker_events(events_table, "b")
    log.record_exit("b", 0)

    ticked = tick("run-1", meta, log, ddb_run_store, launcher, 2, clock=lambda: _T0 + timedelta(seconds=20),
                  result_store=results)

    assert ticked.outcome is TickOutcome.CONTINUE
    assert [(js.scope_id, js.status, js.claimed_at) for js in ticked.truncated_running] == [
        ("a", Status.RUNNING, instant_to_iso(_T0))]
    assert [sid for sid, _ in results.ids] == ["b"]
    state = ddb_run_store.load_run_state("run-1")
    assert (state.status, state.jobs["a"].status, state.jobs["a"].result_id) == (Status.RUNNING, Status.RUNNING, None)
    assert state.jobs["b"].status == Status.PASSED

    log.record_exit("a", 143)
    ticked = tick("run-1", meta, log, ddb_run_store, launcher, 2, clock=lambda: _T0 + timedelta(seconds=30),
                  result_store=results)

    assert ticked == (TickOutcome.COMMITTED, ())
    assert [sid for sid, _ in results.ids] == ["b", "a"]
    assert ddb_run_store.load_run_state("run-1").jobs["a"].status == Status.ERROR


def test_tick_on_ddb_does_not_name_a_job_claimed_between_its_two_reads(events_table, ddb_run_store):
    """推进步骤先读运行态、后读事件：b 在两次读之间被别的推进方认领、随即写下截断的事件流时，b 在这一轮读到的运行态里是 pending、不带
    认领时刻，不交出（宿主要据认领时刻重算截止时刻）；下一轮读到它在执行，才交出。"""
    from gherkai_core.reconcile import TickOutcome, tick

    meta = _meta("a", "b")
    ddb_run_store.create_run(meta, RunState(run_id="run-1", status=Status.PENDING, started_at="t0", high_water_mark=0,
                                            jobs={s: JobState(s, Status.PENDING) for s in ("a", "b")}))
    launcher = _cloud_launcher()
    tick("run-1", meta, _log(["a", "b"]), ddb_run_store, launcher, 1, clock=lambda: _T0, result_store=_Results())  # 起 a
    claimed_b = instant_to_iso(_T0 + timedelta(seconds=5))

    class _ClaimLandsBeforeTheEventRead(DdbEventLog):
        landed = False

        def records(self):
            if not self.landed:
                self.landed = ddb_run_store.try_claim_job("run-1", "b", claimed_at=claimed_b)
                _truncated_entries("b")
            return super().records()

    log = _ClaimLandsBeforeTheEventRead(_client(), _EVENTS_TABLE, "run-1", ["a", "b"])
    ticked = tick("run-1", meta, log, ddb_run_store, launcher, 1, clock=lambda: _T0 + timedelta(seconds=10),
                  result_store=_Results())

    assert log.landed is True
    assert ticked == (TickOutcome.CONTINUE, ())
    ticked = tick("run-1", meta, log, ddb_run_store, launcher, 1, clock=lambda: _T0 + timedelta(seconds=20),
                  result_store=_Results())
    assert [(js.scope_id, js.claimed_at) for js in ticked.truncated_running] == [("b", claimed_b)]


def test_tick_on_ddb_names_nothing_when_the_run_has_ended(events_table, ddb_run_store):
    """run 已是终态时推进步骤读到即返回，不读事件，交回的集合为空：事件表里仍有 a 截断、没有退出记录的事件流也一样。"""
    from gherkai_core.named_details import new_result_id
    from gherkai_core.reconcile import TickOutcome, tick

    meta = _meta("a")
    ddb_run_store.create_run(meta, RunState(run_id="run-1", status=Status.PENDING, started_at="t0", high_water_mark=0,
                                            jobs={"a": JobState("a", Status.PENDING)}))
    launcher = _cloud_launcher()
    log = _log(["a"])
    tick("run-1", meta, log, ddb_run_store, launcher, 1, clock=lambda: _T0, result_store=_Results())  # 起 a
    _truncated_entries("a")
    # 别的写入方先把 a 写成终态，run 随之结束
    ddb_run_store.commit_job_states("run-1", [JobState("a", Status.ERROR, claimed_at=instant_to_iso(_T0),
                                                       result_id=new_result_id())],
                                    ended_at=instant_to_iso(_T0 + timedelta(seconds=5)))

    ticked = tick("run-1", meta, log, ddb_run_store, launcher, 1, clock=lambda: _T0 + timedelta(seconds=10),
                  result_store=_Results())

    assert ticked == (TickOutcome.ENDED, ())
    assert [r.kind for r in log.records()] == ["event", "truncated"]  # 截断仍在表里：集合为空是因为读到终态即返回
