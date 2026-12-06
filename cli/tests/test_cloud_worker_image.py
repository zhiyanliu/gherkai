"""云端 submit 与 doctor --backend cloud 核所选镜像：协议版本与能力（ADR 0038「运行时与 preflight」协议版本与能力两项，ADR 0037 决策 7
「各入口比什么」云端 submit 另比三项一行与 doctor 一段云端一条、「说明的要点」表，ADR 0041 决策四 `backend` 一条，ADR 0048 决策 4，
ADR 0051 决策 13「能力与拒绝点」）。

变体解析与开头读数据版本的两步换成替身（`test_backend_cloud._patch_cloud_handles`、`_backend_data_versions`），判断与说明照常经生产代码。
「写任何记录、起隧道、上传安装包之前」在这几处调用边界上断言零次：建云端存储（建 run 写提交记录经它）、补全运行定义（读设备项目参数与
上传安装包都在其中）、上传安装包本身、启动持有隧道的后台进程。说明逐字写在用例里。
"""
from __future__ import annotations

import json
import time
from dataclasses import replace
from pathlib import Path

import pytest

from gherkai_cli import __main__ as m
from gherkai_core.data_versions import DATA_VERSIONS_MUST_MATCH
from gherkai_core.wire import WORKER_PROTOCOL_VERSION
from gherkai_runtime import compose
from gherkai_runtime import data_versions as _dv
from gherkai_runtime import names as _names

from _backend_data_versions import stub_backend_data_versions
from _exits import spawns
from test_backend_cloud import (ORIGIN, STUB_VARIANT_CAPABILITIES, STUB_VARIANT_PUSHED_AT, _install_fake_tunnel,
                                _patch_cloud_handles)
from test_main import _cloud_backend_ok, _fake_locator, _stub_device_farm, _stub_stop_timeout

P = WORKER_PROTOCOL_VERSION
FIXED = "数据版本相同的两方才能一起使用。"
# 记录里的推送时刻（带微秒与东八区的偏移）与说明里它的写法：换算到本机时区、写到秒，与 list-workers 的推送时间一列相同。东八区与记录里
# 的偏移相同，写出的就是记录里的 08:09:14；UTC 下是 00:09:14。两个时区各执行一组：只换算到 UTC、照记录里的偏移不换算或固定加八小时的
# 写法，总有一组对不上
PUSHED = STUB_VARIANT_PUSHED_AT
assert PUSHED == "2026-09-08T08:09:14.961520+08:00"
PUSHED_SHOWN = {"Asia/Shanghai": "2026-09-08 08:09:14", "UTC": "2026-09-08 00:09:14"}
ZONES = ["Asia/Shanghai", "UTC"]


@pytest.fixture
def local_zone(request):
    """本机时区固定为参数给出的时区（`TZ` 加 `time.tzset`，间接参数化），结束时复原。"""
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("TZ", request.param)
        time.tzset()
        yield request.param
    time.tzset()


DESKTOP = 'Feature: demo\n  Scenario: s\n    When "做点啥"\n'
ANDROID = '@device:android\nFeature: F\n  Scenario: a\n    When "做事"\n'
TWO_ENGINES = ('Feature: two\n  Scenario: n\n    When "做点啥"\n\n'
               '  @engine:midscene\n  Scenario: m\n    When "做点啥"\n')


def _feature(tmp_path: Path, text: str) -> str:
    path = tmp_path / "f.feature"
    path.write_text(text, encoding="utf-8")
    return str(path)


def _argv(tmp_path: Path, text: str = DESKTOP, *extra: str) -> list[str]:
    return ["submit", _feature(tmp_path, text), "--backend", "cloud", "--prefix", "stage-", "--region", "us-east-1", *extra]


def _records(monkeypatch, **per_engine) -> None:
    """变体解析给出的各引擎记录：在 `_patch_cloud_handles` 的假记录上按引擎改字段（`worker_protocol_version`、`capabilities`、`pushed_at`）。"""
    resolve = compose.resolve_worker_variant
    monkeypatch.setattr(compose, "resolve_worker_variant", lambda **kw: {
        e: replace(r, **per_engine.get(e, {})) for e, r in resolve(**kw).items()})


def _caps(engine: str, **changes) -> dict:
    """合约定的能力对象，按 `changes` 改键；值为 None 的键删去。"""
    caps = {"engine": engine, **STUB_VARIANT_CAPABILITIES, **changes}
    return {k: v for k, v in caps.items() if v is not None}


def _boundaries(monkeypatch) -> dict:
    """写记录、补全运行定义、上传安装包三处调用边界：被调用即记下并失败（之后的一步本来就不该发生）。起进程（后台进程）在 `_submit`
    里由 `spawns(refuse=…)` 记下并拒绝，记进 "spawned" 一项。"""
    from gherkai_runtime import app_upload

    calls: dict = {"stores": [], "complete": [], "upload": []}

    def forbid(name):
        def call(*a, **k):
            calls[name].append((a, k))
            raise AssertionError(f"核所选镜像没有通过时不该走到这一步：{name}")
        return call

    monkeypatch.setattr(compose, "build_cloud_stores", forbid("stores"))
    monkeypatch.setattr(m, "_complete_cloud_definition", forbid("complete"))
    monkeypatch.setattr(app_upload, "ensure_app_object", forbid("upload"))
    return calls


