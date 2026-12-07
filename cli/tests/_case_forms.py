"""查测试代码里与「用例的形态」不合的写法：按语法树加导入解析认出能机械判定的几种，逐条给出位置。

用例的形态（docs/ai-eng/peer-review.md 第一节「代码关口」条，各入口的取法见 cli/tests/_exits.py 模块头）：从使用者所用的入口进入；
出口整份与测试里独立写出的期望相比；异常比确切的类型与整句；读子进程的输出与被测代码写下的文件取字节、按 UTF-8 严格解码。这里查
其中按语法就能判定的部分。各条规则的短名稳定，清理与登记都引用它，一句说明在 `RULES`：

- entry-main：调用解析到 `gherkai_cli.__main__.main` 的，不论导入成什么名字、写在哪里。
- entry-worker-main：调用解析到 Nova Act worker 的入口函数的（`WORKER_MAINS`：`gherkai_worker_novaact.run_scope.main`，与
  `gherkai_worker_novaact.__main__` 转出的同一个函数），认法同 entry-main。在测试进程里执行的把入口函数本身交给 `main_exit`
  （`main_exit(rs.main, argv, stdin=…)`，不调用它，所以不报；包一层再调用的照报），起真实子进程的经 `novaact_worker_exit`。
- entry-lambda：调用部署的 stack 登记的 Lambda 入口（`LAMBDA_HANDLERS`，取自 stack.py 里 `handler="模块.函数"` 的写法）。写在 lambda
  里的，与写在只作为 lambda_exit 第一个参数出现的函数里的不报：那是交给 lambda_exit 的入口。
- entry-readouterr：名为 capsys、capfd、capsysbinary、capfdbinary 的参数的 `readouterr()`。
- entry-subprocess：`subprocess.check_output`、`getoutput`、`getstatusoutput`，与带 `capture_output=True` 或 stdout、stderr 是
  `subprocess.PIPE` 的 `subprocess.run`。
- entry-popen：stdout 或 stderr 是 `subprocess.PIPE` 的 `subprocess.Popen`。
- exit-partial：断言（assert 的条件，与体里调用 pytest.fail 的 if 的条件）核的值是共用入口的出口的一部分，或记下的调用与文件操作
  （`aws_requests(...)` 的返回值，with 语句里 `file_ops(...)`、`spawns(...)` 给出的列表）的一部分；记录的整份列表与出口一样整份比
  才放行，只取某个字段的推导式（`[s.args for s in spawned]`）也是取一部分。取一部分的写法：in 或
  not in 在出口里找（出口是要找的一项、另一边是字面量的也算），startswith、endswith、count、index、find、rfind、rindex、len、filter、
  get、keys、values 与 re 的 search、match、fullmatch、findall、finditer（编译好的正则的同名方法也算），取下标、切片或属性（按位置或
  名字取出口这个元组的字段除外），推导出的各项是出口里的内容时在推导式的条件里筛过，strip、rstrip、lstrip。改写与切开整段文字的
  （replace、lower 一类字符串方法，str、repr、sorted 一类内建函数，re.sub，加号、join 与 f-string 的拼接；split 一族、partition、
  rpartition、items、enumerate 与 re.split）不取一部分，json_doc、json_lines 读出的值的 `.value` 整份取出它包着的值，结果都仍是那个
  出口，之后再取一部分的照报。辅助取回的 `Raised`（`outcome(...)` 的结果，`call_exit(...)` 与 `lambda_exit(...)` 的 `.value`，日志
  记录的 `.exc`）带着的异常本体 `.error` 不在出口的相等之内：取到它、再从它取字段、`__cause__` 与 `response` 的写法不报，一路经过的
  下标与字段也不报（约定的写法是先整份比 `Raised`，再从本体取）。来源在一个函数之内按赋值、for 的绑定与推导式追踪，命中报在每一处
  取一部分的地方（同一处只报一次，写在赋值里的报在赋值那一行）。断言里只看被核的值所到的地方：== 与 != 的左边，in 与 not in 被查找
  的一边（另一边是字面量时两边都看），别的比较的两边，以及经过逻辑运算、算术、字面量的容器、f-string、条件表达式的两个分支、下标与
  属性的对象、方法的对象、推导出的各项、内建函数、typed 与读出口的共用辅助的参数所到的地方。不看的：== 与 != 的右边（期望：出口里不受控的要素取出来代入期望，按要素比），
  别的函数调用的参数（输入：取出的一部分交给下一条命令或别的辅助，推导出的各项是这样的调用时迭代的出口也是输入），条件表达式的条件与
  推导式的条件（只决定怎样改写、筛哪些）。
- raises：`pytest.raises` 的类是 Exception 的子类，元组里有一个就算。类经导入、本文件里的类定义、只赋值一次的局部变量、条件表达式与
  parametrize 的值解析；SystemExit、KeyboardInterrupt、BaseException、pytest.fail.Exception 不是 Exception 的子类，不报。
- json-loads：`json.loads` 读共用入口的出口或读回的文件内容（read_text、read_bytes 读出的与它解码出的文字，打开的文件 read 出的，
  目录快照 `tree(...)` 的条目的 `data` 与它解码出的文字），`json.load` 读打开的文件。读回的文件改用 `json_doc(文字, end="")`。
- read-text：`.read_text(`，与以文本方式读的 open：内建的与 io.open；路径对象的 open 要带 encoding、errors 或 newline，或是对路径
  运算、Path 构造的结果调用。改为取字节、按 UTF-8 严格解码（`path.read_bytes().decode("utf-8")`），或取 `tree(...)` 的条目的 `data`。
- expected-dataclass：期望一侧构造生产的数据类时带位置参数，或没有按关键字给全 `__init__` 的各参数（带 `**` 的不报）。
- expected-constant：期望一侧直接用到生产模块的模块层大写常量（顺着 from 导入找到定义它的模块），而全部测试里没有一条断言拿这个
  常量与字面量整份相等：`常量 == 字面量`（两边各可包一层 typed，元组与列表逐项对应），字面量可以是 frozenset、set、tuple、list、
  dict 包着的字面量。

期望一侧：断言里 == 与 != 的右边（`实际 == 期望` 的写法），in 与 not in 的两边里另一边不是字面量的那一边。从那里经过字面量的容器、
f-string、运算、条件表达式的两个分支、类的构造（名字以大写字母开头的调用）、typed、共用辅助的出口与记录的类型（`Exit`、`CallExit`、
`FileOp`、`File` 一类）、按要素比的匹配对象（`matching`、`matching_text`）与 `Raised.of`（这几种不论导入成什么名字）、内建的类型转换、
字符串的方法；名字顺着只赋值一次的绑定与 parametrize 的值找；不进别的函数调用，那是被测的调用，它的参数是输入。

仓库里的文件：路径由 `__file__` 或测试辅助模块里由它推出的仓库路径常量（`REPO_PATHS`）推出（经赋值、for 与 with 的绑定、属性、下标、
运算、f-string 与调用追溯）的，是用例的输入，不是被测代码写下的文件，read-text 与 json-loads 不报；这样的目录的 `tree(...)` 快照
同此。

判定的边界：每条规则只报按语法就能确定的。名字解析不出（局部变量另有别的赋值、经 `getattr` 或 `importlib` 取得）、来源追踪不到
（经参数传进辅助函数、跨文件的辅助与 conftest 里的夹具）、类拿不到（测试辅助模块里定义的异常、`type(x)`）的都不报，漏给读的人，
不出误报。出口的来源在一个函数之内按赋值追踪：共用入口（`SHARED_ENTRIES`）的返回值、它的各字段与解包出的名字、经 `SHARED_READERS`
里的 json 一类读出的值、记下调用与文件操作的共用辅助（`SHARED_RECORDERS`）给出的记录（返回的，与 with 语句或 ExitStack 的
`enter_context` 给出的；with 绑定到名字之外的目标上的不追踪）、本文件里只是转交它们的函数与同一文件里的夹具的返回值；名字的每一处
赋值都来自同一种来源时才算。读回的文件内容同样在一个函数之内追踪，目录快照（`SHARED_READERS` 里的 snapshot 一类）经取下标、get、
values、items 与 for 的绑定到条目，标注为 `File` 的参数也是条目。
异常类与生产数据类的判定要导入它们（仓库的解释器里装着生产包）；测试辅助模块与 tools/ 里的模块不导入，命令行与测试进程里的判定
因此相同。

工具不判定、只能靠读的写法：期望由生产函数拼出；用例的输入是不是基准点名的那一个；枚举成员或类当作期望；比的是不是出口（读回的
内部对象）；在辅助函数里对参数做的局部断言，出口的一部分交给辅助函数之后再比（`_without_frames(got.out[2:]) == …`）；只比出口的一个
字段、不比其余各项（`.code == 0` 而两条流不比）；`splitlines()` 之后整份比（末尾有没有换行比不出，单独的回车、换页符、U+2028 一类
也被当作行尾）；出口是要找的一项、另一边不是字面量（`run_id in 某个集合`）；核出口的只是条件表达式或推导式的条件，得出的值不是出口
里的内容（`("ok" if "x" in got.out else "no") == "ok"`、`[1 for line in 出口的各行 if "x" in line]`）；== 反过来写（期望在左边）时
左边的期望与右边的实际。

例外是登记的：确有理由保留某种写法的文件按「文件、规则、理由」登记在 `REGISTERED`，工具对登记过的文件与规则不报。共用入口、交给
子进程执行的驱动脚本与各护栏自己的实现即是这样：它们就是那个入口或那个检查，换不成共用辅助。现有的旧写法不靠登记放行，它们记在
「尚有旧写法」的登记表 cli/tests/case_forms_pending.txt 里，由护栏 cli/tests/test_case_forms.py 核对，表的说明写着怎样生成。

用法（在仓库根目录，用仓库的解释器）：

    python cli/tests/_case_forms.py <文件或目录…>              逐条打印命中：`路径:行: 规则 · 所在的顶层函数或类 · 那一行`
    python cli/tests/_case_forms.py --summary <文件或目录…>    按文件与规则给个数，每行 `路径<TAB>规则<TAB>个数`（登记表的格式）
    python cli/tests/_case_forms.py --json <文件或目录…>       机读的清单：对象的列表，键为 file、line、scope、rule、text

模块层的命中没有所在的函数，逐条打印时省去那一段，--json 里 scope 为空字符串。目录按 git 列出的文件展开（已跟踪的与未被忽略的新
文件），取其中全部的 `.py`：测试文件之外，辅助模块、conftest 与交给子进程执行的脚本同样要查；仓库之外的文件逐个给出。仓库里的文件
按相对于仓库根目录的路径给出，仓库之外的按解析之后的绝对路径。「期望里的生产常量」是否已有字面量钉住，按仓库五个测试目录里的
全部 Python 文件与给出的文件判定。有命中退出码 1，没有 0；自身出错
（路径不存在、不是 Python 文件、不是 UTF-8、语法错误、仓库不是 git 工作区、git 启动不了或失败）退出码 2。

模块顶层只依赖标准库。
"""
from __future__ import annotations

