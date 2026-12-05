"""建会话前的自检（ADR 0049 决策 7；0048 决策 3、4；0024「worker 协议版本与 job 行的键」）：job 行从原始字节读起，嵌套过深或数字
过长（解析之前的文本预检）、不是 JSON 对象、schemaVersion 没有记下、不是整数或与本 worker 的不同、形态不合约定（缺必有键、取值不合、
整数按字面量判断）、目标不在 targets 里、预算超过会话上限，都拒绝；各句只陈述事实、不带内部指代，与 Midscene worker 逐字相同
（engines/fixtures/worker-refusals.json）；与能力自述同一份 WORKER_TARGETS。"""
from __future__ import annotations

import copy
import http.server
import json
import re
import sys
import threading
import time
from pathlib import Path

import pytest

from gherkai_worker_novaact import run_scope as rs
from gherkai_worker_novaact.lib.job_source import JobSource
from gherkai_worker_novaact.lib.precheck import (MAX_JOB_NESTING, MAX_NUMBER_LITERAL_CHARS, WORKER_PROTOCOL_VERSION, Refusal,
                                                 precheck_job, precheck_target, target_label)

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "cli" / "tests"))
from _exits import WorkerExit, novaact_worker_exit, outcome, worker_env  # noqa: E402

DEVICE_TARGETS = [{"device": "desktop", "ui_kinds": ["web"]}, {"device": "android", "ui_kinds": ["web", "app"], "max_session_s": 8000}]
FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"
REFUSALS = json.loads((FIXTURES / "worker-refusals.json").read_text(encoding="utf-8"))
GOLDEN = json.loads((FIXTURES / "job-lines.json").read_text(encoding="utf-8"))["jobs"]


def _slot(job, path: str):
    """路径（点分隔、数组下标写成数字）→ (所在的容器, 最后一段的键或下标)。"""
    *parents, last = path.split(".")
    node = job
    for seg in parents:
        node = node[int(seg)] if isinstance(node, list) else node[seg]
    return node, (int(last) if isinstance(node, list) else last)


def case_line(case: dict) -> bytes:
    """夹具里的一条 → job 行的原始字节（写法见夹具的 _comment）。按 core 写 job 行的写法（json.dumps）序列化，golden 里的数因此照它在
    job-lines.json 里的写法写出（那份写法即 json.dumps 的产出，见 test_golden_numbers_are_written_the_way_core_writes_them），与 Midscene
    一侧的同名生成函数逐字节相同。"""
    if "line_hex" in case:
        return bytes.fromhex(case["line_hex"])
    if "line" in case:
        return case["line"].encode("utf-8")
    job = copy.deepcopy(GOLDEN[case["base"]])
    for path in case.get("unset", []):
        holder, key = _slot(job, path)
        del holder[key]
    for path, value in case.get("set", {}).items():
        holder, key = _slot(job, path)
        holder[key] = value
    literals = list(case.get("literal", {}).items())
    literals += [(path, "[" * depth + "]" * depth) for path, depth in case.get("nested_arrays", {}).items()]
    literals += [(path, "1" * digits) for path, digits in case.get("long_integers", {}).items()]
    literals += [(path, '"' + "\\n" * count + '"') for path, count in case.get("escaped_newlines", {}).items()]
    for i, (path, _) in enumerate(literals):
        holder, key = _slot(job, path)
        holder[key] = f"@@literal{i}@@"
    text = json.dumps(job, ensure_ascii=False)
    for i, (_, literal) in enumerate(literals):
        text = text.replace(json.dumps(f"@@literal{i}@@"), literal)
    return text.encode("utf-8")


def _line(job: dict) -> bytes:
    return json.dumps(job, ensure_ascii=False).encode("utf-8")


def _case(name: str) -> dict:
    return next(c for c in REFUSALS["job_cases"] if c["name"] == name)


def expected_scope_id(case: dict) -> str:
    """拒绝时 scope_done 应带的 scopeId：夹具写明的 scope_id，省略时即 base 那份 job 的 scope.id（夹具的 _comment）。"""
    return case["scope_id"] if "scope_id" in case else GOLDEN[case["base"]]["scope"]["id"]


def _typed(value):
    """把值换成各层都带上类型的同一个值，用来连类型一起比：Python 里 1 == 1.0 == True，dict 与 list 的相等只比值，分不出整数、小数与
    布尔。"""
    if isinstance(value, dict):
        return dict, {k: _typed(v) for k, v in value.items()}
    if isinstance(value, list):
        return list, [_typed(v) for v in value]
    return type(value), value


@pytest.mark.parametrize("case", REFUSALS["job_cases"], ids=[c["name"] for c in REFUSALS["job_cases"]])
def test_refusal_messages_match_the_cross_language_fixture(case):
    """同一行 job 交给两个 worker 得到同一个放行或拒绝、拒绝时同一句（ADR 0037 决策 7「说明的要点」表；ADR 0024「worker 协议版本与
    job 行的键」）：解析之前的文本预检按文本从前往后报先遇到的嵌套过深或数字过长，各一句；不是 JSON 对象一句；版本不同只在两边都有值时
    说，没有记下与不是整数各是一句；先核协议版本、再核形态、最后核目标与预算；整数按字面量判断（2.0、2e0、true、"2" 都不是整数）；
    形态违约点名缺了哪个键或不合哪一条；各句只陈述事实。放行时交回的 job 连各层的类型一起比：1500.0 交回成 1500、1 交回成 true 都不相等。"""
    line = case_line(case)
    got = outcome(precheck_job, line, REFUSALS["targets"])
    if case["message"] is None:
        assert _typed(got) == _typed(json.loads(line.decode("utf-8")))  # 通过时交回解析出的 job，主流程读的就是它
    else:
        assert got == Refusal(case["message"], expected_scope_id(case))


def test_fixture_literals_reach_the_raw_bytes():
    """夹具里要紧的写法确实到了原始字节：literal 的位置保留 2.0、2e0、\\ud800 这类写法（序列化之后再替换），golden 里的数照它的写法
    写出（1500.0 不写成 1500），nested_arrays 写成嵌套的数组，escaped_newlines 写成由 \\n 转义组成的字符串；生成器回归成写入字符串时，
    这几条用例会改走字符串的分支、照样通过，所以单独核原始字节。"""
    assert b'"futureKey": "' + b"\\n" * 8_000_000 + b'"' in case_line(_case("passes_string_of_8000000_escapes"))
    assert re.search(rb'"schemaVersion": 2\.0[,}]', case_line(_case("version_decimal_point")))
    assert re.search(rb'"schemaVersion": 2e0[,}]', case_line(_case("version_exponent")))
    assert re.search(rb'"index": 1\.0[,}]', case_line(_case("step_index_decimal_point")))
    assert re.search(rb'"id": "a\\ud800"[,}]', case_line(_case("scope_id_lone_surrogate")))
    assert re.search(rb'"x": \[{1000}', case_line(_case("nesting_beyond_both_parsers")))
    assert re.search(rb'"futureKey": 1{5000}[,}]', case_line(_case("integer_5000_digits_in_unknown_key")))
    assert re.search(rb'"futureKey": \{"k":\[\{"k":\[', case_line(_case("nesting_33_levels_mixed")))
    # golden 里写成带小数点的数：timeoutS 与 deviceRequest.acquireTimeoutS 原样到达自检，与 Midscene 一侧生成的字节相同
    android_web = case_line(_case("passes_android_web"))
    assert re.search(rb'"timeoutS": 1500\.0[,}]', android_web)
    assert re.search(rb'"acquireTimeoutS": 600\.0[,}]', android_web)


