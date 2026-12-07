"""基础镜像两个镜像标注的写入与镜像构建的路径（ADR 0037 决策 5「两个镜像标注」条、决策 8「发布前镜像 gate」；键、取值与放哪些键见
ADR 0038「概念模型」节下「镜像标注」段）。

几处一起决定发出去的基础镜像带什么标注：两个引擎 Dockerfile 的 final stage（ARG、核对冒烟与 LABEL）、`.github/scripts/worker_labels.py`
（算出两个构建参数）、镜像构建 action `.github/actions/build-worker-image`（日常 CI 的镜像 gate、发布链的镜像 gate 与推往 GHCR 的构建
三处都调它）、本机构建的 `.github/scripts/image_gate.sh`，以及两边共用的 `stage_artifact.sh`（挑产物放进 context）与
`check_image_labels.sh`（读回两个标注比对）。真实构建要容器引擎，复合 action 的执行要 GitHub Actions，都不在这里；这里离线核得了的是：

- Dockerfile 里两个标注的键名与 `gherkai_runtime.names` 的常量相同，取值绑在 worker_labels.py 输出的两个构建参数上，两条 ARG 排在
  核对冒烟与 LABEL 之前；
- final stage 的核对冒烟：从 Dockerfile 取出那一条 RUN、交给 /bin/sh 执行（RUN 的 shell 形式由 shell 展开变量，Docker 不改写它），
  worker 换成打印给定自述的替身，另有一条用真实的 worker；覆盖没给参数、取值与自述不一致与一致三类；
- worker_labels.py 取哪些键、协议版本取自哪里、自述不合时怎样失败；
- 两个共用脚本与 image_gate.sh 以真实子进程执行，docker 与 uv 换成替身，比对退出码、两个输出流与发给 docker 的整份调用；
- 镜像构建 action 与调用它的 job 的结构（解析之后的 YAML 按整份步骤与整份 job 与写出的期望相比，只有另由执行用例核对、或不在本文件
  之内的几步脚本换成占位）：三处调用只差安装来源、推不推送与 tags，两遍构建的来源参数相同、build-args 只给名字、执行
  worker_labels.py 之前已装 uv、只在不推送时读回，gate 与 action 的各步不带 continue-on-error，PyPI 与 npm 依赖 gate，日常 CI 的
  镜像 gate 每次 push 与 PR 都执行；action 里的 shell 步骤取出来以子进程执行；action 与 image_gate.sh 构建那一步的安装阶段名、构建
  参数名与平台相同；images job 在版本镜像已存在时跳过 action，查询版本镜像与记 digest 两步的脚本以子进程执行；各条工作流里没有别的
  步骤构建镜像。
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import stat
import sys
from pathlib import Path

import pytest
import yaml

from _exits import (Dir, File, Raised, WorkerExit, json_doc, json_lines, matching, matching_text, outcome, process_exit, tree, typed,
                    worker_env)
from gherkai_core.wire import WORKER_PROTOCOL_VERSION
from gherkai_runtime import compose, names

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / ".github/scripts/worker_labels.py"
GATE = REPO / ".github/scripts/image_gate.sh"
STAGE = REPO / ".github/scripts/stage_artifact.sh"
READBACK = REPO / ".github/scripts/check_image_labels.sh"
ACTION = REPO / ".github/actions/build-worker-image/action.yml"
WORKFLOWS = REPO / ".github/workflows"
MIDSCENE = REPO / "engines/midscene"
NODE = shutil.which("node")
_NEEDS_NODE = pytest.mark.skipif(NODE is None, reason="需要 node 执行 midscene 镜像里的核对冒烟（CI 的 pytest 作业装了 Node 22）")
ENGINES = ("novaact", pytest.param("midscene", marks=_NEEDS_NODE))
LABEL_ENV = ("WORKER_PROTOCOL_VERSION", "WORKER_CAPABILITIES")


def _labels_mod():
    spec = importlib.util.spec_from_file_location("worker_labels", SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---- Dockerfile 的读法 ----------------------------------------------------------------------------------------------
def _instructions(engine: str) -> list[str]:
    """Dockerfile 的指令，按 Docker 的读法：注释行去掉，行尾 `\\` 的续行拼进同一条（反斜杠与换行一并去掉）。"""
    out: list[str] = []
    buf = ""
    for line in (REPO / "engines" / engine / "Dockerfile").read_text(encoding="utf-8").splitlines():
        if line.lstrip().startswith("#") or (not buf and not line.strip()):
            continue
        if line.endswith("\\"):
            buf += line[:-1]
            continue
        out.append(buf + line)
        buf = ""
    assert not buf, "Dockerfile 以续行结尾"
    return out


def _final_stage(engine: str) -> list[str]:
    ins = _instructions(engine)
    starts = [i for i, s in enumerate(ins) if re.fullmatch(r"FROM\s+\S+\s+AS\s+final", s, re.IGNORECASE)]
    assert len(starts) == 1, f"{engine} 的 Dockerfile 应恰有一个 final stage"
    return ins[starts[0] + 1:]


def _check_command(engine: str) -> str:
    """final stage 里执行能力自述、核对两个标注的那一条 RUN 的命令（shell 形式）。"""
    runs = [s[len("RUN "):] for s in _final_stage(engine) if s.startswith("RUN ") and "--capabilities" in s]
    assert len(runs) == 1, f"{engine} 的 final stage 应恰有一条执行 --capabilities 的 RUN"
    return runs[0]


def _labels(engine: str) -> dict[str, str]:
    """final stage 里 LABEL 指令写下的键与取值（取值去掉外层引号）。"""
    out: dict[str, str] = {}
    for s in _final_stage(engine):
        if s.startswith("LABEL "):
            out.update(re.findall(r'([\w.-]+)="([^"]*)"', s))
    return out


# ---- 替身与执行 -----------------------------------------------------------------------------------------------------
def _write_exec(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


_ABSENT = object()  # _self_description 的覆写值：去掉这个键


def _self_description(engine: str, /, **override) -> dict:
    """一份合约定的能力自述：除标注取的三个键外，还带随执行环境变化的键。"""
    targets = [{"device": "desktop", "ui_kinds": ["web"]}]
    if engine == "midscene":
        targets.append({"device": "android", "ui_kinds": ["web", "app"], "max_session_s": 8880})
    d = {"schema_version": WORKER_PROTOCOL_VERSION, "engine": engine, "min_grace_s": 63.5, "targets": targets,
         "deterministic_steps": [], "model_id": "some-model", "session_warmup": True}
    d.update(override)
    return {k: v for k, v in d.items() if v is not _ABSENT}


def _caps_label(self_description: dict) -> str:
    return json.dumps({k: self_description[k] for k in ("engine", "targets", "session_warmup") if k in self_description})


def _worker_env(tmp_path: Path, engine: str, *, fake: bool) -> dict[str, str]:
    """执行核对冒烟的环境：镜像里的 worker 换成替身（打印 FAKE_SELF_DESCRIPTION、以 FAKE_WORKER_EXIT 退出）或真实的 worker。其余只取
    `worker_env()` 那几项：宿主的 Python 警告开关一类设置不带进子进程，标准错误由此可以整份比。"""
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    env = worker_env()
    env["PATH"] = f"{bindir}{os.pathsep}{env.get('PATH', '')}"
    if engine == "novaact":
        # 镜像里的 `python` 是装了 worker 的解释器：这里指向执行测试的解释器，它的 `-m gherkai_worker_novaact` 就是真实的 worker。
        _write_exec(bindir / "python", f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
        if fake:
            pkg = tmp_path / "fakepkg" / "gherkai_worker_novaact"
            pkg.mkdir(parents=True, exist_ok=True)
            (pkg / "__init__.py").write_text("", encoding="utf-8")
            (pkg / "__main__.py").write_text(
                "import os, sys\nsys.stdout.write(os.environ['FAKE_SELF_DESCRIPTION'])\n"
                "sys.exit(int(os.environ.get('FAKE_WORKER_EXIT', '0')))\n", encoding="utf-8")
            env["PYTHONPATH"] = f"{pkg.parent}{os.pathsep}{env.get('PYTHONPATH', '')}"
    elif fake:
        _write_exec(bindir / "gherkai-worker-midscene",
                    '#!/bin/sh\nprintf \'%s\' "$FAKE_SELF_DESCRIPTION"\nexit "${FAKE_WORKER_EXIT:-0}"\n')
    else:
        _write_exec(bindir / "gherkai-worker-midscene", f'#!/bin/sh\ncd "{MIDSCENE}" && exec "{NODE}" --import tsx src/bin.mts "$@"\n')
    return env


def _run_check(tmp_path: Path, engine: str, labels: dict[str, str], *, self_description: dict | None = None,
               raw_self_description: str | None = None, worker_exit: int = 0) -> WorkerExit:
    """执行 final stage 的核对冒烟；labels 是传入的构建参数（没给的不设）。self_description 为 None 且没有 raw 时用真实的 worker。"""
    fake = self_description is not None or raw_self_description is not None
    env = _worker_env(tmp_path, engine, fake=fake)
    if fake:
        env["FAKE_SELF_DESCRIPTION"] = raw_self_description if raw_self_description is not None else json.dumps(self_description)
        env["FAKE_WORKER_EXIT"] = str(worker_exit)
    env.update(labels)
    return process_exit(["/bin/sh", "-c", _check_command(engine)], env=env, cwd=tmp_path, timeout=60)


def _good_labels(self_description: dict) -> dict[str, str]:
    return {"WORKER_PROTOCOL_VERSION": str(WORKER_PROTOCOL_VERSION), "WORKER_CAPABILITIES": _caps_label(self_description)}


# ---- Dockerfile：两个标注的键名、取值与构建参数 ------------------------------------------------------------------------
def test_label_key_constants():
    """协议版本标注的键名属跨版本不变的约定（ADR 0037 决策 7 约定六），各版本靠它读出镜像的协议版本：改了它，别的版本读不到。"""
    assert names.IMAGE_LABEL_WORKER_PROTOCOL_VERSION == "gherkai.worker-protocol-version"
    assert names.IMAGE_LABEL_WORKER_CAPABILITIES == "gherkai.worker-capabilities"


@pytest.mark.parametrize("engine", ["novaact", "midscene"])
def test_dockerfile_labels_match_names_constants_and_label_args(engine):
    """final stage 写下的 gherkai 标注恰是两个，键名与 names 的常量相同，取值是 worker_labels.py 输出的两个构建参数。"""
    m = _labels_mod()
    gherkai = {k: v for k, v in _labels(engine).items() if k.startswith("gherkai.")}
    assert gherkai == {
        names.IMAGE_LABEL_WORKER_PROTOCOL_VERSION: "${%s}" % m.PROTOCOL_VERSION_ARG,
        names.IMAGE_LABEL_WORKER_CAPABILITIES: "${%s}" % m.CAPABILITIES_ARG,
    }
    stage = _final_stage(engine)
    for arg in (m.PROTOCOL_VERSION_ARG, m.CAPABILITIES_ARG):
        assert f"ARG {arg}" in stage, f"final stage 没有声明 {arg}：RUN 与 LABEL 都读不到这个构建参数"
    # stage 里先引用、后声明的构建参数展开成空串：LABEL 排到 ARG 之前时标注是空的，核对冒烟排到 ARG 之前时每次构建都失败。
    last_arg = max(stage.index(f"ARG {arg}") for arg in (m.PROTOCOL_VERSION_ARG, m.CAPABILITIES_ARG))
    assert last_arg < stage.index("RUN " + _check_command(engine)), "两条 ARG 要排在核对冒烟之前"
    label_at = [i for i, s in enumerate(stage) if s.startswith("LABEL ") and "gherkai." in s]
    assert label_at and last_arg < min(label_at), "两条 ARG 要排在写两个标注的 LABEL 之前"


@pytest.mark.parametrize("engine", ["novaact", "midscene"])
def test_worker_command_is_the_dockerfile_entrypoint(engine):
    """worker_labels.py 在安装阶段的镜像里执行能力自述用的命令，就是 Dockerfile 的 CMD。"""
    cmd = [s for s in _final_stage(engine) if s.startswith("CMD ")]
    assert len(cmd) == 1
    command = tuple(_COMMAND[engine])
    assert (tuple(json.loads(cmd[0][len("CMD "):])), _labels_mod().WORKER_COMMAND[engine]) == (command, command)


# ---- final stage 的核对冒烟 -----------------------------------------------------------------------------------------
@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("given, missing", [
    ("none", LABEL_ENV),
    ("protocol_only", ("WORKER_CAPABILITIES",)),
    ("capabilities_only", ("WORKER_PROTOCOL_VERSION",)),
    ("both_empty", LABEL_ENV),
])
def test_check_fails_without_label_args(tmp_path, engine, given, missing):
    """说明只点名没给的参数，并说怎样构建。"""
    sd = _self_description(engine)
    good = _good_labels(sd)
    labels = {"none": {}, "protocol_only": {"WORKER_PROTOCOL_VERSION": good["WORKER_PROTOCOL_VERSION"]},
              "capabilities_only": {"WORKER_CAPABILITIES": good["WORKER_CAPABILITIES"]},
              "both_empty": {"WORKER_PROTOCOL_VERSION": "", "WORKER_CAPABILITIES": ""}}[given]
    assert _run_check(tmp_path, engine, labels, self_description=sd) == WorkerExit(1, "", (
        f"没有给构建参数 {' 与 '.join(missing)}。两个镜像标注的取值都以构建参数传入：在仓库根目录下用"
        " .github/scripts/image_gate.sh 构建；或先只构建安装阶段，用 .github/scripts/worker_labels.py 从这份镜像算出"
        "两个取值再传入，步骤见 .github/workflows/README.md\n"))
    # 说明里给出的两个脚本与那份步骤说明在仓库里都在（照着说明找得到）
    for path in (".github/scripts/image_gate.sh", ".github/scripts/worker_labels.py", ".github/workflows/README.md"):
        assert (REPO / path).is_file(), path


@pytest.mark.parametrize("engine", ENGINES)
def test_check_passes_when_labels_match_self_description(tmp_path, engine):
    """只比标注里有的键：自述里随执行环境变化的键（停止宽限下限、模型、确定性 step 清单）不比。"""
    sd = _self_description(engine)
    assert _run_check(tmp_path, engine, _good_labels(sd), self_description=sd) == WorkerExit(0, "", "")


@pytest.mark.parametrize("engine", ENGINES)
def test_check_ignores_key_order_inside_objects(tmp_path, engine):
    sd = _self_description(engine)
    reordered = {"session_warmup": True, "targets": [dict(reversed(list(t.items()))) for t in sd["targets"]], "engine": engine}
    labels = {"WORKER_PROTOCOL_VERSION": str(WORKER_PROTOCOL_VERSION), "WORKER_CAPABILITIES": json.dumps(reordered)}
    assert _run_check(tmp_path, engine, labels, self_description=sd) == WorkerExit(0, "", "")


def _as_written(engine: str, value) -> str:
    """核对冒烟在说明里写出一个取值的写法：novaact 用 Python 的 json.dumps 缺省写法，midscene 用 JSON.stringify（紧凑写法）。"""
    return json.dumps(value) if engine == "novaact" else json.dumps(value, separators=(",", ":"))


def _mismatch_cases(engine: str):
    """（自述, 协议版本标注, 能力标注的对象, 说明里「不一致：」之后的整段）：每种情形只有一项不一致，说明写出那一项两边的取值。"""
    sd = _self_description(engine)
    caps = json.loads(_caps_label(sd))
    ver = str(WORKER_PROTOCOL_VERSION)
    other_engine = "midscene" if engine == "novaact" else "novaact"

    def w(value) -> str:
        return _as_written(engine, value)

    other_targets = caps["targets"][:1] + [{"device": "ios", "ui_kinds": ["web"]}]
    return {
        "protocol_other": (sd, str(WORKER_PROTOCOL_VERSION + 1), caps,
                           f"协议版本标注是 {WORKER_PROTOCOL_VERSION + 1}，自述的 schema_version 是 {WORKER_PROTOCOL_VERSION}"),
        "protocol_leading_zero": (sd, "0" + ver, caps, f"协议版本标注是 0{ver}，自述的 schema_version 是 {ver}"),
        "worker_protocol_other": (_self_description(engine, schema_version=WORKER_PROTOCOL_VERSION + 1), ver, caps,
                                  f"协议版本标注是 {ver}，自述的 schema_version 是 {WORKER_PROTOCOL_VERSION + 1}"),
        "targets_differ": (sd, ver, {**caps, "targets": other_targets},
                           f"targets 在能力标注里是 {w(other_targets)}，自述里是 {w(sd['targets'])}"),
        "targets_empty": (sd, ver, {**caps, "targets": []}, f"targets 在能力标注里是 []，自述里是 {w(sd['targets'])}"),
        "session_warmup_false": (sd, ver, {**caps, "session_warmup": False}, "session_warmup 在能力标注里是 false，自述里是 true"),
        "session_warmup_number": (sd, ver, {**caps, "session_warmup": 1}, "session_warmup 在能力标注里是 1，自述里是 true"),
        "engine_other": (sd, ver, {**caps, "engine": other_engine},
                         f'engine 在能力标注里是 "{other_engine}"，自述里是 "{engine}"'),
        "key_absent_in_self": (_self_description(engine, session_warmup=_ABSENT), ver, caps,
                               "session_warmup 在能力标注里是 true，自述里没有这个键"),
        "environment_key_differs": (sd, ver, {**caps, "model_id": "another-model"},
                                    'model_id 在能力标注里是 "another-model"，自述里是 "some-model"'),
    }


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("case", list(_mismatch_cases("novaact")))
def test_check_fails_when_a_label_differs_from_self_description(tmp_path, engine, case):
    """能力标注的每个键都与自述里的同名键比（取值按 JSON 比，`1` 与 `true` 不同），协议版本标注与自述的 schema_version 比；说明写出不一致
    的那一项与两边的取值（键不在自述里时写自述里没有这个键）。"""
    sd, ver, caps, expected = _mismatch_cases(engine)[case]
    assert _run_check(tmp_path, engine, {"WORKER_PROTOCOL_VERSION": ver, "WORKER_CAPABILITIES": json.dumps(caps)},
                      self_description=sd) == WorkerExit(1, "", f"镜像标注与 worker 的能力自述不一致：{expected}\n")


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("caps", ['[]', '"x"', "null", "{}", '{"engine": "%(e)s"}', '{"targets": []}',
                                  # 不是 JSON：手敲 --build-arg 时 shell 去掉了双引号，或取值被截断
                                  "{engine:%(e)s,targets:[]}", '{"engine": "%(e)s", "targets": [',
                                  # NaN、Infinity、-Infinity 不属标准 JSON：在任何位置都按不是 JSON，两个引擎结论相同
                                  '{"engine": "%(e)s", "targets": [], "later": NaN}',
                                  '{"engine": "%(e)s", "targets": [], "later": [Infinity]}',
                                  '{"engine": "%(e)s", "targets": [], "session_warmup": -Infinity, "session_warmup": true}'])
def test_check_requires_an_object_with_engine_and_targets(tmp_path, engine, caps):
    """取值不是带两个必有键的 JSON 对象（含不是 JSON、不是标准 JSON）时给同一句说明，点名构建参数，不是解释器的栈。"""
    sd = _self_description(engine)
    assert _run_check(tmp_path, engine, {"WORKER_PROTOCOL_VERSION": str(WORKER_PROTOCOL_VERSION),
                                         "WORKER_CAPABILITIES": caps % {"e": engine}}, self_description=sd) == WorkerExit(
        1, "", "构建参数 WORKER_CAPABILITIES 应是带 engine 与 targets 的 JSON 对象，收到的是 " + caps % {"e": engine} + "\n")


# 不是标准 JSON 的能力自述（按会被写回记录的内容的读法，与 worker_labels.py 同一条规则；命令行工具读能力自述用只供显示的内容的读法，
# 后几种里不成对的代理项照收，ADR 0036「4.」「回答的读法」条）：id → 由一份合约定的自述得出原文的写法
_NON_STANDARD_SELF_DESCRIPTIONS = {
    "nan": lambda text: text[:-1] + ', "future_key": NaN}',
    "infinity": lambda text: text[:-1] + ', "future_key": [Infinity]}',
    "negative-infinity": lambda text: text[:-1] + ', "future_key": -Infinity}',
    "nan-overridden-by-a-later-key": lambda text: text[:-1] + ', "future_key": NaN, "future_key": 1}',
    "overflowing-number": lambda text: text[:-1] + ', "future_key": 1e400}',
    "lone-surrogate": lambda text: text[:-1] + ', "deterministic_steps": [{"pattern": "^x$", "description": "\\ud800"}]}',
    "lone-surrogate-in-a-key": lambda text: text[:-1] + ', "\\udc00": 1}',
    "long-integer": lambda text: text[:-1] + ', "future_key": ' + "1" * 4301 + "}",
    "byte-order-mark": lambda text: "\ufeff" + text,
    "not-json": lambda text: "not json",
}


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("case", list(_NON_STANDARD_SELF_DESCRIPTIONS))
def test_check_fails_with_one_sentence_when_the_self_description_is_not_standard_json(tmp_path, engine, case):
    """worker 的能力自述不是标准 JSON（NaN 一类字面量在任何位置、读成无穷的数字、值里与键里不成对的代理项、超出可读范围的整数、开头带
    BOM、不是 JSON）：两个引擎都以非零退出、构建失败，标准错误恰是同一句，不是解释器的栈；两个标注的取值本身合约定。"""
    sd = _self_description(engine)
    raw = _NON_STANDARD_SELF_DESCRIPTIONS[case](json.dumps(sd))
    assert _run_check(tmp_path, engine, _good_labels(sd), raw_self_description=raw) == WorkerExit(
        1, "", "worker 的能力自述不是标准 JSON\n")


@pytest.mark.parametrize("engine", ENGINES)
def test_check_fails_when_the_worker_cannot_describe_itself(tmp_path, engine):
    """worker 的能力自述以非零退出、或写出的不是 JSON：构建失败，以 1 结束，标准输出为空。非零退出时的标准错误现在是解释器的栈（Python 的
    回溯、Node 的报错连同缓冲区的转储），不是一句说明，所以不写成期望，只要求它不为空；不是 JSON 时是那一句说明。"""
    sd = _self_description(engine)
    assert typed(_run_check(tmp_path, engine, _good_labels(sd), self_description=sd, worker_exit=3)) == WorkerExit(
        1, "", matching("<不为空的标准错误>", lambda err: err != ""))
    assert _run_check(tmp_path, engine, _good_labels(sd), raw_self_description="not json") == WorkerExit(
        1, "", "worker 的能力自述不是标准 JSON\n")


def _real_self_description(engine: str) -> WorkerExit:
    """以子进程执行真实 worker 的 `--capabilities`，返回整份出口。环境只取 `worker_env()` 那几项：宿主的 Python 警告开关、NODE_OPTIONS
    一类设置会让解释器往标准错误写警告，不带进子进程。"""
    if engine == "novaact":
        cmd, cwd = [sys.executable, "-m", "gherkai_worker_novaact", "--capabilities"], None
    else:
        cmd, cwd = [NODE, "--import", "tsx", "src/bin.mts", "--capabilities"], MIDSCENE
    return process_exit(cmd, cwd=cwd, env=worker_env(), timeout=60)


_REAL_ENGINES = ("novaact", pytest.param("midscene", marks=[
    _NEEDS_NODE,
    pytest.mark.skipif(not (MIDSCENE / "node_modules" / "tsx").exists(),
                       reason="需要 engines/midscene 装好依赖（npm ci）才能执行真实的 midscene worker"),
]))


@pytest.mark.parametrize("engine", _REAL_ENGINES)
def test_labels_computed_from_the_real_worker_pass_the_check_and_the_contract(tmp_path, engine):
    """worker_labels.py 从真实 worker 的自述算出的两个参数，过得了 final stage 的核对，能力标注也合推送时要核的那份契约。"""
    m = _labels_mod()
    described = _real_self_description(engine)
    # 真实 worker 的自述随 worker 的版本与执行环境而变（确定性 step 清单、模型、停止宽限下限），写不成字面量：只要求它恰是一份 JSON 对象
    assert typed(described) == WorkerExit(0, matching("<恰是一份 JSON 对象的文档>", lambda out: type(json_doc(out).value) is dict), "")
    pairs = dict(m.build_args(json_doc(described.out).value, engine))
    assert _run_check(tmp_path, engine, pairs) == WorkerExit(0, "", "")
    assert compose.capability_violations(json.loads(pairs[m.CAPABILITIES_ARG]), engine=engine) == []


# ---- worker_labels.py ---------------------------------------------------------------------------------------------
def test_protocol_version_is_the_core_constant():
    """worker_labels.py 的协议版本跟着 core 的常量；本文件的期望里用到的这个常量另由这里与字面量比。"""
    assert typed(outcome(_labels_mod().protocol_version)) == typed(2)
    assert WORKER_PROTOCOL_VERSION == 2


@pytest.mark.parametrize("engine", ["novaact", "midscene"])
def test_capabilities_label_takes_only_the_build_time_keys(engine):
    sd = _self_description(engine)
    # 键的次序不是约定：读的一方都按 JSON 解析（字典的相等不比键的先后）
    assert typed(outcome(_labels_mod().capabilities_label, sd, engine)) == typed(
        {"engine": engine, "targets": sd["targets"], "session_warmup": True})


def test_capabilities_label_leaves_out_an_absent_optional_key():
    assert typed(outcome(_labels_mod().capabilities_label, _self_description("novaact", session_warmup=_ABSENT), "novaact")) == typed(
        {"engine": "novaact", "targets": [{"device": "desktop", "ui_kinds": ["web"]}]})


def test_optional_capability_key_is_the_session_warmup_key():
    m = _labels_mod()
    assert (m.OPTIONAL_CAPABILITY_KEYS, compose.SESSION_WARMUP_KEY) == (("session_warmup",), "session_warmup")


@pytest.mark.parametrize("self_description, expected", [
    ([], "novaact worker 的能力自述不是 JSON 对象"),
    (_self_description("novaact", engine=_ABSENT), "novaact worker 的能力自述缺 engine，算不出能力标注"),
    (_self_description("novaact", targets=_ABSENT), "novaact worker 的能力自述缺 targets，算不出能力标注"),
    (_self_description("midscene"), "构建的是 novaact 的基础镜像，镜像里 worker 的能力自述写的引擎却是 'midscene'"),
])
def test_capabilities_label_rejects_an_unusable_self_description(self_description, expected):
    m = _labels_mod()
    assert outcome(m.capabilities_label, self_description, "novaact") == Raised(m.LabelError, expected)


def test_build_args_names_and_values():
    """协议版本取自 core 的常量、不取自自述：final stage 拿它与自述的 schema_version 比，才照得出 worker 与 core 不同。"""
    m = _labels_mod()
    sd = _self_description("midscene", schema_version=WORKER_PROTOCOL_VERSION + 1)
    # 能力标注的取值写成一行紧凑的 JSON：调用方按行读、写进环境变量
    assert outcome(m.build_args, sd, "midscene") == [("WORKER_PROTOCOL_VERSION", _PV), ("WORKER_CAPABILITIES", _CAPS_WRITTEN["midscene"])]
    assert (m.PROTOCOL_VERSION_ARG, m.CAPABILITIES_ARG) == ("WORKER_PROTOCOL_VERSION", "WORKER_CAPABILITIES")


def _fake_docker(tmp_path: Path) -> tuple[dict[str, str], Path]:
    """PATH 上的 docker 替身：每次调用记一行（参数与两个标注参数的环境变量）；`run` 打印 FAKE_SELF_DESCRIPTION（给了 FAKE_SELF_DESCRIPTION_HEX
    时改为原样写出它的十六进制所表示的字节）、以 FAKE_DOCKER_RUN_EXIT 退出。

    `image inspect` 认两种 `--format`：`{{.Architecture}}` 打印 FAKE_ARCH（缺省 amd64）；`{{index .Config.Labels "键"}}` 打印 FAKE_LABELS
    （JSON 对象）里这个键的取值，没有的键打印空串。FAKE_ARCH 为空串时按 containerd 镜像存储里本机平台不是 amd64 的情形：顶层视图是空的，
    只有带 `--platform linux/amd64` 时读得到标注。"""
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    log = tmp_path / "docker.log"
    _write_exec(bindir / "docker", f"""#!{sys.executable}
