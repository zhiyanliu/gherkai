"""FargateEngine adapter 单测（ADR 0034「Engine port 演进」节、ADR 0024「远程传输演进」节）。

FargateEngine 只有 `start_scope`：上传 job 到 S3、发 RunTask、返回 task ARN。这里用 `fargate` fixture（moto）测 RunTask 的参数与
env 注入、job 对象的键、tag 与读回的整份 job 行、放置失败的报错——moto 对这些编排调用忠实。task 能否真起来只有真部署之后的云端 submit 能证。
读 events 表的一方是 `DdbEventLog`，其测试在 test_cloud_reconcile.py。
"""
from __future__ import annotations

import sys
from pathlib import Path
from urllib.parse import quote

from gherkai_core.adapters.fargate_engine import FargateEngine, events_pk
from gherkai_core.model import Job, Scenario, Step

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli" / "tests"))
from _exits import Raised, json_lines, matching_text, outcome, typed  # noqa: E402


_RUN_ID = "20260707T120000Z-abc123"


def _job(scope_id: str = "browse") -> Job:
    return Job(
        scope_id=scope_id, scope_name=scope_id, engine="novaact",
        scenarios=(Scenario(id="sc:0", name="s", steps=(Step(index=0, keyword="When", text='"做事"'),)),),
        assertion_votes=1, timeout_s=300.0,
    )


def _engine(fargate, run_id: str = _RUN_ID, region: str | None = None,
            artifact_s3: tuple[str, str] | None = None, sdk_artifact_dir_env: dict | None = None,
            extra_env: dict | None = None, task_definition: str | None = None,
            container_name: str | None = None) -> FargateEngine:
    """task_definition 与 container_name 为 None 时取 `fargate` 夹具注册的 task definition 与它的 container。"""
    return FargateEngine(
        ecs_client=fargate["ecs"], s3_client=fargate["s3"],
        run_id=run_id, cluster=fargate["cluster"],
        task_definition=fargate["task_def"] if task_definition is None else task_definition,
        network_config=fargate["network_config"], job_s3=(fargate["bucket"], f"{run_id}/jobs-in/"),
        events_table_name=fargate["events_table_name"],
        container_name=fargate["container_name"] if container_name is None else container_name,
        artifact_s3=artifact_s3, sdk_artifact_dir_env=sdk_artifact_dir_env, extra_env=extra_env, region=region,
        # 不接 profile——容器用 task role
    )


def _spy_run_task(fargate, monkeypatch) -> list[dict]:
    """拦 ecs.run_task（仍转给 moto 真起 task），返回一个列表：按先后记下每一次调用的整份参数。"""
    real = fargate["ecs"].run_task
    calls: list[dict] = []
    monkeypatch.setattr(fargate["ecs"], "run_task", lambda **kw: calls.append(dict(kw)) or real(**kw))
    return calls


def _job_line(scope_id: str) -> dict:
    """`_job(scope_id)` 的 job 行，逐键写出。"""
    return {"schemaVersion": 2, "scope": {"id": scope_id, "name": scope_id}, "engine": "novaact",
            "scenarios": [{"id": "sc:0", "name": "s", "steps": [{"index": 0, "keyword": "When", "text": '"做事"'}]}],
            "assertionVotes": 1, "timeoutS": 300.0, "target": {"device": "desktop", "uiKind": "web"}, "deviceRequest": None}


def _io_env() -> list[dict]:
    """`_job("browse")` 的 task 都注入的四项：job 对象的位置、events 表、run_id 与 scope_id。"""
    return [{"name": "JOB_S3_URI", "value": f"s3://gherkai-artifacts/{_RUN_ID}/jobs-in/browse.json"},
            {"name": "EVENTS_DDB_TABLE", "value": "gherkai-events"},
            {"name": "RUN_ID", "value": _RUN_ID},
            {"name": "SCOPE_ID", "value": "browse"}]


