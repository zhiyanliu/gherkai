"""core 里两个数据版本的常量、固定话、取不到的发行版本的写法与「gherkai <发行版本>」一段的空格（ADR 0037 决策 7「总则」1、2、4 与
「常量与持久化的键」）。

取值范围只核总则 1 与「跨版本不变的约定」约定七给出的界：正整数、不是布尔值；run 记录格式版本的 0 留给没有这个号的记录，
worker 协议版本不取 1（1.4 的能力自述把 1 用作它自己的格式号）。新值是否大于已发行的值不在这里核。
"""
from __future__ import annotations

import sys
from pathlib import Path

from gherkai_core.data_versions import DATA_VERSIONS_MUST_MATCH, UNKNOWN_RELEASE_TEXT, gherkai_release, release_text
from gherkai_core.serialize import RUN_RECORD_FORMAT_VERSION
from gherkai_core.wire import WORKER_PROTOCOL_VERSION

REPO = Path(__file__).resolve().parents[2]

# 整份出口的共用辅助在 cli/tests（与 _doc_rules.py 同样经 sys.path 复用）
sys.path.insert(0, str(REPO / "cli" / "tests"))
from _exits import WorkerExit, process_exit  # noqa: E402


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def test_run_record_format_version_is_a_positive_integer():
    assert _is_int(RUN_RECORD_FORMAT_VERSION) and RUN_RECORD_FORMAT_VERSION >= 1


def test_worker_protocol_version_is_an_integer_above_1():
    assert _is_int(WORKER_PROTOCOL_VERSION) and WORKER_PROTOCOL_VERSION >= 2


# 两个版本常量的旧名。拼接成串来写，免得本文件被下面的搜索命中
_RETIRED_CONSTANT_NAMES = ("DEFINITION_" + "SCHEMA_VERSION", "PROTOCOL_" + "SCHEMA_VERSION")


def test_retired_version_constant_names_are_gone_from_the_tree():
    """两个版本常量的旧名不再出现在仓库跟踪的文件里（ADR 0037 决策 7「常量与持久化的键」）：留下的别名或引用会让人以为旧名仍可用。
    ADR 与 journey 记述改名时会写出旧名，知识图谱是生成的，这三处不在搜索范围。搜索用 git，要在仓库的工作副本里执行。"""
    got = process_exit(["git", "-C", str(REPO), "grep", "-n", "-E", "|".join(_RETIRED_CONSTANT_NAMES), "--",
                        ".", ":!docs/adr", ":!docs/journey", ":!graphify-out"])
    assert got == WorkerExit(1, "", "")


def test_the_fixed_phrase():
    """命令因数据版本比不上而结束时，说明末尾的那一句（ADR 0037 决策 7 总则 4 原文）。"""
    assert DATA_VERSIONS_MUST_MATCH == "数据版本相同的两方才能一起使用。"


def test_a_release_version_that_cannot_be_told_is_written_as_unknown():
    """说明里取不到的发行版本在原位写「未知」（ADR 0037 决策 7 总则 4），取得到的原样。"""
    assert UNKNOWN_RELEASE_TEXT == "未知"
    assert release_text(None) == release_text("") == "未知"
    assert release_text("1.5.0") == "1.5.0"


def test_the_gherkai_release_phrase_spaces_a_version_number_from_following_han_but_not_unknown():
    """「gherkai <发行版本>」与后文之间：版本号接汉字时留一个空格，「未知」接汉字时不留（ADR 0037 决策 7 总则 4 的样例「本机 gherkai
    未知」「由 gherkai 未知写出」）；后文以标点起头时两种都不留；没有后文时就是这一小段本身。"""
    assert gherkai_release("1.6.0", "的 worker 协议版本") == "gherkai 1.6.0 的 worker 协议版本"
    assert gherkai_release(None, "的 worker 协议版本") == "gherkai 未知的 worker 协议版本"
    assert gherkai_release("", "写出") == "gherkai 未知写出"
    assert gherkai_release("1.5.0.dev3+gabc1234", "写出") == "gherkai 1.5.0.dev3+gabc1234 写出"
    assert gherkai_release("1.6.0", "）。") == "gherkai 1.6.0）。"
    assert gherkai_release(None, "，Python") == "gherkai 未知，Python"
    assert gherkai_release(None, "worker") == "gherkai 未知 worker"
    assert gherkai_release("1.6.0") == "gherkai 1.6.0" and gherkai_release(None) == "gherkai 未知"
