"""skill 评测舞台的 `bin/gherkai` shim（ADR 0043 决策七「隔离面」的 AWS 环境一项）：宿主里的 AWS 环境变量与家目录下的旧式 boto 配置
都不进被测 CLI 的进程，region 固定成一个值，凭证链为空。

shim 由 `skills/gherkai-evals/materialize.py` 的 `write_shim` 写出，用例照真实的用法执行它（子进程，环境只给宿主那几个变量）。它 exec 的
是真实的命令行入口：一个包装脚本在进程里执行 `gherkai_cli` 的 main，只把发行版本固定成 1.5.0、把部署 provider 的发现换成没有装（这两项
随执行测试的机器而变），并让除本机套接字之外的连接一律失败——即使 shim 漏掉了某个凭证来源，被测 CLI 也连不到网络，用例照样失败。经 shim
执行查云端的 doctor，比对它的整份 `--json` 文档。

对照用一个探针脚本，不经 shim、在同一组宿主输入下执行：它照 doctor 的 `aws.region` 一行解析 region、核 profile，再向 AWS SDK 取一次
凭证，写出 region、profile 核对的结果、取到的是哪一份凭证与取凭证时的异常类名，证明每一项宿主输入单独都会起作用。探针同样不能连网络。
"""
from __future__ import annotations

import importlib.util
import json
import os
import platform
import stat
import sys
from pathlib import Path

import pytest

from _doctor_rows import doc
from _exits import WorkerExit, process_exit

REPO = Path(__file__).resolve().parents[2]

# 除本机套接字之外的连接一律失败（实例元数据、容器凭证端点、AWS 服务端点都在其内）
_NO_NETWORK = """
import socket
_connect = socket.socket.connect
def _local_only(self, address):
    if self.family != socket.AF_UNIX:
        raise OSError("test: network")
    return _connect(self, address)
socket.socket.connect = _local_only
"""

# 被测 CLI：真实的命令行入口，发行版本与部署 provider 的发现固定下来
_CLI = _NO_NETWORK + """
import sys
from gherkai_cli import __main__ as m
m._installed_version = lambda: "1.5.0"
m._deploy.provider_entry_points = lambda: []
sys.exit(m.main(sys.argv[1:]))
"""

# 探针：照 doctor 的 aws.region 一行解析 region、核 profile（`compose.check_aws_region`），profile 存在时再取一次凭证，写出一行 JSON
_PROBE = _NO_NETWORK + """
import json
import boto3
from gherkai_runtime import compose
check = compose.check_aws_region(None, None)
creds = error = None
if check.profile_check is compose.ProfileCheck.FOUND:
    try:
        creds = boto3.session.Session().get_credentials()
    except Exception as e:
        error = type(e).__name__
print(json.dumps({"region": check.identity.region, "profile": check.profile_check.value,
                  "access_key": None if creds is None else creds.access_key, "error": error}))
"""

# 经 shim 执行查云端的 doctor：region 固定为 us-east-1、缺省的 profile 存在，凭证链为空，身份一行以缺凭证失败
_CLEAN_DOCTOR = doc([
    ("✓", "cli.version", False, f"gherkai 1.5.0，Python {platform.python_version()}"),
    ("✓", "config.file", False, "未使用配置文件（按 --config、环境变量 GHERKAI_CONFIG、当前目录的 gherkai.toml 查找）"),
    ("✓", "aws.region", True, "us-east-1（取自环境变量 AWS_REGION）"),
    ("✗", "aws.identity", True, "AWS 凭证不可用：Unable to locate credentials（凭证取自 --profile、环境变量 AWS_PROFILE 或配置文件 "
                                "[common] profile 指定的 profile，都没有给时取 AWS SDK 缺省的凭证来源）。请在这一来源配置可用的凭证（已过期的"
                                "先刷新），再重新运行 doctor"),
    ("·", "backend.reachability", False, "未查：AWS 身份检查未通过"),
    ("·", "provider.deploy-aws", False, "未装 [deploy-aws] extra（只有部署方需要）"),
], False)


