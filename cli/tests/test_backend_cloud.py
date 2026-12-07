"""cli --backend cloud 接线层测试。

**只验接线，不引 moto、不连真 AWS**：adapter 行为已由 core 包 moto 全覆盖，cli 再测是重复且破窄腰。
做法——patch `compose._make_ddb_table`/`_make_s3_client`（store 句柄）+ `preflight_cloud_resources`（探活）
+ `resolve_worker_variant`（variant 解析）返回**记录调用的 fake**，验证：
- `run` 只有本机后端：给出 cloud 即以退出码 2 结束并指向 submit，此前不做任何检查、不发任何云端调用（ADR 0016 决策 A）；
- 云端 submit / status / explain 构造了正确的 store adapter：DDB 拿 table 句柄、三个 S3 件套共享同一个 client；submit 的提交记录
  是定义前缀下的一个 jobs 对象加 runs 表里的头与运行态（ADR 0016「cli `--backend {local,cloud}`」节，ADR 0030 决定六「云端提交记录」条）；
- **命名（ADR 0033「命名：资源名由一个前缀推出」一节）**：各资源名只由 --prefix 推出（{prefix}runs/artifacts/events/cluster），
  没有单资源的选项、环境变量或配置键；
- **preflight fail-fast**：资源不存在即以退出码 2 结束 + 错误点名 prefix（ADR 0033「preflight fail-fast」节）；缺 boto3、
  建 run 撞 AWS 错同样以退出码 2 结束（ADR 0030 决定七「失败退出码分层」）；
- CLI 一侧不装配 FargateEngine：起 worker task 的是推进器 Lambda（ADR 0016 决策 C），云端 submit 只写提交记录；
- artifacts 在 cloud 下是 s3://+ddb:// 形态；
- **三道闸的次序与退出码**：数据版本 → 资源 preflight → worker 镜像 variant 解析，
  前一道拦下时后面的一次都不执行；variant miss 即以退出码 2 结束、不回落（ADR 0037 决策 7 / 0038）；解析结果进 definition
  （ADR 0038「运行时与 preflight」的「选择进 definition」条）；
- 带 `--expose-local` 时起不来守护进程、守护进程起隧道失败或在回报之前崩溃都以退出码 2 结束、不建 run；run 已存在时同样以
  退出码 2 结束、不改原有的记录（ADR 0035 决策 3「云端 `submit`」）。守护进程在线程里以真实的管道执行（`_inline_children`），
  隧道服务是假实现。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from gherkai_cli import __main__ as m
from gherkai_core.data_versions import DATA_VERSIONS_MUST_MATCH
from gherkai_core.wire import WORKER_PROTOCOL_VERSION
from gherkai_runtime import data_versions as _dv
from gherkai_runtime import names as _names
from gherkai_runtime import tunnel as gtunnel

from _backend_data_versions import stub_backend_data_versions, with_interface
from _inline_children import daemon_logs, inline_children  # noqa: F401 —— 夹具：submit 启动的后台进程在线程里执行
from test_main import _fake_schedule_factory, _plan_progress
from _exits import (  # noqa: E402,F401
    aws_requests, AwsRequest, call_exit, CallExit, cli_exit, Dir, Exit, File, file_ops, FileOp, json_doc, json_lines,
    lambda_exit, LambdaExit, Link, Logged, main_exit, matching, matching_text, outcome, parse_output, process_exit,
    Raised, Spawn, spawns, Table, Tree, tree, typed, WorkerExit,
)


def _write_feature(tmp_path: Path) -> Path:
    feat = tmp_path / "demo.feature"
    feat.write_text("Feature: demo\n  Scenario: s\n    When \"做点啥\"\n", encoding="utf-8")
    return feat


# ---- fake boto3 句柄：记录关键调用，不连真 AWS ----
# 云端 status / explain 读运行态之前先读 META 顶层的 run 记录格式版本（ADR 0037 决策 7）：假 table 对 META 键给本格式的头
_META_HEADER = {"Item": {"run_id": "r1", "item_type": "META", "schema_version": 2, "cli_version": "1.5.0"}}


class _FakeTable:
    """假 DDB table 句柄：DynamoDBRunStore 吃它（put_item/update_item/get_item/meta.client.exceptions）。

    `puts` 留下每次 put_item 的 Item 原样——definition 真值只在云端后端的 DDB 写里（不落本地文件），
    要验「某字段真进了 definition」就从这里取（经 serialize，比断言构造入参更贴真实落库）。
    """
    def __init__(self, record):
        from botocore.exceptions import ClientError

        self._record = record
        self.puts: list[dict] = []
        # 与 botocore 生成的异常类一样是 ClientError 的子类：adapter 从它的 response 里取条件不成立时带回的条目
        self.meta = type("Meta", (), {"client": type("C", (), {"exceptions": type("E", (), {
            "ConditionalCheckFailedException": type("CCFE", (ClientError,), {})})()})()})()

    def put_item(self, **kw):
        self._record.append(("ddb", "put_item"))
        self.puts.append(kw.get("Item", {}))
    def update_item(self, **kw): self._record.append(("ddb", "update_item"))
    def get_item(self, **kw):
        self._record.append(("ddb", "get_item"))
        return {}  # 读回空（submit 只写不读；此处防御）


class _FakeS3:
    """假 S3 client：三个件套共享一个；记录 put_object，`puts` 留下每次 put_object 的参数原样（含正文）。没有 head_bucket：用户一侧
    不探测产物桶（ADR 0033 preflight 节「preflight 探哪些资源」条），哪条路径调了它即失败。"""
    def __init__(self, record):
        self._record = record
        self.id = id(self)  # 用于断言「三个件套拿的是同一个 client」
        self.puts: list[dict] = []

    def put_object(self, **kw):
        self._record.append(("s3", "put_object", kw.get("Key")))
        self.puts.append(kw)


def _patch_data_versions(monkeypatch) -> list:
    """云端命令开头读后端数据版本的那一步换成替身（`_backend_data_versions`），读到本方的三个值、不建 ssm client；返回记下各次读的列表。
    比较与说明照常经生产代码，判读与说明的逐字在 runtime 的 test_backend_data_versions 里验。"""
    reads: list = []
    stub_backend_data_versions(monkeypatch, reads=reads)
    return reads


_STUB_DIGEST = "sha256:" + "ab" * 32   # 64 位十六进制，形态同真 manifest digest（打印缩到前 12 位）


def _stub_revision(engine: str) -> str:
    return f"arn:aws:ecs:us-east-1:111122223333:task-definition/gherkai-{engine}-worker:7"


# `_patch_cloud_handles` 的假对应关系记录里的推送时刻：带微秒与东八区的偏移，说明里它换算到本机时区、写到秒
STUB_VARIANT_PUSHED_AT = "2026-09-08T08:09:14.961520+08:00"
# `_patch_cloud_handles` 的假对应关系记录里的能力对象（`engine` 另按引擎补上）：全部合法的测试目标（设备目标的会话上限与真 worker
# 算出的相同）与会话预热支持
STUB_VARIANT_CAPABILITIES = {
    "targets": [{"device": "desktop", "ui_kinds": ["web"]},
                {"device": "android", "ui_kinds": ["web", "app"], "max_session_s": 8880},
                {"device": "ios", "ui_kinds": ["web", "app"], "max_session_s": 8880}],
    "session_warmup": True,
}


def _patch_cloud_handles(monkeypatch, record, *, preflight_err=None, variant_err=None, resolved_variant="base"):
    """patch store 钩子 + preflight（默认放行）+ 开头读后端数据版本的一步（读到本方的三个值）+ worker variant 闸（默认放行）返回
    记录调用的 fake（不连真 AWS）。

    preflight_cloud_resources 默认 patch 成返回 preflight_err（None 表示资源都在、放行）——它自己建 boto client 探活，
    测试里不真探，只验「接线调它 + 它的返回决定要不要以退出码 2 结束」。返回 (fake_s3, made, preflight_calls)。

    **开头读后端数据版本**的替身见 `_patch_data_versions`，每次读记进 `made["data_versions"]`；要后端记下别的值，在本函数之后再调
    `stub_backend_data_versions`。

    **worker variant 闸（ADR 0038）同理 patch `resolve_worker_variant`**：它的真实实现要读 SSM 映射 + 探 ECS/ECR。
    默认给每个被问到的引擎一条假 resolution（variant 取显式给的 `--worker-variant`，缺省则 `resolved_variant`
    ——模拟「解析到部署级默认指针」）；`variant_err=WorkerVariantError(...)` 改成拦下的情形。调用入参记进
    `made["variant"]`（可验次序、engines 只含本 run 用到的、不带发行版本）。记录里的协议版本与本 CLI 的相同，能力对象是
    `STUB_VARIANT_CAPABILITIES`：声明全部合法的测试目标与会话预热支持，解析之后核镜像能力的那一步对不以它为题的用例一律放行；
    以它为题的用例另给替身。

    `build_fargate_engines` patch 成一调即失败：CLI 一侧不装配 FargateEngine（ADR 0016 决策 C），哪条路径调了它即红。
    """
    fake_s3 = _FakeS3(record)
    made = {"ddb_tables": [], "s3_clients": [], "variant": [], "data_versions": None}
    preflight_calls = []

    def fake_make_ddb(table, *, region, profile):
        record.append(("make", "ddb_table", table, region, profile))
        t = _FakeTable(record)
        made["ddb_tables"].append(t)
        return t

    def fake_make_s3(*, region, profile):
        record.append(("make", "s3_client", region, profile))
        made["s3_clients"].append(fake_s3)
        return fake_s3

    def fake_preflight(**kwargs):
        preflight_calls.append(kwargs)
        return preflight_err

    def forbidden_fargate(**kwargs):
        raise AssertionError("CLI 一侧不装配 FargateEngine（起 worker task 的是推进器 Lambda）")

    def fake_resolve_variant(**kwargs):
        made["variant"].append(kwargs)
        if variant_err is not None:
            raise variant_err
        effective = kwargs.get("variant") or resolved_variant
        return {
            e: m.compose.WorkerResolution(
                engine=e, variant=effective, revision_arn=_stub_revision(e), digest=_STUB_DIGEST,
                worker_protocol_version=WORKER_PROTOCOL_VERSION,
                capabilities={"engine": e, **STUB_VARIANT_CAPABILITIES},
                pushed_at=STUB_VARIANT_PUSHED_AT)
            for e in kwargs["engines"]
        }

    made["data_versions"] = _patch_data_versions(monkeypatch)
    monkeypatch.setattr(m.compose, "_make_ddb_table", fake_make_ddb)
    monkeypatch.setattr(m.compose, "_make_s3_client", fake_make_s3)
    monkeypatch.setattr(m.compose, "preflight_cloud_resources", fake_preflight)
    monkeypatch.setattr(m.compose, "build_fargate_engines", forbidden_fargate)
    monkeypatch.setattr(m.compose, "resolve_worker_variant", fake_resolve_variant)
    return fake_s3, made, preflight_calls


def _definition(table, s3=None) -> dict:
    """从假句柄的写入里取回提交记录（ADR 0030 决定六「云端提交记录」条）：头（META item）的 meta_json，给了假 S3 client 时再按头里
    的 jobs_ref 取回那次 put_object 写下的 jobs 对象、放回 `jobs` 键，即整份运行定义。只看头部字段的用例不必给 s3。"""
    metas = [it for it in table.puts if it.get("item_type") == "META"]
    assert metas, "没有写 META item（definition 未落库）"
    d = json.loads(metas[-1]["meta_json"])
    if s3 is not None:
        [body] = [kw["Body"] for kw in s3.puts if metas[-1]["jobs_ref"] == f"s3://{kw['Bucket']}/{kw['Key']}"]
        d["jobs"] = json.loads(body)
    return d


def _clear_resource_env(monkeypatch) -> None:
    monkeypatch.delenv("AWS_RESOURCE_PREFIX", raising=False)


# ---- run 只有本机后端：给出 cloud 即以退出码 2 结束并指向 submit（ADR 0016 决策 A）----

def _forbid_run_steps(monkeypatch) -> None:
    """run 给出云端后端时，入口之后的每一步（读 feature、问本机 worker、解析 AWS 身份、建 store、起隧道、调度）一调即失败。"""
    def forbidden(*a, **k):
        raise AssertionError("run 给出云端后端时不该走到这一步")

    for name in ("load_feature", "resolve_worker_cmd", "query_capabilities", "engine_min_grace",
                 "resolve_aws_identity", "resolve_cloud_target", "build_local_stores", "build_cloud_stores", "build_engines"):
        monkeypatch.setattr(m.compose, name, forbidden)
    monkeypatch.setattr(m, "schedule", forbidden)
    monkeypatch.setattr(m, "_setup_tunnel", forbidden)


@pytest.mark.parametrize("mode", [[], ["--json"]], ids=["text", "json"])
def test_run_with_cloud_backend_exits_2_pointing_to_submit_before_any_check(tmp_path, monkeypatch, capsys, mode):
    """命令行给出 `run --backend cloud`：以退出码 2 结束，说明 run 只在本机执行、云端后端经 `gherkai submit --backend cloud` 提交。
    拒绝排在一切检查之前：不读 feature、不问本机 worker、不解析 AWS 身份、不起隧道、不落库，一次云端调用都不发。
    带 --json 时标准输出为空（机读契约：先看退出码，标准输出非空才解析），那句说明只在标准错误。"""
    record: list = []
    _fake_s3, made, preflight_calls = _patch_cloud_handles(monkeypatch, record)
    _forbid_run_steps(monkeypatch)
    reports = tmp_path / "reports"
    rc = m.main(["run", str(_write_feature(tmp_path)), "--backend", "cloud", "--report-dir", str(reports),
                 "--grace", "300", "--expose-local", "http://localhost:3000", *mode])
    assert rc == 2
    cap = capsys.readouterr()
    assert cap.out == ""
    err = cap.err
    assert "gherkai run 只在本机执行" in err and "--backend" in err and "gherkai submit --backend cloud" in err
    assert "--backend local" not in err   # 后端由命令行给出：不提「用 --backend local 覆盖配置文件」
    assert "Traceback" not in err
    assert record == [] and preflight_calls == [] and made["variant"] == []
    assert not reports.exists()


def test_run_with_cloud_backend_and_submit_only_flags_still_points_to_submit(tmp_path, monkeypatch, capsys):
    """按 submit 的写法在 run 上同给 `--backend cloud` 与 run 没有的云端参数（--prefix、--worker-variant）：仍是那句指向
    submit 的说明、退出码 2，不被「不认识的参数」的报错盖过，也不做任何检查。"""
    record: list = []
    _fake_s3, made, preflight_calls = _patch_cloud_handles(monkeypatch, record)
    _forbid_run_steps(monkeypatch)
    rc = m.main(["run", str(_write_feature(tmp_path)), "--backend", "cloud", "--prefix", "stage-",
                 "--worker-variant", "login", "--json"])
    assert rc == 2
    cap = capsys.readouterr()
    assert cap.out == ""
    assert "gherkai submit --backend cloud" in cap.err
    assert "unrecognized arguments" not in cap.err
    assert record == [] and preflight_calls == [] and made["variant"] == []


@pytest.mark.parametrize("argv", [
    ["run", "--backend", "cloud"],
    ["run", "--backend", "cloud", "--json"],
    ["run", "--backend=cloud", "--json"],
    ["run", "--backend", "cloud", "--prefix=stage-", "--json"],
    ["run", "--backend", "local", "--backend", "cloud"],
    ["run", "--back", "cloud", "--json"],
    ["run", "--backend", "local", "--back=cloud"],
], ids=["no-feature", "no-feature-json", "equals-form", "submit-only-flag-equals-form", "last-backend-wins",
        "abbreviated-option", "abbreviated-option-overrides-earlier-local"])
def test_run_with_cloud_backend_points_to_submit_even_when_other_arguments_are_wrong(monkeypatch, capsys, argv):
    """云端后端下 run 一律先给那句指向 submit 的说明：没有给 feature、选项写成等号形式、带着 submit 才有的参数时都一样，
    不被「缺少 features」「不认识的参数」这类解析报错盖过；退出码 2，标准输出为空，不做任何检查。"""
    record: list = []
    _fake_s3, made, preflight_calls = _patch_cloud_handles(monkeypatch, record)
    _forbid_run_steps(monkeypatch)
    rc = m.main(argv)
    assert rc == 2
    cap = capsys.readouterr()
    assert cap.out == ""
    assert "gherkai run 只在本机执行" in cap.err and "gherkai submit --backend cloud" in cap.err
    assert "required" not in cap.err and "unrecognized arguments" not in cap.err
    assert record == [] and preflight_calls == [] and made["variant"] == []


@pytest.mark.parametrize("override", [["--back", "local"], ["--back=local"], ["--backend", "local"]],
                         ids=["abbreviated", "abbreviated-equals-form", "full-name"])
def test_run_whose_last_backend_is_local_is_not_turned_away(tmp_path, monkeypatch, capsys, override):
    """对偶：命令行先给 cloud、后面又给 local（含参数解析接受的缩写写法）时，生效的后端是 local，run 照常进入本机路径，
    不给那句指向 submit 的说明。这里用一个不存在的 feature 让本机路径在入口校验处停下。"""
    monkeypatch.chdir(tmp_path)
    rc = m.main(["run", "missing.feature", "--backend", "cloud", *override, "--json"])
    cap = capsys.readouterr()
    assert "gherkai submit --backend cloud" not in cap.err
    assert rc == 2 and "missing.feature" in cap.err


def test_run_help_is_available_with_cloud_backend_on_the_command_line(capsys):
    """对偶：同给 --help 时照常打印帮助、退出码 0，不被那句拒绝拦下。"""
    with pytest.raises(SystemExit) as ei:
        m.main(["run", "--backend", "cloud", "--help"])
    assert ei.value.code == 0
    assert "usage:" in capsys.readouterr().out


def test_run_without_a_feature_on_the_local_backend_is_reported_by_argument_parsing(capsys):
    """对偶：本机后端下没有给 feature，仍由命令行解析报出缺少参数、退出码 2，不改说成「改用 submit」。"""
    with pytest.raises(SystemExit) as ei:
        m.main(["run", "--backend", "local"])
    assert ei.value.code == 2
    err = capsys.readouterr().err
    assert "features" in err and "gherkai submit --backend cloud" not in err


def test_run_without_cloud_backend_reports_submit_only_flags_as_unrecognized(tmp_path, capsys):
    """对偶：没有给出云端后端时，run 不认识的参数照常由命令行解析报出、退出码 2，不改说成「改用 submit」。"""
    with pytest.raises(SystemExit) as ei:
        m.main(["run", str(_write_feature(tmp_path)), "--prefix", "stage-"])
    assert ei.value.code == 2
    err = capsys.readouterr().err
    assert "unrecognized arguments: --prefix stage-" in err
    assert "gherkai submit --backend cloud" not in err


def test_run_help_describes_only_the_local_backend(capsys):
    """run 的 --help 与入口拒绝不许漂移：--backend 一项写明云端后端用 submit；只用于云端的参数不出现在 run 上。"""
    import re

    with pytest.raises(SystemExit):
        m.main(["run", "--help"])
    out = re.sub(r"\s+", " ", capsys.readouterr().out)   # argparse 按终端宽度折行，折行处原本是空格
    assert "gherkai submit --backend cloud" in out
    for flag in ("--prefix", "--ddb-table", "--s3-bucket", "--worker-variant",
                 "--events-table", "--cluster", "--subnet", "--security-group", "CloudWatch"):
        assert flag not in out, flag


def test_run_and_submit_do_not_accept_cloud_execution_flags(tmp_path):
    """事件表、cluster、子网与安全组不在任何子命令上：云端后端只经 submit 执行，这几项取自推进器 Lambda 的环境变量
    （ADR 0016 决策 C），在提交侧唯一可能的作用是改「提交前检查」探哪个资源，给错值会把「探针指错」伪装成「后端未部署」，
    故探针一律按 --prefix 推。run 另不收资源名与 variant 参数：run 只有本机后端，它们在本机路径上没有消费方。"""
    parser = m._build_parser()
    feat = str(_write_feature(tmp_path))
    for flag in ("--events-table", "--cluster", "--subnet", "--security-group"):
        with pytest.raises(SystemExit) as ei:
            parser.parse_args(["submit", feat, "--backend", "cloud", flag, "whatever"])
        assert ei.value.code == 2, f"submit 不该认 {flag}"
    for flag in ("--events-table", "--cluster", "--subnet", "--security-group",
                 "--prefix", "--ddb-table", "--s3-bucket", "--worker-variant"):
        with pytest.raises(SystemExit) as ei:
            parser.parse_args(["run", feat, flag, "whatever"])
        assert ei.value.code == 2, f"run 不该认 {flag}"


# ---- 云端 submit 构造正确 store adapter + 参数 + 提交记录的存放 + S3 client 同一性 ----

def test_cloud_submit_wires_stores_with_correct_handles(tmp_path, monkeypatch, capsys):
    record: list = []
    fake_s3, made, _ = _patch_cloud_handles(monkeypatch, record)

    rc = m.main(["submit", str(_write_feature(tmp_path)), "--backend", "cloud",
                 "--prefix", "t-", "--region", "us-east-1"])
    assert rc == 0

    # 钩子按参数被调：ddb 用由前缀推出的表名、s3 只造一次（三件套共享）
    ddb_makes = [r for r in record if r[:2] == ("make", "ddb_table")]
    s3_makes = [r for r in record if r[:2] == ("make", "s3_client")]
    assert ddb_makes == [("make", "ddb_table", "t-runs", "us-east-1", None)]
    assert len(s3_makes) == 1, "S3 client 只该造一次（三个件套共享）"
    assert len(made["s3_clients"]) == 1 and made["s3_clients"][0] is fake_s3
    # 提交记录真写进 DDB——证 store adapter 真拿到可用句柄
    assert ("ddb", "put_item") in record


def test_cloud_submit_writes_one_jobs_object_under_the_definitions_prefix(tmp_path, monkeypatch, capsys):
    """云端 submit 的提交记录（ADR 0030 决定六「云端提交记录」条）：产物桶里唯一的写是定义前缀下这个 run 的一个 jobs 对象，带「键不存在
    才写」的条件、不带 tag，不在报告前缀之下；它先于 runs 表的两次写，头里的 jobs_ref 指向它，meta_json 里没有 jobs。DocString 正文
    原样在 jobs 对象里。"""
    import json
    import re

    record: list = []
    fake_s3, made, _ = _patch_cloud_handles(monkeypatch, record)
    feat = tmp_path / "d.feature"
    feat.write_text('Feature: F\n  Scenario: s\n    When "做" \n      """\n      多行正文\n      """\n', encoding="utf-8")

    rc = m.main(["submit", str(feat), "--backend", "cloud", "--prefix", "t-",
                 "--region", "us-east-1", "--report-dir", "team/reports"])
    assert rc == 0
    run_id = capsys.readouterr().out.strip()
    [put] = fake_s3.puts
    assert put["Bucket"] == "t-artifacts" and put["IfNoneMatch"] == "*" and "Tagging" not in put
    assert re.fullmatch(rf"definitions/{re.escape(run_id)}/[0-9a-f]{{32}}\.json", put["Key"]), put["Key"]
    writes = [r for r in record if r[:2] in (("s3", "put_object"), ("ddb", "put_item"))]
    assert [r[:2] for r in writes] == [("s3", "put_object"), ("ddb", "put_item"), ("ddb", "put_item")]
    head = made["ddb_tables"][0].puts[0]
    assert head["item_type"] == "META" and head["jobs_ref"] == f"s3://t-artifacts/{put['Key']}"
    assert "jobs" not in json.loads(head["meta_json"])
    jobs = json.loads(put["Body"])
    assert jobs[0]["scenarios"][0]["steps"][0]["argument"]["content"] == "多行正文"


# ---- 命名（ADR 0033「命名：资源名由一个前缀推出」一节）：各资源名只由 prefix 推出，没有单资源覆盖 ----

def test_cloud_submit_prefix_derives_default_names(tmp_path, monkeypatch, capsys):
    # 全走 prefix 推导（默认 gherkai-）。提交前检查不探测产物桶（ADR 0033 preflight 节「preflight 探哪些资源」条），不传桶名
    record: list = []
    _, _, preflight_calls = _patch_cloud_handles(monkeypatch, record)
    _clear_resource_env(monkeypatch)

    rc = m.main(["submit", str(_write_feature(tmp_path)), "--backend", "cloud", "--region", "us-east-1"])
    assert rc == 0
    # RunStore 表是 gherkai-runs（prefix 默认推导）
    assert ("make", "ddb_table", "gherkai-runs", "us-east-1", None) in record
    # preflight 拿到全套 prefix 推导名
    pf = preflight_calls[0]
    assert pf["prefix"] == "gherkai-"
    assert pf["runs_table"] == "gherkai-runs"
    assert pf["events_table"] == "gherkai-events"
    assert pf["cluster"] == "gherkai-cluster"
    assert "bucket" not in pf and "s3" not in pf


def test_cloud_submit_prefix_custom_switches_whole_set(tmp_path, monkeypatch, capsys):
    # --prefix prod- 一键切整套默认名（多环境），jobs 对象写进 prod-artifacts
    record: list = []
    fake_s3, _, preflight_calls = _patch_cloud_handles(monkeypatch, record)
    _clear_resource_env(monkeypatch)

    rc = m.main(["submit", str(_write_feature(tmp_path)), "--backend", "cloud", "--prefix", "prod-",
                 "--region", "us-east-1"])
    assert rc == 0
    pf = preflight_calls[0]
    assert pf["prefix"] == "prod-"
    assert pf["runs_table"] == "prod-runs" and pf["events_table"] == "prod-events" and pf["cluster"] == "prod-cluster"
    assert ("make", "ddb_table", "prod-runs", "us-east-1", None) in record
    assert [put["Bucket"] for put in fake_s3.puts] == ["prod-artifacts"]


@pytest.mark.parametrize("argv_head", [["submit", "F"], ["status", "r1"], ["explain", "r1"], ["list-runs"], ["settle-runs"],
                                       ["doctor"]], ids=lambda h: h[0])
@pytest.mark.parametrize("flag", ["--ddb-table", "--s3-bucket"])
def test_no_command_accepts_a_per_resource_name_flag(tmp_path, argv_head, flag):
    """没有给单个资源另起名字的选项（ADR 0033「命名」一节，被拒方案「给表与桶单独起名的覆盖层」）：各命令上都按不认识的参数以
    退出码 2 结束。"""
    argv = [str(_write_feature(tmp_path)) if a == "F" else a for a in argv_head]
    with pytest.raises(SystemExit) as ei:
        m._build_parser().parse_args([*argv, "--backend", "cloud", flag, "x"])
    assert ei.value.code == 2


def test_cloud_commands_ignore_the_retired_per_resource_env_vars(tmp_path, monkeypatch, capsys):
    # AWS_DDB_TABLE / AWS_S3_BUCKET 不再是产品的入口：设了也按 prefix 推出表名与桶名
    record: list = []
    fake_s3, _, _ = _patch_cloud_handles(monkeypatch, record)
    _clear_resource_env(monkeypatch)
    monkeypatch.setenv("AWS_DDB_TABLE", "ET")
    monkeypatch.setenv("AWS_S3_BUCKET", "EB")
    rc = m.main(["submit", str(_write_feature(tmp_path)), "--backend", "cloud", "--region", "us-east-1"])
    assert rc == 0
    assert [r for r in record if r[:2] == ("make", "ddb_table")] == [("make", "ddb_table", "gherkai-runs", "us-east-1", None)]
    assert [put["Bucket"] for put in fake_s3.puts] == ["gherkai-artifacts"]


def test_cloud_submit_missing_boto3_exits_2(tmp_path, monkeypatch, capsys):
    # 缺 boto3：preflight 的 import boto3 抛 ImportError → 退出码 2 + 报错点名 boto3（CLI 只转述 ImportError；
    # 库消费者装 `gherkai-core[aws]` extra 补，ADR 0037 决策 2c 起 CLI 发行包自带）
    _patch_data_versions(monkeypatch)

    def boom_import(**k):
        raise ImportError("No module named 'boto3'")

    monkeypatch.setattr(m.compose, "preflight_cloud_resources", boom_import)
    rc = m.main(["submit", str(_write_feature(tmp_path)), "--backend", "cloud",
                 "--region", "us-east-1"])
    assert rc == 2
    assert "boto3" in capsys.readouterr().err


# ---- preflight fail-fast：资源不存在 → 退出码 2 + 错误点名 prefix ----

def test_cloud_submit_preflight_missing_resource_exits_2_names_prefix(tmp_path, monkeypatch, capsys):
    # preflight 返回非 None（某资源不存在）→ 以退出码 2 结束，原样转述它的说明（点名缺的那一项与前缀）。
    record: list = []
    _patch_cloud_handles(monkeypatch, record,
                         preflight_err="--backend cloud 的后端缺少一项资源：用 --prefix='gherkai-' 拼出的 events 表 gherkai-events 不存在。")
    rc = m.main(["submit", str(_write_feature(tmp_path)), "--backend", "cloud", "--region", "us-east-1"])
    assert rc == 2
    err = capsys.readouterr().err
    assert "缺少一项资源" in err and "--prefix='gherkai-'" in err


# ---- 一个 run 的规模上限（ADR 0025「一个 run 的规模上限」）：云端 submit 与 plan 同一句说明、退出码 2，没有连云端 ----

def test_cloud_submit_over_the_job_cap_exits_2_before_any_cloud_call(tmp_path, monkeypatch, capsys):
    """两个后端同一个数：501 个 job 的 run 在云端 submit 上同样在计划阶段被拒，说明与 plan 逐字相同；数据版本比对、资源检查与
    建 run 一次都没有执行。"""
    from test_main import _size_cap_line, _write_feature_with_jobs

    record: list = []
    _, made, preflight_calls = _patch_cloud_handles(monkeypatch, record)
    feat = str(_write_feature_with_jobs(tmp_path, 501))
    assert m.main(["plan", feat]) == 2
    planned = _size_cap_line(capsys.readouterr().err)
    assert m.main(["submit", feat, "--backend", "cloud", "--region", "us-east-1"]) == 2
    assert _size_cap_line(capsys.readouterr().err) == planned
    assert record == [] and preflight_calls == [] and made["ddb_tables"] == [] and made["variant"] == []


# ---- 写提交记录撞 AWS 错（表不可达）→ 退出码 2 ----

def test_cloud_submit_create_run_aws_error_exits_2(tmp_path, monkeypatch, capsys):
    # preflight 放行，但写提交记录时 put_item 抛 botocore（如权限）→ 以退出码 2 结束、一句诊断，不打回溯。
    from botocore.exceptions import ClientError

    record: list = []
    _, made, _ = _patch_cloud_handles(monkeypatch, record)
    real_make = m.compose._make_ddb_table

    def make_failing(table, *, region, profile):
        t = real_make(table, region=region, profile=profile)

        def boom_put(**kw):
            raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": "denied"}}, "PutItem")

        t.put_item = boom_put
        return t

    monkeypatch.setattr(m.compose, "_make_ddb_table", make_failing)
    rc = m.main(["submit", str(_write_feature(tmp_path)), "--backend", "cloud",
                 "--region", "us-east-1"])
    assert rc == 2
    err = capsys.readouterr().err
    # 出错的是头的写（运行态之前）：这个 run 确定没有建成，不说「不确定」；点名出错的那一项（运行状态表）与前缀
    assert "写提交记录失败（运行状态表 gherkai-runs，用 --prefix='gherkai-' 拼出）" in err
    assert "没有建立 run，处理好原因之后请重新提交。" in err and "产物桶" not in err
    assert "不确定" not in err and "Traceback" not in err


_NOT_CREATED = "没有建立 run，处理好原因之后请重新提交。"


@pytest.mark.parametrize("code, sentence", [
    ("PreconditionFailed", "已经存在，没有重新建立。请重新执行这条命令。"),
    ("ConditionalRequestConflict", _NOT_CREATED),
    ("AccessDenied", _NOT_CREATED),
])
def test_cloud_submit_jobs_object_write_failure_exits_2_before_any_table_write(tmp_path, monkeypatch, capsys, code, sentence):
    """写 jobs 对象（建 run 的第一步）失败：换了键仍得到 412（键已存在）按 run 已存在报出，别的 S3 错误按写记录失败报出，都以退出码 2 结束、不打
    回溯；runs 表一次都没有写（ADR 0030 决定六「建 run 的次序与失败时留下的」）。"""
    from botocore.exceptions import ClientError

    record: list = []
    fake_s3, made, _ = _patch_cloud_handles(monkeypatch, record)

    def failing_put(**kw):
        record.append(("s3", "put_object", kw.get("Key")))
        raise ClientError({"Error": {"Code": code, "Message": code}}, "PutObject")

    fake_s3.put_object = failing_put
    rc = m.main(["submit", str(_write_feature(tmp_path)), "--backend", "cloud",
                 "--region", "us-east-1"])
    cap = capsys.readouterr()
    assert rc == 2 and cap.out == ""
    assert sentence in cap.err and "不确定" not in cap.err and "Traceback" not in cap.err
    assert ("ddb", "put_item") not in record and made["ddb_tables"][0].puts == []
    if sentence == _NOT_CREATED:
        # 资源检查不探测产物桶，桶这一侧的问题由写 jobs 对象这一步报出、点名桶（ADR 0033 preflight 节「preflight 探哪些资源」条）
        assert "写提交记录失败（产物桶 gherkai-artifacts，用 --prefix='gherkai-' 拼出）" in cap.err


def test_cloud_submit_create_run_network_error_names_both_table_and_bucket(tmp_path, monkeypatch, capsys):
    # 没有收到响应的错误（网络）分不出出在哪一步：两项都点名
    from botocore.exceptions import EndpointConnectionError

    record: list = []
    fake_s3, _, _ = _patch_cloud_handles(monkeypatch, record)

    def failing_put(**kw):
        raise EndpointConnectionError(endpoint_url="https://s3.us-east-1.amazonaws.com")

    fake_s3.put_object = failing_put
    assert m.main(["submit", str(_write_feature(tmp_path)), "--backend", "cloud", "--region", "us-east-1"]) == 2
    err = capsys.readouterr().err
    assert "写提交记录失败（运行状态表 gherkai-runs 或产物桶 gherkai-artifacts，用 --prefix='gherkai-' 拼出）" in err
    assert _NOT_CREATED in err


def _state_put_failing_with(make, error):
    """包住假 table 的构造：运行态（STATE）的 put_item 抛 error，头照常写下。"""
    def make_failing(table, *, region, profile):
        t = make(table, region=region, profile=profile)
        real_put = t.put_item

        def put_item(**kw):
            if kw["Item"]["item_type"] == "STATE":
                raise error
            return real_put(**kw)

        t.put_item = put_item
        return t

    return make_failing


# 照抄的云端命令里没有 profile 时（三层都没有给，交给 SDK 的缺省），建 run 结果不确定那一句在命令之后的提醒（逐字）
_TERMINAL_REMINDER = "（这条命令没有带 profile，请在环境变量与这次提交时相同的终端里、同一个项目目录下执行，提交时给过 --config 的照样带上）"
# 云端 submit 在建 run 之前的两行：plan 与解析到的 worker 镜像变体（`_patch_cloud_handles` 的替身给出的那一条）
_SUBMIT_PLAN_LINES = ("plan: 1 job(s)  (default_engine=novaact)\n"
                      "novaact: variant base · digest sha256:abababababab · revision "
                      "arn:aws:ecs:us-east-1:111122223333:task-definition/gherkai-novaact-worker:7\n")


@pytest.mark.parametrize("error", ["throttled", "read_timeout"])
def test_cloud_submit_state_write_error_says_the_run_may_exist_and_how_to_check(tmp_path, monkeypatch, capsys, error):
    """建 run 写运行态那一步出错（限流在 SDK 重试用尽之后、读超时）：run 有没有建成不确定（ADR 0030 决定六「建 run 的次序与失败时
    留下的」一项）。submit 以退出码 2 结束、stdout 为空，那一句说不确定、给出与提交成功时同一条可照抄的 `status` 命令，查不到再重新
    提交；不说「没有建立 run」，也不说「已经存在」。头已写下（运行态之前的各步都成功了）。

    这次提交带了 `--region`、没有给 profile：照抄的命令带着 region 与报告前缀（ADR 0041 决策六「照抄的云端命令」一条），命令里没有
    `--profile`，所以命令之后提醒在环境变量与这次提交时相同的终端里、同一个项目目录下执行（profile 的几种来源见下面的用例）。"""
    from botocore.exceptions import ClientError, ReadTimeoutError

    boom = (ClientError({"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "slow down"}}, "PutItem")
            if error == "throttled" else ReadTimeoutError(endpoint_url="https://dynamodb.us-east-1.amazonaws.com/"))
    _clear_resource_env(monkeypatch)
    _, made, _ = _patch_cloud_handles(monkeypatch, [])
    monkeypatch.setattr(m.compose, "new_run_id", lambda at=None: _FIXED_RUN_ID)
    monkeypatch.setattr(m.compose, "_make_ddb_table", _state_put_failing_with(m.compose._make_ddb_table, boom))
    argv = _cloud_submit_argv(tmp_path)
    assert argv[argv.index("--region") + 1] == "us-east-1"
    rc = m.main(argv)
    cap = capsys.readouterr()
    assert (rc, cap.out, cap.err) == (2, "", _SUBMIT_PLAN_LINES + (
        f"submit --backend cloud 写入 run {_FIXED_RUN_ID} 的运行状态记录时出错（{boom}），不确定这个 run 有没有建成。"
        f"请先用 gherkai status {_FIXED_RUN_ID} --backend cloud --prefix gherkai- --region us-east-1 --report-dir reports "
        f"查看{_TERMINAL_REMINDER}；过几秒仍查不到这个 run 再重新提交。\n"))
    assert [it["item_type"] for it in made["ddb_tables"][0].puts] == ["META"]


# 照抄的云端命令里的 profile（ADR 0041 决策六「照抄的云端命令」一条）：这条命令解析出了 profile 就带上，不论取自命令行选项、环境变量
# AWS_PROFILE 还是项目配置文件；三层都没有给（交给 SDK 的缺省，只设了 SDK 自己读的 AWS_DEFAULT_PROFILE 也是）时不带。值带空格时加
# 引号。每项是（命令行另给的选项、环境变量、配置文件 [common] 里的 profile、命令里 region 之后应出现的那一段）。那一段为空的几项，命令里
# 没有 profile；只设 AWS_DEFAULT_PROFILE 的那一项给它一个值，命令若带了 SDK 缺省的 profile 名就照得出
_PROFILE_CASES = {
    "option": (["--profile", "team dev"], {}, None, " --profile 'team dev'"),
    "config-file": ([], {}, "team dev", " --profile 'team dev'"),
    "environment": ([], {"AWS_PROFILE": "env prof"}, None, " --profile 'env prof'"),
    "none": ([], {}, None, ""),
    "AWS_DEFAULT_PROFILE-only": ([], {"AWS_DEFAULT_PROFILE": "sdk prof"}, None, ""),
    "environment-over-config-file": ([], {"AWS_PROFILE": "env prof"}, "team dev", " --profile 'env prof'"),
    "option-over-environment": (["--profile", "team dev"], {"AWS_PROFILE": "env prof"}, None, " --profile 'team dev'"),
}


def _isolate_project_config(tmp_path: Path, monkeypatch) -> None:
    """项目配置文件只取用例自己写的：去掉执行测试的机器上的 GHERKAI_CONFIG，并切到临时目录（当前目录里的 gherkai.toml 也会被读到）；
    前缀取默认值（去掉 AWS_RESOURCE_PREFIX）。"""
    _clear_resource_env(monkeypatch)
    monkeypatch.delenv("GHERKAI_CONFIG", raising=False)
    monkeypatch.chdir(tmp_path)


def _arrange_profile_case(tmp_path: Path, monkeypatch, case: str) -> "tuple[list[str], str]":
    """按 `_PROFILE_CASES` 的一项摆好环境变量与项目配置文件，返回（命令行另给的选项，命令里 region 之后应出现的那一段）。"""
    options, env, config_profile, shown = _PROFILE_CASES[case]
    _isolate_project_config(tmp_path, monkeypatch)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    if config_profile is not None:
        config = tmp_path / "gherkai.toml"
        config.write_text(f'[common]\nprofile = "{config_profile}"\n', encoding="utf-8")
        options = [*options, "--config", str(config)]
    return list(options), shown


def _profile_case_argv(tmp_path: Path, monkeypatch, case: str) -> "tuple[list[str], str]":
    """`_arrange_profile_case` 之后的云端 submit 整条参数（region 由命令行给出，宿主上的 AWS_REGION 不影响结果）与那一段。"""
    options, shown = _arrange_profile_case(tmp_path, monkeypatch, case)
    return _cloud_submit_argv(tmp_path, *options), shown


@pytest.mark.parametrize("case", list(_PROFILE_CASES))
def test_cloud_submit_progress_command_carries_the_region_and_the_profile_the_command_resolved(tmp_path, monkeypatch, capsys, case):
    """提交成功时给的查进度命令：`--backend cloud --prefix` 之后带这次解析出的 `--region`，解析出了 profile 时再带 `--profile`（不论取自
    命令行选项、环境变量 AWS_PROFILE 还是项目配置文件；值带空格时加引号），最后是这次提交的报告前缀；三层都没有给时不带（只设了
    AWS_DEFAULT_PROFILE 也不带）。配置文件的 profile 排在环境变量之后，两者都有时带环境变量的那一个。"""
    _patch_cloud_handles(monkeypatch, [])
    monkeypatch.setattr(m.compose, "new_run_id", lambda at=None: _FIXED_RUN_ID)
    argv, shown = _profile_case_argv(tmp_path, monkeypatch, case)
    rc = m.main(argv)
    cap = capsys.readouterr()
    assert (rc, cap.out, cap.err) == (0, f"{_FIXED_RUN_ID}\n", _SUBMIT_PLAN_LINES + (
        "已提交到云端（提交记录已落库，云端已接管推进，可关机）。查进度："
        f"gherkai status {_FIXED_RUN_ID} --backend cloud --prefix gherkai- --region us-east-1{shown} --report-dir reports\n"))


@pytest.mark.parametrize("case", list(_PROFILE_CASES))
def test_cloud_submit_state_write_error_reminds_to_use_the_same_terminal_when_the_command_has_no_profile(
        tmp_path, monkeypatch, capsys, case):
    """建 run 结果不确定时那一句：命令与提交成功时给的同一条；命令里没有 profile 时（三层都没有给、交给 SDK 的缺省），命令之后提醒这条
    命令没有带 profile、请在环境变量与这次提交时相同的终端里、同一个项目目录下执行，只说怎样复现、不说取值；命令里带着 profile 时
    （含取自环境变量 AWS_PROFILE）没有这句提醒（ADR 0030 决定六「建 run 的次序与失败时留下的」一项）。"""
    from botocore.exceptions import ClientError

    boom = ClientError({"Error": {"Code": "InternalServerError", "Message": "internal"}}, "PutItem")
    _patch_cloud_handles(monkeypatch, [])
    monkeypatch.setattr(m.compose, "new_run_id", lambda at=None: _FIXED_RUN_ID)
    monkeypatch.setattr(m.compose, "_make_ddb_table", _state_put_failing_with(m.compose._make_ddb_table, boom))
    argv, shown = _profile_case_argv(tmp_path, monkeypatch, case)
    rc = m.main(argv)
    cap = capsys.readouterr()
    reminder = _TERMINAL_REMINDER if shown == "" else ""
    assert (rc, cap.out, cap.err) == (2, "", _SUBMIT_PLAN_LINES + (
        f"submit --backend cloud 写入 run {_FIXED_RUN_ID} 的运行状态记录时出错（{boom}），不确定这个 run 有没有建成。"
        f"请先用 gherkai status {_FIXED_RUN_ID} --backend cloud --prefix gherkai- --region us-east-1{shown} "
        f"--report-dir reports 查看{reminder}；过几秒仍查不到这个 run 再重新提交。\n"))


# 照抄的云端命令里的 region 是这条命令解析出来、交给 SDK 的那一个（ADR 0041 决策六「照抄的云端命令」一条），命令行没有给 --region 时
# 取自环境变量、项目配置文件或 profile 的配置（取值顺序见 ADR 0053 决策 2）。每项是（命令行另给的选项、环境变量、项目配置文件 [common]
# 的内容、AWS 配置文件的内容、应解析出的 region、命令里 region 之后应出现的那一段）
_REGION_CASES = {
    "option": (["--region", "eu-west-1"], {}, "", "", "eu-west-1", ""),
    "AWS_REGION": ([], {"AWS_REGION": "eu-west-2"}, "", "", "eu-west-2", ""),
    "AWS_DEFAULT_REGION": ([], {"AWS_DEFAULT_REGION": "eu-west-3"}, "", "", "eu-west-3", ""),
    "config-file": ([], {}, 'region = "ap-south-1"\n', "", "ap-south-1", ""),
    "profile-config": (["--profile", "team"], {}, "", "[profile team]\nregion = ap-northeast-1\n", "ap-northeast-1",
                       " --profile team"),
    "default-profile-config": ([], {}, "", "[default]\nregion = sa-east-1\n", "sa-east-1", ""),
    "AWS_DEFAULT_PROFILE-config": ([], {"AWS_DEFAULT_PROFILE": "team"}, "", "[profile team]\nregion = ca-central-1\n",
                                   "ca-central-1", ""),
}


@pytest.mark.parametrize("case", list(_REGION_CASES))
def test_cloud_submit_progress_command_carries_the_region_the_command_resolved(tmp_path, monkeypatch, capsys, case):
    """命令行没有给 --region 时，查进度命令里的 `--region` 是这次解析出来的那一个（环境变量、项目配置文件、profile 的配置），与这次建
    读写句柄所用的 region 相同；照抄到别的终端或目录里执行，查的仍是这次写入的那个 region。"""
    options, env, common, aws_config, region, shown = _REGION_CASES[case]
    _isolate_project_config(tmp_path, monkeypatch)
    for name in ("AWS_REGION", "AWS_DEFAULT_REGION"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    if common:
        config = tmp_path / "gherkai.toml"
        config.write_text("[common]\n" + common, encoding="utf-8")
        options = [*options, "--config", str(config)]
    if aws_config:
        aws_config_file = tmp_path / "aws-config"
        aws_config_file.write_text(aws_config, encoding="utf-8")
        monkeypatch.setenv("AWS_CONFIG_FILE", str(aws_config_file))
    record: list = []
    _patch_cloud_handles(monkeypatch, record)
    monkeypatch.setattr(m.compose, "new_run_id", lambda at=None: _FIXED_RUN_ID)
    rc = m.main(["submit", str(_write_feature(tmp_path)), "--backend", "cloud", *options])
    cap = capsys.readouterr()
    assert rc == 0 and cap.out == f"{_FIXED_RUN_ID}\n", cap.err
    assert cap.err.splitlines()[-1] == ("已提交到云端（提交记录已落库，云端已接管推进，可关机）。查进度："
                                        f"gherkai status {_FIXED_RUN_ID} --backend cloud --prefix gherkai- --region {region}{shown}"
                                        " --report-dir reports")
    handle_regions = {entry[3] if entry[1] == "ddb_table" else entry[2] for entry in record if entry[0] == "make"}
    assert handle_regions == {region}


@pytest.mark.parametrize("given, shown", [
    ([], "reports"),
    (["--report-dir", "team reports"], "'team reports'"),
    ("config-file", "'cfg reports'"),
], ids=["builtin", "option", "config-file"])
def test_cloud_submit_progress_command_carries_the_report_prefix(tmp_path, monkeypatch, capsys, given, shown):
    """查进度的 `status` 命令带这次提交解析出的报告前缀，内建缺省也带（ADR 0041 决策六「照抄的云端命令」一条）：照抄到另一个目录里执行，
    那里的项目配置文件另给的报告前缀不会顶替它。值带空格时加引号。"""
    _isolate_project_config(tmp_path, monkeypatch)
    options = list(given) if given != "config-file" else []
    if given == "config-file":
        config = tmp_path / "gherkai.toml"
        config.write_text('[common]\nreport-dir = "cfg reports"\n', encoding="utf-8")
        options = ["--config", str(config)]
    _patch_cloud_handles(monkeypatch, [])
    monkeypatch.setattr(m.compose, "new_run_id", lambda at=None: _FIXED_RUN_ID)
    rc = m.main(_cloud_submit_argv(tmp_path, *options))
    cap = capsys.readouterr()
    assert rc == 0 and cap.out == f"{_FIXED_RUN_ID}\n", cap.err
    assert cap.err.splitlines()[-1] == ("已提交到云端（提交记录已落库，云端已接管推进，可关机）。查进度："
                                        f"gherkai status {_FIXED_RUN_ID} --backend cloud --prefix gherkai- --region us-east-1"
                                        f" --report-dir {shown}")


def test_cloud_copyable_commands_quote_every_value_with_spaces():
    """照抄的云端命令里每个值都经 shell 转义：前缀、region、profile 与报告前缀带空格时各自加引号，命令粘贴进 shell 之后各值仍是一个
    参数。"""
    import shlex

    target = m.compose.resolve_cloud_target(prefix="team a-", region="us east 1", profile="team dev")
    status = m._status_cmd("r1", cloud=target, report_dir="my reports", wait=True)
    assert status == ("gherkai status r1 --backend cloud --prefix 'team a-' --region 'us east 1' --profile 'team dev' "
                      "--report-dir 'my reports' --wait")
    assert shlex.split(status)[3:] == ["--backend", "cloud", "--prefix", "team a-", "--region", "us east 1", "--profile", "team dev",
                                       "--report-dir", "my reports", "--wait"]


def _parse_copied(command: str):
    """把照抄的整条 gherkai 命令按 shell 分词，再交回同一个命令行解析器：解析不过时 argparse 以退出码 2 结束（`SystemExit`）。"""
    import shlex

    tokens = shlex.split(command)
    assert tokens[0] == "gherkai"
    return m._build_parser().parse_args(tokens[1:])


@pytest.mark.parametrize("profile, report_dir", [
    ("-qa", "reports"),
    ("team dev", "-reports"),
    ("-team dev", "-my reports"),
], ids=["profile-leading-dash", "report-prefix-leading-dash", "both-with-spaces"])
def test_cloud_copyable_commands_parse_back_to_the_same_values(profile, report_dir):
    """照抄的云端命令交回同一个命令行解析器，还原出的定位参数与报告前缀与原值相同（ADR 0041 决策六「照抄的云端命令」一条：照抄即可
    执行）。以连字符开头的值写成 `--选项=值`：写成「选项 值」两段时解析器把这个值当作下一个选项，报这个选项缺少值、以退出码 2 结束。
    AWS 的 profile 名可以以连字符开头（如 `[profile -qa]`），报告前缀是原样的值，两者都会以这种值出现；其余的值仍写成两段。"""
    target = m.compose.resolve_cloud_target(prefix="p-", region="eu-west-1", profile=profile)
    for command in (m._status_cmd("r1", cloud=target, report_dir=report_dir),
                    m._status_cmd("r1", cloud=target, report_dir=report_dir, wait=True)):
        ns = _parse_copied(command)
        assert (ns.command, ns.run_id, ns.backend, ns.prefix, ns.region, ns.profile, ns.report_dir) == (
            "status", "r1", "cloud", "p-", "eu-west-1", profile, report_dir), command
    shown = m._status_cmd("r1", cloud=target, report_dir=report_dir)
    assert ("--profile=" in shown) is profile.startswith("-") and ("--report-dir=" in shown) is report_dir.startswith("-")
    assert " --prefix p- --region eu-west-1 " in shown  # 不以连字符开头的值照旧写成两段


def test_cloud_submit_progress_command_with_a_leading_dash_profile_from_the_config_file_parses_back(tmp_path, monkeypatch, capsys):
    """项目配置文件里给的 profile 以连字符开头（`profile = "-qa"`）：提交成功时给的查进度命令交回命令行解析器，还原出的 profile 就是
    它，照抄即可执行。"""
    _isolate_project_config(tmp_path, monkeypatch)
    config = tmp_path / "gherkai.toml"
    config.write_text('[common]\nprofile = "-qa"\n', encoding="utf-8")
    _patch_cloud_handles(monkeypatch, [])
    monkeypatch.setattr(m.compose, "new_run_id", lambda at=None: _FIXED_RUN_ID)
    rc = m.main(_cloud_submit_argv(tmp_path, "--config", str(config)))
    cap = capsys.readouterr()
    assert rc == 0, cap.err
    command = cap.err.splitlines()[-1].split("查进度：", 1)[1]
    ns = _parse_copied(command)
    assert (ns.run_id, ns.prefix, ns.region, ns.profile, ns.report_dir) == (_FIXED_RUN_ID, "gherkai-", "us-east-1", "-qa", "reports")


def _local_copyable_commands(root) -> "list[str]":
    """产品给出的每一种本机照抄命令：`status`（带与不带 `--wait`）、`list-runs`、`settle-runs`（带与不带 run 标识）。"""
    return [m._status_cmd("r1", report_dir=root), m._status_cmd("r1", report_dir=root, wait=True),
            m._list_runs_cmd(report_dir=root),
            m.compose.settle_runs_command("r1", report_dir=root), m.compose.settle_runs_command(report_dir=root)]


def test_local_copyable_commands_parse_back_to_the_local_backend_and_the_same_report_dir():
    """本机的照抄命令（status、list-runs、settle-runs）经同一处拼出定位的一段，交回命令行解析器还原出本机后端与同一个报告目录。"""
    root = Path("/r/my reports")
    for command, expected in zip(_local_copyable_commands(root),
                                 ("status", "status", "list-runs", "settle-runs", "settle-runs")):
        ns = _parse_copied(command)
        assert (ns.command, ns.backend, ns.report_dir) == (expected, "local", str(root)), command


def test_copyable_options_are_assembled_only_by_the_shared_helper():
    """照抄命令里的「选项加值」只由 `compose.copyable_option` 拼出（ADR 0041 决策六「照抄的云端命令」一条）：别处另拼一份「选项 加
    转义后的值」，以连字符开头的值就会被解析器当作下一个选项。所以命令行入口的各模块与部署命令的源码里不另做 shell 转义：`shlex` 只用在
    两处，转义 run 标识（照抄命令的位置参数，不跟在选项之后）与部署命令交给 cdk 的解释器路径（不是选项的值）。按语法树找，不论
    拼法写成逗号分隔、加号还是 f-string 都照得出；`from shlex import` 与给 `shlex` 起别名同样算另做转义。"""
    import ast

    repo = Path(m.__file__).resolve().parents[2]
    sources = [*sorted((repo / "cli" / "gherkai_cli").rglob("*.py")), repo / "deploy_aws" / "gherkai_deploy_aws" / "cli.py"]
    found: set = set()
    for source in sources:
        tree = ast.parse(source.read_text(encoding="utf-8"))
        name = source.relative_to(repo).as_posix()
        calls = {id(node.func): node for node in ast.walk(tree) if isinstance(node, ast.Call)}
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "shlex":
                found.add((name, "from shlex import"))
            elif isinstance(node, ast.Import) and any(a.name == "shlex" and a.asname for a in node.names):
                found.add((name, "import shlex as"))
            elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "shlex":
                found.add((name, ast.unparse(calls.get(id(node), node))))
    assert found == {("cli/gherkai_cli/__main__.py", "shlex.quote(run_id)"),
                     ("deploy_aws/gherkai_deploy_aws/cli.py", "shlex.quote(sys.executable)")}


def test_cloud_submit_interrupted_commands_carry_the_locator_and_the_report_prefix():
    """submit 被打断时的两种说法都给按 run 标识查看的 `status`，带定位后端的一段与报告前缀：建 run 中途的那一句与建 run 结果不确定的
    那一句同一条命令、同一种结构（先查看，过几秒仍查不到这个 run 再重新提交）；建 run 已返回的给查进度的命令。"""
    target = m.compose.resolve_cloud_target(prefix="p-", region="eu-west-1", profile="team dev")
    status = m._status_cmd("r1", cloud=target, report_dir="my reports")
    assert status == "gherkai status r1 --backend cloud --prefix p- --region eu-west-1 --profile 'team dev' --report-dir 'my reports'"
    assert m._cloud_submit_interrupted("creating", "r1", target=target, report_dir="my reports", tunnel_lost=False) == (
        f"提交被中断。run r1 可能已经写入云端，请先用 {status} 查看；过几秒仍查不到这个 run 再重新提交。")
    uncertain = m._cloud_create_uncertain("r1", "CAUSE", target=target, report_dir="my reports", tunneled=False)
    assert uncertain.endswith(f"请先用 {status} 查看；过几秒仍查不到这个 run 再重新提交。")
    assert m._cloud_submit_interrupted("created", "r1", target=target, report_dir="my reports", tunnel_lost=False) == (
        f"run r1 已经提交，提交命令随后被中断。查进度：{status}")


def test_local_copyable_commands_carry_the_local_backend_and_the_report_dir(monkeypatch):
    """本机后端的照抄命令带 `--backend local` 与解析之后的报告目录（ADR 0041 决策六「照抄的本机命令」一条），不带
    region 与 profile，环境里设了它们也一样。"""
    monkeypatch.setenv("AWS_REGION", "eu-west-1")
    monkeypatch.setenv("AWS_PROFILE", "env prof")
    root = Path("/r/my reports")
    backend = m._Backend(report_root=root)
    assert backend.status_cmd("r1") == "gherkai status r1 --backend local --report-dir '/r/my reports'"
    assert backend.status_cmd("r1", wait=True) == "gherkai status r1 --backend local --report-dir '/r/my reports' --wait"
    assert m._list_runs_cmd(report_dir=root) == "gherkai list-runs --backend local --report-dir '/r/my reports'"
    assert m.compose.settle_runs_command("r1", report_dir=root) == (
        "gherkai settle-runs r1 --backend local --report-dir '/r/my reports'")
    assert m.compose.settle_runs_command(report_dir=root) == "gherkai settle-runs --backend local --report-dir '/r/my reports'"


def test_local_copyable_commands_stay_local_where_the_project_config_selects_the_cloud_backend(tmp_path, monkeypatch):
    """执行照抄命令的目录里有把后端设为 cloud 的项目配置文件：产品给出的每一种本机照抄命令原样交回 `main`，走的都是本机分支，报告目录
    是命令里的那一个（命令行选项优先于配置文件）。命令里不带 `--backend local` 时，后端取自这份配置文件，`status` 与 `settle-runs`
    在云端报未找到 run，不带 run 标识的 `settle-runs` 在云端没有未结束的 run 时以 0 结束而本机的 run 仍停在执行中。各命令在选定后端
    之后的第一步截住：云端一支是解析云端目标，本机一支是报告目录的入口检查。"""
    import shlex

    _isolate_project_config(tmp_path, monkeypatch)
    (tmp_path / "gherkai.toml").write_text(
        '[common]\nbackend = "cloud"\nreport-dir = "cloud-reports"\n[cloud]\nprefix = "stage-"\n', encoding="utf-8")
    reports = (tmp_path / "my reports").resolve()
    monkeypatch.setattr(m, "_cloud_target", lambda args: pytest.fail("照抄的本机命令落到了云端后端"))
    reached: list = []

    def local_report_root(args):
        reached.append((args.backend, args.report_dir))
        return 2

    monkeypatch.setattr(m, "_local_report_root", local_report_root)
    for command in _local_copyable_commands(reports):
        reached.clear()
        assert m.main(shlex.split(command)[1:]) == 2, command
        assert reached == [("local", str(reports))], command


def _command_literals_by_function() -> "set[tuple[str, str]]":
    """命令行包与 runtime 包各模块的源码里拼照抄命令的字面量，按所在的函数记成（函数名，哪一种）：字符串（docstring 除外）里出现的
    命令开头 `gherkai status` / `gherkai list-runs` / `gherkai settle-runs`、`--backend cloud --prefix` 与 `--backend local`（后面不论接什么）
    记为 "text"；列表或元组里相邻的 "gherkai" 与子命令记为子命令名，相邻的 "--backend" 与 "cloud" 记为 "cloud locator"，相邻的
    "--backend" 与 "local" 记为 "local locator"。"""
    import ast
    import re

    sources = [*sorted(Path(m.__file__).parent.glob("*.py")), *sorted(Path(m.compose.__file__).parent.glob("*.py"))]
    command_text = re.compile(r"gherkai (status|list-runs|settle-runs)\b|--backend cloud --prefix|--backend local\b")
    found: set = set()

    def visit(node, function: str) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function = node.name
        if (isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings
                and command_text.search(node.value)):
            found.add((function, "text"))
        if isinstance(node, (ast.List, ast.Tuple)):
            values = [e.value if isinstance(e, ast.Constant) else None for e in node.elts]
            for first, second in zip(values, values[1:]):
                if first == "gherkai" and second in ("status", "list-runs", "settle-runs"):
                    found.add((function, second))
                if (first, second) == ("--backend", "cloud"):
                    found.add((function, "cloud locator"))
                if (first, second) == ("--backend", "local"):
                    found.add((function, "local locator"))
        for child in ast.iter_child_nodes(node):
            visit(child, function)

    for source in sources:
        tree = ast.parse(source.read_text(encoding="utf-8"))
        docstrings = {id(node.body[0].value) for node in ast.walk(tree)
                      if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                      and node.body and isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant)}
        visit(tree, "<module>")
    return found


def test_copyable_commands_are_assembled_only_by_the_shared_helpers():
    """照抄的 gherkai 命令只由 `_status_cmd`、`_list_runs_cmd` 与 `compose.settle_runs_command` 拼出，定位云端后端的一段只由
    `_cloud_locator` 拼出，定位本机后端的一段（`--backend local` 与报告目录）只由 `compose.local_locator` 拼出（ADR 0041 决策六「照抄的
    云端命令」一条：判断只有一处，各条说明共用）。别处另写一份拼法，就可能与共用的这一处对不上：漏带后端、region、profile 或报告前缀，
    值没有转义，而那条提示的用例用的值恰好照不出来。命令行入口之外，本机后台推进进程的日志也给照抄的 settle-runs 命令，所以 runtime
    包的源码一并查。例外有三处，都不是定位一个 run 的命令：run 给出云端后端时那一句，它请使用者给 `--backend local`，只点名这个选项、
    不是照抄即可执行的整条命令，查看结果的命令它不写出，请使用者用 submit 成功时给出的那一条（照抄的云端 status 要带提交解析出的定位
    参数，这句话里还没有解析）；doctor 的 `--backend local` 与 `--prefix` 相抵时那一句与目标不支持时指向 `doctor --backend local` 的
    那一句，只点名选项。查本机的 doctor 请人查云端的那条 doctor 命令（`_cloud_doctor_cmd`）不在例外里：它的定位段经 `_cloud_locator`
    拼出。"""
    import types

    assert _command_literals_by_function() == {
        ("_status_cmd", "status"), ("_list_runs_cmd", "list-runs"), ("settle_runs_command", "settle-runs"),
        ("_cloud_locator", "cloud locator"), ("local_locator", "local locator"), ("_run_cloud_backend_message", "text"),
        ("_doctor_sides_gate", "text"), ("target_rejections", "text"),
    }
    for filled in (set(), {"backend"}):
        assert "gherkai status" not in m._run_cloud_backend_message(types.SimpleNamespace(config_filled=filled))


def test_cloud_submit_state_write_error_with_a_tunnel_releases_the_daemon_and_says_the_tunnel_is_gone(
        tmp_path, monkeypatch, capsys, inline_children):
    """带隧道时运行态那一步出错：守护进程没有收到 run 的标识，submit 先关闭它的标准输入、等它关闭会话退出，再打出「不确定」那一句，
    句末说明隧道已不再可用、run 如果已经建成其中要访问被测应用的 job 会失败。"""
    from botocore.exceptions import ClientError

    boom = ClientError({"Error": {"Code": "InternalServerError", "Message": "internal"}}, "PutItem")
    _patch_cloud_handles(monkeypatch, [])
    service = _install_fake_tunnel(monkeypatch)
    monkeypatch.setattr(m.compose, "new_run_id", lambda at=None: _FIXED_RUN_ID)
    monkeypatch.setattr(m.compose, "_make_ddb_table", _state_put_failing_with(m.compose._make_ddb_table, boom))
    daemon_when_reported: list[tuple] = []
    real_progress = m._progress

    def progress(*a, **k):
        if a and "不确定这个 run 有没有建成" in str(a[0]):
            daemon_when_reported.append((service.closed, inline_children.only().returncode))
        real_progress(*a, **k)

    monkeypatch.setattr(m, "_progress", progress)
    rc = m.main(_cloud_submit_argv(tmp_path, "--expose-local", ORIGIN))
    inline_children.settle()
    cap = capsys.readouterr()
    assert rc == 2 and cap.out == ""
    [line] = [ln for ln in cap.err.splitlines() if "不确定" in ln]
    assert line.endswith("过几秒仍查不到这个 run 再重新提交。隧道已不再可用，这个 run 如果已经建成，其中要访问被测应用的 job 会失败。")
    assert daemon_when_reported == [(True, 0)]   # 会话已关闭，主体已经返回
    assert daemon_logs() == {}    # 守护进程没有收到 run 的标识


# ---- 后端的报告前缀不是缺省值：照抄的 status 命令带着这次提交的 --report-dir（ADR 0041 决策六「照抄的云端命令」一条）----

_REAL_PREFLIGHT = m.compose.preflight_cloud_resources  # 导入时取到的真实实现：`_patch_cloud_handles` 会把它换成替身


class _BackendProbes:
    """提交前检查所探的后端资源的替身（DynamoDB、ECS 与 Lambda 三个句柄合一）：两张表、cluster、task definition 与三个 Lambda 都在，
    两个推进 Lambda 的环境变量 `REPORT_DIR` 是 `report_dir`，即这个后端所用的报告前缀。"""

    def __init__(self, report_dir: str) -> None:
        self.report_dir = report_dir

    def describe_table(self, *, TableName):
        return {"Table": {"TableName": TableName, "TableStatus": "ACTIVE"}}

    def describe_clusters(self, *, clusters):
        return {"clusters": [{"clusterName": name, "status": "ACTIVE"} for name in clusters]}

    def describe_task_definition(self, *, taskDefinition):
        return {"taskDefinition": {"family": taskDefinition}}

    def get_function(self, *, FunctionName):
        return {"Configuration": {"FunctionName": FunctionName, "Environment": {"Variables": {"REPORT_DIR": self.report_dir}}}}


def _backend_with_report_prefix(monkeypatch, report_dir: str) -> None:
    """提交前检查换回真实实现、探的是 `_BackendProbes`：`--report-dir` 与后端的 `report_dir` 不一致时提交前即以退出码 2 结束，
    所以提交得过去的 `--report-dir` 只有后端所用的那一个。在 `_patch_cloud_handles` 之后调用。"""
    probes = _BackendProbes(report_dir)
    monkeypatch.setattr(m.compose, "preflight_cloud_resources",
                        lambda **kw: _REAL_PREFLIGHT(**kw, ddb=probes, ecs=probes, lam=probes))


def test_backend_with_a_custom_report_prefix_rejects_a_submission_without_it(tmp_path, monkeypatch, capsys):
    """用 `_backend_with_report_prefix` 的用例的前提：后端的报告前缀是 `custom` 时，不给 `--report-dir` 的提交（取内建缺省）在提交前
    以退出码 2 结束、不写记录，照抄的命令里少了这次的 `--report-dir` 就与后端对不上。"""
    record: list = []
    _isolate_project_config(tmp_path, monkeypatch)
    _patch_cloud_handles(monkeypatch, record)
    _backend_with_report_prefix(monkeypatch, "custom")
    rc = m.main(_cloud_submit_argv(tmp_path))
    cap = capsys.readouterr()
    assert rc == 2 and cap.out == ""
    assert "--report-dir 与云端后端所用的报告前缀不一致" in cap.err
    assert not [r for r in record if r[0] == "ddb"]


@pytest.mark.parametrize("expose", [False, True], ids=["plain", "tunneled"])
def test_cloud_submit_state_write_error_gives_a_status_command_with_the_custom_report_prefix(
        expose, tmp_path, monkeypatch, capsys, inline_children):
    """后端的报告前缀是 `custom`、提交时给了 `--report-dir custom`，建 run 写运行态那一步出错（结果不确定）：说明里给出的 status 命令带
    `--report-dir custom`，照抄执行时与后端的报告前缀一致（ADR 0041 决策六「照抄的云端命令」一条）。带不带隧道同一条命令。"""
    from botocore.exceptions import ClientError

    boom = ClientError({"Error": {"Code": "InternalServerError", "Message": "internal"}}, "PutItem")
    _isolate_project_config(tmp_path, monkeypatch)
    _patch_cloud_handles(monkeypatch, [])
    _backend_with_report_prefix(monkeypatch, "custom")
    if expose:
        _install_fake_tunnel(monkeypatch)
    monkeypatch.setattr(m.compose, "new_run_id", lambda at=None: _FIXED_RUN_ID)
    monkeypatch.setattr(m.compose, "_make_ddb_table", _state_put_failing_with(m.compose._make_ddb_table, boom))
    extra = ["--expose-local", ORIGIN] if expose else []
    rc = m.main(_cloud_submit_argv(tmp_path, "--report-dir", "custom", *extra))
    inline_children.settle()
    cap = capsys.readouterr()
    tail = "隧道已不再可用，这个 run 如果已经建成，其中要访问被测应用的 job 会失败。" if expose else ""
    assert (rc, cap.out, cap.err) == (2, "", (
        "plan: 1 job(s)  (default_engine=novaact)\n"
        "提示：--max-concurrency=4 超过后端为单个 run 设的并发上限 1，本 run 将按 1 并行——要更高并发由部署方调高后端 stack"
        "（gherkai-deploy-aws）的 MAX_CONCURRENCY 后重新部署。\n"
        "novaact: variant base · digest sha256:abababababab · revision "
        "arn:aws:ecs:us-east-1:111122223333:task-definition/gherkai-novaact-worker:7\n"
        f"submit --backend cloud 写入 run {_FIXED_RUN_ID} 的运行状态记录时出错（{boom}），不确定这个 run 有没有建成。"
        f"请先用 gherkai status {_FIXED_RUN_ID} --backend cloud --prefix gherkai- --region us-east-1 --report-dir custom "
        f"查看{_TERMINAL_REMINDER}；过几秒仍查不到这个 run 再重新提交。{tail}\n"))


# ---- 本机 run 只走 build_engines（SubprocessEngine），不注入 S3 落点 ----

def test_local_uses_subprocess_not_fargate(tmp_path, monkeypatch, capsys):
    # local 不走 build_fargate_engines（走 build_engines/SubprocessEngine）。
    box = {"fargate": 0}
    monkeypatch.setattr(m.compose, "build_fargate_engines", lambda **k: box.__setitem__("fargate", box["fargate"] + 1) or {})
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
    rc = m.main(["run", str(_write_feature(tmp_path)), "--report-dir", str(tmp_path / "r"), "--quiet"])
    assert rc == 0
    assert box["fargate"] == 0  # local 从不造 FargateEngine


def test_local_does_not_inject_artifact_s3(tmp_path, monkeypatch):
    # local 模式不注入 artifact_s3（worker 报 file://、不上传）——ADR 0029 零行为变化
    box = {}
    real_build = m.compose.build_engines

    def spy_build(**kwargs):
        box.update(kwargs)
        return real_build(run_id=kwargs["run_id"], cli_version=kwargs["cli_version"])

    monkeypatch.setattr(m.compose, "build_engines", spy_build)
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
    rc = m.main(["run", str(_write_feature(tmp_path)), "--report-dir", str(tmp_path / "r"), "--quiet"])
    assert rc == 0
    assert box.get("artifact_s3") is None  # local 不注入


# ---- artifacts cloud 下是 s3://+ddb:// 形态 ----

def test_status_cloud_artifacts_follow_the_prefix_and_report_dir(monkeypatch, capsys):
    """status --json 的 artifacts 按由前缀推出的表名、桶名与 --report-dir 前缀拼：s3:// 报告与判定明细、ddb:// 元信息。"""
    class _PassedTable:
        def get_item(self, **kw):
            if kw["Key"]["item_type"] == "META":
                return _META_HEADER
            return {"Item": {"run_id": "r1", "item_type": "STATE", "status": "passed", "jobs": {}}}

    _patch_data_versions(monkeypatch)
    monkeypatch.setattr(m.compose, "_make_ddb_table", lambda table, *, region, profile: _PassedTable())
    assert m.main(["status", "r1", "--backend", "cloud", "--prefix", "t-", "--report-dir", "runs",
                   "--region", "us-east-1", "--json"]) == 0
    art = json.loads(capsys.readouterr().out)["artifacts"]
    assert art["jobs_dir"] == "s3://t-artifacts/runs/r1/jobs/"
    assert art["run_meta"] == "ddb://t-runs/r1#META" and art["run_state"] == "ddb://t-runs/r1#STATE"
    assert art["report_index"] == "s3://t-artifacts/runs/r1/index.html"


