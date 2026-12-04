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
from gherkai_core.data_versions import DATA_VERSIONS_MUST_MATCH, gherkai_release
from gherkai_core.model import Job, JobState, RunMeta, RunState, Scenario, Status, Step
from gherkai_core.persist import initial_run_state
from gherkai_core.run_status import RUN_ENDINGS
from gherkai_core.serialize import RUN_RECORD_FORMAT_VERSION, instant_to_iso
from gherkai_core.wire import WORKER_PROTOCOL_VERSION
from gherkai_runtime import compose, data_versions, names, settle

from test_main import _DETAIL_TAMPERS, _failed_detail

NOW = datetime(2030, 1, 1, 12, 0, tzinfo=timezone.utc)
PAST = NOW - timedelta(seconds=301)      # 已过期限加 300 秒
WITHIN = NOW - timedelta(seconds=100)    # 已过期限、还没过期限加 300 秒
FUTURE = NOW + timedelta(days=1)
TABLE, BUCKET, PREFIX = "gherkai-runs", "gherkai-artifacts", "gherkai-"
KICKER, RECONCILER = "gherkai-kicker", "gherkai-reconciler"
CLOUD = ["--backend", "cloud", "--region", "us-east-1"]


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
    for k in ("AWS_ENDPOINT_URL", "AWS_RESOURCE_PREFIX", "AWS_PROFILE"):
        monkeypatch.delenv(k, raising=False)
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


def _main(capsys, *argv) -> tuple[int, str, str]:
    rc = m.main(list(argv))
    cap = capsys.readouterr()
    return rc, cap.out, cap.err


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
    """等待间隔里的 sleep 不真等：每一小段都不超过 0.2 秒，凑满一个云端轮询间隔记一次，第 n 个间隔凑满时执行 on_poll(n)。"""
    polls: list = []
    slices: list = []

    def sleep(s):
        assert 0 < s <= 0.2, s
        slices.append(s)
        if round(sum(slices), 6) >= m._CLOUD_WAIT_POLL_S:
            polls.append(round(sum(slices), 6))
            slices.clear()
            if on_poll is not None:
                on_poll(len(polls))

    monkeypatch.setattr(time, "sleep", sleep)
    return polls


# ---- settle-runs --backend cloud ----

R1, R2, R3, R4, R5 = (f"20300101T00000{i}Z-aaaaaa" for i in range(1, 6))


def test_cloud_settle_runs_settles_past_the_overdue_time_and_skips_the_rest(cloud, capsys, monkeypatch):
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

    rc, out, err = _main(capsys, "settle-runs", *CLOUD, "--json")
    doc = json.loads(out)
    assert (rc, err) == (0, "")
    assert doc == {"backend": "cloud", "prefix": PREFIX, "region": "us-east-1", "ddb_table": TABLE,
                   "report_dir": f"s3://{BUCKET}/reports/", "dry_run": False, "runs": [
                       {"run_id": R5, "outcome": "settled", "reason": "past_deadline", "report_written": True},
                       {"run_id": R4, "outcome": "skipped", "reason": "within_deadline"},
                       {"run_id": R3, "outcome": "skipped", "reason": "unreadable"},
                       {"run_id": R2, "outcome": "skipped", "reason": "undetermined"}]}
    assert settles == [(R5, True), (R5, False), (R4, False), (R3, False), (R2, False)]
    assert cloud.lam.calls == [KICKER, RECONCILER]
    state = cloud.writer.load_run_state(R5)
    assert (state.status, state.jobs["a"].status, state.jobs["b"].status) == (Status.ABORTED, Status.ABORTED, Status.SKIPPED)
    assert state.message == RUN_ENDINGS["settle-past-deadline"].run_message
    assert f"reports/{R5}/index.html" in cloud.reports(R5)
    assert {rid: cloud.item(rid) for rid in skipped_before} == skipped_before


def test_cloud_settle_runs_human_output_says_what_to_do_with_an_unreadable_record(cloud, capsys):
    """人读输出：运行态读不出的 run 的原因说处置命令不改动它、请部署方核对运行状态表里的这条记录，不说手工移走 run 目录，也不建议删去。"""
    cloud.run(R3, FUTURE)
    cloud.table.update_item(Key={"run_id": R3, "item_type": "STATE"}, UpdateExpression="SET #j = :v",
                            ExpressionAttributeNames={"#j": "jobs"}, ExpressionAttributeValues={":v": "坏了"})
    rc, out, err = _main(capsys, "settle-runs", *CLOUD)
    line = next(ln for ln in out.splitlines() if R3 in ln)
    assert (rc, err) == (0, "")
    assert "请部署方核对运行状态表里这个 run 的记录" in line and "run 目录" not in line and "删" not in line
    assert cloud.lam.calls == []  # 没有要处置的 run：不比对报告前缀


def test_cloud_settle_runs_dry_run_compares_the_report_prefix_and_writes_nothing(cloud, capsys, monkeypatch):
    """--dry-run 同样比对报告前缀（真处置时会失败的配置在预览时就报出）；不写任何记录、不生成报告，处置只判定一次。"""
    cloud.run(R5, PAST)
    before = cloud.item(R5)
    settles = _spy_settles(monkeypatch)
    rc, out, err = _main(capsys, "settle-runs", *CLOUD, "--dry-run", "--json")
    assert (rc, err) == (0, "")
    assert json.loads(out)["runs"] == [{"run_id": R5, "outcome": "would_settle", "reason": "past_deadline"}]
    assert settles == [(R5, True)] and cloud.lam.calls == [KICKER, RECONCILER]
    assert cloud.item(R5) == before and cloud.reports(R5) == []


@pytest.mark.parametrize("machine", [False, True], ids=["text", "json"])
def test_cloud_settle_runs_stops_at_a_report_prefix_mismatch_after_printing_what_it_skipped(machine, cloud, capsys):
    """--report-dir 与推进 Lambda 的 REPORT_DIR 不一致：在第一个要处置的 run 处比对，不处置它，先输出此前判为跳过的各项，再以 submit 的同一句
    说明、退出码 2 结束；修法只有改 --report-dir。人读与 --json 都先输出。"""
    cloud.run(R5, FUTURE)
    cloud.run(R4, PAST)
    cloud.run(R3, PAST)
    before = {rid: cloud.item(rid) for rid in (R5, R4, R3)}
    rc, out, err = _main(capsys, "settle-runs", *CLOUD, "--report-dir", "mine", *(["--json"] if machine else []))
    expected = compose.report_prefix_mismatch(report_dir="mine", function=KICKER, configuration={})
    assert rc == 2 and err.splitlines() == [expected] and "--report-dir='reports'" in expected
    if machine:
        doc = json.loads(out)
        assert doc["report_dir"] == f"s3://{BUCKET}/mine/"
        assert doc["runs"] == [{"run_id": R5, "outcome": "skipped", "reason": "within_deadline"}]
    else:
        assert R5 in out and R4 not in out and R3 not in out
    assert cloud.lam.calls == [KICKER]
    assert {rid: cloud.item(rid) for rid in before} == before


def test_cloud_settle_runs_with_a_missing_advancer_says_it_is_missing_and_settles_nothing(cloud, capsys):
    """比对时推进 Lambda 不存在：说明缺的是哪个函数、名字由前缀拼出，以退出码 2 结束、不处置。"""
    cloud.lam.env = {KICKER: {}}
    cloud.run(R5, PAST)
    rc, out, err = _main(capsys, "settle-runs", R5, *CLOUD)
    assert rc == 2
    assert err.splitlines() == [compose.lambda_probe_failure(RECONCILER, PREFIX, _client_not_found())]
    assert "不存在" in err and cloud.writer.load_run_state(R5).status is Status.RUNNING


def _client_not_found():
    from botocore.exceptions import ClientError

    return ClientError({"Error": {"Code": "ResourceNotFoundException", "Message": "Function not found"}}, "GetFunction")


def test_cloud_settle_runs_with_an_unreadable_advancer_is_not_told_the_function_is_missing(cloud, capsys):
    """读推进 Lambda 的配置得到拒绝访问：带上原错误、说读不到它，不说成不存在；以 2 结束、不处置。"""
    from botocore.exceptions import ClientError

    cloud.lam.error = ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no GetFunction"}}, "GetFunction")
    cloud.run(R5, PAST)
    rc, out, err = _main(capsys, "settle-runs", R5, *CLOUD, "--json")
    assert rc == 2 and json.loads(out)["runs"] == []
    assert "读不到 Lambda 函数 gherkai-kicker" in err and "AccessDeniedException" in err and "不存在" not in err
    assert cloud.writer.load_run_state(R5).status is Status.RUNNING


def test_cloud_settle_runs_given_a_run_that_does_not_exist_names_the_prefix_and_region(cloud, capsys):
    rc, out, err = _main(capsys, "settle-runs", R5, *CLOUD, "--json")
    assert (rc, out) == (2, "")
    assert err.splitlines() == [f"未找到 run：{R5}（--prefix、--region 与所用的 profile 是否与提交这个 run 的 submit 一致？）"]


def test_cloud_settle_runs_with_nothing_listed_says_so_without_claiming_there_is_none(cloud, capsys):
    """不给 run 标识、列出的 run 为零：与本机同一句，只陈述没有列出；不比对报告前缀。"""
    rc, out, err = _main(capsys, "settle-runs", *CLOUD)
    assert (rc, out, err) == (0, "没有列出未结束的 run。\n", "")
    assert cloud.lam.calls == []


def test_cloud_settle_runs_checks_the_index_before_listing(cloud, capsys, monkeypatch):
    """不给 run 标识时列举之前核对索引：索引缺失以那一句、2 结束；DescribeTable 得到拒绝访问时说读不到运行状态表、带原错误、不说成
    不存在；给了 run 标识时不核对索引。都不输出 JSON。"""
    from botocore.exceptions import ClientError

    cloud.run(R5, FUTURE)

    missing = compose.RunListIndexUnavailable(status=None, table=TABLE, index="status_group-run_id-index")

    def not_ready(table):
        raise missing

    monkeypatch.setattr(compose, "check_run_list_index", not_ready)
    rc, out, err = _main(capsys, "settle-runs", *CLOUD, "--json")
    # 整句按这条命令解析出的前缀与 region 拼出：请部署方执行的部署命令落在同一个后端
    assert (rc, out, err) == (2, "", missing.message(prefix=PREFIX, region="us-east-1") + "\n")
    assert f"重新执行 gherkai deploy --prefix {PREFIX} --region us-east-1 …。" in err

    def denied(t):
        raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no DescribeTable"}}, "DescribeTable")

    monkeypatch.setattr(compose, "check_run_list_index", denied)
    rc, out, err = _main(capsys, "settle-runs", *CLOUD, "--json")
    assert (rc, out) == (2, "") and f"读不到运行状态表 {TABLE}" in err and "不存在" not in err
    rc, out, _ = _main(capsys, "settle-runs", R5, *CLOUD, "--json")
    assert rc == 0 and json.loads(out)["runs"][0]["reason"] == "within_deadline"


