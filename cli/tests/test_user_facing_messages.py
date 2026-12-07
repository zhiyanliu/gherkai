"""护栏：产品面文案不带内部指代，也不带 markdown 强调记号（CLAUDE.md「代码纪律」同名条的机器执行体）。

**约定**：凡能到用户终端/日志的文字——`--help`/description/epilog、`print`/stderr 提示、warning、
展示给用户的异常消息、worker 与 Lambda 的日志行——**不写** ADR 编号、决策号、内部机制名（决策与理由：ADR 0039）
（不变量 / 定位链 / 被拒方案 / 重议闸门 / 实测项 / 接缝契约 / 模块头 / 组合根装配 / 执行令牌 / 终结核对…）、内部函数名。
使用者手里没有仓库：这些指代对他是噪声甚至误导。文案只说**发生了什么、为什么（产品语言一句）、怎么办**。

**指针不是删掉，是搬家**：contributor 要的设计判据留在紧邻的注释或 docstring 里（那才是给读 code 的人/AI 看的），
所以本护栏**只扫非 docstring 的字符串字面量**，注释与 docstring 里的 ADR 指针一律放行、且鼓励保留。

覆盖面：五个生产包的 `.py`（AST 扫字面量）+ Midscene worker 的 `.mts` 源（去注释后扫行），外加 `features/steps/` 的
确定性 step 模板（两种语言都扫：用户文档让使用方把它复制进自己的项目，里面的字面量随之成为使用方看到的文字）。
测试自身的字面量不在扫描面内（测试不面向使用者）。由几段字面量与清单拼成的整句（本机建 run 的拒绝与失败那几句、run 处置的那几句、
事件协议违约与事件流截断给出的那几句），另按实际给出的整句再判一次。开发者契约型异常（只在内部 code 误用内部 API 时抛，
永不因用户输入触发）可留一句点名内部符号的短诊断——但不带 ADR/决策字样，故同样能过本护栏。

**第二条规则管格式**：同一扫描面上，字面量不写 markdown 强调记号（成对的 `**…**`）。终端与日志不渲染 markdown，
人读输出也不解析标记语法，使用者看到的是原样的星号；需要强调时改用措辞（如以「注意：」开头、单独成句）。
反引号包住的命令、选项与路径不受这条限制。它是单独的一条正则 `EMPHASIS` 配单独的测试函数，不并入 `FORBIDDEN`
（管格式不管用词，失败提示与改法都不同），也不进 `cli/tests/_doc_rules.py`（那里的扫描面是 markdown、注释与 docstring，
`**` 在三者里都是正当的强调）。判定单位是单个字符串字面量：Python 侧取自 AST，f-string 按整串判定（插值处代入一个普通
文字字符，是启发式，误判走例外登记）；`.mts` 侧对整份源码做一遍词法扫描，分清字符串字面量、注释与正则字面量后逐个
字面量判定（禁词表那条在 `.mts` 侧仍按去注释后的行判定）。决策与理由：ADR 0039 面一与护栏节。
"""
from __future__ import annotations

import ast
import functools
import re
from pathlib import Path
from types import SimpleNamespace
from typing import get_args

import pytest

import _event_protocol_sentences as protocol_sentences
from _exits import CallExit, call_exit, matching, typed

REPO_ROOT = Path(__file__).resolve().parents[2]

# 生产包（含 CLI 前端、runtime 组合根、部署 provider + 其 Lambda、core、Nova worker）与 steps/ 模板
PY_ROOTS = (
    "cli/gherkai_cli",
    "runtime/gherkai_runtime",
    "deploy_aws/gherkai_deploy_aws",
    "core/gherkai_core",
    "engines/novaact/gherkai_worker_novaact",
    "features/steps",
)
MTS_ROOTS = ("engines/midscene/src", "features/steps")

# 内部指代的形态：ADR 编号 / 决策·决定编号 / 内部机制名 / 内部函数名
FORBIDDEN = re.compile(
    r"ADR\s*\d{4}"
    r"|决策\s*[0-9A-Za-z]"
    r"|决定\s*[一二三四五六七八九十0-9]"
    r"|推进器|宿主"  # 内部机制名（ADR 0034 的 advancer/host 词条）：产品面只说「后端/云端/进程」
    r"|无状态批量运行|事件驱动链"  # contributor 词表术语与机制描述（ADR 0034）：产品面只说「后台运行 / 云端后台运行」
    r"|不变量|定位链|实测项|被拒方案|重议闸门|接缝契约|模块头|组合根装配|窄腰"
    # 设备会话与命令执行的内部机制名（ADR 0051 决策 3、5，ADR 0052 决策 2、6）：产品面只说发生了什么，如「在等待时间之后才
    # 返回」「这一步可能已执行也可能未执行」。待核尝试一族禁两种写法：名词「待核尝试」与动作短语「记为待核」（含「不再记为待核」
    # 「登记为待核」），后者曾写进 worker 日志、复核时才发现；日志改说发生了什么，如「已按结果未知上报」「请按这个会话名核对」。
    # 裸词「待核」仍不禁，「记为待核」后面紧跟「对」的也放行：两者都会误拦「待核对的会话」「记为待核对」这类正常产品句
    r"|生命周期通道|执行令牌|命令守卫|终结四阶段|终结核对|结果未知标志|待核尝试|记为待核(?!对)"
    r"|preflight|per-run|\btick\b|清理\s*pass|武装|防御扫"  # 机制名 / 施工行话：产品面只说「提交前检查 / 本机后台进程 / 推进 / 清理」
    r"|best-effort|抢传|flush\s*兜底|不带\s*ref"  # 上传/收尾的失败语义行话：产品面只说「未能上传 + 不影响什么」
    r"|逃生舱|烙进|烙在|烙成|烙好|旋钮|(?<!访)问(?:不|得)到"  # 比喻 / 口头语（ADR 0045 决策六）：产品面只说「跳过 / 构建进镜像 / 选项 / 取不到」
    # 量词「档」：作取值 / 级别 / 类别 / 情形 / 后端义一律不用（照句意写「取值 / 级别 / 判定 / 情形 / 后端」；
    # 退役的后端简称 `cloud 档` / `本机档` 也由本条兜住），只放行「文档 / 归档 / 存档 / 档案 / 档期」这类固定词。
    r"|(?<![文归存])档(?![案期])"
    r"|跑法|确定性锚点|技能包"  # 已退役的旧名（规范名见 CONTEXT.md 词表）：改说「执行方式 / 执行后端 / 确定性 step / agent skill」
    r"|_require_vpc"
    r"|替换\s*WorkerSg"  # CDK construct 名进了叙事（stack.py 里作 construct id 的字面量是合法的，只抓成句形态）：产品面只说「worker 的网络 / 安全组」
)
# .mts 侧去注释后按行扫（TS 无 docstring 概念，注释即注释）——禁词与 Python 侧**同一张表**（复用上面的 FORBIDDEN，
# 别让 TS 侧更松），外加两个裸子串收得更严：TS 侧没有「ADR 0034」「决策 3」之外的合法用法，出现即错。
FORBIDDEN_TS_BARE = ("ADR", "决策")

