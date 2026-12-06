"""护栏：生产代码往标准输出、标准错误写字只用名单上的四种办法（ADR 0041 决策三「往终端写字的办法是一张名单」）。

名单：`print`；`sys.stdout` 与 `sys.stderr`（写的那一刻取）；`logging`；起子进程、让它直接写继承来的标准流。用例由 `_exits.py` 的辅助
取回出口，辅助在描述符一层取；名单之外的办法写出的字，有的在入口返回之后才冲出（`sys.__stdout__`、`sys.__stderr__` 的缓冲），有的写进
导入时取走的那个流、不经辅助换上的流，有的绕过后台进程线程替身按线程分流的那一层（直接写描述符），警告由测试框架收走，这些用例都取
不到或取错，使用者在终端上却看得到。所以写的一方守这张名单。

扫描面：命令行工具、core、runtime、部署 provider（含它的 Lambda）入库的 `.py`。按语法树查名单之外的写法，命中即失败，说明点名文件、行
与写法：

- 警告：引用 `warnings.warn` 与 `warnings.warn_explicit`（调用它、赋给别的名字、当参数交出都算；含 `from warnings import …` 与模块的
  别名）；
- 直接写描述符 1、2：以描述符为第一个参数、写它或在它上面开流的函数（`os.write`、`os.writev`、`os.pwrite`、`os.pwritev`、
  `os.sendfile`、`os.fdopen`、内建的 `open`、`io.open`、`io.FileIO`），第一个参数是字面量 1 或 2，或是标准流上取的描述符
  （`sys.stderr.fileno()`、`sys.stderr.buffer.fileno()`，`sys.stdout` 与两个 `sys.__std*__` 同此）；写交接管道这类别的描述符不在此列；
- 出现 `sys.__stdout__`、`sys.__stderr__`（含 `from sys import …`）；
- 在导入时取走标准流留用：导入时求值的部分（模块层与类体、函数的缺省参数与装饰器）里出现 `sys.stdout`、`sys.stderr`，或
  `from sys import stdout`、`stderr`，或不给 `stream` 的 `logging.StreamHandler()`、不给 `stream`、`filename`、`handlers` 的
  `logging.basicConfig()`（两者都在构造时取走当时的 `sys.stderr`）。函数体里调用时才取的不算。

名字按导入还原：`import os`、`import os as x`、`import os.path`（在本地绑定的也是 os）与 `from os import write` 都认得出；赋值得来的
别名只在警告上认得出（警告按引用判，描述符按调用判）。

护栏自己的用例在本文件末尾：每一种禁用的写法各给一段代码，护栏判出；名单之内的四种写法各给一段，护栏放行。
"""
from __future__ import annotations

import ast
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
ROOTS = ("cli/gherkai_cli", "core/gherkai_core", "runtime/gherkai_runtime", "deploy_aws/gherkai_deploy_aws")

_TRACKED = ("sys", "os", "warnings", "io", "logging")
_STREAMS = {"sys.stdout", "sys.stderr"}
_DUNDER_STREAMS = {"sys.__stdout__", "sys.__stderr__"}
_WARN = {"warnings.warn", "warnings.warn_explicit"}
# 以描述符为第一个参数、写它或在它上面开流的函数
_DESCRIPTOR_WRITERS = {"os.write", "os.writev", "os.pwrite", "os.pwritev", "os.sendfile", "os.fdopen", "builtins.open", "io.open",
                       "io.FileIO"}


class _Aliases:
    """一个模块里 `sys`、`os`、`warnings`、`io`、`logging` 几个模块与 `os.write`、`warnings.warn` 一类名字被导入成的本地名。"""

    def __init__(self, tree: ast.Module) -> None:
        self.modules: dict[str, str] = {}   # 本地名 → 模块名
        self.names: dict[str, str] = {}     # 本地名 → "模块.名字"
        self.imported: set[str] = set()     # 经导入绑定的全部本地名（内建的 open 被它遮住时不再当内建的）
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    local = alias.asname or alias.name.split(".")[0]   # `import os.path` 在本地绑定的是 os
                    self.imported.add(local)
                    module = alias.name if alias.asname else local
                    if module in _TRACKED:
                        self.modules[local] = module
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    local = alias.asname or alias.name
                    self.imported.add(local)
                    if node.level == 0 and node.module in _TRACKED:
                        self.names[local] = f"{node.module}.{alias.name}"

    def dotted(self, node: ast.AST) -> str | None:
        """`sys.stdout`、`_sys.__stderr__`、`warn`、`open` 这类表达式按导入还原成的「模块.名字」；不是这几个模块里的名字时为 None。"""
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in self.modules:
            return f"{self.modules[node.value.id]}.{node.attr}"
        if isinstance(node, ast.Name):
            if node.id in self.names:
                return self.names[node.id]
            if node.id == "open" and node.id not in self.imported:
                return "builtins.open"
        return None


