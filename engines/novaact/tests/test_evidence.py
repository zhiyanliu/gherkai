"""step 级机读证据（evidence，ADR 0042 决策一/二/六）单测：映射 / 截图上界 / 目录键 / best-effort 钩子。

纯 python：不连 AWS、不起浏览器、不解真 SDK。映射由**真产物裁成的 fixture** 锁定
（`fixtures/nova_*_traj.json` 是真 `_trajectory.json`，base64 图裁成短前缀）——SDK 格式漂移在升版后运行测试时变红
（ADR 0042 决策六防线 2）。钩子侧注 fake nova + fake sink（与 test_run_step.py 同风格）。
"""
from __future__ import annotations

import base64
import io
import json
from pathlib import Path

import pytest

from gherkai_worker_novaact import evidence as ev
from gherkai_worker_novaact import run_scope as rs

FIXTURES = Path(__file__).parent / "fixtures"


def _fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


# ---- 映射：断言 act（act_get：think + return）----
def test_assert_fixture_maps_thought_result_url_vote():
    traj = _fixture("nova_assert_traj.json")
    rec = ev.ActRecord(index=0, prompt="当前页面是关于 OpenAI 的维基百科词条页", vote=False, time_worked_s=9.82)
    act = ev.act_evidence(rec, traj)
    assert len(act["frames"]) == 1
    frame = act["frames"][0]
    assert frame["thought"].startswith("I am on the Wikipedia page for OpenAI.")
    assert frame["actions"] == []                       # think/return 都不算动作
    assert frame["url"] == "https://en.wikipedia.org/wiki/OpenAI"
    assert frame["screenshot"] is None                  # 未被截图策略选中前一律 null
    assert act["result"] == {"value": "true"}           # return call 的 kwargs 原样
    assert act["url"] == "https://en.wikipedia.org/wiki/OpenAI"  # 末 frame 的 active_url
    assert act["vote"] is False                         # 票不从 result 反推（这里 result 看似为真、票记 no）
    assert act["error"] is None and act["time_worked_s"] == 9.82


def test_prompt_is_worker_instruction_not_sdk_rewritten_one():
    """SDK 在 act_get 的 prompt 尾部追加了 jsonschema 样板 → evidence 必须用 worker 自己那串（ADR 0042 决策六防线 1）。"""
    traj = _fixture("nova_assert_traj.json")
    assert "jsonschema" in traj["prompt"]               # 真产物如此（漂移即此断言先红）
    act = ev.act_evidence(ev.ActRecord(index=0, prompt="当前页面是关于 OpenAI 的维基百科词条页"), traj)
    assert act["prompt"] == "当前页面是关于 OpenAI 的维基百科词条页"
    assert "jsonschema" not in act["prompt"]


# ---- 映射：动作 act（act：think + agentType + waitForPageToSettle + takeObservation，两 frame）----
def test_act_fixture_maps_actions_by_name_and_last_frame_url():
    traj = _fixture("nova_act_traj.json")
    act = ev.act_evidence(ev.ActRecord(index=1, prompt="在搜索框输入 OpenAI 并提交搜索"), traj)
    assert len(act["frames"]) == 2
    assert [a["name"] for a in act["frames"][0]["actions"]] == [
        "agentType", "waitForPageToSettle", "takeObservation"]
    assert act["frames"][0]["actions"][0]["args"]["value"] == "OpenAI"     # args 即 kwargs 原样透传
    assert act["frames"][0]["url"] == "https://www.wikipedia.org/"
    assert act["frames"][1]["actions"] == []                              # 末 frame 只有 think + return
    assert act["result"] == {"value": ""}                                 # 末 frame 的 return
    assert act["url"] == "https://en.wikipedia.org/wiki/OpenAI"           # 末 frame，不是首 frame
    assert act["vote"] is None                                            # 动作 act 不投票
    assert act["time_worked_s"] == pytest.approx(26.921343088150024)      # 容缺回落读 json 的 metadata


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
    act = ev.act_evidence(rec, None)
    assert act["frames"] == [] and act["url"] is None and act["result"] is None
    assert act["error"] == "ActTimeoutError: 超时"
    assert act["prompt"] == "点击登录" and act["time_worked_s"] == 12.0