# markdown 强调记号（ADR 0039 面一与护栏节）：两组 `**` 之间夹一段不含星号、不跨行、首尾都不是空白或 `/` 的文字。
# 只对单个字符串字面量的内容匹配，字面量之外的代码不进判定面，`.mts` 里的幂运算符因此不论留不留空格都不命中。
# 三类排除各有来由：脱敏掩码（代码里的 `***`、`***@`，以及 `****` 这类纯星号串）只有一串连续的星号，没有夹在两组星号
# 之间的文字；首尾的空白排除与 markdown 自身的规则一致，字面量里写出的 `2 ** n` 因此不命中；glob 与 XCUITest 类链查询的
# `**/` 路径段紧挨 `/`。已知盲区：用 `+` 拼接出成对星号的写法（每个字面量单独判定，两段各只有一组星号）与成对星号
# 分在两行的多行字符串（形态不跨行）不命中。
EMPHASIS = re.compile(r"\*\*(?![\s*/])[^*\n]*?(?<![\s*/])\*\*")
# f-string 与 `.mts` 模板字符串整串判定时插值处代入的文字，须是一个普通文字字符：代入空串会让 `f"**{name}**"` 变成
# 纯星号串、被当作掩码放过。这一代入是启发式，插值的运行时值无法静态确定：`f"**{chr(42)}**"` 运行时只有五颗星，代入后
# 成为 `**x**`、被误判为强调；`f"{a}***{b}***"` 与 `"ab***cd***"` 一样，形态与 `***强调***` 无从区分，同样命中。
# 这几类情形走下面的例外登记，不为它们放宽正则。
INTERPOLATION_PLACEHOLDER = "x"
# 强调记号的例外登记，键是（仓库相对路径, 常量名），值注明理由。只收两种情形：只写进 markdown 文件、不到终端与日志的
# 字面量（注明写入去处）；运行时的值不含强调、只是被上面的插值代入误判的字面量（注明运行时的实际形态）。常量名在 Python
# 侧取赋值语句的目标变量名（`NAME = …` 或 `NAME: T = …`），在 `.mts` 侧取字面量起始行上、位于它之前的最后一个
# `const` / `let` / `var` 声明的名字；字面量不在赋值语句里时先提成具名常量再登记。登记项找不到对应的字面量时测试失败，
# 过期的登记须删除。目前没有需要登记的字面量。
EMPHASIS_ALLOWED: dict[tuple[str, str], str] = {}


def _docstring_node_ids(tree: ast.AST) -> set[int]:
    """module / class / def 的 docstring 常量节点 id——放行面（指针的合法归宿）。"""
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = node.body
            if (body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant)
                    and isinstance(body[0].value.value, str)):
                ids.add(id(body[0].value))
    return ids


@functools.cache
def _python_files() -> tuple[tuple[str, ast.Module], ...]:
    """PY_ROOTS 下全部 `.py` 的（仓库相对路径, 语法树）；两条规则共用，每个文件只解析一次。"""
    files: list[tuple[str, ast.Module]] = []
    for root in PY_ROOTS:
        base = REPO_ROOT / root
        assert base.is_dir(), f"扫描面失效：{root} 不存在（包搬家了？请更新 PY_ROOTS，别让护栏静默空扫）"
        for path in sorted(base.rglob("*.py")):
            files.append((path.relative_to(REPO_ROOT).as_posix(), ast.parse(path.read_text(encoding="utf-8"))))
    return tuple(files)


def _scan_python() -> list[str]:
    hits: list[str] = []
    for rel, tree in _python_files():
        docs = _docstring_node_ids(tree)
        for node in ast.walk(tree):
            if (isinstance(node, ast.Constant) and isinstance(node.value, str)
                    and id(node) not in docs and FORBIDDEN.search(node.value)):
                hits.append(f"{rel}:{node.lineno}: {node.value.strip()[:100]!r}")
    return hits


def _strip_ts_comments(src: str) -> list[tuple[int, str]]:
    """去掉 `/* */`（保行号：注释体换成等量换行）与行尾 `//` 之后的内容 → [(行号, 剩余代码)]，供禁词表按行判定。

    切 `//` 是朴素的（不识别字符串字面量），故 `"…// ADR …"` 这种把指代写在字面量里的 `//` 之后会漏，这一盲区是刻意
    接受的。强调记号那条用 _ts_literals 的词法扫描逐个字面量判定；禁词表这条连字面量之外的代码一并判定、维持按行，
    改用词法扫描去注释能补上这处盲区，但可能扫出新的真实命中，须先核对再切换。
    """
    src = re.sub(r"/\*.*?\*/", lambda m: "\n" * m.group(0).count("\n"), src, flags=re.S)
    return [(i, line.split("//", 1)[0]) for i, line in enumerate(src.splitlines(), 1)]


def _mts_files() -> list[tuple[str, str]]:
    """MTS_ROOTS 下非测试 `.mts` 的（仓库相对路径, 源码文本）。"""
    files: list[tuple[str, str]] = []
    for root in MTS_ROOTS:
        base = REPO_ROOT / root
        assert base.is_dir(), f"扫描面失效：{root} 不存在（包搬家了？请更新 MTS_ROOTS）"
        for path in sorted(base.rglob("*.mts")):
            if not path.name.endswith(".test.mts"):
                files.append((path.relative_to(REPO_ROOT).as_posix(), path.read_text(encoding="utf-8")))
    return files


def _scan_mts() -> list[str]:
    hits: list[str] = []
    for rel, src in _mts_files():
        for lineno, code in _strip_ts_comments(src):
            if FORBIDDEN.search(code) or any(bad in code for bad in FORBIDDEN_TS_BARE):
                hits.append(f"{rel}:{lineno}: {code.strip()[:100]!r}")
    return hits