import argparse
import ast
import builtins
import importlib
import importlib.util
import inspect
import json
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, NamedTuple, Sequence

REPO = Path(__file__).resolve().parents[2]

# 五个 Python 测试目录
TEST_DIRS = ("cli/tests", "core/tests", "runtime/tests", "deploy_aws/tests", "engines/novaact/tests")
# 生产包：顶层包名 → 仓库里的目录
PRODUCTION_PACKAGES = {
    "gherkai_core": "core/gherkai_core",
    "gherkai_runtime": "runtime/gherkai_runtime",
    "gherkai_cli": "cli/gherkai_cli",
    "gherkai_deploy_aws": "deploy_aws/gherkai_deploy_aws",
    "gherkai_worker_novaact": "engines/novaact/gherkai_worker_novaact",
}
# Lambda 的 handler 源：部署时摊到 asset 根、按顶层模块名载入（gherkai_deploy_aws/stack.py 的 `_build_lambda_asset`），测试同样按顶层
# 模块名导入；经包路径 `gherkai_deploy_aws.lambdas.<名>` 导入的是同一个模块
LAMBDA_DIR = "deploy_aws/gherkai_deploy_aws/lambdas"
_LAMBDA_PACKAGE = "gherkai_deploy_aws.lambdas."
_STACK_FILE = "deploy_aws/gherkai_deploy_aws/stack.py"

# 共用入口：名字 → 返回的整份出口的各字段（解包的先后）。`模块.类.方法` 是那个类的实例上的方法
SHARED_ENTRIES: dict[str, tuple[str, ...]] = {
    "_exits.cli_exit": ("code", "out", "err"),
    "_exits.main_exit": ("code", "out", "err"),
    "_exits.call_exit": ("value", "out", "err"),
    "_exits.lambda_exit": ("value", "out", "err", "logged"),
    "_exits.process_exit": ("code", "out", "err"),
    "_exits.novaact_worker_exit": ("code", "out", "err"),
    "_deploy_exits.deploy_main": ("code", "out", "err"),
    "_deploy_exits.DeployRig.run": ("code", "out", "err"),
}
# 读出口与读文件的共用辅助：名字 → 读的是什么。json：把出口的文字读成 JSON 值，读出的值仍是那个出口；snapshot：目录之下的整份
# 快照，各个文件条目的 data 是读回的文件内容
SHARED_READERS: dict[str, str] = {
    "_exits.json_doc": "json",
    "_exits.json_lines": "json",
    "_exits.tree": "snapshot",
}
# 记下调用与文件操作的共用辅助：名字 → 记录的列表从哪里取到。returned：调用的返回值；with：with 语句绑定的名字（或 ExitStack 的
# enter_context 的返回值）。记录的列表与出口一样整份比
SHARED_RECORDERS: dict[str, str] = {
    "_exits.aws_requests": "returned",
    "_exits.file_ops": "with",
    "_exits.spawns": "with",
}
# Nova Act worker 的入口函数：`__main__` 转出的是 run_scope 里的同一个函数
WORKER_MAINS = frozenset({"gherkai_worker_novaact.run_scope.main", "gherkai_worker_novaact.__main__.main"})
# 测试辅助模块里由 `__file__` 推出的仓库路径常量：经它们给出的路径是仓库里的文件
REPO_PATHS = frozenset({"_doc_rules.REPO", "_doc_rules.SKILL_ROOT", "_doc_rules.PRESENTATIONS", "_doc_rules.RELEASE_FOOTER"})

RULES: dict[str, str] = {
    "entry-main": "直接调用命令行的 main（gherkai_cli.__main__.main），不经 cli_exit",
    "entry-worker-main": "直接调用 Nova Act worker 的入口函数（gherkai_worker_novaact 的 main），不经 main_exit 或 novaact_worker_exit",
    "entry-lambda": "直接调用 Lambda 的 handler，不经 lambda_exit",
    "entry-readouterr": "读 capsys、capfd 的 readouterr()，不经共用入口取两条流",
    "entry-subprocess": "用 subprocess.run、check_output 自己取子进程的输出，不经 process_exit",
    "entry-popen": "用 subprocess.Popen 经管道取子进程的输出",
    "exit-partial": "共用入口的出口或记下的调用与文件操作只比了一部分：in、startswith、count、len、re、取下标、切片或属性、筛选、"
                    "strip 之后再比",
    "raises": "用 pytest.raises 核 Exception 的子类，不经 outcome(...) == Raised(确切的类型, 整句)",
    "json-loads": "用 json.loads、json.load 读共用入口的输出或读回的文件，不经 json_doc（读回的文件给 end=\"\"）、json_lines",
    "read-text": "以文本方式读文件（read_text、文本方式的 open），不取字节按 UTF-8 严格解码（read_bytes().decode(\"utf-8\")，"
                 "或 tree 的条目的 data）",
    "expected-dataclass": "期望里构造的生产数据类带位置参数，或没有按关键字列全 init 的各字段",
    "expected-constant": "期望里用到的生产常量，全部测试里没有一条断言拿它与字面量整份相等",
}


class Registration(NamedTuple):
    """一项登记的例外：这个文件里这条规则的命中都不报，理由写在 reason 里。"""
    file: str
    rule: str
    reason: str


REGISTERED: tuple[Registration, ...] = (
    Registration("cli/tests/test_exits.py", "entry-readouterr",
                 "共用入口自己的用例：入口抛出异常或让用例失败时不返回出口，至此取到的两条流写回测试进程，只能从 capsys 读；"
                 "logging_without_test_handlers 单独使用时写的就是测试进程的标准错误"),
    Registration("deploy_aws/tests/test_deploy_exits.py", "entry-readouterr",
                 "部署装置自己的用例：装置在执行命令之前让用例失败时不返回出口，两条流只能从 capsys 读"),
    *(Registration(f"cli/tests/{name}", "read-text",
                   "扫描仓库文本的护栏：读的是仓库里的文档（路径由 _doc_rules 里列出仓库文件的函数给出，经参数或 glob 传到读的地方，"
                   "工具追溯不到），或用例自己写下的样本，是检查的输入，不是被测代码写下的文件")
      for name in ("test_adr_hygiene.py", "test_skill.py", "test_user_docs.py")),
    Registration("cli/tests/_exits.py", "entry-subprocess",
                 "共用入口自己的实现：process_exit 起真实子进程、取回两条流的字节，别的用例都经它取子进程的出口"),
    Registration("cli/tests/_submit_driver.py", "entry-main",
                 "交给真实子进程执行的驱动脚本：它就是那个进程的入口，照真实进程调用命令行的 main，标准输出换成直接写描述符 1、写出"
                 "第一行之后停住的流（cli_exit 把描述符改接到自己的临时文件，做不到这一点）；用例从外面取这个进程的出口"),
    Registration("cli/tests/_doc_rules.py", "entry-subprocess",
                 "措辞护栏自己的实现（tools/doc_rules_check.py、hook 与提交闸门在测试之外同样执行它）：起 git 列出仓库里已跟踪的文件，"
                 "git 的输出是检查的输入，不是被测的出口"),
    Registration("cli/tests/_doc_rules.py", "read-text",
                 "措辞护栏自己的实现：读仓库里的文档与源文件（路径由列出仓库文件的函数给出，经参数传到读的地方，工具追溯不到），"
                 "是检查的输入，不是被测代码写下的文件"),
    Registration("cli/tests/_doc_rules.py", "json-loads",
                 "措辞护栏自己的实现：读演示材料目录里的 manifest.json（仓库里的文件，路径经参数传入），是检查的输入，不是被测代码"
                 "写下的文件"),
    Registration("cli/tests/_case_forms.py", "entry-subprocess",
                 "查写法的工具自己的实现，也从命令行在测试之外执行：起 git 列出要查的文件，git 的输出是它的输入，不是被测的出口"),
)


class Hit(NamedTuple):
    """一处命中：文件、行、所在的顶层函数或类的名字（模块层为空）、规则的短名、那一行的写法（去掉首尾空白）。"""
    file: str
    line: int
    scope: str
    rule: str
    text: str


class CaseFormsError(Exception):
    """工具自身出错：路径、编码、语法或 git 调用的问题。"""


def _lambda_handlers() -> frozenset[str]:
    """部署的 stack 登记的各 Lambda 入口（`handler="模块.函数"`，模块是 LAMBDA_DIR 下的一个文件）。"""
    stems = {p.stem for p in (REPO / LAMBDA_DIR).glob("*.py")}
    tree = ast.parse((REPO / _STACK_FILE).read_bytes().decode("utf-8"), filename=_STACK_FILE)
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.keyword) and node.arg == "handler" and isinstance(node.value, ast.Constant) \
                and isinstance(node.value.value, str) and node.value.value.split(".")[0] in stems:
            found.add(node.value.value)
    return frozenset(found)


LAMBDA_HANDLERS = _lambda_handlers()
_LAMBDA_STEMS = frozenset(p.stem for p in (REPO / LAMBDA_DIR).glob("*.py"))
_ENTRY_CLASSES = frozenset(name.rsplit(".", 1)[0] for name in SHARED_ENTRIES if name.count(".") == 2)

_CAPTURE_FIXTURES = frozenset({"capsys", "capfd", "capsysbinary", "capfdbinary"})
# 出口上取出一部分的方法、去掉首尾的方法、切成各项的方法、改写整段文字的方法
_PARTIAL_METHODS = frozenset({"startswith", "endswith", "count", "index", "find", "rfind", "rindex", "get", "keys", "values"})
_STRIP_METHODS = frozenset({"strip", "rstrip", "lstrip"})
_SPLIT_METHODS = frozenset({"splitlines", "split", "rsplit", "partition", "rpartition", "items"})
_REWRITE_METHODS = frozenset({"replace", "lower", "upper", "casefold", "swapcase", "title", "capitalize", "expandtabs",
                              "translate", "decode", "encode"})
