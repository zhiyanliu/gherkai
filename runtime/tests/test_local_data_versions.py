"""云端后端接口版本、数据版本参数的命名与本方的三个值（ADR 0037 决策 6「数据版本参数」条、决策 7「常量与持久化的键」与约定一）。

参数的名字与三个键名属跨版本不变的约定，这里按字面钉住：改了它们，别的版本读到的就是另一个参数或另一组键。本方的三个值必须就是
三个常量本身，stack 写下的值与后端代码认的值才出自同一处。
"""
from __future__ import annotations

from gherkai_core import serialize, wire

from gherkai_runtime import data_versions, names
from gherkai_runtime.data_versions import local_data_versions


def test_backend_interface_version_is_a_positive_integer():
    v = names.BACKEND_INTERFACE_VERSION
    assert isinstance(v, int) and not isinstance(v, bool) and v >= 1


def test_the_data_versions_parameter_name_and_keys_are_fixed():
    assert names.DATA_VERSIONS_KEY == "data-versions"
    assert names.ssm_path("gherkai-", names.DATA_VERSIONS_KEY) == "/gherkai-backend/data-versions"
    assert (names.RUN_RECORD_FORMAT_FIELD, names.WORKER_PROTOCOL_FIELD, names.BACKEND_INTERFACE_FIELD) == (
        "run_record_format", "worker_protocol", "backend_interface")
    assert names.DATA_VERSIONS_FIELDS == ("run_record_format", "worker_protocol", "backend_interface")


def test_local_data_versions_are_the_three_constants_under_the_parameter_keys(monkeypatch):
    """三个常量换成互不相同的值再取：现在有两个同为 2，用原值照不出两个键交叉接错，也照不出某一项写成了字面量。常量在定义它的模块与
    data_versions 的命名空间里都换掉，取值写成「模块.常量」还是导入名都照得到。"""
    sentinels = {"RUN_RECORD_FORMAT_VERSION": (serialize, 101), "WORKER_PROTOCOL_VERSION": (wire, 102),
                 "BACKEND_INTERFACE_VERSION": (names, 103)}
    for name, (home, value) in sentinels.items():
        monkeypatch.setattr(home, name, value)
        monkeypatch.setattr(data_versions, name, value, raising=False)
    got = local_data_versions()
    assert tuple(got) == names.DATA_VERSIONS_FIELDS
    assert got == {names.RUN_RECORD_FORMAT_FIELD: 101, names.WORKER_PROTOCOL_FIELD: 102, names.BACKEND_INTERFACE_FIELD: 103}


def test_the_initial_values():
    """三个号随 1.5.0 发行冻结的初值：记录格式版本 2、协议版本 2、接口版本 1。改动其中一个要先按「加号的纪律」论证。"""
    assert local_data_versions() == {"run_record_format": 2, "worker_protocol": 2, "backend_interface": 1}
