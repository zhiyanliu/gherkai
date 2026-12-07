"""云端后端上的两个处置入口在命令行一侧的测试：`settle-runs --backend cloud` 与等待中的 `status --wait --backend cloud`（ADR 0054
决策六到八，退出码见 ADR 0031 决定五）。判定与动作在 runtime 的 settle 模块，归类与各种读写失败在 runtime/tests；这里核的是两个入口
怎样调用它（云端第一次处置只判定、报告前缀比对的时机与次数）、输出、各句说明与退出码。

证据边界：runs 表、产物桶与参数存储是 moto 的内存实现（先盖假凭证、再 mock，绝不连真 AWS），建 run 走生产的 `DynamoDBRunStore.create_run`，
处置、列举、索引就绪检查与报告都经生产代码读写它们；参数存储里写着本方的三个数据版本，开头比云端后端接口版本经生产的读函数读它。替身
只有两处：两个推进 Lambda 的 GetFunction（`_FakeLambda`：返回配置好的环境变量，或抛指定的错误，并记下调用；用到 GetFunction 之外的
任何操作即令用例失败，这个失败吞不掉，所以处置方调用 kicker 不会被照不出），以及墙钟（`compose.now`）。真实 AWS 上受限角色得到的
错误码、读量与时延不在这里，列在部署之后要核的项里。
"""
from __future__ import annotations

import json
import signal
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

import gherkai_cli.__main__ as m
from gherkai_core.model import Job, JobState, RunMeta, RunState, Scenario, Status, Step
from gherkai_core.persist import initial_run_state
from gherkai_core.run_status import RUN_ENDINGS
from gherkai_core.serialize import instant_to_iso
from gherkai_core.wire import WORKER_PROTOCOL_VERSION
from gherkai_runtime import compose, data_versions, names, settle

from _exits import aws_requests, AwsRequest, cli_exit, Exit, installed_as, parse_output, Table, Tree, typed
from _exits import json_doc
from test_main import _DETAIL_TAMPERS, NON_STANDARD_DETAIL, _failed_detail
from test_settle_runs import _NON_STANDARD_DETAIL_SAID, OTHER_FORMAT_REASONS

NOW = datetime(2030, 1, 1, 12, 0, tzinfo=timezone.utc)
PAST = NOW - timedelta(seconds=301)      # 已过期限加 300 秒
FUTURE = NOW + timedelta(days=1)
TABLE, BUCKET, PREFIX = "gherkai-runs", "gherkai-artifacts", "gherkai-"
KICKER, RECONCILER = "gherkai-kicker", "gherkai-reconciler"
CLOUD = ["--backend", "cloud", "--region", "us-east-1"]
_JOBS_SEGMENT = "0" * 32  # 本文件的用例建 run 时 jobs 对象键里的随机段


@pytest.fixture(autouse=True)
def _fixed_jobs_segment(monkeypatch):
    """本文件的用例建 run 时，jobs 对象键里的随机段固定为 `_JOBS_SEGMENT`，键因此是 `_jobs_key` 给出的那一个。只对本文件生效：导入
    `cloud` 夹具的别的测试文件照旧取真实的随机段。"""
    from gherkai_core.adapters.run_store import jobs_object

    monkeypatch.setattr(jobs_object, "_new_segment", lambda: _JOBS_SEGMENT)


def _jobs_key(run_id: str) -> str:
    """本文件的用例建的 run 的 jobs 对象在产物桶里的键：定义前缀下这个 run 的目录里，以固定的随机段命名。"""
    return f"definitions/{run_id}/{_JOBS_SEGMENT}.json"


class _FakeLambda:
    """两个推进 Lambda 的 GetFunction 替身：`env` 是各函数的环境变量（不在其中的函数不存在）；`error` 给出时每次调用都抛它。取
    GetFunction 之外的任何操作（如 invoke）即 `pytest.fail`：它的异常不是 Exception 的子类，被调用方的 `except Exception` 吞不掉。"""

    def __init__(self, env=None, error=None) -> None:
        self.env = {KICKER: {}, RECONCILER: {}} if env is None else env
        self.error = error
        self.calls: list[str] = []

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        pytest.fail(f"处置方只读推进 Lambda 的配置，不应用到 Lambda 的 {name}")

    def get_function(self, FunctionName):
        from botocore.exceptions import ClientError

        self.calls.append(FunctionName)
        if self.error is not None:
            raise self.error
        if FunctionName not in self.env:
            raise ClientError({"Error": {"Code": "ResourceNotFoundException", "Message": "Function not found"}}, "GetFunction")
        return {"Configuration": {"FunctionName": FunctionName, "Environment": {"Variables": dict(self.env[FunctionName])}}}


def _job(sid: str) -> Job:
    return Job(scope_id=sid, scope_name=sid, engine="midscene", timeout_s=300.0,
               scenarios=(Scenario(id=f"{sid}:1", name="sc", steps=(Step(0, "Given", "x"),)),))


@pytest.fixture
def cloud(monkeypatch):
    """moto 上的 runs 表（带状态分组索引）、产物桶与写着本方三个数据版本的参数、两个推进 Lambda 的替身与可调的墙钟。"""
    import boto3
    from moto import mock_aws

    from gherkai_core.adapters.run_store.ddb import DynamoDBRunStore
    from gherkai_core.adapters.run_store.jobs_object import S3JobsObjects

    for k, v in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing", "AWS_SESSION_TOKEN": "testing",
                 "AWS_DEFAULT_REGION": "us-east-1"}.items():
        monkeypatch.setenv(k, v)
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name="us-east-1")
        table = ddb.create_table(
            TableName=TABLE,
            KeySchema=[{"AttributeName": "run_id", "KeyType": "HASH"}, {"AttributeName": "item_type", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": "run_id", "AttributeType": "S"},
                                  {"AttributeName": "item_type", "AttributeType": "S"},
                                  {"AttributeName": "status_group", "AttributeType": "S"}],
            GlobalSecondaryIndexes=[{"IndexName": names.RUNS_STATUS_GROUP_GSI,
                                     "KeySchema": [{"AttributeName": "status_group", "KeyType": "HASH"},
                                                   {"AttributeName": "run_id", "KeyType": "RANGE"}],
                                     "Projection": {"ProjectionType": "KEYS_ONLY"}}],
            BillingMode="PAY_PER_REQUEST")
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket=BUCKET)
        boto3.client("ssm", region_name="us-east-1").put_parameter(
            Name=names.ssm_path(PREFIX, names.DATA_VERSIONS_KEY), Value=json.dumps(data_versions.local_data_versions()),
            Type="String")
        writer = DynamoDBRunStore(table, jobs_objects=S3JobsObjects(s3, BUCKET, names.DEFINITIONS_PREFIX))
        clock = {"now": NOW}
        lam = _FakeLambda()
        monkeypatch.setattr(compose, "_make_lambda_client", lambda *, region, profile: lam)
        monkeypatch.setattr(compose, "now", lambda: clock["now"])

        class Cloud:
            pass

        c = Cloud()
        c.table, c.s3, c.writer, c.clock, c.lam = table, s3, writer, clock, lam

        def run(run_id: str, deadline: datetime = PAST, *, claim=("a",)) -> None:
            meta = RunMeta(run_id=run_id, created_at="t0", jobs=(_job("a"), _job("b")), deadline_at=instant_to_iso(deadline),
                           worker_protocol_version=WORKER_PROTOCOL_VERSION)
            writer.create_run(meta, initial_run_state(meta, started_at="t0"))
            for sid in claim:
                assert writer.try_claim_job(run_id, sid, claimed_at=instant_to_iso(NOW)) is True

        def item(run_id: str, kind: str = "STATE"):
            return table.get_item(Key={"run_id": run_id, "item_type": kind}, ConsistentRead=True).get("Item")

        def jobs_key(run_id: str) -> str:
            return item(run_id, "META")["jobs_ref"].split("/", 3)[3]

        def reports(run_id: str) -> list[str]:
            listed = s3.list_objects_v2(Bucket=BUCKET, Prefix=f"reports/{run_id}/")
            return [o["Key"] for o in listed.get("Contents", [])]

        c.run, c.item, c.jobs_key, c.reports = run, item, jobs_key, reports
        yield c


def _main(*argv) -> Exit:
    """从命令行的 main 执行一次 `gherkai <argv>`，取回退出码、整个标准输出与整个标准错误（`cli_exit`：含真实进程里写到标准错误的
    WARNING 日志行）。"""
    return cli_exit(list(argv))


def _spy_settles(monkeypatch) -> list:
    """记下每次处置的 (run_id, dry_run)，真实的 `settle.settle_run` 照常执行。"""
    real = settle.settle_run
    calls: list = []

    def settle_run(target, run_id, *, clock, dry_run):
        calls.append((run_id, dry_run))
        return real(target, run_id, clock=clock, dry_run=dry_run)

    monkeypatch.setattr(settle, "settle_run", settle_run)
    return calls


def _no_sleep(monkeypatch, on_poll=None) -> list:
    """等待间隔里的 sleep 不真等，并记下每次处置（`_spy_settles`）。返回按先后记下的事件：每次处置记 (run_id, dry_run)，每次 sleep 记它
    的时长；相邻两次处置之间的那几段即一个轮询间隔。sleep 的时长合计凑满第 n 个云端轮询间隔时执行 on_poll(n)。"""
    events = _spy_settles(monkeypatch)
    slept = [0.0]
    polls = [0]

    def sleep(s):
        events.append(s)
        slept[0] += s
        if round(slept[0], 6) >= m._CLOUD_WAIT_POLL_S * (polls[0] + 1):
            polls[0] += 1
            if on_poll is not None:
                on_poll(polls[0])

    monkeypatch.setattr(time, "sleep", sleep)
    return events


# 云端的一个轮询间隔（3 秒）在等待中分成的各段：15 段、每段 0.2 秒
_CLOUD_INTERVAL = [0.2] * 15


# ---- settle-runs --backend cloud ----

R1, R2, R3, R4, R5 = (f"20300101T00000{i}Z-aaaaaa" for i in range(1, 6))


def _where(report_dir: str = "reports") -> str:
    """云端 status 显示 R5 时标准错误里报告与记录的位置（三行），报告前缀取 report_dir。"""
    return (f"报告: s3://{BUCKET}/{report_dir}/{R5}/index.html\n"
            f"运行元信息: ddb://{TABLE}/{R5}#META、ddb://{TABLE}/{R5}#STATE\n"
            f"判定明细: s3://{BUCKET}/{report_dir}/{R5}/jobs/\n")


def _shown_past_deadline(ended_at: str) -> list:
    """云端 status 人读形态对按期限结束的 R5（a 记 aborted、b 记 skipped，结束时刻 ended_at）的整个标准输出，经 parse_output 读出。"""
    return [f"run {R5}: aborted", "message=已超过允许运行的时间（已记为已结束）",
            Table(["scope_id", "状态", "session"], [["a", "aborted", "-"], ["b", "skipped", "-"]]), f"ended_at={ended_at}"]


def _past_deadline_state(run_id: str) -> RunState:
    """在 NOW 按期限结束的 run 读回的整份运行态：a 执行中（在 NOW 认领）记 aborted、b 没有启动记 skipped，两者带按期限结束的说明。"""
    ended = "2030-01-01T12:00:00+00:00"
    return RunState(
        run_id=run_id, status=Status.ABORTED, started_at="t0", ended_at=ended, high_water_mark=None,
        message="已超过允许运行的时间（已记为已结束）", claim_count=1,
        jobs={"a": JobState(scope_id="a", status=Status.ABORTED, session_id=None, claimed_at=ended, result_id=None,
                            message="这个 run 已超过允许运行的时间，job 没有结果（已记为已结束）"),
              "b": JobState(scope_id="b", status=Status.SKIPPED, session_id=None, claimed_at=None, result_id=None,
                            message="这个 run 已超过允许运行的时间，job 没有启动（已记为已结束）")})


def test_cloud_settle_runs_settles_past_the_overdue_time_and_skips_the_rest(cloud, monkeypatch):
    """一个云端后端里：已过期限加 300 秒的（处置，执行中的 job 记 aborted、没有启动的记 skipped，报告写在报告前缀下）、期限之内的
    （within_deadline）、运行态读不出的（unreadable，说明请部署方核对这条记录）、提交记录读不出的（undetermined）与已结束的（不列出）。
    --json 的落点在 list-runs 的四键之外带 `s3://` 形态的 report_dir、没有 staging_dirs；报告前缀只比对一次（两个推进 Lambda 各一次
    GetFunction），比对之前的处置只判定、不写；退出码 0。"""
    cloud.run(R5, PAST)
    cloud.run(R4, FUTURE)
    cloud.run(R3, PAST)
    cloud.table.update_item(Key={"run_id": R3, "item_type": "STATE"}, UpdateExpression="SET #j = :v",
                            ExpressionAttributeNames={"#j": "jobs"}, ExpressionAttributeValues={":v": "坏了"})
    cloud.run(R2, PAST)
    cloud.table.update_item(Key={"run_id": R2, "item_type": "META"}, UpdateExpression="SET meta_json = :v",
                            ExpressionAttributeValues={":v": "{"})
    cloud.run(R1, PAST, claim=())
    assert cloud.writer.end_run(R1, RUN_ENDINGS["interrupt"], ended_at="t") is True
    skipped_before = {rid: cloud.item(rid) for rid in (R4, R3, R2)}
    settles = _spy_settles(monkeypatch)

    got = _main("settle-runs", *CLOUD, "--json")
    assert (got.code, json_doc(got.out), got.err) == (0, {
        "backend": "cloud", "prefix": PREFIX, "region": "us-east-1", "ddb_table": TABLE,
        "report_dir": f"s3://{BUCKET}/reports/", "dry_run": False, "runs": [
            {"run_id": R5, "outcome": "settled", "reason": "past_deadline", "report_written": True},
            {"run_id": R4, "outcome": "skipped", "reason": "within_deadline"},
            {"run_id": R3, "outcome": "skipped", "reason": "unreadable"},
            {"run_id": R2, "outcome": "skipped", "reason": "undetermined"}]}, "")
    assert settles == [(R5, True), (R5, False), (R4, False), (R3, False), (R2, False)]
    assert cloud.lam.calls == [KICKER, RECONCILER]
    assert (typed(cloud.writer.load_run_state(R5)), cloud.reports(R5)) == (
        typed(_past_deadline_state(R5)), [f"reports/{R5}/index.html", f"reports/{R5}/manifest.json"])
    assert typed({rid: cloud.item(rid) for rid in skipped_before}) == typed(skipped_before)


@pytest.mark.parametrize("case", list(_NON_STANDARD_DETAIL_SAID))
def test_cloud_settle_runs_says_which_kind_when_a_named_detail_cannot_be_read(case, cloud):
    """已过期限加 300 秒的 run，job a 已结束、点名的那一份判定明细在产物桶里读不成（不是 UTF-8 编码的文本，或按标准 JSON 读不成）：
    处置照样写成，报告没有生成，说明与本机同一句、照实写是哪一种（ADR 0037 决策 7「读的一方」的「标准 JSON」条）。明细经生产的
    `S3ResultStore` 从 moto 的桶里读。--json 的标准错误恰是那一句，结果里 report_written 为 false。"""
    from gherkai_core.adapters.result_store.s3 import S3ResultStore
    from gherkai_core.run_status import CommitOutcome

    cloud.run(R5, PAST, claim=("a", "b"))
    result_id = "a0123456789abcde"
    S3ResultStore(cloud.s3, BUCKET, "reports/").save_job_result(R5, result_id, _failed_detail(_job("a")))
    assert cloud.writer.commit_job_states(R5, [JobState("a", Status.FAILED, result_id=result_id)],
                                          ended_at="t9") == CommitOutcome.OPEN
    key = f"reports/{R5}/jobs/{result_id}.json"
    text = cloud.s3.get_object(Bucket=BUCKET, Key=key)["Body"].read().decode("utf-8").rstrip()
    write, said = _NON_STANDARD_DETAIL_SAID[case]
    cloud.s3.put_object(Bucket=BUCKET, Key=key, Body=write(text))
    got = _main("settle-runs", R5, *CLOUD, "--json")
    runs = [{"run_id": R5, "outcome": "settled", "reason": "past_deadline", "report_written": False}]
    assert (got.code, json_doc(got.out), got.err) == (
        0, _cloud_settle_document(runs), f"本命令已把 run {R5} 记为已结束，报告没有生成：这个 run 的记录读不出：{said}。\n")


def test_cloud_settle_runs_human_output_says_what_to_do_with_an_unreadable_record(cloud):
    """人读输出：运行态读不出的 run 的原因说处置命令不改动它、请部署方核对运行状态表里的这条记录，不说手工移走 run 目录，也不建议删去。"""
    cloud.run(R3, FUTURE)
    cloud.table.update_item(Key={"run_id": R3, "item_type": "STATE"}, UpdateExpression="SET #j = :v",
                            ExpressionAttributeNames={"#j": "jobs"}, ExpressionAttributeValues={":v": "坏了"})
    got = _main("settle-runs", *CLOUD)
    assert (got.code, parse_output(got.out), got.err) == (0, [Table(["run_id", "处置", "原因"], [[
        R3, "跳过", "运行状态记录读不出（job 清单缺失或形态不对）：settle-runs 与 status --wait 不改动这条记录，请部署方核对运行状态表里这个 run 的记录"]])],
        "")
    assert cloud.lam.calls == []  # 没有要处置的 run：不比对报告前缀


