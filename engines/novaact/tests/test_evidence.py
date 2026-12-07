"""step 级机读证据（evidence，ADR 0042 决策一/二/六）单测：映射 / 截图上界 / 目录键 / best-effort 钩子。

纯 python：不连 AWS、不起浏览器、不解真 SDK。映射由**真产物裁成的 fixture** 锁定
（`fixtures/nova_*_traj.json` 是真 `_trajectory.json`，base64 图裁成短前缀）——SDK 格式漂移在升版后运行测试时变红
（ADR 0042 决策六防线 2）。钩子侧注 fake nova + fake sink（与 test_run_step.py 同风格）。
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import sys
from pathlib import Path

import pytest

from gherkai_worker_novaact import evidence as ev
from gherkai_worker_novaact import run_scope as rs

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "cli" / "tests"))
from _exits import (CallExit, Dir, Exit, File, Raised, call_exit, json_doc, json_lines, main_exit, matching,  # noqa: E402
                    raised_exit, tree, typed)
from test_session_events import _stop_signal  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures"

# fixtures/nova_assert_traj.json 里那一帧的推理原文
_ASSERT_THOUGHT = ("I am on the Wikipedia page for OpenAI. My task is to return whether the current page is the Wikipedia page for "
                   "OpenAI. I can see the page title is 'OpenAI', and the page is from Wikipedia, so the current page is the Wikipedia "
                   "page for OpenAI. My task is complete, and I have been asked to return a boolean indicating whether the current page "
                   "is the Wikipedia page for OpenAI. I should return 'true'.")


def _fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


# ---- 映射：断言 act（act_get：think + return）----
def test_assert_fixture_maps_thought_result_url_vote():
    traj = _fixture("nova_assert_traj.json")
    rec = ev.ActRecord(index=0, prompt="当前页面是关于 OpenAI 的维基百科词条页", vote=False, time_worked_s=9.82)
    # think/return 都不算动作；未被截图策略选中前截图一律 null；result 是 return call 的 kwargs 原样；act 的 url 取末 frame 的
    # active_url；票不从 result 反推（这里 result 看似为真、票记 no）
    assert typed(ev.act_evidence(rec, traj)) == typed({
        "index": 0, "prompt": "当前页面是关于 OpenAI 的维基百科词条页", "vote": False, "url": "https://en.wikipedia.org/wiki/OpenAI",
        "frames": [{"url": "https://en.wikipedia.org/wiki/OpenAI", "thought": _ASSERT_THOUGHT, "actions": [], "screenshot": None}],
        "result": {"value": "true"}, "error": None, "time_worked_s": 9.82})


def test_prompt_is_worker_instruction_not_sdk_rewritten_one():
    """SDK 在 act_get 的 prompt 尾部追加了 jsonschema 样板 → evidence 必须用 worker 自己那串（ADR 0042 决策六防线 1）。"""
    traj = _fixture("nova_assert_traj.json")
    assert "jsonschema" in traj["prompt"]               # 真产物如此（漂移即此断言先红）
    # 记录里没有耗时时取轨迹元数据里的那一项
    assert typed(ev.act_evidence(ev.ActRecord(index=0, prompt="当前页面是关于 OpenAI 的维基百科词条页"), traj)) == typed({
        "index": 0, "prompt": "当前页面是关于 OpenAI 的维基百科词条页", "vote": None, "url": "https://en.wikipedia.org/wiki/OpenAI",
        "frames": [{"url": "https://en.wikipedia.org/wiki/OpenAI", "thought": _ASSERT_THOUGHT, "actions": [], "screenshot": None}],
        "result": {"value": "true"}, "error": None, "time_worked_s": 9.82057785987854})


# ---- 映射：动作 act（act：think + agentType + waitForPageToSettle + takeObservation，两 frame）----
def test_act_fixture_maps_actions_by_name_and_last_frame_url():
    traj = _fixture("nova_act_traj.json")
    # args 即 kwargs 原样透传；末 frame 只有 think + return；act 的 url 取末 frame，不是首 frame；动作 act 不投票；耗时容缺回落读
    # json 的 metadata
    assert typed(ev.act_evidence(ev.ActRecord(index=1, prompt="在搜索框输入 OpenAI 并提交搜索"), traj)) == typed({
        "index": 1, "prompt": "在搜索框输入 OpenAI 并提交搜索", "vote": None, "url": "https://en.wikipedia.org/wiki/OpenAI",
        "frames": [
            {"url": "https://www.wikipedia.org/",
             "thought": ("I am on the Wikipedia page. My task is to search for OpenAI. I see a search bar at the top, but it is currently "
                         "empty. I should type 'OpenAI' into the search bar to populate it and press enter to initiate the search."),
             "actions": [{"name": "agentType",
                          "args": {"value": "OpenAI", "box": "<box>480,490,514,892</box>", "pressEnter": '{"pressEnter": true}'}},
                         {"name": "waitForPageToSettle", "args": {}},
                         {"name": "takeObservation", "args": {}}],
             "screenshot": None},
            {"url": "https://en.wikipedia.org/wiki/OpenAI",
             "thought": ("I am now on the Wikipedia page for OpenAI, which means my last action was successful. I have successfully "
                         "searched for OpenAI. My task is complete, and I was not asked to provide any information, so I will empty "
                         "return."),
             "actions": [], "screenshot": None},
        ],
        "result": {"value": ""}, "error": None, "time_worked_s": 26.921343088150024})


def test_real_output_has_is_return_false_everywhere_so_we_map_by_name():
    """真产物里 `is_tool`/`is_return` 对所有 call 都是 False——按标志判会静默取空（ADR 0042 决策六防线 1）。"""
    for name in ("nova_assert_traj.json", "nova_act_traj.json"):
        for step in _fixture(name)["steps"]:
            for call in step["program"]["calls"]:
                assert call.get("is_tool") is False and call.get("is_return") is False
    # 而按 name 判仍取到了 return 与 actions（上面两个 test 已断言），故防线成立


# ---- error act 契约：抛错的 act 无 json → frames []，且不算抽取失败 ----
def test_missing_trajectory_json_reads_as_none(tmp_path):
    assert ev.read_trajectory(None) is None
    assert ev.read_trajectory(str(tmp_path / "act_9_trajectory.json")) is None  # SDK 抛错时不写 json
    bad = tmp_path / "bad_trajectory.json"
    bad.write_text("{ not json", encoding="utf-8")
    assert ev.read_trajectory(str(bad)) is None
    arr = tmp_path / "arr_trajectory.json"
    arr.write_text("[]", encoding="utf-8")
    assert ev.read_trajectory(str(arr)) is None                                # 非 dict 也当读不到


def test_error_act_keeps_prompt_and_cost_with_empty_frames():
    rec = ev.ActRecord(index=0, prompt="点击登录", error="ActTimeoutError: 超时", time_worked_s=12.0)
    assert typed(ev.act_evidence(rec, None)) == typed({
        "index": 0, "prompt": "点击登录", "vote": None, "url": None, "frames": [], "result": None, "error": "ActTimeoutError: 超时",
        "time_worked_s": 12.0})


# ---- 文档骨架：键名与 ADR 0042 决策一的 schema 逐字一致 ----
def test_step_evidence_schema_keys():
    doc = ev.step_evidence(
        scope_id="features/login.feature:6", scenario_id="features/login.feature:12", step_index=2,
        keyword="Then", text="页面显示「登录成功」", status="failed", message="AI 断言未过多数票（0/1）：…",
        acts=[ev.ActRecord(index=0, prompt="页面显示「登录成功」", vote=False)],
        trajectories=[_fixture("nova_assert_traj.json")])
    assert typed(doc) == typed({
        "schema_version": 1, "engine": "novaact", "scope_id": "features/login.feature:6", "scenario_id": "features/login.feature:12",
        "step_index": 2, "step": {"keyword": "Then", "text": "页面显示「登录成功」"}, "status": "failed",
        "message": "AI 断言未过多数票（0/1）：…",
        "acts": [{"index": 0, "prompt": "页面显示「登录成功」", "vote": False, "url": "https://en.wikipedia.org/wiki/OpenAI",
                  "frames": [{"url": "https://en.wikipedia.org/wiki/OpenAI", "thought": _ASSERT_THOUGHT, "actions": [],
                              "screenshot": None}],
                  "result": {"value": "true"}, "error": None, "time_worked_s": 9.82057785987854}]})
    # 键的先后也是 schema 的一部分（上一句的比较不比先后）
    assert list(doc) == ["schema_version", "engine", "scope_id", "scenario_id", "step_index",
                         "step", "status", "message", "acts"]
    assert list(doc["acts"][0]) == ["index", "prompt", "vote", "url", "frames", "result",
                                    "error", "time_worked_s"]
    assert list(doc["acts"][0]["frames"][0]) == ["url", "thought", "actions", "screenshot"]


def test_missing_trajectory_for_an_act_is_tolerated():
    doc = ev.step_evidence(scope_id=None, scenario_id=None, step_index=0, keyword=None, text=None,
                           status="error", acts=[ev.ActRecord(index=0)], trajectories=[])
    assert typed(doc) == typed({
        "schema_version": 1, "engine": "novaact", "scope_id": None, "scenario_id": None, "step_index": 0,
        "step": {"keyword": None, "text": None}, "status": "error", "message": None,
        "acts": [{"index": 0, "prompt": None, "vote": None, "url": None, "frames": [], "result": None, "error": None,
                  "time_worked_s": None}]})


# ---- 截图选择的上界（ADR 0042 决策一 截图策略）----
_JPG = b"\xff\xd8\xff\xd9jpg"  # _synthetic 每一帧的图解码出的字节


def _synthetic(n_frames: int, thought_at=()) -> dict:
    """n 帧的合成 trajectory：thought_at 里的帧带 think call，每帧都有可解的 data URL 图。"""
    img = "data:image/jpeg;base64," + base64.b64encode(_JPG).decode()
    steps = []
    for j in range(n_frames):
        calls = [{"name": "agentClick", "kwargs": {"box": f"<box>{j}</box>"}}]
        if j in thought_at:
            calls.insert(0, {"name": "think", "kwargs": {"value": f"thought {j}"}})
        steps.append({"active_url": f"https://x/{j}", "image": img, "program": {"calls": calls}})
    return {"steps": steps}


def _frames(n_frames: int, thought_at=(), screenshots: dict[int, str] | None = None) -> list[dict]:
    """`_synthetic(n_frames, thought_at)` 在 evidence 里的各帧：screenshots 是被选中的帧到截图 URI，其余帧的截图为 null。"""
    return [{"url": f"https://x/{j}", "thought": f"thought {j}" if j in thought_at else None,
             "actions": [{"name": "agentClick", "args": {"box": f"<box>{j}</box>"}}], "screenshot": (screenshots or {}).get(j)}
            for j in range(n_frames)]


def _evidence_json(doc: dict) -> File:
    """目录快照里期望的 evidence.json：按 JSON 读出与 doc 整份相等。缩进与键的先后不在比较之内，读 evidence 的一方拿到的是值。"""
    return File(matching("按 JSON 读出与期望的文档整份相等的 evidence.json",
                         lambda data: json_doc(data.decode("utf-8"), end="") == doc))


def _picks(status: str, trajs) -> list[tuple[int, int]]:
    acts = [ev.ActRecord(index=i) for i in range(len(trajs))]
    doc = ev.step_evidence(scope_id="s", scenario_id="sc:1", step_index=0, keyword="Then", text="t",
                           status=status, acts=acts, trajectories=trajs)
    return ev.select_screenshots(doc)


def test_passed_step_keeps_only_last_frame_per_act():
    assert typed(_picks("passed", [_synthetic(5, thought_at=(1, 4)), _synthetic(3, thought_at=(0,))])) == [(0, 4), (1, 2)]


def test_failed_step_takes_last_frame_and_first_frame_with_thought():
    assert typed(_picks("failed", [_synthetic(5, thought_at=(1, 4))])) == [(0, 4), (0, 1)]


def test_error_step_uses_same_bounds_as_failed():
    assert typed(_picks("error", [_synthetic(3, thought_at=(2,))])) == [(0, 2)]  # 末帧即首个含 thought 帧 → 去重后一张


def test_no_thought_frames_yields_only_last_frame():
    assert typed(_picks("failed", [_synthetic(4)])) == [(0, 3)]


def test_failed_act_candidates_are_last_frame_and_first_thought_only():
    # Nova 侧候选恒 ≤ 2（末帧 + 首个含 thought 帧；第三项「出错帧」无对应物：抛错 act 无 json、frame 无出错标记），
    # 故 K=3 的截断分支在本引擎不可达——锁定候选集形状，候选若膨胀成「所有含 thought 帧」立刻变红。
    assert typed((_picks("failed", [_synthetic(30, thought_at=tuple(range(30)))]), ev.MAX_SHOTS_PER_ACT)) == ([(0, 29), (0, 0)], 3)


def test_per_step_cap_truncates_at_twelve():
    # 9 act 各 2 张、共 18 张候选：逐 act 依序取满 12 张即停（第 6 个 act 的第二张为止）
    assert typed((_picks("failed", [_synthetic(5, thought_at=(1, 4)) for _ in range(9)]), ev.MAX_SHOTS_PER_STEP)) == (
        [(0, 4), (0, 1), (1, 4), (1, 1), (2, 4), (2, 1), (3, 4), (3, 1), (4, 4), (4, 1), (5, 4), (5, 1)], 12)


def test_empty_frames_act_contributes_no_screenshot():
    assert typed(_picks("error", [None, _synthetic(2)])) == [(1, 1)]


# ---- scenario 键：确定性、不二次撞名、不用显示名（ADR 0042 决策一）----
# 键的末段是 scenario id 按 UTF-8 编码之后 sha256 的前 8 位，另算后写死
def test_scenario_key_is_deterministic_and_escapes_separators():
    assert [ev.scenario_key("features/login.feature:12"), ev.scenario_key("features/login.feature:12")] == [
        "features-login.feature-12-9b62d555", "features-login.feature-12-9b62d555"]


def test_scenario_key_no_collision_after_escaping():
    """转义会把这两个 id 压成同一串（uri 里的分隔符差异），短哈希把它们分开——撞了就会让 evidence 静默互相覆盖。"""
    assert [ev.scenario_key(s) for s in ("features/login.feature:12", "features-login.feature-12", "a/b:1:2", "a/b:1-2")] == [
        "features-login.feature-12-9b62d555", "features-login.feature-12-98a136c7", "a-b-1-2-41a7b066", "a-b-1-2-00459dde"]


def test_scenario_key_survives_non_ascii_and_empty_ids():
    # 非 ASCII 的部分转义掉、靠哈希区分；空与缺省至少给出哈希段；只有分隔符的 id 不产出危险目录名
    assert [ev.scenario_key(s) for s in ("特性/登录.feature:12", "特性/登录.feature:13", "", None, "///")] == [
        "feature-12-6c36ad42", "feature-13-9cac21bc", "e3b0c442", "e3b0c442", "732c4e97"]


def test_scenario_key_does_not_use_display_name():
    """同一份显示名可属不同 scenario（同文件重名 / @scope 跨文件合并）→ 键只由 id 派生。"""
    assert [ev.scenario_key("features/a.feature:3"), ev.scenario_key("features/b.feature:3")] == [
        "features-a.feature-3-d60b1753", "features-b.feature-3-153efae2"]


# ---- 落盘：目录形态 + 截图文件名 + 只有被选中的 frame 带 URI ----
def test_write_step_evidence_layout_and_screenshots(tmp_path):
    traj_path = tmp_path / "act_0_trajectory.json"
    traj_path.write_text(json.dumps(_synthetic(5, thought_at=(1, 4))), encoding="utf-8")
    written = ev.write_step_evidence(
        base_dir=tmp_path, scope_id="features/login.feature:6", scenario_id="features/login.feature:12",
        step_index=2, keyword="Then", text="页面显示「登录成功」", status="failed",
        message="AI 断言未过多数票（0/1）：页面显示「登录成功」",
        acts=[ev.ActRecord(index=0, prompt="页面显示「登录成功」", vote=False,
                           trajectory_path=str(traj_path))],
        ref_for=lambda p: f"file://{p}")
    key = "features-login.feature-12-9b62d555"
    out = f"{tmp_path}/evidence/{key}/step-2"
    # 回传的截图清单就是真写下的那些（调用方拿它入队，ADR 0042 决策一）：与目录里的 .jpg 一一对应、顺序即选中的先后
    assert typed(written) == ev.WrittenEvidence(json_path=f"{out}/evidence.json",
                                         screenshots=[f"{out}/act-0-frame-4.jpg", f"{out}/act-0-frame-1.jpg"])
    # 只有选中的 frame 带截图 URI，未选中的 frame 仍留 thought/actions
    doc = {"schema_version": 1, "engine": "novaact", "scope_id": "features/login.feature:6",
           "scenario_id": "features/login.feature:12", "step_index": 2, "step": {"keyword": "Then", "text": "页面显示「登录成功」"},
           "status": "failed", "message": "AI 断言未过多数票（0/1）：页面显示「登录成功」",
           "acts": [{"index": 0, "prompt": "页面显示「登录成功」", "vote": False, "url": "https://x/4",
                     "frames": _frames(5, thought_at=(1, 4), screenshots={1: f"file://{out}/act-0-frame-1.jpg",
                                                                          4: f"file://{out}/act-0-frame-4.jpg"}),
                     "result": None, "error": None, "time_worked_s": None}]}
    assert typed(tree(tmp_path / "evidence")) == {
        ".": Dir(), key: Dir(), f"{key}/step-2": Dir(), f"{key}/step-2/act-0-frame-1.jpg": File(_JPG),
        f"{key}/step-2/act-0-frame-4.jpg": File(_JPG), f"{key}/step-2/evidence.json": _evidence_json(doc)}


def test_undecodable_image_leaves_screenshot_null(tmp_path):
    """真 fixture 的 base64 被裁短（解不开）→ 截图给 null、evidence.json 照落（逐字段容缺）。"""
    traj_path = tmp_path / "act_0_trajectory.json"
    traj_path.write_text(json.dumps(_fixture("nova_assert_traj.json")), encoding="utf-8")
    written = ev.write_step_evidence(
        base_dir=tmp_path, scope_id="s", scenario_id="sc:1", step_index=0, keyword="Then", text="t",
        status="failed", message=None,
        acts=[ev.ActRecord(index=0, prompt="t", vote=False, trajectory_path=str(traj_path))],
        ref_for=lambda p: f"file://{p}")
    # 没写下的图不入队（队列里不许有幻影文件）
    assert typed(written) == ev.WrittenEvidence(json_path=f"{tmp_path}/evidence/sc-1-32d3b688/step-0/evidence.json", screenshots=[])
    doc = {"schema_version": 1, "engine": "novaact", "scope_id": "s", "scenario_id": "sc:1", "step_index": 0,
           "step": {"keyword": "Then", "text": "t"}, "status": "failed", "message": None,
           "acts": [{"index": 0, "prompt": "t", "vote": False, "url": "https://en.wikipedia.org/wiki/OpenAI",
                     "frames": [{"url": "https://en.wikipedia.org/wiki/OpenAI", "thought": _ASSERT_THOUGHT, "actions": [],
                                 "screenshot": None}],
                     "result": {"value": "true"}, "error": None, "time_worked_s": 9.82057785987854}]}
    assert typed(tree(tmp_path / "evidence")) == {
        ".": Dir(), "sc-1-32d3b688": Dir(), "sc-1-32d3b688/step-0": Dir(), "sc-1-32d3b688/step-0/evidence.json": _evidence_json(doc)}


# SDK 轨迹里的非有限数：动作参数里标量、数组里、嵌套对象里各一，act 的返回值与元数据里的耗时各一。json.dumps 的缺省写法把它们写成 NaN、
# Infinity、-Infinity 字面量，与 SDK 写出的那种轨迹文件相同
NON_FINITE_TRAJECTORY = {
    "steps": [{"active_url": "https://app.example/", "program": {"calls": [
        {"name": "think", "kwargs": {"value": "看一眼"}},
        {"name": "agentScroll", "kwargs": {"value": float("nan"), "deltas": [1, float("inf")],
                                           "box": {"origin": {"x": float("-inf"), "y": 2.5}}}},
        {"name": "return", "kwargs": {"value": float("nan"), "label": "ok"}},
    ]}}],
    "metadata": {"time_worked_s": float("inf")},
}


def test_written_evidence_is_standard_json_with_non_finite_numbers_from_the_trajectory_as_null(tmp_path):
    """轨迹里有 NaN、Infinity、-Infinity（ADR 0042「产什么」）：写出的 evidence.json 按标准 JSON 读得回，动作参数、act 的返回值与
    耗时（act 记录里没有耗时，取轨迹元数据里的那一项）里的这几处是 null，其余内容与轨迹里的相同；读 SDK 轨迹的那一处照常宽松读，读得出
    这份轨迹。"""
    traj_path = tmp_path / "act_0_trajectory.json"
    traj_path.write_text(json.dumps(NON_FINITE_TRAJECTORY), encoding="utf-8")
    # 前提：轨迹文件的原文里，那几处非有限数是 NaN、Infinity、-Infinity 字面量
    assert traj_path.read_bytes().decode("utf-8") == (
        '{"steps": [{"active_url": "https://app.example/", "program": {"calls": ['
        '{"name": "think", "kwargs": {"value": "\\u770b\\u4e00\\u773c"}}, '
        '{"name": "agentScroll", "kwargs": {"value": NaN, "deltas": [1, Infinity], "box": {"origin": {"x": -Infinity, "y": 2.5}}}}, '
        '{"name": "return", "kwargs": {"value": NaN, "label": "ok"}}]}}], '
        '"metadata": {"time_worked_s": Infinity}}')
    written = ev.write_step_evidence(
        base_dir=tmp_path, scope_id="s", scenario_id="sc:1", step_index=0, keyword="When", text="向下滚动",
        status="passed", message=None, acts=[ev.ActRecord(index=0, prompt="向下滚动", trajectory_path=str(traj_path))],
        ref_for=lambda p: f"file://{p}")
    # 这一帧没有图：回传的截图清单为空，步骤目录里只有 evidence.json
    assert typed(written) == ev.WrittenEvidence(json_path=f"{tmp_path}/evidence/sc-1-32d3b688/step-0/evidence.json", screenshots=[])
    doc = {"schema_version": 1, "engine": "novaact", "scope_id": "s", "scenario_id": "sc:1", "step_index": 0,
           "step": {"keyword": "When", "text": "向下滚动"}, "status": "passed", "message": None,
           "acts": [{"index": 0, "prompt": "向下滚动", "vote": None, "url": "https://app.example/",
                     "frames": [{"url": "https://app.example/", "thought": "看一眼",
                                 "actions": [{"name": "agentScroll",
                                              "args": {"value": None, "deltas": [1, None], "box": {"origin": {"x": None, "y": 2.5}}}}],
                                 "screenshot": None}],
                     "result": {"value": None, "label": "ok"}, "error": None, "time_worked_s": None}]}
    assert typed(tree(tmp_path / "evidence")) == {
        ".": Dir(), "sc-1-32d3b688": Dir(), "sc-1-32d3b688/step-0": Dir(), "sc-1-32d3b688/step-0/evidence.json": _evidence_json(doc)}


# SDK 轨迹里不成对的代理项：推理里一处（按 UTF-16 码元截断表情时切开的半个代理对），动作参数的键名里一处。SDK 按 json 的缺省写法把它们
# 写成 `\ud83d` 这样的转义，读轨迹的 json.load 读出来就是不成对的代理项
LONE_SURROGATE_TRAJECTORY = {
    "steps": [{"active_url": "https://app.example/", "program": {"calls": [
        {"name": "think", "kwargs": {"value": "看到😀和\ud83d"}},
        {"name": "agentType", "kwargs": {"\udc00键": "输入"}},
        {"name": "return", "kwargs": {"value": "ok"}},
    ]}}],
}


def test_written_evidence_writes_lone_surrogates_from_the_trajectory_as_json_escapes(tmp_path):
    """轨迹里的字符串值与键名里有不成对的代理项（ADR 0042「产什么」）：写出的 evidence.json 是合法的 UTF-8，按 UTF-8 严格解码成功；那两个
    字符在文件里是 `\\ud83d`、`\\udc00` 这样的 JSON 转义，其余非 ASCII 字符（中文、基本平面之外的表情）照原样写；按标准 JSON 读得回，
    读出的值与轨迹里的相同。"""
    traj_path = tmp_path / "act_0_trajectory.json"
    traj_path.write_text(json.dumps(LONE_SURROGATE_TRAJECTORY), encoding="utf-8")
    written = ev.write_step_evidence(
        base_dir=tmp_path, scope_id="s", scenario_id="sc:1", step_index=0, keyword="When", text="输入",
        status="passed", message=None, acts=[ev.ActRecord(index=0, prompt="输入", trajectory_path=str(traj_path))],
        ref_for=lambda p: f"file://{p}")
    assert typed(written) == ev.WrittenEvidence(json_path=f"{tmp_path}/evidence/sc-1-32d3b688/step-0/evidence.json", screenshots=[])
    # 文件的原文：两个代理项写成 JSON 转义，中文与表情照原样
    text = (
        '{\n'
        '  "schema_version": 1,\n'
        '  "engine": "novaact",\n'
        '  "scope_id": "s",\n'
        '  "scenario_id": "sc:1",\n'
        '  "step_index": 0,\n'
        '  "step": {\n'
        '    "keyword": "When",\n'
        '    "text": "输入"\n'
        '  },\n'
        '  "status": "passed",\n'
        '  "message": null,\n'
        '  "acts": [\n'
        '    {\n'
        '      "index": 0,\n'
        '      "prompt": "输入",\n'
        '      "vote": null,\n'
        '      "url": "https://app.example/",\n'
        '      "frames": [\n'
        '        {\n'
        '          "url": "https://app.example/",\n'
        '          "thought": "看到😀和\\ud83d",\n'
        '          "actions": [\n'
        '            {\n'
        '              "name": "agentType",\n'
        '              "args": {\n'
        '                "\\udc00键": "输入"\n'
        '              }\n'
        '            }\n'
        '          ],\n'
        '          "screenshot": null\n'
        '        }\n'
        '      ],\n'
        '      "result": {\n'
        '        "value": "ok"\n'
        '      },\n'
        '      "error": null,\n'
        '      "time_worked_s": null\n'
        '    }\n'
        '  ]\n'
        '}'
    )
    snapshot = tree(tmp_path / "evidence")
    assert typed(snapshot) == {".": Dir(), "sc-1-32d3b688": Dir(), "sc-1-32d3b688/step-0": Dir(),
                               "sc-1-32d3b688/step-0/evidence.json": File(text.encode("utf-8"))}
    # 按 UTF-8 严格解码、按标准 JSON 读回：两个转义读出的是轨迹里那两个代理项
    assert json_doc(snapshot["sc-1-32d3b688/step-0/evidence.json"].data.decode("utf-8"), end="") == {
        "schema_version": 1, "engine": "novaact", "scope_id": "s", "scenario_id": "sc:1", "step_index": 0,
        "step": {"keyword": "When", "text": "输入"}, "status": "passed", "message": None,
        "acts": [{"index": 0, "prompt": "输入", "vote": None, "url": "https://app.example/",
                  "frames": [{"url": "https://app.example/", "thought": "看到😀和\ud83d",
                              "actions": [{"name": "agentType", "args": {"\udc00键": "输入"}}], "screenshot": None}],
                  "result": {"value": "ok"}, "error": None, "time_worked_s": None}]}


def test_write_step_evidence_masks_tunnel_credentials(tmp_path):
    """隧道凭据不进 evidence（ADR 0035 决策 5）：step 文本、act 指令、frame 地址、thought、消息里的 userinfo 都换成 ***，
    写出的仍是合法 JSON。"""
    cred = "https://u1:p1@h.example/"
    traj = _synthetic(2, thought_at=(1,))
    traj["steps"][0]["active_url"] = cred + "login"
    traj["steps"][1]["active_url"] = cred + "home"
    traj["steps"][1]["program"]["calls"][0]["kwargs"]["value"] = f"已打开 {cred}home"   # thought 复述了地址
    traj_path = tmp_path / "act_0_trajectory.json"
    traj_path.write_text(json.dumps(traj), encoding="utf-8")
    written = ev.write_step_evidence(
        base_dir=tmp_path, scope_id="s", scenario_id="sc:1", step_index=0, keyword="Given",
        text=f'打开 "{cred}login"', status="failed", message=f"页面停在 {cred}home 未跳转",
        acts=[ev.ActRecord(index=0, prompt=f"确认 {cred}home 已加载", vote=False, trajectory_path=str(traj_path))],
        ref_for=lambda p: f"file://{p}")
    out = f"{tmp_path}/evidence/sc-1-32d3b688/step-0"
    assert typed(written) == ev.WrittenEvidence(json_path=f"{out}/evidence.json", screenshots=[f"{out}/act-0-frame-1.jpg"])
    doc = {"schema_version": 1, "engine": "novaact", "scope_id": "s", "scenario_id": "sc:1", "step_index": 0,
           "step": {"keyword": "Given", "text": '打开 "https://***@h.example/login"'}, "status": "failed",
           "message": "页面停在 https://***@h.example/home 未跳转",
           "acts": [{"index": 0, "prompt": "确认 https://***@h.example/home 已加载", "vote": False, "url": "https://***@h.example/home",
                     "frames": [{"url": "https://***@h.example/login", "thought": None,
                                 "actions": [{"name": "agentClick", "args": {"box": "<box>0</box>"}}], "screenshot": None},
                                {"url": "https://***@h.example/home", "thought": "已打开 https://***@h.example/home",
                                 "actions": [{"name": "agentClick", "args": {"box": "<box>1</box>"}}],
                                 "screenshot": f"file://{out}/act-0-frame-1.jpg"}],
                     "result": None, "error": None, "time_worked_s": None}]}
    # 步骤目录里恰是这一张截图与脱敏之后的 evidence.json：凭据不经别的文件留下
    assert typed(tree(tmp_path / "evidence")) == {
        ".": Dir(), "sc-1-32d3b688": Dir(), "sc-1-32d3b688/step-0": Dir(), "sc-1-32d3b688/step-0/act-0-frame-1.jpg": File(_JPG),
        "sc-1-32d3b688/step-0/evidence.json": _evidence_json(doc)}


# 凭据的取值里夹着不成对的代理项（令牌本身是 ASCII，这样的取值只能是人为构造的）：frame 地址是 Device Farm Appium 端点，路径令牌里夹着
# 一个；推理复述的隧道地址里，查询参数形态的令牌夹着一个
SURROGATE_IN_CREDENTIAL_TRAJECTORY = {
    "steps": [{"active_url": "https://h.example/remote-endpoint/tok\udc00en/wd/hub", "program": {"calls": [
        {"name": "think", "kwargs": {"value": "已打开 https://t.example/x?gherkai_tunnel_token=ab\ud800cd&y=1"}},
        {"name": "return", "kwargs": {"value": "ok"}},
    ]}}],
}


def test_credentials_with_lone_surrogates_are_masked_whole_in_written_evidence(tmp_path):
    """凭据的取值里夹着不成对的代理项（ADR 0035 决策 5、ADR 0042「产什么」）：脱敏作用在代理项还是原样字符的文本上，令牌整段换成
    `***`，代理项前后的两段都不留在文件里；写出的文件按 UTF-8 严格解码成功，按标准 JSON 读得回。代理项先写成转义再脱敏时，两条规则的
    取值都在转义的反斜杠处停下，代理项之后的那一段以明文留下。"""
    traj_path = tmp_path / "act_0_trajectory.json"
    traj_path.write_text(json.dumps(SURROGATE_IN_CREDENTIAL_TRAJECTORY), encoding="utf-8")
    written = ev.write_step_evidence(
        base_dir=tmp_path, scope_id="s", scenario_id="sc:1", step_index=0, keyword="When", text="打开",
        status="passed", message=None, acts=[ev.ActRecord(index=0, prompt="打开", trajectory_path=str(traj_path))],
        ref_for=lambda p: f"file://{p}")
    assert typed(written) == ev.WrittenEvidence(json_path=f"{tmp_path}/evidence/sc-1-32d3b688/step-0/evidence.json", screenshots=[])
    doc = {"schema_version": 1, "engine": "novaact", "scope_id": "s", "scenario_id": "sc:1", "step_index": 0,
           "step": {"keyword": "When", "text": "打开"}, "status": "passed", "message": None,
           "acts": [{"index": 0, "prompt": "打开", "vote": None, "url": "https://h.example/remote-endpoint/***/wd/hub",
                     "frames": [{"url": "https://h.example/remote-endpoint/***/wd/hub",
                                 "thought": "已打开 https://t.example/x?gherkai_tunnel_token=***&y=1",
                                 "actions": [], "screenshot": None}],
                     "result": {"value": "ok"}, "error": None, "time_worked_s": None}]}
    # 步骤目录里恰是这一份 evidence.json（按 UTF-8 严格解码、按标准 JSON 读出）：令牌不经别的文件留下
    assert typed(tree(tmp_path / "evidence")) == {
        ".": Dir(), "sc-1-32d3b688": Dir(), "sc-1-32d3b688/step-0": Dir(), "sc-1-32d3b688/step-0/evidence.json": _evidence_json(doc)}


# ---- _run_step 钩子（ADR 0042 决策一「怎么挂」/ 决策二 best-effort）----
class _Result:
    def __init__(self, value=True, traj=None, tw=None):
        self.matches_schema = True
        self.parsed_response = value
        self.metadata = type("M", (), {"time_worked_s": tw, "trajectory_file_path": traj})()


class _Nova:
    """fake nova：act/act_get 回带 trajectory 路径的结果；act_raises 时抛（模拟 act 中途失败）。"""

    def __init__(self, traj=None, value=True, act_raises=None, tw=None):
        self._traj = traj
        self._value = value
        self._raises = act_raises
        self._tw = tw

    def go_to_url(self, url):
        pass

    def act(self, instr, timeout=None):
        if self._raises:
            raise self._raises
        return _Result(True, self._traj, self._tw)

    def act_get(self, instr, schema, timeout=None):
        if self._raises:
            raise self._raises
        return _Result(self._value, self._traj, self._tw)


class _Sink(list):
    def emit(self, obj):
        self.append(obj)


@pytest.fixture
def logs_dir(tmp_path, monkeypatch):
    """注入产物落点（NOVA_LOGS_DIR），并重置 uploader 单例（no-op 路径：ref 报 file://、不连 AWS）。"""
    d = tmp_path / "reports" / "rid" / "nova-trajectories"
    d.mkdir(parents=True)
    monkeypatch.setenv("NOVA_LOGS_DIR", str(d))
    monkeypatch.delenv("ARTIFACT_S3_BUCKET", raising=False)
    monkeypatch.delenv("GHERKAI_NO_ARTIFACTS", raising=False)
    monkeypatch.setattr(rs, "_uploader_singleton", None)
    return d


