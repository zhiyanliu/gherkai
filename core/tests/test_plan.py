"""plan 模块 test cases（ADR 0025 护栏）：parse + scope 分组 + engine 校验 + id 派生。"""
from __future__ import annotations

import logging
import sys
from pathlib import Path

import pytest

from gherkai_core.model import TARGET_DEVICES, AppRef, Job, Scenario, Step, StepArgument, Target
from gherkai_core.parse import ParsedScenario
from gherkai_core.scope import FeatureSource, PlanConfig, FeatureContractError, plan

# 整份出口的共用辅助在 cli/tests（与 _doc_rules.py 同样经 sys.path 复用）
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli" / "tests"))
from _exits import Raised, outcome, typed  # noqa: E402

CFG = PlanConfig(default_engine="midscene")


def _plan(text: str, uri: str = "t.feature", cfg: PlanConfig = CFG):
    return plan([FeatureSource(uri, text)], cfg)


# ---- 期望里的 Job：plan 的返回值整份比，各字段按关键字写全 ----
DESKTOP = Target(device="desktop", ui_kind="web", app=None)
ANDROID = Target(device="android", ui_kind="web", app=None)
IOS = Target(device="ios", ui_kind="web", app=None)
SHOP_ON_ANDROID = Target(device="android", ui_kind="app",
                         app=AppRef(alias="shop", app_id="com.example.shop", bucket=None, key=None, sha256=None))


def _step(index: int, keyword: str, text: str, argument: StepArgument | None = None) -> Step:
    """期望里的一个 step：没有多行参数时 argument 为 None。"""
    return Step(index=index, keyword=keyword, text=text, argument=argument)


def _scenario(scenario_id: str, name: str, *steps: Step) -> Scenario:
    return Scenario(id=scenario_id, name=name, steps=steps)


def _when(scenario_id: str, name: str, text: str) -> Scenario:
    """只有一个 When step 的 scenario（step 文本连同引号写出）。"""
    return _scenario(scenario_id, name, _step(0, "When", text))


def _job(scope_id: str, scope_name: str, *scenarios: Scenario, engine: str = "midscene", assertion_votes: int = 1,
         timeout_s: float = 300.0, target: Target = DESKTOP) -> Job:
    """期望里的一个 Job。engine、投票数、预算与目标的缺省是这个文件多数输入下的值（midscene、1、桌面 300 秒、桌面网页）；
    plan 不访问任何 AWS 服务，设备请求恒为 None。"""
    return Job(scope_id=scope_id, scope_name=scope_name, engine=engine, scenarios=scenarios, assertion_votes=assertion_votes,
               timeout_s=timeout_s, target=target, device_request=None)


def _own_job(scenario: Scenario, **fields) -> Job:
    """没有标 @scope 的 scenario 自成的 Job：scope 标识是 scenario 的标识，scope 名是它的标题。"""
    return _job(scenario.id, scenario.name, scenario, **fields)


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
    # 两个未标 scope 的 scenario → 各自单元素 job；background 的 step 前插在每个 scenario 的开头
    assert typed(jobs) == [
        _own_job(_scenario("t.feature:4", "s1", _step(0, "Given", '"https://x"'), _step(1, "When", '"做事"'))),
        _own_job(_scenario("t.feature:6", "s2", _step(0, "Given", '"https://x"'), _step(1, "When", '"做别的"')))]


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
    # 2 行 → 2 scenario → 2 job（未标 scope）；占位符已插值（引号是 step 自然语言写法的一部分）；name 含 example 标识，可区分；
    # id 各自不同（example 行号消歧）
    assert typed(jobs) == [
        _own_job(_scenario("t.feature:2:7", "登录 admin [@7]", _step(0, "When", '"以 admin 登录"'), _step(1, "Then", '"欢迎 admin"'))),
        _own_job(_scenario("t.feature:2:8", "登录 user [@8]", _step(0, "When", '"以 user 登录"'), _step(1, "Then", '"欢迎 user"')))]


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
    # 两个 Rule 各一 scenario → 两个独立 job（未标 scope、不该塌成一个）；id 是真实行号（行号回查失败时是 :None），两个各异（不撞名）
    assert typed(jobs) == [_own_job(_when("t.feature:3", "r1s1", '"做事A"')), _own_job(_when("t.feature:6", "r2s1", '"做事B"'))]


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
    # 形如 x.feature:<行号>，行号是 Scenario 所在的第 3 行
    assert typed(jobs) == [_own_job(_when("x.feature:3", "rs", '"做事"'))]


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
    assert typed(jobs) == [
        _own_job(_scenario("t.feature:2", "表", _step(0, "Given", "一个表",
                                                     StepArgument(kind="dataTable", content=None, rows=(("h1", "h2"), ("a", "b")))))),
        _own_job(_scenario("t.feature:6", "文档", _step(0, "Given", "一段文档",
                                                       StepArgument(kind="docString", content="行1\n行2", rows=None))))]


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
    # 严格书写顺序，不重排
    assert typed(jobs) == [_own_job(_scenario(
        "t.feature:2", "乱序", _step(0, "Given", '"https://x"'), _step(1, "Then", '"没有错误"'), _step(2, "When", '"搜索"'),
        _step(3, "Then", '"进入页面"')))]


# 跨文件合并同一个 @scope 时的 warning（a.feature 与 b.feature 都标 @scope:shared）
_MERGE_WARNING = ("scope 'shared' 跨 2 个 feature 文件合并（a.feature, b.feature）：这些文件的 scenario 将串行共享同一会话。"
                  "若非有意，检查是否 @scope 撞名。")


# ---- 跨文件相同 @scope 合并（+ warning）----
def test_cross_file_scope_merge_warns(caplog):
    fa = FeatureSource("a.feature", "Feature: A\n  @scope:shared\n  Scenario: a1\n    When \"x\"\n")
    fb = FeatureSource("b.feature", "Feature: B\n  @scope:shared\n  Scenario: b1\n    When \"y\"\n")
    with caplog.at_level(logging.WARNING, logger="gherkai_core.scope"):
        jobs = plan([fa, fb], CFG)
    # 合并成一个 scope，两个文件的成员按给出的先后排
    assert typed(jobs) == [_job("shared", "shared", _when("a.feature:3", "a1", '"x"'), _when("b.feature:3", "b1", '"y"'))]
    assert [(r.name, r.levelname, r.getMessage()) for r in caplog.records] == [("gherkai_core.scope", "WARNING", _MERGE_WARNING)]


# ---- 重复 uri → 报错（接口违约，与上面跨文件 @scope 合并正交：那是 warning、这是 error）----
def test_duplicate_uri_errors():
    f = FeatureSource("dup.feature", "Feature: D\n  Scenario: s\n    When \"x\"\n")
    # 同一文件喂两遍属调用方 bug，fail-fast
    assert outcome(plan, [f, f], CFG) == Raised(
        FeatureContractError, "同一个 .feature 给了两次：'dup.feature'（重复会让两份的 scenario 编号撞在一起、结果错乱）。每个文件只给一次。")