def test_cloud_settle_runs_dry_run_compares_the_report_prefix_and_writes_nothing(cloud, monkeypatch):
    """--dry-run 同样比对报告前缀（真处置时会失败的配置在预览时就报出）；不写任何记录、不生成报告，处置只判定一次。"""
    cloud.run(R5, PAST)
    before = cloud.item(R5)
    settles = _spy_settles(monkeypatch)
    got = _main("settle-runs", *CLOUD, "--dry-run", "--json")
    runs = [{"run_id": R5, "outcome": "would_settle", "reason": "past_deadline"}]
    assert (got.code, json_doc(got.out), got.err) == (0, _cloud_settle_document(runs, dry_run=True), "")
    assert settles == [(R5, True)] and cloud.lam.calls == [KICKER, RECONCILER]
    assert cloud.item(R5) == before and cloud.reports(R5) == []


# --report-dir mine 与推进 Lambda 的 REPORT_DIR（缺省的 reports）不一致时整个标准错误：与 submit 同一句
_PREFIX_MISMATCH = ("--report-dir 与云端后端所用的报告前缀不一致：--report-dir 是 'mine'，后端 gherkai-kicker 的 REPORT_DIR 是 'reports'。"
                    "云端的判定明细与报告都放在后端的 REPORT_DIR 之下，用这个 --report-dir 找不到它们。请改用 --report-dir='reports' "
                    "后重新执行。\n")


@pytest.mark.parametrize("machine", [False, True], ids=["text", "json"])
def test_cloud_settle_runs_stops_at_a_report_prefix_mismatch_after_printing_what_it_skipped(machine, cloud):
    """--report-dir 与推进 Lambda 的 REPORT_DIR 不一致：在第一个要处置的 run 处比对，不处置它，先输出此前判为跳过的各项，再以 submit 的同一句
    说明、退出码 2 结束；修法只有改 --report-dir。人读与 --json 都先输出。"""
    cloud.run(R5, FUTURE)
    cloud.run(R4, PAST)
    cloud.run(R3, PAST)
    before = {rid: cloud.item(rid) for rid in (R5, R4, R3)}
    got = _main("settle-runs", *CLOUD, "--report-dir", "mine", *(["--json"] if machine else []))
    if machine:
        assert (got.code, json_doc(got.out), got.err) == (2, {
            **_cloud_settle_document([{"run_id": R5, "outcome": "skipped", "reason": "within_deadline"}]),
            "report_dir": f"s3://{BUCKET}/mine/"}, _PREFIX_MISMATCH)
    else:
        assert (got.code, parse_output(got.out), got.err) == (
            2, [Table(["run_id", "处置", "原因"], [[R5, "跳过", "还没有到可以记为已结束的时刻（允许运行的时间之后再过 5 分钟）"]])],
            _PREFIX_MISMATCH)
    assert cloud.lam.calls == [KICKER]
    assert {rid: cloud.item(rid) for rid in before} == before


def test_cloud_settle_runs_with_a_missing_advancer_says_it_is_missing_and_settles_nothing(cloud):
    """比对时推进 Lambda 不存在：说明缺的是哪个函数、名字由前缀拼出，以退出码 2 结束、不处置（记录不变）。"""
    cloud.lam.env = {KICKER: {}}
    cloud.run(R5, PAST)
    before = _records(cloud, R5)
    assert _main("settle-runs", R5, *CLOUD) == Exit(
        2, "", "--backend cloud 的后端缺少一项资源：用 --prefix='gherkai-' 拼出的 Lambda 函数 gherkai-reconciler（云端后台运行依赖它）"
               "不存在。\n")
    assert typed(_records(cloud, R5)) == typed(before)


def test_cloud_settle_runs_with_an_unreadable_advancer_is_not_told_the_function_is_missing(cloud):
    """读推进 Lambda 的配置得到拒绝访问：带上原错误、说读不到它，不说成不存在；以 2 结束、不处置。"""
    from botocore.exceptions import ClientError

    cloud.lam.error = ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no GetFunction"}}, "GetFunction")
    cloud.run(R5, PAST)
    before = _records(cloud, R5)
    got = _main("settle-runs", R5, *CLOUD, "--json")
    assert (got.code, json_doc(got.out), got.err) == (2, _cloud_settle_document([]), (
        "--backend cloud 读不到 Lambda 函数 gherkai-kicker（用 --prefix='gherkai-' 拼出，云端后台运行依赖它）：An error occurred "
        "(AccessDeniedException) when calling the GetFunction operation: no GetFunction。请检查凭证、权限与 region 后重新执行。\n"))
    assert typed(_records(cloud, R5)) == typed(before)


def test_cloud_settle_runs_given_a_run_that_does_not_exist_names_the_prefix_and_region(cloud):
    assert _main("settle-runs", R5, *CLOUD, "--json") == Exit(
        2, "", f"未找到 run：{R5}（--prefix、--region 与所用的 profile 是否与提交这个 run 的 submit 一致？）\n")


def test_cloud_settle_runs_with_nothing_listed_says_so_without_claiming_there_is_none(cloud):
    """不给 run 标识、列出的 run 为零：与本机同一句，只陈述没有列出；不比对报告前缀。"""
    rc, out, err = _main("settle-runs", *CLOUD)
    assert (rc, out, err) == (0, "没有列出未结束的 run。\n", "")
    assert cloud.lam.calls == []


def test_cloud_settle_runs_checks_the_index_before_listing(cloud, monkeypatch):
    """不给 run 标识时列举之前核对索引：索引缺失以那一句、2 结束；DescribeTable 得到拒绝访问时说读不到运行状态表、带原错误、不说成
    不存在；给了 run 标识时不核对索引。都不输出 JSON。"""
    from botocore.exceptions import ClientError

    cloud.run(R5, FUTURE)

    missing = compose.RunListIndexUnavailable(status=None, table=TABLE, index="status_group-run_id-index")

    def not_ready(table):
        raise missing

    monkeypatch.setattr(compose, "check_run_list_index", not_ready)
    rc, out, err = _main("settle-runs", *CLOUD, "--json")
    # 请部署方执行的部署命令带部署 provider 名与这条命令解析出的前缀与 region（这里没有解析出 profile）
    assert (rc, out, err) == (2, "", (f"云端后端还没有 run 清单索引，不能列出 run。请部署方重新执行 gherkai deploy --provider aws "
                                      f"--prefix {PREFIX} --region us-east-1 …。（表 {TABLE}，索引 status_group-run_id-index）\n"))

    def denied(t):
        raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no DescribeTable"}}, "DescribeTable")

    monkeypatch.setattr(compose, "check_run_list_index", denied)
    assert _main("settle-runs", *CLOUD, "--json") == Exit(2, "", (
        "--backend cloud 读不到运行状态表 gherkai-runs（用 --prefix='gherkai-' 拼出）：An error occurred (AccessDeniedException) "
        "when calling the DescribeTable operation: no DescribeTable。请检查凭证、权限与 region 后重新执行。\n"))
    got = _main("settle-runs", R5, *CLOUD, "--json")
    runs = [{"run_id": R5, "outcome": "skipped", "reason": "within_deadline"}]
    assert (got.code, json_doc(got.out), got.err) == (0, _cloud_settle_document(runs), "")


def test_cloud_settle_runs_stops_when_the_jobs_object_cannot_be_fetched(cloud):
    """取 jobs 对象失败（这里是被删去）：读写记录失败，就此停止，先输出已处理的部分，再按凭证与权限说明并补半句（提交记录可能已不完整），
    退出码 2；出错的那个与其余的没有改动。"""
    cloud.run(R5, FUTURE)
    cloud.run(R4, PAST)
    cloud.run(R3, PAST)
    cloud.s3.delete_object(Bucket=BUCKET, Key=_jobs_key(R4))
    before = {rid: cloud.item(rid) for rid in (R4, R3)}
    got = _main("settle-runs", *CLOUD, "--json")
    runs = [{"run_id": R5, "outcome": "skipped", "reason": "within_deadline"}]
    assert (got.code, json_doc(got.out), got.err) == (2, _cloud_settle_document(runs), (
        f"读写 run {R4} 的记录失败：取不到这个 run 的提交记录里的 job 列表（s3://{BUCKET}/{_jobs_key(R4)}）。上面列出的已处理完，"
        "出错的那个与其余的没有改动；请检查凭证、权限与 region 后重新执行；权限无误时，可能是这个 run 的提交记录已不完整。\n"))
    assert {rid: cloud.item(rid) for rid in before} == before


_OTHER_WRITER = "9.9.0"  # 别的格式写出的 run 头里的写出版本


def _written_in_another_format(cloud, run_id: str, version) -> None:
    """把这个 run 的提交记录头改成别的格式写出的形态：META 顶层与 meta_json 里的记录格式版本都改成 version（None 即两处都删去，读作 0），
    写出版本都改成 `_OTHER_WRITER`。"""
    item = cloud.item(run_id, "META")
    meta = json.loads(item["meta_json"])
    for d in (item, meta):
        if version is None:
            d.pop("schema_version")
        else:
            d["schema_version"] = version
        d["cli_version"] = _OTHER_WRITER
    item["meta_json"] = json.dumps(meta, ensure_ascii=False)
    cloud.table.put_item(Item=item)


def _without_either_version(cloud, run_id: str) -> None:
    """把这个 run 的提交记录头改成既没有记录格式版本也没有写出版本：META 顶层与 meta_json 里两项都删去（记录格式版本读作 0）。"""
    item = cloud.item(run_id, "META")
    meta = json.loads(item["meta_json"])
    for d in (item, meta):
        del d["schema_version"], d["cli_version"]
    item["meta_json"] = json.dumps(meta, ensure_ascii=False)
    cloud.table.put_item(Item=item)


def _records(cloud, run_id: str) -> dict:
    """这个 run 在 runs 表里的两个条目。"""
    return {kind: cloud.item(run_id, kind) for kind in ("META", "STATE")}


@pytest.mark.parametrize("dry_run", [False, True], ids=["settle", "dry-run"])
def test_cloud_settle_runs_given_a_run_written_in_another_format_skips_it(dry_run, cloud):
    """前缀 gherkai-、区域 us-east-1 的云端后端里，给出一个记录格式版本为 3、写出版本为 9.9.0、已过期限加 300 秒的未结束 run（按本格式
    读本该被处置；ADR 0037 决策 7「各入口比什么」表 settle-runs 一行）：settle-runs <run> --json 以退出码 0 结束、标准错误为空，标准输出
    整份是这个后端的落点与一项 skipped、other_version，这一项不另加键（同一决策「--json 下」一段）；带 --dry-run 时只有 dry_run 为真。
    文档与条目都按值连同类型比。不处置：META 与 STATE 条目不变，报告前缀下这个 run 没有对象。期望值照 ADR 手写。"""
    cloud.run(R5, PAST)
    _written_in_another_format(cloud, R5, 3)
    before = _records(cloud, R5)
    got = cli_exit(["settle-runs", R5, *CLOUD, "--json", *(["--dry-run"] if dry_run else [])])
    assert (got.code, json_doc(got.out), got.err, typed(_records(cloud, R5)), cloud.reports(R5)) == (0, {
        "backend": "cloud", "prefix": "gherkai-", "region": "us-east-1", "ddb_table": "gherkai-runs",
        "report_dir": "s3://gherkai-artifacts/reports/", "dry_run": dry_run,
        "runs": [{"run_id": R5, "outcome": "skipped", "reason": "other_version"}]}, "", typed(before), [])


@pytest.mark.parametrize("dry_run", [False, True], ids=["settle", "dry-run"])
@pytest.mark.parametrize("given", [True, False], ids=["given-run-id", "listing"])
@pytest.mark.parametrize("header", list(OTHER_FORMAT_REASONS))
def test_cloud_settle_runs_table_states_both_numbers_for_a_run_written_in_another_format(header, given, dry_run, cloud):
    """云端后端里只有一个已过期限加 300 秒（按本格式读本该被处置）的未结束 run，它的提交记录头（META 顶层与 meta_json 里）的记录格式
    版本为 3 或 1、写出版本为 9.9.0，或两项都没有（号读作 0、写出版本未知）：给出它的标识与不给、带与不带 --dry-run，settle-runs（人读）
    都以退出码 0 结束、标准错误为空，标准输出恰是一张表，表头 run_id、处置、原因，一行是这个 run、跳过与 `OTHER_FORMAT_REASONS` 里的那一句
    （与本机同一句）。META 与 STATE 条目不变（按值连同类型比），报告前缀下这个 run 没有对象。期望值照 ADR 手写。"""
    cloud.run(R5, PAST)
    if header == "neither-key":
        _without_either_version(cloud, R5)
    else:
        _written_in_another_format(cloud, R5, int(header[-1]))
    before = _records(cloud, R5)
    got = cli_exit(["settle-runs", *([R5] if given else []), *CLOUD, *(["--dry-run"] if dry_run else [])])
    assert (got.code, parse_output(got.out), got.err) == (
        0, [Table(["run_id", "处置", "原因"], [[R5, "跳过", OTHER_FORMAT_REASONS[header]]])], "")
    assert (typed(_records(cloud, R5)), cloud.reports(R5)) == (typed(before), [])


@pytest.mark.parametrize("form", ["json", "text"])
@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "settle"])
@pytest.mark.parametrize("order", ["other-listed-last", "other-listed-first"])
def test_cloud_settle_runs_settles_a_same_format_run_beside_one_written_in_another_format(order, dry_run, form, cloud):
    """云端后端里两个已过期限加 300 秒的未结束 run：A 由本格式写出，B 的提交记录头的记录格式版本为 3、写出版本为 9.9.0；列举按 run_id
    降序，两种次序都核。B 在 A 之后时，A 先被判为要处置、报告前缀比对通过，之后各项按实际处置（不带 --dry-run 时）执行，B 正是走到这一步
    的那个别的格式写出的 run。不给 run 标识：退出码 0、标准错误为空。--json 的标准输出整份是这个后端的落点与两项：A 给 would_settle
    （--dry-run）或 settled 并带 report_written 为真，reason 都是 past_deadline，B 给 skipped、other_version；人读的标准输出恰是一张表，
    按列举次序 A 一行是处置与「已超过允许运行的时间」，B 一行是跳过与陈述两边的号的那一句。文档与条目都按值连同类型比。B 的 META 与
    STATE 条目不变，报告前缀下 B 没有对象。期望值照 ADR 手写。"""
    high, low = R5, R4
    a, b = (high, low) if order == "other-listed-last" else (low, high)
    cloud.run(a, PAST)
    cloud.run(b, PAST)
    _written_in_another_format(cloud, b, 3)
    before = _records(cloud, b)
    got = cli_exit(["settle-runs", *CLOUD, *(["--json"] if form == "json" else []), *(["--dry-run"] if dry_run else [])])
    if form == "json":
        items = {a: {"run_id": a, "outcome": "would_settle", "reason": "past_deadline"} if dry_run else
                    {"run_id": a, "outcome": "settled", "reason": "past_deadline", "report_written": True},
                 b: {"run_id": b, "outcome": "skipped", "reason": "other_version"}}
        assert (got.code, json_doc(got.out), got.err) == (0, {
            "backend": "cloud", "prefix": "gherkai-", "region": "us-east-1", "ddb_table": "gherkai-runs",
            "report_dir": "s3://gherkai-artifacts/reports/", "dry_run": dry_run, "runs": [items[high], items[low]]}, "")
    else:
        rows = {a: [a, "会记为已结束（--dry-run，没有改动）" if dry_run else "已记为已结束", "已超过允许运行的时间"],
                b: [b, "跳过", OTHER_FORMAT_REASONS["format-3"]]}
        assert (got.code, parse_output(got.out), got.err) == (0, [Table(["run_id", "处置", "原因"], [rows[high], rows[low]])], "")
    assert (typed(_records(cloud, b)), cloud.reports(b)) == (typed(before), [])


def _one_line(err: str) -> str:
    [line] = err.splitlines()
    assert "Traceback" not in err
    return line


def _entry(entry: str, *argv) -> list[str]:
    """两个处置入口对给出的 run 的命令行：settle-runs 与等待中的 status --wait。"""
    return ["settle-runs", R5, *CLOUD, *argv] if entry == "settle-runs" else ["status", R5, *CLOUD, "--wait", *argv]


_UNCERTAIN = "不确定本命令有没有把它记为已结束，重新执行同一条命令即可看到"


def _end_write_error(kind: str):
    from botocore.exceptions import ClientError, NoCredentialsError, ReadTimeoutError

    return {"read-timeout": lambda: ReadTimeoutError(endpoint_url="https://dynamodb.us-east-1.amazonaws.com"),
            "throttled": lambda: ClientError({"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "slow"}},
                                             "UpdateItem"),
            "denied": lambda: ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "UpdateItem"),
            "no-credentials": lambda: NoCredentialsError()}[kind]()


