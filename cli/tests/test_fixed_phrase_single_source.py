"""数据版本说明末尾的固定话只有一处定义（ADR 0037 决策 7 总则 4）：core 的 `data_versions.DATA_VERSIONS_MUST_MATCH`。

core、runtime 与部署包的说明都引这个常量；生产包里再写一份这句话的字面量，改它时两处就会对不上。跨包的源码扫描放在 cli 的测试里，
与别的跨层护栏同处。只扫这四个 Python 包：两个 worker 给出的说明都不带固定话（ADR 0037 决策 7「说明的要点」表）。

长说明常按行拆成相邻的字面量，固定话可能被折在两段里，所以除了按原文查，还按解析器合并之后的字符串常量查：相邻的普通字面量合成一个
常量，f-string 里相邻的常量片段同样合成一段，插值处断开；比较之前去掉空白，折在三引号字符串换行处的也照得到。
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from gherkai_core.data_versions import DATA_VERSIONS_MUST_MATCH

REPO_ROOT = Path(__file__).resolve().parents[2]
PY_ROOTS = ("cli/gherkai_cli", "runtime/gherkai_runtime", "deploy_aws/gherkai_deploy_aws", "core/gherkai_core")
DEFINED_IN = "core/gherkai_core/data_versions.py"
PHRASE = DATA_VERSIONS_MUST_MATCH.rstrip("。")
_INTERPOLATION = "\0"  # 插值处的占位：固定话不会跨过一个插值


def _string_constants(source: str) -> list[str]:
    """源码里的字符串常量，按解析器合并之后的整段；f-string 取常量片段、插值处以占位断开。"""
    tree = ast.parse(source)
    fstring_parts = {id(v) for n in ast.walk(tree) if isinstance(n, ast.JoinedStr) for v in n.values}
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            found.append("".join(v.value if isinstance(v, ast.Constant) else _INTERPOLATION for v in node.values))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in fstring_parts:
            found.append(node.value)
    return found


def _writes_out_the_phrase(source: str) -> bool:
    return PHRASE in source or any(PHRASE in re.sub(r"\s", "", s) for s in _string_constants(source))


def test_the_fixed_phrase_is_written_out_only_where_it_is_defined():
    found = sorted(str(f.relative_to(REPO_ROOT)) for root in PY_ROOTS for f in (REPO_ROOT / root).rglob("*.py")
                   if _writes_out_the_phrase(f.read_text(encoding="utf-8")))
    assert found == [DEFINED_IN], f"固定话只在 {DEFINED_IN} 定义一次，别处引 DATA_VERSIONS_MUST_MATCH：{found}"


@pytest.mark.parametrize("source, hit", [
    ('x = "数据版本相同的两方才能一起使用。"', True),
    ('x = ("数据版本相同的"\n     "两方才能一起使用。")', True),
    ('x = (f"run {r} 的数据版本不同。数据版本相同的"\n     "两方才能一起使用")', True),
    ('x = """数据版本相同的\n两方才能一起使用。"""', True),
    ('x = f"数据版本相同的{who}两方才能一起使用。"', False),
    ('from gherkai_core.data_versions import DATA_VERSIONS_MUST_MATCH\nx = f"不一致。{DATA_VERSIONS_MUST_MATCH}"', False),
])
def test_the_scan_sees_the_phrase_split_across_literals(source: str, hit: bool):
    assert _writes_out_the_phrase(source) is hit, source
