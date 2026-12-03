"""数据版本（ADR 0037 决策 7）在 runtime 的一处：本方的三个值。

三个号各管一条边界，常量各在自己管的那一层：run 记录格式版本 `serialize.RUN_RECORD_FORMAT_VERSION` 与 worker 协议版本
`wire.WORKER_PROTOCOL_VERSION` 在 core，云端后端接口版本 `names.BACKEND_INTERFACE_VERSION` 在 runtime 的命名真源。这里把三者合成
本方的一组值，键是数据版本参数里的三个键（`names.DATA_VERSIONS_FIELDS`）：stack 写数据版本参数要取它（参数的值与后端代码认的值由此
出自同一组已安装的包，ADR 0037 决策 6「数据版本参数」条），各入口拿后端的值比较时，本方一侧也要取它。
"""
from __future__ import annotations

from gherkai_core.serialize import RUN_RECORD_FORMAT_VERSION
from gherkai_core.wire import WORKER_PROTOCOL_VERSION

from gherkai_runtime import names


def local_data_versions() -> dict[str, int]:
    """本方（已安装的这一组包）的三个数据版本：键是 `names.DATA_VERSIONS_FIELDS` 里的三个键、按那里的次序，值是三个常量。"""
    return {
        names.RUN_RECORD_FORMAT_FIELD: RUN_RECORD_FORMAT_VERSION,
        names.WORKER_PROTOCOL_FIELD: WORKER_PROTOCOL_VERSION,
        names.BACKEND_INTERFACE_FIELD: names.BACKEND_INTERFACE_VERSION,
    }