def _numbers(value):
    if isinstance(value, bool):
        return
    if isinstance(value, (int, float)):
        yield value
    elif isinstance(value, list):
        for x in value:
            yield from _numbers(x)
    elif isinstance(value, dict):
        for x in value.values():
            yield from _numbers(x)


def test_golden_numbers_are_written_the_way_core_writes_them():
    """job-lines.json 里的每个数照 core 写 job 行的写法写着（json.dumps 的产出，如 1500.0）：本侧的生成器经 json.dumps 写出 golden 里的
    数，Midscene 一侧的生成器照 golden 的原样写回，两者相同，两侧才生成同一份原始字节。"""
    written: list[str] = []
    json.loads((FIXTURES / "job-lines.json").read_text(encoding="utf-8"),
               parse_int=lambda s: written.append(s) or int(s), parse_float=lambda s: written.append(s) or float(s))
    assert written
    assert [s for s in written if json.dumps(json.loads(s)) != s] == []


def test_numbers_written_by_set_read_the_same_in_both_languages():
    """set 写入的值按解析之后的值写出：其中的数在两种语言里写法相同，两侧的生成器才生成同一份原始字节。三种数两侧写法不同，要写进
    literal：整数值的小数（9000.0，JavaScript 解析之后写成 9000）；绝对值小于 1e-4 或不小于 1e16 的小数（两种语言改用指数写法的界不同）；
    绝对值超过 2 的 53 次方的整数（JavaScript 读成相邻的数）。"""
    for case in REFUSALS["job_cases"]:
        for v in _numbers(case.get("set", {})):
            if isinstance(v, int):
                assert abs(v) <= 2 ** 53, case["name"]
            else:
                assert not v.is_integer() and 1e-4 <= abs(v) < 1e16, case["name"]


def test_the_fixture_covers_every_refusal_family():
    """夹具的覆盖面：通过、文本预检的两句、不是 JSON 对象、版本的三句、形态违约、目标与预算各有用例，数字字面量的写法与原始字节也有。"""
    messages = [c["message"] for c in REFUSALS["job_cases"]]
    assert None in messages
    for head in (f"交给这个 worker 的 job 嵌套超过 {MAX_JOB_NESTING} 层",
                 f"交给这个 worker 的 job 里有超过 {MAX_NUMBER_LITERAL_CHARS} 个字符的数字", "交给这个 worker 的 job 不是 JSON 对象", "交给这个 worker 的 job 是 worker 协议版本", "交给这个 worker 的 job 没有记下",
                 "交给这个 worker 的 job 记下的 worker 协议版本不是整数", "交给这个 worker 的 job 不合 worker 协议版本", "这个 worker 不支持",
                 "这个 job 的墙钟预算"):
        assert any(m is not None and m.startswith(head) for m in messages), head
    assert any("literal" in c for c in REFUSALS["job_cases"]) and any("line_hex" in c for c in REFUSALS["job_cases"])


def test_a_refused_job_reports_a_non_empty_scope_id():
    """拒绝时 scope_done 的 scopeId 是能按 UTF-8 编码的非空字符串（事件核对的要求）：读得出这样的 scope.id 时取它，否则是 unknown。"""
    for case in REFUSALS["job_cases"]:
        got = precheck_job(case_line(case), REFUSALS["targets"])
        if isinstance(got, Refusal):
            assert isinstance(got.scope_id, str) and got.scope_id, case["name"]
            got.scope_id.encode("utf-8")


def test_desktop_job_passes_against_real_targets():
    assert precheck_target({"target": {"device": "desktop", "uiKind": "web"}, "timeoutS": 300}, rs.WORKER_TARGETS) is None
    assert precheck_target({"target": {"device": "desktop", "uiKind": "web"}, "timeoutS": None}, rs.WORKER_TARGETS) is None  # 预算为空：协议允许，core 不再产出
    assert _typed(precheck_job(_line(GOLDEN["desktop"]), rs.WORKER_TARGETS)) == _typed(GOLDEN["desktop"])


def test_official_event_sample_carries_the_actual_refusal():
    """core 的官方事件样本里执行前失败那一条取本 worker 的实际说明：拒绝句改了而样本没跟上时这条失败，core 的协议核对与 CLI 的
    字段变异护栏才不会读着 worker 早已不再写出的句子。"""
    samples = json.loads((Path(__file__).resolve().parents[3] / "core" / "tests" / "fixtures" / "official_worker_events.json")
                         .read_text(encoding="utf-8"))
    seq = next(s for s in samples["sequences"] if s["name"] == "novaact-precheck-unknown-scope")
    sampled = json.loads(seq["lines"][-1]["line"])
    # 返回值整份比（Refusal 是 dataclass，相等要求类型相同），样本那一行的 message 与 scopeId 比同一份手写的期望
    told = "交给这个 worker 的 job 是 worker 协议版本 3，这个 worker 是 2，没有执行这个 job。"
    assert (outcome(precheck_job, b'{"schemaVersion": 3}', rs.WORKER_TARGETS), sampled["message"], sampled["scopeId"]) == (
        Refusal(told, "unknown"), told, "unknown")


def test_worker_protocol_version_is_pinned_by_fixtures_and_capabilities():
    """本 worker 的协议版本常量是整数 2（不是 2.0、True 或 "2"），与跨语言 golden、拒绝说明的夹具一致，能力自述写的是同一个数；文本
    预检的两个上限是整数 32 与 64，夹具里的两个上限与它们相同。协议版本与两个上限都连类型一起比：Python 里 2.0 == 2 成立，只比值时
    写成 2.0 的常量也能通过。"""
    assert (type(WORKER_PROTOCOL_VERSION), WORKER_PROTOCOL_VERSION) == (int, 2)
    assert (type(REFUSALS["worker_protocol_version"]), REFUSALS["worker_protocol_version"]) == (int, 2)
    assert [_typed(v) for v in (MAX_JOB_NESTING, MAX_NUMBER_LITERAL_CHARS, REFUSALS["max_job_nesting"],
                                REFUSALS["max_number_literal_chars"])] == [(int, 32), (int, 64), (int, 32), (int, 64)]
    assert {name: (type(j["schemaVersion"]), j["schemaVersion"]) for name, j in GOLDEN.items()} == {
        "desktop": (int, 2), "android_web": (int, 2), "ios_app": (int, 2)}
    schema_version = rs._capabilities()["schema_version"]
    assert (type(schema_version), schema_version) == (int, 2)


def test_capabilities_schema_version_follows_the_protocol_constant(monkeypatch):
    """能力自述的 schema_version 取自本 worker 核 job 行用的那个常量（lib/precheck 的 WORKER_PROTOCOL_VERSION）：只把源头的常量换成
    哨兵值，再加载一份新的 run_scope，自述跟着变。只在现值下比相等，自述写的是常量还是字面量都一样通过；只改 run_scope 自己的绑定，
    run_scope 另写一份同名常量时也一样通过。两种写法下常量升号之后，自述与核 job 行用的版本都会不一致。"""
    import importlib

    import gherkai_worker_novaact
    from gherkai_worker_novaact.lib import precheck

    sentinel = WORKER_PROTOCOL_VERSION + 5
    monkeypatch.setattr(precheck, "WORKER_PROTOCOL_VERSION", sentinel)
    # 新加载的模块只在本用例里用：结束时 sys.modules 与包上的属性都还原成原来那一份，别的用例 patch 的仍是它
    monkeypatch.delitem(sys.modules, rs.__name__)
    monkeypatch.setattr(gherkai_worker_novaact, "run_scope", rs)
    fresh = importlib.import_module(rs.__name__)
    assert fresh is not rs
    assert fresh._capabilities()["schema_version"] == sentinel


