"""ARQ 异步日志解析、全链路核心分析与持久化 Worker。

职责（对齐 docs/04 Step 08）：
- 串联 Step 03~07 纯内存管道：解析 -> Parquet L2 -> 反事实/外边际 -> 7 大分析器 -> 评分 -> 战报；
- 若参战角色已导入个人配装（CharacterGearProfile.is_active=True），优先覆盖属性模板注入解析器；
- 接入 fight_fingerprint 去重校验，防止同团重复上传污染 PARSE_BUCKETS 与角色 total_kills；
- 每个处理阶段发布 SSE 进度事件；异常严格捕获并置 Report.status='FAILED'，绝不卡死在 PROCESSING。
"""

from __future__ import annotations

import io
import json
import math
import secrets
import statistics
import string
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

import structlog
from arq.connections import RedisSettings
from arq.cron import cron
from pydantic import ValidationError
from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.core.analyzers import (
    GLOBAL_PARSE_MIN_SAMPLES,
    FightAnalysisBundle,
    GlobalParseContext,
    analyze_buffs,
    analyze_deaths,
    analyze_healing,
    analyze_mechanics,
    analyze_mitigation,
    analyze_rotations,
    analyze_tank,
    build_text_report_summary,
    build_whole_raid_summary,
    diagnose_wipe_root_cause,
    score_fight_participants,
)
from app.core.engine import (
    compute_outer_marginal,
    prepare_fight_arrays,
    run_counterfactual_analysis,
)
from app.core.metadata import PatchMetadata, PriorStatsSnapshot, load_patch_metadata
from app.core.parser import (
    DecompressionLimitExceededError,
    LogInputSource,
    ParsedFight,
    parse_and_assemble_batch,
)
from app.exceptions import NotFoundError, PayloadTooLargeError
from app.models.database import build_async_engine, build_session_factory
from app.models.orm import (
    CharacterGearProfile,
    CharacterProfile,
    DeathRecordRow,
    Fight,
    FightParticipant,
    MechanicEventRow,
    ParseBucket,
    RaidCampaign,
    Report,
    TankOtEventRow,
)
from app.services.anonymize import ReportAnonymizer
from app.services.dedup import check_fight_dedup
from app.services.storage import (
    ObjectStorageBackend,
    build_parquet_key,
    build_storage,
    validate_decompressed_size,
)
from app.workers.cleanup_worker import run_cold_storage_cleanup

logger = structlog.get_logger(__name__)

_PERCENTILE_KEYS = ("p10", "p25", "p50", "p75", "p90", "p95", "p99")
_MAX_BUCKET_SAMPLES = 2000
_SHORT_CODE_ALPHABET = string.ascii_lowercase + string.digits


def generate_share_short_code(length: int = 10) -> str:
    """生成高容错 URL 友好的报告短链码（供战报二维码直达整本/分 Boss/单波次详情页）。"""
    return "".join(secrets.choice(_SHORT_CODE_ALPHABET) for _ in range(length))


@dataclass(frozen=True, slots=True)
class ParseProgressEvent:
    """异步解析阶段进度事件（用于 Redis Pub/Sub SSE 推送与测试断言）。"""

    report_id: uuid.UUID
    stage: str
    progress_pct: int
    message: str
    fight_count: int = 0

    def to_json(self) -> str:
        return json.dumps(
            {
                "report_id": str(self.report_id),
                "stage": self.stage,
                "progress_pct": self.progress_pct,
                "message": self.message,
                "fight_count": self.fight_count,
            },
            ensure_ascii=False,
        )


ProgressCallback = Callable[[ParseProgressEvent], Awaitable[None]]


class RedisProgressPublisher:
    """将解析进度推送至 Redis Pub/Sub 通道与最近状态键，供 FastAPI SSE 端点实时消费。"""

    def __init__(self, redis_client: Redis) -> None:
        self._redis = redis_client

    async def __call__(self, event: ParseProgressEvent) -> None:
        payload = event.to_json()
        channel = f"jx3logs:report:{event.report_id}:progress"
        status_key = f"jx3logs:report:{event.report_id}:status"
        await self._redis.set(status_key, payload, ex=3600)
        await self._redis.publish(channel, payload)


@dataclass(frozen=True, slots=True)
class ParseJobSummary:
    """单次异步解析任务完成摘要。"""

    report_id: uuid.UUID
    status: str
    total_fights: int
    duplicate_fights: int
    new_unique_kills: int


async def _emit(cb: ProgressCallback | None, event: ParseProgressEvent) -> None:
    if cb is not None:
        await cb(event)