_END_WRITE_REMEDY = {"read-timeout": "请检查网络与 region 之后重新执行", "throttled": "读写被限流，请稍后重新执行同一条命令",
                     "denied": "请检查凭证、权限与 region 后重新执行", "no-credentials": "请检查凭证、权限与 region 后重新执行"}
# `_end_write_error` 给出的各个错误的原文
_END_WRITE_ERROR_TEXT = {
    "read-timeout": 'Read timeout on endpoint URL: "https://dynamodb.us-east-1.amazonaws.com"',
    "throttled": "An error occurred (ProvisionedThroughputExceededException) when calling the UpdateItem operation: slow",
    "denied": "An error occurred (AccessDeniedException) when calling the UpdateItem operation: no",
    "no-credentials": "Unable to locate credentials"}


def _table_failing_the_end_write(error, *, run_id: str = R5):
    """组合根造的 runs 表句柄：对 run_id 的结束写（条件写 UpdateItem）抛 error，其余照常。"""
    real_table = compose._make_ddb_table

    def make(name, *, region, profile):
        table = real_table(name, region=region, profile=profile)
        real_update = table.update_item

        def update_item(**kw):
            if kw["Key"]["run_id"] == run_id:
                raise error
            return real_update(**kw)

        table.update_item = update_item
        return table

    return make


@pytest.mark.parametrize("entry", ["settle-runs", "status-wait"])
@pytest.mark.parametrize("kind", list(_END_WRITE_REMEDY))
def test_cloud_end_write_failure_of_any_category_says_it_is_uncertain(entry, kind, cloud, monkeypatch):
    """结束写这一步失败，不论类别（读超时、限流、拒绝访问、找不到凭证）：两个入口都说不确定本命令有没有把它记为已结束、重新执行即可看到，
    之后照类别给怎么办，退出码 2（ADR 0054 决策八「读写记录失败的类别」）。不说「没有把它记为已结束」。"""
    cloud.run(R5, PAST)
    error = _end_write_error(kind)
    monkeypatch.setattr(compose, "_make_ddb_table", _table_failing_the_end_write(error))
    assert _main(*_entry(entry)) == Exit(2, "", f"读写 run {R5} 的记录失败：{_END_WRITE_ERROR_TEXT[kind]}。{_UNCERTAIN}；"
                                               f"{_END_WRITE_REMEDY[kind]}。\n")


def test_cloud_settle_runs_listing_end_write_failure_says_the_failed_one_is_uncertain(cloud, monkeypatch):
    """不给 run 标识时结束写这一步失败：先输出已处理的部分，再说不确定出错的那个有没有被记为已结束、其余的没有改动。给出查看它的
    命令，不说「重新执行同一条命令即可看到」：那次写其实已生效的话，它已结束，重新执行不带 run 标识的命令时不再列出它。"""
    cloud.run(R5, FUTURE)
    cloud.run(R4, PAST)
    cloud.run(R3, PAST)
    before = cloud.item(R3)
    error = _end_write_error("throttled")
    monkeypatch.setattr(compose, "_make_ddb_table", _table_failing_the_end_write(error, run_id=R4))
    got = _main("settle-runs", *CLOUD, "--json")
    runs = [{"run_id": R5, "outcome": "skipped", "reason": "within_deadline"}]
    assert (got.code, json_doc(got.out), got.err) == (2, _cloud_settle_document(runs), (
        f"读写 run {R4} 的记录失败：{_END_WRITE_ERROR_TEXT['throttled']}。上面列出的已处理完，不确定出错的那个有没有被记为已结束"
        f"（可用 gherkai status {R4} --backend cloud --prefix gherkai- --region us-east-1 --report-dir reports "
        "查看），其余的没有改动；读写被限流，请稍后重新执行同一条命令。\n"))
    assert cloud.item(R3) == before


@pytest.mark.parametrize("entry", ["settle-runs", "status-wait"])
def test_cloud_end_write_contended_says_it_is_uncertain_and_to_retry_later(entry, cloud, monkeypatch):
    """结束写的条件写每一次都被读与写之间落下的别的写挡下（在每次 UpdateItem 之前插进另一方的写，使写入序号加一），重读再算的次数用尽：
    类别是写入竞争，说这个 run 同时有别的写入、稍后重新执行同一条命令；失败出在结束写这一步，同样说不确定。"""
    from gherkai_core.serialize import WRITE_SEQ_KEY

    cloud.run(R5, PAST)
    real_table = compose._make_ddb_table

    def table_with_a_rival_writer(name, *, region, profile):
        table = real_table(name, region=region, profile=profile)
        real_update = table.update_item

        def update_item(**kw):
            real_update(Key={"run_id": R5, "item_type": "STATE"}, UpdateExpression="ADD #ws :one",
                        ExpressionAttributeNames={"#ws": WRITE_SEQ_KEY}, ExpressionAttributeValues={":one": 1})
            return real_update(**kw)

        table.update_item = update_item
        return table

    monkeypatch.setattr(compose, "_make_ddb_table", table_with_a_rival_writer)
    monkeypatch.setattr(time, "sleep", lambda s: None)  # adapter 重读之前的退避
    rc, out, err = _main(*_entry(entry))
    assert (rc, out) == (2, "")
    line = _one_line(err)
    assert line.startswith(f"读写 run {R5} 的记录失败：")
    assert line.endswith(f"{_UNCERTAIN}；这个 run 同时有别的写入，请稍后重新执行同一条命令。")
    assert cloud.writer.load_run_state(R5).status is Status.RUNNING


@pytest.mark.parametrize("entry", ["settle-runs", "status-wait"])
@pytest.mark.parametrize("step", ["head", "jobs-object", "state"])
def test_cloud_failure_before_the_end_write_says_nothing_was_recorded(entry, step, cloud, monkeypatch):
    """失败出在结束写之前的各步（读提交记录的头、取 jobs 对象、读运行态，都只读；这里都被限流）：settle-runs 说没有改动任何记录，等待中的
    status --wait 说本命令没有把它记为已结束，不说不确定；记录不变，退出码 2。"""
    from botocore.exceptions import ClientError

    cloud.run(R5, PAST)
    before = cloud.item(R5)
    throttled = {"Error": {"Code": "SlowDown" if step == "jobs-object" else "ThrottlingException", "Message": "slow"}}
    if step == "jobs-object":
        real_client = compose._make_s3_client

        def client_throttling_reads(*, region, profile):
            client = real_client(region=region, profile=profile)

            def get_object(**kw):
                raise ClientError(throttled, "GetObject")

            client.get_object = get_object
            return client

        monkeypatch.setattr(compose, "_make_s3_client", client_throttling_reads)
    else:
        real_table = compose._make_ddb_table
        kind = "META" if step == "head" else "STATE"

        def table_throttling_reads(name, *, region, profile):
            table = real_table(name, region=region, profile=profile)
            real_get = table.get_item

            def get_item(**kw):
                if kw["Key"]["item_type"] == kind:
                    raise ClientError(throttled, "GetItem")
                return real_get(**kw)

            table.get_item = get_item
            return table

        monkeypatch.setattr(compose, "_make_ddb_table", table_throttling_reads)
    if step == "jobs-object":
        cause = (f"读取 run {R5} 的提交记录里的 job 列表（s3://{BUCKET}/{_jobs_key(R5)}）失败：An error occurred (SlowDown) "
                 "when calling the GetObject operation: slow")
    else:
        cause = "An error occurred (ThrottlingException) when calling the GetItem operation: slow"
    said = "没有改动任何记录" if entry == "settle-runs" else "本命令没有把它记为已结束"
    assert _main(*_entry(entry)) == Exit(2, "", f"读写 run {R5} 的记录失败：{cause}。{said}；读写被限流，请稍后重新执行同一条命令。\n")
    assert typed(cloud.item(R5)) == typed(before)


class _Raw:
    """AWSResponse 的 raw：只给出整段响应体。"""

    def __init__(self, body: bytes) -> None:
        self._body = body

    def stream(self, **kw):
        yield self._body


def _resend_applied_end_write(monkeypatch, *, then_throttle: bool = False) -> list:
    """组合根造的 runs 表句柄上，第一次已得到 200 的 UpdateItem 被 SDK 立即再发一次（needs-retry 事件上要求重发，等于读超时之后的
    重试）；then_throttle 为真时，之后的每一次尝试都由替身代替服务端回限流（before-send 上给出 400 的 ThrottlingException），重试与
    退避交给 SDK 自己，直到重试用尽。返回记下的事件。"""
    from botocore.awsrequest import AWSResponse

    real_table = compose._make_ddb_table
    seen: list = []

    def resend_once(response=None, attempts=None, caught_exception=None, **kw):
        if not seen and caught_exception is None and response is not None and response[0].status_code == 200:
            seen.append(("resent", attempts))
            return 0
        return None

    def throttle(request=None, **kw):
        if not seen:
            return None
        seen.append(("throttled", len(seen)))
        body = json.dumps({"__type": "com.amazonaws.dynamodb.v20120810#ThrottlingException",
                           "message": "Rate of requests exceeds the allowed throughput."}).encode()
        return AWSResponse(request.url, 400, {"x-amzn-RequestId": "throttled", "Content-Type": "application/x-amz-json-1.0"},
                           _Raw(body))

    def make(name, *, region, profile):
        table = real_table(name, region=region, profile=profile)
        events = table.meta.client.meta.events
        events.register_first("needs-retry.dynamodb.UpdateItem", resend_once)
        if then_throttle:
            events.register_first("before-send.dynamodb.UpdateItem", throttle)
        return table

    monkeypatch.setattr(compose, "_make_ddb_table", make)
    return seen


@pytest.mark.parametrize("entry", ["settle-runs", "status-wait"])
def test_cloud_end_write_resent_after_it_took_effect_is_already_finished_without_a_notice(entry, cloud, monkeypatch):
    """结束写第一次已经生效、SDK 重发被写入序号的条件挡下：处置得到 already_finished，不生成报告，两个入口都不说本命令已把它记为已结束
    （已接受的代价，ADR 0034 机制三「run 级状态只进不退」条④的「代价」）。settle-runs 退出码 0；status --wait 照不带 --wait 的规则显示，
    run 记 aborted、退出码 1。记录里是本次写下的说明，说明这次写确已生效。"""
    cloud.run(R5, PAST)
    seen = _resend_applied_end_write(monkeypatch)
    got = _main(*_entry(entry))
    assert seen == [("resent", 1)], "第一次结束写没有被重发，断言会空转"
    if entry == "settle-runs":
        assert (got.code, parse_output(got.out), got.err) == (0, [Table(["run_id", "处置", "原因"], [[R5, "跳过", "已结束"]])], "")
    else:
        assert (got.code, parse_output(got.out), got.err) == (1, _shown_past_deadline("2030-01-01T12:00:00+00:00"), "\n" + _where())
    assert (typed(cloud.writer.load_run_state(R5)), cloud.reports(R5)) == (typed(_past_deadline_state(R5)), [])


@pytest.mark.parametrize("entry", ["settle-runs", "status-wait"])
def test_cloud_end_write_that_took_effect_then_was_throttled_until_retries_ran_out_is_uncertain(entry, cloud,
                                                                                               monkeypatch):
    """结束写第一次已经生效，SDK 重发之后每一次都被限流到重试用尽：最后抛出的是带响应的限流错误，两个入口都说不确定本命令有没有把它记为
    已结束（不凭最后一次尝试的结果说没有），之后给限流的怎么办，退出码 2；照说明重新执行同一条命令即看到它已结束。"""
    cloud.run(R5, PAST)
    real_table = compose._make_ddb_table
    monkeypatch.setattr(time, "sleep", lambda s: None)  # SDK 重试之间的退避
    seen = _resend_applied_end_write(monkeypatch, then_throttle=True)
    rc, out, err = _main(*_entry(entry))
    assert seen[0] == ("resent", 1) and len(seen) > 2, "没有出现「生效、重发、限流到重试用尽」这一先后，断言会空转"
    assert (rc, out) == (2, "")
    line = _one_line(err)
    assert line.startswith(f"读写 run {R5} 的记录失败：") and "ThrottlingException" in line
    assert line.endswith(f"{_UNCERTAIN}；读写被限流，请稍后重新执行同一条命令。")
    assert cloud.writer.load_run_state(R5).status is Status.ABORTED
    monkeypatch.setattr(compose, "_make_ddb_table", real_table)
    got = _main("settle-runs", R5, *CLOUD, "--json")
    runs = [{"run_id": R5, "outcome": "skipped", "reason": "already_finished"}]
    assert (got.code, json_doc(got.out), got.err) == (0, _cloud_settle_document(runs), "")


def test_cloud_settle_runs_listing_not_read_in_full_says_runs_were_not_read(cloud, monkeypatch):
    """不给 run 标识、列举时批量读回的未处理键在重试之后仍有（像读取被限流那样整批返回成未处理）：类别是列举没有读完，说还有 run 没有读到、
    稍后重新执行同一条命令；--json 照样先输出（没有处理任何 run），退出码 2。"""
    cloud.run(R5, PAST)
    real_table = compose._make_ddb_table

    def table_that_reads_nothing_back(name, *, region, profile):
        table = real_table(name, region=region, profile=profile)

        def batch_get_item(RequestItems):
            [(table_name, request)] = RequestItems.items()
            return {"Responses": {table_name: []}, "UnprocessedKeys": {table_name: {"Keys": request["Keys"]}}}

        table.meta.client.batch_get_item = batch_get_item
        return table

    monkeypatch.setattr(compose, "_make_ddb_table", table_that_reads_nothing_back)
    monkeypatch.setattr(time, "sleep", lambda s: None)  # 读回重试之间的退避
    rc, out, err = _main("settle-runs", *CLOUD, "--json")
    assert rc == 2 and json.loads(out)["runs"] == []
    line = _one_line(err)
    assert line.startswith("读写记录失败：")
    assert line.endswith("没有改动任何记录；还有 run 没有读到，请稍后重新执行同一条命令。")
    assert cloud.writer.load_run_state(R5).status is Status.RUNNING


def test_cloud_record_failure_on_a_missing_table_names_it_and_how_its_name_was_made(cloud):
    """运行状态表不存在（GetItem 得到 ResourceNotFoundException）：类别是表或索引不存在，说出缺的表与它的名字怎样由 --prefix 拼出（名字
    只由前缀推出，ADR 0033「命名」一节）。不断定原因，也不说检查凭证或网络。settle-runs 与等待中的 status --wait 同一句怎么办。
    这个前缀下记着数据版本（开头的比对通过），只是表不在。"""
    import boto3

    boto3.client("ssm", region_name="us-east-1").put_parameter(
        Name=names.ssm_path("other-", names.DATA_VERSIONS_KEY), Value=json.dumps(data_versions.local_data_versions()), Type="String")
    args = ["--prefix", "other-"]
    where = "用 --prefix='other-' 拼出的运行状态表 other-runs 不存在"
    failed = (f"读写 run {R5} 的记录失败：An error occurred (ResourceNotFoundException) when calling the GetItem operation: "
              "Requested resource not found。")
    assert _main("settle-runs", R5, *CLOUD, *args) == Exit(2, "", f"{failed}没有改动任何记录；{where}。\n")
    assert _main("status", R5, *CLOUD, "--wait", *args) == Exit(2, "", f"{failed}本命令没有把它记为已结束；{where}。\n")


@pytest.mark.parametrize("command", [["settle-runs"], ["settle-runs", R5], ["status", R5, "--wait"]],
                         ids=["settle-runs", "settle-runs run_id", "status --wait"])
def test_cloud_prefix_without_a_backend_ends_at_the_data_versions_read(command, cloud, monkeypatch):
    """这个前缀与区域下没有部署后端（参数存储里没有它的数据版本参数）：两个处置入口在开头的比对那一步以退出码 2 结束，经生产的读函数
    读 moto 上的参数存储，说明点名参数的完整路径与区域，不先报表不存在，也不读两个推进 Lambda。"""
    installed_as(monkeypatch, "1.5.0")
    assert _main(*command, *CLOUD, "--prefix", "nobody-") == Exit(2, "", (
        "在区域 us-east-1 的 /nobody-backend/data-versions 读不到这个后端记下的数据版本（这个前缀与区域下也没有记下发行版本）。"
        "本机 gherkai 1.5.0 的云端后端接口版本是 1。数据版本相同的两方才能一起使用。\n"))
    assert cloud.lam.calls == []