def test_device_job_rejected_by_nova_with_product_message():
    msg = precheck_target({"target": {"device": "ios", "uiKind": "app", "app": {"alias": "shop"}}, "timeoutS": 1500}, rs.WORKER_TARGETS)
    assert msg == "这个 worker 不支持在 iOS 应用上执行测试（它支持：桌面网页）。请改用支持该目标的引擎。"
    assert "ADR" not in msg and "precheck" not in msg


def test_unsupported_ui_kind_on_supported_device_is_rejected():
    assert "不支持在 Android 应用上" in precheck_target({"target": {"device": "android", "uiKind": "app"}}, [{"device": "android", "ui_kinds": ["web"]}])


def test_timeout_over_session_limit_is_rejected_and_within_passes():
    over = precheck_target({"target": {"device": "android", "uiKind": "web"}, "timeoutS": 9000}, DEVICE_TARGETS)
    assert over is not None and "墙钟预算 9000 秒超过了 Android 网页的会话上限 8000 秒" in over and "--default-job-timeout" in over
    assert "预算 1500.5 秒" in precheck_target({"target": {"device": "android", "uiKind": "web"}, "timeoutS": 1500.5}, [{"device": "android", "ui_kinds": ["web"], "max_session_s": 10}])
    assert precheck_target({"target": {"device": "android", "uiKind": "web"}, "timeoutS": 8000}, DEVICE_TARGETS) is None
    assert precheck_target({"target": {"device": "android", "uiKind": "web"}}, DEVICE_TARGETS) is None  # 没带预算不比较
    assert precheck_target({"target": {"device": "desktop", "uiKind": "web"}, "timeoutS": 10 ** 9}, DEVICE_TARGETS) is None  # 桌面无上限


def test_target_label_matches_cli_wording():
    assert target_label("desktop", "web") == "桌面网页" and target_label("android", "app") == "Android 应用" and target_label("ios", "web") == "iOS 网页"


# ---- 两个入口：stdin 与对象存储都交出原始字节，经同一处自检 ----

def test_job_source_hands_over_the_raw_first_line_from_both_entries(monkeypatch):
    """两个入口都交出首行的原始字节、不解析：2.0 这类写法留给自检判断，不是 UTF-8 的字节也原样交出、由自检拒绝；单独的 \\r 不算换行。
    两个入口读同一份多行内容：不设 JOB_S3_URI 时从 stdin 读，设了时从 GetObject 读。交回的值连类型一起比：bytes 与内容相同的
    bytearray、memoryview 也相等，只比值时交回的类型变了照样通过。"""
    import io
    from unittest.mock import MagicMock
    import boto3

    raw = b'{"schemaVersion": 2.0,\r "x": "\xff"}'
    monkeypatch.delenv("JOB_S3_URI", raising=False)
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw + b"\n{}\n")))
    from_stdin = JobSource.from_env().read()
    assert (type(from_stdin), from_stdin) == (bytes, raw)
    fake_s3 = MagicMock()
    fake_s3.get_object.side_effect = lambda Bucket, Key: {"Body": io.BytesIO(raw + b"\n{}\n")}
    monkeypatch.setattr(boto3, "client", lambda *a, **k: fake_s3)
    monkeypatch.setenv("JOB_S3_URI", "s3://bkt/run-1/jobs/web.json")
    from_object = JobSource.from_env().read()
    assert (type(from_object), from_object) == (bytes, raw)


@pytest.mark.parametrize("scope_id", [[1], True], ids=["list", "bool"])
def test_main_entry_rejects_job_without_schema_version_before_reading_anything_else(scope_id):
    """版本核对先于读 job 行的任何别的键：缺 schemaVersion 的桌面 job（scenarios 也缺）只得到没有记下协议版本那一条 precheck_failed，
    不是 KeyError 退出；scopeId 尽力取，scope.id 不是非空文本（[1] 或 true）时记 unknown（与 Midscene 侧同一兜底）。真子进程的退出码、
    整个标准输出与整个标准错误整份比对（期望见下方的 _refused）。scope.id 是可读文本的那一种见
    test_main_entry_refuses_a_job_line_by_its_worker_protocol_version_before_any_other_check。"""
    job = {"scope": {"id": scope_id, "name": "old"}, "engine": "novaact", "assertionVotes": 1}
    assert novaact_worker_exit(stdin=_line(job) + b"\n") == _refused("unknown", _NOT_RECORDED)


# ---- 主入口的整份出口：真实子进程（不设 EVENTS_FD、RUN_ID 与 AWS_REGION），比退出码、整个标准输出与整个标准错误 ----
# 期望的说明都写在这里，不取生产代码的常量；输入以 golden 里桌面那份 job 为底，写法与夹具相同（case_line），Midscene 一侧的同名用例
# 送同一份字节。

_NOT_AN_OBJECT = "交给这个 worker 的 job 不是 JSON 对象，读不出它的 worker 协议版本，这个 worker 是 2，没有执行这个 job。"
_NOT_RECORDED = "交给这个 worker 的 job 没有记下 worker 协议版本，这个 worker 是 2，没有执行这个 job。"
_NOT_AN_INTEGER = "交给这个 worker 的 job 记下的 worker 协议版本不是整数，这个 worker 是 2，没有执行这个 job。"


def _another_version(found: str) -> str:
    return f"交给这个 worker 的 job 是 worker 协议版本 {found}，这个 worker 是 2，没有执行这个 job。"


def _refused(scope_id: str, message: str) -> WorkerExit:
    """自检拒绝时的整份出口：退出码 0，标准输出恰是这一条 scope_done（事件写到标准输出），标准错误恰是一行诊断。"""
    event = (f'{{"type": "scope_done", "scopeId": "{scope_id}", "status": "error", "errorType": "precheck_failed", '
             f'"message": "{message}"}}\n')
    return WorkerExit(0, event, f"worker: precheck failed — {message}\n")


# 过了自检之后，主流程在建会话之前因为没有 RUN_ID 以 1 退出、不发事件：测试环境里能观察到的「放行」
_PASSED_PRECHECK = WorkerExit(1, "", "worker: 缺少环境变量 RUN_ID（本次运行的编号），无法为浏览器会话命名。"
                                     "worker 应由 gherkai 命令行工具或云端后端启动，两者都会设置该变量。\n")


def _desktop(tail: bytes = b"\n", **spec) -> bytes:
    """以 golden 里桌面那份 job 为底、按夹具的写法（unset、set、literal）改过的一行 job，后面接 tail（缺省是一个换行）。"""
    return case_line({"base": "desktop", **spec}) + tail


def _fixture_line(name: str) -> bytes:
    """夹具里名为 name 的那一行 job，带换行。"""
    return case_line(_case(name)) + b"\n"


