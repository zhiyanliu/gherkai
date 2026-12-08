"""容器引擎口子（ADR 0038「容器引擎口子」）：worker 镜像交付碰容器引擎的**唯一落点**。

**只五个动词**：`inspect`（对打好 tag 的目标引用读存在、平台与镜像标注）/ `tag` / `login` / `push`（返回推上去的镜像的摘要）/ `pull`。
push-worker 与 `gherkai deploy` 的基础镜像同步之外，CLI / runtime / CDK 一概不碰容器引擎——口子收在这里，
将来 podman（子命令结构相同）或「免容器引擎的 registry 直拷」（ADR 0038 重议闸门）都只改本文件。

**当前只实现 docker**：`--container-engine` / env `GHERKAI_CONTAINER_ENGINE` 认得别的名字，但给别的名字
是以退出码 2 结束（`UnsupportedContainerEngine`），不是静默回落 docker——静默回落会让人以为自己在用 podman。

## 两条与 ADR 绑死的事实（别「优化」掉）

- **digest 只取自推送输出**：本机 `inspect` 报的摘要不证明仓库里有这份内容，也不一定是仓库收下的那一份（ADR 0038 实测项 6、13，
  被拒方案「digest 取自本机 `inspect`」）：overlay2 存储下 `.Id` 是配置对象的摘要、不是 `repo@sha256:` 要的 manifest 摘要；containerd
  镜像存储下 `tag` 到 ECR 引用之后就有该仓库的 `RepoDigests` 条目，从未推送也有；本地引用是多平台索引、本机只有 linux/amd64 一份内容
  时，推送之后本机报的仍是索引的摘要，仓库里这个 tag 指向的却是单平台 manifest。所以 `inspect` 不给摘要，`push` 从推送输出里取：只认
  恰好一行 `<tag>: digest: sha256:<64 位十六进制> size: <字节数>`，取不到即按推送失败（`PushDigestNotFound`）。推送输出原样转到
  使用者的标准错误：推送的进度是过程、不是命令的结果（ADR 0041 决策三「哪些是数据」）。使用者的标准错误是终端时容器引擎的标准输出
  接在伪终端上，显示与直接执行它相同（上传进度在原地改写）；不是终端时接管道。两种接法都从转给使用者的同一份输出里找结果行，伪终端
  下先去掉终端控制序列（ADR 0038「push-worker 流程」步 4）。`pull` 的层进度同样在标准错误上：容器引擎的标准输出直接接在本进程的
  标准错误上。
- **标注从目标引用读，多平台索引取 linux/amd64 那一份的视图**：调用方先 `tag` 再对目标引用 `inspect`，读到的就是将要推送的那一份
  （ADR 0038「镜像标注」段「读出」）；本地引用不存在时 `tag` 先失败（`LocalImageNotFound`）。

## 密码永不进 argv

`login` 一律 `--password-stdin`：argv 在同机任何进程的 `ps` 里可见，ECR 令牌 12 小时有效——够别人拿去推镜像。
"""
from __future__ import annotations

import codecs
import errno
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, field

# `--container-engine` 的 env 等价物（flag 优先）。名字与 flag 同源，见 `resolve_container_engine`。
CONTAINER_ENGINE_ENV = "GHERKAI_CONTAINER_ENGINE"
DEFAULT_CONTAINER_ENGINE = "docker"
# 当前实装的引擎全集。podman 子命令结构相同、接得进来，但**没实际运行过就不敢说支持**（ADR 0038 重议闸门）。
SUPPORTED_ENGINES = ("docker",)

# worker 镜像的目标平台（ADR 0038「架构」：固定 linux/amd64，模板 revision 的 runtimePlatform 为 X86_64）。
TARGET_OS = "linux"
TARGET_ARCH = "amd64"
TARGET_PLATFORM = f"{TARGET_OS}/{TARGET_ARCH}"

