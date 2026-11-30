"""FastAPI 应用入口（Step 01 骨架）。

仅包含：
- 健康检查接口 /health
- 全局 AppError 与兜底异常处理器
- CORS 中间件配置与请求 ID 上下文注入
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from uuid import uuid4

import structlog
from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.config import Settings, get_settings
from app.exceptions import AppError
from app.logging_config import configure_logging

logger = structlog.get_logger(__name__)


class HealthResponse(BaseModel):
    """健康检查响应模型。"""

    status: str = Field(default="ok", description="服务运行状态")
    service: str = Field(description="服务名称")
    version: str = Field(description="服务版本号")
    environment: str = Field(description="当前运行环境")
    fair_rate_limit_enabled: bool = Field(
        description="是否已启用公平防刷限流保护（全站免费，非付费墙）"
    )
    upload_max_file_mb: int = Field(description="单文件上传体积上限（MB）")


class ErrorBody(BaseModel):
    """统一错误响应体。"""

    code: str = Field(description="业务错误码")
    message: str = Field(description="面向用户的中性错误说明")
    request_id: str = Field(description="请求追踪 ID")
    details: dict[str, object] = Field(default_factory=dict, description="附加错误上下文")


class ErrorResponse(BaseModel):
    """统一错误响应外层包装。"""

    error: ErrorBody


def create_app(settings: Settings | None = None) -> FastAPI:
    """构建并配置 FastAPI 应用实例。"""
    resolved_settings = settings or get_settings()
    configure_logging(resolved_settings.log_level)

    application = FastAPI(
        title=resolved_settings.app_name,
        version=resolved_settings.app_version,
        description="JX3Logs —— 非营利剑网3副本战斗日志深度分析平台（全功能免费）",
    )

    # 配置 CORS 中间件
    application.add_middleware(
        CORSMiddleware,
        allow_origins=resolved_settings.cors_allow_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @application.middleware("http")
    async def attach_request_id(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        """为每个请求分配并绑定 request_id 至 structlog 上下文与响应头。"""
        request_id = request.headers.get("X-Request-ID") or uuid4().hex
        request.state.request_id = request_id
        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(
            request_id=request_id,
            method=request.method,
            path=request.url.path,
        )
        try:
            response = await call_next(request)
        finally:
            structlog.contextvars.clear_contextvars()
        response.headers["X-Request-ID"] = request_id
        return response

    @application.exception_handler(AppError)
    async def handle_app_error(request: Request, exc: AppError) -> JSONResponse:
        """全局业务异常处理器，统一输出结构化错误响应。"""
        request_id = getattr(request.state, "request_id", uuid4().hex)
        logger.warning(
            "app_error",
            code=exc.code,
            http_status=exc.http_status,
            request_id=request_id,
        )
        payload = ErrorResponse(
            error=ErrorBody(
                code=exc.code,
                message=exc.message,
                request_id=request_id,
                details=exc.details,
            )
        )
        headers: dict[str, str] = {"X-Request-ID": request_id}
        retry_after = exc.details.get("retry_after_seconds")
        if isinstance(retry_after, int) and retry_after > 0:
            headers["Retry-After"] = str(retry_after)
        return JSONResponse(
            status_code=exc.http_status,
            content=payload.model_dump(),
            headers=headers,
        )

    @application.exception_handler(Exception)
    async def handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
        """兜底异常处理器，记录日志并隐藏内部堆栈细节。"""
        request_id = getattr(request.state, "request_id", uuid4().hex)
        logger.exception(
            "unhandled_exception",
            exc_type=type(exc).__name__,
            request_id=request_id,
        )
        payload = ErrorResponse(
            error=ErrorBody(
                code="INTERNAL_SERVER_ERROR",
                message="服务器内部开小差了，请稍后重试",
                request_id=request_id,
                details={},
            )
        )
        return JSONResponse(
            status_code=500,
            content=payload.model_dump(),
            headers={"X-Request-ID": request_id},
        )

    @application.get("/health", response_model=HealthResponse, tags=["system"])
    async def health_check() -> HealthResponse:
        """基础服务存活与配置状态检查接口。"""
        return HealthResponse(
            status="ok",
            service=resolved_settings.app_name,
            version=resolved_settings.app_version,
            environment=resolved_settings.app_env,
            fair_rate_limit_enabled=resolved_settings.rate_limit_enabled,
            upload_max_file_mb=resolved_settings.rate_limit_upload_max_file_mb,
        )

    return application


app = create_app()
