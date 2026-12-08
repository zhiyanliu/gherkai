"""隧道会话预热（ADR 0051 决策 13）：worker 在第一个 scenario 之前对预热地址导航一次换到会话 cookie，并按页面的可见结果归因。

三种可见结果、三端同一条判据（桌面读响应状态与 document.title，设备在控件树里找正文标记）：
- READY：就绪；
- DENIED（预热页面脚本向校验路径请求得到 401）或 AUTH REQUIRED（令牌错，预热路径直接 401 页）：确定性拒绝，`precheck_failed`，不重试；
  两种拒绝成因不同、各给一句消息（令牌被拒提示核对隧道配置，会话 cookie 未通过校验提示检查隧道与浏览器的 cookie 支持）；
- ERROR（脚本请求失败）或预算内没有任何标记、导航本身抛出：原地重导航有界重试，耗尽后 `engine_error`。
两者都不归 `network_error`（ADR 0028 的分类红线：鉴权失败与拿不准的失败不得归瞬时网络故障），一律经 scope_done{status, errorType}
传递（ADR 0051 决策 4）——所以本模块把导航异常吞在自己的重试里、绝不向上抛，外层的建连重试域看不到它。
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Callable

from gherkai_worker_novaact.lib.constants import (
    WARMUP_ATTEMPTS,
    WARMUP_AUTH_REQUIRED_MESSAGE,
    WARMUP_DENIED_MESSAGE,
    WARMUP_ERROR_MESSAGE,
    WARMUP_MARKER_WAIT_S,
    WARMUP_NAV_TIMEOUT_MS,
    WARMUP_TITLES,
)
from gherkai_worker_novaact.lib.redact import redact_secrets

_TERMINAL_TITLES = frozenset(WARMUP_TITLES.values())


@dataclass(frozen=True)
class WarmupFailure:
    error_type: str  # precheck_failed / engine_error
    message: str


class WarmupStopped(Exception):
    """预热期间收到停止信号（ADR 0024 flag-only 协作停）：调用方按停止路径收尾，不算失败、不发 scope_done。"""


# 一行化规则（ADR 0042 决策一「一行化规则」）：空白字符集 W 与四步的次序都与 run_scope.py 的 `_one_line` 及 Midscene worker 的一行化
# 实现相同；这里只有首个非空行一种取法，封顶是嵌进预热失败消息的原因的 200 个码点。行与空白都不用语言缺省，理由见 run_scope.py 的 `_ONE_LINE_W`。
_ONE_LINE_W = r"[\x09-\x0d\x1c-\x20\x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]"
_ONE_LINE_BREAK = re.compile(r"\r\n|\r|\n")
_ONE_LINE_W_RUN = re.compile(_ONE_LINE_W + "+")
_ONE_LINE_W_ONLY = re.compile(_ONE_LINE_W + "*")


def _one_line(text: object, limit: int = 200) -> str:
    """异常或多行文本 → 一行有界原因：先对整段原文脱敏，分行只认 CR、LF 与 CRLF，取首个含 W 以外字符的行，W 的连续段折成一个空格、
    只去首尾的空格，再按码点取前 `limit` 个，截断恰在词间空格之后时去掉末尾的空格。"""
    raw = redact_secrets(str(text))  # 脱敏在分行、折叠与截断之前，理由见 run_scope.py 的 `_one_line`（ADR 0042 决策一「一行化规则」第 1 步）
    first = next((ln for ln in _ONE_LINE_BREAK.split(raw) if not _ONE_LINE_W_ONLY.fullmatch(ln)), "")
    first = _ONE_LINE_W_RUN.sub(" ", first).strip(" ")[:limit]
    return first[:-1] if first.endswith(" ") else first


def warmup_session(page, url: str, *, log: Callable[[str], None], sleep=time.sleep, monotonic=time.monotonic,
                   stop: Callable[[], bool] = lambda: False) -> WarmupFailure | None:
    """对 `page` 导航预热地址、等页面标题落成四个标记之一；返回 None 表示就绪，否则返回归因与产品语言的消息。
    `page` 是 Playwright 同步 Page（Nova SDK 的 nova.page）。`stop` 是停止信号的判据（调用方传 `_stop.is_set`）、`sleep` 传
    `_stop.wait`：退避与等标记都能被停止信号唤醒，收到信号即抛 WarmupStopped——预热最坏要一两分钟，不能让 SIGTERM 等满它再撞 SIGKILL。"""
    last = "没有拿到预热页面"
    for attempt in range(WARMUP_ATTEMPTS):
        if stop():
            raise WarmupStopped()
        if attempt:
            sleep(min(2.0 * attempt, 5.0))
            if stop():
                raise WarmupStopped()
        try:
            resp = page.goto(url, wait_until="domcontentloaded", timeout=WARMUP_NAV_TIMEOUT_MS)
        except Exception as e:  # noqa: BLE001  导航失败（含网络类异常）走 ERROR 路线：有界重试、不向上抛、不进建连重试域
            last = f"预热导航失败：{_one_line(e)}"
            log(f"worker: tunnel warmup navigation failed (attempt {attempt + 1}): {last}")
            continue
        status = None
        try:
            status = resp.status if resp is not None else None
        except Exception:  # noqa: BLE001
            status = None
        if status == 401:  # 令牌错：预热路径直接 401 页（AUTH REQUIRED）
            return WarmupFailure("precheck_failed", WARMUP_AUTH_REQUIRED_MESSAGE)
        title = _wait_for_marker(page, sleep=sleep, monotonic=monotonic, stop=stop)
        if title == WARMUP_TITLES["ready"]:
            _leave_warmup_page(page, log)
            return None
        if title == WARMUP_TITLES["auth_required"]:
            return WarmupFailure("precheck_failed", WARMUP_AUTH_REQUIRED_MESSAGE)
        if title == WARMUP_TITLES["denied"]:  # 预热页已下发 cookie、校验请求仍被拒：浏览器没有保存或没有带上它，或隧道在预热期间重建
            return WarmupFailure("precheck_failed", WARMUP_DENIED_MESSAGE)
        last = (f"预热页面标记为 {title}" if title == WARMUP_TITLES["error"]
                else f"预热页面在 {WARMUP_MARKER_WAIT_S:g} 秒内没有给出任何标记（响应状态 {status if status is not None else '未知'}，页面标题 {title or '空'}）")
        log(f"worker: tunnel warmup not ready (attempt {attempt + 1}): {last}")
    return WarmupFailure("engine_error", WARMUP_ERROR_MESSAGE.format(attempts=WARMUP_ATTEMPTS, reason=last))


def _leave_warmup_page(page, log: Callable[[str], None]) -> None:
    """就绪后离开预热页到 about:blank：令牌不留在当前文档地址（Nova Act 每步规划请求带当前地址、确定性 step 能读 page.url）。
    离开失败只记日志、不影响判定：会话已换到 cookie，代价只是令牌可能留在当前地址（ADR 0051 决策 13）。"""
    try:
        page.goto("about:blank")
    except Exception as e:  # noqa: BLE001
        log(f"worker: tunnel warmup page could not be left: {_one_line(e)}")


def _wait_for_marker(page, *, sleep, monotonic, stop) -> str | None:
    deadline = monotonic() + WARMUP_MARKER_WAIT_S
    title: str | None = None
    while True:
        try:
            title = page.title()
        except Exception:  # noqa: BLE001
            title = None
        if title in _TERMINAL_TITLES:
            return title
        if monotonic() >= deadline:
            return title
        if stop():
            raise WarmupStopped()
        sleep(0.25)
