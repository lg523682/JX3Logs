"""战斗切分器、多文件全通拼装器、助战 NPC 过滤与拉脱/无敌期计算（纯内存核心层）。"""

from __future__ import annotations

import hashlib
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

import polars as pl

from app.core.metadata import (
    BossEntry,
    PatchMetadata,
    PriorStatsSnapshot,
    RaidEntry,
    load_patch_metadata,
)
from app.core.parser.adapters import (
    DEFAULT_MAX_DECOMPRESSED_BYTES,
    iter_event_streams,
)
from app.core.parser.entity_resolver import EntityResolver
from app.core.parser.snapshot_io import empty_canonical_dataframe
from app.core.parser.types import (
    CANONICAL_SCHEMA,
    BossProgressSummary,
    CanonicalEventType,
    EventFlags,
    ParsedFight,
    PullOutcome,
    RaidProgressAssembly,
    RawStreamEvent,
)

DEFAULT_CHUNK_SIZE = 50_000


def compute_fight_fingerprint(
    *,
    boss_id: int,
    started_unix_ts: int,
    player_ids: Sequence[int],
) -> str:
    """生成确定性同场战斗指纹：sha256(boss_id + round(start_ts, 30s) + sorted_player_ids)。"""
    rounded_ts = round(started_unix_ts / 30) * 30
    sorted_ids = ",".join(str(pid) for pid in sorted(set(player_ids)))
    raw = f"{boss_id}:{rounded_ts}:{sorted_ids}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _merge_intervals(intervals: list[tuple[int, int]]) -> tuple[tuple[int, int], ...]:
    """合并重叠的时间区间（毫秒）。"""
    cleaned = sorted((max(0, s), max(0, e)) for s, e in intervals if e > s)
    if not cleaned:
        return ()
    merged: list[tuple[int, int]] = [cleaned[0]]
    for start, end in cleaned[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))
    return tuple(merged)


class _ColumnarEventBuffer:
    """分块列式事件缓冲器：以原始整型列数组暂存并按块转 Polars DataFrame，避免常驻百万 dict。"""

    def __init__(self, chunk_size: int = DEFAULT_CHUNK_SIZE) -> None:
        self._chunk_size = max(1, chunk_size)
        self._chunks: list[pl.DataFrame] = []
        self._frame: list[int] = []
        self._ts_ms: list[int] = []
        self._event_type: list[int] = []
        self._source_id: list[int] = []
        self._raw_source_id: list[int] = []
        self._target_id: list[int] = []
        self._skill_id: list[int] = []
        self._skill_level: list[int] = []
        self._flags: list[int] = []
        self._raw_val: list[int] = []
        self._eff_val: list[int] = []
        self._absorb_val: list[int] = []
        self._absorb_heal_val: list[int] = []
        self._overkill: list[int] = []
        self._hp_deficit: list[int] = []

    def append(
        self,
        *,
        frame: int,
        ts_ms: int,
        event_type: CanonicalEventType,
        source_id: int,
        raw_source_id: int,
        target_id: int,
        skill_id: int,
        skill_level: int,
        flags: int,
        raw_val: int,
        eff_val: int,
        absorb_val: int,
        absorb_heal_val: int,
        overkill: int,
        hp_deficit: int = 0,
    ) -> None:
        self._frame.append(max(0, frame))
        self._ts_ms.append(max(0, ts_ms))
        self._event_type.append(int(event_type))
        self._source_id.append(max(0, source_id))
        self._raw_source_id.append(max(0, raw_source_id))
        self._target_id.append(max(0, target_id))
        self._skill_id.append(max(0, skill_id))
        self._skill_level.append(min(65535, max(0, skill_level)))
        self._flags.append(min(65535, max(0, flags)))
        self._raw_val.append(raw_val)
        self._eff_val.append(eff_val)
        self._absorb_val.append(absorb_val)
        self._absorb_heal_val.append(absorb_heal_val)
        self._overkill.append(overkill)
        self._hp_deficit.append(hp_deficit)

        if len(self._frame) >= self._chunk_size:
            self._flush_chunk()

    def _flush_chunk(self) -> None:
        if not self._frame:
            return
        chunk_df = pl.DataFrame(
            {
                "frame": self._frame,
                "ts_ms": self._ts_ms,
                "event_type": self._event_type,
                "source_id": self._source_id,
                "raw_source_id": self._raw_source_id,
                "target_id": self._target_id,
                "skill_id": self._skill_id,
                "skill_level": self._skill_level,
                "flags": self._flags,
                "raw_val": self._raw_val,
                "eff_val": self._eff_val,
                "absorb_val": self._absorb_val,
                "absorb_heal_val": self._absorb_heal_val,
                "overkill": self._overkill,
                "hp_deficit": self._hp_deficit,
            },
            schema=CANONICAL_SCHEMA,
        )
        self._chunks.append(chunk_df)
        self._frame.clear()
        self._ts_ms.clear()
        self._event_type.clear()
        self._source_id.clear()
        self._raw_source_id.clear()
        self._target_id.clear()
        self._skill_id.clear()
        self._skill_level.clear()
        self._flags.clear()
        self._raw_val.clear()
        self._eff_val.clear()
        self._absorb_val.clear()
        self._absorb_heal_val.clear()
        self._overkill.clear()
        self._hp_deficit.clear()

    def build_dataframe(self) -> pl.DataFrame:
        self._flush_chunk()
        if not self._chunks:
            return empty_canonical_dataframe()
        if len(self._chunks) == 1:
            return self._chunks[0]
        return pl.concat(self._chunks, rechunk=True)