def test_distinct_uri_ok():
    # 不同 uri（即便内容相同）→ 不报错（是两份独立 feature，不是重复传同一份）
    fa = FeatureSource("a.feature", "Feature: A\n  Scenario: s\n    When \"x\"\n")
    fb = FeatureSource("b.feature", "Feature: B\n  Scenario: s\n    When \"x\"\n")
    assert typed(plan([fa, fb], CFG)) == [_own_job(_when("a.feature:2", "s", '"x"')), _own_job(_when("b.feature:2", "s", '"x"'))]


# ---- @timeout tag（ADR 0019，与 @engine 同构）：tag 优先、缺省兜底、冲突/非法值报错 ----
def test_timeout_tag_sets_job_budget():
    jobs = _plan(
        """Feature: F
  @scope:x @timeout:60
  Scenario: a
    When "x"
"""
    )
    assert typed(jobs) == [_job("x", "x", _when("t.feature:3", "a", '"x"'), timeout_s=60.0)]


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
    # tag 优先于缺省；未标的走缺省
    assert typed(jobs) == [_job("x", "x", _when("t.feature:3", "a", '"x"'), timeout_s=60.0),
                           _own_job(_when("t.feature:5", "b", '"y"'), timeout_s=120.0)]


def test_timeout_absent_and_unspecified_default_falls_back_by_target():
    # 无 tag、未指定显式值（default_job_timeout_s=None）→ 按目标补缺省：桌面 300（ADR 0034「job timeout」节；曾是「不超时」）
    jobs = _plan('Feature: F\n  Scenario: s\n    When "x"\n')
    assert typed(jobs) == [_own_job(_when("t.feature:2", "s", '"x"'), timeout_s=300.0, target=DESKTOP)]


# ---- 按目标解析 timeout 的真值表（ADR 0034「job timeout」节 ①②③；0051 决策 2；0054 决策十；0025「timeout 解析」）----
DEVICE_SCOPE = 'Feature: F\n  @scope:d @device:android\n  Scenario: a\n    When "x"\n'
DESKTOP_SCOPE = 'Feature: F\n  @scope:w\n  Scenario: a\n    When "x"\n'


def _cfg(**kw) -> PlanConfig:
    base = dict(default_engine="midscene", default_device_job_timeout_s=1500.0, min_device_job_timeout_s=780.0)
    base.update(kw)
    return PlanConfig(**base)


def _desktop_job(timeout_s: float) -> Job:
    """`DESKTOP_SCOPE` 一类输入（第 3 行的 scenario a 归桌面 scope w）得出的 Job。"""
    return _job("w", "w", _when("t.feature:3", "a", '"x"'), timeout_s=timeout_s)


def _device_job(timeout_s: float) -> Job:
    """`DEVICE_SCOPE` 一类输入（第 3 行的 scenario a 归 Android 网页 scope d）得出的 Job。"""
    return _job("d", "d", _when("t.feature:3", "a", '"x"'), timeout_s=timeout_s, target=ANDROID)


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
    job_of = {DESKTOP_SCOPE: _desktop_job, DEVICE_SCOPE: _device_job}[text]
    assert typed(_plan(text, cfg=cfg)) == [job_of(expected)]


def test_timeout_tag_wins_over_explicit_default_and_passes_device_floor():
    jobs = _plan('Feature: F\n  @scope:d @device:android @timeout:780\n  Scenario: a\n    When "x"\n',
                 cfg=_cfg(default_job_timeout_s=2000.0))
    assert typed(jobs) == [_device_job(780.0)]  # tag 优先于显式值；等于下限通过


# 设备 scope 'd' 的 @timeout:779 低于下限时说明的前一半，各条改法接在它之后
_TAG_BELOW_FLOOR = ("scope 'd' 的 job 墙钟预算 779 秒（来自 @timeout:779）低于设备目标的下限 780 秒：获取设备就可能用掉大部分预算，"
                    "还没开始执行就会被判超时。请把 @timeout 调到至少 780 秒，或去掉这个 tag")
# 设备 scope 'd' 的 --default-job-timeout 300 低于下限时的整句
_EXPLICIT_300_BELOW_FLOOR = ("scope 'd' 的 job 墙钟预算 300 秒（来自 --default-job-timeout 300）低于设备目标的下限 780 秒："
                             "获取设备就可能用掉大部分预算，还没开始执行就会被判超时。请把 --default-job-timeout 调到至少 780 秒或不给它"
                             "（设备 scope 走缺省 1500 秒）；只想改这个 scope 就在它的场景上标 @timeout:780 或更大。")


@pytest.mark.parametrize("text, cfg, message", [
    ('Feature: F\n  @scope:d @device:android @timeout:779\n  Scenario: a\n    When "x"\n', _cfg(),              # tag 低于下限
     _TAG_BELOW_FLOOR + "、让这个 scope 走目标缺省（1500 秒）。"),
    (DEVICE_SCOPE, _cfg(default_job_timeout_s=300.0), _EXPLICIT_300_BELOW_FLOOR),                                 # 显式正值低于下限
])
def test_device_timeout_below_floor_errors(text, cfg, message):
    assert outcome(_plan, text, cfg=cfg) == Raised(FeatureContractError, message)


def test_device_timeout_below_floor_advice_follows_the_other_source():
    """低于下限的改法要按删掉 tag 后真正接替的来源给：--default-job-timeout 也低于下限时不能只说「删 tag 走缺省」（删了仍被它拒）。"""
    tagged = 'Feature: F\n  @scope:d @device:android @timeout:779\n  Scenario: a\n    When "x"\n'
    assert outcome(_plan, tagged, cfg=_cfg(default_job_timeout_s=300.0)) == Raised(
        FeatureContractError,
        _TAG_BELOW_FLOOR + " 并把 --default-job-timeout 调到至少 780 秒或不给它（设备 scope 走缺省 1500 秒；现在给的 300 秒同样低于下限）。")
    assert outcome(_plan, tagged, cfg=_cfg(default_job_timeout_s=900.0)) == Raised(
        FeatureContractError, _TAG_BELOW_FLOOR + "、改由 --default-job-timeout 900 秒接替。")
    assert outcome(_plan, tagged, cfg=_cfg()) == Raised(FeatureContractError, _TAG_BELOW_FLOOR + "、让这个 scope 走目标缺省（1500 秒）。")
    # 删 tag 后由给 0 取到的上限接替
    assert outcome(_plan, tagged, cfg=_cfg(default_job_timeout_s=0.0)) == Raised(
        FeatureContractError, _TAG_BELOW_FLOOR + "、改由 --default-job-timeout 0 取上限 7200 秒。")
    # 删 tag 后接替的显式值同样通不过（超过上限）
    assert outcome(_plan, tagged, cfg=_cfg(default_job_timeout_s=8000.0)) == Raised(
        FeatureContractError,
        _TAG_BELOW_FLOOR + " 并把 --default-job-timeout 调到不超过 7200 秒或不给它（走目标缺省 1500 秒；现在给的 8000 秒同样超过上限）。")
    # 删 tag 后接替的显式值不是有限数，同样会被拒：不说「走目标缺省（…）」那一种改法
    assert outcome(_plan, tagged, cfg=_cfg(default_job_timeout_s=float("nan"))) == Raised(
        FeatureContractError,
        _TAG_BELOW_FLOOR + " 并把 --default-job-timeout 改为有限数或不给它（走目标缺省 1500 秒；现在给的 nan 不是有限数）。")
    assert outcome(_plan, DEVICE_SCOPE, cfg=_cfg(default_job_timeout_s=300.0)) == Raised(FeatureContractError, _EXPLICIT_300_BELOW_FLOOR)


