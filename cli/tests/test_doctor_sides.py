"""doctor 按参数只查一边（ADR 0041 决策四「查哪一边由参数定」「参数与所查那一边对不上时」，「组件与归属」的 `engines`、`aws`、`backend`、
`provider` 各条）。

各用例从命令行的 main 进入，比整份出口：人读形态比退出码、整个标准输出（表格按格比）与整个标准错误；`--json` 比整份文档。另在 botocore
的边界上记下发出的 AWS 请求（`aws_requests`）：查本机的整份序列为空。

夹具把输入摆成「另一边的行若被列出就会出现」的样子：两边都装着一个带自检的部署 provider、novaact 的 worker 定位得到、本机后端配置了
Device Farm 项目 ARN；查本机不出 backend 与 provider 两组、查云端不出 engines 与 steps 两组，才说明它们是按所查的一边被排除的。
AWS 的配置文件与凭证文件指向用例自己写的文件（凭证文件为空、实例元数据关掉），`aws.region` 一行按真实的 boto3 读这两份文件。
"""
from __future__ import annotations

import os
import platform
import shlex
import sys
from pathlib import Path

import pytest

from gherkai_cli import __main__ as m
from gherkai_runtime import compose
from gherkai_runtime import devicefarm

from _backend_data_versions import stub_backend_data_versions
from _doctor_rows import FAILED_TAIL, doc as _doc, human as _human
from _exits import AwsRequest, Exit, aws_requests, cli_exit, json_doc, parse_output

PY = platform.python_version()
_AWS_CONFIG = "[default]\nregion = eu-west-1\n[profile dev]\nregion = ap-south-1\n[profile bare]\noutput = json\n"
_DF_PROJECT = "arn:aws:devicefarm:us-west-2:123456789012:project:proj-1"
_NO_CONFIG = "未使用配置文件（按 --config、环境变量 GHERKAI_CONFIG、当前目录的 gherkai.toml 查找）"
_CREDENTIALS_ORIGIN = ("（凭证取自 --profile、环境变量 AWS_PROFILE 或配置文件 [common] profile 指定的 profile，都没有给时取 AWS SDK 缺省的"
                       "凭证来源）。请在这一来源配置可用的凭证（已过期的先刷新），再重新运行 doctor")
_NO_CREDENTIALS = f"AWS 凭证不可用：Unable to locate credentials{_CREDENTIALS_ORIGIN}"
_REAL_RESOLVE_WORKER_CMD = compose.resolve_worker_cmd  # 导入本模块时取到的真实定位链：夹具在每条用例里把它换成替身
# 导入本模块时取到的真实 provider 发现与加载：夹具在每条用例里把它们换成替身，provider 加载失败的几格换回真实的
_REAL_PROVIDER_ENTRY_POINTS = m._deploy.provider_entry_points
_REAL_RESOLVE_PROVIDER = m._deploy.resolve_provider
_NO_REGION = ("没解析出 region：给 --region，或设 AWS_REGION / AWS_DEFAULT_REGION，或在配置文件 [common] 里给 region，"
              "或让 --profile 指的 profile 配置里带 region")
_CONFLICT = ("--backend local 与 --prefix 不能同时给：--backend local 指定查本机，--prefix 指定查云端。"
             "要查云端，去掉 --backend local；要查本机，去掉 --prefix。\n")


class _Provider:
    """装上的部署 provider：自检报一项通过的工具链。查本机的输出里出现它，就说明 provider 组没有按所查的一边排除。"""

    name = "aws"

    def doctor(self, args):
        return [{"name": "node", "ok": True, "detail": "node v22.1.0"}]


@pytest.fixture
def doctor_env(tmp_path, monkeypatch):
    """两边共用的输入：novaact 的 worker 定位得到（能力自述取 conftest 的替身）、midscene 的没有；装着部署 provider；本机后端配置了项目
    ARN；AWS_REGION 为 us-east-1，AWS 配置文件里有 default、dev、bare 三个 profile，凭证文件为空。当前目录里没有 steps/。"""
    monkeypatch.chdir(tmp_path)
    for name in ("GHERKAI_STEPS_DIR", "AWS_DEFAULT_REGION"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    (tmp_path / "aws-config").write_text(_AWS_CONFIG, encoding="utf-8")
    (tmp_path / "aws-credentials").write_text("", encoding="utf-8")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "aws-config"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "aws-credentials"))
    monkeypatch.setenv("GHERKAI_DEVICE_FARM_PROJECT_ARN", _DF_PROJECT)
    monkeypatch.setattr(m, "_installed_version", lambda: "1.5.0")

    def locate(name, *, version):
        if name == "novaact":
            return compose.WorkerCmd(cmd=["python", "-m", "gherkai_worker_novaact"], cwd=None,
                                     source="同 venv 模块 gherkai_worker_novaact")
        raise compose.WorkerNotFoundError(name, f"引擎 {name} 的 worker 运行时未找到。装法略")

    monkeypatch.setattr(compose, "resolve_worker_cmd", locate)
    monkeypatch.setattr(m._deploy, "provider_entry_points", lambda: [object()])
    monkeypatch.setattr(m._deploy, "resolve_provider", lambda name, *, accepts_provider_option: (_Provider(), "aws", None))
    return tmp_path


def _head(config_file: str = _NO_CONFIG) -> list:
    return [("✓", "cli.version", False, f"gherkai 1.5.0，Python {PY}"), ("✓", "config.file", False, config_file)]


_LOCAL_ENGINES = [
    ("-", "engines.midscene", False, "引擎 midscene 的 worker 运行时未找到。装法略"),
    ("✓", "engines.novaact", False, "python -m gherkai_worker_novaact（同 venv 模块 gherkai_worker_novaact）"),
    ("✓", "engines.any", True, "至少一个引擎可用"),
    ("✓", "engines.model.novaact", False, "模型 nova-act-v1.0（本机 worker 自报）"),
    ("✓", "engines.targets.novaact", False, "支持的测试目标：桌面网页（本机 worker 自报）"),
    ("✓", "steps.dir", False, "无 steps/ 目录：只有内建确定性 step"),
    ("✓", "steps.load.novaact", False, "2 条确定性 step（含内建）；无 steps/ 目录，仅内建"),
]
_REGION_FROM_ENV = ("✓", "aws.region", True, "us-east-1（取自环境变量 AWS_REGION）")
_PROVIDER = ("✓", "provider.node", False, "node v22.1.0")


def _local(config_file: str = _NO_CONFIG, region=_REGION_FROM_ENV) -> list:
    return [*_head(config_file), *_LOCAL_ENGINES, region]


def _cloud_without_credentials(config_file: str = _NO_CONFIG, region=_REGION_FROM_ENV) -> list:
    """查云端、region 通过而凭证链为空：身份一行必修失败，后端只出未查的占位行，provider 组照列。"""
    return [*_head(config_file), region, ("✗", "aws.identity", True, _NO_CREDENTIALS),
            ("·", "backend.reachability", False, "未查：AWS 身份检查未通过"), _PROVIDER]


def _cloud_region_failed(region, config_file: str = _NO_CONFIG) -> list:
    """查云端而 aws.region 没有通过：不出身份一行，后端只出未查的占位行。"""
    return [*_head(config_file), region, ("·", "backend.reachability", False, "未查：region 检查未通过"), _PROVIDER]


_STS = [AwsRequest("sts", "GetCallerIdentity", {})]


