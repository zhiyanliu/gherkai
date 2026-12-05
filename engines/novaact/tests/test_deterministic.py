"""确定性注册表单测（ADR 0022）——纯单元，不连 AWS、不起浏览器。

运行（从 repo 根）：uv run pytest -q engines/novaact/tests/test_deterministic.py
"""
import re
import sys
from pathlib import Path

import pytest

from gherkai_worker_novaact import deterministic as d

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "cli" / "tests"))
from _exits import WorkerExit, novaact_worker_exit  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate():
    # snapshot/restore（非 clear-only）：本文件测试用干净表，退出时还原真 step——避免同 pytest 进程内
    # 后续文件（若依赖脚手架真 step）撞「注册表被上游文件清空」的顺序性假绿/假红。
    saved = list(d._REGISTRY)
    d.clear()
    yield
    d._REGISTRY[:] = saved


def test_register_and_match_with_named_groups():
    seen = []
    d.deterministic(r'页面地址匹配 "(?P<pattern>.+)"', description="测试", example="Then 测试")(lambda ctx, pattern: seen.append(pattern))
    hit = d.match('页面地址匹配 "/wiki/OpenAI"')
    assert hit is not None
    assert hit.groups == {"pattern": "/wiki/OpenAI"}
    kind, handler = d.select_handler(hit, "desktop", "web")  # 装饰器写法等价于只有 playwright 句柄
    assert kind == "playwright"
    handler(object(), **hit.groups)
    assert seen == ["/wiki/OpenAI"]


def test_miss_returns_none():
    d.deterministic(r'页面地址匹配 "(?P<pattern>.+)"', description="测试", example="Then 测试")(lambda ctx, pattern: None)
    assert d.match("搜索 OpenAI") is None


def test_multiple_hits_raises_conflict():
    d.deterministic(r"地址(?P<a>.+)", description="测试", example="Then 测试")(lambda ctx, a: None)
    d.deterministic(r"(?P<b>地址.+)", description="测试", example="Then 测试")(lambda ctx, b: None)
    with pytest.raises(d.DeterministicConflict) as ei:
        d.match("地址匹配 x")
    # 冲突清单只经 message 传（派发侧只取 str(e) 落进 step_done.message）→ 撞上的两条模式串都得在 message 里，
    # 否则 QA 无法定位是哪两条撞了。要结构化清单走 match_batch 的 {"conflict": [...]}（ADR 0036），不挂异常字段。
    assert r"地址(?P<a>.+)" in str(ei.value) and r"(?P<b>地址.+)" in str(ei.value)


def test_handler_assertion_propagates():
    @d.deterministic(r"必假", description="测试", example="Then 测试")
    def _h(ctx):
        raise AssertionError("故意失败")

    hit = d.match("必假")
    assert hit is not None
    _kind, handler = d.select_handler(hit, "desktop", "web")
    with pytest.raises(AssertionError, match="故意失败"):
        handler(object(), **hit.groups)


def test_no_named_groups_empty_dict():
    d.deterministic(r"固定文本", description="测试", example="Then 测试")(lambda ctx: None)
    hit = d.match("固定文本")
    assert hit is not None
    groups = hit.groups
    assert groups == {}


def test_missing_metadata_fails_loud():
    """description/example 必填（ADR 0036：注册即暴露，缺元数据意味着能力不可发现，fail-loud）。"""
    with pytest.raises(TypeError):
        d.deterministic(r"x")  # 旧签名（无元数据）直接不成立
    with pytest.raises(ValueError, match="description/example"):
        d.deterministic(r"x", description="", example="y")


def test_list_registry_reflects_registrations():
    d.deterministic(r'页面地址匹配 "(?P<p>.+)"', description="断言 URL", example='Then 页面地址匹配 "/x"')(
        lambda ctx, p: None)
    got = d.list_registry()
    assert got == [{"pattern": r'页面地址匹配 "(?P<p>.+)"', "description": "断言 URL",
                    "example": 'Then 页面地址匹配 "/x"', "keywords": ["Given", "When", "Then"],  # 缺省接受全部关键字
                    "targets": [{"device": "desktop", "ui_kinds": ["web"]}]}]  # 只有 playwright 句柄 → 桌面网页（ADR 0050 决策 1）