@pytest.mark.parametrize("stdin, expected", [
    pytest.param(_desktop(set={"schemaVersion": 3}), _refused("web", _another_version("3")), id="version_3"),
    pytest.param(_desktop(set={"schemaVersion": 1}), _refused("web", _another_version("1")), id="version_1"),
    pytest.param(_line({"scope": {"id": "old", "name": "old"}, "engine": "novaact", "assertionVotes": 1}) + b"\n",
                 _refused("old", _NOT_RECORDED), id="version_missing_with_scenarios_missing"),
    pytest.param(_desktop(set={"schemaVersion": None}), _refused("web", _NOT_RECORDED), id="version_null"),
    pytest.param(_desktop(literal={"schemaVersion": "2.0"}), _refused("web", _NOT_AN_INTEGER), id="version_2.0"),
    pytest.param(_desktop(literal={"schemaVersion": "2e0"}), _refused("web", _NOT_AN_INTEGER), id="version_2e0"),
    pytest.param(_desktop(literal={"schemaVersion": "2E0"}), _refused("web", _NOT_AN_INTEGER), id="version_2E0"),
    pytest.param(_desktop(set={"schemaVersion": True}), _refused("web", _NOT_AN_INTEGER), id="version_true"),
    pytest.param(_desktop(set={"schemaVersion": "2"}), _refused("web", _NOT_AN_INTEGER), id="version_string_2"),
    pytest.param(_desktop(unset=["scope"], set={"schemaVersion": 3}), _refused("unknown", _another_version("3")),
                 id="version_3_without_scope"),
    pytest.param(_desktop(literal={"schemaVersion": "9007199254740993"}), _refused("web", _another_version("9007199254740993")),
                 id="version_9007199254740993"),
    pytest.param(_fixture_line("version_duplicate_key_takes_the_later"), _refused("web", _another_version("3")),
                 id="duplicate_key_2_then_3"),
])
def test_main_entry_refuses_a_job_line_by_its_worker_protocol_version_before_any_other_check(stdin, expected):
    """job 行是 JSON 对象时先核 schemaVersion（ADR 0024「worker 协议版本与 job 行的键」）：与本 worker 的 2 不同时给版本不同那一句、
    写 job 一侧字面量的精确值（job 一侧较高与较低两种；9007199254740993 照写，不说成超过 2 的 53 次方），缺键或为 null 时给没有记下
    那一句，记下的不是整数字面量（2.0、2e0、2E0、true、"2"）时给不是整数那一句；三句都不说该升级哪一边。版本不同且缺 scope 时仍给
    版本不同那一句、scopeId 为 unknown；重复键取后一个。都在建会话之前以 0 退出，不发 scope_started。"""
    assert novaact_worker_exit(stdin=stdin) == expected


@pytest.mark.parametrize("stdin, expected", [
    pytest.param(None, _refused("unknown", _NOT_AN_OBJECT), id="stdin_from_devnull"),
    pytest.param(b"\n", _refused("unknown", _NOT_AN_OBJECT), id="stdin_one_line_feed"),
    pytest.param(_fixture_line("not_utf8_in_otherwise_valid_job"), _refused("unknown", _NOT_AN_OBJECT),
                 id="byte_0xff_in_a_readable_job"),
    pytest.param(b"[1,2]\n", _refused("unknown", _NOT_AN_OBJECT), id="top_level_array"),
    pytest.param(b"null\n", _refused("unknown", _NOT_AN_OBJECT), id="top_level_null"),
    pytest.param(_desktop(literal={"futureKey": "Infinity"}), _refused("unknown", _NOT_AN_OBJECT), id="infinity_in_unknown_key"),
    pytest.param(_desktop(literal={"timeoutS": "NaN"}), _refused("unknown", _NOT_AN_OBJECT), id="timeout_nan"),
    pytest.param(b"\xef\xbb\xbf" + _desktop(), _refused("unknown", _NOT_AN_OBJECT), id="byte_order_mark_before_job"),
    pytest.param(_desktop(b" x\n"), _refused("unknown", _NOT_AN_OBJECT), id="text_after_job"),
])
def test_main_entry_refuses_a_job_line_it_cannot_read_as_a_json_object(stdin, expected):
    """读不出协议版本的 job 行（ADR 0024「worker 协议版本与 job 行的键」：job 行不是 JSON 对象时同样这样处理）：stdin 为空、不是 UTF-8
    文本（读得出 scope.id 的 job 里有一个 0xff 字节，不换成替换字符之后放行）、顶层不是对象、含 NaN 或 Infinity 字面量（不当作数去核
    取值范围）、前面带 BOM、后面接文本，都给同一句，scopeId 为 unknown，以 0 退出；不改用非零退出码，也不写回溯。"""
    assert novaact_worker_exit(stdin=stdin) == expected


@pytest.mark.parametrize("stdin", [
    pytest.param(_fixture_line("passes_version_duplicate_key_later_is_integer"), id="duplicate_key_2.0_then_2"),
    pytest.param(_desktop(b" \n"), id="space_after_job"),
    pytest.param(_desktop(b"\t\n"), id="tab_after_job"),
    pytest.param(_desktop(b"\r\n"), id="carriage_return_after_job"),
])
def test_main_entry_lets_the_job_line_through_the_precheck_and_stops_at_the_missing_run_id(stdin):
    """自检放行的两种写法：重复键先写 2.0、后写 2（取后一个，按它的字面量判断），合法 job 后面只接一个空格、制表符或 \\r。放行之后
    主流程在建会话之前因为没有 RUN_ID 以 1 退出，标准输出为空，标准错误恰是缺 RUN_ID 那一句。"""
    assert novaact_worker_exit(stdin=stdin) == _PASSED_PRECHECK


# ---- 解析之前的文本预检与逐键的形态核对：真实子进程的整份出口 ----
# 每一行照写成具体的输入：以 golden 里的 job（desktop、android_web、ios_app）为底、按夹具的写法改过，或整行写出。Midscene 一侧的同名
# 用例送同一份字节。

_TOO_DEEP = "交给这个 worker 的 job 嵌套超过 32 层，读不出它的 worker 协议版本，这个 worker 是 2，没有执行这个 job。"
_TOO_LONG = "交给这个 worker 的 job 里有超过 64 个字符的数字，读不出它的 worker 协议版本，这个 worker 是 2，没有执行这个 job。"
_ANDROID_WEB_UNSUPPORTED = "这个 worker 不支持在 Android 网页上执行测试（它支持：桌面网页）。请改用支持该目标的引擎。"
_TWO_POW_53_PLUS_1 = "9007199254740993"
_SIXTY_FOUR_ONES = "1" * 64


def _off_contract(what: str) -> str:
    """协议版本相同、形态不合约定时的那一句：what 是冒号之后点名的那一项。"""
    return f"交给这个 worker 的 job 不合 worker 协议版本 2 的约定：{what}。没有执行这个 job。"


def _nested(depth: int) -> str:
    """depth 层嵌套的空数组（最外层的数组算第 1 层）。"""
    return "[" * depth + "]" * depth


def _job_line(base: str, **spec) -> bytes:
    """以 golden 里名为 base 的 job 为底、按夹具的写法（unset、set、literal）改过的一行 job，带换行。"""
    return case_line({"base": base, **spec}) + b"\n"


