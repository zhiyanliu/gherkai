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
from pathlib import Path

import pytest

from gherkai_cli import __main__ as m
from gherkai_core.model import JobResult, Status
from gherkai_core.schedule import Execution
from gherkai_core.wire import WORKER_PROTOCOL_VERSION
from gherkai_runtime import compose

from _exits import Table, cli_exit, parse_output

# 收集期取到的真实现：conftest 的 autouse 替身在用例运行时才装上
_REAL_QUERY_CAPABILITIES = compose.query_capabilities
_REAL_CHECK_ENGINE = compose.check_engine

# 假 worker：argv = <模式> <引擎> <旗标>。steps_broken 只在带着 steps 目录时以非零退出（使用方 step 加载失败），先于一切输出，
# 与真 worker 先加载 steps 目录一致；自述里的确定性 step 条数是内建一条，带 steps 目录时另加一条，extra_step 模式再多报一条。caps_ 开头的
# 几种模式在合约定的自述里多写一个不认识的键，值是不属 JSON 的那三个字面量之一；match_ 开头的几种模式自述合约定，匹配查询的回答换成
# MATCH_ANSWERS 里的那一份，match_rejects 像真 worker 拒绝匹配查询的输入那样向 stderr 写一句（以换行结尾）、以 2 退出
_FAKE_WORKER = r'''
import json, os, sys
mode, engine, flag = sys.argv[1], sys.argv[2], sys.argv[-1]
steps = os.environ.get("GHERKAI_STEPS_DIR")
CONSTANTS = {"caps_nan": "NaN", "caps_infinity": "Infinity", "caps_negative_infinity": "-Infinity"}
if flag == "--capabilities":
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
    if mode in CONSTANTS:
        print(json.dumps(caps)[:-1] + ', "future_key": ' + CONSTANTS[mode] + "}")
        sys.exit(0)
    print(json.dumps(caps))
    sys.exit(0)
if flag == "--match-steps":
    items = json.load(sys.stdin)
    if mode == "match_rejects":
        sys.stderr.write("worker: 匹配查询的输入不合这个 worker 的 worker 协议版本 %(protocol)d 的形态，没有回答。\n")
        sys.exit(2)
    MATCH_ANSWERS = {"match_nan": "NaN", "match_infinity": "Infinity", "match_negative_infinity": "-Infinity",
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
    monkeypatch.setattr(m._deploy, "resolve_provider", lambda name=None: (None, "没有部署 provider"))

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
    [(state, "missing", "none", "local") for state in _STATES + ["timeout_bad"]]
    + [("missing", state, "none", "local") for state in _STATES]
    # 两个引擎都定位到时，一个不可用而另一个可用：聚合项通过、退出码 0，尾行点名不可用的那个
    + [("mismatch", "available", "none", "local"), ("available", "nonzero", "none", "local"),
       ("override", "available", "none", "local"), ("badkeys", "notjson", "none", "local")]
    # 有 steps 目录：使用方 step 加载失败让这个引擎不可用，不单独成为必修项失败
    + [("steps_broken", "available", "ok", "local"), ("available", "steps_broken", "ok", "local"),
       ("steps_broken", "steps_broken", "ok", "local"), ("available", "available", "ok", "local"),
       ("mismatch", "missing", "ok", "local")]
    # steps 目录有误：不问自述，定位到的引擎与聚合项记未查；没有定位到的照常判出
    + [("available", "missing", "bad", "local"), ("mismatch", "override", "bad", "local"), ("missing", "missing", "bad", "local"),
       ("missing", "missing", "bad", "cloud"), ("steps_broken", "available", "bad", "cloud")]
    # 云端后端：聚合项降为可选。两个引擎都定位到而都不可用时以退出码 0 结束，尾行点名两个（本机后端下这个状态以退出码 2 结束、没有尾行）
    + [("nonzero", "missing", "none", "cloud"), ("missing", "missing", "none", "cloud"), ("available", "mismatch", "none", "cloud"),
       ("steps_broken", "missing", "ok", "cloud"), ("nonzero", "badkeys", "none", "cloud")]
)


def _stub_cloud(monkeypatch) -> None:
    """云端各段与本组无关：解析云端目标与其后的各行换成通过的身份一行，不连 AWS。"""
    monkeypatch.setattr(m.compose, "resolve_cloud_target", lambda **kw: object())
    monkeypatch.setattr(m, "_doctor_cloud", lambda args, target, add, cred_fail: add("aws", "identity", True, "身份 stub"))


@pytest.mark.parametrize("nova, mid, steps, backend", _CASES)
def test_doctor_list_engines_and_run_preflight_agree_on_every_engine_state(nova, mid, steps, backend, tmp_path, monkeypatch, capsys,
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
    cloud_args = []
    if backend == "cloud":
        _stub_cloud(monkeypatch)
        cloud_args = ["--backend", "cloud", "--prefix", "p-", "--region", "us-east-1"]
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
    rc = m.main(["doctor", "--json", *cloud_args, *steps_args])
    doctor_json = capsys.readouterr()
    doc = json.loads(doctor_json.out)
    # 不为区分「没有定位到」与「定位到而不可用」加键（要区分的调用方读 list-engines --json）：顶层只有这两个键，每一行（引擎行、
    # engines.any 与其余各行，三种结果都一样）只带契约页写的六个公共键。云端各段换成了替身，带结构化字段的 backend.data_versions 不出现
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

    # 聚合项由引擎行推出；本机后端必修，云端可选
    any_row = by[("engines", "any")]
    wants = set(expected.values())
    if "available" in wants:
        assert (any_row["ok"], any_row["required"], any_row["skipped"]) == (True, backend == "local", False)
    elif "unchecked" in wants:
        assert (any_row["ok"], any_row["required"], any_row["skipped"]) == (True, False, True)
    else:
        assert (any_row["ok"], any_row["required"], any_row["skipped"]) == (False, backend == "local", False)
        # 指向两个引擎行；被拒绝的只说本机执行（云端后端的 submit 不查本机 worker），两种后端同一句
        assert any_row["detail"] == ("两个引擎都不可用（见上两行），用到它们的 run 与本机后端的 submit 在执行之前同样会被拒绝："
                                     "本机后端一个 job 也起不来（只提交云端后端的人可忽略本项）")
    steps_row = by[("steps", "dir")]
    assert (steps_row["ok"], steps_row["required"]) == ((False, True) if steps == "bad" else (True, False))
    want_rc = 2 if steps == "bad" or (backend == "local" and "available" not in wants) else 0
    assert rc == want_rc

    # ---- 人读形态的尾行：以退出码 0 结束时点名定位到却不可用的与显式覆写解析不了的引擎 ----
    assert m.main(["doctor", *cloud_args, *steps_args]) == want_rc
    human = capsys.readouterr()
    out = human.out
    assert "没有用它执行" not in out + human.err and "数据版本相同的两方才能一起使用" not in out + human.err
    named = [e for e in ("midscene", "novaact") if expected[e] == "unavailable" or modes[e] == "override"]
    if want_rc == 0 and named:
        # 整句相等：点名的引擎、指向的引擎行，以及被拒绝的只是本机执行（云端后端那几格同样是这一句，云端的 submit 不查本机 worker）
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
    for name, argv, want in (("doctor", ["doctor", "--json"], 0), ("list-engines", ["list-engines", "--json"], 0),
                             ("run", ["run", str(feat), "--no-report"], 2),
                             ("submit", ["submit", str(feat), "--report-dir", str(tmp_path / "r")], 2),
                             ("plan", ["plan", str(feat)], 2), ("list-deterministic", ["list-deterministic"], 2)):
        entry["name"] = name
        assert m.main(argv) == want, name
    err = capsys.readouterr().err
    # run 与 submit 停下时照各自既定的写法：协议版本不同的整句带「没有用它执行。」与固定话，doctor 与 list-engines 不带
    assert err.count("没有用它执行。数据版本相同的两方才能一起使用。") == 4
    resolved = str(steps.resolve())
    assert sorted(calls) == sorted([("doctor", "midscene", resolved), ("doctor", "novaact", resolved),
                                    ("list-engines", "midscene", resolved), ("list-engines", "novaact", resolved),
                                    ("run", "novaact", resolved), ("submit", "novaact", resolved)])


def test_override_that_cannot_be_parsed_and_bad_timeout_keep_each_entry_order(tmp_path, monkeypatch, capsys, worker_env):
    """Nova 的显式拉起命令引号不配对、同时 NOVA_ACT_TIMEOUT_S 取值不合法：run 先报定位失败，plan 与 list-deterministic 先报超时配置
    不合法（plan 对定位不到降级，先定位会让它降级之后以 0 结束），三者都以退出码 2 结束；doctor 与 list-engines 按定位在先记没有定位到。"""
    worker_env("novaact", "override")
    monkeypatch.setenv("NOVA_ACT_TIMEOUT_S", "abc")
    monkeypatch.chdir(tmp_path)
    feat = tmp_path / "n.feature"
    feat.write_text('Feature: f\n  Scenario: s\n    When "做点啥"\n', encoding="utf-8")
    monkeypatch.setattr(m, "schedule", lambda *a, **k: pytest.fail("不应起 job"))
    assert m.main(["run", str(feat), "--no-report"]) == 2
    ran = capsys.readouterr()
    last = ran.err.strip().splitlines()[-1]
    # 不提超时配置：落在 run 的整份输出上看，不只看最后一行
    assert last.startswith("引擎运行时缺失，拒绝运行：env GHERKAI_WORKER_NOVAACT_CMD 的值无法解析")
    assert "NOVA_ACT_TIMEOUT_S" not in ran.out + ran.err
    assert m.main(["plan", str(feat)]) == 2
    last = capsys.readouterr().err.strip().splitlines()[-1]
    assert last.startswith("引擎 novaact 的 worker 自述失败，plan 拒绝出结果：环境变量 NOVA_ACT_TIMEOUT_S 须是正整数秒")
    assert m.main(["list-deterministic", "--engine", "novaact"]) == 2
    last = capsys.readouterr().err.strip().splitlines()[-1]
    assert last.startswith("list-deterministic 失败：环境变量 NOVA_ACT_TIMEOUT_S 须是正整数秒")
    assert m.main(["list-engines", "--json"]) == 0
    nova = {r["engine"]: r for r in json.loads(capsys.readouterr().out)}["novaact"]
    assert nova["available"] is False and nova["cmd"] is None and _OVERRIDE_HINT in nova["hint"] and nova["reason"] is None
    # 指引点名这个环境变量，并给出两条出路：修正引号，或取消它改用已安装的 worker
    hint = nova["hint"]
    assert "GHERKAI_WORKER_NOVAACT_CMD" in hint
    assert "修正引号" in hint and "unset 它" in hint


@pytest.mark.parametrize("state", ["missing", "unstartable", "notjson", "nonzero", "steps_broken"])
def test_stopping_entries_keep_their_own_wording_for_each_kind_of_failure(state, tmp_path, monkeypatch, capsys, worker_env):
    """feature 只用 novaact、midscene 正常时，run、本机 submit、plan 与 list-deterministic 对 novaact 的各类失败照各自既定的写法结束
    （ADR 0037 决策 7「doctor」一段本机一条：这几个入口的输出不因 doctor 与 list-engines 用上同一处判断而改变；决策 3「miss 语义」条）：
    - 四级全 miss：run 与 submit 写「引擎运行时缺失，拒绝运行：」接安装指引；plan 降级、以退出码 0 结束，标准错误只有一句
      「（标注降级）」开头的警告（桌面 job 不出目标核对降级那一句）；
    - 起不来、输出不是合法 JSON：run 与 submit 写「引擎 novaact 的 worker 自述失败，拒绝运行：」接那一次失败的消息，plan 降级；
    - 以非零退出、带着 steps 目录时使用方 step 加载失败：四个入口都以退出码 2 结束（plan 带着解析到的 steps 目录问自述，在那一步就结束），
      两种常见成因那一句在消息之后另起一行。
    list-deterministic 在这三类失败下都以退出码 2 结束，标准错误里有那一次失败的消息。那一次失败的消息取 list-engines 对同一状态给的
    hint 或 reason（同一处判断）。"""
    worker_env("novaact", state)
    worker_env("midscene", "available")
    monkeypatch.chdir(tmp_path)
    steps_args = []
    if state == "steps_broken":
        (tmp_path / "proj-steps").mkdir()
        steps_args = ["--steps-dir", str(tmp_path / "proj-steps")]
    feat = tmp_path / "n.feature"
    feat.write_text('@engine:novaact\nFeature: f\n  Scenario: s\n    When "做点啥"\n', encoding="utf-8")
    monkeypatch.setattr(m, "schedule", lambda *a, **k: pytest.fail("执行前预检拒绝时不应起 job"))
    monkeypatch.setattr(m, "_start_background", lambda *a, **k: pytest.fail("执行前预检拒绝时不应起后台推进进程"))
    assert m.main(["list-engines", "--json", *steps_args]) == 0
    nova = {r["engine"]: r for r in json.loads(capsys.readouterr().out)}["novaact"]

    def stderr_of(argv: list[str]) -> tuple[int, str]:
        rc = m.main(argv)
        return rc, capsys.readouterr().err

    run = stderr_of(["run", str(feat), "--no-report", *steps_args])
    submit = stderr_of(["submit", str(feat), "--report-dir", str(tmp_path / "r"), *steps_args])
    plan = stderr_of(["plan", str(feat), *steps_args])
    listed = stderr_of(["list-deterministic", "--engine", "novaact", *steps_args])
    causes = compose.SELF_DESCRIBE_CAUSES
    if state == "missing":
        hint = nova["hint"]
        for name, (rc, err) in (("run", run), ("submit", submit)):
            assert (rc, err.splitlines()[-1]) == (2, f"引擎运行时缺失，拒绝运行：{hint}"), name
        assert plan[0] == 0
        assert len(plan[1].splitlines()) == 1 and plan[1].startswith("（标注降级）")
        assert listed[0] == 2 and hint in listed[1]
    elif state in ("unstartable", "notjson"):
        reason = nova["reason"]
        for name, (rc, err) in (("run", run), ("submit", submit)):
            assert (rc, err.splitlines()[-1]) == (2, f"引擎 novaact 的 worker 自述失败，拒绝运行：{reason}"), name
        assert plan[0] == 0 and plan[1].startswith("（标注降级）")
        assert listed == (2, f"list-deterministic 失败：{reason}\n")
    else:
        # 那一次失败的消息：退出码与 worker 报错的尾部，报错以换行结尾、转述时不带这个换行。list-engines 的原因是它接成因，同在一句里
        # （只陈述事实）；停下的入口在它之后另起一行写成因：报错的最后一行之后紧接成因那一行，中间没有空行
        failure = f"引擎 novaact 的 能力自述失败（退出码 {3 if state == 'nonzero' else 1}）：{_FAKE_WORKER_ERRORS[state]}"
        assert nova["reason"] == f"{failure}{causes}"
        for name, (rc, err) in (("run", run), ("submit", submit)):
            assert (rc, err.splitlines()[-2:]) == (2, [f"引擎 novaact 的 worker 自述失败，拒绝运行：{failure}", causes]), name
        # plan 在问自述那一步就结束：标准错误只有这两行
        assert plan == (2, f"引擎 novaact 的 worker 自述失败，plan 拒绝出结果：{failure}\n{causes}\n")
        # 清单命令的前缀点名失败的是它自己（「list-deterministic 失败：」）
        assert listed == (2, f"list-deterministic 失败：{failure}\n{causes}\n")


@pytest.mark.parametrize("state, literal", [("caps_nan", "NaN"), ("caps_infinity", "Infinity"), ("caps_negative_infinity", "-Infinity")])
def test_self_description_with_a_non_json_constant_is_unavailable_at_every_entry(state, literal, tmp_path, monkeypatch, capsys,
                                                                                worker_env):
    """能力自述的不认识的键里有 NaN、Infinity 或 -Infinity：自述不是合法 JSON，与输出不是 JSON 同归取不到（ADR 0036「5.」末段），
    说明点名读到的是哪一个字面量。run、本机 submit 与 list-deterministic 以退出码 2 结束，plan 降级（目标不核对、匹配查询照发、
    命中照标确定性）以 0 结束，这份自述不进缓存。"""
    worker_env("novaact", state)
    monkeypatch.chdir(tmp_path)
    feat = tmp_path / "n.feature"
    feat.write_text('@engine:novaact\nFeature: f\n  Scenario: s\n    When "做点啥"\n', encoding="utf-8")
    monkeypatch.setattr(m, "schedule", lambda *a, **k: pytest.fail("执行前预检拒绝时不应起 job"))
    monkeypatch.setattr(m, "_start_background", lambda *a, **k: pytest.fail("执行前预检拒绝时不应起后台推进进程"))
    unavailable = f"引擎 novaact 的 能力自述输出非 JSON（其中的 {literal} 不属标准 JSON）："
    assert m.main(["list-deterministic", "--engine", "novaact"]) == 2
    err = capsys.readouterr().err
    assert err.startswith(f"list-deterministic 失败：{unavailable}"), err
    assert len(err.splitlines()) == 1, err
    for argv in (["run", str(feat), "--no-report"], ["submit", str(feat), "--report-dir", str(tmp_path / "r")]):
        assert m.main(argv) == 2, argv
        assert capsys.readouterr().err.splitlines()[-1].startswith(f"引擎 novaact 的 worker 自述失败，拒绝运行：{unavailable}"), argv
    assert m.main(["plan", str(feat)]) == 0
    err = capsys.readouterr().err
    assert err.startswith(f"（标注降级）引擎 novaact 的能力自述取不到，命中的确定性 step 不按 scope 目标核对、一律标为确定性：{unavailable}"), err
    assert len(err.splitlines()) == 1, err
    assert compose._CAPABILITIES_CACHE == {}


@pytest.mark.parametrize("state, why", [
    ("match_nan", "输出非 JSON（其中的 NaN 不属标准 JSON）："), ("match_infinity", "输出非 JSON（其中的 Infinity 不属标准 JSON）："),
    ("match_negative_infinity", "输出非 JSON（其中的 -Infinity 不属标准 JSON）："),
])
def test_match_answer_that_is_not_standard_json_degrades_plan(state, why, tmp_path, monkeypatch, capsys, worker_env):
    """能力自述合约定，匹配查询的回答是 NaN、Infinity 或 -Infinity（不属标准 JSON，按输出不是合法 JSON 处理）：匹配查询取不到，plan 以 0
    结束、这个引擎的 step 没有标注，标准错误只有那一句降级警告，写明读到的是哪一个（ADR 0036「4.」「回答的读法」）。"""
    worker_env("novaact", state)
    monkeypatch.chdir(tmp_path)
    feat = tmp_path / "n.feature"
    feat.write_text('@engine:novaact\nFeature: f\n  Scenario: s\n    When "做点啥"\n', encoding="utf-8")
    assert m.main(["plan", str(feat)]) == 0
    cap = capsys.readouterr()
    assert "← 确定性" not in cap.out
    assert cap.err.startswith(f"（标注降级）引擎 novaact 的确定性命中查询失败，该引擎 step 无派发标注：引擎 novaact 的 确定性 step 查询{why}"), cap.err
    assert len(cap.err.splitlines()) == 1, cap.err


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


def _nonblank(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.strip()]


@pytest.mark.parametrize("nova, mid", [("available", "mismatch"), ("nonzero", "available"), ("nonzero", "mismatch"),
                                       ("nonzero", "missing")],
                         ids=["first-refused", "second-refused", "both-refused", "first-not-found"])
def test_plan_asks_every_engine_the_job_uses_and_gives_each_refusal(nova, mid, tmp_path, monkeypatch, capsys, worker_env):
    """plan 在标注之前对这次用到的每个引擎各取一次能力自述（ADR 0037 决策 4「加载失败 fail-loud」，与 run、submit 的执行前预检同一句）：
    一个引擎被拒绝不跳过其余，被拒绝的引擎各给出自己的说明，按引擎名的次序；有任一个被拒绝即以退出码 2 结束，标准输出为空，不发匹配
    查询。没有定位到的引擎在 plan 里只是降级、不算被拒绝（ADR 0037 决策 3「miss 语义」），它之后的引擎照样被问到。"""
    worker_env("novaact", nova)
    worker_env("midscene", mid)
    steps = tmp_path / "proj-steps"
    steps.mkdir()
    monkeypatch.chdir(tmp_path)
    feat = _mixed_feature(tmp_path)
    asked: list[tuple[str, object]] = []
    matched: list[str] = []
    real_query = compose.query_capabilities

    def recording_query(engine, **kw):
        asked.append((engine, kw.get("steps_dir")))
        return real_query(engine, **kw)

    monkeypatch.setattr(compose, "query_capabilities", recording_query)
    monkeypatch.setattr(compose, "match_deterministic", lambda engine, *a, **k: matched.append(engine) or [])
    script = tmp_path / "fake_worker.py"
    want: list[str] = []
    if mid == "mismatch":
        want.append(f"引擎 midscene 的 worker（{sys.executable} {script} mismatch midscene）报出的 worker 协议版本是 1，"
                    f"本机 gherkai 1.5.0 是 {WORKER_PROTOCOL_VERSION}，没有用它执行。数据版本相同的两方才能一起使用。")
    if nova == "nonzero":
        want += ["引擎 novaact 的 worker 自述失败，plan 拒绝出结果：引擎 novaact 的 能力自述失败（退出码 3）：unrecognized arguments: --capabilities",
                 "（以 worker 自己的报错为准…"]
    resolved = str(steps.resolve())
    rc = m.main(["plan", str(feat), "--steps-dir", str(steps)])
    cap = capsys.readouterr()
    assert rc == 2
    assert asked == [("midscene", resolved), ("novaact", resolved)]  # 两个引擎都问到，各一次，带同一个目录
    refusals = _nonblank(cap.err)
    assert len(refusals) == len(want), refusals
    for got, expected in zip(refusals, want):
        assert got.startswith(expected[:-1]) if expected.endswith("…") else got == expected, got
    assert cap.out == "" and matched == []


@pytest.mark.parametrize("nova, mid", [("available", "mismatch"), ("nonzero", "available"), ("nonzero", "mismatch"),
                                       ("nonzero", "missing")],
                         ids=["first-refused", "second-refused", "both-refused", "first-not-found"])
def test_preflight_checks_every_engine_the_job_uses_and_gives_each_refusal(nova, mid, tmp_path, monkeypatch, capsys, worker_env):
    """执行前预检对这次用到的每个引擎都核一遍（ADR 0037 决策 4「加载失败 fail-loud」：对本 run 用到的每个引擎以自述入口恒探一次）：
    按引擎名的次序，定位到的各问一次能力自述、带同一个解析到的 steps 目录，没有定位到的不问；一个引擎被拒绝（没有定位到也是）不跳过
    其余；被拒绝的引擎各给出自己的说明（写法与只用到它一个时相同），有任一个被拒绝即以退出码 2 结束，run 不调度 job，本机 submit 不起
    后台推进进程。询问只记执行前预检期间的：执行前预检通过之后计算停止宽限期的那次询问也会问到引擎，整条命令的询问记录分不出两者。"""
    worker_env("novaact", nova)
    worker_env("midscene", mid)
    steps = tmp_path / "proj-steps"
    steps.mkdir()
    monkeypatch.chdir(tmp_path)
    feat = _mixed_feature(tmp_path)
    in_preflight = {"on": False}
    asked: list[tuple[str, object]] = []
    real_query = compose.query_capabilities
    real_preflight = m._preflight_worker_runtimes

    def recording_query(engine, **kw):
        if in_preflight["on"]:
            asked.append((engine, kw.get("steps_dir")))
        return real_query(engine, **kw)

    def preflight(*a, **kw):
        in_preflight["on"] = True
        try:
            return real_preflight(*a, **kw)
        finally:
            in_preflight["on"] = False

    monkeypatch.setattr(compose, "query_capabilities", recording_query)
    monkeypatch.setattr(m, "_preflight_worker_runtimes", preflight)
    scheduled: list[object] = []
    started: list[object] = []
    monkeypatch.setattr(m, "schedule", lambda *a, **k: scheduled.append(a))
    monkeypatch.setattr(m, "_start_background", lambda *a, **k: started.append(a))
    script = tmp_path / "fake_worker.py"
    # 各被拒绝引擎的说明（非空行）；成因那一句只核开头
    want: list[str] = []
    if mid == "mismatch":
        want.append(f"引擎 midscene 的 worker（{sys.executable} {script} mismatch midscene）报出的 worker 协议版本是 1，"
                    f"本机 gherkai 1.5.0 是 {WORKER_PROTOCOL_VERSION}，没有用它执行。数据版本相同的两方才能一起使用。")
    elif mid == "missing":
        want.append("引擎运行时缺失，拒绝运行：引擎 midscene 的 worker 运行时未找到。…")
    if nova == "nonzero":
        want += ["引擎 novaact 的 worker 自述失败，拒绝运行：引擎 novaact 的 能力自述失败（退出码 3）：unrecognized arguments: --capabilities",
                 "（以 worker 自己的报错为准…"]
    resolved = str(steps.resolve())
    want_asked = [(engine, resolved) for engine, mode in (("midscene", mid), ("novaact", nova)) if mode != "missing"]
    for name, argv in (("run", ["run", str(feat), "--no-report", "--steps-dir", str(steps)]),
                       ("submit", ["submit", str(feat), "--report-dir", str(tmp_path / "r"), "--steps-dir", str(steps)])):
        asked.clear()
        compose._CAPABILITIES_CACHE.clear()  # 两条命令是两个进程：不共用上一条命令的自述缓存
        rc = m.main(argv)
        cap = capsys.readouterr()
        assert rc == 2, name
        assert sorted(asked) == want_asked, name
        # 计划的进度行之后就是各被拒绝引擎的说明，按引擎名的次序，通过的那个引擎不出说明
        refusals = [line for line in _nonblank(cap.err) if not line.startswith(("plan:", "  - scope="))]
        assert len(refusals) == len(want), (name, refusals)
        for got, expected in zip(refusals, want):
            assert got.startswith(expected[:-1]) if expected.endswith("…") else got == expected, (name, got)
        assert cap.out == "", name
    assert (scheduled, started) == ([], [])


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
    scheduled: list[object] = []
    monkeypatch.setattr(m, "schedule", lambda *a, **k: scheduled.append(a))
    assert m.main(["run", str(feat), "--no-report"]) == 2
    cap = capsys.readouterr()
    lines = _nonblank(cap.err)
    # 第 1 到 4 行是计划的进度行（总数一行、每个 scope 一行），其后就是拒绝的说明
    assert lines[0].startswith("plan: 3 job(s)") and all(line.startswith("  - scope=") for line in lines[1:4]), lines
    tail = "（它支持：桌面网页）。请在这个 scope 的任一场景上加 @engine:<支持该目标的引擎>，或用 --default-engine 更改默认引擎；各引擎支持的目标见 gherkai doctor。"
    assert lines[4:] == [
        f"场景 {feat}:4 所在的 scope 要求在 Android 网页上执行，但它使用的引擎 midscene 不支持这个目标{tail}",
        f"场景 {feat}:7 所在的 scope 要求在 Android 网页上执行，但它使用的引擎 midscene 不支持这个目标{tail}",
        f"场景 {feat}:10 所在的 scope 要求在 Android 网页上执行，但它使用的引擎 novaact 不支持这个目标{tail}",
    ], lines[4:]
    assert cap.out == ""
    assert scheduled == []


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
