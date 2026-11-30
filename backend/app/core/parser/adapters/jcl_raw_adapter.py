"""茗伊原生 6 列 Tab + Lua Table (.jcl) 流式解析适配器。"""

from __future__ import annotations

from collections.abc import Iterable, Iterator

from app.core.parser.types import EventFlags, RawStreamEvent


def _to_int(value: object, default: int = 0) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return default
        try:
            return int(float(text))
        except ValueError:
            return default
    return default


def _to_float(value: object, default: float = 0.0) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return default
        try:
            return float(text)
        except ValueError:
            return default
    return default


def _to_bool(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"true", "1", "yes"}
    return False


def _to_str(value: object) -> str:
    if value is None:
        return ""
    return str(value)


class _LuaParser:
    """轻量零依赖单遍 Lua Table 递归下降解析器。"""

    __slots__ = ("_text", "_pos", "_length")

    def __init__(self, text: str) -> None:
        self._text = text
        self._pos = 0
        self._length = len(text)

    def _skip_ws(self) -> None:
        while self._pos < self._length and self._text[self._pos] in " \t\r\n":
            self._pos += 1

    def parse(self) -> dict[str, object]:
        self._skip_ws()
        if self._pos >= self._length or self._text[self._pos] != "{":
            return {}
        val = self._parse_table()
        return val if isinstance(val, dict) else {}

    def _parse_table(self) -> dict[str, object]:
        # 跳过 '{'
        self._pos += 1
        result: dict[str, object] = {}
        seq_index = 1

        while self._pos < self._length:
            self._skip_ws()
            if self._pos >= self._length:
                break
            ch = self._text[self._pos]
            if ch == "}":
                self._pos += 1
                break
            if ch == ",":
                self._pos += 1
                continue

            # 判断是 [key]=val、ident=val 还是位置元素 val
            if ch == "[":
                self._pos += 1
                self._skip_ws()
                raw_key = self._parse_value()
                self._skip_ws()
                if self._pos < self._length and self._text[self._pos] == "]":
                    self._pos += 1
                self._skip_ws()
                if self._pos < self._length and self._text[self._pos] == "=":
                    self._pos += 1
                val = self._parse_value()
                result[str(raw_key)] = val
            else:
                saved = self._pos
                ident = self._try_read_ident()
                self._skip_ws()
                if ident is not None and self._pos < self._length and self._text[self._pos] == "=":
                    self._pos += 1
                    val = self._parse_value()
                    result[ident] = val
                else:
                    self._pos = saved
                    val = self._parse_value()
                    result[str(seq_index)] = val
                    seq_index += 1

        return result

    def _try_read_ident(self) -> str | None:
        start = self._pos
        if start >= self._length:
            return None
        first = self._text[start]
        if not (first.isalpha() or first == "_"):
            return None
        end = start + 1
        while end < self._length and (self._text[end].isalnum() or self._text[end] == "_"):
            end += 1
        self._pos = end
        return self._text[start:end]

    def _parse_value(self) -> object:
        self._skip_ws()
        if self._pos >= self._length:
            return None
        ch = self._text[self._pos]
        if ch == "{":
            return self._parse_table()
        if ch in ('"', "'"):
            return self._parse_string(ch)
        return self._parse_atom()

    def _parse_string(self, quote: str) -> str:
        self._pos += 1
        chars: list[str] = []
        while self._pos < self._length:
            ch = self._text[self._pos]
            self._pos += 1
            if ch == "\\":
                if self._pos < self._length:
                    nxt = self._text[self._pos]
                    self._pos += 1
                    if nxt == "n":
                        chars.append("\n")
                    elif nxt == "t":
                        chars.append("\t")
                    else:
                        chars.append(nxt)
                continue
            if ch == quote:
                break
            chars.append(ch)
        return "".join(chars)

    def _parse_atom(self) -> object:
        start = self._pos
        while self._pos < self._length and self._text[self._pos] not in ",}] \t\r\n":
            self._pos += 1
        token = self._text[start : self._pos]
        if token == "true":
            return True
        if token == "false":
            return False
        if token == "nil" or token == "":
            return None
        try:
            if "." in token or "e" in token or "E" in token:
                return float(token)
            return int(token)
        except ValueError:
            return token


def parse_lua_table(text: str) -> dict[str, object]:
    """解析单行 Lua Table 文本为字典（容错非法输入）。"""
    return _LuaParser(text).parse()


