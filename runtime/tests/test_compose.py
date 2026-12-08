"""compose（组合根逻辑）单测：零费用。拉起 worker 的用例多数换掉 subprocess.run、不起子进程；要核真实拉起行为的几例起真实的子进程：
起不来时的各种 OSError、坏的 NOVA_ACT_TIMEOUT_S 不影响导入、假 worker 自称别的引擎，与带 `real_filesystem` 标记、核对锁持有到进程
退出的那一例。"""
from __future__ import annotations

import dataclasses
import errno
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from gherkai_core.adapters.run_store import run_dir
from gherkai_runtime import compose
from gherkai_runtime import names
from gherkai_core.scope import FeatureSource
from gherkai_core.wire import WORKER_PROTOCOL_VERSION

# 整份出口的共用辅助在 cli/tests（与 _doc_rules.py 同样经 sys.path 复用）
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli" / "tests"))
from _exits import (Dir, Raised, WorkerExit, json_doc, outcome, process_exit, running_process, spawns, tree, typed,  # noqa: E402
                    wait_for_path)


# 命令行工具的发行版本：由调用点传给定位链与能力自述查询（ADR 0037 决策 7 开头一段），用例里取一个纯发行版本
_CLI = "1.5.0"


# dev 环境里 midscene 恒走定位链第一级（env 覆写）——它没有已安装的 npm 包、也没有 PATH 上的 bin
# （ADR 0037 决策 3「contributor 代价点」）。build_engines 的 env 注入类断言要两个引擎项都是真 SubprocessEngine，
# 故这些用例统一用本 fixture 给 midscene 一个假 cmd（不 spawn，只查接线）。
@pytest.fixture
def midscene_env_cmd(monkeypatch):
    monkeypatch.setenv("GHERKAI_WORKER_MIDSCENE_CMD", "node /fake/midscene-worker.mjs")
    return "node /fake/midscene-worker.mjs"


# ---- worker 定位链（ADR 0037 决策 3）：四级顺序 + miss 语义 ----

def test_chain_level1_env_cmd_wins_with_optional_cwd(monkeypatch):
    """第一级 env 覆写最高优先（shlex 拆分）+ 可选配套 _CWD：contributor 指向 repo 内源码/自建 worker 走这里。"""
    monkeypatch.setenv("GHERKAI_WORKER_NOVAACT_CMD", "python -m my.worker --flag 'a b'")
    monkeypatch.setenv("GHERKAI_WORKER_NOVAACT_CWD", "/tmp/somewhere")
    # shlex：带引号的整体是一个 arg
    assert outcome(compose.resolve_worker_cmd, "novaact", version=None) == compose.WorkerCmd(
        cmd=["python", "-m", "my.worker", "--flag", "a b"], cwd="/tmp/somewhere", source="env GHERKAI_WORKER_NOVAACT_CMD")


def test_chain_level1_env_cmd_without_cwd_gives_none(monkeypatch):
    # _CWD 是**可选**配套：不给则 cwd 为 None，即继承调用者 CWD（worker 不再有专属 cwd）
    monkeypatch.setenv("GHERKAI_WORKER_MIDSCENE_CMD", "node worker.mjs")
    assert outcome(compose.resolve_worker_cmd, "midscene", version=None) == compose.WorkerCmd(
        cmd=["node", "worker.mjs"], cwd=None, source="env GHERKAI_WORKER_MIDSCENE_CMD")


def test_chain_level1_blank_env_falls_through(monkeypatch):
    # 空/纯空白的 env 值不算覆写（shlex 拆出空表）——否则 `export ...CMD=` 会把定位链整条掐死、只报 miss
    monkeypatch.setenv("GHERKAI_WORKER_NOVAACT_CMD", "   ")
    # 落到第二级
    assert outcome(compose.resolve_worker_cmd, "novaact", version=None) == compose.WorkerCmd(
        cmd=[sys.executable, "-m", "gherkai_worker_novaact"], cwd=None, source="同 venv 模块 gherkai_worker_novaact")


# 定位链没有定位到时的两种指引，照现文手写：GHERKAI_WORKER_NOVAACT_CMD 是 'unterminated（引号不配对）时修正或取消它的那一句（值按
# Python 的 repr 引出），四级全 miss 时安装的命令与显式指向的办法
_NOVAACT_OVERRIDE_UNPARSABLE = ("env GHERKAI_WORKER_NOVAACT_CMD 的值无法解析（引号没有配对，或末尾的反斜杠后面没有字符）：\"'unterminated\"——"
                                "修正它的写法，或 unset 它改用已安装的 worker")
_NOVAACT_NOT_FOUND = ("引擎 novaact 的 worker 运行时未找到。装法：uv tool install 'gherkai[local]'（worker 与 CLI 同一个 venv，离线可用）；"
                      "或用 env GHERKAI_WORKER_NOVAACT_CMD（+ 可选 GHERKAI_WORKER_NOVAACT_CWD）显式指向自建/仓库内 worker")
_MIDSCENE_NOT_FOUND = ("引擎 midscene 的 worker 运行时未找到。装法：npm i -g @gherkai/worker-midscene（需 Node ≥ 22）；"
                       "或用 env GHERKAI_WORKER_MIDSCENE_CMD（+ 可选 GHERKAI_WORKER_MIDSCENE_CWD）显式指向自建/仓库内 worker")


def test_chain_level1_unparsable_env_fails_loud(monkeypatch):
    """第一级 env 值 shlex 解析不了（'unterminated，引号不配对）→ **不静默落下一级**：这个 venv 里装着 novaact 的 worker，没有覆写时
    定位链落在第 2 级（同 venv 模块）；设了这个值之后抛的是覆写解析不了的那一种（确切类型 WorkerOverrideUnparsableError），整句点名该 env
    并引出它的值。两次结果都整份比对。

    悄悄换用别的 worker（或报「没装」）是最难查的错：使用方明确指了一个，就该指明这一个哪儿不对。
    """
    assert outcome(compose.resolve_worker_cmd, "novaact", version=None) == compose.WorkerCmd(
        cmd=[sys.executable, "-m", "gherkai_worker_novaact"], cwd=None, source="同 venv 模块 gherkai_worker_novaact")
    monkeypatch.setenv("GHERKAI_WORKER_NOVAACT_CMD", "'unterminated")
    assert outcome(compose.resolve_worker_cmd, "novaact", version=None) == Raised(compose.WorkerOverrideUnparsableError,
                                                                                  _NOVAACT_OVERRIDE_UNPARSABLE)


def test_chain_miss_kind_is_structured_not_in_the_hint_wording(monkeypatch):
    """没有定位到属于哪一种随结果以类交给调用方（ADR 0037 决策 3「miss 语义」条）：GHERKAI_WORKER_NOVAACT_CMD 是 'unterminated（引号不配对）
    时 novaact 是 WorkerOverrideUnparsableError，midscene 四级全 miss 是 WorkerNotFoundError 本身、不是那个子类；前者是后者的子类
    （run / plan / list-deterministic 的分叉照旧）。两次的确切类型与整句都比。`locate_engine` 与 `check_engine` 原样带出这个异常，一个
    子进程也不起（没有定位到即不问能力自述）。定位链第 2 至 4 级摆成没有命中，不靠执行环境里恰好没有装 worker。"""
    monkeypatch.setattr(compose, "_find_worker_spec", lambda mod: False)
    monkeypatch.setattr(compose.shutil, "which", lambda n: None)
    monkeypatch.setenv("GHERKAI_WORKER_NOVAACT_CMD", "'unterminated")
    assert issubclass(compose.WorkerOverrideUnparsableError, compose.WorkerNotFoundError)
    assert (outcome(compose.resolve_worker_cmd, "novaact", version=None), outcome(compose.resolve_worker_cmd, "midscene", version=None)) == (
        Raised(compose.WorkerOverrideUnparsableError, _NOVAACT_OVERRIDE_UNPARSABLE), Raised(compose.WorkerNotFoundError, _MIDSCENE_NOT_FOUND))
    with spawns() as spawned:
        # 没有定位到时带的异常按确切类型与整句比，其余各项整份比
        checks = [(dataclasses.replace(check, not_found=None), Raised.of(check.not_found), check.available, check.judged, check.reason)
                  for engine in ("midscene", "novaact")
                  for check in (compose.locate_engine(engine, cli_version=None),
                                compose.check_engine(engine, cli_version=None, steps_dir=None))]
    missed = {engine: compose.EngineCheck(engine=engine, worker=None, not_found=None, capabilities=None, failure=None)
              for engine in ("midscene", "novaact")}
    midscene = (missed["midscene"], Raised(compose.WorkerNotFoundError, _MIDSCENE_NOT_FOUND), False, True, None)
    novaact = (missed["novaact"], Raised(compose.WorkerOverrideUnparsableError, _NOVAACT_OVERRIDE_UNPARSABLE), False, True, None)
    assert (checks, spawned) == ([midscene, midscene, novaact, novaact], [])


@pytest.mark.parametrize("failure, reason", [
    (compose.WorkerProtocolMismatchError("novaact", worker_cmd=["w", "x"], reported_protocol_version=1, cli_protocol_version=2,
                                         cli_version="1.5.0"),
     "引擎 novaact 的 worker（w x）报出的 worker 协议版本是 1，本机 gherkai 1.5.0 是 2"),
    (compose.WorkerIncompatibleError("novaact", "引擎 novaact 的 worker 的能力自述不合 worker 协议版本 2 的约定：缺 targets（支持的测试目标）",
                                     reported_protocol_version=2),
     "引擎 novaact 的 worker 的能力自述不合 worker 协议版本 2 的约定：缺 targets（支持的测试目标）"),
    (compose.WorkerSelfDescribeError("novaact", 3, "boom\n", "能力自述"),
     "引擎 novaact 的能力自述失败（退出码 3）：boom\n（以 worker 自己的报错为准；若它只报了一句解析错误、没说原因，常见成因是 steps/ "
     "目录里的文件加载失败，或这个 worker 不认能力自述这个入口）"),
    (compose.WorkerUnavailableError("novaact", "引擎 novaact 的能力自述超时（60s）"), "引擎 novaact 的能力自述超时（60s）"),
    (ValueError("环境变量 NOVA_ACT_TIMEOUT_S 须是正整数秒"), "环境变量 NOVA_ACT_TIMEOUT_S 须是正整数秒"),
])
def test_check_engine_located_but_unavailable_gives_the_fact_without_why_the_command_stopped(monkeypatch, failure, reason):
    """定位到而问自述失败：结果不可用、带那一次失败（执行前预检按自己的写法转述它）与只陈述事实的原因（doctor 与 list-engines 写它）。
    原因不带停下的入口另说的「没有用它执行。」与固定话；停下的入口原样输出的整句仍带它们。"""
    monkeypatch.setenv("GHERKAI_WORKER_NOVAACT_CMD", "w x")
    monkeypatch.setattr(compose, "query_capabilities", lambda *a, **k: (_ for _ in ()).throw(failure))
    check = compose.check_engine("novaact", cli_version=None, steps_dir=None)
    # 带的是那一次失败本身；原因不带「没有用它执行。」与固定话
    assert (check, check.available, check.judged, check.reason) == (
        compose.EngineCheck(engine="novaact", worker=compose.WorkerCmd(cmd=["w", "x"], cwd=None, source="env GHERKAI_WORKER_NOVAACT_CMD"),
                            not_found=None, capabilities=None, failure=failure),
        False, True, reason)
    if isinstance(failure, compose.WorkerProtocolMismatchError):
        assert str(failure) == f"{reason}，没有用它执行。数据版本相同的两方才能一起使用。"
    elif isinstance(failure, compose.WorkerIncompatibleError):
        assert str(failure) == f"{reason}。没有用它执行。"


def test_check_engine_available_and_locate_only(monkeypatch, tmp_path):
    """可用：结果带判定它可用的那一次自述（带着给的 steps 目录问）；`locate_engine` 只定位，定位到时可用与否没有判断、不问自述。"""
    monkeypatch.setenv("GHERKAI_WORKER_MIDSCENE_CMD", "node w.mjs")
    asked: list = []
    caps = {"engine": "midscene"}
    monkeypatch.setattr(compose, "query_capabilities", lambda engine, *, cli_version, steps_dir: asked.append(steps_dir) or caps)
    worker = compose.WorkerCmd(cmd=["node", "w.mjs"], cwd=None, source="env GHERKAI_WORKER_MIDSCENE_CMD")
    check = compose.check_engine("midscene", cli_version=None, steps_dir=str(tmp_path))
    assert (check, check.available, check.judged, check.reason, asked) == (
        compose.EngineCheck(engine="midscene", worker=worker, not_found=None, capabilities={"engine": "midscene"}, failure=None),
        True, True, None, [str(tmp_path)])
    located = compose.locate_engine("midscene", cli_version=None)
    assert (located, located.available, located.judged, located.reason, asked) == (
        compose.EngineCheck(engine="midscene", worker=worker, not_found=None, capabilities=None, failure=None),
        False, False, None, [str(tmp_path)])


def test_chain_level2_same_venv_module_no_wrapper(monkeypatch):
    """第二级（仅 Python 引擎）：find_spec 命中 → `sys.executable -m <import 名>`、cwd=None。

    **无包装层**是硬要求：EVENTS_FD 经 pass_fds 只到被直接 spawn 的那个进程（ADR 0024 三通道）——
    故这一级恒是 `python -m`，不是任何脚本/wrapper。
    """
    assert outcome(compose.resolve_worker_cmd, "novaact", version=None) == compose.WorkerCmd(
        cmd=[sys.executable, "-m", "gherkai_worker_novaact"], cwd=None, source="同 venv 模块 gherkai_worker_novaact")


def test_chain_level3_path_executable(monkeypatch):
    # 第二级 miss（非 Python 引擎 / 包没装）→ 第三级 PATH 可执行 `gherkai-worker-<engine>`
    monkeypatch.setattr(compose.shutil, "which",
                        lambda n: "/usr/local/bin/gherkai-worker-midscene" if n == "gherkai-worker-midscene" else None)
    assert outcome(compose.resolve_worker_cmd, "midscene", version=None) == compose.WorkerCmd(
        cmd=["/usr/local/bin/gherkai-worker-midscene"], cwd=None, source="PATH 可执行 gherkai-worker-midscene")


def test_chain_level2_skipped_when_module_missing(monkeypatch):
    # Python 引擎的第二级只在 find_spec 命中时用（否则继续往下）——防「包没装也拼 -m」拼出必崩的 cmd
    monkeypatch.setattr(compose, "_find_worker_spec", lambda mod: False)
    monkeypatch.setattr(compose.shutil, "which",
                        lambda n: "/opt/bin/gherkai-worker-novaact" if n == "gherkai-worker-novaact" else None)
    assert outcome(compose.resolve_worker_cmd, "novaact", version=None) == compose.WorkerCmd(
        cmd=["/opt/bin/gherkai-worker-novaact"], cwd=None, source="PATH 可执行 gherkai-worker-novaact")


def test_chain_level4_uvx_only_on_pure_release(monkeypatch):
    """第四级兜底拉起只有 novaact/uvx：版本是纯发行版 + uvx 在 PATH → 按命令行工具的发行版本取同版本的 worker 包（取哪一份的缺省，
    不是兼容判断，ADR 0037 决策 7「发行版本作为取哪一份的缺省」）。
    midscene **没有第四级**——fd 预演实测 npx 把 EVENTS_FD 换成 npm 自己的 FIFO（写即 EBADF、事件全丢），
    即使 npx 在 PATH、版本纯净，也直接 miss 报安装指引（ADR 0037 决策 3「预演不过则降为报错 + 安装指引」）。"""
    monkeypatch.setattr(compose, "_find_worker_spec", lambda mod: False)
    monkeypatch.setattr(compose.shutil, "which", lambda n: f"/bin/{n}" if n in ("uvx", "npx") else None)
    assert (outcome(compose.resolve_worker_cmd, "novaact", version="1.4.0"),
            outcome(compose.resolve_worker_cmd, "midscene", version="1.4.0")) == (
        compose.WorkerCmd(cmd=["uvx", "gherkai-worker-novaact==1.4.0"], cwd=None, source="uvx 兜底拉起（版本 1.4.0）"),
        Raised(compose.WorkerNotFoundError, _MIDSCENE_NOT_FOUND))


@pytest.mark.parametrize("dev_version", ["1.4.0.post10.dev0+abc123.dirty", "1.4.0.dev1", "1.4.0.post3",
                                         "1.4.0+local.1"])
def test_chain_level4_skipped_on_non_release_version(monkeypatch, dev_version):
    """dev/post/本地段版本**不在 PyPI/npm 上**（ADR 0037 决策 2b 的派生形态）→ 第四级跳过、直接 miss 报安装指引。

    否则 contributor 在 dev 版下会拿到「uvx 解析不到这个版本」的难懂网络错误，而不是「worker 没装、这样装」。
    """
    monkeypatch.setattr(compose, "_find_worker_spec", lambda mod: False)
    # 只有 uvx 在 PATH（worker bin 不在）→ 前三级全 miss，第四级是否成立全看版本
    monkeypatch.setattr(compose.shutil, "which", lambda n: f"/bin/{n}" if n == "uvx" else None)
    assert outcome(compose.resolve_worker_cmd, "novaact", version=dev_version) == Raised(compose.WorkerNotFoundError, _NOVAACT_NOT_FOUND)


def test_chain_level4_skipped_when_cli_version_unknown(monkeypatch):
    """命令行工具的发行版本取不到（调用点传 None，如从源码直接运行）按非纯发行版本处理：uvx 在 PATH 也跳过第四级、报安装指引；
    第四级不另取 runtime 包的版本（ADR 0037 决策 7 开头一段：由调用点传入，不缺省成 runtime 包的版本）。

    开发环境里各包的版本都不是纯发行版本，另取了也照样跳过第四级；所以这里让包元数据对任何包都给出纯发行版本（替换在
    `Distribution.from_name` 这一层，`importlib.metadata.version` 与它的别名都经过这里），定位链若另取了哪个包的版本，第四级就会命中。"""
    import importlib.metadata

    class _PureRelease:
        version = "1.5.0"

    monkeypatch.setattr(importlib.metadata.Distribution, "from_name", classmethod(lambda cls, name: _PureRelease()))
    assert importlib.metadata.version("gherkai-runtime") == "1.5.0"  # 替换确实生效
    monkeypatch.setattr(compose, "_find_worker_spec", lambda mod: False)
    monkeypatch.setattr(compose.shutil, "which", lambda n: f"/bin/{n}" if n == "uvx" else None)
    assert outcome(compose.resolve_worker_cmd, "novaact", version=None) == Raised(compose.WorkerNotFoundError, _NOVAACT_NOT_FOUND)


def test_cli_version_reaches_level4_from_every_entry(monkeypatch):
    """组合根的四个拉起入口都把调用点给的命令行工具发行版本交给定位链第四级：装配引擎（build_engines）、能力自述、停止宽限下限
    的查询（缓存没命中、要真去问时）与匹配查询。"""
    import subprocess

    monkeypatch.setattr(compose, "_find_worker_spec", lambda mod: False)
    monkeypatch.setattr(compose.shutil, "which", lambda n: f"/bin/{n}" if n == "uvx" else None)
    uvx = ["uvx", "gherkai-worker-novaact==1.5.2"]
    assert _assembled(compose.build_engines(cli_version="1.5.2", run_id=_RUN_ID)) == {
        "novaact": ("SubprocessEngine", uvx, None, ({"RUN_ID": _RUN_ID, "NOVA_ACT_TIMEOUT_S": "120"}, []), None),
        "midscene": ("_UnavailableEngine", Raised(compose.WorkerNotFoundError, _MIDSCENE_NOT_FOUND))}
    runs = _WorkerRuns(lambda cmd: _fake_caps_proc(_caps_json() if "--capabilities" in cmd else b"[null]"))
    monkeypatch.setattr(subprocess, "run", runs)
    asked = compose.query_capabilities("novaact", cli_version="1.5.2")
    compose._CAPABILITIES_CACHE.clear()  # 停止宽限下限的查询先找缓存：清掉之后它才真去问
    assert (asked, compose.engine_min_grace("novaact", cli_version="1.5.2"),
            compose.match_deterministic("novaact", [{"keyword": None, "text": "x"}], cli_version="1.5.2"), runs.calls) == (
        _VALID_SELF_DESCRIPTION, 150, [None],
        [(uvx + ["--capabilities"], _asked(({"NOVA_ACT_TIMEOUT_S": "120"}, []))),
         (uvx + ["--capabilities"], _asked(({"NOVA_ACT_TIMEOUT_S": "120"}, []))),
         (uvx + ["--match-steps"], _asked(({}, []), input=b'[{"keyword": null, "text": "x"}]', stdin=None))])


def test_chain_level4_skipped_when_launcher_absent(monkeypatch):
    # 第二条件：uvx 不在 PATH → 跳过第四级、报安装指引
    monkeypatch.setattr(compose, "_find_worker_spec", lambda mod: False)
    monkeypatch.setattr(compose.shutil, "which", lambda n: None)
    assert outcome(compose.resolve_worker_cmd, "novaact", version="1.4.0") == Raised(compose.WorkerNotFoundError, _NOVAACT_NOT_FOUND)


def test_chain_all_miss_raises_with_install_hint(monkeypatch):
    """四级全 miss → WorkerNotFoundError 带引擎名 + 该引擎的安装指引 + env 覆写指引（退出码交调用点）。"""
    monkeypatch.setattr(compose.shutil, "which", lambda n: None)
    got = outcome(compose.resolve_worker_cmd, "midscene", version=None)
    assert (got, got.error.engine) == (Raised(compose.WorkerNotFoundError, _MIDSCENE_NOT_FOUND), "midscene")
    assert issubclass(compose.WorkerNotFoundError, RuntimeError)  # 既有「worker 起不来→RuntimeError」的调用点语义自动涵盖它


def test_chain_novaact_miss_hint_is_python_side(monkeypatch):
    # 安装指引按引擎分（两种语言两个地盘）：novaact 指 uv tool install 'gherkai[local]'，整句比对
    monkeypatch.setattr(compose, "_find_worker_spec", lambda mod: False)
    monkeypatch.setattr(compose.shutil, "which", lambda n: None)
    assert outcome(compose.resolve_worker_cmd, "novaact", version=None) == Raised(compose.WorkerNotFoundError, _NOVAACT_NOT_FOUND)


def test_resolve_worker_cmd_unknown_engine():
    assert outcome(compose.resolve_worker_cmd, "nope", version=None) == Raised(ValueError, "未知引擎：'nope'（可用：['midscene', 'novaact']）")


def test_pure_release_predicate():
    # 第四级门槛的判据（PEP 440）：纯发行版才可能在 PyPI/npm 上
    versions = ["1.4.0", "1.4.0rc1", "1.4.0.dev1", "1.3.0.post10.dev0+f2efc49.dirty", "1.4.0+dirty", "not-a-version"]
    assert typed([compose.is_pure_release(v) for v in versions]) == [True, True, False, False, False, False]


# ---- build_engines：cmd/cwd 走定位链 + env 注入 ----

# build_engines 的 run_id 是必给参数（本机 worker 缺 RUN_ID 会在建会话前退出）；不针对 run_id 的用例统一传这个值
_RUN_ID = "20261030T000000Z-abc123"


def _env_change(env: dict[str, str] | None) -> tuple[dict[str, str], list[str]] | None:
    """交给 worker 的一份环境相对本进程环境的整份差量：(新加或值不同的键与它的值, 去掉的键按名排序)；env 为 None（继承本进程环境）
    时给 None。其余的键原样继承，所以期望只写这份差量：它不随宿主环境变，比对失败时也只显示差量，不把宿主的整份环境打进日志。
    宿主没有的键一律算新加，值不是字符串（例如 None）的也照样列出。"""
    if env is None:
        return None
    return ({k: v for k, v in env.items() if k not in os.environ or os.environ[k] != v},
            sorted(set(os.environ) - set(env)))


def _assembled(engines: dict) -> dict:
    """build_engines 给出的各引擎项的整份装配。拉起 worker 的引擎项是 (类型名, 拉起命令, 工作目录, 交给 worker 的环境相对本进程环境的
    差量, worker 输出的落点)；包了事件记录的是 (类型名, 记到的事件库, 里面那一项)；一用即抛的占位项是 (类型名, 用它时抛出的异常)。"""
    def leg(engine):
        name = type(engine).__name__
        if name == "_UnavailableEngine":
            return (name, outcome(engine.run_scope, object()))
        if name == "EventRecordingEngine":
            return (name, engine._event_log, leg(engine._inner))
        return (name, engine._cmd, engine._cwd, _env_change(engine._env), engine._log_sink)

    return {name: leg(engine) for name, engine in engines.items()}


# dev 环境里 novaact 命中定位链第二级（同 venv 模块）；midscene 取 midscene_env_cmd 给的覆写
_NOVA_DEV_CMD = [sys.executable, "-m", "gherkai_worker_novaact"]
_MIDSCENE_FAKE_CMD = ["node", "/fake/midscene-worker.mjs"]


def test_build_engines_has_both_legs(midscene_env_cmd):
    # cmd 来自定位链（不实际起进程，只查接线）：novaact 在 dev 命中第二级、midscene 命中 env 覆写
    assert _assembled(compose.build_engines(cli_version=None, run_id=_RUN_ID)) == {
        "novaact": ("SubprocessEngine", _NOVA_DEV_CMD, None, ({"RUN_ID": _RUN_ID, "NOVA_ACT_TIMEOUT_S": "120"}, []), None),
        "midscene": ("SubprocessEngine", _MIDSCENE_FAKE_CMD, None, ({"RUN_ID": _RUN_ID}, []), None)}


def test_build_engines_miss_leg_does_not_break_the_other(monkeypatch):
    """某引擎定位链 miss **不影响**另一个引擎项（ADR 0037 决策 3）：dev 下 midscene 未装是常态，
    novaact-only 的 run 必须照常运行；miss 的那个引擎项一用即抛 WorkerNotFoundError（带安装指引），
    **不是** resolver 的「未知引擎」（那会把「没装」误导成「拼错名」）。"""
    monkeypatch.setattr(compose.shutil, "which", lambda n: None)
    # 引擎名恒在册
    assert _assembled(compose.build_engines(cli_version=None, run_id=_RUN_ID)) == {
        "novaact": ("SubprocessEngine", _NOVA_DEV_CMD, None, ({"RUN_ID": _RUN_ID, "NOVA_ACT_TIMEOUT_S": "120"}, []), None),
        "midscene": ("_UnavailableEngine", Raised(compose.WorkerNotFoundError, _MIDSCENE_NOT_FOUND))}


def test_build_engines_wraps_subprocess_legs_with_event_recorder_when_event_log_given(tmp_path: Path, monkeypatch, midscene_env_cmd):
    """event_log（ADR 0042 决策七）：两个真引擎项都包成 EventRecordingEngine（Engine port 形状不变、cmd 等成员转发）；定位 miss 的占位
    项不包，安装指引照常在 run_scope 时抛出；不传 event_log 时不包。"""
    from gherkai_core.adapters.event_log import SqliteEventLog
    log = SqliteEventLog(tmp_path / "events.db")
    nova = ("SubprocessEngine", _NOVA_DEV_CMD, None, ({"RUN_ID": _RUN_ID, "NOVA_ACT_TIMEOUT_S": "120"}, []), None)
    midscene = ("SubprocessEngine", _MIDSCENE_FAKE_CMD, None, ({"RUN_ID": _RUN_ID}, []), None)
    assert (_assembled(compose.build_engines(cli_version=None, run_id=_RUN_ID, event_log=log)),
            _assembled(compose.build_engines(cli_version=None, run_id=_RUN_ID))) == (
        {"novaact": ("EventRecordingEngine", log, nova), "midscene": ("EventRecordingEngine", log, midscene)},
        {"novaact": nova, "midscene": midscene})
    monkeypatch.delenv("GHERKAI_WORKER_MIDSCENE_CMD")
    monkeypatch.setattr(compose.shutil, "which", lambda n: None)
    assert _assembled(compose.build_engines(cli_version=None, run_id=_RUN_ID, event_log=log)) == {
        "novaact": ("EventRecordingEngine", log, nova),
        "midscene": ("_UnavailableEngine", Raised(compose.WorkerNotFoundError, _MIDSCENE_NOT_FOUND))}


def test_events_db_path_and_local_event_log(tmp_path: Path):
    """事件库路径单点 <report_dir>/<run_id>/events.db；库文件不在时 build_local_event_log 给 None，也不建 run 目录；在时给只读的读方
    （`SqliteEventReader`，explain 补取用），不是建表的写方。"""
    from gherkai_core.adapters.event_log import SqliteEventLog, SqliteEventReader
    assert compose.events_db_path(tmp_path, "r1") == tmp_path / "r1" / "events.db"
    assert (compose.build_local_event_log(tmp_path, "r1"), tree(tmp_path)) == (None, {".": Dir()})
    (tmp_path / "r1").mkdir()
    SqliteEventLog(tmp_path / "r1" / "events.db")
    assert type(compose.build_local_event_log(tmp_path, "r1")) is SqliteEventReader


class _QueryRecorder:
    """低层 DynamoDB client 的替身：记下每次查询的表名与分区键（原始形态），返回空页。"""

    def __init__(self) -> None:
        self.queried: list[tuple[str, str]] = []

    def query(self, **kw):
        self.queried.append((kw["TableName"], kw["ExpressionAttributeValues"][":pk"]["S"]))
        return {"Items": []}


def test_build_cloud_event_log_uses_the_injected_low_level_client(monkeypatch):
    """云端事件流读取按 run 与 scope 列表装配 DdbEventLog：注入的是低层 DynamoDB client 加表名（读端取查询返回的原始形态），给了
    句柄就不经建句柄的钩子。"""
    from gherkai_core.adapters.event_log import DdbEventLog

    def _boom(**kw):
        raise AssertionError("句柄已注入，不该再建 client")

    monkeypatch.setattr(compose, "_make_ddb_client", _boom)
    client = _QueryRecorder()
    log = compose.build_cloud_event_log(events_table="t-events", run_id="r1", scope_ids=["a", "b"], ddb_client=client)
    assert (type(log), log.records(), client.queried) == (DdbEventLog, [], [("t-events", "r1#a"), ("t-events", "r1#b")])