# 推送结果那一行（ADR 0038「push-worker 流程」步 4，实测项 13）：`<tag>: digest: sha256:<64 位十六进制> size: <字节数>`。
_PUSH_RESULT = re.compile(r"(?P<tag>\S+): digest: (?P<digest>sha256:[0-9a-f]{64}) size: [0-9]+")
# 终端控制序列（CSI 序列与两个字符的 ESC 序列）：伪终端下的推送输出带着它们，找结果行之前去掉
_TERMINAL_CONTROL = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b[@-Z\\-_]")
# 伪终端上读不到输出时，隔多久再读一次、再看一次容器引擎是否已结束（秒）
_PTY_IDLE_SECONDS = 0.05
# 本地没有某个引用时引擎报错里的那一句（`docker tag` 与 `docker image inspect` 相同，两种镜像存储下都是退出码 1）
_NO_SUCH_IMAGE = ("No such image", "no such image")


class ContainerError(Exception):
    """容器引擎侧的失败（**用户可修**：引擎没装、daemon 没起、镜像不存在、push 被拒……）。

    `str(exc)` 即给人看的整句；调用方按自己的退出码层决定退出码（push-worker 给退出码 2、deploy 四步给退出码 1）。
    """


class UnsupportedContainerEngine(ContainerError):
    """要求了本期未实装的容器引擎（ADR 0038：只 docker）。"""


class LocalImageNotFound(ContainerError):
    """`tag` 的源引用在本机不存在（引擎报 `No such image`）：调用方据此给「本地找不到镜像」的专属说明。"""


class PushDigestNotFound(ContainerError):
    """`push` 以 0 退出，但推送输出里没有恰好一行推送结果，取不到这次推上去的镜像的摘要（ADR 0038「push-worker 流程」步 4）。"""


@dataclass(frozen=True)
class ImageInfo:
    """`inspect` 的结果：在不在、什么平台、镜像标注。不带摘要（digest 只取自推送输出，见模块头）。

    `labels` 是镜像配置里的标注（`Config.Labels`，没有时为空），多平台索引时取目标平台那一份的视图（`multi_platform`）。
    """

    exists: bool
    os: str | None = None
    architecture: str | None = None
    labels: Mapping[str, str] = field(default_factory=dict)
    # 本地引用是多平台索引（containerd 镜像存储下 pull / buildx 多平台的产物）：`os` / `architecture` / `labels` 取自目标平台的视图——
    # 本机有 linux/amd64 的内容时是 linux / amd64，索引列了该平台却没有内容、或根本不含该平台时为 None（ADR 0038 步 2）。
    multi_platform: bool = False

    @property
    def platform(self) -> str:
        """`linux/amd64` 形态的人读串（未知段落写 `?`，用于报错文案）。"""
        return f"{self.os or '?'}/{self.architecture or '?'}"

    def matches_target_platform(self) -> bool:
        """是否 linux/amd64（ADR 0038 固定架构）。"""
        return self.os == TARGET_OS and self.architecture == TARGET_ARCH


def pushed_digest(output_lines, tag: str) -> str | None:
    """推送输出里推送结果那一行的摘要（`sha256:<hex>`）：恰好一行形如 `<tag>: digest: sha256:<64 位十六进制> size: <字节数>`、且
    `<tag>` 就是这次推送的 tag 时给出它；没有这样的一行或不止一行 → None。行首尾的空白不计。"""
    hits = [m for line in output_lines if (m := _PUSH_RESULT.fullmatch(line.strip())) and m.group("tag") == tag]
    return hits[0].group("digest") if len(hits) == 1 else None


def _labels_of(view: dict) -> dict[str, str]:
    labels = (view.get("Config") or {}).get("Labels")
    return {str(k): str(v) for k, v in labels.items()} if isinstance(labels, dict) else {}


