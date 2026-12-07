"""`gherkai_runtime.names` 的 worker 镜像交付命名（ADR 0038「概念模型」节：variant 名校验是单一真源、同时是单一校验点；
「SSM 参数与命名真源」节）。

这批命名是**跨包硬契约**：`push-worker` 用它拼推送目标与 SSM 键、提交侧 preflight 用同一组函数解析。故断言落在
「同一入参恒得同一串」与「非法入参一定抛」两件事上——任一侧单独改算法即两边对不上。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

from gherkai_runtime import names

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli" / "tests"))
from _exits import Raised, WorkerExit, outcome, process_exit, typed  # noqa: E402


# ---- ecr_repo_name == task_def_name（收拢曾散在 stack.py 注释与推送脚本内联副本里的那条规则）----
def test_ecr_repo_name_is_task_def_name():
    got = [(names.ecr_repo_name(prefix, engine), names.task_def_name(prefix, engine))
           for prefix in ("gherkai-", "prod-", "") for engine in names.ENGINES]
    assert got == [(f"{prefix}{engine}-worker", f"{prefix}{engine}-worker")
                   for prefix in ("gherkai-", "prod-", "") for engine in ("novaact", "midscene")]


# ---- validate_variant：variant 名即 ECR 里的 tag，按 docker/ECR 的 tag 字符集与长度核、拒绝 `latest` ----
@pytest.mark.parametrize("variant", [
    "base", "login", "checkout-v2", "v1.2_x", "_private", "9lives",
    "v" * 128,      # 长度上限本身（docker/ECR 的 tag 至多 128 个字符）
    "Latest",       # 保留名只是全小写的 `latest`：tag 区分大小写
])
def test_validate_variant_returns_the_name_itself_as_the_tag(variant):
    assert names.validate_variant(variant) == variant


@pytest.mark.parametrize("variant", [
    "",             # 空
    "-login",       # 首字符非法（`-` 不在首字符集内）
    ".login",       # 同上（`.`）
    "log in",       # 空格
    "log/in",       # `/`（会被 docker 解析成 registry 路径，也会让记录键多出一层）
    "log:in",       # `:`（tag 分隔符）
    "登录",          # 非 ASCII
    "login\n",      # 末尾换行：按整串核，不让 `$` 放过它
    "v" * 129,      # 超过 128 个字符
])
def test_validate_variant_rejects_names_outside_the_tag_charset_and_length(variant):
    assert outcome(names.validate_variant, variant) == Raised(
        ValueError, f"variant 名不合法：{variant!r}。variant 名就是 ECR 里的镜像 tag：以字母、数字或下划线开头，其后只含字母、数字、"
                    "下划线、`.` 与 `-`，总长不超过 128 个字符。")


def test_validate_variant_rejects_latest():
    """模板 revision 的镜像栏用 `<repo>:latest` 作占位，variant 不与占位同名。"""
    assert outcome(names.validate_variant, "latest") == Raised(ValueError, "`latest` 是保留名，不能用作 variant 名，请换一个名字。")


def test_variant_naming_takes_no_release_version():
    """variant 名与记录键都不带发行版本：校验与拼键都只收 variant 名本身（取不到发行版本时照常可用）。"""
    import inspect

    assert list(inspect.signature(names.validate_variant).parameters) == ["variant"]
    assert list(inspect.signature(names.worker_variant_key).parameters) == ["engine", "variant"]


# ---- SSM 键（相对键，全路径为 ssm_path(prefix, key)）----
def test_worker_ssm_keys():
    assert names.WORKER_DEFAULT_KEY == "worker-default"
    assert names.worker_template_key("novaact") == "worker-template/novaact"
    # 对应关系记录每个（引擎，variant）一条，根是 `worker-variant`（按路径列举用）
    assert names.WORKER_VARIANT_ROOT_KEY == "worker-variant"
    assert names.worker_variant_key("midscene", "base") == "worker-variant/midscene/base"
    assert names.worker_variant_key("novaact", "login") == "worker-variant/novaact/login"
    # 全路径落在 ADR 0033 已授的 /{prefix}backend/* 通配内
    assert names.ssm_path("gherkai-", names.worker_variant_key("novaact", "login")) == \
        "/gherkai-backend/worker-variant/novaact/login"


# ---- 血缘 / 退休 tag 键（承载在 task-def revision 上、不进 SSM）----
def test_lineage_tag_keys():
    assert (names.TAG_VARIANT, names.TAG_VERSION, names.TAG_DIGEST,
            names.TAG_TEMPLATE, names.TAG_RETIRED_AT) == (
        "gherkai:variant", "gherkai:version", "gherkai:digest",
        "gherkai:template", "gherkai:retired-at")


# ---- 跨层对拍：STATE 顶层属性名的写端在 core、读端命名真源在 names（core 不 import 组合根共享层）----
def test_state_worker_task_def_arns_attr_matches_ddb_writer():
    """`names` 的读端常量与 `DynamoDBRunStore` 的写端字面量必须逐字一致（ADR 0038 清理 pass 的运行中 run 引用检查按它查）。

    两处各有字面量是依赖方向逼出来的（core 是窄腰下层、不 import `gherkai_runtime`），本测试是那条注释里
    承诺的护栏——只有 runtime 侧同时看得见两边。
    """
    from gherkai_core.adapters.run_store import ddb

    assert (names.STATE_WORKER_TASK_DEF_ARNS_ATTR, ddb._WORKER_TASK_DEF_ARNS_ATTR) == ("worker_task_def_arns", "worker_task_def_arns")


def test_engine_names_match_the_closed_set_in_core():
    """引擎名：`names.ENGINES`（命名真源，零依赖、不 import core）与 core 里读运行定义时核的封闭集合（`gherkai_core.model.ENGINES`）
    逐项相同、次序相同：任何一边加减引擎而另一边没有跟上，这里失败。"""
    from gherkai_core import model

    assert typed((names.ENGINES, model.ENGINES)) == (("novaact", "midscene"), ("novaact", "midscene"))


def test_importing_names_loads_neither_core_nor_boto3():
    """`names` 是零依赖的命名真源：在新进程里只导入它，之后 `sys.modules` 里没有 gherkai_core，也没有 boto3 与 botocore（ADR 0038
    「SSM 参数与命名真源」节键名常量单点在 `gherkai_runtime.names` 一句）。放在子进程里：本会话的其他测试早已导入过这几个包。
    子进程不带 `-I`，与当前进程一样从环境给出的搜索路径加载被测的包。"""
    code = ("import json, sys\n"
            "import gherkai_runtime.names\n"
            "print(json.dumps(sorted(m for m in sys.modules if m.partition('.')[0] in ('gherkai_core', 'boto3', 'botocore'))))\n")
    assert process_exit([sys.executable, "-c", code]) == WorkerExit(0, "[]\n", "")


def test_status_group_names_match_ddb_writer():
    """状态分组的属性名与 live 分组值：`names` 的读端常量与 `DynamoDBRunStore` 的写端逐字一致（ADR 0030 决定六；清理与
    `list-runs` 按它们查状态分组索引）。live 值经写端的派生函数取，两个非终态都落在它上，终态各自取状态值、不与它相同。"""
    from gherkai_core.adapters.run_store import ddb
    from gherkai_core.model import TERMINAL_STATUSES, Status

    assert (names.STATE_STATUS_GROUP_ATTR, ddb._STATUS_GROUP_ATTR, names.STATUS_GROUP_LIVE) == ("status_group", "status_group", "live")
    assert typed(({s.value: ddb.status_group(s) for s in Status}, {s.value for s in TERMINAL_STATUSES})) == (
        {"pending": "live", "running": "live",
         "passed": "passed", "failed": "failed", "error": "error", "skipped": "skipped", "aborted": "aborted"},
        {"passed", "failed", "error", "skipped", "aborted"})


def test_runs_item_type_names_match_ddb_writer():
    """runs 表排序键的属性名与运行态条目的取值：`names` 的读端常量（kicker 的流过滤与它对流记录的分辨）与 `DynamoDBRunStore` 写下的
    逐字一致（ADR 0033 资源清单 13.）。不一致时过滤与分辨认不出任何一条 STATE 的新建，run 不被冷启动。"""
    from gherkai_core.adapters.run_store import ddb

    assert (names.RUNS_ITEM_TYPE_ATTR, ddb._ITEM_TYPE_ATTR, names.RUNS_STATE_ITEM, ddb._STATE) == (
        "item_type", "item_type", "STATE", "STATE")
