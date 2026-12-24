#!/usr/bin/env python3
"""MCP 服务启动脚本（任意工作目录可用）。

用法：
  python tools/mcp_server.py                              # stdio（MCP 客户端默认）
  python tools/mcp_server.py --transport streamable-http --port 8010
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from api.mcp_server import main  # noqa: E402

if __name__ == "__main__":
    main()