def test_keywords_declaration_normalized_and_validated():
    """条目可声明适用关键字（ADR 0050 决策 1）：封闭集合、非空、不重复，自述按规范顺序给出。"""
    d.deterministic(r"仅 Then", description="x", example="y", keywords=("Then",))(lambda ctx: None)
    d.deterministic(r"先 When 后 Given", description="x", example="y", keywords=["When", "Given"])(lambda ctx: None)
    assert [e["keywords"] for e in d.list_registry()] == [["Then"], ["Given", "When"]]
    with pytest.raises(ValueError, match="不能为空"):
        d.deterministic(r"a", description="x", example="y", keywords=())
    with pytest.raises(ValueError, match="未知取值"):
        d.deterministic(r"b", description="x", example="y", keywords=("And",))
    with pytest.raises(ValueError, match="重复"):
        d.deterministic(r"c", description="x", example="y", keywords=("Then", "Then"))


def test_match_checks_keyword_after_hit():
    """命中模式但关键字不在条目声明里 → DeterministicKeywordMismatch（不转 AI、不顺延）；不传关键字则不核对（兼容）。"""
    d.deterministic(r"仅给定", description="x", example="y", keywords=("Given",))(lambda ctx: None)
    assert d.match("仅给定", "Given") is not None
    assert d.match("仅给定") is not None
    with pytest.raises(d.DeterministicKeywordMismatch) as ei:
        d.match("仅给定", "Then")
    assert "只在 Given 下有意义" in str(ei.value) and "当前关键字是 Then" in str(ei.value)
    assert ei.value.pattern == r"仅给定" and ei.value.keywords == ("Given",)


def test_registry_dump_via_capabilities_real_subprocess():
    """注册表清单经自述入口出去（ADR 0036「2.」/「5.」）真子进程：`--capabilities` 的 `deterministic_steps`
    键含脚手架真 step、每项元数据齐全（清单没有自己的 flag——加键不加入口，见「5.」）。"""
    import json as _json
    import subprocess
    import sys as _sys

    # 真子进程按**分发形态**拉起（ADR 0037 决策 3 定位链第二级 `python -m …`），不再指脚本路径——
    # 组合根 spawn 的就是这条 cmd，测的即生产拉起方式。
    import os as _os
    env = {k: v for k, v in _os.environ.items() if k != "GHERKAI_STEPS_DIR"}  # 只看脚手架自身的条目
    proc = subprocess.run([_sys.executable, "-m", "gherkai_worker_novaact", "--capabilities"],
                          capture_output=True, timeout=60, env=env)
    assert proc.returncode == 0, proc.stderr.decode()[-300:]
    entries = _json.loads(proc.stdout.decode("utf-8"))["deterministic_steps"]
    from gherkai_worker_novaact.deterministic_steps import ADDRESS_PATTERN
    # 脚手架差集：内建导航是唯一的内建条目（ADR 0020 第 2、3 条）——曾内置的「页面地址匹配」已退役，示范进 features/steps/。
    assert [e["pattern"] for e in entries] == [ADDRESS_PATTERN], entries
    assert entries[0]["keywords"] == ["Given", "When"], entries
    assert all(e.get("description") and e.get("example") for e in entries)


def test_address_pattern_cross_engine_fixture():
    """内建导航模式的跨语言对拍（ADR 0020 第 3 条）：同一组文本在两引擎上命中结果与 url 组一致，用例集只有一份
    （engines/fixtures/navigation-address-cases.json，Midscene 侧的 deterministic.test.mts 读同一个文件）。"""
    import json as _json
    from pathlib import Path

    from gherkai_worker_novaact.deterministic_steps import ADDRESS_PATTERN
    cases = _json.loads((Path(__file__).resolve().parents[2] / "fixtures" / "navigation-address-cases.json")
                        .read_text(encoding="utf-8"))["cases"]
    assert len(cases) >= 10
    pat = re.compile(ADDRESS_PATTERN)
    for c in cases:
        m = pat.search(c["text"])
        assert (m is not None) == c["hit"], c
        if m:
            assert m.group("url") == c["url"], c