@pytest.mark.parametrize("finished_by", ["error-variant", "settled"])
def test_cloud_finished_run_whose_jobs_object_cannot_be_fetched_is_shown_and_skipped(finished_by, cloud, monkeypatch):
    """已结束的 run 的 jobs 对象已不在（后端发现它缺失、以 error 变体结束这个 run 之后，或处置之后被删去）：读不到用不到的运行定义不改变
    结果。等待中的 status --wait 照不带 --wait 的规则显示、退出码 1，不比对报告前缀；给了 run 标识的 settle-runs 给 already_finished、
    退出码 0。两条命令都不说读写记录失败。"""
    from gherkai_core.run_status import DEFINITION_CONTRACT_REASON

    cloud.run(R5, PAST)
    if finished_by == "error-variant":
        cloud.s3.delete_object(Bucket=BUCKET, Key=_jobs_key(R5))
        assert cloud.writer.end_run_as_error(R5, DEFINITION_CONTRACT_REASON, ended_at="t") is True
    else:
        assert cloud.writer.end_run(R5, RUN_ENDINGS["settle-past-deadline"], ended_at="t") is True
        cloud.s3.delete_object(Bucket=BUCKET, Key=_jobs_key(R5))
    monkeypatch.setattr(time, "sleep", lambda s: pytest.fail("已结束的 run 不等待"))
    if finished_by == "error-variant":
        shown = [f"run {R5}: error", "message=提交记录不完整或形态不对，后端不再执行它。",
                 Table(["scope_id", "状态", "session"], [["a", "error", "-"], ["b", "error", "-"]]), "ended_at=t"]
    else:
        shown = _shown_past_deadline("t")
    got = _main("status", R5, *CLOUD, "--wait")
    assert (got.code, parse_output(got.out), got.err) == (1, shown, "\n" + _where())
    got = cli_exit(["settle-runs", R5, *CLOUD, "--json"])
    runs = [{"run_id": R5, "outcome": "skipped", "reason": "already_finished"}]
    assert (got.code, json_doc(got.out), got.err) == (0, _cloud_settle_document(runs), "")
    assert cloud.lam.calls == []


def test_cloud_settle_runs_interrupted_after_a_settle_prints_it_and_exits_130(cloud, monkeypatch):
    """开始时装上的只记标志的处理器同样作用于云端：处置期间收到的 Ctrl-C 不打断这次处置，之后不再处理下一个，先输出已处理的部分，再说明
    其余没有处理，退出码 130。"""
    cloud.run(R5, PAST)
    cloud.run(R4, PAST)
    real = settle.settle_run

    def settle_run(target, run_id, *, clock, dry_run):
        if run_id == R5 and not dry_run:
            signal.raise_signal(signal.SIGINT)
        return real(target, run_id, clock=clock, dry_run=dry_run)

    before = _records(cloud, R4)
    monkeypatch.setattr(settle, "settle_run", settle_run)
    got = _main("settle-runs", *CLOUD, "--json")
    runs = [{"run_id": R5, "outcome": "settled", "reason": "past_deadline", "report_written": True}]
    assert (got.code, json_doc(got.out), got.err) == (
        130, _cloud_settle_document(runs), "已停止：上面列出的已处理完，其余的没有处理；可以再执行同一条命令。\n")
    assert typed(_records(cloud, R4)) == typed(before)


# ---- 等待中的 status --wait --backend cloud ----

def test_cloud_status_wait_settles_past_the_overdue_time_without_invoking_any_lambda(cloud, monkeypatch):
    """期限加 300 秒已过：第一次处置只判定，比对报告前缀（各推进 Lambda 一次 GetFunction），通过之后处置；标准错误说一句已记为已结束，
    照不带 --wait 的规则显示终态与报告位置，退出码 1。替身对 GetFunction 之外的操作即令用例失败：调用 kicker 照得出。"""
    cloud.run(R5, PAST)
    settles = _spy_settles(monkeypatch)
    monkeypatch.setattr(time, "sleep", lambda s: pytest.fail("条件成立时不等待"))
    got = _main("status", R5, *CLOUD, "--wait")
    assert (got.code, parse_output(got.out), got.err) == (
        1, _shown_past_deadline("2030-01-01T12:00:00+00:00"), f"本命令已把 run {R5} 记为已结束：已超过允许运行的时间。\n\n{_where()}")
    assert settles == [(R5, True), (R5, False)] and cloud.lam.calls == [KICKER, RECONCILER]


def _record_worker_protocol(cloud, run_id: str, value: int) -> None:
    """把这个 run 的提交记录头里 meta_json 记下的 worker 协议版本改成 value（头的顶层没有它的副本）。"""
    item = cloud.item(run_id, "META")
    meta = json.loads(item["meta_json"])
    meta["worker_protocol_version"] = value
    item["meta_json"] = json.dumps(meta, ensure_ascii=False)
    cloud.table.put_item(Item=item)


@pytest.mark.parametrize("machine", [False, True], ids=["text", "json"])
@pytest.mark.parametrize("recorded", [1, 3], ids=["lower", "higher"])
def test_cloud_status_wait_settles_a_run_that_records_another_worker_protocol_past_the_overdue_time(recorded, machine, cloud,
                                                                                                    monkeypatch):
    """运行定义记下的 worker 协议版本是比本方（2）小的 1 或大的 3：等待中的 status --wait 经处置读它只核是整数、不与本方比（ADR 0037
    决策 7「运行定义记下 worker_protocol_version」、ADR 0054 决策六），期限加 300 秒已过即按期限处置、不进入等待，以退出码 1 结束并显示
    aborted；读回的运行态整份是按期限结束的那一份。人读形态的标准错误先说本命令已把它记为已结束、再给报告与记录的位置，标准输出是状态行、
    run 级说明、各 job 的表与结束时刻；--json 的标准错误为空、标准输出是运行态的那一份文档。文档与读回的运行态都按值连同类型比。期望值
    照 ADR 0031 决定三「结束写」小节与 ADR 0054 决策八手写。"""
    cloud.run(R5, PAST)
    _record_worker_protocol(cloud, R5, recorded)
    monkeypatch.setattr(time, "sleep", lambda s: pytest.fail("条件成立时不等待"))
    got = cli_exit(["status", R5, *CLOUD, "--wait", *(["--json"] if machine else [])])
    ended, run_message = "2030-01-01T12:00:00+00:00", "已超过允许运行的时间（已记为已结束）"
    a_message = "这个 run 已超过允许运行的时间，job 没有结果（已记为已结束）"
    b_message = "这个 run 已超过允许运行的时间，job 没有启动（已记为已结束）"
    where = (f"报告: s3://{BUCKET}/reports/{R5}/index.html\n"
             f"运行元信息: ddb://{TABLE}/{R5}#META、ddb://{TABLE}/{R5}#STATE\n"
             f"判定明细: s3://{BUCKET}/reports/{R5}/jobs/\n")
    if machine:
        assert (got.code, json_doc(got.out), got.err) == (1, {
            "run_id": R5, "status": "aborted", "started_at": "t0", "ended_at": ended, "message": run_message, "claim_count": 1,
            "jobs": [{"scope_id": "a", "status": "aborted", "session_id": None, "claimed_at": ended, "message": a_message},
                     {"scope_id": "b", "status": "skipped", "session_id": None, "message": b_message}],
            "deadline_at": "2030-01-01T11:54:59+00:00",
            "artifacts": {"run_meta": f"ddb://{TABLE}/{R5}#META", "run_state": f"ddb://{TABLE}/{R5}#STATE",
                          "jobs_dir": f"s3://{BUCKET}/reports/{R5}/jobs/",
                          "report_index": f"s3://{BUCKET}/reports/{R5}/index.html"}}, "")
    else:
        assert (got.code, parse_output(got.out), got.err) == (
            1, [f"run {R5}: aborted", f"message={run_message}",
                Table(["scope_id", "状态", "session"], [["a", "aborted", "-"], ["b", "skipped", "-"]]), f"ended_at={ended}"],
            f"本命令已把 run {R5} 记为已结束：已超过允许运行的时间。\n\n{where}")
    assert typed(cloud.writer.load_run_state(R5)) == typed(RunState(
        run_id=R5, status=Status.ABORTED, started_at="t0", ended_at=ended, high_water_mark=None, message=run_message, claim_count=1,
        jobs={"a": JobState(scope_id="a", status=Status.ABORTED, session_id=None, claimed_at=ended, result_id=None, message=a_message),
              "b": JobState(scope_id="b", status=Status.SKIPPED, session_id=None, claimed_at=None, result_id=None,
                            message=b_message)}))


def test_cloud_status_wait_compares_once_and_settles_when_the_overdue_time_passes(cloud, monkeypatch):
    """期限加 300 秒之内：比对一次之后开始等待，不说明；轮询间隔 3 秒、切成不超过 0.2 秒的小段，每次轮询一次处置；墙钟过了期限加 300 秒
    的那一轮按期限处置，整条命令只比对一次。"""
    deadline = NOW - timedelta(seconds=10)
    cloud.run(R5, deadline)
    events = _no_sleep(monkeypatch, lambda n: cloud.clock.update(now=deadline + timedelta(seconds=301)) if n == 3 else None)
    got = _main("status", R5, *CLOUD, "--wait", "--json")
    ended = "2030-01-01T12:04:51+00:00"  # 期限之后 301 秒：第 3 次轮询时墙钟拨到的时刻
    assert (got.code, json_doc(got.out), got.err) == (1, {
        "run_id": R5, "status": "aborted", "started_at": "t0", "ended_at": ended, "message": "已超过允许运行的时间（已记为已结束）",
        "claim_count": 1,
        "jobs": [{"scope_id": "a", "status": "aborted", "session_id": None, "claimed_at": "2030-01-01T12:00:00+00:00",
                  "message": "这个 run 已超过允许运行的时间，job 没有结果（已记为已结束）"},
                 {"scope_id": "b", "status": "skipped", "session_id": None,
                  "message": "这个 run 已超过允许运行的时间，job 没有启动（已记为已结束）"}],
        "deadline_at": "2030-01-01T11:59:50+00:00",
        "artifacts": {"run_meta": f"ddb://{TABLE}/{R5}#META", "run_state": f"ddb://{TABLE}/{R5}#STATE",
                      "jobs_dir": f"s3://{BUCKET}/reports/{R5}/jobs/", "report_index": f"s3://{BUCKET}/reports/{R5}/index.html"}}, "")
    # 第一次处置只判定，比对之后等了三个轮询间隔，每个间隔之后处置一次，第三个间隔之后的那一次写成
    assert (events, cloud.lam.calls) == ([(R5, True), *_CLOUD_INTERVAL, (R5, False), *_CLOUD_INTERVAL, (R5, False), *_CLOUD_INTERVAL,
                                          (R5, False)], [KICKER, RECONCILER])


@pytest.mark.parametrize("machine", [False, True], ids=["text", "json"])
def test_cloud_status_wait_with_a_report_prefix_mismatch_neither_waits_nor_settles(machine, cloud, monkeypatch):
    """--report-dir 与推进 Lambda 的不一致：第一次处置只判定，比对不通过即以 submit 的同一句、退出码 2 结束，不处置、不开始等待（期限之内的
    run 同样在开始等待之前比对）。"""
    cloud.run(R5, PAST)
    cloud.run(R4, FUTURE)
    before = {rid: cloud.item(rid) for rid in (R5, R4)}
    monkeypatch.setattr(time, "sleep", lambda s: pytest.fail("比对不通过时不等待"))
    for rid in (R5, R4):
        cloud.lam.calls.clear()
        assert _main("status", rid, *CLOUD, "--wait", "--report-dir", "mine", *(["--json"] if machine else [])) == Exit(
            2, "", _PREFIX_MISMATCH)
        assert cloud.lam.calls == [KICKER]
    assert {rid: cloud.item(rid) for rid in before} == before


def test_cloud_status_wait_on_a_finished_run_shows_it_without_comparing(cloud):
    """已结束的 run 直接显示、不比对报告前缀：--report-dir 与后端不一致也照样显示，退出码按 run 的状态。"""
    cloud.run(R5, PAST, claim=())
    assert cloud.writer.end_run(R5, RUN_ENDINGS["interrupt"], ended_at="t") is True
    got = _main("status", R5, *CLOUD, "--wait", "--report-dir", "mine")
    assert (got.code, parse_output(got.out), got.err) == (1, [
        f"run {R5}: aborted", "message=收到中断信号，余下的 job 不再启动",
        Table(["scope_id", "状态", "session"], [["a", "skipped", "-"], ["b", "skipped", "-"]]), "ended_at=t"], "\n" + _where("mine"))
    assert cloud.lam.calls == []


# 按标准 JSON 读不成的提交记录头里的 meta_json（ADR 0037 决策 7「读的一方」的「标准 JSON」条）：id → 在 meta_json 末尾的 `}` 之前接上的
# 一段原样 JSON 文本，接上的是一个不认识的键
NON_STANDARD_META_JSON = {
    "nan": ', "later_key": NaN',
    "lone-surrogate": ', "later_key": "\\ud800"',
    "long-integer": ', "later_key": ' + "1" * 4301,
}


@pytest.mark.parametrize("damage", ["missing", "malformed", *NON_STANDARD_META_JSON])
def test_cloud_status_wait_with_an_unreadable_deadline_does_not_wait(damage, cloud, monkeypatch):
    """期限读不出（提交记录不存在而运行态在、提交记录内容不合法，含 meta_json 按标准 JSON 读不成）：云端只能按期限处置，所以不等待、
    不改动记录、不比对，以退出码 2 结束，说明读不到允许运行到什么时候，并给出只查看它的 status 命令（带 --backend cloud --prefix、解析出的
    --region 与报告前缀）。"""
    cloud.run(R5, PAST)
    if damage == "missing":
        cloud.table.delete_item(Key={"run_id": R5, "item_type": "META"})
    else:
        meta_json = cloud.item(R5, "META")["meta_json"]
        value = "{" if damage == "malformed" else meta_json.rstrip()[:-1] + NON_STANDARD_META_JSON[damage] + "}"
        cloud.table.update_item(Key={"run_id": R5, "item_type": "META"}, UpdateExpression="SET meta_json = :v",
                                ExpressionAttributeValues={":v": value})
    before = cloud.item(R5)
    monkeypatch.setattr(time, "sleep", lambda s: pytest.fail("期限读不出时不等待"))
    problem = "不存在" if damage == "missing" else "不完整或形态不对"
    assert _main("status", R5, *CLOUD, "--wait", "--json") == Exit(2, "", (
        f"run {R5} 的提交记录{problem}，读不到它允许运行到什么时候。云端后端的 run 只能按这个时刻记为已结束，所以本命令不等待，"
        f"也没有改动它的记录；只查看它现在的状态可用 gherkai status {R5} --backend cloud --prefix {PREFIX} --region us-east-1 "
        "--report-dir reports。\n"))
    assert (typed(cloud.item(R5)), cloud.lam.calls) == (typed(before), [])


# 处置方说明里给的查看命令里的 profile：每项是（命令行另给的选项、另设的环境变量、项目配置文件 [common] 的 profile、命令里 region 之后
# 应出现的那一段）。只设 AWS_DEFAULT_PROFILE 时 profile 交给 SDK 的缺省、命令里不带；它指向凭证文件里的同一个名字，命令若带了 SDK 缺省的
# profile 名就照得出
_SETTLE_PROFILE_CASES = {
    "option": (["--profile", "team dev"], {}, None, " --profile 'team dev'"),
    "config-file": ([], {}, "team dev", " --profile 'team dev'"),
    "environment": ([], {"AWS_PROFILE": "team dev"}, None, " --profile 'team dev'"),
    "none": ([], {}, None, ""),
    "AWS_DEFAULT_PROFILE-only": ([], {"AWS_DEFAULT_PROFILE": "team dev"}, None, ""),
}


@pytest.mark.parametrize("sentence", ["status-wait-undecidable", "settle-runs-listing-failure"])
@pytest.mark.parametrize("given", list(_SETTLE_PROFILE_CASES))
def test_cloud_settle_notice_commands_carry_the_profile_the_command_resolved(given, sentence, cloud, monkeypatch, tmp_path):
    """处置方说明里给的查看命令与提交时给的经同一处拼出（ADR 0041 决策六「照抄的云端命令」一条）：这条命令解析出了 profile 就随命令
    给出，不论取自命令行选项、环境变量 AWS_PROFILE 还是项目配置文件，值带空格时加引号；三层都没有给（只设了 AWS_DEFAULT_PROFILE 也是）
    时不带。两句：等待中的 status --wait 读不出期限（不等待，给出只查看它的命令），与不给 run 标识的 settle-runs 在结束写失败时给出的
    查看命令。这个 profile 写在临时的凭证文件里，请求照常由 moto 接住；项目配置文件只取用例自己写的。"""
    options, env, config_profile, shown = _SETTLE_PROFILE_CASES[given]
    credentials = tmp_path / "credentials"
    credentials.write_text("[team dev]\naws_access_key_id = testing\naws_secret_access_key = testing\n", encoding="utf-8")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(credentials))
    monkeypatch.chdir(tmp_path)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    if config_profile is not None:
        config = tmp_path / "gherkai.toml"
        config.write_text(f'[common]\nprofile = "{config_profile}"\n', encoding="utf-8")
        options = [*options, "--config", str(config)]
    if sentence == "status-wait-undecidable":
        cloud.run(R5, PAST)
        cloud.table.delete_item(Key={"run_id": R5, "item_type": "META"})  # 期限读不出：不等待，给出只查看它的命令
        rc, out, err = _main("status", R5, *CLOUD, *options, "--wait")
        assert (rc, out, err) == (2, "", (
            f"run {R5} 的提交记录不存在，读不到它允许运行到什么时候。云端后端的 run 只能按这个时刻记为已结束，所以本命令不等待，"
            f"也没有改动它的记录；只查看它现在的状态可用 gherkai status {R5} --backend cloud --prefix {PREFIX} --region us-east-1{shown} "
            "--report-dir reports。\n"))
    else:
        cloud.run(R5, FUTURE)
        cloud.run(R4, PAST)
        error = _end_write_error("throttled")
        monkeypatch.setattr(compose, "_make_ddb_table", _table_failing_the_end_write(error, run_id=R4))
        rc, out, err = _main("settle-runs", *CLOUD, *options, "--json")
        # 标准输出是已处理完的那部分（R5 在期限之内、跳过），出错的 R4 不在其中
        assert (rc, json_doc(out), err) == (2, {
            "backend": "cloud", "prefix": PREFIX, "region": "us-east-1", "ddb_table": TABLE,
            "report_dir": f"s3://{BUCKET}/reports/", "dry_run": False,
            "runs": [{"run_id": R5, "outcome": "skipped", "reason": "within_deadline"}]}, (
            f"读写 run {R4} 的记录失败：{error}。上面列出的已处理完，不确定出错的那个有没有被记为已结束"
            f"（可用 gherkai status {R4} --backend cloud --prefix {PREFIX} --region us-east-1{shown} "
            "--report-dir reports 查看），其余的没有改动；读写被限流，请稍后重新执行同一条命令。\n"))