def _assigned_names(tree: ast.AST) -> dict[int, str]:
    """节点 id 到所在赋值语句目标变量名的映射（只认单个裸名目标），供强调记号的例外登记按常量名查。"""
    names: dict[int, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            target, value = node.targets[0].id, node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            target, value = node.target.id, node.value
        else:
            continue
        for sub in ast.walk(value):
            names[id(sub)] = target
    return names


def _python_emphasis_hits(tree: ast.Module) -> list[tuple[int, str | None, str]]:
    """一棵语法树里带强调记号的非 docstring 字面量：（行号, 所在赋值的常量名或 None, 判定文本）。

    f-string 按整串判定，常量段原样拼接、插值处代入 INTERPOLATION_PLACEHOLDER，其常量段不再单独判定：
    `f"**{name}**"` 的两组星号分在插值两侧，逐段判定会漏掉。这一代入是启发式，已知误判见 INTERPOLATION_PLACEHOLDER 旁注。
    """
    docs = _docstring_node_ids(tree)
    names = _assigned_names(tree)
    fstring_parts = {id(v) for n in ast.walk(tree) if isinstance(n, ast.JoinedStr) for v in n.values}
    hits: list[tuple[int, str | None, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            text = "".join(v.value if isinstance(v, ast.Constant) else INTERPOLATION_PLACEHOLDER for v in node.values)
        elif (isinstance(node, ast.Constant) and isinstance(node.value, str)
                and id(node) not in docs and id(node) not in fstring_parts):
            text = node.value
        else:
            continue
        if EMPHASIS.search(text):
            hits.append((node.lineno, names.get(id(node)), text))
    return hits


_TS_DECLARED_NAME = re.compile(r"\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)")
# `.mts` 词法扫描里其后接表达式的关键字：前一个记号是它们时，`/` 是正则字面量的开头而不是除号。若按普通标识符处理，
# `return /"/.test(s)` 里的正则会被当成除号，其中的引号随之开启一个并不存在的字面量。
_TS_EXPR_KEYWORDS = frozenset({
    "await", "case", "delete", "do", "else", "in", "instanceof", "new", "of", "return", "throw", "typeof", "void",
    "yield",
})
_TS_IDENT = re.compile(r"(?:[^\W\d]|\$)[\w$]*")
_TS_NUMBER = re.compile(r"\d[\w.]*")
_TS_REGEX_FLAGS = re.compile(r"[A-Za-z]*")


def _ts_literals(src: str) -> list[tuple[int, str]]:
    """一遍词法扫描取出 `.mts` 源码里的全部字符串字面量，按出现位置排序：[(起始偏移, 判定文本)]。

    字符串字面量、注释与正则字面量在同一遍里识别：字面量与正则字面量里的 `//`、`/*`、`*/` 是内容，注释里的引号也不
    开启字面量；首行的 `#!` 按注释处理。单引号与双引号字面量取两个引号之间的源码原文；模板字符串按整个字面量取，
    `${…}` 处代入 INTERPOLATION_PLACEHOLDER，其中的表达式按代码继续识别，嵌套在里面的字面量单独列出。正则字面量与
    除号按前一个记号区分：前一个记号是标识符（_TS_EXPR_KEYWORDS 除外）、数字、字面量、`)` 或 `]` 时视作除号，其余情形
    视作正则字面量的开头。这是词法上的启发式，不解析 TypeScript 语法。
    """
    found: list[tuple[int, str]] = []
    start = 0
    if src.startswith("#!"):
        start = src.find("\n") if "\n" in src else len(src)
    _ts_scan_code(src, start, found, nested=False)
    return sorted(found)


def _ts_scan_code(src: str, i: int, found: list[tuple[int, str]], *, nested: bool) -> int:
    """从偏移 i 起按代码识别记号、把字面量记入 found，返回结束处之后的偏移。

    nested 为真时是模板字符串里的 `${…}`，在与它配对的 `}` 处结束。
    """
    n = len(src)
    operand = False  # 前一个记号能否作除号的左操作数
    depth = 0
    while i < n:
        c = src[i]
        if c.isspace():
            i += 1
        elif src.startswith("//", i):
            end = src.find("\n", i)
            i = n if end < 0 else end
        elif src.startswith("/*", i):
            end = src.find("*/", i + 2)
            i = n if end < 0 else end + 2
        elif c in "'\"":
            i, operand = _ts_scan_quoted(src, i, found), True
        elif c == "`":
            i, operand = _ts_scan_template(src, i, found), True
        elif c == "/" and not operand and (end := _ts_regex_end(src, i)) is not None:
            i, operand = end, True
        elif m := (_TS_IDENT.match(src, i) or _TS_NUMBER.match(src, i)):
            i, operand = m.end(), m.group() not in _TS_EXPR_KEYWORDS
        else:
            if nested and c == "{":
                depth += 1
            elif nested and c == "}":
                if depth == 0:
                    return i + 1
                depth -= 1
            i, operand = i + 1, c in ")]"
    return n


def _ts_scan_quoted(src: str, i: int, found: list[tuple[int, str]]) -> int:
    """偏移 i 处的单引号或双引号字面量：记入两个引号之间的原文，返回闭合引号之后的偏移（未闭合时止于行尾）。"""
    quote, j = src[i], i + 1
    while j < len(src) and src[j] not in (quote, "\n"):
        j += 2 if src[j] == "\\" else 1
    found.append((i, src[i + 1:j]))
    return j + 1 if src[j:j + 1] == quote else j


def _ts_scan_template(src: str, i: int, found: list[tuple[int, str]]) -> int:
    """偏移 i 处的模板字符串：整串记入，`${…}` 处代入 INTERPOLATION_PLACEHOLDER，返回闭合反引号之后的偏移。"""
    parts: list[str] = []
    start = j = i + 1
    while j < len(src) and src[j] != "`":
        if src[j] == "\\":
            j += 2
        elif src.startswith("${", j):
            parts += [src[start:j], INTERPOLATION_PLACEHOLDER]
            start = j = _ts_scan_code(src, j + 2, found, nested=True)
        else:
            j += 1
    parts.append(src[start:j])
    found.append((i, "".join(parts)))
    return j + 1


def _ts_regex_end(src: str, i: int) -> int | None:
    """偏移 i 处的正则字面量（含 flags）之后的偏移；到行尾仍未闭合时返回 None，这个 `/` 改按除号处理。"""
    j, in_class = i + 1, False
    while j < len(src) and src[j] != "\n":
        c = src[j]
        if c == "\\":
            j += 1
        elif c == "[":
            in_class = True
        elif c == "]":
            in_class = False
        elif c == "/" and not in_class:
            return _TS_REGEX_FLAGS.match(src, j + 1).end()
        j += 1
    return None


def _mts_emphasis_hits(src: str) -> list[tuple[int, str | None, str]]:
    """一份 `.mts` 源码里带强调记号的字符串字面量：（起始行号, 起始行上位于它之前的最后一个声明的名字或 None, 判定文本）。

    逐个字面量判定（字面量取自 _ts_literals），字面量之外的代码不进判定面：按整行判定会把相邻两个字面量之间的代码
    当成强调正文，`const masks = ["***", "***"];` 里两个掩码之间的 `", "` 恰好满足形态。
    """
    hits: list[tuple[int, str | None, str]] = []
    for offset, text in _ts_literals(src):
        if EMPHASIS.search(text):
            declared = _TS_DECLARED_NAME.findall(src, src.rfind("\n", 0, offset) + 1, offset)
            hits.append((src.count("\n", 0, offset) + 1, declared[-1] if declared else None, text))
    return hits


def test_no_internal_pointers_in_user_facing_text():
    """五个生产包与 steps/ 模板的非 docstring 字面量 + Midscene 源与 steps/ 模板的非注释行：一处内部指代都不许有。"""
    hits = _scan_python() + _scan_mts()
    assert not hits, (
        "产品面文案带了内部指代（使用者手里没有仓库）。改成「发生了什么 / 一句产品语言的为什么 / 怎么办」，"
        "设计判据搬进紧邻的注释或 docstring：\n  " + "\n  ".join(hits)
    )


def _unknown_reasons() -> list[str]:
    """边界检查判断不了时的全部原因片段：从 `run_dir.py` 的源码里取，凡交给 `FilesystemUnknown(...)` 的、凡作为 `BoundaryCheck(...)`
    第五个参数（`unknown_reason`）的字符串都算。名字按模块里的常量取值；f-string 的插值处代入一段系统错误文字（`os.strerror` 给出的
    那种）。从源码里取而不在这里列：新加的片段不会因为没有登记而漏过整句的检查。"""
    import os

    from gherkai_core.adapters.run_store import run_dir

    tree = ast.parse(Path(run_dir.__file__).read_text(encoding="utf-8"))
    sample_error = os.strerror(13)

    def text_of(node: ast.expr) -> str | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Name):
            value = getattr(run_dir, node.id, None)
            return value if isinstance(value, str) else None
        if isinstance(node, ast.JoinedStr):
            return "".join(v.value if isinstance(v, ast.Constant) else sample_error for v in node.values)
        return None

    reasons: list[str] = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)):
            continue
        if node.func.id == "FilesystemUnknown" and node.args:
            arg = node.args[0]
        elif node.func.id == "BoundaryCheck" and len(node.args) == 5:
            arg = node.args[4]
        else:
            continue
        text = text_of(arg)
        if text is not None and text not in reasons:
            reasons.append(text)
    return reasons


def test_every_unknown_reason_in_the_boundary_check_is_found():
    """取原因片段的那一步没有失效：每个模块级的原因常量都取到了，另有带系统错误文字的那几种。"""
    from gherkai_core.adapters.run_store import run_dir

    reasons = _unknown_reasons()
    assert {run_dir._OTHER_PLATFORM, run_dir._INCOMPLETE, run_dir._NO_MOUNT, run_dir._NO_QUERY} <= set(reasons), reasons
    assert any(r.startswith("读不到挂载信息：") for r in reasons) and any(r.startswith("查询文件系统失败：") for r in reasons)