def _write_traj(logs_dir: Path, name: str, doc: dict) -> str:
    p = logs_dir / name
    p.write_text(json.dumps(doc), encoding="utf-8")
    return str(p)


def _traj_ref(path: str, label: str = "trajectory") -> dict:
    return {"kind": "trajectory", "ref": f"file://{path}", "label": label}


def _evidence_ref(step_dir: str) -> dict:
    return {"kind": "evidence", "ref": f"file://{step_dir}/evidence.json", "label": "evidence"}


def test_step_done_carries_evidence_ref_appended_after_trajectory(logs_dir):
    traj = _write_traj(logs_dir, "act_0_x_trajectory.json", _synthetic(2, thought_at=(0,)))
    sink = _Sink()
    key = "features-login.feature-12-9b62d555"
    out = f"{logs_dir}/evidence/{key}/step-2"
    # trajectory 与 evidence 两者组合、不互相覆盖
    assert typed((call_exit(rs._run_step, _Nova(traj=traj), "features/login.feature:12",
                            {"index": 2, "keyword": "Then", "text": '"页面显示登录成功"'}, 1, sink, scope_id="features/login.feature:6"),
                  list(sink))) == (CallExit("passed", "", ""), [
        {"type": "step_started", "scenarioId": "features/login.feature:12", "stepIndex": 2},
        {"type": "step_done", "scenarioId": "features/login.feature:12", "stepIndex": 2, "status": "passed",
         "votes": {"yes": 1, "total": 1}, "reportRefs": [_traj_ref(traj), _evidence_ref(out)]}])
    # passed → 每 act 末帧一张
    doc = {"schema_version": 1, "engine": "novaact", "scope_id": "features/login.feature:6",
           "scenario_id": "features/login.feature:12", "step_index": 2, "step": {"keyword": "Then", "text": '"页面显示登录成功"'},
           "status": "passed", "message": None,
           "acts": [{"index": 0, "prompt": "页面显示登录成功", "vote": True, "url": "https://x/1",
                     "frames": _frames(2, thought_at=(0,), screenshots={1: f"file://{out}/act-0-frame-1.jpg"}),
                     "result": None, "error": None, "time_worked_s": None}]}
    assert typed(tree(logs_dir / "evidence")) == {
        ".": Dir(), key: Dir(), f"{key}/step-2": Dir(), f"{key}/step-2/act-0-frame-1.jpg": File(_JPG),
        f"{key}/step-2/evidence.json": _evidence_json(doc)}


