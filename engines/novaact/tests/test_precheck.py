"""建会话前的自检（ADR 0049 决策 7；0048 决策 3、4；0024「worker 协议版本与 job 行的键」）：job 行从原始字节读起，嵌套过深或数字
过长（解析之前的文本预检）、不是 JSON 对象、schemaVersion 没有记下、不是整数或与本 worker 的不同、形态不合约定（缺必有键、取值不合、
整数按字面量判断）、目标不在 targets 里、预算超过会话上限，都拒绝；各句只陈述事实、不带内部指代，与 Midscene worker 逐字相同
（engines/fixtures/worker-refusals.json）；与能力自述同一份 WORKER_TARGETS。"""
from __future__ import annotations

import copy
import http.server
import json
import os
import re
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from gherkai_worker_novaact import run_scope as rs
from gherkai_worker_novaact.lib.job_source import JobSource
from gherkai_worker_novaact.lib.precheck import (MAX_JOB_NESTING, MAX_NUMBER_LITERAL_CHARS, WORKER_PROTOCOL_VERSION, Refusal,
                                                 precheck_job, precheck_target, target_label)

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


@pytest.mark.parametrize("case", REFUSALS["job_cases"], ids=[c["name"] for c in REFUSALS["job_cases"]])
def test_refusal_messages_match_the_cross_language_fixture(case):
    """同一行 job 交给两个 worker 得到同一个放行或拒绝、拒绝时同一句（ADR 0037 决策 7「说明的要点」表；ADR 0024「worker 协议版本与
    job 行的键」）：解析之前的文本预检按文本从前往后报先遇到的嵌套过深或数字过长，各一句；不是 JSON 对象一句；版本不同只在两边都有值时
    说，没有记下与不是整数各是一句；先核协议版本、再核形态、最后核目标与预算；整数按字面量判断（2.0、2e0、true、"2" 都不是整数）；
    形态违约点名缺了哪个键或不合哪一条；各句只陈述事实。"""
    line = case_line(case)
    got = precheck_job(line, REFUSALS["targets"])
    if case["message"] is None:
        assert got == json.loads(line.decode("utf-8"))  # 通过时交回解析出的 job，主流程读的就是它
    else:
        assert isinstance(got, Refusal) and got.message == case["message"]
        assert got.scope_id == expected_scope_id(case)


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
    assert precheck_job(_line(GOLDEN["desktop"]), rs.WORKER_TARGETS) == GOLDEN["desktop"]


def test_official_event_sample_carries_the_actual_refusal():
    """core 的官方事件样本里执行前失败那一条取本 worker 的实际说明：拒绝句改了而样本没跟上时这条失败，core 的协议核对与 CLI 的
    字段变异护栏才不会读着 worker 早已不再写出的句子。"""
    samples = json.loads((Path(__file__).resolve().parents[3] / "core" / "tests" / "fixtures" / "official_worker_events.json")
                         .read_text(encoding="utf-8"))
    seq = next(s for s in samples["sequences"] if s["name"] == "novaact-precheck-unknown-scope")
    sampled = json.loads(seq["lines"][-1]["line"])
    got = precheck_job(b'{"schemaVersion": 3}', rs.WORKER_TARGETS)
    assert isinstance(got, Refusal) and (sampled["message"], sampled["scopeId"]) == (got.message, got.scope_id)