import json, os, re, sys
with open({str(log)!r}, "a", encoding="utf-8") as f:
    f.write(json.dumps({{"argv": sys.argv[1:], "env": {{k: os.environ.get(k) for k in {LABEL_ENV!r}}}}}) + "\\n")
if sys.argv[1] == "run":
    if "FAKE_SELF_DESCRIPTION_HEX" in os.environ:
        sys.stdout.buffer.write(bytes.fromhex(os.environ["FAKE_SELF_DESCRIPTION_HEX"]))
    else:
        sys.stdout.write(os.environ.get("FAKE_SELF_DESCRIPTION", ""))
    sys.exit(int(os.environ.get("FAKE_DOCKER_RUN_EXIT", "0")))
if sys.argv[1:3] == ["image", "inspect"]:
    args = sys.argv[3:]
    fmt = args[args.index("--format") + 1]
    amd64_view = os.environ.get("FAKE_ARCH", "amd64") == "amd64" or (
        "--platform" in args and args[args.index("--platform") + 1] == "linux/amd64")
    if fmt == "{{{{.Architecture}}}}":
        print(os.environ.get("FAKE_ARCH", "amd64"))
        sys.exit(0)
    m = re.fullmatch(r'\\{{\\{{index \\.Config\\.Labels "([^"]+)"\\}}\\}}', fmt)
    if m is None:
        print("docker 替身收到未预期的 --format：" + fmt, file=sys.stderr)
        sys.exit(98)
    print(json.loads(os.environ.get("FAKE_LABELS", "{{}}")).get(m.group(1), "") if amd64_view else "")