class _ActiveFightAccumulator:
    """单场战斗流式聚合状态机。"""

    def __init__(
        self,
        metadata: PatchMetadata,
        *,
        source_name: str,
        start_ts_ms: int,
        start_unix_ts: int,
        hint_boss_id: int,
        imported_gear_map: dict[tuple[str, str], PriorStatsSnapshot] | None,
        chunk_size: int,
    ) -> None:
        self._metadata = metadata
        self._source_name = source_name
        self._start_ts_ms = start_ts_ms
        self._start_unix_ts = start_unix_ts
        self._last_ts_ms = start_ts_ms
        self._hint_boss_id = hint_boss_id

        # 汇总所有配置副本的助战 NPC 白名单（确保老 5 李复/玄天剑符等第一时间被识别）
        all_helpers: set[str] = set()
        for raid in metadata.raid_registry.raids:
            all_helpers.update(raid.friendly_helper_npcs)
        self._resolver = EntityResolver(
            metadata,
            helper_npc_names=frozenset(all_helpers),
            imported_gear_map=imported_gear_map,
        )
        self._buffer = _ColumnarEventBuffer(chunk_size=chunk_size)

        self._boss_match: tuple[RaidEntry, BossEntry] | None = None
        self._boss_runtime_ids: set[int] = set()
        if hint_boss_id > 0:
            self._boss_match = metadata.get_boss_info(hint_boss_id)

        self._is_kill = False
        self._boss_hp_left_pct = 100.0
        self._max_phase = "P1"
        self._total_raid_damage = 0
        self._event18_first_puller_id: int | None = None
        self._combat_first_puller_id: int | None = None
        self._invuln_open_start: dict[tuple[int, int], int] = {}
        self._invuln_intervals: list[tuple[int, int]] = []
        self._invuln_buff_ids: frozenset[int] = self._resolve_invuln_buff_ids()
        self._avoidable_skill_ids: frozenset[int] = self._resolve_avoidable_skill_ids()
        self._penetrate_skill_ids: frozenset[int] = self._resolve_penetrate_skill_ids()

    def _resolve_invuln_buff_ids(self) -> frozenset[int]:
        if self._boss_match is None:
            return frozenset()
        enc = self._metadata.get_encounter(self._boss_match[1].boss_id)
        return frozenset(enc.invuln_buff_ids) if enc is not None else frozenset()

    def _resolve_avoidable_skill_ids(self) -> frozenset[int]:
        if self._boss_match is None:
            return frozenset()
        enc = self._metadata.get_encounter(self._boss_match[1].boss_id)
        if enc is None:
            return frozenset()
        return frozenset(rule.skill_id for rule in enc.avoidable_skills)

    def _resolve_penetrate_skill_ids(self) -> frozenset[int]:
        if self._boss_match is None:
            return frozenset()
        enc = self._metadata.get_encounter(self._boss_match[1].boss_id)
        return frozenset(enc.penetrate_skill_ids) if enc is not None else frozenset()

    def _bind_boss_if_matched(self, template_id: int, runtime_id: int) -> None:
        info = self._metadata.get_boss_info(template_id)
        if info is None:
            return
        if self._boss_match is None:
            self._boss_match = info
            self._invuln_buff_ids = self._resolve_invuln_buff_ids()
            self._avoidable_skill_ids = self._resolve_avoidable_skill_ids()
            self._penetrate_skill_ids = self._resolve_penetrate_skill_ids()
        if info[1].boss_id == self._boss_match[1].boss_id and runtime_id > 0:
            self._boss_runtime_ids.add(runtime_id)

    def _rel_ts(self, ts_ms: int) -> int:
        return max(0, ts_ms - self._start_ts_ms)

    def _rel_frame(self, ts_ms: int) -> int:
        return (self._rel_ts(ts_ms) * self._metadata.level_constants.logic_fps) // 1000

    def consume(self, event: RawStreamEvent) -> None:
        """流式消费单条原始事件，更新实体状态并将战斗事件写入列式缓冲。"""
        if event.ts_ms > self._last_ts_ms:
            self._last_ts_ms = event.ts_ms

        rel_ts = self._rel_ts(event.ts_ms)
        rel_frame = self._rel_frame(event.ts_ms)
        etype = event.raw_event_type

        if etype == 1 and event.sub_type == "FIGHT_END":
            if event.result == "KILL":
                self._is_kill = True
                self._boss_hp_left_pct = 0.0
            else:
                self._boss_hp_left_pct = min(self._boss_hp_left_pct, event.boss_hp_left_pct)
            if event.phase:
                self._max_phase = event.phase
            if event.boss_id > 0 and self._boss_match is None:
                self._bind_boss_if_matched(event.boss_id, 0)
            return

        if etype == 2:
            self._resolver.register_player(
                player_id=event.entity_id or event.source_id,
                name=event.entity_name,
                server_name=event.server_name,
                kungfu_id=event.kungfu_id,
                gear_score=event.gear_score,
                max_hp=event.max_hp,
                stats_payload=event.stats_payload,
            )
            return

        if etype == 6:
            npc_id = event.entity_id or event.source_id
            self._resolver.register_npc(
                entity_id=npc_id,
                template_id=event.template_id,
                name=event.entity_name,
                owner_id=event.owner_id,
            )
            self._bind_boss_if_matched(event.template_id, npc_id)
            if self._resolver.is_helper_npc(npc_id):
                return
            self._buffer.append(
                frame=rel_frame,
                ts_ms=rel_ts,
                event_type=CanonicalEventType.UNIT_SPAWN,
                source_id=self._resolver.resolve_owner(npc_id),
                raw_source_id=npc_id,
                target_id=event.template_id,
                skill_id=0,
                skill_level=1,
                flags=0,
                raw_val=0,
                eff_val=0,
                absorb_val=0,
                absorb_heal_val=0,
                overkill=0,
            )
            return

        if etype == 13:
            if self._resolver.is_helper_npc(event.source_id) or self._resolver.is_helper_npc(
                event.target_id
            ):
                return
            resolved_src = self._resolver.resolve_owner(event.source_id)
            self._resolver.observe_buff_event(
                frame=rel_frame,
                ts_ms=rel_ts,
                source_id=resolved_src,
                target_id=event.target_id,
                buff_id=event.skill_id,
                is_delete=event.is_delete,
            )
            # Boss 无敌期区间追踪
            if (
                event.target_id in self._boss_runtime_ids
                and event.skill_id in self._invuln_buff_ids
            ):
                inv_key = (event.target_id, event.skill_id)
                if not event.is_delete:
                    self._invuln_open_start.setdefault(inv_key, rel_ts)
                elif inv_key in self._invuln_open_start:
                    start_t = self._invuln_open_start.pop(inv_key)
                    if rel_ts > start_t:
                        self._invuln_intervals.append((start_t, rel_ts))

            canonical_type = (
                CanonicalEventType.BUFF_REMOVE
                if event.is_delete
                else (
                    CanonicalEventType.BUFF_REFRESH
                    if event.sub_type == "BUFF_REFRESH"
                    else CanonicalEventType.BUFF_ADD
                )
            )
            self._buffer.append(
                frame=rel_frame,
                ts_ms=rel_ts,
                event_type=canonical_type,
                source_id=resolved_src,
                raw_source_id=event.source_id,
                target_id=event.target_id,
                skill_id=event.skill_id,
                skill_level=event.skill_level,
                flags=event.flags,
                raw_val=0,
                eff_val=0,
                absorb_val=0,
                absorb_heal_val=0,
                overkill=0,
            )
            return

        if etype in (14, 15, 18):
            if event.phase and event.phase > self._max_phase:
                self._max_phase = event.phase
            resolved_src = self._resolver.resolve_owner(event.source_id)
            if etype == 18 and self._event18_first_puller_id is None:
                if resolved_src in self._resolver.player_ids:
                    self._event18_first_puller_id = resolved_src
                elif event.target_id in self._resolver.player_ids:
                    self._event18_first_puller_id = event.target_id
            self._buffer.append(
                frame=rel_frame,
                ts_ms=rel_ts,
                event_type=CanonicalEventType.NPC_TALK,
                source_id=resolved_src,
                raw_source_id=event.source_id,
                target_id=event.target_id,
                skill_id=0,
                skill_level=1,
                flags=0,
                raw_val=0,
                eff_val=0,
                absorb_val=0,
                absorb_heal_val=0,
                overkill=0,
            )
            return

        if etype in (19, 20):
            if self._resolver.is_helper_npc(event.source_id):
                return
            if etype == 19:
                canonical_type = CanonicalEventType.CAST_START
            elif event.sub_type == "CAST_INTERRUPT":
                canonical_type = CanonicalEventType.CAST_INTERRUPT
            else:
                canonical_type = CanonicalEventType.CAST_SUCCESS
            self._buffer.append(
                frame=rel_frame,
                ts_ms=rel_ts,
                event_type=canonical_type,
                source_id=self._resolver.resolve_owner(event.source_id),
                raw_source_id=event.source_id,
                target_id=event.target_id,
                skill_id=event.skill_id,
                skill_level=event.skill_level,
                flags=event.flags,
                raw_val=event.raw_val,
                eff_val=0,
                absorb_val=0,
                absorb_heal_val=0,
                overkill=0,
            )
            return

        if etype == 21:
            if self._resolver.is_helper_npc(event.source_id) or self._resolver.is_helper_npc(
                event.target_id
            ):
                return
            resolved_src = self._resolver.resolve_owner(event.source_id)
            is_heal = event.sub_type == "HEAL"
            flags = event.flags
            if not is_heal:
                if event.skill_id in self._avoidable_skill_ids:
                    flags |= int(EventFlags.IS_AVOIDABLE)
                if event.skill_id in self._penetrate_skill_ids:
                    flags |= int(EventFlags.IS_PENETRATE)
                self._resolver.record_damage(source_id=resolved_src, eff_val=event.eff_val)
                if resolved_src in self._resolver.player_ids and event.eff_val > 0:
                    self._total_raid_damage += event.eff_val
                if self._combat_first_puller_id is None:
                    if (
                        resolved_src in self._resolver.player_ids
                        and event.target_id not in self._resolver.player_ids
                    ):
                        self._combat_first_puller_id = resolved_src
                    elif (
                        resolved_src in self._boss_runtime_ids
                        and event.target_id in self._resolver.player_ids
                    ):
                        self._combat_first_puller_id = event.target_id

            canonical_type = CanonicalEventType.HEAL if is_heal else CanonicalEventType.DAMAGE
            self._buffer.append(
                frame=rel_frame,
                ts_ms=rel_ts,
                event_type=canonical_type,
                source_id=resolved_src,
                raw_source_id=event.source_id,
                target_id=event.target_id,
                skill_id=event.skill_id,
                skill_level=event.skill_level,
                flags=flags,
                raw_val=event.raw_val,
                eff_val=event.eff_val,
                absorb_val=event.absorb_val,
                absorb_heal_val=event.absorb_heal_val,
                overkill=event.overkill,
            )
            return

        if etype == 28:
            if self._resolver.is_helper_npc(event.target_id):
                return
            if event.target_id in self._boss_runtime_ids:
                self._is_kill = True
                self._boss_hp_left_pct = 0.0
            else:
                self._resolver.record_death(target_id=event.target_id, ts_ms=rel_ts)

            self._buffer.append(
                frame=rel_frame,
                ts_ms=rel_ts,
                event_type=CanonicalEventType.DEATH,
                source_id=self._resolver.resolve_owner(event.source_id),
                raw_source_id=event.source_id,
                target_id=event.target_id,
                skill_id=event.skill_id,
                skill_level=1,
                flags=event.flags,
                raw_val=event.raw_val,
                eff_val=event.eff_val,
                absorb_val=0,
                absorb_heal_val=0,
                overkill=event.overkill,
            )

    def finalize(self) -> ParsedFight | None:
        """结束本场战斗并输出标准化 ParsedFight；若非已注册首领战则返回 None。"""
        if self._boss_match is None:
            return None

        raid, boss = self._boss_match
        duration_ms = max(0, self._last_ts_ms - self._start_ts_ms)

        # 关闭战斗结束时仍未卸除的 Boss 无敌期区间
        for start_t in self._invuln_open_start.values():
            if duration_ms > start_t:
                self._invuln_intervals.append((start_t, duration_ms))
        self._invuln_open_start.clear()

        merged_invuln = _merge_intervals(self._invuln_intervals)
        invuln_ms = sum(end - start for start, end in merged_invuln)
        active_duration_ms = max(0, duration_ms - invuln_ms)

        hp_loss_pct = max(0.0, 100.0 - self._boss_hp_left_pct)
        is_reset_wipe = (
            not self._is_kill
            and duration_ms < raid.reset_wipe_max_duration_ms
            and hp_loss_pct < raid.reset_wipe_max_hp_loss_pct
        )

        df = self._buffer.build_dataframe()
        helper_ids = self._resolver.helper_npc_ids
        if helper_ids and df.height > 0:
            helper_list = list(helper_ids)
            df = df.filter(
                ~pl.col("raw_source_id").is_in(helper_list)
                & ~pl.col("target_id").is_in(helper_list)
            )

        summon_map = self._resolver.build_summon_map()
        if summon_map and df.height > 0:
            df = df.with_columns(
                pl.col("raw_source_id")
                .replace_strict(summon_map, default=pl.col("source_id"), return_dtype=pl.UInt32)
                .alias("source_id")
            )

        if df.height > 1:
            df = df.sort(["ts_ms", "frame"], maintain_order=True)

        players = self._resolver.finalize_players(duration_ms=duration_ms)
        fingerprint = compute_fight_fingerprint(
            boss_id=boss.boss_id,
            started_unix_ts=self._start_unix_ts,
            player_ids=[p.player_id for p in players],
        )

        pull_outcome: PullOutcome
        if self._is_kill:
            pull_outcome = "KILL"
        elif is_reset_wipe:
            pull_outcome = "RESET_WIPE"
        else:
            pull_outcome = "WIPE"

        first_puller_id = self._event18_first_puller_id or self._combat_first_puller_id
        player_name_by_id = {p.player_id: p.name for p in players}
        first_puller_name = (
            player_name_by_id.get(first_puller_id, "") if first_puller_id is not None else ""
        )

        return ParsedFight(
            raid_id=raid.raid_id,
            raid_name=raid.raid_name,
            difficulty=raid.difficulty,
            boss_index=boss.boss_index,
            boss_id=boss.boss_id,
            boss_name=boss.name,
            pull_number=0,
            is_reset_wipe=is_reset_wipe,
            is_kill=self._is_kill,
            started_unix_ts=self._start_unix_ts,
            duration_ms=duration_ms,
            active_duration_ms=active_duration_ms,
            invuln_intervals_ms=merged_invuln,
            boss_hp_left_pct=0.0 if self._is_kill else round(self._boss_hp_left_pct, 2),
            max_phase_reached=self._max_phase,
            fight_fingerprint=fingerprint,
            total_raid_damage=self._total_raid_damage,
            players=players,
            summon_to_owner=summon_map,
            filtered_helper_npc_ids=helper_ids,
            events=df,
            source_name=self._source_name,
            pull_outcome=pull_outcome,
            first_puller_id=first_puller_id,
            first_puller_name=first_puller_name,
        )


