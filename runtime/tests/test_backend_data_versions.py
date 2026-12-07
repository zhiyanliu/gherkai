"""读后端记下的数据版本、逐对比较与比不上时的说明（ADR 0037 决策 7「后端的三个值怎样读」「各入口比什么」「说明的要点」表）。

SSM 是替身（`_Ssm`：按路径给值或抛指定的错误，记下读过的路径）；错误用 botocore 真实的 `ClientError`，分类经生产代码的
`compose._aws_error_code` 与 `is_botocore_error`。受限角色在真实 AWS 上对不存在的参数给哪个错误码不在这里，列在部署之后要核的项里。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from gherkai_core.data_versions import DATA_VERSIONS_MUST_MATCH
from gherkai_runtime import data_versions as dv
from gherkai_runtime import names

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli" / "tests"))
from _exits import Raised, Table, outcome, parse_output  # noqa: E402

# 本方的三个值，test_local_data_versions.py 的 test_the_initial_values 按字面钉住：run 记录格式版本 2、worker 协议版本 2、云端后端接口版本 1
LOCAL = dv.local_data_versions()
DV_PATH = "/gherkai-backend/data-versions"
STAMP_PATH = "/gherkai-backend/version"


def _client_error(code: str, message: str = "x"):
    from botocore.exceptions import ClientError

    return ClientError({"Error": {"Code": code, "Message": message}}, "GetParameter")


class _Ssm:
    """按路径给值的 ssm 替身：`params` 里的值原样返回，`errors` 里的异常照抛，两者都没有的路径按参数不存在。"""

    def __init__(self, params=None, errors=None):
        self.params, self.errors, self.reads = dict(params or {}), dict(errors or {}), []

    def get_parameter(self, Name):
        self.reads.append(Name)
        if Name in self.errors:
            raise self.errors[Name]
        if Name not in self.params:
            raise _client_error("ParameterNotFound")
        return {"Parameter": {"Name": Name, "Value": self.params[Name]}}


def _read(raw=None, *, error=None, prefix="gherkai-"):
    path = names.ssm_path(prefix, names.DATA_VERSIONS_KEY)
    ssm = _Ssm({path: raw} if raw is not None else {}, {path: error} if error is not None else {})
    return dv.read_backend_data_versions(prefix=prefix, region="us-east-1", ssm=ssm), ssm


def _recorded(values=None) -> dv.BackendDataVersions:
    return dv.BackendDataVersions(prefix="gherkai-", region="us-east-1", found=True, values=dict(values or LOCAL))


# ---- 判读 ----

def test_a_valid_value_gives_the_three_values_in_the_parameter_key_order():
    raw = json.dumps({"backend_interface": 1, "worker_protocol": 2, "run_record_format": 2})
    got = dv.parse_data_versions(raw)
    assert got == {"run_record_format": 2, "worker_protocol": 2, "backend_interface": 1}
    assert tuple(got) == names.DATA_VERSIONS_FIELDS


@pytest.mark.parametrize("raw", [
    "not json",
    "[1, 2, 3]",
    '"run_record_format"',
    "2",
    "null",
    json.dumps({"run_record_format": 2, "worker_protocol": 2}),                                   # 少一个键
    json.dumps({"run_record_format": 2, "worker_protocol": 2, "backend_interface": 1, "x": 1}),   # 多一个键
    json.dumps({"run_record_format": 0, "worker_protocol": 2, "backend_interface": 1}),           # 不是正整数
    json.dumps({"run_record_format": -2, "worker_protocol": 2, "backend_interface": 1}),
    json.dumps({"run_record_format": True, "worker_protocol": 2, "backend_interface": 1}),        # 布尔值不算整数
    json.dumps({"run_record_format": 2.0, "worker_protocol": 2, "backend_interface": 1}),         # 带小数点的数不算
    json.dumps({"run_record_format": "2", "worker_protocol": 2, "backend_interface": 1}),
    json.dumps({"run_record_format": None, "worker_protocol": 2, "backend_interface": 1}),
    "[" * 100_000,                                                                                # 嵌套过深：读不懂，不抛
    "\x0c" + json.dumps({"run_record_format": 2, "worker_protocol": 2, "backend_interface": 1}) + "\x0c",  # 原值原样判读，不先去空白
    # 按标准 JSON 读（ADR 0037 决策 7「读的一方」的「标准 JSON」条）：被后一个重复键盖掉的值里有 NaN 一类字面量同样读不懂；某个值是超出
    # 可读范围的整数同样读不懂
    '{"run_record_format": NaN, "run_record_format": 2, "worker_protocol": 2, "backend_interface": 1}',
    '{"run_record_format": 2, "worker_protocol": 2, "backend_interface": ' + "1" * 4301 + "}",
], ids=["not-json", "array", "string", "number", "null", "missing-key", "extra-key", "zero", "negative", "bool",
        "float", "string-value", "null-value", "deep-nesting", "form-feed-wrapped", "nan-overridden-by-a-later-key", "long-integer"])
def test_contents_that_cannot_be_read(raw):
    assert dv.parse_data_versions(raw) is None


# ---- 读参数 ----

def test_reads_the_prefixed_parameter_once():
    got, ssm = _read(json.dumps(LOCAL), prefix="stage-")
    assert (got, got.path, ssm.reads) == (
        dv.BackendDataVersions(prefix="stage-", region="us-east-1", found=True,
                               values={"run_record_format": 2, "worker_protocol": 2, "backend_interface": 1}, excerpt=None),
        "/stage-backend/data-versions", ["/stage-backend/data-versions"])


def test_parameter_not_found_is_nothing_recorded():
    got, _ = _read()
    assert got == dv.BackendDataVersions(prefix="gherkai-", region="us-east-1", found=False, values=None, excerpt=None)


def test_unreadable_contents_keep_the_first_200_bytes_cut_at_a_character_boundary():
    raw = "版" * 100   # 每个字 3 个字节：前 200 个字节截在第 67 个字的中间，留 66 个字
    got, _ = _read(raw)
    assert got == dv.BackendDataVersions(prefix="gherkai-", region="us-east-1", found=True, values=None, excerpt="版" * 66)
    short, _ = _read("v1")
    assert short == dv.BackendDataVersions(prefix="gherkai-", region="us-east-1", found=True, values=None, excerpt="v1")


def test_whitespace_is_not_taken_as_a_missing_parameter():
    # 读到的值原样判读：只含空白的值是读不懂，不是没有记下
    got, _ = _read("   ")
    assert got == dv.BackendDataVersions(prefix="gherkai-", region="us-east-1", found=True, values=None, excerpt="   ")


def test_the_reader_judges_the_value_it_read_without_stripping_it():
    # 换页符包着的合法 JSON：去掉首尾空白之后读得懂，原值读不懂；读函数交给判读的是原值，摘录同样是原值
    raw = "\x0c" + json.dumps(LOCAL) + "\x0c"
    got, _ = _read(raw)
    assert got == dv.BackendDataVersions(prefix="gherkai-", region="us-east-1", found=True, values=None, excerpt=raw)


# 读数据版本参数被拒时的那半句事实：读哪个参数、在哪个区域、得到什么错误
READ_FAILURE_FACT = (f"在区域 us-east-1 读取 {DV_PATH}（这个后端记下的数据版本）失败："
                     "An error occurred (AccessDeniedException) when calling the GetParameter operation: not authorized。")


def test_other_aws_errors_are_a_read_failure_naming_the_parameter_and_region():
    got = outcome(_read, error=_client_error("AccessDeniedException", "not authorized"))
    # 处理办法点名前缀：读权限只授在部署的那个前缀之下时，前缀写错也可能落在读取失败；读取失败不是比不上，不带固定话
    assert (got, got.error.path) == (
        Raised(dv.DataVersionsReadError, f"{READ_FAILURE_FACT}请核对前缀、凭证、权限与区域后重新执行。"), DV_PATH)


def test_errors_that_are_not_from_aws_propagate():
    assert outcome(_read, error=RuntimeError("读端自身的缺陷")) == Raised(RuntimeError, "读端自身的缺陷")


def _not_from_aws_with_a_not_found_code() -> RuntimeError:
    """不是 botocore 的异常，却带着与 `ClientError` 同样形态的 `response`，错误码是 ParameterNotFound。"""
    error = RuntimeError("wrapper failed")
    error.response = {"Error": {"Code": "ParameterNotFound"}}
    return error


def test_errors_not_from_aws_propagate_even_when_they_carry_a_not_found_code():
    # 先按异常类型认出 AWS 错误，再看错误码：这样的异常不当作没有记下，原样抛出的是同一个异常对象
    error = _not_from_aws_with_a_not_found_code()
    got = outcome(_read, error=error)
    assert (got, got.error is error) == (Raised(RuntimeError, "wrapper failed"), True)


def test_both_readers_build_the_client_with_the_given_region_and_profile(monkeypatch):
    """没有给出 client 时，两个读函数都经 compose 的钩子建 client，交给它调用方给的区域与 profile（与之后读别的资源同一个凭证来源）。"""
    from gherkai_runtime import compose

    built: list = []
    ssm = _Ssm({DV_PATH: json.dumps(LOCAL), STAMP_PATH: "1.5.2"})

    def make_client(*, region, profile):
        built.append((region, profile))
        return ssm

    monkeypatch.setattr(compose, "_make_ssm_client", make_client)
    data = dv.read_backend_data_versions(prefix="gherkai-", region="eu-west-1", profile="team dev")
    release = dv.read_backend_release(prefix="gherkai-", region="eu-west-1", profile="team dev")
    assert (data, release, built, ssm.reads) == (
        dv.BackendDataVersions(prefix="gherkai-", region="eu-west-1", found=True,
                               values={"run_record_format": 2, "worker_protocol": 2, "backend_interface": 1}, excerpt=None),
        dv.BackendRelease(record=dv.ReleaseRecord.RECORDED, value="1.5.2", error=None),
        [("eu-west-1", "team dev"), ("eu-west-1", "team dev")], [DV_PATH, STAMP_PATH])


def test_an_aws_error_while_building_the_client_is_a_read_failure_too(monkeypatch):
    """建 client 时就得到的 AWS 错误（没有可用的区域）同样是读取失败；没有区域时说明不写「区域 None」。缺 boto3 的 ImportError 原样抛出，
    由命令行入口给它自己的一句。"""
    from botocore.exceptions import NoRegionError

    from gherkai_runtime import compose

    def no_region(*, region, profile):
        raise NoRegionError()

    monkeypatch.setattr(compose, "_make_ssm_client", no_region)
    with pytest.raises(dv.DataVersionsReadError) as caught:
        dv.read_backend_data_versions(prefix="gherkai-", region=None)
    assert str(caught.value).startswith(f"没有指定区域，读取 {DV_PATH}（这个后端记下的数据版本）失败：")
    assert "None" not in str(caught.value)

    def no_boto3(*, region, profile):
        raise ImportError("No module named 'boto3'")

    monkeypatch.setattr(compose, "_make_ssm_client", no_boto3)
    with pytest.raises(ImportError):
        dv.read_backend_data_versions(prefix="gherkai-", region="us-east-1")


# ---- 比较 ----

def test_equal_values_have_no_mismatch():
    compared = dv.compare_data_versions(_recorded())
    assert compared == dv.DataVersionsComparison(
        local={"run_record_format": 2, "worker_protocol": 2, "backend_interface": 1}, backend=_recorded(), mismatches=())
    assert [compared.mismatch(f) for f in names.DATA_VERSIONS_FIELDS] == [None, None, None]


def test_each_differing_number_is_one_mismatch_with_both_values():
    backend = {**LOCAL, names.BACKEND_INTERFACE_FIELD: LOCAL[names.BACKEND_INTERFACE_FIELD] + 1,
               names.WORKER_PROTOCOL_FIELD: LOCAL[names.WORKER_PROTOCOL_FIELD] + 5}
    compared = dv.compare_data_versions(_recorded(backend))
    interface = dv.DataVersionMismatch(field="backend_interface", local=1, backend=2)
    assert compared == dv.DataVersionsComparison(
        local={"run_record_format": 2, "worker_protocol": 2, "backend_interface": 1}, backend=_recorded(backend),
        mismatches=(dv.DataVersionMismatch(field="worker_protocol", local=2, backend=7), interface))
    assert (compared.mismatch(names.BACKEND_INTERFACE_FIELD), compared.mismatch(names.RUN_RECORD_FORMAT_FIELD)) == (
        interface, None)


def test_a_smaller_backend_value_is_the_same_kind_of_mismatch():
    # 只比是否相等、不分方向：后端的值小于本方与大于本方都是一个不合项
    lower = dv.compare_data_versions(_recorded({**LOCAL, names.RUN_RECORD_FORMAT_FIELD: 1}))
    record_format = dv.DataVersionMismatch(field="run_record_format", local=2, backend=1)
    assert (lower.mismatches, lower.mismatch(names.RUN_RECORD_FORMAT_FIELD)) == ((record_format,), record_format)


@pytest.mark.parametrize("backend", [
    dv.BackendDataVersions(prefix="gherkai-", region="us-east-1", found=False, values=None, excerpt=None),
    dv.BackendDataVersions(prefix="gherkai-", region="us-east-1", found=True, values=None, excerpt="v1"),
], ids=["not-recorded", "unreadable"])
def test_no_value_on_the_backend_matches_nothing(backend):
    compared = dv.compare_data_versions(backend)
    assert compared == dv.DataVersionsComparison(
        local={"run_record_format": 2, "worker_protocol": 2, "backend_interface": 1}, backend=backend, mismatches=(
            dv.DataVersionMismatch(field="run_record_format", local=2, backend=None),
            dv.DataVersionMismatch(field="worker_protocol", local=2, backend=None),
            dv.DataVersionMismatch(field="backend_interface", local=1, backend=None)))


def test_the_local_side_is_the_installed_constant(monkeypatch):
    # 本方一侧取常量：把接口版本换成 7，后端记下的还是原来的三个值，接口版本即不合、本方的值是 7
    monkeypatch.setattr(names, "BACKEND_INTERFACE_VERSION", 7)
    compared = dv.compare_data_versions(_recorded(LOCAL))
    assert compared == dv.DataVersionsComparison(
        local={"run_record_format": 2, "worker_protocol": 2, "backend_interface": 7}, backend=_recorded(LOCAL),
        mismatches=(dv.DataVersionMismatch(field="backend_interface", local=7, backend=1),))


def test_compare_with_backend_reads_once_and_compares():
    path = names.ssm_path("p-", names.DATA_VERSIONS_KEY)
    ssm = _Ssm({path: json.dumps({**LOCAL, names.BACKEND_INTERFACE_FIELD: 9})})
    compared = dv.compare_with_backend(prefix="p-", region="eu-west-1", ssm=ssm)
    assert (compared, ssm.reads) == (dv.DataVersionsComparison(
        local={"run_record_format": 2, "worker_protocol": 2, "backend_interface": 1},
        backend=dv.BackendDataVersions(prefix="p-", region="eu-west-1", found=True,
                                       values={"run_record_format": 2, "worker_protocol": 2, "backend_interface": 9},
                                       excerpt=None),
        mismatches=(dv.DataVersionMismatch(field="backend_interface", local=1, backend=9),)), ["/p-backend/data-versions"])


# ---- 版本戳另读 ----

def test_release_recorded_value():
    ssm = _Ssm({"/stage-backend/version": "1.5.2"})
    got = dv.read_backend_release(prefix="stage-", region="us-east-1", ssm=ssm)
    assert (got, got.shown, ssm.reads) == (
        dv.BackendRelease(record=dv.ReleaseRecord.RECORDED, value="1.5.2", error=None), "1.5.2", ["/stage-backend/version"])


def test_release_written_when_the_deploy_could_not_tell_its_version_is_shown_as_unknown():
    got = dv.read_backend_release(prefix="gherkai-", region="us-east-1", ssm=_Ssm({STAMP_PATH: names.UNKNOWN_RELEASE_VERSION}))
    assert (got, got.shown) == (dv.BackendRelease(record=dv.ReleaseRecord.RECORDED, value="unknown", error=None), "未知")


def test_release_not_recorded_and_read_failure_are_two_results_and_do_not_raise():
    missing = dv.read_backend_release(prefix="gherkai-", region="us-east-1", ssm=_Ssm())
    assert (missing, missing.shown) == (dv.BackendRelease(record=dv.ReleaseRecord.NOT_RECORDED, value=None, error=None), None)
    failed = dv.read_backend_release(prefix="gherkai-", region="us-east-1", ssm=_Ssm(
        errors={STAMP_PATH: _client_error("ThrottlingException", "rate exceeded")}))
    assert (failed, failed.shown) == (dv.BackendRelease(
        record=dv.ReleaseRecord.READ_FAILED, value=None,
        error="An error occurred (ThrottlingException) when calling the GetParameter operation: rate exceeded"), None)


def test_release_errors_that_are_not_from_aws_propagate():
    assert outcome(dv.read_backend_release, prefix="gherkai-", region="us-east-1",
                   ssm=_Ssm(errors={STAMP_PATH: RuntimeError("缺陷")})) == Raised(RuntimeError, "缺陷")


def test_release_errors_not_from_aws_propagate_even_when_they_carry_a_not_found_code():
    error = _not_from_aws_with_a_not_found_code()
    got = outcome(dv.read_backend_release, prefix="gherkai-", region="us-east-1", ssm=_Ssm(errors={STAMP_PATH: error}))
    assert (got, got.error is error) == (Raised(RuntimeError, "wrapper failed"), True)


# ---- 说明 ----

RELEASE = dv.BackendRelease(dv.ReleaseRecord.RECORDED, value="1.5.2")
UNKNOWN = dv.BackendRelease(dv.ReleaseRecord.RECORDED, value=names.UNKNOWN_RELEASE_VERSION)
NO_RELEASE = dv.BackendRelease(dv.ReleaseRecord.NOT_RECORDED)
RELEASE_FAILED = dv.BackendRelease(dv.ReleaseRecord.READ_FAILED, error="AccessDenied: no")


def _interface_differs():
    return dv.compare_data_versions(_recorded({**LOCAL, names.BACKEND_INTERFACE_FIELD: 5}))


@pytest.mark.parametrize(("release", "clause"), [
    (RELEASE, "后端记下的发行版本：1.5.2"),
    (UNKNOWN, "后端记下的发行版本：未知"),
    (NO_RELEASE, "后端没有记下发行版本"),
    (RELEASE_FAILED, "未能读取后端记下的发行版本：AccessDenied: no"),
], ids=["recorded", "unknown", "not-recorded", "read-failed"])
def test_interface_differs(release, clause):
    i = LOCAL[names.BACKEND_INTERFACE_FIELD]
    assert dv.interface_problem_message(_interface_differs(), cli_version="1.6.0", release=release) == (
        f"本机 gherkai 1.6.0 与这个云端后端（前缀 gherkai-，区域 us-east-1）的云端后端接口版本不同：本机 {i}，后端记下的是 5"
        f"（{clause}）。没有读写这个后端的任何 run 记录。{DATA_VERSIONS_MUST_MATCH}")


def test_the_local_release_that_cannot_be_told_is_written_as_unknown_in_place():
    """本机的发行版本取不到时在原位写「未知」，与后接的汉字之间不留空格（ADR 0037 决策 7 总则 4 的样例「本机 gherkai 未知」）。"""
    assert dv.interface_problem_message(_interface_differs(), cli_version=None, release=RELEASE) == (
        "本机 gherkai 未知与这个云端后端（前缀 gherkai-，区域 us-east-1）的云端后端接口版本不同：本机 1，后端记下的是 5"
        f"（后端记下的发行版本：1.5.2）。没有读写这个后端的任何 run 记录。{DATA_VERSIONS_MUST_MATCH}")
    nothing = dv.compare_data_versions(dv.BackendDataVersions(prefix="gherkai-", region="us-east-1", found=False))
    assert dv.interface_problem_message(nothing, cli_version=None, release=NO_RELEASE) == (
        f"在区域 us-east-1 的 {DV_PATH} 读不到这个后端记下的数据版本（这个前缀与区域下也没有记下发行版本）。"
        f"本机 gherkai 未知的云端后端接口版本是 1。{DATA_VERSIONS_MUST_MATCH}")
    unreadable = dv.compare_data_versions(dv.BackendDataVersions(prefix="gherkai-", region="us-east-1", found=True,
                                                                 excerpt="v1"))
    assert dv.interface_problem_message(unreadable, cli_version=None, release=RELEASE) == (
        f"{DV_PATH} 的内容读不懂：v1（后端记下的发行版本：1.5.2；本机 gherkai 未知）。{DATA_VERSIONS_MUST_MATCH}")


@pytest.mark.parametrize(("release", "clause"), [
    (dv.BackendRelease(dv.ReleaseRecord.RECORDED, value="1.4.9"), "后端记下的发行版本：1.4.9"),
    (NO_RELEASE, "这个前缀与区域下也没有记下发行版本"),
    (RELEASE_FAILED, "未能读取后端记下的发行版本：AccessDenied: no"),
], ids=["recorded", "not-recorded", "read-failed"])
def test_nothing_recorded_names_the_full_parameter_path_and_the_region(release, clause):
    compared = dv.compare_data_versions(dv.BackendDataVersions(prefix="gherkai-", region="us-east-1", found=False))
    assert dv.interface_problem_message(compared, cli_version="1.5.0", release=release) == (
        f"在区域 us-east-1 的 {DV_PATH} 读不到这个后端记下的数据版本（{clause}）。"
        f"本机 gherkai 1.5.0 的云端后端接口版本是 {LOCAL[names.BACKEND_INTERFACE_FIELD]}。{DATA_VERSIONS_MUST_MATCH}")


@pytest.mark.parametrize(("release", "clause"), [
    (RELEASE, "后端记下的发行版本：1.5.2"),
    (NO_RELEASE, "后端没有记下发行版本"),   # 参数在，后端部署过：不写「也没有记下」
    (RELEASE_FAILED, "未能读取后端记下的发行版本：AccessDenied: no"),
], ids=["recorded", "not-recorded", "read-failed"])
def test_unreadable_contents_carry_the_excerpt(release, clause):
    compared = dv.compare_data_versions(dv.BackendDataVersions(prefix="gherkai-", region="us-east-1", found=True,
                                                               excerpt='{"v": 1}'))
    assert dv.interface_problem_message(compared, cli_version="1.6.0", release=release) == (
        f'{DV_PATH} 的内容读不懂：{{"v": 1}}（{clause}；本机 gherkai 1.6.0）。{DATA_VERSIONS_MUST_MATCH}')


def test_no_interface_message_when_the_interface_matches():
    assert outcome(dv.interface_problem_message, dv.compare_data_versions(_recorded()), cli_version="1.5.0",
                   release=RELEASE) == Raised(ValueError, "云端后端接口版本相同，没有要说明的不合")


def test_submit_record_format_and_protocol_sentences():
    fmt = dv.DataVersionMismatch(names.RUN_RECORD_FORMAT_FIELD, 4, 3)
    assert dv.submit_mismatch_message(fmt, cli_version="1.6.0", release=RELEASE) == (
        f"本机 gherkai 1.6.0 写出的 run 记录格式版本是 4，这个后端记下的是 3（后端记下的发行版本：1.5.2）。"
        f"没有写下任何记录。{DATA_VERSIONS_MUST_MATCH}")
    assert dv.submit_mismatch_message(fmt, cli_version=None, release=RELEASE) == (
        f"本机 gherkai 未知写出的 run 记录格式版本是 4，这个后端记下的是 3（后端记下的发行版本：1.5.2）。"
        f"没有写下任何记录。{DATA_VERSIONS_MUST_MATCH}")
    proto = dv.DataVersionMismatch(names.WORKER_PROTOCOL_FIELD, 3, 2)
    assert dv.submit_mismatch_message(proto, cli_version=None, release=NO_RELEASE) == (
        f"本机 gherkai 未知的 worker 协议版本是 3，这个后端记下的是 2（后端没有记下发行版本）。没有写下任何记录。{DATA_VERSIONS_MUST_MATCH}")


def test_submit_sentence_is_only_for_the_two_numbers_it_compares():
    assert outcome(dv.submit_mismatch_message, dv.DataVersionMismatch(names.BACKEND_INTERFACE_FIELD, 2, 1),
                   cli_version="1.6.0", release=RELEASE) == Raised(
        ValueError, "云端提交另比的只有记录格式版本与协议版本，不说明 backend_interface")


def test_push_protocol_sentence():
    """push-worker 在接口版本相同之后比命令行工具自己的 worker 协议版本（「说明的要点」表「推送：协议版本不同」一行的前一句）。"""
    proto = dv.DataVersionMismatch(names.WORKER_PROTOCOL_FIELD, 3, 2)
    assert dv.push_mismatch_message(proto, cli_version="1.6.0", release=RELEASE) == (
        f"本机 gherkai 1.6.0 的 worker 协议版本是 3，这个后端记下的是 2（后端记下的发行版本：1.5.2）。没有推送这个镜像。"
        f"{DATA_VERSIONS_MUST_MATCH}")
    assert dv.push_mismatch_message(proto, cli_version=None, release=RELEASE_FAILED) == (
        f"本机 gherkai 未知的 worker 协议版本是 3，这个后端记下的是 2（未能读取后端记下的发行版本：AccessDenied: no）。"
        f"没有推送这个镜像。{DATA_VERSIONS_MUST_MATCH}")
    assert outcome(dv.push_mismatch_message, dv.DataVersionMismatch(names.RUN_RECORD_FORMAT_FIELD, 4, 3),
                   cli_version="1.6.0", release=RELEASE) == Raised(
        ValueError, "推送另比的只有命令行工具的协议版本，不说明 run_record_format")


@pytest.mark.parametrize("backend, side", [
    (3, "，这个后端记下的也是 3"),
    (2, "，这个后端记下的是 2"),
    (None, ""),
], ids=["backend-same-as-cli", "backend-differs", "backend-without-a-value"])
def test_push_image_protocol_sentence(backend, side):
    """镜像的协议版本标注与命令行工具的不同（「说明的要点」表「推送：协议版本不同」一行的后一句）：后端与命令行工具相同时写「也是」，
    不同时（deploy 在 cdk 之前核基础镜像）照写后端的值，后端没有记下或读不懂数据版本、没有值时不写后端一侧。"""
    assert dv.push_image_mismatch_message(image="acme:img", image_version="4", cli_version="1.6.0", local=3,
                                          backend=backend) == (
        f"镜像 acme:img 的 worker 协议版本是 4，本机 gherkai 1.6.0 是 3{side}。没有推送这个镜像。{DATA_VERSIONS_MUST_MATCH}")


def test_messages_state_facts_only():
    # 不按方向说该升哪一边、不拼命令；固定话只在末尾出现一次。接口版本不同与推送时协议版本不同的说明，同一组输入的整句在
    # test_interface_differs 与 test_push_protocol_sentence 里
    assert dv.submit_mismatch_message(dv.DataVersionMismatch(names.WORKER_PROTOCOL_FIELD, 3, 2), cli_version="1.6.0",
                                      release=RELEASE) == (
        "本机 gherkai 1.6.0 的 worker 协议版本是 3，这个后端记下的是 2（后端记下的发行版本：1.5.2）。没有写下任何记录。"
        f"{DATA_VERSIONS_MUST_MATCH}")


# ---- doctor 的数据版本一行 ----

def test_doctor_detail_lists_three_pairs_and_both_releases_when_all_match():
    detail = dv.doctor_detail(dv.compare_data_versions(_recorded()), cli_version="1.5.0", release=RELEASE)
    assert detail == ("本机与后端的数据版本都相同。run 记录格式版本 后端 2、本机 2；worker 协议版本 后端 2、本机 2；"
                      "云端后端接口版本 后端 1、本机 1（后端记下的发行版本：1.5.2；本机 gherkai 1.5.0）")


def test_doctor_detail_names_the_numbers_that_differ_without_the_fixed_phrase():
    """协议版本不同：先点名不同的号，三对值照列、两边的发行版本照写，不加固定话（命令照常往下，总则 4）。"""
    backend = {**LOCAL, names.WORKER_PROTOCOL_FIELD: LOCAL[names.WORKER_PROTOCOL_FIELD] + 1}
    detail = dv.doctor_detail(dv.compare_data_versions(_recorded(backend)), cli_version=None, release=UNKNOWN)
    assert detail == ("worker 协议版本与后端不同。run 记录格式版本 后端 2、本机 2；worker 协议版本 后端 3、本机 2；"
                      "云端后端接口版本 后端 1、本机 1（后端记下的发行版本：未知；本机 gherkai 未知）")
    two = {**backend, names.BACKEND_INTERFACE_FIELD: LOCAL[names.BACKEND_INTERFACE_FIELD] + 1}
    assert dv.doctor_detail(dv.compare_data_versions(_recorded(two)), cli_version="1.5.0", release=RELEASE) == (
        "worker 协议版本、云端后端接口版本与后端不同。run 记录格式版本 后端 2、本机 2；worker 协议版本 后端 3、本机 2；"
        "云端后端接口版本 后端 2、本机 1（后端记下的发行版本：1.5.2；本机 gherkai 1.5.0）")


def test_doctor_detail_when_nothing_is_recorded_names_the_full_path_and_the_region():
    compared = dv.compare_data_versions(dv.BackendDataVersions(prefix="acme-", region="eu-west-1", found=False))
    detail = dv.doctor_detail(compared, cli_version="1.5.0", release=NO_RELEASE)
    assert detail == ("在区域 eu-west-1 的 /acme-backend/data-versions 读不到这个后端记下的数据版本。"
                      "run 记录格式版本 后端未记下、本机 2；worker 协议版本 后端未记下、本机 2；云端后端接口版本 后端未记下、本机 1"
                      "（这个前缀与区域下也没有记下发行版本；本机 gherkai 1.5.0）")


def test_doctor_detail_when_the_contents_are_unreadable_carries_the_excerpt():
    compared = dv.compare_data_versions(dv.BackendDataVersions(prefix="gherkai-", region="us-east-1", found=True,
                                                               excerpt='{"v": 1}'))
    detail = dv.doctor_detail(compared, cli_version="1.5.0", release=NO_RELEASE)
    assert detail == (f'{DV_PATH} 的内容读不懂：{{"v": 1}}。'
                      "run 记录格式版本 后端读不懂、本机 2；worker 协议版本 后端读不懂、本机 2；云端后端接口版本 后端读不懂、本机 1"
                      "（后端没有记下发行版本；本机 gherkai 1.5.0）")


def test_a_read_failure_also_offers_the_fact_without_the_remedy():
    """读取失败的说明分两半：`fact` 只陈述读哪个参数、在哪个区域、得到什么错误；整句另接处理办法。deploy 在 cdk 之后读取失败时接的是
    部署四步共用的收尾句，用的是前一半。"""
    got = outcome(_read, error=_client_error("AccessDeniedException", "not authorized"))
    assert (got, got.error.fact) == (
        Raised(dv.DataVersionsReadError, f"{READ_FAILURE_FACT}请核对前缀、凭证、权限与区域后重新执行。"), READ_FAILURE_FACT)


# ---- deploy 的数据版本表与 cdk 之后比不上时的一句 ----

def _report_blocks(report: str) -> list:
    """`deploy_report` 给出的一段逐段解析（表格成 `Table`、其余每行一个字符串）。这一段不带末尾的换行，由调用方写出时接上：解析之前
    接上它，这一段自己若以换行结尾，结果的末尾即多出一个空行。"""
    return parse_output(report + "\n")


DEPLOY_TABLE_HEADER = ["数据版本", "后端", "本次"]


@pytest.fixture
def _plain_tables(monkeypatch):
    from gherkai_runtime import textui

    monkeypatch.setattr(textui, "use_color", lambda: False)
    monkeypatch.setattr(textui, "output_width", lambda: textui.NO_WRAP_WIDTH)


@pytest.mark.parametrize("release, clause", [
    (RELEASE, "后端记下的发行版本：1.5.2"), (UNKNOWN, "后端记下的发行版本：未知"), (NO_RELEASE, "后端没有记下发行版本"),
    (RELEASE_FAILED, "未能读取后端记下的发行版本：AccessDenied: no"),
], ids=["recorded", "unknown", "not-recorded", "read-failed"])
def test_deploy_report_has_a_header_with_both_releases_and_three_rows(_plain_tables, release, clause):
    """deploy 的数据版本表：表头写两边的发行版本（版本戳不存在写没有记下，不用「也没有记下」的写法：stack 已在），三行列全三个号、
    相同的号也列，不加固定话。"""
    backend = {**LOCAL, names.RUN_RECORD_FORMAT_FIELD: LOCAL[names.RUN_RECORD_FORMAT_FIELD] + 1}
    report = dv.deploy_report(dv.compare_data_versions(_recorded(backend)), cli_version="1.6.0", release=release)
    assert _report_blocks(report) == [
        f"后端记下的数据版本与本次的不同（{clause}，本次是 gherkai 1.6.0）：",
        Table(DEPLOY_TABLE_HEADER, [["run 记录格式版本", "3", "2"], ["worker 协议版本", "2", "2"], ["云端后端接口版本", "1", "1"]])]


def test_deploy_report_writes_the_missing_and_the_unreadable_backend_side(_plain_tables):
    """后端没有记下：后端一格写「未记下」，随后一句「这个后端没有记下数据版本」；读不懂：写「读不懂」，随后那一句带原值的前一段。
    这两种情形的表头只作表的标题，不说后端记下的数据版本与本次的不同：后端没有读得出的值。本次一侧取不到发行版本写「未知」。"""
    missing = dv.compare_data_versions(dv.BackendDataVersions(prefix="gherkai-", region="us-east-1", found=False))
    report = dv.deploy_report(missing, cli_version=None, release=NO_RELEASE)
    assert _report_blocks(report) == [
        "后端与本次的数据版本（后端没有记下发行版本，本次是 gherkai 未知）：",
        Table(DEPLOY_TABLE_HEADER,
              [["run 记录格式版本", "未记下", "2"], ["worker 协议版本", "未记下", "2"], ["云端后端接口版本", "未记下", "1"]]),
        "这个后端没有记下数据版本。"]
    unreadable = dv.compare_data_versions(dv.BackendDataVersions(prefix="gherkai-", region="us-east-1", found=True,
                                                                 excerpt='{"v": 1}'))
    report = dv.deploy_report(unreadable, cli_version="1.6.0", release=RELEASE)
    assert _report_blocks(report) == [
        "后端与本次的数据版本（后端记下的发行版本：1.5.2，本次是 gherkai 1.6.0）：",
        Table(DEPLOY_TABLE_HEADER,
              [["run 记录格式版本", "读不懂", "2"], ["worker 协议版本", "读不懂", "2"], ["云端后端接口版本", "读不懂", "1"]]),
        '这个后端记下的数据版本读不懂：{"v": 1}']


def test_no_deploy_report_or_after_cdk_sentence_when_everything_matches():
    assert outcome(dv.deploy_report, dv.compare_data_versions(_recorded()), cli_version="1.6.0", release=RELEASE) == Raised(
        ValueError, "数据版本都相同，deploy 不输出数据版本表")
    assert outcome(dv.deploy_after_cdk_message, dv.compare_data_versions(_recorded()), cli_version="1.6.0",
                   release=RELEASE) == Raised(ValueError, "数据版本都相同，没有要说明的不合")


def test_the_after_cdk_sentence_follows_the_sample_and_gives_no_rerun_hint():
    """cdk 之后比不上：与「说明的要点」表那一行的样例同构——stack 已生效、比不上的号在两边的值、两边的发行版本、后三步都没有做、
    固定话；几个号都不同时逐个列出；不给重新执行 gherkai deploy 的提示。"""
    rf = names.RUN_RECORD_FORMAT_FIELD
    one = dv.compare_data_versions(_recorded({**LOCAL, rf: LOCAL[rf] + 1}))
    said = dv.deploy_after_cdk_message(one, cli_version="1.6.0", release=dv.BackendRelease(dv.ReleaseRecord.RECORDED,
                                                                                            value="1.7.0"))
    assert said == (f"本次部署的 stack 已生效，后端现在记下的数据版本与本次部署的不同：run 记录格式版本 后端 {LOCAL[rf] + 1} · "
                    f"本次 {LOCAL[rf]}（后端记下的发行版本：1.7.0，本次是 gherkai 1.6.0）。"
                    f"本次没有同步基础镜像、没有初始化默认指针、没有重派生既有变体。{DATA_VERSIONS_MUST_MATCH}")
    wp = names.WORKER_PROTOCOL_FIELD
    two = dv.compare_data_versions(_recorded({**LOCAL, rf: LOCAL[rf] + 1, wp: LOCAL[wp] + 2}))
    said = dv.deploy_after_cdk_message(two, cli_version=None, release=UNKNOWN)
    assert said == ("本次部署的 stack 已生效，后端现在记下的数据版本与本次部署的不同：run 记录格式版本 后端 3 · 本次 2；"
                    "worker 协议版本 后端 4 · 本次 2（后端记下的发行版本：未知，本次是 gherkai 未知）。"
                    f"本次没有同步基础镜像、没有初始化默认指针、没有重派生既有变体。{DATA_VERSIONS_MUST_MATCH}")


def test_the_after_cdk_sentence_names_the_parameter_when_nothing_is_recorded_or_it_is_unreadable():
    missing = dv.compare_data_versions(dv.BackendDataVersions(prefix="acme-", region="eu-west-1", found=False))
    said = dv.deploy_after_cdk_message(missing, cli_version="1.6.0", release=NO_RELEASE)
    assert said == ("本次部署的 stack 已生效，在区域 eu-west-1 的 /acme-backend/data-versions 读不到后端现在记下的数据版本："
                    "run 记录格式版本 后端未记下 · 本次 2；worker 协议版本 后端未记下 · 本次 2；云端后端接口版本 后端未记下 · 本次 1"
                    "（后端没有记下发行版本，本次是 gherkai 1.6.0）。"
                    f"本次没有同步基础镜像、没有初始化默认指针、没有重派生既有变体。{DATA_VERSIONS_MUST_MATCH}")
    unreadable = dv.compare_data_versions(dv.BackendDataVersions(prefix="gherkai-", region="us-east-1", found=True,
                                                                 excerpt="oops"))
    said = dv.deploy_after_cdk_message(unreadable, cli_version="1.6.0", release=RELEASE_FAILED)
    assert said == (f"本次部署的 stack 已生效，后端现在记下的数据版本读不懂（{DV_PATH} 的内容：oops）："
                    "run 记录格式版本 后端读不懂 · 本次 2；worker 协议版本 后端读不懂 · 本次 2；云端后端接口版本 后端读不懂 · 本次 1"
                    "（未能读取后端记下的发行版本：AccessDenied: no，本次是 gherkai 1.6.0）。"
                    f"本次没有同步基础镜像、没有初始化默认指针、没有重派生既有变体。{DATA_VERSIONS_MUST_MATCH}")