def _desktop_with_keys(keys: str) -> bytes:
    """golden 里桌面那份 job 的原文，在末尾的 } 之前接上 keys 这段原始文本（重复键这类按字典写不出的写法），带换行。"""
    text = case_line({"base": "desktop"})
    assert text.endswith(b"}")
    return text[:-1] + keys.encode("utf-8") + b"}\n"


@pytest.mark.parametrize("stdin, expected", [
    pytest.param(_desktop(literal={"x": _nested(32)}), _refused("unknown", _TOO_DEEP), id="nesting_33_levels_under_x"),
    pytest.param(_desktop(literal={"futureKey": "1" * 65}), _refused("unknown", _TOO_LONG), id="number_65_chars_integer"),
    pytest.param(_desktop_with_keys(', "futureKey": ' + "1" * 65 + ', "futureKey": 1'), _refused("unknown", _TOO_LONG),
                 id="number_65_chars_overridden_by_a_later_duplicate_key"),
    pytest.param(f'{{"schemaVersion": 2, "y": {"1" * 65}, "x": {_nested(32)}}}\n'.encode(), _refused("unknown", _TOO_LONG),
                 id="long_number_before_deep_nesting"),
    pytest.param(f'{{"schemaVersion": 2, "x": {_nested(32)}, "y": {"1" * 65}}}\n'.encode(), _refused("unknown", _TOO_DEEP),
                 id="deep_nesting_before_long_number"),
    pytest.param(_desktop(literal={"schemaVersion": "1" * 5000}), _refused("unknown", _TOO_LONG), id="schema_version_of_5000_digits"),
    pytest.param(_desktop(literal={"futureKey": _nested(5000)}), _refused("unknown", _TOO_DEEP), id="nesting_5000_levels"),
    pytest.param(_desktop(literal={"futureKey": "1" + "+" * 64}), _refused("unknown", _NOT_AN_OBJECT), id="plus_signs_after_number"),
])
def test_main_entry_refuses_a_job_line_over_the_text_precheck_limits_before_parsing_it(stdin, expected):
    """解析之前的文本预检（ADR 0024「worker 协议版本与 job 行的键」）：字符串之外的括号超过 32 层（连顶层对象），或数字字面量超过 64 个
    字符，按文本从前往后报先遇到的那一种；不认识的键与被后一个同名键盖掉的值都在范围之内，5000 位的 schemaVersion 与 5000 层嵌套
    同样在解析之前拒绝。1 后面接 64 个加号不算超长的数字，归不是 JSON 对象。scopeId 都为 unknown，以 0 退出。"""
    assert novaact_worker_exit(stdin=stdin) == expected


@pytest.mark.parametrize("stdin", [
    pytest.param(_desktop(literal={"x": _nested(31)}), id="nesting_32_levels_under_x"),
    pytest.param(_desktop(literal={"futureKey": _SIXTY_FOUR_ONES}), id="number_64_chars_integer"),
    pytest.param(_desktop(set={"futureKey": "1" * 80 + "[" * 40 + "{" * 40}), id="digits_and_brackets_inside_a_string"),
])
def test_main_entry_lets_a_job_line_within_the_text_precheck_limits_through(stdin):
    """恰好 32 层、恰好 64 个字符的数字放行；字符串里的数字与括号不计入。放行之后主流程因为没有 RUN_ID 以 1 退出、不发事件。"""
    assert novaact_worker_exit(stdin=stdin) == _PASSED_PRECHECK


@pytest.mark.parametrize("stdin, expected", [
    pytest.param(_desktop(unset=["target"]), _refused("web", _off_contract("缺 target（测试目标）")), id="target_missing"),
    pytest.param(_desktop(unset=["timeoutS"]), _refused("web", _off_contract("缺 timeoutS（job 墙钟预算）")), id="timeout_missing"),
    pytest.param(_desktop(unset=["deviceRequest"]), _refused("web", _off_contract("缺 deviceRequest（设备请求）")),
                 id="device_request_missing"),
    pytest.param(_desktop(literal={"timeoutS": "1e400"}), _refused("web", _off_contract("timeoutS（job 墙钟预算）不是正数或 null")),
                 id="timeout_1e400"),
    pytest.param(_desktop(set={"timeoutS": "300"}), _refused("web", _off_contract("timeoutS（job 墙钟预算）不是正数或 null")),
                 id="timeout_string"),
    pytest.param(_job_line("android_web", set={"deviceRequest": None}),
                 _refused("aw", _off_contract("设备目标的 deviceRequest（设备请求）不是对象")), id="device_target_without_device_request"),
    pytest.param(_desktop(set={"deviceRequest": {}}), _refused("web", _off_contract("桌面目标的 deviceRequest（设备请求）不是 null")),
                 id="desktop_with_device_request"),
    pytest.param(_job_line("android_web", unset=["deviceRequest.osVersion"]),
                 _refused("aw", _off_contract("缺 deviceRequest.deviceArn 或 deviceRequest.osVersion")), id="device_request_without_selection"),
    pytest.param(_job_line("android_web", set={"deviceRequest.osVersion": None, "deviceRequest.deviceArn": None}),
                 _refused("aw", _off_contract("缺 deviceRequest.deviceArn 或 deviceRequest.osVersion")),
                 id="device_request_with_both_selections_null"),
    pytest.param(_job_line("android_web", set={"deviceRequest.deviceArn": "arn:aws:devicefarm:us-west-2::device:D1"}),
                 _refused("aw", _off_contract("deviceRequest.deviceArn 与 deviceRequest.osVersion 只能给出其中一项")),
                 id="device_request_with_both_selections"),
    pytest.param(_job_line("ios_app", unset=["target.app"]), _refused("ia", _off_contract("应用目标缺 target.app（应用条目）")),
                 id="app_missing"),
    pytest.param(_job_line("ios_app", set={"target.app.key": ""}), _refused("ia", _off_contract("target.app.key 不是非空字符串")),
                 id="app_key_empty"),
    pytest.param(_desktop(literal={"assertionVotes": "2.0"}),
                 _refused("web", _off_contract("assertionVotes（AI 断言的投票次数）不是 1 到 5 的整数")), id="assertion_votes_2.0"),
    pytest.param(_desktop(set={"assertionVotes": 6}),
                 _refused("web", _off_contract("assertionVotes（AI 断言的投票次数）不是 1 到 5 的整数")), id="assertion_votes_6"),
    pytest.param(_desktop(set={"assertionVotes": True}),
                 _refused("web", _off_contract("assertionVotes（AI 断言的投票次数）不是 1 到 5 的整数")), id="assertion_votes_true"),
    pytest.param(_desktop(literal={"scenarios.0.steps.0.index": "1.0"}),
                 _refused("web", _off_contract("scenarios[0].steps[0].index 不是非负整数")), id="step_index_1.0"),
    pytest.param(_desktop(set={"scenarios.0.steps.0.index": True}),
                 _refused("web", _off_contract("scenarios[0].steps[0].index 不是非负整数")), id="step_index_true"),
    pytest.param(_desktop(unset=["scope", "target"]), _refused("unknown", _off_contract("缺 scope")), id="scope_and_target_missing"),
    pytest.param(_desktop(literal={"scenarios.0.steps.0.index": "9007199254740993.0"}),
                 _refused("web", _off_contract("scenarios[0].steps[0].index 不是非负整数")), id="step_index_9007199254740993.0"),
    pytest.param(_desktop(literal={"scenarios.0.steps.0.index": "1e16"}),
                 _refused("web", _off_contract("scenarios[0].steps[0].index 不是非负整数")), id="step_index_1e16"),
    pytest.param(_desktop(literal={"timeoutS": _TWO_POW_53_PLUS_1}),
                 _refused("web", _off_contract("timeoutS（job 墙钟预算）超过 2 的 53 次方")), id="timeout_9007199254740993"),
    pytest.param(_desktop(literal={"timeoutS": "9007199254740994.0"}),
                 _refused("web", _off_contract("timeoutS（job 墙钟预算）超过 2 的 53 次方")), id="timeout_9007199254740994.0"),
    pytest.param(_desktop(literal={"timeoutS": "1e16"}),
                 _refused("web", _off_contract("timeoutS（job 墙钟预算）超过 2 的 53 次方")), id="timeout_1e16"),
    pytest.param(_job_line("android_web", literal={"deviceRequest.acquireTimeoutS": _TWO_POW_53_PLUS_1}),
                 _refused("aw", _off_contract("deviceRequest.acquireTimeoutS（获取预算）超过 2 的 53 次方")),
                 id="acquire_timeout_9007199254740993"),
])
def test_main_entry_refuses_a_job_line_whose_shape_is_off_the_protocol(stdin, expected):
    """协议版本相同之后逐键核形态（ADR 0024「worker 协议版本与 job 行的键」；0048 决策 3）：必有键缺席、取值不合、整数键的字面量不是
    整数、按整数或数核的键过了类型核对之后超过 2 的 53 次方（整数字面量按精确值，其余写法按解析得到的值），都点名第一处不合的键；
    9007199254740993.0 与 1e16 写成的 index 先过不了类型核对。同时缺 scope 与 target 时只报缺 scope、scopeId 为 unknown。都在建会话
    之前以 0 退出。"""
    assert novaact_worker_exit(stdin=stdin) == expected