# ---- 点名的输入 × 两种出口 ----

_LOCAL_FILE = '[common]\nbackend = "local"\n'
_CLOUD_FILE = '[common]\nbackend = "cloud"\n'
_INPUTS = {
    # 名字: (命令行参数, 项目配置文件的内容, 查哪一边)
    "no-arguments": ([], None, "local"),
    "backend-local": (["--backend", "local"], None, "local"),
    "backend-cloud": (["--backend", "cloud"], None, "cloud"),
    "prefix-only": (["--prefix", "vfy-"], None, "cloud"),
    "config-backend-cloud": ([], _CLOUD_FILE, "cloud"),
    "config-backend-local-with-prefix": (["--prefix", "vfy-"], _LOCAL_FILE, "cloud"),
    "backend-local-with-prefix": (["--backend", "local", "--prefix", "vfy-"], None, "conflict"),
}


@pytest.mark.parametrize("form", ["json", "human"])
@pytest.mark.parametrize("given", list(_INPUTS))
def test_doctor_checks_only_the_side_its_arguments_select(given, form, doctor_env, monkeypatch):
    """查哪一边按命令行与项目配置文件合成之后的结果定：`--backend cloud`、只给 `--prefix`、配置文件把后端设为 cloud 时查云端，配置文件
    写 `backend = "local"` 而命令行给了 `--prefix` 时同样查云端（命令行优先）；其余查本机。命令行上同时给了 `--backend local` 与
    `--prefix` 时两者相抵，入口以退出码 2 结束、不出检查项、不发 AWS 请求。查本机不发 AWS 请求。"""
    argv, config_text, side = _INPUTS[given]
    config_file = _NO_CONFIG
    if config_text is not None:
        (doctor_env / "gherkai.toml").write_text(config_text, encoding="utf-8")
        config_file = str((doctor_env / "gherkai.toml").resolve())
    requests = aws_requests(monkeypatch)
    got = cli_exit(["doctor", *argv, *(["--json"] if form == "json" else [])])
    seen = list(requests)
    if side == "conflict":
        assert (got, seen) == (Exit(2, "", _CONFLICT), [])
        return
    if side == "local":
        rows, ok, tail, want_requests = _local(config_file), True, ["自检通过"], []
    else:
        rows, ok, tail, want_requests = _cloud_without_credentials(config_file), False, [FAILED_TAIL], _STS
    if form == "json":
        assert (got.code, json_doc(got.out), got.err, seen) == (0 if ok else 2, _doc(rows, ok), "", want_requests)
    else:
        assert (got.code, parse_output(got.out), got.err, seen) == (0 if ok else 2, _human(rows, *tail), "", want_requests)


@pytest.mark.parametrize("form", ["json", "human"])
def test_local_doctor_does_not_check_a_deployment_prefix_against_the_rule(form, doctor_env, monkeypatch):
    """查本机的 doctor 不用部署前缀：环境变量 AWS_RESOURCE_PREFIX 与配置文件 [cloud] prefix 里不合取值规则的前缀都不拦它（[cloud] 节在
    本机后端下不生效），照常列出本机各行、以 0 结束，不发 AWS 请求（ADR 0033「命名」节「prefix 的取值规则」条只对查云端的 doctor）。"""
    monkeypatch.setenv("AWS_RESOURCE_PREFIX", "Prod-")
    (doctor_env / "gherkai.toml").write_text("[cloud]\nprefix = 'my_env-'\n", encoding="utf-8")
    config_file = str((doctor_env / "gherkai.toml").resolve())
    requests = aws_requests(monkeypatch)
    got = cli_exit(["doctor", *(["--json"] if form == "json" else [])])
    seen = list(requests)
    if form == "json":
        assert (got.code, json_doc(got.out), got.err, seen) == (0, _doc(_local(config_file), True), "", [])
    else:
        assert (got.code, parse_output(got.out), got.err, seen) == (0, _human(_local(config_file), "自检通过"), "", [])


def test_backend_local_with_prefix_is_rejected_whatever_the_config_file_says(doctor_env, monkeypatch):
    """相抵只看命令行上显式给出的两个参数：配置文件把后端设为 cloud、并在 [cloud] 里给了前缀，命令行的 `--backend local --prefix`
    照样以退出码 2 结束、不出检查项。"""
    (doctor_env / "gherkai.toml").write_text('[common]\nbackend = "cloud"\n[cloud]\nprefix = "p-"\n', encoding="utf-8")
    requests = aws_requests(monkeypatch)
    assert cli_exit(["doctor", "--backend", "local", "--prefix", "vfy-", "--json"]) == Exit(2, "", _CONFLICT)
    assert requests == []


# ---- aws.region：两边同一条规则（核 profile 存在，再解析 region） ----

def _config_file_path(tmp_path: Path) -> str:
    return str((tmp_path / "gherkai.toml").resolve())


_MISSING_SDK_PROFILE = ("✗", "aws.region", True,
                        "本机的 AWS 配置文件与凭证文件里都没有 AWS SDK 缺省所用的 profile（取自环境变量 AWS_DEFAULT_PROFILE 或 AWS_PROFILE，"
                        "设为空值的也算）：请改正或取消其中设了的那一个，或用 --profile 指定一个存在的 profile")
# 名字: (命令行参数, 环境变量（值为 None 即去掉）, 项目配置文件的内容, 期望的 aws.region 一行)
_REGION_CASES = {
    "from-option": (["--region", "eu-north-1"], {}, None, ("✓", "aws.region", True, "eu-north-1（取自 --region）")),
    "from-aws-region": ([], {}, None, _REGION_FROM_ENV),
    "from-aws-default-region": ([], {"AWS_REGION": None, "AWS_DEFAULT_REGION": "ca-central-1"}, None,
                                ("✓", "aws.region", True, "ca-central-1（取自环境变量 AWS_DEFAULT_REGION）")),
    "from-config-file": ([], {"AWS_REGION": None}, '[common]\nregion = "sa-east-1"\n',
                         ("✓", "aws.region", True, "sa-east-1（取自配置文件 {config} 的 [common] region）")),
    "from-named-profile": (["--profile", "dev"], {"AWS_REGION": None}, None,
                           ("✓", "aws.region", True, "ap-south-1（取自 AWS 配置里 profile dev 的 region）")),
    "from-default-profile": ([], {"AWS_REGION": None}, None,
                             ("✓", "aws.region", True, "eu-west-1（取自 AWS 配置里缺省 profile 的 region）")),
    "unresolved": (["--profile", "bare"], {"AWS_REGION": None}, None, ("✗", "aws.region", True, _NO_REGION)),
    "missing-profile-from-option": (
        ["--profile", "ghost"], {}, None,
        ("✗", "aws.region", True, "本机的 AWS 配置文件与凭证文件里都没有 profile ghost（取自 --profile）："
                                  "请改正这个名字，或在 AWS 配置里加上这个 profile")),
    "missing-profile-from-environment": (
        [], {"AWS_PROFILE": "ghost"}, None,
        ("✗", "aws.region", True, "本机的 AWS 配置文件与凭证文件里都没有 profile ghost（取自环境变量 AWS_PROFILE）："
                                  "请改正这个名字，或在 AWS 配置里加上这个 profile")),
    "missing-profile-from-config-file": (
        [], {}, '[common]\nprofile = "ghost"\n',
        ("✗", "aws.region", True, "本机的 AWS 配置文件与凭证文件里都没有 profile ghost（取自配置文件 {config} 的 [common] profile）："
                                  "请改正这个名字，或在 AWS 配置里加上这个 profile")),
    "missing-sdk-default-profile": ([], {"AWS_DEFAULT_PROFILE": "ghost-default"}, None, _MISSING_SDK_PROFILE),
    # gherkai 把空值当作没有给，SDK 仍把它当作 profile 名取用
    "empty-aws-profile": ([], {"AWS_PROFILE": ""}, None, _MISSING_SDK_PROFILE),
    "empty-aws-default-profile": ([], {"AWS_DEFAULT_PROFILE": ""}, None, _MISSING_SDK_PROFILE),
}


