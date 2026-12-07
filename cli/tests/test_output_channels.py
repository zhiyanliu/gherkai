"""护栏：生产代码往标准输出、标准错误写字只用名单上的四种办法（ADR 0041 决策三「往终端写字的办法是一张名单」）。

名单：`print`；`sys.stdout` 与 `sys.stderr`（写的那一刻取）；`logging`；起子进程、让它直接写继承来的标准流。用例由 `_exits.py` 的辅助
取回出口，辅助在描述符一层取；名单之外的办法写出的字，有的在入口返回之后才冲出（`sys.__stdout__`、`sys.__stderr__` 的缓冲），有的写进
导入时取走的那个流、不经辅助换上的流，有的绕过后台进程线程替身按线程分流的那一层（直接写描述符），警告由测试框架收走，这些用例都取
不到或取错，使用者在终端上却看得到。所以写的一方守这张名单。

扫描面：命令行工具、core、runtime、部署 provider（含它的 Lambda）入库的 `.py`。按语法树查名单之外的写法，命中即失败，说明点名文件、行
与写法：

- 警告：引用 `warnings.warn` 与 `warnings.warn_explicit`（调用它、赋给别的名字、当参数交出都算；含 `from warnings import …` 与模块的
  别名）；
- 直接写描述符：
  - 引用 `os.write` 与 `os.writev`，不论写的是哪个描述符（同上，调用、赋给别的名字、当参数交出都算）：描述符可以是具名的常量或算出来
    的值，按写法判不出它是不是 1、2。确有用途的位置在 `_DESCRIPTOR_WRITES_ALLOWED` 里按「文件、函数、理由」登记放行（现有的只有写
    submit 与后台进程之间交接管道的一处），登记的位置里不再有这样的引用时这一条也失败。登记只放行直接调用、且第一个参数不是下一条那几种
    标准描述符写法的：登记的函数里写字面量 1、2 或标准流的 `fileno()` 的照样报出，赋给别的名字、当参数交出的也照样报出；
  - 以描述符为第一个参数、写它或在它上面开流的别的函数（`os.pwrite`、`os.pwritev`、`os.sendfile`、`os.fdopen`、内建的 `open`、
    `io.open`、`io.FileIO`），第一个参数是字面量 1 或 2，或是标准流上取的描述符（`sys.stderr.fileno()`、`sys.stderr.buffer.fileno()`，
    `sys.stdout` 与两个 `sys.__std*__` 同此）；
  - 打开终端与标准流的设备文件：`open`、`io.open`、`io.FileIO`、`os.fdopen` 的第一个参数是字符串字面量 `/dev/stdout`、`/dev/stderr`
    或 `/dev/tty`；
  - 引用 `getpass.getpass`（它把提示写到 `/dev/tty`，打不开时写标准错误），与 `faulthandler` 的 `enable`、`register`、
    `dump_traceback`、`dump_traceback_later`（它们直接写描述符）；
- 出现 `sys.__stdout__`、`sys.__stderr__`（含 `from sys import …`）；
- 在导入时取走标准流留用：导入时求值的部分（模块层与类体、函数的缺省参数与装饰器）里出现 `sys.stdout`、`sys.stderr`，或
  `from sys import stdout`、`stderr`，或不给 `stream` 的 `logging.StreamHandler()`、不给 `stream`、`filename`、`handlers` 的
  `logging.basicConfig()`（两者都在构造时取走当时的 `sys.stderr`）。函数体里调用时才取的不算。

名字按导入还原：`import os`、`import os as x`、`import os.path`（在本地绑定的也是 os）与 `from os import write` 都认得出。

已知的盲区（按写法判不出、现在放行的）：赋值得来的别名只在按引用判的几种上认得出（警告、`os.write`、`os.writev`、`getpass` 与
`faulthandler` 那几个），按第一个参数判的几种（`w = os.pwrite; w(2, …)`）认不出；按第一个参数判的几种里，描述符是具名的常量或算出来的
值（`STDERR_FD = 2; open(STDERR_FD, "w")`、`open(os.dup(2), "w")`），路径是变量或别的写法（`TTY = "/dev/tty"; open(TTY)`、
`Path("/dev/tty").open("w")`、`os.open("/dev/tty", …)` 之后经别的函数写）；登记放行的函数里，`os.write`、`os.writev` 的描述符是具名的
常量或算出来的值而恰是 1、2 的（登记的理由担保它写的不是标准流）；经 `getattr(sys, "__stderr__")`、
`importlib.import_module("warnings").warn` 这类按名字字符串取到的；经 `ctypes` 调用 C 库的写函数。

护栏自己的用例在本文件末尾：每一种禁用的写法各给一段代码，护栏判出；名单之内的四种写法与相近而在名单之内的写法各给一段，护栏放行。
"""
from __future__ import annotations

