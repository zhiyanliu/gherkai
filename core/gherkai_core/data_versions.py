"""数据版本（ADR 0037 决策 7）在 core 的共用部分：命令因数据版本比不上而结束时，说明末尾的那一句固定的话，说明里取不到的
发行版本写成什么，以及「gherkai <发行版本>」这一小段与后文之间的空格。

三个号的常量各在自己管的那一层：run 记录格式版本 `serialize.RUN_RECORD_FORMAT_VERSION`、worker 协议版本
`wire.WORKER_PROTOCOL_VERSION`；云端后端接口版本 `names.BACKEND_INTERFACE_VERSION` 与本方三个值的合成
（`gherkai_runtime.data_versions`）在 runtime。这几项放在 core，是因为 core、runtime、命令行工具与部署包的说明都要用，core 是
它们都依赖的一层；说明引这里的常量与函数，不另写字面量。
"""
from __future__ import annotations

from typing import Final

# 固定话（ADR 0037 决策 7 总则 4）：命令因数据版本比不上而结束时，说明写清哪一个号、两边各是什么值与要带的发行版本（哪一侧带见总则 4）
# 之后，末尾加这一句，一条说明里只出现一次。写在逐项字段里的说明（settle-runs 的原因、job 的说明、后端写进运行态的原因、explain 的
# aborted_hint）、命令照常往下的信息（deploy 的数据版本表、doctor 的各行），以及不是数据版本不合的说明（自述或记录里的能力对象不合
# 约定、能力不满足、变体缺失）都不加它。
DATA_VERSIONS_MUST_MATCH: Final = "数据版本相同的两方才能一起使用。"

# 说明里要写某一侧的发行版本而取不到时，在原位写这个词（ADR 0037 决策 7 总则 2、总则 4），句式不随取得到取不到而变。取不到的三种情形
# 见总则 2；后端的版本戳参数不存在与读取出错不在其内，各有自己的一句（`gherkai_runtime.data_versions` 的版本戳读数）。
UNKNOWN_RELEASE_TEXT: Final = "未知"


def release_text(version: str | None) -> str:
    """说明里某一侧的发行版本：取不到（None 或空串）时写 `UNKNOWN_RELEASE_TEXT`，取得到时原样。"""
    return version or UNKNOWN_RELEASE_TEXT


def gherkai_release(version: str | None, follow: str = "") -> str:
    """说明里「gherkai <发行版本>」这一小段，后面接上 `follow`（紧接在这一小段之后的文字，没有时为空串）。

    版本经 `release_text` 写出，取不到时是「未知」（ADR 0037 决策 7 总则 4 的样例「本机 gherkai 未知」「由 gherkai 未知写出」）。
    与后文之间留不留空格只在这里定：汉字与拉丁字母或数字相邻时留一个空格，同是汉字、或有一边是标点时不留。所以版本号与后接的汉字
    之间有空格（「gherkai 1.6.0 的」），「未知」与后接的汉字之间没有（「gherkai 未知的」）。"""
    text = f"gherkai {release_text(version)}"
    if follow and _spaced(text[-1], follow[0]):
        return f"{text} {follow}"
    return text + follow


def _spaced(left: str, right: str) -> bool:
    """相邻的两个字符之间要不要留空格：一边是汉字、另一边是拉丁字母或数字时留；有一边是标点或空白（`isalnum` 为假）时不留。"""
    return left.isalnum() and right.isalnum() and _is_han(left) != _is_han(right)


def _is_han(ch: str) -> bool:
    """`ch` 是不是汉字（中日韩统一表意文字的基本区与扩展 A 区）。"""
    return "\u4e00" <= ch <= "\u9fff" or "\u3400" <= ch <= "\u4dbf"
