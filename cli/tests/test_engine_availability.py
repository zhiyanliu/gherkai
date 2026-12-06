"""「一个引擎可用」的判断（ADR 0037 决策 7「各入口比什么」的 doctor 一段本机一条）与用它的三个入口：doctor 的 engines / steps 两组、
list-engines（ADR 0041 决策三、四），以及 run 的执行前预检。

worker 由按状态给出输出的假 worker 子进程充当，定位链与能力自述的契约核对照真的走（conftest 的自述替身在这里换回真实现），只把定位链
第 2 至 4 级摆成没有命中：两个引擎的状态都由第 1 级的显式覆写选定，没有覆写的即四级全 miss。每个状态下 doctor、list-engines 与 run 在
同一进程里先后执行，比对它们对同一个引擎得出的结论。停下的几个入口（run、本机 submit、plan、list-deterministic）在各状态下照各自既定的
写法结束，由同一批假 worker 另行核对。
"""
from __future__ import annotations

import errno
import json
import os
import platform
import re
import shlex
import sys
from collections.abc import Callable
from pathlib import Path
from shutil import which as _which  # 导入时取到的真实现：worker_env 把 shutil.which 换成一律找不到

import pytest

from gherkai_cli import __main__ as m
from gherkai_core.model import JobResult, Status
from gherkai_core.schedule import Execution
from gherkai_core.wire import WORKER_PROTOCOL_VERSION
from gherkai_runtime import compose

from _doctor_rows import doc as _doc, human as _human
from _exits import Exit, Spawn, Table, Tree, WorkerExit, cli_exit, json_doc, json_lines, parse_output, process_exit, spawns, written_so_far
from _inline_children import background_entry, inline_children  # noqa: F401 —— 夹具：本机 submit 启动的后台推进进程在线程里执行

# 收集期取到的真实现：conftest 的 autouse 替身在用例运行时才装上
_REAL_QUERY_CAPABILITIES = compose.query_capabilities
_REAL_CHECK_ENGINE = compose.check_engine

# 假 worker：argv = <模式> <引擎> <旗标>。steps_broken 只在带着 steps 目录时以非零退出（使用方 step 加载失败），先于一切输出，
# 与真 worker 先加载 steps 目录一致；自述里的确定性 step 条数是内建一条，带 steps 目录时另加一条，extra_step 模式再多报一条。CAPS_TEXTS
# 里的几种原样输出一段短自述：caps_long_integer 有超出可读范围的整数，另两种合约定、只有一个数字按双精度读成无穷（caps_infinite_grace 是
# min_grace_s，caps_infinite_in_a_step 是唯一一条确定性 step 里不认识的键）；caps_astral_pattern 的自述合约定，唯一一条确定性 step 的模式
# 用代理项区间匹配一个基本平面之外的字符（不带 u 标志的 JS 正则的写法），匹配查询对每条 step 都答命中这一条；entry_ 开头的几种模式让唯一
# 一条确定性 step 缺 pattern、pattern 或 description 是数字（ENTRIES），其余合约定；match_ 开头的几种模式自述合约定，匹配查询的回答换成
# MATCH_ANSWERS 里的那一份，match_rejects 像真 worker 拒绝匹配查询的输入那样向 stderr 写一句（以换行结尾）、以 2 退出
_FAKE_WORKER = r'''
import json, os, sys
mode, engine, flag = sys.argv[1], sys.argv[2], sys.argv[-1]
steps = os.environ.get("GHERKAI_STEPS_DIR")
ASTRAL = {"pattern": "^输入表情 (?<e>[\ud800-\udbff][\udc00-\udfff])$", "description": "输入一个表情", "example": "When 输入表情 x"}
TARGETS = '"targets": [{"device": "desktop", "ui_kinds": ["web"]}]'
CAPS_TEXTS = {
    "caps_long_integer": '{"schema_version": %(protocol)d, "engine": "' + engine + '", "min_grace_s": ' + "1" * 4301 + "}",
    "caps_infinite_grace": '{"schema_version": %(protocol)d, "engine": "' + engine + '", "min_grace_s": 1e400, ' + TARGETS
                           + ', "deterministic_steps": [], "model_id": "m"}',
    "caps_infinite_in_a_step": '{"schema_version": %(protocol)d, "engine": "' + engine + '", "min_grace_s": 31, ' + TARGETS
                               + ', "deterministic_steps": [{"pattern": "^x$", "weight": 1e400}], "model_id": "m"}',
}
ENTRIES = {"entry_no_pattern": {"description": "d", "example": "Given x"},
           "entry_numeric_pattern": {"pattern": 5, "description": "d", "example": "Given x"},
           "entry_numeric_description": {"pattern": "^x$", "description": 5, "example": "Given x"}}
if flag == "--capabilities":
    if mode in CAPS_TEXTS:
        print(CAPS_TEXTS[mode])
        sys.exit(0)
    if mode == "steps_broken" and steps:
        sys.stderr.write("SyntaxError: steps/broken.py 加载失败\n")
        sys.exit(1)
    if mode == "nonzero":
        sys.stderr.write("unrecognized arguments: --capabilities\n")
        sys.exit(3)
    if mode == "notjson":
        print("hello, not json")
        sys.exit(0)
    if mode == "nonobject":
        print("[]")
        sys.exit(0)
    caps = {"schema_version": %(protocol)d, "engine": engine, "min_grace_s": 31,
            "targets": [{"device": "desktop", "ui_kinds": ["web"]}],
            "deterministic_steps": [{"pattern": "^x$", "description": "d", "example": "Given x"}]
                                   * ((2 if steps else 1) + (1 if mode == "extra_step" else 0)),
            "model_id": "model-" + engine, "session_warmup": True}
    if mode == "noschema":
        del caps["schema_version"]
    elif mode == "strschema":
        caps["schema_version"] = str(caps["schema_version"])
    elif mode == "mismatch":
        caps["schema_version"] = 1
    elif mode == "badkeys":
        del caps["targets"]
    elif mode == "wrongengine":
        caps["engine"] = "midscene" if engine == "novaact" else "novaact"
    elif mode == "caps_astral_pattern":
        caps["deterministic_steps"] = [ASTRAL]
    elif mode in ENTRIES:
        caps["deterministic_steps"] = [ENTRIES[mode]]
    print(json.dumps(caps))
    sys.exit(0)
if flag == "--match-steps":
    items = json.load(sys.stdin)
    if mode == "match_rejects":
        sys.stderr.write("worker: 匹配查询的输入不合这个 worker 的 worker 协议版本 %(protocol)d 的形态，没有回答。\n")
        sys.exit(2)
    MATCH_ANSWERS = {"match_lone_surrogate": json.dumps([{"pattern": "^x$", "description": "\udc00 结尾"} for _ in items]),
                     "match_overflowing_number": "[1e400]", "match_long_integer": "[" + "1" * 4301 + "]",
                     "caps_astral_pattern": json.dumps([{"pattern": ASTRAL["pattern"], "description": ASTRAL["description"]}
                                                        for _ in items]),
                     "match_object": "{}", "match_too_few": "[]", "match_string_item": json.dumps(["x" for _ in items]),
                     "match_pattern_list": json.dumps([{"pattern": ["p"], "description": "d"} for _ in items]),
                     "match_keywords_string": json.dumps([{"keyword_mismatch": "p", "keywords": "Given"} for _ in items]),
                     "match_unknown_shape": json.dumps([{"x": 1} for _ in items]),
                     "match_conflict_and_pattern_list": json.dumps([{"conflict": ["a", "b"], "pattern": ["p"]} for _ in items]),
                     "match_hit_with_extra_keys": json.dumps([{"pattern": "^x$", "description": "d", "requires": 1,
                                                               "a_key_this_cli_does_not_know": [1]} for _ in items])}
    print(MATCH_ANSWERS.get(mode, json.dumps([None for _ in items])))
    sys.exit(0)
sys.exit(1)
''' % {"protocol": WORKER_PROTOCOL_VERSION}

# 各状态的不可用原因里要出现的事实（哪个值、什么原因；引擎名另行断言）。起不来时带操作系统给的错误（拉起命令指向的文件没有执行权限）
# 与成因提示，那个文件的路径另行断言
_REASON_FACTS = {
    "unstartable": ("起不来", os.strerror(errno.EACCES), "该命令不可执行或工作目录不可用？"),
    "nonzero": ("退出码 3", "unrecognized arguments: --capabilities", "以 worker 自己的报错为准"),
    "notjson": ("输出非 JSON", "hello, not json"),
    "nonobject": ("能力自述输出不是 JSON 对象", "读不出它的 worker 协议版本"),
    "noschema": ("schema_version 缺席", "读不出它的 worker 协议版本"),
    "strschema": ("schema_version 不是整数", "读不出它的 worker 协议版本"),
    "mismatch": ("报出的 worker 协议版本是 1", f"是 {WORKER_PROTOCOL_VERSION}"),
    "badkeys": (f"不合 worker 协议版本 {WORKER_PROTOCOL_VERSION} 的约定", "缺 targets"),
    "wrongengine": ("回答的却自称",),
    "timeout_bad": ("NOVA_ACT_TIMEOUT_S", "'abc'"),
    "steps_broken": ("退出码 1", "steps/broken.py 加载失败"),
}


def _override_unparsable(engine: str) -> str:
    """显式覆写的拉起命令是 'unterminated（引号不配对，`worker_env` 的 override 状态）时定位链给的指引：值按 Python 的 repr 引出。照现文
    手写。"""
    return (f"env GHERKAI_WORKER_{engine.upper()}_CMD 的值无法解析（引号没有配对，或末尾的反斜杠后面没有字符）：\"'unterminated\"——"
            "修正它的写法，或 unset 它改用已安装的 worker")


# 假 worker 以非零退出时写到 stderr 的报错（各以一个换行结尾）
_FAKE_WORKER_ERRORS = {"nonzero": "unrecognized arguments: --capabilities", "steps_broken": "SyntaxError: steps/broken.py 加载失败"}

@pytest.fixture
def worker_env(tmp_path, monkeypatch):
    """定位链只剩第 1 级（显式覆写）能命中；返回按状态摆好一个引擎的函数。"""
    script = tmp_path / "fake_worker.py"
    script.write_text(_FAKE_WORKER, encoding="utf-8")
    monkeypatch.setattr(compose, "query_capabilities", _REAL_QUERY_CAPABILITIES)
    monkeypatch.setattr(compose, "_find_worker_spec", lambda module: False)
    monkeypatch.setattr(compose.shutil, "which", lambda name: None)
    monkeypatch.setattr(compose, "_nova_act_timeout_cached", None)  # 每个用例按自己的环境变量重新读
    monkeypatch.setattr(m, "_installed_version", lambda: "1.5.0")
    for engine in ("NOVAACT", "MIDSCENE"):
        monkeypatch.delenv(f"GHERKAI_WORKER_{engine}_CMD", raising=False)
        monkeypatch.delenv(f"GHERKAI_WORKER_{engine}_CWD", raising=False)
    monkeypatch.delenv("NOVA_ACT_TIMEOUT_S", raising=False)
    monkeypatch.delenv("GHERKAI_STEPS_DIR", raising=False)
    monkeypatch.setattr(m._deploy, "provider_entry_points", lambda: [])
    monkeypatch.setattr(m._deploy, "resolve_provider", lambda name, *, accepts_provider_option: (None, None, "没有部署 provider"))

    def place(engine: str, mode: str) -> None:
        key = f"GHERKAI_WORKER_{engine.upper()}_CMD"
        if mode == "missing":
            return
        if mode == "override":
            monkeypatch.setenv(key, "'unterminated")
        elif mode == "unstartable":
            target = tmp_path / f"notexec-{engine}"
            target.write_text("not a program", encoding="utf-8")
            target.chmod(0o644)
            monkeypatch.setenv(key, shlex.quote(str(target)))
        else:
            if mode == "timeout_bad":
                monkeypatch.setenv("NOVA_ACT_TIMEOUT_S", "abc")
            worker_mode = "ok" if mode in ("available", "timeout_bad") else mode
            monkeypatch.setenv(key, f"{shlex.quote(sys.executable)} {shlex.quote(str(script))} {worker_mode} {engine}")

    return place


def _expected(mode: str, steps: str) -> str:
    """一个引擎按 ADR 应得的结果：not_found / unchecked / available / unavailable（定位在先）。"""
    if mode in ("missing", "override"):
        return "not_found"
    if steps == "bad":
        return "unchecked"
    if mode == "available" or (mode == "steps_broken" and steps == "none"):
        return "available"
    return "unavailable"


_STATES = ["missing", "override", "unstartable", "nonzero", "notjson", "nonobject", "noschema", "strschema", "mismatch", "badkeys",
           "wrongengine", "steps_broken", "available"]
_CASES = (
    # 每类状态各在一个引擎上出现一次，另一个引擎没有装
    [(state, "missing", "none") for state in _STATES + ["timeout_bad"]]
    + [("missing", state, "none") for state in _STATES]
    # 两个引擎都定位到时，一个不可用而另一个可用：聚合项通过、退出码 0，尾行点名不可用的那个
    + [("mismatch", "available", "none"), ("available", "nonzero", "none"),
       ("override", "available", "none"), ("badkeys", "notjson", "none")]
    # 有 steps 目录：使用方 step 加载失败让这个引擎不可用，不单独成为必修项失败
    + [("steps_broken", "available", "ok"), ("available", "steps_broken", "ok"),
       ("steps_broken", "steps_broken", "ok"), ("available", "available", "ok"),
       ("mismatch", "missing", "ok")]
    # steps 目录有误：不问自述，定位到的引擎与聚合项记未查；没有定位到的照常判出
    + [("available", "missing", "bad"), ("mismatch", "override", "bad"), ("missing", "missing", "bad")]
)
# 查云端的 doctor 不列 engines 与 steps 两组（ADR 0041 决策四「查哪一边由参数定」），这两组的各状态只在查本机时出现；查云端的
# 各格在 test_doctor_sides.py


@pytest.mark.parametrize("nova, mid, steps", _CASES)
def test_doctor_list_engines_and_run_preflight_agree_on_every_engine_state(nova, mid, steps, tmp_path, monkeypatch, capsys,
                                                                            worker_env):
    worker_env("novaact", nova)
    worker_env("midscene", mid)
    monkeypatch.chdir(tmp_path)  # 当前目录下没有 steps/：「没有 steps 目录」的情形由此成立
    steps_args = []
    if steps == "ok":
        (tmp_path / "proj-steps").mkdir()
        steps_args = ["--steps-dir", str(tmp_path / "proj-steps")]
    elif steps == "bad":
        steps_args = ["--steps-dir", str(tmp_path / "nope")]
    modes = {"novaact": nova, "midscene": mid}
    expected = {e: _expected(mode, steps) for e, mode in modes.items()}
    # 在问能力自述的调用边界上记录每一次询问：定位到的引擎各问一次、带着这次解析到的 steps 目录；没有定位到的不问；steps 目录有误时都不问
    asked: list[tuple[str, object]] = []
    real_query = compose.query_capabilities

    def recording_query(engine, **kw):
        asked.append((engine, kw.get("steps_dir")))
        return real_query(engine, **kw)

    monkeypatch.setattr(compose, "query_capabilities", recording_query)
    resolved_steps = str((tmp_path / "proj-steps").resolve()) if steps == "ok" else None
    want_asked = [] if steps == "bad" else sorted((e, resolved_steps) for e, want in expected.items() if want != "not_found")

    # ---- doctor --json ----
    rc = m.main(["doctor", "--json", *steps_args])
    doctor_json = capsys.readouterr()
    doc = json.loads(doctor_json.out)
    # 不为区分「没有定位到」与「定位到而不可用」加键（要区分的调用方读 list-engines --json）：顶层只有这两个键，每一行（引擎行、
    # engines.any 与其余各行，三种结果都一样）只带契约页写的六个公共键
    assert set(doc) == {"ok", "checks"}
    assert [c for c in doc["checks"] if set(c) != {"section", "name", "ok", "required", "skipped", "detail"}] == []
    by = {(c["section"], c["name"]): c for c in doc["checks"]}
    assert sorted(asked) == want_asked
    asked.clear()
    # ---- list-engines --json ----
    le_rc, le_out, le_err = cli_exit(["list-engines", "--json", *steps_args])
    assert sorted(asked) == want_asked

    if steps == "bad":
        # list-engines 在入口以退出码 2 结束：不出文档，标准错误是点名传入的完整路径的一句说明
        assert (le_rc, le_out, le_err) == (2, "", f"--steps-dir='{tmp_path / 'nope'}' {_STEPS_DIR_NOT_A_DIRECTORY}\n")
        le = None
    else:
        assert le_rc == 0
        le = {r["engine"]: r for r in json.loads(le_out)}
        assert set(le) == {"novaact", "midscene"}
    # 原因只陈述事实：停下的入口另说的「没有用它执行。」与固定话不出现在 doctor 与 list-engines 的整份输出里（不只是原因那一个字段）
    for text in (doctor_json.out + doctor_json.err, le_out + le_err):
        assert "没有用它执行" not in text and "数据版本相同的两方才能一起使用" not in text

    for engine, want in expected.items():
        row = by[("engines", engine)]
        state = (row["ok"], row["required"], row["skipped"])
        if want == "not_found":
            # 两个出口的指引各与照现文手写的整句相等：四级全 miss 是安装的命令与显式指向的办法，覆写解析不了是修正或取消它
            hint = _NOT_FOUND_HINTS[engine] if modes[engine] == "missing" else _override_unparsable(engine)
            assert (state, row["detail"]) == ((False, False, False), hint), engine
            if le is not None:
                r = le[engine]
                assert (r["available"], r["cmd"], r["cwd"], r["source"], r["hint"], r["reason"]) == (
                    False, None, None, None, hint, None), engine
            continue
        located = row["detail"].split("；", 1)[0]
        assert located.startswith(sys.executable if modes[engine] != "unstartable" else str(tmp_path / f"notexec-{engine}")), engine
        assert located.endswith(f"（env GHERKAI_WORKER_{engine.upper()}_CMD）"), engine
        if want == "unchecked":
            assert state == (True, False, True), engine
            assert row["detail"] == f"{located}；未查：steps 目录有误（见 steps.dir 一行），没有问能力自述", engine
        elif want == "available":
            assert state == (True, False, False) and row["detail"] == located, engine
            r = le[engine]
            assert (r["available"], r["hint"], r["reason"]) == (True, None, None), engine
            assert (r["cwd"], r["source"]) == (None, f"env GHERKAI_WORKER_{engine.upper()}_CMD") and r["cmd"][0] == sys.executable
        else:
            assert state == (False, False, False), engine
            r = le[engine]
            assert (r["available"], r["hint"]) == (False, None), engine
            assert r["cmd"] is not None and r["source"] == f"env GHERKAI_WORKER_{engine.upper()}_CMD", engine
            reason = r["reason"]
            # doctor 的引擎行在定位结果之后写的是同一句
            assert row["detail"] == f"{located}；{reason}", engine
            assert f"引擎 {engine} " in reason or modes[engine] == "timeout_bad", engine
            for fact in _REASON_FACTS[modes[engine]]:
                assert fact in reason, (engine, fact)
            if modes[engine] == "unstartable":
                # 开头点明是这个引擎的 worker 起不来；操作系统给的错误点名那个不可执行的文件
                assert reason.startswith(f"引擎 {engine} 的 worker 起不来"), engine
                assert str(tmp_path / f"notexec-{engine}") in reason, engine
            if modes[engine] in _FAKE_WORKER_ERRORS:
                # 以非零退出时，原因整句是退出码与 worker 的报错（以换行结尾）去掉末尾的换行，紧接两种常见成因，是一行
                code = {"nonzero": 3, "steps_broken": 1}[modes[engine]]
                assert reason == f"引擎 {engine} 的能力自述失败（退出码 {code}）：{_FAKE_WORKER_ERRORS[modes[engine]]}{_CAUSES_LINE}", engine
        # 模型、目标与加载三行只对可用的引擎出，都是可选的展示项
        for name in (("engines", f"model.{engine}"), ("engines", f"targets.{engine}"), ("steps", f"load.{engine}")):
            if want == "available":
                assert (by[name]["ok"], by[name]["required"], by[name]["skipped"]) == (True, False, False), name
            else:
                assert name not in by, name
        if want == "available":
            assert by[("engines", f"model.{engine}")]["detail"] == f"模型 model-{engine}（本机 worker 自报）"
            assert by[("steps", f"load.{engine}")]["detail"] == (
                "2 条确定性 step（含内建）" if steps == "ok" else "1 条确定性 step（含内建）；无 steps/ 目录，仅内建")

    # 聚合项由引擎行推出，恒必修
    any_row = by[("engines", "any")]
    wants = set(expected.values())
    if "available" in wants:
        assert (any_row["ok"], any_row["required"], any_row["skipped"]) == (True, True, False)
    elif "unchecked" in wants:
        assert (any_row["ok"], any_row["required"], any_row["skipped"]) == (True, False, True)
    else:
        assert (any_row["ok"], any_row["required"], any_row["skipped"]) == (False, True, False)
        # 指向两个引擎行；被拒绝的只说本机执行（云端后端的 submit 不查本机 worker）；末尾那一句指向查云端的 doctor
        assert any_row["detail"] == ("两个引擎都不可用（见上两行），用到它们的 run 与本机后端的 submit 在执行之前同样会被拒绝："
                                     "本机后端一个 job 也起不来；只用云端后端时，用 gherkai doctor --backend cloud --prefix <前缀> "
                                     "--region us-east-1 查云端")
    steps_row = by[("steps", "dir")]
    assert (steps_row["ok"], steps_row["required"]) == ((False, True) if steps == "bad" else (True, False))
    want_rc = 2 if steps == "bad" or "available" not in wants else 0
    assert rc == want_rc

    # ---- 人读形态：检查表之后的各句与整个标准错误。以退出码 0 结束时，检查表与总评一行之间点名定位到却不可用的与显式覆写解析不了的
    # 引擎；_NAMING_HUMAN_STATES 里的几个状态另由 test_local_doctor_names_unusable_engines_after_the_table_only_in_a_passing_human_check
    # 比对整份标准输出，这里不重复 ----
    if (nova, mid, steps) not in _NAMING_HUMAN_STATES:
        human = cli_exit(["doctor", *steps_args])
        assert "没有用它执行" not in human.out + human.err and "数据版本相同的两方才能一起使用" not in human.out + human.err
        named = [e for e in ("midscene", "novaact") if expected[e] == "unavailable" or modes[e] == "override"]
        tail = []
        if want_rc == 0 and named:
            # 点名的引擎、指向的引擎行，以及被拒绝的只是本机执行（云端的 submit 不查本机 worker）
            tail += ["", f"不可用的引擎：{'、'.join(named)}（原因见 {'、'.join(f'engines.{e}' for e in named)} 一行），"
                         f"用到{'它' if len(named) == 1 else '它们'}的 run 与本机后端的 submit 会在执行之前被拒绝"]
        if want_rc == 0:
            tail += ["", "自检通过"]
        elif "unchecked" in wants:
            tail += ["", "自检有失败项（✗ 为必修；- 为可选能力缺失；· 为未查，原因见说明列）"]
        else:
            tail += ["", "自检有失败项（✗ 为必修；- 为可选能力缺失）"]
        parsed = parse_output(human.out)
        assert (human.code, [type(item) for item in parsed[:1]], parsed[1:], human.err) == (want_rc, [Table], tail, "")

    # ---- run 的执行前预检：doctor 判为可用的引擎不在这一步被拒，判为不可用的同样被拒 ----
    scheduled: list[str] = []

    def fake_schedule(run_meta, engines, sink, opts=None, on_job_complete=None, on_event=None):
        scheduled.extend(j.engine for j in run_meta.jobs)
        return Execution(run_meta=run_meta, results=tuple(JobResult(job=j, status=Status.PASSED) for j in run_meta.jobs),
                         stopped_by=None, duration_ms=0.0)

    monkeypatch.setattr(m, "schedule", fake_schedule)
    for engine in ("novaact", "midscene"):
        feat = tmp_path / f"{engine}.feature"
        feat.write_text(f'@engine:{engine}\nFeature: f\n  Scenario: s\n    When "做点啥"\n', encoding="utf-8")
        run_rc = m.main(["run", str(feat), "--no-report", *steps_args])
        capsys.readouterr()
        if steps == "bad":
            assert run_rc == 2 and engine not in scheduled  # 在解析 steps 目录时就结束，没有走到执行前预检
        elif expected[engine] == "available":
            assert run_rc == 0 and engine in scheduled, engine
        else:
            assert run_rc == 2 and engine not in scheduled, engine


