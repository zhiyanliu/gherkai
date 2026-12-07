"""各包测试共用的测试环境：每条用例都生效的环境布置，与测试用的生命期锁持有者。

下面几个夹具让用例的结论不随执行测试的那台机器而变：AWS 的凭证、配置文件、实例元数据与 region，命令行工具、core、runtime 与部署
provider 读的别的环境变量（项目配置文件、隧道令牌、steps 目录、引擎的拉起命令、容器引擎的选择、设备与 Device Farm 的设置……，清单是
`PRODUCTION_SETTINGS`），人读渲染的颜色与宽度；用例留下的日志状态与生产代码模块级的缓存也不带到下一条用例。同一个命令行入口
（`_exits.cli_exit`、`deploy_aws/tests/_deploy_exits.py` 的 `DeployRig.run`）在各包的测试目录下拿到的环境因此相同。

`PRODUCTION_SETTINGS` 与这四个包读的环境变量逐项对得上：`test_exits.py` 按语法树扫它们（部署 provider 的 Lambda 除外：它的环境由部署
给出）读环境变量的位置，扫出的每个名字都要么在这里去掉或固定、要么在 `ENVIRONMENT_KEPT` 里写明不去掉的理由，这里去掉的每一项也都是
它们读的。扫描按名字认 `os.environ` 与 `os.getenv` 上的读取；把 `os.environ` 当参数交给别的函数、在那里按名字读的，名字扫不出，靠
`test_exits.py` 的 `_ENV_READ_INDIRECTLY` 在交出的那一处写下：那个函数新读一个变量时护栏照不出，登记要跟着改。不在保证之内的：Nova Act
worker（engines/novaact）自己读的环境变量不在扫描面上，也不由这里去掉，其中几个在模块导入时就读了；宿主设了它们时 worker 的用例结论
可能随之而变。

各包的 `conftest.py`（cli、core、runtime、deploy_aws、engines/novaact）经 `sys.path` 导入这个文件（与 `_exits.py` 的复用方式相同），
把下面的夹具名（`FIXTURES`）导入自己的名字空间，pytest 由此在那个目录下登记它们：

    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli" / "tests"))
    from _test_environment import (_empty_aws_file, _logging_state_is_restored, _module_caches_are_cleared,  # noqa: F401
                                   _no_real_aws_credentials, _no_settings_from_the_environment,
                                   _presentation_is_environment_independent)

自动夹具（每条用例都生效）：
- `_no_real_aws_credentials`：去掉凭证类环境变量（profile 名、密钥、容器与 web identity 凭证、端点覆盖），AWS 的配置文件、凭证文件与
  BOTO_CONFIG 指向一个空文件，关掉实例元数据，环境变量 AWS_REGION 固定为 us-east-1、AWS_DEFAULT_REGION 去掉（见它的文档串）。有真实
  凭证的机器上，漏摆 moto 的用例因此在发请求之前就以「没有凭证」失败，不会把请求发到真实账户。带 `integration` 标记、连真实 AWS 的
  用例不替换。用例自己摆的输入（moto 的假凭证、某个用例要的 region）晚于它设下、覆盖它：同一个 conftest 里另有设凭证的自动夹具时，
  那个夹具显式依赖它（自动夹具在同一个文件里按名字的先后执行）。
- `_no_settings_from_the_environment`：去掉 `PRODUCTION_SETTINGS` 里的环境变量（名字里带 `*` 的一项去掉与它相配的每一个）。用例自己要的
  照旧自己设。
- `_presentation_is_environment_independent`：人读渲染固定关色、表格不按终端取宽（这个包的测试环境里没有命令行的渲染层时什么也不做）。
- `_logging_state_is_restored`：用例结束之后各 logger（含根）的处理器、级别、`propagate` 与 `disabled` 恢复成用例开始之前的样子，
  用例期间新建的 logger 恢复成缺省；名字与用例期间新导入的模块相同的新建 logger 保留用例结束时的样子，库在导入时给它布置的状态因此
  留着（见 `logging_state_restored`）。
- `_module_caches_are_cleared`：用例开始之前与结束之后清空生产代码模块级的缓存与注册表（清的是哪几个，见 `module_caches_cleared`）；
  模块还没有导入时什么也不做。

在真实账户上执行用例的装置（tools/workers_real_aws/harness.py）照它载入测试模块的方式把这几个夹具复制进自己的模块，真实账户模式下
凭证隔离那一项换成什么也不做的同名夹具（见它的文件头）。

`ClosingLockHolder` 是测试用的生命期锁持有者：收下持锁的描述符、用例结束时由夹具关闭（锁随之放开）；生产用的持有者没有放开锁的
方法。各包的 `lock_holder` 夹具构造它。

模块顶层只依赖标准库、pytest 与同一目录下的 `_exits.py`：命令行的渲染层在用到它的夹具里导入。
"""
from __future__ import annotations