def test_status_cloud_reads_only_the_head_and_never_builds_an_s3_client(monkeypatch, capsys):
    """不带 `--wait` 的云端 status 只读提交记录的头与运行态（ADR 0030 决定六「读整份定义」一项末句）：不取 jobs 对象、不起 S3 client，
    读 META 时只投影头部的三个属性（记录格式版本、写出版本与期限）。"""
    gets: list[dict] = []

    class _PassedTable:
        def get_item(self, **kw):
            gets.append(kw)
            if kw["Key"]["item_type"] == "META":
                return _META_HEADER
            return {"Item": {"run_id": "r1", "item_type": "STATE", "status": "passed", "jobs": {}}}

    _patch_data_versions(monkeypatch)
    monkeypatch.setattr(m.compose, "_make_ddb_table", lambda table, *, region, profile: _PassedTable())
    monkeypatch.setattr(m.compose, "_make_s3_client", lambda **kw: pytest.fail("不带 --wait 的 status 不该起 S3 client"))
    assert m.main(["status", "r1", "--backend", "cloud", "--region", "us-east-1", "--json"]) == 0
    capsys.readouterr()
    [head_read] = [kw for kw in gets if kw["Key"]["item_type"] == "META"]
    assert set(head_read["ExpressionAttributeNames"].values()) == {"schema_version", "cli_version", "deadline_at"}