def _no_side_effects(calls: dict, record: list) -> None:
    assert calls == {"stores": [], "complete": [], "upload": [], "spawned": []}
    assert record == []   # 假的存储句柄一个都没有建，没有任何写


def _submit(tmp_path, monkeypatch, capsys, *, records: dict, text: str = DESKTOP, extra: tuple = (),
            reads: list | None = None):
    """在替身上执行一次云端 submit，返回（退出码，标准输出，标准错误，假句柄的调用记录，边界调用）。`records` 是按引擎对变体解析给出的
    记录要改的字段（见 `_records`）。"""
    record: list = []
    _patch_cloud_handles(monkeypatch, record)
    _records(monkeypatch, **records)
    if reads is not None:
        stub_backend_data_versions(monkeypatch, reads=reads)
    calls = _boundaries(monkeypatch)
    with spawns(refuse="核所选镜像没有通过时不该起进程") as calls["spawned"]:
        rc = m.main(_argv(tmp_path, text, *extra))
    cap = capsys.readouterr()
    return rc, cap.out, cap.err, record, calls


# ---- 镜像的 worker 协议版本与后端不同 ----

@pytest.mark.parametrize("local_zone", ZONES, indirect=True)
def test_submit_refuses_an_image_whose_protocol_differs_from_the_backend_before_writing_anything(tmp_path, monkeypatch,
                                                                                                  capsys, local_zone):
    """记录里的协议版本与命令开头那一次读到的后端值不同：退出码 2，标准输出为空；说明点名变体与引擎、两边的值、另读一次的后端发行版本
    与这个镜像推送的时刻，末尾「没有写下任何记录。」与固定话；没有打印解析到的 variant 与 digest（通过才打印），数据版本参数只读一次。"""
    overrides = dict(novaact={"worker_protocol_version": P + 1})
    reads: list = []
    rc, out, err, record, calls = _submit(tmp_path, monkeypatch, capsys, records=overrides, reads=reads)
    assert rc == 2 and out == ""
    assert err == ("plan: 1 job(s)  (default_engine=novaact)\n"
                   f"变体 base 在 novaact 上的镜像的 worker 协议版本是 {P + 1}，后端记下的是 {P}"
                   f"（后端记下的发行版本：1.5.0；这个镜像推送于 {PUSHED_SHOWN[local_zone]}）。没有写下任何记录。{FIXED}\n")
    assert FIXED == DATA_VERSIONS_MUST_MATCH
    assert reads == [("data-versions", "stage-", "us-east-1", None), ("version", "stage-", "us-east-1", None)]
    _no_side_effects(calls, record)


@pytest.mark.parametrize("local_zone", ZONES, indirect=True)
def test_submit_compares_the_image_with_the_backend_value_read_at_the_start_not_the_constant(tmp_path, monkeypatch,
                                                                                               capsys, local_zone):
    """本 CLI 与后端记下的协议版本都是一个与 core 的常量不同的值：镜像记下的是常量时被拒，说明里后端一侧是读到的那个值；镜像记下的是
    读到的值时照常提交。"""
    ours = {**_dv.local_data_versions(), _names.WORKER_PROTOCOL_FIELD: P + 5}
    monkeypatch.setattr(_dv, "local_data_versions", lambda: dict(ours))
    record: list = []
    _patch_cloud_handles(monkeypatch, record)
    stub_backend_data_versions(monkeypatch, values=ours)
    calls = _boundaries(monkeypatch)
    with spawns(refuse="核所选镜像没有通过时不该起进程") as calls["spawned"]:
        assert m.main(_argv(tmp_path)) == 2
    err = capsys.readouterr().err
    assert err.splitlines()[-1] == (f"变体 base 在 novaact 上的镜像的 worker 协议版本是 {P}，后端记下的是 {P + 5}"
                                    f"（后端记下的发行版本：1.5.0；这个镜像推送于 {PUSHED_SHOWN[local_zone]}）。没有写下任何记录。"
                                    f"{FIXED}")
    _no_side_effects(calls, record)


@pytest.mark.parametrize("local_zone", ZONES, indirect=True)
def test_submit_with_two_engines_gives_one_line_per_mismatched_engine_and_the_fixed_phrase_once(tmp_path, monkeypatch,
                                                                                                  capsys, local_zone):
    """两个用到的引擎的镜像都与后端不同：每个引擎一行（按引擎名排序），「没有写下任何记录。」与固定话只在最后一行末尾出现一次；不在第一个
    被拒的引擎处停下。没有记下推送时刻的记录照实说。"""
    overrides = dict(novaact={"worker_protocol_version": P + 1},
             midscene={"worker_protocol_version": P + 2, "pushed_at": None})
    rc, out, err, record, calls = _submit(tmp_path, monkeypatch, capsys, records=overrides, text=TWO_ENGINES)
    assert rc == 2 and out == ""
    assert err == ("plan: 2 job(s)  (default_engine=novaact)\n"
                   f"变体 base 在 midscene 上的镜像的 worker 协议版本是 {P + 2}，后端记下的是 {P}"
                   "（后端记下的发行版本：1.5.0；没有记下这个镜像的推送时刻）。\n"
                   f"变体 base 在 novaact 上的镜像的 worker 协议版本是 {P + 1}，后端记下的是 {P}"
                   f"（后端记下的发行版本：1.5.0；这个镜像推送于 {PUSHED_SHOWN[local_zone]}）。没有写下任何记录。{FIXED}\n")
    _no_side_effects(calls, record)


