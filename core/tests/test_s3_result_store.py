"""ResultStore 两个 adapter 的对拍（本机文件与 moto 上的 S3，不产生真实 AWS 费用）：同一批行为断言，覆盖 ADR 0030 决定三「点名」条
与决定六里定 ResultStore 后端为 S3 的那一条。

- 每次保存一份、带写入方给出的标识：同一个 job 以两个标识各存一份，各自读回、互不影响；同一个标识再存即覆盖；不存在的标识读回 None。
- 落点只由标识构成：本机的文件名与 S3 的键在 `jobs/` 之后都是 `<quote(标识)>.json`，不带 scope_id；scope_id 含 `/`、`:`、空格、汉字，
  以及 200 个字符以上的汉字 scope_id 都能存取（文件名长度与 scope_id 无关）；含 `/` 的标识也只占一段。
- 端口与两个 adapter 都不提供列举；S3 adapter 存、取、取不到都不发列举请求。
- 存下的整份字节与逐键写出的字面量相等，按标识读时忽略各层不认识的键（ADR 0037 决策 7「读的一方」与「机械护栏（暂不做）」的前提）。
物理落点的取法各端不同（本机列 `jobs/` 目录，S3 列前缀），只在测试里用来核对落点，不经 adapter。
S3 一侧另有：键前缀隔离不同的 run；NoSuchKey 之外的读取失败照常抛出。
"""
from __future__ import annotations

import inspect
import json
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import pytest

from gherkai_core.adapters.result_store.local import LocalResultStore
from gherkai_core.model import Job, JobResult, Status
from gherkai_core.ports import ResultStore
from tests.test_stores import _job_def, _sample_run

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli" / "tests"))
from _exits import AwsRequest, Raised, aws_requests, json_doc, outcome, typed  # noqa: E402

_ID_A = "00000000000000a1"
_ID_B = "00000000000000b2"


@dataclass
class _Side:
    """一个 adapter 与核对它的物理落点的办法。names(run_id) 是这个 run 的明细落点下各份的名字（本机为 jobs/ 下的文件名，S3 为键在
    jobs/ 之后的一段），排好序；raw(run_id, 标识) 读出那一份落盘的字节，put_raw(run_id, 标识, 字节) 直接写进那个落点（别的写方写下、
    本版本不认识的内容只能这样造）。"""

    store: object
    names: Callable[[str], list[str]]
    raw: Callable[[str, str], bytes]
    put_raw: Callable[[str, str, bytes], None]


@pytest.fixture(params=["local", "s3"])
def side(request, tmp_path) -> _Side:
    if request.param == "local":
        root = tmp_path / "runs"

        def local_names(run_id: str) -> list[str]:
            jobs_dir = root / run_id / "jobs"
            return sorted(p.name for p in jobs_dir.iterdir()) if jobs_dir.is_dir() else []

        def local_path(run_id: str, result_id: str):
            return root / run_id / "jobs" / f"{quote(result_id, safe='')}.json"

        def local_put(run_id: str, result_id: str, data: bytes) -> None:
            local_path(run_id, result_id).parent.mkdir(parents=True, exist_ok=True)
            local_path(run_id, result_id).write_bytes(data)

        return _Side(LocalResultStore(root), local_names, lambda run_id, result_id: local_path(run_id, result_id).read_bytes(),
                     local_put)
    aws = request.getfixturevalue("aws")
    from gherkai_core.adapters.result_store.s3 import S3ResultStore

    def s3_names(run_id: str) -> list[str]:
        prefix = f"{run_id}/jobs/"
        listed = aws["s3"].list_objects_v2(Bucket=aws["bucket"], Prefix=prefix)
        return sorted(o["Key"][len(prefix):] for o in listed.get("Contents", []))

    def s3_key(run_id: str, result_id: str) -> str:
        return f"{run_id}/jobs/{quote(result_id, safe='')}.json"

    return _Side(S3ResultStore(aws["s3"], aws["bucket"]), s3_names,
                 lambda run_id, result_id: aws["s3"].get_object(Bucket=aws["bucket"], Key=s3_key(run_id, result_id))["Body"].read(),
                 lambda run_id, result_id, data: aws["s3"].put_object(Bucket=aws["bucket"], Key=s3_key(run_id, result_id), Body=data))


def _jr(scope_id: str, status: Status = Status.PASSED, *, session: str | None = None) -> JobResult:
    return JobResult(job=_job_def(scope_id, scope_id, "midscene"), status=status, session_id=session)