def _stream_chain(node: ast.AST, aliases: _Aliases) -> str | None:
    """以标准流开头的属性链（`sys.stderr`、`sys.stderr.buffer`、`sys.__stdout__.buffer.raw`）的写法；不是时为 None。"""
    attrs: list[str] = []
    while True:
        name = aliases.dotted(node)
        if name in _STREAMS | _DUNDER_STREAMS:
            return name + "".join(f".{attr}" for attr in reversed(attrs))
        if not isinstance(node, ast.Attribute):
            return None
        attrs.append(node.attr)
        node = node.value


def _standard_descriptor(node: ast.AST, aliases: _Aliases) -> str | None:
    """描述符 1、2 的那几种写法：字面量 1、2，或标准流上取的 `fileno()`；是时返回它的写法。"""
    if isinstance(node, ast.Constant) and type(node.value) is int and node.value in (1, 2):
        return str(node.value)
    if isinstance(node, ast.Call) and not node.args and isinstance(node.func, ast.Attribute) and node.func.attr == "fileno":
        chain = _stream_chain(node.func.value, aliases)
        if chain is not None:
            return f"{chain}.fileno()"
    return None


def _import_time_nodes(tree: ast.Module):
    """导入时求值的那部分语法树：函数体之外的一切，含函数的缺省参数与装饰器、类体；不进函数体与 lambda 的函数体。"""
    stack: list[ast.AST] = [tree]
    while stack:
        node = stack.pop()
        yield node
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            stack.extend(node.decorator_list)
            stack.extend(node.args.defaults)
            stack.extend(d for d in node.args.kw_defaults if d is not None)
            continue
        if isinstance(node, ast.Lambda):
            stack.extend(node.args.defaults)
            stack.extend(d for d in node.args.kw_defaults if d is not None)
            continue
        stack.extend(ast.iter_child_nodes(node))


def _given(node: ast.AST | None) -> bool:
    return node is not None and not (isinstance(node, ast.Constant) and node.value is None)


def _takes_stderr_when_built(call: ast.Call, aliases: _Aliases) -> str | None:
    """构造时取走当时的 `sys.stderr` 的日志调用：不给 stream 的 StreamHandler，不给 stream、filename、handlers 的 basicConfig（给的是
    None 与不给相同）。"""
    name = aliases.dotted(call.func)
    keywords = {k.arg: k.value for k in call.keywords}
    if name == "logging.StreamHandler" and not _given(call.args[0] if call.args else keywords.get("stream")):
        return "logging.StreamHandler()"
    if name == "logging.basicConfig" and not any(_given(keywords.get(k)) for k in ("stream", "filename", "handlers")):
        return "logging.basicConfig()"
    return None


