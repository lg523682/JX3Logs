"""双格式日志流式适配器统一入口（自动格式识别 + 解压安全防护）。"""

from __future__ import annotations

import itertools
from collections.abc import Iterator
from pathlib import Path
from typing import Literal

from app.core.parser.adapters.jcl_raw_adapter import JclRawAdapter, parse_lua_table
from app.core.parser.adapters.jx3box_csv_adapter import (
    JX3BOX_CSV_HEADERS_34,
    Jx3boxCsvAdapter,
    parse_value_details,
)
from app.core.parser.adapters.stream_io import (
    DEFAULT_MAX_DECOMPRESSED_BYTES,
    iter_named_text_streams,
)
from app.core.parser.types import RawStreamEvent

LogFormat = Literal["jcl_raw", "jx3box_csv"]


def detect_log_format(source_name: str, first_non_empty_line: str) -> LogFormat:
    """根据首行协议特征与文件名自动识别茗伊 .jcl 或 JX3BOX 34 列 .csv。"""
    stripped = first_non_empty_line.strip()
    if "\t" in stripped:
        parts = stripped.split("\t", 5)
        if len(parts) >= 6 and parts[5].lstrip().startswith("{"):
            return "jcl_raw"
    if source_name.lower().endswith(".csv") or ("," in stripped and "\t" not in stripped):
        return "jx3box_csv"
    return "jcl_raw"


def iter_event_streams(
    source: Path | bytes | str,
    *,
    source_name: str = "inline.jcl",
    max_decompressed_bytes: int = DEFAULT_MAX_DECOMPRESSED_BYTES,
) -> Iterator[tuple[str, LogFormat, Iterator[RawStreamEvent]]]:
    """统一流式入口：自动解压（带压缩炸弹熔断）并识别双格式，按成员 yield 事件流。"""
    for member_name, line_iter in iter_named_text_streams(
        source,
        source_name=source_name,
        max_decompressed_bytes=max_decompressed_bytes,
    ):
        # 向前窥视首个非空行以识别协议格式，同时保持零全量缓存
        first_line: str | None = None
        for candidate in line_iter:
            if candidate.strip():
                first_line = candidate
                break
        if first_line is None:
            continue

        fmt = detect_log_format(member_name, first_line)
        chained_lines = itertools.chain((first_line,), line_iter)
        if fmt == "jx3box_csv":
            yield member_name, fmt, Jx3boxCsvAdapter().iter_events(chained_lines)
        else:
            yield member_name, fmt, JclRawAdapter().iter_events(chained_lines)


__all__ = [
    "DEFAULT_MAX_DECOMPRESSED_BYTES",
    "JX3BOX_CSV_HEADERS_34",
    "JclRawAdapter",
    "Jx3boxCsvAdapter",
    "LogFormat",
    "detect_log_format",
    "iter_event_streams",
    "parse_lua_table",
    "parse_value_details",
]
