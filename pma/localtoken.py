"""读本机业务 token 的唯一实现。

调用方有两类：常驻的 MCP 进程（每次调用前重读，不缓存）与一次性脚本
（`morning_notify.py` / `import_notes.py`）。两者对「怎么读」的要求一样，
所以检查只写一份 —— 复制一份的下场是某天只在其中一份里补了权限检查。

三类失败都必须拒绝，而不是「没有 token 就裸奔发请求」：

- 文件缺失；
- 权限不是 0600（组/其他位有权限，说明可能被别的账户读过）；
- 读不出来或内容为空。
"""
from __future__ import annotations

import os
import stat

from .config import CONFIG


class TokenError(RuntimeError):
    """读不到可用的 token。`reason` 是机器可读的短码，`detail` 给人看。"""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


def token_path() -> str:
    return os.environ.get("PMA_TOKEN_FILE") or CONFIG.token_file


def read_token(path: str | None = None) -> str:
    target = path or token_path()
    if not os.path.exists(target):
        raise TokenError("token_file_missing", f"{target} 不存在")
    try:
        mode = stat.S_IMODE(os.stat(target).st_mode)
    except OSError as exc:
        raise TokenError("token_file_unreadable", f"stat 失败：{exc}") from exc
    if mode & 0o077:
        raise TokenError("token_file_permissions", f"{target} 权限为 {oct(mode)}，要求 0600")
    try:
        with open(target, encoding="utf-8") as fh:
            token = fh.read().strip()
    except OSError as exc:
        raise TokenError("token_file_unreadable", str(exc)) from exc
    if not token:
        raise TokenError("token_file_empty", f"{target} 内容为空")
    return token
