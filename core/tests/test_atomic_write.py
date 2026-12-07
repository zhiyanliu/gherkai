"""共享原子落盘助手（`gherkai_core.adapters._atomic`）的通用性质：并发读者只看到完整内容、权限按声明、失败不留 tmp。

三个 local adapter（RunStore 控制面 / ResultStore 数据面 / ReportStore 报告面）共用它，故原子性与权限在此
统一锁定一次；各 adapter 自己的用例只覆盖自己的落点与内容。文本面（index.html）与 JSON 面都要覆盖——只验
`json.loads` 失败会漏掉 HTML 那一半（HTML 读者靠「非空且以 </html> 收尾」判完整）。

真起子进程读、不 mock（绿≠对：进程间文件可见性是 mock 之外的真实行为）。
"""
from __future__ import annotations

import errno
import os
import re
import sys
from pathlib import Path

import pytest

from gherkai_core.adapters._atomic import atomic_write_json, atomic_write_text

# 整份出口的共用辅助在 cli/tests（与 _doc_rules.py 同样经 sys.path 复用）
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli" / "tests"))
from _exits import Dir, File, Raised, json_doc, matching, matching_text, outcome, running_process, tree, typed  # noqa: E402

_HTML_READER = r"""
import json, sys, pathlib
p = pathlib.Path(sys.argv[1]); stop = pathlib.Path(sys.argv[2])
reads = empty = truncated = 0
while not stop.exists():
    try:
        raw = p.read_text(encoding="utf-8")
    except FileNotFoundError:
        continue
    reads += 1
    if raw == "":
        empty += 1
    elif not raw.endswith("</html>"):
        truncated += 1
print(json.dumps({"reads": reads, "empty": empty, "truncated": truncated}))
"""


def _page(tick: int) -> str:
    """报告 index.html 量级（几十 KB）的页面：内容长度随 tick 变，防「两次写恰好等长」掩盖撕裂。"""
    rows = "".join(f"<li>run {tick} · 第 {i} 行 · {'产物 ' * 10}</li>" for i in range(400 + tick % 7))
    return f"<!doctype html><html><body><ul>{rows}</ul></body></html>"


def test_concurrent_reader_never_sees_empty_or_truncated_text(tmp_path):
    path = tmp_path / "index.html"
    atomic_write_text(path, _page(0))  # 先落一份，让读者从第一拍就有文件可读
    assert path.stat().st_size > 20_000, path.stat().st_size  # 够大才有撞窗机会（否则用例无判别力）
    stop = tmp_path / "stop"
    with running_process([sys.executable, "-c", _HTML_READER, str(path), str(stop)]) as reader:
        for tick in range(1, 300):
            atomic_write_text(path, _page(tick))
        stop.touch()
        got = reader.wait(timeout=30)
    assert typed((got.code, json_doc(got.out), got.err)) == (0, {
        "reads": matching("<至少 10 次>", lambda n: type(n) is int and n >= 10),  # 读者确实在写的期间反复读到了（否则本用例空转）
        "empty": 0,       # truncate 窗口：write_text 写法在此处会计出非 0
        "truncated": 0,   # 写了一半的页面
    }, "")
    # 落下的是最后一次写的完整页面，目录里没有留下 tmp
    assert tree(tmp_path) == {".": Dir(), "index.html": File(_page(299).encode("utf-8")), "stop": File(b"")}


def test_json_round_trip_and_default_mode_readable_by_others(tmp_path):
    """默认权限给 group/other 读：判定真值与报告产物的消费者是 CI/人/静态 server，
    而 tmp 文件本身是 0600——不显式 chmod 就会静默变 owner-only。"""
    path = tmp_path / "manifest.json"
    atomic_write_json(path, {"schema_version": 1, "中文": ["a", 2]})
    # indent=2 与 ensure_ascii=False，与全仓落盘口径一致；目录里只有目标文件，没有留下 tmp
    assert tree(tmp_path) == {
        ".": Dir(),
        "manifest.json": File(('{\n'
                               '  "schema_version": 1,\n'
                               '  "中文": [\n'
                               '    "a",\n'
                               '    2\n'
                               '  ]\n'
                               '}').encode("utf-8")),
    }
    assert path.stat().st_mode & 0o777 == 0o644, oct(path.stat().st_mode & 0o777)