def _run_task_call(fargate, environment: list[dict], *, task_definition: str | None = None, container: str = "worker") -> dict:
    """start_scope 发出的 RunTask 的整份参数：注入 container 的环境变量是 environment，其余各项是装配时给出的值（cluster、
    显式 revision 的 task definition、网络配置原样传入，ADR 0038），startedBy 是 run_id（超时处置按它定位本 run 的 task，ADR 0034
    「job timeout」节）。task_definition 为 None 时是 `fargate` 夹具注册的那一份，它的 container 叫 worker。"""
    return {"cluster": fargate["cluster"], "taskDefinition": fargate["task_def"] if task_definition is None else task_definition,
            "launchType": "FARGATE", "networkConfiguration": {"awsvpcConfiguration": fargate["network_config"]},
            "overrides": {"containerOverrides": [{"name": container, "environment": environment}]},
            "count": 1, "startedBy": _RUN_ID}


# ---- events_pk：复合键防重复运行相撞（ADR 0024）----
def test_events_pk_composite_run_id_scope_id():
    assert events_pk("run-A", "browse") == "run-A#browse"
    # 同 feature 重复运行（scope_id 同、run_id 异）→ PK 不同、不撞
    assert events_pk("run-A", "browse") != events_pk("run-B", "browse")


# ---- 对外只有 start_scope：云端后端只有后台推进（ADR 0016 决策 A；ADR 0034「Engine port 演进」节）----
def test_fargate_engine_offers_only_start_scope_and_no_engine_port():
    """FargateEngine 对外只有 start_scope，没有 `Engine` port 的 run_scope：它不能被注入 schedule 去同步消费 worker 的事件流，
    云端 run 只由推进器从 events 表重放推进。重新加上返回事件迭代器的入口、或别的对外方法，本用例即红。"""
    public = sorted(name for name, value in vars(FargateEngine).items() if callable(value) and not name.startswith("_"))
    assert public == ["start_scope"]
    assert not hasattr(FargateEngine, "run_scope")


# ---- start_scope：PutObject job + RunTask 注入 env（moto 忠实）----
def test_start_scope_puts_job_to_s3_and_returns_task_arn(fargate):
    eng = _engine(fargate)
    task_arn = outcome(eng.start_scope, _job())
    # 返回 moto 真起的那个 task 的 ARN（调用方不轮询、不读事件，只拿它）；ARN 末段的 task 标识由 moto 随机生成，按形态比
    assert typed(task_arn) == typed(matching_text(r"arn:aws:ecs:us-east-1:123456789012:task/test-cluster/[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}"))
    assert fargate["ecs"].list_tasks(cluster=fargate["cluster"])["taskArns"] == [task_arn]
    # job 已 PutObject 到 s3://bucket/<run_id>/jobs-in/<scope_id>.json，内容是一行以换行结尾的 job 行
    obj = fargate["s3"].get_object(Bucket=fargate["bucket"], Key=f"{_RUN_ID}/jobs-in/browse.json")
    assert json_lines(obj["Body"].read().decode("utf-8")) == [_job_line("browse")]


def _device_app_job() -> Job:
    """iOS 应用目标、指定设备、step 带两种多行参数的 job：job 行里每一种可省的键都出现。"""
    from gherkai_core.model import AppRef, DeviceFarmRequest, StepArgument, Target

    return Job(scope_id="登录场景", scope_name="登录", engine="midscene", assertion_votes=3, timeout_s=900.0,
               scenarios=(Scenario(id="features/login.feature:3", name="登录", steps=(
                   Step(0, "Given", "打开应用"),
                   Step(1, "When", "填表", StepArgument(kind="dataTable", rows=(("k", "v"), ("", "空")))),
                   Step(2, "Then", "看到", StepArgument(kind="docString", content="第一行\n第二行")),
               )),),
               target=Target(device="ios", ui_kind="app", app=AppRef(alias="shop", app_id="com.example.Shop", bucket="b",
                                                                    key="apps/ab/shop.ipa", sha256="ab" * 32)),
               device_request=DeviceFarmRequest(project_arn="arn:aws:devicefarm:us-west-2:123456789012:project:p",
                                                device_arn="arn:aws:devicefarm:us-west-2::device:D1", billing_method="UNMETERED",
                                                acquire_timeout_s=900.0))


