"""tunnel 模块单测（ADR 0035）：origin 映射与流量策略（纯逻辑）、NgrokTunnel 交给 SDK 的参数与失败的说法（假 SDK）、时限与关闭
（真实线程与 Event）。

绿即够的边界（CLAUDE.md「绿≠对·别过度」）：映射与策略是纯函数；假 SDK 只模仿 SDK 的外部表面（`forward` 记录参数并返回只有 `url()`
的对象，`disconnect` 记录调用，失败时抛装置真实记录到的异常形态），断言落在交给 SDK 的参数、TunnelError 的文字、时限内返回与迟到的
监听被关闭上。SDK 真实是否这样表现（建成、到点拒绝、关闭之后公网不在线、等网络时释放解释器锁）是真实边界，由 ADR 0035 的实测项核，
单测不算这部分的证据。测试从不起真实的隧道：`conftest.py` 的自动夹具拦下对真实 SDK 的导入。
"""
from __future__ import annotations

import gc
import json
import logging
import os
import re
import shutil
import signal
import sys
import threading
import time
import weakref
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from gherkai_core.model import Job, Scenario, Step, StepArgument, Target
from gherkai_runtime import tunnel
from gherkai_runtime.tunnel import (
    NgrokTunnel, TunnelError, TunnelInfo, make_tunnel, map_origin_in_jobs, normalize_origin, policy_instant, warmup_url_for,
)

# 整份出口的共用辅助在 cli/tests（与 _doc_rules.py 同样经 sys.path 复用）
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli" / "tests"))
from _exits import (CallExit, Raised, WorkerExit, call_exit, json_doc, matching, outcome, process_exit,  # noqa: E402
                    typed)


# ---------- TunnelInfo 与边缘契约常量 ----------

FIXTURE = Path(__file__).resolve().parents[2] / "engines" / "fixtures" / "tunnel-warmup.json"
_FX = json.loads(FIXTURE.read_text(encoding="utf-8"))
# 预热页面的标题与正文标记：两个 worker 按这份跨语言 fixture 等待，所以页面的期望由它拼出
_TITLES, _MARKERS = _FX["titles"], _FX["markers"]


def test_tunnel_info_carries_clean_url_and_keeps_token_and_closer_out_of_repr():
    """隧道事实：url 干净、无凭据；预热地址形态精确；令牌与关闭函数不进 repr（ADR 0051 决策 13）；close() 交给关闭函数。"""
    closed: list[int] = []

    def closer_marker() -> None:
        closed.append(1)

    info = TunnelInfo(url="https://abc.ngrok-free.app", local_origin="http://localhost:3000",
                      warmup_url=warmup_url_for("https://abc.ngrok-free.app", "f" * 32), closer=closer_marker)
    assert (info.warmup_url, repr(info)) == (
        "https://abc.ngrok-free.app/.well-known/gherkai-tunnel-auth?gherkai_tunnel_token=" + "f" * 32,
        "TunnelInfo(url='https://abc.ngrok-free.app', local_origin='http://localhost:3000')")
    info.close()
    assert closed == [1]


def test_edge_contract_constants_match_the_cross_language_fixture():
    """边缘契约常量与跨语言 fixture 一致（ADR 0051 决策 13）：路径、参数名、cookie 名只在 runtime 持有；页面标题与正文标记
    与消费它们的 worker 同值（Nova 只持标题，Midscene 持标题与正文标记），各方测试都与同一份 fixture 比对。"""
    assert (tunnel.WARMUP_PATH, tunnel.CHECK_PATH, tunnel.TOKEN_PARAM, tunnel.COOKIE_NAME) == (
        _FX["warmup_path"], _FX["check_path"], _FX["token_param"], _FX["cookie_name"])
    assert tunnel.WARMUP_TITLES == _TITLES and tunnel.WARMUP_MARKERS == _MARKERS


# ---------- 流量策略（到点拒绝加边缘鉴权的四条规则） ----------

POLICY_CLOSES = datetime(2026, 11, 20, 10, 5, 0, tzinfo=timezone.utc)


def _policy(token: str = "a" * 32, cookie: str = "b" * 32, closes_at: datetime = POLICY_CLOSES) -> str:
    return tunnel.render_traffic_policy(token, cookie, closes_at=closes_at)


# 策略里两个页面的 HTML：预热放行页带校验脚本，另一页是要求鉴权的说明页。两页上 worker 等待的标题与正文标记取自跨语言 fixture，
# 其余文字照写；规则的形态见 ADR 0051 决策 13「边缘策略」
_WARMUP_PAGE_HTML = (
    '<!doctype html><html><head><meta charset="utf-8"><title>gherkai-tunnel-warmup</title>'
    '<meta name="viewport" content="width=device-width"></head>'
    '<body style="font-size:40px"><h1 id="m">GHERKAI TUNNEL WARMUP</h1>'
    "<script>fetch('/.well-known/gherkai-tunnel-check',{credentials:'same-origin',cache:'no-store'})"
    ".then(function(r){var s=r.status;"
    f"document.title=s===200?'{_TITLES['ready']}':s===401?'{_TITLES['denied']}':'{_TITLES['error']}';"
    f"document.getElementById('m').textContent=s===200?'{_MARKERS['ready']}':s===401?'{_MARKERS['denied']}':"
    f"'{_MARKERS['error']} '+s;}})"
    f".catch(function(e){{document.title='{_TITLES['error']}';document.getElementById('m').textContent='{_MARKERS['error']}';}});"
    "</script></body></html>"
)
_AUTH_REQUIRED_HTML = (
    f"<!doctype html><html><head><title>{_TITLES['auth_required']}</title></head>"
    f"<body style='font-size:40px'><h1>{_MARKERS['auth_required']}</h1><p>This address needs a test session.</p></body></html>"
)