def test_cloud_explain_wait_command_runs_as_given_with_a_non_default_report_prefix(cloud, monkeypatch, tmp_path):
    """后端用了缺省之外的报告前缀时，explain 给出的 `status --wait` 命令带着这条命令的 `--report-dir`，照抄即可执行（ADR 0042 决策四；
    ADR 0041 决策六「照抄的云端命令」一条）：等待中的 status --wait 与后端比对报告前缀一致，照常把已过期限的 run 记为已结束、按判定给
    退出码。命令里不带它时，照抄的命令取内建缺省、与后端不一致，以退出码 2 结束。项目配置文件只取用例自己写的（这里没有）：切到临时
    目录（GHERKAI_CONFIG 由各包共用的测试环境去掉），执行测试的机器上的配置文件不会另给报告前缀。"""
    import shlex

    monkeypatch.chdir(tmp_path)
    cloud.lam.env = {KICKER: {"REPORT_DIR": "custom"}, RECONCILER: {"REPORT_DIR": "custom"}}
    cloud.run(R5, PAST)
    expected = (f"gherkai status {R5} --backend cloud --prefix {PREFIX} --region us-east-1 --report-dir custom --wait")
    assert _main("explain", R5, *CLOUD, "--report-dir", "custom") == Exit(0, "", f"判定明细尚未落地，可先用 {expected} 等到终态\n")
    program, *argv = shlex.split(expected)
    assert program == "gherkai"
    at = argv.index("--report-dir")
    before = _records(cloud, R5)
    # 去掉报告前缀：取内建缺省，与后端不一致
    assert _main(*argv[:at], *argv[at + 2:]) == Exit(2, "", (
        "--report-dir 与云端后端所用的报告前缀不一致：--report-dir 是 'reports'，后端 gherkai-kicker 的 REPORT_DIR 是 'custom'。"
        "云端的判定明细与报告都放在后端的 REPORT_DIR 之下，用这个 --report-dir 找不到它们。请改用 --report-dir='custom' 后重新执行。\n"))
    assert typed(_records(cloud, R5)) == typed(before)
    got = _main(*argv)
    assert (got.code, parse_output(got.out), got.err) == (
        1, _shown_past_deadline("2030-01-01T12:00:00+00:00"),
        f"本命令已把 run {R5} 记为已结束：已超过允许运行的时间。\n\n{_where('custom')}")
    assert typed(cloud.writer.load_run_state(R5)) == typed(_past_deadline_state(R5))
    written = cloud.s3.list_objects_v2(Bucket=BUCKET, Prefix=f"custom/{R5}/").get("Contents", [])
    # 报告写在后端所用的前缀之下
    assert ([o["Key"] for o in written], cloud.reports(R5)) == ([f"custom/{R5}/index.html", f"custom/{R5}/manifest.json"], [])


_DISPLAY_COMMANDS = (["status"], ["status", "--json"], ["status", "--wait"], ["status", "--wait", "--json"], ["explain"])
_DISPLAY_IDS = ["status", "status-json", "status-wait", "status-wait-json", "explain"]


def _cloud_settle_document(runs: list, *, dry_run: bool = False) -> dict:
    """云端 settle-runs --json 的整份文档：落点的四键、报告前缀与 runs 的各项。"""
    return {"backend": "cloud", "prefix": PREFIX, "region": "us-east-1", "ddb_table": TABLE,
            "report_dir": f"s3://{BUCKET}/reports/", "dry_run": dry_run, "runs": runs}


def _given_run_reads(jobs_key: str) -> list:
    """给出 R5 的一次处置发出的全部请求：读参数存储里的数据版本，读 R5 的提交记录（META 条目与 jobs 对象），再读一次 STATE；没有写。"""
    return [AwsRequest("ssm", "GetParameter", {"Name": "/gherkai-backend/data-versions"}),
            AwsRequest("dynamodb", "GetItem", {"TableName": TABLE, "Key": {"run_id": R5, "item_type": "META"},
                                               "ConsistentRead": True}),
            AwsRequest("s3", "GetObject", {"Bucket": BUCKET, "Key": jobs_key}),
            AwsRequest("dynamodb", "GetItem", {"TableName": TABLE, "Key": {"run_id": R5, "item_type": "STATE"},
                                               "ConsistentRead": True})]


def _state_read() -> AwsRequest:
    """读 R5 的 STATE 条目的一次请求（强一致读）。"""
    return AwsRequest("dynamodb", "GetItem", {"TableName": TABLE, "Key": {"run_id": R5, "item_type": "STATE"},
                                              "ConsistentRead": True})


def _shown_reads() -> list:
    """等待中的 status --wait 处置之后照不带 --wait 的 status 显示 R5 时发出的请求：读提交记录的头（三项投影）与 STATE 各一次。"""
    header = AwsRequest("dynamodb", "GetItem", {
        "TableName": TABLE, "Key": {"run_id": R5, "item_type": "META"}, "ConsistentRead": True,
        "ProjectionExpression": "#sv, #cv, #dl",
        "ExpressionAttributeNames": {"#sv": "schema_version", "#cv": "cli_version", "#dl": "deadline_at"}})
    return [header, _state_read()]


def _cannot_show(why: str) -> str:
    """云端的查看命令对 R5 的运行态读不出时写到标准错误的整份内容（一行，括号里是 why）。"""
    return (f"run {R5} 的运行状态记录读不出（{why}），本命令不能显示它：settle-runs 与 status --wait 不改动这条记录，"
            f"请部署方核对运行状态表 {TABLE} 里这个 run 的记录。\n")


def test_cloud_status_with_and_without_wait_and_explain_say_the_same_thing_about_an_unreadable_state(cloud):
    """运行态读不出：不带 --wait 的 status、等待中的 --wait 与 explain 都以退出码 2 结束、标准输出为空，标准错误是同一句说明（请部署方
    核对运行状态表里的这条记录），jobs 在而不是 Map 时括号里说 job 清单形态不对、不只说缺失；--wait 不比对、不等待、不改动记录。"""
    cloud.run(R5, PAST)
    cloud.table.update_item(Key={"run_id": R5, "item_type": "STATE"}, UpdateExpression="SET #j = :v",
                            ExpressionAttributeNames={"#j": "jobs"}, ExpressionAttributeValues={":v": "坏了"})
    before = cloud.item(R5)
    for argv in (["status", R5], ["status", R5, "--wait"], ["explain", R5]):
        assert cli_exit([*argv, *CLOUD]) == Exit(2, "", _cannot_show("job 清单缺失或形态不对")), argv
    assert (typed(cloud.item(R5)), cloud.lam.calls) == (typed(before), [])


# STATE 条目里字符串属性类型不对的几种改法（数值读回是 Decimal，json.dumps 也过不去）
_WRONGLY_TYPED = {
    "run-message-a-number": lambda item: item.update(message=Decimal(5)),
    "session-id-a-number": lambda item: item["jobs"]["a"].update(session_id=Decimal(7)),
    "started-at-a-map": lambda item: item.update(started_at={"t": "t0"}),
}
# 上面几种改法下括号里的那一句：点名出错的 job（job 条目里的字段）、字段与规则
_WRONGLY_TYPED_WHY = {
    "run-message-a-number": "运行态的 message 须为字符串",
    "session-id-a-number": "运行态里 job a 的 session_id 须为字符串",
    "started-at-a-map": "运行态的 started_at 须为字符串",
}


@pytest.mark.parametrize("finished", [True, False], ids=["finished", "unfinished"])
@pytest.mark.parametrize("damage", list(_WRONGLY_TYPED))
def test_cloud_wrongly_typed_state_field_is_unreadable_alike_for_status_and_explain(damage, finished, cloud,
                                                                                    monkeypatch):
    """STATE 里的字符串属性类型不对（run 级说明或会话标识是数值、开始时刻是 Map）：不带 --wait 的 status（人读与 --json）、等待中的
    status --wait（人读与 --json）与 explain 都以退出码 2 结束、标准输出为空，标准错误是同一句说明（括号里说哪一项不合，请部署方核对
    运行状态表里的这条记录），已结束的 run 也是如此。settle-runs R5 --json 对已结束的给 already_finished，对未结束的给 unreadable，这次
    处置只读一次 STATE、不发写请求；不给 run 标识的 settle-runs --json 不列出已结束的、以 unreadable 列出未结束的；两者都以退出码 0
    结束、标准错误为空。不读推进 Lambda 的配置（未结束的 run 已过期限加 300 秒，记录读得出时会读它来比对报告前缀，即进入期限的判断），
    记录不变。"""
    cloud.run(R5, PAST)
    if finished:
        assert cloud.writer.end_run(R5, RUN_ENDINGS["settle-past-deadline"], ended_at="t") is True
    item = cloud.item(R5)
    _WRONGLY_TYPED[damage](item)
    cloud.table.put_item(Item=item)
    before = cloud.item(R5)
    monkeypatch.setattr(time, "sleep", lambda s: pytest.fail("运行态读不出与已结束的 run 都不等待"))
    expected = Exit(2, "", _cannot_show(_WRONGLY_TYPED_WHY[damage]))
    for command in _DISPLAY_COMMANDS:
        argv = [command[0], R5, *command[1:], *CLOUD]
        assert cli_exit(argv) == expected, argv
    assert cloud.lam.calls == []
    given = [{"run_id": R5, "outcome": "skipped", "reason": "already_finished" if finished else "unreadable"}]
    jobs_key = _jobs_key(R5)
    requests = aws_requests(monkeypatch)
    got = cli_exit(["settle-runs", R5, *CLOUD, "--json"])
    sent = list(requests)
    assert (got.code, json_doc(got.out), got.err, sent) == (0, _cloud_settle_document(given), "", _given_run_reads(jobs_key))
    listed = [] if finished else [{"run_id": R5, "outcome": "skipped", "reason": "unreadable"}]
    got = cli_exit(["settle-runs", *CLOUD, "--json"])
    assert (got.code, json_doc(got.out), got.err) == (0, _cloud_settle_document(listed), "")
    assert (typed(cloud.item(R5)), cloud.lam.calls) == (typed(before), [])


# 对已结束的 run 的 STATE 条目的改动：run 级状态之外的部分坏了
_REST_DAMAGE = {
    "job-status-unknown": lambda item: item["jobs"]["a"].update(status="queued"),
    "without-jobs": lambda item: item.pop("jobs"),
    "jobs-not-a-container": lambda item: item.update(jobs="坏了"),
    "claim-count-not-an-integer": lambda item: item.update(claim_count="many"),
}
# 上面几种改法下按本格式完整解析时括号里的那一句：jobs 缺失或不是 Map 时与公共部分对 jobs 读不出的是同一句；job 的状态不是认得的取值时
# 点名这个 job
_REST_DAMAGE_WHY = {
    "job-status-unknown": "运行态里 job a 的状态缺失或不是认得的状态值",
    "without-jobs": "job 清单缺失或形态不对",
    "jobs-not-a-container": "job 清单缺失或形态不对",
    "claim-count-not-an-integer": "运行态的 claim_count 须为整数",
}


# 对已结束的 run 的 STATE 条目里 run 级状态之外的部分：不改（rest-intact），或按上表改坏
_ENDED_REST = {"rest-intact": lambda item: None, **_REST_DAMAGE}


def _finished_with_a_damaged_rest(cloud, damage: str, *, live: bool = True) -> None:
    """R5 按期限结束（aborted）之后，按 damage（`_ENDED_REST` 的键）改动 STATE 里 run 级状态之外的部分。live 为真时状态分组改回 live，
    不给 run 标识时经 live 分组列举找得到它、读回的是终态（不合约定的记录，状态分组与状态不符）；为假时状态分组仍是结束写写下的值。"""
    cloud.run(R5, PAST)
    assert cloud.writer.end_run(R5, RUN_ENDINGS["settle-past-deadline"], ended_at="t") is True
    item = cloud.item(R5)
    _ENDED_REST[damage](item)
    cloud.table.put_item(Item={**item, "status_group": "live"} if live else item)


@pytest.mark.parametrize("flags", [[], ["--dry-run"], ["--json"], ["--dry-run", "--json"]],
                         ids=["text", "dry-run", "json", "dry-run-json"])
@pytest.mark.parametrize("damage", list(_REST_DAMAGE))
def test_cloud_settle_runs_given_a_finished_run_whose_rest_cannot_be_parsed_skips_it_as_already_finished(damage, flags, cloud,
                                                                                                         monkeypatch):
    """run 级状态已是终态（aborted）、其余部分解析不了（ADR 0054 决策六末条）：给出 run 标识时人读与 --dry-run 的标准输出是一张表，只有
    表头与这个 run 的一行「跳过 / 已结束」，--json 的整份文档里它的原因是 already_finished；都以退出码 0 结束、标准错误为空，不说记录读
    不出。这次处置只读一次 STATE、不发写请求，不比对报告前缀（不读推进 Lambda 的配置），记录不变。"""
    _finished_with_a_damaged_rest(cloud, damage)
    before, jobs_key = cloud.item(R5), _jobs_key(R5)
    requests = aws_requests(monkeypatch)
    got = cli_exit(["settle-runs", R5, *CLOUD, *flags])
    sent = list(requests)
    if "--json" in flags:
        runs = [{"run_id": R5, "outcome": "skipped", "reason": "already_finished"}]
        assert (got.code, json_doc(got.out), got.err) == (0, _cloud_settle_document(runs, dry_run="--dry-run" in flags), "")
    else:
        assert (got.code, parse_output(got.out), got.err) == (0, [Table(["run_id", "处置", "原因"], [[R5, "跳过", "已结束"]])], "")
    assert sent == _given_run_reads(jobs_key)
    assert (typed(cloud.item(R5)), cloud.lam.calls) == (typed(before), [])


@pytest.mark.parametrize("damage", list(_ENDED_REST))
def test_cloud_settle_runs_without_a_run_id_leaves_out_a_finished_run_listed_in_the_live_group(damage, cloud):
    """不给 run 标识：状态分组被改回 live 而 STATE 已是终态（aborted）的 run，其余部分完好或解析不了，经 live 分组列举到、读回的是终态，
    不在处置范围里，与给出它时得已结束是同一条判断；--json 以退出码 0 结束、标准错误为空，整份文档的 runs 为空；不比对报告前缀，记录
    不变。"""
    _finished_with_a_damaged_rest(cloud, damage)
    before = cloud.item(R5)
    got = cli_exit(["settle-runs", *CLOUD, "--json"])
    assert (got.code, json_doc(got.out), got.err) == (0, _cloud_settle_document([]), "")
    assert (typed(cloud.item(R5)), cloud.lam.calls) == (typed(before), [])


# 不给 run 标识时的 run 级状态为 "cancelled"（不是认得的取值）的 STATE：(状态分组, 是否出现在 runs 里)
_CANCELLED_IN_A_GROUP = {"live-group": ("live", True), "aborted-group": ("aborted", False)}


@pytest.mark.parametrize("group", list(_CANCELLED_IN_A_GROUP))
def test_cloud_settle_runs_without_a_run_id_lists_a_cancelled_run_only_from_the_live_group(group, cloud):
    """不给 run 标识：run 级状态为 "cancelled" 的 STATE 只在状态分组为 live 时列举到，原因是 unreadable；状态分组是终态值 "aborted" 时
    不列举、不出现。--json 以退出码 0 结束、标准错误为空，整份文档的 runs 只含出现的那一项；不比对报告前缀，记录不变。"""
    status_group, listed = _CANCELLED_IN_A_GROUP[group]
    cloud.run(R5, PAST)
    cloud.table.put_item(Item={**cloud.item(R5), "status": "cancelled", "status_group": status_group})
    before = cloud.item(R5)
    got = cli_exit(["settle-runs", *CLOUD, "--json"])
    runs = [{"run_id": R5, "outcome": "skipped", "reason": "unreadable"}] if listed else []
    assert (got.code, json_doc(got.out), got.err) == (0, _cloud_settle_document(runs), "")
    assert (typed(cloud.item(R5)), cloud.lam.calls) == (typed(before), [])


