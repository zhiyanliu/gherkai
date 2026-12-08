"""各包测试共用的测试环境：每条用例都生效的环境布置，整份比对失败时的说明，与测试用的生命期锁持有者。

下面几个夹具让用例的结论不随执行测试的那台机器而变，也不随测试进程是怎样被启动的而变：AWS 的凭证、配置文件、端点、实例元数据与
region（全部 `AWS_` 开头的环境变量）；命令行工具、core、runtime、部署 provider 与 Nova Act worker 读的别的环境变量（项目配置文件、
隧道令牌、steps 目录、引擎的拉起命令、容器引擎的选择、设备与 Device Farm 的设置、worker 的事件通道与产物落点……，清单是
`PRODUCTION_SETTINGS`）与部署的 CDK 环境查询缓存的位置（`CACHE_FIXED`，每条用例各有自己的一处）；标准库在执行时读、改变输出的环境
变量（终端尺寸、解释器输出的颜色、asyncio 的调试，`LIBRARY_SETTINGS`），解释器启动时读、改变子进程写出的内容或结束方式的环境变量
（`INTERPRETER_SETTINGS`），与选定 locale 的环境变量（`LOCALE_SETTINGS`，继承测试进程环境的子进程因此在缺省 locale 下执行）；人读
渲染的颜色与宽度；SIGINT 的处置。没有摆 moto 的请求发不到真实的端点；用例留下的日志状态、生产代码模块级的缓存与状态（含 Nova Act
worker 的停止状态）与 boto3 的缺省会话也不带到下一条用例。同一个命令行入口（`_exits.cli_exit`、`deploy_aws/tests/_deploy_exits.py` 的
`DeployRig.run`）在各包的测试目录下拿到的环境因此相同。

`PRODUCTION_SETTINGS` 与这五个包读的环境变量逐项对得上：`test_exits.py` 按语法树扫它们（部署 provider 的 Lambda 除外：它的环境由部署
给出）读环境变量的位置，扫出的每个名字都要么在这里去掉或固定（`PRODUCTION_SETTINGS`、`AWS_FIXED`、`CACHE_FIXED`、`LIBRARY_SETTINGS`、
`INTERPRETER_SETTINGS`、`LOCALE_SETTINGS`；名字里带 `*` 的一项是模式，与它相配的名字都算，`AWS_FIXED` 里的 `AWS_*` 即全部 `AWS_`
开头的变量）、要么在 `ENVIRONMENT_KEPT` 里写明不去掉的理由，`PRODUCTION_SETTINGS` 与 `ENVIRONMENT_KEPT` 的每一项也都是它们读的。扫描
按名字认 `os.environ` 与 `os.getenv` 上的读取；把 `os.environ` 当参数交给别的函数、在那里按名字读的，名字扫不出，靠 `test_exits.py`
的 `_ENV_READ_INDIRECTLY` 在交出的那一处写下：那个函数新读一个变量时护栏照不出，登记要跟着改。

不在保证之内的：
- 解释器启动时读的设置（`INTERPRETER_SETTINGS`，如 PYTHONWARNINGS、PYTHONDEVMODE、PYTHONIOENCODING）与 locale（`LOCALE_SETTINGS`）
  在测试进程启动时就已生效：每条用例开始之前去掉环境变量，改变不了测试进程自己的警告过滤、开发模式、标准流的编码和缓冲与 locale，
  执行测试的 shell 里设了它们时，在测试进程里执行的用例结论可能随之而变（`_exits` 的各执行入口在执行期间把警告过滤复原成真实进程的
  缺省，这一项不受影响）。去掉之后，测试进程起的、继承它的环境的子进程（生产代码起的 worker 与后台进程，用例把 `os.environ` 交给的
  子进程）不再带上它们，在缺省 locale 下执行；经 `_exits.worker_env` 起的子进程本来就只带那里列出的几项，其中没有 locale 的变量。
- Nova Act worker 在模块导入时读的环境变量（region、模型、单个 act 的上限、grace 余量、会话 Stop 的预算）在导入时就定成模块常量。
  engines/novaact 的 `conftest.py` 在去掉宿主设置的环境里导入 worker 模块（`host_settings_removed`），收集到的常量因此是缺省值；只
  执行别的测试目录、在那里第一次导入 worker 模块时不经这一步。
- `==` 的一边是元组一类容器、比较对象放在其中时（`(got.code, json_doc(got.out)) == (…)`），失败说明是 pytest 自己的；把整个元组包成
  `typed(…)` 再比即用这里的说明。

各包的 `conftest.py`（cli、core、runtime、deploy_aws、engines/novaact）经 `sys.path` 导入这个文件（与 `_exits.py` 的复用方式相同），
把下面的夹具名（`FIXTURES`）与钩子（`HOOKS`）导入自己的名字空间，pytest 由此在那个目录下登记它们：

    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli" / "tests"))
    from _test_environment import (_empty_aws_file, _interrupt_is_the_interpreter_default,  # noqa: F401
                                   _logging_state_is_restored, _module_caches_are_cleared, _no_real_aws_credentials,
                                   _no_requests_to_real_endpoints, _no_settings_from_the_environment,
                                   _presentation_is_environment_independent, pytest_assertrepr_compare)

自动夹具（每条用例都生效）：
- `_interrupt_is_the_interpreter_default`：用例开始之前 SIGINT 的处置是解释器的缺省，用例结束之后复原（见它的文档串）。
- `_no_real_aws_credentials`：去掉全部 `AWS_` 开头的环境变量（profile 名、密钥、容器与 web identity 凭证、端点与按服务的端点覆盖、region、
  重试一类的 SDK 设置），再把 AWS 的配置文件、凭证文件与 BOTO_CONFIG 指向一个空文件，关掉实例元数据，环境变量 AWS_REGION 固定为
  us-east-1（见它的文档串）。有真实凭证的机器上，没有另摆凭证而漏摆 moto 的用例因此取不到凭证，在发请求之前就以「没有凭证」失败。
  带 `integration` 标记、连真实 AWS 的用例不替换。用例自己摆的输入（moto 的假凭证、某个用例要的 region 或端点）晚于它设下、覆盖它：
  同一个 conftest 里另有设凭证的自动夹具时，那个夹具显式依赖它（自动夹具在同一个文件里按名字的先后执行）。
- `_no_requests_to_real_endpoints`：请求到达 botocore 真实的 HTTP 会话时不发出，用例失败，说明点名服务与操作（见
  `real_endpoints_refused`）。摆了假凭证（core 的自动夹具给每条用例都摆上，别的包里摆假凭证的夹具同样）而漏摆 moto 的请求取得到
  凭证，靠这一项拦在发出之前。带 `integration` 标记的用例不装。
- `_no_settings_from_the_environment`：去掉 `PRODUCTION_SETTINGS`、`LIBRARY_SETTINGS`、`INTERPRETER_SETTINGS` 与 `LOCALE_SETTINGS`
  里的环境变量（名字里带 `*` 的一项去掉与它相配的每一个），XDG_CACHE_HOME（`CACHE_FIXED`）设成这条用例自己的、开始时不存在的目录。
  用例自己要的照旧自己设。
- `_presentation_is_environment_independent`：人读渲染固定关色、表格不按终端取宽（这个包的测试环境里没有命令行的渲染层时什么也不做）。
- `_logging_state_is_restored`：用例结束之后各 logger（含根）的处理器、级别、`propagate` 与 `disabled` 恢复成用例开始之前的样子，
  用例期间新建的 logger 恢复成缺省；名字与用例期间新导入的模块相同的新建 logger 保留用例结束时的样子，库在导入时给它布置的状态因此
  留着（见 `logging_state_restored`）。
- `_module_caches_are_cleared`：用例开始之前与结束之后清空生产代码模块级的缓存、注册表与 Nova Act worker 的停止状态，置空 boto3 的
  缺省会话（清的是哪几项，见 `module_caches_cleared`）；模块还没有导入时什么也不做。

钩子 `pytest_assertrepr_compare`：`==` 的一边是 `typed(…)`、`json_doc(…)`、`json_lines(…)` 给出的比较对象时，失败说明先指出按同一套
规则走到的第一处不同（路径与两边在那里的值），再照旧给出两边的整份（见 `first_difference_explained`）。

在真实账户上执行用例的装置（tools/workers_real_aws/harness.py）照它载入测试模块的方式把这几个夹具（`FIXTURES`）复制进自己的模块；
真实账户模式下凭证隔离那一项换成什么也不做的同名夹具，拦下真实端点请求的那一项不复制（见它的文件头）。钩子不在复制之列：在那里
整份比对失败时，说明是 pytest 自己的。

`ClosingLockHolder` 是测试用的生命期锁持有者：收下持锁的描述符、用例结束时由夹具关闭（锁随之放开）；生产用的持有者没有放开锁的
方法。各包的 `lock_holder` 夹具构造它。

模块顶层只依赖标准库、pytest 与同一目录下的 `_exits.py`：命令行的渲染层、botocore、boto3 与 Nova Act worker 在用到它们的地方导入。
"""
from __future__ import annotations

