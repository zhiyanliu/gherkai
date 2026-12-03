"""plan 模块 test cases（ADR 0025 护栏）：parse + scope 分组 + engine 校验 + id 派生。"""
from __future__ import annotations

import logging

import pytest

from gherkai_core.model import TARGET_DEVICES, AppRef, Target
from gherkai_core.scope import FeatureSource, PlanConfig, FeatureContractError, plan

CFG = PlanConfig(default_engine="midscene")


def _plan(text: str, uri: str = "t.feature", cfg: PlanConfig = CFG):
    return plan([FeatureSource(uri, text)], cfg)


# ---- Background 前插每个 scenario ----
def test_background_prepended():
    jobs = _plan(
        """Feature: F
  Background:
    Given "https://x"
  Scenario: s1
    When "做事"
  Scenario: s2
    When "做别的"
"""
    )
    # 两个未标 scope 的 scenario → 各自单元素 job
    assert len(jobs) == 2
    for j in jobs:
        sc = j.scenarios[0]
        assert sc.steps[0].keyword == "Given"
        assert sc.steps[0].text == '"https://x"'  # background 前插
        assert sc.steps[1].keyword == "When"


# ---- Scenario Outline 多行展开 + 占位符插值 + id/name 可区分 ----
def test_outline_expands_and_distinguishable():
    jobs = _plan(
        """Feature: F
  Scenario Outline: 登录 <role>
    When "以 <role> 登录"
    Then "欢迎 <role>"
    Examples:
      | role  |
      | admin |
      | user  |
"""
    )
    assert len(jobs) == 2  # 2 行 → 2 scenario → 2 job（未标 scope）
    names = sorted(j.scenarios[0].name for j in jobs)
    texts = sorted(j.scenarios[0].steps[0].text for j in jobs)
    ids = [j.scenarios[0].id for j in jobs]
    assert texts == ['"以 admin 登录"', '"以 user 登录"']  # 占位符已插值（引号是 step 自然语言写法的一部分）
    assert all("admin" in n or "user" in n for n in names)  # name 含 example 标识，可区分
    assert len(set(ids)) == 2  # id 各自不同（example 行号消歧）


# ---- Rule 嵌套场景：id 不塌成 :None、不撞名（ADR 0025，回归 parse._index_ast_lines 只遍历顶层的 bug）----
def test_rule_nested_scenarios_get_distinct_ids():
    # gherkin Compiler 把 Rule 下 scenario 完全展开成真 pickle（真 job）；其 astNodeIds 指向 Rule 内节点。
    # 曾 bug：_index_ast_lines 只遍历 feature 顶层、不下钻 rule → Rule 内 scenario 回查行号得 None →
    # id 塌成 "t.feature:None"、多个 Rule 场景静默撞名（ADR 0025：撞名就是静默灾难）。此测护住递归下钻。
    jobs = _plan(
        """Feature: F
  Rule: R1
    Scenario: r1s1
      When "做事A"
  Rule: R2
    Scenario: r2s1
      When "做事B"
"""
    )
    assert len(jobs) == 2  # 两个 Rule 各一 scenario → 两个独立 job（未标 scope、不该塌成一个）
    ids = [j.scenarios[0].id for j in jobs]
    assert all(":None" not in i for i in ids), f"id 不该含 :None（行号回查失败），实际 {ids}"
    assert len(set(ids)) == 2, f"两个 Rule 场景 id 必须各异（不撞名），实际 {ids}"


def test_rule_nested_scenario_id_has_real_line():
    # 更强：Rule 内 scenario 的 id 尾部是真实行号（不是 None）
    jobs = _plan(
        """Feature: F
  Rule: R
    Scenario: rs
      When "做事"
""",
        uri="x.feature",
    )
    assert len(jobs) == 1
    sid = jobs[0].scenarios[0].id
    # 形如 x.feature:<行号>，行号是正整数
    prefix, _, line = sid.rpartition(":")
    assert prefix == "x.feature" and line.isdigit(), f"sid 应为 x.feature:<行号>，实际 {sid}"


# ---- DataTable / DocString 进 step argument ----
def test_datatable_and_docstring_argument():
    jobs = _plan(
        '''Feature: F
  Scenario: 表
    Given 一个表
      | h1 | h2 |
      | a  | b  |
  Scenario: 文档
    Given 一段文档
      """
      行1
      行2
      """
'''
    )
    tbl = next(j for j in jobs if j.scenarios[0].name == "表").scenarios[0]
    doc = next(j for j in jobs if j.scenarios[0].name == "文档").scenarios[0]
    assert tbl.steps[0].argument.kind == "dataTable"
    assert tbl.steps[0].argument.rows == (("h1", "h2"), ("a", "b"))
    assert doc.steps[0].argument.kind == "docString"
    assert doc.steps[0].argument.content == "行1\n行2"


# ---- 乱序 Given→Then→When→Then（保序、不重排）----
def test_out_of_order_steps_preserved():
    jobs = _plan(
        """Feature: F
  Scenario: 乱序
    Given "https://x"
    Then "没有错误"
    When "搜索"
    Then "进入页面"
"""
    )
    steps = jobs[0].scenarios[0].steps
    kws = [s.keyword for s in steps]
    assert kws == ["Given", "Then", "When", "Then"]  # 严格书写顺序，不重排
    assert [s.index for s in steps] == [0, 1, 2, 3]


# ---- 跨文件相同 @scope 合并（+ warning）----
def test_cross_file_scope_merge_warns(caplog):
    fa = FeatureSource("a.feature", "Feature: A\n  @scope:shared\n  Scenario: a1\n    When \"x\"\n")
    fb = FeatureSource("b.feature", "Feature: B\n  @scope:shared\n  Scenario: b1\n    When \"y\"\n")
    with caplog.at_level(logging.WARNING, logger="gherkai_core.scope"):
        jobs = plan([fa, fb], CFG)
    assert len(jobs) == 1  # 合并成一个 scope
    assert jobs[0].scope_id == "shared"
    assert len(jobs[0].scenarios) == 2
    assert any("跨" in r.message and "合并" in r.message for r in caplog.records)  # warning 打了


# ---- 重复 uri → 报错（接口违约，与上面跨文件 @scope 合并正交：那是 warning、这是 error）----
def test_duplicate_uri_errors():
    f = FeatureSource("dup.feature", "Feature: D\n  Scenario: s\n    When \"x\"\n")
    with pytest.raises(FeatureContractError, match="给了两次"):
        plan([f, f], CFG)  # 同一文件喂两遍属调用方 bug，fail-fast


