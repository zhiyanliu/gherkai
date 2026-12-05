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
  不写这个属性。退出记录按键认：全量读取、点查（`has_exit`）与条件补写都只认 `EXIT_SK` 上的那一条，别的序号上的条目都是 worker
  条目，带 `item_type` 的按条目形态不合处理（ADR 0034 机制一「读 events 表的一方按键分出退出记录」条）。键字段名/`EXIT_SK` 等
  schema 常量单一事实源在 `fargate_engine`（见下 import）。

**原始形态的读写**（ADR 0024「DynamoDB 作 events-out 传输」节「条目形态」条）：注入的是低层 DynamoDB client 加表名，查询返回的条目
保持 DynamoDB 的原始形态（每个属性是 `{类型标记: 内容}`），读端逐条按类型标记解码。不注入 boto3 的 Table 资源，也不借它的
`meta.client`：两者都把整页条目转成十进制数，一条条目的额外属性里有超出十进制精度的数值（如
`1.1234567890123456789012345678901234567E-130`，服务端接受）时整页抛下溢，同一分区里别的正常条目也随之读不出，逐条截断无从生效
（moto 上实测：Table 的 `meta.client` 把 `{"S": …}` 再编组成 Map、查回零条，输出照样反序列化）。三个写入口同样写原始形态，存下来的
每个属性与经 Table 资源写的逐字段相同。

**读端截断**（ADR 0034 机制二「事件流截断」小节「读端怎样截断」条）：每个 scope 的 worker 条目按序号经共用的 `_truncate.truncate_scope`
逐条解码（`_decode_worker_item`：先核条目形态，再把 `body` 交给 `wire.event_from_line`），在第一条不合协议的条目处交出截断记录，
那一条与之后的 worker 条目不交出；退出记录照常交出，一个 scope 截断不连带别的 scope。退出条目由平台写、归 run 记录格式版本管，解不出时
按产品缺陷抛出（不是 `EventProtocolViolation`），不在截断规则之内。

