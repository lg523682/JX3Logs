"""JX3BOX 导出 34 列 UTF-8 CSV 流式解析适配器。

重点支持 05 实测报告中的「数值详情」列精细解析：
- 外功伤害:999999999; 有效伤害:69311
- 阴性内功伤害:52072; 有效伤害:48988; 化解伤害:3084
- 治疗:1118; 有效治疗:140; 化解治疗:500
"""

from __future__ import annotations

import csv
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass

from app.core.parser.types import EventFlags, RawStreamEvent

# 标准 34 列 JX3BOX CSV 列名集合（供导出与测试对齐使用）
JX3BOX_CSV_HEADERS_34: tuple[str, ...] = (
    "序号",
    "逻辑帧",
    "相对毫秒",
    "Unix时间戳",
    "事件类型ID",
    "事件子类型",
    "来源ID",
    "来源名称",
    "来源模板ID",
    "来源归属ID",
    "来源区服",
    "来源心法ID",
    "来源装分",
    "来源最大血量",
    "目标ID",
    "目标名称",
    "目标模板ID",
    "技能或BuffID",
    "技能名称",
    "等级或层数",
    "是否会心",
    "是否穿透",
    "是否可规避",
    "是否周期",
    "是否卸除",
    "原始数值",
    "有效数值",
    "化解伤害",
    "化解治疗",
    "过量伤害",
    "数值详情",
    "副本ID",
    "首领ID",
    "附加信息",
)

# 列别名映射（兼容不同版本 JX3BOX 导出中文/英文表头）
_COLUMN_ALIASES: dict[str, tuple[str, ...]] = {
    "frame": ("逻辑帧", "帧", "frame"),
    "ts_ms": ("相对毫秒", "时间(ms)", "毫秒", "ts_ms"),
    "unix_ts": ("Unix时间戳", "时间戳", "unix_ts"),
    "event_type_id": ("事件类型ID", "事件ID", "event_type_id", "raw_event_type"),
    "sub_type": ("事件子类型", "子类型", "事件类型", "sub_type"),
    "source_id": ("来源ID", "施法者ID", "source_id"),
    "source_name": ("来源名称", "施法者名称", "source_name"),
    "source_template_id": ("来源模板ID", "source_template_id"),
    "source_owner_id": ("来源归属ID", "归属ID", "主人ID", "owner_id"),
    "source_server": ("来源区服", "区服", "server"),
    "source_kungfu_id": ("来源心法ID", "心法ID", "kungfu_id"),
    "source_gear_score": ("来源装分", "装分", "gear_score"),
    "source_max_hp": ("来源最大血量", "最大血量", "max_hp"),
    "target_id": ("目标ID", "target_id"),
    "target_name": ("目标名称", "target_name"),
    "target_template_id": ("目标模板ID", "target_template_id"),
    "skill_id": ("技能或BuffID", "技能ID", "BuffID", "skill_id"),
    "skill_name": ("技能名称", "Buff名称", "skill_name"),
    "skill_level": ("等级或层数", "技能等级", "层数", "skill_level"),
    "is_crit": ("是否会心", "会心", "is_crit"),
    "is_penetrate": ("是否穿透", "穿透", "is_penetrate"),
    "is_avoidable": ("是否可规避", "可规避", "is_avoidable"),
    "is_periodic": ("是否周期", "是否DOT", "is_periodic"),
    "is_delete": ("是否卸除", "卸除", "delete", "is_delete"),
    "raw_val": ("原始数值", "原始伤害", "raw_val"),
    "eff_val": ("有效数值", "有效伤害", "eff_val"),
    "absorb_val": ("化解伤害", "absorb_val"),
    "absorb_heal_val": ("化解治疗", "absorb_heal_val"),
    "overkill": ("过量伤害", "overkill"),
    "value_details": ("数值详情", "详情", "value_details"),
    "raid_id": ("副本ID", "raid_id"),
    "boss_id": ("首领ID", "boss_id"),
    "extra": ("附加信息", "备注", "extra"),
}

_DETAIL_SPLIT_RE = re.compile(r"[;；,，]+")
_KV_SPLIT_RE = re.compile(r"[:：=]")
_DAMAGE_RAW_KEYWORDS = (
    "外功伤害",
    "阳性内功伤害",
    "阴性内功伤害",
    "混元内功伤害",
    "毒性内功伤害",
    "内功伤害",
    "原始伤害",
    "伤害",
)


@dataclass(frozen=True, slots=True)
class ParsedValueDetails:
    """从「数值详情」文本中解析出的精确数值五元组。"""

    effect_kind: str  # "DAMAGE" | "HEAL" | ""
    raw_val: int = 0
    eff_val: int = 0
    absorb_val: int = 0
    absorb_heal_val: int = 0
    overkill: int = 0