def test_registry_cross_engine_fixture():
    """注册表语义的跨语言对拍（ADR 0050 决策 1、0022 冲突规则）：同一组注册输入，两侧清单的 keywords 与 match_batch
    对探针的回答一致。用例集与上一条同一个文件的 registry 段，`<NAV>` 代入内建导航的 ADDRESS_PATTERN；
    其中一条是「使用方的宽模式也匹配裸地址 → 冲突、不做覆盖」。"""
    import json as _json
    from pathlib import Path

    from gherkai_worker_novaact.deterministic_steps import ADDRESS_PATTERN
    reg = _json.loads((Path(__file__).resolve().parents[2] / "fixtures" / "navigation-address-cases.json")
                      .read_text(encoding="utf-8"))["registry"]

    def sub(v):
        if isinstance(v, str):
            return ADDRESS_PATTERN if v == "<NAV>" else v
        if isinstance(v, list):
            return [sub(x) for x in v]
        if isinstance(v, dict):
            return {k: sub(x) for k, x in v.items()}
        return v

    d.clear()
    for e in reg["entries"]:
        d.deterministic(sub(e["pattern"]), description=e["description"], example=e["example"],
                        keywords=e.get("keywords"))(lambda ctx, **groups: None)
    assert [x["keywords"] for x in d.list_registry()] == reg["expected_keywords"]
    for p in reg["probes"]:
        assert d.match_batch([{"keyword": p["keyword"], "text": p["text"]}]) == [sub(p["expect"])], p  # 每条都带 keyword 键（可为 null）


def test_match_batch_hit_miss_conflict():
    """match_batch（ADR 0036 决策 4）：命中/未命中/冲突结构化返回（冲突不抛——plan 是用例预检、不是执行）。"""
    d.deterministic(r'页面地址匹配 "(?P<p>[^"]+)"', description="断言 URL", example="Then …")(lambda ctx, p: None)
    d.deterministic(r"地址(?P<a>.+)", description="x", example="y")(lambda ctx, a: None)
    got = d.match_batch([{"keyword": None, "text": t} for t in ('页面地址匹配 "x"', "无关文本", "地址什么的")])
    assert got[0] == {"conflict": [r'页面地址匹配 "(?P<p>[^"]+)"', r"地址(?P<a>.+)"]}  # 两条都命中 → 冲突
    assert got[1] is None
    assert got[2] == {"pattern": r"地址(?P<a>.+)", "description": "x"}


def test_match_batch_items_with_keyword():
    """match_batch 的每项是 {keyword, text}（ADR 0036 决策 4、0050 决策 1）：命中但关键字不符 → keyword_mismatch；keyword 为 None 不核对。"""
    d.deterministic(r"仅给定", description="x", example="y", keywords=("Given",))(lambda ctx: None)
    got = d.match_batch([{"keyword": "Given", "text": "仅给定"}, {"keyword": "Then", "text": "仅给定"},
                         {"keyword": "Then", "text": "没命中"}, {"keyword": None, "text": "仅给定"}])
    assert got[0] == {"pattern": r"仅给定", "description": "x"}
    assert got[1] == {"keyword_mismatch": r"仅给定", "keywords": ["Given"]}
    assert got[2] is None
    assert got[3] == {"pattern": r"仅给定", "description": "x"}  # keyword 为 None：不核对关键字


@pytest.mark.parametrize("items", [
    ["仅给定"],                                                   # 裸字符串（1.4 命令行工具的形态）
    [{"keyword": "Given", "text": "仅给定"}, "仅给定"],            # 混在合法条目之后：整批拒绝、不出部分结果
    [{"text": "仅给定"}],                                         # 缺 keyword 键（null 才表示不核对）
    [{"keyword": "Given"}],                                       # 缺 text 键
    [{"keyword": "Given", "text": 1}],                            # text 不是字符串
    [{"keyword": 1, "text": "仅给定"}],                            # keyword 既不是字符串也不是 null
    {"keyword": "Given", "text": "仅给定"},                        # 不是数组
    {},                                                           # 空对象：同样不是数组
    None, 5,                                                      # 不能逐项遍历的值
])
def test_match_batch_rejects_whole_batch_on_bad_item_shape(items):
    """条目只接受 {keyword, text} 对象（ADR 0036 决策 4）：任一处不合即整批抛 MatchInputError，消息是输入不合协议版本形态的那一句。"""
    d.deterministic(r"仅给定", description="x", example="y", keywords=("Given",))(lambda ctx: None)
    with pytest.raises(d.MatchInputError) as ei:
        d.match_batch(items)
    assert str(ei.value) == d.MATCH_INPUT_MISMATCH


