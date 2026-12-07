"""字段变异护栏（ADR 0024「事件的读法」条「字段变异用例是实施护栏」一句及其判据）：按字段表自动生成的事件行，两个方向。声称守的
范围是 `_event_mutations.py` 模块头列出的三条，范围之外的不算这里守的。

- 应当接受的一方写明预期接受，被拒即失败：每种事件各字段合法取值的整个笛卡儿积（只有违反 ADR 写明的两处字段关系的组合被拒，只解析）；
  可缺的键删掉与写成 null（字段关系照样成立时）、第 1 项的验收样例、官方 worker 的样本夹具（只是样本，不承担覆盖 worker 走得到的全部
  分支），这几样还走完流水线。
- 被接受的变异用例走完三种执行方式（前台、本机后台、云端）的全部流水线，直到命令行的机读输出：每一步都不抛错，机读输出是能按 UTF-8
  编码的标准 JSON，三种执行方式的终态（含各 job 的说明）、判定明细、CLI 的 status --json 与 explain --json、执行中的写按 JSON 的值
  连同类型相同（`_event_mutations.disagreements`，来源各路不同的量只记有没有与类型），每一路的明细归属对得上（status --json 的明细
  标识是运行态点名的那一份、属于这个 job）；报告的 report_index 只在前台与本机后台之间比，存下的明细与 manifest 只核是标准 JSON。
  护栏发现解析接受而之后出错的取值时，补进那个字段的取值范围（ADR 0024 同条），不在这里放宽。
- 被拒的用例只核三样：是协议违约的类型、说明有界、说明里不出现令牌原文；措辞与核对次序归解析的单测（core/tests/test_wire.py）。
被拒的事件行在三种执行方式下怎样收尾（事件流截断）不在这里核。

字段从 `wire.EVENT_SPECS` 枚举，用例生成与驱动见 `_event_mutations.py`。用例按（落点，路径）参数化，每一项循环全部取值，失败按（用例、
步骤、异常）汇总成一条；被接受的用例按改过的那几条事件的解析结果去重之后才走流水线。
"""
from __future__ import annotations

import copy
import dataclasses
import itertools
import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest

from _event_mutations import (A, ABSENT, ARN, B, BASES, CLOSED_SETS, DECLARED_RELATIONS, JOBS, TARGETS, TOKEN_URL, Cloud, LineEngine,
                              Outcome, Runner, accept_samples, base_lines, disagreements, encode, field_paths, generate_cases, legal_combinations,
                              mutated_lines, nested, official_sequences, ownership_problems, parse_changed, rejection_problems,
                              run_foreground, run_local_detached, whole_line_cases, with_value)
from gherkai_core import wire
from gherkai_core.adapters.event_log.recording import EventRecordingEngine
from gherkai_core.adapters.event_log.sqlite import SqliteEventLog
from gherkai_core.adapters.subprocess_engine import SubprocessEngine
from gherkai_core.errors import EventProtocolViolation
from gherkai_core.model import Event

_ECHO_WORKER = Path(__file__).resolve().parents[2] / "core" / "tests" / "fixtures" / "echo_worker.py"


@pytest.fixture(scope="module")
def cloud():
    """moto 上的 runs 表与 events 表，整个模块建一次（每个用例用新的 run 标识，产物桶由驱动按 run 另建）。假凭证在建句柄之前设好：
    cli 的 autouse 夹具在每个用例开始时清掉环境里的凭证，已建好的 boto3 句柄不受影响。"""
    import boto3
    from moto import mock_aws

    with pytest.MonkeyPatch.context() as mp:
        for key, value in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing", "AWS_SESSION_TOKEN": "testing",
                           "AWS_DEFAULT_REGION": "us-east-1"}.items():
            mp.setenv(key, value)
        mp.delenv("AWS_ENDPOINT_URL", raising=False)
        mp.delenv("AWS_PROFILE", raising=False)
        with mock_aws():
            ddb = boto3.resource("dynamodb", region_name="us-east-1")
            runs = ddb.create_table(
                TableName="gherkai-runs",
                KeySchema=[{"AttributeName": "run_id", "KeyType": "HASH"}, {"AttributeName": "item_type", "KeyType": "RANGE"}],
                AttributeDefinitions=[{"AttributeName": "run_id", "AttributeType": "S"}, {"AttributeName": "item_type", "AttributeType": "S"}],
                BillingMode="PAY_PER_REQUEST")
            events = ddb.create_table(
                TableName="gherkai-events",
                KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "seq", "KeyType": "RANGE"}],
                AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}, {"AttributeName": "seq", "AttributeType": "N"}],
                BillingMode="PAY_PER_REQUEST")
            yield Cloud(runs, events, boto3.client("dynamodb", region_name="us-east-1"), boto3.client("s3", region_name="us-east-1"))