def test_failed_assertion_evidence_has_all_votes_and_message(logs_dir):
    traj = _write_traj(logs_dir, "act_0_x_trajectory.json", _synthetic(1, thought_at=(0,)))
    sink = _Sink()
    out = f"{logs_dir}/evidence/sc-1-32d3b688/step-0"
    assert typed((call_exit(rs._run_step, _Nova(traj=traj, value=False), "sc:1", {"index": 0, "keyword": "Then", "text": '"对吗"'}, 3, sink,
                            scope_id="sc"),
                  list(sink))) == (CallExit("failed", "", ""), [
        {"type": "step_started", "scenarioId": "sc:1", "stepIndex": 0},
        {"type": "step_done", "scenarioId": "sc:1", "stepIndex": 0, "status": "failed", "votes": {"yes": 0, "total": 3},
         "errorType": "assertion_failed", "message": 'AI 断言未过多数票（0/3）："对吗"',
         "reportRefs": [_traj_ref(traj, "trajectory 1"), _traj_ref(traj, "trajectory 2"), _traj_ref(traj, "trajectory 3"),
                        _evidence_ref(out)]}])
    # N 票对应 N 个 act，每票都记 no；failed 的每个 act 取末帧与首个含 thought 的帧，这里是同一帧
    doc = {"schema_version": 1, "engine": "novaact", "scope_id": "sc", "scenario_id": "sc:1", "step_index": 0,
           "step": {"keyword": "Then", "text": '"对吗"'}, "status": "failed", "message": 'AI 断言未过多数票（0/3）："对吗"',
           "acts": [{"index": i, "prompt": "对吗", "vote": False, "url": "https://x/0",
                     "frames": _frames(1, thought_at=(0,), screenshots={0: f"file://{out}/act-{i}-frame-0.jpg"}),
                     "result": None, "error": None, "time_worked_s": None} for i in range(3)]}
    assert typed(tree(logs_dir / "evidence")) == {
        ".": Dir(), "sc-1-32d3b688": Dir(), "sc-1-32d3b688/step-0": Dir(), "sc-1-32d3b688/step-0/act-0-frame-0.jpg": File(_JPG),
        "sc-1-32d3b688/step-0/act-1-frame-0.jpg": File(_JPG), "sc-1-32d3b688/step-0/act-2-frame-0.jpg": File(_JPG),
        "sc-1-32d3b688/step-0/evidence.json": _evidence_json(doc)}