# 记录里的推送时刻与说明里那一段（东八区下，UTC 下）：带时区的时刻换算到本机时区、写到秒；没有记下（null、空串、只含空白）照实说；
# 不是带时区的时刻、或换算之后越出可表示范围的串原样引出，不换算，其中的换行与控制字符写成转义，说明仍是一行。与 list-workers 的推送
# 时间一列同一条规则（deploy_aws 的 test_workers 核那一侧）
_EDGE = "9999-12-31T23:59:59+00:00"   # 换算到东八区之后越出可表示的范围，在 UTC 下换算得出
PUSH_TIME_CLAUSES = [
    pytest.param("2026-09-29T07:09:59.999999+00:00", "这个镜像推送于 2026-09-29 15:09:59", "这个镜像推送于 2026-09-29 07:09:59",
                 id="instant"),
    pytest.param(_EDGE, f"记下的这个镜像的推送时刻是「{_EDGE}」", "这个镜像推送于 9999-12-31 23:59:59", id="out_of_range_in_east8"),
    pytest.param(None, "没有记下这个镜像的推送时刻", "没有记下这个镜像的推送时刻", id="null"),
    pytest.param("", "没有记下这个镜像的推送时刻", "没有记下这个镜像的推送时刻", id="empty"),
    pytest.param("   ", "没有记下这个镜像的推送时刻", "没有记下这个镜像的推送时刻", id="blank"),
    pytest.param("\t\u3000", "没有记下这个镜像的推送时刻", "没有记下这个镜像的推送时刻", id="blank_tab_and_ideographic_space"),
    pytest.param("2026-09-29T07:09:14", "记下的这个镜像的推送时刻是「2026-09-29T07:09:14」",
                 "记下的这个镜像的推送时刻是「2026-09-29T07:09:14」", id="naive"),
    pytest.param("昨天", "记下的这个镜像的推送时刻是「昨天」", "记下的这个镜像的推送时刻是「昨天」", id="not_an_instant"),
    pytest.param("a\nb\x1b[2J", "记下的这个镜像的推送时刻是「a\\nb\\x1b[2J」", "记下的这个镜像的推送时刻是「a\\nb\\x1b[2J」",
                 id="control_characters"),
]


@pytest.mark.parametrize("local_zone", ZONES, indirect=True)
@pytest.mark.parametrize("pushed_at, east8, utc", PUSH_TIME_CLAUSES)
def test_submit_states_the_push_time_in_the_local_zone_or_as_recorded(tmp_path, monkeypatch, capsys, local_zone, pushed_at,
                                                                        east8, utc):
    """镜像的协议版本与后端不同：说明里推送时刻那一段按记录陈述（换算到本机时区、没有记下、原样引出三种），整份标准错误与样例逐字
    相同（只陈述事实，不标时区，没有多出的行）；标准输出为空。"""
    clause = east8 if local_zone == "Asia/Shanghai" else utc
    overrides = dict(novaact={"worker_protocol_version": P + 1, "pushed_at": pushed_at})
    rc, out, err, record, calls = _submit(tmp_path, monkeypatch, capsys, records=overrides)
    assert rc == 2 and out == ""
    assert err == ("plan: 1 job(s)  (default_engine=novaact)\n"
                   f"变体 base 在 novaact 上的镜像的 worker 协议版本是 {P + 1}，后端记下的是 {P}"
                   f"（后端记下的发行版本：1.5.0；{clause}）。没有写下任何记录。{FIXED}\n")
    _no_side_effects(calls, record)


@pytest.mark.parametrize("local_zone", ZONES, indirect=True)
def test_submit_reports_only_the_protocol_line_while_any_used_engine_differs(tmp_path, monkeypatch, capsys, local_zone):
    """一个引擎的镜像协议版本不同、另一个引擎的记录里能力对象不合约定：只报协议版本那一行（能力两项以协议版本都相同为前提）；协议版本
    不同的那个引擎的能力对象不解读，即使它也不合约定。"""
    overrides = dict(novaact={"worker_protocol_version": P + 1, "capabilities": {"engine": "novaact"}},
             midscene={"capabilities": _caps("midscene", session_warmup="yes")})
    rc, out, err, record, calls = _submit(tmp_path, monkeypatch, capsys, records=overrides, text=TWO_ENGINES)
    assert rc == 2 and out == ""
    assert err.splitlines()[1:] == [
        f"变体 base 在 novaact 上的镜像的 worker 协议版本是 {P + 1}，后端记下的是 {P}"
        f"（后端记下的发行版本：1.5.0；这个镜像推送于 {PUSHED_SHOWN[local_zone]}）。没有写下任何记录。{FIXED}"]
    _no_side_effects(calls, record)


# ---- 记录里的能力对象不合本 CLI 的约定 ----

def test_submit_refuses_a_record_whose_capabilities_break_the_contract_without_the_fixed_phrase(tmp_path, monkeypatch,
                                                                                                  capsys):
    """协议版本相同而记录里的能力对象不合约定：退出码 2；说明点名这个变体在这个引擎上的记录与参数路径、本机的发行版本与 worker 协议版本、
    不合的那一项，句末「没有写下任何记录。」；不是数据版本不合，不加固定话，也不另读版本戳。"""
    monkeypatch.setattr(m, "_installed_version", lambda: "1.7.0")
    overrides = dict(novaact={"capabilities": _caps("novaact", session_warmup="yes")})
    reads: list = []
    rc, out, err, record, calls = _submit(tmp_path, monkeypatch, capsys, records=overrides, reads=reads)
    assert rc == 2 and out == ""
    assert err == ("plan: 1 job(s)  (default_engine=novaact)\n"
                   "变体 base 在 novaact 上的对应关系记录（/stage-backend/worker-variant/novaact/base）里的能力不合本机 gherkai 1.7.0 的 "
                   f"worker 协议版本 {P} 的约定：session_warmup（是否支持会话预热）不是布尔值。没有写下任何记录。\n")
    assert [r[0] for r in reads] == ["data-versions"]
    _no_side_effects(calls, record)


