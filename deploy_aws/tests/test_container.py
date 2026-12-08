"""容器引擎口子测试（ADR 0038「容器引擎口子」）。

**两层证据，分清边界**：
- 大部分用一个**假 docker**（记 argv/stdin 的 python 脚本）——验的是「拼出的命令与 stdin 用法」、怎样从推送输出里取摘要、怎样读标注，
  这层纯逻辑；假 docker 的输出照真实引擎的形态写（推送结果那一行、本地没有源引用时 `tag` 的退出码与报错）。其中「使用者的终端读得慢」
  一条另依赖伪终端的真实行为（容器引擎结束时伪终端里还没有读出的输出怎样处理，各平台不同），使用者的标准错误用一个真实的伪终端。
- 末尾三条用**真 docker**（`skipif` 保护）——验只有真引擎才给得出的形态：打成 ECR 目标引用之后从它读出的标注与构建时写入的相同
  （两种镜像存储下，多平台索引经目标平台的视图）、本地没有源引用时 `tag` 失败、`--platform linux/arm64` 拉下来的镜像会被架构判据拒。
  这些 mock 不出来（「绿≠对」）。
真 push 不在这里也不在任何单测里：推送输出的真实形态与其中的摘要等于仓库里的，要推到真实仓库才核得了（ADR 0038 实测项 13）。
"""
from __future__ import annotations

import io
import json
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from gherkai_deploy_aws import container
from gherkai_deploy_aws.container import (
    CONTAINER_ENGINE_ENV,
    TARGET_PLATFORM,
    ContainerEngine,
    ContainerError,
    ImageInfo,
    LocalImageNotFound,
    PushDigestNotFound,
    UnsupportedContainerEngine,
    pushed_digest,
    resolve_container_engine,
)

# 整份出口的共用辅助在 cli/tests（与 _doc_rules.py 同样经 sys.path 复用）
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli" / "tests"))
from _exits import CallExit, Raised, call_exit, json_lines, matching, outcome, typed  # noqa: E402

ECR_REPO = "000000000000.dkr.ecr.us-east-1.amazonaws.com/gherkai-novaact-worker"

# 假 docker：把每次调用（argv + login 的 stdin）追加到 FAKE_DOCKER_LOG，按 FAKE_DOCKER_SPEC 决定 rc/输出。
# **只有 login 读 stdin**：无条件 read 会在继承 pytest 的 fd 0 时挂住。
_SHIM = '''#!/usr/bin/env python3
import json, os, stat, sys, termios
entry = {"argv": sys.argv[1:], "stdin": None}
if sys.argv[1:2] == ["login"]:
    entry["stdin"] = sys.stdin.read()
with open(os.environ["FAKE_DOCKER_LOG"], "a", encoding="utf-8") as f:
    f.write(json.dumps(entry) + "\\n")
spec = json.loads(os.environ.get("FAKE_DOCKER_SPEC") or "{}")
# 带 --platform 的 inspect（多平台索引的目标平台视图）可用 "image inspect --platform" 单独指定响应；没指定则与不带的同一份
k2 = " ".join(sys.argv[1:3])
r = (spec.get(k2 + " --platform") if "--platform" in sys.argv else None) or spec.get(k2) or spec.get(sys.argv[1]) or {}
# 标准输出是终端时（被测的一方把它接在伪终端上）可用 "stdout_on_terminal" 另给一份输出，照容器引擎在终端里的写法带控制序列
on_terminal = os.isatty(1) and "stdout_on_terminal" in r
# 标准输出是管道时（被测的一方自己读它，不让它直通使用者的标准输出）可用 "stdout_on_pipe" 另给一份输出
on_pipe = stat.S_ISFIFO(os.fstat(1).st_mode) and "stdout_on_pipe" in r
# "report_size"：标准输出是终端时先写一行它的列数与行数（被测的一方交给伪终端的窗口大小）
if r.get("report_size") and os.isatty(1):
    sys.stdout.write("%dx%d\\n" % tuple(os.get_terminal_size(1)))
out = r["stdout_on_terminal"] if on_terminal else r["stdout_on_pipe"] if on_pipe else r.get("stdout", "")
# 标准输出是终端时可把输出给成几段（列表）：每段写完，等读的一方把它从伪终端上读走（tcdrain）之后再写下一段
for i, part in enumerate(out if isinstance(out, list) else [out]):
    if i:
        termios.tcdrain(1)
    sys.stdout.write(part)
    sys.stdout.flush()
sys.stderr.write(r.get("stderr", ""))
# "exit_marker"：输出都写完、就要结束时建这个文件，用例据此知道容器引擎已到结束的时候
if r.get("exit_marker"):
    open(r["exit_marker"], "w").close()
sys.exit(int(r.get("rc", 0)))
'''


class _Fake:
    """假 docker 的把手：`engine` 是指着 shim 的 ContainerEngine，`binary` 是 shim 的路径（说明里引擎的名字），`calls` 读回它收到了
    什么：每次调用一项 `{"argv": [...], "stdin": login 读到的标准输入或 None}`，按先后。"""

    def __init__(self, tmp_path, monkeypatch, spec: dict | None = None) -> None:
        script = tmp_path / "fake-docker"
        script.write_text(_SHIM, encoding="utf-8")
        script.chmod(0o755)
        self.log = tmp_path / "calls.jsonl"
        monkeypatch.setenv("FAKE_DOCKER_LOG", str(self.log))
        monkeypatch.setenv("FAKE_DOCKER_SPEC", json.dumps(spec or {}))
        self.binary = str(script)
        self.engine = ContainerEngine("docker", binary=self.binary)

    @property
    def calls(self) -> list[dict]:
        if not self.log.exists():
            return []
        return json_lines(self.log.read_bytes().decode("utf-8"))