_SERIAL = itertools.count()


@pytest.fixture
def runner(tmp_path, cloud, lock_holder) -> Runner:
    return Runner(tmp_path, cloud, lock_holder, _SERIAL)


def _pipeline_failures(runner: Runner, label: str, lines, jobs=JOBS) -> list[str]:
    outcomes, errors = runner.run(lines, jobs)
    if errors:
        return [f"{label}：{e}" for e in errors]
    return [f"{label}：{d}" for d in disagreements(outcomes, jobs)]


# ---- 枚举闭合 ----


def test_enumeration_is_closed():
    """model 的 Event 联合类型里每种事件在字段表里都有一张表、都有作为落点的基准事件；字段表的每一条路径在某个落点上都给出了值
    （变异由此落到每个字段上，新增字段而基准没有给出它即失败，提示把它补进基准事件）。三处的事件种类都与写出的九种相比：新增一种事件
    时三处与这里一起改。"""
    from typing import get_args

    event_types = {t.__dataclass_fields__["type"].default for t in get_args(Event)}
    targets = {(name, target): BASES[name].events[s][i] for name, target in TARGETS for s, i in [BASES[name].targets[target]]}
    kinds = {"scope_started", "scope_done", "session_opened", "session_closed", "scenario_started", "scenario_done",
             "step_started", "step_done", "step_skipped"}
    assert ({ev["type"] for ev in targets.values()}, set(wire.EVENT_SPECS), event_types) == (kinds, kinds, kinds)
    missing = []
    for etype in wire.EVENT_SPECS:
        for path in field_paths(etype):
            if not any(ev["type"] == etype and _given(ev, path) for ev in targets.values()):
                missing.append(f"{etype} {path}")
    assert not missing, f"这些路径在基准事件里都没有给出值，变异落不到它们上面，请补进 BASES：{missing}"


def test_closed_sets_cover_every_closed_set_of_the_field_table():
    """字段表里每个封闭集合（`wire.OneOf`）的取值都落在 `CLOSED_SETS` 的某一个集合之内：`values_for` 按基准取值所在的集合补试其余取值，
    字段表新增或换掉一个封闭集合而 CLOSED_SETS 没有跟上时，那条路径会少试集合里的取值，这里失败。"""
    def closed_fields(fields, at=""):
        for f in fields:
            if isinstance(f.read, wire.OneOf):
                yield at + f.key, f.read.choices
            yield from closed_fields(f.fields, f"{at}{f.key}.")

    uncovered = [f"{etype} {where} {choices}" for etype, spec in wire.EVENT_SPECS.items()
                 for where, choices in closed_fields(spec.fields)
                 if not any(set(choices) <= set(closed) for closed in CLOSED_SETS)]
    assert not uncovered, f"这些封闭集合不在 CLOSED_SETS 里，请补进 _event_mutations.CLOSED_SETS：{uncovered}"


def _given(event: dict, path: tuple) -> bool:
    value = event
    for step in path:
        try:
            value = value[step]
        except (KeyError, IndexError, TypeError):
            return False
    return value is not None


# ---- 应当接受的一方 ----


def test_expected_accept_samples(runner):
    """ADR 0024「事件的读法」条第 1 项的验收样例与几项边界（`accept_samples`，含 device 里 30 层数组、连事件与 device 两层对象恰为 32 层的写法，它经前台走到
    `run --json` 的整份脱敏）：解析接受，之后三种执行方式都不出错、结果相同。"""
    failures = []
    for case in accept_samples():
        parsed = parse_changed(case)
        if parsed.rejection is not None:
            failures.append(f"{case.label}：应当接受，被拒（{parsed.rejection}）")
            continue
        failures += _pipeline_failures(runner, case.label, case.lines)
    assert not failures, "\n".join(failures)


def test_device_nested_to_the_limit_reaches_the_run_json_document(runner):
    """device 里嵌 30 层数组、连事件与 device 两层对象恰为 32 层：解析接受，原样进判定明细，并经 `run --json` 的整份脱敏遍历完整地
    出现在机读输出里（不是只在解析这一步过了）。"""
    base = BASES["main"]
    pos = base.targets["A.session_opened.created"]
    layers = nested(wire.MAX_EVENT_NESTING - 2)
    outcomes = _outcomes(runner, "main", {pos: with_value(base.events[pos[0]][pos[1]], ("device", "layers"), layers)})
    doc = outcomes["前台"].docs["run --json"]
    [job] = [j for j in doc["jobs"] if j["scope_id"] == A]
    assert job["sessions"][0]["device"]["layers"] == layers
    assert outcomes["前台"].details[A]["sessions"][0]["device"]["layers"] == layers