def test_cloud_settle_runs_stops_when_the_jobs_object_cannot_be_fetched(cloud, capsys):
    """取 jobs 对象失败（这里是被删去）：读写记录失败，就此停止，先输出已处理的部分，再按凭证与权限说明并补半句（提交记录可能已不完整），
    退出码 2；出错的那个与其余的没有改动。"""
    cloud.run(R5, FUTURE)
    cloud.run(R4, PAST)
    cloud.run(R3, PAST)
    cloud.s3.delete_object(Bucket=BUCKET, Key=cloud.jobs_key(R4))
    before = {rid: cloud.item(rid) for rid in (R4, R3)}
    rc, out, err = _main(capsys, "settle-runs", *CLOUD, "--json")
    assert rc == 2
    assert json.loads(out)["runs"] == [{"run_id": R5, "outcome": "skipped", "reason": "within_deadline"}]
    [line] = err.splitlines()
    assert line.startswith(f"读写 run {R4} 的记录失败：取不到这个 run 的提交记录里的 job 列表（s3://{BUCKET}/definitions/{R4}/")
    assert line.endswith("上面列出的已处理完，出错的那个与其余的没有改动；请检查凭证、权限与 region 后重新执行；"
                         "权限无误时，可能是这个 run 的提交记录已不完整。")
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


def test_cloud_settle_runs_given_a_run_written_in_another_format_skips_it(cloud, capsys):
    """给出 run 标识、它的记录格式版本与本机不同（ADR 0037 决策 7「各入口比什么」表 settle-runs 一行）：不处置，跳过、原因为
    other_version；人读的原因列与本机同一句，陈述两边的记录格式版本与这个 run 的写出版本。退出码 0，运行态不变、不生成报告。"""
    cloud.run(R5, PAST)  # 期限加 300 秒早已过：按本格式读就该被处置
    _written_in_another_format(cloud, R5, RUN_RECORD_FORMAT_VERSION + 1)
    before = cloud.item(R5)
    rc, out, err = _main(capsys, "settle-runs", R5, *CLOUD, "--json")
    assert (rc, err) == (0, "")
    assert json.loads(out)["runs"] == [{"run_id": R5, "outcome": "skipped", "reason": "other_version"}]
    rc, out, err = _main(capsys, "settle-runs", R5, *CLOUD)
    line = next(ln for ln in out.splitlines() if R5 in ln)
    assert (rc, err) == (0, "") and [c.strip() for c in line.split("│")[1:-1]] == [
        R5, "跳过", f"记录格式版本 {RUN_RECORD_FORMAT_VERSION + 1}（由 gherkai {_OTHER_WRITER} 写出），"
                    f"本机是 {RUN_RECORD_FORMAT_VERSION}；没有改动它"]
    assert cloud.item(R5) == before and cloud.reports(R5) == []


def test_cloud_settle_runs_states_both_numbers_for_a_run_whose_header_has_neither_version_key(cloud, capsys):
    """META 顶层与 meta_json 里都既没有记录格式版本也没有写出版本、期限加 300 秒早已过（按本格式读本该被处置）：跳过、不处置。人读的
    原因列与本机同一句，陈述两边的号：这个 run 的号缺而读作 0、写出版本未知、本方的号是 2（ADR 0037 决策 7「说明的要点」表
    「settle-runs 的原因列」一行）；退出码 0，运行态不变、不生成报告。期望值照 ADR 手写。"""
    cloud.run(R5, PAST)
    item = cloud.item(R5, "META")
    meta = json.loads(item["meta_json"])
    for d in (item, meta):
        del d["schema_version"], d["cli_version"]
    item["meta_json"] = json.dumps(meta, ensure_ascii=False)
    cloud.table.put_item(Item=item)
    before = cloud.item(R5)
    rc, out, err = _main(capsys, "settle-runs", R5, *CLOUD)
    assert (rc, err) == (0, "")
    line = next(ln for ln in out.splitlines() if R5 in ln)
    run_cell, outcome, reason = [c.strip() for c in line.split("│")[1:-1]]
    assert (run_cell, outcome) == (R5, "跳过")
    assert reason.startswith("记录格式版本 0（")  # 这个 run 的号：缺号读作 0
    assert "本机是 2；" in reason  # 本方的号
    assert reason == "记录格式版本 0（由 gherkai 未知写出），本机是 2；没有改动它"
    assert cloud.item(R5) == before and cloud.reports(R5) == []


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
def test_cloud_end_write_failure_of_any_category_says_it_is_uncertain(entry, kind, cloud, capsys, monkeypatch):
    """结束写这一步失败，不论类别（读超时、限流、拒绝访问、找不到凭证）：两个入口都说不确定本命令有没有把它记为已结束、重新执行即可看到，
    之后照类别给怎么办，退出码 2（ADR 0054 决策八「读写记录失败的类别」）。不说「没有把它记为已结束」。"""
    cloud.run(R5, PAST)
    error = _end_write_error(kind)
    monkeypatch.setattr(compose, "_make_ddb_table", _table_failing_the_end_write(error))
    rc, out, err = _main(capsys, *_entry(entry))
    assert (rc, out) == (2, "")
    assert _one_line(err) == f"读写 run {R5} 的记录失败：{error}。{_UNCERTAIN}；{_END_WRITE_REMEDY[kind]}。"


def test_cloud_settle_runs_listing_end_write_failure_says_the_failed_one_is_uncertain(cloud, capsys, monkeypatch):
    """不给 run 标识时结束写这一步失败：先输出已处理的部分，再说不确定出错的那个有没有被记为已结束、其余的没有改动。给出查看它的
    命令，不说「重新执行同一条命令即可看到」：那次写其实已生效的话，它已结束，重新执行不带 run 标识的命令时不再列出它。"""
    cloud.run(R5, FUTURE)
    cloud.run(R4, PAST)
    cloud.run(R3, PAST)
    before = cloud.item(R3)
    error = _end_write_error("throttled")
    monkeypatch.setattr(compose, "_make_ddb_table", _table_failing_the_end_write(error, run_id=R4))
    rc, out, err = _main(capsys, "settle-runs", *CLOUD, "--json")
    assert rc == 2
    assert json.loads(out)["runs"] == [{"run_id": R5, "outcome": "skipped", "reason": "within_deadline"}]
    assert _one_line(err) == (f"读写 run {R4} 的记录失败：{error}。上面列出的已处理完，不确定出错的那个有没有被记为已结束"
                              f"（可用 gherkai status {R4} --backend cloud --prefix gherkai- --region us-east-1 --report-dir reports "
                              "查看），其余的没有改动；读写被限流，请稍后重新执行同一条命令。")
    assert cloud.item(R3) == before


@pytest.mark.parametrize("entry", ["settle-runs", "status-wait"])
def test_cloud_end_write_contended_says_it_is_uncertain_and_to_retry_later(entry, cloud, capsys, monkeypatch):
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
    rc, out, err = _main(capsys, *_entry(entry))
    assert (rc, out) == (2, "")
    line = _one_line(err)
    assert line.startswith(f"读写 run {R5} 的记录失败：")
    assert line.endswith(f"{_UNCERTAIN}；这个 run 同时有别的写入，请稍后重新执行同一条命令。")
    assert cloud.writer.load_run_state(R5).status is Status.RUNNING


@pytest.mark.parametrize("entry", ["settle-runs", "status-wait"])
@pytest.mark.parametrize("step", ["head", "jobs-object", "state"])
def test_cloud_failure_before_the_end_write_says_nothing_was_recorded(entry, step, cloud, capsys, monkeypatch):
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
    rc, out, err = _main(capsys, *_entry(entry))
    assert (rc, out) == (2, "")
    said = "没有改动任何记录" if entry == "settle-runs" else "本命令没有把它记为已结束"
    assert _one_line(err).endswith(f"{said}；读写被限流，请稍后重新执行同一条命令。")
    assert cloud.item(R5) == before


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
def test_cloud_end_write_resent_after_it_took_effect_is_already_finished_without_a_notice(entry, cloud, capsys, monkeypatch):
    """结束写第一次已经生效、SDK 重发被写入序号的条件挡下：处置得到 already_finished，不生成报告，两个入口都不说本命令已把它记为已结束
    （已接受的代价，ADR 0034 机制三「run 级状态只进不退」条④的「代价」）。settle-runs 退出码 0；status --wait 照不带 --wait 的规则显示，
    run 记 aborted、退出码 1。记录里是本次写下的说明，说明这次写确已生效。"""
    cloud.run(R5, PAST)
    seen = _resend_applied_end_write(monkeypatch)
    rc, out, err = _main(capsys, *_entry(entry))
    assert seen == [("resent", 1)], "第一次结束写没有被重发，断言会空转"
    assert "本命令已把" not in out + err
    if entry == "settle-runs":
        assert (rc, err) == (0, "") and "跳过" in out and "已记为已结束" not in out
    else:
        assert rc == 1 and "aborted" in out
    state = cloud.writer.load_run_state(R5)
    assert (state.status, state.message) == (Status.ABORTED, RUN_ENDINGS["settle-past-deadline"].run_message)
    assert not any(k.endswith("index.html") for k in cloud.reports(R5))


@pytest.mark.parametrize("entry", ["settle-runs", "status-wait"])
def test_cloud_end_write_that_took_effect_then_was_throttled_until_retries_ran_out_is_uncertain(entry, cloud, capsys,
                                                                                               monkeypatch):
    """结束写第一次已经生效，SDK 重发之后每一次都被限流到重试用尽：最后抛出的是带响应的限流错误，两个入口都说不确定本命令有没有把它记为
    已结束（不凭最后一次尝试的结果说没有），之后给限流的怎么办，退出码 2；照说明重新执行同一条命令即看到它已结束。"""
    cloud.run(R5, PAST)
    real_table = compose._make_ddb_table
    monkeypatch.setattr(time, "sleep", lambda s: None)  # SDK 重试之间的退避
    seen = _resend_applied_end_write(monkeypatch, then_throttle=True)
    rc, out, err = _main(capsys, *_entry(entry))
    assert seen[0] == ("resent", 1) and len(seen) > 2, "没有出现「生效、重发、限流到重试用尽」这一先后，断言会空转"
    assert (rc, out) == (2, "")
    line = _one_line(err)
    assert line.startswith(f"读写 run {R5} 的记录失败：") and "ThrottlingException" in line
    assert line.endswith(f"{_UNCERTAIN}；读写被限流，请稍后重新执行同一条命令。")
    assert cloud.writer.load_run_state(R5).status is Status.ABORTED
    monkeypatch.setattr(compose, "_make_ddb_table", real_table)
    rc, out, err = _main(capsys, "settle-runs", R5, *CLOUD, "--json")
    assert (rc, err) == (0, "")
    assert json.loads(out)["runs"] == [{"run_id": R5, "outcome": "skipped", "reason": "already_finished"}]