# ---- submit/status cloud 的 preflight/fail-fast 接线 ----

def test_submit_cloud_preflight_probes_taskdefs_and_lambda_chain(tmp_path, monkeypatch, capsys):
    """submit cloud 的 preflight 除表/桶/cluster 外还探：本 run 用到引擎的 task-def + 事件驱动链三 Lambda
    （任一缺就会提交成功而 run 不按正常的链推进，须挡在提交前）。"""
    record: list = []
    _, _, preflight_calls = _patch_cloud_handles(monkeypatch, record)
    _clear_resource_env(monkeypatch)

    rc = m.main(["submit", str(_write_feature(tmp_path)), "--backend", "cloud", "--region", "us-east-1"])
    assert rc == 0
    pf = preflight_calls[0]
    assert pf["task_defs"] == ["gherkai-novaact-worker"]
    assert pf["lambda_fns"] == ["gherkai-kicker", "gherkai-reconciler", "gherkai-exit-observer"]
    # 产物前缀一致性也在提交前比（--report-dir vs 推进器 REPORT_DIR，ADR 0033）——不传则该探针整体失效
    assert pf["report_dir"] == "reports"


def test_submit_cloud_preflight_probes_prefix_derived_names(tmp_path, monkeypatch, capsys):
    """submit 的 events 表/cluster 探针名一律按 --prefix 推（无 flag 可覆盖，见 test_run_and_submit_do_not_accept_cloud_execution_flags）。"""
    record: list = []
    _, _, preflight_calls = _patch_cloud_handles(monkeypatch, record)
    rc = m.main(["submit", str(_write_feature(tmp_path)), "--backend", "cloud",
                 "--region", "us-east-1", "--prefix", "stage-"])
    assert rc == 0
    pf = preflight_calls[0]
    assert pf["events_table"] == "stage-events" and pf["cluster"] == "stage-cluster"


