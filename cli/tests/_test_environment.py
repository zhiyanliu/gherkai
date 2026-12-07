"""各包测试共用的测试环境：每条用例都生效的环境布置，与测试用的生命期锁持有者。

下面几个夹具让用例的结论不随执行测试的那台机器而变：AWS 的凭证、配置文件、端点、实例元数据与 region（全部 `AWS_` 开头的环境变量），
命令行工具、core、runtime 与部署 provider 读的别的环境变量（项目配置文件、隧道令牌、steps 目录、引擎的拉起命令、容器引擎的选择、设备与
Device Farm 的设置……，清单是 `PRODUCTION_SETTINGS`），标准库读的终端尺寸（`LIBRARY_SETTINGS`），人读渲染的颜色与宽度；没有摆 moto 的
请求发不到真实的端点；用例留下的日志状态与生产代码模块级的缓存也不带到下一条用例。同一个命令行入口（`_exits.cli_exit`、
`deploy_aws/tests/_deploy_exits.py` 的 `DeployRig.run`）在各包的测试目录下拿到的环境因此相同。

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
                                   _no_real_aws_credentials, _no_requests_to_real_endpoints,
                                   _no_settings_from_the_environment, _presentation_is_environment_independent)

自动夹具（每条用例都生效）：
- `_no_real_aws_credentials`：去掉全部 `AWS_` 开头的环境变量（profile 名、密钥、容器与 web identity 凭证、端点与按服务的端点覆盖、region、
  重试一类的 SDK 设置），再把 AWS 的配置文件、凭证文件与 BOTO_CONFIG 指向一个空文件，关掉实例元数据，环境变量 AWS_REGION 固定为
  us-east-1（见它的文档串）。有真实凭证的机器上，没有另摆凭证而漏摆 moto 的用例因此取不到凭证，在发请求之前就以「没有凭证」失败。
  带 `integration` 标记、连真实 AWS 的用例不替换。用例自己摆的输入（moto 的假凭证、某个用例要的 region 或端点）晚于它设下、覆盖它：
  同一个 conftest 里另有设凭证的自动夹具时，那个夹具显式依赖它（自动夹具在同一个文件里按名字的先后执行）。
- `_no_requests_to_real_endpoints`：请求到达 botocore 真实的 HTTP 会话时不发出，用例失败，说明点名服务与操作（见
  `real_endpoints_refused`）。摆了假凭证（core 的自动夹具给每条用例都摆上，别的包里摆假凭证的夹具同样）而漏摆 moto 的请求取得到
  凭证，靠这一项拦在发出之前。带 `integration` 标记的用例不装。
- `_no_settings_from_the_environment`：去掉 `PRODUCTION_SETTINGS` 里的环境变量（名字里带 `*` 的一项去掉与它相配的每一个）与
  `LIBRARY_SETTINGS` 里的。用例自己要的照旧自己设。
- `_presentation_is_environment_independent`：人读渲染固定关色、表格不按终端取宽（这个包的测试环境里没有命令行的渲染层时什么也不做）。
- `_logging_state_is_restored`：用例结束之后各 logger（含根）的处理器、级别、`propagate` 与 `disabled` 恢复成用例开始之前的样子，
  用例期间新建的 logger 恢复成缺省；名字与用例期间新导入的模块相同的新建 logger 保留用例结束时的样子，库在导入时给它布置的状态因此
  留着（见 `logging_state_restored`）。
- `_module_caches_are_cleared`：用例开始之前与结束之后清空生产代码模块级的缓存与注册表（清的是哪几个，见 `module_caches_cleared`）；
  模块还没有导入时什么也不做。

在真实账户上执行用例的装置（tools/workers_real_aws/harness.py）照它载入测试模块的方式把这几个夹具复制进自己的模块；真实账户模式下
凭证隔离那一项换成什么也不做的同名夹具，拦下真实端点请求的那一项不复制（见它的文件头）。

`ClosingLockHolder` 是测试用的生命期锁持有者：收下持锁的描述符、用例结束时由夹具关闭（锁随之放开）；生产用的持有者没有放开锁的
方法。各包的 `lock_holder` 夹具构造它。

模块顶层只依赖标准库、pytest 与同一目录下的 `_exits.py`：命令行的渲染层与 botocore 在用到它们的夹具里导入。
"""
from __future__ import annotations

import contextlib
import fnmatch
import logging
import os
import sys
import threading
from pathlib import Path

import pytest

from _exits import _is_test_log_handler, _loggers  # 哪些是测试框架的处理器、有哪些 logger，与各执行入口按同一份认

__all__ = ["AWS_FIXED", "ENVIRONMENT_KEPT", "FIXTURES", "LIBRARY_SETTINGS", "PRODUCTION_SETTINGS", "ClosingLockHolder",
           "RealEndpointRequest", "_empty_aws_file", "_logging_state_is_restored", "_module_caches_are_cleared",
           "_no_real_aws_credentials", "_no_requests_to_real_endpoints", "_no_settings_from_the_environment",
           "_presentation_is_environment_independent", "logging_state_restored", "module_caches_cleared",
           "real_endpoints_refused"]