**逐页解码**：一个 scope 的条目边翻页边解码，不先攒齐全部页；解码之后只留要交出的记录，原始条目（连同读端不用的额外属性）随所在的
页释放。截断之后照旧翻完余下的页，只为认出退出键上的条目（它排在 worker 执行事件段之后），之后的 worker 条目读到之后不再保留。
逐页查询、逐条交出条目的生成器，逐条解码的截断函数，以及截断之后翻完余下的页的循环，这三处的循环都在取下一条之前释放当前的一条，
取下一页、读下一个 scope 时读过的原始条目都已不被引用，所以读一个 scope 占用的内存以交出的记录加一页原始条目为界，与截断之后还有
多少条目无关，一个 scope 的坏尾部不会使同一次读取交不出别的 scope 的结果；发出的查询与这个 scope 没有截断时相同（ADR 0034 机制二
「事件流截断」小节「云端停掉被截断的 job 的 task」条：不新增读取）。
"""
from __future__ import annotations

from collections.abc import Iterator, Mapping
from datetime import datetime
from decimal import Decimal, InvalidOperation

from gherkai_core.adapters._boto import require_boto3
from gherkai_core.adapters.event_log._truncate import truncate_scope
# events 表 schema 单一事实源在 fargate_engine（键字段名 + task_exited 独立键空间常量 + PK 拼法）——
# 本模块只 import、不再抄一份（两处各抄会漂移；反向 import 会成环，故 schema 归 fargate_engine）。
from gherkai_core.adapters.fargate_engine import (
    BODY_ATTR,
    EXIT_CODE_ATTR,
    EXIT_ITEM_TYPE,
    EXIT_SK,
    EXPIRES_AT_ATTR,
    ITEM_TYPE_ATTR,
    PK_ATTR,
    SK_ATTR,
    events_pk,
)
from gherkai_core.errors import EventProtocolViolation
from gherkai_core.project import EventRecord, TaskExited
from gherkai_core.serialize import instant_from_iso, instant_to_iso
from gherkai_core.wire import event_from_line

# 退出记录上的三个可选属性：只在退出记录（`EXIT_SK`）上出现，读写都在本模块，不进 fargate_engine 的 schema 常量
_TIMED_OUT_ATTR = "timed_out"
_REASON_ATTR = "reason"
_EXITED_AT_ATTR = "exited_at"

# events 表 TTL（[0033] 决定：events 是进度脚手架、只留 7 天）——写端（worker 的 EventSink）给每条 event item
# 写 `expires_at = emit 时刻 + 本值`，故读端反解 emit 墙钟为 `expires_at - 本值`（见 _emit_ts）。
# **与写端同一个数**：写端改 TTL 必须同步这里，否则反解出的墙钟整体偏移。explain 也按它判断一个 job 的事件是否可能已有过期的
# （ADR 0042 决策七「explain 的用法」：认领时刻加本值不晚于现在的 job 不从事件流补取）。
EVENTS_TTL_S = 7 * 24 * 60 * 60

# DynamoDB 的十种类型标记（违约句只写标记、不回显取值，ADR 0024「条目形态」条）
_TYPE_TAGS = frozenset({"S", "N", "B", "SS", "NS", "BS", "M", "L", "NULL", "BOOL"})
# worker 条目两项数值属性的取值范围（ADR 0024「条目形态」条）：seq 在 worker 执行事件段之内（小于退出键）；expires_at 不超过
# 2 的 53 次方，读端拿它推算时刻，这个范围之内的整数转成浮点数不丢精度
_SEQ_RULE = "小于 10 的 18 次方的正整数"
_EXPIRES_AT_RULE = "不超过 2 的 53 次方的正整数"
_MAX_EXPIRES_AT = 2 ** 53


class DdbEventLog:
    """cloud EventLog：从 events 表读全量重放（逐 scope Query）+ 写 task_exited（保留高位 SK）。

    组合根/Lambda 注入低层 DynamoDB client（`boto3.client("dynamodb")` 一类，不是 Table 资源，见模块头「原始形态的读写」段）、events
    表名、run_id 与该 run 的 scope_id 列表（从 RunMeta 拿）。
    """

    def __init__(self, client, table_name: str, run_id: str, scope_ids: list[str]) -> None:
        require_boto3("DdbEventLog")
        self._client = client
        self._table_name = table_name
        self._run_id = run_id
        self._scope_ids = list(scope_ids)

    def records(self) -> list[EventRecord]:
        """读某 run 全量 records（逐 scope Query worker 段 events + 取 task_exited）→ 供 project 全量重放。

        按 `PK=run_id#scope_id` Query 即分流（只返回本 run 本 scope 的事件，不需要 dispatcher）；Query 是非破坏性读，重读无副作用、
        不需要去重表；每次都是强一致的全量读、没有游标（ADR 0024「DynamoDB 作 events-out 传输」节「消费天然定向 + 天然幂等」条与
        「读一致性」条）。每个 scope 逐页读：退出键上的条目解成退出记录，其余条目在读到的那一页里按序号经共用的截断一处逐条解码；截断
        之后翻完余下的页，只认退出键上的条目（见模块头「读端截断」「逐页解码」两段）。每个 scope 交出截断之前的事件记录、截断时另有一条
        截断记录，再交出退出记录。"""
        recs: list[EventRecord] = []
        for scope_id in self._scope_ids:
            exits: list[EventRecord] = []
            worker_items = self._worker_items(scope_id, exits)
            recs.extend(truncate_scope(scope_id, worker_items,
                                       decode=lambda item, sid=scope_id: _decode_worker_item(sid, item), position=_position))
            # 截断之后翻完余下的页：退出键上的条目照常收进 exits，worker 条目不再解码。每一条在取下一条之前即释放，循环变量不把
            # 读过的条目留到下一页、下一个 scope 的查询之后（见模块头「逐页解码」段）
            for item in worker_items:
                del item
            recs.extend(exits)
        return recs

    def _worker_items(self, scope_id: str, exits: list[EventRecord]) -> Iterator[Mapping]:
        """逐页查询一个 scope 的原始条目，worker 条目按序号逐条交出，退出键上的条目解成退出记录追加到 exits。取下一页之前释放这一页，
        同一时刻只持有一页原始条目（见模块头「逐页解码」段）。"""
        # 逐 scope 全量 Query（含翻页；SK 升序保序）。worker 段 + 可能的 task_exited 高位 item 都在同 PK 下。
        # ConsistentRead：本读面是 reconcile 的投影输入，worker 的尾事件与退出观察者的写入紧接着
        # 就要被读到——最终一致读可能漏掉刚写的尾事件，让投影把已完成 job 判成仍在运行（ADR 0030 决定六）。
        kwargs = {
            "TableName": self._table_name,
            "KeyConditionExpression": "#pk = :pk",
            "ExpressionAttributeNames": {"#pk": PK_ATTR},
            "ExpressionAttributeValues": {":pk": {"S": events_pk(self._run_id, scope_id)}},
            "ScanIndexForward": True,
            "ConsistentRead": True,
        }
        while True:
            resp = self._client.query(**kwargs)
            items, last_key = resp.get("Items", []), resp.get("LastEvaluatedKey")
            del resp  # 这一页此后只经 items 引用，下面释放 items 即释放整页
            for item in items:
                if _number(item.get(SK_ATTR)) == EXIT_SK:
                    exits.append(_exit_record(scope_id, item))
                else:
                    yield item
                del item  # 取下一条之前释放这一条，这一页的最后一条不经循环变量留到下一页的查询之后
            del items  # 取下一页时这一页已不被引用（取用方同样在取下一条之前释放当前的一条）
            if not last_key:
                return
            kwargs["ExclusiveStartKey"] = last_key  # 原始形态的键，原样透传

    @staticmethod
    def _emit_ts(expires_at: int) -> float:
        """从条目的 `expires_at`（已核过是不超过 2 的 53 次方的正整数）还原 worker emit 墙钟（reduce_event 的 now，供算时长）。

        写端（worker EventSink）写 `expires_at = emit 时刻 + TTL`（[0033]/[0024]），故减 `EVENTS_TTL_S` 即 emit epoch 秒（整秒）。
        """
        return float(expires_at - EVENTS_TTL_S)

    def has_exit(self, scope_id: str) -> bool:
        """单个 scope 有没有退出记录（**只读**，退出记录键位确定 → 单 item 点查、不走 records() 重放整 run）。

        云端超时处置的「退出记录已在即让路」判断直接调它（不经 `reconcile.EventLog` 协议；`deploy_aws/gherkai_deploy_aws/lambdas/reconciler.py`，
        ADR 0034「job timeout」节被拒方案「job 到点停止时由停止方直接写 task_exited」的护栏）：一个 scope 的问题不该逐 scope Query 整 run。**强一致读**——
        判据正是「刚落的退出记录在不在」，最终一致读会漏看在途写、去 StopTask 一个已收敛的 job。按键认：退出键上读到任何条目即 True，
        与 `records()` 同一种认法。
        """
        got = self._client.get_item(TableName=self._table_name, Key=self._exit_key(scope_id), ConsistentRead=True)
        return got.get("Item") is not None

    def record_exit(self, scope_id: str, exit_code: int | None, *, timed_out: bool = False,
                    reason: str | None = None, exited_at: datetime | None = None) -> None:
        """退出观察者 Lambda 调：写 task_exited 到保留高位 SK（独立键空间，机制一）。INSERT 幂等（覆盖同键）。

        exit_code：观察者缺 exitCode 时应落 `PLATFORM_FAILED_EXIT` 哨兵而非 None（机制二「退出码缺失」条）；None 只在
        tick 的 launch 失败补偿与补写的未知退出（`record_timed_out_if_absent`）时出现。timed_out：STOPPED 事件 stoppedReason 以
        超时哨兵开头（ADR 0034「job timeout」节归因链），即发过超时的停止请求；reason：平台侧归因串（`stopCode: stoppedReason`），随
        退出码哨兵一起带。云端 tick 的 launch 失败补偿也经这里写 reason（「起 worker 失败：异常文本」，退出码未知，与前台起 worker 失败同一组
        输入）。exited_at：退出时刻（带时区）。观察者与超时处置写 task 对象里的执行停止时刻（同一个 task 两处取到同一个值，同键先后
        写入内容不变），launch 失败补偿写失败的那一刻。写入方只记事实，是否已过截止时刻由投影判断。可选的三项都 omit-when-empty。

        整条换新（ADR 0037 决策 7「写的一方」）：一次不带条件的 PutItem 写下整条，键上原有条目的属性（含本版本不认识的）不带回。给
        退出记录加属性时，要论证这样的覆盖写不会丢掉它（同一决策「加号的纪律」第 3 问）。"""
        item = {**self._exit_key(scope_id), ITEM_TYPE_ATTR: {"S": EXIT_ITEM_TYPE}}
        if exit_code is not None:
            item[EXIT_CODE_ATTR] = {"N": str(exit_code)}
        if timed_out:
            item[_TIMED_OUT_ATTR] = {"BOOL": True}
        if reason:
            item[_REASON_ATTR] = {"S": reason}
        if exited_at is not None:
            item[_EXITED_AT_ATTR] = {"S": instant_to_iso(exited_at)}
        self._client.put_item(TableName=self._table_name, Item=item)

    def record_timed_out_if_absent(self, scope_id: str) -> bool:
        """补写判为超时的未知退出（不带退出码与退出时刻，带 `timed_out`），只在这个 scope 还没有退出记录时写入：PutItem 带
        `attribute_not_exists` 条件，「没有」的判断与写入是同一次条件写。条件不成立（退出记录已在）时不报错、返回 False；写成返回 True。
        云端超时处置找不到 task 时直接调它（不经 `reconcile.EventLog` 协议，推进步骤不补写）：观察者恰在超时处置查过之后、写入之前落下
        真实的退出记录时，补写不成立，观察到的退出不被盖掉（ADR 0034「job timeout」节「`timed_out` 归因链」）。写成时写下的是整条，
        与 `record_exit` 同属整条换新；已有条目时不改它。"""
        try:
            self._client.put_item(
                TableName=self._table_name,
                Item={**self._exit_key(scope_id), ITEM_TYPE_ATTR: {"S": EXIT_ITEM_TYPE}, _TIMED_OUT_ATTR: {"BOOL": True}},
                ConditionExpression="attribute_not_exists(#pk)",
                ExpressionAttributeNames={"#pk": PK_ATTR},
            )
        except self._client.exceptions.ConditionalCheckFailedException:
            return False
        return True

    def _exit_key(self, scope_id: str) -> dict:
        """这个 scope 的退出键（原始形态）。"""
        return {PK_ATTR: {"S": events_pk(self._run_id, scope_id)}, SK_ATTR: {"N": str(EXIT_SK)}}


# ---- 原始形态的解码 ----


def _type_tag(value: object) -> str | None:
    """一个属性的原始取值（`{类型标记: 内容}`）上的类型标记。不是只带一个已知标记的映射，或 S、N 的内容不是字符串时为 None：低层
    client 不会交出这样的取值，这一支只为解码写成全函数。"""
    if not isinstance(value, Mapping) or len(value) != 1:
        return None
    [(tag, content)] = value.items()
    if tag not in _TYPE_TAGS or (tag in ("S", "N") and not isinstance(content, str)):
        return None
    return tag


def _number(value: object) -> Decimal | None:
    """类型为 N 的属性按值解成有限的十进制数，别的类型与解不出的为 None。按值判、不按字面：真实的 DynamoDB 存储时规范化数值
    （`1.0` 存成 `1`），替身不规范化；事件行 JSON 里「整数」按字面的定义（ADR 0024「事件的读法」条）不适用于这里。"""
    if _type_tag(value) != "N":
        return None
    try:
        number = Decimal(value["N"])
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _integral(number: Decimal | None) -> int | None:
    """有限的十进制数取值是整数时给出这个整数（`1E+2`、`100.0` 都是 100），否则为 None。按精确的十进制值判，通过之后才转成 int。"""
    if number is None or number != number.to_integral_value():
        return None
    return int(number)


def _positive_int(value: object, upper: int, *, inclusive: bool) -> int | None:
    """类型为 N、取值是不超过（inclusive 为假时小于）upper 的正整数时给出这个整数，否则为 None。范围与是否整数都按精确的十进制值判，
    全部通过之后才转成 int。"""
    number = _number(value)
    if number is None or number <= 0 or (number > upper if inclusive else number >= upper):
        return None
    return _integral(number)


def _actual(value: object) -> str:
    """违约句的后半句：实际的类型标记，不回显取值。"""
    tag = _type_tag(value)
    return "实际为无法识别的类型" if tag is None else f"实际类型为 {tag}"


def _bad_attr(item: Mapping, name: str, rule: str) -> EventProtocolViolation:
    """条目形态的违约句（ADR 0024「条目形态」条）：哪一个属性、须合哪一条、实际的类型标记；缺席时写缺少这个属性。"""
    if name not in item:
        return EventProtocolViolation(f"事件条目缺少 {name} 属性")
    return EventProtocolViolation(f"事件条目的 {name} 属性须为{rule}，{_actual(item[name])}")


def _position(item: Mapping) -> int | None:
    """截断记录的位置：条目的序号，序号本身不合时为 None。"""
    return _positive_int(item.get(SK_ATTR), EXIT_SK, inclusive=False)


def _decode_worker_item(scope_id: str, item: Mapping) -> EventRecord:
    """一条 worker 条目（不在退出键上）解成 kind='event' 的记录。

    先核条目形态（ADR 0024「条目形态」条）：不带 item_type，再依次核 seq、body、expires_at，先遇到哪一项不合就报哪一项；之后把
    body 的文本交给 `wire.event_from_line`。条目形态一段是全函数，任何解不出都以 `EventProtocolViolation` 报出、不抛别的异常；事件行
    不合协议时 `event_from_line` 抛的也是它。"""
    if ITEM_TYPE_ATTR in item:
        raise EventProtocolViolation(f"事件条目不得带 {ITEM_TYPE_ATTR} 属性，{_actual(item[ITEM_TYPE_ATTR])}")
    seq = _position(item)
    if seq is None:
        raise _bad_attr(item, SK_ATTR, _SEQ_RULE)
    body = item.get(BODY_ATTR)
    if _type_tag(body) != "S":
        raise _bad_attr(item, BODY_ATTR, "字符串")
    expires_at = _positive_int(item.get(EXPIRES_AT_ATTR), _MAX_EXPIRES_AT, inclusive=True)
    if expires_at is None:
        raise _bad_attr(item, EXPIRES_AT_ATTR, _EXPIRES_AT_RULE)
    return EventRecord(scope_id=scope_id, kind="event", seq=seq, event=event_from_line(body["S"]),
                       emit_ts=DdbEventLog._emit_ts(expires_at))


def _exit_record(scope_id: str, item: Mapping) -> EventRecord:
    """退出键上的条目按原始形态解成退出记录：exit_code 是 N、按十进制的整数值读（与 seq、expires_at 同一种判法，存储规范化数值的写法
    不影响取值；缺席为未知），timed_out 是 BOOL（缺席为假），reason 与 exited_at 是 S。退出条目由平台写，解不出时按产品缺陷抛出（退出码
    不是整数时为 ValueError），都不是 `EventProtocolViolation`，不在截断规则之内（见模块头「读端截断」段）。"""
    ec = item.get(EXIT_CODE_ATTR)
    exit_code = None if ec is None else _integral(_number(ec))
    if ec is not None and exit_code is None:
        raise ValueError(f"退出记录的 {EXIT_CODE_ATTR} 属性须为整数，{_actual(ec)}")
    timed_out = item.get(_TIMED_OUT_ATTR)
    reason = item.get(_REASON_ATTR)
    at = item.get(_EXITED_AT_ATTR)
    return EventRecord(
        scope_id=scope_id, kind="exit",
        exited=TaskExited(scope_id=scope_id,
                          exit_code=exit_code,
                          timed_out=timed_out["BOOL"] if timed_out is not None else False,
                          reason=reason["S"] if reason is not None else None,
                          exited_at=instant_from_iso(at["S"]) if at is not None else None),
    )