def _refusals_fixture() -> dict:
    import json as _json
    from pathlib import Path

    return _json.loads((Path(__file__).resolve().parents[2] / "fixtures" / "worker-refusals.json").read_text(encoding="utf-8"))


def _match_input(case: dict) -> bytes:
    """夹具里的一份匹配查询输入 → 原始字节（写法见夹具的 _comment）：input_hex 是原始字节，否则把 input 里的两种占位换成给定层数的
    嵌套空数组、给定位数的整数。"""
    if "input_hex" in case:
        return bytes.fromhex(case["input_hex"])
    depth = case.get("nested_arrays", 0)
    text = case["input"].replace('"@@nested_arrays@@"', "[" * depth + "]" * depth)
    return text.replace('"@@long_integer@@"', "1" * case.get("long_integer", 0)).encode("utf-8")


def _match_case(name: str) -> dict:
    return next(c for c in _refusals_fixture()["match_input_cases"] if c["name"] == name)


def test_match_input_fixture_places_the_limits_where_the_names_say():
    """夹具里上限两侧的几份输入确实到了原始字节：层数从顶层数组算起（条目对象是第 2 层），未知键里的 30 层与 31 层嵌套即整份 32 层与
    33 层；数字字面量是给定的字符数；5000 位的整数写成了 5000 个 1。"""
    item = '[{"keyword": "Given", "text": "x", "note": %s}]'
    assert _match_input(_match_case("nesting_32_levels_in_unknown_key")).decode() == item % ("[" * 30 + "]" * 30)
    assert _match_input(_match_case("nesting_33_levels_in_unknown_key")).decode() == item % ("[" * 31 + "]" * 31)
    assert _match_input(_match_case("nesting_33_levels_of_arrays")).decode() == "[" * 33 + "]" * 33
    assert _match_input(_match_case("number_64_chars_integer_in_unknown_key")).decode() == item % ("1" * 64)
    assert _match_input(_match_case("number_65_chars_integer_in_unknown_key")).decode() == item % ("1" * 65)
    assert _match_input(_match_case("integer_5000_digits_in_unknown_key")).decode() == item % ("1" * 5000)


@pytest.mark.parametrize("case", _refusals_fixture()["match_input_cases"], ids=lambda c: c["name"])
def test_match_query_reads_raw_bytes_like_the_job_line(case):
    """匹配查询入口的读法（ADR 0036 决策 4）：原始字节按 UTF-8 严格解码，过与 job 行相同的文本预检（嵌套至多 32 层、数字字面量至多
    64 个字符），再按标准 JSON 解析；不是 UTF-8 文本、超出文本预检的上限（含 5000 位的数字与十万层的嵌套）、不是 JSON（`NaN`、
    `Infinity`、`-Infinity` 出现在任何位置）都整批拒绝，恰在上限之内的输入照形态回答或拒绝，命令行工具写出的输入照常回答（字符串里的
    括号、数字与反斜杠不计入预检）。用例与 Midscene 侧共用跨语言夹具（engines/fixtures/worker-refusals.json 的 match_input_cases），
    两个 worker 对同一份输入给同一结论。"""
    import json as _json

    d.deterministic(r"打开 (?P<url>.+)", description="x", example="y")(lambda ctx, url: None)
    raw = _match_input(case)
    if case["accepted"]:
        assert d.match_query(raw) == d.match_batch(_json.loads(raw.decode("utf-8")))
    else:
        with pytest.raises(d.MatchInputError) as ei:
            d.match_query(raw)
        assert str(ei.value) == d.MATCH_INPUT_MISMATCH


