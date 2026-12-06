"""Nova Act worker 测试的公共夹具。

**每条用例都生效的环境布置**（凭证与 AWS 配置文件、实例元数据、项目配置与隧道令牌的环境变量）在各包共用的
cli/tests/_test_environment.py，这里导入它的夹具：有真实凭证的机器上，在测试进程里执行、漏摆替身的用例取不到凭证。起 worker
子进程的用例另经 `_exits.worker_env` 只给出列出的环境变量。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "cli" / "tests"))
from _test_environment import (_empty_aws_file, _no_real_aws_credentials, _no_settings_from_the_environment,  # noqa: E402,F401
                               _presentation_is_environment_independent)