def _report_dir_sentences() -> list[str]:
    """本机建 run 被拒与失败时 cli 拼出的整句：报告目录不合要求的几种（类型不在清单里、还不存在而上级的类型不在清单里、判断不了时
    每一种原因各一句）、锁不可用、暂存目录连续被占用。"""
    import errno

    from gherkai_cli import __main__ as m
    from gherkai_core.adapters.run_store import run_dir

    checks = [run_dir.BoundaryCheck(run_dir.Boundary.OUTSIDE, "/r/reports", "/r/reports", "nfs", None),
              run_dir.BoundaryCheck(run_dir.Boundary.OUTSIDE, "/r/reports", "/r", "smbfs", None)]
    checks += [run_dir.BoundaryCheck(run_dir.Boundary.UNKNOWN, "/r/reports", "/r", None, reason)
               for reason in _unknown_reasons()]
    failures = [run_dir.LifetimeLockUnavailable(errno.ENOLCK, "No locks available", "/r/reports"),
                run_dir.StagingContended("/r/reports", run_dir.STAGING_ATTEMPTS)]
    rejected = [m._filesystem_rejected_message(c) for c in checks]
    # 建 run 时被拒与前置检查里被拒是同一句
    assert [m._run_record_failure(run_dir.RunDirRejected(c), report_dir="/r/reports", run_id="r", created=False)
            for c in checks] == rejected
    return rejected + [m._run_record_failure(e, report_dir="/r/reports", run_id="r", created=False) for e in failures]


def test_report_dir_sentences_carry_no_internal_pointers_or_emphasis():
    """本机建 run 的拒绝与失败那几句是拼出来的（清单片段由放行清单拼出、原因片段来自边界检查），只扫字面量看不到整句：这里按实际
    给出的整句再判一次禁词与强调记号，另核它们不带内部的类型名与系统调用名。判断不了的那一句对每一种原因片段各判一次。"""
    internal = re.compile(r"RunDirRejected|LifetimeLock|StagingContended|BoundaryCheck|flock|fstatfs|mountinfo|fdinfo"
                          r"|filesystem_type|check_fd|run_dir|STAGING|\bINSIDE\b|\bOUTSIDE\b|\bUNKNOWN\b")
    sentences = _report_dir_sentences()
    assert len(set(sentences)) == len(sentences) == 2 + len(_unknown_reasons()) + 2
    for s in sentences:
        assert not FORBIDDEN.search(s) and not EMPHASIS.search(s) and not internal.search(s), s


def test_no_markdown_emphasis_in_user_facing_text():
    """同一扫描面上不许有成对的 `**…**`：终端与日志不渲染 markdown，使用者看到的是原样的星号。"""
    found: list[tuple[str, str | None, int, str]] = []
    for rel, tree in _python_files():
        found += [(rel, name, lineno, text) for lineno, name, text in _python_emphasis_hits(tree)]
    for rel, src in _mts_files():
        found += [(rel, name, lineno, text) for lineno, name, text in _mts_emphasis_hits(src)]
    hits = [f"{rel}:{lineno}: {text.strip()[:100]!r}" for rel, name, lineno, text in found
            if name is None or (rel, name) not in EMPHASIS_ALLOWED]
    assert not hits, (
        "用户可见字符串里有 markdown 强调记号（成对的 `**…**`），终端与日志不渲染 markdown、使用者看到的是原样的星号。"
        "删掉星号，需要强调时改用措辞（如以「注意：」开头、单独成句）。只写进 markdown 文件、不到终端与日志的字面量，"
        "或运行时的值不含强调、只是被插值代入误判的字面量，按文件与常量名登记进 EMPHASIS_ALLOWED 并注明理由：\n  "
        + "\n  ".join(hits)
    )
    stale = sorted(set(EMPHASIS_ALLOWED) - {(rel, name) for rel, name, _, _ in found})
    assert not stale, f"EMPHASIS_ALLOWED 里这些登记已找不到带强调记号的字面量，请删除：{stale}"


@pytest.mark.parametrize("text, hit", [
    ("**注意**", True),
    ("请先 **build** 镜像", True),
    ("***", False),                # 脱敏掩码：只有一串连续的星号
    ("***@", False),
    ("****", False),
    ("2 ** n ** 3", False),        # 字面量里写出的幂运算表达式，两侧留空格
    ("**/A/**/B", False),          # XCUITest 类链查询与 glob 里的 `**/` 路径段
    ("src/**/a/**", False),
    ("**/*.feature", False),
    # 只有一端紧挨空白或 `/` 的写法，分别核对首尾两侧的排除：上面的成对写法两端对称，少了任一侧的排除也照样不命中
    ("x ** y**2", False),
    ("x**2 + y ** 2", False),
    ("**/build**", False),
    ("a**b/**", False),
    ("ab***cd***", True),          # 已知误判：两串星号之间夹着文字，形态与 `***强调***` 无从区分，走例外登记
])
def test_emphasis_shape(text: str, hit: bool):
    """强调记号的形态：成对的 `**` 夹着文字才命中，掩码、幂运算符与 `**/` 路径段不命中。"""
    assert bool(EMPHASIS.search(text)) is hit, text


@pytest.mark.parametrize("source, hit", [
    ('f"**{x}**"', True),                        # 两组星号分在插值两侧，按整串判定才拦得到
    ('msg = f"请先 **{step}** 再提交"', True),
    ('msg = "**注意**"', True),
    ('f"{x}***{y}"', False),                     # 插值之间的掩码
    ('"""**docstring 里的强调放行**"""', False),
    # 插值代入造成的已知误判，走例外登记：运行时只有五颗星，代入后成为 `**x**`；两串星号之间夹着插值
    ('f"**{chr(42)}**"', True),
    ('f"{a}***{b}***"', True),
])
def test_emphasis_in_python_literals(source: str, hit: bool):
    """Python 侧的判定面：f-string 按整串判定（插值代入是启发式，已知误判也逐条固定），docstring 放行。"""
    assert bool(_python_emphasis_hits(ast.parse(source))) is hit, source


def test_emphasis_in_fstring_reported_once():
    """f-string 只按整串报一次，常量段里自带的成对星号不再单独报。"""
    assert len(_python_emphasis_hits(ast.parse('f"**注意** {x}"'))) == 1


@pytest.mark.parametrize("source, literals", [
    ('log("https://x", "**注意**");', ["https://x", "**注意**"]),     # 字面量里的 `//` 是内容，不是注释
    ("export const Q = `**/${A}/**/${B}`;", ["**/x/**/x"]),          # 类链查询里的 `/**/` 原样保留
    ('const g = "a/*b*/c"; // "d"', ["a/*b*/c"]),                    # 字面量里的 `/* */` 原样保留，注释里的引号不开启字面量
    ("/* it's */ log('ok');", ["ok"]),
    ("""const s = "a\\"b", t = 'it\\'s';""", ['a\\"b', "it\\'s"]),   # 转义的引号不闭合字面量
    ("log(`a ${f(`b ${c}`)} d`);", ["a x d", "b x"]),                # 嵌套的模板字符串单独列出
    ("log(`${ {k: '}'}.k }`);", ["x", "}"]),                          # `${…}` 在与它配对的 `}` 处结束
    ("const R = /'/g, s = 'y';", ["y"]),                            # 正则字面量里的撇号不开启字面量
    ('const R = /[/"]/g, s = "y";', ["y"]),                          # 字符类里的 `/` 不闭合正则字面量
    ('return /"/.test(s) ? "y" : "n";', ["y", "n"]),
    ("#!/usr/bin/env -S node --title='a b'\nlog('ok');", ["ok"]),   # 首行的 `#!` 按注释处理
])
def test_ts_literal_extraction(source: str, literals: list[str]):
    """`.mts` 词法扫描取出的字面量：注释与正则字面量不算字面量，字面量里形如注释的内容原样保留。"""
    assert [text for _, text in _ts_literals(source)] == literals