def test_distinct_uri_ok():
    # 不同 uri（即便内容相同）→ 不报错（是两份独立 feature，不是重复传同一份）
    fa = FeatureSource("a.feature", "Feature: A\n  Scenario: s\n    When \"x\"\n")
    fb = FeatureSource("b.feature", "Feature: B\n  Scenario: s\n    When \"x\"\n")
    jobs = plan([fa, fb], CFG)
    assert len(jobs) == 2


# ---- @timeout tag（ADR 0019，与 @engine 同构）：tag 优先、缺省兜底、冲突/非法值报错 ----
def test_timeout_tag_sets_job_budget():
    jobs = _plan(
        """Feature: F
  @scope:x @timeout:60
  Scenario: a
    When "x"
"""
    )
    assert jobs[0].timeout_s == 60.0


def test_timeout_default_fills_untagged_tag_wins():
    cfg = PlanConfig(default_engine="midscene", default_job_timeout_s=120.0)
    jobs = _plan(
        """Feature: F
  @scope:x @timeout:60
  Scenario: a
    When "x"
  Scenario: b
    When "y"
""",
        cfg=cfg,
    )
    by_scope = {j.scope_id: j for j in jobs}
    assert by_scope["x"].timeout_s == 60.0  # tag 优先于缺省
    untagged = next(j for sid, j in by_scope.items() if sid != "x")
    assert untagged.timeout_s == 120.0  # 未标的走缺省


def test_timeout_absent_and_unspecified_default_falls_back_by_target():
    # 无 tag、未指定显式值（default_job_timeout_s=None）→ 按目标补缺省：桌面 300（ADR 0034「job timeout」节；曾是「不超时」）
    jobs = _plan('Feature: F\n  Scenario: s\n    When "x"\n')
    assert jobs[0].timeout_s == 300.0 and jobs[0].target == Target()


# ---- 按目标解析 timeout 的真值表（ADR 0034「job timeout」节 ①②③；0051 决策 2；0054 决策十；0025「timeout 解析」）----
DEVICE_SCOPE = 'Feature: F\n  @scope:d @device:android\n  Scenario: a\n    When "x"\n'
DESKTOP_SCOPE = 'Feature: F\n  @scope:w\n  Scenario: a\n    When "x"\n'


def _cfg(**kw) -> PlanConfig:
    base = dict(default_engine="midscene", default_device_job_timeout_s=1500.0, min_device_job_timeout_s=780.0)
    base.update(kw)
    return PlanConfig(**base)


@pytest.mark.parametrize("text, cfg, expected", [
    (DESKTOP_SCOPE, _cfg(), 300.0),                                        # 未指定 + 桌面 → 桌面缺省
    (DEVICE_SCOPE, _cfg(), 1500.0),                                        # 未指定 + 设备 → 设备缺省（获取预算加 900）
    (DESKTOP_SCOPE, _cfg(default_job_timeout_s=0.0), 7200.0),             # 显式 0 + 桌面 → 产品上限（不再有「不超时」）
    (DESKTOP_SCOPE, _cfg(default_job_timeout_s=-5.0), 7200.0),            # 显式负值 + 桌面 → 产品上限
    (DEVICE_SCOPE, _cfg(default_job_timeout_s=0.0), 7200.0),              # 显式 0 + 设备 → 同样取上限，一个写法一种含义
    (DEVICE_SCOPE, _cfg(default_job_timeout_s=-5.0), 7200.0),
    (DESKTOP_SCOPE, _cfg(default_job_timeout_s=7200.0), 7200.0),          # 显式值等于上限 → 通过
    (DEVICE_SCOPE, _cfg(default_job_timeout_s=7200.0), 7200.0),
    (DESKTOP_SCOPE, _cfg(default_job_timeout_s=300.0), 300.0),            # 显式 300 与内建 300 可区分：都给 300
    (DEVICE_SCOPE, _cfg(default_job_timeout_s=780.0), 780.0),             # 显式值等于下限 → 通过
    (DEVICE_SCOPE, _cfg(default_job_timeout_s=900.0), 900.0),
    (DESKTOP_SCOPE, _cfg(default_job_timeout_s=10.0), 10.0),              # 桌面不设下限
])
def test_timeout_by_target_truth_table(text, cfg, expected):
    [job] = _plan(text, cfg=cfg)
    assert job.timeout_s == expected


def test_timeout_tag_wins_over_explicit_default_and_passes_device_floor():
    [job] = _plan('Feature: F\n  @scope:d @device:android @timeout:780\n  Scenario: a\n    When "x"\n', cfg=_cfg(default_job_timeout_s=2000.0))
    assert job.timeout_s == 780.0  # tag 优先于显式值；等于下限通过


@pytest.mark.parametrize("text, cfg", [
    ('Feature: F\n  @scope:d @device:android @timeout:779\n  Scenario: a\n    When "x"\n', _cfg()),             # tag 低于下限
    (DEVICE_SCOPE, _cfg(default_job_timeout_s=300.0)),                                                            # 显式正值低于下限
])
def test_device_timeout_below_floor_errors(text, cfg):
    with pytest.raises(FeatureContractError, match="低于设备目标的下限 780 秒") as ei:
        _plan(text, cfg=cfg)
    assert "还没开始执行就会被判超时" in str(ei.value)