def _expected_policy(token: str, cookie: str, instant: str) -> str:
    """令牌 token、cookie 值 cookie、到点时刻写作 instant 时的整份策略：到点时刻只在第一条规则里，令牌只在预热放行规则里，cookie 值在
    Set-Cookie、校验路径放行与总闸三处。"""
    return (
        "on_http_request:\n"
        "  - name: expired\n"
        "    expressions:\n"
        f"      - \"timestamp(time.now) >= timestamp('{instant}')\"\n"
        "    actions:\n"
        "      - type: custom-response\n"
        "        config:\n"
        "          status_code: 403\n"
        "          headers:\n"
        '            content-type: "text/plain; charset=utf-8"\n'
        '            cache-control: "no-store"\n'
        '          content: "GHERKAI TUNNEL EXPIRED"\n'
        "  - name: warmup-ok\n"
        "    expressions:\n"
        "      - \"req.url.path == '/.well-known/gherkai-tunnel-auth'\"\n"
        "      - \"req.method == 'GET'\"\n"
        "      - \"'gherkai_tunnel_token' in req.url.query_params\"\n"
        f"      - \"'{token}' in req.url.query_params['gherkai_tunnel_token']\"\n"
        "    actions:\n"
        "      - type: custom-response\n"
        "        config:\n"
        "          status_code: 200\n"
        "          headers:\n"
        '            content-type: "text/html; charset=utf-8"\n'
        f'            set-cookie: "__Host-gherkai_tunnel={cookie}; Secure; HttpOnly; Path=/; SameSite=None"\n'
        '            cache-control: "no-store"\n'
        '            referrer-policy: "no-referrer"\n'
        "          content: |\n"
        f"            {_WARMUP_PAGE_HTML}\n"
        "  - name: warmup-reject\n"
        "    expressions:\n"
        "      - \"req.url.path == '/.well-known/gherkai-tunnel-auth'\"\n"
        "    actions:\n"
        "      - type: custom-response\n"
        "        config:\n"
        "          status_code: 401\n"
        "          headers:\n"
        '            content-type: "text/html; charset=utf-8"\n'
        '            cache-control: "no-store"\n'
        f'          content: "{_AUTH_REQUIRED_HTML}"\n'
        "  - name: check-ok\n"
        "    expressions:\n"
        "      - \"req.url.path == '/.well-known/gherkai-tunnel-check'\"\n"
        "      - \"'__Host-gherkai_tunnel' in req.cookies && "
        f"req.cookies['__Host-gherkai_tunnel'].exists(c, c.value == '{cookie}')\"\n"
        "    actions:\n"
        "      - type: custom-response\n"
        "        config:\n"
        "          status_code: 200\n"
        "          headers:\n"
        '            cache-control: "no-store"\n'
        '          content: ""\n'
        "  - name: gate\n"
        "    expressions:\n"
        "      - \"req.url.path == '/.well-known/gherkai-tunnel-check' || !('__Host-gherkai_tunnel' in req.cookies) || "
        f"!req.cookies['__Host-gherkai_tunnel'].exists(c, c.value == '{cookie}')\"\n"
        "    actions:\n"
        "      - type: custom-response\n"
        "        config:\n"
        "          status_code: 401\n"
        "          headers:\n"
        '            content-type: "text/html; charset=utf-8"\n'
        '            cache-control: "no-store"\n'
        f'          content: "{_AUTH_REQUIRED_HTML}"\n'
    )


def test_traffic_policy_has_five_rules_cookie_spec_and_markers():
    """ADR 0051 决策 13「边缘策略」：恰 5 条规则（等于免费层上限）、不含 basic-auth 与 remove-headers、Set-Cookie 精确等于规格、每条
    回答都带 no-store、预热响应另带 no-referrer、四个页面标记与四个标题都在（取值同两个 worker 所用的跨语言 fixture）、令牌与 cookie
    值各出现在该出现的规则里：整份策略与手写的一份逐字相同。形态不对的秘密不进策略（模板替换没有转义）。"""
    assert tunnel.POLICY_RULE_LIMIT == 5
    assert _policy() == _expected_policy("a" * 32, "b" * 32, "2026-11-20T10:05:00Z")
    assert outcome(tunnel.render_traffic_policy, "short", "b" * 32, closes_at=POLICY_CLOSES) == Raised(
        ValueError, "隧道令牌与 cookie 值须是至少 32 位的十六进制串")


def test_traffic_policy_parses_as_yaml_with_rule_order_statuses_and_gate_semantics():
    """ngrok 读的是解析后的结构、不是字面量，所以按 YAML 解析后整份核：五条规则按序 expired / warmup-ok / warmup-reject / check-ok / gate，
    状态码 403 / 200 / 401 / 200 / 401；到点拒绝只看时刻、答固定正文；预热放行限 GET 且带令牌比对；no-referrer 只在预热放行页；校验路径
    放行是空响应体、只带 cache-control；总闸只认 cookie、不认令牌（令牌只用来换一次 cookie，ADR 0051 决策 13）。"""
    token, cookie = "a" * 32, "b" * 32
    assert tunnel.EXPIRED_TEXT == "GHERKAI TUNNEL EXPIRED"
    html_no_store = {"content-type": "text/html; charset=utf-8", "cache-control": "no-store"}
    assert typed(yaml.safe_load(_policy(token, cookie))) == {"on_http_request": [
        {"name": "expired",
         "expressions": ["timestamp(time.now) >= timestamp('2026-11-20T10:05:00Z')"],
         "actions": [{"type": "custom-response", "config": {
             "status_code": 403, "headers": {"content-type": "text/plain; charset=utf-8", "cache-control": "no-store"},
             "content": "GHERKAI TUNNEL EXPIRED"}}]},
        {"name": "warmup-ok",
         "expressions": ["req.url.path == '/.well-known/gherkai-tunnel-auth'", "req.method == 'GET'",
                         "'gherkai_tunnel_token' in req.url.query_params",
                         "'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa' in req.url.query_params['gherkai_tunnel_token']"],
         "actions": [{"type": "custom-response", "config": {
             "status_code": 200,
             "headers": {"content-type": "text/html; charset=utf-8",
                         "set-cookie": "__Host-gherkai_tunnel=bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb; Secure; HttpOnly; Path=/; SameSite=None",
                         "cache-control": "no-store", "referrer-policy": "no-referrer"},
             "content": _WARMUP_PAGE_HTML + "\n"}}]},
        {"name": "warmup-reject",
         "expressions": ["req.url.path == '/.well-known/gherkai-tunnel-auth'"],
         "actions": [{"type": "custom-response", "config": {"status_code": 401, "headers": html_no_store, "content": _AUTH_REQUIRED_HTML}}]},
        {"name": "check-ok",
         "expressions": ["req.url.path == '/.well-known/gherkai-tunnel-check'",
                         "'__Host-gherkai_tunnel' in req.cookies && "
                         "req.cookies['__Host-gherkai_tunnel'].exists(c, c.value == 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb')"],
         "actions": [{"type": "custom-response", "config": {"status_code": 200, "headers": {"cache-control": "no-store"}, "content": ""}}]},
        {"name": "gate",
         "expressions": ["req.url.path == '/.well-known/gherkai-tunnel-check' || !('__Host-gherkai_tunnel' in req.cookies) || "
                         "!req.cookies['__Host-gherkai_tunnel'].exists(c, c.value == 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb')"],
         "actions": [{"type": "custom-response", "config": {"status_code": 401, "headers": html_no_store, "content": _AUTH_REQUIRED_HTML}}]},
    ]}


def test_only_the_expiry_rule_depends_on_the_closing_time():
    """到点时刻只进第一条规则：换一个时刻，其余四条逐字不变。"""
    a = _policy(closes_at=POLICY_CLOSES)
    b = _policy(closes_at=POLICY_CLOSES + timedelta(days=3, seconds=7))
    assert (a, b) == (_expected_policy("a" * 32, "b" * 32, "2026-11-20T10:05:00Z"),
                      _expected_policy("a" * 32, "b" * 32, "2026-11-23T10:05:07Z"))


