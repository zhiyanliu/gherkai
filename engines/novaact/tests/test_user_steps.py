"""使用方 steps 目录加载单测（ADR 0037 决策 4，Nova 侧）。

护住四条不变量（各自对应一个真实会静默出错的场景）：
- **排序递归加载 + 注册进同一张表**：注册顺序可复现 → ADR 0022/0036 的 conflict 清单可复现。
- **排除 `_` 开头的文件或目录 / `test_*`**：前者是供其它 step 文件 import 的辅助模块（`_helpers.py`、
  `_pages/` 整目录同性质）、后者是使用方自己的测试，误当 step 文件加载会把它们的顶层副作用/依赖拖进 worker。
- **fail-loud**：语法错/导入错/目录不存在都必须响亮失败——静默跳过等于把确定性 step 换成 AI catch-all、
  run 可能假「通过」（本项目最忌的静默降级）。
- **steps 根不入 `sys.path`**：否则使用方一个 `json.py` 就遮蔽标准库、症状离原因极远。

末尾的真子进程测试跨了「进程 + argv + env」这条边（`-m gherkai_worker_novaact --capabilities` 自述对象里的
`deterministic_steps` 清单、非 0 退出码、诊断行有无），in-process 断言覆盖不到。
"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

from gherkai_worker_novaact import deterministic as d
from gherkai_worker_novaact.user_steps import (
    EX_STEPS_LOAD,
    UserStepsError,
    load_user_steps,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "cli" / "tests"))
from _exits import WorkerExit, json_lines, novaact_worker_exit, worker_env  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate():
    """注册表 snapshot/restore + 清掉本测试塞进 sys.modules 的合成模块（跨文件顺序性假绿/假红的防线）。"""
    saved = list(d._REGISTRY)
    yield
    d._REGISTRY[:] = saved
    for name in [n for n in sys.modules if n == "gherkai_user_steps" or n.startswith("gherkai_user_steps.")]:
        del sys.modules[name]


def _step_file(path, pattern: str) -> None:
    """写一个最小 step 文件：顶层 @deterministic 注册（与使用方真实写法逐字一致）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "from gherkai_worker_novaact.deterministic import deterministic\n"
        f"@deterministic({pattern!r}, description='d', example='e')\n"
        "def h(ctx):\n"
        "    pass\n",
        encoding="utf-8",
    )


# ---- (a) 递归 + 排序 + 真注册 ----
def test_loads_recursively_in_sorted_order_and_registers(tmp_path):
    _step_file(tmp_path / "b_second.py", "P-b")
    _step_file(tmp_path / "a_first.py", "P-a")
    _step_file(tmp_path / "sub" / "nested.py", "P-nested")

    before = len(d._REGISTRY)
    loaded = load_user_steps(str(tmp_path))

    assert [f.name for f in loaded] == ["a_first.py", "b_second.py", "nested.py"]  # 排序（子目录名 'sub' 在后）
    added = [e.raw for e in d._REGISTRY[before:]]
    assert added == ["P-a", "P-b", "P-nested"]  # 注册进同一张表、顺序即加载顺序
    # 自述入口看到的即这张表（ADR 0036 真值单一）
    assert "P-nested" in [e["pattern"] for e in d.list_registry()]


def test_same_basename_in_different_dirs_both_load(tmp_path):
    """不同子目录的同名文件都要加载（合成模块名用相对路径、不是 basename，否则后者覆盖前者）。"""
    _step_file(tmp_path / "a" / "login.py", "P-a-login")
    _step_file(tmp_path / "b" / "login.py", "P-b-login")
    before = len(d._REGISTRY)
    load_user_steps(str(tmp_path))
    assert sorted(e.raw for e in d._REGISTRY[before:]) == ["P-a-login", "P-b-login"]