@pytest.mark.parametrize("side", ["local", "cloud"])
@pytest.mark.parametrize("case", list(_REGION_CASES))
def test_aws_region_row_follows_the_same_rule_on_both_sides(case, side, doctor_env, monkeypatch):
    """`aws.region` 必修、两边同一条规则：通过时说明写解析出的 region 与它取自哪一层；region 解析不出、profile 名不存在（取自命令行、
    环境变量 AWS_PROFILE、项目配置文件，或 gherkai 没有解析出 profile 而 SDK 缺省所用的那个不存在：AWS_DEFAULT_PROFILE 指向不存在的名字，
    或 AWS_PROFILE、AWS_DEFAULT_PROFILE 设为空值）都是这一行失败。
    region 取自命令行或环境变量时同样核 profile。SDK 缺省所用的那个名字不写进说明。查云端时 aws.region 没有通过即不出 aws.identity、不发
    请求；查本机不发任何 AWS 请求。"""
    argv, env, config_text, region = _REGION_CASES[case]
    for name, value in env.items():
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    config_file = _NO_CONFIG
    if config_text is not None:
        (doctor_env / "gherkai.toml").write_text(config_text, encoding="utf-8")
        config_file = _config_file_path(doctor_env)
        region = (*region[:3], region[3].format(config=config_file))
    passed = region[0] == "✓"
    if side == "local":
        rows, want_requests = _local(config_file, region), []
    elif passed:
        rows, want_requests = _cloud_without_credentials(config_file, region), _STS
    else:
        rows, want_requests = _cloud_region_failed(region, config_file), []
    ok = passed and side == "local"
    requests = aws_requests(monkeypatch)
    got = cli_exit(["doctor", *argv, *(["--backend", "cloud"] if side == "cloud" else []), "--json"])
    assert (got.code, json_doc(got.out), got.err, list(requests)) == (0 if ok else 2, _doc(rows, ok), "", want_requests)


def test_aws_region_row_reports_an_unreadable_aws_config_with_the_original_error(doctor_env, monkeypatch):
    """本机的 AWS 配置文件读不懂：`aws.region` 一行失败，说明带原错误与怎么办；两边相同，查本机不发请求。"""
    broken = doctor_env / "aws-config"
    broken.write_text("[profile broken\nregion = x\n", encoding="utf-8")
    region = ("✗", "aws.region", True,
              f"读本机的 AWS 配置出错：Unable to parse config file: {broken}。请修正这份配置之后重新运行 doctor")
    requests = aws_requests(monkeypatch)
    got = cli_exit(["doctor", "--json"])
    assert (got.code, json_doc(got.out), got.err) == (2, _doc(_local(region=region), False), "")
    got = cli_exit(["doctor", "--backend", "cloud", "--json"])
    assert (got.code, json_doc(got.out), got.err) == (2, _doc(_cloud_region_failed(region), False), "")
    assert requests == []


# credential_process 指向的命令：被执行时写下标记文件，然后以「没有凭证」失败
_CREDENTIAL_PROCESS = ("import pathlib, sys\npathlib.Path(sys.argv[1]).write_text('asked', encoding='utf-8')\n"
                       "sys.stderr.write('no credentials')\nsys.exit(1)\n")


@pytest.mark.parametrize("side", ["local", "cloud"])
def test_aws_region_row_does_not_fetch_credentials(side, doctor_env, monkeypatch):
    """`aws.region` 一行只读本机的 AWS 配置、不取凭证：所用的 profile 经 credential_process 取凭证时，查本机的 doctor 不执行那条命令、
    不发 AWS 请求。对照：查云端的 aws.identity 一行取凭证，执行了那条命令，它失败的原话进说明。"""
    script = doctor_env / "credential_process.py"
    script.write_text(_CREDENTIAL_PROCESS, encoding="utf-8")
    marker = doctor_env / "credential-process-ran"
    (doctor_env / "aws-config").write_text(f"{_AWS_CONFIG}[profile proc]\ncredential_process = {sys.executable} {script} {marker}\n",
                                           encoding="utf-8")
    requests = aws_requests(monkeypatch)
    got = cli_exit(["doctor", "--profile", "proc", *(["--backend", "cloud"] if side == "cloud" else []), "--json"])
    if side == "local":
        assert (got.code, json_doc(got.out), got.err, list(requests), marker.exists()) == (0, _doc(_local(), True), "", [], False)
        return
    rows = [*_head(), _REGION_FROM_ENV,
            ("✗", "aws.identity", True, f"AWS 凭证不可用：Error when retrieving credentials from custom-process: no credentials"
                                        f"{_CREDENTIALS_ORIGIN}"),
            ("·", "backend.reachability", False, "未查：AWS 身份检查未通过"), _PROVIDER]
    assert (got.code, json_doc(got.out), got.err, list(requests), marker.read_bytes().decode("utf-8")) == (
        2, _doc(rows, False), "", [], "asked")


# ---- 查云端不解析 steps 目录；配置文件里类型不对的取值照旧在分派之前结束 ----

@pytest.mark.parametrize("source", ["option", "environment", "config-file"])
def test_cloud_doctor_does_not_resolve_a_steps_dir_that_does_not_exist(source, doctor_env, monkeypatch):
    """查云端时给了不存在的 steps 目录（命令行、环境变量 GHERKAI_STEPS_DIR 与项目配置文件三种来源各一格，每格只给这一种）：不解析、
    不报错，输出与没给时相同。对照：同一格的输入在查本机时是必修的 steps.dir 一行失败、说明点名这个来源，定位到的引擎行与聚合项记未查。
    两次都比退出码、整个标准输出与整个标准错误；标准输出恰是一份文档加一个换行，读出的值与期望按值连同类型整份相比（`json_doc`）。"""
    missing = doctor_env / "nope"
    argv: list[str] = []
    config_file = _NO_CONFIG
    if source == "option":
        argv, origin = ["--steps-dir", str(missing)], "--steps-dir"
    elif source == "environment":
        monkeypatch.setenv("GHERKAI_STEPS_DIR", str(missing))
        origin = "env GHERKAI_STEPS_DIR"
    else:
        (doctor_env / "gherkai.toml").write_text(f'[common]\nsteps-dir = "{missing}"\n', encoding="utf-8")
        config_file = _config_file_path(doctor_env)
        origin = f"配置文件 {config_file} 的 steps-dir"
    got = cli_exit(["doctor", "--backend", "cloud", *argv, "--json"])
    assert (got.code, json_doc(got.out), got.err) == (2, _doc(_cloud_without_credentials(config_file), False), "")

    unchecked = "未查：steps 目录有误（见 steps.dir 一行），没有问能力自述"
    local = [*_head(config_file),
             ("-", "engines.midscene", False, "引擎 midscene 的 worker 运行时未找到。装法略"),
             ("·", "engines.novaact", False, f"python -m gherkai_worker_novaact（同 venv 模块 gherkai_worker_novaact）；{unchecked}"),
             ("·", "engines.any", False, unchecked),
             ("✗", "steps.dir", True, f"{origin}={str(missing)!r} 不是目录：其中的确定性 step 一条都加载不了。"
                                       "静默跳过等于把这些 step 悄悄换成 AI 判定（可能假绿），故拒绝运行"),
             _REGION_FROM_ENV]
    got = cli_exit(["doctor", *argv, "--json"])
    assert (got.code, json_doc(got.out), got.err) == (2, _doc(local, False), "")