def test_worker_protocol_version_is_pinned_by_fixtures_and_capabilities():
    """本 worker 的协议版本常量与跨语言 golden、拒绝说明的夹具一致，能力自述写的是同一个数；文本预检的两个上限与夹具一致。"""
    assert REFUSALS["worker_protocol_version"] == WORKER_PROTOCOL_VERSION
    assert (REFUSALS["max_job_nesting"], REFUSALS["max_number_literal_chars"]) == (MAX_JOB_NESTING, MAX_NUMBER_LITERAL_CHARS)
    assert {j["schemaVersion"] for j in GOLDEN.values()} == {WORKER_PROTOCOL_VERSION}
    assert rs._capabilities()["schema_version"] == WORKER_PROTOCOL_VERSION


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
    """两个入口都交出首行的原始字节、不解析：2.0 这类写法留给自检判断，不是 UTF-8 的字节也原样交出、由自检拒绝；单独的 \\r 不算换行。"""
    import io
    from unittest.mock import MagicMock
    import boto3

    raw = b'{"schemaVersion": 2.0,\r "x": "\xff"}'
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw + b"\n{}\n")))
    assert JobSource.from_env().read() == raw
    fake_s3 = MagicMock()
    fake_s3.get_object.side_effect = lambda Bucket, Key: {"Body": io.BytesIO(raw + b"\n{}\n")}
    monkeypatch.setattr(boto3, "client", lambda *a, **k: fake_s3)
    monkeypatch.setenv("JOB_S3_URI", "s3://bkt/run-1/jobs/web.json")
    assert JobSource.from_env().read() == raw


def _clean_env() -> dict:
    keep = ("PATH", "PYTHONPATH", "PYTHONHOME", "HOME", "TMPDIR", "LANG", "LC_ALL", "SYSTEMROOT", "VIRTUAL_ENV")
    env = {k: v for k, v in os.environ.items() if k in keep}
    env["AWS_EC2_METADATA_DISABLED"] = "true"
    return env


def _run_worker(stdin: bytes, env: dict) -> tuple[int, list[dict], str]:
    """真子进程（不设 EVENTS_FD，事件回落到 stdout）：stdout 的每一行都按 JSON 解析，与 core 读事件通道同一口径（空行与只有空白的行
    同样读不成事件），多出一行不是事件的文字或空行即失败。"""
    proc = subprocess.run([sys.executable, "-m", "gherkai_worker_novaact"], input=stdin, capture_output=True, timeout=120, env=env)
    events = [json.loads(l) for l in proc.stdout.decode("utf-8").splitlines()]
    return proc.returncode, events, proc.stderr.decode("utf-8", "replace")


def test_main_entry_rejects_device_job_before_any_session():
    """自检接在主入口建会话之前（ADR 0049 决策 7）：真子进程、剥掉 AWS 环境、喂一个形态完整的 android/web job——唯一的事件是
    scope_done{status: error, errorType: precheck_failed, message}，不发 scope_started，退出码 0。"""
    code, events, err = _run_worker(_line(GOLDEN["android_web"]) + b"\n", _clean_env())
    assert code == 0, err[-800:]
    assert [e["type"] for e in events] == ["scope_done"], (events, err[-500:])
    assert (events[0]["status"], events[0]["errorType"]) == ("error", "precheck_failed") and "不支持在 Android 网页上" in events[0]["message"]


@pytest.mark.parametrize("name", ["version_decimal_point", "version_exponent", "version_checked_before_missing_scope",
                                  "version_checked_before_lone_surrogate_scope_id", "scope_id_lone_surrogate",
                                  "device_target_without_device_request", "json_null", "not_utf8", "not_utf8_in_otherwise_valid_job",
                                  "nesting_33_levels_of_arrays", "number_65_chars_integer"])
def test_main_entry_refuses_raw_job_lines_before_any_session(name):
    """主入口从 stdin 的原始字节读起：字面量 2.0 与 2e0、异版本且缺 scope、scope.id 含孤立的代理码元（异版本与同版本各一）、同版本但
    设备目标没有设备请求、顶层 null、不是 UTF-8 的字节（含读得出 scope.id 的合法 job 里的一个坏字节）、嵌套 33 层、65 个字符的数字，
    stdout 都只有一行，即一条 scope_done{precheck_failed}，scopeId 是能按 UTF-8 编码的非空字符串（读不出这样的值时为 unknown），说明
    与夹具逐字相同，退出码 0，不建会话。"""
    case = _case(name)
    code, events, err = _run_worker(case_line(case) + b"\n", _clean_env())
    assert code == 0, err[-800:]
    assert events == [{"type": "scope_done", "scopeId": case["scope_id"], "status": "error", "errorType": "precheck_failed",
                       "message": case["message"]}], err[-500:]