import contextlib
import dataclasses
import fnmatch
import itertools
import logging
import os
import pprint
import signal
import sys
import threading
from pathlib import Path
from typing import Any, NamedTuple

import pytest

# 哪些是测试框架的处理器、有哪些 logger，与各执行入口按同一份认；比较对象的几种类型与折行的格的折法，失败说明按它们的比法走
from _exits import FoldedCell, _is_test_log_handler, _JsonLines, _JsonValue, _loggers, _Matching, _refold, _Typed, _unwrapped

__all__ = ["AWS_FIXED", "CACHE_FIXED", "ENVIRONMENT_KEPT", "FIXTURES", "HOOKS", "INTERPRETER_SETTINGS", "LIBRARY_SETTINGS",
           "LOCALE_SETTINGS", "PRODUCTION_SETTINGS", "ClosingLockHolder", "RealEndpointRequest", "_empty_aws_file",
           "_interrupt_is_the_interpreter_default", "_logging_state_is_restored", "_module_caches_are_cleared", "_no_real_aws_credentials",
           "_no_requests_to_real_endpoints", "_no_settings_from_the_environment", "_presentation_is_environment_independent",
           "first_difference_explained", "host_settings_removed", "logging_state_restored", "module_caches_cleared",
           "pytest_assertrepr_compare", "real_endpoints_refused"]