def _midscene_not_listed() -> dict:
    """midscene 没有装时 list-engines --json 里它的那一项。"""
    return {"engine": "midscene", "available": False, "cmd": None, "cwd": None, "source": None, "hint": _NOT_FOUND_HINTS["midscene"],
            "reason": None}


def _novaact_doctor(located: str, reason: str | None) -> dict:
    """midscene 没有装、novaact 经显式覆写定位到正常的假 worker 时 doctor --json 的整份文档。located 是引擎行里定位结果的那一句；reason 为
    None 即可用，带它的模型、目标与加载三行，聚合项通过；否则引擎行是定位结果接「；」接 reason，聚合项必修失败。"""
    midscene = ("-", "engines.midscene", False, _NOT_FOUND_HINTS["midscene"])
    if reason is None:
        return _doc([*_DOCTOR_LEADING_ROWS, midscene, ("✓", "engines.novaact", False, located), _ANY_ENGINE_USABLE_ROW,
                     ("✓", "engines.model.novaact", False, "模型 model-novaact（本机 worker 自报）"),
                     ("✓", "engines.targets.novaact", False, "支持的测试目标：桌面网页（本机 worker 自报）"), _NO_STEPS_DIR_ROW,
                     ("✓", "steps.load.novaact", False, "1 条确定性 step（含内建）；无 steps/ 目录，仅内建"), _REGION_ROW], True)
    return _doc([*_DOCTOR_LEADING_ROWS, midscene, ("-", "engines.novaact", False, f"{located}；{reason}"), _NO_ENGINE_USABLE_ROW,
                 _NO_STEPS_DIR_ROW, _REGION_ROW], False)


# list-engines 人读形态的说明行与表头
_LISTING_HEAD = "本机各引擎能否使用（找到 worker 之后各问一次能力自述）："
_LISTING_COLUMNS = ["引擎", "状态", "拉起命令", "来源", "说明"]


@pytest.mark.parametrize("command", ["list-engines --json", "list-engines", "doctor --json"],
                         ids=["list-engines-json", "list-engines", "doctor-json"])
@pytest.mark.parametrize("wd_exists", [True, False], ids=["available", "wd-missing-so-unstartable"])
def test_working_directory_from_the_locator_is_reported_by_both_entries_whether_or_not_the_engine_is_available(
        wd_exists, command, tmp_path, monkeypatch, worker_env):
    """GHERKAI_WORKER_NOVAACT_CMD 是正常的假 worker 的拉起命令 L，GHERKAI_WORKER_NOVAACT_CWD 是一个存在的目录 W，或一个不存在的目录 W；
    midscene 没有装。定位链给了工作目录时，list-engines --json 的 novaact 一项 cwd 是 W，与可用与否无关；doctor --json 的引擎行与
    list-engines 人读表的拉起命令格在拉起命令之后写出 W（ADR 0041 决策三、四：两处给同一组事实）。W 不存在时 worker 起不来，即不可用：
    原因是起不来的那一句，括号里是操作系统给的原文，工作目录照样给出（它正是要查的那个配置），doctor 以 2 结束（唯一定位到的引擎不可用）。
    三个出口都整份比对，期望照现文手写；起的子进程整份是以 --capabilities 拉起 L 一次（W 不存在时这一次拉起失败）。"""
    worker_env("novaact", "available")
    worker_env("midscene", "missing")
    wd = tmp_path / ("wd" if wd_exists else "no-such-wd")
    if wd_exists:
        wd.mkdir()
    monkeypatch.setenv("GHERKAI_WORKER_NOVAACT_CWD", str(wd))
    monkeypatch.chdir(tmp_path)
    launch = _novaact_launch(tmp_path, "available")
    reason = None if wd_exists else (f"引擎 novaact 的 worker 起不来（[Errno 2] No such file or directory: '{wd}'）——用的是"
                                     "「env GHERKAI_WORKER_NOVAACT_CMD」，该命令不可执行或工作目录不可用？")
    want = {
        "list-engines --json": (0, [_midscene_not_listed(), {
            "engine": "novaact", "available": wd_exists, "cmd": launch, "cwd": str(wd), "source": "env GHERKAI_WORKER_NOVAACT_CMD",
            "hint": None, "reason": reason}], ""),
        "list-engines": (0, [_LISTING_HEAD, Table(_LISTING_COLUMNS, [
            ["midscene", "未定位到", "-", "-", _NOT_FOUND_HINTS["midscene"]],
            ["novaact", "可用" if wd_exists else "不可用", f"{' '.join(launch)}（工作目录 {wd}）", "env GHERKAI_WORKER_NOVAACT_CMD",
             "-" if wd_exists else reason]])], ""),
        "doctor --json": (0 if wd_exists else 2,
                          _novaact_doctor(f"{' '.join(launch)}（env GHERKAI_WORKER_NOVAACT_CMD；工作目录 {wd}）", reason), ""),
    }[command]
    with spawns() as spawned:
        got = cli_exit(command.split())
        shown = parse_output(got.out) if command == "list-engines" else json_doc(got.out)
        assert ((got.code, shown, got.err), _launched(spawned)) == (want, [(launch + ["--capabilities"], None)])


def test_every_entry_judges_engines_through_the_one_check(tmp_path, monkeypatch, worker_env):
    """doctor 的引擎行、list-engines、run 与本机 submit 的执行前预检都经 `compose.check_engine` 判引擎可用与否，带的是同一个 steps 目录
    （调用边界上记录每一次询问）；plan 与 list-deterministic 不经它（它们按自己既定的先后转述同一道契约核对）。"""
    worker_env("novaact", "mismatch")
    worker_env("midscene", "available")
    steps = tmp_path / "steps"
    steps.mkdir()
    monkeypatch.chdir(tmp_path)
    calls: list[tuple[str, str, object]] = []
    entry = {"name": None}

    def spy(engine, *, cli_version, steps_dir):
        calls.append((entry["name"], engine, steps_dir))
        return _REAL_CHECK_ENGINE(engine, cli_version=cli_version, steps_dir=steps_dir)

    monkeypatch.setattr(compose, "check_engine", spy)
    with spawns(refuse=_no_background_process):
        feat = tmp_path / "n.feature"
        feat.write_text('Feature: f\n  Scenario: s\n    When "做点啥"\n', encoding="utf-8")
        got = {}
        for name, argv in (("doctor", ["doctor", "--json"]), ("list-engines", ["list-engines", "--json"]),
                           ("run", ["run", str(feat), "--no-report"]), ("submit", ["submit", str(feat), "--report-dir", str(tmp_path / "r")]),
                           ("plan", ["plan", str(feat)]), ("list-deterministic", ["list-deterministic"])):
            entry["name"] = name
            e = cli_exit(argv)
            # doctor 与 list-engines 只比退出码与标准错误：这条用例核的是它们经同一处判断，机读文档的内容不在这里比
            got[name] = (e.code, e.err) if name in ("doctor", "list-engines") else e
        # 停下的四个入口照各自既定的写法：协议版本不同的整句（带「没有用它执行。」与固定话）原样输出，run 与 submit 之前是 plan 的进度行
        sentence = (f"引擎 novaact 的 worker（{sys.executable} {tmp_path / 'fake_worker.py'} mismatch novaact）报出的 worker 协议版本是 1，"
                    "本机 gherkai 1.5.0 是 2，没有用它执行。数据版本相同的两方才能一起使用。\n")
        progress = "plan: 1 job(s)  (default_engine=novaact)\n"
        assert got == {"doctor": (0, ""), "list-engines": (0, ""),
                       "run": Exit(2, "", f"{progress}  - scope='{feat}:2' engine=novaact target=desktop/web scenarios=1\n{sentence}"),
                       "submit": Exit(2, "", f"{progress}{sentence}"), "plan": Exit(2, "", sentence), "list-deterministic": Exit(2, "", sentence)}
        resolved = str(steps.resolve())
        assert sorted(calls) == sorted([("doctor", "midscene", resolved), ("doctor", "novaact", resolved),
                                        ("list-engines", "midscene", resolved), ("list-engines", "novaact", resolved),
                                        ("run", "novaact", resolved), ("submit", "novaact", resolved)])


def test_override_that_cannot_be_parsed_and_bad_timeout_keep_each_entry_order(tmp_path, monkeypatch, worker_env):
    """feature 只用 novaact、midscene 正常，Nova 的显式拉起命令是 'unterminated（引号不配对）、同时 NOVA_ACT_TIMEOUT_S 是 abc：run 与本机
    submit 先报定位失败、不提超时配置，plan 与 list-deterministic 先报超时配置不合法（plan 对定位不到降级，先定位会让它降级之后以 0 结束），
    四者都以退出码 2 结束、标准输出为空，标准错误整份比对，一个子进程也没有起（midscene 没有被问）；list-engines 按定位在先记没有定位到，
    指引点名这个环境变量，并给出两条出路：修正它的写法，或取消它改用已安装的 worker。四个入口是 `_STOPPING_ENTRIES`（当前目录下的
    n.feature 以相对路径给出）。"""
    worker_env("novaact", "override")
    worker_env("midscene", "available")
    monkeypatch.setenv("NOVA_ACT_TIMEOUT_S", "abc")
    monkeypatch.chdir(tmp_path)
    (tmp_path / "n.feature").write_text('@engine:novaact\nFeature: f\n  Scenario: s\n    When "做点啥"\n', encoding="utf-8")
    override = ("env GHERKAI_WORKER_NOVAACT_CMD 的值无法解析（引号没有配对，或末尾的反斜杠后面没有字符）：\"'unterminated\"——修正它的写法，"
                "或 unset 它改用已安装的 worker")
    timeout = "环境变量 NOVA_ACT_TIMEOUT_S 须是正整数秒（单个 AI 操作的时间上界），当前值：'abc'。改成整数秒（如 120），或删掉它使用默认值 120。"
    with spawns(refuse=_no_background_process) as spawned:
        got = {name: cli_exit(argv) for name, argv in _STOPPING_ENTRIES.items()}
        assert (got, _launched(spawned)) == ({
            "run": Exit(2, "", f"{_RUN_PROGRESS}引擎运行时缺失，拒绝运行：{override}\n"),
            "submit": Exit(2, "", f"{_SUBMIT_PROGRESS}引擎运行时缺失，拒绝运行：{override}\n"),
            "plan": Exit(2, "", f"引擎 novaact 的 worker 自述失败，plan 拒绝出结果：{timeout}\n"),
            "list-deterministic": Exit(2, "", f"list-deterministic 失败：{timeout}\n"),
        }, [])
        got = cli_exit(["list-engines", "--json"])
        assert (got.code, json_doc(got.out), got.err) == (0, [
            _listed_engine(tmp_path, "midscene", "available"),
            {"engine": "novaact", "available": False, "cmd": None, "cwd": None, "source": None, "hint": override, "reason": None}], "")


# 停下的入口转述 worker 非零退出之后另起一行写的两种成因（ADR 0036「5.」末段）。照现文手写，期望不取自生产代码
_CAUSES_LINE = ("（以 worker 自己的报错为准；若它只报了一句解析错误、没说原因，常见成因是 steps/ 目录里的文件加载失败，"
                "或这个 worker 不认能力自述这个入口）")
# feature 文件 n.feature（一个 scope，场景在第 3 行，以相对于当前目录的路径给出）在 run 与本机 submit 停下之前输出的 plan 进度行：两者
# 都有计数行，run 另列出每个 job；plan 与 list-deterministic 不输出进度行
_RUN_PROGRESS = "plan: 1 job(s)  (default_engine=novaact)\n  - scope='n.feature:3' engine=novaact target=desktop/web scenarios=1\n"
_SUBMIT_PROGRESS = "plan: 1 job(s)  (default_engine=novaact)\n"
# 先问 novaact 能力自述的四个本机命令（feature 是当前目录下的 n.feature）：run、本机 submit、plan 与 list-deterministic
_STOPPING_ENTRIES = {"run": ["run", "n.feature", "--no-report"], "submit": ["submit", "n.feature", "--report-dir", "r"],
                     "plan": ["plan", "n.feature"], "list-deterministic": ["list-deterministic", "--engine", "novaact"]}


def _no_background_process(spawn: Spawn) -> str | None:
    """`spawns(refuse=…)` 用：执行前预检拒绝的命令不该起 submit 的后台进程，起了即拒绝、用例失败；别的进程（问 worker）照常起。"""
    return "执行前预检拒绝时不应起后台推进进程" if background_entry(spawn.args) is not None else None


def _plan_tree(step: str) -> list[Tree]:
    """n.feature（带 @engine:novaact，一个场景 s，只有一步）的 plan 人读标准输出解析出的整份内容：一棵树，step 是那一步的节点文字。"""
    return [Tree([(0, "plan（用例预检，未执行）  1 job(scope)  ·  1 scenario  ·  远程访问会话 0  ·  default_engine=novaact"),
                  (1, "job scope='n.feature:3' (name='s') engine=novaact target=desktop/web"),
                  (2, "scenario 'n.feature:3'  (1 step)"), (3, step)])]


@pytest.mark.parametrize("state", ["missing", "unstartable", "notjson", "nonzero", "steps_broken", "mismatch", "wrongengine"])
def test_stopping_entries_keep_their_own_wording_for_each_kind_of_failure(state, tmp_path, monkeypatch, worker_env):
    """feature 只用 novaact、midscene 正常时，run、本机 submit、plan 与 list-deterministic 对 novaact 的各类失败照各自既定的写法结束
    （ADR 0037 决策 7「各入口比什么」的 doctor 一段本机一条：这几个入口的输出不因 doctor 与 list-engines 用上同一处判断而改变；决策 3
    「miss 语义按调用点分叉」条）：
    - 四级全 miss：run 与 submit 写「引擎运行时缺失，拒绝运行：」接安装指引；plan 降级、以退出码 0 结束，标准错误只有匹配查询取不到的
      那一句降级警告（匹配查询也取不到时不另出目标核对降级那一句）；
    - 起不来（拉起命令指向的文件没有执行权限）、输出不是合法 JSON：run 与 submit 写「引擎 novaact 的 worker 自述失败，拒绝运行：」接那一次
      失败的消息，plan 降级、以退出码 0 结束，起不来时同样只有匹配查询取不到的那一句；
    - 以非零退出、带着 steps 目录时使用方 step 加载失败：四个入口都以退出码 2 结束（plan 带着解析到的 steps 目录问自述，在那一步就结束），
      worker 的报错去掉末尾的换行，两种常见成因那一句在消息之后另起一行；
    - 能力自述取到了而不合约定：协议版本不同（报 schema_version 1）时是点名拉起命令、两边的协议版本与本机发行版本的那一整句，带「没有用它
      执行。」与固定话；自称别的引擎（engine 是 midscene）时是路径指错的那一句，之后不接「没有用它执行。」（它的改法是改正 worker 路径）。
      四个入口都以退出码 2 结束，原样输出那一句，不加「worker 自述失败」一类前缀。
    list-deterministic 在前三类失败下都以退出码 2 结束，标准错误是「list-deterministic 失败：」接那一次失败的消息。四个命令的标准输出
    （plan 是解析出的整棵树）与标准错误都整份比对，期望照各状态的输入手写；submit 没有建出 --report-dir 指向的目录。测试进程起的子进程
    （命令行与带的 steps 目录）也整份比对：每个入口拉起 novaact 问一次能力自述（起不来时是一次失败的拉起），plan 降级时另发一次匹配查询，
    没有定位到时一个也不起；都没有以 job 模式拉起 worker，也没有起后台推进进程。"""
    worker_env("novaact", state)
    worker_env("midscene", "available")
    monkeypatch.chdir(tmp_path)
    steps_args, steps_env = [], None
    if state == "steps_broken":
        (tmp_path / "proj-steps").mkdir()
        # 带给 worker 的是解析之后的绝对路径
        steps_args, steps_env = ["--steps-dir", str(tmp_path / "proj-steps")], str((tmp_path / "proj-steps").resolve())
    (tmp_path / "n.feature").write_text('@engine:novaact\nFeature: f\n  Scenario: s\n    When "做点啥"\n', encoding="utf-8")
    with spawns(refuse=_no_background_process) as spawned:
        worker = _novaact_launch(tmp_path, state)
        asked = {"run": [], "submit": [], "plan": [], "list-deterministic": []} if state == "missing" else {
            entry: [([*worker, "--capabilities"], steps_env)] for entry in _STOPPING_ENTRIES}
        if state in ("unstartable", "notjson"):
            asked["plan"].append(([*worker, "--match-steps"], steps_env))
        failure = {
            "missing": _NOT_FOUND_HINTS["novaact"],
            "unstartable": (f"引擎 novaact 的 worker 起不来（[Errno 13] Permission denied: '{tmp_path / 'notexec-novaact'}'）——用的是"
                            "「env GHERKAI_WORKER_NOVAACT_CMD」，该命令不可执行或工作目录不可用？"),
            "notjson": "引擎 novaact 的能力自述输出非 JSON：「hello, not json」",
            "nonzero": "引擎 novaact 的能力自述失败（退出码 3）：unrecognized arguments: --capabilities",
            "steps_broken": "引擎 novaact 的能力自述失败（退出码 1）：SyntaxError: steps/broken.py 加载失败",
            "mismatch": (f"引擎 novaact 的 worker（{' '.join(worker)}）报出的 worker 协议版本是 1，本机 gherkai 1.5.0 是 2，没有用它执行。"
                         "数据版本相同的两方才能一起使用。"),
            "wrongengine": "要问的是引擎 novaact 的 worker，回答的却自称 'midscene'——这个引擎的 worker 路径指错了？（检查 GHERKAI_WORKER_*_CMD）",
        }[state]
        stopped = f"引擎运行时缺失，拒绝运行：{failure}" if state == "missing" else f"引擎 novaact 的 worker 自述失败，拒绝运行：{failure}"
        if state in ("mismatch", "wrongengine"):
            expected = {"run": (2, [], f"{_RUN_PROGRESS}{failure}\n"), "submit": (2, [], f"{_SUBMIT_PROGRESS}{failure}\n"),
                        "plan": (2, [], f"{failure}\n"), "list-deterministic": (2, [], f"{failure}\n")}
        elif state in ("nonzero", "steps_broken"):
            expected = {"run": (2, [], f"{_RUN_PROGRESS}{stopped}\n{_CAUSES_LINE}\n"),
                        "submit": (2, [], f"{_SUBMIT_PROGRESS}{stopped}\n{_CAUSES_LINE}\n"),
                        "plan": (2, [], f"引擎 novaact 的 worker 自述失败，plan 拒绝出结果：{failure}\n{_CAUSES_LINE}\n"),
                        "list-deterministic": (2, [], f"list-deterministic 失败：{failure}\n{_CAUSES_LINE}\n")}
        else:
            # 输出不是合法 JSON 时自述取不到、匹配查询照发（假 worker 逐条答 null），降级的是目标核对；另两种匹配查询同样取不到
            degraded = ("（标注降级）引擎 novaact 的能力自述取不到，命中的确定性 step 不按 scope 目标核对、一律标为确定性：" if state == "notjson"
                        else "（标注降级）引擎 novaact 的确定性命中查询失败，该引擎 step 无派发标注：")
            expected = {"run": (2, [], f"{_RUN_PROGRESS}{stopped}\n"), "submit": (2, [], f"{_SUBMIT_PROGRESS}{stopped}\n"),
                        "plan": (0, _plan_tree('[0] When "做点啥"'), f"{degraded}{failure}\n"),
                        "list-deterministic": (2, [], f"list-deterministic 失败：{failure}\n")}
        got = {}
        for name, argv in _STOPPING_ENTRIES.items():
            e = cli_exit([*argv, *steps_args])
            got[name] = (e.code, parse_output(e.out), e.err, _launched(spawned))
            spawned.clear()
        assert got == {name: (*expected[name], asked[name]) for name in _STOPPING_ENTRIES}
        assert not (tmp_path / "r").exists()


# 本机 run 的 run 标识（用例把生成它的那一步 compose.new_run_id 固定成返回这个值）
_FIXED_RUN_ID = "20261206T000000Z-0a1b2c"
# list-deterministic 的人读输出里确定性 step 表的表头，与假 worker 自述的那一条在表里的一行
_DETERMINISTIC_HEADER = ["示例", "说明", "模式", "关键字", "目标"]
_DETERMINISTIC_ROW = ["Given x", "d", "^x$", "任意", "桌面网页"]