def test_build_cloud_event_log_builds_a_low_level_client_for_the_given_region_and_profile(monkeypatch):
    """不注入句柄时经 `_make_ddb_client` 钩子按 region 与 profile 建低层 client，不经 runs 表用的 Table 资源钩子。"""
    client = _QueryRecorder()
    made: list[dict] = []
    monkeypatch.setattr(compose, "_make_ddb_client", lambda **kw: made.append(kw) or client)
    monkeypatch.setattr(compose, "_make_ddb_table", lambda *a, **kw: pytest.fail("events 表不用 Table 资源"))
    log = compose.build_cloud_event_log(events_table="t-events", run_id="r1", scope_ids=["a"], region="eu-west-1", profile="p")
    assert (log.records(), made, client.queried) == ([], [{"region": "eu-west-1", "profile": "p"}], [("t-events", "r1#a")])


def test_build_cloud_event_log_reads_back_an_event_through_the_default_client(monkeypatch):
    """不注入句柄、不替换建 client 的钩子：经默认装配从 moto 的 events 表读回 worker 按原始形态写下的一条事件。守的是读端拿到独立的
    低层 client：换成 Table 资源自带的 client 时，它把原始形态的分区键再编组一层，查回零条，云端 explain 会把已有的事件显示成没有读到
    （ADR 0024「条目形态」条）。"""
    import boto3
    from moto import mock_aws

    from gherkai_core.adapters.event_log.ddb import EVENTS_TTL_S
    from gherkai_core.adapters.fargate_engine import events_pk
    from gherkai_core.model import ScopeStarted
    from gherkai_core.project import EventRecord

    for k, v in (("AWS_ACCESS_KEY_ID", "testing"), ("AWS_SECRET_ACCESS_KEY", "testing"), ("AWS_DEFAULT_REGION", "us-east-1")):
        monkeypatch.setenv(k, v)
    with mock_aws():
        writer = boto3.client("dynamodb", region_name="us-east-1")
        writer.create_table(
            TableName="t-events", BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "seq", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}, {"AttributeName": "seq", "AttributeType": "N"}])
        writer.put_item(TableName="t-events", Item={
            "pk": {"S": events_pk("r1", "a")}, "seq": {"N": "1"}, "expires_at": {"N": str(1000 + EVENTS_TTL_S)},
            "body": {"S": '{"type":"scope_started","scopeId":"a","sessionId":"s"}'}})
        log = compose.build_cloud_event_log(events_table="t-events", run_id="r1", scope_ids=["a"], region="us-east-1")
        assert typed(log.records()) == [EventRecord(
            scope_id="a", kind="event", seq=1, event=ScopeStarted(scope_id="a", session_id="s", type="scope_started"), emit_ts=1000.0,
            exited=None, reason=None)]


def test_build_engines_injects_extra_http_headers_env(monkeypatch, midscene_env_cmd):
    """extra_http_headers（ADR 0035 决策 4）→ 两 worker env 注 GHERKAI_EXTRA_HTTP_HEADERS（JSON）；
    不传则**不注入、且清掉宿主继承的同名值**（该键由组合根拥有，见 compose._COMPOSE_OWNED_WORKER_ENV）。"""
    headers = '{"ngrok-skip-browser-warning": "1"}'
    assert _assembled(compose.build_engines(cli_version=None, run_id=_RUN_ID,
                                            extra_http_headers={"ngrok-skip-browser-warning": "1"})) == {
        "novaact": ("SubprocessEngine", _NOVA_DEV_CMD, None,
                    ({"RUN_ID": _RUN_ID, "GHERKAI_EXTRA_HTTP_HEADERS": headers, "NOVA_ACT_TIMEOUT_S": "120"}, []), None),
        "midscene": ("SubprocessEngine", _MIDSCENE_FAKE_CMD, None, ({"RUN_ID": _RUN_ID, "GHERKAI_EXTRA_HTTP_HEADERS": headers}, []), None)}
    # 宿主 shell 里有同名值时不传 headers：两个引擎项都建 env，该键已被清掉
    monkeypatch.setenv("GHERKAI_EXTRA_HTTP_HEADERS", '{"leaked": "1"}')
    assert _assembled(compose.build_engines(cli_version=None, run_id=_RUN_ID)) == {
        "novaact": ("SubprocessEngine", _NOVA_DEV_CMD, None,
                    ({"RUN_ID": _RUN_ID, "NOVA_ACT_TIMEOUT_S": "120"}, ["GHERKAI_EXTRA_HTTP_HEADERS"]), None),
        "midscene": ("SubprocessEngine", _MIDSCENE_FAKE_CMD, None, ({"RUN_ID": _RUN_ID}, ["GHERKAI_EXTRA_HTTP_HEADERS"]), None)}


def test_build_engines_injects_steps_dir_env_both_legs(tmp_path: Path, monkeypatch, midscene_env_cmd):
    """steps_dir（ADR 0037 决策 4）→ **两个** worker 都注 GHERKAI_STEPS_DIR（两引擎扫同一目录、各取自己的
    扩展名）；不传则不注入、且清掉宿主继承的同名值（worker 只剩内建脚手架）。约定逻辑不进 worker。"""
    assert _assembled(compose.build_engines(cli_version=None, run_id=_RUN_ID, steps_dir=tmp_path / "steps")) == {
        "novaact": ("SubprocessEngine", _NOVA_DEV_CMD, None,
                    ({"RUN_ID": _RUN_ID, "GHERKAI_STEPS_DIR": f"{tmp_path}/steps", "NOVA_ACT_TIMEOUT_S": "120"}, []), None),
        "midscene": ("SubprocessEngine", _MIDSCENE_FAKE_CMD, None, ({"RUN_ID": _RUN_ID, "GHERKAI_STEPS_DIR": f"{tmp_path}/steps"}, []), None)}
    # 同上：宿主 env 有值时两个引擎项都建 env，该键已被清掉
    monkeypatch.setenv("GHERKAI_STEPS_DIR", "/host/steps")
    assert _assembled(compose.build_engines(cli_version=None, run_id=_RUN_ID)) == {
        "novaact": ("SubprocessEngine", _NOVA_DEV_CMD, None, ({"RUN_ID": _RUN_ID, "NOVA_ACT_TIMEOUT_S": "120"}, ["GHERKAI_STEPS_DIR"]), None),
        "midscene": ("SubprocessEngine", _MIDSCENE_FAKE_CMD, None, ({"RUN_ID": _RUN_ID}, ["GHERKAI_STEPS_DIR"]), None)}


def test_build_engines_scrubs_inherited_owned_env(monkeypatch, midscene_env_cmd):
    """组合根拥有的 worker env 先清后注（ADR 0037 决策 4/3 + ADR 0035 决策 4 + ADR 0051 决策 13 + ADR 0024「run_id + scope_id
    注入 worker」条）：入参说没有的四个键，宿主 shell 里的同名值**不得**越过组合根直达 worker；必给的 `RUN_ID` 只取入参的值。

    真实触发形态：提交时既无 `--steps-dir`、也无 `./steps`，于是 definition 里 steps_dir 为 None，而起 worker 的进程继承的环境里
    导出了 GHERKAI_STEPS_DIR——只做加法的注入会让 worker 加载那个目录，本 run 用到的确定性 step 集与 definition 不符、判定不可复现。
    """
    # 宿主值全部预置，下面的整份比对才覆盖整族
    assert compose._COMPOSE_OWNED_WORKER_ENV == (
        "GHERKAI_STEPS_DIR", "GHERKAI_NO_ARTIFACTS", "GHERKAI_EXTRA_HTTP_HEADERS", "GHERKAI_SESSION_WARMUP_URL", "RUN_ID")
    monkeypatch.setenv("GHERKAI_STEPS_DIR", "/host/steps")
    monkeypatch.setenv("GHERKAI_NO_ARTIFACTS", "1")
    monkeypatch.setenv("GHERKAI_EXTRA_HTTP_HEADERS", '{"leaked": "1"}')
    monkeypatch.setenv("GHERKAI_SESSION_WARMUP_URL", "https://leaked/")
    monkeypatch.setenv("RUN_ID", "host-run")
    engines = compose.build_engines(cli_version=None, run_id=_RUN_ID)  # 只给必给的 run id，其余都不传（即 definition 里都没有）
    # 只清组合根拥有的键，其余（PATH、AWS 凭证等）照常继承；宿主的 host-run 被入参覆盖；Nova 另带一次 act 的超时（缺省 120 秒）
    cleared = ["GHERKAI_EXTRA_HTTP_HEADERS", "GHERKAI_NO_ARTIFACTS", "GHERKAI_SESSION_WARMUP_URL", "GHERKAI_STEPS_DIR"]
    assert _assembled(engines) == {
        "novaact": ("SubprocessEngine", _NOVA_DEV_CMD, None, ({"RUN_ID": _RUN_ID, "NOVA_ACT_TIMEOUT_S": "120"}, cleared), None),
        "midscene": ("SubprocessEngine", _MIDSCENE_FAKE_CMD, None, ({"RUN_ID": _RUN_ID}, cleared), None)}


def test_resolver_known_and_unknown(midscene_env_cmd):
    engines = compose.build_engines(cli_version=None, run_id=_RUN_ID)
    resolver = compose.make_resolver(engines)
    assert resolver("novaact") is engines["novaact"]
    assert outcome(resolver, "nope") == Raised(ValueError, "未知引擎 'nope'（支持 midscene/novaact）")


def test_load_feature_uri_is_given_path_normalized(tmp_path: Path, monkeypatch):
    """uri 即使用方给出的路径规范化后原样（ADR 0037 决策 3）：相对给相对（`./` 折掉、`..` 保留），不相对任何根。"""
    feat = tmp_path / "features" / "demo.feature"
    feat.parent.mkdir(parents=True)
    feat.write_text("Feature: x\n  Scenario: y\n    When \"做点啥\"\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    text = "Feature: x\n  Scenario: y\n    When \"做点啥\"\n"
    assert typed(compose.load_feature(Path("./features/demo.feature"))) == FeatureSource(uri="features/demo.feature", text=text)
    monkeypatch.chdir(tmp_path / "features")
    assert typed(compose.load_feature(Path("../features/demo.feature"))) == FeatureSource(uri="../features/demo.feature", text=text)


def test_load_feature_absolute_path_stays_absolute(tmp_path: Path):
    # 绝对路径给绝对路径（不做 relative_to 任何根、不 resolve 符号链接）
    outside = tmp_path / "other.feature"
    outside.write_text("Feature: z\n", encoding="utf-8")
    assert typed(compose.load_feature(outside)) == FeatureSource(uri=f"{tmp_path}/other.feature", text="Feature: z\n")


def test_no_repo_root_consumer_remains():
    """`repo_root()` 已整体退役（ADR 0037 决策 3）：分发后没有 repo，任何靠仓库结构的隐式行为都是漂移面。

    结构性护栏——名字回来（连同「从本文件上溯几层」的推导）就是回归，且这种回归在单测里天然隐形
    （dev 树下上溯恰好成立、wheel 安装的使用方那里才失败）。
    """
    assert not hasattr(compose, "repo_root")
    src = Path(compose.__file__).read_text(encoding="utf-8")
    assert "parents[2]" not in src, "compose 又出现了上溯仓库根的推导"


def test_build_engines_injects_artifact_dirs_symmetrically(tmp_path: Path, midscene_env_cmd):
    # 两引擎对称：产物落点经环境变量注入各自 worker 的 env（ADR 0027 产物归位）。
    nova_dir = tmp_path / "r1" / "nova-trajectories"
    mid_dir = tmp_path / "r1" / "midscene-run"
    engines = compose.build_engines(cli_version=None, run_id=_RUN_ID, nova_logs_dir=nova_dir, midscene_run_dir=mid_dir)
    # 完整继承 os.environ（叠加而非替换，差量里没有去掉的键）——否则 worker 丢 AWS 凭证等
    assert _assembled(engines) == {
        "novaact": ("SubprocessEngine", _NOVA_DEV_CMD, None, (
            {"NOVA_LOGS_DIR": f"{tmp_path}/r1/nova-trajectories", "RUN_ID": _RUN_ID, "NOVA_ACT_TIMEOUT_S": "120"}, []), None),
        "midscene": ("SubprocessEngine", _MIDSCENE_FAKE_CMD, None, (
            {"MIDSCENE_RUN_DIR": f"{tmp_path}/r1/midscene-run", "RUN_ID": _RUN_ID}, []), None)}


def test_build_engines_no_dirs_injects_no_artifact_dir_env(monkeypatch, midscene_env_cmd):
    # 不传落点：两个引擎都不注落点 env（回落 SDK 默认），但 env 照常新建——必给的 RUN_ID 恒要注入，
    # 其余继承 os.environ（PATH/AWS 凭证等），不是整份替换
    monkeypatch.delenv("NOVA_LOGS_DIR", raising=False)
    monkeypatch.delenv("MIDSCENE_RUN_DIR", raising=False)
    assert _assembled(compose.build_engines(cli_version=None, run_id=_RUN_ID)) == {
        "novaact": ("SubprocessEngine", _NOVA_DEV_CMD, None, ({"RUN_ID": _RUN_ID, "NOVA_ACT_TIMEOUT_S": "120"}, []), None),
        "midscene": ("SubprocessEngine", _MIDSCENE_FAKE_CMD, None, ({"RUN_ID": _RUN_ID}, []), None)}


def test_build_engines_nova_always_has_act_timeout(midscene_env_cmd):
    # Nova env **恒非 None**：即便无产物落点，组合根也要注入 NOVA_ACT_TIMEOUT_S（双端同源，ADR 0024 grace 硬约束）——
    # worker 读它作 act timeout、自报的 grace 下限也按同一个注入值算，消除两处独立 120 的漂移。
    # 没有设环境变量时取缺省值 120
    assert _assembled(compose.build_engines(cli_version=None, run_id=_RUN_ID)) == {
        "novaact": ("SubprocessEngine", _NOVA_DEV_CMD, None, ({"RUN_ID": _RUN_ID, "NOVA_ACT_TIMEOUT_S": "120"}, []), None),
        "midscene": ("SubprocessEngine", _MIDSCENE_FAKE_CMD, None, ({"RUN_ID": _RUN_ID}, []), None)}


def test_build_engines_never_injects_artifact_s3_env(tmp_path: Path, midscene_env_cmd):
    # 本机后端**恒不注入** S3 上传落点（worker 据「有没有这组 env」决定上传，无 → 报 file://，ADR 0029）：
    # 上传落点只由云端后端的 build_fargate_engines 注入，预演由 e2e_harness 自拼 env（ADR 0016 决策 B）。
    nova_dir = tmp_path / "rid" / "nova-trajectories"
    mid_dir = tmp_path / "rid" / "midscene-run"
    engines = compose.build_engines(cli_version=None, run_id=_RUN_ID, nova_logs_dir=nova_dir, midscene_run_dir=mid_dir)
    # 差量里只有本机落点、RUN_ID 与 Nova 的超时，没有 ARTIFACT_S3_BUCKET / ARTIFACT_S3_PREFIX
    assert _assembled(engines) == {
        "novaact": ("SubprocessEngine", _NOVA_DEV_CMD, None, (
            {"NOVA_LOGS_DIR": f"{tmp_path}/rid/nova-trajectories", "RUN_ID": _RUN_ID, "NOVA_ACT_TIMEOUT_S": "120"}, []), None),
        "midscene": ("SubprocessEngine", _MIDSCENE_FAKE_CMD, None, (
            {"MIDSCENE_RUN_DIR": f"{tmp_path}/rid/midscene-run", "RUN_ID": _RUN_ID}, []), None)}


def test_build_engines_region_profile_override_env(tmp_path: Path, monkeypatch, midscene_env_cmd):
    # ADR 0016 决策 C：--region/--profile 解析值**覆盖**继承的 AWS_REGION/AWS_PROFILE（参数 > env），使二者真贯通到
    # worker（EventSink/JobSource/ArtifactUploader/Nova Workflow 建 client 都读它们），与 core store 同源、消除分叉。
    monkeypatch.setenv("AWS_REGION", "us-east-1")   # shell 里是 east
    monkeypatch.setenv("AWS_PROFILE", "shell-prof")  # shell 里是另一个 profile
    nova_dir = tmp_path / "rid" / "nova-trajectories"
    mid_dir = tmp_path / "rid" / "midscene-run"
    engines = compose.build_engines(
        cli_version=None, run_id=_RUN_ID, nova_logs_dir=nova_dir, midscene_run_dir=mid_dir,
        region="us-west-2", profile="cli-prof",  # --region west / --profile cli-prof
    )
    # 参数覆盖 env，非继承的 east 与 shell-prof
    assert _assembled(engines) == {
        "novaact": ("SubprocessEngine", _NOVA_DEV_CMD, None, (
            {"NOVA_LOGS_DIR": f"{tmp_path}/rid/nova-trajectories", "RUN_ID": _RUN_ID, "AWS_REGION": "us-west-2",
             "AWS_PROFILE": "cli-prof", "NOVA_ACT_TIMEOUT_S": "120"}, []), None),
        "midscene": ("SubprocessEngine", _MIDSCENE_FAKE_CMD, None, (
            {"MIDSCENE_RUN_DIR": f"{tmp_path}/rid/midscene-run", "RUN_ID": _RUN_ID, "AWS_REGION": "us-west-2",
             "AWS_PROFILE": "cli-prof"}, []), None)}


def test_build_engines_region_profile_none_preserve_inherited(tmp_path: Path, monkeypatch, midscene_env_cmd):
    # region/profile=None（未给参数、__main__ 解析出 None）：不干预，保留继承的 env（若 shell 有）——
    # 组合根不硬写、留 env/boto 默认链/profile config 兜底（现有宽容）。
    monkeypatch.setenv("AWS_REGION", "eu-central-1")
    monkeypatch.setenv("AWS_PROFILE", "inherited-prof")
    nova_dir = tmp_path / "rid" / "nova-trajectories"
    engines = compose.build_engines(cli_version=None, run_id=_RUN_ID, nova_logs_dir=nova_dir, region=None, profile=None)
    # 原样继承、未被抹掉：差量里没有 AWS_REGION 与 AWS_PROFILE
    assert _assembled(engines) == {
        "novaact": ("SubprocessEngine", _NOVA_DEV_CMD, None, (
            {"NOVA_LOGS_DIR": f"{tmp_path}/rid/nova-trajectories", "RUN_ID": _RUN_ID, "NOVA_ACT_TIMEOUT_S": "120"}, []), None),
        "midscene": ("SubprocessEngine", _MIDSCENE_FAKE_CMD, None, ({"RUN_ID": _RUN_ID}, []), None)}


def test_build_engines_region_profile_injected_without_artifact_dirs_both_legs(monkeypatch, midscene_env_cmd):
    # 不给产物落点时 region/profile 同样注入**两个引擎**：Nova Workflow 的 nova-act client 读 AWS_REGION 与凭证；
    # Midscene worker 经 fromNodeProviderChain 消费 profile 做 AgentCore/Bedrock 鉴权（真消费、非无害，ADR 0016 决策 C），
    # 少注一边，该引擎就拿不到 --profile 覆盖。
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    engines = compose.build_engines(cli_version=None, run_id=_RUN_ID, region="ap-southeast-1", profile="cli-prof")  # 无 dirs
    # 参数覆盖继承的 east
    assert _assembled(engines) == {
        "novaact": ("SubprocessEngine", _NOVA_DEV_CMD, None, (
            {"RUN_ID": _RUN_ID, "AWS_REGION": "ap-southeast-1", "AWS_PROFILE": "cli-prof", "NOVA_ACT_TIMEOUT_S": "120"}, []), None),
        "midscene": ("SubprocessEngine", _MIDSCENE_FAKE_CMD, None, (
            {"RUN_ID": _RUN_ID, "AWS_REGION": "ap-southeast-1", "AWS_PROFILE": "cli-prof"}, []), None)}


def test_build_engines_region_profile_none_writes_no_aws_keys_both_legs(monkeypatch, midscene_env_cmd):
    # 对称边界：region/profile 均 None 时两个引擎都不写 AWS_REGION/AWS_PROFILE（宿主也没有时 env 里就没有，
    # 留 boto 默认链与 profile config 兜底）；env 本身照常新建，带必给的 RUN_ID，Nova 另带 NOVA_ACT_TIMEOUT_S。
    monkeypatch.delenv("AWS_REGION", raising=False)
    engines = compose.build_engines(cli_version=None, run_id=_RUN_ID, region=None, profile=None)
    # 宿主没有这几个键：差量里也没有，env 里就没有
    assert _assembled(engines) == {
        "novaact": ("SubprocessEngine", _NOVA_DEV_CMD, None, ({"RUN_ID": _RUN_ID, "NOVA_ACT_TIMEOUT_S": "120"}, []), None),
        "midscene": ("SubprocessEngine", _MIDSCENE_FAKE_CMD, None, ({"RUN_ID": _RUN_ID}, []), None)}


# ---- resolve_region：region 落实成具体字符串（ADR 0016 决策 C，修 AgentCore profile-only 崩）----
def test_resolve_region_explicit_wins(monkeypatch):
    # --region 显式最高优先，不碰 env/profile
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-2")
    assert compose.resolve_region("us-west-2", "some-prof") == "us-west-2"


def test_resolve_region_env_chain(monkeypatch):
    # 无 --region：AWS_REGION > AWS_DEFAULT_REGION
    monkeypatch.delenv("AWS_REGION", raising=False)
    monkeypatch.setenv("AWS_DEFAULT_REGION", "ap-south-1")
    assert compose.resolve_region(None, None) == "ap-south-1"
    monkeypatch.setenv("AWS_REGION", "eu-west-1")
    assert compose.resolve_region(None, None) == "eu-west-1"  # AWS_REGION 优先于 DEFAULT


def test_resolve_region_falls_back_to_profile_config(monkeypatch):
    # 关键（profile-only region 落实）：--region/env 全 miss → 回落 boto3.Session(profile).region_name 读 profile config 的 region。
    # 不落实则只配了 profile 的使用方下 worker AgentCore validate_region(None) → InvalidRegionError 崩。
    monkeypatch.delenv("AWS_REGION", raising=False)
    captured = {}

    class _FakeSession:
        def __init__(self, profile_name=None):
            captured["profile"] = profile_name
            self.region_name = "eu-west-2"  # 模拟 profile config 里 region=eu-west-2

    import boto3
    monkeypatch.setattr(boto3.session, "Session", _FakeSession)
    # 确实按解析出的 profile 读 config
    assert (compose.resolve_region(None, "myprofile"), captured) == ("eu-west-2", {"profile": "myprofile"})


def test_resolve_region_none_when_all_miss(monkeypatch):
    # 全 miss（无 --region/env、profile config 也无 region）→ 返回 None，即 fail-loud（worker 报错、不硬编码 east）。
    monkeypatch.delenv("AWS_REGION", raising=False)

    class _NoRegionSession:
        def __init__(self, profile_name=None):
            self.region_name = None  # profile 无 region 字段

    import boto3
    monkeypatch.setattr(boto3.session, "Session", _NoRegionSession)
    assert compose.resolve_region(None, None) is None


def test_resolve_region_no_boto3_returns_none_not_crash(monkeypatch):
    # local 路径不硬依赖 boto3：--region/env 全 miss 需回落 profile config，但**缺 boto3（未装 aws extra）时**
    # 不能抛未捕获 ImportError——catch → None fail-loud（等价「无 region」）。绿≠对：dev 装了 boto3 恒绿掩盖此路径，
    # 故拦截 `import boto3` 抛 ImportError，实际验证这条路径。守「local 路径不硬依赖 boto3、靠惰性导入」（ADR 0037 决策 2c、0016 决策 C；
    # boto3 走库层 `gherkai-core[aws]` extra——CLI 发行包 gherkai 已硬依赖它（ADR 0037 决策 2c），但本不变量
    # 与安装期装没装 boto3 无关）。
    monkeypatch.delenv("AWS_REGION", raising=False)
    import builtins
    _orig_import = builtins.__import__

    def _no_boto3(name, *a, **k):
        if name == "boto3":
            raise ImportError("simulated pure-local: boto3 not installed")
        return _orig_import(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", _no_boto3)
    assert compose.resolve_region(None, "someprofile") is None  # 缺 boto3 读不到 profile config → None、不崩


# ---- resolve_aws_identity：profile + region 解析链的唯一实现（ADR 0016 决策 C）----

def _cloud_target(prefix: str, region: str | None, profile: str | None) -> compose.CloudTarget:
    """前缀为 prefix 时的整份 cloud 目标：各资源名是前缀接上基名。"""
    return compose.CloudTarget(
        prefix=prefix, region=region, profile=profile, runs_table=f"{prefix}runs", events_table=f"{prefix}events",
        bucket=f"{prefix}artifacts", cluster=f"{prefix}cluster", kicker_lambda=f"{prefix}kicker",
        reconciler_lambda=f"{prefix}reconciler", exit_observer_lambda=f"{prefix}exit-observer")

def test_resolve_aws_identity_takes_profile_from_env(monkeypatch):
    """profile 入参为 None 时取 `AWS_PROFILE`，并把它喂给 region 解析（profile config 那一级要用它）。"""
    monkeypatch.setenv("AWS_PROFILE", "env-prof")
    monkeypatch.setattr(compose, "resolve_region", lambda r, p, **kw: f"region-of-{p}")  # 不摸真 ~/.aws
    assert compose.resolve_aws_identity(None, None) == ("region-of-env-prof", "env-prof")


def test_resolve_aws_identity_flag_wins_over_env(monkeypatch):
    """对偶（防「恒取 env」的假绿反面）：显式 profile 覆盖 `AWS_PROFILE`；显式 region 照样过 resolve_region。"""
    monkeypatch.setenv("AWS_PROFILE", "env-prof")
    monkeypatch.setattr(compose, "resolve_region", lambda r, p, **kw: r)
    assert compose.resolve_aws_identity("us-west-2", "flag-prof") == ("us-west-2", "flag-prof")


def test_resolve_cloud_target_goes_through_resolve_aws_identity(monkeypatch):
    """cloud 目标解析不自写一份身份解析链——换掉唯一实现即整条链改变（单一事实源锁定）。"""
    monkeypatch.setattr(compose, "resolve_aws_identity", lambda r, p, **kw: ("region-x", "profile-x"))
    assert compose.resolve_cloud_target(prefix="p-") == _cloud_target("p-", "region-x", "profile-x")


@pytest.mark.parametrize("flag, env, config, expected", [
    ("flag-p", "env-p", "cfg-p", "flag-p"),
    (None, "env-p", "cfg-p", "env-p"),
    (None, None, "cfg-p", "cfg-p"),
    (None, None, None, None),
    ("", "", "cfg-p", "cfg-p"),  # 空字符串与没有给同样处理
    ("", "", "", None),
], ids=["option", "environment", "config-file", "none", "empty-counts-as-not-given", "all-empty"])
def test_resolve_aws_identity_takes_the_profile_layers_in_order(monkeypatch, flag, env, config, expected):
    """profile 按选项、环境变量 AWS_PROFILE、项目配置文件的顺序取（ADR 0053 决策 2），三层都没有给时为 None（交给 SDK 的缺省）；
    取到的 profile 交给 region 解析。cloud 目标拿到的是同一个值，照抄的命令据它带不带 `--profile`（ADR 0041 决策六「照抄的云端命令」
    一条：解析出了就带）。"""
    if env is not None:
        monkeypatch.setenv("AWS_PROFILE", env)
    monkeypatch.setattr(compose, "resolve_region", lambda r, p, **kw: f"region-of-{p}")
    assert (compose.resolve_aws_identity(None, flag, config_profile=config),
            compose.resolve_cloud_target(prefix="p-", profile=flag, config_profile=config)) == (
        (f"region-of-{expected}", expected), _cloud_target("p-", f"region-of-{expected}", expected))


# ---- query_capabilities：整份自述对象 + 契约校验 + 按（引擎, steps 目录）缓存（ADR 0036「5.」）----

def _caps_json(engine: str = "novaact", min_grace_s=150, steps: str = "[]",
               model_id: str | None = None) -> bytes:
    """一份合契约的自述对象（五个键，ADR 0036「5.」）；模型 id 不给就按引擎取该引擎真实会自报的那个。"""
    model_id = model_id or ("nova-act-v1.0" if engine == "novaact" else "qwen.qwen3-vl-235b-a22b")
    return (f'{{"schema_version": 2, "engine": "{engine}", "min_grace_s": {min_grace_s}, '
            f'"targets": [{{"device": "desktop", "ui_kinds": ["web"]}}], '
            f'"deterministic_steps": {steps}, "model_id": "{model_id}"}}').encode()


def _fake_caps_proc(payload: bytes, returncode: int = 0, stderr: bytes = b""):
    class _P:
        pass
    _P.returncode, _P.stdout, _P.stderr = returncode, payload, stderr
    return _P


class _WorkerRuns:
    """subprocess.run 的替身：按先后记下每一次拉起的命令与其余参数（环境换成相对本进程环境的差量，见 `_env_change`），这一次的结果由
    answer 按命令给出。"""

    def __init__(self, answer):
        self.calls: list[tuple[list[str], dict]] = []
        self._answer = answer

    def __call__(self, cmd, **kw):
        self.calls.append((list(cmd), {**kw, "env": _env_change(kw["env"])}))
        return self._answer(cmd)


def _asked(env_change, *, input=None, stdin=subprocess.DEVNULL) -> dict:
    """拉起 worker 的非 job 入口时交给 subprocess.run 的、命令之外的整份参数：不给工作目录（定位链没有给 cwd，继承本进程的）、取两条流、
    时限 60 秒；env_change 是环境相对本进程环境的差量。能力自述不给输入、标准输入接 DEVNULL；匹配查询经 input 给输入、不另给标准输入。"""
    return {"cwd": None, "env": env_change, "capture_output": True, "timeout": 60.0, "input": input, "stdin": stdin}


# _caps_json 缺省参数下 midscene 的那一份自述（下限 31 秒）读出来的对象
_MIDSCENE_SELF_DESCRIPTION = {"schema_version": 2, "engine": "midscene", "min_grace_s": 31,
                              "targets": [{"device": "desktop", "ui_kinds": ["web"]}], "deterministic_steps": [],
                              "model_id": "qwen.qwen3-vl-235b-a22b"}


def test_query_capabilities_returns_whole_object(monkeypatch, novaact_env_cmd):
    """整份自述对象原样返回（六个键：schema_version / engine / min_grace_s / targets / deterministic_steps / model_id）——
    清单、grace 下限、steps 加载结果、当前模型 id 都出自**这一次** spawn（ADR 0036「5.」「加键不加入口」）。

    Nova 查询**必须注入 NOVA_ACT_TIMEOUT_S**：worker 自报的下限是这个注入值 + 它自己的 margin，不注入则它按
    自带缺省算，operator 调大单 act 上界后下限静默偏低（组合根持单一取值点的意义就在此）。
    """
    import subprocess

    runs = _WorkerRuns(lambda cmd: _fake_caps_proc(_caps_json(steps='[{"pattern": "p", "description": "d", "example": "e"}]')))
    monkeypatch.setattr(subprocess, "run", runs)
    monkeypatch.setenv("GHERKAI_STEPS_DIR", "/host/steps")  # 先把宿主 shell 弄脏，否则下面「清掉该键」照不出来
    assert compose.query_capabilities("novaact", cli_version=_CLI) == {
        "schema_version": 2, "engine": "novaact", "min_grace_s": 150, "targets": [{"device": "desktop", "ui_kinds": ["web"]}],
        "deterministic_steps": [{"pattern": "p", "description": "d", "example": "e"}],
        "model_id": "nova-act-v1.0"}
    # 定位链 cmd + 唯一的自述 flag；NOVA_ACT_TIMEOUT_S 取没有设环境变量时的缺省值。未给 steps 目录：env 仍自建一份——组合根拥有的键
    # 「有值注、无值清」，宿主 shell 的 GHERKAI_STEPS_DIR 不得越过调用方解析出的结果（清单要与本次要运行的 step 集一致）；其余环境照常继承
    assert runs.calls == [(["/fake/novaact-worker", "--capabilities"], _asked(({"NOVA_ACT_TIMEOUT_S": "120"}, ["GHERKAI_STEPS_DIR"])))]


def test_query_capabilities_injects_steps_dir_env(monkeypatch, novaact_env_cmd, tmp_path):
    """该入口同样加载 steps 目录（ADR 0037 决策 4）→ steps_dir 经 env 注入：清单因此含使用方定制 step，
    使用方 steps 加载失败也在这一次 spawn 里 fail-loud。注入是叠加（保 os.environ，否则 worker 丢 PATH/凭证）。"""
    import subprocess

    runs = _WorkerRuns(lambda cmd: _fake_caps_proc(_caps_json()))
    monkeypatch.setattr(subprocess, "run", runs)
    # 定位链未给 cwd → 继承本进程 CWD（worker 无专属 cwd，ADR 0037 决策 3）
    assert (compose.query_capabilities("novaact", cli_version=_CLI, steps_dir=tmp_path / "steps"), runs.calls) == (
        _VALID_SELF_DESCRIPTION,
        [(["/fake/novaact-worker", "--capabilities"],
          _asked(({"GHERKAI_STEPS_DIR": f"{tmp_path}/steps", "NOVA_ACT_TIMEOUT_S": "120"}, [])))])


def test_query_capabilities_caches_per_engine_and_steps_dir(monkeypatch, novaact_env_cmd, tmp_path):
    """缓存键是（引擎, steps 目录）二元组：同键第二次不 spawn；换引擎、换目录、无目录各自一份（清单随目录变，
    Nova 每次 spawn 都要 import SDK，多问一次不便宜）。"""
    import subprocess

    runs = _WorkerRuns(lambda cmd: _fake_caps_proc(_caps_json("novaact", 150) if "novaact" in cmd[0] else _caps_json("midscene", 31)))
    monkeypatch.setattr(subprocess, "run", runs)
    a, b = tmp_path / "a", tmp_path / "b"
    # 同键第二次走缓存；换 steps 目录另一份（清单可能不同）、无 steps 又一份、换引擎另一份
    got = [compose.query_capabilities("novaact", cli_version=_CLI, steps_dir=a),
           compose.query_capabilities("novaact", cli_version=_CLI, steps_dir=a),
           compose.query_capabilities("novaact", cli_version=_CLI, steps_dir=b),
           compose.query_capabilities("novaact", cli_version=_CLI),
           compose.query_capabilities("midscene", cli_version=_CLI, steps_dir=a)]
    nova, midscene = ["/fake/novaact-worker", "--capabilities"], ["/fake/midscene-worker", "--capabilities"]
    assert (got, runs.calls, compose._CAPABILITIES_CACHE) == (
        [_VALID_SELF_DESCRIPTION] * 4 + [_MIDSCENE_SELF_DESCRIPTION],
        [(nova, _asked(({"GHERKAI_STEPS_DIR": f"{tmp_path}/a", "NOVA_ACT_TIMEOUT_S": "120"}, []))),
         (nova, _asked(({"GHERKAI_STEPS_DIR": f"{tmp_path}/b", "NOVA_ACT_TIMEOUT_S": "120"}, []))),
         (nova, _asked(({"NOVA_ACT_TIMEOUT_S": "120"}, []))),
         (midscene, _asked(({"GHERKAI_STEPS_DIR": f"{tmp_path}/a"}, [])))],
        {("novaact", f"{tmp_path}/a"): _VALID_SELF_DESCRIPTION, ("novaact", f"{tmp_path}/b"): _VALID_SELF_DESCRIPTION,
         ("novaact", None): _VALID_SELF_DESCRIPTION, ("midscene", f"{tmp_path}/a"): _MIDSCENE_SELF_DESCRIPTION})


def test_query_capabilities_worker_failure_fails_loud_verbatim(monkeypatch, novaact_env_cmd):
    """worker 非零退出 → WorkerSelfDescribeError **原样上抛**（转述 stderr）、不写缓存、不回落任何常量。

    **组合根不替使用方断定成因**：该入口会加载使用方 steps（ADR 0037 决策 4），非零退出既可能是使用方 steps 文件报错（更常见），
    也可能是这个 worker 不认能力自述这个入口、读 job 行时又不先做自检（如有这个入口之前的版本；先做自检的 worker 不认它时以 0 退出，
    见下一条用例）——在这里只断定一种会误导，两种可能由调用点用中性文案一起点到，也不要求把两边装成同一个发行版本（ADR 0037
    决策 7 总则 2）。
    """
    import subprocess

    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: _fake_caps_proc(
        b"", returncode=3, stderr="steps/demo.py：SyntaxError".encode()))
    got = outcome(compose.query_capabilities, "novaact", cli_version=_CLI, steps_dir="/tmp/steps")
    # 各命令原样转述这一句：带 worker 自己的退出码（与命令行工具的退出码 2 不同）与 worker 的 stderr
    assert (got, got.error.returncode, compose._CAPABILITIES_CACHE) == (
        Raised(compose.WorkerSelfDescribeError, "引擎 novaact 的能力自述失败（退出码 3）：steps/demo.py：SyntaxError"), 3, {})


def test_query_capabilities_worker_answering_with_a_refusal_event_is_incompatible(monkeypatch, novaact_env_cmd):
    """在 job 模式先自检 job 行的 worker 不认能力自述这个入口时：读到 DEVNULL 的空行，按 job 行不是 JSON 对象拒绝，stdout 是一条
    scope_done{precheck_failed}、以 0 退出（两个 worker 对认不出的旗标的这一行为由各自的真子进程用例守，见 engines/novaact/tests/
    test_capabilities.py 与 engines/midscene/src/worker/run-scope.test.mts 里 --list-deterministic 那一条）。这不是非零退出，组合根
    取到的是一个读不出协议版本的对象：报 WorkerIncompatibleError 的 schema_version 缺席那一句、不写缓存，调用点原样输出这一句。"""
    import subprocess

    refusals = json.loads((Path(__file__).resolve().parents[2] / "engines" / "fixtures" / "worker-refusals.json")
                          .read_text(encoding="utf-8"))
    empty_line = next(c for c in refusals["job_cases"] if c["name"] == "empty_line")
    event = {"type": "scope_done", "scopeId": empty_line["scope_id"], "status": "error", "errorType": "precheck_failed",
             "message": empty_line["message"]}
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: _fake_caps_proc(json.dumps(event, ensure_ascii=False).encode() + b"\n"))
    got = outcome(compose.query_capabilities, "novaact", cli_version=_CLI)
    assert (got, got.error.reported_protocol_version, compose._CAPABILITIES_CACHE) == (
        Raised(compose.WorkerIncompatibleError, "引擎 novaact 的 worker 的能力自述里的 schema_version 缺席，读不出它的 worker 协议版本。没有用它执行。"),
        None, {})