def _inspect_spec(**fields) -> dict:
    return {"image inspect": {"rc": 0, "stdout": json.dumps(fields)}}


def _lines(text: str) -> list[str]:
    """逐行转写的一方写出的各行（带行尾）。"""
    return text.splitlines(keepends=True)


def _interleaved(first: list[str], second: list[str]):
    """标准错误上的两份转写交错在一起：容器引擎的两条流各由一方转写到使用者的标准错误，两方之间的先后随到达的先后而定，各方自己的
    先后不变。`first`、`second` 是两方各自写出的单元：逐行转写的一方是各行；伪终端那一方按读到的块写出、块的边界不定，给逐个字符。
    取回的文字恰好由这两列单元按各自的次序交错拼成时相符。"""
    def fits(text: str) -> bool:
        ends = ([0], [0])
        for units, end in ((first, ends[0]), (second, ends[1])):
            for unit in units:
                end.append(end[-1] + len(unit))
        frontier, seen = [(0, 0)], {(0, 0)}
        while frontier:
            i, j = frontier.pop()
            at = ends[0][i] + ends[1][j]
            if (i, j) == (len(first), len(second)):
                if at == len(text):
                    return True
                continue
            for step, units, k in (((i + 1, j), first, i), ((i, j + 1), second, j)):
                if k < len(units) and text.startswith(units[k], at) and step not in seen:
                    seen.add(step)
                    frontier.append(step)
        return False

    return matching(f"<{''.join(first)!r} 与 {''.join(second)!r} 按各自的先后交错>", fits)


# ---------------------------------------------------------------- 引擎选择

def _engine_state(engine) -> tuple:
    """选出的引擎对象的全部状态：类型与各属性（引擎的名字与可执行文件）。"""
    return type(engine), vars(engine)


DOCKER_ENGINE = (ContainerEngine, {"name": "docker", "binary": "docker"})
# 要求 podman 时的整句：点名了引擎、说它未实装与现在支持什么（文案是产品面，不带内部机制名）
PODMAN_UNSUPPORTED = Raised(UnsupportedContainerEngine,
                            "容器引擎 `podman` 未实装，当前支持：docker。podman 等 docker 兼容引擎尚未支持；需要的话请提 issue。")


def test_default_is_docker():
    assert _engine_state(outcome(resolve_container_engine)) == DOCKER_ENGINE


def test_env_selects_engine_and_flag_wins(monkeypatch):
    monkeypatch.setenv(CONTAINER_ENGINE_ENV, "docker")
    assert _engine_state(outcome(resolve_container_engine)) == DOCKER_ENGINE
    monkeypatch.setenv(CONTAINER_ENGINE_ENV, "podman")
    assert outcome(resolve_container_engine) == PODMAN_UNSUPPORTED          # env 也照拦
    assert _engine_state(outcome(resolve_container_engine, "docker")) == DOCKER_ENGINE  # flag 优先于 env


def test_unsupported_engine_is_rejected_not_silently_downgraded():
    """`--container-engine podman` **不静默回落 docker**：回落会让人以为自己验过 podman 路径（ADR 0038）。"""
    assert outcome(resolve_container_engine, "podman") == PODMAN_UNSUPPORTED


# ---------------------------------------------------------------- 推送结果那一行（正确性支点）

D1, D2 = "sha256:" + "a" * 64, "sha256:" + "b" * 64


def test_pushed_digest_takes_the_one_result_line_of_this_tag():
    """推送输出里恰好一行 `<tag>: digest: sha256:<64 位十六进制> size: <字节数>`、且 tag 是这次推送的：取它的摘要（ADR 0038 步 4）；
    别的行（层进度、多平台索引缺内容时的提示）不算，行首尾的空白不计。"""
    lines = ["The push refers to repository [r/x]", "5f70bf18a086: Pushed",
             f"missing content for platforms, pushed {D2} instead of the index",
             f"  login: digest: {D1} size: 1234  "]
    assert pushed_digest(lines, "login") == D1


@pytest.mark.parametrize("lines", [
    pytest.param([], id="empty"),
    pytest.param(["5f70bf18a086: Pushed"], id="no_result_line"),
    pytest.param([f"login: digest: {D1} size: 1", f"login: digest: {D2} size: 2"], id="two_result_lines"),
    pytest.param([f"other: digest: {D1} size: 1"], id="another_tag"),
    pytest.param([f"login: digest: sha256:{'a' * 63} size: 1"], id="short_hex"),
    pytest.param([f"login: digest: sha256:{'A' * 64} size: 1"], id="uppercase_hex"),
    pytest.param([f"login: digest: {D1}"], id="no_size"),
    pytest.param([f"login: digest: {D1} size: 1 extra"], id="trailing_text"),
])
def test_pushed_digest_is_none_without_exactly_one_result_line(lines):
    assert pushed_digest(lines, "login") is None


def test_target_platform_judgement():
    assert typed([ImageInfo(exists=True, os="linux", architecture="amd64").matches_target_platform(),
                  ImageInfo(exists=True, os="linux", architecture="arm64").matches_target_platform(),
                  ImageInfo(exists=True, os="windows", architecture="amd64").matches_target_platform(),
                  ImageInfo(exists=False).platform]) == [True, False, False, "?/?"]


# ---------------------------------------------------------------- 五动词的命令面（假 docker）

LABELS = {"gherkai.worker-protocol-version": "2", "gherkai.worker-capabilities": '{"engine": "novaact"}', "other": "x"}


def test_inspect_parses_os_arch_and_labels(tmp_path, monkeypatch):
    fake = _Fake(tmp_path, monkeypatch, _inspect_spec(
        Os="linux", Architecture="amd64", RepoDigests=[f"{ECR_REPO}@sha256:{'d' * 64}"], Config={"Labels": LABELS}))
    assert outcome(fake.engine.inspect, "acme:login") == ImageInfo(exists=True, os="linux", architecture="amd64", labels=LABELS,
                                                                    multi_platform=False)
    # 单平台镜像：顶层字段有值，不再问平台视图
    assert fake.calls == [{"argv": ["image", "inspect", "acme:login", "--format", "{{json .}}"], "stdin": None}]