import ast
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
ROOTS = ("cli/gherkai_cli", "core/gherkai_core", "runtime/gherkai_runtime", "deploy_aws/gherkai_deploy_aws")

_TRACKED = ("sys", "os", "warnings", "io", "logging", "getpass", "faulthandler")
_STREAMS = {"sys.stdout", "sys.stderr"}
_DUNDER_STREAMS = {"sys.__stdout__", "sys.__stderr__"}
# 按引用判的名字：引用即命中（调用、赋给别的名字、当参数交出都算），值是说明里接在名字之后的那一句
_REFERENCED = {
    "warnings.warn": "警告", "warnings.warn_explicit": "警告",
    "os.write": "直接写描述符", "os.writev": "直接写描述符",
    "getpass.getpass": "直接写终端",
    "faulthandler.enable": "直接写描述符", "faulthandler.register": "直接写描述符", "faulthandler.dump_traceback": "直接写描述符",
    "faulthandler.dump_traceback_later": "直接写描述符",
}
# 以描述符为第一个参数、写它或在它上面开流的函数（`os.write` 与 `os.writev` 已按引用判）
_DESCRIPTOR_WRITERS = {"os.pwrite", "os.pwritev", "os.sendfile", "os.fdopen", "builtins.open", "io.open", "io.FileIO"}
# 第一个参数可以是路径的开流函数与终端、标准流的设备文件
_PATH_OPENERS = {"builtins.open", "io.open", "io.FileIO", "os.fdopen"}
_TERMINAL_DEVICES = {"/dev/stdout", "/dev/stderr", "/dev/tty"}
# 确有用途、放行的 `os.write`、`os.writev`：{(文件, 函数): 理由}。函数写成它在模块里的限定名（类里的方法是「类.方法」）
_DESCRIPTOR_WRITES_ALLOWED = {
    ("runtime/gherkai_runtime/handoff.py", "write_all"): "写 submit 与后台进程之间的交接管道：描述符是管道的写端，不是标准流",
}


class _Aliases:
    """一个模块里 `_TRACKED` 那几个模块与其中的名字（`os.write`、`warnings.warn` 一类）被导入成的本地名。"""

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


def _enclosing_definitions(tree: ast.Module) -> dict[int, str]:
    """每个节点所在的最内层函数或类的限定名（「类.方法」「外层函数.内层函数」），模块层的是 "<模块>"；键是节点的 id。"""
    owner: dict[int, str] = {}

    def visit(node: ast.AST, name: str) -> None:
        for child in ast.iter_child_nodes(node):
            owner[id(child)] = name or "<模块>"
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                visit(child, f"{name}.{child.name}" if name else child.name)
            else:
                visit(child, name)

    visit(tree, "")
    return owner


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


