"""EventSink 单测（Nova，ADR 0024「I/O 边缘可注入接口」）：subprocess 态写 EVENTS_FD fd + 回落 + 保序 + 中文。

这三条 fd 逻辑此前内联在 run_scope、无测试覆盖（绿≠对：EVENTS_FD 回落/ensure_ascii/每条 flush 保序都没被测）。
不连真 AWS、不起子进程。
"""
import io
import os
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

from gherkai_worker_novaact.lib import event_sink
from gherkai_worker_novaact.lib.event_sink import EventSink

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "cli" / "tests"))
from _exits import CallExit, Raised, call_exit, json_doc, json_lines, outcome, typed  # noqa: E402

# DDB 态的条目带 expires_at（写入时刻加 7 天）：用例把 event_sink 读的钟停在这一刻
_WRITTEN_AT = 1_767_225_600.25
_EXPIRES_AT = 1_767_830_400


def _unused_log(msg: str) -> None:
    """这些用例的说明都在上限之内，sink 不该写日志；写了即失败（截断与日志的用例在 test_event_bounds.py）。"""
    raise AssertionError(f"意外的日志：{msg}")


def _emit_from_env(*events: dict) -> None:
    """按此刻的环境建 sink（`EventSink.from_env`）、依次发出 events：用例经 `call_exit` 调它，建 sink 与发出事件期间两条标准流上写出的
    全部文字都在出口里；回落到标准输出的几条用例的 sink 在执行期间才取标准输出。"""
    sink = EventSink.from_env(log=_unused_log)
    for event in events:
        sink.emit(event)


def _recorded(fake: MagicMock) -> list[tuple[str, tuple, dict]]:
    """替身记下的调用，每个写成 (名字, 位置参数, 关键字参数) 的元组：mock 的调用记录按普通相等比，交给 typed 之后参数里的整数与浮点数
    才分得开。"""
    return [(name, args, kwargs) for name, args, kwargs in fake.mock_calls]