# ---- 文档骨架：键名与 ADR 0042 决策一的 schema 逐字一致 ----
def test_step_evidence_schema_keys():
    doc = ev.step_evidence(
        scope_id="features/login.feature:6", scenario_id="features/login.feature:12", step_index=2,
        keyword="Then", text="页面显示「登录成功」", status="failed", message="AI 断言未过多数票（0/1）：…",
        acts=[ev.ActRecord(index=0, prompt="页面显示「登录成功」", vote=False)],
        trajectories=[_fixture("nova_assert_traj.json")])
    assert list(doc) == ["schema_version", "engine", "scope_id", "scenario_id", "step_index",
                         "step", "status", "message", "acts"]
    assert doc["schema_version"] == 1 and doc["engine"] == "novaact"
    assert doc["step"] == {"keyword": "Then", "text": "页面显示「登录成功」"}
    assert list(doc["acts"][0]) == ["index", "prompt", "vote", "url", "frames", "result",
                                    "error", "time_worked_s"]
    assert list(doc["acts"][0]["frames"][0]) == ["url", "thought", "actions", "screenshot"]


def test_missing_trajectory_for_an_act_is_tolerated():
    doc = ev.step_evidence(scope_id=None, scenario_id=None, step_index=0, keyword=None, text=None,
                           status="error", acts=[ev.ActRecord(index=0)], trajectories=[])
    assert doc["acts"][0]["frames"] == []


# ---- 截图选择的上界（ADR 0042 决策一 截图策略）----
def _synthetic(n_frames: int, thought_at=()) -> dict:
    """n 帧的合成 trajectory：thought_at 里的帧带 think call，每帧都有可解的 data URL 图。"""
    img = "data:image/jpeg;base64," + base64.b64encode(b"\xff\xd8\xff\xd9jpg").decode()
    steps = []
    for j in range(n_frames):
        calls = [{"name": "agentClick", "kwargs": {"box": f"<box>{j}</box>"}}]
        if j in thought_at:
            calls.insert(0, {"name": "think", "kwargs": {"value": f"thought {j}"}})
        steps.append({"active_url": f"https://x/{j}", "image": img, "program": {"calls": calls}})
    return {"steps": steps}


def _picks(status: str, trajs) -> list[tuple[int, int]]:
    acts = [ev.ActRecord(index=i) for i in range(len(trajs))]
    doc = ev.step_evidence(scope_id="s", scenario_id="sc:1", step_index=0, keyword="Then", text="t",
                           status=status, acts=acts, trajectories=trajs)
    return ev.select_screenshots(doc)


def test_passed_step_keeps_only_last_frame_per_act():
    assert _picks("passed", [_synthetic(5, thought_at=(1, 4)), _synthetic(3, thought_at=(0,))]) == [(0, 4), (1, 2)]


def test_failed_step_takes_last_frame_and_first_frame_with_thought():
    assert _picks("failed", [_synthetic(5, thought_at=(1, 4))]) == [(0, 4), (0, 1)]


def test_error_step_uses_same_bounds_as_failed():
    assert _picks("error", [_synthetic(3, thought_at=(2,))]) == [(0, 2)]  # 末帧即首个含 thought 帧 → 去重后一张


def test_no_thought_frames_yields_only_last_frame():
    assert _picks("failed", [_synthetic(4)]) == [(0, 3)]


def test_failed_act_candidates_are_last_frame_and_first_thought_only():
    # Nova 侧候选恒 ≤ 2（末帧 + 首个含 thought 帧；第三项「出错帧」无对应物：抛错 act 无 json、frame 无出错标记），
    # 故 K=3 的截断分支在本引擎不可达——锁定候选集形状，候选若膨胀成「所有含 thought 帧」立刻变红。
    picks = _picks("failed", [_synthetic(30, thought_at=tuple(range(30)))])
    assert picks == [(0, 29), (0, 0)]
    assert len(picks) <= ev.MAX_SHOTS_PER_ACT


def test_per_step_cap_truncates_at_twelve():
    picks = _picks("failed", [_synthetic(5, thought_at=(1, 4)) for _ in range(9)])  # 9 act 各 2 张、共 18 张候选
    assert len(picks) == ev.MAX_SHOTS_PER_STEP == 12
    assert picks[-1] == (5, 1)                       # 逐 act 依序取满即停（第 6 个 act 的第二张为止）
    assert not any(i >= 6 for i, _ in picks)


def test_empty_frames_act_contributes_no_screenshot():
    assert _picks("error", [None, _synthetic(2)]) == [(1, 1)]


# ---- scenario 键：确定性、不二次撞名、不用显示名（ADR 0042 决策一）----
def test_scenario_key_is_deterministic_and_escapes_separators():
    k = ev.scenario_key("features/login.feature:12")
    assert k == ev.scenario_key("features/login.feature:12")
    assert "/" not in k and ":" not in k and " " not in k


def test_scenario_key_no_collision_after_escaping():
    """转义会把这两个 id 压成同一串（uri 里的分隔符差异），短哈希把它们分开——撞了就会让 evidence 静默互相覆盖。"""
    a = ev.scenario_key("features/login.feature:12")
    b = ev.scenario_key("features-login.feature-12")
    assert a != b
    assert ev.scenario_key("a/b:1:2") != ev.scenario_key("a/b:1-2")