# 身份位与必有的顶层 targets 合法，让每个用例只有一处缺陷（后面显式给的 targets 会覆盖这里的，JSON 重复键取后者）
_OK_HEAD = b'"schema_version": 2, "engine": "novaact", "targets": [{"device": "desktop", "ui_kinds": ["web"]}]'
_OK_STEPS = b', "deterministic_steps": []'
_OK_MODEL = b', "model_id": "nova-act-v1.0"'
_OK_TAIL = _OK_STEPS + _OK_MODEL  # 两个合法的尾键：拿它填「缺陷在下限/身份位」那批用例


# 不合约定的一项在说明里的写法：下限、清单第 1 项的关键字、顶层 targets、清单第 1 项的 targets
_GRACE_OFF_CONTRACT = "min_grace_s（最短停止宽限）不是非负的有限数"
_KEYWORDS_OFF_CONTRACT = "deterministic_steps 第 1 项的 keywords（接受的关键字）不是 Given、When、Then 里不重复的非空子集"
_TARGETS_OFF_CONTRACT = "targets（支持的测试目标）不合测试目标的约定"
_STEP_TARGETS_OFF_CONTRACT = "deterministic_steps 第 1 项的 targets（有实现的测试目标）不合测试目标的约定"


@pytest.mark.parametrize("payload, items", [
    (b'{' + _OK_HEAD + _OK_TAIL + b'}', "缺 min_grace_s（最短停止宽限）"),                                   # 缺下限键
    (b'{' + _OK_HEAD + b', "min_grace_s": "150"' + _OK_TAIL + b'}', _GRACE_OFF_CONTRACT),       # 字符串
    (b'{' + _OK_HEAD + b', "min_grace_s": true' + _OK_TAIL + b'}', _GRACE_OFF_CONTRACT),        # bool（是 int 子类，须单独挡）
    (b'{' + _OK_HEAD + b', "min_grace_s": -1' + _OK_TAIL + b'}', _GRACE_OFF_CONTRACT),          # 负数
    (b'{' + _OK_HEAD + b', "min_grace_s": 150' + _OK_MODEL + b'}', "缺 deterministic_steps（确定性 step 清单）"),        # 缺清单键
    (b'{' + _OK_HEAD + b', "min_grace_s": 150, "deterministic_steps": {}' + _OK_MODEL + b'}', "deterministic_steps（确定性 step 清单）不是数组"),  # 清单不是数组
    (b'{' + _OK_HEAD + b', "min_grace_s": 150' + _OK_STEPS + b'}', "缺 model_id（所用的模型）"),                   # 缺模型 id 键
    (b'{' + _OK_HEAD + b', "min_grace_s": 150' + _OK_STEPS + b', "model_id": ""}', "model_id（所用的模型）不是非空字符串"),   # 模型 id 空串
    (b'{' + _OK_HEAD + b', "min_grace_s": 150' + _OK_STEPS + b', "model_id": 1}', "model_id（所用的模型）不是非空字符串"),    # 模型 id 不是字符串
    (b'{' + _OK_HEAD + b', "min_grace_s": 150, "deterministic_steps": [{"pattern": "p", "description": "d", "example": "e", "keywords": []}]' + _OK_MODEL + b'}', _KEYWORDS_OFF_CONTRACT),          # keywords 空
    (b'{' + _OK_HEAD + b', "min_grace_s": 150, "deterministic_steps": [{"pattern": "p", "description": "d", "example": "e", "keywords": ["And"]}]' + _OK_MODEL + b'}', _KEYWORDS_OFF_CONTRACT),     # keywords 未知取值
    (b'{' + _OK_HEAD + b', "min_grace_s": 150, "deterministic_steps": [{"pattern": "p", "description": "d", "example": "e", "keywords": ["Then", "Then"]}]' + _OK_MODEL + b'}', _KEYWORDS_OFF_CONTRACT),  # keywords 重复
    (b'{' + _OK_HEAD + b', "min_grace_s": 150, "deterministic_steps": [{"pattern": "p", "description": "d", "example": "e", "keywords": null}]' + _OK_MODEL + b'}', _KEYWORDS_OFF_CONTRACT),  # keywords 显式 null（只有缺键算旧 worker）
    (b'{' + _OK_HEAD + b', "min_grace_s": 150, "deterministic_steps": [{"pattern": "p", "description": "d", "example": "e", "keywords": "Given"}]' + _OK_MODEL + b'}', _KEYWORDS_OFF_CONTRACT),  # keywords 不是数组
    (b'{' + _OK_HEAD + b', "min_grace_s": 150, "deterministic_steps": [{"pattern": "p", "description": "d", "example": "e", "keywords": [["Given"]]}]' + _OK_MODEL + b'}', _KEYWORDS_OFF_CONTRACT),  # 元素不是字符串（进 set 会 TypeError，须先核类型）
    (b'{' + _OK_HEAD + b', "min_grace_s": 150, "deterministic_steps": ["p"]' + _OK_MODEL + b'}', "deterministic_steps 第 1 项不是对象"),  # 清单项不是对象（消费者 e.get 会崩在无关处）
    (b'{' + _OK_HEAD + b', "min_grace_s": 150, "deterministic_steps": [{"description": "d", "example": "e"}]' + _OK_MODEL + b'}', "缺 deterministic_steps 第 1 项的 pattern（模式）"),  # 条目缺 pattern（读的一方拿它作映射的键）
    (b'{' + _OK_HEAD + b', "min_grace_s": 150, "deterministic_steps": [{"pattern": ["p"], "description": "d"}]' + _OK_MODEL + b'}', "deterministic_steps 第 1 项的 pattern（模式）不是字符串"),  # pattern 不是字符串
    (b'{' + _OK_HEAD + b', "min_grace_s": 150, "deterministic_steps": [{"pattern": null}]' + _OK_MODEL + b'}', "deterministic_steps 第 1 项的 pattern（模式）不是字符串"),                     # pattern 显式 null
    (b'{' + _OK_HEAD + b', "min_grace_s": 150, "deterministic_steps": [{"pattern": "p", "description": 5}]' + _OK_MODEL + b'}', "deterministic_steps 第 1 项的 description（说明）不是字符串"),    # description 不是字符串
    (b'{' + _OK_HEAD + b', "min_grace_s": 150, "deterministic_steps": [{"pattern": "p", "example": null}]' + _OK_MODEL + b'}', "deterministic_steps 第 1 项的 example（示例）不是字符串"),     # example 有则须是字符串
    # ---- 测试目标相关键（ADR 0049 决策 1）：顶层 targets ----
    (b'{' + _OK_HEAD + b', "min_grace_s": 150, "targets": {}' + _OK_TAIL + b'}', _TARGETS_OFF_CONTRACT),                                                  # targets 不是数组
    (b'{' + _OK_HEAD + b', "min_grace_s": 150, "targets": [{"device": ["android"], "ui_kinds": ["web"]}]' + _OK_TAIL + b'}', _TARGETS_OFF_CONTRACT),       # device 是数组（查合法组合要取哈希，须先核类型）
    (b'{' + _OK_HEAD + b', "min_grace_s": 150, "targets": [{"device": {"a": 1}, "ui_kinds": ["web"]}]' + _OK_TAIL + b'}', _TARGETS_OFF_CONTRACT),          # device 是对象
    (b'{' + _OK_HEAD + b', "min_grace_s": 150, "targets": [{"device": "android", "ui_kinds": ["web", "web"]}]' + _OK_TAIL + b'}', _TARGETS_OFF_CONTRACT),  # ui_kinds 重复
    (b'{' + _OK_HEAD + b', "min_grace_s": 150, "targets": [{"device": "android", "ui_kinds": ["tv"]}]' + _OK_TAIL + b'}', _TARGETS_OFF_CONTRACT),          # 未知 ui_kind
    (b'{' + _OK_HEAD + b', "min_grace_s": 150, "targets": [{"device": "android", "ui_kinds": ["web"], "max_session_s": -1}]' + _OK_TAIL + b'}', _TARGETS_OFF_CONTRACT),       # 负数
    (b'{' + _OK_HEAD + b', "min_grace_s": 150, "targets": [{"device": "android", "ui_kinds": ["web"], "max_session_s": "8880"}]' + _OK_TAIL + b'}', _TARGETS_OFF_CONTRACT),   # 字符串
    (b'{' + _OK_HEAD + b', "min_grace_s": 150, "targets": [{"device": "android", "ui_kinds": ["web"], "requires": ["web_context"]}]' + _OK_TAIL + b'}', _TARGETS_OFF_CONTRACT),  # 顶层条目不带 requires
    # ---- step 级 targets ----
    (b'{' + _OK_HEAD + b', "min_grace_s": 150, "deterministic_steps": [{"pattern": "p", "description": "d", "example": "e", "targets": "desktop"}]' + _OK_MODEL + b'}', _STEP_TARGETS_OFF_CONTRACT),  # 不是数组
    (b'{' + _OK_HEAD + b', "min_grace_s": 150, "deterministic_steps": [{"pattern": "p", "description": "d", "example": "e", "targets": [{"device": "android", "ui_kinds": ["web"], "requires": "web_context"}]}]' + _OK_MODEL + b'}', _STEP_TARGETS_OFF_CONTRACT),  # requires 不是数组
    (b'{' + _OK_HEAD + b', "min_grace_s": 150, "deterministic_steps": [{"pattern": "p", "description": "d", "example": "e", "targets": [{"device": "android", "ui_kinds": ["web"], "requires": ["web_context", "web_context"]}]}]' + _OK_MODEL + b'}', _STEP_TARGETS_OFF_CONTRACT),  # requires 重复
    (b'{' + _OK_HEAD + b', "min_grace_s": 150, "deterministic_steps": [{"pattern": "p", "description": "d", "example": "e", "targets": [{"device": "android", "ui_kinds": ["web"], "max_session_s": 10}]}]' + _OK_MODEL + b'}', _STEP_TARGETS_OFF_CONTRACT),  # step 级条目不带 max_session_s
    (b'{' + _OK_HEAD + b', "min_grace_s": 150, "deterministic_steps": [{"pattern": "p", "description": "d", "example": "e", "targets": [{"device": "android", "ui_kinds": ["web"]}, {"device": "android", "ui_kinds": ["web"]}]}]' + _OK_MODEL + b'}', _STEP_TARGETS_OFF_CONTRACT),  # 完全重复的 step 级条目
    (b'{' + _OK_HEAD + b', "min_grace_s": 150, "targets": [{"device": "android", "ui_kinds": ["web", 1]}]' + _OK_TAIL + b'}', _TARGETS_OFF_CONTRACT),  # ui_kinds 元素不是字符串
    (b'{' + _OK_HEAD + b', "min_grace_s": 150, "targets": [{"device": "android", "ui_kinds": ["web"], "max_session_s": 10}, {"device": "android", "ui_kinds": ["app"], "max_session_s": 20}]' + _OK_TAIL + b'}', _TARGETS_OFF_CONTRACT),  # 同 device 两条都带 max_session_s
    (b'{' + _OK_HEAD + b', "min_grace_s": 150, "targets": [{"device": "android", "ui_kinds": ["web"], "max_session_s": 1' + b"0" * 400 + b'}]' + _OK_TAIL + b'}', _TARGETS_OFF_CONTRACT),  # 超出 float 范围的整数
    (b'{' + _OK_HEAD + b', "min_grace_s": 1' + b"0" * 400 + _OK_TAIL + b'}', _GRACE_OFF_CONTRACT),  # min_grace_s 同样的超大整数（同一判定）
    (b'{' + _OK_HEAD + b', "min_grace_s": 150, "deterministic_steps": [{"pattern": "p", "description": "d", "example": "e", "targets": null}]' + _OK_MODEL + b'}', _STEP_TARGETS_OFF_CONTRACT),  # step 级 targets 显式 null
    (b'{' + _OK_HEAD + b', "min_grace_s": 150, "deterministic_steps": [{"pattern": "p", "description": "d", "example": "e", "targets": [{"device": "android", "ui_kinds": ["web"], "requires": null}]}]' + _OK_MODEL + b'}', _STEP_TARGETS_OFF_CONTRACT),  # requires 显式 null
    (b'{' + _OK_HEAD + b', "min_grace_s": 150, "deterministic_steps": [{"pattern": "p", "description": "d", "example": "e", "targets": [{"device": "android", "ui_kinds": ["web"], "requires": ["web_context", 1]}]}]' + _OK_MODEL + b'}', _STEP_TARGETS_OFF_CONTRACT),  # requires 元素不是字符串
    (b'{' + _OK_HEAD + b', "min_grace_s": 150, "deterministic_steps": [{"pattern": "p", "description": "d", "example": "e", "targets": [{"device": "android", "ui_kinds": ["web", "app"]}, {"device": "android", "ui_kinds": ["app", "web"]}]}]' + _OK_MODEL + b'}', _STEP_TARGETS_OFF_CONTRACT),  # 只是顺序不同的重复 step 级条目
    (b'{' + _OK_HEAD + b', "min_grace_s": 150, "deterministic_steps": [{"pattern": "p", "description": "d", "example": "e", "targets": [{"device": "tv", "ui_kinds": ["web"]}]}]' + _OK_MODEL + b'}', _STEP_TARGETS_OFF_CONTRACT),  # step 级未知 device
    (b'{' + _OK_HEAD + b', "min_grace_s": 150, "deterministic_steps": [{"pattern": "p", "description": "d", "example": "e", "targets": [{"device": ["android"], "ui_kinds": ["web"]}]}]' + _OK_MODEL + b'}', _STEP_TARGETS_OFF_CONTRACT),  # step 级 device 是数组
    (b'{' + _OK_HEAD + b', "min_grace_s": 150, "deterministic_steps": [{"pattern": "p", "description": "d", "example": "e", "targets": [{"device": {"a": 1}, "ui_kinds": ["web"]}]}]' + _OK_MODEL + b'}', _STEP_TARGETS_OFF_CONTRACT),  # step 级 device 是对象
    (b'{' + _OK_HEAD + b', "min_grace_s": 150, "deterministic_steps": [{"pattern": "p", "description": "d", "example": "e", "targets": [{"device": "desktop", "ui_kinds": ["web", "app"]}]}]' + _OK_MODEL + b'}', _STEP_TARGETS_OFF_CONTRACT),  # step 级 desktop 带 app
    # ---- 会话预热支持键 ----
    (b'{' + _OK_HEAD + b', "min_grace_s": 150, "session_warmup": "yes"' + _OK_TAIL + b'}', "session_warmup（是否支持会话预热）不是布尔值"),  # 预热键不是 bool
])
def test_query_capabilities_rejects_off_contract_answer(monkeypatch, novaact_env_cmd, payload, items):
    """协议版本相同、其余部分不合契约 → fail-loud，且不写缓存。校验放在这一处，**每个消费者
    （run 前置 / list-deterministic / doctor / engine_min_grace / plan）都受同一道**：下限当 0 处理会让 core 的 grace
    护栏形同废除；清单不是数组则消费者 len() 崩在无关处；模型 id 缺/空/非串则 doctor 的模型行显示成没信息的「模型 」，把「不知道用的
    哪个模型」伪装成「知道了」（模型选择本身是 ADR 0004「模型版本选择策略」的显式决策，展示不实等于让 env 覆盖不可见）。
    失败类是「取到了、不兼容」（WorkerIncompatibleError），不是取不到（plan 据类区分，只对取不到降级，ADR 0036 决策 4），也不是协议版本
    不同：说明点名协议版本与不合的那一项、以「没有用它执行。」结尾，不加固定话、不提发行版本（ADR 0037 决策 7「说明的要点」表）；
    异常记下的协议版本是比过、相同的那一个。"""
    import subprocess

    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: _fake_caps_proc(payload))
    got = outcome(compose.query_capabilities, "novaact", cli_version=_CLI)
    assert (got, got.error.reported_protocol_version, compose._CAPABILITIES_CACHE) == (
        Raised(compose.WorkerIncompatibleError, f"引擎 novaact 的 worker 的能力自述不合 worker 协议版本 2 的约定：{items}。没有用它执行。"),
        2, {})


# 协议版本 2、其余各键都合约定的一份能力自述，与删去 targets 的同一份；用例在它们上面改掉或添上一项
_VALID_SELF_DESCRIPTION = {"schema_version": 2, "engine": "novaact", "min_grace_s": 150,
                           "targets": [{"device": "desktop", "ui_kinds": ["web"]}], "deterministic_steps": [], "model_id": "nova-act-v1.0"}
_SELF_DESCRIPTION_WITHOUT_TARGETS = {k: v for k, v in _VALID_SELF_DESCRIPTION.items() if k != "targets"}


@pytest.mark.parametrize("answer, items", [
    (_SELF_DESCRIPTION_WITHOUT_TARGETS, "缺 targets（支持的测试目标）"),
    ({**_SELF_DESCRIPTION_WITHOUT_TARGETS, "session_warmup": "yes"},
     "缺 targets（支持的测试目标）；session_warmup（是否支持会话预热）不是布尔值"),
    ({**_VALID_SELF_DESCRIPTION, "targets": [{"device": "desktop", "ui_kinds": ["web", "app"]}]}, _TARGETS_OFF_CONTRACT),
    ({**_VALID_SELF_DESCRIPTION, "targets": [{"device": "android", "ui_kinds": ["web"]}, {"device": "android", "ui_kinds": ["app"]}]},
     _TARGETS_OFF_CONTRACT),
    ({**_VALID_SELF_DESCRIPTION, "targets": [{"device": "android", "ui_kinds": ["web"]},
                                             {"device": "android", "ui_kinds": ["app"], "max_session_s": 10}]}, _TARGETS_OFF_CONTRACT),
    ({**_VALID_SELF_DESCRIPTION, "targets": [{"device": "android", "ui_kinds": ["web"], "max_session_s": 0}]}, _TARGETS_OFF_CONTRACT),
    ({**_VALID_SELF_DESCRIPTION, "targets": [{"device": "android", "ui_kinds": ["web"], "max_session_s": True}]}, _TARGETS_OFF_CONTRACT),
    ({**_VALID_SELF_DESCRIPTION, "targets": [{"device": "tv", "ui_kinds": ["web"]}]}, _TARGETS_OFF_CONTRACT),
    ({**_VALID_SELF_DESCRIPTION, "targets": [{"device": "android", "ui_kinds": []}]}, _TARGETS_OFF_CONTRACT),
    ({**_VALID_SELF_DESCRIPTION, "targets": None}, _TARGETS_OFF_CONTRACT),
], ids=["targets_missing", "targets_missing_and_session_warmup_not_bool", "desktop_with_app", "device_repeated",
        "device_repeated_with_session_limit", "max_session_s_zero", "max_session_s_true", "device_tv", "ui_kinds_empty", "targets_null"])
def test_off_contract_self_description_is_refused_in_one_sentence_naming_each_item(monkeypatch, novaact_env_cmd,
                                                                                    answer, items):
    """协议版本 2 的能力自述缺 targets（同时 session_warmup 为 "yes" 时两项写在同一句里、以「；」相连），或顶层 targets 不合测试目标的
    约定（desktop 带 app、device 重复、max_session_s 为 0 或 true、device 为 tv、ui_kinds 为空、targets 为 null），本机发行版本 1.5.0：
    query_capabilities 抛 WorkerIncompatibleError（不是协议版本不同那一类），整句点名协议版本与每一个不合的项、以「没有用它执行。」
    结尾，不带固定话与发行版本（ADR 0037 决策 7「说明的要点」表「本机 worker 的自述不合约定」一行、ADR 0036「5.」、ADR 0049 决策 1）。"""
    import subprocess

    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: _fake_caps_proc(json.dumps(answer).encode()))
    assert outcome(compose.query_capabilities, "novaact", cli_version=_CLI) == Raised(
        compose.WorkerIncompatibleError, f"引擎 novaact 的 worker 的能力自述不合 worker 协议版本 2 的约定：{items}。没有用它执行。")


@pytest.mark.parametrize("answer", [
    {**_VALID_SELF_DESCRIPTION, "future_key": 1},
    {**_VALID_SELF_DESCRIPTION, "targets": [{"device": "desktop", "ui_kinds": ["web"], "note": "x"}]},
], ids=["top_level", "in_a_targets_entry"])
def test_self_description_with_unknown_keys_is_returned_whole(monkeypatch, novaact_env_cmd, answer):
    """合约定的能力自述多出一个不认识的键，在顶层或在顶层 targets 的条目里：不算不合约定，query_capabilities 返回的对象与 worker 输出的
    那一份整份相等、含这个键（ADR 0049 决策 1「契约校验只核已知键」、ADR 0037 决策 7「读的一方」）。返回值连各层的类型一起比：
    schema_version 交回成 2.0、future_key 交回成 true 都不相等。"""
    import subprocess

    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: _fake_caps_proc(json.dumps(answer).encode()))
    assert typed(outcome(compose.query_capabilities, "novaact", cli_version=_CLI)) == typed(answer)


def test_off_contract_answers_are_not_kept_and_the_next_valid_answer_is(monkeypatch, novaact_env_cmd, tmp_path):
    """同一进程里对引擎 novaact、同一 steps 目录先后问四次，worker 依次回答缺 targets、协议版本 1、合约定：第一次抛
    WorkerIncompatibleError（缺 targets 那一句），第二次抛 WorkerProtocolMismatchError（协议版本不同那一句），第三次与第四次都返回与
    第三次回答整份相等的对象。worker 一共被拉起三次，每次的命令行都是拉起命令之后只接 --capabilities：不合约定的回答不进缓存，合约定的
    那一份进缓存（ADR 0036「5.」「任一不合即 fail-loud 且不写缓存」）。四次的结果连各层的类型一起比：后两次交回的对象里 schema_version
    交回成 2.0 也不相等。"""
    import subprocess

    answers = [_SELF_DESCRIPTION_WITHOUT_TARGETS, {**_VALID_SELF_DESCRIPTION, "schema_version": 1}, _VALID_SELF_DESCRIPTION]
    # 第几次拉起就给第几份回答，第三次之后都给最后那一份
    runs = _WorkerRuns(lambda cmd: _fake_caps_proc(json.dumps(answers[min(len(runs.calls), len(answers)) - 1]).encode()))
    monkeypatch.setattr(subprocess, "run", runs)
    got = [outcome(compose.query_capabilities, "novaact", cli_version=_CLI, steps_dir=tmp_path / "steps") for _ in range(4)]
    asked = (["/fake/novaact-worker", "--capabilities"],
             _asked(({"GHERKAI_STEPS_DIR": f"{tmp_path}/steps", "NOVA_ACT_TIMEOUT_S": "120"}, [])))
    assert (typed(got), runs.calls) == (typed([
        Raised(compose.WorkerIncompatibleError,
               "引擎 novaact 的 worker 的能力自述不合 worker 协议版本 2 的约定：缺 targets（支持的测试目标）。没有用它执行。"),
        Raised(compose.WorkerProtocolMismatchError,
               "引擎 novaact 的 worker（/fake/novaact-worker）报出的 worker 协议版本是 1，本机 gherkai 1.5.0 是 2，没有用它执行。"
               "数据版本相同的两方才能一起使用。"),
        _VALID_SELF_DESCRIPTION, _VALID_SELF_DESCRIPTION]), [asked] * 3)