def test_product_cap_is_one_number_in_core():
    """产品上限是 core 的一个常数、对所有目标相同（ADR 0054 决策十）；设备预算的下限最大为获取预算上界加 180 秒，在上限之内。"""
    from gherkai_core.model import MAX_ACQUIRE_TIMEOUT_S, MAX_JOB_TIMEOUT_S, MIN_DEVICE_JOB_TIMEOUT_EXTRA_S
    assert typed(MAX_JOB_TIMEOUT_S) == 7200.0
    assert MAX_ACQUIRE_TIMEOUT_S + MIN_DEVICE_JOB_TIMEOUT_EXTRA_S <= MAX_JOB_TIMEOUT_S


def _explicit_above_cap(scope: str, value: int) -> str:
    """scope 的 --default-job-timeout value 超过产品上限时的整句。"""
    return (f"scope '{scope}' 的 job 墙钟预算 {value} 秒（来自 --default-job-timeout {value}）超过了上限 7200 秒（一个 job 最长运行 2 小时）。"
            "请把 --default-job-timeout 调到不超过 7200 秒，给 0 即取这个上限；只想改这个 scope 就在它的场景上标 @timeout:N，N 不超过 7200。")


@pytest.mark.parametrize("text, cfg, message", [
    ('Feature: F\n  @scope:w @timeout:7201\n  Scenario: a\n    When "x"\n', _cfg(),                                # 桌面 tag
     "scope 'w' 的 job 墙钟预算 7201 秒（来自 @timeout:7201）超过了上限 7200 秒（一个 job 最长运行 2 小时）。"
     "请把 @timeout 调到不超过 7200 秒，或去掉这个 tag、让这个 scope 走目标缺省（300 秒）。"),
    ('Feature: F\n  @scope:d @device:android @timeout:7201\n  Scenario: a\n    When "x"\n', _cfg(),                    # 设备 tag
     "scope 'd' 的 job 墙钟预算 7201 秒（来自 @timeout:7201）超过了上限 7200 秒（一个 job 最长运行 2 小时）。"
     "请把 @timeout 调到不超过 7200 秒，或去掉这个 tag、让这个 scope 走目标缺省（1500 秒）。"),
    (DESKTOP_SCOPE, _cfg(default_job_timeout_s=7201.0), _explicit_above_cap("w", 7201)),                              # 桌面显式值
    (DEVICE_SCOPE, _cfg(default_job_timeout_s=7201.0), _explicit_above_cap("d", 7201)),                               # 设备显式值
    (DEVICE_SCOPE, _cfg(default_job_timeout_s=8880.0), _explicit_above_cap("d", 8880)),                               # 原先设备可到 8880
])
def test_effective_budget_above_product_cap_errors(text, cfg, message):
    """有效预算超过产品上限即拒（ADR 0054 决策十）：tag 与显式正值、桌面与设备同一处理。"""
    assert outcome(_plan, text, cfg=cfg) == Raised(FeatureContractError, message)


def test_product_cap_advice_follows_the_source():
    """超过上限的改法按来源给：tag 超限时说清删掉 tag 后由谁接替；显式值超限时提示给 0 即取上限。"""
    tagged = 'Feature: F\n  @scope:w @timeout:9000\n  Scenario: a\n    When "x"\n'
    tag_above_cap = "scope 'w' 的 job 墙钟预算 9000 秒（来自 @timeout:9000）超过了上限 7200 秒（一个 job 最长运行 2 小时）。请把 @timeout 调到不超过 7200 秒"
    assert outcome(_plan, tagged, cfg=_cfg()) == Raised(FeatureContractError, tag_above_cap + "，或去掉这个 tag、让这个 scope 走目标缺省（300 秒）。")
    assert outcome(_plan, tagged, cfg=_cfg(default_job_timeout_s=600.0)) == Raised(
        FeatureContractError, tag_above_cap + "，或去掉这个 tag、改由 --default-job-timeout 600 秒接替。")
    assert outcome(_plan, DESKTOP_SCOPE, cfg=_cfg(default_job_timeout_s=9000.0)) == Raised(FeatureContractError, _explicit_above_cap("w", 9000))


def test_unused_explicit_default_is_not_checked_against_the_cap():
    """被 @timeout 盖住、没有生效的缺省值不检查（ADR 0054 决策十）：tag 照常通过，没有 tag 的 scope 才因超限被拒。"""
    tagged = 'Feature: F\n  @scope:w @timeout:1500\n  Scenario: a\n    When "x"\n'
    assert typed(_plan(tagged, cfg=_cfg(default_job_timeout_s=9000.0))) == [_desktop_job(1500.0)]
    jobs = _plan('Feature: F\n  @scope:d @device:android @timeout:1500\n  Scenario: a\n    When "x"\n',
                 cfg=_cfg(default_job_timeout_s=9000.0))
    assert typed(jobs) == [_device_job(1500.0)]
    got = outcome(_plan, tagged + '  @scope:other\n  Scenario: b\n    When "y"\n', cfg=_cfg(default_job_timeout_s=9000.0))
    assert got == Raised(FeatureContractError, _explicit_above_cap("other", 9000))


def test_device_default_itself_is_not_checked_against_floor():
    # 目标缺省自身不过下限校验（构造 default_device < min 的 config 验证不抛）
    jobs = _plan(DEVICE_SCOPE, cfg=_cfg(default_device_job_timeout_s=100.0, min_device_job_timeout_s=780.0))
    assert typed(jobs) == [_device_job(100.0)]


@pytest.mark.parametrize("bad, shown", [(float("inf"), "inf"), (float("nan"), "nan")])
def test_default_timeout_must_be_finite(bad, shown):
    assert outcome(_plan, DESKTOP_SCOPE, cfg=_cfg(default_job_timeout_s=bad)) == Raised(
        FeatureContractError, f"--default-job-timeout 须为有限数，收到 {shown}；要用最长的预算（7200 秒）给 0。")