def scan(source: str, path: str, allowed: dict[tuple[str, str], str] = _DESCRIPTOR_WRITES_ALLOWED) -> tuple[list[str], set]:
    """一个文件里名单之外的写法与用上了的放行登记：(每条是「路径:行: 写法」的列表，按行的先后；这个文件里放行了引用的 (文件, 函数))。
    `allowed` 是 `os.write`、`os.writev` 的放行登记，形如 `_DESCRIPTOR_WRITES_ALLOWED`。"""
    tree = ast.parse(source, filename=path)
    aliases = _Aliases(tree)
    owners = _enclosing_definitions(tree)
    called = {id(node.func): node for node in ast.walk(tree) if isinstance(node, ast.Call)}
    found: list[tuple[int, str]] = []
    used: set[tuple[str, str]] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module in ("warnings", "sys"):
            for alias in node.names:
                if node.module == "warnings" and f"warnings.{alias.name}" in _REFERENCED:
                    found.append((node.lineno, f"from warnings import {alias.name}（警告）"))
                if f"{node.module}.{alias.name}" in _DUNDER_STREAMS:
                    found.append((node.lineno, f"from sys import {alias.name}"))
        name = aliases.dotted(node) if isinstance(node, (ast.Attribute, ast.Name)) else None
        if name in _REFERENCED and isinstance(node.ctx, ast.Load):
            if name in ("os.write", "os.writev"):
                call = called.get(id(node))
                fd = _standard_descriptor(call.args[0], aliases) if call is not None and call.args else None
                if fd is not None:   # 写标准描述符的写法在哪里都报，登记的位置也不例外
                    found.append((node.lineno, f"{name}({fd}, …)（{_REFERENCED[name]}）"))
                    continue
                site = (path, owners.get(id(node), "<模块>"))
                if call is not None and site in allowed:   # 登记只放行直接调用：赋给别的名字、当参数交出的照样报出
                    used.add(site)
                    continue
            found.append((node.lineno, f"{name}（{_REFERENCED[name]}）"))
        if isinstance(node, ast.Call) and node.args:
            opener = aliases.dotted(node.func)
            fd = _standard_descriptor(node.args[0], aliases) if opener in _DESCRIPTOR_WRITERS else None
            if fd is not None:
                found.append((node.lineno, f"{opener.removeprefix('builtins.')}({fd}, …)（直接写描述符）"))
            first = node.args[0]
            if (opener in _PATH_OPENERS and isinstance(first, ast.Constant) and type(first.value) is str
                    and first.value in _TERMINAL_DEVICES):
                found.append((node.lineno, f"{opener.removeprefix('builtins.')}({first.value!r}, …)（打开标准流或终端的设备文件）"))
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
    return [f"{path}:{line}: {what}" for line, what in sorted(found)], used