def test_cloud_doctor_still_rejects_a_steps_dir_of_the_wrong_type_in_the_config_file(doctor_env, monkeypatch):
    """配置文件里类型不对的取值是配置文件不可用（ADR 0053）：查云端时照旧在分派之前以退出码 2 结束、不出检查项、不发请求；「不解析」
    只指不核目录在不在。"""
    (doctor_env / "gherkai.toml").write_text('[common]\nbackend = "cloud"\nsteps-dir = 7\n', encoding="utf-8")
    requests = aws_requests(monkeypatch)
    assert cli_exit(["doctor", "--json"]) == Exit(
        2, "", f"配置文件 {_config_file_path(doctor_env)} 的 [common] steps-dir 取值 7 无效：应为文本（要求与命令行选项 --steps-dir 相同）\n")
    assert requests == []


@pytest.mark.parametrize("side", [["--backend", "cloud"], []], ids=["cloud", "local"])
def test_a_steps_dir_of_the_wrong_type_makes_the_config_file_unusable_on_both_sides(side, doctor_env, monkeypatch):
    """配置文件里 steps-dir 写成数字：查云端（命令行给 `--backend cloud`）与查本机是同一句配置文件的错误、退出码 2、不出检查项、不发请求。"""
    (doctor_env / "gherkai.toml").write_text("[common]\nsteps-dir = 7\n", encoding="utf-8")
    requests = aws_requests(monkeypatch)
    got = cli_exit(["doctor", "--json", *side])
    assert (got, list(requests)) == (Exit(
        2, "", f"配置文件 {_config_file_path(doctor_env)} 的 [common] steps-dir 取值 7 无效：应为文本（要求与命令行选项 --steps-dir 相同）\n"),
        [])


# 配置文件里 steps-dir 的三种取值：不存在的目录、带空字符的串、指向自身的符号链接。名字都以 gk-steps- 开头，文件系统调用按它认出
_STEPS_VALUES = {
    # 名字: (TOML 里的写法, 相对配置文件目录的路径名, 是否在那里摆一个指向自身的符号链接)
    "missing": ('"gk-steps-missing"', "gk-steps-missing", False),
    "nul": ('"gk-steps-a\\u0000b"', "gk-steps-a\x00b", False),
    "self-symlink": ('"gk-steps-loop"', "gk-steps-loop", True),
}
_CLOUD_FORMS = {"backend-cloud": ["--backend", "cloud"], "prefix-only": ["--prefix", "vfy-"]}


def _write_steps_config(cfg_dir: Path, value: str | None) -> Path:
    """在 cfg_dir 写项目配置文件：value 是 _STEPS_VALUES 的名字，None 即同一位置的配置文件不写 steps-dir。返回解析之后的配置文件路径。"""
    path = cfg_dir / "gherkai.toml"
    if value is None:
        path.write_text("[common]\n", encoding="utf-8")
    else:
        toml, name, loop = _STEPS_VALUES[value]
        path.write_text(f"[common]\nsteps-dir = {toml}\n", encoding="utf-8")
        if loop:
            (cfg_dir / name).symlink_to(name)
    return path.resolve()


def _steps_fs_calls(mp) -> list[tuple[str, str]]:
    """记下对名字带 gk-steps- 的路径的 os.lstat、os.stat、os.readlink、os.scandir 调用（路径解析与判断目录都经这几个），按先后。"""
    calls: list[tuple[str, str]] = []
    for name in ("lstat", "stat", "readlink", "scandir"):
        def recorder(*args, _name=name, _real=getattr(os, name), **kwargs):
            if args and isinstance(args[0], (str, bytes, os.PathLike)) and "gk-steps-" in os.fsdecode(args[0]):
                calls.append((_name, os.fsdecode(args[0])))
            return _real(*args, **kwargs)
        mp.setattr(os, name, recorder)
    return calls


@pytest.mark.parametrize("form", list(_CLOUD_FORMS))
@pytest.mark.parametrize("value", list(_STEPS_VALUES))
def test_cloud_doctor_does_not_resolve_the_steps_dir_from_the_config_file(value, form, doctor_env, monkeypatch):
    """查云端的 doctor（`--backend cloud` 与只给 `--prefix` 两种形态）不解析配置文件里的 steps-dir：不存在的目录、带空字符的串、指向
    自身的符号链接三种取值，退出码、整个标准输出与整个标准错误都与同一位置的配置文件不写这一项时相同，也与这里写出的期望相同；执行
    期间对那个路径的文件系统调用一次也没有。对照见下一条：同样三种取值在查本机时各有自己的结果，对那个路径的调用也记得到。"""
    argv = ["doctor", "--json", *_CLOUD_FORMS[form]]
    _write_steps_config(doctor_env, None)
    without = cli_exit(argv)
    config_file = _write_steps_config(doctor_env, value)
    with monkeypatch.context() as mp:
        calls = _steps_fs_calls(mp)
        got = cli_exit(argv)
    expected = (2, _doc(_cloud_without_credentials(str(config_file)), False), "")
    assert ((got.code, json_doc(got.out), got.err), (without.code, json_doc(without.out), without.err), calls) == (expected, expected, [])


_NOT_A_DIR = "不是目录：其中的确定性 step 一条都加载不了。静默跳过等于把这些 step 悄悄换成 AI 判定（可能假绿），故拒绝运行"
_UNCHECKED = "未查：steps 目录有误（见 steps.dir 一行），没有问能力自述"


@pytest.mark.parametrize("value", list(_STEPS_VALUES))
def test_local_doctor_resolves_the_steps_dir_from_the_config_file(value, doctor_env, monkeypatch):
    """对照：查本机的 doctor 照旧解析配置文件里的 steps-dir。不存在的目录与指向自身的符号链接解析得出、不是目录，必修的 steps.dir 一行
    失败、引擎行与聚合项记未查；带空字符的串解析不了，配置文件不可用、在分派之前以退出码 2 结束、不出检查项。路径解析与判断目录对那个
    路径的文件系统调用按先后记下。"""
    config_file = _write_steps_config(doctor_env, value)
    target = str(config_file.parent / _STEPS_VALUES[value][1])
    with monkeypatch.context() as mp:
        calls = _steps_fs_calls(mp)
        got = cli_exit(["doctor", "--json"])
    if value == "nul":
        assert (got, calls) == (Exit(2, "", f"配置文件 {config_file} 里的路径 'gk-steps-a\\x00b' 不是可用的路径，请改成一个有效的路径\n"),
                                [("lstat", target)])
        return
    rows = [*_head(str(config_file)),
            ("-", "engines.midscene", False, "引擎 midscene 的 worker 运行时未找到。装法略"),
            ("·", "engines.novaact", False, f"python -m gherkai_worker_novaact（同 venv 模块 gherkai_worker_novaact）；{_UNCHECKED}"),
            ("·", "engines.any", False, _UNCHECKED),
            ("✗", "steps.dir", True, f"配置文件 {config_file} 的 steps-dir={target!r} {_NOT_A_DIR}"),
            _REGION_FROM_ENV]
    expected_calls = {"missing": [("lstat", target), ("stat", target)],
                      "self-symlink": [("lstat", target), ("readlink", target), ("lstat", target), ("stat", target)]}[value]
    assert (got.code, json_doc(got.out), got.err, calls) == (2, _doc(rows, False), "", expected_calls)