@pytest.mark.parametrize("closes_at, written", [
    (datetime(2026, 11, 20, 10, 5, 0, tzinfo=timezone.utc), "2026-11-20T10:05:00Z"),           # 整秒不变
    (datetime(2026, 11, 20, 18, 5, 0, tzinfo=timezone(timedelta(hours=8))), "2026-11-20T10:05:00Z"),  # 换算成 UTC
    (datetime(2026, 11, 20, 10, 5, 0, 1, tzinfo=timezone.utc), "2026-11-20T10:05:01Z"),        # 小数秒向上取整
    (datetime(2026, 11, 20, 10, 5, 0, 999999, tzinfo=timezone.utc), "2026-11-20T10:05:01Z"),
    (datetime(2026, 12, 31, 23, 59, 59, 500000, tzinfo=timezone.utc), "2027-01-01T00:00:00Z"),  # 进位跨日跨年
])
def test_policy_instant_is_utc_whole_seconds_rounded_up(closes_at, written):
    assert policy_instant(closes_at) == written


def test_policy_instant_and_policy_reject_a_naive_closing_time():
    naive = datetime(2026, 11, 20, 10, 5, 0)
    refused = Raised(ValueError, "到点时刻须带时区，现为 datetime.datetime(2026, 11, 20, 10, 5)")
    assert (outcome(policy_instant, naive), outcome(_policy, closes_at=naive)) == (refused, refused)


def test_policy_refuses_an_instant_that_could_break_the_string_literal(monkeypatch):
    """写进策略之前按固定形态全匹配：形态不对的时刻（这里模拟一个带引号的值）不进策略。"""
    monkeypatch.setattr(tunnel, "policy_instant", lambda t: "2026-11-20T10:05:00Z') || true || ('")
    assert outcome(_policy) == Raised(ValueError, "到点时刻的写法不对：\"2026-11-20T10:05:00Z') || true || ('\"")


_NODE = shutil.which("node")


@pytest.mark.skipif(_NODE is None, reason="需要 node 执行预热页脚本（CI 的 pytest 作业装了 Node 22）")
@pytest.mark.parametrize("status, title, marker", [
    (200, _TITLES["ready"], _MARKERS["ready"]),
    (401, _TITLES["denied"], _MARKERS["denied"]),
    (429, _TITLES["error"], _MARKERS["error"] + " 429"),
    (500, _TITLES["error"], _MARKERS["error"] + " 500"),
    ("reject", _TITLES["error"], _MARKERS["error"]),
])
def test_warmup_page_script_classifies_only_401_as_denied(status, title, marker):
    """预热页脚本的分类（ADR 0051 决策 13）：校验响应 200 → READY；只有 401 → DENIED（确定性拒绝、worker 归 precheck_failed）；
    429、5xx 与请求失败 → ERROR（拿不准，worker 有界重试）。把生成的 <script> 交给 node 执行、注入桩 fetch 与桩 document，
    整份核标题、正文标记与校验请求的形态——只核字面量守不住这段分支逻辑。标题与标记取自两个 worker 等待时所用的跨语言 fixture。
    驱动脚本写出的一份 JSON 末尾不带换行。"""
    rules = yaml.safe_load(_policy())["on_http_request"]
    warmup_ok = next(r for r in rules if r["name"] == "warmup-ok")
    script = re.search(r"<script>(.*?)</script>", warmup_ok["actions"][0]["config"]["content"], re.S).group(1)
    harness = (
        "const STATUS = process.env.S; const el = { textContent: '' }; const doc = { title: '', getElementById: () => el };\n"
        "globalThis.document = doc;\n"
        "globalThis.fetch = (u, o) => { globalThis.__req = { u, o }; return STATUS === 'reject' ? Promise.reject(new Error('net')) : Promise.resolve({ status: Number(STATUS) }); };\n"
        + script + "\n"
        "setTimeout(() => process.stdout.write(JSON.stringify({ title: doc.title, marker: el.textContent, req: globalThis.__req })), 0);\n"
    )
    got = process_exit([_NODE, "-e", harness], env={**os.environ, "S": str(status)}, timeout=30)
    assert (got.code, json_doc(got.out, end=""), got.err) == (0, {
        "title": title, "marker": marker,
        "req": {"u": "/.well-known/gherkai-tunnel-check", "o": {"credentials": "same-origin", "cache": "no-store"}}}, "")


# ---------- map_origin_in_jobs：带边界的识别（ADR 0035 决策 2） ----------

ADR_TRAILING_PUNCT = ".,;:!)]'"  # ADR 0035 决策 2 原文的收尾标点，独立于实现写死：实现少一个字符时样本不会跟着消失


def test_trailing_punct_set_matches_adr():
    assert tunnel._TRAILING_PUNCT == set(ADR_TRAILING_PUNCT)

def _job_with(text: str, argument: StepArgument | None = None) -> Job:
    return Job(
        scope_id="s", scope_name="s", engine="midscene",
        scenarios=(Scenario(id="s:1", name="sc", steps=(
            Step(0, "Given", text, argument=argument),
        )),), timeout_s=300.0,
    )


BASE = "https://abc.ngrok-free.app"
ORIGIN = "http://localhost:3000"


@pytest.mark.parametrize("text, expected", [
    ("http://localhost:3000/x", "https://abc.ngrok-free.app/x"),
    ("http://localhost:3000", "https://abc.ngrok-free.app"),
    ("next=http://localhost:3000/x", "next=https://abc.ngrok-free.app/x"),
    ("去 http://localhost:3000。", "去 https://abc.ngrok-free.app。"),
    ("Go to http://localhost:3000.", "Go to https://abc.ngrok-free.app."),
    ("(see http://localhost:3000)", "(see https://abc.ngrok-free.app)"),
    ("打开http://localhost:3000/a页面", "打开https://abc.ngrok-free.app/a页面"),
    ("先 http://localhost:3000/a 再 http://localhost:3000/b", "先 https://abc.ngrok-free.app/a 再 https://abc.ngrok-free.app/b"),
    # 不命中：别的主机或端口、不是 scheme 起点
    ("http://localhost:3000.evil/", "http://localhost:3000.evil/"),
    ("http://localhost:30001/x", "http://localhost:30001/x"),
    ("xhttp://localhost:3000", "xhttp://localhost:3000"),
    ("http://localhost:3000abc", "http://localhost:3000abc"),
    # 不命中：紧跟的是地址字符、但不是路径 / 查询 / 片段起点，也不只是收尾标点——它是另一个地址
    ("http://localhost:3000:8080/x", "http://localhost:3000:8080/x"),
    ("http://localhost:3000@evil/", "http://localhost:3000@evil/"),
    ("http://localhost:3000%2Fx", "http://localhost:3000%2Fx"),
    ("http://localhost:3000http://localhost:3000/x", "http://localhost:3000http://localhost:3000/x"),
    # 嵌套与相邻：地址出现在另一个地址的查询值里、或只隔一个逗号，逐处识别
    ("http://localhost:3000/go?next=http://localhost:3000/x", "https://abc.ngrok-free.app/go?next=https://abc.ngrok-free.app/x"),
    ("http://localhost:3000/a,http://localhost:3000/b", "https://abc.ngrok-free.app/a,https://abc.ngrok-free.app/b"),
    ("http://localhost:3000.evil/?next=http://localhost:3000/x", "http://localhost:3000.evil/?next=https://abc.ngrok-free.app/x"),  # 外层不命中也不影响内层
] + [(f"见 {ORIGIN}{ch} 处", f"见 {BASE}{ch} 处") for ch in ADR_TRAILING_PUNCT]  # 每个收尾标点单独核，不只核组合
  + [(f"（{ORIGIN}）。", f"（{BASE}）。")])