def test_device_timeout_below_floor_advice_follows_the_other_source():
    """低于下限的改法要按删掉 tag 后真正接替的来源给：--default-job-timeout 也低于下限时不能只说「删 tag 走缺省」（删了仍被它拒）。"""
    tagged = 'Feature: F\n  @scope:d @device:android @timeout:779\n  Scenario: a\n    When "x"\n'
    with pytest.raises(FeatureContractError) as ei:
        _plan(tagged, cfg=_cfg(default_job_timeout_s=300.0))
    msg = str(ei.value)
    assert "来自 @timeout:779" in msg and "--default-job-timeout 调到至少 780 秒" in msg and "300 秒同样低于下限" in msg
    with pytest.raises(FeatureContractError) as ei:
        _plan(tagged, cfg=_cfg(default_job_timeout_s=900.0))
    assert "改由 --default-job-timeout 900 秒接替" in str(ei.value)
    with pytest.raises(FeatureContractError) as ei:
        _plan(tagged, cfg=_cfg())
    assert "让这个 scope 走目标缺省（1500 秒）" in str(ei.value)
    with pytest.raises(FeatureContractError) as ei:
        _plan(tagged, cfg=_cfg(default_job_timeout_s=0.0))  # 删 tag 后由给 0 取到的上限接替
    assert "改由 --default-job-timeout 0 取上限 7200 秒" in str(ei.value)
    with pytest.raises(FeatureContractError) as ei:
        _plan(tagged, cfg=_cfg(default_job_timeout_s=8000.0))  # 删 tag 后接替的显式值同样通不过（超过上限）
    assert "调到不超过 7200 秒或不给它" in str(ei.value) and "8000 秒同样超过上限" in str(ei.value)
    with pytest.raises(FeatureContractError) as ei:
        _plan(tagged, cfg=_cfg(default_job_timeout_s=float("nan")))  # 删 tag 后接替的显式值不是有限数，同样会被拒
    assert "改为有限数或不给它" in str(ei.value) and "走目标缺省（" not in str(ei.value)
    with pytest.raises(FeatureContractError) as ei:
        _plan(DEVICE_SCOPE, cfg=_cfg(default_job_timeout_s=300.0))
    msg = str(ei.value)
    assert "来自 --default-job-timeout 300" in msg and "调到至少 780 秒或不给它" in msg and "@timeout:780" in msg


def test_product_cap_is_one_number_in_core():
    """产品上限是 core 的一个常数、对所有目标相同（ADR 0054 决策十）；设备预算的下限最大为获取预算上界加 180 秒，在上限之内。"""
    from gherkai_core.model import MAX_ACQUIRE_TIMEOUT_S, MAX_JOB_TIMEOUT_S, MIN_DEVICE_JOB_TIMEOUT_EXTRA_S
    assert MAX_JOB_TIMEOUT_S == 7200.0
    assert MAX_ACQUIRE_TIMEOUT_S + MIN_DEVICE_JOB_TIMEOUT_EXTRA_S <= MAX_JOB_TIMEOUT_S


@pytest.mark.parametrize("text, cfg, source", [
    ('Feature: F\n  @scope:w @timeout:7201\n  Scenario: a\n    When "x"\n', _cfg(), "@timeout:7201"),              # 桌面 tag
    ('Feature: F\n  @scope:d @device:android @timeout:7201\n  Scenario: a\n    When "x"\n', _cfg(), "@timeout:7201"),  # 设备 tag
    (DESKTOP_SCOPE, _cfg(default_job_timeout_s=7201.0), "--default-job-timeout 7201"),                           # 桌面显式值
    (DEVICE_SCOPE, _cfg(default_job_timeout_s=7201.0), "--default-job-timeout 7201"),                            # 设备显式值
    (DEVICE_SCOPE, _cfg(default_job_timeout_s=8880.0), "--default-job-timeout 8880"),                            # 原先设备可到 8880
])
def test_effective_budget_above_product_cap_errors(text, cfg, source):
    """有效预算超过产品上限即拒（ADR 0054 决策十）：tag 与显式正值、桌面与设备同一处理。"""
    with pytest.raises(FeatureContractError, match="超过了上限 7200 秒") as ei:
        _plan(text, cfg=cfg)
    msg = str(ei.value)
    assert f"来自 {source}" in msg and "一个 job 最长运行 2 小时" in msg


def test_product_cap_advice_follows_the_source():
    """超过上限的改法按来源给：tag 超限时说清删掉 tag 后由谁接替；显式值超限时提示给 0 即取上限。"""
    tagged = 'Feature: F\n  @scope:w @timeout:9000\n  Scenario: a\n    When "x"\n'
    with pytest.raises(FeatureContractError) as ei:
        _plan(tagged, cfg=_cfg())
    assert "请把 @timeout 调到不超过 7200 秒" in str(ei.value) and "走目标缺省（300 秒）" in str(ei.value)
    with pytest.raises(FeatureContractError) as ei:
        _plan(tagged, cfg=_cfg(default_job_timeout_s=600.0))
    assert "改由 --default-job-timeout 600 秒接替" in str(ei.value)
    with pytest.raises(FeatureContractError) as ei:
        _plan(DESKTOP_SCOPE, cfg=_cfg(default_job_timeout_s=9000.0))
    assert "调到不超过 7200 秒，给 0 即取这个上限" in str(ei.value)


def test_unused_explicit_default_is_not_checked_against_the_cap():
    """被 @timeout 盖住、没有生效的缺省值不检查（ADR 0054 决策十）：tag 照常通过，没有 tag 的 scope 才因超限被拒。"""
    tagged = 'Feature: F\n  @scope:w @timeout:1500\n  Scenario: a\n    When "x"\n'
    [job] = _plan(tagged, cfg=_cfg(default_job_timeout_s=9000.0))
    assert job.timeout_s == 1500.0
    [job] = _plan('Feature: F\n  @scope:d @device:android @timeout:1500\n  Scenario: a\n    When "x"\n',
                  cfg=_cfg(default_job_timeout_s=9000.0))
    assert job.timeout_s == 1500.0
    with pytest.raises(FeatureContractError, match="超过了上限"):
        _plan(tagged + '  @scope:other\n  Scenario: b\n    When "y"\n', cfg=_cfg(default_job_timeout_s=9000.0))


def test_device_default_itself_is_not_checked_against_floor():
    # 目标缺省自身不过下限校验（构造 default_device < min 的 config 验证不抛）
    [job] = _plan(DEVICE_SCOPE, cfg=_cfg(default_device_job_timeout_s=100.0, min_device_job_timeout_s=780.0))
    assert job.timeout_s == 100.0


@pytest.mark.parametrize("bad", [float("inf"), float("nan")])
def test_default_timeout_must_be_finite(bad):
    with pytest.raises(FeatureContractError, match="--default-job-timeout 须为有限数"):
        _plan(DESKTOP_SCOPE, cfg=_cfg(default_job_timeout_s=bad))


def test_plan_config_defaults_derive_from_builtin_acquire_budget():
    """PlanConfig 自带的设备缺省与下限按内建获取预算 600 推出（加 900 / 加 180，ADR 0051 决策 2）；桌面缺省 300。"""
    cfg = PlanConfig(default_engine="midscene")
    assert (cfg.default_desktop_job_timeout_s, cfg.default_device_job_timeout_s, cfg.min_device_job_timeout_s) == (300.0, 1500.0, 780.0)