def test_cloud_settle_runs_listing_not_read_in_full_says_runs_were_not_read(cloud, capsys, monkeypatch):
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
    rc, out, err = _main(capsys, "settle-runs", *CLOUD, "--json")
    assert rc == 2 and json.loads(out)["runs"] == []
    line = _one_line(err)
    assert line.startswith("读写记录失败：")
    assert line.endswith("没有改动任何记录；还有 run 没有读到，请稍后重新执行同一条命令。")
    assert cloud.writer.load_run_state(R5).status is Status.RUNNING


def test_cloud_record_failure_on_a_missing_table_names_it_and_how_its_name_was_made(cloud, capsys):
    """运行状态表不存在（GetItem 得到 ResourceNotFoundException）：类别是表或索引不存在，说出缺的表与它的名字怎样由 --prefix 拼出（名字
    只由前缀推出，ADR 0033「命名」一节）。不断定原因，也不说检查凭证或网络。settle-runs 与等待中的 status --wait 同一句怎么办。
    这个前缀下记着数据版本（开头的比对通过），只是表不在。"""
    import boto3

    boto3.client("ssm", region_name="us-east-1").put_parameter(
        Name=names.ssm_path("other-", names.DATA_VERSIONS_KEY), Value=json.dumps(data_versions.local_data_versions()), Type="String")
    args = ["--prefix", "other-"]
    where = "用 --prefix='other-' 拼出的运行状态表 other-runs 不存在"
    rc, out, err = _main(capsys, "settle-runs", R5, *CLOUD, *args)
    assert (rc, out) == (2, "")
    assert _one_line(err).endswith(f"没有改动任何记录；{where}。")
    rc, out, err = _main(capsys, "status", R5, *CLOUD, "--wait", *args)
    assert (rc, out) == (2, "")
    assert _one_line(err).endswith(f"本命令没有把它记为已结束；{where}。")


@pytest.mark.parametrize("command", [["settle-runs"], ["settle-runs", R5], ["status", R5, "--wait"]],
                         ids=["settle-runs", "settle-runs run_id", "status --wait"])
def test_cloud_prefix_without_a_backend_ends_at_the_data_versions_read(command, cloud, capsys, monkeypatch):
    """这个前缀与区域下没有部署后端（参数存储里没有它的数据版本参数）：两个处置入口在开头的比对那一步以退出码 2 结束，经生产的读函数
    读 moto 上的参数存储，说明点名参数的完整路径与区域，不先报表不存在，也不读两个推进 Lambda。"""
    from gherkai_core.data_versions import DATA_VERSIONS_MUST_MATCH

    monkeypatch.setattr(m, "_installed_version", lambda: "1.5.0")
    rc, out, err = _main(capsys, *command, *CLOUD, "--prefix", "nobody-")
    assert (rc, out) == (2, "")
    assert err.splitlines() == [
        "在区域 us-east-1 的 /nobody-backend/data-versions 读不到这个后端记下的数据版本（这个前缀与区域下也没有记下发行版本）。"
        f"本机 gherkai 1.5.0 的云端后端接口版本是 {names.BACKEND_INTERFACE_VERSION}。{DATA_VERSIONS_MUST_MATCH}"]
    assert cloud.lam.calls == []


@pytest.mark.parametrize("finished_by", ["error-variant", "settled"])
def test_cloud_finished_run_whose_jobs_object_cannot_be_fetched_is_shown_and_skipped(finished_by, cloud, capsys, monkeypatch):
    """已结束的 run 的 jobs 对象已不在（后端发现它缺失、以 error 变体结束这个 run 之后，或处置之后被删去）：读不到用不到的运行定义不改变
    结果。等待中的 status --wait 照不带 --wait 的规则显示、退出码 1，不比对报告前缀；给了 run 标识的 settle-runs 给 already_finished、
    退出码 0。两条命令都不说读写记录失败。"""
    from gherkai_core.run_status import DEFINITION_CONTRACT_REASON

    cloud.run(R5, PAST)
    if finished_by == "error-variant":
        cloud.s3.delete_object(Bucket=BUCKET, Key=cloud.jobs_key(R5))
        assert cloud.writer.end_run_as_error(R5, DEFINITION_CONTRACT_REASON, ended_at="t") is True
    else:
        assert cloud.writer.end_run(R5, RUN_ENDINGS["settle-past-deadline"], ended_at="t") is True
        cloud.s3.delete_object(Bucket=BUCKET, Key=cloud.jobs_key(R5))
    status = "error" if finished_by == "error-variant" else "aborted"
    monkeypatch.setattr(time, "sleep", lambda s: pytest.fail("已结束的 run 不等待"))
    rc, out, err = _main(capsys, "status", R5, *CLOUD, "--wait")
    assert rc == 1 and out.splitlines()[0] == f"run {R5}: {status}" and "读写" not in err
    rc, out, err = _main(capsys, "settle-runs", R5, *CLOUD, "--json")
    assert (rc, err) == (0, "")
    assert json.loads(out)["runs"] == [{"run_id": R5, "outcome": "skipped", "reason": "already_finished"}]
    assert cloud.lam.calls == []


def test_cloud_settle_runs_interrupted_after_a_settle_prints_it_and_exits_130(cloud, capsys, monkeypatch):
    """开始时装上的只记标志的处理器同样作用于云端：处置期间收到的 Ctrl-C 不打断这次处置，之后不再处理下一个，先输出已处理的部分，再说明
    其余没有处理，退出码 130。"""
    cloud.run(R5, PAST)
    cloud.run(R4, PAST)
    real = settle.settle_run

    def settle_run(target, run_id, *, clock, dry_run):
        if run_id == R5 and not dry_run:
            signal.raise_signal(signal.SIGINT)
        return real(target, run_id, clock=clock, dry_run=dry_run)

    monkeypatch.setattr(settle, "settle_run", settle_run)
    rc, out, err = _main(capsys, "settle-runs", *CLOUD, "--json")
    assert rc == 130
    assert json.loads(out)["runs"] == [{"run_id": R5, "outcome": "settled", "reason": "past_deadline", "report_written": True}]
    assert err.splitlines() == [m._SETTLE_STOPPED_AFTER_SOME]
    assert cloud.writer.load_run_state(R4).status is Status.RUNNING


# ---- 等待中的 status --wait --backend cloud ----

def test_cloud_status_wait_settles_past_the_overdue_time_without_invoking_any_lambda(cloud, capsys, monkeypatch):
    """期限加 300 秒已过：第一次处置只判定，比对报告前缀（各推进 Lambda 一次 GetFunction），通过之后处置；标准错误说一句已记为已结束，
    照不带 --wait 的规则显示终态与报告位置，退出码 1。替身对 GetFunction 之外的操作即令用例失败：调用 kicker 照得出。"""
    cloud.run(R5, PAST)
    settles = _spy_settles(monkeypatch)
    monkeypatch.setattr(time, "sleep", lambda s: pytest.fail("条件成立时不等待"))
    rc, out, err = _main(capsys, "status", R5, *CLOUD, "--wait")
    assert rc == 1
    assert err.splitlines()[0] == f"本命令已把 run {R5} 记为已结束：已超过允许运行的时间。"
    assert out.splitlines()[0] == f"run {R5}: aborted"
    assert f"s3://{BUCKET}/reports/{R5}/index.html" in err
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
                                                                                                    capsys, monkeypatch):
    """运行定义记下的 worker 协议版本是比本方（2）小的 1 或大的 3：等待中的 status --wait 经处置读它只核是整数、不与本方比（ADR 0037
    决策 7「运行定义记下 worker_protocol_version」、ADR 0054 决策六），期限加 300 秒已过即按期限处置、不进入等待，以退出码 1 结束并显示
    aborted；读回的运行态整份是按期限结束的那一份。人读形态的标准错误先说本命令已把它记为已结束、再给报告与记录的位置，--json 的标准错误
    为空、标准输出是运行态的那一份文档。期望值照 ADR 0031 决定三「结束写」小节与 ADR 0054 决策八手写。"""
    cloud.run(R5, PAST)
    _record_worker_protocol(cloud, R5, recorded)
    monkeypatch.setattr(time, "sleep", lambda s: pytest.fail("条件成立时不等待"))
    rc, out, err = _main(capsys, "status", R5, *CLOUD, "--wait", *(["--json"] if machine else []))
    assert rc == 1
    ended, run_message = "2030-01-01T12:00:00+00:00", "已超过允许运行的时间（已记为已结束）"
    a_message = "这个 run 已超过允许运行的时间，job 没有结果（已记为已结束）"
    b_message = "这个 run 已超过允许运行的时间，job 没有启动（已记为已结束）"
    where = (f"报告: s3://{BUCKET}/reports/{R5}/index.html\n"
             f"运行元信息: ddb://{TABLE}/{R5}#META、ddb://{TABLE}/{R5}#STATE\n"
             f"判定明细: s3://{BUCKET}/reports/{R5}/jobs/\n")
    if machine:
        assert err == ""
        assert json.loads(out) == {
            "run_id": R5, "status": "aborted", "started_at": "t0", "ended_at": ended, "message": run_message, "claim_count": 1,
            "jobs": [{"scope_id": "a", "status": "aborted", "session_id": None, "claimed_at": ended, "message": a_message},
                     {"scope_id": "b", "status": "skipped", "session_id": None, "message": b_message}],
            "deadline_at": "2030-01-01T11:54:59+00:00",
            "artifacts": {"run_meta": f"ddb://{TABLE}/{R5}#META", "run_state": f"ddb://{TABLE}/{R5}#STATE",
                          "jobs_dir": f"s3://{BUCKET}/reports/{R5}/jobs/",
                          "report_index": f"s3://{BUCKET}/reports/{R5}/index.html"}}
    else:
        assert err == f"本命令已把 run {R5} 记为已结束：已超过允许运行的时间。\n\n{where}"
        assert out == (f"run {R5}: aborted\n"
                       f"message={run_message}\n"
                       "╭──────────┬─────────┬─────────╮\n"
                       "│ scope_id │ 状态    │ session │\n"
                       "├──────────┼─────────┼─────────┤\n"
                       "│ a        │ aborted │ -       │\n"
                       "│ b        │ skipped │ -       │\n"
                       "╰──────────┴─────────┴─────────╯\n"
                       f"ended_at={ended}\n")
    assert cloud.writer.load_run_state(R5) == RunState(
        run_id=R5, status=Status.ABORTED, started_at="t0", ended_at=ended, message=run_message, claim_count=1,
        jobs={"a": JobState("a", Status.ABORTED, claimed_at=ended, message=a_message),
              "b": JobState("b", Status.SKIPPED, message=b_message)})


def test_cloud_status_wait_compares_once_and_settles_when_the_overdue_time_passes(cloud, capsys, monkeypatch):
    """期限加 300 秒之内：比对一次之后开始等待，不说明；轮询间隔 3 秒、切成不超过 0.2 秒的小段，每次轮询一次处置；墙钟过了期限加 300 秒
    的那一轮按期限处置，整条命令只比对一次。"""
    deadline = NOW - timedelta(seconds=10)
    cloud.run(R5, deadline)
    polls = _no_sleep(monkeypatch, lambda n: cloud.clock.update(now=deadline + timedelta(seconds=301)) if n == 3 else None)
    rc, out, err = _main(capsys, "status", R5, *CLOUD, "--wait", "--json")
    assert rc == 1 and err == "" and json.loads(out)["status"] == "aborted"
    assert polls == [3.0, 3.0, 3.0] and cloud.lam.calls == [KICKER, RECONCILER]