def test_submit_cloud_passes_custom_report_dir_to_preflight(tmp_path, monkeypatch, capsys):
    """非默认 --report-dir 也要交给 preflight 比对（否则提交侧/推进侧前缀静默分裂、结果落别处）。"""
    record: list = []
    _, _, preflight_calls = _patch_cloud_handles(monkeypatch, record)
    rc = m.main(["submit", str(_write_feature(tmp_path)), "--backend", "cloud",
                 "--region", "us-east-1", "--report-dir", "mine"])
    assert rc == 0
    assert preflight_calls[0]["report_dir"] == "mine"


def test_submit_cloud_preflight_failure_exits_2(tmp_path, monkeypatch, capsys):
    """preflight 报资源缺（如链上 Lambda 不存在）→ 提交前以退出码 2 结束、不写任何东西。"""
    record: list = []
    _patch_cloud_handles(monkeypatch, record, preflight_err="Lambda 函数 gherkai-kicker 不存在——…")
    rc = m.main(["submit", str(_write_feature(tmp_path)), "--backend", "cloud", "--region", "us-east-1"])
    assert rc == 2
    assert not [r for r in record if r[0] == "ddb"]  # 没碰 runs 表（挡在 create_run 前）


def test_status_cloud_exits_2_when_the_definition_header_read_hits_an_aws_error(monkeypatch, capsys):
    """读 definition 头（status 的第一个云端读）遇到 AWS 错误：报云端不可达并以退出码 2 结束，不再读运行态。"""
    from botocore.exceptions import ClientError

    reads = []

    class _Table:
        def get_item(self, **kw):
            reads.append(kw["Key"]["item_type"])
            if kw["Key"]["item_type"] == "META":
                raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": "denied"}}, "GetItem")
            return {"Item": {"run_id": "r1", "item_type": "STATE", "status": "passed", "jobs": {}}}

    _patch_data_versions(monkeypatch)
    monkeypatch.setattr(m.compose, "_make_ddb_table", lambda table, *, region, profile: _Table())
    rc = m.main(["status", "r1", "--backend", "cloud", "--region", "us-east-1"])
    assert rc == 2 and reads == ["META"] and "云端不可达" in capsys.readouterr().err