def test_device_tag_on_a_later_member_still_applies_to_whole_scope():
    """「任一成员标了即整个 scope 生效」不只看首个成员：带 tag 的成员排在后面也生效。"""
    jobs = _plan("""Feature: F
  @scope:s
  Scenario: a
    When "x"
  @scope:s @device:ios
  Scenario: b
    When "y"
""", cfg=_cfg())
    assert [j.target for j in jobs] == [Target(device="ios", ui_kind="web")] and jobs[0].timeout_s == 1500.0


# ---- @device 与 @app 的归约（ADR 0048 决策 2：声明、继承、冲突照 @engine 的三条）----
APPS = {"shop": {"android": "com.example.shop", "ios": "com.example.Shop"}, "pay": {"android": "com.example.pay"}}


def test_device_and_app_tags_resolve_target():
    jobs = _plan("""Feature: F
  @scope:s @device:android @app:shop
  Scenario: a
    When "x"
  @scope:s
  Scenario: b
    When "y"
  @device:ios
  Scenario: c
    When "z"
  Scenario: d
    When "w"
""", cfg=_cfg(apps=APPS))
    by = {j.scope_id: j for j in jobs}
    assert by["s"].target == Target(device="android", ui_kind="app", app=AppRef(alias="shop", app_id="com.example.shop"))  # 任一成员标了，整个 scope 生效
    assert by["s"].device_request is None  # plan 形态
    c = next(j for j in jobs if j.scope_name == "c")
    assert c.target == Target(device="ios", ui_kind="web")
    d = next(j for j in jobs if j.scope_name == "d")
    assert d.target == Target()


@pytest.mark.parametrize("device", [d for d in TARGET_DEVICES if d != "desktop"])
def test_device_tag_accepts_every_target_device_but_desktop(device):
    """@device 的合法取值取自目标的 device（model 的 TARGET_DEVICES）里除桌面之外的各项：每一个都归约成该设备上的网页目标。"""
    [job] = _plan(f'Feature: F\n  @device:{device}\n  Scenario: a\n    When "x"\n', cfg=_cfg())
    assert job.target == Target(device=device, ui_kind="web")


def test_device_and_app_rejections_name_every_device_tag_value():
    """@device 取值不对与 @app 没有标 @device 的两句拒绝说明里写着 @device 的各个合法取值：给目标的 device 加值而说明没有跟着改时，
    这里失败。"""
    with pytest.raises(FeatureContractError) as bad_device:
        _plan('Feature: F\n  @device:foo\n  Scenario: a\n    When "x"\n', cfg=_cfg())
    with pytest.raises(FeatureContractError) as app_without_device:
        _plan('Feature: F\n  @app:shop\n  Scenario: a\n    When "x"\n', cfg=_cfg(apps=APPS))
    for device in (d for d in TARGET_DEVICES if d != "desktop"):
        assert device in str(bad_device.value) and f"@device:{device}" in str(app_without_device.value)


def test_feature_level_device_tag_is_inherited():
    jobs = _plan('@device:android\nFeature: F\n  Scenario: a\n    When "x"\n  Scenario: b\n    When "y"\n', cfg=_cfg())
    assert all(j.target == Target(device="android", ui_kind="web") for j in jobs) and len(jobs) == 2


@pytest.mark.parametrize("text, match", [
    ('Feature: F\n  @scope:s @device:android\n  Scenario: a\n    When "x"\n  @scope:s @device:ios\n  Scenario: b\n    When "y"\n', "多个 @device"),
    ('Feature: F\n  @scope:s @device:android @app:shop\n  Scenario: a\n    When "x"\n  @scope:s @app:pay\n  Scenario: b\n    When "y"\n', "多个 @app"),
    ('Feature: F\n  @device:desktop\n  Scenario: a\n    When "x"\n', "不是 android 或 ios"),
    ('Feature: F\n  @device:foo\n  Scenario: a\n    When "x"\n', "不是 android 或 ios"),
    ('Feature: F\n  @app:shop\n  Scenario: a\n    When "x"\n', "却没有标 @device"),
    ('Feature: F\n  @device:android @app:nope\n  Scenario: a\n    When "x"\n', "查不到"),
    ('Feature: F\n  @device:ios @app:pay\n  Scenario: a\n    When "x"\n', "没有 ios 平台的条目"),
])
def test_device_and_app_tag_violations_error(text, match):
    with pytest.raises(FeatureContractError, match=match):
        _plan(text, cfg=_cfg(apps=APPS))


def test_plan_select_keeps_target_and_target_based_timeout():
    """select 不变量扩到目标（ADR 0041 决策一经 0025）：筛掉带 tag 的成员后，Job.target 与按目标得出的 timeout_s 与全量解析逐字一致；
    被整组筛空的 scope 里即便有 @device 冲突也不拦本次迭代。"""
    text = ("Feature: F\n"
            "  @scope:s @device:android @app:shop\n  Scenario: a\n    When \"x\"\n"
            "  @scope:s\n  Scenario: b\n    When \"y\"\n"
            "  @scope:bad @device:android\n  Scenario: c\n    When \"z\"\n"
            "  @scope:bad @device:ios\n  Scenario: d\n    When \"w\"\n")
    cfg = _cfg(apps=APPS)
    with pytest.raises(FeatureContractError, match="多个 @device"):
        plan([FeatureSource("t.feature", text)], cfg)
    [job] = plan([FeatureSource("t.feature", text)], cfg, select=lambda p, scope_id: p.scenario.name == "b")
    assert job.target == Target(device="android", ui_kind="app", app=AppRef(alias="shop", app_id="com.example.shop"))
    assert job.timeout_s == 1500.0 and [s.name for s in job.scenarios] == ["b"]


def test_timeout_conflict_errors():
    with pytest.raises(FeatureContractError, match="多个 @timeout"):
        _plan(
            """Feature: F
  @scope:x @timeout:60
  Scenario: c1
    When "x"
  @scope:x @timeout:90
  Scenario: c2
    When "y"
"""
        )


def test_timeout_invalid_values_error():
    # 非数字 / 非正数都拒（标了 tag 就得给出预算——想走缺省就删 tag）
    with pytest.raises(FeatureContractError, match="不是数字"):
        _plan('Feature: F\n  @scope:x @timeout:abc\n  Scenario: a\n    When "x"\n')
    with pytest.raises(FeatureContractError, match="正数") as ei:
        _plan('Feature: F\n  @scope:x @timeout:0\n  Scenario: a\n    When "x"\n')
    assert "--default-job-timeout（给了的话）" in str(ei.value) and "桌面 300 秒、设备 1500 秒" in str(ei.value)  # 删 tag 后谁接替说全
    assert "要用最长的预算就标 @timeout:7200" in str(ei.value)