@pytest.mark.parametrize("source, hit", [
    ('log("请先 **build** 镜像");', True),
    ("log(`请先 **${step}** 再提交`);", True),                       # 两组星号分在插值两侧，按整个模板字符串判定
    ('log(`共 ${n} 项${n > 1 ? "，**注意**" : ""}`);', True),        # 嵌套在 `${…}` 里的字面量单独判定
    ("const y = 2 ** n ** 3;", False),
    ("const z = a**b**c;", False),                                   # 幂运算符在字面量之外，不留空格也不命中
    ('const masks = ["***", "***"];', False),                        # 两个掩码同在一行：两个字面量之间的代码不进判定面
    ("export const Q = `**/${A}/**/${B}`;", False),
    ("// **注释里的强调放行**", False),
    ("/** **JSDoc 里的强调放行** */", False),
    ('log("https://x", "**注意**");', True),                         # 字面量里的 `//` 不开启行注释
    ('const g = "src/*.ts"; log("**注意**"); // */', True),          # 字面量里的 `/*` 不开启块注释
    ("// it's\nlog(\"**注意**\");", True),                          # 注释里的撇号不开启字面量
    ("const R = /'/g; log(\"**注意**\");", True),                    # 正则字面量里只有一个撇号或一个双引号
    ('const R = /"/g; log("**注意**");', True),
    ('const R = /[/"]/g; log("**注意**");', True),
    ('if (s) return /"/.test(s) ? "**注意**" : "";', True),          # 紧跟在 `return` 之后的正则字面量
    ('x = typeof /"/ === "object" ? "**注意**" : "";', True),
    ('const r = n / 2, s = "/"; log("**注意**");', True),            # 标识符、`)`、`]` 之后的 `/` 是除号
    ('const r = (a + b) / 2, s = "/"; log("**注意**");', True),
    ('const r = a[i] / 2, s = "/"; log("**注意**");', True),
    ("const m = `${a}***${b}***`;", True),                           # 已知误判：插值之间夹着三颗星，走例外登记
])
def test_emphasis_in_mts_literals(source: str, hit: bool):
    """`.mts` 侧的判定面：一遍词法扫描后逐个字符串字面量判定，注释、正则字面量与字面量之外的代码都不进判定面。"""
    assert bool(_mts_emphasis_hits(source)) is hit, source


def test_emphasis_hits_carry_constant_name_for_registration():
    """例外登记按常量名查：Python 侧取赋值目标，`.mts` 侧取字面量起始行上、位于它之前的声明的名字。"""
    assert [name for _, name, _ in _python_emphasis_hits(ast.parse('MSG: str = f"**{x}**"'))] == ["MSG"]
    assert [(line, name) for line, name, _ in _mts_emphasis_hits('const A = 1;\nexport const MSG = "**注意**";')] == [
        (2, "MSG")]
    assert [name for _, name, _ in _mts_emphasis_hits('log("**注意**"); const B = 1;')] == [None]


@pytest.mark.parametrize("text, hit", [
    ("这次尝试记为待核", True),
    ("Create 晚到的结果不再记为待核，只记一行日志", True),   # 曾进了 worker 日志的那种写法
    ("结果未知的请求登记为待核", True),
    ("还有 1 个待核尝试", True),
    ("待核对的会话", False),                                   # 正常产品句
    ("这台设备记为待核对", False),
    ("待核", False),                                           # 裸词刻意不禁
])
def test_forbidden_shape_for_pending_attempt_wording(text: str, hit: bool):
    """待核尝试一族的禁用形态：「待核尝试」与「记为待核」命中，「待核对」与裸词「待核」不命中。"""
    assert bool(FORBIDDEN.search(text)) is hit, text


def _settle_sentences() -> list[str]:
    """run 处置的两个入口拼出的整句（ADR 0054 决策八）：每一种 reason 在各种结构字段下的原因与「处置」一栏、等待中的说明、处置之后的那一句
    （人读与 --json 两种）、暂存目录的原因、报告目录路径长度的两句、run 目录与报告目录不过边界检查时处置一侧的两句，以及管它的进程退出而
    run 未结束的那个尾句。由结构化的结果经生产代码拼出，覆盖每一个选句的分支。"""
    import errno
    from datetime import datetime, timezone

    from gherkai_cli import __main__ as m
    from gherkai_cli import render
    from gherkai_core.adapters.run_store import run_dir
    from gherkai_core.errors import UnsupportedDefinitionSchema
    from gherkai_runtime import compose, settle

    R, O, D = settle.Reason, settle.Outcome, settle.DefinitionRead
    deadline = datetime(2030, 1, 1, tzinfo=timezone.utc)
    unavailable = OSError(errno.ENOLCK, "No locks available")
    readable = {"definition": D.READABLE, "deadline": deadline}
    unreadable_defs = [{"definition": d} for d in (D.MISSING, D.MALFORMED)]
    checks = [run_dir.BoundaryCheck(run_dir.Boundary.OUTSIDE, "/r/reports/x", "/r/reports/x", "nfs", None)]
    checks += [run_dir.BoundaryCheck(run_dir.Boundary.UNKNOWN, "/r/reports/x", "/r/reports/x", None, reason)
               for reason in _unknown_reasons()]
    missing = [settle.ReportNotWritten(kind, f"说明片段 {i}") for i, kind in enumerate(settle.ReportMissing)]
    results = [
        settle.SettleResult("r", O.SKIPPED, R.OTHER_VERSION, D.OTHER_VERSION,
                            definition_error=UnsupportedDefinitionSchema(9, 1, cli_version="9.9.0")),
        settle.SettleResult("r", O.SKIPPED, R.OTHER_VERSION, D.OTHER_VERSION, definition_error=UnsupportedDefinitionSchema(0, 1)),
        settle.SettleResult("r", O.SKIPPED, R.UNREADABLE, state_error=ValueError("坏了"), **readable),
        settle.SettleResult("r", O.SKIPPED, R.ALREADY_FINISHED, **readable),
        *[settle.SettleResult("r", O.SKIPPED, R.UNSUPPORTED_FILESYSTEM, boundary=c, **readable) for c in checks],
        settle.SettleResult("r", O.SETTLED, R.ADVANCER_EXITED, report_written=True, **readable),
        *[settle.SettleResult("r", O.SETTLED, R.ADVANCER_EXITED, report_written=False, report_missing=x, **readable)
          for x in missing],
        settle.SettleResult("r", O.WOULD_SETTLE, R.PAST_DEADLINE, **readable),
        settle.SettleResult("r", O.SKIPPED, R.LOCK_HELD, lock=run_dir.LockState.HELD, **readable),
        *[settle.SettleResult("r", O.SKIPPED, R.LOCK_HELD, lock=run_dir.LockState.HELD, **d) for d in unreadable_defs],
        settle.SettleResult("r", O.SKIPPED, R.UNDETERMINED, lock=run_dir.LockState.UNAVAILABLE, lock_error=unavailable, **readable),
        *[settle.SettleResult("r", O.SKIPPED, R.UNDETERMINED, lock=run_dir.LockState.UNAVAILABLE, lock_error=unavailable, **d)
          for d in unreadable_defs],
        *[settle.SettleResult("r", O.SKIPPED, R.UNDETERMINED, **d) for d in unreadable_defs],
        settle.SettleResult("r", O.SKIPPED, R.WITHIN_DEADLINE, **readable),
    ]
    local = m._Backend(report_root=Path("/r/reports"))
    cloud_target = compose.resolve_cloud_target(prefix="p-", region="us-east-1")
    cloud = m._Backend(cloud=cloud_target, report_dir="reports")
    out: list[str] = []
    for r in results:
        out += [render.settle_reason_text(r, cloud=c) for c in (False, True)] + [render.settle_outcome_text(r)]
        if m._wait_notice_key(r) is not None:
            out.append(m._wait_notice("r", r))
        if r.reason is R.UNDETERMINED and r.lock is run_dir.LockState.UNAVAILABLE and r.deadline is None:
            out.append(m._wait_undecidable_message("r", r, Path("/r/reports")))
        if r.reason is R.UNDETERMINED and r.lock is None:
            out.append(cloud.undecidable("r", r))
        if r.outcome is O.SETTLED:
            out += [s for c in (False, True) for s in (m._settled_notice(r, machine=False, cloud=c),
                                                       m._settled_notice(r, machine=True, cloud=c)) if s is not None]
            out.append(m._settled_but_not_shown(r, m._run_not_found("r")))
    for backend in (local, cloud):
        out += [backend.unreadable_state("r", ValueError("坏了")), backend.not_found("r")]
        out += [m._wait_interrupted_notice("r", backend, settled=s) for s in (False, True)]
        for kind in settle.RecordFailure:
            for flags in ({}, {"jobs_object_unavailable": True}, {"write_uncertain": True}):
                failure = settle.RecordAccessFailed(kind, OSError("坏了"), run_id="r", **flags)
                out += [m._wait_record_failure_message("r", failure, backend),
                        m._settle_access_failure(backend, failure, processed=True, single=False),
                        m._settle_access_failure(backend, failure, processed=False, single=True),
                        m._settle_access_failure(backend, settle.RecordAccessFailed(kind, OSError("坏了"), **flags),
                                                 processed=False, single=False)]
    out += [m._status_interrupted_notice("r"), m._SETTLE_NONE_LISTED,
            compose.report_prefix_mismatch(report_dir="mine", function="p-kicker", configuration={}),
            compose.lambda_probe_failure("p-kicker", "p-", _client_error("ResourceNotFoundException")),
            compose.lambda_probe_failure("p-kicker", "p-", _client_error("AccessDeniedException")),
            compose.runs_table_probe_failure("p-runs", "p-", _client_error("ResourceNotFoundException")),
            compose.runs_table_probe_failure("p-runs", "p-", _client_error("AccessDeniedException")),
            compose.missing_resource("ECS cluster", "p-cluster", "p-"),
            compose.unreadable_resource("ECS task definition", "p-novaact-worker", "p-", _client_error("ThrottlingException")),
            compose.table_probe_failure(compose.EVENTS_TABLE_KIND, "p-events", "p-", _client_error("ResourceNotFoundException")),
            render.OVERDUE_HINT,
            m._cloud_create_failed(cloud_target, _client_error("AccessDenied")),
            m._reserved_report_prefix_message(SimpleNamespace(report_dir="definitions/x"), "definitions")]
    out.append(m._unreadable_state_message("r", ValueError("坏了"), Path("/r/reports")))
    sweeps = [run_dir.StagingSweep("n", run_dir.StagingOutcome.SKIPPED, skip, boundary=checks[0], error=unavailable)
              for skip in run_dir.StagingSkip]
    sweeps.append(run_dir.StagingSweep("n", run_dir.StagingOutcome.SKIPPED, run_dir.StagingSkip.UNSUPPORTED_FILESYSTEM,
                                       boundary=checks[1]))
    out += [render.staging_reason_text(s) for s in sweeps]
    out += [m._report_dir_too_long_message(compose.ReportDirPathTooLong("/r/reports", 471, 470)),
            m._report_dir_too_long_message(compose.ReportDirNameTooLong("/r/reports", "x" * 300))]
    for c in checks:
        out += [m._filesystem_rejected_message(c, subject=m._RUN_DIR, outcome=m._WAIT_REJECTED_OUTCOME),
                m._filesystem_rejected_message(c, outcome=m._SETTLE_REJECTED_OUTCOME)]
    out += [m._unended_run_remedy("r", report_dir="/r/reports", again=again) for again in (m._AGAIN_RUN, m._AGAIN_SUBMIT)]
    return out


