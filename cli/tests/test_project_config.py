"""项目配置文件 gherkai.toml（ADR 0053）的护栏：键集差集、定位、取值顺序（含「配置不越过环境变量」）、错误形态、
设备段与应用段的形态、路径基准、doctor 的配置文件行，以及两种后台进程（本机后台推进进程、云端隧道守护进程）不读
配置文件。"""
from __future__ import annotations

import json
import os
import platform
import shlex
import sys
from types import SimpleNamespace
from pathlib import Path

import pytest

from gherkai_cli import __main__ as m
from gherkai_cli import config as cfgmod
from gherkai_cli import settings
from gherkai_cli import device_selection as devsel
from gherkai_runtime import compose

from _exits import (  # noqa: E402,F401
    aws_requests, AwsRequest, call_exit, CallExit, cli_exit, Dir, Exit, File, file_ops, FileOp, json_doc, json_lines,
    lambda_exit, LambdaExit, Link, Logged, main_exit, matching, matching_text, outcome, parse_output, process_exit,
    Raised, Spawn, spawns, Table, Tree, tree, typed, WorkerExit,
)
from _inline_children import inline_children  # noqa: F401 —— 夹具：submit 启动的后台进程在线程里执行
from test_main import _argv_of, _fake_locator, _fake_schedule_factory, _no_provider
from test_doctor_sides import _LOCAL_ENGINES, _NO_CONFIG, _NO_CREDENTIALS, _REGION_FROM_ENV
from _doctor_rows import doc as _doctor_doc

FEATURE = 'Feature: F\n  Scenario: a\n    When "做事"\n'
DEVICE_FEATURE = '@device:android\nFeature: F\n  Scenario: a\n    When "做事"\n'

# 三份名单，在测试里显式列出：新增选项必须有意识地归入其中一类（决策 6「键集差集」）
PER_CALL = {"--scope", "--tags", "--scenario", "--step", "--json", "--quiet", "--wait", "--all", "--full",
            "--fail-fast", "--no-report", "--engine", "--status", "--limit", "--config", "--dry-run"}
COMMON = {"--default-engine", "--assertion-votes", "--max-concurrency", "--default-job-timeout", "--grace", "--expose-local",
          "--tunnel", "--report-dir", "--steps-dir", "--backend", "--region", "--profile"}
CLOUD = {"--prefix", "--worker-variant"}
DEVICE = {"--android-device-arn": ("devices.android", "arn"), "--ios-device-arn": ("devices.ios", "arn"),
          "--device-farm-project-arn": ("devices", "project-arn"), "--app-bucket": ("devices", "app-bucket")}


def _feature(tmp_path: Path, text: str = FEATURE) -> Path:
    f = tmp_path / "f.feature"
    f.write_text(text, encoding="utf-8")
    return f


def _toml(tmp_path: Path, body: str, name: str = "gherkai.toml") -> Path:
    p = tmp_path / name
    p.write_text(body, encoding="utf-8")
    return p


def _plan_json(argv: list[str], capsys) -> dict:
    assert m.main(["plan", *argv, "--json"]) == 0, capsys.readouterr().err
    return json.loads(capsys.readouterr().out)


def _android_caps(engine, *, cli_version, steps_dir=None, timeout_s=60.0):
    return {"schema_version": 2, "engine": engine, "min_grace_s": 150.0, "deterministic_steps": [], "model_id": "m",
            "targets": [{"device": "desktop", "ui_kinds": ["web"]}, {"device": "android", "ui_kinds": ["web", "app"], "max_session_s": 8000.0}]}


def _no_match(engine, *a, **k):
    # 取不到结果（plan 只对这一类降级，ADR 0036 决策 4）：这些用例只看 plan 本体的输出
    raise compose.WorkerUnavailableError(engine, f"引擎 {engine} 的确定性 step 查询超时（60s）")


# ---- 键集差集（ADR 0053 决策 6）----

def test_every_long_option_is_classified_and_the_derived_key_sets_match():
    """十个读配置命令的每个长选项都落在四份名单之一；由 argparse 推出的 [common] / [cloud] 接受集恰等于名单（多一键或少一键都红）。"""
    parser = m._build_parser()
    assert settings.CONFIG_COMMANDS == ("run", "plan", "submit", "status", "explain", "doctor", "list-engines", "list-deterministic",
                                        "list-runs", "settle-runs")
    # settle-runs 的定位参数与 status 同名、同样读配置文件（ADR 0054 决策八）：--dry-run 是按次选择型、不进配置文件
    flags = {s for a in settings.subparser(parser, "settle-runs")._actions for s in a.option_strings if s.startswith("--")}
    assert flags - {"--help"} == {"--config", "--backend", "--report-dir", "--dry-run", "--json", "--prefix",
                                  "--region", "--profile"}
    assert "--max-concurrency" not in {s for a in settings.subparser(parser, "status")._actions for s in a.option_strings}
    for name in settings.CONFIG_COMMANDS:
        flags = {s for a in settings.subparser(parser, name)._actions for s in a.option_strings if s.startswith("--")} - {"--help"}
        unclassified = flags - PER_CALL - COMMON - CLOUD - set(DEVICE)
        assert not unclassified, f"{name} 的选项 {sorted(unclassified)} 没归入按次选择型 / [common] / [cloud] / 设备映射表任一类"
    keys = settings.configurable_keys(parser)
    assert keys["common"] == {f[2:] for f in COMMON}
    assert keys["cloud"] == {f[2:] for f in CLOUD}
    # 反方向（ADR 0053 决策 6「恰好等于」）：名单里没有对应选项的残留条目同样照出——按次选择型与设备映射表的每一项都至少在一个读配置的
    # 命令上存在，settings 里的排除名单与测试里的逐项相同，有环境变量层的项都在推出的接受集里
    everywhere = {s for name in settings.CONFIG_COMMANDS for a in settings.subparser(parser, name)._actions
                  for s in a.option_strings if s.startswith("--")}
    assert not (PER_CALL | set(DEVICE)) - everywhere, sorted((PER_CALL | set(DEVICE)) - everywhere)
    assert {"--" + d.replace("_", "-") for d in settings.PER_CALL_OPTIONS} == PER_CALL
    assert settings.CLOUD_OPTIONS == {f[2:].replace("-", "_") for f in CLOUD}
    assert {d.replace("_", "-") for d in settings.ENV_LAYER_OPTIONS} <= keys["common"] | keys["cloud"]
    assert typed(settings.DEVICE_OPTIONS) == {f[2:].replace("-", "_"): v for f, v in DEVICE.items()}
    # [devices] 的键表直接对照 ADR 0053 决策 3（没有对应选项的键由此守）
    assert cfgmod.DEVICES_KEYS == ("billing-method", "acquire-timeout-s", "project-arn", "app-bucket")
    assert cfgmod.PLATFORM_KEYS == ("arn", "os-version", "billing-method")
    assert cfgmod.DEVICE_PLATFORMS == ("android", "ios") and cfgmod.BILLING_METHODS == ("METERED", "UNMETERED")
    assert cfgmod.DEFAULT_BILLING_METHOD == "METERED"   # 决策 3：billing-method 内建默认


# ---- 定位（决策 1）----

def test_locate_flag_then_env_then_cwd_and_never_parent(tmp_path):
    cwd = tmp_path / "proj"; sub = cwd / "sub"; sub.mkdir(parents=True)
    default = _toml(cwd, "")
    explicit = _toml(tmp_path, "", name="x.toml")
    env_file = _toml(tmp_path, "", name="e.toml")
    assert cfgmod.locate_config(None, env={}, cwd=cwd) == (default.resolve(), "当前目录的 gherkai.toml")
    assert cfgmod.locate_config(None, env={"GHERKAI_CONFIG": str(env_file)}, cwd=cwd) == (env_file.resolve(), "环境变量 GHERKAI_CONFIG")
    assert cfgmod.locate_config(str(explicit), env={"GHERKAI_CONFIG": str(env_file)}, cwd=cwd) == (explicit.resolve(), "--config")
    assert cfgmod.locate_config(None, env={}, cwd=sub) == (None, "未使用配置文件")  # 不向上级目录查找
    missing = (tmp_path / "nope.toml").resolve()
    assert outcome(cfgmod.locate_config, str(tmp_path / "nope.toml"), env={}, cwd=cwd) == Raised(
        cfgmod.ConfigError, f"配置文件 {missing} 不存在或不是文件（来自 --config）")
    assert outcome(cfgmod.locate_config, None, env={"GHERKAI_CONFIG": str(tmp_path / "nope.toml")}, cwd=cwd) == Raised(
        cfgmod.ConfigError, f"配置文件 {missing} 不存在或不是文件（来自 环境变量 GHERKAI_CONFIG）")