# ---- engines.any：恒必修；失败时说明末尾指向查云端的 doctor ----

_ENGINES_NONE = "两个引擎都不可用（见上两行），用到它们的 run 与本机后端的 submit 在执行之前同样会被拒绝：本机后端一个 job 也起不来；"


_PROFILE_NOT_FOUND_GHOST = ("✗", "aws.region", True, "本机的 AWS 配置文件与凭证文件里都没有 profile ghost（取自 --profile）："
                                                    "请改正这个名字，或在 AWS 配置里加上这个 profile")


@pytest.mark.parametrize("form", ["json", "human"])
@pytest.mark.parametrize("argv, env, aws_config, cmd, region", [
    # profile 由命令行选项给出：命令里带 --profile
    (["--profile", "dev"], {}, None, "gherkai doctor --backend cloud --prefix <前缀> --region us-east-1 --profile dev",
     _REGION_FROM_ENV),
    # profile 取自环境变量 AWS_PROFILE：同样带 --profile
    ([], {"AWS_PROFILE": "dev"}, None, "gherkai doctor --backend cloud --prefix <前缀> --region us-east-1 --profile dev",
     _REGION_FROM_ENV),
    # 没有给 profile：不带
    ([], {}, None, "gherkai doctor --backend cloud --prefix <前缀> --region us-east-1", _REGION_FROM_ENV),
    # region 也没有解析出：命令里只有占位的前缀
    (["--profile", "bare"], {"AWS_REGION": None}, None, "gherkai doctor --backend cloud --prefix <前缀> --profile bare",
     ("✗", "aws.region", True, _NO_REGION)),
    # profile 名不存在：aws.region 一行失败，命令行上给的 region 照样带上
    (["--region", "eu-north-1", "--profile", "ghost"], {}, None,
     "gherkai doctor --backend cloud --prefix <前缀> --region eu-north-1 --profile ghost", _PROFILE_NOT_FOUND_GHOST),
    # 本机的 AWS 配置读不懂：同上
    (["--region", "eu-north-1"], {}, "[profile broken\nregion = x\n", "gherkai doctor --backend cloud --prefix <前缀> --region eu-north-1",
     ("✗", "aws.region", True, "读本机的 AWS 配置出错：Unable to parse config file: {aws_config}。请修正这份配置之后重新运行 doctor")),
    # 值以连字符开头写成 --选项=值，要 shell 转义的值经转义
    (["--profile=-qa"], {}, _AWS_CONFIG + "[profile -qa]\n", "gherkai doctor --backend cloud --prefix <前缀> --region us-east-1 --profile=-qa",
     _REGION_FROM_ENV),
    (["--profile", "qa&dev"], {}, _AWS_CONFIG + "[profile qa&dev]\n",
     "gherkai doctor --backend cloud --prefix <前缀> --region us-east-1 --profile 'qa&dev'", _REGION_FROM_ENV),
], ids=["profile-from-option", "profile-from-AWS_PROFILE", "no-profile", "no-region", "profile-not-found", "unreadable-aws-config",
        "hyphen-value", "quoted-value"])
def test_engines_any_failure_ends_with_the_command_that_checks_the_cloud(argv, env, aws_config, cmd, region, form, doctor_env,
                                                                          monkeypatch):
    """查本机、两个引擎都没有定位到：聚合项必修失败、退出码 2；说明末尾那一句给出查云端的命令，前缀写占位，这次解析出的 region 与
    profile 按照抄的云端命令的规则带上（解析出了就带，profile 取自命令行选项与取自环境变量 AWS_PROFILE 一样）：profile 不存在或本机的
    AWS 配置读不懂时，命令行、环境变量与项目配置文件给出的 region 照样带上；每个值经 shell 转义，以连字符开头的写成 `--选项=值`。本机
    没有引擎只在查本机时让 doctor 失败（查云端不出 engines 组，见上面各格）。"""
    for name, value in env.items():
        monkeypatch.delenv(name, raising=False) if value is None else monkeypatch.setenv(name, value)
    if aws_config is not None:
        (doctor_env / "aws-config").write_text(aws_config, encoding="utf-8")
        region = (*region[:3], region[3].format(aws_config=doctor_env / "aws-config"))

    def nothing(name, *, version):
        raise compose.WorkerNotFoundError(name, f"引擎 {name} 的 worker 运行时未找到。装法略")

    monkeypatch.setattr(compose, "resolve_worker_cmd", nothing)
    rows = [*_head(),
            ("-", "engines.midscene", False, "引擎 midscene 的 worker 运行时未找到。装法略"),
            ("-", "engines.novaact", False, "引擎 novaact 的 worker 运行时未找到。装法略"),
            ("✗", "engines.any", True, f"{_ENGINES_NONE}只用云端后端时，用 {cmd} 查云端"),
            ("✓", "steps.dir", False, "无 steps/ 目录：只有内建确定性 step"),
            region]
    got = cli_exit(["doctor", *argv, *(["--json"] if form == "json" else [])])
    if form == "json":
        # 整个标准输出恰是一份文档加一个换行，读出的值与期望按值连同类型整份相比
        assert (got.code, json_doc(got.out), got.err) == (2, _doc(rows, False), "")
    else:
        assert (got.code, parse_output(got.out), got.err) == (
            2, _human(rows, "自检有失败项（✗ 为必修；- 为可选能力缺失）"), "")


# ---- 查云端各行都通过时：provider 加载失败是可选项、停止宽限比对按引擎跳过 ----

_DV = {"run_record_format": 2, "worker_protocol": 2, "backend_interface": 1}
_DV_DETAIL = ("本机与后端的数据版本都相同。run 记录格式版本 后端 2、本机 2；worker 协议版本 后端 2、本机 2；云端后端接口版本 后端 1、本机 1"
              "（后端记下的发行版本：1.5.0；本机 gherkai 1.5.0）")


def _cloud_backend_passes(monkeypatch) -> None:
    """云端后端的读取换成替身，各行摆成通过：身份、数据版本与本机相同、资源齐、默认 variant 两个引擎都解析得到、停止宽限 600 秒、
    没有部署设备支持。"""
    monkeypatch.setattr(compose, "probe_aws_identity", lambda *, region, profile: {
        "account": "123456789012", "arn": "arn:aws:sts::123456789012:assumed-role/r/s", "region": region})
    stub_backend_data_versions(monkeypatch)
    monkeypatch.setattr(compose, "preflight_cloud_resources", lambda **kw: None)
    monkeypatch.setattr(compose, "read_worker_default", lambda **kw: "base")
    monkeypatch.setattr(compose, "resolve_worker_variant", lambda **kw: {e: compose.WorkerResolution(
        engine=e, variant=kw["variant"], revision_arn=f"arn:{e}:7", digest="sha256:0", worker_protocol_version=2,
        capabilities={"engine": e, "targets": [{"device": "desktop", "ui_kinds": ["web"]}]},
        pushed_at="2026-09-08T00:00:00+00:00") for e in kw["engines"]})
    monkeypatch.setattr(compose, "read_task_def_stop_timeout", lambda revision_arn, *, engine, region=None, profile=None, ecs=None: 600)
    monkeypatch.setattr(compose, "read_device_farm_project", lambda **kw: None)
    monkeypatch.setattr(devicefarm, "list_open_sessions", lambda *a, **kw: pytest.fail("没有项目 ARN 时不该列举会话"))