@pytest.mark.parametrize("name,job,lines", official_sequences(), ids=[name for name, _job, _lines in official_sequences()])
def test_official_worker_samples_survive_the_pipeline(runner, name, job, lines):
    """官方 worker 的样本夹具（core/tests/fixtures/official_worker_events.json，每条注明出处 emit 点）里的每个事件流，作为一个 job 的
    run 走三种执行方式：都不出错、结果相同。样本只是样本，不承担覆盖 worker 走得到的全部分支（解析不多核由
    `test_every_combination_of_legal_field_values_is_accepted` 守）。样本被拒由 test_wire 的同名用例报，这里先核一遍以免把被拒的行
    送进流水线。"""
    for line in lines:
        wire.event_from_line(line)
    failures = _pipeline_failures(runner, name, {job.scope_id: lines}, (job,))
    assert not failures, "\n".join(failures)


def test_the_field_relations_are_the_two_the_adr_lists():
    """字段表里的字段关系正是 ADR 0024「事件的读法」条列出的两处（scope_done 的 status、errorType、message 同进同出，session_opened
    的 origin 与 sessionId）：要加一条关系，先写进 ADR，再改 `DECLARED_RELATIONS`。"""
    assert {etype: spec.relations for etype, spec in wire.EVENT_SPECS.items() if spec.relations} == DECLARED_RELATIONS


@pytest.mark.parametrize("etype", sorted(wire.EVENT_SPECS))
def test_every_combination_of_legal_field_values_is_accepted(etype):
    """解析不多核（ADR 0024「事件的读法」条「不核」一段），范围同 `_event_mutations.py` 模块头第 2 条：这种事件各字段合法取值的整个
    笛卡儿积（`legal_combinations`，各字段取缺省的两种写法、各枚举值或一个代表取值，子表同样组合）里，违反 ADR 写明的两处字段关系的
    组合被拒、句子是那一处关系的句子，其余组合全部接受。积里含任意两个字段在这些取值上的全部配对，所以按这些取值区分的字段关系多出
    一条（例如 error 不得带票数、discovered 的会话须带设备信息），就有组合的结论与预期不符。票数取过半与不过半两种，读端按多数票重算
    判定时有组合的结论与预期不符；其余字段同一类里不同取值之间的区别不在其内。只解析、不走流水线。"""
    combos = legal_combinations(etype)
    failures = []
    for combo in combos:
        line = json.dumps(combo.event, ensure_ascii=False)
        try:
            wire.event_from_line(line)
            got = None
        except EventProtocolViolation as e:
            got = str(e)
        if got != combo.rejection:
            want = "接受" if combo.rejection is None else f"以「{combo.rejection}」被拒"
            failures.append(f"{line}：应当{want}，实际{'接受' if got is None else f'以「{got}」被拒'}")
    assert not failures, f"{len(failures)}/{len(combos)} 个组合与预期不符：\n" + "\n".join(failures[:20])


# ---- 被接受的变异走完流水线；被拒的只核违约 ----

_ITEMS = [(base, target, path) for base, target in TARGETS
          for path in field_paths(BASES[base].events[BASES[base].targets[target][0]][BASES[base].targets[target][1]]["type"])]
_IDS = [f"{base}:{target}:{'.'.join(map(str, path))}" for base, target, path in _ITEMS]


@pytest.mark.parametrize("base,target,path", _ITEMS, ids=_IDS)
def test_accepted_mutations_survive_and_paths_agree(runner, base, target, path):
    """一个落点上一条路径的全部变异：应当接受的被拒即失败；被接受的按解析结果去重之后走三种执行方式，每一步都不抛错、结果相同。"""
    failures: list[str] = []
    seen: set = set()
    for case in generate_cases(base, target, path):
        parsed = parse_changed(case)
        if parsed.rejection is not None:
            if case.expect_accept:
                failures.append(f"{case.label}：应当接受，被拒（{parsed.rejection}）")
            continue
        key = (case.changed, parsed.key)
        if key in seen:
            continue
        seen.add(key)
        failures += _pipeline_failures(runner, case.label, case.lines)
    assert not failures, "\n".join(failures)