@pytest.mark.parametrize("steps", ["none", "given"])
@pytest.mark.parametrize("entry", list(_STOPPING_ENTRIES))
def test_stopping_entries_go_ahead_when_novaact_answers_within_the_contract(entry, steps, tmp_path, monkeypatch, worker_env,
                                                                           inline_children):
    """feature 只用 novaact、midscene 正常，novaact 的能力自述合约定（协议版本 2、引擎 novaact、目标为桌面网页、一条确定性 step，带 steps
    目录时报两条相同的），匹配查询逐条答 null：四个入口照既定的写法继续执行（ADR 0037 决策 7「各入口比什么」的 doctor 一段本机一条）。两种
    给法：不给 --steps-dir 且当前目录没有 steps/，或四个入口都另给 --steps-dir（一个存在的目录）。
    - run：调度 job 的调用恰有一次，其中恰一个 job（novaact、scope 'n.feature:3'）；调用的那一刻标准输出为空，标准错误恰为两行进度与开始
      运行那一行。调度返回全部通过，run 以退出码 0 结束，之后的标准输出是结果树、标准错误没有别的行。
    - 本机 submit：起后台推进进程（_reconcile）的调用恰有一次，那一刻标准输出为空、标准错误恰为计数那一行进度。起进程随即以 OSError
      失败（`inline_children.popen_error`），submit 以退出码 2 结束，之后的标准错误只有无法启动的那一句。
    - plan：以退出码 0 结束，标准错误为空，标准输出是那棵树（那一步不带确定性标注）。
    - list-deterministic：以退出码 0 结束，标准错误为空，标准输出是一行说明与那张表（不给 steps 目录时 1 行，给了 2 行）。
    两个调用边界上记下的调用、测试进程起的子进程（命令行与带的 steps 目录）与之后的出口都整份比对：每个入口拉起 novaact 问一次能力自述，
    plan 另发一次匹配查询；run 的标识由用例固定。"""
    worker_env("novaact", "available")
    worker_env("midscene", "available")
    monkeypatch.chdir(tmp_path)  # 当前目录下没有 steps/
    steps_args, steps_env = [], None
    if steps == "given":
        (tmp_path / "proj-steps").mkdir()
        steps_args, steps_env = ["--steps-dir", str(tmp_path / "proj-steps")], str(tmp_path / "proj-steps")
    (tmp_path / "n.feature").write_text('@engine:novaact\nFeature: f\n  Scenario: s\n    When "做点啥"\n', encoding="utf-8")
    monkeypatch.setattr(compose, "new_run_id", lambda at=None: _FIXED_RUN_ID)
    calls: list[tuple] = []

    def fake_schedule(run_meta, engines, sink, opts=None, on_job_complete=None, on_event=None):
        calls.append(("schedule", [(j.engine, j.scope_id) for j in run_meta.jobs], *written_so_far()))
        return Execution(run_meta=run_meta, results=tuple(JobResult(job=j, status=Status.PASSED) for j in run_meta.jobs),
                         stopped_by=None, duration_ms=0.0)

    monkeypatch.setattr(m, "schedule", fake_schedule)
    inline_children.on_spawn = lambda argv, kwargs: calls.append(("popen", background_entry(argv), *written_so_far()))
    inline_children.popen_error = OSError("测试里不启动后台进程")
    with spawns() as spawned:
        got = cli_exit([*_STOPPING_ENTRIES[entry], *steps_args])
        worker = _capabilities_spawn(tmp_path, "novaact", "available")[:-1]
        capabilities = ([*worker, "--capabilities"], steps_env)
        rows = 1 if steps == "none" else 2
        run_started = (f"{_RUN_PROGRESS}run_id={_FIXED_RUN_ID}  开始运行：启动 worker 建立AgentCore 云端浏览器会话（将产生 AWS 费用）  "
                       "max_concurrency=4 default_job_timeout=按目标缺省 ...\n")
        expected = {
            "run": (0, ["", Tree([(0, "运行结果  总状态: passed"), (1, "总墙钟时长: 0.0s"), (1, "job 'n.feature:3': passed")])],
                    run_started, [("schedule", [("novaact", "n.feature:3")], "", run_started)], [capabilities]),
            "submit": (2, [], _SUBMIT_PROGRESS + "无法启动后台推进进程：测试里不启动后台进程。没有提交。\n",
                       [("popen", "_reconcile", "", _SUBMIT_PROGRESS)], [capabilities, (_background_args("_reconcile"), None)]),
            "plan": (0, _plan_tree('[0] When "做点啥"'), "", [], [capabilities, ([*worker, "--match-steps"], steps_env)]),
            "list-deterministic": (0, [f"引擎 novaact 的确定性 step（{rows} 条；由该引擎 worker 的注册表维护）：",
                                       Table(_DETERMINISTIC_HEADER, [_DETERMINISTIC_ROW] * rows)], "", [], [capabilities]),
        }[entry]
        assert (got.code, parse_output(got.out), got.err, calls, _launched(spawned)) == expected


# 替身 novaact worker：每次拉起先在自己所在的目录里的 calls.jsonl 记一行收到的参数。--capabilities 与 --match-steps 在同一目录里有
# <入口>.hang 时一直不作回答（睡到被结束为止）；有预先写好的回答（<入口>.stdout、<入口>.stderr 与 <入口>.code）时读完标准输入、照它
# 回答；都没有时以同一个入口转给本仓库的 Nova worker（python -m gherkai_worker_novaact），由它回答。以别的参数拉起（job 模式）时只
# 记下、以 1 退出
_RELAYING_WORKER = r"""
import json, os, sys, time
from pathlib import Path
here = Path(sys.argv[0]).resolve().parent
args = sys.argv[1:]
with open(here / "calls.jsonl", "a", encoding="utf-8") as log:
    log.write(json.dumps(args) + "\n")
if args not in (["--capabilities"], ["--match-steps"]):
    sys.exit(1)
entry = here / args[0][2:]
if entry.with_suffix(".hang").exists():
    time.sleep(600)
if not entry.with_suffix(".stdout").exists():
    os.execv(sys.executable, [sys.executable, "-m", "gherkai_worker_novaact", *args])
sys.stdin.buffer.read()
sys.stdout.buffer.write(entry.with_suffix(".stdout").read_bytes())
sys.stderr.buffer.write(entry.with_suffix(".stderr").read_bytes())
sys.exit(int(entry.with_suffix(".code").read_text()))
"""

# 只有一步、这一步只是一个地址的 feature：本仓库的 Nova worker 对它的匹配查询答作内建导航命中
_NAVIGATION_FEATURE = '@engine:novaact\nFeature: f\n  Scenario: s\n    Given "https://example.com/"\n'
_NAVIGATION_STEP = '[0] Given "https://example.com/"'
_NAVIGATION_HIT = '[0] Given "https://example.com/"  ← 确定性: 内建导航：整句只是一个地址时直接打开它（网页目标只接受 http(s) 地址）'
# 能力自述取不到、匹配查询取不到时 plan 的两句降级警告在原因之前的部分
_TARGET_CHECK_DEGRADED = "（标注降级）引擎 novaact 的能力自述取不到，命中的确定性 step 不按 scope 目标核对、一律标为确定性："
_MATCH_DEGRADED = "（标注降级）引擎 novaact 的确定性命中查询失败，该引擎 step 无派发标注："

_Answer = tuple[bytes, bytes, int]


@pytest.fixture
def relaying_worker(tmp_path: Path, monkeypatch):
    """给出布置替身 worker 的函数 `relaying_worker(capabilities=…, match_steps=…, hang=…)`：把 novaact 的拉起命令（定位链第 1 级的显式
    覆写）指向 `_RELAYING_WORKER`，当前目录换成 tmp_path 并写下 n.feature（`_NAVIGATION_FEATURE`）。capabilities、match_steps 是这个
    入口的回答（标准输出的字节、标准错误的字节、退出码），None 即转给本仓库的 Nova worker；hang 是一直不作回答的那个入口（capabilities 或
    match-steps）。它返回的函数读出上次读取之后替身收到的整份调用序列（每次拉起的参数）。

    整条用例期间装着 `spawns(refuse=_no_background_process)`：用到它的命令都在执行前预检那一步拒绝，起了 submit 的后台进程即让用例
    失败。"""
    def arrange(*, capabilities: _Answer | None = None, match_steps: _Answer | None = None,
                hang: str | None = None) -> Callable[[], list[list[str]]]:
        here = tmp_path / "relaying-worker"
        here.mkdir()
        script = here / "worker.py"
        script.write_text(_RELAYING_WORKER, encoding="utf-8")
        if hang is not None:
            (here / f"{hang}.hang").write_text("", encoding="utf-8")
        for entry, answer in (("capabilities", capabilities), ("match-steps", match_steps)):
            if answer is not None:
                (here / f"{entry}.stdout").write_bytes(answer[0])
                (here / f"{entry}.stderr").write_bytes(answer[1])
                (here / f"{entry}.code").write_text(str(answer[2]), encoding="utf-8")
        monkeypatch.setenv("GHERKAI_WORKER_NOVAACT_CMD", f"{shlex.quote(sys.executable)} {shlex.quote(str(script))}")
        monkeypatch.chdir(tmp_path)
        (tmp_path / "n.feature").write_text(_NAVIGATION_FEATURE, encoding="utf-8")
        log = here / "calls.jsonl"

        def calls() -> list[list[str]]:
            if not log.exists():
                return []
            seen = json_lines(log.read_text(encoding="utf-8"))
            log.unlink()
            return seen

        return calls

    with spawns(refuse=_no_background_process):
        yield arrange


_NOT_JSON = "引擎 novaact 的能力自述输出非 JSON：「hello」"


@pytest.mark.parametrize("entry, code, out, err, calls", [
    ("plan", 0, _plan_tree(_NAVIGATION_HIT), f"{_TARGET_CHECK_DEGRADED}{_NOT_JSON}\n", [["--capabilities"], ["--match-steps"]]),
    ("run", 2, [], f"{_RUN_PROGRESS}引擎 novaact 的 worker 自述失败，拒绝运行：{_NOT_JSON}\n", [["--capabilities"]]),
    ("submit", 2, [], f"{_SUBMIT_PROGRESS}引擎 novaact 的 worker 自述失败，拒绝运行：{_NOT_JSON}\n", [["--capabilities"]]),
    ("list-deterministic", 2, [], f"list-deterministic 失败：{_NOT_JSON}\n", [["--capabilities"]]),
], ids=["plan", "run", "submit", "list_deterministic"])
def test_self_description_that_is_not_json_degrades_only_the_target_check_of_plan(entry, code, out, err, calls, tmp_path, monkeypatch,
                                                                                  worker_env, relaying_worker):
    """替身 worker 的 --capabilities 输出 hello 加一个换行（不是 JSON），--match-steps 由本仓库的 Nova worker 回答：自述取不到（ADR 0036
    「4.」标注默认开、「5.」末段）。plan 只降级按 scope 目标核对这一步：以退出码 0 结束，worker 依次收到 --capabilities 与 --match-steps，
    那一步仍带「← 确定性」标注，标准错误恰是一句降级警告；run、本机 submit 与 list-deterministic 只问过 --capabilities，以退出码 2 结束、
    标准输出为空，标准错误是各自的前缀接那一次失败的消息（run 与 submit 之前是 plan 的进度行）。说明里的输出开头不带末尾的换行。"""
    asked = relaying_worker(capabilities=(b"hello\n", b"", 0))
    got = cli_exit(_STOPPING_ENTRIES[entry])
    assert (got.code, parse_output(got.out), got.err, asked()) == (code, out, err, calls)


def _shorten_the_wait_for(monkeypatch, flag: str) -> None:
    """拉起 worker 的 flag 那个入口时，等它回答的时限从 60 秒缩短到 0.3 秒，命令行工具照常在时限到了时结束它、按超时处理；说明里写的
    时限是命令行工具自己的取值，仍是 60 秒。别的子进程照原样起。"""
    import subprocess

    real = subprocess.run

    def run(cmd, *a, **kw):
        if isinstance(cmd, list) and cmd[-1:] == [flag] and kw.get("timeout") == 60.0:
            kw["timeout"] = 0.3
        return real(cmd, *a, **kw)

    monkeypatch.setattr(subprocess, "run", run)


_CAPABILITIES_TIMED_OUT = "引擎 novaact 的能力自述超时（60s）"


@pytest.mark.parametrize("hang, entry, code, out, err, calls", [
    ("capabilities", "plan", 0, _plan_tree(_NAVIGATION_HIT), f"{_TARGET_CHECK_DEGRADED}{_CAPABILITIES_TIMED_OUT}\n",
     [["--capabilities"], ["--match-steps"]]),
    ("capabilities", "run", 2, [], f"{_RUN_PROGRESS}引擎 novaact 的 worker 自述失败，拒绝运行：{_CAPABILITIES_TIMED_OUT}\n", [["--capabilities"]]),
    ("capabilities", "submit", 2, [], f"{_SUBMIT_PROGRESS}引擎 novaact 的 worker 自述失败，拒绝运行：{_CAPABILITIES_TIMED_OUT}\n",
     [["--capabilities"]]),
    ("capabilities", "list-deterministic", 2, [], f"list-deterministic 失败：{_CAPABILITIES_TIMED_OUT}\n", [["--capabilities"]]),
    ("match-steps", "plan", 0, _plan_tree(_NAVIGATION_STEP), f"{_MATCH_DEGRADED}引擎 novaact 的确定性 step 查询超时（60s）\n",
     [["--capabilities"], ["--match-steps"]]),
], ids=["capabilities-plan", "capabilities-run", "capabilities-submit", "capabilities-list_deterministic", "match_steps-plan"])
def test_worker_that_does_not_answer_in_time_is_handled_like_one_that_cannot_be_had(hang, entry, code, out, err, calls, tmp_path,
                                                                                     monkeypatch, worker_env, relaying_worker):
    """替身 worker 的一个入口一直不作回答，命令行工具等到时限结束它：超时与输出不是合法 JSON 同归取不到（ADR 0036「4.」「5.」末段）。
    --capabilities 超时：plan 只降级按 scope 目标核对这一步，以退出码 0 结束，worker 依次收到 --capabilities 与 --match-steps（由本仓库的
    Nova worker 回答），那一步仍带「← 确定性」标注，标准错误恰是一句降级警告；run、本机 submit 与 list-deterministic 只问过
    --capabilities，以退出码 2 结束、标准输出为空，标准错误是各自的前缀接超时那一句（run 与 submit 之前是 plan 的进度行）。
    --match-steps 超时（能力自述由本仓库的 Nova worker 回答）：plan 以退出码 0 结束、那一步没有标注，标准错误恰是匹配查询取不到的那一句
    降级警告。用例只把等回答的时限缩短，见 `_shorten_the_wait_for`。"""
    asked = relaying_worker(hang=hang)
    _shorten_the_wait_for(monkeypatch, f"--{hang}")
    got = cli_exit(_STOPPING_ENTRIES[entry])
    assert (got.code, parse_output(got.out), got.err, asked()) == (code, out, err, calls)


# 拉起命令是一个不存在的文件 <P> 时 worker 起不来的那一句：操作系统给的错误点名那个文件
_NO_SUCH_WORKER = ("引擎 novaact 的 worker 起不来（[Errno 2] No such file or directory: '<P>'）——用的是「env GHERKAI_WORKER_NOVAACT_CMD」，"
                   "该命令不可执行或工作目录不可用？")


@pytest.mark.parametrize("worker, entry, code, out, err", [
    ("match_hello", "plan", 0, _plan_tree(_NAVIGATION_STEP),
     f"{_MATCH_DEGRADED}引擎 novaact 的确定性 step 查询输出非 JSON：「hello」\n"),
    ("no_such_file", "plan", 0, _plan_tree(_NAVIGATION_STEP), f"{_MATCH_DEGRADED}{_NO_SUCH_WORKER}\n"),
    ("no_such_file", "run", 2, [], f"{_RUN_PROGRESS}引擎 novaact 的 worker 自述失败，拒绝运行：{_NO_SUCH_WORKER}\n"),
    ("no_such_file", "list-deterministic", 2, [], f"list-deterministic 失败：{_NO_SUCH_WORKER}\n"),
], ids=["match_hello-plan", "no_such_file-plan", "no_such_file-run", "no_such_file-list_deterministic"])
def test_match_query_that_cannot_be_had_leaves_the_engine_unannotated(worker, entry, code, out, err, tmp_path, monkeypatch,
                                                                      worker_env, relaying_worker):
    """匹配查询本身取不到（ADR 0036「4.」）：能力自述由本仓库的 Nova worker 回答（合约定）而 --match-steps 输出 hello 加一个换行，或
    GHERKAI_WORKER_NOVAACT_CMD 是一个不存在的文件（worker 起不来，自述同样取不到）。两种下 plan 都以退出码 0 结束，那一步不带标注，
    标准错误恰是匹配查询取不到的那一句降级警告；worker 起不来时 run 与 list-deterministic 以退出码 2 结束、标准输出为空，标准错误是各自的
    前缀接起不来的那一句（run 之前是 plan 的进度行）。"""
    if worker == "match_hello":
        asked = relaying_worker(match_steps=(b"hello\n", b"", 0))
        calls = [["--capabilities"], ["--match-steps"]]
    else:
        relaying_worker()  # 只取它写下的 feature 与当前目录，拉起命令随即换成不存在的文件
        missing = tmp_path / "no-such-worker"
        monkeypatch.setenv("GHERKAI_WORKER_NOVAACT_CMD", shlex.quote(str(missing)))
        err = err.replace("<P>", str(missing))
        asked, calls = (lambda: []), []
    got = cli_exit(_STOPPING_ENTRIES[entry])
    assert (got.code, parse_output(got.out), got.err, asked()) == (code, out, err, calls)


_BOOM = "引擎 novaact 的能力自述失败（退出码 3）：boom"


@pytest.mark.parametrize("entry, worker_err, err", [
    ("run", b"boom\n", f"{_RUN_PROGRESS}引擎 novaact 的 worker 自述失败，拒绝运行：{_BOOM}\n{_CAUSES_LINE}\n"),
    ("submit", b"boom\n", f"{_SUBMIT_PROGRESS}引擎 novaact 的 worker 自述失败，拒绝运行：{_BOOM}\n{_CAUSES_LINE}\n"),
    ("plan", b"boom\n", f"引擎 novaact 的 worker 自述失败，plan 拒绝出结果：{_BOOM}\n{_CAUSES_LINE}\n"),
    ("list-deterministic", b"boom\n", f"list-deterministic 失败：{_BOOM}\n{_CAUSES_LINE}\n"),
    ("list-deterministic", b"first\nsecond\n",
     f"list-deterministic 失败：引擎 novaact 的能力自述失败（退出码 3）：first\nsecond\n{_CAUSES_LINE}\n"),
], ids=["run", "submit", "plan", "list_deterministic", "list_deterministic-several_lines"])
def test_self_description_exiting_nonzero_stops_every_entry_with_the_causes_on_the_next_line(entry, worker_err, err, tmp_path, monkeypatch,
                                                                                             worker_env, relaying_worker):
    """替身 worker 的 --capabilities 向标准错误写 boom 加一个换行、以 3 退出（ADR 0036「4.」例外与「5.」末段）：run、本机 submit、plan、
    list-deterministic 都以退出码 2 结束，标准输出为空，worker 只收到 --capabilities 一次调用（plan 不降级、没有发匹配查询）。标准错误是
    各自的前缀接 compose 给的那一句（worker 的报错去掉末尾的换行），下一行是两种常见成因，之后没有别的行；run 与 submit 之前是 plan 的
    进度行。worker 的报错有两行（first、换行、second、换行）时，list-deterministic 转述的报错只去掉末尾的换行，中间的换行原样保留，
    成因那一句仍在报错之后另起一行。"""
    asked = relaying_worker(capabilities=(b"", worker_err, 3))
    got = cli_exit(_STOPPING_ENTRIES[entry])
    assert (got, asked()) == (Exit(2, "", err), [["--capabilities"]])


# ---- 三个入口对同一个引擎的判断（ADR 0037 决策 7「各入口比什么」的 doctor 一段本机一条，ADR 0041 决策三 list-engines 一条、决策四
# engines 一条）。只用到一个引擎的几条：novaact 由 worker_env 按状态摆下，midscene 没有装，当前目录下没有 steps/、也没有给 steps 目录。
# 期望照现文手写，拉起命令按假 worker 的路径拼出；起的子进程在 subprocess.Popen 一层取整份序列（`spawns`）----

_WRONG_ENGINE = "要问的是引擎 novaact 的 worker，回答的却自称 'midscene'——这个引擎的 worker 路径指错了？（检查 GHERKAI_WORKER_*_CMD）"
# novaact 定位到而不可用时的原因（本机 gherkai 1.5.0，协议版本 2）：list-engines --json 的 reason，也是 doctor 的引擎行在定位结果与「；」
# 之后的那一句。<C> 是拉起命令各段以空格连接
_UNAVAILABLE_REASONS = {
    "nonzero": f"引擎 novaact 的能力自述失败（退出码 3）：unrecognized arguments: --capabilities{_CAUSES_LINE}",
    "mismatch": "引擎 novaact 的 worker（<C>）报出的 worker 协议版本是 1，本机 gherkai 1.5.0 是 2",
    "timeout_bad": ("环境变量 NOVA_ACT_TIMEOUT_S 须是正整数秒（单个 AI 操作的时间上界），当前值：'abc'。改成整数秒（如 120），"
                    "或删掉它使用默认值 120。"),
    "unstartable": ("引擎 novaact 的 worker 起不来（[Errno 13] Permission denied: '<C>'）——用的是「env GHERKAI_WORKER_NOVAACT_CMD」，"
                    "该命令不可执行或工作目录不可用？"),
    "notjson": "引擎 novaact 的能力自述输出非 JSON：「hello, not json」",
    "nonobject": "引擎 novaact 的 worker 的能力自述输出不是 JSON 对象，读不出它的 worker 协议版本",
    "noschema": "引擎 novaact 的 worker 的能力自述里的 schema_version 缺席，读不出它的 worker 协议版本",
    "strschema": "引擎 novaact 的 worker 的能力自述里的 schema_version 不是整数，读不出它的 worker 协议版本",
    "badkeys": "引擎 novaact 的 worker 的能力自述不合 worker 协议版本 2 的约定：缺 targets（支持的测试目标）",
    "wrongengine": _WRONG_ENGINE,
}
# 查本机的 doctor 在各引擎行之前与之后的几行（写法见 _doctor_rows）
_DOCTOR_LEADING_ROWS = [("✓", "cli.version", False, f"gherkai 1.5.0，Python {platform.python_version()}"),
                        ("✓", "config.file", False, "未使用配置文件（按 --config、环境变量 GHERKAI_CONFIG、当前目录的 gherkai.toml 查找）")]
_ANY_ENGINE_USABLE_ROW = ("✓", "engines.any", True, "至少一个引擎可用")
_NO_ENGINE_USABLE_ROW = ("✗", "engines.any", True,
                         "两个引擎都不可用（见上两行），用到它们的 run 与本机后端的 submit 在执行之前同样会被拒绝：本机后端一个 job 也起不来；"
                         "只用云端后端时，用 gherkai doctor --backend cloud --prefix <前缀> --region us-east-1 查云端")
