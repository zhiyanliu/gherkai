"""云端命令开头读后端数据版本的两步（`gherkai_runtime.data_versions` 的 `read_backend_data_versions` 与 `read_backend_release`）的替身，
CLI 一侧的测试共用。

缺省读到本方的三个值（与本 CLI 同一组数据版本的后端），比较与说明照常经生产代码；版本戳缺省读到一个发行版本。读参数本身失败的情形
不经这里：用例把 `compose._make_ssm_client` 换成抛错的 client，走真实的读函数。
"""
from __future__ import annotations

from gherkai_runtime import data_versions, names

STUB_RELEASE = data_versions.BackendRelease(data_versions.ReleaseRecord.RECORDED, value="1.5.0")


def stub_backend_data_versions(monkeypatch, *, values=None, found: bool = True, excerpt: str | None = None,
                               release: data_versions.BackendRelease = STUB_RELEASE, reads: list | None = None) -> None:
    """把读后端数据版本参数与读版本戳两步换成替身。

    `values` 缺省是本方的三个值，给出映射时读到它（例如改大接口版本即接口版本不同）；`found=False` 是参数不存在；`excerpt` 给出时是
    内容读不懂、原值的前一段是它。`release` 是另读版本戳的结果。`reads` 给出列表时记下每次读的（哪一个参数, 前缀, 区域, profile）：
    数据版本参数记 `"data-versions"`，版本戳记 `"version"`。"""

    def read(*, prefix, region, profile=None, ssm=None):
        if reads is not None:
            reads.append(("data-versions", prefix, region, profile))
        if not found:
            return data_versions.BackendDataVersions(prefix=prefix, region=region, found=False)
        if excerpt is not None:
            return data_versions.BackendDataVersions(prefix=prefix, region=region, found=True, excerpt=excerpt)
        got = data_versions.local_data_versions() if values is None else dict(values)
        return data_versions.BackendDataVersions(prefix=prefix, region=region, found=True, values=got)

    def read_release(*, prefix, region, profile=None, ssm=None):
        if reads is not None:
            reads.append(("version", prefix, region, profile))
        return release

    monkeypatch.setattr(data_versions, "read_backend_data_versions", read)
    monkeypatch.setattr(data_versions, "read_backend_release", read_release)


def with_interface(value: int) -> dict:
    """本方的三个值，只把云端后端接口版本换成 `value`。"""
    return {**data_versions.local_data_versions(), names.BACKEND_INTERFACE_FIELD: value}