def test_status_cloud_exits_2_when_the_first_state_read_hits_an_aws_error(monkeypatch, capsys):
    """不带 --wait 的云端 status 首次读运行态遇到 AWS 错误：报云端不可达并以退出码 2 结束（等待中的 --wait 按读写记录失败的类别说明，
    见 test_settle_cloud）。"""
    from botocore.exceptions import ClientError

    class _Table:
        def get_item(self, **kw):
            if kw["Key"]["item_type"] == "META":
                return _META_HEADER
            raise ClientError({"Error": {"Code": "ResourceNotFoundException", "Message": "no table"}}, "GetItem")

    _patch_data_versions(monkeypatch)
    monkeypatch.setattr(m.compose, "_make_ddb_table", lambda t, *, region, profile: _Table())
    rc = m.main(["status", "r1", "--backend", "cloud", "--region", "us-east-1"])
    assert rc == 2 and "云端不可达" in capsys.readouterr().err


def test_status_cloud_pending_run_gives_no_hint(monkeypatch, capsys):
    """不带 --wait 的云端 status 对全部 job 还是 pending 的 run 不给提示：status --wait 不唤醒推进（ADR 0054 决策八「等待中的 status
    --wait」），提示它能接着推进与实际行为不符。"""
    class _Table:
        def get_item(self, **kw):
            if kw["Key"]["item_type"] == "META":
                return _META_HEADER
            return {"Item": {"run_id": "r1", "item_type": "STATE", "status": "pending", "detached": True,
                             "jobs": {"a": {"scope_id": "a", "status": "pending"}}}}

    _patch_data_versions(monkeypatch)
    monkeypatch.setattr(m.compose, "_make_ddb_table", lambda t, *, region, profile: _Table())
    rc = m.main(["status", "r1", "--backend", "cloud", "--region", "us-east-1"])
    cap = capsys.readouterr()
    assert rc == 0 and cap.err == "" and cap.out.startswith("run r1: pending")


# ---- 云端 submit 带 --expose-local：其余以退出码 2 结束的出口（ADR 0035 决策 3「云端 `submit`」）----
# 守护进程以真实的管道与线程执行（`_inline_children`）。建成、守护进程在检查前后退出、建 run 撞 AWS 错与 Ctrl-C 的用例在
# test_tunnel_cli；这里是起不来守护进程、它起隧道失败、它在回报之前崩溃与 run 已存在四个出口。

ORIGIN = "http://localhost:3000"
_PUBLIC = "https://t.ngrok-free.app"
_FIXED_RUN_ID = "20300102T030405Z-abcdef"


class _FakeTunnelService:
    """登记进 `tunnel.PROVIDERS` 的假隧道服务：只模仿口子的外部表面（前置检查、起隧道、返回对象的 close），记下起隧道与关闭。"""

    def __init__(self) -> None:
        self.starts: list = []
        self.start_error: BaseException | None = None
        self.closed = False

    def provider(self) -> "_FakeTunnelService":
        return self

    def check_prerequisites(self) -> None:
        pass

    def start(self, local_origin, *, closes_at, timeout_s=gtunnel.START_TIMEOUT_S):
        self.starts.append(closes_at)
        if self.start_error is not None:
            raise self.start_error
        return gtunnel.TunnelInfo(url=_PUBLIC, local_origin=gtunnel.normalize_origin(local_origin),
                                  warmup_url=gtunnel.warmup_url_for(_PUBLIC, "a" * 32), closer=self._close)

    def _close(self) -> None:
        self.closed = True


def _install_fake_tunnel(monkeypatch) -> _FakeTunnelService:
    service = _FakeTunnelService()
    monkeypatch.setitem(gtunnel.PROVIDERS, "ngrok", service.provider)
    return service


def _cloud_submit_argv(tmp_path: Path, *extra: str) -> list[str]:
    return ["submit", str(_write_feature(tmp_path)), "--backend", "cloud", "--region", "us-east-1",
            *extra]


def test_submit_cloud_cannot_start_the_tunnel_daemon(tmp_path, monkeypatch, capsys, inline_children):
    """起不来隧道守护进程：一句说明、退出码 2、stdout 为空；没有起隧道，也没有碰 runs 表。"""
    record: list = []
    _fake_s3, made, _ = _patch_cloud_handles(monkeypatch, record)
    service = _install_fake_tunnel(monkeypatch)
    inline_children.popen_error = OSError("Cannot allocate memory")
    rc = m.main(_cloud_submit_argv(tmp_path, "--expose-local", ORIGIN))
    cap = capsys.readouterr()
    assert rc == 2 and cap.out == ""
    assert "无法启动持有隧道的本机后台进程：Cannot allocate memory。没有提交。" in cap.err
    assert service.starts == [] and made["ddb_tables"] == []


def test_submit_cloud_prints_the_daemons_tunnel_failure_as_is_and_builds_no_run(tmp_path, monkeypatch, capsys,
                                                                               inline_children):
    """守护进程起不来隧道：它回报那一句与退出码 2，submit 原样打出、退出码 2、stdout 为空，不建 run；会话没有建成，所以没有关闭调用。"""
    record: list = []
    _fake_s3, made, _ = _patch_cloud_handles(monkeypatch, record)
    service = _install_fake_tunnel(monkeypatch)
    sentence = "隧道没有建成：authentication failed（ERR_NGROK_105）。"
    service.start_error = gtunnel.TunnelError(sentence)
    rc = m.main(_cloud_submit_argv(tmp_path, "--expose-local", ORIGIN))
    inline_children.settle()
    cap = capsys.readouterr()
    assert rc == 2 and cap.out == ""
    assert sentence in cap.err.splitlines() and "已提交" not in cap.err
    assert made["ddb_tables"] == [] and inline_children.only().returncode == 2 and not service.closed


def test_submit_cloud_exits_2_when_the_daemon_exits_before_reporting(tmp_path, monkeypatch, capsys, inline_children):
    """守护进程在回报之前崩溃：submit 读到回报管道的文件结束，说明它退出了、没有提交，退出码 2、stdout 为空，不建 run。"""
    record: list = []
    _fake_s3, made, _ = _patch_cloud_handles(monkeypatch, record)
    service = _install_fake_tunnel(monkeypatch)
    service.start_error = RuntimeError("boom")
    inline_children.expect_crash_before_report()
    rc = m.main(_cloud_submit_argv(tmp_path, "--expose-local", ORIGIN))
    inline_children.settle()
    cap = capsys.readouterr()
    assert rc == 2 and cap.out == ""
    assert "持有隧道的本机后台进程退出了，没有提交；它退出之前如果有输出，原因在上面。处理好原因之后请重新执行。" in cap.err
    assert made["ddb_tables"] == []
    inline_children.only().expect_error(RuntimeError)


@pytest.mark.parametrize("expose", [True, False], ids=["tunneled", "plain"])
def test_submit_cloud_run_already_exists_exits_2_after_releasing_the_daemon(expose, tmp_path, monkeypatch, capsys,
                                                                           inline_children):
    """云端已有同一个 run 标识的记录：建 run 不改任何东西，submit 打出「已经存在」那一句、退出码 2、stdout 为空。带隧道时 submit 先关闭
    守护进程的标准输入、等它退出再打出这一句：守护进程没有收到 run 的标识，这句打出时它的主体已经关闭会话、返回。替身不另加等待，
    这一点由 submit 自己的等待保证。"""
    _fake_s3, _made, _ = _patch_cloud_handles(monkeypatch, [])
    service = _install_fake_tunnel(monkeypatch)
    monkeypatch.setattr(m.compose, "new_run_id", lambda at=None: _FIXED_RUN_ID)
    real_make = m.compose._make_ddb_table

    def make_occupied(table, *, region, profile):
        t = real_make(table, region=region, profile=profile)

        def put_item(**kw):  # 这个 run 的头已由别的建 run 写下：「条目不存在」的条件挡下，带回的头指向别的 jobs 对象，什么都没写
            raise t.meta.client.exceptions.ConditionalCheckFailedException({
                "Error": {"Code": "ConditionalCheckFailedException", "Message": "The conditional request failed"},
                "Item": {"run_id": {"S": _FIXED_RUN_ID}, "item_type": {"S": "META"},
                         "jobs_ref": {"S": f"s3://B/definitions/{_FIXED_RUN_ID}/{'f' * 32}.json"}},
            }, "PutItem")

        t.put_item = put_item
        return t

    monkeypatch.setattr(m.compose, "_make_ddb_table", make_occupied)
    sentence = f"run {_FIXED_RUN_ID} 已经存在，没有重新建立。请重新执行这条命令。"
    daemon_when_reported: list[tuple] = []
    real_progress = m._progress

    def progress(*a, **k):
        if expose and a and str(a[0]) == sentence:
            daemon_when_reported.append((service.closed, inline_children.only().returncode))
        real_progress(*a, **k)

    monkeypatch.setattr(m, "_progress", progress)
    rc = m.main(_cloud_submit_argv(tmp_path, *(["--expose-local", ORIGIN] if expose else [])))
    inline_children.settle()
    cap = capsys.readouterr()
    assert rc == 2 and cap.out == ""
    assert sentence in cap.err.splitlines() and "已提交" not in cap.err
    if expose:
        child = inline_children.only()
        assert daemon_when_reported == [(True, 0)]   # 会话已关闭，主体已经返回
        assert child.returncode == 0 and daemon_logs() == {} and service.closed
    else:
        assert inline_children.children == [] and service.starts == []


# ---- 云端后端与 worker 定位链 / steps 定制面的边界（ADR 0037 决策 3/4）----

def _spy_run_meta(monkeypatch):
    """记录 definition 构造入参（云端后端只写 DDB、不落本地文件，故从构造处取真值）。"""
    box = {}
    real = m.RunMeta

    def spy(**kwargs):
        box.update(kwargs)
        return real(**kwargs)

    monkeypatch.setattr(m, "RunMeta", spy)
    return box


def test_cloud_submit_does_not_consult_local_worker(tmp_path, monkeypatch, capsys):
    """云端 submit **不查本机 worker**：不走定位链（ADR 0037 决策 3 的 miss preflight 只管本机执行），也不向本机 worker 问停止宽限下限。

    cloud 的 worker 在 Fargate 容器里运行（镜像/task-def 由 cloud preflight 探），停止宽限是 task-def 的 stopTimeout、
    够不够由 `doctor --backend cloud` 的 worker.grace 行比对；提交机器压根不必装 worker 运行时——若在此也查，
    纯 cloud 用户会被本机环境无理由挡住。
    """
    record: list = []
    _patch_cloud_handles(monkeypatch, record)
    monkeypatch.setattr(m.compose, "resolve_worker_cmd",
                        lambda engine, **kw: (_ for _ in ()).throw(
                            m.compose.WorkerNotFoundError(engine, "本机没装 worker 运行时")))
    monkeypatch.setattr(m.compose, "query_capabilities", lambda engine, **kw: (_ for _ in ()).throw(
        AssertionError("云端后端不该向本机 worker 问能力自述")))
    monkeypatch.setattr(m.compose, "engine_min_grace", lambda engine, **kw: (_ for _ in ()).throw(
        AssertionError("云端后端不该向本机 worker 问停止宽限下限")))
    rc = m.main(["submit", str(_write_feature(tmp_path)), "--backend", "cloud",
                 "--region", "us-east-1"])
    assert rc == 0


def test_cloud_submit_omits_steps_dir_and_warns_when_given(tmp_path, monkeypatch, capsys):
    """云端后端：definition **不写** steps_dir（本机路径对云端 worker 无意义——steps 构建在定制镜像里，
    ADR 0037 决策 4 / 0038）；用户显式给了 `--steps-dir` 则**警告不拦**（照常提交，只是这个 flag 无效）。"""
    record: list = []
    _patch_cloud_handles(monkeypatch, record)
    steps = tmp_path / "steps"
    steps.mkdir()
    box = _spy_run_meta(monkeypatch)
    rc = m.main(["submit", str(_write_feature(tmp_path)), "--backend", "cloud", "--steps-dir", str(steps),
                 "--region", "us-east-1"])
    assert rc == 0                     # 警告不拦
    assert box["steps_dir"] is None    # definition 不带该字段（serialize 侧 omit-when-None）
    assert "--steps-dir 不生效" in capsys.readouterr().err


def test_cloud_submit_ignores_default_steps_dir_silently(tmp_path, monkeypatch, capsys):
    """默认 `./steps` 恰好存在时云端后端也不写、且**不警告**——用户没主动要什么，警告是噪声
    （警告只针对显式给了 --steps-dir 的「你以为生效了」误解）。"""
    record: list = []
    _patch_cloud_handles(monkeypatch, record)
    monkeypatch.delenv("GHERKAI_STEPS_DIR", raising=False)
    (tmp_path / "steps").mkdir()
    monkeypatch.chdir(tmp_path)
    box = _spy_run_meta(monkeypatch)
    rc = m.main(["submit", str(_write_feature(tmp_path)), "--backend", "cloud",
                 "--region", "us-east-1"])
    assert rc == 0 and box["steps_dir"] is None
    assert "--steps-dir" not in capsys.readouterr().err


# 项目配置文件里 steps-dir 的几种取值。名字: (TOML 里的写法, 相对配置文件目录的路径名, 在那里摆什么)：存在的目录、不存在的目录、带空字符
# 的串、指向自身的符号链接。查云端的 doctor 不解析这一项（test_doctor_sides.py 里同样几种取值的那几格），云端 submit 照常解析
_CONFIG_STEPS = {
    "existing-dir": ('"gk-steps-dir"', "gk-steps-dir", "dir"),
    "missing": ('"gk-steps-missing"', "gk-steps-missing", None),
    "nul": ('"gk-steps-a\\u0000b"', "gk-steps-a\x00b", None),
    "self-symlink": ('"gk-steps-loop"', "gk-steps-loop", "loop"),
}
_NO_DEFAULT_POINTER = ("后端没有 worker 默认 variant 指针（SSM /stage-backend/worker-default）——这个部署还没走过 worker 镜像交付的初始化。"
                       "请部署方运行一次 `gherkai deploy --provider aws --prefix stage- --region us-east-1 …`（会把基础镜像同步成 `base` 并把"
                       "默认指针初始化为它），或提交时用 `--worker-variant <名>` 显式指定。\n")
