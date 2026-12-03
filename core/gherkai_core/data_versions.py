"""数据版本（ADR 0037 决策 7）在 core 的共用部分：命令因数据版本比不上而结束时，说明末尾的那一句固定的话。

三个号的常量各在自己管的那一层：run 记录格式版本 `serialize.RUN_RECORD_FORMAT_VERSION`、worker 协议版本
`wire.WORKER_PROTOCOL_VERSION`；云端后端接口版本 `names.BACKEND_INTERFACE_VERSION` 与本方三个值的合成
（`gherkai_runtime.data_versions`）在 runtime。这句话放在 core，是因为 core、runtime 与部署包的说明都要以它收尾，core 是三者都
依赖的一层；说明引这个常量，不另写字面量。
"""
from __future__ import annotations

from typing import Final

# 固定话（ADR 0037 决策 7 总则 4）：命令因数据版本比不上而结束时，说明写清哪一个号、两边各是什么值与要带的发行版本（哪一侧带见总则 4）
# 之后，末尾加这一句，一条说明里只出现一次。写在逐项字段里的说明（settle-runs 的原因、job 的说明、后端写进运行态的原因、explain 的
# aborted_hint）、命令照常往下的信息（deploy 的数据版本表、doctor 的各行），以及不是数据版本不合的说明（自述或记录里的能力对象不合
# 约定、能力不满足、变体缺失）都不加它。
DATA_VERSIONS_MUST_MATCH: Final = "数据版本相同的两方才能一起使用。"