# 各包 conftest 导入、harness 复制的夹具名
FIXTURES = ("_empty_aws_file", "_interrupt_is_the_interpreter_default", "_logging_state_is_restored", "_module_caches_are_cleared",
            "_no_real_aws_credentials", "_no_requests_to_real_endpoints", "_no_settings_from_the_environment",
            "_presentation_is_environment_independent")
# 各包 conftest 导入的钩子名
HOOKS = ("pytest_assertrepr_compare",)

# `_no_real_aws_credentials` 去掉或设下的环境变量：它去掉的全部 `AWS_` 开头的变量（模式），与它设下的几项
AWS_FIXED = ("AWS_*", "AWS_REGION", "AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE", "BOTO_CONFIG", "AWS_EC2_METADATA_DISABLED")

# 生产代码读的、`_no_settings_from_the_environment` 在每条用例开始之前去掉的环境变量（AWS 的凭证与 region 归 `_no_real_aws_credentials`，
# CDK 环境查询缓存的位置见 `CACHE_FIXED`）。带 `*` 的一项是名字的模式，去掉与它相配的每一个
PRODUCTION_SETTINGS = (
    "GHERKAI_CONFIG",                     # 项目配置文件
    "NGROK_AUTHTOKEN",                    # 隧道令牌
    "GHERKAI_STEPS_DIR",                  # steps 目录（组合根解析，worker 照它加载使用方的 step）
    "GHERKAI_WORKER_*_CMD", "GHERKAI_WORKER_*_CWD",   # 引擎的拉起命令与工作目录
    "NOVA_ACT_TIMEOUT_S",                 # Nova Act 一次 act 的超时
    "GHERKAI_ANDROID_DEVICE_ARN", "GHERKAI_IOS_DEVICE_ARN", "GHERKAI_DEVICE_FARM_PROJECT_ARN", "GHERKAI_APP_BUCKET",   # 设备与 Device Farm
    "AWS_RESOURCE_PREFIX",                # 云端后端的资源名前缀
    "GHERKAI_CONTAINER_ENGINE",           # 部署用的容器引擎
    "GHERKAI_LAMBDA_ASSET_DIR",           # 合成 stack 时 Lambda 代码包的目录
    "CDK_DEFAULT_ACCOUNT", "CDK_DEFAULT_REGION",      # cdk 交给 stack 应用的账号与 region
    "NO_COLOR", "FORCE_COLOR", "TERM",    # 颜色的判定：worker 日志转发直接按它们判定，不经人读渲染的替身
    # Nova Act worker 读的（组合根注入或使用方设的）
    "RUN_ID", "SCOPE_ID",                 # 本次运行与 scope 的标识
    "EVENTS_FD", "EVENTS_DDB_TABLE",      # 事件通道：描述符与云端的事件表
    "JOB_S3_URI",                         # 云端的 job 对象
    "ARTIFACT_S3_BUCKET", "ARTIFACT_S3_PREFIX", "NOVA_LOGS_DIR", "GHERKAI_NO_ARTIFACTS",   # 产物的落点与不留产物的开关
    "GHERKAI_PARENT_PID",                 # 所属进程号：启用所属进程的核验
    "GHERKAI_SESSION_WARMUP_URL", "GHERKAI_EXTRA_HTTP_HEADERS",   # 隧道的会话预热与额外请求头
    "NOVA_MODEL_ID", "NOVA_GRACE_MARGIN_S", "NOVA_SESSION_STOP_BUDGET_S",   # 模型、grace 余量与会话 Stop 的预算
)