""")
    # image_gate.sh 以 `uv run --no-project python <脚本> …` 执行 worker_labels.py：替身换成执行测试的解释器。
    _write_exec(bindir / "uv", f"""#!/bin/sh
[ "$1" = run ] && [ "$2" = --no-project ] && [ "$3" = python ] || {{ echo "uv 替身收到未预期的参数：$*" >&2; exit 97; }}
shift 3
exec "{sys.executable}" "$@"
""")
    env = worker_env()  # 宿主的 Python 警告开关一类设置不带进子进程：标准错误整份比
    env["PATH"] = f"{bindir}{os.pathsep}{env.get('PATH', '')}"
    return env, log


def _calls(log: Path) -> list:
    """docker 替身记下的调用，按记下的先后；没有调用过时是空列表。"""
    return json_lines(log.read_bytes().decode("utf-8")) if log.exists() else []


def test_cli_prints_two_assignments_from_the_image_self_description(tmp_path):
    env, log = _fake_docker(tmp_path)
    sd = _self_description("novaact")
    env["FAKE_SELF_DESCRIPTION"] = json.dumps(sd)
    got = process_exit([sys.executable, str(SCRIPT), "novaact", "img:install"], env=env, timeout=60)
    assert got == WorkerExit(0, f"WORKER_PROTOCOL_VERSION={_PV}\nWORKER_CAPABILITIES={_CAPS_WRITTEN['novaact']}\n", "")
    assert _calls(log) == [{
        "argv": ["run", "--rm", "--platform", "linux/amd64", "img:install", "python", "-m", "gherkai_worker_novaact", "--capabilities"],
        "env": _NO_LABEL_ENV}]


@pytest.mark.parametrize("output, exit_code, expected", [
    (json.dumps(_self_description("novaact")), 5, "在镜像 img:install 里执行 novaact worker 的能力自述失败，退出码 5"),
    ("not json", 0, "镜像 img:install 里 novaact worker 的能力自述不是合法的 JSON"),
    (json.dumps(_self_description("midscene")), 0, "构建的是 novaact 的基础镜像，镜像里 worker 的能力自述写的引擎却是 'midscene'"),
])
def test_cli_fails_without_printing_assignments(tmp_path, output, exit_code, expected):
    env, _ = _fake_docker(tmp_path)
    env.update(FAKE_SELF_DESCRIPTION=output, FAKE_DOCKER_RUN_EXIT=str(exit_code))
    assert process_exit([sys.executable, str(SCRIPT), "novaact", "img:install"], env=env, timeout=60) == WorkerExit(
        1, "", f"::error::{expected}\n")


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
def test_cli_reads_the_self_description_as_standard_json(tmp_path, literal):
    """能力自述按标准 JSON 读（ADR 0037 决策 7「读的一方」的「标准 JSON」条）：不认识的键里有 NaN、Infinity 或 -Infinity 时整份不是 JSON，算不出标注，
    以 1 退出、不输出两行赋值，说明点名读到的是哪一个。"""
    env, _ = _fake_docker(tmp_path)
    sd = json.dumps(_self_description("novaact"))
    env.update(FAKE_SELF_DESCRIPTION=f'{sd[:-1]}, "future_key": {literal}}}', FAKE_DOCKER_RUN_EXIT="0")
    assert process_exit([sys.executable, str(SCRIPT), "novaact", "img:install"], env=env, timeout=60) == WorkerExit(
        1, "", f"::error::镜像 img:install 里 novaact worker 的能力自述不是 JSON：其中的 {literal} 不属标准 JSON\n")


@pytest.mark.parametrize("extra, said", [
    (', "future_key": 1e400', "里有超出双精度浮点数范围的数字"),
    (', "future_key": "\\ud800"', "里有不成对的代理项"),
    (', "future_key": ' + "1" * 4301, "里有位数超出可读范围的整数"),
], ids=["overflowing-number", "lone-surrogate", "long-integer"])
def test_cli_reads_the_self_description_so_that_it_can_be_written_back(tmp_path, extra, said):
    """能力自述按会被写回记录的内容的读法读（算出的能力标注要记进对应关系记录；命令行工具读能力自述照收不成对的代理项，这里与构建核对
    同一条规则）：不认识的键里有读成无穷的数字或不成对的代理项时算不出标注；连同超出可读范围的整数，这三种文法合法而读不成，说明照实写
    是哪一种，不说成不是 JSON。都以 1 退出、不输出两行赋值，不带解释器的原话。"""
    env, _ = _fake_docker(tmp_path)
    sd = json.dumps(_self_description("novaact"))
    env.update(FAKE_SELF_DESCRIPTION=sd[:-1] + extra + "}", FAKE_DOCKER_RUN_EXIT="0")
    assert process_exit([sys.executable, str(SCRIPT), "novaact", "img:install"], env=env, timeout=60) == WorkerExit(
        1, "", f"::error::镜像 img:install 里 novaact worker 的能力自述{said}\n")


@pytest.mark.parametrize("encode, said, bytes_read_by_json_loads", [
    (lambda text: b"\xef\xbb\xbf" + text.encode("utf-8"), "不是合法的 JSON", True),
    (lambda text: text.encode("utf-16"), "不是 UTF-8 编码的文本", True),
    (lambda text: text[:-1].encode("utf-8"), "不是合法的 JSON", False),
], ids=["utf-8-with-bom", "utf-16", "cut-short"])
def test_cli_decodes_the_self_description_as_utf_8_before_parsing(tmp_path, encode, said, bytes_read_by_json_loads):
    """能力自述先按 UTF-8 严格解码、再按标准 JSON 解析，解码与命令行工具读它相同：同一份合法的自述带 BOM 或按 UTF-16 写出时，命令行
    工具读不出，这里同样算不出标注（字节串直接交给 json.loads 时它自行认出这两种编码、照常读出）；少了末尾的括号同样读不出。都以 1
    退出、标准输出为空，CI 日志（标准错误）里恰是照实说是哪一种的一句，不带解码器或解析器的原话。"""
    env, _ = _fake_docker(tmp_path)
    sd = _self_description("novaact")
    raw = encode(json.dumps(sd))
    if bytes_read_by_json_loads:
        assert json.loads(raw) == sd  # 前提：字节串直接交给 json.loads 时读得出
    env.update(FAKE_SELF_DESCRIPTION_HEX=raw.hex(), FAKE_DOCKER_RUN_EXIT="0")
    assert process_exit([sys.executable, str(SCRIPT), "novaact", "img:install"], env=env, timeout=60) == WorkerExit(
        1, "", f"::error::镜像 img:install 里 novaact worker 的能力自述{said}\n")


# ---- 共用脚本与 image_gate.sh：真实子进程，docker 与 uv 换成替身 ----------------------------------------------------
_ARTIFACT = {"novaact": ("gherkai_worker_novaact-1.2.3-py3-none-any.whl", "WORKER_WHEEL"),
             "midscene": ("gherkai-worker-midscene-1.2.3.tgz", "WORKER_TARBALL")}
# _self_description(engine) 的能力标注取值，按 worker_labels.py 输出的紧凑 JSON 写出
_CAPS_WRITTEN = {
    "novaact": '{"engine":"novaact","targets":[{"device":"desktop","ui_kinds":["web"]}],"session_warmup":true}',
    "midscene": ('{"engine":"midscene","targets":[{"device":"desktop","ui_kinds":["web"]},'
                 '{"device":"android","ui_kinds":["web","app"],"max_session_s":8880}],"session_warmup":true}'),
}
_PV = str(WORKER_PROTOCOL_VERSION)  # core 的这个常量另由 test_protocol_version_is_the_core_constant 与字面量比
_PROTOCOL_KEY = "gherkai.worker-protocol-version"
_CAPS_KEY = "gherkai.worker-capabilities"
_COMMAND = {"novaact": ["python", "-m", "gherkai_worker_novaact"], "midscene": ["gherkai-worker-midscene"]}
_NO_LABEL_ENV = {"WORKER_PROTOCOL_VERSION": None, "WORKER_CAPABILITIES": None}


def _given(engine: str) -> dict[str, str]:
    """传入第二遍构建的两个构建参数（也是读回比对时的期望）。"""
    return {"WORKER_PROTOCOL_VERSION": _PV, "WORKER_CAPABILITIES": _CAPS_WRITTEN[engine]}


def _labels_written(engine: str) -> dict[str, str]:
    """LABEL 照传入的构建参数写下时，镜像上两个标注的取值。"""
    return {_PROTOCOL_KEY: _PV, _CAPS_KEY: _CAPS_WRITTEN[engine]}


def _label_cases(engine: str) -> dict[str, tuple[dict[str, str], str, str, str, str]]:
    """镜像上的标注与传入的不同：（镜像上读得到的标注，第一处不同的键，那个构建参数名，镜像上的取值，传入的取值）。"""
    caps = _CAPS_WRITTEN[engine]
    return {
        # LABEL 排到 ARG 之前：两个标注都展开成空串。
        "both_empty": ({_PROTOCOL_KEY: "", _CAPS_KEY: ""}, _PROTOCOL_KEY, "WORKER_PROTOCOL_VERSION", "", _PV),
        # 含引号的 JSON 取值在 LABEL 里被改写（引号被去掉）。
        "capabilities_rewritten": ({_PROTOCOL_KEY: _PV, _CAPS_KEY: caps.replace('"', "")}, _CAPS_KEY, "WORKER_CAPABILITIES",
                                   caps.replace('"', ""), caps),
        "protocol_absent": ({_CAPS_KEY: caps}, _PROTOCOL_KEY, "WORKER_PROTOCOL_VERSION", "", _PV),
    }


def _mismatch_line(image: str, key: str, arg: str, actual: str, given: str) -> str:
    return f"::error::镜像 {image} 上标注 {key} 的取值与构建参数 {arg} 不同：镜像上是「{actual}」，构建参数是「{given}」\n"


def _inspects(image: str, *, view: tuple[str, ...] = (), upto: str = _CAPS_KEY) -> list[list[str]]:
    """读回两个标注时发给 docker 的调用：先读顶层视图的平台，再按次序读两个标注，读到第一处不同（upto）为止。"""
    reads = [["image", "inspect", "--format", "{{.Architecture}}", image]]
    for key in (_PROTOCOL_KEY, _CAPS_KEY):
        reads.append(["image", "inspect", *view, "--format", '{{index .Config.Labels "%s"}}' % key, image])
        if key == upto:
            break
    return reads


def _fake_docker_seeing_contexts(tmp_path: Path) -> tuple[dict[str, str], Path, Path]:
    """_fake_docker 外再包一层：每次 `docker build` 先另记一行这次的 build context（最后一个参数）与其中每个文件的内容，再交给
    _fake_docker 的替身。照得出两遍构建时临时 context 还在、里面只有挑出的那一个产物。"""
    env, log = _fake_docker(tmp_path)
    bindir = tmp_path / "bin"
    inner = bindir / "docker-calls"
    (bindir / "docker").rename(inner)
    contexts = tmp_path / "contexts.log"
    _write_exec(bindir / "docker", f"""#!{sys.executable}
import json, os, sys
if sys.argv[1] == "build":
    ctx = sys.argv[-1]
    files = {{n: open(os.path.join(ctx, n), encoding="utf-8").read() for n in sorted(os.listdir(ctx))}}
    with open({str(contexts)!r}, "a", encoding="utf-8") as f:
        f.write(json.dumps({{"context": ctx, "files": files}}) + "\\n")