@pytest.mark.parametrize("base,target,path", _ITEMS, ids=_IDS)
def test_rejections_are_protocol_violations(base, target, path):
    """一个落点上一条路径的全部变异里被拒的那些：只抛协议违约的类型（不出现 KeyError、TypeError、RecursionError、UnicodeError、
    JSONDecodeError 一类），说明能按 UTF-8 编码、长度有上界，不含取值里的令牌原文（带令牌的地址整串不超过回显上限，说明里看不到令牌
    只能是因为先脱敏）。只解析、不走流水线。"""
    assert len(TOKEN_URL) <= wire.ECHO_MAX_CHARS
    failures = []
    for case in generate_cases(base, target, path):
        parsed = parse_changed(case)
        if parsed.rejection is not None:
            failures += [f"{case.label}：{p}" for p in rejection_problems(parsed.rejection)]
    assert not failures, "\n".join(failures)


def test_whole_line_cases(runner):
    """整行用例（不是对象、不认识的 type、嵌套与数字字面量的边界、两侧的空白、不认识的键里的内容）：应当接受的被拒即失败，被拒的只核
    违约，被接受的走完流水线。"""
    failures = []
    for case in whole_line_cases():
        parsed = parse_changed(case)
        if parsed.rejection is not None:
            if case.expect_accept:
                failures.append(f"{case.label}：应当接受，被拒（{parsed.rejection}）")
            failures += [f"{case.label}：{p}" for p in rejection_problems(parsed.rejection)]
            continue
        failures += _pipeline_failures(runner, case.label, case.lines)
    assert not failures, "\n".join(failures)


# ---- 比较本身 ----


def test_a_change_in_one_backend_only_is_reported(runner):
    """比较本身的护栏：主基准在三种执行方式上结果相同；只改云端结果里的一处，比较都报出不同，且只报那一项——运行态里一个 job 的说明
    （终态比各 job 的说明），判定明细里会话 device 中与时刻同名的键，explain --json 里同一个键（两份文档都只按字段路径把按设计各路
    不同的量换成占位，不透明对象里的内容全部参与比较），status --json 里一个 job 的状态。"""
    outcomes = _outcomes(runner, "main", {})
    assert outcomes["云端"].details[A]["sessions"][0]["device"]["created_at"] == "2029-12-31T23:00:00Z"

    def job_message(o: Outcome) -> None:
        o.state = dataclasses.replace(o.state, jobs={**o.state.jobs, B: dataclasses.replace(o.state.jobs[B], message="另一句说明")})

    def detail_device(o: Outcome) -> None:
        o.details[A]["sessions"][0]["device"]["created_at"] = "2031-01-01T00:00:00Z"

    def explain_device(o: Outcome) -> None:
        [scope] = [sc for sc in o.docs["explain --json"]["scopes"] if sc["scope_id"] == A]
        scope["sessions"][0]["device"]["created_at"] = "2031-01-01T00:00:00Z"

    def status_job(o: Outcome) -> None:
        [job] = [j for j in o.docs["status --json"]["jobs"] if j["scope_id"] == B]
        job["status"] = "passed"

    for edit, head in ((job_message, "终态不同"), (detail_device, "判定明细不同"), (explain_device, "explain --json 不同"),
                       (status_job, "status --json 不同")):
        changed = {name: copy.deepcopy(o) for name, o in outcomes.items()}
        edit(changed["云端"])
        found = disagreements(changed)
        assert [d.split("：")[0] for d in found] == [head], (edit.__name__, found)


def _edited_cloud(outcomes: dict, edit) -> dict:
    """三种执行方式的结果的拷贝，只改云端一路（edit 收下云端的 Outcome 拷贝）。"""
    changed = {name: copy.deepcopy(o) for name, o in outcomes.items()}
    edit(changed["云端"])
    return changed


def _edited_cloud_heads(outcomes: dict, edit) -> list[str]:
    """只改云端一路的结果，比较报出的各句的句首。"""
    return [d.split("：")[0] for d in disagreements(_edited_cloud(outcomes, edit))]


def _explain_scope(o: Outcome, scope_id: str) -> dict:
    [scope] = [sc for sc in o.docs["explain --json"]["scopes"] if sc["scope_id"] == scope_id]
    return scope


def _status_job(o: Outcome, scope_id: str) -> dict:
    [job] = [j for j in o.docs["status --json"]["jobs"] if j["scope_id"] == scope_id]
    return job