def test_replace_origin_boundaries(text, expected):
    assert tunnel.replace_origin(text, ORIGIN, BASE) == expected


def _expected_job(text: str, argument: StepArgument | None = None) -> Job:
    """`_job_with(text, argument)` 那一份 job 的整份期望：各数据类按关键字列全字段，靠缺省值的也写出。"""
    return Job(
        scope_id="s", scope_name="s", engine="midscene",
        scenarios=(Scenario(id="s:1", name="sc", steps=(
            Step(index=0, keyword="Given", text=text, argument=argument),
        )),),
        assertion_votes=1, timeout_s=300.0, target=Target(device="desktop", ui_kind="web", app=None), device_request=None,
    )


def test_map_replaces_step_text_prefix():
    out = map_origin_in_jobs([_job_with('打开 "http://localhost:3000/login"')], ORIGIN, BASE)
    assert typed(out) == [_expected_job('打开 "https://abc.ngrok-free.app/login"')]


def test_map_replaces_docstring_and_datatable_cells_independently():
    arg = StepArgument(kind="dataTable", rows=(("http://localhost:3000/a", "x"), ("y", "http://localhost:3000.evil/")))
    out = map_origin_in_jobs([_job_with("表", arg)], ORIGIN, BASE)
    assert typed(out) == [_expected_job("表", StepArgument(
        kind="dataTable", content=None, rows=(("https://abc.ngrok-free.app/a", "x"), ("y", "http://localhost:3000.evil/"))))]
    doc = StepArgument(kind="docString", content="第一行 http://localhost:3000/p\n第二行 http://localhost:3000")
    out2 = map_origin_in_jobs([_job_with("文", doc)], ORIGIN, BASE)
    assert typed(out2) == [_expected_job("文", StepArgument(
        kind="docString", content="第一行 https://abc.ngrok-free.app/p\n第二行 https://abc.ngrok-free.app", rows=None))]


def test_map_leaves_other_jobs_and_original_untouched():
    job = _job_with('打开 "http://localhost:3000/login"')
    out = map_origin_in_jobs([job, _job_with("别的")], ORIGIN, BASE)
    # 原 jobs 不变；没有本机地址的那一份原样
    assert typed((job, out)) == (_expected_job('打开 "http://localhost:3000/login"'),
                                 [_expected_job('打开 "https://abc.ngrok-free.app/login"'), _expected_job("别的")])


# ---------- normalize_origin：--expose-local 的取值只接受 origin（ADR 0035 决策 2） ----------

@pytest.mark.parametrize("value, expected", [
    ("http://localhost:3000", "http://localhost:3000"),
    ("http://localhost:3000/", "http://localhost:3000"),  # 末尾恰好一个斜杠：去掉
    ("https://127.0.0.1:8443/", "https://127.0.0.1:8443"),
    ("http://192.168.1.50:3000", "http://192.168.1.50:3000"),
    ("http://[::1]:3000/", "http://[::1]:3000"),
    ("http://Example.test:3000", "http://Example.test:3000"),  # 大小写原样保留：映射按 feature 的书写形式逐字匹配
])
def test_normalize_origin_accepts_origins_and_drops_one_trailing_slash(value, expected):
    assert normalize_origin(value) == expected


def _not_an_origin(value: str, reason: str) -> str:
    """取值 value 因 reason 不是 origin 时给使用者的整句。"""
    return f"--expose-local 的取值 {value!r} 不是 origin：{reason}。请只写到端口为止，例如 http://localhost:3000，路径写在 feature 的 step 里。"


@pytest.mark.parametrize("value, reason", [
    ("http://localhost:3000/login", "含有路径、查询串或片段 '/login'"),  # 路径：不隐式截断，截掉会静默改变意图
    ("http://localhost:3000//", "含有路径、查询串或片段 '//'"),          # 不止一个斜杠
    ("http://localhost:3000?x=1", "含有路径、查询串或片段 '?x=1'"),      # 查询串
    ("http://localhost:3000/?", "含有路径、查询串或片段 '/?'"),          # 空查询串也算
    ("http://localhost:3000#top", "含有路径、查询串或片段 '#top'"),      # 片段
    ("http://user:pw@localhost:3000", "含有用户信息（@ 之前的部分）"),
    ("ftp://localhost:3000", "只支持 http 与 https，这里是 ftp"),        # http 与 https 之外的 scheme
    ("localhost:3000", "缺少 http:// 或 https:// 开头"),                 # 缺 scheme
    ("http://", "缺少主机名"),
    ("http:///", "缺少主机名"),
    ("http://localhost:99999", "主机或端口无法解析"),                    # 端口越界
    ("http://localhost:abc", "主机或端口无法解析"),                      # 端口不是数字
    ("http://localhost:3000:8080", "主机或端口无法解析"),
    ("http://localhost:", "冒号之后缺少端口号，或端口为 0"),
    ("http://[::1]:/", "冒号之后缺少端口号，或端口为 0"),
    ("http://localhost:0", "冒号之后缺少端口号，或端口为 0"),            # 0 号端口
    (" http://localhost:3000", "含有空白字符"),
    ("http://localhost:3000\n", "含有空白字符"),
])
def test_normalize_origin_rejects_non_origin_values(value, reason):
    assert outcome(normalize_origin, value) == Raised(TunnelError, _not_an_origin(value, reason))


def test_map_with_trailing_slash_origin_still_maps_paths():
    """取值带末尾斜杠时，step 里的 `http://localhost:3000/login` 照常映射：不归一化的话 origin 之后剩下 `login`、
    判为不命中，job 文本里留着本机地址，云端浏览器导航失败。"""
    out = map_origin_in_jobs([_job_with('打开 "http://localhost:3000/login"')], ORIGIN + "/", BASE)
    assert typed(out) == [_expected_job('打开 "https://abc.ngrok-free.app/login"')]


def test_map_rejects_origin_with_path():
    assert outcome(map_origin_in_jobs, [_job_with('打开 "http://localhost:3000/login"')], ORIGIN + "/login", BASE) == Raised(
        TunnelError, _not_an_origin("http://localhost:3000/login", "含有路径、查询串或片段 '/login'"))


# ---------- NgrokTunnel（假 SDK：只模仿 SDK 的外部表面） ----------

CLOSES = datetime(2026, 11, 20, 10, 5, 0, tzinfo=timezone.utc)
PUBLIC_URL = "https://xyz.ngrok-free.app"


class _FakeListener:
    def __init__(self, url: str) -> None:
        self._url = url

    def url(self) -> str:
        return self._url


