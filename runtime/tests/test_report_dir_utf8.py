"""本机后端报告目录的路径能否按 UTF-8 编码（`compose.report_dir_not_utf8`，ADR 0030 决定四「报告目录的路径能按 UTF-8 编码」条）。

路径里有不是 UTF-8 的字节时，解释器按 surrogateescape 解码，字符串里带孤立的代理码元；这里直接构造这样的字符串。解释器怎样解码命令行
参数属于 mock 之外的行为，由 cli/tests/test_report_dir_length_commands.py 里传字节 argv 的真实进程用例覆盖。"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from gherkai_runtime import compose


def test_a_path_with_a_non_utf8_byte_is_refused_and_hanzi_are_not(tmp_path):
    bad = tmp_path.resolve() / "\udcff" / "reports"
    assert compose.report_dir_not_utf8(bad) == compose.ReportDirNotUtf8(str(bad))
    assert compose.report_dir_not_utf8(str(bad)) == compose.ReportDirNotUtf8(str(bad))
    assert os.fsencode(compose.report_dir_not_utf8(bad).path) == os.fsencode(str(tmp_path.resolve())) + b"/\xff/reports"
    assert compose.report_dir_not_utf8(tmp_path.resolve() / ("汉" * 100) / "reports") is None
    assert compose.report_dir_not_utf8(tmp_path.resolve() / "plain reports") is None


def test_the_check_only_looks_at_the_string(tmp_path, monkeypatch):
    """只看字符串：检查期间碰文件系统即失败，检查之后什么都没有建。"""
    def touched(*a, **kw):
        raise AssertionError("这一项不碰文件系统")

    for name in ("open", "lstat", "stat", "mkdir", "listdir", "scandir"):
        monkeypatch.setattr(os, name, touched)
    assert compose.report_dir_not_utf8(tmp_path / "\udcff" / "reports") is not None
    assert compose.report_dir_not_utf8(tmp_path / "reports") is None
    monkeypatch.undo()
    assert os.listdir(tmp_path) == []


@pytest.mark.parametrize("over_the_limit", [False, True], ids=["within-the-limit", "over-the-limit"])
def test_the_length_check_and_this_one_do_not_raise_on_each_other(tmp_path, over_the_limit):
    """两项检查互不依赖：长度检查按文件系统编码计、遇到代理码元不抛错（总长没超时还会对路径逐层打开与查名字，得到的是「不存在」一类的
    回答），这一项照常判为不合；总长超了时两项各自给出自己的结论。"""
    path = tmp_path.resolve() / "\udcff" / "reports"
    if over_the_limit:
        path = path / ("d" * 200) / ("e" * 200)
        assert len(os.fsencode(str(path))) > compose.REPORT_DIR_MAX_BYTES
    too_long = compose.report_dir_too_long(path)
    if over_the_limit:
        assert isinstance(too_long, compose.ReportDirPathTooLong) and too_long.path == str(path)
    else:
        assert too_long is None
    assert compose.report_dir_not_utf8(path) == compose.ReportDirNotUtf8(str(path))
    assert os.listdir(tmp_path) == []