_STEPS_IGNORED = ("注：--backend cloud 下 --steps-dir 不生效（配置文件里的 steps-dir 同样）——云端 worker 的确定性 step 构建在定制镜像里"
                  "（构建镜像时 COPY steps/），本机目录进不了容器\n")
_NOT_A_DIR = "不是目录：其中的确定性 step 一条都加载不了。静默跳过等于把这些 step 悄悄换成 AI 判定（可能假绿），故拒绝运行\n"


@pytest.mark.parametrize("value", ["not-given", *_CONFIG_STEPS])
def test_cloud_submit_still_resolves_the_steps_dir_from_the_config_file(tmp_path, monkeypatch, value):
    """云端 submit（命令行给 `--backend cloud`，不给 `--worker-variant`）照常解析项目配置文件里的 steps-dir：不解析它的只有查云端的
    doctor。存在的目录：提示一句不生效、照常往下；不存在的目录与指向自身的符号链接：不是目录，在读 AWS 之前以退出码 2 结束；带空字符的
    串：配置文件不可用，在分派之前以退出码 2 结束；配置文件不写这一项是对照。照常往下的两格停在后端没有默认指针那一句：数据版本与资源
    preflight 换成放行的替身，默认指针经 moto 读、没有摆。整份比退出码、两条流与发出的 AWS 请求序列。"""
    from moto import mock_aws

    from _exits import AwsRequest, Exit, aws_requests, cli_exit

    monkeypatch.chdir(tmp_path)
    for name in ("AWS_PROFILE", "GHERKAI_STEPS_DIR"):
        monkeypatch.delenv(name, raising=False)
    stub_backend_data_versions(monkeypatch)
    monkeypatch.setattr(m.compose, "preflight_cloud_resources", lambda **kw: None)
    feature = _write_feature(tmp_path)
    config_file = (tmp_path / "gherkai.toml").resolve()
    if value == "not-given":
        config_file.write_text("[common]\n", encoding="utf-8")
    else:
        toml, name, place = _CONFIG_STEPS[value]
        config_file.write_text(f"[common]\nsteps-dir = {toml}\n", encoding="utf-8")
        if place == "dir":
            (tmp_path / name).mkdir()
        elif place == "loop":
            (tmp_path / name).symlink_to(name)
    with mock_aws():
        requests = aws_requests(monkeypatch)
        got = cli_exit(["submit", str(feature), "--backend", "cloud", "--region", "us-east-1", "--prefix", "stage-"])
        seen = list(requests)
    plan = "plan: 1 job(s)  (default_engine=novaact)\n"
    read_pointer = [AwsRequest("ssm", "GetParameter", {"Name": "/stage-backend/worker-default"})]
    expected = {
        "not-given": (Exit(2, "", plan + _NO_DEFAULT_POINTER), read_pointer),
        "existing-dir": (Exit(2, "", plan + _STEPS_IGNORED + _NO_DEFAULT_POINTER), read_pointer),
        "missing": (Exit(2, "", f"{plan}配置文件 {config_file} 的 steps-dir='{config_file.parent}/gk-steps-missing' {_NOT_A_DIR}"), []),
        "nul": (Exit(2, "", f"配置文件 {config_file} 里的路径 'gk-steps-a\\x00b' 不是可用的路径，请改成一个有效的路径\n"), []),
        "self-symlink": (Exit(2, "", f"{plan}配置文件 {config_file} 的 steps-dir='{config_file.parent}/gk-steps-loop' {_NOT_A_DIR}"), []),
    }[value]
    assert (got, seen) == expected


@pytest.mark.parametrize("value", ["not-given", "nul"])
def test_run_with_the_cloud_backend_from_the_config_file_still_resolves_its_steps_dir(tmp_path, monkeypatch, value):
    """run 的云端后端由配置文件给出（命令行给出时在读配置文件之前就结束）：配置文件里带空字符的 steps-dir 同样在合成配置时解析、配置
    文件不可用，以那一句、退出码 2 结束；不写这一项时是 run 不支持云端后端的那一句。整份比退出码与两条流。"""
    from _exits import Exit, cli_exit

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GHERKAI_STEPS_DIR", raising=False)
    feature = _write_feature(tmp_path)
    config_file = (tmp_path / "gherkai.toml").resolve()
    steps = '' if value == "not-given" else 'steps-dir = "gk-steps-a\\u0000b"\n'
    config_file.write_text(f'[common]\nbackend = "cloud"\n{steps}', encoding="utf-8")
    expected = {
        "not-given": (f"gherkai run 只在本机执行，不支持云端后端（配置文件 {config_file} 的 [common] backend 给出的是 cloud）：要在云端后端"
                      "执行，请用 gherkai submit --backend cloud 提交（按要提交到的后端给出 --prefix、--region 与 --profile），再用提交成功时"
                      "给出的 status 命令查看进度；要在本机执行，给 --backend local（命令行选项优先于配置文件）。\n"),
        "nul": f"配置文件 {config_file} 里的路径 'gk-steps-a\\x00b' 不是可用的路径，请改成一个有效的路径\n",
    }[value]
    assert cli_exit(["run", str(feature)]) == Exit(2, "", expected)


# ---- 云端命令开头的数据版本比对（ADR 0037 决策 7「各入口比什么」「说明的要点」表）----
# 判读、比较与逐字的说明在 runtime 的 test_backend_data_versions 里验；这里验前端的接线：五个云端入口开头比接口版本，比不上时以退出码 2
# 结束、标准错误给那一句、标准输出为空，且不读其余云端资源；云端 submit 用同一次读数接着比另两项，都在资源 preflight 之前。

_LOCAL = _dv.local_data_versions()
_REAL_READ = _dv.read_backend_data_versions
_REAL_READ_RELEASE = _dv.read_backend_release

_ENTRY_ARGV = {
    "submit": lambda tmp_path: ["submit", str(_write_feature(tmp_path)), "--backend", "cloud", "--region", "us-east-1"],
    "status": lambda tmp_path: ["status", "r1", "--backend", "cloud", "--region", "us-east-1", "--json"],
    "status --wait": lambda tmp_path: ["status", "r1", "--backend", "cloud", "--region", "us-east-1", "--wait", "--json"],
    "explain": lambda tmp_path: ["explain", "r1", "--backend", "cloud", "--region", "us-east-1", "--json"],
    "list-runs": lambda tmp_path: ["list-runs", "--backend", "cloud", "--region", "us-east-1", "--json"],
    "settle-runs": lambda tmp_path: ["settle-runs", "--backend", "cloud", "--region", "us-east-1", "--json"],
    "settle-runs run_id": lambda tmp_path: ["settle-runs", "r1", "--backend", "cloud", "--region", "us-east-1", "--json"],
}


def _interface_differs_line(local: str = "gherkai 1.6.0 ", backend_release: str = "1.5.0") -> str:
    """接口版本不同的那一句；`local` 是「本机 」与「与这个云端后端」之间的原文（版本号与后接的汉字之间有空格，「未知」与后接的汉字之间没有）。"""
    return (f"本机 {local}与这个云端后端（前缀 gherkai-，区域 us-east-1）的云端后端接口版本不同："
            f"本机 {_LOCAL[_names.BACKEND_INTERFACE_FIELD]}，后端记下的是 {_LOCAL[_names.BACKEND_INTERFACE_FIELD] + 1}"
            f"（后端记下的发行版本：{backend_release}）。没有读写这个后端的任何 run 记录。{DATA_VERSIONS_MUST_MATCH}")


def _gate_lines(err: str) -> list[str]:
    """标准错误里比对之后的各行：submit 在比对之前先打一行 plan 的计数，去掉它。"""
    return [line for line in err.splitlines() if not line.startswith("plan: ")]


def _forbid_other_cloud_reads(monkeypatch) -> None:
    """开头的比对之后的每一种云端读与句柄一调即失败（比不上时一项都不该读）。"""
    def forbidden(*a, **k):
        raise AssertionError("数据版本比不上时不该读其余云端资源")

    for name in ("_make_ddb_table", "_make_ddb_client", "_make_s3_client", "_make_lambda_client", "_make_ecs_client",
                 "preflight_cloud_resources", "build_cloud_stores", "build_cloud_run_list_store", "resolve_worker_variant"):
        monkeypatch.setattr(m.compose, name, forbidden)


@pytest.mark.parametrize("command", list(_ENTRY_ARGV))
def test_each_cloud_entry_ends_with_exit_2_when_the_interface_version_differs(command, tmp_path, monkeypatch, capsys):
    reads: list = []
    stub_backend_data_versions(monkeypatch, values=with_interface(_LOCAL[_names.BACKEND_INTERFACE_FIELD] + 1), reads=reads)
    _forbid_other_cloud_reads(monkeypatch)
    monkeypatch.setattr(m, "_installed_version", lambda: "1.6.0")
    rc = m.main(_ENTRY_ARGV[command](tmp_path))
    cap = capsys.readouterr()
    assert (rc, cap.out) == (2, "")
    assert _gate_lines(cap.err) == [_interface_differs_line()]
    # 读一次数据版本参数，比不上之后另读一次版本戳，都用解析之后的前缀、区域与 profile（这里没有给 profile）
    assert reads == [("data-versions", "gherkai-", "us-east-1", None), ("version", "gherkai-", "us-east-1", None)]


@pytest.mark.parametrize("command", ["submit", "status", "list-runs"])
def test_nothing_recorded_and_unreadable_contents_end_the_same_way(command, tmp_path, monkeypatch, capsys):
    """这个前缀与区域下没有数据版本参数，或参数的内容读不懂：同样以退出码 2 结束、不读其余云端资源，各给自己那一句。"""
    _forbid_other_cloud_reads(monkeypatch)
    monkeypatch.setattr(m, "_installed_version", lambda: "1.5.0")
    stub_backend_data_versions(monkeypatch, found=False,
                               release=_dv.BackendRelease(_dv.ReleaseRecord.NOT_RECORDED))
    assert m.main(_ENTRY_ARGV[command](tmp_path)) == 2
    assert _gate_lines(capsys.readouterr().err) == [
        "在区域 us-east-1 的 /gherkai-backend/data-versions 读不到这个后端记下的数据版本（这个前缀与区域下也没有记下发行版本）。"
        f"本机 gherkai 1.5.0 的云端后端接口版本是 {_LOCAL[_names.BACKEND_INTERFACE_FIELD]}。{DATA_VERSIONS_MUST_MATCH}"]
    stub_backend_data_versions(monkeypatch, excerpt="v1")
    assert m.main(_ENTRY_ARGV[command](tmp_path)) == 2
    assert _gate_lines(capsys.readouterr().err) == [
        f"/gherkai-backend/data-versions 的内容读不懂：v1（后端记下的发行版本：1.5.0；本机 gherkai 1.5.0）。{DATA_VERSIONS_MUST_MATCH}"]


def test_the_comparison_runs_when_the_local_release_cannot_be_told(tmp_path, monkeypatch, capsys):
    """从源码执行、取不到本机的发行版本时照常比较，不跳过；说明里本机一侧写「未知」，后端记下的是取不到时的字面量也写「未知」。"""
    _forbid_other_cloud_reads(monkeypatch)
    monkeypatch.setattr(m, "_installed_version", lambda: None)
    stub_backend_data_versions(monkeypatch, values=with_interface(_LOCAL[_names.BACKEND_INTERFACE_FIELD] + 1),
                               release=_dv.BackendRelease(_dv.ReleaseRecord.RECORDED, value=_names.UNKNOWN_RELEASE_VERSION))
    assert m.main(_ENTRY_ARGV["status"](tmp_path)) == 2
    assert _gate_lines(capsys.readouterr().err) == [_interface_differs_line(local="gherkai 未知", backend_release="未知")]


def test_matching_data_versions_pass_silently_without_reading_the_version_stamp(tmp_path, monkeypatch, capsys):
    """三个值都相同：照常往下（资源 preflight 执行一次），不打任何提示，也不读版本戳。开头的版本比对只看数据版本，与 run 带不带
    设备目标、给没给 --expose-local 无关（带隧道的一种见 test_tunnel_cli，带设备目标的一种见 test_project_config）。读用的是解析之后的
    前缀与区域。"""
    record: list = []
    _, made, preflight_calls = _patch_cloud_handles(monkeypatch, record)
    rc = m.main(["submit", str(_write_feature(tmp_path)), "--backend", "cloud", "--prefix", "stage-", "--region", "us-east-1"])
    assert rc == 0 and len(preflight_calls) == 1
    assert made["data_versions"] == [("data-versions", "stage-", "us-east-1", None)]
    assert "数据版本" not in capsys.readouterr().err


def test_both_reads_use_the_profile_the_command_resolved(tmp_path, monkeypatch, capsys):
    """开头读数据版本参数与比不上之后另读版本戳，都用这条命令解析出的 profile：与之后读别的云端资源是同一个凭证来源。"""
    reads: list = []
    stub_backend_data_versions(monkeypatch, values=with_interface(_LOCAL[_names.BACKEND_INTERFACE_FIELD] + 1), reads=reads)
    _forbid_other_cloud_reads(monkeypatch)
    assert m.main([*_ENTRY_ARGV["status"](tmp_path), "--profile", "team dev"]) == 2
    assert reads == [("data-versions", "gherkai-", "us-east-1", "team dev"), ("version", "gherkai-", "us-east-1", "team dev")]


class _PastTheOpeningComparison(Exception):
    """开头的比对之后第一次装配云端存储：用例借它确认命令走过了开头的比对。"""


@pytest.mark.parametrize("command", [c for c in _ENTRY_ARGV if c != "submit"])
def test_viewing_and_settling_entries_compare_only_the_interface_version(command, tmp_path, monkeypatch, capsys):
    """查看与处置的入口开头只比云端后端接口版本（ADR 0037 决策 7「各入口比什么」表首行）：后端记下的记录格式版本与协议版本都与本机
    不同、接口版本相同时照常往下，不读版本戳。这些入口按各 run 记下的记录格式版本判断，不看后端现在的值（同表「查看」一行）。"""
    reads: list = []
    stub_backend_data_versions(monkeypatch, reads=reads, values={
        **_LOCAL, _names.RUN_RECORD_FORMAT_FIELD: _LOCAL[_names.RUN_RECORD_FORMAT_FIELD] + 1,
        _names.WORKER_PROTOCOL_FIELD: _LOCAL[_names.WORKER_PROTOCOL_FIELD] + 1})

    def past(*a, **k):
        raise _PastTheOpeningComparison

    for name in ("_make_ddb_table", "build_cloud_stores", "build_cloud_run_list_store"):
        monkeypatch.setattr(m.compose, name, past)
    with pytest.raises(_PastTheOpeningComparison):
        m.main(_ENTRY_ARGV[command](tmp_path))
    assert reads == [("data-versions", "gherkai-", "us-east-1", None)]
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(("field", "subject"), [
    (_names.RUN_RECORD_FORMAT_FIELD, "写出的 run 记录格式版本"),
    (_names.WORKER_PROTOCOL_FIELD, "的 worker 协议版本"),
], ids=["record-format", "cli-protocol"])
def test_submit_compares_the_other_two_numbers_before_resource_preflight(field, subject, tmp_path, monkeypatch, capsys):
    record: list = []
    _, made, preflight_calls = _patch_cloud_handles(monkeypatch, record)
    reads: list = []
    stub_backend_data_versions(monkeypatch, values={**_LOCAL, field: _LOCAL[field] + 3}, reads=reads)
    monkeypatch.setattr(m, "_installed_version", lambda: "1.6.0")
    assert m.main(_ENTRY_ARGV["submit"](tmp_path)) == 2
    assert _gate_lines(capsys.readouterr().err) == [
        f"本机 gherkai 1.6.0 {subject}是 {_LOCAL[field]}，这个后端记下的是 {_LOCAL[field] + 3}（后端记下的发行版本：1.5.0）。"
        f"没有写下任何记录。{DATA_VERSIONS_MUST_MATCH}"]
    assert preflight_calls == [] and made["variant"] == [] and not [r for r in record if r[0] in ("ddb", "s3")]
    # 同一次读数，不再读参数
    assert reads == [("data-versions", "gherkai-", "us-east-1", None), ("version", "gherkai-", "us-east-1", None)]


def test_submit_reports_only_the_first_mismatch_in_the_order_of_the_table(tmp_path, monkeypatch, capsys):
    # 记录格式版本与协议版本都不同：只给记录格式那一句；接口版本也不同时只给接口版本那一句
    _patch_cloud_handles(monkeypatch, [])
    both = {**_LOCAL, _names.RUN_RECORD_FORMAT_FIELD: 9, _names.WORKER_PROTOCOL_FIELD: 9}
    stub_backend_data_versions(monkeypatch, values=both)
    assert m.main(_ENTRY_ARGV["submit"](tmp_path)) == 2
    [line] = _gate_lines(capsys.readouterr().err)
    assert "run 记录格式版本" in line and "worker 协议版本" not in line
    stub_backend_data_versions(monkeypatch, values={**both, _names.BACKEND_INTERFACE_FIELD: 9})
    assert m.main(_ENTRY_ARGV["submit"](tmp_path)) == 2
    [line] = _gate_lines(capsys.readouterr().err)
    assert "云端后端接口版本不同" in line and "记录格式" not in line


class _Ssm:
    """经 `compose._make_ssm_client` 交给生产读函数的 ssm 替身：`params` 按路径给值，`error` 给出时每次都抛它。"""

    def __init__(self, params=None, error=None):
        self.params, self.error, self.reads = dict(params or {}), error, []

    def get_parameter(self, Name):
        from botocore.exceptions import ClientError

        self.reads.append(Name)
        if self.error is not None:
            raise self.error
        if Name not in self.params:
            raise ClientError({"Error": {"Code": "ParameterNotFound", "Message": ""}}, "GetParameter")
        return {"Parameter": {"Name": Name, "Value": self.params[Name]}}


def _real_readers_on(monkeypatch, ssm: _Ssm) -> list:
    """两个读函数换回生产代码，经 `compose._make_ssm_client` 拿到 `ssm`；返回记下每次建 client 时收到的（区域, profile）的列表。"""
    built: list = []

    def make_client(*, region, profile):
        built.append((region, profile))
        return ssm

    monkeypatch.setattr(_dv, "read_backend_data_versions", _REAL_READ)
    monkeypatch.setattr(_dv, "read_backend_release", _REAL_READ_RELEASE)
    monkeypatch.setattr(m.compose, "_make_ssm_client", make_client)
    return built