def _safe_int(text: str, default: int = 0) -> int:
    cleaned = text.strip()
    if not cleaned:
        return default
    try:
        return int(float(cleaned))
    except ValueError:
        return default


def _safe_float(text: str, default: float = 0.0) -> float:
    cleaned = text.strip()
    if not cleaned:
        return default
    try:
        return float(cleaned)
    except ValueError:
        return default


def _safe_bool(text: str) -> bool:
    return text.strip().lower() in {"1", "true", "yes", "是", "y"}


def parse_value_details(details: str) -> ParsedValueDetails:
    """解析 JX3BOX CSV「数值详情」列。

    支持：
    - `外功伤害:999999999; 有效伤害:69311`
    - `阴性内功伤害:52072; 有效伤害:48988; 化解伤害:3084`
    - `治疗:1118; 有效治疗:140; 化解治疗:500`
    """
    if not details or not details.strip():
        return ParsedValueDetails(effect_kind="")

    effect_kind = ""
    raw_val = 0
    eff_val = 0
    absorb_val = 0
    absorb_heal_val = 0
    overkill = 0
    has_eff = False

    for token in _DETAIL_SPLIT_RE.split(details):
        part = token.strip()
        if not part:
            continue
        kv = _KV_SPLIT_RE.split(part, maxsplit=1)
        if len(kv) != 2:
            continue
        key = kv[0].strip()
        val = _safe_int(kv[1])

        if key == "有效伤害":
            effect_kind = "DAMAGE"
            eff_val = val
            has_eff = True
        elif key == "有效治疗":
            effect_kind = "HEAL"
            eff_val = val
            has_eff = True
        elif key == "化解伤害":
            absorb_val = val
        elif key == "化解治疗":
            absorb_heal_val = val
        elif key in ("过量伤害", "过量致死", "overkill"):
            overkill = val
        elif key in ("治疗", "原始治疗"):
            effect_kind = "HEAL"
            raw_val = val
        elif (
            any(k in key for k in _DAMAGE_RAW_KEYWORDS) and "有效" not in key and "化解" not in key
        ):
            effect_kind = "DAMAGE"
            raw_val = val

    if not has_eff and raw_val > 0 and effect_kind:
        eff_val = max(0, raw_val - absorb_val - absorb_heal_val)

    return ParsedValueDetails(
        effect_kind=effect_kind,
        raw_val=raw_val,
        eff_val=eff_val,
        absorb_val=absorb_val,
        absorb_heal_val=absorb_heal_val,
        overkill=overkill,
    )


def _parse_extra_kv(extra: str) -> dict[str, str]:
    result: dict[str, str] = {}
    if not extra.strip():
        return result
    for token in _DETAIL_SPLIT_RE.split(extra):
        part = token.strip()
        if not part:
            continue
        kv = _KV_SPLIT_RE.split(part, maxsplit=1)
        if len(kv) == 2:
            result[kv[0].strip()] = kv[1].strip()
    return result