def violations(source: str, path: str, allowed: dict[tuple[str, str], str] = _DESCRIPTOR_WRITES_ALLOWED) -> list[str]:
    """一个文件里名单之外的写法，每条是「路径:行: 写法」，按行的先后。"""
    return scan(source, path, allowed)[0]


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
    """扫描面上没有名单之外的写法；放行登记里的每一处都还在用（登记的位置里不再有 `os.write`、`os.writev` 时登记也要删掉）。"""
    found: list[str] = []
    used: set[tuple[str, str]] = set()
    for f in _production_files():
        hits, allowed_here = scan((REPO / f).read_text(encoding="utf-8"), f)
        found += hits
        used |= allowed_here
    stale = sorted(set(_DESCRIPTOR_WRITES_ALLOWED) - used)
    assert (found, stale) == ([], []), (
        "生产代码往终端写字只用 print、sys.stdout 与 sys.stderr（写的那一刻取）、logging、子进程继承的标准流（ADR 0041 决策三）。"
        "名单之外的写法：\n" + "\n".join(found) + "\n放行登记里已经没有这种写法的位置：\n" + "\n".join(map(str, stale)))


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
    "os-write-named-descriptor": ("import os\nSTDERR_FD = 2\ndef f():\n    os.write(STDERR_FD, b'x')\n",
                                  ["m.py:4: os.write（直接写描述符）"]),
    "os-write-other-descriptor": ("import os\ndef f(fd, data):\n    os.write(fd, data)\n    os.write(3, data)\n",
                                  ["m.py:3: os.write（直接写描述符）", "m.py:4: os.write（直接写描述符）"]),
    "os-writev-named-descriptor": ("from os import writev\nOUT = 1\ndef f():\n    writev(OUT, [b'x'])\n",
                                   ["m.py:4: os.writev（直接写描述符）"]),
    "os-write-assigned": ("import os\n_write = os.write\ndef f():\n    _write(2, b'x')\n", ["m.py:2: os.write（直接写描述符）"]),
    "os-write-in-an-unregistered-function": ("import os\ndef write_all(fd, data):\n    os.write(fd, data)\n",
                                             ["m.py:3: os.write（直接写描述符）"]),
    "open-stderr-fileno": ("import sys\ndef f():\n    open(sys.stderr.fileno(), 'w', closefd=False).write('x')\n",
                           ["m.py:3: open(sys.stderr.fileno(), …)（直接写描述符）"]),
    "os-fdopen-stdout-fileno": ("import os, sys\ndef f():\n    os.fdopen(sys.stdout.fileno(), 'w').write('x')\n",
                                ["m.py:3: os.fdopen(sys.stdout.fileno(), …)（直接写描述符）"]),
    "open-dev-tty": ("def f():\n    open('/dev/tty', 'w').write('x')\n", ["m.py:2: open('/dev/tty', …)（打开标准流或终端的设备文件）"]),
    "open-dev-stdout": ("def f():\n    open('/dev/stdout', 'w').write('x')\n",
                        ["m.py:2: open('/dev/stdout', …)（打开标准流或终端的设备文件）"]),
    "io-open-dev-stderr": ("import io\ndef f():\n    io.open('/dev/stderr', 'w').write('x')\n",
                           ["m.py:3: io.open('/dev/stderr', …)（打开标准流或终端的设备文件）"]),
    "os-fdopen-dev-tty": ("import os\ndef f():\n    os.fdopen('/dev/tty', 'w')\n",
                          ["m.py:3: os.fdopen('/dev/tty', …)（打开标准流或终端的设备文件）"]),
    "io-fileio-dev-tty": ("from io import FileIO\ndef f():\n    FileIO('/dev/tty', 'w').write(b'x')\n",
                          ["m.py:3: io.FileIO('/dev/tty', …)（打开标准流或终端的设备文件）"]),
    "getpass": ("import getpass\ndef f():\n    return getpass.getpass('密码：')\n", ["m.py:3: getpass.getpass（直接写终端）"]),
    "from-getpass": ("from getpass import getpass as ask\ndef f():\n    return ask('密码：')\n", ["m.py:3: getpass.getpass（直接写终端）"]),
    "faulthandler-enable": ("import faulthandler\nfaulthandler.enable()\n", ["m.py:2: faulthandler.enable（直接写描述符）"]),
    "faulthandler-register": ("import faulthandler, signal\ndef f():\n    faulthandler.register(signal.SIGUSR1)\n",
                              ["m.py:3: faulthandler.register（直接写描述符）"]),
    "faulthandler-dump-traceback": ("from faulthandler import dump_traceback\ndef f():\n    dump_traceback()\n",
                                    ["m.py:3: faulthandler.dump_traceback（直接写描述符）"]),
    "faulthandler-dump-traceback-later": ("import faulthandler as _fh\ndef f():\n    _fh.dump_traceback_later(30)\n",
                                          ["m.py:3: faulthandler.dump_traceback_later（直接写描述符）"]),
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
    "descriptors-redirected": "import os\ndef f(log_fd):\n    os.dup2(log_fd, 1)\n    os.dup2(log_fd, 2)\n",
    "files-opened": ("import io, os\ndef f(path, fd):\n    open(path, 'w').write('x')\n    io.open(path).read()\n"
                     "    os.fdopen(fd, 'rb').read()\n"),
    "open-imported-from-elsewhere": "from gzip import open\ndef f():\n    open(1).read()\n",
    "from-sys-at-write-time": "def f():\n    from sys import stderr\n    stderr.write('x')\n",
    "handler-built-at-call-time": ("import logging\ndef f():\n    logging.getLogger().addHandler(logging.StreamHandler())\n"
                                   "    logging.basicConfig()\n"),
    "handler-on-another-stream-at-import": ("import io, logging\n_H = logging.StreamHandler(io.StringIO())\n"
                                            "logging.basicConfig(filename='x.log')\n"),
    "os-fdopen-a-mkstemp-descriptor": ("import os, tempfile\ndef f():\n    fd, path = tempfile.mkstemp()\n"
                                       "    with os.fdopen(fd, 'w') as out:\n        out.write('x')\n"),
    "open-a-path-variable": "def f(path):\n    with open(path, 'w') as out:\n        out.write('x')\n",
    "open-another-device": "import io\ndef f():\n    open('/dev/null', 'w').write('x')\n    io.open('/dev/urandom', 'rb').read(1)\n",
    "faulthandler-queried": "import faulthandler\ndef f():\n    return faulthandler.is_enabled()\n",
    "getpass-getuser": "import getpass\ndef f():\n    return getpass.getuser()\n",
}