_NO_STEPS_DIR_ROW = ("✓", "steps.dir", False, "无 steps/ 目录：只有内建确定性 step")
_REGION_ROW = ("✓", "aws.region", True, "us-east-1（取自环境变量 AWS_REGION）")
# 本机 run 的 run 标识由用例固定成 `_FIXED_RUN_ID`（compose.new_run_id 换成返回它），开场一行随之固定
_RUN_STARTED = (f"run_id={_FIXED_RUN_ID}  开始运行：启动 worker 建立AgentCore 云端浏览器会话（将产生 AWS 费用）  max_concurrency=4 "
                "default_job_timeout=按目标缺省 ...\n")
# 假 worker 以 job 模式被拉起时不输出事件、以 1 退出：这个 job 在结果里的那一段
_JOB_EXITED_1 = "error  (engine_error: worker 非正常退出（退出码 1；事件流里没有失败原因——详见 worker 日志）)"


def _novaact_launch(tmp_path: Path, state: str) -> list[str]:
    """`worker_env` 按 state 摆下的 novaact 的拉起命令（按 shell 分词之后的各段）。"""
    if state == "unstartable":
        return [str(tmp_path / "notexec-novaact")]
    return [sys.executable, str(tmp_path / "fake_worker.py"), "ok" if state in ("available", "timeout_bad") else state, "novaact"]


def _novaact_reason(tmp_path: Path, state: str) -> str:
    return _UNAVAILABLE_REASONS[state].replace("<C>", " ".join(_novaact_launch(tmp_path, state)))


def _novaact_asked(tmp_path: Path, state: str) -> list:
    """问 novaact 的能力自述时起的子进程（没有 steps 目录，不带 GHERKAI_STEPS_DIR）：NOVA_ACT_TIMEOUT_S 不合法时在拉起之前即判为不可用，
    一个也不起。"""
    return [] if state == "timeout_bad" else [(_novaact_launch(tmp_path, state) + ["--capabilities"], None)]


def _with_duration_as_shape(out: str) -> str:
    """run 的人读结果第三行是调度器以单调时钟量出的总墙钟时长，用例固定不了：核它是「├── 总墙钟时长: <数字>.<一位数字>s」，换成
    「├── 总墙钟时长: <时长>」之后与期望逐字比，其余各行不动。"""
    lines = out.split("\n")
    assert len(lines) > 3 and re.fullmatch(r"├── 总墙钟时长: \d+\.\ds", lines[2]), out
    return "\n".join([*lines[:2], "├── 总墙钟时长: <时长>", *lines[3:]])


def _single_engine_doctor(tmp_path: Path, state: str) -> dict:
    """只有 novaact 定位到时 doctor --json 的整份文档：可用时带它的模型、目标与加载三行；不可用时引擎行是定位结果接「；」接原因，聚合项
    必修失败。"""
    midscene = ("-", "engines.midscene", False, _NOT_FOUND_HINTS["midscene"])
    located = f"{' '.join(_novaact_launch(tmp_path, state))}（env GHERKAI_WORKER_NOVAACT_CMD）"
    if state == "available":
        return _doc([*_DOCTOR_LEADING_ROWS, midscene, ("✓", "engines.novaact", False, located), _ANY_ENGINE_USABLE_ROW,
                     ("✓", "engines.model.novaact", False, "模型 model-novaact（本机 worker 自报）"),
                     ("✓", "engines.targets.novaact", False, "支持的测试目标：桌面网页（本机 worker 自报）"), _NO_STEPS_DIR_ROW,
                     ("✓", "steps.load.novaact", False, "1 条确定性 step（含内建）；无 steps/ 目录，仅内建"), _REGION_ROW], True)
    return _doc([*_DOCTOR_LEADING_ROWS, midscene, ("-", "engines.novaact", False, f"{located}；{_novaact_reason(tmp_path, state)}"),
                 _NO_ENGINE_USABLE_ROW, _NO_STEPS_DIR_ROW, _REGION_ROW], False)


@pytest.mark.parametrize("state", ["available", "nonzero", "mismatch", "timeout_bad", "unstartable", "notjson", "nonobject", "noschema",
                                   "badkeys", "wrongengine"])
def test_local_doctor_reports_the_only_located_engine_as_usable_or_gives_its_reason_and_fails_the_aggregate_row(
        state, tmp_path, monkeypatch, worker_env):
    """novaact 正常，或以退出码 3 结束（标准错误是 unrecognized arguments: --capabilities）、答协议版本 1、NOVA_ACT_TIMEOUT_S=abc、拉起命令
    指向没有执行权限的普通文件、输出 hello, not json、输出 []、自述没有 schema_version、协议版本 2 而没有 targets、协议版本 2 而自称
    midscene：doctor --json 的标准输出整份是那一份文档，标准错误为空；正常时以 0 结束，其余以 2 结束（唯一定位到的引擎不可用，聚合项必修
    失败）。不可用的引擎行的说明是定位结果接「；」再接 list-engines 写的同一句原因，不带「没有用它执行。」与固定话。起的子进程整份是以
    --capabilities 拉起 novaact 一次、不带 GHERKAI_STEPS_DIR；NOVA_ACT_TIMEOUT_S 不合法时一个也不起。"""
    worker_env("novaact", state)
    worker_env("midscene", "missing")
    monkeypatch.chdir(tmp_path)
    with spawns() as spawned:
        got = cli_exit(["doctor", "--json"])
        assert (got.code, json_doc(got.out), got.err, _launched(spawned)) == (
            0 if state == "available" else 2, _single_engine_doctor(tmp_path, state), "", _novaact_asked(tmp_path, state))


@pytest.mark.parametrize("state", ["available", "nonzero", "timeout_bad", "unstartable", "notjson", "nonobject", "noschema", "strschema",
                                   "badkeys", "wrongengine"])
def test_list_engines_json_gives_the_same_reason_for_each_state_of_the_only_located_engine(state, tmp_path, monkeypatch,
                                                                                         worker_env):
    """同上一条的各状态（另加 schema_version 是字符串 "2"；协议版本 1 的一格见 test_list_engines_human_table_shows_each_state_with_its_
    reason_or_hint）：list-engines --json 以 0 结束、标准错误为空，标准输出整份是两项：midscene 没有定位到、带处置指引；novaact 定位到，
    可用与否同 doctor 的引擎行，不可用时 reason 是只陈述事实的那一句。起的子进程同 doctor。"""
    worker_env("novaact", state)
    worker_env("midscene", "missing")
    monkeypatch.chdir(tmp_path)
    with spawns() as spawned:
        got = cli_exit(["list-engines", "--json"])
        listed = [{"engine": "midscene", "available": False, "cmd": None, "cwd": None, "source": None, "hint": _NOT_FOUND_HINTS["midscene"],
                   "reason": None},
                  {"engine": "novaact", "available": state == "available", "cmd": _novaact_launch(tmp_path, state), "cwd": None,
                   "source": "env GHERKAI_WORKER_NOVAACT_CMD", "hint": None,
                   "reason": None if state == "available" else _novaact_reason(tmp_path, state)}]
        assert (got.code, json_doc(got.out), got.err, _launched(spawned)) == (0, listed, "", _novaact_asked(tmp_path, state))


@pytest.mark.parametrize("state", ["available", "timeout_bad", "nonobject", "noschema", "badkeys"])
def test_run_preflight_passes_or_refuses_the_only_engine_its_job_uses_as_doctor_judges_it(state, tmp_path, monkeypatch,
                                                                                        worker_env):
    """feature n.feature 只用 novaact（场景在第 3 行），run n.feature --no-report。novaact 正常：执行前预检放行，起的子进程依次是以
    --capabilities 拉起它一次、以 job 模式拉起它一次（假 worker 在 job 模式下不输出事件、以 1 退出，所以这个 job 记为 engine_error、run 以
    1 结束），标准错误是计划的进度行与开场一行。NOVA_ACT_TIMEOUT_S=abc：一个子进程也不起，以 2 结束，标准错误是进度行之后接「引擎 novaact
    的 worker 自述失败，拒绝运行：」与那一句。输出 []、没有 schema_version、协议版本 2 而没有 targets：只以 --capabilities 拉起一次，以 2
    结束，标准错误是进度行之后接那一句与「。没有用它执行。」。拒绝时标准输出为空。"""
    worker_env("novaact", state)
    worker_env("midscene", "missing")
    monkeypatch.chdir(tmp_path)
    (tmp_path / "n.feature").write_text('@engine:novaact\nFeature: f\n  Scenario: s\n    When "做点啥"\n', encoding="utf-8")
    monkeypatch.setattr(compose, "new_run_id", lambda at=None: _FIXED_RUN_ID)
    with spawns() as spawned:
        got = cli_exit(["run", "n.feature", "--no-report"])
        launch = _novaact_launch(tmp_path, state)
        if state == "available":
            got = got._replace(out=_with_duration_as_shape(got.out))
            want = Exit(1, f"\n运行结果  总状态: error\n├── 总墙钟时长: <时长>\n└── job 'n.feature:3': {_JOB_EXITED_1}\n",
                        f"{_RUN_PROGRESS}{_RUN_STARTED}")
            assert (got, _launched(spawned)) == (want, [(launch + ["--capabilities"], None), (launch, None)])
        elif state == "timeout_bad":
            assert (got, _launched(spawned)) == (
                Exit(2, "", f"{_RUN_PROGRESS}引擎 novaact 的 worker 自述失败，拒绝运行：{_novaact_reason(tmp_path, state)}\n"), [])
        else:
            assert (got, _launched(spawned)) == (Exit(2, "", f"{_RUN_PROGRESS}{_novaact_reason(tmp_path, state)}。没有用它执行。\n"),
                                      [(launch + ["--capabilities"], None)])


# ---- 带 steps 目录、两个引擎都定位到或只定位到一个：每个定位到的引擎各问一次，带同一个 steps 目录（ADR 0037 决策 4「加载失败
# fail-loud」：对本 run 用到的每个引擎恒探一次）。D 是 tmp_path 下的空目录 proj-steps，mixed.feature 的两个场景在第 3 行（midscene）与
# 第 6 行（novaact）----

def _fake_launch(tmp_path: Path, engine: str) -> list[str]:
    """`worker_env` 摆下的正常假 worker 的拉起命令。"""
    return [sys.executable, str(tmp_path / "fake_worker.py"), "ok", engine]


@pytest.mark.parametrize("command", ["doctor", "list-engines"])
@pytest.mark.parametrize("mid", ["available", "missing"])
def test_doctor_and_list_engines_ask_each_located_engine_once_with_the_given_steps_dir(mid, command, tmp_path, monkeypatch,
                                                                                      worker_env):
    """--steps-dir D，novaact 正常，midscene 正常或没有装：doctor --json 与 list-engines --json 都以 0 结束、标准错误为空，标准输出整份是
    那一份文档；起的子进程整份是按引擎名的次序，以 --capabilities 拉起每个定位到的引擎各一次，GHERKAI_STEPS_DIR 都是 D 的绝对路径，没有
    定位到的不起。假 worker 带着 steps 目录时报两条确定性 step。"""
    worker_env("novaact", "available")
    worker_env("midscene", mid)
    steps = tmp_path / "proj-steps"
    steps.mkdir()
    monkeypatch.chdir(tmp_path)
    resolved = str(steps.resolve())
    engines = ["midscene", "novaact"] if mid == "available" else ["novaact"]
    with spawns() as spawned:
        got = cli_exit([command, "--json", "--steps-dir", str(steps)])
        if command == "doctor":
            located = {e: ("✓", f"engines.{e}", False, f"{' '.join(_fake_launch(tmp_path, e))}（env GHERKAI_WORKER_{e.upper()}_CMD）")
                       for e in engines}
            midscene_row = located["midscene"] if mid == "available" else ("-", "engines.midscene", False, _NOT_FOUND_HINTS["midscene"])
            want = _doc([*_DOCTOR_LEADING_ROWS, midscene_row, located["novaact"], _ANY_ENGINE_USABLE_ROW,
                         *[("✓", f"engines.model.{e}", False, f"模型 model-{e}（本机 worker 自报）") for e in engines],
                         *[("✓", f"engines.targets.{e}", False, "支持的测试目标：桌面网页（本机 worker 自报）") for e in engines],
                         ("✓", "steps.dir", False, resolved),
                         *[("✓", f"steps.load.{e}", False, "2 条确定性 step（含内建）") for e in engines], _REGION_ROW], True)
        else:
            found = {e: {"engine": e, "available": True, "cmd": _fake_launch(tmp_path, e), "cwd": None,
                         "source": f"env GHERKAI_WORKER_{e.upper()}_CMD", "hint": None, "reason": None} for e in engines}
            want = [found["midscene"] if mid == "available" else
                    {"engine": "midscene", "available": False, "cmd": None, "cwd": None, "source": None,
                     "hint": _NOT_FOUND_HINTS["midscene"], "reason": None},
                    found["novaact"]]
        assert (got.code, json_doc(got.out), got.err, _launched(spawned)) == (0, want, "",
                                  [(_fake_launch(tmp_path, e) + ["--capabilities"], resolved) for e in engines])


def test_run_asks_each_engine_of_a_mixed_feature_once_with_the_steps_dir_then_starts_both_jobs(tmp_path, monkeypatch,
                                                                                              worker_env):
    """两个引擎都正常，run mixed.feature --no-report --steps-dir D：起的子进程先是按引擎名的次序以 --capabilities 拉起两个引擎各一次，
    GHERKAI_STEPS_DIR 都是 D 的绝对路径；执行前预检之后不再问。随后以 job 模式各拉起两个 worker 一次（同样带 D）：两个 job 同时开始
    （max_concurrency=4），这两次的先后不定，按集合比。假 worker 在 job 模式下不输出事件、以 1 退出，两个 job 都记为 engine_error，run 以
    1 结束；标准错误是计划的进度行三行与开场一行。"""
    worker_env("novaact", "available")
    worker_env("midscene", "available")
    steps = tmp_path / "proj-steps"
    steps.mkdir()
    monkeypatch.chdir(tmp_path)
    feat = _mixed_feature(tmp_path)
    resolved = str(steps.resolve())
    monkeypatch.setattr(compose, "new_run_id", lambda at=None: _FIXED_RUN_ID)
    with spawns() as spawned:
        got = cli_exit(["run", str(feat), "--no-report", "--steps-dir", str(steps)])
        mid, nova = _fake_launch(tmp_path, "midscene"), _fake_launch(tmp_path, "novaact")
        want = Exit(1, (f"\n运行结果  总状态: error\n├── 总墙钟时长: <时长>\n├── job '{feat}:3': {_JOB_EXITED_1}\n"
                        f"└── job '{feat}:6': {_JOB_EXITED_1}\n"),
                    ("plan: 2 job(s)  (default_engine=novaact)\n"
                     f"  - scope='{feat}:3' engine=midscene target=desktop/web scenarios=1\n"
                     f"  - scope='{feat}:6' engine=novaact target=desktop/web scenarios=1\n{_RUN_STARTED}"))
        assert (got._replace(out=_with_duration_as_shape(got.out)), _launched(spawned)[:2], sorted(_launched(spawned)[2:])) == (
            want, [(mid + ["--capabilities"], resolved), (nova + ["--capabilities"], resolved)], sorted([(mid, resolved), (nova, resolved)]))


def test_local_submit_asks_each_engine_of_a_mixed_feature_once_with_the_steps_dir_before_starting_the_background_advancer(
        tmp_path, monkeypatch, worker_env, inline_children):
    """两个引擎都正常，submit mixed.feature --report-dir r --steps-dir D：起的子进程整份是按引擎名的次序以 --capabilities 拉起两个引擎各
    一次（GHERKAI_STEPS_DIR 都是 D 的绝对路径），之后是后台推进进程；以 0 结束，标准输出是 run 标识一行，标准错误是计数行与已提交一行。
    后台推进进程经 inline_children 在线程里执行真实的入口，推进本身换成什么也不做的函数（不起 worker）。后台推进进程的命令行末尾是交给
    它的回报管道的描述符号，每次不同：`_launched` 核它是数字之后换成 <号> 再比。"""
    from gherkai_runtime import detached

    worker_env("novaact", "available")
    worker_env("midscene", "available")
    steps = tmp_path / "proj-steps"
    steps.mkdir()
    monkeypatch.chdir(tmp_path)
    feat = _mixed_feature(tmp_path)
    resolved = str(steps.resolve())
    monkeypatch.setattr(compose, "new_run_id", lambda at=None: _FIXED_RUN_ID)
    monkeypatch.setattr(detached, "advance_local_run", lambda advancer, meta, **kw: None)
    with spawns() as spawned:
        got = cli_exit(["submit", str(feat), "--report-dir", "r", "--steps-dir", str(steps)])
        inline_children.settle()
        assert (got, _launched(spawned)) == (
            Exit(0, f"{_FIXED_RUN_ID}\n", ("plan: 2 job(s)  (default_engine=novaact)\n"
                                           f"已提交（本机后台推进中）。查进度：gherkai status {_FIXED_RUN_ID} --backend local --report-dir "
                                           f"{(tmp_path / 'r').resolve()}\n")),
            [(_fake_launch(tmp_path, "midscene") + ["--capabilities"], resolved), (_fake_launch(tmp_path, "novaact") + ["--capabilities"], resolved),
             (_background_args("_reconcile"), None)])


# ---- 没有定位到的两种（ADR 0037 决策 3「miss 语义」条，ADR 0041 决策三 list-engines 一条、决策四 engines 一条）----

@pytest.mark.parametrize("command", ["list-engines", "doctor"], ids=["list-engines-json", "doctor-json"])
@pytest.mark.parametrize("nova", ["missing", "override"])
def test_engine_not_located_is_reported_with_the_locator_hint_and_is_not_asked(nova, command, tmp_path, monkeypatch,
                                                                                worker_env):
    """midscene 四级全 miss；novaact 也四级全 miss，或 GHERKAI_WORKER_NOVAACT_CMD 是 'unterminated（引号不配对）。list-engines --json 以 0
    结束、标准错误为空，标准输出整份是两项，各自 available 为 false，cmd、cwd、source、reason 都是 null，hint 是定位链给的那一句：四级全
    miss 是安装的命令与用这个引擎自己的环境变量显式指向 worker 的办法，覆写解析不了是修正它或取消它。doctor --json 以 2 结束（两个引擎都
    不可用，聚合项必修失败，说明末尾是查云端的命令）、标准错误为空，两个引擎行的说明是同一句。两条命令执行期间都一个子进程也不起：没有
    定位到即不问能力自述。期望照现文手写。"""
    worker_env("novaact", nova)
    worker_env("midscene", "missing")
    monkeypatch.chdir(tmp_path)
    hint = _NOT_FOUND_HINTS["novaact"] if nova == "missing" else _override_unparsable("novaact")
    if command == "list-engines":
        want = (0, [_midscene_not_listed(), {"engine": "novaact", "available": False, "cmd": None, "cwd": None, "source": None,
                                             "hint": hint, "reason": None}], "")
    else:
        want = (2, _doc([*_DOCTOR_LEADING_ROWS, ("-", "engines.midscene", False, _NOT_FOUND_HINTS["midscene"]),
                         ("-", "engines.novaact", False, hint), _NO_ENGINE_USABLE_ROW, _NO_STEPS_DIR_ROW, _REGION_ROW], False), "")
    with spawns() as spawned:
        got = cli_exit([command, "--json"])
        assert ((got.code, json_doc(got.out), got.err), _launched(spawned)) == (want, [])


# ---- 聚合项 engines.any 由各引擎行推出，决定查本机的 doctor 的退出码（ADR 0041 决策四 engines 一条）----

def _located_row(tmp_path: Path, engine: str, mode: str, reason: str | None = None) -> tuple:
    """`worker_env` 按 mode 摆下的一个引擎在 doctor 里的引擎行：定位结果是假 worker 的拉起命令与来源；reason 为 None 即可用。"""
    located = f"{' '.join(_capabilities_spawn(tmp_path, engine, mode)[:-1])}（env GHERKAI_WORKER_{engine.upper()}_CMD）"
    return ("✓", f"engines.{engine}", False, located) if reason is None else ("-", f"engines.{engine}", False, f"{located}；{reason}")


def _aggregate_doctor_rows(tmp_path: Path, nova: str, mid: str) -> list:
    """下面一条用例的三组状态下 doctor 的各行（写法见 _doctor_rows），期望照现文手写。"""
    nonzero = f"引擎 novaact 的能力自述失败（退出码 3）：unrecognized arguments: --capabilities{_CAUSES_LINE}"
    midscene = {
        "missing": ("-", "engines.midscene", False, _NOT_FOUND_HINTS["midscene"]),
        "mismatch": _located_row(tmp_path, "midscene", "mismatch", (
            f"引擎 midscene 的 worker（{' '.join(_capabilities_spawn(tmp_path, 'midscene', 'mismatch')[:-1])}）报出的 worker 协议版本是 1，"
            "本机 gherkai 1.5.0 是 2")),
        "badkeys": _located_row(tmp_path, "midscene", "badkeys",
                                "引擎 midscene 的 worker 的能力自述不合 worker 协议版本 2 的约定：缺 targets（支持的测试目标）"),
    }[mid]
    if nova == "available":
        return [*_DOCTOR_LEADING_ROWS, midscene, _located_row(tmp_path, "novaact", "available"), _ANY_ENGINE_USABLE_ROW,
                ("✓", "engines.model.novaact", False, "模型 model-novaact（本机 worker 自报）"),
                ("✓", "engines.targets.novaact", False, "支持的测试目标：桌面网页（本机 worker 自报）"), _NO_STEPS_DIR_ROW,
                ("✓", "steps.load.novaact", False, "1 条确定性 step（含内建）；无 steps/ 目录，仅内建"), _REGION_ROW]
    return [*_DOCTOR_LEADING_ROWS, midscene, _located_row(tmp_path, "novaact", nova, nonzero), _NO_ENGINE_USABLE_ROW, _NO_STEPS_DIR_ROW,
            _REGION_ROW]


@pytest.mark.parametrize("nova, mid, form", [("nonzero", "missing", "human"), ("available", "mismatch", "json"),
                                             ("nonzero", "badkeys", "json")],
                         ids=["only-located-fails-human", "one-usable-json", "both-located-both-fail-json"])
