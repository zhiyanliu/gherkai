"""JobSource 单测（Nova，ADR 0024「I/O 边缘可注入接口」）：两个入口都交出 job 行的原始字节（首行、不含换行），解析在建会话前的自检。

不连真 AWS、不起子进程。
"""
import io
import sys

from gherkai_worker_novaact.lib.job_source import JobSource


def _stdin(data: bytes) -> io.TextIOWrapper:
    return io.TextIOWrapper(io.BytesIO(data), encoding="utf-8")


def test_read_hands_over_the_first_line_bytes_from_stdin(monkeypatch):
    # subprocess 态：读 stdin 的二进制流首行，原样交出、不解析。
    job_line = '{"scope": {"id": "s:0", "name": "S"}, "scenarios": [], "assertionVotes": 3}'.encode("utf-8")
    monkeypatch.setattr(sys, "stdin", _stdin(job_line + b"\n"))
    assert JobSource.from_env().read() == job_line


def test_read_takes_only_first_line_not_eof(monkeypatch):
    # readline 只取首行、不等 EOF——尾随行（噪声/多 job）不影响首行。
    first = b'{"scope": {"id": "s:0"}, "scenarios": []}'
    monkeypatch.setattr(sys, "stdin", _stdin(first + "\n后续噪声行不该被解析\n".encode("utf-8")))
    assert JobSource.from_env().read() == first  # 只取首行，尾随行不干扰


def test_read_without_trailing_newline_and_with_empty_stdin(monkeypatch):
    # 没有结尾换行的最后一行照样整行交出；stdin 为空时交出空字节（由自检按「不是 JSON 对象」拒绝）。
    monkeypatch.setattr(sys, "stdin", _stdin(b'{"a": 1}'))
    assert JobSource.from_env().read() == b'{"a": 1}'
    monkeypatch.setattr(sys, "stdin", _stdin(b""))
    assert JobSource.from_env().read() == b""


def test_s3_state_getobject(monkeypatch):
    # S3 态（Fargate 化，ADR 0024）：注入 JOB_S3_URI → read() 走 GetObject 取首行字节（不走 stdin）。
    # mock boto3.client（不加 moto 依赖——对称 test_artifact_upload.py 惯例）；验解析出 bucket/key + 首行字节。
    from unittest.mock import MagicMock
    import boto3

    monkeypatch.setenv("JOB_S3_URI", "s3://bkt/run-1/jobs/browse.json")
    captured = {}
    fake_s3 = MagicMock()
    first = b'{"scope": {"id": "browse"}, "scenarios": [], "assertionVotes": 3}'

    def _get_object(Bucket, Key):
        captured["Bucket"], captured["Key"] = Bucket, Key
        return {"Body": io.BytesIO(first + b"\n")}

    fake_s3.get_object.side_effect = _get_object
    monkeypatch.setattr(boto3, "client", lambda *a, **k: fake_s3)
    assert JobSource.from_env().read() == first
    assert captured["Bucket"] == "bkt" and captured["Key"] == "run-1/jobs/browse.json"  # s3:// URI 解析正确


def test_s3_uri_must_be_s3_scheme(monkeypatch):
    # JOB_S3_URI 非 s3:// → ValueError（配置错、fail-loud）
    import pytest
    monkeypatch.setenv("JOB_S3_URI", "http://not-s3/job.json")
    with pytest.raises(ValueError, match="s3://"):
        JobSource.from_env().read()


def test_empty_s3_uri_treated_as_unset(monkeypatch):
    # 空串 JOB_S3_URI 统一当「未注入」（or None，对称 Midscene）→ 走 stdin、不误当 S3 态抛。
    monkeypatch.setenv("JOB_S3_URI", "")
    monkeypatch.setattr(sys, "stdin", _stdin(b'{"scope": {"id": "s:0"}, "scenarios": []}\n'))
    assert JobSource.from_env().read() == b'{"scope": {"id": "s:0"}, "scenarios": []}'


def test_s3_uri_without_key_fails_loud():
    """s3://bucket(无 key 段)→ fail-loud(对称 midscene;放行会晚一步在 GetObject 报模糊参数错)。"""
    import pytest
    from gherkai_worker_novaact.lib.job_source import JobSource

    with pytest.raises(ValueError, match="缺 bucket/key"):
        JobSource._read_s3("s3://only-bucket")