def test_long_failure_message_is_bounded_before_evidence_and_logged_once(logs_dir):
    """AI 断言未过的说明拼进了 step 原文：超出事件的上限时在产 evidence 之前截断（ADR 0024「字段语义」节「单条事件的大小」条），
    evidence.json 冗余记下的说明与 step_done 的一致（ADR 0042 决策一）；完整说明只写一次日志（sink 那一次不再重复）。"""
    from gherkai_worker_novaact.lib.event_sink import EventSink

    traj = _write_traj(logs_dir, "act_0_x_trajectory.json", _synthetic(1, thought_at=(0,)))
    text = '"页面显示' + "很长的断言" * 1000 + '"'
    out = io.StringIO()
    sink = EventSink(out=out, log=rs.log)
    full = f"AI 断言未过多数票（0/1）：{text}"  # 15050 字节
    bounded = full[:2735]  # 8192 字节的上限之内放得下的整字符：前 2735 个字符共 8191 字节
    step_dir = f"{logs_dir}/evidence/sc-1-32d3b688/step-0"
    assert typed(call_exit(rs._run_step, _Nova(traj=traj, value=False), "sc:1", {"index": 0, "keyword": "Then", "text": text}, 1, sink,
                           scope_id="sc")) == CallExit(
        "failed", "", f"worker: scenario sc:1 的 step 0 的说明长 15050 字节，超过 8192 字节的上限，上报的说明只保留开头部分；完整说明：{full}\n")
    assert json_lines(out.getvalue()) == [
        {"type": "step_started", "scenarioId": "sc:1", "stepIndex": 0},
        {"type": "step_done", "scenarioId": "sc:1", "stepIndex": 0, "status": "failed", "votes": {"yes": 0, "total": 1},
         "reportRefs": [_traj_ref(traj), _evidence_ref(step_dir)], "errorType": "assertion_failed", "message": bounded}]
    doc = {"schema_version": 1, "engine": "novaact", "scope_id": "sc", "scenario_id": "sc:1", "step_index": 0,
           "step": {"keyword": "Then", "text": text}, "status": "failed", "message": bounded,
           "acts": [{"index": 0, "prompt": text[1:-1], "vote": False, "url": "https://x/0",
                     "frames": _frames(1, thought_at=(0,), screenshots={0: f"file://{step_dir}/act-0-frame-0.jpg"}),
                     "result": None, "error": None, "time_worked_s": None}]}
    assert typed(tree(logs_dir / "evidence")) == {
        ".": Dir(), "sc-1-32d3b688": Dir(), "sc-1-32d3b688/step-0": Dir(), "sc-1-32d3b688/step-0/act-0-frame-0.jpg": File(_JPG),
        "sc-1-32d3b688/step-0/evidence.json": _evidence_json(doc)}


