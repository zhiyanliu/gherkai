"""`gherkai_runtime.names.validate_prefix`：部署前缀的取值规则（ADR 0033「命名」节「prefix 的取值规则」条）。

这是两侧共用的唯一一处判定：部署一侧的命令与运行侧的云端命令在入口调它，stack 在合成期调它。规则是只许小写字母、数字与连字符，长度
不超过 `prefix_max_len()`（今为 47）；合格时原样返回，不合时抛 ValueError，整句给使用者看：点出这个前缀、不合之处与规则本身，不写它
取自哪一层。用例逐个比返回值或整句。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

from gherkai_runtime import names

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli" / "tests"))
from _exits import Raised, outcome  # noqa: E402

_RULE = "前缀只许小写字母、数字与连字符，至多 47 个字符。"


@pytest.mark.parametrize("prefix", [
    "gherkai-", "vfy-", "prod", "-x-", "9abc-",
    "a" * 46 + "-",   # 恰为上限的 47 个字符
])
def test_a_prefix_within_the_rule_is_returned_as_is(prefix):
    """合规则的前缀原样返回：缺省的 gherkai- 与现有用例里的前缀；没有末尾连字符的、以连字符或数字开头的也合这条规则（规则只管字符与
    长度）；47 个字符恰在上限上。"""
    assert outcome(names.validate_prefix, prefix) == prefix


def test_the_default_prefix_is_within_the_rule():
    """缺省前缀合这条规则：各层都没有给前缀时命令用的是它，入口照样核它、放行。"""
    assert (names.DEFAULT_PREFIX, outcome(names.validate_prefix, names.DEFAULT_PREFIX)) == ("gherkai-", "gherkai-")


def _too_long(prefix: str) -> str:
    """超长那一项的说明：当前长度、上限与起约束的 IAM 角色名（写出的样例，不取自被测的拼法）。"""
    return (f"有 {len(prefix)} 个字符，超过上限 47：部署要建的 IAM 角色 '{prefix}timeout-scheduler' 由前缀加固定后缀组成，长度为 "
            f"{len(prefix) + 17} 个字符，AWS 规定 IAM 角色名不能超过 64 个字符")


@pytest.mark.parametrize("prefix, said", [
    ("Prod-", "前缀 'Prod-' 含不允许的字符 'P'。"),
    ("my_env-", "前缀 'my_env-' 含不允许的字符 '_'。"),
    ("my.env-", "前缀 'my.env-' 含不允许的字符 '.'。"),
    ("my stage-", "前缀 'my stage-' 含不允许的字符 ' '。"),
    ("a/b-", "前缀 'a/b-' 含不允许的字符 '/'。"),
    ("a*-", "前缀 'a*-' 含不允许的字符 '*'。"),
    # 不允许的字符各列一次，按首次出现的先后
    ("My_Env.My_", "前缀 'My_Env.My_' 含不允许的字符 'M'、'_'、'E'、'.'。"),
    # 换行与控制字符经 repr 写出，说明仍是一行
    ("a\nb-", "前缀 'a\\nb-' 含不允许的字符 '\\n'。"),
    ("a\x00-", "前缀 'a\\x00-' 含不允许的字符 '\\x00'。"),
    # 别的书写系统的字母与数字不算：规则是 ASCII 的小写字母与数字
    ("café-", "前缀 'café-' 含不允许的字符 'é'。"),
    ("v٢-", "前缀 'v٢-' 含不允许的字符 '٢'。"),
    ("", "前缀 '' 为空。"),
    ("a" * 47 + "-", f"前缀 '{'a' * 47}-' {_too_long('a' * 47 + '-')}。"),
    # 字符与长度都不合：一句里都说
    ("A" * 48, f"前缀 '{'A' * 48}' 含不允许的字符 'A'，且{_too_long('A' * 48)}。"),
], ids=["upper", "underscore", "dot", "space", "slash", "star", "several", "newline", "nul", "non-ascii-letter",
        "non-ascii-digit", "empty", "too-long", "both"])
def test_a_prefix_against_the_rule_is_refused_naming_what_is_wrong_and_the_rule(prefix, said):
    """不合规则的前缀抛 ValueError：说明点出这个前缀、不合之处与规则本身，不写它取自哪一层。"""
    assert outcome(names.validate_prefix, prefix) == Raised(ValueError, said + _RULE)
