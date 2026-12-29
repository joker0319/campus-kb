#!/usr/bin/env python3
"""设置用户角色（运维脚本）；用户不存在时新建。

在 campus-kb/ 下运行：
  uv run python tools/set_role.py boss@campus.edu admin
  uv run python tools/set_role.py viewer@campus.edu viewer
  CAMPUS_DATABASE_URL=postgresql+psycopg://... uv run python tools/set_role.py boss@campus.edu admin

用于初始化首个管理员（或配合 CAMPUS_ADMIN_EMAILS）；不允许把最后一名管理员降级。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from api import db, users  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="设置用户角色（用户不存在时新建）")
    parser.add_argument("email", help="用户邮箱")
    parser.add_argument("role", choices=users.ROLES, help="admin / editor / viewer")
    parser.add_argument("--database-url", default="", help="目标数据库，默认取 CAMPUS_DATABASE_URL 或 SQLite")
    args = parser.parse_args(argv)
    url = args.database_url or None
    try:
        db.init_db(url)
        row = users.set_role(args.email, args.role, url=url, create=True)
    except (ValueError, LookupError) as exc:
        print(f"失败: {exc}", file=sys.stderr)
        return 1
    print(f"{row['email']} -> {row['role']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