def test_submit_end_to_end_through_the_production_readers(tmp_path, monkeypatch, capsys):
    """只换 ssm client，读参数、判读、比较、另读版本戳与说明全经生产代码：接口版本不同即以退出码 2 结束；参数改成相同的三个值即放行、
    不读版本戳。两次读都用命令给出的区域与 profile 建 client。"""
    import json as _json

    _, _, preflight_calls = _patch_cloud_handles(monkeypatch, [])
    differs = _json.dumps(with_interface(_LOCAL[_names.BACKEND_INTERFACE_FIELD] + 1))
    ssm = _Ssm({"/gherkai-backend/data-versions": differs, "/gherkai-backend/version": "1.5.0"})
    built = _real_readers_on(monkeypatch, ssm)
    monkeypatch.setattr(m, "_installed_version", lambda: "1.6.0")
    argv = [*_ENTRY_ARGV["submit"](tmp_path), "--profile", "team dev"]
    assert m.main(argv) == 2 and preflight_calls == []
    assert _gate_lines(capsys.readouterr().err) == [_interface_differs_line()]
    assert ssm.reads == ["/gherkai-backend/data-versions", "/gherkai-backend/version"]
    assert built == [("us-east-1", "team dev")] * 2
    ssm.params["/gherkai-backend/data-versions"] = _json.dumps(_LOCAL)
    ssm.reads.clear()
    assert m.main(argv) == 0 and len(preflight_calls) == 1
    assert ssm.reads == ["/gherkai-backend/data-versions"]


def test_data_versions_read_failure_exits_2_naming_the_parameter_and_region(tmp_path, monkeypatch, capsys):
    """读参数本身失败（凭证、权限、网络）：以退出码 2 结束、不探资源，说明点名参数与区域；它不是比不上，不带固定话、不读版本戳。"""
    from botocore.exceptions import ClientError

    _, _, preflight_calls = _patch_cloud_handles(monkeypatch, [])
    ssm = _Ssm(error=ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "GetParameter"))
    _real_readers_on(monkeypatch, ssm)
    assert m.main(_ENTRY_ARGV["submit"](tmp_path)) == 2 and preflight_calls == []
    [line] = _gate_lines(capsys.readouterr().err)
    assert line.startswith("在区域 us-east-1 读取 /gherkai-backend/data-versions（这个后端记下的数据版本）失败：")
    assert "AccessDeniedException" in line and DATA_VERSIONS_MUST_MATCH not in line
    assert ssm.reads == ["/gherkai-backend/data-versions"]


def test_missing_boto3_exits_2(tmp_path, monkeypatch, capsys):
    def no_boto3(*, region, profile):
        raise ImportError("No module named 'boto3'")

    _patch_cloud_handles(monkeypatch, [])
    monkeypatch.setattr(_dv, "read_backend_data_versions", _REAL_READ)
    monkeypatch.setattr(m.compose, "_make_ssm_client", no_boto3)
    assert m.main(_ENTRY_ARGV["status"](tmp_path)) == 2
    assert _gate_lines(capsys.readouterr().err) == ["--backend cloud 需要 boto3：No module named 'boto3'"]


# ---- worker 镜像 variant 闸接线 ----
# 解析本体（读 SSM 映射 / revision ACTIVE / ECR digest 存在）在 runtime 的 compose 测试里验；这里只验前端：
# 次序（数据版本 → 资源 preflight → variant）、退出码 2、解析结果进 definition、打印（ADR 0038「运行时与 preflight」的
# 「选择进 definition」条与 preflight 条）。

def _two_engine_feature(tmp_path: Path) -> Path:
    """两个 scope 各走一个引擎 → 本 run「真用到」两个引擎（验 engines 参数按 job 取、不探全注册表）。"""
    feat = tmp_path / "two.feature"
    feat.write_text(
        "Feature: F\n"
        "  @scope:a @engine:novaact\n  Scenario: s1\n    When \"做 A\"\n"
        "  @scope:b @engine:midscene\n  Scenario: s2\n    When \"做 B\"\n",
        encoding="utf-8")
    return feat


def test_submit_cloud_resolves_default_variant_into_definition(tmp_path, monkeypatch, capsys):
    """不给 --worker-variant：解析到部署级默认指针，人读的 variant 名与引擎 → revision ARN 一起落 definition
    （云端推进器只用 definition 里的显式 revision 起 task，ADR 0038）。"""
    record: list = []
    _, made, _ = _patch_cloud_handles(monkeypatch, record)
    rc = m.main(["submit", str(_write_feature(tmp_path)), "--backend", "cloud",
                 "--region", "us-east-1"])
    assert rc == 0
    assert made["variant"][0]["variant"] is None   # 没给 flag：交给解析取默认指针
    meta = _definition(made["ddb_tables"][0])
    assert meta["worker_variant"] == "base"
    assert meta["worker_task_defs"] == {"novaact": _stub_revision("novaact")}


def test_submit_cloud_resolves_variant_into_definition(tmp_path, monkeypatch, capsys):
    """submit cloud 只写 definition（不起 task）——variant 必须写进去，否则云端推进器无从起 task。"""
    record: list = []
    _, made, _ = _patch_cloud_handles(monkeypatch, record)
    rc = m.main(["submit", str(_write_feature(tmp_path)), "--backend", "cloud",
                 "--region", "us-east-1", "--worker-variant", "login"])
    assert rc == 0
    assert made["variant"][0]["variant"] == "login"
    meta = _definition(made["ddb_tables"][0])
    assert meta["worker_variant"] == "login"
    assert meta["worker_task_defs"] == {"novaact": _stub_revision("novaact")}


def test_variant_gate_only_probes_engines_the_run_uses(tmp_path, monkeypatch, capsys):
    """engines 参数是 **本 run 真用到的引擎**（对齐既有 task-def 判据「不探全注册表」，ADR 0038）：
    单引擎 run 不问另一个引擎（单引擎团队不必为它凭空推镜像）；两引擎 run 两个都问、都进 definition。"""
    record: list = []
    _, made, _ = _patch_cloud_handles(monkeypatch, record)
    rc = m.main(["submit", str(_write_feature(tmp_path)), "--backend", "cloud",
                 "--region", "us-east-1"])
    assert rc == 0
    assert made["variant"][0]["engines"] == ["novaact"]

    record2: list = []
    _, made2, _ = _patch_cloud_handles(monkeypatch, record2)
    rc = m.main(["submit", str(_two_engine_feature(tmp_path)), "--backend", "cloud",
                 "--region", "us-east-1"])
    assert rc == 0
    assert made2["variant"][0]["engines"] == ["midscene", "novaact"]
    meta = _definition(made2["ddb_tables"][0])
    assert meta["worker_task_defs"] == {"novaact": _stub_revision("novaact"),
                                        "midscene": _stub_revision("midscene")}


def test_variant_gate_passes_no_release_version(tmp_path, monkeypatch, capsys):
    """variant 解析不取发行版本（variant 名与记录键都不带它，ADR 0038「概念模型」节）：交给解析的只有前缀、variant、
    用到的引擎与 region/profile，本机与后端的发行版本都不在其中；前缀与 region 传的是已解析值。"""
    record: list = []
    _, made, _ = _patch_cloud_handles(monkeypatch, record)
    monkeypatch.setattr(m, "_installed_version", lambda: "1.4.0")
    rc = m.main(["submit", str(_write_feature(tmp_path)), "--backend", "cloud", "--prefix", "stage-",
                 "--region", "us-east-1"])
    assert rc == 0
    [kw] = made["variant"]
    assert set(kw) == {"prefix", "variant", "engines", "region", "profile"}
    assert kw["prefix"] == "stage-" and kw["region"] == "us-east-1"


def test_variant_missing_exits_2_with_the_errors_message(tmp_path, monkeypatch, capsys):
    """显式给的 variant 在某引擎缺映射 → 以退出码 2 结束，那一句说明原样转述成一行、末尾不加数据版本不合的固定话（这不是数据版本
    不合）；**不回落默认**：默认指针所指的 variant 有有效登记也不改用它再解析（静默换一套确定性 step 集是 ADR 0038 明拒的）；
    挡在写提交记录之前。"""
    from gherkai_runtime.compose import WorkerVariantError

    said = ("没有读到变体 login 在 novaact 上的有效登记（/gherkai-backend/worker-variant/novaact/login）。"
            "请部署方用 gherkai deploy --provider aws push-worker --prefix gherkai- --region us-east-1 <镜像> --engine novaact "
            "--variant login 推送这个变体，或改用另一个已推送的变体提交。")
    record: list = []
    _patch_cloud_handles(monkeypatch, record)
    asked: list = []

    def resolve_only_the_default(**kwargs):
        """login 缺失；不给 variant（取默认指针）时解析得到 base。"""
        asked.append(kwargs["variant"])
        if kwargs["variant"] == "login":
            raise WorkerVariantError(said, engine="novaact", variant="login")
        return {e: m.compose.WorkerResolution(engine=e, variant="base", revision_arn=_stub_revision(e), digest=_STUB_DIGEST,
                                              worker_protocol_version=WORKER_PROTOCOL_VERSION,
                                              capabilities={"engine": e, "targets": [{"device": "desktop", "ui_kinds": ["web"]}]},
                                              pushed_at="2026-09-08T00:00:00+00:00")
                for e in kwargs["engines"]}

    monkeypatch.setattr(m.compose, "resolve_worker_variant", resolve_only_the_default)
    feat = _write_feature(tmp_path)
    rc = m.main(["submit", str(feat), "--backend", "cloud", "--worker-variant", "login", "--region", "us-east-1"])
    cap = capsys.readouterr()
    assert rc == 2, cap.err
    # 整份输出逐字比：plan 计数行之后只有原样转述的那一句，不接固定话、不另点名默认的 base 或给别的出路
    assert (cap.out, cap.err) == ("", f"{_plan_progress(feat, 'submit')}{said}\n")
    assert DATA_VERSIONS_MUST_MATCH not in cap.err
    assert asked == ["login"]
    assert not [r for r in record if r[0] == "ddb"], "拦下时不该碰 runs 表（挡在 create_run 前）"


def test_variant_resolution_read_failure_exits_2(tmp_path, monkeypatch, capsys):
    """解析时撞 AWS 错（凭证/权限/region）→ 以退出码 2 结束并点名读的是哪族参数，不冒 traceback。读失败不是变体缺失：不说没有读到
    有效登记，也不给推送变体的出路（重新推送镜像解决不了权限问题）。"""
    from botocore.exceptions import ClientError

    record: list = []
    denied = ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "GetParameter")
    _patch_cloud_handles(monkeypatch, record, variant_err=denied)
    feat = _write_feature(tmp_path)
    rc = m.main(["submit", str(feat), "--backend", "cloud", "--region", "us-east-1", "--prefix", "stage-"])
    assert rc == 2
    cap = capsys.readouterr()
    # 整份输出逐字比：plan 计数行之后恰好一行，是闸的读失败那一句（点名读的是哪族参数），不是变体缺失的说明；句末就是原错误，其后不接
    # 任何写法的出路（推送、重推、改用别的变体都不给），也没有另一行。只比关键词或开头与结尾，照不出插在中间、换了说法的出路
    assert (cap.out, cap.err) == ("", f"{_plan_progress(feat, 'submit')}--backend cloud 解析 worker 镜像 variant 失败（读 SSM "
                                      f"/stage-backend/worker-* 或探 ECS/ECR——凭证/region/权限？）：{denied}\n")


# ---- 次序：数据版本 → 资源 preflight → variant（ADR 0038）----

def test_data_versions_mismatch_prevents_both_resource_preflight_and_variant(tmp_path, monkeypatch, capsys):
    """接口版本不同时资源 preflight 与 variant 解析都一次不执行——数据版本比不上时重推镜像解决不了问题，先报「variant 没推」会让
    部署方白推一轮镜像（ADR 0038「运行时与 preflight」节）。"""
    record: list = []
    _, made, preflight_calls = _patch_cloud_handles(monkeypatch, record)
    stub_backend_data_versions(monkeypatch, values=with_interface(_LOCAL[_names.BACKEND_INTERFACE_FIELD] + 1))
    rc = m.main(["submit", str(_write_feature(tmp_path)), "--backend", "cloud",
                 "--region", "us-east-1"])
    assert rc == 2
    assert preflight_calls == [] and made["variant"] == []


def test_resource_preflight_failure_prevents_variant_resolution(tmp_path, monkeypatch, capsys):
    """资源 preflight 不过时不再解析 variant（ADR 0038 的位置：既有 preflight 之后）——
    表/cluster 都不在的环境里报「variant 没推」是把人往错方向引。"""
    record: list = []
    _, made, _ = _patch_cloud_handles(monkeypatch, record, preflight_err="资源缺失：ECS cluster …")
    rc = m.main(["submit", str(_write_feature(tmp_path)), "--backend", "cloud",
                 "--region", "us-east-1"])
    assert rc == 2
    assert made["variant"] == []


def test_status_does_not_resolve_variant(monkeypatch, capsys):
    """status 不解析 variant（ADR 0038）：它只读运行态、不起 task，definition 里的 revision 提交时已定死。"""
    record: list = []
    _, made, _ = _patch_cloud_handles(monkeypatch, record)

    class _DoneTable:
        def get_item(self, **kw):
            if kw["Key"]["item_type"] == "META":
                return _META_HEADER
            return {"Item": {"run_id": "r1", "item_type": "STATE", "status": "passed", "jobs": {}}}

    monkeypatch.setattr(m.compose, "_make_ddb_table", lambda table, *, region, profile: _DoneTable())
    rc = m.main(["status", "r1", "--backend", "cloud", "--region", "us-east-1"])
    assert rc == 0
    assert made["variant"] == []


# ---- 打印（可见性）----

def test_variant_resolution_prints_one_line_per_engine(tmp_path, monkeypatch, capsys):
    """通过则每引擎一行「variant · digest · revision」（ADR 0038「通过则打印各引擎解析到的 variant / digest」）：
    digest 缩到前 12 位（整串 71 字符会把 revision 挤出屏幕）。"""
    record: list = []
    _patch_cloud_handles(monkeypatch, record)
    rc = m.main(["submit", str(_two_engine_feature(tmp_path)), "--backend", "cloud",
                 "--region", "us-east-1", "--worker-variant", "login"])
    assert rc == 0
    err = capsys.readouterr().err
    for engine in ("novaact", "midscene"):
        assert f"{engine}: variant login · digest sha256:{'ab' * 6} · revision {_stub_revision(engine)}" in err


# ---- 入口校验 + 本机后端忽略（ADR 0038）----

def test_worker_variant_invalid_name_exits_2_before_any_cloud_call(tmp_path, monkeypatch, capsys):
    """名字不合 tag 的字符集与长度、或是保留名 `latest` → 入口就以退出码 2 结束（对齐 --max-concurrency 的入口校验惯例）：
    真零副作用——连读戳都没发生。校验点是 names.validate_variant（ADR 0038「概念模型」节的 variant 名校验）。"""
    record: list = []
    _, made, preflight_calls = _patch_cloud_handles(monkeypatch, record)
    planned: list = []   # 读 feature 并 plan 的入口每被调一次记一条：入口校验排在它之前，名字不合时它一次也不发生
    load_and_plan = m._load_and_plan
    monkeypatch.setattr(m, "_load_and_plan", lambda args: planned.append(args) or load_and_plan(args))
    for bad in ("有中文", "-leading-dash", "bad name", ".dotfirst", "latest", "v" * 129):
        # `=` 形式给值：`-` 开头的值用空格分隔会被 argparse 当成另一个 flag（与本校验无关的前端侧现实）
        rc = m.main(["submit", str(_write_feature(tmp_path)), "--backend", "cloud",
                     "--region", "us-east-1", f"--worker-variant={bad}"])
        assert rc == 2, bad
        assert planned == [], bad
        with pytest.raises(ValueError) as said:
            _names.validate_variant(bad)
        # 整份 stderr 就是这一句：冒号之后是校验给的那一句（保留名，或字符集、长度不合），此外没有别的输出
        assert capsys.readouterr().err == f"--worker-variant 无效：{said.value}\n", bad
    assert record == [] and preflight_calls == [] and made["variant"] == []


def test_worker_variant_valid_names_pass_entry_validation(tmp_path, monkeypatch, capsys):
    """合法名放行（字母数字下划线开头，其后可含 `.` `-`，至多 128 个字符）——校验不能宽到放过坏名、也不能严到误拦正常名。"""
    record: list = []
    _, made, _ = _patch_cloud_handles(monkeypatch, record)
    good_names = ("base", "login", "checkout-v2", "v1.2_x", "v" * 128)
    for good in good_names:
        rc = m.main(["submit", str(_write_feature(tmp_path)), "--backend", "cloud",
                     "--region", "us-east-1", "--worker-variant", good])
        assert rc == 0, good
    assert [c["variant"] for c in made["variant"]] == list(good_names)


def test_worker_variant_entry_validation_does_not_depend_on_the_local_release_version(tmp_path, monkeypatch, capsys):
    """取不到本机发行版本（未装成包、从源码直接执行）时，合法的 variant 名照常通过入口校验、交给解析（ADR 0038「概念模型」
    节：variant 名不带发行版本）。这时显示的版本是「未知」，拼不进镜像 tag：校验若经发行版本试拼就会把合法名拒掉。"""
    from importlib import metadata

    def _not_installed(name):
        raise metadata.PackageNotFoundError(name)

    record: list = []
    _, made, _ = _patch_cloud_handles(monkeypatch, record)
    monkeypatch.setattr(metadata, "version", _not_installed)
    assert m._installed_version() is None
    rc = m.main(["submit", str(_write_feature(tmp_path)), "--backend", "cloud",
                 "--region", "us-east-1", "--worker-variant", "login"])
    assert rc == 0, capsys.readouterr().err
    assert "--worker-variant 无效" not in capsys.readouterr().err
    assert [c["variant"] for c in made["variant"]] == ["login"]


@pytest.mark.parametrize("variant", ["login", "bad/x"])
def test_local_submit_ignores_worker_variant_with_one_note(tmp_path, monkeypatch, capsys, inline_children, variant):
    """本机后端的 submit 忽略该 flag、只打一行提示（不拦、不校验——local 的确定性 step 直接从 steps 目录读、不经镜像）：
    不合法的名字同样只提示不生效、照常提交。run 不收这个 flag，见 test_run_and_submit_do_not_accept_cloud_execution_flags。
    后台推进进程在线程里执行，推进换成记录调用的函数。"""
    from gherkai_runtime import detached

    record: list = []
    _, made, _ = _patch_cloud_handles(monkeypatch, record)
    advanced: list = []
    monkeypatch.setattr(detached, "advance_local_run", lambda advancer, meta, **kw: advanced.append(meta))
    rc = m.main(["submit", str(_write_feature(tmp_path)), "--report-dir", str(tmp_path / "r"),
                 "--worker-variant", variant])
    inline_children.settle()
    err = capsys.readouterr().err
    assert rc == 0, err
    assert "--worker-variant 不生效" in err and "--worker-variant 无效" not in err
    assert made["variant"] == []      # local 从不解析
    assert record == []               # 也没碰任何云端读
    assert len(advanced) == 1 and advanced[0].worker_variant is None