def _client_error(code: str):
    from botocore.exceptions import ClientError

    return ClientError({"Error": {"Code": code, "Message": code}}, "GetFunction")


def test_settle_sentences_carry_no_internal_pointers_or_emphasis():
    """处置一侧拼出的整句同样按实际给出的样子判一次禁词与强调记号，另核它们不带内部的取值名、类型名与函数名（如 `lock_held`、
    `ReportMissing`、`settle_run`）：说明只描述，取值名只出现在 --json 里。"""
    internal = re.compile(r"advancer_exited|past_deadline|lock_held|undetermined|within_deadline|other_version|already_finished"
                          r"|unsupported_filesystem|unreadable|would_settle|definition_unreadable|detail_missing|record_unreadable"
                          r"|access_failed|SettleResult|ReportMissing|ReportNotWritten|DefinitionRead|RunGone|settle_run"
                          r"|probe_run_dir|sweep_staging|StagingSkip|UnsupportedDefinitionSchema|REPORT_DIR_MAX_BYTES|flock"
                          r"|\bINSIDE\b|\bOUTSIDE\b|\bUNKNOWN\b|\bNone\b")
    sentences = _settle_sentences()
    assert len(sentences) > 40
    for s in sentences:
        assert not FORBIDDEN.search(s) and not EMPHASIS.search(s) and not internal.search(s), s


# ---- deploy 的数据版本检查与 cdk 之后重读给出的整句 ----

def _deploy_data_version_sentences(monkeypatch) -> list[str]:
    """deploy 与 --diff 的数据版本检查在判定表各分支上实际输出的整段（表头、三行、事实句与结尾由几处拼成，只扫字面量看不到整段；
    检查把说明写到标准错误，取的是这一次调用写出的整个标准错误），以及 cdk 之后的三步开头重读比不上与读取失败时的那一句。后端读取经
    替身给出，输出取自真实的 provider 与部署四步的拼法。"""
    import json

    from botocore.exceptions import ClientError
    from gherkai_deploy_aws import cli as provider_cli
    from gherkai_deploy_aws import names, workers
    from gherkai_deploy_aws.cli import Provider
    from gherkai_runtime import compose, data_versions, textui

    monkeypatch.setattr(textui, "use_color", lambda: False)
    monkeypatch.setattr(textui, "output_width", lambda: textui.NO_WRAP_WIDTH)
    local = data_versions.local_data_versions()

    def error(code, op="GetParameter"):
        return ClientError({"Error": {"Code": code, "Message": code}}, op)

    class Ssm:
        meta = SimpleNamespace(region_name="us-east-1")

        def __init__(self, values):
            self.values = values

        def get_parameter(self, Name):  # noqa: N803
            value = self.values.get(Name.split("backend/", 1)[1])
            if value is None:
                raise error("ParameterNotFound")
            if isinstance(value, BaseException):
                raise value
            return {"Parameter": {"Value": value}}

    class Ddb:
        def __init__(self, table, count=0):
            self.table, self.count = table, count

        def describe_table(self, TableName):  # noqa: N803
            if isinstance(self.table, BaseException):
                raise self.table
            return {"Table": self.table}

        def query(self, **kw):
            if isinstance(self.count, BaseException):
                raise self.count
            return {"Count": self.count}

    def index(status="ACTIVE", name=names.RUNS_STATUS_GROUP_GSI):
        return {"GlobalSecondaryIndexes": [{"IndexName": name, **({"IndexStatus": status} if status else {})}]}

    bumped = json.dumps({**local, names.RUN_RECORD_FORMAT_FIELD: local[names.RUN_RECORD_FORMAT_FIELD] + 1})
    interface = json.dumps({**local, names.BACKEND_INTERFACE_FIELD: local[names.BACKEND_INTERFACE_FIELD] + 1})
    # (数据版本参数, 版本戳, runs 表, (deploy 的退出码, --diff 的退出码))：判定表的每个分支至少一份。读不到数据版本参数与计数失败时
    # 两者都以 2 结束；数出 0 个未结束的 run 时都不拦；数出多于 0 个或数不出（表不在、索引不在或正在删除、后端无值、读不懂、接口版本
    # 也要变）时 deploy 以 2 结束，--diff 不拦
    cases = [
        (error("AccessDeniedException"), "1.5.2", None, (2, 2)),
        (bumped, "1.5.2", Ddb(index(), 0), (None, None)), (bumped, names.UNKNOWN_RELEASE_VERSION, Ddb(index(), 3), (2, None)),
        (bumped, None, Ddb(error("ResourceNotFoundException", "DescribeTable")), (2, None)),
        (bumped, error("ThrottlingException"), Ddb(index(name="other")), (2, None)),
        (bumped, "1.5.2", Ddb(index("DELETING")), (2, None)),
        (bumped, "1.5.2", Ddb(index("CREATING")), (2, 2)), (bumped, "1.5.2", Ddb(index("ARCHIVING")), (2, 2)),
        (bumped, "1.5.2", Ddb(index(None)), (2, 2)),
        (bumped, "1.5.2", Ddb(error("AccessDeniedException", "DescribeTable")), (2, 2)),
        (bumped, "1.5.2", Ddb(index(), error("ThrottlingException", "Query")), (2, 2)),
        (interface, "1.5.2", None, (2, None)), (None, None, None, (2, None)), ("not json", "1.5.2", None, (2, None)),
    ]
    target = compose.resolve_cloud_target(prefix="p-", region="us-east-1")
    # 返回值里的比较结果怎样算由数据版本自己的用例核，这里按要素比：是一次读数的比较结果；读不到数据版本参数时没有比较结果
    comparison = matching("<一次读数的比较结果>", lambda c: type(c) is data_versions.DataVersionsComparison)
    out = []
    for raw, stamp, ddb, codes in cases:
        values = {names.DATA_VERSIONS_KEY: raw, names.BACKEND_VERSION_KEY: stamp}
        monkeypatch.setattr(provider_cli, "_make_ssm_client", lambda values=values, **kw: Ssm(values))
        monkeypatch.setattr(provider_cli, "_make_ddb_client", lambda ddb=ddb, **kw: ddb)
        for preview, code in zip((False, True), codes):
            got = call_exit(Provider._check_data_versions, SimpleNamespace(), target, version="1.6.0", stack_exists=True,
                            preview=preview)
            # 取样的是标准错误，禁词与内部名由用例逐条扫，这里只要它不为空；返回值与标准输出照判定表整份核过，检查在写完说明之后
            # 抛出、退出码不对或往标准输出写字时用例因此失败
            assert typed(got) == CallExit((code, None if isinstance(raw, BaseException) else comparison), "",
                                          matching("<不为空的说明>", lambda e: type(e) is str and e != "")), got
            out.append(got.err)
    with_values = data_versions.BackendDataVersions(prefix="p-", region="us-east-1", found=True, values=json.loads(bumped))
    for backend in (with_values, data_versions.BackendDataVersions(prefix="p-", region="us-east-1", found=False),
                    data_versions.BackendDataVersions(prefix="p-", region="us-east-1", found=True, excerpt="oops")):
        out.append(data_versions.deploy_after_cdk_message(
            data_versions.compare_data_versions(backend), cli_version=None,
            release=data_versions.BackendRelease(data_versions.ReleaseRecord.RECORDED, value="1.5.2")))
    failed = data_versions.DataVersionsReadError(path="/p-backend/data-versions", region="us-east-1",
                                                 error=error("AccessDeniedException"))
    out.append(f"{failed.fact}\n{workers._steps_unfinished(target, provider='aws')}")
    return out


