"""领域错误。

service 层只抛 DomainError，由 main 层的异常处理器统一转成
``{"ok": false, "error": {"code", "message", "details"}}`` 响应，
并保证调用方所在的 SQLite 事务整体回滚（整笔退回）。
"""
from __future__ import annotations

from typing import Any


class DomainError(Exception):
    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details: dict[str, Any] = details or {}