def test_self_description_names_every_violation_in_one_sentence(monkeypatch, novaact_env_cmd):
    """几项同时不合时一句里逐项列出（按 engine、targets、会话预热支持键、下限、清单、模型的次序，以「；」分隔），每项是不合项的描述。"""
    import subprocess

    payload = (b'{"schema_version": 2, "engine": "novaact", "session_warmup": 1, "min_grace_s": -1, '
               b'"deterministic_steps": [{"pattern": "p", "keywords": []}, "q", {"description": 1, "example": "e", "keywords": []}], '
               b'"model_id": ""}')
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: _fake_caps_proc(payload))
    assert outcome(compose.query_capabilities, "novaact", cli_version=_CLI) == Raised(compose.WorkerIncompatibleError, (
        "引擎 novaact 的 worker 的能力自述不合 worker 协议版本 2 的约定："
        "缺 targets（支持的测试目标）；session_warmup（是否支持会话预热）不是布尔值；min_grace_s（最短停止宽限）不是非负的有限数；"
        "deterministic_steps 第 1 项的 keywords（接受的关键字）不是 Given、When、Then 里不重复的非空子集；"
        "deterministic_steps 第 2 项不是对象；缺 deterministic_steps 第 3 项的 pattern（模式）；"
        "deterministic_steps 第 3 项的 description（说明）不是字符串；"
        "deterministic_steps 第 3 项的 keywords（接受的关键字）不是 Given、When、Then 里不重复的非空子集；"
        "model_id（所用的模型）不是非空字符串。没有用它执行。"))


@pytest.mark.parametrize("payload", [
    b'{' + _OK_HEAD + b', "min_grace_s": 1e999' + _OK_TAIL + b'}',
    b'{' + _OK_HEAD + b', "min_grace_s": 150, "targets": [{"device": "android", "ui_kinds": ["web"], "max_session_s": 1e999}]' + _OK_TAIL + b'}',
], ids=["min-grace", "max-session"])
def test_a_known_number_read_as_infinite_is_unavailable(monkeypatch, novaact_env_cmd, payload):
    """已知数值键的取值按双精度读成无穷（ADR 0036「4.」「回答的读法」条）：读不成、归取不到（`WorkerUnavailableError`），不当作取到了的
    自述去核契约；说明照实写是哪一种、附上输出的开头，不写缓存。"""
    import subprocess

    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: _fake_caps_proc(payload))
    assert (outcome(compose.query_capabilities, "novaact", cli_version=_CLI), compose._CAPABILITIES_CACHE) == (
        Raised(compose.WorkerUnavailableError, f"引擎 novaact 的能力自述输出里有超出双精度浮点数范围的数字：「{payload[:200].decode()}」"), {})


@pytest.mark.parametrize("worker_value", [1, 3, 0])
@pytest.mark.parametrize("cli_version, shown", [("1.5.0", "gherkai 1.5.0 是"), (None, "gherkai 未知是")])
def test_query_capabilities_protocol_mismatch_states_both_sides(monkeypatch, novaact_env_cmd,
                                                                worker_value, cli_version, shown):
    """协议版本不同（只比是否相等：比命令行工具旧的、新的与 0 一样不同，1.4 的 worker 报 1 落在这一种里）→ WorkerProtocolMismatchError：
    说明陈述引擎、worker 的拉起命令、两边的协议版本与命令行工具的发行版本（取不到写「未知」），末尾带固定话（ADR 0037 决策 7「说明的
    要点」表「本机 worker 的协议版本不同」一行）；run / submit / list-deterministic / plan 原样输出这一句。协议版本先于其余各键核对：
    载荷不带 targets、自称别的引擎（1.4 的自述就不带 targets），说明仍是协议版本不同，不按本版本的约定解读其余各键。不写缓存。"""
    import subprocess

    payload = b'{"schema_version": ' + str(worker_value).encode() + b', "engine": "midscene", "min_grace_s": 150' + _OK_TAIL + b'}'
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: _fake_caps_proc(payload))
    got = outcome(compose.query_capabilities, "novaact", cli_version=cli_version)
    e = got.error
    # 异常的确切类型与整句、各字段；命令行工具一侧的协议版本与固定话照现文手写
    assert (got, e.engine, e.worker_cmd, e.reported_protocol_version, e.cli_protocol_version, e.cli_version,
            compose._CAPABILITIES_CACHE) == (
        Raised(compose.WorkerProtocolMismatchError, f"引擎 novaact 的 worker（/fake/novaact-worker）报出的 worker 协议版本是 {worker_value}，"
                                                    f"本机 {shown} 2，没有用它执行。数据版本相同的两方才能一起使用。"),
        "novaact", ["/fake/novaact-worker"], worker_value, 2, cli_version, {})
    assert issubclass(compose.WorkerProtocolMismatchError, compose.WorkerIncompatibleError)
    assert not issubclass(compose.WorkerProtocolMismatchError, compose.WorkerUnavailableError)


def test_query_capabilities_checks_and_names_the_protocol_constant(monkeypatch, novaact_env_cmd):
    """核对与说明里命令行工具一侧的值都取 `WORKER_PROTOCOL_VERSION`：把它换成 7，报 2 的 worker 即不合、说明写出 7。上一条用例只在
    原值下比对，照不出核对或说明里写成了字面量。"""
    import subprocess

    monkeypatch.setattr(compose, "WORKER_PROTOCOL_VERSION", 7)
    payload = b'{' + _OK_HEAD + b', "min_grace_s": 150' + _OK_TAIL + b'}'
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: _fake_caps_proc(payload))
    got = outcome(compose.query_capabilities, "novaact", cli_version=_CLI)
    assert (got, got.error.cli_protocol_version) == (
        Raised(compose.WorkerProtocolMismatchError, "引擎 novaact 的 worker（/fake/novaact-worker）报出的 worker 协议版本是 2，"
                                                    "本机 gherkai 1.5.0 是 7，没有用它执行。数据版本相同的两方才能一起使用。"), 7)


def test_self_description_violation_names_the_protocol_constant(monkeypatch, novaact_env_cmd):
    """自述不合约定那一句点名的协议版本取 `WORKER_PROTOCOL_VERSION`：把它换成 7，报 7 而下限不合的 worker，说明写的是「协议版本 7
    的约定」。其余用例在原值 2 下比对，照不出这一句里写成了字面量。"""
    import subprocess

    monkeypatch.setattr(compose, "WORKER_PROTOCOL_VERSION", 7)
    payload = (b'{"schema_version": 7, "engine": "novaact", "targets": [{"device": "desktop", "ui_kinds": ["web"]}], '
               b'"min_grace_s": -1' + _OK_TAIL + b'}')
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: _fake_caps_proc(payload))
    got = outcome(compose.query_capabilities, "novaact", cli_version=_CLI)
    assert (got, got.error.reported_protocol_version) == (
        Raised(compose.WorkerIncompatibleError, "引擎 novaact 的 worker 的能力自述不合 worker 协议版本 7 的约定："
                                                "min_grace_s（最短停止宽限）不是非负的有限数。没有用它执行。"), 7)


@pytest.mark.parametrize("payload, what", [
    (b'[{' + _OK_HEAD + b', "min_grace_s": 150' + _OK_TAIL + b'}]', "输出不是 JSON 对象"),     # 不是 JSON 对象
    (b'"x"', "输出不是 JSON 对象"),
    (b'{"engine": "midscene", "min_grace_s": 150' + _OK_TAIL + b'}', "里的 schema_version 缺席"),  # 缺键（自称别的引擎也一样先报它）
    (b'{"schema_version": null, "engine": "novaact"}', "里的 schema_version 不是整数"),
    (b'{"schema_version": true, "engine": "novaact"}', "里的 schema_version 不是整数"),   # 布尔值不算整数
    (b'{"schema_version": "2", "engine": "novaact"}', "里的 schema_version 不是整数"),
    (b'{"schema_version": 2.0, "engine": "novaact"}', "里的 schema_version 不是整数"),    # 带小数点的数字字面量不是整数
    (b'{"schema_version": 2e0, "engine": "novaact"}', "里的 schema_version 不是整数"),    # 带指数的同样不是
])
def test_query_capabilities_unreadable_protocol_version(monkeypatch, novaact_env_cmd, payload, what):
    """读不出协议版本的两种情形同一种处置（ADR 0037 决策 7 总则 1、「说明的要点」表「本机 worker 的自述不合约定」一行）：输出不是 JSON
    对象，或其中的 schema_version 缺席、不是整数（整数口径同 worker 核 job 行：布尔值、浮点数、字符串都不算）。不读作 0、不按协议版本
    不同陈述，所以不是 WorkerProtocolMismatchError、不加固定话；是自述不合约定、不是取不到（plan 不降级）。排在其余各键之前。"""
    import subprocess

    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: _fake_caps_proc(payload))
    got = outcome(compose.query_capabilities, "novaact", cli_version=_CLI)
    assert (got, got.error.reported_protocol_version, compose._CAPABILITIES_CACHE) == (
        Raised(compose.WorkerIncompatibleError, f"引擎 novaact 的 worker 的能力自述{what}，读不出它的 worker 协议版本。没有用它执行。"),
        None, {})


def test_capability_violations_checks_only_the_keys_every_form_shares():
    """`capability_violations` 是本机自述、镜像标注与对应关系记录共用的契约校验（纯函数，ADR 0036 决策 5、0038「镜像标注」段）：只核
    engine、targets 与会话预热支持键；只属于自述的键（下限、清单、模型）缺席或形态不对都不算不合项，不认识的键忽略。"""
    ok = {"engine": "novaact", "targets": [{"device": "desktop", "ui_kinds": ["web"]}]}
    assert compose.capability_violations(ok, engine="novaact") == []
    assert compose.capability_violations({**ok, "min_grace_s": "x", "deterministic_steps": 1, "model_id": "", "later": 1},
                                         engine="novaact") == []
    assert compose.capability_violations({**ok, "session_warmup": True}, engine="novaact") == []


def test_capability_violations_reports_each_rule_with_key_and_description():
    """不合项给出「哪个键、不合哪一条」，按 engine、targets、会话预热支持键的次序；describe 是说明里描述那一项的一段，整句由调用方拼。"""
    V, R = compose.CapabilityViolation, compose.CapabilityRule
    got = compose.capability_violations({"targets": [], "session_warmup": "yes"}, engine="novaact")
    assert got == [V(("engine",), R.MISSING), V((compose.SESSION_WARMUP_KEY,), R.NOT_BOOLEAN)]  # 空数组是合约定的 targets
    assert [v.describe() for v in got] == ["缺 engine（所属的引擎）", "session_warmup（是否支持会话预热）不是布尔值"]
    got = compose.capability_violations({"engine": "midscene", "targets": {}}, engine="novaact")
    assert got == [V(("engine",), R.WRONG_ENGINE, found="midscene"), V(("targets",), R.TARGETS)]
    assert [v.describe() for v in got] == ["engine（所属的引擎）写的是 midscene", "targets（支持的测试目标）不合测试目标的约定"]
    assert compose.capability_violations({"engine": "novaact"}, engine="novaact") == [V(("targets",), R.MISSING)]
    # 显式 null 不是缺键：是不合测试目标的约定（ADR 0049 决策 2：必有键，不兜缺省）
    assert compose.capability_violations({"engine": "novaact", "targets": None}, engine="novaact") == [V(("targets",), R.TARGETS)]
    assert V(("targets",), R.MISSING).describe() == "缺 targets（支持的测试目标）"
    assert V(("engine",), R.WRONG_ENGINE, found=7).describe() == "engine（所属的引擎）写的是 7"
    assert V(("deterministic_steps", 2, "targets"), R.TARGETS).describe() == (
        "deterministic_steps 第 3 项的 targets（有实现的测试目标）不合测试目标的约定")


_DESKTOP_AND_ANDROID = [{"device": "desktop", "ui_kinds": ["web"]},
                        {"device": "android", "ui_kinds": ["web", "app"], "max_session_s": 3600}]


@pytest.mark.parametrize("warmup, shown", [(True, "支持"), (False, "不支持"), (None, "不支持")],
                         ids=["true", "false", "absent"])
def test_record_capability_labels_renders_targets_and_session_warmup(warmup, shown):
    """协议版本与本命令行工具相同、能力对象合约定时给出两格：支持的测试目标（带会话上限的附分钟数；顶层与目标条目里不认识的键都不影响），
    是否支持会话预热（缺键即不支持，ADR 0049 决策 1）。"""
    targets = [{**_DESKTOP_AND_ANDROID[0], "note": "读方不认识的键"}, *_DESKTOP_AND_ANDROID[1:]]
    caps = {"engine": "novaact", "targets": targets, "later": {"x": 1}}
    if warmup is not None:
        caps["session_warmup"] = warmup
    assert compose.record_capability_labels(WORKER_PROTOCOL_VERSION, caps, engine="novaact") == compose.RecordCapabilityLabels(
        targets="桌面网页、Android 网页、Android 应用（会话上限 60 分钟）", session_warmup=shown)
    assert compose.record_capability_labels(WORKER_PROTOCOL_VERSION, {"engine": "midscene", "targets": []},
                                            engine="midscene") == compose.RecordCapabilityLabels(targets="无", session_warmup="不支持")


@pytest.mark.parametrize("delta", [1, -1])
def test_record_capability_labels_does_not_interpret_another_protocol_version(delta):
    """记录里的协议版本与本命令行工具的不同：能力对象的格式归那个协议版本，不按本方的契约解读，合不合本方的约定都给 None
    （ADR 0038「镜像标注」段「读出」）。"""
    caps = {"engine": "novaact", "targets": _DESKTOP_AND_ANDROID, "session_warmup": True}
    # 对照：本方的版本下解读
    assert (compose.record_capability_labels(WORKER_PROTOCOL_VERSION, caps, engine="novaact"),
            compose.record_capability_labels(WORKER_PROTOCOL_VERSION + delta, caps, engine="novaact")) == (
        compose.RecordCapabilityLabels(targets="桌面网页、Android 网页、Android 应用（会话上限 60 分钟）", session_warmup="支持"), None)


@pytest.mark.parametrize("caps", [
    pytest.param({"targets": [{"device": "desktop", "ui_kinds": ["web"]}]}, id="no_engine"),
    pytest.param({"engine": "midscene", "targets": [{"device": "desktop", "ui_kinds": ["web"]}]}, id="engine_of_another_record"),
    pytest.param({"engine": "novaact"}, id="no_targets"),
    pytest.param({"engine": "novaact", "targets": [{"device": "desktop", "ui_kinds": ["app"]}]}, id="target_outside_the_contract"),
    pytest.param({"engine": "novaact", "targets": [{"device": "desktop", "ui_kinds": ["web"]}], "session_warmup": "yes"},
                 id="warmup_not_boolean"),
])
def test_record_capability_labels_does_not_interpret_an_object_outside_the_contract(caps):
    """协议版本相同而能力对象不合本方的契约（与本机读能力自述同一处校验，engine 须是记录所在的引擎）：给 None，调用方显示 `-`。"""
    assert compose.record_capability_labels(WORKER_PROTOCOL_VERSION, caps, engine="novaact") is None


def test_ask_worker_timeout_and_non_json_are_unavailable(monkeypatch, novaact_env_cmd):
    """超时与 stdout 不是合法 JSON 归入「取不到」（WorkerUnavailableError）：plan 只对这一类降级，与「取到了、不兼容」分开
    （ADR 0036「5.」末段的三类）；两个非 job 入口同一机制，说明点名是哪个入口、超时写出时限（缺省 60 秒），输出不是 JSON 时附输出的
    开头。异常的确切类型与整句都比对。"""
    import subprocess

    def timeout(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, kw.get("timeout"))

    query = [{"keyword": None, "text": "x"}]
    monkeypatch.setattr(subprocess, "run", timeout)
    assert (outcome(compose.query_capabilities, "novaact", cli_version=_CLI),
            outcome(compose.match_deterministic, "novaact", query, cli_version=_CLI)) == (
        Raised(compose.WorkerUnavailableError, "引擎 novaact 的能力自述超时（60s）"),
        Raised(compose.WorkerUnavailableError, "引擎 novaact 的确定性 step 查询超时（60s）"))
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: _fake_caps_proc(b"Traceback (most recent call last):"))
    assert (outcome(compose.query_capabilities, "novaact", cli_version=_CLI),
            outcome(compose.match_deterministic, "novaact", query, cli_version=_CLI)) == (
        Raised(compose.WorkerUnavailableError, "引擎 novaact 的能力自述输出非 JSON：「Traceback (most recent call last):」"),
        Raised(compose.WorkerUnavailableError, "引擎 novaact 的确定性 step 查询输出非 JSON：「Traceback (most recent call last):」"))
    assert compose._CAPABILITIES_CACHE == {}


@pytest.mark.parametrize("constant", [b"NaN", b"Infinity", b"-Infinity"])
def test_non_standard_json_constants_in_worker_output_are_unavailable(monkeypatch, novaact_env_cmd, constant):
    """worker 的输出按标准 JSON 解析：NaN、Infinity、-Infinity 不属 JSON，出现在能力自述里（含不认识的键）或匹配查询的回答里，都按
    输出不是合法 JSON 归取不到（ADR 0036「5.」末段），不当作取到了的自述去核契约，也不写缓存。说明点名读到的是哪一个字面量：它落在
    截取的输出开头之后时，那一段看上去是合法的 JSON，只有这一项告诉读者哪里不是 JSON。"""
    import subprocess

    literal = constant.decode()
    named = f"（其中的 {literal} 不属标准 JSON）"
    caps = (b'{' + _OK_HEAD + b', "min_grace_s": 150, "notes": "' + b"x" * 300 + b'", "future_key": ' + constant + _OK_TAIL + b'}')
    assert constant not in caps[:200]  # 前提：字面量在截取的开头之后
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: _fake_caps_proc(caps))
    assert (outcome(compose.query_capabilities, "novaact", cli_version=_CLI), compose._CAPABILITIES_CACHE) == (
        Raised(compose.WorkerUnavailableError, f"引擎 novaact 的能力自述输出非 JSON{named}：「{caps[:200].decode()}」"), {})
    matched = []
    for answer in (constant, b"[" + constant + b"]"):
        monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: _fake_caps_proc(answer))
        matched.append(outcome(compose.match_deterministic, "novaact", [{"keyword": None, "text": "x"}], cli_version=_CLI))
    assert matched == [Raised(compose.WorkerUnavailableError, f"引擎 novaact 的确定性 step 查询输出非 JSON{named}：「{literal}」"),
                       Raised(compose.WorkerUnavailableError, f"引擎 novaact 的确定性 step 查询输出非 JSON{named}：「[{literal}]」")]


def test_output_that_is_not_json_for_other_reasons_does_not_name_a_literal(monkeypatch, novaact_env_cmd):
    """不是因为这三个字面量而读不成 JSON 时，说明只有输出的开头，不点名字面量：写成 nan、Infinite 的文本同样只是读不成 JSON。"""
    import subprocess

    got = []
    for out in (b"hello", b'{"a": nan}', b'{"a": Infinite}'):
        monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: _fake_caps_proc(out))
        got.append(outcome(compose.query_capabilities, "novaact", cli_version=_CLI))
    assert got == [Raised(compose.WorkerUnavailableError, "引擎 novaact 的能力自述输出非 JSON：「hello」"),
                   Raised(compose.WorkerUnavailableError, '引擎 novaact 的能力自述输出非 JSON：「{"a": nan}」'),
                   Raised(compose.WorkerUnavailableError, '引擎 novaact 的能力自述输出非 JSON：「{"a": Infinite}」')]


# 输出读不成时的两种说法（ADR 0037 决策 7「标准 JSON」条：说明照实写是哪一种）：解码不成的说不是 UTF-8 编码的文本，解码之后文法不对的说非 JSON
_NOT_UTF8 = "输出不是 UTF-8 编码的文本"
_NOT_JSON_SAID = "输出非 JSON"


@pytest.mark.parametrize("out, said, shown", [
    # 不是 UTF-8 的字节换成替换符；末尾的换行不进括号
    (b"\xff\xfe not utf-8\n", _NOT_UTF8, "\ufffd\ufffd not utf-8"),
    # 截取前 200 个字节、截在字符边界上：66 个三字节的汉字之后，第 67 个只截到两个字节，整个不显示，不换成替换符
    ("错".encode() * 67 + b"tail", _NOT_JSON_SAID, "错" * 66),
    # 截断处那个字节本身解不了（不是被切开的字符）：照样换成替换符
    (b"x" * 199 + b"\xff" + b"tail", _NOT_UTF8, "x" * 199 + "\ufffd"),
    # 输出本身在一个字符中间结束（没有截断）：末尾的字节解不了，换成替换符
    (b"ab\xe9\x94", _NOT_UTF8, "ab\ufffd"),
    # 括号里始终是一行：中间的换行与制表符写成看得见的转义
    (b"Traceback (most recent call last):\n\tboom\n", _NOT_JSON_SAID, "Traceback (most recent call last):\\n\\tboom"),
    # 只去末尾的换行：开头的空白与末尾的空格原样保留
    (b"  x \n", _NOT_JSON_SAID, "  x "),
    # 回车与终端控制序列不原样给出：原样给出会改写终端上已有的文字
    (b"abc\rxyz\x1b[31mred\n", _NOT_JSON_SAID, "abc\\rxyz\\x1b[31mred"),
    # 开头的 U+FEFF 看不见：写成转义，读的人看得出这份输出为什么不是合法 JSON
    (b"\xef\xbb\xbf{}\n", _NOT_JSON_SAID, "\\ufeff{}"),
    ("first\u2028second\u2029third\x85fourth".encode("utf-8"), _NOT_JSON_SAID, "first\\u2028second\\u2029third\\x85fourth"),
], ids=["not-utf-8", "cut-inside-a-character", "undecodable-byte-at-the-cut", "ends-inside-a-character", "several-lines",
        "surrounding-spaces", "carriage-return-and-escape-sequence", "byte-order-mark", "unicode-line-separators"])
def test_output_head_is_shown_as_decoded_text_in_corner_brackets(monkeypatch, novaact_env_cmd, out, said, shown):
    """输出读不成时说明里附带的开头是解码之后的文字，前后用「」括起，不是解释器的字节串写法（这一句会到使用方终端）：截取前 200 个字节、
    截在字符边界上，按 UTF-8 解码，worker 输出里解不了的字节换成替换符；括号里始终是一行，换行、制表符、别的控制字符与不显示的格式字符
    写成看得见的转义。输出不是 UTF-8 时说的是这一点、不说成非 JSON，是 UTF-8 而文法不对时说非 JSON；两种都归取不到。两个非 job 入口
    相同，异常的确切类型与整句都比对。"""
    import subprocess

    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: _fake_caps_proc(out))
    assert (outcome(compose.query_capabilities, "novaact", cli_version=_CLI),
            outcome(compose.match_deterministic, "novaact", [{"keyword": None, "text": "x"}], cli_version=_CLI)) == (
        Raised(compose.WorkerUnavailableError, f"引擎 novaact 的能力自述{said}：「{shown}」"),
        Raised(compose.WorkerUnavailableError, f"引擎 novaact 的确定性 step 查询{said}：「{shown}」"))


@pytest.mark.parametrize("answer, items, message", [
    (b"{}", 1, "引擎 novaact 的确定性 step 查询输出不是 JSON 数组"),
    (b'"x"', 1, "引擎 novaact 的确定性 step 查询输出不是 JSON 数组"),
    (b"[]", 1, "引擎 novaact 的确定性 step 查询给出 0 条回答，查询的 step 有 1 条"),
    (b"[null, null, null]", 2, "引擎 novaact 的确定性 step 查询给出 3 条回答，查询的 step 有 2 条"),
    (b'[null, "x"]', 2, "引擎 novaact 的确定性 step 查询的第 2 条回答不是 JSON 对象或 null"),
    (b"[1]", 1, "引擎 novaact 的确定性 step 查询的第 1 条回答不是 JSON 对象或 null"),
    (b"[[]]", 1, "引擎 novaact 的确定性 step 查询的第 1 条回答不是 JSON 对象或 null"),
])
def test_match_answer_not_one_object_or_null_per_step_is_out_of_contract(monkeypatch, novaact_env_cmd, answer, items, message):
    """匹配查询的回答解析得出而不是与查询的 step 逐条对应的数组（不是数组、条数不同、有一条既不是对象也不是 null）：回答取到了而不合
    约定（`WorkerAnswerError`），不属取不到，plan 据此以退出码 2 结束；说明写明是哪一处不对。"""
    import subprocess

    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: _fake_caps_proc(answer))
    assert outcome(compose.match_deterministic, "novaact", [{"keyword": None, "text": f"s{i}"} for i in range(items)],
                   cli_version=_CLI) == Raised(compose.WorkerAnswerError, message)
    assert not issubclass(compose.WorkerAnswerError, compose.WorkerUnavailableError)


@pytest.mark.parametrize("entry, problem", [
    ({"pattern": ["p"], "description": "d"}, "的 pattern 不是字符串"),
    ({"pattern": "p"}, "的 description 不是字符串"),
    ({"pattern": "p", "description": 5}, "的 description 不是字符串"),
    ({"conflict": "a"}, "的 conflict 不是字符串数组"),
    ({"conflict": ["a", 2]}, "的 conflict 不是字符串数组"),
    ({"keyword_mismatch": 3, "keywords": ["Given"]}, "的 keyword_mismatch 不是字符串"),
    ({"keyword_mismatch": "p"}, "的 keywords 不是字符串数组"),
    ({"keyword_mismatch": "p", "keywords": "Given"}, "的 keywords 不是字符串数组"),
    ({"x": 1}, "不带 pattern、conflict、keyword_mismatch 中的任何一个键"),
    ({}, "不带 pattern、conflict、keyword_mismatch 中的任何一个键"),
    # 已知键的类型不看这条回答属哪一种结果：带着合约定的 conflict，另一个已知键类型不对同样不合
    ({"conflict": ["a", "b"], "pattern": ["p"]}, "的 pattern 不是字符串"),
    ({"conflict": ["a", "b"], "description": 1}, "的 description 不是字符串"),
    ({"conflict": ["a", "b"], "keywords": "Given"}, "的 keywords 不是字符串数组"),
    ({"keyword_mismatch": "p", "keywords": ["Given"], "pattern": 7}, "的 pattern 不是字符串"),
    ({"pattern": "p", "description": "d", "conflict": "a"}, "的 conflict 不是字符串数组"),
    ({"pattern": "p", "description": "d", "keyword_mismatch": None}, "的 keyword_mismatch 不是字符串"),
])
def test_match_answer_entry_that_is_none_of_the_three_results_is_out_of_contract(monkeypatch, novaact_env_cmd, entry, problem):
    """一条回答是对象而不是三种命中结果之一（ADR 0036「4.」：命中是 pattern 与 description 两个字符串，命中多条是 conflict 字符串数组，
    关键字不符是 keyword_mismatch 字符串加 keywords 字符串数组）：回答不合约定，说明点名是第几条的哪一处。"""
    import subprocess

    answer = json.dumps([None, entry]).encode("utf-8")
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: _fake_caps_proc(answer))
    assert outcome(compose.match_deterministic, "novaact", [{"keyword": None, "text": "a"}, {"keyword": None, "text": "b"}],
                   cli_version=_CLI) == Raised(compose.WorkerAnswerError, f"引擎 novaact 的确定性 step 查询的第 2 条回答{problem}")


def test_match_answer_of_one_object_or_null_per_step_is_returned(monkeypatch, novaact_env_cmd):
    import subprocess

    answer = [None, {"pattern": "p", "description": "d"}, {"conflict": ["a", "b"]},
              {"keyword_mismatch": "p", "keywords": ["Given", "When"]},
              {"pattern": "p", "description": "d", "a_key_this_cli_does_not_know": [1]},   # 不认识的键忽略：不带出去
              {"pattern": "p", "description": "d", "requires": 1},              # requires 由命令行工具补，不取自回答
              {"conflict": ["a", "b"], "pattern": "p", "description": "d"},     # 命中多条排在前：别的结果的键不带出去
              {"keyword_mismatch": "p", "keywords": ["Given"], "pattern": "q", "description": "d"}]
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: _fake_caps_proc(json.dumps(answer).encode("utf-8")))
    got = compose.match_deterministic("novaact", [{"keyword": None, "text": f"s{i}"} for i in range(8)], cli_version=_CLI)
    assert got == [None, {"pattern": "p", "description": "d"}, {"conflict": ["a", "b"]},
                   {"keyword_mismatch": "p", "keywords": ["Given", "When"]},
                   {"pattern": "p", "description": "d"}, {"pattern": "p", "description": "d"}, {"conflict": ["a", "b"]},
                   {"keyword_mismatch": "p", "keywords": ["Given"]}]


@pytest.mark.parametrize("stderr, tail", [
    (b"boom\n", "boom"),
    (b"boom\r\n", "boom"),
    (b"boom\n\n", "boom"),
    (b"first line\nsecond line\n", "first line\nsecond line"),
    (b"boom", "boom"),
])
def test_self_describe_failure_quotes_the_worker_error_without_its_trailing_newline(monkeypatch, novaact_env_cmd,
                                                                                    stderr, tail):
    """worker 以非零退出时转述它报错的尾部，去掉末尾的换行：能力自述与匹配查询两个入口相同。转述它的各处或在它之后另起一行写成因、
    或以它结束那一行，末尾的换行留着就多出一个空行。报错有好几行时中间的换行原样保留。"""
    import subprocess

    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: _fake_caps_proc(b"", returncode=3, stderr=stderr))
    asked = outcome(compose.query_capabilities, "novaact", cli_version=_CLI)
    matched = outcome(compose.match_deterministic, "novaact", [{"keyword": None, "text": "x"}], cli_version=_CLI)
    assert (asked, asked.error.stderr_tail, matched, matched.error.stderr_tail) == (
        Raised(compose.WorkerSelfDescribeError, f"引擎 novaact 的能力自述失败（退出码 3）：{tail}"), tail,
        Raised(compose.WorkerSelfDescribeError, f"引擎 novaact 的确定性 step 查询失败（退出码 3）：{tail}"), tail)