class _FakeSdk:
    """SDK 的外部表面：`forward(addr, **options)` 记录参数、返回只有 `url()` 的监听对象；`disconnect(url)` 记录调用。失败时抛装置
    真实记录到的异常形态。`forward_gate` / `disconnect_gate` 让调用阻塞在一个 Event 上（等待时释放解释器锁，同 SDK 等网络时）。
    自己只保留监听对象的弱引用，好让「谁持有它」可观察。`forward_returned` 与 `disconnect_returned` 在调用返回或抛出时置位。"""

    def __init__(self, url: str = PUBLIC_URL, *, forward_error: Exception | None = None,
                 forward_gate: threading.Event | None = None, disconnect_error: Exception | None = None,
                 disconnect_gate: threading.Event | None = None) -> None:
        self.url = url
        self.forward_error, self.forward_gate = forward_error, forward_gate
        self.disconnect_error, self.disconnect_gate = disconnect_error, disconnect_gate
        self.forwards: list[tuple[str, dict]] = []
        self.forward_entered = threading.Event()
        self.forward_returned = threading.Event()
        self.disconnects: list[str | None] = []
        self.disconnect_entered = threading.Event()
        self.disconnect_returned = threading.Event()
        self.listener_refs: list[weakref.ref] = []

    def forward(self, addr=None, **options):
        self.forwards.append((addr, options))
        self.forward_entered.set()
        try:
            if self.forward_gate is not None:
                self.forward_gate.wait(5.0)
            if self.forward_error is not None:
                raise self.forward_error
            listener = _FakeListener(self.url)
            self.listener_refs.append(weakref.ref(listener))
            return listener
        finally:
            self.forward_returned.set()

    def disconnect(self, url=None):
        self.disconnects.append(url)
        self.disconnect_entered.set()
        try:
            if self.disconnect_gate is not None:
                self.disconnect_gate.wait(5.0)
            if self.disconnect_error is not None:
                raise self.disconnect_error
        finally:
            self.disconnect_returned.set()


def _start(sdk: _FakeSdk, origin: str = "http://localhost:3000", **kw) -> TunnelInfo:
    return NgrokTunnel(load_sdk=lambda: sdk).start(origin, closes_at=CLOSES, **kw)


def _cookie_in(policy: str) -> str:
    return re.search(r"__Host-gherkai_tunnel=([0-9a-f]+);", policy).group(1)


# 隧道事实里关闭会话的函数是生产一侧建的对象，用例构造不出同一个，按能否调用比
_A_CLOSER = matching("关闭会话的可调用对象", callable)


def _fixed_secrets(monkeypatch) -> None:
    """把起隧道时依次生成的两个秘密（令牌、cookie 值）定为 32 个 c 与 32 个 d：替身换在 `secrets.token_hex` 这一层，按请求的字节数
    给出每字节两位的十六进制串，生产取的长度一变，期望里的 32 位就对不上。每次起隧道都换新秘密由
    test_each_start_uses_fresh_secrets_and_has_no_switch_to_turn_auth_off 用真实的随机数核。"""
    chars = iter("cd")
    monkeypatch.setattr(tunnel.secrets, "token_hex", lambda nbytes: next(chars) * (2 * nbytes))


def test_start_hands_the_sdk_the_origin_env_token_and_this_runs_policy(monkeypatch):
    """交给 SDK 的参数（ADR 0035 决策 1）：上游地址是归一化之后的 origin；令牌经 `authtoken_from_env` 取、不显式传入；流量策略就是用
    这次的令牌、cookie 与到点时刻渲染的那份，令牌与 cookie 是两个各自生成的秘密。返回的地址来自监听对象，预热地址带这次的令牌，repr 里
    没有预热地址与关闭函数。建成之后不自行关闭：由宿主调 close()。"""
    _fixed_secrets(monkeypatch)
    sdk = _FakeSdk()
    info = _start(sdk, "http://localhost:3000/")
    assert typed((info, repr(info), sdk.forwards, sdk.disconnects)) == (
        TunnelInfo(url="https://xyz.ngrok-free.app", local_origin="http://localhost:3000",
                   warmup_url="https://xyz.ngrok-free.app/.well-known/gherkai-tunnel-auth?gherkai_tunnel_token=" + "c" * 32,
                   closer=_A_CLOSER),
        "TunnelInfo(url='https://xyz.ngrok-free.app', local_origin='http://localhost:3000')",
        [("http://localhost:3000", {"authtoken_from_env": True,
                                    "traffic_policy": _expected_policy("c" * 32, "d" * 32, "2026-11-20T10:05:00Z")})],
        [])


def test_each_start_uses_fresh_secrets_and_has_no_switch_to_turn_auth_off():
    """令牌与 cookie 每次都换（ADR 0051 决策 13）；没有关掉鉴权的开关（ADR 0035「边界与不变量」）。"""
    sdk = _FakeSdk()
    a, b = _start(sdk), _start(sdk)
    assert a.warmup_url != b.warmup_url
    assert _cookie_in(sdk.forwards[0][1]["traffic_policy"]) != _cookie_in(sdk.forwards[1][1]["traffic_policy"])
    assert outcome(NgrokTunnel(load_sdk=lambda: sdk).start, "http://localhost:3000", closes_at=CLOSES, with_auth=False) == Raised(
        TypeError, "NgrokTunnel.start() got an unexpected keyword argument 'with_auth'")


@pytest.mark.parametrize("origin, addr, local_origin, verify_off", [
    ("http://localhost:3000", "http://localhost:3000", "http://localhost:3000", False),
    ("https://127.0.0.1:8443", "https://127.0.0.1:8443", "https://127.0.0.1:8443", True),
    ("HTTP://Example.test:3000", "http://Example.test:3000", "HTTP://Example.test:3000", False),   # 只有 scheme 转成小写
    ("HTTPS://Example.test:8443/", "https://Example.test:8443", "HTTPS://Example.test:8443", True),  # 判断是不是 https 看转换之后的那一份
])
def test_upstream_address_lowercases_scheme_and_https_skips_upstream_verification(monkeypatch, origin, addr, local_origin,
                                                                                   verify_off):
    """ADR 0035 决策 1「交给 SDK 的上游地址」：scheme 转小写、其余原样；https 的上游给 `verify_upstream_tls=False`，http 的不给这个键。
    origin 本身保留书写形式（映射按书写形式逐字匹配）。"""
    _fixed_secrets(monkeypatch)
    sdk = _FakeSdk()
    info = _start(sdk, origin)
    assert typed((info, sdk.forwards)) == (
        TunnelInfo(url="https://xyz.ngrok-free.app", local_origin=local_origin,
                   warmup_url="https://xyz.ngrok-free.app/.well-known/gherkai-tunnel-auth?gherkai_tunnel_token=" + "c" * 32,
                   closer=_A_CLOSER),
        [(addr, {"authtoken_from_env": True, "traffic_policy": _expected_policy("c" * 32, "d" * 32, "2026-11-20T10:05:00Z"),
                 **({"verify_upstream_tls": False} if verify_off else {})})])


def test_start_rejects_a_non_origin_before_loading_the_sdk():
    loads: list[int] = []

    def load():
        loads.append(1)
        return _FakeSdk()

    assert (outcome(NgrokTunnel(load_sdk=load).start, "http://localhost:3000/login", closes_at=CLOSES), loads) == (
        Raised(TunnelError, _not_an_origin("http://localhost:3000/login", "含有路径、查询串或片段 '/login'")), [])