@pytest.mark.parametrize("replacement", [True, 1.0], ids=["boolean", "float"])
def test_a_number_written_as_another_json_type_in_one_backend_is_reported(runner, replacement):
    """比较按 JSON 的值连同类型（`_event_mutations.canonical`）：只把云端一路会话设备计量里的整数 1 换成 true，或换成等值的浮点 1.0，
    判定明细与 explain --json 各自恰好报出那一项（按 Python 容器的相等比较时 true 等于 1、1 等于 1.0，这两处差别会被判为相同）。"""
    outcomes = _outcomes(runner, "main", {})
    assert outcomes["云端"].details[A]["sessions"][0]["provider_minutes"]["total"] == 1

    def detail_minutes(o: Outcome) -> None:
        o.details[A]["sessions"][0]["provider_minutes"]["total"] = replacement

    def explain_minutes(o: Outcome) -> None:
        _explain_scope(o, A)["sessions"][0]["provider_minutes"]["total"] = replacement

    assert _edited_cloud_heads(outcomes, detail_minutes) == ["判定明细不同"]
    assert _edited_cloud_heads(outcomes, explain_minutes) == ["explain --json 不同"]


def test_detail_ownership_and_the_run_id_in_one_backend_are_reported(runner):
    """来源各路不同的量只换成占位、不删键，run_id 三路相同、不排除；明细归属在每一路各自核。只改云端一路的 status --json：删掉 A 的
    result_id（键不在了，三路比较与归属都报），把它换成 B 的（类型相同、三路比较不报，归属报出读回的明细属于 B），换成一个没有
    存下的标识（归属报），把 run_id 换成别的 run（三路比较报）；explain --json 的 run_id 同样。"""
    outcomes = _outcomes(runner, "main", {})

    def drop_result_id(o: Outcome) -> None:
        del _status_job(o, A)["result_id"]

    def result_id_of_b(o: Outcome) -> None:
        _status_job(o, A)["result_id"] = _status_job(o, B)["result_id"]

    def unknown_result_id(o: Outcome) -> None:
        _status_job(o, A)["result_id"] = "0123456789abcdef"

    def other_run_in_status(o: Outcome) -> None:
        o.docs["status --json"]["run_id"] = "guard-other"

    def other_run_in_explain(o: Outcome) -> None:
        o.docs["explain --json"]["run_id"] = "guard-other"

    assert _edited_cloud_heads(outcomes, drop_result_id) == ["status --json 不同", "明细归属不符"]
    assert _edited_cloud_heads(outcomes, result_id_of_b) == ["明细归属不符"]
    assert _edited_cloud_heads(outcomes, unknown_result_id) == ["明细归属不符"]
    assert _edited_cloud_heads(outcomes, other_run_in_status) == ["status --json 不同"]
    assert _edited_cloud_heads(outcomes, other_run_in_explain) == ["explain --json 不同"]


def test_a_status_naming_another_detail_of_the_same_job_is_reported(runner):
    """同一个 job 可以存下不止一份明细（判定存储按标识存取）：只在云端一路的结果里给 A 多记一份判定不同（passed）的明细，并把
    status --json 里 A 的 result_id 换成那一份的标识。那一份属于 A、标识同是字符串，三路比较与只核归属都报不出；它不是运行态里 A
    点名的那一份，归属报出。"""
    outcomes = _outcomes(runner, "main", {})
    assert outcomes["云端"].details[A]["status"] == "failed"
    other_id = "0123456789abcdef"

    def another_detail_of_a(o: Outcome) -> None:
        o.stored.append(json.dumps({**o.details[A], "status": "passed"}, ensure_ascii=False).encode("utf-8"))
        o.stored_details[other_id] = A
        _status_job(o, A)["result_id"] = other_id

    changed = _edited_cloud(outcomes, another_detail_of_a)
    assert [d.split("：")[0] for d in disagreements(changed)] == ["明细归属不符"]
    named = changed["云端"].state.jobs[A].result_id
    assert ownership_problems(changed["云端"]) == [f"A 的 result_id {other_id!r} 不是这一路运行态点名的 {named!r}"]