def test_raised_act_evidence_records_error_with_empty_frames(logs_dir):
    boom = RuntimeError("act 挂了")
    boom.metadata = type("M", (), {"time_worked_s": 3.5,
                                   "trajectory_file_path": str(logs_dir / "act_9_trajectory.json")})()
    sink = _Sink()
    # 发出的事件不在比较之内：SDK 报出的轨迹文件不存在时，本机给出指向这个文件的引用，云端上传失败、不给引用，两种方式的写法不一致，
    # 这一项不写进期望
    assert typed(call_exit(rs._run_step, _Nova(act_raises=boom), "sc:1", {"index": 1, "keyword": "When", "text": '"点击登录"'}, 1, sink,
                           scope_id="sc")) == CallExit("error", "", "")
    # act 的 error 是抛出的异常 type: message；异常的 metadata 仍带费用
    doc = {"schema_version": 1, "engine": "novaact", "scope_id": "sc", "scenario_id": "sc:1", "step_index": 1,
           "step": {"keyword": "When", "text": '"点击登录"'}, "status": "error", "message": "RuntimeError: act 挂了",
           "acts": [{"index": 0, "prompt": "点击登录", "vote": None, "url": None, "frames": [], "result": None,
                     "error": "RuntimeError: act 挂了", "time_worked_s": 3.5}]}
    assert typed(tree(logs_dir / "evidence")) == {
        ".": Dir(), "sc-1-32d3b688": Dir(), "sc-1-32d3b688/step-1": Dir(), "sc-1-32d3b688/step-1/evidence.json": _evidence_json(doc)}


def test_deterministic_and_nav_steps_produce_no_evidence(logs_dir):
    sink = _Sink()
    assert typed((call_exit(rs._run_step, _Nova(), "sc:1", {"index": 0, "keyword": "Given", "text": '"https://example.com"'}, 1, sink,
                            scope_id="sc"),
                  list(sink), tree(logs_dir))) == (CallExit("passed", "", ""), [
        {"type": "step_started", "scenarioId": "sc:1", "stepIndex": 0},
        {"type": "step_done", "scenarioId": "sc:1", "stepIndex": 0, "status": "passed"}], {".": Dir()})


def test_no_artifacts_skips_evidence(logs_dir, monkeypatch):
    monkeypatch.setenv("GHERKAI_NO_ARTIFACTS", "1")
    sink = _Sink()
    traj = _write_traj(logs_dir, "a_trajectory.json", _synthetic(1))
    assert typed((call_exit(rs._run_step, _Nova(traj=traj), "sc:1", {"index": 0, "keyword": "When", "text": '"做事"'}, 1, sink, scope_id="sc"),
                  list(sink), tree(logs_dir))) == (CallExit("passed", "", ""), [
        {"type": "step_started", "scenarioId": "sc:1", "stepIndex": 0},
        {"type": "step_done", "scenarioId": "sc:1", "stepIndex": 0, "status": "passed"}],
        {".": Dir(), "a_trajectory.json": File(json.dumps(_synthetic(1)).encode("utf-8"))})


def test_evidence_skipped_when_logs_dir_unset(monkeypatch, tmp_path):
    monkeypatch.delenv("NOVA_LOGS_DIR", raising=False)
    monkeypatch.delenv("GHERKAI_NO_ARTIFACTS", raising=False)
    monkeypatch.setattr(rs, "_uploader_singleton", None)
    sink = _Sink()
    assert typed((call_exit(rs._run_step, _Nova(traj=None), "sc:1", {"index": 0, "keyword": "When", "text": '"做事"'}, 1, sink), list(sink))) == (
        CallExit("passed", "", ""), [{"type": "step_started", "scenarioId": "sc:1", "stepIndex": 0},
                                     {"type": "step_done", "scenarioId": "sc:1", "stepIndex": 0, "status": "passed"}])