def violations(source: str, path: str) -> list[str]:
    """一个文件里名单之外的写法，每条是「路径:行: 写法」，按行的先后。"""
    tree = ast.parse(source, filename=path)
    aliases = _Aliases(tree)
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module in ("warnings", "sys"):
            for alias in node.names:
                if f"{node.module}.{alias.name}" in _WARN:
                    found.append((node.lineno, f"from warnings import {alias.name}（警告）"))
                if f"{node.module}.{alias.name}" in _DUNDER_STREAMS:
                    found.append((node.lineno, f"from sys import {alias.name}"))
        if isinstance(node, (ast.Attribute, ast.Name)) and isinstance(node.ctx, ast.Load) and aliases.dotted(node) in _WARN:
            found.append((node.lineno, f"{aliases.dotted(node)}（警告）"))
        if isinstance(node, ast.Call) and aliases.dotted(node.func) in _DESCRIPTOR_WRITERS and node.args:
            fd = _standard_descriptor(node.args[0], aliases)
            if fd is not None:
                found.append((node.lineno, f"{aliases.dotted(node.func).removeprefix('builtins.')}({fd}, …)（直接写描述符）"))
        if isinstance(node, ast.Attribute) and aliases.dotted(node) in _DUNDER_STREAMS:
            found.append((node.lineno, aliases.dotted(node)))
    for node in _import_time_nodes(tree):
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module == "sys":
            found.extend((node.lineno, f"from sys import {alias.name}（导入时取走标准流）") for alias in node.names
                         if f"sys.{alias.name}" in _STREAMS)
        if isinstance(node, ast.Attribute) and aliases.dotted(node) in _STREAMS:
            found.append((node.lineno, f"{aliases.dotted(node)}（导入时取走标准流）"))
        if isinstance(node, ast.Call):
            built = _takes_stderr_when_built(node, aliases)
            if built is not None:
                found.append((node.lineno, f"{built}（导入时取走标准流）"))
    return [f"{path}:{line}: {what}" for line, what in sorted(found)]


def _production_files() -> list[str]:
    """扫描面上入库的 `.py`（仓库相对路径），按 git 清单取；拿不到 git 时改为遍历文件系统。"""
    try:
        out = subprocess.run(["git", "-C", str(REPO), "ls-files", "-z", "--", *(f"{root}/*.py" for root in ROOTS)],
                             capture_output=True, check=True, stdin=subprocess.DEVNULL)
        files = [f for f in out.stdout.decode("utf-8").split("\0") if f]
    except (OSError, subprocess.CalledProcessError):
        files = [str(p.relative_to(REPO)) for root in ROOTS for p in (REPO / root).rglob("*.py")]
    return sorted(f for f in files if (REPO / f).is_file())


def test_production_code_writes_to_the_terminal_only_in_the_listed_ways():
    found = [v for f in _production_files() for v in violations((REPO / f).read_text(encoding="utf-8"), f)]
    assert found == [], ("生产代码往终端写字只用 print、sys.stdout 与 sys.stderr（写的那一刻取）、logging、子进程继承的标准流"
                         "（ADR 0041 决策三）。名单之外的写法：\n" + "\n".join(found))


def test_the_scan_covers_the_four_packages():
    """扫到的文件所在的包恰是这四个：少扫一个包、包的位置变了而 ROOTS 没有跟着改，都在这里失败。"""
    packages = {"/".join(f.split("/")[:2]) for f in _production_files()}
    assert packages == {"cli/gherkai_cli", "core/gherkai_core", "runtime/gherkai_runtime", "deploy_aws/gherkai_deploy_aws"}, (
        f"扫描面失效：扫到的包是 {sorted(packages)}；包的位置变了时请同步更新 ROOTS")


def test_the_scan_covers_the_lambdas_of_the_deploy_provider():
    assert any(f.startswith("deploy_aws/gherkai_deploy_aws/lambdas/") for f in _production_files())


# ── 护栏自己的用例 ────────────────────────────────────────────────────────────