def test_unexpected_json_types_in_one_backend_are_reported_without_raising(runner):
    """比较遇到意料之外的 JSON 类型时照常返回、报出那一处，不抛错。只改云端一路：status --json 里 A 的 result_id 换成空数组或空对象
    （三路比较报出占位的类型不同，归属报出它不是字符串），artifacts 换成数组（比较表要它是对象：报出形态不合，原样留下的数组另使三路
    比较报出不同）；另有几处同类的位置：jobs 换成对象、jobs 的一项换成字符串、判定明细的 scenarios 换成数（比较表里两条路径经过它，
    只报一句）。"""
    outcomes = _outcomes(runner, "main", {})

    def result_id_as(value: object):
        def edit(o: Outcome) -> None:
            _status_job(o, A)["result_id"] = value
        return edit

    def artifacts_as_array(o: Outcome) -> None:
        doc = o.docs["status --json"]
        doc["artifacts"] = list(doc["artifacts"].values())

    def jobs_as_object(o: Outcome) -> None:
        doc = o.docs["status --json"]
        doc["jobs"] = {job["scope_id"]: job for job in doc["jobs"]}

    def job_as_text(o: Outcome) -> None:
        o.docs["status --json"]["jobs"][0] = "A"

    def detail_scenarios_as_number(o: Outcome) -> None:
        o.details[A]["scenarios"] = 1

    cases = (
        (result_id_as([]), ["status --json 不同", "明细归属不符"], ["A 的 result_id 是数组，应为字符串或缺省"]),
        (result_id_as({}), ["status --json 不同", "明细归属不符"], ["A 的 result_id 是对象，应为字符串或缺省"]),
        (artifacts_as_array, ["status --json 形态不合：云端的 artifacts 是数组，应为对象", "status --json 不同"], []),
        (jobs_as_object, ["status --json 不同", "明细归属不符"], ["status --json 的 jobs 是对象，应为数组"]),
        (job_as_text, ["status --json 形态不合：云端的 jobs[0] 是字符串，应为对象", "status --json 不同", "明细归属不符"],
         ["status --json 的 jobs[0] 是字符串，应为对象"]),
        (detail_scenarios_as_number, ["判定明细形态不合：云端的 A 的 scenarios 是整数，应为数组或对象", "判定明细不同"], []),
    )
    for edit, want, ownership in cases:
        changed = _edited_cloud(outcomes, edit)
        found = disagreements(changed)
        assert [d if "形态不合" in d else d.split("：")[0] for d in found] == want, (edit, found)
        assert ownership_problems(changed["云端"]) == ownership, edit


def test_a_volatile_value_keeps_its_presence_and_json_type(runner):
    """来源各路不同的量（产物落点、明细标识、时长）只换成记 JSON 类型的占位：只改云端一路，删掉一个产物落点、把一个产物落点换成数、把
    一个 step 的时长换成字符串，三路比较各自报出；占位分得开布尔与整数，三路的同一个时长都是整数 1 时相同，云端一路换成 true 即报出。
    只有本机后台与云端才有的事件水位，前台的文档里出现它也报出。认领时刻与期限不在这里改：它们的来源三路相同、按值比，改写它们的
    用例在 `test_times_from_the_injected_clock_and_the_high_water_mark_are_compared_by_value`。"""
    outcomes = _outcomes(runner, "main", {})

    def no_artifact(o: Outcome) -> None:
        del o.docs["status --json"]["artifacts"]["run_meta"]

    def artifact_number(o: Outcome) -> None:
        o.docs["status --json"]["artifacts"]["run_meta"] = 1

    def duration_text(o: Outcome) -> None:
        _explain_scope(o, A)["scenarios"][0]["steps"][0]["duration_ms"] = "1000"

    def detail_duration_text(o: Outcome) -> None:
        o.details[A]["duration_ms"] = "1000"

    for edit, heads in ((no_artifact, ["status --json 不同"]), (artifact_number, ["status --json 不同"]),
                        (duration_text, ["explain --json 不同"]), (detail_duration_text, ["判定明细不同"])):
        assert _edited_cloud_heads(outcomes, edit) == heads, edit.__name__
    integers = {name: copy.deepcopy(o) for name, o in outcomes.items()}
    for o in integers.values():
        _explain_scope(o, A)["scenarios"][0]["steps"][0]["duration_ms"] = 1
    assert disagreements(integers) == []
    _explain_scope(integers["云端"], A)["scenarios"][0]["steps"][0]["duration_ms"] = True
    assert [d.split("：")[0] for d in disagreements(integers)] == ["explain --json 不同"]
    changed = {name: copy.deepcopy(o) for name, o in outcomes.items()}
    changed["前台"].docs["status --json"]["high_water_mark"] = 11
    assert [d.split("：")[0] for d in disagreements(changed)] == ["status --json 不合执行方式"]