@pytest.mark.parametrize("raw", ["nan", "inf", "1e400"])  # 1e400 溢出成 inf
def test_timeout_non_finite_values_error(raw: str):
    # float() 收 nan/inf（不抛 ValueError）且都不满足 <=0 → 须显式拒：下游推进器一律用 `>` 比较 deadline，
    # nan/inf 会让超时保护静默失效（标了 tag 却永不超时，正是 ADR 0019 声明预算语义要拒的形态）。
    with pytest.raises(FeatureContractError, match="正数"):
        _plan(f'Feature: F\n  @scope:x @timeout:{raw}\n  Scenario: a\n    When "x"\n')


# ---- 同一 scope 多个不同 engine → 报错 ----
def test_engine_conflict_errors():
    with pytest.raises(FeatureContractError, match="多个 @engine"):
        _plan(
            """Feature: F
  @scope:x @engine:midscene
  Scenario: c1
    When "x"
  @scope:x @engine:novaact
  Scenario: c2
    When "y"
"""
        )


# ---- 一个 scenario 多个不同 @scope 值（feature 级传播 + scenario 级）→ 报错 ----
def test_multi_scope_errors():
    with pytest.raises(FeatureContractError, match="多个 @scope"):
        _plan(
            """@scope:outer
Feature: F
  @scope:inner
  Scenario: d1
    When "x"
"""
        )


# ---- feature 级 @scope 传播（无冲突）→ 正常归一个 scope ----
def test_feature_level_scope_propagates():
    jobs = _plan(
        """@scope:whole
Feature: F
  Scenario: s1
    When "x"
  Scenario: s2
    When "y"
"""
    )
    assert len(jobs) == 1  # feature 级 @scope 让整个文件归一个 scope
    assert jobs[0].scope_id == "whole"
    assert len(jobs[0].scenarios) == 2


# ---- scope 缺省 engine → 用 defaultEngine ----
def test_engine_default():
    jobs = _plan("Feature: F\n  Scenario: s\n    When \"x\"\n")
    assert jobs[0].engine == "midscene"  # 缺省
    jobs2 = _plan("Feature: F\n  Scenario: s\n    When \"x\"\n", cfg=PlanConfig(default_engine="novaact"))
    assert jobs2[0].engine == "novaact"


# ---- 未标 scope 的 scenario → 各自独立成 job（含未标 scope 的 Outline → N 个 job 不撞 id）----
def test_unlabeled_scope_independent_jobs():
    jobs = _plan(
        """Feature: F
  Scenario Outline: o <n>
    When "做 <n>"
    Examples:
      | n |
      | 1 |
      | 2 |
"""
    )
    assert len(jobs) == 2  # 未标 scope 的 Outline 展开 → 2 个独立 job
    scope_ids = [j.scope_id for j in jobs]
    assert len(set(scope_ids)) == 2  # scope_id 不撞（继承 scenario_id 的 example 消歧）


# ---- scope_id 命名空间：@scope 的值撞上未标 scenario 的 id → 报错（ADR 0025：撞 id 就是静默灾难）----
def test_named_scope_colliding_with_unlabeled_scenario_id_errors():
    """未标 scope 的 scenario 拿自己的 id 当 scope_id；@scope 标成同一个字符串，两组就派生出同一个 scope_id。

    曾静默并成一个 job（即一个共享会话）、同文件内连跨文件合并 warning 都不打；scope_id 是下游主键
    （状态 Map / 结果文件 / claim），撞上等于丢结果，故 fail-fast。
    """
    # `Scenario: plain` 在第 2 行 → 它的 scope_id 是 t.feature:2
    with pytest.raises(FeatureContractError, match="编号相同"):
        _plan(
            """Feature: T
  Scenario: plain
    When "x"
  @scope:t.feature:2
  Scenario: hijack
    When "y"
"""
        )


def test_scope_id_collision_errors_regardless_of_order():
    """named 在前、未标在后同样报错——判定不依赖遍历顺序。

    曾用一张 key→bool 边表记「是否 named」，撞键时被后写的成员覆盖：顺序一反，scope_name 就从机器键摆到
    某成员的标题，跨文件那条 warning 也被吞掉。
    """
    # `Scenario: plain` 在第 5 行
    with pytest.raises(FeatureContractError, match="编号相同"):
        _plan(
            """Feature: T
  @scope:t.feature:5
  Scenario: hijack
    When "x"
  Scenario: plain
    When "y"
"""
        )


@pytest.mark.parametrize("named_first", [True, False])
def test_scope_id_collision_across_files_errors(named_first: bool):
    """跨文件同构输入：两种 features 顺序都报错（此前只有「未标在前」那种顺序才打得出 warning）。"""
    fa = FeatureSource("a.feature", 'Feature: A\n  @scope:b.feature:2\n  Scenario: a1\n    When "x"\n')
    fb = FeatureSource("b.feature", 'Feature: B\n  Scenario: b1\n    When "y"\n')  # b1 在第 2 行
    with pytest.raises(FeatureContractError, match="编号相同"):
        plan([fa, fb] if named_first else [fb, fa], CFG)


def test_scope_id_collision_errors_even_when_narrowed_away():
    """撞名检测在施加 select 之前：收窄到只执行 named 那个 scope 也照样退——撞的是 scope_id 命名空间，不是本次运行哪几条。

    与「整组被筛空的 scope 其 @engine/@timeout 冲突不拦本次迭代」相反，属对全量成员 fail-fast 那一族（同 _scope_key）。
    """
    f = FeatureSource(
        "t.feature",
        'Feature: T\n  Scenario: plain\n    When "x"\n  @scope:t.feature:2\n  Scenario: hijack\n    When "y"\n',
    )
    with pytest.raises(FeatureContractError, match="编号相同"):
        plan([f], CFG, select=lambda p, k: p.scenario.name == "hijack")