@pytest.mark.parametrize("case", list(_ALLOWED))
def test_the_guard_lets_the_listed_ways_through(case):
    assert violations(_ALLOWED[case], "m.py") == []


_REGISTERED = {("m.py", "write_all"): "写管道"}
# 登记的函数里照样报出的写法：(源码, 判出的写法, 用上了的登记)
_REPORTED_IN_A_REGISTERED_FUNCTION = {
    "os-write-2": ("import os\ndef write_all(fd, data):\n    os.write(2, b'debug')\n    return os.write(fd, data)\n",
                   ["m.py:3: os.write(2, …)（直接写描述符）"], {("m.py", "write_all")}),
    "os-writev-stderr-fileno": ("import os, sys\ndef write_all(fd, data):\n    os.writev(sys.stderr.fileno(), [data])\n"
                                "    return os.write(fd, data)\n",
                                ["m.py:3: os.writev(sys.stderr.fileno(), …)（直接写描述符）"], {("m.py", "write_all")}),
    "os-write-1-in-a-lambda": ("import os\ndef write_all(fd, data):\n    later = lambda: os.write(1, data)\n    return os.write(fd, data)\n",
                               ["m.py:3: os.write(1, …)（直接写描述符）"], {("m.py", "write_all")}),
    "os-write-assigned": ("import os\ndef write_all(fd, data):\n    write = os.write\n    return write(fd, data)\n",
                          ["m.py:3: os.write（直接写描述符）"], set()),
    "os-write-handed-over": ("import os\ndef write_all(fd, data, run):\n    return run(os.write, fd, data)\n",
                             ["m.py:3: os.write（直接写描述符）"], set()),
}


@pytest.mark.parametrize("case", list(_REPORTED_IN_A_REGISTERED_FUNCTION))
def test_the_guard_reports_standard_descriptors_and_aliases_inside_a_registered_function(case):
    """登记只放行直接调用、且描述符不是标准描述符那几种写法的引用：登记的函数里写 1、2 或标准流的 `fileno()`、把 `os.write` 赋给别的名字
    或当参数交出的，照样报出；只有这几种写法的登记不算用上。"""
    source, expected, used = _REPORTED_IN_A_REGISTERED_FUNCTION[case]
    assert scan(source, "m.py", _REGISTERED) == (expected, used)


def test_the_guard_lets_a_registered_descriptor_write_through_and_tells_which_registrations_it_used():
    """`os.write` 与 `os.writev` 写在登记的（文件、函数）里放行，别处的照样报出；返回用上了的登记，登记的位置里没有这种写法时它不在其中。"""
    source = ("import os\nclass Pipe:\n    def send(self, data):\n        os.write(self.fd, data)\n"
              "def write_all(fd, data):\n    os.writev(fd, [data])\ndef other(fd):\n    os.write(fd, b'x')\n")
    allowed = {("m.py", "Pipe.send"): "写管道", ("m.py", "write_all"): "写管道", ("m.py", "gone"): "已经没有了"}
    assert scan(source, "m.py", allowed) == (["m.py:8: os.write（直接写描述符）"], {("m.py", "Pipe.send"), ("m.py", "write_all")})