def test_mode_can_be_narrowed(tmp_path):
    """控制面（run_meta/run_state）要 0600：调用方声明的 mode 必须被照落，别被默认值顶掉。"""
    path = tmp_path / "run_state.json"
    atomic_write_json(path, {"run_id": "r1"}, mode=0o600)
    assert path.stat().st_mode & 0o777 == 0o600, oct(path.stat().st_mode & 0o777)


def test_target_name_at_name_max_still_writable(tmp_path):
    """目标名顶到文件名长度上限时也要写得进：tmp 名不许比目标名长出一截。

    这是通用防护：现在三面的落点名都远短于上限（判定明细的文件名只由保存的标识构成）。守的是原子写不比非原子写更早失败：tmp 名若
    在完整目标名后再接随机段与后缀，「非原子写时写得进」的落点会在建 tmp 时就 ENAMETOOLONG。保存明细在这里失败时这个 job 这次不写
    终态，本机重试用尽之后停掉全部 worker 并重抛（ADR 0030 决定三「保存明细失败」条与「回调异常的停机止血」）。
    """
    name_max = os.pathconf(str(tmp_path), "PC_NAME_MAX")
    path = tmp_path / ("x" * (name_max - len(".json")) + ".json")
    assert len(path.name) == name_max, len(path.name)
    atomic_write_json(path, {"scope_id": "顶到上限的落点名"})
    assert tree(tmp_path) == {".": Dir(), path.name: File('{\n  "scope_id": "顶到上限的落点名"\n}'.encode("utf-8"))}


def test_failed_replace_leaves_no_tmp_behind(tmp_path):
    """写失败（这里让目标是个目录，os.replace 必然失败）时 tmp 要清掉、异常照常冒泡——不留残骸给 glob 到。"""
    target = tmp_path / "occupied"
    target.mkdir()
    # 异常的整句里有 tmp 文件名，其中 8 个字符是 mkstemp 随机取的、用例固定不了：只这一段按要素比
    assert typed(outcome(atomic_write_text, target, "x")) == Raised(IsADirectoryError, matching_text(
        re.escape(f"[Errno {errno.EISDIR}] {os.strerror(errno.EISDIR)}: '{target}.")
        + "[a-z0-9_]{8}" + re.escape(f".tmp' -> '{target}'")))
    assert tree(tmp_path) == {".": Dir(), "occupied": Dir()}


@pytest.mark.parametrize("step", ["mkstemp", "replace"])
@pytest.mark.parametrize("gone", [True, False], ids=["directory-gone", "directory-still-there"])
def test_einval_from_a_directory_being_removed_reads_as_not_found(step, gone, tmp_path, monkeypatch):
    """所在的目录正被删去时，建临时文件或改名得到的可能是 EINVAL 而不是「不存在」（macOS 的 APFS，见 `hit_vanished_dir`）。目录已不在
    的，原子写以「不存在」报出；目录还在的，EINVAL 原样抛出、不吞成「不存在」。注入只换出错的那一步：按 gone 先真的删去目录，再以
    EINVAL 失败。"""
    import shutil
    import tempfile

    directory = tmp_path / "run"
    directory.mkdir()

    def fail(*args, **kwargs):
        if gone:
            shutil.rmtree(directory)
        raise OSError(errno.EINVAL, os.strerror(errno.EINVAL))

    monkeypatch.setattr(tempfile if step == "mkstemp" else os, step, fail)
    got = outcome(atomic_write_text, directory / "run_state.json", "x")
    einval = Raised(OSError, f"[Errno {errno.EINVAL}] {os.strerror(errno.EINVAL)}")
    if gone:
        assert (got, Raised.of(got.error.__cause__)) == (
            Raised(FileNotFoundError, f"[Errno {errno.ENOENT}] {os.strerror(errno.ENOENT)}: '{directory / 'run_state.json'}'"),
            einval)
        assert tree(tmp_path) == {".": Dir()}
    else:
        assert got == einval
        assert tree(directory) == {".": Dir()}  # 临时文件已清掉