def test_plan_config_defaults_derive_from_builtin_acquire_budget():
    """PlanConfig 自带的设备缺省与下限按内建获取预算 600 推出（加 900 / 加 180，ADR 0051 决策 2）；桌面缺省 300。"""
    assert typed(PlanConfig(default_engine="midscene")) == PlanConfig(
        default_engine="midscene", default_assertion_votes=1, default_job_timeout_s=None, default_desktop_job_timeout_s=300.0,
        default_device_job_timeout_s=1500.0, min_device_job_timeout_s=780.0, apps={})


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
    assert typed(jobs) == [_job("s", "s", _when("t.feature:3", "a", '"x"'), _when("t.feature:6", "b", '"y"'), timeout_s=1500.0,
                                target=IOS)]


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
    # 任一成员标了，整个 scope 生效；plan 形态不带设备请求
    assert typed(jobs) == [
        _job("s", "s", _when("t.feature:3", "a", '"x"'), _when("t.feature:6", "b", '"y"'), timeout_s=1500.0, target=SHOP_ON_ANDROID),
        _own_job(_when("t.feature:9", "c", '"z"'), timeout_s=1500.0, target=IOS),
        _own_job(_when("t.feature:11", "d", '"w"'), timeout_s=300.0, target=DESKTOP)]


@pytest.mark.parametrize("device", [d for d in TARGET_DEVICES if d != "desktop"])
def test_device_tag_accepts_every_target_device_but_desktop(device):
    """@device 的合法取值取自目标的 device（model 的 TARGET_DEVICES）里除桌面之外的各项：每一个都归约成该设备上的网页目标。"""
    jobs = _plan(f'Feature: F\n  @device:{device}\n  Scenario: a\n    When "x"\n', cfg=_cfg())
    assert typed(jobs) == [_own_job(_when("t.feature:3", "a", '"x"'), timeout_s=1500.0,
                                    target=Target(device=device, ui_kind="web", app=None))]


# @device 的合法取值：目标的 device（model 的 TARGET_DEVICES，它与字面量整份相等的断言在 test_target.py）里除桌面之外的各项
_DEVICE_TAG_VALUES = tuple(d for d in TARGET_DEVICES if d != "desktop")
# 没有标 @scope、在第 3 行的 scenario a 上 @device 取值不对，与 @app:shop 没有标 @device 的两句拒绝说明。两句里列出 @device 的
# 各个合法取值，按 _DEVICE_TAG_VALUES 拼出
_BAD_DEVICE = ("scope 't.feature:3' 的 @device:{value} 不是 " + " 或 ".join(_DEVICE_TAG_VALUES)
               + "：请改为这两个值之一；桌面网页不标 @device。")
_APP_WITHOUT_DEVICE = ("scope 't.feature:3' 标了 @app:shop 却没有标 @device：应用目标只在 Android 或 iOS 设备上，请加 "
                       + " 或 ".join(f"@device:{d}" for d in _DEVICE_TAG_VALUES) + "。")


def test_device_and_app_rejections_name_every_device_tag_value():
    """@device 取值不对与 @app 没有标 @device 的两句拒绝说明里写着 @device 的各个合法取值：给目标的 device 加值而说明没有跟着改时，
    这里失败。"""
    assert outcome(_plan, 'Feature: F\n  @device:foo\n  Scenario: a\n    When "x"\n', cfg=_cfg()) == Raised(
        FeatureContractError, _BAD_DEVICE.format(value="foo"))
    assert outcome(_plan, 'Feature: F\n  @app:shop\n  Scenario: a\n    When "x"\n', cfg=_cfg(apps=APPS)) == Raised(
        FeatureContractError, _APP_WITHOUT_DEVICE)


def test_feature_level_device_tag_is_inherited():
    jobs = _plan('@device:android\nFeature: F\n  Scenario: a\n    When "x"\n  Scenario: b\n    When "y"\n', cfg=_cfg())
    assert typed(jobs) == [_own_job(_when("t.feature:3", "a", '"x"'), timeout_s=1500.0, target=ANDROID),
                           _own_job(_when("t.feature:5", "b", '"y"'), timeout_s=1500.0, target=ANDROID)]


@pytest.mark.parametrize("text, message", [
    ('Feature: F\n  @scope:s @device:android\n  Scenario: a\n    When "x"\n  @scope:s @device:ios\n  Scenario: b\n    When "y"\n',
     "scope 's' 出现多个 @device 值 ['android', 'ios']：同一 scope 共享一个会话，不能既在一种设备上又在另一种设备上执行，拒绝运行。"),
    ('Feature: F\n  @scope:s @device:android @app:shop\n  Scenario: a\n    When "x"\n  @scope:s @app:pay\n  Scenario: b\n    When "y"\n',
     "scope 's' 出现多个 @app 值 ['shop', 'pay']：同一 scope 共享一个会话，一个会话里只能是一个应用，拒绝运行。"),
    ('Feature: F\n  @device:desktop\n  Scenario: a\n    When "x"\n', _BAD_DEVICE.format(value="desktop")),
    ('Feature: F\n  @device:foo\n  Scenario: a\n    When "x"\n', _BAD_DEVICE.format(value="foo")),
    ('Feature: F\n  @app:shop\n  Scenario: a\n    When "x"\n', _APP_WITHOUT_DEVICE),
    ('Feature: F\n  @device:android @app:nope\n  Scenario: a\n    When "x"\n',
     "scope 't.feature:3' 的 @app:nope 在项目配置的 [apps] 里查不到：请在 gherkai.toml 的 [apps.nope] 下给出该应用在各平台的安装包与包名。"),
    ('Feature: F\n  @device:ios @app:pay\n  Scenario: a\n    When "x"\n',
     "scope 't.feature:3' 的 @app:pay 在 [apps] 里没有 ios 平台的条目：请在 gherkai.toml 的 [apps.pay.ios] 下给出安装包与包名或 bundle id。"),
])
def test_device_and_app_tag_violations_error(text, message):
    assert outcome(_plan, text, cfg=_cfg(apps=APPS)) == Raised(FeatureContractError, message)


def test_plan_select_keeps_target_and_target_based_timeout():
    """select 不变量扩到目标（ADR 0041 决策一经 0025）：筛掉带 tag 的成员后，Job.target 与按目标得出的 timeout_s 与全量解析逐字一致；
    被整组筛空的 scope 里即便有 @device 冲突也不拦本次迭代。"""
    text = ("Feature: F\n"
            "  @scope:s @device:android @app:shop\n  Scenario: a\n    When \"x\"\n"
            "  @scope:s\n  Scenario: b\n    When \"y\"\n"
            "  @scope:bad @device:android\n  Scenario: c\n    When \"z\"\n"
            "  @scope:bad @device:ios\n  Scenario: d\n    When \"w\"\n")
    cfg = _cfg(apps=APPS)
    assert outcome(plan, [FeatureSource("t.feature", text)], cfg) == Raised(
        FeatureContractError,
        "scope 'bad' 出现多个 @device 值 ['android', 'ios']：同一 scope 共享一个会话，不能既在一种设备上又在另一种设备上执行，拒绝运行。")
    jobs = plan([FeatureSource("t.feature", text)], cfg, select=lambda p, scope_id: p.scenario.name == "b")
    assert typed(jobs) == [_job("s", "s", _when("t.feature:6", "b", '"y"'), timeout_s=1500.0, target=SHOP_ON_ANDROID)]


