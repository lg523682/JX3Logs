"""一键文字战报汇总器（适配 QQ 群 / YY / KOOK，支持真·匿名脱敏输出，纯内存核心层）。

合规要求：
- 全文严格客观中性，严禁任何侮辱性或情绪化词汇；
- 传入 anon_name_map 时，战报文本与结构化摘要中绝对不出现任何真实玩家名称。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from app.core.analyzers.death import DeathAnalysisResult
from app.core.analyzers.healing import HealingAnalysisResult
from app.core.analyzers.mechanics import MechanicsAnalysisResult
from app.core.analyzers.mitigation import MitigationAnalysisResult
from app.core.engine.counterfactual import CounterfactualResult
from app.core.engine.outer_marginal import OuterMarginalResult
from app.core.parser.types import ParsedFight


@dataclass(frozen=True, slots=True)
class TextReportSummary:
    """一键复制文字战报及结构化亮点摘要。"""

    is_anonymous: bool
    headline: str
    top_rdps_lines: tuple[str, ...]
    marginal_suggestion: str
    first_death_summary: str
    healing_star_summary: str
    mitigation_star_summary: str
    avoidable_top3_lines: tuple[str, ...]
    full_text: str


def _format_duration_mmss(duration_ms: int) -> str:
    total_s = max(0, duration_ms // 1000)
    minutes, seconds = divmod(total_s, 60)
    return f"{minutes:02d}:{seconds:02d}"


def _display_name(
    player_id: int,
    raw_name: str,
    anon_name_map: Mapping[int, str] | None,
) -> str:
    if anon_name_map is not None:
        return anon_name_map.get(player_id, f"成员#{player_id}")
    return raw_name


def build_text_report_summary(
    fight: ParsedFight,
    cf_result: CounterfactualResult,
    om_result: OuterMarginalResult,
    *,
    death_result: DeathAnalysisResult | None = None,
    healing_result: HealingAnalysisResult | None = None,
    mitigation_result: MitigationAnalysisResult | None = None,
    mechanics_result: MechanicsAnalysisResult | None = None,
    anon_name_map: Mapping[int, str] | None = None,
) -> TextReportSummary:
    """汇总整场核心复盘指标并生成适配 QQ/YY/KOOK 复制的中性简明战报。"""
    is_anon = anon_name_map is not None
    player_name_by_id = {p.player_id: p.name for p in fight.players}

    duration_label = _format_duration_mmss(fight.duration_ms)
    status_label = (
        f"击杀 {duration_label}"
        if fight.is_kill
        else f"尝试 {duration_label}（剩余血量 {fight.boss_hp_left_pct:.1f}%）"
    )
    headline = (
        f"【JX3Logs 复盘战报】{fight.raid_name} · 老{fight.boss_index} {fight.boss_name} · "
        f"{status_label} | 全团总 DPS: {cf_result.total_raid_dps:,.0f}"
    )

    # 1. rDPS Top 3
    sorted_by_rdps = sorted(om_result.player_metrics, key=lambda m: m.rdps, reverse=True)
    top_rdps_lines: list[str] = []
    for rank, m in enumerate(sorted_by_rdps[:3], start=1):
        name = _display_name(m.player_id, m.name, anon_name_map)
        top_rdps_lines.append(
            f"  {rank}. {name}：rDPS {m.rdps:,.0f}（nDPS {m.ndps:,.0f} / omDPS {m.omdps:,.0f}）"
        )

    # 2. 外边际换人优化参考（中性客观表述）
    dps_candidates = [
        m
        for m in om_result.player_metrics
        if m.role == "DPS" and not m.excluded_from_omdps and m.swap_delta_dps > 0.0
    ]
    if dps_candidates:
        best_swap = max(dps_candidates, key=lambda m: m.swap_delta_dps)
        swap_name = _display_name(best_swap.player_id, best_swap.name, anon_name_map)
        speedup = abs(best_swap.estimated_duration_delta_s)
        marginal_suggestion = (
            f"若将 {swap_name} 槽位替换为参考均值 DPS，全团预计净提升 "
            f"+{best_swap.swap_delta_dps:,.0f} DPS（预计缩短约 {speedup:.1f} 秒）"
        )
    else:
        marginal_suggestion = "当前有效 DPS 成员外边际贡献整体均衡，暂无明显单槽位替换提升空间"

    # 3. 首死原因速览
    if death_result is None or death_result.total_deaths == 0:
        first_death_summary = "全员零阵亡（生存表现良好）"
    else:
        first = death_result.deaths[0]
        first_name = _display_name(first.player_id, first.player_name, anon_name_map)
        tags_str = " / ".join(first.diagnosis_tags) if first.diagnosis_tags else "高额承伤阵亡"
        first_death_summary = (
            f"首死：{first_name}（{_format_duration_mmss(first.death_time_ms)}，"
            f"诊断：{tags_str}；本场共阵亡 {death_result.total_deaths} 人次）"
        )

    # 4. 高压治疗与救命治疗之星
    if healing_result is not None and healing_result.healers:
        star_h = max(
            healing_result.healers,
            key=lambda h: (h.lifesaving_heal_count, h.burst_phase_eff_heal, h.combined_ehps),
        )
        star_h_name = _display_name(star_h.player_id, star_h.player_name, anon_name_map)
        healing_star_summary = (
            f"{star_h_name}（综合 eHPS {star_h.combined_ehps:,.0f}，"
            f"关键救命治疗 {star_h.lifesaving_heal_count} 次，溢出率 {star_h.overheal_pct:.1f}%）"
        )
    else:
        healing_star_summary = "暂无治疗统计数据"

    # 5. 保命减伤与免伤之星
    if mitigation_result is not None and mitigation_result.provider_summaries:
        star_m = max(
            mitigation_result.provider_summaries,
            key=lambda s: (s.lifesaving_mitigation_count, s.total_mitigated_dmg),
        )
        star_m_name = _display_name(star_m.player_id, star_m.player_name, anon_name_map)
        mitigation_star_summary = (
            f"{star_m_name}（累计有效免伤/吸收 {star_m.total_mitigated_dmg:,.0f}，"
            f"反事实保命减伤 {star_m.lifesaving_mitigation_count} 次）"
        )
    else:
        mitigation_star_summary = "暂无减伤统计数据"

    # 6. 机制可规避承伤 Top 3
    avoidable_lines: list[str] = []
    if mechanics_result is not None and mechanics_result.avoidable_board:
        for rank, entry in enumerate(mechanics_result.avoidable_board[:3], start=1):
            raw_n = player_name_by_id.get(entry.player_id, entry.player_name)
            name = _display_name(entry.player_id, raw_n, anon_name_map)
            avoidable_lines.append(
                f"  {rank}. {name}：命中 {entry.hit_count} 次，承伤 {entry.total_damage:,}"
            )
    if not avoidable_lines:
        avoidable_lines.append("  本场全员零可规避技能命中")

    sections: list[str] = [
        headline,
        "【rDPS 贡献 Top 3】",
        *top_rdps_lines,
        f"【阵容外边际参考】{marginal_suggestion}",
        f"【生存与首死速览】{first_death_summary}",
        f"【关键治疗亮点】{healing_star_summary}",
        f"【保命减伤亮点】{mitigation_star_summary}",
        "【机制可规避承伤 Top 3】",
        *avoidable_lines,
    ]
    if is_anon:
        sections.append("（本战报已开启服务端匿名脱敏模式）")

    return TextReportSummary(
        is_anonymous=is_anon,
        headline=headline,
        top_rdps_lines=tuple(top_rdps_lines),
        marginal_suggestion=marginal_suggestion,
        first_death_summary=first_death_summary,
        healing_star_summary=healing_star_summary,
        mitigation_star_summary=mitigation_star_summary,
        avoidable_top3_lines=tuple(avoidable_lines),
        full_text="\n".join(sections),
    )