# 取出一部分的正则函数；sub 改写、split 切开整段文字，结果仍是那个出口
_RE_FUNCTIONS = frozenset({"search", "match", "fullmatch", "findall", "finditer"})
# 改写出口、结果仍是那个出口的内建函数：str 与 repr 给出文字，其余给出各项的序列
_TEXT_CALLS = frozenset({"builtins.str", "builtins.repr"})
_SEQUENCE_CALLS = frozenset({f"builtins.{n}" for n in ("sorted", "list", "tuple", "set", "frozenset", "reversed", "enumerate")})
# 期望一侧经过时不当作被测调用的：按确切类型比的包装，共用辅助的出口、记录与快照条目的类型、按要素比的匹配对象与由异常对象构造
# Raised 的 `Raised.of`（_exits 的 __all__ 里写在期望一侧的那几个，不论导入成什么名字），内建的类型转换，字符串的方法
_TRANSPARENT_CALLS = frozenset({
    "_exits.typed", "_exits.Raised.of",
    *(f"_exits.{n}" for n in ("Exit", "Raised", "CallExit", "Logged", "LambdaExit", "WorkerExit", "AwsRequest", "FileOp", "Spawn",
                              "File", "Dir", "Link", "Other", "Table", "Tree", "matching", "matching_text")),
    *(f"builtins.{n}" for n in ("str", "repr", "bytes", "int", "float", "bool", "tuple", "list", "dict", "set", "frozenset",
                                "sorted")),
})
_STR_METHODS = frozenset({"format", "join", "replace", "strip", "rstrip", "lstrip", "encode", "decode", "upper", "lower"})
_UPPER = re.compile(r"_*[A-Z][A-Z0-9_]*\Z")
_CLASS_LIKE = re.compile(r"_*[A-Z]")
_LINE_END = re.compile(r"\r\n|\r|\n")


# ── 名字的作用域与绑定 ───────────────────────────────────────────────────────

class _Scope:
    """一个作用域（模块、函数、lambda、推导式、类体）里各名字的绑定。绑定是元组，首项是种类：import（导入的点分名）、def、class、
    assign（值、值所在的作用域）、unpack（值、下标、个数、作用域）、for（迭代的对象、作用域；平铺元组目标的各名字同样记为 for）、
    with（上下文表达式、作用域）、param（参数节点、所属的函数或 lambda），其余（增量赋值、except 的名字、del、global 声明、相对导入、
    match 的捕获……）记为 other。没有绑定、而内建里有的名字，查找时给出 builtin。"""

    __slots__ = ("node", "parent", "names", "is_class")

    def __init__(self, node: ast.AST, parent: "_Scope | None") -> None:
        self.node, self.parent = node, parent
        self.names: dict[str, list[tuple]] = {}
        self.is_class = isinstance(node, ast.ClassDef)

    def bind(self, name: str, *binding: Any) -> None:
        self.names.setdefault(name, []).append(binding)


_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


class _Binder:
    """遍历一个模块，记下每个节点所在的作用域与各作用域里的绑定。"""

    def __init__(self, tree: ast.Module) -> None:
        self.scope_of: dict[ast.AST, _Scope] = {}
        self.module = _Scope(tree, None)
        self.scope_of[tree] = self.module
        for stmt in tree.body:
            self._stmt(stmt, self.module)

    def _params(self, args: ast.arguments, scope: _Scope, owner: ast.AST) -> None:
        for arg in [*args.posonlyargs, *args.args, args.vararg, *args.kwonlyargs, args.kwarg]:
            if arg is not None:
                scope.bind(arg.arg, "param", arg, owner)

    def _defaults(self, args: ast.arguments, scope: _Scope) -> None:
        for e in [*args.defaults, *args.kw_defaults]:
            self._expr(e, scope)
        for arg in [*args.posonlyargs, *args.args, args.vararg, *args.kwonlyargs, args.kwarg]:
            if arg is not None:
                self.scope_of[arg] = scope
                self._expr(arg.annotation, scope)

    def _target(self, target: ast.AST, scope: _Scope, binding: tuple) -> None:
        """赋值目标上的绑定：名字整个绑到 binding；不带星号的平铺元组按位置解包，for 的平铺元组目标的各名字都是逐项取出的一项里的
        一部分（同样记为 for）；别的形态里出现的名字记为 other。"""
        self._expr(target, scope)
        flat = isinstance(target, (ast.Tuple, ast.List)) and all(isinstance(e, ast.Name) for e in target.elts)
        if isinstance(target, ast.Name):
            scope.bind(target.id, *binding)
        elif flat and binding[0] == "assign":
            for i, e in enumerate(target.elts):
                scope.bind(e.id, "unpack", binding[1], i, len(target.elts), binding[2])
        elif flat and binding[0] == "for":
            for e in target.elts:
                scope.bind(e.id, *binding)
        else:
            for node in ast.walk(target):
                if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                    scope.bind(node.id, "other")

    def _expr(self, node: ast.AST | None, scope: _Scope) -> None:
        if node is None:
            return
        self.scope_of[node] = scope
        if isinstance(node, ast.Lambda):
            self._defaults(node.args, scope)
            inner = _Scope(node, scope)
            self._params(node.args, inner, node)
            self._expr(node.body, inner)
            return
        if isinstance(node, _COMPREHENSIONS):
            inner = _Scope(node, scope)
            for i, gen in enumerate(node.generators):
                where = scope if i == 0 else inner
                self._expr(gen.iter, where)
                self.scope_of[gen] = inner
                self._target(gen.target, inner, ("for", gen.iter, where))
                for cond in gen.ifs:
                    self._expr(cond, inner)
            for e in ([node.key, node.value] if isinstance(node, ast.DictComp) else [node.elt]):
                self._expr(e, inner)
            return
        if isinstance(node, ast.NamedExpr):
            self._expr(node.value, scope)
            owner = scope
            while isinstance(owner.node, _COMPREHENSIONS) and owner.parent is not None:
                owner = owner.parent
            self.scope_of[node.target] = scope
            owner.bind(node.target.id, "assign", node.value, scope)
            return
        for child in ast.iter_child_nodes(node):
            self._expr(child, scope)

    def _body(self, body: list[ast.stmt], scope: _Scope) -> None:
        for stmt in body:
            self._stmt(stmt, scope)

    def _stmt(self, node: ast.stmt, scope: _Scope) -> None:
        self.scope_of[node] = scope
        if isinstance(node, _FUNCTIONS):
            for d in node.decorator_list:
                self._expr(d, scope)
            self._defaults(node.args, scope)
            self._expr(node.returns, scope)
            scope.bind(node.name, "def", node)
            inner = _Scope(node, scope)
            self._params(node.args, inner, node)
            self._body(node.body, inner)
        elif isinstance(node, ast.ClassDef):
            for e in [*node.decorator_list, *node.bases, *(k.value for k in node.keywords)]:
                self._expr(e, scope)
            scope.bind(node.name, "class", node)
            self._body(node.body, _Scope(node, scope))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    scope.bind(alias.asname, "import", alias.name)
                else:
                    top = alias.name.split(".")[0]
                    scope.bind(top, "import", top)
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == "*":
                    continue
                if node.level or not node.module:
                    scope.bind(alias.asname or alias.name, "other")
                else:
                    scope.bind(alias.asname or alias.name, "import", f"{node.module}.{alias.name}")
        elif isinstance(node, ast.Assign):
            self._expr(node.value, scope)
            for t in node.targets:
                self._target(t, scope, ("assign", node.value, scope))
        elif isinstance(node, ast.AnnAssign):
            self._expr(node.annotation, scope)
            self._expr(node.value, scope)
            if node.value is not None:
                self._target(node.target, scope, ("assign", node.value, scope))
            else:
                self._target(node.target, scope, ("other",))
        elif isinstance(node, ast.AugAssign):
            self._expr(node.value, scope)
            self._target(node.target, scope, ("other",))
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            self._expr(node.iter, scope)
            self._target(node.target, scope, ("for", node.iter, scope))
            self._body(node.body, scope)
            self._body(node.orelse, scope)
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                self._expr(item.context_expr, scope)
                if item.optional_vars is not None:
                    self._target(item.optional_vars, scope, ("with", item.context_expr, scope))
            self._body(node.body, scope)
        elif isinstance(node, (ast.Try, ast.TryStar)):
            self._body(node.body, scope)
            for handler in node.handlers:
                self.scope_of[handler] = scope
                self._expr(handler.type, scope)
                if handler.name:
                    scope.bind(handler.name, "other")
                self._body(handler.body, scope)
            self._body(node.orelse, scope)
            self._body(node.finalbody, scope)
        elif isinstance(node, ast.Global):
            for name in node.names:
                self.module.bind(name, "other")
                scope.bind(name, "other")
        elif isinstance(node, ast.Nonlocal):
            for name in node.names:
                scope.bind(name, "other")
        elif isinstance(node, ast.Delete):
            for t in node.targets:
                self._target(t, scope, ("other",))
        elif isinstance(node, ast.Match):
            self._expr(node.subject, scope)
            for case in node.cases:
                for sub in ast.walk(case.pattern):
                    self.scope_of[sub] = scope
                    name = getattr(sub, "name", None) if isinstance(sub, (ast.MatchAs, ast.MatchStar)) else \
                        getattr(sub, "rest", None) if isinstance(sub, ast.MatchMapping) else None
                    if name:
                        scope.bind(name, "other")
                self._expr(case.guard, scope)
                self._body(case.body, scope)
        else:
            for child in ast.iter_child_nodes(node):
                if isinstance(child, ast.stmt):
                    self._stmt(child, scope)
                else:
                    self._expr(child, scope)


# ── 出口的来源 ────────────────────────────────────────────────────────────────