# ---------- 每次保存一份、按标识取 ----------

def test_saves_round_trip_by_id_with_the_definition_embedded(side):
    """样例 run 的两份明细各以一个标识存下，按标识读回与存下的相等（自包含：嵌完整的 job 定义）。"""
    r = _sample_run("run-2")
    ids = {jr.scope_id: f"{n:016x}" for n, jr in enumerate(r.details)}
    for jr in r.details:
        side.store.save_job_result("run-2", ids[jr.scope_id], jr)
    got = [side.store.load_job_result("run-2", ids[jr.scope_id]) for jr in r.details]
    assert typed(got) == typed(list(r.details))
    assert side.store.load_job_result("run-2", ids["features/wiki.feature:6"]).job.scenarios[0].steps[1].text == "搜索 OpenAI"


# ---------- 读回整份与不认识的键（ADR 0037 决策 7「机械护栏（暂不做）」的前提与「读的一方」）----------

def _full_detail() -> JobResult:
    """一个设备 job 的判定明细，每一项都有值：会话记录与两个设备计量键、各级时长与产物、step 级的票数、错误类型、失败原因与短路标记，
    job 级的错误类型与说明。"""
    from gherkai_core.model import (DeviceFarmRequest, ReportRef, ResourceUri, Scenario, ScenarioResult, SessionRecord, Step, StepResult,
                                    Target, Votes)

    job = Job(scope_id="android-web", scope_name="安卓网页", engine="midscene", timeout_s=1500.0,
              scenarios=(Scenario(id="features/m.feature:3", name="搜索", steps=(Step(0, "Given", "打开首页"), Step(1, "Then", "看到结果"))),),
              target=Target(device="android", ui_kind="web"),
              device_request=DeviceFarmRequest(project_arn="arn:p", os_version="15", billing_method="METERED", acquire_timeout_s=600.0))
    return JobResult(
        job=job, status=Status.ERROR, session_id="arn:session-1", total_tokens=1200, total_time_worked_s=42.5, duration_ms=61000.0,
        error_type="worker_exited", message="worker 退出",
        report_refs=(ReportRef(kind="report", ref=ResourceUri("s3://b/k/index.html")),),
        scenarios=[ScenarioResult(
            scenario_id="features/m.feature:3", status=Status.ERROR, duration_ms=60000.0,
            report_refs=(ReportRef(kind="video", ref=ResourceUri("s3://b/k/video.mp4"), label="录像"),),
            steps=[StepResult(index=0, status=Status.ERROR, duration_ms=60000.0, votes=Votes(yes=1, total=3),
                              error_type="element_not_found", message="找不到搜索框",
                              report_refs=(ReportRef(kind="evidence", ref=ResourceUri("s3://b/k/e0.png")),)),
                   StepResult(index=1, status=Status.SKIPPED, shortcircuited=True)])],
        sessions=[SessionRecord(session_id="arn:session-1", name="pixel-8", origin="created", release="confirmed", observed_s=58.0,
                                provider_minutes={"metered": 1.0}, device={"platform": "android", "model": "Pixel 8"})],
        device_observed_s=58.0, device_observed_missing=0,
    )


def _full_detail_record() -> dict:
    """`_full_detail()` 存下的判定明细（自包含形态，嵌着完整的 job 定义），逐键写出。"""
    return {
        "job": {"scope_id": "android-web", "scope_name": "安卓网页", "engine": "midscene",
                "scenarios": [{"id": "features/m.feature:3", "name": "搜索", "steps": [
                    {"index": 0, "keyword": "Given", "text": "打开首页"}, {"index": 1, "keyword": "Then", "text": "看到结果"}]}],
                "assertion_votes": 1, "timeout_s": 1500.0, "target": {"device": "android", "ui_kind": "web"},
                "device_request": {"provider": "aws-device-farm", "billing_method": "METERED", "project_arn": "arn:p",
                                   "acquire_timeout_s": 600.0, "os_version": "15"}},
        "status": "error", "duration_ms": 61000.0, "total_tokens": 1200, "total_time_worked_s": 42.5, "session_id": "arn:session-1",
        "error_type": "worker_exited", "message": "worker 退出",
        "sessions": [{"session_id": "arn:session-1", "name": "pixel-8", "origin": "created", "release": "confirmed", "observed_s": 58.0,
                      "provider_minutes": {"metered": 1.0}, "device": {"platform": "android", "model": "Pixel 8"}}],
        "device_observed_s": 58.0, "device_observed_missing": 0,
        "report_refs": [{"kind": "report", "ref": "s3://b/k/index.html", "label": None}],
        "scenarios": [{"scenario_id": "features/m.feature:3", "status": "error", "duration_ms": 60000.0,
                       "report_refs": [{"kind": "video", "ref": "s3://b/k/video.mp4", "label": "录像"}],
                       "steps": [{"index": 0, "status": "error", "duration_ms": 60000.0, "votes": {"yes": 1, "total": 3},
                                  "error_type": "element_not_found", "message": "找不到搜索框",
                                  "report_refs": [{"kind": "evidence", "ref": "s3://b/k/e0.png", "label": None}], "shortcircuited": False},
                                 {"index": 1, "status": "skipped", "duration_ms": None, "votes": None, "error_type": None, "message": None,
                                  "report_refs": [], "shortcircuited": True}]}],
    }