# `_device_app_job()` 的 job 行（ADR 0024「worker 协议版本与 job 行的键」），逐键写出
DEVICE_APP_JOB_LINE = {
    "schemaVersion": 2, "scope": {"id": "登录场景", "name": "登录"}, "engine": "midscene",
    "scenarios": [{"id": "features/login.feature:3", "name": "登录", "steps": [
        {"index": 0, "keyword": "Given", "text": "打开应用"},
        {"index": 1, "keyword": "When", "text": "填表", "argument": {"kind": "dataTable", "rows": [["k", "v"], ["", "空"]]}},
        {"index": 2, "keyword": "Then", "text": "看到", "argument": {"kind": "docString", "content": "第一行\n第二行"}}]}],
    "assertionVotes": 3, "timeoutS": 900.0,
    "target": {"device": "ios", "uiKind": "app",
               "app": {"alias": "shop", "bucket": "b", "key": "apps/ab/shop.ipa", "sha256": "ab" * 32, "appId": "com.example.Shop"}},
    "deviceRequest": {"provider": "aws-device-farm", "billingMethod": "UNMETERED",
                      "projectArn": "arn:aws:devicefarm:us-west-2:123456789012:project:p", "acquireTimeoutS": 900.0,
                      "deviceArn": "arn:aws:devicefarm:us-west-2::device:D1"},
}


def test_the_job_object_reads_back_whole_as_one_job_line(fargate):
    """推进器经 start_scope 写进 jobs-in/ 的对象读回整份：恰是一行以换行结尾的 JSON，内容与逐键写出的 job 行相等（ADR 0024「远程传输
    演进」节通道表的 job 入口一行）。"""
    _engine(fargate).start_scope(_device_app_job())
    obj = fargate["s3"].get_object(Bucket=fargate["bucket"], Key=f"{_RUN_ID}/jobs-in/{quote('登录场景', safe='')}.json")
    assert json_lines(obj["Body"].read().decode("utf-8")) == [DEVICE_APP_JOB_LINE]


def test_start_scope_job_key_quotes_scope_id(fargate):
    # scope_id 含 `/`:（如 feature 路径 features/x.feature:7）→ job key 用 quote(safe='')：/ 编码成 %2F、: 成 %3A，
    # 不造 S3 假子前缀，键里的 scope_id 恒为单段（实际运行暴露过的缺陷的回归守卫）。
    eng = _engine(fargate)
    sid = "features/deterministic_step.feature:7"
    eng.start_scope(_job(sid))
    # 桶里只有这一个对象，/ 和 : 都编码成键里的一段（不造子前缀）
    expected_key = f"{_RUN_ID}/jobs-in/features%2Fdeterministic_step.feature%3A7.json"
    assert [o["Key"] for o in fargate["s3"].list_objects_v2(Bucket=fargate["bucket"])["Contents"]] == [expected_key]
    obj = fargate["s3"].get_object(Bucket=fargate["bucket"], Key=expected_key)
    assert json_lines(obj["Body"].read().decode("utf-8")) == [_job_line(sid)]


def test_start_scope_job_in_tagged_for_lifecycle(fargate):
    # job-in 对象打 tag gherkai=job-in，供桶按 tag 挂 S3 lifecycle 过期清理（ADR 0033「job-in S3 对象生命周期」条；tag 而非
    # key 前缀，因 run_id 在 key 中间、前缀 filter 框不住且会误伤 jobs/reports）。回归守卫：防将来漏打 tag → lifecycle 收不到、job-in 堆积。
    eng = _engine(fargate)
    sid = "features/x.feature:1"
    eng.start_scope(_job(sid))
    key = f"{_RUN_ID}/jobs-in/features%2Fx.feature%3A1.json"
    tags = fargate["s3"].get_object_tagging(Bucket=fargate["bucket"], Key=key)["TagSet"]
    assert tags == [{"Key": "gherkai", "Value": "job-in"}]