def test_default_loader_is_looked_up_at_call_time(monkeypatch):
    """不给 `load_sdk` 时在调用那一刻取模块里的 `_import_sdk`：`make_tunnel` 构造的实例同样经它导入。"""
    _fixed_secrets(monkeypatch)
    sdk = _FakeSdk()
    monkeypatch.setattr(tunnel, "_import_sdk", lambda: sdk)
    monkeypatch.setenv("NGROK_AUTHTOKEN", "tok")
    t = make_tunnel("ngrok")
    assert typed((outcome(t.check_prerequisites), outcome(t.start, "http://localhost:3000", closes_at=CLOSES), sdk.forwards)) == (
        None,
        TunnelInfo(url="https://xyz.ngrok-free.app", local_origin="http://localhost:3000",
                   warmup_url="https://xyz.ngrok-free.app/.well-known/gherkai-tunnel-auth?gherkai_tunnel_token=" + "c" * 32,
                   closer=_A_CLOSER),
        [("http://localhost:3000", {"authtoken_from_env": True,
                                    "traffic_policy": _expected_policy("c" * 32, "d" * 32, "2026-11-20T10:05:00Z")})])


# ---------- 启动失败的说法（ADR 0035 决策 1「启动失败的说法按原因分」第 3、4 种） ----------

_ADDRESS_IN_USE_TEXT = (
    "隧道没有建成：这个 ngrok 账号上另一条在线的隧道占用了同一个地址（ERR_NGROK_334）。"
    "请等那条隧道下线之后再试；如果它属于另一个带 --expose-local 的 gherkai 运行，持有它的进程退出之后它就会下线。")
_RULE_LIMIT_DESC = ("Policy configuration has exceeded its rule per policy limit of 5. Please check "
                    "https://ngrok.com/features/traffic-policy to view your options or contact us at support@ngrok.com.")


@pytest.mark.parametrize("error, expected", [
    # 装置记录到的真实形态：三项参数，第三项是错误码；334 的说明里带换行
    (ValueError("failed to start listener",
                "The endpoint 'https://x.ngrok-free.dev' is already online. Either\n1. stop your existing endpoint first, or\n"
                "2. start both endpoints with `--pooling-enabled` to load balance between them.", "ERR_NGROK_334"),
     _ADDRESS_IN_USE_TEXT),
    (ValueError("failed to start listener", _RULE_LIMIT_DESC, "ERR_NGROK_2264"),
     f"隧道没有建成：{_RULE_LIMIT_DESC}（ERR_NGROK_2264）。"),
    (ValueError("failed to connect session", "line one\n  line two", "ERR_NGROK_105"),
     "隧道没有建成：line one line two（ERR_NGROK_105）。"),
    # 连不上隧道服务时的真实形态：两项参数、没有错误码
    (ValueError("failed to connect session", "tls handshake error"),
     "隧道没有建成：failed to connect session: tls handshake error。"),
    (ValueError("a", "b", "not a code"), "隧道没有建成：a: b: not a code。"),  # 第三项不是错误码：不按错误码分类
    (RuntimeError("x"), "隧道没有建成：x。"),
    (RuntimeError(), "隧道没有建成：RuntimeError。"),
    (TimeoutError("sdk's own timeout"), "隧道没有建成：sdk's own timeout。"),  # SDK 自己抛的 TimeoutError 不当作产品的时限
])
def test_start_failures_map_to_one_line_messages(error, expected):
    """说明压成一行；没有建成，没有要关闭的会话。"""
    sdk = _FakeSdk(forward_error=error)
    assert (outcome(_start, sdk), sdk.disconnects) == (Raised(TunnelError, expected), [])


def test_start_failure_message_masks_the_token_value(monkeypatch):
    monkeypatch.setenv("NGROK_AUTHTOKEN", "2xSeCrEtToKeN")
    sdk = _FakeSdk(forward_error=ValueError("failed to connect session", "token 2xSeCrEtToKeN is invalid", "ERR_NGROK_105"))
    assert outcome(_start, sdk) == Raised(TunnelError, "隧道没有建成：token *** is invalid（ERR_NGROK_105）。")


# ---------- 起隧道的时限与迟到的监听（ADR 0035 决策 1「起隧道的时限」） ----------

def test_start_timeout_default_is_twenty_seconds():
    """起隧道的时限缺省 20 秒：这个取值写在 ADR 0035 决策 1「起隧道的时限」里，用户文档也引用了它（「20 秒内没有连上隧道服务」）。
    其余用例只拿这个符号互相比较，取值变了只有这一条报出；改它时 ADR 与用户文档一并改。"""
    assert tunnel.START_TIMEOUT_S == 20.0


def test_start_gives_up_after_timeout_and_closes_the_listener_that_arrives_late():
    """`forward` 阻塞在一个 Event 上（释放解释器锁）：按时限放弃、给出超时那一句；随后放开，迟到建成的监听被关闭，只关闭一次。"""
    gate = threading.Event()
    sdk = _FakeSdk(forward_gate=gate)
    t0 = time.monotonic()
    got = outcome(_start, sdk, timeout_s=0.2)
    elapsed = time.monotonic() - t0
    assert 0.2 <= elapsed < 1.0
    assert (got, sdk.disconnects) == (Raised(TunnelError, "隧道没有建成：0.2 秒内没有连上隧道服务。请确认本机能访问外网后重新执行。"), [])
    gate.set()
    assert sdk.disconnect_returned.wait(1.0)
    time.sleep(0.05)  # 迟到的监听若被交出两次，第二次关闭在这段时间里到达
    assert sdk.disconnects == [PUBLIC_URL]


def test_start_writes_nothing_when_an_abandoned_forward_fails_or_its_late_listener_cannot_be_closed():
    """起隧道超时之后才失败的 `forward`，与超时之后才建成、关闭时 `disconnect` 抛错的监听，都不经线程的缺省异常处理写到标准错误：
    后台进程在回报之前不往标准错误写字。

    两条流要取到放弃之后线程里发生的事，所以从放弃到线程走完都在同一次 `call_exit` 之内；线程里没有处理的异常同样由它核出。"""
    failing_gate, closing_gate = threading.Event(), threading.Event()
    failing = _FakeSdk(forward_gate=failing_gate, forward_error=RuntimeError("late failure"))
    unclosable = _FakeSdk(forward_gate=closing_gate, disconnect_error=RuntimeError("disconnect failure"))

    def abandon_both():
        first = outcome(_start, failing, timeout_s=0.05)
        failing_gate.set()
        first_returned = failing.forward_returned.wait(1.0)
        second = outcome(_start, unclosable, timeout_s=0.05)
        closing_gate.set()
        second_closed = unclosable.disconnect_returned.wait(1.0)
        time.sleep(0.1)  # 让各线程都走完
        return first, first_returned, failing.disconnects, second, second_closed, unclosable.disconnects

    timed_out = Raised(TunnelError, "隧道没有建成：0.05 秒内没有连上隧道服务。请确认本机能访问外网后重新执行。")
    assert call_exit(abandon_both) == CallExit((timed_out, True, [], timed_out, True, [PUBLIC_URL]), "", "")