def test_local_doctor_aggregate_row_is_derived_from_the_engine_rows_and_sets_the_exit_code(nova, mid, form, tmp_path, monkeypatch,
                                                                                         worker_env):
    """查本机（不带 --backend 与 --prefix），没有 steps 目录：
    - novaact 收到 --capabilities 时向标准错误写 unrecognized arguments: --capabilities、以退出码 3 结束，midscene 没有装：人读形态的
      doctor 以 2 结束、标准错误为空，标准输出是检查表（结果列依次 ✓ ✓ - - ✗ ✓ ✓）、一个空行与「自检有失败项（✗ 为必修；- 为可选能力
      缺失）」。
    - novaact 正常，midscene 的 worker 自述的 schema_version 是 1（其余键合约定）：doctor --json 以 0 结束，midscene 的引擎行不可用、是
      可选项，聚合项通过。
    - novaact 同第一组，midscene 的 worker 自述的 schema_version 是 2 而缺 targets：doctor --json 以 2 结束，两个引擎行都不可用，聚合项
      必修失败，说明末尾是查云端的命令。
    标准错误都为空，标准输出整份比对；起的子进程整份是按引擎名的次序以 --capabilities 拉起每个定位到的引擎各一次。"""
    worker_env("novaact", nova)
    worker_env("midscene", mid)
    monkeypatch.chdir(tmp_path)
    rows = _aggregate_doctor_rows(tmp_path, nova, mid)
    ok = nova == "available"
    with spawns() as spawned:
        got = cli_exit(["doctor", *(["--json"] if form == "json" else [])])
        asked = [(_capabilities_spawn(tmp_path, engine, mode), None) for engine, mode in (("midscene", mid), ("novaact", nova))
                 if mode != "missing"]
        if form == "json":
            assert (got.code, json_doc(got.out), got.err, _launched(spawned)) == (0 if ok else 2, _doc(rows, ok), "", asked)
        else:
            assert ((got.code, parse_output(got.out), got.err), _launched(spawned)) == (
                (2, _human(rows, "自检有失败项（✗ 为必修；- 为可选能力缺失）"), ""), asked)


# 合约定的能力自述末尾多一个不认识的键 future_key，它的值由用例填入；整行不到 200 个字节，说明里的输出开头就是整行
_CAPABILITIES_WITH_FUTURE_KEY = ('{"schema_version": %d, "engine": "novaact", "min_grace_s": 31, "targets": [{"device": "desktop", '
                                 '"ui_kinds": ["web"]}], "deterministic_steps": [], "model_id": "m", "future_key": %%s}'
                                 % WORKER_PROTOCOL_VERSION)


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
def test_self_description_with_a_non_json_constant_is_unavailable_at_every_entry(literal, tmp_path, monkeypatch, worker_env,
                                                                                relaying_worker):
    """能力自述的不认识的键里有 NaN、Infinity 或 -Infinity：自述不是合法 JSON，与输出不是 JSON 同归取不到（ADR 0036「5.」末段），
    说明点名读到的是哪一个字面量，再附输出的开头。list-deterministic、run、本机 submit 依次以退出码 2 结束、标准输出为空，各只问过一次
    --capabilities；plan 降级（目标不核对、匹配查询照发、命中照标确定性）：以 0 结束，worker 依次收到 --capabilities 与 --match-steps
    （由本仓库的 Nova worker 回答），那一步带「← 确定性」标注，标准错误恰是一句降级警告。四个命令之后进程内的能力自述缓存为空：这份
    自述不进缓存（缓存了的话后一个命令取到它就不再问 worker）。"""
    line = _CAPABILITIES_WITH_FUTURE_KEY % literal
    assert len(line.encode()) < 200
    asked = relaying_worker(capabilities=(f"{line}\n".encode(), b"", 0))
    unavailable = f"引擎 novaact 的能力自述输出非 JSON（其中的 {literal} 不属标准 JSON）：「{line}」"
    got = []
    for entry in ("list-deterministic", "run", "submit", "plan"):
        e = cli_exit(_STOPPING_ENTRIES[entry])
        got.append((entry, e.code, parse_output(e.out), e.err, asked()))
    assert got == [
        ("list-deterministic", 2, [], f"list-deterministic 失败：{unavailable}\n", [["--capabilities"]]),
        ("run", 2, [], f"{_RUN_PROGRESS}引擎 novaact 的 worker 自述失败，拒绝运行：{unavailable}\n", [["--capabilities"]]),
        ("submit", 2, [], f"{_SUBMIT_PROGRESS}引擎 novaact 的 worker 自述失败，拒绝运行：{unavailable}\n", [["--capabilities"]]),
        ("plan", 0, _plan_tree(_NAVIGATION_HIT), f"{_TARGET_CHECK_DEGRADED}{unavailable}\n", [["--capabilities"], ["--match-steps"]]),
    ]
    assert compose._CAPABILITIES_CACHE == {}


def _plan_tree_nodes(out: str) -> list[str]:
    """plan 人读输出的整棵树逐个节点的内容：去掉每行开头的树形符号与缩进，不比排版。"""
    return [ln.lstrip("│├└─ ") for ln in out.splitlines()]


def _plan_nodes_of_the_one_step(feat) -> list[str]:
    """`n.feature` 里那一条 scenario 的 plan 整棵树（那一步不带确定性标注）。"""
    return ["plan（用例预检，未执行）  1 job(scope)  ·  1 scenario  ·  远程访问会话 0  ·  default_engine=novaact",
            f"job scope='{feat}:3' (name='s') engine=novaact target=desktop/web",
            f"scenario '{feat}:3'  (1 step)",
            '[0] When "做点啥"']


# 读不成的几份短自述（假 worker 的 CAPS_TEXTS）与取不到的那一句：caps_long_integer 那一份长于 200 个字节，括号里是它的前 200 个字节；另两份
# 不长于 200 个字节，括号里是整份
_P_TEXT = str(WORKER_PROTOCOL_VERSION)
_CAPS_LONG_HEAD = '{"schema_version": ' + _P_TEXT + ', "engine": "novaact", "min_grace_s": '
_TARGETS_TEXT = '"targets": [{"device": "desktop", "ui_kinds": ["web"]}]'
_UNREADABLE_CAPS = {
    "caps_long_integer": ("引擎 novaact 的能力自述输出里有位数超出可读范围的整数："
                          "「" + _CAPS_LONG_HEAD + "1" * (200 - len(_CAPS_LONG_HEAD)) + "」"),
    "caps_infinite_grace": ("引擎 novaact 的能力自述输出里有超出双精度浮点数范围的数字："
                            '「{"schema_version": ' + _P_TEXT + ', "engine": "novaact", "min_grace_s": 1e400, ' + _TARGETS_TEXT
                            + ', "deterministic_steps": [], "model_id": "m"}」'),
    "caps_infinite_in_a_step": ("引擎 novaact 的能力自述输出里有超出双精度浮点数范围的数字："
                                '「{"schema_version": ' + _P_TEXT + ', "engine": "novaact", "min_grace_s": 31, ' + _TARGETS_TEXT
                                + ', "deterministic_steps": [{"pattern": "^x$", "weight": 1e400}], "model_id": "m"}」'),
}


@pytest.mark.parametrize("state", list(_UNREADABLE_CAPS))
def test_self_description_with_a_number_that_cannot_be_read_is_unavailable_at_every_entry(state, tmp_path, monkeypatch, capsys,
                                                                                          worker_env):
    """能力自述里有位数超出可读范围的整数，或有按双精度读成无穷的数字（已知的数值键 min_grace_s，或一条确定性 step 里不认识的键；ADR 0036
    「4.」「回答的读法」条）：读不成、与 NaN 一类字面量同归取不到，说明照实写是哪一种、不说成非 JSON，不带解释器的原话。list-deterministic
    （人读与 --json）、run 与本机 submit 以退出码 2 结束、不起 job，--json 的标准输出为空；plan 降级、以 0 结束，标准错误只有降级那一句；
    list-engines --json 与 doctor --json 把它记为不可用、原因是同一句；这份自述不进缓存。"""
    worker_env("novaact", state)
    worker_env("midscene", "available")
    monkeypatch.chdir(tmp_path)
    feat = tmp_path / "n.feature"
    feat.write_text('@engine:novaact\nFeature: f\n  Scenario: s\n    When "做点啥"\n', encoding="utf-8")
    monkeypatch.setattr(m, "schedule", lambda *a, **k: pytest.fail("执行前预检拒绝时不应起 job"))
    with spawns(refuse=_no_background_process):
        reason = _UNREADABLE_CAPS[state]

        def outcome(argv):
            rc = m.main(argv)
            cap = capsys.readouterr()
            return rc, cap.out, cap.err

        for flags in ((), ("--json",)):
            assert outcome(["list-deterministic", "--engine", "novaact", *flags]) == (2, "", f"list-deterministic 失败：{reason}\n"), flags
        # run 与 submit 先打出本次的 job 数（run 另逐个列出），再打拒绝运行的那一句
        planned = "plan: 1 job(s)  (default_engine=novaact)\n"
        refused = f"引擎 novaact 的 worker 自述失败，拒绝运行：{reason}\n"
        assert outcome(["run", str(feat), "--no-report"]) == (
            2, "", f"{planned}  - scope='{feat}:3' engine=novaact target=desktop/web scenarios=1\n{refused}")
        assert outcome(["submit", str(feat), "--report-dir", str(tmp_path / "r")]) == (2, "", f"{planned}{refused}")
        rc, out, err = outcome(["plan", str(feat)])
        assert (rc, err) == (0, "（标注降级）引擎 novaact 的能力自述取不到，命中的确定性 step 不按 scope 目标核对、一律标为确定性："
                                f"{reason}\n")
        assert _plan_tree_nodes(out) == _plan_nodes_of_the_one_step(feat)
        rc, out, err = outcome(["list-engines", "--json"])
        assert (rc, err) == (0, "")
        script = str(tmp_path / "fake_worker.py")
        assert json_doc(out) == [
            {"engine": "midscene", "available": True, "cmd": [sys.executable, script, "ok", "midscene"], "cwd": None,
             "source": "env GHERKAI_WORKER_MIDSCENE_CMD", "hint": None, "reason": None},
            {"engine": "novaact", "available": False, "cmd": [sys.executable, script, state, "novaact"], "cwd": None,
             "source": "env GHERKAI_WORKER_NOVAACT_CMD", "hint": None, "reason": reason}]
        rc, out, err = outcome(["doctor", "--json"])
        assert (rc, err) == (0, "")
        row = {(c["section"], c["name"]): c for c in json.loads(out)["checks"]}[("engines", "novaact")]
        launch = " ".join([sys.executable, script, state, "novaact"])
        assert (row["ok"], row["detail"]) == (False, f"{launch}（env GHERKAI_WORKER_NOVAACT_CMD）；{reason}")
        assert [engine for engine, _ in compose._CAPABILITIES_CACHE] == ["midscene"]


# 假 worker 的 caps_astral_pattern 那条确定性 step：模式用代理项区间匹配一个基本平面之外的字符，四个代理项各不成对
_ASTRAL_PATTERN = "^输入表情 (?<e>[\ud800-\udbff][\udc00-\udfff])$"


def test_self_description_whose_pattern_has_lone_surrogates_is_used_at_every_entry(tmp_path, monkeypatch, capsys, worker_env,
                                                                                   inline_children):
    """能力自述合约定，唯一一条确定性 step 的模式里有不成对的代理项（ADR 0036「4.」「回答的读法」条：照常读出，不归取不到）：run 与本机
    submit 的执行前预检通过（run 交给调度、submit 走到启动后台推进进程那一步），plan 照出这条 step 的确定性标注，list-engines 把这个引擎
    记为可用，list-deterministic --json 读回的模式与自述里的相同。整份出口比对。"""
    worker_env("novaact", "caps_astral_pattern")
    worker_env("midscene", "available")
    monkeypatch.chdir(tmp_path)
    feat = tmp_path / "n.feature"
    feat.write_text("@engine:novaact\nFeature: f\n  Scenario: s\n    When 输入表情 x\n", encoding="utf-8")
    scheduled: list[str] = []

    def fake_schedule(run_meta, engines, sink, opts=None, on_job_complete=None, on_event=None):
        scheduled.extend(j.scope_id for j in run_meta.jobs)
        return Execution(run_meta=run_meta, results=tuple(JobResult(job=j, status=Status.PASSED) for j in run_meta.jobs),
                         stopped_by=None, duration_ms=0.0)

    monkeypatch.setattr(m, "schedule", fake_schedule)
    inline_children.popen_error = OSError("测试里不启动后台进程")

    def outcome(argv):
        rc = m.main(argv)
        cap = capsys.readouterr()
        return rc, cap.out, cap.err

    planned = "plan: 1 job(s)  (default_engine=novaact)\n"
    rc, out, err = outcome(["run", str(feat), "--no-report"])
    assert (rc, scheduled) == (0, [f"{feat}:3"]), err
    run_id = re.search(r"run_id=(\S+)", err)[1]  # 每次执行新生成
    assert err == (f"{planned}  - scope='{feat}:3' engine=novaact target=desktop/web scenarios=1\n"
                   f"run_id={run_id}  开始运行：启动 worker 建立AgentCore 云端浏览器会话（将产生 AWS 费用）  max_concurrency=4 "
                   "default_job_timeout=按目标缺省 ...\n")
    assert out == f"\n运行结果  总状态: passed\n├── 总墙钟时长: 0.0s\n└── job '{feat}:3': passed\n"
    assert outcome(["submit", str(feat), "--report-dir", str(tmp_path / "r")]) == (
        2, "", f"{planned}无法启动后台推进进程：测试里不启动后台进程。没有提交。\n")
    rc, out, err = outcome(["plan", str(feat)])
    assert (rc, err) == (0, "")
    assert _plan_tree_nodes(out) == [*_plan_nodes_of_the_one_step(feat)[:3], "[0] When 输入表情 x  ← 确定性: 输入一个表情"]
    rc, out, err = outcome(["list-engines", "--json"])
    assert (rc, err) == (0, "")
    script = str(tmp_path / "fake_worker.py")
    assert json_doc(out) == [
        {"engine": "midscene", "available": True, "cmd": [sys.executable, script, "ok", "midscene"], "cwd": None,
         "source": "env GHERKAI_WORKER_MIDSCENE_CMD", "hint": None, "reason": None},
        {"engine": "novaact", "available": True, "cmd": [sys.executable, script, "caps_astral_pattern", "novaact"], "cwd": None,
         "source": "env GHERKAI_WORKER_NOVAACT_CMD", "hint": None, "reason": None}]
    rc, out, err = outcome(["list-deterministic", "--engine", "novaact", "--json"])
    assert (rc, err) == (0, "")
    assert json_doc(out) == {"engine": "novaact", "deterministic_steps": [
        {"pattern": _ASTRAL_PATTERN, "description": "输入一个表情", "example": "When 输入表情 x",
         "available_targets": [{"device": "desktop", "ui_kinds": ["web"]}]}]}


# 确定性 step 条目形态不对的几份自述（假 worker 的 ENTRIES）：唯一一条条目哪个键、不合哪一条
_ENTRY_PROBLEMS = {
    "entry_no_pattern": "缺 deterministic_steps 第 1 项的 pattern（模式）",
    "entry_numeric_pattern": "deterministic_steps 第 1 项的 pattern（模式）不是字符串",
    "entry_numeric_description": "deterministic_steps 第 1 项的 description（说明）不是字符串",
}


@pytest.mark.parametrize("state", list(_ENTRY_PROBLEMS))
def test_self_description_whose_step_entry_is_malformed_is_out_of_contract(state, tmp_path, monkeypatch, capsys, worker_env):
    """能力自述里一条确定性 step 缺 pattern、pattern 或 description 不是字符串（ADR 0036「5.」`deterministic_steps` 一条）：取到了而不合
    约定、不归取不到，说明点名第几条的哪个键。run、本机 submit、plan（人读与 --json）、list-deterministic（人读与 --json）都以退出码 2
    结束、标准输出为空、不起 job，没有解释器的回溯；list-engines --json 把这个引擎记为不可用、原因是同一句；这份自述不进缓存。"""
    worker_env("novaact", state)
    worker_env("midscene", "available")
    monkeypatch.chdir(tmp_path)
    feat = tmp_path / "n.feature"
    feat.write_text('@engine:novaact\nFeature: f\n  Scenario: s\n    When "做点啥"\n', encoding="utf-8")
    monkeypatch.setattr(m, "schedule", lambda *a, **k: pytest.fail("执行前预检拒绝时不应起 job"))
    with spawns(refuse=_no_background_process):
        reason = f"引擎 novaact 的 worker 的能力自述不合 worker 协议版本 {WORKER_PROTOCOL_VERSION} 的约定：{_ENTRY_PROBLEMS[state]}"
        stopped = f"{reason}。没有用它执行。\n"

        def outcome(argv):
            rc = m.main(argv)
            cap = capsys.readouterr()
            return rc, cap.out, cap.err

        planned = "plan: 1 job(s)  (default_engine=novaact)\n"
        assert outcome(["run", str(feat), "--no-report"]) == (
            2, "", f"{planned}  - scope='{feat}:3' engine=novaact target=desktop/web scenarios=1\n{stopped}")
        assert outcome(["submit", str(feat), "--report-dir", str(tmp_path / "r")]) == (2, "", f"{planned}{stopped}")
        for flags in ((), ("--json",)):
            assert outcome(["plan", str(feat), *flags]) == (2, "", stopped), flags
            assert outcome(["list-deterministic", "--engine", "novaact", *flags]) == (2, "", stopped), flags
        rc, out, err = outcome(["list-engines", "--json"])
        assert (rc, err) == (0, "")
        script = str(tmp_path / "fake_worker.py")
        assert json_doc(out) == [
            {"engine": "midscene", "available": True, "cmd": [sys.executable, script, "ok", "midscene"], "cwd": None,
             "source": "env GHERKAI_WORKER_MIDSCENE_CMD", "hint": None, "reason": None},
            {"engine": "novaact", "available": False, "cmd": [sys.executable, script, state, "novaact"], "cwd": None,
             "source": "env GHERKAI_WORKER_NOVAACT_CMD", "hint": None, "reason": reason}]
        assert [engine for engine, _ in compose._CAPABILITIES_CACHE] == ["midscene"]


# 使用方 steps 目录里一个文件的唯一一条确定性 step 类型不对的四种写法（description 是数字、example 是列表、pattern 是编译好的正则或数字），
# 与本仓库的 Nova worker 加载这个文件时报出的那一句（ValueError 之后的部分）。照现文手写，不取自 worker 一侧的用例
_BADLY_TYPED_REGISTRATIONS = {
    "numeric_description": ('@deterministic(r"^数字说明$", description=5, example="When 数字说明")',
                            "deterministic('^数字说明$') 的 description 不是字符串：description 与 example 都要写成字符串"),
    "list_example": ('@deterministic(r"^列表示例$", description="d", example=["When 列表示例"])',
                     "deterministic('^列表示例$') 的 example 不是字符串：description 与 example 都要写成字符串"),
    "compiled_pattern": ('@deterministic(re.compile(r"^编译好的$"), description="d", example="When 编译好的")',
                         "deterministic(re.compile('^编译好的$')) 的 pattern 不是字符串：模式要写成字符串形式的正则表达式，不传正则对象"),
    "numeric_pattern": ('@deterministic(5, description="d", example="When 5")',
                        "deterministic(5) 的 pattern 不是字符串：模式要写成字符串形式的正则表达式，不传正则对象"),
}


@pytest.mark.parametrize("entry", ["plan", "list-deterministic"])
@pytest.mark.parametrize("registration", list(_BADLY_TYPED_REGISTRATIONS))
def test_step_file_with_a_badly_typed_registration_stops_the_entry_at_loading_the_steps_directory(registration, entry, tmp_path,
                                                                                                  monkeypatch, worker_env):
    """使用方 steps 目录里一条确定性 step 的 description 写成了数字、example 写成了列表、pattern 写成了编译好的正则或数字（ADR 0036「边界与
    互链」节的注册契约一条）：本仓库的 Nova worker 在加载 steps 目录时就拒绝这条注册、以 2 退出，说明点名文件、这条模式（pattern 本身类型
    不对时是它的写法）与不合的那一项，plan 与 list-deterministic 都以退出码 2 结束、标准输出为空，标准错误是各自的前缀接转述 worker 那一句
    的消息，下一行是两种常见成因：拒绝出在加载 steps 目录这一步，不在读能力自述时按条目不合约定拒掉整个引擎，编译好的正则也不让能力自述
    以回溯结束。
    GHERKAI_WORKER_NOVAACT_CMD 直接指向本仓库的 Nova worker 入口（python -m gherkai_worker_novaact），steps 目录在 tmp_path 里。"""
    line, sentence = _BADLY_TYPED_REGISTRATIONS[registration]
    steps = tmp_path / "steps"
    steps.mkdir()
    (steps / "bad.py").write_text(
        f"import re\nfrom gherkai_worker_novaact.deterministic import deterministic\n{line}\ndef h(ctx):\n    pass\n", encoding="utf-8")
    monkeypatch.setenv("GHERKAI_WORKER_NOVAACT_CMD", f"{shlex.quote(sys.executable)} -m gherkai_worker_novaact")
    monkeypatch.chdir(tmp_path)
    (tmp_path / "n.feature").write_text(_NAVIGATION_FEATURE, encoding="utf-8")
    failure = (f"引擎 novaact 的能力自述失败（退出码 2）：worker: steps 文件加载失败：{tmp_path.resolve() / 'steps' / 'bad.py'}：ValueError: "
               f"{sentence}")
    prefix = {"plan": "引擎 novaact 的 worker 自述失败，plan 拒绝出结果：", "list-deterministic": "list-deterministic 失败："}[entry]
    assert cli_exit([*_STOPPING_ENTRIES[entry], "--steps-dir", str(steps)]) == Exit(2, "", f"{prefix}{failure}\n{_CAUSES_LINE}\n")


# 使用方 steps 目录里一条注册没有给出元数据的四种写法：省略 example、省略 description、两项都省略、example 给空串（ADR 0036「边界与
# 互链」节的注册契约一条：「缺」指没有给出或是空串）。四种在本仓库的 Nova worker 上说的是同一句（ValueError 之后的部分），照现文手写
_MISSING_METADATA_REGISTRATIONS = {
    "omitted_example": "@deterministic(r\"^打开'设置'页$\", description=\"打开设置页\")",
    "omitted_description": "@deterministic(r\"^打开'设置'页$\", example=\"Given 打开'设置'页\")",
    "omitted_both": "@deterministic(r\"^打开'设置'页$\")",
    "empty_example": "@deterministic(r\"^打开'设置'页$\", description=\"打开设置页\", example=\"\")",
}


