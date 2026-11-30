"""实体归并、阵眼同帧共现小队聚类与三级属性回退解析器（纯内存核心层）。"""

from __future__ import annotations

import statistics
from collections import defaultdict
from dataclasses import dataclass, field

from app.core.metadata import PatchMetadata, PriorStatsSnapshot, RoleType
from app.core.parser.types import ResolvedPlayer

_DEFAULT_FALLBACK_STATS = PriorStatsSnapshot(
    gear_score=500_000,
    max_hp=1_100_000,
    base_attack=30_000.0,
    final_attack=45_000.0,
    crit_rate=0.35,
    crit_effect=1.95,
    overcome_rate=0.45,
    strain_rate=0.55,
    haste_rating=206,
    base_defense_reduction=0.12,
)


@dataclass(slots=True)
class _PlayerMutableRecord:
    """战斗解析过程中的玩家可变累计状态。"""

    player_id: int
    name: str = ""
    server_name: str = ""
    kungfu_id: int = 0
    gear_score: int = 0
    max_hp: int = 0
    stats_payload: dict[str, float] | None = None
    total_damage: int = 0
    death_times_ms: list[int] = field(default_factory=list)
    rez_times_ms: list[int] = field(default_factory=list)


class FormationPartyClusterer:
    """阵眼同帧共现聚类器（Formation Co-Occurrence Clustering）。

    依据 05 实测发现三：事件流不保证明文输出 1~5 小队编号，但小队阵眼会在开阵瞬间
    向同小队最多 5 人同帧施加对应阵眼 Buff。通过共现分组自动反推 5 人小队编排。
    """

    def __init__(self, frame_window: int = 2) -> None:
        self._frame_window = max(1, frame_window)
        # key = (frame_bucket, caster_id, buff_id) -> 受益玩家集合
        self._co_groups: dict[tuple[int, int, int], set[int]] = defaultdict(set)

    def observe_formation_buff(
        self,
        *,
        frame: int,
        source_id: int,
        target_id: int,
        buff_id: int,
    ) -> None:
        """记录一条阵眼 Buff 添加事件。"""
        if target_id <= 0 or buff_id <= 0:
            return
        bucket = frame // self._frame_window
        self._co_groups[(bucket, source_id, buff_id)].add(target_id)

    def cluster_parties(self, player_ids: list[int], max_party_size: int = 5) -> dict[int, int]:
        """根据阵眼共现频次与人数将所有玩家聚类分配到 1..K 号小队。"""
        valid_players = set(player_ids)
        if not valid_players:
            return {}

        # 将相同阵眼成员集合做频次聚合，排除非玩家实体
        group_counts: dict[frozenset[int], int] = defaultdict(int)
        for members in self._co_groups.values():
            filtered = frozenset(m for m in members if m in valid_players)
            if 1 <= len(filtered) <= max_party_size:
                group_counts[filtered] += 1

        # 按“人数最接近 5 人优先 -> 出现频次高优先 -> 最小玩家 ID 稳定排序”确定性分配
        sorted_groups = sorted(
            group_counts.items(),
            key=lambda item: (-len(item[0]), -item[1], min(item[0])),
        )

        assignments: dict[int, int] = {}
        party_sizes: dict[int, int] = defaultdict(int)
        next_party_id = 1

        for group, _count in sorted_groups:
            unassigned = [pid for pid in sorted(group) if pid not in assignments]
            if not unassigned:
                continue
            # 若组内已有部分成员归属某小队且该小队有空位，优先并入
            existing_parties = {assignments[pid] for pid in group if pid in assignments}
            target_party: int | None = None
            for pid_party in sorted(existing_parties):
                if party_sizes[pid_party] + len(unassigned) <= max_party_size:
                    target_party = pid_party
                    break
            if target_party is None:
                target_party = next_party_id
                next_party_id += 1
            for pid in unassigned:
                if party_sizes[target_party] >= max_party_size:
                    target_party = next_party_id
                    next_party_id += 1
                assignments[pid] = target_party
                party_sizes[target_party] += 1

        # 兜底：对全程未吃到阵眼的剩余玩家，顺序填补未满小队或开新队
        for pid in sorted(valid_players):
            if pid in assignments:
                continue
            placed = False
            for party_id in range(1, next_party_id):
                if party_sizes[party_id] < max_party_size:
                    assignments[pid] = party_id
                    party_sizes[party_id] += 1
                    placed = True
                    break
            if not placed:
                assignments[pid] = next_party_id
                party_sizes[next_party_id] += 1
                next_party_id += 1

        return assignments


