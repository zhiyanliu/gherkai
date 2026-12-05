"""cli 测试的公共夹具。

**默认不 spawn 真 worker 问能力自述**：`run`/`submit` 的运行前检查、`list-deterministic` 的清单、doctor 的加载
计数、grace 下限全取同一份能力自述对象（`--capabilities`，ADR 0036「5.」/ ADR 0024「引擎自报下限」）。若让每个
用例真去问，用例就依赖「运行测试这台机器装了哪个引擎」——本机装了 Nova 就绿、干净环境以退出码 2 结束（「绿≠对」的经典形态：
结论靠环境、不靠被测逻辑）。故 autouse 只把**自述查询**那一层换成确定性假值，`compose.engine_min_grace` 的
缓存复用、cli 侧的取 max / 退出码 2 分流照真实运行；要验「查不到该怎样」的用例自己 monkeypatch 回去。

替身仍**先过定位链**（真 `resolve_worker_cmd`）：查询本来就以「本机有这个 worker」为前提，跳过这步会把
「本机没装该引擎 → 跳过或退出码 2」那条分支变成测不出来的死路（doctor 的跳过情形正是它），且让本该跳过的用例继续
往下走去碰真 AWS。故只换「问 worker」那一跳、不换「找 worker」那一跳；用例用 `_fake_locator` 之类的替身把
定位链摆成想要的形状，这里跟着它走。

**本机 run 目录**（ADR 0054 决策三、四）同一取向：
- `lock_holder`（autouse）：把 `compose.process_lock_holder` 换成返回测试用的持有者。进程内的 `main(["run", …])`、
  `_inline_children` 线程里的后台推进进程主体，以及用例自己经 `compose.process_lock_holder()` 建 run 的 store，都把生命期锁交给它；
  它在用例结束时关闭收下的描述符，锁随之放开，不在测试进程里一直累积。要看锁的用例请求这个夹具，读它收下的描述符。
- `_host_independent_filesystem_type`（autouse）：把边界检查取文件系统类型的那一步换成本平台清单的第一项，结论不依赖宿主的
  文件系统。带 `real_filesystem` 标记的用例不替换（起真实子进程的用例，子进程里没有这个替换）；本平台不在清单里、或宿主的系统
  临时目录取到的类型不在清单里时跳过，判断不了时照常执行（那多半是取法本身坏了，跳过会把它藏起来）。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from gherkai_core.adapters.run_store import run_dir
from gherkai_runtime import compose

from _fake_worker import fake_query_capabilities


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


@pytest.fixture(autouse=True)
def lock_holder(monkeypatch):
    holder = ClosingLockHolder()
    monkeypatch.setattr(compose, "process_lock_holder", lambda: holder)
    yield holder
    holder.close_all()


@pytest.fixture(autouse=True)
def _host_independent_filesystem_type(request, monkeypatch):
    if request.node.get_closest_marker("real_filesystem") is not None:
        if sys.platform not in run_dir.ALLOWED_FILESYSTEMS:
            pytest.skip(f"本机后端在 {sys.platform} 上不可用，跳过真实文件系统的用例")
        tmp = request.getfixturevalue("tmp_path")
        check = run_dir.check_report_dir(Path(tmp))
        if check.verdict is run_dir.Boundary.OUTSIDE:
            pytest.skip(f"宿主的系统临时目录 {tmp} 所在的文件系统是 {check.fs_type}，不在本平台的清单里，跳过真实文件系统的用例")
        return
    allowed = run_dir.ALLOWED_FILESYSTEMS.get(sys.platform)
    if allowed:
        monkeypatch.setattr(run_dir, "filesystem_type", lambda fd: allowed[0])


@pytest.fixture(autouse=True)
def _stub_engine_capabilities(monkeypatch):
    monkeypatch.setattr(compose, "query_capabilities", fake_query_capabilities)
    # 进程内缓存跨用例泄漏 → 上一个用例的值（或真 worker 的值）污染下一个；两头都清。
    compose._CAPABILITIES_CACHE.clear()
    yield
    compose._CAPABILITIES_CACHE.clear()


@pytest.fixture(autouse=True)
def _no_real_tunnel_sdk(monkeypatch):
    """**测试从不起真实的隧道**：开发环境与 CI 都装了隧道组件（ngrok 的 SDK），误调用会联网、在 ngrok 账号上建会话。生产代码只经
    `tunnel._import_sdk` 导入 SDK（前置检查与起隧道都经它）：这里把它换成记录调用并抛错的函数，被调用即说明某个用例走到了真实的
    SDK；抛出的 AssertionError 可能被调用方的宽泛异常处理吞掉，所以收尾时另按调用次数判失败。夹具本身不导入 SDK。

    要隧道的用例把假的隧道服务登记进 `tunnel.PROVIDERS`，或经 `NgrokTunnel(load_sdk=...)` / 自己对 `tunnel._import_sdk` 打桩注入假
    SDK（覆盖这里的替身）。同时去掉环境变量 NGROK_AUTHTOKEN：用例的结果不随运行测试的机器有没有令牌而变。"""
    from gherkai_runtime import tunnel

    calls: list[str] = []

    def _guarded_import_sdk():
        calls.append("import")
        raise AssertionError("测试不应导入真实的隧道 SDK：请登记假的隧道服务，或经 NgrokTunnel(load_sdk=...) 注入假 SDK")

    monkeypatch.setattr(tunnel, "_import_sdk", _guarded_import_sdk)
    monkeypatch.delenv("NGROK_AUTHTOKEN", raising=False)
    yield
    if calls:
        pytest.fail(f"用例导入了真实的隧道 SDK（{len(calls)} 次）：请登记假的隧道服务，或经 NgrokTunnel(load_sdk=...) 注入假 SDK")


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
def _no_project_config_from_the_environment(monkeypatch):
    """用例不读执行测试的机器上经环境变量 `GHERKAI_CONFIG` 指定的项目配置文件：它会另给报告目录、前缀这些值，逐字断言输出的用例
    结果随之变化。要项目配置文件的用例自己设这个环境变量或给 `--config`；当前目录里的 gherkai.toml 由用例按需切到临时目录来避开。"""
    monkeypatch.delenv("GHERKAI_CONFIG", raising=False)


@pytest.fixture(autouse=True)
def _signal_dispositions_are_restored():
    """入口改动的信号处置在每个用例之后恢复：submit 开始写出 run 标识时把 SIGINT 设为忽略、一直保持到进程退出，两种后台进程的入口
    把 SIGTERM、SIGHUP 与 SIGINT 设为缺省处置。在测试进程里这些入口执行完并不退出，不恢复的话后面的用例收不到 Ctrl-C 的
    KeyboardInterrupt，靠真实 SIGINT 的用例会一直等下去。"""
    import signal

    saved = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    yield
    for s, handler in saved.items():
        signal.signal(s, handler if handler is not None else signal.SIG_DFL)


@pytest.fixture(autouse=True)
def _presentation_is_environment_independent(monkeypatch):
    """人读渲染（ADR 0047）不随运行测试的终端变化：固定关色、表格不按终端取宽——否则 `pytest -s` 在真实终端里会因 ANSI 与折行假红。"""
    from gherkai_runtime import textui
    monkeypatch.setattr(textui, "use_color", lambda: False)
    monkeypatch.setattr(textui, "output_width", lambda: textui.NO_WRAP_WIDTH)