@pytest.mark.parametrize("config", [{}, {"Config": None}, {"Config": {"Labels": None}}])
def test_inspect_without_labels_gives_empty_labels(tmp_path, monkeypatch, config):
    fake = _Fake(tmp_path, monkeypatch, _inspect_spec(Os="linux", Architecture="amd64", **config))
    assert outcome(fake.engine.inspect, "acme:login") == ImageInfo(exists=True, os="linux", architecture="amd64", labels={},
                                                                    multi_platform=False)


_INDEX_TOP = dict(Os="", Architecture="", RepoDigests=["alpine@sha256:" + "e" * 64], Config={"Labels": {"top": "1"}},
                  Descriptor={"mediaType": "application/vnd.oci.image.index.v1+json", "digest": "sha256:" + "e" * 64})
_PLATFORM_ARGV = ["image", "inspect", "alpine:3.20", "--format", "{{json .}}", "--platform", "linux/amd64"]


def test_inspect_multi_platform_index_with_amd64_content_matches(tmp_path, monkeypatch):
    """containerd 镜像存储下的多平台索引（顶层 Os / Architecture 空串）：问目标平台视图，本机有 linux/amd64 的内容 → 匹配，标注也取自
    这一视图、不取顶层的（ADR 0038「镜像标注」段「读出」：多平台索引取 linux/amd64 那一份的视图）。"""
    spec = _inspect_spec(**_INDEX_TOP)
    spec["image inspect --platform"] = {"rc": 0, "stdout": json.dumps(dict(Os="linux", Architecture="amd64",
                                                                          Config={"Labels": LABELS}))}
    fake = _Fake(tmp_path, monkeypatch, spec)
    info = outcome(fake.engine.inspect, "alpine:3.20")
    assert typed((info, info.matches_target_platform())) == (
        ImageInfo(exists=True, os="linux", architecture="amd64", labels=LABELS, multi_platform=True), True)
    assert fake.calls == [{"argv": ["image", "inspect", "alpine:3.20", "--format", "{{json .}}"], "stdin": None},
                          {"argv": _PLATFORM_ARGV, "stdin": None}]


@pytest.mark.parametrize("view", [
    {"rc": 0, "stdout": json.dumps(dict(Os="", Architecture=""))},  # 索引列了 amd64、内容没拉（真机形态：退出码 0、两字段仍空）
    {"rc": 1, "stderr": "Error response from daemon: image with reference alpine:3.20 was found but does not provide the specified platform (linux/amd64)"},
])
def test_inspect_multi_platform_index_without_amd64_content_is_rejected_not_an_error(tmp_path, monkeypatch, view):
    spec = _inspect_spec(**_INDEX_TOP)
    spec["image inspect --platform"] = view
    fake = _Fake(tmp_path, monkeypatch, spec)
    info = outcome(fake.engine.inspect, "alpine:3.20")
    assert typed((info, info.matches_target_platform(), info.platform)) == (
        ImageInfo(exists=True, os=None, architecture=None, labels={}, multi_platform=True), False, "?/?")


def test_inspect_platform_view_other_failure_raises(tmp_path, monkeypatch):
    """平台视图因别的原因失败（daemon 中途挂了、CLI 不认 --platform）→ ContainerError 带原文，不伪装成「平台不匹配」。"""
    spec = _inspect_spec(**_INDEX_TOP)
    spec["image inspect --platform"] = {"rc": 125, "stderr": "unknown flag: --platform"}
    fake = _Fake(tmp_path, monkeypatch, spec)
    assert outcome(fake.engine.inspect, "alpine:3.20") == Raised(
        ContainerError, f"`{fake.binary} image inspect alpine:3.20 --platform linux/amd64` 失败（退出码 125）：unknown flag: --platform")


def test_inspect_missing_image_is_not_an_error(tmp_path, monkeypatch):
    """「本地没这个镜像」是正常分叉（调用方给专属提示），不是异常。"""
    fake = _Fake(tmp_path, monkeypatch, {"image inspect": {"rc": 1, "stderr": "Error: No such image: x:y"}})
    assert outcome(fake.engine.inspect, "x:y") == ImageInfo(exists=False, os=None, architecture=None, labels={}, multi_platform=False)


def test_inspect_other_failure_raises(tmp_path, monkeypatch):
    fake = _Fake(tmp_path, monkeypatch, {"image inspect": {"rc": 1, "stderr": "Cannot connect to the Docker daemon"}})
    assert outcome(fake.engine.inspect, "x:y") == Raised(
        ContainerError, f"`{fake.binary} image inspect x:y` 失败（退出码 1）：Cannot connect to the Docker daemon")


def test_login_password_goes_through_stdin_never_argv(tmp_path, monkeypatch):
    """**密码绝不进 argv**（同机任何进程 `ps` 可见，ECR 令牌 12 小时有效）——`--password-stdin`。"""
    fake = _Fake(tmp_path, monkeypatch)
    assert outcome(fake.engine.login, "reg.example.com", "AWS", "s3cr3t-token") is None
    assert fake.calls == [{"argv": ["login", "--username", "AWS", "--password-stdin", "reg.example.com"], "stdin": "s3cr3t-token"}]


def _push_stdout(tag: str = "login", digest: str = D1) -> str:
    return (f"The push refers to repository [{ECR_REPO}]\n5f70bf18a086: Preparing\n5f70bf18a086: Pushed\n"
            f"{tag}: digest: {digest} size: 1234\n")