@pytest.mark.parametrize("entry", ["plan", "list-deterministic"])
@pytest.mark.parametrize("registration", list(_MISSING_METADATA_REGISTRATIONS))
def test_step_file_with_a_registration_missing_its_metadata_stops_the_entry_with_the_missing_sentence(registration, entry, tmp_path,
                                                                                                    monkeypatch, worker_env):
    """使用方 steps 目录里一条确定性 step 省略了 example、省略了 description、两项都省略，或 example 给了空串：本仓库的 Nova worker 在
    加载 steps 目录时以 2 退出，说的是缺元数据的那一句（点名文件与这条模式），四种写法逐字相同、不带解释器报缺参数的原话；plan 与
    list-deterministic 都以退出码 2 结束、标准输出为空，标准错误是各自的前缀接转述 worker 那一句的消息，下一行是两种常见成因。
    GHERKAI_WORKER_NOVAACT_CMD 直接指向本仓库的 Nova worker 入口（python -m gherkai_worker_novaact），steps 目录在 tmp_path 里。"""
    steps = tmp_path / "steps"
    steps.mkdir()
    (steps / "bad.py").write_text("from gherkai_worker_novaact.deterministic import deterministic\n"
                                  f"{_MISSING_METADATA_REGISTRATIONS[registration]}\ndef h(ctx):\n    pass\n", encoding="utf-8")
    monkeypatch.setenv("GHERKAI_WORKER_NOVAACT_CMD", f"{shlex.quote(sys.executable)} -m gherkai_worker_novaact")
    monkeypatch.chdir(tmp_path)
    (tmp_path / "n.feature").write_text(_NAVIGATION_FEATURE, encoding="utf-8")
    failure = (f"引擎 novaact 的能力自述失败（退出码 2）：worker: steps 文件加载失败：{tmp_path.resolve() / 'steps' / 'bad.py'}：ValueError: "
               "deterministic(\"^打开'设置'页$\") 注册缺 description/example：两者必填——缺了这条 step 不会出现在能力清单里，"
               "feature 作者发现不了它")
    prefix = {"plan": "引擎 novaact 的 worker 自述失败，plan 拒绝出结果：", "list-deterministic": "list-deterministic 失败："}[entry]
    assert cli_exit([*_STOPPING_ENTRIES[entry], "--steps-dir", str(steps)]) == Exit(2, "", f"{prefix}{failure}\n{_CAUSES_LINE}\n")


@pytest.mark.parametrize("state, said", [
    ("match_long_integer", "有位数超出可读范围的整数：「[" + "1" * 199 + "」"),
    ("match_overflowing_number", "有超出双精度浮点数范围的数字：「[1e400]」"),
])
def test_match_answer_with_a_number_that_cannot_be_read_degrades_plan(state, said, tmp_path, monkeypatch, capsys, worker_env):
    """能力自述合约定，匹配查询的回答里有位数超出可读范围的整数，或有按双精度读成无穷的数字（ADR 0036「4.」「回答的读法」）：读不成，与 NaN
    一类字面量同归取不到，plan 以 0 结束、这个引擎的 step 没有标注，标准错误恰是那一句降级警告、照实写是哪一种，不说成非 JSON。"""
    worker_env("novaact", state)
    monkeypatch.chdir(tmp_path)
    feat = tmp_path / "n.feature"
    feat.write_text('@engine:novaact\nFeature: f\n  Scenario: s\n    When "做点啥"\n', encoding="utf-8")
    rc = m.main(["plan", str(feat)])
    cap = capsys.readouterr()
    assert (rc, cap.err) == (0, "（标注降级）引擎 novaact 的确定性命中查询失败，该引擎 step 无派发标注：引擎 novaact 的确定性 step 查询输出里"
                                f"{said}\n")
    assert _plan_tree_nodes(cap.out) == _plan_nodes_of_the_one_step(feat)  # 那一步不带标注


def test_match_answer_whose_description_has_a_lone_surrogate_is_annotated(tmp_path, monkeypatch, capsys, worker_env):
    """匹配查询的回答里命中的 description 有不成对的代理项（ADR 0036「4.」「回答的读法」：照常读出）：plan 以 0 结束、照出这一步的确定性
    标注，那个字符写成 `\\udc00` 这样的转义（ADR 0041 决策三「写不出的字符」条）；--json 的输出读回的 description 与回答里的相同。"""
    worker_env("novaact", "match_lone_surrogate")
    monkeypatch.chdir(tmp_path)
    feat = tmp_path / "n.feature"
    feat.write_text('@engine:novaact\nFeature: f\n  Scenario: s\n    When "做点啥"\n', encoding="utf-8")
    assert m.main(["plan", str(feat)]) == 0
    cap = capsys.readouterr()
    assert cap.err == ""
    assert _plan_tree_nodes(cap.out) == [*_plan_nodes_of_the_one_step(feat)[:3], '[0] When "做点啥"  ← 确定性: \\udc00 结尾']
    assert m.main(["plan", str(feat), "--json"]) == 0
    cap = capsys.readouterr()
    assert cap.err == ""
    step = json.loads(cap.out)["jobs"][0]["scenarios"][0]["steps"][0]
    assert step["deterministic"] == {"pattern": "^x$", "description": "\udc00 结尾"}


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
def test_match_answer_that_is_not_standard_json_degrades_plan(literal, tmp_path, monkeypatch, worker_env, relaying_worker):
    """能力自述由本仓库的 Nova worker 回答（合约定），匹配查询的回答只是 NaN、Infinity 或 -Infinity 加一个换行（不属标准 JSON，按输出
    不是合法 JSON 处理）：匹配查询取不到，plan 以 0 结束、那一步没有标注，标准错误恰是那一句降级警告，写明读到的是哪一个，再附输出的
    开头（ADR 0036「4.」「回答的读法」）。"""
    asked = relaying_worker(match_steps=(f"{literal}\n".encode(), b"", 0))
    got = cli_exit(["plan", "n.feature"])
    assert (got.code, parse_output(got.out), got.err, asked()) == (
        0, _plan_tree(_NAVIGATION_STEP),
        f"{_MATCH_DEGRADED}引擎 novaact 的确定性 step 查询输出非 JSON（其中的 {literal} 不属标准 JSON）：「{literal}」\n",
        [["--capabilities"], ["--match-steps"]])


@pytest.mark.parametrize("output, head", [
    (b"Traceback (most recent call last):\n\tboom\n", "Traceback (most recent call last):\\n\\tboom"),
    ("first\u2028second\u2029third\x85fourth".encode(), "first\\u2028second\\u2029third\\x85fourth"),
    ("错".encode() * 67 + b"tail", "错" * 66),
    (b"x" * 200 + b"tail", "x" * 200),
], ids=["several-lines", "unicode-line-separators", "cut-inside-a-character", "cut-after-200-bytes"])
def test_listing_quotes_the_head_of_a_self_description_that_is_not_json_as_one_line_of_text(output, head, tmp_path, monkeypatch,
                                                                                            worker_env, relaying_worker):
    """替身 worker 的 --capabilities 输出是 UTF-8 文本而不是合法 JSON（ADR 0036「5.」末段）：list-deterministic 以退出码 2 结束、标准输出
    为空，标准错误恰是一行，附带的输出开头是解码之后的文字、前后用「」括起：中间的换行与制表符、Unicode 的行分隔符与段落分隔符、别的
    控制字符写成看得见的转义；截取前 200 个字节（200 个 x 之后接 tail 时恰是 200 个 x）、截在字符边界上（67 个三字节的汉字共 201 个字节，
    第 67 个整个不显示）；末尾的换行不进括号。输出不是 UTF-8 的情形见 test_worker_output_that_is_not_utf8_is_said_to_be_not_utf8_text。"""
    asked = relaying_worker(capabilities=(output, b"", 0))
    got = cli_exit(["list-deterministic", "--engine", "novaact"])
    assert (got, asked()) == (Exit(2, "", f"list-deterministic 失败：引擎 novaact 的能力自述输出非 JSON：「{head}」\n"),
                              [["--capabilities"]])


# 替身 worker 写出的一段不是 UTF-8 的输出（0xff、0xfe 两个字节之后接「 not utf-8」与换行），与取不到的那一句里附带的开头：解不了的字节换成
# 替换符，末尾的换行不进括号
_NOT_UTF8_OUTPUT = b"\xff\xfe not utf-8\n"
_CAPABILITIES_NOT_UTF8 = "引擎 novaact 的能力自述输出不是 UTF-8 编码的文本：「\ufffd\ufffd not utf-8」"


@pytest.mark.parametrize("answering, entry", [
    ("capabilities", "run"), ("capabilities", "plan"), ("capabilities", "list-engines --json"), ("capabilities", "list-deterministic"),
    ("match-steps", "plan"),
], ids=["capabilities-run", "capabilities-plan", "capabilities-list_engines_json", "capabilities-list_deterministic", "match_steps-plan"])
def test_worker_output_that_is_not_utf8_is_said_to_be_not_utf8_text(answering, entry, tmp_path, monkeypatch, worker_env, relaying_worker):
    """替身 worker 的一个入口以 0 退出、标准输出是一段不是 UTF-8 的字节，另一个入口由本仓库的 Nova worker 回答（ADR 0037 决策 7「标准 JSON」
    条：说明照实写是哪一种）：说明说输出不是 UTF-8 编码的文本、附带解码之后的开头，不说成非 JSON，不带解码器的原话；仍归取不到。
    --capabilities 这样回答时：run 与 list-deterministic 以退出码 2 结束、标准输出为空，标准错误是各自的前缀接这一句（run 之前是 plan 的
    进度行）；plan 只降级按 scope 目标核对这一步，以退出码 0 结束、那一步仍带「← 确定性」标注，标准错误恰是一句降级警告；list-engines
    --json 以 0 结束，把 novaact 记为不可用、原因是这一句（midscene 没有定位到）。--match-steps 这样回答时 plan 以 0 结束、那一步没有
    标注，标准错误恰是匹配查询取不到的那一句降级警告。替身收到的调用序列整份比对。"""
    answer = (_NOT_UTF8_OUTPUT, b"", 0)
    asked = relaying_worker(**{answering.replace("-", "_"): answer})
    script = str(tmp_path / "relaying-worker" / "worker.py")
    argv = ["list-engines", "--json"] if entry == "list-engines --json" else _STOPPING_ENTRIES[entry]
    got = cli_exit(argv)
    caps_then_match = [["--capabilities"], ["--match-steps"]]
    expected = {
        ("capabilities", "run"): (2, [], f"{_RUN_PROGRESS}引擎 novaact 的 worker 自述失败，拒绝运行：{_CAPABILITIES_NOT_UTF8}\n",
                                  [["--capabilities"]]),
        ("capabilities", "plan"): (0, _plan_tree(_NAVIGATION_HIT), f"{_TARGET_CHECK_DEGRADED}{_CAPABILITIES_NOT_UTF8}\n", caps_then_match),
        ("capabilities", "list-engines --json"): (0, [
            {"engine": "midscene", "available": False, "cmd": None, "cwd": None, "source": None, "hint": _NOT_FOUND_HINTS["midscene"],
             "reason": None},
            {"engine": "novaact", "available": False, "cmd": [sys.executable, script], "cwd": None, "source": "env GHERKAI_WORKER_NOVAACT_CMD",
             "hint": None, "reason": _CAPABILITIES_NOT_UTF8}], "", [["--capabilities"]]),
        ("capabilities", "list-deterministic"): (2, [], f"list-deterministic 失败：{_CAPABILITIES_NOT_UTF8}\n", [["--capabilities"]]),
        ("match-steps", "plan"): (0, _plan_tree(_NAVIGATION_STEP),
                                  f"{_MATCH_DEGRADED}引擎 novaact 的确定性 step 查询输出不是 UTF-8 编码的文本：「\ufffd\ufffd not utf-8」\n",
                                  caps_then_match),
    }[(answering, entry)]
    out = json.loads(got.out) if entry == "list-engines --json" else parse_output(got.out)
    assert (got.code, out, got.err, asked()) == expected


def test_plan_quotes_the_head_of_a_match_answer_that_is_not_json_as_one_line_of_text(tmp_path, monkeypatch, worker_env, relaying_worker):
    """能力自述由本仓库的 Nova worker 回答（合约定），匹配查询的回答是 first、U+2028、second、U+2029、third、U+0085、fourth（不是 JSON）：
    plan 以 0 结束、那一步没有标注，标准错误恰是匹配查询取不到的那一句降级警告，附带的输出开头里行分隔符、段落分隔符与控制字符写成
    看得见的转义，整句是一行（ADR 0036「4.」「5.」末段）。"""
    asked = relaying_worker(match_steps=("first\u2028second\u2029third\x85fourth".encode(), b"", 0))
    got = cli_exit(["plan", "n.feature"])
    assert (got.code, parse_output(got.out), got.err, asked()) == (
        0, _plan_tree(_NAVIGATION_STEP),
        f"{_MATCH_DEGRADED}引擎 novaact 的确定性 step 查询输出非 JSON：「first\\u2028second\\u2029third\\x85fourth」\n",
        [["--capabilities"], ["--match-steps"]])


@pytest.mark.parametrize("state, problem", [
    ("match_object", "输出不是 JSON 数组"), ("match_too_few", "给出 0 条回答，查询的 step 有 1 条"),
    ("match_string_item", "的第 1 条回答不是 JSON 对象或 null"),
    ("match_pattern_list", "的第 1 条回答的 pattern 不是字符串"),
    ("match_keywords_string", "的第 1 条回答的 keywords 不是字符串数组"),
    ("match_unknown_shape", "的第 1 条回答不带 pattern、conflict、keyword_mismatch 中的任何一个键"),
    ("match_conflict_and_pattern_list", "的第 1 条回答的 pattern 不是字符串"),
])
@pytest.mark.parametrize("as_json", [False, True], ids=["text", "json"])
def test_match_answer_out_of_contract_ends_plan_with_exit_2(state, problem, as_json, tmp_path, monkeypatch, worker_env):
    """能力自述合约定，匹配查询的回答解析得出而不合约定（不是逐条对应的数组，或一条回答不是三种命中结果之一）：回答取到了而不合约定，
    plan 不降级、以退出码 2 结束，标准输出为空，标准错误恰是一行、写明是哪一处；人读与 --json 两种形态相同（ADR 0036「4.」「回答的读法」）。"""
    worker_env("novaact", state)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "n.feature").write_text('@engine:novaact\nFeature: f\n  Scenario: s\n    When "做点啥"\n', encoding="utf-8")
    got = cli_exit(["plan", "n.feature", *(["--json"] if as_json else [])])
    assert got == Exit(2, "", f"向引擎 worker 查询确定性 step 失败，plan 拒绝出结果：引擎 novaact 的确定性 step 查询{problem}\n")


@pytest.mark.parametrize("as_json", [False, True], ids=["text", "json"])
def test_plan_takes_only_the_keys_of_a_hit_from_the_match_answer(as_json, tmp_path, monkeypatch, capsys, worker_env):
    """一条命中的回答里多出的键不带进 plan 的结果（不认识的键忽略，ADR 0036「4.」「回答的读法」）：worker 多给了 `requires`（这个键由
    命令行工具按 scope 的目标补上，不取自回答）与一个不认识的键，plan 照常以退出码 0 结束；--json 里这条 step 的 deterministic 只有
    命中的两个键，人读形态的标注不带运行期前提的半句。"""
    worker_env("novaact", "match_hit_with_extra_keys")
    monkeypatch.chdir(tmp_path)
    feat = tmp_path / "n.feature"
    feat.write_text('@engine:novaact\nFeature: f\n  Scenario: s\n    When "做点啥"\n', encoding="utf-8")
    assert m.main(["plan", str(feat), *(["--json"] if as_json else [])]) == 0
    cap = capsys.readouterr()
    assert cap.err == ""
    if as_json:
        step = json.loads(cap.out)["jobs"][0]["scenarios"][0]["steps"][0]
        assert step["deterministic"] == {"pattern": "^x$", "description": "d"}
    else:
        marked = [line for line in cap.out.splitlines() if "← 确定性" in line]
        assert len(marked) == 1 and marked[0].endswith("← 确定性: d"), cap.out


def test_plan_relays_the_match_query_refusal_without_a_trailing_blank_line(tmp_path, monkeypatch, worker_env):
    """能力自述合约定，worker 拒绝匹配查询的输入（stderr 一句、以换行结尾，以 2 退出）：plan 以退出码 2 结束、不降级，标准错误恰是
    转述 worker 那一句的一行——worker 报错末尾的换行不进转述，那一行之后没有空行（ADR 0036「4.」）。"""
    worker_env("novaact", "match_rejects")
    monkeypatch.chdir(tmp_path)
    (tmp_path / "n.feature").write_text('@engine:novaact\nFeature: f\n  Scenario: s\n    When "做点啥"\n', encoding="utf-8")
    got = cli_exit(["plan", "n.feature"])
    # 假 worker 写的那一句里的协议版本取命令行工具的常量（现为 2，core/tests/test_wire.py 另核它与字面量 2 相等），转述照它原样
    sentence = f"worker: 匹配查询的输入不合这个 worker 的 worker 协议版本 {WORKER_PROTOCOL_VERSION} 的形态，没有回答。"
    assert got == Exit(2, "", "向引擎 worker 查询确定性 step 失败，plan 拒绝出结果（否则标注静默缺失，即定制 step 被悄悄换成 AI）："
                              f"引擎 novaact 的确定性 step 查询失败（退出码 2）：{sentence}\n")


@pytest.mark.parametrize("kind, form", [("not-found", "human"), ("override-unparsable", "human"), ("override-unparsable", "json")])
def test_doctor_tail_line_follows_the_kind_of_miss_not_its_wording(kind, form, tmp_path, monkeypatch, worker_env):
    """点名一行点不点名一个没有定位到的引擎，看定位链给的是哪一类结果（四级全 miss 不点名、第 1 级解析不了点名），不看指引的文字：
    novaact 的定位链替身抛出的类与指引文字交叉着取（四级全 miss 配解析不了的那句、解析不了配未找到），按文字判断的实现在两格里都给出
    相反的结果。引擎行的说明就是那一句指引；--json 不为这一类另加键。三格都比整份出口。"""
    worker_env("midscene", "available")
    monkeypatch.chdir(tmp_path)
    real = compose.resolve_worker_cmd
    if kind == "not-found":
        raised, hint, tail = compose.WorkerNotFoundError, "env GHERKAI_WORKER_NOVAACT_CMD 的值无法解析", [_DOCTOR_PASSED]
    else:
        raised, hint, tail = compose.WorkerOverrideUnparsableError, "未找到", [_NAMES_NOVAACT, _DOCTOR_PASSED]

    def locate(engine, *, version):
        if engine != "novaact":
            return real(engine, version=version)
        raise raised(engine, hint)

    monkeypatch.setattr(compose, "resolve_worker_cmd", locate)
    rows = _rows_with_midscene_available(tmp_path, ("-", "engines.novaact", False, hint))
    if form == "json":
        got = cli_exit(["doctor", "--json"])
        assert (got.code, json_doc(got.out), got.err) == (0, _doc(rows, True), "")
    else:
        got = cli_exit(["doctor"])
        assert (got.code, parse_output(got.out), got.err) == (0, _human(rows, *tail), "")


# steps 目录有误时那一句说明在「<来源>='<路径>' 」之后的部分（ADR 0037 决策 4「加载失败 fail-loud」）。照现文手写，期望不取自生产代码
_STEPS_DIR_NOT_A_DIRECTORY = "不是目录：其中的确定性 step 一条都加载不了。静默跳过等于把这些 step 悄悄换成 AI 判定（可能假绿），故拒绝运行"
# list-engines 读项目配置文件那一层的几种输入：当前目录 proj 下 gherkai.toml 的 [common] 写的那一行（None 为不建这个文件），与
# list-engines 之后的参数（{tmp} 是用例的临时目录）
_CONFIG_INPUTS = {
    "config-steps-dir": ('steps-dir = "my-steps"', ["--json"]),
    "option-over-config": ('steps-dir = "my-steps"', ["--json", "--steps-dir", "{tmp}/other-steps"]),
    "config-steps-dir-missing-json": ('steps-dir = "gone"', ["--json"]),
    "config-steps-dir-missing-human": ('steps-dir = "gone"', []),
    "unknown-key": ("no-such-key = 1", ["--json"]),
    "config-file-missing": (None, ["--json", "--config", "{tmp}/nope.toml"]),
}


@pytest.mark.parametrize("given", list(_CONFIG_INPUTS))
def test_list_engines_reads_the_project_config_and_steps_dir(given, tmp_path, monkeypatch, worker_env):
    """list-engines 读项目配置文件，steps 目录与 doctor 由同一处解析（ADR 0053 决策 1、2：选项 > 环境变量 > 配置文件 > ./steps，配置文件里
    的路径相对它所在的目录）。novaact 经覆写指向正常的 worker，midscene 没装，环境里没有 GHERKAI_STEPS_DIR：
    - 配置文件给的 steps-dir、或另给的 --steps-dir 是存在的目录：以退出码 0 结束，--json 是两项的整份文档；起的子进程只有 novaact 的
      --capabilities 一次，带的 GHERKAI_STEPS_DIR 是按取值顺序选中的那个目录解析之后的绝对路径；
    - 配置文件给的 steps-dir 不是目录（--json 与人读两种形态）、配置文件有不认识的键、--config 指向的文件不存在：在入口以退出码 2 结束，
      标准输出为空，标准错误是点名配置文件（或 --config 给的路径）解析之后的绝对路径的一句，一个子进程也没有起。
    退出码、标准输出（--json 恰是一份文档加一个换行，按值连同类型比）、标准错误与起的子进程都整份比对，期望照输入手写。"""
    worker_env("novaact", "available")
    proj = tmp_path / "proj"
    (proj / "my-steps").mkdir(parents=True)
    (tmp_path / "other-steps").mkdir()
    monkeypatch.chdir(proj)
    line, args = _CONFIG_INPUTS[given]
    if line is not None:
        (proj / "gherkai.toml").write_text(f"[common]\n{line}\n", encoding="utf-8")
    with spawns() as spawned:
        got = cli_exit(["list-engines", *(a.format(tmp=tmp_path) for a in args)])
        if given in ("config-steps-dir", "option-over-config"):
            steps = proj / "my-steps" if given == "config-steps-dir" else tmp_path / "other-steps"
            assert (got.code, json_doc(got.out), got.err, _launched(spawned)) == (
                0, [_listed_engine(tmp_path, "midscene", "missing"), _listed_engine(tmp_path, "novaact", "available")], "",
                [(_capabilities_spawn(tmp_path, "novaact", "available"), str(steps.resolve()))])
            return
        toml = (proj / "gherkai.toml").resolve()
        err = {"config-steps-dir-missing-json": f"配置文件 {toml} 的 steps-dir='{(proj / 'gone').resolve()}' {_STEPS_DIR_NOT_A_DIRECTORY}",
               "config-steps-dir-missing-human": f"配置文件 {toml} 的 steps-dir='{(proj / 'gone').resolve()}' {_STEPS_DIR_NOT_A_DIRECTORY}",
               "unknown-key": f"配置文件 {toml} 的 [common] 里有不认识的键 no-such-key；可用的键：assertion-votes、backend、default-engine、"
                              "default-job-timeout、expose-local、grace、max-concurrency、profile、region、report-dir、steps-dir、tunnel",
               "config-file-missing": f"配置文件 {(tmp_path / 'nope.toml').resolve()} 不存在或不是文件（来自 --config）"}[given]
        assert (got, _launched(spawned)) == (Exit(2, "", f"{err}\n"), [])


