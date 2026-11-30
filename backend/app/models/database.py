"""SQLAlchemy 2.0 异步数据库引擎、会话工厂与声明式基类。"""

from __future__ import annotations

from collections.abc import AsyncIterator

from sqlalchemy import JSON
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import (
    AsyncAttrs,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

from app.config import get_settings

# PostgreSQL 下原生映射为 JSONB，SQLite 单测方言自动回退为标准 JSON
JSONB_TYPE = JSON().with_variant(JSONB(), "postgresql")


class Base(AsyncAttrs, DeclarativeBase):
    """全站 ORM 模型声明式基类。"""


def build_async_engine(database_url: str | None = None, *, echo: bool = False) -> AsyncEngine:
    """构建异步 SQLAlchemy 引擎。"""
    url = database_url or get_settings().database_url
    return create_async_engine(url, echo=echo, pool_pre_ping=True)


def build_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """构建异步 Session 工厂。"""
    return async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)


async def get_db_session() -> AsyncIterator[AsyncSession]:
    """FastAPI 路由默认数据库会话依赖（单请求独立事务作用域）。"""
    engine = build_async_engine()
    factory = build_session_factory(engine)
    try:
        async with factory() as session:
            yield session
    finally:
        await engine.dispose()