@pytest.mark.parametrize("machine", [False, True], ids=["text", "json"])
def test_cloud_status_wait_with_a_report_prefix_mismatch_neither_waits_nor_settles(machine, cloud, capsys, monkeypatch):
    """--report-dir 与推进 Lambda 的不一致：第一次处置只判定，比对不通过即以 submit 的同一句、退出码 2 结束，不处置、不开始等待（期限之内的
    run 同样在开始等待之前比对）。"""
    cloud.run(R5, PAST)
    cloud.run(R4, FUTURE)
    before = {rid: cloud.item(rid) for rid in (R5, R4)}
    monkeypatch.setattr(time, "sleep", lambda s: pytest.fail("比对不通过时不等待"))
    for rid in (R5, R4):
        cloud.lam.calls.clear()
        rc, out, err = _main(capsys, "status", rid, *CLOUD, "--wait", "--report-dir", "mine", *(["--json"] if machine else []))
        assert (rc, out) == (2, "")
        assert err.splitlines() == [compose.report_prefix_mismatch(report_dir="mine", function=KICKER, configuration={})]
        assert cloud.lam.calls == [KICKER]
    assert {rid: cloud.item(rid) for rid in before} == before


def _record_object_reads(monkeypatch) -> list[str]:
    """组合根造的 S3 client：记下每一次 GetObject 的键，请求照常交给 moto。"""
    real_client = compose._make_s3_client
    gets: list[str] = []

    def recording_client(*, region, profile):
        client = real_client(region=region, profile=profile)
        real_get = client.get_object

        def get_object(**kw):
            gets.append(kw["Key"])
            return real_get(**kw)

        client.get_object = get_object
        return client

    monkeypatch.setattr(compose, "_make_s3_client", recording_client)
    return gets


def _record_runs_table_reads(monkeypatch) -> list[tuple[str, str | None]]:
    """组合根造的 runs 表：在它的 client 上记下每一次读条目的调用，请求照常交给 moto。按键读的（GetItem；BatchGetItem 与
    TransactGetItems 按每个键各记一项）记操作名与键里的 item_type；Query 与 Scan 不按单个键读、读到哪些条目由条件决定，记 None，
    在表本身上与在状态分组索引上一样：索引里只有 STATE 条目（部署的栈投影它的键、状态分组与 worker revision 列表），
    在它上面读同样可能读到这个 run 的运行态。记在 client 收参数的那一步，资源层的 Table 方法与直接用 client 的调用都经过这里。"""
    real_table = compose._make_ddb_table
    reads: list[tuple[str, str | None]] = []

    def item_type(key: dict) -> str:
        v = key["item_type"]
        return v["S"] if isinstance(v, dict) else v  # 资源层交来的是 Python 值，直接用 client 的是带类型的写法

    def record(params, model, **_):
        op = model.name
        if op == "GetItem":
            reads.append((op, item_type(params["Key"])))
        elif op == "BatchGetItem":
            reads.extend((op, item_type(k)) for spec in params["RequestItems"].values() for k in spec["Keys"])
        elif op == "TransactGetItems":
            reads.extend((op, item_type(t["Get"]["Key"])) for t in params["TransactItems"])
        elif op in ("Query", "Scan"):
            reads.append((op, None))

    def recording_table(table, *, region, profile):
        t = real_table(table, region=region, profile=profile)
        t.meta.client.meta.events.register("provide-client-params.dynamodb", record)
        return t

    monkeypatch.setattr(compose, "_make_ddb_table", recording_table)
    return reads


@pytest.mark.parametrize("machine", [False, True], ids=["text", "json"])
@pytest.mark.parametrize("version, found", [(RUN_RECORD_FORMAT_VERSION + 1, RUN_RECORD_FORMAT_VERSION + 1),
                                            (RUN_RECORD_FORMAT_VERSION - 1, RUN_RECORD_FORMAT_VERSION - 1), (None, 0)],
                         ids=["higher", "lower", "missing"])
def test_cloud_status_wait_on_a_run_written_in_another_format_exits_2_before_waiting(version, found, machine, cloud, capsys,
                                                                                     monkeypatch):
    """记录格式版本与本机不同（比本机大、比本机小、缺这个号读作 0；ADR 0037 决策 7「各入口比什么」表「查看」一行）：等待中的
    status --wait 不进入等待，以退出码 2 结束，标准输出为空，标准错误恰是与本机同一句，带 --json 时同样；不读这个 run 的其余记录
    （不对产物桶 definitions/ 发 GetObject，对 runs 表的读调用里没有 STATE 条目），运行态不变。"""
    cloud.run(R5, PAST)
    _written_in_another_format(cloud, R5, version)
    before = cloud.item(R5)
    gets = _record_object_reads(monkeypatch)
    reads = _record_runs_table_reads(monkeypatch)
    monkeypatch.setattr(time, "sleep", lambda s: pytest.fail("别的格式写出的 run 不进入等待"))
    rc, out, err = _main(capsys, "status", R5, *CLOUD, "--wait", *(["--json"] if machine else []))
    assert (rc, out) == (2, "")
    assert err.splitlines() == [
        f"run {R5} 的记录格式版本是 {found}（由 gherkai {_OTHER_WRITER} 写出），"
        f"本机 {gherkai_release(m._installed_version(), '读写的是')} {RUN_RECORD_FORMAT_VERSION}，没有读取它的其余记录。"
        f"{DATA_VERSIONS_MUST_MATCH}"]
    assert [k for k in gets if k.startswith(names.DEFINITIONS_PREFIX)] == []
    assert any(kind == "META" for _, kind in reads), reads  # 记录办法确实接在了这个命令用的 runs 表上
    assert [r for r in reads if r[1] in ("STATE", None)] == [], reads  # 不读运行态（在表上或索引上按条件读也算可能读到它）
    assert cloud.item(R5) == before


@pytest.mark.parametrize("flags", [(), ("--json",)], ids=["text", "json"])
@pytest.mark.parametrize("version, found", [(3, 3), (1, 1), (None, 0)], ids=["higher", "lower", "missing"])
def test_cloud_explain_and_explain_json_on_a_run_written_in_another_format_say_the_one_sentence(version, found, flags, cloud,
                                                                                               capsys, monkeypatch):
    """云端 explain 与 explain --json 遇到别的格式写出的 run（META 顶层与 meta_json 里的号同为 3、同为 1 或都删去读作 0，本方是 2）：
    两种形态都以退出码 2 结束，标准输出为空，标准错误恰是与本机同式的那一句（ADR 0037 决策 7「说明的要点」表「查看或等待：记录格式
    不同」一行）；--json 不把这一句换成别的输出。记录不变。期望的整句照 ADR 手写，本机的发行版本经 `_installed_version` 定为 1.5.0。"""
    monkeypatch.setattr(m, "_installed_version", lambda: "1.5.0")
    cloud.run(R5, PAST)
    _written_in_another_format(cloud, R5, version)
    before = {kind: cloud.item(R5, kind) for kind in ("META", "STATE")}
    rc, out, err = _main(capsys, "explain", R5, *CLOUD, *flags)
    assert (rc, out, err) == (
        2, "", f"run {R5} 的记录格式版本是 {found}（由 gherkai 9.9.0 写出），本机 gherkai 1.5.0 读写的是 2，没有读取它的其余记录。"
               "数据版本相同的两方才能一起使用。\n")
    assert {kind: cloud.item(R5, kind) for kind in ("META", "STATE")} == before


def test_cloud_status_wait_on_a_finished_run_shows_it_without_comparing(cloud, capsys):
    """已结束的 run 直接显示、不比对报告前缀：--report-dir 与后端不一致也照样显示，退出码按 run 的状态。"""
    cloud.run(R5, PAST, claim=())
    assert cloud.writer.end_run(R5, RUN_ENDINGS["interrupt"], ended_at="t") is True
    rc, out, err = _main(capsys, "status", R5, *CLOUD, "--wait", "--report-dir", "mine")
    assert rc == 1 and out.splitlines()[0] == f"run {R5}: aborted" and cloud.lam.calls == []


@pytest.mark.parametrize("damage", ["missing", "malformed"])
def test_cloud_status_wait_with_an_unreadable_deadline_does_not_wait(damage, cloud, capsys, monkeypatch):
    """期限读不出（提交记录不存在而运行态在、提交记录内容不合法）：云端只能按期限处置，所以不等待、不改动记录、不比对，以退出码 2 结束，
    说明读不到允许运行到什么时候，并给出只查看它的 status 命令（带 --backend cloud --prefix、解析出的 --region 与报告前缀）。"""
    cloud.run(R5, PAST)
    if damage == "missing":
        cloud.table.delete_item(Key={"run_id": R5, "item_type": "META"})
    else:
        cloud.table.update_item(Key={"run_id": R5, "item_type": "META"}, UpdateExpression="SET meta_json = :v",
                                ExpressionAttributeValues={":v": "{"})
    before = cloud.item(R5)
    monkeypatch.setattr(time, "sleep", lambda s: pytest.fail("期限读不出时不等待"))
    rc, out, err = _main(capsys, "status", R5, *CLOUD, "--wait", "--json")
    problem = {"missing": "不存在", "malformed": "不完整或形态不对"}[damage]
    assert (rc, out) == (2, "")
    assert err.splitlines() == [
        f"run {R5} 的提交记录{problem}，读不到它允许运行到什么时候。云端后端的 run 只能按这个时刻记为已结束，所以本命令不等待，"
        f"也没有改动它的记录；只查看它现在的状态可用 gherkai status {R5} --backend cloud --prefix {PREFIX} --region us-east-1 "
        "--report-dir reports。"]
    assert cloud.item(R5) == before and cloud.lam.calls == []


# 处置方说明里给的查看命令里的 profile：每项是（命令行另给的选项、环境变量 AWS_PROFILE、项目配置文件 [common] 的 profile、命令里
# region 之后应出现的那一段）
_SETTLE_PROFILE_CASES = {
    "option": (["--profile", "team dev"], None, None, " --profile 'team dev'"),
    "config-file": ([], None, "team dev", " --profile 'team dev'"),
    "environment": ([], "team dev", None, ""),
    "none": ([], None, None, ""),
}


