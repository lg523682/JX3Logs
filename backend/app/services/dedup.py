"""同场战斗指纹计算与防重复污染 Parse 桶 / 击杀统计服务。

对齐 docs/03 第 2.4 节：
- 确定性指纹：fight_fingerprint = sha256(boss_id + round(start_ts, 30s) + sorted_player_ids)
- 同一 25 人团多名成员上传同一场击杀日志时，后上传记录标记为 is_duplicate=True 并关联原始主记录，
  仅保留该报告自身的复盘浏览，严禁重复计入 PARSE_BUCKETS 与角色 total_kills。
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.parser.fight_splitter import compute_fight_fingerprint as _core_compute_fingerprint
from app.models.orm import Fight


@dataclass(frozen=True, slots=True)
class FightDedupDecision:
    """单场战斗去重查验结果。"""

    fingerprint: str
    is_duplicate: bool
    duplicate_of_fight_id: uuid.UUID | None

    @property
    def should_update_global_stats(self) -> bool:
        """是否允许计入全站 Parse 桶样本数与角色击杀统计。"""
        return not self.is_duplicate


def compute_fight_fingerprint(
    *,
    boss_id: int,
    started_unix_ts: int,
    player_ids: Sequence[int],
) -> str:
    """计算确定性同场战斗指纹（复用核心层统一公式）。"""
    return _core_compute_fingerprint(
        boss_id=boss_id,
        started_unix_ts=started_unix_ts,
        player_ids=player_ids,
    )


async def check_fight_dedup(
    session: AsyncSession,
    fingerprint: str,
    *,
    exclude_fight_id: uuid.UUID | None = None,
) -> FightDedupDecision:
    """检查数据库中是否已存在同指纹的非重复主战斗记录。"""
    stmt = (
        select(Fight.id)
        .where(
            Fight.fight_fingerprint == fingerprint,
            Fight.is_duplicate.is_(False),
        )
        .order_by(Fight.started_at.asc())
        .limit(1)
    )
    if exclude_fight_id is not None:
        stmt = stmt.where(Fight.id != exclude_fight_id)

    existing_id = (await session.execute(stmt)).scalar_one_or_none()
    if existing_id is not None:
        return FightDedupDecision(
            fingerprint=fingerprint,
            is_duplicate=True,
            duplicate_of_fight_id=existing_id,
        )
    return FightDedupDecision(
        fingerprint=fingerprint,
        is_duplicate=False,
        duplicate_of_fight_id=None,
    )