@pytest.mark.parametrize("finished", [True, False], ids=["finished", "unfinished"])
def test_cloud_settle_runs_whose_jobs_object_is_gone_decides_a_damaged_run_by_its_run_status(finished, cloud,
                                                                                            monkeypatch):
    """读提交记录本身失败（提交记录里的 jobs 对象已被删去），STATE 里 job a 的状态为 queued（ADR 0054 决策八「处置的次序」）：STATE 已
    结束（aborted）时 settle-runs R5 --json 以退出码 0 结束、标准错误为空，它的原因是 already_finished；STATE 未结束（running）时
    settle-runs R5 按读写记录失败以退出码 2 结束、标准输出为空，标准错误说取不到 job 列表（带它的位置）、没有改动任何记录、请检查凭证、
    权限与 region，权限无误时可能是提交记录已不完整。两种都只读一次 STATE、不发写请求，记录不变。"""
    cloud.run(R5, PAST)
    if finished:
        assert cloud.writer.end_run(R5, RUN_ENDINGS["settle-past-deadline"], ended_at="t") is True
    cloud.table.update_item(Key={"run_id": R5, "item_type": "STATE"}, UpdateExpression="SET #j.a.#s = :v",
                            ExpressionAttributeNames={"#j": "jobs", "#s": "status"}, ExpressionAttributeValues={":v": "queued"})
    jobs_key = _jobs_key(R5)
    cloud.s3.delete_object(Bucket=BUCKET, Key=jobs_key)
    before = cloud.item(R5)
    requests = aws_requests(monkeypatch)
    got = cli_exit(["settle-runs", R5, *CLOUD, *(["--json"] if finished else [])])
    sent = list(requests)
    if finished:
        runs = [{"run_id": R5, "outcome": "skipped", "reason": "already_finished"}]
        assert (got.code, json_doc(got.out), got.err) == (0, _cloud_settle_document(runs), "")
    else:
        assert got == Exit(2, "", f"读写 run {R5} 的记录失败：取不到这个 run 的提交记录里的 job 列表（s3://{BUCKET}/{jobs_key}）。"
                                  f"没有改动任何记录；请检查凭证、权限与 region 后重新执行；权限无误时，可能是这个 run 的提交记录已不完整。\n")
    assert sent == _given_run_reads(jobs_key)
    assert (typed(cloud.item(R5)), cloud.lam.calls) == (typed(before), [])


@pytest.mark.parametrize("machine", [False, True], ids=["text", "json"])
@pytest.mark.parametrize("damage", list(_REST_DAMAGE))
def test_cloud_status_wait_on_a_finished_run_whose_rest_cannot_be_parsed_shows_it_like_status(damage, machine, cloud,
                                                                                             monkeypatch):
    """run 级状态已是终态（aborted）、其余部分解析不了：等待中的 status --wait（人读与 --json）不等待、不比对报告前缀（不读推进 Lambda
    的配置），处置读一次 STATE、给出已结束，随后照不带 --wait 的 status 的规则显示（ADR 0054 决策八「等待中的 status --wait」）：完整的
    运行态读不出，以退出码 2 结束、标准输出为空，标准错误只有运行态读不出的那一句，括号里是完整解析说读不出的那一项（jobs 缺失或不是
    Map 时是公共部分对 jobs 读不出的那一句），不带解释器的报错原文；不带 --wait 的 status 与 explain 对同一记录给出同样的三项。不发写
    请求，记录不变。"""
    _finished_with_a_damaged_rest(cloud, damage, live=False)
    before, jobs_key = cloud.item(R5), _jobs_key(R5)
    monkeypatch.setattr(time, "sleep", lambda s: pytest.fail("已结束的 run 不等待"))
    requests = aws_requests(monkeypatch)
    json_flag = ["--json"] if machine else []
    expected = Exit(2, "", _cannot_show(_REST_DAMAGE_WHY[damage]))
    assert cli_exit(["status", R5, *CLOUD, "--wait", *json_flag]) == expected
    assert list(requests) == [*_given_run_reads(jobs_key), *_shown_reads()]
    assert cli_exit(["status", R5, *CLOUD, *json_flag]) == expected
    assert cli_exit(["explain", R5, *CLOUD]) == expected
    assert (typed(cloud.item(R5)), cloud.lam.calls) == (typed(before), [])


def _damaged_just_before_the_end_write(cloud, monkeypatch) -> list:
    """钩在结束写入口上（处置读运行态之后、结束写之前）：第一次结束写之前把 R5 的 STATE 改成 run 级状态已是终态（aborted）、其余部分
    解析不了（没有 jobs）的条目，再交给真实的结束写；返回（改后的条目, 那一刻已有的 GetFunction 调用）各一项（改过之后才有一项）。改后的
    条目在装上钩子时按当时的 STATE 算好，钩子只发一次 PutItem。"""
    from gherkai_core.adapters.run_store.ddb import DynamoDBRunStore

    item = cloud.item(R5)
    item.pop("jobs")
    item.update(status="aborted", status_group="aborted")
    real_end_run = DynamoDBRunStore.end_run
    damaged: list = []

    def end_run(self, run_id, ending, *, ended_at):
        if not damaged:
            cloud.table.put_item(Item=item)
            damaged.append((item, list(cloud.lam.calls)))
        return real_end_run(self, run_id, ending, ended_at=ended_at)

    monkeypatch.setattr(DynamoDBRunStore, "end_run", end_run)
    return damaged


def test_cloud_settle_runs_finds_a_run_ended_with_a_damaged_rest_before_its_end_write_already_finished(cloud,
                                                                                                     monkeypatch):
    """处置读运行态之后、结束写之前，别处把这个 run 记为已结束、记录随后被改坏（run 级状态为 aborted，没有 jobs）：结束写按已结束写不成、
    不改记录，重读按 run 级状态读出已结束（ADR 0054 决策六末条）。settle-runs R5 --json 以退出码 0 结束、标准错误为空，它的原因是
    already_finished；结束写在报告前缀比对过之后（两个推进 Lambda 各一次 GetFunction）；STATE 是改后的那条，没有生成报告。交错用钩子
    固定在结束写入口上。"""
    cloud.run(R5, PAST)
    damaged = _damaged_just_before_the_end_write(cloud, monkeypatch)
    got = cli_exit(["settle-runs", R5, *CLOUD, "--json"])
    runs = [{"run_id": R5, "outcome": "skipped", "reason": "already_finished"}]
    assert (got.code, json_doc(got.out), got.err) == (0, _cloud_settle_document(runs), "")
    [(item, compared)] = damaged
    assert (typed(cloud.item(R5)), compared, cloud.reports(R5)) == (typed(item), [KICKER, RECONCILER], [])


@pytest.mark.parametrize("machine", [False, True], ids=["text", "json"])
def test_cloud_status_wait_finds_a_run_ended_with_a_damaged_rest_before_its_end_write_already_finished(machine, cloud,
                                                                                                     monkeypatch):
    """等待中的 status --wait（人读与 --json）在同一交错下：第一次处置只判定，比对报告前缀（两个推进 Lambda 各一次 GetFunction）之后才到
    结束写；这次处置给出已结束（结束写写不成之后重读一次 STATE），随后照不带 --wait 的 status 的规则显示，即读提交记录的头与 STATE 各一次。
    完整的运行态读不出，所以以退出码 2 结束、标准输出为空，标准错误只有运行态读不出的那一句（括号里是 job 清单的那一句），不说本命令把它
    记为已结束；STATE 是改后的那条，没有生成报告；随后不带 --wait 的 status 给出同样的三项。"""
    cloud.run(R5, PAST)
    jobs_key = _jobs_key(R5)
    damaged = _damaged_just_before_the_end_write(cloud, monkeypatch)
    monkeypatch.setattr(time, "sleep", lambda s: pytest.fail("已结束的 run 不等待"))
    json_flag = ["--json"] if machine else []
    expected = Exit(2, "", _cannot_show("job 清单缺失或形态不对"))
    requests = aws_requests(monkeypatch)
    assert cli_exit(["status", R5, *CLOUD, "--wait", *json_flag]) == expected
    sent = list(requests)
    [(item, compared)] = damaged
    assert sent == [
        *_given_run_reads(jobs_key),  # 读数据版本；第一次处置（只判定）读提交记录与 STATE
        *_given_run_reads(jobs_key)[1:],  # 比对报告前缀之后的处置再读提交记录与 STATE
        AwsRequest("dynamodb", "PutItem", {"TableName": TABLE, "Item": item}),  # 钩子写下改后的条目
        _state_read(),  # 结束写读到已结束，不写
        _state_read(),  # 结束写写不成之后的重读，按 run 级状态得已结束
        *_shown_reads()]
    assert (typed(cloud.item(R5)), compared, cloud.reports(R5), cloud.lam.calls) == (typed(item), [KICKER, RECONCILER], [],
                                                                                       [KICKER, RECONCILER])
    assert cli_exit(["status", R5, *CLOUD, *json_flag]) == expected


def test_cloud_settle_runs_whose_end_write_found_no_state_and_then_an_unreadable_one_says_unreadable(cloud,
                                                                                                   monkeypatch):
    """结束写没有写成（结束写之前 STATE 被删去），重读之前这个名字下出现一条 run 未结束（running）、jobs 为字符串「坏了」的 STATE：
    settle-runs R5 --json 以退出码 0 结束、标准错误为空，它的原因是 unreadable，不当作已结束，也不当作这个名字下已没有 run；STATE 保持
    那条读不出的，没有生成报告。交错用钩子固定在结束写入口上。"""
    from gherkai_core.adapters.run_store.ddb import DynamoDBRunStore

    cloud.run(R5, PAST)
    key = {"run_id": R5, "item_type": "STATE"}
    unreadable = {**key, "status": "running", "status_group": "live", "jobs": "坏了"}
    real_end_run = DynamoDBRunStore.end_run

    def end_run(self, run_id, ending, *, ended_at):
        cloud.table.delete_item(Key=key)
        written = real_end_run(self, run_id, ending, ended_at=ended_at)
        cloud.table.put_item(Item=unreadable)
        return written

    monkeypatch.setattr(DynamoDBRunStore, "end_run", end_run)
    got = cli_exit(["settle-runs", R5, *CLOUD, "--json"])
    runs = [{"run_id": R5, "outcome": "skipped", "reason": "unreadable"}]
    assert (got.code, json_doc(got.out), got.err) == (0, _cloud_settle_document(runs), "")
    assert (typed(cloud.item(R5)), cloud.reports(R5)) == (typed(unreadable), [])


# 结束写之前把未结束的 run 的 STATE 改成公共部分读不出的几种改法（run 级状态照旧未结束）：(更新表达式, 属性名占位, 取值)
_UNREADABLE_BEFORE_THE_END_WRITE = {
    "write-seq-not-an-integer": ("SET write_seq = :v", None, {":v": "x"}),
    "jobs-not-a-container": ("SET #j = :v", {"#j": "jobs"}, {":v": "坏了"}),
    "job-status-unknown": ("SET #j.a.#s = :v", {"#j": "jobs", "#s": "status"}, {":v": "queued"}),
}
# 上面几种改法下括号里的那一句：读不出的那一项与实际的情形（值在而形态不对、不是认得的取值，不只说缺失）
_UNREADABLE_BEFORE_THE_END_WRITE_WHY = {
    "write-seq-not-an-integer": "写入序号不是整数",
    "jobs-not-a-container": "job 清单缺失或形态不对",
    "job-status-unknown": "某个 job 的状态缺失或不是认得的状态值",
}


@pytest.mark.parametrize("entry", ["status-wait", "settle-runs"])
@pytest.mark.parametrize("damage", list(_UNREADABLE_BEFORE_THE_END_WRITE))
def test_cloud_run_made_unreadable_just_before_its_end_write_is_said_alike_by_status_wait_and_status(damage, entry, cloud,
                                                                                                    monkeypatch):
    """处置读运行态之后、结束写之前，STATE 被改成 run 未结束而公共部分读不出：结束写按读不出不写。等待中的 status --wait 以退出码 2
    结束，说明与随后不带 --wait 的 status 逐字相同（ADR 0054 决策八「等待中的 status --wait」），与本机同一种情形的说法一致、不带只给
    后端日志用的那一句；settle-runs 给出 unreadable；记录不变。交错用钩子固定在结束写入口上。"""
    from gherkai_core.adapters.run_store.ddb import DynamoDBRunStore

    cloud.run(R5, PAST)
    real_end_run = DynamoDBRunStore.end_run
    damaged: list = []

    def end_run(self, run_id, ending, *, ended_at):
        if not damaged:
            expr, names, values = _UNREADABLE_BEFORE_THE_END_WRITE[damage]
            cloud.table.update_item(Key={"run_id": run_id, "item_type": "STATE"}, UpdateExpression=expr,
                                    ExpressionAttributeValues=values, **({"ExpressionAttributeNames": names} if names else {}))
            damaged.append(cloud.item(run_id))
        return real_end_run(self, run_id, ending, ended_at=ended_at)

    monkeypatch.setattr(DynamoDBRunStore, "end_run", end_run)
    monkeypatch.setattr(time, "sleep", lambda s: pytest.fail("运行态读不出的 run 不等待"))
    if entry == "status-wait":
        waited = cli_exit(["status", R5, *CLOUD, "--wait"])
        shown = cli_exit(["status", R5, *CLOUD])
        said = Exit(2, "", _cannot_show(_UNREADABLE_BEFORE_THE_END_WRITE_WHY[damage]))
        assert (waited, shown) == (said, said)
    else:
        got = cli_exit(["settle-runs", R5, *CLOUD, "--json"])
        runs = [{"run_id": R5, "outcome": "skipped", "reason": "unreadable"}]
        assert (got.code, json_doc(got.out), got.err) == (0, _cloud_settle_document(runs), "")
    # 改过一次，之后记录不变
    assert (typed([cloud.item(R5)]), cloud.reports(R5)) == (typed(damaged), [])


def test_cloud_commands_say_the_same_about_an_unfinished_run_whose_common_part_cannot_be_read(cloud, monkeypatch):
    """未结束的 run 的写入序号不是整数（公共部分读不出，本格式解析得了也一样）：不带 --wait 的 status（人读与 --json）、等待中的 --wait
    与 explain 都以退出码 2 结束、标准输出为空，标准错误是运行态读不出的同一句，括号里是写入序号的那一句（ADR 0054 决策八「等待中的
    status --wait」：说明与不带 --wait 的 status 相同）；settle-runs R5 --json 以退出码 0 结束、标准错误为空，给出 unreadable，这次处置只读
    一次 STATE、不发写请求；都不改动记录。"""
    cloud.run(R5, PAST)
    cloud.table.update_item(Key={"run_id": R5, "item_type": "STATE"}, UpdateExpression="SET write_seq = :v",
                            ExpressionAttributeValues={":v": "x"})
    before = cloud.item(R5)
    monkeypatch.setattr(time, "sleep", lambda s: pytest.fail("运行态读不出的 run 不等待"))
    for argv in (["status", R5], ["status", R5, "--json"], ["status", R5, "--wait"], ["explain", R5]):
        assert cli_exit([*argv, *CLOUD]) == Exit(2, "", _cannot_show("写入序号不是整数")), argv
    jobs_key = _jobs_key(R5)
    requests = aws_requests(monkeypatch)
    got = cli_exit(["settle-runs", R5, *CLOUD, "--json"])
    sent = list(requests)
    runs = [{"run_id": R5, "outcome": "skipped", "reason": "unreadable"}]
    assert (got.code, json_doc(got.out), got.err, sent) == (0, _cloud_settle_document(runs), "", _given_run_reads(jobs_key))
    assert (typed(cloud.item(R5)), cloud.lam.calls) == (typed(before), [])


@pytest.mark.parametrize("command", _DISPLAY_COMMANDS, ids=_DISPLAY_IDS)
def test_cloud_display_commands_say_the_common_part_sentence_for_an_unfinished_job_status_they_do_not_know(command, cloud,
                                                                                                         monkeypatch):
    """未结束（running）的 STATE 在命令开始之前已把 job a 的状态改成 "queued"（不是认得的状态值，公共部分读不出）：不带 --wait 的
    status（人读与 --json）、等待中的 status --wait（人读与 --json）与 explain 都以退出码 2 结束、标准输出为空，标准错误是运行态读不出的
    那一句，括号里是公共部分对 job 状态读不出的那一句；不比对报告前缀，记录不变。"""
    cloud.run(R5, PAST)
    cloud.table.update_item(Key={"run_id": R5, "item_type": "STATE"}, UpdateExpression="SET #j.a.#s = :v",
                            ExpressionAttributeNames={"#j": "jobs", "#s": "status"}, ExpressionAttributeValues={":v": "queued"})
    before = cloud.item(R5)
    monkeypatch.setattr(time, "sleep", lambda s: pytest.fail("运行态读不出的 run 不等待"))
    argv = [command[0], R5, *command[1:], *CLOUD]
    assert cli_exit(argv) == Exit(2, "", _cannot_show("某个 job 的状态缺失或不是认得的状态值"))
    assert (typed(cloud.item(R5)), cloud.lam.calls) == (typed(before), [])