def test_deploy_data_version_sentences_carry_no_internal_pointers_or_emphasis(monkeypatch):
    """deploy 数据版本检查在各分支上的整段输出与 cdk 之后重读的那几句：按实际给出的样子判一次禁词与强调记号，另核它们不带内部的
    类型名、取值名与函数名（如 `LiveRuns`、`RunListIndexState`、`queryable`、`None`）：说明只描述。"""
    internal = re.compile(r"LiveRuns|RunListIndexState|ReleaseRecord|BackendRelease|BackendDataVersions|DataVersionsReadError"
                          r"|queryable|run_record_format|worker_protocol|backend_interface|ClientError"
                          r"|_check_data_versions|_count_live_runs|\bNone\b|\bTrue\b|\bFalse\b")
    sentences = _deploy_data_version_sentences(monkeypatch)
    assert len(sentences) == 32 and all(sentences)
    for s in sentences:
        assert not FORBIDDEN.search(s) and not EMPHASIS.search(s) and not internal.search(s), s


# ---- 事件协议违约与事件流截断给出的整句 ----
# 违约句回显取值、终结函数与 explain 把截断的原因接进说明、推进 Lambda 的日志代入 run 与 task 的标识，字面量扫描都看不到整句。样本由
# `_event_protocol_sentences.py` 从生产代码生成（各组怎样取见那里各函数的说明）；原错误的文字按设计原样带在说明里，样本里已换成标记，
# 这里只核固定的部分。回显的长度与脱敏由字段变异护栏核，这里不重复。

# 禁词表与强调记号之外另核的内部名，ASCII 词界只看两侧的 ASCII 字母、数字与下划线（紧挨中文的类名照样认得出）：
# - 五个生产包里定义的名字（类名、函数名、模块级的名字、类里声明的字段名），由 `_defined_internal_names` 从语法树取，不手写名单：
#   手写的名单只守写下的那几个，名单之外的内部名一律放过；
# - 源文件名（`project.py` 这类）；
# - 定义之外的几个：终结函数的入参名、停止原因的取值名（fault 是停止原因的取值，产品面说「事件流截断」）与 Python 的 None；
# - Python 的异常类名（以 Error、Exception、Warning 结尾的大写开头的词）与回溯；
# - JSON 解析器与 UTF-8 解码器的报错片段：违约句只写哪一种事件、哪一个字段、不合哪一条，解析器的原错误不进说明。
_ASCII_START = r"(?<![A-Za-z0-9_])"
_ASCII_END = r"(?![A-Za-z0-9_])"
PROTOCOL_INTERNAL = re.compile(
    rf"{_ASCII_START}(?:stop_reason|timeout_cause|abort_cause|fault|None){_ASCII_END}"
    rf"|{_ASCII_START}[A-Za-z0-9_]+\.py{_ASCII_END}"
    rf"|{_ASCII_START}[A-Z][A-Za-z0-9]*(?:Error|Exception|Warning){_ASCII_END}|Traceback|File \""
    r"|Expecting |line \d+ column \d+|\(char \d+\)|Extra data|Unterminated string|Invalid control character|Invalid \\escape"
    r"|codec can't|can't (?:de|en)code|invalid (?:start|continuation) byte|surrogates not allowed|maximum recursion depth"
    r"|Out of range float"
)
_IDENTIFIER = re.compile(rf"{_ASCII_START}[A-Za-z_][A-Za-z0-9_]*{_ASCII_END}")
# 收进内部名的定义只取像标识符的：至少 6 个字符，并且以下划线开头、词中带下划线或小写字母（或数字）后接大写字母。普通的英文词
# （status、release、deadline）与短名不收：它们在产品句里是正常的词，与同名的定义撞上不说明句子带了内部名
_IDENTIFIER_SHAPED = re.compile(r"^_|[A-Za-z0-9]_[A-Za-z0-9]|[a-z0-9][A-Z]")


def _protocol_names() -> frozenset[str]:
    """协议里的名字：事件类型名、各事件认识的键（含 votes、cost 这类子表里的）与 events 表条目的属性名。违约句要点名它们，生产代码里
    同名的定义（如类里声明的字段 `time_worked_s`）不算内部名。"""
    from gherkai_core import wire
    from gherkai_core.adapters import fargate_engine as fe

    def keys(fields) -> list[str]:
        return [k for f in fields for k in (f.key, *keys(f.fields))]

    names = set(wire.EVENT_SPECS)
    for spec in wire.EVENT_SPECS.values():
        names.update(keys(spec.fields))
    names.update((fe.PK_ATTR, fe.SK_ATTR, fe.BODY_ATTR, fe.EXPIRES_AT_ATTR, fe.ITEM_TYPE_ATTR))
    return frozenset(names)


