"""两个推进 Lambda（reconciler 与 kicker）执行角色的授权清单（非测试模块，同 `synth_fixture.py` 的惯例）。

清单对应 ADR 0033「IAM 最小权限」节「两个推进 Lambda 的执行角色」表，分两部分：允许（`advancer_grants`）与显式拒绝
（`advancer_denials`）。测试一侧只有这一份，两道护栏用它（分工见 ADR 同一节「护栏」一条）：
- `test_stack.py` 拿它与合成模板里两个推进器角色的允许与拒绝各比全集（IaC 写的恰是清单里的），再与 ADR 的表逐行比（清单恰是 ADR
  列的）；
- `test_lambda_handlers.py` 记录两个 handler 执行期间经 boto3 发出的每一种调用，核对每一种都由清单里的某一项允许、且不落在显式拒绝
  之内，另有一个用例核对允许的每一项都有经 handler 的路径用到。

第二道核的是：有用例经两个 handler 走到的路径上发出的每一种调用都在清单里。没有这样的用例的路径上新加的调用它照不出，这时缺的权限
要到部署之后才以拒绝访问暴露，由部署之后的核对与复核接住；换算是否与 AWS 实际的授权规则一致，只读的几项已在真实的权限评估下核过，
写一侧要部署之后核（ADR 同一节「部署之后核的前提」一条）。期望值写字面量、不经 names 推导：推导函数本身也在被测之列。

一项记作（动作, 资源标签, 条件）。资源标签与 `test_stack.py` 的 `_resource_label` 同一种写法：模板里以 `Fn::GetAtt` 引用的资源
记它的逻辑 id 去掉构造库加的哈希后缀（`RunsTable`、`EventsTable`、`ArtifactsBucket`、各角色），桶里的对象记 `ArtifactsBucket/*`
（某个前缀下的对象记 `ArtifactsBucket/definitions/*`），字面量 ARN 原样。条件按 JSON 写出（键排序），没有条件记空串。触发源（事件源
映射加的流读取）与写日志的托管策略不在清单里：它们由构造库随资源加，另行核对。
"""
from __future__ import annotations

import json

ENGINES = ("midscene", "novaact")

# 把 Scheduler 执行角色交给定时触发时的条件：只许传给 Scheduler 服务
PASS_TO_SCHEDULER = {"StringEquals": {"iam:PassedToService": "scheduler.amazonaws.com"}}


def condition_text(condition: dict | None) -> str:
    """条件写成清单里的形态（键排序的 JSON），没有条件为空串。"""
    return json.dumps(condition, sort_keys=True) if condition else ""


def cluster_arn(*, region: str, account: str, prefix: str) -> str:
    return f"arn:aws:ecs:{region}:{account}:cluster/{prefix}cluster"


def advancer_grants(*, region: str, account: str, prefix: str) -> dict[tuple[str, str, str], str]:
    """两个推进器执行角色上允许的全集：（动作, 资源标签, 条件）→ 用途。两个推进器相同。起 task 与列 task 都以本 cluster 为条件。"""
    in_cluster = condition_text({"ArnEquals": {"ecs:cluster": cluster_arn(region=region, account=account, prefix=prefix)}})
    cluster_tasks = f"arn:aws:ecs:{region}:{account}:task/{prefix}cluster/*"
    schedules = f"arn:aws:scheduler:{region}:{account}:schedule/{prefix}schedules/*"
    grants = {
        ("dynamodb:GetItem", "RunsTable", ""): "强一致读运行态与提交记录的头",
        ("dynamodb:UpdateItem", "RunsTable", ""): "推进器对运行态的各种条件写：认领、投影写、带结果的终态写、结束写与它的 error 变体",
        ("dynamodb:Query", "EventsTable", ""): "逐 scope 全量重放事件",
        ("dynamodb:GetItem", "EventsTable", ""): "点查一个 scope 的退出记录",
        ("dynamodb:PutItem", "EventsTable", ""): "launch 失败补偿、job 到点停止与停掉事件流截断的 job 时写退出记录（含只在还没有退出记录时成立的补写）",
        ("s3:GetObject", "ArtifactsBucket/*", ""): "取 jobs 对象与被点名的判定明细",
        ("s3:PutObject", "ArtifactsBucket/*", ""): "存判定明细，写报告与 job 输入",
        ("s3:PutObjectTagging", "ArtifactsBucket/*", ""): "job 输入带过期用的对象 tag 写入",
        ("s3:ListBucket", "ArtifactsBucket", ""): "取不存在的键得到键不存在而不是拒绝访问",
        ("ecs:DescribeTasks", cluster_tasks, ""): "按批描述本 cluster 的 task：退出码兜底，job 到点停止、期限那一次与停掉事件流截断的 job 时的定位",
        ("ecs:StopTask", cluster_tasks, ""): "停本 cluster 的 task：job 到点停止、期限那一次、停掉事件流截断的 job、run 结束之后的清扫",
        ("ecs:ListTasks", "*", in_cluster): "在本 cluster 里按 run id 列出 task：job 到点停止、期限那一次、停掉事件流截断的 job 与清扫",
        ("scheduler:CreateSchedule", schedules, ""): "建一次性定时触发",
        ("scheduler:DeleteSchedule", schedules, ""): "触发之后自动删除（ActionAfterCompletion=DELETE）的前提",
        ("iam:PassRole", "TimeoutSchedulerRole", condition_text(PASS_TO_SCHEDULER)): "把执行角色交给定时触发",
        ("iam:PassRole", "TaskExecutionRole", ""): "起 task：把 task execution role 交给 task",
    }
    for engine in ENGINES:
        grants[("ecs:RunTask", f"arn:aws:ecs:{region}:{account}:task-definition/{prefix}{engine}-worker:*", in_cluster)] = (
            "在本 cluster 里起 worker task（这个引擎的 family 的全部 revision）")
        grants[("iam:PassRole", f"TaskRole{engine.capitalize()}", "")] = "起 task：把这个引擎的 task role 交给 task"
    return grants


# 推进器从不写的两个保留前缀（ADR 0033「资源清单」3.）：前缀 → 它下面的对象由谁写
RESERVED_PREFIXES = {
    "definitions/": "定义前缀下的 jobs 对象由提交一侧写",
    "apps/": "应用前缀下的安装包由提交者上传",
}


def advancer_denials() -> dict[tuple[str, str, str], str]:
    """两个推进器执行角色上的显式拒绝：（动作, 资源标签, 条件）→ 用途。两个推进器相同；资源标签以桶的逻辑 id 记，与部署前缀无关。"""
    return {(action, f"ArtifactsBucket/{reserved}*", ""): f"推进器不写这里：{writer}"
            for reserved, writer in RESERVED_PREFIXES.items() for action in ("s3:PutObject", "s3:PutObjectTagging")}