def test_symlink_to_file_loads_its_target(tmp_path):
    """指向文件的符号链接按其目标加载，目标在 steps 根之外也一样。Midscene 侧同一条规则：只在一侧收，
    同一份 steps/ 就会在另一个引擎上静默落回 AI。"""
    steps = tmp_path / "steps"
    steps.mkdir()
    _step_file(tmp_path / "shared" / "login.py", "P-linked")
    (steps / "login.py").symlink_to(tmp_path / "shared" / "login.py")

    before = len(d._REGISTRY)
    loaded = load_user_steps(str(steps))

    assert [f.name for f in loaded] == ["login.py"]
    assert [e.raw for e in d._REGISTRY[before:]] == ["P-linked"]


def test_symlink_to_dir_with_step_name_fails_loud(tmp_path):
    """名字像 step 文件却指向目录的符号链接：`rglob` 照样收进来、加载时报错。Midscene 侧同样报错，
    两侧都起不来，不会一侧静默跳过。"""
    steps = tmp_path / "steps"
    steps.mkdir()
    _step_file(tmp_path / "shared" / "inner.py", "P-inner")
    (steps / "odd.py").symlink_to(tmp_path / "shared", target_is_directory=True)

    with pytest.raises(UserStepsError) as ei:
        load_user_steps(str(steps))
    assert "odd.py" in str(ei.value)


# ---- (b) 排除规则 ----
def test_excludes_underscore_and_test_prefixed_files(tmp_path):
    _step_file(tmp_path / "real.py", "P-real")
    _step_file(tmp_path / "_helpers.py", "P-helper")
    _step_file(tmp_path / "test_real.py", "P-test")
    _step_file(tmp_path / "sub" / "_also_skipped.py", "P-sub-helper")

    before = len(d._REGISTRY)
    loaded = load_user_steps(str(tmp_path))

    assert [f.name for f in loaded] == ["real.py"]
    assert [e.raw for e in d._REGISTRY[before:]] == ["P-real"]


def test_excludes_files_under_underscore_dirs(tmp_path):
    """`_` 开头的**目录**整棵排除：段名判定（不只 basename），否则 `_pages/selectors.py` 会被当 step 文件加载。"""
    _step_file(tmp_path / "real.py", "P-real")
    _step_file(tmp_path / "_pages" / "selectors.py", "P-page-object")
    _step_file(tmp_path / "_pages" / "deep" / "more.py", "P-page-deep")
    _step_file(tmp_path / "sub" / "_fixtures" / "data.py", "P-sub-fixture")

    before = len(d._REGISTRY)
    loaded = load_user_steps(str(tmp_path))

    assert [f.name for f in loaded] == ["real.py"]
    assert [e.raw for e in d._REGISTRY[before:]] == ["P-real"]


def test_underscore_dir_still_importable_relatively(tmp_path):
    """`_pages/` 这类辅助目录同样只是不被自动加载，仍可被 step 文件相对 import（排除它的**用途**）。"""
    (tmp_path / "_pages").mkdir()
    (tmp_path / "_pages" / "selectors.py").write_text("PATTERN = 'P-from-page-object'\n", encoding="utf-8")
    (tmp_path / "uses_page_object.py").write_text(
        "from gherkai_worker_novaact.deterministic import deterministic\n"
        "from ._pages import selectors\n"
        "@deterministic(selectors.PATTERN, description='d', example='e')\n"
        "def h(ctx):\n"
        "    pass\n",
        encoding="utf-8",
    )
    before = len(d._REGISTRY)
    load_user_steps(str(tmp_path))
    assert [e.raw for e in d._REGISTRY[before:]] == ["P-from-page-object"]