def _cloud_passing(grace, provider) -> list:
    return [*_head(),
            ("✓", "aws.region", True, "us-east-1（取自环境变量 AWS_REGION）"),
            ("✓", "aws.identity", True, "身份 arn:aws:sts::123456789012:assumed-role/r/s"),
            ("✓", "backend.data_versions", True, _DV_DETAIL, {"data_versions": {"cli": _DV, "backend": _DV}}),
            ("✓", "backend.resources", True, "运行状态表、events 表、cluster、两引擎 task-def、三个 Lambda 都在；报告前缀与 --report-dir 一致"),
            ("✓", "backend.worker.default", False, "默认 variant base"),
            ("✓", "backend.worker.midscene", False, "variant base → arn:midscene:7（镜像的 worker 协议版本 2）"),
            ("✓", "backend.worker.novaact", False, "variant base → arn:novaact:7（镜像的 worker 协议版本 2）"),
            ("✓", "backend.worker.any", True, "至少一个引擎的默认 variant 镜像可用"),
            grace,
            ("-", "backend.devices.project", False,
             "部署未启用设备支持：这个后端部署时没有建立 Device Farm 项目（部署方没有 Device Farm 权限时如此），带设备目标的云端 run "
             "会在提交前被拒。需要时请部署方用有 Device Farm 权限的凭证重新执行 gherkai deploy --provider aws --prefix vfy- --region "
             "us-east-1 …"),
            provider]


_NOVA_ONLY_GRACE = ("✓", "backend.worker.grace", False,
                    "novaact: 收尾需 150s ≤ 云端停止宽限 600s；midscene: 没有比，本机取不到它的最短收尾宽限：本机没有定位到它的 worker。"
                    "只提交、不在本机执行时不需要本机 worker")


def _installed_provider_that_fails_to_load(monkeypatch) -> None:
    """装着一个部署 provider、加载时失败：发现结果里只有一个真实的 entry point，它指向一个不存在的模块，加载经真实的 import 失败。
    provider 的发现与加载换回真实的那一层。"""
    from importlib.metadata import EntryPoint

    broken = EntryPoint(name="aws", value="gherkai_missing_provider.cli:Provider", group=m._deploy.PROVIDER_GROUP)
    monkeypatch.setattr(m._deploy, "provider_entry_points", _REAL_PROVIDER_ENTRY_POINTS)
    monkeypatch.setattr(m._deploy, "resolve_provider", _REAL_RESOLVE_PROVIDER)
    monkeypatch.setattr(m._deploy, "entry_points", lambda group: [broken] if group == m._deploy.PROVIDER_GROUP else [])


# doctor 不接受 --provider：说明只给重装一条出路（gherkai deploy 上的同一句另带「或 --provider 换一个」，见 test_deploy_cmd.py）
_PROVIDER_FAILS_TO_LOAD = ("部署 provider 'aws' 加载失败（entry point gherkai_missing_provider.cli:Provider）：ModuleNotFoundError: "
                           "No module named 'gherkai_missing_provider'——装了但不可用（版本不匹配？半装？），重装 `gherkai[deploy-aws]`。")


def test_cloud_doctor_gives_only_the_way_out_doctor_can_take_when_the_provider_fails_to_load(doctor_env, monkeypatch):
    """`doctor --json --backend cloud`、部署 provider 装了而加载失败：provider 一行的说明只给重装一条出路（doctor 不接受 --provider）。
    整份文档比：region 通过、凭证链为空，身份一行失败。"""
    _installed_provider_that_fails_to_load(monkeypatch)
    rows = [*_head(), _REGION_FROM_ENV, ("✗", "aws.identity", True, _NO_CREDENTIALS),
            ("·", "backend.reachability", False, "未查：AWS 身份检查未通过"),
            ("-", "provider.deploy-aws", False, _PROVIDER_FAILS_TO_LOAD)]
    got = cli_exit(["doctor", "--json", "--backend", "cloud"])
    assert (got.code, json_doc(got.out), got.err) == (2, _doc(rows, False), "")


def test_cloud_doctor_names_no_option_it_does_not_take_when_several_providers_are_installed(doctor_env, monkeypatch):
    """`doctor --json --backend cloud`、装着两个部署 provider（发现结果里是两个真实的 entry point，都没有被加载）：provider 一行记未查，
    说明只讲部署时怎样指名，不请人在 doctor 上用它不接受的 `--provider`（`gherkai deploy` 上的同一句见 test_deploy_cmd.py）。整份文档比。"""
    from importlib.metadata import EntryPoint

    two = [EntryPoint(name=name, value=f"gherkai_missing_provider_{name}.cli:Provider", group=m._deploy.PROVIDER_GROUP)
           for name in ("aws", "gcp")]
    monkeypatch.setattr(m._deploy, "provider_entry_points", _REAL_PROVIDER_ENTRY_POINTS)
    monkeypatch.setattr(m._deploy, "resolve_provider", _REAL_RESOLVE_PROVIDER)
    monkeypatch.setattr(m._deploy, "entry_points", lambda group: two if group == m._deploy.PROVIDER_GROUP else [])
    rows = [*_head(), _REGION_FROM_ENV, ("✗", "aws.identity", True, _NO_CREDENTIALS),
            ("·", "backend.reachability", False, "未查：AWS 身份检查未通过"),
            ("·", "provider.deploy-aws", False, "装了多个部署 provider（aws, gcp）；部署时用部署命令的 --provider <名> 指定其一。")]
    got = cli_exit(["doctor", "--json", "--backend", "cloud"])
    assert (got.code, json_doc(got.out), got.err) == (2, _doc(rows, False), "")


@pytest.mark.parametrize("form", ["json", "human"])
def test_cloud_doctor_reports_a_provider_that_fails_to_load_as_optional(form, doctor_env, monkeypatch):
    """查云端、云端后端各行都通过：部署 provider 装了而加载失败是可选项失败，退出码仍为 0（云端提交用不到它）；人读尾行点出部署工具链
    有缺口。查云端时 engines 与 steps 两组不出现（novaact 的 worker 定位得到也一样）；本机有不可用的引擎时也没有「不可用的引擎」
    一句，见下面停止宽限比对那一条的人读各格。"""
    _cloud_backend_passes(monkeypatch)
    _installed_provider_that_fails_to_load(monkeypatch)
    rows = _cloud_passing(_NOVA_ONLY_GRACE, ("-", "provider.deploy-aws", False, _PROVIDER_FAILS_TO_LOAD))
    got = cli_exit(["doctor", "--prefix", "vfy-", *(["--json"] if form == "json" else [])])
    if form == "json":
        assert (got.code, json_doc(got.out), got.err) == (0, _doc(rows, True), "")
    else:
        assert (got.code, parse_output(got.out), got.err) == (0, _human(
            rows, "部署工具链有缺口（provider 段）：只影响 gherkai deploy / push-worker，不影响提交与本机运行", "自检通过"), "")