_FORBIDDEN = {
    "warnings-warn": ("import warnings\ndef f():\n    warnings.warn('x')\n", ["m.py:3: warnings.warn（警告）"]),
    "warnings-warn-explicit": ("import warnings\ndef f():\n    warnings.warn_explicit('x', UserWarning, 'f.py', 1)\n",
                               ["m.py:3: warnings.warn_explicit（警告）"]),
    "warnings-alias": ("import warnings as _w\ndef f():\n    _w.warn('x')\n", ["m.py:3: warnings.warn（警告）"]),
    "from-warnings": ("from warnings import warn\ndef f():\n    warn('x')\n",
                      ["m.py:1: from warnings import warn（警告）", "m.py:3: warnings.warn（警告）"]),
    "os-write-1": ("import os\ndef f():\n    os.write(1, b'x')\n", ["m.py:3: os.write(1, …)（直接写描述符）"]),
    "os-write-2": ("import os\ndef f():\n    os.write(2, b'x')\n", ["m.py:3: os.write(2, …)（直接写描述符）"]),
    "os-write-stdout-fileno": ("import os, sys\ndef f():\n    os.write(sys.stdout.fileno(), b'x')\n",
                               ["m.py:3: os.write(sys.stdout.fileno(), …)（直接写描述符）"]),
    "os-write-stderr-fileno": ("import os as _os\nimport sys\ndef f():\n    _os.write(sys.stderr.fileno(), b'x')\n",
                               ["m.py:4: os.write(sys.stderr.fileno(), …)（直接写描述符）"]),
    "os-write-dunder-fileno": ("import os, sys\ndef f():\n    os.write(sys.__stderr__.fileno(), b'x')\n",
                               ["m.py:3: os.write(sys.__stderr__.fileno(), …)（直接写描述符）", "m.py:3: sys.__stderr__"]),
    "from-os-write": ("from os import write\ndef f():\n    write(2, b'x')\n", ["m.py:3: os.write(2, …)（直接写描述符）"]),
    "dunder-stdout": ("import sys\ndef f():\n    sys.__stdout__.write('x')\n", ["m.py:3: sys.__stdout__"]),
    "dunder-stderr": ("import sys\ndef f():\n    print('x', file=sys.__stderr__)\n", ["m.py:3: sys.__stderr__"]),
    "module-level-stream": ("import sys\n_ERR = sys.stderr\n", ["m.py:2: sys.stderr（导入时取走标准流）"]),
    "class-body-stream": ("import sys\nclass C:\n    out = sys.stdout\n", ["m.py:3: sys.stdout（导入时取走标准流）"]),
    "default-argument": ("import sys\ndef f(out=sys.stdout):\n    out.write('x')\n", ["m.py:2: sys.stdout（导入时取走标准流）"]),
    "keyword-default": ("import sys\ndef f(*, write=sys.stderr.write):\n    write('x')\n",
                        ["m.py:2: sys.stderr（导入时取走标准流）"]),
    "decorator": ("import functools, sys\n@functools.partial(print, file=sys.stderr)\ndef f():\n    pass\n",
                  ["m.py:2: sys.stderr（导入时取走标准流）"]),
    "module-level-handler": ("import logging, sys\n_H = logging.StreamHandler(sys.stderr)\n",
                             ["m.py:2: sys.stderr（导入时取走标准流）"]),
    "from-sys": ("from sys import stderr\ndef f():\n    stderr.write('x')\n", ["m.py:1: from sys import stderr（导入时取走标准流）"]),
    "warnings-assigned": ("import warnings\n_warn = warnings.warn\ndef f():\n    _warn('x')\n", ["m.py:2: warnings.warn（警告）"]),
    "warnings-handed-over": ("import warnings\ndef f(run):\n    run(warnings.warn_explicit)\n",
                             ["m.py:3: warnings.warn_explicit（警告）"]),
    "import-os-path": ("import os.path\ndef f():\n    os.write(2, b'x')\n", ["m.py:3: os.write(2, …)（直接写描述符）"]),
    "os-write-stderr-buffer-fileno": ("import os, sys\ndef f():\n    os.write(sys.stderr.buffer.fileno(), b'x')\n",
                                      ["m.py:3: os.write(sys.stderr.buffer.fileno(), …)（直接写描述符）"]),
    "os-write-stdout-buffer-raw-fileno": ("import os, sys\ndef f():\n    os.write(sys.stdout.buffer.raw.fileno(), b'x')\n",
                                          ["m.py:3: os.write(sys.stdout.buffer.raw.fileno(), …)（直接写描述符）"]),
    "os-write-fileno-of-imported-stream": ("import os\ndef f():\n    from sys import stderr\n    os.write(stderr.fileno(), b'x')\n",
                                           ["m.py:4: os.write(sys.stderr.fileno(), …)（直接写描述符）"]),
    "os-writev": ("import os\ndef f():\n    os.writev(2, [b'x'])\n", ["m.py:3: os.writev(2, …)（直接写描述符）"]),
    "os-pwrite": ("import os\ndef f():\n    os.pwrite(1, b'x', 0)\n", ["m.py:3: os.pwrite(1, …)（直接写描述符）"]),
    "os-pwritev": ("import os\ndef f():\n    os.pwritev(2, [b'x'], 0)\n", ["m.py:3: os.pwritev(2, …)（直接写描述符）"]),
    "os-sendfile": ("import os\ndef f(src):\n    os.sendfile(1, src, 0, 10)\n", ["m.py:3: os.sendfile(1, …)（直接写描述符）"]),
    "os-fdopen": ("import os\ndef f():\n    os.fdopen(2, 'w').write('x')\n", ["m.py:3: os.fdopen(2, …)（直接写描述符）"]),
    "open": ("def f():\n    open(1, 'w', closefd=False).write('x')\n", ["m.py:2: open(1, …)（直接写描述符）"]),
    "io-open": ("import io\ndef f():\n    io.open(2, 'w', closefd=False).write('x')\n", ["m.py:3: io.open(2, …)（直接写描述符）"]),
    "io-fileio": ("from io import FileIO\ndef f():\n    FileIO(1, 'w', closefd=False).write(b'x')\n",
                  ["m.py:3: io.FileIO(1, …)（直接写描述符）"]),
    "from-sys-dunder": ("from sys import __stderr__\ndef f():\n    __stderr__.write('x')\n", ["m.py:1: from sys import __stderr__"]),
    "module-level-stream-handler": ("import logging\n_H = logging.StreamHandler()\n",
                                    ["m.py:2: logging.StreamHandler()（导入时取走标准流）"]),
    "class-body-stream-handler": ("from logging import StreamHandler\nclass C:\n    handler = StreamHandler()\n",
                                  ["m.py:3: logging.StreamHandler()（导入时取走标准流）"]),
    "module-level-basic-config": ("import logging\nlogging.basicConfig(level=logging.INFO)\n",
                                  ["m.py:2: logging.basicConfig()（导入时取走标准流）"]),
    "stream-handler-given-none": ("import logging\n_H = logging.StreamHandler(stream=None)\nlogging.basicConfig(stream=None)\n",
                                  ["m.py:2: logging.StreamHandler()（导入时取走标准流）", "m.py:3: logging.basicConfig()（导入时取走标准流）"]),
}