def test_timeout_conflict_errors():
    got = outcome(_plan, """Feature: F
  @scope:x @timeout:60
  Scenario: c1
    When "x"
  @scope:x @timeout:90
  Scenario: c2
    When "y"
""")
    assert got == Raised(FeatureContractError, "scope 'x' 出现多个 @timeout 值 ['60', '90']：同一 scope 只能有一个 job 墙钟预算，拒绝运行。")


# @scope:x 的 @timeout 取值不是正数时的整句（raw 是 tag 里写的原文）
_TIMEOUT_NOT_POSITIVE = ("scope 'x' 的 @timeout:{raw} 须为正数秒。要走缺省预算就删掉这个 tag：删掉后由 --default-job-timeout（给了的话）"
                         "或目标缺省接替（桌面 300 秒、设备 1500 秒）；要用最长的预算就标 @timeout:7200。")


def test_timeout_invalid_values_error():
    # 非数字 / 非正数都拒（标了 tag 就得给出预算——想走缺省就删 tag）
    assert outcome(_plan, 'Feature: F\n  @scope:x @timeout:abc\n  Scenario: a\n    When "x"\n') == Raised(
        FeatureContractError, "scope 'x' 的 @timeout:abc 不是数字：须为正数秒。")
    # 删 tag 后谁接替说全
    assert outcome(_plan, 'Feature: F\n  @scope:x @timeout:0\n  Scenario: a\n    When "x"\n') == Raised(
        FeatureContractError, _TIMEOUT_NOT_POSITIVE.format(raw="0"))


@pytest.mark.parametrize("raw", ["nan", "inf", "1e400"])  # 1e400 溢出成 inf
def test_timeout_non_finite_values_error(raw: str):
    # float() 收 nan/inf（不抛 ValueError）且都不满足 <=0 → 须显式拒：下游推进器一律用 `>` 比较 deadline，
    # nan/inf 会让超时保护静默失效（标了 tag 却永不超时，正是 ADR 0019 声明预算语义要拒的形态）。
    assert outcome(_plan, f'Feature: F\n  @scope:x @timeout:{raw}\n  Scenario: a\n    When "x"\n') == Raised(
        FeatureContractError, _TIMEOUT_NOT_POSITIVE.format(raw=raw))


# ---- 同一 scope 多个不同 engine → 报错 ----
def test_engine_conflict_errors():
    got = outcome(_plan, """Feature: F
  @scope:x @engine:midscene
  Scenario: c1
    When "x"
  @scope:x @engine:novaact
  Scenario: c2
    When "y"
""")
    assert got == Raised(
        FeatureContractError,
        "scope 'x' 出现多个 @engine 值 ['midscene', 'novaact']：同一 scope 跨引擎在物理上自相矛盾（共享会话又是两个不共享的会话），拒绝运行。")


# ---- 一个 scenario 多个不同 @scope 值（feature 级传播 + scenario 级）→ 报错 ----
def test_multi_scope_errors():
    got = outcome(_plan, """@scope:outer
Feature: F
  @scope:inner
  Scenario: d1
    When "x"
""")
    assert got == Raised(
        FeatureContractError,
        "scenario 't.feature:4' 解析出多个 @scope 值 ['outer', 'inner']：一个 scenario 只能属一个 scope（会话边界）。"
        "检查 feature 级 @scope 传播是否与 scenario 级 @scope 冲突。")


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
    # feature 级 @scope 让整个文件归一个 scope
    assert typed(jobs) == [_job("whole", "whole", _when("t.feature:3", "s1", '"x"'), _when("t.feature:5", "s2", '"y"'))]


# ---- scope 缺省 engine → 用 defaultEngine ----
def test_engine_default():
    jobs = _plan("Feature: F\n  Scenario: s\n    When \"x\"\n")
    assert typed(jobs) == [_own_job(_when("t.feature:2", "s", '"x"'), engine="midscene")]  # 缺省
    jobs2 = _plan("Feature: F\n  Scenario: s\n    When \"x\"\n", cfg=PlanConfig(default_engine="novaact"))
    assert typed(jobs2) == [_own_job(_when("t.feature:2", "s", '"x"'), engine="novaact")]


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
    # 未标 scope 的 Outline 展开 → 2 个独立 job；scope_id 不撞（继承 scenario_id 的 example 消歧）
    assert typed(jobs) == [_own_job(_when("t.feature:2:6", "o 1 [@6]", '"做 1"')), _own_job(_when("t.feature:2:7", "o 2 [@7]", '"做 2"'))]


# ---- scope_id 命名空间：@scope 的值撞上未标 scenario 的 id → 报错（ADR 0025：撞 id 就是静默灾难）----
# @scope 的值撞上编号 id 的 scenario 时的整句
_SCOPE_ID_TAKEN = ("@scope 的值和某条 scenario 的编号相同：{id}。没标 @scope 的 scenario 用自己的编号（文件:行号）当会话名，"
                   "撞上会把两条 scenario 并进同一个会话、运行结果互相覆盖。给这个 @scope 换个名字。")


def test_named_scope_colliding_with_unlabeled_scenario_id_errors():
    """未标 scope 的 scenario 拿自己的 id 当 scope_id；@scope 标成同一个字符串，两组就派生出同一个 scope_id。

    曾静默并成一个 job（即一个共享会话）、同文件内连跨文件合并 warning 都不打；scope_id 是下游主键
    （状态 Map / 结果文件 / claim），撞上等于丢结果，故 fail-fast。
    """
    # `Scenario: plain` 在第 2 行 → 它的 scope_id 是 t.feature:2
    got = outcome(_plan, """Feature: T
  Scenario: plain
    When "x"
  @scope:t.feature:2
  Scenario: hijack
    When "y"
""")
    assert got == Raised(FeatureContractError, _SCOPE_ID_TAKEN.format(id="t.feature:2"))


def test_scope_id_collision_errors_regardless_of_order():
    """named 在前、未标在后同样报错——判定不依赖遍历顺序。

    曾用一张 key→bool 边表记「是否 named」，撞键时被后写的成员覆盖：顺序一反，scope_name 就从机器键摆到
    某成员的标题，跨文件那条 warning 也被吞掉。
    """
    # `Scenario: plain` 在第 5 行
    got = outcome(_plan, """Feature: T
  @scope:t.feature:5
  Scenario: hijack
    When "x"
  Scenario: plain
    When "y"
""")
    assert got == Raised(FeatureContractError, _SCOPE_ID_TAKEN.format(id="t.feature:5"))