def test_underscore_helper_still_importable_relatively(tmp_path):
    """`_*` 只是不被**自动加载**，仍可被 step 文件相对 import（这正是它被排除的用途）。"""
    (tmp_path / "_shared.py").write_text("PATTERN = 'P-from-helper'\n", encoding="utf-8")
    (tmp_path / "uses_helper.py").write_text(
        "from gherkai_worker_novaact.deterministic import deterministic\n"
        "from . import _shared\n"
        "@deterministic(_shared.PATTERN, description='d', example='e')\n"
        "def h(ctx):\n"
        "    pass\n",
        encoding="utf-8",
    )
    before = len(d._REGISTRY)
    load_user_steps(str(tmp_path))
    assert [e.raw for e in d._REGISTRY[before:]] == ["P-from-helper"]


# ---- (c) fail-loud ----
def test_syntax_error_fails_loud_naming_the_file(tmp_path):
    (tmp_path / "broken.py").write_text("def h(:\n", encoding="utf-8")
    with pytest.raises(UserStepsError) as ei:
        load_user_steps(str(tmp_path))
    assert "broken.py" in str(ei.value) and "SyntaxError" in str(ei.value)


def test_import_error_fails_loud_naming_the_file(tmp_path):
    (tmp_path / "bad_import.py").write_text("import definitely_not_a_real_module_xyz\n", encoding="utf-8")
    with pytest.raises(UserStepsError) as ei:
        load_user_steps(str(tmp_path))
    assert "bad_import.py" in str(ei.value) and "ModuleNotFoundError" in str(ei.value)


def test_broken_file_does_not_leave_half_module_in_sys_modules(tmp_path):
    (tmp_path / "broken.py").write_text("raise RuntimeError('boom')\n", encoding="utf-8")
    with pytest.raises(UserStepsError):
        load_user_steps(str(tmp_path))
    assert "gherkai_user_steps.broken" not in sys.modules  # 半成品模块不留在表里骗后续 import


def test_missing_dir_fails_loud(tmp_path):
    """给了目录但不存在就是配置错，不是「没定制」——必须响亮（否则确定性 step 全静默变 AI）。"""
    with pytest.raises(UserStepsError) as ei:
        load_user_steps(str(tmp_path / "nope"))
    assert "nope" in str(ei.value)


def test_file_instead_of_dir_fails_loud(tmp_path):
    f = tmp_path / "steps.py"
    f.write_text("", encoding="utf-8")
    with pytest.raises(UserStepsError):
        load_user_steps(str(f))


@pytest.mark.parametrize("root", [None, "", "   "])
def test_unset_env_is_noop(root):
    before = list(d._REGISTRY)
    assert load_user_steps(root) == []
    assert list(d._REGISTRY) == before


# ---- (d) steps 根不入 sys.path ----
def test_steps_root_not_added_to_sys_path(tmp_path):
    _step_file(tmp_path / "real.py", "P-real")
    before = list(sys.path)
    load_user_steps(str(tmp_path))
    assert list(sys.path) == before
    assert str(tmp_path) not in sys.path and str(tmp_path.resolve()) not in sys.path


def test_step_file_named_like_stdlib_does_not_shadow(tmp_path):
    """使用方叫 `json.py` 也不能遮蔽标准库（根不入 sys.path 的实际后果，而非仅断言 sys.path 列表）。"""
    (tmp_path / "json.py").write_text(
        "from gherkai_worker_novaact.deterministic import deterministic\n"
        "@deterministic('P-json', description='d', example='e')\n"
        "def h(ctx):\n"
        "    pass\n",
        encoding="utf-8",
    )
    load_user_steps(str(tmp_path))
    import json as reimported_json

    assert reimported_json.dumps({"a": 1}) == '{"a": 1}'  # 仍是标准库的 json
    assert sys.modules["json"] is reimported_json