def test_self_describe_failure_tail_keeps_the_last_characters_of_the_error_itself(monkeypatch, novaact_env_cmd):
    """尾部取报错本身的最后 400 个字符：报错之后跟着一串空行时，取到的仍是报错的文字，不是只剩空行。"""
    import subprocess

    stderr = ("x" * 1000 + "boom").encode("utf-8") + b"\n" * 500
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: _fake_caps_proc(b"", returncode=3, stderr=stderr))
    got = outcome(compose.query_capabilities, "novaact", cli_version=_CLI)
    assert (got, got.error.stderr_tail) == (
        Raised(compose.WorkerSelfDescribeError, "引擎 novaact 的能力自述失败（退出码 3）：" + "x" * 396 + "boom"), "x" * 396 + "boom")


def test_query_capabilities_accepts_keywords_declaration_and_missing_key(monkeypatch, novaact_env_cmd):
    """keywords 合契约的形态都放行：声明子集、声明全部、缺键（旧 worker，视为接受全部）——反例见上一条。"""
    import subprocess

    payload = (b'{' + _OK_HEAD + b', "min_grace_s": 150, "deterministic_steps": ['
               b'{"pattern": "a", "description": "d", "example": "e", "keywords": ["Given", "When"]}, '
               b'{"pattern": "b", "description": "d", "example": "e", "keywords": ["Given", "When", "Then"]}, '
               b'{"pattern": "c", "description": "d", "example": "e"}]' + _OK_MODEL + b'}')
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: _fake_caps_proc(payload))
    assert typed(compose.query_capabilities("novaact", cli_version=_CLI)) == {
        **_VALID_SELF_DESCRIPTION, "deterministic_steps": [
            {"pattern": "a", "description": "d", "example": "e", "keywords": ["Given", "When"]},
            {"pattern": "b", "description": "d", "example": "e", "keywords": ["Given", "When", "Then"]},
            {"pattern": "c", "description": "d", "example": "e"}]}


def test_query_capabilities_accepts_target_keys_and_keeps_unknown_requires(monkeypatch, novaact_env_cmd):
    """测试目标相关键合契约的形态都放行（ADR 0049 决策 1）：顶层多 device、设备条目带 max_session_s、step 级条目带 requires
    （取值不核：未知字符串如 "foo" 原样保留，取值集合归 worker 注册期校验）、预热键为 bool；同一 device 与 ui_kind 只是
    requires 不同的两个 step 级条目不算重复（不认识的键怎样处置见 test_self_description_with_unknown_keys_is_returned_whole）。"""
    import subprocess

    payload = (b'{' + _OK_HEAD + b', "min_grace_s": 150, "session_warmup": true, "targets": ['
               b'{"device": "desktop", "ui_kinds": ["web"]}, {"device": "android", "ui_kinds": ["web", "app"], "max_session_s": 8880}], '
               b'"deterministic_steps": [{"pattern": "a", "description": "d", "example": "e", "targets": ['
               b'{"device": "desktop", "ui_kinds": ["web"]}, {"device": "android", "ui_kinds": ["web"], "requires": ["web_context"]}, '
               b'{"device": "android", "ui_kinds": ["web"], "requires": ["foo"]}]}]' + _OK_MODEL + b'}')
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: _fake_caps_proc(payload))
    expected = {
        **_VALID_SELF_DESCRIPTION, "session_warmup": True,
        "targets": [{"device": "desktop", "ui_kinds": ["web"]}, {"device": "android", "ui_kinds": ["web", "app"], "max_session_s": 8880}],
        "deterministic_steps": [{"pattern": "a", "description": "d", "example": "e", "targets": [
            {"device": "desktop", "ui_kinds": ["web"]}, {"device": "android", "ui_kinds": ["web"], "requires": ["web_context"]},
            {"device": "android", "ui_kinds": ["web"], "requires": ["foo"]}]}]}  # 未知的 requires 原样保留
    # 合契约的回答写进缓存
    assert typed((compose.query_capabilities("novaact", cli_version=_CLI), compose._CAPABILITIES_CACHE)) == (
        expected, {("novaact", None): expected})


def _targets_payload(targets: list[dict]) -> bytes:
    return (b'{' + _OK_HEAD + b', "min_grace_s": 150, "targets": ' + json.dumps(targets).encode() + _OK_TAIL + b'}')


def test_capability_targets_accept_every_valid_target_combination(monkeypatch, novaact_env_cmd):
    """能力自述的 targets 按 core 的 VALID_TARGETS 判组合（ADR 0049 决策 1、0048 决策 1）：每个合法组合都接受，同一 device 的
    合法 ui_kind 写在一个条目里。"""
    import subprocess

    from gherkai_core.model import TARGET_DEVICES, VALID_TARGETS

    targets = [{"device": d, "ui_kinds": [k for dd, k in sorted(VALID_TARGETS) if dd == d]} for d in TARGET_DEVICES]
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: _fake_caps_proc(_targets_payload(targets)))
    assert typed(compose.query_capabilities("novaact", cli_version=_CLI)) == {**_VALID_SELF_DESCRIPTION, "targets": targets}


def _off_contract_targets() -> list[tuple[str, str]]:
    from gherkai_core.model import TARGET_DEVICES, UI_KINDS, VALID_TARGETS

    return [(d, k) for d in (*TARGET_DEVICES, "tv") for k in (*UI_KINDS, "watch") if (d, k) not in VALID_TARGETS]


@pytest.mark.parametrize("device, ui_kind", _off_contract_targets())
def test_capability_targets_reject_every_combination_outside_valid_targets(monkeypatch, novaact_env_cmd,
                                                                          device, ui_kind):
    """不在 VALID_TARGETS 里的组合（含两个维度之外的取值）不论出现在顶层还是 step 级条目里都不合契约：query_capabilities 抛
    WorkerIncompatibleError，整句点名不合的那一层 targets；不写缓存。"""
    import subprocess

    entry = [{"device": device, "ui_kinds": [ui_kind]}]
    step_level = (b'{' + _OK_HEAD + b', "min_grace_s": 150, "deterministic_steps": [{"pattern": "p", "description": "d", '
                  b'"example": "e", "targets": ' + json.dumps(entry).encode() + b'}]' + _OK_MODEL + b'}')
    for payload, item in ((_targets_payload(entry), "targets（支持的测试目标）不合测试目标的约定"),
                          (step_level, "deterministic_steps 第 1 项的 targets（有实现的测试目标）不合测试目标的约定")):
        monkeypatch.setattr(subprocess, "run", lambda cmd, payload=payload, **kw: _fake_caps_proc(payload))
        assert outcome(compose.query_capabilities, "novaact", cli_version=_CLI) == Raised(
            compose.WorkerIncompatibleError, f"引擎 novaact 的 worker 的能力自述不合 worker 协议版本 2 的约定：{item}。没有用它执行。")
        assert compose._CAPABILITIES_CACHE == {}


def test_target_defaults_follow_missing_key_semantics():
    """ADR 0049 决策 2：顶层缺 targets 不兜缺省（契约校验按不合约定拒绝，见上）；step 级缺 targets 归一为桌面网页——不是「全部目标」、
    不是「未知放行」；缺 max_session_s 即无上限（键不出现）；有键时原样取、返回的是副本。"""
    assert typed(compose.step_targets({"pattern": "p"})) == [{"device": "desktop", "ui_kinds": ["web"]}]
    caps = {"targets": [{"device": "android", "ui_kinds": ["web", "app"], "max_session_s": 8880}]}
    got = compose.worker_targets(caps)
    assert typed(got) == [{"device": "android", "ui_kinds": ["web", "app"], "max_session_s": 8880}]
    assert got is not caps["targets"] and got[0] is not caps["targets"][0]  # 返回的是副本
    assert typed(compose.worker_targets({"targets": [{"device": "desktop", "ui_kinds": ["web"]}]})) == [
        {"device": "desktop", "ui_kinds": ["web"]}]
    entry = {"targets": [{"device": "ios", "ui_kinds": ["web"], "requires": ["web_context"]}]}
    got = compose.step_targets(entry)
    assert typed(got) == [{"device": "ios", "ui_kinds": ["web"], "requires": ["web_context"]}]
    assert got[0] is not entry["targets"][0]  # 返回的是副本


def test_available_and_unsupported_targets_are_pure_set_operations():
    """交集（ADR 0049 决策 3）：按 device 匹配、ui_kinds 取交、空则丢弃；requires 原样带入；同一 device 与 ui_kind 只是 requires
    不同的两条各自保留、不合并。差集给出「声明了但不支持」的部分：整个 device 不支持则整条保留，部分 ui_kind 不支持则只剩那部分。"""
    declared = [{"device": "desktop", "ui_kinds": ["web"]},
                {"device": "android", "ui_kinds": ["web", "app"], "requires": ["web_context"]},
                {"device": "android", "ui_kinds": ["web"]},
                {"device": "ios", "ui_kinds": ["web"]}]
    only_desktop = [{"device": "desktop", "ui_kinds": ["web"]}]
    assert compose.available_targets(declared, only_desktop) == [{"device": "desktop", "ui_kinds": ["web"]}]
    assert compose.unsupported_targets(declared, only_desktop) == [
        {"device": "android", "ui_kinds": ["web", "app"], "requires": ["web_context"]},
        {"device": "android", "ui_kinds": ["web"]},
        {"device": "ios", "ui_kinds": ["web"]}]
    android_web = only_desktop + [{"device": "android", "ui_kinds": ["web"], "max_session_s": 8880}]
    assert compose.available_targets(declared, android_web) == [
        {"device": "desktop", "ui_kinds": ["web"]},
        {"device": "android", "ui_kinds": ["web"], "requires": ["web_context"]},  # web 与 app 交出 web，requires 原样
        {"device": "android", "ui_kinds": ["web"]}]  # 与上一条只差 requires：各自成条
    assert compose.unsupported_targets(declared, android_web) == [
        {"device": "android", "ui_kinds": ["app"], "requires": ["web_context"]},
        {"device": "ios", "ui_kinds": ["web"]}]
    assert compose.available_targets([], android_web) == [] and compose.unsupported_targets([], android_web) == []
    # 同 device 但界面类型无交集 → 整条丢弃；结果按声明顺序、不按 worker 顺序
    only_app = [{"device": "android", "ui_kinds": ["app"]}]
    assert compose.available_targets([{"device": "android", "ui_kinds": ["web"]}], only_app) == []
    assert compose.unsupported_targets([{"device": "android", "ui_kinds": ["web"]}], only_app) == [{"device": "android", "ui_kinds": ["web"]}]
    reversed_decl = [{"device": "ios", "ui_kinds": ["web"]}, {"device": "desktop", "ui_kinds": ["web"]}]
    both = [{"device": "desktop", "ui_kinds": ["web"]}, {"device": "ios", "ui_kinds": ["web"]}]
    assert compose.available_targets(reversed_decl, both) == [{"device": "ios", "ui_kinds": ["web"]}, {"device": "desktop", "ui_kinds": ["web"]}]


def test_query_capabilities_wrong_engine_names_the_misconfiguration(monkeypatch, novaact_env_cmd):
    """自称的引擎对不上 → 诊断点名「路径指错」并给出要查的配置项，排在协议版本核对之后（协议版本相同才看它）。它的改法是改正 worker
    路径，所以单独一句，同一份自述里别的不合项不再列出；不是协议版本不同、不加固定话。"""
    import subprocess

    payload = b'{"schema_version": 2, "engine": "midscene", "min_grace_s": -1, "deterministic_steps": [], "model_id": "m"}'
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: _fake_caps_proc(payload))
    got = outcome(compose.query_capabilities, "novaact", cli_version=_CLI)
    # 只这一句，同一份自述里别的不合项（缺 targets、下限为负）不列出。原因本身已是整句：停下的入口原样输出的整句就是它，不接「没有用它
    # 执行。」；doctor 与 list-engines 写的原因是同一句
    sentence = ("要问的是引擎 novaact 的 worker，回答的却自称 'midscene'——这个引擎的 worker 路径指错了？"
                "（检查 GHERKAI_WORKER_*_CMD）")
    assert (got, got.error.reason, got.error.reported_protocol_version, compose._CAPABILITIES_CACHE) == (
        Raised(compose.WorkerIncompatibleError, sentence), sentence, 2, {})


def test_query_capabilities_wrong_engine_in_an_otherwise_conforming_answer_raises_the_one_sentence(monkeypatch, tmp_path,
                                                                                                    novaact_env_cmd):
    """要问的是 novaact，GHERKAI_WORKER_NOVAACT_CMD 拉起的假 worker 对 --capabilities 答的自述协议版本 2、engine 写 midscene，其余各键
    合约定：query_capabilities 抛出的确切类型是 WorkerIncompatibleError（不是它的子类 WorkerProtocolMismatchError），整句是路径指错的
    那一句，不接「没有用它执行。」与固定话。"""
    import shlex

    script = tmp_path / "worker.py"
    script.write_text(f"import sys\nif sys.argv[1:] == ['--capabilities']:\n    print({json.dumps({**_VALID_SELF_DESCRIPTION, 'engine': 'midscene'})!r})\n",
                      encoding="utf-8")
    monkeypatch.setenv("GHERKAI_WORKER_NOVAACT_CMD", f"{shlex.quote(sys.executable)} {shlex.quote(str(script))}")
    assert outcome(compose.query_capabilities, "novaact", cli_version=_CLI) == Raised(
        compose.WorkerIncompatibleError,
        "要问的是引擎 novaact 的 worker，回答的却自称 'midscene'——这个引擎的 worker 路径指错了？（检查 GHERKAI_WORKER_*_CMD）")


def test_ask_worker_no_payload_entry_does_not_inherit_stdin(monkeypatch, novaact_env_cmd):
    """无 stdin 载荷的入口（`--capabilities`）显式 stdin=DEVNULL、不继承调用者 stdin：不认该 flag 的 worker 会掉进 job 模式
    读 stdin，继承来的 TTY 让它挂到超时才被判「自述超时」（诊断指错方向、还吞使用方键入）；DEVNULL 让它立刻读到空行、当场结束
    （非零退出，或以 0 退出并输出一条拒绝事件，两种结束方式见 `compose._ask_worker`），都不降级。
    `--match-steps` 有 stdin 载荷（input=…），subprocess 不许同时给 stdin，故那条不设。"""
    import subprocess

    runs = _WorkerRuns(lambda cmd: _fake_caps_proc(_caps_json() if "--capabilities" in cmd else b"[null]"))
    monkeypatch.setattr(subprocess, "run", runs)
    assert (compose.query_capabilities("novaact", cli_version=_CLI),
            compose.match_deterministic("novaact", [{"keyword": None, "text": "x"}], cli_version=_CLI), runs.calls) == (
        _VALID_SELF_DESCRIPTION, [None],
        [(["/fake/novaact-worker", "--capabilities"], _asked(({"NOVA_ACT_TIMEOUT_S": "120"}, []), stdin=subprocess.DEVNULL)),
         (["/fake/novaact-worker", "--match-steps"], _asked(({}, []), input=b'[{"keyword": null, "text": "x"}]', stdin=None))])


def test_query_capabilities_unknown_engine_raises():
    assert outcome(compose.query_capabilities, "nope", cli_version=_CLI) == Raised(
        ValueError, "未知引擎：'nope'（可用：['midscene', 'novaact']）")


def test_query_capabilities_midscene_gets_no_nova_env(monkeypatch, novaact_env_cmd):
    """NOVA_ACT_TIMEOUT_S 只注给 Nova（它是 Nova 的配置项）——Midscene 的下限由它自己的收尾预算算出。"""
    import subprocess

    runs = _WorkerRuns(lambda cmd: _fake_caps_proc(_caps_json("midscene", 31)))
    monkeypatch.setattr(subprocess, "run", runs)
    assert (compose.query_capabilities("midscene", cli_version=_CLI), runs.calls) == (
        _MIDSCENE_SELF_DESCRIPTION, [(["/fake/midscene-worker", "--capabilities"], _asked(({}, [])))])


# ---- _ask_worker：起不来的各种 OSError 都收成取不到（WorkerUnavailableError，调用点据类分叉、不冒 traceback）----
# 真起子进程（不 mock subprocess）：要验的正是 subprocess.run 在这几种情形下实际抛什么，mock 掉就验不到。

def test_ask_worker_non_executable_override_is_unavailable(monkeypatch, tmp_path):
    """env 覆写指向一个没有执行权限的文件 → subprocess 抛 PermissionError（不是 FileNotFoundError），也要收成取不到。"""
    script = tmp_path / "worker.sh"
    script.write_text("#!/bin/sh\necho '{}'\n", encoding="utf-8")
    script.chmod(0o644)
    monkeypatch.setenv("GHERKAI_WORKER_NOVAACT_CMD", str(script))
    got = outcome(compose.query_capabilities, "novaact", cli_version=_CLI)
    # 系统给的那一句按本平台的错误码与说明拼出；点名用的是哪一级的命令
    denied = f"[Errno {errno.EACCES}] {os.strerror(errno.EACCES)}: {str(script)!r}"
    assert (got, Raised.of(got.error.__cause__), compose._CAPABILITIES_CACHE) == (
        Raised(compose.WorkerUnavailableError, f"引擎 novaact 的 worker 起不来（{denied}）——用的是「env GHERKAI_WORKER_NOVAACT_CMD」，"
                                               "该命令不可执行或工作目录不可用？"),
        Raised(PermissionError, denied), {})


def test_ask_worker_cwd_not_a_directory_is_unavailable(monkeypatch, tmp_path):
    """配套的 _CWD 指向普通文件 → subprocess 抛 NotADirectoryError，同样收成取不到。"""
    import shlex

    not_a_dir = tmp_path / "plain-file"
    not_a_dir.write_text("x", encoding="utf-8")
    monkeypatch.setenv("GHERKAI_WORKER_NOVAACT_CMD", shlex.quote(sys.executable))
    monkeypatch.setenv("GHERKAI_WORKER_NOVAACT_CWD", str(not_a_dir))
    got = outcome(compose.query_capabilities, "novaact", cli_version=_CLI)
    # 系统给的那一句按本平台的错误码与说明拼出
    not_dir = f"[Errno {errno.ENOTDIR}] {os.strerror(errno.ENOTDIR)}: {str(not_a_dir)!r}"
    assert (got, Raised.of(got.error.__cause__)) == (
        Raised(compose.WorkerUnavailableError, f"引擎 novaact 的 worker 起不来（{not_dir}）——用的是「env GHERKAI_WORKER_NOVAACT_CMD」，"
                                               "该命令不可执行或工作目录不可用？"),
        Raised(NotADirectoryError, not_dir))


# ---- nova_act_timeout_s：惰性取值、坏值给产品语言的 ValueError（不在 import 时求值）----

def _bad_nova_timeout(raw: str) -> str:
    """环境变量 NOVA_ACT_TIMEOUT_S 写成 raw 时给使用者的整句（值按 Python 的 repr 引出）。"""
    return (f"环境变量 NOVA_ACT_TIMEOUT_S 须是正整数秒（单个 AI 操作的时间上界），当前值：{raw!r}。"
            "改成整数秒（如 120），或删掉它使用默认值 120。")


def test_nova_act_timeout_default_and_override(monkeypatch):
    assert compose.nova_act_timeout_s() == 120
    monkeypatch.setattr(compose, "_nova_act_timeout_cached", None)
    monkeypatch.setenv("NOVA_ACT_TIMEOUT_S", "300")
    assert compose.nova_act_timeout_s() == 300


def test_nova_act_timeout_is_cached_after_first_read(monkeypatch):
    """一个进程内只解析一次：注给 worker 的值与自述查询用的值是同一个（自述缓存不设失效的前提）。"""
    monkeypatch.setenv("NOVA_ACT_TIMEOUT_S", "200")
    assert compose.nova_act_timeout_s() == 200
    monkeypatch.setenv("NOVA_ACT_TIMEOUT_S", "500")
    assert compose.nova_act_timeout_s() == 200


@pytest.mark.parametrize("bad", ["120s", "150.5", "", "0", "-5", "abc"])
def test_nova_act_timeout_bad_value_raises_product_message(monkeypatch, bad):
    monkeypatch.setenv("NOVA_ACT_TIMEOUT_S", bad)
    assert outcome(compose.nova_act_timeout_s) == Raised(ValueError, _bad_nova_timeout(bad))
    # 坏值不进缓存：改对之后立刻生效
    monkeypatch.setenv("NOVA_ACT_TIMEOUT_S", "90")
    assert compose.nova_act_timeout_s() == 90


def test_bad_nova_act_timeout_does_not_break_import(tmp_path):
    """坏值不在 import 时抛异常：CLI 顶层 import 本模块，import 期抛异常会让 --version、plan 这些与 Nova 无关的命令也以 traceback 结束。"""
    env = {**os.environ, "NOVA_ACT_TIMEOUT_S": "120s"}
    assert process_exit([sys.executable, "-c", "import gherkai_runtime.compose"], env=env, cwd=tmp_path, timeout=60) == WorkerExit(
        0, "", "")


def test_bad_nova_act_timeout_only_disables_nova_leg(monkeypatch, midscene_env_cmd):
    """本机后端：坏值只让 Nova 引擎项变成一用即抛的占位项，Midscene 照常装配（不受影响）。"""
    monkeypatch.setenv("NOVA_ACT_TIMEOUT_S", "120s")
    engines = compose.build_engines(cli_version=None, run_id=_RUN_ID)
    assert (_assembled(engines), outcome(engines["novaact"].start_scope, object())) == ({
        "novaact": ("_UnavailableEngine", Raised(ValueError, _bad_nova_timeout("120s"))),
        "midscene": ("SubprocessEngine", _MIDSCENE_FAKE_CMD, None, ({"RUN_ID": _RUN_ID}, []), None)},
        Raised(ValueError, _bad_nova_timeout("120s")))


def test_bad_nova_act_timeout_fails_nova_capabilities_query(monkeypatch, novaact_env_cmd):
    """能力自述查询同样取这个值：用到 Nova 的本机 run 在运行前检查就以退出码 2 结束（调用点收 ValueError），不 spawn。"""
    import subprocess

    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("坏值不应 spawn worker"))
    monkeypatch.setenv("NOVA_ACT_TIMEOUT_S", "150.5")
    assert (outcome(compose.query_capabilities, "novaact", cli_version=_CLI), compose._CAPABILITIES_CACHE) == (
        Raised(ValueError, _bad_nova_timeout("150.5")), {})


def test_bad_nova_act_timeout_only_disables_nova_fargate_leg(monkeypatch):
    """云端后端同理：装配本身不抛，Nova 引擎项一用即抛，Midscene 照常构造。"""
    from gherkai_core.adapters import fargate_engine as fe

    captured: list = []
    monkeypatch.setattr(fe, "FargateEngine", lambda **kw: captured.append(kw) or "fake")
    monkeypatch.setenv("NOVA_ACT_TIMEOUT_S", "0")
    ecs, s3 = object(), object()
    engines = compose.build_fargate_engines(
        run_id="rid-1", cluster="c", events_table="e", bucket="b", report_dir="runs",
        network_config={"subnets": ["subnet-x"]}, worker_task_defs={"novaact": "arn:rev:1", "midscene": "arn:rev:2"},
        region="us-west-2", ecs=ecs, s3=s3)
    # 只构造了 Midscene 的一个，它的附加环境里没有 NOVA_ACT_TIMEOUT_S
    assert (engines["midscene"], captured, outcome(engines["novaact"].start_scope, object())) == ("fake", [{
        "ecs_client": ecs, "s3_client": s3, "run_id": "rid-1", "cluster": "c", "task_definition": "arn:rev:2",
        "network_config": {"subnets": ["subnet-x"]}, "job_s3": ("b", "runs/rid-1/jobs-in/"), "events_table_name": "e",
        "container_name": "midscene-worker", "artifact_s3": ("b", "runs/rid-1/"),
        "sdk_artifact_dir_env": {"MIDSCENE_RUN_DIR": "/tmp/gherkai-run/rid-1/midscene-run"}, "extra_env": {}, "region": "us-west-2"}],
        Raised(ValueError, _bad_nova_timeout("0")))


# ---- engine_min_grace：下限取自自述对象、复用该引擎任一份缓存（ADR 0024「引擎自报下限」）----

def test_engine_min_grace_takes_worker_self_reported_value(monkeypatch, novaact_env_cmd):
    """下限取 worker 自报值（组合根不再持任何引擎特定常量）；一份缓存都没有时**不带 steps 目录**问一次
    （下限是引擎自己的收尾预算、与使用方 step 无关）。"""
    import subprocess

    runs = _WorkerRuns(lambda cmd: _fake_caps_proc(_caps_json()))
    monkeypatch.setattr(subprocess, "run", runs)
    monkeypatch.setenv("GHERKAI_STEPS_DIR", "/host/steps")  # 弄脏宿主 env，否则下面「清掉该键」照不出来
    # 第二次走 query_capabilities 写下的缓存，只拉起一次
    assert typed((compose.engine_min_grace("novaact", cli_version=_CLI), compose.engine_min_grace("novaact", cli_version=_CLI),
                  runs.calls)) == (
        150.0, 150.0, [(["/fake/novaact-worker", "--capabilities"], _asked(({"NOVA_ACT_TIMEOUT_S": "120"}, ["GHERKAI_STEPS_DIR"])))])


def test_engine_min_grace_reuses_capabilities_asked_with_steps_dir(
        monkeypatch, novaact_env_cmd, tmp_path):
    """运行前检查带着 steps 目录问过 → 下限直接取那份缓存对象、**不再 spawn**（下限与 step 无关，故不挑目录）：
    这就是「本机 run 每引擎只 spawn 一次自述」的落点。另一引擎不共用缓存项。"""
    import subprocess

    runs = _WorkerRuns(lambda cmd: _fake_caps_proc(_caps_json("novaact", 150) if "novaact" in cmd[0] else _caps_json("midscene", 31)))
    monkeypatch.setattr(subprocess, "run", runs)
    nova = (["/fake/novaact-worker", "--capabilities"], _asked(({"GHERKAI_STEPS_DIR": f"{tmp_path}/steps", "NOVA_ACT_TIMEOUT_S": "120"}, [])))
    # run 的运行前检查那一次
    assert (compose.query_capabilities("novaact", cli_version=_CLI, steps_dir=tmp_path / "steps"), runs.calls) == (
        _VALID_SELF_DESCRIPTION, [nova])
    # 没有第二次 spawn
    assert typed((compose.engine_min_grace("novaact", cli_version=_CLI), runs.calls)) == (150.0, [nova])
    # 另一引擎不共用缓存项：不带 steps 目录问一次
    assert typed((compose.engine_min_grace("midscene", cli_version=_CLI), runs.calls)) == (
        31.0, [nova, (["/fake/midscene-worker", "--capabilities"], _asked(({}, [])))])


def test_engine_min_grace_worker_failure_fails_loud(monkeypatch, novaact_env_cmd):
    """取不到就抛（异常原样冒上去、调用点以退出码 2 结束）——**绝不回落猜的常量**：那等于 grace 默默不够、收尾被强杀。"""
    import subprocess

    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: _fake_caps_proc(b"", returncode=2))
    with pytest.raises(compose.WorkerSelfDescribeError):
        compose.engine_min_grace("novaact", cli_version=_CLI)
    assert compose._CAPABILITIES_CACHE == {}


def test_engine_min_grace_unknown_engine_raises():
    # 未知引擎在定位链的单点校验处抛（不再静默给 0.0——那会让 core 的 grace 护栏对拼错的引擎名形同废除）
    assert outcome(compose.engine_min_grace, "unknown", cli_version=_CLI) == Raised(
        ValueError, "未知引擎：'unknown'（可用：['midscene', 'novaact']）")


def test_engine_min_grace_miss_raises_worker_not_found(monkeypatch):
    """本机没定位到该引擎 worker → WorkerNotFoundError（doctor 据此跳过比对、run 据此以退出码 2 结束并带安装指引）。"""
    monkeypatch.setattr(compose.shutil, "which", lambda n: None)
    assert outcome(compose.engine_min_grace, "midscene", cli_version=_CLI) == Raised(compose.WorkerNotFoundError, _MIDSCENE_NOT_FOUND)


# ---- 命名（ADR 0033「命名：资源名由一个前缀推出」一节）：prefix + 基名推导 / task-def / container / SSM 路径 ----
def test_default_name_prefix_original_concat():
    # prefix 按原样拼接基名（分隔符由部署方负责，不带分隔符即与基名粘连；与 S3 key 前缀由 _normalize_prefix 补 / 的做法相反）
    assert names.default_name("gherkai-", "runs") == "gherkai-runs"
    assert names.default_name("prod-", "events") == "prod-events"
    assert names.default_name("nodash", "runs") == "nodashruns"  # 无分隔符 → 粘连（部署方负责）


def test_task_def_and_container_name():
    # task-def family 带 prefix、按引擎；container 名不带 prefix（随 task-def 走，避冗余）
    assert names.task_def_name("prod-", "novaact") == "prod-novaact-worker"
    assert names.task_def_name("gherkai-", "midscene") == "gherkai-midscene-worker"
    assert names.container_name("novaact") == "novaact-worker"
    assert names.container_name("midscene") == "midscene-worker"


def test_ssm_path_contains_prefix():
    # SSM 路径含 prefix：提交侧已知 prefix 直接拼路径读版本戳、worker variant 映射等，无循环依赖（ADR 0033「命名：资源名由一个前缀推出」一节）
    assert names.ssm_path("prod-", names.BACKEND_VERSION_KEY) == "/prod-backend/version"
    assert names.ssm_path("gherkai-", names.WORKER_DEFAULT_KEY) == "/gherkai-backend/worker-default"


# ---- resolve_cloud_target：入口前端的 flag/env → 由前缀推出的各资源名 + region/profile（ADR 0033「命名」一节 / 0016 决策 C）----
def test_resolve_cloud_target_derives_all_names_from_prefix(monkeypatch):
    monkeypatch.delenv("AWS_REGION", raising=False)
    t = compose.resolve_cloud_target(prefix="prod-", region="us-west-2")
    # 三 Lambda 名同源推导；detached_chain_lambdas 顺序即链上顺序（kicker→reconciler→exit-observer）
    assert (t, t.detached_chain_lambdas) == (compose.CloudTarget(
        prefix="prod-", region="us-west-2", profile=None, runs_table="prod-runs", events_table="prod-events", bucket="prod-artifacts",
        cluster="prod-cluster", kicker_lambda="prod-kicker", reconciler_lambda="prod-reconciler", exit_observer_lambda="prod-exit-observer"),
        ["prod-kicker", "prod-reconciler", "prod-exit-observer"])