def _gear_tier_bucket(gear_score: int) -> int:
    """按 5000 装分粒度归一化装分档位（0 表示未记录装分）。"""
    if gear_score <= 0:
        return 0
    return (gear_score // 5000) * 5000


def _compute_percentiles(values: list[float]) -> dict[str, object]:
    """根据有序或无序样本计算 P10~P99 百分位并保留受限样本池用于增量更新。"""
    if not values:
        return {"samples": []}
    ordered = sorted(float(v) for v in values)
    n = len(ordered)

    def _at(pct: float) -> float:
        if n == 1:
            return round(ordered[0], 2)
        pos = (pct / 100.0) * (n - 1)
        lo = math.floor(pos)
        hi = math.ceil(pos)
        if lo == hi:
            return round(ordered[lo], 2)
        frac = pos - lo
        return round(ordered[lo] * (1.0 - frac) + ordered[hi] * frac, 2)

    kept_samples = ordered[-_MAX_BUCKET_SAMPLES:]
    return {
        "p10": _at(10.0),
        "p25": _at(25.0),
        "p50": _at(50.0),
        "p75": _at(75.0),
        "p90": _at(90.0),
        "p95": _at(95.0),
        "p99": _at(99.0),
        "samples": [round(v, 2) for v in kept_samples],
    }


def _estimate_percentile_rank(bucket_data: dict[str, object], value: float) -> float | None:
    """根据 ParseBucket 中记录的样本池估算当前数值的全站百分位（0~100）。"""
    raw_samples = bucket_data.get("samples")
    if not isinstance(raw_samples, list) or not raw_samples:
        return None
    numeric = [float(x) for x in raw_samples if isinstance(x, int | float)]
    if not numeric:
        return None
    less_or_eq = sum(1 for item in numeric if item <= value)
    return round(min(100.0, max(0.0, (less_or_eq / len(numeric)) * 100.0)), 2)


async def _load_active_imported_gear(
    session: AsyncSession,
    patch_version: str,
) -> dict[tuple[str, str], PriorStatsSnapshot]:
    """加载指定版本下所有已激活的角色导入配装，供解析器优先级 1 注入属性快照。"""
    stmt = (
        select(CharacterProfile.server_name, CharacterProfile.character_name, CharacterGearProfile)
        .join(CharacterGearProfile, CharacterGearProfile.character_id == CharacterProfile.id)
        .where(
            CharacterGearProfile.patch_version == patch_version,
            CharacterGearProfile.is_active.is_(True),
        )
    )
    rows = (await session.execute(stmt)).all()
    imported_map: dict[tuple[str, str], PriorStatsSnapshot] = {}
    for server_name, character_name, gear_row in rows:
        try:
            snapshot = PriorStatsSnapshot.model_validate(gear_row.stats_snapshot)
        except ValidationError:
            continue
        imported_map[(server_name, character_name)] = snapshot
        # 同时兼容日志缺少区服时以 ("", character_name) 查找
        imported_map.setdefault(("", character_name), snapshot)
    return imported_map


async def _upsert_character_profile(
    session: AsyncSession,
    *,
    server_name: str,
    character_name: str,
    kungfu_id: int,
    increment_kill: bool,
    rdps_parse: float | None,
    ehps_parse: float | None,
    seen_at: datetime,
) -> CharacterProfile:
    """创建或更新角色个人档案（仅对非重复击杀场次累加 total_kills 与积分）。"""
    resolved_server = server_name.strip() or "未知区服"
    stmt = select(CharacterProfile).where(
        CharacterProfile.server_name == resolved_server,
        CharacterProfile.character_name == character_name,
    )
    profile = (await session.execute(stmt)).scalar_one_or_none()
    if profile is None:
        profile = CharacterProfile(
            server_name=resolved_server,
            character_name=character_name,
            main_kungfu_id=kungfu_id,
            all_star_points=0.0,
            median_parse=0.0,
            total_kills=0,
            is_hidden_opt_out=False,
            last_seen_at=seen_at,
        )
        session.add(profile)
        await session.flush()

    profile.last_seen_at = seen_at
    if kungfu_id > 0:
        profile.main_kungfu_id = kungfu_id

    if increment_kill:
        profile.total_kills += 1
        parse_val = rdps_parse if rdps_parse is not None else ehps_parse
        if parse_val is not None:
            # 简明全明星积分与中位分位增量更新（在 Step 09 角色聚合接口中可精细化分首领重算）
            profile.all_star_points = round(profile.all_star_points + parse_val, 2)
            if profile.median_parse <= 0.0:
                profile.median_parse = round(parse_val, 2)
            else:
                profile.median_parse = round(
                    statistics.median([profile.median_parse, parse_val]), 2
                )

    return profile


async def _get_or_create_parse_bucket(
    session: AsyncSession,
    *,
    patch_version: str,
    boss_id: int,
    difficulty: str,
    kungfu_id: int,
    gear_tier: int,
) -> ParseBucket:
    stmt = select(ParseBucket).where(
        ParseBucket.patch_version == patch_version,
        ParseBucket.boss_id == boss_id,
        ParseBucket.difficulty == difficulty,
        ParseBucket.kungfu_id == kungfu_id,
        ParseBucket.gear_tier == gear_tier,
    )
    bucket = (await session.execute(stmt)).scalar_one_or_none()
    if bucket is None:
        bucket = ParseBucket(
            patch_version=patch_version,
            boss_id=boss_id,
            difficulty=difficulty,
            kungfu_id=kungfu_id,
            gear_tier=gear_tier,
            sample_count=0,
            rdps_percentiles={"samples": []},
            ndps_percentiles={"samples": []},
            ehps_percentiles={"samples": []},
        )
        session.add(bucket)
        await session.flush()
    return bucket


def _append_bucket_sample(
    existing_dict: dict[str, object],
    value: float,
) -> dict[str, object]:
    raw = existing_dict.get("samples")
    samples: list[float] = (
        [float(x) for x in raw if isinstance(x, int | float)] if isinstance(raw, list) else []
    )
    samples.append(round(float(value), 2))
    return _compute_percentiles(samples)


def _serialize_parquet_bytes(fight: ParsedFight) -> bytes:
    """将标准化事件 DataFrame 压缩序列化为 Zstd Parquet 字节流。"""
    buf = io.BytesIO()
    fight.events.write_parquet(buf, compression="zstd")
    return buf.getvalue()


def _extract_player_anon_map_for_fight(
    fight: ParsedFight,
    anonymizer: ReportAnonymizer,
) -> dict[int, str]:
    return {p.player_id: anonymizer.label_for(p.name) for p in fight.players}


async def process_report_job(
    session: AsyncSession,
    storage: ObjectStorageBackend,
    *,
    report_id: uuid.UUID,
    raw_keys: Sequence[str] | None = None,
    settings: Settings | None = None,
    progress_cb: ProgressCallback | None = None,
) -> ParseJobSummary:
    """执行完整报告异步解析、分析计算、去重判定与 PostgreSQL 落库。"""
    cfg = settings or get_settings()
    report = (
        await session.execute(select(Report).where(Report.id == report_id))
    ).scalar_one_or_none()
    if report is None:
        raise NotFoundError(f"未找到报告记录：{report_id}")

    report.status = "PROCESSING"
    report.error_summary = None
    await session.flush()

    await _emit(
        progress_cb,
        ParseProgressEvent(
            report_id=report.id,
            stage="DOWNLOADING",
            progress_pct=10,
            message="正在从对象存储读取上传的战斗日志",
        ),
    )

    try:
        resolved_keys: list[str]
        if raw_keys is not None:
            resolved_keys = [k.strip() for k in raw_keys if k.strip()]
        elif report.raw_oss_key:
            resolved_keys = [k.strip() for k in report.raw_oss_key.split(",") if k.strip()]
        else:
            raise ValueError("报告缺少待解析的原始日志对象键")

        if not resolved_keys:
            raise ValueError("报告原始日志对象键列表为空")

        max_decompressed_bytes = cfg.max_decompressed_mb * 1024 * 1024
        sources: list[LogInputSource] = []
        for obj_key in resolved_keys:
            raw_bytes = await storage.get_bytes(obj_key)
            source_name = obj_key.rsplit("/", maxsplit=1)[-1]
            # 二次流式防压缩炸弹校验（兜底防止绕过上传接口直接投递恶意压缩包）
            validate_decompressed_size(
                raw_bytes,
                filename=source_name,
                max_decompressed_bytes=max_decompressed_bytes,
            )
            sources.append(LogInputSource(source=raw_bytes, source_name=source_name))

        metadata: PatchMetadata = load_patch_metadata(report.patch_version)
        imported_gear_map = await _load_active_imported_gear(session, report.patch_version)

        await _emit(
            progress_cb,
            ParseProgressEvent(
                report_id=report.id,
                stage="PARSING",
                progress_pct=25,
                message="正在流式解析日志并自动拼装副本首领进度",
            ),
        )

        assemblies = parse_and_assemble_batch(
            sources,
            metadata=metadata,
            imported_gear_map=imported_gear_map,
            max_decompressed_bytes=max_decompressed_bytes,
        )
        all_fights: list[ParsedFight] = [
            fight for assembly in assemblies for fight in assembly.fights
        ]

        if not all_fights:
            raise ValueError("日志中未识别出有效首领战斗场次")

        # 依据全报告所有参战成员构建跨场次确定性脱敏映射
        cross_fight_pairs: list[tuple[str, int]] = []
        for fight in all_fights:
            for player in fight.players:
                cross_fight_pairs.append((player.name, player.kungfu_id))
        anonymizer = ReportAnonymizer(cross_fight_pairs, metadata=metadata)

        # 同步报告的 raid_id 为首个有效拼装副本 ID，并确保具备唯一短链码
        report.raid_id = assemblies[0].raid_id
        if not report.share_short_code:
            report.share_short_code = generate_share_short_code()

        duplicate_count = 0
        new_unique_kills = 0
        total_fights = len(all_fights)
        analyzed_bundles: list[FightAnalysisBundle] = []
        report_anon_id_map: dict[int, str] = {}

        for idx, parsed_fight in enumerate(all_fights, start=1):
            base_pct = 30 + int((idx - 1) / max(1, total_fights) * 60)
            await _emit(
                progress_cb,
                ParseProgressEvent(
                    report_id=report.id,
                    stage="ENGINE_COMPUTE",
                    progress_pct=min(85, base_pct),
                    message=(
                        f"正在计算第 {idx}/{total_fights} 场（{parsed_fight.boss_name}）反事实指标"
                    ),
                    fight_count=total_fights,
                ),
            )

            # 1. 去重查验（fight_fingerprint）
            dedup = await check_fight_dedup(session, parsed_fight.fight_fingerprint)
            if dedup.is_duplicate:
                duplicate_count += 1

            # 2. 序列化 L2 Parquet 快照并写入存储
            fight_uuid = uuid.uuid4()
            parquet_key = build_parquet_key(report.id, fight_uuid)
            await storage.put_bytes(
                parquet_key,
                _serialize_parquet_bytes(parsed_fight),
                content_type="application/octet-stream",
            )

            # 3. Step 04 反事实与外边际引擎
            prep = prepare_fight_arrays(parsed_fight, metadata=metadata)
            cf_result = run_counterfactual_analysis(prep)
            om_result = compute_outer_marginal(prep, cf_result)
            om_by_pid = {m.player_id: m for m in om_result.player_metrics}

            # 4. Step 05 & 06 全部 7 大分析器 + 双模式文字战报
            deaths_res = analyze_deaths(
                parsed_fight.events,
                parsed_fight.players,
                metadata,
                boss_id=parsed_fight.boss_id,
                fight_duration_ms=parsed_fight.duration_ms,
            )
            healing_res = analyze_healing(
                parsed_fight.events,
                parsed_fight.players,
                metadata,
                boss_id=parsed_fight.boss_id,
                fight_duration_ms=parsed_fight.duration_ms,
            )
            mitigation_res = analyze_mitigation(
                parsed_fight.events,
                parsed_fight.players,
                metadata,
                boss_id=parsed_fight.boss_id,
                fight_duration_ms=parsed_fight.duration_ms,
            )
            buffs_res = analyze_buffs(
                parsed_fight.events,
                parsed_fight.players,
                metadata,
                fight_duration_ms=parsed_fight.duration_ms,
                invuln_intervals_ms=parsed_fight.invuln_intervals_ms,
            )
            mechanics_res = analyze_mechanics(
                parsed_fight.events,
                parsed_fight.players,
                metadata,
                boss_id=parsed_fight.boss_id,
                fight_duration_ms=parsed_fight.duration_ms,
            )
            rotation_res = analyze_rotations(
                parsed_fight.events,
                parsed_fight.players,
                metadata,
                fight_duration_ms=parsed_fight.duration_ms,
                invuln_intervals_ms=parsed_fight.invuln_intervals_ms,
            )
            tank_res = analyze_tank(
                parsed_fight.events,
                parsed_fight.players,
                metadata,
                boss_id=parsed_fight.boss_id,
                fight_duration_ms=parsed_fight.duration_ms,
            )

            anon_id_map = _extract_player_anon_map_for_fight(parsed_fight, anonymizer)
            report_anon_id_map.update(anon_id_map)
            real_wipe_cause = diagnose_wipe_root_cause(
                parsed_fight,
                death_result=deaths_res,
                mechanics_result=mechanics_res,
                anon_name_map=None,
            )
            anon_wipe_cause = diagnose_wipe_root_cause(
                parsed_fight,
                death_result=deaths_res,
                mechanics_result=mechanics_res,
                anon_name_map=anon_id_map,
            )
            real_summary = build_text_report_summary(
                parsed_fight,
                cf_result,
                om_result,
                death_result=deaths_res,
                healing_result=healing_res,
                mitigation_result=mitigation_res,
                mechanics_result=mechanics_res,
                anon_name_map=None,
            )
            anon_summary = build_text_report_summary(
                parsed_fight,
                cf_result,
                om_result,
                death_result=deaths_res,
                healing_result=healing_res,
                mitigation_result=mitigation_res,
                mechanics_result=mechanics_res,
                anon_name_map=anon_id_map,
            )

            # 5. 查询现存 ParseBucket 构建全站分位上下文并执行 Step 07 三职责评分
            healer_by_pid = {h.player_id: h for h in healing_res.healers}
            mit_by_pid = {m.player_id: m for m in mitigation_res.provider_summaries}
            burst_by_pid = {b.player_id: b for b in buffs_res.burst_alignments}
            rot_by_pid = rotation_res.reports_by_player
            avoid_by_pid = {a.player_id: a for a in mechanics_res.avoidable_board}

            global_parse_ctx: dict[int, GlobalParseContext] = {}
            player_parse_estimates: dict[int, tuple[float | None, float | None, float | None]] = {}

            for player in parsed_fight.players:
                tier = _gear_tier_bucket(player.gear_score)
                bucket_stmt = select(ParseBucket).where(
                    ParseBucket.patch_version == report.patch_version,
                    ParseBucket.boss_id == parsed_fight.boss_id,
                    ParseBucket.difficulty == parsed_fight.difficulty,
                    ParseBucket.kungfu_id == player.kungfu_id,
                    ParseBucket.gear_tier == tier,
                )
                existing_bucket = (await session.execute(bucket_stmt)).scalar_one_or_none()
                om_metric = om_by_pid.get(player.player_id)
                heal_metric = healer_by_pid.get(player.player_id)

                rdps_p: float | None = None
                ndps_p: float | None = None
                ehps_p: float | None = None
                sample_cnt = existing_bucket.sample_count if existing_bucket is not None else 0

                if existing_bucket is not None and sample_cnt >= GLOBAL_PARSE_MIN_SAMPLES:
                    if om_metric is not None:
                        rdps_p = _estimate_percentile_rank(
                            existing_bucket.rdps_percentiles, om_metric.rdps
                        )
                        ndps_p = _estimate_percentile_rank(
                            existing_bucket.ndps_percentiles, om_metric.ndps
                        )
                    if heal_metric is not None:
                        ehps_p = _estimate_percentile_rank(
                            existing_bucket.ehps_percentiles, heal_metric.ehps
                        )

                global_parse_ctx[player.player_id] = GlobalParseContext(
                    rdps_parse=rdps_p,
                    ehps_parse=ehps_p,
                    sample_count=sample_cnt,
                )
                player_parse_estimates[player.player_id] = (rdps_p, ndps_p, ehps_p)

            scoring_res = score_fight_participants(
                parsed_fight,
                cf_result,
                om_result,
                death_result=deaths_res,
                healing_result=healing_res,
                mitigation_result=mitigation_res,
                buff_result=buffs_res,
                mechanics_result=mechanics_res,
                rotation_result=rotation_res,
                tank_result=tank_res,
                metadata=metadata,
                global_parse_by_player=global_parse_ctx,
            )

            # 6. 持久化 Fight 主记录（含 pull_outcome、先手开怪与灭团/拉脱主因）
            analyzed_bundles.append(
                FightAnalysisBundle(
                    fight=parsed_fight,
                    cf_result=cf_result,
                    om_result=om_result,
                    death_result=deaths_res,
                    healing_result=healing_res,
                    mitigation_result=mitigation_res,
                    buff_result=buffs_res,
                    mechanics_result=mechanics_res,
                    tank_result=tank_res,
                    scoring_result=scoring_res,
                    wipe_root_cause=real_wipe_cause,
                )
            )
            started_dt = datetime.fromtimestamp(parsed_fight.started_unix_ts, tz=UTC)
            wipe_cause_payload: dict[str, object] = {}
            if real_wipe_cause is not None and anon_wipe_cause is not None:
                wipe_cause_payload = {
                    "real": real_wipe_cause.to_dict(),
                    "anon": anon_wipe_cause.to_dict(),
                }
            fight_row = Fight(
                id=fight_uuid,
                report_id=report.id,
                raid_id=parsed_fight.raid_id,
                boss_index=parsed_fight.boss_index,
                boss_id=parsed_fight.boss_id,
                boss_name=parsed_fight.boss_name,
                difficulty=parsed_fight.difficulty,
                pull_number=parsed_fight.pull_number,
                campaign_pull_number=parsed_fight.pull_number,
                pull_outcome=parsed_fight.pull_outcome,
                is_reset_wipe=parsed_fight.is_reset_wipe,
                is_kill=parsed_fight.is_kill,
                first_puller_name=parsed_fight.first_puller_name,
                wipe_root_cause=wipe_cause_payload,
                duration_ms=parsed_fight.duration_ms,
                active_duration_ms=parsed_fight.active_duration_ms,
                boss_hp_left_pct=parsed_fight.boss_hp_left_pct,
                max_phase_reached=parsed_fight.max_phase_reached,
                total_raid_damage=int(round(float(cf_result.obs_damage.sum()))),
                fight_fingerprint=parsed_fight.fight_fingerprint,
                is_duplicate=dedup.is_duplicate,
                duplicate_of_fight_id=dedup.duplicate_of_fight_id,
                parquet_oss_key=parquet_key,
                text_report_cache={
                    "real": real_summary.full_text,
                    "anon": anon_summary.full_text,
                    "headline_real": real_summary.headline,
                    "headline_anon": anon_summary.headline,
                },
                started_at=started_dt,
            )
            session.add(fight_row)
            await session.flush()

            should_count_global = (
                dedup.should_update_global_stats
                and parsed_fight.pull_outcome == "KILL"
                and parsed_fight.is_kill
                and not parsed_fight.is_reset_wipe
            )
            if should_count_global:
                new_unique_kills += 1

            # 7. 持久化 FightParticipant，并按去重规则决定是否累加 ParseBucket 与角色击杀数
            for player in parsed_fight.players:
                om_m = om_by_pid.get(player.player_id)
                heal_m = healer_by_pid.get(player.player_id)
                mit_m = mit_by_pid.get(player.player_id)
                burst_m = burst_by_pid.get(player.player_id)
                rot_m = rot_by_pid.get(player.player_id)
                avoid_m = avoid_by_pid.get(player.player_id)
                score_card = scoring_res.scores_by_player.get(player.player_id)
                rdps_p, ndps_p, ehps_p = player_parse_estimates[player.player_id]

                profile = await _upsert_character_profile(
                    session,
                    server_name=player.server_name,
                    character_name=player.name,
                    kungfu_id=player.kungfu_id,
                    increment_kill=should_count_global,
                    rdps_parse=rdps_p,
                    ehps_parse=ehps_p,
                    seen_at=started_dt,
                )

                score_breakdown_dict: dict[str, object] = {}
                if score_card is not None:
                    score_breakdown_dict = {
                        "preset_key": scoring_res.preset_key,
                        "benchmark_mode_used": score_card.benchmark_mode_used,
                        "fallback_to_raid_relative": score_card.fallback_to_raid_relative,
                        "is_role_mvp": score_card.is_role_mvp,
                        "raw_weighted_score": score_card.raw_weighted_score,
                        "applied_penalty": score_card.applied_penalty,
                        "radar_dimensions": [
                            {
                                "key": dim.key,
                                "label": dim.label,
                                "weight": dim.weight,
                                "score": dim.score,
                                "weighted_contribution": dim.weighted_contribution,
                            }
                            for dim in score_card.radar_dimensions
                        ],
                        "items": [
                            {
                                "dimension_key": item.dimension_key,
                                "reason": item.reason,
                                "raw_metric": item.raw_metric,
                                "score_impact": item.score_impact,
                            }
                            for item in score_card.breakdown
                        ],
                    }

                participant_row = FightParticipant(
                    fight_id=fight_row.id,
                    character_id=profile.id,
                    raw_player_id=player.player_id,
                    player_name=player.name,
                    server_name=player.server_name,
                    anon_label=anonymizer.label_for(player.name),
                    kungfu_id=player.kungfu_id,
                    role=player.role,
                    party_id=player.party_id,
                    gear_score=player.gear_score,
                    excluded_from_omdps=False,
                    ndps=om_m.ndps if om_m is not None else 0.0,
                    pdps=om_m.pdps if om_m is not None else 0.0,
                    rdps=om_m.rdps if om_m is not None else 0.0,
                    imdps=om_m.imdps if om_m is not None else 0.0,
                    omdps=om_m.omdps if om_m is not None else 0.0,
                    raw_hps=heal_m.raw_hps if heal_m is not None else 0.0,
                    ehps=heal_m.ehps if heal_m is not None else 0.0,
                    overheal_pct=heal_m.overheal_pct if heal_m is not None else 0.0,
                    critical_heal=(float(heal_m.low_hp_heal_amount) if heal_m is not None else 0.0),
                    lifesaving_heal_count=(
                        heal_m.lifesaving_heal_count if heal_m is not None else 0
                    ),
                    mitigated_dmg=mit_m.total_mitigated_dmg if mit_m is not None else 0.0,
                    lifesaving_mit_count=(
                        mit_m.lifesaving_mitigation_count if mit_m is not None else 0
                    ),
                    burst_align_score=burst_m.alignment_score if burst_m is not None else 0.0,
                    gcd_idle_pct=rot_m.gcd_idle_pct if rot_m is not None else 0.0,
                    crit_z_score=rot_m.crit_luck.z_score if rot_m is not None else 0.0,
                    dot_uptime_pct=(
                        statistics.fmean([d.effective_uptime_pct for d in rot_m.dot_diagnostics])
                        if rot_m is not None and rot_m.dot_diagnostics
                        else 0.0
                    ),
                    avoidable_hits=avoid_m.hit_count if avoid_m is not None else 0,
                    avoidable_dmg=avoid_m.total_damage if avoid_m is not None else 0,
                    rdps_parse=rdps_p,
                    ndps_parse=ndps_p,
                    ehps_parse=ehps_p,
                    weighted_score=score_card.total_score if score_card is not None else 0.0,
                    score_grade=score_card.grade if score_card is not None else "C",
                    score_breakdown=score_breakdown_dict,
                )
                session.add(participant_row)

                # 去重严格守卫：重复战斗或未击杀场次严禁污染 ParseBucket
                if should_count_global:
                    bucket = await _get_or_create_parse_bucket(
                        session,
                        patch_version=report.patch_version,
                        boss_id=parsed_fight.boss_id,
                        difficulty=parsed_fight.difficulty,
                        kungfu_id=player.kungfu_id,
                        gear_tier=_gear_tier_bucket(player.gear_score),
                    )
                    bucket.sample_count += 1
                    bucket.rdps_percentiles = _append_bucket_sample(
                        bucket.rdps_percentiles,
                        om_m.rdps if om_m is not None else 0.0,
                    )
                    bucket.ndps_percentiles = _append_bucket_sample(
                        bucket.ndps_percentiles,
                        om_m.ndps if om_m is not None else 0.0,
                    )
                    bucket.ehps_percentiles = _append_bucket_sample(
                        bucket.ehps_percentiles,
                        heal_m.ehps if heal_m is not None else 0.0,
                    )

            # 8. 持久化死亡记录、机制事件与坦克 OT 记录
            player_name_by_id = {p.player_id: p.name for p in parsed_fight.players}
            for death in deaths_res.deaths:
                session.add(
                    DeathRecordRow(
                        fight_id=fight_row.id,
                        player_name=death.player_name,
                        anon_label=anonymizer.label_for(death.player_name),
                        death_order=death.death_order,
                        death_time_ms=death.death_time_ms,
                        killing_skill=f"skill_{death.killing_skill_id}",
                        diagnosis_tags=list(death.diagnosis_tags),
                        recap_events=[
                            {
                                "ts_ms": ev.ts_ms,
                                "relative_ms": ev.relative_ms,
                                "category": ev.category,
                                "source_name": player_name_by_id.get(
                                    ev.source_id, f"entity_{ev.source_id}"
                                ),
                                "skill_id": ev.skill_id,
                                "raw_val": ev.raw_val,
                                "eff_val": ev.eff_val,
                                "hp_after": ev.hp_after,
                                "hp_pct_after": ev.hp_pct_after,
                            }
                            for ev in death.recap_events
                        ],
                    )
                )

            for avoid in mechanics_res.avoidable_board:
                session.add(
                    MechanicEventRow(
                        fight_id=fight_row.id,
                        category="AVOIDABLE",
                        player_name=avoid.player_name,
                        anon_label=anonymizer.label_for(avoid.player_name),
                        ts_ms=0,
                        skill_id=0,
                        delay_ms=0,
                        value=avoid.total_damage,
                        meta={
                            "hit_count": avoid.hit_count,
                            "skill_breakdown": dict(avoid.hits_by_skill),
                        },
                    )
                )

            for intr in mechanics_res.interrupt_records:
                session.add(
                    MechanicEventRow(
                        fight_id=fight_row.id,
                        category="INTERRUPT",
                        player_name=intr.interrupter_name,
                        anon_label=anonymizer.label_for(intr.interrupter_name),
                        ts_ms=intr.ts_ms,
                        skill_id=intr.skill_id,
                        delay_ms=intr.reaction_delay_ms,
                        value=1,
                        meta={"remaining_margin_ms": intr.remaining_margin_ms},
                    )
                )

            for disp in mechanics_res.dispel_records:
                session.add(
                    MechanicEventRow(
                        fight_id=fight_row.id,
                        category="DISPEL",
                        player_name=disp.dispeller_name,
                        anon_label=anonymizer.label_for(disp.dispeller_name),
                        ts_ms=disp.ts_ms,
                        skill_id=disp.buff_id,
                        delay_ms=disp.response_delay_ms,
                        value=1,
                        meta={
                            "buff_name": disp.buff_name,
                            "target_name": disp.target_name,
                            "is_wrong_dispel": disp.is_wrong_dispel,
                        },
                    )
                )

            for ot in tank_res.ot_events:
                session.add(
                    TankOtEventRow(
                        fight_id=fight_row.id,
                        ts_ms=ot.start_ms,
                        duration_ms=ot.duration_ms,
                        victim_name=ot.victim_name,
                        expected_tank=ot.expected_tank_name,
                        damage_taken=ot.damage_taken,
                    )
                )

        # 9. 自动生成并缓存实名 + 匿名双模式整本总体战斗报告（含全波次灭团与拉脱）
        if analyzed_bundles:
            whole_real = build_whole_raid_summary(
                analyzed_bundles,
                metadata=metadata,
                include_wipes=True,
                include_reset_wipes=True,
                anon_name_map=None,
            )
            whole_anon = build_whole_raid_summary(
                analyzed_bundles,
                metadata=metadata,
                include_wipes=True,
                include_reset_wipes=True,
                anon_name_map=report_anon_id_map,
            )
            report.raid_summary_cache = {
                "real": whole_real.to_dict(),
                "anon": whole_anon.to_dict(),
            }

        # 10. 若关联了开荒战役，同步刷新已击杀不同首领数量
        if report.campaign_id is not None:
            campaign = (
                await session.execute(
                    select(RaidCampaign).where(RaidCampaign.id == report.campaign_id)
                )
            ).scalar_one_or_none()
            if campaign is not None:
                killed_bosses_stmt = (
                    select(func.count(func.distinct(Fight.boss_index)))
                    .join(Report, Report.id == Fight.report_id)
                    .where(
                        Report.campaign_id == campaign.id,
                        Fight.is_kill.is_(True),
                        Fight.is_reset_wipe.is_(False),
                    )
                )
                campaign.bosses_killed_count = int(
                    (await session.execute(killed_bosses_stmt)).scalar_one() or 0
                )

        report.status = "COMPLETED"
        await session.flush()

        await _emit(
            progress_cb,
            ParseProgressEvent(
                report_id=report.id,
                stage="COMPLETED",
                progress_pct=100,
                message=f"解析完成，共入库 {total_fights} 场战斗（重复场次 {duplicate_count}）",
                fight_count=total_fights,
            ),
        )

        return ParseJobSummary(
            report_id=report.id,
            status="COMPLETED",
            total_fights=total_fights,
            duplicate_fights=duplicate_count,
            new_unique_kills=new_unique_kills,
        )

    except DecompressionLimitExceededError as exc:
        err = PayloadTooLargeError(
            message=f"流式解压超出安全上限（{cfg.max_decompressed_mb}MB），已熔断拦截",
            max_bytes=exc.max_bytes,
        )
        report.status = "FAILED"
        report.error_summary = err.message
        await session.flush()
        await _emit(
            progress_cb,
            ParseProgressEvent(
                report_id=report.id,
                stage="FAILED",
                progress_pct=100,
                message=err.message,
            ),
        )
        raise err from exc

    except PayloadTooLargeError as exc:
        report.status = "FAILED"
        report.error_summary = exc.message
        await session.flush()
        await _emit(
            progress_cb,
            ParseProgressEvent(
                report_id=report.id,
                stage="FAILED",
                progress_pct=100,
                message=exc.message,
            ),
        )
        raise

    except Exception as exc:
        safe_msg = f"日志解析失败：{type(exc).__name__}"
        logger.exception("report_parse_job_failed", report_id=str(report.id))
        report.status = "FAILED"
        report.error_summary = safe_msg
        await session.flush()
        await _emit(
            progress_cb,
            ParseProgressEvent(
                report_id=report.id,
                stage="FAILED",
                progress_pct=100,
                message=safe_msg,
            ),
        )
        raise


async def arq_parse_report(
    ctx: dict[str, object],
    report_id_str: str,
    raw_keys: list[str] | None = None,
) -> dict[str, object]:
    """ARQ 队列执行入口：解析指定报告并推送 Redis SSE 进度。"""
    settings = get_settings()
    engine = build_async_engine(settings.database_url)
    session_factory = build_session_factory(engine)
    storage = build_storage(settings)
    redis_client = Redis.from_url(settings.redis_url, decode_responses=True)
    publisher = RedisProgressPublisher(redis_client)

    _ = ctx
    try:
        async with session_factory() as session:
            try:
                summary = await process_report_job(
                    session,
                    storage,
                    report_id=uuid.UUID(report_id_str),
                    raw_keys=raw_keys,
                    settings=settings,
                    progress_cb=publisher,
                )
                await session.commit()
                return {
                    "report_id": str(summary.report_id),
                    "status": summary.status,
                    "total_fights": summary.total_fights,
                    "duplicate_fights": summary.duplicate_fights,
                    "new_unique_kills": summary.new_unique_kills,
                }
            except Exception:
                # 保留 FAILED 状态提交，防止异常后卡在 PROCESSING
                await session.commit()
                raise
    finally:
        await redis_client.aclose()
        await engine.dispose()


async def arq_cleanup_cold_storage(ctx: dict[str, object]) -> dict[str, int]:
    """ARQ 定时冷清理任务入口（每小时执行一次 L1/L2 过期清理）。"""
    _ = ctx
    settings = get_settings()
    engine = build_async_engine(settings.database_url)
    session_factory = build_session_factory(engine)
    storage = build_storage(settings)
    try:
        async with session_factory() as session:
            stats = await run_cold_storage_cleanup(session, storage, settings=settings)
            await session.commit()
            return {
                "raw_logs_cleaned": stats.raw_logs_cleaned,
                "parquet_files_cleaned": stats.parquet_files_cleaned,
                "db_fights_preserved": stats.db_fights_preserved,
            }
    finally:
        await engine.dispose()


class WorkerSettings:
    """ARQ Worker 运行配置（执行 `uv run arq app.workers.parse_worker.WorkerSettings` 启动）。"""

    functions = [arq_parse_report]
    cron_jobs = [cron(arq_cleanup_cold_storage, minute=15)]
    redis_settings = RedisSettings.from_dsn(get_settings().redis_url)
    max_jobs = 4
    job_timeout = 600