# ---- (e) job 模式与两个非 job 入口都先加载：真子进程验 --capabilities 的清单含使用方 step ----
def test_capabilities_subprocess_includes_user_steps(tmp_path):
    """真子进程 + 真 env：`-m gherkai_worker_novaact --capabilities` 的 `deterministic_steps` 含使用方 step。

    跨了「进程 + env + argv」这条边（in-process 断言只证 registry，证不到自述入口先加载了 steps）。
    """
    _step_file(tmp_path / "mine.py", "P-user-visible")
    proc = subprocess.run(
        [sys.executable, "-m", "gherkai_worker_novaact", "--capabilities"],
        capture_output=True, timeout=60, env={**_clean_env(), "GHERKAI_STEPS_DIR": str(tmp_path)},
    )
    assert proc.returncode == 0, proc.stderr.decode()[-500:]
    caps = json.loads(proc.stdout.decode("utf-8"))
    patterns = [e["pattern"] for e in caps["deterministic_steps"]]  # 清单是自述对象的一个键（ADR 0036「5.」）
    assert "P-user-visible" in patterns
    from gherkai_worker_novaact.deterministic_steps import ADDRESS_PATTERN
    assert ADDRESS_PATTERN in patterns  # 内建导航条目仍在（叠加、不是替换，ADR 0020 第 3 条）


def test_broken_steps_dir_makes_capabilities_exit_nonzero(tmp_path):
    """fail-loud 到进程边界：坏 step 文件 → 自述入口也非 0 退出、stderr 指名文件（不静默给出残缺清单）。"""
    (tmp_path / "broken.py").write_text("def h(:\n", encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-m", "gherkai_worker_novaact", "--capabilities"],
        capture_output=True, timeout=60, env={**_clean_env(), "GHERKAI_STEPS_DIR": str(tmp_path)},
    )
    assert proc.returncode == EX_STEPS_LOAD, (proc.returncode, proc.stderr.decode()[-500:])
    assert "broken.py" in proc.stderr.decode("utf-8")
    assert proc.stdout.decode("utf-8").strip() == ""  # 没吐半份清单


def test_loaded_count_line_on_stderr_subprocess(tmp_path):
    """加载成功也留一行 stderr（文件数 + 目录）：使用方据它分清「目录没被读到」与「pattern 没命中」。steps 目录里有 mine.py 与
    sub/other.py 两个文件（各注册一条）时，两个非 job 入口的标准错误都恰是这一行：--match-steps 对 P-x 与 nothing 两步以 0 退出、
    标准输出恰是逐条的回答；--capabilities 以 0 退出、标准输出是一个 JSON 对象（其中的清单见上面含使用方 step 的那条用例）。"""
    _step_file(tmp_path / "mine.py", "P-x")
    _step_file(tmp_path / "sub" / "other.py", "P-y")
    env = worker_env(GHERKAI_STEPS_DIR=str(tmp_path))
    loaded = f"worker: 已加载使用方 steps 2 个文件（{tmp_path}）\n"
    query = '[{"keyword": "Given", "text": "P-x"}, {"keyword": "When", "text": "nothing"}]'
    assert novaact_worker_exit("--match-steps", stdin=query, env=env) == WorkerExit(
        0, '[{"pattern": "P-x", "description": "d"}, null]\n', loaded)
    got = novaact_worker_exit("--capabilities", env=env)
    assert (got.code, len(json_lines(got.out)), got.err) == (0, 1, loaded)


def test_no_loaded_line_when_nothing_injected(tmp_path):
    """未注入目录表示使用方没定制，正常路径不打这行（诊断行不许变成人人都看见的噪声）：--capabilities 以 0 退出，标准错误为空。"""
    got = novaact_worker_exit("--capabilities", env=worker_env(GHERKAI_STEPS_DIR=None))
    assert (got.code, got.err) == (0, "")


def _clean_env() -> dict:
    """子进程 env：保留 PATH/PYTHONPATH 等运行必需项，剥掉可能干扰的 GHERKAI_* / AWS 落点。"""
    import os

    keep = ("PATH", "PYTHONPATH", "PYTHONHOME", "HOME", "TMPDIR", "LANG", "LC_ALL", "SYSTEMROOT", "VIRTUAL_ENV")
    return {k: v for k, v in os.environ.items() if k in keep}


