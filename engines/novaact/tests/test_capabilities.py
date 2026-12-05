"""`--capabilities` 自述入口单测（ADR 0036「5.」/ ADR 0024「引擎自报下限」，Nova 侧）。

全部走**真子进程**：这条入口的契约恰好都在进程边界上——argv 分派（含「`--list-deterministic` 不再被
识别」这条不留别名的红线）、`NOVA_ACT_TIMEOUT_S` / `NOVA_GRACE_MARGIN_S` / `NOVA_MODEL_ID` 三个 env 配置项
在 import 期读、stdout 只此一个 JSON 对象、不读 stdin、不建会话。in-process 调 `_capabilities()` 证不到
这些（env 已在 import 期定型、argv/stdin/AWS 更碰不到）；尤其 env 配置项的缺省值——本进程继承的 env 里若
设过同名变量，in-process 断言就是假绿。

运行（从 repo 根）：uv run pytest -q engines/novaact/tests/test_capabilities.py
"""
import json
import os
import subprocess
import sys
from pathlib import Path

from gherkai_worker_novaact.lib.constants import NOVA_GRACE_MARGIN_S

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "cli" / "tests"))
from _exits import WorkerExit, novaact_worker_exit, worker_env  # noqa: E402

_CMD = [sys.executable, "-m", "gherkai_worker_novaact", "--capabilities"]


def _clean_env(**extra: str) -> dict:
    """子进程 env：保留运行必需项，剥掉 GHERKAI_* / AWS_* / NOVA_*（含本机 region 与凭证落点）。

    剥 AWS 是断言的一部分——「不建会话、零费用」在这个 env 下若被违背（起 Workflow / AgentCore 会话）
    必然失败或挂起，退出码 0 才成立。
    """
    keep = ("PATH", "PYTHONPATH", "PYTHONHOME", "HOME", "TMPDIR", "LANG", "LC_ALL", "SYSTEMROOT", "VIRTUAL_ENV")
    env = {k: v for k, v in os.environ.items() if k in keep}
    env["AWS_EC2_METADATA_DISABLED"] = "true"  # 别让 boto 去问实例元数据（无凭证时那是几秒挂等）
    env.update(extra)
    return env


def test_capabilities_shape_and_min_grace_from_injected_act_timeout():
    """注入 `NOVA_ACT_TIMEOUT_S=7` 以 `--capabilities` 启动：退出码 0、标准错误为空、标准输出恰是一行自述对象，整份与下面写出的对象相等。

    - 键集恰为这七个：ADR 0036「5.」的自述对象是消费侧按键取的契约面，多一个未声明的键或少一个键都要连 `schema_version` 一起议。
    - `schema_version` 是本 worker 的 worker 协议版本 2，写成整数字面量（ADR 0024：match 查询条目改为对象而递增；本对象上增键本身
      不升版，0049 决策 1）。
    - `min_grace_s` 是注入的 act 上界 7 加 worker 侧的 margin 30（组合根查它当 grace 下限；margin 须大于 0，ADR 0024：act 有界返回之后
      还要释放会话、排空截图）。
    - `targets` 显式写出、只有桌面网页、不带 `max_session_s`（ADR 0049 决策 1、2、9：浏览器会话不施加会话级上限）；键是协议面的
      snake_case，与 Midscene 侧逐字相同（CLI 的契约校验对两侧同一道）。
    - `deterministic_steps` 是注册表清单（ADR 0036「2.」），脚手架只有内建导航一条（ADR 0020 第 2、3 条）；条目的目标由句柄推出，只有
      playwright 句柄即桌面网页，worker 原样报出、不与顶层求交（ADR 0050 决策 1；0049 决策 3）。
    - `model_id` 是锁定的 GA 版本（ADR 0004「模型版本选择策略」），`session_warmup` 为 true（ADR 0051 决策 13）。
    """
    expected = {
        "schema_version": 2, "engine": "novaact", "min_grace_s": 37,
        "targets": [{"device": "desktop", "ui_kinds": ["web"]}],
        "deterministic_steps": [{
            "pattern": (r'^[ \t\r\n\f\v\u00a0\u3000]*'
                        r'(?![^" \t\r\n\f\v\u00a0\u3000]*[.,;:!?)\]}。，、；：！？）】」』〉》］｝〕．…”’〗][ \t\r\n\f\v\u00a0\u3000]*$)'
                        r'(?P<q1>"?)(?P<url>[A-Za-z][A-Za-z0-9+.\-]*://[^" \t\r\n\f\v\u00a0\u3000]+)(?P<q2>")?'
                        r'[ \t\r\n\f\v\u00a0\u3000]*$'),
            "description": "内建导航：整句只是一个地址时直接打开它（网页目标只接受 http(s) 地址）",
            "example": 'Given "https://www.wikipedia.org/"',
            "keywords": ["Given", "When"],
            "targets": [{"device": "desktop", "ui_kinds": ["web"]}],
        }],
        "model_id": "nova-act-v1.0", "session_warmup": True,
    }
    assert novaact_worker_exit("--capabilities", env=worker_env(NOVA_ACT_TIMEOUT_S="7")) == WorkerExit(
        0, json.dumps(expected, ensure_ascii=False) + "\n", "")