def test_cloud_status_wait_jobs_object_that_cannot_be_fetched_is_a_record_failure(cloud, monkeypatch):
    """处置时取不到 jobs 对象：按读写记录失败以 2 结束，说明本命令没有把它记为已结束，凭证与权限那一句之后补半句；不改动记录。键已被删去
    （有列举权限时得到「键不存在」）与得到拒绝访问（没有列举权限时缺键得到的就是它）给出同一句，不随部署方授没授列举权限而变。"""
    from botocore.exceptions import ClientError

    cloud.run(R5, PAST)
    key = _jobs_key(R5)
    ref = f"s3://{BUCKET}/{key}"
    expected = (f"读写 run {R5} 的记录失败：取不到这个 run 的提交记录里的 job 列表（{ref}）。本命令没有把它记为已结束；"
                "请检查凭证、权限与 region 后重新执行；权限无误时，可能是这个 run 的提交记录已不完整。")
    before = cloud.item(R5)
    real_client = compose._make_s3_client

    def denied_client(*, region, profile):
        client = real_client(region=region, profile=profile)

        def get_object(**kw):
            raise ClientError({"Error": {"Code": "AccessDenied", "Message": "Access Denied"}}, "GetObject")

        client.get_object = get_object
        return client

    monkeypatch.setattr(compose, "_make_s3_client", denied_client)
    assert _main("status", R5, *CLOUD, "--wait") == Exit(2, "", expected + "\n")
    monkeypatch.setattr(compose, "_make_s3_client", real_client)
    cloud.s3.delete_object(Bucket=BUCKET, Key=key)
    assert _main("status", R5, *CLOUD, "--wait") == Exit(2, "", expected + "\n")
    assert typed(cloud.item(R5)) == typed(before)


def test_cloud_explain_reads_the_jobs_object_and_lists_the_jobs_a_settle_ended(cloud, monkeypatch):
    """`explain --backend cloud` 经生产的 DynamoDBRunStore 读整份运行定义，按头里的地址对 `definitions/` 下的 jobs 对象发一次 GetObject
    （ADR 0042 决策四「数据来源」段）：settle-runs 结束的 run 里 a（执行中、记 aborted）与 b（没有启动、记 skipped）都没有判定明细，
    以 job 定义为骨架列出，状态与说明取运行态。b 没有认领时刻：不补取，文本不指去看 worker 日志。"""
    from gherkai_core.model import JobState

    cloud.run(R5, PAST)
    # a 在执行中记下过会话标识：被处置记为 aborted 之后，骨架里的会话标识取运行态
    assert cloud.writer.update_job_state(R5, JobState("a", Status.RUNNING, session_id="sess-a",
                                                      claimed_at=instant_to_iso(NOW))) is True
    got = _main("settle-runs", R5, *CLOUD)
    assert (got.code, parse_output(got.out), got.err) == (
        0, [Table(["run_id", "处置", "原因"], [[R5, "已记为已结束", "已超过允许运行的时间"]])], "")
    gets: list[str] = []
    real_client = compose._make_s3_client

    def recording_client(*, region, profile):
        client = real_client(region=region, profile=profile)
        real_get = client.get_object

        def get_object(**kw):
            gets.append(kw["Key"])
            return real_get(**kw)

        client.get_object = get_object
        return client

    monkeypatch.setattr(compose, "_make_s3_client", recording_client)
    got = _main("explain", R5, *CLOUD, "--json")
    assert gets == [_jobs_key(R5)], gets

    def scope(sid: str, status: str, message: str, session_id, aborted_hint) -> dict:
        """没有判定明细的 job：以 job 定义为骨架，唯一的 step 没有记录。"""
        return {"scope_id": sid, "engine": "midscene", "status": status, "error_type": None, "message": message,
                "session_id": session_id, "report_refs": [], "aborted_hint": aborted_hint, "has_step_records": False,
                "recovered_steps": 0, "scenarios": [{"scenario_id": f"{sid}:1", "name": "sc", "status": None, "unfinished": False, "steps": [
                    {"index": 0, "keyword": "Given", "text": "x", "status": None, "votes": None, "error_type": None, "message": None,
                     "shortcircuited": False, "duration_ms": None, "report_refs": [], "record_missing": True, "record_source": None,
                     "evidence": None, "evidence_missing": "no_ref"}]}]}

    # 认领过的 a 要补取；这个后端没有 events 表，原因写进 aborted_hint。没有认领时刻的 b 不补取
    recovery = ("无法从事件流补取本 job 已执行 step 的记录、证据与会话记录：云端事件流记录读取失败（events 表 gherkai-events 不可达或缺读权限）："
                "An error occurred (ResourceNotFoundException) when calling the Query operation: Requested resource not found。"
                "排除网络、凭证与权限问题之后重新执行 explain")
    a_message = "这个 run 已超过允许运行的时间，job 没有结果（已记为已结束）"
    b_message = "这个 run 已超过允许运行的时间，job 没有启动（已记为已结束）"
    assert (got.code, json_doc(got.out), got.err) == (0, {"run_id": R5, "status": "aborted", "scopes": [
        scope("a", "aborted", a_message, "sess-a", recovery), scope("b", "skipped", b_message, None, None)]}, "")
    got = _main("explain", R5, *CLOUD)
    assert (got.code, parse_output(got.out), got.err) == (0, [Tree([
        (0, f"run {R5}  status=aborted"),
        (1, "scope a  engine=midscene  status=aborted  session=sess-a"),
        (2, f"判定：aborted  ({a_message})"),
        (2, "诊断细节见 worker 日志"),
        (2, recovery),
        (2, "scenario a:1  sc  无记录（未执行或未上报）"),
        (3, "step 0  Given x  无记录（未执行或未上报）"),
        (1, "scope b  engine=midscene  status=skipped"),
        (2, f"判定：skipped  ({b_message})"),
        (2, "scenario b:1  sc  无记录（未执行或未上报）"),
        (3, "step 0  Given x  无记录（未执行或未上报）"),
    ])], "")


def test_cloud_explain_exits_2_when_the_run_state_is_there_and_the_submission_record_is_not(cloud):
    """运行态在而提交记录（META 条目）已不在：读不到任何 job 定义，explain 以退出码 2 结束、stdout 为空，不显示半份结果；说明给出只查看
    这个 run 的 status 整条命令，带云端的定位参数（ADR 0042 决策四「数据来源」段）。"""
    cloud.run(R5, PAST)
    got = _main("settle-runs", R5, *CLOUD)
    assert (got.code, parse_output(got.out), got.err) == (
        0, [Table(["run_id", "处置", "原因"], [[R5, "已记为已结束", "已超过允许运行的时间"]])], "")
    cloud.table.delete_item(Key={"run_id": R5, "item_type": "META"})
    assert cloud.item(R5) is not None  # 运行态仍在
    for flags in ((), ("--json",)):
        assert _main("explain", R5, *CLOUD, *flags) == Exit(2, "", (
            f"run {R5} 的提交记录不存在，读不到它的 job 定义，本命令不能显示它；"
            f"只查看它现在的状态可用 gherkai status {R5} --backend cloud --prefix {PREFIX} --region us-east-1 --report-dir reports。\n")), flags


@pytest.mark.parametrize("view", [["explain"], ["explain", "--json"], ["status"]], ids=["explain", "explain-json", "status"])
@pytest.mark.parametrize("value", [..., None, "2", 2.0, True], ids=["absent", "null", "a-string", "a-float", "a-bool"])
def test_cloud_explain_of_a_definition_whose_worker_protocol_version_is_malformed_exits_2(value, view, cloud):
    """云端一个未结束的 run（job a 执行中、b 待执行，期限在一天之后），META 的 meta_json 里 worker_protocol_version 缺键、为 null、"2"、
    2.0 或 true（ADR 0037 决策 7 总则 1、「查看与处置的出口」）：explain 读整份运行定义时认出这个定义违约，人读与 --json 都以退出码 2
    结束、标准输出为空，标准错误恰是这条提交记录读不出的那一句（与本机同一句），不按协议版本不同处理；只读头的 status 不读它，照常显示：
    退出码 0、标准错误为空，标准输出是 run 的状态行与各 job 的表。执行之后这个 run 的 META、STATE 条目（按值连同类型比）与 jobs 对象
    （字节）都与执行之前相同。期望值照 ADR 手写。"""
    cloud.run(R5, FUTURE)
    head = cloud.item(R5, "META")
    meta = json.loads(head["meta_json"])
    if value is ...:
        del meta["worker_protocol_version"]
    else:
        meta["worker_protocol_version"] = value
    head["meta_json"] = json.dumps(meta, ensure_ascii=False)
    cloud.table.put_item(Item=head)

    def records() -> dict:
        jobs = cloud.s3.get_object(Bucket=BUCKET, Key=_jobs_key(R5))["Body"].read()
        return {**_records(cloud, R5), "jobs": jobs}

    before = records()
    got = cli_exit([view[0], R5, *CLOUD, *view[1:]])
    if view[0] == "explain":
        assert got == Exit(2, "", f"run {R5} 的提交记录不完整或形态不对，本命令不能显示它。\n")
    else:
        assert (got.code, parse_output(got.out), got.err) == (
            0, [f"run {R5}: running", Table(["scope_id", "状态", "session"], [["a", "running", "-"], ["b", "pending", "-"]])], "")
    assert typed(records()) == typed(before)


@pytest.mark.parametrize("read", ["peek_definition_header", "read_head", "load_run_state"])
def test_cloud_explain_says_the_same_thing_about_an_aws_error_on_any_read_of_the_runs_table(read, cloud, monkeypatch):
    """explain 在 runs 表上的几次读（只取头、读整份运行定义时读头、读运行态）得到同一种 AWS 错误：都以退出码 2 结束、同一句说明，不随
    出错的是哪一次读而变；取 jobs 对象失败另是处置方的那一句（见上一条）。"""
    from botocore.exceptions import ClientError

    from gherkai_core.adapters.run_store.ddb import DynamoDBRunStore

    cloud.run(R5, PAST)

    def denied(self, run_id):
        raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": "denied"}}, "GetItem")

    monkeypatch.setattr(DynamoDBRunStore, read, denied)
    assert _main("explain", R5, *CLOUD, "--json") == Exit(2, "", (
        "explain --backend cloud 云端不可达（表/凭证/region）：An error occurred (AccessDeniedException) when calling the GetItem "
        "operation: denied\n"))


@pytest.mark.parametrize("how", ["denied", "deleted"])
def test_cloud_explain_exits_2_without_the_jobs_object(how, cloud, monkeypatch):
    """取不到 jobs 对象（得到拒绝访问，或键已被删去而得到「键不存在」）：explain 以退出码 2 结束、stdout 为空，不显示半份结果；说明与
    处置方取不到它时同一句的原错误与怎么办，不随部署方授没授列举权限而变（ADR 0030 决定六「jobs 对象取不到时」一项）。"""
    from botocore.exceptions import ClientError

    cloud.run(R5, PAST)
    got = _main("settle-runs", R5, *CLOUD)
    assert (got.code, parse_output(got.out), got.err) == (
        0, [Table(["run_id", "处置", "原因"], [[R5, "已记为已结束", "已超过允许运行的时间"]])], "")
    key = _jobs_key(R5)
    if how == "deleted":
        cloud.s3.delete_object(Bucket=BUCKET, Key=key)
    else:
        real_client = compose._make_s3_client

        def denied_client(*, region, profile):
            client = real_client(region=region, profile=profile)

            def get_object(**kw):
                raise ClientError({"Error": {"Code": "AccessDenied", "Message": "Access Denied"}}, "GetObject")

            client.get_object = get_object
            return client

        monkeypatch.setattr(compose, "_make_s3_client", denied_client)
    assert _main("explain", R5, *CLOUD, "--json") == Exit(2, "", (
        f"读取 run {R5} 的记录失败：取不到这个 run 的提交记录里的 job 列表（s3://{BUCKET}/{key}）。本命令不能显示它；"
        "请检查凭证、权限与 region 后重新执行；权限无误时，可能是这个 run 的提交记录已不完整。\n"))


@pytest.mark.parametrize("case", [*NON_STANDARD_META_JSON, "byte-order-mark"])
def test_cloud_explain_of_a_jobs_object_that_is_not_standard_json_says_the_record_is_malformed(case, cloud):
    """提交记录的 jobs 对象在产物桶里、正文按标准 JSON 读不成（在不认识的位置接上一段，job 列表本身完好；或正文开头带 BOM，按 UTF-8 严格
    解码之后 BOM 留在文本里）：explain 与 explain --json 经生产的读法从 moto 的桶里取到它，与提交记录形态不对同一句，以退出码 2 结束、
    标准输出为空；记录不变。"""
    cloud.run(R5, PAST, claim=())
    assert cloud.writer.end_run(R5, RUN_ENDINGS["interrupt"], ended_at="t") is True
    key = _jobs_key(R5)
    body = cloud.s3.get_object(Bucket=BUCKET, Key=key)["Body"].read().decode("utf-8")
    # 建 run 写下的整份 jobs 对象：a、b 两个 job 对象的数组，以「}]」结尾
    assert body == "[" + ", ".join(
        f'{{"scope_id": "{sid}", "scope_name": "{sid}", "engine": "midscene", "scenarios": [{{"id": "{sid}:1", "name": "sc", '
        '"steps": [{"index": 0, "keyword": "Given", "text": "x"}]}], "assertion_votes": 1, "timeout_s": 300.0, '
        '"target": {"device": "desktop", "ui_kind": "web"}, "device_request": null}' for sid in "ab") + "]"
    # job 列表是数组：接成一个新元素会让读出的列表多一项，所以接在最后一个 job 对象里（不认识的键，读法忽略它）
    tampered = "\ufeff" + body if case == "byte-order-mark" else body[:-2] + NON_STANDARD_META_JSON[case] + "}]"
    cloud.s3.put_object(Bucket=BUCKET, Key=key, Body=tampered.encode("utf-8"))
    before = {kind: cloud.item(R5, kind) for kind in ("META", "STATE")}
    for flags in ((), ("--json",)):
        assert _main("explain", R5, *CLOUD, *flags) == (
            2, "", f"run {R5} 的提交记录不完整或形态不对，本命令不能显示它。\n"), flags
    assert {kind: cloud.item(R5, kind) for kind in ("META", "STATE")} == before


def _explain_only_b() -> dict:
    """R5 的 a、b 都以 failed 的判定明细结束时，explain R5 b --json 的整份文档：只含 b，取自 b 的那一份明细。"""
    return {"run_id": R5, "status": "failed", "scopes": [
        {"scope_id": "b", "engine": "midscene", "status": "failed", "error_type": None, "message": None, "session_id": None,
         "report_refs": [], "aborted_hint": None, "has_step_records": True, "recovered_steps": 0, "scenarios": [
             {"scenario_id": "b:1", "name": "sc", "status": "failed", "unfinished": False, "steps": [
                 {"index": 0, "keyword": "Given", "text": "x", "status": "failed", "votes": None, "error_type": None, "message": None,
                  "shortcircuited": False, "duration_ms": None, "report_refs": [], "record_missing": False,
                  "record_source": "verdict", "evidence": None, "evidence_missing": "no_ref"}]}]}]}


@pytest.mark.parametrize("case", list(NON_STANDARD_DETAIL))
def test_cloud_explain_of_a_detail_that_is_not_standard_json_says_so_through_the_real_result_store(case, cloud):
    """被点名的判定明细在产物桶里、正文按标准 JSON 读不成（在末尾接上一个不认识的键；或开头带 BOM，与本机同一份输入、同一个结论）：explain
    经生产的 `S3ResultStore` 从 moto 的桶里取到这一份，与解析不了的明细同一句；人读与 --json 都以退出码 2 结束、标准输出为空。没受影响的 b
    照常可读。"""
    from gherkai_core.adapters.result_store.s3 import S3ResultStore
    from gherkai_core.run_status import CommitOutcome

    cloud.run(R5, FUTURE, claim=("a", "b"))
    store = S3ResultStore(cloud.s3, BUCKET, "reports/")
    ids = {sid: f"{sid}0123456789abcde" for sid in ("a", "b")}
    for sid, rid in ids.items():
        store.save_job_result(R5, rid, _failed_detail(_job(sid)))
    assert cloud.writer.commit_job_states(R5, [JobState(sid, Status.FAILED, result_id=rid) for sid, rid in ids.items()],
                                          ended_at="t9") == CommitOutcome.ENDED_RUN
    key = f"reports/{R5}/jobs/{ids['a']}.json"
    text = cloud.s3.get_object(Bucket=BUCKET, Key=key)["Body"].read().decode("utf-8").rstrip()
    cloud.s3.put_object(Bucket=BUCKET, Key=key, Body=NON_STANDARD_DETAIL[case](text).encode("utf-8"))
    told = (f"run {R5} 中 job a 的判定明细读不出：内容不完整或形态不对。"
            "这个 job 的状态仍可用 status 查看；要看它的判定明细，需要重新执行。\n")
    for flags in ((), ("a",), ("--json",), ("a", "--json")):
        assert _main("explain", R5, *flags, *CLOUD) == Exit(2, "", told), flags
    got = _main("explain", R5, "b", *CLOUD, "--json")
    assert (got.code, json_doc(got.out), got.err) == (0, _explain_only_b(), "")