@pytest.mark.parametrize("sentence", ["status-wait-undecidable", "settle-runs-listing-failure"])
@pytest.mark.parametrize("given", list(_SETTLE_PROFILE_CASES))
def test_cloud_settle_notice_commands_carry_only_a_profile_the_user_gave(given, sentence, cloud, capsys, monkeypatch, tmp_path):
    """处置方说明里给的查看命令与提交时给的经同一处拼出（ADR 0041 决策六「照抄的云端命令」一条）：命令行选项或项目配置文件给的 profile
    随命令给出，值带空格时加引号；只在环境变量 AWS_PROFILE 里的不带，给出的命令里没有它的名字；都没有给时也不带。两句：等待中的
    status --wait 读不出期限（不等待，给出只查看它的命令），与不给 run 标识的 settle-runs 在结束写失败时给出的查看命令。这个 profile 写在
    临时的凭证文件里，请求照常由 moto 接住；项目配置文件只取用例自己写的。"""
    options, env_profile, config_profile, shown = _SETTLE_PROFILE_CASES[given]
    credentials = tmp_path / "credentials"
    credentials.write_text("[team dev]\naws_access_key_id = testing\naws_secret_access_key = testing\n", encoding="utf-8")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(credentials))
    monkeypatch.delenv("GHERKAI_CONFIG", raising=False)
    monkeypatch.chdir(tmp_path)
    if env_profile is not None:
        monkeypatch.setenv("AWS_PROFILE", env_profile)
    if config_profile is not None:
        config = tmp_path / "gherkai.toml"
        config.write_text(f'[common]\nprofile = "{config_profile}"\n', encoding="utf-8")
        options = [*options, "--config", str(config)]
    if sentence == "status-wait-undecidable":
        cloud.run(R5, PAST)
        cloud.table.delete_item(Key={"run_id": R5, "item_type": "META"})  # 期限读不出：不等待，给出只查看它的命令
        rc, out, err = _main(capsys, "status", R5, *CLOUD, *options, "--wait")
        assert (rc, out) == (2, "")
        assert err.splitlines()[-1].endswith(
            f"只查看它现在的状态可用 gherkai status {R5} --backend cloud --prefix {PREFIX} --region us-east-1{shown} "
            "--report-dir reports。")
    else:
        cloud.run(R5, FUTURE)
        cloud.run(R4, PAST)
        error = _end_write_error("throttled")
        monkeypatch.setattr(compose, "_make_ddb_table", _table_failing_the_end_write(error, run_id=R4))
        rc, out, err = _main(capsys, "settle-runs", *CLOUD, *options, "--json")
        assert rc == 2
        assert _one_line(err) == (f"读写 run {R4} 的记录失败：{error}。上面列出的已处理完，不确定出错的那个有没有被记为已结束"
                                  f"（可用 gherkai status {R4} --backend cloud --prefix {PREFIX} --region us-east-1{shown} "
                                  "--report-dir reports 查看），其余的没有改动；读写被限流，请稍后重新执行同一条命令。")
    assert ("team dev" in err) is bool(shown)


def test_cloud_explain_wait_command_runs_as_given_with_a_non_default_report_prefix(cloud, capsys, monkeypatch, tmp_path):
    """后端用了缺省之外的报告前缀时，explain 给出的 `status --wait` 命令带着这条命令的 `--report-dir`，照抄即可执行（ADR 0042 决策四；
    ADR 0041 决策六「照抄的云端命令」一条）：等待中的 status --wait 与后端比对报告前缀一致，照常把已过期限的 run 记为已结束、按判定给
    退出码。命令里不带它时，照抄的命令取内建缺省、与后端不一致，以退出码 2 结束。项目配置文件只取用例自己写的（这里没有）：去掉
    GHERKAI_CONFIG、切到临时目录，执行测试的机器上的配置文件不会另给报告前缀。"""
    import shlex

    monkeypatch.delenv("GHERKAI_CONFIG", raising=False)
    monkeypatch.chdir(tmp_path)
    cloud.lam.env = {KICKER: {"REPORT_DIR": "custom"}, RECONCILER: {"REPORT_DIR": "custom"}}
    cloud.run(R5, PAST)
    rc, out, err = _main(capsys, "explain", R5, *CLOUD, "--report-dir", "custom")
    assert (rc, out) == (0, "")
    expected = (f"gherkai status {R5} --backend cloud --prefix {PREFIX} --region us-east-1 --report-dir custom --wait")
    assert err.splitlines() == [f"判定明细尚未落地，可先用 {expected} 等到终态"]
    program, *argv = shlex.split(expected)
    assert program == "gherkai"
    at = argv.index("--report-dir")
    rc, out, err = _main(capsys, *argv[:at], *argv[at + 2:])  # 去掉报告前缀：取内建缺省，与后端不一致
    assert (rc, out) == (2, "") and cloud.writer.load_run_state(R5).status is Status.RUNNING
    rc, out, err = _main(capsys, *argv)
    assert rc == 1 and cloud.writer.load_run_state(R5).status is Status.ABORTED, err
    written = cloud.s3.list_objects_v2(Bucket=BUCKET, Prefix=f"custom/{R5}/").get("Contents", [])
    assert written and cloud.reports(R5) == []  # 报告写在后端所用的前缀之下


def test_cloud_status_shows_a_finished_run_whose_detached_mark_is_not_a_boolean(cloud, capsys):
    """已结束（passed）的 run 的 STATE 里后台执行标记不是布尔（"yes"）：这一项只有清单要显示，清单按无法读取列出这一行；同一条记录上
    不带 --wait 的 status（人读与 --json）照常显示它的终态，退出码按终态取 0。"""
    from gherkai_core.model import JobState
    from gherkai_core.run_status import CommitOutcome

    cloud.run(R5, FUTURE, claim=("a", "b"))
    claimed = "2030-01-01T12:00:00+00:00"  # 认领时刻是 NOW
    assert cloud.writer.commit_job_states(R5, [JobState("a", Status.PASSED, claimed_at=claimed),
                                               JobState("b", Status.PASSED, claimed_at=claimed)],
                                          ended_at="t9") is CommitOutcome.ENDED_RUN
    cloud.table.put_item(Item={**cloud.item(R5), "detached": "yes"})
    rc, out, err = _main(capsys, "list-runs", *CLOUD, "--json")
    assert (rc, err) == (0, "")
    assert json.loads(out)["runs"] == [{"run_id": R5, "unreadable": True, "cli_version": None, "run_record_format_version": 2}]
    reports, record = f"s3://{BUCKET}/reports/{R5}", f"ddb://{TABLE}/{R5}"
    rc, out, err = _main(capsys, "status", R5, *CLOUD)
    assert rc == 0
    assert out == (f"run {R5}: passed\n"
                   "╭──────────┬────────┬─────────╮\n"
                   "│ scope_id │ 状态   │ session │\n"
                   "├──────────┼────────┼─────────┤\n"
                   "│ a        │ passed │ -       │\n"
                   "│ b        │ passed │ -       │\n"
                   "╰──────────┴────────┴─────────╯\n"
                   "ended_at=t9\n")
    assert err == f"\n报告: {reports}/index.html\n运行元信息: {record}#META、{record}#STATE\n判定明细: {reports}/jobs/\n"
    rc, out, err = _main(capsys, "status", R5, *CLOUD, "--json")
    assert (rc, err) == (0, "")
    assert json.loads(out) == {
        "run_id": R5, "status": "passed", "started_at": "t0", "ended_at": "t9", "claim_count": 2,
        "jobs": [{"scope_id": "a", "status": "passed", "session_id": None, "claimed_at": claimed},
                 {"scope_id": "b", "status": "passed", "session_id": None, "claimed_at": claimed}],
        "deadline_at": "2030-01-02T12:00:00+00:00",  # 运行期限是 FUTURE
        "artifacts": {"run_meta": f"{record}#META", "run_state": f"{record}#STATE", "jobs_dir": f"{reports}/jobs/",
                      "report_index": f"{reports}/index.html"}}


def test_cloud_status_with_and_without_wait_and_explain_say_the_same_thing_about_an_unreadable_state(cloud, capsys):
    """运行态读不出：不带 --wait 的 status、等待中的 --wait 与 explain 都以退出码 2 结束、同一句说明（请部署方核对运行状态表里的这条记录），
    不打回溯；--wait 不比对、不等待、不改动记录。"""
    cloud.run(R5, PAST)
    cloud.table.update_item(Key={"run_id": R5, "item_type": "STATE"}, UpdateExpression="SET #j = :v",
                            ExpressionAttributeNames={"#j": "jobs"}, ExpressionAttributeValues={":v": "坏了"})
    before = cloud.item(R5)
    said = set()
    for argv in (["status", R5], ["status", R5, "--wait"], ["explain", R5]):
        rc, out, err = _main(capsys, *argv, *CLOUD)
        assert (rc, out) == (2, "") and "Traceback" not in err
        [line] = err.splitlines()
        said.add(line)
    [line] = said
    assert line.startswith(f"run {R5} 的运行状态记录读不出（") and line.endswith(
        f"本命令不能显示它：settle-runs 与 status --wait 不改动这条记录，请部署方核对运行状态表 {TABLE} 里这个 run 的记录。")
    reason = line[line.index("（") + 1:line.index("），本命令不能显示它")]
    assert "job 清单" in reason
    assert "形态不对" in reason  # jobs 在而不是 Map：不只说缺失
    assert cloud.item(R5) == before and cloud.lam.calls == []


# STATE 条目里字符串属性类型不对的几种改法（数值读回是 Decimal，json.dumps 也过不去）
_WRONGLY_TYPED = {
    "run-message-a-number": lambda item: item.update(message=Decimal(5)),
    "session-id-a-number": lambda item: item["jobs"]["a"].update(session_id=Decimal(7)),
    "started-at-a-map": lambda item: item.update(started_at={"t": "t0"}),
}
# 括号里那一句要说到的各项：所属的 job（job 条目里的字段）、字段名、规则
_WRONGLY_TYPED_NAMED = {
    "run-message-a-number": ("message", "须为字符串"),
    "session-id-a-number": ("job a", "session_id", "须为字符串"),
    "started-at-a-map": ("started_at", "须为字符串"),
}


@pytest.mark.parametrize("finished", [True, False], ids=["finished", "unfinished"])
@pytest.mark.parametrize("damage", list(_WRONGLY_TYPED))
def test_cloud_wrongly_typed_state_field_is_unreadable_alike_for_status_and_explain(damage, finished, cloud, capsys,
                                                                                    monkeypatch):
    """STATE 里的字符串属性类型不对（run 级说明或会话标识是数值、开始时刻是 Map）：不带 --wait 的 status（人读与 --json）、等待中的
    status --wait 与 explain 都以退出码 2 结束、同一句说明（请部署方核对运行状态表里的这条记录）、标准输出为空、不打回溯，已结束的 run
    也是如此；settle-runs 对已结束的给 already_finished，对未结束的给 unreadable；不比对报告前缀，记录不变。"""
    cloud.run(R5, PAST)
    if finished:
        assert cloud.writer.end_run(R5, RUN_ENDINGS["settle-past-deadline"], ended_at="t") is True
    item = cloud.item(R5)
    _WRONGLY_TYPED[damage](item)
    cloud.table.put_item(Item=item)
    before = cloud.item(R5)
    monkeypatch.setattr(time, "sleep", lambda s: pytest.fail("运行态读不出与已结束的 run 都不等待"))
    said = set()
    for argv in (["status", R5], ["status", R5, "--json"], ["status", R5, "--wait"], ["status", R5, "--wait", "--json"],
                 ["explain", R5]):
        rc, out, err = _main(capsys, *argv, *CLOUD)
        assert (rc, out) == (2, "") and "Traceback" not in err, (argv, err)
        [line] = err.splitlines()
        said.add(line)
    [line] = said
    assert line.startswith(f"run {R5} 的运行状态记录读不出（") and "须为字符串" in line and line.endswith(
        f"本命令不能显示它：settle-runs 与 status --wait 不改动这条记录，请部署方核对运行状态表 {TABLE} 里这个 run 的记录。")
    reason = line[line.index("（") + 1:line.index("），本命令不能显示它")]
    for named in _WRONGLY_TYPED_NAMED[damage]:
        assert named in reason, (named, reason)
    rc, out, err = _main(capsys, "settle-runs", R5, *CLOUD, "--json")
    assert (rc, err) == (0, "")
    assert json.loads(out)["runs"] == [{"run_id": R5, "outcome": "skipped",
                                        "reason": "already_finished" if finished else "unreadable"}]
    assert cloud.item(R5) == before and cloud.lam.calls == []