def test_capabilities_subprocess_reports_targets_of_multi_handle_registration(tmp_path):
    """真子进程：使用方 steps 文件用多句柄形态注册 → `--capabilities` 的 deterministic_steps 条目带设备目标（ADR 0050 决策 1；0037 决策 4）。"""
    (tmp_path / "multi.py").write_text(
        "from gherkai_worker_novaact.deterministic import deterministic\n"
        "def on_desktop(ctx, pattern):\n    pass\n"
        "def on_device(ctx, pattern):\n    pass\n"
        "deterministic(r'页面地址匹配 \"(?P<pattern>[^\"]+)\"', {'playwright': on_desktop,\n"
        "              'webdriver': [{'ui_kinds': ['web'], 'requires': ['web_context'], 'handler': on_device}]},\n"
        "              description='d', example='Then 页面地址匹配 \"/x\"', keywords=('Then',))\n",
        encoding="utf-8")
    proc = subprocess.run([sys.executable, "-m", "gherkai_worker_novaact", "--capabilities"],
                          capture_output=True, timeout=60, env={**_clean_env(), "GHERKAI_STEPS_DIR": str(tmp_path)})
    assert proc.returncode == 0, proc.stderr.decode()[-500:]
    caps = json.loads(proc.stdout.decode("utf-8"))
    entry = next(e for e in caps["deterministic_steps"] if e["pattern"] == r'页面地址匹配 "(?P<pattern>[^"]+)"')
    assert entry["targets"] == [{"device": "desktop", "ui_kinds": ["web"]},
                                {"device": "android", "ui_kinds": ["web"], "requires": ["web_context"]},
                                {"device": "ios", "ui_kinds": ["web"], "requires": ["web_context"]}]
    assert entry["keywords"] == ["Then"]


def test_registration_validation_failure_makes_loader_exit_nonzero_naming_file(tmp_path):
    """注册期校验失败（两个条目覆盖同一组合）按加载失败处理：worker 非 0 退出、stderr 点名文件（ADR 0050 决策 1；0037 决策 4）。"""
    (tmp_path / "overlap.py").write_text(
        "from gherkai_worker_novaact.deterministic import deterministic\n"
        "def h(ctx):\n    pass\n"
        "deterministic('重叠', {'webdriver': [{'devices': ['android'], 'handler': h}, {'ui_kinds': ['web'], 'devices': ['android'], 'handler': h}]},\n"
        "              description='d', example='When 重叠')\n", encoding="utf-8")
    proc = subprocess.run([sys.executable, "-m", "gherkai_worker_novaact", "--capabilities"],
                          capture_output=True, timeout=60, env={**_clean_env(), "GHERKAI_STEPS_DIR": str(tmp_path)})
    assert proc.returncode == EX_STEPS_LOAD, (proc.returncode, proc.stderr.decode()[-500:])
    err = proc.stderr.decode("utf-8")
    assert "overlap.py" in err and "覆盖同一个" in err
    assert proc.stdout.decode("utf-8").strip() == ""