@pytest.mark.parametrize("tamper", _DETAIL_TAMPERS, ids=lambda t: t.__name__.removeprefix("_tamper_"))
def test_cloud_explain_of_a_detail_that_is_there_but_cannot_be_parsed_says_so_through_the_real_result_store(tamper, cloud):
    """被点名的判定明细在产物桶里、内容解析不了（判定轴上的键缺席或取值在封闭集合之外，ADR 0037 决策 7「读的一方」）：explain 经生产的
    `S3ResultStore` 从 moto 的桶里取到这一份，说它内容不完整或形态不对，不说它不在存放处、可能已被删除；explain、explain a、explain
    --json、explain a --json 都以退出码 2 结束、标准输出为空、整个标准错误恰是点名这个 job 的那一句（ADR 0041 决策七「不合约定的
    记录」①），出口经 `cli_exit` 取，含真实进程里写到标准错误的 WARNING 日志行。没受影响的 b 照常可读：explain b --json 的文档按值
    连同类型比。期望的整句照 ADR 手写。"""
    from gherkai_core.adapters.result_store.s3 import S3ResultStore
    from gherkai_core.run_status import CommitOutcome

    cloud.run(R5, FUTURE, claim=("a", "b"))
    store = S3ResultStore(cloud.s3, BUCKET, "reports/")
    ids = {sid: f"{sid}0123456789abcde" for sid in ("a", "b")}
    for sid, rid in ids.items():
        store.save_job_result(R5, rid, _failed_detail(_job(sid)))
    assert cloud.writer.commit_job_states(R5, [JobState(sid, Status.FAILED, result_id=rid) for sid, rid in ids.items()],
                                          ended_at="t9") == CommitOutcome.ENDED_RUN
    key = f"reports/{R5}/jobs/{ids['a']}.json"
    d = json.loads(cloud.s3.get_object(Bucket=BUCKET, Key=key)["Body"].read())  # 确是生产的存储写下、按它的键取得到的那一份
    tamper(d)
    cloud.s3.put_object(Bucket=BUCKET, Key=key, Body=json.dumps(d, ensure_ascii=False).encode("utf-8"))
    told = (f"run {R5} 中 job a 的判定明细读不出：内容不完整或形态不对。"
            "这个 job 的状态仍可用 status 查看；要看它的判定明细，需要重新执行。\n")
    for flags in ((), ("a",), ("--json",), ("a", "--json")):
        assert _main("explain", R5, *flags, *CLOUD) == Exit(2, "", told), flags
    # 没受影响的 b 照常可读：以退出码 0 结束、标准错误为空，标准输出是只含 b 的整份结果，取自 b 的那一份明细
    got = cli_exit(["explain", R5, "b", *CLOUD, "--json"])
    assert (got.code, json_doc(got.out), got.err) == (0, _explain_only_b(), "")


@pytest.mark.parametrize("deleted", ["the-whole-run", "only-the-jobs-object"])
def test_cloud_status_wait_on_a_run_deleted_while_waiting(deleted, cloud, monkeypatch):
    """等待期间（第 2 次轮询之后）删去这个 run：头、运行态与 jobs 对象一起删去时是未找到 run；只删去 jobs 对象时是取不到 job 列表的读写
    记录失败（凭证与权限那一句加半句）。两者都以退出码 2 结束。"""
    cloud.run(R5, FUTURE)
    key = _jobs_key(R5)

    def delete(n):
        if n != 2:
            return
        if deleted == "the-whole-run":
            for kind in ("META", "STATE"):
                cloud.table.delete_item(Key={"run_id": R5, "item_type": kind})
        cloud.s3.delete_object(Bucket=BUCKET, Key=key)

    events = _no_sleep(monkeypatch, delete)
    got = _main("status", R5, *CLOUD, "--wait")
    if deleted == "the-whole-run":
        said = f"未找到 run：{R5}（--prefix、--region 与所用的 profile 是否与提交这个 run 的 submit 一致？）\n"
    else:
        said = (f"读写 run {R5} 的记录失败：取不到这个 run 的提交记录里的 job 列表（s3://{BUCKET}/{key}）。本命令没有把它记为已结束；"
                "请检查凭证、权限与 region 后重新执行；权限无误时，可能是这个 run 的提交记录已不完整。\n")
    # 两个轮询间隔之后的第三次处置遇到删去的记录
    assert (got, events) == (Exit(2, "", said), [(R5, True), *_CLOUD_INTERVAL, (R5, False), *_CLOUD_INTERVAL, (R5, False)])


def _interrupt_during(monkeypatch, owner, name: str) -> list[str]:
    """把模块 owner 上的一次云端读（name）换成：记下这时 SIGINT 的处理器，向本进程发一次真实的 SIGINT，再照常执行原来的读。返回按先后
    记下的各个处理器：绑定在对象上的方法写成「类名.方法名」，别的处理器写成它的 repr。"""
    real = getattr(owner, name)
    handlers: list[str] = []

    def read(*a, **kw):
        handler = signal.getsignal(signal.SIGINT)
        owner_of = getattr(handler, "__self__", None)
        handlers.append(repr(handler) if owner_of is None else f"{type(owner_of).__name__}.{handler.__name__}")
        signal.raise_signal(signal.SIGINT)
        return real(*a, **kw)

    monkeypatch.setattr(owner, name, read)
    return handlers


def test_cloud_status_wait_installs_the_interrupt_handler_before_any_cloud_read(cloud, monkeypatch):
    """开始时、先于任何云端读（第一件是比云端后端接口版本）装上只记标志的处理器：那时收到的 Ctrl-C 只被记下，第一次处置（只判定）之后
    看到，说明没有改动、可以再执行同一条命令接着等待，退出码 130，不打回溯。"""
    cloud.run(R5, FUTURE)
    before = cloud.item(R5)
    handlers = _interrupt_during(monkeypatch, data_versions, "read_backend_data_versions")
    settles = _spy_settles(monkeypatch)
    monkeypatch.setattr(time, "sleep", lambda s: pytest.fail("看到中断之后不再等待"))
    got = _main("status", R5, *CLOUD, "--wait")
    # 读了一次，那时已装上只记标志的处理器；只做了第一次处置（只判定）
    assert (handlers, settles) == (["_InterruptState.handler"], [(R5, True)])
    assert got == Exit(130, "", f"已停止等待，本命令没有改动 run {R5} 的记录；可以再执行同一条命令接着等待。\n")
    assert typed(cloud.item(R5)) == typed(before)


@pytest.mark.parametrize(("owner", "read"), [(data_versions, "read_backend_data_versions"), (compose, "check_run_list_index")],
                         ids=["data-versions", "list-index"])
def test_cloud_settle_runs_installs_the_interrupt_handler_before_any_cloud_read(owner, read, cloud, monkeypatch):
    """不给 run 标识的 settle-runs：比云端后端接口版本或核对索引期间收到的 Ctrl-C 只被记下（处理器先于这两步装上），列举之后看到，
    不处置列出的 run，先输出（没有处理任何 run），再说明没有改动任何记录，退出码 130，不打回溯。"""
    cloud.run(R5, PAST)
    before = cloud.item(R5)
    handlers = _interrupt_during(monkeypatch, owner, read)
    requests = aws_requests(monkeypatch)
    got = _main("settle-runs", *CLOUD, "--json")
    sent = list(requests)
    assert handlers == ["_InterruptState.handler"]   # 读了一次，那时已装上只记标志的处理器
    assert (got.code, json_doc(got.out), got.err) == (
        130, _cloud_settle_document([]), "已停止，没有改动任何记录；可以再执行同一条命令。\n")
    # 发出的请求到列举为止：读数据版本、核对索引，按状态分组索引查出未结束的 run、再批量读回它的 STATE 与 META（投影出列举用的各项）；
    # 之后看到中断，没有处置
    listed = ("run_id", "item_type", "status", "started_at", "ended_at", "high_water_mark", "message", "claim_count", "jobs",
              "detached", "write_seq", "schema_version", "cli_version", "deadline_at")
    assert sent == [
        AwsRequest("ssm", "GetParameter", {"Name": "/gherkai-backend/data-versions"}),
        AwsRequest("dynamodb", "DescribeTable", {"TableName": TABLE}),
        AwsRequest("dynamodb", "Query", {"TableName": TABLE, "IndexName": "status_group-run_id-index",
                                         "KeyConditionExpression": "#sg = :g", "ExpressionAttributeNames": {"#sg": "status_group"},
                                         "ExpressionAttributeValues": {":g": "live"}, "ScanIndexForward": False}),
        AwsRequest("dynamodb", "BatchGetItem", {"RequestItems": {TABLE: {
            "Keys": [{"run_id": R5, "item_type": "STATE"}, {"run_id": R5, "item_type": "META"}], "ConsistentRead": True,
            "ProjectionExpression": ", ".join(f"#a{i}" for i in range(len(listed))),
            "ExpressionAttributeNames": {f"#a{i}": name for i, name in enumerate(listed)}}}})]
    assert (typed(cloud.item(R5)), cloud.lam.calls) == (typed(before), [])


def test_cloud_status_wait_on_a_run_that_does_not_exist(cloud):
    assert _main("status", R5, *CLOUD, "--wait") == Exit(
        2, "", f"未找到 run：{R5}（--prefix、--region 与所用的 profile 是否与提交这个 run 的 submit 一致？）\n")


@pytest.mark.parametrize(("signum", "rc"), [(signal.SIGINT, 130), (signal.SIGTERM, 143)], ids=["SIGINT", "SIGTERM"])
def test_cloud_status_wait_interrupted_while_waiting_changes_nothing(signum, rc, cloud, monkeypatch):
    """等待的间隔里收到中断（真实的信号）：不再处置，说明没有改动、可以再执行同一条命令接着等待，退出码按信号取。"""
    cloud.run(R5, FUTURE)
    before = cloud.item(R5)
    events = _no_sleep(monkeypatch, lambda n: signal.raise_signal(signum))
    got = _main("status", R5, *CLOUD, "--wait")
    # 第一个轮询间隔的最后一段里收到信号：只等了这一个间隔，之后不再处置
    assert (got, events) == (Exit(rc, "", f"已停止等待，本命令没有改动 run {R5} 的记录；可以再执行同一条命令接着等待。\n"),
                             [(R5, True), *_CLOUD_INTERVAL])
    assert typed(cloud.item(R5)) == typed(before)


def test_cloud_status_wait_interrupted_during_its_settle_says_it_settled_with_a_cloud_command(cloud, monkeypatch):
    """处置中途收到 Ctrl-C：这次处置照样写成，之后不再显示，说明已记为已结束并给出带 --backend cloud --prefix、--region 与报告前缀的查看命令，130。"""
    cloud.run(R5, PAST)
    real = settle.settle_run

    def settle_run(target, run_id, *, clock, dry_run):
        if not dry_run:
            signal.raise_signal(signal.SIGINT)
        return real(target, run_id, clock=clock, dry_run=dry_run)

    monkeypatch.setattr(settle, "settle_run", settle_run)
    assert _main("status", R5, *CLOUD, "--wait") == Exit(130, "", (
        f"已停止：本命令已把 run {R5} 记为已结束，可用 gherkai status {R5} --backend cloud --prefix {PREFIX} "
        "--region us-east-1 --report-dir reports 查看。\n"))
    assert typed(cloud.writer.load_run_state(R5)) == typed(_past_deadline_state(R5))


def test_cloud_status_without_wait_interrupted_says_what_the_local_one_says(cloud, monkeypatch):
    """不带 --wait 的云端 status 被 Ctrl-C 打断：与本机同一句（本命令没有改动这个 run 的记录），130。"""
    cloud.run(R5, FUTURE)

    def interrupt(*a, **k):
        raise KeyboardInterrupt

    monkeypatch.setattr(m, "_show_status", interrupt)
    assert _main("status", R5, *CLOUD) == Exit(130, "", f"已停止，本命令没有改动 run {R5} 的记录。\n")


@pytest.mark.parametrize("code, remedy", [
    ("InternalServerError", "请检查网络与 region 之后重新执行"),
    ("ThrottlingException", "读写被限流，请稍后重新执行同一条命令"),
    ("AccessDeniedException", "请检查凭证、权限与 region 后重新执行"),
], ids=["other", "throttled", "denied"])
def test_cloud_status_wait_read_failure_midway_is_said_by_its_category(code, remedy, cloud, monkeypatch):
    """等待中途某次轮询读运行态得到 AWS 错误：按读写记录失败的类别说明怎么办（不是一句笼统的检查凭证），本命令没有把它记为已结束，
    退出码 2，不打回溯。"""
    from botocore.exceptions import ClientError

    cloud.run(R5, FUTURE)
    real_table = compose._make_ddb_table
    reads = {"state": 0}

    def table_failing_on_the_third_state_read(name, *, region, profile):
        table = real_table(name, region=region, profile=profile)
        real_get = table.get_item

        def get_item(**kw):
            if kw["Key"]["item_type"] == "STATE" and "ProjectionExpression" not in kw:
                reads["state"] += 1
                if reads["state"] == 3:
                    raise ClientError({"Error": {"Code": code, "Message": code}}, "GetItem")
            return real_get(**kw)

        table.get_item = get_item
        return table

    monkeypatch.setattr(compose, "_make_ddb_table", table_failing_on_the_third_state_read)
    events = _no_sleep(monkeypatch)
    got = _main("status", R5, *CLOUD, "--wait")
    # 两个轮询间隔之后的第三次处置读运行态失败
    assert (got, events) == (Exit(2, "", f"读写 run {R5} 的记录失败：An error occurred ({code}) when calling the GetItem operation: {code}。"
                                         f"本命令没有把它记为已结束；{remedy}。\n"),
                             [(R5, True), *_CLOUD_INTERVAL, (R5, False), *_CLOUD_INTERVAL, (R5, False)])


def test_cloud_status_reads_the_same_run_under_another_profile_name_for_the_same_credentials(cloud, monkeypatch, tmp_path):
    """`status` 查的是选定的落点（前缀、region 与这次取到的凭证所在的账号），不取得、也不比对产生这个 run 的那条命令所用的参数（ADR 0041
    决策六「规则」条）：两个 profile 名指向同一份凭证，用其中一个建 run，换另一个执行 `status --json`，两次都以 0 结束、给出同一个 run，
    发出的请求也相同。凭证与 profile 写在临时文件里，请求由 moto 接住。"""
    import boto3

    from gherkai_core.adapters.run_store.ddb import DynamoDBRunStore
    from gherkai_core.adapters.run_store.jobs_object import S3JobsObjects

    keys = "aws_access_key_id = testing\naws_secret_access_key = testing\n"
    (tmp_path / "credentials").write_text(f"[team-a]\n{keys}[team-b]\n{keys}", encoding="utf-8")
    (tmp_path / "config").write_text("[profile team-a]\nregion = us-east-1\n[profile team-b]\nregion = us-east-1\n", encoding="utf-8")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "credentials"))
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "config"))
    session = boto3.session.Session(profile_name="team-a", region_name="us-east-1")
    writer = DynamoDBRunStore(session.resource("dynamodb").Table(TABLE),
                              jobs_objects=S3JobsObjects(session.client("s3"), BUCKET, names.DEFINITIONS_PREFIX))
    meta = RunMeta(run_id=R5, created_at="t0", jobs=(_job("a"), _job("b")), deadline_at=instant_to_iso(FUTURE),
                   worker_protocol_version=WORKER_PROTOCOL_VERSION)
    writer.create_run(meta, initial_run_state(meta, started_at="t0"))
    jobs = [{"scope_id": sid, "status": "pending", "session_id": None} for sid in ("a", "b")]
    shown = {"run_id": R5, "status": "pending", "started_at": "t0", "claim_count": 0, "jobs": jobs,
             "deadline_at": instant_to_iso(FUTURE),
             "artifacts": {"run_meta": f"ddb://{TABLE}/{R5}#META", "run_state": f"ddb://{TABLE}/{R5}#STATE",
                           "jobs_dir": f"s3://{BUCKET}/reports/{R5}/jobs/", "report_index": f"s3://{BUCKET}/reports/{R5}/index.html"}}
    sent = [AwsRequest("ssm", "GetParameter", {"Name": names.ssm_path(PREFIX, names.DATA_VERSIONS_KEY)}),
            AwsRequest("dynamodb", "GetItem", {
                "TableName": TABLE, "Key": {"run_id": R5, "item_type": "META"}, "ConsistentRead": True,
                "ProjectionExpression": "#sv, #cv, #dl",
                "ExpressionAttributeNames": {"#sv": "schema_version", "#cv": "cli_version", "#dl": "deadline_at"}}),
            AwsRequest("dynamodb", "GetItem", {"TableName": TABLE, "Key": {"run_id": R5, "item_type": "STATE"},
                                               "ConsistentRead": True})]
    requests = aws_requests(monkeypatch)
    for profile in ("team-a", "team-b"):
        got = cli_exit(["status", R5, *CLOUD, "--profile", profile, "--json"])
        assert (got.code, json_doc(got.out), got.err, list(requests)) == (0, shown, "", sent), profile
        requests.clear()