def test_times_from_the_injected_clock_and_the_high_water_mark_are_compared_by_value(runner):
    """取值来源三路相同的量按值比，不换成占位：run 的起止时刻、期限与认领时刻取自各执行方式的时钟，三个驱动注入同一个固定时钟；事件水位
    只有本机后台与云端有，两路写进事件存储的序号相同。只改云端一路的 status --json：结束时刻的时区写成 Z、结束时刻更晚、认领时刻等于
    期限、期限等于开始时刻、水位多一、水位取退出记录的保留序号、水位写成浮点或 true，各自恰好报出 status --json 不同。"""
    outcomes = _outcomes(runner, "main", {})
    status = {name: o.docs["status --json"] for name, o in outcomes.items()}
    assert {(s["started_at"], s["ended_at"], s["deadline_at"], *(j["claimed_at"] for j in s["jobs"])) for s in status.values()} == {
        ("2030-01-01T00:00:00+00:00", "2030-01-01T00:00:00+00:00", "2030-01-02T00:00:00+00:00",
         "2030-01-01T00:00:00+00:00", "2030-01-01T00:00:00+00:00")}
    assert [s.get("high_water_mark") for s in status.values()] == [None, 11, 11]

    def setter(key: str, value_of):
        def edit(o: Outcome) -> None:
            doc = o.docs["status --json"]
            doc[key] = value_of(doc)
        return edit

    def claimed_at_deadline(o: Outcome) -> None:
        doc = o.docs["status --json"]
        doc["jobs"][0]["claimed_at"] = doc["deadline_at"]

    edits = {
        "结束时刻的时区写成 Z": setter("ended_at", lambda _d: "2030-01-01T00:00:00Z"),
        "结束时刻更晚": setter("ended_at", lambda _d: "2030-01-01T05:00:00+00:00"),
        "认领时刻等于期限": claimed_at_deadline,
        "期限等于开始时刻": setter("deadline_at", lambda d: d["started_at"]),
        "水位多一": setter("high_water_mark", lambda d: d["high_water_mark"] + 1),
        "水位取退出记录的保留序号": setter("high_water_mark", lambda _d: 10 ** 18),
        "水位写成浮点": setter("high_water_mark", lambda d: float(d["high_water_mark"])),
        "水位写成 true": setter("high_water_mark", lambda _d: True),
    }
    for label, edit in edits.items():
        assert _edited_cloud_heads(outcomes, edit) == ["status --json 不同"], label


# ---- 几种归属与配对的情形，断言具体的结果 ----


def _outcomes(runner: Runner, base: str, mutated: dict) -> dict:
    """在一个基准上改几条事件（位置 → 改过的事件），走三种执行方式；三者都不出错、结果相同（相同才能只看前台断言具体的值）。"""
    outcomes, errors = runner.run(mutated_lines(BASES[base], mutated))
    assert not errors, errors
    assert not disagreements(outcomes), disagreements(outcomes)
    return outcomes


def test_scope_id_of_the_other_job_does_not_move_execution_or_records(runner):
    """A 的会话开启与 scope_started 都把 scopeId 写成 B 的标识：事件的归属由通道决定（ADR 0024「字段语义」节 scopeId 条），前台执行
    中的写、最终运行态里的会话标识与点名的判定明细都落在 A 上，B 照样是执行前被拒、没有会话。三种执行方式相同。"""
    base = BASES["main"]
    mutated = {pos: with_value(base.events[pos[0]][pos[1]], ("scopeId",), B)
               for pos in (base.targets["A.session_opened.created"], base.targets["A.scope_started"])}
    out = _outcomes(runner, "main", mutated)["前台"]
    assert [(sid, i, after) for sid, i, _before, after in out.in_flight] == [
        (A, 0, {A: ("running", ARN), B: ("pending", None)}),
        (A, 1, {A: ("running", ARN), B: ("pending", None)}),
    ]
    assert {sid: (js.status.value, js.session_id) for sid, js in out.state.jobs.items()} == {A: ("failed", ARN), B: ("error", None)}
    assert (out.details[A]["job"]["scope_id"], out.details[A]["session_id"]) == (A, ARN)
    assert (out.details[B]["job"]["scope_id"], out.details[B]["session_id"], out.details[B]["error_type"]) == (B, None, "precheck_failed")


def test_close_without_session_id_does_not_confirm_the_session_of_the_same_name(runner):
    """已创建的会话（带 ARN）的关闭事件不带 sessionId：配对只在同一种键上成立（ADR 0024「配对键」条），这条关闭配不上带 ARN 的开启，
    另登记一条结果未知的尝试；带 ARN 的会话仍未确认停止、占用时长缺计量，job 的归因改为释放失败，说明里列出这个会话。"""
    base = BASES["main"]
    pos = base.targets["A.session_closed.created"]
    out = _outcomes(runner, "main", {pos: with_value(base.events[pos[0]][pos[1]], ("sessionId",), ABSENT)})["前台"]
    detail = out.details[A]
    assert [(s["session_id"], s["name"], s["origin"], s["release"], s.get("observed_s")) for s in detail["sessions"]] == [
        (ARN, "gherkai-A-1", "created", "unconfirmed", None),
        (None, "gherkai-A-1", "attempted", "confirmed", 12.5),
    ]
    assert (detail["device_observed_s"], detail["device_observed_missing"]) == (0.0, 1)
    assert (detail["status"], detail["error_type"]) == ("error", "release_failed")
    assert "未确认停止的会话：gherkai-A-1" in detail["message"]