@pytest.mark.parametrize("named_first", [True, False])
def test_scope_id_collision_across_files_errors(named_first: bool):
    """跨文件同构输入：两种 features 顺序都报错（此前只有「未标在前」那种顺序才打得出 warning）。"""
    fa = FeatureSource("a.feature", 'Feature: A\n  @scope:b.feature:2\n  Scenario: a1\n    When "x"\n')
    fb = FeatureSource("b.feature", 'Feature: B\n  Scenario: b1\n    When "y"\n')  # b1 在第 2 行
    assert outcome(plan, [fa, fb] if named_first else [fb, fa], CFG) == Raised(
        FeatureContractError, _SCOPE_ID_TAKEN.format(id="b.feature:2"))


def test_scope_id_collision_errors_even_when_narrowed_away():
    """撞名检测在施加 select 之前：收窄到只执行 named 那个 scope 也照样退——撞的是 scope_id 命名空间，不是本次运行哪几条。

    与「整组被筛空的 scope 其 @engine/@timeout 冲突不拦本次迭代」相反，属对全量成员 fail-fast 那一族（同 _scope_key）。
    """
    f = FeatureSource(
        "t.feature",
        'Feature: T\n  Scenario: plain\n    When "x"\n  @scope:t.feature:2\n  Scenario: hijack\n    When "y"\n',
    )
    assert outcome(plan, [f], CFG, select=lambda p, k: p.scenario.name == "hijack") == Raised(
        FeatureContractError, _SCOPE_ID_TAKEN.format(id="t.feature:2"))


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
    assert typed(jobs) == [_job("s1", "s1", _when("t.feature:3", "tagged", '"x"')),
                           _job("t.feature:3", "t.feature:3", _when("t.feature:6", "other", '"y"'))]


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
    # c2 未标也继承
    assert typed(jobs) == [_job("s", "s", _when("t.feature:3", "c1", '"x"'), _when("t.feature:6", "c2", '"y"'), engine="novaact")]


# ---- assertion_votes：PlanConfig 缺省贯穿进每个 Job（ADR 0014）----
def test_assertion_votes_default_is_one():
    jobs = _plan("Feature: F\n  Scenario: s\n    Then \"对吗\"\n")  # CFG 未设 → 默认 1
    assert typed(jobs) == [_own_job(_scenario("t.feature:2", "s", _step(0, "Then", '"对吗"')), assertion_votes=1)]


def test_assertion_votes_from_config_propagates_to_all_jobs():
    cfg = PlanConfig(default_engine="midscene", default_assertion_votes=3)
    jobs = plan(
        [FeatureSource("t.feature", "Feature: F\n  Scenario: a\n    Then \"x\"\n  Scenario: b\n    Then \"y\"\n")],
        cfg,
    )
    # 缺省值贯穿到每个 job
    assert typed(jobs) == [_own_job(_scenario("t.feature:2", "a", _step(0, "Then", '"x"')), assertion_votes=3),
                           _own_job(_scenario("t.feature:4", "b", _step(0, "Then", '"y"')), assertion_votes=3)]


# ---- 步骤关键字判不出 → fail-fast（ADR 0025：keyword 只决定派发,判不出就拒绝猜）----


def test_star_step_keyword_fails_fast():
    """`*` 步骤 type='Unknown'（gherkin 实测）→ FeatureContractError,不静默兜底成 Given（假绿方向的错标）。"""
    from gherkai_core.errors import FeatureContractError
    from gherkai_core.parse import parse_feature

    with pytest.raises(FeatureContractError, match="关键字无法判定"):
        parse_feature("x.feature", "Feature: t\n  Scenario: s\n    * 页面显示 OpenAI 词条\n")


def test_leading_and_keyword_fails_fast():
    """无前驱非连接词的首条 And 同判不出 → FeatureContractError;有前驱的 And 正常继承不受影响。"""
    from gherkai_core.errors import FeatureContractError
    from gherkai_core.parse import parse_feature

    with pytest.raises(FeatureContractError, match="关键字无法判定"):
        parse_feature("y.feature", "Feature: t\n  Scenario: s\n    And 先看一眼\n")
    r = parse_feature("z.feature", "Feature: t\n  Scenario: s\n    Given 打开页面\n    And 再看一眼\n")
    # 继承前驱,照常
    assert typed(r) == [ParsedScenario(
        scenario=_scenario("z.feature:2", "s", _step(0, "Given", "打开页面"), _step(1, "Given", "再看一眼")), tags=(), uri="z.feature")]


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
    a, b, c = _when("t.feature:3", "a", '"x"'), _when("t.feature:6", "b", '"y"'), _when("t.feature:9", "c", '"z"')
    all_jobs = plan([FeatureSource("t.feature", text)], CFG)
    assert typed(all_jobs) == [_job("s1", "s1", a, b), _own_job(c)]
    smoke = plan([FeatureSource("t.feature", text)], CFG, select=lambda p, scope_id: "@smoke" in p.tags)
    # named scope s1 只带被选中的 a；c 自成 scope；b 被筛掉
    assert typed(smoke) == [_job("s1", "s1", a), _own_job(c)]
    assert typed(plan([FeatureSource("t.feature", text)], CFG, select=lambda p, scope_id: False)) == []
    # scope_id 一并传给谓词：按分组键选整个 named scope（@scope 值）——业务概念不从 tags 反推
    s1 = plan([FeatureSource("t.feature", text)], CFG, select=lambda p, scope_id: scope_id == "s1")
    assert typed(s1) == [_job("s1", "s1", a, b)]

    # 不变量：筛选只减少运行哪几条——scope 的 engine/timeout 按**全量**成员解析（曾在分组前筛：筛掉带 tag 的成员后
    # 剩下的静默回落到缺省引擎/预算，迭代结论对全量运行不成立）
    text2 = ("Feature: F\n"
             "  @scope:s @engine:novaact @timeout:900\n  Scenario: a\n    When \"x\"\n"
             "  @scope:s\n  Scenario: b\n    When \"y\"\n")
    cfg = PlanConfig(default_engine="midscene", default_job_timeout_s=300.0)
    jobs = plan([FeatureSource("t.feature", text2)], cfg, select=lambda p, scope_id: p.scenario.name == "b")
    assert typed(jobs) == [_job("s", "s", _when("t.feature:6", "b", '"y"'), engine="novaact", timeout_s=900.0)]


def test_plan_select_dropped_scope_does_not_block_iteration():
    """整组被筛掉的 scope 里的 tag 冲突不拦本次迭代（空组在解析 engine/timeout 之前跳过）；
    但「一个 scenario 多个 @scope」仍对全量 fail-fast（_scope_key 在分组时对每个 scenario 校验）。"""
    text = ("Feature: F\n"
            "  @scope:bad @engine:novaact\n  Scenario: a\n    When \"x\"\n"
            "  @scope:bad @engine:midscene\n  Scenario: b\n    When \"y\"\n"
            "  Scenario: c\n    When \"z\"\n")
    assert outcome(plan, [FeatureSource("t.feature", text)], CFG) == Raised(
        FeatureContractError,
        "scope 'bad' 出现多个 @engine 值 ['novaact', 'midscene']：同一 scope 跨引擎在物理上自相矛盾（共享会话又是两个不共享的会话），拒绝运行。")
    jobs = plan([FeatureSource("t.feature", text)], CFG, select=lambda p, scope_id: p.scenario.name == "c")
    assert typed(jobs) == [_own_job(_when("t.feature:8", "c", '"z"'))]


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


