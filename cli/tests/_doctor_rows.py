"""doctor 用例写期望的共用写法：一行检查写成（结果列的符号, 检查项, 是否必修, 说明[, 另带的结构化字段]），由它拼出 `--json` 的整份文档与
人读形态的整份标准输出（`parse_output` 的结果）。只做写法上的换算，期望的内容由各用例自己写出。
"""
from __future__ import annotations

from _exits import Table

FAILED_TAIL = "自检有失败项（✗ 为必修；- 为可选能力缺失；· 为未查，原因见说明列）"


def doc(rows, ok: bool) -> dict:
    """--json 的整份文档：结果列的符号对应 ok 与 skipped（✓ 查过且通过、✗ 与 - 查过而没通过、· 未查）。"""
    checks = []
    for mark, key, required, detail, *fields in rows:
        section, name = key.split(".", 1)
        checks.append({"section": section, "name": name, "ok": mark in ("✓", "·"), "required": required,
                       "skipped": mark == "·", "detail": detail, **(fields[0] if fields else {})})
    return {"ok": ok, "checks": checks}


def human(rows, *tail: str) -> list:
    """人读形态的整份标准输出：检查表，其后每一句尾行之前各有一个空行。"""
    out: list = [Table(["结果", "检查项", "说明"], [[mark, key, detail] for mark, key, _required, detail, *_ in rows])]
    for line in tail:
        out += ["", line]
    return out