class Jx3boxCsvAdapter:
    """JX3BOX 34 列 UTF-8 CSV 流式适配器（零全量列表常驻内存）。"""

    def iter_events(self, lines: Iterable[str]) -> Iterator[RawStreamEvent]:
        """流式遍历 CSV 行并 yield 与 JclRawAdapter 完全等价的 RawStreamEvent。"""
        reader = csv.reader(lines)
        header_row = next(reader, None)
        if header_row is None:
            return

        col_idx = self._build_column_index(header_row)
        for row in reader:
            if not row or not any(cell.strip() for cell in row):
                continue
            yield self._row_to_event(row, col_idx)

    def _build_column_index(self, header_row: list[str]) -> dict[str, int]:
        normalized = {name.strip(): idx for idx, name in enumerate(header_row)}
        col_idx: dict[str, int] = {}
        for canonical_key, aliases in _COLUMN_ALIASES.items():
            for alias in aliases:
                if alias in normalized:
                    col_idx[canonical_key] = normalized[alias]
                    break
        return col_idx

    def _get(self, row: list[str], col_idx: dict[str, int], key: str) -> str:
        idx = col_idx.get(key)
        if idx is None or idx >= len(row):
            return ""
        return row[idx].strip()

    def _row_to_event(self, row: list[str], col_idx: dict[str, int]) -> RawStreamEvent:
        raw_event_type = _safe_int(self._get(row, col_idx, "event_type_id"))
        sub_type = self._get(row, col_idx, "sub_type").upper()
        if sub_type == "添加BUFF":
            sub_type = "BUFF_ADD"
        elif sub_type == "卸除BUFF":
            sub_type = "BUFF_REMOVE"
        elif sub_type == "开始战斗":
            sub_type = "FIGHT_START"
        elif sub_type == "结束战斗":
            sub_type = "FIGHT_END"

        flags = EventFlags.NONE
        if _safe_bool(self._get(row, col_idx, "is_crit")):
            flags |= EventFlags.IS_CRIT
        if raw_event_type == 24:
            flags |= EventFlags.IS_MISS
        if raw_event_type == 26:
            flags |= EventFlags.IS_DODGE
        if _safe_bool(self._get(row, col_idx, "is_penetrate")):
            flags |= EventFlags.IS_PENETRATE
        if _safe_bool(self._get(row, col_idx, "is_periodic")):
            flags |= EventFlags.IS_PERIODIC
        if _safe_bool(self._get(row, col_idx, "is_avoidable")):
            flags |= EventFlags.IS_AVOIDABLE

        details_text = self._get(row, col_idx, "value_details")
        parsed_details = parse_value_details(details_text)

        raw_val = parsed_details.raw_val or _safe_int(self._get(row, col_idx, "raw_val"))
        eff_val = parsed_details.eff_val or _safe_int(self._get(row, col_idx, "eff_val"))
        absorb_val = parsed_details.absorb_val or _safe_int(self._get(row, col_idx, "absorb_val"))
        absorb_heal_val = parsed_details.absorb_heal_val or _safe_int(
            self._get(row, col_idx, "absorb_heal_val")
        )
        overkill = parsed_details.overkill or _safe_int(self._get(row, col_idx, "overkill"))

        if raw_event_type == 21 and sub_type not in ("DAMAGE", "HEAL"):
            if parsed_details.effect_kind:
                sub_type = parsed_details.effect_kind
            elif sub_type in ("治疗", "HEAL"):
                sub_type = "HEAL"
            else:
                sub_type = "DAMAGE"

        source_id = _safe_int(self._get(row, col_idx, "source_id"))
        target_id = _safe_int(self._get(row, col_idx, "target_id"))
        extra_kv = _parse_extra_kv(self._get(row, col_idx, "extra"))

        event = RawStreamEvent(
            frame=max(0, _safe_int(self._get(row, col_idx, "frame"))),
            ts_ms=max(0, _safe_int(self._get(row, col_idx, "ts_ms"))),
            unix_ts=max(0, _safe_int(self._get(row, col_idx, "unix_ts"))),
            raw_event_type=raw_event_type,
            sub_type=sub_type,
            source_id=source_id,
            target_id=target_id,
            skill_id=_safe_int(self._get(row, col_idx, "skill_id")),
            skill_level=max(1, _safe_int(self._get(row, col_idx, "skill_level"), 1)),
            flags=int(flags),
            raw_val=raw_val,
            eff_val=eff_val,
            absorb_val=absorb_val,
            absorb_heal_val=absorb_heal_val,
            overkill=overkill,
            entity_id=source_id,
            template_id=_safe_int(self._get(row, col_idx, "source_template_id")),
            owner_id=_safe_int(self._get(row, col_idx, "source_owner_id")),
            entity_name=self._get(row, col_idx, "source_name"),
            server_name=self._get(row, col_idx, "source_server"),
            kungfu_id=_safe_int(self._get(row, col_idx, "source_kungfu_id")),
            gear_score=_safe_int(self._get(row, col_idx, "source_gear_score")),
            max_hp=_safe_int(self._get(row, col_idx, "source_max_hp")),
            raid_id=_safe_int(self._get(row, col_idx, "raid_id")),
            boss_id=_safe_int(self._get(row, col_idx, "boss_id")),
            is_delete=_safe_bool(self._get(row, col_idx, "is_delete"))
            or (sub_type == "BUFF_REMOVE"),
        )

        if "result" in extra_kv:
            event.result = extra_kv["result"].upper()
        if "boss_hp_left_pct" in extra_kv:
            event.boss_hp_left_pct = _safe_float(extra_kv["boss_hp_left_pct"], 100.0)
        if "max_phase" in extra_kv:
            event.phase = extra_kv["max_phase"]
        elif "phase" in extra_kv:
            event.phase = extra_kv["phase"]

        if raw_event_type == 2:
            stats: dict[str, float] = {}
            for key in (
                "base_attack",
                "final_attack",
                "crit_rate",
                "crit_effect",
                "overcome_rate",
                "strain_rate",
                "haste_rating",
                "base_defense_reduction",
            ):
                if key in extra_kv:
                    stats[key] = _safe_float(extra_kv[key])
            if stats:
                event.stats_payload = stats

        return event