# 标准库在执行时按名字读、改变输出的环境变量，`_no_settings_from_the_environment` 同样在每条用例开始之前去掉，测试进程自己的输出随之
# 不受它们影响：终端的尺寸（`shutil.get_terminal_size` 先读它们，argparse 的帮助与 --version 按它折行），解释器输出的颜色（`_colorize`
# 在每次判断时读，回溯与 3.14 起 argparse 的用法行按它上色），asyncio 的调试（每建一个事件循环时读，打开时慢回调写日志）
LIBRARY_SETTINGS = ("COLUMNS", "LINES", "PYTHON_COLORS", "PYTHONASYNCIODEBUG")

# 解释器只在启动时读、改变子进程写出的内容或结束方式的环境变量（逐项实测：设了它的 Python 子进程退出码、标准输出或标准错误与不设时
# 不同；PYTHONUTF8 与 PYTHONCOERCECLOCALE 在 C locale 下才不同，PYTHONUNBUFFERED 在两条流接到同一处时才不同）。
# `_no_settings_from_the_environment` 在每条用例开始之前去掉它们，继承测试进程环境的子进程因此不带上；测试进程自己启动时已按它们
# 生效的行为不随之改变（见模块头「不在保证之内的」）。不在其内的：定位代码与字节码缓存的（PYTHONPATH、PYTHONHOME、PYTHONSAFEPATH、
# PYTHONNOUSERSITE、PYTHONUSERBASE、PYTHONPLATLIBDIR、PYTHONPYCACHEPREFIX、PYTHONDONTWRITEBYTECODE），与实测不改变子进程输出的
INTERPRETER_SETTINGS = (
    "PYTHONWARNINGS", "PYTHONDEVMODE", "PYTHONWARNDEFAULTENCODING",   # 警告：多出写到标准错误的警告
    "PYTHONIOENCODING", "PYTHONUTF8", "PYTHONCOERCECLOCALE",          # 标准流与文件的编码，locale 的强制与它的警告
    "PYTHONUNBUFFERED",                                               # 标准流的缓冲：两条流的先后
    "PYTHONVERBOSE", "PYTHONPROFILEIMPORTTIME", "PYTHONMALLOCSTATS",  # 写到标准错误的导入记录、导入耗时与内存统计
    "PYTHONOPTIMIZE",                                                 # 去掉 assert 与 __debug__ 分支
    "PYTHONNODEBUGRANGES",                                            # 回溯里不标出表达式的位置
    "PYTHONINTMAXSTRDIGITS",                                          # 整数与字符串互转的位数上限
)