# 没有定位到的引擎的处置指引（ADR 0041 决策三 list-engines 一条）：两条出路——安装的命令，与用环境变量显式指向 worker 的办法，变量名
# 是这个引擎自己的。照现文手写，期望不取自生产代码
_NOT_FOUND_HINTS = {
    "novaact": "引擎 novaact 的 worker 运行时未找到。装法：uv tool install 'gherkai[local]'（worker 与 CLI 同一个 venv，离线可用）；"
               "或用 env GHERKAI_WORKER_NOVAACT_CMD（+ 可选 GHERKAI_WORKER_NOVAACT_CWD）显式指向自建/仓库内 worker",
    "midscene": "引擎 midscene 的 worker 运行时未找到。装法：npm i -g @gherkai/worker-midscene（需 Node ≥ 22）；"
                "或用 env GHERKAI_WORKER_MIDSCENE_CMD（+ 可选 GHERKAI_WORKER_MIDSCENE_CWD）显式指向自建/仓库内 worker",
}


def _listed_engine(tmp_path: Path, engine: str, mode: str) -> dict:
    """`worker_env` 按 mode 摆好的一个引擎在 list-engines --json 里应得的一项：拉起命令是那个假 worker（显式覆写）；协议版本 1 的与以
    退出码 3 结束的不可用、写原因（后者是 worker 的报错接两种常见成因），没有定位到的写处置指引。"""
    if mode == "missing":
        return {"engine": engine, "available": False, "cmd": None, "cwd": None, "source": None, "hint": _NOT_FOUND_HINTS[engine],
                "reason": None}
    cmd = [sys.executable, str(tmp_path / "fake_worker.py"), "ok" if mode == "available" else mode, engine]
    reason = {"available": None,
              "mismatch": f"引擎 {engine} 的 worker（{' '.join(cmd)}）报出的 worker 协议版本是 1，本机 gherkai 1.5.0 是 2",
              "nonzero": f"引擎 {engine} 的能力自述失败（退出码 3）：unrecognized arguments: --capabilities{_CAUSES_LINE}"}[mode]
    return {"engine": engine, "available": mode == "available", "cmd": cmd, "cwd": None,
            "source": f"env GHERKAI_WORKER_{engine.upper()}_CMD", "hint": None, "reason": reason}


@pytest.mark.parametrize("nova, mid", [("available", "mismatch"), ("mismatch", "missing"), ("missing", "available"),
                                       ("nonzero", "missing"), ("missing", "missing")])
def test_list_engines_human_table_shows_each_state_with_its_reason_or_hint(nova, mid, tmp_path, monkeypatch, worker_env):
    """人读形态每个引擎恰好一行、三种状态之一：可用的说明列是「-」，不可用的写原因（与 --json 的 reason 同一句：协议版本不同，或 worker
    被问能力自述时以退出码 3 结束），没有定位到的写处置指引（两个引擎各有一格，两个都没装时两格同在：安装的命令，与用这个引擎自己的
    环境变量显式指向 worker）；退出码 0，标准错误为空。两种形态都整份比对：人读形态是说明行与解析出的整张表，--json 是整个标准输出
    读出的那一份文档（文档之后只有一个换行，按值连同类型比，布尔与 null 分得开）；期望按摆好的状态手写（拉起命令按假 worker 的
    路径拼出）。"""
    worker_env("novaact", nova)
    worker_env("midscene", mid)
    monkeypatch.chdir(tmp_path)
    expected = [_listed_engine(tmp_path, "midscene", mid), _listed_engine(tmp_path, "novaact", nova)]

    got = cli_exit(["list-engines", "--json"])
    assert (got.code, json_doc(got.out), got.err) == (0, expected, "")

    rows = [[e["engine"], "可用" if e["available"] else ("未定位到" if e["cmd"] is None else "不可用"),
             " ".join(e["cmd"]) if e["cmd"] else "-", e["source"] or "-", "-" if e["available"] else (e["reason"] or e["hint"])]
            for e in expected]
    got = cli_exit(["list-engines"])
    assert (got.code, parse_output(got.out), got.err) == (
        0, ["本机各引擎能否使用（找到 worker 之后各问一次能力自述）：", Table(["引擎", "状态", "拉起命令", "来源", "说明"], rows)], "")


# 照抄安装命令时 shell 怎样分词：在命令之前加上这一段，各个词逐行打印出来，命令里的程序不执行
_PRINT_WORDS = "printf '%s\\n' "
# 把 npm 之后的各词交给 npm 自带的命令行解析器（@npmcli/config 读命令行，lib/utils/cmd-list.js 的 deref 把命令的缩写展开成全名），只解析、
# 不执行。argv[2] 是 npm 的安装目录，argv[3] 是各词（JSON）；打印解析出的命令、位置参数与命令行上设定的各选项。@npmcli/config 按 Node 的
# 模块查找规则从 npm 的安装目录找起，不假定它就在那个目录的 node_modules 之下。argv[2] 不是 npm 的安装目录、或找不到这几个模块时，打印
# 找不到的是哪一个，以 _NPM_PARSER_MISSING（78）退出，不解析
_NPM_PARSE = r"""
const path = require('path')
const [npm, words] = [process.argv[2], JSON.parse(process.argv[3])]
let Config, definitions, shorthands, flatten, deref
try {
  if (require(path.join(npm, 'package.json')).name !== 'npm') {
    throw Object.assign(new Error(`${npm} 不是 npm 的安装目录`), { code: 'MODULE_NOT_FOUND' })
  }
  const config = require.resolve('@npmcli/config', { paths: [npm] })
  Config = require(config)
  ;({ definitions, shorthands, flatten } = require(path.join(path.dirname(config), 'definitions')))
  ;({ deref } = require(path.join(npm, 'lib', 'utils', 'cmd-list.js')))
} catch (e) {
  if (e.code !== 'MODULE_NOT_FOUND') throw e
  console.log(e.message.split('\n')[0])
  process.exit(78)
}
const conf = new Config({ npmPath: npm, definitions, shorthands, flatten, argv: [process.execPath, 'npm', ...words], warn: false })
conf.loadCLI()
const [command, ...args] = conf.parsedArgv.remain
console.log(JSON.stringify({ command: deref(command) ?? null, args, cli: conf.data.get('cli').data }))
"""
_NPM_PARSER_MISSING = 78  # 上面那段脚本里 process.exit 的值
# 两条安装命令按 shell 分词应得的各词
_INSTALL_WORDS = {"novaact": ["uv", "tool", "install", "gherkai[local]"], "midscene": ["npm", "i", "-g", "@gherkai/worker-midscene"]}


@pytest.mark.parametrize("engine, parser", [("novaact", "sh"), ("novaact", "zsh"), ("novaact", "uv"),
                                            ("midscene", "sh"), ("midscene", "zsh"), ("midscene", "npm")])
def test_install_command_in_the_hint_is_parsed_as_an_install_where_it_is_pasted(engine, parser, tmp_path, monkeypatch,
                                                                                  worker_env):
    """两个引擎都没装时，list-engines 人读表说明格里「装法：」之后的那条命令照抄执行时被解析成安装（ADR 0037 决策 3「miss 语义」条的处置
    指引）。交 sh 与 zsh 分词，得到程序名、子命令与包这几个词（不带引号的 gherkai[local] 在 zsh 下按通配符展开、报错且不执行）；再把
    分词结果交给那个程序自己的命令行解析器，只解析、不安装：uv 追加 --help，结果与 uv tool install --help 相同，即解析为 tool install
    子命令（多出位置参数或不认识的选项时它以退出码 2 结束）；npm 交它自带的解析器，解析为 install 命令，位置参数只有这个包，命令行上
    设定的选项只有 global。各步的退出码、标准输出与标准错误都整份比对。本机没有 zsh、uv 或 npm，或者本机 npm 的安装目录里找不到它自带的
    命令行解析器时，这一格跳过。"""
    monkeypatch.chdir(tmp_path)
    table = parse_output(cli_exit(["list-engines"]).out)[1]
    command = {row[0]: row[4] for row in table.rows}[engine].partition("装法：")[2].partition("（")[0]
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path)}
    if parser in ("sh", "zsh"):
        shell = ["/bin/sh"] if parser == "sh" else [_which("zsh"), "-f"]
        if shell[0] is None:
            pytest.skip("本机没有 zsh，这一格不执行")
        got = process_exit([*shell, "-c", _PRINT_WORDS + command], env=env, cwd=tmp_path)
        assert got == WorkerExit(0, "".join(f"{word}\n" for word in _INSTALL_WORDS[engine]), "")
        return
    words = process_exit(["/bin/sh", "-c", _PRINT_WORDS + command], env=env, cwd=tmp_path).out.splitlines()
    if parser == "uv":
        uv = _which("uv")
        if uv is None:
            pytest.skip("本机没有 uv，这一格不执行")
        env.update(UV_OFFLINE="1", UV_NO_CONFIG="1")
        want = process_exit([uv, "tool", "install", "--help"], env=env, cwd=tmp_path)
        assert (want.code, want.err) == (0, "")  # 这台机器上的 uv 有 tool install 子命令
        got = process_exit([uv, *words[1:], "--help"], env=env, cwd=tmp_path) if words[:1] == ["uv"] else None
        assert (words[:1], got) == (["uv"], want)
        return
    npm, node = _which("npm"), _which("node")
    if npm is None or node is None:
        pytest.skip("本机没有 npm，这一格不执行")
    assert words[:1] == ["npm"]
    script = tmp_path / "npm_parse.cjs"
    script.write_text(_NPM_PARSE, encoding="utf-8")
    npm_root = Path(os.path.realpath(npm)).parents[1]  # <npm 的安装目录>/bin/npm-cli.js
    got = process_exit([node, str(script), str(npm_root), json.dumps(words[1:])], env=env, cwd=tmp_path)
    if got.code == _NPM_PARSER_MISSING:
        pytest.skip(f"本机 npm 的安装目录里找不到它自带的命令行解析器（{got.out.strip()}），这一格不执行")
    assert got == WorkerExit(0, '{"command":"install","args":["@gherkai/worker-midscene"],"cli":{"global":true}}\n', "")


def _mixed_feature(tmp_path: Path) -> Path:
    feat = tmp_path / "mixed.feature"
    feat.write_text('Feature: mixed\n  @engine:midscene\n  Scenario: a\n    When "做点啥"\n'
                    '  @engine:novaact\n  Scenario: b\n    When "做点啥"\n', encoding="utf-8")
    return feat


def _launched(spawned: list[Spawn]) -> list[tuple[list[str], str | None]]:
    """`spawns()` 记下的各次起进程按先后取两项：参数，与子进程环境里的 GHERKAI_STEPS_DIR（没有这一项时为 None；没有给出环境时看的是
    继承来的那一份）。拉起 worker（能力自述、匹配查询、job 模式）与本机 submit 的后台推进进程都在其中；后台进程命令行里回报描述符的号
    每次不同，写成 `<号>`（见 `_background_args`）。"""
    return [(_report_fd_as_shape(spawn.args), (spawn.env or {}).get("GHERKAI_STEPS_DIR")) for spawn in spawned]


def _report_fd_as_shape(args: list[str]) -> list[str]:
    at = args.index("--report-fd") + 1 if background_entry(args) is not None and "--report-fd" in args else None
    if at is None or not args[at:at + 1] or not args[at].isdigit():
        return args
    return [*args[:at], "<号>", *args[at + 1:]]


def _background_args(entry: str) -> list[str]:
    """本机 submit 起后台进程的命令行（`_launched` 的写法）：以 -P 执行本解释器的 gherkai_cli 模块，入口与回报描述符。"""
    return [sys.executable, "-P", "-m", "gherkai_cli", entry, "--report-fd", "<号>"]


# worker_env 按 mode 摆好的一个引擎被问能力自述时起的子进程的命令行
def _capabilities_spawn(tmp_path: Path, engine: str, mode: str) -> list[str]:
    worker_mode = "ok" if mode in ("available", "timeout_bad") else mode
    return [sys.executable, str(tmp_path / "fake_worker.py"), worker_mode, engine, "--capabilities"]


def _mixed_refusals(tmp_path: Path, nova: str, mid: str | None, *, outcome: str) -> str:
    """mixed.feature 用到的两个引擎按 worker_env 的状态被拒绝时，各被拒绝引擎的说明按引擎名的次序连成的整段标准错误（不含 plan 的
    进度行）。outcome 是 novaact 以非零退出时前缀里命令怎样结束的那半句。midscene 没有定位到只在执行前预检里算被拒绝；plan 对它降级、
    不出说明，这时调用方把 mid 传成 None。"""
    text = ""
    if mid == "mismatch":
        text += (f"引擎 midscene 的 worker（{sys.executable} {tmp_path / 'fake_worker.py'} mismatch midscene）报出的 worker 协议版本是 1，"
                 f"本机 gherkai 1.5.0 是 2，没有用它执行。数据版本相同的两方才能一起使用。\n")
    elif mid == "missing":
        text += f"引擎运行时缺失，拒绝运行：{_NOT_FOUND_HINTS['midscene']}\n"
    if nova == "nonzero":
        text += (f"引擎 novaact 的 worker 自述失败，{outcome}：引擎 novaact 的能力自述失败（退出码 3）：unrecognized arguments: --capabilities\n"
                 f"{_CAUSES_LINE}\n")
    return text


@pytest.mark.parametrize("nova, mid", [("available", "mismatch"), ("nonzero", "available"), ("nonzero", "mismatch"),
                                       ("nonzero", "missing")],
                         ids=["first-refused", "second-refused", "both-refused", "first-not-found"])
def test_plan_asks_every_engine_the_job_uses_and_gives_each_refusal(nova, mid, tmp_path, monkeypatch, worker_env):
    """plan 在标注之前对这次用到的每个引擎各取一次能力自述（ADR 0037 决策 4「加载失败 fail-loud」，与 run、submit 的执行前预检同一句）：
    一个引擎被拒绝不跳过其余，被拒绝的引擎各给出自己的说明，按引擎名的次序；有任一个被拒绝即以退出码 2 结束，标准输出为空，不发匹配
    查询。没有定位到的引擎在 plan 里只是降级、不算被拒绝（ADR 0037 决策 3「miss 语义」），它之后的引擎照样被问到。标准错误整份比对；
    起的子进程整份比对：定位到的引擎按引擎名的次序各一次 --capabilities，带同一个解析到的 steps 目录，没有 --match-steps。"""
    worker_env("novaact", nova)
    worker_env("midscene", mid)
    steps = tmp_path / "proj-steps"
    steps.mkdir()
    monkeypatch.chdir(tmp_path)
    feat = _mixed_feature(tmp_path)
    resolved = str(steps.resolve())
    with spawns() as spawned:
        got = cli_exit(["plan", str(feat), "--steps-dir", str(steps)])
        want_spawned = [(_capabilities_spawn(tmp_path, engine, mode), resolved)
                        for engine, mode in (("midscene", mid), ("novaact", nova)) if mode != "missing"]
        refusals = _mixed_refusals(tmp_path, nova, None if mid == "missing" else mid, outcome="plan 拒绝出结果")
        assert (got, _launched(spawned)) == (Exit(2, "", refusals), want_spawned)


@pytest.mark.parametrize("nova, mid", [("available", "mismatch"), ("nonzero", "available"), ("nonzero", "mismatch"),
                                       ("nonzero", "missing")],
                         ids=["first-refused", "second-refused", "both-refused", "first-not-found"])
@pytest.mark.parametrize("command", ["run", "submit"])
def test_preflight_checks_every_engine_the_job_uses_and_gives_each_refusal(command, nova, mid, tmp_path, monkeypatch,
                                                                           worker_env):
    """执行前预检对这次用到的每个引擎都核一遍（ADR 0037 决策 4「加载失败 fail-loud」：对本 run 用到的每个引擎以自述入口恒探一次）：
    按引擎名的次序，定位到的各问一次能力自述、带同一个解析到的 steps 目录，没有定位到的不问；一个引擎被拒绝（没有定位到也是）不跳过
    其余；被拒绝的引擎各给出自己的说明（写法与只用到它一个时相同），有任一个被拒绝即以退出码 2 结束。标准输出为空，标准错误整份比对：
    计划的进度行之后就是各被拒绝引擎的说明，通过的那个引擎不出说明。起的子进程整份比对：只有定位到的引擎各一次 --capabilities，run
    没有以 job 模式拉起 worker，本机 submit 没有起后台推进进程，--report-dir 指向的目录没有建出。"""
    worker_env("novaact", nova)
    worker_env("midscene", mid)
    steps = tmp_path / "proj-steps"
    steps.mkdir()
    monkeypatch.chdir(tmp_path)
    feat = _mixed_feature(tmp_path)
    resolved = str(steps.resolve())
    argv = {"run": ["run", str(feat), "--no-report", "--steps-dir", str(steps)],
            "submit": ["submit", str(feat), "--report-dir", "r", "--steps-dir", str(steps)]}[command]
    with spawns() as spawned:
        got = cli_exit(argv)
        progress = "plan: 2 job(s)  (default_engine=novaact)\n"
        if command == "run":
            progress += (f"  - scope='{feat}:3' engine=midscene target=desktop/web scenarios=1\n"
                         f"  - scope='{feat}:6' engine=novaact target=desktop/web scenarios=1\n")
        want_spawned = [(_capabilities_spawn(tmp_path, engine, mode), resolved)
                        for engine, mode in (("midscene", mid), ("novaact", nova)) if mode != "missing"]
        assert (got, _launched(spawned)) == (Exit(2, "", progress + _mixed_refusals(tmp_path, nova, mid, outcome="拒绝运行")), want_spawned)
        assert not (tmp_path / "r").exists()


def test_preflight_gives_each_engine_its_own_target_rejection(tmp_path, monkeypatch, worker_env):
    """两项目标检查同样逐引擎都做：两个引擎都不支持这次的测试目标时，每个不合的 job 各给一句（同一个引擎有两个 scope 不合就是两句），
    按引擎名、再按场景所在的行的次序，紧接在计划的进度行之后；以退出码 2 结束，不调度 job。"""
    worker_env("novaact", "available")
    worker_env("midscene", "available")
    monkeypatch.chdir(tmp_path)
    feat = tmp_path / "dev.feature"
    feat.write_text('@device:android\nFeature: f\n  @engine:midscene\n  Scenario: a\n    When "做点啥"\n'
                    '  @engine:midscene\n  Scenario: b\n    When "做点啥"\n'
                    '  @engine:novaact\n  Scenario: c\n    When "做点啥"\n', encoding="utf-8")
    with spawns() as spawned:
        got = cli_exit(["run", str(feat), "--no-report"])
        tail = "（它支持：桌面网页）。请在这个 scope 的任一场景上加 @engine:<支持该目标的引擎>，或用 --default-engine 更改默认引擎；各引擎支持的目标见 gherkai doctor --backend local。"
        # 计划的进度行（总数一行、每个 scope 一行）之后就是拒绝的说明；起的子进程只有两个引擎各一次 --capabilities，没有以 job 模式拉起
        # worker
        assert (got, _launched(spawned)) == (Exit(2, "", (
            "plan: 3 job(s)  (default_engine=novaact)\n"
            f"  - scope='{feat}:4' engine=midscene target=android/web scenarios=1\n"
            f"  - scope='{feat}:7' engine=midscene target=android/web scenarios=1\n"
            f"  - scope='{feat}:10' engine=novaact target=android/web scenarios=1\n"
            f"场景 {feat}:4 所在的 scope 要求在 Android 网页上执行，但它使用的引擎 midscene 不支持这个目标{tail}\n"
            f"场景 {feat}:7 所在的 scope 要求在 Android 网页上执行，但它使用的引擎 midscene 不支持这个目标{tail}\n"
            f"场景 {feat}:10 所在的 scope 要求在 Android 网页上执行，但它使用的引擎 novaact 不支持这个目标{tail}\n")),
            [(_capabilities_spawn(tmp_path, "midscene", "available"), None), (_capabilities_spawn(tmp_path, "novaact", "available"), None)])


@pytest.mark.parametrize("command", ["list-engines --json", "doctor --json"], ids=["list-engines-json", "doctor-json"])
@pytest.mark.parametrize("blank", ["", "   "], ids=["empty", "whitespace"])
def test_blank_working_directory_override_counts_as_not_given(blank, command, tmp_path, monkeypatch, worker_env):
    """GHERKAI_WORKER_NOVAACT_CMD 是正常的假 worker 的拉起命令 L，GHERKAI_WORKER_NOVAACT_CWD 为空串或三个空格，midscene 没有装：工作目录的
    覆写按没有给（与拉起命令的覆写同一种读法），worker 继承当前目录照常起来。list-engines --json 以 0 结束、标准错误为空，novaact 一项
    可用、cwd 为 null；doctor --json 以 0 结束、标准错误为空，引擎行的说明是「L（env GHERKAI_WORKER_NOVAACT_CMD）」，不写工作目录。两个
    出口都整份比对，期望照现文手写；起的子进程整份是以 --capabilities 拉起 L 一次。"""
    worker_env("novaact", "available")
    worker_env("midscene", "missing")
    monkeypatch.setenv("GHERKAI_WORKER_NOVAACT_CWD", blank)
    monkeypatch.chdir(tmp_path)
    launch = [sys.executable, str(tmp_path / "fake_worker.py"), "ok", "novaact"]
    want = {
        "list-engines --json": (0, [_midscene_not_listed(), {
            "engine": "novaact", "available": True, "cmd": launch, "cwd": None, "source": "env GHERKAI_WORKER_NOVAACT_CMD", "hint": None,
            "reason": None}], ""),
        "doctor --json": (0, _novaact_doctor(f"{' '.join(launch)}（env GHERKAI_WORKER_NOVAACT_CMD）", None), ""),
    }[command]
    with spawns() as spawned:
        got = cli_exit(command.split())
        assert ((got.code, json_doc(got.out), got.err), _launched(spawned)) == (want, [(launch + ["--capabilities"], None)])


# ---- steps 组与 steps 目录有误（ADR 0041 决策四「未查是单独一种结果」条与「组件与归属」的 steps、engines 两条，决策三 list-engines
# 一条）：查本机的 doctor 在 steps 目录有误时只定位、不问能力自述；目录没有问题时加载行只对可用的引擎出。期望照现文手写，拉起命令按
# 假 worker 的路径拼出；起的子进程在 subprocess.Popen 一层取整份序列（`spawns`）----

# steps 目录有误时引擎行与聚合项说明列里的未查那一句
_UNCHECKED = "未查：steps 目录有误（见 steps.dir 一行），没有问能力自述"


def _unchecked_engine_row(tmp_path: Path, engine: str, mode: str) -> tuple:
    """steps 目录有误时 `worker_env` 按 mode 摆下的一个定位到的引擎在 doctor 里的引擎行：定位结果接「；」接未查那一句。"""
    located = f"{' '.join(_capabilities_spawn(tmp_path, engine, mode)[:-1])}（env GHERKAI_WORKER_{engine.upper()}_CMD）"
    return ("·", f"engines.{engine}", False, f"{located}；{_UNCHECKED}")