def _assign_pull_numbers(fights: list[ParsedFight]) -> list[ParsedFight]:
    """为同一首领的有效尝试连续编号 pull_number（1, 2, ...），拉脱场次保持 0。"""
    boss_pull_counter: dict[tuple[int, int], int] = defaultdict(int)
    numbered: list[ParsedFight] = []
    for fight in fights:
        if fight.is_reset_wipe:
            numbered.append(replace(fight, pull_number=0))
        else:
            key = (fight.raid_id, fight.boss_index)
            boss_pull_counter[key] += 1
            numbered.append(replace(fight, pull_number=boss_pull_counter[key]))
    return numbered


def split_fights_from_events(
    events: Iterable[RawStreamEvent],
    *,
    metadata: PatchMetadata | None = None,
    source_name: str = "inline.jcl",
    imported_gear_map: dict[tuple[str, str], PriorStatsSnapshot] | None = None,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
) -> list[ParsedFight]:
    """从单条标准化事件流中切分出全部有效首领战斗并完成拉脱标记与把数编号。"""
    meta = metadata or load_patch_metadata("2026_s2_v130")
    fights: list[ParsedFight] = []
    active: _ActiveFightAccumulator | None = None

    for event in events:
        if event.raw_event_type == 1 and event.sub_type == "FIGHT_START":
            if active is not None:
                finished = active.finalize()
                if finished is not None:
                    fights.append(finished)
            active = _ActiveFightAccumulator(
                meta,
                source_name=source_name,
                start_ts_ms=event.ts_ms,
                start_unix_ts=event.unix_ts,
                hint_boss_id=event.boss_id,
                imported_gear_map=imported_gear_map,
                chunk_size=chunk_size,
            )
            continue

        if active is None:
            # 容错：若日志缺少显式 FIGHT_START，在遇到首条业务事件时隐式开启场次
            active = _ActiveFightAccumulator(
                meta,
                source_name=source_name,
                start_ts_ms=event.ts_ms,
                start_unix_ts=event.unix_ts,
                hint_boss_id=event.boss_id,
                imported_gear_map=imported_gear_map,
                chunk_size=chunk_size,
            )

        active.consume(event)

        if event.raw_event_type == 1 and event.sub_type == "FIGHT_END":
            finished = active.finalize()
            if finished is not None:
                fights.append(finished)
            active = None

    if active is not None:
        finished = active.finalize()
        if finished is not None:
            fights.append(finished)

    return _assign_pull_numbers(fights)