def test_tag_push_pull_command_shape(tmp_path, monkeypatch):
    fake = _Fake(tmp_path, monkeypatch, {"push": {"rc": 0, "stdout": _push_stdout()}})
    assert outcome(fake.engine.tag, "acme:login", f"{ECR_REPO}:login") is None
    assert call_exit(fake.engine.push, f"{ECR_REPO}:login") == CallExit(D1, "", _push_stdout())
    assert call_exit(fake.engine.pull, "ghcr.io/zhiyanliu/gherkai-worker-novaact:1.4.0", platform="linux/amd64") == CallExit(None, "", "")
    assert fake.calls == [
        {"argv": ["tag", "acme:login", f"{ECR_REPO}:login"], "stdin": None},
        {"argv": ["push", f"{ECR_REPO}:login"], "stdin": None},
        {"argv": ["pull", "--platform", "linux/amd64", "ghcr.io/zhiyanliu/gherkai-worker-novaact:1.4.0"], "stdin": None},
    ]


def test_tag_of_a_missing_local_image_raises_its_own_error(tmp_path, monkeypatch):
    """本机没有源引用：真 docker 以退出码 1 结束、标准错误是「Error response from daemon: No such image: <引用>」（overlay2 与 containerd
    两种镜像存储下相同）→ `LocalImageNotFound`，调用方据此给「本地找不到镜像」的说明。"""
    fake = _Fake(tmp_path, monkeypatch, {"tag": {"rc": 1, "stderr": "Error response from daemon: No such image: acme:nope\n"}})
    assert outcome(fake.engine.tag, "acme:nope", f"{ECR_REPO}:login") == Raised(
        LocalImageNotFound, f"本机没有镜像 acme:nope（`{fake.binary} tag` 报：Error response from daemon: No such image: acme:nope）")


def test_tag_other_failure_is_a_plain_container_error(tmp_path, monkeypatch):
    fake = _Fake(tmp_path, monkeypatch, {"tag": {"rc": 1, "stderr": "Cannot connect to the Docker daemon"}})
    # 确切的类型是 ContainerError 本身，不是 LocalImageNotFound
    assert outcome(fake.engine.tag, "acme:login", f"{ECR_REPO}:login") == Raised(
        ContainerError, f"`{fake.binary} tag acme:login {ECR_REPO}:login` 失败（退出码 1）：Cannot connect to the Docker daemon")


def test_push_returns_the_digest_of_the_result_line_and_still_shows_the_output(tmp_path, monkeypatch):
    """push 捕获推送输出取摘要，同时照样逐行显示给使用者：容器引擎的标准输出与标准错误都转到使用者的标准错误上（推送的进度是过程、
    不是命令的结果），使用者的标准输出上什么也没有。"""
    fake = _Fake(tmp_path, monkeypatch, {"push": {"rc": 0, "stdout": _push_stdout(digest=D2), "stderr": "a warning\n"}})
    assert typed(call_exit(fake.engine.push, f"{ECR_REPO}:login")) == typed(
        CallExit(D2, "", _interleaved(_lines(_push_stdout(digest=D2)), ["a warning\n"])))


@pytest.mark.parametrize("stdout", [
    pytest.param("5f70bf18a086: Pushed\n", id="no_result_line"),
    pytest.param(_push_stdout() + _push_stdout(digest=D2), id="two_result_lines"),
    pytest.param(_push_stdout(tag="other"), id="another_tag"),
])
def test_push_without_exactly_one_result_line_raises(tmp_path, monkeypatch, stdout):
    """以 0 退出、输出里没有恰好一行这次推送的推送结果 → `PushDigestNotFound`，说明写明执行了哪条命令、要找的是哪种形态的一行、没有
    从推送输出里取到摘要，以这一句结束（push-worker 在它之后接上没有注册、没有写记录）。"""
    fake = _Fake(tmp_path, monkeypatch, {"push": {"rc": 0, "stdout": stdout}})
    # 推送输出照样转到使用者的标准错误，之后才判定取不到摘要
    assert call_exit(fake.engine.push, f"{ECR_REPO}:login") == CallExit(
        _digest_not_found(fake, f"{ECR_REPO}:login", "login"), "", stdout)


def _digest_not_found(fake: "_Fake", ref: str, tag: str) -> Raised:
    """推送输出里取不到摘要时抛出的 `PushDigestNotFound` 与它的整句（写出样例，不取自被测的代码）。"""
    return Raised(PushDigestNotFound,
                  f"`{fake.binary} push {ref}` 以 0 结束，但输出里没有恰好一行「{tag}: digest: sha256:<64 位十六进制> size: <字节数>」"
                  f"形态的推送结果，没有从推送输出里取到这次推上去的镜像的摘要。")


def _terminal_push_output(*, tag: str = "login", digest: str, result_lead: str = "") -> str:
    """容器引擎在终端里推送时写出的内容（照 Docker 29 在伪终端上的真实形态摆）：各层的状态与进度行靠光标上移、清行在原地改写；结果行在
    最后，`result_lead` 是同一行里排在它前面的内容。它写的是换行，伪终端把换行转成回车加换行交给读的一方。"""
    up, clear = "\x1b[1A", "\x1b[2K"
    return ("The push refers to repository [r]\n"
            "5f70bf18a086: Preparing \n"
            f"{up}{clear}\r5f70bf18a086: Pushing [=====>     ]  1.2MB/3MB\n"
            f"{up}{clear}\r5f70bf18a086: Pushing [==========>]    3MB/3MB\n"
            f"{up}{clear}\r5f70bf18a086: Pushed \n"
            f"{result_lead}{tag}: digest: {digest} size: 741\n")