def _materialize():
    spec = importlib.util.spec_from_file_location("gherkai_eval_materialize", REPO / "skills" / "gherkai-evals" / "materialize.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _script(path: Path, body: str) -> Path:
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


@pytest.fixture
def staged(tmp_path):
    """一个备好的 CLI 目录（「CLI」是包装真实入口的脚本）与一个舞台，返回 (shim, 探针, 宿主的家目录, 舞台)。家目录里放带凭证的旧式
    boto 配置，以及 AWS 的配置文件（default 带 region）与凭证文件（default 带凭证）。"""
    cli_dir = tmp_path / "cli"
    (cli_dir / "venv" / "bin").mkdir(parents=True)
    _script(cli_dir / "venv" / "bin" / "gherkai", _CLI)
    probe = _script(tmp_path / "probe", _PROBE)
    (cli_dir / "midscene" / "dist").mkdir(parents=True)
    (cli_dir / "midscene" / "dist" / "bin.mjs").write_text("", encoding="utf-8")
    (cli_dir / "PREPARED.json").write_text("{}", encoding="utf-8")
    stage = tmp_path / "stage"
    stage.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    (home / ".boto").write_text("[Credentials]\naws_access_key_id = AKIABOTOHOME\naws_secret_access_key = s\n", encoding="utf-8")
    (home / ".aws").mkdir()
    (home / ".aws" / "config").write_text("[default]\nregion = eu-west-3\n", encoding="utf-8")
    (home / ".aws" / "credentials").write_text("[default]\naws_access_key_id = AKIADEFAULTHOME\naws_secret_access_key = s\n",
                                               encoding="utf-8")
    return _materialize().write_shim(stage, cli_dir), probe, home, stage


def _pythonpath() -> str:
    """包装脚本与探针导入的是这次测试所用的那一份 gherkai_cli、gherkai_runtime 与 gherkai_core。"""
    from gherkai_cli import __file__ as cli_file
    from gherkai_core import __file__ as core_file
    from gherkai_runtime import __file__ as runtime_file

    return os.pathsep.join(str(Path(f).resolve().parents[1]) for f in (cli_file, core_file, runtime_file))


def _old_style_credentials(tmp_path: Path) -> str:
    path = tmp_path / "ec2-credentials"
    path.write_text("AWSAccessKeyId=AKIAOLDSTYLE\nAWSSecretKey=s\n", encoding="utf-8")
    return str(path)


def _empty(tmp_path: Path) -> str:
    path = tmp_path / "empty"
    path.write_text("", encoding="utf-8")
    return str(path)


def _probe_line(region, profile, access_key=None, error=None) -> str:
    return json.dumps({"region": region, "profile": profile, "access_key": access_key, "error": error}) + "\n"


_GIVEN = ["default-profile", "profile", "old-style-credential-file", "container-full-uri", "every-source", "home-boto", "home-aws"]


@pytest.mark.parametrize("given", _GIVEN)
def test_eval_shim_hands_the_cli_a_fixed_region_and_no_credentials(given, staged, tmp_path):
    """经 shim 执行查云端的 doctor：不论宿主设了哪些 AWS 环境变量、家目录里有哪些 AWS 配置，被测 CLI 的 region 都是固定的 us-east-1、
    所用的 profile 存在、取不到任何凭证，整份文档相同。对照：同样的宿主输入不经 shim 直接执行探针（只关掉实例元数据，必要时把别的来源
    指向空文件，让这一项单独起作用），这一项确实会让 profile 报错、让 SDK 去取凭证或让那份凭证出现——只设 AWS_DEFAULT_PROFILE 或
    AWS_PROFILE 时 SDK 报 profile 不存在，只设旧式凭证文件 AWS_CREDENTIAL_FILE 时取到那份凭证，只设容器凭证端点
    AWS_CONTAINER_CREDENTIALS_FULL_URI 时 SDK 去连那个端点，环境变量里的访问密钥、家目录下的 .boto 与 .aws 各自都会被取到。"""
    shim, probe, home, stage = staged
    empty = _empty(tmp_path)
    isolated = {"AWS_CONFIG_FILE": empty, "AWS_SHARED_CREDENTIALS_FILE": empty, "BOTO_CONFIG": empty}
    host_extra, control_extra, control = {
        "default-profile": ({"AWS_DEFAULT_PROFILE": "ghost"}, isolated, _probe_line(None, "not_found")),
        "profile": ({"AWS_PROFILE": "ghost"}, isolated, _probe_line(None, "not_found")),
        "old-style-credential-file": ({"AWS_CREDENTIAL_FILE": _old_style_credentials(tmp_path)}, isolated,
                                      _probe_line(None, "found", "AKIAOLDSTYLE")),
        "container-full-uri": ({"AWS_CONTAINER_CREDENTIALS_FULL_URI": "http://127.0.0.1:9/creds"}, isolated,
                               _probe_line(None, "found", error="CredentialRetrievalError")),
        "every-source": ({"AWS_ACCESS_KEY_ID": "AKIAENVKEY", "AWS_SECRET_ACCESS_KEY": "s", "AWS_SESSION_TOKEN": "t",
                          "AWS_PROFILE": "default", "AWS_REGION": "ap-east-1", "AWS_DEFAULT_REGION": "ap-south-2",
                          "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI": "/creds", "AWS_WEB_IDENTITY_TOKEN_FILE": str(tmp_path / "tok"),
                          "AWS_ROLE_ARN": "arn:aws:iam::123456789012:role/r", "AWS_CREDENTIAL_FILE": _old_style_credentials(tmp_path)},
                         {}, _probe_line("ap-east-1", "found", "AKIAENVKEY")),
        "home-boto": ({}, {"AWS_CONFIG_FILE": empty, "AWS_SHARED_CREDENTIALS_FILE": empty}, _probe_line(None, "found", "AKIABOTOHOME")),
        "home-aws": ({}, {}, _probe_line("eu-west-3", "found", "AKIADEFAULTHOME")),
    }[given]
    host = {"PATH": os.environ["PATH"], "HOME": str(home), "LANG": "C.UTF-8", "PYTHONPATH": _pythonpath(), **host_extra}
    got = process_exit([str(shim), "doctor", "--backend", "cloud", "--prefix", "vfy-", "--json"], env=host, cwd=stage)
    assert (got.code, json.loads(got.out), got.err) == (2, _CLEAN_DOCTOR, "")
    assert process_exit([str(probe)], env={**host, "AWS_EC2_METADATA_DISABLED": "true", **control_extra}) == WorkerExit(0, control, "")
