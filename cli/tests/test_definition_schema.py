"""按 run 比记录格式版本在 CLI 的接线（ADR 0037 决策 7「各入口比什么」表「查看」一行）：status / explain 读任何别的东西之前先比这个
run 的 run 记录格式版本与本机的，不同即以退出码 2 结束，说明陈述两边的号、写出版本与本机的发行版本（句子在 core 一处拼出，写法与截断见
core 的 test_run_status.py）；云端只读 META 顶层三个属性。提交记录读得到而读不出（编码不对、不是 JSON 对象、形态违约）走同一个出口，
说明只陈述它读不出。等待中的 status --wait 只拦别的格式写出的 run，提交记录不存在或内容不合法的按期限读不出接着等待、可以被处置，处置
之后按不带 --wait 的显示规则结束。本机后台推进进程用自己生成的那份运行定义推进、不从记录读回，所以没有「读不到可用的运行定义」这一种
情形。

运行定义记下的 worker 协议版本（同一决策「运行定义记下 worker_protocol_version」一段）在三种建 run 的一方各核一次：前台 run 与本机
submit 读回整份 run_meta.json，云端 submit 在 moto 上执行全程（数据版本、资源 preflight、变体解析与建 run 都是生产代码对 moto 发出的
请求），读回整份 META 条目并比对发出的整份请求序列。真实 AWS 上受限角色的权限与时延不在这里。

后端的闸以 error 变体结束同格式的 run 之后，status 与 list-runs 给出的就是写进运行态的那一句原因（ADR 0031 决定三「结束写」小节）；
闸怎样写下它由 deploy_aws 的 test_lambda_handlers.py 核对。"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from gherkai_cli import __main__ as m
from gherkai_core.model import Job, RunMeta, Scenario, Step, Target
from gherkai_core.serialize import RUN_RECORD_FORMAT_VERSION
from gherkai_runtime import data_versions as _dv
from gherkai_runtime import detached

from _exits import (AwsRequest, Exit, FileOp, Table, Tree, aws_requests, cli_exit, file_ops, installed_as, json_doc,
                    parse_output, tree, typed)
from _inline_children import inline_children  # noqa: F401 —— 夹具：本机 submit 启动的后台推进进程在线程里执行
from test_backend_cloud import _write_feature
from test_main import _fake_schedule_factory, advanced  # noqa: F401 —— advanced 是夹具
from test_settle_cloud import CLOUD, FUTURE, PAST, R5, _spy_settles, _written_in_another_format, cloud  # noqa: F401 —— cloud 是夹具


def _seed_local_run(tmp_path: Path, monkeypatch) -> tuple[Path, str]:
    """用假 schedule 从命令行入口真实执行一次本机 run，落下本机这个 run 记录格式版本的 run_meta.json；返回 (报告目录, run_id)。这里只核
    run 执行成功（退出码 0），run 的输出由 run 自己的用例核对。"""
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
    reports = tmp_path / "reports"
    got = cli_exit(["run", str(_write_feature(tmp_path)), "--report-dir", str(reports), "--quiet"])
    assert got.code == 0, got
    run_dir = next(d for d in reports.iterdir() if d.is_dir())
    return reports, run_dir.name


def _read_record(path: Path):
    """读回被测代码写下的一份 JSON 记录（取字节、按 UTF-8 严格解码，按标准 JSON 读成值），给用例改写之后写回。"""
    return json_doc(path.read_bytes().decode("utf-8"), end="").value


def _rewrite_schema(reports: Path, run_id: str, version, cli_version="9.9.0") -> None:
    """改写 run_meta.json 头里的两项：version 为 None 即删去 schema_version，cli_version 为 `...` 即删去 cli_version。"""
    path = reports / run_id / "run_meta.json"
    d = _read_record(path)
    if version is None:
        d.pop("schema_version")
    else:
        d["schema_version"] = version
    if cli_version is ...:
        d.pop("cli_version")
    else:
        d["cli_version"] = cli_version
    path.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")


def _as_detached_run_in_progress(reports: Path, run_id: str) -> Path:
    """把前台 run 产出的 seed 改成 submit 提交、推进到一半的形态：带后台执行的标记，run 与各 job 都在执行、没有结束时刻（模拟后台推进
    进程中途被结束），执行中的 job 也就没有点名判定明细。返回运行态文件的路径。"""
    path = reports / run_id / "run_state.json"
    st = _read_record(path)
    st["status"] = "running"
    st["detached"] = True
    st.pop("ended_at", None)
    for job in st["jobs"]:
        job["status"] = "running"
        job.pop("result_id", None)
    path.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
    return path


def _drop_a_target_key(reports: Path, run_id: str) -> None:
    """同版本下的形态违约：真的从 run_meta.json 删掉一个 job 的 target 键。"""
    path = reports / run_id / "run_meta.json"
    d = _read_record(path)
    d["jobs"][0].pop("target")
    path.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")


_FIXED_NOW = datetime(2030, 1, 1, tzinfo=timezone.utc)
_FIXED_RUN_ID = "20300101T000000Z-aaaaaa"


def _fixed_clock_and_tokens(monkeypatch) -> None:
    """消掉建 run 时不受控的部分：墙钟的唯一读取点 `compose.now` 恒为 2030-01-01T00:00:00Z，随机串一律是 a（run 标识的尾巴为 aaaaaa、
    判定明细的标识为 16 个 a），本机 gherkai 的发行版本为 1.5.0。用例里只建一个 run、一个 job，随机串相同不会相撞。"""
    import secrets

    monkeypatch.setattr(m.compose, "now", lambda: _FIXED_NOW)
    monkeypatch.setattr(secrets, "token_hex", lambda nbytes=32: "a" * (2 * nbytes))
    installed_as(monkeypatch, "1.5.0")


def _demo_definition(feature: Path) -> dict:
    """`_write_feature` 那个 feature（一个场景、一步）在固定的墙钟与随机串下建出的 run_meta.json 整份：本机的记录格式版本 2、写出版本
    1.5.0、本 CLI 的 worker 协议版本 2；期限是创建时刻加 1510 秒（ADR 0054 决策二的算式：一次性余量 900 秒、这个 job 的墙钟预算 300
    秒、本机每个 job 的尾段 2 × 停止宽限 + 10 秒，这里的停止宽限是 150 秒）；job 取缺省的桌面 web 目标与执行参数。"""
    scope = f"{feature}:2"
    return {"schema_version": 2, "cli_version": "1.5.0", "worker_protocol_version": 2, "run_id": _FIXED_RUN_ID,
            "created_at": "2030-01-01T00:00:00+00:00", "deadline_at": "2030-01-01T00:25:10+00:00",
            "jobs": [{"scope_id": scope, "scope_name": "s", "engine": "novaact",
                      "scenarios": [{"id": scope, "name": "s", "steps": [{"index": 0, "keyword": "When", "text": '"做点啥"'}]}],
                      "assertion_votes": 1, "timeout_s": 300.0, "target": {"device": "desktop", "ui_kind": "web"},
                      "device_request": None}],
            "extra_http_headers": None, "max_concurrency": 4, "steps_dir": None, "worker_variant": None, "worker_task_defs": None,
            "session_warmup_url": None}


def _demo_meta(feature: Path) -> RunMeta:
    """与 `_demo_definition` 同一份运行定义，写成交给推进那一步的 `RunMeta`（全部字段按关键字列出）。"""
    scope = f"{feature}:2"
    return RunMeta(
        run_id=_FIXED_RUN_ID, created_at="2030-01-01T00:00:00+00:00", deadline_at="2030-01-01T00:25:10+00:00",
        jobs=(Job(scope_id=scope, scope_name="s", engine="novaact",
                  scenarios=(Scenario(id=scope, name="s", steps=(Step(index=0, keyword="When", text='"做点啥"', argument=None),)),),
                  assertion_votes=1, timeout_s=300.0, target=Target(device="desktop", ui_kind="web", app=None), device_request=None),),
        worker_protocol_version=2, extra_http_headers=None, max_concurrency=4, steps_dir=None, worker_variant=None,
        worker_task_defs=None, cli_version="1.5.0", session_warmup_url=None)


def test_fresh_run_writes_current_schema_and_status_explain_read_it(tmp_path, monkeypatch):
    """前台 run 写下的运行定义带本机的记录格式版本与本 CLI 的 worker 协议版本 2（ADR 0037 决策 7「运行定义记下 worker_protocol_version」）：
    读回的 run_meta.json 整份是这个 feature 的那一份，每一个值的类型也相同（worker_protocol_version 是整数 2，不是 2.0 或 true）。status
    与 explain 照常读它，出口整份是已结束为 passed 的那个 run 的显示。"""
    _fixed_clock_and_tokens(monkeypatch)
    reports, run_id = _seed_local_run(tmp_path, monkeypatch)
    written = json_doc((reports / run_id / "run_meta.json").read_bytes().decode("utf-8"), end="")
    assert (run_id, written) == (_FIXED_RUN_ID, _demo_definition(tmp_path / "demo.feature"))
    for view in ("status", "explain"):
        got = cli_exit([view, run_id, "--report-dir", str(reports)])
        assert _as_shown(view, got) == _the_passed_run_shown(view, tmp_path, run_id), view


def test_local_submit_records_this_cli_worker_protocol_in_the_definition(tmp_path, monkeypatch, inline_children, advanced):
    """本机 submit 的后台推进进程建 run 时，运行定义记下本 CLI 的 worker 协议版本 2：读回的 run_meta.json 整份是这个 feature 的那一份，
    每一个值的类型也相同；推进那一步恰被调用一次，收到的运行定义与它同值、同类型。submit 自己以退出码 0 结束，标准输出是 run 标识，
    标准错误是计划一行与查进度的那一句。"""
    _fixed_clock_and_tokens(monkeypatch)
    reports = tmp_path / "reports"
    feature = _write_feature(tmp_path)
    got = cli_exit(["submit", str(feature), "--report-dir", str(reports)])
    inline_children.settle()
    assert got == Exit(0, f"{_FIXED_RUN_ID}\n", "plan: 1 job(s)  (default_engine=novaact)\n"
                                                f"已提交（本机后台推进中）。查进度：gherkai status {_FIXED_RUN_ID} --backend local "
                                                f"--report-dir {reports.resolve()}\n")
    assert json_doc((reports / _FIXED_RUN_ID / "run_meta.json").read_bytes().decode("utf-8"), end="") == _demo_definition(feature)
    assert typed(advanced) == typed([_demo_meta(feature)])


def _deploy_a_backend_for_submit(cloud, *, protocol: int) -> tuple[str, str]:
    """在 `cloud` 夹具的 moto 账户里补齐云端 submit 要读的其余资源，形态同部署与推送之后的稳态：数据版本参数里的 worker 协议版本为
    protocol；events 表、ECS cluster、novaact 的 task definition 与推送到 ECR 的镜像；默认指针指向变体 base，它在 novaact 上的对应关系
    记录记下同一个协议版本与桌面 web 的能力；事件驱动链的三个 Lambda（两个推进器的环境里没有 REPORT_DIR，取缺省的 reports；单个 run 的
    并发上限为 4）。返回 (变体 base 的 task definition revision，镜像的 digest)。"""
    import boto3

    from gherkai_runtime import names

    region = "us-east-1"
    ssm = boto3.client("ssm", region_name=region)
    ssm.put_parameter(Name="/gherkai-backend/data-versions", Type="String", Overwrite=True,
                      Value=json.dumps({"run_record_format": 2, "worker_protocol": protocol, "backend_interface": 1}))
    boto3.client("dynamodb", region_name=region).create_table(
        TableName="gherkai-events", KeySchema=[{"AttributeName": "run_id", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "run_id", "AttributeType": "S"}], BillingMode="PAY_PER_REQUEST")
    ecs = boto3.client("ecs", region_name=region)
    ecs.create_cluster(clusterName="gherkai-cluster")
    revision = ecs.register_task_definition(
        family="gherkai-novaact-worker",
        containerDefinitions=[{"name": names.container_name("novaact"), "image": "repo@sha256:deadbeef", "memory": 512}],
    )["taskDefinition"]["taskDefinitionArn"]
    ecr = boto3.client("ecr", region_name=region)
    ecr.create_repository(repositoryName="gherkai-novaact-worker")
    manifest = {"schemaVersion": 2, "mediaType": "application/vnd.docker.distribution.manifest.v2+json",
                "config": {"mediaType": "application/vnd.docker.container.image.v1+json", "size": 7023,
                           "digest": "sha256:" + "a" * 64},
                "layers": [{"mediaType": "application/vnd.docker.image.rootfs.diff.tar.gzip", "size": 32654,
                            "digest": "sha256:" + "b" * 64}]}
    digest = ecr.put_image(repositoryName="gherkai-novaact-worker", imageTag="base",
                           imageManifest=json.dumps(manifest))["image"]["imageId"]["imageDigest"]
    ssm.put_parameter(Name="/gherkai-backend/worker-default", Value="base", Type="String")
    ssm.put_parameter(Name="/gherkai-backend/worker-variant/novaact/base", Type="String", Value=json.dumps({
        "template_arn": "arn:aws:ecs:us-east-1:123456789012:task-definition/gherkai-novaact-worker:1", "revision_arn": revision,
        "digest": digest, "pushed_at": "2030-01-01T00:00:00Z", "worker_protocol_version": protocol,
        "capabilities": {"engine": "novaact", "targets": [{"device": "desktop", "ui_kinds": ["web"]}], "session_warmup": True}}))
    role = boto3.client("iam", region_name=region).create_role(
        RoleName="gherkai-lambda", AssumeRolePolicyDocument=json.dumps({"Version": "2012-10-17", "Statement": []}))["Role"]["Arn"]
    lam = boto3.client("lambda", region_name=region)
    for fn in ("gherkai-kicker", "gherkai-reconciler", "gherkai-exit-observer"):
        lam.create_function(FunctionName=fn, Runtime="python3.12", Role=role, Handler="index.handler",
                            Code={"ZipFile": _empty_zip()}, Environment={"Variables": {"MAX_CONCURRENCY": "4"}})
    return revision, digest


def _empty_zip() -> bytes:
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("index.py", "def handler(event, context):\n    return None\n")
    return buf.getvalue()


def _decoded(request: AwsRequest) -> AwsRequest:
    """请求体里的 JSON 按值比：PutObject 的 Body 与 PutItem 里 meta_json 的文本读成值，空格与转义的写法不在比较之内。"""
    params = dict(request.params)
    if "Body" in params:
        params["Body"] = json_doc(params["Body"].decode("utf-8"), end="").value
    if "meta_json" in params.get("Item", {}):
        params["Item"] = {**params["Item"], "meta_json": json_doc(params["Item"]["meta_json"], end="").value}
    return AwsRequest(request.service, request.operation, params)


def test_cloud_submit_records_the_backend_worker_protocol_read_at_the_start(cloud, tmp_path, monkeypatch):
    """云端 submit（moto，前缀 gherkai-、区域 us-east-1），本机与后端的数据版本读数里 worker 协议版本都是 7（与 core 的常量 2 不同），所选
    镜像的对应关系记录也是 7，三者比过相同：运行定义记下后端的值，取命令开头那一次读数（ADR 0037 决策 7「运行定义记下
    worker_protocol_version」、「各入口比什么」表最后一行）。以退出码 0 结束、标准输出是 run 标识；读回的 META 条目整份里 meta_json 的
    worker_protocol_version 是整数 7，不是常量。发出的请求整份比对（请求体里的 JSON 按值比，读回的条目与请求一样连同每一个值的类型
    比）：数据版本参数只在开头读一次，之后是资源 preflight、变体解析与建 run 的三次写。墙钟（`cloud` 夹具的 2030-01-01T12:00:00Z）与
    随机串固定，本机的发行版本为 1.5.0；期限是创建时刻加 1410 秒（ADR 0054 决策二：一次性余量 900 秒、job 的墙钟预算 300 秒、云端每 job
    尾段 210 秒）。"""
    import secrets
    from decimal import Decimal

    import boto3

    monkeypatch.setattr(_dv, "local_data_versions", lambda: {"run_record_format": 2, "worker_protocol": 7, "backend_interface": 1})
    monkeypatch.setattr(secrets, "token_hex", lambda nbytes=32: "a" * (2 * nbytes))
    installed_as(monkeypatch, "1.5.0")
    revision, digest = _deploy_a_backend_for_submit(cloud, protocol=7)
    feature = _write_feature(tmp_path)
    requests = aws_requests(monkeypatch)
    got = cli_exit(["submit", str(feature), *CLOUD])
    seen = list(requests)
    rid = "20300101T120000Z-aaaaaa"
    head = boto3.resource("dynamodb", region_name="us-east-1").Table("gherkai-runs").get_item(
        Key={"run_id": rid, "item_type": "META"}, ConsistentRead=True)["Item"]

    scope = f"{feature}:2"
    jobs_key = f"definitions/{rid}/{'a' * 32}.json"
    deadline = "2030-01-01T12:23:30+00:00"
    definition = {"schema_version": 2, "cli_version": "1.5.0", "worker_protocol_version": 7, "run_id": rid,
                  "created_at": "2030-01-01T12:00:00+00:00", "deadline_at": deadline, "extra_http_headers": None,
                  "max_concurrency": 4, "steps_dir": None, "worker_variant": "base", "worker_task_defs": {"novaact": revision},
                  "session_warmup_url": None}
    meta_item = {"run_id": rid, "item_type": "META", "schema_version": 2, "cli_version": "1.5.0", "deadline_at": deadline,
                 "jobs_ref": f"s3://gherkai-artifacts/{jobs_key}", "meta_json": definition}
    assert got == Exit(0, f"{rid}\n",
                       "plan: 1 job(s)  (default_engine=novaact)\n"
                       f"novaact: variant base · digest {digest[:19]} · revision {revision}\n"
                       f"已提交到云端（提交记录已落库，云端已接管推进，可关机）。查进度：gherkai status {rid} --backend cloud "
                       "--prefix gherkai- --region us-east-1 --report-dir reports\n")
    assert typed([_decoded(r) for r in seen]) == typed([
        AwsRequest("ssm", "GetParameter", {"Name": "/gherkai-backend/data-versions"}),
        AwsRequest("dynamodb", "DescribeTable", {"TableName": "gherkai-runs"}),
        AwsRequest("dynamodb", "DescribeTable", {"TableName": "gherkai-events"}),
        AwsRequest("ecs", "DescribeClusters", {"clusters": ["gherkai-cluster"]}),
        AwsRequest("ecs", "DescribeTaskDefinition", {"taskDefinition": "gherkai-novaact-worker"}),
        AwsRequest("lambda", "GetFunction", {"FunctionName": "gherkai-kicker"}),
        AwsRequest("lambda", "GetFunction", {"FunctionName": "gherkai-reconciler"}),
        AwsRequest("lambda", "GetFunction", {"FunctionName": "gherkai-exit-observer"}),
        AwsRequest("ssm", "GetParameter", {"Name": "/gherkai-backend/worker-default"}),
        AwsRequest("ssm", "GetParameter", {"Name": "/gherkai-backend/worker-variant/novaact/base"}),
        AwsRequest("ecs", "DescribeTaskDefinition", {"taskDefinition": revision}),
        AwsRequest("ecr", "DescribeImages", {"repositoryName": "gherkai-novaact-worker", "imageIds": [{"imageDigest": digest}]}),
        AwsRequest("s3", "PutObject", {
            "Bucket": "gherkai-artifacts", "Key": jobs_key, "ContentType": "application/json", "IfNoneMatch": "*",
            "Body": [{"scope_id": scope, "scope_name": "s", "engine": "novaact",
                      "scenarios": [{"id": scope, "name": "s", "steps": [{"index": 0, "keyword": "When", "text": '"做点啥"'}]}],
                      "assertion_votes": 1, "timeout_s": 300.0, "target": {"device": "desktop", "ui_kind": "web"},
                      "device_request": None}]}),
        AwsRequest("dynamodb", "PutItem", {"TableName": "gherkai-runs", "Item": meta_item,
                                           "ConditionExpression": "attribute_not_exists(run_id)",
                                           "ReturnValuesOnConditionCheckFailure": "ALL_OLD"}),
        AwsRequest("dynamodb", "PutItem", {"TableName": "gherkai-runs", "ConditionExpression": "attribute_not_exists(run_id)",
                                           "Item": {"run_id": rid, "item_type": "STATE", "detached": True,
                                                    "worker_task_def_arns": [revision], "status": "pending",
                                                    "status_group": "live", "started_at": "2030-01-01T12:00:00+00:00",
                                                    "claim_count": 0, "write_seq": 0, "jobs": {scope: {"status": "pending"}}}}),
    ])
    assert typed({**head, "meta_json": json_doc(head["meta_json"], end="").value}) == typed({**meta_item, "schema_version": Decimal(2)})


@pytest.mark.parametrize("view", ["explain", "explain-json", "status", "status-json"])
@pytest.mark.parametrize("value", [..., None, "2", 2.0, True], ids=["absent", "null", "a-string", "a-float", "a-bool"])
def test_a_worker_protocol_version_that_is_absent_or_not_an_integer_is_a_malformed_definition(tmp_path, monkeypatch,
                                                                                             value, view):
    """前台 run 建成并已结束为 passed 的本机 run（一个 job），运行定义里的 worker_protocol_version 缺键、为 null、"2"、2.0 或 true：
    这是读整份运行定义时才发现的形态违约（ADR 0037 决策 7 总则 1、「查看与处置的出口」）。explain 与 explain --json 以退出码 2 结束、
    标准输出为空，标准错误恰是提交记录读不出的那一句，不当作协议版本不同。只读头的 status 不读它，照常显示、以退出码 0 结束：人读形态的
    标准输出是状态行、各 job 的表与结束时刻，标准错误是一个空行接报告与记录的三行位置；--json 的标准错误为空、标准输出是运行态的那一份
    文档。墙钟与随机串固定，期望照 ADR 手写。"""
    _fixed_clock_and_tokens(monkeypatch)
    reports, run_id = _seed_local_run(tmp_path, monkeypatch)
    path = reports / run_id / "run_meta.json"
    d = _read_record(path)
    if value is ...:
        del d["worker_protocol_version"]
    else:
        d["worker_protocol_version"] = value
    path.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    cmd, *flags = _LOCAL_VIEWS[view]
    got = cli_exit([cmd, run_id, *flags, "--report-dir", str(reports)])

    if cmd == "explain":
        assert got == Exit(2, "", f"run {run_id} 的提交记录不完整或形态不对，本命令不能显示它。\n")
    else:
        assert _as_shown(view, got) == _the_passed_run_shown(view, tmp_path, run_id)


def _as_shown(view: str, got: Exit) -> tuple:
    """一次查看的出口，按形态读成可比的值：(退出码, 标准输出, 标准错误)；--json 的标准输出经 `json_doc` 读成值（与期望按确切类型比），
    人读的解析成表格、树与其余各行。"""
    return got.code, json_doc(got.out) if view.endswith("-json") else parse_output(got.out), got.err


def _the_passed_run_shown(view: str, tmp_path: Path, run_id: str) -> tuple:
    """`_fixed_clock_and_tokens` 之下由 `_seed_local_run` 建出、已结束为 passed 的那个 run（一个 job），四个查看入口照常显示时的出口，形态
    同 `_as_shown`。status 人读形态的标准输出是状态行、各 job 的表与结束时刻，标准错误是一个空行接报告与记录的三行位置；status --json 的
    标准错误为空、标准输出是运行态的那一份文档。假 schedule 只写下 job 的判定，判定明细里没有 scenario 与 step 的记录，explain 把它们
    显示为无记录；两种形态的标准错误都为空。"""
    run_dir, scope, at = tmp_path / "reports" / run_id, f"{tmp_path / 'demo.feature'}:2", "2030-01-01T00:00:00+00:00"
    no_record = "无记录（未执行或未上报）"
    if view == "status":
        return (0, [f"run {run_id}: passed", Table(["scope_id", "状态", "session"], [[scope, "passed", "-"]]), f"ended_at={at}"],
                f"\n报告: file://{run_dir}/index.html\n"
                f"运行元信息: file://{run_dir}/run_meta.json、file://{run_dir}/run_state.json\n"
                f"判定明细: file://{run_dir}/jobs\n")
    if view == "status-json":
        return 0, {
            "run_id": run_id, "status": "passed", "started_at": at, "ended_at": at, "claim_count": 0,
            "jobs": [{"scope_id": scope, "status": "passed", "session_id": None, "result_id": "a" * 16}],
            "deadline_at": "2030-01-01T00:25:10+00:00",
            "artifacts": {"run_meta": f"file://{run_dir}/run_meta.json", "run_state": f"file://{run_dir}/run_state.json",
                          "jobs_dir": f"file://{run_dir}/jobs", "report_index": f"file://{run_dir}/index.html"}}, ""
    if view == "explain":
        return 0, [Tree([(0, f"run {run_id}  status=passed"), (1, f"scope {scope}  engine=novaact  status=passed"),
                         (2, "判定：passed"), (2, "诊断细节见 worker 日志"), (2, f"scenario {scope}  s  {no_record}"),
                         (3, f'step 0  When "做点啥"  {no_record}')])], ""
    assert view == "explain-json", view
    step = {"index": 0, "keyword": "When", "text": '"做点啥"', "status": None, "votes": None, "error_type": None, "message": None,
            "shortcircuited": False, "duration_ms": None, "report_refs": [], "record_missing": True, "record_source": None,
            "evidence": None, "evidence_missing": "no_ref"}
    return 0, {"run_id": run_id, "status": "passed", "scopes": [{
        "scope_id": scope, "engine": "novaact", "status": "passed", "error_type": None, "message": None, "session_id": None,
        "report_refs": [], "aborted_hint": None, "has_step_records": False,
        "scenarios": [{"scenario_id": scope, "name": "s", "status": None, "unfinished": False, "steps": [step]}],
        "recovered_steps": 0}]}, ""


# 本机查看与等待的六种入口（ADR 0037 决策 7「各入口比什么」表「查看」一行）
_LOCAL_VIEWS = {"status": ["status"], "status-json": ["status", "--json"], "status-wait": ["status", "--wait"],
                "status-wait-json": ["status", "--wait", "--json"], "explain": ["explain"], "explain-json": ["explain", "--json"]}


class _Waited(BaseException):
    """查看命令调用了 sleep，即进入了等待：结束这一次命令。不是 Exception 的子类，调用方的 `except Exception` 吞不掉。"""


def _recorded_sleeps(monkeypatch) -> list[float]:
    """把 `time.sleep` 换成记下每一次调用的函数，返回记下的各次时长。被调用时抛出 `_Waited`，命令不会真的等下去；记下的序列与期望整份
    相比，调用方吞掉了这个异常也看得出它调用过 sleep。"""
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        raise _Waited

    monkeypatch.setattr(time, "sleep", sleep)
    return sleeps


def _only_the_header_opened(run_id: str) -> list[FileOp]:
    """查看命令遇到别的格式写出的 run 时，报告目录之下的整份打开序列：边界检查打开报告目录本身，再只读一次这个 run 的 run_meta.json，
    运行态与判定明细一次都不打开（ADR 0037 决策 7「各入口比什么」表「查看」一行：读任何别的东西之前先比号）。"""
    return [FileOp("opendir", ".", "O_RDONLY"), FileOp("open", f"{run_id}/run_meta.json", "O_RDONLY")]


# 本机 run 的三种进度与配给它们的入口：已结束；未结束（后台执行、run 与 job 都在执行）而执行它的进程已退出（生命期锁已放开）；同样未结束
# 而锁仍被持有。不碰锁的四个入口取前两种；锁仍被持有是同格式时两个等待入口会接着等待的那一种，只配给它们（ADR 0054 决策三、决策八）。
_LOCAL_PROGRESS_VIEWS = ([("ended", view) for view in _LOCAL_VIEWS] + [("advancer-exited", view) for view in _LOCAL_VIEWS]
                         + [("advancer-alive", view) for view in ("status-wait", "status-wait-json")])


@pytest.mark.parametrize("version, found", [(3, 3), (1, 1), (None, 0)], ids=["higher", "lower", "missing-key"])
@pytest.mark.parametrize("progress, view", _LOCAL_PROGRESS_VIEWS, ids=[f"{p}-{v}" for p, v in _LOCAL_PROGRESS_VIEWS])
def test_a_local_run_in_another_format_exits_2_with_one_sentence_before_reading_or_waiting(tmp_path, monkeypatch,
                                                                                         lock_holder, progress, view,
                                                                                         version, found):
    """本机 run_meta.json 的记录格式版本为 3、为 1 或删去这个键（读作 0；本机是 2），写出版本 9.9.0，本机的发行版本 1.5.0。run 已结束、
    未结束而执行它的进程已退出（放开 seed 那次 run 留下的锁），或未结束而锁仍被持有（只配两个等待入口）：status、status --json、
    status --wait、status --wait --json、explain、explain --json 都以退出码 2 结束，标准输出为空，标准错误恰是那一句（ADR 0037 决策 7
    「说明的要点」表「查看或等待：记录格式不同」一行，期望照 ADR 手写）：不分方向，不给升级或换用版本的命令，带 --json 时也不换成别的
    输出。报告目录之下的整份打开序列只有报告目录本身与 run_meta.json 一次，没有锁文件、运行态、事件库与判定明细；run 目录里的文件
    一个字节都不变（进程已退出的 run 没有被处置）；不调用 sleep（锁仍被持有的 run 上也不进入等待）。"""
    installed_as(monkeypatch, "1.5.0")
    reports, run_id = _seed_local_run(tmp_path, monkeypatch)
    if progress != "ended":
        _as_detached_run_in_progress(reports, run_id)
    if progress == "advancer-exited":
        lock_holder.close_all()
    _rewrite_schema(reports, run_id, version, cli_version="9.9.0")
    before = tree(reports / run_id)
    sleeps = _recorded_sleeps(monkeypatch)
    cmd, *flags = _LOCAL_VIEWS[view]
    with file_ops(reports) as opens:
        got = cli_exit([cmd, run_id, *flags, "--report-dir", str(reports)])
    assert (got, opens, tree(reports / run_id), sleeps) == (Exit(
        2, "", f"run {run_id} 的记录格式版本是 {found}（由 gherkai 9.9.0 写出），本机 gherkai 1.5.0 读写的是 2，没有读取它的其余记录。"
               "数据版本相同的两方才能一起使用。\n"), _only_the_header_opened(run_id), before, [])


def _damage_the_submission_record(reports: Path, run_id: str, damage: str) -> None:
    """把 run_meta.json 改成 damage：not-json 写坏、not-utf-8 写进非 UTF-8 的字节、a-string 把号写成字符串 "2"、nan 在原有的 JSON 对象
    末尾接一个不认识的键、值为 NaN 字面量（按标准 JSON 读不成，ADR 0037 决策 7「读的一方」的「标准 JSON」条）。"""
    path = reports / run_id / "run_meta.json"
    if damage == "not-json":
        path.write_text("{not json", encoding="utf-8")
    elif damage == "not-utf-8":
        path.write_bytes(b'{"schema_version": 2, "cli_version": "\xff\xfe"}')
    elif damage == "nan":
        # 照被测代码写记录的排版写回（缩进 2、末尾没有换行）；json.dumps 把 NaN 写成字面量
        path.write_text(json.dumps({**_read_record(path), "later_key": float("nan")}, ensure_ascii=False, indent=2),
                        encoding="utf-8")
    else:
        assert damage == "a-string", damage
        _rewrite_schema(reports, run_id, "2")


@pytest.mark.parametrize("flags", [(), ("--json",)], ids=["text", "json"])
@pytest.mark.parametrize("damage", ["not-json", "not-utf-8", "a-string", "nan"])
def test_explain_and_explain_json_say_the_one_sentence_of_the_submission_record(tmp_path, monkeypatch, flags, damage):
    """本机 explain 与 explain --json 遇到读得到而读不出的提交记录（不是 JSON、不是 UTF-8、号是字符串、末尾接了值为 NaN 的键）：两种形态
    都以退出码 2 结束，标准输出为空，标准错误恰是提交记录读不出的那一句（ADR 0037 决策 7「查看与处置的出口」）。--json 不把这一句换成
    别的输出，调用方据它分得清提交记录损坏与版本不合（别的格式写出的 run 给的是记录格式版本那一句，见
    `test_a_local_run_in_another_format_exits_2_with_one_sentence_before_reading_or_waiting`）。"""
    reports, run_id = _seed_local_run(tmp_path, monkeypatch)
    _damage_the_submission_record(reports, run_id, damage)
    assert cli_exit(["explain", run_id, *flags, "--report-dir", str(reports)]) == Exit(
        2, "", f"run {run_id} 的提交记录不完整或形态不对，本命令不能显示它。\n")


@pytest.mark.parametrize("view", list(_LOCAL_VIEWS))
@pytest.mark.parametrize("writer, release, written, local", [
    (17, "1.5.0", "由 gherkai 未知写出", "本机 gherkai 1.5.0 读写的是 2"),
    (None, "1.5.0", "由 gherkai 未知写出", "本机 gherkai 1.5.0 读写的是 2"),
    (..., "1.5.0", "由 gherkai 未知写出", "本机 gherkai 1.5.0 读写的是 2"),
    ("9.9.0", None, "由 gherkai 9.9.0 写出", "本机 gherkai 未知读写的是 2"),
], ids=["writer-a-number", "writer-null", "writer-key-missing", "release-unknown"])
def test_a_writer_version_or_local_release_that_cannot_be_had_is_written_as_unknown(tmp_path, monkeypatch, writer,
                                                                                    release, written, local, view):
    """已结束的 run，记录格式版本为 3：头里的写出版本不是字符串（17、null）或没有这个键算取不到，那一句在原位写「由 gherkai 未知写出」；
    本机 gherkai 没有装成包、发行版本取不到，写「本机 gherkai 未知读写的是 2」（ADR 0037 决策 7「提交记录里另记的两项」）。都不算头的
    形态违约：六个入口都以退出码 2 结束，标准输出为空，标准错误恰是这一句；读这个 run 的记录只打开过 run_meta.json 一次，run 目录里的
    文件一个字节都不变。"""
    installed_as(monkeypatch, release)
    reports, run_id = _seed_local_run(tmp_path, monkeypatch)
    _rewrite_schema(reports, run_id, 3, cli_version=writer)
    before = tree(reports / run_id)
    sleeps = _recorded_sleeps(monkeypatch)
    cmd, *flags = _LOCAL_VIEWS[view]
    with file_ops(reports) as opens:
        got = cli_exit([cmd, run_id, *flags, "--report-dir", str(reports)])
    assert (got, opens, tree(reports / run_id), sleeps) == (Exit(
        2, "", f"run {run_id} 的记录格式版本是 3（{written}），{local}，没有读取它的其余记录。数据版本相同的两方才能一起使用。\n"),
        _only_the_header_opened(run_id), before, [])


@pytest.mark.parametrize("view", ["status", "status-json", "explain", "explain-json"])
@pytest.mark.parametrize("writer", [17, None], ids=["a-number", "null"])
def test_a_same_format_run_whose_writer_version_is_not_a_string_shows_as_usual(tmp_path, monkeypatch, writer, view):
    """已结束、全部通过的 run，记录格式与本机相同（2）而头里的写出版本为 17 或 null：不算头的形态违约，status、status --json、explain、
    explain --json 照常显示、以退出码 0 结束（读整份运行定义的 explain 同样不因它拒绝）。墙钟、随机串与本机的发行版本固定，四个入口的出口
    整份与手写的照常显示相比（`_the_passed_run_shown`）：写出版本不出现在这几个视图里，两种写出版本是同一份期望。"""
    _fixed_clock_and_tokens(monkeypatch)
    reports, run_id = _seed_local_run(tmp_path, monkeypatch)
    _rewrite_schema(reports, run_id, 2, cli_version=writer)
    cmd, *flags = _LOCAL_VIEWS[view]
    got = cli_exit([cmd, run_id, *flags, "--report-dir", str(reports)])
    assert _as_shown(view, got) == _the_passed_run_shown(view, tmp_path, run_id)


@pytest.mark.parametrize("damage", ["newer-schema", "not-json", "deleted"])
def test_background_advancer_advances_the_definition_it_generated_without_reading_it_back(tmp_path, monkeypatch,
                                                                                         inline_children, advanced, damage):
    """本机后台推进进程用自己生成的那份运行定义推进，不从记录读回（ADR 0035 决策 3「本机 `submit`」）：建 run 之后记录里的运行定义被
    改成别的记录格式版本、写坏或删去，它照常回报建成，submit 以退出码 0 结束、两条流与不改坏时相同；后台推进进程以 0 结束，交给推进的
    仍是写下时的那一份，运行态整份仍是刚建成的 pending，没有被改写成结束。墙钟、随机串与本机的发行版本固定（`_fixed_clock_and_tokens`）。"""
    _fixed_clock_and_tokens(monkeypatch)
    reports = tmp_path / "reports"
    feature = _write_feature(tmp_path)
    real_assemble = detached.assemble_local_run
    written: list = []

    def assemble_then_damage(meta, report_dir, **kw):
        parts = real_assemble(meta, report_dir, **kw)
        path = reports / meta.run_id / "run_meta.json"
        written.append(json_doc(path.read_bytes().decode("utf-8"), end=""))  # 建 run 写下的那一份
        if damage == "newer-schema":
            _rewrite_schema(reports, meta.run_id, RUN_RECORD_FORMAT_VERSION + 1)
        elif damage == "not-json":
            path.write_text("{", encoding="utf-8")
        else:
            path.unlink()
        return parts

    monkeypatch.setattr(detached, "assemble_local_run", assemble_then_damage)
    got = cli_exit(["submit", str(feature), "--report-dir", str(reports)])
    inline_children.settle()
    state = json_doc((reports / _FIXED_RUN_ID / "run_state.json").read_bytes().decode("utf-8"), end="")
    assert typed((got, written, inline_children.only().returncode, advanced, state)) == (
        Exit(0, f"{_FIXED_RUN_ID}\n", "plan: 1 job(s)  (default_engine=novaact)\n"
                                     f"已提交（本机后台推进中）。查进度：gherkai status {_FIXED_RUN_ID} --backend local "
                                     f"--report-dir {reports.resolve()}\n"),
        [_demo_definition(feature)], 0, [_demo_meta(feature)],
        {"run_id": _FIXED_RUN_ID, "status": "pending", "started_at": "2030-01-01T00:00:00+00:00", "claim_count": 0,
         "jobs": [{"scope_id": f"{feature}:2", "status": "pending", "session_id": None}], "detached": True})


# 云端查看与等待的六种入口（ADR 0037 决策 7「各入口比什么」表「查看」一行）
_CLOUD_VIEWS = {"status": [], "status-json": ["--json"], "status-wait": ["--wait"], "status-wait-json": ["--wait", "--json"],
                "explain": [], "explain-json": ["--json"]}


# 云端 run 的两种期限与配给它们的入口：期限已过 301 秒（同格式时等待入口会处置它）；期限在一天之后（同格式时等待入口会接着等待），只配
# 两个等待入口，它是「不进入等待」显得出来的那一种（ADR 0054 决策八）。
_CLOUD_DEADLINE_VIEWS = ([("past-deadline", view) for view in _CLOUD_VIEWS]
                         + [("deadline-a-day-ahead", view) for view in ("status-wait", "status-wait-json")])


@pytest.mark.parametrize("version, found", [(3, 3), (1, 1), (None, 0)], ids=["higher", "lower", "missing"])
@pytest.mark.parametrize("deadline, view", _CLOUD_DEADLINE_VIEWS, ids=[f"{d}-{v}" for d, v in _CLOUD_DEADLINE_VIEWS])
def test_cloud_views_of_a_run_in_another_format_say_one_sentence_after_reading_only_the_header(cloud, monkeypatch, deadline,
                                                                                            view, version, found):
    """云端（moto）一个未结束的 run（job a 执行中、b 待执行），期限已过 301 秒或在一天之后（只配两个等待入口）；META 顶层与 meta_json 里
    的记录格式版本同为 3、同为 1 或都删去（读作 0），写出版本 9.9.0，本机的发行版本 1.5.0：status、status --json、status --wait、
    status --wait --json、explain、explain --json 都以退出码 2 结束，标准输出为空，标准错误恰是那一句（与本机同式，期望照 ADR 手写）。
    发出的请求整份比对：开头读一次后端的数据版本，再读一次 META——status 与 explain 只取头里的三项（记录格式版本、写出版本、期限），
    status --wait 读整个 META；没有对 STATE 与状态分组索引的读，没有对产物桶的请求，两个推进 Lambda 的配置一次都没有读；不调用 sleep，
    META 与 STATE 两个条目不变。"""
    installed_as(monkeypatch, "1.5.0")
    cloud.run(R5, {"past-deadline": PAST, "deadline-a-day-ahead": FUTURE}[deadline])
    _written_in_another_format(cloud, R5, version)
    before = {kind: cloud.item(R5, kind) for kind in ("META", "STATE")}
    sleeps = _recorded_sleeps(monkeypatch)
    requests = aws_requests(monkeypatch)
    cmd = view.split("-")[0]

    got = cli_exit([cmd, R5, *CLOUD, *_CLOUD_VIEWS[view]])
    seen = list(requests)
    meta_read = {"TableName": "gherkai-runs", "Key": {"run_id": R5, "item_type": "META"}, "ConsistentRead": True}
    if "wait" not in view:
        meta_read.update(ProjectionExpression="#sv, #cv, #dl",
                         ExpressionAttributeNames={"#sv": "schema_version", "#cv": "cli_version", "#dl": "deadline_at"})
    assert (got, seen, cloud.lam.calls, sleeps, {kind: cloud.item(R5, kind) for kind in ("META", "STATE")}) == (
        Exit(2, "", f"run {R5} 的记录格式版本是 {found}（由 gherkai 9.9.0 写出），本机 gherkai 1.5.0 读写的是 2，没有读取它的其余记录。"
                    "数据版本相同的两方才能一起使用。\n"),
        [AwsRequest("ssm", "GetParameter", {"Name": "/gherkai-backend/data-versions"}), AwsRequest("dynamodb", "GetItem", meta_read)],
        [], [], before)


@pytest.mark.parametrize("cmd", ["status", "explain"])
def test_schema_gate_runs_before_the_state_file_is_parsed(tmp_path, monkeypatch, cmd):
    """别的格式写出的 run 目录连运行态的形状都不保证：记录格式版本为 3、运行态的 run 级状态是本格式不认识的 teleported 时，status 与
    explain 先比记录格式版本，以退出码 2 结束，标准输出为空，标准错误恰是那一句，不变成解析运行态的异常；读这个 run 的记录只打开过
    run_meta.json 一次。"""
    installed_as(monkeypatch, "1.5.0")
    reports, run_id = _seed_local_run(tmp_path, monkeypatch)
    _rewrite_schema(reports, run_id, 3, cli_version="9.9.0")
    state = reports / run_id / "run_state.json"
    d = _read_record(state)
    d["status"] = "teleported"
    state.write_text(json.dumps(d), encoding="utf-8")
    with file_ops(reports) as opens:
        got = cli_exit([cmd, run_id, "--report-dir", str(reports)])
    assert got == Exit(
        2, "", f"run {run_id} 的记录格式版本是 3（由 gherkai 9.9.0 写出），本机 gherkai 1.5.0 读写的是 2，没有读取它的其余记录。"
               "数据版本相同的两方才能一起使用。\n")
    assert opens == _only_the_header_opened(run_id)


def _release_on_the_second_poll(monkeypatch, lock_holder) -> list:
    """把等待中的 sleep 换成不真等的函数，并记下每次处置（`_spy_settles`）。返回按先后记下的事件：每次处置记 (run_id, dry_run)，每次
    sleep 记它的时长；相邻两次处置之间的那几段即一个轮询间隔。sleep 的时长合计凑满第二个本机轮询间隔时放开 seed 那次 run 留下的锁
    （等于执行它的进程已退出）。"""
    import time as _time

    events = _spy_settles(monkeypatch)
    slept = [0.0]
    released: list = []

    def sleep(s):
        events.append(s)
        slept[0] += s
        if round(slept[0], 6) >= 2 * m._LOCAL_WAIT_POLL_S and not released:
            released.append(True)
            lock_holder.close_all()

    monkeypatch.setattr(_time, "sleep", sleep)
    return events


def _settled_on_the_third_poll(run_id: str) -> list:
    """本机等待中的 status --wait 在第三次轮询时写成处置的事件序列（形态见 `_release_on_the_second_poll`）：三次处置（本机不先只判定），
    相邻两次之间是一个轮询间隔（1 秒）分成的五段、每段 0.2 秒。"""
    polled, interval = (run_id, False), [0.2] * 5
    return [polled, *interval, polled, *interval, polled]


def _settled_wait(run_id: str, told: str) -> str:
    """等待中的 status --wait 遇到期限读不出的 run 时在标准错误上先后写出的两句：说明一次之后接着等待；执行它的进程退出之后处置，报告
    没有生成。told 是这个 run 的提交记录的情形（不完整或形态不对、不存在）。"""
    return (f"run {run_id} 的{told}，不知道它允许运行到什么时候：本命令只在执行它的 gherkai 进程退出之后把它记为已结束；可按 Ctrl-C 停止"
            "等待。\n"
            f"本命令已把 run {run_id} 记为已结束：执行它的 gherkai 进程已退出；报告没有生成：这个 run 的{told}，报告要按提交记录列出各个 job。\n")


def _aborted_shown(tmp_path: Path, run_id: str, told: str) -> tuple:
    """`_settled_wait` 之后按不带 --wait 的 status 的规则照常显示那个 run（`_seed_local_run` 建出、已被处置为 aborted）时的出口，形态同
    `_as_shown`：退出码 1；标准输出是状态行、run 级说明、各 job 的表与结束时刻；标准错误是那两句、一个空行与记录的两行位置，没有报告的
    位置（报告没有生成）。运行元信息一行给的是这个 run 的两份记录的约定位置，不看文件在不在：提交记录已被删去时照样给出，与不带 --wait
    的 status 显示终态时相同。"""
    run_dir = tmp_path / "reports" / run_id
    return (1, [f"run {run_id}: aborted", "message=执行这个 run 的 gherkai 进程已退出（已记为已结束）",
                Table(["scope_id", "状态", "session"], [[f"{tmp_path / 'demo.feature'}:2", "aborted", "-"]]),
                "ended_at=2030-01-01T00:00:00+00:00"],
            f"{_settled_wait(run_id, told)}\n"
            f"运行元信息: file://{run_dir}/run_meta.json、file://{run_dir}/run_state.json\n"
            f"判定明细: file://{run_dir}/jobs\n")


def _aborted_state(tmp_path: Path, run_id: str) -> dict:
    """处置之后的整份运行态：run 与唯一的 job 都记为 aborted，带后台执行的标记与执行它的进程已退出的说明，结束时刻取固定的墙钟。"""
    return {"detached": True, "run_id": run_id, "status": "aborted", "started_at": "2030-01-01T00:00:00+00:00",
            "ended_at": "2030-01-01T00:00:00+00:00", "message": "执行这个 run 的 gherkai 进程已退出（已记为已结束）", "claim_count": 0,
            "jobs": [{"scope_id": f"{tmp_path / 'demo.feature'}:2", "status": "aborted", "session_id": None,
                      "message": "执行这个 run 的 gherkai 进程已退出，job 没有结果（已记为已结束）"}]}


def test_status_wait_settles_a_run_with_a_contract_violating_definition_and_then_shows_like_status(
        tmp_path, monkeypatch, lock_holder):
    """`status --wait` 遇到同版本下形态违约的提交记录（不是别的版本写出，这里是一个 job 少了 target 键）：期限读不出、只凭锁，说明一次
    之后接着等待；执行它的进程退出（锁放开）即处置，先说已记为已结束、报告没有生成，再按不带 --wait 的 status 的显示规则显示：显示只核
    提交记录的头，头读得出，所以照常显示终态、以 1 结束，不打回溯（ADR 0054 决策八「等待中的 status --wait」）。等了两个轮询间隔（各分成
    五段、每段 0.2 秒）；运行态整份是处置之后的那一份，报告文件一个字节都没有变。墙钟、随机串与本机的发行版本固定
    （`_fixed_clock_and_tokens`）。"""
    _fixed_clock_and_tokens(monkeypatch)
    reports, run_id = _seed_local_run(tmp_path, monkeypatch)
    _drop_a_target_key(reports, run_id)
    _as_detached_run_in_progress(reports, run_id)
    report = (reports / run_id / "index.html").read_bytes()  # seed 那次前台 run 结束时写的报告
    events = _release_on_the_second_poll(monkeypatch, lock_holder)
    got = cli_exit(["status", run_id, "--wait", "--report-dir", str(reports)])
    state = json_doc((reports / run_id / "run_state.json").read_bytes().decode("utf-8"), end="")
    assert (_as_shown("status", got), events, state) == (
        _aborted_shown(tmp_path, run_id, "提交记录不完整或形态不对"), _settled_on_the_third_poll(run_id), _aborted_state(tmp_path, run_id))
    assert (reports / run_id / "index.html").read_bytes() == report  # 运行定义读不出：处置没有生成新的报告


@pytest.mark.parametrize("damage, told", [("not-json", "提交记录不完整或形态不对"), ("deleted", "提交记录不存在")])
def test_status_wait_settles_a_run_whose_definition_is_unreadable_or_gone(tmp_path, monkeypatch, lock_holder, damage, told):
    """提交记录不是合法 JSON，或已被删去：不是别的版本写出，期限读不出、只凭锁；等待中说明一次，执行它的进程退出即处置。之后显示时
    沿用不带 --wait 的 status 的规则：提交记录不完整的以 2 结束、标准输出为空、标准错误末尾是本命令不能显示它的那一句，不存在的照常显示、
    按终态（aborted）以 1 结束。不出现读写记录失败的那一句、不打回溯，报告没有生成；等了两个轮询间隔（各分成五段、每段 0.2 秒）；
    运行态整份是处置之后的那一份。墙钟、随机串与本机的发行版本固定（`_fixed_clock_and_tokens`）。"""
    _fixed_clock_and_tokens(monkeypatch)
    reports, run_id = _seed_local_run(tmp_path, monkeypatch)
    _as_detached_run_in_progress(reports, run_id)
    path = reports / run_id / "run_meta.json"
    if damage == "not-json":
        path.write_text("{", encoding="utf-8")
    else:
        path.unlink()
    events = _release_on_the_second_poll(monkeypatch, lock_holder)
    got = cli_exit(["status", run_id, "--wait", "--report-dir", str(reports)])
    state = json_doc((reports / run_id / "run_state.json").read_bytes().decode("utf-8"), end="")
    if damage == "deleted":
        assert (_as_shown("status", got), events, state) == (
            _aborted_shown(tmp_path, run_id, told), _settled_on_the_third_poll(run_id), _aborted_state(tmp_path, run_id))
    else:
        assert (got, events, state) == (
            Exit(2, "", f"{_settled_wait(run_id, told)}run {run_id} 的提交记录不完整或形态不对，本命令不能显示它。\n"),
            _settled_on_the_third_poll(run_id), _aborted_state(tmp_path, run_id))

@pytest.mark.parametrize("argv_head", [["status"], ["status", "--wait"], ["explain"]], ids=["status", "status-wait", "explain"])
def test_header_stage_contract_violation_exits_2_and_leaves_the_run_untouched(tmp_path, monkeypatch, argv_head):
    """读头阶段的形态违约（记录格式版本为 true，不是整数）：三个本机读端都以退出码 2 结束，标准输出为空，标准错误恰是这条提交记录读不出的
    那一句，不是裸异常；说明不带读端的异常文字，也不说用写出它的版本查看；运行态不被改动、不写 run 级消息（本机读端有退出码可交）。"""
    reports, run_id = _seed_local_run(tmp_path, monkeypatch)
    _rewrite_schema(reports, run_id, True)
    before = (reports / run_id / "run_state.json").read_bytes()
    cmd, *rest = argv_head
    assert cli_exit([cmd, run_id, *rest, "--report-dir", str(reports)]) == Exit(
        2, "", f"run {run_id} 的提交记录不完整或形态不对，本命令不能显示它。\n")
    assert (reports / run_id / "run_state.json").read_bytes() == before


@pytest.mark.parametrize("view", ["status", "status-json"])
@pytest.mark.parametrize("damage", ["not-json", "not-utf-8", "a-string", "nan"])
def test_status_and_status_json_say_the_one_sentence_of_the_submission_record(tmp_path, monkeypatch, damage, view):
    """本机 run_meta.json 读得到而解析不了：为「{not json」、为非 UTF-8 的字节、记录格式版本是字符串 "2"、或原有的 JSON 对象末尾接了
    一个值为 NaN 字面量的键（ADR 0037 决策 7「查看与处置的出口」、「读的一方」的「标准 JSON」条）。不带 --wait 的 status 与
    status --json 都以退出码 2 结束，标准输出为空，标准错误恰是提交记录读不出的那一句，不打出解析或解码错误的回溯；--json 不把这一句
    换成别的输出。explain 与 explain --json 见 `test_explain_and_explain_json_say_the_one_sentence_of_the_submission_record`。"""
    reports, run_id = _seed_local_run(tmp_path, monkeypatch)
    _damage_the_submission_record(reports, run_id, damage)
    cmd, *flags = _LOCAL_VIEWS[view]
    assert cli_exit([cmd, run_id, *flags, "--report-dir", str(reports)]) == Exit(
        2, "", f"run {run_id} 的提交记录不完整或形态不对，本命令不能显示它。\n")


@pytest.mark.parametrize("cmd", ["status", "explain"])
def test_cloud_status_and_explain_report_header_contract_violation_with_exit_2(cmd, cloud, monkeypatch):
    """云端（moto）一个未结束的 run，META 顶层与 meta_json 里的记录格式版本都是 true（不是整数），这是读头时的形态违约：status 与 explain
    以退出码 2 结束，标准输出为空，标准错误恰是提交记录读不出的那一句，不是裸异常。发出的请求整份比对：开头读一次后端的数据版本，再读
    一次 META 头里的三项，之后不再读运行态；记录不变。"""
    cloud.run(R5, FUTURE)
    head = cloud.item(R5, "META")
    meta = json.loads(head["meta_json"])
    head["schema_version"] = meta["schema_version"] = True
    head["meta_json"] = json.dumps(meta, ensure_ascii=False)
    cloud.table.put_item(Item=head)
    before = {kind: cloud.item(R5, kind) for kind in ("META", "STATE")}
    requests = aws_requests(monkeypatch)

    assert cli_exit([cmd, R5, *CLOUD]) == Exit(2, "", f"run {R5} 的提交记录不完整或形态不对，本命令不能显示它。\n")
    assert list(requests) == [
        AwsRequest("ssm", "GetParameter", {"Name": "/gherkai-backend/data-versions"}),
        AwsRequest("dynamodb", "GetItem", {
            "TableName": "gherkai-runs", "Key": {"run_id": R5, "item_type": "META"}, "ConsistentRead": True,
            "ProjectionExpression": "#sv, #cv, #dl",
            "ExpressionAttributeNames": {"#sv": "schema_version", "#cv": "cli_version", "#dl": "deadline_at"}})]
    assert {kind: cloud.item(R5, kind) for kind in ("META", "STATE")} == before


# 后端的闸以 error 变体结束一个同格式的 run 时写进运行态的原因（ADR 0031 决定三「结束写」小节说明表下）与它对应的提交记录：运行定义
# 记下的 worker 协议版本比后端的 2 高或低、协议版本那一键为 null（定义违约）、没有记下 worker 镜像
_BACKEND_ENDINGS = {
    "protocol-higher": ({"worker_protocol_version": 3}, "这个 run 记下的 worker 协议版本是 3，后端是 2，后端不再执行它。"),
    "protocol-lower": ({"worker_protocol_version": 1}, "这个 run 记下的 worker 协议版本是 1，后端是 2，后端不再执行它。"),
    "protocol-null": ({"worker_protocol_version": None}, "提交记录不完整或形态不对，后端不再执行它。"),
    "no-worker-images": ({"worker_task_defs": None}, "提交记录没有记下 worker 镜像，后端不再执行它。"),
}


@pytest.mark.parametrize("view", ["status", "status-json", "list-runs", "list-runs-json"])
@pytest.mark.parametrize("ending", list(_BACKEND_ENDINGS))
def test_a_run_the_backend_ended_as_error_shows_the_backend_reason_as_written(ending, view, cloud, monkeypatch):
    """云端（moto）一个同格式的 run（job a 执行中、b 待执行，期限在一天之后），运行定义的协议版本或 worker 镜像一项是 `_BACKEND_ENDINGS`
    里的那种，后端的闸以结束写的 error 变体结束了它（这里由生产的 `DynamoDBRunStore.end_run_as_error` 写下同一份运行态）。读运行态的
    使用者看到的就是那一句原因，不加别的话、不给命令（ADR 0031 决定三「结束写」小节说明表下）：status 以退出码 1 结束，人读形态的
    标准输出是状态行、run 级说明、各 job 的表与结束时刻，标准错误是一个空行接报告与记录的位置，--json 的标准输出是运行态的那一份文档、
    run 与两个 job 的说明都是这一句；list-runs 以退出码 0 结束、标准错误为空，人读的表里提示一格、--json 的这一项的说明都是这一句。本机
    的发行版本为 1.5.0，时区固定为 Asia/Shanghai（list-runs 的人读时刻按本机时区显示）。"""
    changes, reason = _BACKEND_ENDINGS[ending]
    installed_as(monkeypatch, "1.5.0")
    cloud.run(R5, FUTURE)
    head = cloud.item(R5, "META")
    head["meta_json"] = json.dumps({**json.loads(head["meta_json"]), **changes}, ensure_ascii=False)
    cloud.table.put_item(Item=head)
    assert cloud.writer.end_run_as_error(R5, reason, ended_at="2030-01-01T12:00:00+00:00") is True
    cmd = view.removesuffix("-json")
    try:
        with pytest.MonkeyPatch.context() as mp:
            mp.setenv("TZ", "Asia/Shanghai")
            time.tzset()
            got = cli_exit([cmd, *([R5] if cmd == "status" else []), *CLOUD, *(["--json"] if view.endswith("-json") else [])])
    finally:
        time.tzset()

    ended, deadline = "2030-01-01T12:00:00+00:00", "2030-01-02T12:00:00+00:00"
    table, bucket = "gherkai-runs", "gherkai-artifacts"
    if view == "status":
        assert _as_shown(view, got) == (
            1, [f"run {R5}: error", f"message={reason}", Table(["scope_id", "状态", "session"], [["a", "error", "-"], ["b", "error", "-"]]),
                f"ended_at={ended}"],
            f"\n报告: s3://{bucket}/reports/{R5}/index.html\n"
            f"运行元信息: ddb://{table}/{R5}#META、ddb://{table}/{R5}#STATE\n"
            f"判定明细: s3://{bucket}/reports/{R5}/jobs/\n")
    elif view == "status-json":
        assert _as_shown(view, got) == (1, {
            "run_id": R5, "status": "error", "started_at": "t0", "ended_at": ended, "message": reason, "claim_count": 1,
            "jobs": [{"scope_id": "a", "status": "error", "session_id": None, "claimed_at": "2030-01-01T12:00:00+00:00",
                      "message": reason},
                     {"scope_id": "b", "status": "error", "session_id": None, "message": reason}],
            "deadline_at": deadline,
            "artifacts": {"run_meta": f"ddb://{table}/{R5}#META", "run_state": f"ddb://{table}/{R5}#STATE",
                          "jobs_dir": f"s3://{bucket}/reports/{R5}/jobs/", "report_index": f"s3://{bucket}/reports/{R5}/index.html"}},
            "")
    elif view == "list-runs":
        assert _as_shown(view, got) == (0, [Table(
            ["run_id", "状态", "开始（本地）", "结束（本地）", "已运行", "允许运行至（本地）", "job", "版本", "提示"],
            [[R5, "error", "t0", "2030-01-01 20:00:00", "-", "2030-01-02 20:00:00", "2", "未知", reason]])], "")
    else:
        assert _as_shown(view, got) == (0, {
            "backend": "cloud", "prefix": "gherkai-", "region": "us-east-1", "ddb_table": table, "cli_version": "1.5.0",
            "run_record_format_version": 2,
            "runs": [{"run_id": R5, "status": "error", "started_at": "t0", "ended_at": ended, "message": reason,
                      "job_counts": {"error": 2}, "deadline_at": deadline, "detached": False, "cli_version": None,
                      "run_record_format_version": 2}]}, "")
