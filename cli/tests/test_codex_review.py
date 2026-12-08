"""`tools/codex_review.py` 的单测（ADR 0046 决策 6）：每种轮次的必备标记缺一项、简报读不到或参数用法错误（含 --resume 与
--round first 同用）时 codex 一次都不被调用、退出码 2、提示点名缺的项；通过时传给 codex 的参数与两种调用形态逐项一致，
标准输入是简报全文加固定的附段而简报文件不变，日志落在指定文件，退出码原样传回。

用子进程执行工具；替身 codex 放在临时目录、经 PATH 排在最前面，它记下收到的参数与标准输入，按 `-o` 写出输出文件，
往 stdout 打印一行 `session id:`、往 stderr 打印一行，再按环境变量给出的退出码结束。
"""
from __future__ import annotations

import errno
import os
import re
import sys
from pathlib import Path

import pytest
from _doc_rules import REPO
from _exits import WorkerExit, json_doc, matching_text, process_exit, typed

TOOL = REPO / "tools" / "codex_review.py"
METHOD_DOC = REPO / "docs" / "ai-eng" / "peer-review.md"

BAD = "# 复核简报\n\n请复核下面的改动，结尾一句总判定。\n"
GOOD_FIRST = "# 复核简报\n\n## 基准：受审对象要做到什么\n\n- 性质一\n"
TREND = "趋势：基准之内 6（误处置活进程）→ 3（同上）→ 1（文档失真）\n"
DISPOSITION = "上轮流程处置：继续修正\n"
GOOD_RESUME = "闭合轮：上一轮意见是否处置到位。\n\n" + TREND + DISPOSITION
GOOD_FOLLOWUP = GOOD_FIRST + TREND + DISPOSITION  # 换了上下文的后续轮：基准加后续轮的标记
RELEASE = "解除依据：取到了真实进程的日志\n"
# 三种轮次在命令行上的写法：新对象的首轮、换了上下文的后续轮、续接的后续轮。
ROUND_ARGS = {
    "first": ("--round", "first"),
    "fresh": ("--round", "followup"),
    "resume": ("--round", "followup", "--resume", "sid"),
}
# owner 批准的附段原文：在这里另写一份，附段的文字被改动时这里的断言失败。
APPENDIX = ("（发送工具附加）请在给出结论之前先读 `docs/ai-eng/peer-review.md` 第四节里闭合确认、「停下来的原因」与熔断的各条："
            "同一会话已经读过、文件没有变、此后也没有发生过上下文压缩时可以沿用，发生过压缩的按没读过处理。"
            "结尾给出一句总判定与流程处置，流程处置取「已闭合」「继续修正」「待取证」「待裁定」「熔断」之一，"
            "各值的含义与选择规则以那一节为准；是熔断的写明触发条件、相关轮次、反复失败的性质与恢复之前必须先确定什么。")


def _stdin_for(brief: bytes) -> bytes:
    """交给 codex 的标准输入应有的字节：以 LF 结尾的简报原文、一个空行、一行 `---`、一个空行、附段。"""
    return brief + b"\n---\n\n" + APPENDIX.encode("utf-8") + b"\n"


FAKE_CODEX = """\
import json, os, signal, sys
args = sys.argv[1:]
data = sys.stdin.buffer.read()
with open(os.environ["FAKE_CODEX_RECORD"], "w", encoding="utf-8") as f:
    json.dump({"args": args, "stdin": data.decode("latin-1")}, f)
if "-o" in args:
    with open(args[args.index("-o") + 1], "w", encoding="utf-8") as f:
        f.write("复核意见\\n")
if os.environ.get("FAKE_CODEX_SESSION", "1") == "1":
    print("session id: 0199-abc")
print("替身 codex 的 stderr", file=sys.stderr)
sys.stdout.flush()
if os.environ.get("FAKE_CODEX_SIGNAL"):
    os.kill(os.getpid(), signal.SIGTERM)
sys.exit(int(os.environ.get("FAKE_CODEX_RC", "0")))
"""


