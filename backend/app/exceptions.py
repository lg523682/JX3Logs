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


class AuthenticationError(AppError):
    """未登录或 Token 无效异常（HTTP 401）。"""

    def __init__(self, message: str = "请先登录后再执行该操作") -> None:
        super().__init__(code="UNAUTHORIZED", message=message, http_status=401)


class AuthorizationError(AppError):
    """权限不足或非资源拥有者越权异常（HTTP 403）。"""

    def __init__(self, message: str = "无权操作他人数据或该系统受保护资源") -> None:
        super().__init__(code="FORBIDDEN", message=message, http_status=403)


class PayloadTooLargeError(AppError):
    """文件体积或流式解压后体积超出安全上限（HTTP 413）。"""

    def __init__(
        self,
        message: str = "文件或解压后体积超过安全上限，已熔断处理",
        max_bytes: int | None = None,
    ) -> None:
        details: dict[str, object] = {}
        if max_bytes is not None:
            details["max_bytes"] = max_bytes
        super().__init__(
            code="PAYLOAD_TOO_LARGE",
            message=message,
            http_status=413,
            details=details,
        )


class ConflictError(AppError):
    """唯一约束或重复提交冲突异常（HTTP 409）。"""

    def __init__(self, message: str = "目标资源已存在") -> None:
        super().__init__(code="CONFLICT", message=message, http_status=409)


class NotFoundError(AppError):
    """目标资源不存在异常（HTTP 404）。"""

    def __init__(self, message: str = "未找到目标资源") -> None:
        super().__init__(code="NOT_FOUND", message=message, http_status=404)