def test_a_saved_detail_reads_back_whole_as_written(side):
    """存下的一份判定明细读回落盘的整份字节，与逐键写出的字面量相等（两个 adapter 同一形态）：step 级的票数、错误类型、失败原因、产物
    与短路标记，scenario 级与 job 级的产物，会话记录与设备计量都在原位、用原来的键名。"""
    side.store.save_job_result("run-d", _ID_A, _full_detail())
    assert json_doc(side.raw("run-d", _ID_A).decode("utf-8"), end="") == _full_detail_record()


def test_reading_a_detail_ignores_keys_it_does_not_know(side):
    """按标识读判定明细（两个 adapter）对顶层与嵌套各层（job 定义及其测试目标与设备请求、scenario、step、票数、产物、会话记录）多出的
    不认识的键都忽略（ADR 0037 决策 7「读的一方」）：读出的与同一份不带这些键的明细相同，也与存下它的明细相同。会话记录里的设备描述
    与服务商计量对本工具不透明，里面的键是数据，不在此列。"""
    unknown = _full_detail_record()
    unknown["written_by_a_later_release"] = {"x": [1]}
    unknown["job"]["future_job_key"] = 1
    unknown["job"]["target"]["future_target_key"] = "y"
    unknown["job"]["device_request"]["future_request_key"] = None
    unknown["report_refs"][0]["future_ref_key"] = True
    unknown["sessions"][0]["future_session_key"] = {"n": 2}
    scenario = unknown["scenarios"][0]
    scenario["future_scenario_key"] = [1]
    scenario["report_refs"][0]["future_ref_key"] = 0
    scenario["steps"][0]["future_step_key"] = "z"
    scenario["steps"][0]["votes"]["future_vote_key"] = 9
    scenario["steps"][0]["report_refs"][0]["future_ref_key"] = "w"
    got = {}
    for name, record, result_id in (("plain", _full_detail_record(), _ID_A), ("with-unknown", unknown, _ID_B)):
        side.put_raw("run-d", result_id, json.dumps(record, ensure_ascii=False).encode("utf-8"))
        got[name] = outcome(side.store.load_job_result, "run-d", result_id)
    assert typed(got) == typed({"plain": _full_detail(), "with-unknown": _full_detail()})


def test_two_saves_of_one_job_under_two_ids_stay_apart(side):
    """同一个 job 的两份明细（两次执行各得一个结果）以两个标识各存一份：各自读回、互不覆盖，落点下是两份。"""
    first, second = _jr("a", Status.PASSED, session="s-1"), _jr("a", Status.FAILED, session="s-2")
    side.store.save_job_result("run-1", _ID_A, first)
    side.store.save_job_result("run-1", _ID_B, second)
    got = (side.store.load_job_result("run-1", _ID_A), side.store.load_job_result("run-1", _ID_B))
    # 期望里的两份明细经同一个构造函数：各自读回的那一份另按状态与会话与字面量比，两份分得开
    assert typed((got, [(g.status, g.session_id) for g in got])) == typed(
        ((first, second), [(Status.PASSED, "s-1"), (Status.FAILED, "s-2")]))
    assert side.names("run-1") == [f"{_ID_A}.json", f"{_ID_B}.json"]


