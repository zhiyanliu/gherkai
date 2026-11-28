"""DdbEventLog（ADR 0034 cloud 侧）：cloud 无状态批量运行的 EventLog——从 DDB events 表读全量重放 + 写 task_exited。

cloud 对位 local 的 SqliteEventLog：reconciler Lambda 经它读某 run 全量 events（worker PutItem 的执行事件
+ 退出观察者写的 task_exited）→ project 重放推演。**worker 侧不改**——worker 仍按 [0024] PutItem 执行事件到
events 表（FargateEngine 已实际运行过），本类只是**读**它们 + 提供 task_exited 的**写**（退出观察者 Lambda 调）。

**表 schema 复用现有 events 表**（[0024]/[0033]：PK=pk(run_id#scope_id) / SK=seq(NUMBER) / body=JSON行）——不加 GSI、
不改 schema：
- **读全量**：reconciler 有 RunMeta（definition 含全部 job.scope_id），故**逐 scope Query** `PK=run_id#scope_id`
  拼出全 run records。DDB PK 复合、不能只按 run_id 前缀查，但 scope_id 集合从 definition 已知，逐个 Query 即可、无需 GSI。
- **task_exited 独立键空间**（机制一）：DDB SK 是 NUMBER、不能用字符串前缀 `exit#`，故用**保留高位数值 SK**
  （`EXIT_SK`）——worker seq 从 1 递增、远不到它，故退出记录不入 worker 连续 seq 段、不会与 worker 的事件撞号（机制一等价落地）。
  用属性 `item_type='exit'` + `exit_code` 承载，另有可选的 `timed_out`、`reason`、`exited_at`（退出时刻，UTC 的 ISO 串），没有值时
  不写这个属性。键字段名/`EXIT_SK` 等 schema 常量单一事实源在 `fargate_engine`（见下 import）。
"""
from __future__ import annotations

from datetime import datetime

from gherkai_core.adapters._boto import require_boto3
# events 表 schema 单一事实源在 fargate_engine（键字段名 + task_exited 独立键空间常量 + PK 拼法）——
# 本模块只 import、不再抄一份（两处各抄会漂移；反向 import 会成环，故 schema 归 fargate_engine）。
from gherkai_core.adapters.fargate_engine import (
    BODY_ATTR,
    EXIT_CODE_ATTR,
    EXIT_ITEM_TYPE,
    EXIT_SK,
    ITEM_TYPE_ATTR,
    PK_ATTR,
    SK_ATTR,
    events_pk,
)
from gherkai_core.project import EventRecord, TaskExited
from gherkai_core.serialize import instant_from_iso, instant_to_iso
from gherkai_core.wire import event_from_line

# 退出时刻属性名：只在退出记录（`EXIT_SK`）上出现，读写都在本模块，与同在退出记录上的 `timed_out`、`reason` 同样不进 fargate_engine
# 的 schema 常量
_EXITED_AT_ATTR = "exited_at"

# events 表 TTL（[0033] 决定：events 是进度脚手架、只留 7 天）——写端（worker 的 EventSink）给每条 event item
# 写 `expires_at = emit 时刻 + 本值`，故读端反解 emit 墙钟为 `expires_at - 本值`（见 _emit_ts）。
# **与写端同一个数**：写端改 TTL 必须同步这里，否则反解出的墙钟整体偏移。explain 也按它判断一个 job 的事件是否可能已有过期的
# （ADR 0042 决策七「explain 的用法」：认领时刻加本值不晚于现在的 job 不从事件流补取）。
EVENTS_TTL_S = 7 * 24 * 60 * 60