# 读 job 行的一方忽略各层对象里本 worker 不认识的键（ADR 0037 决策 7「读的一方」），结果与不带它们的 job 相同。桌面 job 里就有的各层
# （顶层、scope、target、scenario、step）各一个键，合在一份里；设备请求、应用条目（target.app）与 step 的多行参数（argument，docString
# 与 dataTable 两种写法各读各的键）只在相应的 job 里出现，这几层各在以那种 job 为底的一行里另加一个键。Midscene 一侧的同名用例送同一组键
_UNKNOWN_KEYS_AT_EVERY_LEVEL = {"futureKey": 1, "scope.futureKey": "x", "target.futureKey": {"k": 1}, "scenarios.0.futureKey": [1],
                                "scenarios.0.steps.0.futureKey": None}
_DOC_STRING = {"kind": "docString", "content": "多行\n文本"}
_DATA_TABLE = {"kind": "dataTable", "rows": [["a", "b"], ["c", "d"]]}


@pytest.mark.parametrize("stdin", [
    pytest.param(_desktop(), id="timeout_null"),
    pytest.param(_desktop(literal={"scenarios.0.steps.0.index": "-0"}), id="step_index_negative_zero"),
    pytest.param(_desktop(set={"futureKey": 1}), id="unknown_top_level_key"),
    pytest.param(_desktop(set=_UNKNOWN_KEYS_AT_EVERY_LEVEL), id="unknown_keys_at_every_level"),
    pytest.param(_desktop(set={"scenarios.0.steps.0.argument": _DOC_STRING}), id="argument_doc_string"),
    pytest.param(_desktop(set={"scenarios.0.steps.0.argument": {**_DOC_STRING, "futureKey": 1}}),
                 id="argument_doc_string_with_an_unknown_key"),
    pytest.param(_desktop(set={"scenarios.0.steps.0.argument": _DATA_TABLE}), id="argument_data_table"),
    pytest.param(_desktop(set={"scenarios.0.steps.0.argument": {**_DATA_TABLE, "futureKey": {"k": 1}}}),
                 id="argument_data_table_with_an_unknown_key"),
    pytest.param(_desktop(literal={"scenarios.0.steps.0.index": "9007199254740992"}), id="step_index_9007199254740992"),
    pytest.param(_desktop(literal={"timeoutS": "9007199254740993.0"}), id="timeout_9007199254740993.0_reads_as_2_53"),
])
def test_main_entry_lets_a_desktop_job_of_the_protocol_shape_through(stdin):
    """形态合约定的桌面 job 放行：timeoutS 为 null，index 写成 -0 或恰为 2 的 53 次方，多出不认识的键（只在顶层，或顶层与各层嵌套的
    对象里各一个，ADR 0037 决策 7「读的一方」），step 带 docString 或 dataTable 的多行参数、参数里多不多一个不认识的键，timeoutS 写成
    9007199254740993.0（解析得到 2 的 53 次方，过得了范围核对）。放行之后主流程因为没有 RUN_ID 以 1 退出、不发事件，带那些键的 job
    与不带的相同。"""
    assert novaact_worker_exit(stdin=stdin) == _PASSED_PRECHECK


@pytest.mark.parametrize("stdin", [
    pytest.param(_job_line("android_web", literal={"deviceRequest.acquireTimeoutS": "9007199254740993.0"}),
                 id="acquire_timeout_9007199254740993.0"),
    pytest.param(_job_line("android_web", literal={"timeoutS": "600.0"}), id="timeout_600.0"),
    pytest.param(_job_line("android_web"), id="android_web_as_written_in_the_golden"),
    pytest.param(_job_line("android_web", set={**_UNKNOWN_KEYS_AT_EVERY_LEVEL, "deviceRequest.futureKey": {"k": [1]}}),
                 id="android_web_with_unknown_keys_at_every_level"),
])
def test_main_entry_takes_an_android_web_job_of_the_protocol_shape_to_the_target_check(stdin):
    """形态合约定的 Android 网页 job（acquireTimeoutS 写成 9007199254740993.0；timeoutS 写成 600.0；golden 原样，timeoutS 写作 1500.0、
    acquireTimeoutS 写作 600.0；顶层与各层嵌套的对象里各多一个不认识的键）按解析得到的值过了形态核对，到了目标核对：本 worker 的
    WORKER_TARGETS 只有桌面网页，给不支持那一句、scopeId 为 aw，在建会话之前以 0 退出（ADR 0049 决策 7）。"""
    assert novaact_worker_exit(stdin=stdin) == _refused("aw", _ANDROID_WEB_UNSUPPORTED)


@pytest.mark.parametrize("stdin", [
    pytest.param(_job_line("ios_app"), id="ios_app_as_written_in_the_golden"),
    pytest.param(_job_line("ios_app", set={**_UNKNOWN_KEYS_AT_EVERY_LEVEL, "deviceRequest.futureKey": {"k": [1]},
                                           "target.app.futureKey": "z"}),
                 id="ios_app_with_unknown_keys_at_every_level"),
])
def test_main_entry_takes_an_ios_app_job_of_the_protocol_shape_to_the_target_check(stdin):
    """形态合约定的 iOS 应用 job（golden 原样；顶层、各层嵌套的对象、设备请求与应用条目里各多一个不认识的键，ADR 0037 决策 7「读的
    一方」）过了形态核对，到了目标核对：本 worker 的 WORKER_TARGETS 只有桌面网页，两行都给不支持 iOS 应用那一句、scopeId 为 ia，在建
    会话之前以 0 退出（ADR 0049 决策 7）。"""
    assert novaact_worker_exit(stdin=stdin) == _refused(
        "ia", "这个 worker 不支持在 iOS 应用上执行测试（它支持：桌面网页）。请改用支持该目标的引擎。")


