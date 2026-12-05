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
import re
import shlex
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from gherkai_cli import __main__ as m
from gherkai_core.model import JobResult, Status
from gherkai_core.schedule import Execution
from gherkai_core.wire import WORKER_PROTOCOL_VERSION
from gherkai_runtime import compose

from _exits import Exit, Table, Tree, cli_exit, json_lines, parse_output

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
_OVERRIDE_HINT = "的值无法解析"
# 假 worker 以非零退出时写到 stderr 的报错（各以一个换行结尾）
_FAKE_WORKER_ERRORS = {"nonzero": "unrecognized arguments: --capabilities", "steps_broken": "SyntaxError: steps/broken.py 加载失败"}

# 四级全 miss 时安装指引里的那条命令：原文、按 shell 分词的结果、紧接其后的括注。分词核的是照抄执行的是安装（子命令与包的写法）；
# 原文另核引号：不带引号的 gherkai[local] 在 zsh 下按通配符展开，报 no matches found、命令不执行，而它按 shell 分词的结果与带引号时相同。
# Midscene 的括注另注明 Node 的版本
_INSTALL_COMMANDS = {
    "novaact": ("uv tool install 'gherkai[local]'", ["uv", "tool", "install", "gherkai[local]"], "worker 与 CLI 同一个 venv，离线可用"),
    "midscene": ("npm i -g @gherkai/worker-midscene", ["npm", "i", "-g", "@gherkai/worker-midscene"], "需 Node ≥ 22"),
}


def _install_command(hint: str) -> tuple[str, list[str], str]:
    """从一段实际输出的处置指引里取出「装法：」之后的那条命令（原文与按 shell 分词的结果）与它后面的括注。"""
    found = re.search(r"装法：(?P<cmd>[^（]+)（(?P<note>[^）]*)）", hint)
    assert found, hint
    return found["cmd"], shlex.split(found["cmd"]), found["note"]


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
    monkeypatch.setattr(m._deploy, "resolve_provider", lambda name=None: (None, None, "没有部署 provider"))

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
    le_rc = m.main(["list-engines", "--json", *steps_args])
    le_out, le_err = (lambda c: (c.out, c.err))(capsys.readouterr())
    assert sorted(asked) == want_asked

    if steps == "bad":
        # list-engines 在入口以退出码 2 结束：不出文档，标准错误一句说明
        assert (le_rc, le_out) == (2, "")
        assert len(le_err.strip().splitlines()) == 1 and "nope" in le_err and "不是目录" in le_err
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
            assert state == (False, False, False), engine
            hint = row["detail"]
            assert (_OVERRIDE_HINT in hint) is (modes[engine] == "override") and engine.upper() in hint, engine
            if le is not None:
                r = le[engine]
                assert (r["available"], r["cmd"], r["cwd"], r["source"], r["reason"]) == (False, None, None, None, None), engine
                assert r["hint"] == hint, engine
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
                # 以非零退出时，worker 的报错（以换行结尾）去掉末尾的换行之后紧接两种常见成因，原因是一行
                assert f"{_FAKE_WORKER_ERRORS[modes[engine]]}{compose.SELF_DESCRIBE_CAUSES}" in reason, engine
                assert "\n" not in reason, (engine, reason)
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

    # ---- 人读形态的尾行：以退出码 0 结束时点名定位到却不可用的与显式覆写解析不了的引擎 ----
    assert m.main(["doctor", *steps_args]) == want_rc
    human = capsys.readouterr()
    out = human.out
    assert "没有用它执行" not in out + human.err and "数据版本相同的两方才能一起使用" not in out + human.err
    named = [e for e in ("midscene", "novaact") if expected[e] == "unavailable" or modes[e] == "override"]
    if want_rc == 0 and named:
        # 整句相等：点名的引擎、指向的引擎行，以及被拒绝的只是本机执行（云端的 submit 不查本机 worker）
        assert [line for line in out.splitlines() if "不可用的引擎" in line] == [
            f"不可用的引擎：{'、'.join(named)}（原因见 {'、'.join(f'engines.{e}' for e in named)} 一行），"
            f"用到{'它' if len(named) == 1 else '它们'}的 run 与本机后端的 submit 会在执行之前被拒绝"]
        # 位置：在检查表的最后一行之后、总评一行之前
        lines = out.splitlines()
        tail_at = next(i for i, line in enumerate(lines) if line.startswith("不可用的引擎"))
        last_check_at = max(i for i, line in enumerate(lines) if line.startswith("│"))
        verdict_at = next(i for i, line in enumerate(lines) if line.startswith("自检通过"))
        assert last_check_at < tail_at < verdict_at, (last_check_at, tail_at, verdict_at)
    else:
        assert "不可用的引擎" not in out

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


@pytest.mark.parametrize("wd_exists", [True, False], ids=["available", "wd-missing-so-unstartable"])
def test_working_directory_from_the_locator_is_reported_by_both_entries_whether_or_not_the_engine_is_available(
        wd_exists, tmp_path, monkeypatch, capsys, worker_env):
    """定位链给了工作目录（`GHERKAI_WORKER_<引擎>_CWD`）时，list-engines --json 的 `cwd` 是它，与可用与否无关；doctor 的引擎行与
    list-engines 的人读表在拉起命令之后写出它（ADR 0041 决策三、四：两处给同一组事实）。工作目录不存在时 worker 起不来，即不可用，
    工作目录照样给出：它正是要查的那个配置。"""
    worker_env("novaact", "available")
    wd = tmp_path / ("wd" if wd_exists else "no-such-wd")
    if wd_exists:
        wd.mkdir()
    monkeypatch.setenv("GHERKAI_WORKER_NOVAACT_CWD", str(wd))
    monkeypatch.chdir(tmp_path)

    assert m.main(["list-engines", "--json"]) == 0
    nova = {r["engine"]: r for r in json.loads(capsys.readouterr().out)}["novaact"]
    assert (nova["available"], nova["cwd"], nova["source"], nova["hint"]) == (
        wd_exists, str(wd), "env GHERKAI_WORKER_NOVAACT_CMD", None)
    assert nova["cmd"][0] == sys.executable
    launch = " ".join(nova["cmd"])
    located = f"{launch}（env GHERKAI_WORKER_NOVAACT_CMD；工作目录 {wd}）"

    # 另一个引擎没有装：这个引擎不可用时聚合项失败，退出码 2
    assert m.main(["doctor", "--json"]) == (0 if wd_exists else 2)
    row = {(c["section"], c["name"]): c for c in json.loads(capsys.readouterr().out)["checks"]}[("engines", "novaact")]
    if wd_exists:
        assert (row["ok"], row["detail"], nova["reason"]) == (True, located, None)
    else:
        reason = nova["reason"]
        # 起不来的那一句：开头点明，带操作系统给的错误（点名那个不存在的工作目录）与成因提示
        assert reason.startswith("引擎 novaact 的 worker 起不来")
        assert os.strerror(errno.ENOENT) in reason and str(wd) in reason
        assert "该命令不可执行或工作目录不可用？" in reason
        assert (row["ok"], row["detail"]) == (False, f"{located}；{reason}")

    assert m.main(["list-engines"]) == 0
    nova_line = next(line for line in capsys.readouterr().out.splitlines() if "│ novaact" in line)
    assert f"{launch}（工作目录 {wd}）" in nova_line


def test_every_entry_judges_engines_through_the_one_check(tmp_path, monkeypatch, capsys, worker_env):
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
    monkeypatch.setattr(m, "_start_background", lambda *a, **k: pytest.fail("执行前预检拒绝时不应起后台推进进程"))
    feat = tmp_path / "n.feature"
    feat.write_text('Feature: f\n  Scenario: s\n    When "做点啥"\n', encoding="utf-8")
    got = {}
    for name, argv in (("doctor", ["doctor", "--json"]), ("list-engines", ["list-engines", "--json"]),
                       ("run", ["run", str(feat), "--no-report"]), ("submit", ["submit", str(feat), "--report-dir", str(tmp_path / "r")]),
                       ("plan", ["plan", str(feat)]), ("list-deterministic", ["list-deterministic"])):
        entry["name"] = name
        e = cli_exit(capsys, argv)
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