class EntityResolver:
    """单场战斗实体归并、小队聚类、属性三级回退与异常样本标注器。"""

    def __init__(
        self,
        metadata: PatchMetadata,
        *,
        helper_npc_names: frozenset[str] = frozenset(),
        imported_gear_map: dict[tuple[str, str], PriorStatsSnapshot] | None = None,
    ) -> None:
        self._metadata = metadata
        self._helper_npc_names = helper_npc_names
        self._imported_gear_map = imported_gear_map or {}
        self._formation_buff_ids = metadata.formation_buff_ids()
        self._battle_rez_buff_ids = metadata.battle_rez_buff_ids()

        self._players: dict[int, _PlayerMutableRecord] = {}
        self._npc_template_map: dict[int, int] = {}
        self._npc_name_map: dict[int, str] = {}
        self._raw_owner_map: dict[int, int] = {}
        self._helper_npc_ids: set[int] = set()
        self._party_clusterer = FormationPartyClusterer()

    def register_player(
        self,
        *,
        player_id: int,
        name: str,
        server_name: str,
        kungfu_id: int,
        gear_score: int,
        max_hp: int,
        stats_payload: dict[str, float] | None = None,
    ) -> None:
        """登记玩家实体及其进战面板快照。"""
        if player_id <= 0:
            return
        record = self._players.get(player_id)
        if record is None:
            record = _PlayerMutableRecord(player_id=player_id)
            self._players[player_id] = record
        if name:
            record.name = name
        if server_name:
            record.server_name = server_name
        if kungfu_id > 0:
            record.kungfu_id = kungfu_id
        if gear_score > 0:
            record.gear_score = gear_score
        if max_hp > 0:
            record.max_hp = max_hp
        if stats_payload:
            record.stats_payload = dict(stats_payload)

    def register_npc(
        self,
        *,
        entity_id: int,
        template_id: int,
        name: str,
        owner_id: int,
    ) -> None:
        """登记 NPC 实体、召唤物归属关系与助战 NPC 过滤集合。"""
        if entity_id <= 0:
            return
        if template_id > 0:
            self._npc_template_map[entity_id] = template_id
        if name:
            self._npc_name_map[entity_id] = name
        if owner_id > 0 and owner_id != entity_id:
            self._raw_owner_map[entity_id] = owner_id
        elif name in self._helper_npc_names:
            self._helper_npc_ids.add(entity_id)

    def resolve_owner(self, entity_id: int) -> int:
        """沿 owner_id 链条将召唤物归并至顶层主人 ID（带环防护）。"""
        current = entity_id
        visited: set[int] = set()
        while current in self._raw_owner_map and current not in visited:
            visited.add(current)
            current = self._raw_owner_map[current]
        return current

    def is_helper_npc(self, entity_id: int) -> bool:
        """判断实体是否为应隔离的副本助战 NPC（如李复、玄天剑符）。"""
        return entity_id in self._helper_npc_ids

    def get_npc_template_id(self, entity_id: int) -> int:
        """查询运行期 NPC ID 对应的游戏模板 ID。"""
        return self._npc_template_map.get(entity_id, 0)

    def observe_buff_event(
        self,
        *,
        frame: int,
        ts_ms: int,
        source_id: int,
        target_id: int,
        buff_id: int,
        is_delete: bool,
    ) -> None:
        """消费 Buff 事件用于阵眼小队聚类与战复复活时间记录。"""
        if is_delete:
            return
        if buff_id in self._formation_buff_ids:
            resolved_source = self.resolve_owner(source_id)
            self._party_clusterer.observe_formation_buff(
                frame=frame,
                source_id=resolved_source,
                target_id=target_id,
                buff_id=buff_id,
            )
        if buff_id in self._battle_rez_buff_ids and target_id in self._players:
            player = self._players[target_id]
            # 仅在玩家已发生过阵亡之后收到战复起效 Buff，记为一次复活时刻
            if player.death_times_ms and ts_ms >= player.death_times_ms[-1]:
                player.rez_times_ms.append(ts_ms)

    def record_damage(self, *, source_id: int, eff_val: int) -> None:
        """累计归属合并后玩家的有效伤害，用于外边际排除规则判定。"""
        if eff_val <= 0:
            return
        resolved = self.resolve_owner(source_id)
        player = self._players.get(resolved)
        if player is not None:
            player.total_damage += eff_val

    def record_death(self, *, target_id: int, ts_ms: int) -> None:
        """记录玩家阵亡时刻，用于计算战斗存活占比。"""
        player = self._players.get(target_id)
        if player is not None:
            player.death_times_ms.append(ts_ms)

    def build_summon_map(self) -> dict[int, int]:
        """输出所有召唤物 ID -> 顶层主人 ID 的扁平映射表。"""
        return {
            summon_id: self.resolve_owner(summon_id) for summon_id in sorted(self._raw_owner_map)
        }

    @property
    def helper_npc_ids(self) -> frozenset[int]:
        """返回本场识别到的所有助战 NPC 运行期 ID 集合。"""
        return frozenset(self._helper_npc_ids)

    @property
    def player_ids(self) -> tuple[int, ...]:
        """返回排序后的全部参战玩家 ID。"""
        return tuple(sorted(self._players.keys()))

    def _compute_alive_ratio(self, record: _PlayerMutableRecord, duration_ms: int) -> float:
        if duration_ms <= 0:
            return 1.0
        if not record.death_times_ms:
            return 1.0
        dead_ms = 0
        rez_queue = sorted(record.rez_times_ms)
        rez_idx = 0
        for death_ts in sorted(record.death_times_ms):
            # 找到本次阵亡之后最早的一次战复起效时间
            while rez_idx < len(rez_queue) and rez_queue[rez_idx] < death_ts:
                rez_idx += 1
            if rez_idx < len(rez_queue):
                dead_ms += max(0, rez_queue[rez_idx] - death_ts)
                rez_idx += 1
            else:
                dead_ms += max(0, duration_ms - death_ts)
        return max(0.0, min(1.0, 1.0 - (dead_ms / duration_ms)))

    def _resolve_stats(
        self,
        record: _PlayerMutableRecord,
    ) -> tuple[PriorStatsSnapshot, bool, str, RoleType]:
        kungfu = self._metadata.get_kungfu(record.kungfu_id)
        role: RoleType = kungfu.role if kungfu is not None else "DPS"
        prior = kungfu.default_prior_stats if kungfu is not None else _DEFAULT_FALLBACK_STATS

        # 第一级：优先采用玩家已导入的个人配装面板
        imported = self._imported_gear_map.get((record.server_name, record.name))
        if imported is not None:
            return imported, False, "IMPORTED_GEAR", role

        # 第二级：日志原生进战属性快照
        if record.stats_payload:
            payload = record.stats_payload
            snapshot = PriorStatsSnapshot(
                gear_score=record.gear_score or prior.gear_score,
                max_hp=record.max_hp or prior.max_hp,
                base_attack=payload.get("base_attack", prior.base_attack),
                final_attack=payload.get("final_attack", prior.final_attack),
                crit_rate=min(1.0, max(0.0, payload.get("crit_rate", prior.crit_rate))),
                crit_effect=min(3.5, max(1.0, payload.get("crit_effect", prior.crit_effect))),
                overcome_rate=max(0.0, payload.get("overcome_rate", prior.overcome_rate)),
                strain_rate=max(0.0, payload.get("strain_rate", prior.strain_rate)),
                haste_rating=max(0, int(payload.get("haste_rating", prior.haste_rating))),
                base_defense_reduction=min(
                    0.9,
                    max(
                        0.0,
                        payload.get("base_defense_reduction", prior.base_defense_reduction),
                    ),
                ),
            )
            return snapshot, False, "LOG_SNAPSHOT", role

        # 第三级：兜底回退至同赛季心法先验模板，并显式标记 stats_estimated=True
        fallback = PriorStatsSnapshot(
            gear_score=record.gear_score or prior.gear_score,
            max_hp=record.max_hp or prior.max_hp,
            base_attack=prior.base_attack,
            final_attack=prior.final_attack,
            crit_rate=prior.crit_rate,
            crit_effect=prior.crit_effect,
            overcome_rate=prior.overcome_rate,
            strain_rate=prior.strain_rate,
            haste_rating=prior.haste_rating,
            base_defense_reduction=prior.base_defense_reduction,
        )
        return fallback, True, "PRIOR_TEMPLATE", role

    def finalize_players(self, *, duration_ms: int) -> tuple[ResolvedPlayer, ...]:
        """完成小队聚类、属性三级回退与疑似老板/早死成员标记。"""
        party_map = self._party_clusterer.cluster_parties(list(self._players.keys()))

        # 先计算 DPS 有效伤害分布中位数，判定疑似老板/早死（总纲 2.4.1 节）
        dps_damages: list[int] = []
        role_cache: dict[int, RoleType] = {}
        stats_cache: dict[int, tuple[PriorStatsSnapshot, bool, str]] = {}

        for pid, rec in self._players.items():
            stats, estimated, source, role = self._resolve_stats(rec)
            role_cache[pid] = role
            stats_cache[pid] = (stats, estimated, source)
            if role == "DPS":
                dps_damages.append(rec.total_damage)

        median_dps_damage = statistics.median(dps_damages) if dps_damages else 0.0

        resolved_list: list[ResolvedPlayer] = []
        for pid in sorted(self._players.keys()):
            rec = self._players[pid]
            stats, estimated, source = stats_cache[pid]
            role = role_cache[pid]
            alive_ratio = self._compute_alive_ratio(rec, duration_ms)

            excluded = False
            if role == "DPS" and (
                alive_ratio < 0.50
                or (median_dps_damage > 0.0 and rec.total_damage < 0.40 * median_dps_damage)
            ):
                excluded = True

            resolved_list.append(
                ResolvedPlayer(
                    player_id=pid,
                    name=rec.name or f"Player#{pid}",
                    server_name=rec.server_name,
                    kungfu_id=rec.kungfu_id,
                    role=role,
                    party_id=party_map.get(pid, 1),
                    gear_score=stats.gear_score,
                    max_hp=stats.max_hp,
                    stats=stats,
                    stats_estimated=estimated,
                    stats_source=source,
                    excluded_from_omdps=excluded,
                    total_damage=rec.total_damage,
                    active_alive_ratio=alive_ratio,
                )
            )

        return tuple(resolved_list)