def test_explicit_missing_config_exits_2_before_anything_else(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert cli_exit(["plan", str(_feature(tmp_path)), "--config", "nope.toml"]) == Exit(
        2, "", f"配置文件 {(tmp_path / 'nope.toml').resolve()} 不存在或不是文件（来自 --config）\n")
    monkeypatch.setenv("GHERKAI_CONFIG", str(tmp_path / "also-nope.toml"))
    assert cli_exit(["plan", str(_feature(tmp_path))]) == Exit(
        2, "", f"配置文件 {(tmp_path / 'also-nope.toml').resolve()} 不存在或不是文件（来自 环境变量 GHERKAI_CONFIG）\n")


# ---- 错误形态（决策 1、3）----

# [common] 里可用的各键，按说明里列出的先后
_COMMON_KEYS_IN_THE_MESSAGE = ("assertion-votes、backend、default-engine、default-job-timeout、expose-local、grace、max-concurrency、"
                               "profile、region、report-dir、steps-dir、tunnel")


# 各格的第二项是标准错误那一句在配置文件的路径之后的部分（不含末尾的换行）
@pytest.mark.parametrize("body, reason", [
    # 非法 TOML：点名出错的行与列（冒号之后是标准库 tomllib 报错的原文）
    ("[common\n", " 不是合法的 TOML：Expected ']' at the end of a table declaration (at line 1, column 8)"),
    ("[commn]\ndefault-engine = 'midscene'\n", " 里有不认识的节 [commn]；可用的节：common、cloud、devices、apps"),   # 不认识的节
    ("[common]\ndefault-engin = 'midscene'\n",
     f" 的 [common] 里有不认识的键 default-engin；可用的键：{_COMMON_KEYS_IN_THE_MESSAGE}"),                       # 不认识的键
    ("[common]\ndefault-engine = 'nope'\n",                       # choices 不合法：报错与命令行上给错同一形态
     " 的 [common] default-engine 取值 'nope' 无效：只能是 midscene、novaact 之一（要求与命令行选项 --default-engine 相同）"),
    ("[common]\nassertion-votes = 'x'\n",                         # 类型不合法
     " 的 [common] assertion-votes 取值 'x' 无效：应为整数（要求与命令行选项 --assertion-votes 相同）"),
    ("[common]\ndefault-job-timeout = 'nan'\n",                   # 非有限数与命令行同拒
     " 的 [common] default-job-timeout 取值 'nan' 无效：应为数字（要求与命令行选项 --default-job-timeout 相同）"),
    ("[common]\nmax-concurrency = true\n",                        # 布尔不是任何选项的合法类型
     " 的 [common] max-concurrency 取值 True 类型不对：这里只接受文本、数字，或文本的列表"),
    ("[common]\ndefault-engine = ['midscene']\n",                 # 单值选项给了列表
     " 的 [common] default-engine 取值 ['midscene'] 无效：这个选项只接受一个值，不接受列表（要求与命令行选项 --default-engine 相同）"),
    ("[cloud]\nscope = 'x'\n", " 的 [cloud] 里有不认识的键 scope；可用的键：prefix、worker-variant"),   # 按次选择型不进配置文件
    ("[common]\nmax-concurrency = 4.7\n",                         # 整数选项给浮点：不截断，与命令行同拒
     " 的 [common] max-concurrency 取值 4.7 无效：应为整数（要求与命令行选项 --max-concurrency 相同）"),
    ("[common]\nassertion-votes = 2.0\n",
     " 的 [common] assertion-votes 取值 2.0 无效：应为整数（要求与命令行选项 --assertion-votes 相同）"),
    ("[common]\nmax-concurrency = inf\n",                         # 无穷大不成为裸 OverflowError
     " 的 [common] max-concurrency 取值 inf 无效：应为整数（要求与命令行选项 --max-concurrency 相同）"),
    ("[common]\nmax-concurrency = 'abc'\n",                       # 内建类型的失败给产品语言理由
     " 的 [common] max-concurrency 取值 'abc' 无效：应为整数（要求与命令行选项 --max-concurrency 相同）"),
    ("[common]\nmax-concurrency = '4'\n",                         # 数字选项不收文本：TOML 里 "4" 是文本
     " 的 [common] max-concurrency 取值 '4' 无效：应为整数（要求与命令行选项 --max-concurrency 相同）"),
    ("[common]\ndefault-job-timeout = 1" + "0" * 400 + "\n",     # 自定义校验吞不下的数：不带解释器原文；取值只显示前 77 个字符
     " 的 [common] default-job-timeout 取值 1" + "0" * 76 + "… 无效：不是可接受的数字（要求与命令行选项 --default-job-timeout 相同）"),
    # 事件表、cluster、子网与安全组不是 [cloud] 的键，写了即未知键：推进器的这几项取自部署注入的环境变量（ADR 0016 决策 C）
    ("[cloud]\nevents-table = 'x'\n", " 的 [cloud] 里有不认识的键 events-table；可用的键：prefix、worker-variant"),
    ("[cloud]\ncluster = 'x'\n", " 的 [cloud] 里有不认识的键 cluster；可用的键：prefix、worker-variant"),
    ("[cloud]\nsubnet = ['subnet-1']\n", " 的 [cloud] 里有不认识的键 subnet；可用的键：prefix、worker-variant"),
    ("[cloud]\nsecurity-group = ['sg-1']\n", " 的 [cloud] 里有不认识的键 security-group；可用的键：prefix、worker-variant"),
], ids=["invalid-toml", "unknown-section", "unknown-key", "value-not-a-choice", "text-for-integer", "nan-for-number", "boolean",
        "list-for-single-value", "per-call-option-in-cloud", "float-for-integer", "float-for-integer-votes", "inf-for-integer",
        "letters-for-integer", "quoted-number-for-integer", "number-too-long", "events-table-in-cloud", "cluster-in-cloud",
        "subnet-in-cloud", "security-group-in-cloud"])
def test_config_errors_exit_2_naming_file_section_and_key(tmp_path, monkeypatch, body, reason):
    monkeypatch.chdir(tmp_path)
    _toml(tmp_path, body)
    got = cli_exit(["submit", str(_feature(tmp_path)), "--backend", "cloud"])
    assert got == Exit(2, "", f"配置文件 {(tmp_path / 'gherkai.toml').resolve()}{reason}\n")


_ARGV_PER_CONFIG_COMMAND = {"run": ["run", "f.feature"], "plan": ["plan", "f.feature"], "submit": ["submit", "f.feature"],
                            "status": ["status", "r1"], "explain": ["explain", "r1"], "doctor": ["doctor"],
                            "list-engines": ["list-engines"], "list-deterministic": ["list-deterministic"],
                            "list-runs": ["list-runs"], "settle-runs": ["settle-runs"]}


def test_argv_table_covers_every_command_that_reads_the_config_file():
    assert set(_ARGV_PER_CONFIG_COMMAND) == set(settings.CONFIG_COMMANDS)


# 收集期取到的真实现：conftest 的 autouse 替身在用例运行时才把它换掉
_REAL_QUERY_CAPABILITIES = compose.query_capabilities
# 记下拉起的假 worker：每次被拉起都先往 argv[1] 指的记录文件追加一行（其余参数的 JSON），然后什么也不输出、以 1 退出
_RECORDING_WORKER = r'''
import json, sys
with open(sys.argv[1], "a", encoding="utf-8") as log:
    log.write(json.dumps(sys.argv[2:]) + "\n")
sys.exit(1)
'''
# 不是 UTF-8 的配置文件里那一句在路径之后的部分（含末尾的换行），n 处填第一个无法解码的字节的位置。照现文手写，期望不取自生产代码
_NOT_UTF8 = " 不是合法的 TOML：TOML 文件须是 UTF-8 编码的文本，第 {n} 个字节无法按 UTF-8 解码\n"
# 会问 worker 的六个读配置命令（_ARGV_PER_CONFIG_COMMAND 里的键）
_WORKER_ASKING_COMMANDS = ("run", "plan", "submit", "doctor", "list-engines", "list-deterministic")


def _recording_workers(tmp_path: Path, monkeypatch) -> Path:
    """两个引擎的显式拉起命令（定位链第 1 级）都指向 `_RECORDING_WORKER`，能力自述照真实现起子进程问；返回记录文件的路径（没有被拉起过
    时这个文件不存在）。"""
    script = tmp_path / "recording_worker.py"
    script.write_text(_RECORDING_WORKER, encoding="utf-8")
    log = tmp_path / "spawned.jsonl"
    for engine in ("novaact", "midscene"):
        monkeypatch.setenv(f"GHERKAI_WORKER_{engine.upper()}_CMD",
                           f"{shlex.quote(sys.executable)} {shlex.quote(str(script))} {shlex.quote(str(log))} {engine}")
        monkeypatch.delenv(f"GHERKAI_WORKER_{engine.upper()}_CWD", raising=False)
    monkeypatch.setattr(compose, "query_capabilities", _REAL_QUERY_CAPABILITIES)
    return log


@pytest.mark.parametrize("command, given", [*((c, g) for c in sorted(_ARGV_PER_CONFIG_COMMAND) for g in ("flag", "cwd")),
                                            ("doctor --json", "flag")],
                         ids=[*(f"{c}-{g}" for c in sorted(_ARGV_PER_CONFIG_COMMAND) for g in ("flag", "cwd")), "doctor_json-flag"])
def test_config_file_that_is_not_utf8_is_rejected_at_the_entry_like_invalid_toml(tmp_path, monkeypatch, command, given):
    """配置文件的前 9 个字节是「[common]」与换行，第 10 个字节是 0xff：与不是合法 TOML 同样处理（ADR 0053 决策 1），读配置文件的十个命令
    与 doctor --json 都在入口以退出码 2 结束，标准输出为空，标准错误恰为一行、点名这个文件解析之后的绝对路径与第 10 个字节，没有回溯。
    经 --config 显式给出与放在当前目录、命名为 gherkai.toml 同一结果。两个引擎的拉起命令都指向记下每次拉起的假 worker：一个也没有被
    拉起（测试进程没有起任何子进程，记录文件没有建出）；配置文件合法时同一摆法下会问 worker 的命令都拉起它，见
    test_commands_that_ask_the_worker_spawn_the_recording_worker_when_the_config_file_is_valid。"""
    monkeypatch.chdir(tmp_path)
    _feature(tmp_path)
    cfg = tmp_path / ("bin.toml" if given == "flag" else "gherkai.toml")
    cfg.write_bytes(b"[common]\n\xff\xfe\x00 = 1\n")
    argv = (["doctor", "--json"] if command == "doctor --json" else _ARGV_PER_CONFIG_COMMAND[command]) + (
        ["--config", str(cfg)] if given == "flag" else [])
    log = _recording_workers(tmp_path, monkeypatch)
    with spawns() as spawned:
        got = cli_exit(argv)
        assert (got, _argv_of(spawned), log.exists()) == (Exit(2, "", f"配置文件 {cfg.resolve()}{_NOT_UTF8.format(n=10)}"), [], False)


@pytest.mark.parametrize("command", _WORKER_ASKING_COMMANDS)
def test_commands_that_ask_the_worker_spawn_the_recording_worker_when_the_config_file_is_valid(tmp_path, monkeypatch,
                                                                                              command):
    """上一条用例的对照：同一摆法、--config 给的文件只有「[common]」一行（合法）时，run、plan、submit、list-deterministic 各拉起 novaact
    一次问能力自述，doctor 与 list-engines 各拉起两个引擎各一次（假 worker 以 1 退出，命令随之停下，不再拉起）。测试进程起的子进程与
    记录文件里的各行都整份比对：不是 UTF-8 时两者都是空的，说明的是这些命令没有走到问 worker 的那一步。"""
    monkeypatch.chdir(tmp_path)
    _feature(tmp_path)
    cfg = _toml(tmp_path, "[common]\n", name="ok.toml")
    log = _recording_workers(tmp_path, monkeypatch)
    with spawns() as spawned:
        cli_exit(_ARGV_PER_CONFIG_COMMAND[command] + ["--config", str(cfg)])
        engines = ("midscene", "novaact") if command in ("doctor", "list-engines") else ("novaact",)
        script = str(tmp_path / "recording_worker.py")
        assert (_argv_of(spawned), json_lines(log.read_bytes().decode("utf-8"))) == (
            [[sys.executable, script, str(log), engine, "--capabilities"] for engine in engines],
            [[engine, "--capabilities"] for engine in engines])


@pytest.mark.parametrize("command", sorted(_ARGV_PER_CONFIG_COMMAND))
def test_config_file_that_is_not_utf8_names_the_byte_position_after_multibyte_text(tmp_path, monkeypatch, command):
    """无法解码的字节之前有中文时，说明里的位置按字节数（从 1 数起），不按已解码的字符数：「[common]\\n# 中文\\n」是 18 个字节、14 个字符，
    其后的 0xff 是第 19 个字节（按字符计会写成第 15 个）。读配置文件的十个命令经 --config 给出这个文件，都以退出码 2 结束，标准输出为空，
    标准错误恰为点名这个文件与第 19 个字节的一行。"""
    monkeypatch.chdir(tmp_path)
    _feature(tmp_path)
    cfg = tmp_path / "bin.toml"
    cfg.write_bytes("[common]\n# 中文\n".encode("utf-8") + b"\xff = 1\n")
    got = cli_exit(_ARGV_PER_CONFIG_COMMAND[command] + ["--config", str(cfg)])
    assert got == Exit(2, "", f"配置文件 {cfg.resolve()}{_NOT_UTF8.format(n=19)}")


def test_config_file_that_is_not_utf8_ends_the_real_process_without_a_traceback(tmp_path):
    """在独立进程里执行真实的入口 python -m gherkai_cli doctor --json --config <文件>，文件的第 1 个字节就是 0xff：进程以退出码 2 结束，
    标准输出为空，标准错误恰为点名这个文件与第 1 个字节的一行（没有回溯，不靠测试进程替它接住异常）。"""
    cfg = tmp_path / "bin.toml"
    cfg.write_bytes(b"\xff\xfe\x00bad")
    env = {k: v for k, v in os.environ.items() if not k.startswith("GHERKAI_")}
    got = process_exit([sys.executable, "-m", "gherkai_cli", "doctor", "--json", "--config", str(cfg)], env=env, cwd=tmp_path)
    assert got == WorkerExit(2, "", f"配置文件 {cfg.resolve()}{_NOT_UTF8.format(n=1)}")


def test_removed_tunnel_ttl_is_unknown_on_the_command_line_and_in_the_config_file(tmp_path, monkeypatch):
    """submit 不再有 --tunnel-ttl（隧道随持有它的进程退出而关闭，ADR 0035 决策 3）：命令行上给它是不认识的参数，退出码 2；配置文件的
    键由选项派生（ADR 0053 决策 6），同名的键随之成为不认识的键，同样以退出码 2 结束、点名文件、节与键，不提示可用的键里有它。
    argparse 按终端宽度折行用法，终端宽度固定，让用法占一行。"""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COLUMNS", "200")
    feat = str(_feature(tmp_path))
    assert cli_exit(["submit", feat, "--tunnel-ttl", "5"]) == Exit(2, "", (
        "usage: gherkai [-h] [--version] {run,plan,submit,status,explain,list-runs,settle-runs,list-engines,doctor,list-deterministic,"
        "skill,deploy,destroy} ...\n"
        "gherkai: error: unrecognized arguments: --tunnel-ttl 5\n"))
    cfg = _toml(tmp_path, "[common]\ntunnel-ttl = 30\n")
    assert cli_exit(["submit", feat]) == Exit(2, "", (
        f"配置文件 {cfg.resolve()} 的 [common] 里有不认识的键 tunnel-ttl；可用的键：{_COMMON_KEYS_IN_THE_MESSAGE}\n"))


@pytest.mark.parametrize("argv", [["run"], ["run", "f.feature"], ["submit", "f.feature"]],
                         ids=["run-without-feature", "run", "submit"])
@pytest.mark.parametrize("key", ["steps-dir", "report-dir"])
def test_config_path_that_cannot_be_resolved_is_a_config_error(tmp_path, monkeypatch, argv, key):
    """配置文件里的路径解析不了（如含空字符）：以配置错误结束、退出码 2、点名文件与取值，解析路径的内部异常不冒到终端。
    run 没有给 feature 时也是这一句：配置不可用排在缺少 features 之前。"""
    monkeypatch.chdir(tmp_path)
    _feature(tmp_path)
    _toml(tmp_path, f'[common]\nbackend = "local"\n{key} = "\\u0000"\n')
    assert cli_exit(argv) == Exit(2, "", (
        f"配置文件 {(tmp_path / 'gherkai.toml').resolve()} 里的路径 '\\x00' 不是可用的路径，请改成一个有效的路径\n"))


def test_app_entry_path_that_cannot_be_resolved_is_a_config_error(tmp_path, monkeypatch):
    """`[apps.<别名>.<平台>]` 的 file 解析不了时同样是配置错误：退出码 2，点名文件与那一节，内部异常不冒到终端。"""
    monkeypatch.chdir(tmp_path)
    id_key = cfgmod.APP_ID_KEY["android"]
    _toml(tmp_path, f'[apps.demo.android]\nfile = "\\u0000"\n{id_key} = "com.example.demo"\n')
    assert cli_exit(["run", str(_feature(tmp_path))]) == Exit(2, "", (
        f"配置文件 {(tmp_path / 'gherkai.toml').resolve()} 的 [apps.demo.android] 里的路径 '\\x00' 不是可用的路径，"
        "请改成一个有效的路径\n"))


def test_config_numbers_keep_native_types_and_reasons_are_product_language():
    """按 TOML 原生类型校验（ADR 0053 决策 3）：整数给浮点选项成浮点、自定义校验函数拿到数字本身、整数选项收整数；内建类型失败时
    解释器的英文原文不进消息。"""
    p = m._build_parser()

    def conv(dest, raw):
        action = next(a for name in settings.CONFIG_COMMANDS for a in settings.option_actions(p, name) if a.dest == dest)
        return settings.convert_config_value(action, raw, section="common", key=dest.replace("_", "-"), path="x.toml")

    assert typed((conv("grace", 30), conv("default_job_timeout", 600), conv("max_concurrency", 3))) == (30.0, 600.0, 3)
    received = []
    recording = SimpleNamespace(type=lambda v: received.append(type(v)) or v, choices=None, option_strings=["--x"], dest="x", nargs=None)
    assert typed(settings.convert_config_value(recording, 30, section="common", key="x", path="x.toml")) == 30
    assert typed(settings.convert_config_value(recording, 2.5, section="common", key="x", path="x.toml")) == 2.5
    assert received == [int, float]   # 校验函数拿到的是数字本身、不是字符串化再转回
    assert outcome(conv, "max_concurrency", "abc") == Raised(
        cfgmod.ConfigError, "配置文件 x.toml 的 [common] max-concurrency 取值 'abc' 无效：应为整数（要求与命令行选项 --max-concurrency 相同）")
    assert outcome(conv, "grace", "x") == Raised(
        cfgmod.ConfigError, "配置文件 x.toml 的 [common] grace 取值 'x' 无效：应为数字（要求与命令行选项 --grace 相同）")


def test_default_location_absent_is_not_an_error(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    feat = _feature(tmp_path)
    got = cli_exit(["plan", str(feat), "--json"])
    # 引擎答了确定性命中查询、没有命中，step 的派发标注是 null
    scope = f"{feat}:2"
    assert (got.code, json_doc(got.out), got.err) == (0, {
        "default_engine": "novaact", "job_count": 1, "scenario_count": 1, "device_session_count": 0, "devices": {},
        "jobs": [{"scope_id": scope, "scope_name": "a", "engine": "novaact",
                  "scenarios": [{"id": scope, "name": "a",
                                 "steps": [{"index": 0, "keyword": "When", "text": '"做事"', "deterministic": None}]}],
                  "assertion_votes": 1, "timeout_s": 300.0, "target": {"device": "desktop", "ui_kind": "web"},
                  "device_request": None}]}, "")


# ---- 取值顺序（决策 2）----

def test_flag_beats_config_beats_builtin(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    feat = _feature(tmp_path)
    _toml(tmp_path, "[common]\ndefault-engine = 'midscene'\nassertion-votes = 3\n")
    doc = _plan_json([str(feat)], capsys)
    assert doc["default_engine"] == "midscene" and doc["jobs"][0]["assertion_votes"] == 3
    doc = _plan_json([str(feat), "--default-engine", "novaact", "--assertion-votes", "2"], capsys)
    assert doc["default_engine"] == "novaact" and doc["jobs"][0]["assertion_votes"] == 2


def test_builtin_defaults_fill_after_config(tmp_path, monkeypatch):
    """没有配置文件时，配置层之后由内建缺省补齐 run 的引擎、投票数、并发、报告目录、后端与隧道这六项，不写任何输出；其余各项保持命令行
    解析出的值。比的是这一步之后的全部参数，多补或少补一项都照得出。"""
    monkeypatch.chdir(tmp_path)
    parser = m._build_parser()
    feat = _feature(tmp_path)
    args = parser.parse_args(["run", str(feat)])
    assert call_exit(settings.apply_project_config, args, parser) == CallExit(None, "", "")
    assert typed(vars(args)) == {
        "command": "run", "features": [feat], "scope": None, "tags": None, "scenario": None, "json": False, "quiet": False,
        "fail_fast": False, "no_report": False, "config": None,
        "default_engine": "novaact", "assertion_votes": 1, "max_concurrency": 4, "report_dir": "reports", "backend": "local",
        "tunnel": "ngrok",
        "default_job_timeout": None, "grace": None, "expose_local": None, "steps_dir": None, "region": None, "profile": None,
        "android_device_arn": None, "ios_device_arn": None, "device_farm_project_arn": None, "app_bucket": None,
        "project_config": cfgmod.ProjectConfig(path=None, common={}, cloud={}, devices=None, apps={}),
        "config_origin": "未使用配置文件", "config_values": {}, "config_filled": set()}
    assert args.project_config is cfgmod.NO_CONFIG


def test_config_steps_dir_sits_below_env_and_is_relative_to_config_dir(tmp_path, monkeypatch):
    cfg_dir = tmp_path / "proj"; (cfg_dir / "my-steps").mkdir(parents=True)
    env_steps = tmp_path / "env-steps"; env_steps.mkdir()
    _toml(cfg_dir, "[common]\nsteps-dir = 'my-steps'\n")
    monkeypatch.chdir(tmp_path)  # CWD 不是配置文件目录：相对路径仍按配置文件目录解析
    parser = m._build_parser()
    args = parser.parse_args(["plan", str(_feature(tmp_path)), "--config", str(cfg_dir / "gherkai.toml")])
    monkeypatch.delenv("GHERKAI_STEPS_DIR", raising=False)
    assert settings.apply_project_config(args, parser) is None
    assert m._steps_dir_or_error(args) == (str((cfg_dir / "my-steps").resolve()), None)
    monkeypatch.setenv("GHERKAI_STEPS_DIR", str(env_steps))
    assert m._steps_dir_or_error(args) == (str(env_steps.resolve()), None)   # 环境变量胜过配置文件


def test_config_steps_dir_that_is_not_a_directory_exits_2(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cfg = _toml(tmp_path, "[common]\nsteps-dir = 'missing'\n")
    assert cli_exit(["plan", str(_feature(tmp_path))]) == Exit(2, "", (
        f"配置文件 {cfg.resolve()} 的 steps-dir='{(tmp_path / 'missing').resolve()}' 不是目录：其中的确定性 step 一条都加载不了。"
        "静默跳过等于把这些 step 悄悄换成 AI 判定（可能假绿），故拒绝运行\n"))


def test_config_prefix_sits_below_env_and_flag(tmp_path, monkeypatch):
    """[cloud] prefix 经 config 形参进解析链：没有环境变量时生效、AWS_RESOURCE_PREFIX 在时让位、--prefix 最高。backend 由配置文件给出，
    status 走云端。三个前缀各有一个 moto 里的后端（数据版本参数与 runs 表，表里没有 run r）：每次都以退出码 2 结束、说没有找到这个 run，
    发出的请求读的是所选前缀推出的数据版本参数与 runs 表。"""
    import boto3
    from moto import mock_aws

    monkeypatch.chdir(tmp_path)
    _toml(tmp_path, "[common]\nbackend = 'cloud'\n[cloud]\nprefix = 'cfg-'\n")
    monkeypatch.setattr(compose, "resolve_region", lambda r, p, **kw: "us-east-1")
    not_found = Exit(2, "", "未找到 run：r（--prefix、--region 与所用的 profile 是否与提交这个 run 的 submit 一致？）\n")

    def reads_of_run_r(prefix: str) -> list:
        return [AwsRequest("ssm", "GetParameter", {"Name": f"/{prefix}backend/data-versions"}),
                AwsRequest("dynamodb", "GetItem", {
                    "TableName": f"{prefix}runs", "Key": {"run_id": "r", "item_type": "META"}, "ConsistentRead": True,
                    "ProjectionExpression": "#sv, #cv, #dl",
                    "ExpressionAttributeNames": {"#sv": "schema_version", "#cv": "cli_version", "#dl": "deadline_at"}}),
                AwsRequest("dynamodb", "GetItem", {"TableName": f"{prefix}runs", "Key": {"run_id": "r", "item_type": "STATE"},
                                                   "ConsistentRead": True})]

    with mock_aws():
        for prefix in ("cfg-", "env-", "flag-"):
            boto3.client("ssm", region_name="us-east-1").put_parameter(
                Name=f"/{prefix}backend/data-versions", Type="String",
                Value=json.dumps({"run_record_format": 2, "worker_protocol": 2, "backend_interface": 1}))
            boto3.client("dynamodb", region_name="us-east-1").create_table(
                TableName=f"{prefix}runs", BillingMode="PAY_PER_REQUEST",
                KeySchema=[{"AttributeName": "run_id", "KeyType": "HASH"}, {"AttributeName": "item_type", "KeyType": "RANGE"}],
                AttributeDefinitions=[{"AttributeName": "run_id", "AttributeType": "S"},
                                      {"AttributeName": "item_type", "AttributeType": "S"}])
        requests = aws_requests(monkeypatch)
        from_config = cli_exit(["status", "r"])
        monkeypatch.setenv("AWS_RESOURCE_PREFIX", "env-")
        from_env = cli_exit(["status", "r"])
        from_flag = cli_exit(["status", "r", "--prefix", "flag-"])
        seen = list(requests)
    assert (from_config, from_env, from_flag, seen) == (
        not_found, not_found, not_found, reads_of_run_r("cfg-") + reads_of_run_r("env-") + reads_of_run_r("flag-"))


def test_cloud_section_is_silent_under_local_backend(tmp_path, monkeypatch):
    """run 在本机执行，配置文件里的 [cloud] 一节（worker-variant 与 prefix）对它不起作用：照常执行，标准错误里没有说这一节本次未生效
    的提示。"""
    monkeypatch.chdir(tmp_path)
    run_id = "20300102T030405Z-abcdef"
    monkeypatch.setattr(compose, "new_run_id", lambda at=None: run_id)   # run 标识带随机尾，固定下来才能整份比
    _toml(tmp_path, "[cloud]\nworker-variant = 'with-steps'\nprefix = 'x-'\n")
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
    feat = _feature(tmp_path)
    got = cli_exit(["run", str(feat), "--no-report"])
    assert (got.code, parse_output(got.out), got.err) == (
        0,
        ["", Tree([(0, "运行结果  总状态: passed"), (1, "总墙钟时长: 0.0s"), (1, f"job '{feat}:2': passed")])],
        ("plan: 1 job(s)  (default_engine=novaact)\n"
         f"  - scope='{feat}:2' engine=novaact target=desktop/web scenarios=1\n"
         f"run_id={run_id}  开始运行：启动 worker 建立AgentCore 云端浏览器会话（将产生 AWS 费用）  max_concurrency=4 "
         "default_job_timeout=按目标缺省 ...\n"
         f"[core {feat}:2:event] scope_started\n"))


_GRACE_NOTICE = "[common] grace 本次未生效"


@pytest.mark.parametrize("argv, body, applied, notice", [
    (["run", "F"], "[common]\ngrace = 300\n", 300.0, False),                                     # 本机后端照常生效
    (["run", "F", "--backend", "cloud"], "[common]\ngrace = 300\n", None, False),                # 云端：跳过；run 由入口以退出码 2 结束，不另提示
    (["run", "F"], "[common]\nbackend = 'cloud'\ngrace = 300\n", None, False),                   # 后端由配置给出同样按云端处理
    (["submit", "F", "--backend", "cloud"], "[common]\ngrace = 300\n", None, True),              # submit 没有 --grace，云端照样提示
    (["submit", "F", "--backend", "cloud"], "[common]\ngrace = 'abc'\n", None, True),            # 用不到的值不做校验、不拦
    (["submit", "F"], "[common]\ngrace = 300\n", None, False),                                    # 本机提交：对当前命令不适用，静默忽略
    (["status", "r", "--backend", "cloud"], "[common]\ngrace = 300\n", None, False),             # 只在提交命令上提示
])
def test_config_grace_only_applies_to_local_backend(tmp_path, monkeypatch, argv, body, applied, notice):
    """[common] grace 只对本机后端起作用：--backend cloud 下配置层跳过、不写进 args、不做校验，submit 上提示一句
    （ADR 0053 决策 3「只对本机后端起作用的 [common] 键」条）；本机后端照常取文件里的值。run 给出云端后端时由入口以退出码 2 结束、
    指向 submit（同决策「[common] 的 backend 设为 cloud 时」条），配置层不为它提示。"""
    monkeypatch.chdir(tmp_path)
    cfg = _toml(tmp_path, body)
    parser = m._build_parser()
    args = parser.parse_args([str(_feature(tmp_path)) if a == "F" else a for a in argv])
    expected_err = (f"注：配置文件 {cfg.resolve()} 的 [common] grace 本次未生效：grace 只对本机运行起作用，云端 worker 的停止宽限由部署时的 "
                    "gherkai deploy --stop-timeout 决定\n") if notice else ""
    assert call_exit(settings.apply_project_config, args, parser) == CallExit(None, "", expected_err)
    assert typed(getattr(args, "grace", None)) == applied
    assert ("grace" in args.config_filled) is (applied is not None)


def test_config_backend_cloud_makes_run_exit_2_and_leaves_cloud_submit_unblocked(tmp_path, monkeypatch):
    """配置文件 [common] backend 设为 cloud（ADR 0053 决策 3「[common] 的 backend 设为 cloud 时」条；ADR 0016 决策 A）：run 与命令行给出
    --backend cloud 时相同，以退出码 2 结束并指向 submit，说明点名配置文件与键、另说怎样在本机执行；一次云端调用都不发、不落库，
    文件里的 grace 也不为 run 提示。给 --backend local 即照常在本机执行（选项优先于配置文件）。同一份文件下云端 submit 照常提交，
    文件里的 grace 只提示一句、不拦。run 标识带随机尾，按建立的先后固定成两个，输出才能整份比。"""
    from test_backend_cloud import _patch_cloud_handles

    monkeypatch.chdir(tmp_path)
    run_ids = iter(["20300102T030405Z-aaaaaa", "20300102T030405Z-bbbbbb"])
    monkeypatch.setattr(compose, "new_run_id", lambda at=None: next(run_ids))
    cfg = _toml(tmp_path, "[common]\nbackend = 'cloud'\ngrace = 300\n")
    record: list = []
    _, _, preflight_calls = _patch_cloud_handles(monkeypatch, record)
    called = []
    monkeypatch.setattr(m, "schedule", lambda *a, **k: called.append(1))
    feat = str(_feature(tmp_path))
    reports = tmp_path / "reports"
    # 整份比对：句子点名配置文件与键，接着说怎样在本机执行；文件里的 grace 不为 run 提示
    assert cli_exit(["run", feat, "--report-dir", str(reports)]) == Exit(2, "", (
        f"gherkai run 只在本机执行，不支持云端后端（配置文件 {cfg.resolve()} 的 [common] backend 给出的是 cloud）：要在云端后端执行，"
        "请用 gherkai submit --backend cloud 提交（按要提交到的后端给出 --prefix、--region 与 --profile），再用提交成功时给出的 status "
        "命令查看进度；要在本机执行，给 --backend local（命令行选项优先于配置文件）。\n"))
    assert called == [] and record == [] and preflight_calls == [] and not reports.exists()

    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
    got = cli_exit(["run", feat, "--backend", "local", "--report-dir", str(reports), "--quiet"])
    run_dir = (reports / "20300102T030405Z-aaaaaa").resolve()
    assert (got.code, parse_output(got.out), got.err) == (
        0,
        ["", Tree([(0, "运行结果  总状态: passed"), (1, "总墙钟时长: 0.0s"), (1, f"job '{feat}:2': passed")])],
        ("plan: 1 job(s)  (default_engine=novaact)\n"
         f"  - scope='{feat}:2' engine=novaact target=desktop/web scenarios=1\n"
         "run_id=20300102T030405Z-aaaaaa  开始运行：启动 worker 建立AgentCore 云端浏览器会话（将产生 AWS 费用）  max_concurrency=4 "
         "default_job_timeout=按目标缺省 ...\n"
         "\n"
         f"报告: {(run_dir / 'index.html').as_uri()}\n"
         f"运行元信息: {(run_dir / 'run_meta.json').as_uri()}、{(run_dir / 'run_state.json').as_uri()}\n"
         f"判定明细: {(run_dir / 'jobs').as_uri()}\n"
         f"worker 日志: {(run_dir / 'worker.log').as_uri()}\n"))
    assert cli_exit(["submit", feat, "--region", "us-east-1"]) == Exit(0, "20300102T030405Z-bbbbbb\n", (   # 后端由同一份配置给出：云端
        f"注：配置文件 {cfg.resolve()} 的 [common] grace 本次未生效：grace 只对本机运行起作用，云端 worker 的停止宽限由部署时的 "
        "gherkai deploy --stop-timeout 决定\n"
        "plan: 1 job(s)  (default_engine=novaact)\n"
        "novaact: variant base · digest sha256:abababababab · revision arn:aws:ecs:us-east-1:111122223333:task-definition/"
        "gherkai-novaact-worker:7\n"
        "已提交到云端（提交记录已落库，云端已接管推进，可关机）。查进度：gherkai status 20300102T030405Z-bbbbbb --backend cloud "
        "--prefix gherkai- --region us-east-1 --report-dir reports\n"))


def test_report_dir_relative_to_config_dir_only_for_local_backend(tmp_path, monkeypatch):
    cfg_dir = tmp_path / "proj"; cfg_dir.mkdir()
    _toml(cfg_dir, "[common]\nreport-dir = 'out'\n")
    monkeypatch.chdir(tmp_path)
    parser = m._build_parser()
    cfg = str(cfg_dir / "gherkai.toml")
    local = parser.parse_args(["submit", str(_feature(tmp_path)), "--config", cfg])
    assert settings.apply_project_config(local, parser) is None
    assert local.report_dir == str((cfg_dir / "out").resolve())
    cloud = parser.parse_args(["submit", str(_feature(tmp_path)), "--config", cfg, "--backend", "cloud"])
    assert settings.apply_project_config(cloud, parser) is None
    assert cloud.report_dir == "out"   # 云端是桶内键前缀，原样
    flagged = parser.parse_args(["submit", str(_feature(tmp_path)), "--config", cfg, "--report-dir", "rel"])
    assert settings.apply_project_config(flagged, parser) is None
    assert flagged.report_dir == "rel"  # 选项给的路径仍相对当前目录、不碰


def test_local_run_from_subdir_lands_report_under_config_dir(tmp_path, monkeypatch):
    """在配置文件目录的子目录里执行 run：配置文件里相对的 report-dir 按配置文件所在的目录解析，报告落在那里的 out/ 之下，子目录里什么
    也没有写。run 标识带随机尾，固定下来才能整份比输出。"""
    cfg_dir = tmp_path / "proj"; sub = cfg_dir / "sub"; sub.mkdir(parents=True)
    _toml(cfg_dir, "[common]\nreport-dir = 'out'\n")
    monkeypatch.chdir(sub)
    run_id = "20300102T030405Z-abcdef"
    monkeypatch.setattr(compose, "new_run_id", lambda at=None: run_id)
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
    feat = _feature(tmp_path)
    got = cli_exit(["run", str(feat), "--config", "../gherkai.toml"])
    run_dir = (cfg_dir / "out" / run_id).resolve()
    assert (got.code, parse_output(got.out), got.err) == (
        0,
        ["", Tree([(0, "运行结果  总状态: passed"), (1, "总墙钟时长: 0.0s"), (1, f"job '{feat}:2': passed")])],
        ("plan: 1 job(s)  (default_engine=novaact)\n"
         f"  - scope='{feat}:2' engine=novaact target=desktop/web scenarios=1\n"
         f"run_id={run_id}  开始运行：启动 worker 建立AgentCore 云端浏览器会话（将产生 AWS 费用）  max_concurrency=4 "
         "default_job_timeout=按目标缺省 ...\n"
         f"[core {feat}:2:event] scope_started\n"
         "\n"
         f"报告: {(run_dir / 'index.html').as_uri()}\n"
         f"运行元信息: {(run_dir / 'run_meta.json').as_uri()}、{(run_dir / 'run_state.json').as_uri()}\n"
         f"判定明细: {(run_dir / 'jobs').as_uri()}\n"))
    assert (run_dir / "run_meta.json").is_file(), "报告应落在配置文件目录下的 out/"
    assert tree(sub) == {".": Dir()}


def test_submit_local_hands_the_config_region_to_the_background_advancer(tmp_path, monkeypatch, inline_children):
    """本机后台推进进程不读配置文件（ADR 0053 决策 1）：提交侧按「选项 > 环境变量 > 配置文件」解析后的 region 经标准输入交给它，
    它装配引擎时用的就是这个值；它的工作目录里另有一份写着别的 region 的配置文件也不影响。run 标识带随机尾，按提交的先后固定成两个，
    提交的输出才能整份比。"""
    import gherkai_runtime.detached as detached

    monkeypatch.chdir(tmp_path)
    _toml(tmp_path, "[common]\nregion = 'eu-west-1'\n")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _toml(elsewhere, "[common]\nregion = 'sa-east-1'\n")
    inline_children.before_child = lambda child: os.chdir(elsewhere)
    monkeypatch.delenv("AWS_REGION", raising=False)
    run_ids = iter(["20300102T030405Z-aaaaaa", "20300102T030405Z-bbbbbb"])
    monkeypatch.setattr(compose, "new_run_id", lambda at=None: next(run_ids))
    engine_regions: list = []
    monkeypatch.setattr(compose, "build_engines", lambda **kw: engine_regions.append(kw["region"]) or {})  # 不起 worker
    monkeypatch.setattr(detached, "advance_local_run", lambda advancer, meta, **kw: None)

    def submit_and_wait_for_the_advancer(run_id: str) -> None:
        os.chdir(tmp_path)   # 上一次的后台推进进程把工作目录换到了别处
        assert cli_exit(["submit", str(_feature(tmp_path)), "--report-dir", str(tmp_path / "r")]) == Exit(0, f"{run_id}\n", (
            "plan: 1 job(s)  (default_engine=novaact)\n"
            f"已提交（本机后台推进中）。查进度：gherkai status {run_id} --backend local --report-dir {(tmp_path / 'r').resolve()}\n"))
        inline_children.children[-1].wait()

    submit_and_wait_for_the_advancer("20300102T030405Z-aaaaaa")
    monkeypatch.setenv("AWS_REGION", "ap-south-1")
    submit_and_wait_for_the_advancer("20300102T030405Z-bbbbbb")
    assert engine_regions == ["eu-west-1", "ap-south-1"]   # 第二次：环境变量胜过配置文件


# ---- doctor（决策 1）----

@pytest.mark.parametrize("side", [[], ["--backend", "cloud"]], ids=["local", "cloud"])
def test_doctor_shows_loaded_config_file_or_none(side, tmp_path, monkeypatch):
    """config.file 一行两边都出（ADR 0041 决策四「组件与归属」`config` 一条）：本次加载的配置文件路径，或「未使用配置文件」，可选、
    只作展示。比整份文档：其余各行不因有没有配置文件而变。查云端时凭证链为空，身份一行必修失败。"""
    _fake_locator(monkeypatch)
    _no_provider(monkeypatch)
    monkeypatch.setattr(m, "_installed_version", lambda: "1.5.0")
    monkeypatch.chdir(tmp_path)

    def rows(config_file: str) -> list:
        head = [("✓", "cli.version", False, f"gherkai 1.5.0，Python {platform.python_version()}"),
                ("✓", "config.file", False, config_file)]
        if not side:
            return [*head, *_LOCAL_ENGINES, _REGION_FROM_ENV]
        return [*head, _REGION_FROM_ENV, ("✗", "aws.identity", True, _NO_CREDENTIALS),
                ("·", "backend.reachability", False, "未查：AWS 身份检查未通过"),
                ("·", "provider.deploy-aws", False, "未装 [deploy-aws] extra（只有部署方需要）")]

    ok = not side
    got = cli_exit(["doctor", "--json", *side])
    assert (got.code, json_doc(got.out), got.err) == (0 if ok else 2, _doctor_doc(rows(_NO_CONFIG), ok), "")
    cfg = _toml(tmp_path, "[common]\ndefault-engine = 'novaact'\n")
    got = cli_exit(["doctor", "--json", *side])
    assert (got.code, json_doc(got.out), got.err) == (0 if ok else 2, _doctor_doc(rows(str(cfg.resolve())), ok), "")


# ---- [devices] / [apps] 的形态（决策 3、6）----

# 各格的第二项是标准错误那一句在配置文件的路径之后的部分（不含末尾的换行）
@pytest.mark.parametrize("body, reason", [
    ("[devices.android]\narn = 'arn:x'\nos-version = '14'\n",
     " 的 [devices.android] 里 arn 与 os-version 只能给一个（指定一台设备，或按系统版本挑选），现在两个都给了"),
    ("[devices.android]\nbilling-method = 'METERED'\n",
     " 的 [devices.android] 须给 arn（指定一台设备）或 os-version（按系统版本挑选）之一"),
    ("[devices.ios]\nos-version = 18.6\n",
     ' 的 [devices.ios] os-version = 18.6 要写成字符串、加引号（os-version = "18.6"），否则会被当作数字读、版本号末尾的 0 会丢失'),
    ("[devices.ios]\nos-version = '18.6-beta'\n", " 的 [devices.ios] os-version '18.6-beta' 要写成点分的版本号，如 \"18\" 或 \"18.6\""),
    ("[devices]\nbilling-method = 'FREE'\n", " 的 [devices] billing-method 只能是 METERED 或 UNMETERED，现为 'FREE'"),
    ("[devices]\nacquire-timeout-s = 4000\n", " 的 [devices] acquire-timeout-s 须为 1 到 3600 之间的秒数，现为 4000"),
    ("[devices]\nproject-arn = ''\n", " 的 [devices] project-arn 须为非空文本，现为 ''"),
    ("[devices.windows]\narn = 'x'\n",
     " 的 [devices] 里有不认识的键 windows；可用的键：billing-method、acquire-timeout-s、project-arn、app-bucket，"
     "以及平台子表 [devices.android] / [devices.ios]"),
    ("[devices.android]\nmodel = 'pixel'\n", " 的 [devices.android] 里有不认识的键 model；可用的键：arn、os-version、billing-method"),
    ("[apps.wiki]\nandroid = { file = 'a.apk' }\n", " 的 [apps.wiki.android] 缺 package（Android 包名；要显式给出，不由安装包推断）"),
    ("[apps.wiki]\nios = { file = 'a.ipa' }\n", " 的 [apps.wiki.ios] 缺 bundle-id（iOS bundle id；要显式给出，不由安装包推断）"),
    ("[apps.wiki]\nandroid = { package = 'org.x' }\n", " 的 [apps.wiki.android] 缺 file（安装包路径，相对配置文件所在目录）"),
    ("[apps.wiki]\nwindows = { file = 'a', package = 'b' }\n", " 的 [apps.wiki] 下只认 android 与 ios 两个平台，现有 windows"),
    ("[apps.wiki]\nandroid = { file = 'a.apk', package = 'org.x', extra = 1 }\n",
     " 的 [apps.wiki.android] 里有不认识的键 extra；可用的键：file、package"),
], ids=["arn-and-os-version", "neither-arn-nor-os-version", "os-version-as-number", "os-version-not-dotted", "billing-method-unknown",
        "acquire-timeout-too-long", "project-arn-empty", "unknown-platform-in-devices", "unknown-key-in-platform",
        "android-app-without-package", "ios-app-without-bundle-id", "app-without-file", "unknown-platform-in-apps",
        "unknown-key-in-app"])
def test_devices_and_apps_shape_errors_exit_2(tmp_path, monkeypatch, body, reason):
    monkeypatch.chdir(tmp_path)
    _toml(tmp_path, body)
    assert cli_exit(["plan", str(_feature(tmp_path))]) == Exit(2, "", f"配置文件 {(tmp_path / 'gherkai.toml').resolve()}{reason}\n")


def test_devices_and_apps_parse_into_typed_config(tmp_path):
    cfg = _toml(tmp_path, (
        "[devices]\nbilling-method = 'METERED'\nacquire-timeout-s = 900\nproject-arn = 'arn:aws:devicefarm:us-west-2:123456789012:project:p'\n"
        "app-bucket = 'my-apps'\n[devices.android]\narn = 'arn:aws:devicefarm:us-west-2::device:d'\nbilling-method = 'UNMETERED'\n"
        "[devices.ios]\nos-version = '18.6'\n[apps.wiki]\nandroid = { file = 'build/app.apk', package = 'org.wikipedia' }\n"
        "ios = { file = 'build/Wikipedia.ipa', bundle-id = 'org.wikimedia.wikipedia' }\n"))
    pc = cfgmod.load_project_config(cfg, common_keys=set(), cloud_keys=set())
    assert typed(pc) == cfgmod.ProjectConfig(
        path=cfg, common={}, cloud={},
        devices=cfgmod.DevicesConfig(
            billing_method="METERED", acquire_timeout_s=900.0, project_arn="arn:aws:devicefarm:us-west-2:123456789012:project:p",
            app_bucket="my-apps",
            platforms={"android": cfgmod.DevicePlatformConfig(arn="arn:aws:devicefarm:us-west-2::device:d", os_version=None,
                                                              billing_method="UNMETERED"),
                       "ios": cfgmod.DevicePlatformConfig(arn=None, os_version="18.6", billing_method=None)}),
        apps={"wiki": {   # 安装包的路径相对配置文件目录
            "android": cfgmod.AppPlatformConfig(file=(tmp_path / "build" / "app.apk").resolve(), app_id="org.wikipedia"),
            "ios": cfgmod.AppPlatformConfig(file=(tmp_path / "build" / "Wikipedia.ipa").resolve(), app_id="org.wikimedia.wikipedia")}})
    assert pc.app_ids() == {"wiki": {"android": "org.wikipedia", "ios": "org.wikimedia.wikipedia"}}


def test_billing_method_platform_table_then_top_level_then_builtin_default(tmp_path):
    """计费方式的来源顺序（决策 3）：平台子表覆盖 [devices] 顶层，两处都没有给出时取 CLI 的内建缺省。"""
    def load(body):
        return cfgmod.load_project_config(_toml(tmp_path, body), common_keys=set(), cloud_keys=set())

    pc = load("[devices]\nbilling-method = 'UNMETERED'\n[devices.android]\narn = 'arn:aws:devicefarm:us-west-2::device:d'\nbilling-method = 'METERED'\n")
    assert (devsel.billing_method_for("android", pc), devsel.billing_method_for("ios", pc)) == ("METERED", "UNMETERED")
    assert devsel.billing_method_for("android", load("[devices]\nacquire-timeout-s = 900\n")) == cfgmod.DEFAULT_BILLING_METHOD
    assert devsel.billing_method_for("ios", cfgmod.NO_CONFIG) == cfgmod.DEFAULT_BILLING_METHOD


def _single_device_scope_plan_doc(feature: Path, *, devices: dict, timeout_s: float, target: dict) -> dict:
    """只有一个场景、场景在 feature 第 3 行（第 1 行是 @device 一类的标签）的 feature 由 plan --json 给出的整份文档：设备段、这个 job
    的墙钟预算与测试目标按用例给出，其余各项是这样一个 feature 的固定内容。"""
    scope = f"{feature}:3"
    return {"default_engine": "novaact", "job_count": 1, "scenario_count": 1, "device_session_count": 1, "devices": devices,
            "jobs": [{"scope_id": scope, "scope_name": "a", "engine": "novaact",
                      "scenarios": [{"id": scope, "name": "a", "steps": [{"index": 0, "keyword": "When", "text": '"做事"'}]}],
                      "assertion_votes": 1, "timeout_s": timeout_s, "target": target, "device_request": None}]}


def _single_device_scope_plan_tree(feature: Path, *, device_line: str, target: str) -> list:
    """同一个 feature 由 plan 给出的人读输出经 parse_output 读出的整份内容：一棵树，设备那一行与 job 的测试目标按用例给出。"""
    scope = f"{feature}:3"
    return [Tree([(0, "plan（用例预检，未执行）  1 job(scope)  ·  1 scenario  ·  远程访问会话 1  ·  default_engine=novaact"),
                  (1, device_line),
                  (1, f"job scope='{scope}' (name='a') engine=novaact target={target}"),
                  (2, f"scenario '{scope}'  (1 step)"),
                  (3, '[0] When "做事"')])]


# 设备 feature 没有指定 Android 设备时 plan 在标准错误上的提醒
_ANDROID_DEVICE_UNSPECIFIED = ("这个 run 里有在 Android 设备上执行的 scope，但没有指定用哪台设备。请在 gherkai.toml 的 [devices.android] "
                               "里给出 arn 或 os-version，或用 --android-device-arn 指定。\n")
# 确定性匹配的查询换成 `_no_match` 时 plan 在标准错误上的降级说明
_NOVAACT_ANNOTATION_DEGRADED = ("（标注降级）引擎 novaact 的确定性命中查询失败，该引擎 step 无派发标注：引擎 novaact 的确定性 step "
                                "查询超时（60s）\n")
# plan 的人读输出里没有指定 Android 设备时设备那一行
_ANDROID_DEVICE_UNSPECIFIED_LINE = ("设备 android：未指定（run / submit 会以退出码 2 结束；在 gherkai.toml 的 [devices.android] 给出 arn "
                                    "或 os-version，或用 --android-device-arn 指定）")


def test_apps_table_reaches_plan_as_alias_to_app_id(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "app.apk").write_bytes(b"x")   # plan 只核对安装包存在
    _toml(tmp_path, "[apps.wiki]\nandroid = { file = 'app.apk', package = 'org.wikipedia' }\n")
    monkeypatch.setattr(compose, "query_capabilities", _android_caps)
    monkeypatch.setattr(compose, "match_deterministic", _no_match)
    feat = _feature(tmp_path, "@device:android @app:wiki\nFeature: F\n  Scenario: a\n    When \"做事\"\n")
    got = cli_exit(["plan", str(feat), "--json"])
    target = {"device": "android", "ui_kind": "app", "app": {"alias": "wiki", "app_id": "org.wikipedia"}}
    assert (got.code, json_doc(got.out), got.err) == (
        0, _single_device_scope_plan_doc(feat, devices={"android": None}, timeout_s=1500.0, target=target),
        _ANDROID_DEVICE_UNSPECIFIED + _NOVAACT_ANNOTATION_DEGRADED)
    got = cli_exit(["plan", str(feat)])
    assert (got.code, parse_output(got.out), got.err) == (
        0, _single_device_scope_plan_tree(feat, device_line=_ANDROID_DEVICE_UNSPECIFIED_LINE, target="android/app:wiki"),
        _ANDROID_DEVICE_UNSPECIFIED + _NOVAACT_ANNOTATION_DEGRADED)
    feat2 = _feature(tmp_path, "@device:ios @app:wiki\nFeature: F\n  Scenario: a\n    When \"做事\"\n")
    # 别名缺本平台条目：core 的契约错误、指向配置文件
    assert cli_exit(["plan", str(feat2)]) == Exit(2, "", (
        f"用例预检未通过，拒绝运行：scope '{feat2}:3' 的 @app:wiki 在 [apps] 里没有 ios 平台的条目：请在 gherkai.toml 的 [apps.wiki.ios] "
        "下给出安装包与包名或 bundle id。\n"))


def test_acquire_timeout_from_config_moves_device_default_and_floor(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _toml(tmp_path, "[devices]\nacquire-timeout-s = 900\n")
    monkeypatch.setattr(compose, "query_capabilities", _android_caps)
    monkeypatch.setattr(compose, "match_deterministic", _no_match)
    feat = _feature(tmp_path, DEVICE_FEATURE)
    got = cli_exit(["plan", str(feat), "--json"])
    assert (got.code, json_doc(got.out), got.err) == (
        0, _single_device_scope_plan_doc(feat, devices={"android": None}, timeout_s=1800.0,   # 900 + 900
                                         target={"device": "android", "ui_kind": "web"}),
        _ANDROID_DEVICE_UNSPECIFIED + _NOVAACT_ANNOTATION_DEGRADED)
    assert cli_exit(["plan", str(feat), "--default-job-timeout", "1000"]) == Exit(2, "", (   # 下限 1080 秒：900 + 180
        f"用例预检未通过，拒绝运行：scope '{feat}:3' 的 job 墙钟预算 1000 秒（来自 --default-job-timeout 1000）低于设备目标的下限 1080 秒："
        "获取设备就可能用掉大部分预算，还没开始执行就会被判超时。请把 --default-job-timeout 调到至少 1080 秒或不给它（设备 scope 走缺省 "
        "1800 秒）；只想改这个 scope 就在它的场景上标 @timeout:1080 或更大。\n"))


# ---- 设备选择与设备请求（ADR 0053 决策 4、ADR 0048 决策 3、ADR 0051 决策 2）----

DEV_ARN = "arn:aws:devicefarm:us-west-2::device:D1"
PROJECT_ARN = "arn:aws:devicefarm:us-west-2:111111111111:project:p-1"


def _android_env(monkeypatch):
    monkeypatch.setattr(compose, "query_capabilities", _android_caps)
    monkeypatch.setattr(compose, "match_deterministic", _no_match)
    monkeypatch.delenv("GHERKAI_ANDROID_DEVICE_ARN", raising=False)
    monkeypatch.delenv("GHERKAI_DEVICE_FARM_PROJECT_ARN", raising=False)


def test_device_flags_are_on_run_and_submit_and_only_device_arns_on_plan():
    parser = m._build_parser()
    for name in ("run", "submit"):
        assert set(DEVICE) <= {s for a in settings.subparser(parser, name)._actions for s in a.option_strings}
    plan_flags = {s for a in settings.subparser(parser, "plan")._actions for s in a.option_strings}
    assert {"--android-device-arn", "--ios-device-arn"} <= plan_flags
    assert not ({"--device-farm-project-arn", "--app-bucket"} & plan_flags)   # 对 plan 的输出没有作用、不收


def test_device_selection_precedence_flag_env_config(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _android_env(monkeypatch)
    _toml(tmp_path, "[devices.android]\nos-version = '14'\n")
    feat = _feature(tmp_path, DEVICE_FEATURE)
    cfg_path = (tmp_path / "gherkai.toml").resolve()
    android_web = {"device": "android", "ui_kind": "web"}

    def plan_json(*argv: str):
        got = cli_exit(["plan", *argv, "--json"])
        return got.code, json_doc(got.out), got.err

    from_config = {"os_version": "14", "source": f"配置文件 {cfg_path} 的 [devices.android] os-version"}
    assert plan_json(str(feat)) == (
        0, _single_device_scope_plan_doc(feat, devices={"android": from_config}, timeout_s=1500.0, target=android_web),
        _NOVAACT_ANNOTATION_DEGRADED)
    monkeypatch.setenv("GHERKAI_ANDROID_DEVICE_ARN", DEV_ARN)
    assert plan_json(str(feat)) == (
        0, _single_device_scope_plan_doc(feat, devices={"android": {"arn": DEV_ARN, "source": "环境变量 GHERKAI_ANDROID_DEVICE_ARN"}},
                                         timeout_s=1500.0, target=android_web),
        _NOVAACT_ANNOTATION_DEGRADED)
    flag_arn = "arn:aws:devicefarm:us-west-2::device:D2"
    assert plan_json(str(feat), "--android-device-arn", flag_arn) == (
        0, _single_device_scope_plan_doc(feat, devices={"android": {"arn": flag_arn, "source": "--android-device-arn"}},
                                         timeout_s=1500.0, target=android_web),
        _NOVAACT_ANNOTATION_DEGRADED)
    got = cli_exit(["plan", str(feat), "--android-device-arn", flag_arn])
    assert (got.code, parse_output(got.out), got.err) == (
        0, _single_device_scope_plan_tree(feat, device_line=f"设备 android：{flag_arn}（来自 --android-device-arn）", target="android/web"),
        _NOVAACT_ANNOTATION_DEGRADED)
    monkeypatch.delenv("GHERKAI_ANDROID_DEVICE_ARN", raising=False)
    got = cli_exit(["plan", str(feat)])
    assert (got.code, parse_output(got.out), got.err) == (
        0, _single_device_scope_plan_tree(feat, device_line=(
            f"设备 android：按系统版本 14 挑选（来自 配置文件 {cfg_path} 的 [devices.android] os-version；命中 14 与 14.x，"
            "设备池新增版本时实际分到的版本可能改变，写全版本号可以固定）"), target="android/web"),
        _NOVAACT_ANNOTATION_DEGRADED)


def test_os_version_selection_label_always_carries_match_range_and_pinning_hint():
    """plan 不调用 Device Farm、无从判断某个值是否已写全，所以按系统版本挑选的平台一律注明命中范围并提示写全版本号可以固定。"""
    hint = "设备池新增版本时实际分到的版本可能改变，写全版本号可以固定"
    for version in ("18", "18.6.2"):
        label = devsel.selection_label(devsel.DeviceSelection("ios", "配置文件", os_version=version), "ios")
        assert f"命中 {version} 与 {version}.x" in label and hint in label
    assert hint not in devsel.selection_label(devsel.DeviceSelection("ios", "配置文件", arn=DEV_ARN), "ios")


def test_unspecified_device_plan_warns_but_run_and_submit_exit_2_before_any_cloud_call(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _android_env(monkeypatch)
    feat = _feature(tmp_path, DEVICE_FEATURE)
    got = cli_exit(["plan", str(feat), "--json"])
    assert (got.code, json_doc(got.out), got.err) == (
        0, _single_device_scope_plan_doc(feat, devices={"android": None}, timeout_s=1500.0, target={"device": "android", "ui_kind": "web"}),
        _ANDROID_DEVICE_UNSPECIFIED + _NOVAACT_ANNOTATION_DEGRADED)
    got = cli_exit(["plan", str(feat)])
    assert (got.code, parse_output(got.out), got.err) == (
        0, _single_device_scope_plan_tree(feat, device_line=_ANDROID_DEVICE_UNSPECIFIED_LINE, target="android/web"),
        _ANDROID_DEVICE_UNSPECIFIED + _NOVAACT_ANNOTATION_DEGRADED)
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
    assert cli_exit(["run", str(feat), "--no-report"]) == Exit(2, "", (
        "plan: 1 job(s)  (default_engine=novaact)\n"
        f"  - scope='{feat}:3' engine=novaact target=android/web scenarios=1\n"
        + _ANDROID_DEVICE_UNSPECIFIED))

    def forbidden(*a, **k):
        raise AssertionError("未指定设备应在提交前被拒，不该走到云端解析")

    monkeypatch.setattr(compose, "resolve_cloud_target", forbidden)
    assert cli_exit(["submit", str(feat), "--backend", "cloud"]) == Exit(2, "", (
        "plan: 1 job(s)  (default_engine=novaact)\n" + _ANDROID_DEVICE_UNSPECIFIED))


def test_arn_type_segment_is_checked_and_names_the_pasted_kind(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _android_env(monkeypatch)
    feat = _feature(tmp_path, DEVICE_FEATURE)
    assert cli_exit(["plan", str(feat), "--android-device-arn", PROJECT_ARN]) == Exit(2, "", (
        "选项 --android-device-arn 给的设备 ARN 形态不对：这看起来是项目 ARN、不是设备 ARN；设备 ARN 形如 "
        "arn:aws:devicefarm:<区域>::device:<设备 id>，现在是 'arn:aws:devicefarm:us-west-2:111111111111:project:p-1'\n"))
    _toml(tmp_path, f"[devices.android]\narn = '{DEV_ARN}'\n[devices]\nproject-arn = '{DEV_ARN}'\n")
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
    assert cli_exit(["run", str(feat), "--no-report"]) == Exit(2, "", (
        "plan: 1 job(s)  (default_engine=novaact)\n"
        f"  - scope='{feat}:3' engine=novaact target=android/web scenarios=1\n"
        f"配置文件 {(tmp_path / 'gherkai.toml').resolve()} 的 [devices] project-arn 给的 Device Farm 项目 ARN 形态不对：这看起来是设备 ARN、"
        "不是项目 ARN；项目 ARN 形如 arn:aws:devicefarm:<区域>:<12 位账号>:project:<项目 id>，现在是 'arn:aws:devicefarm:us-west-2::device:D1'\n"))
    assert cli_exit(["plan", str(feat), "--android-device-arn", "not-an-arn"]) == Exit(2, "", (
        "选项 --android-device-arn 给的设备 ARN 形态不对：设备 ARN 形如 arn:aws:devicefarm:<区域>::device:<设备 id>，现在是 'not-an-arn'\n"))


def _project_config_run_clock_tokens_and_release_fixed(monkeypatch) -> None:
    """消掉建 run 时不受控的部分：墙钟的唯一读取点 `compose.now` 恒为 2030-01-01T00:00:00Z；从调用的这一刻起，随机串按取用的先后依次是
    1、2、3……的十六进制（按要的长度补零，同一个 run 里的各个 job 分到不同的判定明细标识）；本机 gherkai 的发行版本为 1.5.0。
    用例里写成字面量的 run 标识 20300101T000000Z-000001 依赖一个前提：调用之后第一次取的随机串是 `compose.new_run_id` 取的那一次
    （run 标识的随机尾）。建 run 的路径在它之前另取随机串时，run 标识随之后移，这些用例的标准输出、标准错误与报告路径一起不符。
    一条用例里建几个 run 时，每次建之前调用一次，各个 run 放在不同的报告目录。"""
    import itertools
    import secrets
    from datetime import datetime, timezone

    from _exits import installed_as

    drawn = itertools.count(1)
    monkeypatch.setattr(compose, "now", lambda: datetime(2030, 1, 1, tzinfo=timezone.utc))
    monkeypatch.setattr(secrets, "token_hex", lambda nbytes=32: f"{next(drawn):0{2 * nbytes}x}")
    installed_as(monkeypatch, "1.5.0")


def test_local_run_fills_device_request_and_only_warns_on_account_mismatch(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _android_env(monkeypatch)
    _toml(tmp_path, (f"[devices]\nproject-arn = '{PROJECT_ARN}'\nacquire-timeout-s = 900\nbilling-method = 'METERED'\n"
                     f"[devices.android]\narn = '{DEV_ARN}'\nbilling-method = 'UNMETERED'\n"))
    feat = _feature(tmp_path, DEVICE_FEATURE)
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
    monkeypatch.setattr(compose, "probe_aws_identity", lambda **kw: {"account": "111111111111", "arn": "x", "region": "us-east-1"})
    resolved = []
    real_resolve = devsel.resolve_local_project_arn
    monkeypatch.setattr(devsel, "resolve_local_project_arn", lambda **kw: (resolved.append(1), real_resolve(**kw))[1])
    scope = f"{feat}:3"
    run_id = "20300101T000000Z-000001"

    def shown(reports: Path, note: str) -> tuple:
        """这个 scope 在这台设备上的一次本机 run 的整份出口（标准输出按树读）：标准错误在计划之后、开场提示之前是 note（账号比对的
        那一句，没有时为空）。"""
        run_dir = reports / run_id
        return (0, ["", Tree([(0, "运行结果  总状态: passed"), (1, "总墙钟时长: 0.0s"), (1, "设备占用时长合计: 0.0s"),
                              (1, f"job '{scope}': passed")])], (
            "plan: 1 job(s)  (default_engine=novaact)\n"
            f"  - scope='{scope}' engine=novaact target=android/web scenarios=1\n"
            f"{note}"
            f"run_id={run_id}  开始运行：启动 worker 建立Device Farm 远程访问会话（将产生 AWS 费用）  max_concurrency=4 "
            "default_job_timeout=按目标缺省 ...\n"
            f"[core {scope}:event] scope_started\n"
            "\n"
            f"报告: {(run_dir / 'index.html').as_uri()}\n"
            f"运行元信息: {(run_dir / 'run_meta.json').as_uri()}、{(run_dir / 'run_state.json').as_uri()}\n"
            f"判定明细: {(run_dir / 'jobs').as_uri()}\n"))

    reports = tmp_path / "r"
    _project_config_run_clock_tokens_and_release_fixed(monkeypatch)
    got = cli_exit(["run", str(feat), "--report-dir", str(reports)])
    assert (got.code, parse_output(got.out), got.err) == shown(reports, "")
    assert resolved == [1]   # 项目 ARN 连来源只解析一次、随 Prepared 走（不在账号比对时再解析一遍）
    # 平台子表的计费覆盖顶层；获取预算来自配置；设备缺省墙钟是获取预算 900 秒加 900 秒，期限是创建时刻加一次性余量 900 秒、这个墙钟预算与
    # 本机每个 job 的尾段 2 × 停止宽限 + 10 秒（停止宽限 150 秒）
    assert json_doc((reports / run_id / "run_meta.json").read_bytes().decode("utf-8"), end="") == {
        "schema_version": 2, "cli_version": "1.5.0", "worker_protocol_version": 2, "run_id": run_id,
        "created_at": "2030-01-01T00:00:00+00:00", "deadline_at": "2030-01-01T00:50:10+00:00",
        "jobs": [{"scope_id": scope, "scope_name": "a", "engine": "novaact",
                  "scenarios": [{"id": scope, "name": "a", "steps": [{"index": 0, "keyword": "When", "text": '"做事"'}]}],
                  "assertion_votes": 1, "timeout_s": 1800.0, "target": {"device": "android", "ui_kind": "web"},
                  "device_request": {"provider": "aws-device-farm", "billing_method": "UNMETERED", "project_arn": PROJECT_ARN,
                                     "acquire_timeout_s": 900.0, "device_arn": DEV_ARN}}],
        "extra_http_headers": None, "max_concurrency": 4, "steps_dir": None, "worker_variant": None, "worker_task_defs": None,
        "session_warmup_url": None}
    monkeypatch.setattr(compose, "probe_aws_identity", lambda **kw: {"account": "222222222222", "arn": "x", "region": "us-east-1"})
    _project_config_run_clock_tokens_and_release_fixed(monkeypatch)
    got = cli_exit(["run", str(feat), "--report-dir", str(tmp_path / "r2")])
    # 警告点名两个账号、不拦；来源说明来自 Prepared 里那一次解析
    assert (got.code, parse_output(got.out), got.err) == shown(tmp_path / "r2", (
        f"注意：Device Farm 项目 {PROJECT_ARN}（来自 配置文件 {(tmp_path / 'gherkai.toml').resolve()} 的 [devices] project-arn）属于账号 "
        "111111111111，当前凭证属于账号 222222222222，两者不一致——请确认用的是对的项目或凭证；继续执行\n"))
    assert resolved == [1, 1]

    def boom(**kw):
        from botocore.exceptions import NoCredentialsError
        raise NoCredentialsError()

    monkeypatch.setattr(compose, "probe_aws_identity", boom)
    _project_config_run_clock_tokens_and_release_fixed(monkeypatch)
    got = cli_exit(["run", str(feat), "--report-dir", str(tmp_path / "r3")])
    assert (got.code, parse_output(got.out), got.err) == shown(
        tmp_path / "r3", "未能核对 Device Farm 项目所属的账号（Unable to locate credentials），继续执行\n")


def test_local_device_run_without_project_arn_exits_2(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _android_env(monkeypatch)
    _toml(tmp_path, f"[devices.android]\narn = '{DEV_ARN}'\n")
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
    feat = _feature(tmp_path, DEVICE_FEATURE)
    assert cli_exit(["run", str(feat), "--no-report"]) == Exit(2, "", (
        "plan: 1 job(s)  (default_engine=novaact)\n"
        f"  - scope='{feat}:3' engine=novaact target=android/web scenarios=1\n"
        "本机运行设备 scope 需要一个 Device Farm 项目，但没有指定：请在 gherkai.toml 的 [devices] 里给出 project-arn，或用 "
        "--device-farm-project-arn / 环境变量 GHERKAI_DEVICE_FARM_PROJECT_ARN 指定。\n"))


def test_cloud_submit_reads_project_arn_from_ssm_after_preflight_and_rejects_when_absent(tmp_path, monkeypatch):
    from test_backend_cloud import _patch_cloud_handles

    monkeypatch.chdir(tmp_path)
    _android_env(monkeypatch)
    _toml(tmp_path, f"[devices]\nproject-arn = '{PROJECT_ARN}'\n[devices.android]\narn = '{DEV_ARN}'\n")
    record: list = []
    fake_s3, made, _ = _patch_cloud_handles(monkeypatch, record)
    order: list = []
    monkeypatch.setattr(compose, "preflight_cloud_resources", lambda **kw: (order.append("preflight"), None)[1])
    monkeypatch.setattr(compose, "read_device_farm_project",
                        lambda **kw: (order.append(("ssm", kw["prefix"])), "arn:aws:devicefarm:us-west-2:333333333333:project:cloud")[1])
    feat = _feature(tmp_path, DEVICE_FEATURE)
    _project_config_run_clock_tokens_and_release_fixed(monkeypatch)
    run_id = "20300101T000000Z-000001"
    # 配置文件里的项目 ARN 在云端不生效，只提示
    assert cli_exit(["submit", str(feat), "--backend", "cloud", "--region", "us-east-1", "--prefix", "p-"]) == Exit(0, f"{run_id}\n", (
        "plan: 1 job(s)  (default_engine=novaact)\n"
        "novaact: variant base · digest sha256:abababababab · revision "
        "arn:aws:ecs:us-east-1:111122223333:task-definition/gherkai-novaact-worker:7\n"
        "注：云端后端使用部署时建立的 Device Farm 项目，--device-farm-project-arn、环境变量 GHERKAI_DEVICE_FARM_PROJECT_ARN 与配置文件里的 "
        "project-arn 不生效\n"
        f"已提交到云端（提交记录已落库，云端已接管推进，可关机）。查进度：gherkai status {run_id} --backend cloud --prefix p- "
        "--region us-east-1 --report-dir reports\n"))
    assert order == ["preflight", ("ssm", "p-")]   # SSM 读在资源 preflight 之后
    [table] = made["ddb_tables"]
    [meta, state] = table.puts
    [put] = fake_s3.puts
    scope = f"{feat}:3"
    task_def = "arn:aws:ecs:us-east-1:111122223333:task-definition/gherkai-novaact-worker:7"
    jobs_key = f"definitions/{run_id}/00000000000000000000000000000002.json"
    # 提交记录的头（META）、运行态（STATE）与定义前缀下的 jobs 对象整份比；头里的 meta_json 与 jobs 对象的正文是 JSON 文本，读成值
    # 再比（不比键的先后与空白），正文按 UTF-8 严格解码。设备请求里的项目是 SSM 里读到的那一个，设备是配置文件给的；期限是创建时刻
    # 加一次性余量 900 秒、这个 job 的墙钟预算（获取预算 600 秒加 900 秒）与云端每个 job 的尾段 210 秒
    assert typed(([{**meta, "meta_json": json_doc(meta["meta_json"], end="")}, state],
                  [{**put, "Body": json_doc(put["Body"].decode("utf-8"), end="")}])) == typed((
        [{"item_type": "META", "run_id": run_id, "schema_version": 2, "cli_version": "1.5.0",
          "deadline_at": "2030-01-01T00:43:30+00:00", "jobs_ref": f"s3://p-artifacts/{jobs_key}",
          "meta_json": {"schema_version": 2, "cli_version": "1.5.0", "worker_protocol_version": 2, "run_id": run_id,
                        "created_at": "2030-01-01T00:00:00+00:00", "deadline_at": "2030-01-01T00:43:30+00:00",
                        "extra_http_headers": None, "max_concurrency": 4, "steps_dir": None, "worker_variant": "base",
                        "worker_task_defs": {"novaact": task_def}, "session_warmup_url": None}},
         {"item_type": "STATE", "run_id": run_id, "status": "pending", "status_group": "live", "detached": True,
          "started_at": "2030-01-01T00:00:00+00:00", "claim_count": 0, "write_seq": 0, "jobs": {scope: {"status": "pending"}},
          "worker_task_def_arns": [task_def]}],
        [{"Bucket": "p-artifacts", "Key": jobs_key, "ContentType": "application/json", "IfNoneMatch": "*",
          "Body": [{"scope_id": scope, "scope_name": "a", "engine": "novaact",
                    "scenarios": [{"id": scope, "name": "a", "steps": [{"index": 0, "keyword": "When", "text": '"做事"'}]}],
                    "assertion_votes": 1, "timeout_s": 1500.0, "target": {"device": "android", "ui_kind": "web"},
                    "device_request": {"provider": "aws-device-farm", "billing_method": "METERED",
                                       "project_arn": "arn:aws:devicefarm:us-west-2:333333333333:project:cloud",
                                       "acquire_timeout_s": 600.0, "device_arn": DEV_ARN}}]}]))
    monkeypatch.setattr(compose, "read_device_farm_project", lambda **kw: None)
    # 请部署方执行的部署命令带部署 provider 名与这次提交解析出的前缀、region 与 profile（ADR 0041 决策六「照抄的部署命令」一条）
    assert cli_exit(["submit", str(feat), "--backend", "cloud", "--region", "us-east-1", "--prefix", "p-",
                             "--profile", "submitter"]) == Exit(2, "", (
        "plan: 1 job(s)  (default_engine=novaact)\n"
        "novaact: variant base · digest sha256:abababababab · revision "
        "arn:aws:ecs:us-east-1:111122223333:task-definition/gherkai-novaact-worker:7\n"
        "注：云端后端使用部署时建立的 Device Farm 项目，--device-farm-project-arn、环境变量 GHERKAI_DEVICE_FARM_PROJECT_ARN 与配置文件里的 "
        "project-arn 不生效\n"
        "部署未启用设备支持：这个后端部署时没有建立 Device Farm 项目（部署方没有 Device Farm 权限时如此）。请部署方用有 Device Farm 权限的"
        "凭证重新执行 gherkai deploy --provider aws --prefix p- --region us-east-1 --profile submitter …，再提交设备 scope。\n"))
    # 没落库，也没往桶里写：表、表里的记录与桶里的对象都还是第一次提交留下的那几项
    assert (made["ddb_tables"], table.puts, fake_s3.puts) == ([table], [meta, state], [put])


@pytest.mark.parametrize("value", [PROJECT_ARN + "\n", f" {PROJECT_ARN} ", "   "])
def test_cloud_submit_rejects_a_project_parameter_that_is_not_a_valid_arn(tmp_path, monkeypatch, value):
    """部署写下的项目参数读到的原值整串核（`compose.check_device_farm_project`，与 doctor、部署命令同一个校验）：带首尾空白或只含
    空白的值以退出码 2 结束，说明的第一句与部署命令拒绝它时相同、点名参数路径，并请部署方重新运行 gherkai deploy；不写进设备请求、
    不落库、不往桶里写：scope 带着安装包，安装包也没有上传（核对在上传安装包之前）。读经生产代码，只把 SSM 换成按路径给值的替身。"""
    from botocore.exceptions import ClientError
    from test_backend_cloud import _patch_cloud_handles

    monkeypatch.chdir(tmp_path)
    _android_env(monkeypatch)
    _app_project(tmp_path, app_bucket=None)
    record: list = []
    _, made, _ = _patch_cloud_handles(monkeypatch, record)
    s3 = _UploadS3()   # 安装包上传与定义对象的写入都经它
    monkeypatch.setattr(compose, "_make_s3_client", lambda *, region, profile: s3)
    path = "/p-backend/device-farm-project"
    reads: list[str] = []

    class _Ssm:
        def get_parameter(self, Name):
            reads.append(Name)
            if Name == path:
                return {"Parameter": {"Name": Name, "Value": value}}
            raise ClientError({"Error": {"Code": "ParameterNotFound", "Message": Name}}, "GetParameter")

    monkeypatch.setattr(compose, "_make_ssm_client", lambda *, region, profile: _Ssm())
    feat = _feature(tmp_path, "@device:android @app:wiki\nFeature: F\n  Scenario: a\n    When \"做事\"\n")
    # 第一句与部署命令拒绝它时相同（同一处校验给出）；请部署方执行的部署命令带部署 provider 名与这次提交解析出的前缀与 region（ADR 0041
    # 决策六「照抄的部署命令」一条）
    assert cli_exit(["submit", str(feat), "--backend", "cloud", "--region", "us-east-1", "--prefix", "p-"]) == Exit(2, "", (
        "plan: 1 job(s)  (default_engine=novaact)\n"
        "novaact: variant base · digest sha256:abababababab · revision "
        "arn:aws:ecs:us-east-1:111122223333:task-definition/gherkai-novaact-worker:7\n"
        "注：云端后端使用部署时建立的 Device Farm 项目，--device-farm-project-arn、环境变量 GHERKAI_DEVICE_FARM_PROJECT_ARN 与配置文件里的 "
        "project-arn 不生效\n"
        f"后端记录的 Device Farm 项目 ARN 不合法（SSM 参数 {path}）：Device Farm 项目 ARN 形态不对：须形如 "
        f"arn:aws:devicefarm:us-west-2:<12 位账号>:project:<项目 id>，现在是 {value!r}\n"
        "这个参数由 gherkai deploy 写入，通常是被手工改过。请部署方重新运行 gherkai deploy --provider aws --prefix p- --region us-east-1 …，"
        "照它给出的办法把参数改回，再提交设备 scope。\n"))
    assert (reads, made["ddb_tables"], s3.puts, s3.uploads) == ([path], [], [], [])   # 没落库，也没往桶里写、没上传安装包


def test_cloud_submit_only_notes_a_malformed_local_project_arn(tmp_path, monkeypatch):
    """本机给的项目 ARN 在云端只提示、不拦截（ADR 0053 决策 3）：形态不对也不在云端核对、不以退出码 2 结束。"""
    from test_backend_cloud import _patch_cloud_handles

    monkeypatch.chdir(tmp_path)
    _android_env(monkeypatch)
    _toml(tmp_path, f"[devices.android]\narn = '{DEV_ARN}'\n")
    monkeypatch.setenv("GHERKAI_DEVICE_FARM_PROJECT_ARN", DEV_ARN)   # 贴错类型：本机会拒绝，云端只提示
    _patch_cloud_handles(monkeypatch, [])
    monkeypatch.setattr(compose, "preflight_cloud_resources", lambda **kw: None)
    monkeypatch.setattr(compose, "read_device_farm_project", lambda **kw: "arn:aws:devicefarm:us-west-2:333333333333:project:cloud")
    _project_config_run_clock_tokens_and_release_fixed(monkeypatch)
    got = cli_exit(["submit", str(_feature(tmp_path, DEVICE_FEATURE)), "--backend", "cloud", "--region", "us-east-1", "--prefix", "p-"])
    assert got == Exit(0, "20300101T000000Z-000001\n", (
        "plan: 1 job(s)  (default_engine=novaact)\n"
        "novaact: variant base · digest sha256:abababababab · revision "
        "arn:aws:ecs:us-east-1:111122223333:task-definition/gherkai-novaact-worker:7\n"
        "注：云端后端使用部署时建立的 Device Farm 项目，--device-farm-project-arn、环境变量 GHERKAI_DEVICE_FARM_PROJECT_ARN 与配置文件里的 "
        "project-arn 不生效\n"
        "已提交到云端（提交记录已落库，云端已接管推进，可关机）。查进度：gherkai status 20300101T000000Z-000001 --backend cloud --prefix p- "
        "--region us-east-1 --report-dir reports\n"))


def test_cloud_submit_with_a_device_target_compares_only_the_data_versions(tmp_path, monkeypatch):
    """带设备目标的云端 submit，开头的版本比对同样只看数据版本（ADR 0037 决策 7 总则 2，桌面目标与带隧道的两种见
    test_backend_cloud 与 test_tunnel_cli）：开头只读一次数据版本参数、不读版本戳，三个值与本方相同即通过这一步，后端没有记下
    发行版本也不影响它；所选变体的记录声明了这个目标，之后照常提交。"""
    from _backend_data_versions import stub_backend_data_versions
    from gherkai_runtime import data_versions as dv
    from test_backend_cloud import _patch_cloud_handles

    monkeypatch.chdir(tmp_path)
    _android_env(monkeypatch)
    _toml(tmp_path, f"[devices.android]\narn = '{DEV_ARN}'\n")
    _patch_cloud_handles(monkeypatch, [])
    reads: list = []
    stub_backend_data_versions(monkeypatch, release=dv.BackendRelease(dv.ReleaseRecord.NOT_RECORDED), reads=reads)
    monkeypatch.setattr(compose, "read_device_farm_project", lambda **kw: "arn:aws:devicefarm:us-west-2:333333333333:project:cloud")
    _project_config_run_clock_tokens_and_release_fixed(monkeypatch)
    got = cli_exit(["submit", str(_feature(tmp_path, DEVICE_FEATURE)), "--backend", "cloud", "--region", "us-east-1", "--prefix", "p-"])
    assert got == Exit(0, "20300101T000000Z-000001\n", (
        "plan: 1 job(s)  (default_engine=novaact)\n"
        "novaact: variant base · digest sha256:abababababab · revision "
        "arn:aws:ecs:us-east-1:111122223333:task-definition/gherkai-novaact-worker:7\n"
        "已提交到云端（提交记录已落库，云端已接管推进，可关机）。查进度：gherkai status 20300101T000000Z-000001 --backend cloud --prefix p- "
        "--region us-east-1 --report-dir reports\n"))
    assert reads == [("data-versions", "p-", "us-east-1", None)]


# ---- 应用安装包：定位、上传与填位置（ADR 0051 决策 9、ADR 0048 决策 3）----

APP_FEATURE_TWO_SCOPES = ("Feature: F\n  @scope:a @device:android @app:wiki\n  Scenario: a\n    When \"做事\"\n"
                          "  @scope:b @device:android @app:wiki\n  Scenario: b\n    When \"做事\"\n")


class _UploadS3:
    """假 S3 client：对象不存在（404）→ 记录 upload_file 入参；可让首次上传失败。也顶替云端三件套的 client（put_object 空操作）。"""

    def __init__(self, *, upload_error: Exception | None = None):
        self.uploads: list = []
        self.puts: list[dict] = []
        self._upload_error = upload_error

    def put_object(self, **kw):  # 提交记录的 jobs 对象（定义前缀下）
        self.puts.append(kw)
        return {}

    def head_object(self, **kw):
        from botocore.exceptions import ClientError
        raise ClientError({"Error": {"Code": "404", "Message": "Not Found"}, "ResponseMetadata": {"HTTPStatusCode": 404}}, "HeadObject")

    def upload_file(self, Filename, Bucket, Key, ExtraArgs=None):
        if self._upload_error is not None:
            raise self._upload_error
        self.uploads.append((Filename, Bucket, Key, ExtraArgs))


def _app_project(tmp_path: Path, *, app_bucket: str | None = "my-apps") -> Path:
    (tmp_path / "build").mkdir(exist_ok=True)
    (tmp_path / "build" / "app.apk").write_bytes(b"apk-bytes")
    bucket_line = f"app-bucket = '{app_bucket}'\n" if app_bucket else ""
    _toml(tmp_path, (f"[devices]\nproject-arn = '{PROJECT_ARN}'\n{bucket_line}[devices.android]\narn = '{DEV_ARN}'\n"
                     "[apps.wiki]\nandroid = { file = 'build/app.apk', package = 'org.wikipedia' }\n"))
    return tmp_path / "build" / "app.apk"


def test_local_run_uploads_each_installer_once_and_fills_app_location(tmp_path, monkeypatch):
    import hashlib

    monkeypatch.chdir(tmp_path)
    _android_env(monkeypatch)
    apk = _app_project(tmp_path)
    s3 = _UploadS3()
    monkeypatch.setattr(compose, "_make_s3_client", lambda *, region, profile: s3)
    monkeypatch.setattr(compose, "probe_aws_identity", lambda **kw: {"account": "111111111111", "arn": "x", "region": "us-east-1"})
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
    reports = tmp_path / "r"
    feat = _feature(tmp_path, APP_FEATURE_TWO_SCOPES)
    _project_config_run_clock_tokens_and_release_fixed(monkeypatch)
    got = cli_exit(["run", str(feat), "--report-dir", str(reports)])
    sha = hashlib.sha256(b"apk-bytes").hexdigest()
    run_id = "20300101T000000Z-000001"
    run_dir = reports / run_id
    # 开场提示按目标说明会建立哪种会话：只有设备 scope 时说远程访问会话、不提云端浏览器
    assert (got.code, parse_output(got.out), got.err) == (
        0, ["", Tree([(0, "运行结果  总状态: passed"), (1, "总墙钟时长: 0.0s"), (1, "设备占用时长合计: 0.0s"), (1, "job 'a': passed"),
                      (1, "job 'b': passed")])], (
            "plan: 2 job(s)  (default_engine=novaact)\n"
            "  - scope='a' engine=novaact target=android/app:wiki scenarios=1\n"
            "  - scope='b' engine=novaact target=android/app:wiki scenarios=1\n"
            f"安装包 app.apk：已上传到 s3://my-apps/apps/{sha}/app.apk\n"
            f"run_id={run_id}  开始运行：启动 worker 建立Device Farm 远程访问会话（将产生 AWS 费用）  max_concurrency=4 "
            "default_job_timeout=按目标缺省 ...\n"
            "[core a:event] scope_started\n"
            "[core b:event] scope_started\n"
            "\n"
            f"报告: {(run_dir / 'index.html').as_uri()}\n"
            f"运行元信息: {(run_dir / 'run_meta.json').as_uri()}、{(run_dir / 'run_state.json').as_uri()}\n"
            f"判定明细: {(run_dir / 'jobs').as_uri()}\n"))
    # 两个 scope 同一文件：只传一次、本机桶不打标签；本机后端不往桶里写别的对象
    assert (s3.uploads, s3.puts) == ([(str(apk), "my-apps", f"apps/{sha}/app.apk", None)], [])

    def job(scope: str, line: int) -> dict:
        return {"scope_id": scope, "scope_name": scope, "engine": "novaact",
                "scenarios": [{"id": f"{feat}:{line}", "name": scope, "steps": [{"index": 0, "keyword": "When", "text": '"做事"'}]}],
                "assertion_votes": 1, "timeout_s": 1500.0,
                "target": {"device": "android", "ui_kind": "app",
                           "app": {"alias": "wiki", "app_id": "org.wikipedia", "bucket": "my-apps", "key": f"apps/{sha}/app.apk",
                                   "sha256": sha}},
                "device_request": {"provider": "aws-device-farm", "billing_method": "METERED", "project_arn": PROJECT_ARN,
                                   "acquire_timeout_s": 600.0, "device_arn": DEV_ARN}}

    # 期限是创建时刻加一次性余量 900 秒、两个 job 各自的墙钟预算 1500 秒与各自的本机尾段 310 秒
    assert json_doc((run_dir / "run_meta.json").read_bytes().decode("utf-8"), end="") == {
        "schema_version": 2, "cli_version": "1.5.0", "worker_protocol_version": 2, "run_id": run_id,
        "created_at": "2030-01-01T00:00:00+00:00", "deadline_at": "2030-01-01T01:15:20+00:00", "jobs": [job("a", 3), job("b", 6)],
        "extra_http_headers": None, "max_concurrency": 4, "steps_dir": None, "worker_variant": None, "worker_task_defs": None,
        "session_warmup_url": None}


@pytest.mark.parametrize("regions", [("eu-west-1", "eu-west-1"), (None, "eu-west-1")],
                         ids=["both-files-see-region", "first-file-region-unknown"])
def test_local_run_notes_once_when_app_bucket_is_in_another_region(tmp_path, monkeypatch, regions):
    import hashlib

    from gherkai_runtime import app_upload

    monkeypatch.chdir(tmp_path)
    _android_env(monkeypatch)
    _app_project(tmp_path)
    # 第二个别名指向另一个文件：两个文件都走上传分支、落在同一个桶，提示只能出现一次
    (tmp_path / "build" / "app2.apk").write_bytes(b"apk2-bytes")
    _toml(tmp_path, (tmp_path / "gherkai.toml").read_bytes().decode("utf-8")
          + "\n[apps.wiki2]\nandroid = { file = 'build/app2.apk', package = 'org.wikipedia' }\n")
    monkeypatch.setattr(compose, "_make_s3_client", lambda *, region, profile: _UploadS3())
    monkeypatch.setattr(compose, "probe_aws_identity", lambda **kw: {"account": "111111111111", "arn": "x", "region": "us-east-1"})
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
    calls: list = []

    def ensure(bucket, file, **kw):
        calls.append(file.name)
        digest = hashlib.sha256(file.read_bytes()).hexdigest()
        return app_upload.AppLocation(bucket, f"apps/{digest}/{file.name}", digest, uploaded=False, refreshed=False,
                                      bucket_region=regions[len(calls) - 1])

    monkeypatch.setattr(app_upload, "ensure_app_object", ensure)
    feature = APP_FEATURE_TWO_SCOPES.replace("@scope:b @device:android @app:wiki", "@scope:b @device:android @app:wiki2")
    _project_config_run_clock_tokens_and_release_fixed(monkeypatch)
    # 区域显式给出：提示比较的是解析出的区域配置，不让宿主的 AWS_REGION 决定用例结果
    got = cli_exit(["run", str(_feature(tmp_path, feature)), "--region", "us-east-1", "--report-dir", str(tmp_path / "r")])
    assert calls == ["app.apk", "app2.apk"]
    first = f"安装包 app.apk：复用 s3://my-apps/apps/{hashlib.sha256(b'apk-bytes').hexdigest()}/app.apk\n"
    second = f"安装包 app2.apk：复用 s3://my-apps/apps/{hashlib.sha256(b'apk2-bytes').hexdigest()}/app2.apk\n"
    note = "注意：应用桶 my-apps 在 eu-west-1，当前区域配置为 us-east-1；安装包按桶所在区域处理，不需要改配置\n"
    run_dir = tmp_path / "r" / "20300101T000000Z-000001"
    # 两个文件同一个桶：只提示一次，紧跟在第一个查到桶所在区域的文件之后；第一个文件没查到桶所在区域时，由第二个文件提示
    installers = first + note + second if regions[0] is not None else first + second + note
    assert (got.code, parse_output(got.out), got.err) == (
        0, ["", Tree([(0, "运行结果  总状态: passed"), (1, "总墙钟时长: 0.0s"), (1, "设备占用时长合计: 0.0s"), (1, "job 'a': passed"),
                      (1, "job 'b': passed")])], (
            "plan: 2 job(s)  (default_engine=novaact)\n"
            "  - scope='a' engine=novaact target=android/app:wiki scenarios=1\n"
            "  - scope='b' engine=novaact target=android/app:wiki2 scenarios=1\n"
            f"{installers}"
            "run_id=20300101T000000Z-000001  开始运行：启动 worker 建立Device Farm 远程访问会话（将产生 AWS 费用）  max_concurrency=4 "
            "default_job_timeout=按目标缺省 ...\n"
            "[core a:event] scope_started\n"
            "[core b:event] scope_started\n"
            "\n"
            f"报告: {(run_dir / 'index.html').as_uri()}\n"
            f"运行元信息: {(run_dir / 'run_meta.json').as_uri()}、{(run_dir / 'run_state.json').as_uri()}\n"
            f"判定明细: {(run_dir / 'jobs').as_uri()}\n"))


def test_missing_installer_exits_2_in_plan_and_run(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _android_env(monkeypatch)
    _app_project(tmp_path)
    (tmp_path / "build" / "app.apk").unlink()
    feat = _feature(tmp_path, APP_FEATURE_TWO_SCOPES)
    missing = f"安装包不存在：{(tmp_path / 'build' / 'app.apk').resolve()}（配置文件 [apps.wiki.android] 的 file）\n"
    assert cli_exit(["plan", str(feat)]) == Exit(2, "", missing)
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
    assert cli_exit(["run", str(feat), "--no-report"]) == Exit(2, "", (
        "plan: 2 job(s)  (default_engine=novaact)\n"
        "  - scope='a' engine=novaact target=android/app:wiki scenarios=1\n"
        "  - scope='b' engine=novaact target=android/app:wiki scenarios=1\n"
        f"{missing}"))


def test_local_app_run_without_bucket_exits_2(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _android_env(monkeypatch)
    _app_project(tmp_path, app_bucket=None)
    monkeypatch.setattr(compose, "probe_aws_identity", lambda **kw: {"account": "111111111111", "arn": "x", "region": "us-east-1"})
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
    assert cli_exit(["run", str(_feature(tmp_path, APP_FEATURE_TWO_SCOPES)), "--no-report"]) == Exit(2, "", (
        "plan: 2 job(s)  (default_engine=novaact)\n"
        "  - scope='a' engine=novaact target=android/app:wiki scenarios=1\n"
        "  - scope='b' engine=novaact target=android/app:wiki scenarios=1\n"
        "本机运行应用 scope 需要一个放安装包的 S3 桶，但没有指定：请在 gherkai.toml 的 [devices] 里给出 app-bucket，或用 --app-bucket / "
        "环境变量 GHERKAI_APP_BUCKET 指定。\n"))


def test_local_app_bucket_and_project_arn_sources_follow_flag_env_config_order():
    """应用桶与项目 ARN 的三处来源（ADR 0053 决策 2、3）：选项 > 环境变量 > 配置文件，空串视同没有给、继续取下一处；
    云端用的「是否给了项目 ARN」只看有没有值，形态不对也不抛。"""
    cfg = cfgmod.ProjectConfig(devices=cfgmod.DevicesConfig(app_bucket="cfg-apps", project_arn="not-an-arn"))
    env = {devsel.APP_BUCKET_ENV: "env-apps"}
    assert devsel.resolve_local_app_bucket(flag="flag-apps", env=env, config=cfg) == "flag-apps"
    assert devsel.resolve_local_app_bucket(flag="", env=env, config=cfg) == "env-apps"
    assert devsel.resolve_local_app_bucket(flag=None, env={devsel.APP_BUCKET_ENV: ""}, config=cfg) == "cfg-apps"
    empty = cfgmod.ProjectConfig(devices=cfgmod.DevicesConfig(app_bucket=""))
    assert devsel.resolve_local_app_bucket(flag="", env={devsel.APP_BUCKET_ENV: ""}, config=empty) is None
    assert devsel.resolve_local_app_bucket(flag=None, env={}, config=cfgmod.NO_CONFIG) is None
    assert devsel.local_project_arn_given(flag_arn=None, env={}, config=cfg)   # 形态不对也算给了
    assert devsel.local_project_arn_given(flag_arn="", env={devsel.PROJECT_ARN_ENV: "x"}, config=cfgmod.NO_CONFIG)
    assert not devsel.local_project_arn_given(flag_arn="", env={devsel.PROJECT_ARN_ENV: ""}, config=empty)


def test_cloud_submit_puts_installer_in_artifacts_bucket_with_tag(tmp_path, monkeypatch):
    import hashlib

    from test_backend_cloud import _patch_cloud_handles

    monkeypatch.chdir(tmp_path)
    _android_env(monkeypatch)
    apk = _app_project(tmp_path)   # 配置里的 app-bucket 在云端不生效
    record: list = []
    _, made, _ = _patch_cloud_handles(monkeypatch, record)
    s3 = _UploadS3()
    monkeypatch.setattr(compose, "_make_s3_client", lambda *, region, profile: s3)
    monkeypatch.setattr(compose, "read_device_farm_project", lambda **kw: "arn:aws:devicefarm:us-west-2:333333333333:project:cloud")
    feat = _feature(tmp_path, APP_FEATURE_TWO_SCOPES)
    _project_config_run_clock_tokens_and_release_fixed(monkeypatch)
    got = cli_exit(["submit", str(feat), "--backend", "cloud", "--region", "us-east-1", "--prefix", "p-"])
    sha = hashlib.sha256(b"apk-bytes").hexdigest()
    run_id = "20300101T000000Z-000001"
    assert got == Exit(0, f"{run_id}\n", (
        "plan: 2 job(s)  (default_engine=novaact)\n"
        "novaact: variant base · digest sha256:abababababab · revision "
        "arn:aws:ecs:us-east-1:111122223333:task-definition/gherkai-novaact-worker:7\n"
        "注：云端后端使用部署时建立的 Device Farm 项目，--device-farm-project-arn、环境变量 GHERKAI_DEVICE_FARM_PROJECT_ARN 与配置文件里的 "
        "project-arn 不生效\n"
        "注：云端后端把安装包放进部署的产物桶，--app-bucket、环境变量 GHERKAI_APP_BUCKET 与配置文件里的 app-bucket 不生效\n"
        f"安装包 app.apk：已上传到 s3://p-artifacts/apps/{sha}/app.apk\n"
        f"已提交到云端（提交记录已落库，云端已接管推进，可关机）。查进度：gherkai status {run_id} --backend cloud --prefix p- "
        "--region us-east-1 --report-dir reports\n"))
    assert s3.uploads == [(str(apk), "p-artifacts", f"apps/{sha}/app.apk", {"Tagging": "gherkai=app"})]
    [table] = made["ddb_tables"]
    [meta, state] = table.puts
    [put] = s3.puts
    task_def = "arn:aws:ecs:us-east-1:111122223333:task-definition/gherkai-novaact-worker:7"
    jobs_key = f"definitions/{run_id}/00000000000000000000000000000002.json"

    def job(scope: str, line: int) -> dict:
        return {"scope_id": scope, "scope_name": scope, "engine": "novaact",
                "scenarios": [{"id": f"{feat}:{line}", "name": scope, "steps": [{"index": 0, "keyword": "When", "text": '"做事"'}]}],
                "assertion_votes": 1, "timeout_s": 1500.0,
                "target": {"device": "android", "ui_kind": "app",
                           "app": {"alias": "wiki", "app_id": "org.wikipedia", "bucket": "p-artifacts", "key": f"apps/{sha}/app.apk",
                                   "sha256": sha}},
                "device_request": {"provider": "aws-device-farm", "billing_method": "METERED",
                                   "project_arn": "arn:aws:devicefarm:us-west-2:333333333333:project:cloud", "acquire_timeout_s": 600.0,
                                   "device_arn": DEV_ARN}}

    # 提交记录的头（META）、运行态（STATE）与定义前缀下的 jobs 对象整份比；头里的 meta_json 与 jobs 对象的正文是 JSON 文本，读成值
    # 再比（不比键的先后与空白），正文按 UTF-8 严格解码。期限是创建时刻加一次性余量 900 秒、两个 job 各自的墙钟预算 1500 秒与各自的
    # 云端尾段 210 秒
    assert typed(([{**meta, "meta_json": json_doc(meta["meta_json"], end="")}, state],
                  [{**put, "Body": json_doc(put["Body"].decode("utf-8"), end="")}])) == typed((
        [{"item_type": "META", "run_id": run_id, "schema_version": 2, "cli_version": "1.5.0",
          "deadline_at": "2030-01-01T01:12:00+00:00", "jobs_ref": f"s3://p-artifacts/{jobs_key}",
          "meta_json": {"schema_version": 2, "cli_version": "1.5.0", "worker_protocol_version": 2, "run_id": run_id,
                        "created_at": "2030-01-01T00:00:00+00:00", "deadline_at": "2030-01-01T01:12:00+00:00",
                        "extra_http_headers": None, "max_concurrency": 4, "steps_dir": None, "worker_variant": "base",
                        "worker_task_defs": {"novaact": task_def}, "session_warmup_url": None}},
         {"item_type": "STATE", "run_id": run_id, "status": "pending", "status_group": "live", "detached": True,
          "started_at": "2030-01-01T00:00:00+00:00", "claim_count": 0, "write_seq": 0,
          "jobs": {"a": {"status": "pending"}, "b": {"status": "pending"}}, "worker_task_def_arns": [task_def]}],
        [{"Bucket": "p-artifacts", "Key": jobs_key, "ContentType": "application/json", "IfNoneMatch": "*",
          "Body": [job("a", 3), job("b", 6)]}]))


# ---- 复核处置：配置层对没有对应选项的命令同样生效、doctor 只给 --prefix、消息按来源指路、次序 ----

def test_cloud_config_reaches_every_cloud_command_and_resource_names_follow_the_prefix(tmp_path, monkeypatch):
    """[cloud] prefix 与 [common] region / profile 对各云端命令同样生效，表名与桶名只由 prefix 推出（ADR 0033「命名」一节）：同一份
    文件让 submit 与 status、explain、doctor 落到同一个后端。"""
    from _exits import installed_as

    monkeypatch.chdir(tmp_path)
    _toml(tmp_path, "[common]\nbackend = 'cloud'\nregion = 'eu-west-1'\nprofile = 'team'\n[cloud]\nprefix = 'p-'\n")
    monkeypatch.delenv("AWS_REGION")   # 共用的测试环境把它定为 us-east-1；这里的 region 要取自配置文件
    monkeypatch.setattr(compose, "resolve_region", lambda r, p, **kw: r or kw.get("config_region"))  # 不摸 profile config
    seen: list = []

    def gate(target):
        seen.append((target.prefix, target.runs_table, target.bucket, target.region, target.profile))
        return 2

    monkeypatch.setattr(m, "_cloud_data_versions_gate", gate)
    assert cli_exit(["status", "r"]) == Exit(2, "", "")
    assert cli_exit(["explain", "r"]) == Exit(2, "", "")
    assert seen == [("p-", "p-runs", "p-artifacts", "eu-west-1", "team")] * 2
    captured: list = []
    real_target = compose.resolve_cloud_target

    def spy(**kw):
        captured.append(kw)
        return real_target(**kw)

    monkeypatch.setattr(compose, "resolve_cloud_target", spy)
    _fake_locator(monkeypatch)
    _no_provider(monkeypatch)
    installed_as(monkeypatch, "1.5.0")
    # doctor 先在本机核配置文件给的 profile 存在（aws.region 一行），云端目标交的是这一行解析出的 region，不再读一次 profile 配置；
    # 凭证链为空，身份一行失败
    (tmp_path / "aws-config").write_text("[profile team]\n", encoding="utf-8")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "aws-config"))
    cfg = str((tmp_path / "gherkai.toml").resolve())
    rows = [("✓", "cli.version", False, f"gherkai 1.5.0，Python {platform.python_version()}"), ("✓", "config.file", False, cfg),
            ("✓", "aws.region", True, f"eu-west-1（取自配置文件 {cfg} 的 [common] region）"),
            ("✗", "aws.identity", True, _NO_CREDENTIALS), ("·", "backend.reachability", False, "未查：AWS 身份检查未通过"),
            ("·", "provider.deploy-aws", False, "未装 [deploy-aws] extra（只有部署方需要）")]
    got = cli_exit(["doctor", "--json", "--prefix", "stage-"])
    assert (got.code, json_doc(got.out), got.err) == (2, _doctor_doc(rows, False), "")
    assert captured == [{"prefix": "stage-", "region": "eu-west-1", "profile": None, "config_prefix": "p-",
                         "config_region": "eu-west-1", "config_profile": "team"}]


@pytest.mark.parametrize("key", ["ddb-table", "s3-bucket"])
def test_retired_per_resource_keys_are_unknown_in_the_cloud_section(tmp_path, monkeypatch, key):
    """[cloud] 没有给单个资源另起名字的键（ADR 0033「命名」一节）：写了即按未知键以退出码 2 结束、点名文件、节与键（ADR 0053 决策 3），
    不静默忽略。"""
    monkeypatch.chdir(tmp_path)
    _toml(tmp_path, f"[common]\nbackend = 'cloud'\n[cloud]\n{key} = 'x'\n")
    assert cli_exit(["status", "r"]) == Exit(2, "", (
        f"配置文件 {(tmp_path / 'gherkai.toml').resolve()} 的 [cloud] 里有不认识的键 {key}；可用的键：prefix、worker-variant\n"))


def test_doctor_with_prefix_only_treats_report_dir_as_key_prefix_and_applies_cloud_section(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _toml(tmp_path, "[common]\nreport-dir = 'reports'\n[cloud]\nprefix = 'p-'\n")
    parser = m._build_parser()
    args = parser.parse_args(["doctor", "--prefix", "stage-"])
    assert settings.apply_project_config(args, parser) is None
    assert args.report_dir == "reports" and args.config_values.get("prefix") == "p-"   # 云端：键前缀原样；[cloud] 生效（选项 prefix 在解析链里更高）
    local = parser.parse_args(["doctor"])
    assert settings.apply_project_config(local, parser) is None
    assert local.report_dir == str((tmp_path / "reports").resolve()) and "prefix" not in local.config_values


def test_invalid_values_from_config_are_reported_with_the_config_source(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    feat = _feature(tmp_path)
    cfg = (tmp_path / "gherkai.toml").resolve()
    _toml(tmp_path, "[common]\nassertion-votes = 0\n")
    assert cli_exit(["plan", str(feat)]) == Exit(2, "", (
        f"配置文件 {cfg} 的 [common] assertion-votes 须为 1 到 5 之间的整数（收到 0）：投票次数小于 1 会让 AI 断言不被执行\n"))
    _toml(tmp_path, "[common]\nmax-concurrency = 0\n")
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
    assert cli_exit(["run", str(feat), "--no-report"]) == Exit(2, "", (
        f"配置文件 {cfg} 的 [common] max-concurrency=0 无效：须 ≥ 1（<=0 会让 run 永不起 job、卡死在 pending）\n"))
    # 选项给的仍点名选项
    assert cli_exit(["plan", str(feat), "--assertion-votes", "0"]) == Exit(2, "", (
        "--assertion-votes 须为 1 到 5 之间的整数（收到 0）：投票次数小于 1 会让 AI 断言不被执行\n"))


@pytest.mark.parametrize("votes, ok", [(0, False), (1, True), (5, True), (6, False)])
def test_assertion_votes_from_config_go_through_the_same_range_check(tmp_path, monkeypatch, votes, ok):
    """配置文件的 assertion-votes 与命令行走同一处取值范围检查（1 到 5）：两侧越界都以退出码 2 结束并点名配置文件的节与键。"""
    monkeypatch.chdir(tmp_path)
    feat = _feature(tmp_path)
    _toml(tmp_path, f"[common]\nassertion-votes = {votes}\n")
    got = cli_exit(["plan", str(feat), "--json"])
    scope = f"{feat}:2"
    if ok:
        assert (got.code, json_doc(got.out), got.err) == (0, {
            "default_engine": "novaact", "job_count": 1, "scenario_count": 1, "device_session_count": 0, "devices": {},
            "jobs": [{"scope_id": scope, "scope_name": "a", "engine": "novaact",
                      "scenarios": [{"id": scope, "name": "a",
                                     "steps": [{"index": 0, "keyword": "When", "text": '"做事"', "deterministic": None}]}],
                      "assertion_votes": votes, "timeout_s": 300.0, "target": {"device": "desktop", "ui_kind": "web"},
                      "device_request": None}]}, "")
    else:
        reason = {0: "投票次数小于 1 会让 AI 断言不被执行",
                  6: "5 票仍判不稳的断言，再增加票数也判不准，请改写这条断言的措辞或改成确定性 step；需要更多票数时分多次执行、合计各次的票"}
        assert got == Exit(2, "", (
            f"配置文件 {(tmp_path / 'gherkai.toml').resolve()} 的 [common] assertion-votes 须为 1 到 5 之间的整数（收到 {votes}）："
            f"{reason[votes]}\n"))


def test_config_sourced_arn_errors_name_the_config_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _android_env(monkeypatch)
    cfg = _toml(tmp_path, f"[devices.android]\narn = '{PROJECT_ARN}'\n")
    assert cli_exit(["plan", str(_feature(tmp_path, DEVICE_FEATURE))]) == Exit(2, "", (
        f"配置文件 {cfg.resolve()} 的 [devices.android] 的 arn 给的设备 ARN 形态不对：这看起来是项目 ARN、不是设备 ARN；设备 ARN 形如 "
        "arn:aws:devicefarm:<区域>::device:<设备 id>，现在是 'arn:aws:devicefarm:us-west-2:111111111111:project:p-1'\n"))


def test_arn_check_only_looks_at_service_and_resource_type_segments(tmp_path, monkeypatch):
    """只核服务与资源类型段：分区、区域、账号与资源 id 的形态不管（ADR 0053 决策 4）。"""
    monkeypatch.chdir(tmp_path)
    _android_env(monkeypatch)
    odd = "arn:aws-cn:devicefarm:cn-north-1:123:device:anything-goes"
    feat = _feature(tmp_path, DEVICE_FEATURE)
    got = cli_exit(["plan", str(feat), "--android-device-arn", odd, "--json"])
    assert (got.code, json_doc(got.out), got.err) == (
        0, _single_device_scope_plan_doc(feat, devices={"android": {"arn": odd, "source": "--android-device-arn"}}, timeout_s=1500.0,
                                         target={"device": "android", "ui_kind": "web"}),
        _NOVAACT_ANNOTATION_DEGRADED)


def test_invalid_grace_or_failed_engine_self_description_is_rejected_before_any_aws_call(tmp_path, monkeypatch):
    """本机后端的账号比对（STS）与安装包上传排在 run 的 --grace 校验、submit 向引擎问停止宽限之后：配置错或引擎自述失败的 run 不该
    先上传再被拒，submit 也不启动后台推进进程。"""
    monkeypatch.chdir(tmp_path)
    _android_env(monkeypatch)
    _app_project(tmp_path)
    s3 = _UploadS3()
    monkeypatch.setattr(compose, "_make_s3_client", lambda *, region, profile: s3)

    sts_calls = []
    monkeypatch.setattr(compose, "probe_aws_identity", lambda **kw: sts_calls.append(1))  # 记次数：抛 AssertionError 会被当成「核对失败」吞掉
    with spawns(refuse="不该启动后台推进进程"):
        monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
        feat = _feature(tmp_path, APP_FEATURE_TWO_SCOPES)
        assert cli_exit(["run", str(feat), "--no-report", "--grace", "0"]) == Exit(2, "", (
            "plan: 2 job(s)  (default_engine=novaact)\n"
            "  - scope='a' engine=novaact target=android/app:wiki scenarios=1\n"
            "  - scope='b' engine=novaact target=android/app:wiki scenarios=1\n"
            "--grace=0.0 无效：须为有限正数且 ≥ 150.0s（这是本 run 用到的引擎自己报的最短收尾宽限；更短时 worker 可能在释放会话或保存产物"
            "之前被强制终止）\n"))
        assert (s3.uploads, s3.puts, sts_calls) == ([], [], [])

        def self_description_fails(engine, *, cli_version):
            raise RuntimeError("worker 没有在时限内答出能力自述")

        monkeypatch.setattr(compose, "engine_min_grace", self_description_fails)
        # 停在问停止宽限这一步
        assert cli_exit(["submit", str(feat), "--report-dir", str(tmp_path / "r")]) == Exit(2, "", (
            "plan: 2 job(s)  (default_engine=novaact)\n"
            "引擎 novaact 的 worker 自述失败，拒绝运行：worker 没有在时限内答出能力自述\n"))
        assert (s3.uploads, s3.puts, sts_calls, (tmp_path / "r").exists()) == ([], [], [], False)


def test_first_upload_failure_exits_2_with_product_message(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _android_env(monkeypatch)
    apk = _app_project(tmp_path)
    monkeypatch.setattr(compose, "_make_s3_client", lambda *, region, profile: _UploadS3(upload_error=RuntimeError("S3UploadFailedError: NoSuchBucket")))
    monkeypatch.setattr(compose, "probe_aws_identity", lambda **kw: {"account": "111111111111", "arn": "x", "region": "us-east-1"})
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
    # 上传抛出的异常折成一句说明，不带回溯
    assert cli_exit(["run", str(_feature(tmp_path, APP_FEATURE_TWO_SCOPES)), "--no-report"]) == Exit(2, "", (
        "plan: 2 job(s)  (default_engine=novaact)\n"
        "  - scope='a' engine=novaact target=android/app:wiki scenarios=1\n"
        "  - scope='b' engine=novaact target=android/app:wiki scenarios=1\n"
        f"上传安装包 {apk.resolve()} 到 S3 桶 my-apps 失败（桶不存在、没有写权限或网络问题）：S3UploadFailedError: NoSuchBucket\n"))


def _app_run_with_another_project_elsewhere(tmp_path: Path, monkeypatch) -> tuple[Path, Path, list]:
    """带设备与应用的 run 的提交环境，外加另一个目录：那里的 gherkai.toml 给出别的项目 ARN、设备选择、应用桶与安装包。后台推进进程的
    推进换成记录它收到的运行定义的函数，不起 worker。返回 (报告目录, 另一个目录, 推进收到的运行定义)。"""
    import gherkai_runtime.detached as detached

    monkeypatch.chdir(tmp_path)
    _android_env(monkeypatch)
    monkeypatch.delenv("GHERKAI_APP_BUCKET", raising=False)
    _app_project(tmp_path)
    monkeypatch.setattr(compose, "_make_s3_client", lambda *, region, profile: _UploadS3())
    monkeypatch.setattr(compose, "probe_aws_identity", lambda **kw: {"account": "111111111111", "arn": "x", "region": "us-east-1"})
    monkeypatch.setattr(compose, "build_engines", lambda **kw: {})  # 不起 worker
    advanced: list = []
    monkeypatch.setattr(detached, "advance_local_run", lambda advancer, meta, **kw: advanced.append(meta))
    other = tmp_path / "elsewhere"
    (other / "build").mkdir(parents=True)
    (other / "build" / "other.apk").write_bytes(b"other-apk-bytes")
    _toml(other, ("[devices]\nproject-arn = 'arn:aws:devicefarm:us-west-2:999999999999:project:other'\n"
                  "app-bucket = 'other-apps'\n[devices.android]\nos-version = '99'\n"
                  "[apps.wiki]\nandroid = { file = 'build/other.apk', package = 'org.other' }\n"))
    return tmp_path / "r", other, advanced


def _assert_submitted_device_and_app_values(meta) -> None:
    for job in meta.jobs:
        assert job.device_request.project_arn == PROJECT_ARN and job.device_request.device_arn == DEV_ARN
        assert job.target.app.bucket == "my-apps" and job.target.app.app_id == "org.wikipedia"


def test_local_background_advancer_uses_the_handed_over_device_and_app_values(tmp_path, monkeypatch, inline_children):
    """本机后台推进进程不读配置文件（ADR 0053 决策 1、决策 6 的护栏）：它在另一个工作目录（那里的 gherkai.toml 写着别的项目 ARN、
    设备与应用）里建 run，写下的运行定义与推进用的那一份里的设备与应用值仍是提交时解析、经标准输入交来的。推进与装配所在的模块在结构上
    也不引用 CLI 的配置模块。"""
    import hashlib
    import inspect

    import gherkai_runtime.detached as detached
    from gherkai_core.adapters.run_store.local import LocalRunStore
    from gherkai_core.model import AppRef, DeviceFarmRequest, Job, RunMeta, Scenario, Step, Target

    assert "gherkai_cli" not in inspect.getsource(detached)

    reports, other, advanced = _app_run_with_another_project_elsewhere(tmp_path, monkeypatch)
    inline_children.before_child = lambda child: os.chdir(other)
    feat = _feature(tmp_path, APP_FEATURE_TWO_SCOPES)
    _project_config_run_clock_tokens_and_release_fixed(monkeypatch)
    got = cli_exit(["submit", str(feat), "--report-dir", str(reports)])
    inline_children.settle()
    run_id = "20300101T000000Z-000001"
    sha = hashlib.sha256(b"apk-bytes").hexdigest()
    assert got == Exit(0, f"{run_id}\n", (
        "plan: 2 job(s)  (default_engine=novaact)\n"
        f"安装包 app.apk：已上传到 s3://my-apps/apps/{sha}/app.apk\n"
        f"已提交（本机后台推进中）。查进度：gherkai status {run_id} --backend local --report-dir {reports.resolve()}\n"))
    assert Path.cwd() == other.resolve()   # 后台推进进程确实在另一个目录里建的 run
    # 写下的与推进收到的都是提交时解析的项目 ARN、设备、应用桶与包名，不是另一个目录里那份配置文件给的
    app = {"alias": "wiki", "app_id": "org.wikipedia", "bucket": "my-apps", "key": f"apps/{sha}/app.apk", "sha256": sha}
    device_request = {"provider": "aws-device-farm", "billing_method": "METERED", "project_arn": PROJECT_ARN, "acquire_timeout_s": 600.0,
                      "device_arn": DEV_ARN}

    def job(scope: str, line: int) -> dict:
        return {"scope_id": scope, "scope_name": scope, "engine": "novaact",
                "scenarios": [{"id": f"{feat}:{line}", "name": scope, "steps": [{"index": 0, "keyword": "When", "text": '"做事"'}]}],
                "assertion_votes": 1, "timeout_s": 1500.0, "target": {"device": "android", "ui_kind": "app", "app": app},
                "device_request": device_request}

    # 期限是创建时刻加一次性余量 900 秒、两个 job 各自的墙钟预算 1500 秒与各自的本机尾段 310 秒
    assert json_doc((reports / run_id / "run_meta.json").read_bytes().decode("utf-8"), end="") == {
        "schema_version": 2, "cli_version": "1.5.0", "worker_protocol_version": 2, "run_id": run_id,
        "created_at": "2030-01-01T00:00:00+00:00", "deadline_at": "2030-01-01T01:15:20+00:00", "jobs": [job("a", 3), job("b", 6)],
        "extra_http_headers": None, "max_concurrency": 4, "steps_dir": None, "worker_variant": None, "worker_task_defs": None,
        "session_warmup_url": None}

    def job_meta(scope: str, line: int) -> Job:
        return Job(scope_id=scope, scope_name=scope, engine="novaact",
                   scenarios=(Scenario(id=f"{feat}:{line}", name=scope,
                                       steps=(Step(index=0, keyword="When", text='"做事"', argument=None),)),),
                   assertion_votes=1, timeout_s=1500.0,
                   target=Target(device="android", ui_kind="app",
                                 app=AppRef(alias="wiki", app_id="org.wikipedia", bucket="my-apps", key=f"apps/{sha}/app.apk",
                                            sha256=sha)),
                   device_request=DeviceFarmRequest(project_arn=PROJECT_ARN, device_arn=DEV_ARN, os_version=None,
                                                    billing_method="METERED", acquire_timeout_s=600.0, provider="aws-device-farm"))

    expected = RunMeta(
        run_id=run_id, created_at="2030-01-01T00:00:00+00:00", jobs=(job_meta("a", 3), job_meta("b", 6)),
        deadline_at="2030-01-01T01:15:20+00:00", worker_protocol_version=2, extra_http_headers=None, max_concurrency=4, steps_dir=None,
        worker_variant=None, worker_task_defs=None, cli_version="1.5.0", session_warmup_url=None)
    # 推进收到的那一份，与本机的读端从 run_meta.json 读回的那一份，都是这一份运行定义
    assert typed((advanced, LocalRunStore(reports).load_run_meta(run_id))) == typed(([expected], expected))


def test_cloud_tunnel_daemon_reads_the_run_with_the_values_submit_resolved(tmp_path, monkeypatch, inline_children):
    """云端的隧道守护进程同样不读配置文件（ADR 0053 决策 1）：配置文件给的 prefix（由它推出 runs 表）、region 与 profile 由 submit 解析后经标准输入交来；
    守护进程在另一个工作目录（那里的 gherkai.toml 写着别的值）里照这三个值打开 runs 表、读这个 run 的状态，读到终态即关闭会话。"""
    import threading
    import time
    from datetime import datetime, timezone

    from _inline_children import daemon_logs
    from test_backend_cloud import ORIGIN, _install_fake_tunnel, _patch_cloud_handles

    monkeypatch.chdir(tmp_path)
    _toml(tmp_path, "[common]\nregion = 'eu-west-1'\nprofile = 'team'\n[cloud]\nprefix = 'team-'\n")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _toml(elsewhere, "[common]\nregion = 'sa-east-1'\nprofile = 'other'\n[cloud]\nprefix = 'other-'\n")
    monkeypatch.delenv("AWS_REGION")   # 共用的测试环境把它定为 us-east-1；去掉之后 region 才取自配置文件
    _patch_cloud_handles(monkeypatch, [])
    service = _install_fake_tunnel(monkeypatch)
    opened_by_daemon: list = []
    submit_side_make = compose._make_ddb_table

    def make(table, *, region, profile):
        t = submit_side_make(table, region=region, profile=profile)
        if threading.current_thread() is not threading.main_thread():   # 守护进程那一侧：这个 run 已经 passed
            opened_by_daemon.append((table, region, profile))
            t.get_item = lambda **kw: {"Item": {"run_id": kw["Key"]["run_id"], "item_type": "STATE", "status": "passed",
                                                "jobs": {}}}
        return t

    monkeypatch.setattr(compose, "_make_ddb_table", make)
    # 创建时刻、run 的标识与本机时区都固定：submit 的输出与守护进程日志里的到点时刻（创建时刻加运行期限再加 300 秒）因此可以整份写出。
    # 时区取 Asia/Shanghai（UTC+8）：到点时刻按本机时区写，取 UTC 时换算与不换算写出同一个值、比不出来。
    monkeypatch.setattr(compose, "now", lambda: datetime(2030, 1, 2, 3, 4, 5, tzinfo=timezone.utc))
    run_id = "20300102T030405Z-abcdef"
    # 标识只给一次：交给守护进程的、打到标准输出的与照抄命令里的，有一处另生成一个标识，用例即以 StopIteration 失败
    monkeypatch.setattr(compose, "new_run_id", lambda at=None, ids=iter([run_id]): next(ids))
    inline_children.watch_kwargs = {"poll_interval_s": 0.05}   # 不注入存储：守护进程按交来的值自己打开 runs 表
    inline_children.before_child = lambda child: os.chdir(elsewhere)
    try:
        with pytest.MonkeyPatch.context() as zone:
            zone.setenv("TZ", "Asia/Shanghai")
            time.tzset()
            got = cli_exit(["submit", str(_feature(tmp_path)), "--backend", "cloud", "--expose-local", ORIGIN])
            inline_children.settle()
    finally:
        time.tzset()
    log = tmp_path / f"gherkai-tunnel-watch-{run_id}.log"
    assert (got, daemon_logs(), opened_by_daemon, inline_children.only().returncode, service.closed) == (
        Exit(0, f"{run_id}\n", (
            "plan: 1 job(s)  (default_engine=novaact)\n"
            "novaact: variant base · digest sha256:abababababab · revision "
            "arn:aws:ecs:us-east-1:111122223333:task-definition/gherkai-novaact-worker:7\n"
            "隧道已建立：http://localhost:3000 → https://t.ngrok-free.app（访问受本次运行专用的会话保护；"
            "持有隧道的 gherkai 进程退出时隧道随之关闭）\n"
            f"隧道由本机的后台进程持有（日志 {log}），它在 run 结束时关闭隧道。注意：本机需保持开机联网直到 run 终态——"
            "关机或断网会断开隧道，之后要访问被测应用的 job 将以导航失败告终。\n"
            "已提交到云端（提交记录已落库，云端已接管推进）。"
            f"查进度：gherkai status {run_id} --backend cloud --prefix team- --region eu-west-1 --profile team "
            "--report-dir reports\n")),
        {log.name: (f"tunnel-watch: 隧道已建立，等待 run {run_id} 结束（最晚到 2030-01-02 11:32:35 关闭）\n"
                    f"tunnel-watch: run {run_id} 已结束（passed），隧道已关闭\n")},
        [("team-runs", "eu-west-1", "team")], 0, True)


def test_account_check_only_swallows_credential_and_network_failures(tmp_path, monkeypatch, capsys):
    """账号比对是辅助提示（ADR 0053 决策 3）：凭证 / 网络类失败（botocore）只提示一句、继续；别的异常是程序错误，原样上抛、不吞。"""
    from botocore.exceptions import NoCredentialsError

    monkeypatch.chdir(tmp_path)
    _android_env(monkeypatch)
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
    run_id = "20300102T030405Z-abcdef"
    monkeypatch.setattr(compose, "new_run_id", lambda at=None: run_id)   # 开场一行里的 run 标识因此可以写出
    # 本机设备 run：没有配置文件，region 与项目 ARN 由选项给出、profile 不给
    feat = _feature(tmp_path, DEVICE_FEATURE)
    argv = ["run", str(feat), "--no-report", "--region", "us-east-1", "--android-device-arn", DEV_ARN,
            "--device-farm-project-arn", PROJECT_ARN]
    plan = ("plan: 1 job(s)  (default_engine=novaact)\n"
            f"  - scope='{feat}:3' engine=novaact target=android/web scenarios=1\n")

    def raise_(exc):
        def _f(**kw):
            raise exc
        return _f

    monkeypatch.setattr(compose, "probe_aws_identity", raise_(NoCredentialsError()))
    got = cli_exit(argv)
    assert (got.code, parse_output(got.out), got.err) == (
        0,
        ["", Tree([(0, "运行结果  总状态: passed"), (1, "总墙钟时长: 0.0s"), (1, "设备占用时长合计: 0.0s"),
                   (1, f"job '{feat}:3': passed")])],
        plan + "未能核对 Device Farm 项目所属的账号（Unable to locate credentials），继续执行\n"
        f"run_id={run_id}  开始运行：启动 worker 建立Device Farm 远程访问会话（将产生 AWS 费用）  max_concurrency=4 "
        "default_job_timeout=按目标缺省 ...\n"
        f"[core {feat}:3:event] scope_started\n")
    monkeypatch.setattr(compose, "probe_aws_identity", raise_(RuntimeError("bug")))
    # 入口抛出时 cli_exit 不返回出口，至此写出的两条流写回测试进程，从 capsys 读
    assert (outcome(cli_exit, argv), capsys.readouterr()) == (Raised(RuntimeError, "bug"), ("", plan))