# 对已结束的 run 的 STATE 条目的改动：run 级状态之外的部分坏了
_REST_DAMAGE = {
    "job-status-unknown": lambda item: item["jobs"]["a"].update(status="queued"),
    "without-jobs": lambda item: item.pop("jobs"),
    "jobs-not-a-container": lambda item: item.update(jobs="坏了"),
    "claim-count-not-an-integer": lambda item: item.update(claim_count="many"),
}


def _finished_with_a_damaged_rest(cloud, damage: str) -> None:
    """R5 按期限结束（aborted）之后，按 damage 改坏 STATE 里 run 级状态之外的部分；状态分组改回 live，不给 run 标识时经 live 分组列举
    找得到它、读回的是终态（不合约定的记录，状态分组与状态不符）。"""
    cloud.run(R5, PAST)
    assert cloud.writer.end_run(R5, RUN_ENDINGS["settle-past-deadline"], ended_at="t") is True
    item = cloud.item(R5)
    _REST_DAMAGE[damage](item)
    cloud.table.put_item(Item={**item, "status_group": "live"})


def _count_state_reads(monkeypatch) -> list:
    """组合根造的 runs 表句柄：记下每一次读 STATE 的 GetItem（记 run 标识），请求照常交给 moto。在请求发出的那一层数（这张表的
    client 组装请求之前）：经表对象与经低层 client 发出的都数得到。"""
    real_table = compose._make_ddb_table
    reads: list = []

    def record(params, **_):
        key = {k: (next(iter(v.values())) if isinstance(v, dict) else v) for k, v in params["Key"].items()}
        if key.get("item_type") == "STATE":
            reads.append(key["run_id"])

    def make(name, *, region, profile):
        table = real_table(name, region=region, profile=profile)
        table.meta.client.meta.events.register("before-parameter-build.dynamodb.GetItem", record)
        return table

    monkeypatch.setattr(compose, "_make_ddb_table", make)
    return reads


@pytest.mark.parametrize("damage", list(_REST_DAMAGE))
def test_cloud_settle_runs_given_a_finished_run_whose_rest_cannot_be_parsed_skips_it_as_already_finished(damage, cloud, capsys,
                                                                                                         monkeypatch):
    """run 级状态已是终态、其余部分解析不了（ADR 0054 决策六末条）：给出 run 标识时跳过、原因是已结束，人读、--json 与 --dry-run 都一样，
    不说记录读不出；这次处置只读一次 STATE。不给 run 标识时经 live 分组列举到它、读回的是终态，不在处置范围里，同一条判断。不比对报告
    前缀，记录不变。"""
    _finished_with_a_damaged_rest(cloud, damage)
    before = cloud.item(R5)
    reads = _count_state_reads(monkeypatch)
    for flags in ([], ["--dry-run"]):
        reads.clear()
        rc, out, err = _main(capsys, "settle-runs", R5, *CLOUD, *flags)
        line = next(ln for ln in out.splitlines() if R5 in ln)
        assert (rc, err) == (0, "") and [c.strip() for c in line.split("│")[1:-1]] == [R5, "跳过", "已结束"]
        assert reads == [R5]
    for flags in (["--json"], ["--dry-run", "--json"]):
        reads.clear()
        rc, out, err = _main(capsys, "settle-runs", R5, *CLOUD, *flags)
        assert (rc, err) == (0, "")
        assert json.loads(out)["runs"] == [{"run_id": R5, "outcome": "skipped", "reason": "already_finished"}]
        assert reads == [R5]
    rc, out, err = _main(capsys, "settle-runs", *CLOUD, "--json")
    assert (rc, err) == (0, "") and json.loads(out)["runs"] == []
    assert cloud.item(R5) == before and cloud.lam.calls == []


@pytest.mark.parametrize("machine", [False, True], ids=["text", "json"])
@pytest.mark.parametrize("damage", list(_REST_DAMAGE))
def test_cloud_status_wait_on_a_finished_run_whose_rest_cannot_be_parsed_shows_it_like_status(damage, machine, cloud, capsys,
                                                                                             monkeypatch):
    """run 级状态已是终态、其余部分解析不了：等待中的 status --wait 的处置给出已结束（不等待、不比对报告前缀、不说本命令处置了它），随后照
    不带 --wait 的 status 的规则显示（ADR 0054 决策八「等待中的 status --wait」）：完整的运行态读不出，退出码、标准输出与标准错误都与不带
    --wait 的 status 相同，explain 同一句，不打回溯；记录不变。"""
    _finished_with_a_damaged_rest(cloud, damage)
    before = cloud.item(R5)
    monkeypatch.setattr(time, "sleep", lambda s: pytest.fail("已结束的 run 不等待"))
    real_settle, reasons = settle.settle_run, []

    def settle_run(*args, **kw):
        r = real_settle(*args, **kw)
        reasons.append(r.reason)
        return r

    monkeypatch.setattr(settle, "settle_run", settle_run)
    reads = _count_state_reads(monkeypatch)
    json_flag = ["--json"] if machine else []
    waited = _main(capsys, "status", R5, *CLOUD, "--wait", *json_flag)
    assert reasons == [settle.Reason.ALREADY_FINISHED]
    assert reads == [R5, R5]  # 处置读一次，显示读一次
    assert waited == _main(capsys, "status", R5, *CLOUD, *json_flag)
    rc, out, err = waited
    assert (rc, out) == (2, "") and "Traceback" not in err
    [line] = err.splitlines()
    assert line.startswith(f"run {R5} 的运行状态记录读不出（") and line.endswith(
        f"本命令不能显示它：settle-runs 与 status --wait 不改动这条记录，请部署方核对运行状态表 {TABLE} 里这个 run 的记录。")
    assert _main(capsys, "explain", R5, *CLOUD) == (2, "", err)
    if damage in ("without-jobs", "jobs-not-a-container"):
        # jobs 缺失或不是 Map：括号里是公共部分对 jobs 读不出的那一句，不带解释器的报错原文
        assert line.startswith(f"run {R5} 的运行状态记录读不出（job 清单缺失或形态不对），")
        assert not any(raw in line for raw in ("indices", "has no attribute", "'jobs'"))
    if damage == "job-status-unknown":
        # job 的状态不是认得的取值：括号里点名这个 job 与读不出的是它的状态，不带枚举的报错原文
        assert line.startswith(f"run {R5} 的运行状态记录读不出（运行态里 job a 的状态缺失或不是认得的状态值），"), line
        assert "is not a valid" not in line
    assert cloud.item(R5) == before and cloud.lam.calls == []


def _damaged_just_before_the_end_write(cloud, monkeypatch) -> list:
    """钩在结束写入口上（处置读运行态之后、结束写之前）：第一次结束写之前把 STATE 改成 run 级状态已是终态（aborted）、其余部分解析不了
    （没有 jobs）的条目，再交给真实的结束写；返回改后的条目（改过之后才有一项）。"""
    from gherkai_core.adapters.run_store.ddb import DynamoDBRunStore

    real_end_run = DynamoDBRunStore.end_run
    damaged: list = []

    def end_run(self, run_id, ending, *, ended_at):
        if not damaged:
            item = cloud.item(run_id)
            item.pop("jobs")
            item.update(status="aborted", status_group="aborted")
            cloud.table.put_item(Item=item)
            damaged.append(cloud.item(run_id))
        return real_end_run(self, run_id, ending, ended_at=ended_at)

    monkeypatch.setattr(DynamoDBRunStore, "end_run", end_run)
    return damaged


def test_cloud_settle_runs_finds_a_run_ended_with_a_damaged_rest_before_its_end_write_already_finished(cloud, capsys,
                                                                                                     monkeypatch):
    """处置读运行态之后、结束写之前，别处把这个 run 记为已结束、记录随后被改坏（run 级状态已是终态，其余部分解析不了）：结束写按已结束
    写不成、不改记录，重读按 run 级状态读出已结束（ADR 0054 决策六末条），给出 already_finished；记录不变。交错用钩子固定在结束写入口上。"""
    cloud.run(R5, PAST)
    damaged = _damaged_just_before_the_end_write(cloud, monkeypatch)
    rc, out, err = _main(capsys, "settle-runs", R5, *CLOUD, "--json")
    assert (rc, err) == (0, "")
    assert json.loads(out)["runs"] == [{"run_id": R5, "outcome": "skipped", "reason": "already_finished"}]
    assert damaged and cloud.item(R5) == damaged[0] and cloud.reports(R5) == []


@pytest.mark.parametrize("machine", [False, True], ids=["text", "json"])
def test_cloud_status_wait_finds_a_run_ended_with_a_damaged_rest_before_its_end_write_already_finished(machine, cloud, capsys,
                                                                                                     monkeypatch):
    """等待中的 status --wait 在同一交错下：这次处置给出已结束，不说本命令把它记为已结束，随后照不带 --wait 的 status 的规则显示（完整
    的运行态读不出，退出码、标准输出与标准错误都与不带 --wait 的 status 相同）；记录不变。"""
    cloud.run(R5, PAST)
    damaged = _damaged_just_before_the_end_write(cloud, monkeypatch)
    real_settle, reasons = settle.settle_run, []

    def settle_run(*args, **kw):
        r = real_settle(*args, **kw)
        reasons.append(r.reason)
        return r

    monkeypatch.setattr(settle, "settle_run", settle_run)
    monkeypatch.setattr(time, "sleep", lambda s: pytest.fail("已结束的 run 不等待"))
    json_flag = ["--json"] if machine else []
    waited = _main(capsys, "status", R5, *CLOUD, "--wait", *json_flag)
    assert reasons == [settle.Reason.PAST_DEADLINE, settle.Reason.ALREADY_FINISHED]  # 第一次只判定、不写，比对报告前缀之后才写
    assert waited == _main(capsys, "status", R5, *CLOUD, *json_flag)
    rc, out, err = waited
    assert (rc, out) == (2, "") and "本命令已把" not in err and "Traceback" not in err
    assert damaged and cloud.item(R5) == damaged[0] and cloud.reports(R5) == []