def test_resolve_cloud_target_ignores_the_retired_per_resource_env_vars(monkeypatch):
    """各资源名只由 prefix 推出（ADR 0033「命名：资源名由一个前缀推出」一节）：AWS_DDB_TABLE / AWS_S3_BUCKET 设了也不起作用，
    prefix 与身份照常取自环境变量。"""
    monkeypatch.setenv("AWS_RESOURCE_PREFIX", "stage-")
    monkeypatch.setenv("AWS_DDB_TABLE", "env-runs")
    monkeypatch.setenv("AWS_S3_BUCKET", "env-bucket")
    monkeypatch.setenv("AWS_PROFILE", "env-prof")
    monkeypatch.setenv("AWS_REGION", "eu-west-1")
    assert compose.resolve_cloud_target() == _cloud_target("stage-", "eu-west-1", "env-prof")


def test_resolve_cloud_target_flags_win_over_env(monkeypatch):
    monkeypatch.setenv("AWS_RESOURCE_PREFIX", "stage-")
    monkeypatch.setenv("AWS_PROFILE", "env-prof")
    monkeypatch.setenv("AWS_REGION", "eu-west-1")
    assert compose.resolve_cloud_target(prefix="prod-", profile="flag-prof", region="ap-south-1") == _cloud_target(
        "prod-", "ap-south-1", "flag-prof")


@pytest.mark.parametrize("override", ["runs_table", "bucket", "events_table", "cluster",
                                      "config_runs_table", "config_bucket"])
def test_resolve_cloud_target_takes_no_per_resource_override(override):
    # 没有给单个资源另起名字的入口（ADR 0033「命名」一节，被拒方案「给表与桶单独起名的覆盖层」）：形参不存在，传了即 TypeError、
    # 不被静默忽略
    assert outcome(compose.resolve_cloud_target, prefix="prod-", region="us-west-2", **{override: "x"}) == Raised(
        TypeError, f"resolve_cloud_target() got an unexpected keyword argument '{override}'")


def test_resolve_cloud_target_default_prefix_when_nothing_given(monkeypatch):
    monkeypatch.delenv("AWS_REGION", raising=False)
    monkeypatch.setattr(compose, "resolve_region", lambda r, p, **kw: None)  # 不摸真 ~/.aws
    # region 与 profile 真无 → None（fail-loud，不硬编码 east）
    assert compose.resolve_cloud_target() == compose.CloudTarget(
        prefix="gherkai-", region=None, profile=None, runs_table="gherkai-runs", events_table="gherkai-events",
        bucket="gherkai-artifacts", cluster="gherkai-cluster", kicker_lambda="gherkai-kicker", reconciler_lambda="gherkai-reconciler",
        exit_observer_lambda="gherkai-exit-observer")


@pytest.mark.parametrize("flag, env, config, expected", [
    ("prod-", "stage-", "team-", ("prod-", "OPTION")),
    (None, "stage-", "team-", ("stage-", "ENVIRONMENT")),
    (None, None, "team-", ("team-", "CONFIG_FILE")),
    (None, None, None, ("gherkai-", "DEFAULT")),
    # 空字符串与没有给同样处理，落到下一层（空值怎样处理不在 ADR 0033 的取值规则之内）
    ("", "", "team-", ("team-", "CONFIG_FILE")),
    ("", None, "", ("gherkai-", "DEFAULT")),
], ids=["flag", "env", "config", "default", "empty-flag-and-env", "all-empty"])
def test_resolve_prefix_takes_the_first_layer_that_gives_a_value_and_names_it(monkeypatch, flag, env, config, expected):
    """部署前缀的取值顺序只在 `resolve_prefix` 一处：flag > AWS_RESOURCE_PREFIX > 配置文件 > 缺省，连同取自哪一层（ADR 0053 决策 2）。
    只解析、不核取值规则：不合规则的值原样交回，由入口检查。"""
    if env is None:
        monkeypatch.delenv("AWS_RESOURCE_PREFIX", raising=False)
    else:
        monkeypatch.setenv("AWS_RESOURCE_PREFIX", env)
    value, source = expected
    assert typed(compose.resolve_prefix(flag, config_prefix=config)) == typed((value, compose.PrefixSource[source]))


def test_resolve_prefix_hands_back_a_value_against_the_rule_unchanged(monkeypatch):
    monkeypatch.delenv("AWS_RESOURCE_PREFIX", raising=False)
    assert typed(compose.resolve_prefix("Prod_", config_prefix=None)) == typed(("Prod_", compose.PrefixSource.OPTION))


def test_resolve_cloud_target_takes_its_prefix_from_resolve_prefix(monkeypatch):
    # resolve_cloud_target 与入口检查判的是同一个解析值：前缀取自 resolve_prefix 给出的那一层（这里是配置文件层）
    monkeypatch.delenv("AWS_RESOURCE_PREFIX", raising=False)
    monkeypatch.setenv("AWS_REGION", "eu-west-1")
    assert compose.resolve_cloud_target(prefix="", config_prefix="team-") == _cloud_target("team-", "eu-west-1", None)


def test_is_botocore_error_classifies():
    from botocore.exceptions import ClientError

    assert typed((compose.is_botocore_error(ClientError({"Error": {"Code": "X"}}, "Op")),
                  compose.is_botocore_error(ValueError("不是云端故障")))) == (True, False)


# ---- build_fargate_engines（ADR 0033/0016 决策 A/C + 0038 显式 revision）----
_REV = {"novaact": "arn:aws:ecs:us-west-2:1:task-definition/prod-novaact-worker:7",
        "midscene": "arn:aws:ecs:us-west-2:1:task-definition/prod-midscene-worker:3"}


def test_build_fargate_engines_per_engine_taskdef_and_region_no_profile(monkeypatch):
    # 注入 fake FargateEngine 捕获构造参数（不连 AWS、不 require boto3）
    import gherkai_core.adapters.fargate_engine as fe

    class _FakeFargate:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    monkeypatch.setattr(fe, "FargateEngine", _FakeFargate)
    ecs, s3 = object(), object()
    network = {"subnets": ["subnet-x"], "securityGroups": ["sg-1"], "assignPublicIp": "ENABLED"}
    engines = compose.build_fargate_engines(
        run_id="rid-1", cluster="prod-cluster", events_table="prod-events",
        bucket="prod-artifacts", report_dir="runs", network_config=network,
        worker_task_defs=_REV, region="us-west-2", ecs=ecs, s3=s3,
    )
    # 每个引擎项的整份构造参数：
    # - **显式 revision ARN**（ADR 0038 不变量：永不传 family 名——family 取最新 ACTIVE 会被任何一次 push 劫持）；
    # - 调用方注入的句柄原样转交、本函数不另建（推进器把同一批句柄分给 store 与 engine）；region 注入、**profile 不传
    #   FargateEngine**（正确非对称，ADR 0016 决策 C）；
    # - job_s3 是 (bucket, "{report_dir}/{run_id}/jobs-in/")——**jobs-in/ 非 jobs/**（与判定明细的键分开，理由见
    #   build_fargate_engines 里 job_s3 上方的注释）；artifact_s3 = (bucket, "{report_dir}/{run_id}/")——**cloud 必注入**（否则容器盘
    #   销毁产物必丢，ADR 0029）；
    # - SDK 产物落点 env（按引擎、容器内路径）——**uploader 靠它算 run_dir，缺它 no-op 报 file://、产物丢**（实际运行暴露）；
    # - Nova act timeout **双端同源**（ADR 0024 grace 硬约束）：云端后端也须显式注入——容器不继承本地 env，缺它则 worker 落回自带
    #   字面量、调 NOVA_ACT_TIMEOUT_S 只抬高 grace 下限、改不动容器内单 act 上界；没有设环境变量时取缺省值 120。引擎特定值只给该引擎
    #   （Midscene 无可控 act timeout）。
    common = {"ecs_client": ecs, "s3_client": s3, "run_id": "rid-1", "cluster": "prod-cluster",
              "network_config": {"subnets": ["subnet-x"], "securityGroups": ["sg-1"], "assignPublicIp": "ENABLED"},
              "job_s3": ("prod-artifacts", "runs/rid-1/jobs-in/"), "events_table_name": "prod-events",
              "artifact_s3": ("prod-artifacts", "runs/rid-1/"), "region": "us-west-2"}
    assert {name: e.kwargs for name, e in engines.items()} == {
        "novaact": {**common, "task_definition": "arn:aws:ecs:us-west-2:1:task-definition/prod-novaact-worker:7",
                    "container_name": "novaact-worker",
                    "sdk_artifact_dir_env": {"NOVA_LOGS_DIR": "/tmp/gherkai-run/rid-1/nova-trajectories"},
                    "extra_env": {"NOVA_ACT_TIMEOUT_S": "120"}},
        "midscene": {**common, "task_definition": "arn:aws:ecs:us-west-2:1:task-definition/prod-midscene-worker:3",
                     "container_name": "midscene-worker",
                     "sdk_artifact_dir_env": {"MIDSCENE_RUN_DIR": "/tmp/gherkai-run/rid-1/midscene-run"}, "extra_env": {}}}
    # 推进器从 env 读出的网络配置原样转交（同一个对象）
    assert (engines["novaact"].kwargs["network_config"] is network, engines["midscene"].kwargs["network_config"] is network) == (
        True, True)


# ---- build_cloud_stores（ADR 0016 组合根注入 / 0030 决定六「云端提交记录」条的「装配」一项）----

def _fake_store_ctors(monkeypatch) -> dict:
    """把 build_cloud_stores 用的四个 adapter 换成只记构造参数的 fake（不 require boto3、不连 AWS）。"""
    import gherkai_core.adapters.report_store.s3 as _rp
    import gherkai_core.adapters.result_store.s3 as _rs
    import gherkai_core.adapters.run_store.ddb as _ddb
    import gherkai_core.adapters.run_store.jobs_object as _jo
    seen: dict = {}

    def _rec(name):
        def _ctor(*args, **kwargs):
            seen[name] = (args, kwargs)
            return f"<{name}>"
        return _ctor

    monkeypatch.setattr(_jo, "S3JobsObjects", _rec("jobs_objects"))
    monkeypatch.setattr(_ddb, "DynamoDBRunStore", _rec("run_store"))
    monkeypatch.setattr(_rs, "S3ResultStore", _rec("result_store"))
    monkeypatch.setattr(_rp, "S3ReportStore", _rec("report_store"))
    return seen


def test_build_cloud_stores_uses_injected_handles_without_building_clients(monkeypatch):
    """注入 ddb_table/s3 → 原样喂给 store，绝不另建 client（Lambda 组合根靠这条复用它已建的那批句柄，
    而不是手工重造这套装配——重造那份的报告前缀规范化与 jobs 对象存取的装配会各自漂）。"""
    seen = _fake_store_ctors(monkeypatch)

    def _boom(*a, **kw):
        raise AssertionError("注入句柄后不该再建 client")

    monkeypatch.setattr(compose, "_make_ddb_table", _boom)
    monkeypatch.setattr(compose, "_make_s3_client", _boom)
    ddb_table, s3 = object(), object()
    stores = compose.build_cloud_stores(
        table="prod-runs", bucket="prod-artifacts", prefix="reports", region="us-west-2",
        ddb_table=ddb_table, s3=s3)

    # 只返回三层 store：前台 run 只有本机后端（ADR 0016 决策 A），云端没有 artifacts 落点工厂的使用方。DDB 吃注入的 resource.Table，
    # 不另建；三个 S3 件套共享注入的那**一个** client（喂错句柄类型运行时才 AttributeError，ADR 0016）。判定明细与报告用规范化之后的
    # 报告前缀（"reports" → "reports/"，避粘连 key）；jobs 对象用同一个产物桶、键在命名真源的定义前缀下，不用报告前缀。RunStore 带
    # jobs 对象的存取：本函数的调用方都要建 run 或读整份运行定义。不带 listing 时不注入列举用的索引名、不做索引就绪检查：列举只经
    # 先过检查的装配路径（ADR 0041 决策七「索引就绪判据」）
    assert (stores, seen) == (("<run_store>", "<result_store>", "<report_store>"), {
        "jobs_objects": ((s3, "prod-artifacts", "definitions/"), {}),
        "run_store": ((ddb_table,), {"jobs_objects": "<jobs_objects>", "detached": False, "list_index_name": None}),
        "result_store": ((s3, "prod-artifacts", "reports/"), {}),
        "report_store": ((s3, "prod-artifacts", "reports/"), {})})


def test_build_cloud_stores_with_listing_checks_the_index_before_injecting_its_name(monkeypatch):
    """listing=True（不给 run 标识的云端 settle-runs）：先过与 list-runs 相同的索引就绪检查，再注入列举索引名；检查不过即抛、不装配。"""
    seen = _fake_store_ctors(monkeypatch)
    checked: list = []
    monkeypatch.setattr(compose, "check_run_list_index", lambda table: checked.append(table))
    ddb_table, s3 = object(), object()
    # 能列举的 store 与不列举的一样带 jobs 对象的存取（不给 run 标识的 settle-runs 处置时读整份运行定义），另带列举索引名；报告前缀
    # 不给时规范化成空串
    assert (compose.build_cloud_stores(table="prod-runs", bucket="prod-artifacts", ddb_table=ddb_table, s3=s3, listing=True),
            checked, seen) == (("<run_store>", "<result_store>", "<report_store>"), [ddb_table], {
        "jobs_objects": ((s3, "prod-artifacts", "definitions/"), {}),
        "run_store": ((ddb_table,), {"jobs_objects": "<jobs_objects>", "detached": False,
                                     "list_index_name": "status_group-run_id-index"}),
        "result_store": ((s3, "prod-artifacts", ""), {}),
        "report_store": ((s3, "prod-artifacts", ""), {})})

    def not_ready(table):
        raise compose.RunListIndexUnavailable(status="CREATING", table="prod-runs", index=names.RUNS_STATUS_GROUP_GSI)

    monkeypatch.setattr(compose, "check_run_list_index", not_ready)
    seen.clear()
    # 三个 store 都没有装配：检查之前只建了 jobs 对象的存取
    assert (outcome(compose.build_cloud_stores, table="prod-runs", bucket="prod-artifacts", ddb_table=ddb_table, s3=s3,
                    listing=True), seen) == (
        Raised(compose.RunListIndexUnavailable, "runs 表 prod-runs 的索引 status_group-run_id-index 不能查询（状态 CREATING）"),
        {"jobs_objects": ((s3, "prod-artifacts", "definitions/"), {})})


def test_definitions_prefix_is_the_fixed_name_at_the_bucket_root():
    """定义前缀的名字是定下的 `definitions/`（ADR 0030 决定六「云端提交记录」条）：在桶根下、带结尾的分隔符。core 的测试不 import
    命名真源、写的是同一个字面量，这里核两者一致。"""
    assert names.DEFINITIONS_PREFIX == "definitions/"


def test_build_cloud_stores_builds_handles_when_not_injected(monkeypatch):
    """不注入则走 _make_* 钩子惰性建（table/region/profile 照传）——注入是可选口子、不改默认路径。"""
    seen = _fake_store_ctors(monkeypatch)
    made = {}
    monkeypatch.setattr(compose, "_make_ddb_table",
                        lambda table, *, region, profile: made.setdefault("ddb", (table, region, profile)))
    monkeypatch.setattr(compose, "_make_s3_client",
                        lambda *, region, profile: made.setdefault("s3", (region, profile)))
    stores = compose.build_cloud_stores(table="prod-runs", bucket="prod-artifacts", prefix="reports",
                                        region="us-west-2", profile="myprof", detached=True)

    # 建出来的句柄就是喂进去的那个（替身建出的句柄是它收到的参数）；submit 方式标记透传（ADR 0034）
    ddb, s3 = ("prod-runs", "us-west-2", "myprof"), ("us-west-2", "myprof")
    assert typed((stores, made, seen)) == (("<run_store>", "<result_store>", "<report_store>"), {"ddb": ddb, "s3": s3}, {
        "jobs_objects": ((s3, "prod-artifacts", "definitions/"), {}),
        "run_store": ((ddb,), {"jobs_objects": "<jobs_objects>", "detached": True, "list_index_name": None}),
        "result_store": ((s3, "prod-artifacts", "reports/"), {}),
        "report_store": ((s3, "prod-artifacts", "reports/"), {})})


# ---- 判定存储的装配（ADR 0030 决定三「保存明细失败」条）：本机推进器套保存重试，云端不套 ----

def _job_result(scope_id: str):
    from gherkai_core.model import Job, JobResult, Status

    return JobResult(job=Job(scope_id=scope_id, scope_name=scope_id, engine="novaact", scenarios=(), timeout_s=60.0),
                     status=Status.PASSED)


def test_local_result_store_is_the_file_store_wrapped_with_save_retries(tmp_path: Path):
    """本机的装配入口给出带保存重试的判定存储，被包住的是 report_dir 下的本机文件存储：经它存下的一份，另起一个本机文件存储按同一个
    标识读得回，文件名只由标识构成。重试本身的次数与间隔由判定存储自己的单测覆盖。"""
    from gherkai_core.adapters.result_store.local import LocalResultStore
    from gherkai_core.adapters.result_store.retrying import RetryingResultStore

    store = compose.local_result_store(tmp_path)
    jr = _job_result("features/a.feature:3")
    store.save_job_result("run-1", "0123456789abcdef", jr)
    # 报告目录下只多出这一份、文件名只由标识构成（整份快照，明细按记录读成值）；另起的本机文件存储读得回，经它读也原样转交
    snapshot = {name: json_doc(entry.data.decode("utf-8"), end="") if name.endswith(".json") else entry
                for name, entry in tree(tmp_path).items()}
    assert (type(store), snapshot, LocalResultStore(tmp_path).load_job_result("run-1", "0123456789abcdef"),
            store.load_job_result("run-1", "0123456789abcdef")) == (
        RetryingResultStore,
        {".": Dir(), "run-1": Dir(), "run-1/jobs": Dir(), "run-1/jobs/0123456789abcdef.json": {
            "job": {"scope_id": "features/a.feature:3", "scope_name": "features/a.feature:3", "engine": "novaact", "scenarios": [],
                    "assertion_votes": 1, "timeout_s": 60.0, "target": {"device": "desktop", "ui_kind": "web"},
                    "device_request": None},
            "status": "passed", "duration_ms": None, "total_tokens": None, "total_time_worked_s": None, "session_id": None,
            "error_type": None, "message": None, "report_refs": [], "scenarios": []}},
        jr, jr)


def test_build_local_stores_takes_the_result_store_from_the_single_local_entry(tmp_path: Path, monkeypatch):
    """前台 run 与本机查询命令的装配（`build_local_stores`）经 `local_result_store` 取判定存储、不另造一份：换掉那个入口，这里
    拿到的就是换上的那一个，入参是 report_dir。后台推进进程那一侧（`detached.assemble_local_run`）同样经它，
    见 runtime 的推进进程用例；两侧都经同一入口，保存重试才对两种推进器一致。不换时拿到的是带重试的那一种。"""
    assert [type(part).__name__ for part in compose.build_local_stores(report_dir=tmp_path)] == [
        "LocalRunStore", "RetryingResultStore", "LocalReportStore", "function"]
    seen: list = []
    sentinel = object()
    monkeypatch.setattr(compose, "local_result_store", lambda root: seen.append(root) or sentinel)
    _run_store, result_store, _report_store, _make = compose.build_local_stores(report_dir=str(tmp_path))
    assert result_store is sentinel and seen == [tmp_path]


# ---- 本机建 run 的生命期锁：持有者由组合根交给 RunStore（ADR 0030 决定四「持锁的描述符交给注入的持有者」条，ADR 0054 决策三）----

def _local_run(run_id: str):
    """一个单 job 的运行定义与它的初始运行态。"""
    from gherkai_core.model import Job, JobState, RunMeta, RunState, Scenario, Status, Step

    job = Job(scope_id="a", scope_name="a", engine="midscene", timeout_s=300.0,
              scenarios=(Scenario(id="a:1", name="sc", steps=(Step(0, "Given", "x"),)),))
    meta = RunMeta(run_id=run_id, created_at="t0", jobs=(job,), deadline_at="2999-01-01T00:00:00+00:00",
                   worker_protocol_version=WORKER_PROTOCOL_VERSION)
    return meta, RunState(run_id=run_id, status=Status.PENDING, jobs={"a": JobState("a", Status.PENDING)}, started_at="t0")


def _try_lock_by_name(path: Path) -> run_dir.LockState:
    """按名字另开一次目录、不阻塞地取排他锁，随即关闭这次打开（拿到的锁随之放开）。"""
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        return run_dir.try_lock(fd).state
    finally:
        os.close(fd)


@pytest.mark.parametrize("detached", [False, True])
def test_build_local_stores_hands_the_lock_holder_to_the_run_store(tmp_path: Path, lock_holder, detached):
    """build_local_stores 把 lock_holder 原样交给 RunStore：建 run 之后报告目录下只有这个 run 的目录；持锁的描述符在交进去的那个
    持有者手里，打开的正是这个 run 目录（同一个 inode），另开一次取锁得到「已被持有」；持有者关掉它之后即拿得到，所以锁只在这一个
    描述符上。detached 与它一起原样交给 RunStore：带它建的 run 的运行态带后台执行标记。"""
    root = tmp_path / "reports"
    run_store = compose.build_local_stores(report_dir=root, detached=detached, lock_holder=lock_holder)[0]
    run_store.create_run(*_local_run("r1"))

    # 报告目录的整份快照，两份记录按记录读成值：后台执行时运行态另带 detached 标记
    assert {name: json_doc(entry.data.decode("utf-8"), end="") if name.endswith(".json") else entry
            for name, entry in tree(root).items()} == {
        ".": Dir(), "r1": Dir(),
        "r1/run_meta.json": {
            "schema_version": 2, "cli_version": None, "worker_protocol_version": WORKER_PROTOCOL_VERSION, "run_id": "r1",
            "created_at": "t0", "deadline_at": "2999-01-01T00:00:00+00:00",
            "jobs": [{"scope_id": "a", "scope_name": "a", "engine": "midscene",
                      "scenarios": [{"id": "a:1", "name": "sc", "steps": [{"index": 0, "keyword": "Given", "text": "x"}]}],
                      "assertion_votes": 1, "timeout_s": 300.0, "target": {"device": "desktop", "ui_kind": "web"},
                      "device_request": None}],
            "extra_http_headers": None, "max_concurrency": None, "steps_dir": None, "worker_variant": None,
            "worker_task_defs": None, "session_warmup_url": None},
        "r1/run_state.json": {
            **({"detached": True} if detached else {}), "run_id": "r1", "status": "pending", "started_at": "t0", "claim_count": 0,
            "jobs": [{"scope_id": "a", "status": "pending", "session_id": None}]}}
    [fd] = lock_holder.fds
    held, named = os.fstat(fd), os.stat(root / "r1")
    assert (held.st_dev, held.st_ino) == (named.st_dev, named.st_ino)
    assert _try_lock_by_name(root / "r1") is run_dir.LockState.HELD
    lock_holder.close_all()
    assert _try_lock_by_name(root / "r1") is run_dir.LockState.ACQUIRED


def test_build_local_stores_without_a_lock_holder_gives_a_run_store_that_cannot_create_runs(tmp_path: Path):
    """查询命令的装配不传持有者：拿到的 RunStore 调 create_run 即 RuntimeError，什么都不建（报告目录也不建）；读面照常。"""
    root = tmp_path / "reports"
    run_store = compose.build_local_stores(report_dir=root)[0]
    assert (outcome(run_store.create_run, *_local_run("r1")), tree(tmp_path)) == (
        Raised(RuntimeError, "这个 LocalRunStore 没有注入锁的持有者，不能建 run：只有推进 run 的进程构造带持有者的 store"), {".": Dir()})
    assert run_store.load_run_state("r1") is None


# 建 run 的子进程：照前台 run 与后台推进进程的装配，经 build_local_stores 带 process_lock_holder() 建 run；随后丢掉 store 与持有者
# 的全部引用、做一次垃圾回收，再把就绪消息原子写进 ready 文件，等着被杀。只用 ASCII，参数经一个 JSON 串传入
_HOLDING_CREATOR = r"""
import gc, json, os, sys, time
from gherkai_core.model import Job, JobState, RunMeta, RunState, Scenario, Status, Step
from gherkai_core.wire import WORKER_PROTOCOL_VERSION
from gherkai_runtime import compose
a = json.loads(sys.argv[1])
job = Job(scope_id="a", scope_name="a", engine="midscene", timeout_s=300.0,
          scenarios=(Scenario(id="a:1", name="sc", steps=(Step(0, "Given", "x"),)),))
meta = RunMeta(run_id="r1", created_at="t0", jobs=(job,), deadline_at="2999-01-01T00:00:00+00:00",
               worker_protocol_version=WORKER_PROTOCOL_VERSION)
state = RunState(run_id="r1", status=Status.PENDING, jobs={"a": JobState("a", Status.PENDING)}, started_at="t0")
stores = compose.build_local_stores(report_dir=a["root"], detached=True, lock_holder=compose.process_lock_holder())
stores[0].create_run(meta, state)
del stores
gc.collect()
with open(a["ready"] + ".tmp", "w") as f:
    f.write("ready")
os.replace(a["ready"] + ".tmp", a["ready"])
time.sleep(120)
"""


@pytest.mark.real_filesystem
def test_a_run_created_with_the_process_lock_holder_stays_locked_until_the_process_exits(tmp_path: Path):
    """process_lock_holder 给的持有者持锁到进程退出（ADR 0054 决策三「谁在何时拿」）：真实子进程经 build_local_stores 带它建 run，
    丢掉 store 与持有者的全部引用、做过垃圾回收之后，另一个进程按 run 目录的名字试拿仍得到「已被持有」，子进程被暂停期间也一样；
    子进程被 SIGKILL、回收之后 2 秒内即拿得到。子进程用宿主真实的文件系统类型做边界检查。"""
    root, ready = tmp_path / "reports", tmp_path / "ready"
    with running_process([sys.executable, "-I", "-c", _HOLDING_CREATOR, json.dumps({"root": str(root), "ready": str(ready)})]) as proc:
        wait_for_path(ready, timeout=30)
        assert os.listdir(root) == ["r1"]
        assert _try_lock_by_name(root / "r1") is run_dir.LockState.HELD
        proc.send(signal.SIGSTOP)
        _, status = os.waitpid(proc.pid, os.WUNTRACED)
        assert os.WIFSTOPPED(status)
        assert _try_lock_by_name(root / "r1") is run_dir.LockState.HELD
        proc.send(signal.SIGKILL)
        got = proc.wait()
    assert got == WorkerExit(-signal.SIGKILL, "", "")
    deadline = time.monotonic() + 2.0
    while _try_lock_by_name(root / "r1") is not run_dir.LockState.ACQUIRED:
        assert time.monotonic() < deadline, "建 run 的进程被杀之后 2 秒内仍拿不到锁"
        time.sleep(0.01)


def test_build_cloud_stores_gives_the_bare_s3_result_store_without_save_retries():
    """云端的组合根不套保存重试：判定存储就是 S3 adapter 本身。锁住「云端不在进程内重试」：保存失败让推进器的这次调用失败，由流的
    重试或之后的触发再做；套上重试会让 Lambda 在一次调用里等待。不连 AWS：注入的句柄只被保存、不被调用。"""
    from gherkai_core.adapters.result_store.s3 import S3ResultStore

    _run_store, result_store, _report_store = compose.build_cloud_stores(
        table="prod-runs", bucket="prod-artifacts", prefix="reports", ddb_table=object(), s3=object())
    assert type(result_store) is S3ResultStore  # 不是任何包装（含保存重试的那一层）


# ---- list-runs 的云端装配（ADR 0041 决策七）：索引就绪检查在装配路径上，DescribeTable 用 moto 模拟响应 ----

def _moto_runs_table(*, with_list_index: bool):
    """moto 下建一张 runs 表（主键 run_id 与 item_type，与部署侧的键结构相同）：with_list_index 决定有没有列举用的状态分组索引，
    没有时表上不带任何索引。"""
    import boto3
    index_args = {}
    if with_list_index:
        index_args["GlobalSecondaryIndexes"] = [{
            "IndexName": names.RUNS_STATUS_GROUP_GSI,
            "KeySchema": [{"AttributeName": names.STATE_STATUS_GROUP_ATTR, "KeyType": "HASH"},
                          {"AttributeName": "run_id", "KeyType": "RANGE"}],
            "Projection": {"ProjectionType": "INCLUDE", "NonKeyAttributes": [names.STATE_WORKER_TASK_DEF_ARNS_ATTR]}}]
    ddb = boto3.resource("dynamodb", region_name="us-east-1")
    return ddb.create_table(
        TableName="vfy-runs", BillingMode="PAY_PER_REQUEST",
        KeySchema=[{"AttributeName": "run_id", "KeyType": "HASH"}, {"AttributeName": "item_type", "KeyType": "RANGE"}],
        AttributeDefinitions=[{"AttributeName": a, "AttributeType": "S"} for a in (
            "run_id", "item_type", *((names.STATE_STATUS_GROUP_ATTR,) if with_list_index else ()))],
        **index_args)


# 没有 jobs 对象存取的 RunStore 建 run 或读整份运行定义时的那一句（装配缺失）
_NO_JOBS_OBJECTS = ("本进程的 RunStore 没有配置提交记录里 job 列表的存取，建不了 run、也读不了整份提交记录"
                    "（配置缺失：起 RunStore 的地方须注入 jobs_objects）")


