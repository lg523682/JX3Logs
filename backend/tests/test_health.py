"""Step 01 后端骨架验收测试：健康检查、AppError 异常处理与公平防刷限流占位。"""

from __future__ import annotations

import httpx
import pytest
from fastapi import FastAPI

from app.config import Settings
from app.exceptions import AppError, RateLimitExceededError
from app.main import create_app
from app.services.rate_limit import FairRateLimiter


class _InMemoryCounterStore:
    """单测用内存计数替身，模拟 Redis INCR/EXPIRE/TTL 语义。"""

    def __init__(self) -> None:
        self._counts: dict[str, int] = {}
        self._ttls: dict[str, int] = {}

    async def incr(self, name: str) -> int:
        self._counts[name] = self._counts.get(name, 0) + 1
        return self._counts[name]

    async def expire(self, name: str, time: int) -> bool:
        self._ttls[name] = time
        return True

    async def ttl(self, name: str) -> int:
        return self._ttls.get(name, -1)


async def test_health_endpoint_returns_ok() -> None:
    """验证 /health 接口返回标准状态与公平防刷状态。"""
    settings = Settings(app_env="test", rate_limit_enabled=True, rate_limit_upload_max_file_mb=300)
    app = create_app(settings=settings)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/health")

    assert response.status_code == 200
    assert "X-Request-ID" in response.headers
    body = response.json()
    assert body["status"] == "ok"
    assert body["environment"] == "test"
    assert body["fair_rate_limit_enabled"] is True
    assert body["upload_max_file_mb"] == 300


async def test_app_error_handler_returns_structured_payload() -> None:
    """验证全局 AppError 异常处理器按约定结构输出错误码与状态码。"""
    app: FastAPI = create_app(settings=Settings(app_env="test"))

    @app.get("/_test/error")
    async def trigger_error() -> dict[str, str]:
        raise AppError(
            code="INVALID_LOG_FORMAT",
            message="文件格式不符合要求",
            http_status=422,
            details={"field": "file"},
        )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/_test/error")

    assert response.status_code == 422
    payload = response.json()
    assert payload["error"]["code"] == "INVALID_LOG_FORMAT"
    assert payload["error"]["message"] == "文件格式不符合要求"
    assert payload["error"]["details"] == {"field": "file"}
    assert payload["error"]["request_id"]


async def test_fair_rate_limiter_enforces_equal_quota() -> None:
    """验证公平防刷限流器在超限时抛出 429 异常，且占位模式下优雅放行。"""
    settings = Settings(
        app_env="test",
        rate_limit_enabled=True,
        rate_limit_upload_per_ip_window_max=2,
        rate_limit_upload_per_ip_window_seconds=60,
    )

    # 未注入 Redis 时走占位放行
    placeholder_limiter = FairRateLimiter(settings=settings, redis_client=None)
    placeholder_decision = await placeholder_limiter.enforce("ip:127.0.0.1", "upload_window")
    assert placeholder_decision.allowed is True

    # 注入计数存储时严格执行公平配额
    store = _InMemoryCounterStore()
    limiter = FairRateLimiter(settings=settings, redis_client=store)

    first = await limiter.enforce("ip:127.0.0.1", "upload_window")
    second = await limiter.enforce("ip:127.0.0.1", "upload_window")
    assert first.remaining == 1
    assert second.remaining == 0

    with pytest.raises(RateLimitExceededError) as exc_info:
        await limiter.enforce("ip:127.0.0.1", "upload_window")

    assert exc_info.value.http_status == 429
    assert exc_info.value.code == "RATE_LIMIT_EXCEEDED"
    assert exc_info.value.retry_after_seconds == 60