class JclRawAdapter:
    """茗伊 6 列 Tab + Lua Table 流式适配器（零全量列表常驻内存）。"""

    def iter_events(self, lines: Iterable[str]) -> Iterator[RawStreamEvent]:
        """逐行解析 JCL 文本流并按序 yield 标准 RawStreamEvent。"""
        for line in lines:
            if not line or line.startswith("#"):
                continue
            parts = line.split("\t", 5)
            if len(parts) < 6:
                continue

            frame = _to_int(parts[0])
            ts_ms = _to_int(parts[1])
            unix_ts = _to_int(parts[2])
            raw_event_type = _to_int(parts[3])
            sub_type = parts[4].strip().upper()
            payload = parse_lua_table(parts[5])

            yield self._build_event(
                frame=frame,
                ts_ms=ts_ms,
                unix_ts=unix_ts,
                raw_event_type=raw_event_type,
                sub_type=sub_type,
                payload=payload,
            )

    def _build_event(
        self,
        *,
        frame: int,
        ts_ms: int,
        unix_ts: int,
        raw_event_type: int,
        sub_type: str,
        payload: dict[str, object],
    ) -> RawStreamEvent:
        flags = EventFlags.NONE
        if _to_bool(payload.get("is_crit")):
            flags |= EventFlags.IS_CRIT
        if _to_bool(payload.get("is_miss")) or raw_event_type == 24:
            flags |= EventFlags.IS_MISS
        if _to_bool(payload.get("is_dodge")) or raw_event_type == 26:
            flags |= EventFlags.IS_DODGE
        if _to_bool(payload.get("is_penetrate")):
            flags |= EventFlags.IS_PENETRATE
        if _to_bool(payload.get("is_periodic")):
            flags |= EventFlags.IS_PERIODIC
        if _to_bool(payload.get("is_avoidable")):
            flags |= EventFlags.IS_AVOIDABLE

        event = RawStreamEvent(
            frame=max(0, frame),
            ts_ms=max(0, ts_ms),
            unix_ts=max(0, unix_ts),
            raw_event_type=raw_event_type,
            sub_type=sub_type,
            flags=int(flags),
        )

        if raw_event_type == 1:
            event.raid_id = _to_int(payload.get("raid_id"))
            event.boss_id = _to_int(payload.get("boss_id"))
            event.entity_name = _to_str(payload.get("boss_name"))
            event.result = _to_str(payload.get("result")).upper()
            event.boss_hp_left_pct = _to_float(payload.get("boss_hp_left_pct"), 100.0)
            event.phase = _to_str(payload.get("max_phase"))
        elif raw_event_type == 2:
            event.entity_id = _to_int(payload.get("id", payload.get("1")))
            event.source_id = event.entity_id
            event.entity_name = _to_str(payload.get("name", payload.get("2")))
            event.server_name = _to_str(payload.get("server"))
            event.kungfu_id = _to_int(payload.get("kungfu_id"))
            event.gear_score = _to_int(payload.get("gear_score"))
            event.max_hp = _to_int(payload.get("max_hp"))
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
                if key in payload and payload[key] is not None:
                    stats[key] = _to_float(payload[key])
            if stats:
                event.stats_payload = stats
        elif raw_event_type in (6, 7):
            event.entity_id = _to_int(payload.get("id", payload.get("1")))
            event.source_id = event.entity_id
            event.template_id = _to_int(payload.get("template_id", payload.get("2")))
            event.entity_name = _to_str(payload.get("name", payload.get("3")))
            event.owner_id = _to_int(payload.get("owner_id", payload.get("4")))
        elif raw_event_type == 13:
            event.source_id = _to_int(payload.get("source_id", payload.get("6")))
            event.target_id = _to_int(payload.get("target_id", payload.get("1")))
            event.skill_id = _to_int(payload.get("buff_id", payload.get("3")))
            event.skill_level = max(1, _to_int(payload.get("stack", payload.get("4")), 1))
            event.is_delete = _to_bool(payload.get("delete", payload.get("2"))) or (
                sub_type == "BUFF_REMOVE"
            )
        elif raw_event_type in (14, 15, 18):
            event.source_id = _to_int(
                payload.get(
                    "source_id",
                    payload.get("puller_id", payload.get("player_id", payload.get("1"))),
                )
            )
            event.target_id = _to_int(payload.get("target_id", payload.get("2")))
            event.phase = _to_str(payload.get("phase"))
            event.entity_name = _to_str(payload.get("text"))
        elif raw_event_type in (19, 20):
            event.source_id = _to_int(payload.get("source_id"))
            if sub_type == "CAST_INTERRUPT" and "interrupter_id" in payload:
                event.source_id = _to_int(payload.get("interrupter_id"))
                event.target_id = _to_int(payload.get("source_id"))
            else:
                event.target_id = _to_int(payload.get("target_id"))
            event.skill_id = _to_int(payload.get("skill_id"))
            event.skill_level = max(1, _to_int(payload.get("skill_level"), 1))
            event.raw_val = _to_int(payload.get("delay_ms"))
        elif raw_event_type == 21:
            event.source_id = _to_int(payload.get("source_id"))
            event.target_id = _to_int(payload.get("target_id"))
            event.skill_id = _to_int(payload.get("skill_id"))
            event.skill_level = max(1, _to_int(payload.get("skill_level"), 1))
            event.raw_val = _to_int(payload.get("raw_val"))
            event.eff_val = _to_int(payload.get("eff_val"))
            event.absorb_val = _to_int(payload.get("absorb_val"))
            event.absorb_heal_val = _to_int(payload.get("absorb_heal_val"))
        elif raw_event_type == 28:
            event.target_id = _to_int(payload.get("target_id"))
            event.source_id = _to_int(payload.get("killer_id"))
            event.skill_id = _to_int(payload.get("killing_skill_id"))
            event.raw_val = _to_int(payload.get("raw_val"))
            event.eff_val = _to_int(payload.get("eff_val"))
            event.overkill = _to_int(payload.get("overkill"))
        else:
            event.source_id = _to_int(payload.get("source_id", payload.get("id")))
            event.target_id = _to_int(payload.get("target_id"))
            event.skill_id = _to_int(payload.get("skill_id", payload.get("buff_id")))

        return event
