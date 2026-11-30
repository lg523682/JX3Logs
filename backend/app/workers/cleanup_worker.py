"""三级存储自动冷清理任务（ARQ 定时任务 / 可独立异步调用）。

对齐 docs/01 第 5.3 节与 docs/04 Step 08 三级存储降本策略：
- L1（原始 .jcl.gz / .zip）：解析后超 raw_log_retention_hours（默认 24h）自动删并写 raw_cleaned_at；
- L2（Parquet 列式帧快照）：超 parquet_retention_days（默认 30d）自动删并写 parquet_cleaned_at；
- L3（PostgreSQL 结构化摘要、评分、排行与角色档案）：永久保留，严禁删除。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import structlog
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.models.orm import Fight, Report
from app.services.storage import ObjectStorageBackend

logger = structlog.get_logger(__name__)


@dataclass(frozen=True, slots=True)
class ColdCleanupStats:
    """单次冷清理执行统计。"""

    raw_logs_cleaned: int
    parquet_files_cleaned: int
    db_fights_preserved: int


async def run_cold_storage_cleanup(
    session: AsyncSession,
    storage: ObjectStorageBackend,
    settings: Settings | None = None,
    *,
    now: datetime | None = None,
) -> ColdCleanupStats:
    """执行 L1（24h 原始日志）与 L2（30d Parquet）冷清理，永久保留 L3 PostgreSQL 结构化摘要。"""
    cfg = settings or get_settings()
    current_time = now or datetime.now(UTC)

    raw_cutoff = current_time - timedelta(hours=cfg.raw_log_retention_hours)
    parquet_cutoff = current_time - timedelta(days=cfg.parquet_retention_days)

    # 1. L1 清理：已解析完成（COMPLETED/FAILED）且超出保留窗口的原始上传文件
    raw_stmt = select(Report).where(
        Report.status.in_(("COMPLETED", "FAILED")),
        Report.raw_oss_key.is_not(None),
        Report.raw_cleaned_at.is_(None),
        Report.created_at <= raw_cutoff,
    )
    expired_reports = list((await session.execute(raw_stmt)).scalars().all())
    raw_cleaned = 0
    for report in expired_reports:
        raw_key = report.raw_oss_key
        if not raw_key:
            continue
        # 兼容多文件批量上传以逗号分隔存储的多个对象键
        for single_key in [k.strip() for k in raw_key.split(",") if k.strip()]:
            await storage.delete_object(single_key)
        report.raw_cleaned_at = current_time
        raw_cleaned += 1

    # 2. L2 清理：超出 30 天保留窗口的 Parquet 帧快照（保留 Fight 及全部结构化摘要记录）
    parquet_stmt = select(Fight).where(
        Fight.parquet_oss_key.is_not(None),
        Fight.parquet_cleaned_at.is_(None),
        Fight.started_at <= parquet_cutoff,
    )
    expired_fights = list((await session.execute(parquet_stmt)).scalars().all())
    parquet_cleaned = 0
    for fight in expired_fights:
        parquet_key = fight.parquet_oss_key
        if not parquet_key:
            continue
        await storage.delete_object(parquet_key)
        fight.parquet_cleaned_at = current_time
        parquet_cleaned += 1

    await session.flush()

    # 3. 统计永久留存的 L3 结构化战斗摘要总数
    total_fights_stmt = select(func.count()).select_from(Fight)
    preserved_count = int((await session.execute(total_fights_stmt)).scalar_one() or 0)

    logger.info(
        "cold_storage_cleanup_completed",
        raw_logs_cleaned=raw_cleaned,
        parquet_files_cleaned=parquet_cleaned,
        db_fights_preserved=preserved_count,
    )
    return ColdCleanupStats(
        raw_logs_cleaned=raw_cleaned,
        parquet_files_cleaned=parquet_cleaned,
        db_fights_preserved=preserved_count,
    )
