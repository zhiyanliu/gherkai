"""Lambda handler 测试（ADR 0034；后端各入口共用的闸与清扫见 ADR 0054 决策九）：退出观察者 _extract、两条流的记录解析、两个入口
共用的载荷分类、job 到点停止、闸、清扫与一批记录里各 run 的失败隔离。

事件格式解析用实际运行抓到的 ECS STOPPED event / DDB Stream event 形状；闸与清扫另有一组走 moto 内存表运行真 handler（各入口在
运行态不存在、已结束、读不出、提交记录不可用时的处理是行为契约，解析测不出来），ECS 用记录调用的替身。
真 Stream 触发 / 真 Fargate / 真 EventBridge 投递仍是 moto 之外的真实运行边界（绿≠对的证据边界）。

handler 源与本测试同住 provider 包（`gherkai_deploy_aws/lambdas/`，AWS 专属胶水，ADR 0037 决策 6）——测试不寄居
上游 runtime（ADR 0016 当年抽包的理由之一就是「handler 测试无处安身」）。经 sys.path 加那个目录——**摊平 import
是真实形态**：Lambda asset 把它们摊在 zip 根、作平级顶层模块（`exit_observer` 里 `from reconciler import …`
依赖此形态），故这里也按顶层模块 import、不走包路径。
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

import pytest

# 包内的 handler 源目录（tests/ 与 gherkai_deploy_aws/ 是兄弟目录）
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "gherkai_deploy_aws" / "lambdas"))

import exit_observer  # noqa: E402
import reconciler  # noqa: E402

# 整份出口的共用辅助在 cli/tests（与 _doc_rules.py 同样经 sys.path 复用）
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli" / "tests"))
from _exits import (  # noqa: E402,F401
    aws_requests, AwsRequest, call_exit, CallExit, cli_exit, Dir, Exit, File, file_ops, FileOp, json_doc, json_lines,
    lambda_exit, LambdaExit, Link, Logged, main_exit, matching, matching_text, outcome, parse_output, process_exit,
    Raised, Spawn, spawns, Table, Tree, tree, typed, WorkerExit,
)


# ---------- 退出观察者 _extract（从 STOPPED event detail 拿 run_id/scope_id/exit_code）----------

def _stopped_detail(run_id, scope_id, exit_code):
    """构造真实形状的 ECS STOPPED event detail（RunTask 注入的 env 原样在 overrides，已由实际运行抓到的事件证实）。"""
    return {
        "taskArn": "arn:aws:ecs:us-east-1:000000000000:task/gherkai-cluster/abc",
        "lastStatus": "STOPPED",
        "overrides": {"containerOverrides": [{"environment": [
            {"name": "JOB_S3_URI", "value": "s3://b/x.json"},
            {"name": "RUN_ID", "value": run_id},
            {"name": "SCOPE_ID", "value": scope_id},
        ]}]},
        "containers": [{"name": "novaact-worker", "exitCode": exit_code}],
    }


def test_extract_run_scope_exit():
    run_id, scope_id, exit_code, timed_out, reason, _at = exit_observer._extract(_stopped_detail("run-1", "a", 0))
    assert run_id == "run-1" and scope_id == "a" and exit_code == 0
    assert timed_out is False  # 普通退出（无超时哨兵）不误标
    assert reason is None  # 带码的退出不带平台归因（worker 自己的日志才是归因源）


def test_extract_nonzero_exit():
    _r, _s, exit_code, _t, _reason, _at = exit_observer._extract(_stopped_detail("run-1", "a", 137))
    assert exit_code == 137


def test_extract_missing_exitcode_becomes_platform_sentinel_with_reason(cloud_env):
    """container 缺 exitCode 表示容器没能开始运行（TaskFailedToStart）→ 落 PLATFORM_FAILED_EXIT 哨兵 + `stopCode: stoppedReason`
    归因（ADR 0034 机制二「退出码缺失」条）。曾写 None 当宽限态等下轮补——STOPPED 事件只来一次，run 会永久 wedge。哨兵是 255。
    经 handler 进入：返回值、打印的一行与写下的退出记录整份比对。"""
    detail = _stopped_detail("run-1", "a", 0)
    detail["containers"] = [{"name": "novaact-worker"}]  # 无 exitCode
    detail["stopCode"] = "TaskFailedToStart"
    detail["stoppedReason"] = "CannotPullContainerError: ref pull has been retried 1 time(s): not found"
    reason = "TaskFailedToStart: CannotPullContainerError: ref pull has been retried 1 time(s): not found"
    assert typed((lambda_exit(exit_observer.handler, {"detail": detail}, None), _exit_item(cloud_env))) == typed((
        LambdaExit({"ok": True, "run_id": "run-1", "scope_id": "a", "exit_code": 255, "timed_out": False, "reason": reason,
                    "exited_at": None},
                   [f"exit_observer: task_exited run=run-1 scope=a exit=255 timed_out=False exited_at=None reason='{reason}'"],
                   [], []),
        {"pk": "run-1#a", "seq": Decimal(10 ** 18), "item_type": "exit", "exit_code": Decimal(255), "reason": reason}))


def test_extract_missing_exitcode_without_any_reason_still_gets_sentinel(cloud_env):
    """连 stopCode/stoppedReason 都没有也不写 None：哨兵 + 占位归因，绝不留无码退出记录。经 handler 进入：返回值、打印的一行与写下的
    退出记录整份比对。"""
    detail = _stopped_detail("run-1", "a", 0)
    detail["containers"] = []
    assert typed((lambda_exit(exit_observer.handler, {"detail": detail}, None), _exit_item(cloud_env))) == typed((
        LambdaExit({"ok": True, "run_id": "run-1", "scope_id": "a", "exit_code": 255, "timed_out": False,
                    "reason": "平台未给出退出码与原因", "exited_at": None},
                   ["exit_observer: task_exited run=run-1 scope=a exit=255 timed_out=False exited_at=None reason='平台未给出退出码与原因'"],
                   [], []),
        {"pk": "run-1#a", "seq": Decimal(10 ** 18), "item_type": "exit", "exit_code": Decimal(255), "reason": "平台未给出退出码与原因"}))


def test_extract_missing_env_returns_none():
    """非 gherkai 起的 task（env 无 RUN_ID/SCOPE_ID）→ (None, None, ...)，handler 会跳过。"""
    detail = {"overrides": {"containerOverrides": [{"environment": []}]}, "containers": []}
    run_id, scope_id, _e, _t, _reason, _at = exit_observer._extract(detail)
    assert run_id is None and scope_id is None


def test_extract_timed_out_from_stopped_reason_sentinel():
    """stoppedReason 以超时哨兵开头（超时处置的 StopTask reason 原样出现于此）→ timed_out=True
    （ADR 0034「job timeout」节归因链：exit_observer 据此写 task_exited(timed_out=True)）。"""
    detail = _stopped_detail("run-1", "a", 143)
    detail["stoppedReason"] = f"{reconciler.TIMEOUT_STOP_SENTINEL}: scope exceeded 300s budget"
    _r, _s, exit_code, timed_out, _reason, _at = exit_observer._extract(detail)
    assert exit_code == 143 and timed_out is True
    # reason 不以哨兵开头的 StopTask（如人工停止）→ False
    detail["stoppedReason"] = "core requested stop"
    assert exit_observer._extract(detail)[3] is False


def test_only_a_stop_reason_that_starts_with_the_sentinel_counts_as_a_timeout_stop():
    """归因只认停止原因开头的超时哨兵（ADR 0034「job timeout」节「`timed_out`」条）：本模块写的三种超时停止原因都以它开头，观察者与
    超时处置都判为超时停止；哨兵只出现在句中（有人在产品之外停止 task、在说明里提到它）、前面多一个空格，以及清扫的停止原因与 ECS
    自己写的停止原因都不算。两处经同一个函数判断，结论相同。按「句中含哨兵」判断时，句中那一句会被记成超时停止。"""
    import types

    sentinel = reconciler.TIMEOUT_STOP_SENTINEL
    job = types.SimpleNamespace(timeout_s=300.0)
    at = _dt.datetime(2026, 11, 8, 10, 2, tzinfo=_dt.timezone.utc)
    own = [reconciler._stop_reason(None, None),
           reconciler._stop_reason(job, types.SimpleNamespace(by="budget", at=at)),
           reconciler._stop_reason(job, types.SimpleNamespace(by="deadline", at=at))]
    others = [f"manual stop by a maintainer; this is not a {sentinel}", f" {sentinel}: scope exceeded 300s budget",
              reconciler._SWEEP_STOP_REASON, "Essential container in task exited", ""]
    for reason, expected in [(r, True) for r in own] + [(r, False) for r in others]:
        detail = dict(_stopped_detail("run-1", "a", 137), stoppedReason=reason)
        assert reconciler.exit_from_task(detail)[1] is expected, reason
        assert exit_observer._extract(detail)[3] is expected, reason


def test_handler_skips_when_no_run_id():
    """handler 对缺 run_id 的事件返回 skipped（不崩、不误处理别的 cluster 负载）。"""
    assert typed(lambda_exit(exit_observer.handler, {"detail": {"overrides": {"containerOverrides": []}, "containers": []}},
                             None)) == typed(LambdaExit({"skipped": True}, ["exit_observer: 跳过（缺 run_id/scope_id）taskArn=None"], [], []))


# ---------- reconciler _written_scopes_from_stream（从 DDB Stream records 提取 run 与各 run 写到的 scope）----------

def _stream_record(pk, seq=1):
    """events 表上一次写入的流记录（只带键）：缺省是 worker 的第一条条目。"""
    return {"dynamodb": {"Keys": {"pk": {"S": pk}, "seq": {"N": str(seq)}}}}


def _exit_stream_record(run_id: str, scope_id: str):
    """退出记录的写入带来的那一条流记录：键是这个 scope 的退出键（保留的高位序号），与观察者写下的同一个键。"""
    from gherkai_core.adapters.fargate_engine import EXIT_SK, events_pk

    return _stream_record(events_pk(run_id, scope_id), seq=EXIT_SK)


def test_run_ids_single():
    assert reconciler._written_scopes_from_stream([_stream_record("run-1#features/x.feature:7")]) == {
        "run-1": frozenset({"features/x.feature:7"})}


def test_run_ids_dedup_multi_scope_same_run():
    """同 run 多 scope 的多条 stream record → 去重成一个 run（handler 每 run 推进一次），这个 run 写到的 scope 取并集：推进之后只为
    其中事件流截断的 job 停 task。"""
    records = [_stream_record("run-1#a"), _stream_record("run-1#b"), _stream_record("run-1#a")]
    assert reconciler._written_scopes_from_stream(records) == {"run-1": frozenset({"a", "b"})}


def test_run_ids_multi_run():
    assert reconciler._written_scopes_from_stream([_stream_record("run-1#a"), _stream_record("run-2#b")]) == {
        "run-1": frozenset({"a"}), "run-2": frozenset({"b"})}


def test_run_ids_skips_ttl_remove_records():
    """events 表 TTL 过期删除同样进 Stream（带 Keys 的 REMOVE 记录）→ 必须不算 run：它不携带新信息，不为它推进一次
    （推进方本次读到终态即返回）。"""
    removed = dict(_stream_record("run-1#a"), eventName="REMOVE")
    assert reconciler._written_scopes_from_stream([removed]) == {}
    # 混批：同批里的正常写入照常推进（别退化成「整批丢弃」）
    kept = dict(_stream_record("run-2#a"), eventName="INSERT")
    assert reconciler._written_scopes_from_stream([removed, kept]) == {"run-2": frozenset({"a"})}


def test_run_ids_keeps_modify_and_records_without_event_name():
    """只排除 REMOVE、**不做 INSERT 白名单**：events 虽只 PutItem，同键重写（超时处置直写的退出记录被迟到的
    观察者以真退出码/归因重写）在 Stream 上是 MODIFY，白名单会把这类携带新归因的写入静默滤掉；缺 eventName
    的记录形状同样照收。"""
    modified = dict(_stream_record("run-1#a"), eventName="MODIFY")
    assert reconciler._written_scopes_from_stream([modified]) == {"run-1": frozenset({"a"})}
    assert reconciler._written_scopes_from_stream([_stream_record("run-1#a")]) == {"run-1": frozenset({"a"})}


def test_run_ids_scope_with_colon_not_hash():
    """scope_id 含 : （feature:行号）但不含 #——只切 run_id#scope 的分隔。"""
    records = [_stream_record("20260719T04Z-abc#features/deterministic_step.feature:7")]
    assert reconciler._written_scopes_from_stream(records) == {
        "20260719T04Z-abc": frozenset({"features/deterministic_step.feature:7"})}


# ---------- kicker 对 runs 表流记录的分辨（ADR 0054 决策九第 1 条：按记录的种类，不按读到的状态）----------

def _runs_stream_record(run_id, *, event_name="INSERT", item_type="STATE", status_group="live"):
    """runs 表流记录的真实形状（NEW_IMAGE：Keys 与新映像，新映像带键属性）。status_group 为 None 时新映像不带这个属性。"""
    image = {"run_id": {"S": run_id}, "item_type": {"S": item_type}, "status": {"S": "pending"}}
    if status_group is not None:
        image["status_group"] = {"S": status_group}
    return {"eventName": event_name,
            "dynamodb": {"Keys": {"run_id": {"S": run_id}, "item_type": {"S": item_type}}, "NewImage": image}}


def _terminal_modify(run_id, status_group="passed"):
    """使 run 成为终态的那次写在流上的记录：STATE 条目的修改，新映像的状态分组不是 live。"""
    return _runs_stream_record(run_id, event_name="MODIFY", status_group=status_group)


def test_kicker_tells_the_state_insert_from_the_ending_write_by_the_record_kind():
    """kicker 按流记录的种类分辨两种写（ADR 0054 决策九第 1 条，ADR 0033 资源清单 13.）：STATE 条目的新建是新 run，STATE 条目的修改
    且新映像的状态分组不是 live 是使 run 成为终态的那次写；每种终态的分组值都算。"""
    records = [_runs_stream_record("run-1"), _terminal_modify("run-2"), _terminal_modify("run-3", "error")]
    assert typed(call_exit(reconciler._runs_from_runs_stream, records)) == typed(CallExit(
        {"run-1": "new-run", "run-2": "run-ended", "run-3": "run-ended"}, "", ""))


@pytest.mark.parametrize("order", ["insert-first", "modify-first"])
def test_kicker_takes_each_run_once_per_batch_and_the_new_run_kind_wins(order):
    """同一批里按 run 去重（ADR 0054 决策九第 2 条）：一个 run 的新建与终态写同在一批时只处理一次，按新建处理（新建一支同样先过闸，
    读到已结束即只清扫）。与两条记录的先后无关。"""
    records = [_runs_stream_record("run-1"), _terminal_modify("run-1")]
    if order == "modify-first":
        records.reverse()
    assert typed(call_exit(reconciler._runs_from_runs_stream, records)) == typed(CallExit({"run-1": "new-run"}, "", ""))


@pytest.mark.parametrize("record, logged", [
    pytest.param(_runs_stream_record("run-1", item_type="META"), "eventName='INSERT'，run='run-1'", id="meta-insert"),
    pytest.param(_runs_stream_record("run-1", event_name="MODIFY"), "eventName='MODIFY'，run='run-1'", id="live-modify"),
    pytest.param(_runs_stream_record("run-1", event_name="MODIFY", status_group=None), "eventName='MODIFY'，run='run-1'",
                 id="modify-without-group"),
    pytest.param(_runs_stream_record("run-1", event_name="MODIFY", item_type="META", status_group="passed"),
                 "eventName='MODIFY'，run='run-1'", id="meta-modify"),
    pytest.param({"eventName": "REMOVE", "dynamodb": {"Keys": {"run_id": {"S": "run-1"}, "item_type": {"S": "STATE"}}}},
                 "eventName='REMOVE'，run='run-1'", id="remove"),
    pytest.param({"eventName": "INSERT", "dynamodb": {"Keys": {}}}, "eventName='INSERT'，run=None", id="no-run-id"),
    pytest.param("不是记录", "eventName=None，run=None", id="not-a-dict"),
])
def test_kicker_skips_and_logs_a_stream_record_it_does_not_recognise(record, logged):
    """认不出的流记录（两条过滤本不放过的：META 的新建与修改、状态分组仍是 live 的修改、REMOVE、形态不对的）记一行日志、跳过，同一批里
    认得出的照常；不推进、不算失败。日志带上这条记录的 eventName 与 run 标识，取不到的写成 None。"""
    assert typed(call_exit(reconciler._runs_from_runs_stream, [record, _runs_stream_record("run-2")])) == typed(CallExit(
        {"run-2": "new-run"}, f"kicker: 跳过一条认不出的运行状态表流记录（{logged}）\n", ""))


# ---------- 两个入口的载荷分类（ADR 0034「推进器与触发源」第 2 条：按完整的外形认，分类只有一处、两个入口共用）----------

def _legal_payloads(stream_record) -> dict[str, dict]:
    """三种认得出的载荷各一份：流记录（带给定的一条记录）、job 到点停止、run 级定时触发（期限加 300 秒那一次）。"""
    return {"stream": {"Records": [stream_record]},
            "job-timeout": {"run_id": "run-1", "timeout_scope": "a"},
            "run-timer": {"run_id": "run-1", "run_timer": "overdue"}}


def _wrong_values(key: str) -> dict[str, object]:
    """换掉 key 的值时取的错值：错的类型、空串、null。Records 的对的类型是列表，另三个键是非空字符串；run_timer 另取一个认不出的种类。"""
    values = {"int": 7, "bool": True, "dict": {"S": "run-1"}, "empty": "", "null": None}
    values.update({"str": "run-1#a"} if key == "Records" else {"list": ["run-1"]})
    if key == "run_timer":
        values["unknown"] = "expiry"
    return values


def _with_keys(payload: dict, source: dict, keys: list[str]) -> dict[str, dict]:
    """把 source 里的 keys 并进 payload（payload 已有的键不变），id 后缀 → 载荷；并进 Records 时它分别取列表与非列表的值。"""
    merged = {**{k: source[k] for k in keys}, **payload}
    if "Records" not in keys:
        return {"": merged}
    return {f"(Records={i})": {**merged, "Records": v} for i, v in (("list", source["Records"]), ("int", 7), ("null", None))}


def _malformed_payloads(stream_record) -> list:
    """由三种认得出的载荷逐一变形生成的认不出的载荷（pytest.param，id 写明怎样变的）：加一个多余的键；把另两种载荷的键逐个并进来，
    再整份并进来，三种并在一起（Records 取列表与非列表）；把每个值换成错的类型、空串、null；去掉一个键。另加几种与三种都不沾边的：
    不是字典的、空字典、只有无关键的。同一个载荷只留一份。"""
    legal = _legal_payloads(stream_record)
    found: dict[str, object] = {}

    def add(variant_id: str, payload) -> None:
        if not any(payload == seen and type(payload) is type(seen) for seen in found.values()):
            found[variant_id] = payload

    for name, payload in legal.items():
        add(f"{name}+extra-key", {**payload, "source": "aws.scheduler"})
        for other_name, other in legal.items():
            new_keys = [k for k in other if k not in payload]
            if other_name == name or not new_keys:
                continue
            for key in new_keys:
                for suffix, merged in _with_keys(payload, other, [key]).items():
                    add(f"{name}+{other_name}.{key}{suffix}", merged)
            for suffix, merged in _with_keys(payload, other, new_keys).items():
                add(f"{name}+{other_name}{suffix}", merged)
        for key in payload:
            add(f"{name}-without-{key}", {k: v for k, v in payload.items() if k != key})
            for value_id, value in _wrong_values(key).items():
                add(f"{name}.{key}={value_id}", {**payload, key: value})
    everything = {k: v for p in legal.values() for k, v in p.items()}
    for suffix, merged in _with_keys({}, everything, list(everything)).items():
        add(f"all-three{suffix}", merged)
    for variant_id, payload in (("not-a-dict-list", ["run-1"]), ("not-a-dict-str", "run-1"), ("not-a-dict-null", None),
                                ("not-a-dict-int", 7), ("empty-dict", {}), ("unrelated-keys", {"test": "kick"})):
        add(variant_id, payload)
    return [pytest.param(p, id=i) for i, p in found.items()]


def test_the_three_recognised_payloads_classify_into_their_kind_and_values():
    """三种载荷按完整的外形认出，解析出的值取自载荷；与种类无关的字段为空。"""
    P, K = reconciler._Payload, reconciler._PayloadKind
    record = _runs_stream_record("run-1")
    legal = _legal_payloads(record)
    assert reconciler._classify_payload(legal["stream"]) == P(K.STREAM, records=[record])
    assert reconciler._classify_payload({"Records": []}) == P(K.STREAM, records=[])
    assert reconciler._classify_payload(legal["job-timeout"]) == P(K.JOB_TIMEOUT, run_id="run-1", scope_id="a")
    assert reconciler._classify_payload(legal["run-timer"]) == P(K.RUN_TIMER, run_id="run-1", timer="overdue")
    assert reconciler._classify_payload({"run_id": "run-1", "run_timer": "deadline"}) == P(K.RUN_TIMER, run_id="run-1",
                                                                                           timer="deadline")


def _assert_left_alone(label: str, out: str, assembled: list, advancer_calls: list, cloud_env, runs_before, fake_ecs,
                       recorded_schedules) -> None:
    """认不出的载荷：恰好记一行认不出的日志，没有装配后端、没有任何 AWS 调用（不读表、不起停 task、不建触发），runs 表一个属性没变。"""
    lines = out.splitlines()
    assert len(lines) == 1 and lines[0].startswith(f"{label}: 认不出的调用载荷"), lines
    assert assembled == [] and advancer_calls == [], (assembled, advancer_calls)
    assert _runs_items(cloud_env) == runs_before
    assert (fake_ecs.listed, fake_ecs.described, fake_ecs.stopped, fake_ecs.run_tasks) == ([], [], [], [])
    assert recorded_schedules.calls == []


def _seed_a_run_every_recognised_payload_would_change(cloud_env, fake_ecs, monkeypatch) -> tuple[list, list]:
    """建一个过了期限 401 秒的 run（a 在执行、它的 task 在列、b 还没有启动）：三种认得出的载荷交给入口都会读表、改动 runs 表的条目并
    停掉 a 的 task，期限加 300 秒那一次另把 run 结束。返回 runs 表此刻的全部条目与记下装配后端的列表。"""
    _seed_claimed_run(cloud_env, ["a"], pending=["b"], deadline_at=_iso_ago(401))
    fake_ecs.add("arn:task/a")
    assembled: list = []
    real = reconciler._backend
    monkeypatch.setattr(reconciler, "_backend", lambda: assembled.append(True) or real())
    return _runs_items(cloud_env), assembled


@pytest.mark.parametrize("payload", _malformed_payloads(_runs_stream_record("run-1")))
def test_kicker_logs_and_ignores_any_payload_not_exactly_of_a_recognised_shape(payload, cloud_env, fake_ecs,
                                                                               recorded_schedules, monkeypatch,
                                                                               _advancer_calls):
    """kicker 只认三种载荷，各按完整的外形（ADR 0034「推进器与触发源」第 2 条）：流记录 `{Records}`、job 到点停止
    `{run_id, timeout_scope}`、run 级定时触发 `{run_id, run_timer}`。由三种逐一变形得到的载荷（多一个键、几种外形混在一起、值的类型
    或取值不对、少一个键）与不是字典的载荷都认不出：记一行日志、正常返回，不装配后端、不读表、不推进、不抛出。run 是三种认得出的载荷
    都会改动的那一种（`_seed_a_run_every_recognised_payload_would_change`），按「有没有某个键」去认时这里的混合载荷会推进或结束它。
    这一次调用的出口整份比对：日志恰为认不出的一行，只带载荷的键（排序），不是字典时带它的类型；没有装配后端、没有任何 AWS 调用（不读表、
    不起停 task、不建触发），runs 表的条目不变。"""
    runs_before, assembled = _seed_a_run_every_recognised_payload_would_change(cloud_env, fake_ecs, monkeypatch)
    keys = sorted(payload) if isinstance(payload, dict) else type(payload).__name__

    got = lambda_exit(reconciler.kicker_handler, payload, None)

    assert typed((got, assembled, _advancer_calls, _runs_items(cloud_env), fake_ecs.listed, fake_ecs.described, fake_ecs.stopped,
                  fake_ecs.run_tasks, recorded_schedules.calls)) == typed((
                      LambdaExit({"ok": True, "runs": []}, [f"kicker: 认不出的调用载荷，不处理（键：{keys}）"], [], []),
                      [], [], runs_before, [], [], [], [], []))


@pytest.mark.parametrize("payload", [
    pytest.param({"run_id": "run-1", "timeout_scope": "a"}, id="job-timeout"),
    pytest.param({"run_id": "run-1", "run_timer": "deadline"}, id="deadline-timer"),
    pytest.param({"run_id": "run-1", "run_timer": "overdue"}, id="overdue-timer"),
] + _malformed_payloads(_stream_record("run-1#a")))
def test_reconciler_logs_and_ignores_every_payload_but_a_stream_batch(payload, cloud_env, fake_ecs, recorded_schedules,
                                                                       monkeypatch, _advancer_calls):
    """reconciler 只认流记录这一种（ADR 0034「推进器与触发源」第 2 条），与 kicker 共用同一处分类：两种定时触发的载荷与由三种逐一变形
    得到的载荷都记一行日志、正常返回，不装配后端、不读表、不推进。这一次调用的出口与边界上的记录整份比对，同 kicker 的那一条。"""
    runs_before, assembled = _seed_a_run_every_recognised_payload_would_change(cloud_env, fake_ecs, monkeypatch)
    keys = sorted(payload) if isinstance(payload, dict) else type(payload).__name__

    got = lambda_exit(reconciler.handler, payload, None)

    assert typed((got, assembled, _advancer_calls, _runs_items(cloud_env), fake_ecs.listed, fake_ecs.described, fake_ecs.stopped,
                  fake_ecs.run_tasks, recorded_schedules.calls)) == typed((
                      LambdaExit({"ok": True, "runs": []}, [f"reconciler: 认不出的调用载荷，不处理（键：{keys}）"], [], []),
                      [], [], runs_before, [], [], [], [], []))


def test_a_job_timeout_payload_with_a_non_list_records_starts_nothing(cloud_env, fake_ecs):
    """几种外形混在一起的载荷不按其中一种处理：期限之前的 run 收到 `{"Records": 7, "run_id", "timeout_scope"}`，没有认领、没有
    RunTask。同一个 run 随后收到这份载荷去掉 Records 之后的 job 到点停止，照常推进、认领并起 task（这里的 run 确实会被推进）。"""
    store = _seed_run(cloud_env["runs"])

    assert typed(lambda_exit(reconciler.kicker_handler, {"Records": 7, "run_id": "run-1", "timeout_scope": "a"}, None)) == typed(
        LambdaExit({"ok": True, "runs": []}, ["kicker: 认不出的调用载荷，不处理（键：['Records', 'run_id', 'timeout_scope']）"], [], []))
    assert store.load_run_state("run-1").jobs["a"].status == Status.PENDING
    assert fake_ecs.run_tasks == []

    assert typed(lambda_exit(reconciler.kicker_handler, {"run_id": "run-1", "timeout_scope": "a"}, None)) == typed(
        LambdaExit({"ok": True, "runs": ["run-1"]}, ["kicker: run run-1 advanced (not done)"], [], []))
    assert store.load_run_state("run-1").jobs["a"].status == Status.RUNNING and len(fake_ecs.run_tasks) == 1


def test_an_overdue_timer_payload_with_a_null_records_ends_nothing(cloud_env, fake_ecs):
    """过了期限 401 秒的 run 收到 `{"Records": null, "run_id", "run_timer": "overdue"}`：run 没有被结束、task 没有被停。同一个 run 随后
    收到去掉 Records 之后的期限加 300 秒那一次，照常结束它、停掉 task（这里的 run 确实会被结束）。"""
    store = _seed_claimed_run(cloud_env, ["a"], deadline_at=_iso_ago(401))
    fake_ecs.add("arn:task/a")

    assert typed(lambda_exit(reconciler.kicker_handler, {"Records": None, "run_id": "run-1", "run_timer": "overdue"}, None)) == typed(
        LambdaExit({"ok": True, "runs": []}, ["kicker: 认不出的调用载荷，不处理（键：['Records', 'run_id', 'run_timer']）"], [], []))
    state = store.load_run_state("run-1")
    assert (state.status, state.jobs["a"].status) == (Status.RUNNING, Status.RUNNING)
    assert fake_ecs.stopped == []

    assert typed(lambda_exit(reconciler.kicker_handler, {"run_id": "run-1", "run_timer": "overdue"}, None)) == typed(LambdaExit(
        {"ok": True, "runs": ["run-1"]}, ["overdue: run run-1 已超过允许运行的时间再过 5 分钟仍未结束，后端把它记为已结束；报告已生成",
                                          "sweep: run run-1：停掉仍在执行的 1 个 task"], [], []))
    assert store.load_run_state("run-1").status == Status.ABORTED
    assert fake_ecs.stopped == [
        {"cluster": "gherkai-cluster", "task": "arn:task/a", "reason": "gherkai: the run has ended; stopping its remaining task"}]


def test_the_inputs_written_into_the_timers_classify_back_to_what_was_written(cloud_env, fake_ecs, recorded_schedules):
    """定时触发写进 Input 的载荷与 kicker 认的外形一致（ADR 0034「推进器与触发源」第 2 条）：键名常量只有一组，生成载荷的两个函数与
    载荷分类各自写出键集，由这条往返用例绑在一起。kicker 收到 STATE 条目的新建，建两次 run 级定时触发、首轮推进认领 a 时建它的到点
    触发；三次实际写出的 Input 逐个交给分类，都认得出，解析出的值与写入的相同。scope 是带 `#`、中文与路径的用户文本时同样认得出、
    原样解析回来。"""
    import json

    P, K = reconciler._Payload, reconciler._PayloadKind

    def parsed(inputs: list[str]) -> list:
        out = []
        for text in inputs:
            payload = json.loads(text)
            got = reconciler._classify_payload(payload)
            if got.kind is K.JOB_TIMEOUT:
                assert payload == {"run_id": got.run_id, "timeout_scope": got.scope_id}, payload
            else:
                assert got.kind is K.RUN_TIMER and payload == {"run_id": got.run_id, "run_timer": got.timer}, payload
            out.append(got)
        return sorted(out, key=repr)

    _seed_run(cloud_env["runs"])
    assert typed(lambda_exit(reconciler.kicker_handler, {"Records": [_runs_stream_record("run-1")]}, None)) == typed(LambdaExit(
        {"ok": True, "runs": ["run-1"]}, ["kicker: run run-1 到允许运行的时间那一次的定时触发建好（2999-01-01T00:00:00+00:00）",
                                          "kicker: run run-1 允许运行的时间再过 5 分钟那一次的定时触发建好（2999-01-01T00:06:00+00:00）",
                                          "kicker: run run-1 advanced (not done)"], [], []))
    assert parsed([c["Target"]["Input"] for c in recorded_schedules.calls]) == sorted([
        P(K.RUN_TIMER, run_id="run-1", timer="deadline"), P(K.RUN_TIMER, run_id="run-1", timer="overdue"),
        P(K.JOB_TIMEOUT, run_id="run-1", scope_id="a")], key=repr)

    client = _FakeSchedulerClient()
    scope = "features/结账#流程/x.feature:7"
    reconciler.EventBridgeTimeoutWatch(_schedules(client)).arm("run-2", scope, _dt.datetime(2999, 1, 1, tzinfo=_dt.timezone.utc))
    assert parsed([c["Target"]["Input"] for c in client.calls]) == [P(K.JOB_TIMEOUT, run_id="run-2", scope_id=scope)]


# EventBridge Scheduler 投递时换掉的四个关键字与各自换成的值的样子（真实的 Scheduler 上实测，ADR 0034「推进器与触发源」第 2 条）
_SCHEDULER_KEYWORDS = {
    "<aws.scheduler.schedule-arn>": "arn:aws:scheduler:us-east-1:123456789012:schedule/g/n",
    "<aws.scheduler.scheduled-time>": "2999-01-01T00:00:00Z",
    "<aws.scheduler.execution-id>": "416b0c48-cd5a-45e0-93e2-70fb6e25ff41",
    "<aws.scheduler.attempt-number>": "1",
}


def _as_scheduler_delivers(input_text: str):
    """Scheduler 对 Input 文本做的事：四个关键字逐字换成这次投递的值（字符串值之内的同样替换），其余文本不动；Lambda 收到的是这段
    文本解析成的 JSON。"""
    import json

    for keyword, value in _SCHEDULER_KEYWORDS.items():
        input_text = input_text.replace(keyword, value)
    return json.loads(input_text)


@pytest.mark.parametrize("scope", [
    "<aws.scheduler.attempt-number>",
    "<aws.scheduler.schedule-arn>",
    "login<aws.scheduler.execution-id>",
    "features/<aws.scheduler.scheduled-time>.feature:2",
    "a\\<aws.scheduler.attempt-number>",
    "结账<b>c",
])
def test_a_scope_that_reads_like_a_scheduler_keyword_is_delivered_as_written(scope):
    """scope 标识里有 Scheduler 投递时会换掉的关键字时，送达的载荷仍是写入的那一份（ADR 0034「推进器与触发源」第 2 条）：写进 Input
    的文本里没有 `<`，替换无从命中，解析之后得回原值，分类认出的 scope 就是这个 job 的。不转义时送达的 scope 是换过的值，kicker 按它
    找不到这个 job、这一次不停它。"""
    client = _FakeSchedulerClient()
    reconciler.EventBridgeTimeoutWatch(_schedules(client)).arm("run-2", scope, _dt.datetime(2999, 1, 1, tzinfo=_dt.timezone.utc))
    [call] = client.calls
    text = call["Target"]["Input"]
    assert "<" not in text
    assert reconciler._classify_payload(_as_scheduler_delivers(text)) == reconciler._Payload(
        reconciler._PayloadKind.JOB_TIMEOUT, run_id="run-2", scope_id=scope)


@pytest.mark.parametrize("record", [
    pytest.param("run-1#a", id="not-a-dict"),
    pytest.param({"dynamodb": None}, id="no-dynamodb"),
    pytest.param({"dynamodb": {"Keys": None}}, id="keys-not-a-map"),
    pytest.param({"dynamodb": {"Keys": {"pk": None}}}, id="pk-not-a-map"),
    pytest.param({"dynamodb": {"Keys": {"pk": {"S": 5}}}}, id="pk-not-a-string"),
    pytest.param(_stream_record("run-1"), id="pk-without-a-scope"),
    pytest.param(_stream_record("#a"), id="pk-without-a-run-id"),
])
def test_reconciler_skips_and_logs_a_stream_record_it_does_not_recognise(record):
    """一批里外形不对的单条记录逐条跳过、记一行日志，同一批里认得出的照常（ADR 0034「推进器与触发源」第 2 条 reconciler 的口径）：
    不抛出（抛出会让流重试整批），也不静默丢掉（日志里看得出这条记录为什么没有带起推进）。这几条记录都不带 eventName，日志里写成 None。"""
    assert typed(call_exit(reconciler._written_scopes_from_stream, [record, _stream_record("run-2#a")])) == typed(CallExit(
        {"run-2": frozenset({"a"})}, "reconciler: 跳过一条认不出的事件表流记录（eventName=None）\n", ""))


# ---------- job timeout（ADR 0034「job timeout」节的云端后端一侧）----------

import datetime as _dt  # noqa: E402

from gherkai_core.adapters.event_log import SqliteEventLog  # noqa: E402
from gherkai_core.adapters.run_store.local import LocalRunStore  # noqa: E402
from gherkai_core.model import (Job, JobState, RunMeta, RunState, Scenario, Status, Step,  # noqa: E402
                                StepArgument)
from gherkai_core.wire import WORKER_PROTOCOL_VERSION  # noqa: E402


@pytest.fixture(autouse=True)
def _host_independent_filesystem_type(monkeypatch):
    """建 run 时的边界检查不依赖宿主的文件系统：把取文件系统类型的那一步换成本平台清单的第一项。这里测的是处理器的逻辑，
    报告目录落在哪种文件系统上由 core 的用例覆盖。"""
    from gherkai_core.adapters.run_store import run_dir

    allowed = run_dir.ALLOWED_FILESYSTEMS.get(sys.platform)
    if allowed:
        monkeypatch.setattr(run_dir, "filesystem_type", lambda fd: allowed[0])


class _ReleaseAtOnce:
    """建 run 用的锁持有者：收到持生命期锁的描述符即关闭（ADR 0030 决定四「持锁的描述符交给注入的持有者」条）。这里的用例只要
    `create_run` 写下的记录，本机的生命期锁不在测试范围内，所以不留着它，用例结束之后也没有打开的描述符。边界检查经上面的自动
    夹具取本平台清单的第一项。"""

    def hold(self, fd: int) -> None:
        os.close(fd)


class _FakeSchedulerClient:
    """create_schedule 记录器（含 exceptions.ConflictException 形状，兼容 boto3 client 异常访问路径）。"""

    class exceptions:  # noqa: N801 —— 模仿 boto3 client.exceptions 命名
        class ConflictException(Exception):
            pass

    def __init__(self, conflict: bool = False):
        self.calls: list[dict] = []
        self._conflict = conflict

    def create_schedule(self, **kw):
        if self._conflict:
            raise self.exceptions.ConflictException("exists")
        self.calls.append(kw)


def _schedules(client, *, group="gherkai-schedules", kicker="arn:k", role="arn:r"):
    """两族一次性定时触发共用的建立，Scheduler 客户端换成替身。"""
    return reconciler.OneTimeSchedules(client, kicker_arn=kicker, role_arn=role, group_name=group)


def test_timeout_watch_creates_one_time_schedule_in_the_schedule_group():
    """job 到点停止的触发建在专用 schedule group 里，名字不带 prefix（ADR 0033 资源清单 15.）：表达式 at()、FlexibleTimeWindow OFF、
    触发之后自动删除、目标是 kicker 加执行角色，载荷 `{run_id, timeout_scope}`；RetryPolicy 不传，取 Scheduler 的缺省。"""
    from gherkai_runtime import names

    client = _FakeSchedulerClient()
    kicker = "arn:aws:lambda:us-east-1:000000000000:function:gherkai-kicker"
    role = "arn:aws:iam::000000000000:role/gherkai-timeout-scheduler"
    watch = reconciler.EventBridgeTimeoutWatch(_schedules(client, kicker=kicker, role=role))
    watch.arm("run-1", "features/x.feature:7", _dt.datetime(2026, 11, 8, 10, 5, tzinfo=_dt.timezone.utc))
    assert len(client.calls) == 1
    kw = client.calls[0]
    assert kw["GroupName"] == "gherkai-schedules"
    assert kw["Name"] == names.job_timeout_schedule_name("run-1", "features/x.feature:7")  # 哈希名（scope_id 可含非法字符）
    assert kw["Name"].startswith("job-timeout-") and not kw["Name"].startswith("gherkai-")
    assert kw["ScheduleExpression"] == "at(2026-11-08T10:05:00)"
    assert kw["ActionAfterCompletion"] == "DELETE"  # 到点自动删（idle 零成本）
    assert kw["FlexibleTimeWindow"] == {"Mode": "OFF"}
    assert "RetryPolicy" not in kw
    import json as _json
    assert {k: v for k, v in kw["Target"].items() if k != "Input"} == {"Arn": kicker, "RoleArn": role}
    payload = _json.loads(kw["Target"]["Input"])
    assert payload == {"run_id": "run-1", "timeout_scope": "features/x.feature:7"}


def test_timeout_watch_at_is_the_given_cutoff():
    """at 取 core 传来的截止时刻本身，带秒、不取整到分钟（ADR 0034「job timeout」节「到点不早于 deadline」条①）：触发器不再自己
    由预算推算，arm 晚于认领不推后到点。at() 只收到秒，小数秒截去，差的那不到一秒由到点处置的复查补足；截止时刻带别的时区偏移时
    换算回 UTC（at() 不带时区后缀、按 UTC 解释）。"""
    client = _FakeSchedulerClient()
    watch = reconciler.EventBridgeTimeoutWatch(_schedules(client))
    watch.arm("run-1", "a", _dt.datetime.fromisoformat("2026-11-08T10:05:07.800000+00:00"))
    watch.arm("run-1", "b", _dt.datetime.fromisoformat("2026-11-08T18:01:37+08:00"))
    assert [c["ScheduleExpression"] for c in client.calls] == [
        "at(2026-11-08T10:05:07)", "at(2026-11-08T10:01:37)"]


def test_job_timeout_schedule_is_armed_at_the_cutoff_capped_by_the_run_deadline(tmp_path):
    """推进步骤认领时算出的截止时刻经 CloudLauncher 原样定为一次性定时触发的时刻（ADR 0054 决策二后台推进条「截止时刻与说明」）：
    认领时刻加预算早于运行期限时取前者，晚于期限时以期限封顶。真 tick、真 CloudLauncher、真触发器，只替换 Scheduler 客户端与
    起 task 的引擎；时刻带秒、小数秒截去。判定存储是临时目录里的本机文件存储（这一轮只认领、不存明细）。"""
    from gherkai_core.adapters.cloud_launcher import CloudLauncher
    from gherkai_core.adapters.result_store.local import LocalResultStore
    from gherkai_core.reconcile import tick

    claimed = _dt.datetime(2026, 11, 8, 10, 0, 0, 500000, tzinfo=_dt.timezone.utc)

    class _Engine:
        def start_scope(self, job):
            pass

    def armed_at(sub: str, deadline_at: str) -> str:
        job = Job(scope_id="a", scope_name="a", engine="novaact", timeout_s=300.0,
                  scenarios=(Scenario(id="a:1", name="s", steps=(Step(0, "Given", "x"),)),))
        meta = RunMeta(run_id="run-1", created_at="t0", jobs=(job,), deadline_at=deadline_at,
                       worker_protocol_version=WORKER_PROTOCOL_VERSION)
        store = LocalRunStore(tmp_path / sub, lock_holder=_ReleaseAtOnce())
        store.create_run(meta, RunState(run_id="run-1", status=Status.PENDING, jobs={"a": JobState("a", Status.PENDING)},
                                        started_at="t0", high_water_mark=0))
        client = _FakeSchedulerClient()
        watch = reconciler.EventBridgeTimeoutWatch(_schedules(client))
        launcher = CloudLauncher(lambda _name: _Engine(), run_id="run-1", timeout_watch=watch)
        tick("run-1", meta, SqliteEventLog(tmp_path / sub / "events.db"), store, launcher, 1, clock=lambda: claimed,
             result_store=LocalResultStore(tmp_path / sub))
        assert store.load_run_state("run-1").jobs["a"].status == Status.RUNNING
        [call] = client.calls
        return call["ScheduleExpression"]

    assert armed_at("budget", "2026-11-08T11:00:00+00:00") == "at(2026-11-08T10:05:00)"    # 认领时刻加 300 秒
    assert armed_at("deadline", "2026-11-08T10:03:20+00:00") == "at(2026-11-08T10:03:20)"  # 期限更早：以期限封顶


def test_timeout_watch_name_does_not_depend_on_the_prefix_or_the_scope_text():
    """触发名不带 prefix、长度固定：prefix 取上限 47 个字符时 group 名随之变长，触发名不变；scope_id 是很长的用户文本时名字仍是
    32 个字符、只含 schedule 名允许的字符（EventBridge Scheduler 的名字至多 64 个字符）。"""
    long_prefix = "a" * 46 + "-"
    long_scope = "features/很长的目录/" + "x" * 300 + ".feature:7"
    named = []
    for group in (f"{long_prefix}schedules", "gherkai-schedules"):
        client = _FakeSchedulerClient()
        reconciler.EventBridgeTimeoutWatch(_schedules(client, group=group)).arm(
            "run-1", long_scope, _dt.datetime(2026, 11, 8, 10, 1, tzinfo=_dt.timezone.utc))
        [call] = client.calls
        assert call["GroupName"] == group
        named.append(call["Name"])
    assert named[0] == named[1]
    assert len(named[0]) == 32 <= 64
    assert re.fullmatch(r"job-timeout-[0-9a-f]{20}", named[0])


def test_timeout_watch_conflict_is_idempotent():
    """同名已在（同 run+scope 重复 arm）→ ConflictException 吞掉视作已武装（幂等）。"""
    watch = reconciler.EventBridgeTimeoutWatch(_schedules(_FakeSchedulerClient(conflict=True)))
    watch.arm("run-1", "a", _dt.datetime(2026, 11, 8, 10, 1, tzinfo=_dt.timezone.utc))  # 不抛即过


@pytest.fixture
def timeout_built(monkeypatch):
    """构造 _handle_timeout 需要的 built 元组的函数：给定目录里的真 LocalRunStore，加 moto 内存表上的真 DdbEventLog（生产里云端超时
    处置用的正是它，见 `reconciler._assemble`）；meta 带 300 秒的 timeout 预算，运行期限缺省远在任何时刻之后、不起作用。每次构造建一张
    新的 events 表，同一条用例里的几次构造互不串扰。先盖假凭证、再 mock，绝不连真 AWS。"""
    import itertools

    import boto3
    from moto import mock_aws

    from gherkai_core.adapters.event_log import DdbEventLog

    for k, v in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing",
                 "AWS_SESSION_TOKEN": "testing", "AWS_DEFAULT_REGION": "us-east-1"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("AWS_ENDPOINT_URL", raising=False)
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name="us-east-1")
        tables = itertools.count()

        def build(root, *, status=Status.RUNNING, claimed_at=None, with_exit=False,
                  deadline_at="2999-01-01T00:00:00+00:00"):
            job = Job(scope_id="a", scope_name="a", engine="novaact", timeout_s=300.0,
                      scenarios=(Scenario(id="a:1", name="s", steps=(Step(0, "Given", "x"),)),))
            meta = RunMeta(run_id="run-1", created_at="t0", jobs=(job,), deadline_at=deadline_at,
                           worker_protocol_version=WORKER_PROTOCOL_VERSION)
            store = LocalRunStore(root, lock_holder=_ReleaseAtOnce())
            store.create_run(meta, RunState(
                run_id="run-1", status=Status.RUNNING,
                jobs={"a": JobState("a", status, claimed_at=claimed_at)},
                started_at="t0", high_water_mark=0))
            events = ddb.create_table(
                TableName=f"gherkai-events-{next(tables)}",
                KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"},
                           {"AttributeName": "seq", "KeyType": "RANGE"}],
                AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"},
                                      {"AttributeName": "seq", "AttributeType": "N"}],
                BillingMode="PAY_PER_REQUEST")
            log = DdbEventLog(boto3.client("dynamodb", region_name="us-east-1"), events.name, "run-1", ["a"])
            if with_exit:
                log.record_exit("a", 137)
            return meta, log, store, None, 1, None, None

        yield build


class _FakeEcs:
    """list_tasks/describe_tasks/stop_task/run_task 记录器。`task_arns` 是运行中的 task；`tasks` 是带状态的 task 描述
    （dict：arn / lastStatus / desiredStatus / exitCode? / stoppedReason? / stopCode? / executionStoppedAt? / stoppedAt? /
    scope_id? / started_by?——scope_id 缺省用构造时的 `scope_id`，给多 task 场景造出「只有一个匹配目标」；started_by 缺省是 run-1）。
    list_tasks 按 desiredStatus 与 startedBy 过滤（ECS 语义：正在停止/已停止的不在 RUNNING 列表里），每次调用的参数记进 `listed`；
    describe 返回带 SCOPE_ID env 的 overrides。stop_task 之后这个 task 的期望状态即为已停止，按「运行中」再列不出它（与真实的 ECS
    相同，ADR 0054 实测项 27）；对已停止的 task 照常成功返回。run_task 记下请求、返回一个新的 task。

    **两条真 ECS 上限照搬**（单页 100 与 tasks 硬上限 100，实现必须翻页 + 分批才过得去）：list_tasks 一页最多
    `PAGE` 条、给了 `maxResults` 则按它（仍夹在 `PAGE` 以内，同真 API）、还有下页就带 `nextToken`（本替身里
    就是页内偏移）；describe_tasks 收到超过 `PAGE` 个 ARN 直接抛，真 AWS 那边是 `InvalidParameterException`。
    每批 ARN 记进 `described` 供断言分批与「找到即停」。

    **DescribeTasks 响应的两种真实形态**（API 不承诺响应次序与请求相同，也不承诺每个 ARN 都取得到描述）：描述按请求的次序给出，
    `describe_reversed` 为真时倒过来；`undescribable` 里的 ARN 不给描述、进响应的 `failures`（reason 为 MISSING）。每次响应里描述的
    ARN 次序记进 `answered`。"""

    PAGE = 100

    def __init__(self, task_arns=(), scope_id="a", tasks=()):
        self._tasks = [{"arn": a, "lastStatus": "RUNNING", "desiredStatus": "RUNNING"} for a in task_arns] + list(tasks)
        self._scope_id = scope_id
        self.stopped: list[dict] = []
        self.described: list[list[str]] = []
        self.answered: list[list[str]] = []
        self.listed: list[dict] = []
        self.run_tasks: list[dict] = []
        self.describe_reversed = False
        self.undescribable: set[str] = set()

    def add(self, arn, *, started_by="run-1", desired="RUNNING", last="RUNNING", **extra):
        """加一个 task（缺省是 run-1 起的、运行中的）；extra 是 task 描述的其余字段（scope_id、exitCode 等，见类文档）。"""
        self._tasks.append({"arn": arn, "started_by": started_by, "desiredStatus": desired, "lastStatus": last, **extra})

    def list_tasks(self, **kw):
        self.listed.append(dict(kw))
        want = kw.get("desiredStatus", "RUNNING")
        by = kw.get("startedBy")
        arns = [t["arn"] for t in self._tasks
                if t.get("desiredStatus", "RUNNING") == want and (by is None or t.get("started_by", "run-1") == by)]
        start = int(kw.get("nextToken") or 0)
        # 页长按调用方给的 `maxResults` 走、夹到真上限：调小了就该翻更多页，替身照搬这条才测得出翻页逻辑
        # （当前实现不传它、靠真 ECS 默认 100，这里先把行为对齐，别让将来调小页长时偏差无声通过）。
        size = min(int(kw.get("maxResults") or self.PAGE), self.PAGE)
        page = arns[start:start + size]
        resp = {"taskArns": page}
        if start + size < len(arns):
            resp["nextToken"] = str(start + size)
        return resp

    def describe_tasks(self, **kw):
        if len(kw["tasks"]) > self.PAGE:
            raise AssertionError(f"DescribeTasks 一次最多 {self.PAGE} 个 ARN，收到 {len(kw['tasks'])} 个")
        self.described.append(list(kw["tasks"]))
        by_arn = {t["arn"]: t for t in self._tasks}
        out, failures = [], []
        for arn in kw["tasks"]:
            t = by_arn.get(arn)
            if t is None or arn in self.undescribable:
                failures.append({"arn": arn, "reason": "MISSING"})
                continue
            container = {"name": "novaact-worker"}
            if t.get("exitCode") is not None:
                container["exitCode"] = t["exitCode"]
            scope_id = t.get("scope_id", self._scope_id)
            d = {"taskArn": t["arn"], "lastStatus": t.get("lastStatus", "RUNNING"),
                 "desiredStatus": t.get("desiredStatus", "RUNNING"), "containers": [container],
                 "overrides": {"containerOverrides": [{"environment": [{"name": "SCOPE_ID", "value": scope_id}]}]}}
            for k in ("stoppedReason", "stopCode", "executionStoppedAt", "stoppedAt"):
                if t.get(k):
                    d[k] = t[k]
            out.append(d)
        if self.describe_reversed:
            out.reverse()
        self.answered.append([d["taskArn"] for d in out])
        return {"tasks": out, "failures": failures}

    def stop_task(self, **kw):
        self.stopped.append(kw)
        for t in self._tasks:
            if t["arn"] == kw["task"]:
                t["desiredStatus"] = "STOPPED"
        return {}

    def run_task(self, **kw):
        self.run_tasks.append(kw)
        arn = f"arn:task/started-{len(self.run_tasks)}"
        self.add(arn, started_by=kw.get("startedBy"))
        return {"tasks": [{"taskArn": arn}], "failures": []}


def _stopped_filler(n, *, exit_code=0):
    """n 个「别的 scope」的已停止 task——用来把 ListTasks 的 STOPPED 列表撑过一页。"""
    return [{"arn": f"arn:task/stopped-{i}", "lastStatus": "STOPPED", "desiredStatus": "STOPPED",
             "exitCode": exit_code, "scope_id": f"other-{i}"} for i in range(n)]


def test_handle_timeout_stops_matching_task(timeout_built, tmp_path, monkeypatch):
    """仍 running + task 运行中 → StopTask(reason 以哨兵开头) → 让 STOPPED→exit_observer 既有链收敛（单一真源）。"""
    monkeypatch.setenv("CLUSTER", "test-cluster")
    ecs = _FakeEcs(task_arns=["arn:task/1"])
    r = reconciler._handle_timeout("run-1", "a", timeout_built(tmp_path), ecs_client=ecs)
    assert r == "stopped"
    assert len(ecs.stopped) == 1
    assert ecs.stopped[0]["reason"].startswith(reconciler.TIMEOUT_STOP_SENTINEL)
    assert ecs.stopped[0]["task"] == "arn:task/1"


def test_handle_timeout_noop_when_job_terminal(timeout_built, tmp_path, monkeypatch):
    """到点时 job 已终态（正常运行结束）→ 幂等 no-op（不碰 ECS——schedule 到点即删，双方零残留）。"""
    monkeypatch.setenv("CLUSTER", "test-cluster")
    ecs = _FakeEcs(task_arns=["arn:task/1"])
    r = reconciler._handle_timeout("run-1", "a", timeout_built(tmp_path, status=Status.PASSED), ecs_client=ecs)
    assert r == "noop-not-running" and ecs.stopped == []


def test_handle_timeout_noop_when_exit_in_flight(timeout_built, tmp_path, monkeypatch):
    """退出记录已在（投影在途）→ 不动手，让既有链收敛（不覆盖真退出记录——被拒方案护栏）。"""
    monkeypatch.setenv("CLUSTER", "test-cluster")
    ecs = _FakeEcs(task_arns=["arn:task/1"])
    r = reconciler._handle_timeout("run-1", "a", timeout_built(tmp_path, with_exit=True), ecs_client=ecs)
    assert r == "noop-exit-in-flight" and ecs.stopped == []


def test_handle_timeout_converges_directly_when_task_gone(timeout_built, tmp_path, monkeypatch):
    """task 无踪且无退出记录（STOPPED 事件丢投等）→ 补写一条判为超时的未知退出收敛：退出码未知、带超时标志、没有可观察的退出
    时刻（「到点 invoke 顺带兜事件丢投」的落点）。"""
    monkeypatch.setenv("CLUSTER", "test-cluster")
    built = timeout_built(tmp_path, claimed_at="2026-08-13T00:00:00Z")
    r = reconciler._handle_timeout("run-1", "a", built, ecs_client=_FakeEcs(task_arns=[]))
    assert r == "converged-directly"
    exits = [rec for rec in built[1].records() if rec.kind == "exit"]
    assert len(exits) == 1
    assert (exits[0].exited.exit_code, exits[0].exited.timed_out, exits[0].exited.exited_at) == (None, True, None)


def test_handle_timeout_pages_task_lists_and_batches_describe(timeout_built, tmp_path, monkeypatch):
    """STOPPED task 多于一页时也要定位到运行中的目标：ListTasks 翻页取全、DescribeTasks 每批不超上限、命中即停。

    ECS 保留已停止的 task 约 1 小时，故一个大 run 的 STOPPED 列表轻易超过单页 100 条；只取首页会把仍在运行的
    目标判成「无踪」，把一个正常运行的 job 误判成超时。
    """
    monkeypatch.setenv("CLUSTER", "test-cluster")
    ecs = _FakeEcs(task_arns=["arn:task/1"], tasks=_stopped_filler(120))
    r = reconciler._handle_timeout("run-1", "a", timeout_built(tmp_path), ecs_client=ecs)
    assert r == "stopped"
    assert ecs.stopped and ecs.stopped[0]["task"] == "arn:task/1"
    assert all(len(batch) <= _FakeEcs.PAGE for batch in ecs.described)
    assert len(ecs.described) == 1  # 目标在首批就命中 → 不再往下 describe


def test_handle_timeout_finds_stopped_target_on_second_page(timeout_built, tmp_path, monkeypatch):
    """目标落在 STOPPED 列表第二页、且没有退出记录 → 仍按 DescribeTasks 落它的真退出码，不臆造超时。"""
    monkeypatch.setenv("CLUSTER", "test-cluster")
    target = {"arn": "arn:task/target", "lastStatus": "STOPPED", "desiredStatus": "STOPPED", "exitCode": 7}
    ecs = _FakeEcs(tasks=_stopped_filler(100) + [target])
    built = timeout_built(tmp_path)
    r = reconciler._handle_timeout("run-1", "a", built, ecs_client=ecs)
    assert r == "converged-from-describe"
    exits = [rec for rec in built[1].records() if rec.kind == "exit"]
    assert len(exits) == 1 and exits[0].exited.exit_code == 7 and exits[0].exited.timed_out is False
    assert all(len(batch) <= _FakeEcs.PAGE for batch in ecs.described)


# ---------- 到点处置先复查 deadline（ADR 0034「job timeout」节「到点不早于 deadline」条②）----------
# Scheduler 只承诺 60 秒精度，带秒的 at() 可能在 deadline 所在那一分钟的开头触发。下面几条的 job 在 10:00:00 被
# claim、预算 300 秒（`timeout_built`），截止时刻是 10:05:00（运行期限远在其后）；时钟与等待经 now_fn / sleep_fn 注入。

_CLAIMED = "2026-11-08T10:00:00+00:00"


class _Clock:
    """注入 `_handle_timeout` 的时钟与等待：sleep 推进时钟、记下每次等了多久，可选在等待期间执行一个动作。rewind_s 依次给出每次
    等待期间系统时钟被回拨的秒数（缺省不回拨）；advance=False 时墙钟不随等待前进（出故障的系统时钟）。等待次数超过
    `MAX_SLEEPS` 即断言失败：被测的等待循环不收敛时测试报错，而不是一直等下去。"""

    MAX_SLEEPS = 1000

    def __init__(self, now: str, during_sleep=None, rewind_s=(), advance=True):
        self.t = _dt.datetime.fromisoformat(now)
        self.slept: list[float] = []
        self._during_sleep = during_sleep
        self._rewind_s = list(rewind_s)
        self._advance = advance

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.slept.append(seconds)
        if len(self.slept) > self.MAX_SLEEPS:
            raise AssertionError(f"等待了 {len(self.slept)} 次仍未返回，等待循环不收敛")
        if self._advance:
            self.t += _dt.timedelta(seconds=seconds)
        if self._rewind_s:
            self.t -= _dt.timedelta(seconds=self._rewind_s.pop(0))
        if self._during_sleep is not None:
            self._during_sleep()


def test_handle_timeout_waits_until_deadline_when_triggered_early(timeout_built, tmp_path, monkeypatch):
    """触发早于 deadline、剩余不超过 60 秒 → 先等到 deadline、重读状态，再停 task；等待期间尚未动 ECS。等满剩余的 45 秒醒来时读到的
    恰好是截止时刻本身，还不算已到（已到指严格晚于），再等一个固定的短时长（1 秒），读到晚于截止时刻才停 task。日志逐行说明两次等待与
    这次停止。"""
    monkeypatch.setenv("CLUSTER", "test-cluster")
    ecs = _FakeEcs(task_arns=["arn:task/1"])
    stopped_during_wait: list[list] = []
    clock = _Clock("2026-11-08T10:04:15+00:00", during_sleep=lambda: stopped_during_wait.append(list(ecs.stopped)))
    got = call_exit(reconciler._handle_timeout, "run-1", "a", timeout_built(tmp_path, claimed_at=_CLAIMED), ecs_client=ecs,
                    now_fn=clock.now, sleep_fn=clock.sleep)
    assert typed((got, ecs.stopped, clock.slept, stopped_during_wait)) == typed((
        CallExit("stopped", ("timeout-wait: run=run-1 scope=a 定时触发早于截止时刻 45.0 秒，等到那时再处理\n"
                             "timeout-wait: run=run-1 scope=a 读到的时刻恰好是截止时刻、还没有过，再等 1 秒\n"
                             "timeout-stop: run=run-1 scope=a task=arn:task/1（job 的墙钟预算用尽）\n"), ""),
        [{"cluster": "test-cluster", "task": "arn:task/1", "reason": "gherkai-job-timeout: scope exceeded 300s budget"}],
        [45.0, 1.0],  # 等到 deadline，恰好读到 deadline 时再等一次
        [[], []]))    # 停 task 发生在两次等待都完成之后
    assert clock.now() > _dt.datetime.fromisoformat("2026-11-08T10:05:00+00:00")


@pytest.mark.parametrize("now, slept, waited", [
    ("2026-11-08T10:05:00+00:00", [1.0], "timeout-wait: run=run-1 scope=a 读到的时刻恰好是截止时刻、还没有过，再等 1 秒\n"),
    ("2026-11-08T10:05:00.000001+00:00", [], ""),
], ids=["exactly-at-the-cutoff", "one-microsecond-after"])
def test_handle_timeout_stops_only_after_reading_a_time_strictly_later_than_the_cutoff(timeout_built, tmp_path, monkeypatch, now, slept,
                                                                                       waited):
    """已到指读到的墙钟严格晚于截止时刻，与本机启动器的检查、投影比较退出时刻的取法相同（ADR 0054 决策二「已过」的定义）。触发时
    读到的恰好是截止时刻 10:05:00：不停 task，再等一个固定的短时长（1 秒），醒来读到晚于截止时刻才停；晚 1 微秒即已到，不等待、直接停。"""
    monkeypatch.setenv("CLUSTER", "test-cluster")
    ecs = _FakeEcs(task_arns=["arn:task/1"])
    stopped_during_wait: list[list] = []
    clock = _Clock(now, during_sleep=lambda: stopped_during_wait.append(list(ecs.stopped)))
    got = call_exit(reconciler._handle_timeout, "run-1", "a", timeout_built(tmp_path, claimed_at=_CLAIMED), ecs_client=ecs,
                    now_fn=clock.now, sleep_fn=clock.sleep)
    assert typed((got, ecs.stopped, clock.slept, stopped_during_wait)) == typed((
        CallExit("stopped", waited + "timeout-stop: run=run-1 scope=a task=arn:task/1（job 的墙钟预算用尽）\n", ""),
        [{"cluster": "test-cluster", "task": "arn:task/1", "reason": "gherkai-job-timeout: scope exceeded 300s budget"}],
        slept,
        [[] for _ in slept]))  # 等待期间没有停 task


def test_handle_timeout_does_not_loop_forever_when_the_clock_stays_at_the_cutoff(timeout_built, tmp_path, monkeypatch):
    """墙钟停在截止时刻、等待之后不前进（出故障的系统时钟）：每次醒来读到的都恰好是截止时刻、都不算已到。各次等待计入同一份等待额度
    （60 秒），每次等 1 秒、各记一行，额度用完即不停 task、不写退出记录，返回 skip-early 并打一行诊断，不在循环里一直等下去。"""
    monkeypatch.setenv("CLUSTER", "test-cluster")
    ecs = _FakeEcs(task_arns=["arn:task/1"])
    built = timeout_built(tmp_path, claimed_at=_CLAIMED)
    clock = _Clock("2026-11-08T10:05:00+00:00", advance=False)
    got = call_exit(reconciler._handle_timeout, "run-1", "a", built, ecs_client=ecs, now_fn=clock.now, sleep_fn=clock.sleep)
    assert typed((got, ecs.stopped, ecs.described, built[1].has_exit("a"), clock.slept)) == typed((
        CallExit("skip-early", "timeout-wait: run=run-1 scope=a 读到的时刻恰好是截止时刻、还没有过，再等 1 秒\n" * 60
                 + ("timeout-skip: run=run-1 scope=a 读到的时刻恰好是截止时刻（job 的墙钟预算用尽），已等过 60 秒仍未到（读到的恰好是截止"
                    "时刻），本次调用的等待额度只剩 0 秒；本次不停止，过了截止时刻后由之后的推进检查收尾\n"), ""),
        [], [], False, [1.0] * 60))


@pytest.mark.parametrize("stuck_at", ["2026-11-08T10:04:59.999999+00:00", "2026-11-08T10:04:59.999000+00:00",
                                      "2026-11-08T10:04:59.500000+00:00"])
def test_handle_timeout_wait_count_is_bounded_wherever_the_clock_is_stuck(timeout_built, tmp_path, monkeypatch, stuck_at):
    """墙钟停在截止时刻之前不到一秒的位置：每次等待至少是固定量，等待次数不超过额度除以固定量，用完即不停 task、返回 skip-early。
    按剩余时长等待的话，剩余越小循环次数越多，每次醒来都要重读 job 状态与退出记录。"""
    monkeypatch.setenv("CLUSTER", "test-cluster")
    ecs = _FakeEcs(task_arns=["arn:task/1"])
    built = timeout_built(tmp_path, claimed_at=_CLAIMED)
    clock = _Clock(stuck_at, advance=False)
    r = reconciler._handle_timeout("run-1", "a", built, ecs_client=ecs, now_fn=clock.now, sleep_fn=clock.sleep)
    assert r == "skip-early"
    assert ecs.stopped == [] and built[1].has_exit("a") is False
    assert all(s >= reconciler._TIE_WAIT_S for s in clock.slept)
    assert len(clock.slept) <= reconciler._EARLY_WAIT_MAX_S / reconciler._TIE_WAIT_S
    assert sum(clock.slept) <= reconciler._EARLY_WAIT_MAX_S


def test_handle_timeout_disposes_at_once_when_deadline_passed(timeout_built, tmp_path, monkeypatch):
    """触发时 deadline 已过（Scheduler 在那一分钟内偏晚）→ 不等待、直接处置。"""
    monkeypatch.setenv("CLUSTER", "test-cluster")
    ecs = _FakeEcs(task_arns=["arn:task/1"])
    clock = _Clock("2026-11-08T10:05:20+00:00")
    r = reconciler._handle_timeout("run-1", "a", timeout_built(tmp_path, claimed_at=_CLAIMED), ecs_client=ecs,
                                   now_fn=clock.now, sleep_fn=clock.sleep)
    assert r == "stopped" and len(ecs.stopped) == 1 and clock.slept == []


def test_handle_timeout_skips_when_triggered_more_than_a_minute_early(timeout_built, tmp_path, monkeypatch):
    """剩余超过 60 秒（早于 Scheduler 的文档精度）→ 不等待、不处置、不碰 ECS，打一行诊断；宁可不处置也不提前处置，
    保护交给防御扫与之后的推进。"""
    monkeypatch.setenv("CLUSTER", "test-cluster")
    ecs = _FakeEcs(task_arns=["arn:task/1"])
    built = timeout_built(tmp_path, claimed_at=_CLAIMED)
    clock = _Clock("2026-11-08T10:03:30+00:00")
    got = call_exit(reconciler._handle_timeout, "run-1", "a", built, ecs_client=ecs, now_fn=clock.now, sleep_fn=clock.sleep)
    assert typed((got, ecs.stopped, ecs.described, clock.slept, built[1].has_exit("a"))) == typed((
        CallExit("skip-early", ("timeout-skip: run=run-1 scope=a 离截止时刻（job 的墙钟预算用尽）还有 90 秒，早于定时服务承诺的触发精度；"
                                "本次不停止，过了截止时刻后由之后的推进检查收尾\n"), ""),
        [], [], [], False))


def test_handle_timeout_skips_when_the_invocation_cannot_wait_long_enough(timeout_built, tmp_path, monkeypatch):
    """剩余虽在 60 秒内、却超过本次调用可等的秒数（kicker 按 Lambda 剩余时间给出）→ 同样不处置：等不到 deadline 就动手
    即是提前处置。"""
    monkeypatch.setenv("CLUSTER", "test-cluster")
    ecs = _FakeEcs(task_arns=["arn:task/1"])
    clock = _Clock("2026-11-08T10:04:20+00:00")
    r = reconciler._handle_timeout("run-1", "a", timeout_built(tmp_path, claimed_at=_CLAIMED), ecs_client=ecs,
                                   wait_budget_fn=lambda: 20.0, now_fn=clock.now, sleep_fn=clock.sleep)
    assert r == "skip-early" and ecs.stopped == [] and clock.slept == []


def test_handle_timeout_samples_the_wait_budget_after_the_state_reads(timeout_built, tmp_path, monkeypatch):
    """等待额度临睡前才采样：复查前的读取慢时，已花掉的时间不再算进可等的额度。Lambda 剩余 70 秒、离 deadline 50 秒、
    一次读取 25 秒——提前采样会批准再等 25 秒、等完只剩 20 秒（低于处置预留）；临睡采样得到 15 秒的额度，等不到 deadline 即不处置。"""
    monkeypatch.setenv("CLUSTER", "test-cluster")
    ecs = _FakeEcs(task_arns=["arn:task/1"])
    built = timeout_built(tmp_path, claimed_at=_CLAIMED)
    clock = _Clock("2026-11-08T10:04:10+00:00")
    start = clock.now()
    store = built[2]
    real_load = store.load_run_state

    def slow_load(run_id):
        clock.t += _dt.timedelta(seconds=25)  # 慢读取：DDB 读取本身消耗本次调用的时间
        return real_load(run_id)

    monkeypatch.setattr(store, "load_run_state", slow_load)
    budget = lambda: 70.0 - (clock.now() - start).total_seconds() - reconciler._TIMEOUT_HANDLING_RESERVE_S
    r = reconciler._handle_timeout("run-1", "a", built, ecs_client=ecs,
                                   wait_budget_fn=budget, now_fn=clock.now, sleep_fn=clock.sleep)
    assert r == "skip-early" and ecs.stopped == [] and clock.slept == []


def test_handle_timeout_noop_when_job_finishes_during_wait(timeout_built, tmp_path, monkeypatch):
    """等待期间 job 自行结束（观察者写下退出记录）→ 等完重读即 no-op，不停 task、不改写那条真退出记录。"""
    monkeypatch.setenv("CLUSTER", "test-cluster")
    ecs = _FakeEcs(task_arns=["arn:task/1"])
    built = timeout_built(tmp_path, claimed_at=_CLAIMED)
    clock = _Clock("2026-11-08T10:04:30+00:00", during_sleep=lambda: built[1].record_exit("a", 0))
    r = reconciler._handle_timeout("run-1", "a", built, ecs_client=ecs, now_fn=clock.now, sleep_fn=clock.sleep)
    assert r == "noop-exit-in-flight" and ecs.stopped == [] and clock.slept == [30.0]
    exits = {x.scope_id: x.exited for x in built[1].records() if x.kind == "exit"}
    assert exits["a"].exit_code == 0 and exits["a"].timed_out is False


def _end_the_run_or_drop_its_state(built, change: str) -> None:
    """让 `timeout_built` 构造的 run 结束（处置以结束写结束它，执行中的 job 记 aborted），或让它的运行态读不到（读运行态返回 None，即
    STATE 条目被人删去）。"""
    from gherkai_core.run_status import RUN_ENDINGS

    store = built[2]
    if change == "run-ended":
        assert store.end_run("run-1", RUN_ENDINGS["settle-past-deadline"], ended_at="2026-11-08T10:07:00+00:00") is True
    else:
        store.load_run_state_unless_finished = lambda run_id: None


@pytest.mark.parametrize("change", ["run-ended", "state-gone"])
def test_handle_timeout_reports_the_run_as_over_when_the_recheck_reads_it_ended_or_gone(timeout_built, tmp_path,
                                                                                         monkeypatch, change):
    """复查读到 run 已结束或运行态不存在时不动手，返回 `_RUN_OVER` 交调用方当场清扫（ADR 0054 决策九第 2 条③与①）：不列 task、不发
    超时停止。按「job 不在执行中」处理时，到点触发的调用会照常推进，不在这一处清扫。"""
    monkeypatch.setenv("CLUSTER", "test-cluster")
    ecs = _FakeEcs(task_arns=["arn:task/1"])
    built = timeout_built(tmp_path)
    _end_the_run_or_drop_its_state(built, change)
    got = call_exit(reconciler._handle_timeout, "run-1", "a", built, ecs_client=ecs)
    assert typed((got, ecs.listed, ecs.stopped)) == typed((CallExit("noop-run-over", "", ""), [], []))


@pytest.mark.parametrize("change", ["run-ended", "state-gone"])
def test_handle_timeout_reports_the_run_as_over_when_it_ends_during_the_wait(timeout_built, tmp_path, monkeypatch, change):
    """等待期间 run 被别处结束（例如用户一侧的处置）或运行态不在了：醒来的那次重读同样返回 `_RUN_OVER`，不停 task。醒来之后只看
    job 的状态而照常等完时，等过截止时刻会对一个已结束的 run 的 task 发出带超时哨兵的停止。"""
    monkeypatch.setenv("CLUSTER", "test-cluster")
    ecs = _FakeEcs(task_arns=["arn:task/1"])
    built = timeout_built(tmp_path, claimed_at=_CLAIMED)
    changed: list[None] = []

    def change_once():
        if not changed:
            changed.append(None)
            _end_the_run_or_drop_its_state(built, change)

    clock = _Clock("2026-11-08T10:04:30+00:00", during_sleep=change_once)
    got = call_exit(reconciler._handle_timeout, "run-1", "a", built, ecs_client=ecs, now_fn=clock.now, sleep_fn=clock.sleep)
    assert typed((got, ecs.listed, ecs.stopped, clock.slept)) == typed((
        CallExit("noop-run-over", "timeout-wait: run=run-1 scope=a 定时触发早于截止时刻 30.0 秒，等到那时再处理\n", ""), [], [], [30.0]))


def test_handle_timeout_waits_again_when_the_clock_is_turned_back_during_the_wait(timeout_built, tmp_path, monkeypatch):
    """等待期间系统时钟被回拨：10:04:15 触发、等 45 秒，醒来读到的是 10:04:50，还没到截止时刻 10:05:00；在这次调用的等待额度
    （60 秒）之内接着等 10 秒，醒来恰好读到截止时刻本身，仍不算已到，再等一个固定的短时长，读到晚于截止时刻才停 task。发出停止之前
    必须有一次读到已过截止时刻（ADR 0054 决策二后台推进条「截止时刻与说明」）：醒来只重查状态与退出记录、不重读时钟时，会在截止时刻
    之前 10 秒停 task。"""
    monkeypatch.setenv("CLUSTER", "test-cluster")
    ecs = _FakeEcs(task_arns=["arn:task/1"])
    stopped_during_wait: list[list] = []
    clock = _Clock("2026-11-08T10:04:15+00:00", during_sleep=lambda: stopped_during_wait.append(list(ecs.stopped)),
                   rewind_s=[10.0])
    got = call_exit(reconciler._handle_timeout, "run-1", "a", timeout_built(tmp_path, claimed_at=_CLAIMED), ecs_client=ecs,
                    now_fn=clock.now, sleep_fn=clock.sleep)
    assert typed((got, ecs.stopped, clock.slept, stopped_during_wait)) == typed((
        CallExit("stopped", ("timeout-wait: run=run-1 scope=a 定时触发早于截止时刻 45.0 秒，等到那时再处理\n"
                             "timeout-wait: run=run-1 scope=a 等待之后读到的时刻仍早于截止时刻 10.0 秒（等待期间系统时钟被回拨），接着等待\n"
                             "timeout-wait: run=run-1 scope=a 读到的时刻恰好是截止时刻、还没有过，再等 1 秒\n"
                             "timeout-stop: run=run-1 scope=a task=arn:task/1（job 的墙钟预算用尽）\n"), ""),
        [{"cluster": "test-cluster", "task": "arn:task/1", "reason": "gherkai-job-timeout: scope exceeded 300s budget"}],
        [45.0, 10.0, 1.0],
        [[], [], []]))  # 三次等待期间都没有停 task
    assert clock.now() > _dt.datetime.fromisoformat("2026-11-08T10:05:00+00:00")


def test_handle_timeout_does_not_stop_when_the_wait_quota_runs_out_before_the_cutoff(timeout_built, tmp_path, monkeypatch):
    """回拨之后在这次调用的等待额度之内等不到截止时刻：额度在第一次临睡前定下（60 秒与本次调用还能等的秒数取小），各次等待之和
    不超过它。只受 60 秒约束时回拨 30 秒，还要再等 30 秒，合计 75 秒；本次调用只能等 50 秒时回拨 10 秒，合计 55 秒。两种都超过额度：
    不再等待、不停 task、不写退出记录，返回 skip-early 并打一行诊断（还差多少秒、额度还剩多少秒），交给之后的推进检查。"""
    monkeypatch.setenv("CLUSTER", "test-cluster")
    for name, budget, rewind, left, quota_left in (("cap", None, 30.0, 30, 15), ("budget", 50.0, 10.0, 10, 5)):
        ecs = _FakeEcs(task_arns=["arn:task/1"])
        built = timeout_built(tmp_path / name, claimed_at=_CLAIMED)
        clock = _Clock("2026-11-08T10:04:15+00:00", rewind_s=[rewind])
        wait_budget_fn = (lambda b=budget: b) if budget is not None else None
        got = call_exit(reconciler._handle_timeout, "run-1", "a", built, ecs_client=ecs, wait_budget_fn=wait_budget_fn,
                        now_fn=clock.now, sleep_fn=clock.sleep)
        assert typed((got, ecs.stopped, ecs.described, clock.slept, built[1].has_exit("a"))) == typed((
            CallExit("skip-early", ("timeout-wait: run=run-1 scope=a 定时触发早于截止时刻 45.0 秒，等到那时再处理\n"
                                    f"timeout-skip: run=run-1 scope=a 离截止时刻（job 的墙钟预算用尽）还有 {left} 秒，已等过 45 秒仍未到"
                                    f"（等待期间系统时钟被回拨），本次调用的等待额度只剩 {quota_left} 秒；本次不停止，过了截止时刻后由"
                                    "之后的推进检查收尾\n"), ""),
            [], [], [45.0], False)), name


def test_handle_timeout_without_claimed_at_counts_as_reached(timeout_built, tmp_path, monkeypatch):
    """JobState 缺 claimed_at 时无从复查 → 按已到处理：不等待、照常处置。"""
    monkeypatch.setenv("CLUSTER", "test-cluster")
    ecs = _FakeEcs(task_arns=["arn:task/1"])
    clock = _Clock("2026-11-08T10:00:00+00:00")
    r = reconciler._handle_timeout("run-1", "a", timeout_built(tmp_path), ecs_client=ecs,
                                   now_fn=clock.now, sleep_fn=clock.sleep)
    assert r == "stopped" and clock.slept == []


def test_handle_timeout_treats_an_unreadable_claim_time_as_reached(timeout_built, tmp_path, monkeypatch):
    """认领时刻读不出或不带时区（不是本系统写出的值）时与缺认领时刻同一分支：无从复查，按已到处理，不抛到调用方。"""
    monkeypatch.setenv("CLUSTER", "test-cluster")
    for i, claimed in enumerate(("2026-11-08T10:00:00", "not-a-time")):
        ecs = _FakeEcs(task_arns=["arn:task/1"])
        clock = _Clock("2026-11-08T10:00:00+00:00")
        r = reconciler._handle_timeout("run-1", "a", timeout_built(tmp_path / str(i), claimed_at=claimed), ecs_client=ecs,
                                       now_fn=clock.now, sleep_fn=clock.sleep)
        assert r == "stopped" and clock.slept == [], claimed


# ---------- 截止时刻以运行期限封顶（ADR 0054 决策二第 2 条、后台推进条「截止时刻与说明」）----------
# job 在 10:00:00 被认领、预算 300 秒；运行期限 10:02:00 早于认领时刻加预算，截止时刻因此是 10:02:00。

_EARLY_DEADLINE = "2026-11-08T10:02:00+00:00"


def test_handle_timeout_rechecks_against_the_cutoff_capped_by_the_run_deadline(timeout_built, tmp_path, monkeypatch):
    """到点复查按封顶后的截止时刻：10:01:30 触发时离期限 30 秒，等过期限即停 task（只按预算算会离 10:05:00 还有 210 秒、判成过早
    而不处置；等满 30 秒恰好读到期限本身时再等一个固定的短时长）。停 task 的 reason 带哨兵串并说明是 run 的期限到了，观察者据哨兵串
    归因为超时。"""
    monkeypatch.setenv("CLUSTER", "test-cluster")
    ecs = _FakeEcs(task_arns=["arn:task/1"])
    clock = _Clock("2026-11-08T10:01:30+00:00")
    built = timeout_built(tmp_path, claimed_at=_CLAIMED, deadline_at=_EARLY_DEADLINE)
    got = call_exit(reconciler._handle_timeout, "run-1", "a", built, ecs_client=ecs, now_fn=clock.now, sleep_fn=clock.sleep)
    reason = "gherkai-job-timeout: run deadline 2026-11-08T10:02:00+00:00 reached"
    assert typed((got, clock.slept, ecs.stopped)) == typed((
        CallExit("stopped", ("timeout-wait: run=run-1 scope=a 定时触发早于截止时刻 30.0 秒，等到那时再处理\n"
                             "timeout-wait: run=run-1 scope=a 读到的时刻恰好是截止时刻、还没有过，再等 1 秒\n"
                             "timeout-stop: run=run-1 scope=a task=arn:task/1（run 已到允许运行的时间）\n"), ""),
        [30.0, 1.0],
        [{"cluster": "test-cluster", "task": "arn:task/1", "reason": reason}]))
    assert reconciler.exit_from_task({"containers": [{"exitCode": 143}], "stoppedReason": reason}) == (143, True, None, None)


# 截止时刻算不出（认领时刻缺失或读不出）、按已到停止时给 ECS 的停止原因：只说算不出、按已到停止，不说预算或期限已到
_NO_CUTOFF_REASON = f"{reconciler.TIMEOUT_STOP_SENTINEL}: scope's time limit could not be recomputed; stopping it as overdue"


def test_stop_reason_names_the_cutoff_that_took_effect(timeout_built, tmp_path, monkeypatch):
    """停 task 的 reason 按起作用的截止时刻分别写：job 自己的预算到点仍是原有的写法，期限封顶时说明是 run 的期限；认领时刻缺失、
    无从重算时只说截止时刻算不出、按已到停止，不写成预算或期限已到（这时不知道它们到了没有）。三种都以哨兵串开头。"""
    monkeypatch.setenv("CLUSTER", "test-cluster")
    for name, claimed, deadline_at, logged, reason in (
            ("budget", _CLAIMED, "2999-01-01T00:00:00+00:00", "job 的墙钟预算用尽", "gherkai-job-timeout: scope exceeded 300s budget"),
            ("deadline", _CLAIMED, _EARLY_DEADLINE, "run 已到允许运行的时间",
             "gherkai-job-timeout: run deadline 2026-11-08T10:02:00+00:00 reached"),
            ("unknown", None, _EARLY_DEADLINE, "截止时刻算不出，按已到处理",
             "gherkai-job-timeout: scope's time limit could not be recomputed; stopping it as overdue")):
        ecs = _FakeEcs(task_arns=["arn:task/1"])
        clock = _Clock("2026-11-08T10:06:00+00:00")
        built = timeout_built(tmp_path / name, claimed_at=claimed, deadline_at=deadline_at)
        got = call_exit(reconciler._handle_timeout, "run-1", "a", built, ecs_client=ecs, now_fn=clock.now, sleep_fn=clock.sleep)
        assert typed((got, ecs.stopped)) == typed((
            CallExit("stopped", f"timeout-stop: run=run-1 scope=a task=arn:task/1（{logged}）\n", ""),
            [{"cluster": "test-cluster", "task": "arn:task/1", "reason": reason}])), name


def test_scan_overdue_timeouts_uses_the_cutoff_capped_by_the_run_deadline(timeout_built, tmp_path, monkeypatch):
    """防御扫按封顶后的截止时刻判断：认领 200 秒、预算 300 秒，只按预算算离截止还有 100 秒；运行期限已过去 150 秒，超过余量
    120 秒，于是进处置。期限只过去 100 秒时仍在余量之内，不碰。"""
    from gherkai_core.serialize import instant_to_iso
    from gherkai_runtime import compose

    calls = []
    monkeypatch.setattr(reconciler, "_handle_timeout", lambda rid, sid, built, **kw: calls.append(sid))
    now = compose.now()
    claimed = instant_to_iso(now - _dt.timedelta(seconds=200))
    for sub, past_s, expected in (("over", 150, ["a"]), ("within", 100, [])):
        calls.clear()
        built = timeout_built(tmp_path / sub, claimed_at=claimed,
                               deadline_at=instant_to_iso(now - _dt.timedelta(seconds=past_s)))
        reconciler._scan_overdue_timeouts("run-1", built)
        assert calls == expected, sub


@pytest.mark.parametrize("change", ["run-ended", "state-gone"])
def test_scan_overdue_timeouts_reports_the_run_as_over_when_its_first_read_finds_it_ended_or_gone(timeout_built, tmp_path,
                                                                                                    monkeypatch, change):
    """扫描开头的重读读到 run 已结束或运行态不存在：不处置任何 job，返回 True 交调用方当场清扫（ADR 0054 决策九第 2 条③与①）。读到
    不存在时若当作没有要扫的 job、返回 False，这次调用就不清扫。"""
    monkeypatch.setattr(reconciler, "_handle_timeout", lambda *a, **kw: pytest.fail("run 已结束或运行态不在，不该处置 job"))
    built = timeout_built(tmp_path, claimed_at="2026-08-13T00:00:00+00:00")  # 截止时刻早已过去，run 未结束时会进处置
    _end_the_run_or_drop_its_state(built, change)
    assert reconciler._scan_overdue_timeouts("run-1", built) is True


class _StubBackend:
    """只给分派一层的用例用：闸、装配与推进一步都换成记录，组合根里只有 ECS client 会被读到。"""

    ecs = "ECS"


def _stub_kicker_steps(monkeypatch, gate):
    """把 kicker 到点路径上的各步换成记录：闸给出 gate（`_Gate`），装配返回 "BUILT"。"""
    calls: list[tuple] = []
    monkeypatch.setattr(reconciler, "_backend", lambda: _StubBackend())
    monkeypatch.setattr(reconciler, "_gate",
                        lambda rid, backend: calls.append(("gate", rid)) or reconciler._GateResult(gate, "META"))
    monkeypatch.setattr(reconciler, "_assemble",
                        lambda rid, meta, backend: calls.append(("assemble", rid, meta)) or "BUILT")
    monkeypatch.setattr(reconciler, "_handle_timeout",
                        lambda rid, sid, built, **kw: calls.append(("timeout", rid, sid, built, kw["ecs_client"])))
    monkeypatch.setattr(reconciler, "_advance",
                        lambda rid, built, backend, label, **kw: calls.append(("advance", rid, built, label, kw)))
    return calls


def test_kicker_job_timeout_passes_the_gate_before_stopping_then_advances(monkeypatch):
    """job 到点停止的触发（payload {"run_id","timeout_scope"}）：先过闸（先看 run、再看 job，ADR 0054 决策九「落实时」一段），装配一次，
    再做 job 到点停止（用组合根里那一个 ECS client），然后照常推进一步（到点 invoke 本身即一次强制推进，ADR 0034「job timeout」节）。"""
    calls = _stub_kicker_steps(monkeypatch, reconciler._Gate.ADMITTED)
    got = lambda_exit(reconciler.kicker_handler, {"run_id": "run-1", "timeout_scope": "a"}, None)
    assert typed((got, calls)) == typed((
        LambdaExit({"ok": True, "runs": ["run-1"]}, [], [], []),
        [("gate", "run-1"), ("assemble", "run-1", "META"), ("timeout", "run-1", "a", "BUILT", "ECS"),
         ("advance", "run-1", "BUILT", "kicker", {"written_scopes": frozenset()})]))


@pytest.mark.parametrize("gate", [reconciler._Gate.SWEPT, reconciler._Gate.UNREADABLE])
def test_kicker_job_timeout_does_nothing_else_when_the_gate_does_not_admit(monkeypatch, gate):
    """闸不放行（运行态不存在或已结束时闸已清扫、读不出时闸只记了日志）：不做 job 到点停止、不装配、不推进。"""
    calls = _stub_kicker_steps(monkeypatch, gate)
    got = lambda_exit(reconciler.kicker_handler, {"run_id": "run-1", "timeout_scope": "a"}, None)
    assert typed((got, calls)) == typed((LambdaExit({"ok": True, "runs": ["run-1"]}, [], [], []), [("gate", "run-1")]))


def test_kicker_job_timeout_failure_fails_the_invocation(monkeypatch):
    """定时触发的调用只带一个 run：job 到点停止里的失败让这次调用失败，由 AWS 的重试再调用（ADR 0054 决策九第 2 条「失败与批的
    隔离」末句）。"""
    _stub_kicker_steps(monkeypatch, reconciler._Gate.ADMITTED)

    def _boom(rid, sid, built, **kw):
        raise RuntimeError("ListTasks 被限流")

    monkeypatch.setattr(reconciler, "_handle_timeout", _boom)
    got = lambda_exit(reconciler.kicker_handler, {"run_id": "run-1", "timeout_scope": "a"}, None)
    # 日志里回溯的帧随检出的目录与代码的改动而变，按 `_frames_elided` 换成一行
    assert (typed(got._replace(out=_frames_elided(got.out))), got.value.error.failed) == (typed(LambdaExit(
        Raised(reconciler._RunsNotDone, "kicker: 1 个 run 这次没有处理完，稍后重试：run-1"),
        _job_timeout_failed_lines("RuntimeError: ListTasks 被限流"), [], [])), ["run-1"])


def test_kicker_bounds_the_timeout_wait_by_the_remaining_invocation_time(monkeypatch):
    """kicker 把 Lambda 剩余时间减去处置与 tick 的余裕作为可等待的上界交给处置；拿不到 context 时不加这层约束。"""
    seen: list = []
    _stub_kicker_steps(monkeypatch, reconciler._Gate.ADMITTED)
    monkeypatch.setattr(reconciler, "_handle_timeout", lambda rid, sid, built, **kw: seen.append(kw["wait_budget_fn"]()))

    class _Ctx:
        def get_remaining_time_in_millis(self):
            return 100_000

    got = [lambda_exit(reconciler.kicker_handler, {"run_id": "run-1", "timeout_scope": "a"}, context) for context in (_Ctx(), None)]
    # 剩余 100 秒减去处置与 tick 的余裕 30 秒
    assert typed((got, seen)) == typed(([LambdaExit({"ok": True, "runs": ["run-1"]}, [], [], [])] * 2, [70.0, None]))


@pytest.mark.parametrize("kind, entry, budget", [
    ("deadline", "_on_deadline", 55.0),  # 剩余 100 秒减去期限那一次的预留 45 秒
    ("overdue", "_on_overdue", 40.0),    # 剩余 100 秒减去后端到期结束的预留 60 秒
])
def test_kicker_routes_each_run_timer_with_its_own_wait_reserve(monkeypatch, kind, entry, budget):
    """run 级定时触发的载荷按 run_timer 分派（ADR 0054 决策九第 1 条）：deadline 走期限那一次，overdue 走后端到期结束，别的入口都不走；
    可等的上界是 Lambda 剩余时间减去各自之后要做的事的预留，拿不到 context 时不加这层约束。"""
    seen: list = []
    monkeypatch.setattr(reconciler, "_backend", lambda: _StubBackend())
    for name in ("_on_deadline", "_on_overdue"):
        monkeypatch.setattr(reconciler, name, lambda rid, backend, *, budget_fn, name=name: seen.append(
            (name, rid, budget_fn())))
    monkeypatch.setattr(reconciler, "_handle_timeout", lambda *a, **kw: pytest.fail("不是 job 到点停止"))
    monkeypatch.setattr(reconciler, "_gate", lambda *a, **kw: pytest.fail("闸由两次各自的处理调用"))

    class _Ctx:
        def get_remaining_time_in_millis(self):
            return 100_000

    got = [lambda_exit(reconciler.kicker_handler, {"run_id": "run-1", "run_timer": kind}, context) for context in (_Ctx(), None)]
    assert typed((got, seen)) == typed((
        [LambdaExit({"ok": True, "runs": ["run-1"]}, [], [], [])] * 2, [(entry, "run-1", budget), (entry, "run-1", None)]))


def test_a_failure_in_a_run_timer_invocation_fails_the_invocation(monkeypatch):
    """定时触发的调用只带一个 run：两次 run 级触发里记为失败的各项让这次调用失败，由 AWS 的重试再调用（ADR 0054 决策九第 2 条「失败与批的
    隔离」末句）。"""
    monkeypatch.setattr(reconciler, "_backend", lambda: _StubBackend())

    def _boom(rid, backend, **kw):
        raise RuntimeError("读运行态被限流")

    for kind, name in (("deadline", "_on_deadline"), ("overdue", "_on_overdue")):
        monkeypatch.setattr(reconciler, name, _boom)
        got = lambda_exit(reconciler.kicker_handler, {"run_id": "run-1", "run_timer": kind}, None)
        # 日志里回溯的帧随检出的目录与代码的改动而变，按 `_frames_elided` 换成一行
        assert (typed(got._replace(out=_frames_elided(got.out))), got.value.error.failed) == (typed(LambdaExit(
            Raised(reconciler._RunsNotDone, "kicker: 1 个 run 这次没有处理完，稍后重试：run-1"),
            _job_timeout_failed_lines("RuntimeError: 读运行态被限流"), [], [])), ["run-1"]), kind


def test_the_wait_reserves_fit_the_advancer_timeout():
    """等待与之后的处理都落在推进 Lambda 的超时之内（ADR 0033 资源清单 12.）：job 到点停止与期限那一次可能要等满等待上界（期限那一次的
    触发时刻带秒、不取整，Scheduler 在那一分钟内触发，常态就要等），等完还要留出各自的预留，两者之和小于超时、余下的给冷启动与过闸的
    读取；期限加 300 秒那一次的触发时刻取到下一个整分钟、按文档精度到达不必等，预留独自小于超时，且是三者中最宽的（结束写与报告）。"""
    from gherkai_deploy_aws.stack import BackendStack

    timeout = BackendStack.ADVANCER_TIMEOUT_S
    for reserve in (reconciler._TIMEOUT_HANDLING_RESERVE_S, reconciler._DEADLINE_HANDLING_RESERVE_S):
        assert reconciler._EARLY_WAIT_MAX_S + reserve < timeout
    assert reconciler._OVERDUE_HANDLING_RESERVE_S < timeout
    assert reconciler._OVERDUE_HANDLING_RESERVE_S >= max(reconciler._TIMEOUT_HANDLING_RESERVE_S,
                                                          reconciler._DEADLINE_HANDLING_RESERVE_S)


def test_advance_without_the_defensive_scan_only_for_the_deadline_timer(monkeypatch):
    """继续推进时做防御性超时扫描，只有期限那一次带来的强制推进不做（ADR 0054 决策九第 1 条「期限那一次」）：它已对全部执行中的 job 做过
    job 到点停止。run 结束时两种都照常生成报告、清扫。"""
    import gherkai_core.reconcile as _cr

    for outcome, with_scan, without_scan in ((_cr.TickOutcome.CONTINUE, ["scan"], []),
                                              (_cr.TickOutcome.COMMITTED, ["report", "sweep"], ["report", "sweep"]),
                                              (_cr.TickOutcome.ENDED, ["sweep"], ["sweep"])):
        calls = _stub_advance_host(monkeypatch, outcome)
        reconciler._advance("run-1", _STUB_BUILT, _StubBackend(), "kicker", written_scopes=frozenset())
        assert calls == with_scan, outcome.name
        calls = _stub_advance_host(monkeypatch, outcome)
        reconciler._advance("run-1", _STUB_BUILT, _StubBackend(), "kicker", written_scopes=frozenset(), defensive_scan=False)
        assert calls == without_scan, outcome.name


def test_the_two_run_timer_times():
    """两次 run 级定时触发的时刻，即写进 at() 的那个值（ADR 0054 决策九第 1 条「时刻」）：期限那一次是期限本身，换算成 UTC、截去小数秒、
    不取整；期限加 300 秒那一次是那个时刻之后的第一个整分钟，恰在整分钟上时也取下一分钟（严格晚于它）。300 秒取自 core。"""
    from gherkai_core.run_deadline import deadline_of, overdue_at

    cases = {
        "2026-11-08T10:00:00+00:00": ("2026-11-08T10:00:00", "2026-11-08T10:06:00"),       # 期限加 300 秒恰在 10:05:00
        "2026-11-08T10:00:00.000001+00:00": ("2026-11-08T10:00:00", "2026-11-08T10:06:00"),
        "2026-11-08T10:00:59.999999+00:00": ("2026-11-08T10:00:59", "2026-11-08T10:06:00"),
        "2026-11-08T18:01:37+08:00": ("2026-11-08T10:01:37", "2026-11-08T10:07:00"),       # 别的时区偏移换算回 UTC
    }
    for deadline_at, (deadline_expr, overdue_expr) in cases.items():
        meta = RunMeta(run_id="run-1", created_at="t0", jobs=(), deadline_at=deadline_at, worker_protocol_version=WORKER_PROTOCOL_VERSION)
        times = reconciler._run_timer_times(meta)
        assert {k: t.strftime("%Y-%m-%dT%H:%M:%S") for k, t in times.items()} == {
            "deadline": deadline_expr, "overdue": overdue_expr}, deadline_at
        assert times["overdue"] > overdue_at(deadline_of(meta)) and times["overdue"].second == 0, deadline_at
        assert all(t.tzinfo == _dt.timezone.utc and t.microsecond == 0 for t in times.values())


def test_the_overdue_margin_comes_from_core_alone(cloud_env, fake_ecs, monkeypatch):
    """期限之后的余量只在 core 一处（`run_deadline.OVERDUE_MARGIN_S`，ADR 0054 决策六、决策九第 1 条「时刻」）：把它换成 600 秒，期限加
    余量那一次的触发时刻、到点之后要等到的时刻与日志里的分钟数都随之变，与处置的判定（同样取自 core）对得上。Lambda 里另写一份 300 秒、
    哪怕恰好相等，这里也会失败。"""
    import gherkai_core.run_deadline as run_deadline
    from gherkai_runtime import settle

    monkeypatch.setattr(run_deadline, "OVERDUE_MARGIN_S", 600.0)
    meta = RunMeta(run_id="run-1", created_at="t0", jobs=(), deadline_at="2026-11-08T10:00:30+00:00",
                   worker_protocol_version=WORKER_PROTOCOL_VERSION)
    assert reconciler._run_timer_times(meta)["overdue"] == _dt.datetime(2026, 11, 8, 10, 11, tzinfo=_dt.timezone.utc)
    assert reconciler._overdue_minutes() == "10"

    store = _seed_claimed_run(cloud_env, ["a"])  # 期限 10:02:00，期限加 600 秒是 10:12:00
    fake_ecs.add("arn:task/a")
    settles = _record_settles(monkeypatch)
    clock = _Clock("2026-11-08T10:11:50+00:00")

    got = call_exit(reconciler._on_overdue, "run-1", reconciler._backend(), now_fn=clock.now, sleep_fn=clock.sleep)

    # 日志里的分钟数是 10，没有 5
    assert typed((got, clock.slept)) == typed((
        CallExit(None, ("overdue-wait: run=run-1 定时触发早于允许运行的时间再过 10 分钟的时刻 10.0 秒，等到那时再处理\n"
                        "overdue-wait: run=run-1 读到的时刻恰好是允许运行的时间再过 10 分钟的时刻、还没有过，再等 1 秒\n"
                        "overdue: run run-1 已超过允许运行的时间再过 10 分钟仍未结束，后端把它记为已结束；报告已生成\n"
                        "sweep: run run-1：停掉仍在执行的 1 个 task\n"), ""),
        [10.0, 1.0]))  # 等到的是期限加 600 秒，不是期限加 300 秒
    assert [r.reason for _, r in settles] == [settle.Reason.WITHIN_DEADLINE, settle.Reason.PAST_DEADLINE]
    assert store.load_run_state("run-1").status == Status.ABORTED


def test_a_run_timer_whose_time_is_not_later_than_the_clock_reading_is_not_armed():
    """建立之前读一次墙钟，时刻（写进 at() 的那个值）不晚于这个读数的那一次不建、不算建不成（ADR 0054 决策九第 1 条「时刻」）：不依赖
    Scheduler 对过去时刻的表现。读数恰好等于时刻时同样不建；期限带小数秒时比较的是截去之后的那个值，期限本身还没到、写进 at() 的值已
    不晚于读数时也不建。"""
    import json
    import types

    client = _FakeSchedulerClient()
    backend = types.SimpleNamespace(schedules=_schedules(client))
    meta = RunMeta(run_id="run-1", created_at="t0", jobs=(), deadline_at="2026-11-08T10:00:00.500000+00:00",
                   worker_protocol_version=WORKER_PROTOCOL_VERSION)

    def armed(now: str) -> tuple:
        """这一次建立的出口（返回建不成的那几次，日志逐次一行）与建好的几种触发。"""
        client.calls.clear()
        got = call_exit(reconciler._arm_run_timers, "run-1", meta, backend, now=_dt.datetime.fromisoformat(now))
        return got, sorted(json.loads(c["Target"]["Input"])["run_timer"] for c in client.calls)

    deadline_armed = "kicker: run run-1 到允许运行的时间那一次的定时触发建好（2026-11-08T10:00:00+00:00）\n"
    deadline_passed = "kicker: run run-1 到允许运行的时间那一次的时刻 2026-11-08T10:00:00+00:00 已过，不建这次定时触发\n"
    overdue_armed = "kicker: run run-1 允许运行的时间再过 5 分钟那一次的定时触发建好（2026-11-08T10:06:00+00:00）\n"
    overdue_passed = "kicker: run run-1 允许运行的时间再过 5 分钟那一次的时刻 2026-11-08T10:06:00+00:00 已过，不建这次定时触发\n"
    assert typed(armed("2026-11-08T09:59:59.999999+00:00")) == typed((CallExit([], deadline_armed + overdue_armed, ""),
                                                                       ["deadline", "overdue"]))
    assert typed(armed("2026-11-08T10:00:00+00:00")) == typed((CallExit([], deadline_passed + overdue_armed, ""), ["overdue"]))
    assert typed(armed("2026-11-08T10:00:00.200000+00:00")) == typed((CallExit([], deadline_passed + overdue_armed, ""),
                                                                      ["overdue"]))
    assert typed(armed("2026-11-08T10:05:59.999999+00:00")) == typed((CallExit([], deadline_passed + overdue_armed, ""),
                                                                      ["overdue"]))
    assert typed(armed("2026-11-08T10:06:00+00:00")) == typed((CallExit([], deadline_passed + overdue_passed, ""), []))


def test_job_and_run_timers_share_one_way_of_creating_and_differ_only_in_how_a_failure_is_taken(caplog):
    """建 schedule 的代码两类共用一处（ADR 0033 资源清单 15.「表达式与目标」）：job 到点停止与 run 级的两次都经同一个 `OneTimeSchedules`，
    表达式、group、目标与自动删除相同；同名已存在视为已建。差别只在调用方：job 一侧建不成不抛（CloudLauncher 记日志、照常起 task），
    run 一侧建不成记进返回值、由调用方让这条记录失败。"""
    import logging
    import types

    from gherkai_core.adapters.cloud_launcher import CloudLauncher

    class _Refusing(_FakeSchedulerClient):
        def create_schedule(self, **kw):
            self.calls.append(kw)
            raise RuntimeError("AccessDenied")

    ok = _FakeSchedulerClient()
    schedules = _schedules(ok)
    at = _dt.datetime(2026, 11, 8, 10, 5, 7, tzinfo=_dt.timezone.utc)
    reconciler.EventBridgeTimeoutWatch(schedules).arm("run-1", "a", at)
    meta = RunMeta(run_id="run-1", created_at="t0", jobs=(), deadline_at="2026-11-08T10:05:07+00:00",
                   worker_protocol_version=WORKER_PROTOCOL_VERSION)
    assert reconciler._arm_run_timers("run-1", meta, types.SimpleNamespace(schedules=schedules),
                                      now=_dt.datetime(2026, 11, 8, 10, 0, tzinfo=_dt.timezone.utc)) == []
    shape = {(c["GroupName"], c["FlexibleTimeWindow"]["Mode"], c["ActionAfterCompletion"], c["Target"]["Arn"],
              c["Target"]["RoleArn"]) for c in ok.calls}
    assert len(ok.calls) == 3 and shape == {("gherkai-schedules", "OFF", "DELETE", "arn:k", "arn:r")}
    assert ok.calls[0]["ScheduleExpression"] == ok.calls[1]["ScheduleExpression"] == "at(2026-11-08T10:05:07)"

    conflict = _schedules(_FakeSchedulerClient(conflict=True))
    assert conflict.create("run-timer-x", at, {"run_id": "run-1", "run_timer": "deadline"}) is False

    refusing = _Refusing()

    class _Engine:
        def __init__(self):
            self.started: list[str] = []

        def start_scope(self, job):
            self.started.append(job.scope_id)

    job = Job(scope_id="a", scope_name="a", engine="novaact", timeout_s=300.0,
              scenarios=(Scenario(id="a:1", name="s", steps=(Step(0, "Given", "x"),)),))
    engine = _Engine()
    with caplog.at_level(logging.WARNING, logger="gherkai_core.adapters.cloud_launcher"):
        CloudLauncher(lambda _name: engine, run_id="run-1",
                      timeout_watch=reconciler.EventBridgeTimeoutWatch(_schedules(refusing))).launch(job, cutoff_at=at)
    assert engine.started == ["a"] and caplog.records
    assert reconciler._arm_run_timers("run-1", meta, types.SimpleNamespace(schedules=_schedules(refusing)),
                                      now=_dt.datetime(2026, 11, 8, 10, 0, tzinfo=_dt.timezone.utc)) == ["deadline", "overdue"]


def test_scan_overdue_timeouts_only_over_budget(timeout_built, tmp_path, monkeypatch):
    """防御扫（claimed_at ②）只处置「过了截止时刻加余量」的 RUNNING job：过期的进处置、未到期/无 claimed_at/认领时刻读不出的不碰。"""
    calls = []
    monkeypatch.setattr(reconciler, "_handle_timeout", lambda rid, sid, built, **kw: calls.append(sid))
    # claimed_at 在过去（相对真时钟必已超 300s 预算加余量）→ 处置
    built = timeout_built(tmp_path / "over", claimed_at="2026-08-13T00:00:00Z")
    reconciler._scan_overdue_timeouts("run-1", built)
    assert calls == ["a"]
    # claimed_at 在未来（elapsed 为负，等价「未到期」）→ 不碰
    calls.clear()
    built = timeout_built(tmp_path / "fresh", claimed_at="2099-01-01T00:00:00Z")
    reconciler._scan_overdue_timeouts("run-1", built)
    assert calls == []
    # 无 claimed_at（旧数据/未 claim）→ 不碰（无起算点不臆断）
    built = timeout_built(tmp_path / "nocl")
    reconciler._scan_overdue_timeouts("run-1", built)
    assert calls == []
    # 认领时刻不带时区（不是本系统写出的值）→ 同「无起算点」，不碰、不抛
    built = timeout_built(tmp_path / "naive", claimed_at="2026-08-13T00:00:00")
    reconciler._scan_overdue_timeouts("run-1", built)
    assert calls == []


class _HostCalls(list):
    """`_stub_advance_host` 记下的各步先后；truncated 是每次停事件流截断的 job 的 task 时交给它的 job（scope，按交给它的次序）。"""

    def __init__(self) -> None:
        super().__init__()
        self.truncated: list[list[str]] = []


def _stub_advance_host(monkeypatch, outcome, truncated_running=()):
    """把 `_advance` 的外部动作换成记录：tick 返回给定结果（事件流截断、仍在执行的 job 缺省为空），记下报告生成、停事件流截断的 job
    的 task、防御性超时扫与清扫的先后。"""
    import gherkai_core.reconcile as _cr

    calls = _HostCalls()
    monkeypatch.setattr(_cr, "tick", lambda *a, **kw: _cr.TickResult(outcome, tuple(truncated_running)))
    monkeypatch.setattr(_cr, "write_report_from_record", lambda *a, **kw: calls.append("report"))

    def stop_truncated(run_id, targets, built, backend, **kw):
        calls.append("stop-truncated")
        calls.truncated.append([js.scope_id for js in targets])

    monkeypatch.setattr(reconciler, "_stop_truncated", stop_truncated)
    monkeypatch.setattr(reconciler, "_scan_overdue_timeouts", lambda rid, built, **kw: calls.append("scan"))
    monkeypatch.setattr(reconciler, "_sweep", lambda rid, backend: calls.append("sweep"))
    return calls


def _running(*sids: str) -> tuple:
    """推进步骤交回的事件流截断、仍在执行的 job：运行态里在 `_CLAIMED` 被认领的那几份。"""
    return tuple(JobState(sid, Status.RUNNING, claimed_at=_CLAIMED) for sid in sids)


class _StateStub:
    def load_run_state(self, run_id):
        return None


_STUB_BUILT = reconciler._Assembled("META", "LOG", _StateStub(), "LAUNCHER", 1, "RSTORE", "PSTORE")


def test_advance_branches_on_tick_outcome(monkeypatch):
    """`_advance` 按 tick 的三种结果分支（ADR 0034 机制三「run 级状态只进不退」条④）：这一方的写使 run 成为终态时先生成报告、再清扫
    （ADR 0054 决策九第 2 条③「生成报告之后」）；run 已结束而不是这一方使它结束时只清扫；继续推进时只做防御性超时扫。"""
    import gherkai_core.reconcile as _cr

    cases = [
        (_cr.TickOutcome.COMMITTED, ["report", "sweep"]),
        (_cr.TickOutcome.ENDED, ["sweep"]),
        (_cr.TickOutcome.CONTINUE, ["scan"]),
    ]
    assert {outcome for outcome, _ in cases} == set(_cr.TickOutcome)  # 每一种结果都有一条
    for outcome, expected in cases:
        calls = _stub_advance_host(monkeypatch, outcome)
        reconciler._advance("run-1", _STUB_BUILT, _StubBackend(), "reconciler", written_scopes=frozenset({"a"}))
        assert calls == expected, outcome.name


def test_advance_writes_the_report_from_the_record_when_its_tick_commits(monkeypatch):
    """这一方的写使 run 成为终态时，报告由这一方从记录生成（ADR 0034 机制三「run 级状态只进不退」条④ K2，ADR 0027「ReportStore
    接口：整 run 一次写」节）：`_advance` 把这个 run 的运行定义、RunStore、判定存储与报告落点交给从记录生成报告的入口，tick 不交回
    明细；状态由入口读运行态取得，各 job 的明细由入口按运行态里点名的标识从判定存储读回，不另读事件重算；生成的时刻取组合根的
    墙钟。实参按入口的真实签名对位核对，传错位置即红。"""
    import inspect

    import gherkai_core.reconcile as _cr
    from gherkai_core.serialize import instant_from_iso

    real_signature = inspect.signature(_cr.write_report_from_record)
    meta = RunMeta(run_id="run-1", created_at="t0", jobs=(), deadline_at="2999-01-01T00:00:00+00:00",
                   worker_protocol_version=WORKER_PROTOCOL_VERSION)
    run_store = _StateStub()
    reports: list = []
    monkeypatch.setattr(_cr, "tick", lambda *a, **kw: _cr.TickResult(_cr.TickOutcome.COMMITTED, ()))
    monkeypatch.setattr(_cr, "write_report_from_record",
                        lambda *a, **kw: reports.append(real_signature.bind(*a, **kw).arguments))
    monkeypatch.setattr(reconciler, "_scan_overdue_timeouts",
                        lambda rid, built, **kw: pytest.fail("这一方使 run 成为终态时不做防御性超时扫"))
    monkeypatch.setattr(reconciler, "_sweep", lambda rid, backend: None)
    built = reconciler._Assembled(meta, "LOG", run_store, "LAUNCHER", 1, "RSTORE", "PSTORE")
    reconciler._advance("run-1", built, _StubBackend(), "reconciler", written_scopes=frozenset())
    [arguments] = reports
    assert set(arguments) == {"meta", "run_store", "result_store", "report_store", "created_at"}
    assert arguments["meta"] is meta and arguments["run_store"] is run_store
    assert (arguments["result_store"], arguments["report_store"]) == ("RSTORE", "PSTORE")
    instant_from_iso(arguments["created_at"])  # 记录写法的时刻（带时区），解析不了即抛


def test_advance_isolates_a_defensive_scan_failure(monkeypatch):
    """防御性超时扫的失败隔离在调用之内（ADR 0054 决策九第 2 条「失败与批的隔离」）：`_advance` 照常返回，不算这条记录的失败，也不清扫。
    这次调用照常成功、没有为它安排的重试，日志照实说这一次不再重试、之后再推进时会再检查，不说「稍后重试」。"""
    import gherkai_core.reconcile as _cr

    calls = _stub_advance_host(monkeypatch, _cr.TickOutcome.CONTINUE)

    def _boom(run_id, built, **kw):
        raise RuntimeError("DescribeTable 超时")

    monkeypatch.setattr(reconciler, "_scan_overdue_timeouts", _boom)
    got = call_exit(reconciler._advance, "run-1", _STUB_BUILT, _StubBackend(), "reconciler", written_scopes=frozenset())
    assert typed((got, list(calls))) == typed((CallExit(None, (
        "reconciler: run run-1 advanced (not done)\n"
        "reconciler: run run-1 超时兜底检查未完成，这次不再重试，这个 run 之后再推进时会再检查：DescribeTable 超时\n"), ""), []))


def test_advance_sweeps_when_the_defensive_scan_reads_the_run_as_over(monkeypatch):
    """防御性超时扫描交回「run 已结束或运行态不存在」（返回 True）时 `_advance` 当场清扫（ADR 0054 决策九第 2 条③）；这里扫描换成桩，
    扫描怎样认出这两种情形由 `test_scan_overdue_timeouts_reports_the_run_as_over_when_its_first_read_finds_it_ended_or_gone` 与经入口的
    用例核。这次清扫在扫描的隔离之外：它的失败原样抛出，记为这条记录的失败。"""
    import gherkai_core.reconcile as _cr

    calls = _stub_advance_host(monkeypatch, _cr.TickOutcome.CONTINUE)
    monkeypatch.setattr(reconciler, "_scan_overdue_timeouts", lambda rid, built, **kw: calls.append("scan") or True)
    logged = ("reconciler: run run-1 advanced (not done)\n"
              "reconciler: run run-1 推进之后读到它已结束或运行状态记录已不在，只停它仍在执行的 task\n")
    got = call_exit(reconciler._advance, "run-1", _STUB_BUILT, _StubBackend(), "reconciler", written_scopes=frozenset())
    assert typed((got, list(calls))) == typed((CallExit(None, logged, ""), ["scan", "sweep"]))

    def _boom(run_id, backend):
        raise RuntimeError("StopTask 被拒")

    monkeypatch.setattr(reconciler, "_sweep", _boom)
    got = call_exit(reconciler._advance, "run-1", _STUB_BUILT, _StubBackend(), "reconciler", written_scopes=frozenset())
    assert typed(got) == typed(CallExit(Raised(RuntimeError, "StopTask 被拒"), logged, ""))


@pytest.mark.parametrize("tick_outcome, logged", [("COMMITTED", "reconciler: run run-1 done + committed\n"),
                                                  ("ENDED", "reconciler: run run-1 已结束，不再改写它的结果\n")],
                         ids=["COMMITTED", "ENDED"])
def test_advance_raises_a_sweep_failure(monkeypatch, tick_outcome, logged):
    """清扫的失败记为这条记录的失败（同一条）：原样抛出，交给 `_each_run` 汇总。"""
    import gherkai_core.reconcile as _cr

    _stub_advance_host(monkeypatch, _cr.TickOutcome[tick_outcome])

    def _boom(run_id, backend):
        raise RuntimeError("StopTask 被拒")

    monkeypatch.setattr(reconciler, "_sweep", _boom)
    got = call_exit(reconciler._advance, "run-1", _STUB_BUILT, _StubBackend(), "reconciler", written_scopes=frozenset())
    assert typed(got) == typed(CallExit(Raised(RuntimeError, "StopTask 被拒"), logged, ""))


def test_advance_stops_the_truncated_jobs_written_in_this_batch_before_the_scan(monkeypatch):
    """继续推进时先停事件流截断的 job 的 task、再做防御性超时扫（ADR 0034 机制二「事件流截断」小节「云端停掉被截断的 job 的 task」条）：
    停的是推进步骤这一遍交回的那些里键在这一批流记录之中的，次序随交回的；交回了而这一批没有写到的只投影、不为它列 task。期限那一次
    （写入的 scope 为空、不做防御扫）什么都不做。"""
    import gherkai_core.reconcile as _cr

    calls = _stub_advance_host(monkeypatch, _cr.TickOutcome.CONTINUE, _running("a", "b", "c"))
    reconciler._advance("run-1", _STUB_BUILT, _StubBackend(), "reconciler", written_scopes=frozenset({"c", "a", "x"}))
    assert calls == ["stop-truncated", "scan"] and calls.truncated == [["a", "c"]]

    for written in (frozenset({"b"}), frozenset()):
        calls = _stub_advance_host(monkeypatch, _cr.TickOutcome.CONTINUE, _running("a"))
        reconciler._advance("run-1", _STUB_BUILT, _StubBackend(), "reconciler", written_scopes=written)
        assert calls == ["scan"], written

    calls = _stub_advance_host(monkeypatch, _cr.TickOutcome.CONTINUE, _running("a"))
    reconciler._advance("run-1", _STUB_BUILT, _StubBackend(), "kicker", written_scopes=frozenset(), defensive_scan=False)
    assert calls == []


@pytest.mark.parametrize("outcome, expected", [("COMMITTED", ["report", "sweep"]), ("ENDED", ["sweep"])])
def test_advance_does_not_stop_single_truncated_jobs_once_the_run_is_over(monkeypatch, outcome, expected):
    """推进步骤返回 run 已结束或这一方使它结束时走各自既有的收尾（报告与清扫，或只清扫），不为单个 job 停 task：哪怕交回了事件流截断的
    job、这一批也写到了它，余下的 task 由清扫停掉（ADR 0034 机制二「事件流截断」小节「云端停掉被截断的 job 的 task」条）。"""
    import gherkai_core.reconcile as _cr

    calls = _stub_advance_host(monkeypatch, _cr.TickOutcome[outcome], _running("a"))
    reconciler._advance("run-1", _STUB_BUILT, _StubBackend(), "reconciler", written_scopes=frozenset({"a"}))
    assert calls == expected and calls.truncated == []


def test_advance_isolates_a_failure_to_stop_the_truncated_jobs(monkeypatch):
    """停事件流截断的 job 的 task 失败时隔离在这次调用之内、只记一行日志（ADR 0054 决策九第 2 条「失败与批的隔离」）：`_advance` 照常
    返回、不让这一批流记录重试，防御扫照常做。日志照实说这一次不再重试、之后怎样再处置，不说「稍后重试」；失败的未必是 StopTask（这里是
    列 task），日志说没有全部停下或写成退出记录，不只说没有停下。"""
    import gherkai_core.reconcile as _cr

    calls = _stub_advance_host(monkeypatch, _cr.TickOutcome.CONTINUE, _running("a"))

    def _boom(run_id, targets, built, backend, **kw):
        calls.append("stop-truncated")
        raise RuntimeError("ListTasks 被限流")

    monkeypatch.setattr(reconciler, "_stop_truncated", _boom)
    got = call_exit(reconciler._advance, "run-1", _STUB_BUILT, _StubBackend(), "reconciler", written_scopes=frozenset({"a"}))
    assert typed((got, list(calls))) == typed((CallExit(None, (
        "reconciler: run run-1 advanced (not done)\n"
        "reconciler: run run-1 事件流截断的 job 没有全部停下或写成退出记录，这次不再重试；它之后再写入事件时会再处置，到了截止时刻由它自己的"
        "到点停止处理：ListTasks 被限流\n"), ""), ["stop-truncated", "scan"]))


def test_sweep_pages_through_every_running_task_of_the_run_and_can_repeat():
    """清扫（ADR 0054 决策九第 2 条）：按启动标识与期望状态「运行中」在部署的 cluster 里列出这个 run 的 task，翻页取全、逐个停掉；别的
    run 的 task 与已在停止的不在列表里。不写 runs 表，可以重复执行：再清扫一次列不出已停的，什么都不停。"""
    import types

    ecs = _FakeEcs()
    running = [f"arn:task/{i}" for i in range(_FakeEcs.PAGE * 2 + 5)]
    for arn in running:
        ecs.add(arn)
    ecs.add("arn:task/stopping", desired="STOPPED", last="DEPROVISIONING")
    ecs.add("arn:task/of-another-run", started_by="run-2")
    backend = types.SimpleNamespace(ecs=ecs, cluster="gherkai-cluster")

    assert reconciler._sweep("run-1", backend) == len(running)
    assert [c["task"] for c in ecs.stopped] == running
    assert len(ecs.listed) == 3  # 三页
    assert all((kw["cluster"], kw["startedBy"], kw["desiredStatus"]) == ("gherkai-cluster", "run-1", "RUNNING")
               for kw in ecs.listed)
    assert reconciler._sweep("run-1", backend) == 0 and len(ecs.stopped) == len(running)


def test_each_run_isolates_a_failing_run_and_fails_the_invocation_after_all():
    """失败与批的隔离（ADR 0054 决策九第 2 条）：每个 run 各自处理，一个的失败不打断同批排在它后面的；全部处理完之后有失败即抛出，让
    这次调用失败、由流重试（被拒方案「一批流记录遇错即抛」）。日志里留下失败那一个的回溯。"""
    done: list[str] = []

    def _fail():
        raise RuntimeError("读运行态被限流")

    work = [("run-1", _fail), ("run-2", lambda: done.append("run-2")), ("run-3", _fail), ("run-4", lambda: done.append("run-4"))]
    got = call_exit(reconciler._each_run, "reconciler", work)

    def failed_lines(run_id: str) -> list[str]:
        """失败的那一个 run 在日志里的几行：说明一行、它的回溯（帧换成一行），再一个空行。"""
        return [f"reconciler: run {run_id} 这次没有处理完，这次调用最后会失败、稍后重试；同一批里别的 run 照常处理：",
                "Traceback (most recent call last):", _FRAMES, "RuntimeError: 读运行态被限流", ""]

    # 回溯的帧随检出的目录与代码的改动而变，按 `_frames_elided` 换成一行
    assert typed((got.value, _frames_elided(got.out.split("\n")), got.err, done, got.value.error.failed)) == typed((
        Raised(reconciler._RunsNotDone, "reconciler: 2 个 run 这次没有处理完，稍后重试：run-1、run-3"),
        [*failed_lines("run-1"), *failed_lines("run-3"), ""], "", ["run-2", "run-4"], ["run-1", "run-3"]))


def test_each_run_returns_normally_when_every_run_succeeds():
    assert reconciler._each_run("kicker", [("run-1", lambda: None), ("run-2", lambda: None)]) == {
        "ok": True, "runs": ["run-1", "run-2"]}


# ---------- moto 内存表上执行真 handler：闸、清扫、推进（含真 tick / 真 CAS）----------
# 后台执行标记只作描述、不参与任何判断（ADR 0034 端到端 cloud 1b）：带不带它的 run 推进相同。退出观察者不读 runs 表、对任何 run 都写
# 退出记录，见下面 test_exit_observer_records_every_exit_without_reading_the_runs_table。ECS 有两种：不需要看停了哪些 task 的用例用
# moto（夹具里建了 cluster，列 task 得到空表；RunTask 因没有任务定义而失败，由推进步骤的启动失败补偿收尾）；要看清扫的用例经
# `fake_ecs` 把组合根里那一个 ECS client 换成 `_FakeEcs`。

from moto import mock_aws  # noqa: E402

from gherkai_core.adapters.run_store.ddb import DynamoDBRunStore  # noqa: E402

_RUNS_TABLE = "gherkai-runs"
_EVENTS_TABLE = "gherkai-events"
_BUCKET = "gherkai-artifacts"
_SCHEDULE_GROUP = "gherkai-schedules"
# 替身环境里部署所在的账户：IaC 注入的 ARN 与下面授权清单的核对都用它
_ACCOUNT = "000000000000"
_KICKER_ARN = f"arn:aws:lambda:us-east-1:{_ACCOUNT}:function:gherkai-kicker"
_SCHEDULER_ROLE_ARN = f"arn:aws:iam::{_ACCOUNT}:role/gherkai-timeout-scheduler"


def _jobs_objects():
    """提交一侧装配的 jobs 对象存取（同一个产物桶、命名真源的定义前缀，同 submit 经 compose 装配的那一份）。须在 cloud_env 之内调用。"""
    import boto3
    from gherkai_core.adapters.run_store.jobs_object import S3JobsObjects
    from gherkai_runtime import names

    return S3JobsObjects(boto3.client("s3", region_name="us-east-1"), _BUCKET, names.DEFINITIONS_PREFIX)


@pytest.fixture
def cloud_env(monkeypatch):
    """moto 内存 runs/events 表 + 桶 + 专用 schedule group + 推进器 Lambda 的 env（先盖假凭证、再 mock，绝不连真 AWS）。env 带 IaC
    注入的一次性定时触发的目标与执行角色（KICKER_ARN / SCHEDULER_ROLE_ARN），两族触发建进 moto 里的 `gherkai-schedules`。"""
    import boto3

    for k, v in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing",
                 "AWS_SESSION_TOKEN": "testing", "AWS_DEFAULT_REGION": "us-east-1"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("AWS_ENDPOINT_URL", raising=False)
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name="us-east-1")
        runs = ddb.create_table(
            TableName=_RUNS_TABLE,
            KeySchema=[{"AttributeName": "run_id", "KeyType": "HASH"},
                       {"AttributeName": "item_type", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": "run_id", "AttributeType": "S"},
                                  {"AttributeName": "item_type", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST")
        events = ddb.create_table(
            TableName=_EVENTS_TABLE,
            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"},
                       {"AttributeName": "seq", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"},
                                  {"AttributeName": "seq", "AttributeType": "N"}],
            BillingMode="PAY_PER_REQUEST")
        boto3.client("s3", region_name="us-east-1").create_bucket(Bucket=_BUCKET)
        boto3.client("ecs", region_name="us-east-1").create_cluster(clusterName="gherkai-cluster")
        scheduler = boto3.client("scheduler", region_name="us-east-1")
        scheduler.create_schedule_group(Name=_SCHEDULE_GROUP)
        for k, v in {"REGION": "us-east-1", "RUNS_TABLE": _RUNS_TABLE, "EVENTS_TABLE": _EVENTS_TABLE,
                     "ARTIFACTS_BUCKET": _BUCKET, "CLUSTER": "gherkai-cluster", "PREFIX": "gherkai-",
                     "SUBNETS": "subnet-1", "SECURITY_GROUPS": "sg-1",
                     # 部署侧 per-run cap（IaC 现值，ADR 0034 机制四）；单 job 的用例照样只起 1 个
                     "MAX_CONCURRENCY": "4",
                     "KICKER_ARN": _KICKER_ARN, "SCHEDULER_ROLE_ARN": _SCHEDULER_ROLE_ARN}.items():
            monkeypatch.setenv(k, v)
        # events 表两种句柄：Table 资源只写种子数据与核对存下的属性；读写 events 表的生产 code 用低层 client（`reconciler._backend`）
        yield {"runs": runs, "events": events, "events_client": boto3.client("dynamodb", region_name="us-east-1"),
               "scheduler": scheduler}


@pytest.fixture
def fake_ecs(cloud_env, monkeypatch):
    """把组合根里那一个 ECS client 换成 `_FakeEcs`（清扫、job 到点停止与起 task 共用它），其余句柄照旧是 moto。"""
    import dataclasses

    ecs = _FakeEcs()
    real = reconciler._backend
    monkeypatch.setattr(reconciler, "_backend", lambda: dataclasses.replace(real(), ecs=ecs))
    return ecs


def _build(run_id: str):
    """过闸、装配，返回装配结果；闸不放行时返回 None。测试用的组合：生产里各入口各自调闸与装配。"""
    backend = reconciler._backend()
    result = reconciler._gate(run_id, backend)
    return reconciler._assemble(run_id, result.meta, backend) if result.gate is reconciler._Gate.ADMITTED else None


# 提交侧 preflight 解析出的 novaact worker revision ARN（ADR 0038）——**显式 revision、非 family 名**。
# 绝大多数用例只关心「推进器认不认 definition 里的这一份」，故 _seed_run 默认带上它（即打通后的正常形态）；
# 缺该字段的情形（定义违约：标 error、不解析默认指针）由下面专门那组用例显式置 None 来验。
_WORKER_REV = f"arn:aws:ecs:us-east-1:{_ACCOUNT}:task-definition/gherkai-novaact-worker:7"
_SENTINEL = object()


def _seed_run(runs_table, *, detached: bool = True, max_concurrency: int | None = None,
              worker_task_defs=_SENTINEL, extra_http_headers=None, session_warmup_url=None,
              run_id: str = "run-1", deadline_at: str = "2999-01-01T00:00:00+00:00",
              scopes: tuple[str, ...] = ("a",)) -> DynamoDBRunStore:
    """建一个全 pending 的 run（缺省单 job `a`，后台执行标记按参数）——同 submit 的 create_run 形态。
    `extra_http_headers` / `session_warmup_url` 是隧道模式随 definition 走的两个值（ADR 0035 决策 4、ADR 0051 决策 13）。运行期限缺省远在
    任何时刻之后、不起作用。"""
    store = DynamoDBRunStore(runs_table, jobs_objects=_jobs_objects(), detached=detached)
    jobs = tuple(Job(scope_id=sid, scope_name=sid, engine="novaact",
                     scenarios=(Scenario(id=f"{sid}:1", name="s", steps=(Step(0, "Given", "x"),)),), timeout_s=300.0)
                 for sid in scopes)
    if worker_task_defs is _SENTINEL:
        worker_task_defs = {"novaact": _WORKER_REV}
    store.create_run(
        RunMeta(run_id=run_id, created_at="t0", jobs=jobs, max_concurrency=max_concurrency,
                worker_variant="base" if worker_task_defs else None,
                worker_task_defs=worker_task_defs,
                extra_http_headers=tuple(extra_http_headers.items()) if extra_http_headers else None,
                session_warmup_url=session_warmup_url, deadline_at=deadline_at, worker_protocol_version=WORKER_PROTOCOL_VERSION),
        RunState(run_id=run_id, status=Status.PENDING, jobs={sid: JobState(sid, Status.PENDING) for sid in scopes},
                 started_at="t0"))
    return store


# ---------- 两个推进 handler 经 boto3 发出的调用都在授权清单里（ADR 0033「IAM 最小权限」节「两个推进 Lambda 的执行角色」表）----------
# 本文件的每个用例都记下两个推进 handler（`reconciler.handler`、`reconciler.kicker_handler`）执行期间发出的每一次 AWS 调用：经 botocore
# 的（moto 替身上的读写）与经 `_FakeEcs` 的（替身上的 ECS）。用例收尾时把每一次按 AWS 的授权规则换算成要求的「动作 × 资源」
# （`_needs_of`），核对每一项都由 `advancer_grants` 的清单允许、且不落在 `advancer_denials` 的显式拒绝之内（路径上出现对定义前缀或
# 应用前缀的写即报出）；清单与合成模板由 test_stack.py 比全集。
# 只记 handler 自己的调用，判法见 `_handler_call_site`：种子数据、断言、钩子自己发出的调用，以及夹在 Lambda code 与 handler 入口之间的
# 钩子与探针里的调用都不记；替身客户端与把调用直接转交给记录包装的故障注入照常记。不经 handler 的调用（直接调内部函数的用例）都不记。
# 这道核对的范围：有用例经两个 handler 走到的路径上，发出的每一种调用都在清单里。没有这样的用例的路径（只在直接调内部函数的用例里执行
# 的分支、没有用例执行的分支）上新加的调用它照不出；同一个调用点只在某一支里换了参数（例如只在一支里带上对象 tag），而那一支没有经
# handler 的用例时同样照不出。新分支补上经 handler 的用例才进入核对，照不出的由部署之后的核对与复核接住。换算表写的是对 AWS 授权规则的
# 理解，换算本身对不对（例如起 task 的请求带不带 cluster 的条件键）只有真实的权限评估能核：只读的几项已核过，写一侧要部署之后核，见
# ADR 0033 同一节「部署之后核的前提」一条。

import functools  # noqa: E402
import json  # noqa: E402
from typing import NamedTuple  # noqa: E402

import gherkai_core  # noqa: E402
import gherkai_runtime  # noqa: E402

from advancer_grants import ENGINES as _GRANT_ENGINES, advancer_denials, advancer_grants  # noqa: E402


@functools.lru_cache(maxsize=None)
def _real_path(filename: str) -> str:
    """调用栈上一帧的源文件取解析符号链接之后的路径，与 `_TESTS_DIR`、`_LAMBDA_CODE_DIRS` 同一种形态比较：仓库检出在带符号链接的路径
    下时，模块的 `co_filename` 与解析后的目录前缀不同，只解析一边会把本目录的帧认成库的帧。不是绝对路径的（`<string>` 之类生成的
    code）原样返回，不按当前目录解析。"""
    return os.path.realpath(filename) if os.path.isabs(filename) else filename


_TESTS_DIR = os.path.realpath(os.path.dirname(__file__)) + os.sep
# Lambda asset 里的 gherkai code：core 与 runtime 两个包，加 handler 源目录（stack.BackendStack.LAMBDA_ASSET_PACKAGES 里其余的包不发
# AWS 调用）。调用栈上第一个落在这里的帧即发出调用的位置
_LAMBDA_CODE_DIRS = tuple(os.path.realpath(os.path.dirname(p)) + os.sep
                          for p in (gherkai_core.__file__, gherkai_runtime.__file__, reconciler.__file__))
# 替身客户端的类名：handler 的调用经它们的方法转交，调用栈上出现这些方法时照常记
_CLIENT_STAND_INS = frozenset({"_FakeEcs", "_RecordingScheduler"})
# 包住两个 handler 的函数的名字（由 `_advancer_calls` 装上）：沿调用栈找到它，即这次调用出自 handler 执行期间
_HANDLER_ENTRY = "_advancer_handler_entry"
# 记录调用的那几个包装（由 `_advancer_calls` 装上）的 code 对象：按身份认出它们，直接调用它们的本目录帧即转交帧
_RECORDER_CODES: set = set()
# 换算资源要用的、部署注入推进器的几项 env（记在每次调用上：用例收尾时 env 可能已复原）
_DEPLOYED_ENV = ("REGION", "PREFIX", "RUNS_TABLE", "EVENTS_TABLE", "ARTIFACTS_BUCKET", "SCHEDULER_ROLE_ARN")


class _AwsCall(NamedTuple):
    """handler 执行期间的一次 AWS 调用：服务、操作、参数、客户端所在的区域、调用那一刻部署注入的 env，与发出它的 Lambda code 位置
    （解析符号链接之后的源文件路径与行号，报错时指出调用出自哪里；换算表的单元用例里没有位置）。"""

    service: str
    operation: str
    params: dict
    region: str | None
    env: dict
    site: tuple[str, int] | None = None


class _Need(NamedTuple):
    """一次调用要求的一项授权：动作、资源（与清单同一种标签写法）、请求带上的条件键（键与值的序对）。"""

    action: str
    resource: str
    context: tuple = ()


class _Unmapped(Exception):
    """换算表里没有这一种调用。"""


def _handler_call_site(recorder_frame) -> tuple[str, int] | None:
    """这次调用出自 handler 执行期间的 Lambda code 时，返回发出它的位置（解析符号链接之后的源文件路径与行号），否则为 None。

    从记录包装那一帧沿调用栈向外：库（botocore、boto3、moto）的帧跳过；遇到的第一个 Lambda code（`_LAMBDA_CODE_DIRS`）帧是发出调用的
    位置；再向外遇到 handler 的入口才算 handler 执行期间。本目录里的帧只在转交时跳过：替身客户端（`_CLIENT_STAND_INS`）的方法，或直接
    调用记录包装（或另一个转交帧）的帧，即替换 `_make_api_call`、替换替身实例上的方法的故障注入把 handler 的调用转交给记录包装。按身份与
    相邻关系认，不按函数名：钩子自己再发一次调用时，钩子那一帧之内紧邻的是 boto3 的帧、不是记录包装，这次调用按钩子发出的处理。别的
    本目录帧（种子数据、断言、钩子自己发出的调用，以及夹在 Lambda code 与 handler 入口之间的钩子与探针）出现即不记。帧的源文件与两类
    目录都取解析符号链接之后的路径比较（`_real_path`）。"""
    site = None
    passing = True  # 内侧紧邻的一帧是记录包装或转交帧
    frame = recorder_frame.f_back
    while frame is not None:
        code = frame.f_code
        path = _real_path(code.co_filename)
        if code in _RECORDER_CODES:
            passing = True
        elif path.startswith(_TESTS_DIR):
            if code.co_name == _HANDLER_ENTRY:
                return site
            if not (passing or code.co_qualname.split(".", 1)[0] in _CLIENT_STAND_INS):
                return None
            passing = True
        else:
            if site is None and path.startswith(_LAMBDA_CODE_DIRS):
                site = (path, frame.f_lineno)
            passing = False
        frame = frame.f_back
    return None


@pytest.fixture(autouse=True)
def _advancer_calls(monkeypatch):
    """记下这个用例里两个推进 handler 执行期间的每一次 AWS 调用（见本节开头），收尾时核对都在授权清单里，返回记下的调用。
    用同一个 monkeypatch：用例里替换的 `_make_api_call` 包在这一层外面，复原时按相反的次序一并撤回。"""
    import botocore.client

    calls: list[_AwsCall] = []

    def record(service: str, operation: str, params: dict, region: str | None) -> None:
        site = _handler_call_site(sys._getframe(1))  # 0 是本函数，1 是下面的记录包装
        if site is not None:
            calls.append(_AwsCall(service, operation, dict(params), region or os.environ.get("REGION"),
                                  {k: os.environ.get(k) for k in _DEPLOYED_ENV}, site))

    real_api_call = botocore.client.BaseClient._make_api_call

    def _make_api_call(client, operation_name, api_params):
        record(client.meta.service_model.service_name, operation_name, api_params, client.meta.region_name)
        return real_api_call(client, operation_name, api_params)

    _RECORDER_CODES.add(_make_api_call.__code__)
    monkeypatch.setattr(botocore.client.BaseClient, "_make_api_call", _make_api_call)
    for method in ("list_tasks", "describe_tasks", "stop_task", "run_task"):
        operation = "".join(part.capitalize() for part in method.split("_"))

        def fake_ecs_call(self, _real=getattr(_FakeEcs, method), _operation=operation, **kw):
            record("ecs", _operation, kw, None)
            return _real(self, **kw)

        _RECORDER_CODES.add(fake_ecs_call.__code__)
        monkeypatch.setattr(_FakeEcs, method, fake_ecs_call)
    for name in ("handler", "kicker_handler"):
        real_handler = getattr(reconciler, name)

        @functools.wraps(real_handler)
        def _advancer_handler_entry(event, context, _real=real_handler):
            return _real(event, context)

        monkeypatch.setattr(reconciler, name, _advancer_handler_entry)
    yield calls
    problems = _uncovered(calls)
    if problems:
        pytest.fail("两个推进 handler 执行期间发出了授权清单没有允许或显式拒绝的调用。没有授予的，先按 AWS 的授权规则核对，再把它一并补进"
                    " ADR 0033「IAM 最小权限」节「两个推进 Lambda 的执行角色」表、tests/advancer_grants.py 与 stack._advancer_function；"
                    "显式拒绝的是推进器不该有的写（定义前缀与应用前缀），改发出它的 code：\n" + "\n".join(problems),
                    pytrace=False)


def _cluster_arn(cluster: str | None, region: str) -> str:
    """请求里的 cluster（名字或 ARN；不给时是缺省 cluster）→ 条件键 `ecs:cluster` 的值，按 cluster 的 ARN 计。

    推进器给的是名字（部署注入的 `CLUSTER` 为 `{prefix}cluster`），这里把名字换成 ARN，是照「请求以名字给 cluster 时条件键的值是它的
    ARN」换算。替身证明不了这一点；列 task 的请求已在真实的权限评估下核过，起 task 的要部署之后核（ADR 0033「IAM 最小权限」节「部署
    之后核的前提」①⑤）。换算与真实的不符时这道核对照样通过，缺的权限要到部署之后才以 AccessDenied 暴露。"""
    if cluster and cluster.startswith("arn:"):
        return cluster
    return f"arn:aws:ecs:{region}:{_ACCOUNT}:cluster/{cluster or 'default'}"


def _task_arn(task: str, cluster_arn: str) -> str:
    """请求里的 task → 授权求值用的 task ARN（带 cluster 名的长格式）。真实形态原样；替身的 task ARN 不是真实形态，按请求的 cluster 与 ARN
    的末段拼出。"""
    if task.startswith("arn:aws:ecs:") and ":task/" in task:
        return task
    region = cluster_arn.split(":")[3]
    return f"arn:aws:ecs:{region}:{_ACCOUNT}:task/{cluster_arn.rsplit('/', 1)[-1]}/{task.rsplit('/', 1)[-1]}"


def _needs_of(call: _AwsCall) -> list[_Need]:
    """一次调用 → 它要求的授权（换算表）。换算按 AWS 的授权规则（服务授权参考与各服务的权限说明），不是 API 名到动作名的一对一：

    - DynamoDB：数据面的 API 与 IAM 动作同名，资源是表 ARN；对索引的 Query、Scan 的资源是索引 ARN（`表/index/索引名`）；带条件的写
      （`ConditionExpression`、`ReturnValuesOnConditionCheckFailure`）仍按 PutItem、UpdateItem 授权，强一致读仍是 GetItem、Query。
    - S3：GetObject 与 HeadObject 都按 `s3:GetObject` 授权；取不存在的键时，请求者有桶上的 `s3:ListBucket` 才得到 404（NoSuchKey），否则是
      403，推进器取 jobs 对象与判定明细都按「键不存在」分支（ADR 0030 决定六「jobs 对象取不到时」），所以每一次取对象另要求桶上的列举；
      PutObject 带 `Tagging` 另需 `s3:PutObjectTagging`，带 ACL 或对象锁定的参数另需对应的动作；列举对象与 HeadBucket 是桶上的
      `s3:ListBucket`。
    - ECS：RunTask 的资源是任务定义（带 revision 的 ARN），另需对这个 task 实际用的两个角色（task execution role 与 task role）的
      `iam:PassRole`（传给 `ecs-tasks.amazonaws.com`），带 tag 时另需 `ecs:TagResource`。两个角色按请求实际指定的换算：请求的
      `overrides` 里给了 `executionRoleArn` 或 `taskRoleArn` 时是给出的那个，按它的 ARN 记作另一个角色；没有给时是任务定义里的
      execution role 与这个引擎的 task role。清单以逻辑 id 记这两个角色，推进器的环境里也没有它们的 ARN，所以请求里显式给出的角色这里
      认不出是清单里的哪一个，一律报出；部署以后若把角色的 ARN 注入推进器、请求按它给出，换算要改成按注入的 ARN 认。DescribeTasks、
      StopTask 的资源是 task ARN；ListTasks 按条件键 `ecs:cluster` 求值；请求不给 cluster 时是缺省 cluster。
    - Scheduler：CreateSchedule 的资源是 `schedule/<group>/<名字>`（不给 group 时是 default）；`ActionAfterCompletion=DELETE` 另需同一资源上的
      `scheduler:DeleteSchedule`（ADR 0033 资源清单 15.）；Target 里的执行角色要 `iam:PassRole`，`iam:PassedToService` 为
      `scheduler.amazonaws.com`。

    换算表里没有的调用抛 `_Unmapped`：新用到一种调用时先在这里按 AWS 的规则补上换算，再核对清单。

    资源按 AWS 的资源标识比，各服务比的维度不同：
    - DynamoDB 的表 ARN 带区域与账户：请求给表名时按客户端所在的区域与替身账户拼成 ARN，给 ARN 时原样用；与部署所在区域、替身账户里
      本表的 ARN 相等才记作清单里的标签（`RunsTable`、`EventsTable` 代表合成模板里 `Fn::GetAtt` 出的表 ARN），发到别的区域的同名表、
      别的账户的表都记作另一张表。
    - S3 的对象与桶 ARN 不带区域与账户（桶名全局唯一）：按桶名与键比，与客户端所在的区域无关。
    - ECS 的 cluster、task 与任务定义按 ARN 比：请求给名字时按客户端所在的区域与替身账户拼成 ARN，给 ARN 时原样用，其中的区域与账户
      一并比到。经 `_FakeEcs` 的调用拿不到客户端的区域，按部署注入的 REGION 记；生产里 ECS 客户端的区域由
      `test_build_hands_the_deployed_fargate_config_to_the_worker_task` 核。
    - Scheduler 的 schedule ARN 按客户端所在的区域与替身账户拼成；执行角色按完整的 ARN 比。
    替身环境只有一个账户（`_ACCOUNT`），清单也按它展开。"""
    env, p, op = call.env, call.params, call.operation
    region = call.region or env["REGION"]
    if call.service == "dynamodb":
        own_tables = {f"arn:aws:dynamodb:{env['REGION']}:{_ACCOUNT}:table/{env[key]}": label
                      for key, label in (("RUNS_TABLE", "RunsTable"), ("EVENTS_TABLE", "EventsTable"))}

        def table(name: str) -> str:
            arn = name if name.startswith("arn:") else f"arn:aws:dynamodb:{region}:{_ACCOUNT}:table/{name}"
            return own_tables.get(arn, f"表 {arn}")

        if op in ("GetItem", "PutItem", "UpdateItem", "DeleteItem", "Query", "Scan", "DescribeTable"):
            resource = table(p["TableName"])
            if op in ("Query", "Scan") and p.get("IndexName"):
                resource = f"{resource}/index/{p['IndexName']}"
            return [_Need(f"dynamodb:{op}", resource)]
        if op in ("BatchGetItem", "BatchWriteItem"):
            return [_Need(f"dynamodb:{op}", table(name)) for name in p["RequestItems"]]
    elif call.service == "s3":
        bucket = "ArtifactsBucket" if p.get("Bucket") == env["ARTIFACTS_BUCKET"] else f"桶 {p.get('Bucket')}"
        obj = f"{bucket}/{p.get('Key')}"
        if op in ("GetObject", "HeadObject"):
            return [_Need("s3:GetObject", obj), _Need("s3:ListBucket", bucket)]
        if op in ("PutObject", "CreateMultipartUpload"):
            needs = [_Need("s3:PutObject", obj)]
            if p.get("Tagging"):
                needs.append(_Need("s3:PutObjectTagging", obj))
            if any(k in p for k in ("ACL", "GrantFullControl", "GrantRead", "GrantReadACP", "GrantWriteACP")):
                needs.append(_Need("s3:PutObjectAcl", obj))
            if "ObjectLockMode" in p or "ObjectLockRetainUntilDate" in p:
                needs.append(_Need("s3:PutObjectRetention", obj))
            if "ObjectLockLegalHoldStatus" in p:
                needs.append(_Need("s3:PutObjectLegalHold", obj))
            return needs
        if op in ("UploadPart", "CompleteMultipartUpload"):
            return [_Need("s3:PutObject", obj)]
        if op == "AbortMultipartUpload":
            return [_Need("s3:AbortMultipartUpload", obj)]
        if op == "DeleteObject":
            return [_Need("s3:DeleteObject", obj)]
        if op in ("ListObjectsV2", "ListObjects", "HeadBucket"):
            return [_Need("s3:ListBucket", bucket)]
    elif call.service == "ecs":
        cluster = _cluster_arn(p.get("cluster"), region)
        if op == "ListTasks":
            return [_Need("ecs:ListTasks", "*", (("ecs:cluster", cluster),))]
        if op == "DescribeTasks":
            return [_Need("ecs:DescribeTasks", _task_arn(t, cluster), (("ecs:cluster", cluster),)) for t in p["tasks"]]
        if op == "StopTask":
            return [_Need("ecs:StopTask", _task_arn(p["task"], cluster), (("ecs:cluster", cluster),))]
        if op == "RunTask":
            task_def = p["taskDefinition"]
            if not task_def.startswith("arn:"):
                task_def = f"arn:aws:ecs:{region}:{_ACCOUNT}:task-definition/{task_def}"
            family = task_def.split(":task-definition/", 1)[1].split(":", 1)[0]
            overrides = p.get("overrides") or {}
            # 请求在 overrides 里指定了角色时传的是指定的那个，没有指定时才是任务定义里的
            execution_role = (f"角色 {overrides['executionRoleArn']}" if overrides.get("executionRoleArn")
                              else "TaskExecutionRole")
            task_role = (f"角色 {overrides['taskRoleArn']}" if overrides.get("taskRoleArn")
                         else next((f"TaskRole{e.capitalize()}" for e in _GRANT_ENGINES
                                    if family == f"{env['PREFIX']}{e}-worker"), f"任务定义 {family} 的 task role"))
            to_ecs = (("iam:PassedToService", "ecs-tasks.amazonaws.com"),)
            needs = [_Need("ecs:RunTask", task_def, (("ecs:cluster", cluster),)),
                     _Need("iam:PassRole", execution_role, to_ecs), _Need("iam:PassRole", task_role, to_ecs)]
            if p.get("tags") or p.get("propagateTags") not in (None, "NONE"):
                needs.append(_Need("ecs:TagResource", _task_arn("新起的 task", cluster)))
            return needs
    elif call.service == "scheduler":
        schedule = f"arn:aws:scheduler:{region}:{_ACCOUNT}:schedule/{p.get('GroupName') or 'default'}/{p['Name']}"
        if op == "CreateSchedule":
            needs = [_Need("scheduler:CreateSchedule", schedule)]
            if p.get("ActionAfterCompletion") == "DELETE":
                needs.append(_Need("scheduler:DeleteSchedule", schedule))
            role = p["Target"]["RoleArn"]
            needs.append(_Need("iam:PassRole", "TimeoutSchedulerRole" if role == env["SCHEDULER_ROLE_ARN"] else f"角色 {role}",
                               (("iam:PassedToService", "scheduler.amazonaws.com"),)))
            return needs
        if op in ("DeleteSchedule", "GetSchedule"):
            return [_Need(f"scheduler:{op}", schedule)]
    raise _Unmapped(f"{call.service} {op}")


def _iam_match(value: str, pattern: str) -> bool:
    """IAM 的通配匹配：`*` 匹配任意个字符（含 `/`），`?` 匹配一个字符，其余逐字比较。"""
    regex = "".join(".*" if ch == "*" else "." if ch == "?" else re.escape(ch) for ch in pattern)
    return re.fullmatch(regex, value, flags=re.S) is not None


def _condition_holds(condition: str, context: dict) -> bool:
    """清单里一项授权的条件对这次请求成立否（只认清单用到的两种运算符，别的直接失败）。请求没有带上条件键时条件不成立。"""
    if not condition:
        return True
    for operator, pairs in json.loads(condition).items():
        assert operator in ("ArnEquals", "StringEquals"), f"换算表不认识的条件运算符：{operator}"
        for key, wanted in pairs.items():
            if context.get(key) not in (wanted if isinstance(wanted, list) else [wanted]):
                return False
    return True


def _granting(need: _Need, grants) -> list[tuple[str, str, str]]:
    """清单里匹配这一项的那些条目（动作、资源与条件都成立）；对允许的部分即授予它的，对显式拒绝的部分即拒绝它的。"""
    return [g for g in grants
            if _iam_match(need.action, g[0]) and _iam_match(need.resource, g[1]) and _condition_holds(g[2], dict(need.context))]


def _listed_for(call: _AwsCall) -> dict:
    return advancer_grants(region=call.env["REGION"], account=_ACCOUNT, prefix=call.env["PREFIX"])


def _call_kind(call: _AwsCall) -> str:
    """调用的种类：服务与操作，连同会改变所需动作的参数。"""
    p = call.params
    if call.operation == "PutObject":
        return f"s3 PutObject（{'带' if p.get('Tagging') else '不带'}对象 tag）"
    if call.operation in ("Query", "Scan"):
        whole = "按主键" if call.operation == "Query" else "整表"
        return f"dynamodb {call.operation}（{'索引 ' + p['IndexName'] if p.get('IndexName') else whole}）"
    return f"{call.service} {call.operation}"


def _shown(need: _Need) -> str:
    return f"{need.action} 于 {need.resource}" + (f"（条件键 {dict(need.context)}）" if need.context else "")


def _uncovered(calls: list[_AwsCall]) -> list[str]:
    """每一种调用里清单没有允许、或落在显式拒绝之内的部分，一种（连同发出它的位置）一行；都允许且都不被拒绝时为空表。"""
    lines: list[str] = []
    for call in calls:
        kind = _call_kind(call) + (f"（出自 {call.site[0]}:{call.site[1]}）" if call.site else "")
        try:
            needs = _needs_of(call)
        except _Unmapped as exc:
            line = f"{kind}：换算表里没有这一种调用（{exc}），先在 `_needs_of` 按 AWS 的授权规则补上换算"
        else:
            # IAM 的求值里显式拒绝优先于允许：整桶对象的允许覆盖得到的写，落在拒绝之内照样不成立，两者分开判、分开报
            grants, denials = _listed_for(call), advancer_denials()
            missing = [_shown(n) for n in needs if not _granting(n, grants)]
            denied = [_shown(n) for n in needs if _granting(n, denials)]
            if not (missing or denied):
                continue
            line = f"{kind}：" + "；".join(([f"清单没有授予 {'；'.join(missing)}"] if missing else [])
                                         + ([f"清单显式拒绝 {'；'.join(denied)}"] if denied else []))
        if line not in lines:
            lines.append(line)
    return lines


def _call(service: str, operation: str, **params) -> _AwsCall:
    """换算表的单元用例用的一次调用：env 与 cloud_env 注入推进器的相同，没有发出它的位置。"""
    env = {"REGION": "us-east-1", "PREFIX": "gherkai-", "RUNS_TABLE": _RUNS_TABLE, "EVENTS_TABLE": _EVENTS_TABLE,
           "ARTIFACTS_BUCKET": _BUCKET, "SCHEDULER_ROLE_ARN": _SCHEDULER_ROLE_ARN}
    return _AwsCall(service, operation, params, "us-east-1", env)


@pytest.mark.parametrize("call, needs", [
    pytest.param(_call("s3", "PutObject", Bucket=_BUCKET, Key="reports/run-1/jobs-in/a.json", Tagging="gherkai=job-in"),
                 [_Need("s3:PutObject", "ArtifactsBucket/reports/run-1/jobs-in/a.json"),
                  _Need("s3:PutObjectTagging", "ArtifactsBucket/reports/run-1/jobs-in/a.json")], id="put-with-tag"),
    pytest.param(_call("s3", "HeadObject", Bucket=_BUCKET, Key="definitions/run-1/x.json"),
                 [_Need("s3:GetObject", "ArtifactsBucket/definitions/run-1/x.json"), _Need("s3:ListBucket", "ArtifactsBucket")],
                 id="head-object-is-get-object"),
    pytest.param(_call("dynamodb", "Query", TableName=_RUNS_TABLE, IndexName="status_group-run_id-index"),
                 [_Need("dynamodb:Query", "RunsTable/index/status_group-run_id-index")], id="query-on-an-index"),
    pytest.param(_call("dynamodb", "GetItem", TableName=_RUNS_TABLE)._replace(region="eu-west-1"),
                 [_Need("dynamodb:GetItem", f"表 arn:aws:dynamodb:eu-west-1:{_ACCOUNT}:table/{_RUNS_TABLE}")],
                 id="a-table-name-in-another-region-is-another-table"),
    pytest.param(_call("dynamodb", "GetItem", TableName=f"arn:aws:dynamodb:us-east-1:{_ACCOUNT}:table/{_RUNS_TABLE}"),
                 [_Need("dynamodb:GetItem", "RunsTable")], id="the-table-arn-is-the-same-table-as-its-name"),
    pytest.param(_call("ecs", "ListTasks", startedBy="run-1"),
                 [_Need("ecs:ListTasks", "*", (("ecs:cluster", f"arn:aws:ecs:us-east-1:{_ACCOUNT}:cluster/default"),))],
                 id="list-without-cluster-is-the-default-cluster"),
    pytest.param(_call("ecs", "RunTask", cluster="gherkai-cluster", taskDefinition=_WORKER_REV,
                       overrides={"containerOverrides": []}),
                 [_Need("ecs:RunTask", _WORKER_REV, (("ecs:cluster", f"arn:aws:ecs:us-east-1:{_ACCOUNT}:cluster/gherkai-cluster"),)),
                  _Need("iam:PassRole", "TaskExecutionRole", (("iam:PassedToService", "ecs-tasks.amazonaws.com"),)),
                  _Need("iam:PassRole", "TaskRoleNovaact", (("iam:PassedToService", "ecs-tasks.amazonaws.com"),))],
                 id="run-task-passes-the-roles-of-its-task-definition"),
    pytest.param(_call("ecs", "RunTask", cluster="gherkai-cluster", taskDefinition=_WORKER_REV,
                       overrides={"taskRoleArn": f"arn:aws:iam::{_ACCOUNT}:role/r1",
                                  "executionRoleArn": f"arn:aws:iam::{_ACCOUNT}:role/r2"}),
                 [_Need("ecs:RunTask", _WORKER_REV, (("ecs:cluster", f"arn:aws:ecs:us-east-1:{_ACCOUNT}:cluster/gherkai-cluster"),)),
                  _Need("iam:PassRole", f"角色 arn:aws:iam::{_ACCOUNT}:role/r2", (("iam:PassedToService", "ecs-tasks.amazonaws.com"),)),
                  _Need("iam:PassRole", f"角色 arn:aws:iam::{_ACCOUNT}:role/r1", (("iam:PassedToService", "ecs-tasks.amazonaws.com"),))],
                 id="run-task-passes-the-roles-its-request-names"),
    pytest.param(_call("scheduler", "CreateSchedule", Name="run-timer-x", GroupName=_SCHEDULE_GROUP, ActionAfterCompletion="DELETE",
                       Target={"Arn": _KICKER_ARN, "RoleArn": _SCHEDULER_ROLE_ARN}),
                 [_Need("scheduler:CreateSchedule", f"arn:aws:scheduler:us-east-1:{_ACCOUNT}:schedule/gherkai-schedules/run-timer-x"),
                  _Need("scheduler:DeleteSchedule", f"arn:aws:scheduler:us-east-1:{_ACCOUNT}:schedule/gherkai-schedules/run-timer-x"),
                  _Need("iam:PassRole", "TimeoutSchedulerRole", (("iam:PassedToService", "scheduler.amazonaws.com"),))],
                 id="schedule-deleted-after-completion"),
])
def test_the_call_guard_converts_calls_by_the_aws_authorization_rules(call, needs):
    """换算不是 API 名到动作名的一对一（`_needs_of` 的依据）：带对象 tag 的 PutObject 另需 PutObjectTagging，HeadObject 按 GetObject 授权、
    取对象另需桶上的列举，对索引的 Query 的资源是索引，DynamoDB 的资源是表 ARN（表名按客户端所在的区域与账户补全，发到别的区域的同名表
    是另一张表，给出部署所在区域的本表 ARN 与给表名是同一张），不给 cluster 的 ListTasks 按缺省 cluster 求值，RunTask 传的角色按请求
    实际指定的换算（只覆盖容器的 env 时是任务定义里的两个，overrides 里给出角色时是给出的那个），完成之后删除的定时触发另需
    DeleteSchedule 并把执行角色传给 Scheduler。"""
    assert _needs_of(call) == needs


@pytest.mark.parametrize("call", [
    pytest.param(_call("dynamodb", "PutItem", TableName=_RUNS_TABLE), id="runs-table-put"),
    pytest.param(_call("dynamodb", "Scan", TableName=_EVENTS_TABLE), id="events-table-scan"),
    pytest.param(_call("dynamodb", "Query", TableName=_RUNS_TABLE, IndexName="status_group-run_id-index"), id="index-query"),
    pytest.param(_call("s3", "DeleteObject", Bucket=_BUCKET, Key="reports/run-1/index.html"), id="delete-object"),
    pytest.param(_call("s3", "GetObject", Bucket="another-bucket", Key="x"), id="another-bucket"),
    pytest.param(_call("ecs", "ListTasks", startedBy="run-1"), id="list-without-cluster"),
    pytest.param(_call("ecs", "StopTask", cluster="gherkai-cluster2", task="arn:task/1"), id="stop-in-a-cluster-named-alike"),
    pytest.param(_call("ecs", "DescribeTasks", cluster="other", tasks=["arn:task/1"]), id="describe-in-another-cluster"),
    pytest.param(_call("ecs", "RunTask", cluster="gherkai-cluster", taskDefinition="gherkai-novaact-worker"), id="run-by-family"),
    pytest.param(_call("ecs", "RunTask", cluster="other", taskDefinition=_WORKER_REV), id="run-in-another-cluster"),
    pytest.param(_call("ecs", "RunTask", taskDefinition=_WORKER_REV), id="run-without-cluster"),
    pytest.param(_call("ecs", "RunTask", cluster="gherkai-cluster", taskDefinition=_WORKER_REV,
                       overrides={"taskRoleArn": f"arn:aws:iam::{_ACCOUNT}:role/another"}), id="run-with-another-task-role"),
    pytest.param(_call("ecs", "RunTask", cluster="gherkai-cluster", taskDefinition=_WORKER_REV,
                       overrides={"executionRoleArn": f"arn:aws:iam::{_ACCOUNT}:role/another"}),
                 id="run-with-another-execution-role"),
    pytest.param(_call("s3", "PutObject", Bucket=_BUCKET, Key="definitions/run-1/x.json"), id="write-under-the-definitions-prefix"),
    pytest.param(_call("s3", "PutObject", Bucket=_BUCKET, Key="apps/0123/app.apk", Tagging="gherkai=app"),
                 id="tagged-write-under-the-app-prefix"),
    pytest.param(_call("scheduler", "CreateSchedule", Name="x", ActionAfterCompletion="DELETE",
                       Target={"Arn": _KICKER_ARN, "RoleArn": _SCHEDULER_ROLE_ARN}), id="schedule-in-the-default-group"),
    pytest.param(_call("lambda", "Invoke", FunctionName="gherkai-kicker"), id="unmapped-service"),
    pytest.param(_call("dynamodb", "TransactWriteItems", TransactItems=[]), id="unmapped-operation"),
    pytest.param(_call("dynamodb", "GetItem", TableName=_RUNS_TABLE)._replace(region="eu-west-1"),
                 id="runs-table-named-alike-in-another-region"),
    pytest.param(_call("dynamodb", "Query", TableName=_EVENTS_TABLE)._replace(region="eu-west-1"),
                 id="events-table-named-alike-in-another-region"),
    pytest.param(_call("dynamodb", "GetItem", TableName=f"arn:aws:dynamodb:us-east-1:111111111111:table/{_RUNS_TABLE}"),
                 id="runs-table-named-alike-in-another-account"),
    pytest.param(_call("ecs", "ListTasks", cluster="gherkai-cluster", startedBy="run-1")._replace(region="eu-west-1"),
                 id="list-in-a-cluster-named-alike-in-another-region"),
    pytest.param(_call("scheduler", "CreateSchedule", Name="x", GroupName=_SCHEDULE_GROUP, ActionAfterCompletion="DELETE",
                       Target={"Arn": _KICKER_ARN, "RoleArn": _SCHEDULER_ROLE_ARN})._replace(region="eu-west-1"),
                 id="schedule-in-a-group-named-alike-in-another-region"),
])
def test_the_call_guard_reports_a_call_the_list_does_not_cover(call):
    """清单没有授予的、清单显式拒绝的、或换算表里没有的调用都报出来（本节夹具收尾时据此让用例失败）：runs 表的 PutItem、events 表的
    Scan、对索引的 Query、删对象、别的桶、不带 cluster 或在别的 cluster（含名字以本 cluster 名开头的）里列、描述与停 task、按 family
    名起 task、在别的 cluster 里或不给 cluster 起 task、起 task 时显式传清单之外的 task role 或 execution role、写定义前缀与应用前缀下的
    对象（带不带对象 tag）、建在 default group 里的定时触发
    都要报；不认识的服务与操作同样报。资源带区域与账户的服务按完整的资源标识比：发到别的区域的同名表、cluster 与 group，别的账户的
    同名表，都不是清单里的那一个。"""
    assert len(_uncovered([call])) == 1, _uncovered([call])


def test_the_call_guard_lets_the_listed_calls_through():
    """对偶：清单里有的照常放过，防止核对恒报。"""
    calls = [
        _call("dynamodb", "GetItem", TableName=_RUNS_TABLE, ConsistentRead=True),
        _call("dynamodb", "UpdateItem", TableName=_RUNS_TABLE, ConditionExpression="#st IN (:pending, :running)"),
        _call("dynamodb", "PutItem", TableName=_EVENTS_TABLE, ConditionExpression="attribute_not_exists(#pk)"),
        _call("s3", "PutObject", Bucket=_BUCKET, Key="reports/run-1/jobs-in/a.json", Tagging="gherkai=job-in"),
        _call("ecs", "StopTask", cluster="gherkai-cluster", task=f"arn:aws:ecs:us-east-1:{_ACCOUNT}:task/gherkai-cluster/abc"),
        _call("ecs", "RunTask", cluster="gherkai-cluster", taskDefinition=_WORKER_REV),
        _call("s3", "GetObject", Bucket=_BUCKET, Key="definitions/run-1/x.json"),  # 读定义前缀下的 jobs 对象不在拒绝之内
        _call("s3", "PutObject", Bucket=_BUCKET, Key="reports/run-1/index.html"),
        _call("dynamodb", "GetItem", TableName=f"arn:aws:dynamodb:us-east-1:{_ACCOUNT}:table/{_RUNS_TABLE}"),  # 以本表 ARN 给出
        # S3 的资源标识不带区域与账户（桶名全局唯一），客户端在哪个区域都是同一个桶
        _call("s3", "GetObject", Bucket=_BUCKET, Key="reports/run-1/jobs/x.json")._replace(region="eu-west-1"),
    ]
    assert _uncovered(calls) == []


@pytest.mark.parametrize("reserved", ["definitions/", "apps/"])
@pytest.mark.parametrize("tagging", [None, "gherkai=job-in"], ids=["untagged", "tagged"])
def test_the_call_guard_reports_a_write_into_a_reserved_prefix_as_denied(reserved, tagging):
    """定义前缀与应用前缀下的写落在清单的显式拒绝之内（`advancer_denials`）：整桶对象的允许覆盖它，报的是拒绝，不是没有授予。不按显式拒绝
    判时这两种写都被放过。"""
    params = {"Bucket": _BUCKET, "Key": f"{reserved}run-1/jobs-in/a.json"} | ({"Tagging": tagging} if tagging else {})
    [line] = _uncovered([_call("s3", "PutObject", **params)])
    assert "清单显式拒绝 s3:PutObject" in line and "没有授予" not in line, line
    assert ("s3:PutObjectTagging" in line) == bool(tagging), line


@pytest.mark.parametrize("reserved", ["definitions", "apps"])
def test_the_call_guard_reports_a_handler_write_into_a_reserved_prefix(cloud_env, monkeypatch, _advancer_calls, reserved):
    """经 handler 的路径上出现对定义前缀或应用前缀的写，这道记录即报出：把推进器的报告前缀换成两个前缀之一（按 ADR 0033「资源清单」3.，
    云端命令要在入口拒绝这样的报告前缀；这里只为让 handler 的写落到那里），起 task 时写下的 job 输入落在其下，记下的这次带对象 tag 的写报为
    清单显式拒绝。核对之后清空记录：这条用例要的就是这次报错，收尾时不再报。"""
    monkeypatch.setenv("REPORT_DIR", reserved)
    store = _seed_run(cloud_env["runs"])
    assert typed(lambda_exit(reconciler.handler, {"Records": [_stream_record("run-1#a")]}, None)) == typed(
        _ROUND_WITH_MOTO_REFUSING_RUN_TASK)
    assert store.load_run_state("run-1").jobs["a"].status == Status.RUNNING, "没有起 task，job 输入没有写下，断言会空转"

    problems = _uncovered(_advancer_calls)
    _advancer_calls.clear()
    assert len(problems) == 1, problems
    assert "带对象 tag" in problems[0] and f"清单显式拒绝 s3:PutObject 于 ArtifactsBucket/{reserved}/run-1/jobs-in/" in problems[0], \
        problems


def _moto_refused_run_task(raised) -> bool:
    """moto 的 ECS 里没有任务定义，起 task 的 RunTask 被拒：异常的类由 botocore 按服务模型生成（名为 ClientException、是 ClientError 的
    子类），说明是整句字面量（前半句是 botocore 对这次 RunTask 的写法，后半句是 moto 的原文，moto 的版本由锁文件固定）。"""
    import botocore.exceptions

    return (raised.type.__name__, issubclass(raised.type, botocore.exceptions.ClientError), raised.message) == (
        "ClientException", True,
        "An error occurred (ClientException) when calling the RunTask operation: Unable to describe task definition.")


# events 表流记录带来的一次推进，ECS 是 moto（不换 `fake_ecs`）：认领 a 之后起 task 被拒，推进步骤按启动失败补偿收尾，记一条带异常的警告。
# 上面一条与下面几条经 handler 的推进用例共用。那个异常的类由 botocore 按服务模型生成、随客户端所属的会话而定，按要素比
# （`_moto_refused_run_task`：类名、是 ClientError 的子类、整句）
_ROUND_WITH_MOTO_REFUSING_RUN_TASK = LambdaExit({"ok": True, "runs": ["run-1"]}, ["reconciler: run run-1 advanced (not done)"], [], [
    Logged("WARNING", "这个 job 没能启动，已按错误处理：run=run-1 scope=a",
           matching("moto 拒绝 RunTask 的 ClientException", _moto_refused_run_task))])


@pytest.mark.parametrize("role_key", ["taskRoleArn", "executionRoleArn"])
def test_the_call_guard_reports_a_handler_run_task_that_passes_a_role_outside_the_list(cloud_env, fake_ecs, _advancer_calls,
                                                                                    role_key):
    """推进器起 task 的请求在 overrides 里显式带上清单之外的角色时，这道记录按请求实际指定的角色换算 `iam:PassRole`、报出它：kicker 收到
    STATE 条目的新建、首轮推进起 task，发往 ECS 的请求在转交给记录之前被带上这个角色（模拟以后在这条路径上改了传的角色）。按任务定义的
    两个角色换算时这次调用被放过。核对之后清空记录：这条用例要的就是这次报错，收尾时不再报。"""
    role = f"arn:aws:iam::{_ACCOUNT}:role/not-in-the-list"
    forward = fake_ecs.run_task

    def run_task(**kw):
        return forward(**{**kw, "overrides": {**kw["overrides"], role_key: role}})

    fake_ecs.run_task = run_task
    _seed_run(cloud_env["runs"])
    assert typed(lambda_exit(reconciler.kicker_handler, {"Records": [_runs_stream_record("run-1")]}, None)) == typed(LambdaExit(
        {"ok": True, "runs": ["run-1"]}, ["kicker: run run-1 到允许运行的时间那一次的定时触发建好（2999-01-01T00:00:00+00:00）",
                                          "kicker: run run-1 允许运行的时间再过 5 分钟那一次的定时触发建好（2999-01-01T00:06:00+00:00）",
                                          "kicker: run run-1 advanced (not done)"], [], []))
    assert [t["overrides"].get(role_key) for t in fake_ecs.run_tasks] == [role], "没有起 task，断言会空转"

    problems = _uncovered(_advancer_calls)
    _advancer_calls.clear()
    assert len(problems) == 1, problems
    assert problems[0].startswith("ecs RunTask") and f"清单没有授予 iam:PassRole 于 角色 {role}" in problems[0], problems


def test_the_call_guard_records_only_what_the_handlers_send(cloud_env, monkeypatch, _advancer_calls):
    """只记 handler 自己的调用（本节开头）：种子数据与断言在 handler 之外，不记；handler 执行期间经本目录里的钩子插入的另一方写入也不记；
    handler 自己的读照常记。种子与钩子用的都是 runs 表的 PutItem，它不在清单里：记下来，这个用例收尾时就会报错。"""
    store = _seed_run(cloud_env["runs"])
    real_read_head = DynamoDBRunStore.read_head

    def read_head_then_another_writer_writes(self, run_id):
        head = real_read_head(self, run_id)
        cloud_env["runs"].put_item(Item={"run_id": "run-other", "item_type": "META"})
        return head

    monkeypatch.setattr(DynamoDBRunStore, "read_head", read_head_then_another_writer_writes)
    assert typed(lambda_exit(reconciler.handler, {"Records": [_stream_record("run-1#a")]}, None)) == typed(
        _ROUND_WITH_MOTO_REFUSING_RUN_TASK)
    assert store.load_run_state("run-1").jobs["a"].status == Status.RUNNING
    seen = {(c.service, c.operation, c.params.get("TableName")) for c in _advancer_calls}
    assert ("dynamodb", "GetItem", _RUNS_TABLE) in seen  # 闸读运行态：handler 自己的
    assert ("dynamodb", "PutItem", _RUNS_TABLE) not in seen  # 种子与钩子里的写


def test_the_call_guard_tells_a_forwarded_call_from_the_hooks_own_call(cloud_env, monkeypatch, _advancer_calls):
    """转交按身份与相邻关系认、不按函数名（`_handler_call_site`）：替换 `_make_api_call` 的钩子把 handler 的读转交给记录包装，照常记；同一个
    钩子在转交之前自己写另一方的条目，这次写不记。按函数名认时，钩子自己的那次写被记成 handler 发出的 runs 表 PutItem，这个用例收尾时
    按清单之外的调用失败。"""
    import botocore.client

    store = _seed_run(cloud_env["runs"])
    real_call = botocore.client.BaseClient._make_api_call
    wrote: list[None] = []

    def _make_api_call(self, operation_name, api_params):
        if operation_name == "GetItem" and not wrote:
            wrote.append(None)
            cloud_env["runs"].put_item(Item={"run_id": "run-other", "item_type": "META"})
        return real_call(self, operation_name, api_params)

    monkeypatch.setattr(botocore.client.BaseClient, "_make_api_call", _make_api_call)
    assert typed(lambda_exit(reconciler.handler, {"Records": [_stream_record("run-1#a")]}, None)) == typed(
        _ROUND_WITH_MOTO_REFUSING_RUN_TASK)

    assert wrote, "钩子没有写另一方的条目，断言会空转"
    assert store.load_run_state("run-1").jobs["a"].status == Status.RUNNING
    seen = {(c.service, c.operation, c.params.get("TableName")) for c in _advancer_calls}
    assert ("dynamodb", "GetItem", _RUNS_TABLE) in seen  # 经钩子转交的 handler 自己的读
    assert ("dynamodb", "PutItem", _RUNS_TABLE) not in seen  # 钩子自己的写


def test_the_call_guard_recognizes_this_directory_through_a_symlinked_path(cloud_env, monkeypatch, tmp_path, _advancer_calls):
    """仓库检出在带符号链接的路径下时，帧的源文件与两类目录取同一种形态比较（`_real_path`）：钩子的 code 以经符号链接的路径编译（源文件
    记成链接之下的本目录），它在 handler 执行期间自己写另一方的条目，照样按本目录的帧认出、不记。只解析目录一边时，这一帧被认成库的帧
    跳过，这次写被记成 handler 发出的 runs 表 PutItem，这个用例收尾时按清单之外的调用失败。"""
    link = tmp_path / "checkout"
    link.symlink_to(_TESTS_DIR.rstrip(os.sep), target_is_directory=True)
    source = ("def read_head_then_another_writer_writes(self, run_id):\n"
              "    head = real_read_head(self, run_id)\n"
              "    runs.put_item(Item={'run_id': 'run-other', 'item_type': 'META'})\n"
              "    return head\n")
    namespace = {"real_read_head": DynamoDBRunStore.read_head, "runs": cloud_env["runs"]}
    exec(compile(source, str(link / "hook_under_a_link.py"), "exec"), namespace)
    hook = namespace["read_head_then_another_writer_writes"]
    assert not hook.__code__.co_filename.startswith(_TESTS_DIR), "钩子的源文件没有落在符号链接之下，断言会空转"
    store = _seed_run(cloud_env["runs"])

    monkeypatch.setattr(DynamoDBRunStore, "read_head", hook)
    assert typed(lambda_exit(reconciler.handler, {"Records": [_stream_record("run-1#a")]}, None)) == typed(
        _ROUND_WITH_MOTO_REFUSING_RUN_TASK)

    assert cloud_env["runs"].get_item(Key={"run_id": "run-other", "item_type": "META"}).get("Item"), "钩子没有写另一方的条目"
    assert store.load_run_state("run-1").jobs["a"].status == Status.RUNNING
    seen = {(c.service, c.operation, c.params.get("TableName")) for c in _advancer_calls}
    assert ("dynamodb", "GetItem", _RUNS_TABLE) in seen  # 闸读运行态：handler 自己的
    assert ("dynamodb", "PutItem", _RUNS_TABLE) not in seen  # 钩子自己的写


def test_a_job_timeout_through_the_handler_writes_the_exit_of_a_task_already_stopped(cloud_env, fake_ecs, _advancer_calls):
    """经 kicker 入口的 job 到点停止遇到已停止、没有退出记录的 task（STOPPED 事件丢投）：不停 task，按 DescribeTasks 的结果写下真实的退出
    记录（`_stop_job` 里已停止的一支，ADR 0034「job timeout」节），之后照常推进。这一支只在经 handler 的用例里执行时，它发出的调用才经记录
    在授权清单里核对（本节开头）。"""
    from gherkai_core.adapters.event_log import DdbEventLog

    _seed_claimed_run(cloud_env, ["a"], deadline_at="2999-01-01T00:00:00+00:00")
    fake_ecs.add("arn:task/a", scope_id="a", desired="STOPPED", last="STOPPED", exitCode=0)

    assert typed(lambda_exit(reconciler.kicker_handler, {"run_id": "run-1", "timeout_scope": "a"}, None)) == typed(LambdaExit(
        {"ok": True, "runs": ["run-1"]},
        ["timeout-converge: run=run-1 scope=a task=arn:task/a 已停止，按这一遍取到的 task 状态写下退出记录（exit=0，超时停止：否）",
         "kicker: run run-1 done + committed", "sweep: run run-1：没有列出仍在执行的 task"], [], []))

    assert fake_ecs.stopped == []
    [exit_rec] = [r.exited for r in DdbEventLog(cloud_env["events_client"], _EVENTS_TABLE, "run-1", ["a"]).records() if r.kind == "exit"]
    assert (exit_rec.exit_code, exit_rec.timed_out) == (0, False)
    writes = [c for c in _advancer_calls if (c.operation, c.params.get("TableName")) == ("PutItem", _EVENTS_TABLE)]
    # 记下的只有 handler 经 DdbEventLog 的那一次写（种子数据不记）
    assert [c.site[0] for c in writes] == [os.path.realpath(sys.modules[DdbEventLog.__module__].__file__)]


def test_the_deadline_timer_through_the_handler_stops_the_running_jobs_then_advances(cloud_env, fake_ecs, _advancer_calls):
    """经 kicker 入口的期限那一次（不换替身的方法、不包推进步骤）：对执行中、没有退出记录的 job 逐个停止，运行中的发带超时哨兵的
    StopTask，找不到 task 的补写一条判为超时的未知退出，然后强制推进一次（ADR 0054 决策九第 1 条「期限那一次」）。停止与推进里发出的
    调用都经记录在授权清单里核对（本节开头）。"""
    from gherkai_core.adapters.event_log import DdbEventLog

    store = _seed_claimed_run(cloud_env, ["a", "gone"], deadline_at=_iso_ago(30))
    fake_ecs.add("arn:task/a", scope_id="a")

    assert typed(lambda_exit(reconciler.kicker_handler, _DEADLINE, None)) == typed(LambdaExit({"ok": True, "runs": ["run-1"]}, [
        "timeout-stop: run=run-1 scope=a task=arn:task/a（job 的墙钟预算用尽）",
        "timeout-converge: run=run-1 scope=gone 找不到这个 job 的 task，也没有它的退出记录，写下一条判为超时、退出码未知的退出记录",
        "kicker: run run-1 advanced (not done)"], [], []))

    # a 在 `_CLAIMED` 被认领、预算 300 秒，截止时刻早于期限（30 秒之前）：停止原因说是 job 的预算用尽
    assert fake_ecs.stopped == [
        {"cluster": "gherkai-cluster", "task": "arn:task/a", "reason": "gherkai-job-timeout: scope exceeded 300s budget"}]
    exits = [r for r in DdbEventLog(cloud_env["events_client"], _EVENTS_TABLE, "run-1", ["a", "gone"]).records() if r.kind == "exit"]
    assert [(r.scope_id, r.exited.exit_code, r.exited.timed_out) for r in exits] == [("gone", None, True)]
    assert store.load_run_state("run-1").jobs["gone"].status != Status.RUNNING  # 强制推进记下了它的终态
    kinds = {(c.service, c.operation) for c in _advancer_calls}
    assert {("ecs", "ListTasks"), ("ecs", "DescribeTasks"), ("ecs", "StopTask"),
            ("dynamodb", "PutItem"), ("dynamodb", "UpdateItem")} <= kinds


def test_the_handler_paths_use_every_listed_grant(cloud_env, fake_ecs, monkeypatch, _advancer_calls):
    """反面（记录不空转、清单不多授）：经两个 handler 走一遍几条典型路径，记下的调用换算出的授权覆盖清单的每一项。
    - kicker 收到 STATE 条目的新建（两个引擎各一个 job）：过闸（读运行态与头、取 jobs 对象），建 run 的两次定时触发，首轮推进里认领两个
      job，各写一个带对象 tag 的 job 输入、建 job 到点停止的触发、起两个 family 的 task；
    - job 到点停止（时钟已过两个 job 的截止时刻）：点查退出记录、在本 cluster 里列出与描述 task、停 task；之后推进里的防御扫对找不到
      task 的另一个 job 补写退出记录；
    - reconciler 收到退出记录：终态写、存判定明细，使 run 成为终态之后取回明细生成报告、清扫。
    清单里有一项没有任何路径用到时这里失败：要么从清单与 IaC 里删掉它，要么补上用到它的路径。"""
    from gherkai_core.adapters.event_log import DdbEventLog
    from gherkai_core.model import TERMINAL_STATUSES
    from gherkai_runtime import compose

    store = DynamoDBRunStore(cloud_env["runs"], jobs_objects=_jobs_objects(), detached=True)
    jobs = tuple(Job(scope_id=sid, scope_name=sid, engine=engine,
                     scenarios=(Scenario(id=f"{sid}:1", name="s", steps=(Step(0, "Given", "x"),)),), timeout_s=300.0)
                 for sid, engine in (("a", "novaact"), ("b", "midscene")))
    store.create_run(
        RunMeta(run_id="run-1", created_at="t0", jobs=jobs, max_concurrency=2, worker_variant="base",
                worker_task_defs={"novaact": _WORKER_REV,
                                  "midscene": f"arn:aws:ecs:us-east-1:{_ACCOUNT}:task-definition/gherkai-midscene-worker:3"},
                deadline_at="2999-01-01T00:00:00+00:00", worker_protocol_version=WORKER_PROTOCOL_VERSION),
        RunState(run_id="run-1", status=Status.PENDING, jobs={sid: JobState(sid, Status.PENDING) for sid in ("a", "b")},
                 started_at="t0"))

    assert typed(lambda_exit(reconciler.kicker_handler, {"Records": [_runs_stream_record("run-1")]}, None)) == typed(LambdaExit(
        {"ok": True, "runs": ["run-1"]}, ["kicker: run run-1 到允许运行的时间那一次的定时触发建好（2999-01-01T00:00:00+00:00）",
                                          "kicker: run run-1 允许运行的时间再过 5 分钟那一次的定时触发建好（2999-01-01T00:06:00+00:00）",
                                          "kicker: run run-1 advanced (not done)"], [], []))
    assert [store.load_run_state("run-1").jobs[sid].status for sid in ("a", "b")] == [Status.RUNNING, Status.RUNNING]
    assert len(fake_ecs.run_tasks) == 2

    later = compose.now() + _dt.timedelta(days=1)  # 过了两个 job 的截止时刻，远在运行期限之前
    monkeypatch.setattr(compose, "now", lambda: later)
    reconciler.kicker_handler({"run_id": "run-1", "timeout_scope": "a"}, None)
    assert fake_ecs.stopped, "job 到点停止没有停 task，断言会空转"

    DdbEventLog(cloud_env["events_client"], _EVENTS_TABLE, "run-1", ["a", "b"]).record_exit("a", 0, exited_at=later)
    reconciler.handler({"Records": [_exit_stream_record("run-1", "a")]}, None)
    assert store.load_run_state("run-1").status in TERMINAL_STATUSES

    assert _uncovered(_advancer_calls) == []
    listed = advancer_grants(region="us-east-1", account=_ACCOUNT, prefix="gherkai-")
    used = {g for call in _advancer_calls for need in _needs_of(call) for g in _granting(need, listed)}
    assert set(listed) - used == set(), f"没有路径用到：{sorted(set(listed) - used)}"


def test_reconciler_advances_a_run_without_the_background_flag(cloud_env):
    """后台执行标记不参与任何判断（ADR 0034 端到端 cloud 1b「触发过滤不看后台执行标记」）：不带它的 run 同样被推进、认领到那个 pending
    job。各入口按标记分流时这里失败。"""
    store = _seed_run(cloud_env["runs"], detached=False)
    assert typed(lambda_exit(reconciler.handler, {"Records": [_stream_record("run-1#a")]}, None)) == typed(
        _ROUND_WITH_MOTO_REFUSING_RUN_TASK)
    assert store.load_run_state("run-1").jobs["a"].status == Status.RUNNING


def test_reconciler_ticks_detached_run(cloud_env):
    """对偶（防「gate 恒真」的假绿）：detached run 照常推进——tick 真实运行、认领到那个 pending job。"""
    store = _seed_run(cloud_env["runs"], detached=True)
    assert typed(lambda_exit(reconciler.handler, {"Records": [_stream_record("run-1#a")]}, None)) == typed(
        _ROUND_WITH_MOTO_REFUSING_RUN_TASK)
    assert store.load_run_state("run-1").jobs["a"].status == Status.RUNNING


def test_build_wires_jobs_objects_so_the_full_definition_reads_back(cloud_env):
    """`_build` 装的 RunStore 带 jobs 对象的存取（ADR 0030 决定六「云端提交记录」条的「装配」一项）：提交一侧写进定义前缀的 jobs
    对象读得回，DocString 正文原样。漏装则 load_run_meta 对每个 run 都抛装配缺失。"""
    body = "第一行\n第二行"
    store = DynamoDBRunStore(cloud_env["runs"], jobs_objects=_jobs_objects(), detached=True)
    job = Job(scope_id="a", scope_name="a", engine="novaact",
              scenarios=(Scenario(id="a:1", name="s",
                                  steps=(Step(0, "Given", "x",
                                              argument=StepArgument(kind="docString", content=body)),)),), timeout_s=300.0)
    store.create_run(
        RunMeta(run_id="run-1", created_at="t0", jobs=(job,), worker_variant="base",
                worker_task_defs={"novaact": _WORKER_REV}, deadline_at="2999-01-01T00:00:00+00:00",
                worker_protocol_version=WORKER_PROTOCOL_VERSION),
        RunState(run_id="run-1", status=Status.PENDING, jobs={"a": JobState("a", Status.PENDING)},
                 started_at="t0"))

    built = _build("run-1")
    assert built is not None
    meta = built[0]
    assert meta.jobs[0].scenarios[0].steps[0].argument.content == body


def test_build_reuses_its_own_handles_and_builds_no_new_client(cloud_env, monkeypatch):
    """`_build` 的三层 store 全用它自己已建的那批句柄装配——compose 里建句柄的两个钩子在此一次都不该执行。

    这条同时是「region 不必传给 `build_cloud_stores`」的前提：region 在那边的唯一消费者就是这两个钩子。
    退回手工重造装配、或漏掉句柄注入，本用例即红（钩子被叫到就抛）。
    """
    from gherkai_runtime import compose

    def _boom(*a, **kw):
        raise AssertionError("句柄已注入，装配不该再建 client")

    monkeypatch.setattr(compose, "_make_ddb_table", _boom)
    monkeypatch.setattr(compose, "_make_ddb_client", _boom)
    monkeypatch.setattr(compose, "_make_s3_client", _boom)
    _seed_run(cloud_env["runs"], detached=True)

    built = _build("run-1")

    assert built is not None
    assert built[0].run_id == "run-1"   # META 真读回来了（装配可用，不是「钩子没执行因为整条路都没走」）


@pytest.mark.parametrize("prefix", ["gherkai-", "prod-"])
def test_build_arms_job_timeouts_in_the_schedule_group_of_the_deployed_prefix(cloud_env, monkeypatch, prefix):
    """组合根里两族共用的建立（`OneTimeSchedules`）只装配一次：group 名由部署前缀（env PREFIX）经命名真源推出，与 IaC 建 group、授
    IAM 资源域同一个函数（ADR 0033 资源清单 15.）；目标与执行角色取 IaC 注入的 KICKER_ARN / SCHEDULER_ROLE_ARN。`_build` 交给 job
    到点触发器的就是这一份。"""
    from gherkai_runtime import names

    monkeypatch.setenv("PREFIX", prefix)
    monkeypatch.setenv("KICKER_ARN", "arn:aws:lambda:us-east-1:000000000000:function:k")
    monkeypatch.setenv("SCHEDULER_ROLE_ARN", "arn:aws:iam::000000000000:role/r")
    seen: list[dict] = []
    real = reconciler.OneTimeSchedules
    watched: list = []
    real_watch = reconciler.EventBridgeTimeoutWatch

    def _capture(client, **kw):
        seen.append(kw)
        return real(client, **kw)

    monkeypatch.setattr(reconciler, "OneTimeSchedules", _capture)
    monkeypatch.setattr(reconciler, "EventBridgeTimeoutWatch", lambda schedules: watched.append(schedules) or real_watch(schedules))
    _seed_run(cloud_env["runs"], detached=True)

    assert _build("run-1") is not None
    assert seen == [{"kicker_arn": "arn:aws:lambda:us-east-1:000000000000:function:k",
                     "role_arn": "arn:aws:iam::000000000000:role/r",
                     "group_name": names.schedule_group_name(prefix)}]
    assert seen[0]["group_name"] == f"{prefix}schedules"
    assert len(watched) == 1 and watched[0].group_name == f"{prefix}schedules"


@pytest.mark.parametrize("missing", ["KICKER_ARN", "SCHEDULER_ROLE_ARN"])
def test_without_the_injected_target_or_role_no_one_time_schedule_is_assembled(cloud_env, monkeypatch, missing):
    """部署没有注入一次性定时触发的目标函数或执行角色时，组合根不装配两族共用的建立：job 到点触发器为 None（CloudLauncher 降级为
    防御扫），run 级的两次按建不成处理（见下面 STATE 条目新建的用例）。"""
    monkeypatch.delenv(missing)
    _seed_run(cloud_env["runs"], detached=True)
    assert reconciler._backend().schedules is None
    assert _build("run-1").launcher._timeout_watch is None


# ---------- 已收尾的 run 再被触发时各入口只清扫（判定真值销毁的第二道闸）----------

# 预置的那一份判定明细的标识（形态同 named_details.new_result_id：16 个小写十六进制字符）
_SEEDED_RESULT_ID = "5eed5eed5eed5eed"


def _seed_finished_run(cloud_env, *, status=Status.PASSED):
    """造「run 已收尾 + events 表只剩永不过期的退出记录」的形态，即 worker 事件被 TTL 删掉约 7 天后的真实样子，
    并预置那时已在 S3 的一份判定明细（键只由标识构成）与报告；job 已是终态时它的终态点名这一份，仍在执行时不点名。返回 (store, s3 client)。"""
    import boto3
    from gherkai_core.adapters.event_log import DdbEventLog
    from gherkai_core.model import TERMINAL_STATUSES

    store = DynamoDBRunStore(cloud_env["runs"], jobs_objects=_jobs_objects(), detached=True)
    job = Job(scope_id="a", scope_name="a", engine="novaact",
              scenarios=(Scenario(id="a:1", name="s", steps=(Step(0, "Given", "x"),)),), timeout_s=300.0)
    named = _SEEDED_RESULT_ID if status in TERMINAL_STATUSES else None
    store.create_run(
        RunMeta(run_id="run-1", created_at="t0", jobs=(job,), worker_task_defs={"novaact": _WORKER_REV}, deadline_at="2999-01-01T00:00:00+00:00",
                worker_protocol_version=WORKER_PROTOCOL_VERSION),
        RunState(run_id="run-1", status=status,
                 jobs={"a": JobState("a", status, claimed_at="2026-09-01T00:00:00+00:00", result_id=named)},
                 started_at="2026-09-01T00:00:00+00:00", ended_at="2026-09-01T00:03:00+00:00"))
    DdbEventLog(cloud_env["events_client"], _EVENTS_TABLE, "run-1", ["a"]).record_exit("a", 0)  # 不带 expires_at：退出记录永不过期
    s3 = boto3.client("s3", region_name="us-east-1")
    s3.put_object(Bucket=_BUCKET, Key=f"reports/run-1/jobs/{_SEEDED_RESULT_ID}.json", Body=b'{"status": "passed"}')
    s3.put_object(Bucket=_BUCKET, Key="reports/run-1/index.html", Body=b"<html>passed</html>")
    return store, s3


def _report_bytes(s3) -> dict[str, bytes]:
    keys = [o["Key"] for o in s3.list_objects_v2(Bucket=_BUCKET, Prefix="reports/run-1/").get("Contents", [])]
    return {k: s3.get_object(Bucket=_BUCKET, Key=k)["Body"].read() for k in keys}


# 后端的各个入口（ADR 0054 决策九「落实时，后端各入口先过同一道闸」）：reconciler 处理 events 表流的记录，kicker 处理 runs 表流的两种
# 记录与 job 到点停止的触发。同一种情形在各入口得到同一种处理，下面几组用例对每个入口都核。
_ENTRIES = {
    "events-stream": lambda: reconciler.handler({"Records": [_stream_record("run-1#a")]}, None),
    "state-insert": lambda: reconciler.kicker_handler({"Records": [_runs_stream_record("run-1")]}, None),
    "ending-write": lambda: reconciler.kicker_handler({"Records": [_terminal_modify("run-1")]}, None),
    "job-timeout": lambda: reconciler.kicker_handler({"run_id": "run-1", "timeout_scope": "a"}, None),
}
# 加上 run 的两次定时触发（同一决策第 1 条）：闸不放行的那几种情形在它们那里得到同一种处理。闸放行之后它们各做各的（等过期限、处置），
# 种子 run 的期限远在之后，不进放行之后的那几组用例，另有专门的用例。
_GATE_ENTRIES = {
    **_ENTRIES,
    "deadline-timer": lambda: reconciler.kicker_handler({"run_id": "run-1", "run_timer": "deadline"}, None),
    "overdue-timer": lambda: reconciler.kicker_handler({"run_id": "run-1", "run_timer": "overdue"}, None),
}


def _forbid_advancing(monkeypatch):
    """闸不放行的用例里，推进一步、job 到点停止与装配都不该发生。"""
    import gherkai_core.reconcile as _cr

    monkeypatch.setattr(_cr, "tick", lambda *a, **kw: pytest.fail("闸没有放行，不该推进"))
    monkeypatch.setattr(reconciler, "_handle_timeout", lambda *a, **kw: pytest.fail("闸没有放行，不该做 job 到点停止"))
    monkeypatch.setattr(reconciler, "_assemble", lambda *a, **kw: pytest.fail("闸没有放行，不该装配起 task 用的部分"))


def _runs_items(cloud_env) -> list[dict]:
    """runs 表里的全部条目（每个 run 的 META 与 STATE），按键排序：清扫前后比对它，核清扫不写 runs 表。"""
    items = cloud_env["runs"].scan(ConsistentRead=True)["Items"]
    return sorted(items, key=lambda i: (i["run_id"], i["item_type"]))


def _assert_swept_once(fake_ecs, *, stopped):
    """这次调用恰好清扫一次：按 run-1 的启动标识、期望状态「运行中」在部署的 cluster 里列 task，停掉的正是 stopped，StopTask 的说明是清扫的
    那一句：不以超时哨兵开头（退出观察者据此不把这次退出记成超时），不超过 ECS 的 1024 个字符。"""
    sweep_reason = "gherkai: the run has ended; stopping its remaining task"
    assert (fake_ecs.listed, fake_ecs.stopped) == (
        [{"cluster": "gherkai-cluster", "startedBy": "run-1", "desiredStatus": "RUNNING"}],
        [{"cluster": "gherkai-cluster", "task": task, "reason": sweep_reason} for task in stopped])
    assert typed(reconciler.exit_from_task({"stoppedReason": sweep_reason, "containers": [{"exitCode": 143}]})) == typed(
        (143, False, None, None))


@pytest.mark.parametrize("entry", sorted(_GATE_ENTRIES))
def test_finished_run_is_only_swept_by_a_late_or_replayed_trigger(cloud_env, fake_ecs, entry, _advancer_calls):
    """已收尾的 run 再被触发（迟到重投 / 手工重放同一批 Stream 记录 / TTL 之后的任何唤醒 / 到点时已结束）→ 各入口过闸读到已结束即
    清扫（ADR 0054 决策九第 2 条③「闸读到已结束」），不推演、不做 job 到点停止、不读提交记录的头：判定真值 jobs/*.json 与报告
    index.html **字节不变**，停掉的只有这个 run 仍在执行的 task。清扫不写 runs 表（同一条）：META 与 STATE 的每个属性都不变——已结束
    的 run 上一次改变了内容的写会产生状态分组不是 live 的 STATE 修改记录、再次唤醒 kicker，形成「清扫引出写、写再引出清扫」的回路。
    这一次调用的出口整份比对：返回值，日志恰为已结束与清扫两行；handler 发出的调用整份比对，只有一次读 STATE，再列出 run-1 运行中的
    task、停掉结束之后才启动的那一个（没有读头，没有事件读与写）。

    已收尾的 run 被重放推演的后果（那时 events 表只剩退出记录）见 ADR 0034 端到端流程 cloud 一节「已收尾的 run 不再推演」条。
    """
    store, s3 = _seed_finished_run(cloud_env)
    before = _report_bytes(s3)
    assert before, "预置报告没落进桶，断言会空转"
    fake_ecs.add("arn:task/started-after-the-end")
    fake_ecs.add("arn:task/of-another-run", started_by="run-2")
    runs_before = _runs_items(cloud_env)

    assert lambda_exit(_GATE_ENTRIES[entry]) == LambdaExit({"ok": True, "runs": ["run-1"]}, [
        "skip: run run-1 已结束，不再改写它的结果", "sweep: run run-1：停掉仍在执行的 1 个 task"], [], [])

    assert _calls(_advancer_calls) == [_state_read(), _SWEEP_LIST, _sweep_stop("arn:task/started-after-the-end")]
    assert _runs_items(cloud_env) == runs_before  # 清扫不写 runs 表
    assert _report_bytes(s3) == before          # 判定真值与报告一个字节没动
    assert store.load_run_state("run-1").status == Status.PASSED
    assert cloud_env["events"].scan()["Count"] == 1  # 零补偿写（launch 没被调过）


@pytest.mark.parametrize("entry", sorted(_GATE_ENTRIES))
def test_a_run_without_its_run_state_is_only_swept(cloud_env, fake_ecs, entry, _advancer_calls):
    """运行态不存在即清扫（ADR 0054 决策九第 2 条①）：run 标识带随机尾、不会复用，没有要保护的记录；不读提交记录、不写。STATE 被删去
    的 run 的 task 由之后带到它的调用停下，各入口都走到这一条。这一次调用的出口整份比对：返回值，日志恰为不存在与清扫两行；handler 发出的
    调用整份比对，只有一次读 STATE，再列出 run-1 运行中的 task、停掉它（没有读头，没有写）；runs 表的条目不变，桶里没有报告。"""
    import boto3

    _seed_run(cloud_env["runs"])
    cloud_env["runs"].delete_item(Key={"run_id": "run-1", "item_type": "STATE"})
    fake_ecs.add("arn:task/1")
    runs_before = _runs_items(cloud_env)

    assert lambda_exit(_GATE_ENTRIES[entry]) == LambdaExit({"ok": True, "runs": ["run-1"]}, [
        "skip: run run-1 的运行状态记录不存在，不推进", "sweep: run run-1：停掉仍在执行的 1 个 task"], [], [])

    assert _calls(_advancer_calls) == [_state_read(), _SWEEP_LIST, _sweep_stop("arn:task/1")]
    assert _runs_items(cloud_env) == runs_before  # 没有任何写
    listed = boto3.client("s3", region_name="us-east-1").list_objects_v2(Bucket=_BUCKET, Prefix="reports/")
    assert listed.get("Contents", []) == []


def _corrupt_state(cloud_env, run_id: str = "run-1", **attrs) -> dict:
    """把 STATE 条目的几个属性改成给定的值（模拟人为改动或环境损坏），返回改动之后的整个条目。"""
    item = cloud_env["runs"].get_item(Key={"run_id": run_id, "item_type": "STATE"}, ConsistentRead=True)["Item"]
    item.update(attrs)
    cloud_env["runs"].put_item(Item=item)
    return item


import dataclasses  # noqa: E402
from decimal import Decimal  # noqa: E402


@pytest.mark.parametrize("entry", sorted(set(_GATE_ENTRIES) - {"overdue-timer"}))
def test_a_run_whose_common_part_is_unreadable_is_left_alone(cloud_env, fake_ecs, entry, _advancer_calls):
    """运行态的公共部分读不出（ADR 0054 决策九「落实时」第一步；这里 STATE 的 status 是 "unknown-status"）：只记一行日志，不写、不推进、
    不清扫，不读提交记录；不算这条记录的失败，调用照常返回（被拒方案「运行态读不出时各入口一律清扫」：分不清 run 是否已结束，清扫可能
    停掉仍在执行的 task）。这一次调用的出口整份比对：返回值、标准输出的每一行（恰一行，点名 run-1，接读端的原文）、标准错误与日志记录
    都为空；handler 发出的调用整份比对，只有一次读 STATE（没有读 META，没有 ECS 的列举与停止）；STATE 条目不变。"""
    _seed_run(cloud_env["runs"])
    corrupted = _corrupt_state(cloud_env, status="unknown-status")
    fake_ecs.add("arn:task/1")

    assert typed(lambda_exit(_GATE_ENTRIES[entry])) == typed(LambdaExit({"ok": True, "runs": ["run-1"]}, [
        "skip: run run-1 的运行状态记录读不出，不推进、不改写：读取运行状态表 gherkai-runs 里 run run-1 的状态记录时发现run 级状态缺失"
        "或不是认得的状态值，记录读不出，这次没有改写它。"], [], []))
    assert typed([(c.service, c.operation, c.params) for c in _advancer_calls]) == typed([
        ("dynamodb", "GetItem", {"TableName": "gherkai-runs", "Key": {"run_id": "run-1", "item_type": "STATE"}, "ConsistentRead": True})])
    assert typed(cloud_env["runs"].get_item(Key={"run_id": "run-1", "item_type": "STATE"}, ConsistentRead=True)["Item"]) == typed(
        corrupted)


# handler 读 runs 表的两次强一致 GetItem（闸的第一步读 STATE、第二步读头）与清扫 run-1 的两种 ECS 调用，整份请求参数
def _state_read(run_id: str = "run-1") -> tuple:
    return ("dynamodb", "GetItem", {"TableName": "gherkai-runs", "Key": {"run_id": run_id, "item_type": "STATE"},
                                    "ConsistentRead": True})


def _head_read(run_id: str = "run-1") -> tuple:
    return ("dynamodb", "GetItem", {"TableName": "gherkai-runs", "Key": {"run_id": run_id, "item_type": "META"},
                                    "ConsistentRead": True})


_SWEEP_LIST = ("ecs", "ListTasks", {"cluster": "gherkai-cluster", "startedBy": "run-1", "desiredStatus": "RUNNING"})


def _sweep_stop(task: str) -> tuple:
    return ("ecs", "StopTask", {"cluster": "gherkai-cluster", "task": task,
                                "reason": "gherkai: the run has ended; stopping its remaining task"})


def _calls(advancer_calls) -> list[tuple]:
    """handler 发出的调用整份：每一次的服务、操作与请求参数，按先后。"""
    return [(c.service, c.operation, c.params) for c in advancer_calls]


@pytest.mark.parametrize("entry", sorted(_GATE_ENTRIES))
@pytest.mark.parametrize("broken", [{"jobs": "不是 Map"}, {"jobs": {"a": {"status": "queued"}}}, {"write_seq": "x"}],
                         ids=["jobs-not-a-map", "job-status-unknown", "write-seq-not-a-number"])
def test_an_ended_run_whose_remainder_is_unreadable_is_only_swept(cloud_env, fake_ecs, entry, broken, _advancer_calls):
    """run 级状态已是终态、其余部分坏了：公共部分的解析先读 run 级状态，已结束即到此为止（ADR 0054 决策六末条、决策九「落实时」第一步），
    各入口与已结束的 run 同样只清扫，不读提交记录、不写。这一次调用的出口整份比对：返回值，日志恰为已结束与清扫两行；handler 发出的
    调用整份比对，只有一次读 STATE，再列出 run-1 运行中的 task、停掉结束之后才启动的那一个；STATE 条目不变。"""
    _seed_finished_run(cloud_env)
    corrupted = _corrupt_state(cloud_env, **broken)
    fake_ecs.add("arn:task/started-after-the-end")

    assert typed(lambda_exit(_GATE_ENTRIES[entry])) == typed(LambdaExit({"ok": True, "runs": ["run-1"]}, [
        "skip: run run-1 已结束，不再改写它的结果", "sweep: run run-1：停掉仍在执行的 1 个 task"], [], []))
    assert typed(_calls(_advancer_calls)) == typed([_state_read(), _SWEEP_LIST, _sweep_stop("arn:task/started-after-the-end")])
    assert typed(cloud_env["runs"].get_item(Key={"run_id": "run-1", "item_type": "STATE"}, ConsistentRead=True)["Item"]) == typed(
        corrupted)


def test_an_unreadable_run_does_not_hold_up_the_rest_of_the_batch(cloud_env, fake_ecs, monkeypatch, _advancer_calls):
    """同批别的 run 照常（同一条）：一个 run 的运行态读不出，同一批里另一个 run 照常推进，调用照常返回。这一次调用的出口整份比对：返回值
    带上两个 run，日志恰为 run-1 读不出（接读端的原文）与 run-2 推进各一行；handler 发出的调用整份比对：对 run-1 只有一次读 STATE，run-2
    的推进读 STATE 与头、取 jobs 对象、读 a 的事件、认领 a、建 a 的到点触发、写 a 的 job 输入、起 a 的 task，最后防御性超时扫描读一次
    STATE，没有列举、描述与停止；run-1
    的 STATE 条目不变，run-2 的 STATE 条目整份读回比对。run-2 的推进里不受控的三项先由输入固定：jobs 对象键里的随机段、认领标记
    （`ddb.secrets`）与组合根墙钟（10:10:00，认领时刻与到点触发的时刻都由它给出）。"""
    import types

    from gherkai_core.adapters.run_store import ddb, jobs_object
    from gherkai_runtime import compose

    monkeypatch.setattr(jobs_object, "_new_segment", lambda: _JOBS_SEGMENT)
    monkeypatch.setattr(compose, "now", lambda: _dt.datetime.fromisoformat("2026-11-08T10:10:00+00:00"))
    monkeypatch.setattr(ddb, "secrets", types.SimpleNamespace(token_hex=lambda nbytes: "c1a1" * (nbytes // 2)))
    _seed_run(cloud_env["runs"], run_id="run-1")
    _seed_run(cloud_env["runs"], run_id="run-2")
    corrupted = _corrupt_state(cloud_env, "run-1", jobs="不是 Map")

    assert typed(lambda_exit(reconciler.handler, {"Records": [_stream_record("run-1#a"), _stream_record("run-2#a")]},
                              None)) == typed(LambdaExit({"ok": True, "runs": ["run-1", "run-2"]}, [
        "skip: run run-1 的运行状态记录读不出，不推进、不改写：读取运行状态表 gherkai-runs 里 run run-1 的状态记录时发现job 清单缺失"
        "或形态不对，记录读不出，这次没有改写它。",
        "reconciler: run run-2 advanced (not done)"], [], []))
    assert typed(_calls(_advancer_calls)) == typed([
        _state_read("run-1"),
        _state_read("run-2"), _head_read("run-2"),
        ("s3", "GetObject", {"Bucket": "gherkai-artifacts", "Key": f"definitions/run-2/{_JOBS_SEGMENT}.json"}),
        _state_read("run-2"),
        ("dynamodb", "Query", {"TableName": "gherkai-events", "KeyConditionExpression": "#pk = :pk",
                               "ExpressionAttributeNames": {"#pk": "pk"}, "ExpressionAttributeValues": {":pk": {"S": "run-2#a"}},
                               "ConsistentRead": True, "ScanIndexForward": True}),
        ("dynamodb", "UpdateItem", {
            "TableName": "gherkai-runs", "Key": {"run_id": "run-2", "item_type": "STATE"}, "UpdateExpression": "SET high_water_mark = :h",
            "ConditionExpression": "(attribute_not_exists(high_water_mark) OR high_water_mark <= :h) AND #st IN (:pending, :running)",
            "ExpressionAttributeNames": {"#st": "status"},
            "ExpressionAttributeValues": {":h": 0, ":pending": "pending", ":running": "running"}}),
        ("dynamodb", "UpdateItem", {
            "TableName": "gherkai-runs", "Key": {"run_id": "run-2", "item_type": "STATE"},
            "UpdateExpression": "SET jobs.#sid.#st = :running, #st = :rst, #sg = :rsg, #cc = if_not_exists(#cc, :zero) + :one, "
                                "#ws = if_not_exists(#ws, :ws0) + :ws1, jobs.#sid.claimed_at = :ca, jobs.#sid.claim_token = :tk",
            "ExpressionAttributeNames": {"#cc": "claim_count", "#sg": "status_group", "#sid": "a", "#st": "status", "#ws": "write_seq"},
            "ExpressionAttributeValues": {":ca": "2026-11-08T10:10:00+00:00", ":one": 1, ":pending": "pending", ":rsg": "live",
                                          ":rst": "running", ":running": "running", ":tk": "c1a1c1a1c1a1c1a1", ":ws0": 0, ":ws1": 1,
                                          ":zero": 0},
            "ConditionExpression": "jobs.#sid.#st = :pending AND #st IN (:pending, :running)",
            "ReturnValuesOnConditionCheckFailure": "ALL_OLD"}),
        ("scheduler", "CreateSchedule", {
            "Name": "job-timeout-3432db18fa9aa855e8eb", "GroupName": "gherkai-schedules", "ScheduleExpression": "at(2026-11-08T10:15:00)",
            "FlexibleTimeWindow": {"Mode": "OFF"}, "ActionAfterCompletion": "DELETE",
            "Target": {"Arn": "arn:aws:lambda:us-east-1:000000000000:function:gherkai-kicker",
                       "RoleArn": "arn:aws:iam::000000000000:role/gherkai-timeout-scheduler",
                       "Input": '{"run_id": "run-2", "timeout_scope": "a"}'}}),
        ("s3", "PutObject", {
            "Bucket": "gherkai-artifacts", "Key": "reports/run-2/jobs-in/a.json", "Tagging": "gherkai=job-in",
            "Body": b'{"schemaVersion": 2, "scope": {"id": "a", "name": "a"}, "engine": "novaact", "scenarios": [{"id": "a:1", '
                    b'"name": "s", "steps": [{"index": 0, "keyword": "Given", "text": "x"}]}], "assertionVotes": 1, "timeoutS": 300.0, '
                    b'"target": {"device": "desktop", "uiKind": "web"}, "deviceRequest": null}\n'}),
        ("ecs", "RunTask", {
            "cluster": "gherkai-cluster", "count": 1, "launchType": "FARGATE", "startedBy": "run-2", "taskDefinition": _WORKER_REV,
            "networkConfiguration": {"awsvpcConfiguration": {"subnets": ["subnet-1"], "securityGroups": ["sg-1"],
                                                             "assignPublicIp": "ENABLED"}},
            "overrides": {"containerOverrides": [{"name": "novaact-worker", "environment": [
                {"name": "JOB_S3_URI", "value": "s3://gherkai-artifacts/reports/run-2/jobs-in/a.json"},
                {"name": "EVENTS_DDB_TABLE", "value": "gherkai-events"},
                {"name": "RUN_ID", "value": "run-2"},
                {"name": "SCOPE_ID", "value": "a"},
                {"name": "ARTIFACT_S3_BUCKET", "value": "gherkai-artifacts"},
                {"name": "ARTIFACT_S3_PREFIX", "value": "reports/run-2/"},
                {"name": "NOVA_LOGS_DIR", "value": "/tmp/gherkai-run/run-2/nova-trajectories"},
                {"name": "NOVA_ACT_TIMEOUT_S", "value": "120"},
                {"name": "AWS_REGION", "value": "us-east-1"}]}]}}),
        _state_read("run-2"),
    ])
    assert typed(cloud_env["runs"].get_item(Key={"run_id": "run-1", "item_type": "STATE"}, ConsistentRead=True)["Item"]) == typed(
        corrupted)
    assert typed(cloud_env["runs"].get_item(Key={"run_id": "run-2", "item_type": "STATE"}, ConsistentRead=True)["Item"]) == typed({
        "run_id": "run-2", "item_type": "STATE", "status": "running", "status_group": "live", "started_at": "t0", "detached": True,
        "claim_count": Decimal(1), "high_water_mark": Decimal(0), "write_seq": Decimal(1), "worker_task_def_arns": [_WORKER_REV],
        "jobs": {"a": {"status": "running", "claimed_at": "2026-11-08T10:10:00+00:00", "claim_token": "c1a1c1a1c1a1c1a1"}}})


@pytest.mark.parametrize("entry", sorted(set(_GATE_ENTRIES) - {"overdue-timer"}))
def test_a_run_whose_remaining_attributes_are_unreadable_is_left_alone(cloud_env, fake_ecs, entry, _advancer_calls):
    """头里的记录格式版本是后端的，按后端的格式读运行态的其余部分读不出（同一段第二步末项）：与公共部分读不出同样只记日志，不取
    jobs 对象、不写、不推进、不清扫，调用照常返回。各入口相同；期限加 300 秒那一次在确认已过那个时刻之后清扫，与公共部分读不出同一
    条时间规则，另见按头里的期限清扫的那组用例。这一次调用的出口整份比对：返回值，日志恰为一行（点名 run-1，接读端的原文）；handler
    发出的调用整份比对，只有读 STATE 与读头各一次（没有取 jobs 对象，没有 ECS 的列举与停止，没有写）；STATE 条目不变。"""
    _seed_run(cloud_env["runs"])
    corrupted = _corrupt_state(cloud_env, claim_count="许多")  # 公共部分之外的属性，本格式按整数读
    fake_ecs.add("arn:task/1")

    assert typed(lambda_exit(_GATE_ENTRIES[entry])) == typed(LambdaExit({"ok": True, "runs": ["run-1"]}, [
        "skip: run run-1 的运行状态记录读不出，不推进、不改写：读取运行状态表 gherkai-runs 里 run run-1 的状态记录时发现其中的内容按"
        "本版本的格式读不出，记录读不出，这次没有改写它。"], [], []))
    assert typed(_calls(_advancer_calls)) == typed([_state_read(), _head_read()])
    assert typed(cloud_env["runs"].get_item(Key={"run_id": "run-1", "item_type": "STATE"}, ConsistentRead=True)["Item"]) == typed(
        corrupted)


def test_each_unreadable_run_of_a_batch_is_named_in_its_own_log_line(cloud_env, fake_ecs, _advancer_calls):
    """同一批里两个 run 的运行态都读不出（run-1 的状态值不认得，公共部分读不出；run-2 的认领计数不是整数，其余部分读不出）：调用照常
    返回，各记一行，每一行点名自己的 run、接读端对这个 run 的原文。这一次调用的出口整份比对；handler 发出的调用整份比对，只有两个 run
    各自的读 STATE 与 run-2 的读头；两条 STATE 条目都不变。"""
    _seed_run(cloud_env["runs"], run_id="run-1")
    _seed_run(cloud_env["runs"], run_id="run-2")
    corrupted = [_corrupt_state(cloud_env, "run-1", status="unknown-status"), _corrupt_state(cloud_env, "run-2", claim_count="许多")]

    assert typed(lambda_exit(reconciler.handler, {"Records": [_stream_record("run-1#a"), _stream_record("run-2#a")]},
                              None)) == typed(LambdaExit({"ok": True, "runs": ["run-1", "run-2"]}, [
        "skip: run run-1 的运行状态记录读不出，不推进、不改写：读取运行状态表 gherkai-runs 里 run run-1 的状态记录时发现run 级状态缺失"
        "或不是认得的状态值，记录读不出，这次没有改写它。",
        "skip: run run-2 的运行状态记录读不出，不推进、不改写：读取运行状态表 gherkai-runs 里 run run-2 的状态记录时发现其中的内容按"
        "本版本的格式读不出，记录读不出，这次没有改写它。"], [], []))
    assert typed(_calls(_advancer_calls)) == typed([_state_read("run-1"), _state_read("run-2"), _head_read("run-2")])
    assert typed([cloud_env["runs"].get_item(Key={"run_id": rid, "item_type": "STATE"}, ConsistentRead=True)["Item"]
                   for rid in ("run-1", "run-2")]) == typed(corrupted)


# ---------- 闸放行之后的两处复查经入口进入：job 到点停止的复查与防御性超时扫描的第一次读（ADR 0054 决策五、决策六末条）----------
# run 是否结束只看 run 级状态：已是终态而其余部分坏了的读作已结束、当场清扫；未结束而读不出的按解析的原异常处理。记录在闸放行之后被改动，
# 由 `_before_the_nth_state_read` 固定在复查或扫描那一次读 STATE 之前。

# 运行定义的 jobs 对象的键里的随机段：种子 run 之前固定它，handler 取 jobs 对象的请求就是确定的
_JOBS_SEGMENT = "5eed" * 8
_JOBS_OBJECT_READ = ("s3", "GetObject", {"Bucket": "gherkai-artifacts", "Key": f"definitions/run-1/{_JOBS_SEGMENT}.json"})


def _seed_running_a(cloud_env, fake_ecs, monkeypatch) -> None:
    """建 run-1：job a 在 10:00:00 被认领、在执行（预算 300 秒，截止时刻 10:05:00），运行期限远在之后；ECS 里有 a 的那个 task。组合根的
    墙钟固定在 10:10:00：已过截止时刻加防御性超时扫描的余量。"""
    from gherkai_core.adapters.run_store import jobs_object
    from gherkai_runtime import compose

    monkeypatch.setattr(jobs_object, "_new_segment", lambda: _JOBS_SEGMENT)
    monkeypatch.setattr(compose, "now", lambda: _dt.datetime.fromisoformat("2026-11-08T10:10:00+00:00"))
    _seed_claimed_run(cloud_env, ["a"], deadline_at="2999-01-01T00:00:00+00:00")
    fake_ecs.add("arn:task/a", scope_id="a")


def _change_the_running_run(cloud_env, change: str) -> None:
    """改动 run-1 的 STATE：ended-rest-damaged 是状态与状态分组改成 aborted、删去 jobs（已结束而其余部分坏了）；common-part-unreadable
    是 jobs 改成「坏了」，rest-unreadable 是认领计数改成「许多」（未结束而读不出的两种）。"""
    key = {"run_id": "run-1", "item_type": "STATE"}
    item = cloud_env["runs"].get_item(Key=key, ConsistentRead=True)["Item"]
    if change == "ended-rest-damaged":
        item.pop("jobs")
        item.update(status="aborted", status_group="aborted")
    elif change == "common-part-unreadable":
        item["jobs"] = "坏了"
    else:
        item["claim_count"] = "许多"
    cloud_env["runs"].put_item(Item=item)


def _before_the_nth_state_read(monkeypatch, n: int, action) -> None:
    """handler 第 n 次强一致读 run-1 的 STATE 之前执行一次 action（另一方在这次读之前改动记录）：经替换 `_make_api_call` 插入，handler
    的读照常转交给记录包装；action 自己发出的调用不计入次数，也不记为 handler 的调用。"""
    import botocore.client

    real_call = botocore.client.BaseClient._make_api_call
    reads: list[None] = []

    def _make_api_call(self, operation_name, api_params):
        if (operation_name == "GetItem" and api_params.get("Key") == {"run_id": "run-1", "item_type": "STATE"}
                and len(reads) < n):
            reads.append(None)
            if len(reads) == n:
                action()
        return real_call(self, operation_name, api_params)

    monkeypatch.setattr(botocore.client.BaseClient, "_make_api_call", _make_api_call)


# 回溯里帧的两种行：位置行（文件、行号、函数名）与其下缩进的源码行（含标出表达式的那一行）
_TRACEBACK_FRAME_LINE = re.compile(r'  File "[^"]+", line \d+, in \S+|    .*')
_FRAMES = "<回溯的各帧>"


def _frames_elided(lines: list[str]) -> list[str]:
    """把各行里每一段 Python 回溯的帧换成一行 `_FRAMES`，其余各行原样：回溯的开头一行与末行（异常的类型与说明）留下。帧里的文件位置与
    行号随检出的目录与代码的改动而变，不按原文比；换掉的只是紧接开头一行、连续合乎帧的形态的那些行，别的行夹在其中时其后的各行原样
    留下，比对因此不等。"""
    out: list[str] = []
    i = 0
    while i < len(lines):
        out.append(lines[i])
        i += 1
        if out[-1] == "Traceback (most recent call last):":
            j = i
            while j < len(lines) and _TRACEBACK_FRAME_LINE.fullmatch(lines[j]):
                j += 1
            if j > i:
                out.append(_FRAMES)
            i = j
    return out


# job 到点停止的复查读不出时，这次调用的日志：失败那一行之后是复查抛出的原异常的回溯（帧按 `_frames_elided` 换成一行），再一个空行
def _job_timeout_failed_lines(exception_line: str) -> list[str]:
    return ["kicker: run run-1 这次没有处理完，这次调用最后会失败、稍后重试；同一批里别的 run 照常处理：",
            "Traceback (most recent call last):", _FRAMES, exception_line, ""]


_JOB_TIMEOUT_RECHECK = {
    "ended-rest-damaged": LambdaExit({"ok": True, "runs": ["run-1"]}, [
        "kicker: run run-1 已结束或运行状态记录已不在，只停它仍在执行的 task", "sweep: run run-1：停掉仍在执行的 1 个 task"], [], []),
    "common-part-unreadable": LambdaExit(
        Raised(reconciler._RunsNotDone, "kicker: 1 个 run 这次没有处理完，稍后重试：run-1"),
        _job_timeout_failed_lines("gherkai_core.serialize.CommonPartUnreadable: job 清单缺失或形态不对"), [], []),
    "rest-unreadable": LambdaExit(
        Raised(reconciler._RunsNotDone, "kicker: 1 个 run 这次没有处理完，稍后重试：run-1"),
        _job_timeout_failed_lines("ValueError: 运行态的 claim_count 须为整数"), [], []),
}


@pytest.mark.parametrize("change", list(_JOB_TIMEOUT_RECHECK))
def test_the_job_timeout_recheck_judges_the_run_by_its_run_status(cloud_env, fake_ecs, monkeypatch, change,
                                                                   _advancer_calls):
    """job 到点停止（kicker 收到 {run_id, timeout_scope}）：a 已过截止时刻，events 表里已有 a 的退出记录；装配之后、复查读 STATE 之前记录
    被改动。已结束而其余部分坏了：复查到此为止、不读事件（退出记录的点查一次也没有），当场清扫，不推进；先点查退出记录时会以「退出记录
    已在」不动手，这次调用不清扫。未结束而读不出：复查抛解析的原异常，这次调用失败、日志带上它的回溯，不列 task、不停 task。这一次调用的
    出口整份比对（回溯的帧按要素比，见 `_frames_elided`）；handler 发出的调用整份比对。"""
    from gherkai_core.adapters.event_log import DdbEventLog

    _seed_running_a(cloud_env, fake_ecs, monkeypatch)
    DdbEventLog(cloud_env["events_client"], _EVENTS_TABLE, "run-1", ["a"]).record_exit("a", 137)
    _before_the_nth_state_read(monkeypatch, 2, lambda: _change_the_running_run(cloud_env, change))

    got = lambda_exit(reconciler.kicker_handler, {"run_id": "run-1", "timeout_scope": "a"}, None)

    assert typed(got._replace(out=_frames_elided(got.out))) == typed(_JOB_TIMEOUT_RECHECK[change])
    swept = [_SWEEP_LIST, _sweep_stop("arn:task/a")] if change == "ended-rest-damaged" else []
    assert typed(_calls(_advancer_calls)) == typed([_state_read(), _head_read(), _JOBS_OBJECT_READ, _state_read(), *swept])


def test_the_job_timeout_recheck_after_the_wait_reports_a_run_ended_with_a_damaged_rest(cloud_env, fake_ecs, monkeypatch,
                                                                                          _advancer_calls):
    """job 到点停止早于截止时刻 30 秒触发（墙钟固定在 10:04:30），等待期间 STATE 被改成 aborted、删去 jobs：醒来的那次复查读到已结束，
    当场清扫，不推进、不发超时停止。日志在已结束与清扫两行之前多一行等待的说明；等待之前的复查照常点查过一次 a 的退出记录。"""
    import types

    from gherkai_runtime import compose

    _seed_running_a(cloud_env, fake_ecs, monkeypatch)
    clock = _Clock("2026-11-08T10:04:30+00:00", during_sleep=lambda: _change_the_running_run(cloud_env, "ended-rest-damaged"))
    monkeypatch.setattr(compose, "now", clock.now)
    monkeypatch.setattr(reconciler, "time", types.SimpleNamespace(sleep=clock.sleep))

    assert typed(lambda_exit(reconciler.kicker_handler, {"run_id": "run-1", "timeout_scope": "a"}, None)) == typed(LambdaExit(
        {"ok": True, "runs": ["run-1"]}, ["timeout-wait: run=run-1 scope=a 定时触发早于截止时刻 30.0 秒，等到那时再处理",
                                          "kicker: run run-1 已结束或运行状态记录已不在，只停它仍在执行的 task",
                                          "sweep: run run-1：停掉仍在执行的 1 个 task"], [], []))
    assert typed(_calls(_advancer_calls)) == typed([
        _state_read(), _head_read(), _JOBS_OBJECT_READ, _state_read(),
        ("dynamodb", "GetItem", {"TableName": "gherkai-events", "Key": {"pk": {"S": "run-1#a"}, "seq": {"N": "1000000000000000000"}},
                                 "ConsistentRead": True}),
        _state_read(), _SWEEP_LIST, _sweep_stop("arn:task/a")])
    assert typed(clock.slept) == typed([30.0])


# 推进一步（events 表流记录带来的那一次）读 run-1、读 a 的事件流、投影 a 仍在执行：防御性超时扫描第一次读 STATE 之前 handler 的调用
_ROUND_ON_RUNNING_A = [
    _state_read(), _head_read(), _JOBS_OBJECT_READ, _state_read(),
    ("dynamodb", "Query", {"TableName": "gherkai-events", "KeyConditionExpression": "#pk = :pk",
                           "ExpressionAttributeNames": {"#pk": "pk"}, "ExpressionAttributeValues": {":pk": {"S": "run-1#a"}},
                           "ConsistentRead": True, "ScanIndexForward": True}),
    ("dynamodb", "UpdateItem", {
        "TableName": "gherkai-runs", "Key": {"run_id": "run-1", "item_type": "STATE"}, "UpdateExpression": "SET high_water_mark = :h",
        "ConditionExpression": "(attribute_not_exists(high_water_mark) OR high_water_mark <= :h) AND #st IN (:pending, :running)",
        "ExpressionAttributeNames": {"#st": "status"},
        "ExpressionAttributeValues": {":h": 0, ":pending": "pending", ":running": "running"}}),
    ("dynamodb", "UpdateItem", {
        "TableName": "gherkai-runs", "Key": {"run_id": "run-1", "item_type": "STATE"},
        "UpdateExpression": "SET jobs.#sid.#st = :st, #ws = if_not_exists(#ws, :ws0) + :ws1, #st = :rst, #sg = :rsg, "
                            "jobs.#sid.claimed_at = :cat",
        "ConditionExpression": "(attribute_not_exists(high_water_mark) OR high_water_mark <= :h) AND jobs.#sid.#st IN (:pending, "
                               ":running) AND (jobs.#sid.#st <> :st OR attribute_not_exists(jobs.#sid.claimed_at) OR "
                               "jobs.#sid.claimed_at <> :cat) AND #st IN (:pending, :running)",
        "ExpressionAttributeNames": {"#sg": "status_group", "#sid": "a", "#st": "status", "#ws": "write_seq"},
        "ExpressionAttributeValues": {":cat": "2026-11-08T10:00:00+00:00", ":h": 0, ":pending": "pending", ":rsg": "live",
                                      ":rst": "running", ":running": "running", ":st": "running", ":ws0": 0, ":ws1": 1}}),
]

_SCAN_FIRST_READ = {
    "ended-rest-damaged": (["reconciler: run run-1 advanced (not done)",
                            "reconciler: run run-1 推进之后读到它已结束或运行状态记录已不在，只停它仍在执行的 task",
                            "sweep: run run-1：停掉仍在执行的 1 个 task"], [_SWEEP_LIST, _sweep_stop("arn:task/a")]),
    "common-part-unreadable": (["reconciler: run run-1 advanced (not done)",
                                "reconciler: run run-1 超时兜底检查未完成，这次不再重试，这个 run 之后再推进时会再检查："
                                "job 清单缺失或形态不对"], []),
    "rest-unreadable": (["reconciler: run run-1 advanced (not done)",
                         "reconciler: run run-1 超时兜底检查未完成，这次不再重试，这个 run 之后再推进时会再检查："
                         "运行态的 claim_count 须为整数"], []),
}


@pytest.mark.parametrize("change", list(_SCAN_FIRST_READ))
def test_the_defensive_scan_judges_the_run_by_its_run_status_at_its_first_read(cloud_env, fake_ecs, monkeypatch, change,
                                                                               _advancer_calls):
    """events 表流记录带来的推进：a 早已过截止时刻加余量；推进步骤返回之后、防御性超时扫描第一次读 STATE 之前记录被改动。已结束而其余
    部分坏了：扫描不处置任何 job，这次调用当场清扫。未结束而读不出：扫描抛解析的原异常，隔离在这次调用之内、只记一行（接原异常的说明），
    调用照常返回，不列 task、不停 task。这一次调用的出口整份比对；handler 发出的调用整份比对。"""
    _seed_running_a(cloud_env, fake_ecs, monkeypatch)
    _before_the_nth_state_read(monkeypatch, 3, lambda: _change_the_running_run(cloud_env, change))

    out, swept = _SCAN_FIRST_READ[change]
    assert typed(lambda_exit(reconciler.handler, {"Records": [_stream_record("run-1#a")]}, None)) == typed(LambdaExit(
        {"ok": True, "runs": ["run-1"]}, out, [], []))
    assert typed(_calls(_advancer_calls)) == typed([*_ROUND_ON_RUNNING_A, _state_read(), *swept])


def _head(cloud_env, run_id="run-1") -> dict:
    return cloud_env["runs"].get_item(Key={"run_id": run_id, "item_type": "META"}, ConsistentRead=True)["Item"]


def _change_head(cloud_env, case: str) -> None:
    """按 case 改写或删去提交记录的头（META）。记录格式版本不合的几种另把顶层的写出版本写成 `_WRITER_VERSION`：原因句要写出它。"""
    import json
    from decimal import Decimal

    head = _head(cloud_env)
    if case == "head-missing":
        cloud_env["runs"].delete_item(Key={"run_id": "run-1", "item_type": "META"})
        return
    if case == "version-not-an-integer":
        head["schema_version"] = Decimal("2.5")
    elif case == "version-a-string":
        head["schema_version"] = "2"
    elif case == "version-newer":
        head["schema_version"] = 3
        head["cli_version"] = _WRITER_VERSION
    elif case == "version-older":
        head["schema_version"] = 1
        head["cli_version"] = _WRITER_VERSION
    elif case == "version-absent":
        del head["schema_version"]
        head["cli_version"] = _WRITER_VERSION
    elif case == "copy-disagrees":
        meta = json.loads(head["meta_json"])
        meta["schema_version"] = 3
        head["meta_json"] = json.dumps(meta, ensure_ascii=False)
    elif case == "meta-json-broken":
        head["meta_json"] = "{不是 JSON"
    elif case == "max-concurrency-a-string":
        meta = json.loads(head["meta_json"])
        meta["max_concurrency"] = "2"
        head["meta_json"] = json.dumps(meta, ensure_ascii=False)
    elif case == "headers-a-list":
        meta = json.loads(head["meta_json"])
        meta["extra_http_headers"] = ["x"]
        head["meta_json"] = json.dumps(meta, ensure_ascii=False)
    elif case.startswith("protocol-"):
        # 运行定义记下的 worker 协议版本（在 meta_json 里，头的顶层没有它的副本）：改成别的整数、删去、写成 null 或不是整数的值
        meta = json.loads(head["meta_json"])
        if case == "protocol-absent":
            del meta["worker_protocol_version"]
        else:
            meta["worker_protocol_version"] = _PROTOCOL_CASES[case]
        head["meta_json"] = json.dumps(meta, ensure_ascii=False)
        if case == "protocol-an-exponent":
            # JSON 原文写成指数形式：序列化写不出这种写法，先写一个占位的整数、再在文本里换掉
            placeholder = f'"worker_protocol_version": {_PROTOCOL_CASES[case]}'
            assert head["meta_json"].count(placeholder) == 1
            head["meta_json"] = head["meta_json"].replace(placeholder, '"worker_protocol_version": 2e0')
    else:
        raise AssertionError(case)
    cloud_env["runs"].put_item(Item=head)


# 运行定义里 worker_protocol_version 的几种改法：别的整数（比后端的 2 高或低）是协议版本不合；null、带小数点的数、JSON 原文写成指数
# 形式的数、布尔值与字符串是定义违约（ADR 0037 决策 7 总则 1）。指数形式那一种的取值是写进文本之前的占位整数（见 `_change_head`
# 里换成 `2e0` 的一步）
_PROTOCOL_CASES = {"protocol-other": 3, "protocol-lower": 1, "protocol-null": None, "protocol-a-float": 2.0,
                   "protocol-a-bool": True, "protocol-a-string": "2", "protocol-an-exponent": 987654321}


# 记录格式版本不合的几种用例里头上的写出版本：种子 run 不带写出版本（写「未知」），用一个具体的值才照得出原因句漏传了它
_WRITER_VERSION = "9.9.0"

# 闸以 error 变体结束 run 时 run 与每个未结束的 job 记下的原因（ADR 0031 决定三「结束写」小节说明表下）：照实际的整句手写，不取
# `run_status` 里的常量与函数
_DEFINITION_REASON = "提交记录不完整或形态不对，后端不再执行它。"


def _format_reason(version: int) -> str:
    """头里的记录格式版本不是后端的 2 时的原因句，写出版本是 `_WRITER_VERSION`。"""
    return f"这个 run 的记录格式版本是 {version}（由 gherkai 9.9.0 写出），后端执行的是 2，后端不再执行它。"


def _protocol_reason(version: int) -> str:
    """运行定义记下的 worker 协议版本不是后端的 2 时的原因句。"""
    return f"这个 run 记下的 worker 协议版本是 {version}，后端是 2，后端不再执行它。"


def _third_party_text(call) -> str:
    """测试一侧对同一个输入调用同一个第三方（标准库、解释器）得到的异常原文：读端把它转述进诊断，诊断按它比。"""
    from _exits import outcome

    return outcome(call).message


# 闸的第二步以 error 变体结束 run 的各种输入：原因；拒绝那一行在原因之后接的读端诊断原文（没有诊断的为 None）；这一次取不取 jobs 对象
# （头与记录格式版本的问题在取它之前认出，拼回运行定义时才认出的恰取一次，含协议版本那一键）
_UNUSABLE_RECORDS = {
    "head-missing": (_DEFINITION_REASON, "提交记录不存在", False),
    # 头里的记录格式版本不是整数
    "version-not-an-integer": (_DEFINITION_REASON, "META 的 schema_version 须为整数，现为 Decimal('2.5')", False),
    "version-a-string": (_DEFINITION_REASON, "META 的 schema_version 须为整数，现为 '2'", False),
    # 不是后端的：不取 jobs 对象；比后端的低同样不合，原因是同一种写法；缺这个属性读作 0
    "version-newer": (_format_reason(3), None, False),
    "version-older": (_format_reason(1), None, False),
    "version-absent": (_format_reason(0), None, False),
    # 顶层是后端的、meta_json 里的副本不是：两处本该恒同，按形态不对
    "copy-disagrees": (_DEFINITION_REASON, "提交记录 meta_json 里的记录格式版本与头的顶层不同", False),
    "meta-json-broken": (_DEFINITION_REASON, "definition 不是合法的 JSON", False),
    # 定义违约，取回 jobs 对象之后拼回运行定义时才认出：不漏成读取失败、一再重试
    "headers-a-list": (_DEFINITION_REASON, "提交记录里的运行定义形态不对"
                       f"（AttributeError：{_third_party_text(lambda: ['x'].items)}）", True),
    # 同上：这个值到装配与认领时才用到，不在读定义时拒绝的话闸会放行、之后每次都以类型错误失败
    "max-concurrency-a-string": (_DEFINITION_REASON, "definition 里 run_meta 的 max_concurrency 须为整数或 null（现为 '2'）", True),
    # 运行定义记下的 worker 协议版本不是后端的：取协议版本不合的那一句；比后端的低同样不合，闸比的是两值相同，不是新旧
    "protocol-other": (_protocol_reason(3), None, True),
    "protocol-lower": (_protocol_reason(1), None, True),
    # 缺键、null、不是整数：定义违约，不读作 0、不按协议版本不合处理；JSON 原文是 2e0 的解析出来是带小数点的数
    "protocol-absent": (_DEFINITION_REASON, "definition 里的 run_meta 缺键 worker_protocol_version（必有键恒写，不适用的值写 null）；"
                        "已有键 ['cli_version', 'created_at', 'deadline_at', 'extra_http_headers', 'jobs', 'max_concurrency', 'run_id', "
                        "'schema_version', 'session_warmup_url', 'steps_dir', 'worker_task_defs', 'worker_variant']", True),
    "protocol-null": (_DEFINITION_REASON, "definition 里 run_meta 的 worker_protocol_version 须为整数（现为 None）", True),
    "protocol-a-float": (_DEFINITION_REASON, "definition 里 run_meta 的 worker_protocol_version 须为整数（现为 2.0）", True),
    "protocol-an-exponent": (_DEFINITION_REASON, "definition 里 run_meta 的 worker_protocol_version 须为整数（现为 2.0）", True),
    "protocol-a-bool": (_DEFINITION_REASON, "definition 里 run_meta 的 worker_protocol_version 须为整数（现为 True）", True),
    "protocol-a-string": (_DEFINITION_REASON, "definition 里 run_meta 的 worker_protocol_version 须为整数（现为 '2'）", True),
}

# 闸的用例固定的时钟：结束写记下的结束时刻与认领时刻都是这一刻
_GATE_CLOCK = _dt.datetime(2026, 11, 8, 10, 0, tzinfo=_dt.timezone.utc)
_GATE_CLOCK_TEXT = "2026-11-08T10:00:00+00:00"


def _fix_the_clock(monkeypatch) -> None:
    from gherkai_runtime import compose

    monkeypatch.setattr(compose, "now", lambda: _GATE_CLOCK)


def _state_item(cloud_env) -> dict:
    return cloud_env["runs"].get_item(Key={"run_id": "run-1", "item_type": "STATE"}, ConsistentRead=True)["Item"]


# `_seed_run` 缺省建出的 STATE 条目：单个 pending 的 job a，记下了 worker 镜像。数值属性按读回时的类型写（runs 表的数字读回是 Decimal）
_SEEDED_STATE = {"run_id": "run-1", "item_type": "STATE", "detached": True, "worker_task_def_arns": [_WORKER_REV],
                 "status": "pending", "status_group": "live", "started_at": "t0", "claim_count": Decimal(0),
                 "write_seq": Decimal(0), "jobs": {"a": {"status": "pending"}}}


def _ended_as_error(reason: str, **kept) -> dict:
    """种子 run 被 error 变体结束之后读回的整份 STATE：run 与 job a 记 error 与同一句原因，状态分组随之为 error，写入序号由 0 变 1，结束
    时刻是固定时钟的那一刻，其余属性不变（kept 是用例改过、要原样留下的属性）。"""
    return {**_SEEDED_STATE, **kept, "status": "error", "status_group": "error", "write_seq": Decimal(1),
            "ended_at": _GATE_CLOCK_TEXT, "message": reason, "jobs": {"a": {"status": "error", "message": reason}}}


def _reject_line(reason: str, diagnosis: str | None = None) -> str:
    """error 变体写成之后的那一行日志：点名 run-1，接原因，有读端诊断时再接诊断原文。"""
    return f"reject: run run-1 不推进、标为 error——{reason}" + (f"；诊断：{diagnosis}" if diagnosis else "")


_GET_STATE = ("dynamodb", "GetItem", {"TableName": _RUNS_TABLE, "Key": {"run_id": "run-1", "item_type": "STATE"},
                                      "ConsistentRead": True})
_GET_HEAD = ("dynamodb", "GetItem", {"TableName": _RUNS_TABLE, "Key": {"run_id": "run-1", "item_type": "META"},
                                     "ConsistentRead": True})
# 清扫：按 run 标识在部署的 cluster 里列一次运行中的 task，停掉 arn:task/1；说明不带超时哨兵，退出观察者不把这次退出记成超时
_SWEEP_CALLS = [("ecs", "ListTasks", {"cluster": "gherkai-cluster", "startedBy": "run-1", "desiredStatus": "RUNNING"}),
                ("ecs", "StopTask", {"cluster": "gherkai-cluster", "task": "arn:task/1",
                                     "reason": "gherkai: the run has ended; stopping its remaining task"})]


def _error_ending_calls(reason: str, jobs_key: str | None, *, jobs: dict | None = None, seen: int = 0) -> list:
    """闸以 error 变体结束 run-1 时 handler 发出的整份调用：读 STATE、读头、取 jobs 对象（jobs_key 为 None 时不取），error 变体重读 STATE
    之后的一次条件写（jobs 是写下的各 job，缺省为种子 run 的 job a；seen 是它读到的写入序号），然后清扫。没有认领、起 task、建定时触发
    与写报告的调用。"""
    read_jobs = [("s3", "GetObject", {"Bucket": _BUCKET, "Key": jobs_key})] if jobs_key else []
    write = ("dynamodb", "UpdateItem", {
        "TableName": _RUNS_TABLE, "Key": {"run_id": "run-1", "item_type": "STATE"},
        "UpdateExpression": "SET jobs = :jobs, #st = :rst, #sg = :rsg, ended_at = :e, #msg = :m, "
                            "#ws = if_not_exists(#ws, :ws0) + :ws1",
        "ExpressionAttributeNames": {"#st": "status", "#sg": "status_group", "#ws": "write_seq", "#msg": "message"},
        "ExpressionAttributeValues": {":jobs": {"a": {"status": "error", "message": reason}} if jobs is None else jobs,
                                      ":e": _GATE_CLOCK_TEXT, ":m": reason, ":pending": "pending", ":running": "running",
                                      ":rst": "error", ":rsg": "error", ":ws0": 0, ":ws1": 1, ":seen": seen},
        "ConditionExpression": "#st IN (:pending, :running) AND #ws = :seen"})
    return [_GET_STATE, _GET_HEAD, *read_jobs, _GET_STATE, write, *_SWEEP_CALLS]


@pytest.mark.parametrize("case", list(_UNUSABLE_RECORDS))
@pytest.mark.parametrize("entry", sorted(_GATE_ENTRIES))
def test_an_unusable_submission_record_ends_the_run_with_the_error_ending_and_sweeps(cloud_env, fake_ecs, monkeypatch,
                                                                                       _advancer_calls, case, entry):
    """闸的第二步（ADR 0054 决策九「落实时」一段）：头不在、头里的记录格式版本不是整数或不是后端的、运行定义违约、运行定义记下的 worker
    协议版本不是后端的，都以结束写的 error 变体结束这个 run，之后清扫，不推进、不生成报告；各入口相同。

    以下各项都按值连同类型比（`typed`）。这一次调用的出口整份比对：返回值；日志恰是两行，拒绝那一行点名 run-1、接原因与读端的诊断原文，
    清扫那一行停掉一个 task；标准错误与日志记录为空。handler 发出的调用整份比对：记录格式版本不合与头的形态问题不取 jobs 对象，其余恰取一次；没有认领、起 task、建定时
    触发与写报告的调用，也不读数据版本参数（后端比的是自己代码里的号）。读回的 STATE 整份比对：run 与 job a 记 error 与同一句原因
    （ADR 0031 决定三「结束写」小节说明表下），诊断原文不进运行态，结束时刻是固定时钟的那一刻，其余属性不变。"""
    import boto3

    reason, diagnosis, reads_jobs = _UNUSABLE_RECORDS[case]
    _fix_the_clock(monkeypatch)
    _seed_run(cloud_env["runs"])
    [jobs_key] = _jobs_object_keys_of("run-1")
    _change_head(cloud_env, case)
    fake_ecs.add("arn:task/1")

    assert typed(lambda_exit(_GATE_ENTRIES[entry])) == typed(LambdaExit({"ok": True, "runs": ["run-1"]}, [
        _reject_line(reason, diagnosis), "sweep: run run-1：停掉仍在执行的 1 个 task"], [], []))
    assert typed([(c.service, c.operation, c.params) for c in _advancer_calls]) == typed(_error_ending_calls(
        reason, jobs_key if reads_jobs else None))
    assert typed(_state_item(cloud_env)) == typed(_ended_as_error(reason))
    listed = boto3.client("s3", region_name="us-east-1").list_objects_v2(Bucket=_BUCKET, Prefix="reports/run-1/")
    assert listed.get("Contents", []) == []  # error 变体之后不生成报告


@pytest.mark.parametrize("extra, diagnosis", [
    (', "later_key": nan', "definition 不是合法的 JSON"),
    (', "later_key": NaN', "definition 不是合法的 JSON"),
    (', "later_key": 1e400', "definition 里有超出双精度浮点数范围的数字"),
    (', "later_key": "\\ud800"', "definition 里有不成对的代理项"),
    (', "later_key": ' + "1" * 4301, "definition 里有位数超出可读范围的整数"),
], ids=["not-json", "nan", "overflowing-number", "lone-surrogate", "long-integer"])
def test_a_meta_json_that_is_not_standard_json_ends_the_run_as_a_contract_violation(cloud_env, fake_ecs, monkeypatch, extra,
                                                                                    diagnosis):
    """提交记录头里的 meta_json 按标准 JSON 读不成（在末尾接上一个不认识的键，值的写法文法不对或是下面几种之一；ADR 0037 决策 7「读的一方」
    的「标准 JSON」条）：与运行定义违约同一支，推进 Lambda 以结束写的 error 变体结束这个 run、清扫，原因是定义违约那一句；拒绝那一行的
    诊断照实陈述读不成的是哪一种，文法合法而读不成的三种不说成不是合法的 JSON，诊断不进运行态，日志里没有解析器的原话。"""

    store = _seed_run(cloud_env["runs"])
    head = _head(cloud_env)
    head["meta_json"] = head["meta_json"].rstrip()[:-1] + extra + "}"
    cloud_env["runs"].put_item(Item=head)
    fake_ecs.add("arn:task/1")
    _forbid_advancing(monkeypatch)

    # 这次调用的整份出口：日志是拒绝那一行与清扫那一行，没有别的输出
    assert typed(lambda_exit(reconciler.handler, {"Records": [_stream_record("run-1#a")]}, None)) == typed(LambdaExit(
        {"ok": True, "runs": ["run-1"]}, [f"reject: run run-1 不推进、标为 error——{_DEFINITION_REASON}；诊断：{diagnosis}",
                                          "sweep: run run-1：停掉仍在执行的 1 个 task"], [], []))

    state = store.load_run_state("run-1")
    assert (state.status, state.message) == (Status.ERROR, _DEFINITION_REASON)
    _assert_swept_once(fake_ecs, stopped=["arn:task/1"])


def _observed_exit_of(stop: dict, scope_id: str = "a"):
    """stop 这一次 StopTask 停下的 task 的 STOPPED 事件交给退出观察者时（容器以 143 退出，停止原因是 stop 的说明），观察者这一次调用的
    整份出口。"""
    detail = dict(_stopped_detail("run-1", scope_id, 143), stoppedReason=stop["reason"])
    return lambda_exit(exit_observer.handler, {"detail": detail}, None)


def _exit_observed_without_timeout(scope_id: str = "a"):
    """清扫停下的 task 经退出观察者记下时那一次调用的整份出口：退出码 143，不算超时停止，没有归因与退出时刻。"""
    return LambdaExit({"ok": True, "run_id": "run-1", "scope_id": scope_id, "exit_code": 143, "timed_out": False, "reason": None,
                       "exited_at": None},
                      [f"exit_observer: task_exited run=run-1 scope={scope_id} exit=143 timed_out=False exited_at=None"], [], [])


@pytest.mark.parametrize("extra, diagnosis", [
    (b', "later_key": "\xff\xfe"', "提交记录里的 job 列表不是 UTF-8 编码的文本"),
    (b', "later_key": nan', "提交记录里的 job 列表不是合法的 JSON"),
    (b', "later_key": NaN', "提交记录里的 job 列表不是合法的 JSON"),
    (b', "later_key": 1e400', "提交记录里的 job 列表中有超出双精度浮点数范围的数字"),
    (b', "later_key": "\\ud800"', "提交记录里的 job 列表中有不成对的代理项"),
    (b', "later_key": ' + b"1" * 4301, "提交记录里的 job 列表中有位数超出可读范围的整数"),
], ids=["not-utf-8", "not-json", "nan", "overflowing-number", "lone-surrogate", "long-integer"])
def test_a_jobs_object_that_is_not_standard_json_ends_the_run_as_a_contract_violation(cloud_env, fake_ecs, monkeypatch,
                                                                                      _advancer_calls, extra, diagnosis):
    """提交记录的 jobs 对象（头里 jobs_ref 所指的产物桶对象）按 UTF-8 严格解码、按标准 JSON 读不成（在最后一个 job 对象里接上一个不认识的
    键，值是不是 UTF-8 的字节、文法不对的写法或下面几种之一，job 列表本身完好；ADR 0037 决策 7「读的一方」的「标准 JSON」条）：推进 Lambda
    经生产的读法从 moto 的桶里取到它，与运行定义违约同一支，以结束写的 error 变体结束这个 run、清扫，原因是定义违约那一句；拒绝那一行的
    诊断照实陈述读不成的是哪一种，文法合法而读不成的三种不说成不是合法的 JSON，诊断不进运行态，日志里没有解码器或解析器的原话。

    以下各项都按值连同类型比（`typed`）。这一次调用的出口整份比对：返回值；日志恰是拒绝与清扫两行；标准错误与日志记录为空。handler
    发出的调用整份比对：读 STATE、读头、取一次 jobs 对象、重读 STATE、一次条件写、清扫。读回的 STATE 整份比对，结束时刻由固定时钟给出。
    清扫停下的那个 task 的 STOPPED 事件交给退出观察者，观察者那一次调用的出口整份比对：清扫的停止原因不算超时停止。"""
    import boto3

    _fix_the_clock(monkeypatch)
    _seed_run(cloud_env["runs"])
    bucket, key = _head(cloud_env)["jobs_ref"].removeprefix("s3://").split("/", 1)
    s3 = boto3.client("s3", region_name="us-east-1")
    body = s3.get_object(Bucket=bucket, Key=key)["Body"].read().rstrip()
    assert body.endswith(b"}]")
    s3.put_object(Bucket=bucket, Key=key, Body=body[:-2] + extra + b"}]")
    fake_ecs.add("arn:task/1")
    _forbid_advancing(monkeypatch)

    assert typed(lambda_exit(reconciler.handler, {"Records": [_stream_record("run-1#a")]}, None)) == typed(LambdaExit(
        {"ok": True, "runs": ["run-1"]},
        [f"reject: run run-1 不推进、标为 error——{_DEFINITION_REASON}；诊断：{diagnosis}", "sweep: run run-1：停掉仍在执行的 1 个 task"],
        [], []))
    assert typed(_calls(_advancer_calls)) == typed(_error_ending_calls(_DEFINITION_REASON, key))
    assert typed(_state_item(cloud_env)) == typed(_ended_as_error(_DEFINITION_REASON))
    # 清扫的停止原因交给退出观察者：不算超时停止
    assert typed([_observed_exit_of(stop) for stop in fake_ecs.stopped]) == typed([_exit_observed_without_timeout()])


# 记录格式版本不合的 run 以 error 变体结束时写下的原因（头里的号为 3、写出版本为 `_WRITER_VERSION`，后端的号为 2），与这一次写下的结束
# 时刻：用例把组合根的墙钟固定在 `_ERROR_ENDED_AT`
_OTHER_FORMAT_REASON = "这个 run 的记录格式版本是 3（由 gherkai 9.9.0 写出），后端执行的是 2，后端不再执行它。"
_ERROR_ENDED_AT = "2026-11-08T10:00:05+00:00"


def _error_end_write(condition: str, attribute_values: dict) -> tuple:
    """闸以 error 变体结束 run-1 的那一次条件写的整份请求：job a 与 run 都记 error、说明取 `_OTHER_FORMAT_REASON`，状态分组写成 error，
    写入序号加一。condition 与 attribute_values 是两种 STATE（写入序号在与不在）各自的条件。"""
    return ("dynamodb", "UpdateItem", {
        "TableName": "gherkai-runs", "Key": {"run_id": "run-1", "item_type": "STATE"},
        "UpdateExpression": "SET jobs = :jobs, #st = :rst, #sg = :rsg, ended_at = :e, #msg = :m, #ws = if_not_exists(#ws, :ws0) + :ws1",
        "ConditionExpression": condition,
        "ExpressionAttributeNames": {"#msg": "message", "#sg": "status_group", "#st": "status", "#ws": "write_seq"},
        "ExpressionAttributeValues": {":jobs": {"a": {"status": "error", "message": _OTHER_FORMAT_REASON}}, ":rst": "error",
                                      ":rsg": "error", ":e": _ERROR_ENDED_AT, ":m": _OTHER_FORMAT_REASON, ":pending": "pending",
                                      ":running": "running", ":ws0": 0, ":ws1": 1, **attribute_values}})


def _error_ended_state(**kept) -> dict:
    """run-1 以 error 变体结束之后的整个 STATE 条目：公共部分写成 error，kept 是原样留下的公共部分之外的属性（与种子 run 的那几项一起）。
    数照 runs 表读回的样子写成 Decimal。"""
    return {"run_id": "run-1", "item_type": "STATE", "status": "error", "status_group": "error", "message": _OTHER_FORMAT_REASON,
            "jobs": {"a": {"status": "error", "message": _OTHER_FORMAT_REASON}}, "write_seq": Decimal(1), "ended_at": _ERROR_ENDED_AT,
            "started_at": "t0", "detached": True, "worker_task_def_arns": [_WORKER_REV], **kept}


@pytest.mark.parametrize("entry", sorted(_GATE_ENTRIES))
def test_a_run_written_in_another_format_is_ended_without_reading_the_rest_of_its_state(cloud_env, fake_ecs, monkeypatch,
                                                                                         _advancer_calls, entry):
    """头里的记录格式版本不是后端的：不按后端的格式读运行态的其余部分（同一段第二步）——这里其余部分按后端的格式读不出（认领计数是
    「许多」），run 照样以 error 变体结束、被清扫，各入口相同；error 变体只写公共部分，公共部分之外的属性原样留下。出口整份比对，按值连同
    类型（`typed`）：返回值与日志的两行、handler 发出的调用（不取 jobs 对象，清扫列一次 task、停掉 arn:task/1）、读回的整份 STATE（认领
    计数仍是「许多」）。"""
    reason = "这个 run 的记录格式版本是 3（由 gherkai 9.9.0 写出），后端执行的是 2，后端不再执行它。"
    _fix_the_clock(monkeypatch)
    _seed_run(cloud_env["runs"])
    _change_head(cloud_env, "version-newer")
    _corrupt_state(cloud_env, claim_count="许多")
    fake_ecs.add("arn:task/1")

    assert typed(lambda_exit(_GATE_ENTRIES[entry])) == typed(LambdaExit({"ok": True, "runs": ["run-1"]}, [
        _reject_line(reason), "sweep: run run-1：停掉仍在执行的 1 个 task"], [], []))
    assert typed([(c.service, c.operation, c.params) for c in _advancer_calls]) == typed(_error_ending_calls(reason, None))
    assert typed(_state_item(cloud_env)) == typed({
        "run_id": "run-1", "item_type": "STATE", "status": "error", "status_group": "error", "message": reason,
        "jobs": {"a": {"status": "error", "message": reason}}, "claim_count": "许多", "write_seq": Decimal(1),
        "ended_at": "2026-11-08T10:00:00+00:00", "detached": True, "worker_task_def_arns": [_WORKER_REV], "started_at": "t0"})


@pytest.mark.parametrize("entry", sorted(_GATE_ENTRIES))
def test_an_unfinished_run_without_status_group_or_write_seq_in_another_format_is_ended_through_the_gate(
        cloud_env, fake_ecs, monkeypatch, entry, _advancer_calls):
    """未结束的 STATE 缺状态分组与写入序号、头里的记录格式版本不是后端的：闸的第一步读得出（状态分组缺席不算读不出，ADR 0030 决定六
    「runs 表只有一个 GSI」条），第二步以 error 变体结束这个 run：run 与 job 都为 error，状态分组按派生规则写成 error，写入序号从 0 起算
    得 1；之后清扫一次。各入口相同。这一次调用的出口、handler 发出的调用与读回的 STATE 条目都整份比对，条件写以写入序号不在为条件。"""
    from gherkai_runtime import compose

    _seed_run(cloud_env["runs"])
    _change_head(cloud_env, "version-newer")
    key = {"run_id": "run-1", "item_type": "STATE"}
    cloud_env["runs"].update_item(Key=key, UpdateExpression="REMOVE status_group, write_seq")
    fake_ecs.add("arn:task/1")
    monkeypatch.setattr(compose, "now", lambda: _dt.datetime.fromisoformat(_ERROR_ENDED_AT))

    assert typed(lambda_exit(_GATE_ENTRIES[entry])) == typed(LambdaExit(
        {"ok": True, "runs": ["run-1"]}, [f"reject: run run-1 不推进、标为 error——{_OTHER_FORMAT_REASON}",
                                          "sweep: run run-1：停掉仍在执行的 1 个 task"], [], []))
    assert typed(_calls(_advancer_calls)) == typed([
        _state_read(), _head_read(), _state_read(),
        _error_end_write("#st IN (:pending, :running) AND attribute_not_exists(#ws)", {}),
        _SWEEP_LIST, _sweep_stop("arn:task/1")])
    assert typed(cloud_env["runs"].get_item(Key=key, ConsistentRead=True)["Item"]) == typed(_error_ended_state(claim_count=Decimal(0)))


def test_a_run_that_records_another_worker_protocol_is_ended_and_its_running_task_stopped(cloud_env, fake_ecs, monkeypatch,
                                                                                           _advancer_calls):
    """运行定义记下的 worker 协议版本不是后端的（ADR 0037 决策 7「后端遇到别的格式写出的 run」「保证的范围」）：有执行中的 job 时，
    run 与两个未结束的 job 都记 error、说明是协议版本那一句，执行中的 task 被停（StopTask 的说明不含超时哨兵），不推进、不生成报告；
    error 变体只写公共部分，STATE 里公共部分之外的属性（认领计数、job a 的认领时刻与认领标识、一个写方不认识的属性）原样留下。出口整份
    比对：返回值与日志的两行、handler 发出的调用、读回的整份 STATE。"""
    import boto3

    reason = "这个 run 记下的 worker 协议版本是 3，后端是 2，后端不再执行它。"
    _fix_the_clock(monkeypatch)
    store = _seed_run(cloud_env["runs"], scopes=("a", "b"))
    [jobs_key] = _jobs_object_keys_of("run-1")
    assert store.try_claim_job("run-1", "a", claimed_at="2026-09-01T00:00:00+00:00") is True
    _change_head(cloud_env, "protocol-other")
    token = _corrupt_state(cloud_env, extra_note="留着")["jobs"]["a"]["claim_token"]  # 种子里认领时写下的标识
    fake_ecs.add("arn:task/1")

    assert lambda_exit(_ENTRIES["events-stream"]) == LambdaExit({"ok": True, "runs": ["run-1"]}, [
        _reject_line(reason), "sweep: run run-1：停掉仍在执行的 1 个 task"], [], [])
    jobs = {"a": {"status": "error", "claimed_at": "2026-09-01T00:00:00+00:00", "claim_token": token, "message": reason},
            "b": {"status": "error", "message": reason}}
    assert [(c.service, c.operation, c.params) for c in _advancer_calls] == _error_ending_calls(
        reason, jobs_key, jobs=jobs, seen=1)
    assert _state_item(cloud_env) == {
        "run_id": "run-1", "item_type": "STATE", "detached": True, "worker_task_def_arns": [_WORKER_REV], "status": "error",
        "status_group": "error", "started_at": "t0", "claim_count": 1, "write_seq": 2, "jobs": jobs, "extra_note": "留着",
        "ended_at": _GATE_CLOCK_TEXT, "message": reason}
    listed = boto3.client("s3", region_name="us-east-1").list_objects_v2(Bucket=_BUCKET, Prefix="reports/run-1/")
    assert listed.get("Contents", []) == []


def test_another_worker_protocol_is_told_before_missing_worker_images(cloud_env, fake_ecs, monkeypatch):
    """运行定义记下的 worker 协议版本不是后端的、又没有记下 worker 镜像：给协议版本那一句，不给没有记下 worker 镜像的那一句。这个 run
    按别的格式写出处理，后端不再按自己的协议解读它运行定义里的其余各项（`reconciler._gate_definition`）。出口整份比对，按值连同类型
    （`typed`）：返回值与日志（拒绝那一行，清扫没有列出 task）、读回的整份 STATE（run 与 job a 的说明都是协议版本那一句）。"""
    reason = "这个 run 记下的 worker 协议版本是 3，后端是 2，后端不再执行它。"
    _fix_the_clock(monkeypatch)
    _seed_run(cloud_env["runs"], worker_task_defs=None)
    _change_head(cloud_env, "protocol-other")

    assert typed(lambda_exit(_ENTRIES["events-stream"])) == typed(LambdaExit({"ok": True, "runs": ["run-1"]}, [
        _reject_line(reason), "sweep: run run-1：没有列出仍在执行的 task"], [], []))
    assert typed(_state_item(cloud_env)) == typed({
        "run_id": "run-1", "item_type": "STATE", "detached": True, "status": "error", "status_group": "error",
        "started_at": "t0", "claim_count": Decimal(0), "write_seq": Decimal(1),
        "jobs": {"a": {"status": "error", "message": reason}}, "ended_at": _GATE_CLOCK_TEXT, "message": reason})


# 闸放行之后推进一步到认领的那一次调用里，各入口记下的日志
_ADVANCED_LINES = {
    "events-stream": ["reconciler: run run-1 advanced (not done)"],
    "job-timeout": ["kicker: run run-1 advanced (not done)"],
    "state-insert": ["kicker: run run-1 到允许运行的时间那一次的定时触发建好（2999-01-01T00:00:00+00:00）",
                     "kicker: run run-1 允许运行的时间再过 5 分钟那一次的定时触发建好（2999-01-01T00:06:00+00:00）",
                     "kicker: run run-1 advanced (not done)"],
}


@pytest.mark.parametrize("entry", sorted(set(_ENTRIES) - {"ending-write"}))
def test_a_writer_version_that_is_not_a_string_does_not_stop_the_gate(cloud_env, fake_ecs, monkeypatch,
                                                                       _advancer_calls, entry):
    """两个号都与后端相同，头顶层与运行定义里的写出版本却不是字符串（这里是 17）：写出版本只记不比（ADR 0037 决策 7「提交记录里另记的
    两项」），闸放行，run 照常推进到认领，不记 error。终态写那一个入口过闸之后不推进，不在此列。

    出口整份比对，按值连同类型（`typed`）：返回值与日志（各入口推进之后的那几行，没有拒绝的一行）；读回的整份 STATE：job a 认领为 running，认领时刻是固定时钟的
    那一刻，认领计数与写入序号由 0 变 1，高水位为 0；认领标识是随机的，按要素比（16 位十六进制）；ECS 上的整份调用恰是起这个 job 的一次
    RunTask。"""
    _fix_the_clock(monkeypatch)
    _seed_run(cloud_env["runs"])
    head = _head(cloud_env)
    meta = json.loads(head["meta_json"])
    meta["cli_version"] = 17
    head.update(cli_version=17, meta_json=json.dumps(meta, ensure_ascii=False))
    cloud_env["runs"].put_item(Item=head)

    assert typed(lambda_exit(_ENTRIES[entry])) == typed(LambdaExit({"ok": True, "runs": ["run-1"]},
                                                                              _ADVANCED_LINES[entry], [], []))
    item = _state_item(cloud_env)
    token = item["jobs"]["a"].get("claim_token")
    assert isinstance(token, str) and re.fullmatch(r"[0-9a-f]{16}", token), token
    assert typed(item) == typed({
        **_SEEDED_STATE, "status": "running", "claim_count": Decimal(1), "write_seq": Decimal(1), "high_water_mark": Decimal(0),
        "jobs": {"a": {"status": "running", "claimed_at": _GATE_CLOCK_TEXT, "claim_token": token}}})
    environment = {"JOB_S3_URI": "s3://gherkai-artifacts/reports/run-1/jobs-in/a.json", "EVENTS_DDB_TABLE": "gherkai-events",
                   "RUN_ID": "run-1", "SCOPE_ID": "a", "ARTIFACT_S3_BUCKET": "gherkai-artifacts",
                   "ARTIFACT_S3_PREFIX": "reports/run-1/", "NOVA_LOGS_DIR": "/tmp/gherkai-run/run-1/nova-trajectories",
                   "NOVA_ACT_TIMEOUT_S": "120", "AWS_REGION": "us-east-1"}
    assert typed([(c.operation, c.params) for c in _advancer_calls if c.service == "ecs"]) == typed([("RunTask", {
        "cluster": "gherkai-cluster", "taskDefinition": _WORKER_REV, "launchType": "FARGATE",
        "networkConfiguration": {"awsvpcConfiguration": {"subnets": ["subnet-1"], "securityGroups": ["sg-1"],
                                                         "assignPublicIp": "ENABLED"}},
        "overrides": {"containerOverrides": [{"name": "novaact-worker", "environment": [
            {"name": k, "value": v} for k, v in environment.items()]}]},
        "count": 1, "startedBy": "run-1"})])


def test_the_error_ending_that_finds_the_run_already_ended_still_sweeps(cloud_env, fake_ecs, monkeypatch,
                                                                         _advancer_calls):
    """error 变体没写成、它重读到 run 已结束（别的写方先使 run 成为终态）时同样当场清扫（ADR 0054 决策九第 2 条③）；记录保持先结束它的
    那一方的结果。交错用钩子固定：闸读过运行态（未结束）之后、error 变体写之前，处置方以结束写结束了这个 run。

    出口整份比对：返回值；日志恰是两行，说已结束、没有再标为 error，再说清扫停掉一个 task；标准错误与日志记录为空。handler 发出的调用
    整份比对（钩子里读头与另一个写方的结束写不算 handler 的调用）：闸读一次 STATE，error 变体重读一次 STATE、不写，之后清扫。读回的
    STATE 整份是另一个写方按期限结束的那一份。"""
    store = _seed_run(cloud_env["runs"])
    cloud_env["runs"].delete_item(Key={"run_id": "run-1", "item_type": "META"})  # 头不在 → 走 error 变体
    fake_ecs.add("arn:task/1")
    real_read_head = DynamoDBRunStore.read_head
    ended_by_the_other_writer: list[dict] = []

    def read_head_then_another_writer_ends_the_run(self, run_id):
        from gherkai_core.run_status import RUN_ENDINGS

        head = real_read_head(self, run_id)
        assert store.end_run(run_id, RUN_ENDINGS["settle-past-deadline"], ended_at="2026-11-26T00:00:00+00:00") is True
        ended_by_the_other_writer.append(
            cloud_env["runs"].get_item(Key={"run_id": run_id, "item_type": "STATE"}, ConsistentRead=True)["Item"])
        return head

    monkeypatch.setattr(DynamoDBRunStore, "read_head", read_head_then_another_writer_ends_the_run)

    assert lambda_exit(_ENTRIES["events-stream"]) == LambdaExit({"ok": True, "runs": ["run-1"]}, [
        "skip: run run-1 已结束或运行状态记录已不在，没有再把它标为 error", "sweep: run run-1：停掉仍在执行的 1 个 task"], [], [])
    assert [(c.service, c.operation, c.params) for c in _advancer_calls] == [_GET_STATE, _GET_STATE, *_SWEEP_CALLS]
    assert _state_item(cloud_env) == {
        **_SEEDED_STATE, "status": "aborted", "status_group": "aborted", "write_seq": 1, "ended_at": "2026-11-26T00:00:00+00:00",
        "message": "已超过允许运行的时间（已记为已结束）",
        "jobs": {"a": {"status": "skipped", "message": "这个 run 已超过允许运行的时间，job 没有启动（已记为已结束）"}}}


def test_the_error_ending_that_finds_the_run_state_unreadable_only_logs(cloud_env, fake_ecs, monkeypatch, _advancer_calls):
    """error 变体重读到的运行态公共部分读不出（它不写）：与闸里的「读不出」同样只记一行日志、不清扫、不算失败。交错用钩子固定：闸读过
    运行态之后、error 变体写之前，记录被改成读不出（run 级状态为 unknown-status）。

    出口整份比对：返回值；日志恰是读不出的那一行，点名 run-1、接读端的原文；标准错误与日志记录为空。handler 发出的调用整份比对（钩子里
    读头与改写记录不算 handler 的调用）：闸读一次 STATE，error 变体重读一次 STATE，没有写，也没有 ECS 的列举与停止。STATE 保持被改坏
    之后的那一份。"""
    _seed_run(cloud_env["runs"])
    cloud_env["runs"].delete_item(Key={"run_id": "run-1", "item_type": "META"})
    fake_ecs.add("arn:task/1")
    real_read_head = DynamoDBRunStore.read_head
    corrupted: list = []

    def read_head_then_the_state_is_corrupted(self, run_id):
        head = real_read_head(self, run_id)
        corrupted.append(_corrupt_state(cloud_env, status="unknown-status"))
        return head

    monkeypatch.setattr(DynamoDBRunStore, "read_head", read_head_then_the_state_is_corrupted)

    assert lambda_exit(_ENTRIES["events-stream"]) == LambdaExit({"ok": True, "runs": ["run-1"]}, [
        "skip: run run-1 的运行状态记录读不出，不推进、不改写：读取运行状态表 gherkai-runs 里 run run-1 的状态记录时发现run 级状态缺失"
        "或不是认得的状态值，记录读不出，这次没有改写它。"], [], [])
    assert [(c.service, c.operation, c.params) for c in _advancer_calls] == [_GET_STATE, _GET_STATE]
    assert [_state_item(cloud_env)] == corrupted


def _without_frames(lines: list[str]) -> list[str]:
    """一段回溯去掉各帧的行：帧的行（文件位置、源码行与标出位置的那一行）以空格起头，内容随安装位置与解释器版本而变，不能写成字面量；留下
    各段的标题、异常行与段间的说明，按原来的先后。"""
    return [line for line in lines if not line.startswith(" ")]


_TRACEBACK_HEADER = "Traceback (most recent call last):"
_FRAME_HEADER = re.compile(r'  File "[^"]+", line \d+, in \S+')


def _without_traceback_frames(lines: list[str]) -> list[str]:
    """日志各行去掉每段回溯里帧的行，其余各行原样、按原来的先后留下：回溯之外的行（以空格起头的也算）与各段的标题、异常行都留下。帧的行
    在标题之后、异常行之前，内容随安装位置与解释器版本而变，不能写成字面量；每一帧以 `  File "…", line N, in …` 起头，其后是以四个空格
    起头的源码行与标出位置的行。标题之后没有帧、帧里出现别的形态的行、或最后一段回溯没有异常行时抛出 ValueError。"""
    kept: list[str] = []
    frames: int | None = None  # 正在去掉的这段回溯里已去掉的帧的行数；不在帧里时为 None
    for line in lines:
        if frames is not None:
            if _FRAME_HEADER.fullmatch(line) or (frames and line.startswith("    ")):
                frames += 1
                continue
            if not frames or line.startswith(" "):
                raise ValueError(f"回溯的帧里有别的形态的行：{line!r}")
            frames = None
        kept.append(line)
        if line == _TRACEBACK_HEADER:
            frames = 0
    if frames is not None:
        raise ValueError("最后一段回溯没有异常行")
    return kept


def _log_with_tracebacks(lines: list[str]):
    """期望一侧的日志：标准输出的各行恰为 lines，其中各段回溯的帧按要素比（`_without_traceback_frames` 去掉它们之后与 lines 相等）。"""
    return matching(f"去掉回溯各帧的行之后恰为 {lines!r} 的各行", lambda out: _without_traceback_frames(out) == lines)


@pytest.mark.parametrize("entry", sorted(_GATE_ENTRIES))
def test_a_failed_error_ending_is_logged_and_fails_the_record(cloud_env, fake_ecs, monkeypatch, _advancer_calls, entry):
    """结束写本身的失败原样抛出（同一段第二步末项），记为这条记录的失败、让这次调用失败；抛出之前记一行，带上原因与读端诊断的原文，并说明
    标为 error 的写没有写成：这次写可能每次都写不成，日志里不能只剩回溯。没有写成就不清扫。各入口相同。输入：meta_json 不是合法的 JSON
    （定义违约），error 变体那一次条件写被限流（故障放在 AWS 调用这一层，经过 adapter 里真实的写法）。

    出口整份比对：返回值是这次调用失败的那个异常与整句；日志先是没有写成的那一行与这条记录没有处理完的那一行，再接一段回溯，日志按要素比
    （回溯各帧的行随安装位置与解释器版本而变，`_without_traceback_frames` 去掉它们之后与写出的各行相等：两行说明、各段的标题与异常行，转述第三方的
    原文取自测试一侧对同一输入的调用）；标准错误与日志记录为空。handler 发出的调用整份比对：读 STATE、读头、error 变体重读 STATE，那一次
    条件写恰尝试一次（参数整份），没有清扫。STATE 与种子相同。"""
    import botocore.client
    from botocore.exceptions import ClientError

    _fix_the_clock(monkeypatch)
    _seed_run(cloud_env["runs"])
    _change_head(cloud_env, "meta-json-broken")
    fake_ecs.add("arn:task/1")
    throttled = {"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "slow down"},
                 "ResponseMetadata": {"HTTPStatusCode": 400}}
    real_call = botocore.client.BaseClient._make_api_call
    attempted: list = []

    def _make_api_call(self, operation_name, api_params):
        if operation_name == "UpdateItem" and api_params.get("Key") == {"run_id": "run-1", "item_type": "STATE"}:
            attempted.append(("dynamodb", operation_name, dict(api_params)))
            raise ClientError(throttled, operation_name)
        return real_call(self, operation_name, api_params)

    monkeypatch.setattr(botocore.client.BaseClient, "_make_api_call", _make_api_call)
    handler, event = {
        "events-stream": (reconciler.handler, {"Records": [_stream_record("run-1#a")]}),
        "state-insert": (reconciler.kicker_handler, {"Records": [_runs_stream_record("run-1")]}),
        "ending-write": (reconciler.kicker_handler, {"Records": [_terminal_modify("run-1")]}),
        "job-timeout": (reconciler.kicker_handler, {"run_id": "run-1", "timeout_scope": "a"}),
        "deadline-timer": (reconciler.kicker_handler, {"run_id": "run-1", "run_timer": "deadline"}),
        "overdue-timer": (reconciler.kicker_handler, {"run_id": "run-1", "run_timer": "overdue"}),
    }[entry]

    got = lambda_exit(handler, event, None)

    who = "reconciler" if entry == "events-stream" else "kicker"
    json_error = _third_party_text(lambda: json.loads("{不是 JSON"))
    diagnosis = _UNUSABLE_RECORDS["meta-json-broken"][1]
    logged_lines = [
        f"reject: run run-1 不推进——{_DEFINITION_REASON}；诊断：{diagnosis}；把它标为 error 的写没有写成",
        f"{who}: run run-1 这次没有处理完，这次调用最后会失败、稍后重试；同一批里别的 run 照常处理：",
        "Traceback (most recent call last):", f"json.decoder.JSONDecodeError: {json_error}", "",
        "The above exception was the direct cause of the following exception:", "",
        "Traceback (most recent call last):", f"gherkai_core.errors.DefinitionContractError: {diagnosis}", "",
        "During handling of the above exception, another exception occurred:", "",
        "Traceback (most recent call last):", f"botocore.exceptions.ClientError: {ClientError(throttled, 'UpdateItem')}", ""]
    assert typed(got) == typed(LambdaExit(
        Raised(reconciler._RunsNotDone, f"{who}: 1 个 run 这次没有处理完，稍后重试：run-1"),
        _log_with_tracebacks(logged_lines),
        [], []))
    get_state, get_head, get_state_again, write, *_ = _error_ending_calls(_DEFINITION_REASON, None)
    assert ([(c.service, c.operation, c.params) for c in _advancer_calls], attempted) == (
        [get_state, get_head, get_state_again], [write])
    assert _state_item(cloud_env) == _SEEDED_STATE


def _throttled_on(fault: str):
    """（AWS 调用的操作名, 参数）→ 是否让这一次调用被限流：只对 run-1 的那一种读生效。"""
    from gherkai_runtime import names

    def hit(operation_name: str, api_params: dict) -> bool:
        if fault in ("state-read", "head-read"):
            want = "STATE" if fault == "state-read" else "META"
            return operation_name == "GetItem" and api_params.get("Key") == {"run_id": "run-1", "item_type": want}
        return operation_name == "GetObject" and api_params.get("Key", "").startswith(f"{names.DEFINITIONS_PREFIX}run-1/")

    return hit


# 种子 run 照常做首轮推进的用例：首轮推进里不受控的三项先由输入固定（jobs 对象键里的随机段、认领标记 `ddb.secrets` 与组合根墙钟
# 10:10:00，认领时刻由它给出），推进之后读回的那个 run 的 STATE 条目即 `_state_after_a_first_advance` 给出的那一份
def _fix_the_inputs_of_a_first_advance(monkeypatch) -> None:
    import types

    from gherkai_core.adapters.run_store import ddb, jobs_object
    from gherkai_runtime import compose

    monkeypatch.setattr(jobs_object, "_new_segment", lambda: _JOBS_SEGMENT)
    monkeypatch.setattr(compose, "now", lambda: _dt.datetime.fromisoformat("2026-11-08T10:10:00+00:00"))
    monkeypatch.setattr(ddb, "secrets", types.SimpleNamespace(token_hex=lambda nbytes: "c1a1" * (nbytes // 2)))


def _state_after_a_first_advance(run_id: str) -> dict:
    """种子 run 做完首轮推进之后读回的整份 STATE：job a 在 10:10:00 被认领、在执行，认领计数与写入序号由 0 变 1。"""
    return {"run_id": run_id, "item_type": "STATE", "status": "running", "status_group": "live", "started_at": "t0", "detached": True,
            "claim_count": Decimal(1), "high_water_mark": Decimal(0), "write_seq": Decimal(1), "worker_task_def_arns": [_WORKER_REV],
            "jobs": {"a": {"status": "running", "claimed_at": "2026-11-08T10:10:00+00:00", "claim_token": "c1a1c1a1c1a1c1a1"}}}


# 闸里三种读被限流时日志里回溯的各段（去掉各帧的行之后）：限流的原文是 botocore 对同一个错误给出的那一句
_READ_FAILURE_TRACEBACKS = {
    "state-read": ["Traceback (most recent call last):",
                   "botocore.exceptions.ClientError: An error occurred (ProvisionedThroughputExceededException) when calling the "
                   "GetItem operation: slow down", ""],
    "head-read": ["Traceback (most recent call last):",
                  "botocore.exceptions.ClientError: An error occurred (ProvisionedThroughputExceededException) when calling the "
                  "GetItem operation: slow down", ""],
    "jobs-object-read": ["Traceback (most recent call last):",
                         "botocore.exceptions.ClientError: An error occurred (SlowDown) when calling the GetObject operation: "
                         "slow down", "",
                         "The above exception was the direct cause of the following exception:", "",
                         "Traceback (most recent call last):",
                         "gherkai_core.adapters.run_store.jobs_object.JobsObjectUnreadable: 读取 run run-1 的提交记录里的 job 列表"
                         f"（s3://gherkai-artifacts/definitions/run-1/{_JOBS_SEGMENT}.json）失败：An error occurred (SlowDown) when "
                         "calling the GetObject operation: slow down", ""],
}


@pytest.mark.parametrize("fault", ["state-read", "head-read", "jobs-object-read"])
def test_a_read_failure_fails_only_its_own_record(cloud_env, fake_ecs, monkeypatch, fault):
    """闸里读取本身的错误原样抛出，记为这条记录的失败（ADR 0054 决策九「落实时」第一、二步）：读运行态、读提交记录的头、取 jobs
    对象被限流时，这个 run 不写、不清扫、不推进，同一批里另一个 run 照常推进，全部处理完之后这次调用失败、由流重试（同一决策第 2 条
    「失败与批的隔离」）。故障放在 AWS 调用这一层，经过 adapter 里的真实读法：读法把错误吞成「不存在」时，第一步会按运行态不存在清扫
    一个仍在执行的 run，第二步会以 error 变体结束一个正常的 run。

    这一次调用的出口整份比对：返回值是这次调用失败的那个异常与整句，失败的 run 只有 run-1；日志先是 run-1 没有处理完的那一行，再接一段
    回溯，最后是 run-2 推进的那一行，日志按要素比（回溯各帧的行随安装位置与解释器版本而变，`_without_traceback_frames` 去掉它们之后与写出的各行
    相等）；标准错误与日志记录为空。没有列举与停止 task；run-1 的条目不变，run-2 的 STATE 条目整份读回比对。"""
    import botocore.client
    from botocore.exceptions import ClientError

    _fix_the_inputs_of_a_first_advance(monkeypatch)
    _seed_run(cloud_env["runs"], run_id="run-1")
    _seed_run(cloud_env["runs"], run_id="run-2")
    fake_ecs.add("arn:task/1")
    runs_before = [i for i in _runs_items(cloud_env) if i["run_id"] == "run-1"]
    hit = _throttled_on(fault)
    real_call = botocore.client.BaseClient._make_api_call
    hits: list[str] = []

    def _make_api_call(self, operation_name, api_params):
        if hit(operation_name, api_params):
            hits.append(operation_name)
            code = "SlowDown" if operation_name == "GetObject" else "ProvisionedThroughputExceededException"
            raise ClientError({"Error": {"Code": code, "Message": "slow down"},
                               "ResponseMetadata": {"HTTPStatusCode": 503 if code == "SlowDown" else 400}}, operation_name)
        return real_call(self, operation_name, api_params)

    monkeypatch.setattr(botocore.client.BaseClient, "_make_api_call", _make_api_call)

    got = lambda_exit(reconciler.handler, {"Records": [_stream_record("run-1#a"), _stream_record("run-2#a")]}, None)

    # 之后的读（Scan 与 run-2 的 GetItem）不落在故障上，替换不必撤回
    assert hits == (["GetObject"] if fault == "jobs-object-read" else ["GetItem"]), "故障没有恰好落在要核的那一次读上，断言会空转"
    logged_lines = ["reconciler: run run-1 这次没有处理完，这次调用最后会失败、稍后重试；同一批里别的 run 照常处理：",
                    *_READ_FAILURE_TRACEBACKS[fault], "reconciler: run run-2 advanced (not done)"]
    assert (typed(got), got.value.error.failed) == (typed(LambdaExit(
        Raised(reconciler._RunsNotDone, "reconciler: 1 个 run 这次没有处理完，稍后重试：run-1"),
        _log_with_tracebacks(logged_lines),
        [], [])), ["run-1"])
    assert [i for i in _runs_items(cloud_env) if i["run_id"] == "run-1"] == runs_before  # 没有 error 变体，也没有别的写
    assert (fake_ecs.listed, fake_ecs.stopped) == ([], [])  # 没有清扫
    assert typed(cloud_env["runs"].get_item(Key={"run_id": "run-2", "item_type": "STATE"}, ConsistentRead=True)["Item"]) == typed(
        _state_after_a_first_advance("run-2"))


def test_a_sweep_failure_fails_its_record_after_the_rest_of_the_batch(cloud_env, fake_ecs, monkeypatch):
    """清扫的失败记为这条记录的失败（同一条）：已结束的 run-1 清扫失败，同一批里的 run-2 照常推进，这次调用最后失败。

    这一次调用的出口整份比对：返回值是这次调用失败的那个异常与整句，失败的 run 只有 run-1；日志依次是 run-1 已结束、没有处理完与一段
    回溯，再是 run-2 建好两次定时触发与推进的各行，日志按要素比（回溯各帧的行随安装位置与解释器版本而变，`_without_traceback_frames` 去掉它们
    之后与写出的各行相等）；标准错误与日志记录为空。run-2 的 STATE 条目整份读回比对。"""
    _fix_the_inputs_of_a_first_advance(monkeypatch)
    _seed_finished_run(cloud_env)
    _seed_run(cloud_env["runs"], run_id="run-2")
    real_list = fake_ecs.list_tasks

    def list_tasks(**kw):
        if kw.get("startedBy") == "run-1":
            raise RuntimeError("ListTasks 被限流")
        return real_list(**kw)

    fake_ecs.list_tasks = list_tasks

    got = lambda_exit(reconciler.kicker_handler, {"Records": [_terminal_modify("run-1"), _runs_stream_record("run-2")]}, None)

    logged_lines = ["skip: run run-1 已结束，不再改写它的结果",
                    "kicker: run run-1 这次没有处理完，这次调用最后会失败、稍后重试；同一批里别的 run 照常处理：",
                    "Traceback (most recent call last):", "RuntimeError: ListTasks 被限流", "",
                    "kicker: run run-2 到允许运行的时间那一次的定时触发建好（2999-01-01T00:00:00+00:00）",
                    "kicker: run run-2 允许运行的时间再过 5 分钟那一次的定时触发建好（2999-01-01T00:06:00+00:00）",
                    "kicker: run run-2 advanced (not done)"]
    assert (typed(got), got.value.error.failed) == (typed(LambdaExit(
        Raised(reconciler._RunsNotDone, "kicker: 1 个 run 这次没有处理完，稍后重试：run-1"),
        _log_with_tracebacks(logged_lines),
        [], [])), ["run-1"])
    assert typed(cloud_env["runs"].get_item(Key={"run_id": "run-2", "item_type": "STATE"}, ConsistentRead=True)["Item"]) == typed(
        _state_after_a_first_advance("run-2"))


def test_a_sweep_failure_on_a_job_timeout_trigger_fails_the_invocation(cloud_env, fake_ecs):
    """定时触发的调用只带一个 run：清扫的失败让这次调用失败，由 AWS 的重试再调用（同一条末句）。

    这一次调用的出口整份比对：返回值是这次调用失败的那个异常与整句；日志依次是 run-1 已结束、没有处理完与一段回溯，日志按要素比（回溯
    各帧的行随安装位置与解释器版本而变，`_without_traceback_frames` 去掉它们之后与写出的各行相等）；标准错误与日志记录为空。"""
    _seed_finished_run(cloud_env)

    def list_tasks(**kw):
        raise RuntimeError("ListTasks 被限流")

    fake_ecs.list_tasks = list_tasks
    logged_lines = ["skip: run run-1 已结束，不再改写它的结果",
                    "kicker: run run-1 这次没有处理完，这次调用最后会失败、稍后重试；同一批里别的 run 照常处理：",
                    "Traceback (most recent call last):", "RuntimeError: ListTasks 被限流", ""]
    assert typed(lambda_exit(reconciler.kicker_handler, {"run_id": "run-1", "timeout_scope": "a"}, None)) == typed(LambdaExit(
        Raised(reconciler._RunsNotDone, "kicker: 1 个 run 这次没有处理完，稍后重试：run-1"),
        _log_with_tracebacks(logged_lines),
        [], []))


def test_a_stop_task_failure_fails_its_record_after_stopping_the_rest(cloud_env, fake_ecs, monkeypatch):
    """清扫里 StopTask 的失败同样记为这条记录的失败（ADR 0054 决策九第 2 条「失败与批的隔离」）：同一个 run 列出的别的 task 照常停掉，
    同一批里的 run-2 照常推进，这次调用最后失败；重试时那个 task 仍列得出、被停下。

    两次调用的出口都整份比对。第一次：返回值是这次调用失败的那个异常与整句，失败的 run 只有 run-1；日志依次是 run-1 已结束、清扫停掉
    一个而另一个没有停掉、没有处理完与一段回溯，再是 run-2 建好两次定时触发与推进的各行，日志按要素比（回溯各帧的行随安装位置与解释器
    版本而变，`_without_traceback_frames` 去掉它们之后与写出的各行相等）；标准错误与日志记录为空。第二次：照常返回，日志是已结束与清扫两行。ECS
    的列举与停止每次都整份比对，run-2 的 STATE 条目整份读回比对。"""
    _fix_the_inputs_of_a_first_advance(monkeypatch)
    _seed_finished_run(cloud_env)
    _seed_run(cloud_env["runs"], run_id="run-2")
    fake_ecs.add("arn:task/refused-once")
    fake_ecs.add("arn:task/stoppable")
    real_stop = fake_ecs.stop_task
    refused: list[str] = []

    def stop_task(**kw):
        if kw["task"] == "arn:task/refused-once" and not refused:
            refused.append(kw["task"])
            raise RuntimeError("StopTask 被限流")
        return real_stop(**kw)

    fake_ecs.stop_task = stop_task
    sweep_list = {"cluster": "gherkai-cluster", "startedBy": "run-1", "desiredStatus": "RUNNING"}
    stop_stoppable = {"cluster": "gherkai-cluster", "task": "arn:task/stoppable",
                      "reason": "gherkai: the run has ended; stopping its remaining task"}

    got = lambda_exit(reconciler.kicker_handler, {"Records": [_terminal_modify("run-1"), _runs_stream_record("run-2")]}, None)

    logged_lines = ["skip: run run-1 已结束，不再改写它的结果",
                    "sweep: run run-1：列出仍在执行的 2 个 task，停掉 1 个，1 个没有停掉、稍后重试：arn:task/refused-once",
                    "kicker: run run-1 这次没有处理完，这次调用最后会失败、稍后重试；同一批里别的 run 照常处理：",
                    "Traceback (most recent call last):", "RuntimeError: StopTask 被限流", "",
                    "kicker: run run-2 到允许运行的时间那一次的定时触发建好（2999-01-01T00:00:00+00:00）",
                    "kicker: run run-2 允许运行的时间再过 5 分钟那一次的定时触发建好（2999-01-01T00:06:00+00:00）",
                    "kicker: run run-2 advanced (not done)"]
    assert (typed(got), got.value.error.failed) == (typed(LambdaExit(
        Raised(reconciler._RunsNotDone, "kicker: 1 个 run 这次没有处理完，稍后重试：run-1"),
        _log_with_tracebacks(logged_lines),
        [], [])), ["run-1"])
    assert refused == ["arn:task/refused-once"]
    assert (fake_ecs.listed, fake_ecs.stopped) == ([sweep_list], [stop_stoppable])
    assert typed(cloud_env["runs"].get_item(Key={"run_id": "run-2", "item_type": "STATE"}, ConsistentRead=True)["Item"]) == typed(
        _state_after_a_first_advance("run-2"))

    # 流重试这一条：没有停掉的那个 task 仍列得出（期望状态仍是运行中），这一次停下
    assert typed(lambda_exit(reconciler.kicker_handler, {"Records": [_terminal_modify("run-1")]}, None)) == typed(LambdaExit(
        {"ok": True, "runs": ["run-1"]}, ["skip: run run-1 已结束，不再改写它的结果", "sweep: run run-1：停掉仍在执行的 1 个 task"], [], []))
    assert (fake_ecs.listed, fake_ecs.stopped) == ([sweep_list, sweep_list], [stop_stoppable, {
        "cluster": "gherkai-cluster", "task": "arn:task/refused-once",
        "reason": "gherkai: the run has ended; stopping its remaining task"}])


def test_a_batch_with_both_records_of_a_finished_run_passes_the_gate_once(cloud_env, fake_ecs, monkeypatch):
    """同一批里按 run 去重（ADR 0054 决策九第 2 条）：同一个 run 在同一批里既有 STATE 的新建又有终态写（流积压之后一次投递）时，真实的
    handler 只过一次闸、只清扫一次；run 已结束，不推进。这一次调用的出口整份比对：返回值，日志恰为已结束与清扫两行，标准错误与日志
    记录为空；ECS 上的调用整份比对：按 run-1 的启动标识列一次运行中的 task、停掉它，说明是清扫那一句（不带超时哨兵）。数闸的探针夹在
    handler 入口与 Lambda code 之间，`_advancer_calls` 不记经过它的调用，这里比 ECS 替身记下的调用。停下的那个 task 的 STOPPED 事件交给
    退出观察者，观察者那一次调用的出口整份比对：清扫的停止原因不算超时停止。"""
    _seed_finished_run(cloud_env)
    fake_ecs.add("arn:task/1")
    _forbid_advancing(monkeypatch)
    gates: list[str] = []
    real_gate = reconciler._gate
    monkeypatch.setattr(reconciler, "_gate", lambda rid, backend: gates.append(rid) or real_gate(rid, backend))

    assert typed(lambda_exit(reconciler.kicker_handler, {"Records": [_runs_stream_record("run-1"), _terminal_modify("run-1")]},
                             None)) == typed(LambdaExit({"ok": True, "runs": ["run-1"]}, [
        "skip: run run-1 已结束，不再改写它的结果", "sweep: run run-1：停掉仍在执行的 1 个 task"], [], []))

    assert gates == ["run-1"]
    assert (fake_ecs.listed, fake_ecs.stopped) == (
        [{"cluster": "gherkai-cluster", "startedBy": "run-1", "desiredStatus": "RUNNING"}],
        [{"cluster": "gherkai-cluster", "task": "arn:task/1", "reason": "gherkai: the run has ended; stopping its remaining task"}])
    assert typed([_observed_exit_of(stop) for stop in fake_ecs.stopped]) == typed([_exit_observed_without_timeout()])


@pytest.mark.parametrize("hook", ["after-head-read", "after-assemble"])
@pytest.mark.parametrize("entry", sorted(set(_ENTRIES) - {"ending-write"}))
def test_a_run_ended_between_the_gate_and_the_advance_is_only_swept(cloud_env, fake_ecs, monkeypatch, entry, hook):
    """闸是先读后判、不是原子的（`reconciler._gate`）：闸第一步读到未结束之后，别的写方结束了这个 run——落在读头之后（第二步仍按第一步
    读到的条目解读、放行），或落在放行与装配之后、推进步骤读运行态之前。两个流记录的入口由推进步骤读到终态：它停止推演（ADR 0034 机制三
    「run 级状态只进不退」条④），宿主只清扫（ADR 0054 决策九第 2 条③「推进步骤返回 run 已结束」）。job 到点停止的入口由到点停止的复查
    读到 run 已结束：当场清扫，不推进（同一条③「job 到点停止的复查」）。各入口都不起 task、不生成报告，记录保持另一方的结果。交错用钩子
    固定：在真实的读头或装配之后，处置方以结束写结束这个 run。终态写那一个入口过闸之后不推进，不在此列。"""
    import boto3
    import gherkai_core.reconcile as _cr
    from gherkai_core.run_status import RUN_ENDINGS

    store = _seed_run(cloud_env["runs"])
    fake_ecs.add("arn:task/1")
    after_the_other_writer: list[list[dict]] = []
    ticks: list[int] = []
    real_tick = _cr.tick
    monkeypatch.setattr(_cr, "tick", lambda *a, **kw: ticks.append(1) or real_tick(*a, **kw))

    def another_writer_ends_the_run(run_id):
        assert store.end_run(run_id, RUN_ENDINGS["settle-past-deadline"], ended_at="2026-11-26T00:00:00+00:00") is True
        after_the_other_writer.append(_runs_items(cloud_env))

    if hook == "after-head-read":
        real_read_head = DynamoDBRunStore.read_head

        def read_head_then_the_run_ends(self, run_id):
            head = real_read_head(self, run_id)
            another_writer_ends_the_run(run_id)
            return head

        monkeypatch.setattr(DynamoDBRunStore, "read_head", read_head_then_the_run_ends)
    else:
        real_assemble = reconciler._assemble

        def assemble_then_the_run_ends(run_id, meta, backend):
            built = real_assemble(run_id, meta, backend)
            another_writer_ends_the_run(run_id)
            return built

        monkeypatch.setattr(reconciler, "_assemble", assemble_then_the_run_ends)

    assert _ENTRIES[entry]()["ok"] is True

    assert len(after_the_other_writer) == 1, "钩子没有走到，断言会空转"
    _assert_swept_once(fake_ecs, stopped=["arn:task/1"])
    assert ticks == ([] if entry == "job-timeout" else [1])
    assert fake_ecs.run_tasks == []
    assert _runs_items(cloud_env) == after_the_other_writer[0]  # 记录保持处置方写下的结果
    assert store.load_run_state("run-1").status == Status.ABORTED
    listed = boto3.client("s3", region_name="us-east-1").list_objects_v2(Bucket=_BUCKET, Prefix="reports/")
    assert listed.get("Contents", []) == []


@pytest.mark.parametrize("entry", sorted(set(_ENTRIES) - {"ending-write"}))
def test_a_run_whose_state_is_gone_after_the_gate_is_swept_by_the_call_that_rereads_it(cloud_env, fake_ecs, monkeypatch,
                                                                                        entry):
    """过闸之后的重读读到运行态不存在，同样当场清扫（ADR 0054 决策九第 2 条③与①）。交错用钩子固定：放行与装配之后，STATE 条目被人
    删去。两个流记录的入口：推进步骤读不到运行态、返回继续推进，防御性超时扫描开头的重读读到不存在，清扫。job 到点停止的入口（它的
    job 正在执行、截止时刻早已过去）：复查读到不存在，当场清扫、不推进。各入口恰好清扫一次（不带超时哨兵），不起 task，不写 runs 表。
    把不存在当作「没有要处置的 job」时，流记录的入口不清扫，job 到点停止的入口改由推进之后的扫描清扫。"""
    import gherkai_core.reconcile as _cr

    _seed_claimed_run(cloud_env, ["a"], deadline_at="2999-01-01T00:00:00+00:00")
    fake_ecs.add("arn:task/1", scope_id="a")
    after_the_delete: list[list[dict]] = []
    real_assemble = reconciler._assemble

    def assemble_then_the_state_is_deleted(run_id, meta, backend):
        built = real_assemble(run_id, meta, backend)
        cloud_env["runs"].delete_item(Key={"run_id": run_id, "item_type": "STATE"})
        after_the_delete.append(_runs_items(cloud_env))
        return built

    monkeypatch.setattr(reconciler, "_assemble", assemble_then_the_state_is_deleted)
    ticks: list[int] = []
    real_tick = _cr.tick
    monkeypatch.setattr(_cr, "tick", lambda *a, **kw: ticks.append(1) or real_tick(*a, **kw))

    assert _ENTRIES[entry]()["ok"] is True

    assert len(after_the_delete) == 1, "钩子没有走到，断言会空转"
    _assert_swept_once(fake_ecs, stopped=["arn:task/1"])
    assert ticks == ([] if entry == "job-timeout" else [1])
    assert fake_ecs.run_tasks == []
    assert _runs_items(cloud_env) == after_the_delete[0]


# 推进之后做防御性超时扫描的三个入口：events 表流的记录、STATE 条目的新建、job 到点停止的触发（这里它的 job 还没有启动，到点停止
# 不动手、之后照常推进）。期限那一次带来的强制推进不做扫描，不在其中。
_SCANNING_ENTRIES = {
    "events-stream": _ENTRIES["events-stream"],
    "state-insert": _ENTRIES["state-insert"],
    "job-timeout": lambda: reconciler.kicker_handler({"run_id": "run-1", "timeout_scope": "b"}, None),
}


@pytest.mark.parametrize("hook", ["after-the-advance-step", "before-a-job-timeout-recheck"])
@pytest.mark.parametrize("entry", sorted(_SCANNING_ENTRIES))
def test_a_run_the_user_side_settles_after_the_gate_is_swept_by_the_call_that_rereads_it(cloud_env, fake_ecs, monkeypatch,
                                                                                         entry, hook):
    """过闸之后这次调用里重读运行态读到 run 已结束，这次调用当场清扫（ADR 0054 决策九第 2 条③）：防御性超时扫描开头的重读、job 到点
    停止的复查都算。交错用钩子固定，由用户一侧的处置（`settle.settle_run`，期限加 300 秒早已过）把 run 写成终态：落在推进步骤返回
    「继续推进」之后、扫描开头的重读之前；或落在对已过截止时刻的 job 做到点停止的复查之前（扫描里的那一次，job 到点停止的触发里是它
    自己的那一次）。这次调用列举并停掉那个执行中的 task（StopTask 的说明是清扫那一句、不带超时哨兵），不做超时停止，记录保持处置写下的
    结果。只靠处置那次写经流带来的一次清扫时，那条流记录被丢弃就没有调用再停这个 task。"""
    import gherkai_core.reconcile as _cr
    from gherkai_runtime import compose, settle

    store = _seed_claimed_run(cloud_env, ["a"], pending=["b"], deadline_at=_iso_ago(400))
    fake_ecs.add("arn:task/1", scope_id="a")
    settled: list = []

    def the_user_side_settles():
        if not settled:
            settled.append(settle.settle_run(reconciler._backend().settle_target, "run-1", clock=compose.now, dry_run=False))

    if hook == "after-the-advance-step":
        real_tick = _cr.tick

        def tick_then_the_user_side_settles(*a, **kw):
            result = real_tick(*a, **kw)
            assert result.outcome is _cr.TickOutcome.CONTINUE, "前提：推进步骤返回继续推进"
            the_user_side_settles()
            return result

        monkeypatch.setattr(_cr, "tick", tick_then_the_user_side_settles)
    else:
        real_handle_timeout = reconciler._handle_timeout

        def the_user_side_settles_before_the_recheck(*a, **kw):
            the_user_side_settles()
            return real_handle_timeout(*a, **kw)

        monkeypatch.setattr(reconciler, "_handle_timeout", the_user_side_settles_before_the_recheck)
    runs_after: list = []
    real_sweep = reconciler._sweep
    monkeypatch.setattr(reconciler, "_sweep", lambda rid, backend: runs_after.append(_runs_items(cloud_env)) or real_sweep(
        rid, backend))

    assert _SCANNING_ENTRIES[entry]()["ok"] is True

    [result] = settled
    assert (result.outcome, result.reason) == (settle.Outcome.SETTLED, settle.Reason.PAST_DEADLINE)
    _assert_swept_once(fake_ecs, stopped=["arn:task/1"])
    assert _runs_items(cloud_env) == runs_after[0]  # 清扫不写 runs 表，记录保持处置写下的结果
    assert store.load_run_state("run-1").status == Status.ABORTED


def test_a_job_the_defensive_scan_cannot_handle_does_not_hold_up_the_others(cloud_env, fake_ecs, monkeypatch):
    """防御性超时扫描逐个 job 隔离（ADR 0034「job timeout」节 `JobState.claimed_at` 条②）：三个已过截止时刻加余量的 job 里，一个的退出
    记录点查被限流时，排在它后面的照常处置、停下。扫描的失败隔离在这次调用之内（ADR 0054 决策九第 2 条「失败与批的隔离」）：调用照常
    成功返回，没有为它安排的重试，日志照实说这一次不再重试、这个 run 之后再推进时会再检查。

    这一次调用的出口整份比对：返回值；日志依次是推进、三个 job 各自已过截止时刻、a 与 c 的停止、b 没有处置完，最后一行说这一次不再重试
    （没有「稍后重试」那一句）；标准错误与日志记录为空。组合根墙钟固定在 10:10:00（认领 10:00:00 加预算 300 秒之后再过 300 秒），日志里
    超过截止时刻的秒数由它给出。ECS 上的停止整份比对：停下 a 与 c，说明带超时哨兵、是预算那一句。"""
    from gherkai_runtime import compose

    monkeypatch.setattr(compose, "now", lambda: _dt.datetime.fromisoformat("2026-11-08T10:10:00+00:00"))
    _seed_claimed_run(cloud_env, ["a", "b", "c"], deadline_at="2999-01-01T00:00:00+00:00")  # 认领加预算早已过去
    for sid in ("a", "b", "c"):
        fake_ecs.add(f"arn:task/{sid}", scope_id=sid)
    checked = _exit_check_throttled_for(monkeypatch, "b")
    throttled = ("An error occurred (ProvisionedThroughputExceededException) when calling the GetItem operation: slow down")

    assert typed(lambda_exit(reconciler.handler, {"Records": [_stream_record("run-1#a")]}, None)) == typed(LambdaExit(
        {"ok": True, "runs": ["run-1"]}, [
            "reconciler: run run-1 advanced (not done)",
            "defensive-timeout: run=run-1 scope=a 已过截止时刻（job 的墙钟预算用尽）300 秒，超过余量 120 秒",
            "timeout-stop: run=run-1 scope=a task=arn:task/a（job 的墙钟预算用尽）",
            "defensive-timeout: run=run-1 scope=b 已过截止时刻（job 的墙钟预算用尽）300 秒，超过余量 120 秒",
            f"defensive-timeout: run=run-1 scope=b 没有处置完，接着检查别的 job：{throttled}",
            "defensive-timeout: run=run-1 scope=c 已过截止时刻（job 的墙钟预算用尽）300 秒，超过余量 120 秒",
            "timeout-stop: run=run-1 scope=c task=arn:task/c（job 的墙钟预算用尽）",
            f"reconciler: run run-1 超时兜底检查未完成，这次不再重试，这个 run 之后再推进时会再检查：{throttled}"], [], []))

    # 被限流的 b 之后还有要处置的 c，照得出逐个 job 的隔离
    assert checked == ["a", "b", "c"]
    assert fake_ecs.stopped == [
        {"cluster": "gherkai-cluster", "task": "arn:task/a", "reason": "gherkai-job-timeout: scope exceeded 300s budget"},
        {"cluster": "gherkai-cluster", "task": "arn:task/c", "reason": "gherkai-job-timeout: scope exceeded 300s budget"}]


def test_a_scan_that_reads_the_run_ended_after_a_failed_job_still_sweeps_at_once(cloud_env, fake_ecs, monkeypatch):
    """防御性超时扫描里两条规则叠加的那一支（ADR 0034「job timeout」节 `JobState.claimed_at` 条②、ADR 0054 决策九第 2 条③）：两个已过
    截止时刻加余量的 job，a 的处置失败（退出记录点查被限流）、记下之后接着处置 b；b 的到点停止复查之前用户一侧的处置把 run 写成终态，
    复查读到 run 已结束。这次调用经 handler 入口当场清扫、停掉两个仍在执行的 task（清扫那一句、不带超时哨兵），调用成功返回；记下的
    a 的失败不再抛出。先抛出记下的失败时，失败被隔离在调用之内、只记日志，这次调用不清扫。

    这一次调用的出口整份比对：返回值；日志依次是推进、a 已过截止时刻与没有处置完、b 已过截止时刻、读到已结束与清扫（没有超时兜底检查
    未完成那一行）；标准错误与日志记录为空。组合根墙钟固定在 10:20:00（认领 10:00:00 加预算 300 秒之后再过 900 秒，run 的期限在 400
    秒之前），日志里超过截止时刻的秒数与处置写下的结束时刻由它给出。ECS 上的调用整份比对，读回的 STATE 整份比对。停下的两个 task 的
    STOPPED 事件各交给退出观察者，观察者每一次调用的出口整份比对：清扫的停止原因不算超时停止。"""
    from gherkai_runtime import compose, settle

    monkeypatch.setattr(compose, "now", lambda: _dt.datetime.fromisoformat("2026-11-08T10:20:00+00:00"))
    _seed_claimed_run(cloud_env, ["a", "b"], deadline_at=_iso_ago(400))
    fake_ecs.add("arn:task/a", scope_id="a")
    fake_ecs.add("arn:task/b", scope_id="b")
    checked = _exit_check_throttled_for(monkeypatch, "a")
    handled: list[str] = []
    settled: list = []
    real_handle_timeout = reconciler._handle_timeout

    def the_user_side_settles_before_the_recheck_of_b(run_id, scope_id, *a, **kw):
        handled.append(scope_id)
        if scope_id == "b":
            settled.append(settle.settle_run(reconciler._backend().settle_target, "run-1", clock=compose.now, dry_run=False))
        return real_handle_timeout(run_id, scope_id, *a, **kw)

    monkeypatch.setattr(reconciler, "_handle_timeout", the_user_side_settles_before_the_recheck_of_b)

    assert typed(lambda_exit(reconciler.handler, {"Records": [_stream_record("run-1#a")]}, None)) == typed(LambdaExit(
        {"ok": True, "runs": ["run-1"]}, [
            "reconciler: run run-1 advanced (not done)",
            "defensive-timeout: run=run-1 scope=a 已过截止时刻（job 的墙钟预算用尽）900 秒，超过余量 120 秒",
            "defensive-timeout: run=run-1 scope=a 没有处置完，接着检查别的 job：An error occurred "
            "(ProvisionedThroughputExceededException) when calling the GetItem operation: slow down",
            "defensive-timeout: run=run-1 scope=b 已过截止时刻（job 的墙钟预算用尽）900 秒，超过余量 120 秒",
            "reconciler: run run-1 推进之后读到它已结束或运行状态记录已不在，只停它仍在执行的 task",
            "sweep: run run-1：停掉仍在执行的 2 个 task"], [], []))

    assert handled == ["a", "b"], "前提：先处置 a（失败）、再处置 b，断言才照得出两条规则的叠加"
    assert checked == ["a"]
    [result] = settled
    assert result.outcome is settle.Outcome.SETTLED
    assert (fake_ecs.listed, fake_ecs.stopped) == (
        [{"cluster": "gherkai-cluster", "startedBy": "run-1", "desiredStatus": "RUNNING"}],
        [{"cluster": "gherkai-cluster", "task": f"arn:task/{sid}", "reason": "gherkai: the run has ended; stopping its remaining task"}
         for sid in ("a", "b")])
    aborted = {"status": "aborted", "claimed_at": "2026-11-08T10:00:00+00:00",
               "message": "这个 run 已超过允许运行的时间，job 没有结果（已记为已结束）"}
    assert typed(_state_item(cloud_env)) == typed({
        "run_id": "run-1", "item_type": "STATE", "detached": True, "worker_task_def_arns": [_WORKER_REV], "status": "aborted",
        "status_group": "aborted", "started_at": "t0", "claim_count": Decimal(2), "write_seq": Decimal(3),
        "jobs": {"a": aborted, "b": aborted}, "high_water_mark": Decimal(0), "ended_at": "2026-11-08T10:20:00+00:00",
        "message": "已超过允许运行的时间（已记为已结束）"})
    assert typed([_observed_exit_of(stop, sid) for stop, sid in zip(fake_ecs.stopped, ("a", "b"))]) == typed(
        [_exit_observed_without_timeout("a"), _exit_observed_without_timeout("b")])


def _run_task_of_job_a(run_id: str) -> dict:
    """起 run_id 的 job a 那一次 RunTask 的整份参数（ECS 替身记下的那一份）：部署注入的 cluster、子网与安全组，种子 run 记下的 worker
    镜像，job 输入的位置与 worker 的各项环境变量。"""
    return {"cluster": "gherkai-cluster", "taskDefinition": _WORKER_REV, "launchType": "FARGATE",
            "networkConfiguration": {"awsvpcConfiguration": {"subnets": ["subnet-1"], "securityGroups": ["sg-1"],
                                                             "assignPublicIp": "ENABLED"}},
            "overrides": {"containerOverrides": [{"name": "novaact-worker", "environment": [
                {"name": "JOB_S3_URI", "value": f"s3://gherkai-artifacts/reports/{run_id}/jobs-in/a.json"},
                {"name": "EVENTS_DDB_TABLE", "value": "gherkai-events"},
                {"name": "RUN_ID", "value": run_id},
                {"name": "SCOPE_ID", "value": "a"},
                {"name": "ARTIFACT_S3_BUCKET", "value": "gherkai-artifacts"},
                {"name": "ARTIFACT_S3_PREFIX", "value": f"reports/{run_id}/"},
                {"name": "NOVA_LOGS_DIR", "value": f"/tmp/gherkai-run/{run_id}/nova-trajectories"},
                {"name": "NOVA_ACT_TIMEOUT_S", "value": "120"},
                {"name": "AWS_REGION", "value": "us-east-1"}]}]},
            "count": 1, "startedBy": run_id}


def test_the_state_insert_starts_the_first_jobs_and_the_ending_write_only_sweeps(cloud_env, fake_ecs, monkeypatch):
    """kicker 按流记录的种类分派（ADR 0054 决策九第 1、2 条）：STATE 条目的新建过闸之后做首轮推进、认领并起首批 job；使 run 成为终态的
    那次写只过闸、清扫，不推进，也不写 runs 表（再写一次会再命中终态写的过滤、再次唤醒 kicker）。

    两次调用的出口都整份比对：新建那一次的日志是建好两次定时触发与推进三行，终态写那一次是已结束与清扫两行；标准错误与日志记录为空。
    新建之后读回的 STATE 整份比对（首轮推进里不受控的几项由输入固定），起 task 的请求与 ECS 上的列举、停止整份比对。终态写那一次停下的
    task 的 STOPPED 事件交给退出观察者，观察者那一次调用的出口整份比对：清扫的停止原因不算超时停止。"""
    import gherkai_core.reconcile as _cr

    _fix_the_inputs_of_a_first_advance(monkeypatch)
    store = _seed_run(cloud_env["runs"])
    assert typed(lambda_exit(reconciler.kicker_handler, {"Records": [_runs_stream_record("run-1")]}, None)) == typed(LambdaExit(
        {"ok": True, "runs": ["run-1"]}, [
            "kicker: run run-1 到允许运行的时间那一次的定时触发建好（2999-01-01T00:00:00+00:00）",
            "kicker: run run-1 允许运行的时间再过 5 分钟那一次的定时触发建好（2999-01-01T00:06:00+00:00）",
            "kicker: run run-1 advanced (not done)"], [], []))
    assert typed(_state_item(cloud_env)) == typed(_state_after_a_first_advance("run-1"))
    assert (fake_ecs.run_tasks, fake_ecs.listed) == ([_run_task_of_job_a("run-1")], [])

    _seed_finished_run_from(cloud_env, store)
    monkeypatch.setattr(_cr, "tick", lambda *a, **kw: pytest.fail("终态写那一条只清扫，不推进"))
    runs_before = _runs_items(cloud_env)
    assert typed(lambda_exit(reconciler.kicker_handler, {"Records": [_terminal_modify("run-1")]}, None)) == typed(LambdaExit(
        {"ok": True, "runs": ["run-1"]}, ["skip: run run-1 已结束，不再改写它的结果", "sweep: run run-1：停掉仍在执行的 1 个 task"], [], []))
    assert (fake_ecs.listed, fake_ecs.stopped) == (
        [{"cluster": "gherkai-cluster", "startedBy": "run-1", "desiredStatus": "RUNNING"}],
        [{"cluster": "gherkai-cluster", "task": "arn:task/started-1",
          "reason": "gherkai: the run has ended; stopping its remaining task"}])
    assert _runs_items(cloud_env) == runs_before
    assert typed([_observed_exit_of(stop) for stop in fake_ecs.stopped]) == typed([_exit_observed_without_timeout()])


def _seed_finished_run_from(cloud_env, store) -> None:
    """把 run-1 以处置的结束写结束（使 run 成为终态的那次写），起过的 task 仍在执行。"""
    from gherkai_core.run_status import RUN_ENDINGS

    assert store.end_run("run-1", RUN_ENDINGS["settle-past-deadline"], ended_at="2026-11-26T00:00:00+00:00") is True


def test_the_ending_write_of_a_run_read_as_still_open_does_not_advance(cloud_env, fake_ecs, monkeypatch, _advancer_calls):
    """使 run 成为终态的那次写之后运行态不再变（ADR 0054 决策五），读到仍未结束只会出自记录被改动：终态写那一支过了闸也不推进、不清扫，
    记一行日志。这一次调用的出口整份比对：返回值，日志恰为仍未结束那一行，标准错误与日志记录为空；handler 发出的调用整份比对：只有过闸
    的读 STATE、读头与取 jobs 对象（jobs 对象键里的随机段由输入固定），没有列举、停止与写。"""
    import gherkai_core.reconcile as _cr
    from gherkai_core.adapters.run_store import jobs_object

    monkeypatch.setattr(jobs_object, "_new_segment", lambda: _JOBS_SEGMENT)
    _seed_run(cloud_env["runs"])
    monkeypatch.setattr(_cr, "tick", lambda *a, **kw: pytest.fail("终态写那一条只清扫，不推进"))
    assert typed(lambda_exit(reconciler.kicker_handler, {"Records": [_terminal_modify("run-1")]}, None)) == typed(LambdaExit(
        {"ok": True, "runs": ["run-1"]}, ["kicker: run run-1 的终态写之后读到它仍未结束，这次不做别的"], [], []))
    assert typed(_calls(_advancer_calls)) == typed([_state_read(), _head_read(), _JOBS_OBJECT_READ])


def test_the_committing_advance_writes_the_report_before_it_sweeps(cloud_env, fake_ecs, monkeypatch):
    """推进步骤这一次写成了终态：先生成报告、再清扫（ADR 0054 决策九第 2 条③）。清扫列 task 的那一刻报告已在桶里。

    这一次调用的出口整份比对：返回值，日志恰为收尾与清扫两行，标准错误与日志记录为空。读回的 STATE 整份比对：exit=0 而没有 scope_done，
    job a 与 run 记 error，这一方的终态写使 run 成为终态；结束时刻与判定明细的标识由输入固定（组合根墙钟 10:10:00，`named_details.secrets`）。
    ECS 上的列举与停止整份比对。"""
    import types

    import boto3
    from gherkai_core import named_details
    from gherkai_core.adapters.event_log import DdbEventLog
    from gherkai_runtime import compose

    monkeypatch.setattr(compose, "now", lambda: _dt.datetime.fromisoformat("2026-11-08T10:10:00+00:00"))
    monkeypatch.setattr(named_details, "secrets", types.SimpleNamespace(token_hex=lambda nbytes: "d0d0" * (nbytes // 2)))
    store = _seed_run(cloud_env["runs"])
    assert store.try_claim_job("run-1", "a", claimed_at="2026-09-01T00:00:00+00:00") is True
    DdbEventLog(cloud_env["events_client"], _EVENTS_TABLE, "run-1", ["a"]).record_exit("a", 0)
    fake_ecs.add("arn:task/1")
    seen_report: list[bool] = []
    real_list = fake_ecs.list_tasks

    def list_tasks(**kw):
        listed = boto3.client("s3", region_name="us-east-1").list_objects_v2(
            Bucket=_BUCKET, Prefix="reports/run-1/index.html").get("Contents", [])
        seen_report.append(bool(listed))
        return real_list(**kw)

    fake_ecs.list_tasks = list_tasks

    assert typed(lambda_exit(reconciler.handler, {"Records": [_stream_record("run-1#a")]}, None)) == typed(LambdaExit(
        {"ok": True, "runs": ["run-1"]}, ["reconciler: run run-1 done + committed", "sweep: run run-1：停掉仍在执行的 1 个 task"], [], []))

    assert typed(_state_item(cloud_env)) == typed({
        "run_id": "run-1", "item_type": "STATE", "detached": True, "worker_task_def_arns": [_WORKER_REV], "status": "error",
        "status_group": "error", "started_at": "t0", "claim_count": Decimal(1), "write_seq": Decimal(2),
        "jobs": {"a": {"status": "error", "claimed_at": "2026-09-01T00:00:00+00:00", "result_id": "d0d0d0d0d0d0d0d0"}},
        "high_water_mark": Decimal(0), "ended_at": "2026-11-08T10:10:00+00:00"})
    assert seen_report == [True]
    assert (fake_ecs.listed, fake_ecs.stopped) == (
        [{"cluster": "gherkai-cluster", "startedBy": "run-1", "desiredStatus": "RUNNING"}],
        [{"cluster": "gherkai-cluster", "task": "arn:task/1", "reason": "gherkai: the run has ended; stopping its remaining task"}])


# 种子 run 的 job a 以退出码 0 退出、事件流里没有 scope_done 时，推进步骤存下的那一份判定明细（UTF-8 的 JSON 文本）
_ENGINE_ERROR_DETAILS_OF_JOB_A = (
    '{"job": {"scope_id": "a", "scope_name": "a", "engine": "novaact", "scenarios": [{"id": "a:1", "name": "s", "steps": '
    '[{"index": 0, "keyword": "Given", "text": "x"}]}], "assertion_votes": 1, "timeout_s": 300.0, "target": {"device": '
    '"desktop", "ui_kind": "web"}, "device_request": null}, "status": "error", "duration_ms": null, "total_tokens": null, '
    '"total_time_worked_s": null, "session_id": null, "error_type": "engine_error", '
    '"message": "worker 正常退出但没有报完这次运行的结果——按错误处理（详见 worker 日志）", "report_refs": [], "scenarios": []}').encode()


# 同一个种子 run 在 run 级仍在执行时收尾，生成的报告页（UTF-8 的 HTML）：总状态 error，墙钟是种子的开始时刻到组合根墙钟 10:10:00
# 的秒数，job a 一节带上判定明细里的错误种类与说明
_REPORT_PAGE_OF_THE_COMMITTED_RUN = (
    "<!doctype html>\n"
    '<html lang="zh"><head><meta charset="utf-8">\n'
    "<title>运行报告 run-1</title>\n"
    "<style>\n"
    "  body { font: 14px/1.5 -apple-system, system-ui, sans-serif; margin: 2rem; color: #1f2328; }\n"
    "  h1 { font-size: 1.2rem; }\n"
    "  h2 { font-size: 1rem; margin: 1.4rem 0 .5rem; }\n"
    "  .summary { padding: .6rem .9rem; border-left: 4px solid #9a6700; background: #f6f8fa; margin: 1rem 0; }\n"
    "  .status { font-weight: 700; color: #9a6700; text-transform: uppercase; }\n"
    "  .job { margin: .8rem 0; padding: .5rem .8rem; border: 1px solid #e1e4e8; border-radius: 6px; }\n"
    "  .jobhd b { text-transform: uppercase; font-size: .85em; }\n"
    "  .jobmeta { color: #57606a; font-size: .85em; margin: .2rem 0 .3rem 1.1rem; }\n"
    "  ul.scns, ul.steps { list-style: none; padding-left: 1.1rem; margin: .2rem 0; }\n"
    "  ul.steps { padding-left: 1.6rem; }\n"
    "  ul.scns li, ul.steps li { padding: .15rem 0; }\n"
    "  .scn { color: #1f2328; }\n"
    "  .stp { color: #57606a; }\n"
    "  .t { color: #8c959f; font-size: .85em; }\n"
    "  .votes { color: #0969da; font-size: .85em; }\n"
    "  .err { color: #cf222e; font-size: .85em; }\n"
    "  .note { color: #57606a; font-size: .85em; }\n"
    "  .taint { color: #9a6700; font-size: .85em; }\n"
    "  ul.refs { list-style: none; padding: 0; }\n"
    "  ul.refs li { padding: .35rem 0; border-bottom: 1px solid #eee; }\n"
    "  .dot { display: inline-block; width: .6rem; height: .6rem; border-radius: 50%; margin-right: .5rem; "
    "vertical-align: middle; }\n"
    "  .eng { color: #57606a; }\n"
    "  .kind { color: #8250df; font-size: .85em; }\n"
    "  code { background: #eff1f3; padding: .1rem .3rem; border-radius: 4px; }\n"
    "  .empty { color: #57606a; }\n"
    "  /* 判定明细树 ↔ 产物列表的双向关联：📎（树→产物）、↑（产物→树），点击平滑滚动 + 高亮落点 */\n"
    "  .clip, .uplink { text-decoration: none; font-size: .85em; }\n"
    "  .clip { color: #8250df; }\n"
    "  .uplink { color: #57606a; }\n"
    "  html { scroll-behavior: smooth; }\n"
    "  :target { background: #fff8c5; border-radius: 4px; box-shadow: 0 0 0 4px #fff8c5; }\n"
    "</style></head>\n"
    "<body>\n"
    "<h1>运行报告</h1>\n"
    '<div class="summary">\n'
    "  <div>run_id: <code>run-1</code></div>\n"
    '  <div>总状态: <span class="status">error</span> · 墙钟 5911800.0s · 成本 —</div>\n'
    "</div>\n"
    "<h2>判定明细（1 job）</h2>\n"
    '<div class="job" id="node-j0"><div class="jobhd"><span class="dot" style="background:#9a6700"></span><code>a</code> '
    '<b>error</b> <span class="err">engine_error: worker 正常退出但没有报完这次运行的结果——按错误处理（详见 worker 日志）</span>'
    '<div class="jobmeta">novaact · 墙钟 ?</div></div></div>\n'
    "<h2>报告产物（0）——引擎原生产物 + 每个 AI 步骤的证据</h2>\n"
    '<p class="empty">本次 run 无报告产物（纯确定性步骤既不产引擎报告、也不产 AI 步骤证据；判定明细见上）。</p>\n'
    "</body></html>\n"
).encode()


def test_finished_run_gate_keys_on_the_committed_run_status_only(cloud_env, monkeypatch):
    """对偶（防「闸恒真」的假绿）：闸只认**已提交的 run 级终态**——同一形态（events 只剩退出记录、S3 已有旧产物）
    但 run 级仍 running（提交点还没落）时照常推进到收尾，说明挡住的是「已提交」而不是「有终态 job」。

    这一次调用的出口整份比对：返回值，日志恰为收尾与清扫（没有列出 task）两行，标准错误与日志记录为空。读回的 STATE 整份比对：本 tick
    真实运行到终态写（exit=0 无 scope_done → error），结束时刻与新一份判定明细的标识由输入固定（组合根墙钟 10:10:00，
    `named_details.secrets`）。桶里的报告整份比对：预置的那份明细原样留着，新写出这一份明细与清单，报告页换成这一轮收尾生成的那一页。"""
    import types

    from gherkai_core import named_details
    from gherkai_runtime import compose

    monkeypatch.setattr(compose, "now", lambda: _dt.datetime.fromisoformat("2026-11-08T10:10:00+00:00"))
    monkeypatch.setattr(named_details, "secrets", types.SimpleNamespace(token_hex=lambda nbytes: "d0d0" * (nbytes // 2)))
    store, s3 = _seed_finished_run(cloud_env, status=Status.RUNNING)
    assert typed(lambda_exit(reconciler.handler, {"Records": [_stream_record("run-1#a")]}, None)) == typed(LambdaExit(
        {"ok": True, "runs": ["run-1"]}, ["reconciler: run run-1 done + committed", "sweep: run run-1：没有列出仍在执行的 task"], [], []))
    assert typed(_state_item(cloud_env)) == typed({
        "run_id": "run-1", "item_type": "STATE", "detached": True, "worker_task_def_arns": [_WORKER_REV], "status": "error",
        "status_group": "error", "started_at": "2026-09-01T00:00:00+00:00", "ended_at": "2026-11-08T10:10:00+00:00",
        "claim_count": Decimal(0), "write_seq": Decimal(1), "high_water_mark": Decimal(0),
        "jobs": {"a": {"status": "error", "claimed_at": "2026-09-01T00:00:00+00:00", "result_id": "d0d0d0d0d0d0d0d0"}}})
    assert typed(_report_bytes(s3)) == typed({
        "reports/run-1/index.html": _REPORT_PAGE_OF_THE_COMMITTED_RUN,
        f"reports/run-1/jobs/{_SEEDED_RESULT_ID}.json": b'{"status": "passed"}',
        "reports/run-1/jobs/d0d0d0d0d0d0d0d0.json": _ENGINE_ERROR_DETAILS_OF_JOB_A,
        "reports/run-1/manifest.json": b'{\n  "schema_version": 1,\n  "run_id": "run-1",\n  "created_at": "2026-11-08T10:10:00+00:00",\n'
                                       b'  "report_index": []\n}'})


# ---------- 终态写之后为生成报告而读记录，失败不许击穿已到终态的 run（ADR 0030 决定三 / 0034 收尾）----------

def test_handler_returns_normally_when_the_record_read_for_the_report_fails(cloud_env, monkeypatch):
    """报告从记录组装，为生成而读 RunState 的那一次在这一方的终态写**之后**——那次强一致读抛（DDB 限流 / 瞬时 5xx）不许冒泡：
    终态写之后的失败无人重试，且在云端会让 events Stream 本批重试耗尽后整批丢弃，同批其它 run 的事件随之丢失（ADR 0034
    「端到端流程」cloud 第 ④ 步）。断言 handler 正常返回；判定明细与终态已落；读不到记录就不生成报告。

    这一次调用的出口整份比对：返回值；日志恰为收尾与清扫（没有列出 task）两行；标准错误为空；日志记录恰为报告没有生成的那一条警告，
    带着那次读抛出的异常。读回的 STATE 整份比对（exit=0 无 scope_done → error），结束时刻与判定明细的标识由输入固定（组合根墙钟
    10:10:00，`named_details.secrets`）；桶里这个 run 的报告前缀下只有终态点名的那一份判定明细，没有报告页。
    """
    import types

    import boto3
    from gherkai_core import named_details
    from gherkai_core.run_status import CommitOutcome
    from gherkai_runtime import compose

    monkeypatch.setattr(compose, "now", lambda: _dt.datetime.fromisoformat("2026-11-08T10:10:00+00:00"))
    monkeypatch.setattr(named_details, "secrets", types.SimpleNamespace(token_hex=lambda nbytes: "d0d0" * (nbytes // 2)))
    # 让 run 一 tick 就 done：job 已 CAS 成 running、events 表已有它的退出记录 → 本 tick 推成终态 → 终态写
    store = DynamoDBRunStore(cloud_env["runs"], jobs_objects=_jobs_objects(), detached=True)
    job = Job(scope_id="a", scope_name="a", engine="novaact",
              scenarios=(Scenario(id="a:1", name="s", steps=(Step(0, "Given", "x"),)),), timeout_s=300.0)
    store.create_run(
        RunMeta(run_id="run-1", created_at="t0", jobs=(job,), worker_task_defs={"novaact": _WORKER_REV}, deadline_at="2999-01-01T00:00:00+00:00",
                worker_protocol_version=WORKER_PROTOCOL_VERSION),
        RunState(run_id="run-1", status=Status.RUNNING,
                 jobs={"a": JobState("a", Status.RUNNING, claimed_at="2026-09-01T00:00:00+00:00")},
                 started_at="2026-09-01T00:00:00+00:00"))
    from gherkai_core.adapters.event_log import DdbEventLog
    DdbEventLog(cloud_env["events_client"], _EVENTS_TABLE, "run-1", ["a"]).record_exit("a", 0)

    # 只让终态写**之后**的那次读抛（终态写之前的读是 tick 的正常输入，抛了就不是本用例要验的路径）
    real_load, real_commit = DynamoDBRunStore.load_run_state, DynamoDBRunStore.commit_job_states
    committed: list = []
    raised: list[str] = []

    def load(self, run_id):
        if committed:
            raised.append(run_id)
            raise RuntimeError("DDB 限流")
        return real_load(self, run_id)

    def commit_job_states(self, *a, **kw):
        out = real_commit(self, *a, **kw)
        committed.append(out)
        return out

    monkeypatch.setattr(DynamoDBRunStore, "load_run_state", load)
    monkeypatch.setattr(DynamoDBRunStore, "commit_job_states", commit_job_states)

    # 不抛 → Stream 本批不重试、不整批丢弃
    assert typed(lambda_exit(reconciler.handler, {"Records": [_stream_record("run-1#a")]}, None)) == typed(LambdaExit(
        {"ok": True, "runs": ["run-1"]}, ["reconciler: run run-1 done + committed", "sweep: run run-1：没有列出仍在执行的 task"], [],
        [Logged("WARNING", "这个 run 的报告没有生成：run=run-1", Raised(RuntimeError, "DDB 限流"))]))
    assert committed == [CommitOutcome.ENDED_RUN], "run 没有走到终态写，断言会空转"
    assert raised == ["run-1"]                          # 失败确实落在为生成报告而读的那一次上
    # 终态已落（exit=0 无 scope_done → error），终态点名的那一份判定明细在终态写之前已落，键只由标识构成
    assert typed(_state_item(cloud_env)) == typed({
        "run_id": "run-1", "item_type": "STATE", "detached": True, "worker_task_def_arns": [_WORKER_REV], "status": "error",
        "status_group": "error", "started_at": "2026-09-01T00:00:00+00:00", "ended_at": "2026-11-08T10:10:00+00:00",
        "claim_count": Decimal(0), "write_seq": Decimal(1), "high_water_mark": Decimal(0),
        "jobs": {"a": {"status": "error", "claimed_at": "2026-09-01T00:00:00+00:00", "result_id": "d0d0d0d0d0d0d0d0"}}})
    # 读不到记录就不生成报告
    assert typed(_report_bytes(boto3.client("s3", region_name="us-east-1"))) == typed(
        {"reports/run-1/jobs/d0d0d0d0d0d0d0d0.json": _ENGINE_ERROR_DETAILS_OF_JOB_A})


# ---------- 并发上限取 min(meta, 部署侧 cap)（ADR 0034 机制四）----------

def test_build_takes_meta_max_concurrency_under_cap(cloud_env):
    """definition 声明 ≤ cap → 按 definition 走（打通前云端后端静默忽略提交侧声明，是可用性缺陷）。"""
    _seed_run(cloud_env["runs"], detached=True, max_concurrency=2)  # cap=4（fixture env）
    assert _build("run-1")[4] == 2


def test_build_clamps_meta_max_concurrency_to_cap(cloud_env, monkeypatch):
    """definition 声明 > cap → 钳到 cap：task 计入部署方账单，部署侧保留总量控制权（cap 语义）。"""
    monkeypatch.setenv("MAX_CONCURRENCY", "2")
    _seed_run(cloud_env["runs"], detached=True, max_concurrency=9)
    assert _build("run-1")[4] == 2


def test_build_defaults_to_one_when_meta_missing(cloud_env):
    """meta 无此值（打通前落的旧 definition）→ 按 1，与打通前行为一致（不因 cap 变大把旧 run 提速）。"""
    _seed_run(cloud_env["runs"], detached=True, max_concurrency=None)
    assert _build("run-1")[4] == 1


def test_build_cap_defaults_to_one_when_env_absent(cloud_env, monkeypatch):
    """cap env 漏注（IaC 改坏/手工建的 Lambda）→ 缺省保守回 1，不在 code 里复制部署值。

    **meta 必须声明 >1** 才验得动这条：meta 无值时 min(1, cap) 恒 1，缺省是 1 还是 4 都绿（非判别性断言）；
    声明 9 时 min 完全由缺省决定——回 1 则 1、若哪天缺省又被写成部署值 4 则 4，断言才真兜住。
    """
    monkeypatch.delenv("MAX_CONCURRENCY", raising=False)
    _seed_run(cloud_env["runs"], detached=True, max_concurrency=9)
    assert _build("run-1")[4] == 1


@pytest.mark.parametrize("seed", ["detached", "not-detached", "absent"])
def test_exit_observer_records_every_exit_without_reading_the_runs_table(cloud_env, monkeypatch, seed, tmp_path):
    """退出观察者不读 runs 表、不按后台执行标记分流（ADR 0033 资源清单 10.、ADR 0034 端到端流程 cloud 1b）：凡带 run 与 scope 标识
    的 task 停止都写退出记录，run 带不带后台执行标记、runs 表里有没有这个 run 都一样。runs 表在调用前删掉，推进器才有的几项环境变量
    （runs 表名、桶、cluster 等）也删去，任何一次读 runs 表、或依赖这几项之一都会让这里失败。区域只能从 REGION 取到：区域类环境变量删掉，
    AWS 配置文件与 profile 也指向不存在的位置，执行测试的机器上的配置不能替它补上区域。"""
    if seed != "absent":
        _seed_run(cloud_env["runs"], detached=(seed == "detached"))
    cloud_env["runs"].delete()
    for key in ("RUNS_TABLE", "ARTIFACTS_BUCKET", "CLUSTER", "PREFIX", "SUBNETS", "SECURITY_GROUPS", "MAX_CONCURRENCY",
                "AWS_DEFAULT_REGION", "AWS_REGION", "AWS_PROFILE", "AWS_DEFAULT_PROFILE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "no-config"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "no-credentials"))
    # boto3 的缺省 session 在夹具建 moto 表时已经建立、读过当时的配置文件并缓存下来；不换成新的，上面改的配置文件位置对 handler
    # 不起作用，机器上配置文件里的区域仍会替它补上
    import boto3
    import botocore.client

    monkeypatch.setattr(boto3, "DEFAULT_SESSION", None)
    assert {k for k in os.environ if k in ("EVENTS_TABLE", "REGION")} == {"EVENTS_TABLE", "REGION"}
    real_call = botocore.client.BaseClient._make_api_call
    sent: list[tuple] = []

    def _make_api_call(self, operation_name, api_params):
        sent.append((self.meta.service_model.service_name, operation_name, api_params.get("TableName")))
        return real_call(self, operation_name, api_params)

    monkeypatch.setattr(botocore.client.BaseClient, "_make_api_call", _make_api_call)

    assert typed(lambda_exit(exit_observer.handler, {"detail": _stopped_detail("run-1", "a", 0)}, None)) == typed(LambdaExit(
        {"ok": True, "run_id": "run-1", "scope_id": "a", "exit_code": 0, "timed_out": False, "reason": None, "exited_at": None},
        ["exit_observer: task_exited run=run-1 scope=a exit=0 timed_out=False exited_at=None"], [], []))

    # 经低层 client 只发一次 events 表的 PutItem（执行角色只有这一项授权）
    assert sent == [("dynamodb", "PutItem", _EVENTS_TABLE)]
    # 存下的属性与经 Table 资源写时相同：N 型的键（退出记录保留的高位序号）与退出码
    assert typed(cloud_env["events"].scan()["Items"]) == typed(
        [{"pk": "run-1#a", "seq": Decimal(10 ** 18), "item_type": "exit", "exit_code": Decimal(0)}])


def test_reconciler_writes_timestamps_in_compose_clock_format(cloud_env, fake_ecs, monkeypatch):
    """推进器 Lambda 落库的时间戳格式是 `compose.now_iso`（三宿主一份时钟，ADR 0034「时钟也只一份」）。

    曾在本文件自带 `_now_iso`（`strftime` 的 `…Z`），与 submit 侧 `compose.now_iso`（`isoformat` 的 `+00:00`）
    并存 → 同一份 RunState 内 started_at 与 claimed_at 格式不同、`status --json` 机读消费者要兼容两种。

    组合根墙钟固定在带微秒的一刻（10:10:00.25），认领标记由 `ddb.secrets` 固定，ECS 是记录调用的替身。这一次调用的出口整份比对：返回值，
    日志恰为推进那一行，标准错误与日志记录为空。读回的 STATE 整份比对：认领时刻逐字是这一刻带微秒与 `+00:00` 的写法，退回 `…Z` 写法
    即失败。起 task 的请求整份比对。
    """
    import types

    from gherkai_core.adapters.run_store import ddb
    from gherkai_runtime import compose

    monkeypatch.setattr(compose, "now", lambda: _dt.datetime(2026, 11, 8, 10, 10, 0, 250000, tzinfo=_dt.timezone.utc))
    monkeypatch.setattr(ddb, "secrets", types.SimpleNamespace(token_hex=lambda nbytes: "c1a1" * (nbytes // 2)))
    _seed_run(cloud_env["runs"], detached=True)
    assert typed(lambda_exit(reconciler.handler, {"Records": [_stream_record("run-1#a")]}, None)) == typed(LambdaExit(
        {"ok": True, "runs": ["run-1"]}, ["reconciler: run run-1 advanced (not done)"], [], []))
    assert fake_ecs.run_tasks == [_run_task_of_job_a("run-1")]
    assert typed(_state_item(cloud_env)) == typed({
        **_state_after_a_first_advance("run-1"),
        "jobs": {"a": {"status": "running", "claimed_at": "2026-11-08T10:10:00.250000+00:00", "claim_token": "c1a1c1a1c1a1c1a1"}}})


# ---------- worker task-def revision：只来自 definition，缺即定义违约标 error（ADR 0038、0037 决策 7）----------
# 不变量「运行时只用 definition 里的显式 revision，永不用 family 取最新」的 handler 侧落点。**正负两面都验**：
# 正面验原样用 definition、不看 SSM 默认指针；反面验缺字段不回落默认指针而是标 error。
# 真 RunTask 吃这个 ARN 起得来要真账号，是 moto 之外的边界（ADR 0038「实测项」）。

def _seed_worker_ssm(*, version: str = "1.4.0", variant: str = "base", engine: str = "novaact",
                     revision_arn: str = "arn:compat-rev:1"):
    """把「后端版本戳 + 默认指针 + (引擎,variant) 的对应关系记录」落进 moto SSM（即 deploy 四步走完的稳态）。"""
    import json

    import boto3
    from gherkai_runtime import names

    ssm = boto3.client("ssm", region_name="us-east-1")
    ssm.put_parameter(Name=names.ssm_path("gherkai-", "version"), Value=version,
                      Type="String", Overwrite=True)
    ssm.put_parameter(Name=names.ssm_path("gherkai-", names.WORKER_DEFAULT_KEY), Value=variant,
                      Type="String", Overwrite=True)
    ssm.put_parameter(
        Name=names.ssm_path("gherkai-", names.worker_variant_key(engine, variant)),
        Value=json.dumps({"template_arn": "arn:tpl:1", "revision_arn": revision_arn,
                          "digest": "sha256:" + "a" * 64, "pushed_at": "2026-09-08T00:00:00Z"}),
        Type="String", Overwrite=True)
    return revision_arn


def test_build_uses_definition_worker_task_defs_verbatim(cloud_env):
    """definition 带 worker_task_defs → **原样用**，不看 SSM 默认指针（一个 run 内镜像固定）。

    SSM 里故意放一个**不同**的 revision：若实现悄悄走了兼容路径，断言会立刻抓到。
    """
    _seed_worker_ssm(revision_arn="arn:should-not-be-used:1")
    _seed_run(cloud_env["runs"], detached=True)
    engines = _build("run-1")[3]._resolver("novaact")
    assert engines._task_def == _WORKER_REV


def test_build_hands_the_deployed_fargate_config_to_the_worker_task(cloud_env, monkeypatch):
    """推进器是起 worker task 的唯一装配方（ADR 0016 决策 C）：IaC 注入的 cluster、events 表、桶、报告前缀、子网、安全组、
    assignPublicIp 与 region 经 `_build` 原样到达 RunTask 与 worker 的环境变量，job 对象落在 RunTask 指给 worker 的位置。

    经 launcher 起一次 job、看 RunTask 收到什么（ECS 换成记录调用的假 client，S3 用 moto）。子网给两个，顺带验逗号拆分；
    ASSIGN_PUBLIC_IP 与 REPORT_DIR 给出不同于缺省的值，漏读环境变量即红。"""
    import json

    import boto3

    class _RecordingEcs:
        def __init__(self) -> None:
            self.run_task_calls: list[dict] = []

        def run_task(self, **kw):
            self.run_task_calls.append(kw)
            return {"tasks": [{"taskArn": "arn:aws:ecs:us-east-1:000000000000:task/gherkai-cluster/t1"}], "failures": []}

    ecs = _RecordingEcs()
    ecs_regions: list = []
    real_client = boto3.client

    def _client(service, *a, **kw):
        if service == "ecs":
            ecs_regions.append(kw.get("region_name"))
            return ecs
        return real_client(service, *a, **kw)

    monkeypatch.setattr(boto3, "client", _client)
    monkeypatch.setenv("SUBNETS", "subnet-1,subnet-2")
    monkeypatch.setenv("ASSIGN_PUBLIC_IP", "DISABLED")
    monkeypatch.setenv("REPORT_DIR", "team/reports")
    _seed_run(cloud_env["runs"], detached=True)

    built = _build("run-1")
    meta, launcher = built[0], built[3]
    launcher.launch(meta.jobs[0], cutoff_at=_dt.datetime(2999, 1, 1, tzinfo=_dt.timezone.utc))

    assert ecs_regions == ["us-east-1"]
    (call,) = ecs.run_task_calls
    assert call["cluster"] == "gherkai-cluster"
    assert call["taskDefinition"] == _WORKER_REV
    assert call["networkConfiguration"] == {"awsvpcConfiguration": {
        "subnets": ["subnet-1", "subnet-2"], "securityGroups": ["sg-1"], "assignPublicIp": "DISABLED"}}
    (override,) = call["overrides"]["containerOverrides"]
    env = {e["name"]: e["value"] for e in override["environment"]}
    assert env["EVENTS_DDB_TABLE"] == _EVENTS_TABLE
    assert env["RUN_ID"] == "run-1" and env["SCOPE_ID"] == "a"
    assert env["AWS_REGION"] == "us-east-1"
    assert (env["ARTIFACT_S3_BUCKET"], env["ARTIFACT_S3_PREFIX"]) == (_BUCKET, "team/reports/run-1/")
    assert env["JOB_S3_URI"] == f"s3://{_BUCKET}/team/reports/run-1/jobs-in/a.json"
    # RunTask 指给 worker 的 job 对象确实写在那里（worker 只按这个地址读）
    body = real_client("s3", region_name="us-east-1").get_object(
        Bucket=_BUCKET, Key="team/reports/run-1/jobs-in/a.json")["Body"].read().decode("utf-8")
    assert json.loads(body)["scope"]["id"] == "a"


def test_build_reads_session_warmup_url_back_into_worker_env(cloud_env):
    """云端推进器从 definition 读回预热地址（ADR 0051 决策 13）：与额外请求头一起进 FargateEngine 的附加 env、经 RunTask overrides
    到容器——容器不继承任何宿主 env，漏接这一处 worker 就按 definition 完整性判 precheck_failed，而本机单测里没有别的东西能暴露它。"""
    import json as _json

    url = "https://t.ngrok-free.app/.well-known/gherkai-tunnel-auth?gherkai_tunnel_token=" + "a" * 32
    _seed_run(cloud_env["runs"], detached=True, extra_http_headers={"ngrok-skip-browser-warning": "1"}, session_warmup_url=url)
    env = _build("run-1")[3]._resolver("novaact")._extra_env
    assert env["GHERKAI_SESSION_WARMUP_URL"] == url
    assert _json.loads(env["GHERKAI_EXTRA_HTTP_HEADERS"]) == {"ngrok-skip-browser-warning": "1"}


def test_build_without_tunnel_injects_no_warmup_env(cloud_env):
    """对偶：不经隧道的 run 不出现预热地址与额外请求头两个键（worker 以「有请求头没预热地址」判 definition 不完整，所以两键必须同在同缺）。"""
    _seed_run(cloud_env["runs"], detached=True)
    env = _build("run-1")[3]._resolver("novaact")._extra_env
    assert "GHERKAI_SESSION_WARMUP_URL" not in env and "GHERKAI_EXTRA_HTTP_HEADERS" not in env


def _jobs_object_keys_of(run_id: str) -> list[str]:
    import boto3
    from gherkai_runtime import names

    listed = boto3.client("s3", region_name="us-east-1").list_objects_v2(
        Bucket=_BUCKET, Prefix=f"{names.DEFINITIONS_PREFIX}{run_id}/")
    return [o["Key"] for o in listed.get("Contents", [])]


def _claimed_in_the_seed(cloud_env, store) -> dict:
    """种子 run 的 job a 在闸之前已被认领（认领时刻 2026-09-01T00:00:00+00:00）：返回读回的 STATE 里 job a 的条目，认领标识是认领时随机
    生成的，取自这一份输入。"""
    assert store.try_claim_job("run-1", "a", claimed_at="2026-09-01T00:00:00+00:00") is True
    job_a = _state_item(cloud_env)["jobs"]["a"]
    assert set(job_a) == {"status", "claimed_at", "claim_token"}, job_a
    return job_a


def _ended_as_error_after_the_seed(reason: str, claimed: dict | None) -> tuple[dict, dict, int]:
    """种子 run（job a 待执行，或已认领为 claimed）被 error 变体结束之后读回的整份 STATE、条件写里的各 job 与它读到的写入序号：已认领的
    job a 保留认领时刻与认领标识，认领计数为 1，写入序号由 1 变 2。"""
    if claimed is None:
        return _ended_as_error(reason), {"a": {"status": "error", "message": reason}}, 0
    jobs = {"a": {**claimed, "status": "error", "message": reason}}
    return {**_ended_as_error(reason), "claim_count": Decimal(1), "write_seq": Decimal(2), "jobs": jobs}, jobs, 1


@pytest.mark.parametrize("claimed", [False, True], ids=["pending-job", "running-job"])
@pytest.mark.parametrize("entry", sorted(_GATE_ENTRIES))
def test_build_ends_the_run_with_the_error_ending_when_the_jobs_object_is_gone(cloud_env, fake_ecs, monkeypatch,
                                                                               _advancer_calls, entry, claimed):
    """提交记录的头还在、jobs 对象已被删去：推进 Lambda 取它得到「键不存在」，按运行定义不可用以结束写的 error 变体结束 run（ADR 0030
    决定六「jobs 对象取不到时」的后端一项）：未结束的 job 与 run 都记 error，说明是「提交记录不完整或形态不对」那一句；不推进、不生成
    报告；之后清扫（ADR 0054 决策九第 2 条③）。各入口相同。

    出口整份比对：返回值；日志恰是两行，拒绝那一行接原因与读端的诊断原文（点名取不到的那个地址），清扫那一行停掉一个 task；标准错误与日志
    记录为空。handler 发出的调用整份比对：读 STATE、读头、取一次 jobs 对象、重读 STATE、一次条件写、清扫，没有起 task、建定时触发与写
    报告或事件的调用。读回的 STATE 整份比对。jobs 对象键里的随机段属输入，取自种子之后列出的那个键。"""
    import boto3

    _fix_the_clock(monkeypatch)
    store = _seed_run(cloud_env["runs"], detached=True)
    job_a = _claimed_in_the_seed(cloud_env, store) if claimed else None
    [key] = _jobs_object_keys_of("run-1")
    boto3.client("s3", region_name="us-east-1").delete_object(Bucket=_BUCKET, Key=key)
    fake_ecs.add("arn:task/1")

    diagnosis = f"读取 run run-1 的提交记录里的 job 列表（s3://{_BUCKET}/{key}）失败：对象不存在"
    assert lambda_exit(_GATE_ENTRIES[entry]) == LambdaExit({"ok": True, "runs": ["run-1"]}, [
        _reject_line(_DEFINITION_REASON, diagnosis), "sweep: run run-1：停掉仍在执行的 1 个 task"], [], [])
    state, jobs, seen = _ended_as_error_after_the_seed(_DEFINITION_REASON, job_a)
    assert [(c.service, c.operation, c.params) for c in _advancer_calls] == _error_ending_calls(
        _DEFINITION_REASON, key, jobs=jobs, seen=seen)
    assert _state_item(cloud_env) == state
    listed = boto3.client("s3", region_name="us-east-1").list_objects_v2(Bucket=_BUCKET, Prefix="reports/run-1/")
    assert listed.get("Contents", []) == []


@pytest.mark.parametrize("case", ["access_denied", "no_such_bucket"])
def test_build_raises_other_jobs_object_errors_and_leaves_the_record(cloud_env, fake_ecs, monkeypatch, _advancer_calls, case):
    """取 jobs 对象得到「键不存在」之外的错误（拒绝访问、桶不存在）：原样抛出、本次调用失败，由之后的触发再读；运行态不改，不记
    error，不清扫。拒绝访问由替换后的 API 调用给出（替身上做不出缺权限的角色），桶不存在由头里改写的地址在替身上真实得到。

    经 reconciler.handler 收到 events 表流的一条记录进入。这一次调用的出口整份比对：返回值是这次调用失败的那个异常与整句；日志是这个 run
    没有处理完的那一行与一段回溯，日志按要素比（回溯各帧的行随安装位置与解释器版本而变，`_without_traceback_frames` 去掉它们之后与写出的
    各行相等）：读端的异常按确切类型与整句写在回溯末尾，起因是 S3 的那个错误；标准错误与日志记录为空。jobs 对象键里的随机段由输入固定。
    handler 发出的调用整份比对：读 STATE、读头与那一次取 jobs 对象（拒绝访问的那一次由替换的 `_make_api_call` 直接抛出，不经记录包装），
    没有写，也没有列举与停止 task。之后读回的 STATE 与种子相同。异常的失败种类与错误码不在这次调用的出口里，同样两种情形由 core 的
    `test_load_run_meta_marks_jobs_object_read_failures_with_their_kind` 核。"""
    import botocore.client
    from botocore.exceptions import ClientError

    from gherkai_core.adapters.run_store import jobs_object

    monkeypatch.setattr(jobs_object, "_new_segment", lambda: _JOBS_SEGMENT)
    _seed_run(cloud_env["runs"], detached=True)
    head = cloud_env["runs"].get_item(Key={"run_id": "run-1", "item_type": "META"}, ConsistentRead=True)["Item"]
    if case == "access_denied":
        real_call = botocore.client.BaseClient._make_api_call

        def _make_api_call(self, operation_name, api_params):
            if operation_name == "GetObject":
                raise ClientError({"Error": {"Code": "AccessDenied", "Message": "Access Denied"},
                                   "ResponseMetadata": {"HTTPStatusCode": 403}}, operation_name)
            return real_call(self, operation_name, api_params)

        monkeypatch.setattr(botocore.client.BaseClient, "_make_api_call", _make_api_call)
        bucket, what, read_jobs = _BUCKET, "被拒绝访问", []
        s3_error = "botocore.exceptions.ClientError: An error occurred (AccessDenied) when calling the GetObject operation: Access Denied"
    else:
        cloud_env["runs"].put_item(Item={**head, "jobs_ref": head["jobs_ref"].replace(_BUCKET, "no-such-bucket-gherkai-x", 1)})
        bucket = "no-such-bucket-gherkai-x"
        what = "An error occurred (NoSuchBucket) when calling the GetObject operation: The specified bucket does not exist"
        s3_error = f"botocore.errorfactory.NoSuchBucket: {what}"
        read_jobs = [("s3", "GetObject", {"Bucket": bucket, "Key": f"definitions/run-1/{_JOBS_SEGMENT}.json"})]

    got = lambda_exit(reconciler.handler, {"Records": [_stream_record("run-1#a")]}, None)

    logged_lines = [
        "reconciler: run run-1 这次没有处理完，这次调用最后会失败、稍后重试；同一批里别的 run 照常处理：",
        "Traceback (most recent call last):", s3_error, "",
        "The above exception was the direct cause of the following exception:", "",
        "Traceback (most recent call last):",
        f"gherkai_core.adapters.run_store.jobs_object.JobsObjectUnreadable: 读取 run run-1 的提交记录里的 job 列表"
        f"（s3://{bucket}/definitions/run-1/{_JOBS_SEGMENT}.json）失败：{what}", ""]
    assert typed(got) == typed(LambdaExit(
        Raised(reconciler._RunsNotDone, "reconciler: 1 个 run 这次没有处理完，稍后重试：run-1"), _log_with_tracebacks(logged_lines),
        [], []))
    assert typed(_calls(_advancer_calls)) == typed([_state_read(), _head_read(), *read_jobs])
    if case == "no_such_bucket":
        # 头里的地址指向部署之外的桶，那一次读按输入就落在授权清单之外；handler 发出的调用已在上一句整份比对，收尾时不再按清单报它
        _advancer_calls.clear()
    assert (fake_ecs.listed, fake_ecs.stopped) == ([], [])
    assert typed(_state_item(cloud_env)) == typed(_SEEDED_STATE)


@pytest.mark.parametrize("claimed", [False, True], ids=["pending-job", "running-job"])
@pytest.mark.parametrize("entry", sorted(_GATE_ENTRIES))
def test_build_ends_the_run_with_the_error_ending_when_definition_lacks_worker_task_defs(cloud_env, fake_ecs, monkeypatch,
                                                                                         _advancer_calls, entry, claimed):
    """云端 definition 缺 worker_task_defs 是定义违约（ADR 0037 决策 7 不留兼容分支）：不按默认指针解析、不推进，以结束写的 error 变体
    结束 run（ADR 0031 决定三「结束写」小节「运行定义不可用、或 run 由别的格式写出时」条）：没有启动的与执行中的 job 都记 error，run 级
    与 job 级说明都是同一句原因；这一写不生成报告，之后清扫。各入口相同。参数存储里另放一个默认指针与它的对应关系记录，按默认指针解析
    就会读到它们。

    出口整份比对，按值连同类型（`typed`）：返回值；日志恰是两行，拒绝那一行接「提交记录没有记下 worker 镜像」那一句、没有诊断，清扫那一行停掉一个 task；标准错误
    与日志记录为空。handler 发出的调用整份比对：读 STATE、读头、取一次 jobs 对象、重读 STATE、一次条件写、清扫，没有对参数存储的读，
    没有起 task、建定时触发与写报告的调用。读回的 STATE 整份比对（种子 run 没有记下 worker 镜像，STATE 里也就没有它的 revision 列表）。"""
    import boto3

    reason = "提交记录没有记下 worker 镜像，后端不再执行它。"
    _fix_the_clock(monkeypatch)
    _seed_worker_ssm(variant="login", revision_arn="arn:must-not-be-used:9")
    store = _seed_run(cloud_env["runs"], detached=True, worker_task_defs=None)
    job_a = _claimed_in_the_seed(cloud_env, store) if claimed else None
    [key] = _jobs_object_keys_of("run-1")
    fake_ecs.add("arn:task/1")

    assert typed(lambda_exit(_GATE_ENTRIES[entry])) == typed(LambdaExit({"ok": True, "runs": ["run-1"]}, [
        _reject_line(reason), "sweep: run run-1：停掉仍在执行的 1 个 task"], [], []))
    state, jobs, seen = _ended_as_error_after_the_seed(reason, job_a)
    assert typed([(c.service, c.operation, c.params) for c in _advancer_calls]) == typed(
        _error_ending_calls(reason, key, jobs=jobs, seen=seen))
    assert typed(_state_item(cloud_env)) == typed({k: v for k, v in state.items() if k != "worker_task_def_arns"})
    listed = boto3.client("s3", region_name="us-east-1").list_objects_v2(Bucket=_BUCKET, Prefix="reports/run-1/")
    assert listed.get("Contents", []) == []  # 不存明细、不生成报告


def test_kicker_uses_definition_worker_task_defs(cloud_env, fake_ecs, monkeypatch):
    """kicker 与 reconciler 共用闸与装配 → 同一条解析（不在 kicker 侧另起一套）：STATE 条目的新建过闸之后首轮推进，起 task 用运行定义里
    的那个 revision；参数存储里另放一个默认指针与它的对应关系记录，按默认指针解析就会用到它们。

    这一次调用的出口整份比对：返回值；日志是建好两次定时触发与推进三行；标准错误与日志记录为空。起 task 的请求整份比对（ECS 是记录调用
    的替身）：任务定义是运行定义里的显式 revision。读回的 STATE 整份比对：真 tick 运行到认领，首轮推进里不受控的几项由输入固定。"""
    _fix_the_inputs_of_a_first_advance(monkeypatch)
    _seed_worker_ssm(revision_arn="arn:should-not-be-used:1")
    _seed_run(cloud_env["runs"], detached=True)
    assert typed(lambda_exit(reconciler.kicker_handler, {"Records": [_runs_stream_record("run-1")]}, None)) == typed(LambdaExit(
        {"ok": True, "runs": ["run-1"]}, [
            "kicker: run run-1 到允许运行的时间那一次的定时触发建好（2999-01-01T00:00:00+00:00）",
            "kicker: run run-1 允许运行的时间再过 5 分钟那一次的定时触发建好（2999-01-01T00:06:00+00:00）",
            "kicker: run run-1 advanced (not done)"], [], []))
    assert fake_ecs.run_tasks == [_run_task_of_job_a("run-1")]
    assert typed(_state_item(cloud_env)) == typed(_state_after_a_first_advance("run-1"))  # 真 tick 运行到认领


def test_run_ids_scope_id_containing_hash_is_split_from_the_left():
    """scope_id 是 @scope 的用户文本、可含 #；run_id 由 compose 生成不含 # → 必须从左切，否则该 run 的整条
    events Stream 会被抽成错的 run_id、reconciler 静默 no-op（主推进链断）。# 之后的整段都是 scope：推进之后按它找事件流截断的 job，
    切错了就停不到它。"""
    records = [_stream_record("20260909T000000Z-a3f9c1#checkout#step-2"), _stream_record("20260909T000000Z-a3f9c1#a")]
    assert reconciler._written_scopes_from_stream(records) == {"20260909T000000Z-a3f9c1": frozenset({"checkout#step-2", "a"})}


def test_handle_timeout_leaves_a_stopping_task_to_the_observer(timeout_built, tmp_path, monkeypatch):
    """task 正在停止（desiredStatus=STOPPED、lastStatus 未到 STOPPED）→ 不在 RUNNING 列表里，但**不是**无踪：不动、
    不直写，等观察者的真退出记录（ADR 0034「job timeout」节）。曾按 RUNNING 列表判「无踪」直写 timed_out，与几秒后
    到达的真退出记录同键互覆——恰在预算点运行结束的 passed job 可被终判成 timeout。"""
    monkeypatch.setenv("CLUSTER", "test-cluster")
    ecs = _FakeEcs(tasks=[{"arn": "arn:task/1", "lastStatus": "DEPROVISIONING", "desiredStatus": "STOPPED"}])
    built = timeout_built(tmp_path)
    r = reconciler._handle_timeout("run-1", "a", built, ecs_client=ecs)
    assert r == "noop-stopping" and ecs.stopped == []
    assert built[1].has_exit("a") is False  # 没直写


def test_handle_timeout_converges_from_describe_when_task_already_stopped(timeout_built, tmp_path, monkeypatch):
    """task 已 STOPPED 却无退出记录（STOPPED 事件丢投）→ 用与观察者同一提取函数从 DescribeTasks 落**真**退出记录
    （exit 0、非 timed_out、带 task 的执行停止时刻），不臆造 timeout；迟到的观察者写同内容同键、幂等。"""
    monkeypatch.setenv("CLUSTER", "test-cluster")
    stopped_at = _dt.datetime(2026, 11, 8, 10, 4, 59, tzinfo=_dt.timezone.utc)
    ecs = _FakeEcs(tasks=[{"arn": "arn:task/1", "lastStatus": "STOPPED", "desiredStatus": "STOPPED",
                           "exitCode": 0, "stoppedReason": "Essential container in task exited",
                           "executionStoppedAt": stopped_at}])
    built = timeout_built(tmp_path)
    r = reconciler._handle_timeout("run-1", "a", built, ecs_client=ecs)
    assert r == "converged-from-describe" and ecs.stopped == []
    exits = {x.scope_id: x.exited for x in built[1].records() if x.kind == "exit"}
    assert exits["a"].exit_code == 0 and exits["a"].timed_out is False and exits["a"].reason is None
    assert exits["a"].exited_at == stopped_at


def test_handle_timeout_converges_from_describe_keeps_timeout_attribution_of_own_stop(timeout_built, tmp_path, monkeypatch):
    """上一轮已 StopTask（stoppedReason 带哨兵）、事件丢投、本轮再扫到它已 STOPPED → 落记录仍归因 timeout。"""
    monkeypatch.setenv("CLUSTER", "test-cluster")
    ecs = _FakeEcs(tasks=[{"arn": "arn:task/1", "lastStatus": "STOPPED", "desiredStatus": "STOPPED",
                           "exitCode": 143, "stoppedReason": f"{reconciler.TIMEOUT_STOP_SENTINEL}: scope exceeded 300s budget"}])
    built = timeout_built(tmp_path)
    assert reconciler._handle_timeout("run-1", "a", built, ecs_client=ecs) == "converged-from-describe"
    exits = {x.scope_id: x.exited for x in built[1].records() if x.kind == "exit"}
    assert exits["a"].exit_code == 143 and exits["a"].timed_out is True


def test_exit_from_task_is_shared_by_observer_and_timeout_handler():
    """同一 task 对象 → 观察者 _extract 与 exit_from_task 给出同一 (exit_code, timed_out, reason, exited_at)——同键幂等的前提。
    容器没能开始运行的 task 没有执行停止时刻，退出时刻取 ECS 记下 task 已停止的时刻。"""
    detail = _stopped_detail("run-1", "a", 0)
    detail["containers"] = [{"name": "novaact-worker"}]
    detail["stopCode"] = "TaskFailedToStart"
    detail["stoppedReason"] = "CannotPullContainerError: not found"
    detail["stoppedAt"] = "2026-11-08T10:05:03.100Z"
    _r, _s, ec, to, reason, at = exit_observer._extract(detail)
    assert (ec, to, reason, at) == reconciler.exit_from_task(detail)
    assert reason == "TaskFailedToStart: CannotPullContainerError: not found"
    assert at == _ECS_STOPPED


# ---------- 退出时刻（ADR 0054 决策二后台推进条「截止时刻与说明」、实测项 10 到 12）----------
# 退出记录带 task 的执行停止时刻，是否已过截止时刻由投影判断。同一个时刻在两种来源里形态不同：STOPPED 事件的 detail 里是 ISO 串，
# DescribeTasks 的应答经 botocore 解析之后是带本机时区的 datetime（ECS 的 JSON 协议里传的是纪元秒）。下面几条的 job 在 10:00:00 被
# 认领、预算 300 秒，截止时刻是 10:05:00。

_EXEC_STOPPED = _dt.datetime(2026, 11, 8, 10, 5, 1, 473000, tzinfo=_dt.timezone.utc)  # 容器实际停下的时刻
_ECS_STOPPED = _dt.datetime(2026, 11, 8, 10, 5, 3, 100000, tzinfo=_dt.timezone.utc)  # ECS 记下 task 已停止的时刻


def _iso_z(t: _dt.datetime) -> str:
    """STOPPED 事件 detail 里时刻的写法：UTC、毫秒、以 Z 结尾。"""
    return t.astimezone(_dt.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _detail_with_times(exit_code, *, execution_stopped=_EXEC_STOPPED, stopped=_ECS_STOPPED):
    detail = _stopped_detail("run-1", "a", exit_code)
    if execution_stopped is not None:
        detail["executionStoppedAt"] = _iso_z(execution_stopped)
    if stopped is not None:
        detail["stoppedAt"] = _iso_z(stopped)
    return detail


def _described(detail: dict) -> dict:
    """同一个 task 经 DescribeTasks 取回的形态：把 detail 按 ECS 的 JSON 协议编码（时刻写成纪元秒），再交给 botocore 的应答解析器。"""
    import json

    import botocore.session
    from botocore import parsers

    task = dict(detail)
    for key in ("executionStoppedAt", "stoppedAt"):
        if key in task:
            task[key] = _dt.datetime.fromisoformat(task[key]).timestamp()
    model = botocore.session.get_session().get_service_model("ecs")
    parsed = parsers.create_parser(model.metadata["protocol"]).parse(
        {"status_code": 200, "headers": {}, "body": json.dumps({"tasks": [task]}).encode()},
        model.operation_model("DescribeTasks").output_shape)
    return parsed["tasks"][0]


def test_exit_from_task_reads_one_exit_time_from_the_event_and_from_describe_tasks():
    """实测项 10 的本地一半：同一个已停止的 task，从 STOPPED 事件与从 DescribeTasks 取到同一个退出时刻（执行停止时刻），写进记录的
    ISO 串也相同。不带时区的 datetime（SDK 返回的对象）按 UTC；没有执行停止时刻时取 ECS 记下停止的时刻；都没有或读不出时不带退出时刻。"""
    from gherkai_core.serialize import instant_to_iso

    detail = _detail_with_times(3)
    described = _described(detail)
    assert isinstance(described["executionStoppedAt"], _dt.datetime)  # 查询形态确实是 datetime，不是串
    from_event, from_query = reconciler.exit_from_task(detail), reconciler.exit_from_task(described)
    assert from_event == from_query == (3, False, None, _EXEC_STOPPED)
    assert instant_to_iso(from_event[3]) == instant_to_iso(from_query[3]) == "2026-11-08T10:05:01.473000+00:00"
    naive = dict(described, executionStoppedAt=_EXEC_STOPPED.replace(tzinfo=None))
    assert reconciler.exit_from_task(naive)[3] == _EXEC_STOPPED
    assert reconciler.exit_from_task(_detail_with_times(3, execution_stopped=None))[3] == _ECS_STOPPED
    assert reconciler.exit_from_task(dict(detail, executionStoppedAt="不是时刻"))[3] == _ECS_STOPPED
    assert reconciler.exit_from_task(_detail_with_times(3, execution_stopped=None, stopped=None))[3] is None


def test_exit_from_task_skips_a_time_string_without_a_time_zone():
    """时刻串与记录里的时刻经同一处严格解析（`serialize.instant_from_iso`）：不带时区的串当作这个字段没有值，按次序取下一个字段，
    不补成 UTC（串里没写时区，补哪个时区都是猜）。两个字段都只有不带时区的串时不带退出时刻。"""
    naive_exec = _EXEC_STOPPED.replace(tzinfo=None).isoformat()  # "2026-11-08T10:05:01.473000"
    detail = dict(_detail_with_times(3), executionStoppedAt=naive_exec)
    assert reconciler.exit_from_task(detail)[3] == _ECS_STOPPED
    both_naive = dict(detail, stoppedAt=_ECS_STOPPED.replace(tzinfo=None).isoformat())
    assert reconciler.exit_from_task(both_naive)[3] is None


def _claimed_detached_run(cloud_env):
    """moto 上的后台 run：job a 已在 10:00:00 被认领。"""
    store = _seed_run(cloud_env["runs"], detached=True)
    assert store.try_claim_job("run-1", "a", claimed_at=_CLAIMED) is True
    return store


def _exit_item(cloud_env) -> dict:
    from gherkai_core.adapters.fargate_engine import EXIT_SK, events_pk

    return cloud_env["events"].get_item(Key={"pk": events_pk("run-1", "a"), "seq": EXIT_SK})["Item"]


def test_late_observer_rewrites_the_exit_record_from_describe_tasks_unchanged(cloud_env, fake_ecs, monkeypatch):
    """实测项 10 的本地一半（moto）：STOPPED 事件迟到时，超时处置先从 DescribeTasks 的 task 对象写下退出记录（读回整份与逐项写出的
    字面量相等），观察者随后从事件写同一条记录，写入前后内容相同（含退出时刻）。

    超时处置经 kicker_handler 收到 {run_id, timeout_scope: a} 进入，组合根墙钟与等待由 `_Clock` 固定在 10:06:00（已过截止时刻 10:05:00）。
    kicker 这一次调用的出口整份比对：返回值；日志依次是按取到的 task 状态写下退出记录、推进收尾与清扫（没有列出 task）；标准错误与日志
    记录为空。ECS 上的列举与停止整份比对：定位时列运行中与已停止的各一次，清扫再列一次运行中的，没有停止。观察者这一次调用的出口整份
    比对：返回值带上退出码、超时标志与退出时刻，日志恰为一行，标准错误与日志记录为空。"""
    import types

    from gherkai_runtime import compose

    _claimed_detached_run(cloud_env)
    detail = _detail_with_times(3)
    described = _described(detail)
    fake_ecs.add(detail["taskArn"], desired="STOPPED", last="STOPPED", exitCode=3,
                 executionStoppedAt=described["executionStoppedAt"], stoppedAt=described["stoppedAt"])
    clock = _Clock("2026-11-08T10:06:00+00:00")
    monkeypatch.setattr(compose, "now", clock.now)
    monkeypatch.setattr(reconciler, "time", types.SimpleNamespace(sleep=clock.sleep))
    assert typed(lambda_exit(reconciler.kicker_handler, {"run_id": "run-1", "timeout_scope": "a"}, None)) == typed(LambdaExit(
        {"ok": True, "runs": ["run-1"]}, [
            f"timeout-converge: run=run-1 scope=a task={detail['taskArn']} 已停止，按这一遍取到的 task 状态写下退出记录（exit=3，超时停止：否）",
            "kicker: run run-1 done + committed", "sweep: run run-1：没有列出仍在执行的 task"], [], []))
    assert (fake_ecs.listed, fake_ecs.stopped, clock.slept) == (
        [{"cluster": "gherkai-cluster", "startedBy": "run-1", "desiredStatus": status} for status in ("RUNNING", "STOPPED", "RUNNING")],
        [], [])
    from_describe = _exit_item(cloud_env)
    assert from_describe == {"pk": "run-1#a", "seq": 10 ** 18, "item_type": "exit", "exit_code": 3,
                             "exited_at": "2026-11-08T10:05:01.473000+00:00"}
    assert typed(lambda_exit(exit_observer.handler, {"detail": detail}, None)) == typed(LambdaExit(
        {"ok": True, "run_id": "run-1", "scope_id": "a", "exit_code": 3, "timed_out": False, "reason": None,
         "exited_at": "2026-11-08T10:05:01.473000+00:00"},
        ["exit_observer: task_exited run=run-1 scope=a exit=3 timed_out=False exited_at=2026-11-08T10:05:01.473000+00:00"], [], []))
    assert _exit_item(cloud_env) == from_describe


_OBSERVED_AT = "2026-11-08T10:05:01.473000+00:00"


@pytest.mark.parametrize("detail, returned, printed, stored", [
    pytest.param({**_detail_with_times(137),
                  "stoppedReason": "gherkai-job-timeout: run deadline 2026-11-08T10:05:00+00:00 reached"},
                 {"exit_code": 137, "timed_out": True, "reason": None, "exited_at": _OBSERVED_AT},
                 f"exit=137 timed_out=True exited_at={_OBSERVED_AT}",
                 {"exit_code": 137, "timed_out": True, "exited_at": _OBSERVED_AT}, id="timed-out"),
    pytest.param({**_detail_with_times(137), "containers": [{"name": "novaact-worker"}], "stopCode": "TaskFailedToStart",
                  "stoppedReason": "CannotPullContainerError: not found"},
                 {"exit_code": 255, "timed_out": False, "reason": "TaskFailedToStart: CannotPullContainerError: not found",
                  "exited_at": _OBSERVED_AT},
                 f"exit=255 timed_out=False exited_at={_OBSERVED_AT} reason='TaskFailedToStart: CannotPullContainerError: not found'",
                 {"exit_code": 255, "reason": "TaskFailedToStart: CannotPullContainerError: not found", "exited_at": _OBSERVED_AT},
                 id="no-exit-code"),
    pytest.param(_detail_with_times(3, execution_stopped=None, stopped=None),
                 {"exit_code": 3, "timed_out": False, "reason": None, "exited_at": None},
                 "exit=3 timed_out=False exited_at=None", {"exit_code": 3}, id="no-exit-time"),
])
def test_the_exit_observer_writes_the_whole_exit_record(cloud_env, detail, returned, printed, stored):
    """退出观察者写下的退出记录读回整份（ADR 0037 决策 7「机械护栏（暂不做）」的前提；退出记录归 run 记录格式版本管）：handler 的整份
    出口（返回值、打印的一行、日志）与退出键上的条目的全部属性，都与逐项写出的字面量相等。超时停止的 task 带退出码、超时标志与执行
    停止时刻；没有退出码的 task 记平台哨兵 255 与归因串，不带超时标志；事件里没有停止时刻的 task 不带退出时刻。"""
    assert (lambda_exit(exit_observer.handler, {"detail": detail}, None), _exit_item(cloud_env)) == (
        LambdaExit({"ok": True, "run_id": "run-1", "scope_id": "a", **returned},
                   [f"exit_observer: task_exited run=run-1 scope=a {printed}"], [], []),
        {"pk": "run-1#a", "seq": 10 ** 18, "item_type": "exit", **stored})


_JUDGED_TIMEOUT = ("error", "timeout", "job 超时（预算 300s，已中止）")
_JUDGED_ENGINE_ERROR = ("error", "engine_error", "worker 非正常退出（退出码 3；事件流里没有失败原因——详见 worker 日志）")


@pytest.mark.parametrize("execution_stopped, stopped, stopped_reason, expected, exited_at", [
    ("2026-11-08T10:05:01.000Z", _iso_z(_ECS_STOPPED), None, _JUDGED_TIMEOUT, "2026-11-08T10:05:01+00:00"),
    ("2026-11-08T10:04:59.000Z", _iso_z(_ECS_STOPPED), None, _JUDGED_ENGINE_ERROR, "2026-11-08T10:04:59+00:00"),
    # 执行停止时刻是不带时区的串：当作没有值，取 ECS 记下停止的时刻 10:05:01，晚于截止时刻，判为超时；把它补成 UTC 的
    # 10:04:59 会早于截止时刻、按退出码判成 engine_error
    ("2026-11-08T10:04:59", "2026-11-08T10:05:01Z", None, _JUDGED_TIMEOUT, "2026-11-08T10:05:01+00:00"),
    # 有人在截止时刻之前从产品之外停止 task，停止原因的句中提到超时哨兵：不算超时停止，按退出码归因
    ("2026-11-08T10:04:59.000Z", _iso_z(_ECS_STOPPED), f"manual stop by a maintainer; this is not a {reconciler.TIMEOUT_STOP_SENTINEL}",
     _JUDGED_ENGINE_ERROR, "2026-11-08T10:04:59+00:00"),
], ids=["after-the-cutoff", "before-the-cutoff", "naive-execution-time-falls-back-to-stopped-at",
        "sentinel-in-the-middle-of-a-manual-stop-reason"])
def test_task_exiting_on_its_own_is_judged_by_its_exit_time_through_the_real_tick(cloud_env, monkeypatch, execution_stopped, stopped,
                                                                                  stopped_reason, expected, exited_at):
    """实测项 11 的本地一半（moto，真实的观察者与推进 Lambda）：task 在截止时刻之后、停止请求发出之前自己以 3 退出，STOPPED 事件里
    没有超时哨兵，观察者只记退出码与执行停止时刻；投影按退出时刻晚于截止时刻判为超时，说明是预算那一句，与前台同一情形相同。
    在截止时刻之前这样退出时按退出码归因。执行停止时刻读不出（不带时区）时按 ECS 记下停止的时刻判断。停止原因只在句中提到超时哨兵时
    不是超时停止（归因只认开头，ADR 0034「job timeout」节「`timed_out`」条），截止时刻之前的退出照样按退出码归因。

    两次调用的出口都整份比对：观察者返回退出码 3、不判超时、带退出时刻，日志一行；推进收尾、清扫时没有列出 task。读回的 STATE 与终态
    点名的那一份判定明细整份比对；结束时刻与明细的标识由输入固定（组合根墙钟 10:10:00，`named_details.secrets`）。"""
    import time
    import types

    import boto3
    from gherkai_core import named_details
    from gherkai_core.adapters.fargate_engine import events_pk
    from gherkai_runtime import compose

    monkeypatch.setattr(compose, "now", lambda: _dt.datetime.fromisoformat("2026-11-08T10:10:00+00:00"))
    monkeypatch.setattr(named_details, "secrets", types.SimpleNamespace(token_hex=lambda nbytes: "d0d0" * (nbytes // 2)))
    _claimed_detached_run(cloud_env)
    cloud_env["events"].put_item(Item={"pk": events_pk("run-1", "a"), "seq": 1,
                                       "body": '{"type":"scope_started","scopeId":"a","sessionId":"s"}',
                                       "expires_at": int(time.time()) + 7 * 24 * 3600})
    detail = dict(_stopped_detail("run-1", "a", 3), executionStoppedAt=execution_stopped, stoppedAt=stopped)
    if stopped_reason is not None:
        detail["stoppedReason"] = stopped_reason
    # 观察者不判超时
    assert typed(lambda_exit(exit_observer.handler, {"detail": detail}, None)) == typed(LambdaExit(
        {"ok": True, "run_id": "run-1", "scope_id": "a", "exit_code": 3, "timed_out": False, "reason": None, "exited_at": exited_at},
        [f"exit_observer: task_exited run=run-1 scope=a exit=3 timed_out=False exited_at={exited_at}"], [], []))
    # 观察者那次写带来的推进
    assert typed(lambda_exit(reconciler.handler, {"Records": [_exit_stream_record("run-1", "a")]}, None)) == typed(LambdaExit(
        {"ok": True, "runs": ["run-1"]}, ["reconciler: run run-1 done + committed", "sweep: run run-1：没有列出仍在执行的 task"], [], []))

    status, error_type, message = expected
    assert typed(_state_item(cloud_env)) == typed({
        "run_id": "run-1", "item_type": "STATE", "detached": True, "worker_task_def_arns": [_WORKER_REV], "status": status,
        "status_group": status, "started_at": "t0", "claim_count": Decimal(1), "write_seq": Decimal(3), "high_water_mark": Decimal(1),
        "jobs": {"a": {"status": status, "session_id": "s", "claimed_at": _CLAIMED, "result_id": "d0d0d0d0d0d0d0d0"}},
        "ended_at": "2026-11-08T10:10:00+00:00"})
    # 读终态点名的那一份（键只由标识构成）
    s3 = boto3.client("s3", region_name="us-east-1")
    body = s3.get_object(Bucket=_BUCKET, Key="reports/run-1/jobs/d0d0d0d0d0d0d0d0.json")["Body"].read()
    assert json_doc(body.decode("utf-8"), end="") == {
        "job": {"scope_id": "a", "scope_name": "a", "engine": "novaact",
                "scenarios": [{"id": "a:1", "name": "s", "steps": [{"index": 0, "keyword": "Given", "text": "x"}]}],
                "assertion_votes": 1, "timeout_s": 300.0, "target": {"device": "desktop", "ui_kind": "web"}, "device_request": None},
        "status": status, "duration_ms": None, "total_tokens": None, "total_time_worked_s": None, "session_id": "s",
        "error_type": error_type, "message": message, "report_refs": [], "scenarios": []}


def test_timeout_handling_keeps_an_exit_record_written_while_it_lists_tasks(cloud_env, fake_ecs, monkeypatch):
    """实测项 12（moto）：超时处置点查过「还没有退出记录」之后、补写之前，观察者写下了真实的退出记录（这里在列 task
    期间写下，两个列表里都已找不到这个 task）。补写是条件写、不成立，留下的是真实的那一条，处置按退出记录已在返回。

    超时处置经 kicker_handler 收到 {run_id, timeout_scope: a} 进入，组合根墙钟与等待由 `_Clock` 固定在 10:06:00（已过截止时刻 10:05:00）。
    观察者在 kicker 列 task 的那一刻执行：这一次执行在 kicker 那一次调用之中、两者在同一个进程里，取不到它单独的两条流，所以经 `outcome`
    调用它的 handler、只取返回值（抛出时是 `Raised`），它打印的那一行与日志记录落在 kicker 这次调用的出口里，在那里整份比对。kicker
    这一次调用的出口整份比对：返回值；日志依次是观察者那一行、超时处置找不到 task 而按刚写下的退出记录收尾、推进收尾与清扫（没有列出
    task）；标准错误与日志记录为空。ECS 上的列举与停止整份比对：定位时列运行中与已停止的各一次，清扫再列一次运行中的，没有停止。观察者
    的返回值整份比对，带上退出码与执行停止时刻。读回的事件记录整份比对：只有那一条真实的退出记录。"""
    import types

    from gherkai_core.adapters.event_log import DdbEventLog
    from gherkai_core.project import EventRecord, TaskExited
    from gherkai_runtime import compose

    _claimed_detached_run(cloud_env)
    detail = _detail_with_times(3)
    observed: list = []
    real_list = fake_ecs.list_tasks

    def list_tasks(**kw):
        if not observed:
            observed.append(outcome(exit_observer.handler, {"detail": detail}, None))
        return real_list(**kw)

    fake_ecs.list_tasks = list_tasks
    clock = _Clock("2026-11-08T10:06:00+00:00")
    monkeypatch.setattr(compose, "now", clock.now)
    monkeypatch.setattr(reconciler, "time", types.SimpleNamespace(sleep=clock.sleep))
    assert typed(lambda_exit(reconciler.kicker_handler, {"run_id": "run-1", "timeout_scope": "a"}, None)) == typed(LambdaExit(
        {"ok": True, "runs": ["run-1"]}, [
            "exit_observer: task_exited run=run-1 scope=a exit=3 timed_out=False exited_at=2026-11-08T10:05:01.473000+00:00",
            "timeout-noop: run=run-1 scope=a 找不到这个 job 的 task，但它的退出记录刚刚写下，按那条记录收尾",
            "kicker: run run-1 done + committed", "sweep: run run-1：没有列出仍在执行的 task"], [], []))
    assert (fake_ecs.listed, fake_ecs.stopped, clock.slept) == (
        [{"cluster": "gherkai-cluster", "startedBy": "run-1", "desiredStatus": status} for status in ("RUNNING", "STOPPED", "RUNNING")],
        [], [])
    assert typed(observed) == typed([
        {"ok": True, "run_id": "run-1", "scope_id": "a", "exit_code": 3, "timed_out": False, "reason": None,
         "exited_at": "2026-11-08T10:05:01.473000+00:00"}])
    assert typed(DdbEventLog(cloud_env["events_client"], _EVENTS_TABLE, "run-1", ["a"]).records()) == typed([EventRecord(
        scope_id="a", kind="exit", seq=None, event=None, emit_ts=None, reason=None,
        exited=TaskExited(scope_id="a", exit_code=3, timed_out=False, reason=None, exited_at=_EXEC_STOPPED, truncation=None))])


# ---------- run 的两次定时触发（ADR 0054 决策九第 1 条）：建立、期限那一次、期限加 300 秒那一次（moto 上执行真 handler）----------
# 闸不放行的那几种情形在两次触发里的处理，由上面「各入口」那几组用例一并核（`_GATE_ENTRIES`）。

class _RecordingScheduler:
    """包住 moto 的 Scheduler 客户端：记下每次 create_schedule 的参数；`fail` 里点名的触发名第一次建时抛给定的错误（模拟建不成），
    之后照常交给 moto（重试时建成，或同名已存在得到 ConflictException）。"""

    def __init__(self, real):
        self._real = real
        self.exceptions = real.exceptions
        self.calls: list[dict] = []
        self.fail: dict[str, Exception] = {}

    def create_schedule(self, **kw):
        self.calls.append(kw)
        exc = self.fail.pop(kw["Name"], None)
        if exc is not None:
            raise exc
        return self._real.create_schedule(**kw)


@pytest.fixture
def recorded_schedules(cloud_env, monkeypatch):
    """把组合根里两族共用的建立换成包住 moto 客户端的记录器（group、目标与执行角色同 cloud_env 的 env），其余句柄照旧。"""
    import dataclasses

    rec = _RecordingScheduler(cloud_env["scheduler"])
    real = reconciler._backend
    monkeypatch.setattr(reconciler, "_backend", lambda: dataclasses.replace(real(), schedules=reconciler.OneTimeSchedules(
        rec, kicker_arn=_KICKER_ARN, role_arn=_SCHEDULER_ROLE_ARN, group_name=_SCHEDULE_GROUP)))
    return rec


def _iso_ago(seconds: float) -> str:
    """真实墙钟的 seconds 秒之前，记录里的写法。经 kicker 入口执行的用例按真实墙钟判断，期限按它定。"""
    from gherkai_core.serialize import instant_to_iso
    from gherkai_runtime import compose

    return instant_to_iso(compose.now() - _dt.timedelta(seconds=seconds))


_OVERDUE = {"run_id": "run-1", "run_timer": "overdue"}
_DEADLINE = {"run_id": "run-1", "run_timer": "deadline"}
# 期限那一次的用例里 run 的期限：早于认领时刻（`_CLAIMED`，10:00:00）加预算（300 秒），各 job 的截止时刻以它封顶；期限加 300 秒是 10:07:00
_RUN_DEADLINE = "2026-11-08T10:02:00+00:00"


def _seed_claimed_run(cloud_env, claimed, *, pending=(), deadline_at=_RUN_DEADLINE) -> DynamoDBRunStore:
    """建一个 run，claimed 里的 job 在 `_CLAIMED` 被认领（执行中），pending 里的还没有启动。"""
    store = _seed_run(cloud_env["runs"], deadline_at=deadline_at, scopes=tuple(claimed) + tuple(pending))
    for sid in claimed:
        assert store.try_claim_job("run-1", sid, claimed_at=_CLAIMED) is True
    return store


# ---- 建立：kicker 收到 STATE 条目的新建 ----

def _one_time_schedule(name: str, at: str, payload: str) -> dict:
    """一次性定时触发的一次建立的整份参数：建在专用 group 里，表达式 at() 带秒，FlexibleTimeWindow OFF，触发之后自动删除，目标是 kicker
    加执行角色，不传 RetryPolicy；载荷是 payload 这段 JSON 文本。"""
    return {"Name": name, "GroupName": "gherkai-schedules", "ScheduleExpression": f"at({at})", "FlexibleTimeWindow": {"Mode": "OFF"},
            "ActionAfterCompletion": "DELETE",
            "Target": {"Arn": "arn:aws:lambda:us-east-1:000000000000:function:gherkai-kicker",
                       "RoleArn": "arn:aws:iam::000000000000:role/gherkai-timeout-scheduler", "Input": payload}}


# run-1 的两次 run 级定时触发与 job a 的到点触发的名字（不带 prefix，由 run 标识与种类或 scope 定出）
_RUN_1_DEADLINE_TIMER = "run-timer-2a13ddb9f0e875008081"
_RUN_1_OVERDUE_TIMER = "run-timer-d11933bc328577d7b1c6"
_RUN_1_JOB_A_TIMER = "job-timeout-0dcffb9460ee32068c07"


def test_the_state_insert_arms_both_run_timers_then_starts_the_first_jobs(cloud_env, fake_ecs, recorded_schedules,
                                                                          monkeypatch):
    """kicker 收到 STATE 条目的新建：过闸之后各自建两次 run 级定时触发，然后做首轮推进（ADR 0054 决策九第 1 条，ADR 0033 资源清单 15.）。
    两次都建在专用 group 里、名字不带 prefix，表达式 at() 带秒、FlexibleTimeWindow OFF、触发之后自动删除，目标是 kicker 加执行角色，
    RetryPolicy 不传；载荷 `{run_id, run_timer}`；期限那一次截去小数秒，期限加 300 秒那一次取之后的第一个整分钟。先建、后推进：首轮推进
    开始时两次都已建好。

    这一次调用的出口整份比对：返回值；日志是建好两次定时触发（写出各自的时刻）与推进三行；标准错误与日志记录为空。建立的请求整份比对：
    两次 run 级定时触发之后是首轮推进认领 a 时建的到点触发。读回的 STATE 与起 task 的请求整份比对，首轮推进里不受控的几项由输入固定。"""
    import gherkai_core.reconcile as _cr

    _fix_the_inputs_of_a_first_advance(monkeypatch)
    _seed_run(cloud_env["runs"], deadline_at="2999-01-01T10:00:07.800000+00:00")
    armed_when_advancing: list[list[dict]] = []
    real_tick = _cr.tick
    monkeypatch.setattr(_cr, "tick", lambda *a, **kw: armed_when_advancing.append(
        list(recorded_schedules.calls)) or real_tick(*a, **kw))

    assert typed(lambda_exit(reconciler.kicker_handler, {"Records": [_runs_stream_record("run-1")]}, None)) == typed(LambdaExit(
        {"ok": True, "runs": ["run-1"]}, [
            "kicker: run run-1 到允许运行的时间那一次的定时触发建好（2999-01-01T10:00:07+00:00）",
            "kicker: run run-1 允许运行的时间再过 5 分钟那一次的定时触发建好（2999-01-01T10:06:00+00:00）",
            "kicker: run run-1 advanced (not done)"], [], []))

    run_timers = [_one_time_schedule(_RUN_1_DEADLINE_TIMER, "2999-01-01T10:00:07", '{"run_id": "run-1", "run_timer": "deadline"}'),
                  _one_time_schedule(_RUN_1_OVERDUE_TIMER, "2999-01-01T10:06:00", '{"run_id": "run-1", "run_timer": "overdue"}')]
    assert armed_when_advancing == [run_timers]
    assert recorded_schedules.calls == [
        *run_timers, _one_time_schedule(_RUN_1_JOB_A_TIMER, "2026-11-08T10:15:00", '{"run_id": "run-1", "timeout_scope": "a"}')]
    for name in (_RUN_1_DEADLINE_TIMER, _RUN_1_OVERDUE_TIMER):
        cloud_env["scheduler"].get_schedule(GroupName=_SCHEDULE_GROUP, Name=name)  # 真建在 group 里，不在即抛
    assert typed(_state_item(cloud_env)) == typed(_state_after_a_first_advance("run-1"))
    assert fake_ecs.run_tasks == [_run_task_of_job_a("run-1")]


def test_a_claim_stopped_by_its_own_first_write_still_starts_the_task_and_arms_its_timer(cloud_env, fake_ecs,
                                                                                       recorded_schedules, monkeypatch):
    """kicker 收到 STATE 条目的新建，首轮推进认领 a：认领的条件写第一次已写成，SDK 重发（与响应没有回来时的重试相同）被它挡下。认领按
    成功处理（ADR 0034 机制三「run 级状态只进不退」条④的「代价」一项）：照常起了 task、建了这个 job 的到点触发，认领计数为 1。

    这一次调用的出口整份比对：返回值；日志是建好两次定时触发与推进三行；标准错误与日志记录为空。起 task 的请求、建立定时触发的请求
    与读回的 STATE 整份比对，首轮推进里不受控的几项由输入固定。"""
    import json

    _fix_the_inputs_of_a_first_advance(monkeypatch)
    _seed_run(cloud_env["runs"])
    attempts: list = []
    real = reconciler._backend

    def backend():
        built = real()
        client = built.run_store._table.meta.client

        def resend_once(response=None, attempts_so_far=None, request_dict=None, **kw):
            body = json.loads(request_dict["body"])
            if response is None or body.get("ExpressionAttributeNames", {}).get("#cc") != "claim_count":
                return None
            http, parsed = response
            attempts.append((http.status_code, parsed.get("Error", {}).get("Code")))
            return 0 if len(attempts) == 1 and http.status_code == 200 else None  # 第一次已写成：立即重发

        client.meta.events.register_first("needs-retry.dynamodb.UpdateItem", resend_once)
        return built

    monkeypatch.setattr(reconciler, "_backend", backend)

    assert typed(lambda_exit(reconciler.kicker_handler, {"Records": [_runs_stream_record("run-1")]}, None)) == typed(LambdaExit(
        {"ok": True, "runs": ["run-1"]}, [
            "kicker: run run-1 到允许运行的时间那一次的定时触发建好（2999-01-01T00:00:00+00:00）",
            "kicker: run run-1 允许运行的时间再过 5 分钟那一次的定时触发建好（2999-01-01T00:06:00+00:00）",
            "kicker: run run-1 advanced (not done)"], [], []))

    assert attempts == [(200, None), (400, "ConditionalCheckFailedException")]
    assert fake_ecs.run_tasks == [_run_task_of_job_a("run-1")]
    assert recorded_schedules.calls == [
        _one_time_schedule(_RUN_1_DEADLINE_TIMER, "2999-01-01T00:00:00", '{"run_id": "run-1", "run_timer": "deadline"}'),
        _one_time_schedule(_RUN_1_OVERDUE_TIMER, "2999-01-01T00:06:00", '{"run_id": "run-1", "run_timer": "overdue"}'),
        _one_time_schedule(_RUN_1_JOB_A_TIMER, "2026-11-08T10:15:00", '{"run_id": "run-1", "timeout_scope": "a"}')]
    assert typed(_state_item(cloud_env)) == typed(_state_after_a_first_advance("run-1"))  # 认领计数为 1


def test_the_run_timers_are_armed_before_assembling_so_a_broken_launch_config_still_gets_the_run_ended(
        cloud_env, fake_ecs, recorded_schedules, monkeypatch):
    """先建、后装配与推进（ADR 0054 决策九第 1 条「次序与失败」）：推进 Lambda 起 task 用的配置坏了（这里缺子网），首轮推进在装配处失败、
    这条记录失败，两次 run 级触发此前已建进 group。期限加 300 秒那一次之后照常结束这个 run（它不装配起 task 用的部分）：没有启动的 job
    记 skipped，run 记 aborted。次序颠倒时装配先抛错、两次都没建，这个 run 再没有按计划到来的触发去结束它。

    kicker 这一次调用的出口整份比对：返回值是这次调用失败的那个异常与整句，失败的 run 只有 run-1；日志是建好两次定时触发、没有处理完与
    一段回溯（缺的那项配置），日志按要素比（回溯各帧的行随安装位置与解释器版本而变，`_without_traceback_frames` 去掉它们之后与写出的各行相等）；
    标准错误与日志记录为空。建立的请求整份比对，只有两次 run 级定时触发；读回的 STATE 在两次调用之后各整份比对一次。期限加 300 秒那一次
    经 kicker_handler 收到 {run_id, run_timer: overdue} 进入，组合根墙钟与等待由 `_Clock` 固定在它按计划到达的时刻；这一次调用的出口
    同样整份比对。"""
    import types

    from gherkai_runtime import compose

    monkeypatch.delenv("SUBNETS")
    _seed_run(cloud_env["runs"], deadline_at="2999-01-01T00:00:00+00:00")

    got = lambda_exit(reconciler.kicker_handler, {"Records": [_runs_stream_record("run-1")]}, None)

    logged_lines = ["kicker: run run-1 到允许运行的时间那一次的定时触发建好（2999-01-01T00:00:00+00:00）",
                    "kicker: run run-1 允许运行的时间再过 5 分钟那一次的定时触发建好（2999-01-01T00:06:00+00:00）",
                    "kicker: run run-1 这次没有处理完，这次调用最后会失败、稍后重试；同一批里别的 run 照常处理：",
                    "Traceback (most recent call last):", "KeyError: 'SUBNETS'", ""]
    assert (typed(got), got.value.error.failed) == (typed(LambdaExit(
        Raised(reconciler._RunsNotDone, "kicker: 1 个 run 这次没有处理完，稍后重试：run-1"),
        _log_with_tracebacks(logged_lines),
        [], [])), ["run-1"])
    assert recorded_schedules.calls == [
        _one_time_schedule(_RUN_1_DEADLINE_TIMER, "2999-01-01T00:00:00", '{"run_id": "run-1", "run_timer": "deadline"}'),
        _one_time_schedule(_RUN_1_OVERDUE_TIMER, "2999-01-01T00:06:00", '{"run_id": "run-1", "run_timer": "overdue"}')]
    for name in (_RUN_1_DEADLINE_TIMER, _RUN_1_OVERDUE_TIMER):
        cloud_env["scheduler"].get_schedule(GroupName=_SCHEDULE_GROUP, Name=name)  # 真建在 group 里，不在即抛
    assert typed(_state_item(cloud_env)) == typed(_SEEDED_STATE)
    assert fake_ecs.run_tasks == []

    clock = _Clock("2999-01-01T00:06:01+00:00")  # 期限加 300 秒那一次按计划到达
    monkeypatch.setattr(compose, "now", clock.now)
    monkeypatch.setattr(reconciler, "time", types.SimpleNamespace(sleep=clock.sleep))
    assert typed(lambda_exit(reconciler.kicker_handler, _OVERDUE, None)) == typed(LambdaExit({"ok": True, "runs": ["run-1"]}, [
        "overdue: run run-1 已超过允许运行的时间再过 5 分钟仍未结束，后端把它记为已结束；报告已生成",
        "sweep: run run-1：没有列出仍在执行的 task"], [], []))
    assert typed(_state_item(cloud_env)) == typed({
        **_SEEDED_STATE, "status": "aborted", "status_group": "aborted", "write_seq": Decimal(1),
        "jobs": {"a": {"status": "skipped", "message": "这个 run 已超过允许运行的时间，job 没有启动（已记为已结束）"}},
        "ended_at": "2999-01-01T00:06:01+00:00", "message": "已超过允许运行的时间（已记为已结束）"})
    assert clock.slept == []


@pytest.mark.parametrize("ago, timer_lines, armed", [
    (30, ["kicker: run run-1 到允许运行的时间那一次的时刻 2026-11-08T10:09:30+00:00 已过，不建这次定时触发",
          "kicker: run run-1 允许运行的时间再过 5 分钟那一次的定时触发建好（2026-11-08T10:15:00+00:00）"],
     [_one_time_schedule(_RUN_1_OVERDUE_TIMER, "2026-11-08T10:15:00", '{"run_id": "run-1", "run_timer": "overdue"}')]),
    (1000, ["kicker: run run-1 到允许运行的时间那一次的时刻 2026-11-08T09:53:20+00:00 已过，不建这次定时触发",
            "kicker: run run-1 允许运行的时间再过 5 分钟那一次的时刻 2026-11-08T09:59:00+00:00 已过，不建这次定时触发"], []),
], ids=["deadline-passed", "both-passed"])
def test_a_state_insert_after_the_deadline_arms_only_the_timers_still_ahead(cloud_env, fake_ecs, recorded_schedules, monkeypatch,
                                                                           ago, timer_lines, armed):
    """时刻不晚于建立之前那次墙钟读数的那一次不建（ADR 0054 决策九第 1 条「时刻」）：期限已过时只建期限加 300 秒那一次，两者都已过时
    一个都不建，不算建不成。这时同一次调用里的首轮推进已过停止认领的时刻、不认领，以到期的结束写结束这个 run。

    组合根墙钟固定在 10:10:00，期限在它之前 ago 秒。这一次调用的出口整份比对：返回值；日志先是两次定时触发各自已过不建或建好，再是收尾
    与清扫（没有列出 task）；标准错误与日志记录为空。建立的请求与读回的 STATE 整份比对。"""
    _fix_the_inputs_of_a_first_advance(monkeypatch)
    _seed_run(cloud_env["runs"], deadline_at=_iso_ago(ago))
    assert typed(lambda_exit(reconciler.kicker_handler, {"Records": [_runs_stream_record("run-1")]}, None)) == typed(LambdaExit(
        {"ok": True, "runs": ["run-1"]},
        [*timer_lines, "kicker: run run-1 done + committed", "sweep: run run-1：没有列出仍在执行的 task"], [], []))
    assert recorded_schedules.calls == armed
    assert typed(_state_item(cloud_env)) == typed({
        **_SEEDED_STATE, "status": "aborted", "status_group": "aborted", "write_seq": Decimal(1), "high_water_mark": Decimal(0),
        "jobs": {"a": {"status": "skipped", "message": "这个 run 已超过允许运行的时间，job 没有启动"}},
        "ended_at": "2026-11-08T10:10:00+00:00", "message": "已超过允许运行的时间"})
    assert fake_ecs.run_tasks == []


def test_a_run_timer_that_cannot_be_armed_does_not_hold_up_the_first_advance_and_fails_its_record(
        cloud_env, fake_ecs, recorded_schedules, monkeypatch):
    """建不成不挡首轮推进，推进之后记为这条记录的失败、由流重试，同批别的记录照常（ADR 0054 决策九第 1 条「次序与失败」、第 2 条「失败与批
    的隔离」）。重试时名字相同，已建的那一次得到「已存在」视为已建，没建成的这一次建成；推进幂等，已认领的 job 不再认领。

    两次调用的出口都整份比对。第一次：返回值是这次调用失败的那个异常与整句，失败的 run 只有 run-1；日志先是 run-1 建好一次、另一次没有
    建成而首轮推进照常做、推进，再是没有处理完与一段回溯，最后是 run-2 建好两次与推进，日志按要素比（回溯各帧的行随安装位置与解释器版本
    而变，`_without_traceback_frames` 去掉它们之后与写出的各行相等）；标准错误与日志记录为空。第二次：照常返回，日志是一次已建过、一次建好与推进。
    每次的建立请求、起 task 的请求与读回的两个 STATE 整份比对，首轮推进里不受控的几项由输入固定。"""
    from botocore.exceptions import ClientError

    _fix_the_inputs_of_a_first_advance(monkeypatch)
    _seed_run(cloud_env["runs"], run_id="run-1")
    _seed_run(cloud_env["runs"], run_id="run-2")
    recorded_schedules.fail[_RUN_1_OVERDUE_TIMER] = ClientError(
        {"Error": {"Code": "ThrottlingException", "Message": "slow down"}}, "CreateSchedule")
    run_1_timers = [
        _one_time_schedule(_RUN_1_DEADLINE_TIMER, "2999-01-01T00:00:00", '{"run_id": "run-1", "run_timer": "deadline"}'),
        _one_time_schedule(_RUN_1_OVERDUE_TIMER, "2999-01-01T00:06:00", '{"run_id": "run-1", "run_timer": "overdue"}')]

    got = lambda_exit(reconciler.kicker_handler, {"Records": [_runs_stream_record("run-1"), _runs_stream_record("run-2")]}, None)

    logged_lines = [
        "kicker: run run-1 到允许运行的时间那一次的定时触发建好（2999-01-01T00:00:00+00:00）",
        "kicker: run run-1 允许运行的时间再过 5 分钟那一次的定时触发没有建成，首轮推进照常做，这条记录最后会失败、稍后重试：An error "
        "occurred (ThrottlingException) when calling the CreateSchedule operation: slow down",
        "kicker: run run-1 advanced (not done)",
        "kicker: run run-1 这次没有处理完，这次调用最后会失败、稍后重试；同一批里别的 run 照常处理：",
        "Traceback (most recent call last):",
        "reconciler._RunTimersNotArmed: run run-1 有 1 次定时触发没有建成：允许运行的时间再过 5 分钟那一次", "",
        "kicker: run run-2 到允许运行的时间那一次的定时触发建好（2999-01-01T00:00:00+00:00）",
        "kicker: run run-2 允许运行的时间再过 5 分钟那一次的定时触发建好（2999-01-01T00:06:00+00:00）",
        "kicker: run run-2 advanced (not done)"]
    assert (typed(got), got.value.error.failed) == (typed(LambdaExit(
        Raised(reconciler._RunsNotDone, "kicker: 1 个 run 这次没有处理完，稍后重试：run-1"),
        _log_with_tracebacks(logged_lines),
        [], [])), ["run-1"])
    # 首轮推进照常认领、起 task
    states = [cloud_env["runs"].get_item(Key={"run_id": rid, "item_type": "STATE"}, ConsistentRead=True)["Item"]
              for rid in ("run-1", "run-2")]
    assert typed(states) == typed([_state_after_a_first_advance("run-1"), _state_after_a_first_advance("run-2")])
    assert fake_ecs.run_tasks == [_run_task_of_job_a("run-1"), _run_task_of_job_a("run-2")]
    assert recorded_schedules.calls == [
        *run_1_timers,
        _one_time_schedule(_RUN_1_JOB_A_TIMER, "2026-11-08T10:15:00", '{"run_id": "run-1", "timeout_scope": "a"}'),
        _one_time_schedule("run-timer-a115f7cc7a92f928892a", "2999-01-01T00:00:00", '{"run_id": "run-2", "run_timer": "deadline"}'),
        _one_time_schedule("run-timer-0cceba513c70a90acc93", "2999-01-01T00:06:00", '{"run_id": "run-2", "run_timer": "overdue"}'),
        _one_time_schedule("job-timeout-3432db18fa9aa855e8eb", "2026-11-08T10:15:00", '{"run_id": "run-2", "timeout_scope": "a"}')]

    recorded_schedules.calls.clear()
    assert typed(lambda_exit(reconciler.kicker_handler, {"Records": [_runs_stream_record("run-1")]}, None)) == typed(LambdaExit(
        {"ok": True, "runs": ["run-1"]}, [
            "kicker: run run-1 到允许运行的时间那一次的定时触发已建过（2999-01-01T00:00:00+00:00）",
            "kicker: run run-1 允许运行的时间再过 5 分钟那一次的定时触发建好（2999-01-01T00:06:00+00:00）",
            "kicker: run run-1 advanced (not done)"], [], []))
    assert recorded_schedules.calls == run_1_timers
    for name in (_RUN_1_DEADLINE_TIMER, _RUN_1_OVERDUE_TIMER):
        cloud_env["scheduler"].get_schedule(GroupName=_SCHEDULE_GROUP, Name=name)  # 真建在 group 里，不在即抛
    assert typed(_state_item(cloud_env)) == typed(_state_after_a_first_advance("run-1"))
    assert fake_ecs.run_tasks == [_run_task_of_job_a("run-1"), _run_task_of_job_a("run-2")]


@pytest.mark.parametrize("missing", ["KICKER_ARN", "SCHEDULER_ROLE_ARN"])
def test_without_the_injected_target_or_role_the_run_timers_count_as_not_armed(cloud_env, fake_ecs, monkeypatch, missing):
    """推进 Lambda 的环境里缺建定时触发所需的配置（目标函数与执行角色，由部署注入）时按建不成处理（ADR 0054 决策九第 1 条「次序与失败」）：
    首轮推进照常，这条记录记为失败；日志说出缺的是什么配置与怎么办。

    这一次调用的出口整份比对：返回值是这次调用失败的那个异常与整句，失败的 run 只有 run-1；日志是两次定时触发各自没有建成（说出缺的配置
    与怎么办）、推进、没有处理完与一段回溯，日志按要素比（回溯各帧的行随安装位置与解释器版本而变，`_without_traceback_frames` 去掉它们之后与写出的
    各行相等）；标准错误为空；日志记录恰为 job a 没有超时看护的那一条警告。读回的 STATE 与起 task 的请求整份比对，首轮推进里不受控的几项
    由输入固定。"""
    monkeypatch.delenv(missing)
    _fix_the_inputs_of_a_first_advance(monkeypatch)
    _seed_run(cloud_env["runs"])

    got = lambda_exit(reconciler.kicker_handler, {"Records": [_runs_stream_record("run-1")]}, None)

    not_armed = "首轮推进照常做，这条记录最后会失败、稍后重试：推进 Lambda 的环境里没有建定时触发所需的目标函数与执行角色（应由部署注入），重新部署后端即可补上"
    logged_lines = [f"kicker: run run-1 到允许运行的时间那一次的定时触发没有建成，{not_armed}",
                    f"kicker: run run-1 允许运行的时间再过 5 分钟那一次的定时触发没有建成，{not_armed}",
                    "kicker: run run-1 advanced (not done)",
                    "kicker: run run-1 这次没有处理完，这次调用最后会失败、稍后重试；同一批里别的 run 照常处理：",
                    "Traceback (most recent call last):",
                    "reconciler._RunTimersNotArmed: run run-1 有 2 次定时触发没有建成：到允许运行的时间那一次、允许运行的时间再过 5 分钟那一次",
                    ""]
    assert (typed(got), got.value.error.failed) == (typed(LambdaExit(
        Raised(reconciler._RunsNotDone, "kicker: 1 个 run 这次没有处理完，稍后重试：run-1"),
        _log_with_tracebacks(logged_lines),
        [], [Logged("WARNING", "这个 job 没有超时看护：后端没有配置建定时触发所需的目标函数与执行角色（重新部署后端即可补上）——scope=a "
                    "截止时刻 2026-11-08T10:15:00+00:00；超时仍由后台巡检兜底收敛，只是不如到点准时", None)])), ["run-1"])
    assert typed(_state_item(cloud_env)) == typed(_state_after_a_first_advance("run-1"))
    assert fake_ecs.run_tasks == [_run_task_of_job_a("run-1")]


@pytest.mark.parametrize("case", ["finished", "state-missing", "unreadable", "other-format", "other-protocol",
                                  "no-worker-images", "ending-write"])
def test_no_run_timer_is_armed_unless_the_gate_admits_a_state_insert(cloud_env, fake_ecs, recorded_schedules, case):
    """闸给出运行态不存在、读不出、已结束、run 由别的格式写出或运行定义不可用时不建（ADR 0054 决策九第 1 条「次序与失败」）；只有 STATE
    条目的新建才建，使 run 成为终态的那次写（这里读到的 run 未结束）不建——按流记录的种类分辨，不按读到的状态。

    这一次调用的出口整份比对：返回值；日志是闸对这种情形的那一行，清扫的情形之后再接清扫（没有列出 task）那一行；标准错误与日志记录
    为空。没有建立任何定时触发。"""
    sweep = "sweep: run run-1：没有列出仍在执行的 task"
    lines = {
        "finished": ["skip: run run-1 已结束，不再改写它的结果", sweep],
        "state-missing": ["skip: run run-1 的运行状态记录不存在，不推进", sweep],
        "unreadable": ["skip: run run-1 的运行状态记录读不出，不推进、不改写：读取运行状态表 gherkai-runs 里 run run-1 的状态记录时发现"
                       "run 级状态缺失或不是认得的状态值，记录读不出，这次没有改写它。"],
        "other-format": ["reject: run run-1 不推进、标为 error——这个 run 的记录格式版本是 3（由 gherkai 9.9.0 写出），后端执行的是 2，"
                         "后端不再执行它。", sweep],
        "other-protocol": ["reject: run run-1 不推进、标为 error——这个 run 记下的 worker 协议版本是 3，后端是 2，后端不再执行它。", sweep],
        "no-worker-images": ["reject: run run-1 不推进、标为 error——提交记录没有记下 worker 镜像，后端不再执行它。", sweep],
        "ending-write": ["kicker: run run-1 的终态写之后读到它仍未结束，这次不做别的"],
    }
    record = _terminal_modify("run-1") if case == "ending-write" else _runs_stream_record("run-1")
    if case == "finished":
        _seed_finished_run(cloud_env)
    else:
        _seed_run(cloud_env["runs"], worker_task_defs=None if case == "no-worker-images" else _SENTINEL)
        if case == "state-missing":
            cloud_env["runs"].delete_item(Key={"run_id": "run-1", "item_type": "STATE"})
        elif case == "unreadable":
            _corrupt_state(cloud_env, status="unknown-status")
        elif case == "other-format":
            _change_head(cloud_env, "version-newer")
        elif case == "other-protocol":
            _change_head(cloud_env, "protocol-other")
    assert typed(lambda_exit(reconciler.kicker_handler, {"Records": [record]}, None)) == typed(LambdaExit(
        {"ok": True, "runs": ["run-1"]}, lines[case], [], []))
    assert recorded_schedules.calls == []


# ---- 期限那一次 ----

def test_the_deadline_timer_waits_past_the_deadline_then_stops_the_running_job_and_advances_without_the_scan(
        cloud_env, fake_ecs, monkeypatch):
    """期限那一次（ADR 0054 决策九第 1 条「期限那一次」「到点的处理」）：定时触发早于期限 30 秒到达，在这次调用里等到严格晚于期限（等满 30
    秒恰好读到期限本身，再等一个固定的短时长），等待期间不停 task、不推进；之后读一次运行态，对执行中、没有退出记录的 job 做 job 到点
    停止（StopTask 带超时哨兵、说明是 run 的期限到了），然后强制推进一次，这次推进不做防御性超时扫描。

    经 kicker_handler 收到 {run_id, run_timer: deadline} 进入，组合根墙钟与等待由 `_Clock` 固定在 10:01:30。这一次调用的出口整份比对：
    返回值；日志依次是等到期限、读到期限本身再等、停下 a 与推进；标准错误与日志记录为空。ECS 上的停止整份比对。"""
    import types

    import gherkai_core.reconcile as _cr
    from gherkai_runtime import compose

    _seed_claimed_run(cloud_env, ["a"])
    fake_ecs.add("arn:task/a")
    ticks: list[int] = []
    real_tick = _cr.tick
    monkeypatch.setattr(_cr, "tick", lambda *a, **kw: ticks.append(1) or real_tick(*a, **kw))
    monkeypatch.setattr(reconciler, "_scan_overdue_timeouts", lambda *a, **kw: pytest.fail("期限那一次的推进不做防御性超时扫描"))
    during_wait: list[tuple] = []
    clock = _Clock("2026-11-08T10:01:30+00:00", during_sleep=lambda: during_wait.append((list(fake_ecs.stopped), list(ticks))))
    monkeypatch.setattr(compose, "now", clock.now)
    monkeypatch.setattr(reconciler, "time", types.SimpleNamespace(sleep=clock.sleep))

    assert typed(lambda_exit(reconciler.kicker_handler, _DEADLINE, None)) == typed(LambdaExit({"ok": True, "runs": ["run-1"]}, [
        "deadline-wait: run=run-1 定时触发早于允许运行的时间 30.0 秒，等到那时再处理",
        "deadline-wait: run=run-1 读到的时刻恰好是允许运行的时间、还没有过，再等 1 秒",
        "timeout-stop: run=run-1 scope=a task=arn:task/a（run 已到允许运行的时间）",
        "kicker: run run-1 advanced (not done)"], [], []))

    assert clock.slept == [30.0, 1.0]  # 等满 30 秒恰好读到期限本身，再等固定的 1 秒
    assert during_wait == [([], []), ([], [])]
    assert fake_ecs.stopped == [{"cluster": "gherkai-cluster", "task": "arn:task/a",
                                 "reason": "gherkai-job-timeout: run deadline 2026-11-08T10:02:00+00:00 reached"}]
    assert ticks == [1]


def test_the_deadline_timer_lists_the_run_s_tasks_once_and_stops_each_running_job_without_an_exit_record(cloud_env,
                                                                                                       fake_ecs):
    """对整个 run 列一次 task（运行中与已停止的都翻页取全），不按 job 逐个列；对执行中、没有退出记录的 job 逐个做三路停止：运行中的
    StopTask，正在停止的不动，已停止而没有退出记录的按 task 对象落真实的退出记录，两个列表都找不到的补写判为超时的未知退出；已有退出
    记录的与没有启动的 job 不动。"""
    from gherkai_core.adapters.event_log import DdbEventLog

    scopes = ["run", "stopping", "stopped", "gone", "exited"]
    _seed_claimed_run(cloud_env, scopes, pending=["later"])
    DdbEventLog(cloud_env["events_client"], _EVENTS_TABLE, "run-1", ["exited"]).record_exit("exited", 0)
    fake_ecs.add("arn:task/run", scope_id="run")
    fake_ecs.add("arn:task/stopping", scope_id="stopping", desired="STOPPED", last="DEPROVISIONING")
    fake_ecs.add("arn:task/stopped", scope_id="stopped", desired="STOPPED", last="STOPPED", exitCode=7)
    fake_ecs.add("arn:task/exited", scope_id="exited")
    for i in range(_FakeEcs.PAGE + 50):  # 别的 run 早先停下的 task 不在列表里；这里是这个 run 里别的 scope 已停止的 task，撑过一页
        fake_ecs.add(f"arn:task/old-{i}", scope_id=f"old-{i}", desired="STOPPED", last="STOPPED", exitCode=0)
    clock = _Clock("2026-11-08T10:02:01+00:00")

    reconciler._on_deadline("run-1", reconciler._backend(), now_fn=clock.now, sleep_fn=clock.sleep)

    assert [(c["desiredStatus"], c.get("nextToken")) for c in fake_ecs.listed] == [
        ("RUNNING", None), ("STOPPED", None), ("STOPPED", str(_FakeEcs.PAGE))]
    assert [c["task"] for c in fake_ecs.stopped] == ["arn:task/run"]
    exits = {r.scope_id: r.exited for r in DdbEventLog(cloud_env["events_client"], _EVENTS_TABLE, "run-1", scopes + ["later"]).records()
             if r.kind == "exit"}
    assert sorted(exits) == ["exited", "gone", "stopped"]
    assert (exits["stopped"].exit_code, exits["stopped"].timed_out) == (7, False)
    assert (exits["gone"].exit_code, exits["gone"].timed_out) == (None, True)
    assert clock.slept == []


def test_the_deadline_timer_that_cannot_wait_until_the_deadline_does_nothing(cloud_env, fake_ecs, monkeypatch):
    """额度用完仍未过期限的这一次不动手（ADR 0054 决策九第 1 条「到点的处理」）：不做到点停止、也不推进，留给另一次触发、各 job 自己的触发
    与之后的调用。早于期限超过等待上界（早于 Scheduler 的文档精度），或本次调用剩余的时间不够等到期限，两种都不等待。

    两次都经 kicker_handler 收到 {run_id, run_timer: deadline} 进入，组合根墙钟与等待由 `_Clock` 固定。第一次的 context 不带剩余时间，
    只受等待上界约束；第二次的 context 报告剩余 65 秒，扣去期限那一次之后要做的事的预留 45 秒，只够等 20 秒。每一次调用的出口整份比对：
    返回值；日志恰为说明不动手的那一行；标准错误与日志记录为空。"""
    import types

    import gherkai_core.reconcile as _cr
    from gherkai_runtime import compose

    _seed_claimed_run(cloud_env, ["a"])
    fake_ecs.add("arn:task/a")
    monkeypatch.setattr(_cr, "tick", lambda *a, **kw: pytest.fail("额度用完仍未过期限，这一次不推进"))
    skip = "本次不停止执行中的 job、也不推进，留给之后的定时触发与调用"
    for start, context, line in (
            ("2026-11-08T10:00:30+00:00", None, f"离允许运行的时间还有 90 秒，早于定时服务承诺的触发精度；{skip}"),
            ("2026-11-08T10:01:30+00:00", types.SimpleNamespace(get_remaining_time_in_millis=lambda: 65_000),
             f"离允许运行的时间还有 30 秒，本次调用剩余的时间只够等 20 秒；{skip}")):
        clock = _Clock(start)
        monkeypatch.setattr(compose, "now", clock.now)
        monkeypatch.setattr(reconciler, "time", types.SimpleNamespace(sleep=clock.sleep))
        assert typed(lambda_exit(reconciler.kicker_handler, _DEADLINE, context)) == typed(LambdaExit(
            {"ok": True, "runs": ["run-1"]}, [f"deadline-skip: run=run-1 {line}"], [], [])), start
        assert clock.slept == [], start
    assert (fake_ecs.listed, fake_ecs.stopped) == ([], [])


def test_the_deadline_timer_that_finds_the_run_ended_after_its_wait_only_sweeps(cloud_env, fake_ecs, monkeypatch):
    """期限那一次重读到已结束即清扫（ADR 0054 决策九第 2 条③）。交错用钩子固定：过闸之后、等待期间，别的写方以处置的结束写结束了这个 run；
    醒来读一次运行态读到已结束，只清扫（StopTask 的说明不带超时哨兵），不做到点停止、不推进。"""
    import gherkai_core.reconcile as _cr
    from gherkai_core.run_status import RUN_ENDINGS

    store = _seed_claimed_run(cloud_env, ["a"])
    fake_ecs.add("arn:task/a")
    ended: list[bool] = []

    def another_writer_ends_the_run():
        if not ended:
            ended.append(store.end_run("run-1", RUN_ENDINGS["settle-past-deadline"], ended_at="2026-11-08T10:07:01+00:00"))

    monkeypatch.setattr(_cr, "tick", lambda *a, **kw: pytest.fail("读到已结束，不推进"))
    clock = _Clock("2026-11-08T10:01:50+00:00", during_sleep=another_writer_ends_the_run)

    reconciler._on_deadline("run-1", reconciler._backend(), now_fn=clock.now, sleep_fn=clock.sleep)

    assert ended == [True]
    _assert_swept_once(fake_ecs, stopped=["arn:task/a"])
    assert store.load_run_state("run-1").status == Status.ABORTED


# 期限那一次（期限 10:02:00，触发在 10:01:50 到达）等过期限的两行日志：先等到期限，醒来恰好读到期限本身，再等一个固定的短时长
_DEADLINE_WAIT_LINES = ["deadline-wait: run=run-1 定时触发早于允许运行的时间 10.0 秒，等到那时再处理",
                        "deadline-wait: run=run-1 读到的时刻恰好是允许运行的时间、还没有过，再等 1 秒"]
# 等过期限之后重读运行态的三种结果：这一次调用的出口，与 handler 在过闸（读 STATE 与头、取 jobs 对象）、重读 STATE 之后发出的调用
_DEADLINE_REREAD = {
    "unreadable": (LambdaExit({"ok": True, "runs": ["run-1"]}, [
        *_DEADLINE_WAIT_LINES,
        "skip: run run-1 的运行状态记录读不出，不推进、不改写：读取运行状态表 gherkai-runs 里 run run-1 的状态记录时发现run 级状态缺失"
        "或不是认得的状态值，记录读不出，这次没有改写它。"], [], []), []),
    "rest-unreadable": (LambdaExit({"ok": True, "runs": ["run-1"]}, [
        *_DEADLINE_WAIT_LINES,
        "skip: run run-1 的运行状态记录读不出，不推进、不改写：读取运行状态表 gherkai-runs 里 run run-1 的状态记录时发现其中的内容按"
        "本版本的格式读不出，记录读不出，这次没有改写它。"], [], []), []),
    "deleted": (LambdaExit({"ok": True, "runs": ["run-1"]}, [
        *_DEADLINE_WAIT_LINES, "deadline: run run-1 的运行状态记录已不在，只停它仍在执行的 task",
        "sweep: run run-1：停掉仍在执行的 1 个 task"], [], []), [_SWEEP_LIST, _sweep_stop("arn:task/a")]),
}


@pytest.mark.parametrize("change", list(_DEADLINE_REREAD))
def test_the_deadline_timer_rereads_the_run_state_after_its_wait(cloud_env, fake_ecs, monkeypatch, change,
                                                                _advancer_calls):
    """期限那一次等过期限之后重读运行态（ADR 0054 决策九第 1 条「期限那一次」、「落实时」一段第一步），经 kicker_handler 收到
    {run_id, run_timer: deadline} 进入，组合根墙钟与等待由 `_Clock` 固定在 10:01:50。交错用钩子固定：过闸之后、等待期间运行态被改坏或
    被删去。读不出（公共部分读不出，或公共部分读得出而其余部分读不出，两处各一组）：只记一行日志，不写、不停 task、不推进、不清扫（除
    期限加 300 秒那一次之外读不出一律不清扫：分不清 run 是否已结束，清扫可能停掉仍在执行的 task），调用照常返回。不存在：清扫（第 2 条①），
    不推进。这一次调用的出口整份比对：返回值、日志（等待的两行之后恰为一行读不出，或已不在与清扫两行）、标准错误与日志记录；handler 发出的
    调用整份比对：过闸的三次读与重读 STATE 之后，读不出时没有任何调用，不存在时只有清扫的列举与停止。"""
    import types

    from gherkai_core.adapters.run_store import jobs_object
    from gherkai_runtime import compose

    monkeypatch.setattr(jobs_object, "_new_segment", lambda: _JOBS_SEGMENT)
    _seed_claimed_run(cloud_env, ["a"])
    fake_ecs.add("arn:task/a")
    changed: list[dict | None] = []

    def change_the_state():
        if changed:
            return
        if change == "unreadable":
            changed.append(_corrupt_state(cloud_env, status="unknown-status"))
        elif change == "rest-unreadable":
            changed.append(_corrupt_state(cloud_env, claim_count="许多"))
        else:
            cloud_env["runs"].delete_item(Key={"run_id": "run-1", "item_type": "STATE"})
            changed.append(None)

    clock = _Clock("2026-11-08T10:01:50+00:00", during_sleep=change_the_state)
    monkeypatch.setattr(compose, "now", clock.now)
    monkeypatch.setattr(reconciler, "time", types.SimpleNamespace(sleep=clock.sleep))
    expected, swept = _DEADLINE_REREAD[change]

    assert lambda_exit(_GATE_ENTRIES["deadline-timer"]) == expected

    assert _calls(_advancer_calls) == [_state_read(), _head_read(), _JOBS_OBJECT_READ, _state_read(), *swept]
    assert clock.slept == [10.0, 1.0]
    state_item = cloud_env["runs"].get_item(Key={"run_id": "run-1", "item_type": "STATE"}, ConsistentRead=True).get("Item")
    assert state_item == changed[0]  # 改坏的保持原样、删去的仍不在：这一次没有写


def test_the_deadline_timer_waits_for_the_deadline_itself_not_the_second_written_into_the_schedule(cloud_env, fake_ecs,
                                                                                                   monkeypatch):
    """期限带小数秒时，写进 at() 的是截去小数秒的那个值，到点的处理比的却是期限本身（ADR 0054 决策九第 1 条「时刻」「到点的处理」）：
    读到 10:02:00.2 时已过 at() 的值、还没过期限 10:02:00.5，先等待，读到严格晚于期限之后才停 task。比 at() 的值会在期限之前不到一秒停
    task，违反「发出停止之前必须有一次读到已过」。

    经 kicker_handler 收到 {run_id, run_timer: deadline} 进入，组合根墙钟与等待由 `_Clock` 固定在 10:02:00.2。这一次调用的出口整份比对：
    返回值；日志依次是等到期限、停下 a 与推进；标准错误与日志记录为空。ECS 上的停止整份比对。"""
    import types

    from gherkai_runtime import compose

    _seed_claimed_run(cloud_env, ["a"], deadline_at="2026-11-08T10:02:00.500000+00:00")
    fake_ecs.add("arn:task/a")
    stopped_during_wait: list[list] = []
    clock = _Clock("2026-11-08T10:02:00.200000+00:00", during_sleep=lambda: stopped_during_wait.append(list(fake_ecs.stopped)))
    monkeypatch.setattr(compose, "now", clock.now)
    monkeypatch.setattr(reconciler, "time", types.SimpleNamespace(sleep=clock.sleep))

    assert typed(lambda_exit(reconciler.kicker_handler, _DEADLINE, None)) == typed(LambdaExit({"ok": True, "runs": ["run-1"]}, [
        "deadline-wait: run=run-1 定时触发早于允许运行的时间 0.3 秒，等到那时再处理",
        "timeout-stop: run=run-1 scope=a task=arn:task/a（run 已到允许运行的时间）",
        "kicker: run run-1 advanced (not done)"], [], []))

    assert (clock.slept, stopped_during_wait) == ([1.0], [[]])  # 等固定的 1 秒，等待期间没有停 task
    assert fake_ecs.stopped == [{"cluster": "gherkai-cluster", "task": "arn:task/a",
                                 "reason": "gherkai-job-timeout: run deadline 2026-11-08T10:02:00.500000+00:00 reached"}]


def test_a_run_ended_after_the_deadline_timer_read_it_keeps_the_result_of_the_other_writer(cloud_env, fake_ecs, monkeypatch):
    """期限那一次读到未结束之后、停 task 之前，run 被别处结束（ADR 0054 决策九第 1 条「两次的先后与重复」）。交错用钩子固定：它列 task
    的那一刻别的写方以结束写结束了这个 run。结果：记录保持别处写下的结果（终态之后不再改写）；它照样对列出的 task 发一次带超时哨兵的
    停止（三路停止不读 run 级状态）；之后的强制推进读到已结束、不改写，清扫一次。

    经 kicker_handler 收到 {run_id, run_timer: deadline} 进入，组合根墙钟与等待由 `_Clock` 固定在 10:02:01。这一次调用的出口整份比对：
    返回值；日志依次是停下 a、推进读到已结束与清扫；标准错误与日志记录为空。读回的 STATE、ECS 上的停止与列举整份比对。"""
    import types

    from gherkai_core.run_status import RUN_ENDINGS
    from gherkai_runtime import compose

    store = _seed_claimed_run(cloud_env, ["a"])
    fake_ecs.add("arn:task/a")
    real_list = fake_ecs.list_tasks
    after_the_end: list = []

    def list_tasks(**kw):
        if not after_the_end:
            assert store.end_run("run-1", RUN_ENDINGS["settle-past-deadline"], ended_at="2026-11-08T10:02:01+00:00")
            after_the_end.append(_runs_items(cloud_env))
        return real_list(**kw)

    fake_ecs.list_tasks = list_tasks
    clock = _Clock("2026-11-08T10:02:01+00:00")
    monkeypatch.setattr(compose, "now", clock.now)
    monkeypatch.setattr(reconciler, "time", types.SimpleNamespace(sleep=clock.sleep))

    assert typed(lambda_exit(reconciler.kicker_handler, _DEADLINE, None)) == typed(LambdaExit({"ok": True, "runs": ["run-1"]}, [
        "timeout-stop: run=run-1 scope=a task=arn:task/a（run 已到允许运行的时间）", "kicker: run run-1 已结束，不再改写它的结果",
        "sweep: run run-1：没有列出仍在执行的 task"], [], []))

    assert _runs_items(cloud_env) == after_the_end[0]
    aborted = "这个 run 已超过允许运行的时间，job 没有结果（已记为已结束）"
    assert typed(_state_item(cloud_env)) == typed({
        "run_id": "run-1", "item_type": "STATE", "detached": True, "worker_task_def_arns": [_WORKER_REV], "status": "aborted",
        "status_group": "aborted", "started_at": "t0", "claim_count": Decimal(1), "write_seq": Decimal(2),
        "jobs": {"a": {"status": "aborted", "claimed_at": _CLAIMED, "message": aborted}}, "ended_at": "2026-11-08T10:02:01+00:00",
        "message": "已超过允许运行的时间（已记为已结束）"})
    assert fake_ecs.stopped == [{"cluster": "gherkai-cluster", "task": "arn:task/a",
                                 "reason": "gherkai-job-timeout: run deadline 2026-11-08T10:02:00+00:00 reached"}]
    # 停止那一段列了运行中与已停止的两类，推进读到已结束之后的清扫再按运行中列一次（这时那个 task 已在停止、列不出）
    assert fake_ecs.listed == [{"cluster": "gherkai-cluster", "startedBy": "run-1", "desiredStatus": status}
                               for status in ("RUNNING", "STOPPED", "RUNNING")]


def test_a_deadline_timer_arriving_twice_stops_each_job_once(cloud_env, fake_ecs, monkeypatch):
    """Scheduler 至少投递一次，期限那一次可能到达两次（ADR 0054 决策九第 1 条「两次的先后与重复」）：两次调用各自等待、各自停止，三路停止
    由条件写裁定。交错用钩子固定：第一次调用等待期间，第二次调用整个做完（停下运行中的 task，给找不到 task 的 job 补写判为超时的未知
    退出）；第一次醒来之后看到那个 task 正在停止、不动，那个 job 已有退出记录、不再补写。StopTask 只发一次，补写的退出记录只有一条。"""
    import gherkai_core.reconcile as _cr
    from gherkai_core.adapters.event_log import DdbEventLog

    _seed_claimed_run(cloud_env, ["a", "gone"])
    fake_ecs.add("arn:task/a", scope_id="a")
    ticks: list[int] = []
    real_tick = _cr.tick
    monkeypatch.setattr(_cr, "tick", lambda *a, **kw: ticks.append(1) or real_tick(*a, **kw))
    second: list[None] = []

    def the_second_invocation_runs_through():
        if second:
            return
        second.append(None)
        late = _Clock("2026-11-08T10:02:01+00:00")
        reconciler._on_deadline("run-1", reconciler._backend(), now_fn=late.now, sleep_fn=late.sleep)
        assert late.slept == []

    clock = _Clock("2026-11-08T10:01:50+00:00", during_sleep=the_second_invocation_runs_through)

    reconciler._on_deadline("run-1", reconciler._backend(), now_fn=clock.now, sleep_fn=clock.sleep)

    assert second and ticks == [1, 1]
    assert [c["task"] for c in fake_ecs.stopped] == ["arn:task/a"]
    exits = [r for r in DdbEventLog(cloud_env["events_client"], _EVENTS_TABLE, "run-1", ["a", "gone"]).records() if r.kind == "exit"]
    assert [(r.scope_id, r.exited.exit_code, r.exited.timed_out) for r in exits] == [("gone", None, True)]


def _deadline_gate_and_exit_checks(scopes) -> list[tuple]:
    """期限那一次经 kicker 进入时 handler 先发出的调用：过闸读 STATE 与头、取 jobs 对象（键里的随机段为 `_JOBS_SEGMENT`），重读 STATE，
    再按 scopes 的次序逐个点查执行中的 job 的退出记录（退出键是保留的高位序号）。"""
    return [_state_read(), _head_read(), _JOBS_OBJECT_READ, _state_read(), *[
        ("dynamodb", "GetItem", {"TableName": "gherkai-events", "Key": {"pk": {"S": f"run-1#{sid}"}, "seq": {"N": "1000000000000000000"}},
                                 "ConsistentRead": True}) for sid in scopes]]


def test_a_job_the_deadline_timer_cannot_stop_does_not_hold_up_the_others_or_the_advance(cloud_env, fake_ecs, monkeypatch,
                                                                                        _advancer_calls):
    """期限那一次对执行中的 job 的停止里的失败让这次调用失败、由 AWS 的重试再调用（ADR 0054 决策九第 2 条「失败与批的隔离」末句）；一个停不
    下的 job 不让别的 job 留到重试，强制推进照常做。替身实例上换掉的 `stop_task` 把停 b 的那次调用直接转交给记录包装，照常记下
    （`_handler_call_site` 的转交帧）。

    组合根墙钟与等待由 `_Clock` 固定在 10:02:30：run 的期限在它之前 30 秒，早于各 job 认领加预算的 10:05:00，各 job 的截止时刻是期限，
    不用等待。

    这一次调用的出口整份比对：返回值是这次调用失败的那个异常与整句，失败的 run 只有 run-1；日志依次是停下 b、a 没有处置完、先照常推进、
    推进、没有处理完与一段回溯，日志按要素比（回溯各帧的行随安装位置与解释器版本而变，`_without_traceback_frames` 去掉它们之后与写出的各行相等）；
    标准错误与日志记录为空。handler 发出的调用整份比对（jobs 对象键里的随机段由输入固定）：过闸、点查 a 与 b 的退出记录、对整个 run 列
    一次运行中与已停止的 task、描述它们、停下 b；停 a 的那一次由替换的 `stop_task` 直接抛出，不经记录包装；推进经计数的钩子执行，钩子
    之内的调用不记。"""
    import types

    import gherkai_core.reconcile as _cr
    from gherkai_core.adapters.run_store import jobs_object
    from gherkai_runtime import compose

    monkeypatch.setattr(jobs_object, "_new_segment", lambda: _JOBS_SEGMENT)
    clock = _Clock("2026-11-08T10:02:30+00:00")  # 期限在它之前 30 秒，早于各 job 认领加预算的 10:05:00
    monkeypatch.setattr(compose, "now", clock.now)
    monkeypatch.setattr(reconciler, "time", types.SimpleNamespace(sleep=clock.sleep))
    _seed_claimed_run(cloud_env, ["a", "b"], deadline_at=_iso_ago(30))
    fake_ecs.add("arn:task/a", scope_id="a")
    fake_ecs.add("arn:task/b", scope_id="b")
    real_stop = fake_ecs.stop_task

    def stop_task(**kw):
        if kw["task"] == "arn:task/a":
            raise RuntimeError("StopTask 被限流")
        return real_stop(**kw)

    fake_ecs.stop_task = stop_task
    ticks: list[int] = []
    real_tick = _cr.tick
    monkeypatch.setattr(_cr, "tick", lambda *a, **kw: ticks.append(1) or real_tick(*a, **kw))

    got = lambda_exit(reconciler.kicker_handler, _DEADLINE, None)

    logged_lines = ["timeout-stop: run=run-1 scope=b task=arn:task/b（run 已到允许运行的时间）",
                    "deadline: run run-1 有 1 个 job 这一遍没有处置完，稍后重试：a：StopTask 被限流",
                    "deadline: run run-1 执行中的 job 没有全部处置完，先照常推进一次，这次调用最后会失败、稍后重试：StopTask 被限流",
                    "kicker: run run-1 advanced (not done)",
                    "kicker: run run-1 这次没有处理完，这次调用最后会失败、稍后重试；同一批里别的 run 照常处理：",
                    "Traceback (most recent call last):", "RuntimeError: StopTask 被限流", ""]
    assert (typed(got), got.value.error.failed) == (typed(LambdaExit(
        Raised(reconciler._RunsNotDone, "kicker: 1 个 run 这次没有处理完，稍后重试：run-1"),
        _log_with_tracebacks(logged_lines),
        [], [])), ["run-1"])
    stop_b = {"cluster": "gherkai-cluster", "task": "arn:task/b",
              "reason": "gherkai-job-timeout: run deadline 2026-11-08T10:02:00+00:00 reached"}
    assert (fake_ecs.stopped, ticks, clock.slept) == ([stop_b], [1], [])
    assert typed(_calls(_advancer_calls)) == typed([
        *_deadline_gate_and_exit_checks(["a", "b"]),
        ("ecs", "ListTasks", {"cluster": "gherkai-cluster", "startedBy": "run-1", "desiredStatus": "RUNNING"}),
        ("ecs", "ListTasks", {"cluster": "gherkai-cluster", "startedBy": "run-1", "desiredStatus": "STOPPED"}),
        ("ecs", "DescribeTasks", {"cluster": "gherkai-cluster", "tasks": ["arn:task/a", "arn:task/b"]}),
        ("ecs", "StopTask", stop_b)])


def _exit_check_throttled_for(monkeypatch, scope_id: str) -> list[str]:
    """让 run-1 里 scope_id 那个 job 的退出记录点查（events 表上退出记录键的 GetItem，`DdbEventLog.has_exit`）在 AWS 调用这一层被限流；
    返回每一次点查的 scope，按先后。故障经替换 `_make_api_call` 注入，经过 adapter 里的真实读法，handler 的调用照常经记录在授权清单里
    核对（转交帧）。"""
    import botocore.client
    from botocore.exceptions import ClientError

    real_call = botocore.client.BaseClient._make_api_call
    checked: list[str] = []

    def _make_api_call(self, operation_name, api_params):
        if operation_name == "GetItem" and api_params.get("TableName") == _EVENTS_TABLE:
            run_id, sid = api_params["Key"]["pk"]["S"].split("#", 1)  # 低层 client 的原始形态
            if run_id == "run-1":
                checked.append(sid)
                if sid == scope_id:
                    raise ClientError({"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "slow down"},
                                       "ResponseMetadata": {"HTTPStatusCode": 400}}, operation_name)
        return real_call(self, operation_name, api_params)

    monkeypatch.setattr(botocore.client.BaseClient, "_make_api_call", _make_api_call)
    return checked


# 期限那一次里 run-1 某个 job 的退出记录点查被限流（`_exit_check_throttled_for`）时，日志里这个 job 没有处置完、先照常推进那两行接的原文
_EXIT_CHECK_THROTTLED = "An error occurred (ProvisionedThroughputExceededException) when calling the GetItem operation: slow down"


def test_a_job_whose_exit_record_cannot_be_read_at_the_deadline_does_not_hold_up_the_others(cloud_env, fake_ecs,
                                                                                            monkeypatch, _advancer_calls):
    """期限那一次对执行中的 job 的退出记录点查与停止一样逐个隔离（ADR 0054 决策九第 1 条「期限那一次」、第 2 条「失败与批的隔离」）：
    一个 job 的点查被限流时，别的 job（不论排在它之前已点查过的，还是排在它之后的）照常点查、照常停下，整个 run 只列一次 task，强制
    推进照常做，之后这次调用失败、由 AWS 的重试再调用。点查放在隔离之外时，一个 job 的点查失败让这一次一个 job 也不停。

    组合根墙钟与等待由 `_Clock` 固定在 10:02:30：run 的期限在它之前 30 秒，早于各 job 认领加预算的 10:05:00，各 job 的截止时刻是期限，
    不用等待。

    这一次调用的出口整份比对：返回值是这次调用失败的那个异常与整句，失败的 run 只有 run-1；日志依次是停下 a 与 c、b 没有处置完、先照常
    推进、推进、没有处理完与一段回溯，日志按要素比（回溯各帧的行随安装位置与解释器版本而变，`_without_traceback_frames` 去掉它们之后与写出的各行
    相等）；标准错误与日志记录为空。handler 发出的调用整份比对（jobs 对象键里的随机段由输入固定）：过闸、点查 a 与 c（被限流的 b 那一次
    由替换的 `_make_api_call` 直接抛出，不经记录包装）、对整个 run 列一次运行中与已停止的 task、描述它们、停下 a 与 c；推进经计数的
    钩子执行，钩子之内的调用不记。"""
    import types

    import gherkai_core.reconcile as _cr
    from gherkai_core.adapters.run_store import jobs_object
    from gherkai_runtime import compose

    monkeypatch.setattr(jobs_object, "_new_segment", lambda: _JOBS_SEGMENT)
    clock = _Clock("2026-11-08T10:02:30+00:00")  # 期限在它之前 30 秒，早于各 job 认领加预算的 10:05:00
    monkeypatch.setattr(compose, "now", clock.now)
    monkeypatch.setattr(reconciler, "time", types.SimpleNamespace(sleep=clock.sleep))
    _seed_claimed_run(cloud_env, ["a", "b", "c"], deadline_at=_iso_ago(30))
    for sid in ("a", "b", "c"):
        fake_ecs.add(f"arn:task/{sid}", scope_id=sid)
    checked = _exit_check_throttled_for(monkeypatch, "b")
    ticks: list[int] = []
    real_tick = _cr.tick
    monkeypatch.setattr(_cr, "tick", lambda *a, **kw: ticks.append(1) or real_tick(*a, **kw))

    got = lambda_exit(reconciler.kicker_handler, _DEADLINE, None)

    logged_lines = [
        "timeout-stop: run=run-1 scope=a task=arn:task/a（run 已到允许运行的时间）",
        "timeout-stop: run=run-1 scope=c task=arn:task/c（run 已到允许运行的时间）",
        f"deadline: run run-1 有 1 个 job 这一遍没有处置完，稍后重试：b：{_EXIT_CHECK_THROTTLED}",
        f"deadline: run run-1 执行中的 job 没有全部处置完，先照常推进一次，这次调用最后会失败、稍后重试：{_EXIT_CHECK_THROTTLED}",
        "kicker: run run-1 advanced (not done)",
        "kicker: run run-1 这次没有处理完，这次调用最后会失败、稍后重试；同一批里别的 run 照常处理：",
        "Traceback (most recent call last):", f"botocore.exceptions.ClientError: {_EXIT_CHECK_THROTTLED}", ""]
    assert (typed(got), got.value.error.failed) == (typed(LambdaExit(
        Raised(reconciler._RunsNotDone, "kicker: 1 个 run 这次没有处理完，稍后重试：run-1"),
        _log_with_tracebacks(logged_lines),
        [], [])), ["run-1"])
    assert checked == ["a", "b", "c"]
    stops = [{"cluster": "gherkai-cluster", "task": f"arn:task/{sid}",
              "reason": "gherkai-job-timeout: run deadline 2026-11-08T10:02:00+00:00 reached"} for sid in ("a", "c")]
    lists = [{"cluster": "gherkai-cluster", "startedBy": "run-1", "desiredStatus": status} for status in ("RUNNING", "STOPPED")]
    assert (fake_ecs.listed, fake_ecs.stopped, ticks, clock.slept) == (lists, stops, [1], [])
    assert typed(_calls(_advancer_calls)) == typed([
        *_deadline_gate_and_exit_checks(["a", "c"]), *[("ecs", "ListTasks", kw) for kw in lists],
        ("ecs", "DescribeTasks", {"cluster": "gherkai-cluster", "tasks": ["arn:task/a", "arn:task/b", "arn:task/c"]}),
        *[("ecs", "StopTask", kw) for kw in stops]])


def test_a_lone_running_job_whose_exit_record_cannot_be_read_at_the_deadline_fails_the_call(cloud_env, fake_ecs, monkeypatch,
                                                                                           _advancer_calls):
    """期限那一次唯一一个执行中的 job 的退出记录点查被限流：没有确认要停的 job，不列 task、不停 task，强制推进照常做一次，之后这次
    调用失败、由 AWS 的重试再调用（ADR 0054 决策九第 1 条「期限那一次」、第 2 条「失败与批的隔离」）。把这种情形当作「没有需要停下的
    job」时，这次调用照常成功，那个 job 这一次没有停下、也没有重试。

    组合根墙钟与等待由 `_Clock` 固定在 10:02:30：run 的期限在它之前 30 秒，早于各 job 认领加预算的 10:05:00，各 job 的截止时刻是期限，
    不用等待。

    这一次调用的出口整份比对：返回值是这次调用失败的那个异常与整句，失败的 run 只有 run-1；日志依次是 a 没有处置完、先照常推进、推进、
    没有处理完与一段回溯，日志按要素比（回溯各帧的行随安装位置与解释器版本而变，`_without_traceback_frames` 去掉它们之后与写出的各行相等）；标准
    错误与日志记录为空。handler 发出的调用整份比对（jobs 对象键里的随机段由输入固定）：只有过闸的几次读，被限流的点查由替换的
    `_make_api_call` 直接抛出、不经记录包装，没有列举、描述与停止。"""
    import types

    import gherkai_core.reconcile as _cr
    from gherkai_core.adapters.run_store import jobs_object
    from gherkai_runtime import compose

    monkeypatch.setattr(jobs_object, "_new_segment", lambda: _JOBS_SEGMENT)
    clock = _Clock("2026-11-08T10:02:30+00:00")  # 期限在它之前 30 秒，早于各 job 认领加预算的 10:05:00
    monkeypatch.setattr(compose, "now", clock.now)
    monkeypatch.setattr(reconciler, "time", types.SimpleNamespace(sleep=clock.sleep))
    _seed_claimed_run(cloud_env, ["a"], deadline_at=_iso_ago(30))
    fake_ecs.add("arn:task/a", scope_id="a")
    checked = _exit_check_throttled_for(monkeypatch, "a")
    ticks: list[int] = []
    real_tick = _cr.tick
    monkeypatch.setattr(_cr, "tick", lambda *a, **kw: ticks.append(1) or real_tick(*a, **kw))

    got = lambda_exit(reconciler.kicker_handler, _DEADLINE, None)

    logged_lines = [
        f"deadline: run run-1 有 1 个 job 这一遍没有处置完，稍后重试：a：{_EXIT_CHECK_THROTTLED}",
        f"deadline: run run-1 执行中的 job 没有全部处置完，先照常推进一次，这次调用最后会失败、稍后重试：{_EXIT_CHECK_THROTTLED}",
        "kicker: run run-1 advanced (not done)",
        "kicker: run run-1 这次没有处理完，这次调用最后会失败、稍后重试；同一批里别的 run 照常处理：",
        "Traceback (most recent call last):", f"botocore.exceptions.ClientError: {_EXIT_CHECK_THROTTLED}", ""]
    assert (typed(got), got.value.error.failed) == (typed(LambdaExit(
        Raised(reconciler._RunsNotDone, "kicker: 1 个 run 这次没有处理完，稍后重试：run-1"),
        _log_with_tracebacks(logged_lines),
        [], [])), ["run-1"])
    assert checked == ["a"]
    assert (fake_ecs.listed, fake_ecs.stopped, ticks, clock.slept) == ([], [], [1], [])
    assert typed(_calls(_advancer_calls)) == typed(_deadline_gate_and_exit_checks([]))


def _exit_write_throttled_for(monkeypatch, scope_id: str) -> None:
    """让 run-1 里 scope_id 那个 job 的退出记录写入（events 表上的 PutItem）在 AWS 调用这一层被限流，注入方式与
    `_exit_check_throttled_for` 相同。"""
    import botocore.client
    from botocore.exceptions import ClientError

    real_call = botocore.client.BaseClient._make_api_call

    def _make_api_call(self, operation_name, api_params):
        if (operation_name == "PutItem" and api_params.get("TableName") == _EVENTS_TABLE
                and api_params["Item"]["pk"]["S"] == f"run-1#{scope_id}"):
            raise ClientError({"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "slow down"},
                               "ResponseMetadata": {"HTTPStatusCode": 400}}, operation_name)
        return real_call(self, operation_name, api_params)

    monkeypatch.setattr(botocore.client.BaseClient, "_make_api_call", _make_api_call)


def _expected_state_item(*, status: str, status_group: str, write_seq: int, claim_count: int, jobs: dict,
                         high_water_mark: int | None = None, ended_at: str | None = None, message: str | None = None) -> dict:
    """runs 表里 run-1 的 STATE 条目读回的整份：`_SEEDED_STATE` 里种子写下的几项换上给出的各项；数字按读回的 Decimal 写，为 None 的
    可选项不在条目里。"""
    optional = {"high_water_mark": None if high_water_mark is None else Decimal(high_water_mark), "ended_at": ended_at, "message": message}
    return {**_SEEDED_STATE, "status": status, "status_group": status_group, "jobs": jobs, "claim_count": Decimal(claim_count),
            "write_seq": Decimal(write_seq), **{k: v for k, v in optional.items() if v is not None}}


def test_the_deadline_summary_names_each_job_left_unhandled_with_its_own_cause(cloud_env, fake_ecs, monkeypatch):
    """期限那一次有 job 没有处置完时，汇总逐个列出这些 job 与各自的原因，只说这一遍没有处置完；推进之前的那一行也只说没有全部处置完。
    失败的未必是 StopTask，这时 task 未必还在执行：e 的退出记录点查被限流；a 的 StopTask 失败；b 的 task 取不到描述、取到的都不是它的；
    c 的 task 已停止，按它写退出记录时被限流；d 照常停下（只发 StopTask，不写退出记录）。哪一行都不说没有停下。"""
    import types

    from gherkai_core.adapters.run_store import ddb
    from gherkai_runtime import compose

    # 墙钟固定在 10:10:00，期限是那之前 30 秒（10:09:30）；各 job 认领于 10:00:00、预算 300 秒，截止时刻 10:05:00 先于期限，
    # 停止原因是预算用尽。认领标记由 `ddb.secrets` 按认领的先后给出
    monkeypatch.setattr(compose, "now", lambda: _dt.datetime.fromisoformat("2026-11-08T10:10:00+00:00"))
    claim_tokens = iter([f"c1a{n}" * 4 for n in range(1, 6)])
    monkeypatch.setattr(ddb, "secrets", types.SimpleNamespace(token_hex=lambda nbytes: next(claim_tokens)))
    _seed_claimed_run(cloud_env, ["a", "b", "c", "d", "e"], deadline_at=_iso_ago(30))
    meta_item = _runs_items(cloud_env)[0]
    for sid in ("a", "b", "d", "e"):
        fake_ecs.add(f"arn:task/{sid}", scope_id=sid)
    fake_ecs.add("arn:task/c", scope_id="c", desired="STOPPED", last="STOPPED", exitCode=0)
    fake_ecs.undescribable = {"arn:task/b"}
    real_stop = fake_ecs.stop_task
    stop_attempts: list[dict] = []

    def stop_task(**kw):
        stop_attempts.append(kw)  # 每一次 StopTask 都记下，抛出的那几次也在其中
        if kw["task"] == "arn:task/a":
            raise RuntimeError("StopTask 被限流")
        return real_stop(**kw)

    fake_ecs.stop_task = stop_task
    _exit_check_throttled_for(monkeypatch, "e")
    _exit_write_throttled_for(monkeypatch, "c")

    got = lambda_exit(reconciler.kicker_handler, _DEADLINE, None)

    throttled = "An error occurred (ProvisionedThroughputExceededException) when calling the {} operation: slow down"
    # 回溯的帧随检出的目录与代码的改动而变，按 `_frames_elided` 换成一行；点查在定位之前，e 的点查失败排在汇总的第一项
    assert typed(got._replace(out=_frames_elided(got.out))) == typed(LambdaExit(
        Raised(reconciler._RunsNotDone, "kicker: 1 个 run 这次没有处理完，稍后重试：run-1"), [
            "timeout-stop: run=run-1 scope=d task=arn:task/d（job 的墙钟预算用尽）",
            f"deadline: run run-1 有 4 个 job 这一遍没有处置完，稍后重试：e：{throttled.format('GetItem')}；a：StopTask 被限流；"
            "b：run=run-1 scope=b 列出的 task 里有 1 个这一遍取不到状态，其余的都不是这个 job 的，无法确定它有没有 task，这次没有处置它；"
            f"c：{throttled.format('PutItem')}",
            "deadline: run run-1 执行中的 job 没有全部处置完，先照常推进一次，这次调用最后会失败、稍后重试："
            f"{throttled.format('GetItem')}",
            "kicker: run run-1 advanced (not done)",
            "kicker: run run-1 这次没有处理完，这次调用最后会失败、稍后重试；同一批里别的 run 照常处理：",
            "Traceback (most recent call last):", _FRAMES, f"botocore.exceptions.ClientError: {throttled.format('GetItem')}", ""],
        [], []))
    # 整个 run 列一次 task；e 的点查失败，不在要描述的 job 之列，它的 task 照样列出、描述。StopTask 发给 a 与 d 各一次
    budget = "gherkai-job-timeout: scope exceeded 300s budget"
    assert typed((fake_ecs.listed, fake_ecs.described, stop_attempts, fake_ecs.stopped, fake_ecs.run_tasks)) == typed((
        [{"cluster": "gherkai-cluster", "startedBy": "run-1", "desiredStatus": "RUNNING"},
         {"cluster": "gherkai-cluster", "startedBy": "run-1", "desiredStatus": "STOPPED"}],
        [["arn:task/a", "arn:task/b", "arn:task/d", "arn:task/e", "arn:task/c"]],
        [{"cluster": "gherkai-cluster", "task": "arn:task/a", "reason": budget},
         {"cluster": "gherkai-cluster", "task": "arn:task/d", "reason": budget}],
        [{"cluster": "gherkai-cluster", "task": "arn:task/d", "reason": budget}], []))
    # 没有写下任何退出记录（c 的那一次被限流）；强制推进之后五个 job 仍在执行，没有读到事件，高水位记为 0
    assert [_events_log(cloud_env, sid).records() for sid in ("a", "b", "c", "d", "e")] == [[], [], [], [], []]
    assert typed(_runs_items(cloud_env)) == typed([meta_item, _expected_state_item(
        status="running", status_group="live", write_seq=5, claim_count=5, high_water_mark=0,
        jobs={sid: {"status": "running", "claimed_at": _CLAIMED, "claim_token": f"c1a{n}" * 4}
              for n, sid in enumerate(("a", "b", "c", "d", "e"), start=1)})])


@pytest.mark.parametrize("a_check_fails", [True, False], ids=["after-an-exit-check-failure", "locating-only"])
@pytest.mark.parametrize("failing", ["ListTasks", "DescribeTasks"])
def test_the_deadline_summary_is_written_before_a_failure_to_locate_the_tasks_is_raised(cloud_env, fake_ecs, monkeypatch,
                                                                                        failing, a_check_fails):
    """期限那一次先逐个点查退出记录，再对整个 run 列 task、描述。后一步整个抛错（ListTasks 或 DescribeTasks 抛出）时要停的 job 一个也
    没有处置：汇总在异常抛出之前写下，逐个列出没有处置完的 job 与各自的原因，点查被限流的 a 带着它自己的原因，b、c 带着后一步的错误。
    异常原样抛出、失败的归属不变：一个 task 也不停、不写退出记录，强制推进照常做一次，之后这次调用失败、由 AWS 的重试再调用；推进
    之前的那一行与回溯说的是后一步的错误。汇总若随异常略过，日志里只有后一步的错误，a 与它的原因都不出现；另一组 a 的点查照常，
    汇总列出要停的三个 job。"""
    import types

    import gherkai_core.reconcile as _cr
    from gherkai_core.adapters.run_store import ddb

    claim_tokens = iter([f"c1a{n}" * 4 for n in range(1, 4)])  # 认领标记由 `ddb.secrets` 按认领的先后给出
    monkeypatch.setattr(ddb, "secrets", types.SimpleNamespace(token_hex=lambda nbytes: next(claim_tokens)))
    _seed_claimed_run(cloud_env, ["a", "b", "c"], deadline_at=_iso_ago(30))
    meta_item = _runs_items(cloud_env)[0]
    for sid in ("a", "b", "c"):
        fake_ecs.add(f"arn:task/{sid}", scope_id=sid)
    if a_check_fails:
        _exit_check_throttled_for(monkeypatch, "a")
    real_list = fake_ecs.list_tasks
    attempts: list[tuple] = []  # 换上的两个方法收到的每一次调用，抛出的那一次也在其中

    def list_tasks(**kw):
        attempts.append(("ListTasks", kw))
        if failing == "ListTasks":
            raise RuntimeError("ListTasks 被限流")
        return real_list(**kw)

    def describe_tasks(**kw):
        attempts.append(("DescribeTasks", kw))
        raise RuntimeError("DescribeTasks 被限流")

    fake_ecs.list_tasks = list_tasks
    if failing == "DescribeTasks":
        fake_ecs.describe_tasks = describe_tasks
    ticks: list[int] = []
    real_tick = _cr.tick
    monkeypatch.setattr(_cr, "tick", lambda *a, **kw: ticks.append(1) or real_tick(*a, **kw))

    got = lambda_exit(reconciler.kicker_handler, _DEADLINE, None)

    error = f"{failing} 被限流"
    throttled = "An error occurred (ProvisionedThroughputExceededException) when calling the GetItem operation: slow down"
    causes = f"a：{throttled if a_check_fails else error}；b：{error}；c：{error}"
    # 回溯的帧随检出的目录与代码的改动而变，按 `_frames_elided` 换成一行
    assert typed(got._replace(out=_frames_elided(got.out))) == typed(LambdaExit(
        Raised(reconciler._RunsNotDone, "kicker: 1 个 run 这次没有处理完，稍后重试：run-1"), [
            f"deadline: run run-1 有 3 个 job 这一遍没有处置完，稍后重试：{causes}",
            f"deadline: run run-1 执行中的 job 没有全部处置完，先照常推进一次，这次调用最后会失败、稍后重试：{error}",
            "kicker: run run-1 advanced (not done)",
            "kicker: run run-1 这次没有处理完，这次调用最后会失败、稍后重试；同一批里别的 run 照常处理：",
            "Traceback (most recent call last):", _FRAMES, f"RuntimeError: {error}", ""],
        [], []))
    assert got.value.error.failed == ["run-1"]
    assert ticks == [1]
    # 列 task 抛出时替身没有列出；描述抛出时两个列表都已列过，描述发出一次
    listing = [{"cluster": "gherkai-cluster", "startedBy": "run-1", "desiredStatus": "RUNNING"},
               {"cluster": "gherkai-cluster", "startedBy": "run-1", "desiredStatus": "STOPPED"}]
    listed = [] if failing == "ListTasks" else listing
    tried = ([("ListTasks", listing[0])] if failing == "ListTasks" else
             [("ListTasks", listing[0]), ("ListTasks", listing[1]),
              ("DescribeTasks", {"cluster": "gherkai-cluster", "tasks": ["arn:task/a", "arn:task/b", "arn:task/c"]})])
    assert typed((attempts, fake_ecs.listed, fake_ecs.described, fake_ecs.stopped, fake_ecs.run_tasks)) == typed((
        tried, listed, [], [], []))
    # 没有写下退出记录；强制推进之后三个 job 仍在执行，没有读到事件，高水位记为 0
    assert [_events_log(cloud_env, sid).records() for sid in ("a", "b", "c")] == [[], [], []]
    assert typed(_runs_items(cloud_env)) == typed([meta_item, _expected_state_item(
        status="running", status_group="live", write_seq=3, claim_count=3, high_water_mark=0,
        jobs={sid: {"status": "running", "claimed_at": _CLAIMED, "claim_token": f"c1a{n}" * 4}
              for n, sid in enumerate(("a", "b", "c"), start=1)})])


# ---- 期限加 300 秒那一次：后端到期结束 ----

def _record_settles(monkeypatch) -> list:
    """包住 runtime 的处置入口，记下每次调用的处置目标与结果（判定只此一处，Lambda 不另写）。"""
    from gherkai_runtime import settle

    seen: list = []
    real = settle.settle_run

    def settle_run(target, run_id, **kw):
        result = real(target, run_id, **kw)
        seen.append((target, result))
        return result

    monkeypatch.setattr(settle, "settle_run", settle_run)
    return seen


def _overdue_settled_item(*, ended_at: str, skipped=()) -> dict:
    """期限加 300 秒那一次写成之后 runs 表里的 STATE 条目：a 在 `_CLAIMED` 被认领、记 aborted，skipped 里的没有启动、记 skipped，说明
    都是已过期限加 300 秒的那一行；认领一次、结束写一次，写入序号是 2，认领标记随结束写去掉。"""
    jobs = {"a": {"status": "aborted", "claimed_at": _CLAIMED, "message": "这个 run 已超过允许运行的时间，job 没有结果（已记为已结束）"}}
    jobs.update({sid: {"status": "skipped", "message": "这个 run 已超过允许运行的时间，job 没有启动（已记为已结束）"} for sid in skipped})
    return _expected_state_item(status="aborted", status_group="aborted", write_seq=2, claim_count=1, jobs=jobs, ended_at=ended_at,
                                message="已超过允许运行的时间（已记为已结束）")


def _backend_settle_result(outcome, reason, *, deadline: _dt.datetime | None, definition=None, report_written: bool | None = None):
    """后端到期结束的一次处置结果：云端没有边界检查与锁，那几项为 None；没有原异常。definition 缺省是读得出。"""
    from gherkai_runtime import settle

    return settle.SettleResult(run_id="run-1", outcome=outcome, reason=reason,
                               definition=settle.DefinitionRead.READABLE if definition is None else definition, deadline=deadline,
                               definition_error=None, state_error=None, boundary=None, lock=None, lock_error=None,
                               report_written=report_written, report_missing=None)


def _observed_stop(reason: str) -> LambdaExit:
    """run-1 里 a 的 task 以退出码 143 停下、STOPPED 事件带回停止原因 reason（ECS 把 StopTask 给的原因原样带回）时，退出观察者这一次
    调用的整份出口。"""
    return lambda_exit(exit_observer.handler, {"detail": dict(_stopped_detail("run-1", "a", 143), stoppedReason=reason)}, None)


# 清扫停下的 task 退出之后退出观察者这一次调用的整份出口：STOPPED 事件带回的是清扫给的停止原因，这次退出不记为超时
_SWEEP_STOP_OBSERVED = LambdaExit(
    {"ok": True, "run_id": "run-1", "scope_id": "a", "exit_code": 143, "timed_out": False, "reason": None, "exited_at": None},
    ["exit_observer: task_exited run=run-1 scope=a exit=143 timed_out=False exited_at=None"], [], [])

# 期限加 300 秒那一次写成之后、清扫之前桶里的报告入口页（a 记 aborted、b 记 skipped）
_OVERDUE_REPORT_INDEX = (
    "<!doctype html>\n"
    "<html lang=\"zh\"><head><meta charset=\"utf-8\">\n"
    "<title>运行报告 run-1</title>\n"
    "<style>\n"
    "  body { font: 14px/1.5 -apple-system, system-ui, sans-serif; margin: 2rem; color: #1f2328; }\n"
    "  h1 { font-size: 1.2rem; }\n"
    "  h2 { font-size: 1rem; margin: 1.4rem 0 .5rem; }\n"
    "  .summary { padding: .6rem .9rem; border-left: 4px solid #8250df; background: #f6f8fa; margin: 1rem 0; }\n"
    "  .status { font-weight: 700; color: #8250df; text-transform: uppercase; }\n"
    "  .job { margin: .8rem 0; padding: .5rem .8rem; border: 1px solid #e1e4e8; border-radius: 6px; }\n"
    "  .jobhd b { text-transform: uppercase; font-size: .85em; }\n"
    "  .jobmeta { color: #57606a; font-size: .85em; margin: .2rem 0 .3rem 1.1rem; }\n"
    "  ul.scns, ul.steps { list-style: none; padding-left: 1.1rem; margin: .2rem 0; }\n"
    "  ul.steps { padding-left: 1.6rem; }\n"
    "  ul.scns li, ul.steps li { padding: .15rem 0; }\n"
    "  .scn { color: #1f2328; }\n"
    "  .stp { color: #57606a; }\n"
    "  .t { color: #8c959f; font-size: .85em; }\n"
    "  .votes { color: #0969da; font-size: .85em; }\n"
    "  .err { color: #cf222e; font-size: .85em; }\n"
    "  .note { color: #57606a; font-size: .85em; }\n"
    "  .taint { color: #9a6700; font-size: .85em; }\n"
    "  ul.refs { list-style: none; padding: 0; }\n"
    "  ul.refs li { padding: .35rem 0; border-bottom: 1px solid #eee; }\n"
    "  .dot { display: inline-block; width: .6rem; height: .6rem; border-radius: 50%; margin-right: .5rem; vertical-align: middle; }\n"
    "  .eng { color: #57606a; }\n"
    "  .kind { color: #8250df; font-size: .85em; }\n"
    "  code { background: #eff1f3; padding: .1rem .3rem; border-radius: 4px; }\n"
    "  .empty { color: #57606a; }\n"
    "  /* 判定明细树 ↔ 产物列表的双向关联：\U0001f4ce（树→产物）、↑（产物→树），点击平滑滚动 + 高亮落点 */\n"
    "  .clip, .uplink { text-decoration: none; font-size: .85em; }\n"
    "  .clip { color: #8250df; }\n"
    "  .uplink { color: #57606a; }\n"
    "  html { scroll-behavior: smooth; }\n"
    "  :target { background: #fff8c5; border-radius: 4px; box-shadow: 0 0 0 4px #fff8c5; }\n"
    "</style></head>\n"
    "<body>\n"
    "<h1>运行报告</h1>\n"
    "<div class=\"summary\">\n"
    "  <div>run_id: <code>run-1</code></div>\n"
    "  <div>总状态: <span class=\"status\">aborted</span> · 墙钟 ? · 成本 —</div>\n"
    "  <div>说明: 已超过允许运行的时间（已记为已结束）</div>\n"
    "</div>\n"
    "<h2>判定明细（0 job，另有 2 job 没有判定明细）</h2>\n"
    "<div class=\"job\"><div class=\"jobhd\"><span class=\"dot\" style=\"background:#8250df\"></span><code>a</code> <b>aborted</b>"
    " <span class=\"note\">这个 run 已超过允许运行的时间，job 没有结果（已记为已结束）</span></div></div>\n"
    "<div class=\"job\"><div class=\"jobhd\"><span class=\"dot\" style=\"background:#8c959f\"></span><code>b</code> <b>skipped</b>"
    " <span class=\"note\">这个 run 已超过允许运行的时间，job 没有启动（已记为已结束）</span></div></div>\n"
    "<h2>报告产物（0）——引擎原生产物 + 每个 AI 步骤的证据</h2>\n"
    "<p class=\"empty\">本次 run 无报告产物（纯确定性步骤既不产引擎报告、也不产 AI 步骤证据；判定明细见上）。</p>\n"
    "</body></html>\n")


def test_the_overdue_timer_ends_a_run_past_its_deadline_plus_five_minutes_and_sweeps_after_the_report(
        cloud_env, fake_ecs, monkeypatch):
    """后端到期结束（ADR 0054 决策九第 1 条「期限加 300 秒那一次」）：过闸之后调 runtime 的处置，处置目标是云端形态（没有本机 run 目录）；
    已过期限加 300 秒的 run 由结束写结束：执行中的 job 记 aborted、没有启动的记 skipped，说明取结束写说明表里「已过期限加 300 秒（含
    云端后端到期）」那一行；写成之后生成报告，再清扫（第 2 条③，清扫列 task 的那一刻报告已在桶里）。不推进、不装配起 task 用的部分。"""
    import boto3
    from gherkai_runtime import compose, settle

    # 墙钟固定在 10:10:00，期限是那之前 400 秒（10:03:20）：写下的结束时刻与处置读到的期限由此固定
    monkeypatch.setattr(compose, "now", lambda: _dt.datetime.fromisoformat("2026-11-08T10:10:00+00:00"))
    _seed_claimed_run(cloud_env, ["a"], pending=["b"], deadline_at=_iso_ago(400))
    before = _runs_items(cloud_env)
    fake_ecs.add("arn:task/a")
    _forbid_advancing(monkeypatch)
    settles = _record_settles(monkeypatch)
    s3 = boto3.client("s3", region_name="us-east-1")
    reports_at_sweep: list[dict] = []
    real_list = fake_ecs.list_tasks

    def list_tasks(**kw):
        reports_at_sweep.append(_report_bytes(s3))
        return real_list(**kw)

    fake_ecs.list_tasks = list_tasks

    assert typed(lambda_exit(reconciler.kicker_handler, _OVERDUE, None)) == typed(LambdaExit({"ok": True, "runs": ["run-1"]}, [
        "overdue: run run-1 已超过允许运行的时间再过 5 分钟仍未结束，后端把它记为已结束；报告已生成",
        "sweep: run run-1：停掉仍在执行的 1 个 task"], [], []))

    [(target, result)] = settles
    assert target.run_dirs is None
    assert typed(result) == typed(_backend_settle_result(
        settle.Outcome.SETTLED, settle.Reason.PAST_DEADLINE, deadline=_dt.datetime(2026, 11, 8, 10, 3, 20, tzinfo=_dt.timezone.utc),
        report_written=True))
    assert typed(_runs_items(cloud_env)) == typed([before[0], _overdue_settled_item(ended_at="2026-11-08T10:10:00+00:00",
                                                                                    skipped=("b",))])
    # 清扫列 task 的那一刻报告已在桶里，写的是结束写之后的结果
    assert [sorted(report) for report in reports_at_sweep] == [["reports/run-1/index.html", "reports/run-1/manifest.json"]]
    [at_sweep] = reports_at_sweep
    assert (json_doc(at_sweep["reports/run-1/manifest.json"].decode("utf-8"), end=""),
            at_sweep["reports/run-1/index.html"].decode("utf-8")) == (
        {"schema_version": 1, "run_id": "run-1", "created_at": "2026-11-08T10:10:00+00:00", "report_index": []}, _OVERDUE_REPORT_INDEX)
    assert typed((fake_ecs.listed, fake_ecs.described, fake_ecs.stopped, fake_ecs.run_tasks)) == typed((
        [_SWEEP_LIST[2]], [], [_sweep_stop("arn:task/a")[2]], []))
    [stop] = fake_ecs.stopped
    assert typed(_observed_stop(stop["reason"])) == typed(_SWEEP_STOP_OBSERVED)


def test_the_overdue_timer_arriving_before_its_time_waits_and_settles_once_more(cloud_env, fake_ecs, monkeypatch):
    """处置的结果是还在期限加 300 秒之内时（触发早于文档精度），按「到点的处理」等待之后再处置一次（ADR 0054 决策九第 1 条）：等到严格晚于
    期限加 300 秒（等满 20 秒恰好读到那个时刻，再等一个固定的短时长），第二次处置写成；等待期间没有改写记录、没有停 task。"""
    import types

    from gherkai_runtime import compose, settle

    _seed_claimed_run(cloud_env, ["a"])
    fake_ecs.add("arn:task/a")
    settles = _record_settles(monkeypatch)
    before = _runs_items(cloud_env)
    during: list[tuple] = []
    clock = _Clock("2026-11-08T10:06:40+00:00",
                   during_sleep=lambda: during.append((_runs_items(cloud_env), list(fake_ecs.stopped))))
    monkeypatch.setattr(compose, "now", clock.now)
    monkeypatch.setattr(reconciler, "time", types.SimpleNamespace(sleep=clock.sleep))

    assert typed(lambda_exit(reconciler.kicker_handler, _OVERDUE, None)) == typed(LambdaExit({"ok": True, "runs": ["run-1"]}, [
        "overdue-wait: run=run-1 定时触发早于允许运行的时间再过 5 分钟的时刻 20.0 秒，等到那时再处理",
        "overdue-wait: run=run-1 读到的时刻恰好是允许运行的时间再过 5 分钟的时刻、还没有过，再等 1 秒",
        "overdue: run run-1 已超过允许运行的时间再过 5 分钟仍未结束，后端把它记为已结束；报告已生成",
        "sweep: run run-1：停掉仍在执行的 1 个 task"], [], []))

    deadline = _dt.datetime(2026, 11, 8, 10, 2, tzinfo=_dt.timezone.utc)
    assert typed([r for _, r in settles]) == typed([
        _backend_settle_result(settle.Outcome.SKIPPED, settle.Reason.WITHIN_DEADLINE, deadline=deadline),
        _backend_settle_result(settle.Outcome.SETTLED, settle.Reason.PAST_DEADLINE, deadline=deadline, report_written=True)])
    assert typed(clock.slept) == typed([20.0, 1.0])
    assert typed(during) == typed([(before, []), (before, [])])
    assert typed(_runs_items(cloud_env)) == typed([before[0], _overdue_settled_item(ended_at="2026-11-08T10:07:01+00:00")])
    assert typed((fake_ecs.listed, fake_ecs.described, fake_ecs.stopped, fake_ecs.run_tasks)) == typed((
        [_SWEEP_LIST[2]], [], [_sweep_stop("arn:task/a")[2]], []))
    [stop] = fake_ecs.stopped
    assert typed(_observed_stop(stop["reason"])) == typed(_SWEEP_STOP_OBSERVED)


def test_the_overdue_timer_that_cannot_wait_long_enough_settles_and_sweeps_nothing(cloud_env, fake_ecs, monkeypatch):
    """额度用完仍未过期限加 300 秒的这一次不处置（ADR 0054 决策九第 1 条「到点的处理」），也不清扫：清扫要先确认已过那个时刻（第 2 条②）。"""
    import types

    from gherkai_runtime import compose, settle

    _seed_claimed_run(cloud_env, ["a"])
    fake_ecs.add("arn:task/a")
    settles = _record_settles(monkeypatch)
    before = _runs_items(cloud_env)
    clock = _Clock("2026-11-08T10:05:00+00:00")  # 比期限加 300 秒早 2 分钟
    monkeypatch.setattr(compose, "now", clock.now)
    monkeypatch.setattr(reconciler, "time", types.SimpleNamespace(sleep=clock.sleep))

    assert typed(lambda_exit(reconciler.kicker_handler, _OVERDUE, None)) == typed(LambdaExit({"ok": True, "runs": ["run-1"]}, [
        "overdue-skip: run=run-1 离允许运行的时间再过 5 分钟的时刻还有 120 秒，早于定时服务承诺的触发精度；"
        "本次不把它记为已结束、也不停它的 task，留给之后的调用"], [], []))

    assert typed([r for _, r in settles]) == typed([_backend_settle_result(
        settle.Outcome.SKIPPED, settle.Reason.WITHIN_DEADLINE, deadline=_dt.datetime(2026, 11, 8, 10, 2, tzinfo=_dt.timezone.utc))])
    assert typed((clock.slept, _runs_items(cloud_env))) == typed(([], before))
    assert (fake_ecs.listed, fake_ecs.described, fake_ecs.stopped, fake_ecs.run_tasks) == ([], [], [], [])


class _RemainingMs:
    """Lambda 调用的 context：只给剩余时间（毫秒）。"""

    def __init__(self, ms: int) -> None:
        self._ms = ms

    def get_remaining_time_in_millis(self) -> int:
        return self._ms


@pytest.mark.parametrize("state", ["readable", "unreadable"])
def test_the_overdue_timer_waits_no_longer_than_the_invocation_has_time_left(cloud_env, fake_ecs, monkeypatch, state):
    """期限加 300 秒那一次的等待另受本次调用剩余时间的约束（ADR 0034「job timeout」节「到点不早于 deadline」条②、ADR 0033 资源清单 12.）：
    经 kicker 入口投递，触发早于期限加 300 秒 12 秒，本次调用剩余 70 秒，减去之后结束写、报告与清扫的预留（60 秒）只够等 10 秒，所以这一次
    不等待、不处置、不清扫。运行态读得出与读不出（按头里的期限确认时刻）两支相同。漏传这层约束时它会等满 12 秒，余下不到一分钟里还要做
    第二次处置、结束写、报告与清扫。"""
    import types

    from gherkai_runtime import compose, settle

    _seed_claimed_run(cloud_env, ["a"])  # 期限 10:02:00，期限加 300 秒是 10:07:00
    if state == "unreadable":
        _corrupt_state(cloud_env, status="unknown-status")
    fake_ecs.add("arn:task/a")
    settles = _record_settles(monkeypatch)
    before = _runs_items(cloud_env)
    clock = _Clock("2026-11-08T10:06:48+00:00")
    monkeypatch.setattr(compose, "now", clock.now)
    monkeypatch.setattr(reconciler, "time", types.SimpleNamespace(sleep=clock.sleep))
    context = _RemainingMs(int((reconciler._OVERDUE_HANDLING_RESERVE_S + 10) * 1000))

    unreadable = ["skip: run run-1 的运行状态记录读不出，不推进、不改写：读取运行状态表 gherkai-runs 里 run run-1 的状态记录时发现run 级状态"
                  "缺失或不是认得的状态值，记录读不出，这次没有改写它。"]
    assert typed(lambda_exit(reconciler.kicker_handler, _OVERDUE, context)) == typed(LambdaExit({"ok": True, "runs": ["run-1"]}, [
        *(unreadable if state == "unreadable" else []),
        "overdue-skip: run=run-1 离允许运行的时间再过 5 分钟的时刻还有 12 秒，本次调用剩余的时间只够等 10 秒；"
        "本次不把它记为已结束、也不停它的 task，留给之后的调用"], [], []))

    assert clock.slept == []
    assert typed([r for _, r in settles]) == typed([] if state == "unreadable" else [_backend_settle_result(
        settle.Outcome.SKIPPED, settle.Reason.WITHIN_DEADLINE, deadline=_dt.datetime(2026, 11, 8, 10, 2, tzinfo=_dt.timezone.utc))])
    assert typed(_runs_items(cloud_env)) == typed(before)
    assert (fake_ecs.listed, fake_ecs.described, fake_ecs.stopped, fake_ecs.run_tasks) == ([], [], [], [])


def _before_the_settle(monkeypatch, hook) -> list:
    """包住 runtime 的处置入口：第一次处置之前先执行 hook（过闸之后、处置之前插入别的一方的写），记下每次处置的结果。"""
    from gherkai_runtime import settle

    results: list = []
    real = settle.settle_run

    def settle_run(target, run_id, **kw):
        if not results:
            hook()
        result = real(target, run_id, **kw)
        results.append(result)
        return result

    monkeypatch.setattr(settle, "settle_run", settle_run)
    return results


_SETTLE_FOUND_IT_UNREADABLE = "overdue: run run-1 的运行状态记录读不出，没有改写它"
_SWEPT_A = "sweep: run run-1：停掉仍在执行的 1 个 task"


@pytest.mark.parametrize("now, slept, out", [
    # 早 10 秒：等过期限加 300 秒之后清扫
    ("2026-11-08T10:06:50+00:00", [10.0, 1.0], [
        _SETTLE_FOUND_IT_UNREADABLE, "overdue-wait: run=run-1 定时触发早于允许运行的时间再过 5 分钟的时刻 10.0 秒，等到那时再处理",
        "overdue-wait: run=run-1 读到的时刻恰好是允许运行的时间再过 5 分钟的时刻、还没有过，再等 1 秒", _SWEPT_A]),
    # 早 2 分钟：超出等待上界，这一次不清扫
    ("2026-11-08T10:05:00+00:00", [], [
        _SETTLE_FOUND_IT_UNREADABLE, "overdue-skip: run=run-1 离允许运行的时间再过 5 分钟的时刻还有 120 秒，早于定时服务承诺的触发精度；"
                                     "本次不把它记为已结束、也不停它的 task，留给之后的调用"]),
    # 已过：不等待，清扫
    ("2026-11-08T10:07:01+00:00", [], [_SETTLE_FOUND_IT_UNREADABLE, _SWEPT_A]),
], ids=["early-by-seconds", "early-by-minutes", "past"])
def test_the_overdue_timer_confirms_the_time_before_sweeping_a_run_whose_state_became_unreadable(cloud_env, fake_ecs,
                                                                                               monkeypatch, now,
                                                                                               slept, out):
    """处置的结果不是写成、已结束、也不是还在期限加 300 秒之内时（这里是运行态读不出），处置不读时钟，是否已过期限加 300 秒由这一次另行
    确认，确认之后才清扫（ADR 0054 决策九第 1 条「期限加 300 秒那一次」、第 2 条②）。交错用钩子固定：过闸之后、处置之前运行态被改坏。
    等待期间不停 task；不确认就清扫时，提前到达的触发会停掉还在允许时间内执行的 task。经 kicker_handler 收到 {run_id, run_timer: overdue}
    进入，组合根墙钟与等待由 `_Clock` 固定。这一次调用的出口整份比对：返回值，日志恰为处置读不出那一行、等待或不等待的说明与清扫一行
    （不清扫时没有）；ECS 一侧的调用整份比对：清扫时只有列出 run-1 运行中的 task 与停掉 a 的那一个，不清扫时没有任何调用。处置的调用
    由钩子包住、不在 handler 的调用记录里，所以调用只在 ECS 的边界上比。"""
    import types

    from gherkai_runtime import compose, settle

    _seed_claimed_run(cloud_env, ["a"])  # 期限加 300 秒是 10:07:00
    fake_ecs.add("arn:task/a")
    results = _before_the_settle(monkeypatch, lambda: _corrupt_state(cloud_env, status="unknown-status"))
    stopped_during_wait: list[list] = []
    clock = _Clock(now, during_sleep=lambda: stopped_during_wait.append(list(fake_ecs.stopped)))
    monkeypatch.setattr(compose, "now", clock.now)
    monkeypatch.setattr(reconciler, "time", types.SimpleNamespace(sleep=clock.sleep))

    assert lambda_exit(_GATE_ENTRIES["overdue-timer"]) == LambdaExit({"ok": True, "runs": ["run-1"]}, out, [], [])

    assert [r.reason for r in results] == [settle.Reason.UNREADABLE]
    assert clock.slept == slept and stopped_during_wait == [[] for _ in slept]
    swept = out[-1] == _SWEPT_A
    assert (fake_ecs.listed, fake_ecs.described, fake_ecs.stopped, fake_ecs.run_tasks) == (
        [_SWEEP_LIST[2]] if swept else [], [], [_sweep_stop("arn:task/a")[2]] if swept else [], [])


@pytest.mark.parametrize("change, reason, basis", [
    # 别的格式写出：头顶层与 meta_json 里的记录格式版本都是别的（写出方两处一同写）
    (("version-newer", "copy-disagrees"), "other_version", "它由别的记录格式写出，不按后端的格式解读它的期限"),
    (("meta-json-broken",), "undetermined", "提交记录里读不出允许运行到什么时候"),
], ids=["other-format", "deadline-unreadable"])
def test_the_overdue_timer_does_not_sweep_when_the_settle_reads_no_deadline(cloud_env, fake_ecs, monkeypatch, change, reason,
                                                                            basis):
    """处置读到的提交记录不给期限时无从确认时刻，只记日志、不清扫，即使闸读到的期限早已过去（ADR 0054 决策九第 2 条②「时刻由读得出的
    期限算出」）。交错用钩子固定：过闸之后、处置之前提交记录被改成别的记录格式，或改得读不出期限。日志按读的结果选句：别的格式写出的
    说不解读，不说读不出。"""
    from gherkai_core.errors import DefinitionContractError, UnsupportedDefinitionSchema
    from gherkai_runtime import settle

    _seed_claimed_run(cloud_env, ["a"], deadline_at=_iso_ago(400))
    fake_ecs.add("arn:task/a")
    results = _before_the_settle(monkeypatch, lambda: [_change_head(cloud_env, case) for case in change])
    state_key = {"run_id": "run-1", "item_type": "STATE"}
    before = cloud_env["runs"].get_item(Key=state_key, ConsistentRead=True)["Item"]

    # 处置那一行与读提交记录的结果、读端的原异常，按读的结果分
    settled, definition, error = {
        "other_version": ("的提交记录由别的记录格式写出，没有改写它", settle.DefinitionRead.OTHER_VERSION,
                          Raised(UnsupportedDefinitionSchema, "提交记录的 run 记录格式版本是 3，本读端读写的是 2")),
        "undetermined": ("的提交记录里读不出允许运行到什么时候，没有改写它", settle.DefinitionRead.MALFORMED,
                         Raised(DefinitionContractError, "definition 不是合法的 JSON")),
    }[reason]

    assert typed(lambda_exit(reconciler.kicker_handler, _OVERDUE, None)) == typed(LambdaExit({"ok": True, "runs": ["run-1"]}, [
        f"overdue: run run-1 {settled}",
        f"overdue: run run-1 无从确认是否已过允许运行的时间再过 5 分钟（{basis}），不停它的 task"], [], []))

    # 读端的原异常另按确切类型与整句比
    assert typed([(dataclasses.replace(r, definition_error=None), Raised.of(r.definition_error)) for r in results]) == typed([(
        _backend_settle_result(settle.Outcome.SKIPPED, settle.Reason(reason), deadline=None, definition=definition), error)])
    assert typed(cloud_env["runs"].get_item(Key=state_key, ConsistentRead=True)["Item"]) == typed(before)  # 运行态没有改写
    assert (fake_ecs.listed, fake_ecs.described, fake_ecs.stopped, fake_ecs.run_tasks) == ([], [], [], [])


def test_the_overdue_timer_that_finds_the_run_ended_after_the_gate_sweeps_at_once(cloud_env, fake_ecs, monkeypatch):
    """处置读到已结束即当场清扫（ADR 0054 决策九第 2 条③），不等确认时刻：结束了的 run 不论何时都按③清扫。交错用钩子固定：过闸之后、处置
    之前别的写方结束了这个 run，这时离期限加 300 秒还有 2 分钟。"""
    from gherkai_core.run_status import RUN_ENDINGS
    from gherkai_runtime import settle

    store = _seed_claimed_run(cloud_env, ["a"])
    fake_ecs.add("arn:task/a")
    results = _before_the_settle(monkeypatch, lambda: store.end_run("run-1", RUN_ENDINGS["settle-past-deadline"],
                                                                    ended_at="2026-11-08T10:05:00+00:00"))
    clock = _Clock("2026-11-08T10:05:00+00:00")

    reconciler._on_overdue("run-1", reconciler._backend(), now_fn=clock.now, sleep_fn=clock.sleep)

    assert [r.reason for r in results] == [settle.Reason.ALREADY_FINISHED]
    assert clock.slept == []
    _assert_swept_once(fake_ecs, stopped=["arn:task/a"])


def test_the_overdue_timer_reads_a_run_ended_with_a_damaged_rest_before_its_end_write_as_ended(cloud_env, fake_ecs,
                                                                                              monkeypatch):
    """处置读运行态之后、结束写之前，记录被改成 run 级状态已是终态而其余部分解析不了（别的写方先结束了这个 run，之后记录被改坏）：结束写
    按已结束写不成、不改记录，重读按 run 级状态读出已结束（ADR 0054 决策六末条），处置给出已结束；当场清扫（第 2 条③），不按读不出的
    记录走确认之后再清扫的那一路；记录与之前相同。交错用钩子固定在结束写入口上。这里的墙钟已过期限加 300 秒，读到已结束时不等确认时刻
    这一点由 `test_the_overdue_timer_that_finds_the_run_ended_after_the_gate_sweeps_at_once` 核。"""
    import types

    from gherkai_runtime import compose, settle

    # 墙钟固定在 10:10:00，期限是那之前 400 秒（10:03:20）：处置读到的期限由此固定
    monkeypatch.setattr(compose, "now", lambda: _dt.datetime.fromisoformat("2026-11-08T10:10:00+00:00"))
    _seed_claimed_run(cloud_env, ["a"], deadline_at=_iso_ago(400))
    fake_ecs.add("arn:task/a")
    settles = _record_settles(monkeypatch)
    state_key = {"run_id": "run-1", "item_type": "STATE"}
    damaged: list[dict] = []
    real_end_run = DynamoDBRunStore.end_run

    def end_run(self, run_id, ending, *, ended_at):
        if not damaged:
            item = cloud_env["runs"].get_item(Key=state_key, ConsistentRead=True)["Item"]
            item.pop("jobs")
            item.update(status="aborted", status_group="aborted")
            cloud_env["runs"].put_item(Item=item)
            damaged.append(cloud_env["runs"].get_item(Key=state_key, ConsistentRead=True)["Item"])
        return real_end_run(self, run_id, ending, ended_at=ended_at)

    monkeypatch.setattr(DynamoDBRunStore, "end_run", end_run)
    slept: list[float] = []
    monkeypatch.setattr(reconciler, "time", types.SimpleNamespace(sleep=slept.append))

    assert typed(lambda_exit(reconciler.kicker_handler, _OVERDUE, None)) == typed(LambdaExit({"ok": True, "runs": ["run-1"]}, [
        "overdue: run run-1 已结束，没有再把它记为已结束", "sweep: run run-1：停掉仍在执行的 1 个 task"], [], []))

    assert typed([r for _, r in settles]) == typed([_backend_settle_result(
        settle.Outcome.SKIPPED, settle.Reason.ALREADY_FINISHED, deadline=_dt.datetime(2026, 11, 8, 10, 3, 20, tzinfo=_dt.timezone.utc))])
    # 钩子改坏记录恰好一次，之后记录与改坏的那一刻相同
    assert typed([cloud_env["runs"].get_item(Key=state_key, ConsistentRead=True)["Item"]]) == typed(damaged)
    assert slept == []
    assert typed((fake_ecs.listed, fake_ecs.described, fake_ecs.stopped, fake_ecs.run_tasks)) == typed((
        [_SWEEP_LIST[2]], [], [_sweep_stop("arn:task/a")[2]], []))
    [stop] = fake_ecs.stopped
    assert typed(_observed_stop(stop["reason"])) == typed(_SWEEP_STOP_OBSERVED)


def test_the_overdue_timer_sweeps_at_once_after_the_advancer_ended_the_run_first(cloud_env, fake_ecs, monkeypatch):
    """后端到期结束的结束写与推进器的终态写交错（ADR 0054 决策九第 1 条「两次的先后与重复」，处置由写入序号裁定）。交错用钩子固定：过闸
    之后、处置之前，最后一个 job 的退出事件带起推进，推进器写下终态、生成报告并清扫；处置随后读到已结束，当场清扫，记录与报告保持推进器
    写下的结果。"""
    import types

    import boto3
    from gherkai_core import named_details
    from gherkai_core.adapters.event_log import DdbEventLog
    from gherkai_runtime import compose, settle

    # 墙钟先固定在 10:10:00，期限是那之前 400 秒（10:03:20）：推进器写下的结束时刻与处置读到的期限由此固定。推进器做完之后墙钟走到
    # 10:10:01：处置若再生成一遍报告，报告里的生成时刻与推进器那一份不同。判定明细的标识由 `named_details.secrets` 固定
    clock = [_dt.datetime.fromisoformat("2026-11-08T10:10:00+00:00")]
    monkeypatch.setattr(compose, "now", lambda: clock[0])
    monkeypatch.setattr(named_details, "secrets", types.SimpleNamespace(token_hex=lambda nbytes: "5eed" * (nbytes // 2)))
    _seed_claimed_run(cloud_env, ["a"], deadline_at=_iso_ago(400))
    meta_item = _runs_items(cloud_env)[0]
    fake_ecs.add("arn:task/a")
    s3 = boto3.client("s3", region_name="us-east-1")
    after_the_advancer: list = []

    def the_advancer_ends_the_run_first():
        DdbEventLog(cloud_env["events_client"], _EVENTS_TABLE, "run-1", ["a"]).record_exit("a", 0)
        # 插在这一次调用之中执行：它写出的各行落在这一次调用的出口里，返回值在这里比
        after_the_advancer.append((outcome(reconciler.handler, {"Records": [_exit_stream_record("run-1", "a")]}, None),
                                   _runs_items(cloud_env), _report_bytes(s3)))
        clock[0] = _dt.datetime.fromisoformat("2026-11-08T10:10:01+00:00")

    results = _before_the_settle(monkeypatch, the_advancer_ends_the_run_first)

    assert typed(lambda_exit(reconciler.kicker_handler, _OVERDUE, None)) == typed(LambdaExit({"ok": True, "runs": ["run-1"]}, [
        "reconciler: run run-1 done + committed", "sweep: run run-1：停掉仍在执行的 1 个 task",
        "overdue: run run-1 已结束，没有再把它记为已结束", "sweep: run run-1：没有列出仍在执行的 task"], [], []))

    [(returned, runs_after, report_after)] = after_the_advancer
    assert typed(returned) == typed({"ok": True, "runs": ["run-1"]})
    # 推进器写下的终态：a 退出了而没有报完结果，记 error，点名那一份判定明细
    assert typed(runs_after) == typed([meta_item, _expected_state_item(
        status="error", status_group="error", write_seq=2, claim_count=1, high_water_mark=0, ended_at="2026-11-08T10:10:00+00:00",
        jobs={"a": {"status": "error", "claimed_at": _CLAIMED, "result_id": "5eed5eed5eed5eed"}})])
    assert sorted(report_after) == ["reports/run-1/index.html", "reports/run-1/jobs/5eed5eed5eed5eed.json",
                                    "reports/run-1/manifest.json"]
    assert typed(results) == typed([_backend_settle_result(
        settle.Outcome.SKIPPED, settle.Reason.ALREADY_FINISHED, deadline=_dt.datetime(2026, 11, 8, 10, 3, 20, tzinfo=_dt.timezone.utc))])
    assert typed((_runs_items(cloud_env), _report_bytes(s3))) == typed((runs_after, report_after))
    # 推进器与处置之后各清扫一次，a 的 task 在推进器那一次停下
    assert typed((fake_ecs.listed, fake_ecs.described, fake_ecs.stopped, fake_ecs.run_tasks)) == typed((
        [_SWEEP_LIST[2], _SWEEP_LIST[2]], [], [_sweep_stop("arn:task/a")[2]], []))


def test_the_overdue_timer_sweeps_once_confirmed_even_if_the_clock_turns_back_before_it_settles_again(cloud_env, fake_ecs,
                                                                                                       monkeypatch):
    """等待已确认过期限加 300 秒（读到了严格晚于它的墙钟）之后，第二次处置读到被回拨的时钟、仍判在那之内：这一次不改写记录，但已确认过
    时刻，按第 2 条②清扫一次（ADR 0054 决策九第 2 条「其余确认已过期限加 300 秒的按②」）。"""
    import types

    from gherkai_runtime import compose

    _seed_claimed_run(cloud_env, ["a"])
    fake_ecs.add("arn:task/a")
    t = _dt.datetime.fromisoformat
    readings = [t("2026-11-08T10:06:50+00:00"),   # 第一次处置的判定：在期限加 300 秒之内
                t("2026-11-08T10:06:50+00:00"),   # 等待开始时读一次：差 10 秒
                t("2026-11-08T10:07:01+00:00"),   # 等完读到已过
                t("2026-11-08T10:06:59+00:00")]   # 第二次处置的判定：时钟被回拨
    slept: list[float] = []
    before = _runs_items(cloud_env)
    monkeypatch.setattr(compose, "now", lambda: readings.pop(0))
    monkeypatch.setattr(reconciler, "time", types.SimpleNamespace(sleep=slept.append))

    assert typed(lambda_exit(reconciler.kicker_handler, _OVERDUE, None)) == typed(LambdaExit({"ok": True, "runs": ["run-1"]}, [
        "overdue-wait: run=run-1 定时触发早于允许运行的时间再过 5 分钟的时刻 10.0 秒，等到那时再处理",
        "overdue: run run-1 等待之后读到的时刻仍未过允许运行的时间再过 5 分钟（等待期间系统时钟被回拨），这一次没有把它记为已结束",
        "sweep: run run-1：停掉仍在执行的 1 个 task"], [], []))

    assert typed((readings, slept)) == typed(([], [10.0]))
    assert typed(_runs_items(cloud_env)) == typed(before)
    assert typed((fake_ecs.listed, fake_ecs.described, fake_ecs.stopped, fake_ecs.run_tasks)) == typed((
        [_SWEEP_LIST[2]], [], [_sweep_stop("arn:task/a")[2]], []))
    [stop] = fake_ecs.stopped
    assert typed(_observed_stop(stop["reason"])) == typed(_SWEEP_STOP_OBSERVED)


def test_two_overdue_invocations_at_once_end_the_run_once(cloud_env, fake_ecs, monkeypatch):
    """Scheduler 至少投递一次，同一次触发可能到达两次（ADR 0054 决策九第 1 条「两次的先后与重复」）：处置由写入序号裁定、只有一方写成。
    交错用钩子固定：第一次调用过闸之后、处置之前，第二次调用整个做完（写成、生成报告、清扫）；第一次的处置随后读到已结束，按已结束当场
    清扫，记录与报告保持第二次写下的结果。"""
    import boto3
    from gherkai_runtime import compose, settle

    # 墙钟先固定在 10:10:00，期限是那之前 400 秒（10:03:20）：写下的结束时刻与处置读到的期限由此固定。第二次调用做完之后墙钟走到
    # 10:10:01：第一次的处置若再生成一遍报告，报告里的生成时刻与第二次写下的那一份不同
    clock = [_dt.datetime.fromisoformat("2026-11-08T10:10:00+00:00")]
    monkeypatch.setattr(compose, "now", lambda: clock[0])
    _seed_claimed_run(cloud_env, ["a"], deadline_at=_iso_ago(400))
    meta_item = _runs_items(cloud_env)[0]
    fake_ecs.add("arn:task/a")
    s3 = boto3.client("s3", region_name="us-east-1")
    real = settle.settle_run
    results: list = []
    after_the_second: list = []

    def settle_run(target, run_id, **kw):
        if not results and not after_the_second:
            after_the_second.append(None)
            # 第二次调用插在这里整个做完：它写出的各行落在第一次调用的出口里，返回值在这里比
            returned = outcome(reconciler.kicker_handler, _OVERDUE, None)
            after_the_second[0] = (returned, _runs_items(cloud_env), _report_bytes(s3))
            clock[0] = _dt.datetime.fromisoformat("2026-11-08T10:10:01+00:00")
        result = real(target, run_id, **kw)
        results.append(result)
        return result

    monkeypatch.setattr(settle, "settle_run", settle_run)

    # 前两行出自插在处置之前的第二次调用，后两行是第一次调用自己的
    assert typed(lambda_exit(reconciler.kicker_handler, _OVERDUE, None)) == typed(LambdaExit({"ok": True, "runs": ["run-1"]}, [
        "overdue: run run-1 已超过允许运行的时间再过 5 分钟仍未结束，后端把它记为已结束；报告已生成",
        "sweep: run run-1：停掉仍在执行的 1 个 task",
        "overdue: run run-1 已结束，没有再把它记为已结束", "sweep: run run-1：没有列出仍在执行的 task"], [], []))

    returned, runs_after_second, report_after_second = after_the_second[0]
    assert typed(returned) == typed({"ok": True, "runs": ["run-1"]})
    deadline = _dt.datetime(2026, 11, 8, 10, 3, 20, tzinfo=_dt.timezone.utc)
    assert typed(results) == typed([
        _backend_settle_result(settle.Outcome.SETTLED, settle.Reason.PAST_DEADLINE, deadline=deadline, report_written=True),
        _backend_settle_result(settle.Outcome.SKIPPED, settle.Reason.ALREADY_FINISHED, deadline=deadline)])
    assert typed(runs_after_second) == typed([meta_item, _overdue_settled_item(ended_at="2026-11-08T10:10:00+00:00")])
    assert sorted(report_after_second) == ["reports/run-1/index.html", "reports/run-1/manifest.json"]
    assert typed((_runs_items(cloud_env), _report_bytes(s3))) == typed((runs_after_second, report_after_second))
    # 两次各自当场清扫，a 的 task 在第二次调用那一次停下
    assert typed((fake_ecs.listed, fake_ecs.described, fake_ecs.stopped, fake_ecs.run_tasks)) == typed((
        [_SWEEP_LIST[2], _SWEEP_LIST[2]], [], [_sweep_stop("arn:task/a")[2]], []))


def test_when_the_overdue_timer_ends_the_run_first_the_deadline_timer_arriving_later_only_sweeps(cloud_env, fake_ecs,
                                                                                                monkeypatch):
    """两次是彼此独立的调用，先后没有保证（ADR 0054 决策九第 1 条「两次的先后与重复」）：期限加 300 秒那一次先结束了 run，期限那一次随后
    到达时过闸读到已结束、只清扫，不做到点停止、不推进；run 结束之后才列得出的 task 由它停下。"""
    import gherkai_core.reconcile as _cr
    from gherkai_runtime import compose

    # 墙钟固定在 10:10:00，期限是那之前 400 秒（10:03:20）：写下的结束时刻由此固定
    monkeypatch.setattr(compose, "now", lambda: _dt.datetime.fromisoformat("2026-11-08T10:10:00+00:00"))
    _seed_claimed_run(cloud_env, ["a"], deadline_at=_iso_ago(400))
    meta_item = _runs_items(cloud_env)[0]
    fake_ecs.add("arn:task/a")
    monkeypatch.setattr(_cr, "tick", lambda *a, **kw: pytest.fail("两次 run 级触发都不在这里推进"))
    assert typed(lambda_exit(reconciler.kicker_handler, _OVERDUE, None)) == typed(LambdaExit({"ok": True, "runs": ["run-1"]}, [
        "overdue: run run-1 已超过允许运行的时间再过 5 分钟仍未结束，后端把它记为已结束；报告已生成",
        "sweep: run run-1：停掉仍在执行的 1 个 task"], [], []))
    ended = [meta_item, _overdue_settled_item(ended_at="2026-11-08T10:10:00+00:00")]
    assert typed(_runs_items(cloud_env)) == typed(ended)
    assert typed((fake_ecs.listed, fake_ecs.described, fake_ecs.stopped, fake_ecs.run_tasks)) == typed((
        [_SWEEP_LIST[2]], [], [_sweep_stop("arn:task/a")[2]], []))

    fake_ecs.listed.clear()
    fake_ecs.stopped.clear()
    fake_ecs.add("arn:task/listed-late")
    assert typed(lambda_exit(reconciler.kicker_handler, _DEADLINE, None)) == typed(LambdaExit({"ok": True, "runs": ["run-1"]}, [
        "skip: run run-1 已结束，不再改写它的结果", "sweep: run run-1：停掉仍在执行的 1 个 task"], [], []))
    assert typed(_runs_items(cloud_env)) == typed(ended)
    assert typed((fake_ecs.listed, fake_ecs.described, fake_ecs.stopped, fake_ecs.run_tasks)) == typed((
        [_SWEEP_LIST[2]], [], [_sweep_stop("arn:task/listed-late")[2]], []))
    [stop] = fake_ecs.stopped
    assert typed(_observed_stop(stop["reason"])) == typed(_SWEEP_STOP_OBSERVED)


def test_the_overdue_timer_sweeps_a_run_whose_state_vanished_before_it_settled(cloud_env, fake_ecs, monkeypatch):
    """处置时这个名字下已没有 run（过闸之后运行态被删去）：与运行态不存在同一口径，清扫（ADR 0054 决策九第 2 条①）。交错用钩子固定：闸读
    过运行态与头之后、处置之前删去运行态。"""
    from gherkai_runtime import settle

    _seed_claimed_run(cloud_env, ["a"], deadline_at=_iso_ago(400))
    fake_ecs.add("arn:task/a")
    real = settle.settle_run

    def state_deleted_then_settle(target, run_id, **kw):
        cloud_env["runs"].delete_item(Key={"run_id": run_id, "item_type": "STATE"})
        return real(target, run_id, **kw)

    monkeypatch.setattr(settle, "settle_run", state_deleted_then_settle)
    assert typed(lambda_exit(reconciler.kicker_handler, _OVERDUE, None)) == typed(LambdaExit({"ok": True, "runs": ["run-1"]}, [
        "overdue: run run-1 的运行状态记录已不在，只停它仍在执行的 task", "sweep: run run-1：停掉仍在执行的 1 个 task"], [], []))
    assert typed((fake_ecs.listed, fake_ecs.described, fake_ecs.stopped, fake_ecs.run_tasks)) == typed((
        [_SWEEP_LIST[2]], [], [_sweep_stop("arn:task/a")[2]], []))
    [stop] = fake_ecs.stopped
    assert typed(_observed_stop(stop["reason"])) == typed(_SWEEP_STOP_OBSERVED)


def test_a_report_the_overdue_timer_cannot_write_is_logged_with_its_category(cloud_env, fake_ecs, monkeypatch):
    """报告是否生成是处置结果里的一项结构化事实，后端到期结束把没有生成的原因连同类别记进日志（ADR 0054 决策七「报告」）；处置照样算写成，
    照样清扫。"""
    from gherkai_runtime import compose, settle

    # 墙钟固定在 10:10:00，期限是那之前 400 秒（10:03:20）：写下的结束时刻由此固定
    monkeypatch.setattr(compose, "now", lambda: _dt.datetime.fromisoformat("2026-11-08T10:10:00+00:00"))
    _seed_claimed_run(cloud_env, ["a"], deadline_at=_iso_ago(400))
    meta_item = _runs_items(cloud_env)[0]
    fake_ecs.add("arn:task/a")

    def _boom(*a, **kw):
        raise RuntimeError("组装报告时出错")

    monkeypatch.setattr(settle, "generate_report_from_record", _boom)
    assert typed(lambda_exit(reconciler.kicker_handler, _OVERDUE, None)) == typed(LambdaExit({"ok": True, "runs": ["run-1"]}, [
        "overdue: run run-1 已超过允许运行的时间再过 5 分钟仍未结束，后端把它记为已结束；报告没有生成（other）：生成报告时出错：组装报告时出错",
        "sweep: run run-1：停掉仍在执行的 1 个 task"], [], []))
    assert typed(_runs_items(cloud_env)) == typed([meta_item, _overdue_settled_item(ended_at="2026-11-08T10:10:00+00:00")])
    assert typed((fake_ecs.listed, fake_ecs.described, fake_ecs.stopped, fake_ecs.run_tasks)) == typed((
        [_SWEEP_LIST[2]], [], [_sweep_stop("arn:task/a")[2]], []))
    [stop] = fake_ecs.stopped
    assert typed(_observed_stop(stop["reason"])) == typed(_SWEEP_STOP_OBSERVED)


def test_a_record_read_failure_while_settling_fails_the_overdue_invocation_without_a_sweep(cloud_env, fake_ecs, monkeypatch):
    """处置时读写记录失败：日志带上读写记录失败的类别（ADR 0054 决策八「读写记录失败的类别」），之后照旧让这次调用失败、由 AWS 的重试
    再调用（ADR 0054 决策九第 2 条「失败与批的隔离」）：没有改写记录，也不清扫（没有确认 run 怎样了）。故障放在 AWS 调用这一层：闸读头的
    那一次正常，处置读头的那一次被限流。"""
    import botocore.client
    from botocore.exceptions import ClientError

    _seed_claimed_run(cloud_env, ["a"], deadline_at=_iso_ago(400))
    fake_ecs.add("arn:task/a")
    before = _runs_items(cloud_env)
    real_call = botocore.client.BaseClient._make_api_call
    head_reads: list[str] = []

    def _make_api_call(self, operation_name, api_params):
        if operation_name == "GetItem" and api_params.get("Key") == {"run_id": "run-1", "item_type": "META"}:
            head_reads.append(operation_name)
            if len(head_reads) == 2:
                raise ClientError({"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "slow down"}},
                                  operation_name)
        return real_call(self, operation_name, api_params)

    monkeypatch.setattr(botocore.client.BaseClient, "_make_api_call", _make_api_call)
    got = lambda_exit(reconciler.kicker_handler, _OVERDUE, None)

    throttled = "An error occurred (ProvisionedThroughputExceededException) when calling the GetItem operation: slow down"
    # 回溯的帧随检出的目录与代码的改动而变，按 `_frames_elided` 换成一行
    assert typed(got._replace(out=_frames_elided(got.out))) == typed(LambdaExit(
        Raised(reconciler._RunsNotDone, "kicker: 1 个 run 这次没有处理完，稍后重试：run-1"), [
            f"overdue: run run-1 处置时读写记录失败（throttled），稍后重试：{throttled}",
            "kicker: run run-1 这次没有处理完，这次调用最后会失败、稍后重试；同一批里别的 run 照常处理：",
            "Traceback (most recent call last):", _FRAMES, f"botocore.exceptions.ClientError: {throttled}", "",
            "The above exception was the direct cause of the following exception:", "",
            "Traceback (most recent call last):", _FRAMES, f"gherkai_runtime.settle.RecordAccessFailed: {throttled}", ""],
        [], []))
    assert len(head_reads) == 2, "故障没有落在处置读头的那一次上，断言会空转"
    assert _runs_items(cloud_env) == before
    assert (fake_ecs.listed, fake_ecs.described, fake_ecs.stopped, fake_ecs.run_tasks) == ([], [], [], [])


def test_an_end_write_failure_while_settling_is_logged_as_uncertain(cloud_env, fake_ecs, monkeypatch):
    """处置的结束写这一步失败（条件写被限流）：日志带上类别，并说失败出在把它记为已结束的那一次写入、不确定有没有记成（ADR 0054 决策八「读写
    记录失败的类别」），之后照旧让这次调用失败、不清扫。"""
    import botocore.client
    from botocore.exceptions import ClientError

    _seed_claimed_run(cloud_env, ["a"], deadline_at=_iso_ago(400))
    fake_ecs.add("arn:task/a")
    real_call = botocore.client.BaseClient._make_api_call
    end_writes: list[str] = []

    def _make_api_call(self, operation_name, api_params):
        if operation_name == "UpdateItem" and api_params.get("Key") == {"run_id": "run-1", "item_type": "STATE"}:
            end_writes.append(operation_name)
            raise ClientError({"Error": {"Code": "ThrottlingException", "Message": "slow down"}}, operation_name)
        return real_call(self, operation_name, api_params)

    monkeypatch.setattr(botocore.client.BaseClient, "_make_api_call", _make_api_call)
    before = _runs_items(cloud_env)
    got = lambda_exit(reconciler.kicker_handler, _OVERDUE, None)

    throttled = "An error occurred (ThrottlingException) when calling the UpdateItem operation: slow down"
    # 回溯的帧随检出的目录与代码的改动而变，按 `_frames_elided` 换成一行
    assert typed(got._replace(out=_frames_elided(got.out))) == typed(LambdaExit(
        Raised(reconciler._RunsNotDone, "kicker: 1 个 run 这次没有处理完，稍后重试：run-1"), [
            "overdue: run run-1 处置时读写记录失败（throttled，失败出在把它记为已结束的那一次写入，不确定有没有记成），稍后重试："
            f"{throttled}",
            "kicker: run run-1 这次没有处理完，这次调用最后会失败、稍后重试；同一批里别的 run 照常处理：",
            "Traceback (most recent call last):", _FRAMES, f"botocore.exceptions.ClientError: {throttled}", "",
            "The above exception was the direct cause of the following exception:", "",
            "Traceback (most recent call last):", _FRAMES, f"gherkai_runtime.settle.RecordAccessFailed: {throttled}", ""],
        [], []))
    assert end_writes == ["UpdateItem"], "故障没有落在处置的结束写上，断言会空转"
    assert _runs_items(cloud_env) == before
    assert (fake_ecs.listed, fake_ecs.described, fake_ecs.stopped, fake_ecs.run_tasks) == ([], [], [], [])


# 期限加 300 秒那一次遇到运行态读不出：闸记的那一行（按读不出的是公共部分还是其余部分），与之后按头里的期限处理的各种结果记的日志
_OVERDUE_GATE_UNREADABLE_LINE = {
    "common": "skip: run run-1 的运行状态记录读不出，不推进、不改写：读取运行状态表 gherkai-runs 里 run run-1 的状态记录时发现run 级状态"
              "缺失或不是认得的状态值，记录读不出，这次没有改写它。",
    "rest": "skip: run run-1 的运行状态记录读不出，不推进、不改写：读取运行状态表 gherkai-runs 里 run run-1 的状态记录时发现其中的内容按"
            "本版本的格式读不出，记录读不出，这次没有改写它。",
}
_OVERDUE_BY_THE_HEAD_LINES = {
    "readable": ["overdue: run run-1 的运行状态记录读不出，没有改写它；已超过允许运行的时间再过 5 分钟，停掉它仍在执行的 task",
                 "sweep: run run-1：停掉仍在执行的 1 个 task"],
    "missing": ["overdue: run run-1 的运行状态记录读不出、提交记录也不在，无从确认允许运行到什么时候，不停它的 task"],
    "other-format": ["overdue: run run-1 的运行状态记录读不出；它的记录格式版本是 3，后端是 2，不按后端的格式解读，不停它的 task"],
    "older-format": ["overdue: run run-1 的运行状态记录读不出；它的记录格式版本是 0，后端是 2，不按后端的格式解读，不停它的 task"],
    "deadline-unreadable": ["overdue: run run-1 的运行状态记录读不出，提交记录里也读不出允许运行到什么时候，不停它的 task：提交记录的"
                            "头里的 deadline_at 须为带时区的 ISO 时刻，且在可表示的时刻范围之内（现为 '不是时刻'）"],
}


@pytest.mark.parametrize("unreadable, head", [
    ("common", "readable"), ("common", "missing"), ("common", "other-format"), ("common", "older-format"),
    ("common", "deadline-unreadable"),
    # 其余部分读不出要到闸的第二步才认出，那时头已读过、记录格式版本是后端的：头不在与别的格式写出的两种走不到这里，闸以 error 变体结束
    ("rest", "readable"), ("rest", "deadline-unreadable"),
])
def test_the_overdue_timer_of_a_run_whose_state_is_unreadable_sweeps_by_the_deadline_in_its_head_only(
        cloud_env, fake_ecs, monkeypatch, unreadable, head, _advancer_calls):
    """运行态读不出（ADR 0054 决策九「落实时」一段第一步、第二步末项与第 2 条②）：不处置、不改写，只读提交记录头里的记录格式版本与期限，
    不取 jobs 对象；记录格式版本是后端的、期限读得出且已过期限加 300 秒，即清扫（停掉列得出的 task）；头不在、记录格式版本不是后端的或
    期限读不出时只记日志。读不出的不论是公共部分还是其余部分，都按同一条时间规则。这是读不出的 run 唯一会被清扫的一处。
    经 kicker_handler 收到 {run_id, run_timer: overdue} 进入，期限 10:02:00、组合根墙钟固定在 10:08:40（已过期限加 300 秒，不等待）。
    这一次调用的出口整份比对：返回值，日志恰为闸记的读不出那一行与按头处理的结果（清扫时另有清扫一行）；handler 发出的调用整份比对：
    读 STATE（其余部分读不出时闸另读一次头）、按头处理时读一次头，清扫时再列出并停掉 run-1 运行中的 task，没有处置的读写、没有取 jobs
    对象；STATE 条目不变。"""
    import types

    from gherkai_runtime import compose

    _seed_run(cloud_env["runs"], deadline_at=_RUN_DEADLINE)
    if head == "missing":
        cloud_env["runs"].delete_item(Key={"run_id": "run-1", "item_type": "META"})
    elif head == "other-format":
        _change_head(cloud_env, "version-newer")
    elif head == "older-format":  # 只比是否相等：比后端旧的格式同样不按后端的格式解读期限
        _change_head(cloud_env, "version-absent")
    elif head == "deadline-unreadable":
        item = _head(cloud_env)
        item["deadline_at"] = "不是时刻"
        cloud_env["runs"].put_item(Item=item)
    # 公共部分读不出：run 级状态不合约定；其余部分读不出：公共部分之外的属性，本格式按整数读
    corrupted = _corrupt_state(cloud_env, **({"status": "unknown-status"} if unreadable == "common" else {"claim_count": "许多"}))
    fake_ecs.add("arn:task/1")
    clock = _Clock("2026-11-08T10:08:40+00:00")
    monkeypatch.setattr(compose, "now", clock.now)
    monkeypatch.setattr(reconciler, "time", types.SimpleNamespace(sleep=clock.sleep))

    assert typed(lambda_exit(_GATE_ENTRIES["overdue-timer"])) == typed(LambdaExit(
        {"ok": True, "runs": ["run-1"]}, [_OVERDUE_GATE_UNREADABLE_LINE[unreadable], *_OVERDUE_BY_THE_HEAD_LINES[head]], [], []))

    gate_reads = [_state_read(), _head_read()] if unreadable == "rest" else [_state_read()]
    swept = [_SWEEP_LIST, _sweep_stop("arn:task/1")] if head == "readable" else []
    assert typed(_calls(_advancer_calls)) == typed([*gate_reads, _head_read(), *swept])
    assert clock.slept == []
    assert typed(cloud_env["runs"].get_item(Key={"run_id": "run-1", "item_type": "STATE"}, ConsistentRead=True)["Item"]) == typed(
        corrupted)


def test_the_overdue_timer_of_an_unreadable_run_waits_for_the_time_in_its_head_before_it_sweeps(cloud_env, fake_ecs,
                                                                                                 monkeypatch,
                                                                                                 _advancer_calls):
    """运行态读不出时同样按「到点的处理」确认时刻：触发早于头里的期限加 300 秒 10 秒，在这次调用里等过它才清扫；等待期间不停 task。经
    kicker_handler 收到 {run_id, run_timer: overdue} 进入，组合根墙钟与等待由 `_Clock` 固定在 10:06:50。这一次调用的出口整份比对：返回值，
    日志恰为闸记的读不出那一行、等待的两行、按头里的期限确认之后的那一行与清扫一行；handler 发出的调用整份比对：读 STATE、按头处理时
    读一次头，等过之后列出并停掉 run-1 运行中的 task；等待恰为两段，两段等待期间都还没有停 task；STATE 条目不变。"""
    import types

    from gherkai_runtime import compose

    _seed_run(cloud_env["runs"], deadline_at=_RUN_DEADLINE)
    corrupted = _corrupt_state(cloud_env, status="unknown-status")
    fake_ecs.add("arn:task/1")
    during: list[list] = []
    clock = _Clock("2026-11-08T10:06:50+00:00", during_sleep=lambda: during.append(list(fake_ecs.stopped)))
    monkeypatch.setattr(compose, "now", clock.now)
    monkeypatch.setattr(reconciler, "time", types.SimpleNamespace(sleep=clock.sleep))

    assert typed(lambda_exit(_GATE_ENTRIES["overdue-timer"])) == typed(LambdaExit({"ok": True, "runs": ["run-1"]}, [
        _OVERDUE_GATE_UNREADABLE_LINE["common"],
        "overdue-wait: run=run-1 定时触发早于允许运行的时间再过 5 分钟的时刻 10.0 秒，等到那时再处理",
        "overdue-wait: run=run-1 读到的时刻恰好是允许运行的时间再过 5 分钟的时刻、还没有过，再等 1 秒",
        *_OVERDUE_BY_THE_HEAD_LINES["readable"]], [], []))

    assert typed(_calls(_advancer_calls)) == typed([_state_read(), _head_read(), _SWEEP_LIST, _sweep_stop("arn:task/1")])
    assert typed((clock.slept, during)) == typed(([10.0, 1.0], [[], []]))
    assert typed(cloud_env["runs"].get_item(Key={"run_id": "run-1", "item_type": "STATE"}, ConsistentRead=True)["Item"]) == typed(
        corrupted)


# ---------- 停掉事件流截断的 job 的 task（ADR 0034 机制二「事件流截断」小节「云端停掉被截断的 job 的 task」条）----------
# 直接调 `_stop_truncated` 的几条注入时钟，照出截止时刻的比较与列 task 的方式；其余经 handler 在 moto 上执行真的推进步骤与读端（坏条目
# 的事件体不是 JSON、条目形态合规），截止之前与之后按真实墙钟定认领时刻。StopTask 的停止原因在 STOPPED 事件里原样带回、几次停止请求
# 重叠时 ECS 留下哪一个，是替身照不出的真实行为（同一条的实测项）。

_FAR_DEADLINE = "2999-01-01T00:00:00+00:00"


def _started(sid: str) -> str:
    return f'{{"type":"scope_started","scopeId":"{sid}","sessionId":"s"}}'


def _write_entries(cloud_env, run_id: str, scope_id: str, *bodies: str) -> None:
    """worker 按原始形态写下的条目：seq 从 1 起，过期时刻是写入时刻加 7 天，与两个 worker 写的同一形态。"""
    import time

    from gherkai_core.adapters.fargate_engine import events_pk

    expires_at = str(int(time.time()) + 7 * 24 * 3600)
    for seq, body in enumerate(bodies, start=1):
        cloud_env["events_client"].put_item(TableName=_EVENTS_TABLE, Item={
            "pk": {"S": events_pk(run_id, scope_id)}, "seq": {"N": str(seq)}, "body": {"S": body},
            "expires_at": {"N": expires_at}})


def _seed_truncated_run(cloud_env, *, claimed_at: str, truncated=("a",), running=(), pending=(), run_id="run-1",
                        deadline_at: str = _FAR_DEADLINE) -> DynamoDBRunStore:
    """一个 run：truncated 与 running 里的 job 在 claimed_at 被认领，前者各写一条开始事件与一条事件体不是 JSON 的条目（读端在 seq 2
    截断），后者只写开始事件；pending 里的还没有启动。"""
    store = _seed_run(cloud_env["runs"], run_id=run_id, deadline_at=deadline_at,
                      scopes=tuple(truncated) + tuple(running) + tuple(pending))
    for sid in (*truncated, *running):
        assert store.try_claim_job(run_id, sid, claimed_at=claimed_at) is True
    for sid in truncated:
        _write_entries(cloud_env, run_id, sid, _started(sid), "not json")
    for sid in running:
        _write_entries(cloud_env, run_id, sid, _started(sid))
    return store


def _events_log(cloud_env, *scopes: str):
    from gherkai_core.adapters.event_log import DdbEventLog

    return DdbEventLog(cloud_env["events_client"], _EVENTS_TABLE, "run-1", list(scopes))


def _named_detail(state, scope_id: str) -> dict:
    """运行态里这个 job 点名的那一份判定明细（键只由标识构成）。"""
    import boto3

    key = f"reports/run-1/jobs/{state.jobs[scope_id].result_id}.json"
    return json.loads(boto3.client("s3", region_name="us-east-1").get_object(Bucket=_BUCKET, Key=key)["Body"].read())


def test_a_truncated_job_is_stopped_as_truncated_up_to_its_cutoff_and_as_timed_out_after_it(timeout_built, tmp_path,
                                                                                            monkeypatch):
    """按本 Lambda 的时钟对照截止时刻（认领 10:00:00 加预算 300 秒，10:05:00）：读到的时刻恰好等于截止时刻时还没有过（「已过」是严格晚于，
    与共用的等待同一个判法），按截断停，停止原因不带超时哨兵；晚 1 微秒即按超时停，停止原因与 job 到点停止相同。认领时刻读不出（不带
    时区）时截止时刻算不出，按已到处理、按超时停。"""
    import types

    monkeypatch.setenv("CLUSTER", "test-cluster")
    built = reconciler._Assembled(*timeout_built(tmp_path))
    cases = [("2026-11-08T10:05:00+00:00", _CLAIMED, reconciler._TRUNCATED_STOP_REASON),
             ("2026-11-08T10:05:00.000001+00:00", _CLAIMED, f"{reconciler.TIMEOUT_STOP_SENTINEL}: scope exceeded 300s budget"),
             ("2026-11-08T10:01:00+00:00", "2026-11-08T10:00:00", _NO_CUTOFF_REASON)]
    for now, claimed_at, reason in cases:
        ecs = _FakeEcs(task_arns=["arn:task/a"])
        backend = types.SimpleNamespace(ecs=ecs, cluster="test-cluster")
        reconciler._stop_truncated("run-1", [JobState("a", Status.RUNNING, claimed_at=claimed_at)], built, backend,
                                   now_fn=lambda now=now: _dt.datetime.fromisoformat(now))
        assert [(c["task"], c["reason"]) for c in ecs.stopped] == [("arn:task/a", reason)], now
    assert built.event_log.has_exit("a") is False  # 三次都是在执行的 task：只发 StopTask，不写退出记录


def test_a_truncated_job_whose_task_is_not_listed_gets_an_exit_record_only_after_its_cutoff(timeout_built, tmp_path,
                                                                                            monkeypatch):
    """两个列表都找不到 task：截止之前什么也不写（多半是刚启动的 task 还列不出，补写会提前结束 job、空出名额），只记一行日志；截止之后
    按超时停的那一支补写判为超时的未知退出，与 job 到点停止相同。"""
    import types

    from gherkai_core.project import EventRecord, TaskExited

    monkeypatch.setenv("CLUSTER", "test-cluster")
    target = [JobState("a", Status.RUNNING, claimed_at=_CLAIMED)]
    listed = [{"cluster": "test-cluster", "startedBy": "run-1", "desiredStatus": "RUNNING"},
              {"cluster": "test-cluster", "startedBy": "run-1", "desiredStatus": "STOPPED"}]
    before = reconciler._Assembled(*timeout_built(tmp_path / "before"))
    ecs = _FakeEcs()
    assert call_exit(reconciler._stop_truncated, "run-1", target, before, types.SimpleNamespace(ecs=ecs, cluster="test-cluster"),
                     now_fn=lambda: _dt.datetime(2026, 11, 8, 10, 1, tzinfo=_dt.timezone.utc)) == CallExit(None, (
        "truncated-noop: run=run-1 scope=a 的事件流在一条不合协议的事件处截断，运行中与已停止的 task 里都找不到它；截止时刻未到，"
        "这次什么也不写，留给之后的调用与它自己的到点停止\n"), "")
    assert (ecs.listed, ecs.described, ecs.stopped) == (listed, [], [])
    assert before.event_log.records() == []

    after = reconciler._Assembled(*timeout_built(tmp_path / "after"))
    ecs = _FakeEcs()
    assert call_exit(reconciler._stop_truncated, "run-1", target, after, types.SimpleNamespace(ecs=ecs, cluster="test-cluster"),
                     now_fn=lambda: _dt.datetime(2026, 11, 8, 10, 6, tzinfo=_dt.timezone.utc)) == CallExit(None, (
        "truncated: run=run-1 scope=a 的事件流在一条不合协议的事件处截断，这时已过它的截止时刻（job 的墙钟预算用尽），按超时停止\n"
        "timeout-converge: run=run-1 scope=a 找不到这个 job 的 task，也没有它的退出记录，写下一条判为超时、退出码未知的退出记录\n"), "")
    assert (ecs.listed, ecs.described, ecs.stopped) == (listed, [], [])
    assert typed(after.event_log.records()) == typed([EventRecord(
        scope_id="a", kind="exit", seq=None, event=None, emit_ts=None, reason=None, exited=TaskExited(
            scope_id="a", exit_code=None, timed_out=True, reason=None, exited_at=None, truncation=None))])


def _meta_with_budgets(**budgets: float) -> RunMeta:
    """一个 run 的运行定义：每个关键字参数是一个 job，参数名是它的 scope 标识，参数值是它的预算（秒），次序与参数的次序相同；运行期限远在
    任何时刻之后。"""
    jobs = tuple(Job(scope_id=sid, scope_name=sid, engine="novaact", timeout_s=budget,
                     scenarios=(Scenario(id=f"{sid}:1", name="s", steps=(Step(0, "Given", "x"),)),))
                 for sid, budget in budgets.items())
    return RunMeta(run_id="run-1", created_at="t0", jobs=jobs, deadline_at=_FAR_DEADLINE, worker_protocol_version=WORKER_PROTOCOL_VERSION)


class _ExitWrites:
    """停止分支写退出记录的两个入口的记录器：writes 依次记下每次调用的方法名、scope 与退出码。"""

    def __init__(self) -> None:
        self.writes: list[tuple] = []

    def record_exit(self, scope_id, exit_code, **kw):
        self.writes.append(("record_exit", scope_id, exit_code))

    def record_timed_out_if_absent(self, scope_id):
        self.writes.append(("record_timed_out_if_absent", scope_id))
        return True


def test_stopping_truncated_jobs_lists_the_tasks_once_and_isolates_each_job():
    """几个事件流截断的 job 只列一次 task（运行中与已停止的各翻一遍），按 SCOPE_ID 找各自的那一个，要找的都找到即不再描述其余的批。逐个
    job 隔离：一个的 StopTask 失败时另一个照常停下，全部试过之后记一行汇总、抛出第一个失败（由调用方隔离、只记日志）。"""
    import types

    built = reconciler._Assembled(_meta_with_budgets(a=300.0, b=300.0), None, None, None, 1, None, None)
    targets = [JobState(sid, Status.RUNNING, claimed_at=_CLAIMED) for sid in ("a", "b")]
    early = lambda: _dt.datetime(2026, 11, 8, 10, 1, tzinfo=_dt.timezone.utc)  # noqa: E731

    ecs = _FakeEcs(tasks=[{"arn": "arn:task/a", "scope_id": "a"}, {"arn": "arn:task/b", "scope_id": "b"}]
                   + _stopped_filler(150))
    assert call_exit(reconciler._stop_truncated, "run-1", targets, built, types.SimpleNamespace(ecs=ecs, cluster="c"),
                     now_fn=early) == CallExit(None, (
        "truncated-stop: run=run-1 scope=a task=arn:task/a（事件流在一条不合协议的事件处截断）\n"
        "truncated-stop: run=run-1 scope=b task=arn:task/b（事件流在一条不合协议的事件处截断）\n"), "")
    truncated = "gherkai: the worker sent an invalid event; stopping its task"
    # 运行中的列表一页、已停止的两页；两个运行中的 task 在第一批里，不再描述已停止的其余五十多个
    assert (ecs.listed, ecs.described, ecs.stopped) == (
        [{"cluster": "c", "startedBy": "run-1", "desiredStatus": "RUNNING"},
         {"cluster": "c", "startedBy": "run-1", "desiredStatus": "STOPPED"},
         {"cluster": "c", "startedBy": "run-1", "desiredStatus": "STOPPED", "nextToken": "100"}],
        [["arn:task/a", "arn:task/b", *(f"arn:task/stopped-{i}" for i in range(98))]],
        [{"cluster": "c", "task": "arn:task/a", "reason": truncated}, {"cluster": "c", "task": "arn:task/b", "reason": truncated}])

    ecs = _FakeEcs(tasks=[{"arn": "arn:task/a", "scope_id": "a"}, {"arn": "arn:task/b", "scope_id": "b"}])
    real_stop = ecs.stop_task
    stop_attempts: list[dict] = []

    def stop_task(**kw):
        stop_attempts.append(kw)  # 每一次 StopTask 都记下，抛出的那一次也在其中
        if kw["task"] == "arn:task/a":
            raise RuntimeError("StopTask 被限流")
        return real_stop(**kw)

    ecs.stop_task = stop_task
    assert call_exit(reconciler._stop_truncated, "run-1", targets, built, types.SimpleNamespace(ecs=ecs, cluster="c"),
                     now_fn=early) == CallExit(Raised(RuntimeError, "StopTask 被限流"), (
        "truncated-stop: run=run-1 scope=b task=arn:task/b（事件流在一条不合协议的事件处截断）\n"
        "truncated: run run-1 有 1 个事件流截断的 job 这一遍没有处置完：a：StopTask 被限流\n"), "")
    assert (ecs.listed, ecs.described, stop_attempts, ecs.stopped) == (
        [{"cluster": "c", "startedBy": "run-1", "desiredStatus": "RUNNING"},
         {"cluster": "c", "startedBy": "run-1", "desiredStatus": "STOPPED"}],
        [["arn:task/a", "arn:task/b"]],
        [{"cluster": "c", "task": "arn:task/a", "reason": truncated}, {"cluster": "c", "task": "arn:task/b", "reason": truncated}],
        [{"cluster": "c", "task": "arn:task/b", "reason": truncated}])


class _FailingExitWrites(_ExitWrites):
    """按 task 对象写退出记录时失败的 `_ExitWrites`：record_exit 先记下这次调用，再抛出。"""

    def record_exit(self, scope_id, exit_code, **kw):
        super().record_exit(scope_id, exit_code, **kw)
        raise RuntimeError("退出记录的写入被限流")


def test_the_truncation_summary_names_each_job_left_unhandled_with_its_own_cause():
    """停掉事件流截断的 job 时有 job 没有处置完：汇总逐个列出这些 job 与各自的原因，只说这一遍没有处置完。a 的 StopTask 失败；b 的 task
    已停止，按它写退出记录时失败（这时 task 已不在执行，说成没有停下会让人去找仍在执行的 task）；c 照常停下；d 的 StopTask 抛出的异常
    没有说明，这一项写一句通用的说法、不留空。汇总之后抛出第一个失败。"""
    import types

    log = _FailingExitWrites()
    built = reconciler._Assembled(_meta_with_budgets(a=300.0, b=300.0, c=300.0, d=300.0), log, None, None, 4, None, None)
    targets = [JobState(sid, Status.RUNNING, claimed_at=_CLAIMED) for sid in ("a", "b", "c", "d")]
    ecs = _FakeEcs(tasks=[{"arn": "arn:task/a", "scope_id": "a"}, {"arn": "arn:task/c", "scope_id": "c"},
                          {"arn": "arn:task/d", "scope_id": "d"},
                          {"arn": "arn:task/b", "scope_id": "b", "lastStatus": "STOPPED", "desiredStatus": "STOPPED",
                           "exitCode": 0}])
    real_stop = ecs.stop_task
    stop_attempts: list[dict] = []

    def stop_task(**kw):
        stop_attempts.append(kw)  # 每一次 StopTask 都记下，抛出的那几次也在其中
        if kw["task"] == "arn:task/a":
            raise RuntimeError("StopTask 被限流")
        if kw["task"] == "arn:task/d":
            raise RuntimeError()
        return real_stop(**kw)

    ecs.stop_task = stop_task
    assert call_exit(reconciler._stop_truncated, "run-1", targets, built, types.SimpleNamespace(ecs=ecs, cluster="c"),
                     now_fn=lambda: _dt.datetime(2026, 11, 8, 10, 1, tzinfo=_dt.timezone.utc)) == CallExit(
        Raised(RuntimeError, "StopTask 被限流"), (
            "truncated-stop: run=run-1 scope=c task=arn:task/c（事件流在一条不合协议的事件处截断）\n"
            "truncated: run run-1 有 3 个事件流截断的 job 这一遍没有处置完：a：StopTask 被限流；b：退出记录的写入被限流；"
            "d：没有说明的错误\n"), "")

    truncated = "gherkai: the worker sent an invalid event; stopping its task"
    assert (ecs.listed, ecs.described, stop_attempts, ecs.stopped) == (
        [{"cluster": "c", "startedBy": "run-1", "desiredStatus": "RUNNING"},
         {"cluster": "c", "startedBy": "run-1", "desiredStatus": "STOPPED"}],
        [["arn:task/a", "arn:task/c", "arn:task/d", "arn:task/b"]],
        [{"cluster": "c", "task": f"arn:task/{sid}", "reason": truncated} for sid in ("a", "c", "d")],
        [{"cluster": "c", "task": "arn:task/c", "reason": truncated}])
    assert log.writes == [("record_exit", "b", 0)]


def test_each_truncated_job_is_held_against_its_own_cutoff():
    """截止时刻按每个 job 自己的预算重算：a 的预算 300 秒、b 的 60 秒，都在 10:00:00 认领，Lambda 的时钟在 10:01:40，落在两者的截止时刻
    之间。a 未过，按截断停，停止原因不带超时哨兵；b 已过，按超时停，停止原因是按 b 自己的预算写的那一句。两个 task 都在执行：只发
    StopTask，不写退出记录。"""
    import types

    log = _ExitWrites()
    built = reconciler._Assembled(_meta_with_budgets(a=300.0, b=60.0), log, None, None, 2, None, None)
    targets = [JobState(sid, Status.RUNNING, claimed_at=_CLAIMED) for sid in ("a", "b")]
    ecs = _FakeEcs(tasks=[{"arn": "arn:task/a", "scope_id": "a"}, {"arn": "arn:task/b", "scope_id": "b"}])

    assert call_exit(reconciler._stop_truncated, "run-1", targets, built, types.SimpleNamespace(ecs=ecs, cluster="c"),
                     now_fn=lambda: _dt.datetime(2026, 11, 8, 10, 1, 40, tzinfo=_dt.timezone.utc)) == CallExit(None, (
        "truncated-stop: run=run-1 scope=a task=arn:task/a（事件流在一条不合协议的事件处截断）\n"
        "truncated: run=run-1 scope=b 的事件流在一条不合协议的事件处截断，这时已过它的截止时刻（job 的墙钟预算用尽），按超时停止\n"
        "timeout-stop: run=run-1 scope=b task=arn:task/b（job 的墙钟预算用尽）\n"), "")

    assert (ecs.listed, ecs.described, ecs.stopped) == (
        [{"cluster": "c", "startedBy": "run-1", "desiredStatus": "RUNNING"},
         {"cluster": "c", "startedBy": "run-1", "desiredStatus": "STOPPED"}],
        [["arn:task/a", "arn:task/b"]],
        [{"cluster": "c", "task": "arn:task/a", "reason": "gherkai: the worker sent an invalid event; stopping its task"},
         {"cluster": "c", "task": "arn:task/b", "reason": "gherkai-job-timeout: scope exceeded 60s budget"}])
    assert log.writes == []


def test_a_truncated_job_with_several_tasks_is_stopped_through_the_one_listed_first():
    """同一个 scope 有几个 task 时取列出次序里的第一个（运行中的列表在前，与 job 到点停止同一个取法）：a 有一个在执行的 task，已停止的
    列表里还有它的一个已停止、没有退出记录的旧 task；b 的 task 两类都列不出，要找的一直找不全，a 的旧 task 也被描述到。a 按截断停掉
    在执行的那个，不按旧 task 写退出记录；b 截止时刻未到，什么也不写。这里描述的次序与列出的次序相同；响应次序相反、描述取不到等输入
    经三种停止各自的入口核，见下面以 `test_each_stop_` 与 `test_a_job_whose_task_cannot_be_described` 开头的几条。"""
    import types

    log = _ExitWrites()
    built = reconciler._Assembled(_meta_with_budgets(a=300.0, b=300.0), log, None, None, 2, None, None)
    targets = [JobState(sid, Status.RUNNING, claimed_at=_CLAIMED) for sid in ("a", "b")]
    ecs = _FakeEcs(tasks=[{"arn": "arn:task/a", "scope_id": "a"},
                          {"arn": "arn:task/a-old", "scope_id": "a", "lastStatus": "STOPPED", "desiredStatus": "STOPPED",
                           "exitCode": 1}])

    assert call_exit(reconciler._stop_truncated, "run-1", targets, built, types.SimpleNamespace(ecs=ecs, cluster="c"),
                     now_fn=lambda: _dt.datetime(2026, 11, 8, 10, 1, tzinfo=_dt.timezone.utc)) == CallExit(None, (
        "truncated-stop: run=run-1 scope=a task=arn:task/a（事件流在一条不合协议的事件处截断）\n"
        "truncated-noop: run=run-1 scope=b 的事件流在一条不合协议的事件处截断，运行中与已停止的 task 里都找不到它；截止时刻未到，"
        "这次什么也不写，留给之后的调用与它自己的到点停止\n"), "")

    # 前提：旧 task 也被描述到
    assert (ecs.listed, ecs.described, ecs.stopped) == (
        [{"cluster": "c", "startedBy": "run-1", "desiredStatus": "RUNNING"},
         {"cluster": "c", "startedBy": "run-1", "desiredStatus": "STOPPED"}],
        [["arn:task/a", "arn:task/a-old"]],
        [{"cluster": "c", "task": "arn:task/a", "reason": "gherkai: the worker sent an invalid event; stopping its task"}])
    assert log.writes == []


# 三处停止共用同一处定位（`reconciler._locate_tasks`），下面几组经各自的入口核：截断停止（events 表的流记录带来的推进）、job 到点停止
# （截止之后 10 秒，不到防御扫的余量）、期限那一次（期限 30 秒之前已过，各 job 的截止时刻以它封顶）。
_STOP_ENTRIES = ("deadline", "job-timeout", "truncation")


def _seed_for_stop(cloud_env, entry: str, scopes: tuple[str, ...], *, truncated_ago: float = 10) -> tuple:
    """为 entry 那一种停止建一个 run：scopes 里的 job 都在执行、都到了那一种停止要处置它们的时候（截断停止的那几个事件流截断、认领于
    truncated_ago 秒之前）。返回 (运行态存取, 那一种停止给每个 job 的停止原因)。"""
    from gherkai_core.serialize import instant_from_iso

    budget = f"{reconciler.TIMEOUT_STOP_SENTINEL}: scope exceeded 300s budget"
    if entry == "truncation":
        store = _seed_truncated_run(cloud_env, claimed_at=_iso_ago(truncated_ago), truncated=scopes)
        reason = reconciler._TRUNCATED_STOP_REASON if truncated_ago < 300 else budget
    elif entry == "job-timeout":
        store = _seed_truncated_run(cloud_env, claimed_at=_iso_ago(310), truncated=(), running=scopes)
        reason = budget
    else:
        deadline = _iso_ago(30)
        store = _seed_truncated_run(cloud_env, claimed_at=_iso_ago(60), truncated=(), running=scopes, deadline_at=deadline)
        reason = f"{reconciler.TIMEOUT_STOP_SENTINEL}: run deadline {instant_from_iso(deadline).isoformat()} reached"
    return store, {sid: reason for sid in scopes}


def _invoke_stop(entry: str, scopes: tuple[str, ...]) -> list[LambdaExit]:
    """经 entry 那一种停止的入口处置 scopes 里的 job：截断停止是带着这几个 scope 的一批流记录，job 到点停止是每个 job 各一次触发，
    期限那一次是一次触发（处置全部执行中的 job）。返回各次调用的整份出口，按先后；返回值、两条流与日志记录都由用例比。"""
    if entry == "truncation":
        calls = [(reconciler.handler, {"Records": [_stream_record(f"run-1#{sid}") for sid in scopes]})]
    elif entry == "job-timeout":
        calls = [(reconciler.kicker_handler, {"run_id": "run-1", "timeout_scope": sid}) for sid in scopes]
    else:
        calls = [(reconciler.kicker_handler, _DEADLINE)]
    return [lambda_exit(handler, payload, None) for handler, payload in calls]


def _unlocated_line(entry: str, scope_id: str, undescribed: int = 1) -> str:
    """entry 那一种停止定位不了 scope_id 时日志里的那一行：截断停止只记一行、不算失败；定时触发的两个入口把它记为这次调用的失败，日志里
    是 `_each_run` 打出的回溯的末行，异常的类型是 `_TaskNotLocated`。两种都说有几个 task 的状态取不到、没有处置哪个 job。"""
    said = (f"run=run-1 scope={scope_id} 列出的 task 里有 {undescribed} 个这一遍取不到状态，其余的都不是这个 job 的，"
            "无法确定它有没有 task")
    if entry == "truncation":
        return f"truncated-skip: {said}，这次不处置它，留给之后的调用"
    return f"{reconciler.__name__}._TaskNotLocated: {said}，这次没有处置它"


def _exits_of(cloud_env, scope_id: str) -> list[tuple]:
    return [(r.exited.exit_code, r.exited.timed_out) for r in _events_log(cloud_env, scope_id).records() if r.kind == "exit"]


def _add_tasks(fake_ecs, tasks) -> None:
    """把 `_stopped_filler` 给出的 task 按次序加进替身（列在已停止的列表里）。"""
    for task in tasks:
        task = dict(task)
        fake_ecs.add(task.pop("arn"), desired=task.pop("desiredStatus"), last=task.pop("lastStatus"), **task)


# 同一个 job 的新旧两个 task（一个 job 至多一个 task，出现几个不在这之内、不为它另设规则，见 `reconciler._locate_tasks`；这里只核
# 取法不随响应的次序变）：(加入替身的次序与各自的状态, 列出的次序, 响应的次序)。替身按加入的次序列出，运行中的列表在前；响应与请求
# 反序。两组里先列出的都是在执行的 a-new，应被停掉的都是它。
_SEVERAL_TASKS = {
    # 旧 task 已停止、带着超时停止的原因
    "old-stopped-answered-first": ((("arn:task/a-new", {}), ("arn:task/a-old", {
        "desired": "STOPPED", "last": "STOPPED", "exitCode": 137,
        "stoppedReason": f"{reconciler.TIMEOUT_STOP_SENTINEL}: scope exceeded 300s budget"})),
                                   ["arn:task/a-new", "arn:task/a-old"], ["arn:task/a-old", "arn:task/a-new"]),
    # 旧 task 正在停止（两个都还没有停止）
    "old-stopping-answered-first": ((("arn:task/a-new", {}), ("arn:task/a-old", {"desired": "STOPPED", "last": "DEPROVISIONING"})),
                                    ["arn:task/a-new", "arn:task/a-old"], ["arn:task/a-old", "arn:task/a-new"]),
}


@pytest.mark.parametrize("case", sorted(_SEVERAL_TASKS))
@pytest.mark.parametrize("entry", _STOP_ENTRIES)
def test_each_stop_takes_the_first_listed_task_whatever_order_the_descriptions_come_back_in(cloud_env, fake_ecs, entry, case):
    """同一个 job 出现几个 task 时取列出次序里的第一个（运行中的列表在前），取法不随 DescribeTasks 响应的次序变：响应把旧 task 排在
    前面时，三种停止仍只停掉先列出的、在执行的新 task（停止原因是各自的那一句），不按已停止的旧 task 写退出记录，job 仍在执行、没有被
    写成终态。"""
    tasks, listed, answered = _SEVERAL_TASKS[case]
    store, reasons = _seed_for_stop(cloud_env, entry, ("a",))
    for arn, state in tasks:
        fake_ecs.add(arn, scope_id="a", **state)
    fake_ecs.describe_reversed = True

    _invoke_stop(entry, ("a",))

    assert (fake_ecs.described, fake_ecs.answered) == ([listed], [answered]), "前提：列出与响应的次序"
    assert [(c["task"], c["reason"]) for c in fake_ecs.stopped] == [("arn:task/a-new", reasons["a"])]
    assert _exits_of(cloud_env, "a") == []
    assert store.load_run_state("run-1").jobs["a"].status == Status.RUNNING


@pytest.mark.parametrize("target_batch, describes", [(1, 1), (2, 2)], ids=["first-batch", "second-batch"])
@pytest.mark.parametrize("entry", ["job-timeout", "defensive-scan"])
def test_job_timeout_and_the_defensive_scan_describe_only_up_to_the_batch_holding_the_task(cloud_env, fake_ecs, monkeypatch, entry,
                                                                                          target_batch, describes):
    """要找的 job 有 task 时，DescribeTasks 的次数只取决于它的 task 列在第几批（两个列表里都没有它的 task 时全部批都要描述，见
    `test_a_description_failure_in_any_batch_keeps_a_job_without_tasks_from_being_written_off` 的三批）：没有截断、每个 job 一个 task，
    a 的 task 已停止、没有退出记录，另有 200 个别的 job 的已停止 task。job 到点停止（定时触发）与流带起的防御性超时扫描（a 已过截止时刻加余量）在 a 的 task 列在第一批时各发 1 次
    DescribeTasks，列在第二批时各发 2 次：找到即不再描述其余的批，不因找到的 task 已停止而接着描述。两条路径都按这个 task 写下退出
    记录，日志只说按这一遍取到的 task 状态写下了什么。"""
    from gherkai_core.project import EventRecord, TaskExited
    from gherkai_runtime import compose

    # 墙钟固定在 10:10:00：已过截止时刻（10:05:00）加余量，日志里过了多久由此固定
    monkeypatch.setattr(compose, "now", lambda: _dt.datetime.fromisoformat("2026-11-08T10:10:00+00:00"))
    _seed_claimed_run(cloud_env, ["a"], deadline_at=_FAR_DEADLINE)  # 认领于 _CLAIMED、预算 300 秒，截止时刻早已过去
    filler = _stopped_filler(200)
    ahead = 100 if target_batch == 2 else 0
    _add_tasks(fake_ecs, filler[:ahead])
    fake_ecs.add("arn:task/a", scope_id="a", desired="STOPPED", last="STOPPED", exitCode=0)
    _add_tasks(fake_ecs, filler[ahead:])

    converged = "timeout-converge: run=run-1 scope=a task=arn:task/a 已停止，按这一遍取到的 task 状态写下退出记录（exit=0，超时停止：否）"
    listing = [{"cluster": "gherkai-cluster", "startedBy": "run-1", "desiredStatus": "RUNNING"},
               {"cluster": "gherkai-cluster", "startedBy": "run-1", "desiredStatus": "STOPPED"},
               {"cluster": "gherkai-cluster", "startedBy": "run-1", "desiredStatus": "STOPPED", "nextToken": "100"},
               {"cluster": "gherkai-cluster", "startedBy": "run-1", "desiredStatus": "STOPPED", "nextToken": "200"}]
    if entry == "job-timeout":
        assert typed(lambda_exit(reconciler.kicker_handler, {"run_id": "run-1", "timeout_scope": "a"}, None)) == typed(LambdaExit(
            {"ok": True, "runs": ["run-1"]}, [converged, "kicker: run run-1 done + committed",
                                              "sweep: run run-1：没有列出仍在执行的 task"], [], []))
        listing.append(_SWEEP_LIST[2])  # 推进写成终态之后的清扫
    else:
        assert typed(lambda_exit(reconciler.handler, {"Records": [_stream_record("run-1#a")]}, None)) == typed(LambdaExit(
            {"ok": True, "runs": ["run-1"]}, [
                "reconciler: run run-1 advanced (not done)",
                "defensive-timeout: run=run-1 scope=a 已过截止时刻（job 的墙钟预算用尽）300 秒，超过余量 120 秒", converged], [], []))

    # 已停止的列表里 a 的 task 排在第 1 个，或排在 100 个别的 job 的 task 之后
    described = ([["arn:task/a", *(f"arn:task/stopped-{i}" for i in range(99))]] if target_batch == 1 else
                 [[f"arn:task/stopped-{i}" for i in range(100)], ["arn:task/a", *(f"arn:task/stopped-{i}" for i in range(100, 199))]])
    assert len(described) == describes
    assert typed((fake_ecs.listed, fake_ecs.described, fake_ecs.stopped, fake_ecs.run_tasks)) == typed((listing, described, [], []))
    assert typed(_events_log(cloud_env, "a").records()) == typed([EventRecord(
        scope_id="a", kind="exit", seq=None, event=None, emit_ts=None, reason=None, exited=TaskExited(
            scope_id="a", exit_code=0, timed_out=False, reason=None, exited_at=None, truncation=None))])


@pytest.mark.parametrize("b_task", ["stopping", "stopped"])
@pytest.mark.parametrize("entry", ("deadline", "truncation"))
def test_each_stop_of_several_jobs_describes_until_every_one_is_found(cloud_env, fake_ecs, entry, b_task):
    """一次处置几个 job 的两种停止（期限那一次与截断停止，a、b 都已过截止时刻）描述到每个 job 都找到 task 为止：a 在执行的 task 在第一批，
    b 的 task 隔着 120 个别的 job 的已停止 task 落在第二批，其后还有 100 个，第三批不再描述，那里有一个取不到描述的 task 也不影响处置。
    a 被停；b 的 task 正在停止时不动、不写，已停止而没有退出记录时按它写下退出记录（退出码 0、不超时）。两种情形都不把 b 当作两个列表都
    找不到、补写判为超时的未知退出，调用照常返回。"""
    store, reasons = _seed_for_stop(cloud_env, entry, ("a", "b"), truncated_ago=310)
    fake_ecs.add("arn:task/A", scope_id="a")
    filler = _stopped_filler(220)
    _add_tasks(fake_ecs, filler[:120])
    if b_task == "stopping":
        fake_ecs.add("arn:task/B", scope_id="b", desired="STOPPED", last="DEPROVISIONING")
    else:
        fake_ecs.add("arn:task/B", scope_id="b", desired="STOPPED", last="STOPPED", exitCode=0)
    _add_tasks(fake_ecs, filler[120:])
    fake_ecs.undescribable = {"arn:task/stopped-210"}  # 列在第三批

    _invoke_stop(entry, ("a", "b"))

    assert "arn:task/B" in fake_ecs.described[1], "前提：b 的 task 在第二批"
    assert [len(batch) for batch in fake_ecs.described] == [100, 100]
    assert [(c["task"], c["reason"]) for c in fake_ecs.stopped] == [("arn:task/A", reasons["a"])]
    assert _exits_of(cloud_env, "b") == ([] if b_task == "stopping" else [(0, False)])
    if b_task == "stopping":
        assert store.load_run_state("run-1").jobs["b"].status == Status.RUNNING


# 下面几组停止的用例把组合根的墙钟固定在这一刻：种子里由 `_iso_ago` 算出的认领时刻与期限、日志里过了多久与停止原因里的时刻由此固定
_STOP_NOW = "2026-11-08T10:10:00+00:00"
# 期限那一次的停止原因：这几组用例把期限定在 `_STOP_NOW` 之前 30 秒
_STOP_DEADLINE_REASON = "gherkai-job-timeout: run deadline 2026-11-08T10:09:30+00:00 reached"
# job 的墙钟预算（300 秒）用尽时的停止原因
_STOP_BUDGET_REASON = "gherkai-job-timeout: scope exceeded 300s budget"


def _seeded_records(scope_id: str, *, truncated: bool, written: tuple[float, float]) -> list:
    """`_seed_truncated_run` 为一个 job 写下的条目读回的样子：开始事件，事件流截断的 job 另有 seq 2 处的截断。条目的过期时刻是写入那一刻
    的真实墙钟取整秒再加 7 天，读回的写入时刻由它反推；用例固定不了真实墙钟，written 是种子前后各取一次的时刻，写入时刻按要素比：落在
    两者之间的整秒、是浮点数。"""
    from gherkai_core.model import ScopeStarted
    from gherkai_core.project import EventRecord

    earliest, latest = int(written[0]), written[1]
    emit_ts = matching(f"写入时刻：{earliest} 到 {latest} 之间的整秒（浮点数）",
                       lambda v: type(v) is float and v.is_integer() and earliest <= v <= latest)
    records = [EventRecord(scope_id=scope_id, kind="event", seq=1,
                           event=ScopeStarted(scope_id=scope_id, session_id="s", type="scope_started"),
                           emit_ts=emit_ts, exited=None, reason=None)]
    if truncated:
        records.append(EventRecord(scope_id=scope_id, kind="truncated", seq=2, event=None, emit_ts=None, exited=None,
                                   reason="worker 异常：事件行不是 JSON"))
    return records


def _exit_record(scope_id: str, exit_code: int | None, timed_out: bool):
    """读回的一条退出记录：替身的 task 描述不带退出时刻，补写的未知退出也没有。"""
    from gherkai_core.project import EventRecord, TaskExited

    return EventRecord(scope_id=scope_id, kind="exit", seq=None, event=None, emit_ts=None, reason=None, exited=TaskExited(
        scope_id=scope_id, exit_code=exit_code, timed_out=timed_out, reason=None, exited_at=None, truncation=None))


@pytest.mark.parametrize("a_task", ["running", "stopped"])
@pytest.mark.parametrize("entry", _STOP_ENTRIES)
def test_a_job_whose_task_cannot_be_described_this_time_is_left_to_a_later_call(cloud_env, fake_ecs, monkeypatch, entry,
                                                                                a_task):
    """a、b 都到了要处置的时候（截断停止的两个都已过截止时刻）；列出的 task 有 A、B 两个，DescribeTasks 给出 A 的描述、把 B 放进
    failures。a 找到了它的 task，照常处置：A 在执行时被停，已停止时按它写下退出记录（同一批里有描述取不到的 task 也一样，A 就是 a 的
    task）。b 没有找到 task，这一遍又有描述取不到的，定位不了：不停、不补写判为超时的未知退出，b 仍在执行。失败的归属随入口（ADR 0054
    决策九第 2 条「失败与批的隔离」）：job 到点停止与期限那一次让处置 b 的那次调用失败、由 AWS 的重试再调用，说明有几个 task 的状态取
    不到、没有处置哪个 job；期限那一次在失败之前已处置 a、照常强制推进一次，与停 task 失败时相同。截断停止照常返回、只记日志（定位不了
    的那一行与汇总），这一批流记录不重试。描述恢复之后，下一次调用（定时触发的重试，或之后的流记录）照常停下 B，A 不再动。"""
    import time
    import types

    import gherkai_core.reconcile as _cr
    from gherkai_core import named_details
    from gherkai_core.adapters.run_store import ddb
    from gherkai_runtime import compose

    # 认领标记由 `ddb.secrets` 按认领的先后给出（a 在前），判定明细的标识由 `named_details.secrets` 给出（只取一次）
    monkeypatch.setattr(compose, "now", lambda: _dt.datetime.fromisoformat(_STOP_NOW))
    claim_tokens = iter(["c1a1" * 4, "c1a2" * 4])
    monkeypatch.setattr(ddb, "secrets", types.SimpleNamespace(token_hex=lambda nbytes: next(claim_tokens)))
    result_ids = iter(["5eed" * 4])
    monkeypatch.setattr(named_details, "secrets", types.SimpleNamespace(token_hex=lambda nbytes: next(result_ids)))
    written_from = time.time()
    _seed_for_stop(cloud_env, entry, ("a", "b"), truncated_ago=310)
    written = (written_from, time.time())
    meta_item = _runs_items(cloud_env)[0]
    if a_task == "running":
        fake_ecs.add("arn:task/A", scope_id="a")
    else:
        fake_ecs.add("arn:task/A", scope_id="a", desired="STOPPED", last="STOPPED", exitCode=0)
    fake_ecs.add("arn:task/B", scope_id="b")
    fake_ecs.undescribable = {"arn:task/B"}
    ticks: list[int] = []
    real_tick = _cr.tick
    monkeypatch.setattr(_cr, "tick", lambda *a, **kw: ticks.append(1) or real_tick(*a, **kw))

    exits = _invoke_stop(entry, ("a", "b"))

    reason = _STOP_DEADLINE_REASON if entry == "deadline" else _STOP_BUDGET_REASON
    why = "run 已到允许运行的时间" if entry == "deadline" else "job 的墙钟预算用尽"
    of_a = (f"timeout-stop: run=run-1 scope=a task=arn:task/A（{why}）" if a_task == "running" else
            "timeout-converge: run=run-1 scope=a task=arn:task/A 已停止，按这一遍取到的 task 状态写下退出记录（exit=0，超时停止：否）")
    said = "run=run-1 scope=b 列出的 task 里有 1 个这一遍取不到状态，其余的都不是这个 job 的，无法确定它有没有 task"
    failed = Raised(reconciler._RunsNotDone, "kicker: 1 个 run 这次没有处理完，稍后重试：run-1")
    raised_b = ["kicker: run run-1 这次没有处理完，这次调用最后会失败、稍后重试；同一批里别的 run 照常处理：",
                "Traceback (most recent call last):", _FRAMES, f"reconciler._TaskNotLocated: {said}，这次没有处置它", ""]
    ok = {"ok": True, "runs": ["run-1"]}
    # 处置 b 的那次调用失败时，日志里是打出的回溯：帧随检出的目录与代码的改动而变，按 `_frames_elided` 换成一行
    expected = {
        "deadline": [LambdaExit(failed, [
            of_a, f"deadline: run run-1 有 1 个 job 这一遍没有处置完，稍后重试：b：{said}，这次没有处置它",
            f"deadline: run run-1 执行中的 job 没有全部处置完，先照常推进一次，这次调用最后会失败、稍后重试：{said}，这次没有处置它",
            "kicker: run run-1 advanced (not done)", *raised_b], [], [])],
        "job-timeout": [LambdaExit(ok, [of_a, "kicker: run run-1 advanced (not done)"], [], []), LambdaExit(failed, raised_b, [], [])],
        "truncation": [LambdaExit(ok, [
            "reconciler: run run-1 advanced (not done)",
            "truncated: run=run-1 scope=a 的事件流在一条不合协议的事件处截断，这时已过它的截止时刻（job 的墙钟预算用尽），按超时停止", of_a,
            f"truncated-skip: {said}，这次不处置它，留给之后的调用",
            f"truncated: run run-1 有 1 个事件流截断的 job 这一遍没有处置完：b：{said}，这次没有处置它"], [], [])],
    }[entry]
    assert typed([e._replace(out=_frames_elided(e.out)) for e in exits]) == typed(expected)
    # 失败的那次调用把 run-1 记为这次没有处理完的 run
    assert [e.value.error.failed if type(e.value) is Raised else None for e in exits] == {
        "deadline": [["run-1"]], "job-timeout": [None, ["run-1"]], "truncation": [None]}[entry]

    # 每次调用对整个 run 列一次 task；描述的次序是运行中的列表在前，A 已停止（或已请求停止）时排在 B 之后
    listing = [{"cluster": "gherkai-cluster", "startedBy": "run-1", "desiredStatus": "RUNNING"},
               {"cluster": "gherkai-cluster", "startedBy": "run-1", "desiredStatus": "STOPPED"}]
    a_first, b_first = ["arn:task/A", "arn:task/B"], ["arn:task/B", "arn:task/A"]
    described = [a_first if a_task == "running" else b_first] + ([b_first] if entry == "job-timeout" else [])
    stops_of_a = [{"cluster": "gherkai-cluster", "task": "arn:task/A", "reason": reason}] if a_task == "running" else []
    assert (fake_ecs.listed, fake_ecs.described, fake_ecs.stopped, fake_ecs.run_tasks) == (
        listing * len(described), described, stops_of_a, [])
    truncated = entry == "truncation"
    exit_of_a = [] if a_task == "running" else [_exit_record("a", 0, False)]
    events = [_seeded_records("a", truncated=truncated, written=written) + exit_of_a,
              _seeded_records("b", truncated=truncated, written=written)]
    assert typed([_events_log(cloud_env, sid).records() for sid in ("a", "b")]) == typed(events)
    # a 的退出记录在推进之前写下时，推进把 a 写成 error（退出了而没有报完结果），点名一份判定明细、去掉认领标记；b 仍在执行
    claimed = "2026-11-08T10:09:00+00:00" if entry == "deadline" else "2026-11-08T10:04:50+00:00"

    def runs(a_ended: bool) -> list:
        job_a = ({"status": "error", "claimed_at": claimed, "session_id": "s", "result_id": "5eed5eed5eed5eed"} if a_ended else
                 {"status": "running", "claimed_at": claimed, "session_id": "s", "claim_token": "c1a1c1a1c1a1c1a1"})
        return [meta_item, _expected_state_item(
            status="running", status_group="live", write_seq=5 if a_ended else 4, claim_count=2, high_water_mark=1,
            jobs={"a": job_a, "b": {"status": "running", "claimed_at": claimed, "session_id": "s", "claim_token": "c1a2c1a2c1a2c1a2"}})]

    # 截断停止那一路先推进、后停止，a 这一次写下的退出记录要到下一次推进才投影
    assert typed(_runs_items(cloud_env)) == typed(runs(a_task == "stopped" and not truncated))
    # 推进一次：期限那一次与截断停止是唯一的那次调用；job 到点停止是 a 的那次触发，b 的那次与列 task 失败时一样不推进
    assert ticks == [1]

    fake_ecs.undescribable = set()
    exits = _invoke_stop(entry, ("b",))

    of_b = f"timeout-stop: run=run-1 scope=b task=arn:task/B（{why}）"
    assert typed(exits) == typed([LambdaExit(ok, {
        "deadline": [*(["timeout-noop: run=run-1 scope=a task=arn:task/A 正在停止，等它的退出事件到达之后再收尾"] if a_task == "running"
                       else []), of_b, "kicker: run run-1 advanced (not done)"],
        "job-timeout": [of_b, "kicker: run run-1 advanced (not done)"],
        "truncation": ["reconciler: run run-1 advanced (not done)",
                       "truncated: run=run-1 scope=b 的事件流在一条不合协议的事件处截断，这时已过它的截止时刻（job 的墙钟预算用尽），按超时停止",
                       of_b]}[entry], [], [])])
    assert typed((fake_ecs.listed, fake_ecs.described, fake_ecs.stopped, fake_ecs.run_tasks)) == typed((
        listing * (len(described) + 1), described + [b_first],
        stops_of_a + [{"cluster": "gherkai-cluster", "task": "arn:task/B", "reason": reason}], []))
    # 只发了停 B 的请求：两个 job 都没有新的退出记录，A 没有再动；a 写下过的退出记录到这时已经投影
    assert typed([_events_log(cloud_env, sid).records() for sid in ("a", "b")]) == typed(events)
    assert typed(_runs_items(cloud_env)) == typed(runs(a_task == "stopped"))


@pytest.mark.parametrize("entry", _STOP_ENTRIES)
def test_a_description_failure_in_any_batch_keeps_a_job_without_tasks_from_being_written_off(cloud_env, fake_ecs, monkeypatch,
                                                                                            entry):
    """两个列表里都没有 a 的 task；列出的是 250 个别的 job 的已停止 task，分三批描述，第二批里有一个取不到描述。三种停止都把 a 算作
    这一遍定位不了：不补写判为超时的未知退出、a 仍在执行，说明有 1 个 task 的状态取不到；取不到描述的 task 不论在哪一批都算进这一遍。
    job 到点停止与期限那一次让这次调用失败、由 AWS 的重试再调用，截断停止照常返回、只记日志（定位不了的那一行与汇总）。描述恢复之后，
    下一次调用（定时触发的重试，或之后的流记录）确认两个列表里都没有 a 的 task，才补写判为超时的未知退出。"""
    import time
    import types

    from gherkai_core import named_details
    from gherkai_core.adapters.run_store import ddb
    from gherkai_runtime import compose

    # 认领标记由 `ddb.secrets` 给出，判定明细的标识由 `named_details.secrets` 给出（各只取一次）
    monkeypatch.setattr(compose, "now", lambda: _dt.datetime.fromisoformat(_STOP_NOW))
    claim_tokens = iter(["c1a1" * 4])
    monkeypatch.setattr(ddb, "secrets", types.SimpleNamespace(token_hex=lambda nbytes: next(claim_tokens)))
    result_ids = iter(["5eed" * 4])
    monkeypatch.setattr(named_details, "secrets", types.SimpleNamespace(token_hex=lambda nbytes: next(result_ids)))
    written_from = time.time()
    _seed_for_stop(cloud_env, entry, ("a",), truncated_ago=310)
    written = (written_from, time.time())
    meta_item = _runs_items(cloud_env)[0]
    _add_tasks(fake_ecs, _stopped_filler(250))
    fake_ecs.undescribable = {"arn:task/stopped-140"}

    exits = _invoke_stop(entry, ("a",))

    said = "run=run-1 scope=a 列出的 task 里有 1 个这一遍取不到状态，其余的都不是这个 job 的，无法确定它有没有 task"
    failed = Raised(reconciler._RunsNotDone, "kicker: 1 个 run 这次没有处理完，稍后重试：run-1")
    raised_a = ["kicker: run run-1 这次没有处理完，这次调用最后会失败、稍后重试；同一批里别的 run 照常处理：",
                "Traceback (most recent call last):", _FRAMES, f"reconciler._TaskNotLocated: {said}，这次没有处置它", ""]
    ok = {"ok": True, "runs": ["run-1"]}
    # 处置 a 的那次调用失败时，日志里是打出的回溯：帧随检出的目录与代码的改动而变，按 `_frames_elided` 换成一行
    assert typed([e._replace(out=_frames_elided(e.out)) for e in exits]) == typed([{
        "deadline": LambdaExit(failed, [
            f"deadline: run run-1 有 1 个 job 这一遍没有处置完，稍后重试：a：{said}，这次没有处置它",
            f"deadline: run run-1 执行中的 job 没有全部处置完，先照常推进一次，这次调用最后会失败、稍后重试：{said}，这次没有处置它",
            "kicker: run run-1 advanced (not done)", *raised_a], [], []),
        "job-timeout": LambdaExit(failed, raised_a, [], []),
        "truncation": LambdaExit(ok, [
            "reconciler: run run-1 advanced (not done)", f"truncated-skip: {said}，这次不处置它，留给之后的调用",
            f"truncated: run run-1 有 1 个事件流截断的 job 这一遍没有处置完：a：{said}，这次没有处置它"], [], []),
    }[entry]])
    # 失败的那次调用把 run-1 记为这次没有处理完的 run
    assert [e.value.error.failed if type(e.value) is Raised else None for e in exits] == [
        None if entry == "truncation" else ["run-1"]]
    # 每次调用对整个 run 列一次 task（已停止的列表三页），分三批描述；取不到描述的 stopped-140 在第二批
    listing = [{"cluster": "gherkai-cluster", "startedBy": "run-1", "desiredStatus": "RUNNING"},
               {"cluster": "gherkai-cluster", "startedBy": "run-1", "desiredStatus": "STOPPED"},
               {"cluster": "gherkai-cluster", "startedBy": "run-1", "desiredStatus": "STOPPED", "nextToken": "100"},
               {"cluster": "gherkai-cluster", "startedBy": "run-1", "desiredStatus": "STOPPED", "nextToken": "200"}]
    batches = [[f"arn:task/stopped-{i}" for i in range(first, min(first + 100, 250))] for first in (0, 100, 200)]
    assert (fake_ecs.listed, fake_ecs.described, fake_ecs.stopped, fake_ecs.run_tasks) == (listing, batches, [], [])
    truncated = entry == "truncation"
    assert typed(_events_log(cloud_env, "a").records()) == typed(_seeded_records("a", truncated=truncated, written=written))
    # job 到点停止那一次在定位之前没有推进，运行态停在认领时的样子
    advanced = entry != "job-timeout"
    claimed = "2026-11-08T10:09:00+00:00" if entry == "deadline" else "2026-11-08T10:04:50+00:00"
    running = [meta_item, _expected_state_item(
        status="running", status_group="live", write_seq=2 if advanced else 1, claim_count=1, high_water_mark=1 if advanced else None,
        jobs={"a": {"status": "running", "claimed_at": claimed, "claim_token": "c1a1c1a1c1a1c1a1",
                    **({"session_id": "s"} if advanced else {})}})]
    assert typed(_runs_items(cloud_env)) == typed(running)

    fake_ecs.undescribable = set()
    exits = _invoke_stop(entry, ("a",))

    converged = "timeout-converge: run=run-1 scope=a 找不到这个 job 的 task，也没有它的退出记录，写下一条判为超时、退出码未知的退出记录"
    assert typed(exits) == typed([LambdaExit(ok, [
        "reconciler: run run-1 advanced (not done)",
        "truncated: run=run-1 scope=a 的事件流在一条不合协议的事件处截断，这时已过它的截止时刻（job 的墙钟预算用尽），按超时停止", converged]
        if truncated else [converged, "kicker: run run-1 done + committed", "sweep: run run-1：没有列出仍在执行的 task"], [], [])])
    # 定时触发的两个入口在推进写成终态之后清扫一次
    assert typed((fake_ecs.listed, fake_ecs.described, fake_ecs.stopped, fake_ecs.run_tasks)) == typed((
        listing * 2 + ([] if truncated else [_SWEEP_LIST[2]]), batches * 2, [], []))
    assert typed(_events_log(cloud_env, "a").records()) == typed(
        _seeded_records("a", truncated=truncated, written=written) + [_exit_record("a", None, True)])
    # 定时触发的两个入口在补写之后推进、结束这个 run：job 到点停止那一路是 job 自己超时，a 记 error；期限那一次是 run 到了允许运行的
    # 时间，a 记 aborted。截断停止那一路先推进、后补写，运行态不变
    ended = "aborted" if entry == "deadline" else "error"
    assert typed(_runs_items(cloud_env)) == typed(running if truncated else [meta_item, _expected_state_item(
        status=ended, status_group=ended, write_seq=3, claim_count=1, high_water_mark=1, ended_at="2026-11-08T10:10:00+00:00",
        jobs={"a": {"status": ended, "claimed_at": claimed, "session_id": "s", "result_id": "5eed5eed5eed5eed"}})])


def test_a_job_the_defensive_scan_cannot_locate_is_only_logged(cloud_env, fake_ecs, monkeypatch):
    """防御性超时扫描经 job 到点停止处置已过截止时刻加余量的 job，这一遍定位不了某个 job 的 task 时与扫描里别的处置失败同一取法：
    扫描的失败隔离在调用之内（ADR 0054 决策九第 2 条「失败与批的隔离」）。a、b、c 的 task 里 b 的那个取不到描述：a、c 照常停下，b 不停、
    a、b、c 都没有写下退出记录；这条流记录照常成功返回、不重试，日志说没有处置 b 与原因、这一次不再重试。"""
    import types

    from gherkai_core.adapters.run_store import ddb
    from gherkai_runtime import compose

    monkeypatch.setattr(compose, "now", lambda: _dt.datetime.fromisoformat(_STOP_NOW))
    claim_tokens = iter([f"c1a{n}" * 4 for n in range(1, 4)])  # 认领标记由 `ddb.secrets` 按认领的先后给出
    monkeypatch.setattr(ddb, "secrets", types.SimpleNamespace(token_hex=lambda nbytes: next(claim_tokens)))
    _seed_claimed_run(cloud_env, ["a", "b", "c"], deadline_at="2999-01-01T00:00:00+00:00")  # 认领加预算早已过去
    meta_item = _runs_items(cloud_env)[0]
    for sid in ("a", "b", "c"):
        fake_ecs.add(f"arn:task/{sid}", scope_id=sid)
    fake_ecs.undescribable = {"arn:task/b"}

    said = ("run=run-1 scope=b 列出的 task 里有 1 个这一遍取不到状态，其余的都不是这个 job 的，无法确定它有没有 task，"
            "这次没有处置它")
    overdue = "已过截止时刻（job 的墙钟预算用尽）300 秒，超过余量 120 秒"
    assert typed(lambda_exit(reconciler.handler, {"Records": [_stream_record("run-1#a")]}, None)) == typed(LambdaExit(
        {"ok": True, "runs": ["run-1"]}, [
            "reconciler: run run-1 advanced (not done)",
            f"defensive-timeout: run=run-1 scope=a {overdue}", "timeout-stop: run=run-1 scope=a task=arn:task/a（job 的墙钟预算用尽）",
            f"defensive-timeout: run=run-1 scope=b {overdue}",
            f"defensive-timeout: run=run-1 scope=b 没有处置完，接着检查别的 job：{said}",
            f"defensive-timeout: run=run-1 scope=c {overdue}", "timeout-stop: run=run-1 scope=c task=arn:task/c（job 的墙钟预算用尽）",
            f"reconciler: run run-1 超时兜底检查未完成，这次不再重试，这个 run 之后再推进时会再检查：{said}"], [], []))

    # 扫描逐个 job 列 task；a 停下之后它的 task 列在已停止的列表里
    listing = [{"cluster": "gherkai-cluster", "startedBy": "run-1", "desiredStatus": "RUNNING"},
               {"cluster": "gherkai-cluster", "startedBy": "run-1", "desiredStatus": "STOPPED"}]
    budget = "gherkai-job-timeout: scope exceeded 300s budget"
    assert typed((fake_ecs.listed, fake_ecs.described, fake_ecs.stopped, fake_ecs.run_tasks)) == typed((
        listing * 3, [["arn:task/a", "arn:task/b", "arn:task/c"], ["arn:task/b", "arn:task/c", "arn:task/a"],
                      ["arn:task/b", "arn:task/c", "arn:task/a"]],
        [{"cluster": "gherkai-cluster", "task": "arn:task/a", "reason": budget},
         {"cluster": "gherkai-cluster", "task": "arn:task/c", "reason": budget}], []))
    # 只发 StopTask：没有写下退出记录，三个 job 仍在执行；推进没有读到事件，高水位记为 0
    assert [_events_log(cloud_env, sid).records() for sid in ("a", "b", "c")] == [[], [], []]
    assert typed(_runs_items(cloud_env)) == typed([meta_item, _expected_state_item(
        status="running", status_group="live", write_seq=3, claim_count=3, high_water_mark=0,
        jobs={sid: {"status": "running", "claimed_at": _CLAIMED, "claim_token": f"c1a{n}" * 4}
              for n, sid in enumerate(("a", "b", "c"), start=1)})])


def _truncated_job_detail(*, error_type: str, message: str) -> dict:
    """`_seed_truncated_run` 里 job a 写成 error 之后点名的那一份判定明细：运行定义取自种子，没有用量、产物与场景的明细。"""
    return {"job": {"scope_id": "a", "scope_name": "a", "engine": "novaact",
                    "scenarios": [{"id": "a:1", "name": "s", "steps": [{"index": 0, "keyword": "Given", "text": "x"}]}],
                    "assertion_votes": 1, "timeout_s": 300.0, "target": {"device": "desktop", "ui_kind": "web"}, "device_request": None},
            "status": "error", "duration_ms": None, "total_tokens": None, "total_time_worked_s": None, "session_id": "s",
            "error_type": error_type, "message": message, "report_refs": [], "scenarios": []}


def test_a_truncated_job_before_its_cutoff_is_stopped_through_the_handler_and_judged_by_the_truncation(cloud_env, fake_ecs,
                                                                                                      monkeypatch, _advancer_calls):
    """截止之前：坏条目所在 scope 的流记录带起的推进停掉这个 job 的 task，停止原因是不带超时哨兵的那一句（不超过 1024 个字符）；退出记录
    到达之前它仍在执行、占着并发名额。STOPPED 事件原样带回这一句，观察者不记超时；退出键上的写带起的下一次推进把它写成 error
    （worker 异常，说明以截断的那一句开头），不再停 task。授权清单覆盖这一路发出的每一次调用（autouse 的核对）。"""
    import time
    import types

    import boto3
    from gherkai_core import named_details
    from gherkai_core.adapters.run_store import ddb
    from gherkai_runtime import compose

    # 认领标记由 `ddb.secrets` 给出，判定明细的标识由 `named_details.secrets` 给出（各只取一次）
    monkeypatch.setattr(compose, "now", lambda: _dt.datetime.fromisoformat(_STOP_NOW))
    claim_tokens = iter(["c1a1" * 4])
    monkeypatch.setattr(ddb, "secrets", types.SimpleNamespace(token_hex=lambda nbytes: next(claim_tokens)))
    result_ids = iter(["5eed" * 4])
    monkeypatch.setattr(named_details, "secrets", types.SimpleNamespace(token_hex=lambda nbytes: next(result_ids)))
    written_from = time.time()
    _seed_truncated_run(cloud_env, claimed_at=_iso_ago(10))
    written = (written_from, time.time())
    meta_item = _runs_items(cloud_env)[0]
    fake_ecs.add("arn:task/a", scope_id="a")

    assert typed(lambda_exit(reconciler.handler, {"Records": [_stream_record("run-1#a")]}, None)) == typed(LambdaExit(
        {"ok": True, "runs": ["run-1"]}, ["reconciler: run run-1 advanced (not done)",
                                          "truncated-stop: run=run-1 scope=a task=arn:task/a（事件流在一条不合协议的事件处截断）"], [], []))

    truncated = "gherkai: the worker sent an invalid event; stopping its task"
    listing = [{"cluster": "gherkai-cluster", "startedBy": "run-1", "desiredStatus": "RUNNING"},
               {"cluster": "gherkai-cluster", "startedBy": "run-1", "desiredStatus": "STOPPED"}]
    stopped = [{"cluster": "gherkai-cluster", "task": "arn:task/a", "reason": truncated}]
    assert typed((fake_ecs.listed, fake_ecs.described, fake_ecs.stopped, fake_ecs.run_tasks)) == typed((
        listing, [["arn:task/a"]], stopped, []))
    # 只发 StopTask：没有写下退出记录，a 仍在执行
    assert typed(_events_log(cloud_env, "a").records()) == typed(_seeded_records("a", truncated=True, written=written))
    assert typed(_runs_items(cloud_env)) == typed([meta_item, _expected_state_item(
        status="running", status_group="live", write_seq=2, claim_count=1, high_water_mark=1,
        jobs={"a": {"status": "running", "claimed_at": "2026-11-08T10:09:50+00:00", "session_id": "s", "claim_token": "c1a1c1a1c1a1c1a1"}})])
    assert typed(_observed_stop(truncated)) == typed(LambdaExit(
        {"ok": True, "run_id": "run-1", "scope_id": "a", "exit_code": 143, "timed_out": False, "reason": None, "exited_at": None},
        ["exit_observer: task_exited run=run-1 scope=a exit=143 timed_out=False exited_at=None"], [], []))

    assert typed(lambda_exit(reconciler.handler, {"Records": [_exit_stream_record("run-1", "a")]}, None)) == typed(LambdaExit(
        {"ok": True, "runs": ["run-1"]}, ["reconciler: run run-1 done + committed", "sweep: run run-1：没有列出仍在执行的 task"], [], []))

    assert typed(_runs_items(cloud_env)) == typed([meta_item, _expected_state_item(
        status="error", status_group="error", write_seq=3, claim_count=1, high_water_mark=1, ended_at="2026-11-08T10:10:00+00:00",
        jobs={"a": {"status": "error", "claimed_at": "2026-11-08T10:09:50+00:00", "session_id": "s", "result_id": "5eed5eed5eed5eed"}})])
    detail = boto3.client("s3", region_name="us-east-1").get_object(
        Bucket=_BUCKET, Key="reports/run-1/jobs/5eed5eed5eed5eed.json")["Body"].read()
    assert json_doc(detail.decode("utf-8"), end="") == _truncated_job_detail(
        error_type="engine_error", message="worker 异常：事件行不是 JSON；事件记录在这里中断，之后开过的远程会话可能没有记全，需要时请到控制台核对")
    # 不再停 task：只多了推进写成终态之后的那次清扫的列举
    assert typed((fake_ecs.listed, fake_ecs.described, fake_ecs.stopped, fake_ecs.run_tasks)) == typed((
        listing + [_SWEEP_LIST[2]], [["arn:task/a"]], stopped, []))
    assert _uncovered(_advancer_calls) == []


@pytest.mark.parametrize("claimed_at, reason, said, why", [
    pytest.param(lambda: _iso_ago(310), "gherkai-job-timeout: scope exceeded 300s budget",
                 "这时已过它的截止时刻（job 的墙钟预算用尽）", "job 的墙钟预算用尽", id="past-the-cutoff"),
    pytest.param(lambda: "2026-11-08T10:00:00",
                 "gherkai-job-timeout: scope's time limit could not be recomputed; stopping it as overdue",
                 "截止时刻算不出，按已到处理", "截止时刻算不出，按已到处理", id="claim-time-unreadable"),
])
def test_a_truncated_job_past_its_cutoff_is_stopped_as_a_timeout_through_the_handler(cloud_env, fake_ecs, monkeypatch, claimed_at,
                                                                                     reason, said, why):
    """截止之后（这里过了 10 秒，不到防御扫的余量），或认领时刻读不出、截止时刻算不出：按超时停，停止原因与 job 到点停止相同、以超时
    哨兵开头，STOPPED 事件带回之后观察者记超时。日志按实情说，截断那一行与到点停止那条停止分支发出停止的那一行都是：截止之后的说已过
    截止时刻、起作用的是哪一个；截止时刻算不出的只说算不出、按已到处理，不说已过。截止之后的那个 job 在观察者那次写带来的推进里写成
    error、`timeout`，说明里仍带截断的那一句。"""
    import types

    import boto3
    from gherkai_core import named_details
    from gherkai_core.adapters.run_store import ddb
    from gherkai_runtime import compose

    # 认领标记由 `ddb.secrets` 给出，判定明细的标识由 `named_details.secrets` 给出（各只取一次）
    monkeypatch.setattr(compose, "now", lambda: _dt.datetime.fromisoformat(_STOP_NOW))
    claim_tokens = iter(["c1a1" * 4])
    monkeypatch.setattr(ddb, "secrets", types.SimpleNamespace(token_hex=lambda nbytes: next(claim_tokens)))
    result_ids = iter(["5eed" * 4])
    monkeypatch.setattr(named_details, "secrets", types.SimpleNamespace(token_hex=lambda nbytes: next(result_ids)))
    _seed_truncated_run(cloud_env, claimed_at=claimed_at())
    meta_item = _runs_items(cloud_env)[0]
    fake_ecs.add("arn:task/a", scope_id="a")

    assert typed(lambda_exit(reconciler.handler, {"Records": [_stream_record("run-1#a")]}, None)) == typed(LambdaExit(
        {"ok": True, "runs": ["run-1"]}, [
            "reconciler: run run-1 advanced (not done)",
            f"truncated: run=run-1 scope=a 的事件流在一条不合协议的事件处截断，{said}，按超时停止",
            f"timeout-stop: run=run-1 scope=a task=arn:task/a（{why}）"], [], []))

    listing = [{"cluster": "gherkai-cluster", "startedBy": "run-1", "desiredStatus": "RUNNING"},
               {"cluster": "gherkai-cluster", "startedBy": "run-1", "desiredStatus": "STOPPED"}]
    stopped = [{"cluster": "gherkai-cluster", "task": "arn:task/a", "reason": reason}]
    assert typed((fake_ecs.listed, fake_ecs.described, fake_ecs.stopped, fake_ecs.run_tasks)) == typed((
        listing, [["arn:task/a"]], stopped, []))
    assert typed(_observed_stop(reason)) == typed(LambdaExit(
        {"ok": True, "run_id": "run-1", "scope_id": "a", "exit_code": 143, "timed_out": True, "reason": None, "exited_at": None},
        ["exit_observer: task_exited run=run-1 scope=a exit=143 timed_out=True exited_at=None"], [], []))

    past = reason.endswith("budget")
    assert typed(lambda_exit(reconciler.handler, {"Records": [_exit_stream_record("run-1", "a")]}, None)) == typed(LambdaExit(
        {"ok": True, "runs": ["run-1"]},
        ["reconciler: run run-1 done + committed", "sweep: run run-1：没有列出仍在执行的 task"] if past
        else ["reconciler: run run-1 advanced (not done)"], [], []))
    # 认领时刻读不出的 job 写不了终态，停止原因的取法不决定判定
    assert typed(_runs_items(cloud_env)) == typed([meta_item, _expected_state_item(
        status="error", status_group="error", write_seq=3, claim_count=1, high_water_mark=1, ended_at="2026-11-08T10:10:00+00:00",
        jobs={"a": {"status": "error", "claimed_at": "2026-11-08T10:04:50+00:00", "session_id": "s", "result_id": "5eed5eed5eed5eed"}})
        if past else _expected_state_item(
        status="running", status_group="live", write_seq=2, claim_count=1, high_water_mark=1,
        jobs={"a": {"status": "running", "claimed_at": "2026-11-08T10:00:00", "session_id": "s", "claim_token": "c1a1c1a1c1a1c1a1"}})])
    assert typed((fake_ecs.listed, fake_ecs.described, fake_ecs.stopped, fake_ecs.run_tasks)) == typed((
        listing + ([_SWEEP_LIST[2]] if past else []), [["arn:task/a"]], stopped, []))
    if past:
        detail = boto3.client("s3", region_name="us-east-1").get_object(
            Bucket=_BUCKET, Key="reports/run-1/jobs/5eed5eed5eed5eed.json")["Body"].read()
        assert json_doc(detail.decode("utf-8"), end="") == _truncated_job_detail(
            error_type="timeout", message="job 超时（预算 300s，已中止）；事件流被截断：worker 异常：事件行不是 JSON；"
                                          "事件记录在这里中断，之后开过的远程会话可能没有记全，需要时请到控制台核对")


@pytest.mark.parametrize("task, claimed_ago, expected_exit, said", [
    pytest.param({"desired": "STOPPED", "last": "DEPROVISIONING"}, 10, None,
                 ["truncated-noop: run=run-1 scope=a task=arn:task/a 正在停止，等它的退出事件到达之后再收尾"], id="stopping"),
    pytest.param({"desired": "STOPPED", "last": "STOPPED", "exitCode": 0, "stoppedReason": "Essential container in task exited"},
                 10, (0, False),
                 ["truncated-converge: run=run-1 scope=a task=arn:task/a 已停止，按这一遍取到的 task 状态写下退出记录（exit=0，超时停止：否）"],
                 id="stopped-without-an-exit-record"),
    pytest.param(None, 10, None,
                 ["truncated-noop: run=run-1 scope=a 的事件流在一条不合协议的事件处截断，运行中与已停止的 task 里都找不到它；截止时刻未到，"
                  "这次什么也不写，留给之后的调用与它自己的到点停止"], id="not-listed-before-the-cutoff"),
    pytest.param(None, 310, (None, True),
                 ["truncated: run=run-1 scope=a 的事件流在一条不合协议的事件处截断，这时已过它的截止时刻（job 的墙钟预算用尽），按超时停止",
                  "timeout-converge: run=run-1 scope=a 找不到这个 job 的 task，也没有它的退出记录，写下一条判为超时、退出码未知的退出记录"],
                 id="not-listed-past-the-cutoff"),
])
def test_a_truncated_job_reuses_the_stop_branch_through_the_handler(cloud_env, fake_ecs, monkeypatch, task, claimed_ago,
                                                                    expected_exit, said):
    """按截断停复用 job 到点停止的那一条停止分支：正在停止的不动；已停止而没有退出记录的按 task 对象写下退出记录（与观察者同一算法）；
    两个列表都找不到时截止之前什么也不写，截止之后（按超时停）补写判为超时的未知退出。这几种都不发 StopTask。"""
    import time
    import types

    from gherkai_core.adapters.run_store import ddb
    from gherkai_runtime import compose

    monkeypatch.setattr(compose, "now", lambda: _dt.datetime.fromisoformat(_STOP_NOW))
    claim_tokens = iter(["c1a1" * 4])  # 认领标记由 `ddb.secrets` 给出（只取一次）
    monkeypatch.setattr(ddb, "secrets", types.SimpleNamespace(token_hex=lambda nbytes: next(claim_tokens)))
    written_from = time.time()
    _seed_truncated_run(cloud_env, claimed_at=_iso_ago(claimed_ago))
    written = (written_from, time.time())
    meta_item = _runs_items(cloud_env)[0]
    if task is not None:
        fake_ecs.add("arn:task/a", scope_id="a", **task)

    assert typed(lambda_exit(reconciler.handler, {"Records": [_stream_record("run-1#a")]}, None)) == typed(LambdaExit(
        {"ok": True, "runs": ["run-1"]}, ["reconciler: run run-1 advanced (not done)", *said], [], []))

    assert typed((fake_ecs.listed, fake_ecs.described, fake_ecs.stopped, fake_ecs.run_tasks)) == typed((
        [{"cluster": "gherkai-cluster", "startedBy": "run-1", "desiredStatus": "RUNNING"},
         {"cluster": "gherkai-cluster", "startedBy": "run-1", "desiredStatus": "STOPPED"}],
        [] if task is None else [["arn:task/a"]], [], []))
    assert typed(_events_log(cloud_env, "a").records()) == typed(
        _seeded_records("a", truncated=True, written=written) + ([] if expected_exit is None else [_exit_record("a", *expected_exit)]))
    # 推进在停止之前：这一次写下的退出记录要到下一次推进才投影，a 仍在执行
    claimed = {10: "2026-11-08T10:09:50+00:00", 310: "2026-11-08T10:04:50+00:00"}[claimed_ago]
    assert typed(_runs_items(cloud_env)) == typed([meta_item, _expected_state_item(
        status="running", status_group="live", write_seq=2, claim_count=1, high_water_mark=1,
        jobs={"a": {"status": "running", "claimed_at": claimed, "session_id": "s", "claim_token": "c1a1c1a1c1a1c1a1"}})])


def test_only_the_truncated_jobs_written_in_the_batch_have_their_tasks_listed(cloud_env, fake_ecs, monkeypatch):
    """别的 job 的事件带起的推进只投影、不为事件流截断的 job 列 task：只带 b 的一批不调 ECS（b 没有截断、没有过截止时刻）；带 a 的一批才停 a。"""
    from gherkai_runtime import compose

    monkeypatch.setattr(compose, "now", lambda: _dt.datetime.fromisoformat(_STOP_NOW))
    _seed_truncated_run(cloud_env, claimed_at=_iso_ago(10), running=("b",))
    fake_ecs.add("arn:task/a", scope_id="a")
    fake_ecs.add("arn:task/b", scope_id="b")

    assert typed(lambda_exit(reconciler.handler, {"Records": [_stream_record("run-1#b")]}, None)) == typed(LambdaExit(
        {"ok": True, "runs": ["run-1"]}, ["reconciler: run run-1 advanced (not done)"], [], []))
    assert (fake_ecs.listed, fake_ecs.described, fake_ecs.stopped, fake_ecs.run_tasks) == ([], [], [], [])

    assert typed(lambda_exit(reconciler.handler, {"Records": [_stream_record("run-1#b"), _stream_record("run-1#a")]},
                             None)) == typed(LambdaExit(
        {"ok": True, "runs": ["run-1"]}, ["reconciler: run run-1 advanced (not done)",
                                          "truncated-stop: run=run-1 scope=a task=arn:task/a（事件流在一条不合协议的事件处截断）"], [], []))
    assert typed((fake_ecs.listed, fake_ecs.described, fake_ecs.stopped, fake_ecs.run_tasks)) == typed((
        [{"cluster": "gherkai-cluster", "startedBy": "run-1", "desiredStatus": "RUNNING"},
         {"cluster": "gherkai-cluster", "startedBy": "run-1", "desiredStatus": "STOPPED"}], [["arn:task/a", "arn:task/b"]],
        [{"cluster": "gherkai-cluster", "task": "arn:task/a", "reason": "gherkai: the worker sent an invalid event; stopping its task"}],
        []))


_KICKER_PATHS = {
    "state-insert": lambda: reconciler.kicker_handler({"Records": [_runs_stream_record("run-1")]}, None),
    "job-timeout": lambda: reconciler.kicker_handler({"run_id": "run-1", "timeout_scope": "b"}, None),
    "deadline": lambda: reconciler.kicker_handler(_DEADLINE, None),
}


@pytest.mark.parametrize("entry", ["deadline", "job-timeout", "state-insert"])
def test_advances_the_kicker_brings_do_not_stop_truncated_jobs(cloud_env, fake_ecs, monkeypatch, entry):
    """kicker 带来的推进（STATE 条目的新建之后的首轮推进、job 到点停止的触发、期限那一次）不是 events 表的流记录带来的：只投影，不为事件
    流截断的 job 列 task。a 截断、在执行，期限 30 秒之前已过（a 的截止时刻随之已过，但不到防御扫的余量）；b 还没有启动，它的到点停止
    不动手。期限那一次照它自己的做法停下 a（以超时哨兵开头、整个 run 列一次 task），之后的推进不再为截断列 task。"""
    from gherkai_runtime import compose

    monkeypatch.setattr(compose, "now", lambda: _dt.datetime.fromisoformat(_STOP_NOW))
    _seed_truncated_run(cloud_env, claimed_at=_iso_ago(60), pending=("b",), deadline_at=_iso_ago(30))
    fake_ecs.add("arn:task/a", scope_id="a")

    event = {"state-insert": {"Records": [_runs_stream_record("run-1")]}, "job-timeout": {"run_id": "run-1", "timeout_scope": "b"},
             "deadline": _DEADLINE}[entry]
    advanced = "kicker: run run-1 advanced (not done)"
    assert typed(lambda_exit(reconciler.kicker_handler, event, None)) == typed(LambdaExit({"ok": True, "runs": ["run-1"]}, {
        "deadline": ["timeout-stop: run=run-1 scope=a task=arn:task/a（run 已到允许运行的时间）", advanced],
        "job-timeout": [advanced],
        "state-insert": ["kicker: run run-1 到允许运行的时间那一次的时刻 2026-11-08T10:09:30+00:00 已过，不建这次定时触发",
                         "kicker: run run-1 允许运行的时间再过 5 分钟那一次的定时触发建好（2026-11-08T10:15:00+00:00）", advanced],
    }[entry], [], []))

    # 期限那一次照它自己的做法整个 run 列一次 task、以超时哨兵开头的原因停下 a；其余两条路径不调用 ECS
    if entry == "deadline":
        assert typed((fake_ecs.listed, fake_ecs.described, fake_ecs.stopped, fake_ecs.run_tasks)) == typed((
            [{"cluster": "gherkai-cluster", "startedBy": "run-1", "desiredStatus": "RUNNING"},
             {"cluster": "gherkai-cluster", "startedBy": "run-1", "desiredStatus": "STOPPED"}], [["arn:task/a"]],
            [{"cluster": "gherkai-cluster", "task": "arn:task/a", "reason": _STOP_DEADLINE_REASON}], []))
    else:
        assert (fake_ecs.listed, fake_ecs.described, fake_ecs.stopped, fake_ecs.run_tasks) == ([], [], [], [])


def test_a_failure_to_stop_one_truncated_job_does_not_fail_the_batch(cloud_env, fake_ecs, monkeypatch, _advancer_calls):
    """两个事件流截断的 job 里一个的 StopTask 失败：另一个照常停下，失败隔离在这次调用之内、只记日志，这一批流记录不重试（handler
    不抛出）。替身实例上换掉的 `stop_task` 先记下每一次尝试，再把停 b 的那次调用直接转交给记录包装，照常记下。"""
    from gherkai_core.adapters.run_store import jobs_object
    from gherkai_runtime import compose

    monkeypatch.setattr(jobs_object, "_new_segment", lambda: _JOBS_SEGMENT)
    monkeypatch.setattr(compose, "now", lambda: _dt.datetime.fromisoformat(_STOP_NOW))
    _seed_truncated_run(cloud_env, claimed_at=_iso_ago(10), truncated=("a", "b"))
    fake_ecs.add("arn:task/a", scope_id="a")
    fake_ecs.add("arn:task/b", scope_id="b")
    real_stop = fake_ecs.stop_task
    stop_attempts: list[dict] = []

    def stop_task(**kw):
        stop_attempts.append(kw)
        if kw["task"] == "arn:task/a":
            raise RuntimeError("StopTask 被限流")
        return real_stop(**kw)

    fake_ecs.stop_task = stop_task

    assert typed(lambda_exit(reconciler.handler, {"Records": [_stream_record("run-1#a"), _stream_record("run-1#b")]},
                             None)) == typed(LambdaExit(
        {"ok": True, "runs": ["run-1"]}, [
            "reconciler: run run-1 advanced (not done)",
            "truncated-stop: run=run-1 scope=b task=arn:task/b（事件流在一条不合协议的事件处截断）",
            "truncated: run run-1 有 1 个事件流截断的 job 这一遍没有处置完：a：StopTask 被限流",
            "reconciler: run run-1 事件流截断的 job 没有全部停下或写成退出记录，这次不再重试；它之后再写入事件时会再处置，"
            "到了截止时刻由它自己的到点停止处理：StopTask 被限流"], [], []))

    truncated = "gherkai: the worker sent an invalid event; stopping its task"
    listing = [{"cluster": "gherkai-cluster", "startedBy": "run-1", "desiredStatus": "RUNNING"},
               {"cluster": "gherkai-cluster", "startedBy": "run-1", "desiredStatus": "STOPPED"}]
    assert typed((fake_ecs.listed, fake_ecs.described, stop_attempts, fake_ecs.stopped, fake_ecs.run_tasks)) == typed((
        listing, [["arn:task/a", "arn:task/b"]],
        [{"cluster": "gherkai-cluster", "task": f"arn:task/{sid}", "reason": truncated} for sid in ("a", "b")],
        [{"cluster": "gherkai-cluster", "task": "arn:task/b", "reason": truncated}], []))

    def events_query(scope_id: str) -> tuple:
        return ("dynamodb", "Query", {
            "TableName": "gherkai-events", "KeyConditionExpression": "#pk = :pk", "ExpressionAttributeNames": {"#pk": "pk"},
            "ExpressionAttributeValues": {":pk": {"S": f"run-1#{scope_id}"}}, "ConsistentRead": True, "ScanIndexForward": True})

    def running_projection(scope_id: str) -> tuple:
        return ("dynamodb", "UpdateItem", {
            "TableName": "gherkai-runs", "Key": {"run_id": "run-1", "item_type": "STATE"},
            "UpdateExpression": "SET jobs.#sid.#st = :st, #ws = if_not_exists(#ws, :ws0) + :ws1, #st = :rst, #sg = :rsg, "
                                "jobs.#sid.session_id = :sess, jobs.#sid.claimed_at = :cat",
            "ConditionExpression": "(attribute_not_exists(high_water_mark) OR high_water_mark <= :h) AND jobs.#sid.#st IN (:pending, "
                                   ":running) AND (jobs.#sid.#st <> :st OR attribute_not_exists(jobs.#sid.session_id) OR "
                                   "jobs.#sid.session_id <> :sess OR attribute_not_exists(jobs.#sid.claimed_at) OR jobs.#sid.claimed_at "
                                   "<> :cat) AND #st IN (:pending, :running)",
            "ExpressionAttributeNames": {"#sg": "status_group", "#sid": scope_id, "#st": "status", "#ws": "write_seq"},
            "ExpressionAttributeValues": {":cat": "2026-11-08T10:09:50+00:00", ":h": 1, ":pending": "pending", ":rsg": "live",
                                          ":rst": "running", ":running": "running", ":sess": "s", ":st": "running", ":ws0": 0,
                                          ":ws1": 1}})

    # 替身实例上换掉的 `stop_task` 把停 b 的那次调用转交给记录包装，照常记下；停 a 的那次在转交之前抛出
    assert typed(_calls(_advancer_calls)) == typed([
        _state_read(), _head_read(), _JOBS_OBJECT_READ, _state_read(), events_query("a"), events_query("b"),
        ("dynamodb", "UpdateItem", {
            "TableName": "gherkai-runs", "Key": {"run_id": "run-1", "item_type": "STATE"}, "UpdateExpression": "SET high_water_mark = :h",
            "ConditionExpression": "(attribute_not_exists(high_water_mark) OR high_water_mark <= :h) AND #st IN (:pending, :running)",
            "ExpressionAttributeNames": {"#st": "status"},
            "ExpressionAttributeValues": {":h": 1, ":pending": "pending", ":running": "running"}}),
        running_projection("a"), running_projection("b"),
        ("ecs", "ListTasks", listing[0]), ("ecs", "ListTasks", listing[1]),
        ("ecs", "DescribeTasks", {"cluster": "gherkai-cluster", "tasks": ["arn:task/a", "arn:task/b"]}),
        ("ecs", "StopTask", {"cluster": "gherkai-cluster", "task": "arn:task/b", "reason": truncated}), _state_read()])


@pytest.mark.parametrize("a_write_fails", [True, False], ids=["with-a-write-failure", "only-the-unlocated-job"])
def test_the_truncation_summary_counts_the_jobs_that_cannot_be_located(cloud_env, fake_ecs, monkeypatch, a_write_fails,
                                                                       _advancer_calls):
    """停掉事件流截断的 job 时，汇总的人数与清单包括这一遍定位不了的 job（原因是它那一句说明），不只数处置失败的。a、b 的 task 已停止、
    没有退出记录，按 task 对象写退出记录时 a 的写入被限流（另一组不限流）、b 的写成；c 的 task 在执行而取不到描述，定位不了。定位不了
    不算失败：c 不停、不写、仍在执行，照旧另记一行、留给之后的调用；带来这次调用的流记录不重试（handler 照常返回），推进一次。只数处置
    失败时汇总说 1 个、只列 a，照汇总追查会漏掉仍在执行的 c。只有 c 没有处置完时同样记这一行汇总（1 个、只列 c），调用照常返回，没有
    处置失败、不记停不下的那一行。三个 job 共用整个 run 的一遍列举与一批描述，不逐个 job 再列、再描述。

    这一次调用的出口整份比对：返回值与标准输出的每一行，标准错误与日志记录为空；handler 发出的调用与 ECS 替身记下的调用整份比对；
    events 表的全部条目与运行态整份读回比对。jobs 对象键里的随机段先由输入固定。"""
    import time

    import gherkai_core.reconcile as _cr
    from gherkai_core.adapters.run_store import jobs_object

    monkeypatch.setattr(jobs_object, "_new_segment", lambda: _JOBS_SEGMENT)
    claimed = _iso_ago(10)
    seeded_from = int(time.time())
    store = _seed_truncated_run(cloud_env, claimed_at=claimed, truncated=("a", "b", "c"))
    seeded_to = int(time.time())
    for sid in ("a", "b"):
        fake_ecs.add(f"arn:task/{sid}", scope_id=sid, desired="STOPPED", last="STOPPED", exitCode=0)
    fake_ecs.add("arn:task/c", scope_id="c")
    fake_ecs.undescribable = {"arn:task/c"}
    if a_write_fails:
        _exit_write_throttled_for(monkeypatch, "a")
    ticks: list[int] = []
    real_tick = _cr.tick
    monkeypatch.setattr(_cr, "tick", lambda *a, **kw: ticks.append(1) or real_tick(*a, **kw))

    throttled = "An error occurred (ProvisionedThroughputExceededException) when calling the PutItem operation: slow down"
    converged = "已停止，按这一遍取到的 task 状态写下退出记录（exit=0，超时停止：否）"
    c_skipped = ("truncated-skip: run=run-1 scope=c 列出的 task 里有 1 个这一遍取不到状态，其余的都不是这个 job 的，无法确定它有没有 "
                 "task，这次不处置它，留给之后的调用")
    c_cause = ("c：run=run-1 scope=c 列出的 task 里有 1 个这一遍取不到状态，其余的都不是这个 job 的，无法确定它有没有 task，"
               "这次没有处置它")
    if a_write_fails:
        printed = [
            "reconciler: run run-1 advanced (not done)",
            f"truncated-converge: run=run-1 scope=b task=arn:task/b {converged}",
            c_skipped,
            f"truncated: run run-1 有 2 个事件流截断的 job 这一遍没有处置完：a：{throttled}；{c_cause}",
            "reconciler: run run-1 事件流截断的 job 没有全部停下或写成退出记录，这次不再重试；它之后再写入事件时会再处置，到了截止时刻由"
            f"它自己的到点停止处理：{throttled}"]
    else:
        printed = [
            "reconciler: run run-1 advanced (not done)",
            f"truncated-converge: run=run-1 scope=a task=arn:task/a {converged}",
            f"truncated-converge: run=run-1 scope=b task=arn:task/b {converged}",
            c_skipped,
            f"truncated: run run-1 有 1 个事件流截断的 job 这一遍没有处置完：{c_cause}"]
    assert typed(lambda_exit(reconciler.handler, {"Records": [_stream_record(f"run-1#{sid}") for sid in ("a", "b", "c")]},
                             None)) == typed(LambdaExit({"ok": True, "runs": ["run-1"]}, printed, [], []))

    assert ticks == [1]
    listed = [{"cluster": "gherkai-cluster", "startedBy": "run-1", "desiredStatus": desired} for desired in ("RUNNING", "STOPPED")]
    described = [["arn:task/c", "arn:task/a", "arn:task/b"]]
    exit_put = {sid: ("dynamodb", "PutItem", {"TableName": "gherkai-events", "Item": {
        "pk": {"S": f"run-1#{sid}"}, "seq": {"N": "1000000000000000000"}, "item_type": {"S": "exit"}, "exit_code": {"N": "0"}}})
        for sid in ("a", "b")}
    # tick 替身之下（推进步骤里）的读写不记进 handler 发出的调用；a 的写入被限流时，注入的故障在记下这次调用之前抛出
    assert typed(_calls(_advancer_calls)) == typed([
        _state_read(), _head_read(),  # 闸：读运行态与提交记录的头，取 jobs 对象
        ("s3", "GetObject", {"Bucket": "gherkai-artifacts", "Key": f"definitions/run-1/{_JOBS_SEGMENT}.json"}),
        *(("ecs", "ListTasks", kw) for kw in listed),  # 整个 run 列一遍运行中与已停止的 task，描述一批
        ("ecs", "DescribeTasks", {"cluster": "gherkai-cluster", "tasks": described[0]}),
        *([] if a_write_fails else [exit_put["a"]]), exit_put["b"],  # 按 task 对象写退出记录
        _state_read(),  # 防御性超时扫描开头的重读
    ])
    # ECS 替身自己的记录另含推进步骤里发出的 ECS 调用
    assert typed((fake_ecs.listed, fake_ecs.described, fake_ecs.stopped, fake_ecs.run_tasks)) == typed((listed, described, [], []))

    # 种子数据的辅助按真实的墙钟写过期时刻（写入时刻加 7 天），用例固定不了，这一项按种子写入前后读到的时刻比
    expires = matching("<种子写入时刻加 7 天的秒数>",
                       lambda v: type(v) is Decimal and seeded_from + 7 * 24 * 3600 <= v <= seeded_to + 7 * 24 * 3600)

    def scope_items(sid: str, *, exited: bool) -> list[dict]:
        """events 表里这个 job 的条目，按 seq：开始事件、事件体不是 JSON 的条目，与写成的退出记录。"""
        return [{"pk": f"run-1#{sid}", "seq": Decimal(1), "body": f'{{"type":"scope_started","scopeId":"{sid}","sessionId":"s"}}',
                 "expires_at": expires},
                {"pk": f"run-1#{sid}", "seq": Decimal(2), "body": "not json", "expires_at": expires},
                *([{"pk": f"run-1#{sid}", "seq": Decimal(10 ** 18), "item_type": "exit", "exit_code": Decimal(0)}] if exited else [])]

    # scan 不保证条目的次序，按主键排
    assert typed(sorted(cloud_env["events"].scan(ConsistentRead=True)["Items"], key=lambda i: (i["pk"], i["seq"]))) == [
        *scope_items("a", exited=not a_write_fails), *scope_items("b", exited=True), *scope_items("c", exited=False)]
    assert typed(store.load_run_state("run-1")) == typed(RunState(
        run_id="run-1", status=Status.RUNNING,
        jobs={sid: JobState(scope_id=sid, status=Status.RUNNING, session_id="s", claimed_at=claimed, result_id=None, message=None)
              for sid in ("a", "b", "c")},
        started_at="t0", ended_at=None, high_water_mark=1, message=None, claim_count=3))


def test_a_truncation_adds_only_ecs_calls_and_a_normal_run_lists_no_tasks(cloud_env, fake_ecs, monkeypatch, _advancer_calls):
    """不新增读写（ADR 0034 机制二「事件流截断」小节「云端停掉被截断的 job 的 task」条末）：同样的一批流记录，事件流截断的 run（run-1）与
    正常的 run（run-2，第二条条目是一条正常的事件）各推进一次，DynamoDB 与 S3 的调用逐项相同（请求参数只差在 run 标识与投影写下的高水位：
    截断的 run 处理到截断之前的 seq 1，正常的 run 处理到 seq 2），只有截断的那一次多出 ECS 调用；正常的 run 不发 ListTasks。两次发出的
    调用都在授权清单里。两次调用的出口整份比对：返回值与标准输出的每一行，标准错误与日志记录为空。

    handler 发出的调用整份与写出的清单逐项比，两个 run 用同一份清单、按 run 标识与高水位拼出：只拿两边相比，每次推进都多出的读写（例如
    多读一次运行态）两边一起多、比不出来。runs 表的读写带上条目的种类（运行态 STATE、提交记录的头 META），运行态的每一次读都在清单里、
    各有出处。jobs 对象键里的随机段先由输入固定。"""
    from gherkai_core.adapters.run_store import jobs_object

    monkeypatch.setattr(jobs_object, "_new_segment", lambda: _JOBS_SEGMENT)
    claimed = _iso_ago(10)
    _seed_truncated_run(cloud_env, claimed_at=claimed, run_id="run-1")
    normal = _seed_run(cloud_env["runs"], run_id="run-2", deadline_at=_FAR_DEADLINE)
    assert normal.try_claim_job("run-2", "a", claimed_at=claimed) is True
    _write_entries(cloud_env, "run-2", "a", _started("a"), '{"type":"step_done","scenarioId":"a:1","stepIndex":0,"status":"passed"}')
    fake_ecs.add("arn:task/run-1-a", scope_id="a", started_by="run-1")
    fake_ecs.add("arn:task/run-2-a", scope_id="a", started_by="run-2")

    assert typed([lambda_exit(reconciler.handler, {"Records": [_stream_record(f"{run_id}#a")]}, None)
                  for run_id in ("run-1", "run-2")]) == typed([
        LambdaExit({"ok": True, "runs": ["run-1"]}, [
            "reconciler: run run-1 advanced (not done)",
            "truncated-stop: run=run-1 scope=a task=arn:task/run-1-a（事件流在一条不合协议的事件处截断）"], [], []),
        LambdaExit({"ok": True, "runs": ["run-2"]}, ["reconciler: run run-2 advanced (not done)"], [], [])])

    def advance(run_id: str, high_water_mark: int, ecs: list[tuple]) -> list[tuple]:
        """推进 run_id 一次时 handler 发出的调用，按先后；ecs 是投影写之后、防御性超时扫描之前的 ECS 调用。"""
        return [
            _state_read(run_id), _head_read(run_id),  # 闸：读运行态与提交记录的头，取 jobs 对象
            ("s3", "GetObject", {"Bucket": "gherkai-artifacts", "Key": f"definitions/{run_id}/{_JOBS_SEGMENT}.json"}),
            _state_read(run_id),  # 推进步骤：读运行态，全量读这个 scope 的事件
            ("dynamodb", "Query", {"TableName": "gherkai-events", "KeyConditionExpression": "#pk = :pk",
                                   "ExpressionAttributeNames": {"#pk": "pk"}, "ExpressionAttributeValues": {":pk": {"S": f"{run_id}#a"}},
                                   "ConsistentRead": True, "ScanIndexForward": True}),
            ("dynamodb", "UpdateItem", {  # 投影写：先写高水位，再写 a 与 run 的状态、a 的会话与认领时刻
                "TableName": "gherkai-runs", "Key": {"run_id": run_id, "item_type": "STATE"},
                "UpdateExpression": "SET high_water_mark = :h",
                "ConditionExpression": "(attribute_not_exists(high_water_mark) OR high_water_mark <= :h) AND #st IN (:pending, :running)",
                "ExpressionAttributeNames": {"#st": "status"},
                "ExpressionAttributeValues": {":h": high_water_mark, ":pending": "pending", ":running": "running"}}),
            ("dynamodb", "UpdateItem", {
                "TableName": "gherkai-runs", "Key": {"run_id": run_id, "item_type": "STATE"},
                "UpdateExpression": "SET jobs.#sid.#st = :st, #ws = if_not_exists(#ws, :ws0) + :ws1, #st = :rst, #sg = :rsg, "
                                    "jobs.#sid.session_id = :sess, jobs.#sid.claimed_at = :cat",
                "ConditionExpression": "(attribute_not_exists(high_water_mark) OR high_water_mark <= :h) AND jobs.#sid.#st IN (:pending, "
                                       ":running) AND (jobs.#sid.#st <> :st OR attribute_not_exists(jobs.#sid.session_id) OR "
                                       "jobs.#sid.session_id <> :sess OR attribute_not_exists(jobs.#sid.claimed_at) OR "
                                       "jobs.#sid.claimed_at <> :cat) AND #st IN (:pending, :running)",
                "ExpressionAttributeNames": {"#sg": "status_group", "#sid": "a", "#st": "status", "#ws": "write_seq"},
                "ExpressionAttributeValues": {":cat": claimed, ":h": high_water_mark, ":pending": "pending", ":rsg": "live",
                                              ":rst": "running", ":running": "running", ":sess": "s", ":st": "running", ":ws0": 0,
                                              ":ws1": 1}}),
            *ecs,
            _state_read(run_id),  # 防御性超时扫描开头的重读
        ]

    stop_reason = "gherkai: the worker sent an invalid event; stopping its task"
    assert typed(_calls(_advancer_calls)) == typed(advance("run-1", 1, [
        ("ecs", "ListTasks", {"cluster": "gherkai-cluster", "startedBy": "run-1", "desiredStatus": "RUNNING"}),
        ("ecs", "ListTasks", {"cluster": "gherkai-cluster", "startedBy": "run-1", "desiredStatus": "STOPPED"}),
        ("ecs", "DescribeTasks", {"cluster": "gherkai-cluster", "tasks": ["arn:task/run-1-a"]}),
        ("ecs", "StopTask", {"cluster": "gherkai-cluster", "task": "arn:task/run-1-a", "reason": stop_reason}),
    ]) + advance("run-2", 2, []))
    assert fake_ecs.stopped == [{"cluster": "gherkai-cluster", "task": "arn:task/run-1-a", "reason": stop_reason}]
    assert _uncovered(_advancer_calls) == []


def test_the_exit_observer_sends_only_a_put_item_through_its_low_level_client(cloud_env, monkeypatch):
    """退出观察者经低层 client 写退出记录，只发 events 表上的 PutItem（它的执行角色只有这一项，ADR 0033「资源清单」10.）。这一次调用的
    出口与发出的请求整份比对：请求参数是低层 client 的写法，每个属性带上类型。"""
    requests = aws_requests(monkeypatch)

    assert typed(lambda_exit(exit_observer.handler, {"detail": _stopped_detail("run-1", "a", 0)}, None)) == typed(LambdaExit(
        {"ok": True, "run_id": "run-1", "scope_id": "a", "exit_code": 0, "timed_out": False, "reason": None, "exited_at": None},
        ["exit_observer: task_exited run=run-1 scope=a exit=0 timed_out=False exited_at=None"], [], []))
    assert typed(requests) == typed([AwsRequest("dynamodb", "PutItem", {"TableName": "gherkai-events", "Item": {
        "pk": {"S": "run-1#a"}, "seq": {"N": "1000000000000000000"}, "item_type": {"S": "exit"}, "exit_code": {"N": "0"}}})])


def test_a_run_ended_elsewhere_during_the_advance_is_only_swept(cloud_env, fake_ecs, monkeypatch, _advancer_calls):
    """推进期间另一方先结束了 run（这里是用户一侧的处置，在推进步骤读完事件之后、终态写之前）：推进步骤交回了事件流截断、仍在执行的 a，
    但结果是 run 已结束（这一方为 b 发出的终态写报告 run 已结束），宿主走既有的收尾，只清扫：列一次运行中的 task、以清扫那一句停掉，
    不为单个 job 停 task，不补写退出记录、不生成报告、不再读运行态。

    这一次调用的出口整份比对：返回值与标准输出的两行（已结束、清扫），标准错误与日志记录为空；handler 发出的调用与 ECS 替身记下的调用
    整份比对；推进步骤交回的结果、用户一侧处置的结果、events 表的全部条目与运行态整份比对。组合根的墙钟固定在用例开始的那一刻，处置
    写下的结束时刻由它给出；jobs 对象键里的随机段先由输入固定。"""
    import time

    import gherkai_core.reconcile as _cr
    from gherkai_core.adapters.event_log import DdbEventLog
    from gherkai_core.adapters.run_store import jobs_object
    from gherkai_runtime import compose, settle

    now = compose.now()
    monkeypatch.setattr(compose, "now", lambda: now)
    monkeypatch.setattr(jobs_object, "_new_segment", lambda: _JOBS_SEGMENT)
    claimed, deadline = _iso_ago(10), _iso_ago(400)
    seeded_from = int(time.time())
    store = _seed_truncated_run(cloud_env, claimed_at=claimed, running=("b",), deadline_at=deadline)
    _write_entries(cloud_env, "run-1", "b", _started("b"), '{"type":"scenario_done","scenarioId":"b:1","status":"passed"}',
                   '{"type":"scope_done","scopeId":"b"}')
    seeded_to = int(time.time())
    _events_log(cloud_env, "b").record_exit("b", 0)
    fake_ecs.add("arn:task/a", scope_id="a")
    settled: list = []
    real_records = DdbEventLog.records

    def records_then_the_user_side_settles(self):
        recs = real_records(self)
        if not settled:
            settled.append(settle.settle_run(reconciler._backend().settle_target, "run-1", clock=compose.now, dry_run=False))
        return recs

    monkeypatch.setattr(DdbEventLog, "records", records_then_the_user_side_settles)
    results: list = []
    real_tick = _cr.tick
    monkeypatch.setattr(_cr, "tick", lambda *a, **kw: results.append(real_tick(*a, **kw)) or results[-1])

    assert typed(lambda_exit(reconciler.handler, {"Records": [_stream_record("run-1#a"), _stream_record("run-1#b")]},
                             None)) == typed(LambdaExit({"ok": True, "runs": ["run-1"]}, [
        "reconciler: run run-1 已结束，不再改写它的结果", "sweep: run run-1：停掉仍在执行的 1 个 task"], [], []))

    assert typed(results) == typed([_cr.TickResult(outcome=_cr.TickOutcome.ENDED, truncated_running=(
        JobState(scope_id="a", status=Status.RUNNING, session_id=None, claimed_at=claimed, result_id=None, message=None),))])
    assert typed(settled) == typed([settle.SettleResult(
        run_id="run-1", outcome=settle.Outcome.SETTLED, reason=settle.Reason.PAST_DEADLINE, definition=settle.DefinitionRead.READABLE,
        deadline=_dt.datetime.fromisoformat(deadline), definition_error=None, state_error=None, boundary=None, lock=None,
        lock_error=None, report_written=True, report_missing=None)])
    sweep_reason = "gherkai: the run has ended; stopping its remaining task"
    listed = {"cluster": "gherkai-cluster", "startedBy": "run-1", "desiredStatus": "RUNNING"}
    stopped = {"cluster": "gherkai-cluster", "task": "arn:task/a", "reason": sweep_reason}
    # tick 替身与读事件的替身之下（推进步骤与用户一侧的处置）的读写不记进 handler 发出的调用
    assert typed(_calls(_advancer_calls)) == typed([
        _state_read(), _head_read(),  # 闸：读运行态与提交记录的头，取 jobs 对象
        ("s3", "GetObject", {"Bucket": "gherkai-artifacts", "Key": f"definitions/run-1/{_JOBS_SEGMENT}.json"}),
        ("ecs", "ListTasks", listed), ("ecs", "StopTask", stopped),  # 清扫
    ])
    # ECS 替身自己的记录另含推进步骤里发出的 ECS 调用
    assert typed((fake_ecs.listed, fake_ecs.described, fake_ecs.stopped, fake_ecs.run_tasks)) == typed(([listed], [], [stopped], []))
    # 种子数据的辅助按真实的墙钟写过期时刻（写入时刻加 7 天），用例固定不了，这一项按种子写入前后读到的时刻比
    expires = matching("<种子写入时刻加 7 天的秒数>",
                       lambda v: type(v) is Decimal and seeded_from + 7 * 24 * 3600 <= v <= seeded_to + 7 * 24 * 3600)
    # scan 不保证条目的次序，按主键排；b 的退出记录是种子写下的，handler 没有写 events 表
    assert typed(sorted(cloud_env["events"].scan(ConsistentRead=True)["Items"], key=lambda i: (i["pk"], i["seq"]))) == [
        {"pk": "run-1#a", "seq": Decimal(1), "body": '{"type":"scope_started","scopeId":"a","sessionId":"s"}', "expires_at": expires},
        {"pk": "run-1#a", "seq": Decimal(2), "body": "not json", "expires_at": expires},
        {"pk": "run-1#b", "seq": Decimal(1), "body": '{"type":"scope_started","scopeId":"b","sessionId":"s"}', "expires_at": expires},
        {"pk": "run-1#b", "seq": Decimal(2), "body": '{"type":"scenario_done","scenarioId":"b:1","status":"passed"}',
         "expires_at": expires},
        {"pk": "run-1#b", "seq": Decimal(3), "body": '{"type":"scope_done","scopeId":"b"}', "expires_at": expires},
        {"pk": "run-1#b", "seq": Decimal(10 ** 18), "item_type": "exit", "exit_code": Decimal(0)}]
    # 清扫的停止原因不以超时哨兵开头：退出观察者从这样停下的 task 取到的退出不算超时
    assert typed(outcome(reconciler.exit_from_task, {"stoppedReason": sweep_reason, "containers": [{"exitCode": 143}]})) == (
        143, False, None, None)
    assert typed(store.load_run_state("run-1")) == typed(RunState(
        run_id="run-1", status=Status.ABORTED,
        jobs={sid: JobState(scope_id=sid, status=Status.ABORTED, session_id=None, claimed_at=claimed, result_id=None,
                            message="这个 run 已超过允许运行的时间，job 没有结果（已记为已结束）") for sid in ("a", "b")},
        started_at="t0", ended_at=now.isoformat(), high_water_mark=None, message="已超过允许运行的时间（已记为已结束）", claim_count=2))