@pytest.mark.parametrize("result_lead", [
    pytest.param("", id="result_line_on_its_own"),
    # 结果行前面紧跟一个清行的控制序列，同一行、没有回车：去掉控制序列之后才是结果行
    pytest.param("\x1b[2K", id="clear_line_sequence_before_it"),
    # 结果行与前面的进度文字在同一个换行段里、以回车隔开（原地改写）：按回车与换行切开之后才是结果行
    pytest.param("进度文字\r", id="carriage_return_inside_the_line"),
])
def test_push_on_a_terminal_shows_what_the_engine_shows_there_and_takes_the_digest_from_it(tmp_path, monkeypatch, result_lead):
    """使用者的标准错误是终端时，容器引擎的标准输出接在伪终端上（它照在终端里那样输出进度）：转到使用者标准错误上的是它输出的原样，
    连同控制序列；摘要取自同一份输出：去掉控制序列、按回车与换行切开之后的结果行。它的标准错误照旧转到使用者的标准错误，使用者的
    标准输出上什么也没有。"""
    shown_on_terminal = _terminal_push_output(digest=D2, result_lead=result_lead)
    fake = _Fake(tmp_path, monkeypatch, {"push": {"rc": 0, "stdout": "容器引擎没有看到终端\n", "stderr": "a warning\n",
                                                  "stdout_on_terminal": shown_on_terminal}})
    monkeypatch.setattr(container, "_output_goes_to_a_terminal", lambda: True)
    assert typed(call_exit(fake.engine.push, f"{ECR_REPO}:login")) == typed(
        CallExit(D2, "", _interleaved(list(shown_on_terminal.replace("\n", "\r\n")), ["a warning\n"])))


# 假 docker 的标准输出既不是终端也不是管道（接成了文件、套接字一类）时给出的输出：没有结果行，接错了即照得出
_NEITHER_TERMINAL_NOR_PIPE = "容器引擎的标准输出既不是终端也不是管道\n"


def test_push_not_on_a_terminal_gives_the_engine_a_pipe(tmp_path, monkeypatch):
    """使用者的标准错误不是终端时（`call_exit` 把它接在一个文件上），容器引擎的标准输出接管道：它看不到终端，输出的是不带进度的那一份，
    转到使用者的标准错误上。假 docker 在终端上、在管道上与在别的描述符上各给一份不同的输出，接成别的即照得出。"""
    fake = _Fake(tmp_path, monkeypatch, {"push": {"rc": 0, "stdout": _NEITHER_TERMINAL_NOR_PIPE,
                                                  "stdout_on_pipe": _push_stdout(digest=D1),
                                                  "stdout_on_terminal": _terminal_push_output(digest=D2)}})
    assert call_exit(fake.engine.push, f"{ECR_REPO}:login") == CallExit(D1, "", _push_stdout(digest=D1))


@pytest.mark.parametrize("output", [
    pytest.param("5f70bf18a086: Pushed \n", id="no_result_line"),
    pytest.param(_terminal_push_output(digest=D1) + _terminal_push_output(digest=D2), id="two_result_lines"),
    pytest.param(_terminal_push_output(tag="other", digest=D1), id="another_tag"),
])
def test_push_on_a_terminal_without_exactly_one_result_line_raises(tmp_path, monkeypatch, output):
    """伪终端下同一条规则：以 0 退出而去掉控制序列之后没有恰好一行这次推送的结果 → `PushDigestNotFound`，与接管道时同一句。"""
    fake = _Fake(tmp_path, monkeypatch, {"push": {"rc": 0, "stdout_on_terminal": output}})
    monkeypatch.setattr(container, "_output_goes_to_a_terminal", lambda: True)
    assert call_exit(fake.engine.push, f"{ECR_REPO}:login") == CallExit(
        _digest_not_found(fake, f"{ECR_REPO}:login", "login"), "", output.replace("\n", "\r\n"))


class _TerminalStream(io.StringIO):
    """使用者的一条标准流是终端：`isatty()` 为真，写进来的内容留着读回。给出 `fd` 时 `fileno()` 是它（一个伪终端的从属端，带着
    用例设好的窗口大小），否则与 StringIO 一样没有描述符。"""

    def __init__(self, fd: int | None = None) -> None:
        super().__init__()
        self._fd = fd

    def isatty(self) -> bool:
        return True

    def fileno(self) -> int:
        return self._fd if self._fd is not None else super().fileno()


class _NotATerminal(io.StringIO):
    """使用者的一条标准流不是终端，写进来的内容留着读回。"""

    def isatty(self) -> bool:
        return False


def test_a_terminal_on_the_users_standard_error_puts_the_engines_standard_output_on_a_pseudo_terminal(tmp_path, monkeypatch):
    """判断看的是使用者的标准错误：它是终端（标准输出与标准输入不是）时 `push` 把容器引擎的标准输出接在伪终端上，容器引擎看到的是
    终端、给出它在终端里的那一份输出；这一份原样转到使用者的标准错误，摘要取自其中，标准输出上什么也没有。不替换这一判断，从使用者的
    标准错误起核到容器引擎拿到的是什么。"""
    pytest.importorskip("pty", reason="这个平台没有伪终端（pty 模块导入不了），推送输出只接管道")
    fake = _Fake(tmp_path, monkeypatch, {"push": {"rc": 0, "stdout": _push_stdout(digest=D1),
                                                  "stdout_on_terminal": _terminal_push_output(digest=D2)}})
    shown, stdout = _TerminalStream(), _NotATerminal()
    monkeypatch.setattr(container.sys, "stderr", shown)
    monkeypatch.setattr(container.sys, "stdout", stdout)
    monkeypatch.setattr(container.sys, "stdin", _NotATerminal())
    assert container._output_goes_to_a_terminal() is True
    assert fake.engine.push(f"{ECR_REPO}:login") == D2
    assert (shown.getvalue(), stdout.getvalue()) == (_terminal_push_output(digest=D2).replace("\n", "\r\n"), "")


