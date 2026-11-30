"""真·服务端确定性匿名脱敏器（严禁向匿名响应下发真实角色名、区服或帮会名）。

设计规范（对齐 docs/01 第 5.3 节、docs/03 第 2.4 节与 AGENTS.md 第 6 条）：
- 同一报告跨老 1 ~ 老 N 全部场次使用确定性映射：
  同一角色在所有场次均映射为同一个 `{心法短名}#{序号}`；
- 递归清洗任意嵌套 dict/list/str 响应载荷（包括参战表、死亡回放、文字战报、机制事件与 OT 记录）；
- 剥离或置空 `server_name`、`guild_name`、`raw_player_id`、`character_id` 等可反推身份字段。
"""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Iterable, Mapping

from app.core.metadata import PatchMetadata

# 字段名命中以下集合时，其字符串值将被强制替换为对应匿名标签
_NAME_VALUE_FIELDS = frozenset(
    {
        "player_name",
        "character_name",
        "victim_name",
        "expected_tank",
        "source_name",
        "target_name",
        "killer_name",
        "healer_name",
        "caster_name",
        "tank_name",
        "first_puller_name",
        "first_death_player_name",
        "top_contributor_name",
        "top_mistake_player_name",
    }
)

# 字段名命中以下集合时，在匿名模式下必须彻底剥离/清空以防区服或 ID 关联溯源
_STRIP_STRING_FIELDS = frozenset({"server_name", "guild_name", "team_name"})
_STRIP_ID_FIELDS = frozenset({"raw_player_id"})
_STRIP_NULLABLE_FIELDS = frozenset({"character_id", "first_puller_id", "first_death_player_id"})


def _short_kungfu_label(kungfu_id: int, metadata: PatchMetadata | None) -> str:
    """从版本元数据解析心法短名（不超过 4 个中文字符）。"""
    if metadata is not None:
        entry = metadata.kungfu_by_id.get(kungfu_id)
        if entry is not None and entry.name.strip():
            # 取核心心法名称（如 铁牢律 -> 铁牢律，莫问 -> 莫问）
            return str(entry.name.strip()[:4])
    return "江湖客"


class ReportAnonymizer:
    """单报告跨场次确定性服务端脱敏器。"""

    def __init__(
        self,
        player_kungfu_pairs: Iterable[tuple[str, int]],
        *,
        metadata: PatchMetadata | None = None,
    ) -> None:
        self._real_to_anon: dict[str, str] = {}
        kungfu_counters: dict[str, int] = defaultdict(int)

        # 按出现顺序确定性分配标签（同报告跨场次重复出现保持同一映射）
        seen_order: list[tuple[str, int]] = []
        seen_names: set[str] = set()
        for raw_name, kungfu_id in player_kungfu_pairs:
            cleaned = raw_name.strip()
            if not cleaned or cleaned in seen_names:
                continue
            seen_names.add(cleaned)
            seen_order.append((cleaned, kungfu_id))

        for name, kungfu_id in seen_order:
            prefix = _short_kungfu_label(kungfu_id, metadata)
            kungfu_counters[prefix] += 1
            self._real_to_anon[name] = f"{prefix}#{kungfu_counters[prefix]}"

        # 按真实名字长度降序排列，防止短名先替换破坏包含它的长名
        self._sorted_real_names: tuple[str, ...] = tuple(
            sorted(self._real_to_anon.keys(), key=len, reverse=True)
        )

    @classmethod
    def from_mapping(cls, mapping: Mapping[str, str]) -> ReportAnonymizer:
        """从已持久化到数据库的 `{real_name: anon_label}` 映射直接还原脱敏器。"""
        instance = cls(player_kungfu_pairs=(), metadata=None)
        instance._real_to_anon = {
            k.strip(): v.strip() for k, v in mapping.items() if k.strip() and v.strip()
        }
        instance._sorted_real_names = tuple(
            sorted(instance._real_to_anon.keys(), key=len, reverse=True)
        )
        return instance

    @property
    def mapping(self) -> dict[str, str]:
        """返回只读副本 `{真实角色名: 匿名标签}`。"""
        return dict(self._real_to_anon)

    def label_for(self, player_name: str, *, fallback: str = "匿名侠士") -> str:
        """查询指定角色名的稳定匿名标签。"""
        cleaned = player_name.strip()
        if not cleaned:
            return ""
        return self._real_to_anon.get(cleaned, fallback)

    def scrub_text(self, text: str) -> str:
        """清洗任意文本（文字战报、死因日志、事件说明等）中的全部真实玩家名。"""
        result = text
        for real_name in self._sorted_real_names:
            if real_name in result:
                result = result.replace(real_name, self._real_to_anon[real_name])
        return result

    def anonymize_payload(self, payload: object) -> object:
        """深度递归清洗响应对象，确保序列化后完全不含任何真实角色名、区服或帮会名。"""
        if isinstance(payload, str):
            return self.scrub_text(payload)

        if isinstance(payload, list):
            return [self.anonymize_payload(item) for item in payload]

        if isinstance(payload, tuple):
            return [self.anonymize_payload(item) for item in payload]

        if isinstance(payload, dict):
            cleaned: dict[object, object] = {}
            for key, value in payload.items():
                key_str = str(key)
                if key_str in _STRIP_STRING_FIELDS:
                    cleaned[key] = ""
                elif key_str in _STRIP_ID_FIELDS:
                    cleaned[key] = 0
                elif key_str in _STRIP_NULLABLE_FIELDS:
                    cleaned[key] = None
                elif key_str in _NAME_VALUE_FIELDS and isinstance(value, str):
                    cleaned[key] = self.label_for(value) if value.strip() else ""
                else:
                    # 键本身若恰好是真实玩家名也需同步替换（例如 {player_name: score} 映射）
                    out_key: object = self.scrub_text(key) if isinstance(key, str) else key
                    cleaned[out_key] = self.anonymize_payload(value)
            return cleaned

        return payload


def assert_no_real_names_leaked(payload: object, real_names: Iterable[str]) -> None:
    """门禁断言：校验序列化后的响应 JSON 文本中不包含任何真实玩家名子串。"""
    serialized = json.dumps(payload, ensure_ascii=False, default=str)
    leaked = [name for name in real_names if name and name in serialized]
    if leaked:
        raise AssertionError(f"匿名响应存在真实角色名泄露：{leaked}")