# 默认指针读到不能用作 variant 名的值：带前导空格的 base 与保留名 latest，各自那一句的形态说明
_POINTER_FORMS = {
    " base": ("variant 名不合法：' base'。variant 名就是 ECR 里的镜像 tag：以字母、数字或下划线开头，其后只含字母、数字、下划线、`.` 与 "
              "`-`，总长不超过 128 个字符。"),
    "latest": "`latest` 是保留名，不能用作 variant 名，请换一个名字。",
}


@pytest.mark.parametrize("value", list(_POINTER_FORMS))
def test_cloud_doctor_says_who_writes_a_default_pointer_that_is_not_a_variant_name(value, doctor_env, monkeypatch):
    """`doctor --json --backend cloud`，云端后端各行摆成通过，只有默认指针读到带前导空格的 base 或保留名 latest：默认 variant 一行必修失败，
    说明点名参数、写明读到的值与应有的形态与由谁写入，再给提交时显式指定与请部署方重设两条出路；逐引擎行、聚合项与停止宽限不出现，
    设备支持一行照常。整份文档比。"""
    _cloud_backend_passes(monkeypatch)
    monkeypatch.setattr(compose, "read_worker_default", lambda **kw: value)
    passing = _cloud_passing(None, _PROVIDER)
    rows = [*passing[:6],
            ("✗", "backend.worker.default", True,
             f"后端的默认 worker variant 指针（SSM /vfy-backend/worker-default）读到的值不能用作 variant 名。{_POINTER_FORMS[value]}"
             "这个参数由 `gherkai deploy` 初始化、由 `push-worker --set-default` 写入，通常是被手工改过。提交时用 --worker-variant 显式指定，"
             "或请部署方重设默认指针"),
            *passing[-2:]]
    assert [r[1] for r in rows] == ["cli.version", "config.file", "aws.region", "aws.identity", "backend.data_versions", "backend.resources",
                                    "backend.worker.default", "backend.devices.project", "provider.node"], "前提：取出的是这几行"
    got = cli_exit(["doctor", "--json", "--backend", "cloud", "--prefix", "vfy-"])
    assert (got.code, json_doc(got.out), got.err) == (2, _doc(rows, False), "")


# 协议版本不同的那一格：midscene 的拉起命令经 GHERKAI_WORKER_MIDSCENE_CMD 指向这个假 worker，它的能力自述报协议版本 3（本机是 2），由
# 真实的定位链与能力自述查询起子进程问到；说明里的 <假 worker> 换成它的拉起命令
_PROTOCOL_3_WORKER = 'import json\nprint(json.dumps({"schema_version": 3, "engine": "midscene"}))\n'
_REAL_QUERY_CAPABILITIES = compose.query_capabilities  # 导入本模块时取到的真实查询：conftest 在每条用例里把它换成替身
_MISMATCH = "它的 worker 协议版本不同（引擎 midscene 的 worker（<假 worker>）报出的 worker 协议版本是 3，本机 gherkai 1.5.0 是 2）"


@pytest.mark.parametrize("form", ["json", "human"])
@pytest.mark.parametrize("midscene, grace", [
    ("mismatch", ("✓", "backend.worker.grace", False,
                  f"novaact: 收尾需 150s ≤ 云端停止宽限 600s；midscene: 没有比，本机取不到它的最短收尾宽限：{_MISMATCH}。"
                  "只提交、不在本机执行时不需要本机 worker")),
    ("unavailable", ("✓", "backend.worker.grace", False,
                     "novaact: 收尾需 150s ≤ 云端停止宽限 600s；midscene: 没有比，本机取不到它的最短收尾宽限：它的 worker 不可用"
                     "（引擎 midscene 的 worker 起不来：[Errno 13] Permission denied）。只提交、不在本机执行时不需要本机 worker")),
    ("override-unparsable", ("✓", "backend.worker.grace", False,
                             "novaact: 收尾需 150s ≤ 云端停止宽限 600s；midscene: 没有比，本机取不到它的最短收尾宽限：它的拉起命令没有生效"
                             "（env GHERKAI_WORKER_MIDSCENE_CMD 的值无法解析（引号没有配对，或末尾的反斜杠后面没有字符）：'node \"unterminated'"
                             "——修正它的写法，"
                             "或 unset 它改用已安装的 worker）。只提交、不在本机执行时不需要本机 worker")),
    ("not-found", _NOVA_ONLY_GRACE),
], ids=["mismatch", "unavailable", "override-unparsable", "not-found"])
def test_cloud_grace_comparison_skips_an_engine_whose_local_worker_cannot_answer(midscene, grace, form, doctor_env,
                                                                                  monkeypatch):
    """停止宽限比对问本机 worker 的最短收尾宽限：没有定位到、显式覆写的拉起命令解析不了、协议版本不同、其余的不可用，这个引擎都不比，
    说明写是哪一种原因（拉起命令解析不了时写定位链给的那一句处置指引，不说成没有定位到；协议版本不同时写两边的值、不加固定话）；比到了
    另一个引擎，这一行按比了的那部分给结果。人读形态的尾行只有「自检通过」：查本机才点名不可用的引擎，前三格的 midscene 若在查本机时就会被
    点名。--json 比退出码、整个标准输出（恰是一份文档加一个换行，按值连同类型比）与整个标准错误。"""
    _cloud_backend_passes(monkeypatch)
    fixture_locate = compose.resolve_worker_cmd
    real_caps = compose.query_capabilities
    if midscene == "override-unparsable":
        monkeypatch.setenv("GHERKAI_WORKER_MIDSCENE_CMD", 'node "unterminated')
    elif midscene == "mismatch":
        worker = doctor_env / "protocol_3_worker.py"
        worker.write_text(_PROTOCOL_3_WORKER, encoding="utf-8")
        monkeypatch.setenv("GHERKAI_WORKER_MIDSCENE_CMD", f"{shlex.quote(sys.executable)} {shlex.quote(str(worker))}")
        grace = (*grace[:3], grace[3].replace("<假 worker>", f"{sys.executable} {worker}"))

    def locate(name, *, version):
        if name == "midscene" and midscene in ("override-unparsable", "mismatch"):
            return _REAL_RESOLVE_WORKER_CMD(name, version=version)  # 真实的定位链：第 1 级的覆写
        if name == "midscene" and midscene == "unavailable":
            return compose.WorkerCmd(cmd=["node", "mid.mjs"], cwd=None, source="env GHERKAI_WORKER_MIDSCENE_CMD")
        return fixture_locate(name, version=version)

    def caps(engine, **kw):
        if engine == "midscene" and midscene == "mismatch":
            return _REAL_QUERY_CAPABILITIES(engine, **kw)  # 真实的查询：起假 worker 的子进程问能力自述
        if engine == "midscene" and midscene == "unavailable":
            raise compose.WorkerUnavailableError(engine, "引擎 midscene 的 worker 起不来：[Errno 13] Permission denied")
        return real_caps(engine, **kw)

    monkeypatch.setattr(compose, "resolve_worker_cmd", locate)
    monkeypatch.setattr(compose, "query_capabilities", caps)
    rows = _cloud_passing(grace, _PROVIDER)
    got = cli_exit(["doctor", "--prefix", "vfy-", *(["--json"] if form == "json" else [])])
    if form == "json":
        assert (got.code, json_doc(got.out), got.err) == (0, _doc(rows, True), "")
    else:
        assert (got.code, parse_output(got.out), got.err) == (0, _human(rows, "自检通过"), "")