@functools.cache
def _defined_internal_names() -> frozenset[str]:
    """五个生产包里定义的名字（`features/steps/` 的模板是使用方复制走的代码，不算）：类名、函数名（含方法与嵌套定义）、模块级赋值的
    名字与类体里声明的字段名。只收像标识符的（`_IDENTIFIER_SHAPED`），剔除协议里的名字。"""
    names: set[str] = set()
    for rel, tree in _python_files():
        if rel.startswith("features/"):
            continue
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.add(node.name)
            if isinstance(node, ast.ClassDef):
                names.update(s.target.id for s in node.body if isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Name))
        for stmt in tree.body:
            targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target] if isinstance(stmt, ast.AnnAssign) else []
            names.update(t.id for t in targets if isinstance(t, ast.Name))
    return frozenset(n for n in names if len(n) >= 6 and _IDENTIFIER_SHAPED.search(n)) - _protocol_names()


# 说明与日志是整句：箭头不当谓语用（ADR 0045 决策六），改成动词连接的句子
_ARROW = re.compile("→")


def _protocol_sentence_hit(text: str) -> str | None:
    """一句样本命中的第一处：禁词表、强调记号、上面的规则、拿来当谓语的箭头或生产代码里定义的名字；都不命中为 None。"""
    for rule in (FORBIDDEN, EMPHASIS, PROTOCOL_INTERNAL, _ARROW):
        if m := rule.search(text):
            return m.group()
    defined = _defined_internal_names()
    return next((name for name in _IDENTIFIER.findall(text) if name in defined), None)


_PROTOCOL_GROUPS = {
    "violation": lambda root, holder: protocol_sentences.violation_sentences(),
    "fixed": lambda root, holder: protocol_sentences.fixed_sentences(),
    "entry_shape": lambda root, holder: protocol_sentences.entry_shape_sentences(),
    "write_failure": lambda root, holder: protocol_sentences.write_failure_sentences(),
    "termination": lambda root, holder: protocol_sentences.termination_messages(),
    "explain_local": lambda root, holder: protocol_sentences.explain_local_reasons(root, lock_holder=holder),
    "explain_cloud": lambda root, holder: protocol_sentences.explain_cloud_reasons(),
    "report_dir_not_utf8": lambda root, holder: protocol_sentences.report_dir_not_utf8_sentence(root),
    "report_index_notes": lambda root, holder: protocol_sentences.report_index_notes(root),
    "reconciler": lambda root, holder: protocol_sentences.reconciler_texts(),
}


@pytest.mark.parametrize("group", list(_PROTOCOL_GROUPS))
def test_event_protocol_sentences_carry_no_internal_names(group, tmp_path, lock_holder):
    """事件协议违约与事件流截断给出的每一句：不带内部指代、强调记号、生产代码里定义的名字与源文件名、Python 的异常类名与回溯、解析器的
    报错片段。"""
    samples = _PROTOCOL_GROUPS[group](tmp_path, lock_holder)
    assert samples, f"{group} 一句样本都没有取到"
    hits = [f"{s.label}：命中「{hit}」：{s.text[:300]}" for s in samples if (hit := _protocol_sentence_hit(s.text))]
    assert not hits, (
        "这些说明带了使用者读不懂的内部名或报错片段。改成「发生了什么 / 一句产品语言的为什么 / 怎么办」，内部名留在注释或 docstring：\n  "
        + "\n  ".join(hits)
    )


def test_event_protocol_samples_reach_what_they_claim():
    """取样的那一步没有失效：四句固定句都取到了；违约句覆盖字段表里的每一种事件；条目形态四个属性各取每种类型标记、不认识的形态与缺席
    （item_type 缺席是合规的条目，不出句子）；终结函数的每一种情形都有两类截断原因各三句；推进 Lambda 的每一种日志前缀、停不下时的那一行
    与按截断停的停止原因都取到了。"""
    from gherkai_core import project, run_deadline, wire
    from gherkai_core.adapters.event_log import ddb

    fixed = {s.text for s in protocol_sentences.fixed_sentences()}
    assert {wire._NOT_UTF8, wire._NOT_JSON, wire._TOO_DEEP, wire._NUMBER_TOO_LONG} <= fixed, fixed
    violations = [s.text for s in protocol_sentences.violation_sentences()]
    assert [t for t in wire.EVENT_SPECS if not any(v.startswith(f"worker 异常：{t} ") for v in violations)] == []
    assert len(protocol_sentences.entry_shape_sentences()) == 4 * (len(ddb._TYPE_TAGS) + 2) - 1
    situations = 2 + len(get_args(run_deadline.TimeoutCause)) + len(get_args(project.AbortCause))
    assert len(protocol_sentences.termination_messages()) == situations * 2 * 3
    lines = [s.text for s in protocol_sentences.reconciler_texts()]
    prefixes = ("truncated-stop: ", "truncated-noop: ", "truncated-converge: ", "truncated: ", "timeout-stop: ", "timeout-converge: ",
                "timeout-noop: ")
    assert [p for p in prefixes if not any(line.startswith(p) for line in lines)] == []
    assert any("没有全部停下" in line for line in lines) and "gherkai: the worker sent an invalid event; stopping its task" in lines


@pytest.mark.parametrize("text, hit", [
    ("worker 异常：EventProtocolViolation: 事件行不是 JSON", True),
    ("worker 异常：Expecting value: line 1 column 1 (char 0)", True),
    ("worker 异常：'utf-8' codec can't decode byte 0xff in position 0: invalid start byte", True),
    ("事件流记录在补取时意外出错：JSONDecodeError", True),
    ("读端出错的ValueError", True),                     # 紧挨中文的类名
    ("stop_reason 为 fault", True),
    ("Traceback (most recent call last):", True),
    ("收到 None", True),
    ("worker 异常：事件行不是 JSON", False),
    ("事件条目的 body 属性须为字符串，实际类型为 NULL", False),
    ("worker 异常：step_done 的 cost.time_worked_s 须为不超过 2 的 53 次方的非负有限数，收到 null", False),
    ("gherkai: the worker sent an invalid event; stopping its task", False),
    ("truncated-noop: run=r scope=s 的事件流在一条不合协议的事件处截断", False),
    ("default 与 engine_error 不是内部名", False),       # fault、Error 只在 ASCII 词界上算
    ("（JobResult.message 由 project.py 的 reduce_event 拼出）", True),  # 名单之外的类名、函数名与源文件名
    ("由推进步骤的_stop_truncated停下", True),              # 紧挨中文的私有函数名
    ("worker 异常：session_closed 的 release 须为 \"confirmed\" 或 \"unconfirmed\"", False),  # 与定义同名的普通词
])
def test_protocol_internal_shape(text: str, hit: bool):
    """事件协议违约那一组另核的内部名：生产代码里定义的名字、源文件名、取值名、Python 的异常类名与解析器的报错片段命中，产品句与协议
    的字段名不命中。"""
    assert (_protocol_sentence_hit(text) is not None) is hit, text


def test_defined_internal_names_reach_the_definitions():
    """内部名从定义取的那一步没有失效：异常类、类、函数、方法、模块级常量与私有函数、类里声明的字段都收进来了（含曾经手写进名单的
    那些）；协议里的名字与普通的英文词没有收进来。"""
    names = _defined_internal_names()
    expected = {
        "EventProtocolViolation", "EventLineUnparseable", "EventRecordWriteFailed", "EventStreamFailed", "DdbEventLog", "SqliteEventLog",
        "event_from_line", "decode_event_line", "finalize_job", "append_truncation_note", "append_release_hint", "truncate_scope",
        "recover_from_events", "RecoveredScope", "TickResult", "TickOutcome", "truncated_running", "TRUNCATION_CHECK_HINT",
        "EVENT_SPECS", "FieldSpec", "ReportDirNotUtf8", "_TRUNCATED_STOP_REASON", "_decode_worker_item", "_recovery_defect",
        "_explain_recover", "_stop_truncated", "_stop_listed_task", "JobResult", "reduce_event", "record_truncation",
    }
    assert sorted(expected - names) == []
    assert sorted({"scope_done", "session_closed", "scopeId", "time_worked_s", "item_type", "status", "release"} & names) == []
