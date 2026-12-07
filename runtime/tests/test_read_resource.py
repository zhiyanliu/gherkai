"""`compose.read_resource` 的取法（ADR 0024「事件的读法」条第 8 项；ADR 0042 决策四「数据来源」段）：两种引用都按 worker 的写法取回，
不按 URI 拆分与解码。file 引用去掉 `file://` 开头、余下原样是本机路径（与报告链接的相对化共用 `local_path_from_uri`）；s3 引用去掉
`s3://` 开头，第一个 `/` 之前是桶名、之后原样是对象键。按 URI 拆分时 `#`、`?` 之后的部分被截掉、`%41` 被还原成 `A`，读到的是别的文件或
别的键。

botocore 怎样在请求里编码对象键属于 SDK 的行为，替身 client 证明不了，所以另用 moto 做一次真实的 put/get 往返：moto 经过 botocore 的
请求序列化与它的路由解析。"""
from __future__ import annotations

import errno
import io
import os
import sys
from pathlib import Path

import pytest

from gherkai_runtime import compose

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli" / "tests"))
from _exits import Raised, outcome  # noqa: E402

# 按 URI 拆分会读错的几种名字：`#` 与 `?` 之后被截掉，`%41` 被还原成 `A`；空格与汉字不受影响，一并核
_ODD = ["build#4", "build?4", "a%41", "with space 汉字"]


class _RecordingS3:
    """只记下 get_object 收到的桶名与对象键的替身 client。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def get_object(self, Bucket, Key):
        self.calls.append((Bucket, Key))
        return {"Body": io.BytesIO(f"{Bucket}|{Key}".encode())}


@pytest.fixture(autouse=True)
def _no_s3_client_unless_given(monkeypatch):
    """不给 s3 参数时 read_resource 经 `_make_s3_client` 钩子建 client；用例要用时自己替换，其余情形建 client 即失败。"""
    monkeypatch.setattr(compose, "_make_s3_client", lambda **kw: pytest.fail("这里不该建 S3 client"))


@pytest.mark.parametrize("name", _ODD)
def test_a_file_ref_reads_the_raw_path_after_the_prefix(tmp_path, name):
    """file:// 接原样的本机路径（worker 的写法）与不带 scheme 的绝对路径都读回那个文件。按 URI 解析的目标另放一个文件：`a%41` 被还原
    成 `aA`，指错时读到的是它。"""
    target = tmp_path / name / f"ev {name}.json"
    target.parent.mkdir()
    target.write_bytes(f"payload {name}".encode())
    decoy = tmp_path / "aA" / "ev aA.json"
    decoy.parent.mkdir(exist_ok=True)
    decoy.write_bytes(b"decoy")
    assert compose.read_resource(f"file://{target}") == f"payload {name}".encode()
    assert compose.read_resource(str(target)) == f"payload {name}".encode()


@pytest.mark.parametrize("key", [*(f"reports/{n}/r/ev.json" for n in _ODD), "/lead/ev.json", "k"])
def test_an_s3_ref_gives_the_bucket_and_the_raw_key(key):
    """第一个 `/` 之前是桶名、之后原样是对象键：报告前缀含 `#`、`?`、`%41` 的键逐字交给 client；桶名之后紧接的 `/` 属于对象键，同样保留。"""
    s3 = _RecordingS3()
    assert compose.read_resource(f"s3://bkt/{key}", s3=s3) == f"bkt|{key}".encode()
    assert s3.calls == [("bkt", key)]


def test_an_s3_ref_without_a_client_uses_the_client_hook(monkeypatch):
    s3 = _RecordingS3()
    seen: list[dict] = []

    def make(**kw):
        seen.append(kw)
        return s3

    monkeypatch.setattr(compose, "_make_s3_client", make)
    assert compose.read_resource("s3://bkt/reports/build#4/ev.json", region="us-east-1", profile="dev") == b"bkt|reports/build#4/ev.json"
    assert seen == [{"region": "us-east-1", "profile": "dev"}] and s3.calls == [("bkt", "reports/build#4/ev.json")]


@pytest.mark.parametrize("uri", ["s3://", "s3://bkt", "s3://bkt/", "s3:///reports/ev.json"])
def test_an_s3_ref_without_a_bucket_or_a_key_is_refused(uri):
    s3 = _RecordingS3()
    assert (outcome(compose.read_resource, uri, s3=s3), s3.calls) == (Raised(ValueError, f"s3 引用缺桶名或对象键：{uri}"), [])


@pytest.mark.parametrize("uri", ["file://[", "https://[", "https://example.com/ev.json", "file://host/ev.json",
                                 "file://localhost/ev.json", "file://", "S3://bkt/k", "FILE:///tmp/ev.json", "rel/ev.json", ""])
def test_a_ref_that_is_neither_a_local_absolute_path_nor_s3_is_refused(uri):
    """别的 scheme、取不回绝对路径的 file 引用（不对当前目录解析）与相对的裸路径都抛同一种 ValueError，说明是这里给出的那一句，不是
    按 URI 解析时 `[` 引起的「Invalid IPv6 URL」。"""
    assert outcome(compose.read_resource, uri, s3=_RecordingS3()) == Raised(ValueError, f"既不是本机文件的绝对路径，也不是 s3 引用：{uri}")


def test_a_missing_local_file_raises_the_os_error(tmp_path):
    """路径里有 `[` 的 file 引用照常当作路径：文件不在时抛 FileNotFoundError（交给调用方按读不到处理），不再因解析而抛 ValueError。"""
    path = f"{tmp_path}/[missing].json"
    # 错误原文按本平台的 strerror 拼出
    assert outcome(compose.read_resource, f"file://{path}") == Raised(
        FileNotFoundError, f"[Errno {errno.ENOENT}] {os.strerror(errno.ENOENT)}: {path!r}")


def test_s3_keys_with_hash_question_and_percent_survive_a_real_botocore_round_trip(monkeypatch):
    """moto 上真实的 put_object 与 read_resource 的 get_object 往返：含 `#`、`?`、`%41` 的键各读回自己的那一份。另放一个键为
    `reports/build/r/ev.json` 的对象，按 URI 拆分时前两种都会读到它。"""
    import boto3
    from moto import mock_aws

    for k, v in (("AWS_ACCESS_KEY_ID", "testing"), ("AWS_SECRET_ACCESS_KEY", "testing"), ("AWS_DEFAULT_REGION", "us-east-1")):
        monkeypatch.setenv(k, v)
    keys = [f"reports/{n}/r/ev.json" for n in _ODD]
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket="bkt")
        s3.put_object(Bucket="bkt", Key="reports/build/r/ev.json", Body=b"decoy")
        for k in keys:
            s3.put_object(Bucket="bkt", Key=k, Body=f"body {k}".encode())
        for k in keys:
            assert compose.read_resource(f"s3://bkt/{k}", s3=s3) == f"body {k}".encode()
