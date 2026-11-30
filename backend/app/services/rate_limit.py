"""基于 Redis 的温和公平防刷限流占位模块（Step 01 骨架）。

设计原则与合规约束：
1. 全站 100% 免费开放，本模块仅用于保护公益小站算力与磁盘不被恶意脚本打爆。
2. 严禁引入任何付费用户、VIP 等级或“赞赏解锁限额”的绕过逻辑。
3. Step 01 提供清晰的 Redis 异步协议与固定窗口计数占位实现，后续在 Step 08 完善
   分布式 Lua 滑动窗口脚本并与上传/重算路由绑定。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Protocol, cast

import structlog
from redis.asyncio import Redis

from app.config import Settings
from app.exceptions import RateLimitExceededError

logger = structlog.get_logger(__name__)

RateLimitScope = Literal["upload_window", "upload_daily", "recalc_window"]


class AsyncCounterStore(Protocol):
    """最小异步计数存储协议（兼容 redis.asyncio.Redis 适配器与单测内存替身）。"""

    async def incr(self, name: str) -> int: ...

    async def expire(self, name: str, time: int) -> bool: ...

    async def ttl(self, name: str) -> int: ...


class InMemoryCounterStore:
    """进程内内存计数存储（用于单元测试及本地无 Redis 降级模式）。"""

    def __init__(self) -> None:
        self._counts: dict[str, int] = {}
        self._ttls: dict[str, int] = {}

    async def incr(self, name: str) -> int:
        val = self._counts.get(name, 0) + 1
        self._counts[name] = val
        return val

    async def expire(self, name: str, time: int) -> bool:
        self._ttls[name] = time
        return True

    async def ttl(self, name: str) -> int:
        return self._ttls.get(name, -1)


class _RedisCounterAdapter:
    """将 redis.asyncio.Redis 桥接为严格类型的 AsyncCounterStore。"""

    def __init__(self, client: Redis) -> None:
        self._client = client

    async def incr(self, name: str) -> int:
        result: object = await self._client.incr(name)
        return int(cast(int, result))

    async def expire(self, name: str, time: int) -> bool:
        result: object = await self._client.expire(name, time)
        return bool(result)

    async def ttl(self, name: str) -> int:
        result: object = await self._client.ttl(name)
        return int(cast(int, result))


@dataclass(frozen=True, slots=True)
class RateLimitDecision:
    """限流检查结果。"""

    allowed: bool
    scope: RateLimitScope
    limit: int
    remaining: int
    retry_after_seconds: int


class FairRateLimiter:
    """面向所有访问者人人平等的温和防刷限流器（Step 01 占位实现）。"""

    def __init__(
        self,
        settings: Settings,
        redis_client: AsyncCounterStore | None = None,
    ) -> None:
        self._settings = settings
        self._redis = redis_client

    @classmethod
    def from_redis_url(cls, settings: Settings) -> FairRateLimiter:
        """基于配置的 Redis URL 创建异步限流器实例。"""
        client: Redis = Redis.from_url(settings.redis_url, decode_responses=True)
        return cls(settings=settings, redis_client=_RedisCounterAdapter(client))

    def _resolve_quota(self, scope: RateLimitScope) -> tuple[int, int]:
        """返回指定防刷维度的 (最大次数, 窗口秒数)，全站统一无分级。"""
        if scope == "upload_window":
            return (
                self._settings.rate_limit_upload_per_ip_window_max,
                self._settings.rate_limit_upload_per_ip_window_seconds,
            )
        if scope == "upload_daily":
            return (
                self._settings.rate_limit_upload_per_ip_daily,
                86_400,
            )
        return (
            self._settings.rate_limit_recalc_per_ip_window_max,
            self._settings.rate_limit_recalc_per_ip_window_seconds,
        )

    async def check_quota(
        self,
        client_fingerprint: str,
        scope: RateLimitScope,
    ) -> RateLimitDecision:
        """检查目标访客指纹在指定防刷维度下是否仍在温和配额内。"""
        limit, window_seconds = self._resolve_quota(scope)

        if not self._settings.rate_limit_enabled:
            return RateLimitDecision(
                allowed=True,
                scope=scope,
                limit=limit,
                remaining=limit,
                retry_after_seconds=0,
            )

        if self._redis is None:
            # Step 01 占位模式：未注入 Redis 连接时放行并输出占位提示
            logger.debug(
                "rate_limit_placeholder_bypass",
                scope=scope,
                reason="redis_client_not_configured",
            )
            return RateLimitDecision(
                allowed=True,
                scope=scope,
                limit=limit,
                remaining=limit,
                retry_after_seconds=0,
            )

        key = f"jx3logs:rl:{scope}:{client_fingerprint}"
        current_count = int(await self._redis.incr(key))
        if current_count == 1:
            await self._redis.expire(key, window_seconds)

        if current_count > limit:
            ttl_val = int(await self._redis.ttl(key))
            retry_after = ttl_val if ttl_val > 0 else window_seconds
            return RateLimitDecision(
                allowed=False,
                scope=scope,
                limit=limit,
                remaining=0,
                retry_after_seconds=retry_after,
            )

        return RateLimitDecision(
            allowed=True,
            scope=scope,
            limit=limit,
            remaining=max(limit - current_count, 0),
            retry_after_seconds=0,
        )

    async def enforce(
        self,
        client_fingerprint: str,
        scope: RateLimitScope,
    ) -> RateLimitDecision:
        """强制执行公平防刷校验，超限时抛出统一 RateLimitExceededError。"""
        decision = await self.check_quota(client_fingerprint=client_fingerprint, scope=scope)
        if not decision.allowed:
            logger.warning(
                "rate_limit_exceeded",
                scope=scope,
                limit=decision.limit,
                retry_after_seconds=decision.retry_after_seconds,
            )
            raise RateLimitExceededError(retry_after_seconds=decision.retry_after_seconds)
        return decision

    async def check_upload_quota(self, client_fingerprint: str) -> RateLimitDecision:
        """联合校验上传短时窗口与单日配额，任一超限均抛出 HTTP 429。"""
        await self.enforce(client_fingerprint=client_fingerprint, scope="upload_window")
        return await self.enforce(client_fingerprint=client_fingerprint, scope="upload_daily")