def _exit_and_requests_at_a_recording_endpoint(tmp_path, stdin: bytes) -> tuple[WorkerExit, list]:
    """设了 RUN_ID、假凭证与区域、AWS 端点指向本机回环上的 _FakeAws（没有对象：每个 GET 都答 404，SDK 对 404 不重试，收到的请求个数
    因此不随重试的设置变化）的环境里，把 stdin 交给真实子进程，交回整份出口与假端点收到的整份请求序列。"""
    _FakeAws.objects = {}
    _FakeAws.put_items = []
    _FakeAws.requests = []
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FakeAws)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        env = worker_env(HOME=str(tmp_path), AWS_CONFIG_FILE=str(tmp_path / "absent"),
                         AWS_SHARED_CREDENTIALS_FILE=str(tmp_path / "absent"), AWS_REGION="us-east-1",
                         AWS_ACCESS_KEY_ID="test-access-key", AWS_SECRET_ACCESS_KEY="test-secret-key",
                         AWS_ENDPOINT_URL=f"http://127.0.0.1:{server.server_address[1]}", RUN_ID="20260629T141207Z-a3f9c1")
        got = novaact_worker_exit(stdin=stdin, env=env)
    finally:
        server.shutdown()
        server.server_close()
    return got, list(_FakeAws.requests)


@pytest.mark.parametrize("index", [pytest.param(_TWO_POW_53_PLUS_1, id="9007199254740993"),
                                   pytest.param(_SIXTY_FOUR_ONES, id="64_digits")])
def test_main_entry_refuses_a_step_index_beyond_2_53_without_starting_a_session(tmp_path, index):
    """index 写成整数字面量 9007199254740993 或 64 位整数：设了 RUN_ID、假凭证与区域、AWS 端点指向本机回环上记下全部请求的假端点
    （建会话的请求发得出去的环境，见 test_main_entry_sends_the_session_request_to_the_recording_endpoint_once_a_desktop_job_passes_the_precheck），
    worker 只发这一条 scope_done、以 0 退出，假端点一个请求也没有收到。"""
    assert _exit_and_requests_at_a_recording_endpoint(tmp_path, _desktop(literal={"scenarios.0.steps.0.index": index})) == (
        _refused("web", _off_contract("scenarios[0].steps[0].index 超过 2 的 53 次方")), [])


def test_main_entry_sends_the_session_request_to_the_recording_endpoint_once_a_desktop_job_passes_the_precheck(tmp_path):
    """与 test_main_entry_refuses_a_step_index_beyond_2_53_without_starting_a_session 同一环境，送 golden 原样的桌面 job（index 为 0）：
    过了自检，建会话的第一个请求（读 workflow 定义）发到假端点，假端点答 404，请求序列恰是这一项。那条用例里假端点收到的空序列因此出自
    自检的拒绝，不出自这个环境发不出请求。这一行在请求失败之后的退出码与输出不属这一条用例。"""
    _, requests = _exit_and_requests_at_a_recording_endpoint(tmp_path, _desktop())
    assert requests == ["GET /workflow-definitions/gherkai-worker"]


# ---- 目标与墙钟预算：与夹具同一份 targets（桌面网页，与会话上限 8880 秒的 Android 网页），自检的返回值 ----

def _over_the_android_web_session_limit(budget: str) -> str:
    """墙钟预算超过 Android 网页会话上限 8880 秒时的那一句：budget 是说明里写出的预算秒数。"""
    return f"这个 job 的墙钟预算 {budget} 秒超过了 Android 网页的会话上限 8880 秒。请调低这个 scope 的 @timeout 或 --default-job-timeout。"


@pytest.mark.parametrize("timeout, expected", [
    pytest.param("9e15", Refusal(_over_the_android_web_session_limit("9000000000000000"), "aw"), id="9e15"),
    pytest.param("9007199254740993.0", Refusal(_over_the_android_web_session_limit("9007199254740992"), "aw"), id="9007199254740993.0"),
    pytest.param("1e21", Refusal(_off_contract("timeoutS（job 墙钟预算）超过 2 的 53 次方"), "aw"), id="1e21"),
    pytest.param("8880", {**GOLDEN["android_web"], "timeoutS": 8880}, id="8880_equal_to_the_limit"),
    pytest.param("null", {**GOLDEN["android_web"], "timeoutS": None}, id="null"),
])
def test_android_web_budget_is_checked_against_the_session_limit_of_the_same_targets(timeout, expected):
    """以 golden 里 Android 网页那份 job 为底、timeoutS 写成下列字面量，交给自检（ADR 0049 决策 7）：9e15 与 9007199254740993.0 超过
    会话上限，说明里的预算按解析得到的值写成整数，与 Midscene 一侧逐字相同；1e21 同样大于会话上限，但先由形态核对按超过 2 的 53 次方
    拒绝，不给超过会话上限那一句；等于上限的 8880 与 null 放行，交回解析出的 job（连各层的类型一起比）。scopeId 都为 aw。"""
    line = case_line({"base": "android_web", "literal": {"timeoutS": timeout}})
    assert _typed(outcome(precheck_job, line, REFUSALS["targets"])) == _typed(expected)


# ---- 拒绝事件的形态：scopeId 的取法，回写的标识在建会话之前核过（真实子进程的整份出口）----

_SCOPE_ID_NOT_UTF8 = _off_contract("scope.id 含不能按 UTF-8 编码的字符")


@pytest.mark.parametrize("stdin, expected", [
    pytest.param(_desktop(literal={"scope.id": '"\\ud800"'}), _refused("unknown", _SCOPE_ID_NOT_UTF8), id="scope_id_lone_surrogate"),
    pytest.param(_fixture_line("scope_id_lone_surrogate"), _refused("unknown", _SCOPE_ID_NOT_UTF8),
                 id="scope_id_lone_surrogate_after_a_letter"),
    pytest.param(_fixture_line("version_checked_before_lone_surrogate_scope_id"), _refused("unknown", _another_version("3")),
                 id="version_3_with_lone_surrogate_scope_id"),
    pytest.param(b'{"schemaVersion": 3, "scope": {"id": "s1"}}\n', _refused("s1", _another_version("3")), id="version_3_with_scope_id_s1"),
    pytest.param(_desktop(set={"scenarios.0.id": ""}), _refused("web", _off_contract("scenarios[0].id 不是非空字符串")),
                 id="scenario_id_empty"),
    pytest.param(_desktop(literal={"scenarios.0.id": '"a\\udc00"'}),
                 _refused("web", _off_contract("scenarios[0].id 含不能按 UTF-8 编码的字符")), id="scenario_id_lone_surrogate"),
    pytest.param(_fixture_line("nesting_33_levels_of_arrays"), _refused("unknown", _TOO_DEEP), id="nesting_33_levels_of_arrays"),
    pytest.param(_fixture_line("step_index_beyond_2_53"),
                 _refused("web", _off_contract("scenarios[0].steps[1].index 超过 2 的 53 次方")), id="step_index_beyond_2_53"),
    pytest.param(_fixture_line("not_utf8"), _refused("unknown", _NOT_AN_OBJECT), id="not_utf8"),
])
def test_main_entry_refuses_raw_job_lines_before_any_session(stdin, expected):
    """主入口从 stdin 的原始字节读起（ADR 0024「worker 协议版本与 job 行的键」）：scope.id 写成 \\ud800 或 a\\ud800（同版本），或异版本
    job 的 scope.id 写成 \\ud800 时，scopeId 为 unknown；异版本 job 的 scope.id 读得出（s1）时取它；scenarios[0].id 为空串或含孤立的
    代理码元时在建会话之前点名这个标识；不认识的键下嵌套 33 层、steps[1].index 超过 2 的 53 次方、不是 UTF-8 的字节各给自己那一句。
    都以 0 退出，标准输出恰是这一条 scope_done，标准错误恰是一行诊断；自检放过这一行时 worker 因为没有 RUN_ID 以 1 退出，出口与此不同。
    core 读这一行的结果由 core/tests/test_wire.py 以同一行文本核。"""
    assert novaact_worker_exit(stdin=stdin) == expected