def test_match_input_mismatch_sentence_matches_the_cross_language_fixture():
    """输入不带协议版本，那一句只陈述这个 worker 一边的值、不说该升级哪一边；与 Midscene worker 逐字相同
    （engines/fixtures/worker-refusals.json）。"""
    import json as _json
    from pathlib import Path

    from gherkai_worker_novaact.lib.precheck import WORKER_PROTOCOL_VERSION
    fx = _json.loads((Path(__file__).resolve().parents[2] / "fixtures" / "worker-refusals.json").read_text(encoding="utf-8"))
    assert d.MATCH_INPUT_MISMATCH == fx["match_input_mismatch"]
    assert fx["worker_protocol_version"] == WORKER_PROTOCOL_VERSION


def test_match_input_mismatch_sentence_follows_the_protocol_constant():
    """匹配查询拒绝句里的协议版本取自本 worker 的协议版本常量（lib/precheck 的 WORKER_PROTOCOL_VERSION）：真子进程里先把源头的常量
    换成哨兵值、再加载 worker，经 --match-steps 主入口拒绝 `{}`，写到 stderr 的那一句里的号跟着变。只在现值下比相等，拒绝句（常量的
    定义处或主入口写 stderr 的那一处）写的是常量还是字面量都一样通过；常量升号之后，写成字面量的那一句会说错这个 worker 的协议版本。
    Midscene 侧 run-scope.test.mts 在它的真入口上做同样的核对。"""
    import json as _json
    import os as _os
    import subprocess
    import sys as _sys
    from pathlib import Path

    from gherkai_worker_novaact.lib.precheck import WORKER_PROTOCOL_VERSION

    fx = _json.loads((Path(__file__).resolve().parents[2] / "fixtures" / "worker-refusals.json").read_text(encoding="utf-8"))
    sentinel = WORKER_PROTOCOL_VERSION + 5
    expected = fx["match_input_mismatch"].replace(f"协议版本 {fx['worker_protocol_version']} 的", f"协议版本 {sentinel} 的")
    assert expected != fx["match_input_mismatch"]
    # 引导脚本在加载 worker 的任何别的模块之前改写源头的常量，之后经 worker 的 main() 进入，与 `python -m gherkai_worker_novaact` 同一入口
    bootstrap = ("import sys\n"
                 "from gherkai_worker_novaact.lib import precheck\n"
                 f"precheck.WORKER_PROTOCOL_VERSION = {sentinel}\n"
                 "from gherkai_worker_novaact.run_scope import main\n"
                 "sys.exit(main())\n")
    env = {k: v for k, v in _os.environ.items() if k != "GHERKAI_STEPS_DIR"}
    proc = subprocess.run([_sys.executable, "-c", bootstrap, "--match-steps"], input=b"{}", capture_output=True, timeout=60, env=env)
    assert (proc.returncode, proc.stdout, proc.stderr.decode("utf-8", errors="replace")) == (2, b"", f"worker: {expected}\n")


def test_worker_match_steps_mode_real_subprocess():
    """--match-steps 自述模式真子进程：stdin JSON 数组 → 逐条命中结果（真 step 命中面与派发一致）。"""
    import json as _json
    import subprocess
    import sys as _sys

    payload = _json.dumps([{"keyword": "Given", "text": '"https://www.wikipedia.org/"'},
                           {"keyword": "Then", "text": "https://www.wikipedia.org/"},
                           {"keyword": "When", "text": '在输入框输入 "https://x.example/"'},
                           {"keyword": None, "text": "https://bare.example/"}]).encode("utf-8")
    proc = subprocess.run([_sys.executable, "-m", "gherkai_worker_novaact", "--match-steps"],
                          input=payload, capture_output=True, timeout=60)
    assert proc.returncode == 0, proc.stderr.decode()[-300:]
    got = _json.loads(proc.stdout.decode("utf-8"))
    assert got[0] is not None and "://" in got[0]["pattern"] and "内建导航" in got[0]["description"]
    assert got[1] == {"keyword_mismatch": got[0]["pattern"], "keywords": ["Given", "When"]}  # Then 后只有地址
    assert got[2] is None  # 句子里还有别的内容 → 不是导航、走 AI
    assert got[3] is not None and got[3]["pattern"] == got[0]["pattern"]  # keyword 为 null：不核对关键字


# 匹配查询的输入整批被拒时 worker 写到标准错误的整份内容（这个 worker 的协议版本是 2）
_MATCH_REFUSAL_STDERR = "worker: 匹配查询的输入不合这个 worker 的 worker 协议版本 2 的形态，没有回答。\n"