import contextlib
import fnmatch
import logging
import os
import sys
from pathlib import Path

import pytest

from _exits import _is_test_log_handler, _loggers  # 哪些是测试框架的处理器、有哪些 logger，与各执行入口按同一份认

__all__ = ["AWS_FIXED", "ENVIRONMENT_KEPT", "FIXTURES", "PRODUCTION_SETTINGS", "ClosingLockHolder", "_empty_aws_file",
           "_logging_state_is_restored", "_module_caches_are_cleared", "_no_real_aws_credentials",
           "_no_settings_from_the_environment", "_presentation_is_environment_independent", "logging_state_restored",
           "module_caches_cleared"]

# 各包 conftest 导入、harness 复制的夹具名
FIXTURES = ("_empty_aws_file", "_logging_state_is_restored", "_module_caches_are_cleared", "_no_real_aws_credentials",
            "_no_settings_from_the_environment", "_presentation_is_environment_independent")

_AWS_CREDENTIAL_SOURCES = (
    "AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN",
    "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI", "AWS_CONTAINER_CREDENTIALS_FULL_URI", "AWS_CONTAINER_AUTHORIZATION_TOKEN",
    "AWS_WEB_IDENTITY_TOKEN_FILE", "AWS_ROLE_ARN", "AWS_ROLE_SESSION_NAME", "AWS_ENDPOINT_URL", "AWS_CREDENTIAL_FILE")
# `_no_real_aws_credentials` 去掉或设下的全部环境变量
AWS_FIXED = (*_AWS_CREDENTIAL_SOURCES, "AWS_DEFAULT_REGION", "AWS_REGION", "AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE", "BOTO_CONFIG",
             "AWS_EC2_METADATA_DISABLED")

# 生产代码读的、`_no_settings_from_the_environment` 在每条用例开始之前去掉的环境变量（AWS 的凭证与 region 归 `_no_real_aws_credentials`）。
# 带 `*` 的一项是名字的模式，去掉与它相配的每一个
PRODUCTION_SETTINGS = (
    "GHERKAI_CONFIG",                     # 项目配置文件
    "NGROK_AUTHTOKEN",                    # 隧道令牌
    "GHERKAI_STEPS_DIR",                  # steps 目录
    "GHERKAI_WORKER_*_CMD", "GHERKAI_WORKER_*_CWD",   # 引擎的拉起命令与工作目录
    "NOVA_ACT_TIMEOUT_S",                 # Nova Act 一次 act 的超时
    "GHERKAI_ANDROID_DEVICE_ARN", "GHERKAI_IOS_DEVICE_ARN", "GHERKAI_DEVICE_FARM_PROJECT_ARN", "GHERKAI_APP_BUCKET",   # 设备与 Device Farm
    "AWS_RESOURCE_PREFIX",                # 云端后端的资源名前缀
    "GHERKAI_CONTAINER_ENGINE",           # 部署用的容器引擎
    "GHERKAI_LAMBDA_ASSET_DIR",           # 合成 stack 时 Lambda 代码包的目录
    "CDK_DEFAULT_ACCOUNT", "CDK_DEFAULT_REGION",      # cdk 交给 stack 应用的账号与 region
    "XDG_CACHE_HOME",                     # 部署的 CDK 环境查询缓存的位置
    "NO_COLOR", "FORCE_COLOR", "TERM",    # 颜色的判定：worker 日志转发直接按它们判定，不经人读渲染的替身
)

