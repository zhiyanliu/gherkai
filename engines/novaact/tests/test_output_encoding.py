"""Nova Act 的 worker 写出的文本不随本机的编码（ADR 0037 决策 7「标准 JSON」条的写的一方；`lib/output_encoding.py`）。

真实子进程从使用者所用的两种入口进入：`python -m gherkai_worker_novaact`（命令行工具定位链的第二级），以及同一解释器旁边的 console script
`gherkai-worker-novaact`（定位链经 PATH 与 uvx 找到的就是它；它直接调用 `__main__.main`，不经过 `__main__` 模块里
`if __name__ == "__main__"` 那一段）。每种入口上的模式：`--capabilities`、`--match-steps`、job 模式里一条在建会话之前被拒绝的 job（事件写到
标准输出，或写到作 `EVENTS_FD` 的管道），以及 job 模式里一条建了会话、执行完的 job（会话与 SDK 换成替身，事件写到管道）。点名的输入：
- latin1：环境变量 `PYTHONIOENCODING=latin-1`，把三个标准流的编码定成不是 UTF-8（各平台都能这样设，不依赖机器上装了哪些区域设置）；
- c_locale：`LC_ALL=C`，另以 `PYTHONCOERCECLOCALE=0` 与 `PYTHONUTF8=0` 关掉解释器对 C 区域的两种处理，区域设置的编码因此是 ASCII（Linux
  与 macOS 都是这样）。`os.fdopen` 不给编码时取的是它，`PYTHONIOENCODING` 管不到，所以事件描述符的编码只有这个输入改得到；
- surrogate_step：steps 目录里一条确定性 step 的模式带代理项，一处是一个不成对的高代理项，一处是相邻的两个低代理项（解释器处理编码错误时
  一次收到的是这一整段）；description 与 example 是普通的中文；
- both：latin1 与 surrogate_step 同时。
另有 default 一格（都没有）：它与 latin1、c_locale 比的是同一份期望，即本机的输出编码本来就是 UTF-8、内容里没有代理项时，写出的字节与
把编码设成别的编码时相同。

每格比对退出码、整个标准输出与整个标准错误，事件写到管道的另比对管道里的全部字节：不用事件管道、标准流也都开着的几格经共用的
`process_exit` 取出口，两条流按 UTF-8 严格解码之后与期望的文字相比；用事件管道或关着一个标准流的几格由本文件的 `_worker` 起子进程（共用的
入口不把管道的描述符交给子进程，也不在启动之前关掉一个标准流），按字节与期望的文字按 UTF-8 编码之后的字节相比。期望里的 JSON 片段由手写
的字面量经 `json.dumps` 写出（与 worker 同一种序列化），带代理项的按 JSON 文本手写：`\\ud800` 是六个字符的转义。

建会话之前的拒绝事件不回显带代理项的 scope.id：自检要求它能按 UTF-8 编码，不能时记 unknown；回显 job 行内容的是目标不受支持那一句
（`target.device` 带代理项）。发出事件之前说明要经截断那一步，那里代理项按 U+FFFD 编码、不截断时同样如此（ADR 0024「字段语义」节「单条
事件的大小」条），所以这条事件里的说明是 U+FFFD，标准错误里的诊断是转义。代理项写进事件流的是建了会话的那一格：替身的 Start 交回带代理项
的会话 id，它不经截断，进 session_opened、scope_started、session_closed 与 scope_done。

标准输出或标准错误在启动时关着的几格：用不到那个流的入口照常执行，与不设编码时相同。

云端的事件通道（`EVENTS_DDB_TABLE`）写下的 body 与事件描述符上的那一行逐字相同：进程内从 `EventSink.from_env` 进入的一格（moto）与
真实子进程的一格（子进程里的 sitecustomize 启用 moto，退出时把表里的条目写进一个文件），都读回表里的整份条目。取自 SDK 的 time_worked_s
是无穷或非数时不写进 cost、有限值照常写进：真实子进程加替身，比对事件流的整份字节，再把每一行交给 core 的事件读法。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from gherkai_worker_novaact.lib.event_sink import EventSink

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "cli" / "tests"))
from _exits import WorkerExit, json_doc, process_exit, typed, worker_env  # noqa: E402

# 两种入口：同一个解释器执行包里的 __main__ 模块；它旁边的 console script（装包时写进解释器所在的 bin 目录，导入的是 PYTHONPATH 上的包）
_LAUNCHERS = {"module": [sys.executable, "-m", "gherkai_worker_novaact"],
              "console_script": [str(Path(sys.executable).parent / "gherkai-worker-novaact")]}

# steps 目录里的那个文件：模式里的代理项在源码里写成转义，文件本身是 UTF-8 文本
_SURROGATE_STEP_FILE = ('from gherkai_worker_novaact.deterministic import deterministic\n\n\n'
                        '@deterministic("^打开\\ud800首页\\udc80\\udc81$", description="打开首页", example="Given 打开首页")\n'
                        'def open_home(ctx):\n'
                        '    pass\n')

_C_LOCALE = {"LC_ALL": "C", "PYTHONCOERCECLOCALE": "0", "PYTHONUTF8": "0"}
# 名字 →（设 PYTHONIOENCODING=latin-1，区域设置的编码是 ASCII，steps 目录里有带代理项的模式）
_INPUTS = {"default": (False, False, False), "latin1": (True, False, False), "c_locale": (False, True, False),
           "surrogate_step": (False, False, True), "both": (True, False, True)}

# 内建导航那一条（与 test_capabilities 写的是同一个值）
_BUILTIN_PATTERN = (r'^[ \t\r\n\f\v\u00a0\u3000]*'
                    r'(?![^" \t\r\n\f\v\u00a0\u3000]*[.,;:!?)\]}。，、；：！？）】」』〉》］｝〕．…”’〗][ \t\r\n\f\v\u00a0\u3000]*$)'
                    r'(?P<q1>"?)(?P<url>[A-Za-z][A-Za-z0-9+.\-]*://[^" \t\r\n\f\v\u00a0\u3000]+)(?P<q2>")?'
                    r'[ \t\r\n\f\v\u00a0\u3000]*$')
_BUILTIN_DESCRIPTION = "内建导航：整句只是一个地址时直接打开它（网页目标只接受 http(s) 地址）"
_DESKTOP_WEB = [{"device": "desktop", "ui_kinds": ["web"]}]
_BUILTIN_ENTRY = json.dumps({"pattern": _BUILTIN_PATTERN, "description": _BUILTIN_DESCRIPTION, "example": 'Given "https://www.wikipedia.org/"',
                             "keywords": ["Given", "When"], "targets": _DESKTOP_WEB}, ensure_ascii=False)
_SURROGATE_ENTRY = ('{"pattern": "^打开\\ud800首页\\udc80\\udc81$", "description": "打开首页", "example": "Given 打开首页", '
                    '"keywords": ["Given", "When", "Then"], "targets": [{"device": "desktop", "ui_kinds": ["web"]}]}')
_BUILTIN_HIT = json.dumps({"pattern": _BUILTIN_PATTERN, "description": _BUILTIN_DESCRIPTION}, ensure_ascii=False)
_SURROGATE_HIT = '{"pattern": "^打开\\ud800首页\\udc80\\udc81$", "description": "打开首页"}'

# 匹配查询：第一条正是那条模式能命中的文本（JSON 里写成转义），第二条命中内建导航，第三条没有命中
_MATCH_QUERY = '[{"keyword": "Given", "text": "打开\\ud800首页\\udc80\\udc81"}, {"keyword": "When", "text": "https://example.com/"}, ' \
               '{"keyword": "Then", "text": "看到首页"}]'.encode("utf-8")

# golden 里桌面那份 job，schemaVersion 改成 3：在建会话之前因协议版本不同被拒绝
_JOB_OTHER_VERSION = ('{"schemaVersion": 3, "scope": {"id": "web", "name": "web"}, "engine": "novaact", "scenarios": [{"id": "f.feature:3", '
                      '"name": "s", "steps": [{"index": 0, "keyword": "Given", "text": "https://x/"}, {"index": 1, "keyword": "Then", '
                      '"text": "看到标题"}]}], "assertionVotes": 1, "timeoutS": null, "target": {"device": "desktop", "uiKind": "web"}, '
                      '"deviceRequest": null}\n').encode("utf-8")
_OTHER_VERSION = "交给这个 worker 的 job 是 worker 协议版本 3，这个 worker 是 2，没有执行这个 job。"
_OTHER_VERSION_EVENT = ('{"type": "scope_done", "scopeId": "web", "status": "error", "errorType": "precheck_failed", '
                        f'"message": "{_OTHER_VERSION}"}}\n')

# 同一份 job，schemaVersion 为 2、target.device 带代理项：在建会话之前因目标不受支持被拒绝，说明回显这个 device
_JOB_SURROGATE_DEVICE = _JOB_OTHER_VERSION.replace(b'"schemaVersion": 3', b'"schemaVersion": 2').replace(
    b'"device": "desktop"', b'"device": "\\ud800-\\udc80\\udc81"')

# 建了会话的 job：scope 的标识是中文，只有一步 Then（替身的 AI 断言投「是」）
_JOB_RUN = ('{"schemaVersion": 2, "scope": {"id": "网页", "name": "网页"}, "engine": "novaact", "scenarios": [{"id": "f.feature:3", '
            '"name": "s", "steps": [{"index": 0, "keyword": "Then", "text": "看到标题"}]}], "assertionVotes": 1, "timeoutS": null, '
            '"target": {"device": "desktop", "uiKind": "web"}, "deviceRequest": null}\n').encode("utf-8")
_RUN_ID = "20260629T141207Z-a3f9c1"

# worker 子进程的模块搜索路径最前面放的 sitecustomize：解释器启动时导入 run_scope，把会话与 SDK 的四个入口换成替身（工作流定义、Workflow、
# AgentCore 的 BrowserClient、NovaAct）。Start 交回的会话 id 带代理项（源码里写成转义），Stop 成功，AI 断言投「是」。要换的名字不在模块上时
# 启动即抛错，子进程以非零退出码结束。
_STAND_INS = r'''
from gherkai_worker_novaact import run_scope as rs

for _name in ("ensure_workflow_definition", "Workflow", "BrowserClient", "NovaAct"):
    if not hasattr(rs, _name):
        raise RuntimeError("run_scope has no " + _name)


class _Workflow:
    def __init__(self, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


class _BrowserClient:
    def __init__(self, region=None):
        self.session_id = self.identifier = None

    def start(self, **kwargs):
        self.identifier, self.session_id = "aws.browser.v1", "sess-\ud800-\udc80\udc81"
        return self.session_id

    def generate_ws_headers(self):
        return ("ws://stand-in", {})

    def stop(self):
        self.session_id = self.identifier = None
        return True


class _Answer:
    matches_schema = True
    parsed_response = True
    metadata = None


class _NovaAct:
    def __init__(self, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def get_session_id(self):
        return "nova-sess"

    def act_get(self, instruction, schema, **kwargs):
        return _Answer()


rs.ensure_workflow_definition = lambda *args, **kwargs: None
rs.Workflow = _Workflow
rs.BrowserClient = _BrowserClient
rs.NovaAct = _NovaAct
'''


def _worker(launcher: str, *args: str, stdin: bytes | None, env: dict, pass_fds: tuple[int, ...] = (),
            closed: int | None = None) -> tuple[int, bytes | None, bytes | None]:
    """以真实子进程执行 worker，取回 (退出码, 整个标准输出的字节, 整个标准错误的字节)；stdin 为 None 时接 /dev/null。pass_fds 交给子进程
    （事件管道的写端）；closed 为 1 或 2 时，子进程启动 worker 之前先关掉这个描述符，那个流不捕获，返回的那一项是 None。共用的
    `process_exit` 做不到这两样，所以用事件管道或关着一个标准流的几格经这里。"""
    capture = {name: subprocess.PIPE for fd, name in ((1, "stdout"), (2, "stderr")) if fd != closed}
    proc = subprocess.run([*_LAUNCHERS[launcher], *args], input=stdin, stdin=subprocess.DEVNULL if stdin is None else None, env=env,
                          pass_fds=pass_fds, preexec_fn=(lambda: os.close(closed)) if closed else None, timeout=120, **capture)
    return proc.returncode, proc.stdout, proc.stderr


class _EventsPipe:
    """作 EVENTS_FD 的管道：`fd` 是交给子进程的写端；`read_all()` 关掉测试进程里的写端，读回子进程写进去的全部字节。"""

    def __init__(self) -> None:
        self._read, self.fd = os.pipe()

    def read_all(self) -> bytes:
        os.close(self.fd)
        self.fd = -1
        with os.fdopen(self._read, "rb") as pipe:
            self._read = -1
            return pipe.read()

    def close(self) -> None:
        for fd in (self._read, self.fd):
            if fd >= 0:
                os.close(fd)


@pytest.fixture
def events_pipe():
    pipe = _EventsPipe()
    yield pipe
    pipe.close()


def _env(name: str, tmp_path: Path, **extra: str) -> tuple[dict, str]:
    """点名的输入摆成子进程的环境；返回 (环境, 加载 steps 目录时标准错误里的那一行，没有 steps 目录时为空串)。"""
    latin1, c_locale, surrogate_step = _INPUTS[name]
    steps = None
    if surrogate_step:
        steps = tmp_path / "steps"
        steps.mkdir()
        (steps / "surrogate.py").write_text(_SURROGATE_STEP_FILE, encoding="utf-8")
    env = worker_env(PYTHONIOENCODING="latin-1" if latin1 else None, GHERKAI_STEPS_DIR=str(steps) if steps else None,
                     **(_C_LOCALE if c_locale else {}), **extra)
    return env, f"worker: 已加载使用方 steps 1 个文件（{steps}）\n" if steps else ""


def _caps_line(*entries: str) -> str:
    return ('{"schema_version": 2, "engine": "novaact", "min_grace_s": 150, "targets": [{"device": "desktop", "ui_kinds": ["web"]}], '
            '"deterministic_steps": [' + ", ".join(entries) + '], "model_id": "nova-act-v1.0", "session_warmup": true}\n')


_EACH_ENTRY_AND_INPUT = [pytest.param(launcher, name, id=f"{launcher}-{name}") for launcher in _LAUNCHERS for name in _INPUTS]


@pytest.mark.parametrize(("launcher", "name"), _EACH_ENTRY_AND_INPUT)
def test_capabilities_are_one_utf8_line_whatever_the_output_encoding(launcher, name, tmp_path):
    """`--capabilities`：以 0 退出，标准输出恰是一行自述。没有 steps 目录时只有内建导航一条，标准错误为空；有 steps 目录时多出那条带
    代理项的模式，每个代理项写成一个转义，标准错误恰是加载 steps 目录的那一行。没有 steps 目录的三种输入的期望是同一份字节。"""
    env, loaded = _env(name, tmp_path)
    entries = (_BUILTIN_ENTRY, _SURROGATE_ENTRY) if loaded else (_BUILTIN_ENTRY,)
    assert process_exit([*_LAUNCHERS[launcher], "--capabilities"], env=env) == WorkerExit(0, _caps_line(*entries), loaded)


@pytest.mark.parametrize(("launcher", "name"), _EACH_ENTRY_AND_INPUT)
def test_match_answer_is_one_utf8_line_whatever_the_output_encoding(launcher, name, tmp_path):
    """`--match-steps`：以 0 退出，标准输出恰是一行回答。有 steps 目录时第一条命中带代理项的模式、写成转义，没有时第一条没有命中；第二条
    命中内建导航（说明是中文），第三条没有命中。标准错误与 `--capabilities` 相同。没有 steps 目录的三种输入的期望是同一份字节。"""
    env, loaded = _env(name, tmp_path)
    first = _SURROGATE_HIT if loaded else "null"
    answer = f"[{first}, {_BUILTIN_HIT}, null]\n"
    assert process_exit([*_LAUNCHERS[launcher], "--match-steps"], stdin=_MATCH_QUERY, env=env) == WorkerExit(0, answer, loaded)


@pytest.mark.parametrize(("launcher", "name"), _EACH_ENTRY_AND_INPUT)
def test_job_refused_before_the_session_is_written_in_utf8_whatever_the_output_encoding(launcher, name, tmp_path):
    """job 模式（不设 EVENTS_FD，事件写到标准输出）：协议版本不同的 job 在建会话之前被拒绝，以 0 退出；标准输出恰是一条中文说明的
    scope_done，标准错误是加载 steps 目录的那一行（有 steps 目录时）接拒绝的诊断。没有 steps 目录的三种输入的期望是同一份字节。"""
    env, loaded = _env(name, tmp_path)
    assert process_exit(_LAUNCHERS[launcher], stdin=_JOB_OTHER_VERSION, env=env) == WorkerExit(
        0, _OTHER_VERSION_EVENT, f"{loaded}worker: precheck failed — {_OTHER_VERSION}\n")


@pytest.mark.parametrize(("launcher", "name"), _EACH_ENTRY_AND_INPUT)
def test_refusal_event_written_to_the_events_descriptor_is_utf8(launcher, name, tmp_path, events_pipe):
    """job 模式、EVENTS_FD 是一个管道：target.device 带代理项的 job 在建会话之前被拒绝，以 0 退出、标准输出为空；管道里恰是一条
    scope_done，说明按 UTF-8 写出，每个代理项所在的位置是一个 U+FFFD；标准错误按 UTF-8 写出，诊断里的每个代理项写成一个转义。"""
    env, loaded = _env(name, tmp_path, EVENTS_FD=str(events_pipe.fd))
    got = _worker(launcher, stdin=_JOB_SURROGATE_DEVICE, env=env, pass_fds=(events_pipe.fd,))
    in_event = "这个 worker 不支持在\ufffd-\ufffd\ufffd 网页上执行测试（它支持：桌面网页）。请改用支持该目标的引擎。"
    in_diagnostic = "这个 worker 不支持在\\ud800-\\udc80\\udc81 网页上执行测试（它支持：桌面网页）。请改用支持该目标的引擎。"
    event = ('{"type": "scope_done", "scopeId": "web", "status": "error", "errorType": "precheck_failed", '
             f'"message": "{in_event}"}}\n')
    diagnostic = f"{loaded}worker: precheck failed — {in_diagnostic}\n"
    assert (got, events_pipe.read_all()) == ((0, b"", diagnostic.encode("utf-8")), event.encode("utf-8"))


@pytest.mark.parametrize(("launcher", "name"), _EACH_ENTRY_AND_INPUT)
def test_events_of_a_session_write_the_surrogates_in_its_id_as_json_escapes(launcher, name, tmp_path, events_pipe):
    """job 模式、EVENTS_FD 是一个管道：会话建起（替身），唯一的一步 Then 判为通过，以 0 退出、标准输出为空。管道里是这个 job 的全部事件，
    scope 的中文标识按 UTF-8 写出，会话 id 里的每个代理项写成一个转义；标准错误是加载 steps 目录的那一行（有 steps 目录时）接两行会话
    日志，会话 id 同样写成转义。"""
    hook = tmp_path / "hook"
    hook.mkdir()
    (hook / "sitecustomize.py").write_text(_STAND_INS, encoding="utf-8")
    env, loaded = _env(name, tmp_path, EVENTS_FD=str(events_pipe.fd), HOME=str(tmp_path), TMPDIR=str(tmp_path), RUN_ID=_RUN_ID,
                       PYTHONPATH=os.pathsep.join(p for p in (str(hook), os.environ.get("PYTHONPATH")) if p),
                       AWS_REGION="us-east-1", AWS_ENDPOINT_URL="http://127.0.0.1:9", GHERKAI_NO_ARTIFACTS="1")
    got = _worker(launcher, stdin=_JOB_RUN, env=env, pass_fds=(events_pipe.fd,))
    sid = "sess-\\ud800-\\udc80\\udc81"
    events = "".join(f"{line}\n" for line in [
        f'{{"type": "session_opened", "scopeId": "网页", "sessionId": "{sid}", "name": "{sid}", "origin": "created"}}',
        f'{{"type": "scope_started", "scopeId": "网页", "sessionId": "{sid}"}}',
        '{"type": "scenario_started", "scenarioId": "f.feature:3"}',
        '{"type": "step_started", "scenarioId": "f.feature:3", "stepIndex": 0}',
        '{"type": "step_done", "scenarioId": "f.feature:3", "stepIndex": 0, "status": "passed", "votes": {"yes": 1, "total": 1}}',
        '{"type": "scenario_done", "scenarioId": "f.feature:3", "status": "passed"}',
        f'{{"type": "session_closed", "scopeId": "网页", "sessionId": "{sid}", "name": "{sid}", "release": "confirmed"}}',
        f'{{"type": "scope_done", "scopeId": "网页", "sessionId": "{sid}"}}',
    ])
    stderr = (f"{loaded}worker: AgentCore browser session started: {sid}\n"
              f"worker: AgentCore session {sid} uses Nova Act session nova-sess (trajectory directory name)\n")
    assert (got, events_pipe.read_all()) == ((0, b"", stderr.encode("utf-8")), events.encode("utf-8"))


# 关着的流 →（描述符，worker 的参数，stdin，期望的 (退出码, 标准输出, 标准错误) 与管道里的字节）；EVENTS_FD 都接管道，用不到它的两种模式
# 不往里写
_CLOSED = {
    "stdout-closed-job-to-events-descriptor": (
        1, (), _JOB_OTHER_VERSION,
        ((0, None, f"worker: precheck failed — {_OTHER_VERSION}\n".encode("utf-8")), _OTHER_VERSION_EVENT.encode("utf-8"))),
    "stderr-closed-capabilities": (2, ("--capabilities",), None, ((0, _caps_line(_BUILTIN_ENTRY).encode("utf-8"), None), b"")),
    "stderr-closed-match-steps": (
        2, ("--match-steps",), _MATCH_QUERY, ((0, f"[null, {_BUILTIN_HIT}, null]\n".encode("utf-8"), None), b"")),
}


@pytest.mark.parametrize(("launcher", "case"), [pytest.param(launcher, case, id=f"{launcher}-{case}")
                                                for launcher in _LAUNCHERS for case in _CLOSED])
def test_an_entry_that_does_not_use_a_closed_stream_runs_as_usual(launcher, case, events_pipe):
    """启动时标准输出或标准错误的描述符关着（如 `>&-`）：用不到它的入口照常执行，以 0 退出。事件写到管道的 job 照常写出拒绝事件、标准错误
    是拒绝的诊断；不加载 steps 目录的 `--capabilities` 与 `--match-steps` 不写标准错误，标准输出照常是那一行。"""
    fd, args, stdin, expected = _CLOSED[case]
    got = _worker(launcher, *args, stdin=stdin, env=worker_env(EVENTS_FD=str(events_pipe.fd)), pass_fds=(events_pipe.fd,), closed=fd)
    assert (got, events_pipe.read_all()) == expected


def test_events_descriptor_writes_lone_surrogates_as_json_escapes(tmp_path, monkeypatch):
    """事件描述符上的写法（`EventSink.from_env` 打开的流）：事件里不截断的字段（scope_started 的 sessionId）带代理项时，每个代理项写成
    一个转义（相邻的两个低代理项写成两个），整行仍是标准 JSON；其余中文照原样按 UTF-8 写出。"""
    f = tmp_path / "events.jsonl"
    monkeypatch.setenv("EVENTS_FD", str(os.open(str(f), os.O_WRONLY | os.O_CREAT | os.O_TRUNC)))
    monkeypatch.delenv("EVENTS_DDB_TABLE", raising=False)

    def unused_log(msg: str) -> None:
        raise AssertionError(f"意外的日志：{msg}")

    EventSink.from_env(log=unused_log).emit({"type": "scope_started", "scopeId": "网页", "sessionId": "s-\ud800-\udc80\udc81"})
    assert f.read_bytes() == '{"type": "scope_started", "scopeId": "网页", "sessionId": "s-\\ud800-\\udc80\\udc81"}\n'.encode("utf-8")


# ---- 云端的事件通道（EVENTS_DDB_TABLE）写下的 body 与本机事件描述符上的那一行逐字相同（ADR 0037 决策 7「标准 JSON」条的写的一方）----

_EVENTS_TABLE = "gherkai-events"
_FIXED_NOW = 1_800_000_000  # 事件条目的 expires_at 取 worker 读到的时刻加 7 天：用例把 event_sink 读的钟停在这一刻
_EXPIRES_AT = str(_FIXED_NOW + 7 * 24 * 60 * 60)


def _create_events_table(region: str) -> None:
    """建云端事件表，键与部署建的 events 表相同：分区键 pk 是字符串、排序键 seq 是数。"""
    import boto3

    boto3.client("dynamodb", region_name=region).create_table(
        TableName=_EVENTS_TABLE, BillingMode="PAY_PER_REQUEST",
        KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "seq", "KeyType": "RANGE"}],
        AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}, {"AttributeName": "seq", "AttributeType": "N"}])


def test_events_table_body_is_the_line_written_to_the_events_descriptor(monkeypatch):
    """云端的事件通道（`EventSink.from_env` 读到 `EVENTS_DDB_TABLE`）：与上一条同一个事件（不截断的 sessionId 带一个不成对的高代理项与
    相邻的两个低代理项），写下一个条目、不以编码错误结束；读回表里的整份条目，body 与本机事件描述符上的那一行逐字相同（不含行尾的换行），
    代理项都写成转义。"""
    import boto3
    from types import SimpleNamespace

    from moto import mock_aws

    from gherkai_worker_novaact.lib import event_sink

    def unused_log(msg: str) -> None:
        raise AssertionError(f"意外的日志：{msg}")

    for name, value in (("EVENTS_DDB_TABLE", _EVENTS_TABLE), ("RUN_ID", "r1"), ("SCOPE_ID", "网页"), ("AWS_REGION", "us-east-1"),
                        ("AWS_ACCESS_KEY_ID", "testing"), ("AWS_SECRET_ACCESS_KEY", "testing")):
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("EVENTS_FD", raising=False)
    monkeypatch.setattr(event_sink, "time", SimpleNamespace(time=lambda: float(_FIXED_NOW)))
    with mock_aws():
        _create_events_table("us-east-1")
        EventSink.from_env(log=unused_log).emit({"type": "scope_started", "scopeId": "网页", "sessionId": "s-\ud800-\udc80\udc81"})
        items = boto3.client("dynamodb", region_name="us-east-1").scan(TableName=_EVENTS_TABLE)["Items"]
    assert items == [{"pk": {"S": "r1#网页"}, "seq": {"N": "1"}, "expires_at": {"N": _EXPIRES_AT},
                      "body": {"S": '{"type": "scope_started", "scopeId": "网页", "sessionId": "s-\\ud800-\\udc80\\udc81"}'}}]


# 云端事件通道那一格的子进程里另加的一段 sitecustomize（接在 _STAND_INS 之后）：启用 moto、建云端事件表，把 event_sink 读的钟停在
# _FIXED_NOW；进程退出时把表里的全部条目按 seq 排好写进 EVENTS_TABLE_DUMP 指的文件（UTF-8 的 JSON，末尾没有换行），用例读回它
_CLOUD_EVENTS_TABLE = r'''
import atexit, json, os, types

import boto3
from moto import mock_aws

from gherkai_worker_novaact.lib import event_sink as _event_sink

_event_sink.time = types.SimpleNamespace(time=lambda: float(%(now)d))
mock_aws().start()
_events_ddb = boto3.client("dynamodb", region_name=os.environ["AWS_REGION"])
_events_ddb.create_table(
    TableName=os.environ["EVENTS_DDB_TABLE"], BillingMode="PAY_PER_REQUEST",
    KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "seq", "KeyType": "RANGE"}],
    AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}, {"AttributeName": "seq", "AttributeType": "N"}])


def _dump_events_table():
    items = sorted(_events_ddb.scan(TableName=os.environ["EVENTS_DDB_TABLE"])["Items"], key=lambda item: int(item["seq"]["N"]))
    with open(os.environ["EVENTS_TABLE_DUMP"], "wb") as f:
        f.write(json.dumps(items, ensure_ascii=False).encode("utf-8"))


atexit.register(_dump_events_table)
''' % {"now": _FIXED_NOW}


@pytest.mark.parametrize("launcher", list(_LAUNCHERS))
def test_events_of_a_session_written_to_the_events_table_are_the_lines_of_the_events_descriptor(launcher, tmp_path):
    """云端的事件通道、真实子进程：与上面建了会话的那一格同一份 job 与替身（会话 id 带一个不成对的高代理项与相邻的两个低代理项），只是
    事件写进云端事件表（`EVENTS_DDB_TABLE`，子进程里是 moto）。进程以 0 退出、标准输出为空，标准错误是两行会话日志；表里恰是这个 job
    的全部事件，按 seq 读回的每一条 body 与写到事件描述符的那一行逐字相同，会话 id 里的每个代理项写成一个转义。"""
    hook = tmp_path / "hook"
    hook.mkdir()
    (hook / "sitecustomize.py").write_text(_STAND_INS + _CLOUD_EVENTS_TABLE, encoding="utf-8")
    dump = tmp_path / "events-table.json"
    env = worker_env(HOME=str(tmp_path), TMPDIR=str(tmp_path), RUN_ID=_RUN_ID, SCOPE_ID="网页", EVENTS_DDB_TABLE=_EVENTS_TABLE,
                     EVENTS_TABLE_DUMP=str(dump), AWS_REGION="us-east-1", AWS_ACCESS_KEY_ID="testing",
                     AWS_SECRET_ACCESS_KEY="testing", GHERKAI_NO_ARTIFACTS="1",
                     PYTHONPATH=os.pathsep.join(p for p in (str(hook), os.environ.get("PYTHONPATH")) if p))
    got = process_exit(_LAUNCHERS[launcher], stdin=_JOB_RUN, env=env)
    sid = "sess-\\ud800-\\udc80\\udc81"
    bodies = [
        f'{{"type": "session_opened", "scopeId": "网页", "sessionId": "{sid}", "name": "{sid}", "origin": "created"}}',
        f'{{"type": "scope_started", "scopeId": "网页", "sessionId": "{sid}"}}',
        '{"type": "scenario_started", "scenarioId": "f.feature:3"}',
        '{"type": "step_started", "scenarioId": "f.feature:3", "stepIndex": 0}',
        '{"type": "step_done", "scenarioId": "f.feature:3", "stepIndex": 0, "status": "passed", "votes": {"yes": 1, "total": 1}}',
        '{"type": "scenario_done", "scenarioId": "f.feature:3", "status": "passed"}',
        f'{{"type": "session_closed", "scopeId": "网页", "sessionId": "{sid}", "name": "{sid}", "release": "confirmed"}}',
        f'{{"type": "scope_done", "scopeId": "网页", "sessionId": "{sid}"}}',
    ]
    stderr = (f"worker: AgentCore browser session started: {sid}\n"
              f"worker: AgentCore session {sid} uses Nova Act session nova-sess (trajectory directory name)\n")
    assert (got, json_doc(dump.read_bytes().decode("utf-8"), end="")) == (
        WorkerExit(0, "", stderr),
        [{"pk": {"S": f"{_RUN_ID}#网页"}, "seq": {"N": str(n)}, "body": {"S": body}, "expires_at": {"N": _EXPIRES_AT}}
         for n, body in enumerate(bodies, start=1)])


# ---- 取自 SDK 的非有限数按没有取到处理，不写进事件行（ADR 0037 决策 7「标准 JSON」条的写的一方）----

# 接在 _STAND_INS 之后的一段 sitecustomize：act 与 act_get 交回的结果的元数据里 time_worked_s 取环境变量 STAND_IN_TIME_WORKED_S（inf、
# nan 或有限的 2.5），没有轨迹文件；指令是「这一步失败」的 act 以带同样元数据的异常结束。会话 id 换成不带代理项的 sess-1：这几格要把每一行交给 core
# 的事件读法，带代理项的会话 id 由 core 按协议拒收（ADR 0024「事件的读法」条第 13 项）
_NON_FINITE_TIME_WORKED = r'''
import os


def _start(self, **kwargs):
    self.identifier, self.session_id = "aws.browser.v1", "sess-1"
    return self.session_id


class _Metadata:
    time_worked_s = float(os.environ["STAND_IN_TIME_WORKED_S"])
    trajectory_file_path = None


class _ActFailed(Exception):
    metadata = _Metadata()


def _act(self, instruction, **kwargs):
    if instruction == "这一步失败":
        raise _ActFailed("替身的 act 失败")
    return _Answer()


_BrowserClient.start = _start
_Answer.metadata = _Metadata()
_NovaAct.act = _act
'''

# 两个 scenario：第一个是 AI 动作接 AI 断言（单票），第二个只有一步、它的 act 失败
_JOB_COSTED = ('{"schemaVersion": 2, "scope": {"id": "网页", "name": "网页"}, "engine": "novaact", "scenarios": ['
               '{"id": "f.feature:3", "name": "s", "steps": [{"index": 0, "keyword": "When", "text": "点一下"}, '
               '{"index": 1, "keyword": "Then", "text": "看到标题"}]}, '
               '{"id": "f.feature:7", "name": "t", "steps": [{"index": 0, "keyword": "When", "text": "这一步失败"}]}], '
               '"assertionVotes": 1, "timeoutS": null, "target": {"device": "desktop", "uiKind": "web"}, "deviceRequest": null}\n'
               ).encode("utf-8")


# time_worked_s 的几种取值 →（三条 step_done 末尾接上的 cost 一段，core 读出的 cost 里的 time_worked_s，没有 cost 为 None）：core 读事件时
# 不收的取值（非有限数、负数、超过 2 的 53 次方的数）按没有取到处理；收的取值照常写进三处
_TIME_WORKED_COSTS = {
    "inf": ("", None),
    "nan": ("", None),
    "-1.0": ("", None),                  # 负数
    "9007199254740994.0": ("", None),    # 超过 2 的 53 次方
    "2.5": (', "cost": {"time_worked_s": 2.5}', 2.5),
}


@pytest.mark.parametrize("time_worked", list(_TIME_WORKED_COSTS))
def test_time_worked_from_the_sdk_enters_the_cost_only_when_the_reader_takes_it(time_worked, tmp_path, events_pipe):
    """SDK 替身的元数据给出 `inf`、`nan`、负数或超过 2 的 53 次方的 time_worked_s（core 读事件时不收的取值）：AI 动作、AI 断言与失败的 act 三处 step_done 都按没有取到处理、不带 cost，
    事件行里没有 `Infinity`、`NaN`；给出有限的 2.5 时三处都照常带 `cost.time_worked_s` 2.5（被排除的 cost 在同一入口出现的那一格）。
    进程以 0 退出、标准输出为空；事件流的整份字节与字面量相等，每一行交给 core 的事件读法都读得成、读出的各个事件整份与写出的相等，三条
    step_done 读出的 cost 在不收的几种下都是 None、在 2.5 下都是 time_worked_s 为 2.5 的成本。Midscene 一侧同样输入的事件行
    （run-scope.test.mts「SDK 的累计 token 快照是」那组，同一份 job 行）同样不带 cost。"""
    from gherkai_core import wire
    from gherkai_core.model import (Cost, ScenarioDone, ScenarioStarted, ScopeDone, ScopeStarted, SessionClosed, SessionOpened, Status,
                                    StepDone, StepStarted, Votes)

    hook = tmp_path / "hook"
    hook.mkdir()
    (hook / "sitecustomize.py").write_text(_STAND_INS + _NON_FINITE_TIME_WORKED, encoding="utf-8")
    env = worker_env(EVENTS_FD=str(events_pipe.fd), HOME=str(tmp_path), TMPDIR=str(tmp_path), RUN_ID=_RUN_ID,
                     STAND_IN_TIME_WORKED_S=time_worked, AWS_REGION="us-east-1", AWS_ENDPOINT_URL="http://127.0.0.1:9",
                     GHERKAI_NO_ARTIFACTS="1", PYTHONPATH=os.pathsep.join(p for p in (str(hook), os.environ.get("PYTHONPATH")) if p))
    got = _worker("module", stdin=_JOB_COSTED, env=env, pass_fds=(events_pipe.fd,))
    cost, read_time_worked = _TIME_WORKED_COSTS[time_worked]
    read_cost = None if read_time_worked is None else Cost(tokens=None, time_worked_s=read_time_worked)
    sid = "sess-1"
    lines = [
        f'{{"type": "session_opened", "scopeId": "网页", "sessionId": "{sid}", "name": "{sid}", "origin": "created"}}',
        f'{{"type": "scope_started", "scopeId": "网页", "sessionId": "{sid}"}}',
        '{"type": "scenario_started", "scenarioId": "f.feature:3"}',
        '{"type": "step_started", "scenarioId": "f.feature:3", "stepIndex": 0}',
        '{"type": "step_done", "scenarioId": "f.feature:3", "stepIndex": 0, "status": "passed"' + cost + '}',
        '{"type": "step_started", "scenarioId": "f.feature:3", "stepIndex": 1}',
        '{"type": "step_done", "scenarioId": "f.feature:3", "stepIndex": 1, "status": "passed", "votes": {"yes": 1, "total": 1}'
        + cost + '}',
        '{"type": "scenario_done", "scenarioId": "f.feature:3", "status": "passed"}',
        '{"type": "scenario_started", "scenarioId": "f.feature:7"}',
        '{"type": "step_started", "scenarioId": "f.feature:7", "stepIndex": 0}',
        '{"type": "step_done", "scenarioId": "f.feature:7", "stepIndex": 0, "status": "error", "errorType": "engine_error", '
        '"message": "_ActFailed: 替身的 act 失败"' + cost + '}',
        '{"type": "scenario_done", "scenarioId": "f.feature:7", "status": "error"}',
        f'{{"type": "session_closed", "scopeId": "网页", "sessionId": "{sid}", "name": "{sid}", "release": "confirmed"}}',
        f'{{"type": "scope_done", "scopeId": "网页", "sessionId": "{sid}"}}',
    ]
    written = events_pipe.read_all()
    stderr = (f"worker: AgentCore browser session started: {sid}\n"
              f"worker: AgentCore session {sid} uses Nova Act session nova-sess (trajectory directory name)\n")
    assert (got, written) == ((0, b"", stderr.encode("utf-8")), "".join(f"{line}\n" for line in lines).encode("utf-8"))
    read = [wire.event_from_line(wire.decode_event_line(raw)) for raw in written.split(b"\n")[:-1]]

    def started(scenario_id: str, index: int) -> StepStarted:
        return StepStarted(scenario_id=scenario_id, step_index=index, type="step_started")

    def done(scenario_id: str, status: Status) -> ScenarioDone:
        return ScenarioDone(scenario_id=scenario_id, status=status, report_refs=(), type="scenario_done")

    assert typed(read) == [
        SessionOpened(scope_id="网页", name=sid, origin="created", session_id=sid, device=None, type="session_opened"),
        ScopeStarted(scope_id="网页", session_id=sid, type="scope_started"),
        ScenarioStarted(scenario_id="f.feature:3", type="scenario_started"),
        started("f.feature:3", 0),
        StepDone(scenario_id="f.feature:3", step_index=0, status=Status.PASSED, votes=None, cost=read_cost, error_type=None, message=None,
                 report_refs=(), type="step_done"),
        started("f.feature:3", 1),
        StepDone(scenario_id="f.feature:3", step_index=1, status=Status.PASSED, votes=Votes(yes=1, total=1), cost=read_cost,
                 error_type=None, message=None, report_refs=(), type="step_done"),
        done("f.feature:3", Status.PASSED),
        ScenarioStarted(scenario_id="f.feature:7", type="scenario_started"),
        started("f.feature:7", 0),
        StepDone(scenario_id="f.feature:7", step_index=0, status=Status.ERROR, votes=None, cost=read_cost, error_type="engine_error",
                 message="_ActFailed: 替身的 act 失败", report_refs=(), type="step_done"),
        done("f.feature:7", Status.ERROR),
        SessionClosed(scope_id="网页", name=sid, release="confirmed", session_id=sid, observed_s=None, provider_minutes=None,
                      type="session_closed"),
        ScopeDone(scope_id="网页", session_id=sid, report_refs=(), status=None, error_type=None, message=None, type="scope_done")]