# 内建导航条目在 Nova 一侧的模式（命名组写作 (?P<…>)）与说明，照 worker 写出的原文抄录
_NAVIGATION_PATTERN = (
    r'^[ \t\r\n\f\v\u00a0\u3000]*(?![^" \t\r\n\f\v\u00a0\u3000]*[.,;:!?)\]}。，、；：！？）】」』〉》］｝〕．…”’〗]'
    r'[ \t\r\n\f\v\u00a0\u3000]*$)(?P<q1>"?)(?P<url>[A-Za-z][A-Za-z0-9+.\-]*://[^" \t\r\n\f\v\u00a0\u3000]+)(?P<q2>")?'
    r'[ \t\r\n\f\v\u00a0\u3000]*$')
_NAVIGATION_DESCRIPTION = "内建导航：整句只是一个地址时直接打开它（网页目标只接受 http(s) 地址）"

# 夹具里照常回答的每一份输入，真入口写到标准输出的整份内容：只有内建条目时，带引号的地址那一条命中内建导航，其余都没有命中
_ANSWERED_STDOUT = {
    "written_by_the_cli": "[null, null]\n",
    "written_by_the_cli_with_quotes_backslashes_brackets_and_digits_in_text": (
        '[{"pattern": "' + _NAVIGATION_PATTERN.replace("\\", "\\\\").replace('"', '\\"') + '", "description": "'
        + _NAVIGATION_DESCRIPTION + '"}, null, null, null, null]\n'),
    "trailing_newline": "[null]\n",
    "escaped_surrogate_pair": "[null]\n",
    "nesting_32_levels_in_unknown_key": "[null]\n",
    "number_64_chars_integer_in_unknown_key": "[null]\n",
    "number_64_chars_fraction_exponent_in_unknown_key": "[null]\n",
}


@pytest.mark.parametrize("case", _refusals_fixture()["match_input_cases"], ids=lambda c: c["name"])
def test_worker_match_steps_entry_refuses_or_answers_each_fixture_input_as_written_out(case):
    """--match-steps 真子进程（ADR 0036 决策 4）：跨语言夹具里的每一份输入交给真入口。整批拒绝的（含嵌套 33 层、65 个字符的数字、5000 位
    的数字与十万层的嵌套）以 2 退出、stdout 为空，stderr 恰是输入不合形态那一行、不带回溯；照常回答的（含恰在上限之内的输入与命令行
    工具写出的输入）以 0 退出、stderr 为空，stdout 恰是 _ANSWERED_STDOUT 里写出的那一行。Midscene 侧的 deterministic.test.mts 在它的
    真入口上对同一份夹具做同样的核对。不设 GHERKAI_STEPS_DIR，子进程里只有内建条目。"""
    got = novaact_worker_exit("--match-steps", stdin=_match_input(case))
    if not case["accepted"]:
        assert got == WorkerExit(2, "", _MATCH_REFUSAL_STDERR)
        return
    assert got == WorkerExit(0, _ANSWERED_STDOUT[case["name"]], "")


@pytest.mark.parametrize("payload", [
    b'["x"]', b'["https://bare.example/"]',          # 裸字符串数组（1.4 命令行工具的形态）
    b'[{"text": "x"}]', b'[{"text": "https://bare.example/"}]',  # 缺 keyword 键
    b"{}", b'"x"', b"null",                            # 不是数组
    b"hello", b"not json",                            # 不是 JSON
    b'[{"keyword": "Given", "text": "x", "note": NaN}]',  # 不属 JSON 的字面量
    b'\xff\xfe',                                      # 不是 UTF-8
    b'[{"keyword": "Given", "text": "x\xff"}]',        # 条目的 text 里有一个不是 UTF-8 的字节
])
def test_worker_match_steps_rejects_bad_input_without_traceback(payload):
    """--match-steps 真子进程（ADR 0036 决策 4）：输入不合契约时以 2 退出、stdout 不出结果，stderr 恰是输入不合形态那一句，不带回溯
    （worker 装了脱敏 excepthook，未捕获的异常会写出回溯，故入口须显式捕获）。不设 GHERKAI_STEPS_DIR，stderr 里没有加载 steps 的那一行。"""
    assert novaact_worker_exit("--match-steps", stdin=payload) == WorkerExit(2, "", _MATCH_REFUSAL_STDERR)


