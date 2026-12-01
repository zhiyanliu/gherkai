"""云端 adapter 共享的 boto3 依赖守卫（ADR 0016 窄腰 / 0030 决定六方案 A）。

凡走 `aws` extra 的 adapter 共用一处，不各抄一份（消除同一 bug 修多遍的系统性重复）——存储侧
DynamoDBRunStore / S3JobsObjects / S3ResultStore / S3ReportStore、events 读侧 DdbEventLog、
执行侧 FargateEngine（真值集由 `grep -rn require_boto3 core/gherkai_core/adapters` 给出，加新 adapter 时以它为准）。

**定位（务必读清）**：这是**冗余兜底、非主要拦截点**。缺 boto3 的真正早失败发生在**组合根**——是组合根
`import boto3` 造 client/表资源再注入 adapter；缺 boto3 时组合根先失败，根本走不到 adapter 构造。adapter 内部
只用注入的 client/table；运行期另有的几处 boto3 与 botocore import 都在函数里惰性引入（DynamoDBRunStore 解条件写失败
带回的条目用的 `TypeDeserializer`、各 adapter 接的 botocore 异常类型）。故本守卫只在「adapter 被脱离标准组合根直接构造」
（测试/未来 WebUI 直连）这类边角路径给一句友好提示，主路径由组合根兜。检 **boto3**（不是 botocore）——aws extra
声明的是 boto3 的下限，而 botocore 可脱 boto3 单独存在（awscli/s3transfer 带），检 botocore 会误放行
「装了 botocore 没装 boto3」的环境。
"""
from __future__ import annotations


def require_boto3(component: str) -> None:
    """缺 boto3 时抛带组件名的友好 ImportError（`pip install 'gherkai-core[aws]'`）；模块 import 不崩、构造时才检。"""
    try:
        import boto3  # noqa: F401
    except ImportError as e:  # pragma: no cover  # 主拦截在组合根；此处仅冗余兜底
        raise ImportError(
            f"{component} 需要 boto3——库消费者请装云端 extra：`pip install 'gherkai-core[aws]'`"
            "（CLI 发行包 gherkai 已硬依赖 gherkai-runtime[aws]、自带 boto3；见此错多半是直接用库）"
        ) from e