def test_local_definition_omits_worker_variant_fields(tmp_path, monkeypatch, capsys):
    """local run 的 definition 里这两个字段为 null（键集固定；本机后端不写值，见 ADR 0038「选择进 definition」条）。"""
    record: list = []
    _patch_cloud_handles(monkeypatch, record)
    monkeypatch.setattr(m, "schedule", _fake_schedule_factory())
    report_dir = tmp_path / "r"
    rc = m.main(["run", str(_write_feature(tmp_path)), "--report-dir", str(report_dir), "--quiet", "--json"])
    assert rc == 0
    meta_files = list(report_dir.glob("*/run_meta.json"))
    assert len(meta_files) == 1
    doc = json.loads(meta_files[0].read_text(encoding="utf-8"))
    assert doc["worker_variant"] is None and doc["worker_task_defs"] is None


# 默认指针读到不能用作 variant 名的值：带前导空格的 base 与保留名 latest，各自那一句的形态说明
_POINTER_FORMS = {
    " base": ("variant 名不合法：' base'。variant 名就是 ECR 里的镜像 tag：以字母、数字或下划线开头，其后只含字母、数字、下划线、`.` 与 "
              "`-`，总长不超过 128 个字符。"),
    "latest": "`latest` 是保留名，不能用作 variant 名，请换一个名字。",
}


@pytest.mark.parametrize("value", list(_POINTER_FORMS))
def test_cloud_submit_says_who_writes_a_default_pointer_that_is_not_a_variant_name(tmp_path, monkeypatch, value):
    """云端 submit 不给 `--worker-variant`，后端的默认指针读到带前导空格的 base 或保留名 latest：从命令行入口执行，以退出码 2 结束，说明
    点名参数、写明读到的值与应有的形态与由谁写入，再给提交时显式指定与请部署方重设两条出路。默认指针经 moto 读，数据版本与资源 preflight
    换成放行的替身；读默认指针之后不读对应关系记录、不建 ECS 与 ECR 的请求：整份请求序列只有读默认指针那一次。"""
    import boto3
    from moto import mock_aws

    from _exits import AwsRequest, Exit, aws_requests, cli_exit

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    stub_backend_data_versions(monkeypatch)
    monkeypatch.setattr(m.compose, "preflight_cloud_resources", lambda **kw: None)
    feature = _write_feature(tmp_path)
    with mock_aws():
        boto3.client("ssm", region_name="us-east-1").put_parameter(Name="/stage-backend/worker-default", Value=value, Type="String")
        requests = aws_requests(monkeypatch)
        got = cli_exit(["submit", str(feature), "--backend", "cloud", "--region", "us-east-1", "--prefix", "stage-"])
        seen = list(requests)
    assert (got, seen) == (Exit(2, "", (
        "plan: 1 job(s)  (default_engine=novaact)\n"
        f"后端的默认 worker variant 指针（SSM /stage-backend/worker-default）读到的值不能用作 variant 名。{_POINTER_FORMS[value]}"
        "这个参数由 `gherkai deploy` 初始化、由 `push-worker --set-default` 写入，通常是被手工改过。提交时用 --worker-variant 显式指定，"
        "或请部署方重设默认指针。\n")), [AwsRequest("ssm", "GetParameter", {"Name": "/stage-backend/worker-default"})])


@pytest.mark.parametrize("value", ["login\n", " login ", "   "])
def test_default_pointer_with_surrounding_whitespace_is_not_resolved_as_the_name_inside(tmp_path, monkeypatch, capsys,
                                                                                         value):
    """默认指针读到的原值整串核：带首尾空白或只含空白的指针以退出码 2 结束、点名参数路径，不解析成里面的名字。解析经生产代码，
    只把 SSM 换成按路径给值的替身；校验在读任何对应关系记录与建 ECS、ECR client 之前。"""
    from botocore.exceptions import ClientError

    real_resolve = m.compose.resolve_worker_variant
    record: list = []
    _patch_cloud_handles(monkeypatch, record)
    monkeypatch.setattr(m.compose, "resolve_worker_variant", real_resolve)
    default_path = _names.ssm_path("stage-", _names.WORKER_DEFAULT_KEY)
    reads: list[str] = []

    class _Ssm:
        def get_parameter(self, Name):
            reads.append(Name)
            if Name == default_path:
                return {"Parameter": {"Name": Name, "Value": value}}
            raise ClientError({"Error": {"Code": "ParameterNotFound", "Message": Name}}, "GetParameter")

    def no_client(*, region, profile):
        raise AssertionError("默认指针不合法时不该建 ECS 或 ECR client")

    monkeypatch.setattr(m.compose, "_make_ssm_client", lambda *, region, profile: _Ssm())
    monkeypatch.setattr(m.compose, "_make_ecs_client", no_client)
    monkeypatch.setattr(m.compose, "_make_ecr_client", no_client)
    rc = m.main(["submit", str(_write_feature(tmp_path)), "--backend", "cloud",
                 "--region", "us-east-1", "--prefix", "stage-"])
    assert rc == 2
    err = capsys.readouterr().err
    assert default_path in err and "variant 名不合法" in err
    assert reads == [default_path]


def test_status_cloud_terminal_prints_s3_and_ddb_locations(monkeypatch, capsys):
    """cloud status 到终态打出与本机 run 结束时同一形态的位置行（s3:// 报告与判定明细、ddb:// 元信息），
    落点按 --prefix 推理出的桶/表与 --report-dir 前缀拼——用户不用自己拼 S3 路径。"""
    class _PassedTable:
        def get_item(self, **kw):
            if kw["Key"]["item_type"] == "META":
                return _META_HEADER
            return {"Item": {"run_id": "r1", "item_type": "STATE", "status": "passed", "jobs": {},
                             "ended_at": "2026-09-10T04:28:41+00:00"}}

    _patch_data_versions(monkeypatch)
    monkeypatch.setattr(m.compose, "_make_ddb_table", lambda table, *, region, profile: _PassedTable())
    rc = m.main(["status", "r1", "--backend", "cloud", "--region", "us-east-1"])
    assert rc == 0
    err = capsys.readouterr().err
    assert "报告: s3://gherkai-artifacts/reports/r1/index.html" in err
    assert "判定明细: s3://gherkai-artifacts/reports/r1/jobs/" in err
    assert "ddb://gherkai-runs/r1#META" in err


def test_status_cloud_json_includes_artifact_locations(monkeypatch, capsys):
    """status --json 附加 artifacts：RunState 部分形状不变，多一个键给报告/判定明细/元信息位置。"""
    class _PassedTable:
        def get_item(self, **kw):
            if kw["Key"]["item_type"] == "META":
                return _META_HEADER
            return {"Item": {"run_id": "r1", "item_type": "STATE", "status": "passed", "jobs": {}}}

    _patch_data_versions(monkeypatch)
    monkeypatch.setattr(m.compose, "_make_ddb_table", lambda table, *, region, profile: _PassedTable())
    assert m.main(["status", "r1", "--backend", "cloud", "--region", "us-east-1", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["run_id"] == "r1" and doc["status"] == "passed"
    assert doc["artifacts"]["report_index"] == "s3://gherkai-artifacts/reports/r1/index.html"
    assert doc["artifacts"]["jobs_dir"] == "s3://gherkai-artifacts/reports/r1/jobs/"
    assert doc["artifacts"]["run_meta"] == "ddb://gherkai-runs/r1#META"
    assert "deadline_at" not in doc  # 头里没有期限：省键（ADR 0041 决策三）


def test_status_cloud_json_carries_the_deadline_from_the_head(monkeypatch, capsys):
    """云端 `status --json` 顶层的 `deadline_at` 取自过记录格式版本的闸时读到的那份头（META 顶层的期限），不为它另读、不取 jobs 对象。"""
    gets: list[dict] = []

    class _Table:
        def get_item(self, **kw):
            gets.append(kw)
            if kw["Key"]["item_type"] == "META":
                return {"Item": {**_META_HEADER["Item"], "deadline_at": "2026-01-01T01:00:00+00:00"}}
            return {"Item": {"run_id": "r1", "item_type": "STATE", "status": "running", "jobs": {}}}

    _patch_data_versions(monkeypatch)
    monkeypatch.setattr(m.compose, "_make_ddb_table", lambda table, *, region, profile: _Table())
    monkeypatch.setattr(m.compose, "_make_s3_client", lambda **kw: pytest.fail("不带 --wait 的 status 不该起 S3 client"))
    assert m.main(["status", "r1", "--backend", "cloud", "--region", "us-east-1", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["deadline_at"] == "2026-01-01T01:00:00+00:00" and doc["status"] == "running"
    assert [kw["Key"]["item_type"] for kw in gets] == ["META", "STATE"]


# ---- 运行期限进 definition（ADR 0054 决策二）：云端后端的每 job 尾段固定 210 秒，不看停止宽限 ----
def _deadline_offset_s(meta: dict) -> float:
    from datetime import datetime
    return (datetime.fromisoformat(meta["deadline_at"]) - datetime.fromisoformat(meta["created_at"])).total_seconds()


def test_cloud_submit_writes_deadline_with_the_cloud_per_job_tail(tmp_path, monkeypatch, capsys):
    """云端 submit：期限是创建时刻加 900 秒、再加各 job 的预算与 210 秒之和，两个 job 各算一份；META 条目另把它摊成顶层属性。"""
    record: list = []
    _, made, _ = _patch_cloud_handles(monkeypatch, record)
    rc = m.main(["submit", str(_two_engine_feature(tmp_path)), "--backend", "cloud", "--default-job-timeout", "600",
                 "--region", "us-east-1"])
    assert rc == 0
    meta = _definition(made["ddb_tables"][0])
    assert _deadline_offset_s(meta) == 900 + 2 * (600 + 210)
    [item] = [it for it in made["ddb_tables"][0].puts if it.get("item_type") == "META"]
    assert item["deadline_at"] == meta["deadline_at"]

    record2: list = []
    _, made2, _ = _patch_cloud_handles(monkeypatch, record2)
    rc = m.main(["submit", str(_two_engine_feature(tmp_path)), "--backend", "cloud",
                 "--region", "us-east-1"])
    assert rc == 0
    assert _deadline_offset_s(_definition(made2["ddb_tables"][0])) == 900 + 2 * (300 + 210)  # 桌面缺省预算 300


# ---- 报告前缀与产物桶的保留前缀重叠（ADR 0033「资源清单」3.）：入参校验，先于任何云端读 ----

def _forbid_cloud_reads(monkeypatch) -> None:
    """入口检查之后的每一步云端读一调即失败：解析云端目标与身份（会读 profile 的配置）、数据版本的比对与读取（doctor 的数据版本一行
    读的是同一组函数）、各类句柄、boto3 会话本身。"""
    def forbidden(*a, **k):
        raise AssertionError("保留前缀检查不过时不该走到任何云端读")

    for name in ("resolve_cloud_target", "resolve_aws_identity",
                 "_make_ddb_table", "_make_s3_client", "_make_ssm_client", "preflight_cloud_resources", "probe_aws_identity"):
        monkeypatch.setattr(m.compose, name, forbidden)
    for name in ("read_backend_data_versions", "read_backend_release"):
        monkeypatch.setattr(_dv, name, forbidden)
    monkeypatch.setattr(m, "_cloud_data_versions_gate", forbidden)
    monkeypatch.setattr(m._InterruptState, "install", forbidden)   # status --wait 与 settle-runs：在装中断处理器之前就结束
    import boto3
    monkeypatch.setattr(boto3.session, "Session", forbidden)


_REPORT_PREFIX_ARGV = {
    "submit": lambda tmp_path: ["submit", str(_write_feature(tmp_path)), "--backend", "cloud"],
    "status": lambda tmp_path: ["status", "r1", "--backend", "cloud"],
    "status --wait": lambda tmp_path: ["status", "r1", "--backend", "cloud", "--wait"],
    "explain": lambda tmp_path: ["explain", "r1", "--backend", "cloud"],
    "settle-runs": lambda tmp_path: ["settle-runs", "--backend", "cloud"],
    "settle-runs run_id": lambda tmp_path: ["settle-runs", "r1", "--backend", "cloud"],
    "doctor": lambda tmp_path: ["doctor", "--backend", "cloud"],
    "doctor --prefix": lambda tmp_path: ["doctor", "--prefix", "p-"],
}


@pytest.mark.parametrize("command", list(_REPORT_PREFIX_ARGV))
@pytest.mark.parametrize("report_dir, reserved", [("definitions", "definitions"), ("definitions/", "definitions"),
                                                  ("definitions/x", "definitions"), ("apps", "apps"), ("apps/y", "apps")])
def test_cloud_report_prefix_in_a_reserved_prefix_exits_2_before_any_cloud_read(tmp_path, monkeypatch, capsys, command,
                                                                                 report_dir, reserved):
    """用到报告前缀的云端命令都在入口以退出码 2 结束，说明陈述这个报告前缀与它落进的那个前缀；不读 AWS（含云端后端接口版本的比对），
    没有凭证、profile 读不出时也是这一句。doctor 不出检查项。"""
    _forbid_cloud_reads(monkeypatch)
    monkeypatch.setenv("AWS_PROFILE", "no-such-profile-anywhere")
    rc = m.main([*_REPORT_PREFIX_ARGV[command](tmp_path), "--report-dir", report_dir, "--json"]
                if command.startswith("doctor") else [*_REPORT_PREFIX_ARGV[command](tmp_path), "--report-dir", report_dir])
    cap = capsys.readouterr()
    assert rc == 2 and cap.out == ""
    assert cap.err.splitlines() == [
        f"--report-dir 给出的报告前缀 {report_dir!r} 与产物桶的保留前缀 {reserved}/ 重叠（等于它或在它之下）。"
        "产物桶里的 definitions/ 与 apps/ 分别存放提交记录与安装包，云端的报告前缀不能等于它们，也不能落在它们之下。"
        "请换一个报告前缀（默认 reports）后重新执行。"]


def test_cloud_report_prefix_from_the_config_file_is_checked_the_same_way(tmp_path, monkeypatch, capsys):
    # 各层取值来源合并之后再判：配置文件 [common] report-dir 给出的保留前缀同样被拒，说明点名文件、节与键
    monkeypatch.chdir(tmp_path)
    (tmp_path / "gherkai.toml").write_text("[common]\nbackend = 'cloud'\nreport-dir = 'apps'\n", encoding="utf-8")
    _forbid_cloud_reads(monkeypatch)
    assert m.main(["status", "r1"]) == 2
    err = capsys.readouterr().err
    assert err.startswith(f"配置文件 {(tmp_path / 'gherkai.toml').resolve()} 的 [common] report-dir 给出的报告前缀 'apps' 与"
                          "产物桶的保留前缀 apps/ 重叠")


@pytest.mark.parametrize("argv", [
    ["status", "r1", "--backend", "cloud", "--report-dir", "definitionsX"],
    ["status", "r1", "--backend", "cloud", "--report-dir", "reports"],
    ["status", "r1", "--backend", "cloud", "--report-dir", "team/apps"],
    ["list-runs", "--backend", "cloud", "--report-dir", "definitions"],   # 云端 list-runs 不用报告前缀，照旧忽略它
], ids=["prefix-lookalike", "default", "nested-lookalike", "list-runs"])
def test_report_prefix_outside_the_reserved_prefixes_and_cloud_list_runs_go_on(argv, monkeypatch, capsys):
    reached: list = []
    monkeypatch.setattr(m, "_cloud_data_versions_gate", lambda target: (reached.append(target.prefix), 2)[1])
    monkeypatch.setattr(m.compose, "resolve_region", lambda r, p, **kw: "us-east-1")
    assert m.main(argv) == 2
    assert reached == ["gherkai-"] and "保留前缀" not in capsys.readouterr().err


def test_local_report_dir_named_like_a_reserved_prefix_is_a_path_and_not_checked(tmp_path, monkeypatch, capsys):
    # 本机后端的报告目录是路径，不在这条规则内：名为 definitions 的目录照常是报告目录
    monkeypatch.chdir(tmp_path)
    assert m.main(["status", "r1", "--report-dir", "definitions"]) == 2
    err = capsys.readouterr().err
    assert "保留前缀" not in err and "未找到 run" in err


# ---- 不带 --wait 的云端 status 的期限提示（ADR 0041 决策七「人读形态」）：与本机同一句、同一个判断 ----

@pytest.mark.parametrize("status, after, hinted", [("running", 301, True), ("running", 299, False), ("passed", 3600, False)])
def test_status_cloud_gives_the_overdue_hint_from_the_head_only(monkeypatch, capsys, status, after, hinted):
    """云端只读提交记录的头与运行态：期限取自过记录格式版本的闸时读到的那份头（META 顶层，一次 GetItem，投影只取记录格式版本、写出
    版本与期限，不取 meta_json 与 jobs 对象），不为提示另读；未结束而已过期限加 300 秒才给那一句，已结束的不给。"""
    from datetime import datetime, timezone

    gets: list[dict] = []

    class _Table:
        def get_item(self, **kw):
            gets.append(kw)
            if kw["Key"]["item_type"] == "META":
                return {"Item": {**_META_HEADER["Item"], "deadline_at": "2026-01-01T01:00:00+00:00"}}
            return {"Item": {"run_id": "r1", "item_type": "STATE", "status": status, "jobs": {}}}

    _patch_data_versions(monkeypatch)
    monkeypatch.setattr(m.compose, "_make_ddb_table", lambda table, *, region, profile: _Table())
    monkeypatch.setattr(m.compose, "_make_s3_client", lambda **kw: pytest.fail("不带 --wait 的 status 不该起 S3 client"))
    monkeypatch.setattr(m.compose, "now", lambda: datetime.fromtimestamp(1767229200 + after, tz=timezone.utc))
    rc = m.main(["status", "r1", "--backend", "cloud", "--region", "us-east-1"])
    assert rc == (0 if status != "failed" else 1)
    assert (m.render.OVERDUE_HINT in capsys.readouterr().err.splitlines()) is hinted
    [read] = [kw for kw in gets if kw["Key"]["item_type"] == "META"]
    assert set(read["ExpressionAttributeNames"].values()) == {"schema_version", "cli_version", "deadline_at"}
