"""字段变异护栏（ADR 0024「事件的读法」条「字段变异用例是实施护栏」一句及其判据）：按字段表自动生成的变异事件行，两个方向。

- 应当接受的一方写明预期接受，被拒即失败：可缺的键删掉与写成 null（字段关系照样成立时）、第 1 项的验收样例、官方 worker 的样本夹具。
- 被接受的用例走完三种执行方式（前台、本机后台、云端）的全部流水线，直到命令行的机读输出：每一步都不抛错，机读输出是能按 UTF-8 编码
  的标准 JSON，三种执行方式的终态（含各 job 的说明）、判定明细、CLI 的 status --json 与 explain --json、执行中的写相同
  （`_event_mutations.disagreements`，只按已知的字段路径去掉时刻与标识）。护栏发现解析接受而之后出错的取值时，补进那个字段的取值
  范围（ADR 0024 同条），不在这里放宽。
- 被拒的用例只核三样：是协议违约的类型、说明有界、说明里不出现令牌原文；措辞与核对次序归解析的单测（core/tests/test_wire.py）。
被拒的事件行在三种执行方式下怎样收尾（事件流截断）不在这里核。

字段从 `wire.EVENT_SPECS` 枚举，用例生成与驱动见 `_event_mutations.py`。用例按（落点，路径）参数化，每一项循环全部取值，失败按（用例、
步骤、异常）汇总成一条；被接受的用例按改过的那几条事件的解析结果去重之后才走流水线。
"""
from __future__ import annotations

import copy
import dataclasses
import itertools
import os
import sqlite3
import sys
from pathlib import Path

import pytest

from _event_mutations import (A, ABSENT, ARN, B, BASES, JOBS, TARGETS, TOKEN_URL, Cloud, LineEngine, Outcome, Runner, accept_samples, base_lines,
                              disagreements, encode, field_paths, generate_cases, mutated_lines, nested, official_sequences, parse_changed,
                              rejection_problems, run_foreground, run_local_detached, whole_line_cases, with_value)
from gherkai_core import wire
from gherkai_core.adapters.event_log.recording import EventRecordingEngine
from gherkai_core.adapters.event_log.sqlite import SqliteEventLog
from gherkai_core.adapters.subprocess_engine import SubprocessEngine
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
    （变异由此落到每个字段上，新增字段而基准没有给出它即失败，提示把它补进基准事件）。"""
    from typing import get_args

    event_types = {t.__dataclass_fields__["type"].default for t in get_args(Event)}
    targets = {(name, target): BASES[name].events[s][i] for name, target in TARGETS for s, i in [BASES[name].targets[target]]}
    assert {ev["type"] for ev in targets.values()} == set(wire.EVENT_SPECS) == event_types
    missing = []
    for etype in wire.EVENT_SPECS:
        for path in field_paths(etype):
            if not any(ev["type"] == etype and _given(ev, path) for ev in targets.values()):
                missing.append(f"{etype} {path}")
    assert not missing, f"这些路径在基准事件里都没有给出值，变异落不到它们上面，请补进 BASES：{missing}"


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
    run 走三种执行方式：都不出错、结果相同。样本被拒由 test_wire 的同名用例报，这里先核一遍以免把被拒的行送进流水线。"""
    for line in lines:
        wire.event_from_line(line)
    failures = _pipeline_failures(runner, name, {job.scope_id: lines}, (job,))
    assert not failures, "\n".join(failures)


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
    （终态比各 job 的说明），判定明细里会话 device 中与时刻同名的键，explain --json 里同一个键（两份文档都只按字段路径去掉时刻与标识，
    不透明对象里的内容全部参与比较），status --json 里一个 job 的状态。"""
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
