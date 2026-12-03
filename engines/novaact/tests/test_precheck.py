"""建会话前的自检（ADR 0049 决策 7；0048 决策 3、4；0024 的协议版本）：job 行的 schemaVersion 没有记下、不是整数或与本 worker 的不同，
target 缺席或不是对象，目标不在 targets 里，预算超过会话上限，都拒绝；各句只陈述事实、不带内部指代，与 Midscene worker 逐字相同
（engines/fixtures/worker-refusals.json）；与能力自述同一份 WORKER_TARGETS。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from gherkai_worker_novaact import run_scope as rs
from gherkai_worker_novaact.lib.precheck import WORKER_PROTOCOL_VERSION, precheck_job, precheck_schema, precheck_target, target_label

DEVICE_TARGETS = [{"device": "desktop", "ui_kinds": ["web"]}, {"device": "android", "ui_kinds": ["web", "app"], "max_session_s": 8000}]
REFUSALS = json.loads((Path(__file__).resolve().parents[2] / "fixtures" / "worker-refusals.json").read_text(encoding="utf-8"))


def test_desktop_job_passes_against_real_targets():
    assert precheck_target({"target": {"device": "desktop", "uiKind": "web"}, "timeoutS": 300}, rs.WORKER_TARGETS) is None
    assert precheck_target({"target": {"device": "desktop", "uiKind": "web"}, "timeoutS": None}, rs.WORKER_TARGETS) is None  # 预算为空：协议允许，core 不再产出


@pytest.mark.parametrize("case", REFUSALS["job_cases"], ids=[c["name"] for c in REFUSALS["job_cases"]])
def test_refusal_messages_match_the_cross_language_fixture(case):
    """同一个 job 交给两个 worker 得到同一句（ADR 0037 决策 7「说明的要点」表）：版本不同只在两边都有值时说，没有记下与不是整数各是
    一句；先核协议版本、再核 target；缺 target 不当作桌面；各句只陈述事实，不说该升级哪一边、不提发行版本。"""
    assert precheck_job(case["job"], REFUSALS["targets"]) == case["message"]


def test_official_event_sample_carries_the_actual_refusal():
    """core 的官方事件样本里执行前失败那一条取本 worker 的实际说明：拒绝句改了而样本没跟上时这条失败，core 的协议核对与 CLI 的
    字段变异护栏才不会读着 worker 早已不再写出的句子。"""
    samples = json.loads((Path(__file__).resolve().parents[3] / "core" / "tests" / "fixtures" / "official_worker_events.json")
                         .read_text(encoding="utf-8"))
    seq = next(s for s in samples["sequences"] if s["name"] == "novaact-precheck-unknown-scope")
    assert json.loads(seq["lines"][-1]["line"])["message"] == precheck_job({"schemaVersion": 3}, rs.WORKER_TARGETS)


def test_worker_protocol_version_is_pinned_by_fixtures_and_capabilities():
    """本 worker 的协议版本常量与跨语言 golden、拒绝说明的夹具一致，能力自述写的是同一个数。"""
    assert REFUSALS["worker_protocol_version"] == WORKER_PROTOCOL_VERSION
    fixture = json.loads((Path(__file__).resolve().parents[2] / "fixtures" / "job-lines.json").read_text(encoding="utf-8"))
    assert {j["schemaVersion"] for j in fixture["jobs"].values()} == {WORKER_PROTOCOL_VERSION}
    assert rs._capabilities()["schema_version"] == WORKER_PROTOCOL_VERSION
    assert precheck_schema({"schemaVersion": WORKER_PROTOCOL_VERSION}) is None
    assert precheck_schema({"schemaVersion": float(WORKER_PROTOCOL_VERSION)}) is not None  # 解析成浮点数的值不算整数


def test_device_job_rejected_by_nova_with_product_message():
    msg = precheck_target({"target": {"device": "ios", "uiKind": "app", "app": {"alias": "shop"}}, "timeoutS": 1500}, rs.WORKER_TARGETS)
    assert msg == "这个 worker 不支持在 iOS 应用上执行测试（它支持：桌面网页）。请改用支持该目标的引擎。"
    assert "ADR" not in msg and "precheck" not in msg


def test_unsupported_ui_kind_on_supported_device_is_rejected():
    assert "不支持在 Android 应用上" in precheck_target({"target": {"device": "android", "uiKind": "app"}}, [{"device": "android", "ui_kinds": ["web"]}])


def test_timeout_over_session_limit_is_rejected_and_within_passes():
    over = precheck_target({"target": {"device": "android", "uiKind": "web"}, "timeoutS": 9000}, DEVICE_TARGETS)
    assert over is not None and "墙钟预算 9000 秒超过了 Android 网页的会话上限 8000 秒" in over and "--default-job-timeout" in over
    assert "预算 1500.5 秒" in precheck_target({"target": {"device": "android", "uiKind": "web"}, "timeoutS": 1500.5}, [{"device": "android", "ui_kinds": ["web"], "max_session_s": 10}])
    assert precheck_target({"target": {"device": "android", "uiKind": "web"}, "timeoutS": 8000}, DEVICE_TARGETS) is None
    assert precheck_target({"target": {"device": "android", "uiKind": "web"}}, DEVICE_TARGETS) is None  # 没带预算不比较
    assert precheck_target({"target": {"device": "desktop", "uiKind": "web"}, "timeoutS": 10 ** 9}, DEVICE_TARGETS) is None  # 桌面无上限


def test_main_entry_rejects_device_job_before_any_session():
    """自检接在主入口建会话之前（ADR 0049 决策 7）：真子进程、剥掉 AWS 环境、喂一个 android/web 的 job——唯一的事件是
    scope_done{status: error, errorType: precheck_failed, message}，不发 scope_started，退出码 0。"""
    import json
    import os
    import subprocess
    import sys

    keep = ("PATH", "PYTHONPATH", "PYTHONHOME", "HOME", "TMPDIR", "LANG", "LC_ALL", "SYSTEMROOT", "VIRTUAL_ENV")
    env = {k: v for k, v in os.environ.items() if k in keep}
    env["AWS_EC2_METADATA_DISABLED"] = "true"
    job = {"schemaVersion": 2, "scope": {"id": "dev", "name": "dev"}, "engine": "novaact", "assertionVotes": 1, "timeoutS": 1500,
           "target": {"device": "android", "uiKind": "web"}, "deviceRequest": None,
           "scenarios": [{"id": "d.feature:3", "name": "s", "steps": [{"index": 0, "keyword": "Given", "text": "https://x/"}]}]}
    proc = subprocess.run([sys.executable, "-m", "gherkai_worker_novaact"], input=(json.dumps(job) + "\n").encode("utf-8"),
                          capture_output=True, timeout=120, env=env)
    assert proc.returncode == 0, proc.stderr.decode()[-800:]
    events = [json.loads(l) for l in proc.stdout.decode("utf-8").splitlines() if l.startswith("{") and '"type"' in l]
    assert [e["type"] for e in events] == ["scope_done"], (events, proc.stderr.decode()[-500:])
    assert (events[0]["status"], events[0]["errorType"]) == ("error", "precheck_failed") and "不支持在 Android 网页上" in events[0]["message"]


def test_target_label_matches_cli_wording():
    assert target_label("desktop", "web") == "桌面网页" and target_label("android", "app") == "Android 应用" and target_label("ios", "web") == "iOS 网页"


@pytest.mark.parametrize("scope_id, expect", [("old", "old"), ([1], "unknown"), (True, "unknown")], ids=["text", "list", "bool"])
def test_main_entry_rejects_job_without_schema_version_before_reading_anything_else(scope_id, expect):
    """版本核对先于读 job 行的任何别的键：缺 schemaVersion 的桌面 job（scenarios 也缺）只得到一条 precheck_failed，不是 KeyError 退出；
    scopeId 尽力取，不是非空文本时记 unknown（与 Midscene 侧同一兜底）。"""
    import json
    import os
    import subprocess
    import sys

    keep = ("PATH", "PYTHONPATH", "PYTHONHOME", "HOME", "TMPDIR", "LANG", "LC_ALL", "SYSTEMROOT", "VIRTUAL_ENV")
    env = {k: v for k, v in os.environ.items() if k in keep}
    env["AWS_EC2_METADATA_DISABLED"] = "true"
    job = {"scope": {"id": scope_id, "name": "old"}, "engine": "novaact", "assertionVotes": 1}
    proc = subprocess.run([sys.executable, "-m", "gherkai_worker_novaact"], input=(json.dumps(job) + "\n").encode("utf-8"),
                          capture_output=True, timeout=120, env=env)
    assert proc.returncode == 0, proc.stderr.decode()[-800:]
    events = [json.loads(l) for l in proc.stdout.decode("utf-8").splitlines() if l.startswith("{") and '"type"' in l]
    assert [e["type"] for e in events] == ["scope_done"], (events, proc.stderr.decode()[-500:])
    assert events[0]["scopeId"] == expect and events[0]["errorType"] == "precheck_failed"
    assert events[0]["message"] == f"交给这个 worker 的 job 没有记下 worker 协议版本，这个 worker 是 {WORKER_PROTOCOL_VERSION}，没有执行这个 job。"