@pytest.mark.parametrize("with_list_index", [True, False])
def test_build_cloud_run_list_store_checks_the_index_before_assembling(with_list_index, monkeypatch):
    """索引就绪（moto 建出的 GSI 为 ACTIVE）才装配出能列举的 store；索引缺失抛产品语言的整句、点名表与索引，不装配。
    只读命令不起 S3 client。"""
    from moto import mock_aws

    for k, v in (("AWS_ACCESS_KEY_ID", "testing"), ("AWS_SECRET_ACCESS_KEY", "testing"), ("AWS_DEFAULT_REGION", "us-east-1")):
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(compose, "_make_s3_client", lambda **kw: pytest.fail("清单不该起 S3 client"))
    with mock_aws():
        table = _moto_runs_table(with_list_index=with_list_index)
        if not with_list_index:
            assert outcome(compose.build_cloud_run_list_store, table="vfy-runs", ddb_table=table) == Raised(
                compose.RunListIndexUnavailable, "runs 表 vfy-runs 的索引 status_group-run_id-index 不能查询（不存在）")
            return
        from gherkai_core.model import Status

        store = compose.build_cloud_run_list_store(table="vfy-runs", ddb_table=table)
        assert store.list_runs([Status.PENDING, Status.RUNNING], limit=None) == []  # 注入了索引名：能对它 Query
        # 注入的是状态分组索引：另一方建一个非终态 run，经 live 分组找得到
        import boto3

        from gherkai_core.adapters.run_store.ddb import DynamoDBRunStore
        from gherkai_core.adapters.run_store.jobs_object import S3JobsObjects
        from gherkai_core.model import Job, JobState, RunMeta, RunState, Scenario, Step

        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket="vfy-artifacts")
        writer = DynamoDBRunStore(table, jobs_objects=S3JobsObjects(s3, "vfy-artifacts", names.DEFINITIONS_PREFIX))
        job = Job(scope_id="a", scope_name="a", engine="novaact", timeout_s=300.0,
                  scenarios=(Scenario(id="a:1", name="s", steps=(Step(index=0, keyword="Given", text="x"),)),))
        meta = RunMeta(run_id="r1", created_at="2026-07-01T00:00:00Z", jobs=(job,), deadline_at="2026-01-01T01:00:00+00:00",
                       worker_protocol_version=WORKER_PROTOCOL_VERSION)
        initial = RunState(run_id="r1", status=Status.RUNNING, jobs={"a": JobState("a", Status.RUNNING)})
        writer.create_run(meta, initial)
        from datetime import datetime, timezone

        from gherkai_core.model import RunListing
        assert typed(store.list_runs([Status.RUNNING], limit=None)) == [RunListing(
            run_id="r1", status=Status.RUNNING,
            state=RunState(run_id="r1", status=Status.RUNNING, jobs={"a": JobState(
                scope_id="a", status=Status.RUNNING, session_id=None, claimed_at=None, result_id=None, message=None)},
                started_at=None, ended_at=None, high_water_mark=None, message=None, claim_count=0),
            detached=False, header=(2, None), deadline_at=datetime(2026, 1, 1, 1, 0, tzinfo=timezone.utc))]
        # 清单用的 store 只读头：没有 jobs 对象的存取，建 run 与读整份运行定义都报装配缺失
        assert (outcome(store.create_run, dataclasses.replace(meta, run_id="r2"), dataclasses.replace(initial, run_id="r2")),
                outcome(store.load_run_meta, "r1")) == (Raised(RuntimeError, _NO_JOBS_OBJECTS), Raised(RuntimeError, _NO_JOBS_OBJECTS))


def _describe_only_table(table_desc):
    """只有 DescribeTable 的 runs 表替身：describe 结果恒为 {"Table": table_desc}。"""
    from types import SimpleNamespace

    def describe_table(*, TableName):
        return {"Table": table_desc}

    return SimpleNamespace(name="t", meta=SimpleNamespace(client=SimpleNamespace(describe_table=describe_table)))


@pytest.mark.parametrize("status, ok", [("ACTIVE", True), ("UPDATING", True), ("CREATING", False), ("DELETING", False),
                                        ("SOMETHING_NEW", False)])
def test_check_run_list_index_lets_active_and_updating_through(status, ok):
    """判据取自 DescribeTable 里状态分组索引的 IndexStatus：ACTIVE 与 UPDATING 放行，建立中、删除中与不认识的状态都拦下。
    清单里排在前面的另一个索引状态与它相反，判定只看状态分组索引、不被它顶替。索引缺失的情形见下一个用例。"""
    other = "CREATING" if ok else "ACTIVE"
    table = _describe_only_table({"GlobalSecondaryIndexes": [
        {"IndexName": "other-index", "IndexStatus": other},
        {"IndexName": names.RUNS_STATUS_GROUP_GSI, "IndexStatus": status}]})
    assert outcome(compose.check_run_list_index, table) == (
        None if ok else Raised(compose.RunListIndexUnavailable, f"runs 表 t 的索引 status_group-run_id-index 不能查询（状态 {status}）"))


@pytest.mark.parametrize("table_desc, state", [
    ({}, compose.RunListIndexState(present=False, status=None)),
    ({"GlobalSecondaryIndexes": [{"IndexName": "other-index", "IndexStatus": "ACTIVE"}]},
     compose.RunListIndexState(present=False, status=None)),
    ({"GlobalSecondaryIndexes": [{"IndexName": names.RUNS_STATUS_GROUP_GSI}]},
     compose.RunListIndexState(present=True, status=None)),
    ({"GlobalSecondaryIndexes": [{"IndexName": "other-index", "IndexStatus": "CREATING"},
                                 {"IndexName": names.RUNS_STATUS_GROUP_GSI, "IndexStatus": "DELETING"}]},
     compose.RunListIndexState(present=True, status="DELETING")),
], ids=["no-index-list", "only-other-index", "index-without-status", "deleting-after-another"])
def test_describe_run_list_index_tells_a_missing_index_from_one_without_a_status(table_desc, state):
    """读索引的命令共用的那一份读法：表上没有状态分组索引（另一个索引顶替不了它）与索引在而没有给出状态是两种结果，后者照样不能查询。
    `deploy` 数未结束的 run 据此把前者归为数不出、后者归为计数失败（ADR 0037 决策 7「`deploy` 入口的检查」）。"""
    got = compose.describe_run_list_index(_describe_only_table(table_desc).meta.client, "t")
    assert got == state and got.queryable is False
    with pytest.raises(compose.RunListIndexUnavailable) as exc:
        compose.check_run_list_index(_describe_only_table(table_desc))
    assert exc.value.status == state.status


@pytest.mark.parametrize("table_desc", [
    {},  # 表上没有任何索引：DescribeTable 的响应里没有索引清单这个字段
    {"GlobalSecondaryIndexes": [{"IndexName": "other-index", "IndexStatus": "ACTIVE"}]},  # 只有另一个 ACTIVE 的索引
], ids=["no-index-list", "only-other-index-active"])
def test_check_run_list_index_reports_missing_index_even_when_another_index_is_active(table_desc):
    """状态分组索引不在表上时一律按缺失报告，表上另有 ACTIVE 的索引也不能顶替它放行。"""
    got = outcome(compose.check_run_list_index, _describe_only_table(table_desc))
    assert (got, got.error.status, got.error.index) == (
        Raised(compose.RunListIndexUnavailable, "runs 表 t 的索引 status_group-run_id-index 不能查询（不存在）"), None,
        "status_group-run_id-index")


# 请部署方重新部署的那一句：命令带与这套云端后端对应的部署 provider 名，与给出说明的那条命令解析出的前缀、region 与 profile，值里有空格时
# 加引号、以连字符开头时写成 `--选项=值`。每项是（解析出的 profile，句中的部署命令）
_REDEPLOY_COMMANDS = {
    "with-profile": ("-ops", "gherkai deploy --provider aws --prefix 'my stage-' --region eu-west-1 --profile=-ops …"),
    "without-profile": (None, "gherkai deploy --provider aws --prefix 'my stage-' --region eu-west-1 …"),
}


@pytest.mark.parametrize("profile_case", list(_REDEPLOY_COMMANDS))
@pytest.mark.parametrize("status, expected, fact", [
    (None, "云端后端还没有 run 清单索引，不能列出 run。请部署方重新执行 {deploy}。", "不存在"),
    ("CREATING", "云端后端的 run 清单索引还在建立，暂时不能列出 run。请稍后重试；长时间仍是这样时，请部署方检查索引的建立进度。",
     "状态 CREATING"),
    ("DELETING", "云端后端的 run 清单索引正在被删除，不能列出 run。请部署方重新执行 {deploy}。", "状态 DELETING"),
    ("BACKFILLING", "云端后端的 run 清单索引当前不能查询（状态 BACKFILLING）。请稍后重试；若重试后仍无法查询，请部署方重新执行 {deploy}。",
     "状态 BACKFILLING"),
], ids=["missing", "creating", "deleting", "other"])
def test_run_list_index_message_names_the_table_and_the_deploy_command_for_this_backend(status, expected, fact, profile_case):
    """索引缺失或不能查询时给使用方的整句：说明发生了什么，点名表与索引；请部署方重新部署的三种状态里，给出的部署命令带部署 provider
    名与给出说明的那条命令解析出的前缀、region 与 profile（ADR 0041 决策六「照抄的部署命令」），没有解析出 profile 时不带；索引还在
    建立的不请人重新部署。整句逐字比：只比开头、结尾与关键词，照不出插在中间、换了说法的重新部署。异常自身的文本只陈述事实，不带出路。"""
    profile, deploy = _REDEPLOY_COMMANDS[profile_case]
    error = compose.RunListIndexUnavailable(status=status, table="my stage-runs", index=names.RUNS_STATUS_GROUP_GSI)
    said = error.message(prefix="my stage-", region="eu-west-1", profile=profile)
    assert (said, str(error)) == (f"{expected.format(deploy=deploy)}（表 my stage-runs，索引 status_group-run_id-index）",
                                  f"runs 表 my stage-runs 的索引 status_group-run_id-index 不能查询（{fact}）")


@pytest.mark.parametrize("report_dir, reserved", [
    ("definitions", "definitions"), ("definitions/", "definitions"), ("definitions/x", "definitions"),
    ("definitions//x/", "definitions"), ("apps", "apps"), ("apps/y", "apps"),
    ("reports", None), ("definitionsX", None), ("appsy", None), ("/definitions", None), ("reports/definitions", None),
    ("reports/../definitions", None), ("", None),
])
def test_reserved_prefix_of_matches_after_separator_normalization(report_dir, reserved):
    """报告前缀规范化之后等于保留前缀或落在其下才算重叠（ADR 0033「资源清单」3.）；S3 的键不做路径解析，只按字符串前缀判。"""
    assert compose.reserved_prefix_of(report_dir) == reserved


def test_reserved_prefixes_are_the_two_named_constants():
    assert names.RESERVED_BUCKET_PREFIXES == (names.DEFINITIONS_PREFIX, names.APP_OBJECT_PREFIX) == ("definitions/", "apps/")


def test_run_list_locations_are_the_single_source_of_the_list_runs_top_level_keys(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert compose.local_run_list_location("reports") == {"backend": "local", "report_dir": str((tmp_path / "reports").resolve())}
    assert compose.cloud_run_list_location(prefix="p-", region="us-east-1", table="p-runs") == {
        "backend": "cloud", "prefix": "p-", "region": "us-east-1", "ddb_table": "p-runs"}


# ---- preflight_cloud_resources（ADR 0033）：探资源存在性、缺则点名 prefix ----
class _FakeDdbClient:
    def __init__(self, existing):
        self._existing = existing
    def describe_table(self, TableName):
        if TableName not in self._existing:
            from botocore.exceptions import ClientError
            raise ClientError({"Error": {"Code": "ResourceNotFoundException", "Message": "x"}}, "DescribeTable")
        return {"Table": {"TableName": TableName}}


class _FakeEcsClient:
    """ECS 替身：不存在的 cluster 与真实服务一样不抛错，放进 failures、clusters 为空；描述不存在的 task definition family 得到
    ClientException（真实 ECS 的错误码），列举 ACTIVE revision 时只列出 `task_defs` 里的 family。"""

    def __init__(self, active, task_defs=(), *, inactive=()):
        self._active = set(active)
        self._inactive = set(inactive)
        self._task_defs = set(task_defs)
        self.listed: list[str] = []

    def describe_clusters(self, clusters):
        found = [{"clusterName": c, "status": "ACTIVE" if c in self._active else "INACTIVE"}
                 for c in clusters if c in self._active | self._inactive]
        return {"clusters": found,
                "failures": [{"arn": c, "reason": "MISSING"} for c in clusters if c not in self._active | self._inactive]}

    def describe_task_definition(self, taskDefinition):
        if taskDefinition not in self._task_defs:
            from botocore.exceptions import ClientError
            raise ClientError({"Error": {"Code": "ClientException", "Message": "Unable to describe task definition"}},
                              "DescribeTaskDefinition")
        return {"taskDefinition": {"family": taskDefinition}}

    def list_task_definitions(self, familyPrefix, status, nextToken=None):
        self.listed.append(familyPrefix)
        return {"taskDefinitionArns": [f"arn:aws:ecs:us-east-1:123456789012:task-definition/{f}:1"
                                       for f in sorted(self._task_defs) if f.startswith(familyPrefix)]}


class _FakeLambdaClient:
    def __init__(self, existing, env_by_fn=None):
        self._existing = set(existing)
        self._env_by_fn = env_by_fn or {}  # fn → env dict（缺项表示该 Lambda 没配 env，同真实返回体省略 Environment）

    def get_function(self, FunctionName):
        if FunctionName not in self._existing:
            from botocore.exceptions import ClientError
            raise ClientError({"Error": {"Code": "ResourceNotFoundException", "Message": "x"}}, "GetFunction")
        cfg = {"FunctionName": FunctionName}
        if FunctionName in self._env_by_fn:
            cfg["Environment"] = {"Variables": dict(self._env_by_fn[FunctionName])}
        return {"Configuration": cfg}


def test_preflight_all_present_returns_none():
    err = compose.preflight_cloud_resources(
        prefix="gherkai-", runs_table="gherkai-runs", events_table="gherkai-events",
        cluster="gherkai-cluster",
        ddb=_FakeDdbClient({"gherkai-runs", "gherkai-events"}),
        ecs=_FakeEcsClient({"gherkai-cluster"}),
    )
    assert err is None


def test_preflight_missing_events_table_names_prefix():
    err = compose.preflight_cloud_resources(
        prefix="prod-", runs_table="prod-runs", events_table="prod-events",
        cluster="prod-cluster",
        ddb=_FakeDdbClient({"prod-runs"}),  # events 表缺
        ecs=_FakeEcsClient({"prod-cluster"}),
    )
    # 只陈述缺的是哪一项、名字怎样拼出，不断定原因（ADR 0033 preflight 节「不存在」条）
    assert err == "--backend cloud 的后端缺少一项资源：用 --prefix='prod-' 拼出的 events 表 prod-events 不存在。"


def test_preflight_runs_table_is_required_and_always_probed():
    # 云端后端只有 submit，它建 run，runs 表恒探（ADR 0033「preflight fail-fast」节）：形参必给，缺表即点名
    assert outcome(compose.preflight_cloud_resources,
                   prefix="prod-", events_table="prod-events", cluster="prod-cluster",
                   ddb=_FakeDdbClient({"prod-events"}),
                   ecs=_FakeEcsClient({"prod-cluster"})) == Raised(
        TypeError, "preflight_cloud_resources() missing 1 required keyword-only argument: 'runs_table'")
    err = compose.preflight_cloud_resources(
        prefix="prod-", runs_table="prod-runs", events_table="prod-events",
        cluster="prod-cluster",
        ddb=_FakeDdbClient({"prod-events"}),  # runs 表缺
        ecs=_FakeEcsClient({"prod-cluster"}),
    )
    assert err == "--backend cloud 的后端缺少一项资源：用 --prefix='prod-' 拼出的运行状态表 prod-runs 不存在。"


def test_preflight_missing_task_def_names_prefix():
    # task-def 维度的 prefix 配错（原先漏到 RunTask 才失败、退出码 1 且不点名）→ 现 preflight 点名 fail-fast（ADR 0033）
    err = compose.preflight_cloud_resources(
        prefix="prod-", runs_table="prod-runs", events_table="prod-events", 
        cluster="prod-cluster", task_defs=["prod-novaact-worker"],
        ddb=_FakeDdbClient({"prod-runs", "prod-events"}),
        ecs=_FakeEcsClient({"prod-cluster"}),  # task-def 集为空 → 缺
    )
    assert err == "--backend cloud 的后端缺少一项资源：用 --prefix='prod-' 拼出的 ECS task definition prod-novaact-worker 不存在。"


def test_preflight_missing_chain_lambda_names_prefix():
    # detached 链三 Lambda 任一缺即提交成功而 run 不按正常的链推进 → 挡在提交前（ADR 0033）
    err = compose.preflight_cloud_resources(
        prefix="g-", runs_table="g-runs", events_table="g-events", cluster="g-cluster",
        lambda_fns=["g-kicker", "g-reconciler", "g-exit-observer"],
        ddb=_FakeDdbClient({"g-runs", "g-events"}),
        ecs=_FakeEcsClient({"g-cluster"}),
        lam=_FakeLambdaClient({"g-kicker", "g-exit-observer"}),  # reconciler 缺
    )
    # 说使用者能指认的用途（后台运行），不说内部机制名
    assert err == "--backend cloud 的后端缺少一项资源：用 --prefix='g-' 拼出的 Lambda 函数 g-reconciler（云端后台运行依赖它）不存在。"


def test_preflight_task_defs_and_lambdas_all_present():
    err = compose.preflight_cloud_resources(
        prefix="g-", runs_table="g-runs", events_table="g-events", cluster="g-cluster",
        task_defs=["g-novaact-worker", "g-midscene-worker"],
        lambda_fns=["g-kicker", "g-reconciler", "g-exit-observer"],
        ddb=_FakeDdbClient({"g-runs", "g-events"}),
        ecs=_FakeEcsClient({"g-cluster"}, task_defs={"g-novaact-worker", "g-midscene-worker"}),
        lam=_FakeLambdaClient({"g-kicker", "g-reconciler", "g-exit-observer"}),
    )
    assert err is None


# ---- preflight 的产物前缀一致性（ADR 0033）：--report-dir vs 推进器 REPORT_DIR ----
_CHAIN = ["g-kicker", "g-reconciler", "g-exit-observer"]


def _report_dir_mismatch(function: str) -> str:
    """--report-dir 是 'mine'、推进器 function 的 REPORT_DIR 是 'reports' 时给使用者的整句：修法只有改 --report-dir。"""
    return (f"--report-dir 与云端后端所用的报告前缀不一致：--report-dir 是 'mine'，后端 {function} 的 REPORT_DIR 是 'reports'。"
            "云端的判定明细与报告都放在后端的 REPORT_DIR 之下，用这个 --report-dir 找不到它们。请改用 --report-dir='reports' 后重新执行。")


def _preflight_report_dir(report_dir, env_by_fn=None):
    return compose.preflight_cloud_resources(
        prefix="g-", runs_table="g-runs", events_table="g-events", 
        cluster="g-cluster", lambda_fns=_CHAIN, report_dir=report_dir,
        ddb=_FakeDdbClient({"g-runs", "g-events"}),
        ecs=_FakeEcsClient({"g-cluster"}),
        lam=_FakeLambdaClient(_CHAIN, env_by_fn=env_by_fn),
    )


def test_preflight_report_dir_mismatch_fails_fast_naming_both_sides():
    # --report-dir 与推进器 REPORT_DIR 分裂即运行完成但结果落在提交者没指定的前缀下（静默分裂）→ 挡在提交前、点名两侧值。
    # kicker 对上、reconciler 没对上 → 两个推进器都比（不是只看第一个）
    err = _preflight_report_dir("mine", env_by_fn={"g-kicker": {"REPORT_DIR": "mine"},
                                                  "g-reconciler": {"REPORT_DIR": "reports"}})
    assert err == _report_dir_mismatch("g-reconciler")


def test_preflight_report_dir_mismatch_detected_when_lambda_env_absent():
    # 推进器没配 REPORT_DIR（IaC 有意不注入、Lambda 内缺省 reports）→ 缺键视作 reports，非默认 --report-dir 仍要拦
    assert _preflight_report_dir("mine") == _report_dir_mismatch("g-kicker")


def test_preflight_report_dir_match_returns_none():
    # 对偶（防「恒报错」）：两侧一致 → 放行；尾斜杠差异不算冲突（同 S3 前缀规范化）
    assert _preflight_report_dir("reports") is None
    assert _preflight_report_dir("reports/") is None
    assert _preflight_report_dir("mine", env_by_fn={fn: {"REPORT_DIR": "mine"} for fn in _CHAIN}) is None


def test_preflight_report_dir_ignores_exit_observer_env():
    # exit-observer 不读 REPORT_DIR（只写 task_exited）→ 它的 env 不参与比对，别拿它造假冲突
    assert _preflight_report_dir(
        "mine", env_by_fn={"g-kicker": {"REPORT_DIR": "mine"}, "g-reconciler": {"REPORT_DIR": "mine"},
                           "g-exit-observer": {"REPORT_DIR": "reports"}}) is None


def test_preflight_report_dir_not_checked_when_not_passed():
    # 不传 report_dir（doctor 没给 --report-dir 时）→ 一致性探针整体不生效，只探存在性
    assert _preflight_report_dir(None, env_by_fn={"g-reconciler": {"REPORT_DIR": "whatever"}}) is None


def test_preflight_report_dir_mismatch_gives_only_the_report_dir_fix():
    # 给使用者的修法只有改 --report-dir（ADR 0033「产物前缀一致性」条）：不建议部署方改后端的 REPORT_DIR
    assert _preflight_report_dir("mine") == _report_dir_mismatch("g-kicker")


def test_preflight_lambda_that_cannot_be_read_is_not_said_to_be_missing():
    # GetFunction 得到不存在之外的错误（拒绝访问）：带上原错误、说读不到它，不说成不存在（ADR 0033 preflight 节「探测得到别的错误」）
    class _DeniedLambda(_FakeLambdaClient):
        def get_function(self, FunctionName):
            from botocore.exceptions import ClientError
            raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": "nope"}}, "GetFunction")

    err = compose.preflight_cloud_resources(
        prefix="g-", runs_table="g-runs", events_table="g-events", cluster="g-cluster",
        lambda_fns=_CHAIN, ddb=_FakeDdbClient({"g-runs", "g-events"}),
        ecs=_FakeEcsClient({"g-cluster"}), lam=_DeniedLambda(_CHAIN))
    assert err == ("--backend cloud 读不到 Lambda 函数 g-kicker（用 --prefix='g-' 拼出，云端后台运行依赖它）："
                   "An error occurred (AccessDeniedException) when calling the GetFunction operation: nope。请检查凭证、权限与 region 后重新执行。")


# ---- 云端处置方的报告前缀比对（ADR 0054 决策八「云端处置方的报告前缀」，与 submit 共用 report_prefix_mismatch）----

class _CountingLambda(_FakeLambdaClient):
    def __init__(self, existing, env_by_fn=None, error=None):
        super().__init__(existing, env_by_fn=env_by_fn)
        self.calls: list[str] = []
        self.error = error

    def get_function(self, FunctionName):
        self.calls.append(FunctionName)
        if self.error is not None:
            raise self.error
        return super().get_function(FunctionName)


def test_settler_report_prefix_check_reads_both_advancers_and_passes_when_they_match():
    lam = _CountingLambda({"g-kicker", "g-reconciler"}, env_by_fn={"g-kicker": {"REPORT_DIR": "mine/"}})
    assert compose.check_advancer_report_prefix(prefix="g-", report_dir="mine", lam=_CountingLambda(
        {"g-kicker", "g-reconciler"}, env_by_fn={fn: {"REPORT_DIR": "mine/"} for fn in ("g-kicker", "g-reconciler")})) is None
    # reconciler 缺 REPORT_DIR 即 Lambda 内的缺省 reports：与 mine 不一致，点名它与两侧的值，修法只有改 --report-dir
    err = compose.check_advancer_report_prefix(prefix="g-", report_dir="mine", lam=lam)
    # 与 submit 的提交前检查是同一句，不提部署
    sentence = ("--report-dir 与云端后端所用的报告前缀不一致：--report-dir 是 'mine'，后端 g-reconciler 的 REPORT_DIR 是 'reports'。"
                "云端的判定明细与报告都放在后端的 REPORT_DIR 之下，用这个 --report-dir 找不到它们。请改用 --report-dir='reports' 后重新执行。")
    assert (err, lam.calls, compose.report_prefix_mismatch(report_dir="mine", function="g-reconciler", configuration={})) == (
        sentence, ["g-kicker", "g-reconciler"], sentence)


def test_settler_report_prefix_check_says_a_missing_function_is_missing_and_another_error_is_unreadable():
    from botocore.exceptions import ClientError, EndpointConnectionError

    missing = compose.check_advancer_report_prefix(prefix="g-", report_dir="reports", lam=_CountingLambda({"g-kicker"}))
    assert missing == "--backend cloud 的后端缺少一项资源：用 --prefix='g-' 拼出的 Lambda 函数 g-reconciler（云端后台运行依赖它）不存在。"
    for error, cause in ((ClientError({"Error": {"Code": "AccessDeniedException", "Message": "nope"}}, "GetFunction"),
                          "An error occurred (AccessDeniedException) when calling the GetFunction operation: nope"),
                         (ClientError({"Error": {"Code": "TooManyRequestsException", "Message": "slow"}}, "GetFunction"),
                          "An error occurred (TooManyRequestsException) when calling the GetFunction operation: slow"),
                         (EndpointConnectionError(endpoint_url="https://lambda"), 'Could not connect to the endpoint URL: "https://lambda"')):
        lam = _CountingLambda({"g-kicker", "g-reconciler"}, error=error)
        err = compose.check_advancer_report_prefix(prefix="g-", report_dir="reports", lam=lam)
        # 读不到第一个即结束，不再读第二个
        assert (err, lam.calls) == (
            f"--backend cloud 读不到 Lambda 函数 g-kicker（用 --prefix='g-' 拼出，云端后台运行依赖它）：{cause}。请检查凭证、权限与 region 后重新执行。",
            ["g-kicker"])


def test_settler_report_prefix_check_lets_non_aws_errors_through():
    assert outcome(compose.check_advancer_report_prefix, prefix="g-", report_dir="reports",
                   lam=_CountingLambda({"g-kicker"}, error=TypeError("句柄不对"))) == Raised(TypeError, "句柄不对")


def test_runs_table_probe_failure_tells_missing_from_unreadable_and_always_names_the_prefix():
    # 资源名只由前缀推出（ADR 0033「命名」一节）：两种说法都点名前缀
    from botocore.exceptions import ClientError

    gone = ClientError({"Error": {"Code": "ResourceNotFoundException", "Message": "x"}}, "DescribeTable")
    denied = ClientError({"Error": {"Code": "AccessDeniedException", "Message": "x"}}, "DescribeTable")
    assert compose.runs_table_probe_failure("p-runs", "p-", gone) == (
        "--backend cloud 的后端缺少一项资源：用 --prefix='p-' 拼出的运行状态表 p-runs 不存在。")
    assert compose.runs_table_probe_failure("p-runs", "p-", denied) == (
        "--backend cloud 读不到运行状态表 p-runs（用 --prefix='p-' 拼出）："
        "An error occurred (AccessDeniedException) when calling the DescribeTable operation: x。请检查凭证、权限与 region 后重新执行。")


def _aws_client_error(code: str, op: str):
    from botocore.exceptions import ClientError
    return ClientError({"Error": {"Code": code, "Message": "nope"}}, op)


class _ErrDdb(_FakeDdbClient):
    def __init__(self, existing, failing: dict):
        super().__init__(existing)
        self._failing = failing  # 表名 → 要抛的异常

    def describe_table(self, TableName):
        if TableName in self._failing:
            raise self._failing[TableName]
        return super().describe_table(TableName)


@pytest.mark.parametrize("table, unreadable", [("g-runs", "读不到运行状态表 g-runs"), ("g-events", "读不到 events 表 g-events")])
@pytest.mark.parametrize("code", ["AccessDeniedException", "ThrottlingException"], ids=["denied", "throttled"])
def test_preflight_table_that_cannot_be_read_is_not_said_to_be_missing(table, unreadable, code):
    # 两张表的探测：不存在之外的错误带上原错误、说读不到，不说成不存在（ADR 0033 preflight 节「探测得到别的错误」）
    err = compose.preflight_cloud_resources(
        prefix="g-", runs_table="g-runs", events_table="g-events", cluster="g-cluster",
        ddb=_ErrDdb({"g-runs", "g-events"}, {table: _aws_client_error(code, "DescribeTable")}), ecs=_FakeEcsClient({"g-cluster"}))
    assert err == (f"--backend cloud {unreadable}（用 --prefix='g-' 拼出）："
                   f"An error occurred ({code}) when calling the DescribeTable operation: nope。请检查凭证、权限与 region 后重新执行。")


def test_preflight_cluster_missing_inactive_and_unreadable_are_told_apart():
    common = dict(prefix="g-", runs_table="g-runs", events_table="g-events", cluster="g-cluster",
                  ddb=_FakeDdbClient({"g-runs", "g-events"}))
    missing = "--backend cloud 的后端缺少一项资源：用 --prefix='g-' 拼出的 ECS cluster g-cluster 不存在。"
    assert compose.preflight_cloud_resources(**common, ecs=_FakeEcsClient(set())) == missing          # MISSING：clusters 为空
    assert compose.preflight_cloud_resources(**common, ecs=_FakeEcsClient(set(), inactive={"g-cluster"})) == missing  # 已删除

    class _Denied(_FakeEcsClient):
        def describe_clusters(self, clusters):
            raise _aws_client_error("AccessDeniedException", "DescribeClusters")

    assert compose.preflight_cloud_resources(**common, ecs=_Denied({"g-cluster"})) == (
        "--backend cloud 读不到 ECS cluster g-cluster（用 --prefix='g-' 拼出）："
        "An error occurred (AccessDeniedException) when calling the DescribeClusters operation: nope。请检查凭证、权限与 region 后重新执行。")


def test_preflight_task_def_client_exception_is_missing_only_when_no_active_revision_is_listed():
    # 描述报 ClientException 分不出「不在」与其它客户端错误：列举这个 family 的 ACTIVE revision，一个都没有才说不存在
    # （与 ADR 0038「缺失的判定口径」同一判据）；列得出时按原错误说读不到
    common = dict(prefix="g-", runs_table="g-runs", events_table="g-events", cluster="g-cluster",
                  task_defs=["g-novaact-worker"], ddb=_FakeDdbClient({"g-runs", "g-events"}))
    ecs = _FakeEcsClient({"g-cluster"}, task_defs={"g-novaact-worker-extra"})  # 只有同前缀的另一个 family
    assert compose.preflight_cloud_resources(**common, ecs=ecs) == (
        "--backend cloud 的后端缺少一项资源：用 --prefix='g-' 拼出的 ECS task definition g-novaact-worker 不存在。")
    assert ecs.listed == ["g-novaact-worker"]

    class _ListedButUndescribable(_FakeEcsClient):
        def describe_task_definition(self, taskDefinition):
            raise _aws_client_error("ClientException", "DescribeTaskDefinition")

    listed = _ListedButUndescribable({"g-cluster"}, task_defs={"g-novaact-worker"})
    assert (compose.preflight_cloud_resources(**common, ecs=listed), listed.listed) == (
        "--backend cloud 读不到 ECS task definition g-novaact-worker（用 --prefix='g-' 拼出）："
        "An error occurred (ClientException) when calling the DescribeTaskDefinition operation: nope。请检查凭证、权限与 region 后重新执行。",
        ["g-novaact-worker"])


def test_preflight_task_def_other_errors_are_unreadable_without_listing():
    class _Denied(_FakeEcsClient):
        def describe_task_definition(self, taskDefinition):
            raise _aws_client_error("AccessDeniedException", "DescribeTaskDefinition")

        def list_task_definitions(self, **kw):
            raise AssertionError("含义明确的错误不发列举")

    err = compose.preflight_cloud_resources(
        prefix="g-", runs_table="g-runs", events_table="g-events", cluster="g-cluster", task_defs=["g-novaact-worker"],
        ddb=_FakeDdbClient({"g-runs", "g-events"}), ecs=_Denied({"g-cluster"}))
    assert err == ("--backend cloud 读不到 ECS task definition g-novaact-worker（用 --prefix='g-' 拼出）："
                   "An error occurred (AccessDeniedException) when calling the DescribeTaskDefinition operation: nope。"
                   "请检查凭证、权限与 region 后重新执行。")


def test_preflight_task_def_listing_failure_is_unreadable_with_the_listing_error():
    class _ListDenied(_FakeEcsClient):
        def list_task_definitions(self, **kw):
            raise _aws_client_error("AccessDeniedException", "ListTaskDefinitions")

    err = compose.preflight_cloud_resources(
        prefix="g-", runs_table="g-runs", events_table="g-events", cluster="g-cluster", task_defs=["g-novaact-worker"],
        ddb=_FakeDdbClient({"g-runs", "g-events"}), ecs=_ListDenied({"g-cluster"}))
    assert err == ("--backend cloud 读不到 ECS task definition g-novaact-worker（用 --prefix='g-' 拼出）："
                   "An error occurred (AccessDeniedException) when calling the ListTaskDefinitions operation: nope。"
                   "请检查凭证、权限与 region 后重新执行。")


def test_preflight_does_not_probe_the_bucket(monkeypatch):
    # 用户一侧的资源检查不探测产物桶（ADR 0033 preflight 节「preflight 探哪些资源」条）：没有桶的形参，也不建 S3 客户端
    import boto3

    assert outcome(compose.preflight_cloud_resources, prefix="g-", runs_table="g-runs", events_table="g-events", cluster="g-cluster",
                   bucket="g-artifacts", ddb=_FakeDdbClient({"g-runs", "g-events"}), ecs=_FakeEcsClient({"g-cluster"})) == Raised(
        TypeError, "preflight_cloud_resources() got an unexpected keyword argument 'bucket'")
    clients: list[str] = []
    real = boto3.session.Session.client

    def spy(self, name, *a, **kw):
        clients.append(name)
        return real(self, name, *a, **kw)

    monkeypatch.setattr(boto3.session.Session, "client", spy)
    assert compose.preflight_cloud_resources(
        prefix="g-", runs_table="g-runs", events_table="g-events", cluster="g-cluster", lambda_fns=_CHAIN,
        region="us-east-1", ddb=_FakeDdbClient({"g-runs", "g-events"}), ecs=_FakeEcsClient({"g-cluster"}),
        lam=_FakeLambdaClient(_CHAIN)) is None
    assert clients == []  # 句柄都已注入：不另建任何客户端，S3 的也不建


# ---- preflight 的「声明超部署侧 cap」提示（ADR 0034 机制四）：警但不失败 ----

def _preflight_cap(declared, cap_env, warns):
    """运行一次带 cap 提示的 preflight：推进器 env 给 MAX_CONCURRENCY=cap_env；警告收进 warns。"""
    return compose.preflight_cloud_resources(
        prefix="g-", runs_table="g-runs", events_table="g-events", 
        cluster="g-cluster", lambda_fns=_CHAIN,
        declared_max_concurrency=declared, on_warn=warns.append,
        ddb=_FakeDdbClient({"g-runs", "g-events"}),
        ecs=_FakeEcsClient({"g-cluster"}),
        lam=_FakeLambdaClient(_CHAIN, env_by_fn={fn: {"MAX_CONCURRENCY": cap_env} for fn in _CHAIN}),
    )


def test_preflight_warns_once_when_declared_max_concurrency_exceeds_cap():
    # 声明 8 > cap 4 → 提交时就告知「本 run 只会按 4 并行」（否则提交者以为按 8 运行、只看到莫名慢）。
    # 但**不构成 preflight 失败**：钳制不改产物落点、run 照常运行（对照 REPORT_DIR 分岔的退出码为 2——判据是分岔后果）。
    warns = []
    # 只警不拦；两推进器同值 → 只警一条，不重复噪声
    assert (_preflight_cap(8, "4", warns), warns) == (None, [
        "提示：--max-concurrency=8 超过后端为单个 run 设的并发上限 4，本 run 将按 4 并行——要更高并发由部署方调高后端 stack"
        "（gherkai-deploy-aws）的 MAX_CONCURRENCY 后重新部署。"])


def test_preflight_no_cap_warn_when_declared_within_cap():
    # 对偶（防「恒警」）：声明 2 ≤ cap 4 → 一句不警（提交侧在 cap 以内说了算，没有钳制发生）。
    warns = []
    assert (_preflight_cap(2, "4", warns), warns) == (None, [])


def test_preflight_cluster_in_another_non_active_state_says_its_status():
    class _Provisioning(_FakeEcsClient):
        def describe_clusters(self, clusters):
            return {"clusters": [{"clusterName": c, "status": "PROVISIONING"} for c in clusters], "failures": []}

    err = compose.preflight_cloud_resources(
        prefix="g-", runs_table="g-runs", events_table="g-events", cluster="g-cluster",
        ddb=_FakeDdbClient({"g-runs", "g-events"}), ecs=_Provisioning(set()))
    assert err == ("--backend cloud 的后端有一项资源不能使用：用 --prefix='g-' 拼出的 ECS cluster g-cluster 的状态是 PROVISIONING，不是 ACTIVE。"
                   "请部署方核对这个 cluster。")


# ---- 自述入口（ADR 0036）：spawn worker 收 JSON、fake subprocess ----

@pytest.fixture
def novaact_env_cmd(monkeypatch):
    """定位链第一级固定一个假 novaact cmd：自述用例只验「组合根怎么拼命令/收结果」，不依赖本机装了什么。"""
    monkeypatch.setenv("GHERKAI_WORKER_NOVAACT_CMD", "/fake/novaact-worker")
    monkeypatch.setenv("GHERKAI_WORKER_MIDSCENE_CMD", "/fake/midscene-worker")


def test_self_describe_miss_raises_worker_not_found(monkeypatch):
    """定位链 miss 时**两个非 job 入口**都抛 WorkerNotFoundError（取不到里专带安装指引的一种）——
    调用点据此分叉：list-deterministic / run 以退出码 2 结束并打安装指引、plan 标注降级（它是 WorkerUnavailableError 的子类，
    plan 按取不到处置，ADR 0036「5.」末段）。"""
    monkeypatch.setattr(compose.shutil, "which", lambda n: None)
    asked = outcome(compose.query_capabilities, "midscene", cli_version=_CLI)
    assert (asked, asked.error.engine, outcome(compose.match_deterministic, "midscene", [{"keyword": None, "text": "a"}],
                                               cli_version=_CLI)) == (
        Raised(compose.WorkerNotFoundError, _MIDSCENE_NOT_FOUND), "midscene", Raised(compose.WorkerNotFoundError, _MIDSCENE_NOT_FOUND))
    assert issubclass(compose.WorkerNotFoundError, compose.WorkerUnavailableError)


def test_match_deterministic_feeds_stdin_and_parses(monkeypatch, novaact_env_cmd):
    import subprocess

    class _P:
        returncode = 0
        stdout = b'[{"pattern": "p", "description": "d"}, null]'
        stderr = b""

    runs = _WorkerRuns(lambda cmd: _P())
    monkeypatch.setattr(subprocess, "run", runs)
    plain = [{"keyword": None, "text": "a"}, {"keyword": None, "text": "b"}]
    got = compose.match_deterministic("midscene", plain, cli_version=_CLI)
    # keyword 为 null 照样写出这个键（条目缺键时 worker 整批拒绝，ADR 0036 决策 4）
    match = ["/fake/midscene-worker", "--match-steps"]
    first = (match, _asked(({}, []), input=b'[{"keyword": null, "text": "a"}, {"keyword": null, "text": "b"}]', stdin=None))
    assert (got, runs.calls) == ([{"pattern": "p", "description": "d"}, None], [first])
    # 每项 {keyword, text} 原样送进 stdin（ADR 0036 决策 4、0050 决策 1），四态里的 keyword_mismatch 原样回传
    _P.stdout = b'[{"keyword_mismatch": "nav", "keywords": ["Given", "When"]}, null]'
    items = [{"keyword": "Then", "text": '"https://x.example/"'}, {"keyword": "When", "text": "没有这条"}]
    assert (compose.match_deterministic("midscene", items, cli_version=_CLI), runs.calls) == (
        [{"keyword_mismatch": "nav", "keywords": ["Given", "When"]}, None],
        [first, (match, _asked(({}, []), stdin=None, input=(
            '[{"keyword": "Then", "text": "\\"https://x.example/\\""}, {"keyword": "When", "text": "没有这条"}]'.encode())))])
    # 失败文案是用户可见文本（plan 以它收尾、退出码 2）：说「确定性 step 查询失败」，不带 --match-steps 这类协议名（ADR 0039）
    _P.returncode, _P.stderr = 2, b"demo.py: SyntaxError"
    assert outcome(compose.match_deterministic, "midscene", items, cli_version=_CLI) == Raised(
        compose.WorkerSelfDescribeError, "引擎 midscene 的确定性 step 查询失败（退出码 2）：demo.py: SyntaxError")
    # worker 拒绝输入形状时写的那一句原样进异常文本（plan 以退出码 2 结束时转述它，ADR 0036 决策 4）
    sentence = "匹配查询的输入不合这个 worker 的 worker 协议版本 2 的形态，没有回答。"
    _P.returncode, _P.stderr = 2, f"worker: {sentence}\n".encode()
    assert outcome(compose.match_deterministic, "midscene", items, cli_version=_CLI) == Raised(
        compose.WorkerSelfDescribeError, f"引擎 midscene 的确定性 step 查询失败（退出码 2）：worker: {sentence}")


def test_match_deterministic_writes_exactly_the_cli_written_inputs_of_the_cross_language_fixture(monkeypatch, novaact_env_cmd):
    """命令行工具写出的匹配查询输入（ADR 0036「4.」）：跨语言夹具 engines/fixtures/worker-refusals.json 里的 written_by_the_cli 与
    written_by_the_cli_with_quotes_backslashes_brackets_and_digits_in_text 两份输入，把它们解析出的条目依次交给 match_deterministic，
    组合根经 stdin 交给 worker 的依次正是这两份字节（两个引擎相同）。两个 worker 的真入口用例（engines/novaact/tests/test_deterministic.py、
    engines/midscene/src/worker/deterministic.test.mts）对这两份字节照常回答，合起来即命令行工具写出的输入不被文本预检拒绝。"""
    refusals = json.loads((Path(__file__).resolve().parents[2] / "engines" / "fixtures" / "worker-refusals.json")
                          .read_text(encoding="utf-8"))
    by_name = {c["name"]: c for c in refusals["match_input_cases"]}
    cases = [by_name["written_by_the_cli"], by_name["written_by_the_cli_with_quotes_backslashes_brackets_and_digits_in_text"]]
    sent: list = []

    class _P:
        returncode = 0
        stderr = b""

        def __init__(self, n: int):
            self.stdout = json.dumps([None] * n).encode()

    def fake_run(cmd, **kw):
        sent.append((list(cmd), {**kw, "env": _env_change(kw["env"])}))
        return _P(len(json.loads(kw["input"])))

    monkeypatch.setattr(subprocess, "run", fake_run)
    for engine in ("novaact", "midscene"):
        sent.clear()
        answers = [compose.match_deterministic(engine, json.loads(c["input"]), cli_version=_CLI) for c in cases]
        # 每一份查询的条目各答一个 null；交给 worker 的输入就是夹具里的那份字节
        assert (answers, sent) == (
            [[None] * len(json.loads(c["input"])) for c in cases],
            [([f"/fake/{engine}-worker", "--match-steps"], _asked(({}, []), input=c["input"].encode("utf-8"), stdin=None))
             for c in cases]), engine


# ---- read_task_def_stop_timeout（doctor 的 cloud 侧对照值，ADR 0032 真容器校准结论 4）----

class _StopTimeoutEcs:
    def __init__(self, containers: list[dict]):
        self._containers, self.asked = containers, []

    def describe_task_definition(self, *, taskDefinition):
        self.asked.append(taskDefinition)
        return {"taskDefinition": {"containerDefinitions": self._containers}}


def test_read_task_def_stop_timeout_reads_worker_container():
    # 按 container 名（与 IaC 同源的 `{engine}-worker`）认，不取碰巧第一个 container 的值
    ecs = _StopTimeoutEcs([{"name": "sidecar", "stopTimeout": 5},
                           {"name": names.container_name("novaact"), "stopTimeout": 120}])
    assert compose.read_task_def_stop_timeout("arn:td:7", engine="novaact", ecs=ecs) == 120
    assert ecs.asked == ["arn:td:7"]


def test_read_task_def_stop_timeout_none_when_unset_or_container_absent():
    # 没设 stopTimeout / task-def 里没这个 container → None（「比不了」，调用方不猜值）
    assert compose.read_task_def_stop_timeout(
        "arn:td:7", engine="novaact",
        ecs=_StopTimeoutEcs([{"name": names.container_name("novaact")}])) is None
    assert compose.read_task_def_stop_timeout(
        "arn:td:7", engine="novaact", ecs=_StopTimeoutEcs([{"name": "other", "stopTimeout": 90}])) is None


def test_fargate_stop_timeout_max_is_the_platform_cap():
    # 与部署侧 BackendStack.FARGATE_STOP_TIMEOUT_MAX_S 同值的平台上限（Fargate stopTimeout ≤120 秒）；runtime 不跨包 import 部署包，
    # 这里锁住取值，云端每个 job 的尾段里停止宽限那一段按它计
    assert compose.FARGATE_STOP_TIMEOUT_MAX_S == 120


# ---- 配置文件层（ADR 0053 决策 2）：排在环境变量之后、默认之前 ----

def test_resolve_region_config_layer_after_env_before_profile_config(monkeypatch):
    monkeypatch.delenv("AWS_REGION", raising=False)
    import boto3

    def _never(*a, **k):
        raise AssertionError("配置文件给了 region 就不该再读 profile config")

    monkeypatch.setattr(boto3.session, "Session", _never)
    assert compose.resolve_region(None, "prof", config_region="eu-west-1") == "eu-west-1"
    monkeypatch.setenv("AWS_DEFAULT_REGION", "ap-south-1")
    assert compose.resolve_region(None, "prof", config_region="eu-west-1") == "ap-south-1"  # 环境变量胜过配置文件
    assert compose.resolve_region("us-west-2", "prof", config_region="eu-west-1") == "us-west-2"


def test_resolve_aws_identity_config_profile_after_env(monkeypatch):
    monkeypatch.setattr(compose, "resolve_region", lambda r, p, **kw: (r, p, kw.get("config_region")))
    assert compose.resolve_aws_identity(None, None, config_region="cfg-r", config_profile="cfg-p") == ((None, "cfg-p", "cfg-r"), "cfg-p")
    monkeypatch.setenv("AWS_PROFILE", "env-p")
    assert (compose.resolve_aws_identity(None, None, config_profile="cfg-p"),
            compose.resolve_aws_identity(None, "flag-p", config_profile="cfg-p")) == (
        ((None, "env-p", None), "env-p"), ((None, "flag-p", None), "flag-p"))


def test_resolve_cloud_target_config_layer_after_env_before_default(monkeypatch):
    monkeypatch.delenv("AWS_REGION", raising=False)
    monkeypatch.setattr(compose, "resolve_region", lambda r, p, **kw: None)
    assert compose.resolve_cloud_target(config_prefix="cfg-") == _cloud_target("cfg-", None, None)
    monkeypatch.setenv("AWS_RESOURCE_PREFIX", "env-")
    # 配置文件不越过环境变量
    assert compose.resolve_cloud_target(config_prefix="cfg-") == _cloud_target("env-", None, None)
    assert compose.resolve_cloud_target(prefix="flag-", config_prefix="cfg-") == _cloud_target("flag-", None, None)


def test_new_run_id_takes_its_time_prefix_from_the_given_instant(monkeypatch):
    """run_id 的时间前缀取传入的创建时刻（换算到 UTC、截到整秒），不另读钟（ADR 0027「run_id：归集索引的主键」）；没有传时读一次
    `compose.now`；不带时区的时刻即 ValueError。前缀之后是随机尾，两次生成不同。"""
    from datetime import datetime, timedelta, timezone

    at = datetime(2026, 11, 20, 13, 4, 5, 987000, tzinfo=timezone(timedelta(hours=8)))
    # 用真实的随机数生成两次：随机尾每次都换
    assert compose.new_run_id(at) != compose.new_run_id(at)
    # 随机尾定下之后整串比：替身换在 `secrets.token_hex` 这一层，按请求的字节数给出每字节两位的十六进制串，生产取的长度一变，
    # 期望里的 6 位就对不上
    tails = iter("ab")
    monkeypatch.setattr(compose.secrets, "token_hex", lambda nbytes: next(tails) * (2 * nbytes))
    monkeypatch.setattr(compose, "now", lambda: datetime(2031, 1, 2, 3, 4, 5, tzinfo=timezone.utc))
    assert (compose.new_run_id(at), compose.new_run_id()) == ("20261120T050405Z-aaaaaa", "20310102T030405Z-bbbbbb")
    assert outcome(compose.new_run_id, datetime(2026, 11, 20, 13, 4, 5)) == Raised(
        ValueError, "new_run_id 的创建时刻须带时区，收到 datetime.datetime(2026, 11, 20, 13, 4, 5)")


def test_step_targets_from_registry_fixture_pass_the_cli_contract_check(monkeypatch, novaact_env_cmd):
    """worker 由句柄推出的 step 级 targets（跨语言 fixture 的全部合法用例）都能通过 CLI 唯一的自述契约校验（ADR 0049 决策 1、0050 决策 1）：
    两侧 worker 的输出形态与 CLI 的接受形态由同一份 fixture 串起来，推出规则改了而契约没跟上时这条测试失败。每个用例的 targets 作为
    清单里的一项交给 query_capabilities，返回的对象与 worker 输出的那一份整份相等。"""
    fx = json.loads((Path(__file__).resolve().parents[2] / "engines" / "fixtures" / "deterministic-handles.json").read_text(encoding="utf-8"))
    answer = {**_VALID_SELF_DESCRIPTION, "deterministic_steps": [
        {"pattern": case["name"], "description": "d", "example": "e", "targets": case["targets"]} for case in fx["valid"]]}
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: _fake_caps_proc(json.dumps(answer).encode()))
    assert typed(outcome(compose.query_capabilities, "novaact", cli_version=_CLI)) == typed(answer)