@pytest.mark.parametrize("nova, mid", [("available", "missing"), ("missing", "missing"), ("mismatch", "override")],
                         ids=["one-located", "none-located", "mismatch-and-unparsable-override"])
def test_local_doctor_with_a_steps_dir_that_does_not_exist_asks_no_engine(nova, mid, tmp_path, monkeypatch, worker_env):
    """doctor --json --steps-dir <P>，<P> 是一个不存在的绝对路径；三组引擎状态：novaact 正常、midscene 没有装；两个都没有装；novaact 的
    自述报 worker 协议版本 1（不给 steps 目录时它的引擎行写协议版本不同、不可用），GHERKAI_WORKER_MIDSCENE_CMD 是 'unterminated（引号
    不配对）。都以退出码 2 结束、标准错误为空，标准输出整份是那一份文档：steps.dir 必修失败，说明点名 --steps-dir 与传入的路径；定位到的
    novaact 一行是定位结果接未查那一句（ok、不必修、未查），聚合项随之未查；没有定位到的照常判出（安装指引，或修正覆写的那一句），两个
    都没有定位到时聚合项必修失败；没有模型、目标与加载三种行。一个子进程也不起：没有问任何引擎的能力自述。"""
    worker_env("novaact", nova)
    worker_env("midscene", mid)
    monkeypatch.chdir(tmp_path)
    given = tmp_path / "nope"
    midscene = ("-", "engines.midscene", False, _NOT_FOUND_HINTS["midscene"] if mid == "missing" else _override_unparsable("midscene"))
    if nova == "missing":
        engines = [midscene, ("-", "engines.novaact", False, _NOT_FOUND_HINTS["novaact"]), _NO_ENGINE_USABLE_ROW]
    else:
        engines = [midscene, _unchecked_engine_row(tmp_path, "novaact", nova), ("·", "engines.any", False, _UNCHECKED)]
    rows = [*_DOCTOR_LEADING_ROWS, *engines, ("✗", "steps.dir", True, f"--steps-dir='{given}' {_STEPS_DIR_NOT_A_DIRECTORY}"), _REGION_ROW]
    with spawns() as spawned:
        got = cli_exit(["doctor", "--json", "--steps-dir", str(given)])
        assert (got.code, json_doc(got.out), got.err, _launched(spawned)) == (2, _doc(rows, False), "", [])


def _broken_steps_state(tmp_path: Path, worker_env) -> str:
    """novaact 带着 steps 目录被问能力自述时向标准错误写 SyntaxError: steps/broken.py 加载失败、以退出码 1 结束，midscene 正常（带着
    steps 目录报两条确定性 step）；<S> 是 tmp_path 下存在的空目录 proj-steps。返回 <S> 解析之后的绝对路径。"""
    worker_env("novaact", "steps_broken")
    worker_env("midscene", "available")
    (tmp_path / "proj-steps").mkdir()
    return str((tmp_path / "proj-steps").resolve())


def test_local_doctor_reports_an_engine_whose_steps_fail_to_load_as_unavailable_and_the_other_as_usable(tmp_path, monkeypatch,
                                                                                                        worker_env):
    """steps 目录 <S> 存在，novaact 带着它的自述以退出码 1 结束（使用方 step 加载失败），midscene 正常：doctor --json --steps-dir <S> 以 0
    结束、标准错误为空，标准输出整份是那一份文档：novaact 一行不可用、是可选项，说明是定位结果接「；」接退出码与 worker 的报错，紧接两种
    常见成因（同一行）；加载失败不单独成为必修项失败；midscene 可用，聚合项通过；steps.dir 写 <S> 的绝对路径；模型、目标与加载行只有
    midscene 的，加载行写这一次自述里的两条、不带「无 steps/ 目录」。起的子进程整份是按引擎名的次序以 --capabilities 拉起两个引擎各一次，
    GHERKAI_STEPS_DIR 都是 <S>。"""
    steps = _broken_steps_state(tmp_path, worker_env)
    monkeypatch.chdir(tmp_path)
    rows = [*_DOCTOR_LEADING_ROWS, _located_row(tmp_path, "midscene", "available"),
            _located_row(tmp_path, "novaact", "steps_broken",
                         f"引擎 novaact 的能力自述失败（退出码 1）：SyntaxError: steps/broken.py 加载失败{_CAUSES_LINE}"),
            _ANY_ENGINE_USABLE_ROW,
            ("✓", "engines.model.midscene", False, "模型 model-midscene（本机 worker 自报）"),
            ("✓", "engines.targets.midscene", False, "支持的测试目标：桌面网页（本机 worker 自报）"),
            ("✓", "steps.dir", False, steps),
            ("✓", "steps.load.midscene", False, "2 条确定性 step（含内建）"), _REGION_ROW]
    with spawns() as spawned:
        got = cli_exit(["doctor", "--json", "--steps-dir", str(tmp_path / "proj-steps")])
        assert (got.code, json_doc(got.out), got.err, _launched(spawned)) == (0, _doc(rows, True), "",
                                  [(_capabilities_spawn(tmp_path, "midscene", "available"), steps),
                                   (_capabilities_spawn(tmp_path, "novaact", "steps_broken"), steps)])


def test_run_of_a_feature_that_uses_only_the_engine_whose_steps_load_is_not_refused(tmp_path, monkeypatch, worker_env):
    """同上一条的状态，当前目录下的 m.feature 只用 midscene（场景在第 3 行）：run m.feature --no-report --steps-dir <S> 的执行前预检不拒绝。
    起的子进程依次是以 --capabilities 拉起 midscene 一次、以 job 模式拉起它一次，GHERKAI_STEPS_DIR 都是 <S>；novaact 没有被问。假 worker
    在 job 模式下不输出事件、以 1 退出，所以这个 job 记为 engine_error、run 以 1 结束；标准错误是计划的进度行（一个 midscene 的 job，目标
    桌面网页、一个场景）与开场一行。"""
    steps = _broken_steps_state(tmp_path, worker_env)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "m.feature").write_text('@engine:midscene\nFeature: f\n  Scenario: s\n    When "做点啥"\n', encoding="utf-8")
    monkeypatch.setattr(compose, "new_run_id", lambda at=None: _FIXED_RUN_ID)
    with spawns() as spawned:
        got = cli_exit(["run", "m.feature", "--no-report", "--steps-dir", str(tmp_path / "proj-steps")])
        launch = _capabilities_spawn(tmp_path, "midscene", "available")[:-1]
        want = Exit(1, f"\n运行结果  总状态: error\n├── 总墙钟时长: <时长>\n└── job 'm.feature:3': {_JOB_EXITED_1}\n",
                    ("plan: 1 job(s)  (default_engine=novaact)\n"
                     f"  - scope='m.feature:3' engine=midscene target=desktop/web scenarios=1\n{_RUN_STARTED}"))
        assert (got._replace(out=_with_duration_as_shape(got.out)), _launched(spawned)) == (
            want, [(launch + ["--capabilities"], steps), (launch, steps)])


@pytest.mark.parametrize("given", ["option", "config"])
def test_doctor_rejects_a_steps_dir_that_is_an_existing_regular_file(given, tmp_path, monkeypatch, worker_env):
    """两个引擎都正常，<T> 是当前目录下存在的普通文件 steps.txt：doctor --json --steps-dir <T>，或当前目录的 gherkai.toml 写 [common]
    steps-dir = "steps.txt" 之后执行 doctor --json。同样是目录有误：两种给法都以退出码 2 结束、标准错误为空，标准输出整份是那一份文档，
    steps.dir 必修失败，说明点名来源（选项，或配置文件的绝对路径）与 <T> 的绝对路径（配置文件里的值按它所在的目录解析）；两个定位到的
    引擎行都是定位结果接未查那一句，聚合项未查；没有模型、目标与加载三种行。一个子进程也不起：不给 steps 目录时两个引擎各被问一次能力
    自述，这里一次也没有问。"""
    worker_env("novaact", "available")
    worker_env("midscene", "available")
    monkeypatch.chdir(tmp_path)
    plain = tmp_path / "steps.txt"
    plain.write_text("不是目录\n", encoding="utf-8")
    argv = ["doctor", "--json"]
    if given == "option":
        argv += ["--steps-dir", str(plain)]
        config_file, origin, value = "未使用配置文件（按 --config、环境变量 GHERKAI_CONFIG、当前目录的 gherkai.toml 查找）", "--steps-dir", plain
    else:
        (tmp_path / "gherkai.toml").write_text('[common]\nsteps-dir = "steps.txt"\n', encoding="utf-8")
        config_file = str((tmp_path / "gherkai.toml").resolve())
        origin, value = f"配置文件 {config_file} 的 steps-dir", plain.resolve()
    rows = [("✓", "cli.version", False, f"gherkai 1.5.0，Python {platform.python_version()}"), ("✓", "config.file", False, config_file),
            _unchecked_engine_row(tmp_path, "midscene", "available"), _unchecked_engine_row(tmp_path, "novaact", "available"),
            ("·", "engines.any", False, _UNCHECKED),
            ("✗", "steps.dir", True, f"{origin}='{value}' {_STEPS_DIR_NOT_A_DIRECTORY}"), _REGION_ROW]
    with spawns() as spawned:
        got = cli_exit(argv)
        assert (got.code, json_doc(got.out), got.err, _launched(spawned)) == (2, _doc(rows, False), "", [])


def test_install_hint_on_every_exit_is_the_install_command(tmp_path, monkeypatch, capsys, worker_env):
    """两个引擎四级全 miss：doctor、run 与本机 submit 各自从真实的定位结果给出安装指引，每一处都是照现文手写的那一整句。list-engines 两种
    形态的整份输出见 test_list_engines_human_table_shows_each_state_with_its_reason_or_hint，指引里的命令照抄时怎样解析见
    test_install_command_in_the_hint_is_parsed_as_an_install_where_it_is_pasted。"""
    monkeypatch.chdir(tmp_path)
    scheduled: list[object] = []
    monkeypatch.setattr(m, "schedule", lambda *a, **k: scheduled.append(a))
    with spawns(refuse=_no_background_process):
        hints: dict[tuple[str, str], str] = {}
        assert m.main(["doctor", "--json"]) == 2
        by = {(c["section"], c["name"]): c for c in json.loads(capsys.readouterr().out)["checks"]}
        for engine in ("novaact", "midscene"):
            hints[("doctor", engine)] = by[("engines", engine)]["detail"]
            feat = tmp_path / f"{engine}.feature"
            feat.write_text(f'@engine:{engine}\nFeature: f\n  Scenario: s\n    When "做点啥"\n', encoding="utf-8")
            for name, argv in (("run", ["run", str(feat), "--no-report"]),
                               ("submit", ["submit", str(feat), "--report-dir", str(tmp_path / "r")])):
                assert m.main(argv) == 2, (name, engine)
                last = capsys.readouterr().err.splitlines()[-1]
                prefix = "引擎运行时缺失，拒绝运行："
                assert last.startswith(prefix), (name, engine, last)
                hints[(name, engine)] = last.removeprefix(prefix)
        assert hints == {(exit_name, engine): _NOT_FOUND_HINTS[engine] for exit_name in ("doctor", "run", "submit")
                         for engine in ("novaact", "midscene")}
        assert scheduled == []


def test_doctor_load_rows_give_each_available_engine_its_own_step_count(tmp_path, monkeypatch, worker_env):
    """不给 steps 目录（当前目录下没有 steps/），两个引擎都正常，midscene 的自述报两条确定性 step、novaact 的报一条：doctor --json 以 0
    结束、标准错误为空，标准输出整份是那一份文档：两个引擎行都可用，模型、目标与加载行两个引擎各一行，两行加载行各写各自那一次自述里的
    条数并注明只有内建。起的子进程整份是按引擎名的次序以 --capabilities 拉起两个引擎各一次，不带 GHERKAI_STEPS_DIR。"""
    worker_env("novaact", "available")
    worker_env("midscene", "extra_step")
    monkeypatch.chdir(tmp_path)
    rows = [*_DOCTOR_LEADING_ROWS, _located_row(tmp_path, "midscene", "extra_step"), _located_row(tmp_path, "novaact", "available"),
            _ANY_ENGINE_USABLE_ROW,
            ("✓", "engines.model.midscene", False, "模型 model-midscene（本机 worker 自报）"),
            ("✓", "engines.model.novaact", False, "模型 model-novaact（本机 worker 自报）"),
            ("✓", "engines.targets.midscene", False, "支持的测试目标：桌面网页（本机 worker 自报）"),
            ("✓", "engines.targets.novaact", False, "支持的测试目标：桌面网页（本机 worker 自报）"), _NO_STEPS_DIR_ROW,
            ("✓", "steps.load.midscene", False, "2 条确定性 step（含内建）；无 steps/ 目录，仅内建"),
            ("✓", "steps.load.novaact", False, "1 条确定性 step（含内建）；无 steps/ 目录，仅内建"), _REGION_ROW]
    with spawns() as spawned:
        got = cli_exit(["doctor", "--json"])
        assert (got.code, json_doc(got.out), got.err, _launched(spawned)) == (
            0, _doc(rows, True), "",
            [(_capabilities_spawn(tmp_path, "midscene", "extra_step"), None), (_capabilities_spawn(tmp_path, "novaact", "available"), None)])


@pytest.mark.parametrize("form", ["json", "human"])
def test_list_engines_names_the_full_steps_dir_path_it_was_given(form, tmp_path, monkeypatch, worker_env):
    """--steps-dir 给一个不存在的多级路径、novaact 经覆写指向正常的 worker：人读与 --json 两种形态都在入口以退出码 2 结束，标准输出为空，
    标准错误恰为一句、点名传入的完整路径（只报末级名称时读者会按当前目录去找），一个子进程也没有起（定位到的 novaact 没有被问能力
    自述）。退出码、两个输出流与起的子进程都整份比对。"""
    worker_env("novaact", "available")
    monkeypatch.chdir(tmp_path)
    given = tmp_path / "absent" / "steps"
    with spawns() as spawned:
        got = cli_exit(["list-engines", *(["--json"] if form == "json" else []), "--steps-dir", str(given)])
        assert (got, _launched(spawned)) == (Exit(2, "", f"--steps-dir='{given}' {_STEPS_DIR_NOT_A_DIRECTORY}\n"), [])


# ---- 点名一行（ADR 0041 决策四 `engines` 一条）：查本机的 doctor 各状态下的整份出口。期望照现文手写，拉起命令按假 worker 的路径拼出 ----

_NAMES_NOVAACT = "不可用的引擎：novaact（原因见 engines.novaact 一行），用到它的 run 与本机后端的 submit 会在执行之前被拒绝"
_DOCTOR_PASSED = "自检通过"
_UNPARSABLE_OVERRIDE = ("env GHERKAI_WORKER_{}_CMD 的值无法解析（引号没有配对，或末尾的反斜杠后面没有字符）：\"'unterminated\""
                        "——修正它的写法，或 unset 它改用已安装的 worker")
# 下面这条用例比对人读形态整份标准输出的状态：(novaact, midscene, steps 目录)
_NAMING_HUMAN_STATES = {("mismatch", "available", "none"), ("override", "available", "none"), ("missing", "available", "none"),
                        ("badkeys", "notjson", "none")}


def _fake_worker_cmd(tmp_path: Path, mode: str, engine: str) -> str:
    """`worker_env` 按 mode 摆下的假 worker 的拉起命令，各段以空格连接。"""
    return f"{sys.executable} {tmp_path / 'fake_worker.py'} {mode} {engine}"


def _rows_with_midscene_available(tmp_path: Path, novaact: tuple) -> list:
    """查本机、没有 steps 目录、midscene 的假 worker 可用时 doctor 的各行（写法见 `_doctor_rows`）；novaact 一行由用例给出。"""
    return [*_DOCTOR_LEADING_ROWS,
            ("✓", "engines.midscene", False, f"{_fake_worker_cmd(tmp_path, 'ok', 'midscene')}（env GHERKAI_WORKER_MIDSCENE_CMD）"),
            novaact,
            ("✓", "engines.any", True, "至少一个引擎可用"),
            ("✓", "engines.model.midscene", False, "模型 model-midscene（本机 worker 自报）"),
            ("✓", "engines.targets.midscene", False, "支持的测试目标：桌面网页（本机 worker 自报）"),
            ("✓", "steps.dir", False, "无 steps/ 目录：只有内建确定性 step"),
            ("✓", "steps.load.midscene", False, "1 条确定性 step（含内建）；无 steps/ 目录，仅内建"),
            _REGION_ROW]


def _naming_expectation(tmp_path: Path, nova: str, mid: str, steps: str) -> tuple[int, list, list[str], list]:
    """点名一行的各个状态下 doctor 应得的（退出码, 各行, 人读形态在检查表之后的各句, 起的子进程）。子进程是定位到的引擎各被问一次能力
    自述（命令行与带的 steps 目录，这几个状态都不带 steps 目录）；steps 目录有误时一个也不起。"""
    nova_mismatch = _fake_worker_cmd(tmp_path, "mismatch", "novaact")
    mid_asked = (_capabilities_spawn(tmp_path, "midscene", "available"), None)
    if (nova, mid, steps) == ("mismatch", "available", "none"):
        return 0, _rows_with_midscene_available(tmp_path, (
            "-", "engines.novaact", False, f"{nova_mismatch}（env GHERKAI_WORKER_NOVAACT_CMD）；引擎 novaact 的 worker（{nova_mismatch}）"
                                           "报出的 worker 协议版本是 1，本机 gherkai 1.5.0 是 2")), [_NAMES_NOVAACT, _DOCTOR_PASSED], [
            mid_asked, (_capabilities_spawn(tmp_path, "novaact", "mismatch"), None)]
    if (nova, mid, steps) == ("override", "available", "none"):
        return 0, _rows_with_midscene_available(tmp_path, ("-", "engines.novaact", False, _UNPARSABLE_OVERRIDE.format("NOVAACT"))), [
            _NAMES_NOVAACT, _DOCTOR_PASSED], [mid_asked]
    if (nova, mid, steps) == ("missing", "available", "none"):
        return 0, _rows_with_midscene_available(tmp_path, ("-", "engines.novaact", False, _NOT_FOUND_HINTS["novaact"])), [
            _DOCTOR_PASSED], [mid_asked]
    if (nova, mid, steps) == ("badkeys", "notjson", "none"):
        return 2, [*_DOCTOR_LEADING_ROWS,
                   ("-", "engines.midscene", False, f"{_fake_worker_cmd(tmp_path, 'notjson', 'midscene')}（env GHERKAI_WORKER_MIDSCENE_CMD）；"
                                                    "引擎 midscene 的能力自述输出非 JSON：「hello, not json」"),
                   ("-", "engines.novaact", False, f"{_fake_worker_cmd(tmp_path, 'badkeys', 'novaact')}（env GHERKAI_WORKER_NOVAACT_CMD）；"
                                                   "引擎 novaact 的 worker 的能力自述不合 worker 协议版本 2 的约定：缺 targets（支持的测试目标）"),
                   ("✗", "engines.any", True, "两个引擎都不可用（见上两行），用到它们的 run 与本机后端的 submit 在执行之前同样会被拒绝：本机后端"
                                              "一个 job 也起不来；只用云端后端时，用 gherkai doctor --backend cloud --prefix <前缀> --region "
                                              "us-east-1 查云端"),
                   ("✓", "steps.dir", False, "无 steps/ 目录：只有内建确定性 step"),
                   _REGION_ROW], ["自检有失败项（✗ 为必修；- 为可选能力缺失）"], [
            (_capabilities_spawn(tmp_path, "midscene", "notjson"), None), (_capabilities_spawn(tmp_path, "novaact", "badkeys"), None)]
    assert (nova, mid, steps) == ("mismatch", "override", "bad"), (nova, mid, steps)
    return 2, [*_DOCTOR_LEADING_ROWS,
               ("-", "engines.midscene", False, _UNPARSABLE_OVERRIDE.format("MIDSCENE")),
               ("·", "engines.novaact", False, f"{nova_mismatch}（env GHERKAI_WORKER_NOVAACT_CMD）；{_UNCHECKED}"),
               ("·", "engines.any", False, _UNCHECKED),
               ("✗", "steps.dir", True, f"--steps-dir='{tmp_path / 'nope'}' 不是目录：其中的确定性 step 一条都加载不了。静默跳过等于把这些 "
                                        "step 悄悄换成 AI 判定（可能假绿），故拒绝运行"),
               _REGION_ROW], ["自检有失败项（✗ 为必修；- 为可选能力缺失；· 为未查，原因见说明列）"], []


@pytest.mark.parametrize("nova, mid, steps, form", [
    ("mismatch", "available", "none", "human"), ("mismatch", "available", "none", "json"),
    ("override", "available", "none", "human"), ("override", "available", "none", "json"),
    ("missing", "available", "none", "human"),
    ("badkeys", "notjson", "none", "human"),
    ("mismatch", "override", "bad", "json"),
])
def test_local_doctor_names_unusable_engines_after_the_table_only_in_a_passing_human_check(nova, mid, steps, form, tmp_path,
                                                                                             monkeypatch, worker_env):
    """查本机的 doctor 以人读形态、退出码 0 结束，而有定位到却不可用的引擎（协议版本不同）或显式覆写解析不了的引擎时，检查表之后、总评
    一行之前恰有一行点名它、指向它的引擎行；四级全 miss 的不点名；以退出码 2 结束时没有这一行（两个引擎都不可用）。--json 下没有这一行，
    也不为区分「没有定位到」与「定位到而不可用」加键：每一行恰为六个公共键（steps 目录有误、引擎行与聚合项未查时同样如此）。
    人读形态比退出码、解析出的整份标准输出与整个标准错误；--json 比退出码、整个标准输出（恰是一份文档加一个换行，按值连同类型比）与整个
    标准错误。测试进程起的子进程也整份比对：定位到的引擎各被问一次能力自述；steps 目录有误时一个也不起，与引擎行说明里的「没有问能力
    自述」相符。"""
    worker_env("novaact", nova)
    worker_env("midscene", mid)
    monkeypatch.chdir(tmp_path)  # 当前目录下没有 steps/
    steps_args = ["--steps-dir", str(tmp_path / "nope")] if steps == "bad" else []
    code, rows, tail, asked = _naming_expectation(tmp_path, nova, mid, steps)
    with spawns() as spawned:
        if form == "json":
            got = cli_exit(["doctor", "--json", *steps_args])
            assert (got.code, json_doc(got.out), got.err, _launched(spawned)) == (code, _doc(rows, code == 0), "", asked)
        else:
            got = cli_exit(["doctor", *steps_args])
            assert (got.code, parse_output(got.out), got.err, _launched(spawned)) == (code, _human(rows, *tail), "", asked)