def test_named_scope_matching_a_tagged_scenario_id_is_ok():
    """@scope 的值等于某条**自身已标 @scope** 的 scenario 的 id → 不报错：那条 id 根本没当分组键，不会撞。"""
    jobs = _plan(
        """Feature: T
  @scope:s1
  Scenario: tagged
    When "x"
  @scope:t.feature:3
  Scenario: other
    When "y"
"""
    )  # `Scenario: tagged` 在第 3 行，但它归 scope s1
    assert sorted(j.scope_id for j in jobs) == ["s1", "t.feature:3"]


# ---- engine 继承：scope 内任一 scenario 标了 → 全 scope 继承 ----
def test_engine_inherited_within_scope():
    jobs = _plan(
        """Feature: F
  @scope:s @engine:novaact
  Scenario: c1
    When "x"
  @scope:s
  Scenario: c2
    When "y"
"""
    )
    assert len(jobs) == 1
    assert jobs[0].engine == "novaact"  # c2 未标也继承


# ---- assertion_votes：PlanConfig 缺省贯穿进每个 Job（ADR 0014）----
def test_assertion_votes_default_is_one():
    jobs = _plan("Feature: F\n  Scenario: s\n    Then \"对吗\"\n")  # CFG 未设 → 默认 1
    assert jobs[0].assertion_votes == 1


def test_assertion_votes_from_config_propagates_to_all_jobs():
    cfg = PlanConfig(default_engine="midscene", default_assertion_votes=3)
    jobs = plan(
        [FeatureSource("t.feature", "Feature: F\n  Scenario: a\n    Then \"x\"\n  Scenario: b\n    Then \"y\"\n")],
        cfg,
    )
    assert len(jobs) == 2
    assert all(j.assertion_votes == 3 for j in jobs)  # 缺省值贯穿到每个 job


# ---- 步骤关键字判不出 → fail-fast（ADR 0025：keyword 只决定派发,判不出就拒绝猜）----


def test_star_step_keyword_fails_fast():
    """`*` 步骤 type='Unknown'（gherkin 实测）→ FeatureContractError,不静默兜底成 Given（假绿方向的错标）。"""
    import pytest
    from gherkai_core.errors import FeatureContractError
    from gherkai_core.parse import parse_feature

    with pytest.raises(FeatureContractError, match="关键字无法判定"):
        parse_feature("x.feature", "Feature: t\n  Scenario: s\n    * 页面显示 OpenAI 词条\n")


def test_leading_and_keyword_fails_fast():
    """无前驱非连接词的首条 And 同判不出 → FeatureContractError;有前驱的 And 正常继承不受影响。"""
    import pytest
    from gherkai_core.errors import FeatureContractError
    from gherkai_core.parse import parse_feature

    with pytest.raises(FeatureContractError, match="关键字无法判定"):
        parse_feature("y.feature", "Feature: t\n  Scenario: s\n    And 先看一眼\n")
    r = parse_feature("z.feature", "Feature: t\n  Scenario: s\n    Given 打开页面\n    And 再看一眼\n")
    assert [st.keyword for st in r[0].scenario.steps] == ["Given", "Given"]  # 继承前驱,照常


@pytest.mark.parametrize("tag", ["@scope:", "@engine:", "@timeout:", "@device:", "@app:"])
def test_bare_tag_without_value_errors_with_location(tag: str):
    """裸 `@scope:` / `@engine:` / `@timeout:` / `@device:` / `@app:`（空值）→ FeatureContractError（ADR 0025：标了 tag 就得给值），且消息带 `uri:line`
    定位（本模块其余 FeatureContractError 都带；@timeout 原走「不是数字」路径带 scope 定位，收口到空值分支后不能丢）。
    曾无声放行：裸 @scope: 跨文件合并成一个空名 scope、裸 @engine: 把 engine 置空串顶掉缺省。"""
    with pytest.raises(FeatureContractError, match="缺少值") as ei:
        _plan(f'Feature: F\n  {tag}\n  Scenario: a\n    When "x"\n')
    assert "t.feature:" in str(ei.value)


# ---- select：scenario 筛选谓词（ADR 0041 决策一）——分组与 engine/timeout 解析之后、Job 组装之前 ----
def test_plan_select_keeps_scope_engine_and_timeout():
    text = ("Feature: F\n"
            "  @scope:s1 @smoke\n  Scenario: a\n    When \"x\"\n"
            "  @scope:s1\n  Scenario: b\n    When \"y\"\n"
            "  @smoke\n  Scenario: c\n    When \"z\"\n")
    all_jobs = plan([FeatureSource("t.feature", text)], CFG)
    assert sorted(len(j.scenarios) for j in all_jobs) == [1, 2]
    smoke = plan([FeatureSource("t.feature", text)], CFG, select=lambda p, scope_id: "@smoke" in p.tags)
    # named scope s1 只带被选中的 a；c 自成 scope；b 被筛掉
    assert sorted((j.scope_id, [s.name for s in j.scenarios]) for j in smoke) == [("s1", ["a"]), ("t.feature:9", ["c"])]
    assert plan([FeatureSource("t.feature", text)], CFG, select=lambda p, scope_id: False) == []
    # scope_id 一并传给谓词：按分组键选整个 named scope（@scope 值）——业务概念不从 tags 反推
    [s1] = plan([FeatureSource("t.feature", text)], CFG, select=lambda p, scope_id: scope_id == "s1")
    assert s1.scope_id == "s1" and [s.name for s in s1.scenarios] == ["a", "b"]

    # 不变量：筛选只减少运行哪几条——scope 的 engine/timeout 按**全量**成员解析（曾在分组前筛：筛掉带 tag 的成员后
    # 剩下的静默回落到缺省引擎/预算，迭代结论对全量运行不成立）
    text2 = ("Feature: F\n"
             "  @scope:s @engine:novaact @timeout:900\n  Scenario: a\n    When \"x\"\n"
             "  @scope:s\n  Scenario: b\n    When \"y\"\n")
    cfg = PlanConfig(default_engine="midscene", default_job_timeout_s=300.0)
    [job] = plan([FeatureSource("t.feature", text2)], cfg, select=lambda p, scope_id: p.scenario.name == "b")
    assert job.engine == "novaact" and job.timeout_s == 900.0 and [s.name for s in job.scenarios] == ["b"]