# 使用方 step 文件里一条注册的写法，与 worker 加载这个文件时报出的那一句（ValueError 之后的部分）。类型不对的几种（ADR 0036「边界与
# 互链」节的注册契约一条）：description 是数字（含 0 与 NaN）、example 是列表（含空列表）、pattern 是编译好的正则、数字或列表，以及
# 模式与 description 都不对；缺 description 的对照：空串与 None。0 与空列表在 Python 里为假、NaN 在 JavaScript 里为假，这几格说的仍是
# 类型那一句：缺只指没有给出或是空串。与 Midscene 侧 user-steps.test.mts 的同一组用例逐字相同，只差模式的写法（这里是 Python 的 repr）
# 与没有给出的写法（这里是 None，那边是省略这个键或 null）
_REGISTRATIONS = {
    "numeric_description": ('@deterministic(r"^数字说明$", description=5, example="When 数字说明")',
                            "deterministic('^数字说明$') 的 description 不是字符串：description 与 example 都要写成字符串"),
    "zero_description": ('@deterministic(r"^零说明$", description=0, example="When 零说明")',
                         "deterministic('^零说明$') 的 description 不是字符串：description 与 example 都要写成字符串"),
    "nan_description": ('@deterministic(r"^非数说明$", description=float("nan"), example="When 非数说明")',
                        "deterministic('^非数说明$') 的 description 不是字符串：description 与 example 都要写成字符串"),
    "list_example": ('@deterministic(r"^列表示例$", description="d", example=["When 列表示例"])',
                     "deterministic('^列表示例$') 的 example 不是字符串：description 与 example 都要写成字符串"),
    "empty_list_example": ('@deterministic(r"^空列表示例$", description="d", example=[])',
                           "deterministic('^空列表示例$') 的 example 不是字符串：description 与 example 都要写成字符串"),
    "compiled_pattern": ('@deterministic(re.compile(r"^编译好的$"), description="d", example="When 编译好的")',
                         "deterministic(re.compile('^编译好的$')) 的 pattern 不是字符串：模式要写成字符串形式的正则表达式，不传正则对象"),
    "numeric_pattern": ('@deterministic(5, description="d", example="When 5")',
                        "deterministic(5) 的 pattern 不是字符串：模式要写成字符串形式的正则表达式，不传正则对象"),
    "list_pattern": ('@deterministic(["^a$", "^b$", "^c$", "^d$", "^e$", "^f$", "^g$", "^h$", "^i$", "^j$", "^k$", "^l$", "^m$", "^n$", '
                     '"^o$", "^p$"], description="d", example="When a")',
                     "deterministic(['^a$', '^b$', '^c$', '^d$', '^e$', '^f$', '^g$', '^h$', '^i$', '^j$', '^k$', '^l$', '^m$', '^n$', "
                     "'^o$', '^p$']) 的 pattern 不是字符串：模式要写成字符串形式的正则表达式，不传正则对象"),
    # 模式先核：模式不是字符串、description 又是空的时，说的是模式那一句（缺元数据那一句要引用模式）
    "compiled_pattern_and_empty_description": ('@deterministic(re.compile(r"^编译好的$"), description="", example="When 编译好的")',
                                               "deterministic(re.compile('^编译好的$')) 的 pattern 不是字符串：模式要写成字符串形式的"
                                               "正则表达式，不传正则对象"),
    # 省略模式：与传 None 同一句，不是解释器报缺参数的原话
    "omitted_pattern": ('@deterministic(description="说明", example="When 无模式")',
                        "deterministic(None) 的 pattern 不是字符串：模式要写成字符串形式的正则表达式，不传正则对象"),
    "empty_description": ('@deterministic(r"^缺说明$", description="", example="When 缺说明")',
                          "deterministic('^缺说明$') 注册缺 description/example：两者必填——缺了这条 step 不会出现在能力清单里，"
                          "feature 作者发现不了它"),
    # 缺先于类型核：None 不是字符串，说的仍是缺的那一句
    "none_description": ('@deterministic(r"^无说明$", description=None, example="When 无说明")',
                         "deterministic('^无说明$') 注册缺 description/example：两者必填——缺了这条 step 不会出现在能力清单里，"
                         "feature 作者发现不了它"),
}
# worker 的三个入口：参数与标准输入（job 模式接 /dev/null；匹配查询给一份合形态的输入，见得到拒绝出在加载 steps 目录、不在读输入）
_ENTRIES = {"capabilities": (["--capabilities"], None), "match_steps": (["--match-steps"], '[{"keyword": "Given", "text": "x"}]'),
            "job": ([], None)}