class _Kind(NamedTuple):
    """一个值的来源。tag：instance（有共用入口方法的类的实例，fields 是类名）、result（共用入口的整份出口，fields 是各字段）、
    part（出口的一个字段，或由出口改写成的文字）、lines（出口切成或改写成的各项的序列）、doc（读成的 JSON 值）、element（逐项取出的
    一行或一项）、partial（取下标、切片、属性或筛过的一部分，以及对出口做的判断：in、startswith、len、re 一类的结果）、file（读回的
    文件内容）、fileobj（打开的文件）、snapshot（目录快照）、entries（快照的各条目，values 与 items 给出的）、entry（快照的一个条目，
    它的 data 是 file）、records（记下的调用与文件操作的整份列表，`SHARED_RECORDERS` 给出的）、body（辅助取回的 `Raised` 带着的异常
    本体 `.error`：不在出口的相等之内，不是出口的一部分）。origins 不空时这个值只有出口的一部分，origins 是一路上取一部分的各个节点
    （strip 之后的文字，tag 照旧而 origins 不空）。"""
    tag: str
    fields: tuple = ()
    origins: frozenset = frozenset()


_EXIT_TAGS = frozenset({"result", "part", "lines", "doc", "element", "partial", "records"})
_SEQUENCE_TAGS = frozenset({"part", "lines", "doc", "element", "partial", "records"})


def _is_exit(kind: _Kind | None) -> bool:
    return kind is not None and kind.tag in _EXIT_TAGS


def _sequence(kind: _Kind | None) -> bool:
    return kind is not None and kind.tag in _SEQUENCE_TAGS


def _partial(kind: _Kind, node: ast.AST) -> _Kind:
    """在 kind 上取一部分：一路上取一部分的各处都记下。"""
    return _Kind("partial", (), kind.origins | {node})


def _merge(kinds: list[_Kind | None]) -> _Kind | None:
    """一个名字的各处绑定都来自同一种来源时取它，否则不算。"""
    if not kinds or any(k is None for k in kinds):
        return None
    first = kinds[0]
    if any((k.tag, k.fields) != (first.tag, first.fields) for k in kinds):
        return None
    return _Kind(first.tag, first.fields, frozenset().union(*(k.origins for k in kinds)))


def _canonical(dotted: str) -> str:
    return dotted[len(_LAMBDA_PACKAGE):] if dotted.startswith(_LAMBDA_PACKAGE) else dotted


def _int_constant(node: ast.AST) -> int | None:
    if isinstance(node, ast.Constant) and type(node.value) is int:
        return node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub) and isinstance(node.operand, ast.Constant) \
            and type(node.operand.value) is int:
        return -node.operand.value
    return None


def _own_nodes(fn: ast.AST) -> Iterator[ast.AST]:
    """函数体里的节点，不进嵌套的函数、lambda 与类。"""
    stack = list(fn.body)
    while stack:
        node = stack.pop()
        yield node
        for child in ast.iter_child_nodes(node):
            if not isinstance(child, (*_FUNCTIONS, ast.Lambda, ast.ClassDef)):
                stack.append(child)


def _mode(call: ast.Call, position: int) -> str | None:
    """open 的打开方式：给在第 position 个位置参数或 mode 关键字里；不给即 r，不是字面量时不定。"""
    node = call.args[position] if len(call.args) > position else next(
        (k.value for k in call.keywords if k.arg == "mode"), None)
    if node is None:
        return "r"
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _reads_text(mode: str | None) -> bool:
    return mode is not None and "b" not in mode and ("r" in mode or "+" in mode)


# ── 仓库：生产模块的源、导入与常量 ────────────────────────────────────────────

class _ModuleInfo(NamedTuple):
    assigned: frozenset[str]                 # 模块层赋值的名字
    imported: dict[str, tuple[str, str]]     # 模块层 from 导入：本地名 → (模块, 名字)


class _Repo:
    """生产包的静态信息（各模块的源）与按需导入的对象，整个进程共用一份。"""

    _instance: "_Repo | None" = None

    def __init__(self) -> None:
        self._modules: dict[str, _ModuleInfo | None] = {}
        self._objects: dict[str, Any] = {}

    @classmethod
    def get(cls) -> "_Repo":
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    def _module_file(self, module: str) -> Path | None:
        root, _, rest = module.partition(".")
        if root in _LAMBDA_STEMS:
            return REPO / LAMBDA_DIR / f"{root}.py" if not rest else None
        base = PRODUCTION_PACKAGES.get(root)
        if base is None:
            return None
        path = REPO / base / Path(*rest.split(".")) if rest else REPO / base
        for candidate in (path.with_suffix(".py") if rest else None, path / "__init__.py"):
            if candidate is not None and candidate.is_file():
                return candidate
        return None

    def module_info(self, module: str) -> _ModuleInfo | None:
        if module in self._modules:
            return self._modules[module]
        path = self._module_file(module)
        info = None
        if path is not None:
            tree = ast.parse(path.read_bytes().decode("utf-8"), filename=str(path))
            package = module if path.name == "__init__.py" else module.rpartition(".")[0]
            assigned, imported = set(), {}
            stack = list(tree.body)
            while stack:
                stmt = stack.pop()
                if isinstance(stmt, (ast.If, ast.Try, ast.TryStar)):
                    stack.extend([*stmt.body, *stmt.orelse, *getattr(stmt, "finalbody", []),
                                  *(s for h in getattr(stmt, "handlers", []) for s in h.body)])
                elif isinstance(stmt, (ast.Assign, ast.AnnAssign)):
                    targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target] if stmt.value else []
                    for t in targets:
                        assigned.update(n.id for n in ast.walk(t) if isinstance(n, ast.Name))
                elif isinstance(stmt, ast.ImportFrom):
                    if stmt.level:
                        base = package.split(".")
                        base = base[:len(base) - stmt.level + 1]
                        source = ".".join([*base, *([stmt.module] if stmt.module else [])])
                    else:
                        source = stmt.module or ""
                    for alias in stmt.names:
                        imported[alias.asname or alias.name] = (_canonical(source), alias.name)
            info = _ModuleInfo(frozenset(assigned), imported)
        self._modules[module] = info
        return info

    def constant(self, dotted: str | None, depth: int = 0) -> str | None:
        """点分名是生产模块的模块层大写常量时，给出它定义处的点分名（顺着 from 导入的转出找到定义它的模块），否则 None。"""
        if dotted is None or depth > 6:
            return None
        module, _, name = dotted.rpartition(".")
        if not module or not _UPPER.match(name):
            return None
        info = self.module_info(module)
        if info is None:
            return None
        if name in info.assigned:
            return f"{module}.{name}"
        source = info.imported.get(name)
        return self.constant(f"{source[0]}.{source[1]}", depth + 1) if source else None

    @staticmethod
    def _may_import(root: str) -> bool:
        """只导入标准库、生产包、Lambda 的 handler 源与装在解释器里的第三方包；测试辅助模块与 tools/ 不导入。"""
        if root in sys.stdlib_module_names or root in PRODUCTION_PACKAGES or root in _LAMBDA_STEMS:
            return True
        try:
            spec = importlib.util.find_spec(root)
        except (ImportError, ValueError):
            return False
        if spec is None:
            return False
        places = [spec.origin] if spec.origin else list(spec.submodule_search_locations or [])
        return bool(places) and all("site-packages" in Path(p).parts or "dist-packages" in Path(p).parts for p in places)

    def object(self, dotted: str | None) -> Any:
        """点分名所指的对象（按需导入），取不到时为 None。"""
        if dotted is None:
            return None
        if dotted in self._objects:
            return self._objects[dotted]
        parts = dotted.split(".")
        obj: Any = None
        if parts[0] == "builtins":
            obj, rest = builtins, parts[1:]
        elif self._may_import(parts[0]):
            if parts[0] in _LAMBDA_STEMS and str(REPO / LAMBDA_DIR) not in sys.path:
                sys.path.append(str(REPO / LAMBDA_DIR))
            rest = []
            for i in range(len(parts), 0, -1):
                try:
                    obj = importlib.import_module(".".join(parts[:i]))
                except Exception:  # noqa: BLE001 —— 导入不了的点分名即取不到
                    continue
                rest = parts[i:]
                break
        if obj is not None:
            for attr in rest:
                obj = getattr(obj, attr, None)
                if obj is None:
                    break
        self._objects[dotted] = obj
        return obj

    def production_class(self, dotted: str | None) -> type | None:
        if dotted is None or not (dotted.split(".")[0] in PRODUCTION_PACKAGES or dotted.split(".")[0] in _LAMBDA_STEMS):
            return None
        obj = self.object(dotted)
        return obj if inspect.isclass(obj) else None


# ── 一个文件 ──────────────────────────────────────────────────────────────────