# 选定 locale（字符编码、消息的语言、排序、数字与时刻的格式）的环境变量，`_no_settings_from_the_environment` 同样在每条用例开始之前
# 去掉：继承测试进程环境的子进程因此在缺省 locale（C）下执行，Python 子进程的标准输入与标准输出是 UTF-8、错误处置是 surrogateescape，
# 不随宿主设的 locale 而变（宿主设 en_US.UTF-8 时是 strict，设 C.UTF-8 时是 surrogateescape）。测试进程自己的 locale 在启动时就已定下，
# 不随之改变（见模块头「不在保证之内的」）
LOCALE_SETTINGS = ("LANG", "LANGUAGE", "LC_*")

# 生产代码读的、`_no_settings_from_the_environment` 在每条用例开始之前设成这条用例自己的位置的环境变量：部署的 CDK 环境查询缓存的根目录
# 指向 pytest 临时目录之下、每条用例各一个、开始时不存在的目录（不预先建出，生产代码写缓存时自己建），用例因此不读也不写使用者家目录
# 或宿主另指的目录里的缓存，前后两条用例也互不相见
CACHE_FIXED = ("XDG_CACHE_HOME",)

# 生产代码读、却有理由不去掉的环境变量：{名字: 理由}。现在没有：扫出的每一个都在上面几张清单里
ENVIRONMENT_KEPT: dict[str, str] = {}

_CASE_NUMBERS = itertools.count(1)   # 每条用例的缓存目录名：这次会话里第几条用例


def _set_names(patterns, environ=None) -> list[str]:
    """环境里此刻设了的、名字与 patterns 之一相同或相配（带 `*` 的是模式）的变量名，按名字排序。"""
    environ = os.environ if environ is None else environ
    return sorted(key for key in environ if any(fnmatch.fnmatchcase(key, pattern) for pattern in patterns))


def _take_away_settings(monkeypatch) -> None:
    """经 monkeypatch 去掉 `PRODUCTION_SETTINGS`、`LIBRARY_SETTINGS`、`INTERPRETER_SETTINGS`、`LOCALE_SETTINGS` 与 `CACHE_FIXED` 里设了的
    每一个变量。"""
    for name in _set_names((*PRODUCTION_SETTINGS, *LIBRARY_SETTINGS, *INTERPRETER_SETTINGS, *LOCALE_SETTINGS, *CACHE_FIXED)):
        monkeypatch.delenv(name)


@contextlib.contextmanager
def host_settings_removed():
    """with 块里，执行测试的机器为测试进程设的、每条用例开始之前会去掉的环境变量都不在：全部 `AWS_` 开头的变量与
    `_no_settings_from_the_environment` 去掉的各项（AWS_REGION 不像用例里那样另设成 us-east-1，XDG_CACHE_HOME 不像用例里那样另设成
    用例自己的位置）；块结束时原样复原。engines/novaact 的
    `conftest.py` 在块里导入 Nova Act worker 的模块：它们在导入时读 region、模型、单个 act 的上限、grace 余量与会话 Stop 的预算，定成
    模块常量，早于每条用例的布置，这样收集到的常量是缺省值、不随宿主而变。复原是因为同一次会话里别的包带 `integration` 标记的用例要用
    宿主的 AWS 设置（五个测试目录的 conftest 在会话开始时一起载入）。

    例：`with host_settings_removed(): import gherkai_worker_novaact.run_scope`"""
    with pytest.MonkeyPatch.context() as mp:
        for name in _set_names(("AWS_*",)):
            mp.delenv(name)
        _take_away_settings(mp)
        yield