os.execv({str(inner)!r}, [{str(inner)!r}, *sys.argv[1:]])
""")
    return env, log, contexts


def _dist(tmp_path: Path, names: list[str]) -> Path:
    """产物目录：给定的产物（内容都是 artifact）加一个无关的文件。"""
    src = tmp_path / "dist"
    src.mkdir()
    for name in names:
        (src / name).write_text("artifact", encoding="utf-8")
    (src / "unrelated-0.0.0.tar.gz").write_text("other", encoding="utf-8")
    return src


def _build_arg_values(argv: list[str]) -> list[str]:
    return [argv[i + 1] for i, a in enumerate(argv) if a == "--build-arg"]


# ---- stage_artifact.sh -----------------------------------------------------------------------------------------
@pytest.mark.parametrize("engine", ["novaact", "midscene"])
def test_stage_artifact_puts_the_one_artifact_into_the_context_under_its_name(tmp_path, engine):
    """只把这个引擎的那一个产物以原文件名拷进 context（产物目录里另一个引擎的产物与无关的文件都不拷），输出 local 态的两个构建参数。"""
    name, arg = _ARTIFACT[engine]
    other = _ARTIFACT["midscene" if engine == "novaact" else "novaact"][0]
    src = _dist(tmp_path, [name, other])
    ctx = tmp_path / "ctx"
    ctx.mkdir()
    got = process_exit(["bash", str(STAGE), engine, str(src), str(ctx)], env=worker_env(), timeout=60)
    assert got == WorkerExit(0, f"WORKER_SOURCE=local\n{arg}={name}\n", "")
    assert tree(ctx) == {".": Dir(), name: File(b"artifact")}
    assert tree(src) == {".": Dir(), name: File(b"artifact"), other: File(b"artifact"),
                         "unrelated-0.0.0.tar.gz": File(b"other")}, "产物目录不动"


@pytest.mark.parametrize("found", [[], ["gherkai_worker_novaact-1.2.3-py3-none-any.whl",
                                        "gherkai_worker_novaact-1.2.4-py3-none-any.whl"]], ids=["none", "two"])
def test_stage_artifact_refuses_unless_there_is_exactly_one_artifact(tmp_path, found):
    """零个说明上游没产出，多个则判断不了哪一个是将要发布的那一份：以 1 退出，context 里不放任何东西。"""
    src = _dist(tmp_path, found)
    ctx = tmp_path / "ctx"
    ctx.mkdir()
    listed = " ".join(f"{src}/{n}" for n in found) or "（无）"
    assert process_exit(["bash", str(STAGE), "novaact", str(src), str(ctx)], env=worker_env(), timeout=60) == WorkerExit(
        1, "", f"::error::{src} 里应恰有一个 gherkai_worker_novaact-*.whl，实际 {len(found)} 个：{listed}\n")
    assert tree(ctx) == {".": Dir()}


@pytest.mark.parametrize("case", ["engine", "no_source_dir", "no_context_dir", "context_not_empty"])
def test_stage_artifact_refuses_bad_arguments(tmp_path, case):
    name = _ARTIFACT["novaact"][0]
    src = _dist(tmp_path, [name])
    ctx = tmp_path / "ctx"
    engine = "nova" if case == "engine" else "novaact"
    if case == "no_source_dir":
        src = tmp_path / "missing-dist"
    if case != "no_context_dir":
        ctx.mkdir()
    if case == "context_not_empty":
        (ctx / "leftover.txt").write_text("x", encoding="utf-8")
    bad_context = (f"::error::context 目录不存在或不是空的：{ctx}。local 态把整个 context 拷进镜像，这里只放挑出的那一个产物，"
                   "所以要给一个已存在的空目录\n")
    expected = {
        "engine": "::error::第一个参数只能是 novaact 或 midscene，收到：nova\n",
        "no_source_dir": f"::error::产物目录不存在：{src}\n",
        "no_context_dir": bad_context,
        "context_not_empty": bad_context,
    }[case]
    assert process_exit(["bash", str(STAGE), engine, str(src), str(ctx)], env=worker_env(), timeout=60) == WorkerExit(
        2, "", expected)
    assert (tree(ctx) if ctx.exists() else None) == {
        "no_context_dir": None, "context_not_empty": {".": Dir(), "leftover.txt": File(b"x")}}.get(case, {".": Dir()})


_STAGE_USAGE = ("::error::参数不对：应恰好给出三个非空的参数。用法：stage_artifact.sh <novaact|midscene> <产物目录> <context 目录>\n")


@pytest.mark.parametrize("argv", [
    lambda src, ctx: [],
    lambda src, ctx: ["novaact"],
    lambda src, ctx: ["novaact", src],
    lambda src, ctx: ["novaact", src, ctx, "extra"],
    lambda src, ctx: ["", src, ctx],
    lambda src, ctx: ["novaact", "", ctx],
    lambda src, ctx: ["novaact", src, ""],
], ids=["none", "one", "two", "four", "empty-engine", "empty-source", "empty-context"])
def test_stage_artifact_refuses_unless_given_three_non_empty_arguments(tmp_path, argv):
    """参数个数不对或有空的参数时以 2 退出（与「产物不是恰好一个」的 1 分开），说明里带用法，context 里不放任何东西。"""
    name = _ARTIFACT["novaact"][0]
    src = _dist(tmp_path, [name])
    ctx = tmp_path / "ctx"
    ctx.mkdir()
    assert process_exit(["bash", str(STAGE), *argv(str(src), str(ctx))], env=worker_env(), timeout=60) == WorkerExit(
        2, "", _STAGE_USAGE)
    assert (tree(ctx), tree(src)) == ({".": Dir()}, {".": Dir(), name: File(b"artifact"), "unrelated-0.0.0.tar.gz": File(b"other")})


# ---- check_image_labels.sh -------------------------------------------------------------------------------------
def _fake_docker_failing_at(tmp_path: Path, call: int, stderr: str) -> tuple[dict[str, str], Path]:
    """_fake_docker 外再包一层：第 call 次调用（从 1 数起）照样记下，然后在 stderr 写下 stderr、以 1 退出，不交给 _fake_docker 的替身；
    其余调用照常交给它。照得出 docker 读不出镜像时脚本怎样结束。"""
    env, log = _fake_docker(tmp_path)
    bindir = tmp_path / "bin"
    inner = bindir / "docker-calls"
    (bindir / "docker").rename(inner)
    counter = tmp_path / "docker.count"
    _write_exec(bindir / "docker", f"""#!{sys.executable}
import json, os, sys
counter = {str(counter)!r}
n = int(open(counter, encoding="utf-8").read()) + 1 if os.path.exists(counter) else 1
open(counter, "w", encoding="utf-8").write(str(n))
if n == {call}:
    with open({str(log)!r}, "a", encoding="utf-8") as f:
        f.write(json.dumps({{"argv": sys.argv[1:], "env": {{k: os.environ.get(k) for k in {LABEL_ENV!r}}}}}) + "\\n")
    sys.stderr.write({stderr!r})
    sys.exit(1)