def test_session_warmup_url_is_owned_env_injected_to_both_engines_and_scrubbed_otherwise(monkeypatch, midscene_env_cmd):
    """会话预热地址（ADR 0051 决策 13）是组合根拥有的 worker env：有值注给两个引擎、无值时宿主继承的同名值被清掉（随 definition 走，
    三个宿主下同一个 run 用同一个值）。"""
    url = "https://t.ngrok-free.app/.well-known/gherkai-tunnel-auth?gherkai_tunnel_token=" + "a" * 32
    engines = compose.build_engines(cli_version=None, run_id=_RUN_ID, extra_http_headers={"ngrok-skip-browser-warning": "1"}, session_warmup_url=url)
    common = {"RUN_ID": _RUN_ID, "GHERKAI_EXTRA_HTTP_HEADERS": '{"ngrok-skip-browser-warning": "1"}', "GHERKAI_SESSION_WARMUP_URL": url}
    assert _assembled(engines) == {
        "novaact": ("SubprocessEngine", _NOVA_DEV_CMD, None, ({**common, "NOVA_ACT_TIMEOUT_S": "120"}, []), None),
        "midscene": ("SubprocessEngine", _MIDSCENE_FAKE_CMD, None, (common, []), None)}
    monkeypatch.setenv("GHERKAI_SESSION_WARMUP_URL", "https://leaked/.well-known/gherkai-tunnel-auth?gherkai_tunnel_token=x")
    assert _assembled(compose.build_engines(cli_version=None, run_id=_RUN_ID)) == {
        "novaact": ("SubprocessEngine", _NOVA_DEV_CMD, None,
                    ({"RUN_ID": _RUN_ID, "NOVA_ACT_TIMEOUT_S": "120"}, ["GHERKAI_SESSION_WARMUP_URL"]), None),
        "midscene": ("SubprocessEngine", _MIDSCENE_FAKE_CMD, None, ({"RUN_ID": _RUN_ID}, ["GHERKAI_SESSION_WARMUP_URL"]), None)}


def test_run_id_is_required_owned_env_injected_to_both_engines(monkeypatch, midscene_env_cmd):
    """本 run 的 id（ADR 0024「run_id + scope_id 注入 worker」条、ADR 0037 决策 4）是组合根拥有的 worker env、build_engines 的必给参数：
    以 RUN_ID 注给两个引擎，与云端 RunTask overrides 同名（worker 用它编码会话名的 run 段）；宿主 shell 里继承的同名值被入参覆盖——
    会话名里的 run 段只认组合根给的值。漏传在装配点报 TypeError、空值报 ValueError，不留到 worker 建会话前才退出。
    本机不注 SCOPE_ID，也不注 EVENTS_DDB_TABLE：worker 的事件出口仍是 fd 态。"""
    monkeypatch.setenv("RUN_ID", "host-run")
    engines = compose.build_engines(cli_version=None, run_id="20261030T000000Z-def456")
    # 只多出入参的 RUN_ID（Nova 另带一次 act 的超时），没有 SCOPE_ID 与 EVENTS_DDB_TABLE
    assert _assembled(engines) == {
        "novaact": ("SubprocessEngine", _NOVA_DEV_CMD, None, ({"RUN_ID": "20261030T000000Z-def456", "NOVA_ACT_TIMEOUT_S": "120"}, []), None),
        "midscene": ("SubprocessEngine", _MIDSCENE_FAKE_CMD, None, ({"RUN_ID": "20261030T000000Z-def456"}, []), None)}
    assert (outcome(compose.build_engines), [outcome(compose.build_engines, cli_version=None, run_id=bad) for bad in ("", None)]) == (
        Raised(TypeError, "build_engines() missing 2 required keyword-only arguments: 'run_id' and 'cli_version'"),
        [Raised(ValueError, "build_engines 的 run_id 须为非空字符串（与 RunMeta.run_id 同一个值），收到 ''"),
         Raised(ValueError, "build_engines 的 run_id 须为非空字符串（与 RunMeta.run_id 同一个值），收到 None")])


def test_fargate_engines_leave_run_id_to_the_engine_adapter(monkeypatch):
    """云端后端的 RUN_ID 由执行 adapter（core 的 FargateEngine）随 SCOPE_ID 一起写进 RunTask overrides：组合根只经 run_id 参数交给它，
    附加 env 里不再出现同名键，否则 overrides 里同一个键会有两项。"""
    from gherkai_core.adapters import fargate_engine as fe

    captured: list = []

    class _FakeFargate:
        def __init__(self, **kwargs):
            captured.append(kwargs)

    monkeypatch.setattr(fe, "FargateEngine", _FakeFargate)
    ecs, s3 = object(), object()
    compose.build_fargate_engines(run_id="rid-1", cluster="c", events_table="e", bucket="b", report_dir="runs",
                                  network_config={"subnets": ["subnet-x"]},
                                  worker_task_defs={"novaact": "arn:rev:1", "midscene": "arn:rev:2"},
                                  region="us-west-2", ecs=ecs, s3=s3)
    # run_id 只作参数；附加 env 里没有 RUN_ID
    common = {"ecs_client": ecs, "s3_client": s3, "run_id": "rid-1", "cluster": "c", "network_config": {"subnets": ["subnet-x"]},
              "job_s3": ("b", "runs/rid-1/jobs-in/"), "events_table_name": "e", "artifact_s3": ("b", "runs/rid-1/"), "region": "us-west-2"}
    assert captured == [
        {**common, "task_definition": "arn:rev:1", "container_name": "novaact-worker",
         "sdk_artifact_dir_env": {"NOVA_LOGS_DIR": "/tmp/gherkai-run/rid-1/nova-trajectories"}, "extra_env": {"NOVA_ACT_TIMEOUT_S": "120"}},
        {**common, "task_definition": "arn:rev:2", "container_name": "midscene-worker",
         "sdk_artifact_dir_env": {"MIDSCENE_RUN_DIR": "/tmp/gherkai-run/rid-1/midscene-run"}, "extra_env": {}}]


def test_fargate_engines_carry_session_warmup_url_in_extra_env_only_when_given(monkeypatch):
    """云端后端：预热地址随额外请求头一起进 RunTask overrides 的 env（容器不继承宿主 env，必须显式注）；无值时不出现该键。"""
    from gherkai_core.adapters import fargate_engine as fe

    captured: list = []

    class _FakeFargate:
        def __init__(self, **kwargs):
            captured.append(kwargs)

    monkeypatch.setattr(fe, "FargateEngine", _FakeFargate)
    ecs, s3 = object(), object()
    common = dict(run_id="rid-1", cluster="c", events_table="e", bucket="b", report_dir="runs",
                  network_config={"subnets": ["subnet-x"]}, worker_task_defs={"novaact": "arn:rev:1", "midscene": "arn:rev:2"},
                  region="us-west-2", ecs=ecs, s3=s3)
    url = "https://t.ngrok-free.app/.well-known/gherkai-tunnel-auth?gherkai_tunnel_token=" + "a" * 32
    built = {"ecs_client": ecs, "s3_client": s3, "run_id": "rid-1", "cluster": "c", "network_config": {"subnets": ["subnet-x"]},
             "job_s3": ("b", "runs/rid-1/jobs-in/"), "events_table_name": "e", "artifact_s3": ("b", "runs/rid-1/"), "region": "us-west-2"}
    nova = {**built, "task_definition": "arn:rev:1", "container_name": "novaact-worker",
            "sdk_artifact_dir_env": {"NOVA_LOGS_DIR": "/tmp/gherkai-run/rid-1/nova-trajectories"}}
    midscene = {**built, "task_definition": "arn:rev:2", "container_name": "midscene-worker",
                "sdk_artifact_dir_env": {"MIDSCENE_RUN_DIR": "/tmp/gherkai-run/rid-1/midscene-run"}}
    tunnel_env = {"GHERKAI_EXTRA_HTTP_HEADERS": '{"ngrok-skip-browser-warning": "1"}', "GHERKAI_SESSION_WARMUP_URL": url}
    compose.build_fargate_engines(extra_http_headers={"ngrok-skip-browser-warning": "1"}, session_warmup_url=url, **common)
    assert captured == [{**nova, "extra_env": {**tunnel_env, "NOVA_ACT_TIMEOUT_S": "120"}}, {**midscene, "extra_env": tunnel_env}]
    captured.clear()
    compose.build_fargate_engines(**common)
    assert captured == [{**nova, "extra_env": {"NOVA_ACT_TIMEOUT_S": "120"}}, {**midscene, "extra_env": {}}]


@pytest.fixture
def local_zone(request):
    """本机时区固定为参数给出的时区（`TZ` 加 `time.tzset`，间接参数化），结束时复原。东八区与 UTC 各一组：只换算到 UTC、或固定加八小时
    的写法，总有一组对不上。"""
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("TZ", request.param)
        time.tzset()
        yield request.param
    time.tzset()


# （记录里的推送时刻，东八区下的写法，UTC 下的写法）
_PUSHED_AT_LABELS = [
    pytest.param("2026-09-29T07:09:14.961520+00:00", "2026-09-29 15:09:14", "2026-09-29 07:09:14", id="utc_offset"),
    pytest.param("2026-09-08T08:09:14.961520+08:00", "2026-09-08 08:09:14", "2026-09-08 00:09:14", id="east8_offset"),
    pytest.param("2026-09-29T07:09:59.999999+00:00", "2026-09-29 15:09:59", "2026-09-29 07:09:59", id="to_the_second"),
    pytest.param(None, "-", "-", id="none"), pytest.param("", "-", "-", id="empty"),
    pytest.param("   ", "-", "-", id="blank"),                                   # 只含空白也是没有记下
    pytest.param("\t　", "-", "-", id="blank_tab_and_ideographic_space"),  # 制表符、全角空格这类空白同样是没有记下
    pytest.param("2026-09-29T07:09:14", "2026-09-29T07:09:14", "2026-09-29T07:09:14", id="naive"),  # 不是推送写的，原样给出
    pytest.param("昨天", "昨天", "昨天", id="words"),
    pytest.param("a\nb\x1b[2J", "a\\nb\\x1b[2J", "a\\nb\\x1b[2J", id="control_characters"),  # 换行与控制字符写成转义，一格还是一行
    # 换算之后越出可表示的年份：原样给出、不抛。前一条只在东八区越界，后一条早于公元 1 年的 UTC 零点、在两个时区都越界
    pytest.param("9999-12-31T23:59:59+00:00", "9999-12-31T23:59:59+00:00", "9999-12-31 23:59:59", id="out_of_range_in_east8"),
    pytest.param("0001-01-01T00:00:00+01:00", "0001-01-01T00:00:00+01:00", "0001-01-01T00:00:00+01:00", id="before_year_1"),
]


@pytest.mark.parametrize("local_zone", ["Asia/Shanghai", "UTC"], indirect=True)
@pytest.mark.parametrize("recorded, east8, utc", _PUSHED_AT_LABELS)
def test_pushed_at_label_is_the_recorded_instant_in_the_local_zone(local_zone, recorded, east8, utc):
    """对应关系记录里推送时刻的人读写法（list-workers 的推送时间一列与提交、doctor 说明里的时刻共用）：换算到本机时区、写到秒；没有记下
    给 `-`；不带时区、读不懂或换算之后越出可表示范围的串原样给出、不抛。"""
    assert compose.pushed_at_label(recorded) == (east8 if local_zone == "Asia/Shanghai" else utc)


@pytest.mark.parametrize("requires, shown", [
    pytest.param(["web_context"], "需要网页上下文", id="one"),
    pytest.param(["web_context", "x"], "需要网页上下文、需要 x", id="two"),
    pytest.param(["web_context", "foo", "bar"], "需要网页上下文、需要 foo、需要 bar", id="three"),
])
def test_requires_label_joins_every_prerequisite_with_a_list_separator(requires, shown):
    """测试目标的前提的产品语言写法（ADR 0049 决策 6）：认得的前提写名称，不认得的照原名写「需要 <名>」，多个前提之间用「、」。"""
    assert compose.requires_label(requires) == shown