@pytest.mark.parametrize("case", list(_FORBIDDEN))
def test_the_guard_finds_each_way_outside_the_list(case):
    source, expected = _FORBIDDEN[case]
    assert violations(source, "m.py") == expected


_ALLOWED = {
    "print": "import sys\ndef f():\n    print('x')\n    print('y', file=sys.stderr)\n",
    "streams-at-write-time": ("import sys\ndef f(text):\n    sys.stdout.write(text)\n    sys.stderr.write(text)\n    sys.stderr.flush()\n"
                              "class C:\n    def g(self, out=None):\n        (out or sys.stdout).write('x')\n"),
    "logging": "import logging\n_LOG = logging.getLogger(__name__)\ndef f():\n    _LOG.warning('x')\n    logging.getLogger('y').error('z')\n",
    "child-process": "import subprocess, sys\ndef f():\n    subprocess.run([sys.executable, '-c', 'print(1)'], check=True)\n",
    "os-write-other-descriptor": "import os\ndef f(fd, data):\n    os.write(fd, data)\n    os.write(3, data)\n",
    "descriptors-redirected": "import os\ndef f(log_fd):\n    os.dup2(log_fd, 1)\n    os.dup2(log_fd, 2)\n",
    "files-opened": ("import io, os\ndef f(path, fd):\n    open(path, 'w').write('x')\n    io.open(path).read()\n"
                     "    os.fdopen(fd, 'rb').read()\n"),
    "open-imported-from-elsewhere": "from gzip import open\ndef f():\n    open(1).read()\n",
    "from-sys-at-write-time": "def f():\n    from sys import stderr\n    stderr.write('x')\n",
    "handler-built-at-call-time": ("import logging\ndef f():\n    logging.getLogger().addHandler(logging.StreamHandler())\n"
                                   "    logging.basicConfig()\n"),
    "handler-on-another-stream-at-import": ("import io, logging\n_H = logging.StreamHandler(io.StringIO())\n"
                                            "logging.basicConfig(filename='x.log')\n"),
}


@pytest.mark.parametrize("case", list(_ALLOWED))
def test_the_guard_lets_the_listed_ways_through(case):
    assert violations(_ALLOWED[case], "m.py") == []