class _File:
    """一个测试文件的语法树、作用域与各规则的判定。"""

    def __init__(self, path: str, text: str, repo: _Repo) -> None:
        self.path, self.repo = path, repo
        self.tree = ast.parse(text, filename=path)
        self.lines = _LINE_END.split(text)   # 与语法树的行号同一种切法：str.splitlines 另把 \x0c、U+2028 一类也当作行尾
        binder = _Binder(self.tree)
        self.scope_of = binder.scope_of
        self.module = binder.module
        self.top_of: dict[ast.AST, str] = {}
        for stmt in self.tree.body:
            name = stmt.name if isinstance(stmt, (*_FUNCTIONS, ast.ClassDef)) else ""
            for node in ast.walk(stmt):
                self.top_of[node] = name
        self.parent: dict[ast.AST, ast.AST] = {}
        for node in ast.walk(self.tree):
            for child in ast.iter_child_nodes(node):
                self.parent[child] = node
        self._kinds: dict[ast.AST, _Kind | None] = {}
        self._busy: set[ast.AST] = set()
        self._returns: dict[ast.AST, _Kind | None] = {}
        self.fixtures = self._fixtures()

    # ── 名字的解析 ──

    def lookup(self, name: str, node: ast.AST) -> list[tuple] | None:
        scope, first = self.scope_of.get(node), True
        while scope is not None:
            if scope.is_class and not first:
                scope = scope.parent
                continue
            if name in scope.names:
                return scope.names[name]
            first, scope = False, scope.parent
        return [("builtin", name)] if hasattr(builtins, name) else None

    def dotted(self, expr: ast.AST | None, *, follow: bool = True, depth: int = 0) -> str | None:
        """表达式所指的导入对象的点分名（Lambda 的 handler 源按顶层模块名写）。follow 为真时顺着只有一处的简单赋值找。"""
        if expr is None or depth > 8:
            return None
        if isinstance(expr, ast.Name):
            bindings = self.lookup(expr.id, expr)
            if not bindings:
                return None
            found = set()
            for b in bindings:
                if b[0] == "import":
                    found.add(b[1])
                elif b[0] == "builtin":
                    found.add(f"builtins.{b[1]}")
                elif b[0] == "assign" and follow and len(bindings) == 1:
                    found.add(self.dotted(b[1], depth=depth + 1))
                else:
                    return None
            return _canonical(found.pop()) if len(found) == 1 and None not in found else None
        if isinstance(expr, ast.Attribute):
            base = self.dotted(expr.value, follow=follow, depth=depth + 1)
            return f"{base}.{expr.attr}" if base else None
        return None

    def _only(self, expr: ast.AST, kind: str) -> ast.AST | None:
        """名字只有一处绑定、且是这一种（def 或 class）时给出那个定义。"""
        if not isinstance(expr, ast.Name):
            return None
        bindings = self.lookup(expr.id, expr)
        return bindings[0][1] if bindings and len(bindings) == 1 and bindings[0][0] == kind else None

    def _is_fail(self, stmt: ast.stmt) -> bool:
        return isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call) and self.dotted(stmt.value.func) == "pytest.fail"

    def _fixtures(self) -> dict[str, ast.AST]:
        """同一文件模块层的夹具：夹具名 → 定义。"""
        found = {}
        for stmt in self.tree.body:
            if not isinstance(stmt, _FUNCTIONS):
                continue
            for d in stmt.decorator_list:
                call = d if isinstance(d, ast.Call) else None
                if self.dotted(call.func if call else d) == "pytest.fixture":
                    name = next((k.value.value for k in (call.keywords if call else []) if k.arg == "name"
                                 and isinstance(k.value, ast.Constant)), stmt.name)
                    found[name] = stmt
        return found

    def parametrized(self, fn: ast.AST) -> dict[str, list[ast.AST]]:
        """函数的 parametrize 各参数名 → 给它的各个值（值的表不是字面量时为空表）。"""
        found: dict[str, list[ast.AST]] = {}
        for d in getattr(fn, "decorator_list", []):
            if not (isinstance(d, ast.Call) and self.dotted(d.func) == "pytest.mark.parametrize" and d.args):
                continue
            names_node = d.args[0]
            if isinstance(names_node, ast.Constant) and isinstance(names_node.value, str):
                names = [n.strip() for n in names_node.value.split(",") if n.strip()]
            elif isinstance(names_node, (ast.Tuple, ast.List)):
                names = [e.value for e in names_node.elts if isinstance(e, ast.Constant)]
            else:
                continue
            table = d.args[1] if len(d.args) > 1 else next((k.value for k in d.keywords if k.arg == "argvalues"), None)
            if isinstance(table, ast.Name):
                bindings = self.lookup(table.id, table)
                table = bindings[0][1] if bindings and len(bindings) == 1 and bindings[0][0] == "assign" else None
            items = table.elts if isinstance(table, (ast.List, ast.Tuple)) else []
            for name in names:
                found.setdefault(name, [])
            for item in items:
                if isinstance(item, ast.Call) and self.dotted(item.func) == "pytest.param":
                    values = list(item.args)
                elif len(names) == 1:
                    values = [item]
                else:
                    values = list(item.elts) if isinstance(item, (ast.Tuple, ast.List)) else []
                if len(names) == 1 and len(values) == 1:
                    found[names[0]].append(values[0])
                elif len(values) == len(names):
                    for name, value in zip(names, values):
                        found[name].append(value)
        return found

    # ── 出口的来源 ──

    def kind(self, expr: ast.AST | None) -> _Kind | None:
        if expr is None:
            return None
        if expr in self._kinds:
            return self._kinds[expr]
        if expr in self._busy:
            return None
        self._busy.add(expr)
        try:
            found = self._kind(expr)
        finally:
            self._busy.discard(expr)
        self._kinds[expr] = found
        return found

    def _kind(self, e: ast.AST) -> _Kind | None:
        if isinstance(e, ast.Name):
            bindings = self.lookup(e.id, e)
            return _merge([self._binding_kind(b) for b in bindings]) if bindings else None
        if isinstance(e, ast.NamedExpr):
            return self.kind(e.value)
        if isinstance(e, ast.Attribute):
            k = self.kind(e.value)
            if k is None:
                return None
            if k.tag == "entry":
                return _Kind("file") if e.attr == "data" else None
            if k.tag == "result":
                return _Kind("part", (e.attr,)) if e.attr in k.fields else None
            if e.attr == "value" and k.tag in ("doc", "element", "partial"):
                return k      # json_doc、json_lines 读出的值包着的那个值：整份取出，不是一部分
            if e.attr == "error" and _is_exit(k):
                return _Kind("body")   # Raised 带着的异常本体：先整份比 Raised、再从本体取字段，是约定的写法
            return _partial(k, e) if _sequence(k) else None
        if isinstance(e, ast.Subscript):
            k = self.kind(e.value)
            if k is None:
                return None
            if k.tag == "snapshot":
                return _Kind("entry")
            if k.tag == "result":
                i = _int_constant(e.slice)
                if i is not None:
                    return _Kind("part", (k.fields[i],)) if -len(k.fields) <= i < len(k.fields) else None
                return _partial(k, e) if isinstance(e.slice, ast.Slice) else None
            return _partial(k, e) if _sequence(k) else None
        if isinstance(e, ast.Call):
            return self._call_kind(e)
        if isinstance(e, ast.Compare):
            operands = [e.left, *e.comparators]
            for op, needle, haystack in zip(e.ops, operands, operands[1:]):
                if not isinstance(op, (ast.In, ast.NotIn)):
                    continue
                k = self.kind(haystack)
                if _is_exit(k):
                    return _partial(k, e)
                k = self.kind(needle)
                if _is_exit(k) and self.is_literal(haystack):
                    return _partial(k, e)
            return None
        if isinstance(e, (ast.BinOp, ast.JoinedStr)):
            pieces = [e.left, e.right] if isinstance(e, ast.BinOp) and isinstance(e.op, ast.Add) else \
                [v.value for v in e.values if isinstance(v, ast.FormattedValue)] if isinstance(e, ast.JoinedStr) else []
            kinds = [k for k in map(self.kind, pieces) if _is_exit(k)]
            return _Kind("part", (), frozenset().union(*(k.origins for k in kinds))) if kinds else None
        if isinstance(e, _COMPREHENSIONS):
            # 推导出的各项是出口里的内容时，筛过即只有一部分；各项是别的调用（如共用入口）的结果时，迭代的出口是它的输入
            items = [k for k in map(self.kind, [e.key, e.value] if isinstance(e, ast.DictComp) else [e.elt]) if _is_exit(k)]
            if not items:
                return None
            origins = frozenset().union(*(k.origins for k in items))
            for gen in e.generators:
                k = self.kind(gen.iter)
                if gen.ifs and _sequence(k) and any(_sequence(i) for i in items):
                    return _Kind("partial", (), origins | _partial(k, e).origins)
            return _Kind("lines", (), origins)
        if isinstance(e, ast.IfExp):
            kinds = [self.kind(e.body), self.kind(e.orelse)]
            if not all(_is_exit(k) for k in kinds):
                return None   # 两个分支都是出口里的内容时才算
            return _merge(kinds) or _Kind("element", (), kinds[0].origins | kinds[1].origins)
        return None

    def _binding_kind(self, b: tuple) -> _Kind | None:
        if b[0] == "assign":
            return self.kind(b[1])
        if b[0] == "unpack":
            k = self.kind(b[1])
            return _Kind("part", (k.fields[b[2]],)) if k is not None and k.tag == "result" and len(k.fields) == b[3] else None
        if b[0] == "for":
            k = self.kind(b[1])
            if k is not None and k.tag == "entries":
                return _Kind("entry")    # items() 的平铺目标里路径那一项也记成条目：路径是字符串，没有 data，不影响判定
            return _Kind("element", (), k.origins) if _sequence(k) else None
        if b[0] == "with":
            if self._recorder(b[1]) == "with":
                return _Kind("records")
            k = self.kind(b[1])
            return k if k is not None and k.tag == "fileobj" else None
        if b[0] == "param":
            return self._param_kind(b[1], b[2])
        return None

    def _param_kind(self, arg: ast.arg, fn: ast.AST) -> _Kind | None:
        cls = self.dotted(arg.annotation) if arg.annotation is not None else None
        if cls in _ENTRY_CLASSES:
            return _Kind("instance", (cls,))
        if cls == "_exits.File":
            return _Kind("entry")    # 标注为快照里的文件条目的参数
        # 夹具只注入用例与别的夹具；parametrize 列出的名字取的是参数表里的值
        if isinstance(fn, ast.Lambda) or not (fn.name.startswith("test") or fn in self.fixtures.values()) \
                or arg.arg in self.parametrized(fn):
            return None
        fixture = self.fixtures.get(arg.arg)
        if fixture is None or fixture is fn:
            return None
        return self.returns_kind(fixture, yields=True)

    def _exit_method(self, call: ast.Call, method: str, recv: _Kind) -> _Kind | None:
        """出口（recv）上的方法调用的结果：取一部分、去掉首尾、切开、改写，别的方法不定。"""
        if method in _PARTIAL_METHODS:
            return _partial(recv, call)
        if recv.tag == "result":
            return None
        if method in _STRIP_METHODS:
            return _Kind(recv.tag, recv.fields, recv.origins | {call})
        if method in _SPLIT_METHODS:
            return _Kind("lines", (), recv.origins)
        return recv if method in _REWRITE_METHODS else None

    def _regex_kind(self, call: ast.Call, function: str, offset: int) -> _Kind | None:
        """re 的函数（offset 为 1：首个参数是正则）或编译好的正则的方法（offset 为 0）用在出口上的结果。"""
        def string(position: int) -> _Kind | None:
            node = call.args[position] if len(call.args) > position else next(
                (k.value for k in call.keywords if k.arg == "string"), None)
            k = self.kind(node)
            return k if _sequence(k) else None

        if function in _RE_FUNCTIONS:
            k = next((k for k in map(self.kind, [*call.args, *(kw.value for kw in call.keywords)]) if _is_exit(k)), None)
            return _partial(k, call) if k is not None else None
        if function == "sub":
            return string(offset + 1)
        if function == "split":
            k = string(offset)
            return _Kind("lines", (), k.origins) if k is not None else None
        return None

    def _recorder(self, expr: ast.AST | None) -> str | None:
        """expr 调用的是记下调用与文件操作的共用辅助时，给出记录从哪里取到（`SHARED_RECORDERS` 的值），否则 None。"""
        return SHARED_RECORDERS.get(self.dotted(expr.func) or "") if isinstance(expr, ast.Call) else None

    def _call_kind(self, call: ast.Call) -> _Kind | None:
        f = call.func
        if isinstance(f, ast.Attribute):
            if f.attr == "enter_context" and call.args and self._recorder(call.args[0]) == "with":
                return _Kind("records")   # ExitStack 的 enter_context 给出的是 with 语句会绑定的那一份记录
            recv = self.kind(f.value)
            if recv is not None:
                if recv.tag == "instance":
                    fields = SHARED_ENTRIES.get(f"{recv.fields[0]}.{f.attr}")
                    return _Kind("result", fields) if fields else None
                if recv.tag == "fileobj":
                    return _Kind("file") if f.attr == "read" else None
                if recv.tag == "file":
                    return recv if f.attr in ("decode", "encode") else None
                if recv.tag == "snapshot":
                    return _Kind("entry") if f.attr == "get" else _Kind("entries") if f.attr in ("values", "items") else None
                return self._exit_method(call, f.attr, recv) if _is_exit(recv) else None
            if f.attr == "join" and call.args and _sequence(self.kind(call.args[0])):
                return _Kind("part", (), self.kind(call.args[0]).origins)
            if self._is_regex(f.value):
                return self._regex_kind(call, f.attr, 0)
            if f.attr in ("read_text", "read_bytes", "open") and self.from_repo(f.value):
                return None   # 仓库里的文件是用例的输入，不是被测代码写下的
            if f.attr in ("read_text", "read_bytes"):
                return _Kind("file")
        name = self.dotted(f)
        if name is not None:
            if name in SHARED_ENTRIES:
                return _Kind("result", SHARED_ENTRIES[name])
            if SHARED_RECORDERS.get(name) == "returned":
                return _Kind("records")
            if name in _ENTRY_CLASSES:
                return _Kind("instance", (name,))
            arg = self.kind(call.args[0]) if call.args else None
            role = SHARED_READERS.get(name)
            if role == "json":
                return _Kind("doc", (), arg.origins) if _is_exit(arg) else None
            if role == "snapshot":
                return None if call.args and self.from_repo(call.args[0]) else _Kind("snapshot")
            if name.startswith("re."):
                return self._regex_kind(call, name[3:], 1)
            if name == "_exits.typed":
                return arg
            if name == "builtins.len":
                return _partial(arg, call) if _is_exit(arg) else None
            if name == "builtins.filter":
                k = self.kind(call.args[1]) if len(call.args) == 2 else None
                return _partial(k, call) if _sequence(k) else None
            if name in _TEXT_CALLS:
                return _Kind("part", (), arg.origins) if _is_exit(arg) else None
            if name in _SEQUENCE_CALLS:
                return _Kind("lines", (), arg.origins) if _sequence(arg) else None
            return _Kind("fileobj") if name in ("builtins.open", "io.open") and call.args \
                and not self.from_repo(call.args[0]) else None
        if isinstance(f, ast.Attribute) and f.attr == "open":
            return _Kind("fileobj")
        fn = self._only(f, "def")
        return self.returns_kind(fn) if fn is not None else None

    def returns_kind(self, fn: ast.AST, *, yields: bool = False) -> _Kind | None:
        """函数只是转交某种来源时（每一个 return 都返回它）给出那种来源；yields 为真时生成器取 yield 的值（夹具）。"""
        key = (fn, yields)
        if key in self._returns:
            return self._returns[key]
        self._returns[key] = None
        returned, yielded = [], []
        for node in _own_nodes(fn):
            if isinstance(node, (ast.Yield, ast.YieldFrom)):
                yielded.append(node.value if isinstance(node, ast.Yield) else None)
            elif isinstance(node, ast.Return):
                returned.append(node.value)
        values = (yielded if yields else []) if yielded else returned
        found = _merge([self.kind(v) for v in values]) if values and None not in values else None
        self._returns[key] = found
        return found

    # ── 断言 ──

    def assertions(self) -> Iterator[ast.expr]:
        """断言的条件：assert 的条件（不含说明），以及体里调用 pytest.fail 的 if 的条件。"""
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Assert):
                yield node.test
            elif isinstance(node, ast.If) and any(self._is_fail(s) for s in node.body):
                yield node.test

    def from_repo(self, expr: ast.AST | None, depth: int = 0) -> bool:
        """表达式给出的路径由 `__file__` 或 `REPO_PATHS` 里的常量推出，即仓库里的文件：经名字的赋值、for 与 with 的绑定、属性、下标、
        运算、f-string 与调用的对象或参数追溯。"""
        if expr is None or depth > 10:
            return False
        if isinstance(expr, (ast.Name, ast.Attribute)) and self.dotted(expr, follow=False) in REPO_PATHS:
            return True
        if isinstance(expr, ast.Name):
            if expr.id == "__file__":
                return True
            bindings = self.lookup(expr.id, expr) or []
            return bool(bindings) and all(b[0] in ("assign", "for", "with") and self.from_repo(b[1], depth + 1)
                                          for b in bindings)
        if isinstance(expr, ast.Attribute) and expr.attr == "__file__":
            return True   # 模块的源文件
        if isinstance(expr, (ast.Attribute, ast.Subscript, ast.Starred)):
            return self.from_repo(expr.value, depth + 1)
        if isinstance(expr, ast.BinOp):
            return self.from_repo(expr.left, depth + 1) or self.from_repo(expr.right, depth + 1)
        if isinstance(expr, ast.JoinedStr):
            return any(self.from_repo(v.value, depth + 1) for v in expr.values if isinstance(v, ast.FormattedValue))
        if isinstance(expr, ast.Call):
            receiver = [expr.func.value] if isinstance(expr.func, ast.Attribute) else []
            return any(self.from_repo(e, depth + 1) for e in [*receiver, *expr.args, *(k.value for k in expr.keywords)])
        return False

    def _is_regex(self, expr: ast.AST) -> bool:
        if isinstance(expr, ast.Name):
            bindings = self.lookup(expr.id, expr)
            if bindings and len(bindings) == 1 and bindings[0][0] == "assign":
                expr = bindings[0][1]
        return isinstance(expr, ast.Call) and self.dotted(expr.func) == "re.compile"

    def _checked(self, node: ast.AST) -> list[ast.AST]:
        """断言核的值从 node 往下所到的子节点（模块头 exit-partial 条的「只看」与「不看」）。"""
        if isinstance(node, ast.Compare):
            operands = [node.left, *node.comparators]
            found: list[ast.AST] = []
            for op, a, b in zip(node.ops, operands, operands[1:]):
                if isinstance(op, (ast.Eq, ast.NotEq)):
                    found.append(a)                                # 右边是期望
                elif isinstance(op, (ast.In, ast.NotIn)):
                    found += [a, b] if self.is_literal(b) else [b]   # 另一边不是字面量时，要找的一项是输入
                else:
                    found += [a, b]
            return list(dict.fromkeys(found))
        if isinstance(node, ast.Call):
            f = node.func
            args = [*node.args, *(k.value for k in node.keywords)]
            name = self.dotted(f)
            if name is not None and (name.startswith("builtins.") or name == "_exits.typed" or name in SHARED_READERS):
                return args
            if isinstance(f, ast.Attribute):
                return [f.value, *args] if f.attr in ("format", "join") else [f.value]
            return []                                              # 别的函数调用：参数是输入
        if isinstance(node, ast.IfExp):
            return [node.body, node.orelse]                        # 条件只决定取哪一边
        if isinstance(node, _COMPREHENSIONS):
            return [node.key, node.value] if isinstance(node, ast.DictComp) else [node.elt]
        if isinstance(node, (ast.Subscript, ast.Attribute, ast.Starred, ast.NamedExpr, ast.Await, ast.FormattedValue)):
            return [node.value]
        if isinstance(node, ast.BoolOp):
            return list(node.values)
        if isinstance(node, ast.UnaryOp):
            return [node.operand]
        if isinstance(node, ast.BinOp):
            return [node.left, node.right]
        if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            return list(node.elts)
        if isinstance(node, ast.Dict):
            return [*(k for k in node.keys if k is not None), *node.values]
        if isinstance(node, ast.JoinedStr):
            return list(node.values)
        return []

    def partial_exits(self) -> Iterator[ast.AST]:
        """断言里对共用入口的出口只比一部分的各处（取一部分的各个节点，同一处只给一次）：沿被核的值自上而下，遇到只有一部分的值即不再往下看。"""
        seen: set[ast.AST] = set()
        for test in self.assertions():
            stack = [test]
            while stack:
                node = stack.pop()
                k = self.kind(node)
                if k is not None and k.tag == "body":
                    continue   # 核的是异常本体：取到它经过的下标与字段不是只比出口的一部分
                if k is not None and k.origins:
                    for n in sorted(k.origins - seen, key=lambda n: (n.lineno, n.col_offset)):
                        seen.add(n)
                        yield n
                    continue
                stack.extend(reversed(self._checked(node)))

    # ── 期望一侧 ──

    def _expected(self, expr: ast.AST | None, depth: int, seen: set[ast.AST]) -> Iterator[ast.AST]:
        """一个比较的操作数里属于期望的节点：经过字面量的容器、f-string、运算、类的构造与按确切类型比的包装，不进函数调用（那是被测的
        调用，它的参数是输入）。名字顺着只有一处的简单赋值与 parametrize 的值找。"""
        if expr is None or depth > 8 or expr in seen:
            return
        seen.add(expr)
        children: list[ast.AST] = []
        if isinstance(expr, (ast.Tuple, ast.List, ast.Set)):
            children = list(expr.elts)
        elif isinstance(expr, ast.Dict):
            children = [k for k in expr.keys if k is not None] + list(expr.values)
        elif isinstance(expr, ast.Starred):
            children = [expr.value]
        elif isinstance(expr, ast.JoinedStr):
            children = list(expr.values)
        elif isinstance(expr, ast.FormattedValue):
            children = [expr.value]
        elif isinstance(expr, ast.BinOp):
            children = [expr.left, expr.right]
        elif isinstance(expr, ast.UnaryOp):
            children = [expr.operand]
        elif isinstance(expr, ast.BoolOp):
            children = list(expr.values)
        elif isinstance(expr, ast.IfExp):
            children = [expr.body, expr.orelse]
        elif isinstance(expr, _COMPREHENSIONS):
            children = [expr.key, expr.value] if isinstance(expr, ast.DictComp) else [expr.elt]
        elif isinstance(expr, ast.Call):
            f = expr.func
            args = [*expr.args, *(k.value for k in expr.keywords)]
            last = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""
            if self.dotted(f) in _TRANSPARENT_CALLS:
                children = args
            elif isinstance(f, ast.Attribute) and f.attr in _STR_METHODS:
                children = [f.value, *args]
            elif _CLASS_LIKE.match(last) and not _UPPER.match(last):
                yield expr
                children = args
        elif isinstance(expr, ast.Name):
            yield expr
            bindings = self.lookup(expr.id, expr) or []
            if len(bindings) == 1 and bindings[0][0] == "assign":
                children = [bindings[0][1]]
            elif bindings and all(b[0] == "param" and not isinstance(b[2], ast.Lambda) for b in bindings):
                children = [v for b in bindings for v in self.parametrized(b[2]).get(expr.id, [])]
        elif isinstance(expr, ast.Attribute):
            yield expr
        for child in children:
            yield from self._expected(child, depth + 1, seen)

    def expected_nodes(self) -> Iterator[ast.AST]:
        """断言里相等与成员比较的期望一侧的各节点：== 与 != 取右边（`实际 == 期望` 的写法；反过来写的不报）；in 与 not in 两边都可能是
        期望（要找的那一项，或允许的取值的集合），另一边是字面量时这一边是被核的值，不算期望。"""
        seen: set[ast.AST] = set()
        for test in self.assertions():
            for node in ast.walk(test):
                if not isinstance(node, ast.Compare):
                    continue
                operands = [node.left, *node.comparators]
                for op, a, b in zip(node.ops, operands, operands[1:]):
                    if isinstance(op, (ast.Eq, ast.NotEq)):
                        yield from self._expected(b, 0, seen)
                    elif isinstance(op, (ast.In, ast.NotIn)):
                        for side, other in ((a, b), (b, a)):
                            if not self.is_literal(other):
                                yield from self._expected(side, 0, seen)

    def constant_of(self, expr: ast.AST) -> str | None:
        """表达式直接指一个生产常量时给出它定义处的点分名（不顺着赋值找：赋值另作期望一侧的节点）。"""
        if isinstance(expr, ast.Call) and self.dotted(expr.func) == "_exits.typed" and len(expr.args) == 1:
            expr = expr.args[0]
        if not isinstance(expr, (ast.Name, ast.Attribute)):
            return None
        return self.repo.constant(self.dotted(expr, follow=False))

    def is_literal(self, expr: ast.AST) -> bool:
        if isinstance(expr, ast.Call) and len(expr.args) <= 1 and not expr.keywords and self.dotted(expr.func) in (
                "_exits.typed", "builtins.frozenset", "builtins.set", "builtins.tuple", "builtins.list", "builtins.dict"):
            return not expr.args or self.is_literal(expr.args[0])
        try:
            ast.literal_eval(expr)
        except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
            return False
        return True

    def pinned_constants(self) -> Iterator[str]:
        """断言里拿生产常量与字面量整份相等的各个常量（定义处的点分名）。"""
        for test in self.assertions():
            for node in ast.walk(test):
                if not isinstance(node, ast.Compare):
                    continue
                operands = [node.left, *node.comparators]
                pairs = []
                for op, a, b in zip(node.ops, operands, operands[1:]):
                    if isinstance(op, ast.Eq):
                        pairs.append((a, b))
                        if isinstance(a, (ast.Tuple, ast.List)) and type(a) is type(b) and len(a.elts) == len(b.elts):
                            pairs += list(zip(a.elts, b.elts))
                for a, b in pairs:
                    for one, other in ((a, b), (b, a)):
                        constant = self.constant_of(one)
                        if constant and self.is_literal(other):
                            yield constant

    def constant_names(self) -> set[str]:
        return {self.repo.constant(self.dotted(n, follow=False)) or "" for n in self.expected_nodes()
                if isinstance(n, (ast.Name, ast.Attribute))} - {""}

    # ── 各条规则 ──

    def _exception_flags(self, expr: ast.AST, depth: int = 0) -> list[bool | None]:
        """pytest.raises 给的类各是不是 Exception 的子类：True、False，判定不了为 None。"""
        if depth > 6:
            return [None]
        if isinstance(expr, ast.Tuple):
            return [flag for e in expr.elts for flag in self._exception_flags(e, depth + 1)]
        if isinstance(expr, ast.IfExp):
            return self._exception_flags(expr.body, depth + 1) + self._exception_flags(expr.orelse, depth + 1)
        if isinstance(expr, ast.Name):
            bindings = self.lookup(expr.id, expr) or []
            if len(bindings) == 1 and bindings[0][0] == "assign":
                return self._exception_flags(bindings[0][1], depth + 1)
            if bindings and all(b[0] == "param" and not isinstance(b[2], ast.Lambda) for b in bindings):
                values = [v for b in bindings for v in self.parametrized(b[2]).get(expr.id, [])]
                return [flag for v in values for flag in self._exception_flags(v, depth + 1)] or [None]
        local = self._only(expr, "class")
        if local is not None:
            flags = [flag for base in local.bases for flag in self._exception_flags(base, depth + 1)]
            if True in flags:
                return [True]
            return [False] if flags and all(flag is False for flag in flags) else [None]
        obj = self.repo.object(self.dotted(expr))
        if inspect.isclass(obj):
            return [issubclass(obj, Exception)]
        if isinstance(obj, tuple):
            return [issubclass(c, Exception) if inspect.isclass(c) else None for c in obj]
        return [None]

    def _captures_output(self, call: ast.Call, *, popen: bool) -> bool:
        def pipe(node: ast.AST) -> bool:
            return self.dotted(node) == "subprocess.PIPE"

        for k in call.keywords:
            if k.arg in ("stdout", "stderr") and pipe(k.value):
                return True
            if k.arg == "capture_output" and not popen and isinstance(k.value, ast.Constant) and k.value.value is True:
                return True
            unpacked = k.value
            if k.arg is None and isinstance(unpacked, ast.Name):
                bindings = self.lookup(unpacked.id, unpacked) or []
                unpacked = bindings[0][1] if len(bindings) == 1 and bindings[0][0] == "assign" else None
            if k.arg is None and isinstance(unpacked, ast.DictComp) and pipe(unpacked.value):
                return True
            if k.arg is None and isinstance(unpacked, ast.Dict):
                for key, value in zip(unpacked.keys, unpacked.values):
                    if pipe(value) or (not popen and isinstance(key, ast.Constant) and key.value == "capture_output"
                                       and isinstance(value, ast.Constant) and value.value is True):
                        return True
        return False

    def _is_capture(self, expr: ast.AST, depth: int = 0) -> bool:
        if not isinstance(expr, ast.Name) or depth > 4:
            return False
        bindings = self.lookup(expr.id, expr) or []
        if bindings and all(b[0] == "param" and b[1].arg in _CAPTURE_FIXTURES for b in bindings):
            return True
        return len(bindings) == 1 and bindings[0][0] == "assign" and self._is_capture(bindings[0][1], depth + 1)

    def _given_to_lambda_exit(self, call: ast.Call) -> bool:
        """handler 的调用写在交给 lambda_exit 的入口里：所在的是 lambda，或是只作为 lambda_exit 第一个参数出现的函数。"""
        node = self.parent.get(call)
        while node is not None and not isinstance(node, (*_FUNCTIONS, ast.Lambda, ast.Module)):
            node = self.parent.get(node)
        if isinstance(node, ast.Lambda):
            return True
        if not isinstance(node, _FUNCTIONS):
            return False
        uses = [n for n in ast.walk(self.tree) if isinstance(n, ast.Name) and n.id == node.name and isinstance(n.ctx, ast.Load)]
        return bool(uses) and all(
            isinstance(self.parent.get(n), ast.Call) and self.parent[n].args[:1] == [n]
            and self.dotted(self.parent[n].func) == "_exits.lambda_exit" for n in uses)

    def _call_rules(self, call: ast.Call) -> Iterator[str]:
        f = call.func
        name = self.dotted(f)
        if name == "gherkai_cli.__main__.main":
            yield "entry-main"
        elif name in WORKER_MAINS:
            yield "entry-worker-main"
        elif name in LAMBDA_HANDLERS and not self._given_to_lambda_exit(call):
            yield "entry-lambda"
        elif name in ("subprocess.check_output", "subprocess.getoutput", "subprocess.getstatusoutput") or (
                name == "subprocess.run" and self._captures_output(call, popen=False)):
            yield "entry-subprocess"
        elif name == "subprocess.Popen" and self._captures_output(call, popen=True):
            yield "entry-popen"
        elif name == "pytest.raises":
            target = call.args[0] if call.args else next((k.value for k in call.keywords if k.arg == "expected_exception"), None)
            if target is not None and True in self._exception_flags(target):
                yield "raises"
        elif name == "json.loads":
            k = self.kind(call.args[0]) if call.args else None
            if _is_exit(k) or (k is not None and k.tag == "file"):
                yield "json-loads"
        elif name == "json.load":
            k = self.kind(call.args[0]) if call.args else None
            if k is not None and k.tag == "fileobj":
                yield "json-loads"
        elif name in ("builtins.open", "io.open"):
            if _reads_text(_mode(call, 1)) and call.args and not self.from_repo(call.args[0]):
                yield "read-text"
        if isinstance(f, ast.Attribute):
            if f.attr == "readouterr" and not call.args and self._is_capture(f.value):
                yield "entry-readouterr"
            elif f.attr == "read_text" and not self.from_repo(f.value):
                yield "read-text"
            elif f.attr == "open" and name is None and _reads_text(_mode(call, 0)) and not self.from_repo(f.value) and (
                    any(k.arg in ("encoding", "errors", "newline") for k in call.keywords)
                    or isinstance(f.value, ast.BinOp) and isinstance(f.value.op, ast.Div)
                    or isinstance(f.value, ast.Call) and self.dotted(f.value.func) in ("pathlib.Path", "pathlib.PurePath")):
                yield "read-text"

    def _dataclass_short(self, call: ast.Call) -> bool:
        cls = self.repo.production_class(self.dotted(call.func))
        if cls is None or not hasattr(cls, "__dataclass_fields__"):
            return False
        if call.args:
            return True
        if any(k.arg is None for k in call.keywords):
            return False
        try:
            params = inspect.signature(cls).parameters.values()
        except (TypeError, ValueError):
            return False
        wanted = {p.name for p in params if p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)}
        return bool(wanted - {k.arg for k in call.keywords})

    def hits(self, pinned: set[str]) -> list[tuple[ast.AST, str]]:
        found: list[tuple[ast.AST, str]] = []
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Call):
                found.extend((node, rule) for rule in self._call_rules(node))
        found.extend((node, "exit-partial") for node in self.partial_exits())
        for node in self.expected_nodes():
            if isinstance(node, ast.Call):
                if self._dataclass_short(node):
                    found.append((node, "expected-dataclass"))
            else:
                constant = self.repo.constant(self.dotted(node, follow=False))
                if constant is not None and constant not in pinned:
                    found.append((node, "expected-constant"))
        return found

    def hit(self, node: ast.AST, rule: str) -> Hit:
        return Hit(self.path, node.lineno, self.top_of.get(node, ""), rule, self.lines[node.lineno - 1].strip())