@pytest.fixture(autouse=True)
def _interrupt_is_the_interpreter_default():
    """**SIGINT 的处置不随测试进程是怎样被启动的而变**：用例开始之前设成解释器的缺省（`signal.default_int_handler`，Ctrl-C 抛出
    KeyboardInterrupt），用例结束之后复原成用例开始之前的样子；别的信号不动。非交互的 shell 里放到后台执行的进程、某些并行与 CI 的
    包装以忽略 SIGINT 的处置启动测试进程，而生产代码有意保留进入命令时已被设为忽略的 SIGINT（ADR 0054 决策三「建 run 不被中断打断」
    条），用例里发出的 SIGINT 于是被忽略，测试进程起的子进程也继承这个处置。设成处理函数之后，子进程里它是缺省处置。用例要以忽略
    SIGINT 的处置执行的，自己在用例里设。"""
    previous = signal.getsignal(signal.SIGINT)
    signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous if previous is not None else signal.SIG_DFL)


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
    for name in _set_names(("AWS_*",)):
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
def _no_settings_from_the_environment(monkeypatch, tmp_path_factory):
    """用例不读执行测试的机器上经环境变量给出的设置：去掉 `PRODUCTION_SETTINGS`、`LIBRARY_SETTINGS`、`INTERPRETER_SETTINGS` 与
    `LOCALE_SETTINGS` 里的每一项（带 `*` 的去掉与它相配的每一个），再把 `CACHE_FIXED` 的 XDG_CACHE_HOME 设成这条用例自己的位置：
    pytest 临时目录之下的 `xdg-cache/<这次会话里第几条用例>`，开始时不存在。设了它们的机器上，逐字断言输出的用例结果会随之变化（项目
    配置文件另给报告目录与前缀，拉起命令指向别的 worker，令牌、颜色、设备的设置改变说明与分支，worker 的事件通道与产物落点改变事件写到
    哪里，终端的尺寸改变命令行帮助与 --version 的折行，解释器的警告、编码与缓冲设置与 locale 改变继承这份环境的子进程写出的内容）；
    缓存的位置不固定时，部署命令读到使用者家目录里留下的 CDK 环境查询缓存、执行之后又写回那里。要它们的用例自己设；当前目录里的
    gherkai.toml 由用例按需切到临时目录来避开。"""
    _take_away_settings(monkeypatch)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path_factory.getbasetemp() / "xdg-cache" / str(next(_CASE_NUMBERS))))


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
    run_scope = sys.modules.get("gherkai_worker_novaact.run_scope")
    if run_scope is not None:
        run_scope._stop.clear()
        run_scope._stop_signum = None
        run_scope._uploader_singleton = None
    boto3 = sys.modules.get("boto3")
    if boto3 is not None:
        boto3.DEFAULT_SESSION = None


@contextlib.contextmanager
def module_caches_cleared():
    """进入时与 with 块结束时清空生产代码模块级的、随用例的输入而变的缓存、注册表与状态：`compose._CAPABILITIES_CACHE`（worker 的能力
    自述，按引擎与 steps 目录缓存在进程里）、`compose._nova_act_timeout_cached`（第一次取到的 NOVA_ACT_TIMEOUT_S）、
    `subprocess_engine._scope_colors`（各 scope 按出现先后分到的日志前缀色）、Nova Act worker 的停止状态（`run_scope._stop` 标志、触发
    停止的信号号 `_stop_signum` 与惰性建起的产物上传器 `_uploader_singleton`），并把 boto3 的缺省会话（`boto3.DEFAULT_SESSION`，
    `boto3.client()` 第一次调用时建起，带着当时取到的凭证、region 与配置）置空。不清的话，上一条用例里取到的值（或真实 worker 的值、
    上一条用例收到的停止信号、带 `integration` 标记的用例取到的真实凭证）会被下一条用例当作这次执行取到的。只清已经导入的模块里的，
    不为清它而导入。`_module_caches_are_cleared` 在每条用例上用它。"""
    _clear_module_caches()
    try:
        yield
    finally:
        _clear_module_caches()


@pytest.fixture(autouse=True)
def _module_caches_are_cleared():
    with module_caches_cleared():
        yield


# ── 整份比对失败时的说明 ──────────────────────────────────────────────────────

class _Difference(NamedTuple):
    """两边按 `typed` 那一层比时的第一处不同：路径（`['jobs'][1]`、`.code` 一类，最外一层即空串）、哪里不同、两边在那里的值（`_ABSENT`
    表示这一边没有这一项）。"""
    path: str
    why: str
    actual: Any
    expected: Any


class _Absent:
    def __repr__(self) -> str:
        return "（没有）"


_ABSENT = _Absent()


def _kind(value: Any) -> str:
    return type(value).__qualname__