def test_saving_again_under_the_same_id_overwrites(side):
    """同一个标识再存一次即覆盖（只发生在同一次保存的重试上）：读回的是后存的那一份，落点下仍只有一份。"""
    side.store.save_job_result("run-1", _ID_A, _jr("a", Status.ERROR, session="s-1"))
    later = _jr("a", Status.ERROR, session="s-2")
    side.store.save_job_result("run-1", _ID_A, later)
    got = side.store.load_job_result("run-1", _ID_A)
    # 期望经同一个构造函数：读回的是后存的那一份，会话另与字面量比
    assert typed((got, got.session_id)) == typed((later, "s-2"))
    assert side.names("run-1") == [f"{_ID_A}.json"]


def test_an_id_without_a_detail_reads_none(side):
    """这个标识下没有明细时读回 None：run 下根本没有明细，以及 run 下有别的标识的明细两种情形。"""
    assert side.store.load_job_result("nope", _ID_A) is None
    side.store.save_job_result("run-1", _ID_A, _jr("a"))
    assert side.store.load_job_result("run-1", _ID_B) is None


# ---------- 落点只由标识构成 ----------

@pytest.mark.parametrize("scope_id", ["features/x.feature:7", "a b", "登录场景", "登" * 210],
                         ids=["slash-colon", "space", "chinese", "long-chinese"])
def test_the_name_is_the_id_alone_whatever_the_scope_id(side, scope_id):
    """落点名只由标识构成、与 scope_id 无关：scope_id 含 /、:、空格、汉字，或是 210 个汉字（按 scope_id 编码文件名时会超过文件名长度
    上限）都照常存取，落点下只有 `<标识>.json` 一份。"""
    jr = _jr(scope_id, Status.FAILED, session="s")
    side.store.save_job_result("run-s", _ID_A, jr)
    assert side.names("run-s") == [f"{_ID_A}.json"]
    assert typed(side.store.load_job_result("run-s", _ID_A)) == typed(jr)


def test_an_id_that_is_not_a_plain_name_stays_one_segment(side):
    """标识按不透明标识符编码成一段：含 / 的值不在 jobs/ 下造出子目录或子前缀，按同一个值读得回。"""
    odd = "x/y z"
    side.store.save_job_result("run-o", odd, _jr("a"))
    assert side.names("run-o") == [quote(odd, safe="") + ".json"]
    assert typed(side.store.load_job_result("run-o", odd)) == typed(_jr("a"))


# ---------- 不提供列举 ----------

def _public(cls) -> set[str]:
    return {name for name, _ in inspect.getmembers(cls, inspect.isfunction) if not name.startswith("_")}


def test_the_port_and_both_adapters_offer_no_listing():
    """ResultStore 端口只有按标识存与按标识取两个方法；两个 adapter 都没有列举全部明细的读法。本机 adapter 另有探活，它属于本机 store
    的另一个接口（`ports.Preflight`），不在端口上（见下一个用例）。"""
    from gherkai_core.adapters.result_store.s3 import S3ResultStore

    assert _public(ResultStore) == {"save_job_result", "load_job_result"}
    assert _public(LocalResultStore) == _public(ResultStore) | {"preflight"}
    assert _public(S3ResultStore) == _public(ResultStore)


def test_preflight_is_a_local_interface_off_the_three_store_ports():
    """探活是本机 store 的一个小接口（`ports.Preflight`），不在三个 store 端口上（ADR 0030 决定七）：云端三个 adapter 实现端口上的全部
    方法、不实现探活（云端的资源检查是 submit 在建 run 之前另做的，不经 Store）；本机三个 adapter 与本机判定存储的退避重试实现它；
    落库服务要的三种 store 是端口加探活，不多出别的方法。"""
    from gherkai_core.adapters.report_store.local import LocalReportStore
    from gherkai_core.adapters.report_store.s3 import S3ReportStore
    from gherkai_core.adapters.result_store.retrying import RetryingResultStore
    from gherkai_core.adapters.result_store.s3 import S3ResultStore
    from gherkai_core.adapters.run_store.ddb import DynamoDBRunStore
    from gherkai_core.adapters.run_store.local import LocalRunStore
    from gherkai_core.ports import (Preflight, ReportStore, ReportStoreWithPreflight, ResultStoreWithPreflight, RunStore,
                                    RunStoreWithPreflight)

    assert _public(Preflight) == {"preflight"}
    for port, combined, local, cloud in ((RunStore, RunStoreWithPreflight, LocalRunStore, DynamoDBRunStore),
                                         (ResultStore, ResultStoreWithPreflight, LocalResultStore, S3ResultStore),
                                         (ReportStore, ReportStoreWithPreflight, LocalReportStore, S3ReportStore)):
        assert "preflight" not in _public(port)
        assert _public(port) <= _public(cloud) and "preflight" not in _public(cloud)
        assert _public(combined) == _public(port) | {"preflight"}
        assert _public(combined) <= _public(local)
    assert _public(ResultStoreWithPreflight) == _public(RetryingResultStore)