def test_a_terminal_only_on_the_users_standard_output_gives_the_engine_a_pipe(tmp_path, monkeypatch):
    """使用者的标准输出是终端、标准错误不是（标准错误重定向到了文件）时，容器引擎的标准输出接管道：推送输出转去的标准错误不是终端，
    它输出的是不带进度的那一份，转到标准错误上；标准输出上什么也没有。假 docker 在终端上、在管道上与在别的描述符上各给一份不同的输出。"""
    fake = _Fake(tmp_path, monkeypatch, {"push": {"rc": 0, "stdout": _NEITHER_TERMINAL_NOR_PIPE,
                                                  "stdout_on_pipe": _push_stdout(digest=D1),
                                                  "stdout_on_terminal": _terminal_push_output(digest=D2)}})
    stderr, stdout = _NotATerminal(), _TerminalStream()
    monkeypatch.setattr(container.sys, "stderr", stderr)
    monkeypatch.setattr(container.sys, "stdout", stdout)
    assert container._output_goes_to_a_terminal() is False
    assert fake.engine.push(f"{ECR_REPO}:login") == D1
    assert (stderr.getvalue(), stdout.getvalue()) == (_push_stdout(digest=D1), "")


def test_the_pseudo_terminal_takes_the_window_size_of_the_users_standard_error(tmp_path, monkeypatch):
    """伪终端的行列数取自使用者的标准错误（推送输出转去的那个终端），不取自标准输出：两条流各接一个窗口大小不同的终端时，容器引擎在
    伪终端上读到的是标准错误那一个的大小。"""
    pty = pytest.importorskip("pty", reason="这个平台没有伪终端（pty 模块导入不了），推送输出只接管道")
    import fcntl
    import os
    import struct
    import termios

    terminals: list[int] = []   # 两个伪终端的四个描述符，用例结束时关闭
    for rows, cols in ((40, 123), (11, 99)):
        master, slave = pty.openpty()
        terminals += [slave, master]
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
    err_slave, _err_master, out_slave, _out_master = terminals
    try:
        fake = _Fake(tmp_path, monkeypatch, {"push": {"rc": 0, "report_size": True,
                                                      "stdout_on_terminal": _terminal_push_output(digest=D2)}})
        shown, stdout = _TerminalStream(err_slave), _TerminalStream(out_slave)
        monkeypatch.setattr(container.sys, "stderr", shown)
        monkeypatch.setattr(container.sys, "stdout", stdout)
        assert fake.engine.push(f"{ECR_REPO}:login") == D2
        assert (shown.getvalue(), stdout.getvalue()) == (
            "123x40\r\n" + _terminal_push_output(digest=D2).replace("\n", "\r\n"), "")
    finally:
        for fd in terminals:
            os.close(fd)


def test_push_takes_the_digest_when_the_users_terminal_reads_slowly(tmp_path, monkeypatch):
    """使用者的标准错误是一个真实的终端、读得慢：它的输出缓冲区已满，转写的一方往它写时停住；容器引擎这时写出结果行、以 0 结束，此后
    过一段时间使用者的终端才开始读。`push` 仍返回结果行里的摘要，使用者的终端上读到的是先前填满缓冲区的内容之后接容器引擎写出的两行；
    使用者的标准输出上什么也没有。容器引擎是真实子进程、使用者的终端是真实的伪终端：这一格依赖伪终端在容器引擎结束时怎样处理还没有
    读出的输出，替换不出来。"""
    pty = pytest.importorskip("pty", reason="这个平台没有伪终端（pty 模块导入不了），推送输出只接管道")
    import fcntl
    import os
    import select
    import threading
    import time

    exited = tmp_path / "engine-exited"
    # 先写层状态那一行，等转写的一方把它读走（这时它正往写满的终端写、停在那里）再写结果行
    fake = _Fake(tmp_path, monkeypatch, {"push": {
        "rc": 0, "stdout_on_terminal": ["5f70bf18a086: Pushed \n", f"login: digest: {D2} size: 741\n"],
        "exit_marker": str(exited)}})
    master, slave = pty.openpty()
    try:
        # 填满使用者终端的输出缓冲区：非阻塞地写到写不进为止，记下写进去多少
        flags = fcntl.fcntl(slave, fcntl.F_GETFL)
        fcntl.fcntl(slave, fcntl.F_SETFL, flags | os.O_NONBLOCK)
        filled = 0
        try:
            while True:
                filled += os.write(slave, b"." * 1024)
        except BlockingIOError:
            pass
        finally:
            fcntl.fcntl(slave, fcntl.F_SETFL, flags)
        stdout = _NotATerminal()
        monkeypatch.setattr(container.sys, "stderr", open(slave, "w", encoding="utf-8", closefd=False))
        monkeypatch.setattr(container.sys, "stdout", stdout)
        monkeypatch.setattr(container.sys, "stdin", _NotATerminal())
        pushed: list = []
        caller = threading.Thread(target=lambda: pushed.append(outcome(fake.engine.push, f"{ECR_REPO}:login")), daemon=True)
        caller.start()
        deadline = time.monotonic() + 30
        while not exited.exists():
            assert time.monotonic() < deadline, "容器引擎替身 30 秒内没有写完输出"
            time.sleep(0.01)
        time.sleep(1)   # 容器引擎已结束，使用者的终端再过 1 秒才开始读
        read = b""
        while caller.is_alive() or select.select([master], [], [], 0)[0]:
            assert time.monotonic() < deadline + 30, "使用者的终端开始读之后 30 秒内 push 没有结束"
            if select.select([master], [], [], 0.05)[0]:
                read += os.read(master, 65536)
        # 容器引擎写的换行在伪终端上成了回车加换行，转写到使用者的终端上又经它同样转换一次
        assert typed((pushed, read.decode("utf-8"), stdout.getvalue())) == typed(
            ([D2], "." * filled + "5f70bf18a086: Pushed \r\r\n" + f"login: digest: {D2} size: 741\r\r\n", ""))
    finally:
        os.close(master)
        os.close(slave)