# 各包 conftest 导入、harness 复制的夹具名
FIXTURES = ("_empty_aws_file", "_logging_state_is_restored", "_module_caches_are_cleared", "_no_real_aws_credentials",
            "_no_requests_to_real_endpoints", "_no_settings_from_the_environment", "_presentation_is_environment_independent")

# `_no_real_aws_credentials` 去掉或设下的环境变量里按名字列出的：它设下的几项，与它去掉的变量里生产代码按名字读的几项。它去掉的是
# 全部 `AWS_` 开头的变量；`test_exits.py` 的护栏按名字逐项核对生产代码读的变量，生产代码新读一个 `AWS_` 开头的变量时它要列在这里
AWS_FIXED = ("AWS_REGION", "AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE", "BOTO_CONFIG", "AWS_EC2_METADATA_DISABLED",
             "AWS_DEFAULT_REGION", "AWS_PROFILE")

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

# 标准库按名字读、改变命令行输出的环境变量，`_no_settings_from_the_environment` 同样在每条用例开始之前去掉：终端的尺寸
# （`shutil.get_terminal_size` 先读它们，argparse 的帮助与 --version 按它折行）
LIBRARY_SETTINGS = ("COLUMNS", "LINES")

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
    去掉全部 `AWS_` 开头的环境变量（profile 名、密钥、容器与 web identity 凭证都在其中），配置文件与凭证文件指向空文件，关掉实例元数据
    端点。端点与按服务的端点覆盖（`AWS_ENDPOINT_URL`、`AWS_ENDPOINT_URL_<服务>`、`AWS_IGNORE_CONFIGURED_ENDPOINT_URLS`）、重试次数一类
    的 SDK 设置同在去掉的变量之中：宿主为本机的服务设了它们时，moto 用例的请求不随之改道。用例没有另摆凭证时，绕开替换的 code 因此在
    发请求之前就以「没有凭证」失败；用例另摆了假凭证的（core 的自动夹具给每条用例都摆上，moto 的用例在自己的夹具里摆上），请求取得到
    凭证，由 `_no_requests_to_real_endpoints` 拦在发出之前。

    要凭证的用例自己设（moto 的用例在它的夹具里盖上假凭证，晚于这里执行、覆盖这里的设置）；带 `integration` 标记、连真实 AWS 的用例
    不替换。

    region 同样不取执行测试那台机器的设置：环境变量 AWS_REGION 固定为 us-east-1，AWS_DEFAULT_REGION 随别的 `AWS_` 变量去掉。查本机的
    doctor 也核 region（必修，ADR 0041 决策四 `aws` 一条），不固定的话它的退出码随机器有没有设 region 而变。要别的 region 或要没有
    region 的用例自己设或去掉。"""
    if request.node.get_closest_marker("integration") is not None:
        return
    for name in [name for name in os.environ if name.startswith("AWS_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(_empty_aws_file))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(_empty_aws_file))
    monkeypatch.setenv("BOTO_CONFIG", str(_empty_aws_file))  # 不设时 SDK 读 ~/.boto，那里的凭证同样取得到
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")


class RealEndpointRequest(AssertionError):
    """一个请求到达了 botocore 真实的 HTTP 会话：请求没有发出（见 `real_endpoints_refused`）。"""


class _Refusals:
    """一段 `real_endpoints_refused` 拦下的请求的说明。"""

    def __init__(self) -> None:
        self.messages: list[str] = []


_REFUSING: list[_Refusals] = []   # 正在拦的各段，按进入的先后；拦下的请求记在最后进入的那一段里
_REFUSING_LOCK = threading.Lock()
# botocore 的两个原函数：第一段开始拦时取下这一次、换上 `_calling` 与 `_refusing`，此后不再从类属性读，替换函数也不卸下
_ORIGINAL_BOTOCORE: dict = {}
_CALLS = threading.local()        # 这个线程里正在经 botocore 发出的 API 调用：[(服务名, 操作名)…]，内层的在后


def _calling(endpoint, operation_model, request_dict):
    """代替 `botocore.endpoint.Endpoint.make_request`：记下这个线程正在发出的是哪个服务的哪个操作，拦下时的说明点名它；随后交给原函数。"""
    calls = _CALLS.__dict__.setdefault("stack", [])
    calls.append((operation_model.service_model.service_name, operation_model.name))
    try:
        return _ORIGINAL_BOTOCORE["make_request"](endpoint, operation_model, request_dict)
    finally:
        calls.pop()


def _refusing(session, request):
    """代替 `botocore.httpsession.URLLib3Session.send`：有正在拦的段时不发出这个请求，记下说明并抛出 `RealEndpointRequest`；没有时原样
    交给原函数。"""
    with _REFUSING_LOCK:
        refusals = _REFUSING[-1] if _REFUSING else None
    if refusals is None:
        return _ORIGINAL_BOTOCORE["send"](session, request)
    calls = getattr(_CALLS, "stack", None)
    sent = f"{request.method} {request.url}"
    if calls:
        service, operation = calls[-1]
        message = (f"{service} 的 {operation} 请求到达了 botocore 真实的 HTTP 会话（{sent}），没有发出：moto 没有接走它（没有摆 "
                   "mock_aws()，或者地址不是 AWS 的端点）。请在 mock_aws() 之内发出它")
    else:
        message = f"一个不是 API 调用的请求到达了 botocore 真实的 HTTP 会话（{sent}），没有发出：测试不向真实的端点发请求"
    with _REFUSING_LOCK:
        refusals.messages.append(message)
    raise RealEndpointRequest(message)


@contextlib.contextmanager
def real_endpoints_refused():
    """with 块里，到达 botocore 真实的 HTTP 会话（`botocore.httpsession.URLLib3Session.send`，经它的请求才会连到网络）的请求一律不发出：
    抛出 `RealEndpointRequest`。API 调用的说明点名服务、操作与地址，要用例在 mock_aws() 之内发出它；不是 API 调用的请求（取凭证的几种
    请求直接交给 HTTP 会话）点名方法与地址。with 块结束时 pytest.fail 让用例失败，被观察的代码把这个异常吞掉也一样，整句是「有请求到达了
    botocore 真实的 HTTP 会话：」接逐条的说明。所有线程里的都算；几段嵌套时，拦下的请求记在最后进入、还没有结束的那一段里。

    摆了 moto 的请求照常：moto 在 botocore 的 before-send 事件上作答，请求不再交给 HTTP 会话（直接用 client、经资源层、经分页器发出的
    请求都经过这一步）；botocore 的 Stubber 与 before-call 事件上作答的替身在更早的一步作答，同样到不了那里。moto 不认的地址（用例自己
    指向别处的端点）照样被拦下。用例自己换掉 HTTP 会话那一层的不在其内。没有装 botocore 时什么也不做。`_no_requests_to_real_endpoints`
    在每条用例上用它。

    拦的办法：第一次进入时把 `Endpoint.make_request` 与 `URLLib3Session.send` 换成记下 API 调用的 `_calling` 与拦下请求的 `_refusing`，
    原函数只在这时取一次；此后两个替换函数一直留着，没有正在拦的段时原样交给原函数。用例经 monkeypatch 换掉其中一层的，撤回时恢复的
    就是替换函数：各段结束与用例的撤回不论谁先谁后，之后的用例看到的都相同。

    例：`with real_endpoints_refused(): boto3.client("sts").get_caller_identity()` 抛出 `RealEndpointRequest("sts 的 GetCallerIdentity
    请求到达了 …")`。"""
    try:
        import botocore.endpoint
        import botocore.httpsession
    except ImportError:
        yield
        return
    refusals = _Refusals()
    with _REFUSING_LOCK:
        if not _ORIGINAL_BOTOCORE:
            _ORIGINAL_BOTOCORE.update(make_request=botocore.endpoint.Endpoint.make_request,
                                      send=botocore.httpsession.URLLib3Session.send)
            botocore.endpoint.Endpoint.make_request = _calling
            botocore.httpsession.URLLib3Session.send = _refusing
        _REFUSING.append(refusals)
    try:
        yield
    finally:
        with _REFUSING_LOCK:
            _REFUSING[:] = [r for r in _REFUSING if r is not refusals]
    if refusals.messages:
        pytest.fail("有请求到达了 botocore 真实的 HTTP 会话：\n" + "\n".join(f"- {m}" for m in refusals.messages))


@pytest.fixture(autouse=True)
def _no_requests_to_real_endpoints(request):
    """**没有摆 moto 的请求发不到真实的端点**：`_no_real_aws_credentials` 让漏摆 moto 的请求取不到凭证，摆了假凭证的用例（core 的自动
    夹具给每条用例都摆上）取得到，请求会带着假凭证发到真实的 AWS 端点。这里在每条用例上拦下到达真实 HTTP 会话的请求、让用例失败（见
    `real_endpoints_refused`）。带 `integration` 标记、连真实 AWS 的用例不装。"""
    if request.node.get_closest_marker("integration") is not None:
        yield
        return
    with real_endpoints_refused():
        yield


@pytest.fixture(autouse=True)
def _no_settings_from_the_environment(monkeypatch):
    """用例不读执行测试的机器上经环境变量给出的设置：去掉 `PRODUCTION_SETTINGS` 里的每一项（带 `*` 的去掉与它相配的每一个）与
    `LIBRARY_SETTINGS` 里的每一项。设了它们的机器上，逐字断言输出的用例结果会随之变化（项目配置文件另给报告目录与前缀，拉起命令指向
    别的 worker，令牌、颜色、设备的设置改变说明与分支，终端的尺寸改变命令行帮助与 --version 的折行）。要它们的用例自己设；当前目录里的
    gherkai.toml 由用例按需切到临时目录来避开。"""
    patterns = [name for name in PRODUCTION_SETTINGS if "*" in name]
    for name in (*PRODUCTION_SETTINGS, *LIBRARY_SETTINGS):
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