def test_model_id_defaults_to_pinned_ga_version():
    """不设 `NOVA_MODEL_ID` 时自报**锁定的 GA 版本 id，不是 `nova-act-latest` 别名**。

    这是 ADR 0004「模型版本选择策略」的红线：别名意味着 AWS 发新 GA 时静默换模型，而 pass / fail 靠 AI
    投票、换模型就换判定。字面量写在这里是**故意的闸门**——真要升 GA 就得连这条一起改，即「改常量 +
    发版点明模型换代」那条流程；不是脆弱断言。
    """
    proc = subprocess.run(_CMD, capture_output=True, timeout=60, env=_clean_env())
    assert proc.returncode == 0, proc.stderr.decode()[-500:]
    model_id = json.loads(proc.stdout.decode("utf-8"))["model_id"]
    assert model_id == "nova-act-v1.0", model_id


def test_model_id_follows_env_override():
    """`NOVA_MODEL_ID` 真穿到自述（opt-in 配置项，ADR 0004「模型版本选择策略」）：`doctor` 据此显示当前模型，
    写入了 env 的机器一眼可见。

    取值用 `nova-act-preview` 别名——试新模型只有别名一条路（服务端拒绝直接引用带日期的 preview id）。
    worker 侧**不校验取值**（合法性由服务端判），故这条只证「env 到自述」这一段：本入口不建会话、不碰
    服务端，_clean_env 还剥掉了 AWS_*。
    """
    proc = subprocess.run(_CMD, capture_output=True, timeout=60,
                          env=_clean_env(NOVA_MODEL_ID="nova-act-preview"))
    assert proc.returncode == 0, proc.stderr.decode()[-500:]
    assert json.loads(proc.stdout.decode("utf-8"))["model_id"] == "nova-act-preview"


def test_min_grace_tracks_both_env_knobs():
    """两个配置项都真参与（不是硬编码的 150）：act timeout 与 margin 各覆盖一次，结果按和变。"""
    proc = subprocess.run(_CMD, capture_output=True, timeout=60,
                          env=_clean_env(NOVA_ACT_TIMEOUT_S="7", NOVA_GRACE_MARGIN_S="11"))
    assert proc.returncode == 0, proc.stderr.decode()[-500:]
    assert json.loads(proc.stdout.decode("utf-8"))["min_grace_s"] == 18


def test_default_min_grace_covers_act_timeout_default():
    """不注入任何 env（旧宿主 / 手动直接运行）：下限仍 ≥ 缺省 act 上界 120 + margin，不退化成小值。"""
    proc = subprocess.run(_CMD, capture_output=True, timeout=60, env=_clean_env())
    assert proc.returncode == 0, proc.stderr.decode()[-500:]
    assert json.loads(proc.stdout.decode("utf-8"))["min_grace_s"] == 120 + NOVA_GRACE_MARGIN_S


def test_does_not_read_stdin():
    """不读 stdin：stdin 是一根**写端一直开着**的管子——真去读就永远阻塞、这里就 timeout 失败。

    （`subprocess.run(input=…)` 证不到：communicate 会立刻关写端，读到 EOF 也「不阻塞」。）
    """
    read_fd, write_fd = os.pipe()
    proc = subprocess.Popen(_CMD, stdin=read_fd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            env=_clean_env(NOVA_ACT_TIMEOUT_S="7"))
    os.close(read_fd)
    try:
        out, err = proc.communicate(timeout=30)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        raise AssertionError("--capabilities 阻塞在 stdin 上（契约是不读 stdin）")
    finally:
        os.close(write_fd)
    assert proc.returncode == 0, err.decode()[-500:]
    assert json.loads(out.decode("utf-8"))["min_grace_s"] == 7 + NOVA_GRACE_MARGIN_S


def test_broken_steps_dir_makes_capabilities_exit_nonzero(tmp_path):
    """steps 加载失败在这个入口也 fail-loud（ADR 0037 决策 4「两个非 job 入口同样加载 steps」）：
    非 0 退出、stderr 指名文件、stdout 不吐半份能力声明（组合根宁可 fail-loud 也不要静默的下限）。"""
    from gherkai_worker_novaact.user_steps import EX_STEPS_LOAD

    (tmp_path / "broken.py").write_text("def h(:\n", encoding="utf-8")
    proc = subprocess.run(_CMD, capture_output=True, timeout=60,
                          env=_clean_env(GHERKAI_STEPS_DIR=str(tmp_path)))
    assert proc.returncode == EX_STEPS_LOAD, (proc.returncode, proc.stderr.decode()[-500:])
    assert "broken.py" in proc.stderr.decode("utf-8")
    assert proc.stdout.decode("utf-8").strip() == ""


def test_list_deterministic_flag_no_longer_recognized():
    """`--list-deterministic` 已删、**不留别名**（ADR 0036 被拒方案末条「每个自述项一个独立 flag」）。

    只有真 argv 证得到：这个 flag 认不出，worker 落进 job 模式去读 stdin；stdin 接 /dev/null，空的 job 行不是 JSON 对象，建会话前的
    自检拒绝。退出码 0，标准输出恰是那一条 scope_done，没有自述的载荷（还认这个 flag 的 worker 会写出清单或自述对象），标准错误恰是
    一行诊断。
    """
    told = "交给这个 worker 的 job 不是 JSON 对象，读不出它的 worker 协议版本，这个 worker 是 2，没有执行这个 job。"
    assert novaact_worker_exit("--list-deterministic") == WorkerExit(
        0, f'{{"type": "scope_done", "scopeId": "unknown", "status": "error", "errorType": "precheck_failed", "message": "{told}"}}\n',
        f"worker: precheck failed — {told}\n")