def test_scenario_key_survives_non_ascii_and_empty_ids():
    assert ev.scenario_key("特性/登录.feature:12") != ev.scenario_key("特性/登录.feature:13")
    assert ev.scenario_key("") and ev.scenario_key(None)     # 容缺：至少给出哈希段
    assert ev.scenario_key("///") not in (".", "..", "")      # 不产出危险目录名


def test_scenario_key_does_not_use_display_name():
    """同一份显示名可属不同 scenario（同文件重名 / @scope 跨文件合并）→ 键只由 id 派生。"""
    assert ev.scenario_key("features/a.feature:3") != ev.scenario_key("features/b.feature:3")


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
    path = written.json_path
    out = ev.step_dir(tmp_path, "features/login.feature:12", 2)
    assert Path(path) == out / "evidence.json"
    # 回传的截图清单就是真写下的那些（调用方拿它入队，ADR 0042 决策一）：与目录里的 .jpg 一一对应、顺序即帧序
    assert [Path(x).name for x in written.screenshots] == ["act-0-frame-4.jpg", "act-0-frame-1.jpg"]
    assert sorted(written.screenshots) == sorted(str(x) for x in out.glob("*.jpg"))
    assert out.parent.parent == tmp_path / "evidence" and out.name == "step-2"
    assert sorted(p.name for p in out.iterdir()) == [
        "act-0-frame-1.jpg", "act-0-frame-4.jpg", "evidence.json"]
    doc = json.loads(Path(path).read_text(encoding="utf-8"))
    shots = [f["screenshot"] for f in doc["acts"][0]["frames"]]
    assert shots[1].endswith("act-0-frame-1.jpg") and shots[4].endswith("act-0-frame-4.jpg")
    assert shots[0] is None and shots[2] is None and shots[3] is None   # 未选中的 frame 仍留 thought/actions
    assert doc["acts"][0]["frames"][0]["actions"][0]["name"] == "agentClick"
    assert (out / "act-0-frame-4.jpg").read_bytes().startswith(b"\xff\xd8")


def test_undecodable_image_leaves_screenshot_null(tmp_path):
    """真 fixture 的 base64 被裁短（解不开）→ 截图给 null、evidence.json 照落（逐字段容缺）。"""
    traj_path = tmp_path / "act_0_trajectory.json"
    traj_path.write_text(json.dumps(_fixture("nova_assert_traj.json")), encoding="utf-8")
    written = ev.write_step_evidence(
        base_dir=tmp_path, scope_id="s", scenario_id="sc:1", step_index=0, keyword="Then", text="t",
        status="failed", message=None,
        acts=[ev.ActRecord(index=0, prompt="t", vote=False, trajectory_path=str(traj_path))],
        ref_for=lambda p: f"file://{p}")
    doc = json.loads(Path(written.json_path).read_text(encoding="utf-8"))
    assert doc["acts"][0]["frames"][0]["screenshot"] is None
    assert not list(ev.step_dir(tmp_path, "sc:1", 0).glob("*.jpg"))
    assert written.screenshots == []   # 没写下的图不入队（队列里不许有幻影文件）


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


def _strict_json(text: str):
    """按标准 JSON 读：NaN、Infinity、-Infinity 字面量读不成。"""
    def reject(literal):
        raise ValueError(f"{literal} 不属标准 JSON")
    return json.loads(text, parse_constant=reject)