class _FakeAws(http.server.BaseHTTPRequestHandler):
    """本机回环上的假端点：记下收到的每一个请求（带 X-Amz-Target 的记操作名，别的记方法与不带查询串的路径）；GET /<桶>/<键> 回对象；
    DynamoDB 的 PutItem 记下请求体、回空对象。"""
    objects: dict = {}
    put_items: list = []
    requests: list = []

    def parse_request(self):
        # 每个请求在按方法分派之前都经过这里：没有对应处理方法的请求（如 HEAD、PUT）也记下
        ok = super().parse_request()
        if ok:
            target = self.headers.get("X-Amz-Target")
            self.requests.append(target.rsplit(".", 1)[-1] if target else f"{self.command} {self.path.split('?')[0]}")
        return ok

    def do_GET(self):  # noqa: N802
        body = self.objects.get(self.path, b"")
        self.send_response(200 if self.path in self.objects else 404)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):  # noqa: N802
        data = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        if self.headers.get("X-Amz-Target", "").endswith(".PutItem"):
            self.put_items.append(json.loads(data))
        self.send_response(200)
        self.send_header("Content-Type", "application/x-amz-json-1.0")
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *args):
        pass


_SEVEN_DAYS_S = 7 * 24 * 60 * 60
# 整份比对时换下 expires_at 的值：它是写入时刻加 7 天，写入时刻不受控
_WRITTEN_PLUS_SEVEN_DAYS = "写入时刻加 7 天"


def _expiry_in_range(put_items: list, before: int, after: int) -> list:
    """PutItem 的请求体，其中 Item 的 expires_at 恰是 {"N": 十进制整数}、落在执行前后两个时刻（秒）各加 7 天之间时换成
    _WRITTEN_PLUS_SEVEN_DAYS，其余照原样；不合时保持原值，整份比对因此失败并显出它。"""
    out = copy.deepcopy(put_items)
    for body in out:
        item = body.get("Item") if isinstance(body, dict) else None
        expiry = item.get("expires_at") if isinstance(item, dict) else None
        if (isinstance(expiry, dict) and list(expiry) == ["N"] and isinstance(expiry["N"], str) and expiry["N"].isdigit()
                and before + _SEVEN_DAYS_S <= int(expiry["N"]) <= after + _SEVEN_DAYS_S):
            item["expires_at"] = _WRITTEN_PLUS_SEVEN_DAYS
    return out


@pytest.mark.parametrize("line, scope_id, message", [
    pytest.param(_fixture_line("version_exponent"), "web", _NOT_AN_INTEGER, id="version_exponent"),
    pytest.param(_fixture_line("version_checked_before_lone_surrogate_scope_id"), "unknown", _another_version("3"),
                 id="version_checked_before_lone_surrogate_scope_id"),
    pytest.param(_fixture_line("nesting_33_levels_of_arrays"), "unknown", _TOO_DEEP, id="nesting_33_levels_of_arrays"),
    pytest.param(_fixture_line("number_65_chars_integer"), "unknown", _TOO_LONG, id="number_65_chars_integer"),
    pytest.param(_fixture_line("step_index_beyond_2_53"), "web", _off_contract("scenarios[0].steps[1].index 超过 2 的 53 次方"),
                 id="step_index_beyond_2_53"),
    pytest.param(_fixture_line("device_request_with_both_selections_null"), "aw",
                 _off_contract("缺 deviceRequest.deviceArn 或 deviceRequest.osVersion"), id="device_request_with_both_selections_null"),
])
def test_cloud_entry_refuses_the_object_store_job_line_and_writes_the_event_to_the_events_table(tmp_path, line, scope_id, message):
    """云端的两个边缘（ADR 0024「I/O 边缘可注入接口」节 JobSource 条）：job 行从对象存储读（JOB_S3_URI），事件直写 events 表
    （EVENTS_DDB_TABLE）。对象的内容与本文件 stdin 入口的用例送的字节相同：schemaVersion 写成 2e0、异版本且 scope.id 含孤立的代理
    码元、不认识的键下嵌套 33 层、65 个字符的数字、steps[1].index 超过 2 的 53 次方、设备选择两项都为 null，后接一个换行。worker 以 0
    退出，标准输出为空，标准错误恰是 stdin 入口的那一行诊断；假端点依次恰好收到读这个对象的 GET 与一次 PutItem，没有建会话的请求；
    PutItem 整份比对：表是 events，pk 取 RUN_ID 与 SCOPE_ID（chan，与 job 的 scope.id 都不同），seq 为 1，body 与 stdin 入口写到标准
    输出的那一行逐字相同（scopeId 取自 job），expires_at 按执行前后的时刻比范围。真子进程，AWS 的两个端点是本机回环上的假端点，不联网。"""
    _FakeAws.objects = {"/bkt/run-1/jobs/web.json": line}
    _FakeAws.put_items = []
    _FakeAws.requests = []
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FakeAws)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        env = worker_env(HOME=str(tmp_path), AWS_CONFIG_FILE=str(tmp_path / "absent"),
                         AWS_SHARED_CREDENTIALS_FILE=str(tmp_path / "absent"), AWS_REGION="us-east-1",
                         AWS_ACCESS_KEY_ID="test-access-key", AWS_SECRET_ACCESS_KEY="test-secret-key",
                         AWS_ENDPOINT_URL=f"http://127.0.0.1:{server.server_address[1]}", JOB_S3_URI="s3://bkt/run-1/jobs/web.json",
                         EVENTS_DDB_TABLE="events", RUN_ID="run-1", SCOPE_ID="chan")
        before = int(time.time())
        got = novaact_worker_exit(env=env)
        after = int(time.time())
    finally:
        server.shutdown()
        server.server_close()
    from_stdin = _refused(scope_id, message)
    assert (got, _FakeAws.requests, _expiry_in_range(_FakeAws.put_items, before, after)) == (
        WorkerExit(0, "", from_stdin.err), ["GET /bkt/run-1/jobs/web.json", "PutItem"],
        [{"TableName": "events", "Item": {"pk": {"S": "run-1#chan"}, "seq": {"N": "1"}, "body": {"S": from_stdin.out.removesuffix("\n")},
                                          "expires_at": _WRITTEN_PLUS_SEVEN_DAYS}}])
