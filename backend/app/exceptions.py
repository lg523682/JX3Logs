"""后端统一业务异常定义。"""

from __future__ import annotations


class AppError(Exception):
    """全局统一业务异常基类，禁止裸吞异常。"""

    def __init__(
        self,
        code: str,
        message: str,
        http_status: int = 400,
        details: dict[str, object] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status
        self.details = details or {}


class RateLimitExceededError(AppError):
    """公平防刷限流触发异常（HTTP 429）。"""

    def __init__(
        self,
        message: str = "请求过于频繁，请稍后再试（本站为公益小站，限流仅用于防刷保护）",
        retry_after_seconds: int = 60,
    ) -> None:
        super().__init__(
            code="RATE_LIMIT_EXCEEDED",
            message=message,
            http_status=429,
            details={"retry_after_seconds": retry_after_seconds},
        )
        self.retry_after_seconds = retry_after_seconds