def test_written_evidence_is_standard_json_with_non_finite_numbers_from_the_trajectory_as_null(tmp_path):
    """轨迹里有 NaN、Infinity、-Infinity（ADR 0042「产什么」）：写出的 evidence.json 按标准 JSON 读得回，动作参数、act 的返回值与
    耗时（act 记录里没有耗时，取轨迹元数据里的那一项）里的这几处是 null，其余内容与轨迹里的相同；读 SDK 轨迹的那一处照常宽松读，读得出
    这份轨迹。"""
    traj_path = tmp_path / "act_0_trajectory.json"
    traj_path.write_text(json.dumps(NON_FINITE_TRAJECTORY), encoding="utf-8")
    raw = traj_path.read_text(encoding="utf-8")
    # 前提：轨迹里是这几个字面量
    assert (raw.count('"value": NaN'), "[1, Infinity]" in raw, '"x": -Infinity' in raw,
            '"time_worked_s": Infinity' in raw) == (2, True, True, True)
    written = ev.write_step_evidence(
        base_dir=tmp_path, scope_id="s", scenario_id="sc:1", step_index=0, keyword="When", text="向下滚动",
        status="passed", message=None, acts=[ev.ActRecord(index=0, prompt="向下滚动", trajectory_path=str(traj_path))],
        ref_for=lambda p: f"file://{p}")
    assert _strict_json(Path(written.json_path).read_text(encoding="utf-8")) == {
        "schema_version": 1, "engine": "novaact", "scope_id": "s", "scenario_id": "sc:1", "step_index": 0,
        "step": {"keyword": "When", "text": "向下滚动"}, "status": "passed", "message": None,
        "acts": [{"index": 0, "prompt": "向下滚动", "vote": None, "url": "https://app.example/",
                  "frames": [{"url": "https://app.example/", "thought": "看一眼",
                              "actions": [{"name": "agentScroll",
                                           "args": {"value": None, "deltas": [1, None], "box": {"origin": {"x": None, "y": 2.5}}}}],
                              "screenshot": None}],
                  "result": {"value": None, "label": "ok"}, "error": None, "time_worked_s": None}]}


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
    text = Path(written.json_path).read_bytes().decode("utf-8")  # 严格解码：不是 UTF-8 时抛 UnicodeDecodeError
    assert ('"thought": "看到😀和\\ud83d"' in text, '"\\udc00键": "输入"' in text) == (True, True)
    assert _strict_json(text) == {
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
    raw = Path(written.json_path).read_text(encoding="utf-8")
    assert "u1:p1@" not in raw
    assert "***@" in raw
    doc = json.loads(raw)
    assert doc["step"]["text"] == '打开 "https://***@h.example/login"'
    assert doc["message"] == "页面停在 https://***@h.example/home 未跳转"
    act = doc["acts"][0]
    assert act["prompt"] == "确认 https://***@h.example/home 已加载"
    assert act["url"] == "https://***@h.example/home"
    assert act["frames"][0]["url"] == "https://***@h.example/login"
    assert act["frames"][1]["thought"] == "已打开 https://***@h.example/home"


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
    text = Path(written.json_path).read_bytes().decode("utf-8")  # 严格解码：不是 UTF-8 时抛 UnicodeDecodeError
    assert _strict_json(text) == {
        "schema_version": 1, "engine": "novaact", "scope_id": "s", "scenario_id": "sc:1", "step_index": 0,
        "step": {"keyword": "When", "text": "打开"}, "status": "passed", "message": None,
        "acts": [{"index": 0, "prompt": "打开", "vote": None, "url": "https://h.example/remote-endpoint/***/wd/hub",
                  "frames": [{"url": "https://h.example/remote-endpoint/***/wd/hub",
                              "thought": "已打开 https://t.example/x?gherkai_tunnel_token=***&y=1",
                              "actions": [], "screenshot": None}],
                  "result": {"value": "ok"}, "error": None, "time_worked_s": None}]}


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


def _done(sink):
    return next(e for e in sink if e["type"] == "step_done")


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


def test_step_done_carries_evidence_ref_appended_after_trajectory(logs_dir):
    traj = _write_traj(logs_dir, "act_0_x_trajectory.json", _synthetic(2, thought_at=(0,)))
    sink = _Sink()
    assert rs._run_step(_Nova(traj=traj), "features/login.feature:12",
                        {"index": 2, "keyword": "Then", "text": '"页面显示登录成功"'}, 1, sink,
                        scope_id="features/login.feature:6") == "passed"
    refs = _done(sink)["reportRefs"]
    assert [r["kind"] for r in refs] == ["trajectory", "evidence"]   # 两者组合、不互相覆盖
    assert refs[1]["label"] == "evidence"
    doc = json.loads(Path(refs[1]["ref"][len("file://"):]).read_text(encoding="utf-8"))
    assert doc["scope_id"] == "features/login.feature:6"
    assert doc["scenario_id"] == "features/login.feature:12" and doc["step_index"] == 2
    assert doc["status"] == "passed" and doc["step"]["keyword"] == "Then"
    assert doc["acts"][0]["vote"] is True and doc["acts"][0]["prompt"] == "页面显示登录成功"
    assert doc["acts"][0]["frames"][1]["screenshot"].endswith("act-0-frame-1.jpg")  # passed → 每 act 末帧一张


def test_failed_assertion_evidence_has_all_votes_and_message(logs_dir):
    traj = _write_traj(logs_dir, "act_0_x_trajectory.json", _synthetic(1, thought_at=(0,)))
    sink = _Sink()
    assert rs._run_step(_Nova(traj=traj, value=False), "sc:1",
                        {"index": 0, "keyword": "Then", "text": '"对吗"'}, 3, sink, scope_id="sc") == "failed"
    doc = json.loads(Path(_done(sink)["reportRefs"][-1]["ref"][len("file://"):]).read_text(encoding="utf-8"))
    assert doc["status"] == "failed" and doc["message"].startswith("AI 断言未过多数票（0/3）")
    assert [a["index"] for a in doc["acts"]] == [0, 1, 2]           # N 票对应 N 个 act
    assert all(a["vote"] is False for a in doc["acts"])


def test_long_failure_message_is_bounded_before_evidence_and_logged_once(logs_dir, capsys):
    """AI 断言未过的说明拼进了 step 原文：超出事件的上限时在产 evidence 之前截断（ADR 0024「字段语义」节「单条事件的大小」条），
    evidence.json 冗余记下的说明与 step_done 的一致（ADR 0042 决策一）；完整说明只写一次日志（sink 那一次不再重复）。"""
    import io
    from gherkai_worker_novaact.lib.event_bounds import MESSAGE_MAX_BYTES
    from gherkai_worker_novaact.lib.event_sink import EventSink

    traj = _write_traj(logs_dir, "act_0_x_trajectory.json", _synthetic(1, thought_at=(0,)))
    text = '"页面显示' + "很长的断言" * 1000 + '"'
    out = io.StringIO()
    sink = EventSink(out=out, log=rs.log)
    assert rs._run_step(_Nova(traj=traj, value=False), "sc:1", {"index": 0, "keyword": "Then", "text": text}, 1, sink,
                        scope_id="sc") == "failed"
    done = [json.loads(x) for x in out.getvalue().splitlines() if '"step_done"' in x][0]
    assert len(done["message"].encode("utf-8")) <= MESSAGE_MAX_BYTES
    assert done["message"].startswith("AI 断言未过多数票（0/1）：")
    doc = json.loads(Path(done["reportRefs"][-1]["ref"][len("file://"):]).read_text(encoding="utf-8"))
    assert doc["message"] == done["message"]
    err = capsys.readouterr().err
    assert err.count("完整说明：") == 1 and err.rstrip("\n").endswith(text), err[-200:]


def test_raised_act_evidence_records_error_with_empty_frames(logs_dir):
    boom = RuntimeError("act 挂了")
    boom.metadata = type("M", (), {"time_worked_s": 3.5,
                                   "trajectory_file_path": str(logs_dir / "act_9_trajectory.json")})()
    sink = _Sink()
    assert rs._run_step(_Nova(act_raises=boom), "sc:1",
                        {"index": 1, "keyword": "When", "text": '"点击登录"'}, 1, sink, scope_id="sc") == "error"
    doc = json.loads(Path(_done(sink)["reportRefs"][-1]["ref"][len("file://"):]).read_text(encoding="utf-8"))
    assert doc["status"] == "error"
    assert doc["acts"][0]["error"] == "RuntimeError: act 挂了"      # 抛出的异常 type: message
    assert doc["acts"][0]["frames"] == [] and doc["acts"][0]["prompt"] == "点击登录"
    assert doc["acts"][0]["time_worked_s"] == 3.5                   # 异常 metadata 仍带费用


def test_deterministic_and_nav_steps_produce_no_evidence(logs_dir):
    sink = _Sink()
    rs._run_step(_Nova(), "sc:1", {"index": 0, "keyword": "Given", "text": '"https://example.com"'},
                 1, sink, scope_id="sc")
    assert "reportRefs" not in _done(sink)
    assert not (logs_dir / "evidence").exists()


def test_no_artifacts_skips_evidence(logs_dir, monkeypatch):
    monkeypatch.setenv("GHERKAI_NO_ARTIFACTS", "1")
    sink = _Sink()
    rs._run_step(_Nova(traj=_write_traj(logs_dir, "a_trajectory.json", _synthetic(1))), "sc:1",
                 {"index": 0, "keyword": "When", "text": '"做事"'}, 1, sink, scope_id="sc")
    assert "reportRefs" not in _done(sink)
    assert not (logs_dir / "evidence").exists()


def test_evidence_skipped_when_logs_dir_unset(monkeypatch, tmp_path):
    monkeypatch.delenv("NOVA_LOGS_DIR", raising=False)
    monkeypatch.delenv("GHERKAI_NO_ARTIFACTS", raising=False)
    monkeypatch.setattr(rs, "_uploader_singleton", None)
    sink = _Sink()
    rs._run_step(_Nova(traj=None), "sc:1", {"index": 0, "keyword": "When", "text": '"做事"'}, 1, sink)
    assert "reportRefs" not in _done(sink)


# ---- best-effort（ADR 0042 决策二）：evidence 任一环失败 → 判定/事件照常、一行日志、无 evidence ref ----
@pytest.mark.parametrize("status_case", ["passed", "failed", "error"])
def test_evidence_failure_never_changes_verdict(logs_dir, monkeypatch, capsys, status_case):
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
    assert rs._run_step(nova, "sc:1", step, 1, sink, scope_id="sc") == status_case
    done = _done(sink)
    assert done["status"] == status_case                      # 判定不因 evidence 失败改变（不翻 engine_error）
    assert all(r["kind"] != "evidence" for r in done.get("reportRefs", []))
    err = capsys.readouterr().err
    assert len([ln for ln in err.splitlines() if "本步证据未能保存" in ln]) == 1  # 只一行
    assert "磁盘满了" in err


def test_evidence_upload_failure_is_swallowed(logs_dir, monkeypatch, capsys):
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
    assert rs._run_step(_Nova(traj=traj), "sc:1", {"index": 0, "keyword": "Then", "text": '"对吗"'},
                        1, sink, scope_id="sc") == "passed"
    assert all(r["kind"] != "evidence" for r in _done(sink).get("reportRefs", []))
    assert "本步证据未能保存" in capsys.readouterr().err


def test_error_text_prefers_sdk_message_and_is_single_line():
    """SDK 异常的 str() 是多行 repr（实际运行暴露：ActTimeoutError 把「原因」撑成十几行）——取 .message 首行、折叠空白、封顶。"""
    from gherkai_worker_novaact.run_scope import _error_text

    class ActTimeoutError(Exception):
        def __init__(self):
            self.message = "Timed out; try increasing the 'timeout' kwarg   on the 'act' call"
            super().__init__("\nActTimeoutError(\n    message = Timed out\n    metadata = ActMetadata(...)\n)\n\nPlease consider providing feedback: https://x")

    assert _error_text(ActTimeoutError()) == "ActTimeoutError: Timed out; try increasing the 'timeout' kwarg on the 'act' call"
    assert _error_text(RuntimeError("boom\nsecond line")) == "RuntimeError: boom"
    assert _error_text(RuntimeError("x" * 500)).endswith("x" * 10) and len(_error_text(RuntimeError("x" * 500))) == len("RuntimeError: ") + 300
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
    assert rs._run_step(_Nova(traj=traj), "sc:1", {"index": 0, "keyword": "Then", "text": '"对吗"'},
                        1, sink, scope_id="sc") == "passed"
    assert [t[0] for t in trace] == ["emit", "emit", "enqueue"]   # step_started, step_done, 然后才入队
    assert trace[1][1] == "step_done"
    queued = trace[2][1]
    # 入队的正是本步真写下的截图（绝对路径），与 evidence.json 里的 URI 同一批文件
    doc = json.loads(Path(_done(sink)["reportRefs"][-1]["ref"][len("file://"):]).read_text(encoding="utf-8"))
    uris = [f["screenshot"] for f in doc["acts"][0]["frames"] if f["screenshot"]]
    assert queued and [f"file://{q}" for q in queued] == uris
    assert all(Path(q).is_absolute() and Path(q).exists() for q in queued)


def test_no_enqueue_when_step_wrote_no_screenshot(logs_dir, monkeypatch):
    """确定性 step（含内建导航）不产 evidence → 一次入队都不该有（队列里不许有幻影文件）。"""
    trace: list = []
    u = rs._get_uploader()
    monkeypatch.setattr(u, "enqueue", lambda paths: trace.append(("enqueue", list(paths))))
    sink = _TracingSink(trace)
    rs._run_step(_Nova(), "sc:1", {"index": 0, "keyword": "Given", "text": '"https://example.com"'},
                 1, sink, scope_id="sc")
    assert [t[0] for t in trace] == ["emit", "emit"]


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
    assert rs._run_step(_NovaRaisesAfterFirstVote(traj, RuntimeError("第二票挂了")), "sc:1",
                        {"index": 0, "keyword": "Then", "text": '"对吗"'}, 2, sink, scope_id="sc") == "error"
    assert [t[0] for t in trace] == ["emit", "emit", "enqueue"]   # step_started, step_done, 然后才入队
    assert trace[1][1] == "step_done" and sink[-1]["status"] == "error"
    assert trace[2][1], "已写下的截图仍要入队（error 出口不因异常丢掉字节）"


def test_enqueue_failure_never_changes_verdict(logs_dir, monkeypatch, capsys):
    """入队本身抛（不该发生，但 best-effort 不留缺口，ADR 0042 决策二）→ 判定与事件照常、一行日志。"""
    u = rs._get_uploader()

    def _boom(paths):
        raise RuntimeError("队列坏了")

    monkeypatch.setattr(u, "enqueue", _boom)
    traj = _write_traj(logs_dir, "act_0_x_trajectory.json", _synthetic(1, thought_at=(0,)))
    sink = _Sink()
    assert rs._run_step(_Nova(traj=traj), "sc:1", {"index": 0, "keyword": "Then", "text": '"对吗"'},
                        1, sink, scope_id="sc") == "passed"
    done = _done(sink)
    assert done["status"] == "passed" and any(r["kind"] == "evidence" for r in done["reportRefs"])
    err = capsys.readouterr().err
    assert len([ln for ln in err.splitlines() if "未能排入上传队列" in ln]) == 1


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


def test_drain_noop_when_uploader_never_used(monkeypatch, capsys):
    """零 evidence（单例还没造）→ 直接返回；且**不在退出路径上现造上传器**（半注入会 fail-loud 抛）。"""
    monkeypatch.setattr(rs, "_uploader_singleton", None)
    monkeypatch.setenv("ARTIFACT_S3_BUCKET", "bkt")
    monkeypatch.delenv("NOVA_LOGS_DIR", raising=False)
    rs._drain_evidence_uploads(6.0, flush_follows=False)      # 不抛
    assert rs._uploader_singleton is None
    assert capsys.readouterr().err == ""


def test_drain_logs_one_line_when_not_fully_drained(monkeypatch, capsys):
    """提前退出路径（其后不 flush）：超时提示只说已放弃与不影响什么——不承诺任何后续兜底（与 Midscene 同一句）。"""
    trace: list = []
    monkeypatch.setattr(rs, "_uploader_singleton", _RecUploader(trace, drained=False))
    rs._drain_evidence_uploads(6.0, flush_follows=False)
    assert trace == [("drain", 6.0)]
    err = capsys.readouterr().err.splitlines()
    assert len(err) == 1 and "部分证据截图未能在收尾预算内传完（已放弃，不影响判定结果；仍可看引擎原生报告）" in err[0]
    assert "改由收尾统一上传" not in err[0]


def test_drain_timeout_before_flush_promises_flush_not_abandonment(monkeypatch, capsys):
    """scope 末（其后紧跟整目录 flush）：超时不等于丢，提示只说改由收尾统一上传、不吓人。"""
    trace: list = []
    monkeypatch.setattr(rs, "_uploader_singleton", _RecUploader(trace, drained=False))
    rs._drain_evidence_uploads(6.0, flush_follows=True)
    err = capsys.readouterr().err.splitlines()
    assert len(err) == 1 and "改由收尾统一上传" in err[0] and "已放弃" not in err[0]


# ---- main() 三条收尾路径的接线（fake 掉 SDK：不建会话、零费用）----
class _FakeCm:
    """结构相同的上下文管理器替身（给 with wf 用）。"""

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _FakeBrowserClient:
    """BrowserClient 的替身：start 时调 on_start（置停止信号）或抛 raises（建连失败、无会话）；stop 记 ("session_stop",)。"""

    def __init__(self, on_start=None, raises=None, trace=None):
        self._on_start, self._raises, self._trace = on_start, raises, trace
        self.session_id = None
        self.identifier = None

    def start(self, **kw):
        # 起会话只带请求名：没有 profile 配置、用默认浏览器标识，会话从干净状态起步（ADR 0028「Nova 会话由 worker 自己持有」）；
        # 请求名的规则见 test_session_events.py
        assert set(kw) == {"name"}, kw
        if self._raises is not None:
            raise self._raises
        if self._on_start:
            self._on_start()
        self.identifier, self.session_id = "aws.browser.v1", "sess-fake"
        return self.session_id

    def generate_ws_headers(self):
        return ("ws://fake", {})

    def stop(self):
        if self._trace is not None:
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


@pytest.fixture
def main_fakes(monkeypatch, logs_dir):
    """把 main() 的 SDK 面全 fake 掉（job 走 stdin、scenarios 空 → 只执行到收尾序列）。"""
    monkeypatch.setattr(rs.signal, "signal", lambda s, h: None)
    job = {"schemaVersion": 2, "scope": {"id": "x", "name": "x"}, "engine": "novaact", "scenarios": [], "assertionVotes": 1,
           "timeoutS": None, "target": {"device": "desktop", "uiKind": "web"}, "deviceRequest": None}  # job 行的必有键都要带
    monkeypatch.setattr(rs.sys, "stdin", type("S", (), {"buffer": io.BytesIO(json.dumps(job).encode("utf-8") + b"\n")})())
    monkeypatch.setattr(rs, "ensure_workflow_definition", lambda *a, **k: None)
    monkeypatch.setattr(rs, "Workflow", lambda **k: _FakeCm())      # with wf: 用同一个上下文管理器形状
    monkeypatch.setattr(rs, "get_current_workflow", lambda: None)
    monkeypatch.setattr(rs, "set_current_workflow", lambda w: None)
    monkeypatch.setattr(rs, "NovaAct", lambda **k: _FakeNovaAct())
    monkeypatch.setenv("RUN_ID", "20260629T141207Z-a3f9c1")  # 起 worker 的一方总会注入它（浏览器会话的请求名要用）
    rs._stop.clear()
    yield monkeypatch
    rs._stop.clear()


def _install_browser_client(monkeypatch, on_enter=None, raises=None, trace=None):
    """装 AgentCore 会话面的替身：BrowserClient（Start / 取 CDP 连接头 / Stop）。"""
    monkeypatch.setattr(rs, "BrowserClient", lambda region=None: _FakeBrowserClient(on_enter, raises=raises, trace=trace))


def test_scope_end_drains_before_flush(main_fakes, logs_dir):
    """正常完成：先有界排空队列（30s）、再整目录 flush（flush 只兜漏网的）。顺序反了就等于没有队列。"""
    trace: list = []
    main_fakes.setattr(rs, "_uploader_singleton", _RecUploader(trace))
    _install_browser_client(main_fakes)
    assert rs.main() == 0
    assert trace == [("drain", rs.EVIDENCE_DRAIN_SCOPE_END_S), ("flush", str(logs_dir))]


def test_stop_signal_path_drains_after_session_release(main_fakes):
    """协作停：会话上下文退出、释放完会话之后才排空，用退出段预算；不 flush（中断产物留本地）。停止信号在 NovaAct 连接建立时到达，
    两步释放（关 NovaAct 连接、Stop 会话）因此都进同一条 trace——把 drain 挪到释放之前这里立刻变红。"""
    trace: list = []
    main_fakes.setattr(rs, "_uploader_singleton", _RecUploader(trace))

    def _nova_then_stop(**k):
        rs._stop.set()  # 停止信号在 NovaAct 连接建立时到达（Start 返回时就到达的情形不建 NovaAct 连接，见 test_session_events.py）
        return _FakeNovaAct(trace=trace)

    main_fakes.setattr(rs, "NovaAct", _nova_then_stop)
    _install_browser_client(main_fakes, trace=trace)
    assert rs.main() == 0
    assert trace == [("nova_exit",), ("session_stop",), ("drain", rs.EVIDENCE_DRAIN_EXIT_S)]


def test_network_exhausted_path_drains(main_fakes):
    trace: list = []
    main_fakes.setattr(rs, "_uploader_singleton", _RecUploader(trace))
    main_fakes.setattr(rs, "_is_transient_network", lambda e, connecting=False: True)
    main_fakes.setattr(rs, "_backoff_interrupted", lambda attempt: False)
    _install_browser_client(main_fakes, raises=OSError("dns 抖了"))
    assert rs.main() == rs.EX_WORKER_NETWORK
    assert trace == [("drain", rs.EVIDENCE_DRAIN_EXIT_S)]


def test_exception_path_drains_and_still_raises(main_fakes):
    """异常退出路径（第三条）：会话已起后才抛异常 → 先释放会话（两个 __exit__）、再排空一次，异常仍原样冒泡。"""
    trace: list = []
    main_fakes.setattr(rs, "_uploader_singleton", _RecUploader(trace))
    main_fakes.setattr(rs, "_is_transient_network", lambda e, connecting=False: False)
    main_fakes.setattr(rs, "NovaAct", lambda **k: _FakeNovaAct(trace=trace))
    main_fakes.setattr(rs, "EventSink", type("E", (), {"from_env": staticmethod(lambda *, log: _RaisingSink(RuntimeError("会话炸了")))}))
    _install_browser_client(main_fakes, trace=trace)
    with pytest.raises(RuntimeError, match="会话炸了"):
        rs.main()
    assert trace == [("nova_exit",), ("session_stop",), ("drain", rs.EVIDENCE_DRAIN_EXIT_S)]


def test_error_text_redacts_before_truncation():
    """隧道地址落在 300 字边界上时先脱敏再截断（ADR 0035 决策 5）：截在 userinfo 中间会丢掉 `@`、出口处的规则就抓不到。"""
    from gherkai_worker_novaact.run_scope import _error_text
    pad = "x" * 280
    e = RuntimeError(f"{pad} https://Ab12Cd34:XyZ09PqRsTuVw@h.ngrok.example/?lang=en")
    out = _error_text(e)
    assert "Ab12Cd34" not in out and "XyZ09" not in out
    assert "https://***@" in out
