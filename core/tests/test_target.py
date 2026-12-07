"""测试目标模型的差集护栏（ADR 0048 决策 1、3）：合法组合常量、Target 两维的取值域、DeviceFarmRequest 的字段集合与必填的计费方式、
Target.as_text 的紧凑写法。"""
from __future__ import annotations

import dataclasses
import sys
from pathlib import Path
from typing import get_args, get_type_hints

from gherkai_core.model import TARGET_DEVICES, UI_KINDS, VALID_TARGETS, AppRef, DeviceFarmRequest, Target

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli" / "tests"))
from _exits import Raised, outcome, typed  # noqa: E402


def test_valid_target_combinations_are_exactly_the_five_of_adr_0048():
    assert VALID_TARGETS == {("desktop", "web"), ("android", "web"), ("android", "app"), ("ios", "web"), ("ios", "app")}


def test_target_dimensions_match_adr_0048_table():
    """两个维度各是一个封闭集合的具名常量（ADR 0037 决策 7「加号的纪律」第 6 问），Target 的类型注解与它同出一处；合法组合恰好用到
    两个维度的每个取值。"""
    assert TARGET_DEVICES == ("desktop", "android", "ios")
    assert UI_KINDS == ("web", "app")
    hints = get_type_hints(Target)  # 注解在模块里是字符串（from __future__ import annotations），先解析再取 Literal 的取值
    # 常量就是从注解的类型取出的那个元组（is）：另写一份同值的元组即失败；内联同值的 Literal 分辨不出，说明见 test_wire 的
    # test_every_closed_set_in_the_field_table_is_its_named_constant
    assert get_args(hints["device"]) is TARGET_DEVICES and get_args(hints["ui_kind"]) is UI_KINDS
    assert {d for d, _ in VALID_TARGETS} == set(TARGET_DEVICES) and {k for _, k in VALID_TARGETS} == set(UI_KINDS)
    assert Target() == Target(device="desktop", ui_kind="web", app=None)


def test_device_farm_request_field_set():
    assert {f.name for f in dataclasses.fields(DeviceFarmRequest)} == {"provider", "device_arn", "os_version", "billing_method", "project_arn", "acquire_timeout_s"}
    # 构造出的各字段与字面量比，期望一侧不经这个类的构造函数：构造时改写了某一项缺省值也照得出
    assert typed(dataclasses.asdict(DeviceFarmRequest(project_arn="p", billing_method="METERED"))) == typed({
        "project_arn": "p", "device_arn": None, "os_version": None, "billing_method": "METERED", "acquire_timeout_s": 600.0,
        "provider": "aws-device-farm"})
    # billing_method 在 core 里没有缺省、只收关键字：内建缺省与枚举同在 CLI，组合根总是写入具体值
    assert outcome(DeviceFarmRequest, project_arn="p") == Raised(
        TypeError, "DeviceFarmRequest.__init__() missing 1 required keyword-only argument: 'billing_method'")
    billing = next(f for f in dataclasses.fields(DeviceFarmRequest) if f.name == "billing_method")
    assert billing.kw_only and billing.default is dataclasses.MISSING and billing.default_factory is dataclasses.MISSING
    assert {f.name for f in dataclasses.fields(AppRef)} == {"alias", "app_id", "bucket", "key", "sha256"}


def test_target_as_text():
    assert Target().as_text() == "desktop/web"
    assert Target(device="android", ui_kind="app", app=AppRef(alias="shop", app_id="x")).as_text() == "android/app:shop"
    assert Target(device="ios", ui_kind="web").as_text() == "ios/web"