def _outline_scenarios(rows: range, *, uri: str = "t.feature", scope: str | None = None) -> list[Scenario]:
    """`_outline` 第一个 Examples 块里 rows 这几行展开出的 scenario：Outline 在第 2 行（给了 scope 时在第 3 行），Examples 的第 i 行
    数据在它之后第 4 + i 行。"""
    outline_line = 3 if scope else 2
    return [_when(f"{uri}:{outline_line}:{outline_line + 4 + i}", f"o {i} [@{outline_line + 4 + i}]", f'"做 {i}"') for i in rows]


def test_run_size_caps_are_core_constants():
    """两个数是 core 常量（不经 PlanConfig 传入）：job 数 500、标识 255 字节。"""
    from dataclasses import fields

    from gherkai_core.model import MAX_ID_BYTES, MAX_JOBS_PER_RUN
    assert (typed(MAX_JOBS_PER_RUN), typed(MAX_ID_BYTES)) == (500, 255)
    assert not {f.name for f in fields(PlanConfig)} & {"max_jobs", "max_jobs_per_run", "max_id_bytes"}


# 一个 run 有 501 个 job 时的整句
_TOO_MANY_JOBS = ("这个 run 有 501 个 job，超过了一个 run 的上限 500 个（一个 scope 是一个 job，没有标 @scope 的 scenario 各自是一个 job）。"
                  "请拆成至少 2 个 run 分别执行：用 --scope 或 --tags 每次选其中一部分，或把 .feature 文件分开给出。")


def test_run_with_500_jobs_passes_and_501_is_rejected_with_count_and_cap():
    assert typed(_plan(_outline(500))) == [_own_job(sc) for sc in _outline_scenarios(range(500))]
    assert outcome(_plan, _outline(501)) == Raised(FeatureContractError, _TOO_MANY_JOBS)


def test_job_count_is_the_number_after_selection():
    """job 数按筛选之后的计：全量 501 个、筛掉一个之后 500 个即通过；不筛仍被拒。"""
    text = _outline(500, extra_tagged_rows=1)
    assert outcome(_plan, text) == Raised(FeatureContractError, _TOO_MANY_JOBS)
    jobs = plan([FeatureSource("t.feature", text)], CFG, select=lambda p, scope_id: "@extra" not in p.tags)
    assert typed(jobs) == [_own_job(sc) for sc in _outline_scenarios(range(500))]


def test_job_count_counts_jobs_not_scenarios():
    """上限管的是 job 数：一个 named scope 里 600 条 scenario 只是一个 job。"""
    assert typed(_plan(_outline(600, scope="big"))) == [_job("big", "big", *_outline_scenarios(range(600), scope="big"))]


def _scope_feature(value: str) -> str:
    return f"Feature: F\n  @scope:{value}\n  Scenario: a\n    When \"x\"\n"


def _scope_too_long(value: str, size: int, files: str) -> str:
    """@scope 的值 value 有 size 字节、超过上限时的整句；files 是说明里列出的、用到它的文件。"""
    return (f"@scope 的值 '{value}' 有 {size} 字节，超过了上限 255 字节（按 UTF-8 编码的字节数计，一个汉字通常占 3 字节）："
            f"请给这个 scope 换一个较短的名字（用到它的文件：{files}）。")


@pytest.mark.parametrize("value", ["s" * 255, "测" * 85], ids=["ascii", "cjk"])  # 255 字节：ASCII 255 个字符；汉字 85 个（每个 3 字节）
def test_scope_value_of_255_bytes_passes(value: str):
    # 原样，不截断
    assert typed(_plan(_scope_feature(value))) == [_job(value, value, _when("t.feature:3", "a", '"x"'))]


@pytest.mark.parametrize("value, size", [("s" * 256, 256), ("测" * 85 + "a", 256), ("测" * 86, 258)],
                         ids=["ascii-256", "cjk-256", "cjk-86-chars"])
def test_scope_value_over_255_bytes_is_rejected_by_bytes_not_chars(value: str, size: int):
    """按 UTF-8 字节数判：汉字 86 个只有 86 个字符，却有 258 字节，同样被拒；说明给出字节数、上限与换短名的办法。"""
    # 指出用到这个 scope 的文件，不指某一行
    assert outcome(_plan, _scope_feature(value)) == Raised(FeatureContractError, _scope_too_long(value, size, "t.feature"))


def test_long_scope_value_names_the_files_not_a_tagged_line():
    """@scope 标在 Feature 行上、跨两个文件合并时，说明列出用到它的各个文件，不说 tag 标在哪条 scenario 上。"""
    value = "s" * 256
    fa = FeatureSource("a.feature", f"@scope:{value}\nFeature: A\n  Scenario: a1\n    When \"x\"\n")
    fb = FeatureSource("b.feature", _scope_feature(value))
    assert outcome(plan, [fa, fb], CFG) == Raised(FeatureContractError, _scope_too_long(value, 256, "a.feature、b.feature"))
    # 筛选之后只剩 b.feature 的成员：只列要运行的成员所在的文件
    assert outcome(plan, [fa, fb], CFG, select=lambda p, scope_id: p.uri == "b.feature") == Raised(
        FeatureContractError, _scope_too_long(value, 256, "b.feature"))


