"""各包测试共用的测试环境：每条用例都生效的环境布置，与测试用的生命期锁持有者。

下面几个夹具固定的几项不随执行测试的那台机器上设了什么而变：AWS 的凭证、配置文件、实例元数据与 region，项目配置文件与隧道令牌的
环境变量，人读渲染的颜色与宽度。同一个命令行入口（`_exits.cli_exit`、`deploy_aws/tests/_deploy_exits.py` 的 `DeployRig.run`）在各包的
测试目录下拿到的环境因此相同。固定的只有这几项：命令行读的别的环境变量（如 steps 目录的 `GHERKAI_STEPS_DIR`、引擎的拉起命令
`GHERKAI_WORKER_<引擎>_CMD`、容器引擎的选择 `GHERKAI_CONTAINER_ENGINE`）不在其内，执行测试的 shell 里设了它们时，读到它们的用例的
结论会随之变化。

各包的 `conftest.py`（cli、core、runtime、deploy_aws、engines/novaact）经 `sys.path` 导入这个文件（与 `_exits.py` 的复用方式相同），
把下面的夹具名导入自己的名字空间，pytest 由此在那个目录下登记它们：

    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli" / "tests"))
    from _test_environment import (_empty_aws_file, _no_real_aws_credentials, _no_settings_from_the_environment,  # noqa: F401
                                   _presentation_is_environment_independent)

自动夹具（每条用例都生效）：
- `_no_real_aws_credentials`：去掉凭证类环境变量（profile 名、密钥、容器与 web identity 凭证、端点覆盖），AWS 的配置文件、凭证文件与
  BOTO_CONFIG 指向一个空文件，关掉实例元数据，环境变量 AWS_REGION 固定为 us-east-1、AWS_DEFAULT_REGION 去掉（见它的文档串）。有真实
  凭证的机器上，漏摆 moto 的用例因此在发请求之前就以「没有凭证」失败，不会把请求发到真实账户。带 `integration` 标记、连真实 AWS 的
  用例不替换。用例自己摆的输入（moto 的假凭证、某个用例要的 region）晚于它设下、覆盖它：同一个 conftest 里另有设凭证的自动夹具时，
  那个夹具显式依赖它（自动夹具在同一个文件里按名字的先后执行）。
- `_no_settings_from_the_environment`：去掉项目配置文件（GHERKAI_CONFIG）与隧道令牌（NGROK_AUTHTOKEN）的环境变量。
- `_presentation_is_environment_independent`：人读渲染固定关色、表格不按终端取宽（这个包的测试环境里没有命令行的渲染层时什么也不做）。

在真实账户上执行用例的装置（tools/workers_real_aws/harness.py）照它载入测试模块的方式把这几个夹具复制进自己的模块，真实账户模式下
凭证隔离那一项换成什么也不做的同名夹具（见它的文件头）。

`ClosingLockHolder` 是测试用的生命期锁持有者：收下持锁的描述符、用例结束时由夹具关闭（锁随之放开）；生产用的持有者没有放开锁的
方法。各包的 `lock_holder` 夹具构造它。

模块顶层只依赖标准库与 pytest：命令行的渲染层在用到它的夹具里导入。
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

__all__ = ["FIXTURES", "ClosingLockHolder", "_empty_aws_file", "_no_real_aws_credentials", "_no_settings_from_the_environment",
           "_presentation_is_environment_independent"]

# 各包 conftest 导入、harness 复制的夹具名
FIXTURES = ("_empty_aws_file", "_no_real_aws_credentials", "_no_settings_from_the_environment",
            "_presentation_is_environment_independent")

_AWS_CREDENTIAL_SOURCES = (
    "AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN",
    "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI", "AWS_CONTAINER_CREDENTIALS_FULL_URI", "AWS_CONTAINER_AUTHORIZATION_TOKEN",
    "AWS_WEB_IDENTITY_TOKEN_FILE", "AWS_ROLE_ARN", "AWS_ROLE_SESSION_NAME", "AWS_ENDPOINT_URL", "AWS_CREDENTIAL_FILE")


@pytest.fixture(scope="session")
def _empty_aws_file(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("aws") / "empty"
    path.write_text("", encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def _no_real_aws_credentials(request, monkeypatch, _empty_aws_file):
    """**测试从不带着运行测试那台机器的 AWS 凭证发请求**：用例只替换组合根里建句柄的那一步（如 `compose.build_cloud_stores`），生产 code
    一旦绕开它自己建句柄，凭证链就会取到本机的配置文件、环境变量里的密钥或实例元数据端点，请求发到真实 AWS。这里把这些来源都去掉：
    配置文件与凭证文件指向空文件，去掉 profile 名、密钥、容器与 web identity 凭证的环境变量和端点覆盖，关掉实例元数据端点。绕开替换的
    code 因此在发请求之前就以「没有凭证」失败，不会连到 AWS。

    要凭证的用例自己设（moto 的用例在它的夹具里盖上假凭证，晚于这里执行、覆盖这里的设置）；带 `integration` 标记、连真实 AWS 的用例
    不替换。

    region 同样不取执行测试那台机器的设置：环境变量 AWS_REGION 固定为 us-east-1、AWS_DEFAULT_REGION 去掉。查本机的 doctor 也核 region
    （必修，ADR 0041 决策四 `aws` 一条），不固定的话它的退出码随机器有没有设 region 而变。要别的 region 或要没有 region 的用例自己设或
    去掉。"""
    if request.node.get_closest_marker("integration") is not None:
        return
    for name in _AWS_CREDENTIAL_SOURCES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("AWS_DEFAULT_REGION", raising=False)
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(_empty_aws_file))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(_empty_aws_file))
    monkeypatch.setenv("BOTO_CONFIG", str(_empty_aws_file))  # 不设时 SDK 读 ~/.boto，那里的凭证同样取得到
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")


@pytest.fixture(autouse=True)
def _no_settings_from_the_environment(monkeypatch):
    """用例不读执行测试的机器上经环境变量给出的两项设置：`GHERKAI_CONFIG` 指定的项目配置文件（它会另给报告目录、前缀这些值，逐字断言
    输出的用例结果随之变化），与隧道令牌 `NGROK_AUTHTOKEN`（结果不随机器有没有令牌而变）。要它们的用例自己设；当前目录里的 gherkai.toml
    由用例按需切到临时目录来避开。"""
    monkeypatch.delenv("GHERKAI_CONFIG", raising=False)
    monkeypatch.delenv("NGROK_AUTHTOKEN", raising=False)


@pytest.fixture(autouse=True)
def _presentation_is_environment_independent(monkeypatch):
    """人读渲染（ADR 0047）不随运行测试的终端变化：固定关色、表格不按终端取宽——否则 `pytest -s` 在真实终端里会因 ANSI 与折行假红。
    这个包的测试环境里没有命令行的渲染层（`gherkai_runtime.textui`）时什么也不做。"""
    try:
        from gherkai_runtime import textui
    except ImportError:
        return
    monkeypatch.setattr(textui, "use_color", lambda: False)
    monkeypatch.setattr(textui, "output_width", lambda: textui.NO_WRAP_WIDTH)


class ClosingLockHolder:
    """测试用的持有者：记下收到的描述符，用例结束时由夹具关闭（锁随之放开）。生产用的持有者没有放开锁的方法。"""

    def __init__(self) -> None:
        self.fds: list[int] = []

    def hold(self, fd: int) -> None:
        self.fds.append(fd)

    def close_all(self) -> None:
        while self.fds:
            try:
                os.close(self.fds.pop())
            except OSError:
                pass