class ContainerEngine:
    """docker CLI 的五动词薄壳（子进程调用；不用 SDK——多一个依赖、且 podman 的 SDK 结构不同）。

    `binary` 是可执行名/路径（测试可指向假脚本）。构造**不探活**（构造在参数解析期发生、探活要花时间且需要
    daemon）；探活是显式的 `probe()`——调用方在真要用之前调一次，把「引擎没装/daemon 没起」与「push 失败」
    两类错误分开报。
    """

    def __init__(self, name: str = DEFAULT_CONTAINER_ENGINE, *, binary: str | None = None) -> None:
        self.name = name
        self.binary = binary or name

    # ---- 探活 ----
    def probe(self) -> str | None:
        """引擎可用吗？可用 → None；不可用 → 给人看的一句（**不抛**，同 `cli.check_node` 的口径）。

        两级：PATH 上有没有这个可执行文件（`which`）→ daemon 通不通（`version --format '{{.Server.Version}}'`
        要连 daemon，`--version` 不连、探不出「装了但没起」）。
        """
        if shutil.which(self.binary) is None:
            return (f"找不到容器引擎 `{self.binary}`：push-worker 与 deploy 同步基础镜像都要用它推/拉。"
                    f"装好后重试。")
        try:
            out = subprocess.run([self.binary, "version", "--format", "{{.Server.Version}}"],
                                 capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.SubprocessError) as exc:
            return f"无法运行 `{self.binary} version`：{exc}"
        if out.returncode != 0:
            return (f"`{self.binary}` 在 PATH 上但连不上 daemon（退出码 {out.returncode}）："
                    f"{_tail(out.stderr) or _tail(out.stdout)}\n请先启动容器引擎的 daemon。")
        return None

    # ---- 五动词 ----
    def inspect(self, ref: str) -> ImageInfo:
        """本机镜像的存在 + 平台 + 镜像标注。镜像不存在 → `ImageInfo(exists=False)`（**不抛**：调用方给专属提示）。其余失败
        （daemon 挂了）→ `ContainerError`。不执行镜像。"""
        out = subprocess.run([self.binary, "image", "inspect", ref, "--format", "{{json .}}"],
                             capture_output=True, text=True)
        if out.returncode != 0:
            err = (out.stderr or "") + (out.stdout or "")
            if any(s in err for s in _NO_SUCH_IMAGE):
                return ImageInfo(exists=False)
            raise ContainerError(f"`{self.binary} image inspect {ref}` 失败（退出码 {out.returncode}）：{_tail(err)}")
        try:
            data = json.loads(out.stdout.strip().splitlines()[0])
        except (ValueError, IndexError) as exc:
            raise ContainerError(f"读不懂 `{self.binary} image inspect {ref}` 的输出：{exc}") from exc
        os_, arch = data.get("Os") or None, data.get("Architecture") or None
        if os_ is None and arch is None:
            # containerd 镜像存储（Docker 29 起新装的缺省，GitHub 托管 runner 亦然）下，本地引用若是多平台索引，顶层给的是**本机
            # 平台那一份**的视图：本机平台的内容在就有值，不在（如 amd64 主机只拉了 arm64、arm 主机只构建了 linux/amd64）就是空串、
            # `Descriptor` 是 index——不能据此说「平台未知」就拒，要问目标平台的视图：本机有 linux/amd64 的内容时视图给出 linux/amd64，
            # 两个镜像标注也从这一视图读；索引列了该平台却没拉取内容时视图仍为空；索引根本不含该平台时引擎报错（Docker 29.1.3 真机
            # 核过，ADR 0038 实测项 7）。旧的 overlay2 存储装不下索引、顶层字段恒有值，不会走到这里。
            os_, arch, labels = self._target_platform_view(ref)
            return ImageInfo(exists=True, os=os_, architecture=arch, labels=labels, multi_platform=True)
        return ImageInfo(exists=True, os=os_, architecture=arch, labels=_labels_of(data))

    def _target_platform_view(self, ref: str) -> tuple[str | None, str | None, dict[str, str]]:
        """多平台索引的目标平台视图（`inspect --platform linux/amd64`）：返回 (os, architecture, labels)，本机没有该平台的内容 →
        (None, None, {})。"""
        out = subprocess.run([self.binary, "image", "inspect", ref, "--format", "{{json .}}", "--platform", TARGET_PLATFORM],
                             capture_output=True, text=True)
        if out.returncode != 0:
            err = (out.stderr or "") + (out.stdout or "")
            if "does not provide the specified platform" in err or any(s in err for s in _NO_SUCH_IMAGE):
                return None, None, {}  # 索引不含目标平台：引擎按「找到了镜像但没有这个平台」报
            raise ContainerError(f"`{self.binary} image inspect {ref} --platform {TARGET_PLATFORM}` 失败（退出码 {out.returncode}）："
                                 f"{_tail(err)}")
        try:
            data = json.loads(out.stdout.strip().splitlines()[0])
        except (ValueError, IndexError) as exc:
            raise ContainerError(f"读不懂 `{self.binary} image inspect {ref} --platform {TARGET_PLATFORM}` 的输出：{exc}") from exc
        # 列了却没拉取内容时两字段仍为空串
        return data.get("Os") or None, data.get("Architecture") or None, _labels_of(data)

    def tag(self, src: str, dst: str) -> None:
        """把本地引用 `src` 打成 `dst`。`src` 在本机不存在 → `LocalImageNotFound`（引擎以退出码 1 结束、报 `No such image`，
        overlay2 与 containerd 两种镜像存储下相同）；其余失败 → `ContainerError`。"""
        argv = ["tag", src, dst]
        out = self._completed(argv)
        if out.returncode != 0:
            err = (out.stderr or "") + (out.stdout or "")
            if any(s in err for s in _NO_SUCH_IMAGE):
                raise LocalImageNotFound(f"本机没有镜像 {src}（`{self.binary} tag` 报：{_tail(err)}）")
            raise ContainerError(f"`{self.binary} {' '.join(argv)}` 失败（退出码 {out.returncode}）：{_tail(err)}")

    def login(self, registry: str, username: str, password: str) -> None:
        """登录 registry。**密码经 stdin**（`--password-stdin`）——绝不进 argv（见模块头）。"""
        self._run(["login", "--username", username, "--password-stdin", registry], stdin_text=password)

    def push(self, ref: str) -> str:
        """推送 `ref`（形如 `<仓库>:<tag>`），返回推上去的镜像的摘要（`sha256:<hex>`），取自推送输出（见模块头）。

        推送输出（容器引擎的两条流）原样转到使用者的标准错误，同时留下来找推送结果那一行（`pushed_digest`）：使用者的标准错误是终端时
        容器引擎的标准输出接在伪终端上，显示与直接执行它相同；不是终端时接管道，容器引擎这时只输出各层的状态行与结果行（见模块头）。
        两条流由两个线程转写，它们之间的先后不固定。以非零退出码结束 → `ContainerError`（带引擎报错的尾部）；以 0 退出而取不到摘要 →
        `PushDigestNotFound`。"""
        tag = ref.rpartition(":")[2]
        argv = ["push", ref]
        rc, out_lines, err_lines = self._tee_on_terminal(argv) if _output_goes_to_a_terminal() else self._tee(argv, keep_stdout=True)
        if rc != 0:
            raise ContainerError(self._failed(argv, rc, err_lines))
        digest = pushed_digest(out_lines, tag)
        if digest is None:
            raise PushDigestNotFound(
                f"`{self.binary} {' '.join(argv)}` 以 0 结束，但输出里没有恰好一行「{tag}: digest: sha256:<64 位十六进制> "
                f"size: <字节数>」形态的推送结果，没有从推送输出里取到这次推上去的镜像的摘要。")
        return digest

    def pull(self, ref: str, *, platform: str | None = None) -> None:
        """拉镜像（基础镜像同步用）。`platform` 给了就显式指定，避免在 arm Mac 上拉到 arm 变体。容器引擎的标准输出直接接在使用者的
        标准错误上（层进度是过程，见模块头），那是终端时层进度照常显示；失败时 `ContainerError` 带引擎报错的原话（尾部）。"""
        argv = ["pull", *(["--platform", platform] if platform else []), ref]
        rc, _out, err_lines = self._tee(argv, keep_stdout=False)
        if rc != 0:
            raise ContainerError(self._failed(argv, rc, err_lines))

    # ---- 内部 ----
    def _failed(self, argv: list[str], rc: int, err_lines: list[str]) -> str:
        """长命令失败的一句：哪条命令、退出码与引擎报错的原话（尾部）。"""
        detail = _tail("\n".join(err_lines))
        return f"`{self.binary} {' '.join(argv)}` 失败（退出码 {rc}）：{detail}"

    def _completed(self, argv: list[str], *, stdin_text: str | None = None) -> subprocess.CompletedProcess:
        try:
            return subprocess.run([self.binary, *argv], capture_output=True, text=True, input=stdin_text)
        except OSError as exc:
            raise ContainerError(f"无法启动 `{self.binary} {argv[0]}`：{exc}") from exc

    def _run(self, argv: list[str], *, stdin_text: str | None = None) -> str:
        """短命令：捕输出、失败即抛（**stderr 不直通**——login 的失败要能包进我们的文案里）。"""
        out = self._completed(argv, stdin_text=stdin_text)
        if out.returncode != 0:
            raise ContainerError(f"`{self.binary} {' '.join(argv)}` 失败（退出码 {out.returncode}）："
                                 f"{_tail(out.stderr) or _tail(out.stdout)}")
        return out.stdout or ""

    def _tee(self, argv: list[str], *, keep_stdout: bool) -> tuple[int, list[str], list[str]]:
        """长命令（push/pull）：容器引擎的标准错误逐行转到使用者的标准错误、同时留下（失败说明要带引擎的原话）；`keep_stdout` 时它的
        标准输出同样逐行转到使用者的标准错误、同时留下（push 在使用者的标准错误不是终端时经这里，要从中取推送结果），否则它的标准输出
        直接接在使用者的标准错误上（pull 的层进度，那是终端时照常显示）。返回 (退出码, 标准输出各行, 标准错误各行)。标准错误在另一个
        线程里读：两条管道都由本进程读时，只读一条会让另一条写满、子进程停住。"""
        stderr = sys.stderr
        if not keep_stdout:
            stderr.flush()   # 容器引擎直接写这个描述符：先写出缓冲着的文字，标准错误上的先后才与写出的先后相同
        try:
            proc = subprocess.Popen([self.binary, *argv], stdout=subprocess.PIPE if keep_stdout else stderr,
                                    stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
        except OSError as exc:
            raise ContainerError(f"无法启动 `{self.binary} {argv[0]}`：{exc}") from exc
        err_lines: list[str] = []
        reader = threading.Thread(target=_copy_lines, args=(proc.stderr, stderr, err_lines), daemon=True)
        reader.start()
        out_lines: list[str] = []
        if keep_stdout:
            _copy_lines(proc.stdout, stderr, out_lines)
        rc = proc.wait()
        reader.join()
        return rc, out_lines, err_lines


    def _tee_on_terminal(self, argv: list[str]) -> tuple[int, list[str], list[str]]:
        """长命令的标准输出接在伪终端上：容器引擎照在终端里那样输出（上传进度在原地改写），原样转到使用者的标准错误、同时留下。返回的
        形态同 `_tee`；标准输出各行是去掉终端控制序列之后按回车与换行切开的。它的标准错误照旧经管道逐行转到使用者的标准错误。容器引擎
        只是标准输出换成了伪终端，仍在使用者终端的前台进程组里，中断键照常到达它。

        本进程一直留着伪终端的从属端，直到容器引擎已结束、主端上此刻也读不出输出才关：使用者的终端读得慢时，转写停在往它写的那一步，
        容器引擎写出的结果行还在伪终端里；这时容器引擎结束、从属端若已全部关闭，macOS 会丢掉主端上还没有读出的输出，摘要就取不到了。
        读的一方因此不靠主端读到结束来停：主端设成非阻塞，有输出就读，读不到且容器引擎已结束则停（它的后代还留着从属端时同样在这里
        停）。不用 select 等主端可读：它只收编号小于 1024 的描述符。"""
        import pty

        master, slave = pty.openpty()
        os.set_blocking(master, False)
        try:
            _copy_window_size(slave)
            proc = subprocess.Popen([self.binary, *argv], stdout=slave, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                                    errors="replace")
        except OSError as exc:
            os.close(master)
            os.close(slave)
            raise ContainerError(f"无法启动 `{self.binary} {argv[0]}`：{exc}") from exc
        stderr = sys.stderr
        err_lines: list[str] = []
        reader = threading.Thread(target=_copy_lines, args=(proc.stderr, stderr, err_lines), daemon=True)
        reader.start()
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        shown: list[str] = []
        try:
            while True:
                # 先判定容器引擎是否已结束、再读主端：判定为已结束时它写出的都已在伪终端里，此后读不到即是读完了
                ended = proc.poll() is not None
                try:
                    chunk = os.read(master, 65536)
                except BlockingIOError:  # 主端上此刻没有输出
                    if ended:
                        break
                    time.sleep(_PTY_IDLE_SECONDS)
                    continue
                except OSError as exc:  # 从属端由本进程留着，照理读不到这一种；Linux 上从属端都关闭之后读主端报 EIO
                    if exc.errno != errno.EIO:
                        raise
                    break
                if not chunk:  # 同上：主端读到结束
                    break
                text = decoder.decode(chunk)
                stderr.write(text)
                stderr.flush()
                shown.append(text)
        finally:
            os.close(master)
            os.close(slave)
        rc = proc.wait()
        reader.join()
        plain = _TERMINAL_CONTROL.sub("", "".join(shown))
        return rc, [line for line in re.split(r"[\r\n]+", plain) if line], err_lines


def _output_goes_to_a_terminal() -> bool:
    """推送输出要不要接伪终端：推送输出转去的使用者的标准错误是终端，且这个平台有伪终端。"""
    try:
        import pty  # noqa: F401（只为确认这个平台有伪终端）
        return sys.stderr.isatty()
    except (ImportError, AttributeError, ValueError):
        return False


def _copy_window_size(slave: int) -> None:
    """把使用者终端的行列数交给伪终端（容器引擎按它排进度条）：取自推送输出转去的标准错误；取不到时用伪终端的缺省。"""
    try:
        import fcntl
        import termios

        fcntl.ioctl(slave, termios.TIOCSWINSZ, fcntl.ioctl(sys.stderr.fileno(), termios.TIOCGWINSZ, b"\0" * 8))
    except (ImportError, OSError, ValueError, AttributeError):
        pass


def _copy_lines(stream, sink, kept: list[str]) -> None:
    """把子进程的一条输出逐行转写到 `sink`、同时留进 `kept`（去掉行尾换行）。"""
    for line in stream:
        sink.write(line)
        sink.flush()
        kept.append(line.rstrip("\r\n"))
    stream.close()


def resolve_container_engine(requested: str | None = None) -> ContainerEngine:
    """选容器引擎：`--container-engine` > env `GHERKAI_CONTAINER_ENGINE` > `docker`。

    未实装的名字 → `UnsupportedContainerEngine`（调用方以退出码 2 结束）。**不静默回落 docker**：给了 `--container-engine
    podman` 却运行 docker，用户会以为自己验过 podman 路径（ADR 0038 只实现 docker）。
    """
    name = (requested or os.environ.get(CONTAINER_ENGINE_ENV) or DEFAULT_CONTAINER_ENGINE).strip()
    if name not in SUPPORTED_ENGINES:
        raise UnsupportedContainerEngine(
            f"容器引擎 `{name}` 未实装，当前支持：{'/'.join(SUPPORTED_ENGINES)}。"
            f"podman 等 docker 兼容引擎尚未支持；需要的话请提 issue。"
        )
    return ContainerEngine(name)


def _tail(text: str | None, limit: int = 600) -> str:
    """报错里带的引擎输出：去空白 + 只留尾部（docker 的失败原因在最后几行，前面全是层进度）。"""
    s = (text or "").strip()
    return s if len(s) <= limit else "…" + s[-limit:]