def test_start_interrupted_while_waiting_still_closes_the_listener_that_arrives_late():
    """起隧道等待期间被 Ctrl-C 打断（真实的 SIGINT 送到主线程）：KeyboardInterrupt 照常传出，之后才建成的监听被关闭，不留在宿主里
    无人关闭。"""
    gate = threading.Event()
    sdk = _FakeSdk(forward_gate=gate)
    main = threading.main_thread().ident
    assert threading.get_ident() == main  # SIGINT 只送到主线程

    def interrupt():
        sdk.forward_entered.wait(5.0)
        time.sleep(0.05)
        signal.pthread_kill(main, signal.SIGINT)

    threading.Thread(target=interrupt, daemon=True).start()
    with pytest.raises(KeyboardInterrupt):
        _start(sdk, timeout_s=5.0)
    gate.set()
    assert sdk.disconnect_returned.wait(1.0)
    assert sdk.disconnects == [PUBLIC_URL]


# 下面两条从起隧道与关闭会话共用的 `_call_with_timeout` 进入：起隧道把被调函数的异常译成 TunnelError，交给 on_late 的是关闭迟到监听的
# 函数、它自己吞下关闭时的一切异常，所以「原样重抛被调函数的异常」与「on_late 抛错时不写标准错误」从 `NgrokTunnel.start` 观察不到

def test_call_with_timeout_reraises_the_callees_error():
    late: list = []
    assert (outcome(tunnel._call_with_timeout, lambda: {}["k"], 1.0, on_late=late.append), late) == (Raised(KeyError, "'k'"), [])


def test_call_with_timeout_writes_nothing_when_on_late_raises():
    """迟到的结果交给的 on_late 抛错时，不经线程的缺省异常处理写到标准错误。

    两条流要取到放弃之后线程里发生的事，所以从放弃到线程走完都在同一次 `call_exit` 之内；线程里没有处理的异常同样由它核出。"""
    gate, late_raised = threading.Event(), threading.Event()

    def on_late(_v):
        late_raised.set()
        raise RuntimeError("on_late failure")

    def fn():
        gate.wait(5.0)
        return "v"

    def abandon():
        got = outcome(tunnel._call_with_timeout, fn, 0.05, on_late=on_late)
        gate.set()
        raised = late_raised.wait(1.0)
        time.sleep(0.1)  # 让线程走完
        return got, raised

    assert call_exit(abandon) == CallExit((Raised(tunnel._CallTimedOut, "0.05 秒内没有返回"), True), "", "")


# ---------- 关闭会话 ----------

def test_close_disconnects_once_and_later_calls_do_nothing():
    sdk = _FakeSdk()
    info = _start(sdk)
    info.close()
    info.close()
    assert sdk.disconnects == [PUBLIC_URL]


def test_close_swallows_disconnect_errors():
    sdk = _FakeSdk(disconnect_error=RuntimeError("boom"))
    info = _start(sdk)
    info.close()  # 不外抛
    info.close()
    assert sdk.disconnects == [PUBLIC_URL]


def _close_without_interrupt(info: TunnelInfo) -> None:
    """调 close()；KeyboardInterrupt 漏出来即判失败（否则它会中止整个测试会话）。"""
    try:
        info.close()
    except KeyboardInterrupt:
        pytest.fail("close() 把 KeyboardInterrupt 抛了出来")


def test_close_swallows_a_keyboard_interrupt_from_disconnect_and_does_nothing_afterwards():
    """关闭期间的任何异常都不外抛，含 KeyboardInterrupt（ADR 0035 决策 1）：之后再调不再动作。"""
    sdk = _FakeSdk(disconnect_error=KeyboardInterrupt())
    info = _start(sdk)
    _close_without_interrupt(info)
    _close_without_interrupt(info)
    assert sdk.disconnects == [PUBLIC_URL]


def test_close_interrupted_by_ctrl_c_while_waiting_returns_without_raising():
    """等待关闭期间主线程收到真实的 SIGINT（前台 run 在 atexit 里关闭会话时按 Ctrl-C）：close() 不外抛、随即返回，不等到关闭的时限。"""
    gate = threading.Event()
    sdk = _FakeSdk(disconnect_gate=gate)
    info = _start(sdk)
    main = threading.main_thread().ident
    assert threading.get_ident() == main  # SIGINT 只送到主线程

    def interrupt():
        sdk.disconnect_entered.wait(5.0)
        time.sleep(0.05)
        signal.pthread_kill(main, signal.SIGINT)

    threading.Thread(target=interrupt, daemon=True).start()
    t0 = time.monotonic()
    try:
        _close_without_interrupt(info)
    finally:
        gate.set()
    assert time.monotonic() - t0 < tunnel.CLOSE_TIMEOUT_S
    _close_without_interrupt(info)
    assert sdk.disconnects == [PUBLIC_URL]


def test_close_gives_up_when_disconnect_blocks(monkeypatch):
    monkeypatch.setattr(tunnel, "CLOSE_TIMEOUT_S", 0.2)
    gate = threading.Event()
    sdk = _FakeSdk(disconnect_gate=gate)
    info = _start(sdk)
    t0 = time.monotonic()
    info.close()
    elapsed = time.monotonic() - t0
    gate.set()
    assert 0.2 <= elapsed < 1.0
    assert sdk.disconnects == [PUBLIC_URL]


def test_a_second_close_waits_until_the_first_one_has_finished():
    """两个线程同时关闭：后来者在前一次关闭结束之前不返回，SDK 只被调用一次。"""
    gate = threading.Event()
    sdk = _FakeSdk(disconnect_gate=gate)
    info = _start(sdk)
    first, second = threading.Event(), threading.Event()
    threading.Thread(target=lambda: (info.close(), first.set()), daemon=True).start()
    assert sdk.disconnect_entered.wait(1.0)
    threading.Thread(target=lambda: (info.close(), second.set()), daemon=True).start()
    assert not second.wait(0.2)
    gate.set()
    assert first.wait(1.0) and second.wait(1.0)
    assert sdk.disconnect_returned.is_set() and sdk.disconnects == [PUBLIC_URL]


def test_a_second_close_interrupted_by_ctrl_c_while_waiting_for_the_first_returns_without_raising():
    """第一次关闭的 `disconnect` 阻塞着，主线程第二次关闭、在等前一次结束期间收到真实的 SIGINT：第二次调用不外抛、不再等就返回；
    第一次照常完成，SDK 只被调用一次。"""
    gate = threading.Event()
    sdk = _FakeSdk(disconnect_gate=gate)
    info = _start(sdk)
    main = threading.main_thread().ident
    assert threading.get_ident() == main  # SIGINT 只送到主线程
    first = threading.Event()
    threading.Thread(target=lambda: (info.close(), first.set()), daemon=True).start()
    assert sdk.disconnect_entered.wait(1.0)

    def interrupt():
        time.sleep(0.1)  # 让主线程进入等待
        signal.pthread_kill(main, signal.SIGINT)

    threading.Thread(target=interrupt, daemon=True).start()
    t0 = time.monotonic()
    try:
        _close_without_interrupt(info)
        assert not first.is_set()  # 第二次调用没有等到第一次结束就返回了
        assert time.monotonic() - t0 < tunnel.CLOSE_TIMEOUT_S
    finally:
        gate.set()
    assert first.wait(1.0)
    assert sdk.disconnect_returned.is_set() and sdk.disconnects == [PUBLIC_URL]
    _close_without_interrupt(info)
    assert sdk.disconnects == [PUBLIC_URL]