def test_submit_lists_every_broken_item_and_checks_every_engine(tmp_path, monkeypatch, capsys):
    """记录里写的引擎不是记录所在的引擎、又缺 targets：两项都列出；另一个引擎的记录也不合约定，同样各给一句，不在第一个被拒的引擎处
    停下。取不到本机发行版本时写「未知」。"""
    monkeypatch.setattr(m, "_installed_version", lambda: None)
    overrides = dict(novaact={"capabilities": {"engine": "midscene"}},
             midscene={"capabilities": _caps("midscene", targets=[{"device": "desktop"}])})
    rc, out, err, record, calls = _submit(tmp_path, monkeypatch, capsys, records=overrides, text=TWO_ENGINES)
    assert rc == 2 and out == ""
    assert err.splitlines()[1:] == [
        "变体 base 在 midscene 上的对应关系记录（/stage-backend/worker-variant/midscene/base）里的能力不合本机 gherkai 未知的 "
        f"worker 协议版本 {P} 的约定：targets（支持的测试目标）不合测试目标的约定。没有写下任何记录。",
        "变体 base 在 novaact 上的对应关系记录（/stage-backend/worker-variant/novaact/base）里的能力不合本机 gherkai 未知的 "
        f"worker 协议版本 {P} 的约定：engine（所属的引擎）写的是 midscene；缺 targets（支持的测试目标）。没有写下任何记录。"]
    _no_side_effects(calls, record)


# ---- 记录里的能力不满足这个 run：与本机执行前预检同一个判断 ----

def _android_device(monkeypatch) -> None:
    monkeypatch.setenv("GHERKAI_ANDROID_DEVICE_ARN", "arn:aws:devicefarm:us-west-2::device:D1")


def test_submit_refuses_a_target_the_variant_does_not_support(tmp_path, monkeypatch, capsys):
    """用到的测试目标不在记录的 targets 里：退出码 2；说明点名引擎与变体、它支持的目标，改法含换用引擎的两种写法与换用变体；不提发行版本、
    不加固定话。在补全运行定义之前：设备项目参数没有读、安装包没有上传。"""
    _android_device(monkeypatch)
    monkeypatch.setattr(m, "_installed_version", lambda: "1.7.0")
    overrides = dict(novaact={"capabilities": _caps("novaact", targets=[{"device": "desktop", "ui_kinds": ["web"]}])})
    rc, out, err, record, calls = _submit(tmp_path, monkeypatch, capsys, records=overrides, text=ANDROID)
    assert rc == 2 and out == ""
    feature = tmp_path / "f.feature"
    assert err.splitlines()[-1] == (
        f"场景 {feature}:3 所在的 scope 要求在 Android 网页上执行，但它使用的引擎 novaact 的变体 base 不支持这个目标（它支持：桌面网页）。"
        "请在这个 scope 的任一场景上加 @engine:<支持该目标的引擎>，或用 --default-engine 更改默认引擎，"
        "或用 --worker-variant 换用支持这个目标的变体。")
    assert FIXED not in err and "1.7.0" not in err
    _no_side_effects(calls, record)


def test_submit_refuses_a_job_budget_over_the_session_limit_of_the_variant(tmp_path, monkeypatch, capsys):
    """job 墙钟预算超过记录里该目标的会话上限：退出码 2；说明点名引擎与变体、两个秒数，改法含调低预算与换用变体。"""
    _android_device(monkeypatch)
    targets = [{"device": "desktop", "ui_kinds": ["web"]}, {"device": "android", "ui_kinds": ["web"], "max_session_s": 1000}]
    overrides = dict(novaact={"capabilities": _caps("novaact", targets=targets)})
    rc, out, err, record, calls = _submit(tmp_path, monkeypatch, capsys, records=overrides, text=ANDROID,
                                          extra=("--default-job-timeout", "1200"))
    assert rc == 2 and out == ""
    scope = f"{tmp_path / 'f.feature'}:3"   # 没标 @scope 的 scenario 以自己的编号（文件:行号）作 scope
    assert err.splitlines()[-1] == (
        f"scope '{scope}' 的 job 墙钟预算 1200 秒超过了引擎 novaact 的变体 base 在 Android 网页上的会话上限 1000 秒："
        "请调低这个 scope 的 @timeout 或 --default-job-timeout，或用 --worker-variant 换用会话上限更长的变体。")
    _no_side_effects(calls, record)