@pytest.mark.parametrize("entry", list(_ENTRIES))
@pytest.mark.parametrize("registration", list(_REGISTRATIONS))
def test_badly_typed_registration_stops_every_entry_at_loading_the_steps_directory(registration, entry, tmp_path):
    """使用方 step 文件里一条注册的 description 是数字、example 是列表、pattern 是编译好的正则、数字或列表：worker 在加载 steps 目录时就
    拒绝，与缺 description 的注册走同一条出口（ADR 0036「边界与互链」节；ADR 0037 决策 4）。能力自述、匹配查询与 job 模式三个入口都以
    退出码 2 结束、标准输出为空，标准错误恰是一行：点名这个文件、这条模式（pattern 本身类型不对时是它的写法）、哪一项与要的类型，没有
    回溯与解释器的报错；值为假而不是没有给出的（0、空列表）说类型不对，没有给出或是空串的说缺。"""
    line, sentence = _REGISTRATIONS[registration]
    (tmp_path / "bad.py").write_text(
        f"import re\nfrom gherkai_worker_novaact.deterministic import deterministic\n{line}\ndef h(ctx):\n    pass\n", encoding="utf-8")
    args, stdin = _ENTRIES[entry]
    got = novaact_worker_exit(*args, stdin=stdin, env=worker_env(GHERKAI_STEPS_DIR=str(tmp_path)))
    assert got == WorkerExit(2, "", f"worker: steps 文件加载失败：{tmp_path.resolve() / 'bad.py'}：ValueError: {sentence}\n")


# 没有给出元数据的四种写法（ADR 0036「边界与互链」节的注册契约一条：「缺」指没有给出或是空串，两个引擎同一条规则）：省略 example 这个
# 参数、省略 description、两项都省略、example 给空串。四种说的是同一句缺的那一句，不是解释器报缺参数的原话。模式里带单引号，Python 的
# repr 因此写成双引号，这一句与 Midscene 侧 user-steps.test.mts 的同一组用例逐字相同
_MISSING_METADATA = {
    "omitted_example": "@deterministic(r\"^打开'设置'页$\", description=\"打开设置页\")",
    "omitted_description": "@deterministic(r\"^打开'设置'页$\", example=\"Given 打开'设置'页\")",
    "omitted_both": "@deterministic(r\"^打开'设置'页$\")",
    "empty_example": "@deterministic(r\"^打开'设置'页$\", description=\"打开设置页\", example=\"\")",
}
_MISSING_METADATA_SAID = ("deterministic(\"^打开'设置'页$\") 注册缺 description/example：两者必填——缺了这条 step 不会出现在能力清单里，"
                          "feature 作者发现不了它")


@pytest.mark.parametrize("entry", list(_ENTRIES))
@pytest.mark.parametrize("registration", list(_MISSING_METADATA))
def test_registration_without_description_or_example_says_the_same_sentence_on_every_entry(registration, entry, tmp_path):
    """使用方 step 文件里一条注册省略了 example、省略了 description、两项都省略，或 example 给了空串：能力自述、匹配查询与 job 模式三个
    入口都在加载 steps 目录时以退出码 2 结束、标准输出为空，标准错误恰是点名文件的一行，接的是缺元数据的那一句，四种写法逐字相同，不带
    解释器报缺参数的原话（ADR 0036「边界与互链」节；ADR 0037 决策 4）。"""
    (tmp_path / "bad.py").write_text("from gherkai_worker_novaact.deterministic import deterministic\n"
                                     f"{_MISSING_METADATA[registration]}\ndef h(ctx):\n    pass\n", encoding="utf-8")
    args, stdin = _ENTRIES[entry]
    got = novaact_worker_exit(*args, stdin=stdin, env=worker_env(GHERKAI_STEPS_DIR=str(tmp_path)))
    assert got == WorkerExit(
        2, "", f"worker: steps 文件加载失败：{tmp_path.resolve() / 'bad.py'}：ValueError: {_MISSING_METADATA_SAID}\n")