# ---- best-effort（ADR 0042 决策二）：evidence 任一环失败 → 判定/事件照常、一行日志、无 evidence ref ----
@pytest.mark.parametrize("status_case", ["passed", "failed", "error"])
def test_evidence_failure_never_changes_verdict(logs_dir, monkeypatch, status_case):
    def _boom(**kwargs):
        raise OSError("磁盘满了")

    monkeypatch.setattr(rs._evidence, "write_step_evidence", _boom)
    traj = _write_traj(logs_dir, "act_0_x_trajectory.json", _synthetic(1, thought_at=(0,)))
    if status_case == "error":
        nova, step = _Nova(act_raises=RuntimeError("boom")), {"index": 0, "keyword": "When", "text": '"做事"'}
    else:
        nova = _Nova(traj=traj, value=(status_case == "passed"))
        step = {"index": 0, "keyword": "Then", "text": '"对吗"'}
    sink = _Sink()
    # 判定不因 evidence 失败改变（不翻 engine_error）
    done = {
        "passed": {"type": "step_done", "scenarioId": "sc:1", "stepIndex": 0, "status": "passed", "votes": {"yes": 1, "total": 1},
                   "reportRefs": [_traj_ref(traj)]},
        "failed": {"type": "step_done", "scenarioId": "sc:1", "stepIndex": 0, "status": "failed", "votes": {"yes": 0, "total": 1},
                   "reportRefs": [_traj_ref(traj)], "errorType": "assertion_failed", "message": 'AI 断言未过多数票（0/1）："对吗"'},
        "error": {"type": "step_done", "scenarioId": "sc:1", "stepIndex": 0, "status": "error", "errorType": "engine_error",
                  "message": "RuntimeError: boom"},
    }[status_case]
    # 产物落点里只有用例写下的轨迹
    assert typed((call_exit(rs._run_step, nova, "sc:1", step, 1, sink, scope_id="sc"), list(sink), tree(logs_dir))) == (
        CallExit(status_case, "", "本步证据未能保存（不影响本步判定）：OSError: 磁盘满了\n"),
        [{"type": "step_started", "scenarioId": "sc:1", "stepIndex": 0}, done],
        {".": Dir(), "act_0_x_trajectory.json": File(json.dumps(_synthetic(1, thought_at=(0,))).encode("utf-8"))})


def test_evidence_upload_failure_is_swallowed(logs_dir, monkeypatch):
    """evidence.json 的即时上传失败也只丢 ref（to_report_ref 的「失败即抛」契约不动，兜法在调用方）。

    只让 evidence.json 那次上传失败：同 step 的 trajectory 上传仍按 ADR 0029 原规则（失败即抛 → step 变
    error），best-effort 只承诺覆盖 evidence 自身失败。
    """
    real = rs._get_uploader()
    orig = real.to_report_ref

    def _fail(path):
        if path.endswith("evidence.json"):
            raise RuntimeError("s3 挂了")
        return orig(path)

    monkeypatch.setattr(real, "to_report_ref", _fail)
    monkeypatch.setattr(rs, "_uploader_singleton", real)
    traj = _write_traj(logs_dir, "act_0_x_trajectory.json", _synthetic(1, thought_at=(0,)))
    sink = _Sink()
    out = f"{logs_dir}/evidence/sc-1-32d3b688/step-0"
    assert typed((call_exit(rs._run_step, _Nova(traj=traj), "sc:1", {"index": 0, "keyword": "Then", "text": '"对吗"'}, 1, sink,
                            scope_id="sc"),
                  list(sink))) == (CallExit("passed", "", "本步证据未能保存（不影响本步判定）：RuntimeError: s3 挂了\n"), [
        {"type": "step_started", "scenarioId": "sc:1", "stepIndex": 0},
        {"type": "step_done", "scenarioId": "sc:1", "stepIndex": 0, "status": "passed", "votes": {"yes": 1, "total": 1},
         "reportRefs": [_traj_ref(traj)]}])
    # 上传失败的 evidence.json 与截图仍留在本地的步骤目录里
    doc = {"schema_version": 1, "engine": "novaact", "scope_id": "sc", "scenario_id": "sc:1", "step_index": 0,
           "step": {"keyword": "Then", "text": '"对吗"'}, "status": "passed", "message": None,
           "acts": [{"index": 0, "prompt": "对吗", "vote": True, "url": "https://x/0",
                     "frames": _frames(1, thought_at=(0,), screenshots={0: f"file://{out}/act-0-frame-0.jpg"}),
                     "result": None, "error": None, "time_worked_s": None}]}
    assert typed(tree(logs_dir / "evidence")) == {
        ".": Dir(), "sc-1-32d3b688": Dir(), "sc-1-32d3b688/step-0": Dir(), "sc-1-32d3b688/step-0/act-0-frame-0.jpg": File(_JPG),
        "sc-1-32d3b688/step-0/evidence.json": _evidence_json(doc)}


def test_error_text_prefers_sdk_message_and_is_single_line():
    """SDK 异常的 str() 是多行 repr（实际运行暴露：ActTimeoutError 把「原因」撑成十几行）——取 .message 首行、折叠空白、封顶。"""
    from gherkai_worker_novaact.run_scope import _error_text

    class ActTimeoutError(Exception):
        def __init__(self):
            self.message = "Timed out; try increasing the 'timeout' kwarg   on the 'act' call"
            super().__init__("\nActTimeoutError(\n    message = Timed out\n    metadata = ActMetadata(...)\n)\n\nPlease consider providing feedback: https://x")

    assert _error_text(ActTimeoutError()) == "ActTimeoutError: Timed out; try increasing the 'timeout' kwarg on the 'act' call"
    assert _error_text(RuntimeError("boom\nsecond line")) == "RuntimeError: boom"
    assert _error_text(RuntimeError("x" * 500)) == "RuntimeError: " + "x" * 300
    assert _error_text(RuntimeError("")) == "RuntimeError"


# ---- 截图字节：step_done **emit 之后**才入后台队列（ADR 0042 决策一「上传时机分两类」）----
class _TracingSink(list):
    """记 emit 与 enqueue 的**先后**（顺序即契约：判定绝不等截图字节）。"""

    def __init__(self, trace):
        super().__init__()
        self._trace = trace

    def emit(self, obj):
        self._trace.append(("emit", obj["type"]))
        self.append(obj)


def test_screenshots_enqueued_only_after_step_done_emit(logs_dir, monkeypatch):
    trace: list = []
    u = rs._get_uploader()      # no-op 路径的真上传器（单例已由 fixture 重置）
    monkeypatch.setattr(u, "enqueue", lambda paths: trace.append(("enqueue", list(paths))))
    traj = _write_traj(logs_dir, "act_0_x_trajectory.json", _synthetic(2, thought_at=(0,)))
    sink = _TracingSink(trace)
    out = f"{logs_dir}/evidence/sc-1-32d3b688/step-0"
    # step_started、step_done，然后才入队；入队的正是本步真写下的截图（绝对路径），与 evidence.json 里的 URI 同一批文件
    assert typed((call_exit(rs._run_step, _Nova(traj=traj), "sc:1", {"index": 0, "keyword": "Then", "text": '"对吗"'}, 1, sink,
                            scope_id="sc"),
                  trace, list(sink))) == (
        CallExit("passed", "", ""),
        [("emit", "step_started"), ("emit", "step_done"), ("enqueue", [f"{out}/act-0-frame-1.jpg"])],
        [{"type": "step_started", "scenarioId": "sc:1", "stepIndex": 0},
         {"type": "step_done", "scenarioId": "sc:1", "stepIndex": 0, "status": "passed", "votes": {"yes": 1, "total": 1},
          "reportRefs": [_traj_ref(traj), _evidence_ref(out)]}])
    doc = {"schema_version": 1, "engine": "novaact", "scope_id": "sc", "scenario_id": "sc:1", "step_index": 0,
           "step": {"keyword": "Then", "text": '"对吗"'}, "status": "passed", "message": None,
           "acts": [{"index": 0, "prompt": "对吗", "vote": True, "url": "https://x/1",
                     "frames": _frames(2, thought_at=(0,), screenshots={1: f"file://{out}/act-0-frame-1.jpg"}),
                     "result": None, "error": None, "time_worked_s": None}]}
    assert typed(tree(logs_dir / "evidence")) == {
        ".": Dir(), "sc-1-32d3b688": Dir(), "sc-1-32d3b688/step-0": Dir(), "sc-1-32d3b688/step-0/act-0-frame-1.jpg": File(_JPG),
        "sc-1-32d3b688/step-0/evidence.json": _evidence_json(doc)}


