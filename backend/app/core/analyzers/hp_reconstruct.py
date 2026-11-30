"""缺血量积分血量重构模块（HP Deficit Integration，纯内存核心层）。

依据 05 实测发现一：
- 真实战斗日志不直接上报每帧 target_hp，但原生包含精确的原始/有效伤害、原始/有效治疗
  与化解治疗（欠疗盾）。
- 算法流程：
  1. 满血溢出锚点：当某次治疗满足 eff_heal + absorb_heal < raw_heal 时，目标必已 100% 满血，
     立即重置 deficit = 0；
  2. 前向逐帧积分：承受有效伤害 d 时 deficit += d；收到有效治疗 h 时 deficit = max(0, deficit - h)；
  3. 死亡帧反向精确校准：玩家死亡帧致死一击的 eff_dmg 即死亡前一瞬间的精确剩余血量，
     向前回溯至最近满血锚点即可零误差还原致死前血量曲线，并回填 Polars DataFrame 的 hp_deficit 列。
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass

import polars as pl

from app.core.parser.types import CanonicalEventType, ResolvedPlayer

_EVT_DAMAGE = int(CanonicalEventType.DAMAGE)
_EVT_HEAL = int(CanonicalEventType.HEAL)
_EVT_DEATH = int(CanonicalEventType.DEATH)


@dataclass(frozen=True, slots=True)
class HpTimelinePoint:
    """单个玩家在某一事件结算后的重构血量点。"""

    row_index: int
    frame: int
    ts_ms: int
    event_type: int
    hp_before: int
    hp_after: int
    hp_pct_before: float
    hp_pct_after: float
    hp_deficit_after: int
    is_overflow_anchor: bool
    is_death_calibrated: bool


@dataclass(frozen=True, slots=True)
class HpReconstructionResult:
    """缺血量积分重构完整产出（供 death / healing / mitigation 复用）。"""

    events_with_deficit: pl.DataFrame
    player_timelines: dict[int, tuple[HpTimelinePoint, ...]]
    calibrated_max_hp: dict[int, int]
    row_hp_before: dict[int, int]
    row_hp_after: dict[int, int]


@dataclass(slots=True)
class _MutableHpPoint:
    row_index: int
    frame: int
    ts_ms: int
    event_type: int
    eff_val: int
    hp_before: int
    hp_after: int
    hp_deficit_after: int
    is_overflow_anchor: bool
    is_death_calibrated: bool = False


def reconstruct_hp_timeline(
    events: pl.DataFrame,
    players: Sequence[ResolvedPlayer],
    *,
    start_ms: int | None = None,
    end_ms: int | None = None,
) -> HpReconstructionResult:
    """对 Parquet 读出的标准事件表执行缺血量积分与死亡帧反向精确校准。

    注意：即使传入时间窗口 [start_ms, end_ms]，状态机仍从 t=0 开始累计以保证窗口起点血量连续，
    最终可由调用方按窗口截取展示事件。
    """
    player_max_hp: dict[int, int] = {p.player_id: max(1, p.max_hp) for p in players}
    player_ids = set(player_max_hp.keys())

    if events.height == 0 or not player_ids:
        return HpReconstructionResult(
            events_with_deficit=events,
            player_timelines={pid: () for pid in player_ids},
            calibrated_max_hp=dict(player_max_hp),
            row_hp_before={},
            row_hp_after={},
        )

    frames = events["frame"].to_list()
    ts_list = events["ts_ms"].to_list()
    etypes = events["event_type"].to_list()
    targets = events["target_id"].to_list()
    raw_vals = events["raw_val"].to_list()
    eff_vals = events["eff_val"].to_list()
    absorb_heal_vals = events["absorb_heal_val"].to_list()

    num_rows = events.height
    deficit_by_player: dict[int, int] = {pid: 0 for pid in player_ids}
    points_by_player: dict[int, list[_MutableHpPoint]] = defaultdict(list)
    row_deficit_out: list[int] = [0] * num_rows

    # 1. 前向缺血量积分（从 t=0 起维护）
    for row_idx in range(num_rows):
        ts = int(ts_list[row_idx])
        if end_ms is not None and ts > end_ms:
            break

        et = int(etypes[row_idx])
        if et not in (_EVT_DAMAGE, _EVT_HEAL, _EVT_DEATH):
            continue

        tgt = int(targets[row_idx])
        if tgt not in player_ids:
            continue

        max_hp = player_max_hp[tgt]
        cur_deficit = deficit_by_player[tgt]
        hp_before = max(0, max_hp - cur_deficit)
        raw_v = int(raw_vals[row_idx])
        eff_v = int(eff_vals[row_idx])
        abs_heal_v = int(absorb_heal_vals[row_idx])

        is_overflow_anchor = False
        if et == _EVT_DAMAGE:
            if eff_v <= 0:
                continue
            new_deficit = min(max_hp, cur_deficit + eff_v)
            hp_after = max(0, max_hp - new_deficit)
            deficit_by_player[tgt] = new_deficit
        elif et == _EVT_HEAL:
            if raw_v <= 0 and eff_v <= 0:
                continue
            # 仅当扣除欠疗盾吸收后仍存在真正溢出（eff + absorb_heal < raw）才判定为满血溢出锚点
            if raw_v > 0 and (eff_v + abs_heal_v) < raw_v:
                new_deficit = 0
                hp_after = max_hp
                is_overflow_anchor = True
            else:
                new_deficit = max(0, cur_deficit - max(0, eff_v))
                hp_after = max(0, max_hp - new_deficit)
            deficit_by_player[tgt] = new_deficit
        else:
            # 死亡帧：目标血量归零；若自带致死 eff_val（死前精确残血），随后执行反向校准
            new_deficit = max_hp
            hp_after = 0
            deficit_by_player[tgt] = new_deficit

        pt = _MutableHpPoint(
            row_index=row_idx,
            frame=int(frames[row_idx]),
            ts_ms=ts,
            event_type=et,
            eff_val=eff_v,
            hp_before=hp_before,
            hp_after=hp_after,
            hp_deficit_after=new_deficit,
            is_overflow_anchor=is_overflow_anchor,
        )
        points_by_player[tgt].append(pt)
        row_deficit_out[row_idx] = new_deficit

        # 2. 死亡帧反向精确校准（向前回溯至最近满血溢出锚点或上一次死亡后战复点）
        if et == _EVT_DEATH:
            _back_calibrate_from_death(
                points=points_by_player[tgt],
                death_idx=len(points_by_player[tgt]) - 1,
                max_hp=max_hp,
                player_max_hp=player_max_hp,
                player_id=tgt,
            )
            # 战复后重新从满血起算（若后续收到战复与治疗会自然重置）
            deficit_by_player[tgt] = 0

    # 3. 汇总校准结果并回填 Polars DataFrame 的 hp_deficit 列
    final_timelines: dict[int, tuple[HpTimelinePoint, ...]] = {}
    row_hp_before: dict[int, int] = {}
    row_hp_after: dict[int, int] = {}

    for pid in player_ids:
        max_hp = player_max_hp[pid]
        converted: list[HpTimelinePoint] = []
        for pt in points_by_player.get(pid, []):
            row_deficit_out[pt.row_index] = pt.hp_deficit_after
            row_hp_before[pt.row_index] = pt.hp_before
            row_hp_after[pt.row_index] = pt.hp_after
            if start_ms is not None and pt.ts_ms < start_ms:
                continue
            if end_ms is not None and pt.ts_ms > end_ms:
                continue
            converted.append(
                HpTimelinePoint(
                    row_index=pt.row_index,
                    frame=pt.frame,
                    ts_ms=pt.ts_ms,
                    event_type=pt.event_type,
                    hp_before=pt.hp_before,
                    hp_after=pt.hp_after,
                    hp_pct_before=round(min(1.0, max(0.0, pt.hp_before / max_hp)), 6),
                    hp_pct_after=round(min(1.0, max(0.0, pt.hp_after / max_hp)), 6),
                    hp_deficit_after=pt.hp_deficit_after,
                    is_overflow_anchor=pt.is_overflow_anchor,
                    is_death_calibrated=pt.is_death_calibrated,
                )
            )
        final_timelines[pid] = tuple(converted)

    updated_df = events.with_columns(pl.Series("hp_deficit", row_deficit_out, dtype=pl.Int64))
    return HpReconstructionResult(
        events_with_deficit=updated_df,
        player_timelines=final_timelines,
        calibrated_max_hp=player_max_hp,
        row_hp_before=row_hp_before,
        row_hp_after=row_hp_after,
    )


def _back_calibrate_from_death(
    *,
    points: list[_MutableHpPoint],
    death_idx: int,
    max_hp: int,
    player_max_hp: dict[int, int],
    player_id: int,
) -> None:
    """以死亡帧致死一击的 eff_val 为零误差锚点，沿前序伤害/治疗反向校准血量曲线。"""
    death_pt = points[death_idx]
    lethal_eff = max(0, death_pt.eff_val)
    death_pt.hp_after = 0
    death_pt.hp_deficit_after = max_hp
    death_pt.is_death_calibrated = True

    if lethal_eff <= 0:
        return

    # 若死亡帧与前一条伤害事件处于同一帧且为同一笔致死伤害（合成与真实 JCL 常见双记录模式），
    # 避免重复累加致死一击的 eff_val
    start_back_idx = death_idx - 1
    if (
        start_back_idx >= 0
        and points[start_back_idx].event_type == _EVT_DAMAGE
        and points[start_back_idx].ts_ms == death_pt.ts_ms
        and points[start_back_idx].eff_val == lethal_eff
    ):
        lethal_dmg_pt = points[start_back_idx]
        lethal_dmg_pt.hp_before = lethal_eff
        lethal_dmg_pt.hp_after = 0
        lethal_dmg_pt.hp_deficit_after = max_hp
        lethal_dmg_pt.is_death_calibrated = True
        death_pt.hp_before = lethal_eff
        cur_hp = lethal_eff
        cursor = start_back_idx - 1
    else:
        death_pt.hp_before = lethal_eff
        cur_hp = lethal_eff
        cursor = start_back_idx

    # 向前回溯直至最近一次满血溢出锚点或上一次阵亡
    segment_indices: list[int] = []
    anchor_hit_hp: int | None = None

    while cursor >= 0:
        pt = points[cursor]
        if pt.event_type == _EVT_DEATH:
            break
        if pt.is_overflow_anchor:
            # 满血溢出锚点时刻血量必为 100% 满血，可用于反推更精确的实测 max_hp
            anchor_hit_hp = cur_hp
            pt.hp_after = cur_hp
            pt.hp_deficit_after = 0
            pt.is_death_calibrated = True
            break

        pt.hp_after = cur_hp
        if pt.event_type == _EVT_DAMAGE:
            cur_hp = cur_hp + max(0, pt.eff_val)
        elif pt.event_type == _EVT_HEAL:
            cur_hp = max(0, cur_hp - max(0, pt.eff_val))
        pt.hp_before = cur_hp
        pt.is_death_calibrated = True
        segment_indices.append(cursor)
        cursor -= 1

    effective_max_hp = max_hp
    # 当满血溢出锚点反推血量在合理范围内（原设定值的 50%~150%）时，采纳实测精确满血值
    if (
        anchor_hit_hp is not None
        and anchor_hit_hp > 0
        and 0.5 * max_hp <= anchor_hit_hp <= 1.5 * max_hp
    ):
        effective_max_hp = anchor_hit_hp
        player_max_hp[player_id] = effective_max_hp

    for idx in segment_indices:
        pt = points[idx]
        pt.hp_deficit_after = max(0, effective_max_hp - pt.hp_after)
    death_pt.hp_deficit_after = effective_max_hp
    if start_back_idx >= 0 and points[start_back_idx].is_death_calibrated:
        points[start_back_idx].hp_deficit_after = max(
            0, effective_max_hp - points[start_back_idx].hp_after
        )