# 事件描述符态的几条：事件只写进 EVENTS_FD 指的文件，两条标准流上一个字也没有（三通道分离，ADR 0024）
def test_emit_writes_jsonline_to_injected_fd(tmp_path, monkeypatch):
    # subprocess 态：EVENTS_FD 指向一个真 fd，emit 写 JSON Lines 到它。
    f = tmp_path / "events.jsonl"
    fd = os.open(str(f), os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
    monkeypatch.setenv("EVENTS_FD", str(fd))
    got = call_exit(_emit_from_env, {"type": "scope_started", "scopeId": "s:0"}, {"type": "scope_done", "scopeId": "s:0"})
    # 读回：两行、各是一个事件、顺序保持（每条 flush）
    assert (got, f.read_bytes().decode("utf-8")) == (CallExit(None, "", ""), '{"type": "scope_started", "scopeId": "s:0"}\n'
                                                                             '{"type": "scope_done", "scopeId": "s:0"}\n')


def test_emit_preserves_chinese_ensure_ascii_false(tmp_path, monkeypatch):
    # ensure_ascii=False 保中文（与旧内联 emit 逐字节一致）——若漏设会写成 \uXXXX。
    f = tmp_path / "ev.jsonl"
    fd = os.open(str(f), os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
    monkeypatch.setenv("EVENTS_FD", str(fd))
    got = call_exit(_emit_from_env, {"message": "断言未过"})
    assert (got, f.read_bytes().decode("utf-8")) == (CallExit(None, "", ""), '{"message": "断言未过"}\n')   # 原样中文、没被转义


def test_emit_masks_tunnel_credentials_in_serialized_line(tmp_path, monkeypatch):
    # 隧道凭据不出 worker（ADR 0035 决策 5）：确定性 step 的失败消息带 page.url()，写出的整行里 userinfo 已换成 ***，仍是一条合法 JSON。
    f = tmp_path / "ev.jsonl"
    fd = os.open(str(f), os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
    monkeypatch.setenv("EVENTS_FD", str(fd))
    got = call_exit(_emit_from_env, {"type": "step_done", "status": "failed", "message": "页面停在 https://u1:p1@h.example/ 未跳转"})
    assert (got, f.read_bytes().decode("utf-8")) == (
        CallExit(None, "", ""), '{"type": "step_done", "status": "failed", "message": "页面停在 https://***@h.example/ 未跳转"}\n')


def test_from_env_falls_back_to_stdout_when_no_events_fd(monkeypatch):
    # 无 EVENTS_FD（手动直接运行）→ 回落 stdout，便于调试。
    monkeypatch.delenv("EVENTS_FD", raising=False)
    assert call_exit(_emit_from_env, {"type": "scope_started"}) == CallExit(None, '{"type": "scope_started"}\n', "")


def test_from_env_falls_back_to_stdout_on_invalid_events_fd(monkeypatch):
    # EVENTS_FD 非法（int() 失败，ValueError 分支）→ 回落 stdout（既有 try/except 兜底，别崩）。
    monkeypatch.setenv("EVENTS_FD", "not-a-number")
    assert call_exit(_emit_from_env, {"type": "scope_done"}) == CallExit(None, '{"type": "scope_done"}\n', "")


def test_from_env_falls_back_to_stdout_on_bad_fd_number(monkeypatch):
    # EVENTS_FD 是合法整数但非法 fd（fdopen 抛 OSError 分支——区别于上面的 int() ValueError）→ 同样回落 stdout。
    monkeypatch.setenv("EVENTS_FD", "999999")  # 数字合法、但该 fd 未打开 → os.fdopen 抛 OSError
    assert call_exit(_emit_from_env, {"type": "scope_done"}) == CallExit(None, '{"type": "scope_done"}\n', "")


def test_ddb_state_putitem(monkeypatch):
    # DDB 态（Fargate 化，ADR 0024）：注入 EVENTS_DDB_TABLE+RUN_ID+SCOPE_ID 后，每次 emit 执行一次
    # `PutItem(PK=run_id#scope_id, SK=自增 seq, body=json line)`。mock DDB Table（MagicMock，不加 moto 依赖——对称 test_artifact_upload.py 惯例）。
    monkeypatch.setenv("EVENTS_DDB_TABLE", "ev")
    monkeypatch.setenv("RUN_ID", "run-1")
    monkeypatch.setenv("SCOPE_ID", "browse")
    monkeypatch.setattr(event_sink, "time", types.SimpleNamespace(time=lambda: _WRITTEN_AT))
    sink = EventSink.from_env(log=_unused_log)
    fake_table = MagicMock()
    sink._client = fake_table  # 绕惰性 _ddb() 建真 client
    emitted = [call_exit(sink.emit, {"type": "scope_started", "scopeId": "browse"}),
               call_exit(sink.emit, {"type": "scope_done", "scopeId": "browse"})]
    # 两条、PK 为 run_id#scope_id、SK 依次为 1 与 2、body 是原样 JSON 行，expires_at 是写入时刻加 7 天的整秒（DDB TTL，ADR 0033）；
    # 两条标准流上什么也没写
    assert typed((emitted, _recorded(fake_table))) == ([CallExit(None, "", ""), CallExit(None, "", "")], [
        ("put_item", (), {"Item": {"pk": "run-1#browse", "seq": 1, "body": '{"type": "scope_started", "scopeId": "browse"}',
                                   "expires_at": _EXPIRES_AT}}),
        ("put_item", (), {"Item": {"pk": "run-1#browse", "seq": 2, "body": '{"type": "scope_done", "scopeId": "browse"}',
                                   "expires_at": _EXPIRES_AT}}),
    ])


_STEP_DONE = {"type": "step_done", "scenarioId": "s:0", "stepIndex": 0, "status": "failed", "votes": {"yes": 1, "total": 3},
              "errorType": "assertion_failed", "message": "断言未过"}


def test_ddb_state_items_read_back_whole_from_the_events_table(monkeypatch):
    """DDB 态写下的 events 条目读回整份（ADR 0037 决策 7「机械护栏（暂不做）」的前提；条目形态归 worker 协议版本管，ADR 0024「DynamoDB
    作 events-out 传输」节「条目形态」条）：经 moto 上的真实 put_item 写进表、按键读回的全部属性与逐项写出的字面量相等，body 是事件的
    JSON 行，expires_at 是写入时刻加 7 天的整秒。写入时刻取自替换掉的时钟。"""
    import boto3
    from moto import mock_aws

    for name, value in (("AWS_ACCESS_KEY_ID", "testing"), ("AWS_SECRET_ACCESS_KEY", "testing"), ("AWS_REGION", "us-east-1"),
                        ("EVENTS_DDB_TABLE", "ev"), ("RUN_ID", "run-1"), ("SCOPE_ID", "browse")):
        monkeypatch.setenv(name, value)
    for name in ("AWS_SESSION_TOKEN", "AWS_PROFILE", "AWS_ENDPOINT_URL", "EVENTS_FD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(event_sink, "time", types.SimpleNamespace(time=lambda: _WRITTEN_AT))
    with mock_aws():
        table = boto3.resource("dynamodb", region_name="us-east-1").create_table(
            TableName="ev", KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "seq", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}, {"AttributeName": "seq", "AttributeType": "N"}],
            BillingMode="PAY_PER_REQUEST")
        got = call_exit(_emit_from_env, {"type": "scope_started", "scopeId": "browse"}, _STEP_DONE)
        items = [table.get_item(Key={"pk": "run-1#browse", "seq": seq}, ConsistentRead=True)["Item"] for seq in (1, 2)]
    # 两条标准流上什么也没写
    assert (got, [{**item, "body": json_doc(item["body"], end="")} for item in items]) == (CallExit(None, "", ""), [
        {"pk": "run-1#browse", "seq": 1, "body": {"type": "scope_started", "scopeId": "browse"}, "expires_at": _EXPIRES_AT},
        {"pk": "run-1#browse", "seq": 2, "body": _STEP_DONE, "expires_at": _EXPIRES_AT},
    ])


def test_fd_state_lines_read_back_whole(tmp_path, monkeypatch):
    """fd 态写出的事件行读回整份：每条事件恰是一行以换行结尾的 JSON，内容与写出的事件相等。"""
    f = tmp_path / "events.jsonl"
    fd = os.open(str(f), os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
    monkeypatch.setenv("EVENTS_FD", str(fd))
    got = call_exit(_emit_from_env, {"type": "scope_started", "scopeId": "browse"}, _STEP_DONE)
    # 两条标准流上什么也没写
    assert (got, json_lines(f.read_bytes().decode("utf-8"))) == (CallExit(None, "", ""), [{"type": "scope_started", "scopeId": "browse"},
                                                                                          _STEP_DONE])


def test_ddb_state_binds_target_table_name(monkeypatch):
    # env→目标表接线（对称 Midscene event-sink.test.ts 断言 TableName=='ev'）：EVENTS_DDB_TABLE 必须真被用作
    # .Table(name) 的目标。上一条测试绕过了 _ddb()（直塞 _client），故表名接线无覆盖——若 _ddb() 绑错表名/读错
    # env 仍会绿、只有真实运行时才暴露。这里 mock boto3.resource 让真 _ddb() 执行一遍、断言 .Table 以 "ev" 调用。
    import boto3

    monkeypatch.setenv("EVENTS_DDB_TABLE", "ev")
    monkeypatch.setenv("RUN_ID", "run-1")
    monkeypatch.setenv("SCOPE_ID", "browse")
    monkeypatch.setattr(event_sink, "time", types.SimpleNamespace(time=lambda: _WRITTEN_AT))
    fake_resource = MagicMock()
    monkeypatch.setattr(boto3, "resource", lambda *a, **kw: fake_resource)
    got = call_exit(_emit_from_env, {"type": "scope_started", "scopeId": "browse"})  # 走真 _ddb()：boto3.resource(...).Table("ev")
    # env 名确实绑成目标表，事件写进的是这张表；两条标准流上什么也没写
    assert typed((got, _recorded(fake_resource))) == (CallExit(None, "", ""), [
        ("Table", ("ev",), {}),
        ("Table().put_item", (), {"Item": {"pk": "run-1#browse", "seq": 1, "body": '{"type": "scope_started", "scopeId": "browse"}',
                                           "expires_at": _EXPIRES_AT}}),
    ])


def test_empty_ddb_table_treated_as_unset(monkeypatch):
    # 空串 EVENTS_DDB_TABLE 当「未注入」（or None）→ 走 fd/stdout、不误进 DDB 态：不抛、事件写到标准输出。
    monkeypatch.setenv("EVENTS_DDB_TABLE", "")
    monkeypatch.delenv("EVENTS_FD", raising=False)
    assert call_exit(_emit_from_env, {"type": "scope_started"}) == CallExit(None, '{"type": "scope_started"}\n', "")


def test_emit_flushes_each_event():
    # 每条 flush（ADR 0024 顺序不变量）：用可观察 flush 的假流验证 emit 后立即 flush。
    flushed = []
    fake = io.StringIO()
    fake.flush = lambda: flushed.append(fake.getvalue())  # type: ignore[method-assign]
    sink = EventSink(out=fake, log=_unused_log)
    emitted = [call_exit(sink.emit, {"type": "step_started"}), call_exit(sink.emit, {"type": "step_done"})]
    # 两次 emit 各 flush 一次（不攒 buffer）：每次 flush 时流里恰是至此写出的各行；两条标准流上什么也没写
    assert (emitted, flushed) == ([CallExit(None, "", ""), CallExit(None, "", "")],
                                  ['{"type": "step_started"}\n', '{"type": "step_started"}\n{"type": "step_done"}\n'])


def test_ddb_mode_missing_run_or_scope_id_fails_loud(monkeypatch):
    """DDB 态缺 RUN_ID/SCOPE_ID → 装配错误 fail-loud(否则事件静默写进 "None#None" 假 PK,run 永不收敛)。这是只有起 worker 的一方装配错了
    才会遇到的契约型异常，说明里点名两个环境变量与各自读到的值（没有设时是 None）。"""
    monkeypatch.setenv("EVENTS_DDB_TABLE", "t")
    monkeypatch.delenv("RUN_ID", raising=False)
    monkeypatch.setenv("SCOPE_ID", "s1")
    without_run_id = outcome(EventSink.from_env, log=_unused_log)
    monkeypatch.setenv("RUN_ID", "r1")
    monkeypatch.delenv("SCOPE_ID", raising=False)
    assert (without_run_id, outcome(EventSink.from_env, log=_unused_log)) == (
        Raised(ValueError, "已注入 EVENTS_DDB_TABLE 但缺 RUN_ID/SCOPE_ID：事件写不到本次运行名下（起 worker 的一方须同时注入三者；"
                           "RUN_ID=None SCOPE_ID='s1'）"),
        Raised(ValueError, "已注入 EVENTS_DDB_TABLE 但缺 RUN_ID/SCOPE_ID：事件写不到本次运行名下（起 worker 的一方须同时注入三者；"
                           "RUN_ID='r1' SCOPE_ID=None）"))