def test_start_scope_runtask_injects_env(fargate, monkeypatch):
    """拦 ecs.run_task 记录整份参数：env 注入在 containerOverrides、指名的是 worker container，只有 JOB_S3_URI/EVENTS_DDB_TABLE/
    RUN_ID/SCOPE_ID 四项；task definition 是原样传入的显式 revision ARN（ADR 0038），不做名字推导；startedBy 是 run_id（ADR 0034
    「job timeout」节：超时处置用 ListTasks(startedBy=run_id) 定位本 run 的 task，≤36 字符：run_id 形如 20260707T120000Z-abc123 共 23
    字符）。region 为 None（真无 region）时不注入 AWS_REGION（不硬写空值、留 fail-loud）；artifact_s3 为 None（不上传，如无 report
    落点）时不注入 ARTIFACT_S3_*（worker no-op 报 file://）；AWS_PROFILE 从不注入（FargateEngine 根本不接 profile 参数）。一次
    start_scope 只发一次 RunTask。"""
    calls = _spy_run_task(fargate, monkeypatch)
    _engine(fargate, region=None, artifact_s3=None).start_scope(_job("browse"))
    assert typed(calls) == typed([_run_task_call(fargate, _io_env())])


def test_start_scope_injects_env_into_the_container_named_at_assembly(fargate, monkeypatch):
    """env 注到装配时点名的 container：task definition 里的 container 不叫 worker 时，overrides 指名的是装配时给出的那个名字。"""
    task_def = fargate["ecs"].register_task_definition(
        family="browser-task", requiresCompatibilities=["FARGATE"], networkMode="awsvpc", cpu="256", memory="512",
        containerDefinitions=[{"name": "browser-worker", "image": "busybox:latest", "cpu": 256, "memory": 512, "essential": True}],
    )["taskDefinition"]["taskDefinitionArn"]
    calls = _spy_run_task(fargate, monkeypatch)
    _engine(fargate, task_definition=task_def, container_name="browser-worker").start_scope(_job("browse"))
    assert typed(calls) == typed([_run_task_call(fargate, _io_env(), task_definition=task_def, container="browser-worker")])


def test_start_scope_injects_extra_env(fargate, monkeypatch):
    # extra_env（ADR 0035）：组合根算好的通用附加 env（如 GHERKAI_EXTRA_HTTP_HEADERS）逐条注 RunTask overrides
    calls = _spy_run_task(fargate, monkeypatch)
    _engine(fargate, extra_env={"GHERKAI_EXTRA_HTTP_HEADERS": '{"ngrok-skip-browser-warning": "1"}'}).start_scope(_job("browse"))
    assert typed(calls) == typed([_run_task_call(fargate, [
        *_io_env(), {"name": "GHERKAI_EXTRA_HTTP_HEADERS", "value": '{"ngrok-skip-browser-warning": "1"}'}])])


def test_artifact_injection_kwargs_are_mandatory(fargate):
    """产物落点两参数**必给关键字、无缺省**：cloud 下两者必注，漏传即静默丢产物（实际运行暴露过一次）。

    与 ADR 0038 的显式 revision 判法一致——漏传即在装配点抛 TypeError，不做成「忘了传就静默破」。
    显式给 None（不上传）/ 空 dict（无 SDK 落点）仍可构造：本条锁的是「不许省」，不是「不许为空」。
    """
    base = dict(
        ecs_client=fargate["ecs"], s3_client=fargate["s3"],
        run_id=_RUN_ID, cluster=fargate["cluster"], task_definition=fargate["task_def"],
        network_config=fargate["network_config"], job_s3=(fargate["bucket"], f"{_RUN_ID}/jobs-in/"),
        events_table_name=fargate["events_table_name"], container_name=fargate["container_name"],
        artifact_s3=None, sdk_artifact_dir_env={},
    )
    assert type(outcome(FargateEngine, **base)) is FargateEngine  # 前提：显式给空值照样构造得出
    # 整句是解释器对缺一个仅限关键字的参数的原话
    assert [outcome(FargateEngine, **{k: v for k, v in base.items() if k != omitted})
            for omitted in ("artifact_s3", "sdk_artifact_dir_env")] == [
        Raised(TypeError, f"FargateEngine.__init__() missing 1 required keyword-only argument: '{omitted}'")
        for omitted in ("artifact_s3", "sdk_artifact_dir_env")]