# ---- 多句柄注册面（ADR 0050 决策 1）：跨语言 fixture、单函数兼容、按目标选句柄、不顺延 ----

def _handles_fixture():
    import json as _json
    from pathlib import Path
    return _json.loads((Path(__file__).resolve().parents[2] / "fixtures" / "deterministic-handles.json").read_text(encoding="utf-8"))


def _to_handlers(v):
    """fixture 的 handlers 是协议面方言（snake_case 与 Python 同词；<fn> 占位）：换成 Python 注册面的形态。"""
    if v == "<fn>":
        return lambda ctx, **groups: None
    if v == "<not-a-function>":
        return 42
    if isinstance(v, list):
        return [_to_handlers(x) for x in v]
    if isinstance(v, dict):
        return {k: _to_handlers(x) for k, x in v.items()}
    return v


def test_multi_handle_registration_cross_engine_fixture():
    """多句柄注册的跨语言对拍（ADR 0050 决策 1）：同一组注册输入推出的 targets 与 Midscene 侧逐字节一致（固定写出顺序）；
    非法输入两侧都在注册期失败、消息含同一片段。"""
    fx = _handles_fixture()
    for c in fx["valid"]:
        d.clear()
        d.deterministic("p", _to_handlers(c["handlers"]), description="d", example="Given e")
        assert d.list_registry()[0]["targets"] == c["targets"], c["name"]
    for c in fx["invalid"]:
        d.clear()
        with pytest.raises(ValueError) as ei:
            d.deterministic("p", _to_handlers(c["handlers"]), description="d", example="Given e")
        assert c["error_contains"] in str(ei.value), (c["name"], str(ei.value))
        assert d.list_registry() == [], c["name"]


def test_decorator_form_is_playwright_only_and_select_handler_by_target():
    """装饰器写法保持有效：targets 恰为 desktop/web，select_handler(desktop, web) 返回它本身，设备目标上取不到（ADR 0050 决策 1；0049 决策 2）。"""
    @d.deterministic(r"单函数", description="d", example="Given e")
    def fn(ctx):
        pass

    assert d.list_registry()[0]["targets"] == [{"device": "desktop", "ui_kinds": ["web"]}]
    hit = d.match("单函数")
    assert d.select_handler(hit, "desktop", "web") == ("playwright", fn)
    assert d.select_handler(hit, "android", "web") is None


def test_no_fallthrough_hit_is_target_independent_and_select_returns_none():
    """不顺延红线（ADR 0050 决策 1；0049 决策 3、9）：只写 webdriver 的 A 与写 playwright 的 B 同时命中仍是冲突；只命中 A 时桌面上取不到
    句柄返回 None、不回落到 B；match_batch 形态不变（无 targets 字段）。本引擎没有设备路径，这类 step 永远走 AI、靠 targets 自述让人看见。"""
    wd = lambda ctx, **groups: None
    d.deterministic(r"地址(?P<a>.+)", {"webdriver": {"ui_kinds": ["app"], "devices": ["android"], "handler": wd}}, description="d", example="Given e")
    d.deterministic(r"(?P<b>地址.+)", lambda ctx, **groups: None, description="d", example="Given e")
    with pytest.raises(d.DeterministicConflict):
        d.match("地址匹配 x")
    d.clear()
    d.deterministic(r"地址(?P<a>.+)", {"webdriver": {"ui_kinds": ["app"], "devices": ["android"], "handler": wd}}, description="d", example="Given e")
    d.deterministic(r"别的(?P<b>.+)", lambda ctx, **groups: None, description="d", example="Given e")
    hit = d.match("地址匹配 x")
    assert hit is not None and hit.groups == {"a": "匹配 x"}
    assert d.select_handler(hit, "desktop", "web") is None
    assert d.select_handler(hit, "android", "web") is None  # 条目只覆盖 android/app
    assert d.select_handler(hit, "android", "app") == ("webdriver", wd, ())
    assert d.match_batch([{"keyword": "When", "text": "地址匹配 x"}]) == [{"pattern": r"地址(?P<a>.+)", "description": "d"}]