def test_push_failure_on_a_terminal_raises_container_error_with_the_engines_words(tmp_path, monkeypatch):
    fake = _Fake(tmp_path, monkeypatch, {"push": {"rc": 1, "stdout_on_terminal": "5f70bf18a086: Preparing \n",
                                                  "stderr": "denied: not authorized to perform ecr:InitiateLayerUpload\n"}})
    monkeypatch.setattr(container, "_output_goes_to_a_terminal", lambda: True)
    # 确切的类型是 ContainerError 本身，不是 PushDigestNotFound；容器引擎的两条流都在使用者的标准错误上
    assert typed(call_exit(fake.engine.push, f"{ECR_REPO}:login")) == typed(CallExit(
        Raised(ContainerError, f"`{fake.binary} push {ECR_REPO}:login` 失败（退出码 1）："
                               "denied: not authorized to perform ecr:InitiateLayerUpload"),
        "", _interleaved(list("5f70bf18a086: Preparing \r\n"),
                         ["denied: not authorized to perform ecr:InitiateLayerUpload\n"])))


def test_push_failure_raises_container_error_with_the_engines_words(tmp_path, monkeypatch):
    fake = _Fake(tmp_path, monkeypatch, {"push": {"rc": 1, "stderr": "denied: not authorized to perform ecr:InitiateLayerUpload\n"}})
    # 确切的类型是 ContainerError 本身，不是 PushDigestNotFound
    assert call_exit(fake.engine.push, f"{ECR_REPO}:login") == CallExit(
        Raised(ContainerError, f"`{fake.binary} push {ECR_REPO}:login` 失败（退出码 1）："
                               "denied: not authorized to perform ecr:InitiateLayerUpload"),
        "", "denied: not authorized to perform ecr:InitiateLayerUpload\n")


def test_pull_failure_raises_container_error_with_the_engines_words(tmp_path, monkeypatch):
    """拉取失败的说明带容器引擎的原话（部署同步基础镜像时，说明给出拉的是哪一份与这句原话、不断定原因）。"""
    fake = _Fake(tmp_path, monkeypatch, {"pull": {"rc": 1, "stderr": "Error response from daemon: manifest unknown\n"}})
    ref = "ghcr.io/zhiyanliu/gherkai-worker-novaact:1.5.0"
    assert call_exit(fake.engine.pull, ref, platform="linux/amd64") == CallExit(
        Raised(ContainerError, f"`{fake.binary} pull --platform linux/amd64 {ref}` 失败（退出码 1）："
                               f"Error response from daemon: manifest unknown"),
        "", "Error response from daemon: manifest unknown\n")


def test_pull_shows_both_output_streams_to_the_user_on_standard_error(tmp_path, monkeypatch):
    """拉取成功时容器引擎的两条输出都显示在使用者的标准错误上（层进度是过程、不是命令的结果）：它的标准输出直接接在使用者的标准错误上，
    标准错误逐行转出（同时留下，失败时作说明里的原话）；使用者的标准输出上什么也没有。直接接上时容器引擎的标准输出就是使用者的标准错误
    （`call_exit` 接在一个文件上，那是终端时层进度照常显示）；假 docker 的标准输出是管道时给出另一份输出，接成管道即照得出。"""
    fake = _Fake(tmp_path, monkeypatch, {"pull": {"rc": 0, "stdout": "1.5.0: Pulling from zhiyanliu/gherkai-worker-novaact\n",
                                                  "stdout_on_pipe": "容器引擎的标准输出是管道\n",
                                                  "stderr": "a warning from the engine\n"}})
    assert typed(call_exit(fake.engine.pull, "ghcr.io/zhiyanliu/gherkai-worker-novaact:1.5.0", platform="linux/amd64")) == typed(
        CallExit(None, "", _interleaved(["1.5.0: Pulling from zhiyanliu/gherkai-worker-novaact\n"],
                                        ["a warning from the engine\n"])))


def test_probe_reports_missing_binary_without_raising():
    assert outcome(ContainerEngine("docker", binary="definitely-not-a-container-engine").probe) == (
        "找不到容器引擎 `definitely-not-a-container-engine`：push-worker 与 deploy 同步基础镜像都要用它推/拉。装好后重试。")


# ---------------------------------------------------------------- 真 docker（mock 不出来的引擎形态）

# 下面几处执行 docker 只为查看真引擎是否可用、准备与删除测试镜像，只看退出码，输出接空设备（拉取的进度每次不同）；docker build 例外：
# 构建失败时要用它的输出写失败说明