@pytest.mark.parametrize("warmup", [None, False], ids=["absent", "false"])
def test_submit_with_expose_local_refuses_a_variant_without_session_warmup_before_the_tunnel(tmp_path, monkeypatch, capsys,
                                                                                               warmup):
    """带 --expose-local 而记录不声明会话预热支持（键缺席或为假）：退出码 2，隧道没有起；说明点名引擎与变体、没有写下任何记录，改法是换用
    引擎或变体；不提发行版本、不加固定话。"""
    service = _install_fake_tunnel(monkeypatch)
    monkeypatch.setattr(m, "_installed_version", lambda: "1.7.0")
    overrides = dict(novaact={"capabilities": _caps("novaact", session_warmup=warmup)})
    rc, out, err, record, calls = _submit(tmp_path, monkeypatch, capsys, records=overrides,
                                          extra=("--expose-local", ORIGIN))
    assert rc == 2 and out == ""
    assert err.splitlines()[1:] == [
        "引擎 novaact 的变体 base 不支持本机应用测试需要的会话预热（--expose-local），没有写下任何记录。"
        "请换用支持它的引擎，或用 --worker-variant 换用支持它的变体。"]
    assert service.starts == []
    _no_side_effects(calls, record)


def test_submit_without_expose_local_does_not_require_session_warmup(tmp_path, monkeypatch, capsys):
    """不带 --expose-local 时不要求会话预热：记录不声明它照常提交，打印解析到的 variant 与 digest。"""
    _patch_cloud_handles(monkeypatch, [])
    _records(monkeypatch, novaact={"capabilities": _caps("novaact", session_warmup=None)})
    assert m.main(_argv(tmp_path)) == 0
    err = capsys.readouterr().err
    assert "novaact: variant base · digest " in err and "会话预热" not in err


def test_submit_reports_capability_refusals_of_every_engine(tmp_path, monkeypatch, capsys):
    """两个引擎各有不满足的一项（一个不支持会话预热，一个记录不合约定）：两句都给出，按引擎名排序。"""
    _install_fake_tunnel(monkeypatch)
    monkeypatch.setattr(m, "_installed_version", lambda: "1.7.0")
    overrides = dict(novaact={"capabilities": _caps("novaact", session_warmup=False)},
             midscene={"capabilities": _caps("midscene", session_warmup=1)})
    rc, out, err, record, calls = _submit(tmp_path, monkeypatch, capsys, records=overrides, text=TWO_ENGINES,
                                          extra=("--expose-local", ORIGIN))
    assert rc == 2 and out == ""
    assert err.splitlines()[1:] == [
        "变体 base 在 midscene 上的对应关系记录（/stage-backend/worker-variant/midscene/base）里的能力不合本机 gherkai 1.7.0 的 "
        f"worker 协议版本 {P} 的约定：session_warmup（是否支持会话预热）不是布尔值。没有写下任何记录。",
        "引擎 novaact 的变体 base 不支持本机应用测试需要的会话预热（--expose-local），没有写下任何记录。"
        "请换用支持它的引擎，或用 --worker-variant 换用支持它的变体。"]
    _no_side_effects(calls, record)


def test_cloud_submit_without_device_support_says_only_that_no_project_was_created(tmp_path, monkeypatch, capsys):
    """后端没有记下 Device Farm 项目：说明只陈述部署时没有建立项目（部署方没有权限时如此）与怎么办，不推断部署的发行版本。"""
    _android_device(monkeypatch)
    record: list = []
    _patch_cloud_handles(monkeypatch, record)
    monkeypatch.setattr(compose, "read_device_farm_project", lambda **kw: None)
    rc = m.main(_argv(tmp_path, ANDROID))
    cap = capsys.readouterr()
    assert (rc, cap.out, cap.err) == (2, "", (
        "plan: 1 job(s)  (default_engine=novaact)\n"
        "novaact: variant base · digest sha256:abababababab · revision "
        "arn:aws:ecs:us-east-1:111122223333:task-definition/gherkai-novaact-worker:7\n"
        "部署未启用设备支持：这个后端部署时没有建立 Device Farm 项目（部署方没有 Device Farm 权限时如此）。"
        "请部署方用有 Device Farm 权限的凭证重新执行 gherkai deploy --provider aws --prefix stage- --region us-east-1 …，"
        "再提交设备 scope。\n"))
    assert not any(r[:2] == ("ddb", "put_item") for r in record)


# ---- doctor --backend cloud 的默认变体逐引擎行 ----

def _doctor(capsys, expect_rc: int) -> tuple[dict, str]:
    assert m.main(["doctor", "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1", "--json"]) == expect_rc
    out = capsys.readouterr().out
    return {(c["section"], c["name"]): c for c in json.loads(out)["checks"]}, out


def _row(name: str, ok: bool, detail: str, *, required: bool = False) -> dict:
    return {"section": "backend", "name": name, "ok": ok, "required": required, "skipped": False, "detail": detail}


def _doctor_records(monkeypatch, **per_engine) -> None:
    """doctor 逐引擎解析得到的记录：协议版本与本 CLI 相同、能力对象合约定，按引擎改字段。"""
    def resolve(**kw):
        return {e: replace(compose.WorkerResolution(
            engine=e, variant=kw["variant"], revision_arn=f"arn:{e}:7", digest="sha256:0", worker_protocol_version=P,
            capabilities=_caps(e), pushed_at=PUSHED), **per_engine.get(e, {})) for e in kw["engines"]}
    monkeypatch.setattr(compose, "resolve_worker_variant", resolve)