# ── 公开的函数 ────────────────────────────────────────────────────────────────

def scan(sources: Mapping[str, str], corpus: Mapping[str, str]) -> list[Hit]:
    """查 sources（路径 → 文本）里的每个文件，给出全部命中（不看登记的例外），按文件、行、规则排列。

    corpus 与 sources 合起来是「全部测试」：期望里的生产常量有没有一条断言拿它与字面量整份相等，在这些文件里找。文本有语法错误时
    抛出 SyntaxError（filename 是它的路径）。
    """
    repo = _Repo.get()
    files = {path: _File(path, text, repo) for path, text in sources.items()}
    wanted = set().union(*(f.constant_names() for f in files.values())) if files else set()
    pinned: set[str] = set()
    if wanted:
        names = {c.rsplit(".", 1)[1] for c in wanted}
        for path, text in {**corpus, **sources}.items():
            if not any(n in text for n in names):
                continue
            parsed = files.get(path) or _File(path, text, repo)
            pinned.update(parsed.pinned_constants())
    found = [f.hit(node, rule) for f in files.values() for node, rule in f.hits(pinned)]
    return sorted(found, key=lambda h: (h.file, h.line, h.rule, h.text))


def unregistered(hits: Iterable[Hit]) -> list[Hit]:
    """去掉登记过的文件与规则上的命中（REGISTERED）。"""
    registered = {(r.file, r.rule) for r in REGISTERED}
    return [h for h in hits if (h.file, h.rule) not in registered]