def test_s3_store_saves_and_reads_without_listing(aws, monkeypatch):
    """S3 adapter 存一份、按标识取回、取一个不存在的标识，发出的请求整份比对：只有一次 PutObject 与两次 GetObject，没有列举请求（读
    明细不需要 `s3:ListBucket`）。"""
    from gherkai_core.adapters.result_store.s3 import S3ResultStore

    store = S3ResultStore(aws["s3"], aws["bucket"])
    requests = aws_requests(monkeypatch)
    store.save_job_result("run-1", _ID_A, _jr("a"))
    got = (store.load_job_result("run-1", _ID_A), store.load_job_result("run-1", _ID_B))
    body = ('{"job": {"scope_id": "a", "scope_name": "a", "engine": "midscene", "scenarios": [{"id": "a", "name": "a", "steps": '
            '[{"index": 0, "keyword": "Given", "text": "\\"https://x\\""}, {"index": 1, "keyword": "When", "text": "搜索 OpenAI"}]}], '
            '"assertion_votes": 3, "timeout_s": 300.0, "target": {"device": "desktop", "ui_kind": "web"}, "device_request": null}, '
            '"status": "passed", "duration_ms": null, "total_tokens": null, "total_time_worked_s": null, "session_id": null, '
            '"error_type": null, "message": null, "report_refs": [], "scenarios": []}')
    assert typed((got, list(requests))) == typed(((_jr("a"), None), [
        AwsRequest("s3", "PutObject", {"Bucket": "gherkai-artifacts", "Key": f"run-1/jobs/{_ID_A}.json", "Body": body.encode("utf-8")}),
        AwsRequest("s3", "GetObject", {"Bucket": "gherkai-artifacts", "Key": f"run-1/jobs/{_ID_A}.json"}),
        AwsRequest("s3", "GetObject", {"Bucket": "gherkai-artifacts", "Key": f"run-1/jobs/{_ID_B}.json"})]))


# ---------- S3 一侧 ----------

def test_prefix_isolates_runs(aws):
    """带键前缀时，不同 run 同一个标识的明细各在各的前缀下，互不串。"""
    from gherkai_core.adapters.result_store.s3 import S3ResultStore

    store = S3ResultStore(aws["s3"], aws["bucket"], prefix="tenantX/")
    passed, failed = _jr("s", Status.PASSED), _jr("s", Status.FAILED)
    store.save_job_result("rA", _ID_A, passed)
    store.save_job_result("rB", _ID_A, failed)
    got = (store.load_job_result("rA", _ID_A), store.load_job_result("rB", _ID_A))
    # 期望里的两份明细经同一个构造函数：两个 run 各读回自己的那一份，状态另与字面量比
    assert typed((got, [g.status for g in got])) == typed(((passed, failed), [Status.PASSED, Status.FAILED]))
    listed = aws["s3"].list_objects_v2(Bucket=aws["bucket"], Prefix="tenantX/")
    assert sorted(o["Key"] for o in listed["Contents"]) == [f"tenantX/rA/jobs/{_ID_A}.json", f"tenantX/rB/jobs/{_ID_A}.json"]


def test_s3_load_lets_errors_other_than_no_such_key_through(aws):
    """只有 NoSuchKey 读作 None；别的读取失败照常抛出。没有 `s3:ListBucket` 权限时 S3 对不存在的键回 AccessDenied，那时同样抛出，
    不读作 None。"""
    from botocore.exceptions import ClientError

    from gherkai_core.adapters.result_store.s3 import S3ResultStore

    class _Denying:
        """包住 boto3 的 s3 client：取对象一律回 AccessDenied，别的方法交给原来的 client。"""

        def __init__(self, inner) -> None:
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def get_object(self, **kwargs):
            raise ClientError({"Error": {"Code": "AccessDenied", "Message": "Access Denied"}}, "GetObject")

    store = S3ResultStore(_Denying(aws["s3"]), aws["bucket"])
    assert outcome(store.load_job_result, "run-1", _ID_A) == Raised(
        ClientError, "An error occurred (AccessDenied) when calling the GetObject operation: Access Denied")