def test_close_with_a_session_id_does_not_pair_with_an_attempt_of_the_same_name(runner):
    """结果未知的创建尝试（不带 sessionId）之后，同名的关闭事件带了 sessionId、写着已确认停止与 7 秒：它不与尝试并成一条，按带标识的
    真实会话另登记，占用时长计入设备计量；尝试仍结果未知，job 的归因照样改为释放失败。"""
    base = BASES["error"]
    pos = base.targets["A.session_closed.attempted"]
    closed = {**base.events[pos[0]][pos[1]], "sessionId": "arn:x", "release": "confirmed", "observedS": 7}
    out = _outcomes(runner, "error", {pos: closed})["前台"]
    detail = out.details[A]
    sessions = {(s["session_id"], s["origin"]): (s["release"], s.get("observed_s")) for s in detail["sessions"]}
    assert sessions[(None, "attempted")] == ("unconfirmed", None)
    assert sessions[("arn:x", "created")] == ("confirmed", 7)
    assert (detail["device_observed_s"], detail["device_observed_missing"]) == (12.5 + 3.0 + 7, 0)
    assert detail["error_type"] == "release_failed"


def test_in_tree_refs_get_relative_hrefs(runner):
    """产物引用落在 run 目录之内（路径里有空格、#、? 与 %41）：本机的两种执行方式按各自的 run 目录生成事件行，报告生成不抛错，
    report_index 里这几条的链接是相对路径（编码之后，目录可整体搬走）。不跨执行方式比链接。"""
    base = BASES["main"]
    for mode, run in (("foreground", run_foreground), ("detached", run_local_detached)):
        root = runner.root / f"in-tree-{mode}"
        run_id = f"in-tree-{mode}"
        inside = f"file://{(root / run_id).resolve()}/evidence/x y#1?q=%41.json"
        lines = base_lines(base)
        i = base.targets["A.step_done.voted"][1]
        lines[A][i] = encode(with_value(base.events[A][i], ("reportRefs", 0, "ref"), inside), ascii=False)
        outcome = run(root, run_id, lines, lock_holder=runner.lock_holder)
        runner.lock_holder.close_all()
        hrefs = [e["href"] for e in outcome.report_index if (e["kind"], e["step_index"]) == ("evidence", 1)]
        assert hrefs == ["evidence/x%20y%231%3Fq%3D%2541.json"], (mode, hrefs)


# ---- 官方样本经真实子进程 ----


def _db_rows(path: Path) -> tuple[list, list]:
    """事件库里的原始行与退出记录（不含到达时刻）。"""
    with sqlite3.connect(path) as conn:
        events = conn.execute("SELECT scope_id, seq, line FROM events ORDER BY scope_id, seq").fetchall()
        exits = conn.execute("SELECT scope_id, exit_code, timed_out, reason FROM exits ORDER BY scope_id").fetchall()
    return events, exits


@pytest.mark.parametrize("name,job,lines", official_sequences(), ids=[name for name, _job, _lines in official_sequences()])
def test_golden_through_real_subprocess(tmp_path, name, job, lines):
    """官方样本的每个事件流经 echo_worker 的 lines 形态（真实的管道、按字节逐行解码）走真实的 SubprocessEngine 加事件记录器：交出的
    事件、事件库里的原始行与退出记录，都与 LineEngine 走同一组行的结果逐项相同。"""
    lines_file = tmp_path / "lines.txt"
    lines_file.write_bytes("".join(line + "\n" for line in lines).encode("utf-8"))
    env = {**os.environ, "WORKER_MODE": "lines", "WORKER_LINES_FILE": str(lines_file)}
    produced = {}
    for kind, inner in (("subprocess", SubprocessEngine([sys.executable, str(_ECHO_WORKER)], env=env)),
                        ("line", LineEngine({job.scope_id: lines}))):
        db = tmp_path / f"{kind}.db"
        _handle, events = EventRecordingEngine(inner, SqliteEventLog(db)).run_scope(job)
        delivered = list(events)
        produced[kind] = (delivered, _db_rows(db))
    assert produced["subprocess"] == produced["line"]
    delivered, (rows, exits) = produced["subprocess"]
    assert [row[2] for row in rows] == list(lines)  # 落库的是发出的原文（两侧的空白与行尾的回车都在）
    assert exits == [(job.scope_id, 0, 0, None)]
    assert len(delivered) == len(lines)