class DdbEventLog:
    """cloud EventLog：从 events 表读全量重放（逐 scope Query）+ 写 task_exited（保留高位 SK）。

    组合根/Lambda 注入 boto3 events 表资源 + run_id + 该 run 的 scope_id 列表（从 RunMeta 拿）。
    """

    def __init__(self, events_table, run_id: str, scope_ids: list[str]) -> None:
        require_boto3("DdbEventLog")
        self._table = events_table
        self._run_id = run_id
        self._scope_ids = list(scope_ids)

    def records(self) -> list[EventRecord]:
        """读某 run 全量 records（逐 scope Query worker 段 events + 取 task_exited）→ 供 project 全量重放。

        按 `PK=run_id#scope_id` Query 即分流（只返回本 run 本 scope 的事件，不需要 dispatcher）；Query 是非破坏性读，重读无副作用、
        不需要去重表；每次都是强一致的全量读、没有游标（ADR 0024「DynamoDB 作 events-out 传输」节「消费天然定向 + 天然幂等」条与
        「读一致性」条）。"""
        from boto3.dynamodb.conditions import Key

        recs: list[EventRecord] = []
        for scope_id in self._scope_ids:
            pk = events_pk(self._run_id, scope_id)
            # 逐 scope 全量 Query（含翻页；SK 升序保序）。worker 段 + 可能的 task_exited 高位 item 都在同 PK 下。
            # ConsistentRead：本读面是 reconcile 的投影输入，worker 的尾事件与退出观察者的写入紧接着
            # 就要被读到——最终一致读可能漏掉刚写的尾事件，让投影把已完成 job 判成仍在运行（ADR 0030 决定六）。
            kwargs = {"KeyConditionExpression": Key(PK_ATTR).eq(pk), "ScanIndexForward": True, "ConsistentRead": True}
            while True:
                resp = self._table.query(**kwargs)
                for it in resp.get("Items", []):
                    if it.get(ITEM_TYPE_ATTR) == EXIT_ITEM_TYPE:
                        ec = it.get(EXIT_CODE_ATTR)
                        at = it.get(_EXITED_AT_ATTR)
                        recs.append(EventRecord(
                            scope_id=scope_id, kind="exit",
                            exited=TaskExited(scope_id=scope_id,
                                              exit_code=int(ec) if ec is not None else None,
                                              timed_out=bool(it.get("timed_out", False)),
                                              reason=it.get("reason"),
                                              exited_at=instant_from_iso(at) if at is not None else None),
                        ))
                    else:
                        recs.append(EventRecord(
                            scope_id=scope_id, kind="event", seq=int(it[SK_ATTR]),
                            event=event_from_line(it[BODY_ATTR]),
                            emit_ts=self._emit_ts(it),
                        ))
                last_key = resp.get("LastEvaluatedKey")
                if not last_key:
                    break
                kwargs["ExclusiveStartKey"] = last_key
        return recs

    @staticmethod
    def _emit_ts(item) -> float:
        """从 events item 还原 worker emit 墙钟（reduce_event 的 now，供算时长）。

        写端（worker EventSink）写 `expires_at = emit 时刻 + TTL`（[0033]/[0024]），故减 `EVENTS_TTL_S` 即 emit
        epoch 秒。缺 expires_at（不该发生）→ 0.0（时长算不准、但不影响判定，判定不依赖墙钟）。
        """
        exp = item.get("expires_at")
        if exp is None:
            return 0.0
        return float(exp) - EVENTS_TTL_S

    def has_exit(self, scope_id: str) -> bool:
        """单个 scope 有没有退出记录（**只读**，退出记录键位确定 → 单 item 点查、不走 records() 重放整 run）。

        云端超时处置的「退出记录已在即让路」判断直接调它（不经 `reconcile.EventLog` 协议；`deploy_aws/gherkai_deploy_aws/lambdas/reconciler.py`，
        ADR 0034「job timeout」节被拒方案「job 到点停止时由停止方直接写 task_exited」的护栏）：一个 scope 的问题不该逐 scope Query 整 run。**强一致读**——
        判据正是「刚落的退出记录在不在」，最终一致读会漏看在途写、去 StopTask 一个已收敛的 job。
        """
        got = self._table.get_item(
            Key={PK_ATTR: events_pk(self._run_id, scope_id), SK_ATTR: EXIT_SK},
            ConsistentRead=True,
        )
        return got.get("Item") is not None

    def record_exit(self, scope_id: str, exit_code: int | None, *, timed_out: bool = False,
                    reason: str | None = None, exited_at: datetime | None = None) -> None:
        """退出观察者 Lambda 调：写 task_exited 到保留高位 SK（独立键空间，机制一）。INSERT 幂等（覆盖同键）。

        exit_code：观察者缺 exitCode 时应落 `PLATFORM_FAILED_EXIT` 哨兵而非 None（机制二「退出码缺失」条）；None 只在
        tick 的 launch 失败补偿与补写的未知退出（`record_timed_out_if_absent`）时出现。timed_out：STOPPED 事件 stoppedReason 以
        超时哨兵开头（ADR 0034「job timeout」节归因链），即发过超时的停止请求；reason：平台侧归因串（`stopCode: stoppedReason`），随
        退出码哨兵一起带。云端 tick 的 launch 失败补偿也经这里写 reason（「起 worker 失败：异常文本」，退出码未知，与前台起 worker 失败同一组
        输入）。exited_at：退出时刻（带时区）。观察者与超时处置写 task 对象里的执行停止时刻（同一个 task 两处取到同一个值，同键先后
        写入内容不变），launch 失败补偿写失败的那一刻。写入方只记事实，是否已过截止时刻由投影判断。可选的三项都 omit-when-empty。"""
        item = {
            PK_ATTR: events_pk(self._run_id, scope_id),
            SK_ATTR: EXIT_SK,
            ITEM_TYPE_ATTR: EXIT_ITEM_TYPE,
        }
        if exit_code is not None:
            item[EXIT_CODE_ATTR] = exit_code
        if timed_out:
            item["timed_out"] = True
        if reason:
            item["reason"] = reason
        if exited_at is not None:
            item[_EXITED_AT_ATTR] = instant_to_iso(exited_at)
        self._table.put_item(Item=item)

    def record_timed_out_if_absent(self, scope_id: str) -> bool:
        """补写判为超时的未知退出（不带退出码与退出时刻，带 `timed_out`），只在这个 scope 还没有退出记录时写入：PutItem 带
        `attribute_not_exists` 条件，「没有」的判断与写入是同一次条件写。条件不成立（退出记录已在）时不报错、返回 False；写成返回 True。
        云端超时处置找不到 task 时直接调它（不经 `reconcile.EventLog` 协议，推进步骤不补写）：观察者恰在超时处置查过之后、写入之前落下
        真实的退出记录时，补写不成立，观察到的退出不被盖掉（ADR 0034「job timeout」节「`timed_out` 归因链」）。"""
        try:
            self._table.put_item(
                Item={
                    PK_ATTR: events_pk(self._run_id, scope_id),
                    SK_ATTR: EXIT_SK,
                    ITEM_TYPE_ATTR: EXIT_ITEM_TYPE,
                    "timed_out": True,
                },
                ConditionExpression="attribute_not_exists(#pk)",
                ExpressionAttributeNames={"#pk": PK_ATTR},
            )
        except self._table.meta.client.exceptions.ConditionalCheckFailedException:
            return False
        return True