def test_cloud_grace_comparison_is_unchecked_when_no_resolved_engine_can_answer(doctor_env, monkeypatch):
    """解析到镜像的两个引擎本机都取不到最短收尾宽限：一项比对都没做，这一行记未查，说明逐个引擎写原因。"""
    _cloud_backend_passes(monkeypatch)

    def caps(engine, *, cli_version, **kw):
        compose.resolve_worker_cmd(engine, version=cli_version)  # 同真实的查询：先定位，没有定位到即抛出
        raise compose.WorkerSelfDescribeError(engine, 1, "boom", "能力自述")

    monkeypatch.setattr(compose, "query_capabilities", caps)
    reason = ("它的 worker 不可用（引擎 novaact 的能力自述失败（退出码 1）：boom（以 worker 自己的报错为准；若它只报了一句解析错误、"
              "没说原因，常见成因是 steps/ 目录里的文件加载失败，或这个 worker 不认能力自述这个入口））")
    grace = ("·", "backend.worker.grace", False,
             "未查：midscene: 没有比，本机取不到它的最短收尾宽限：本机没有定位到它的 worker；"
             f"novaact: 没有比，本机取不到它的最短收尾宽限：{reason}。只提交、不在本机执行时不需要本机 worker")
    got = cli_exit(["doctor", "--prefix", "vfy-", "--json"])
    assert (got.code, json_doc(got.out), got.err) == (0, _doc(_cloud_passing(grace, _PROVIDER), True), "")


@pytest.mark.parametrize("env, region", [
    ({}, ("✓", "aws.region", True, "us-east-1（取自环境变量 AWS_REGION）；没有核 profile：本机没有装 AWS 的依赖，读不了 profile 的配置")),
    ({"AWS_REGION": None}, ("✗", "aws.region", True, f"{_NO_REGION}；没有核 profile：本机没有装 AWS 的依赖，读不了 profile 的配置")),
], ids=["region-from-environment", "no-region"])
def test_aws_region_row_without_the_aws_sdk_judges_by_the_resolved_region(env, region, doctor_env, monkeypatch):
    """机器上没有 AWS 的依赖、读不了 profile 配置：这一行按前四层解析出的 region 判，说明写明没有核 profile；profile 配置里的 region
    读不到，前四层都没有给时这一行失败。"""
    for name in env:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setitem(sys.modules, "boto3", None)  # import boto3 即失败，同没有装
    got = cli_exit(["doctor", "--profile", "ghost", "--json"])
    ok = region[0] == "✓"
    assert (got.code, json_doc(got.out), got.err) == (0 if ok else 2, _doc(_local(region=region), ok), "")


_DOCTOR_HELP = """\
usage: gherkai doctor [-h] [--backend {local,cloud}] [--prefix P] [--region R] [--profile NAME] [--report-dir DIR] [--steps-dir DIR] [--json] [--config FILE]

options:
  -h, --help            show this help message and exit
  --backend {local,cloud}
                        查哪一边：local 查本机（引擎 worker、steps 目录，也核 region），cloud 查云端（region、凭证、后端与部署工具链）；给了 --prefix 也查云端；两者都没有给时取配置文件的 backend，再没有时查本机。选 local 时不能同时给 --prefix
  --prefix P            [cloud] 资源名前缀（须与部署一致）
  --region R
  --profile NAME
  --report-dir DIR      [cloud] 与后端报告前缀比对（须与 submit 用的一致）
  --steps-dir DIR       你自己的确定性 step 目录（不给时依次取环境变量 GHERKAI_STEPS_DIR、配置文件的 steps-dir，都没有则 ./steps 存在即用）：worker 启动时按路径排序递归加载其中的 step 定义文件，注册进它的确定性 step 注册表
  --json                输出机器可读 JSON（{ok, checks[]}）
  --config FILE         项目配置文件 gherkai.toml 的路径（不给时依次找环境变量 GHERKAI_CONFIG、当前目录的 gherkai.toml；都没有就不用配置文件）。取值顺序：命令行选项 > 环境变量 > 配置文件 > 内建默认
"""
_DOCTOR_LISTING = ("    doctor              自检环境（只读），按参数只查一边：查本机列引擎 worker、steps 目录与 region，查云端列 region、凭证、"
                   "后端资源与数据版本、部署工具链；必修项全过则退出码为 0，任一必修项失败则退出码为 2（可选能力缺失只标 -）")
_COMMANDS = "{run,plan,submit,status,explain,list-runs,settle-runs,list-engines,doctor,list-deterministic,skill,deploy,destroy}"
# 终端宽 200 列时 `gherkai --help` 的整份输出
_TOP_HELP = (
    f"usage: gherkai [-h] [--version] {_COMMANDS} ...\n"
    "\n"
    "解析 .feature → 分组 scope → 调度两个 AI 引擎 → 汇总运行结果（会产生真实 AWS 费用）。\n"
    "\n"
    "positional arguments:\n"
    f"  {_COMMANDS}\n"
    "    run                 运行一个或多个 .feature\n"
    "    plan                对 .feature 做用例预检：看 scope/job 分组 + 校验配置，不实际运行（零费用）\n"
    "    submit              [后台运行] 提交 .feature 到后台运行、立即返回 run_id（提交完就走）\n"
    "    status              [后台运行] 查一个 run 的进度/结果（--wait 轮询到完成）\n"
    "    explain             看一个 run 的每步证据：问了 AI 什么、AI 看见了什么、为什么这么判（只读；不表判定，退出码只有 0/2）\n"
    "    list-runs           列出一个后端里的 run（全部未结束的，加最近几条已结束的），用来找回 run_id；只读\n"
    "    settle-runs         把执行它的 gherkai 进程已不在（本机后端）、或到了允许运行的时间之后再过 5 分钟仍未结束的 run 记为已结束；"
    "不给 run_id 时处理这个后端里全部未结束的 run，本机后端另清理建立 run 时中断留下的暂存目录（--dry-run 只判断、不改动）\n"
    "    list-engines        列出两个引擎在本机能否使用：可用、不可用（附原因）或未定位到 worker（附处置指引），以及 worker 的拉起命令与"
    "来源；要拉起每个找到的 worker 问一次能力自述\n"
    f"{_DOCTOR_LISTING}\n"
    "    list-deterministic  列出指定引擎支持的确定性 step（供 feature 作者复用；零费用）\n"
    "    skill               装给 AI agent 用的 gherkai agent skill（教它怎么驾驭本工具）\n"
    "    deploy              [部署方] 部署/更新云端后端\n"
    "    destroy             [部署方] 拆掉云端后端（数据类资源保留、不随之删）\n"
    "\n"
    "options:\n"
    "  -h, --help            show this help message and exit\n"
    "  --version             show program's version number and exit\n")


def test_doctor_help_says_it_checks_the_one_side_its_arguments_select(monkeypatch):
    """`gherkai doctor --help` 整份输出：`--backend` 的说明写按参数只查一边、查本机也核 region、两个参数不能相抵。`gherkai --help` 的
    命令清单里 doctor 那一项写同样的意思。终端宽度固定，让说明各占一行。"""
    monkeypatch.setenv("COLUMNS", "200")
    assert cli_exit(["doctor", "--help"]) == Exit(0, _DOCTOR_HELP, "")
    assert cli_exit(["--help"]) == Exit(0, _TOP_HELP, "")