def test_no_enqueue_when_step_wrote_no_screenshot(logs_dir, monkeypatch):
    """确定性 step（含内建导航）不产 evidence → 一次入队都不该有（队列里不许有幻影文件）。"""
    trace: list = []
    u = rs._get_uploader()
    monkeypatch.setattr(u, "enqueue", lambda paths: trace.append(("enqueue", list(paths))))
    sink = _TracingSink(trace)
    assert typed((call_exit(rs._run_step, _Nova(), "sc:1", {"index": 0, "keyword": "Given", "text": '"https://example.com"'}, 1, sink,
                            scope_id="sc"),
                  trace, list(sink), tree(logs_dir))) == (
        CallExit("passed", "", ""), [("emit", "step_started"), ("emit", "step_done")],
        [{"type": "step_started", "scenarioId": "sc:1", "stepIndex": 0},
         {"type": "step_done", "scenarioId": "sc:1", "stepIndex": 0, "status": "passed"}],
        {".": Dir()})


class _NovaRaisesAfterFirstVote:
    """第一票正常回（带 trajectory → 有截图可入队），第二票抛——把 except 出口逼成「有截图的 error step」。"""

    def __init__(self, traj, exc):
        self._traj = traj
        self._exc = exc
        self._n = 0

    def act_get(self, instr, schema, timeout=None):
        self._n += 1
        if self._n > 1:
            raise self._exc
        return _Result(True, self._traj)


def test_error_step_also_enqueues_only_after_emit(logs_dir, monkeypatch):
    """except 出口（step 记 error）同守 emit→enqueue 序：三条出口共用一个收尾出口，不许有一条漏掉这层顺序。"""
    trace: list = []
    u = rs._get_uploader()
    monkeypatch.setattr(u, "enqueue", lambda paths: trace.append(("enqueue", list(paths))))
    traj = _write_traj(logs_dir, "act_0_x_trajectory.json", _synthetic(2, thought_at=(0,)))
    sink = _TracingSink(trace)
    out = f"{logs_dir}/evidence/sc-1-32d3b688/step-0"
    # 已写下的截图仍要入队（error 出口不因异常丢掉字节）：error 判定按 failed 的上界取末帧与首个含 thought 的帧
    assert typed((call_exit(rs._run_step, _NovaRaisesAfterFirstVote(traj, RuntimeError("第二票挂了")), "sc:1",
                            {"index": 0, "keyword": "Then", "text": '"对吗"'}, 2, sink, scope_id="sc"),
                  trace, list(sink))) == (
        CallExit("error", "", ""),
        [("emit", "step_started"), ("emit", "step_done"),
         ("enqueue", [f"{out}/act-0-frame-1.jpg", f"{out}/act-0-frame-0.jpg"])],
        [{"type": "step_started", "scenarioId": "sc:1", "stepIndex": 0},
         {"type": "step_done", "scenarioId": "sc:1", "stepIndex": 0, "status": "error", "errorType": "engine_error",
          "message": "RuntimeError: 第二票挂了", "reportRefs": [_traj_ref(traj), _evidence_ref(out)]}])
    # 第二票的 act 没有轨迹：帧为空，记下抛出的异常
    doc = {"schema_version": 1, "engine": "novaact", "scope_id": "sc", "scenario_id": "sc:1", "step_index": 0,
           "step": {"keyword": "Then", "text": '"对吗"'}, "status": "error", "message": "RuntimeError: 第二票挂了",
           "acts": [{"index": 0, "prompt": "对吗", "vote": True, "url": "https://x/1",
                     "frames": _frames(2, thought_at=(0,), screenshots={0: f"file://{out}/act-0-frame-0.jpg",
                                                                       1: f"file://{out}/act-0-frame-1.jpg"}),
                     "result": None, "error": None, "time_worked_s": None},
                    {"index": 1, "prompt": "对吗", "vote": None, "url": None, "frames": [], "result": None,
                     "error": "RuntimeError: 第二票挂了", "time_worked_s": None}]}
    assert typed(tree(logs_dir / "evidence")) == {
        ".": Dir(), "sc-1-32d3b688": Dir(), "sc-1-32d3b688/step-0": Dir(), "sc-1-32d3b688/step-0/act-0-frame-0.jpg": File(_JPG),
        "sc-1-32d3b688/step-0/act-0-frame-1.jpg": File(_JPG), "sc-1-32d3b688/step-0/evidence.json": _evidence_json(doc)}


def test_enqueue_failure_never_changes_verdict(logs_dir, monkeypatch):
    """入队本身抛（不该发生，但 best-effort 不留缺口，ADR 0042 决策二）→ 判定与事件照常、一行日志。"""
    u = rs._get_uploader()

    def _boom(paths):
        raise RuntimeError("队列坏了")

    monkeypatch.setattr(u, "enqueue", _boom)
    traj = _write_traj(logs_dir, "act_0_x_trajectory.json", _synthetic(1, thought_at=(0,)))
    sink = _Sink()
    out = f"{logs_dir}/evidence/sc-1-32d3b688/step-0"
    assert typed((call_exit(rs._run_step, _Nova(traj=traj), "sc:1", {"index": 0, "keyword": "Then", "text": '"对吗"'}, 1, sink,
                            scope_id="sc"),
                  list(sink))) == (CallExit("passed", "", "本步证据截图未能排入上传队列（不影响本步判定）：RuntimeError: 队列坏了\n"), [
        {"type": "step_started", "scenarioId": "sc:1", "stepIndex": 0},
        {"type": "step_done", "scenarioId": "sc:1", "stepIndex": 0, "status": "passed", "votes": {"yes": 1, "total": 1},
         "reportRefs": [_traj_ref(traj), _evidence_ref(out)]}])
    # 没能入队的截图仍留在本地的步骤目录里
    doc = {"schema_version": 1, "engine": "novaact", "scope_id": "sc", "scenario_id": "sc:1", "step_index": 0,
           "step": {"keyword": "Then", "text": '"对吗"'}, "status": "passed", "message": None,
           "acts": [{"index": 0, "prompt": "对吗", "vote": True, "url": "https://x/0",
                     "frames": _frames(1, thought_at=(0,), screenshots={0: f"file://{out}/act-0-frame-0.jpg"}),
                     "result": None, "error": None, "time_worked_s": None}]}
    assert typed(tree(logs_dir / "evidence")) == {
        ".": Dir(), "sc-1-32d3b688": Dir(), "sc-1-32d3b688/step-0": Dir(), "sc-1-32d3b688/step-0/act-0-frame-0.jpg": File(_JPG),
        "sc-1-32d3b688/step-0/evidence.json": _evidence_json(doc)}


# ---- 收尾排空（ADR 0042 决策一：scope 末 30s / 提前退出 6s，位置在会话释放之后、flush 之前）----
class _RecUploader:
    """记录 drain / flush 调用的假上传器（顺序与超时参数都是契约）。"""

    enabled = True

    def __init__(self, trace, drained=True):
        self._trace = trace
        self._drained = drained

    def drain(self, timeout_s):
        self._trace.append(("drain", timeout_s))
        return self._drained

    def flush_and_cleanup(self, d):
        self._trace.append(("flush", str(d)))

    def to_report_ref(self, path):       # main() 只在 session_summary 存在时才调（本组用例不产）
        raise AssertionError("本用例不该走到 summary 上传")


def test_drain_noop_when_uploader_never_used(monkeypatch):
    """零 evidence（单例还没造）→ 直接返回；且**不在退出路径上现造上传器**（半注入会 fail-loud 抛）。"""
    monkeypatch.setattr(rs, "_uploader_singleton", None)
    monkeypatch.setenv("ARTIFACT_S3_BUCKET", "bkt")
    monkeypatch.delenv("NOVA_LOGS_DIR", raising=False)
    assert typed((call_exit(rs._drain_evidence_uploads, 6.0, flush_follows=False), rs._uploader_singleton)) == (CallExit(None, "", ""), None)


def test_drain_logs_one_line_when_not_fully_drained(monkeypatch):
    """提前退出路径（其后不 flush）：超时提示只说已放弃与不影响什么——不承诺任何后续兜底（与 Midscene 同一句）。"""
    trace: list = []
    monkeypatch.setattr(rs, "_uploader_singleton", _RecUploader(trace, drained=False))
    assert typed((call_exit(rs._drain_evidence_uploads, 6.0, flush_follows=False), trace)) == (
        CallExit(None, "", "部分证据截图未能在收尾预算内传完（已放弃，不影响判定结果；仍可看引擎原生报告）\n"), [("drain", 6.0)])


def test_drain_timeout_before_flush_promises_flush_not_abandonment(monkeypatch):
    """scope 末（其后紧跟整目录 flush）：超时不等于丢，提示只说改由收尾统一上传、不吓人。"""
    trace: list = []
    monkeypatch.setattr(rs, "_uploader_singleton", _RecUploader(trace, drained=False))
    assert typed((call_exit(rs._drain_evidence_uploads, 6.0, flush_follows=True), trace)) == (
        CallExit(None, "", "部分证据截图未能在收尾预算内传完（剩余的改由收尾统一上传；判定与报告不受影响）\n"), [("drain", 6.0)])


# ---- main() 三条收尾路径的接线（fake 掉 SDK：不建会话、零费用）----
class _FakeCm:
    """结构相同的上下文管理器替身（给 with wf 用）。"""

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _FakeBrowserClient:
    """BrowserClient 的替身：start 记 ("session_start", 参数)，再调 on_start（置停止信号）或抛 raises（建连失败、无会话）；stop 记
    ("session_stop",)。"""

    def __init__(self, on_start=None, raises=None, trace=None):
        self._on_start, self._raises, self._trace = on_start, raises, trace
        self.session_id = None
        self.identifier = None

    def start(self, **kw):
        self._trace.append(("session_start", kw))
        if self._raises is not None:
            raise self._raises
        if self._on_start:
            self._on_start()
        self.identifier, self.session_id = "aws.browser.v1", "sess-fake"
        return self.session_id

    def generate_ws_headers(self):
        return ("ws://fake", {})

    def stop(self):
        self._trace.append(("session_stop",))
        self.session_id = self.identifier = None
        return True


