"""失败原因等多行文本的一行化规则（ADR 0042 决策一「一行化规则」）——Nova 侧两份实现对跨语言夹具逐条相等。

用例表只有一份：`engines/fixtures/one-line-text-cases.json`，Midscene 的唯一一份实现 `lib/error-text.mts`（oneLineError）的测试
同样读它、逐条断言。两侧逐字相同是要求：同一段异常文本在两个引擎上该得出同一行。run_scope.py 的 `_one_line` 有首个非空行与全部行
两种取法，读夹具的全部条目；lib/tunnel_warmup.py 的 `_one_line` 只有首个非空行一种取法，读取行为首个非空行的条目。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from gherkai_worker_novaact.lib import tunnel_warmup
from gherkai_worker_novaact.lib.redact import redact_secrets
from gherkai_worker_novaact.run_scope import _error_text, _one_line

_FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"
CASES = json.loads((_FIXTURES / "one-line-text-cases.json").read_text(encoding="utf-8"))["cases"]
REDACTION_CASES = json.loads((_FIXTURES / "redaction-cases.json").read_text(encoding="utf-8"))["cases"]


def test_fixture_names_only_the_two_line_modes():
    """取行只有两种写法：写错的取行字段会被实现当作另一种取法、悄悄比对通过，所以先核对字段本身。"""
    assert {c["lines"] for c in CASES} == {"first", "all"}


def test_run_scope_one_line_matches_cross_language_fixture():
    for c in CASES:
        assert _one_line(c["input"], c["max"], lines=c["lines"]) == c["expected"], (c["input"], c["lines"], c["max"])


def test_tunnel_warmup_one_line_matches_the_first_line_cases():
    first = [c for c in CASES if c["lines"] == "first"]
    assert first
    for c in first:
        assert tunnel_warmup._one_line(c["input"], c["max"]) == c["expected"], (c["input"], c["max"])


def test_fixture_expected_values_survive_python_default_folding():
    """输出只有词间的单个空格：交给 Python 缺省的折叠与分行都不再变化（CLI 文本渲染的防御性折叠因此对它不起作用）。"""
    for c in CASES:
        assert " ".join(c["expected"].split()) == c["expected"], c["expected"]
        assert c["expected"].splitlines() == ([c["expected"]] if c["expected"] else [])


_IMPLS = [
    pytest.param(lambda text: _one_line(text, None, lines="first"), id="run_scope-first"),
    pytest.param(lambda text: _one_line(text, None, lines="all"), id="run_scope-all"),
    pytest.param(lambda text: tunnel_warmup._one_line(text, 10**6), id="tunnel_warmup-first"),
]


@pytest.mark.parametrize("one_line", _IMPLS)
def test_secrets_are_redacted_before_the_text_is_folded(one_line):
    """先对整段原文脱敏、再分行与折叠（第 1 步）：脱敏夹具的每条样本一行化之后恰是夹具里写出的脱敏结果（样本都是一行、没有要折叠
    的空白，脱敏结果就是一行化的整份结果），令牌或签名参数的值里带 U+0085、U+FEFF 一类字符的样本因此整段盖住（先折叠时它们变成
    空格，令牌的后半段露在外面）；对一行化夹具的每条输入，一行化原文与一行化脱敏之后的原文相同。不截断时一行化的结果再脱敏不变。"""
    for raw, redacted in REDACTION_CASES:
        assert one_line(raw) == redacted, raw
    for text in [raw for raw, _ in REDACTION_CASES] + [c["input"] for c in CASES]:
        got = one_line(text)
        assert got == one_line(redact_secrets(text)), text
        assert redact_secrets(got) == got, text


def test_default_caps():
    """封顶长度各处可以不同：失败原因 300、预热失败消息里的原因 200；一行化本身不随封顶变。"""
    assert _one_line("x" * 500) == "x" * 300
    assert tunnel_warmup._one_line("x" * 500) == "x" * 200
    assert tunnel_warmup._one_line(RuntimeError("boom\nCall log: ...")) == "boom"


def test_error_text_falls_back_to_str_when_message_is_blank_after_one_line():
    """`.message` 按同一规则压成一行后是空串（如只含 U+0085）时回落 str(e)——与 Midscene 对 errorMessage 的判空同一判据。"""
    class SdkError(Exception):
        def __init__(self, message: str):
            self.message = message
            super().__init__("可读的原因\n第二行")

    for blank in ("\x85", " \u2028\ufeff", "\x1f\n\u3000", ""):
        assert _error_text(SdkError(blank)) == "SdkError: 可读的原因", repr(blank)
    assert _error_text(SdkError("\x85真正的原因")) == "SdkError: 真正的原因"