def test_override_that_cannot_be_parsed_and_bad_timeout_keep_each_entry_order(tmp_path, monkeypatch, capsys, worker_env):
    """Nova 的显式拉起命令是 'unterminated（引号不配对）、同时 NOVA_ACT_TIMEOUT_S 是 abc：run 先报定位失败、不提超时配置，plan 与
    list-deterministic 先报超时配置不合法（plan 对定位不到降级，先定位会让它降级之后以 0 结束），三者都以退出码 2 结束、标准输出为空，
    标准错误整份比对，一个子进程也没有起；list-engines 按定位在先记没有定位到，指引点名这个环境变量，并给出两条出路：修正引号，或取消
    它改用已安装的 worker。"""
    worker_env("novaact", "override")
    monkeypatch.setenv("NOVA_ACT_TIMEOUT_S", "abc")
    monkeypatch.chdir(tmp_path)
    feat = tmp_path / "n.feature"
    feat.write_text('Feature: f\n  Scenario: s\n    When "做点啥"\n', encoding="utf-8")
    try:  # 引号不配对时 shlex 给的原因，照它的原文转述
        shlex.split("'unterminated")
    except ValueError as e:
        unparsable = str(e)
    override = (f"env GHERKAI_WORKER_NOVAACT_CMD 的值无法解析（{unparsable}）：\"'unterminated\"——修正引号，或 unset 它改用已安装的 "
                "worker")
    timeout = "环境变量 NOVA_ACT_TIMEOUT_S 须是正整数秒（单个 AI 操作的时间上界），当前值：'abc'。改成整数秒（如 120），或删掉它使用默认值 120。"
    spawned = _record_spawns(monkeypatch)
    got = {argv[0]: cli_exit(capsys, argv) for argv in (["run", str(feat), "--no-report"], ["plan", str(feat)],
                                                         ["list-deterministic", "--engine", "novaact"])}
    assert (got, spawned) == ({
        "run": Exit(2, "", f"plan: 1 job(s)  (default_engine=novaact)\n  - scope='{feat}:2' engine=novaact target=desktop/web scenarios=1\n"
                           f"引擎运行时缺失，拒绝运行：{override}\n"),
        "plan": Exit(2, "", f"引擎 novaact 的 worker 自述失败，plan 拒绝出结果：{timeout}\n"),
        "list-deterministic": Exit(2, "", f"list-deterministic 失败：{timeout}\n"),
    }, [])
    got = cli_exit(capsys, ["list-engines", "--json"])
    assert (got.code, json.loads(got.out), got.err) == (0, [
        _listed_engine(tmp_path, "midscene", "missing"),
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


def _plan_tree(step: str) -> list[Tree]:
    """n.feature（带 @engine:novaact，一个场景 s，只有一步）的 plan 人读标准输出解析出的整份内容：一棵树，step 是那一步的节点文字。"""
    return [Tree([(0, "plan（用例预检，未执行）  1 job(scope)  ·  1 scenario  ·  远程访问会话 0  ·  default_engine=novaact"),
                  (1, "job scope='n.feature:3' (name='s') engine=novaact target=desktop/web"),
                  (2, "scenario 'n.feature:3'  (1 step)"), (3, step)])]


@pytest.mark.parametrize("state", ["missing", "unstartable", "notjson", "nonzero", "steps_broken"])
def test_stopping_entries_keep_their_own_wording_for_each_kind_of_failure(state, tmp_path, monkeypatch, capsys, worker_env):
    """feature 只用 novaact、midscene 正常时，run、本机 submit、plan 与 list-deterministic 对 novaact 的各类失败照各自既定的写法结束
    （ADR 0037 决策 7「doctor」一段本机一条：这几个入口的输出不因 doctor 与 list-engines 用上同一处判断而改变；决策 3「miss 语义」条）：
    - 四级全 miss：run 与 submit 写「引擎运行时缺失，拒绝运行：」接安装指引；plan 降级、以退出码 0 结束，标准错误只有匹配查询取不到的
      那一句降级警告（匹配查询也取不到时不另出目标核对降级那一句）；
    - 起不来（拉起命令指向的文件没有执行权限）、输出不是合法 JSON：run 与 submit 写「引擎 novaact 的 worker 自述失败，拒绝运行：」接那一次
      失败的消息，plan 降级、以退出码 0 结束，起不来时同样只有匹配查询取不到的那一句；
    - 以非零退出、带着 steps 目录时使用方 step 加载失败：四个入口都以退出码 2 结束（plan 带着解析到的 steps 目录问自述，在那一步就结束），
      worker 的报错去掉末尾的换行，两种常见成因那一句在消息之后另起一行。
    list-deterministic 在这三类失败下都以退出码 2 结束，标准错误是「list-deterministic 失败：」接那一次失败的消息。四个命令的标准输出
    （plan 是解析出的整棵树）与标准错误都整份比对，期望照各状态的输入手写；submit 没有建出 --report-dir 指向的目录。"""
    worker_env("novaact", state)
    worker_env("midscene", "available")
    monkeypatch.chdir(tmp_path)
    steps_args = []
    if state == "steps_broken":
        (tmp_path / "proj-steps").mkdir()
        steps_args = ["--steps-dir", str(tmp_path / "proj-steps")]
    (tmp_path / "n.feature").write_text('@engine:novaact\nFeature: f\n  Scenario: s\n    When "做点啥"\n', encoding="utf-8")
    monkeypatch.setattr(m, "schedule", lambda *a, **k: pytest.fail("执行前预检拒绝时不应起 job"))
    monkeypatch.setattr(m, "_start_background", lambda *a, **k: pytest.fail("执行前预检拒绝时不应起后台推进进程"))
    failure = {
        "missing": _NOT_FOUND_HINTS["novaact"],
        "unstartable": (f"引擎 novaact 的 worker 起不来（[Errno 13] Permission denied: '{tmp_path / 'notexec-novaact'}'）——用的是"
                        "「env GHERKAI_WORKER_NOVAACT_CMD」，该命令不可执行或工作目录不可用？"),
        "notjson": "引擎 novaact 的 能力自述输出非 JSON：「hello, not json」",
        "nonzero": "引擎 novaact 的 能力自述失败（退出码 3）：unrecognized arguments: --capabilities",
        "steps_broken": "引擎 novaact 的 能力自述失败（退出码 1）：SyntaxError: steps/broken.py 加载失败",
    }[state]
    stopped = f"引擎运行时缺失，拒绝运行：{failure}" if state == "missing" else f"引擎 novaact 的 worker 自述失败，拒绝运行：{failure}"
    if state in ("nonzero", "steps_broken"):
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
    got = {name: cli_exit(capsys, [*argv, *steps_args]) for name, argv in _STOPPING_ENTRIES.items()}
    assert {name: (e.code, parse_output(e.out), e.err) for name, e in got.items()} == expected
    assert not (tmp_path / "r").exists()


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


def _relaying_worker(tmp_path: Path, monkeypatch, *, capabilities: _Answer | None = None,
                     match_steps: _Answer | None = None, hang: str | None = None) -> Callable[[], list[list[str]]]:
    """把 novaact 的拉起命令（定位链第 1 级的显式覆写）指向 `_RELAYING_WORKER`，当前目录换成 tmp_path 并写下 n.feature
    （`_NAVIGATION_FEATURE`）。capabilities、match_steps 是这个入口的回答（标准输出的字节、标准错误的字节、退出码），None 即转给本仓库的
    Nova worker；hang 是一直不作回答的那个入口（capabilities 或 match-steps）。返回的函数读出上次读取之后替身收到的整份调用序列（每次
    拉起的参数）。"""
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
    monkeypatch.setattr(m, "_start_background", lambda *a, **k: pytest.fail("执行前预检拒绝时不应起后台推进进程"))
    log = here / "calls.jsonl"

    def calls() -> list[list[str]]:
        if not log.exists():
            return []
        seen = json_lines(log.read_text(encoding="utf-8"))
        log.unlink()
        return seen

    return calls


_NOT_JSON = "引擎 novaact 的 能力自述输出非 JSON：「hello」"


@pytest.mark.parametrize("entry, code, out, err, calls", [
    ("plan", 0, _plan_tree(_NAVIGATION_HIT), f"{_TARGET_CHECK_DEGRADED}{_NOT_JSON}\n", [["--capabilities"], ["--match-steps"]]),
    ("run", 2, [], f"{_RUN_PROGRESS}引擎 novaact 的 worker 自述失败，拒绝运行：{_NOT_JSON}\n", [["--capabilities"]]),
    ("submit", 2, [], f"{_SUBMIT_PROGRESS}引擎 novaact 的 worker 自述失败，拒绝运行：{_NOT_JSON}\n", [["--capabilities"]]),
    ("list-deterministic", 2, [], f"list-deterministic 失败：{_NOT_JSON}\n", [["--capabilities"]]),
], ids=["plan", "run", "submit", "list_deterministic"])
def test_self_description_that_is_not_json_degrades_only_the_target_check_of_plan(entry, code, out, err, calls, tmp_path, monkeypatch,
                                                                                  capsys, worker_env):
    """替身 worker 的 --capabilities 输出 hello 加一个换行（不是 JSON），--match-steps 由本仓库的 Nova worker 回答：自述取不到（ADR 0036
    「4.」标注默认开、「5.」末段）。plan 只降级按 scope 目标核对这一步：以退出码 0 结束，worker 依次收到 --capabilities 与 --match-steps，
    那一步仍带「← 确定性」标注，标准错误恰是一句降级警告；run、本机 submit 与 list-deterministic 只问过 --capabilities，以退出码 2 结束、
    标准输出为空，标准错误是各自的前缀接那一次失败的消息（run 与 submit 之前是 plan 的进度行）。说明里的输出开头不带末尾的换行。"""
    asked = _relaying_worker(tmp_path, monkeypatch, capabilities=(b"hello\n", b"", 0))
    got = cli_exit(capsys, _STOPPING_ENTRIES[entry])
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


_CAPABILITIES_TIMED_OUT = "引擎 novaact 的 能力自述超时（60s）"


@pytest.mark.parametrize("hang, entry, code, out, err, calls", [
    ("capabilities", "plan", 0, _plan_tree(_NAVIGATION_HIT), f"{_TARGET_CHECK_DEGRADED}{_CAPABILITIES_TIMED_OUT}\n",
     [["--capabilities"], ["--match-steps"]]),
    ("capabilities", "run", 2, [], f"{_RUN_PROGRESS}引擎 novaact 的 worker 自述失败，拒绝运行：{_CAPABILITIES_TIMED_OUT}\n", [["--capabilities"]]),
    ("capabilities", "submit", 2, [], f"{_SUBMIT_PROGRESS}引擎 novaact 的 worker 自述失败，拒绝运行：{_CAPABILITIES_TIMED_OUT}\n",
     [["--capabilities"]]),
    ("capabilities", "list-deterministic", 2, [], f"list-deterministic 失败：{_CAPABILITIES_TIMED_OUT}\n", [["--capabilities"]]),
    ("match-steps", "plan", 0, _plan_tree(_NAVIGATION_STEP), f"{_MATCH_DEGRADED}引擎 novaact 的 确定性 step 查询超时（60s）\n",
     [["--capabilities"], ["--match-steps"]]),
], ids=["capabilities-plan", "capabilities-run", "capabilities-submit", "capabilities-list_deterministic", "match_steps-plan"])
def test_worker_that_does_not_answer_in_time_is_handled_like_one_that_cannot_be_had(hang, entry, code, out, err, calls, tmp_path,
                                                                                     monkeypatch, capsys, worker_env):
    """替身 worker 的一个入口一直不作回答，命令行工具等到时限结束它：超时与输出不是合法 JSON 同归取不到（ADR 0036「4.」「5.」末段）。
    --capabilities 超时：plan 只降级按 scope 目标核对这一步，以退出码 0 结束，worker 依次收到 --capabilities 与 --match-steps（由本仓库的
    Nova worker 回答），那一步仍带「← 确定性」标注，标准错误恰是一句降级警告；run、本机 submit 与 list-deterministic 只问过
    --capabilities，以退出码 2 结束、标准输出为空，标准错误是各自的前缀接超时那一句（run 与 submit 之前是 plan 的进度行）。
    --match-steps 超时（能力自述由本仓库的 Nova worker 回答）：plan 以退出码 0 结束、那一步没有标注，标准错误恰是匹配查询取不到的那一句
    降级警告。用例只把等回答的时限缩短，见 `_shorten_the_wait_for`。"""
    asked = _relaying_worker(tmp_path, monkeypatch, hang=hang)
    _shorten_the_wait_for(monkeypatch, f"--{hang}")
    got = cli_exit(capsys, _STOPPING_ENTRIES[entry])
    assert (got.code, parse_output(got.out), got.err, asked()) == (code, out, err, calls)


# 拉起命令是一个不存在的文件 <P> 时 worker 起不来的那一句：操作系统给的错误点名那个文件
_NO_SUCH_WORKER = ("引擎 novaact 的 worker 起不来（[Errno 2] No such file or directory: '<P>'）——用的是「env GHERKAI_WORKER_NOVAACT_CMD」，"
                   "该命令不可执行或工作目录不可用？")


@pytest.mark.parametrize("worker, entry, code, out, err", [
    ("match_hello", "plan", 0, _plan_tree(_NAVIGATION_STEP),
     f"{_MATCH_DEGRADED}引擎 novaact 的 确定性 step 查询输出非 JSON：「hello」\n"),
    ("no_such_file", "plan", 0, _plan_tree(_NAVIGATION_STEP), f"{_MATCH_DEGRADED}{_NO_SUCH_WORKER}\n"),
    ("no_such_file", "run", 2, [], f"{_RUN_PROGRESS}引擎 novaact 的 worker 自述失败，拒绝运行：{_NO_SUCH_WORKER}\n"),
    ("no_such_file", "list-deterministic", 2, [], f"list-deterministic 失败：{_NO_SUCH_WORKER}\n"),
], ids=["match_hello-plan", "no_such_file-plan", "no_such_file-run", "no_such_file-list_deterministic"])
def test_match_query_that_cannot_be_had_leaves_the_engine_unannotated(worker, entry, code, out, err, tmp_path, monkeypatch, capsys,
                                                                      worker_env):
    """匹配查询本身取不到（ADR 0036「4.」）：能力自述由本仓库的 Nova worker 回答（合约定）而 --match-steps 输出 hello 加一个换行，或
    GHERKAI_WORKER_NOVAACT_CMD 是一个不存在的文件（worker 起不来，自述同样取不到）。两种下 plan 都以退出码 0 结束，那一步不带标注，
    标准错误恰是匹配查询取不到的那一句降级警告；worker 起不来时 run 与 list-deterministic 以退出码 2 结束、标准输出为空，标准错误是各自的
    前缀接起不来的那一句（run 之前是 plan 的进度行）。"""
    if worker == "match_hello":
        asked = _relaying_worker(tmp_path, monkeypatch, match_steps=(b"hello\n", b"", 0))
        calls = [["--capabilities"], ["--match-steps"]]
    else:
        _relaying_worker(tmp_path, monkeypatch)  # 只取它写下的 feature 与当前目录，拉起命令随即换成不存在的文件
        missing = tmp_path / "no-such-worker"
        monkeypatch.setenv("GHERKAI_WORKER_NOVAACT_CMD", shlex.quote(str(missing)))
        err = err.replace("<P>", str(missing))
        asked, calls = (lambda: []), []
    got = cli_exit(capsys, _STOPPING_ENTRIES[entry])
    assert (got.code, parse_output(got.out), got.err, asked()) == (code, out, err, calls)


_BOOM = "引擎 novaact 的 能力自述失败（退出码 3）：boom"


@pytest.mark.parametrize("entry, err", [
    ("run", f"{_RUN_PROGRESS}引擎 novaact 的 worker 自述失败，拒绝运行：{_BOOM}\n{_CAUSES_LINE}\n"),
    ("submit", f"{_SUBMIT_PROGRESS}引擎 novaact 的 worker 自述失败，拒绝运行：{_BOOM}\n{_CAUSES_LINE}\n"),
    ("plan", f"引擎 novaact 的 worker 自述失败，plan 拒绝出结果：{_BOOM}\n{_CAUSES_LINE}\n"),
    ("list-deterministic", f"list-deterministic 失败：{_BOOM}\n{_CAUSES_LINE}\n"),
], ids=["run", "submit", "plan", "list_deterministic"])
def test_self_description_exiting_nonzero_stops_every_entry_with_the_causes_on_the_next_line(entry, err, tmp_path, monkeypatch, capsys,
                                                                                             worker_env):
    """替身 worker 的 --capabilities 向标准错误写 boom 加一个换行、以 3 退出（ADR 0036「4.」例外与「5.」末段）：run、本机 submit、plan、
    list-deterministic 都以退出码 2 结束，标准输出为空，worker 只收到 --capabilities 一次调用（plan 不降级、没有发匹配查询）。标准错误是
    各自的前缀接 compose 给的那一句（worker 的报错去掉末尾的换行），下一行是两种常见成因，之后没有别的行；run 与 submit 之前是 plan 的
    进度行。"""
    asked = _relaying_worker(tmp_path, monkeypatch, capabilities=(b"", b"boom\n", 3))
    got = cli_exit(capsys, _STOPPING_ENTRIES[entry])
    assert (got, asked()) == (Exit(2, "", err), [["--capabilities"]])


# 合约定的能力自述末尾多一个不认识的键 future_key，它的值由用例填入；整行不到 200 个字节，说明里的输出开头就是整行
_CAPABILITIES_WITH_FUTURE_KEY = ('{"schema_version": %d, "engine": "novaact", "min_grace_s": 31, "targets": [{"device": "desktop", '
                                 '"ui_kinds": ["web"]}], "deterministic_steps": [], "model_id": "m", "future_key": %%s}'
                                 % WORKER_PROTOCOL_VERSION)


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
def test_self_description_with_a_non_json_constant_is_unavailable_at_every_entry(literal, tmp_path, monkeypatch, capsys, worker_env):
    """能力自述的不认识的键里有 NaN、Infinity 或 -Infinity：自述不是合法 JSON，与输出不是 JSON 同归取不到（ADR 0036「5.」末段），
    说明点名读到的是哪一个字面量，再附输出的开头。list-deterministic、run、本机 submit 依次以退出码 2 结束、标准输出为空，各只问过一次
    --capabilities；plan 降级（目标不核对、匹配查询照发、命中照标确定性）：以 0 结束，worker 依次收到 --capabilities 与 --match-steps
    （由本仓库的 Nova worker 回答），那一步带「← 确定性」标注，标准错误恰是一句降级警告。四个命令之后进程内的能力自述缓存为空：这份
    自述不进缓存（缓存了的话后一个命令取到它就不再问 worker）。"""
    line = _CAPABILITIES_WITH_FUTURE_KEY % literal
    assert len(line.encode()) < 200
    asked = _relaying_worker(tmp_path, monkeypatch, capabilities=(f"{line}\n".encode(), b"", 0))
    unavailable = f"引擎 novaact 的 能力自述输出非 JSON（其中的 {literal} 不属标准 JSON）：「{line}」"
    got = []
    for entry in ("list-deterministic", "run", "submit", "plan"):
        e = cli_exit(capsys, _STOPPING_ENTRIES[entry])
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
    "caps_long_integer": ("引擎 novaact 的 能力自述输出里有位数超出可读范围的整数："
                          "「" + _CAPS_LONG_HEAD + "1" * (200 - len(_CAPS_LONG_HEAD)) + "」"),
    "caps_infinite_grace": ("引擎 novaact 的 能力自述输出里有超出双精度浮点数范围的数字："
                            '「{"schema_version": ' + _P_TEXT + ', "engine": "novaact", "min_grace_s": 1e400, ' + _TARGETS_TEXT
                            + ', "deterministic_steps": [], "model_id": "m"}」'),
    "caps_infinite_in_a_step": ("引擎 novaact 的 能力自述输出里有超出双精度浮点数范围的数字："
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
    monkeypatch.setattr(m, "_start_background", lambda *a, **k: pytest.fail("执行前预检拒绝时不应起后台推进进程"))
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
    assert json.loads(out) == [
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


def test_self_description_whose_pattern_has_lone_surrogates_is_used_at_every_entry(tmp_path, monkeypatch, capsys, worker_env):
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

    def no_background(entry, *, owned):
        raise OSError("测试里不启动后台进程")

    monkeypatch.setattr(m, "schedule", fake_schedule)
    monkeypatch.setattr(m, "_start_background", no_background)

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
    assert json.loads(out) == [
        {"engine": "midscene", "available": True, "cmd": [sys.executable, script, "ok", "midscene"], "cwd": None,
         "source": "env GHERKAI_WORKER_MIDSCENE_CMD", "hint": None, "reason": None},
        {"engine": "novaact", "available": True, "cmd": [sys.executable, script, "caps_astral_pattern", "novaact"], "cwd": None,
         "source": "env GHERKAI_WORKER_NOVAACT_CMD", "hint": None, "reason": None}]
    rc, out, err = outcome(["list-deterministic", "--engine", "novaact", "--json"])
    assert (rc, err) == (0, "")
    assert json.loads(out) == {"engine": "novaact", "deterministic_steps": [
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
    monkeypatch.setattr(m, "_start_background", lambda *a, **k: pytest.fail("执行前预检拒绝时不应起后台推进进程"))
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
    assert json.loads(out) == [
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
                                                                                                  monkeypatch, capsys, worker_env):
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
    failure = (f"引擎 novaact 的 能力自述失败（退出码 2）：worker: steps 文件加载失败：{tmp_path.resolve() / 'steps' / 'bad.py'}：ValueError: "
               f"{sentence}")
    prefix = {"plan": "引擎 novaact 的 worker 自述失败，plan 拒绝出结果：", "list-deterministic": "list-deterministic 失败："}[entry]
    assert cli_exit(capsys, [*_STOPPING_ENTRIES[entry], "--steps-dir", str(steps)]) == Exit(2, "", f"{prefix}{failure}\n{_CAUSES_LINE}\n")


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
    assert (rc, cap.err) == (0, "（标注降级）引擎 novaact 的确定性命中查询失败，该引擎 step 无派发标注：引擎 novaact 的 确定性 step 查询输出里"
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
def test_match_answer_that_is_not_standard_json_degrades_plan(literal, tmp_path, monkeypatch, capsys, worker_env):
    """能力自述由本仓库的 Nova worker 回答（合约定），匹配查询的回答只是 NaN、Infinity 或 -Infinity 加一个换行（不属标准 JSON，按输出
    不是合法 JSON 处理）：匹配查询取不到，plan 以 0 结束、那一步没有标注，标准错误恰是那一句降级警告，写明读到的是哪一个，再附输出的
    开头（ADR 0036「4.」「回答的读法」）。"""
    asked = _relaying_worker(tmp_path, monkeypatch, match_steps=(f"{literal}\n".encode(), b"", 0))
    got = cli_exit(capsys, ["plan", "n.feature"])
    assert (got.code, parse_output(got.out), got.err, asked()) == (
        0, _plan_tree(_NAVIGATION_STEP),
        f"{_MATCH_DEGRADED}引擎 novaact 的 确定性 step 查询输出非 JSON（其中的 {literal} 不属标准 JSON）：「{literal}」\n",
        [["--capabilities"], ["--match-steps"]])


@pytest.mark.parametrize("output, head", [
    (b"Traceback (most recent call last):\n\tboom\n", "Traceback (most recent call last):\\n\\tboom"),
    ("first\u2028second\u2029third\x85fourth".encode(), "first\\u2028second\\u2029third\\x85fourth"),
    ("错".encode() * 67 + b"tail", "错" * 66),
    (b"x" * 200 + b"tail", "x" * 200),
], ids=["several-lines", "unicode-line-separators", "cut-inside-a-character", "cut-after-200-bytes"])
def test_listing_quotes_the_head_of_a_self_description_that_is_not_json_as_one_line_of_text(output, head, tmp_path, monkeypatch, capsys,
                                                                                            worker_env):
    """替身 worker 的 --capabilities 输出是 UTF-8 文本而不是合法 JSON（ADR 0036「5.」末段）：list-deterministic 以退出码 2 结束、标准输出
    为空，标准错误恰是一行，附带的输出开头是解码之后的文字、前后用「」括起：中间的换行与制表符、Unicode 的行分隔符与段落分隔符、别的
    控制字符写成看得见的转义；截取前 200 个字节（200 个 x 之后接 tail 时恰是 200 个 x）、截在字符边界上（67 个三字节的汉字共 201 个字节，
    第 67 个整个不显示）；末尾的换行不进括号。输出不是 UTF-8 的情形见 test_worker_output_that_is_not_utf8_is_said_to_be_not_utf8_text。"""
    asked = _relaying_worker(tmp_path, monkeypatch, capabilities=(output, b"", 0))
    got = cli_exit(capsys, ["list-deterministic", "--engine", "novaact"])
    assert (got, asked()) == (Exit(2, "", f"list-deterministic 失败：引擎 novaact 的 能力自述输出非 JSON：「{head}」\n"),
                              [["--capabilities"]])


# 替身 worker 写出的一段不是 UTF-8 的输出（0xff、0xfe 两个字节之后接「 not utf-8」与换行），与取不到的那一句里附带的开头：解不了的字节换成
# 替换符，末尾的换行不进括号
_NOT_UTF8_OUTPUT = b"\xff\xfe not utf-8\n"
_CAPABILITIES_NOT_UTF8 = "引擎 novaact 的 能力自述输出不是 UTF-8 编码的文本：「\ufffd\ufffd not utf-8」"


@pytest.mark.parametrize("answering, entry", [
    ("capabilities", "run"), ("capabilities", "plan"), ("capabilities", "list-engines --json"), ("capabilities", "list-deterministic"),
    ("match-steps", "plan"),
], ids=["capabilities-run", "capabilities-plan", "capabilities-list_engines_json", "capabilities-list_deterministic", "match_steps-plan"])
def test_worker_output_that_is_not_utf8_is_said_to_be_not_utf8_text(answering, entry, tmp_path, monkeypatch, capsys, worker_env):
    """替身 worker 的一个入口以 0 退出、标准输出是一段不是 UTF-8 的字节，另一个入口由本仓库的 Nova worker 回答（ADR 0037 决策 7「标准 JSON」
    条：说明照实写是哪一种）：说明说输出不是 UTF-8 编码的文本、附带解码之后的开头，不说成非 JSON，不带解码器的原话；仍归取不到。
    --capabilities 这样回答时：run 与 list-deterministic 以退出码 2 结束、标准输出为空，标准错误是各自的前缀接这一句（run 之前是 plan 的
    进度行）；plan 只降级按 scope 目标核对这一步，以退出码 0 结束、那一步仍带「← 确定性」标注，标准错误恰是一句降级警告；list-engines
    --json 以 0 结束，把 novaact 记为不可用、原因是这一句（midscene 没有定位到）。--match-steps 这样回答时 plan 以 0 结束、那一步没有
    标注，标准错误恰是匹配查询取不到的那一句降级警告。替身收到的调用序列整份比对。"""
    answer = (_NOT_UTF8_OUTPUT, b"", 0)
    asked = _relaying_worker(tmp_path, monkeypatch, **{answering.replace("-", "_"): answer})
    script = str(tmp_path / "relaying-worker" / "worker.py")
    argv = ["list-engines", "--json"] if entry == "list-engines --json" else _STOPPING_ENTRIES[entry]
    got = cli_exit(capsys, argv)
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
                                  f"{_MATCH_DEGRADED}引擎 novaact 的 确定性 step 查询输出不是 UTF-8 编码的文本：「\ufffd\ufffd not utf-8」\n",
                                  caps_then_match),
    }[(answering, entry)]
    out = json.loads(got.out) if entry == "list-engines --json" else parse_output(got.out)
    assert (got.code, out, got.err, asked()) == expected


def test_plan_quotes_the_head_of_a_match_answer_that_is_not_json_as_one_line_of_text(tmp_path, monkeypatch, capsys, worker_env):
    """能力自述由本仓库的 Nova worker 回答（合约定），匹配查询的回答是 first、U+2028、second、U+2029、third、U+0085、fourth（不是 JSON）：
    plan 以 0 结束、那一步没有标注，标准错误恰是匹配查询取不到的那一句降级警告，附带的输出开头里行分隔符、段落分隔符与控制字符写成
    看得见的转义，整句是一行（ADR 0036「4.」「5.」末段）。"""
    asked = _relaying_worker(tmp_path, monkeypatch, match_steps=("first\u2028second\u2029third\x85fourth".encode(), b"", 0))
    got = cli_exit(capsys, ["plan", "n.feature"])
    assert (got.code, parse_output(got.out), got.err, asked()) == (
        0, _plan_tree(_NAVIGATION_STEP),
        f"{_MATCH_DEGRADED}引擎 novaact 的 确定性 step 查询输出非 JSON：「first\\u2028second\\u2029third\\x85fourth」\n",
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
def test_match_answer_out_of_contract_ends_plan_with_exit_2(state, problem, as_json, tmp_path, monkeypatch, capsys, worker_env):
    """能力自述合约定，匹配查询的回答解析得出而不合约定（不是逐条对应的数组，或一条回答不是三种命中结果之一）：回答取到了而不合约定，
    plan 不降级、以退出码 2 结束，标准输出为空，标准错误恰是一行、写明是哪一处；人读与 --json 两种形态相同（ADR 0036「4.」「回答的读法」）。"""
    worker_env("novaact", state)
    monkeypatch.chdir(tmp_path)
    feat = tmp_path / "n.feature"
    feat.write_text('@engine:novaact\nFeature: f\n  Scenario: s\n    When "做点啥"\n', encoding="utf-8")
    assert m.main(["plan", str(feat), *(["--json"] if as_json else [])]) == 2
    cap = capsys.readouterr()
    assert (cap.out, cap.err) == ("", f"向引擎 worker 查询确定性 step 失败，plan 拒绝出结果：引擎 novaact 的 确定性 step 查询{problem}\n")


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


def test_plan_relays_the_match_query_refusal_without_a_trailing_blank_line(tmp_path, monkeypatch, capsys, worker_env):
    """能力自述合约定，worker 拒绝匹配查询的输入（stderr 一句、以换行结尾，以 2 退出）：plan 以退出码 2 结束、不降级，标准错误恰是
    转述 worker 那一句的一行——worker 报错末尾的换行不进转述，那一行之后没有空行（ADR 0036「4.」）。"""
    worker_env("novaact", "match_rejects")
    monkeypatch.chdir(tmp_path)
    feat = tmp_path / "n.feature"
    feat.write_text('@engine:novaact\nFeature: f\n  Scenario: s\n    When "做点啥"\n', encoding="utf-8")
    assert m.main(["plan", str(feat)]) == 2
    cap = capsys.readouterr()
    sentence = f"worker: 匹配查询的输入不合这个 worker 的 worker 协议版本 {WORKER_PROTOCOL_VERSION} 的形态，没有回答。"
    assert (cap.out, cap.err) == ("", "向引擎 worker 查询确定性 step 失败，plan 拒绝出结果（否则标注静默缺失，即定制 step 被悄悄换成 AI）："
                                      f"引擎 novaact 的 确定性 step 查询失败（退出码 2）：{sentence}\n")


def test_doctor_tail_line_follows_the_kind_of_miss_not_its_wording(tmp_path, monkeypatch, capsys, worker_env):
    """尾行点不点名一个没有定位到的引擎，看定位链给的是哪一类结果（四级全 miss 不点名、第 1 级解析不了点名），不看指引的文字。"""
    worker_env("midscene", "available")
    monkeypatch.chdir(tmp_path)
    real = compose.resolve_worker_cmd

    def locate(kind):
        def fake(engine, *, version):
            if engine != "novaact":
                return real(engine, version=version)
            raise kind(engine, "env GHERKAI_WORKER_NOVAACT_CMD 的值无法解析" if kind is compose.WorkerNotFoundError else "未找到")
        return fake

    monkeypatch.setattr(compose, "resolve_worker_cmd", locate(compose.WorkerNotFoundError))
    assert m.main(["doctor"]) == 0
    assert "不可用的引擎" not in capsys.readouterr().out
    monkeypatch.setattr(compose, "resolve_worker_cmd", locate(compose.WorkerOverrideUnparsableError))
    assert m.main(["doctor"]) == 0
    assert "不可用的引擎：novaact（原因见 engines.novaact 一行）" in capsys.readouterr().out
    assert m.main(["doctor", "--json"]) == 0  # --json 不为此另加键
    assert set(json.loads(capsys.readouterr().out)) == {"ok", "checks"}


def test_list_engines_reads_the_project_config_and_steps_dir(tmp_path, monkeypatch, capsys, worker_env):
    """list-engines 读项目配置文件，steps 目录与 doctor 由同一处解析（选项 > 环境变量 > 配置文件 > ./steps）：配置文件给的 steps-dir 交给
    worker；配置文件给的 steps-dir 不是目录、配置文件有未知键或显式给的路径不存在，都在入口以退出码 2 结束、标准输出为空。"""
    worker_env("novaact", "available")
    proj = tmp_path / "proj"
    (proj / "my-steps").mkdir(parents=True)
    monkeypatch.chdir(proj)
    seen: list[object] = []

    def spy(engine, *, cli_version, steps_dir):
        seen.append(steps_dir)
        return _REAL_CHECK_ENGINE(engine, cli_version=cli_version, steps_dir=steps_dir)

    monkeypatch.setattr(compose, "check_engine", spy)
    (proj / "gherkai.toml").write_text('[common]\nsteps-dir = "my-steps"\n', encoding="utf-8")
    assert m.main(["list-engines", "--json"]) == 0
    assert {r["engine"]: r["available"] for r in json.loads(capsys.readouterr().out)} == {"novaact": True, "midscene": False}
    assert seen and set(seen) == {str((proj / "my-steps").resolve())}
    other = tmp_path / "other-steps"
    other.mkdir()
    seen.clear()
    assert m.main(["list-engines", "--json", "--steps-dir", str(other)]) == 0  # 选项优先于配置文件
    capsys.readouterr()
    assert set(seen) == {str(other.resolve())}

    (proj / "gherkai.toml").write_text('[common]\nsteps-dir = "gone"\n', encoding="utf-8")
    for argv in (["list-engines", "--json"], ["list-engines"]):
        assert m.main(argv) == 2
        cap = capsys.readouterr()
        assert cap.out == "" and len(cap.err.strip().splitlines()) == 1
        assert str(proj / "gherkai.toml") in cap.err and "gone" in cap.err
    (proj / "gherkai.toml").write_text('[common]\nno-such-key = 1\n', encoding="utf-8")
    assert m.main(["list-engines", "--json"]) == 2
    cap = capsys.readouterr()
    assert cap.out == "" and "不认识的键 no-such-key" in cap.err
    assert m.main(["list-engines", "--json", "--config", str(tmp_path / "nope.toml")]) == 2
    cap = capsys.readouterr()
    assert cap.out == "" and "nope.toml" in cap.err


def _table_rows(out: str) -> dict[str, list[str]]:
    """list-engines 的人读表按列拆开：引擎 → [引擎, 状态, 拉起命令, 来源, 说明]，各格去掉两侧空白。测试里的输出宽度不折行；每个引擎
    恰好一行，在转成字典之前核对（否则同一引擎的第二行会盖住第一行）。"""
    found: list[list[str]] = []
    for line in out.splitlines():
        cells = [cell.strip() for cell in line.split("│")[1:-1]]
        if cells and cells[0] in ("novaact", "midscene"):
            found.append(cells)
    assert sorted(cells[0] for cells in found) == ["midscene", "novaact"], [cells[0] for cells in found]
    return {cells[0]: cells for cells in found}


# 没有定位到的引擎的处置指引（ADR 0041 决策三 list-engines 一条）：两条出路——安装的命令，与用环境变量显式指向 worker 的办法，变量名
# 是这个引擎自己的。照现文手写，期望不取自生产代码
_NOT_FOUND_HINTS = {
    "novaact": "引擎 novaact 的 worker 运行时未找到。装法：uv tool install 'gherkai[local]'（worker 与 CLI 同一个 venv，离线可用）；"
               "或用 env GHERKAI_WORKER_NOVAACT_CMD（+ 可选 GHERKAI_WORKER_NOVAACT_CWD）显式指向自建/仓库内 worker",
    "midscene": "引擎 midscene 的 worker 运行时未找到。装法：npm i -g @gherkai/worker-midscene（需 Node ≥ 22）；"
                "或用 env GHERKAI_WORKER_MIDSCENE_CMD（+ 可选 GHERKAI_WORKER_MIDSCENE_CWD）显式指向自建/仓库内 worker",
}


def _listed_engine(tmp_path: Path, engine: str, mode: str) -> dict:
    """`worker_env` 按 mode 摆好的一个引擎在 list-engines --json 里应得的一项：拉起命令是那个假 worker（显式覆写），协议版本 1 的不可用、
    写原因，没有定位到的写处置指引。"""
    if mode == "missing":
        return {"engine": engine, "available": False, "cmd": None, "cwd": None, "source": None, "hint": _NOT_FOUND_HINTS[engine],
                "reason": None}
    cmd = [sys.executable, str(tmp_path / "fake_worker.py"), "ok" if mode == "available" else mode, engine]
    reason = None if mode == "available" else (
        f"引擎 {engine} 的 worker（{' '.join(cmd)}）报出的 worker 协议版本是 1，本机 gherkai 1.5.0 是 2")
    return {"engine": engine, "available": mode == "available", "cmd": cmd, "cwd": None,
            "source": f"env GHERKAI_WORKER_{engine.upper()}_CMD", "hint": None, "reason": reason}


@pytest.mark.parametrize("nova, mid", [("available", "mismatch"), ("mismatch", "missing"), ("missing", "available")])
def test_list_engines_human_table_shows_each_state_with_its_reason_or_hint(nova, mid, tmp_path, monkeypatch, capsys, worker_env):
    """人读形态每个引擎恰好一行、三种状态之一：可用的说明列是「-」，不可用的写原因（与 --json 的 reason 同一句），没有定位到的写处置指引
    （两个引擎各有一格：安装的命令，与用这个引擎自己的环境变量显式指向 worker）；退出码 0，标准错误为空。两种形态都整份比对：人读形态
    是说明行与解析出的整张表，--json 是整份文档；期望按摆好的状态手写（拉起命令按假 worker 的路径拼出）。"""
    worker_env("novaact", nova)
    worker_env("midscene", mid)
    monkeypatch.chdir(tmp_path)
    expected = [_listed_engine(tmp_path, "midscene", mid), _listed_engine(tmp_path, "novaact", nova)]

    got = cli_exit(capsys, ["list-engines", "--json"])
    assert (got.code, json.loads(got.out), got.err) == (0, expected, "")

    rows = [[e["engine"], "可用" if e["available"] else ("未定位到" if e["cmd"] is None else "不可用"),
             " ".join(e["cmd"]) if e["cmd"] else "-", e["source"] or "-", "-" if e["available"] else (e["reason"] or e["hint"])]
            for e in expected]
    got = cli_exit(capsys, ["list-engines"])
    assert (got.code, parse_output(got.out), got.err) == (
        0, ["本机各引擎能否使用（找到 worker 之后各问一次能力自述）：", Table(["引擎", "状态", "拉起命令", "来源", "说明"], rows)], "")


def _mixed_feature(tmp_path: Path) -> Path:
    feat = tmp_path / "mixed.feature"
    feat.write_text('Feature: mixed\n  @engine:midscene\n  Scenario: a\n    When "做点啥"\n'
                    '  @engine:novaact\n  Scenario: b\n    When "做点啥"\n', encoding="utf-8")
    return feat


def _record_spawns(monkeypatch) -> list[tuple[list[str], str | None]]:
    """从这一刻起按先后记下测试进程经 subprocess.Popen 起的每个子进程：命令行，与经环境变量传给它的 GHERKAI_STEPS_DIR（没有传时为
    None）。子进程照常起：拉起 worker（能力自述、匹配查询、job 模式）与本机 submit 的后台推进进程都经过这里。"""
    import subprocess

    spawned: list[tuple[list[str], str | None]] = []
    real = subprocess.Popen

    def popen(args, *rest, **kwargs):
        env = kwargs.get("env")
        spawned.append(([args] if isinstance(args, str) else [str(a) for a in args],
                        None if env is None else env.get("GHERKAI_STEPS_DIR")))
        return real(args, *rest, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", popen)
    return spawned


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
        text += (f"引擎 novaact 的 worker 自述失败，{outcome}：引擎 novaact 的 能力自述失败（退出码 3）：unrecognized arguments: --capabilities\n"
                 f"{_CAUSES_LINE}\n")
    return text


@pytest.mark.parametrize("nova, mid", [("available", "mismatch"), ("nonzero", "available"), ("nonzero", "mismatch"),
                                       ("nonzero", "missing")],
                         ids=["first-refused", "second-refused", "both-refused", "first-not-found"])
def test_plan_asks_every_engine_the_job_uses_and_gives_each_refusal(nova, mid, tmp_path, monkeypatch, capsys, worker_env):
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
    spawned = _record_spawns(monkeypatch)
    got = cli_exit(capsys, ["plan", str(feat), "--steps-dir", str(steps)])
    want_spawned = [(_capabilities_spawn(tmp_path, engine, mode), resolved)
                    for engine, mode in (("midscene", mid), ("novaact", nova)) if mode != "missing"]
    refusals = _mixed_refusals(tmp_path, nova, None if mid == "missing" else mid, outcome="plan 拒绝出结果")
    assert (got, spawned) == (Exit(2, "", refusals), want_spawned)


@pytest.mark.parametrize("nova, mid", [("available", "mismatch"), ("nonzero", "available"), ("nonzero", "mismatch"),
                                       ("nonzero", "missing")],
                         ids=["first-refused", "second-refused", "both-refused", "first-not-found"])
@pytest.mark.parametrize("command", ["run", "submit"])
def test_preflight_checks_every_engine_the_job_uses_and_gives_each_refusal(command, nova, mid, tmp_path, monkeypatch, capsys,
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
    spawned = _record_spawns(monkeypatch)
    got = cli_exit(capsys, argv)
    progress = "plan: 2 job(s)  (default_engine=novaact)\n"
    if command == "run":
        progress += (f"  - scope='{feat}:3' engine=midscene target=desktop/web scenarios=1\n"
                     f"  - scope='{feat}:6' engine=novaact target=desktop/web scenarios=1\n")
    want_spawned = [(_capabilities_spawn(tmp_path, engine, mode), resolved)
                    for engine, mode in (("midscene", mid), ("novaact", nova)) if mode != "missing"]
    assert (got, spawned) == (Exit(2, "", progress + _mixed_refusals(tmp_path, nova, mid, outcome="拒绝运行")), want_spawned)
    assert not (tmp_path / "r").exists()


def test_preflight_gives_each_engine_its_own_target_rejection(tmp_path, monkeypatch, capsys, worker_env):
    """两项目标检查同样逐引擎都做：两个引擎都不支持这次的测试目标时，每个不合的 job 各给一句（同一个引擎有两个 scope 不合就是两句），
    按引擎名、再按场景所在的行的次序，紧接在计划的进度行之后；以退出码 2 结束，不调度 job。"""
    worker_env("novaact", "available")
    worker_env("midscene", "available")
    monkeypatch.chdir(tmp_path)
    feat = tmp_path / "dev.feature"
    feat.write_text('@device:android\nFeature: f\n  @engine:midscene\n  Scenario: a\n    When "做点啥"\n'
                    '  @engine:midscene\n  Scenario: b\n    When "做点啥"\n'
                    '  @engine:novaact\n  Scenario: c\n    When "做点啥"\n', encoding="utf-8")
    spawned = _record_spawns(monkeypatch)
    got = cli_exit(capsys, ["run", str(feat), "--no-report"])
    tail = "（它支持：桌面网页）。请在这个 scope 的任一场景上加 @engine:<支持该目标的引擎>，或用 --default-engine 更改默认引擎；各引擎支持的目标见 gherkai doctor --backend local。"
    # 计划的进度行（总数一行、每个 scope 一行）之后就是拒绝的说明；起的子进程只有两个引擎各一次 --capabilities，没有以 job 模式拉起
    # worker
    assert (got, spawned) == (Exit(2, "", (
        "plan: 3 job(s)  (default_engine=novaact)\n"
        f"  - scope='{feat}:4' engine=midscene target=android/web scenarios=1\n"
        f"  - scope='{feat}:7' engine=midscene target=android/web scenarios=1\n"
        f"  - scope='{feat}:10' engine=novaact target=android/web scenarios=1\n"
        f"场景 {feat}:4 所在的 scope 要求在 Android 网页上执行，但它使用的引擎 midscene 不支持这个目标{tail}\n"
        f"场景 {feat}:7 所在的 scope 要求在 Android 网页上执行，但它使用的引擎 midscene 不支持这个目标{tail}\n"
        f"场景 {feat}:10 所在的 scope 要求在 Android 网页上执行，但它使用的引擎 novaact 不支持这个目标{tail}\n")),
        [(_capabilities_spawn(tmp_path, "midscene", "available"), None), (_capabilities_spawn(tmp_path, "novaact", "available"), None)])


@pytest.mark.parametrize("blank", ["", "   "], ids=["empty", "whitespace"])
def test_blank_working_directory_override_counts_as_not_given(blank, tmp_path, monkeypatch, capsys, worker_env):
    """工作目录的覆写为空或只含空白时按没有给（与拉起命令的覆写同一种读法）：worker 继承当前目录照常起来，list-engines --json 的 cwd 为
    null，doctor 的引擎行不写工作目录。"""
    worker_env("novaact", "available")
    monkeypatch.setenv("GHERKAI_WORKER_NOVAACT_CWD", blank)
    monkeypatch.chdir(tmp_path)
    assert m.main(["list-engines", "--json"]) == 0
    nova = {r["engine"]: r for r in json.loads(capsys.readouterr().out)}["novaact"]
    assert (nova["available"], nova["cwd"], nova["source"], nova["reason"]) == (True, None, "env GHERKAI_WORKER_NOVAACT_CMD", None)
    assert m.main(["doctor", "--json"]) == 0
    row = {(c["section"], c["name"]): c for c in json.loads(capsys.readouterr().out)["checks"]}[("engines", "novaact")]
    script = tmp_path / "fake_worker.py"
    assert (row["ok"], row["detail"]) == (True, f"{sys.executable} {script} ok novaact（env GHERKAI_WORKER_NOVAACT_CMD）")


@pytest.mark.parametrize("given", ["option", "config"])
def test_doctor_rejects_a_steps_dir_that_is_an_existing_regular_file(given, tmp_path, monkeypatch, capsys, worker_env):
    """显式给的 steps 目录是一个存在的普通文件：同样是目录有误，steps.dir 是必修项失败、一次也不问能力自述、以退出码 2 结束；经命令行
    选项与项目配置文件两种给法同一结果。"""
    worker_env("novaact", "available")
    worker_env("midscene", "available")
    monkeypatch.chdir(tmp_path)
    plain = tmp_path / "steps.txt"
    plain.write_text("不是目录\n", encoding="utf-8")
    argv = ["doctor", "--json"]
    if given == "option":
        argv += ["--steps-dir", str(plain)]
    else:
        (tmp_path / "gherkai.toml").write_text('[common]\nsteps-dir = "steps.txt"\n', encoding="utf-8")
    asked: list[str] = []
    real_query = compose.query_capabilities
    monkeypatch.setattr(compose, "query_capabilities", lambda engine, **kw: asked.append(engine) or real_query(engine, **kw))
    assert m.main(argv) == 2
    by = {(c["section"], c["name"]): c for c in json.loads(capsys.readouterr().out)["checks"]}
    steps_row = by[("steps", "dir")]
    assert (steps_row["ok"], steps_row["required"], steps_row["skipped"]) == (False, True, False)
    assert "steps.txt" in steps_row["detail"] and "不是目录" in steps_row["detail"]
    assert asked == []
    for engine in ("novaact", "midscene"):
        row = by[("engines", engine)]
        assert (row["ok"], row["required"], row["skipped"]) == (True, False, True), engine


def test_install_hint_on_every_exit_is_the_install_command(tmp_path, monkeypatch, capsys, worker_env):
    """两个引擎四级全 miss：doctor、list-engines（--json 与人读表）、run 与本机 submit 各自从真实的定位结果给出安装指引；从各出口的实际
    输出里取出那条命令、按 shell 分词，核到子命令与包的写法（照抄执行的是安装，不是别的操作），Midscene 一侧另核 Node 的版本。"""
    monkeypatch.chdir(tmp_path)
    scheduled: list[object] = []
    started: list[object] = []
    monkeypatch.setattr(m, "schedule", lambda *a, **k: scheduled.append(a))
    monkeypatch.setattr(m, "_start_background", lambda *a, **k: started.append(a))
    hints: dict[tuple[str, str], str] = {}
    assert m.main(["doctor", "--json"]) == 2
    by = {(c["section"], c["name"]): c for c in json.loads(capsys.readouterr().out)["checks"]}
    assert m.main(["list-engines", "--json"]) == 0
    listed = {r["engine"]: r for r in json.loads(capsys.readouterr().out)}
    assert m.main(["list-engines"]) == 0
    table = _table_rows(capsys.readouterr().out)
    for engine in ("novaact", "midscene"):
        hints[("doctor", engine)] = by[("engines", engine)]["detail"]
        hints[("list-engines --json", engine)] = listed[engine]["hint"]
        hints[("list-engines", engine)] = table[engine][4]
        feat = tmp_path / f"{engine}.feature"
        feat.write_text(f'@engine:{engine}\nFeature: f\n  Scenario: s\n    When "做点啥"\n', encoding="utf-8")
        for name, argv in (("run", ["run", str(feat), "--no-report"]),
                           ("submit", ["submit", str(feat), "--report-dir", str(tmp_path / "r")])):
            assert m.main(argv) == 2, (name, engine)
            last = capsys.readouterr().err.splitlines()[-1]
            prefix = "引擎运行时缺失，拒绝运行："
            assert last.startswith(prefix), (name, engine, last)
            hints[(name, engine)] = last.removeprefix(prefix)
    for (exit_name, engine), hint in hints.items():
        assert hint.startswith(f"引擎 {engine} 的 worker 运行时未找到。"), (exit_name, engine)
        assert _install_command(hint) == _INSTALL_COMMANDS[engine], (exit_name, engine)
    assert (scheduled, started) == ([], [])


def test_doctor_load_rows_give_each_available_engine_its_own_step_count(tmp_path, monkeypatch, capsys, worker_env):
    """两个引擎都可用而报出的确定性 step 条数不同：两行加载行各写各自那一次自述里的条数。"""
    worker_env("novaact", "available")
    worker_env("midscene", "extra_step")
    monkeypatch.chdir(tmp_path)
    assert m.main(["doctor", "--json"]) == 0
    by = {(c["section"], c["name"]): c for c in json.loads(capsys.readouterr().out)["checks"]}
    assert by[("steps", "load.midscene")]["detail"] == "2 条确定性 step（含内建）；无 steps/ 目录，仅内建"
    assert by[("steps", "load.novaact")]["detail"] == "1 条确定性 step（含内建）；无 steps/ 目录，仅内建"


def test_list_engines_names_the_full_steps_dir_path_it_was_given(tmp_path, monkeypatch, capsys, worker_env):
    """steps 目录有误的那一句点名传入的完整路径（人读与 --json 两种形态都是）：只报末级名称时读者会按当前目录去找。"""
    worker_env("novaact", "available")
    monkeypatch.chdir(tmp_path)
    given = tmp_path / "absent" / "steps"
    for argv in (["list-engines", "--json", "--steps-dir", str(given)], ["list-engines", "--steps-dir", str(given)]):
        assert m.main(argv) == 2
        cap = capsys.readouterr()
        assert cap.out == ""
        lines = cap.err.strip().splitlines()
        assert len(lines) == 1 and f"--steps-dir='{given}'" in lines[0], lines


@pytest.mark.parametrize("nova", ["mismatch", "override"])
def test_doctor_json_writes_no_naming_sentence_to_either_stream(nova, tmp_path, monkeypatch, capsys, worker_env):
    """doctor --json 下没有点名不可用引擎的那一句：标准输出只有一个 JSON 文档，标准错误为空（协议版本不同、覆写解析不了两种要点名的状态）。"""
    worker_env("novaact", nova)
    worker_env("midscene", "available")
    monkeypatch.chdir(tmp_path)
    assert m.main(["doctor", "--json"]) == 0
    cap = capsys.readouterr()
    assert cap.err == ""
    assert set(json.loads(cap.out)) == {"ok", "checks"}  # 整份标准输出解析成一个文档
    assert m.main(["doctor"]) == 0  # 对照：人读形态在同一状态下点名
    assert "不可用的引擎：novaact" in capsys.readouterr().out


def test_wrong_engine_answer_ends_each_stopping_exit_without_the_not_executed_sentence(tmp_path, monkeypatch, capsys, worker_env):
    """worker 自称别的引擎：run、本机 submit 与 list-deterministic 各在标准错误给出那一句、以退出码 2 结束，那一句之后不接「没有用它执行。」
    （它的改法是改正 worker 路径；在各出口的整份输出上核）。"""
    worker_env("novaact", "wrongengine")
    worker_env("midscene", "available")
    monkeypatch.chdir(tmp_path)
    feat = tmp_path / "n.feature"
    feat.write_text('@engine:novaact\nFeature: f\n  Scenario: s\n    When "做点啥"\n', encoding="utf-8")
    scheduled: list[object] = []
    started: list[object] = []
    monkeypatch.setattr(m, "schedule", lambda *a, **k: scheduled.append(a))
    monkeypatch.setattr(m, "_start_background", lambda *a, **k: started.append(a))
    sentence = "要问的是引擎 novaact 的 worker，回答的却自称 'midscene'——这个引擎的 worker 路径指错了？（检查 GHERKAI_WORKER_*_CMD）"
    for name, argv in (("run", ["run", str(feat), "--no-report"]),
                       ("submit", ["submit", str(feat), "--report-dir", str(tmp_path / "r")]),
                       ("list-deterministic", ["list-deterministic", "--engine", "novaact"])):
        assert m.main(argv) == 2, name
        cap = capsys.readouterr()
        assert cap.err.splitlines()[-1] == sentence, name
        assert "没有用它执行。" not in cap.out + cap.err, name
    assert (scheduled, started) == ([], [])
