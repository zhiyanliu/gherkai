"""两个存储读端共用的事件流截断（ADR 0034 机制二「事件流截断」小节「读端怎样截断」条；ADR 0042 决策七第 1 条）。

本机的 `SqliteEventLog` 与云端的 `DdbEventLog` 读一个 scope 的 worker 记录时都经 `truncate_scope` 逐条解码：读到第一条不合
协议的记录即交出一条截断记录（`EventRecord` 的 kind='truncated'，带位置与截断的那一句），不交出那一条与之后的 worker 记录；一个
scope 截断不连带别的 scope，退出记录由读端照常交出。截断的那一句经 `errors.EventLineUnparseable` 一处生成（「worker 异常：」加违约
的那一句），与前台、本机后台在读事件通道时给出的逐字相同。

只把 `errors.EventProtocolViolation` 当作截断：它是 worker 违约，判定由截断规则给出。解码时抛出的别的异常是产品自身的缺陷，原样
抛出，投影不产出判定（ADR 0042 决策七第 1 条「本机后台与云端的投影遇到这类缺陷时抛出」一句）。
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import TypeVar

from gherkai_core.errors import EventLineUnparseable, EventProtocolViolation
from gherkai_core.project import EventRecord

_Entry = TypeVar("_Entry")


def truncate_scope(scope_id: str, entries: Iterable[_Entry], decode: Callable[[_Entry], EventRecord],
                   position: Callable[[_Entry], int | None]) -> list[EventRecord]:
    """按读端给出的次序逐条解码一个 scope 的 worker 记录，在第一条不合协议的记录处截断。

    decode 把一条存储记录解成 kind='event' 的 EventRecord，不合协议时抛 `EventProtocolViolation`；position 给出这条记录在 scope 里的
    位置（序号，读不出时为 None），只用于截断记录的 seq。返回截断之前解出的记录，截断时末尾另有一条截断记录；之后的记录不再解码。
    entries 可以是边读边交出的迭代器：每次只取一条，解码之后、取下一条之前释放这一条（取下一条时迭代器可能先读下一页，云端的读端靠这一点
    把一个 scope 占用的内存限在交出的记录加一页之内）；截断之后不再从它取，余下的由读端自己取完。
    """
    out: list[EventRecord] = []
    for entry in entries:
        try:
            out.append(decode(entry))
        except EventProtocolViolation as e:
            out.append(EventRecord(scope_id=scope_id, kind="truncated", seq=position(entry),
                                   reason=str(EventLineUnparseable(scope_id, e))))
            break
        del entry  # 循环变量不把这一条留到下一次取用之后
    return out