def stale_registrations(hits: Iterable[Hit]) -> list[str]:
    """登记了、却已没有对应命中的例外：每项一句说明。hits 是 `scan` 给出的全部命中（不去掉登记的）。"""
    present = {(h.file, h.rule) for h in hits}
    return [f"{r.file} 的 {r.rule} 登记为例外，却已没有这条规则的命中：从 REGISTERED 里删去这一项"
            for r in REGISTERED if (r.file, r.rule) not in present]


def format_hit(hit: Hit) -> str:
    where = f" · {hit.scope}" if hit.scope else ""
    return f"{hit.file}:{hit.line}: {hit.rule}{where} · {hit.text}"


def summary_lines(hits: Iterable[Hit]) -> list[str]:
    """按文件与规则数命中：每行 `路径<TAB>规则<TAB>个数`，按路径与规则排列。"""
    counts = Counter((h.file, h.rule) for h in hits)
    return [f"{file}\t{rule}\t{n}" for (file, rule), n in sorted(counts.items())]


def read_table(text: str) -> dict[tuple[str, str], int]:
    """读「尚有旧写法」的登记表：`#` 开头的行与空行是说明，其余每行 `路径<TAB>规则<TAB>个数`，个数是正整数，同一对路径与规则只出现
    一次。不合这个格式时抛出 ValueError，说明里给出行号。"""
    table: dict[tuple[str, str], int] = {}
    for number, line in enumerate(text.split("\n"), 1):
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) != 3 or not parts[2].isdigit() or parts[2].startswith("0") or parts[1] not in RULES:
            raise ValueError(f"登记表第 {number} 行不是「路径<TAB>规则<TAB>正整数」，或规则不在 RULES 里：{line!r}")
        key = (parts[0], parts[1])
        if key in table:
            raise ValueError(f"登记表第 {number} 行重复登记了 {parts[0]} 的 {parts[1]}")
        table[key] = int(parts[2])
    return table


