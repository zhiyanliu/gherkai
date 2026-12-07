"""Nova Act worker 测试的公共夹具。

**每条用例都生效的环境布置**（凭证与 AWS 配置文件、实例元数据、发往真实端点的请求、生产代码读的别的环境变量、终端尺寸、颜色与宽度，用例留下的日志状态与模块级的缓存）在各包共用的
cli/tests/_test_environment.py，这里导入它的夹具：有真实凭证的机器上，在测试进程里执行、没有另摆凭证而漏摆替身的用例取不到
凭证；摆了假凭证的，请求到达 botocore 真实的 HTTP 会话时不发出、用例失败。它去掉的是命令行工具、core、runtime 与部署 provider 读的
环境变量；worker 自己读的（`GHERKAI_NO_ARTIFACTS`、`NOVA_LOGS_DIR`、`RUN_ID` 等，其中几个在模块导入时就读了）不在其内，宿主设了它们
时这里的用例结论可能随之而变。起 worker 子进程的用例另经 `_exits.worker_env` 只给出列出的环境变量。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "cli" / "tests"))
from _test_environment import (_empty_aws_file, _logging_state_is_restored, _module_caches_are_cleared,  # noqa: E402,F401
                               _no_real_aws_credentials, _no_requests_to_real_endpoints,
                               _no_settings_from_the_environment, _presentation_is_environment_independent)
