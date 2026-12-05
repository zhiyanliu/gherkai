"""基础镜像两个镜像标注的写入（ADR 0037 决策 5「两个镜像标注」条；键、取值与放哪些键见 ADR 0038「概念模型」节下「镜像标注」段）。

四处一起决定发出去的基础镜像带什么标注：两个引擎 Dockerfile 的 final stage（ARG、核对冒烟与 LABEL）、`.github/scripts/worker_labels.py`
（算出两个构建参数）、`.github/scripts/image_gate.sh`（CI 与发布链镜像 gate 的两遍构建）与 release.yml 的 images job（推往 GHCR 的那次
构建）。真实构建要容器引擎，不在这里；这里离线核得了的是：

- Dockerfile 里两个标注的键名与 `gherkai_runtime.names` 的常量相同，取值绑在 worker_labels.py 输出的两个构建参数上，两条 ARG 排在
  核对冒烟与 LABEL 之前；
- final stage 的核对冒烟：从 Dockerfile 取出那一条 RUN、交给 /bin/sh 执行（RUN 的 shell 形式由 shell 展开变量，Docker 不改写它），
  worker 换成打印给定自述的替身，另有一条用真实的 worker；覆盖没给参数、取值与自述不一致与一致三类；
- worker_labels.py 取哪些键、协议版本取自哪里、自述不合时怎样失败；
- image_gate.sh 的两遍构建、传参与构建之后读回两个标注，docker 与 uv 换成替身；
- 两条工作流里算两个参数的 job 都先装 uv；release.yml 的 images job 两次构建的来源参数相同、带着两个参数推送、版本镜像已存在时
  整段跳过：那一段排在不可逆的发布之后，回归到那时才暴露就只能另发新版本。
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from gherkai_core.wire import WORKER_PROTOCOL_VERSION
from gherkai_runtime import compose, names

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / ".github/scripts/worker_labels.py"
GATE = REPO / ".github/scripts/image_gate.sh"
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
    """执行核对冒烟的环境：镜像里的 worker 换成替身（打印 FAKE_SELF_DESCRIPTION、以 FAKE_WORKER_EXIT 退出）或真实的 worker。"""
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    env = {k: v for k, v in os.environ.items() if k not in LABEL_ENV and k != "GHERKAI_STEPS_DIR"}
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
               raw_self_description: str | None = None, worker_exit: int = 0) -> subprocess.CompletedProcess:
    """执行 final stage 的核对冒烟；labels 是传入的构建参数（没给的不设）。self_description 为 None 且没有 raw 时用真实的 worker。"""
    fake = self_description is not None or raw_self_description is not None
    env = _worker_env(tmp_path, engine, fake=fake)
    if fake:
        env["FAKE_SELF_DESCRIPTION"] = raw_self_description if raw_self_description is not None else json.dumps(self_description)
        env["FAKE_WORKER_EXIT"] = str(worker_exit)
    env.update(labels)
    return subprocess.run(["/bin/sh", "-c", _check_command(engine)], env=env, cwd=tmp_path, capture_output=True,
                          text=True, stdin=subprocess.DEVNULL, timeout=60)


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
    assert tuple(json.loads(cmd[0][len("CMD "):])) == _labels_mod().WORKER_COMMAND[engine]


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
    r = _run_check(tmp_path, engine, labels, self_description=sd)
    assert r.returncode != 0
    assert r.stderr == (f"没有给构建参数 {' 与 '.join(missing)}。两个镜像标注的取值都以构建参数传入：在仓库根目录下用"
                        " .github/scripts/image_gate.sh 构建；或先只构建安装阶段，用 .github/scripts/worker_labels.py 从这份镜像算出"
                        "两个取值再传入，步骤见 .github/workflows/README.md\n"), r.stderr
    for name in set(LABEL_ENV) - set(missing):
        assert name not in r.stderr, f"给了 {name}，说明却点名了它：{r.stderr}"
    # 说明里给出的两个脚本与那份步骤说明在仓库里都在（照着说明找得到）
    for path in (".github/scripts/image_gate.sh", ".github/scripts/worker_labels.py", ".github/workflows/README.md"):
        assert (REPO / path).is_file(), path


@pytest.mark.parametrize("engine", ENGINES)
def test_check_passes_when_labels_match_self_description(tmp_path, engine):
    """只比标注里有的键：自述里随执行环境变化的键（停止宽限下限、模型、确定性 step 清单）不比。"""
    sd = _self_description(engine)
    r = _run_check(tmp_path, engine, _good_labels(sd), self_description=sd)
    assert r.returncode == 0, r.stderr


@pytest.mark.parametrize("engine", ENGINES)
def test_check_ignores_key_order_inside_objects(tmp_path, engine):
    sd = _self_description(engine)
    reordered = {"session_warmup": True, "targets": [dict(reversed(list(t.items()))) for t in sd["targets"]], "engine": engine}
    labels = {"WORKER_PROTOCOL_VERSION": str(WORKER_PROTOCOL_VERSION), "WORKER_CAPABILITIES": json.dumps(reordered)}
    r = _run_check(tmp_path, engine, labels, self_description=sd)
    assert r.returncode == 0, r.stderr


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
    r = _run_check(tmp_path, engine, {"WORKER_PROTOCOL_VERSION": ver, "WORKER_CAPABILITIES": json.dumps(caps)},
                   self_description=sd)
    assert r.returncode != 0
    assert r.stderr == f"镜像标注与 worker 的能力自述不一致：{expected}\n", r.stderr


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
    r = _run_check(tmp_path, engine, {"WORKER_PROTOCOL_VERSION": str(WORKER_PROTOCOL_VERSION),
                                      "WORKER_CAPABILITIES": caps % {"e": engine}}, self_description=sd)
    assert r.returncode != 0
    assert r.stderr == "构建参数 WORKER_CAPABILITIES 应是带 engine 与 targets 的 JSON 对象，收到的是 " + caps % {"e": engine} + "\n"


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
    r = _run_check(tmp_path, engine, _good_labels(sd), raw_self_description=raw)
    assert (r.returncode, r.stdout, r.stderr) == (1, "", "worker 的能力自述不是标准 JSON\n")


@pytest.mark.parametrize("engine", ENGINES)
def test_check_fails_when_the_worker_cannot_describe_itself(tmp_path, engine):
    sd = _self_description(engine)
    assert _run_check(tmp_path, engine, _good_labels(sd), self_description=sd, worker_exit=3).returncode != 0
    assert _run_check(tmp_path, engine, _good_labels(sd), raw_self_description="not json").returncode != 0


def _real_self_description(engine: str) -> dict:
    if engine == "novaact":
        cmd, cwd = [sys.executable, "-m", "gherkai_worker_novaact", "--capabilities"], None
    else:
        cmd, cwd = [NODE, "--import", "tsx", "src/bin.mts", "--capabilities"], MIDSCENE
    env = {k: v for k, v in os.environ.items() if k != "GHERKAI_STEPS_DIR"}
    out = subprocess.run(cmd, cwd=cwd, env=env, check=True, capture_output=True, stdin=subprocess.DEVNULL, timeout=60).stdout
    return json.loads(out)


_REAL_ENGINES = ("novaact", pytest.param("midscene", marks=[
    _NEEDS_NODE,
    pytest.mark.skipif(not (MIDSCENE / "node_modules" / "tsx").exists(),
                       reason="需要 engines/midscene 装好依赖（npm ci）才能执行真实的 midscene worker"),
]))


@pytest.mark.parametrize("engine", _REAL_ENGINES)
def test_labels_computed_from_the_real_worker_pass_the_check_and_the_contract(tmp_path, engine):
    """worker_labels.py 从真实 worker 的自述算出的两个参数，过得了 final stage 的核对，能力标注也合推送时要核的那份契约。"""
    m = _labels_mod()
    pairs = dict(m.build_args(_real_self_description(engine), engine))
    r = _run_check(tmp_path, engine, pairs)
    assert r.returncode == 0, r.stderr
    assert compose.capability_violations(json.loads(pairs[m.CAPABILITIES_ARG]), engine=engine) == []


# ---- worker_labels.py ---------------------------------------------------------------------------------------------
def test_protocol_version_is_the_core_constant():
    assert _labels_mod().protocol_version() == WORKER_PROTOCOL_VERSION


@pytest.mark.parametrize("engine", ["novaact", "midscene"])
def test_capabilities_label_takes_only_the_build_time_keys(engine):
    sd = _self_description(engine)
    label = _labels_mod().capabilities_label(sd, engine)
    assert set(label) == {"engine", "targets", "session_warmup"}  # 键的次序不是约定：读的一方都按 JSON 解析
    assert label == {k: sd[k] for k in label}


def test_capabilities_label_leaves_out_an_absent_optional_key():
    label = _labels_mod().capabilities_label(_self_description("novaact", session_warmup=_ABSENT), "novaact")
    assert set(label) == {"engine", "targets"}


def test_optional_capability_key_is_the_session_warmup_key():
    m = _labels_mod()
    assert m.OPTIONAL_CAPABILITY_KEYS == (compose.SESSION_WARMUP_KEY,)


@pytest.mark.parametrize("self_description, expected", [
    ([], "不是 JSON 对象"),
    (_self_description("novaact", engine=_ABSENT), "缺 engine"),
    (_self_description("novaact", targets=_ABSENT), "缺 targets"),
    (_self_description("midscene"), "能力自述写的引擎却是 'midscene'"),
])
def test_capabilities_label_rejects_an_unusable_self_description(self_description, expected):
    m = _labels_mod()
    with pytest.raises(m.LabelError, match=expected):
        m.capabilities_label(self_description, "novaact")


def test_build_args_names_and_values():
    """协议版本取自 core 的常量、不取自自述：final stage 拿它与自述的 schema_version 比，才照得出 worker 与 core 不同。"""
    m = _labels_mod()
    sd = _self_description("midscene", schema_version=WORKER_PROTOCOL_VERSION + 1)
    pairs = m.build_args(sd, "midscene")
    assert [name for name, _ in pairs] == [m.PROTOCOL_VERSION_ARG, m.CAPABILITIES_ARG]
    assert pairs[0][1] == str(WORKER_PROTOCOL_VERSION)
    assert json.loads(pairs[1][1]) == m.capabilities_label(sd, "midscene")
    assert " " not in pairs[1][1] and "\n" not in pairs[1][1], "取值要写成一行：调用方按行读、写进环境变量"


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
    env = {k: v for k, v in os.environ.items() if k not in LABEL_ENV}
    env["PATH"] = f"{bindir}{os.pathsep}{env.get('PATH', '')}"
    return env, log


def _calls(log: Path) -> list[dict]:
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []


def test_cli_prints_two_assignments_from_the_image_self_description(tmp_path):
    env, log = _fake_docker(tmp_path)
    sd = _self_description("novaact")
    env["FAKE_SELF_DESCRIPTION"] = json.dumps(sd)
    r = subprocess.run([sys.executable, str(SCRIPT), "novaact", "img:install"], env=env, capture_output=True, text=True,
                       stdin=subprocess.DEVNULL, timeout=60)
    assert r.returncode == 0, r.stderr
    m = _labels_mod()
    assert r.stdout.splitlines() == [f"{name}={value}" for name, value in m.build_args(sd, "novaact")]
    assert [c["argv"] for c in _calls(log)] == [
        ["run", "--rm", "--platform", "linux/amd64", "img:install", "python", "-m", "gherkai_worker_novaact", "--capabilities"]]


@pytest.mark.parametrize("output, exit_code, expected", [
    (json.dumps(_self_description("novaact")), 5, "退出码 5"),
    ("not json", 0, "不是合法的 JSON"),
    (json.dumps(_self_description("midscene")), 0, "写的引擎却是"),
])
def test_cli_fails_without_printing_assignments(tmp_path, output, exit_code, expected):
    env, _ = _fake_docker(tmp_path)
    env.update(FAKE_SELF_DESCRIPTION=output, FAKE_DOCKER_RUN_EXIT=str(exit_code))
    r = subprocess.run([sys.executable, str(SCRIPT), "novaact", "img:install"], env=env, capture_output=True, text=True,
                       stdin=subprocess.DEVNULL, timeout=60)
    assert r.returncode == 1 and r.stdout == ""
    assert "::error::" in r.stderr and expected in r.stderr, r.stderr


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
def test_cli_reads_the_self_description_as_standard_json(tmp_path, literal):
    """能力自述按标准 JSON 读（ADR 0037 决策 7「读的一方」的「标准 JSON」条）：不认识的键里有 NaN、Infinity 或 -Infinity 时整份不是 JSON，算不出标注，
    以 1 退出、不输出两行赋值，说明点名读到的是哪一个。"""
    env, _ = _fake_docker(tmp_path)
    sd = json.dumps(_self_description("novaact"))
    env.update(FAKE_SELF_DESCRIPTION=f'{sd[:-1]}, "future_key": {literal}}}', FAKE_DOCKER_RUN_EXIT="0")
    r = subprocess.run([sys.executable, str(SCRIPT), "novaact", "img:install"], env=env, capture_output=True, text=True,
                       stdin=subprocess.DEVNULL, timeout=60)
    assert (r.returncode, r.stdout) == (1, "")
    assert r.stderr == f"::error::镜像 img:install 里 novaact worker 的能力自述不是 JSON：其中的 {literal} 不属标准 JSON\n"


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
    r = subprocess.run([sys.executable, str(SCRIPT), "novaact", "img:install"], env=env, capture_output=True, text=True,
                       stdin=subprocess.DEVNULL, timeout=60)
    assert (r.returncode, r.stdout, r.stderr) == (1, "", f"::error::镜像 img:install 里 novaact worker 的能力自述{said}\n")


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
    r = subprocess.run([sys.executable, str(SCRIPT), "novaact", "img:install"], env=env, capture_output=True,
                       stdin=subprocess.DEVNULL, timeout=60)
    assert (r.returncode, r.stdout, r.stderr.decode("utf-8")) == (
        1, b"", f"::error::镜像 img:install 里 novaact worker 的能力自述{said}\n")


# ---- image_gate.sh 的两遍构建 ---------------------------------------------------------------------------------------
_ARTIFACT = {"novaact": ("gherkai_worker_novaact-1.2.3-py3-none-any.whl", "WORKER_WHEEL"),
             "midscene": ("gherkai-worker-midscene-1.2.3.tgz", "WORKER_TARBALL")}


def _labels_written(self_description: dict, engine: str) -> dict[str, str]:
    """LABEL 照传入的构建参数写下时，镜像上两个标注的取值。"""
    pv, caps = (value for _, value in _labels_mod().build_args(self_description, engine))
    return {names.IMAGE_LABEL_WORKER_PROTOCOL_VERSION: pv, names.IMAGE_LABEL_WORKER_CAPABILITIES: caps}


def _run_gate(tmp_path: Path, engine: str, self_description: dict, *, labels_on_image: dict[str, str] | None = None,
              arch: str = "amd64") -> tuple[subprocess.CompletedProcess, list[dict]]:
    """labels_on_image 是构建出的镜像上读得到的两个标注，缺省为照传入的构建参数写下的取值。"""
    env, log = _fake_docker(tmp_path)
    env["FAKE_SELF_DESCRIPTION"] = json.dumps(self_description)
    env["FAKE_LABELS"] = json.dumps(_labels_written(self_description, engine) if labels_on_image is None else labels_on_image)
    env["FAKE_ARCH"] = arch
    src = tmp_path / "dist"
    src.mkdir()
    (src / _ARTIFACT[engine][0]).write_bytes(b"artifact")
    (src / "unrelated-0.0.0.tar.gz").write_bytes(b"other")
    r = subprocess.run(["bash", str(GATE), engine, str(src)], env=env, capture_output=True, text=True,
                       stdin=subprocess.DEVNULL, timeout=60)
    return r, _calls(log)


def _build_arg_values(argv: list[str]) -> list[str]:
    return [argv[i + 1] for i, a in enumerate(argv) if a == "--build-arg"]


@pytest.mark.parametrize("engine", ["novaact", "midscene"])
def test_image_gate_builds_the_install_stage_first_then_the_whole_file_with_both_label_args(tmp_path, engine):
    m = _labels_mod()
    sd = _self_description(engine)
    r, calls = _run_gate(tmp_path, engine, sd)
    assert r.returncode == 0, r.stderr
    assert [c["argv"][0] for c in calls] == ["build", "run", "build", "image", "image", "image"]
    first, probe, final = (c["argv"] for c in calls[:3])
    name, arg = _ARTIFACT[engine]
    source = ["WORKER_SOURCE=local", f"{arg}={name}"]

    # 两遍都只构建 Fargate 执行的平台：第二遍才用得上第一遍的层缓存，从第一遍算出的标注也才对得上第二遍的镜像。
    for argv in (first, final):
        assert argv[argv.index("--platform") + 1] == "linux/amd64"
    assert _build_arg_values(first) == source
    assert first[first.index("--target") + 1] == "worker-local"
    assert first[first.index("-t") + 1] == f"gherkai-worker-{engine}:gate-install"

    assert probe == ["run", "--rm", "--platform", "linux/amd64", f"gherkai-worker-{engine}:gate-install",
                     *m.WORKER_COMMAND[engine], "--capabilities"]

    # 第二遍：同样的来源参数加两个只给名字的标注参数，取值经环境变量交给构建工具。
    assert "--target" not in final
    assert _build_arg_values(final) == source + [m.PROTOCOL_VERSION_ARG, m.CAPABILITIES_ARG]
    assert final[final.index("-t") + 1] == f"gherkai-worker-{engine}:gate"
    assert final[final.index("-f") + 1] == first[first.index("-f") + 1] == str(REPO / "engines" / engine / "Dockerfile")
    assert calls[2]["env"]["WORKER_PROTOCOL_VERSION"] == str(WORKER_PROTOCOL_VERSION)
    assert json.loads(calls[2]["env"]["WORKER_CAPABILITIES"]) == m.capabilities_label(sd, engine)
    assert calls[0]["env"] == {k: None for k in LABEL_ENV}, "第一遍不带标注参数"

    # 第二遍之后读回镜像上的两个标注（键是 names 的常量）。
    image = f"gherkai-worker-{engine}:gate"
    assert [c["argv"] for c in calls[3:]] == [
        ["image", "inspect", "--format", "{{.Architecture}}", image],
        ["image", "inspect", "--format", '{{index .Config.Labels "%s"}}' % names.IMAGE_LABEL_WORKER_PROTOCOL_VERSION, image],
        ["image", "inspect", "--format", '{{index .Config.Labels "%s"}}' % names.IMAGE_LABEL_WORKER_CAPABILITIES, image],
    ]


def test_image_gate_reads_the_labels_from_the_amd64_view_when_the_top_level_view_is_empty(tmp_path):
    """containerd 镜像存储里本机平台不是 amd64 时（如 arm Mac），顶层视图是空的，标注从 linux/amd64 的视图读。"""
    r, calls = _run_gate(tmp_path, "novaact", _self_description("novaact"), arch="")
    assert r.returncode == 0, r.stderr
    reads = [c["argv"] for c in calls[4:]]
    assert len(reads) == 2 and all(argv[2:4] == ["--platform", "linux/amd64"] for argv in reads), reads


def _label_cases(engine: str) -> dict[str, dict[str, str]]:
    written = _labels_written(_self_description(engine), engine)
    caps_key = names.IMAGE_LABEL_WORKER_CAPABILITIES
    return {
        # LABEL 排到 ARG 之前：两个标注都展开成空串。
        "both_empty": {k: "" for k in written},
        # 含引号的 JSON 取值在 LABEL 里被改写（引号被去掉）。
        "capabilities_rewritten": {**written, caps_key: written[caps_key].replace('"', "")},
        "protocol_absent": {caps_key: written[caps_key]},
    }


@pytest.mark.parametrize("engine", ["novaact", "midscene"])
@pytest.mark.parametrize("case", list(_label_cases("novaact")))
def test_image_gate_fails_when_a_label_on_the_image_differs_from_its_build_arg(tmp_path, engine, case):
    r, _ = _run_gate(tmp_path, engine, _self_description(engine), labels_on_image=_label_cases(engine)[case])
    assert r.returncode == 1
    assert "::error::" in r.stderr and "的取值与构建参数" in r.stderr, r.stderr


def test_image_gate_stops_before_the_final_build_when_labels_cannot_be_computed(tmp_path):
    r, calls = _run_gate(tmp_path, "novaact", _self_description("midscene"), labels_on_image={})
    assert r.returncode != 0
    assert [c["argv"][0] for c in calls] == ["build", "run"]


# ---- 两条工作流 ---------------------------------------------------------------------------------------------------
_SKIP_IF = "steps.exists.outputs.skip != 'true'"


def _jobs(workflow: str) -> dict:
    return yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))["jobs"]


def _step_at(steps: list[dict], what: str, pred) -> int:
    found = [i for i, s in enumerate(steps) if pred(s)]
    assert len(found) == 1, f"images job 里应恰有一步{what}，实际 {len(found)} 步"
    return found[0]


def _is_setup_uv(step: dict) -> bool:
    return str(step.get("uses", "")).startswith("astral-sh/setup-uv@")


def _list_input(text: str) -> list[str]:
    return [ln.strip() for ln in text.splitlines() if ln.strip()]


def test_every_job_that_computes_the_label_args_sets_up_uv_first():
    """image_gate.sh 与 images job 都用 uv 执行 worker_labels.py：没有 uv 时 gate 在发布之前失败，images job 在发布之后失败。"""
    users: dict[str, list[str]] = {}
    for workflow in ("ci.yml", "release.yml"):
        for job_id, job in _jobs(workflow).items():
            steps = job.get("steps", [])
            at = [i for i, s in enumerate(steps) if "image_gate.sh" in s.get("run", "") or "worker_labels.py" in s.get("run", "")]
            if not at:
                continue
            users.setdefault(workflow, []).append(job_id)
            uv = [i for i, s in enumerate(steps) if _is_setup_uv(s)]
            assert uv and min(uv) < min(at), f"{workflow} 的 {job_id} 要在算两个标注参数之前装 uv"
    assert users == {"ci.yml": ["image-gate"], "release.yml": ["image-gate", "images"]}


def test_release_images_job_computes_both_label_args_before_pushing_with_them():
    steps = _jobs("release.yml")["images"]["steps"]
    install = _step_at(steps, "构建安装阶段", lambda s: s.get("with", {}).get("target") == "worker-index")
    uv = _step_at(steps, "装 uv", _is_setup_uv)
    labels = _step_at(steps, "算两个标注的取值", lambda s: "worker_labels.py" in s.get("run", ""))
    push = _step_at(steps, "推送", lambda s: s.get("id") == "push")
    assert install < uv < labels < push
    iw, pw = steps[install]["with"], steps[push]["with"]
    assert steps[install]["uses"] == steps[push]["uses"]
    assert iw["load"] is True and iw["push"] is False, "安装阶段的镜像要载入本机，docker run 才找得到"
    assert iw["tags"].startswith("gherkai-worker-${{ matrix.engine }}:"), "安装阶段的构建要打一个本地 tag，worker_labels.py 在它里面执行能力自述"
    probe_ref = iw["tags"].replace("${{ matrix.engine }}", "${ENGINE}")
    assert steps[labels]["env"] == {"ENGINE": "${{ matrix.engine }}"}
    assert steps[labels]["run"].strip() == (
        f'uv run --no-project python .github/scripts/worker_labels.py "${{ENGINE}}" "{probe_ref}" >> "$GITHUB_ENV"')

    m = _labels_mod()
    pushed = _list_input(pw["build-args"])
    assert pushed[-2:] == [m.PROTOCOL_VERSION_ARG, m.CAPABILITIES_ARG], (
        "推送那次构建的 build-args 要带两个标注参数、只给名字（取值由上一步写进环境变量）")
    # 标注是从安装阶段那次构建出的镜像里算出的：两次的来源参数与构建输入不同，推出去的 worker 就不是算标注的那一份，
    # 或者安装阶段装不上 worker、这一段在发布之后失败。
    assert _list_input(iw["build-args"]) == pushed[:-2]
    for key in ("context", "file", "platforms"):
        assert iw[key] == pw[key], key


def test_release_images_job_skips_every_build_step_when_the_version_image_exists():
    """版本镜像已存在时，查询那一步之后的各步都跳过：否则算标注那一步找不到安装阶段的镜像，重新运行的 images job 失败。"""
    steps = _jobs("release.yml")["images"]["steps"]
    exists = _step_at(steps, "查版本镜像在不在", lambda s: s.get("id") == "exists")
    after = steps[exists + 1:]
    assert after
    for s in after:
        assert s.get("if") == _SKIP_IF, f"{s.get('name') or s.get('uses')} 没有带版本镜像已存在时跳过的条件"