@pytest.mark.parametrize("local_zone", ZONES, indirect=True)
def test_doctor_marks_an_engine_whose_image_protocol_differs_as_unavailable(monkeypatch, capsys, local_zone):
    """默认变体在一个引擎上的镜像协议版本与后端不同：这一行查过、可选项失败，说明陈述两边的值与推送时刻，不加固定话；另一个引擎可用，
    说明带上镜像的 worker 协议版本；聚合项只计可用的引擎、通过；退出码 0。"""
    _fake_locator(monkeypatch, available=())
    _cloud_backend_ok(monkeypatch)
    _stub_stop_timeout(monkeypatch, 10_000)
    _doctor_records(monkeypatch, novaact={"worker_protocol_version": P + 1})
    by, out = _doctor(capsys, 0)
    assert by[("backend", "worker.novaact")] == _row(
        "worker.novaact", False,
        f"变体 base 在 novaact 上的镜像的 worker 协议版本是 {P + 1}，后端记下的是 {P}（这个镜像推送于 {PUSHED_SHOWN[local_zone]}）")
    assert by[("backend", "worker.midscene")] == _row(
        "worker.midscene", True, f"variant base → arn:midscene:7（镜像的 worker 协议版本 {P}）")
    assert by[("backend", "worker.any")] == _row("worker.any", True, "至少一个引擎的默认 variant 镜像可用", required=True)
    assert FIXED not in out


@pytest.mark.parametrize("local_zone", ZONES, indirect=True)
@pytest.mark.parametrize("pushed_at, east8, utc", PUSH_TIME_CLAUSES)
def test_doctor_states_the_push_time_in_the_local_zone_or_as_recorded(monkeypatch, capsys, local_zone, pushed_at, east8, utc):
    """镜像的协议版本与后端不同：`--json` 里这个引擎一行的说明与样例逐字相同，推送时刻那一段按记录陈述（换算到本机时区、没有记下、
    原样引出三种）；文本形态的表里这一行带着同一段说明，换行与控制字符写成转义、不把这一行折开。两种形态的标准错误都为空：说明只在
    这一行里。"""
    clause = east8 if local_zone == "Asia/Shanghai" else utc
    _fake_locator(monkeypatch, available=())
    _cloud_backend_ok(monkeypatch)
    _stub_stop_timeout(monkeypatch, 10_000)
    _doctor_records(monkeypatch, novaact={"worker_protocol_version": P + 1, "pushed_at": pushed_at})
    argv = ["doctor", "--backend", "cloud", "--prefix", "vfy-", "--region", "us-east-1"]
    assert m.main([*argv, "--json"]) == 0
    json_out, json_err = capsys.readouterr()
    by = {(c["section"], c["name"]): c for c in json.loads(json_out)["checks"]}
    detail = f"变体 base 在 novaact 上的镜像的 worker 协议版本是 {P + 1}，后端记下的是 {P}（{clause}）"
    assert by[("backend", "worker.novaact")] == _row("worker.novaact", False, detail)
    assert m.main(argv) == 0
    text_out, text_err = capsys.readouterr()
    [line] = [line for line in text_out.splitlines() if "backend.worker.novaact" in line]
    assert [c.strip() for c in line.strip("│").split("│")] == ["-", "backend.worker.novaact", detail]
    assert (json_err, text_err) == ("", "")


@pytest.mark.parametrize("local_zone", ZONES, indirect=True)
def test_doctor_compares_images_with_the_backend_value_of_the_data_versions_read(monkeypatch, capsys, local_zone):
    """本 CLI 与后端记下的协议版本都是一个与 core 的常量不同的值：逐引擎行拿的是 `backend.data_versions` 那一次读到的值，数据版本参数只读
    一次；记下这个值的镜像可用，记下常量的不可用。"""
    _fake_locator(monkeypatch, available=())
    _cloud_backend_ok(monkeypatch)
    _stub_stop_timeout(monkeypatch, 10_000)
    ours = {**_dv.local_data_versions(), _names.WORKER_PROTOCOL_FIELD: P + 5}
    monkeypatch.setattr(_dv, "local_data_versions", lambda: dict(ours))
    reads: list = []
    stub_backend_data_versions(monkeypatch, values=ours, reads=reads)
    _doctor_records(monkeypatch, midscene={"worker_protocol_version": P + 5})
    by, _ = _doctor(capsys, 0)
    assert by[("backend", "worker.midscene")]["ok"] is True
    assert by[("backend", "worker.novaact")] == _row(
        "worker.novaact", False,
        f"变体 base 在 novaact 上的镜像的 worker 协议版本是 {P}，后端记下的是 {P + 5}（这个镜像推送于 {PUSHED_SHOWN[local_zone]}）")
    assert [r[0] for r in reads].count("data-versions") == 1


def test_doctor_marks_engines_whose_record_capabilities_break_the_contract_as_unavailable(monkeypatch, capsys):
    """两个引擎的记录里能力对象都不合约定：两行都是可选项失败，说明点名记录与不合的项、不加固定话；聚合项不计它们、必修失败，退出码 2。
    没有记下推送时刻不影响这一项。"""
    _fake_locator(monkeypatch, available=())
    _cloud_backend_ok(monkeypatch)
    _stub_stop_timeout(monkeypatch, 10_000)
    monkeypatch.setattr(m, "_installed_version", lambda: "1.7.0")
    _doctor_records(monkeypatch, novaact={"capabilities": {"engine": "novaact"}},
                    midscene={"capabilities": _caps("midscene", session_warmup="yes"), "pushed_at": None})
    by, out = _doctor(capsys, 2)
    assert by[("backend", "worker.midscene")] == _row(
        "worker.midscene", False,
        "变体 base 在 midscene 上的对应关系记录（/vfy-backend/worker-variant/midscene/base）里的能力不合本机 gherkai 1.7.0 的 "
        f"worker 协议版本 {P} 的约定：session_warmup（是否支持会话预热）不是布尔值")
    assert by[("backend", "worker.novaact")] == _row(
        "worker.novaact", False,
        "变体 base 在 novaact 上的对应关系记录（/vfy-backend/worker-variant/novaact/base）里的能力不合本机 gherkai 1.7.0 的 "
        f"worker 协议版本 {P} 的约定：缺 targets（支持的测试目标）")
    assert by[("backend", "worker.any")] == _row(
        "worker.any", False, "两个引擎的默认 variant 镜像都不可用：云端后端一个 job 也起不来（见上各引擎那行）", required=True)
    assert FIXED not in out


