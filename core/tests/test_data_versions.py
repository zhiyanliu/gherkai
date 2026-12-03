"""core 里两个数据版本的常量、固定话与取不到的发行版本的写法（ADR 0037 决策 7「总则」1、2、4 与「常量与持久化的键」）。

取值范围只核总则 1 与「跨版本不变的约定」约定七给出的界：正整数、不是布尔值；run 记录格式版本的 0 留给没有这个号的记录，
worker 协议版本不取 1（1.4 的能力自述把 1 用作它自己的格式号）。新值是否大于已发行的值不在这里核。
"""
from __future__ import annotations

from gherkai_core.data_versions import DATA_VERSIONS_MUST_MATCH, UNKNOWN_RELEASE_TEXT, release_text
from gherkai_core.serialize import RUN_RECORD_FORMAT_VERSION
from gherkai_core.wire import WORKER_PROTOCOL_VERSION


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def test_run_record_format_version_is_a_positive_integer():
    assert _is_int(RUN_RECORD_FORMAT_VERSION) and RUN_RECORD_FORMAT_VERSION >= 1


def test_worker_protocol_version_is_an_integer_above_1():
    assert _is_int(WORKER_PROTOCOL_VERSION) and WORKER_PROTOCOL_VERSION >= 2


def test_the_fixed_phrase():
    """命令因数据版本比不上而结束时，说明末尾的那一句（ADR 0037 决策 7 总则 4 原文）。"""
    assert DATA_VERSIONS_MUST_MATCH == "数据版本相同的两方才能一起使用。"


def test_a_release_version_that_cannot_be_told_is_written_as_unknown():
    """说明里取不到的发行版本在原位写「未知」（ADR 0037 决策 7 总则 4），取得到的原样。"""
    assert UNKNOWN_RELEASE_TEXT == "未知"
    assert release_text(None) == release_text("") == "未知"
    assert release_text("1.5.0") == "1.5.0"