def _docker_ok() -> bool:
    if shutil.which("docker") is None:
        return False
    return subprocess.run(["docker", "version", "--format", "{{.Server.Version}}"],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0


real_docker = pytest.mark.skipif(not _docker_ok(), reason="需要可用的 docker daemon（真引擎事实，非纯逻辑）")

# 现构建测试镜像的基础镜像。必须与 arm64 那条用例的 `alpine:3.20` 不同：containerd 镜像存储下同一引用是一个多平台索引，
# 拉过的各平台内容都留在本机，amd64 主机上这里一旦拉了 3.20 的 linux/amd64 内容，那条用例的「本机没有 linux/amd64 的内容」
# 前提就不成立、顶层视图直接给出 linux/amd64（ADR 0038 实测项 7）。
_LABELLED_BASE = "alpine:3.21"
# 现构建的测试镜像带的两个镜像标注（键名与基础镜像的相同，取值是这条用例自己的）
_TEST_LABELS = {"gherkai.worker-protocol-version": "7",
                "gherkai.worker-capabilities": '{"engine": "novaact", "targets": [{"device": "desktop", "ui_kinds": ["web"]}]}'}


def _has_local_content(ref: str, platform: str) -> bool:
    """本机的镜像存储里有没有这个引用在指定平台上的内容（`docker image inspect --platform`；引擎不认这个选项时按没有处理）。"""
    return subprocess.run(["docker", "image", "inspect", "--platform", platform, ref],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0


@pytest.fixture(scope="module")
def labelled_image():
    """现构建一个只属于本次测试的极小 linux/amd64 镜像，带 `_TEST_LABELS` 两个标注与一条唯一 LABEL，返回 (repo, ref)，用完删除。

    以 `_LABELLED_BASE` 为基础，名字带随机后缀。基础镜像先由 `docker pull` 拉到本机（与 arm64 那条用例同样经 daemon 拉取），构建时
    就不必再由构建器自己访问 registry。arm 主机上开着 containerd 镜像存储时，按 linux/amd64 构建出的本地引用顶层视图为空、标注要经
    目标平台的视图读（ADR 0038 实测项 7、12）。
    """
    nonce = uuid.uuid4().hex[:12]
    repo = f"gherkai-test-labelled-{nonce}"
    ref = f"{repo}:dev"
    assert subprocess.run(["docker", "pull", "--platform", TARGET_PLATFORM, _LABELLED_BASE],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0, \
        f"拉 {TARGET_PLATFORM} 的 {_LABELLED_BASE} 失败（需要网络）"
    labels = "".join(f"LABEL {k}={json.dumps(v)}\n" for k, v in _TEST_LABELS.items())
    dockerfile = f"FROM {_LABELLED_BASE}\n{labels}LABEL gherkai.test.nonce={nonce}\n"
    # 构建日志不由夹具取回：它直接写到这条用例的标准输出与标准错误上，构建失败时与测试框架捕获的输出一同显示
    built = subprocess.run(["docker", "build", "--platform", TARGET_PLATFORM, "-t", ref, "-"], input=dockerfile, text=True)
    assert built.returncode == 0, f"构建测试镜像失败（退出码 {built.returncode}），构建日志见这条用例捕获的输出"
    try:
        yield repo, ref
    finally:
        subprocess.run(["docker", "image", "rm", "-f", ref], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


@real_docker
def test_real_labels_are_read_from_the_tagged_target_ref(labelled_image):
    """把本地引用 `tag` 成 ECR 目标引用、没有推送，对目标引用 `inspect`：读到的两个标注与构建时写入的逐字相同、平台是 linux/amd64
    （ADR 0038「push-worker 流程」步 2、「镜像标注」段「读出」）。containerd 镜像存储下若顶层视图为空，标注经目标平台的视图读出；
    两种存储下读到的相同。mock 一份 inspect 输出证明不了引擎真的这样给出标注，只有真引擎给出的才算数。"""
    _repo, ref = labelled_image
    engine = resolve_container_engine()
    target = f"{ECR_REPO}:test-only-labelled-{uuid.uuid4().hex[:12]}"
    engine.tag(ref, target)
    try:
        info = engine.inspect(target)
        assert info.exists and info.matches_target_platform(), info
        assert {k: info.labels.get(k) for k in _TEST_LABELS} == _TEST_LABELS, info.labels
    finally:
        subprocess.run(["docker", "image", "rm", target], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


@real_docker
def test_real_tag_of_a_missing_local_image_raises_local_image_not_found():
    """本机没有源引用时 `docker tag` 以退出码 1 结束、报 `No such image`：`tag` 抛 `LocalImageNotFound`（push-worker 据此说本地找不到
    镜像）。overlay2 与 containerd 两种镜像存储下相同（Docker 29 上实测）：标准错误是 `Error response from daemon: No such image:
    <引用>`，说明里带的就是这一句。"""
    missing = f"gherkai-test-missing-{uuid.uuid4().hex[:12]}:dev"
    assert outcome(resolve_container_engine().tag, missing, f"{ECR_REPO}:test-only-missing") == Raised(
        LocalImageNotFound, f"本机没有镜像 {missing}（`docker tag` 报：Error response from daemon: No such image: {missing}）")


@real_docker
def test_real_arm64_image_is_rejected_by_the_platform_gate():
    """只拉了 arm64 的真镜像 → 架构判据拒（即 push-worker 以退出码 2 结束那一支）。

    用 alpine（小）代替真 worker 镜像：判据只看平台，与镜像内容无关。arm Mac 上漏 `--platform linux/amd64` build 出来的就是
    这个形态，其后果本会拖到 Fargate 启动期 `exec format error`。两种镜像存储给出两种形态、都要拒：overlay2 把它装成 arm64 的
    单平台镜像；containerd 镜像存储（Docker 29 新装的缺省、GitHub 托管 runner）下本地引用是多平台索引、本机没有 linux/amd64 的内容。
    """
    engine = resolve_container_engine()
    assert subprocess.run(["docker", "pull", "--platform", "linux/arm64", "alpine:3.20"],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0, "拉 arm64 alpine 失败（需要网络）"
    if _has_local_content("alpine:3.20", TARGET_PLATFORM):
        # containerd 镜像存储按内容寻址：本机别的镜像引用着 alpine:3.20 的 linux/amd64 内容时，它一直在本机，这条用例的
        # 「本机没有 linux/amd64 的内容」前提就不成立（不强行删除：那会连带删掉别的镜像的内容）
        pytest.skip("本机的镜像存储里已有 alpine:3.20 的 linux/amd64 内容，「只拉了 arm64」的前提不成立")
    info = engine.inspect("alpine:3.20")
    assert info.exists and not info.matches_target_platform(), info
    if info.multi_platform:
        assert (info.os, info.architecture) == (None, None), info  # 索引形态：目标平台没有内容
    else:
        assert info.architecture == "arm64", info  # 单平台形态：就是 arm64