# 结束写之前把未结束的 run 的 STATE 改成公共部分读不出的几种改法（run 级状态照旧未结束）：(更新表达式, 属性名占位, 取值)
_UNREADABLE_BEFORE_THE_END_WRITE = {
    "write-seq-not-an-integer": ("SET write_seq = :v", None, {":v": "x"}),
    "jobs-not-a-container": ("SET #j = :v", {"#j": "jobs"}, {":v": "坏了"}),
    "job-status-unknown": ("SET #j.a.#s = :v", {"#j": "jobs", "#s": "status"}, {":v": "queued"}),
}
# 上面几种改法下括号里那一句要说到的各项：读不出的那一项与实际的情形（值在而形态不对、不是认得的取值，不只说缺失）
_UNREADABLE_BEFORE_THE_END_WRITE_NAMED = {
    "write-seq-not-an-integer": ("写入序号", "不是整数"),
    "jobs-not-a-container": ("job 清单", "形态不对"),
    "job-status-unknown": ("某个 job 的状态", "不是认得的状态值"),
}


@pytest.mark.parametrize("entry", ["status-wait", "settle-runs"])
@pytest.mark.parametrize("damage", list(_UNREADABLE_BEFORE_THE_END_WRITE))
def test_cloud_run_made_unreadable_just_before_its_end_write_is_said_alike_by_status_wait_and_status(damage, entry, cloud,
                                                                                                    capsys, monkeypatch):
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
        waited = _main(capsys, "status", R5, *CLOUD, "--wait")
        assert waited == _main(capsys, "status", R5, *CLOUD)
        rc, out, err = waited
        assert (rc, out) == (2, "") and "Traceback" not in err
        assert err.startswith(f"run {R5} 的运行状态记录读不出（") and "这次没有改写它" not in err
        reason = err[err.index("（") + 1:err.index("），本命令不能显示它")]
        for named in _UNREADABLE_BEFORE_THE_END_WRITE_NAMED[damage]:
            assert named in reason, (named, reason)
    else:
        rc, out, err = _main(capsys, "settle-runs", R5, *CLOUD, "--json")
        assert (rc, err) == (0, "")
        assert json.loads(out)["runs"] == [{"run_id": R5, "outcome": "skipped", "reason": "unreadable"}]
    assert damaged and cloud.item(R5) == damaged[0] and cloud.reports(R5) == []


def test_cloud_commands_say_the_same_about_an_unfinished_run_whose_common_part_cannot_be_read(cloud, capsys, monkeypatch):
    """未结束的 run 的写入序号不是整数（公共部分读不出，本格式解析得了也一样）：不带 --wait 的 status、等待中的 --wait 与 explain 都以
    退出码 2 结束、同一句「运行状态记录读不出」，不打回溯（ADR 0054 决策八「等待中的 status --wait」：说明与不带 --wait 的 status
    相同）；settle-runs 给出 unreadable、退出码 0；都不改动记录。"""
    cloud.run(R5, PAST)
    cloud.table.update_item(Key={"run_id": R5, "item_type": "STATE"}, UpdateExpression="SET write_seq = :v",
                            ExpressionAttributeValues={":v": "x"})
    before = cloud.item(R5)
    monkeypatch.setattr(time, "sleep", lambda s: pytest.fail("运行态读不出的 run 不等待"))
    said = set()
    for argv in (["status", R5], ["status", R5, "--wait"], ["explain", R5]):
        rc, out, err = _main(capsys, *argv, *CLOUD)
        assert (rc, out) == (2, "") and "Traceback" not in err
        [line] = err.splitlines()
        said.add(line)
    [line] = said
    assert line == (f"run {R5} 的运行状态记录读不出（写入序号不是整数），本命令不能显示它：settle-runs 与 status --wait 不改动这条记录，"
                    f"请部署方核对运行状态表 {TABLE} 里这个 run 的记录。")
    rc, out, err = _main(capsys, "settle-runs", R5, *CLOUD, "--json")
    assert (rc, err) == (0, "")
    assert json.loads(out)["runs"] == [{"run_id": R5, "outcome": "skipped", "reason": "unreadable"}]
    assert cloud.item(R5) == before and cloud.lam.calls == []


def test_cloud_status_wait_jobs_object_that_cannot_be_fetched_is_a_record_failure(cloud, capsys, monkeypatch):
    """处置时取不到 jobs 对象：按读写记录失败以 2 结束，说明本命令没有把它记为已结束，凭证与权限那一句之后补半句；不改动记录。键已被删去
    （有列举权限时得到「键不存在」）与得到拒绝访问（没有列举权限时缺键得到的就是它）给出同一句，不随部署方授没授列举权限而变。"""
    from botocore.exceptions import ClientError

    cloud.run(R5, PAST)
    key = cloud.jobs_key(R5)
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
    rc, out, err = _main(capsys, "status", R5, *CLOUD, "--wait")
    assert (rc, out, err.splitlines()) == (2, "", [expected])
    monkeypatch.setattr(compose, "_make_s3_client", real_client)
    cloud.s3.delete_object(Bucket=BUCKET, Key=key)
    rc, out, err = _main(capsys, "status", R5, *CLOUD, "--wait")
    assert (rc, out, err.splitlines()) == (2, "", [expected])
    assert cloud.item(R5) == before


def test_cloud_explain_reads_the_jobs_object_and_lists_the_jobs_a_settle_ended(cloud, capsys, monkeypatch):
    """`explain --backend cloud` 经生产的 DynamoDBRunStore 读整份运行定义，按头里的地址对 `definitions/` 下的 jobs 对象发一次 GetObject
    （ADR 0042 决策四「数据来源」段）：settle-runs 结束的 run 里 a（执行中、记 aborted）与 b（没有启动、记 skipped）都没有判定明细，
    以 job 定义为骨架列出，状态与说明取运行态。b 没有认领时刻：不补取，文本不指去看 worker 日志。"""
    from gherkai_core.model import JobState

    cloud.run(R5, PAST)
    # a 在执行中记下过会话标识：被处置记为 aborted 之后，骨架里的会话标识取运行态
    assert cloud.writer.update_job_state(R5, JobState("a", Status.RUNNING, session_id="sess-a",
                                                      claimed_at=instant_to_iso(NOW))) is True
    assert _main(capsys, "settle-runs", R5, *CLOUD)[0] == 0
    key = cloud.jobs_key(R5)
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
    rc, out, err = _main(capsys, "explain", R5, *CLOUD, "--json")
    assert rc == 0 and err == "" and gets == [key] and key.startswith(names.DEFINITIONS_PREFIX)
    a, b = json.loads(out)["scopes"]
    ending = RUN_ENDINGS["settle-past-deadline"]
    assert (a["scope_id"], a["status"], a["message"], a["engine"]) == ("a", "aborted", ending.aborted_message, "midscene")
    assert (b["scope_id"], b["status"], b["message"], b["aborted_hint"]) == ("b", "skipped", ending.skipped_message, None)
    assert (a["session_id"], b["session_id"]) == ("sess-a", None)
    assert [st["record_missing"] for sc in (a, b) for scen in sc["scenarios"] for st in scen["steps"]] == [True, True]
    assert a["aborted_hint"] is not None  # 认领过的 a 要补取；这个后端没有 events 表，原因写进这一项
    rc, out, err = _main(capsys, "explain", R5, *CLOUD)
    part_a, part_b = out.split("scope b ")
    assert rc == 0 and "诊断细节见 worker 日志" in part_a and "诊断细节见 worker 日志" not in part_b
    assert "scope a  engine=midscene  status=aborted  session=sess-a" in part_a and "session=" not in part_b


def test_cloud_explain_exits_2_when_the_run_state_is_there_and_the_submission_record_is_not(cloud, capsys):
    """运行态在而提交记录（META 条目）已不在：读不到任何 job 定义，explain 以退出码 2 结束、stdout 为空，不显示半份结果；说明给出只查看
    这个 run 的 status 整条命令，带云端的定位参数（ADR 0042 决策四「数据来源」段）。"""
    cloud.run(R5, PAST)
    assert _main(capsys, "settle-runs", R5, *CLOUD)[0] == 0
    cloud.table.delete_item(Key={"run_id": R5, "item_type": "META"})
    assert cloud.item(R5) is not None  # 运行态仍在
    for flags in ((), ("--json",)):
        rc, out, err = _main(capsys, "explain", R5, *CLOUD, *flags)
        assert (rc, out) == (2, ""), flags
        assert err.splitlines() == [f"run {R5} 的提交记录不存在，读不到它的 job 定义，本命令不能显示它；"
                                    f"只查看它现在的状态可用 gherkai status {R5} --backend cloud --prefix {PREFIX} --region us-east-1 "
                                    "--report-dir reports。"], flags


@pytest.mark.parametrize("value", [..., None, str(WORKER_PROTOCOL_VERSION), float(WORKER_PROTOCOL_VERSION), True],
                         ids=["absent", "null", "a-string", "a-float", "a-bool"])
def test_cloud_explain_of_a_definition_whose_worker_protocol_version_is_malformed_exits_2(value, cloud, capsys):
    """运行定义里的 worker_protocol_version 缺键、为 null 或不是整数（ADR 0037 决策 7 总则 1、「查看与处置的出口」）：云端 explain 读整份
    运行定义时认出这个定义违约，人读与 --json 都以退出码 2 结束、只说这条提交记录读不出（与本机同一句），不按协议版本不同处理；只读头的
    status 不读它，照常显示。记录不变。"""
    cloud.run(R5, FUTURE)
    head = cloud.item(R5, "META")
    meta = json.loads(head["meta_json"])
    if value is ...:
        del meta["worker_protocol_version"]
    else:
        meta["worker_protocol_version"] = value
    head["meta_json"] = json.dumps(meta, ensure_ascii=False)
    cloud.table.put_item(Item=head)
    before = cloud.item(R5)
    for flags in ((), ("--json",)):
        rc, out, err = _main(capsys, "explain", R5, *CLOUD, *flags)
        assert (rc, out) == (2, ""), flags
        assert err.splitlines() == [f"run {R5} 的提交记录不完整或形态不对，本命令不能显示它。"], flags
    assert _main(capsys, "status", R5, *CLOUD)[0] == 0
    assert cloud.item(R5) == before


@pytest.mark.parametrize("read", ["peek_definition_header", "read_head", "load_run_state"])
def test_cloud_explain_says_the_same_thing_about_an_aws_error_on_any_read_of_the_runs_table(read, cloud, capsys, monkeypatch):
    """explain 在 runs 表上的几次读（只取头、读整份运行定义时读头、读运行态）得到同一种 AWS 错误：都以退出码 2 结束、同一句说明，不随
    出错的是哪一次读而变；取 jobs 对象失败另是处置方的那一句（见上一条）。"""
    from botocore.exceptions import ClientError

    from gherkai_core.adapters.run_store.ddb import DynamoDBRunStore

    cloud.run(R5, PAST)

    def denied(self, run_id):
        raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": "denied"}}, "GetItem")

    monkeypatch.setattr(DynamoDBRunStore, read, denied)
    rc, out, err = _main(capsys, "explain", R5, *CLOUD, "--json")
    assert (rc, out) == (2, "") and err.splitlines() == [
        "explain --backend cloud 云端不可达（表/凭证/region）：An error occurred (AccessDeniedException) when calling the GetItem "
        "operation: denied"]