def test_plan_select_dropped_scope_does_not_block_iteration():
    """整组被筛掉的 scope 里的 tag 冲突不拦本次迭代（空组在解析 engine/timeout 之前跳过）；
    但「一个 scenario 多个 @scope」仍对全量 fail-fast（_scope_key 在分组时对每个 scenario 校验）。"""
    text = ("Feature: F\n"
            "  @scope:bad @engine:novaact\n  Scenario: a\n    When \"x\"\n"
            "  @scope:bad @engine:midscene\n  Scenario: b\n    When \"y\"\n"
            "  Scenario: c\n    When \"z\"\n")
    with pytest.raises(FeatureContractError, match="多个 @engine"):
        plan([FeatureSource("t.feature", text)], CFG)
    [job] = plan([FeatureSource("t.feature", text)], CFG, select=lambda p, scope_id: p.scenario.name == "c")
    assert [s.name for s in job.scenarios] == ["c"]


# ---- 一个 run 的规模上限（ADR 0025「一个 run 的规模上限：job 数、scope 标识与 scenario 标识的长度」）----
def _outline(rows: int, *, extra_tagged_rows: int = 0, scope: str | None = None) -> str:
    """一条未标 scope 的 Outline 展开成 rows 个 job（每行一个 scenario、各自一个 job）；extra_tagged_rows 另起一个标 @extra 的
    Examples 块；给了 scope 时整条 Outline 归这个 named scope（一个 job）。"""
    head = f"  @scope:{scope}\n" if scope else ""
    text = f"Feature: F\n{head}  Scenario Outline: o <n>\n    When \"做 <n>\"\n    Examples:\n      | n |\n"
    text += "".join(f"      | {i} |\n" for i in range(rows))
    if extra_tagged_rows:
        text += "    @extra\n    Examples:\n      | n |\n" + "".join(f"      | x{i} |\n" for i in range(extra_tagged_rows))
    return text


def test_run_size_caps_are_core_constants():
    """两个数是 core 常量（不经 PlanConfig 传入）：job 数 500、标识 255 字节。"""
    from dataclasses import fields

    from gherkai_core.model import MAX_ID_BYTES, MAX_JOBS_PER_RUN
    assert (MAX_JOBS_PER_RUN, MAX_ID_BYTES) == (500, 255)
    assert not {f.name for f in fields(PlanConfig)} & {"max_jobs", "max_jobs_per_run", "max_id_bytes"}


def test_run_with_500_jobs_passes_and_501_is_rejected_with_count_and_cap():
    assert len(_plan(_outline(500))) == 500
    with pytest.raises(FeatureContractError) as ei:
        _plan(_outline(501))
    msg = str(ei.value)
    assert "501 个 job" in msg and "上限 500 个" in msg
    assert "至少 2 个 run" in msg and "--scope" in msg and "--tags" in msg and ".feature 文件分开给出" in msg


def test_job_count_is_the_number_after_selection():
    """job 数按筛选之后的计：全量 501 个、筛掉一个之后 500 个即通过；不筛仍被拒。"""
    text = _outline(500, extra_tagged_rows=1)
    with pytest.raises(FeatureContractError, match="501 个 job"):
        _plan(text)
    jobs = plan([FeatureSource("t.feature", text)], CFG, select=lambda p, scope_id: "@extra" not in p.tags)
    assert len(jobs) == 500


def test_job_count_counts_jobs_not_scenarios():
    """上限管的是 job 数：一个 named scope 里 600 条 scenario 只是一个 job。"""
    [job] = _plan(_outline(600, scope="big"))
    assert len(job.scenarios) == 600


def _scope_feature(value: str) -> str:
    return f"Feature: F\n  @scope:{value}\n  Scenario: a\n    When \"x\"\n"


@pytest.mark.parametrize("value", ["s" * 255, "测" * 85], ids=["ascii", "cjk"])  # 255 字节：ASCII 255 个字符；汉字 85 个（每个 3 字节）
def test_scope_value_of_255_bytes_passes(value: str):
    [job] = _plan(_scope_feature(value))
    assert job.scope_id == value  # 原样，不截断


@pytest.mark.parametrize("value, size", [("s" * 256, 256), ("测" * 85 + "a", 256), ("测" * 86, 258)],
                         ids=["ascii-256", "cjk-256", "cjk-86-chars"])
def test_scope_value_over_255_bytes_is_rejected_by_bytes_not_chars(value: str, size: int):
    """按 UTF-8 字节数判：汉字 86 个只有 86 个字符，却有 258 字节，同样被拒；说明给出字节数、上限与换短名的办法。"""
    with pytest.raises(FeatureContractError) as ei:
        _plan(_scope_feature(value))
    msg = str(ei.value)
    assert f"有 {size} 字节" in msg and "上限 255 字节" in msg and "换一个较短的名字" in msg
    assert "用到它的文件：t.feature）" in msg  # 指出用到这个 scope 的文件，不指某一行


def test_long_scope_value_names_the_files_not_a_tagged_line():
    """@scope 标在 Feature 行上、跨两个文件合并时，说明列出用到它的各个文件，不说 tag 标在哪条 scenario 上。"""
    value = "s" * 256
    fa = FeatureSource("a.feature", f"@scope:{value}\nFeature: A\n  Scenario: a1\n    When \"x\"\n")
    fb = FeatureSource("b.feature", _scope_feature(value))
    with pytest.raises(FeatureContractError) as ei:
        plan([fa, fb], CFG)
    msg = str(ei.value)
    assert "用到它的文件：a.feature、b.feature）" in msg and "标在" not in msg
    # 筛选之后只剩 b.feature 的成员：只列要运行的成员所在的文件
    with pytest.raises(FeatureContractError) as ei:
        plan([fa, fb], CFG, select=lambda p, scope_id: p.uri == "b.feature")
    assert "用到它的文件：b.feature）" in str(ei.value)