def test_start_scope_injects_region_never_profile(fargate, monkeypatch):
    # region 非 None（部署所在区域，ADR 0016 决策 C）→ overrides env 注入 AWS_REGION，与推进器 store 句柄同一个 region。
    # Fargate 容器不继承宿主 env、不吃 profile config，不注入 region 则 worker → NoRegionError/AgentCore InvalidRegionError。
    # **AWS_PROFILE 绝不注入**（正确的非对称）：容器用 task role，注入 profile 名会 ProfileNotFound 盖过 task role。
    calls = _spy_run_task(fargate, monkeypatch)
    _engine(fargate, region="us-west-2").start_scope(_job("browse"))
    assert typed(calls) == typed([_run_task_call(fargate, [*_io_env(), {"name": "AWS_REGION", "value": "us-west-2"}])])


def test_start_scope_injects_artifact_s3_env(fargate, monkeypatch):
    # artifact_s3 非 None（cloud 必注入，ADR 0029）→ overrides env 注入 ARTIFACT_S3_BUCKET/PREFIX，worker
    # ArtifactUploader 据此上传→报 s3://→删本地。**不注入则容器盘停即销毁、产物必丢**（ADR 0029/0032）——这条守卫防回归。
    calls = _spy_run_task(fargate, monkeypatch)
    _engine(fargate, artifact_s3=("bkt", "reports/rid-1/")).start_scope(_job("browse"))
    assert typed(calls) == typed([_run_task_call(fargate, [*_io_env(), {"name": "ARTIFACT_S3_BUCKET", "value": "bkt"},
                                                           {"name": "ARTIFACT_S3_PREFIX", "value": "reports/rid-1/"}])])


def test_start_scope_injects_sdk_artifact_dir_env(fargate, monkeypatch):
    # SDK 产物落点 env（NOVA_LOGS_DIR 等）也须注入——**否则 worker ArtifactUploader run_dir=None→no-op→产物随容器盘销毁丢**
    # （实际运行暴露：只注 ARTIFACT_S3_* 不够，uploader 还要 SDK 落点 env 算 run_dir/相对 key）。这条守卫防回归。
    calls = _spy_run_task(fargate, monkeypatch)
    _engine(fargate, sdk_artifact_dir_env={"NOVA_LOGS_DIR": "/tmp/gherkai-run/rid/nova-trajectories"}).start_scope(_job("browse"))
    assert typed(calls) == typed([_run_task_call(fargate, [*_io_env(),
                                                           {"name": "NOVA_LOGS_DIR", "value": "/tmp/gherkai-run/rid/nova-trajectories"}])])


# ---- run_task 放置失败（failures 非空）→ 明确异常，非裸 IndexError ----
def test_start_scope_runtask_failure_raises_meaningful_error(fargate, monkeypatch):
    """RunTask 容量不足/子网无 IP 等 → HTTP 200 + 空 tasks + failures。须翻成带 reason 与 detail 的明确异常，非 IndexError。"""
    monkeypatch.setattr(fargate["ecs"], "run_task",
                        lambda **kw: {"tasks": [], "failures": [{"reason": "RESOURCE:MEMORY", "detail": "no capacity"}]})
    eng = _engine(fargate)
    assert outcome(eng.start_scope, _job("browse")) == Raised(
        RuntimeError, "RunTask 未起 task（放置失败）：reason=RESOURCE:MEMORY detail=no capacity")