def parse_log_source(
    source: Path | bytes | str,
    *,
    source_name: str = "inline.jcl",
    metadata: PatchMetadata | None = None,
    imported_gear_map: dict[tuple[str, str], PriorStatsSnapshot] | None = None,
    max_decompressed_bytes: int = DEFAULT_MAX_DECOMPRESSED_BYTES,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
) -> list[ParsedFight]:
    """解析单个文件/压缩包/文本源（自动识别 .jcl / .csv / .gz / .zip），返回全部首领战斗。"""
    meta = metadata or load_patch_metadata("2026_s2_v130")
    all_fights: list[ParsedFight] = []
    for member_name, _fmt, event_stream in iter_event_streams(
        source,
        source_name=source_name,
        max_decompressed_bytes=max_decompressed_bytes,
    ):
        fights = split_fights_from_events(
            event_stream,
            metadata=meta,
            source_name=member_name,
            imported_gear_map=imported_gear_map,
            chunk_size=chunk_size,
        )
        all_fights.extend(fights)
    all_fights.sort(key=lambda f: (f.started_unix_ts, f.boss_index))
    return _assign_pull_numbers(all_fights)


def _jaccard_similarity(left: frozenset[int], right: frozenset[int]) -> float:
    if not left or not right:
        return 0.0
    union = len(left | right)
    return len(left & right) / union if union > 0 else 0.0


