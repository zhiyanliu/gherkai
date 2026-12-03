"""job 入口（Nova worker，ADR 0024「I/O 边缘可注入接口」）：worker 主流程唯一的 job 读入口。

对称 Midscene 的 lib/job-source.mts（各语言各写、语义契约对称，ADR 0024）+ 对称本引擎 ArtifactUploader
的结构骨架（from_env 唯一读 env、退化态是同类实例、外部 client 惰性建）。

`read()` 返回 **job 行的原始字节**（首行、不含换行；core 侧 job_to_line 写单行 + \\n，ADR 0024）。两态交出同一形态，
「从哪读」不漏进 worker 主流程；解码、解析与形态核对都在建会话前的自检里（lib/precheck.py），两个入口因此走同一条读法：
job 行里数字字面量的写法要在解析之前判断（ADR 0024「worker 协议版本与 job 行的键」）。

两态（ADR 0024）：subprocess 态读 stdin 首行；S3 态（JOB_S3_URI 指针 + GetObject，因 RunTask overrides
8192 上限塞不下含 feature 的 job）Fargate 化用。判据是有没有注入 JOB_S3_URI，非「是否 Fargate」（ADR 0016 红线）。
**无「回落调试」分支**：stdin 本就是手动直接运行入口，subprocess 态即调试态。
"""
from __future__ import annotations

import os
import sys


def _first_line(data: bytes) -> bytes:
    return data.split(b"\n", 1)[0]


class JobSource:
    """按注入的 env 读一个 scope 的 job 行。subprocess 态：stdin 的首行字节；S3 态：GetObject(JOB_S3_URI) 的首行字节。"""

    def __init__(self, *, uri: str | None) -> None:
        # 私有构造只吃已解析值（对称 ArtifactUploader）：uri 为 None 即 subprocess 态（读 stdin）、非 None 即 S3 态。
        self._uri = uri

    @classmethod
    def from_env(cls) -> "JobSource":
        """从注入的 env 造（唯一读 env 处）。JOB_S3_URI 非空 → S3 态；无/空串 → stdin 态。

        `or None`：空串统一当「未注入」（对称 Midscene `|| undefined`、ArtifactUploader `bucket or None`）——
        避免两个引擎对「注入了空串」给出相反语义。
        """
        return cls(uri=os.environ.get("JOB_S3_URI") or None)

    def read(self) -> bytes:
        """读一个 job 行（原始字节，不含换行）。subprocess 态：stdin 的首行（读二进制流、同步 readline、不等 EOF）；
        读二进制流而不读文本流：文本流的解码随区域设置变，还把单独的 \\r 也当作换行。

        S3 态（Fargate 化）：JOB_S3_URI = `s3://bucket/key`，惰性建 boto3 + GetObject。不静默走 stdin
        （否则 Fargate 无 stdin 会挂在 readline；判 uri 分流，fail-loud，对称 Midscene）。
        """
        if self._uri is not None:
            return self._read_s3(self._uri)
        return _first_line(sys.stdin.buffer.readline())

    @staticmethod
    def _read_s3(uri: str) -> bytes:
        """s3://bucket/key → GetObject → 首行字节。惰性建 client + 超时（对称 ArtifactUploader._s3 Config）。"""
        if not uri.startswith("s3://"):
            raise ValueError(f"JobSource: JOB_S3_URI 须为 s3:// URI，得到 {uri!r}")
        bucket, _, key = uri[len("s3://"):].partition("/")
        if not bucket or not key:
            # fail-loud（对称 midscene job-source.mts）：无 key 段的 URI 若放行，会晚一步在 GetObject 报
            # 模糊参数错——在装配边界把矛盾说清（当前组合根恒带 key，此为护栏非活 bug）。
            raise ValueError(f"JobSource: JOB_S3_URI 缺 bucket/key 段（s3://bucket/key），得到 {uri}")
        import boto3
        from botocore.config import Config
        cfg = Config(connect_timeout=5, read_timeout=10, retries={"max_attempts": 0})
        s3 = boto3.client("s3", region_name=os.environ.get("AWS_REGION"), config=cfg)
        return _first_line(s3.get_object(Bucket=bucket, Key=key)["Body"].read())  # job 是单行 JSON（core job_to_line + \n）