# 生产代码读、却有理由不去掉的环境变量：{名字: 理由}。现在没有：扫出的每一个都在 `PRODUCTION_SETTINGS` 或 `AWS_FIXED` 里
ENVIRONMENT_KEPT: dict[str, str] = {}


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
    """用例不读执行测试的机器上经环境变量给出的设置：去掉 `PRODUCTION_SETTINGS` 里的每一项（带 `*` 的去掉与它相配的每一个）。设了它们的
    机器上，逐字断言输出的用例结果会随之变化（项目配置文件另给报告目录与前缀，拉起命令指向别的 worker，令牌、颜色、设备的设置改变说明与
    分支）。要它们的用例自己设；当前目录里的 gherkai.toml 由用例按需切到临时目录来避开。"""
    patterns = [name for name in PRODUCTION_SETTINGS if "*" in name]
    for name in PRODUCTION_SETTINGS:
        if "*" not in name:
            monkeypatch.delenv(name, raising=False)
    for name in [key for key in os.environ if any(fnmatch.fnmatchcase(key, pattern) for pattern in patterns)]:
        monkeypatch.delenv(name)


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


@contextlib.contextmanager
def logging_state_restored():
    """with 块结束时，各 logger（含根）的处理器、级别、`propagate` 与 `disabled` 恢复成进入时的样子；块里新建的 logger 恢复成缺省（没有
    处理器、级别不设、向上传播、不禁用），只有一种例外：名字与块里新导入的某个模块（块结束时的 `sys.modules` 比进入时多出的）相同的
    logger 保留块结束时的样子。测试框架自己挂的处理器不在其内：进入时不记，结束时留着，由测试框架照常摘下。
    `_logging_state_is_restored` 在每条用例上用它：命令在一条用例里给某个 logger 加的处理器（可能绑着这次执行已经关掉的流）、改的级别
    与 `propagate` 不带到之后的用例。

    例外的理由：库在导入时给自己的 logger 布置的状态（botocore、boto3、urllib3 一类给自己的 logger 挂 `NullHandler`）在真实进程里一直
    留着，而模块只导入一次。第一次导入落在某条用例里时（只执行个别测试文件时会这样），把那个 logger 恢复成缺省就去掉了这份布置，之后
    的用例里它的 WARNING 会经 `logging.lastResort` 写到标准错误，真实进程里不会。代价：用例在导入之后对这样的 logger 做的改动同样留到
    之后的用例；模块导入之前就已经建过的同名 logger 不在例外之内，照常恢复成进入时的样子。

    例：`with logging_state_restored(): logging.getLogger("x").addHandler(h)`，块之后 x 上没有 h。
    """
    recorded = {logger: ([h for h in logger.handlers if not _is_test_log_handler(h)], logger.level, logger.propagate, logger.disabled)
                for logger in _loggers()}
    modules_before = set(sys.modules)
    try:
        yield
    finally:
        imported = set(sys.modules) - modules_before
        for logger in _loggers():
            if logger not in recorded and logger.name in imported:
                continue
            handlers, level, propagate, disabled = recorded.get(logger, ([], logging.NOTSET, True, False))
            logger.handlers = [*handlers, *(h for h in logger.handlers if _is_test_log_handler(h))]
            logger.setLevel(level)
            logger.propagate, logger.disabled = propagate, disabled


@pytest.fixture(autouse=True)
def _logging_state_is_restored():
    with logging_state_restored():
        yield


def _clear_module_caches() -> None:
    compose = sys.modules.get("gherkai_runtime.compose")
    if compose is not None:
        compose._CAPABILITIES_CACHE.clear()
        compose._nova_act_timeout_cached = None
    engine = sys.modules.get("gherkai_core.adapters.subprocess_engine")
    if engine is not None:
        engine._reset_scope_colors()


@contextlib.contextmanager
def module_caches_cleared():
    """进入时与 with 块结束时清空生产代码模块级的、随用例的输入而变的缓存与注册表：`compose._CAPABILITIES_CACHE`（worker 的能力自述，
    按引擎与 steps 目录缓存在进程里）、`compose._nova_act_timeout_cached`（第一次取到的 NOVA_ACT_TIMEOUT_S），与
    `subprocess_engine._scope_colors`（各 scope 按出现先后分到的日志前缀色）。不清的话，上一条用例里取到的值（或真实 worker 的值）会被
    下一条用例当作这次执行取到的。只清已经导入的模块里的，不为清它而导入。`_module_caches_are_cleared` 在每条用例上用它。"""
    _clear_module_caches()
    try:
        yield
    finally:
        _clear_module_caches()


@pytest.fixture(autouse=True)
def _module_caches_are_cleared():
    with module_caches_cleared():
        yield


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