@dataclass(frozen=True, slots=True)
class LogInputSource:
    """批量上传时的单个输入源描述。"""

    source: Path | bytes | str
    source_name: str = "upload.jcl"


def assemble_raid_progress(
    fights: Sequence[ParsedFight],
    *,
    metadata: PatchMetadata | None = None,
    roster_similarity_threshold: float = 0.6,
    max_session_gap_seconds: int = 8 * 3600,
) -> list[RaidProgressAssembly]:
    """将多文件解析出的独立战斗按时间与 25 人团员指纹拼装为同一次副本全通进度（老1~老5）。"""
    meta = metadata or load_patch_metadata("2026_s2_v130")
    ordered = sorted(fights, key=lambda f: (f.started_unix_ts, f.boss_index))

    clusters: list[tuple[int, int, set[int], list[ParsedFight]]] = []
    for fight in ordered:
        roster = frozenset(p.player_id for p in fight.players)
        placed = False
        for idx, (raid_id, last_ts, union_roster, bucket) in enumerate(clusters):
            if raid_id != fight.raid_id:
                continue
            if abs(fight.started_unix_ts - last_ts) > max_session_gap_seconds:
                continue
            if _jaccard_similarity(frozenset(union_roster), roster) >= roster_similarity_threshold:
                bucket.append(fight)
                new_union = union_roster | set(roster)
                clusters[idx] = (
                    raid_id,
                    max(last_ts, fight.started_unix_ts),
                    new_union,
                    bucket,
                )
                placed = True
                break
        if not placed:
            clusters.append((fight.raid_id, fight.started_unix_ts, set(roster), [fight]))

    assemblies: list[RaidProgressAssembly] = []
    raid_by_id = {r.raid_id: r for r in meta.raid_registry.raids}

    for raid_id, _last_ts, union_roster, bucket in clusters:
        numbered_fights = _assign_pull_numbers(bucket)
        raid_meta = raid_by_id.get(raid_id)
        if raid_meta is None:
            continue

        summaries: list[BossProgressSummary] = []
        for boss in raid_meta.bosses:
            boss_fights = [f for f in numbered_fights if f.boss_index == boss.boss_index]
            valid_fights = [f for f in boss_fights if not f.is_reset_wipe]
            reset_wipes = sum(1 for f in boss_fights if f.is_reset_wipe)
            kills = [f for f in valid_fights if f.is_kill]
            best_hp = (
                0.0 if kills else (min((f.boss_hp_left_pct for f in valid_fights), default=100.0))
            )
            fastest_kill = min((f.duration_ms for f in kills), default=None)
            summaries.append(
                BossProgressSummary(
                    boss_index=boss.boss_index,
                    boss_id=boss.boss_id,
                    boss_name=boss.name,
                    is_killed=bool(kills),
                    valid_pulls=len(valid_fights),
                    reset_wipes=reset_wipes,
                    best_hp_left_pct=best_hp,
                    fastest_kill_ms=fastest_kill,
                )
            )

        assemblies.append(
            RaidProgressAssembly(
                raid_id=raid_meta.raid_id,
                raid_name=raid_meta.raid_name,
                difficulty=raid_meta.difficulty,
                fights=tuple(numbered_fights),
                boss_summaries=tuple(summaries),
                roster_fingerprint_ids=frozenset(union_roster),
            )
        )

    return assemblies


def parse_and_assemble_batch(
    sources: Sequence[LogInputSource],
    *,
    metadata: PatchMetadata | None = None,
    imported_gear_map: dict[tuple[str, str], PriorStatsSnapshot] | None = None,
    max_decompressed_bytes: int = DEFAULT_MAX_DECOMPRESSED_BYTES,
) -> list[RaidProgressAssembly]:
    """批量解析多个上传日志（如全通老 1 ~ 老 5 独立文件）并自动拼装为副本进度。"""
    meta = metadata or load_patch_metadata("2026_s2_v130")
    collected: list[ParsedFight] = []
    for item in sources:
        collected.extend(
            parse_log_source(
                item.source,
                source_name=item.source_name,
                metadata=meta,
                imported_gear_map=imported_gear_map,
                max_decompressed_bytes=max_decompressed_bytes,
            )
        )
    return assemble_raid_progress(collected, metadata=meta)