@pytest.fixture
def env(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "codex"
    fake.write_text(f"#!{sys.executable}\n{FAKE_CODEX}", encoding="utf-8")
    fake.chmod(0o755)
    # argparse 按 COLUMNS 折用法行：固定成 80 列，用法的整段与执行测试的终端无关。不带 PYTHONUNBUFFERED：替身的标准输出照解释器的
    # 缺省整块缓冲，日志里两条流的先后因此固定（见 `_LOG`）
    inherited = {k: v for k, v in os.environ.items() if k != "PYTHONUNBUFFERED"}
    return {**inherited, "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            "FAKE_CODEX_RECORD": str(tmp_path / "record.json"), "COLUMNS": "80"}


def _brief(tmp_path: Path, text: str | bytes) -> Path:
    path = tmp_path / "brief.md"
    if isinstance(text, bytes):
        path.write_bytes(text)
    else:
        path.write_text(text, encoding="utf-8")
    return path


def _run(env: dict, *args: str, **extra) -> WorkerExit:
    return process_exit([sys.executable, str(TOOL), *args], env={**env, **extra})


def _record(tmp_path: Path) -> dict | None:
    """替身 codex 记下的参数与标准输入（字节按 latin-1 存成文字）；codex 没有被调用时为 None。"""
    path = tmp_path / "record.json"
    return json_doc(path.read_bytes().decode("utf-8"), end="") if path.exists() else None


def _text(path: Path) -> str | None:
    """工具或替身写下的文件的全文；文件不存在时为 None。"""
    return path.read_bytes().decode("utf-8") if path.exists() else None


# 缺少标记时提示里逐项列出的说明与指向方法文档的一句
_NEED_BASELINE = ("基准段：一行顶格、以 # 加空格开头、含「基准」的标题（如「## 基准：受审对象要做到什么」；缩进的标题不算），"
                  "标题下写受审对象必须成立的性质")
_NEED_TREND = ("趋势：一行同时写出「趋势」与各轮基准之内的意见条数，括号里注当轮最重的后果"
               "（如「趋势：基准之内 6（误处置活进程）→ 3（同上）→ 1（文档失真）」）")
_NEED_DISPOSITION = ("上轮流程处置：一行写「上轮流程处置：」，冒号之后抄复核者上一轮的原判，取「已闭合」「继续修正」「待取证」"
                     "「待裁定」「熔断」之一，名称不加粗、取值不加引号（如「上轮流程处置：继续修正」）")
_GUIDE = ("细则见 docs/ai-eng/peer-review.md 第三、四节：各项标记的写法在第三节「固定标记」条，暂停的原因与解除依据在第四节"
          "「停下来的原因」条，趋势怎么看在第四节「每轮送出下一轮之前看趋势」条；本会话上下文压缩之后没有读过它的，先读再送。")
_KIND = {"first": "--round first", "fresh": "--round followup，不带 --resume", "resume": "--round followup，带 --resume"}


def _need_release(value: str) -> str:
    return (f"解除依据：上轮流程处置是「{value}」，要另有一行「解除依据：」（名称不加粗），冒号之后写明暂停的原因凭什么已经解除"
            "（如取到的证据、owner 的答复）；还没有解除依据时不送")


def _missing(brief: Path, mode: str, *items: str) -> WorkerExit:
    """缺少标记时工具的整份出口：退出码 2，标准输出为空，标准错误点名简报与轮次、逐项列出缺的标记，再指向方法文档。"""
    listed = "".join(f"\n  - {item}" for item in items)
    return WorkerExit(2, "", f"codex_review: 简报 {brief}（{_KIND[mode]}）缺少下列标记，本轮没有送出，补上再送：{listed}\n{_GUIDE}\n")


def _sent(out: Path, *, code: int = 0, session: bool = True) -> WorkerExit:
    """codex 被调用之后工具的整份出口：codex 的退出码；标准输出是日志里 session id 的一行（替身打印了它时）与输出文件路径。"""
    return WorkerExit(code, ("session id: 0199-abc\n" if session else "") + f"{out}\n", "")


_USAGE = ("usage: codex_review.py [-h] --round {first,followup} --brief BRIEF --out OUT\n"
          "                       [--resume 会话 id] [--log LOG] [--model MODEL]\n"
          "                       [--effort EFFORT]\n")


def _usage_error(message: str) -> WorkerExit:
    """argparse 拒绝命令行时的整份出口：退出码 2，标准错误是用法与那一句报错。"""
    return WorkerExit(2, "", f"{_USAGE}codex_review.py: error: {message}\n")


def _invalid_round(value: str) -> WorkerExit:
    """--round 取了 first、followup 之外的 value 时 argparse 拒绝命令行的整份出口：退出码 2，标准错误是用法与 invalid choice 那一句。
    句末括号里的合法值清单由标准库生成，写法随解释器的补丁版本而变（3.13.7 不带引号，3.13.14 带引号），按要素比：这两种写法都认，
    别的写法不认；这一句的其余部分与用法逐字比。"""
    return WorkerExit(2, "", matching_text(
        re.escape(f"{_USAGE}codex_review.py: error: argument --round: invalid choice: '{value}' ")
        + r"\(choose from (?:" + re.escape("'first', 'followup'") + "|" + re.escape("first, followup") + r")\)" + "\n"))


def _call(out: Path, mode: str, sent: bytes, *options: str) -> dict:
    """替身 codex 应记下的调用：按轮次的两种形态（options 是模型与推理强度的参数），标准输入是 sent 的字节。"""
    head = ["exec", "resume", "sid", "-c", 'sandbox_mode="read-only"'] if mode == "resume" else ["exec", "-s", "read-only"]
    return {"args": [*head, *options, "-o", str(out), "-"], "stdin": sent.decode("latin-1")}


def _sent_stdin(text: str) -> bytes:
    """简报原文的字节（不以 LF 结尾时补一个 LF）之后接附段。"""
    raw = text.encode("utf-8")
    return _stdin_for(raw if raw.endswith(b"\n") else raw + b"\n")


# 替身 codex 的两条流都写进日志：标准输出写进文件时整块缓冲，到退出之前才冲出，所以标准错误的一行在前
_LOG = "替身 codex 的 stderr\nsession id: 0199-abc\n"


@pytest.mark.parametrize(("text", "mode", "missing"), [
    # 新对象的首轮：只查基准
    (GOOD_FIRST, "first", ()),
    (BAD, "first", (_NEED_BASELINE,)),
    (TREND + DISPOSITION, "first", (_NEED_BASELINE,)),     # 后续轮的标记代替不了基准
    # 换了上下文的后续轮：基准加后续轮的标记
    (GOOD_FOLLOWUP, "fresh", ()),
    (GOOD_FIRST, "fresh", (_NEED_TREND, _NEED_DISPOSITION)),  # 只有基准
    (TREND + DISPOSITION, "fresh", (_NEED_BASELINE,)),     # 没有基准
    (GOOD_FIRST + DISPOSITION, "fresh", (_NEED_TREND,)),   # 缺趋势
    (GOOD_FIRST + TREND, "fresh", (_NEED_DISPOSITION,)),   # 缺上轮流程处置
    # 续接的后续轮：只查后续轮的标记
    (GOOD_RESUME, "resume", ()),
    (TREND + DISPOSITION, "resume", ()),                   # 不要求基准
    (GOOD_FOLLOWUP, "resume", ()),
    (BAD, "resume", (_NEED_TREND, _NEED_DISPOSITION)),
    (GOOD_FIRST, "resume", (_NEED_TREND, _NEED_DISPOSITION)),  # 只有基准
    (DISPOSITION, "resume", (_NEED_TREND,)),               # 缺趋势
    (TREND, "resume", (_NEED_DISPOSITION,)),               # 缺上轮流程处置
    (TREND + "上轮流程处置：继续修正\n上轮流程处置：熔断\n", "resume", (_need_release("熔断"),)),  # 任一行取暂停类的值即要解除依据
    # 基准标题的形态（首轮）
    ("# 基准\n", "first", ()),
    ("###### 基准\n", "first", ()),
    ("####### 基准\n", "first", (_NEED_BASELINE,)),        # 七个井号不是标题
    ("##基准\n", "first", (_NEED_BASELINE,)),              # 井号后没有空格
    ("  ## 基准\n", "first", (_NEED_BASELINE,)),           # 不在行首
    ("基准：受审对象要做到什么\n", "first", (_NEED_BASELINE,)),  # 不是标题
    ("## 受审对象\n\n正文提到基准\n", "first", (_NEED_BASELINE,)),
    ("\ufeff## 基准\n", "first", ()),                      # 文件开头的 BOM 不影响首行标题
    ("复核简报\r## 基准\r", "first", ()),                  # 只用 CR 换行：标题在行首，算有
    ("# 复核简报\r正文提到基准\r", "first", (_NEED_BASELINE,)),  # 只用 CR 换行：基准不在标题行里，算缺
    ("# 复核简报\r\n## 基准\r\n", "first", ()),            # CRLF 换行
    ("## 基准\r" + TREND.replace("\n", "\r") + DISPOSITION.replace("\n", "\r"), "fresh", ()),  # 后续轮的标记同样按行检查
    # 趋势一行的形态（续接，上轮流程处置齐备）
    ("趋势：意见逐轮变少\n" + DISPOSITION, "resume", (_NEED_TREND,)),            # 趋势一行没有数字
    ("趋势：意见逐轮变少\n第 3 轮\n" + DISPOSITION, "resume", (_NEED_TREND,)),   # 数字不在同一行
    ("上一轮 3 条意见，本轮 1 条：趋势收敛\n" + DISPOSITION, "resume", ()),
    # 条数没有下降照样放行：工具只查标记在不在，不按数字判断是否收敛
    ("趋势：基准之内 3（错误处置活进程）→ 3（文档失真）\n" + DISPOSITION, "resume", ()),
    ("趋势：基准之内 2（文档失真）→ 3（错误处置活进程）\n" + DISPOSITION, "resume", ()),
    # 解除依据冒号之后的内容不限写法，带引号也算有
    (TREND + "上轮流程处置：熔断\n解除依据：「owner 已答复」\n", "resume", ()),
    ("普通任务，请写一个函数。\n", "first", (_NEED_BASELINE,)),  # 不判断是不是复核简报，一律检查
])
def test_marks_by_round_decide_whether_codex_is_called(tmp_path, env, text, mode, missing):
    brief = _brief(tmp_path, text)
    out = tmp_path / "out.md"
    got = _run(env, *ROUND_ARGS[mode], "--brief", str(brief), "--out", str(out))
    if missing:
        assert (got, _record(tmp_path), _text(Path(f"{out}.log"))) == (_missing(brief, mode, *missing), None, None)
    else:
        assert (got, _record(tmp_path), _text(Path(f"{out}.log"))) == (
            _sent(out), _call(out, mode, _sent_stdin(text)), _LOG)


@pytest.mark.parametrize("value", ["已闭合", "继续修正", "待取证", "待裁定", "熔断"])
@pytest.mark.parametrize("mode", ["fresh", "resume"])
def test_each_of_the_five_dispositions_is_accepted(tmp_path, env, value, mode):
    text = GOOD_FIRST + TREND + f"上轮流程处置：{value}\n" + RELEASE
    brief = _brief(tmp_path, text)
    out = tmp_path / "out.md"
    got = _run(env, *ROUND_ARGS[mode], "--brief", str(brief), "--out", str(out))
    assert (got, _record(tmp_path)) == (_sent(out), _call(out, mode, _stdin_for(text.encode("utf-8"))))


@pytest.mark.parametrize("line", [
    "上轮流程处置：尚未闭合",                              # 不是五个取值之一
    "上轮流程处置：尚不能确认收敛",
    "上轮流程处置：闭合",
    "上轮流程处置 继续修正",                               # 没有冒号
    "上轮流程处置继续修正",
    "上轮流程处置：",                                      # 冒号之后为空
    "上轮流程处置：复核者判为继续修正",                    # 冒号之后接的不是取值
    "流程处置：继续修正",                                  # 不是「上轮流程处置」
    "本轮流程处置：继续修正",
    "**上轮流程处置**：继续修正",                          # 名称加粗：名称与冒号之间夹了符号，不认
    "上轮流程处置：「继续修正」",                          # 取值加引号，不认
])
def test_disposition_line_is_the_name_a_colon_and_one_of_the_values(tmp_path, env, line):
    brief = _brief(tmp_path, TREND + line + "\n")
    got = _run(env, *ROUND_ARGS["resume"], "--brief", str(brief), "--out", str(tmp_path / "out.md"))
    assert (got, _record(tmp_path)) == (_missing(brief, "resume", _NEED_DISPOSITION), None)


@pytest.mark.parametrize(("value", "needs_release"), [
    ("已闭合", False), ("继续修正", False), ("待取证", True), ("待裁定", True), ("熔断", True),
])
@pytest.mark.parametrize("mode", ["fresh", "resume"])
def test_paused_dispositions_need_a_release_line(tmp_path, env, value, needs_release, mode):
    text = GOOD_FIRST + TREND + f"上轮流程处置：{value}\n"
    brief = _brief(tmp_path, text)
    out = tmp_path / "out.md"
    got = _run(env, *ROUND_ARGS[mode], "--brief", str(brief), "--out", str(out))
    if needs_release:
        assert (got, _record(tmp_path)) == (_missing(brief, mode, _need_release(value)), None)
    else:
        assert (got, _record(tmp_path)) == (_sent(out), _call(out, mode, _stdin_for(text.encode("utf-8"))))


@pytest.mark.parametrize(("release", "passes"), [
    ("解除依据：取到了真实进程的日志", True),
    ("- 解除依据：owner 定下了信任边界", True),
    ("解除依据：已通知、仍待答复", True),                  # 解除依据是否成立不由工具判断
    ("解除依据：", False),                                 # 冒号之后为空
    ("解除依据：   ", False),                              # 冒号之后只有空白
    ("解除依据：\u3000\t", False),                         # 全角空格与制表符也是空白
    ("解除依据：\n取到了真实进程的日志", False),           # 内容在下一行，不算
    ("解除依据", False),                                   # 没有冒号
    ("解除依据 取到了真实进程的日志", False),
    ("解除的依据：取到了真实进程的日志", False),           # 不是「解除依据」
    ("**解除依据**：取到了真实进程的日志", False),         # 名称加粗，不认
])
def test_release_line_needs_content_after_the_colon(tmp_path, env, release, passes):
    text = TREND + "上轮流程处置：熔断\n" + release + "\n"
    brief = _brief(tmp_path, text)
    out = tmp_path / "out.md"
    got = _run(env, *ROUND_ARGS["resume"], "--brief", str(brief), "--out", str(out))
    if passes:
        assert (got, _record(tmp_path)) == (_sent(out), _call(out, "resume", _stdin_for(text.encode("utf-8"))))
    else:
        assert (got, _record(tmp_path)) == (_missing(brief, "resume", _need_release("熔断")), None)


@pytest.mark.parametrize("disposition_colon", ["：", ":", ": "])
@pytest.mark.parametrize("release_colon", ["：", ":", ": "])
def test_full_width_and_half_width_colons_are_both_accepted(tmp_path, env, disposition_colon, release_colon):
    brief = _brief(tmp_path, TREND + f"上轮流程处置{disposition_colon}熔断\n解除依据{release_colon}owner 已答复\n")
    out = tmp_path / "out.md"
    assert _run(env, *ROUND_ARGS["resume"], "--brief", str(brief), "--out", str(out)) == _sent(out)


def test_resume_with_first_round_is_a_usage_error(tmp_path, env):
    brief = _brief(tmp_path, GOOD_FOLLOWUP)  # 标记齐备，拦下它的只是轮次与 --resume 不相容
    out = tmp_path / "out.md"
    got = _run(env, "--round", "first", "--resume", "sid", "--brief", str(brief), "--out", str(out))
    assert (got, _record(tmp_path), _text(Path(f"{out}.log"))) == (_usage_error(
        "--resume 只能与 --round followup 同用：续接的是同一受审对象上一轮的会话，新对象的首轮用全新会话"), None, None)


@pytest.mark.parametrize(("round_args", "rejected"), [
    ((), _usage_error("the following arguments are required: --round")),
    (("--round", "second"), _invalid_round("second")),
    (("--round", "resume"), _invalid_round("resume")),
    (("--round",), _usage_error("argument --round: expected one argument")),
])
def test_round_must_be_first_or_followup(tmp_path, env, round_args, rejected):
    brief = _brief(tmp_path, GOOD_FOLLOWUP)
    out = tmp_path / "out.md"
    got = _run(env, *round_args, "--brief", str(brief), "--out", str(out))
    assert typed((got, _record(tmp_path), _text(Path(f"{out}.log")))) == (rejected, None, None)


def test_the_listed_choices_of_an_invalid_round_are_accepted_with_or_without_quotes():
    """`_invalid_round` 的期望认合法值清单的两种写法（带引号、不带引号），不认别的写法（双引号）。"""
    said = f"{_USAGE}codex_review.py: error: argument --round: invalid choice: 'second' "
    assert [typed(WorkerExit(2, "", f"{said}{listed}\n")) == _invalid_round("second") for listed in (
        "(choose from 'first', 'followup')", "(choose from first, followup)", '(choose from "first", "followup")')] == [True, True, False]


@pytest.mark.parametrize(("text", "mode", "missing"), [
    (BAD, "fresh", (_NEED_BASELINE, _NEED_TREND, _NEED_DISPOSITION)),
    (TREND + "上轮流程处置：待裁定\n", "resume", (_need_release("待裁定"),)),
])
def test_missing_mark_message_names_the_items_and_the_guide(tmp_path, env, text, mode, missing):
    """提示点名简报与轮次，按先后逐项列出缺的标记，再指向方法文档里写法所在的条目。BAD 在首轮与续接轮上的提示见
    `test_marks_by_round_decide_whether_codex_is_called`。"""
    brief = _brief(tmp_path, text)
    out = tmp_path / "out.md"
    got = _run(env, *ROUND_ARGS[mode], "--brief", str(brief), "--out", str(out))
    assert (got, _record(tmp_path), _text(Path(f"{out}.log"))) == (_missing(brief, mode, *missing), None, None)


def test_entries_named_in_the_hints_exist_in_the_method_doc():
    """提示与附段按条目名指向方法文档：第三节的「固定标记」条，第四节的「停下来的原因」条、看趋势的一条与熔断各条。"""
    sections = re.split(r"^## ", METHOD_DOC.read_text(encoding="utf-8"), flags=re.M)
    third = next(body for body in sections if body.startswith("三、"))
    fourth = next(body for body in sections if body.startswith("四、"))
    assert "\n- **固定标记**" in third
    assert "\n- **停下来的原因" in fourth and "\n- **每轮送出下一轮之前看趋势" in fourth and "\n- **熔断" in fourth


@pytest.mark.parametrize(("target", "error"), [("no-such-brief.md", errno.ENOENT), (".", errno.EISDIR)])
def test_unreadable_brief_is_a_usage_error(tmp_path, env, target, error):
    """读不到的原因取操作系统对那个错误号的说明。"""
    brief = tmp_path / target
    got = _run(env, *ROUND_ARGS["first"], "--brief", str(brief), "--out", str(tmp_path / "out.md"))
    assert (got, _record(tmp_path)) == (
        WorkerExit(2, "", f"codex_review: 简报 {brief} 读不到（{os.strerror(error)}），本轮没有送出。\n"), None)


def test_first_round_call_form_stdin_log_and_output(tmp_path, env):
    brief = _brief(tmp_path, GOOD_FIRST)
    out = tmp_path / "out.md"
    got = _run(env, *ROUND_ARGS["first"], "--brief", str(brief), "--out", str(out))
    assert (got, _record(tmp_path), _text(Path(f"{out}.log")), _text(out)) == (
        _sent(out), {"args": ["exec", "-s", "read-only", "-o", str(out), "-"],
                     "stdin": _stdin_for(GOOD_FIRST.encode("utf-8")).decode("latin-1")}, _LOG, "复核意见\n")


def test_first_round_passes_model_and_effort(tmp_path, env):
    brief = _brief(tmp_path, GOOD_FIRST)
    out = tmp_path / "out.md"
    got = _run(env, *ROUND_ARGS["first"], "--brief", str(brief), "--out", str(out), "--model", "m1", "--effort", "ultra")
    assert (got, _record(tmp_path)) == (_sent(out), {
        "args": ["exec", "-s", "read-only", "-m", "m1", "-c", 'model_reasoning_effort="ultra"', "-o", str(out), "-"],
        "stdin": _stdin_for(GOOD_FIRST.encode("utf-8")).decode("latin-1")})


def test_followup_without_resume_opens_a_new_session(tmp_path, env):
    brief = _brief(tmp_path, GOOD_FOLLOWUP)
    out = tmp_path / "out.md"
    got = _run(env, *ROUND_ARGS["fresh"], "--brief", str(brief), "--out", str(out))
    assert (got, _record(tmp_path)) == (_sent(out), {
        "args": ["exec", "-s", "read-only", "-o", str(out), "-"],
        "stdin": _stdin_for(GOOD_FOLLOWUP.encode("utf-8")).decode("latin-1")})


def test_resume_call_form_and_explicit_log(tmp_path, env):
    brief = _brief(tmp_path, GOOD_RESUME)
    out, log = tmp_path / "out.md", tmp_path / "round-2.log"
    got = _run(env, "--round", "followup", "--brief", str(brief), "--out", str(out), "--resume", "0199-abc",
               "--log", str(log), "--model", "m1", "--effort", "ultra")
    assert (got, _record(tmp_path), _text(log), _text(Path(f"{out}.log"))) == (_sent(out), {
        "args": ["exec", "resume", "0199-abc", "-c", 'sandbox_mode="read-only"',
                 "-m", "m1", "-c", 'model_reasoning_effort="ultra"', "-o", str(out), "-"],
        "stdin": _stdin_for(GOOD_RESUME.encode("utf-8")).decode("latin-1")}, _LOG, None)


def test_resume_without_model_and_effort(tmp_path, env):
    brief = _brief(tmp_path, GOOD_RESUME)
    out = tmp_path / "out.md"
    got = _run(env, "--round", "followup", "--brief", str(brief), "--out", str(out), "--resume", "0199-abc")
    assert (got, _record(tmp_path)) == (_sent(out), {
        "args": ["exec", "resume", "0199-abc", "-c", 'sandbox_mode="read-only"', "-o", str(out), "-"],
        "stdin": _stdin_for(GOOD_RESUME.encode("utf-8")).decode("latin-1")})


@pytest.mark.parametrize(("raw", "end"), [
    # BOM 与非法字节只在检查时容忍，传给 codex 的仍是文件的原始字节，附段接在其后
    ("\ufeff## 基准\n".encode("utf-8") + b"\xff\xfe\n", b""),
    ("## 基准\r\n".encode("utf-8"), b""),
    # 简报不以 LF 结尾（只用 CR 换行，或末尾没有换行）：先补一个 LF，附段之前仍是一个空行
    ("## 基准\r".encode("utf-8"), b"\n"),
    ("## 基准".encode("utf-8"), b"\n"),
])
def test_appendix_follows_the_brief_bytes_and_the_brief_file_is_unchanged(tmp_path, env, raw, end):
    """不论简报用哪种换行，附段之前都是一个空行、一行 `---`、一个空行（`_stdin_for` 的写法）。"""
    brief = _brief(tmp_path, raw)
    out = tmp_path / "out.md"
    got = _run(env, *ROUND_ARGS["first"], "--brief", str(brief), "--out", str(out))
    assert (got, _record(tmp_path), brief.read_bytes()) == (_sent(out), _call(out, "first", _stdin_for(raw + end)), raw)


def _case_insensitive(directory: Path) -> bool:
    probe = directory / "case-probe"
    probe.write_text("x", encoding="utf-8")
    try:
        return (directory / "CASE-PROBE").exists()
    finally:
        probe.unlink()


def _is_the_brief(name: str, path: Path) -> WorkerExit:
    """输出或日志就是简报文件时工具的整份出口。"""
    return WorkerExit(2, "", f"codex_review: {name} {path} 就是简报文件，写入会覆盖简报，本轮没有送出。给{name}换一个路径。\n")


@pytest.mark.parametrize("collide", ["log-is-brief", "default-log-is-brief", "out-is-brief", "log-symlinks-brief",
                                     "out-hardlinks-brief", "log-differs-in-case"])
def test_output_and_log_may_not_be_the_brief_file(tmp_path, env, collide):
    """输出与日志都会被写入：哪一个就是简报文件，简报就被覆盖。写任何文件之前拦下，codex 不被调用，简报原样留着。

    只差大小写的写法跟着文件系统走：不区分大小写时它就是简报，拦下；区分时是另一个文件，照常送出。"""
    out = tmp_path / "out.md"
    brief = tmp_path / ("out.md.log" if collide == "default-log-is-brief" else "brief.md")
    brief.write_text(GOOD_FIRST, encoding="utf-8")
    args = ["--brief", str(brief), "--out", str(out)]
    if collide == "log-is-brief":
        args += ["--log", str(brief)]
        expected = _is_the_brief("日志", brief)
    elif collide == "default-log-is-brief":
        expected = _is_the_brief("日志", brief)
    elif collide == "out-is-brief":
        args = ["--brief", str(brief), "--out", str(brief), "--log", str(tmp_path / "run.log")]
        expected = _is_the_brief("输出", brief)
    elif collide == "log-symlinks-brief":
        link = tmp_path / "alias.log"
        link.symlink_to(brief)
        args += ["--log", str(link)]
        expected = _is_the_brief("日志", link)
    elif collide == "out-hardlinks-brief":
        link = tmp_path / "alias.md"
        os.link(brief, link)
        args = ["--brief", str(brief), "--out", str(link), "--log", str(tmp_path / "run.log")]
        expected = _is_the_brief("输出", link)
    else:
        args += ["--log", str(tmp_path / "BRIEF.MD")]
        expected = _is_the_brief("日志", tmp_path / "BRIEF.MD") if _case_insensitive(tmp_path) else None
    got = _run(env, *ROUND_ARGS["first"], *args)
    if expected is not None:
        assert (got, _record(tmp_path), out.exists(), brief.read_bytes().decode("utf-8")) == (expected, None, False, GOOD_FIRST)
    else:
        assert (got, _record(tmp_path), brief.read_bytes().decode("utf-8")) == (
            _sent(out), _call(out, "first", _stdin_for(GOOD_FIRST.encode("utf-8"))), GOOD_FIRST)


@pytest.mark.parametrize(("extra", "rc"), [
    ({"FAKE_CODEX_RC": "3"}, 3),
    ({"FAKE_CODEX_RC": "2"}, 2),
    ({"FAKE_CODEX_SIGNAL": "1"}, 128 + 15),
])
def test_exit_code_is_passed_through(tmp_path, env, extra, rc):
    brief = _brief(tmp_path, GOOD_FIRST)
    out = tmp_path / "out.md"
    got = _run(env, *ROUND_ARGS["first"], "--brief", str(brief), "--out", str(out), **extra)
    assert (got, _record(tmp_path)) == (_sent(out, code=rc), _call(out, "first", _stdin_for(GOOD_FIRST.encode("utf-8"))))


def test_without_session_line_only_the_output_path_is_printed(tmp_path, env):
    brief = _brief(tmp_path, GOOD_FIRST)
    out = tmp_path / "out.md"
    assert _run(env, *ROUND_ARGS["first"], "--brief", str(brief), "--out", str(out), FAKE_CODEX_SESSION="0") == _sent(
        out, session=False)


def test_missing_codex_is_a_usage_error(tmp_path, env):
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    brief = _brief(tmp_path, GOOD_FIRST)
    out = tmp_path / "out.md"
    got = _run(env, *ROUND_ARGS["first"], "--brief", str(brief), "--out", str(out), PATH=str(empty))
    assert (got, _text(Path(f"{out}.log"))) == (WorkerExit(
        2, "", "codex_review: PATH 里找不到 codex，本轮没有送出。先安装 Codex CLI，或把它所在的目录加进 PATH。\n"), None)


def test_unwritable_log_is_a_usage_error(tmp_path, env):
    """无法写入的原因取操作系统对「没有这个文件或目录」的说明。"""
    brief = _brief(tmp_path, GOOD_FIRST)
    log = tmp_path / "no-such-dir" / "round.log"
    got = _run(env, *ROUND_ARGS["first"], "--brief", str(brief), "--out", str(tmp_path / "out.md"), "--log", str(log))
    assert (got, _record(tmp_path)) == (
        WorkerExit(2, "", f"codex_review: 日志文件 {log} 无法写入（{os.strerror(errno.ENOENT)}），本轮没有送出。\n"), None)