def _lines_of(text: str) -> list[str]:
    """text 按换行符 `\\n` 切成的各行，每行带着它的换行符，末尾不以换行符结尾的一段也是一行。只认 `\\n`：回车、换页、`\\x1c`、
    `\\u2028` 这些别的行分隔符（`str.splitlines` 在它们那里也断开）算在行内。"""
    pieces = text.split("\n")
    return [piece + "\n" for piece in pieces[:-1]] + ([pieces[-1]] if pieces[-1] else [])


def _text_difference(path: str, actual: str, expected: str) -> _Difference:
    """两段不等的文字的第一处不同：有换行符 `\\n` 时指出第几行（从 1 数，按 `_lines_of` 分行）、给出两边的那一整行，没有时指出第几个
    字符起不同、给出两边的整段。"""
    if "\n" not in actual and "\n" not in expected:
        at = next((i for i, (a, b) in enumerate(zip(actual, expected)) if a != b), min(len(actual), len(expected)))
        return _Difference(path, f"文字从第 {at + 1} 个字符起不同", actual, expected)
    ours, theirs = _lines_of(actual), _lines_of(expected)
    at = next((i for i, (a, b) in enumerate(zip(ours, theirs)) if a != b), min(len(ours), len(theirs)))
    return _Difference(path, f"文字从第 {at + 1} 行起不同", ours[at] if at < len(ours) else _ABSENT,
                       theirs[at] if at < len(theirs) else _ABSENT)


def _first_difference(actual: Any, expected: Any, path: str = "") -> _Difference | None:
    """actual（取回的值）与 expected（期望）按 `_exits._same` 的规则相比时走到的第一处不等；两边相等时为 None。每一层的走法与 `_same`
    的那一层相同：匹配对象交给它的判定，比较对象取它包着的值，折行的格按它折出的各行，确切类型不同即在这里不同，数据类按字段的先后、
    具名元组按字段、列表与元组按位置、字典按取回的值里键的先后（取回的值里没有的键随后），集合按确切类型配对的成员（列出两边各自配不上
    的）。"""
    if isinstance(expected, _Matching):
        judged = _unwrapped(actual)
        judged = str(judged) if isinstance(judged, FoldedCell) else judged
        return None if expected.holds_for(judged) else _Difference(path, "按要素比的期望判定为不合", judged, expected)
    if isinstance(actual, _Typed):
        return _first_difference(actual.value, _unwrapped(expected), path)
    if isinstance(expected, _Typed):
        return _first_difference(actual, expected.value, path)
    if isinstance(actual, FoldedCell):
        if not (type(expected) is str or isinstance(expected, FoldedCell)):
            return _Difference(path, f"类型不同：取回的是折行的格，期望是 {_kind(expected)}", actual, expected)
        if FoldedCell.__eq__(actual, expected):
            return None
        folded = expected.fragments if isinstance(expected, FoldedCell) else tuple(_refold(expected, actual.width))
        return _Difference(path, f"折行的格放进宽 {actual.width} 的列里折出的各行不同", actual.fragments, folded)
    if type(actual) is not type(expected):
        return _Difference(path, f"类型不同：取回的是 {_kind(actual)}，期望是 {_kind(expected)}", actual, expected)
    if dataclasses.is_dataclass(actual) and not isinstance(actual, type):
        for field in dataclasses.fields(actual):
            found = _first_difference(getattr(actual, field.name), getattr(expected, field.name), f"{path}.{field.name}")
            if found is not None:
                return found
        return None
    if isinstance(actual, dict):
        expected_keys = {key: key for key in expected}
        for key, item in actual.items():
            where = f"{path}[{key!r}]"
            if key not in expected_keys:
                return _Difference(where, "取回的值里有这个键，期望里没有", item, _ABSENT)
            if (found := _first_difference(key, expected_keys[key], f"{where} 的键")) is not None:
                return found
            if (found := _first_difference(item, expected[expected_keys[key]], where)) is not None:
                return found
        for key in expected:
            if key not in actual:
                return _Difference(f"{path}[{key!r}]", "期望里有这个键，取回的值里没有", _ABSENT, expected[key])
        return None
    if isinstance(actual, (list, tuple)):
        fields = getattr(type(actual), "_fields", None)   # 具名元组按字段名写路径
        for i, (ours, theirs) in enumerate(zip(actual, expected)):
            found = _first_difference(ours, theirs, f"{path}.{fields[i]}" if fields else f"{path}[{i}]")
            if found is not None:
                return found
        if len(actual) > len(expected):
            return _Difference(f"{path}[{len(expected)}]", f"取回的值多出这一项（取回 {len(actual)} 项，期望 {len(expected)} 项）",
                               actual[len(expected)], _ABSENT)
        if len(actual) < len(expected):
            return _Difference(f"{path}[{len(actual)}]", f"期望里有、取回的值里没有这一项（取回 {len(actual)} 项，期望 {len(expected)} 项）",
                               _ABSENT, expected[len(actual)])
        return None
    if isinstance(actual, (set, frozenset)):
        # 两边各自配不上的成员：另一边没有按 `==` 相等的，或相等的那一个按这里的规则不同（2 与 2.0、True 与 1）
        expected_members, actual_members = {member: member for member in expected}, {member: member for member in actual}
        extra = sorted((m for m in actual if m not in expected_members or _first_difference(m, expected_members[m]) is not None),
                       key=repr)
        missing = sorted((m for m in expected if m not in actual_members or _first_difference(actual_members[m], m) is not None),
                         key=repr)
        if not extra and not missing:
            return None
        return _Difference(path, "集合的成员不同：依次是取回的值多出的、期望里多出的", extra, missing)
    if isinstance(actual, float):
        return None if repr(actual) == repr(expected) else _Difference(path, "浮点数按 repr 比不同", actual, expected)
    if actual == expected:
        return None
    if isinstance(actual, str):
        return _text_difference(path, actual, expected)
    return _Difference(path, "值不同", actual, expected)