def against_table(hits: Iterable[Hit], table: Mapping[tuple[str, str], int]) -> list[str]:
    """命中数与登记表逐文件、逐规则相比，每一处不等给出一句说明（相等时为空表）。登记的数只许降：少于登记时说把登记改成多少，多于
    登记时列出这个文件这条规则现在的各处命中。"""
    hits = list(hits)
    actual = Counter((h.file, h.rule) for h in hits)
    problems = []
    for key in sorted(set(actual) | set(table)):
        have, listed = actual.get(key, 0), table.get(key, 0)
        file, rule = key
        if have < listed:
            problems.append(f"{file} 的 {rule} 现在有 {have} 处，登记表写的是 {listed}：把登记改成 {have}"
                            + ("，即删去这一行" if have == 0 else ""))
        elif have > listed:
            shown = "".join(f"\n  {format_hit(h)}" for h in hits if (h.file, h.rule) == key)
            head = (f"{file} 的 {rule} 有 {have} 处，登记表里没有这个文件的这条规则：新写的用例按用例的形态写" if listed == 0 else
                    f"{file} 的 {rule} 现在有 {have} 处，比登记表写的 {listed} 多出 {have - listed} 处：登记的数只许降")
            problems.append(f"{head}。现在的各处：{shown}")
    return problems


def _display(path: Path) -> str:
    resolved = path.resolve()
    return resolved.relative_to(REPO).as_posix() if resolved.is_relative_to(REPO) else str(resolved)


def _git_listed(directories: Sequence[str]) -> list[str]:
    """git 列出的各目录下的文件（已跟踪的与未被忽略的新文件，只取仍在的），相对于仓库根目录。git 的标准错误不收走：它失败时自己的
    说明照常出现在终端上。"""
    why = "目录按 git 列出的文件展开，期望里的生产常量也按 git 列出的测试文件判定"
    if not (REPO / ".git").exists():
        raise CaseFormsError(f"{REPO} 不是 git 工作区（没有 .git）：{why}；在仓库的 git 工作区里执行")
    try:
        out = subprocess.run(["git", "-C", str(REPO), "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--",
                              *directories], stdout=subprocess.PIPE, check=True, stdin=subprocess.DEVNULL).stdout
    except OSError:
        raise CaseFormsError(f"启动不了 git（没有装 git，或它不在 PATH 上）：{why}；在装有 git 的环境里执行") from None
    except subprocess.CalledProcessError as exc:
        raise CaseFormsError(f"git 列不出 {', '.join(directories)} 下的文件，以退出码 {exc.returncode} 结束（原因见上面 git 自己的"
                             f"说明）：{why}；在仓库的 git 工作区里执行") from None
    return sorted({p for p in out.decode("utf-8").split("\0") if p and (REPO / p).is_file()})


def repo_python_files() -> list[str]:
    """仓库五个测试目录里 git 列出的全部 Python 文件（相对于仓库根目录）。"""
    return [p for p in _git_listed(TEST_DIRS) if p.endswith(".py")]


def files_to_check(paths: Sequence[str]) -> list[str]:
    """把给出的文件与目录展开成要查的文件：目录取 git 列出的全部 `.py`，文件照给出的；按 `_display` 的写法，去重、排序。"""
    found = set()
    for given in paths:
        path = Path(given)
        if not path.exists():
            raise CaseFormsError(f"路径不存在：{path.resolve()}")
        if path.is_dir():
            resolved = path.resolve()
            if not resolved.is_relative_to(REPO):
                raise CaseFormsError(f"目录 {resolved} 不在仓库 {REPO} 里：目录按 git 列出的文件展开，仓库之外的文件请逐个给出")
            rel = resolved.relative_to(REPO).as_posix() or "."
            found.update(p for p in _git_listed([rel]) if p.endswith(".py"))
        elif path.suffix != ".py":
            raise CaseFormsError(f"不是 Python 文件：{path.resolve()}")
        else:
            found.add(_display(path))
    return sorted(found)



def read_sources(paths: Iterable[str]) -> dict[str, str]:
    """读各文件的文本（仓库里的按相对于仓库根目录的路径找），取字节、按 UTF-8 严格解码。"""
    sources = {}
    for path in paths:
        full = Path(path) if Path(path).is_absolute() else REPO / path
        try:
            sources[path] = full.read_bytes().decode("utf-8")
        except UnicodeDecodeError as exc:
            raise CaseFormsError(f"{path} 不是 UTF-8 文本：第 {exc.start + 1} 个字节读不出") from None
        except OSError as exc:
            raise CaseFormsError(f"读不了 {path}：{exc.strerror}") from None
    return sources


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="_case_forms.py", description="查测试代码里与「用例的形态」不合的写法，逐条给出位置。",
        epilog="规则：\n" + "\n".join(f"  {name}：{text}" for name, text in RULES.items()),
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("paths", nargs="+", metavar="文件或目录", help="目录按 git 列出的 .py 文件展开")
    form = parser.add_mutually_exclusive_group()
    form.add_argument("--summary", action="store_true", help="按文件与规则给个数（登记表的格式）")
    form.add_argument("--json", action="store_true", help="机读的清单")
    args = parser.parse_args(argv)
    try:
        sources = read_sources(files_to_check(args.paths))
        corpus = read_sources(repo_python_files())
        hits = unregistered(scan(sources, corpus))
    except CaseFormsError as exc:
        print(f"_case_forms.py: {exc}", file=sys.stderr)
        return 2
    except SyntaxError as exc:
        print(f"_case_forms.py: {exc.filename} 第 {exc.lineno} 行不是合法的 Python 语法，读不出它的语法树", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps([h._asdict() for h in hits], ensure_ascii=False, indent=1))
    elif args.summary:
        print("".join(f"{line}\n" for line in summary_lines(hits)), end="")
    else:
        print("".join(f"{format_hit(h)}\n" for h in hits), end="")
    return 1 if hits else 0


if __name__ == "__main__":
    sys.exit(main())