def _uri_for_id_bytes(total: int, *, unit: str = "a", line_suffix: str = ":2") -> str:
    """凑出一个 uri，让第 2 行的 scenario 标识（<uri>:2）恰为 total 字节。"""
    room = total - len(line_suffix)
    width = len(unit.encode("utf-8"))
    uri = unit * (room // width) + "a" * (room % width)
    assert len((uri + line_suffix).encode("utf-8")) == total
    return uri


UNTAGGED = 'Feature: F\n  Scenario: s\n    When "x"\n'      # scenario 在第 2 行
TAGGED = 'Feature: F\n  @scope:short\n  Scenario: s\n    When "x"\n'  # scenario 在第 3 行


def _scenario_id_too_long(scenario_id: str, size: int) -> str:
    """scenario 的标识 scenario_id 有 size 字节、超过上限时的整句。"""
    return (f"scenario '{scenario_id}' 的标识有 {size} 字节，超过了上限 255 字节（按 UTF-8 编码的字节数计，一个汉字通常占 3 字节）。"
            "scenario 的标识由 .feature 文件的路径加行号组成，路径取命令行上给出的写法：请在当前目录下用较短的相对路径给出这个文件，"
            "不要给绝对路径；已经是相对路径时，把目录名或文件名改短。@scope 不改变 scenario 的标识，不能用来缩短它。")


@pytest.mark.parametrize("unit", ["a", "路"], ids=["ascii", "cjk"])
def test_scenario_id_of_255_bytes_passes(unit: str):
    uri = _uri_for_id_bytes(255, unit=unit)
    assert typed(_plan(UNTAGGED, uri=uri)) == [_own_job(_when(f"{uri}:2", "s", '"x"'))]


@pytest.mark.parametrize("unit", ["a", "路"], ids=["ascii", "cjk"])
def test_untagged_scenario_id_over_255_bytes_is_rejected_with_the_scenario_advice(unit: str):
    """未标 scope 的 job 的 scope 标识就是它的 scenario 标识：按 scenario 标识的说法报（用较短的相对路径），不说换 scope 名。"""
    uri = _uri_for_id_bytes(256, unit=unit)
    # 改法不要求换目录：换目录执行会连带换掉按当前目录查找的项目配置与 steps 目录
    assert outcome(_plan, UNTAGGED, uri=uri) == Raised(FeatureContractError, _scenario_id_too_long(f"{uri}:2", 256))


def test_multibyte_scenario_id_is_judged_by_bytes():
    """字符数远不到 255、字节数超过 255 的 scenario 标识同样被拒。"""
    uri = "路" * 85  # 255 字节
    assert len(f"{uri}:2") < 255
    assert outcome(_plan, UNTAGGED, uri=uri) == Raised(FeatureContractError, _scenario_id_too_long(f"{uri}:2", 257))


def test_tagged_scenario_with_long_id_is_still_rejected():
    """给超长标识的 scenario 标上 @scope 绕不开：scope 标识短了，scenario 标识不变，照样被拒并给出较短路径的办法。"""
    uri = _uri_for_id_bytes(256, line_suffix=":3")
    # 说明对已标 @scope 的 scenario 同样读得通：不叫它「标上 @scope」
    assert outcome(_plan, TAGGED, uri=uri) == Raised(FeatureContractError, _scenario_id_too_long(f"{uri}:3", 256))
    uri = _uri_for_id_bytes(255, line_suffix=":3")
    assert typed(_plan(TAGGED, uri=uri)) == [_job("short", "short", _when(f"{uri}:3", "s", '"x"'))]


def test_filtered_out_long_scope_and_scenario_are_not_checked():
    """被筛掉的超长 scope 与 scenario 不拦；只查产出的 Job 及其中的 scenario。"""
    long_file = FeatureSource(_uri_for_id_bytes(300), UNTAGGED)
    short_file = FeatureSource("ok.feature", _scope_feature("s" * 300) + '  Scenario: kept\n    When "y"\n')
    assert outcome(plan, [long_file, short_file], CFG) == Raised(
        FeatureContractError, _scenario_id_too_long(f"{long_file.uri}:2", 300))
    jobs = plan([long_file, short_file], CFG, select=lambda p, scope_id: p.scenario.name == "kept")
    assert typed(jobs) == [_own_job(_when("ok.feature:5", "kept", '"y"'))]
    # named scope 里只选中短标识的成员：scope 标识与选中的 scenario 都在上限之内即通过
    mixed = FeatureSource("m.feature", "Feature: F\n  @scope:mix\n  Scenario: a\n    When \"x\"\n")
    long_member = FeatureSource(_uri_for_id_bytes(300, line_suffix=":3"), "Feature: F\n  @scope:mix\n  Scenario: b\n    When \"y\"\n")
    assert outcome(plan, [mixed, long_member], CFG) == Raised(
        FeatureContractError, _scenario_id_too_long(f"{long_member.uri}:3", 300))
    jobs = plan([mixed, long_member], CFG, select=lambda p, scope_id: p.scenario.name == "a")
    assert typed(jobs) == [_job("mix", "mix", _when("m.feature:3", "a", '"x"'))]


@pytest.mark.parametrize("tagged", [False, True], ids=["untagged", "tagged"])
def test_scenario_id_that_is_not_valid_utf8_is_a_contract_error(tagged: bool):
    """uri 里带孤立代理字符（Linux 上文件名含非 UTF-8 字节、按 surrogateescape 解码命令行参数而来）时 scenario 标识没有 UTF-8
    字节数：同样以 FeatureContractError 拒绝、给出改名的办法，不以 UnicodeEncodeError 逃出计划阶段。"""
    uri = "caf\udce9.feature"
    # 说明里的代理字符写成转义序列（期望里是反斜杠与字母），说明本身编码得出，到终端不会再出错
    assert outcome(_plan, TAGGED if tagged else UNTAGGED, uri=uri) == Raised(
        FeatureContractError,
        f"scenario 'caf\\udce9.feature:{3 if tagged else 2}' 的标识不是有效的 UTF-8 文本，多半是 .feature 文件的路径里有不是 UTF-8 编码的"
        "字节：请把这个文件或它所在的目录改用 UTF-8 编码的名字。")


def test_scope_value_that_is_not_valid_utf8_is_a_contract_error():
    """直接传字符串的调用方给出带孤立代理字符的 @scope 值：同样以 FeatureContractError 拒绝并列出用到它的文件。"""
    # 代理字符同样写成转义序列，说明本身编码得出
    assert outcome(_plan, _scope_feature("x\udce9")) == Raised(
        FeatureContractError, "@scope 的值 'x\\udce9' 不是有效的 UTF-8 文本：请给这个 scope 换一个名字（用到它的文件：t.feature）。")


def test_rejected_run_does_not_emit_the_cross_file_merge_warning(caplog):
    """规模检查排在跨文件合并 warning 之前：被拒的 run 不会执行，不打「将串行共享同一会话」的 warning；同一组输入不超上限时照常打。"""
    fa = FeatureSource("a.feature", "Feature: A\n  @scope:shared\n  Scenario: a1\n    When \"x\"\n")
    fb = FeatureSource("b.feature", "Feature: B\n  @scope:shared\n  Scenario: b1\n    When \"y\"\n")
    many = FeatureSource("many.feature", _outline(500))  # 500 个未标 scope 的 job，加上 shared 共 501 个
    with caplog.at_level(logging.WARNING, logger="gherkai_core.scope"):
        assert outcome(plan, [fa, fb, many], CFG) == Raised(FeatureContractError, _TOO_MANY_JOBS)
    assert caplog.records == []
    with caplog.at_level(logging.WARNING, logger="gherkai_core.scope"):
        jobs = plan([fa, fb, many], CFG, select=lambda p, scope_id: not p.scenario.name.startswith("o 0 "))
    assert typed(jobs) == [_job("shared", "shared", _when("a.feature:3", "a1", '"x"'), _when("b.feature:3", "b1", '"y"')),
                           *(_own_job(sc) for sc in _outline_scenarios(range(1, 500), uri="many.feature"))]
    assert [(r.name, r.levelname, r.getMessage()) for r in caplog.records] == [("gherkai_core.scope", "WARNING", _MERGE_WARNING)]