@pytest.mark.parametrize("scope_id, expect", [("old", "old"), ([1], "unknown"), (True, "unknown")], ids=["text", "list", "bool"])
def test_main_entry_rejects_job_without_schema_version_before_reading_anything_else(scope_id, expect):
    """版本核对先于读 job 行的任何别的键：缺 schemaVersion 的桌面 job（scenarios 也缺）只得到一条 precheck_failed，不是 KeyError 退出；
    scopeId 尽力取，不是非空文本时记 unknown（与 Midscene 侧同一兜底）。"""
    job = {"scope": {"id": scope_id, "name": "old"}, "engine": "novaact", "assertionVotes": 1}
    code, events, err = _run_worker(_line(job) + b"\n", _clean_env())
    assert code == 0, err[-800:]
    assert [e["type"] for e in events] == ["scope_done"], (events, err[-500:])
    assert events[0]["scopeId"] == expect and events[0]["errorType"] == "precheck_failed"
    assert events[0]["message"] == f"交给这个 worker 的 job 没有记下 worker 协议版本，这个 worker 是 {WORKER_PROTOCOL_VERSION}，没有执行这个 job。"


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


@pytest.mark.parametrize("name", ["version_exponent", "version_checked_before_lone_surrogate_scope_id", "nesting_33_levels_of_arrays",
                                  "number_65_chars_integer"])
def test_cloud_entry_refuses_the_object_store_job_line_and_writes_the_event_to_the_events_table(tmp_path, name):
    """云端的两个边缘：job 行从对象存储读（JOB_S3_URI），事件直写 events 表（EVENTS_DDB_TABLE）。对象里的 schemaVersion 写成 2e0，
    或异版本且 scope.id 含孤立的代理码元，或嵌套 33 层、有 65 个字符的数字，worker 在建会话之前拒绝，events 表里恰有一条
    scope_done{precheck_failed}，正文与夹具逐字相同；假端点收到的请求恰是读这个对象的一次 GetObject 与写这条事件的一次 PutItem，
    没有别的（不建会话）。真子进程，AWS 的两个端点是本机回环上的假端点（AWS_ENDPOINT_URL），不联网。"""
    case = _case(name)
    _FakeAws.objects = {"/bkt/run-1/jobs/web.json": case_line(case) + b"\n"}
    _FakeAws.put_items = []
    _FakeAws.requests = []
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FakeAws)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        env = _clean_env()
        env.update({
            "HOME": str(tmp_path), "AWS_CONFIG_FILE": str(tmp_path / "absent"), "AWS_SHARED_CREDENTIALS_FILE": str(tmp_path / "absent"),
            "AWS_REGION": "us-east-1", "AWS_ACCESS_KEY_ID": "test-access-key", "AWS_SECRET_ACCESS_KEY": "test-secret-key",
            "AWS_ENDPOINT_URL": f"http://127.0.0.1:{server.server_address[1]}",
            "JOB_S3_URI": "s3://bkt/run-1/jobs/web.json", "EVENTS_DDB_TABLE": "events", "RUN_ID": "run-1", "SCOPE_ID": "web",
        })
        proc = subprocess.run([sys.executable, "-m", "gherkai_worker_novaact"], stdin=subprocess.DEVNULL, capture_output=True,
                              timeout=120, env=env)
    finally:
        server.shutdown()
        server.server_close()
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")[-800:]
    assert sorted(_FakeAws.requests) == sorted(["GET /bkt/run-1/jobs/web.json", "PutItem"]), _FakeAws.requests
    assert len(_FakeAws.put_items) == 1, _FakeAws.put_items
    item = _FakeAws.put_items[0]["Item"]
    assert item["pk"] == {"S": "run-1#web"}
    assert json.loads(item["body"]["S"]) == {"type": "scope_done", "scopeId": case["scope_id"], "status": "error",
                                             "errorType": "precheck_failed", "message": case["message"]}
