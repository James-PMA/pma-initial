#!/usr/bin/env python3
"""PMA 初始版 · MCP stdio 启动器。

宿主（WorkBuddy / Codex / DSH / 其他 MCP 客户端）的配置里直接把本文件当 command 的参数即可，
不依赖工作目录，也不需要设置 PYTHONPATH：

    <包目录>/.venv/bin/python <包目录>/scripts/pma_mcp.py

环境变量（可选）：
    PMA_BASE_URL   PMA HTTP 服务地址，默认 http://127.0.0.1:8077
    PMA_EXPOSURE   cloud | local，默认 cloud（云端模型只看到 api_ok 的卡）
"""
from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
os.chdir(ROOT)

from pma.mcp_server import main  # noqa: E402

if __name__ == "__main__":
    main()