def _shown(value: Any) -> list[str]:
    """一个值的显示：`pprint` 的多行写法，按它写出的换行符分行。"""
    return pprint.pformat(value, width=120, sort_dicts=False).split("\n")


def _brief(value: Any, limit: int = 40) -> str:
    text = repr(value)
    return text if len(text) <= limit else text[:limit - 3] + "..."


def first_difference_explained(actual: Any, expected: Any) -> list[str] | None:
    """actual（`typed(…)`、`json_doc(…)`、`json_lines(…)` 给出的比较对象）与 expected（期望）按同一层比不相等时的说明，一行一项：先指出
    第一处不同（路径与哪里不同，取回的、期望的在那里的值；匹配对象不合时期望一侧是它的说明），之后是两边的整份。两边相等、或 actual
    不是比较对象时为 None。`pytest_assertrepr_compare` 在它前面加上两边的简写。

    例：`typed({"a": [1, 2]})` 与 `{"a": [1, 2.0]}`：第一行是「typed 包着的值与期望不相等，第一处不同在 ['a'][1]：类型不同：取回的是
    int，期望是 float」，接着是「  取回的：2」「  期望的：2.0」。"""
    if not isinstance(actual, _Typed):
        return None
    found = _first_difference(actual.value, _unwrapped(expected))
    if found is None:
        return None
    label = ("json_lines 读出的各行" if isinstance(actual, _JsonLines) else
             "json_doc 读出的值" if isinstance(actual, _JsonValue) else "typed 包着的值")
    return [f"{label}与期望不相等，第一处不同在{f' {found.path}' if found.path else '最外一层'}：{found.why}",
            f"  取回的：{found.actual!r}",
            f"  期望的：{found.expected!r}",
            "取回的整份：", *(f"  {line}" for line in _shown(actual.value)),
            "期望的整份：", *(f"  {line}" for line in _shown(_unwrapped(expected)))]


def pytest_assertrepr_compare(config, op, left, right):
    """pytest 的钩子：`==` 的一边是比较对象（`typed`、`json_doc`、`json_lines` 给出的）、比较不相等时，失败说明是按写出的先后给的两边的
    简写，接 `first_difference_explained` 给出的各行；期望写在左边（`期望 == typed(实际)`）同样认得。别的比较交给 pytest 自己的说明。"""
    if op != "==":
        return None
    explained = (first_difference_explained(left, right) if isinstance(left, _Typed) else
                 first_difference_explained(right, left) if isinstance(right, _Typed) else None)
    return None if explained is None else [f"{_brief(left)} == {_brief(right)}", *explained]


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