def _uri_for_id_bytes(total: int, *, unit: str = "a", line_suffix: str = ":2") -> str:
    """凑出一个 uri，让第 2 行的 scenario 标识（<uri>:2）恰为 total 字节。"""
    room = total - len(line_suffix)
    width = len(unit.encode("utf-8"))
    uri = unit * (room // width) + "a" * (room % width)
    assert len((uri + line_suffix).encode("utf-8")) == total
    return uri


UNTAGGED = 'Feature: F\n  Scenario: s\n    When "x"\n'      # scenario 在第 2 行
TAGGED = 'Feature: F\n  @scope:short\n  Scenario: s\n    When "x"\n'  # scenario 在第 3 行


@pytest.mark.parametrize("unit", ["a", "路"], ids=["ascii", "cjk"])
def test_scenario_id_of_255_bytes_passes(unit: str):
    uri = _uri_for_id_bytes(255, unit=unit)
    [job] = _plan(UNTAGGED, uri=uri)
    assert job.scenarios[0].id == f"{uri}:2" and job.scope_id == f"{uri}:2"


@pytest.mark.parametrize("unit", ["a", "路"], ids=["ascii", "cjk"])
def test_untagged_scenario_id_over_255_bytes_is_rejected_with_the_scenario_advice(unit: str):
    """未标 scope 的 job 的 scope 标识就是它的 scenario 标识：按 scenario 标识的说法报（用较短的相对路径），不说换 scope 名。"""
    uri = _uri_for_id_bytes(256, unit=unit)
    with pytest.raises(FeatureContractError) as ei:
        _plan(UNTAGGED, uri=uri)
    msg = str(ei.value)
    assert "的标识有 256 字节" in msg and "@scope 不改变 scenario 的标识" in msg
    assert "换一个较短的名字" not in msg
    # 改法不要求换目录：换目录执行会连带换掉按当前目录查找的项目配置与 steps 目录
    assert "在当前目录下用较短的相对路径给出这个文件，不要给绝对路径" in msg and "目录下执行命令" not in msg


def test_multibyte_scenario_id_is_judged_by_bytes():
    """字符数远不到 255、字节数超过 255 的 scenario 标识同样被拒。"""
    uri = "路" * 85  # 255 字节
    assert len(f"{uri}:2") < 255
    with pytest.raises(FeatureContractError, match="的标识有 257 字节"):
        _plan(UNTAGGED, uri=uri)


def test_tagged_scenario_with_long_id_is_still_rejected():
    """给超长标识的 scenario 标上 @scope 绕不开：scope 标识短了，scenario 标识不变，照样被拒并给出较短路径的办法。"""
    uri = _uri_for_id_bytes(256, line_suffix=":3")
    with pytest.raises(FeatureContractError) as ei:
        _plan(TAGGED, uri=uri)
    msg = str(ei.value)
    assert f"scenario '{uri}:3' 的标识有 256 字节" in msg and "较短的相对路径" in msg
    assert "@scope 不改变 scenario 的标识" in msg and "标上 @scope" not in msg  # 对已标 @scope 的 scenario 同样读得通
    [job] = _plan(TAGGED, uri=_uri_for_id_bytes(255, line_suffix=":3"))
    assert job.scope_id == "short"


def test_filtered_out_long_scope_and_scenario_are_not_checked():
    """被筛掉的超长 scope 与 scenario 不拦；只查产出的 Job 及其中的 scenario。"""
    long_file = FeatureSource(_uri_for_id_bytes(300), UNTAGGED)
    short_file = FeatureSource("ok.feature", _scope_feature("s" * 300) + '  Scenario: kept\n    When "y"\n')
    with pytest.raises(FeatureContractError, match="超过了上限 255 字节"):
        plan([long_file, short_file], CFG)
    [job] = plan([long_file, short_file], CFG, select=lambda p, scope_id: p.scenario.name == "kept")
    assert job.scope_id == "ok.feature:5"
    # named scope 里只选中短标识的成员：scope 标识与选中的 scenario 都在上限之内即通过
    mixed = FeatureSource("m.feature", "Feature: F\n  @scope:mix\n  Scenario: a\n    When \"x\"\n")
    long_member = FeatureSource(_uri_for_id_bytes(300, line_suffix=":3"), "Feature: F\n  @scope:mix\n  Scenario: b\n    When \"y\"\n")
    with pytest.raises(FeatureContractError, match="的标识有 300 字节"):
        plan([mixed, long_member], CFG)
    [job] = plan([mixed, long_member], CFG, select=lambda p, scope_id: p.scenario.name == "a")
    assert job.scope_id == "mix" and [s.name for s in job.scenarios] == ["a"]


@pytest.mark.parametrize("tagged", [False, True], ids=["untagged", "tagged"])
def test_scenario_id_that_is_not_valid_utf8_is_a_contract_error(tagged: bool):
    """uri 里带孤立代理字符（Linux 上文件名含非 UTF-8 字节、按 surrogateescape 解码命令行参数而来）时 scenario 标识没有 UTF-8
    字节数：同样以 FeatureContractError 拒绝、给出改名的办法，不以 UnicodeEncodeError 逃出计划阶段。"""
    uri = "caf\udce9.feature"
    with pytest.raises(FeatureContractError) as ei:
        _plan(TAGGED if tagged else UNTAGGED, uri=uri)
    msg = str(ei.value)
    assert "不是有效的 UTF-8 文本" in msg and "改用 UTF-8 编码的名字" in msg
    msg.encode("utf-8")  # 说明本身编码得出（repr 把代理字符写成转义序列），到终端不会再出错


def test_scope_value_that_is_not_valid_utf8_is_a_contract_error():
    """直接传字符串的调用方给出带孤立代理字符的 @scope 值：同样以 FeatureContractError 拒绝并列出用到它的文件。"""
    with pytest.raises(FeatureContractError) as ei:
        _plan(_scope_feature("x\udce9"))
    msg = str(ei.value)
    assert "@scope 的值 'x\\udce9' 不是有效的 UTF-8 文本" in msg and "用到它的文件：t.feature）" in msg
    msg.encode("utf-8")


def test_rejected_run_does_not_emit_the_cross_file_merge_warning(caplog):
    """规模检查排在跨文件合并 warning 之前：被拒的 run 不会执行，不打「将串行共享同一会话」的 warning；同一组输入不超上限时照常打。"""
    fa = FeatureSource("a.feature", "Feature: A\n  @scope:shared\n  Scenario: a1\n    When \"x\"\n")
    fb = FeatureSource("b.feature", "Feature: B\n  @scope:shared\n  Scenario: b1\n    When \"y\"\n")
    many = FeatureSource("many.feature", _outline(500))  # 500 个未标 scope 的 job，加上 shared 共 501 个
    with caplog.at_level(logging.WARNING, logger="gherkai_core.scope"):
        with pytest.raises(FeatureContractError, match="501 个 job"):
            plan([fa, fb, many], CFG)
    assert not [r for r in caplog.records if "合并" in r.getMessage()]
    with caplog.at_level(logging.WARNING, logger="gherkai_core.scope"):
        assert len(plan([fa, fb, many], CFG, select=lambda p, scope_id: not p.scenario.name.startswith("o 0 "))) == 500
    assert [r for r in caplog.records if "跨 2 个 feature 文件合并" in r.getMessage()]