@pytest.mark.parametrize("how", ["denied", "deleted"])
def test_cloud_explain_exits_2_without_the_jobs_object(how, cloud, capsys, monkeypatch):
    """取不到 jobs 对象（得到拒绝访问，或键已被删去而得到「键不存在」）：explain 以退出码 2 结束、stdout 为空，不显示半份结果；说明与
    处置方取不到它时同一句的原错误与怎么办，不随部署方授没授列举权限而变（ADR 0030 决定六「jobs 对象取不到时」一项）。"""
    from botocore.exceptions import ClientError

    cloud.run(R5, PAST)
    assert _main(capsys, "settle-runs", R5, *CLOUD)[0] == 0
    key = cloud.jobs_key(R5)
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
    rc, out, err = _main(capsys, "explain", R5, *CLOUD, "--json")
    assert (rc, out) == (2, "") and err.splitlines() == [
        f"读取 run {R5} 的记录失败：取不到这个 run 的提交记录里的 job 列表（s3://{BUCKET}/{key}）。本命令不能显示它；"
        "请检查凭证、权限与 region 后重新执行；权限无误时，可能是这个 run 的提交记录已不完整。"]


@pytest.mark.parametrize("tamper", _DETAIL_TAMPERS, ids=lambda t: t.__name__.removeprefix("_tamper_"))
def test_cloud_explain_of_a_detail_that_is_there_but_cannot_be_parsed_says_so_through_the_real_result_store(tamper, cloud,
                                                                                                            capsys):
    """被点名的判定明细在产物桶里、内容解析不了（判定轴上的键缺席或取值在封闭集合之外，ADR 0037 决策 7「读的一方」）：explain 经生产的
    `S3ResultStore` 从 moto 的桶里取到这一份，说它内容不完整或形态不对，不说它不在存放处、可能已被删除；人读与 --json 都以退出码 2
    结束、标准输出为空、标准错误恰是点名这个 job 的那一句（ADR 0041 决策七「不合约定的记录」①）。没受影响的 b 照常可读。期望的整句
    照 ADR 手写。"""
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
        assert _main(capsys, "explain", R5, *flags, *CLOUD) == (2, "", told), flags
    rc, out, err = _main(capsys, "explain", R5, "b", *CLOUD, "--json")
    assert (rc, err) == (0, "") and [sc["scope_id"] for sc in json.loads(out)["scopes"]] == ["b"]


@pytest.mark.parametrize("deleted", ["the-whole-run", "only-the-jobs-object"])
def test_cloud_status_wait_on_a_run_deleted_while_waiting(deleted, cloud, capsys, monkeypatch):
    """等待期间（第 2 次轮询之后）删去这个 run：头、运行态与 jobs 对象一起删去时是未找到 run；只删去 jobs 对象时是取不到 job 列表的读写
    记录失败（凭证与权限那一句加半句）。两者都以退出码 2 结束。"""
    cloud.run(R5, FUTURE)
    key = cloud.jobs_key(R5)

    def delete(n):
        if n != 2:
            return
        if deleted == "the-whole-run":
            for kind in ("META", "STATE"):
                cloud.table.delete_item(Key={"run_id": R5, "item_type": kind})
        cloud.s3.delete_object(Bucket=BUCKET, Key=key)

    polls = _no_sleep(monkeypatch, delete)
    rc, out, err = _main(capsys, "status", R5, *CLOUD, "--wait")
    assert (rc, out, len(polls)) == (2, "", 2)
    if deleted == "the-whole-run":
        assert _one_line(err) == f"未找到 run：{R5}（--prefix、--region 与所用的 profile 是否与提交这个 run 的 submit 一致？）"
    else:
        assert _one_line(err) == (
            f"读写 run {R5} 的记录失败：取不到这个 run 的提交记录里的 job 列表（s3://{BUCKET}/{key}）。本命令没有把它记为已结束；"
            "请检查凭证、权限与 region 后重新执行；权限无误时，可能是这个 run 的提交记录已不完整。")


def _interrupt_during(monkeypatch, owner, name: str) -> list:
    """把模块 owner 上的一次云端读（name）换成：记下这时 SIGINT 的处理器，向本进程发一次真实的 SIGINT，再照常执行原来的读。"""
    real = getattr(owner, name)
    handlers: list = []

    def read(*a, **kw):
        handlers.append(signal.getsignal(signal.SIGINT))
        signal.raise_signal(signal.SIGINT)
        return real(*a, **kw)

    monkeypatch.setattr(owner, name, read)
    return handlers


def _installed(handler) -> bool:
    return isinstance(getattr(handler, "__self__", None), m._InterruptState)


def test_cloud_status_wait_installs_the_interrupt_handler_before_any_cloud_read(cloud, capsys, monkeypatch):
    """开始时、先于任何云端读（第一件是比云端后端接口版本）装上只记标志的处理器：那时收到的 Ctrl-C 只被记下，第一次处置（只判定）之后
    看到，说明没有改动、可以再执行同一条命令接着等待，退出码 130，不打回溯。"""
    cloud.run(R5, FUTURE)
    before = cloud.item(R5)
    handlers = _interrupt_during(monkeypatch, data_versions, "read_backend_data_versions")
    monkeypatch.setattr(time, "sleep", lambda s: pytest.fail("看到中断之后不再等待"))
    rc, out, err = _main(capsys, "status", R5, *CLOUD, "--wait")
    assert len(handlers) == 1 and _installed(handlers[0])
    assert (rc, out) == (130, "")
    assert _one_line(err) == f"已停止等待，本命令没有改动 run {R5} 的记录；可以再执行同一条命令接着等待。"
    assert cloud.item(R5) == before


@pytest.mark.parametrize(("owner", "read"), [(data_versions, "read_backend_data_versions"), (compose, "check_run_list_index")],
                         ids=["data-versions", "list-index"])
def test_cloud_settle_runs_installs_the_interrupt_handler_before_any_cloud_read(owner, read, cloud, capsys, monkeypatch):
    """不给 run 标识的 settle-runs：比云端后端接口版本或核对索引期间收到的 Ctrl-C 只被记下（处理器先于这两步装上），列举之后看到，
    不处置列出的 run，先输出（没有处理任何 run），再说明没有改动任何记录，退出码 130，不打回溯。"""
    cloud.run(R5, PAST)
    before = cloud.item(R5)
    handlers = _interrupt_during(monkeypatch, owner, read)
    rc, out, err = _main(capsys, "settle-runs", *CLOUD, "--json")
    assert len(handlers) == 1 and _installed(handlers[0])
    assert rc == 130 and json.loads(out)["runs"] == []
    assert _one_line(err) == m._SETTLE_STOPPED_BEFORE_ANY
    assert cloud.item(R5) == before and cloud.lam.calls == []


def test_cloud_status_wait_on_a_run_that_does_not_exist(cloud, capsys):
    rc, out, err = _main(capsys, "status", R5, *CLOUD, "--wait")
    assert (rc, out) == (2, "")
    assert err.splitlines() == [f"未找到 run：{R5}（--prefix、--region 与所用的 profile 是否与提交这个 run 的 submit 一致？）"]


@pytest.mark.parametrize(("signum", "rc"), [(signal.SIGINT, 130), (signal.SIGTERM, 143)], ids=["SIGINT", "SIGTERM"])
def test_cloud_status_wait_interrupted_while_waiting_changes_nothing(signum, rc, cloud, capsys, monkeypatch):
    """等待的间隔里收到中断（真实的信号）：不再处置，说明没有改动、可以再执行同一条命令接着等待，退出码按信号取。"""
    cloud.run(R5, FUTURE)
    before = cloud.item(R5)
    _no_sleep(monkeypatch, lambda n: signal.raise_signal(signum))
    got, out, err = _main(capsys, "status", R5, *CLOUD, "--wait")
    assert (got, out) == (rc, "") and "Traceback" not in err
    assert err.splitlines() == [f"已停止等待，本命令没有改动 run {R5} 的记录；可以再执行同一条命令接着等待。"]
    assert cloud.item(R5) == before


def test_cloud_status_wait_interrupted_during_its_settle_says_it_settled_with_a_cloud_command(cloud, capsys, monkeypatch):
    """处置中途收到 Ctrl-C：这次处置照样写成，之后不再显示，说明已记为已结束并给出带 --backend cloud --prefix、--region 与报告前缀的查看命令，130。"""
    cloud.run(R5, PAST)
    real = settle.settle_run

    def settle_run(target, run_id, *, clock, dry_run):
        if not dry_run:
            signal.raise_signal(signal.SIGINT)
        return real(target, run_id, clock=clock, dry_run=dry_run)

    monkeypatch.setattr(settle, "settle_run", settle_run)
    rc, out, err = _main(capsys, "status", R5, *CLOUD, "--wait")
    assert (rc, out) == (130, "")
    assert err.splitlines() == [f"已停止：本命令已把 run {R5} 记为已结束，可用 gherkai status {R5} --backend cloud --prefix {PREFIX} "
                                "--region us-east-1 --report-dir reports 查看。"]
    assert cloud.writer.load_run_state(R5).status is Status.ABORTED


def test_cloud_status_without_wait_interrupted_says_what_the_local_one_says(cloud, capsys, monkeypatch):
    """不带 --wait 的云端 status 被 Ctrl-C 打断：与本机同一句（本命令没有改动这个 run 的记录），130。"""
    cloud.run(R5, FUTURE)

    def interrupt(*a, **k):
        raise KeyboardInterrupt

    monkeypatch.setattr(m, "_show_status", interrupt)
    rc, out, err = _main(capsys, "status", R5, *CLOUD)
    assert (rc, out) == (130, "") and err.splitlines() == [f"已停止，本命令没有改动 run {R5} 的记录。"]


@pytest.mark.parametrize("code, remedy", [
    ("InternalServerError", "请检查网络与 region 之后重新执行"),
    ("ThrottlingException", "读写被限流，请稍后重新执行同一条命令"),
    ("AccessDeniedException", "请检查凭证、权限与 region 后重新执行"),
], ids=["other", "throttled", "denied"])
def test_cloud_status_wait_read_failure_midway_is_said_by_its_category(code, remedy, cloud, capsys, monkeypatch):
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
    polls = _no_sleep(monkeypatch)
    rc, out, err = _main(capsys, "status", R5, *CLOUD, "--wait")
    assert (rc, out) == (2, "") and len(polls) == 2 and "Traceback" not in err
    [line] = err.splitlines()
    assert line.startswith(f"读写 run {R5} 的记录失败：") and code in line
    assert line.endswith(f"本命令没有把它记为已结束；{remedy}。")