def test_doctor_still_compares_the_stop_grace_of_resolved_engines_whose_image_is_unusable(monkeypatch, capsys):
    """停止宽限比的是 task-def 的停止宽限，与镜像能不能用无关：镜像协议版本不同的引擎照样比。"""
    _fake_locator(monkeypatch, available=("novaact",))
    _cloud_backend_ok(monkeypatch)
    asked: list = []
    _stub_stop_timeout(monkeypatch, 10_000, asked)
    _doctor_records(monkeypatch, novaact={"worker_protocol_version": P + 1})
    _doctor(capsys, 0)
    assert asked == [("novaact", "arn:novaact:7")]


def test_doctor_device_support_row_says_only_that_no_project_was_created(monkeypatch, capsys):
    """后端没有记下 Device Farm 项目：项目一行只陈述部署时没有建立项目（部署方没有权限时如此）与怎么办，不推断部署的发行版本。"""
    _fake_locator(monkeypatch, available=())
    _cloud_backend_ok(monkeypatch)
    _stub_stop_timeout(monkeypatch, 10_000)
    _stub_device_farm(monkeypatch)
    by, _ = _doctor(capsys, 0)
    assert by[("backend", "devices.project")] == _row(
        "devices.project", False,
        "部署未启用设备支持：这个后端部署时没有建立 Device Farm 项目（部署方没有 Device Farm 权限时如此），带设备目标的云端 run 会在"
        "提交前被拒。需要时请部署方用有 Device Farm 权限的凭证重新执行 gherkai deploy --provider aws --prefix vfy- --region us-east-1 …")


def test_plan_degrade_note_says_the_cloud_backend_checks_targets_at_submission(tmp_path, monkeypatch, capsys):
    """plan 取不到能力自述、跳过目标核对时，提示里说云端后端在提交时按所选变体的登记拒绝不受支持的目标。"""
    def unavailable(engine, *a, **kw):
        raise compose.WorkerUnavailableError(engine, f"引擎 {engine} 的能力自述超时（60s）")  # compose 给超时的写法

    monkeypatch.setattr(compose, "query_capabilities", unavailable)
    monkeypatch.setattr(compose, "match_deterministic", unavailable)
    assert m.main(["plan", _feature(tmp_path, ANDROID)]) == 0
    [note] = [line for line in capsys.readouterr().err.splitlines() if line.startswith("（目标核对降级）")]
    assert note == ("（目标核对降级）引擎 novaact 的能力自述取不到，该引擎 job 的测试目标未核对——不受支持的目标仍会在执行前被拒绝："
                    "本机后端由执行前预检拒绝，云端后端在提交时按所选变体的登记拒绝：引擎 novaact 的能力自述超时（60s）")


# ---- 能力满足这个 run：每个引擎只拿自己的 job 核对，次序与本机执行前预检相同 ----

# novaact 执行桌面 scope，midscene 执行 Android scope（第 6 行的 scenario）
MIXED_TARGETS = ('Feature: mixed\n  Scenario: n\n    When "做点啥"\n\n'
                 '  @engine:midscene @device:android\n  Scenario: m\n    When "做点啥"\n')
DESKTOP_ONLY = [{"device": "desktop", "ui_kinds": ["web"]}]


def test_submit_checks_each_engine_against_its_own_jobs_only(tmp_path, monkeypatch, capsys):
    """novaact 的记录只声明桌面网页、midscene 的记录声明 Android：novaact 的桌面 job 与 midscene 的 Android job 照常提交，两个引擎的
    variant 与 digest 都打印出来；novaact 的能力不拿来核 midscene 的 job。"""
    _android_device(monkeypatch)
    record: list = []
    _patch_cloud_handles(monkeypatch, record)
    _records(monkeypatch, novaact={"capabilities": _caps("novaact", targets=DESKTOP_ONLY)})
    monkeypatch.setattr(compose, "read_device_farm_project",
                        lambda **kw: "arn:aws:devicefarm:us-west-2:333333333333:project:cloud")
    assert m.main(_argv(tmp_path, MIXED_TARGETS)) == 0
    lines = capsys.readouterr().err.splitlines()
    digest = "sha256:" + "ab" * 6
    assert [line for line in lines if " · digest " in line] == [
        f"midscene: variant base · digest {digest} · revision "
        "arn:aws:ecs:us-east-1:111122223333:task-definition/gherkai-midscene-worker:7",
        f"novaact: variant base · digest {digest} · revision "
        "arn:aws:ecs:us-east-1:111122223333:task-definition/gherkai-novaact-worker:7"]
    assert not any("不支持这个目标" in line for line in lines)