os.execv({str(inner)!r}, [{str(inner)!r}, *sys.argv[1:]])
""")
    return env, log


def _run_readback(tmp_path: Path, labels_on_image: dict[str, str], *, given: dict[str, str], arch: str = "amd64",
                  argv: tuple[str, ...] = ("img:gate",), docker_fails_at: tuple[int, str] | None = None):
    """docker_fails_at 是（第几次调用 docker 时失败，docker 写到 stderr 的报错）；缺省时 docker 每次都读得出镜像。"""
    env, log = _fake_docker(tmp_path) if docker_fails_at is None else _fake_docker_failing_at(tmp_path, *docker_fails_at)
    env.update(FAKE_LABELS=json.dumps(labels_on_image), FAKE_ARCH=arch, **given)
    got = process_exit(["bash", str(READBACK), *argv], env=env, timeout=60)
    return got, _calls(log)


def _with_env(reads: list[list[str]], given: dict[str, str]) -> list[dict]:
    """发给 docker 的各次调用连同两个标注参数的环境变量（取自传入的 given）。"""
    return [{"argv": argv, "env": given} for argv in reads]


@pytest.mark.parametrize("arch, view", [("amd64", ()), ("", ("--platform", "linux/amd64"))], ids=["amd64", "top-level-view-empty"])
def test_check_image_labels_passes_when_both_labels_equal_the_build_args(tmp_path, arch, view):
    """containerd 镜像存储里本机平台不是 amd64 时（如 arm Mac），顶层视图是空的，标注从 linux/amd64 的视图读。"""
    got, calls = _run_readback(tmp_path, _labels_written("novaact"), given=_given("novaact"), arch=arch)
    assert got == WorkerExit(0, "::notice::镜像 img:gate 上的两个镜像标注与构建参数相同\n", "")
    assert calls == _with_env(_inspects("img:gate", view=view), _given("novaact"))


@pytest.mark.parametrize("case", list(_label_cases("novaact")))
def test_check_image_labels_fails_at_the_first_label_that_differs_from_its_build_arg(tmp_path, case):
    on_image, key, arg, actual, given = _label_cases("novaact")[case]
    got, calls = _run_readback(tmp_path, on_image, given=_given("novaact"))
    assert got == WorkerExit(1, "", _mismatch_line("img:gate", key, arg, actual, given))
    assert calls == _with_env(_inspects("img:gate", upto=key), _given("novaact"))


@pytest.mark.parametrize("unset", ["WORKER_PROTOCOL_VERSION", "WORKER_CAPABILITIES"])
def test_check_image_labels_refuses_without_the_build_args_in_the_environment(tmp_path, unset):
    """传入的取值没有放进环境变量时不读镜像，以 2 退出（设了两个变量时照常读，见上一条）。"""
    given = {k: v for k, v in _given("novaact").items() if k != unset}
    got, calls = _run_readback(tmp_path, _labels_written("novaact"), given=given)
    assert got == WorkerExit(2, "", (
        f"::error::没有设环境变量 {unset}：读回的标注要与传入构建的同名构建参数比对，取值从这个环境变量读。先用"
        " .github/scripts/worker_labels.py 算出两个取值、设成环境变量再执行本脚本，或改用 image_gate.sh 构建并读回\n"))
    assert calls == []


@pytest.mark.parametrize("argv", [(), ("",), ("img:gate", "img:other")], ids=["none", "empty", "two"])
def test_check_image_labels_refuses_unless_given_one_non_empty_image(tmp_path, argv):
    """不是恰好一个非空的镜像引用时不读镜像，以 2 退出（与「有不同」的 1 分开），说明里带用法。"""
    got, calls = _run_readback(tmp_path, _labels_written("novaact"), given=_given("novaact"), argv=argv)
    assert got == WorkerExit(2, "", "::error::参数不对：应恰好给出一个非空的镜像引用。用法：check_image_labels.sh <镜像>\n")
    assert calls == []


_NO_SUCH_IMAGE = "Error: No such image: img:gate\n"
_UNREADABLE = ("::error::docker 读不出镜像 img:gate（报错见上），无法比对两个镜像标注。确认 docker 可用、这个镜像已构建并载入本机\n")


@pytest.mark.parametrize("fails_at, arch, view, reads", [
    (1, "amd64", (), 1),
    (2, "amd64", (), 2),
    (2, "", ("--platform", "linux/amd64"), 2),
], ids=["reading-the-platform", "reading-a-label", "reading-a-label-from-the-amd64-view"])
def test_check_image_labels_cannot_compare_when_docker_cannot_read_the_image(tmp_path, fails_at, arch, view, reads):
    """docker 读不出镜像时（本机没有这个镜像、docker 不可用）以 2 退出，不与「有不同」的 1 混同：docker 自己的报错之后补一行说明，
    读到失败的那一次为止。"""
    got, calls = _run_readback(tmp_path, _labels_written("novaact"), given=_given("novaact"), arch=arch,
                               docker_fails_at=(fails_at, _NO_SUCH_IMAGE))
    assert got == WorkerExit(2, "", _NO_SUCH_IMAGE + _UNREADABLE)
    assert calls == _with_env(_inspects("img:gate", view=view)[:reads], _given("novaact"))


# 末尾换行那几格用的取值：脚本只比两边，取值不取自生产的常量
_NL_CAPS = '{"engine":"novaact","targets":[]}'
_READ_ARCH = ["image", "inspect", "--format", "{{.Architecture}}", "img:gate"]
_READ_PROTOCOL = ["image", "inspect", "--format", '{{index .Config.Labels "gherkai.worker-protocol-version"}}', "img:gate"]
_READ_CAPS = ["image", "inspect", "--format", '{{index .Config.Labels "gherkai.worker-capabilities"}}', "img:gate"]
_LABELS_EQUAL = WorkerExit(0, "::notice::镜像 img:gate 上的两个镜像标注与构建参数相同\n", "")


@pytest.mark.parametrize("on_image, given, expected, calls", [
    # 协议版本标注：两边都以一个换行结尾（相同）；镜像上多一个末尾的换行；镜像上少一个末尾的换行
    ({"gherkai.worker-protocol-version": "7\n", "gherkai.worker-capabilities": _NL_CAPS},
     {"WORKER_PROTOCOL_VERSION": "7\n", "WORKER_CAPABILITIES": _NL_CAPS},
     _LABELS_EQUAL, [_READ_ARCH, _READ_PROTOCOL, _READ_CAPS]),
    ({"gherkai.worker-protocol-version": "7\n", "gherkai.worker-capabilities": _NL_CAPS},
     {"WORKER_PROTOCOL_VERSION": "7", "WORKER_CAPABILITIES": _NL_CAPS},
     WorkerExit(1, "", "::error::镜像 img:gate 上标注 gherkai.worker-protocol-version 的取值与构建参数 WORKER_PROTOCOL_VERSION 不同："
                       "镜像上是「7\n」，构建参数是「7」\n"), [_READ_ARCH, _READ_PROTOCOL]),
    ({"gherkai.worker-protocol-version": "7", "gherkai.worker-capabilities": _NL_CAPS},
     {"WORKER_PROTOCOL_VERSION": "7\n", "WORKER_CAPABILITIES": _NL_CAPS},
     WorkerExit(1, "", "::error::镜像 img:gate 上标注 gherkai.worker-protocol-version 的取值与构建参数 WORKER_PROTOCOL_VERSION 不同："
                       "镜像上是「7」，构建参数是「7\n」\n"), [_READ_ARCH, _READ_PROTOCOL]),
    # 能力标注：同上三格
    ({"gherkai.worker-protocol-version": "7", "gherkai.worker-capabilities": _NL_CAPS + "\n"},
     {"WORKER_PROTOCOL_VERSION": "7", "WORKER_CAPABILITIES": _NL_CAPS + "\n"},
     _LABELS_EQUAL, [_READ_ARCH, _READ_PROTOCOL, _READ_CAPS]),
    ({"gherkai.worker-protocol-version": "7", "gherkai.worker-capabilities": _NL_CAPS + "\n"},
     {"WORKER_PROTOCOL_VERSION": "7", "WORKER_CAPABILITIES": _NL_CAPS},
     WorkerExit(1, "", "::error::镜像 img:gate 上标注 gherkai.worker-capabilities 的取值与构建参数 WORKER_CAPABILITIES 不同："
                       '镜像上是「{"engine":"novaact","targets":[]}\n」，构建参数是「{"engine":"novaact","targets":[]}」\n'),
     [_READ_ARCH, _READ_PROTOCOL, _READ_CAPS]),
    ({"gherkai.worker-protocol-version": "7", "gherkai.worker-capabilities": _NL_CAPS},
     {"WORKER_PROTOCOL_VERSION": "7", "WORKER_CAPABILITIES": _NL_CAPS + "\n"},
     WorkerExit(1, "", "::error::镜像 img:gate 上标注 gherkai.worker-capabilities 的取值与构建参数 WORKER_CAPABILITIES 不同："
                       '镜像上是「{"engine":"novaact","targets":[]}」，构建参数是「{"engine":"novaact","targets":[]}\n」\n'),
     [_READ_ARCH, _READ_PROTOCOL, _READ_CAPS]),
], ids=["protocol-same", "protocol-image-has-one-more", "protocol-image-has-one-fewer",
        "capabilities-same", "capabilities-image-has-one-more", "capabilities-image-has-one-fewer"])
def test_check_image_labels_compares_the_trailing_newlines_too(tmp_path, on_image, given, expected, calls):
    """读回的取值连末尾的换行一并比：docker 在模板输出之后补一个换行，脚本只去掉这一个；构建参数一侧取环境变量的原值。两边都以一个
    换行结尾时相同，镜像上多一个或少一个末尾的换行都是不同、以 1 退出。整份比退出码、两个输出流与发给 docker 的调用。"""
    got, seen = _run_readback(tmp_path, on_image, given=given)
    assert (got, seen) == (expected, _with_env(calls, given))


# ---- image_gate.sh：本机构建 -----------------------------------------------------------------------------------
def _run_gate(tmp_path: Path, engine: str, self_description: dict, *, labels_on_image: dict[str, str] | None = None,
              arch: str = "amd64", artifacts: list[str] | None = None):
    """labels_on_image 是构建出的镜像上读得到的两个标注，缺省为照传入的构建参数写下的取值。返回整份出口、发给 docker 的调用与每次
    `docker build` 时 context 里的文件。临时 context 由脚本以 mktemp 新建，目录名带随机后缀、输入固定不了：用例取第一遍构建时记下的
    那个目录，期望里各次调用与各次记录用的都是它，其余整份比。"""
    env, log, contexts = _fake_docker_seeing_contexts(tmp_path)
    env["FAKE_SELF_DESCRIPTION"] = json.dumps(self_description)
    env["FAKE_LABELS"] = json.dumps(_labels_written(engine) if labels_on_image is None else labels_on_image)
    env["FAKE_ARCH"] = arch
    src = _dist(tmp_path, [_ARTIFACT[engine][0]] if artifacts is None else artifacts)
    got = process_exit(["bash", str(GATE), engine, str(src)], env=env, timeout=60)
    seen = json_lines(contexts.read_bytes().decode("utf-8")) if contexts.exists() else []
    return got, _calls(log), seen, src


def _gate_builds(engine: str, ctx: str) -> tuple[list[str], list[str]]:
    """image_gate.sh 的两遍 `docker build` 的整份参数。"""
    name, arg = _ARTIFACT[engine]
    source = ["--platform", "linux/amd64", "-f", str(REPO / "engines" / engine / "Dockerfile"),
              "--build-arg", "WORKER_SOURCE=local", "--build-arg", f"{arg}={name}"]
    return (["build", *source, "--target", "worker-local", "-t", f"gherkai-worker-{engine}:gate-install", ctx],
            ["build", *source, "--build-arg", "WORKER_PROTOCOL_VERSION", "--build-arg", "WORKER_CAPABILITIES",
             "-t", f"gherkai-worker-{engine}:gate", ctx])


def _gate_out(engine: str, *, labels: bool = True, done: bool = True) -> str:
    out = f"::notice::本机构建：{engine} 按 local 态构建，产物 {_ARTIFACT[engine][0]}\n"
    if labels:
        out += f"::notice::本机构建：{engine} 的两个镜像标注取值\nWORKER_PROTOCOL_VERSION={_PV}\nWORKER_CAPABILITIES={_CAPS_WRITTEN[engine]}\n"
    if done:
        out += f"::notice::镜像 gherkai-worker-{engine}:gate 上的两个镜像标注与构建参数相同\n"
    return out


def _gate_calls(engine: str, ctx: str, *, final: bool = True, view: tuple[str, ...] = (), upto: str = _CAPS_KEY) -> list[dict]:
    """image_gate.sh 发给 docker 的整份调用（参数连同两个标注参数的环境变量）：构建安装阶段、在里面读自述；final 时再构建整份文件，
    之后读回两个标注，读到第一处不同（upto）为止。"""
    first, last = _gate_builds(engine, ctx)
    calls = [
        {"argv": first, "env": _NO_LABEL_ENV},
        {"argv": ["run", "--rm", "--platform", "linux/amd64", f"gherkai-worker-{engine}:gate-install", *_COMMAND[engine],
                  "--capabilities"], "env": _NO_LABEL_ENV},
    ]
    if final:
        calls.append({"argv": last, "env": _given(engine)})
        calls.extend({"argv": argv, "env": _given(engine)}
                     for argv in _inspects(f"gherkai-worker-{engine}:gate", view=view, upto=upto))
    return calls


@pytest.mark.parametrize("engine", ["novaact", "midscene"])
def test_image_gate_builds_the_install_stage_first_then_the_whole_file_with_both_label_args(tmp_path, engine):
    """两遍都只构建 Fargate 执行的平台、用同一份 Dockerfile 与同样的来源参数；第二遍加两个只给名字的标注参数，取值经环境变量交给
    docker，构建之后读回两个标注。临时 context 活到第二遍构建结束、里面只有挑出的那一个产物，脚本退出时删去。"""
    got, calls, seen, _ = _run_gate(tmp_path, engine, _self_description(engine))
    assert got == WorkerExit(0, _gate_out(engine), "")
    ctx = seen[0].value["context"]
    assert calls == _gate_calls(engine, ctx)
    assert seen == [{"context": ctx, "files": {_ARTIFACT[engine][0]: "artifact"}}] * 2
    assert not Path(ctx).exists(), "临时 context 在脚本退出时删去"


def test_image_gate_reads_the_labels_from_the_amd64_view_when_the_top_level_view_is_empty(tmp_path):
    got, calls, seen, _ = _run_gate(tmp_path, "novaact", _self_description("novaact"), arch="")
    assert got == WorkerExit(0, _gate_out("novaact"), "")
    assert calls == _gate_calls("novaact", seen[0].value["context"], view=("--platform", "linux/amd64"))


@pytest.mark.parametrize("engine", ["novaact", "midscene"])
@pytest.mark.parametrize("case", list(_label_cases("novaact")))
def test_image_gate_fails_when_a_label_on_the_image_differs_from_its_build_arg(tmp_path, engine, case):
    on_image, key, arg, actual, given = _label_cases(engine)[case]
    got, calls, seen, _ = _run_gate(tmp_path, engine, _self_description(engine), labels_on_image=on_image)
    assert got == WorkerExit(1, _gate_out(engine, done=False),
                             _mismatch_line(f"gherkai-worker-{engine}:gate", key, arg, actual, given))
    assert calls == _gate_calls(engine, seen[0].value["context"], upto=key)


def test_image_gate_stops_before_the_final_build_when_labels_cannot_be_computed(tmp_path):
    got, calls, seen, _ = _run_gate(tmp_path, "novaact", _self_description("midscene"), labels_on_image={})
    assert got == WorkerExit(1, _gate_out("novaact", labels=False, done=False),
                             "::error::构建的是 novaact 的基础镜像，镜像里 worker 的能力自述写的引擎却是 'midscene'\n")
    assert calls == _gate_calls("novaact", seen[0].value["context"], final=False)


@pytest.mark.parametrize("found", [[], ["gherkai_worker_novaact-1.2.3-py3-none-any.whl",
                                        "gherkai_worker_novaact-1.2.4-py3-none-any.whl"]], ids=["none", "two"])
def test_image_gate_builds_nothing_when_the_artifact_is_not_exactly_one(tmp_path, found):
    got, calls, _, src = _run_gate(tmp_path, "novaact", _self_description("novaact"), artifacts=found)
    listed = " ".join(f"{src}/{n}" for n in found) or "（无）"
    assert got == WorkerExit(1, "", f"::error::{src} 里应恰有一个 gherkai_worker_novaact-*.whl，实际 {len(found)} 个：{listed}\n")
    assert calls == []


@pytest.mark.parametrize("argv", [
    lambda src: [],
    lambda src: ["novaact"],
    lambda src: ["novaact", src, "extra"],
    lambda src: ["", src],
    lambda src: ["novaact", ""],
], ids=["none", "one", "three", "empty-engine", "empty-source"])
def test_image_gate_refuses_unless_given_two_non_empty_arguments(tmp_path, argv):
    """参数个数不对或有空的参数时以 2 退出，说明里带用法，不调用 docker。"""
    env, log, _ = _fake_docker_seeing_contexts(tmp_path)
    src = _dist(tmp_path, [_ARTIFACT["novaact"][0]])
    assert process_exit(["bash", str(GATE), *argv(str(src))], env=env, timeout=60) == WorkerExit(
        2, "", "::error::参数不对：应恰好给出两个非空的参数。用法：image_gate.sh <novaact|midscene> <产物目录>\n")
    assert _calls(log) == []


# ---- 镜像构建 action ---------------------------------------------------------------------------------------------
_ACTION_REF = "./.github/actions/build-worker-image"


def _action() -> dict:
    return yaml.safe_load(ACTION.read_text(encoding="utf-8"))


def _action_step(step_id: str) -> dict:
    [step] = [s for s in _action()["runs"]["steps"] if s.get("id") == step_id]
    return step


def _run_shell_step(step: dict, env: dict[str, str], tmp_path: Path) -> tuple[WorkerExit, str]:
    """把 shell 步骤的脚本取出来，按 GitHub Actions 执行 `shell: bash` 的方式（`bash --noprofile --norc -eo pipefail`）在仓库根目录下
    执行；返回整份出口与写进 GITHUB_OUTPUT 的内容。步骤的 env 映射另由结构用例核对，这里直接给出映射之后的取值。"""
    out = tmp_path / "github_output"
    out.write_text("", encoding="utf-8")
    got = process_exit(["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", step["run"]],
                       env=worker_env(GITHUB_OUTPUT=str(out), **env), cwd=REPO, timeout=60)
    return got, out.read_bytes().decode("utf-8")


_SCRIPT_NOT_COMPARED = "<脚本不在这里比>"


def _scripts_masked(steps: list[dict], masked: set[str]) -> list[dict]:
    """把 masked 里点名的步骤（按 id，没有 id 的按 name）的 run 换成占位 _SCRIPT_NOT_COMPARED，其余键原样保留：那几步的脚本另由执行它的
    用例核对，或不在本文件之内，结构用例只比其余的键。"""
    return [{k: (_SCRIPT_NOT_COMPARED if k == "run" and (s.get("id") or s.get("name")) in masked else v) for k, v in s.items()}
            for s in steps]


def _without_description(entries: dict) -> dict:
    return {k: {kk: vv for kk, vv in v.items() if kk != "description"} for k, v in entries.items()}


def test_the_action_takes_these_inputs_and_outputs_the_digest_of_the_second_build():
    """各项输入与输出按说明之外的全部键比，连同取值的类型。"""
    a = _action()
    assert typed((list(a), _without_description(a["inputs"]), _without_description(a["outputs"]))) == typed((
        ["name", "description", "inputs", "outputs", "runs"],
        {"engine": {"required": True}, "source": {"required": True}, "artifact-dir": {"required": False, "default": ""},
         "worker-version": {"required": False, "default": ""}, "push": {"required": True}, "tags": {"required": True},
         "oci-version": {"required": True}, "oci-revision": {"required": True}},
        {"digest": {"value": "${{ steps.build.outputs.digest }}"}}))


_INPUT_ENV = {"ENGINE": "${{ inputs.engine }}", "SOURCE": "${{ inputs.source }}", "ARTIFACT_DIR": "${{ inputs.artifact-dir }}",
              "WORKER_VERSION": "${{ inputs.worker-version }}"}
_SOURCE_ARGS_IN_ACTION = "${{ steps.source.outputs.build-args }}"
_ACTION_RUNS = {"using": "composite", "steps": [
    {"name": "核对输入", "id": "inputs", "shell": "bash", "run": _SCRIPT_NOT_COMPARED,
     "env": {**_INPUT_ENV, "PUSH": "${{ inputs.push }}", "TAGS": "${{ inputs.tags }}",
             "OCI_VERSION": "${{ inputs.oci-version }}", "OCI_REVISION": "${{ inputs.oci-revision }}"}},
    {"id": "buildx", "uses": "docker/setup-buildx-action@v4.3.0"},
    {"name": "安装来源与 build context", "id": "source", "shell": "bash", "run": _SCRIPT_NOT_COMPARED, "env": _INPUT_ENV},
    {"name": "构建安装阶段（读能力自述用，载入本机）", "id": "install", "uses": "docker/build-push-action@v7.3.0", "with": {
        "context": "${{ steps.source.outputs.context }}", "file": "engines/${{ inputs.engine }}/Dockerfile",
        "platforms": "linux/amd64", "target": "worker-${{ inputs.source }}", "load": True, "push": False,
        "tags": "gherkai-worker-${{ inputs.engine }}:install", "build-args": _SOURCE_ARGS_IN_ACTION,
        "provenance": False, "sbom": False}},
    {"id": "uv", "uses": "astral-sh/setup-uv@v10.0.1",
     "with": {"version": "${{ env.UV_VERSION }}", "python-version": "${{ env.PYTHON_VERSION }}"}},
    {"name": "两个镜像标注的取值", "id": "labels", "shell": "bash",
     "run": ('uv run --no-project python .github/scripts/worker_labels.py "${ENGINE}" "gherkai-worker-${ENGINE}:install"'
             ' >> "$GITHUB_ENV"'),
     "env": {"ENGINE": "${{ inputs.engine }}"}},
    {"name": "构建整份 Dockerfile", "id": "build", "uses": "docker/build-push-action@v7.3.0", "with": {
        "context": "${{ steps.source.outputs.context }}", "file": "engines/${{ inputs.engine }}/Dockerfile",
        "platforms": "linux/amd64", "load": "${{ inputs.push != 'true' }}", "push": "${{ inputs.push == 'true' }}",
        "tags": "${{ inputs.tags }}",
        "build-args": f"{_SOURCE_ARGS_IN_ACTION}\nWORKER_PROTOCOL_VERSION\nWORKER_CAPABILITIES\n",
        "provenance": False, "sbom": False,
        "labels": ("org.opencontainers.image.source=${{ github.server_url }}/${{ github.repository }}\n"
                   "org.opencontainers.image.version=${{ inputs.oci-version }}\n"
                   "org.opencontainers.image.revision=${{ inputs.oci-revision }}\n"
                   "org.opencontainers.image.licenses=MIT\n")}},
    {"name": "读回两个镜像标注（不推送时）", "id": "readback", "if": "inputs.push != 'true'", "shell": "bash",
     "run": 'bash .github/scripts/check_image_labels.sh "${IMAGE}"', "env": {"IMAGE": "${{ steps.inputs.outputs.image }}"}},
]}


def test_the_action_runs_these_steps_and_only_the_readback_has_a_condition():
    """各步按整份键比，连同取值的类型（load、push、provenance、sbom 是布尔值，写成 1 或 0 也要比得出不同）。先装好 buildx，三处用同一种
    builder；执行 worker_labels.py 之前已经装了 uv，它算出的两行写进步骤环境。两遍构建的 context、Dockerfile、平台与来源参数相同（标注
    是从第一遍的镜像里算出的，推出去的 worker 要是算标注的那一份）；第二遍的 build-args 末两项只给名字，取值由上一步写进步骤环境；两遍
    的 provenance 与 sbom 都关掉，发布物保持单 manifest。读回在第二遍构建之后，只在不推送时执行。别的步骤都不带条件，没有一步带
    continue-on-error：输入不对、构建或冒烟失败、读回不符时 action 失败，调用它的 job 跟着失败。inputs 与 source 两步的脚本由下面
    执行它们的用例核对，这两步只比其余的键。"""
    a = _action()
    assert typed({**a["runs"], "steps": _scripts_masked(a["runs"]["steps"], {"inputs", "source"})}) == typed(_ACTION_RUNS)


_GOOD_INPUTS = {"ENGINE": "novaact", "SOURCE": "local", "ARTIFACT_DIR": "/runner/temp/gate-input", "WORKER_VERSION": "",
                "PUSH": "false", "TAGS": "gherkai-worker-novaact:gate", "OCI_VERSION": "1.5.0.dev3+gabc",
                "OCI_REVISION": "0123abcd", "UV_VERSION": "0.12.3", "PYTHON_VERSION": "3.13"}
_PUSH_INPUTS = {**_GOOD_INPUTS, "SOURCE": "index", "ARTIFACT_DIR": "", "WORKER_VERSION": "1.5.0", "PUSH": "true",
                "TAGS": "ghcr.io/o/gherkai-worker-novaact:1.5.0\nghcr.io/o/gherkai-worker-novaact:latest"}


@pytest.mark.parametrize("given, output", [
    (_GOOD_INPUTS, "image=gherkai-worker-novaact:gate\n"),
    ({**_GOOD_INPUTS, "TAGS": "\n  gherkai-worker-novaact:gate  \n"}, "image=gherkai-worker-novaact:gate\n"),
    (_PUSH_INPUTS, ""),
], ids=["gate", "gate-tag-with-blank-lines", "push"])
def test_the_action_accepts_the_inputs_of_its_callers(tmp_path, given, output):
    """不推送时交出读回的那一个镜像引用；推送时不读回、不交出。"""
    assert _run_shell_step(_action_step("inputs"), given, tmp_path) == (WorkerExit(0, "", ""), output)


@pytest.mark.parametrize("change, problem", [
    ({"ENGINE": "nova"}, "engine 只能是 novaact 或 midscene，收到「nova」"),
    ({"SOURCE": "pypi"}, "source 只能是 local 或 index，收到「pypi」"),
    ({"ARTIFACT_DIR": ""}, "source 为 local 时要给 artifact-dir"),
    ({"SOURCE": "index", "WORKER_VERSION": ""}, "source 为 index 时要给 worker-version"),
    ({"PUSH": "yes"}, "push 只能是 true 或 false，收到「yes」"),
    ({"TAGS": " \n"}, "tags 至少要有一个镜像引用"),
    ({"TAGS": "a:gate\nb:gate"}, "不推送时 tags 恰好一个（读回的就是它），收到 2 个"),
    ({"OCI_VERSION": ""}, "oci-version 与 oci-revision 都不能为空"),
    ({"OCI_REVISION": ""}, "oci-version 与 oci-revision 都不能为空"),
    ({"UV_VERSION": None}, "调用方工作流的 env 里要有 UV_VERSION 与 PYTHON_VERSION（执行 worker_labels.py 的工具链版本）"),
    ({"PYTHON_VERSION": None}, "调用方工作流的 env 里要有 UV_VERSION 与 PYTHON_VERSION（执行 worker_labels.py 的工具链版本）"),
], ids=lambda v: "-".join(v) if isinstance(v, dict) else None)
def test_the_action_refuses_inputs_it_cannot_build_from(tmp_path, change, problem):
    given = {k: v for k, v in {**_GOOD_INPUTS, **change}.items() if v is not None}
    assert _run_shell_step(_action_step("inputs"), given, tmp_path) == (
        WorkerExit(1, "", f"::error::镜像构建 action 的输入不对：{problem}\n"), "")


@pytest.mark.parametrize("engine, staged, source_arg", [
    ("novaact", "gherkai_worker_novaact-1.2.3-py3-none-any.whl", "WORKER_WHEEL=gherkai_worker_novaact-1.2.3-py3-none-any.whl"),
    ("midscene", "gherkai-worker-midscene-1.2.3.tgz", "WORKER_TARBALL=gherkai-worker-midscene-1.2.3.tgz"),
], ids=["novaact", "midscene"])
def test_the_action_puts_the_local_artifact_into_a_context_under_runner_temp(tmp_path, engine, staged, source_arg):
    """local 态：经共用脚本挑出这个引擎的产物（产物目录里另一个引擎的产物与无关的文件都不拷），放进 RUNNER_TEMP 下新建的临时目录
    （随 job 结束清空，活得过第二遍构建），交出它与来源参数。临时目录名的 6 位后缀由 mktemp 随机取、输入固定不了，所以目录名按形态比，
    GITHUB_OUTPUT 的 context 一行与它对照；其余整份比。"""
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    dist = _dist(tmp_path, ["gherkai_worker_novaact-1.2.3-py3-none-any.whl", "gherkai-worker-midscene-1.2.3.tgz"])
    got, output = _run_shell_step(_action_step("source"), {
        "ENGINE": engine, "SOURCE": "local", "ARTIFACT_DIR": str(dist), "WORKER_VERSION": "", "RUNNER_TEMP": str(runner_temp)},
        tmp_path)
    [ctx] = list(runner_temp.iterdir())
    assert typed((ctx.name, got, output, tree(ctx))) == (
        matching_text(r"worker-context\.[A-Za-z0-9]{6}"), WorkerExit(0, "", ""),
        f"context={ctx}\nbuild-args<<__BUILD_ARGS__\nWORKER_SOURCE=local\n{source_arg}\n__BUILD_ARGS__\n",
        {".": Dir(), staged: File(b"artifact")})


def test_the_action_builds_the_index_source_from_the_engine_directory(tmp_path):
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    got, output = _run_shell_step(_action_step("source"), {
        "ENGINE": "midscene", "SOURCE": "index", "ARTIFACT_DIR": "", "WORKER_VERSION": "1.5.0",
        "RUNNER_TEMP": str(runner_temp)}, tmp_path)
    assert (got, output) == (WorkerExit(0, "", ""), (
        "context=engines/midscene\nbuild-args<<__BUILD_ARGS__\nWORKER_SOURCE=index\nWORKER_VERSION=1.5.0\n__BUILD_ARGS__\n"))
    assert list(runner_temp.iterdir()) == []


def test_the_action_stops_when_the_local_artifact_is_not_exactly_one(tmp_path):
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    src = _dist(tmp_path, [])
    got, output = _run_shell_step(_action_step("source"), {
        "ENGINE": "novaact", "SOURCE": "local", "ARTIFACT_DIR": str(src), "WORKER_VERSION": "",
        "RUNNER_TEMP": str(runner_temp)}, tmp_path)
    assert (got, output) == (
        WorkerExit(1, "", f"::error::{src} 里应恰有一个 gherkai_worker_novaact-*.whl，实际 0 个：（无）\n"), "")


def _render(value: str, values: dict[str, str]) -> str:
    """把 `${{ 表达式 }}` 换成给定的取值；遇到没有给出取值的表达式即失败。"""
    def one(m: re.Match) -> str:
        assert m.group(1) in values, f"没有给出 {m.group(1)} 的取值"
        return values[m.group(1)]
    return re.sub(r"\$\{\{\s*(.*?)\s*\}\}", one, value)


@pytest.mark.parametrize("engine", ["novaact", "midscene"])
def test_the_action_and_image_gate_build_the_same_stages_with_the_same_build_args_and_platform(tmp_path, engine):
    """构建那一步两边用的工具不同（build-push-action 与 docker build）、共用不了，这里对照它的参数：安装阶段名、构建参数（来源参数连同
    取值，两个标注参数只给名字）、平台与 Dockerfile。action 一侧执行 source 步骤得到来源参数，再代入两遍 build-push-action 的输入。
    source 步骤在 RUNNER_TEMP 下新建的临时目录名的 6 位后缀由 mktemp 随机取、输入固定不了，所以目录名按形态比，GITHUB_OUTPUT 的
    context 一行与它对照；其余整份比。"""
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    (tmp_path / "action").mkdir()
    name, arg = _ARTIFACT[engine]
    source = ["WORKER_SOURCE=local", f"{arg}={name}"]
    staged, output = _run_shell_step(_action_step("source"), {
        "ENGINE": engine, "SOURCE": "local", "ARTIFACT_DIR": str(_dist(tmp_path / "action", [name])),
        "WORKER_VERSION": "", "RUNNER_TEMP": str(runner_temp)}, tmp_path)
    [ctx] = list(runner_temp.iterdir())
    source_args = "\n".join(source)
    assert typed((ctx.name, staged, output, tree(ctx))) == (
        matching_text(r"worker-context\.[A-Za-z0-9]{6}"), WorkerExit(0, "", ""),
        f"context={ctx}\nbuild-args<<__BUILD_ARGS__\n{source_args}\n__BUILD_ARGS__\n", {".": Dir(), name: File(b"artifact")})
    values = {"inputs.engine": engine, "inputs.source": "local", "steps.source.outputs.build-args": source_args}
    action_side = []
    for step_id in ("install", "build"):
        w = _action_step(step_id)["with"]
        action_side.append((_render(w["target"], values) if "target" in w else None,
                            [ln for ln in _render(w["build-args"], values).splitlines() if ln],
                            w["platforms"], _render(w["file"], values)))

    built, calls, _, _ = _run_gate(tmp_path, engine, _self_description(engine))
    assert built == WorkerExit(0, _gate_out(engine), "")
    gate_side = []
    for argv in (c.value["argv"] for c in calls if c.value["argv"][0] == "build"):
        gate_side.append((argv[argv.index("--target") + 1] if "--target" in argv else None, _build_arg_values(argv),
                          argv[argv.index("--platform") + 1], str(Path(argv[argv.index("-f") + 1]).relative_to(REPO))))

    expected = [("worker-local", source, "linux/amd64", f"engines/{engine}/Dockerfile"),
                (None, [*source, "WORKER_PROTOCOL_VERSION", "WORKER_CAPABILITIES"], "linux/amd64", f"engines/{engine}/Dockerfile")]
    assert action_side == expected
    assert gate_side == expected


# ---- 两条工作流 ---------------------------------------------------------------------------------------------------
_SKIP_IF = "steps.exists.outputs.skip != 'true'"


def _jobs(workflow: str) -> dict:
    return yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))["jobs"]


def _gate_call(version: str) -> dict:
    """两处镜像 gate 调 action 的那一步：local 态、不推送，只差 version 的来源。"""
    return {"name": "local 态构建 + 冒烟 + 读回两个镜像标注（不推送）", "uses": _ACTION_REF, "with": {
        "engine": "${{ matrix.engine }}", "source": "local", "artifact-dir": "${{ runner.temp }}/gate-input", "push": False,
        "tags": "gherkai-worker-${{ matrix.engine }}:gate", "oci-version": version, "oci-revision": "${{ github.sha }}"}}


_PUSH_CALL = {"name": "index 态构建并推送", "id": "build", "if": _SKIP_IF, "uses": _ACTION_REF, "with": {
    "engine": "${{ matrix.engine }}", "source": "index", "worker-version": "${{ needs.build.outputs.version }}",
    "push": True, "tags": "${{ steps.meta.outputs.tags }}", "oci-version": "${{ needs.build.outputs.version }}",
    "oci-revision": "${{ github.sha }}"}}
_WORKFLOW_FILES = sorted(p.name for p in WORKFLOWS.iterdir() if p.suffix in (".yml", ".yaml"))


def _calls_the_action(step: dict) -> bool:
    """这一步调用镜像构建 action：以本地路径 `./.github/actions/build-worker-image`，或以远端引用
    `<owner>/<repo>/.github/actions/build-worker-image@<ref>`（`@` 之前的路径以 action 的目录结尾）。"""
    return str(step.get("uses", "")).split("@", 1)[0].rstrip("/").endswith("/.github/actions/build-worker-image")


@pytest.mark.parametrize("step, calls", [
    ({"uses": "./.github/actions/build-worker-image"}, True),
    ({"uses": "./.github/actions/build-worker-image/"}, True),
    ({"uses": "zhiyanliu/gherkai/.github/actions/build-worker-image@main"}, True),
    ({"uses": "someone/fork/.github/actions/build-worker-image@0123456789abcdef0123456789abcdef01234567"}, True),
    ({"uses": "./.github/actions/build-worker-image-next"}, False),
    ({"uses": "actions/checkout@v7.0.1"}, False),
    ({"run": "echo ./.github/actions/build-worker-image"}, False),
], ids=lambda v: None if isinstance(v, bool) else (v.get("uses") or v.get("run")))
def test_the_check_for_action_calls_recognizes_these_steps(step, calls):
    """下一条用例按这个判断认出调用 action 的步骤：本地路径与远端引用都认得出，名字相近的别的 action 与 run 里出现的路径不误认。"""
    assert _calls_the_action(step) is calls


def test_the_three_image_builds_call_the_action_and_differ_only_in_source_push_and_tags():
    """日常 CI 的镜像 gate、发布链的镜像 gate 与正式推送三处都调镜像构建 action，调用的那一步按整份键比；两处 gate 只差 version 的来源
    （日常构建算出的版本与发布的版本），gate 与正式推送只差安装来源（连带产物目录或版本）、推不推送与 tags。两处 gate 的调用不带条件、
    不带 continue-on-error：gate 失败时 job 失败；正式推送只在版本镜像不存在时执行。读的是 .github/workflows 下全部工作流文件（恰是
    ci.yml、pages.yml 与 release.yml），以本地路径或远端引用调用 action 的每一步按出现的先后列出，同一个 job 里多出的调用也在其中；
    push 连同类型比（写成 0 或 1 也要比得出不同）。"""
    calls = [(workflow, job_id, step)
             for workflow in _WORKFLOW_FILES for job_id, job in _jobs(workflow).items()
             for step in job.get("steps", []) if _calls_the_action(step)]
    assert typed((_WORKFLOW_FILES, calls)) == typed((["ci.yml", "pages.yml", "release.yml"], [
        ("ci.yml", "image-gate", _gate_call("${{ needs.build-smoke.outputs.version }}")),
        ("release.yml", "image-gate", _gate_call("${{ needs.build.outputs.version }}")),
        ("release.yml", "images", _PUSH_CALL),
    ]))


_BUILD_ACTIONS = ("docker/build-push-action@", "docker/bake-action@", "docker/setup-buildx-action@")
_BUILD_SCRIPTS = ("image_gate.sh", "worker_labels.py", "stage_artifact.sh", "check_image_labels.sh")
# docker CLI 构建镜像的各种写法：`docker build`、`docker image build`、`docker builder build`、`docker buildx build`（及其别名
# `docker buildx b`）、`docker buildx bake`、`docker compose build`；`docker buildx imagetools …` 只查询、不构建。两个词之间是空白或
# 行尾的续行符，docker 与它的管理命令之后都可以跟选项（`docker --context ci build`、`docker buildx --builder b build`）：以 - 开头的
# 一个词，可以跟一个不以 - 开头的取值或一段引号括起的取值。
_SEP = r"(?:\s|\\\n)+"
_OPTIONS = rf"(?:{_SEP}-\S+(?:{_SEP}(?:\"[^\"]*\"|'[^']*'|[^\s\"'-]\S*))?)*"
_DOCKER_BUILD = re.compile(
    rf"\bdocker{_OPTIONS}{_SEP}(?:(?:buildx|image|builder|compose){_OPTIONS}{_SEP})?(?:build|bake|b)\b")


def _builds_an_image(step: dict) -> bool:
    run = step.get("run", "")
    return (str(step.get("uses", "")).startswith(_BUILD_ACTIONS) or any(s in run for s in _BUILD_SCRIPTS)
            or _DOCKER_BUILD.search(run) is not None)


@pytest.mark.parametrize("step, builds", [
    ({"run": "docker build -t x ."}, True),
    ({"run": "docker image build -t x ."}, True),
    ({"run": "docker builder build -t x ."}, True),
    ({"run": "docker buildx build --platform linux/amd64 -f engines/novaact/Dockerfile --load -t x dist"}, True),
    ({"run": "docker buildx b -t x ."}, True),
    ({"run": "docker buildx bake worker"}, True),
    ({"run": "docker compose build"}, True),
    ({"run": "set -euo pipefail\ndocker  buildx\tbuild ."}, True),
    ({"run": "docker --context ci build -t x ."}, True),
    ({"run": "docker -D --log-level debug image build -t x ."}, True),
    ({"run": "docker buildx --builder gate build --load -t x ."}, True),
    ({"run": 'docker compose -f "ci compose.yml" --profile gate build'}, True),
    ({"run": "docker --config=/tmp/docker buildx bake worker"}, True),
    ({"run": "docker buildx \\\n  build -t x ."}, True),
    ({"uses": "docker/build-push-action@v7.3.0"}, True),
    ({"uses": "docker/bake-action@v6.0.0"}, True),
    ({"uses": "docker/setup-buildx-action@v4.3.0"}, True),
    ({"run": 'bash .github/scripts/image_gate.sh novaact "${RUNNER_TEMP}/gate-input"'}, True),
    ({"run": "uv run --no-project python .github/scripts/worker_labels.py novaact img"}, True),
    ({"run": "bash .github/scripts/stage_artifact.sh novaact dist ctx"}, True),
    ({"run": "bash .github/scripts/check_image_labels.sh img"}, True),
    ({"run": 'docker buildx imagetools inspect "${IMAGE}:${VERSION}"'}, False),
    ({"run": "docker image inspect --format '{{json .Config.Labels}}' img"}, False),
    ({"run": "docker run --rm img --capabilities"}, False),
    ({"run": "docker buildx ls"}, False),
    ({"run": 'docker --context ci buildx --builder gate imagetools inspect "${IMAGE}:${VERSION}"'}, False),
    ({"uses": "docker/login-action@v4.6.0"}, False),
], ids=lambda v: None if isinstance(v, bool) else (v.get("run") or v.get("uses")))
def test_the_check_for_image_builds_recognizes_these_steps(step, builds):
    """下一条用例认构建步的判断：各种构建镜像的写法（词之间带选项、续行）都认得出，只查询镜像的写法不误认。"""
    assert _builds_an_image(step) is builds


def test_no_workflow_builds_a_worker_image_outside_the_action():
    """镜像构建只有一条路径：各条工作流里没有别的步骤构建镜像、装 buildx、算两个标注的取值或执行本机构建与两个共用脚本。images job
    查询版本镜像那一步（执行 version_image_exists.sh，脚本里是 `docker buildx imagetools inspect`）不算构建。"""
    assert not _builds_an_image(_images_step("版本镜像已存在则跳过（版本 tag 不可变）"))
    found = [(workflow, job_id, step.get("name") or step.get("uses"))
             for workflow in _WORKFLOW_FILES for job_id, job in _jobs(workflow).items()
             for step in job.get("steps", []) if _builds_an_image(step)]
    assert found == []


_GATE_STRATEGY = {"fail-fast": False, "matrix": {"include": [{"engine": "novaact", "artifact": "dist"},
                                                             {"engine": "midscene", "artifact": "npm-tarball"}]}}
_GATE_DOWNLOAD = {"uses": "actions/download-artifact@v8.0.1",
                  "with": {"name": "${{ matrix.artifact }}", "path": "${{ runner.temp }}/gate-input"}}


@pytest.mark.parametrize("workflow, expected", [
    ("ci.yml", {"name": "image gate ${{ matrix.engine }}（local 态，不推送）", "needs": ["node", "build-smoke"],
                "runs-on": "ubuntu-latest", "strategy": _GATE_STRATEGY,
                "steps": [{"uses": "actions/checkout@v7.0.1"}, _GATE_DOWNLOAD,
                          _gate_call("${{ needs.build-smoke.outputs.version }}")]}),
    ("release.yml", {"name": "image gate ${{ matrix.engine }}", "needs": "build", "runs-on": "ubuntu-latest",
                     "permissions": {"contents": "read"}, "strategy": _GATE_STRATEGY,
                     "steps": [{"uses": "actions/checkout@v7.0.1", "with": {"persist-credentials": False}}, _GATE_DOWNLOAD,
                               _gate_call("${{ needs.build.outputs.version }}")]}),
])
def test_the_image_gate_jobs_check_out_download_the_artifact_and_call_the_action(workflow, expected):
    """整份 job 比，连同取值的类型（fail-fast、persist-credentials 与 push 是布尔值）。action 从检出的工作区读脚本与 Dockerfile：调用
    之前先 checkout；产物下载到的目录就是交给 action 的产物目录；两个引擎各自给出结果、互不取消。job 与各步都不带条件、不带
    continue-on-error：任一引擎的 gate 失败，job 即失败。"""
    assert typed(_jobs(workflow)["image-gate"]) == typed(expected)


def test_publishing_to_pypi_and_npm_waits_for_the_image_gate():
    """① PyPI 与 ② npm 都依赖 image-gate，条件只看仓库：任一引擎的 gate 失败，两个发布 job 都不执行（条件里没有 always() 这类在依赖
    失败之后照样执行的写法）。"""
    jobs = _jobs("release.yml")
    assert {job: {key: jobs[job].get(key) for key in ("needs", "if")} for job in ("pypi", "npm")} == {
        "pypi": {"needs": ["build", "image-gate"], "if": "github.repository == 'zhiyanliu/gherkai'"},
        "npm": {"needs": ["build", "image-gate"], "if": "github.repository == 'zhiyanliu/gherkai'"},
    }


def test_the_ci_image_gate_takes_the_version_computed_by_the_daily_build():
    """版本取自已核过的产物：build-smoke 整份 job 比，连同取值的类型。算版本那一步排在产物校验之后，经 build-smoke 的输出交给 image-gate
    （image-gate 一侧的 needs 与 oci-version 由上面整份比 job 与调用的两条用例核对）。两步的脚本换成占位：算版本的由下一条用例执行，
    gate 演练的由 test_check_release_version.py 的
    test_the_check_runs_after_a_full_checkout_and_uv_before_the_build_it_guards_and_its_failure_fails_the_job 整份比。"""
    job = _jobs("ci.yml")["build-smoke"]
    masked = {"version", "发布 gate 演练（本地临时 tag，不 push）"}
    assert typed({**job, "steps": _scripts_masked(job["steps"], masked)}) == typed({
        "name": "uv build --all-packages（打包元数据 smoke）", "runs-on": "ubuntu-latest",
        "outputs": {"version": "${{ steps.version.outputs.version }}"},
        "steps": [
            {"uses": "actions/checkout@v7.0.1", "with": {"fetch-depth": 0}},
            {"uses": "astral-sh/setup-uv@v10.0.1", "with": {
                "version": "${{ env.UV_VERSION }}", "python-version": "${{ env.PYTHON_VERSION }}", "enable-cache": True,
                "cache-dependency-glob": "uv.lock"}},
            {"run": "uv build --all-packages --out-dir dist"},
            {"name": "产物校验（成员齐全 / 版本一致 / 兄弟包 pin 已渲染）",
             "run": "uv run --no-project python .github/scripts/check_dist_metadata.py --dist dist"},
            {"name": "日常构建算出的版本（镜像 gate 写进 OCI 标注 org.opencontainers.image.version）", "id": "version",
             "run": _SCRIPT_NOT_COMPARED},
            {"uses": "actions/upload-artifact@v7.0.1",
             "with": {"name": "dist", "path": "dist/", "if-no-files-found": "error", "overwrite": True}},
            {"name": "发布 gate 演练（本地临时 tag，不 push）", "run": _SCRIPT_NOT_COMPARED},
        ]})


def test_the_ci_image_gate_runs_on_every_push_and_pull_request():
    """日常 CI 的触发整份比：任何分支的 push、PR 与手动触发，不按路径或分支排除。镜像 gate 与它依赖的两个 job 都不带 if，每次触发都执行：
    node 与 build-smoke 按 job 的键序列比，image-gate 的整份 job 由上面的用例比。并发设置整份比：只按 ref 分组，同一 ref 上较新的一次
    触发取消仍在执行的旧一次，别的 ref 上的触发互不取消。PyYAML 把顶层的键 `on` 读成 True。"""
    workflow = yaml.safe_load((WORKFLOWS / "ci.yml").read_text(encoding="utf-8"))
    jobs = workflow["jobs"]
    got = (workflow[True], workflow.get("concurrency"), {job: list(jobs[job]) for job in ("node", "build-smoke")})
    assert typed(got) == typed((
        {"push": {"branches": ["**"]}, "pull_request": None, "workflow_dispatch": None},
        {"group": "ci-${{ github.ref }}", "cancel-in-progress": True},
        {"node": ["name", "runs-on", "defaults", "steps"], "build-smoke": ["name", "runs-on", "outputs", "steps"]}))


def test_the_ci_version_step_reads_the_version_from_the_novaact_wheel_name(tmp_path):
    """日常提交上算出的版本带开发段与本地段：原样取出 wheel 文件名里的版本段。"""
    [step] = [s for s in _jobs("ci.yml")["build-smoke"]["steps"] if s.get("id") == "version"]
    dist = tmp_path / "dist"
    dist.mkdir()
    for name in ("gherkai_worker_novaact-1.4.9.post16.dev0+g1a2b3c4-py3-none-any.whl",
                 "gherkai_worker_novaact-1.4.9.post16.dev0+g1a2b3c4.tar.gz",
                 "gherkai_core-1.4.9.post16.dev0+g1a2b3c4-py3-none-any.whl"):
        (dist / name).write_text("x", encoding="utf-8")
    out = tmp_path / "github_output"
    out.write_text("", encoding="utf-8")
    got = process_exit(["bash", "-e", "-c", step["run"]], env=worker_env(GITHUB_OUTPUT=str(out)), cwd=tmp_path, timeout=60)
    assert (got, out.read_bytes().decode("utf-8")) == (WorkerExit(0, "", ""), "version=1.4.9.post16.dev0+g1a2b3c4\n")


def test_release_images_job_keeps_only_its_own_steps_around_the_action_and_skips_it_when_the_version_image_exists():
    """整份 job 比。留在 images job 里的是只属 ③ 的五步（等索引可见、算镜像 tag、登录、版本镜像已存在则跳过、记 digest）；版本镜像已存在
    时 action 与记 digest 都跳过，digest 取自查询结果，构建时取自 action 的输出。除这两步之外没有一步带条件，没有一步带
    continue-on-error：查询失败时 job 停下，不误入构建、覆盖不可变的版本 tag。查询一步执行 version_image_exists.sh、给的是算镜像 tag
    一步算出的镜像名与本次的版本，这一步整份比，脚本本身由下面以子进程执行它的用例核对；记 digest 的脚本同样由下面执行它的用例核对，
    算镜像 tag 的脚本（latest 的判定）不在本文件之内，这两步只比其余的键。连同取值的类型比（fail-fast、persist-credentials 与 push
    是布尔值）。"""
    job = _jobs("release.yml")["images"]
    assert typed({**job, "steps": _scripts_masked(job["steps"], {"meta", "记 digest"})}) == typed({
        "name": "base image ${{ matrix.engine }}", "needs": ["build", "pypi", "npm"], "runs-on": "ubuntu-latest",
        "permissions": {"contents": "read", "packages": "write"},
        "strategy": {"fail-fast": False, "matrix": {"include": [
            {"engine": "novaact", "index": "pypi", "package": "gherkai-worker-novaact"},
            {"engine": "midscene", "index": "npm", "package": "@gherkai/worker-midscene"}]}},
        "steps": [
            {"uses": "actions/checkout@v7.0.1", "with": {"persist-credentials": False}},
            {"name": "等索引可见",
             "run": 'bash .github/scripts/wait_for_index.sh "${{ matrix.index }}" "${{ matrix.package }}" "${VERSION}"',
             "env": {"VERSION": "${{ needs.build.outputs.version }}"}},
            {"name": "算镜像 tag", "id": "meta", "run": _SCRIPT_NOT_COMPARED,
             "env": {"ENGINE": "${{ matrix.engine }}", "VERSION": "${{ needs.build.outputs.version }}"}},
            {"uses": "docker/login-action@v4.6.0",
             "with": {"registry": "ghcr.io", "username": "${{ github.actor }}", "password": "${{ secrets.GITHUB_TOKEN }}"}},
            {"name": "版本镜像已存在则跳过（版本 tag 不可变）", "id": "exists",
             "run": 'bash .github/scripts/version_image_exists.sh "${IMAGE}" "${VERSION}"',
             "env": {"IMAGE": "${{ steps.meta.outputs.image }}", "VERSION": "${{ needs.build.outputs.version }}"}},
            _PUSH_CALL,
            {"name": "记 digest", "if": _SKIP_IF, "run": _SCRIPT_NOT_COMPARED,
             "env": {"IMAGE": "${{ steps.meta.outputs.image }}", "VERSION": "${{ needs.build.outputs.version }}",
                     "DIGEST": "${{ steps.build.outputs.digest }}"}},
        ]})


def _images_step(name: str) -> dict:
    [step] = [s for s in _jobs("release.yml")["images"]["steps"] if s.get("name") == name]
    return step


def _run_images_step(name: str, tmp_path: Path, env: dict[str, str]) -> tuple[WorkerExit, str, str]:
    out, summary = tmp_path / "github_output", tmp_path / "step_summary"
    out.write_bytes(b"")
    summary.write_bytes(b"")
    got = process_exit(["bash", "-e", "-c", _images_step(name)["run"]],
                       env=worker_env(GITHUB_OUTPUT=str(out), GITHUB_STEP_SUMMARY=str(summary), **env), cwd=tmp_path, timeout=60)
    return got, out.read_bytes().decode("utf-8"), summary.read_bytes().decode("utf-8")


def _fake_imagetools(tmp_path: Path, *, stdout: str, stderr: str, code: int) -> tuple[Path, Path]:
    """docker 替身：每次调用把整份参数记一行，打印给定的输出并以给定的退出码结束。返回放它的目录与调用记录的文件（由 _calls 读回）。"""
    bindir = tmp_path / "imagetools-bin"
    bindir.mkdir()
    log = tmp_path / "imagetools.log"
    _write_exec(bindir / "docker", f"""#!{sys.executable}