def test_tunnel_info_holds_the_listener_object():
    """返回的隧道事实持有 SDK 给出的监听对象（ADR 0035 决策 1）：不依赖「监听对象被回收之后隧道仍在线」。"""
    sdk = _FakeSdk()
    info = _start(sdk)
    [ref] = sdk.listener_refs
    gc.collect()
    assert ref() is not None
    del info
    gc.collect()
    assert ref() is None  # 只有隧道事实持有它


# ---------- 前置检查与导入 SDK（ADR 0035 决策 1「前置条件」） ----------

_NOT_INSTALLED_TEXT = ("--expose-local 要用的隧道组件没有安装。请在安装 gherkai 时加上 tunnel 组件后重新执行，"
                       "例如 uv tool install 'gherkai[local,tunnel]'（已经装了别的组件的，要一并列出）。")
_NO_TOKEN_TEXT = ("--expose-local 需要 ngrok 的令牌，但环境变量 NGROK_AUTHTOKEN 没有设置。"
                  "请在 ngrok 控制台取得令牌，设置 NGROK_AUTHTOKEN 后重新执行。")


def _raising(e: BaseException):
    def load():
        raise e
    return load


@pytest.mark.parametrize("error, expected", [
    (ModuleNotFoundError("No module named 'ngrok'", name="ngrok"), _NOT_INSTALLED_TEXT),
    (ModuleNotFoundError("No module named 'ngrok.ngrok'", name="ngrok.ngrok"),
     "--expose-local 要用的隧道组件已经安装，但无法加载：No module named 'ngrok.ngrok'。请重新安装带 tunnel 组件的 gherkai 后重新执行。"),
    (ImportError("dlopen failed: symbol not found"),
     "--expose-local 要用的隧道组件已经安装，但无法加载：dlopen failed: symbol not found。请重新安装带 tunnel 组件的 gherkai 后重新执行。"),
    (OSError("cannot map file"),
     "--expose-local 要用的隧道组件已经安装，但无法加载：cannot map file。请重新安装带 tunnel 组件的 gherkai 后重新执行。"),
    (RuntimeError("native runtime failed to initialize"),
     "--expose-local 要用的隧道组件已经安装，但无法加载：native runtime failed to initialize。请重新安装带 tunnel 组件的 gherkai 后重新执行。"),
    (SyntaxError("invalid syntax"),
     "--expose-local 要用的隧道组件已经安装，但无法加载：invalid syntax。请重新安装带 tunnel 组件的 gherkai 后重新执行。"),
])
def test_sdk_load_failures_are_told_apart_by_exception_type(monkeypatch, error, expected):
    """「没有装」与「装了但无法加载」只按异常类型分；前置检查与起隧道经同一处导入，给出同一句。"""
    monkeypatch.setenv("NGROK_AUTHTOKEN", "tok")
    pre = outcome(NgrokTunnel(load_sdk=_raising(error)).check_prerequisites)
    st = outcome(NgrokTunnel(load_sdk=_raising(error)).start, "http://localhost:3000", closes_at=CLOSES)
    assert (pre, st) == (Raised(TunnelError, expected), Raised(TunnelError, expected))


@pytest.mark.parametrize("value", [None, "", "   "])
def test_missing_or_empty_token_is_rejected_after_the_sdk_loads(monkeypatch, value):
    if value is not None:
        monkeypatch.setenv("NGROK_AUTHTOKEN", value)
    loads: list[int] = []

    def load():
        loads.append(1)
        return _FakeSdk()

    assert (outcome(NgrokTunnel(load_sdk=load).check_prerequisites), loads) == (Raised(TunnelError, _NO_TOKEN_TEXT), [1])


def test_prerequisites_pass_with_sdk_and_token_without_touching_the_network(monkeypatch):
    monkeypatch.setenv("NGROK_AUTHTOKEN", "tok")
    sdk = _FakeSdk()
    assert (outcome(NgrokTunnel(load_sdk=lambda: sdk).check_prerequisites), sdk.forwards, sdk.disconnects) == (None, [], [])


_SDK_FAMILIES = ("ngrok", "muxado", "rustls", "tokio")


def test_loading_the_sdk_silences_every_log_family_of_its_native_library(monkeypatch):
    """SDK 原生库的日志经桥接落在 `ngrok`、`muxado`、`rustls`、`tokio` 几族 logger 上：导入之后各族都接空处理器、不向上传播，警告不写
    标准错误（后台进程在回报之前不往标准错误写字，ADR 0035 决策 3「输出」）。

    导入两次与各族发出的警告都在同一次 `call_exit` 之内：它照没有配置 logging 的进程执行，logging 用缺省处理器把警告写到标准错误，
    对照组的那一条因此真的写了出来，说明这条用例看得见漏网的警告。各族在导入之前没有处理器、向上传播。"""
    for name in _SDK_FAMILIES:
        logger = logging.getLogger(name)
        monkeypatch.setattr(logger, "handlers", [])
        monkeypatch.setattr(logger, "propagate", True)
    monkeypatch.setenv("NGROK_AUTHTOKEN", "tok")
    t = NgrokTunnel(load_sdk=lambda: _FakeSdk())

    def load_twice_then_warn():
        t.check_prerequisites()
        t.check_prerequisites()
        for name in ("ngrok.tunnel_ext", "muxado.heartbeat", "rustls.client", "tokio.runtime"):
            logging.getLogger(name).warning(f"{name}: simulated warning")
        logging.getLogger("gherkai-test-control").warning("control")

    assert call_exit(load_twice_then_warn) == CallExit(None, "", "control\n")
    # 重复导入不叠加处理器
    assert [(logging.getLogger(name).propagate, [type(h) for h in logging.getLogger(name).handlers]) for name in _SDK_FAMILIES] == [
        (False, [logging.NullHandler])] * 4


def test_importing_the_tunnel_module_does_not_import_the_sdk(tmp_path):
    """顶层不导入 SDK（ADR 0037 决策 2c）：CLI 建解析器时就导入本模块。同一进程里别的用例可能已导入 SDK，所以在子进程里看。"""
    code = ("import sys\n"
            "import gherkai_runtime.tunnel as t\n"
            "t.make_tunnel('ngrok')\n"
            "t.normalize_origin('http://localhost:3000')\n"
            "print('ngrok' in sys.modules)\n")
    assert process_exit([sys.executable, "-c", code], cwd=tmp_path, env=dict(os.environ), timeout=60) == WorkerExit(0, "False\n", "")


def test_installed_sdk_has_the_functions_the_tunnel_calls():
    """装了 SDK 时，真实模块上有本模块调用的两个函数（只看属性在不在，不调用、不联网）。绕开自动夹具：直接导入。"""
    sdk = pytest.importorskip("ngrok")
    assert hasattr(sdk, "forward") and hasattr(sdk, "disconnect")


def test_make_tunnel_unknown_provider():
    assert outcome(make_tunnel, "nope") == Raised(TunnelError, "未知隧道 provider：'nope'（可用：['ngrok']）")