def test_submit_refuses_only_the_engine_whose_own_job_is_unsupported(tmp_path, monkeypatch, capsys):
    """两个引擎的记录都只声明桌面网页：只有 midscene 的 Android job 被拒，说明点名的是 midscene 与它的变体；novaact 的桌面 job 不受
    影响，被拒的那一句只出现一次。"""
    _android_device(monkeypatch)
    overrides = dict(novaact={"capabilities": _caps("novaact", targets=DESKTOP_ONLY)},
                     midscene={"capabilities": _caps("midscene", targets=DESKTOP_ONLY)})
    rc, out, err, record, calls = _submit(tmp_path, monkeypatch, capsys, records=overrides, text=MIXED_TARGETS)
    assert rc == 2 and out == ""
    assert err == (
        "plan: 2 job(s)  (default_engine=novaact)\n"
        f"场景 {tmp_path / 'f.feature'}:6 所在的 scope 要求在 Android 网页上执行，但它使用的引擎 midscene 的变体 base 不支持这个目标"
        "（它支持：桌面网页）。请在这个 scope 的任一场景上加 @engine:<支持该目标的引擎>，或用 --default-engine 更改默认引擎，"
        "或用 --worker-variant 换用支持这个目标的变体。\n")
    _no_side_effects(calls, record)


def test_submit_reports_unmet_capabilities_of_every_engine_whose_record_is_valid(tmp_path, monkeypatch, capsys):
    """两个引擎的记录都合约定、都不声明会话预热支持，带 --expose-local：两个引擎各给一句，按引擎名排序，不在第一个被拒的引擎处停下。"""
    _install_fake_tunnel(monkeypatch)
    overrides = dict(novaact={"capabilities": _caps("novaact", session_warmup=False)},
                     midscene={"capabilities": _caps("midscene", session_warmup=None)})
    rc, out, err, record, calls = _submit(tmp_path, monkeypatch, capsys, records=overrides, text=TWO_ENGINES,
                                          extra=("--expose-local", ORIGIN))
    assert rc == 2 and out == ""
    assert err.splitlines()[1:] == [
        "引擎 midscene 的变体 base 不支持本机应用测试需要的会话预热（--expose-local），没有写下任何记录。"
        "请换用支持它的引擎，或用 --worker-variant 换用支持它的变体。",
        "引擎 novaact 的变体 base 不支持本机应用测试需要的会话预热（--expose-local），没有写下任何记录。"
        "请换用支持它的引擎，或用 --worker-variant 换用支持它的变体。"]
    _no_side_effects(calls, record)


def test_submit_with_warmup_unmet_does_not_go_on_to_the_targets_of_that_engine(tmp_path, monkeypatch, capsys):
    """同一个引擎的记录既不声明会话预热、又不支持用到的测试目标，带 --expose-local：与本机执行前预检相同，只给会话预热那一句，不再核
    这个引擎的目标。"""
    _android_device(monkeypatch)
    _install_fake_tunnel(monkeypatch)
    overrides = dict(novaact={"capabilities": _caps("novaact", targets=DESKTOP_ONLY, session_warmup=None)})
    rc, out, err, record, calls = _submit(tmp_path, monkeypatch, capsys, records=overrides, text=ANDROID,
                                          extra=("--expose-local", ORIGIN))
    assert rc == 2 and out == ""
    assert err == (
        "plan: 1 job(s)  (default_engine=novaact)\n"
        "引擎 novaact 的变体 base 不支持本机应用测试需要的会话预热（--expose-local），没有写下任何记录。"
        "请换用支持它的引擎，或用 --worker-variant 换用支持它的变体。\n")
    _no_side_effects(calls, record)


def test_submit_reports_unsupported_targets_of_every_engine(tmp_path, monkeypatch, capsys):
    """两个引擎的记录都合约定、都只声明桌面网页，两个引擎的 job 都要在 Android 上执行：两个引擎各给一句目标不受支持，按引擎名排序，
    各自点名自己的场景与引擎；不在第一个被拒的引擎处停下。"""
    _android_device(monkeypatch)
    both_android = ('@device:android\nFeature: both\n  Scenario: n\n    When "做点啥"\n\n'
                    '  @engine:midscene\n  Scenario: m\n    When "做点啥"\n')
    overrides = dict(novaact={"capabilities": _caps("novaact", targets=DESKTOP_ONLY)},
                     midscene={"capabilities": _caps("midscene", targets=DESKTOP_ONLY)})
    rc, out, err, record, calls = _submit(tmp_path, monkeypatch, capsys, records=overrides, text=both_android)
    assert rc == 2 and out == ""
    feature = tmp_path / "f.feature"
    fix = ("请在这个 scope 的任一场景上加 @engine:<支持该目标的引擎>，或用 --default-engine 更改默认引擎，"
           "或用 --worker-variant 换用支持这个目标的变体。")
    assert err == (
        "plan: 2 job(s)  (default_engine=novaact)\n"
        f"场景 {feature}:7 所在的 scope 要求在 Android 网页上执行，但它使用的引擎 midscene 的变体 base 不支持这个目标"
        f"（它支持：桌面网页）。{fix}\n"
        f"场景 {feature}:3 所在的 scope 要求在 Android 网页上执行，但它使用的引擎 novaact 的变体 base 不支持这个目标"
        f"（它支持：桌面网页）。{fix}\n")
    _no_side_effects(calls, record)