import json, sys
with open({str(log)!r}, "a", encoding="utf-8") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
sys.stdout.write({stdout!r})
sys.stderr.write({stderr!r})
sys.exit({code})
""")
    return bindir, log


def _script_tools(tmp_path: Path) -> Path:
    """只放 version_image_exists.sh 要用的 bash、awk 与 grep 的目录（各是指向本机那一个的符号链接）：执行时 PATH 上只有它与用例给的
    docker 替身，本机装没装 docker 不影响结果。"""
    tools = tmp_path / "tools-bin"
    tools.mkdir()
    for name in ("bash", "awk", "grep"):
        found = shutil.which(name)
        assert found is not None, f"前提：本机有 {name}"
        (tools / name).symlink_to(found)
    return tools


VERSION_IMAGE = REPO / ".github/scripts/version_image_exists.sh"
_REF = "ghcr.io/o/gherkai-worker-novaact:1.5.0"


def _query_version_image(tmp_path: Path, docker: tuple[str, str, int] | None, *, argv=("ghcr.io/o/gherkai-worker-novaact", "1.5.0"),
                         env: dict[str, str | None] | None = None) -> tuple[WorkerExit, str, str, list]:
    """以真实子进程执行 version_image_exists.sh，返回（整份出口，GITHUB_OUTPUT 的整份内容，GITHUB_STEP_SUMMARY 的整份内容，发给 docker
    的调用）。docker 是替身的（标准输出，标准错误，退出码）；None 即 PATH 上没有 docker。两个文件事先建成空文件，按字节读回再解码。"""
    out, summary = tmp_path / "github_output", tmp_path / "step_summary"
    out.write_bytes(b"")
    summary.write_bytes(b"")
    path = [_script_tools(tmp_path)]
    log = tmp_path / "imagetools.log"
    if docker is not None:
        bindir, log = _fake_imagetools(tmp_path, stdout=docker[0], stderr=docker[1], code=docker[2])
        path.insert(0, bindir)
    given = {"PATH": os.pathsep.join(str(p) for p in path), "GITHUB_OUTPUT": str(out), "GITHUB_STEP_SUMMARY": str(summary), **(env or {})}
    got = process_exit(["bash", str(VERSION_IMAGE), *argv], cwd=tmp_path, timeout=60, env=worker_env(**given))
    calls = json_lines(log.read_bytes().decode("utf-8")) if log.exists() else []
    return got, out.read_bytes().decode("utf-8"), summary.read_bytes().decode("utf-8"), calls


# 查询的是这一次要发行的版本镜像，不是 latest 或别的 tag：发给 docker 的调用恰为这一次
_INSPECT_THE_VERSION_IMAGE = [["buildx", "imagetools", "inspect", "ghcr.io/o/gherkai-worker-novaact:1.5.0"]]
_EXISTING = ("Name:      ghcr.io/o/gherkai-worker-novaact:1.5.0\n"
             "MediaType: application/vnd.oci.image.manifest.v1+json\n"
             "Digest:    sha256:1111\n")
_NO_DIGEST = ("Name:      ghcr.io/o/gherkai-worker-novaact:1.5.0\n"
              "MediaType: application/vnd.oci.image.index.v1+json\n")
_NO_CREDENTIAL_HELPER = ('ERROR: error getting credentials - err: exec: "docker-credential-desktop": executable file not found in $PATH, '
                         "out: ``\n")
# 鉴权或权限失败时的报错带着 manifests 地址：含 manifest 一词而不是错误码 manifest unknown
_FORBIDDEN = "ERROR: unexpected status from HEAD request to https://ghcr.io/v2/o/gherkai-worker-novaact/manifests/1.5.0: 403 Forbidden\n"


def _query_failed(answer: str) -> tuple[WorkerExit, str, str, list]:
    """查询失败（不是确认不存在）时的整份结果：以 1 退出，标准错误是 ::error:: 一句、处置、再接查询的整份输出，两个文件都不写。"""
    return (WorkerExit(1, "", "::error::查询 ghcr.io/o/gherkai-worker-novaact:1.5.0 失败，没有往下构建。排除原因（网络、鉴权，容器引擎或"
                              f"凭证工具不可用）之后单独重新运行这个 job。查询的输出：{answer}"), "", "", _INSPECT_THE_VERSION_IMAGE)


_CONFIRMED_MISSING = (WorkerExit(0, "", ""), "skip=false\n", "", _INSPECT_THE_VERSION_IMAGE)


@pytest.mark.parametrize("docker, expected", [
    # 镜像存在：跳过构建，digest 取自查询结果
    ((_EXISTING, "", 0), (
        WorkerExit(0, "::notice::ghcr.io/o/gherkai-worker-novaact:1.5.0 已存在，跳过构建（版本 tag 不可变）\n", ""),
        "skip=true\n", "- `ghcr.io/o/gherkai-worker-novaact:1.5.0` 已存在 → `sha256:1111`（未重建）\n", _INSPECT_THE_VERSION_IMAGE)),
    # 确认不存在的两种回答：恰是 `ERROR: <镜像>:<版本>: not found` 的一行（只有这一行，或另有别的行），或带 registry 的错误码
    # manifest unknown
    (("", "ERROR: ghcr.io/o/gherkai-worker-novaact:1.5.0: not found\n", 1), _CONFIRMED_MISSING),
    (("", "WARNING: falling back to the default context\nERROR: ghcr.io/o/gherkai-worker-novaact:1.5.0: not found\n", 1),
     _CONFIRMED_MISSING),
    (("", "ERROR: ghcr.io/o/gherkai-worker-novaact:1.5.0: manifest unknown\n", 1), _CONFIRMED_MISSING),
    # 那一句嵌在更长的一行里：不恰是那一行，查询失败
    (("", "WARNING: retrying after ERROR: ghcr.io/o/gherkai-worker-novaact:1.5.0: not found\n", 1),
     _query_failed("WARNING: retrying after ERROR: ghcr.io/o/gherkai-worker-novaact:1.5.0: not found\n")),
    # 同一镜像、另一个版本不存在：不是这一次要发行的版本，查询失败
    (("", "ERROR: ghcr.io/o/gherkai-worker-novaact:1.4.0: not found\n", 1),
     _query_failed("ERROR: ghcr.io/o/gherkai-worker-novaact:1.4.0: not found\n")),
    # 凭证工具不在 PATH 上：输出里虽有 not found，不是确认不存在，查询失败、不构建
    (("", _NO_CREDENTIAL_HELPER, 1), _query_failed(_NO_CREDENTIAL_HELPER)),
    # 鉴权错误：同样是查询失败；带 manifests 地址的 403 也是
    (("", "ERROR: unauthorized\n", 1), _query_failed("ERROR: unauthorized\n")),
    (("", _FORBIDDEN, 1), _query_failed(_FORBIDDEN)),
    # 查询成功而输出里没有 Digest: 一行：取不到 digest，按查询失败处理，不写下空的 digest、不跳过
    ((_NO_DIGEST, "", 0), (WorkerExit(1, "", (
        "::error::查询 ghcr.io/o/gherkai-worker-novaact:1.5.0 失败：输出里没有 Digest: 一行，取不到这个版本镜像的 digest，没有往下构建。"
        "在 GHCR 上核对这个版本镜像、排除原因之后单独重新运行这个 job。查询的输出："
        "Name:      ghcr.io/o/gherkai-worker-novaact:1.5.0\nMediaType: application/vnd.oci.image.index.v1+json\n")), "", "",
        _INSPECT_THE_VERSION_IMAGE)),
    # PATH 上没有容器引擎：查询失败，不往下构建
    (None, (WorkerExit(1, "", "::error::查询 ghcr.io/o/gherkai-worker-novaact:1.5.0 失败：PATH 上没有 docker，没有往下构建。让 PATH 上有 "
                              "docker 之后单独重新运行这个 job\n"), "", "", [])),
], ids=["exists", "not-found", "not-found-after-another-line", "manifest-unknown", "not-found-inside-a-longer-line",
        "another-version-not-found", "credential-helper-not-found", "unauthorized", "forbidden-on-the-manifests-url", "no-digest-line",
        "no-docker"])
def test_the_version_image_query_builds_only_when_the_image_is_confirmed_missing(tmp_path, docker, expected):
    """只有确认版本镜像不存在才往下构建（skip=false）；已存在时跳过（skip=true）、从查询结果记下 digest；别的回答一律让这一步失败、
    两个文件都不写：查询失败时误入构建，推送成功就覆盖了已发行的版本镜像。比退出码、两个输出流、GITHUB_OUTPUT 与
    GITHUB_STEP_SUMMARY 的整份内容与发给 docker 的整份调用。"""
    assert _query_version_image(tmp_path, docker) == expected


@pytest.mark.parametrize("argv, env, said", [
    ((), {}, "::error::参数不对：应恰好给出非空的镜像名与版本两个参数。用法：version_image_exists.sh <镜像> <版本>\n"),
    (("ghcr.io/o/gherkai-worker-novaact", ""), {},
     "::error::参数不对：应恰好给出非空的镜像名与版本两个参数。用法：version_image_exists.sh <镜像> <版本>\n"),
    (("ghcr.io/o/gherkai-worker-novaact", "1.5.0"), {"GITHUB_OUTPUT": None},
     "::error::没有设环境变量 GITHUB_OUTPUT：查询结果写进它指向的文件。本脚本在 GitHub Actions 的步骤里执行\n"),
    (("ghcr.io/o/gherkai-worker-novaact", "1.5.0"), {"GITHUB_STEP_SUMMARY": None},
     "::error::没有设环境变量 GITHUB_STEP_SUMMARY：查询结果写进它指向的文件。本脚本在 GitHub Actions 的步骤里执行\n"),
], ids=["no-arguments", "empty-version", "no-github-output", "no-step-summary"])
def test_the_version_image_query_refuses_without_its_inputs(tmp_path, argv, env, said):
    """参数不是非空的镜像名与版本、或没有设写结果的两个环境变量时，以 2 退出，不查询、两个文件都不写。docker 替身摆着镜像存在的回答，
    查询了就照得出。"""
    assert _query_version_image(tmp_path, (_EXISTING, "", 0), argv=argv, env=env) == (WorkerExit(2, "", said), "", "", [])


_IMAGE_ENV = {"IMAGE": "ghcr.io/o/gherkai-worker-novaact", "VERSION": "1.5.0"}


@pytest.mark.parametrize("digest, expected", [
    ("sha256:2222", (WorkerExit(0, "", ""), "", "- `ghcr.io/o/gherkai-worker-novaact:1.5.0` → `sha256:2222`\n")),
    ("", (WorkerExit(1, (
        "::error::镜像构建 action 没有交回 ghcr.io/o/gherkai-worker-novaact:1.5.0 的 digest，记不下推出的是哪一份。查看上一步"
        "「index 态构建并推送」的日志，再单独重新运行这个 job：镜像已推送时，重新运行在「版本镜像已存在则跳过」一步跳过构建、从查询结果"
        "记下 digest；没有推送时重新构建并推送\n"), ""), "", "")),
], ids=["from-the-action", "action-gave-none"])
def test_the_built_image_digest_is_taken_from_the_action_output(tmp_path, digest, expected):
    """digest 缺失时说明怎样补救：单独重新运行这个 job，已推送的版本镜像在查询那一步被认出、从查询结果记下 digest
    （test_the_version_image_query_builds_only_when_the_image_is_confirmed_missing 的 exists 一格）。"""
    assert _run_images_step("记 digest", tmp_path, {**_IMAGE_ENV, "DIGEST": digest}) == expected