class _FakeNovaAct:
    def __init__(self, trace=None, **kw):
        self._trace = trace

    def get_session_id(self):
        return "nova-sess-fake"

    def __enter__(self):
        return self

    def __exit__(self, *a):
        if self._trace is not None:
            self._trace.append(("nova_exit",))
        return False


class _RaisingSink:
    """scope_started 时抛：模拟会话已起、NovaAct 已进入之后 body 才抛异常（覆盖「先释放会话再排空」）。"""

    def __init__(self, exc):
        self._exc = exc

    def emit(self, ev):
        if ev.get("type") == "scope_started":
            raise self._exc

    def flush(self):
        pass


_MAIN_RUN = "20260629T141207Z-a3f9c1"
# job 行的必有键都要带；scenarios 空 → 只执行到收尾序列
_MAIN_JOB = {"schemaVersion": 2, "scope": {"id": "x", "name": "x"}, "engine": "novaact", "scenarios": [], "assertionVotes": 1,
             "timeoutS": None, "target": {"device": "desktop", "uiKind": "web"}, "deviceRequest": None}
# 起会话只带请求名：没有 profile 配置、用默认浏览器标识，会话从干净状态起步（ADR 0028「Nova 会话由 worker 自己持有」）；
# 请求名的规则见 test_session_events.py
_SESSION_START = ("session_start", {"name": f"gherkai:{_MAIN_RUN}:{hashlib.sha256(b'x').hexdigest()[:16]}:1:x"})
_SESSION_STDERR = ("worker: AgentCore browser session started: sess-fake\n"
                   "worker: AgentCore session sess-fake uses Nova Act session nova-sess-fake (trajectory directory name)\n")


@pytest.fixture
def main_fakes(monkeypatch, logs_dir):
    """把 main() 的 SDK 面全 fake 掉（事件写到标准输出）。"""
    monkeypatch.setattr(rs.signal, "signal", lambda s, h: None)
    monkeypatch.setattr(rs, "_stop_signum", None)  # 停止信号由用例经真实的信号处理函数送到；别的用例留下的信号号不带进来
    monkeypatch.setattr(rs, "ensure_workflow_definition", lambda *a, **k: None)
    monkeypatch.setattr(rs, "Workflow", lambda **k: _FakeCm())      # with wf: 用同一个上下文管理器形状
    monkeypatch.setattr(rs, "get_current_workflow", lambda: None)
    monkeypatch.setattr(rs, "set_current_workflow", lambda w: None)
    monkeypatch.setattr(rs, "NovaAct", lambda **k: _FakeNovaAct())
    monkeypatch.setenv("RUN_ID", _MAIN_RUN)  # 起 worker 的一方总会注入它（浏览器会话的请求名要用）
    rs._stop.clear()
    yield monkeypatch
    rs._stop.clear()


def _main():
    """以 job 模式从 worker 的入口执行一次：标准输入是 _MAIN_JOB 这一行。"""
    return main_exit(rs.main, [], stdin=json.dumps(_MAIN_JOB).encode("utf-8") + b"\n")


def _install_browser_client(monkeypatch, trace, on_enter=None, raises=None):
    """装 AgentCore 会话面的替身：BrowserClient（Start / 取 CDP 连接头 / Stop），调用记进 trace。"""
    monkeypatch.setattr(rs, "BrowserClient", lambda region=None: _FakeBrowserClient(on_enter, raises=raises, trace=trace))


def test_scope_end_drains_before_flush(main_fakes, logs_dir):
    """正常完成：先有界排空队列（30s）、再整目录 flush（flush 只兜漏网的）。顺序反了就等于没有队列。"""
    trace: list = []
    main_fakes.setattr(rs, "_uploader_singleton", _RecUploader(trace))
    _install_browser_client(main_fakes, trace)
    got = _main()
    assert typed((got.code, json_lines(got.out), got.err, trace)) == (
        0,
        [{"type": "session_opened", "scopeId": "x", "sessionId": "sess-fake", "name": "sess-fake", "origin": "created"},
         {"type": "scope_started", "scopeId": "x", "sessionId": "sess-fake"},
         {"type": "session_closed", "scopeId": "x", "sessionId": "sess-fake", "name": "sess-fake", "release": "confirmed"},
         {"type": "scope_done", "scopeId": "x", "sessionId": "sess-fake"}],
        _SESSION_STDERR,
        [_SESSION_START, ("session_stop",), ("drain", 30.0), ("flush", str(logs_dir))])


def test_stop_signal_path_drains_after_session_release(main_fakes):
    """协作停：会话上下文退出、释放完会话之后才排空，用退出段预算；不 flush（中断产物留本地）。停止信号在 NovaAct 连接建立时到达，
    两步释放（关 NovaAct 连接、Stop 会话）因此都进同一条 trace——把 drain 挪到释放之前这里立刻变红。"""
    trace: list = []
    main_fakes.setattr(rs, "_uploader_singleton", _RecUploader(trace))

    def _nova_then_stop(**k):
        # 停止信号在 NovaAct 连接建立时到达（Start 返回时就到达的情形不建 NovaAct 连接，见 test_session_events.py）
        _stop_signal()
        return _FakeNovaAct(trace=trace)

    main_fakes.setattr(rs, "NovaAct", _nova_then_stop)
    _install_browser_client(main_fakes, trace)
    got = _main()
    assert typed((got.code, json_lines(got.out), got.err, trace)) == (
        0,
        [{"type": "session_opened", "scopeId": "x", "sessionId": "sess-fake", "name": "sess-fake", "origin": "created"},
         {"type": "session_closed", "scopeId": "x", "sessionId": "sess-fake", "name": "sess-fake", "release": "confirmed"}],
        _SESSION_STDERR + "worker: signal 15 received, cooperative stop — session shutdown complete\n",
        [_SESSION_START, ("nova_exit",), ("session_stop",), ("drain", 6.0)])


def test_network_exhausted_path_drains(main_fakes):
    trace: list = []
    main_fakes.setattr(rs, "_uploader_singleton", _RecUploader(trace))
    main_fakes.setattr(rs, "_is_transient_network", lambda e, connecting=False: True)
    main_fakes.setattr(rs, "_backoff_interrupted", lambda attempt: False)
    _install_browser_client(main_fakes, trace, raises=OSError("dns 抖了"))
    names = [f"gherkai:{_MAIN_RUN}:{hashlib.sha256(b'x').hexdigest()[:16]}:{n}:x" for n in (1, 2, 3, 4)]
    assert typed((_main(), trace)) == (
        Exit(80, "", "worker: 建连失败（attempt 1），退避后重试：dns 抖了\n"
                     "worker: 建连失败（attempt 2），退避后重试：dns 抖了\n"
                     "worker: 建连失败（attempt 3），退避后重试：dns 抖了\n"
                     "worker: 建连重试耗尽（4 次），网络/SSL 瞬时故障：dns 抖了\n"
                     "worker: connect retries exhausted, exiting with network code\n"),
        [("session_start", {"name": name}) for name in names] + [("drain", 6.0)])


def test_exception_path_drains_and_still_raises(main_fakes):
    """异常退出路径（第三条）：会话已起后才抛异常 → 先释放会话（两个 __exit__）、再排空一次，异常仍原样冒泡。

    异常从入口冒出，真实进程里由解释器写回溯、以 1 退出；执行入口不仿真这一段，所以这里比冒出的异常，与它冒出之前两条流上写出的
    全文。"""
    trace: list = []
    main_fakes.setattr(rs, "_uploader_singleton", _RecUploader(trace))
    main_fakes.setattr(rs, "_is_transient_network", lambda e, connecting=False: False)
    main_fakes.setattr(rs, "NovaAct", lambda **k: _FakeNovaAct(trace=trace))
    main_fakes.setattr(rs, "EventSink", type("E", (), {"from_env": staticmethod(lambda *, log: _RaisingSink(RuntimeError("会话炸了")))}))
    _install_browser_client(main_fakes, trace)
    got = raised_exit(rs.main, [], stdin=json.dumps(_MAIN_JOB).encode("utf-8") + b"\n")
    assert typed((got, trace)) == (
        CallExit(Raised(RuntimeError, "会话炸了"), "", _SESSION_STDERR), [_SESSION_START, ("nova_exit",), ("session_stop",), ("drain", 6.0)])


def test_error_text_redacts_before_truncation():
    """隧道地址落在 300 字边界上时先脱敏再截断（ADR 0035 决策 5）：截在 userinfo 中间会丢掉 `@`、出口处的规则就抓不到。"""
    from gherkai_worker_novaact.run_scope import _error_text
    pad = "x" * 280
    e = RuntimeError(f"{pad} https://Ab12Cd34:XyZ09PqRsTuVw@h.ngrok.example/?lang=en")
    assert _error_text(e) == f"RuntimeError: {pad} https://***@h.ngrok"
