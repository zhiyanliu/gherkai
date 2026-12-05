"""用例从使用者所用的入口进入、取回整份出口的共用辅助：各包的测试都用这一份。

点名情形的用例要从使用者所用的入口进入，把出口整份与测试里写出的期望相比（docs/ai-eng/peer-review.md 第一节「代码关口」条）。这里给出
各种入口的取法，使一条用例写成一次整份相等：

- 命令行（部署命令同此）：`cli_exit(capsys, argv) == Exit(退出码, 标准输出, 标准错误)`；--json 的标准输出经 `json_doc` 读成值再比。
  本机的发行版本由 `installed_as` 定在包元数据这一层。
- Lambda：`lambda_exit(capsys, handler, event, None) == LambdaExit(返回值或 Raised, 标准输出各行, 标准错误各行, 日志记录)`。
- 公开函数：`outcome(fn, *args) == 返回值`，或 `== Raised(异常类型, 整句)`。
- Nova Act 的 worker 子进程：`novaact_worker_exit(*args, stdin=..., env=...) == WorkerExit(退出码, 标准输出, 标准错误)`；Midscene 的
  worker 在它自己的测试里取，见 engines/midscene/testing/worker-exit.mts。
- 调用的边界：`aws_requests(monkeypatch)` 记下经 botocore 发出的每一个请求，`opened_files(目录)` 记下那个目录之下每一次文件的打开，
  用例把整份序列与写出的期望相比。
- 人读输出里的表格与树：`parse_output(out) == [行, Table(表头, 各行), Tree(节点), …]`；只比单元格与节点的文字，不比空格数、框线与
  引导线字符（ADR 0047 的测试约定）。

别的包的测试经 `sys.path` 导入这个文件（与 `_doc_rules.py` 的复用方式相同），例如 deploy_aws/tests 下：

    REPO = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(REPO / "cli" / "tests"))
    from _exits import cli_exit, Exit  # noqa: E402

模块顶层只依赖标准库：各个包的依赖在用到它的函数里导入，core 与 runtime 的测试导入这个文件时不会连带导入 CLI。
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import subprocess
import sys
import threading
from typing import Any, Callable, Mapping, NamedTuple, Sequence
from urllib.parse import unquote, urlsplit

__all__ = [
    "Exit", "cli_exit", "installed_as", "Raised", "outcome", "Logged", "LambdaExit", "lambda_exit", "WorkerExit", "worker_env",
    "process_exit", "novaact_worker_exit", "json_lines", "json_doc", "AwsRequest", "aws_requests", "FileOpen", "opened_files", "Table",
    "Tree", "FoldedCell", "parse_table", "parse_tree", "parse_output",
]


# ── 命令行 ────────────────────────────────────────────────────────────────────

class Exit(NamedTuple):
    """命令行的整份出口：退出码、整个标准输出、整个标准错误。"""
    code: int
    out: str
    err: str


def _exit_status(value: object) -> tuple[int, str]:
    """`sys.exit(value)` 在真实进程里的结果：(退出码, 另写到标准错误的文字)。None 是 0，整数原样，其余写出它的文字、以 1 退出。"""
    if value is None:
        return 0, ""
    if isinstance(value, int):
        return int(value), ""
    return 1, f"{value}\n"


class _LastResortStderr(logging.Handler):
    """在测试进程里重现真实 CLI 进程的 `logging.lastResort`：真实进程没有配置任何日志处理器，WARNING 及以上的记录在沿 logger 链找不到
    处理器时由它写到当时的标准错误（只写消息，带异常时接着写回溯）。测试进程的根 logger 上有 pytest 的处理器，lastResort 不再生效，
    这些行就到不了 capsys，所以在 main 执行期间挂在根 logger 上补写。链上（根以外）已有处理器的记录在真实进程里由那些处理器处理
    （例如 botocore 自己挂的空处理器），这里同样不写。"""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.setFormatter(logging.Formatter("%(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        logger: logging.Logger | None = logging.getLogger(record.name)
        while logger is not None and logger is not logging.root:
            if logger.handlers:
                return
            logger = logger.parent if logger.propagate else None
        sys.stderr.write(self.format(record) + "\n")


@contextlib.contextmanager
def _handler_on_root(handler: logging.Handler):
    logging.root.addHandler(handler)
    try:
        yield handler
    finally:
        logging.root.removeHandler(handler)


def cli_exit(capture, argv: Sequence[str]) -> Exit:
    """从命令行的 main 进入执行一次 `gherkai <argv>`，取回整份出口。

    `capture` 是 pytest 的 capsys（或 capfd：命令起的子进程直接写继承来的描述符时用它）。调用之前已捕获的输出属于准备阶段，先读掉、
    不计入。main 的返回值与它抛出的 SystemExit（argparse 报错与 --help 以它结束）按真实进程 `sys.exit(main())` 的规则折成退出码；
    别的异常照常抛出，用例因此失败。执行期间按真实进程的规则补写 WARNING 及以上的日志记录（`_LastResortStderr`），它们是使用者在
    终端上看得到的标准错误。部署命令同样从这里进入：`cli_exit(capsys, ["deploy", "--prefix", "vfy-", ...])` 经 main 加载已安装的部署
    provider。

    例：`assert cli_exit(capsys, ["status", "r1", "--report-dir", str(reports)]) == Exit(2, "", "run r1 的……\\n")`
    """
    import gherkai_cli.__main__ as cli_main

    capture.readouterr()
    with _handler_on_root(_LastResortStderr()):
        try:
            returned: object = cli_main.main(list(argv))
        except SystemExit as exc:
            returned = exc.code
    code, extra = _exit_status(returned)
    cap = capture.readouterr()
    return Exit(code, cap.out, cap.err + extra)


def installed_as(monkeypatch, release: str | None) -> None:
    """把本机 gherkai 的发行版本定为 release，定在包元数据这一层：`importlib.metadata.version("gherkai")` 返回 release；release 为 None
    时它抛出 PackageNotFoundError，即 gherkai 没有装成包。CLI 读自身版本的那一层（`_installed_version`）照常执行，取不到时显示什么、写下
    什么由它决定，用例因此观察得到；别的包的版本照旧取真实的值。

    例：`installed_as(monkeypatch, None)` 之后 `cli_exit(capsys, ["list-runs", "--json"])` 的顶层 cli_version 是 null。
    """
    import importlib.metadata as metadata

    real = metadata.version

    def version(name: str) -> str:
        if name != "gherkai":
            return real(name)
        if release is None:
            raise metadata.PackageNotFoundError(name)
        return release

    monkeypatch.setattr(metadata, "version", version)


# ── 公开函数与 Lambda ────────────────────────────────────────────────────────

class Raised(NamedTuple):
    """一次调用抛出的异常：确切的类型与 str(异常) 的整句。与期望相等要求类型相同（不是子类）、整句相等。"""
    type: type
    message: str


def outcome(call: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """调用一次，返回它的返回值；抛出 Exception 时返回 `Raised(类型, 整句)`。pytest.fail 一类的 BaseException 照常抛出。

    例：`assert outcome(parse_version, "2.0") == Raised(ValueError, "协议版本 2.0 不是整数")`
    """
    try:
        return call(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001 —— 异常本身就是要比对的出口
        return Raised(type(exc), str(exc))


class Logged(NamedTuple):
    """一条日志记录：级别名、消息（已代入参数），带异常时是那个异常的 `Raised`，否则 None。"""
    level: str
    message: str
    exc: Raised | None


class _LambdaLog(logging.Handler):
    """收下这次调用里到达根 logger、级别在 WARNING 及以上的记录。Lambda 的 Python 运行时在根 logger 上挂自己的处理器、级别保持缺省的
    WARNING，所以各 logger 传上来的这些记录都进日志；日志行里的时刻、请求标识与回溯的文件位置每次不同，这里按要素记下。"""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.records: list[Logged] = []

    def emit(self, record: logging.LogRecord) -> None:
        exc = None
        if record.exc_info and record.exc_info[1] is not None:
            exc = Raised(type(record.exc_info[1]), str(record.exc_info[1]))
        self.records.append(Logged(record.levelname, record.getMessage(), exc))


class LambdaExit(NamedTuple):
    """一次 handler 调用的整份出口：返回值（抛出时是 `Raised`）、标准输出的各行、标准错误的各行、日志记录。"""
    value: Any
    out: list[str]
    err: list[str]
    logged: list[Logged]


def _lines(text: str) -> list[str]:
    """按换行符切成行：只认 \\n（不认 \\r、U+2028 这类 splitlines 也当行尾的字符）；末尾的换行只结束最后一行，不另算一行空行。"""
    if not text:
        return []
    return (text[:-1] if text.endswith("\n") else text).split("\n")


def lambda_exit(capture, handler: Callable[..., Any], *args: Any, **kwargs: Any) -> LambdaExit:
    """调用一次 Lambda handler（或用例包好的零参数入口），取回这一次调用的整份出口。

    `capture` 是 capsys 或 capfd；调用之前已捕获的输出先读掉、不计入。handler 抛出 Exception 时返回值记为 `Raised`（Lambda 把它当这次
    调用失败）。标准输出与标准错误按 \\n 切成行，不筛行、不去空行。

    例：`assert lambda_exit(capsys, reconciler.handler, {"Records": [rec]}, None) == LambdaExit({"ok": True, "runs": ["run-1"]},
    ["skip: run run-1 的……"], [], [])`
    """
    capture.readouterr()
    with _handler_on_root(_LambdaLog()) as log:
        value = outcome(handler, *args, **kwargs)
    cap = capture.readouterr()
    return LambdaExit(value, _lines(cap.out), _lines(cap.err), list(log.records))


# ── worker 子进程 ────────────────────────────────────────────────────────────

class WorkerExit(NamedTuple):
    """真实子进程的整份出口：退出码（被信号结束时是负的信号号）、标准输出全文、标准错误全文（都按 UTF-8 严格解码）。"""
    code: int
    out: str
    err: str


# 起 worker 子进程时从测试进程继承的环境变量：解释器与模块的位置、语言与临时目录。其余（AWS 凭证、区域、RUN_ID……）由用例显式给出，
# 结果不随执行测试的机器上设了什么而变
_INHERITED_ENV = ("PATH", "PYTHONPATH", "PYTHONHOME", "HOME", "TMPDIR", "LANG", "LC_ALL", "SYSTEMROOT", "VIRTUAL_ENV")


def worker_env(**extra: str | None) -> dict[str, str]:
    """起 worker 子进程用的环境：只继承 `_INHERITED_ENV`，关掉 EC2 实例元数据的凭证查询（不连网络），再加上 extra；extra 里值为
    None 的键去掉。

    例：`worker_env(RUN_ID="run-1", AWS_REGION="us-east-1", HOME=str(tmp_path))`
    """
    env = {k: v for k, v in os.environ.items() if k in _INHERITED_ENV}
    env["AWS_EC2_METADATA_DISABLED"] = "true"
    for k, v in extra.items():
        if v is None:
            env.pop(k, None)
        else:
            env[k] = v
    return env


def process_exit(cmd: Sequence[str], *, stdin: bytes | str | None = None, env: Mapping[str, str] | None = None,
                 cwd: str | os.PathLike | None = None, timeout: float = 120) -> WorkerExit:
    """起一个真实子进程执行 cmd，取回整份出口。stdin 为 None 时接 /dev/null（读到的是空输入），字符串按 UTF-8 编码；env 为 None 时用
    `worker_env()`。超过 timeout 秒没有结束即抛出 subprocess.TimeoutExpired（子进程被结束）。"""
    data = stdin.encode("utf-8") if isinstance(stdin, str) else stdin
    proc = subprocess.run(list(cmd), input=data, stdin=subprocess.DEVNULL if data is None else None, capture_output=True,
                          env=dict(worker_env() if env is None else env), cwd=cwd, timeout=timeout)
    return WorkerExit(proc.returncode, proc.stdout.decode("utf-8"), proc.stderr.decode("utf-8"))


def novaact_worker_exit(*args: str, stdin: bytes | str | None = None, env: Mapping[str, str] | None = None,
                        cwd: str | os.PathLike | None = None, timeout: float = 120) -> WorkerExit:
    """以真实子进程执行 Nova Act 的 worker（`python -m gherkai_worker_novaact <args>`，与 CLI 起它的入口相同），取回整份出口。stdin、env、
    cwd 与超时同 `process_exit`。不设 EVENTS_FD 时事件写到标准输出，可以交给 `json_lines` 逐行读。

    例：`assert novaact_worker_exit(stdin=b"") == WorkerExit(0, '{"type": "scope_done", ...}\\n', "worker: precheck failed — …\\n")`
    """
    return process_exit([sys.executable, "-m", "gherkai_worker_novaact", *args], stdin=stdin, env=env, cwd=cwd, timeout=timeout)


def _reject_constant(name: str) -> None:
    raise ValueError(f"标准 JSON 里没有 {name}")


def _without_repeated_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """读 JSON 对象时拒绝重复的键：`json.loads` 对重复的键取后一个值，别的读法可能取前一个，同一份文本读出的值就不唯一。"""
    keys = [key for key, _ in pairs]
    repeated = sorted({key for key in keys if keys.count(key) > 1})
    if repeated:
        raise ValueError(f"同一个对象里的键重复出现：{repeated}")
    return dict(pairs)


def _strict_json(text: str) -> Any:
    return json.loads(text, object_pairs_hook=_without_repeated_keys, parse_constant=_reject_constant)


def json_lines(text: str) -> list[Any]:
    """把一段逐行写 JSON 的输出（事件、自述）读成值的列表：每一行都要是一个完整的标准 JSON 值，空行、不是 JSON 的行、对象里重复的键与
    没有以换行结尾的末行都抛出 ValueError（不跳过）。

    例：`assert json_lines(exit.out) == [{"type": "scope_done", "scopeId": "unknown", ...}]`
    """
    if text and not text.endswith("\n"):
        raise ValueError(f"输出的末行没有以换行结尾：{text[-200:]!r}")
    values = []
    for i, line in enumerate(_lines(text), 1):
        try:
            values.append(_strict_json(line))
        except ValueError as exc:
            raise ValueError(f"第 {i} 行不是一个完整的 JSON 值（{exc}）：{line!r}") from None
    return values


# ── 命令 --json 的标准输出 ────────────────────────────────────────────────────

def json_doc(text: str) -> Any:
    """把命令 --json 的整个标准输出读成一个值，并核对这份输出恰是这个值按 CLI 的写法写出的文本：CLI 以
    `print(json.dumps(文档, ensure_ascii=False, indent=2))` 写出，即两格缩进、非 ASCII 字符原样、末尾一个换行。不是恰好一个标准 JSON
    文档（两份文档相接、含 NaN 一类字面量、同一个对象里重复的键），或与这样写出的文本不逐字相等（文档前后多出的空白或空行、另一种缩进
    或转义），都抛出 ValueError。

    返回的值交给用例与写出的期望相比（要连同类型比的再经各文件的 `_typed`）。对象里键的先后不在比较之内：JSON 对象的成员没有先后之分，
    读 --json 的一方按键取值；其余每一个字符都由读出的值与上面的写法确定，所以整份标准输出除键序之外都在比较之内。

    例：`assert (got.code, json_doc(got.out), got.err) == (0, {"run_id": "r1", ...}, "")`
    """
    try:
        value = _strict_json(text)
    except ValueError as exc:
        raise ValueError(f"标准输出不是一个标准 JSON 文档（{exc}）：{text[:200]!r}") from None
    written = json.dumps(value, ensure_ascii=False, indent=2) + "\n"
    if text != written:
        at = next((i for i, (a, b) in enumerate(zip(text, written)) if a != b), min(len(text), len(written)))
        raise ValueError(f"标准输出与读出的文档按 CLI 的写法写出的文本在第 {at} 个字符处开始不同："
                         f"{text[max(0, at - 40):at + 40]!r} 对 {written[max(0, at - 40):at + 40]!r}")
    return value


# ── 调用的边界：发出的请求与文件的打开 ────────────────────────────────────────

class AwsRequest(NamedTuple):
    """经 botocore 发出的一个请求：服务名、操作名、请求参数。"""
    service: str
    operation: str
    params: dict


def aws_requests(monkeypatch) -> list[AwsRequest]:
    """从这一刻起记下测试进程经 botocore 发出的每一个请求，按发出的先后；moto 与替身端点上的请求同样经过这一层，各种客户端（资源层的
    Table、直接用 client、分页器）都在这里汇合。返回的列表随请求增长，用例取整份序列比对、不筛请求；比对之前另读记录的那几次请求同样
    会记进来，所以先取下要比的那一段（`list(requests)`）再读记录。

    例：`requests = aws_requests(monkeypatch)` …… `assert requests == [AwsRequest("dynamodb", "GetItem", {"TableName": …, …})]`
    """
    import botocore.client

    requests: list[AwsRequest] = []
    real = botocore.client.BaseClient._make_api_call

    def _make_api_call(client, operation_name, api_params):
        requests.append(AwsRequest(client.meta.service_model.service_name, operation_name, dict(api_params)))
        return real(client, operation_name, api_params)

    monkeypatch.setattr(botocore.client.BaseClient, "_make_api_call", _make_api_call)
    return requests


class FileOpen(NamedTuple):
    """一次文件的打开：相对于观察的目录的路径（POSIX 写法），与打开的方式：内建 open 与 io.open 是审计事件给出的 r、w、a、x、r+、w+、
    a+（不分二进制与文本）；os.open 按读写标志折成 r、w、r+；SQLite 的连接写 sqlite，经 URI 连接时接上 URI 的查询串（如
    sqlite?mode=ro）。"""
    path: str
    access: str


_OPEN_RECORDERS: list[tuple[str, list[FileOpen]]] = []
_AUDIT_HOOK_ADDED = False
_IN_HOOK = threading.local()  # 钩子自己引起的打开（解析路径时）不再进钩子


def _access_of(mode: object, flags: object) -> str:
    if isinstance(mode, str):
        return mode
    acc = (flags if isinstance(flags, int) else 0) & os.O_ACCMODE
    return {os.O_RDONLY: "r", os.O_WRONLY: "w"}.get(acc, "r+")


def _audit(event: str, args: tuple) -> None:
    """进程级的审计钩子（加上之后去不掉）：只在有 `opened_files` 正在观察时记录，否则什么也不做。"""
    if not _OPEN_RECORDERS or event not in ("open", "sqlite3.connect") or getattr(_IN_HOOK, "active", False):
        return
    _IN_HOOK.active = True
    try:
        if event == "open":
            target, access = args[0], _access_of(args[1], args[2])
        else:
            target, access = args[0], "sqlite"
            if isinstance(target, str) and target.startswith("file:"):
                parts = urlsplit(target)
                target, access = unquote(parts.path), "sqlite" + (f"?{parts.query}" if parts.query else "")
        if isinstance(target, int):
            return  # 按描述符打开（os.fdopen）不是一次新的打开
        full = os.path.realpath(os.fsdecode(target))
        for root, opens in _OPEN_RECORDERS:
            if full == root or full.startswith(root + os.sep):
                opens.append(FileOpen(os.path.relpath(full, root).replace(os.sep, "/"), access))
    except Exception:  # noqa: BLE001 —— 审计钩子里的异常会冒到被观察的那次打开上，记不下的这一次不记
        return
    finally:
        _IN_HOOK.active = False


@contextlib.contextmanager
def opened_files(root: str | os.PathLike):
    """在 with 块里记下 root 之下每一次文件的打开（内建 open、io.open、os.open，与 SQLite 的连接），按打开的先后；经审计事件观察，
    C 扩展里的打开同样记到（SQLite 连接之后在它自己内部打开的日志与共享内存文件不记）。所有线程里的打开都算。

    例：`with opened_files(reports) as opens: got = cli_exit(capsys, [...])` …… `assert opens == [FileOpen("r1/run_meta.json", "r")]`
    """
    global _AUDIT_HOOK_ADDED
    if not _AUDIT_HOOK_ADDED:
        sys.addaudithook(_audit)
        _AUDIT_HOOK_ADDED = True
    entry: tuple[str, list[FileOpen]] = (os.path.realpath(root), [])
    _OPEN_RECORDERS.append(entry)
    try:
        yield entry[1]
    finally:
        _OPEN_RECORDERS.remove(entry)


# ── 表格与树 ──────────────────────────────────────────────────────────────────

class Table(NamedTuple):
    """一张表的内容：表头各格与每一行的各格，都是格里的文字。"""
    header: list[str]
    rows: list[list[str]]


class Tree(NamedTuple):
    """一棵树的内容：先序排列的节点，每个是 (层级, 标签文字)，根是第 0 层。"""
    nodes: list[tuple[int, str]]


_ANSI = re.compile(r"\x1b\[")
_GUIDES = ("│   ", "    ")      # 节点下方的竖线与空白，各占 4 格
_BRANCHES = ("├── ", "└── ")    # 引出一个节点


def _check_plain(text: str) -> None:
    if _ANSI.search(text):
        raise ValueError("输出里有 ANSI 转义序列：解析之前先关掉颜色（测试夹具固定关色）")


def _cell_size(ch: str) -> int:
    from rich.cells import get_character_cell_size

    return get_character_cell_size(ch)


def _columns_of(border: str, left: str, mid: str, right: str) -> list[int]:
    """一条横线（上框、表头下的分隔线、下框）里竖线所在的位置（按格计）。框线字符都占一格。"""
    if not (border.startswith(left) and border.endswith(right)) or set(border[1:-1]) - {"─", mid}:
        raise ValueError(f"不是表格的框线：{border!r}")
    return [i for i, ch in enumerate(border) if ch in (left, mid, right)]


def _split_row_line(line: str, columns: list[int]) -> list[str]:
    """表格的一行文字按竖线的位置（按格计）切成各格，去掉每格两侧各一格的留白与行尾的补白。竖线不在框线对应的位置即抛出
    ValueError（格里的文字本身含竖线时也照得出来）。"""
    cells: list[str] = []
    pos, current = 0, ""
    expect = iter(columns)
    border = next(expect)
    for ch in line:
        if pos == border:
            if ch != "│":
                raise ValueError(f"第 {pos} 格应是竖线：{line!r}")
            if pos != columns[0]:
                if not (current.startswith(" ") and current.endswith(" ")):
                    raise ValueError(f"格的两侧缺留白：{line!r}")
                cells.append(current[1:].rstrip(" "))
            current = ""
            border = next(expect, -1)
        elif pos > border >= 0:
            raise ValueError(f"一个宽字符跨过了竖线：{line!r}")
        else:
            current += ch
        pos += _cell_size(ch)
    if border != -1 or current:
        raise ValueError(f"行的宽度与框线不同：{line!r}")
    return cells


def _fold_separator(before: str, after: str, width: int) -> str:
    """一格里折行处原本是什么：按 rich 的折行规则（先在空白处换行，一个词比列宽还长才在词中折断）推回。`before` 是折行处之前那一行
    （已去掉行尾空白），`after` 是之后那一行，`width` 是这一列能放文字的宽度。"""
    from rich.cells import cell_len

    if not after:
        return "\n"
    if not re.search(r"\s", before) and cell_len(before) + _cell_size(after[0]) > width:
        return ""                                           # 一个长词在列宽处折断
    first_word = re.match(r"\S*", after).group(0)
    if cell_len(before) + 1 + cell_len(first_word) > width:
        return " "                                          # 在空白处换行：下一个词接在空格之后放不下
    return "\n"                                             # 放得下而另起一行：格里原有的换行


def _refold(text: str, width: int) -> list[str]:
    """一段文字放进能放 width 格文字的列里、按 textui 折行列的设置（rich 的 fold）折成的各行，去掉行尾空白。"""
    import io

    from rich.console import Console
    from rich.text import Text

    console = Console(file=io.StringIO(), width=max(width, 1), color_system=None, highlight=False, markup=False, emoji=False)
    return [line.plain.rstrip(" ") for line in Text(text).wrap(console, width, overflow="fold")]


class FoldedCell(str):
    """折过行的列里的一格。字符串的值是按 `_fold_separator` 推回的一种读法；与一个字符串比较时，那个字符串放进同样宽的列里折出同样的
    各行即算相等：渲染之后看不出差别的几种写法（词恰好占满一行而后接空格，与没有空格的长词折断；原有的换行恰在折行也会断开的位置，与
    那里的空格）都与它相等，看得出差别的不等。"""

    fragments: tuple[str, ...]
    width: int

    def __new__(cls, fragments: list[str], width: int) -> "FoldedCell":
        text = fragments[0]
        for before, after in zip(fragments, fragments[1:]):
            text += _fold_separator(before, after, width) + after
        if _refold(text, width) != fragments:
            raise ValueError(f"折行的格推不回原文：{fragments!r}")
        cell = super().__new__(cls, text)
        cell.fragments, cell.width = tuple(fragments), width
        return cell

    def __eq__(self, other: object) -> bool:
        if isinstance(other, FoldedCell):
            return (self.fragments, self.width) == (other.fragments, other.width)
        if isinstance(other, str):
            return tuple(_refold(other, self.width)) == self.fragments
        return NotImplemented

    def __ne__(self, other: object) -> bool:
        equal = self.__eq__(other)
        return equal if equal is NotImplemented else not equal

    __hash__ = str.__hash__


def _merge_cell(fragments: list[str], width: int, folded: bool) -> str:
    while len(fragments) > 1 and fragments[-1] == "":
        fragments = fragments[:-1]                          # 同一行别的格更高时，这一格下方的补白
    if not fragments:
        return ""
    if not folded:
        return "\n".join(fragments)
    return FoldedCell(fragments, width)


def _table_from_lines(lines: list[str], folded: Sequence[int]) -> Table:
    if len(lines) < 3:
        raise ValueError(f"不是表格：{lines!r}")
    columns = _columns_of(lines[0], "╭", "┬", "╮")
    widths = [right - left - 3 for left, right in zip(columns, columns[1:])]  # 去掉竖线自己与两侧各一格的留白
    try:
        sep = next(i for i, ln in enumerate(lines) if ln.startswith("├"))
    except StopIteration:
        raise ValueError("表格没有表头下的分隔线") from None
    if _columns_of(lines[sep], "├", "┼", "┤") != columns or _columns_of(lines[-1], "╰", "┴", "╯") != columns:
        raise ValueError("表格的几条框线不对齐")

    def merge(group: list[list[str]]) -> list[str]:
        return [_merge_cell([cells[i] for cells in group], widths[i], i in folded) for i in range(len(widths))]

    header = merge([_split_row_line(ln, columns) for ln in lines[1:sep]])
    rows: list[list[list[str]]] = []
    for ln in lines[sep + 1:-1]:
        cells = _split_row_line(ln, columns)
        if cells[0]:
            rows.append([cells])
        elif rows:
            rows[-1].append(cells)                          # 第一格空着：上一行的格在这里折到了下一行
        else:
            raise ValueError(f"表格的第一行第一格是空的：{ln!r}")
    return Table(header, [merge(group) for group in rows])


def parse_table(text: str, *, folded: Sequence[int] = ()) -> Table:
    """把 `textui.render_table` 渲染出的一张表解析成 `Table(表头各格, 各行各格)`：只取格里的文字，不看空格数与框线。

    一格占几行时合回一格：不在 `folded` 里的列，各行之间以换行连接（格里的文字本身带换行；标准输出不是终端时表不折行，测试里渲染的
    表都是这样）。`folded` 列出按终端宽度在格内折过行的列（render_table 的 wrap 里、且这张表确实比它不折行时窄），这些列的格是
    `FoldedCell`：长词在列宽处折断的接回，在空白处换的行补回一个空格，放得下而另起的行是原有的换行；与期望的字符串比较时，期望放进
    同样宽的列里折出同样的各行即算相等（折行之后渲染相同的几种写法从输出里分不出来，见 FoldedCell）。

    前提：每一行的第一格只占一行且不空（各渲染点的第一列都是不折行的标识列），第一格空着的一行是上一行的格折下来的。表格之外不能有
    别的行；末尾可以带一个换行。不是这个形态的文字抛出 ValueError。

    例：`assert parse_table(render_table(["a", "b"], [["x", None]])) == Table(["a", "b"], [["x", "-"]])`
    """
    _check_plain(text)
    return _table_from_lines(_lines(text), folded)


def _tree_from_lines(lines: list[str]) -> Tree:
    if not lines or lines[0].startswith(_GUIDES + _BRANCHES):
        raise ValueError(f"不是一棵树：{lines[:3]!r}")
    nodes: list[list] = [[0, lines[0]]]
    for line in lines[1:]:
        pos = 0
        while line.startswith(_GUIDES, pos):
            pos += 4
        depth = nodes[-1][0]
        if line.startswith(_BRANCHES, pos):
            if pos // 4 + 1 > depth + 1:
                raise ValueError(f"节点比上一个节点深了不止一层：{line!r}")
            nodes.append([pos // 4 + 1, line[pos + 4:]])
        elif all(line[4 * k:4 * k + 4] in _GUIDES for k in range(depth)):
            nodes[-1][1] += "\n" + line[4 * depth:]       # 多行标签的续行：对齐到标签起点
        else:
            raise ValueError(f"不是树的一行：{line!r}")
    return Tree([(depth, label) for depth, label in nodes])


def parse_tree(text: str) -> Tree:
    """把 `textui.render_tree` 渲染出的一棵树解析成 `Tree([(层级, 标签), …])`（先序、根为第 0 层）：只取层级与标签的文字，不看引导线。
    多行标签的续行合回一个节点、以换行连接。末尾可以带一个换行；不是这个形态的文字抛出 ValueError。

    例：`assert parse_tree(out) == Tree([(0, "run r1"), (1, "job a"), (2, "scenario 1")])`
    """
    _check_plain(text)
    return _tree_from_lines(_lines(text))


def parse_output(text: str) -> list[str | Table | Tree]:
    """把一段人读输出（命令的整个标准输出）逐段解析：表格成 `Table`，树成 `Tree`，其余每一行原样成一个字符串（空行是 ""）。整段输出的
    每一行都落在结果里，用例与写出的期望整份相等。

    认法：以「╭」开头的一行到下一个以「╰」开头的行是一张表（按 parse_table，不折行）；下一行以「├── 」或「└── 」开头的一行是树根，
    之后以引导线或这两种分支开头的行都属于这棵树（按 parse_tree）。所以没有子节点的树就是一行文字，根的标签只能有一行。输出要以换行
    结尾（空输出除外），否则抛出 ValueError。

    例：`assert parse_output(cap.out) == ["本机各引擎能否使用……：", Table(["引擎", "状态", …], [[…], […]])]`
    """
    _check_plain(text)
    if text and not text.endswith("\n"):
        raise ValueError(f"输出的末行没有以换行结尾：{text[-200:]!r}")
    lines = _lines(text)
    blocks: list[str | Table | Tree] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("╭"):
            end = next((j for j in range(i + 1, len(lines)) if lines[j].startswith("╰")), None)
            if end is None:
                raise ValueError(f"表格没有下框：{line!r}")
            blocks.append(_table_from_lines(lines[i:end + 1], ()))
            i = end + 1
        elif i + 1 < len(lines) and lines[i + 1].startswith(_BRANCHES):
            end = i + 1
            while end < len(lines) and lines[end].startswith(_GUIDES + _BRANCHES):
                end += 1
            blocks.append(_tree_from_lines(lines[i:end]))
            i = end
        else:
            blocks.append(line)
            i += 1
    return blocks
